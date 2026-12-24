# ABOUTME: Context classification for shell commands.
# ABOUTME: Distinguishes executed code from string literals, comments, and safe arguments.
import re

# Variable assignment: VAR="value" or PowerShell $var = "value" — data, not code.
_VAR_ASSIGNMENT = re.compile(r'(?:[A-Za-z_]\w*=|\$[\w:]+\s*=\s*)$')

# Commands whose arguments are data, not code (compared lower-case). Patterns in
# their quoted arguments and heredoc bodies should not trigger the guard.
_SAFE_WRAPPERS = {
    "echo", "printf", "cat", "grep", "egrep", "fgrep", "rg", "ag", "jq",
    "sed", "awk", "head", "tail", "less", "more", "wc",
    "tee", "sort", "uniq", "cut", "tr",
    "test", "[",
    "write-host", "write-output", "select-string",
}

# Flags whose arguments are data, not code. Quoted strings following
# these flags are blanked before pattern matching.
_DATA_FLAGS = {"-m", "-am", "--message", "--notes", "--body", "--title",
               "--prompt", "--note", "--checkpoint", "--needs-input", "--done"}

# `bash -c "..."` and `eval "..."` are not matched here. Because bash/sh/eval are
# not safe wrappers, get_effective_command leaves their quoted argument intact, so
# any dangerous pattern inside is caught by the Tier 1 / Tier 2 rules directly.

# Pipe-to-shell: output piped to something that runs stdin as code. A shell is
# let through only when given a script file; an interpreter also when given its
# own program (-c, -m, -e, -p) that does not exec/eval, or asked for its version.
_PIPE_TO_SHELL = re.compile(
    r'(?<!\|)\|&?(?!\|)\s*(?:(?:sudo|doas|env)\s+(?:-\S+\s+|\w+=\S*\s+)*)?(?:[\w./-]*/)?'
    r'(?:(?i:iex|invoke-expression)(?![\w.-])'
    r'|(?i:bash|sh|zsh|dash|pwsh|powershell)(?![\w.-])(?![ \t]+(?!\d?[<>])[^\s|;&<>)"\'-])'
    r'|python[\d.]*(?![\w.-])(?!(?:[ \t]+-[IuBEsSOqb]+)*[ \t]+'
    r'(?:-[IuBEsSOqb]*[cm](?![^\n]*\b(?:exec|eval)\s*\()|--version\b|-V\b|(?!\d?[<>])[^\s|;&<>)"\'-]))'
    r'|node(?![\w.-])(?!(?:[ \t]+--?[\w-]+)*?[ \t]+'
    r'(?:(?:-[ep]|--eval|--print)\b(?![^\n]*\beval\s*\()|--version\b|-v\b|(?!\d?[<>])[^\s|;&<>)"\'-]))'
    r'|(?:ruby|perl)(?![\w.-])(?!(?:[ \t]+-[\w:=,]+)*?[ \t]+'
    r'(?:-[a-zA-Z]*[eE]|--version\b|-v\b|(?!\d?[<>])[^\s|;&<>)"\'-])))'
)

# A shell, eval or script run somewhere in the command: a heredoc written above may be what it runs.
_RUNS_SCRIPT = re.compile(
    r'(?m)(?:^|[;&|(]|\b(?:then|do)\b)\s*(?:(?:sudo|env)\s+)?'
    r'(?:(?:bash|sh|zsh|dash|source|eval|\.)\s|\./|\S*\.sh\b|(?:python[\d.]*|node|ruby|perl)\s+(?!-)\S)')

# <<WORD, <<-'WORD' (not the <<< here-string)
_HEREDOC = re.compile(r"""<<(?<!<<<)-?(?!<)[ \t]*(['"]?)([A-Za-z_]\w*)\1""")

