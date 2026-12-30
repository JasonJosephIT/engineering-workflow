"""Factory mode: build a feature's tickets unattended, one Orca or AO worker per ticket."""
from contextlib import contextmanager
from datetime import datetime, timezone
import graphlib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time

from workflow import encoded, find_project, git, patient, read_json, write_atomic

WINDOWS = os.name == "nt"
if WINDOWS: import windows; fcntl = windows  # the same flock names
else: import fcntl

ROOT = Path(__file__).resolve().parent
STATE = ".engineering-workflow-state"
GATES = Path(".engineering-workflow") / "gates.sh"
RULES = Path(".engineering-workflow") / "factory-rules.json"
REVIEW_SCRIPT = Path(".engineering-workflow") / "review.sh"  # optional; skills/factory/review.sh is a starter
TEST_GLOBS = ["tests/**", "test/**", "**/tests/**", "**/__tests__/**", "**/test_*", "**/*_test.*", "**/*.test.*",
              "**/*.spec.*", "proofs/**"]
PROTECTED = ("main", "master")
BYPASS_REASON = ("Orca launched in bypass mode; remove it from Orca's Claude arguments "
                 "or reinstall with --allow-bypass")
BYPASS_WORDS = ("dangerously-skip-permissions", "bypass permissions", "bypasspermissions")
MOVED = "the ticket branch moved while it was being checked"  # a worker that kept going after its report
LEFTOVER = "claim branch exists without a ledger entry"
REQUEUABLE = ("needs-you", "capped", "interrupted")
CARDS = {"working": "in-progress", **dict.fromkeys(REQUEUABLE, "in-review"), "merged": "completed"}
FRESH_COUNTERS = {"turns": 0, "permission_needed": False}
SETTINGS = ("concurrency", "build_slots", "daily_ticket_cap", "stop_if_waiting", "max_turns", "max_minutes")
PERSON_ONLY = ("install", "uninstall", "set", "pause", "resume", "cycle", "approve", "requeue", "queue")
CLIMB = "climb"  # the ledger id of the feature's hill-climb, run after every ticket merged
REVIEW = "review"  # the ledger id of the feature's final review, run last; it merges nothing
WORKTREES = (STATE, "factory", "worktrees")
CONTROL_DIRS = {".engineering-workflow", ".claude", ".codex", ".agents", ".gemini"}
CONTROL_FILES = {"claude.md", "agents.md", "gemini.md", ".gitignore", ".gitattributes", ".gitmodules"}  # in lower case: macOS and Windows ignore it
SUBMODULES = "--ignore-submodules=none"  # .gitmodules can tell git diff and git status to leave a submodule's changes out
NONBLOCK = getattr(os, "O_NONBLOCK", 0)  # Windows has no FIFO files to block on


def now(): return datetime.now(timezone.utc).isoformat()
def save(path, value): write_atomic(path, encoded(value))
def save_text(path, text): write_atomic(path, text.encode("utf-8", "replace"))
def proof_file(state, ticket): return Path(state["state_dir"]) / "proofs" / f"{ticket}.txt"
def slashed(path): return str(path).replace("\\", "/") if WINDOWS else str(path)  # what bash and PowerShell both read
IN_BASH = " Run these commands with the Bash tool; PowerShell reads quotes differently." if WINDOWS else ""
def workflow_command(*args): return shlex.join(map(slashed, (sys.executable, ROOT / "workflow.py", "factory", *args)))


def tool(name):
    """The full path of a command-line tool, or None. A .cmd wrapper is refused: cmd.exe would read the quotes, <, >
    and line breaks of a worker's brief as its own."""
    path = shutil.which(name)
    if WINDOWS and path and path.lower().endswith((".cmd", ".bat")):
        raise ValueError(f"{path} is a batch file; point ORCA_CLI_COMMAND or AO_CLI_COMMAND at the .exe it starts")
    return path


# --- Orca adapter: the only code that calls the orca CLI -------------------------

def orca_executable():
    name = os.environ.get("ORCA_CLI_COMMAND") or ("orca-ide" if sys.platform.startswith("linux") else "orca")
    path = tool(name)
    if not path: raise ValueError(f"Orca CLI not found ({name})")
    return path


def orca(*args, check=True):
    result = subprocess.run([orca_executable(), *args, "--json"], text=True, encoding="utf-8",
                            errors="replace", capture_output=True, timeout=60)
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        data = {"ok": False, "error": "unreadable reply"}
    if check and not data.get("ok"):
        error = data.get("error")
        detail = error.get("message") or error.get("code") if isinstance(error, dict) else error
        raise ValueError(f"orca {' '.join(args[:2])} failed: {detail or result.stderr.strip() or 'no detail'}")
    return data.get("result") or {}


def set_card(worktree, status, comment=None):
    """Set the worktree's Orca card; a comment also raises the unread dot."""
    extra = ["--comment", comment, "--unread"] if comment else []
    orca("worktree", "set", "--worktree", f"path:{worktree}", "--workspace-status", status, *extra)


def register_heartbeat(state):
    if state.get("runner") == "ao":
        return {"systemd": register_systemd, "launchd": register_launchd, "schtasks": register_task}[heartbeat_backend()](state)
    checkout = state["integration_checkout"]
    result = orca("automations", "create", "--name", f"factory {state['feature']}", "--trigger", "hourly",
                  "--provider", "claude", "--workspace", f"path:{checkout}",
                  "--precheck", workflow_command("precheck", "--project", checkout),
                  "--extra-agent-args=--model sonnet", "--enabled", "--prompt",
                  f"Run `{workflow_command('tick', '--detach', '--project', checkout)}`, report its output, do nothing else.")
    return (result.get("automation") or {}).get("id") or result.get("id")


def remove_heartbeat(automation_id):
    if automation_id.startswith(HEARTBEAT_PREFIX):
        if unit_path(automation_id, "timer").exists(): return remove_systemd(automation_id)
        return windows.remove(automation_id) if WINDOWS else remove_launchd(automation_id)
    orca("automations", "remove", automation_id)


def launch_worker(worktree, prompt):
    result = orca("agent", "launch", "--agent", "claude", "--worktree", f"path:{worktree}",
                  "--surface", "terminal", "--prompt", prompt)
    return result.get("launch", result)["outcome"]["handle"]  # Orca replies {outcome}; older builds wrapped it in launch


def worker_alive(handle):
    if is_ao(handle): return ao_alive(handle)
    return bool(orca("terminal", "show", "--terminal", handle).get("terminal", {}).get("connected"))


def stop_worker(handle):
    if is_ao(handle):
        try: ao("session", "kill", handle[3:], reply=False, timeout=300)  # it cleans up a worktree too
        except ValueError: pass  # one that has already ended cannot be killed; whether it lives is what counts
        return not worker_alive(handle)
    orca("terminal", "close", "--terminal", handle, check=False)  # reports ok:false even when it worked
    return not worker_alive(handle)


# --- AO adapter: the only code that calls the ao CLI, launchctl or systemctl (Task Scheduler: windows.py) -------
# AO handles are "ao:<session id>"; Orca handles are bare terminal handles, so old ledgers keep working.

AO_ENV_DROP = ("AO_SESSION_ID", "AO_PROJECT_ID", "AO_ISSUE_ID")  # act as the factory, not the calling session
AO_BYPASS_REASON = ("AO runs this project's agents in bypass-permissions mode; change the project's "
                    "permission mode or reinstall with --allow-bypass")
HEARTBEAT_PREFIX = "com.engineering-workflow.factory."


def is_ao(handle): return isinstance(handle, str) and handle.startswith("ao:")


def ao_executable():
    name = os.environ.get("AO_CLI_COMMAND") or "ao"
    path = tool(name)
    if not path: raise ValueError(f"AO CLI not found ({name})")
    return path


def ao(*args, reply=True, timeout=120):
    """Run the ao CLI; its JSON reply when `reply`, else its text. Raises ValueError on failure."""
    env = {k: v for k, v in os.environ.items() if k not in AO_ENV_DROP}
    result = subprocess.run([ao_executable(), *args, *(["--json"] if reply else [])], text=True, encoding="utf-8",
                            errors="replace", capture_output=True, timeout=timeout, env=env)
    if result.returncode != 0:
        raise ValueError(f"ao {' '.join(args[:2])} failed: {(result.stderr or result.stdout).strip() or 'no detail'}")
    if not reply: return result.stdout
    try: data = json.loads(result.stdout)
    except json.JSONDecodeError: data = None
    if not isinstance(data, dict): raise ValueError(f"ao {' '.join(args[:2])} failed: unreadable reply")
    return data


def ao_project(checkout):
    """The id of the AO project registered at this checkout."""
    here = Path(checkout).resolve()
    for project in ao("project", "ls").get("projects", []):
        path = ao("project", "get", project["id"]).get("project", {}).get("path")
        if path and Path(path).resolve() == here: return project["id"]
    raise ValueError("This repo is not registered in AO")


def ao_spawn(state, name, branch=None, prompt=None, kind="worker"):
    args = ["spawn", "--project", state["ao_project"], "--kind", kind, "--harness", "claude-code", "--name", name]
    if branch: args += ["--branch", branch]
    if prompt: args += ["--prompt", prompt]
    found = re.search(r"spawned session (\S+)", ao(*args, reply=False))
    if not found: raise ValueError("ao spawn failed: no session id in its reply")
    return "ao:" + found.group(1)


def ao_send(handle, message): ao("send", "--session", handle[3:], "--message", message, reply=False)


def branch_worktree(checkout, branch):
    path = None
    for line in (git("worktree", "list", "--porcelain", cwd=checkout) or "").splitlines():
        if line.startswith("worktree "): path = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}": return path
    return None


def ao_alive(handle):
    return not ao("session", "get", handle[3:]).get("session", {}).get("isTerminated", True)


def ao_bypass(handle):
    """Why this AO worker must not run without --allow-bypass, or None; fails closed like the Orca check."""
    try:
        project = ao("session", "get", handle[3:])["session"]["projectId"]
        config = ao("project", "get", project)["project"].get("config") or {}
        modes = {(config.get("agentConfig") or {}).get("permissions"),
                 ((config.get("worker") or {}).get("agentConfig") or {}).get("permissions")}
    except (ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError, AttributeError):
        return "could not confirm AO's permission mode"
    return AO_BYPASS_REASON if "bypass-permissions" in modes else None


def launchctl(*args):
    path = shutil.which("launchctl")
    if not path: raise ValueError("launchctl not found; the ao runner's heartbeat needs macOS")
    result = subprocess.run([path, *args], text=True, capture_output=True, timeout=60)
    if result.returncode != 0: raise ValueError(f"launchctl {args[0]} failed: {result.stderr.strip() or 'no detail'}")


def plist_path(label): return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def heartbeat_backend():
    """launchd on macOS, a systemd user timer on Linux (EW_FACTORY_HEARTBEAT overrides: tests, odd hosts), a Task
    Scheduler job on Windows."""
    if WINDOWS: return "schtasks"
    choice = os.environ.get("EW_FACTORY_HEARTBEAT") or ("systemd" if sys.platform.startswith("linux") else "launchd")
    if choice not in ("launchd", "systemd"): raise ValueError(f"EW_FACTORY_HEARTBEAT must be launchd or systemd, not {choice!r}")
    return choice


def heartbeat_job(state):
    """The label, environment, log path and shell script the heartbeat runs every hour."""
    checkout, label = state["integration_checkout"], f"{HEARTBEAT_PREFIX}{state['ao_project']}.{state['feature']}"
    tools = dict.fromkeys(str(Path(p).parent) for p in (ao_executable(), shutil.which("git") or "/usr/bin/git"))
    env = {"PATH": os.pathsep.join([*tools, *([] if WINDOWS else ["/usr/bin", "/bin"])])}
    if os.environ.get("AO_DATA_DIR"): env["AO_DATA_DIR"] = os.environ["AO_DATA_DIR"]
    if os.environ.get("AO_CLI_COMMAND"): env["AO_CLI_COMMAND"] = os.path.abspath(ao_executable())
    log = str(Path(state["state_dir"]) / "heartbeat.log")
    script = f"{workflow_command('precheck', '--project', checkout)} && {workflow_command('tick', '--project', checkout)}"
    return label, env, log, script


def systemctl(*args):
    path = shutil.which("systemctl")
    if not path: raise ValueError("systemctl not found; the ao runner's Linux heartbeat needs systemd")
    result = subprocess.run([path, "--user", *args], text=True, capture_output=True, timeout=60)
    if result.returncode != 0: raise ValueError(f"systemctl {args[0]} failed: {result.stderr.strip() or 'no detail'}")


def unit_path(label, kind):
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "systemd" / "user" / f"{label}.{kind}"


