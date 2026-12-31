"""Defensive DMARC aggregate (RUA), forensic (RUF) and SMTP TLS (TLS-RPT) report ingestion."""
from __future__ import annotations

import hashlib
import io
import json
import re
import secrets
import zipfile
import zlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.message import Message
from email import policy
from email.parser import BytesParser
from pathlib import PurePosixPath
from typing import Any

from defusedxml import ElementTree as ET

_REPORT_EXTENSIONS = (".xml", ".json")
_MAX_SESSION_COUNT = 2**63 - 1

# RFC 8460 section 4.3 result types, worded for people who run a business
# rather than a mail server.
TLS_FAILURE_REASONS = {
    "starttls-not-supported": "The mail server did not offer encryption",
    "certificate-host-mismatch": "The certificate is for a different server name",
    "certificate-expired": "The certificate has expired",
    "certificate-not-trusted": "The certificate is not from a trusted issuer",
    "validation-failure": "The secure connection could not be verified",
    "tlsa-invalid": "The DANE (TLSA) record does not match the certificate",
    "dnssec-invalid": "The DNSSEC check failed",
    "dane-required": "The sender requires DANE, but no valid record was found",
    "sts-policy-fetch-error": "The MTA-STS policy file could not be downloaded",
    "sts-policy-invalid": "The MTA-STS policy file is not valid",
    "sts-webpki-invalid": "The MTA-STS policy website certificate is not valid",
}

CODE_RE = re.compile(r"(?i)^DMARC\+([A-Za-z0-9_-]{16,32})@([A-Za-z0-9.-]+)$")


class DmarcInputError(ValueError):
    """An attachment is unsafe, malformed, or exceeds configured limits."""


@dataclass(frozen=True)
class IngestionLimits:
    compressed_bytes: int = 5 * 1024 * 1024
    expanded_bytes: int = 25 * 1024 * 1024
    attachments: int = 10
    xml_depth: int = 32
    records: int = 100_000


def generate_company_code() -> str:
    """Return 144 bits encoded with the URL/email-safe base64 alphabet."""
    return secrets.token_urlsafe(18)


def reporting_address(code: str, domain: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,32}", code or ""):
        raise ValueError("Invalid DMARC reporting code")
    domain = domain.strip().lower().rstrip(".")
    if not domain or "@" in domain:
        raise ValueError("Invalid DMARC reporting domain")
    return f"DMARC+{code}@{domain}"


def routing_code(recipient: str) -> str | None:
    match = CODE_RE.fullmatch(recipient.strip())
    return match.group(1) if match else None


async def company_reporting_address(company_id: int) -> str | None:
    """Return the first active M365 DMARC address (legacy helper)."""
    addresses = await company_reporting_addresses(company_id)
    return addresses[0] if addresses else None


async def company_reporting_addresses(company_id: int) -> list[str]:
    """Return every distinct active DMARC mailbox assigned to a company."""
    from app.repositories import m365_mail_accounts as mailbox_repo
    mailboxes = await mailbox_repo.list_dmarc_accounts(company_id=company_id)
    addresses: list[str] = []
    seen: set[str] = set()
    for mailbox in mailboxes:
        address = str(mailbox.get("user_principal_name") or "").strip()
        key = address.casefold()
        if mailbox.get("active") and address and key not in seen:
            addresses.append(address)
            seen.add(key)
    return addresses


def _policy_domain_candidates(domain: str | None) -> list[str]:
    candidate = str(domain or "").strip().lower().rstrip(".")
    if not candidate or "@" in candidate:
        return []
    labels = [label for label in candidate.split(".") if label]
    if len(labels) < 2:
        return []
    return [".".join(labels[index:]) for index in range(0, len(labels) - 1)]


async def _resolve_company_id_from_domain(domain: str | None) -> int | None:
    from app.repositories import companies as company_repo
    for candidate in _policy_domain_candidates(domain):
        company = await company_repo.get_company_by_email_domain(candidate)
        if company and company.get("id") is not None:
            return int(company["id"])
    return None


def _select_target_company_id(
    *,
    resolved_company_id: int | None,
    routed_company_id: int | None,
    mailbox_company_id: int | None,
) -> int | None:
    return resolved_company_id or routed_company_id or mailbox_company_id