# Download-and-run without a pipe: shell <(curl ...), sh -c "$(curl ...)",
# iex (irm ...). Executes arbitrary remote code, identical to pipe-to-shell.
_PROCESS_SUB_DOWNLOAD = re.compile(
    r'(?:bash|sh|zsh|dash|source|\.)\s+<\(.*(?:curl|wget)\s'
    r'|(?:\b(?:bash|sh|zsh|dash)\s+(?:-\w+\s+)*-c|\beval)\s+["\']?\$\(\s*(?:curl|wget)\b'
    r'|(?i:(?<![\w-])(?:iex|invoke-expression|\[scriptblock\]::create)(?![\w-]).*'
    r'(?<![\w-])(?:irm|iwr|curl|wget|invoke-webrequest|invoke-restmethod|downloadstring)(?![\w-]))'
)

# Inline interpreter patterns: python -c, ruby -e, perl -e, node -e
_INTERPRETER_BRIDGE = re.compile(
    r'(?:python3?|python2|ruby|perl|node)\s+(?:-c|-e)\s+'
)

# Language-specific destructive patterns (checked in bridge arguments)
_LANG_DESTRUCTIVE = [
    # Python
    re.compile(r'os\.remove|os\.unlink|os\.rmdir|shutil\.rmtree|shutil\.move'),
    # Ruby
    re.compile(r'FileUtils\.rm_rf|FileUtils\.rm_r|File\.delete|Dir\.rmdir'),
    # Perl
    re.compile(r'unlink|rmdir|rmtree|File::Path'),
    # Node.js
    re.compile(r'rmSync|rmdirSync|unlinkSync|\brm\s*\(|rimraf'),
    # PHP
    re.compile(r'unlink|rmdir|array_map.*unlink'),
]


def _is_data(preceding: str) -> bool:
    """Is what follows `preceding` (the current statement so far) only data?"""
    words = preceding.split()
    if not words:
        return False
    if words[-1] in _DATA_FLAGS or _VAR_ASSIGNMENT.search(preceding[-200:]):
        return True
    return words[0].rsplit('/', 1)[-1].lower() in _SAFE_WRAPPERS