def systemd_quote(value):
    """One systemd unit-file value: double-quoted, with backslashes, quotes and % escaped."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def register_systemd(state):
    """An hourly systemd user timer: precheck, then tick. Plain Python, no agent session; returns its label.
    Needs lingering (`loginctl enable-linger`) to keep firing with nobody logged in; AO's host installer sets it."""
    label, env, log, script = heartbeat_job(state)
    service, timer = unit_path(label, "service"), unit_path(label, "timer")
    service.parent.mkdir(parents=True, exist_ok=True)
    environment = " ".join(systemd_quote(f"{k}={v}") for k, v in env.items())
    service.write_text("[Unit]\nDescription=engineering-workflow factory heartbeat\n\n[Service]\nType=oneshot\n"
                       f"Environment={environment}\nExecStart=/bin/sh -c {systemd_quote(script)}\n"
                       f"StandardOutput=append:{log}\nStandardError=append:{log}\n")
    timer.write_text("[Unit]\nDescription=engineering-workflow factory heartbeat, hourly\n\n"
                     "[Timer]\nOnActiveSec=1h\nOnUnitActiveSec=1h\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n")
    systemctl("daemon-reload")
    systemctl("enable", "--now", timer.name)
    return label


def remove_systemd(label):
    try: systemctl("disable", "--now", f"{label}.timer")
    finally:
        for kind in ("timer", "service"): unit_path(label, kind).unlink(missing_ok=True)
        try: systemctl("daemon-reload")
        except ValueError: pass


def register_launchd(state):
    """An hourly launchd job: precheck, then tick. Plain Python, no agent session; returns its label."""
    label, env, log, script = heartbeat_job(state)
    path = plist_path(label)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/bin/sh", "-c", script],
                                     "StartInterval": 3600, "EnvironmentVariables": env,
                                     "StandardOutPath": log, "StandardErrorPath": log}))
    launchctl("bootstrap", f"gui/{os.getuid()}", str(path))
    return label


def remove_launchd(label):
    try: launchctl("bootout", f"gui/{os.getuid()}/{label}")
    finally: plist_path(label).unlink(missing_ok=True)


def register_task(state):
    """An hourly Task Scheduler job: precheck, then tick, while the person is signed in; returns its label, which ends
    in a code for the checkout: two AO data folders can have the same project and feature."""
    label, env, *_ = heartbeat_job(state)
    checkout = state["integration_checkout"]
    label += "." + hashlib.sha256(os.path.normcase(checkout).encode("utf-8")).hexdigest()[:8]
    windows.register(label, checkout, state["state_dir"], env)
    return label


def close_hint(handle):
    return f"kill it with `ao session kill {handle[3:]}`" if is_ao(handle) else "close it in Orca"


def ensure_relay(state):
    """The project's live AO orchestrator, told it relays this factory; one is spawned when there is none."""
    for row in ao("orchestrator", "ls").get("data", []):
        if row.get("projectId") == state["ao_project"] and not row.get("isTerminated"):
            handle = "ao:" + row["id"]
            ao_send(handle, relay_prompt(state))
            return handle
    state["relay_spawned"] = True
    return ao_spawn(state, f"factory {state['feature']}", prompt=relay_prompt(state), kind="orchestrator")


def relay(state, message):
    if not ao_alive(state["relay_handle"]): state["relay_handle"] = ensure_relay(state)
    ao_send(state["relay_handle"], message)


def ao_attach(state, entry, ticket, out):
    """Give the entry a live AO session in a worktree on its claim branch, and mark that worktree.
    Reuses a live session, restores a dead one, spawns one when it has none; ValueError when it cannot."""
    handle = entry.get("worker_handle")
    if is_ao(handle):
        if not ao_alive(handle):
            settle(state, entry, out)
            ao("session", "restore", handle[3:], reply=False)
    else:
        entry["worker_handle"] = ao_spawn(state, f"factory {state['feature']} {ticket}", entry["branch"])
    worktree = branch_worktree(state["integration_checkout"], entry["branch"])
    if not worktree: raise ValueError(f"AO made no worktree on {entry['branch']}")
    entry["worktree"] = worktree
    save(ticket_marker(worktree), {"ticket": ticket, "state_dir": state["state_dir"]})


def relay_prompt(state):
    checkout = state["integration_checkout"]
    return (f"You relay the engineering-workflow factory for feature {state['feature']} in {checkout}. "
            "Messages that start with 'Ticket NN NEEDS YOU' or 'NEEDS YOU' come from the factory; reports from "
            "factory workers may also arrive. For each one that needs the person, tell them in one or two plain "
            "sentences what is waiting and the exact next command, run from that checkout: "
            f"`{workflow_command('status', '--project', checkout)}`, then `factory approve NN` or "
            "`factory requeue NN`. Messages that start with 'BUILT' are tickets of a queued feature the person "
            "asked to hear about: pass each on in one plain sentence. Ignore other routine progress. "
            "Never edit files, merge, push, open PRs or run "
            "factory commands yourself. Reply OK to this message and wait.")


def ping(state, message, out):
    """Tell the person something that needs no answer: the integration checkout's Orca card (unread dot),
    or the AO relay. A failure prints a line; the ping is not retried."""
    try:
        if state.get("runner") == "ao": relay(state, message)
        else: set_card(state["integration_checkout"], "in-progress", message)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        out.append(f"ping not sent: {error}")


LOCK_REASON = "factory: stopping its worker"


def stop(state, entry, out):
    """Stop the entry's worker; False when that cannot be confirmed. AO deletes a clean worktree when its session ends, a
    locked one too, but git keeps the record of a locked one, with its last commit. So: save the commits on no branch,
    lock, stop, settle. A worker whose worktree cannot be locked is left running; the lock stays until it has stopped."""
    path, repo = entry.get("worktree"), state["integration_checkout"]
    try:
        if path:
            keep_loose_commits(repo, path, entry["branch"], out)
            git("worktree", "lock", "--reason", LOCK_REASON, str(path), cwd=repo)  # fails when it is locked already
            record = worktree_record(repo, path)
            if "locked" not in record and (record or Path(path).exists()): raise ValueError(f"could not lock {path}")
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        out.append(str(error))
        return False
    try:
        if entry["worker_handle"] and not stop_worker(entry["worker_handle"]): return False
    except (ValueError, OSError, subprocess.SubprocessError): return False  # what the adapter can raise
    try:
        if path: settle(state, entry, out)
    except (ValueError, OSError, subprocess.SubprocessError) as error:  # the lock stays, and with it the commit
        out.append(f"{error}; git still has it: git worktree list")
        return False
    return True


def settle(state, entry, out):
    """After its worker has stopped: save the commits on no branch, take the factory's lock off, and drop the record of a
    folder that AO deleted, so that AO can make it again. Also for a stop that a dying tick left half done."""
    path, repo = entry["worktree"], state["integration_checkout"]
    keep_loose_commits(repo, path, entry["branch"], out)
    if worktree_record(repo, path).get("locked") == LOCK_REASON: git("worktree", "unlock", str(path), cwd=repo)
    if not Path(path).exists(): git("worktree", "remove", "--force", str(path), cwd=repo)


def bypass_problem(handle):
    """Why this agent must not run without --allow-bypass, or None; a terminal Orca cannot show fails closed."""
    if is_ao(handle): return ao_bypass(handle)
    try: text = json.dumps(orca("terminal", "read", "--terminal", handle, "--limit", "40")).lower()
    except (ValueError, OSError, subprocess.SubprocessError): return "could not confirm Orca's permission mode"
    return BYPASS_REASON if any(word in text for word in BYPASS_WORDS) else None


# --- State, ledger, tickets -------------------------------------------------------

def ticket_marker(project):
    return find_project(project) / STATE / "factory-ticket.json"


def in_ticket_worktree(path):
    """Inside a ticket worktree, by its marker, by where it lies, or (AO) by its claim branch;
    a worker can delete its marker."""
    parts = Path(path).resolve().parts
    return (ticket_marker(path).is_file() or any(parts[i:i + 3] == WORKTREES for i in range(len(parts)))
            or ao_ticket_branch(path))


def ao_ticket_branch(path):
    """A linked worktree on a claim branch of the AO factory installed in its main checkout."""
    found = git("rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--abbrev-ref", "HEAD", cwd=path)
    lines = (found or "").splitlines()
    if len(lines) != 3 or lines[0] == lines[1] or not lines[2].startswith("factory/"): return False
    try: state = read_regular(Path(lines[1]).parent / STATE / "factory" / "state.json")
    except (OSError, ValueError): return False
    return (state.get("runner") == "ao" and isinstance(state.get("feature"), str)
            and re.fullmatch(re.escape(f"factory/{state['feature']}-") + r"(?:[0-9]+|climb|review)", lines[2]) is not None)


def read_regular(path):
    """read_json that never blocks: a FIFO or any other non-regular file raises ValueError."""
    fd = patient(lambda: os.open(path, os.O_RDONLY | NONBLOCK))
    with os.fdopen(fd, encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode): raise ValueError(f"{Path(path).name} is not a regular file")
        return json.loads(stream.read())


