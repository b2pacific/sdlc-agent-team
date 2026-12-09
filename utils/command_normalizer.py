"""
Normalizes shell commands before execution to handle OS/environment restrictions
that LLMs are unaware of (e.g. macOS Homebrew Python, missing `python` alias).

Used by both the builder executor and QA executor so all command execution
goes through the same normalization regardless of which agent generated the command.
"""
import re
import sys

# Detect the correct Python/pip executables for this environment.
# On macOS, `python` is often absent; only `python3` / `pip3` are available.
_PYTHON = "python3" if sys.platform == "darwin" else "python"
_PIP = "pip3" if sys.platform == "darwin" else "pip"

_NORMALIZERS = [
    # Python binary: `python script.py` → `python3 script.py` on macOS
    (r"(?<!\w)python(?!3)\b", _PYTHON),
    # pip binary: `pip install` → `pip3 install` on macOS
    (r"(?<!\w)pip(?!3)\b", _PIP),
    # pip/pip3: avoid PEP 668 "externally-managed-environment" on macOS/Debian
    (r"^(pip3?\s+install\b)(?!\s+--break-system-packages)", r"\1 --break-system-packages"),
    # Ruby: avoid requiring sudo for system gem installs
    (r"^(gem\s+install\b)(?!\s+--user-install)", r"\1 --user-install"),
    # Node: never install packages globally (use local node_modules instead)
    (r"^(npm\s+install)\s+(-g|--global)\b", r"\1"),
    (r"^(yarn\s+(global\s+)?add)\b", r"yarn add"),
]


def normalize_command(command: str) -> str:
    for pattern, replacement in _NORMALIZERS:
        command = re.sub(pattern, replacement, command, flags=re.IGNORECASE)
    return command
