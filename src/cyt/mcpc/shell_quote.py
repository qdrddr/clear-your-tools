"""Quote server-supplied values for commands the agent runs in its own shell."""

from __future__ import annotations

import re
import shlex

from cyt.platform.compat import is_windows

# PowerShell: a leading ``@`` is the splatting operator and ``,`` builds an array,
# so both are quoted; curly quotes close a single-quoted string like ``'`` does.
_POWERSHELL_SAFE_RE = re.compile(r"[A-Za-z0-9_.:/+=%-]+")
_POWERSHELL_QUOTE_RE = re.compile("['\u2018\u2019\u201a\u201b]")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\u0085\u2028\u2029]")


def has_control_chars(value: str) -> bool:
    """Return True when *value* contains control characters or line separators."""
    return _CONTROL_CHAR_RE.search(value) is not None


def single_line(value: str) -> str:
    """Collapse control characters and line breaks in *value* to single spaces."""
    return " ".join(_CONTROL_CHAR_RE.sub(" ", value).split())


def quote_agent_shell_arg(value: str) -> str:
    """Quote one argument: PowerShell rules on Windows, POSIX ``sh`` rules elsewhere.

    The Windows form (single quotes, quote characters doubled) is also inert in a
    POSIX shell such as Git Bash, so nothing can break out of the quoting there.
    """
    if not is_windows():
        return shlex.quote(value)
    if _POWERSHELL_SAFE_RE.fullmatch(value):
        return value
    return "'" + _POWERSHELL_QUOTE_RE.sub(lambda match: match.group() * 2, value) + "'"