def lock_within(handle, mode, seconds=1.0):
    """flock that gives up: TimeoutError once the lock has stayed busy for `seconds`."""
    deadline = time.monotonic() + seconds
    while True:
        try: return fcntl.flock(handle, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() > deadline: raise TimeoutError("factory lock is busy")
            time.sleep(0.05)


def state_dir(project):
    marker = ticket_marker(project)
    return Path(read_json(marker)["state_dir"]) if marker.is_file() else find_project(project) / STATE / "factory"


def counters(worktree, change=None, reset=False):
    """The worktree's hook counters; `change` edits them, `reset` starts them fresh without reading.
    Kept out of the ledger so hooks never wait on the tick lock, which tick holds through pre-merge gates.
    Raises ValueError for a file that is not valid counters: the worker can write it, so callers fail closed.
    Never blocks: a busy lock raises TimeoutError, a FIFO or other non-regular file ValueError."""
    path = Path(worktree) / STATE / "factory-turns.json"
    fd = os.open(path.with_name("factory-turns.lock"), os.O_RDWR | os.O_CREAT | NONBLOCK, 0o644)
    with os.fdopen(fd, "r+") as lock:
        if not stat.S_ISREG(os.fstat(fd).st_mode): raise ValueError("factory-turns.lock is not a regular file")
        lock_within(lock, fcntl.LOCK_EX if change or reset else fcntl.LOCK_SH)
        data = dict(FRESH_COUNTERS) if reset or not os.path.lexists(path) else read_regular(path)
        if not (isinstance(data, dict) and type(data.get("turns")) is int and data["turns"] >= 0
                and type(data.get("permission_needed")) is bool):
            raise ValueError("unreadable factory counters")
        if change: change(data)
        if change or reset: save(path, data)
    return data


def worker(project):
    """(ticket, turns, max_turns) for a hook in a ticket worktree; raises when the marker, state or lock is unreadable."""
    ticket = read_regular(ticket_marker(project))
    max_turns = int(read_regular(Path(ticket["state_dir"]) / "state.json")["max_turns"])
    try: turns = counters(project)["turns"]
    except ValueError: turns = max_turns  # a bad counters file never loosens the cap
    return str(ticket["ticket"]), turns, max_turns


def count_turn(project): counters(project, lambda c: c.update(turns=c["turns"] + 1))
def flag_permission(project): counters(project, lambda c: c.update(permission_needed=True))


def load(directory):
    if not (directory / "state.json").is_file(): raise ValueError("No factory installed for this project")
    ledger = directory / "ledger.json"
    return read_json(directory / "state.json"), read_json(ledger) if ledger.is_file() else {}


def header_fields(path):
    fields = {}
    for key, value in re.findall(r"^\**([A-Z][A-Za-z ]*?):\**[ \t]*(\S.*?)[ \t]*$", path.read_text(encoding="utf-8"), re.M):
        fields.setdefault(key, value)  # the header's line wins over later body lines
    return fields


def radius_of(fields):
    radius = fields.get("Blast radius")
    return radius if radius in ("low", "medium") else "high"


def blockers(path, fields):
    """The ticket ids in "Blocked by": NN or NN-slug, split by commas, with remarks in parentheses. None when the
    line says anything else: a blocker that is dropped starts its ticket too early."""
    whole = path.read_text(encoding="utf-8")
    # the label: in bold or a heading, or before a colon, the end of its line or a ticket number; not in a sentence
    text, lines = fields.get("Blocked by"), list(re.finditer(
        r"(?im)^[\W_]*?(?:(?:#[ \t]*|[*_`])blocked[ \t_-]+by\b|blocked[ \t_-]+by(?:[\W_]*?(?::|$)|[^\w\n]+T?\d{2,4}\b))", whole))
    if text is None: return None if lines else []  # a heading, a list under the line or another spelling
    if len(lines) != 1: return None  # only the first line would count
    below = "".join(whole[lines[0].end():].split("\n", 1)[1:])
    if not re.match(r"[ \t]*(\n|$)|\**[A-Z][A-Za-z ]*:|#{1,6}[ \t]|---", below): return None  # the line goes on
    ticket, bullet = r"[`\[(#T]*\d{2,4}\b", r"\s*(?:[-*+]|\d+[.)])[ \t]+"  # no list of tickets under it either
    if re.match(bullet + ticket, below, re.I): return None
    if re.match(rf"(?:{bullet}(?:\[[ x]\][ \t]+)?|\s*){ticket}[`\])]*[ \t]*(?:$|[,:;.-])", below, re.I | re.M): return None
    if re.fullmatch(r"none\b\s*([(.;:\u2013\u2014-].*)?", text, re.I): return None if re.search(r"\bT?\d{2,4}\b", text, re.I) else []
    entries = [re.fullmatch(r"\s*T?(\d{2,4})(-(?!T?\d+(-|$))[\w.-]+)?\s*", entry)
               for entry in re.sub(r"\([^()]*\)", " ", text).strip().removesuffix(".").split(",")]
    return [entry[1] for entry in entries] if all(entries) else None


def tickets(checkout, feature):
    """Every ticket file, in number order: NN-slug.md, or NNN-slug.md for a plan of 100 or more."""
    found = []
    for path in (Path(checkout) / ".scratch" / feature / "issues").glob("[0-9]*.md"):
        number = re.match(r"(\d{2,4})-", path.name)
        if not number: continue
        fields = header_fields(path)
        found.append({"id": number[1], "path": path, "status": fields.get("Status", ""),
                      "radius": radius_of(fields), "area": fields.get("Area"),
                      "proof": fields.get("Proof", ""), "blocked_by": blockers(path, fields),
                      "blocked_text": fields.get("Blocked by", "nothing on its line")})
    return sorted(found, key=lambda t: (int(t["id"]), t["path"].name))


def unreadable(ticket): return f"cannot read Blocked by: {ticket['blocked_text']} (wants one line: none, or numbers split by commas; no other line may start with blocked by NN)"


def check_plan(checkout, feature):
    """(waves of ticket ids that can run side by side, problems that would stall or misorder the build)."""
    found, problems = tickets(checkout, feature), []
    ids = [t["id"] for t in found]
    for path in sorted((Path(checkout) / ".scratch" / feature / "issues").glob("*.md")):
        if path not in [t["path"] for t in found] and "Status" in header_fields(path):  # a README is fine
            problems.append(f"{path.name}: not named NN-slug.md, so never built")
    numbers = [int(i) for i in ids]  # 01 and 001 are one number
    problems += [f"{i}: more than one ticket has this number" for i in sorted(set(ids)) if numbers.count(int(i)) > 1]
    for ticket in found:
        if not ticket["status"]: problems.append(f"{ticket['id']}: no **Status:** line")
        if ticket["blocked_by"] is None: problems.append(f"{ticket['id']}: {unreadable(ticket)}")
        problems += [f"{ticket['id']}: blocked by {b}, which does not exist" for b in ticket["blocked_by"] or [] if b not in ids]
    try: rules = factory_rules(checkout)
    except ValueError as error: rules, problems = {}, [*problems, str(error)]
    areas = rules.get("areas")
    if rules.get("proof"): problems += [f"{t['id']}: **Proof:** needs `command` or none (reason)"
                                        for t in found if proof_command(t) is None]
    if areas: problems += [f"{t['id']}: **Area:** is {t['area']}, not one of {', '.join(sorted(areas))}"
                           for t in found if t["area"] not in areas]
    graph, waves = graphlib.TopologicalSorter({t["id"]: [b for b in t["blocked_by"] or [] if b in ids] for t in found}), []
    try: graph.prepare()
    except graphlib.CycleError as error: return [], [*problems, f"tickets block each other: {' -> '.join(error.args[1])}"]
    while graph.is_active():
        waves.append(sorted(graph.get_ready(), key=int))
        graph.done(*waves[-1])
    return waves, problems


def proof_command(ticket):
    """The command in **Proof:** `command`, "" for "none (reason)", or None when the ticket has neither."""
    command = re.fullmatch(r"`([^`]+)`\s*(?:\([^`]*\))?|none\s*\(.+\)", ticket["proof"], re.I)
    return (command[1] or "") if command else None


def factory_rules(checkout):
    """The repo's optional rules, read on the integration branch: areas (name -> the globs it owns), max_lines
    (changed lines outside tests), proof (true: every ticket names one) and tests (globs). ValueError when
    unusable: a typo must not turn a rule off."""
    path = Path(checkout) / RULES
    if not path.is_file(): return {}
    globs = lambda v: isinstance(v, list) and bool(v) and all(isinstance(g, str) and g and g[0] not in "/:!" for g in v)
    checks = {"areas": lambda v: isinstance(v, dict) and bool(v) and all(map(globs, v.values())),
              "max_lines": lambda v: type(v) is int and v > 0, "tests": globs, "proof": lambda v: type(v) is bool}
    try: rules = read_json(path)
    except ValueError: rules = None
    if not isinstance(rules, dict): raise ValueError(f"{RULES} is not a JSON object")
    bad = [name for name, value in rules.items() if name not in checks or not checks[name](value)]
    if bad: raise ValueError(f"{RULES}: cannot use {', '.join(sorted(bad))}")
    return rules


def refuse_bad_plan(checkout, feature):
    problems = check_plan(checkout, feature)[1]
    if problems: raise ValueError("The plan cannot be built as written:\n" + "\n".join(problems))


def approved_climb(checkout, feature):
    """(path, header fields) of the feature's climb file when it is approved (ready-for-agent), else None."""
    path = Path(checkout) / ".scratch" / feature / "climb.md"
    fields = header_fields(path) if path.is_file() else {}
    return (path, fields) if fields.get("Status") == "ready-for-agent" else None


def climb_spec(fields):
    """(metric command, lower is better, harness paths) from a climb file's header; ValueError says what it lacks."""
    metric = re.match(r"`([^`]+)`(.*)", fields.get("Metric", ""))
    if not metric: raise ValueError("climb.md needs **Metric:** `command` (lower|higher is better)")
    if "Harness" not in fields:  # the worker may change anything else, so leaving it out must be a choice
        raise ValueError("climb.md needs **Harness:** the paths that produce the score, or none")
    harness = [p.strip(" `") for p in fields["Harness"].split(",") if p.strip(" `").lower() not in ("", "none")]
    note, target = metric.group(2).lower(), fields.get("Target", "").strip()
    for lower, higher in (("lower" in note, "higher" in note),  # the Metric line's note, else the Target's operator
                          (target.startswith(("<", "≤")), target.startswith((">", "≥")))):
        if lower != higher: return metric.group(1), lower, harness
    raise ValueError("climb.md must say whether lower or higher is better, on its Metric or Target line")


def check_climb(checkout, feature):
    """Refuse (ValueError) an approved climb file the factory could not score."""
    found = approved_climb(checkout, feature)
    if found: climb_spec(found[1])


def climb_ticket(state):
    """The feature's approved climb file as a ticket (read on the integration branch), or None."""
    found = approved_climb(state["integration_checkout"], state["feature"])
    if not found: return None
    path, fields = found
    return {"id": CLIMB, "path": path, "status": fields["Status"], "radius": radius_of(fields), "blocked_by": []}


def ready_tickets(state, ledger):
    found = tickets(state["integration_checkout"], state["feature"])
    status = {t["id"]: t["status"] for t in found}

    def merged(blocker):  # a blocker outside the ledger is a manual ticket: resolved/done counts
        return ledger[blocker]["state"] == "merged" if blocker in ledger else status.get(blocker) in ("resolved", "done")

    def wanted(ticket):
        return ledger[ticket["id"]]["state"] == "ready" if ticket["id"] in ledger else ticket["status"] == "ready-for-agent"

    return [t for t in found if wanted(t) and t["blocked_by"] is not None and all(map(merged, t["blocked_by"]))]


def move(entry, new_state, reason=None):
    entry["state"] = new_state
    if reason: entry["reason"] = reason
    entry["history"].append({"at": now(), "state": new_state})


def card(state, ticket, entry, out):
    """Bring the entry's Orca card (AO: the relay's NEEDS YOU message) up to date; a failure prints a line
    and is retried next time."""
    status = CARDS.get(entry["state"])
    label = "" if entry["state"] == "needs-you" else f"{entry['state']}: "
    comment = f"NEEDS YOU: {label}{entry['reason']}" if entry["state"] in REQUEUABLE else None
    if not status or entry.get("card") == [status, comment]:
        return
    ao_runner = state.get("runner") == "ao"
    if not ao_runner and not Path(entry["worktree"]).exists():  # Orca's card went with the worktree; never retry
        entry["card"] = [status, comment]
        return
    try:
        if ao_runner:
            if is_ao(entry.get("worker_handle")):  # the board card: its title says NEEDS YOU while it waits
                title = f"factory {state['feature']} {ticket}"
                ao("session", "rename", entry["worker_handle"][3:], f"NEEDS YOU: {title}" if comment else title,
                   reply=False)
            if comment: relay(state, f"Ticket {ticket} {comment} (branch {entry['branch']})")
        else: set_card(entry["worktree"], status, comment)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        out.append(f"card for {ticket} not updated: {error}")
        return
    entry["card"] = [status, comment]


def file_report(entry, result, reason, slowed_by, tip=None):
    """`tip` is the commit the worker reported on: only that one is checked, until the person says otherwise."""
    entry["slowed_by"], entry["reported"], entry["checking"] = slowed_by, result, tip and [tip]
    if result == "approved": move(entry, "approved")
    else: move(entry, "needs-you", reason or "blocked")


def report_file(directory, ticket): return Path(directory) / "reports" / f"{ticket}.json"


def take_reports(directory, ledger):
    """File the reports workers left while a tick held the lock. Workers can write these files:
    one that is unreadable, or not for a working ticket, is dropped."""
    paths = sorted((Path(directory) / "reports").glob("*.json"))
    for path in paths:
        try:
            data, entry = read_regular(path), ledger.get(path.stem)
            words = (data["result"], data.get("reason"), data.get("slowed_by"), data.get("tip"))
            if (entry and entry["state"] == "working" and words[0] in ("approved", "blocked")
                    and all(isinstance(w, (str, type(None))) for w in words)):
                file_report(entry, *words)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    if paths: save(Path(directory) / "ledger.json", ledger)  # before the files go, so a crash cannot lose one
    for path in paths:
        try: path.unlink(missing_ok=True)
        except OSError: shutil.rmtree(path, ignore_errors=True)  # a directory planted there must not wedge the lock


@contextmanager
def tick_lock(directory, wait=None):
    """Hold the factory's lock; `wait` seconds at most (TimeoutError), else for as long as it takes."""
    if not (directory / "state.json").is_file(): raise ValueError("No factory installed for this project")
    with open(directory / "tick.lock", "a") as handle:
        if wait is None: fcntl.flock(handle, fcntl.LOCK_EX)
        else: lock_within(handle, fcntl.LOCK_EX, wait)
        state, ledger = load(directory)  # read under the lock
        take_reports(directory, ledger)
        yield state, ledger


# --- Gate -------------------------------------------------------------------------

def run_bash(args, cwd, minutes):
    """Run bash in cwd; (stdout, stderr, exit code), killed with all it started after `minutes` (code None).
    Windows also ends what is left when bash itself is done: a process with its folder in the tree would lock it."""
    options = dict(cwd=cwd, encoding="utf-8", errors="replace", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if WINDOWS:
        tree = windows.Tree([windows.bash(), *args], **options)
        bash, kill = tree.process, tree.kill
    else:
        bash = subprocess.Popen(["bash", *args], start_new_session=True, **options)
        kill = lambda: os.killpg(bash.pid, signal.SIGKILL)
    try:
        return (*bash.communicate(timeout=minutes * 60), bash.returncode)
    except subprocess.TimeoutExpired:
        kill()
        return (*bash.communicate(), None)
    finally:
        if WINDOWS: kill()


def run_gate(cwd, script, minutes):
    """Run `script` in cwd, failed after `minutes`."""
    if not script.is_file(): return False, f"GATES: FAIL missing {GATES}"
    stdout, stderr, code = run_bash([slashed(script)], cwd, minutes)
    if code is None: stdout += "GATES: FAIL timeout\n"
    lines = stdout.splitlines()
    return bool(lines) and lines[-1] == "GATES: PASS", stdout + stderr


def run_metric(cwd, command, minutes):
    """Run a climb's metric command; (it exited 0, its stdout)."""
    stdout, _, code = run_bash(["-c", command], cwd, minutes)
    return code == 0, stdout


def run_proof(cwd, command, minutes):
    """Run a ticket's proof command; (its exit code or None for a timeout, its output)."""
    stdout, stderr, code = run_bash(["-c", command], cwd, minutes)
    return code, stdout + stderr


def queued_gate(directory, cwd, script=None, run=run_gate):
    """Run the gate (default: cwd's own script) inside one of build_slots slot locks;
    return (passed, output, waited, ran) seconds. `run=run_metric` runs a metric command in a slot instead."""
    state_file = Path(directory) / "state.json"
    state = read_json(state_file) if state_file.is_file() else {"build_slots": 1, "max_minutes": 90}
    slots, script = state["build_slots"], script or Path(cwd) / GATES
    (Path(directory) / "slots").mkdir(parents=True, exist_ok=True)
    begin = time.monotonic()
    while True:
        for number in range(slots):
            handle = open(Path(directory) / "slots" / f"{number}.lock", "a")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the kernel frees it if we die
            except BlockingIOError:
                handle.close(); continue
            with handle:
                started = time.monotonic()
                passed, output = run(cwd, script, state["max_minutes"])
                return passed, output, started - begin, time.monotonic() - started
        time.sleep(0.1)  # ponytail: polling; a fair FIFO queue only if starvation shows up


def record_gate(entry, waited, ran):
    entry["queue_wait_seconds"] = round(entry.get("queue_wait_seconds", 0) + waited, 3)
    entry["gate_seconds"] = round(ran, 3)


def starter_gate(checkout):
    checkout, checks = Path(checkout), []
    if any((checkout / "tests").glob("*.py")): checks.append(("tests", "python3 -m unittest discover -s tests"))
    if (checkout / "package.json").is_file(): checks.append(("npm-test", "npm test"))
    makefile = checkout / "Makefile"
    if makefile.is_file() and re.search(r"^test:", makefile.read_text(encoding="utf-8"), re.M): checks.append(("make-test", "make test"))
    lines = ["#!/usr/bin/env bash", "# Factory gate: the last line must be exactly GATES: PASS."]
    lines += [f'{cmd} || {{ echo "GATES: FAIL {name}"; exit 1; }}' for name, cmd in checks]
    return "\n".join([*lines, 'echo "GATES: PASS"'])


# --- Tick steps -------------------------------------------------------------------

def swap_files(checkout, old, new):
    """Move a checkout's files and index from commit `old` to `new`; False, and nothing moved, when local changes are in
    the way."""
    git("update-index", "-q", "--refresh", cwd=checkout, timeout=300)  # read-tree trusts the index's file times
    return git("read-tree", "-m", "-u", old, new, cwd=checkout, timeout=300) is not None


def set_branch(checkout, branch, old, new):
    """Point `branch` at `new`, only from `old`. --no-deref: a branch made a symbolic ref to main must not move main."""
    return git("update-ref", "--no-deref", "-m", "factory", f"refs/heads/{branch}", new, old, cwd=checkout) is not None


def move_branch(checkout, branch, old, new):
    """Move `branch` from `old` to `new` with the files of the checkout it is on: True when done, False when the branch
    was not at `old`, None when local changes are in the way. The branch moves by name: git merge and git reset move
    whatever is checked out, and an agent or a person can switch that at any moment, to main too."""
    if not swap_files(checkout, old, new): return None
    moved = set_branch(checkout, branch, old, new)
    if not (moved and git("branch", "--show-current", cwd=checkout) == branch):  # these files are not its branch's
        staged = set(changed_paths(checkout, "--cached", "HEAD") or [])
        if staged & set(changed_paths(checkout, old, new) or []): swap_files(checkout, new, old)  # else someone committed them
    return moved


def remove_tree(path):
    if WINDOWS: windows.remove_tree(path)
    else: shutil.rmtree(path, ignore_errors=True)


@contextmanager
def checkout_at(state, commit):
    """A throwaway checkout of `commit` in the state dir: nothing left in it reaches a branch. ValueError when
    git cannot make it."""
    checkout, tree = state["integration_checkout"], Path(state["state_dir"]) / "measure"
    git("worktree", "remove", "--force", str(tree), cwd=checkout, timeout=300)  # left by a tick that died
    remove_tree(tree)  # git leaves a folder it has no record of; add --force clears a stale record
    if git("worktree", "add", "--force", "--detach", str(tree), commit, cwd=checkout, timeout=300) is None:
        raise ValueError(f"could not check out {commit[:12]}")
    try: yield tree
    finally: git("worktree", "remove", "--force", str(tree), cwd=checkout, timeout=300)


def measure(state, command, commit):
    """The climb's score at `commit`: the metric command run in a build slot, in a throwaway checkout (the worker
    can write its own tree and the ledger). The one number on the last line it prints; None when it fails,
    times out or prints anything else.
    ponytail: one run; repeat and take the median if a noisy metric holds good climbs (a hold costs one approve)."""
    try:
        with checkout_at(state, commit) as tree:
            ran, stdout, *_ = queued_gate(state["state_dir"], tree, command, run_metric)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    lines = stdout.strip().splitlines()
    numbers = re.findall(r"-?\d+(?:\.\d+)?", lines[-1]) if ran and lines else []
    return float(numbers[0]) if len(numbers) == 1 else None


def current_climb(state):
    """climb_spec of the approved climb file on the integration branch; ValueError when it cannot score a climb."""
    found = approved_climb(state["integration_checkout"], state["feature"])
    return climb_spec(found[1] if found else {})


def climb_baseline(state, entry):
    """Before a climb's worker starts: check the factory can score it at the integration tip. A needs-you reason
    when the climb file or its command cannot; a requeue then tries again at the new tip."""
    if git("branch", "--show-current", cwd=entry["worktree"]) != entry["branch"]: return f"worktree is not on {entry['branch']}"
    if "baseline" in entry: return None  # checked when this climb first started
    try:
        command = current_climb(state)[0]
        # A climb requeued after a fix on the integration branch starts from that fix; a no-op otherwise.
        own, tip = (git("rev-parse", f"refs/heads/{b}", cwd=entry["worktree"]) for b in (entry["branch"], state["integration_branch"]))
        if own != tip and git("merge-base", "--is-ancestor", own, tip, cwd=entry["worktree"]) is not None:
            move_branch(entry["worktree"], entry["branch"], own, tip)
    except (ValueError, subprocess.TimeoutExpired) as error:
        return str(error)
    score = measure(state, command, state["integration_branch"])
    if score is None: return f"climb metric gave no number on {state['integration_branch']}"
    entry["baseline"] = score  # for `status`; climb_hold measures again and never reads it
    return None


def changed_paths(checkout, *args):
    """The paths a git diff names, exactly as they are (no quoting) and with both ends of a move; None when git fails."""
    listed = git("diff", SUBMODULES, "--name-status", "-z", "--no-renames", *args, cwd=checkout)
    return None if listed is None else listed.split("\0")[1::2]


def climb_hold(state, entry):
    """A needs-you reason when the climb touched its harness, or the factory's own runs of the metric (where
    the climb branched off, then at its tip) show no gain; never the worker's word or the ledger's."""
    checkout, shown = state["integration_checkout"], lambda score: "no number" if score is None else f"{score:g}"
    try: command, lower, harness = current_climb(state)
    except ValueError as error: return str(error)
    base, tip = entry["base"], entry["tip"]
    changed = changed_paths(checkout, base, tip, "--", *harness) if harness else []
    if changed is None: return "could not compare the climb with the integration branch"
    if changed: return f"climb changed its harness: {', '.join(changed[:3])}"
    entry["baseline"], entry["final"] = before, after = measure(state, command, base), measure(state, command, tip)
    if None not in (before, after) and (after < before if lower else after > before): return None
    return (f"climb did not improve its metric: {shown(before)} -> {shown(after)} "
            f"({'lower' if lower else 'higher'} is better)")


def joined(cwd, head, base, target, branch):
    """(the commit that has both, None): one of the two when it contains the other, else a new merge commit; or (None, why
    git cannot make one). It moves no branch and touches no files."""
    contains = lambda one, other: git("merge-base", "--is-ancestor", other, one, cwd=cwd) is not None
    if contains(head, base): return head, None
    if contains(base, head): return base, None
    merge = subprocess.run(["git", "merge-tree", "--write-tree", head, base], cwd=cwd, encoding="utf-8", errors="replace",
                           capture_output=True, timeout=300)
    if merge.returncode == 1: return None, "merge conflict"
    if merge.returncode == 129: return None, "the factory needs git 2.38 or newer"  # its usage text: the option is unknown
    tip = merge.returncode == 0 and git("commit-tree", merge.stdout.strip(), "-p", head, "-p", base,
                                        "-m", f"Merge branch '{target}' into {branch}", cwd=cwd)
    return (tip, None) if tip else (None, f"could not merge {target} into the ticket branch")


def gate_ticket(state, entry, persist):
    """Return a needs-you reason, or None when the ticket branch, brought up to the integration tip, is clean
    and passes its gate. The tree that is gated is then the tree that merges: tickets that each pass alone
    cannot break the integration branch together. `checking` lists the commits it may start from: what the worker
    reported, or what a tick was checking when it died."""
    worktree, target = entry["worktree"], state["integration_branch"]
    head = git("rev-parse", "HEAD", cwd=worktree)
    if len(entry.get("checking") or []) == 2 and head == entry["checking"][0] and head != entry["checking"][1]:
        if changed_paths(worktree, "--cached", entry["checking"][1]) == []:  # a tick died in this join, files first
            swap_files(worktree, entry["checking"][1], head)
    if git("status", SUBMODULES, "--porcelain", cwd=worktree) != "":
        return "uncommitted changes in the worktree"
    if git("branch", "--show-current", cwd=worktree) != entry["branch"]:  # the gate would test a tree that never merges
        return f"worktree is not on {entry['branch']}"
    if entry.get("checking") and head not in entry["checking"]: return MOVED
    entry["base"] = base = git("rev-parse", f"refs/heads/{target}", cwd=worktree)  # the merge lands on this commit or not at all
    # The factory makes the joined commit itself from those two; the worker's branch only moves forward to it. So a
    # commit or a reset of the worker's is never taken for the join.
    entry["tip"], problem = joined(worktree, head, base, target, entry["branch"])
    if problem: return problem
    entry["checking"] = [head, entry["tip"]]
    persist()  # should this tick die, the next one starts from these commits only
    if head != entry["tip"]:
        moved = move_branch(worktree, entry["branch"], head, entry["tip"])
        if moved is None: return f"could not merge {target} into the ticket branch"
    if (git("rev-parse", "HEAD", cwd=worktree) != entry["tip"] or git("branch", "--show-current", cwd=worktree) != entry["branch"]):
        return MOVED
    # the integration branch's script: the worker can rewrite the ticket branch's copy
    passed, output, waited, ran = queued_gate(state["state_dir"], entry["worktree"],
                                              Path(state["integration_checkout"]) / GATES)
    record_gate(entry, waited, ran)
    if passed:  # the gate ran in the worker's own tree: it vouches for the commit only if the tree still is that commit
        if git("rev-parse", "HEAD", cwd=worktree) != entry["tip"]: return MOVED
        changed = git("status", SUBMODULES, "--porcelain", cwd=worktree)
        if changed is None: return "could not check the worktree after its gate"
        return f"files changed while the gate ran: {', '.join(row[2:].strip() for row in changed.splitlines()[:3])}" if changed else None
    return "gate timed out on the ticket branch" if "GATES: FAIL timeout" in output else "gates failed on the ticket branch"


def control_files(state, entry):
    """A needs-you reason when the ticket changes files that steer the factory or later agents, else None."""
    changed = changed_paths(state["integration_checkout"], entry["base"], entry["tip"])
    if changed is None: return "could not list the ticket's changes"
    hits = [p for p in changed if CONTROL_DIRS & set(p.lower().split("/")) or p.lower().split("/")[-1] in CONTROL_FILES
            or p.lower().startswith(".scratch/")]  # every feature's tickets: a queued one is built from them later
    return f"changes workflow control files: {', '.join(hits[:3])}" if hits else None


def slice_hold(state, ticket, entry):
    """A needs-you reason when the ticket changes files its area does not own, or more lines than a person can
    review, else None. Approving it is the exception: asking first, instead of editing next door."""
    checkout, span = state["integration_checkout"], (entry["base"], entry["tip"])
    but = lambda globs: [":(top)", *(f":(top,exclude,glob){g}" for g in globs)]
    try: rules = factory_rules(checkout)
    except ValueError as error: return str(error)
    if rules.get("areas"):
        owned = rules["areas"].get(ticket["area"])
        if not owned: return f"ticket names no known area: {ticket['area']}"
        outside = changed_paths(checkout, *span, "--", *but(owned))
        if outside is None: return "could not list the ticket's changes"
        if outside: return f"changes files outside its area {ticket['area']}: {', '.join(outside[:3])}"
    if rules.get("max_lines"):
        rows = git("diff", SUBMODULES, "--numstat", "--no-renames", *span, "--", *but(rules.get("tests", TEST_GLOBS)), cwd=checkout)
        if rows is None: return "could not count the ticket's changes"
        rows = [row.split("\t") for row in rows.splitlines()]
        binary = [name for added, _, name in rows if added == "-"]
        if binary: return f"cannot count the lines of a binary file: {', '.join(binary[:3])}"
        lines = sum(int(added) + int(removed) for added, removed, _ in rows)
        if lines > rules["max_lines"]: return f"{lines} changed lines outside tests, limit {rules['max_lines']}: split it"
    return None


def proof_hold(state, ticket, entry):
    """A needs-you reason unless the ticket's proof fails without the change and passes with it, else None. The
    factory runs both itself: the old code with the ticket's tests, then the commit that will merge.
    Both outputs are kept in proofs/<ticket>.txt for the reviewer and the person."""
    checkout, tip = state["integration_checkout"], entry["tip"]
    try: rules = factory_rules(checkout)
    except ValueError as error: return str(error)
    if not rules.get("proof"): return None
    command = proof_command(ticket)
    if command is None: return "ticket names no proof command"
    if not command: return None
    base, kept = entry["base"], []
    def run(commit, tests=()):
        with checkout_at(state, commit) as tree:
            for change, files in tests:
                if files and git("--literal-pathspecs", *change, "--", *files, cwd=tree) is None:
                    raise ValueError("could not add the tests")
            code, output, *_ = queued_gate(state["state_dir"], tree, command, run_proof)
        kept.append(f"$ {command}\n# {commit}{' plus the tests of ' + tip if tests else ''}\n{output[-4000:]}\n# exit {code}\n")
        save_text(proof_file(state, ticket["id"]), "\n".join(kept))
        if code in (None, 126, 127): raise ValueError(f"proof {'timed out' if code is None else 'could not run'}")
        return code
    try:
        globs = [f":(top,glob){g}" for g in rules.get("tests", TEST_GLOBS)]
        written, deleted = (changed_paths(checkout, f"--diff-filter={kind}", base, tip, "--", *globs) for kind in "dD")
        if written is None or deleted is None: return "could not list the ticket's tests"
        # the same tests on both sides: a failing one that the ticket deletes proves nothing
        tests = [(("checkout", tip), written), (("rm", "-q"), deleted)]
        if run(base, tests) == 0: return "proof already passes without the change"
        return None if run(tip) == 0 else "proof fails with the change"
    except (OSError, ValueError, subprocess.TimeoutExpired) as error: return str(error)


def ticket_named(state, name):
    """A ticket (or the climb) as the integration branch has it, the only copy to trust, or None."""
    if name == CLIMB: return climb_ticket(state)
    return next((t for t in tickets(integration_checkout(state), state["feature"]) if t["id"] == name), None)


def review_ticket(state, name, entry):
    """(needs-you reason or None, whether it is findings a worker can fix). The factory starts the reviewer itself,
    from the integration branch's review.sh, in a throwaway checkout of the exact commit about to merge: it wrote
    none of the code, and a fix always comes back here as a new commit. The last line must be REVIEW: PASS <code>
    (or FAIL). The code is made now, after the ticket's commands ran, so neither the change nor its proof can print it.
    The answer is kept in reviews/ with the factory's own last line, so a refusal also outlives a crash.
    ponytail: runs under the tick lock like the gate; review outside it if waiting reviews ever cap the merge rate."""
    checkout, tip, found = state["integration_checkout"], entry["tip"], ticket_named(state, name)
    script = Path(checkout) / REVIEW_SCRIPT
    if not script.is_file(): return None, False
    kept, refusal = Path(state["state_dir"]) / "reviews" / f"{name}-{tip}.md", f"factory: refused {tip}"
    if tip == entry.get("refused"):  # asking again until a reviewer says yes is not a fix
        return f"nothing changed since the review refused it: {entry.get('findings')}", False
    if not (kept.is_file() and kept.read_text(encoding="utf-8").rstrip().endswith(refusal)):
        code = secrets.token_hex(8)
        try:
            if not found: raise ValueError("no ticket file")
            with checkout_at(state, tip) as tree:
                stdout, stderr, status = run_bash([slashed(script), slashed(found["path"]), entry["base"], tip,
                                                   slashed(proof_file(state, name)), code], tree, state["max_minutes"])
        except (OSError, ValueError, subprocess.TimeoutExpired) as error: return f"review could not run: {error}", False
        last = (stdout.strip().splitlines() or [""])[-1].strip()
        verdict = {f"REVIEW: PASS {code}": "passed", f"REVIEW: FAIL {code}": "refused"}.get(last, "no verdict on")
        if verdict == "passed" and status != 0: verdict = "no verdict on"
        save_text(kept, f"{stdout}{stderr}\nfactory: {verdict} {tip}\n")
        if verdict == "passed": return None, False
        if verdict != "refused": return f"review gave no verdict: {kept}", False
    entry.update(refused=tip, findings=str(kept))
    return f"review found problems: {kept}", True


def integration_checkout(state):
    checkout, target = state["integration_checkout"], state["integration_branch"]
    current = git("branch", "--show-current", cwd=checkout)
    if current != target or current in PROTECTED:
        raise ValueError(f"Integration checkout is on {current!r}, not {target!r}; refusing to merge")
    return checkout


def in_the_way(checkout, base, made, kinds="12u?!"):
    """The merge's files that have local changes (staged or not) or an untracked or ignored file in their place in the
    checkout: one of that name, a folder with files where a file goes, or a file where a folder goes.
    `kinds`: the rows of git status that count; "?!" for untracked and ignored files only."""
    changed = changed_paths(checkout, base, made)
    rows = git("status", SUBMODULES, "--porcelain=v2", "-z", "--no-renames", "--untracked-files=normal", "--ignored",
               cwd=checkout, timeout=300)
    if changed is None or rows is None: return ["git could not list them"]
    # "? path", "! path", or fields and then the path; a folder of untracked files is one row that ends in /
    # in lower case: macOS and Windows ignore it
    local = {(row[2:] if row[0] in "?!" else row.split(" ", 10 if row[0] == "u" else 8)[-1]).lower()
             for row in rows.split("\0") if row and row[0] in kinds}

    def taken(path):
        name, above = path.lower(), [parent.as_posix() for parent in PurePosixPath(path).parents][:-1]
        if name in local or any(p.startswith(name + "/") for p in local) or any(p.lower() in local for p in above): return True
        if not any(p.lower() + "/" in local for p in above): return False
        # inside a folder of untracked files: only what really is there counts
        return os.path.lexists(Path(checkout) / path) or any(
            os.path.lexists(there := Path(checkout) / p) and (there.is_symlink() or not there.is_dir()) for p in above)
    return [p for p in changed if taken(p)]


def merge_ticket(state, entry, persist):
    """Merge into the integration branch; return a needs-you reason, or None when merged. The merge commit is made
    first, with the checked commit's own tree, and the branch is moved to it by name and only from the commit it was
    checked against: whatever lands is what was checked, on that branch, or nothing."""
    checkout, target, base, tip = integration_checkout(state), state["integration_branch"], entry["base"], entry["tip"]
    if git("rev-parse", f"refs/heads/{entry['branch']}", cwd=checkout) != tip: return MOVED
    if tip == base: return None  # a ticket that changed nothing
    if git("rev-parse", f"refs/heads/{target}", cwd=checkout) != base:
        return f"{target} moved during the gate"  # approve or requeue gates the new tip
    made = git("commit-tree", f"{tip}^{{tree}}", "-p", base, "-p", tip, "-m", f"Merge branch '{entry['branch']}' into {target}",
               cwd=checkout)
    if made is None: return "could not make the merge commit"
    try:
        if paths := in_the_way(checkout, base, made):  # moving the files back would lose them
            return f"local changes in the integration checkout are in the way: {', '.join(paths[:3])}"
        entry["landing"] = made
        persist()  # how the next tick knows this merge, should this one die in it
        done = move_branch(checkout, target, base, made)
    except subprocess.TimeoutExpired:
        if merge_landed(state, entry): return None
        if entry.get("landing"): undo_landing(state, entry)
        return "merge timed out"
    return None if done else "merge conflict" if done is None else f"{target} moved during the gate"


def valid(state, ticket, entry):
    """The ledger is worker-writable: act only on this ticket's own worktree and branch."""
    worktree = Path(entry["worktree"]).resolve()
    if entry["branch"] != branch_name(state, ticket): return False
    if state.get("runner") == "ao":
        actual = branch_worktree(state["integration_checkout"], entry["branch"])
        return (actual is not None and Path(actual).resolve() == worktree
                and worktree != Path(state["integration_checkout"]).resolve())
    return worktree == Path(new_entry(state, ticket, "", "")["worktree"]).resolve()


def merge_landed(state, entry):
    """The merge a tick died in is on the integration branch, whatever the worker's branch did since."""
    return bool(entry.get("landing")) and git("merge-base", "--is-ancestor", entry["landing"],
        f"refs/heads/{state['integration_branch']}", cwd=state["integration_checkout"]) is not None


def undo_landing(state, entry):
    """Forget a merge that died before its branch moved, and take back the files it had staged: the merge started only
    because nobody had changes there. Left alone, for the next merge to name, when the branch or the checkout has moved on,
    the files differ, or files that git does not track are there now."""
    checkout, target, base, made = state["integration_checkout"], state["integration_branch"], entry["base"], entry.pop("landing")
    merge, unlike = changed_paths(checkout, base, made), changed_paths(checkout, "--cached", made)
    if (merge and unlike is not None and not set(merge) & set(unlike) and git("branch", "--show-current", cwd=checkout) == target
            and git("rev-parse", f"refs/heads/{target}", cwd=checkout) == base and not in_the_way(checkout, base, made, "?!")):
        swap_files(checkout, made, base)


def drop_empty(path):
    """Remove a folder tree that has no files left, waiting a moment for a process that is ending; False when it stays.
    A link to a folder counts as a file: os.walk may follow one (a junction) out of the tree."""
    def link(folder):
        try: return getattr(os.lstat(folder), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or os.path.islink(folder)
        except FileNotFoundError: return False
    for _ in range(20):
        found = []
        if link(path): return False
        for folder, folders, files in os.walk(path):
            if files or any(link(os.path.join(folder, name)) for name in folders): return False
            found.append(folder)
        for folder in reversed(found):
            try: os.rmdir(folder)
            except OSError: pass
        if not os.path.exists(path): return True
        time.sleep(0.25)
    return False


def worktree_record(repo, path):
    """What git has on file for the worktree at `path`: HEAD, branch or detached, locked; {} when there is none.
    ValueError when git cannot say."""
    listed = git("worktree", "list", "--porcelain", cwd=repo)
    if listed is None: raise ValueError("git could not list the worktrees")
    for block in listed.split("\n\n"):
        record = dict((line.split(" ", 1) + [""])[:2] for line in block.splitlines())
        if record.get("worktree") and Path(record["worktree"]).resolve() == Path(path).resolve(): return record
    return {}


def keep_loose_commits(repo, path, branch, out):
    """Make a branch for commits on a worktree's detached HEAD, which would be lost with it or by a checkout. ValueError
    when it cannot be made: then nothing may be removed."""
    record = worktree_record(repo, path)
    head = record.get("HEAD")
    if "detached" not in record or git("for-each-ref", "--contains", head, "refs/heads", cwd=repo): return
    name = f"{branch}-left-{head[:10]}"
    git("branch", name, head, cwd=repo)
    if git("rev-parse", f"refs/heads/{name}", cwd=repo) != head: raise ValueError(f"could not save the commits on no branch as {name}")
    out.append(f"commits of {branch} that were on no branch are kept on {name}")


def clean_up(state, ticket, entry, out):
    """Stop a merged ticket's worker and remove its worktree, but never the only copy of work: commits on no branch get
    one (in stop), force is decided after the worker has stopped, and what is not safe to remove stays and is named."""
    review, checkout, tree = ticket == REVIEW, state["integration_checkout"], Path(entry["worktree"])
    try:
        if not stop(state, entry, out): raise ValueError(f"worker {entry['worker_handle']} did not stop; {close_hint(entry['worker_handle'])}")
        # a review's own branch is throwaway; anything its worktree holds on another branch is not
        force = review and tree.is_dir() and git("branch", "--show-current", cwd=tree) == entry["branch"]
        # without --force git keeps a worktree with changes: work a worker left after its report
        if git("worktree", "remove", *(["--force"] if force else []), str(tree), cwd=checkout, timeout=300) is None and tree.exists():
            if worktree_record(checkout, tree): raise ValueError("it has changes that did not merge")
            # git found it clean and dropped it, but a process that is still ending holds the folder (Windows)
            if not drop_empty(tree): raise ValueError("it is merged, but its folder is still in use or has new files")
    except (ValueError, subprocess.TimeoutExpired) as error:
        out.append(f"worktree for {ticket} kept: {error}: {tree}")
        return
    if state.get("runner") == "ao" or review:  # merged work lives on the integration branch; drop the local claim branch
        git("branch", "-D" if review else "-d", entry["branch"], cwd=checkout)


def land(state, ledger, ticket, entry, out, hold=None, accepted=None):
    """Gate, review, then merge; a failure or a reason from `hold()` leaves the ticket in needs-you, except that
    the first review with findings sends it back to its worker once. `accepted` is a refused commit whose findings
    the person accepts: it merges without another review only as that very commit, so not once newer work had to be
    joined into it. Returns True when merged."""
    review = ticket == REVIEW  # nothing to gate or merge: its findings are a file in the state dir
    reason, fixable = None if valid(state, ticket, entry) else "ledger entry failed validation", False
    persist = lambda: save(Path(state["state_dir"]) / "ledger.json", ledger)
    if not reason and not review and not merge_landed(state, entry):
        if entry.get("landing"): undo_landing(state, entry)
        reason = (None if Path(entry["worktree"]).is_dir() else "worktree missing") or gate_ticket(state, entry, persist) or (hold and hold())
        if not reason and accepted != entry["tip"]: reason, fixable = review_ticket(state, ticket, entry)
        reason = reason or merge_ticket(state, entry, persist)
    for key in ("checking", "landing"): entry.pop(key, None)  # settled, one way or the other
    if fixable and not entry.get("review_rounds"):
        entry["review_rounds"] = 1
        move(entry, "ready", reason)  # the next start relaunches the worker with the findings
        out.append(f"{ticket} back to its worker: {reason}")
        return False
    if reason:
        move(entry, "needs-you", reason)
        out.append(f"{ticket} needs you: {reason}")
        return False
    move(entry, "merged")
    persist()  # before the cleanup: an "approved" entry without its worktree could never be checked again
    if not review and git("rev-parse", f"refs/heads/{entry['branch']}", cwd=state["integration_checkout"]) != entry["tip"]:
        out.append(f"{ticket}: later commits on {entry['branch']} did not merge; the branch is kept")
    card(state, ticket, entry, out)  # before the worktree, and with it the Orca card, goes away
    clean_up(state, ticket, entry, out)
    out.append(f"final review done: {review_file(state)}" if review else f"merged {ticket} into {state['integration_branch']}")
    if state.get("ping_merges") and not review:  # a queued feature: the person asked to hear about each ticket it builds
        ping(state, f"BUILT: {state['feature']} {ticket} merged into {state['integration_branch']}", out)
    return True


def merge_approved(state, ledger, out):
    for ticket, entry in ledger.items():
        if entry["state"] != "approved" and not entry.get("landing"): continue
        try:
            if entry["state"] == "approved" or merge_landed(state, entry): merge_one(state, ledger, ticket, entry, out)
            else:  # the person's approval died before it landed
                undo_landing(state, entry)
                entry.pop("checking", None)
                out.append(f"{ticket}: the last merge was interrupted; approve it again")
        except (OSError, subprocess.SubprocessError) as error:  # one ticket never stops the tick for the others
            out.append(f"{ticket}: {error}")
            if entry["state"] == "approved":
                for key in ("checking", "landing"): entry.pop(key, None)
                move(entry, "needs-you", f"could not be checked: {error}")


def merge_one(state, ledger, ticket, entry, out):
    if ticket == REVIEW:  # the reviewer found nothing that needs the person
        if land(state, ledger, ticket, entry, out):
            ping(state, f"BUILT: final review of {state['feature']} is in, nothing needs you: {review_file(state)}", out)
        return
    found = ticket_named(state, ticket)
    radius = found["radius"] if found else "high"
    land(state, ledger, ticket, entry, out, lambda: (  # run once the entry is validated and its gate has passed
        control_files(state, entry)
        or (climb_hold(state, entry) if ticket == CLIMB else found and (slice_hold(state, found, entry) or proof_hold(state, found, entry)))
        or ("high blast radius: waiting for approval" if radius == "high" else None)))


def worker_brief(state, ticket, worktree, findings=None):
    path = Path(worktree) / Path(ticket["path"]).relative_to(state["integration_checkout"])
    kind = ("climb brief). Climb file" if ticket["id"] == CLIMB else "worker brief). Ticket")
    return (f"Use the aew-factory skill ({kind}: {path}. Ticket id: {ticket['id']}. "
            f"Gate: {workflow_command('gate', '--ticket', ticket['id'], '--project', worktree)}. "
            f"Report: {workflow_command('report', ticket['id'], 'approved', '--detach', '--project', worktree)}"
            f' --slowed-by "<one line>" (blocked instead of approved, plus --reason "<one line>", if stuck).' + IN_BASH
            + (f" An independent review refused your last commit: fix what {findings} lists, nothing else." if findings else ""))


def review_brief(state, entry, out):
    """The reviewer's prompt, pinned to the commit its worktree is at: the next feature may merge on top meanwhile."""
    worktree = entry["worktree"]
    branch, on = entry["branch"], lambda: git("branch", "--show-current", cwd=worktree)
    try:  # a requeued review sees the fixes; its branch is throwaway, so whatever the last reviewer left on it goes
        if on() != branch:  # what it holds of another branch is not throwaway
            if git("status", SUBMODULES, "--porcelain", cwd=worktree) != "":
                raise ValueError(f"{worktree} is not on {branch} and has changes; commit or discard them, then requeue")
            keep_loose_commits(worktree, worktree, branch, out)
            git("checkout", "-q", branch, cwd=worktree, timeout=300)
        own, tip = (git("rev-parse", f"refs/heads/{name}", cwd=worktree) for name in (branch, state["integration_branch"]))
        ready = (on() == branch and tip and git("read-tree", "--reset", "-u", tip, cwd=worktree, timeout=300) is not None
                 and set_branch(worktree, branch, own, tip))
    except subprocess.TimeoutExpired: ready = False
    if not ready: raise ValueError(f"could not bring the review worktree to {state['integration_branch']}")
    return (f"Use the aew-factory skill (final review brief) for {state['feature']} on {state['integration_branch']} "
            f"up to commit {tip}; write findings to {review_file(state)}. "
            f"Gate: {workflow_command('gate', '--ticket', REVIEW, '--project', worktree)}. "
            f"Report: {workflow_command('report', REVIEW, 'approved', '--detach', '--project', worktree)}"
            f' --slowed-by "<one line>" (blocked instead of approved, plus --reason "<one line>", '
            "when a finding needs the person)." + IN_BASH)


def branch_name(state, ticket): return f"factory/{state['feature']}-{ticket}"


def new_entry(state, ticket, status, started_at):
    return {"state": status, "branch": branch_name(state, ticket),
            "worktree": str(Path(state["state_dir"]) / "worktrees" / f"{state['feature']}-{ticket}"),
            "worker_handle": None, "started_at": started_at, "turns": 0, "queue_wait_seconds": 0, "gate_seconds": 0,
            "slowed_by": None, "reason": None, "history": [{"at": now(), "state": status}]}


def make_branch(state, branch):
    """Branch from the integration tip, pushed when a remote exists; False when someone else has it."""
    checkout = state["integration_checkout"]
    if git("branch", branch, state["integration_branch"], cwd=checkout) is None:
        return False
    remote = git("remote", cwd=checkout)
    if remote and git("push", remote.splitlines()[0], branch, cwd=checkout, timeout=300) is None:
        git("branch", "-D", branch, cwd=checkout)
        return False  # push rejected: someone else claimed it
    return True


def add_worktree(state, entry, ticket):
    try: added = git("worktree", "add", entry["worktree"], entry["branch"], cwd=state["integration_checkout"], timeout=300)
    except subprocess.TimeoutExpired: added = None
    if added is None: raise ValueError(f"Could not create worktree for {entry['branch']}")
    save(ticket_marker(entry["worktree"]), {"ticket": ticket, "state_dir": state["state_dir"]})


def claim(state, ledger, ticket):
    """Make the claim branch, persist the entry, add the worktree and marker; None when already claimed."""
    entry = new_entry(state, ticket["id"], "working", now())
    if not make_branch(state, entry["branch"]):
        return None
    ledger[ticket["id"]] = entry
    save(Path(state["state_dir"]) / "ledger.json", ledger)  # persist before the worktree so a crash cannot strand the claim
    if state.get("runner") != "ao": add_worktree(state, entry, ticket["id"])  # AO makes it in launch()
    return entry


def refuse(state, ticket, entry, reason, out):
    """Stop a worker Orca runs in bypass (or cannot show us), park its ticket and pause the factory."""
    stopped = stop(state, entry, out)
    move(entry, "needs-you", reason)
    state["mode"] = "paused"
    out.append(f"{ticket} needs you: {reason}; factory paused")
    if not stopped: out.append(f"worker {entry['worker_handle']} did not stop; {close_hint(entry['worker_handle'])}")


def launch(state, entry, ticket, out, started=None):
    """Launch the worker; park the ticket on launch failure or an unallowed bypass launch."""
    try:
        ao_runner = state.get("runner") == "ao"
        if ao_runner: ao_attach(state, entry, ticket["id"], out)  # AO makes the worktree; its session waits for the brief
        reason = climb_baseline(state, entry) if ticket["id"] == CLIMB else None
        if reason:
            move(entry, "needs-you", reason)
            out.append(f"{ticket['id']} needs you: {reason}")
            return
        brief = review_brief(state, entry, out) if ticket["id"] == REVIEW else worker_brief(state, ticket, entry["worktree"],
                                                                                              entry.get("findings"))
        if ao_runner: ao_send(entry["worker_handle"], brief)
        else: entry["worker_handle"] = launch_worker(entry["worktree"], brief)
    except ValueError as error:
        move(entry, "needs-you", f"worker launch failed: {error}")
        out.append(f"{ticket['id']} needs you: worker launch failed")
        return
    out.append(started or f"claimed {ticket['id']} on {entry['branch']}")
    reason = None if state["allow_bypass"] else bypass_problem(entry["worker_handle"])
    if reason: refuse(state, ticket["id"], entry, reason, out)


def relaunch(state, entry, ticket, out):
    """Start a fresh worker for a requeued ticket in its existing branch and worktree; False when it is gone.
    A leftover claim gets its worktree now: on its branch, or on a fresh claim when the branch is gone."""
    if entry.get("leftover"):
        branch = entry["branch"]
        gone = git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", cwd=state["integration_checkout"]) is None
        if gone and not make_branch(state, branch):
            move(entry, "needs-you", "already claimed")
            out.append(f"{ticket['id']} needs you: already claimed")
            return False
        if state.get("runner") != "ao": add_worktree(state, entry, ticket["id"])
        del entry["leftover"]
    try:
        if state.get("runner") == "ao": ao_attach(state, entry, ticket["id"], out)  # restore its session, or a new one
        counters(entry["worktree"], reset=True)
    except (OSError, ValueError) as error:  # nothing to relaunch into
        move(entry, "needs-you", "worktree missing")
        out.append(f"{ticket['id']} needs you: worktree missing ({error})")
        return False
    entry.update(started_at=now(), turns=0, queue_wait_seconds=0, reported=None)  # caps count this run only
    move(entry, "working")
    launch(state, entry, ticket, out, started=f"relaunched {ticket['id']} in its worktree")
    return True


def startable(state, ledger):
    """Ready tickets this mode may start: all in running, the wave's in once, none otherwise."""
    if state["mode"] == "running": return ready_tickets(state, ledger)
    if state["mode"] == "once": return [t for t in ready_tickets(state, ledger) if t["id"] in state["wave"]]
    return []


def held(state, ledger):
    """Back-pressure: enough tickets wait on the person (needs-you or capped) that nothing new starts."""
    return sum(e["state"] in ("needs-you", "capped") for e in ledger.values()) >= state["stop_if_waiting"]


def started_today(state, ledger):
    """Tickets started today (UTC), with those of the features this factory finished earlier today."""
    today = now()[:10]
    return ((state.get("carried_starts") or {}).get(today, 0)
            + sum(e["started_at"][:10] == today for t, e in ledger.items() if t != REVIEW))


def free_room(state, ledger):
    """How many tickets may start now: concurrency minus working, within the UTC daily cap; none when held."""
    if held(state, ledger): return 0
    working = sum(e["state"] == "working" for e in ledger.values())
    return min(state["concurrency"] - working, state["daily_ticket_cap"] - started_today(state, ledger))


def unreadable_tickets(state, ledger):
    """Tickets this mode would start or wait on, but whose "Blocked by" nobody can read."""
    if state["mode"] not in ("running", "once"): return []
    return [t for t in tickets(state["integration_checkout"], state["feature"]) if t["blocked_by"] is None
            and (ledger[t["id"]]["state"] == "ready" if t["id"] in ledger else t["status"] == "ready-for-agent")]


def hold_unreadable(state, ledger, out):
    """A ticket that would start but for a "Blocked by" nobody can read goes to the person: without an entry it would
    wait unseen while the feature is called done. Requeued with a readable line, it is a fresh ticket again."""
    for key, entry in list(ledger.items()):
        if entry.get("unreadable") and entry["state"] == "ready": del ledger[key]
    for ticket in unreadable_tickets(state, ledger):
        key, reason = ticket["id"], f"{unreadable(ticket)}; fix the ticket file, then requeue"
        if key in ledger: move(ledger[key], "needs-you", reason)
        else: ledger[key] = {**new_entry(state, key, "needs-you", ""), "reason": reason, "unreadable": True}
        out.append(f"{key} needs you: {reason}")


def start_tickets(state, ledger, out):
    hold_unreadable(state, ledger, out)
    state["held"] = held(state, ledger)
    mode, room = state["mode"], free_room(state, ledger)
    for ticket in startable(state, ledger):
        if room <= 0 or state["mode"] != mode:  # launch() may pause the factory (bypass)
            break
        if ticket["id"] in ledger:  # requeued: its branch and worktree already exist
            if relaunch(state, ledger[ticket["id"]], ticket, out): room -= 1
            continue
        if git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name(state, ticket['id'])}",
               cwd=state["integration_checkout"]) is not None:  # a crashed or foreign claim: show it, once
            ledger[ticket["id"]] = {**new_entry(state, ticket["id"], "needs-you", ""), "reason": LEFTOVER, "leftover": True}
            out.append(f"{ticket['id']} needs you: {LEFTOVER}")
            continue
        entry = claim(state, ledger, ticket)
        if entry is None:
            out.append(f"{ticket['id']} already claimed")
        else:
            room -= 1
            launch(state, entry, ticket, out)


def reconcile(state, ledger, out):
    """Tick step 1: a working ticket whose worker is gone without reporting is interrupted;
    without --allow-bypass, one Orca now shows in bypass (or cannot show) is stopped and the factory pauses."""
    for ticket, entry in ledger.items():
        if (entry["state"] != "working" or not entry["worker_handle"]
                or report_file(state["state_dir"], ticket).is_file()):  # reported since this tick began: file it next tick
            continue
        try: alive = worker_alive(entry["worker_handle"])
        except (ValueError, OSError, subprocess.SubprocessError): continue  # check again next tick
        if not alive:
            move(entry, "interrupted", "worker exited without reporting")
            out.append(f"interrupted {ticket}: worker exited without reporting")
        elif not state["allow_bypass"] and (reason := bypass_problem(entry["worker_handle"])):
            refuse(state, ticket, entry, reason, out)


def cap_verdict(state, entry):
    """(new state, reason) when a working ticket must stop, else None."""
    if not Path(entry["worktree"]).is_dir(): return "needs-you", "worktree missing"
    started = datetime.fromisoformat(entry["started_at"])
    working = (datetime.now(timezone.utc) - started).total_seconds() - entry["queue_wait_seconds"]
    if working > state["max_minutes"] * 60: return "capped", "time cap"
    try: hooks = counters(entry["worktree"])
    except TimeoutError: return None  # the worker holds its counters lock: read the turns next tick
    except ValueError: hooks = {"turns": state["max_turns"], "permission_needed": False}  # fail closed
    entry["turns"] = max(entry["turns"], hooks["turns"])  # only relaunch lowers it
    if hooks["permission_needed"]: return "needs-you", "permission needed"
    if entry["turns"] >= state["max_turns"]: return "capped", "turn cap"
    return None


def enforce_caps(state, ledger, out):
    """Tick step 2: stop a worker that needs a permission or is over its turn or time cap; keep its work."""
    for ticket, entry in ledger.items():
        if entry["state"] != "working":
            continue
        try:
            verdict = cap_verdict(state, entry)
        except (OSError, ValueError, KeyError, TypeError) as error:  # one bad entry never blocks the tick
            out.append(f"caps for {ticket} not checked: {error}")
            continue
        if not verdict:
            continue
        new, reason = verdict
        if not stop(state, entry, out): out.append(f"worker {entry['worker_handle']} did not stop; {close_hint(entry['worker_handle'])}")
        move(entry, new, reason)
        out.append(f"{ticket} {new}: {reason}; {entry['branch']} and its worktree are kept")


def update_cards(state, ledger, out):
    for ticket, entry in ledger.items():
        card(state, ticket, entry, out)


def in_flight(ledger):
    """Work a tick has to look at; `landing` is left only by one that died in a merge."""
    return any(e["state"] in ("working", "approved") or e.get("landing") for e in ledger.values())


def wave_settled(state, ledger, ticket):
    """Done for this wave: finished or parked (a leftover claim included), or no longer ready."""
    if ticket in ledger: return ledger[ticket]["state"] in ("merged", *REQUEUABLE)
    return ticket not in [t["id"] for t in startable(state, ledger)]


def built(state, ledger):
    """Every started ticket (not the climb or the review) merged, and nothing startable."""
    started = [e for t, e in ledger.items() if t not in (CLIMB, REVIEW)]
    return (state["mode"] == "running" and state["final_review"] == "not-started" and bool(started)
            and all(e["state"] == "merged" for e in started) and not startable(state, ledger))


def climb_due(state, ledger):
    """Every ticket merged and the feature has an approved climb file it has not run yet (or one requeued)."""
    return (built(state, ledger) and ledger.get(CLIMB, {"state": "ready"})["state"] == "ready"
            and climb_ticket(state) is not None)


def start_extra(state, ledger, ticket, out, started):
    """Start the climb or the final review like a ticket: its own claim branch, worktree, caps and report."""
    key = ticket["id"]
    if key in ledger:  # requeued
        relaunch(state, ledger[key], ticket, out)
        return
    if git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name(state, key)}",
           cwd=state["integration_checkout"]) is not None:
        ledger[key] = {**new_entry(state, key, "needs-you", ""), "reason": LEFTOVER, "leftover": True}
        out.append(f"{key} needs you: {LEFTOVER}")
        return
    entry = claim(state, ledger, ticket)
    if entry is None: out.append(f"{key} already claimed")
    else: launch(state, entry, ticket, out, started=started.format(branch=entry["branch"]))


