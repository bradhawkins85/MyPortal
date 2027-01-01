"""Read-only Fail2ban status for the ``/admin/fail2ban`` page.

Two sources, neither of which lets the web service change Fail2ban:

* the JSON snapshot written every minute by the root
  ``myportal-fail2ban-snapshot.timer`` (``scripts/fail2ban_snapshot.py``):
  jails, counts, settings and the current ban list;
* the end of ``FAIL2BAN_LOG_PATH``: the events MyPortal reported.

Everything here is blocking file I/O; call :func:`build_overview` from a
worker thread.
"""

from __future__ import annotations

import gzip
import ipaddress
import json
import os
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

SNAPSHOT_VERSION = 1
SNAPSHOT_STALE_AFTER = timedelta(minutes=5)
ACTIVITY_WINDOW = timedelta(hours=24)
MAX_SCAN_BYTES = 512 * 1024 * 1024
SCAN_CHUNK_BYTES = 1024 * 1024
LATEST_EVENTS = 50
TOP_ADDRESSES = 10  # of each: blocked and not blocked
MAX_CONNECTIONS = 2000
ADDRESS_LINES_LIMIT = 200
PROXY_CHECK_MIN_EVENTS = 10

EVENT_LOGIN_FAIL = "login_fail"
EVENT_LOGIN_SUCCESS = "login_success"
EVENT_TRAP = "trap"
EVENT_PROBE = "probe"
EVENT_REQUEST = "request"

# The request logger writes "Request completed" (and "... with server error")
# for every request it does not exempt, with the proxy-aware client_ip.
REQUEST_TAG = "Request completed"

_EVENT_TAGS = (
    ("AUTH LOGIN FAIL", EVENT_LOGIN_FAIL),
    ("AUTH LOGIN SUCCESS", EVENT_LOGIN_SUCCESS),
    ("HONEYPOT TRAP", EVENT_TRAP),
    ("HONEYPOT PROBE", EVENT_PROBE),
)

EVENT_LABELS = {
    EVENT_LOGIN_FAIL: "Failed sign-in",
    EVENT_LOGIN_SUCCESS: "Signed in",
    EVENT_TRAP: "Scanner trap",
    EVENT_PROBE: "Unknown page",
    EVENT_REQUEST: "Request",
}

EVENT_JAILS = {
    EVENT_LOGIN_FAIL: "myportal-auth",
    EVENT_TRAP: "myportal-honeypot",
    EVENT_PROBE: "myportal-probe",
}


@dataclass(frozen=True)
class JailInfo:
    label: str
    description: str
    noun: str


EXPECTED_JAILS: dict[str, JailInfo] = {
    "myportal-auth": JailInfo(
        "Sign-in failures", "Blocks addresses that keep entering wrong passwords.", "failed sign-ins"
    ),
    "myportal-honeypot": JailInfo(
        "Scanner traps",
        "Blocks bots that ask for files a portal never serves, such as /.env or /wp-login.php.",
        "scanner requests",
    ),
    "myportal-probe": JailInfo(
        "Unknown pages",
        "Blocks anonymous visitors that keep asking for pages and API endpoints that don't exist.",
        "unknown-page requests",
    ),
    "myportal-manual": JailInfo(
        "Manual blocks",
        "Holds only the addresses, ranges and ISPs an admin blocks on this page or on the server.",
        "manual blocks",
    ),
}

# The jail blocks from the page go into. Its filter never matches, so
# every address in it was blocked by hand and stays blocked until unblocked.
MANUAL_JAIL = "myportal-manual"


@dataclass
class LogEvent:
    occurred_at: datetime
    kind: str
    ip: str
    fields: dict[str, str]

    @property
    def label(self) -> str:
        return EVENT_LABELS[self.kind]

    @property
    def jail(self) -> str | None:
        return EVENT_JAILS.get(self.kind)

    @property
    def detail(self) -> str:
        if self.kind in (EVENT_TRAP, EVENT_PROBE):
            method = self.fields.get("method", "")
            path = self.fields.get("path", "")
            return f"{method} {path}".strip()
        if self.kind == EVENT_LOGIN_FAIL:
            return self.fields.get("reason", "").replace("_", " ")
        if self.kind == EVENT_LOGIN_SUCCESS:
            return self.fields.get("auth_method", "")
        return ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "occurred_at": self.occurred_at.isoformat(),
            "kind": self.kind,
            "label": self.label,
            "ip": self.ip,
            "detail": self.detail,
        }


