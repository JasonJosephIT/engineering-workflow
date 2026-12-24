# ABOUTME: Command normalization for the PreToolUse pipeline.
# ABOUTME: Strips path prefixes, collapses whitespace, handles env/git-config wrappers.
import re

# Matches a leading absolute path to a binary (e.g., /usr/bin/git -> git)
_PATH_PREFIX = re.compile(r'(?:^|(?<=\s))(/[a-zA-Z0-9_./-]+/)')

# Matches env prefix with VAR=val assignments
_ENV_PREFIX = re.compile(r'^env\s+(?:[A-Za-z_][A-Za-z0-9_]*(?:=\S+|=\'[^\']*\'|="[^"]*")\s+)*')

# Matches git global options between 'git' and the subcommand
_WORD = r"""(?:[^\s"']|"[^"]*"|'[^']*')+"""
_GIT_CONFIG = re.compile(
    rf"\b(git\s+)(?:(?:-[cC]\s+{_WORD}|--(?:git-dir|work-tree|namespace)(?:=|\s+){_WORD}"
    r"|--no-pager|--no-optional-locks|-P)\s+)+")

# Matches the Windows parts of an executable name: "C:\a b\git.exe", C:\x\git.exe, git.exe
_WINDOWS_EXE = re.compile(
    r"""(?i)"[^"\n]*[\\/](\w+)\.exe"|(?:[A-Za-z]:|\.)?(?:\\[^\s\\"']*)*\\(?=\w+\.exe\b)|\.exe(?![\w.])""")

# Multiple whitespace characters (spaces, tabs)
_MULTI_WS = re.compile(r'[ \t]+')


def normalize(command: str) -> str:
    """Normalize a shell command for pattern matching.

    Applies transformations:
    1. Strip leading/trailing whitespace
    2. Collapse internal whitespace (tabs and multiple spaces -> single space)
    3. Strip absolute path prefixes from executables
    4. Strip env VAR=val prefixes
    5. Strip git global options (-C, -c, --git-dir, ...)
    6. Strip Windows directories and .exe from executables
    """
    # Strip leading/trailing whitespace
    cmd = command.strip()

    # Collapse whitespace
    cmd = _MULTI_WS.sub(' ', cmd)

    # Windows executables first, so the steps below see plain names
    cmd = _WINDOWS_EXE.sub(r'\1', cmd)

    # Strip path prefixes from executables
    cmd = _PATH_PREFIX.sub('', cmd)

    # Strip env prefix
    cmd = _ENV_PREFIX.sub('', cmd)

    # Strip git global options (git -C dir push -> git push)
    cmd = _GIT_CONFIG.sub(r'\1', cmd)

    return cmd