def start_climb(state, ledger, out):
    """One climb worker on factory/<feature>-climb, like a ticket: its own worktree, gate, report and caps."""
    if not climb_due(state, ledger) or free_room(state, ledger) <= 0: return
    start_extra(state, ledger, climb_ticket(state), out, f"climbing {state['feature']} on {{branch}}")


def review_due(state, ledger):
    """The final review should start: the whole feature is done and unreviewed (every started ticket merged,
    none waiting on the person, nothing startable, its approved climb merged too), or its review was requeued."""
    if REVIEW in ledger: return state["mode"] == "running" and ledger[REVIEW]["state"] == "ready"
    climb = ledger.get(CLIMB)
    return (built(state, ledger) and (climb["state"] == "merged" if climb else climb_ticket(state) is None))


def reviewed(state, ledger):
    """The feature's review is in, clean or accepted by the person: time to move on. A factory an older
    version left at "dispatched" has no review entry: its unsupervised review counts as in."""
    if REVIEW in ledger: return state["mode"] == "running" and ledger[REVIEW]["state"] == "merged"
    return state["mode"] == "running" and state["final_review"] == "dispatched"


def review_file(state):
    """The first feature's review keeps the old name; queued features get one each."""
    name = f"final-review-{state['feature']}.md" if state.get("done_features") else "final-review.md"
    return Path(state["state_dir"]) / name