def get_effective_command(command: str, powershell: bool = False) -> str:
    """Return command with everything no shell will run replaced by spaces.

    That is: comments (to the end of their line), quoted arguments that are data
    and hold no command substitution, and heredoc / here-string bodies that only
    feed data in a command that runs no script. Anything unclear (unclosed
    quote or heredoc) stays visible.
    """
    command = command.replace("\r\n", "\n")
    escape = "`" if powershell else "\\"
    blank, heredocs, bodies = [], [], []
    # One frame per open $( or ":
    # [closer, start of its statement or string, holds $( ), its output is only data]
    stack = [["", 0, False, True]]
    i, n = 0, len(command)
    while i < n:
        ch, frame = command[i], stack[-1]
        if ch == escape:
            i += 2
            continue
        if command.startswith("$(", i):
            for open_frame in stack:
                open_frame[2] = True
            code, end = (stack[-2], frame[1]) if frame[0] == '"' else (frame, i)
            stack.append([")", i + 2, False, code[3] and _is_data(command[code[1]:end])])
            i += 2
            continue
        if frame[0] == '"':
            if ch == '"':
                _, start, runs, _ = stack.pop()
                if not runs and _is_data(command[stack[-1][1]:start]):
                    blank.append((start, i + 1))
            elif ch == "`" and not powershell:
                frame[2] = True  # backtick substitution runs inside double quotes
            i += 1
            continue
        here = powershell and i > frame[1] and command[i - 1] == "@"
        if ch == '"' and not here:
            stack.append(['"', i, False, frame[3]])
        elif ch in "'\"":
            closer = "\n" + ch + "@" if here else ch
            end = command.find(closer, i + 1)
            if end >= 0:
                end += len(closer)
                preceding = command[frame[1]:i]
                data = _is_data(preceding[:-1] if here else preceding)
                if here:  # a bare here-string is just a value; "@...@" still expands $( )
                    data = data or (preceding.strip() == "@" and not command[:i - 1].rstrip().endswith("("))
                    data = data and (ch == "'" or "$(" not in command[i:end])
                if data:
                    blank.append((i, end))
                i = end
                continue
        elif ch == "#" and (i == 0 or command[i - 1] in " \t\n;&|()"):
            end = command.find("\n", i)
            end = n if end < 0 else end
            blank.append((i, end))
            i = end
            continue
        elif ch == "<" and not powershell and (match := _HEREDOC.match(command, i)):
            # Data only if cat/tee (or `-F -`) reads it, nothing is piped on, and
            # no enclosing command (bash -c "$(cat <<X ...)") would run it.
            eol = command.find("\n", match.end())
            preceding = command[frame[1]:i]
            data = (frame[3] and "|" not in command[match.end():eol]
                    and not re.search(r"[<>]\(", command[max(frame[1] - 2, 0):eol])
                    and (preceding.split()[:1] in (["cat"], ["tee"])
                         or re.search(r"(?:-F|--file|--body-file)[ =]?-\s*$", preceding)))
            heredocs.append((match.group(2), bool(match.group(1)), data))
            i = match.end()
            continue
        elif ch == "\n" and heredocs:
            position = i + 1
            for word, quoted, data in heredocs:
                end = re.compile(rf"^[ \t]*{word}[ \t]*$", re.M).search(command, position)
                if not end:
                    break
                body = command[position:end.start()]
                if data and (quoted or ("$(" not in body and "`" not in body)):
                    bodies.append((position, end.start()))
                position = end.end()
            heredocs = []
            frame[1] = i = position
            continue
        elif ch == ")" and frame[0] == ")":
            stack.pop()
        elif ch in ";|&()\n":
            frame[1] = i + 1
        i += 1

    def blanked(spans):
        result = list(command)
        for start, end in spans:
            for k in range(start, min(end, n)):
                if result[k] != "\n":
                    result[k] = " "
        # Join continued lines only now: a comment ending in \ must not swallow the next line.
        return "".join(result).replace(escape + "\n", "  ")

    effective = blanked(blank + bodies)
    return blanked(blank) if bodies and _RUNS_SCRIPT.search(effective) else effective


def check_execution_bridges(command: str) -> tuple[bool, str] | None:
    """Check if the command contains execution bridges with dangerous content.

    Returns (is_dangerous, reason) if a bridge with dangerous content is found,
    or None if no dangerous bridge detected.
    """
    # `command` is the effective command, so quoted mentions are already blank.
    # Pipe to shell: always dangerous (we can't know what's piped)
    if _PIPE_TO_SHELL.search(command):
        return (True, "Piping output to a shell interpreter executes arbitrary code.")

    # Process substitution with download: shell <(curl/wget ...) executes remote code
    if _PROCESS_SUB_DOWNLOAD.search(command):
        return (True, "Process substitution with network download executes arbitrary remote code.")

    # Check inline interpreters for language-specific destructive patterns
    for match in _INTERPRETER_BRIDGE.finditer(command):
        # Extract the argument (next quoted string or word)
        after = command[match.end():]
        arg = _extract_argument(after)
        if arg:
            for pattern in _LANG_DESTRUCTIVE:
                if pattern.search(arg):
                    return (True,
                            f"Destructive operation detected in inline script: {arg[:60]}")

    return None


def _extract_argument(text: str) -> str | None:
    """Extract a quoted or unquoted argument from the start of text."""
    text = text.lstrip()
    if not text:
        return None

    if text[0] in ('"', "'"):
        quote = text[0]
        end = text.find(quote, 1)
        if end >= 0:
            return text[1:end]
        return text[1:]

    # Unquoted: take until whitespace
    end = 0
    while end < len(text) and text[end] not in ' \t;|&':
        end += 1
    return text[:end] if end > 0 else None