def _safe_xml(data: bytes, limits: IngestionLimits) -> bytes:
    if len(data) > limits.expanded_bytes:
        raise DmarcInputError("Expanded attachment exceeds limit")
    return data


def _bounded_gunzip(payload: bytes, limit: int) -> bytes:
    """Decompress gzip ``payload`` without ever producing more than ``limit`` bytes."""

    output = bytearray()
    remaining = payload
    while remaining:
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            chunk = decompressor.decompress(remaining, limit - len(output) + 1)
        except zlib.error as exc:
            raise DmarcInputError("Invalid gzip attachment") from exc
        output.extend(chunk)
        if len(output) > limit or decompressor.unconsumed_tail:
            raise DmarcInputError("Expanded attachment exceeds limit")
        if not decompressor.eof:
            raise DmarcInputError("Invalid gzip attachment")
        # Concatenated gzip members are valid; trailing zero padding is ignored.
        remaining = decompressor.unused_data.lstrip(b"\x00")
    return bytes(output)


def unpack_attachment(filename: str, payload: bytes, limits: IngestionLimits | None = None) -> list[tuple[str, bytes]]:
    limits = limits or IngestionLimits()
    if len(payload) > limits.compressed_bytes:
        raise DmarcInputError("Compressed attachment exceeds limit")
    lower = filename.lower()
    if lower.endswith(_REPORT_EXTENSIONS):
        return [(filename, _safe_xml(payload, limits))]
    if lower.endswith((".gz", ".gzip")):
        data = _bounded_gunzip(payload, limits.expanded_bytes)
        if data.startswith((b"PK\x03\x04", b"\x1f\x8b")):
            raise DmarcInputError("Nested archives are not accepted")
        return [(filename.rsplit(".", 1)[0], _safe_xml(data, limits))]
    if lower.endswith(".zip"):
        output: list[tuple[str, bytes]] = []
        try:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                files = [item for item in archive.infolist() if not item.is_dir()]
                if len(files) > limits.attachments:
                    raise DmarcInputError("Attachment count exceeds limit")
                if sum(item.file_size for item in files) > limits.expanded_bytes:
                    raise DmarcInputError("Expanded archive exceeds limit")
                for item in files:
                    path = PurePosixPath(item.filename.replace("\\", "/"))
                    if path.is_absolute() or ".." in path.parts or len(path.parts) != 1:
                        raise DmarcInputError("Unsafe archive path")
                    if not item.filename.lower().endswith(_REPORT_EXTENSIONS):
                        raise DmarcInputError("Archive member is not an XML or JSON report")
                    data = archive.read(item)
                    if data.startswith((b"PK\x03\x04", b"\x1f\x8b")):
                        raise DmarcInputError("Nested archives are not accepted")
                    output.append((item.filename, _safe_xml(data, limits)))
        except zipfile.BadZipFile as exc:
            raise DmarcInputError("Invalid zip attachment") from exc
        return output
    raise DmarcInputError("Only XML, JSON, gzip, and zip attachments are accepted")


def _text(node: Any, path: str, *, required: bool = False) -> str | None:
    value = node.findtext(path)
    value = value.strip() if value else None
    if required and not value:
        raise DmarcInputError(f"Missing required DMARC field: {path}")
    return value