def advance(state, ledger, out):
    """The feature is done and its review is in: start the next queued feature, else pause."""
    queue = state.get("next_features") or []
    if queue and tickets(state["integration_checkout"], queue[0]):
        done = state["feature"]
        save(Path(state["state_dir"]) / f"ledger-{done}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.json", ledger)
        state["carried_starts"] = {now()[:10]: started_today(state, ledger)}  # the daily cap outlives the ledger
        ledger.clear()  # tick saves the emptied ledger for the next feature
        state["done_features"] = [*state.get("done_features", []), done]
        state.update(feature=queue[0], next_features=queue[1:], final_review="not-started", wave=[],
                     ping_merges=True)
        out.append(f"{done} done; now building {queue[0]}")
        ping(state, f"BUILT: feature {done} built, climbed and reviewed; now building {queue[0]}", out)
        return True
    if queue: out.append(f"next feature {queue[0]} has no ticket files; it stays queued")
    state["mode"], state["wave_ended_at"] = "paused", now()
    out.append("factory paused")
    return False


def final_review(state, ledger, out):
    """One review agent in a worktree of its own at the integration tip, supervised like a ticket worker:
    alive or interrupted, capped, and done only when it reports. Nothing queued starts before that."""
    if not review_due(state, ledger): return
    ticket = {"id": REVIEW, "path": None, "status": "ready-for-agent", "radius": "low", "blocked_by": []}
    try: start_extra(state, ledger, ticket, out, f"reviewing {state['feature']} on {{branch}}")
    finally:  # even when the claim was persisted and its worktree then failed
        if REVIEW in ledger: state["final_review"] = "dispatched"