def _parse_time(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _first_fields(text: str) -> dict[str, str]:
    """Return ``key=value`` tokens, keeping the first occurrence of each key.

    The Fail2ban filters take the address from the first ``ip=`` field;
    later fields (paths, user agents) are attacker-controlled and must not
    replace it.
    """

    fields: dict[str, str] = {}
    for token in text.split():
        key, sep, value = token.partition("=")
        if sep and key.replace("_", "").isalnum():
            fields.setdefault(key, value)
    return fields


def parse_log_line(line: str) -> LogEvent | None:
    parts = line.rstrip("\n").split(" | ", 5)
    if len(parts) < 6:
        return None
    occurred_at = _parse_time(parts[0].strip())
    if occurred_at is None:
        return None
    message = parts[5]
    for tag, kind in _EVENT_TAGS:
        if message.startswith(tag):
            rest = message[len(tag):].lstrip(" |")
            fields = _first_fields(rest)
            ip = fields.get("ip", "")
            if not ip:
                return None
            return LogEvent(occurred_at, kind, ip, fields)
    return None


def _plain_chunks_newest_first(path: Path, chunk_size: int | None = None) -> Iterator[tuple[int, list[str]]]:
    """Yield ``(bytes_read, lines)`` from the end of ``path`` towards its start."""

    chunk_size = chunk_size or SCAN_CHUNK_BYTES
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        carry = b""
        while position > 0:
            size = min(chunk_size, position)
            position -= size
            handle.seek(position)
            data = handle.read(size) + carry
            carry = b""
            if position > 0:
                # The bytes before the first newline finish a line that starts
                # in the previous (older) chunk.
                cut = data.find(b"\n")
                if cut < 0:
                    carry = data
                    yield size, []
                    continue
                carry, data = data[:cut], data[cut + 1:]
            yield size, data.decode("utf-8", errors="replace").splitlines()


def _gzip_chunks(path: Path, chunk_size: int | None = None) -> Iterator[tuple[int, list[str]]]:
    """Yield ``(bytes_read, lines)`` from a compressed log, oldest first."""

    chunk_size = chunk_size or SCAN_CHUNK_BYTES
    with gzip.open(path, "rb") as handle:
        carry = b""
        while chunk := handle.read(chunk_size):
            data = carry + chunk
            cut = data.rfind(b"\n")
            if cut < 0:
                carry = data
                yield len(chunk), []
                continue
            carry = data[cut + 1:]
            yield len(chunk), data[:cut].decode("utf-8", errors="replace").splitlines()
        if carry:
            yield 0, [carry.decode("utf-8", errors="replace")]


def _rotated_logs(path: Path) -> list[Path]:
    """Return rotated siblings of ``path`` (loguru naming), newest first."""

    pattern = f"{path.stem}.*{path.suffix}*"
    candidates: list[tuple[float, Path]] = []
    for candidate in path.parent.glob(pattern):
        if candidate == path:
            continue
        try:
            # Another worker can compress (and so remove) a rotated file
            # between the glob and this check.
            if candidate.is_file():
                candidates.append((candidate.stat().st_mtime, candidate))
        except OSError:
            continue
    return [candidate for _, candidate in sorted(candidates, key=lambda item: item[0], reverse=True)]


@dataclass
class AddressRequests:
    first_seen: datetime
    last_seen: datetime
    count: int = 0


@dataclass
class LogRead:
    configured: bool
    path: str | None
    exists: bool = False
    readable: bool = True
    error: str | None = None
    # Sign-ins, failures, traps and probes in the window, oldest first.
    events: list[LogEvent] | None = None
    # "Request completed" lines in the window, counted per address rather than
    # kept, because a busy portal writes hundreds of thousands a day.
    requests: dict[str, AddressRequests] | None = None
    request_count: int = 0
    last_event_at: datetime | None = None
    # Newest line of any kind. The Fail2ban sink also receives MyPortal's
    # ordinary INFO messages, so this shows the log is being written even
    # when nobody has failed to sign in.
    last_entry_at: datetime | None = None
    # True when the log was too large to read the whole window; the page then
    # covers only ``covered_since`` onwards.
    truncated: bool = False
    covered_since: datetime | None = None
    # Rotated files that could not be read ("path: error"); the page leaves
    # out what they hold rather than refusing the whole log.
    skipped: list[str] = field(default_factory=list)


class _WindowScanner:
    """Collect the events and per-address requests inside ``[since, until]``."""

    def __init__(self, since: datetime, until: datetime) -> None:
        self.since = since
        self.until = until
        self.events: list[LogEvent] = []
        self.requests: dict[str, AddressRequests] = {}
        self.request_count = 0
        self.newest: datetime | None = None
        self.oldest: datetime | None = None
        self._stamps: dict[str, datetime | None] = {}
        self._addresses: dict[str, str | None] = {}

    @property
    def done(self) -> bool:
        """True when nothing older could change the result."""

        return False

    def stamp(self, line: str) -> datetime | None:
        head, sep, _ = line.partition(" | ")
        if not sep:
            return None
        text = head.strip()
        # Many lines share a second; parse each second (and offset) once.
        key = text[:19] + text[23:] if len(text) > 23 and text[19] == "." else text
        if key in self._stamps:
            return self._stamps[key]
        if len(self._stamps) > 100_000:
            self._stamps.clear()
        parsed = _parse_time(key)
        self._stamps[key] = parsed
        return parsed

    def _address(self, value: str) -> str | None:
        if value in self._addresses:
            return self._addresses[value]
        if len(self._addresses) > 100_000:
            self._addresses.clear()
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            canonical = None
        else:
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            canonical = str(address)
        self._addresses[value] = canonical
        return canonical

    def _bounds(self, lines: list[str]) -> None:
        for line in lines:
            at = self.stamp(line)
            if at is not None:
                if self.oldest is None or at < self.oldest:
                    self.oldest = at
                break
        for line in reversed(lines):
            at = self.stamp(line)
            if at is not None:
                if self.newest is None or at > self.newest:
                    self.newest = at
                break

    def feed(self, lines: list[str]) -> None:
        self._bounds(lines)
        for line in lines:
            if " | AUTH LOGIN " in line or " | HONEYPOT " in line:
                event = parse_log_line(line)
                if event is not None and self.since <= event.occurred_at <= self.until:
                    self.events.append(event)
            elif " | Request completed" in line:
                self._request(line)

    def _request(self, line: str) -> None:
        # The first five columns (time, level, request id, user id, feature)
        # never hold client text, so the message is always the sixth.
        parts = line.split(" | ", 6)
        if len(parts) < 7 or not parts[5].startswith(REQUEST_TAG):
            return
        at = self.stamp(line)
        if at is None or not self.since <= at <= self.until:
            return
        # client_ip sorts first among the request fields; the route a client
        # chooses comes later and cannot replace it.
        fields = parts[6]
        if not fields.startswith("client_ip="):
            return
        address = self._address(fields[len("client_ip="):].split(" ", 1)[0])
        if address is None:
            return
        self.request_count += 1
        seen = self.requests.get(address)
        if seen is None:
            self.requests[address] = AddressRequests(at, at, 1)
            return
        seen.count += 1
        if at < seen.first_seen:
            seen.first_seen = at
        if at > seen.last_seen:
            seen.last_seen = at


def _scan_files(
    path: Path,
    scanner: "_WindowScanner",
    max_bytes: int | None = None,
    skipped: list[str] | None = None,
) -> bool:
    """Feed ``scanner`` the log and its rotated files, newest first.

    Plain files are read backwards and reading stops at the first line older
    than the window, or when ``scanner.done`` says it has enough. Compressed
    rotated files are read whole. Returns ``True`` when ``max_bytes`` ran out
    before the window was covered.

    An error reading the current log is raised. A rotated file that cannot be
    read (wrong owner, removed by compression mid-read) is passed over and
    noted in ``skipped`` as ``"path: error"``.
    """

    since = scanner.since
    budget = max_bytes or MAX_SCAN_BYTES
    for index, file in enumerate([path] + _rotated_logs(path)):
        try:
            if index and file.stat().st_mtime < since.timestamp():
                return False
            compressed = file.suffix == ".gz"
            chunks = _gzip_chunks(file) if compressed else _plain_chunks_newest_first(file)
            for size, lines in chunks:
                budget -= size
                scanner.feed(lines)
                if budget <= 0:
                    break
                if not compressed and (scanner.done or (scanner.oldest is not None and scanner.oldest < since)):
                    break
        except (OSError, EOFError) as exc:
            if not index:
                raise
            if skipped is not None:
                skipped.append(f"{file}: {exc}")
            continue
        if scanner.done or (scanner.oldest is not None and scanner.oldest < since):
            return False
        if budget <= 0:
            return True
    return False


def read_recent_events(
    path: Path | None,
    now: datetime,
    window: timedelta = ACTIVITY_WINDOW,
    max_bytes: int | None = None,
) -> LogRead:
    """Read the whole window from the log and its rotated files, newest first.

    Plain files are read backwards and reading stops at the first line older
    than the window; compressed rotated files are read whole. At most
    ``max_bytes`` are read, after which ``truncated`` is set.
    """

    if path is None:
        return LogRead(configured=False, path=None, events=[], requests={})
    path = path.expanduser()
    result = LogRead(configured=True, path=str(path), events=[], requests={})
    if not path.exists():
        return result
    result.exists = True
    since = now - window
    scanner = _WindowScanner(since, now + timedelta(minutes=5))
    try:
        result.truncated = _scan_files(path, scanner, max_bytes, result.skipped)
    except OSError as exc:
        result.readable = False
        result.error = str(exc)
        return result
    result.last_entry_at = scanner.newest
    if result.truncated:
        result.covered_since = max(scanner.oldest, since) if scanner.oldest else None
    events = sorted(scanner.events, key=lambda event: event.occurred_at)
    result.events = events
    result.requests = scanner.requests
    result.request_count = scanner.request_count
    if events:
        result.last_event_at = events[-1].occurred_at
    return result


class _AddressScanner(_WindowScanner):
    """Collect the newest log entries for one address."""

    def __init__(self, since: datetime, until: datetime, address: str, limit: int) -> None:
        super().__init__(since, until)
        self.address = address
        self.limit = limit
        self.entries: list[dict[str, Any]] = []
        # Cheap substring test before parsing; the exact address is checked after.
        self._needle = address.split("%", 1)[0]

    @property
    def done(self) -> bool:
        return len(self.entries) >= self.limit

    def feed(self, lines: list[str]) -> None:
        self._bounds(lines)
        for line in lines:
            if self._needle not in line:
                continue
            entry = self._entry(line)
            if entry is not None:
                self.entries.append(entry)

    def _entry(self, line: str) -> dict[str, Any] | None:
        if " | AUTH LOGIN " in line or " | HONEYPOT " in line:
            event = parse_log_line(line)
            if event is None or self._address(event.ip) != self.address:
                return None
            if not self.since <= event.occurred_at <= self.until:
                return None
            return {
                "occurred_at": event.occurred_at.isoformat(),
                "kind": event.kind,
                "label": event.label,
                "detail": event.detail,
                "status": event.fields.get("status"),
            }
        if " | Request completed" not in line:
            return None
        parts = line.split(" | ", 6)
        if len(parts) < 7 or not parts[5].startswith(REQUEST_TAG):
            return None
        fields = _first_fields(parts[6])
        if not parts[6].startswith("client_ip=") or self._address(fields.get("client_ip", "")) != self.address:
            return None
        at = _parse_time(parts[0].strip())
        if at is None or not self.since <= at <= self.until:
            return None
        return {
            "occurred_at": at.isoformat(),
            "kind": EVENT_REQUEST,
            "label": "Server error" if parts[5] != REQUEST_TAG else EVENT_LABELS[EVENT_REQUEST],
            "detail": f"{fields.get('method', '')} {fields.get('route', '')}".strip(),
            "status": fields.get("status_code"),
        }


def read_address_lines(
    path: Path | None,
    address: str,
    now: datetime | None = None,
    limit: int = ADDRESS_LINES_LIMIT,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """Return the newest log entries (up to ``limit``) for ``address`` in the window.

    Raises ``ValueError`` when ``address`` is not an IP address.
    """

    canonical = _canonical_ip(address.strip())
    ipaddress.ip_address(canonical)  # raises ValueError for anything else
    now = now or datetime.now(timezone.utc)
    result: dict[str, Any] = {"ip": canonical, "entries": [], "limited": False, "truncated": False}
    if path is None:
        return result
    path = path.expanduser()
    if not path.exists():
        return result
    scanner = _AddressScanner(now - ACTIVITY_WINDOW, now + timedelta(minutes=5), canonical, limit)
    result["truncated"] = _scan_files(path, scanner, max_bytes)
    entries = sorted(scanner.entries, key=lambda entry: entry["occurred_at"], reverse=True)
    result["limited"] = len(entries) >= limit
    result["entries"] = entries[:limit]
    return result


@dataclass
class SnapshotRead:
    configured: bool
    path: str | None
    state: str  # ok, missing, unreadable, invalid, disabled
    data: dict[str, Any] | None = None
    error: str | None = None
    generated_at: datetime | None = None
    age_seconds: int | None = None
    stale: bool = False


def load_snapshot(path: Path | None, now: datetime) -> SnapshotRead:
    if path is None:
        return SnapshotRead(configured=False, path=None, state="disabled")
    path = path.expanduser()
    result = SnapshotRead(configured=True, path=str(path), state="ok")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        result.state = "missing"
        return result
    except OSError as exc:
        result.state = "unreadable"
        result.error = str(exc)
        return result
    try:
        data = json.loads(raw)
    except ValueError as exc:
        result.state = "invalid"
        result.error = str(exc)
        return result
    if not isinstance(data, dict) or data.get("version") != SNAPSHOT_VERSION:
        result.state = "invalid"
        result.error = "Unsupported snapshot format."
        return result
    result.data = data
    generated_at = _parse_time(str(data.get("generated_at") or ""))
    result.generated_at = generated_at
    if generated_at is not None:
        result.age_seconds = max(0, int((now - generated_at).total_seconds()))
        result.stale = now - generated_at > SNAPSHOT_STALE_AFTER
    else:
        result.stale = True
    return result


def humanize_seconds(seconds: int | None) -> str | None:
    if seconds is None:
        return None
    if seconds < 0:
        return "permanently"
    for size, unit in ((604800, "week"), (86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size and seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    if seconds >= 3600:
        hours = seconds / 3600
        return f"{hours:.1f} hours"
    if seconds >= 60:
        return f"{seconds // 60} minutes"
    return f"{seconds} seconds"


def describe_rules(info: JailInfo | None, settings: dict[str, Any]) -> str | None:
    maxretry = settings.get("maxretry")
    findtime = humanize_seconds(settings.get("findtime"))
    bantime = settings.get("bantime")
    if maxretry is None or bantime is None:
        return None
    noun = info.noun if info else "matches"
    if maxretry <= 1:
        trigger = f"on the first of its {noun}"
    else:
        trigger = f"after {maxretry} {noun}"
        if findtime:
            trigger += f" within {findtime}"
    ban = humanize_seconds(bantime)
    text = f"Blocks an address {trigger}, {'for ' + ban if bantime >= 0 else ban}."
    if settings.get("bantime_increment"):
        maxtime = humanize_seconds(settings.get("bantime_maxtime"))
        text += " Repeat offenders are blocked for longer each time"
        text += f", up to {maxtime}." if maxtime and settings.get("bantime_maxtime", -1) > 0 else "."
    return text


def describe_manual_rules(settings: dict[str, Any]) -> str | None:
    bantime = settings.get("bantime")
    if not isinstance(bantime, int):
        return None
    if bantime < 0:
        return "Never blocks anyone by itself. Every manual block is permanent until you remove it."
    return f"Never blocks anyone by itself. Manual blocks last {humanize_seconds(bantime)}."


def humanize_age(delta: timedelta) -> str:
    seconds = max(0, int(delta.total_seconds()))
    if seconds < 60:
        return "less than a minute"
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = seconds // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    return f"{seconds} seconds"  # pragma: no cover - unreachable


def _plural(count: int, word: str) -> str:
    if count == 1:
        return f"{count} {word}"
    return f"{count} {word}{'es' if word.endswith('s') else 's'}"


def _is_loopback(value: str) -> bool:
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _same_file(left: str, right: str) -> bool:
    try:
        return os.path.realpath(left) == os.path.realpath(right)
    except (OSError, ValueError):
        return left == right


def _check(status: str, title: str, detail: str) -> dict[str, str]:
    return {"status": status, "title": title, "detail": detail}


def build_health(
    log: LogRead, snapshot: SnapshotRead, jails: list[dict[str, Any]], now: datetime | None = None
) -> list[dict[str, str]]:
    now = now or datetime.now(timezone.utc)
    checks: list[dict[str, str]] = []
    events = log.events or []

    if not log.configured:
        checks.append(_check(
            "danger", "MyPortal isn't writing a Fail2ban log",
            "Set FAIL2BAN_LOG_PATH in MyPortal's .env (for example /var/log/myportal/auth.log) and restart MyPortal.",
        ))
    elif not log.exists:
        checks.append(_check(
            "danger", "The Fail2ban log file doesn't exist yet",
            f"MyPortal should create {log.path} when it starts. Check the service journal for "
            "'LOG FILE DISABLED' or 'IGNORED' warnings.",
        ))
    elif not log.readable:
        checks.append(_check("danger", "The Fail2ban log file can't be read", f"{log.path}: {log.error}"))
    elif log.last_entry_at is None:
        checks.append(_check(
            "warning", "The Fail2ban log hasn't received any entries",
            f"{log.path} is empty. Check the service journal for 'LOG FILE DISABLED' or 'IGNORED' warnings "
            "and restart MyPortal.",
        ))
    elif now - log.last_entry_at > ACTIVITY_WINDOW:
        checks.append(_check(
            "warning", f"The Fail2ban log has had no new entries for {humanize_age(now - log.last_entry_at)}",
            f"MyPortal normally writes to {log.path} every day. Check the service journal for "
            "'LOG FILE DISABLED' or 'IGNORED' warnings and restart MyPortal.",
        ))
    else:
        checks.append(_check(
            "success", "The Fail2ban log is receiving entries",
            f"Last entry {humanize_age(now - log.last_entry_at)} ago in {log.path}.",
        ))
        failures = [event for event in events if event.kind == EVENT_LOGIN_FAIL]
        if failures:
            addresses = len({event.ip for event in failures})
            checks.append(_check(
                "info", f"{_plural(len(failures), 'failed sign-in')} in the last 24 hours",
                f"From {_plural(addresses, 'address')}. The Sign-in failures jail blocks repeat offenders.",
            ))
        else:
            checks.append(_check(
                "info", "No failed sign-ins in the last 24 hours",
                "Nobody has entered a wrong password. Failed sign-ins appear here as soon as they happen.",
            ))

    if log.readable and log.skipped:
        count = len(log.skipped)
        checks.append(_check(
            "warning",
            f"{_plural(count, 'older Fail2ban log file')} couldn't be read",
            "The figures below leave out what "
            f"{'it holds' if count == 1 else 'they hold'}. Fail2ban itself reads only {log.path}, so blocking "
            "is not affected. Make the rotated files readable by the MyPortal service account. "
            + "; ".join(log.skipped),
        ))

    blocking = [event for event in events if event.kind != EVENT_LOGIN_SUCCESS]
    if len(blocking) >= PROXY_CHECK_MIN_EVENTS:
        loopback = sum(1 for event in blocking if _is_loopback(event.ip))
        if loopback * 2 > len(blocking):
            share = round(100 * loopback / len(blocking))
            checks.append(_check(
                "danger", f"{share}% of events come from the server itself",
                "MyPortal is recording your reverse proxy's address instead of the visitor's, and the jails never "
                "block it. Set TRUSTED_PROXIES=127.0.0.1,::1 in .env and restart MyPortal.",
            ))

    if snapshot.state == "disabled":
        checks.append(_check(
            "off", "The ban list is turned off",
            "Set FAIL2BAN_STATUS_PATH to show who Fail2ban has blocked.",
        ))
        return checks
    if snapshot.state == "missing":
        checks.append(_check(
            "danger", "No ban snapshot yet",
            "The job that reads Fail2ban hasn't run. On the server run: "
            "sudo systemctl enable --now myportal-fail2ban-snapshot.timer",
        ))
        return checks
    if snapshot.state == "unreadable":
        checks.append(_check(
            "danger", "MyPortal can't read the ban snapshot",
            f"{snapshot.path}: {snapshot.error}. The file should be owned by root, group myportal, mode 640. "
            "Run: sudo systemctl start myportal-fail2ban-snapshot.service",
        ))
        return checks
    if snapshot.state == "invalid":
        checks.append(_check("danger", "The ban snapshot couldn't be read", f"{snapshot.path}: {snapshot.error}"))
        return checks

    if snapshot.stale:
        checks.append(_check(
            "warning", "The ban snapshot is out of date",
            "It should refresh every minute. Check it with: sudo systemctl status myportal-fail2ban-snapshot.timer",
        ))
    else:
        checks.append(_check(
            "success", "The ban snapshot is current",
            f"Fail2ban was checked {snapshot.age_seconds} seconds ago.",
        ))

    fail2ban = (snapshot.data or {}).get("fail2ban") or {}
    if not fail2ban.get("available"):
        checks.append(_check(
            "danger", "Fail2ban isn't installed",
            "Install it (sudo apt install fail2ban) and copy the MyPortal filters and jails from deploy/fail2ban/.",
        ))
        return checks
    if not fail2ban.get("running"):
        checks.append(_check(
            "danger", "Fail2ban isn't running",
            f"{fail2ban.get('error') or 'The Fail2ban server did not answer.'} Start it with: sudo systemctl start fail2ban",
        ))
        return checks

    for jail in jails:
        if not jail["loaded"]:
            checks.append(_check(
                "warning", f"The {jail['label']} jail isn't loaded",
                f"Copy the {jail['name']} filter and jail from deploy/fail2ban/ into /etc/fail2ban/ and restart Fail2ban.",
            ))
        elif not jail["running"]:
            checks.append(_check("danger", f"The {jail['label']} jail has a problem", jail.get("error") or ""))
        elif jail["name"] in EXPECTED_JAILS and log.path and jail["files"] and not any(_same_file(f, log.path) for f in jail["files"]):
            checks.append(_check(
                "warning", f"The {jail['label']} jail reads a different file",
                f"It watches {', '.join(jail['files'])} but MyPortal writes {log.path}. Set logpath in its jail file.",
            ))
        elif jail["name"] == MANUAL_JAIL and isinstance(jail.get("bantime"), int) and not jail["permanent"]:
            checks.append(_check(
                "warning", "Manual blocks aren't permanent",
                f"The {MANUAL_JAIL} jail unblocks addresses after {humanize_seconds(jail['bantime'])}. "
                f"Set bantime = -1 in /etc/fail2ban/jail.d/{MANUAL_JAIL}.local and reload Fail2ban.",
            ))
    return checks


def build_jails(snapshot: SnapshotRead) -> list[dict[str, Any]]:
    reported = {
        str(jail.get("name")): jail
        for jail in ((snapshot.data or {}).get("jails") or [])
        if isinstance(jail, dict) and jail.get("name")
    }
    names = list(EXPECTED_JAILS) + sorted(name for name in reported if name not in EXPECTED_JAILS)
    jails = []
    for name in names:
        data = reported.get(name)
        info = EXPECTED_JAILS.get(name)
        settings = (data or {}).get("settings") or {}
        jails.append({
            "name": name,
            "label": info.label if info else name,
            "description": info.description if info else "",
            "loaded": data is not None,
            "running": bool(data and data.get("running")),
            "error": (data or {}).get("error"),
            "currently_banned": (data or {}).get("currently_banned"),
            "total_banned": (data or {}).get("total_banned"),
            "currently_failed": (data or {}).get("currently_failed"),
            "total_failed": (data or {}).get("total_failed"),
            "files": [str(item) for item in ((data or {}).get("files") or [])],
            "rules": (describe_manual_rules(settings) if name == MANUAL_JAIL else describe_rules(info, settings))
            if data else None,
            "permanent": isinstance(settings.get("bantime"), int) and settings["bantime"] < 0,
            "bantime": settings.get("bantime"),
            "bans_truncated": bool((data or {}).get("bans_truncated")),
        })
    return jails


class _BanMatcher:
    """Tell whether an address is covered by a ban, including subnet bans.

    Fail2ban jails can hold a range such as ``57.141.0.0/16``; the log only
    ever names single addresses, so ranges are matched by membership.
    """

    def __init__(self, banned: Iterable[str]) -> None:
        self.exact: set[str] = set()
        self.networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for value in banned:
            network = _ban_network(value)
            if network is not None and network.num_addresses > 1:
                self.networks.append(network)
            else:
                self.exact.add(_canonical_ip(value))

    def __call__(self, ip: str) -> bool:
        canonical = _canonical_ip(ip)
        if canonical in self.exact:
            return True
        if not self.networks:
            return False
        try:
            address = ipaddress.ip_address(canonical)
        except ValueError:
            return False
        return any(address in network for network in self.networks)


def _ban_network(value: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    try:
        return ipaddress.ip_network(value.strip(), strict=False)
    except ValueError:
        return None


def _latest_in_network(
    network: ipaddress.IPv4Network | ipaddress.IPv6Network,
    events: list[LogEvent],
    requests: dict[str, AddressRequests],
) -> str | None:
    """Describe the newest log activity from any address inside ``network``."""

    seen: set[str] = set()
    latest: LogEvent | None = None
    latest_request: tuple[datetime, str] | None = None
    for event in events:
        ip = _canonical_ip(event.ip)
        try:
            inside = ipaddress.ip_address(ip) in network
        except ValueError:
            inside = False
        if not inside:
            continue
        seen.add(ip)
        if event.kind != EVENT_LOGIN_SUCCESS:
            latest = event
    for ip, seen_requests in requests.items():
        try:
            inside = ipaddress.ip_address(ip) in network
        except ValueError:
            inside = False
        if not inside:
            continue
        seen.add(ip)
        if latest_request is None or seen_requests.last_seen > latest_request[0]:
            latest_request = (seen_requests.last_seen, ip)
    if latest is not None:
        text = f"{latest.label}: {latest.detail}".rstrip(": ") + f" from {_canonical_ip(latest.ip)}"
    elif latest_request is not None:
        text = f"{EVENT_LABELS[EVENT_REQUEST]} from {latest_request[1]}"
    else:
        return None
    if len(seen) > 1:
        text += f" ({len(seen)} addresses in this range seen)"
    return text


def build_bans(
    snapshot: SnapshotRead,
    jails: list[dict[str, Any]],
    events: Iterable[LogEvent],
    requests: dict[str, AddressRequests] | None = None,
) -> list[dict[str, Any]]:
    labels = {jail["name"]: jail["label"] for jail in jails}
    events = list(events)
    requests = requests or {}
    latest: dict[tuple[str, str], LogEvent] = {}
    latest_any: dict[str, LogEvent] = {}
    for event in events:
        if event.kind == EVENT_LOGIN_SUCCESS:
            continue
        ip = _canonical_ip(event.ip)
        latest_any[ip] = event
        if event.jail:
            latest[(event.jail, ip)] = event
    rows = []
    for jail in (snapshot.data or {}).get("jails") or []:
        if not isinstance(jail, dict):
            continue
        name = str(jail.get("name") or "")
        for ban in jail.get("bans") or []:
            if not isinstance(ban, dict) or not ban.get("ip"):
                continue
            ip = str(ban["ip"])
            network = _ban_network(ip)
            if network is not None and network.num_addresses > 1:
                reason = _latest_in_network(network, events, requests)
            else:
                canonical = _canonical_ip(ip)
                event = latest.get((name, canonical)) or latest_any.get(canonical)
                if event is not None:
                    reason = f"{event.label}: {event.detail}".rstrip(": ")
                elif canonical in requests:
                    reason = EVENT_LABELS[EVENT_REQUEST]
                else:
                    reason = None
            seconds = ban.get("ban_seconds")
            rows.append({
                "ip": ip,
                "jail": name,
                "jail_label": labels.get(name, name),
                "banned_at": ban.get("banned_at"),
                "unbans_at": ban.get("unbans_at"),
                "permanent": isinstance(seconds, int) and seconds < 0,
                "reason": reason,
            })
    rows.sort(key=lambda row: row["banned_at"] or "", reverse=True)
    return rows


def build_activity(events: list[LogEvent], banned_ips: set[str]) -> dict[str, Any]:
    counts = Counter(event.kind for event in events)
    per_ip: dict[str, Counter] = {}
    last_seen: dict[str, datetime] = {}
    for event in events:
        if event.kind == EVENT_LOGIN_SUCCESS:
            continue
        per_ip.setdefault(event.ip, Counter())[event.kind] += 1
        last_seen[event.ip] = event.occurred_at
    is_banned = _BanMatcher(banned_ips)
    top: dict[bool, list[dict[str, Any]]] = {True: [], False: []}
    for ip, kinds in sorted(per_ip.items(), key=lambda item: (-sum(item[1].values()), item[0])):
        if all(len(rows) >= TOP_ADDRESSES for rows in top.values()):
            break
        rows = top[is_banned(ip)]
        if len(rows) < TOP_ADDRESSES:
            rows.append({
                "ip": ip,
                "total": sum(kinds.values()),
                "breakdown": ", ".join(
                    f"{kinds[kind]} {EVENT_LABELS[kind].lower()}"
                    for kind in (EVENT_LOGIN_FAIL, EVENT_TRAP, EVENT_PROBE)
                    if kinds.get(kind)
                ),
                "last_seen": last_seen[ip].isoformat(),
                **_address_flags(ip),
            })
    return {
        "counts": [
            {"kind": kind, "label": EVENT_LABELS[kind], "count": counts.get(kind, 0)}
            for kind in (EVENT_LOGIN_FAIL, EVENT_TRAP, EVENT_PROBE, EVENT_LOGIN_SUCCESS)
        ],
        "addresses": len(per_ip),
        "top_blocked": top[True],
        "top_unblocked": top[False],
        "latest": [
            {**event.as_dict(), "blocked": is_banned(_canonical_ip(event.ip)), **_address_flags(event.ip)}
            for event in reversed(events[-LATEST_EVENTS:])
        ],
    }


def _canonical_ip(value: str) -> str:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return value
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address)


def build_connections(
    events: list[LogEvent],
    banned_ips: set[str],
    requests: dict[str, AddressRequests] | None = None,
) -> list[dict[str, Any]]:
    """One row per address seen in the log window, newest first."""

    rows: dict[str, dict[str, Any]] = {}

    def note(ip: str, kind: str, count: int, first: datetime, last: datetime) -> None:
        row = rows.get(ip)
        if row is None:
            row = rows[ip] = {"ip": ip, "first_seen": first, "last_seen": last, "kinds": Counter(), "latest": None}
        row["kinds"][kind] += count
        row["first_seen"] = min(row["first_seen"], first)
        row["last_seen"] = max(row["last_seen"], last)
        # Requests are timed to the second, so on a tie the sign-in or
        # security event logged during that request names the last event.
        rank = (last, kind != EVENT_REQUEST)
        if row["latest"] is None or rank >= row["latest"][0]:
            row["latest"] = (rank, EVENT_LABELS[kind])

    for ip, seen in (requests or {}).items():
        note(ip, EVENT_REQUEST, seen.count, seen.first_seen, seen.last_seen)
    for event in events:
        note(_canonical_ip(event.ip), event.kind, 1, event.occurred_at, event.occurred_at)
    is_banned = _BanMatcher(banned_ips)
    ordered = sorted(rows.values(), key=lambda row: (row["last_seen"], row["ip"]), reverse=True)
    return [
        {
            "ip": row["ip"],
            "first_seen": row["first_seen"].isoformat(),
            "last_seen": row["last_seen"].isoformat(),
            "total": sum(row["kinds"].values()),
            "breakdown": _breakdown(row["kinds"]),
            "last_event": row["latest"][1],
            "blocked": is_banned(row["ip"]),
            **_address_flags(row["ip"]),
        }
        for row in ordered[:MAX_CONNECTIONS]
    ]


def _address_flags(value: str) -> dict[str, bool]:
    """Whether a block can be offered, and whether the address is private."""

    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return {"blockable": False, "private": False}
    return {
        "blockable": not (address.is_loopback or address.is_unspecified or address.is_multicast),
        "private": not address.is_global,
    }


def _breakdown(kinds: Counter) -> str:
    parts = [
        f"{kinds[kind]} {EVENT_LABELS[kind].lower()}"
        for kind in (EVENT_LOGIN_SUCCESS, EVENT_LOGIN_FAIL, EVENT_TRAP, EVENT_PROBE)
        if kinds.get(kind)
    ]
    requests = kinds.get(EVENT_REQUEST)
    if requests:
        parts.append(f"{requests} request{'' if requests == 1 else 's'}")
    return ", ".join(parts)


def build_overview(log_path: Path | None, status_path: Path | None, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    log = read_recent_events(log_path, now)
    snapshot = load_snapshot(status_path, now)
    jails = build_jails(snapshot) if snapshot.state == "ok" else []
    events = log.events or []
    bans = build_bans(snapshot, jails, events, log.requests) if snapshot.state == "ok" else []
    banned_ips = {row["ip"] for row in bans}
    fail2ban = (snapshot.data or {}).get("fail2ban") or {}
    connections = build_connections(events, banned_ips, log.requests)
    activity = build_activity(events, banned_ips)
    activity["addresses"] = len({_canonical_ip(event.ip) for event in events} | set(log.requests or {}))
    activity["requests"] = log.request_count
    return {
        "health": build_health(log, snapshot, jails, now),
        "snapshot": {
            "state": snapshot.state,
            "generated_at": snapshot.generated_at.isoformat() if snapshot.generated_at else None,
            "age_seconds": snapshot.age_seconds,
            "stale": snapshot.stale,
            "fail2ban_version": fail2ban.get("version"),
            "fail2ban_running": bool(fail2ban.get("running")),
            "release": (snapshot.data or {}).get("release"),
        },
        "jails": jails,
        "bans": bans,
        "activity": activity,
        "connections": connections,
        "log_path": log.path,
        "log_truncated": log.truncated,
        "log_covered_since": log.covered_since.isoformat() if log.covered_since else None,
    }
