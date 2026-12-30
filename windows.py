"""What the factory needs from Windows: file locks, a killable process tree, Git's bash and an hourly task.
Imported only there. Run as a script it is that task: precheck, then tick."""
import ctypes
from datetime import datetime, timedelta
import msvcrt
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from xml.sax.saxutils import escape

LOCK_SH, LOCK_EX, LOCK_NB = 1, 2, 4  # fcntl's names; a shared lock is exclusive here: readers wait for each other, briefly
HIDDEN = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP  # no console window, no Ctrl+C from ours
SUSPENDED, KILL_ON_CLOSE = 0x4, 0x2000
NOW = "tick-now"  # in the state dir: the next task run skips its precheck


def flock(handle, mode):
    """fcntl.flock on the file's first byte; Windows frees it when the process dies."""
    fd = handle if isinstance(handle, int) else handle.fileno()
    while True:
        os.lseek(fd, 0, os.SEEK_SET)
        try: return msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except PermissionError as error:
            if mode & LOCK_NB: raise BlockingIOError(*error.args) from None
        time.sleep(0.05)


# --- Processes --------------------------------------------------------------------

class Limits(ctypes.Structure):
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION; only the flags are set."""
    _fields_ = [("times", ctypes.c_int64 * 2), ("flags", ctypes.c_uint32), ("sizes", ctypes.c_size_t * 2),
                ("active", ctypes.c_uint32), ("affinity", ctypes.c_size_t), ("classes", ctypes.c_uint32 * 2),
                ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]


kernel32, ntdll = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("ntdll")
kernel32.CreateJobObjectW.restype = ctypes.c_void_p


class Tree:
    """A process and everything it starts, in a job object: kill() ends them all, also one whose parent is gone
    (taskkill /T can miss those), and so does our own death. Started suspended, so nothing escapes before it is in.
    ponytail: killed right between those two calls, we leave one suspended process that never ran; Python's Popen
    cannot start a process inside a job."""

    def __init__(self, args, **options):
        self.job, limits = ctypes.c_void_p(kernel32.CreateJobObjectW(None, None)), Limits(flags=KILL_ON_CLOSE)
        self.process = None
        try:
            if not kernel32.SetInformationJobObject(self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            self.process = subprocess.Popen(args, creationflags=SUSPENDED, **options)
            handle = ctypes.c_void_p(int(self.process._handle))
            if not kernel32.AssignProcessToJobObject(self.job, handle): raise ctypes.WinError(ctypes.get_last_error())
            if ntdll.NtResumeProcess(handle): raise OSError("could not start the process")
        except OSError:
            if self.process: self.process.kill()
            self.kill()
            raise

    def kill(self):
        if self.job: kernel32.CloseHandle(self.job)  # the last handle: the job's processes end with it
        self.job = None


def bash():
    """Git's bash. The first bash on PATH can be the WSL launcher, which runs nothing on this disk's paths."""
    found = subprocess.run(["git", "--exec-path"], text=True, encoding="utf-8", capture_output=True, timeout=20).stdout.strip()
    for folder in Path(found).parents if found else ():
        if (folder / "bin" / "bash.exe").is_file(): return str(folder / "bin" / "bash.exe")
    raise ValueError("Git's bash was not found next to git; install Git for Windows")


def remove_tree(path):
    """Delete a folder, read-only files included, while a process that just ended may still hold it."""
    def writable(function, name, _):
        os.chmod(name, 0o700)
        function(name)
    for _ in range(20):
        try: return shutil.rmtree(path, **{"onexc" if sys.version_info >= (3, 12) else "onerror": writable})
        except FileNotFoundError: return
        except OSError: time.sleep(0.25)


# --- The hourly task --------------------------------------------------------------

def schtasks(*args):
    path = shutil.which("schtasks")
    if not path: raise ValueError("schtasks not found; the ao runner's Windows heartbeat needs Task Scheduler")
    result = subprocess.run([path, *args], text=True, errors="replace", capture_output=True, timeout=60, creationflags=HIDDEN)
    if result.returncode != 0: raise ValueError(f"schtasks {args[0]} failed: {result.stderr.strip() or 'no detail'}")


def register(label, checkout, directory, env):
    """An hourly Task Scheduler job for the signed-in user, first run in an hour. pythonw, so no window opens."""
    python = Path(sys.executable)
    quiet = python.with_name("pythonw.exe")
    arguments = subprocess.list2cmdline(["-B", str(Path(__file__).resolve()), str(python), checkout, directory,
                                         *(f"{key}={value}" for key, value in env.items())])
    start = (datetime.now() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
    task = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>engineering-workflow factory heartbeat, hourly</Description></RegistrationInfo>
  <Triggers><TimeTrigger><StartBoundary>{start}</StartBoundary><Repetition><Interval>PT1H</Interval></Repetition></TimeTrigger></Triggers>
  <Settings>
    <MultipleInstancesPolicy>Parallel</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  </Settings>
  <Actions><Exec><Command>{escape(str(quiet if quiet.is_file() else python))}</Command><Arguments>{escape(arguments)}</Arguments></Exec></Actions>
</Task>"""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "task.xml"
        path.write_text(task, encoding="utf-16")
        schtasks("/Create", "/TN", label, "/XML", str(path), "/F")


def remove(label): schtasks("/Delete", "/TN", label, "/F")


def tick_now(label, directory):
    """Start the task at once, without its precheck. A worker's session takes every process it started down with it,
    a detached one too; the task runs outside it, so a tick that ends that session lives to finish the merge."""
    (Path(directory) / NOW).touch()
    schtasks("/Run", "/TN", label)


def main(python, checkout, directory, *env):
    os.environ.update(pair.split("=", 1) for pair in env if not pair.startswith("PATH="))
    os.environ["PATH"] = os.pathsep.join([*(pair[5:] for pair in env if pair.startswith("PATH=")), os.environ.get("PATH", "")])
    try: now = (Path(directory) / NOW).unlink() is None  # in one step: a later request keeps its own marker
    except FileNotFoundError: now = False
    except OSError: now = True  # asked for, and in use this moment: it stays, for one tick too many
    with open(Path(directory) / "heartbeat.log", "a", encoding="utf-8") as log:
        for action in ("tick",) if now else ("precheck", "tick"):
            code = subprocess.run([python, "-B", str(Path(__file__).with_name("workflow.py")), "factory", action, "--project", checkout],
                                  stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=HIDDEN).returncode
            if code: return code
    return 0


if __name__ == "__main__": sys.exit(main(*sys.argv[1:]))