def update_mode(state, ledger, out):
    """draining -> paused once nothing is in flight; once -> paused once every wave ticket is settled."""
    if state["mode"] == "draining" and not in_flight(ledger):
        state["mode"] = "paused"
        out.append("drained; factory paused")
    elif state["mode"] == "once" and all(wave_settled(state, ledger, t) for t in state["wave"]):
        state["mode"], state["wave_ended_at"] = "paused", now()
        out.append("wave done; factory paused")


def tick(directory):
    with tick_lock(directory) as (state, ledger):
        out = []
        try:
            reconcile(state, ledger, out)
            enforce_caps(state, ledger, out)
            merge_approved(state, ledger, out)
            start_tickets(state, ledger, out)
            start_climb(state, ledger, out)
            final_review(state, ledger, out)
            if reviewed(state, ledger) and advance(state, ledger, out): start_tickets(state, ledger, out)  # the next feature, now
            update_mode(state, ledger, out)
            state["last_tick"] = now()
        finally:  # keep merges and claims made before any failure
            update_cards(state, ledger, out)
            save(directory / "ledger.json", ledger)
            save(directory / "state.json", state)
    print("\n".join(out) or "nothing to do")


# --- CLI actions ------------------------------------------------------------------

def install(args):
    runner = args.runner or "orca"
    ao_executable() if runner == "ao" else orca_executable()
    checkout = find_project(args.project)
    directory = checkout / STATE / "factory"
    if (directory / "state.json").is_file(): raise ValueError("A factory is already installed for this project")
    if not args.feature: raise ValueError("--feature is required")
    branch = args.integration_branch or git("branch", "--show-current", cwd=checkout)
    if not branch or git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", cwd=checkout) is None:
        raise ValueError(f"Integration branch {branch!r} does not exist")
    if branch in PROTECTED: raise ValueError(f"The integration branch cannot be {branch}")
    if not tickets(checkout, args.feature): raise ValueError(f"No ticket files in .scratch/{args.feature}/issues/")
    refuse_bad_plan(checkout, args.feature)
    check_climb(checkout, args.feature)
    if not (checkout / GATES).is_file():
        raise ValueError(f"No gate script at {GATES}. Save and commit this starter, then install again:\n"
                         f"{starter_gate(checkout)}")
    if runner == "ao": project = ao_project(checkout)
    else:
        try: orca("repo", "show", "--repo", f"path:{checkout}")
        except ValueError: raise ValueError("This repo is not registered in Orca") from None
    if git("check-ignore", "-q", STATE + "/", cwd=checkout) is None:
        exclude = (checkout / git("rev-parse", "--git-common-dir", cwd=checkout)).resolve() / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        with open(exclude, "a") as stream: stream.write(f"\n{STATE}/\n")
    state = {"mode": "paused" if args.paused else "running", "feature": args.feature,
             "integration_branch": branch, "integration_checkout": str(checkout), "state_dir": str(directory),
             "allow_bypass": args.allow_bypass, "concurrency": 3, "build_slots": 1, "daily_ticket_cap": 10,
             "stop_if_waiting": 5, "max_turns": 100, "max_minutes": 90, "automation_id": None, "wave": [],
             "final_review": "not-started", "last_tick": None, "runner": runner}
    if runner == "ao":
        state.update(ao_project=project, relay_spawned=False)
        state["relay_handle"] = ensure_relay(state)
    try: state["automation_id"] = register_heartbeat(state)
    except ValueError:
        if state.get("relay_spawned"): stop(state, {"worker_handle": state["relay_handle"]}, [])
        raise
    save(directory / "state.json", state)
    print(f"Factory installed for {args.feature} on {branch} ({state['mode']})")