def parse_aggregate_xml(data: bytes, limits: IngestionLimits | None = None) -> dict[str, Any]:
    limits = limits or IngestionLimits()
    _safe_xml(data, limits)
    try:
        root = ET.fromstring(data)
    except Exception as exc:
        raise DmarcInputError("Malformed or unsafe XML") from exc
    if root.tag.split("}")[-1] != "feedback":
        raise DmarcInputError("Root element must be feedback")
    def depth(node: Any, level: int = 1) -> int:
        return max([level, *(depth(child, level + 1) for child in list(node))])
    if depth(root) > limits.xml_depth:
        raise DmarcInputError("XML depth exceeds limit")
    records = root.findall("record")
    if len(records) > limits.records:
        raise DmarcInputError("Record count exceeds limit")
    begin = int(_text(root, "report_metadata/date_range/begin", required=True) or 0)
    end = int(_text(root, "report_metadata/date_range/end", required=True) or 0)
    parsed: dict[str, Any] = {
        "reporter": _text(root, "report_metadata/org_name", required=True),
        "report_id": _text(root, "report_metadata/report_id", required=True),
        "date_begin": datetime.fromtimestamp(begin, timezone.utc),
        "date_end": datetime.fromtimestamp(end, timezone.utc),
        "domain": _text(root, "policy_published/domain", required=True),
        "adkim": _text(root, "policy_published/adkim"), "aspf": _text(root, "policy_published/aspf"),
        "policy": _text(root, "policy_published/p", required=True),
        "subdomain_policy": _text(root, "policy_published/sp"),
        "nonexistent_policy": _text(root, "policy_published/np"),
        "percentage": int(_text(root, "policy_published/pct") or 100), "records": [],
        "content_sha256": hashlib.sha256(data).hexdigest(),
    }
    for node in records:
        row = node.find("row")
        identifiers = node.find("identifiers")
        if row is None or identifiers is None:
            raise DmarcInputError("Record is missing row or identifiers")
        item = {"source_ip": _text(row, "source_ip", required=True),
                "message_count": int(_text(row, "count", required=True) or 0),
                "disposition": _text(row, "policy_evaluated/disposition", required=True),
                "dkim_result": _text(row, "policy_evaluated/dkim", required=True),
                "spf_result": _text(row, "policy_evaluated/spf", required=True),
                "header_from": _text(identifiers, "header_from", required=True),
                "envelope_from": _text(identifiers, "envelope_from"), "envelope_to": _text(identifiers, "envelope_to"),
                "auth_results": []}
        auth = node.find("auth_results")
        if auth is not None:
            for mechanism in ("dkim", "spf"):
                for result in auth.findall(mechanism):
                    item["auth_results"].append({"mechanism": mechanism, "domain": _text(result, "domain", required=True),
                        "selector": _text(result, "selector"), "scope": _text(result, "scope"),
                        "result": _text(result, "result", required=True), "human_result": _text(result, "human_result")})
        parsed["records"].append(item)
    return parsed


def is_tls_report(data: bytes) -> bool:
    """TLS reports are JSON objects; DMARC aggregate reports are XML."""
    return data.removeprefix(b"\xef\xbb\xbf").lstrip()[:1] == b"{"


