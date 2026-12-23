"""Name the risky lines in a script before a technician runs it.

These are fixed checks, not AI: the same script always gives the same list. An
empty list does not mean a script is safe, only that nothing here matched.
"""

from __future__ import annotations

import re
from typing import Any

MAX_FINDINGS = 30
_MAX_LINES = 5000
_MAX_LINE = 600


def _any(*words: str) -> re.Pattern[str]:
    return re.compile("|".join(words), re.IGNORECASE)


_DOWNLOADS = _any(r"downloadstring", r"invoke-webrequest", r"invoke-restmethod", r"\biwr\b", r"\birm\b", r"\bcurl\b", r"\bwget\b")
_RUNS = _any(r"invoke-expression", r"\biex\b", r"\|\s*(?:sudo\s+)?(?:ba|z)?sh\b")
_DELETES = _any(r"\bremove-item\b", r"\bri\b", r"\brm\b", r"\brd\b", r"\brmdir\b", r"\bdel\b")
_RECURSES = _any(r"\s-r(?:ecurse|ec)?\b", r"\s-[a-z]*r[a-z]*\b", r"\s/s\b")
_REGISTRY = _any(r"\bhk(?:lm|cu|cr|u):?\\", r"\bregistry::")
_WHOLE = re.compile(r"\s[\"']?(?:/|/\*|~|c:\\?|c:\\\*|\$env:systemdrive\\?)[\"']?(?:\s|$)", re.IGNORECASE)
_SECRET = re.compile(r"\b[\w$]*(?:password|passwd|secret|apikey|api_key|api-key|token)\b[\"']?\s*[:=]\s*[\"']([^\"'$%{<]{4,})[\"']", re.IGNORECASE)
_COMMENT = re.compile(r"\s*(?:#(?!!)|//|::|rem\b)", re.IGNORECASE)

# Level, words that must be on the line, and what a technician is told.
_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("high", _any(r"\bformat-volume\b", r"\bclear-disk\b", r"\binitialize-disk\b", r"\bdiskpart\b", r"\bmkfs", r"\bdd\s.{0,80}\bof=/dev/"),
     "Erases or reformats a disk."),
    ("high", _any(r"disablerealtimemonitoring", r"\badd-mppreference\b.{0,80}exclusion", r"\bnetsh\s+advfirewall\s+set\b.{0,60}\boff\b",
                  r"\bset-netfirewallprofile\b.{0,80}false", r"\bufw\s+disable\b", r"\bcsrutil\s+disable\b", r"\bspctl\s+--master-disable\b"),
     "Turns off or weakens virus or firewall protection."),
    ("high", _any(r"\bvssadmin\b.{0,20}\bdelete\b", r"\bwbadmin\s+delete\b", r"\bdisable-computerrestore\b", r"\btmutil\s+delete"),
     "Deletes backups or restore points."),
    ("high", _any(r"convertto-securestring\s+[\"'][^\"'$]"), "Contains what looks like a password. Use a variable instead."),
    ("warning", _any(r"\brestart-computer\b", r"\bstop-computer\b", r"\bshutdown\b", r"\breboot\b"), "Restarts or shuts down the device."),
    ("warning", _any(r"\bnew-localuser\b", r"\badd-localgroupmember\b", r"\bnet\s+(?:user|localgroup)\b.{0,120}/add\b", r"\buseradd\b", r"\bsysadminctl\b.{0,20}-adduser"),
     "Creates an account or gives someone admin rights."),
    ("warning", _any(r"\breg(?:\.exe)?\s+delete\b", r"\bremove-itemproperty\b"), "Deletes registry settings."),
    ("warning", _any(r"\bmsiexec\b.{0,80}\s/x", r"\buninstall-(?:package|module|windowsfeature)\b", r"\bremove-appx"), "Removes software."),
    ("warning", _any(r"\bfrombase64string\b", r"\s-enc(?:odedcommand)?\s"), "Runs or unpacks encoded text that can't be read here."),
    ("warning", _any(r"\bstop-service\b", r"\bset-service\b.{0,80}disabled", r"\bsc(?:\.exe)?\s+(?:stop|delete)\b", r"\bsystemctl\s+(?:stop|disable)\b"),
     "Stops or turns off a service."),
    ("warning", _any(r"\bset-executionpolicy\b"), "Changes which scripts the device allows."),
)


def _line_findings(line: str) -> list[tuple[str, str]]:
    found = []
    if _DOWNLOADS.search(line) and _RUNS.search(line):
        found.append(("high", "Downloads code from the internet and runs it straight away."))
    if _DELETES.search(line) and _RECURSES.search(line):
        if _WHOLE.search(line):
            found.append(("high", "Deletes everything on the drive or in the home folder."))
        elif _REGISTRY.search(line):
            found.append(("warning", "Deletes registry settings."))
        else:
            found.append(("warning", "Deletes a folder and everything in it."))
    if _SECRET.search(line):
        found.append(("high", "Contains what looks like a password or key. Use a variable instead."))
    found += [(level, text) for level, pattern, text in _RULES if pattern.search(line)]
    return found


def review(content: str) -> list[dict[str, Any]]:
    """``{line, level, text}`` for each risky line, in order; ``level`` is ``high`` or ``warning``."""

    found: list[dict[str, Any]] = []
    for number, line in enumerate(str(content or "").splitlines()[:_MAX_LINES], start=1):
        line = line[:_MAX_LINE]
        if _COMMENT.match(line):
            continue
        for level, text in dict((text, (level, text)) for level, text in _line_findings(line)).values():
            found.append({"line": number, "level": level, "text": text})
            if len(found) >= MAX_FINDINGS:
                return found
    return found