def uninstall(args):
    """Stop the workers, remove the heartbeat, keep the ledger under a dated name; worktrees and branches stay."""
    directory = state_dir(args.project)
    with tick_lock(directory) as (state, ledger):
        out = []
        stop_all(state, ledger, out, "stopped by uninstall")
        update_cards(state, ledger, out)
        try:
            if state["automation_id"]: remove_heartbeat(state["automation_id"])
        except ValueError as error:
            out.append(f"heartbeat not removed ({error}); uninstalling anyway")
        if state.get("relay_spawned") and not stop(state, {"worker_handle": state["relay_handle"]}, out):
            out.append(f"relay {state['relay_handle']} did not stop; {close_hint(state['relay_handle'])}")
        for review in [*state.get("past_reviews", []), state.get("final_review_handle")]:
            if is_ao(review) and not stop(state, {"worker_handle": review}, out):
                out.append(f"final review {review} did not stop; {close_hint(review)}")
        if state.get("runner") == "ao":
            for feature in [*state.get("done_features", []), state["feature"]]:
                # an older version's review branch; -d, so one with work of its own stays
                git("branch", "-d", f"factory/{feature}-final-review", cwd=state["integration_checkout"])
        kept = directory / f"ledger-{state['feature']}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.json"
        save(kept, ledger)  # a new install starts with an empty ledger
        (directory / "ledger.json").unlink(missing_ok=True)
        (directory / "state.json").unlink()
    print("\n".join([*out, f"Factory uninstalled; the ledger is kept as {kept.name}; worktrees and branches are kept"]))