def _tls_object(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DmarcInputError(f"Missing or invalid TLS report field: {name}")
    return value


def _tls_list(value: Any, name: str) -> list[Any]:
    if not isinstance(value, list):
        raise DmarcInputError(f"Missing or invalid TLS report field: {name}")
    return value


def _tls_text(source: dict[str, Any], name: str, limit: int, *, required: bool = False) -> str | None:
    value = source.get(name)
    value = value.strip()[:limit] if isinstance(value, str) else None
    if required and not value:
        raise DmarcInputError(f"Missing or invalid TLS report field: {name}")
    return value or None


def _tls_count(source: dict[str, Any], name: str) -> int:
    value = source.get(name)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_SESSION_COUNT:
        raise DmarcInputError(f"Missing or invalid TLS report field: {name}")
    return value


def _tls_datetime(source: dict[str, Any], name: str) -> datetime:
    value = _tls_text(source, name, 64, required=True)
    try:
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise DmarcInputError(f"Missing or invalid TLS report field: {name}") from exc


def _sts_policy_mode(policy_string: Any) -> str | None:
    lines = policy_string if isinstance(policy_string, list) else str(policy_string or "").splitlines()
    for line in lines:
        key, _, value = str(line).partition(":")
        if key.strip().lower() == "mode" and value.strip().lower() in {"enforce", "testing", "none"}:
            return value.strip().lower()
    return None


def parse_tls_report(data: bytes, limits: IngestionLimits | None = None) -> dict[str, Any]:
    """Parse an RFC 8460 SMTP TLS report."""
    limits = limits or IngestionLimits()
    _safe_xml(data, limits)
    try:
        root = json.loads(data.decode("utf-8-sig"))
    except (ValueError, RecursionError) as exc:
        raise DmarcInputError("Malformed TLS report JSON") from exc
    root = _tls_object(root, "report")
    date_range = _tls_object(root.get("date-range"), "date-range")
    entries = _tls_list(root.get("policies"), "policies")
    if not entries:
        raise DmarcInputError("TLS report has no policies")
    policies: list[dict[str, Any]] = []
    records = len(entries)
    for entry in entries:
        entry = _tls_object(entry, "policies")
        policy = _tls_object(entry.get("policy"), "policy")
        summary = _tls_object(entry.get("summary"), "summary")
        details = _tls_list(entry.get("failure-details") or [], "failure-details")
        records += len(details)
        if records > limits.records:
            raise DmarcInputError("Record count exceeds limit")
        policy_type = str(_tls_text(policy, "policy-type", 32, required=True)).lower()
        failures = []
        for detail in details:
            detail = _tls_object(detail, "failure-details")
            failures.append({
                "result_type": str(_tls_text(detail, "result-type", 64, required=True)).lower(),
                "failed_sessions": _tls_count(detail, "failed-session-count"),
                "sending_mta_ip": _tls_text(detail, "sending-mta-ip", 45),
                "receiving_mx_hostname": _tls_text(detail, "receiving-mx-hostname", 255),
                "receiving_mx_helo": _tls_text(detail, "receiving-mx-helo", 255),
                "receiving_ip": _tls_text(detail, "receiving-ip", 45),
                "failure_reason_code": _tls_text(detail, "failure-reason-code", 255),
                "additional_information": _tls_text(detail, "additional-information", 1000),
            })
        policies.append({
            "domain": str(_tls_text(policy, "policy-domain", 255, required=True)).lower().rstrip("."),
            "policy_type": policy_type,
            "policy_mode": _sts_policy_mode(policy.get("policy-string")) if policy_type == "sts" else None,
            "successful_sessions": _tls_count(summary, "total-successful-session-count"),
            "failed_sessions": _tls_count(summary, "total-failure-session-count"),
            "failures": failures,
        })
    return {
        "reporter": _tls_text(root, "organization-name", 255, required=True),
        "report_id": _tls_text(root, "report-id", 255, required=True),
        "date_begin": _tls_datetime(date_range, "start-datetime"),
        "date_end": _tls_datetime(date_range, "end-datetime"),
        "policies": policies,
        "content_sha256": hashlib.sha256(data).hexdigest(),
    }


def tls_failure_reason(result_type: str) -> str:
    """Return a plain-language reason, or a readable form of an unknown type."""
    known = TLS_FAILURE_REASONS.get(result_type)
    return known or result_type.replace("-", " ").capitalize()


def tls_policy_label(policy_type: str, policy_mode: str | None = None) -> str:
    if policy_type == "sts":
        mode = {"enforce": "enforced", "testing": "testing only", "none": "turned off"}.get(policy_mode or "")
        return f"MTA-STS, {mode}" if mode else "MTA-STS"
    if policy_type == "tlsa":
        return "DANE"
    if policy_type == "no-policy-found":
        return "No policy published"
    return policy_type


def _naive_utc(value: Any) -> datetime:
    """A stored time; MySQL returns a datetime and SQLite returns text."""
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed


def _axis_ticks(peak: int) -> list[int]:
    """Round axis values from zero to at least ``peak``, in at most five steps."""
    power = 1
    while True:
        for size in (1, 2, 5):
            step = size * power
            if step * 5 >= peak:
                return [step * index for index in range(-(-max(peak, 1) // step) + 1)]
        power *= 10


def daily_message_chart(
    rows: list[dict[str, Any]], start: datetime, end: datetime
) -> dict[str, Any]:
    """Messages for each UTC day from ``start`` up to ``end`` (naive UTC, exclusive).

    Reports give one total for the period they cover, usually a day, so each
    counts towards the day in the middle of its period. Reports that only touch
    the edge of the range are totalled in ``outside`` rather than shown on a
    day they are not about.
    """
    first = start.date()
    last = (end - timedelta(microseconds=1)).date()
    counts: dict[date, int] = {
        first + timedelta(days=offset): 0 for offset in range((last - first).days + 1)
    }
    outside = 0
    for row in rows:
        begin, finish = _naive_utc(row["date_begin"]), _naive_utc(row["date_end"])
        day = (begin + (finish - begin) / 2).date()
        messages = int(row["messages"] or 0)
        if day in counts:
            counts[day] += messages
        else:
            outside += messages
    busiest = max(counts, key=lambda day: counts[day])
    ticks = _axis_ticks(counts[busiest])
    label_every = -(-len(counts) // 6)
    return {
        "days": [
            {
                "date": day,
                "messages": messages,
                "share": messages / ticks[-1],
                "labelled": index % label_every == 0,
                "minor": index % (label_every * 2) != 0,
            }
            for index, (day, messages) in enumerate(counts.items())
        ],
        "ticks": [{"value": tick, "share": tick / ticks[-1]} for tick in ticks],
        "total": sum(counts.values()),
        "busiest": {"date": busiest, "messages": counts[busiest]},
        "outside": outside,
    }


def parse_forensic_report(data: bytes, limits: IngestionLimits | None = None) -> dict[str, Any]:
    """Parse an RFC 6591/5965 ARF report without retaining message content."""
    limits = limits or IngestionLimits()
    _safe_xml(data, limits)
    try:
        message = BytesParser(policy=policy.default).parsebytes(data)
    except Exception as exc:
        raise DmarcInputError("Malformed forensic report") from exc

    feedback = message
    if message.is_multipart():
        feedback = next(
            (part for part in message.walk() if part.get_content_type() == "message/feedback-report"),
            None,
        )
        if feedback is None:
            raise DmarcInputError("Forensic report has no feedback section")
        payload = feedback.get_payload()
        if isinstance(payload, list) and payload:
            feedback = payload[0]
        else:
            raw = feedback.get_payload(decode=True)
            feedback = BytesParser(policy=policy.default).parsebytes(raw or b"")

    feedback_type = str(feedback.get("Feedback-Type") or "").lower()
    if feedback_type != "auth-failure":
        raise DmarcInputError("Forensic report is not an authentication failure")

    def field(name: str) -> str | None:
        value = feedback.get(name)
        return str(value).strip()[:1000] if value else None

    arrival = field("Arrival-Date")
    arrival_at: datetime | None = None
    if arrival:
        from email.utils import parsedate_to_datetime
        try:
            arrival_at = parsedate_to_datetime(arrival)
            if arrival_at.tzinfo is None:
                arrival_at = arrival_at.replace(tzinfo=timezone.utc)
            arrival_at = arrival_at.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            arrival_at = None
    source_ip = field("Source-IP")
    reported_domain = field("Reported-Domain")
    if not source_ip and not reported_domain:
        raise DmarcInputError("Forensic report has no source IP or reported domain")
    return {
        "feedback_type": feedback_type,
        "user_agent": field("User-Agent"),
        "version": field("Version"),
        "arrival_at": arrival_at,
        "source_ip": source_ip,
        "reported_domain": reported_domain,
        "delivery_result": field("Delivery-Result"),
        "auth_failure": field("Auth-Failure"),
        "authentication_results": field("Authentication-Results"),
        "original_mail_from": field("Original-Mail-From"),
        "original_rcpt_to": field("Original-Rcpt-To"),
        "dkim_domain": field("DKIM-Domain"),
        "dkim_selector": field("DKIM-Selector"),
        "identity_alignment": field("Identity-Alignment"),
        "content_sha256": hashlib.sha256(data).hexdigest(),
    }


def attachments_from_message(message: Message, limits: IngestionLimits | None = None) -> list[tuple[str, bytes]]:
    limits = limits or IngestionLimits()
    parts = [part for part in message.walk() if part.get_filename()]
    if len(parts) > limits.attachments:
        raise DmarcInputError("Attachment count exceeds limit")
    result: list[tuple[str, bytes]] = []
    for part in parts:
        result.extend(unpack_attachment(str(part.get_filename()), part.get_payload(decode=True) or b"", limits))
    return result


async def ingest_attachment(*, recipient: str, message_id: str, filename: str, payload: bytes,
                            received_at: datetime, metadata: str | None = None,
                            limits: IngestionLimits | None = None,
                            company_id: int | None = None) -> list[int]:
    """Persist then process one delivery; unresolved/malformed input is quarantined.

    Company assignment prefers report domains matched against configured
    company email domains. Recipient routing hints or mailbox-level company
    values are used only as fallback identifiers.
    """
    from app.repositories import dmarc as repo
    limits = limits or IngestionLimits()
    attachment_hash = hashlib.sha256(payload).hexdigest()
    code = routing_code(recipient)
    routed_company_id: int | None = None
    company = await repo.company_by_code(code) if code else None
    if company and company.get("id") is not None:
        routed_company_id = int(company["id"])
    mailbox_company_id = int(company_id) if company_id is not None else None
    import_id = await repo.create_import(company_id=mailbox_company_id, message_id=message_id,
        attachment_hash=attachment_hash, filename=filename, received_at=received_at.astimezone(timezone.utc), metadata=metadata)
    created: list[int] = []
    assigned_company_ids: set[int] = set()
    try:
        lower = filename.lower()
        # Graph does not reliably preserve an ARF extension, so also detect the
        # standard feedback header in either a raw report or MIME container.
        forensic_payload = re.search(br"(?im)^Feedback-Type:\s*auth-failure\s*$", payload[:65536])
        if lower.endswith((".eml", ".arf")) or forensic_payload:
            report = parse_forensic_report(payload, limits)
            resolved_company_id = await _resolve_company_id_from_domain(
                report.get("reported_domain")
            )
            target_company_id = _select_target_company_id(
                resolved_company_id=resolved_company_id,
                routed_company_id=routed_company_id,
                mailbox_company_id=mailbox_company_id,
            )
            if target_company_id is None:
                raise DmarcInputError("Forensic report could not be assigned")
            assigned_company_ids.add(target_company_id)
            created.append(
                await repo.save_forensic_report(
                    target_company_id, import_id, report, attachment_hash
                )
            )
        else:
            for _, content in unpack_attachment(filename, payload, limits):
                if is_tls_report(content):
                    tls_report = parse_tls_report(content, limits)
                    # A report normally covers one domain, but nothing stops a
                    # provider listing several, so never store one company's
                    # policy under another. Resolve them all before saving any.
                    policies_by_company: dict[int, list[dict[str, Any]]] = {}
                    for tls_policy in tls_report["policies"]:
                        target_company_id = _select_target_company_id(
                            resolved_company_id=await _resolve_company_id_from_domain(
                                tls_policy["domain"]
                            ),
                            routed_company_id=routed_company_id,
                            mailbox_company_id=mailbox_company_id,
                        )
                        if target_company_id is None:
                            raise DmarcInputError("Policy domain could not be assigned")
                        policies_by_company.setdefault(target_company_id, []).append(tls_policy)
                    for target_company_id, tls_policies in policies_by_company.items():
                        assigned_company_ids.add(target_company_id)
                        created.append(
                            await repo.save_tls_report(
                                target_company_id,
                                import_id,
                                {**tls_report, "policies": tls_policies},
                            )
                        )
                    continue
                report = parse_aggregate_xml(content, limits)
                resolved_company_id = await _resolve_company_id_from_domain(
                    report.get("domain")
                )
                target_company_id = _select_target_company_id(
                    resolved_company_id=resolved_company_id,
                    routed_company_id=routed_company_id,
                    mailbox_company_id=mailbox_company_id,
                )
                if target_company_id is None:
                    raise DmarcInputError("Policy domain could not be assigned")
                assigned_company_ids.add(target_company_id)
                created.append(
                    await repo.save_report(
                        target_company_id, import_id, report, attachment_hash
                    )
                )
        if len(assigned_company_ids) == 1:
            await repo.set_import_company(import_id, next(iter(assigned_company_ids)))
        elif len(assigned_company_ids) > 1:
            await repo.set_import_company(import_id, None)
        await repo.mark_import(import_id, "processed", content_hash=attachment_hash)
    except DmarcInputError as exc:
        await repo.set_import_company(import_id, None)
        await repo.mark_import(import_id, "quarantined", str(exc)[:1000])
    except Exception:
        # Recoverable infrastructure failures retain the persisted import. Do
        # not log the recipient, MIME body, XML, or credentials.
        await repo.mark_import(import_id, "retry", "Temporary processing failure")
        raise
    return created