def status_line(state, ledger):
    """One line for `status` and the session-start report; "needs you" is everything waiting on the person."""
    count = lambda *names: sum(e["state"] in names for e in ledger.values())
    return (f"factory: {state['mode']} · {len(ready_tickets(state, ledger))} ready · {count('working')} building"
            f" · {count(*REQUEUABLE)} needs you" + (" · held" if held(state, ledger) else ""))


def status(args):
    directory = state_dir(args.project)
    state, ledger = load(directory)
    print(status_line(state, ledger))
    for ticket, entry in sorted(ledger.items()):
        score = (f"metric {entry['baseline']:g} -> {entry['final']:g}"
                 if type(entry.get("baseline")) is float and type(entry.get("final")) is float else None)
        print(" ".join(filter(None, [ticket, entry["state"], entry["branch"], entry["reason"], score])))
    for path in sorted(directory.glob("final-review*.md")): print(f"final review: {path}")
    if state.get("next_features"): print(f"next: {', '.join(state['next_features'])}")
    for line in wave_summary(state, ledger): print(line)
    parked = sum(e["state"] in REQUEUABLE for e in ledger.values())
    if (parked and state["mode"] == "running" and state["final_review"] == "not-started"
            and all(e["state"] in ("merged", *REQUEUABLE) for e in ledger.values()) and not startable(state, ledger)):
        print(f"final review waits on {parked} parked ticket{'s' * (parked != 1)}")


def wave_summary(state, ledger):
    """The last wave (the cycle's tickets, else every ticket): merges, what waits, queue wait, slowed-by lines."""
    wave = {t: ledger[t] for t in state["wave"] or ledger if t in ledger and t != REVIEW}
    if not wave: return []
    lines = [f"last wave: {sum(e['state'] == 'merged' for e in wave.values())} merged"]
    for name, label in (("needs-you", "needs you"), ("capped", "capped")):
        lines += [f"{label}: {t} ({e['reason']})" for t, e in sorted(wave.items()) if e["state"] == name]
    waited = sum(e["queue_wait_seconds"] for e in wave.values())
    lines.append(f"queue wait: {round(waited / 60)}m" if waited >= 60 else f"queue wait: {round(waited)}s")
    slowed = [f"  {t}: {e['slowed_by']}" for t, e in sorted(wave.items()) if e.get("slowed_by")]
    if slowed: lines += ["slowed by:", *slowed]
    if state.get("wave_ended_at"): lines.append(f"wave ended: {state['wave_ended_at']}")
    return lines


def gate(args):
    directory, marker = state_dir(args.project), ticket_marker(args.project)
    ticket = args.for_ticket or (read_json(marker)["ticket"] if marker.is_file() else None)
    passed, output, waited, ran = queued_gate(directory, find_project(args.project))
    print(output, end="")
    if ticket:
        with tick_lock(directory) as (state, ledger):  # short: the gate itself ran outside the lock
            if ticket in ledger:
                record_gate(ledger[ticket], waited, ran)
                save(directory / "ledger.json", ledger)
    return 0 if passed else 1


def report(args):
    if args.result not in ("approved", "blocked"): raise ValueError("report needs <ticket> approved|blocked")
    directory = state_dir(args.project)
    tip = lambda entry: git("rev-parse", f"refs/heads/{entry['branch']}", cwd=args.project)
    try:
        with tick_lock(directory, wait=1.0) as (state, ledger):
            entry = ledger.get(args.ticket)
            if not entry or entry["state"] != "working": raise ValueError(f"Ticket {args.ticket} is not working")
            file_report(entry, args.result, args.reason, args.slowed_by, tip(entry))
            save(directory / "ledger.json", ledger)
    except TimeoutError:  # a tick holds the lock, maybe through a long gate: leave the report for the next one
        entry = load(directory)[1].get(args.ticket) or {}
        if entry.get("state") != "working":  # also keeps the name a ticket id
            raise ValueError(f"Ticket {args.ticket} is not working") from None
        save(report_file(directory, args.ticket),
             {"result": args.result, "reason": args.reason, "slowed_by": args.slowed_by, "tip": tip(entry)})
    in_session = WINDOWS and os.environ.get("AO_SESSION_ID") and windows_task(load(directory)[0])
    spawn_tick(directory) if args.detach or in_session else tick(directory)


def windows_task(state):
    """The factory's Task Scheduler job on Windows with the ao runner, else None."""
    job = state["automation_id"]
    return job if WINDOWS and isinstance(job, str) and job.startswith(HEARTBEAT_PREFIX) else None


def spawn_tick(directory):
    """Start tick detached from the caller (an agent's tool call has a timeout); its output goes to tick.log
    (heartbeat.log when Task Scheduler runs it)."""
    state = read_json(Path(directory) / "state.json")
    checkout = state["integration_checkout"]
    if windows_task(state):
        try: return windows.tick_now(windows_task(state), directory)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            # never from here: a tick inside a worker's session dies when it ends that session, maybe in a merge
            problem, out = f"the factory's scheduled task did not start: {error}", []
        ping(state, f"NEEDS YOU: {problem}. Reports are kept. Run {workflow_command('tick', '--project', checkout)} "
                    "in your own terminal; reinstall the factory if its task is gone", out)
        raise ValueError("; ".join([problem, "reports are kept", *(out or ["the person has been told"])]))
    with open(Path(directory) / "tick.log", "a") as log:
        subprocess.Popen([sys.executable, "-B", str(ROOT / "workflow.py"), "factory", "tick", "--project", checkout],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                         creationflags=windows.HIDDEN if WINDOWS else 0)


def approve(args):
    directory = state_dir(args.project)
    with tick_lock(directory) as (state, ledger):
        entry = ledger.get(args.ticket)
        if not entry or entry["state"] != "needs-you":
            raise ValueError(f"Ticket {args.ticket} is not waiting for you")
        if args.ticket == REVIEW:  # the reviewer's findings are the person's to accept, once it has reported them
            if entry.get("reported") != "blocked":
                raise ValueError("The review reported no findings to accept; requeue it instead")
        elif next((s["state"] for s in reversed(entry["history"]) if s["state"] != "needs-you"), None) != "approved":
            raise ValueError(f"Ticket {args.ticket} was not approved by its worker; requeue it instead")
        out = []
        try:
            merged = land(state, ledger, args.ticket, entry, out, accepted=entry.get("refused"))
        finally:
            update_cards(state, ledger, out)
            save(directory / "ledger.json", ledger)
    print("\n".join(out))
    return 0 if merged else 1


def requeue(args):
    directory = state_dir(args.project)
    with tick_lock(directory) as (_, ledger):
        entry = ledger.get(args.ticket)
        if not entry or entry["state"] not in REQUEUABLE:
            raise ValueError(f"Ticket {args.ticket} cannot be requeued (only {', '.join(REQUEUABLE)})")
        move(entry, "ready")
        save(directory / "ledger.json", ledger)
    print(f"requeued {args.ticket}; the next tick relaunches it on {entry['branch']}")


def precheck(args):
    state, ledger = load(state_dir(args.project))
    if any(e["state"] == "working" for e in ledger.values()): return 0  # supervise them in any mode
    work = (in_flight(ledger) or (free_room(state, ledger) > 0 and startable(state, ledger))
            or climb_due(state, ledger) or review_due(state, ledger) or reviewed(state, ledger)
            or unreadable_tickets(state, ledger))
    return 0 if state["mode"] != "paused" and work else 1


def queue(args):
    """Queue an approved feature to build once this one is built, climbed and sent to final review."""
    directory = state_dir(args.project)
    with tick_lock(directory) as (state, _):
        queued = state.get("next_features") or []
        if args.ticket:
            name = args.ticket
            if name == state["feature"] or name in queued or name in state.get("done_features", []):
                raise ValueError(f"{name} is already in this factory")
            if not tickets(state["integration_checkout"], name):
                raise ValueError(f"No ticket files in .scratch/{name}/issues/ on {state['integration_branch']}")
            refuse_bad_plan(state["integration_checkout"], name)
            check_climb(state["integration_checkout"], name)
            state["next_features"] = queued = [*queued, name]
            save(directory / "state.json", state)
    print(f"next: {', '.join(queued) or 'nothing queued'}")


def plan(args):
    """Check a feature's tickets and print them by wave; needs no installed factory."""
    checkout, feature = find_project(args.project), args.ticket or args.feature
    found = {t["id"]: t for t in tickets(checkout, feature)} if feature else {}
    if not found: raise ValueError(f"No ticket files in .scratch/{feature}/issues/")
    waves, problems = check_plan(checkout, feature)
    print(f"{len(found)} tickets, {len(waves)} waves, widest {max(map(len, waves), default=0)}")
    for number, wave in enumerate(waves, 1):
        print(f"wave {number}: " + " ".join(f"T{i}" for i in wave))
    print("\n".join(f"PROBLEM {p}" for p in problems) or "PLAN: OK")
    return 1 if problems else 0


def set_setting(args):
    name, value = args.ticket, args.result
    if name not in SETTINGS: raise ValueError(f"set needs one of: {', '.join(SETTINGS)}")
    if not re.fullmatch(r"[1-9][0-9]*", value or ""): raise ValueError(f"{name} needs a positive integer")
    directory = state_dir(args.project)
    with tick_lock(directory) as (state, _):
        state[name] = int(value)
        save(directory / "state.json", state)
    print(f"{name} = {value}")


def set_mode(directory, mode):
    with tick_lock(directory) as (state, ledger):
        if mode == "draining" and not in_flight(ledger): mode = "paused"
        if mode in ("once", "running"):  # running's wave is every ticket, so its list is empty
            state["wave"] = [t["id"] for t in ready_tickets(state, ledger)] if mode == "once" else []
            state.pop("wave_ended_at", None)
        state["mode"] = mode
        save(directory / "state.json", state)
    return mode


def pause(args):
    directory = state_dir(args.project)
    if not args.now:
        print(f"factory {set_mode(directory, 'draining')}")
        return
    with tick_lock(directory) as (state, ledger):
        out = []
        stop_all(state, ledger, out, "stopped by pause --now")
        update_cards(state, ledger, out)
        state["mode"] = "paused"
        save(directory / "ledger.json", ledger)
        save(directory / "state.json", state)
    print("\n".join([*out, "factory paused"]))


def stop_all(state, ledger, out, reason):
    """Stop every working worker; its ticket is interrupted and keeps its branch and worktree."""
    for ticket, entry in ledger.items():
        if entry["state"] != "working":
            continue
        if not stop(state, entry, out): out.append(f"worker {entry['worker_handle']} did not stop; {close_hint(entry['worker_handle'])}")
        move(entry, "interrupted", reason)
        out.append(f"interrupted {ticket}; {entry['branch']} and its worktree are kept")


def go(args, mode):
    """resume (running) or cycle (once); a manual Orca automation run ignores the precheck, so tick directly."""
    directory = state_dir(args.project)
    set_mode(directory, mode)
    tick(directory)


def add_parser(sub):
    f = sub.add_parser("factory", help="Unattended per-ticket builds through Orca or AO")
    f.add_argument("action", choices=("install", "uninstall", "status", "set", "tick", "gate", "report", "precheck",
                                      "pause", "resume", "cycle", "approve", "requeue", "queue", "plan"))
    f.add_argument("ticket", nargs="?", help="the ticket id, set's setting, or queue's or plan's feature")
    f.add_argument("result", nargs="?", help="report: approved|blocked; set: the value")
    f.add_argument("--project", default="."); f.add_argument("--feature")
    f.add_argument("--integration-branch", help="Default: the branch checked out in the project")
    f.add_argument("--paused", action="store_true"); f.add_argument("--allow-bypass", action="store_true")
    f.add_argument("--runner", choices=("orca", "ao"), help="install: who runs the workers (default: orca)")
    f.add_argument("--slowed-by"); f.add_argument("--reason")
    f.add_argument("--now", action="store_true", help="pause: stop every worker now (keeps their worktrees)")
    f.add_argument("--ticket", dest="for_ticket", help="gate: record queue wait and run time on this ticket")
    f.add_argument("--detach", action="store_true", help="tick, report: run the tick in the background")


def run(args):
    if in_ticket_worktree(args.project):  # a worker runs only gate, report and status
        if args.action in PERSON_ONLY: raise ValueError("Run this from the integration checkout, not a ticket worktree")
        if args.action == "report" and read_regular(ticket_marker(args.project)).get("ticket") != args.ticket:
            raise ValueError("A ticket worktree reports only its own ticket")
    actions = {"install": install, "uninstall": uninstall, "status": status, "set": set_setting, "gate": gate,
               "report": report, "precheck": precheck,
               "tick": lambda a: (spawn_tick if a.detach else tick)(state_dir(a.project)),
               "pause": pause, "resume": lambda a: go(a, "running"), "cycle": lambda a: go(a, "once"),
               "approve": approve, "requeue": requeue, "queue": queue, "plan": plan}
    return actions[args.action](args) or 0
