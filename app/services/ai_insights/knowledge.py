"""Reports about the knowledge base and customer documentation."""

from __future__ import annotations

import re
from collections import Counter
from datetime import timedelta

from app.repositories import ai_insight_sources as records

from . import common
from .core import Evidence, Report, Section, Source, Subject, compact, day, register, text

_WORD = re.compile(r"[a-z][a-z0-9]{3,}")
_COMMON = {
    "with", "from", "that", "this", "have", "your", "will", "when", "then", "what", "where", "which", "using", "into", "user",
    "users", "guide", "about", "setting", "settings", "working", "issue", "issues", "problem", "help", "need", "needs", "please",
    "request", "windows", "office", "microsoft", "computer", "email", "cannot", "unable", "error", "after", "before", "does",
}


def _article(row, body: str = "", **more) -> Source:
    return Source(
        f"article:{row['id']}", str(row["title"])[:160], "knowledge base article",
        compact({"summary": text(row.get("summary"), 250), "last_changed": day(row.get("updated_at"))[:10],
                 "review_due": day(row.get("review_due_at"))[:10], "text": text(body, 1600), **more}),
        f"/knowledge-base/articles/{row['slug']}",
    )


async def _missing_articles(subject: Subject) -> Evidence:
    since = common.ago(days=60)
    solved = [row for row in await records.tickets_closed_since(since, limit=200) if str(row.get("resolution_steps") or "").strip()]
    asked = await records.low_rated_answers(since)
    articles = await records.articles()
    categories = Counter(str(row.get("category") or "Uncategorised") for row in solved)
    sources = [
        Source(source.id, source.label, source.provenance, {
            "category": source.data.get("category"), "company": source.data.get("company"), "steps": text(row.get("resolution_steps"), 300)},
            source.url, source.company_id)
        for source, row in _pairs(await common.tickets(solved[:90]), solved)
    ]
    sources = [
        Source(f"question:{row['id']}", "Question the AI could not answer well", "question asked in search",
               compact({"question": text(row["question"], 300), "reason": row.get("reason"), "comment": text(row.get("comment"), 200)}))
        for row in asked[:25]
    ] + sources
    titles = "; ".join(str(article["title"])[:80] for article in articles[-150:])
    if sources:
        sources.insert(0, Source("titles", "Articles that already exist", "knowledge base titles", {"titles": titles[:8000]}, "/knowledge-base"))
    return Evidence(
        figures=[("Tickets solved in 60 days with steps recorded", len(solved)), ("Articles published", len(articles)),
                 ("Answers rated not helpful", len(asked)), ("Busiest category", categories.most_common(1)[0][0] if categories else "None")],
        sources=sources,
    )


def _pairs(sources, rows):
    by_id = {f"ticket:{row['id']}": row for row in rows}
    return [(source, by_id[source.id]) for source in sources]


def _words(title: str) -> set[str]:
    return set(_WORD.findall(title.lower())) - _COMMON


def similar_articles(articles: list[dict], limit: int = 12) -> list[tuple[int, int]]:
    """Pairs of articles whose titles are about the same thing, most alike first."""

    words = {int(row["id"]): _words(str(row["title"])) for row in articles}
    ids = [article_id for article_id, found in words.items() if len(found) >= 2]
    pairs = []
    for position, first in enumerate(ids):
        for second in ids[position + 1:]:
            shared = len(words[first] & words[second])
            if shared >= 2 and shared / len(words[first] | words[second]) >= 0.5:
                pairs.append((shared / len(words[first] | words[second]), first, second))
    return [(first, second) for _, first, second in sorted(pairs, reverse=True)[:limit]]


async def _article_review(subject: Subject) -> Evidence:
    articles = await records.articles(limit=1000)
    by_id = {int(row["id"]): row for row in articles}
    today = common.now()
    overdue = [row for row in articles if row.get("review_due_at") and (common.as_datetime(row["review_due_at"]) or today) < today]
    old = [row for row in articles if (common.as_datetime(row.get("updated_at")) or today) < today - timedelta(days=540)]
    pairs = similar_articles(articles)
    chosen: dict[int, dict] = {}
    for first, second in pairs[:8]:
        chosen.setdefault(first, {"looks_like": by_id[second]["title"]})
        chosen.setdefault(second, {"looks_like": by_id[first]["title"]})
    for row in [*overdue, *old]:
        if len(chosen) < 26:
            chosen.setdefault(int(row["id"]), {})
    texts = await records.article_texts(list(chosen))
    return Evidence(
        figures=[("Articles published", len(articles)), ("Past their review date", len(overdue)),
                 ("Not changed for 18 months", len(old)), ("Pairs about the same thing", len(pairs))],
        sources=[_article(by_id[article_id], texts.get(article_id, ""), **more) for article_id, more in chosen.items()],
        notes=["Only the start of each article was compared."] if chosen else [],
    )


def asset_source(row, **more) -> Source:
    return Source(
        f"asset:{row['id']}", str(row.get("name") or f"Asset {row['id']}")[:120], "asset register",
        compact({"type": row.get("asset_type") or row.get("type"), "system": row.get("os_name"), "location": row.get("location"),
                 "importance": row.get("criticality"), "warranty_ends": day(row.get("warranty_end_date"))[:10],
                 "owner": row.get("owner"), **more}),
        f"/assets/{row['id']}", row.get("company_id"),
    )


async def environment(company_id: int) -> tuple[list[tuple[str, object]], list[Source]]:
    """What MyPortal knows about a customer's equipment, network, backups and websites."""

    assets = await records.assets(company_id)
    devices, networks = await records.network_devices(company_id), await records.ip_networks(company_id)
    racks, websites, backups = await records.racks(company_id), await records.websites(company_id), await records.backup_jobs(company_id)
    types = Counter(str(row.get("asset_type") or row.get("type") or "Other") for row in assets)
    important = [row for row in assets if re.search(r"server|firewall|switch|router|nas|storage|critical|high", " ".join(
        str(row.get(key) or "") for key in ("asset_type", "type", "os_name", "criticality")), re.I)]
    sources = [asset_source({**row, "company_id": company_id}) for row in important[:40]]
    sources += [Source(f"network:{row['id']}", f"Network {row['name']}", "network register",
                       compact({"range": row["cidr"], "notes": text(row.get("description"), 200)}), "/network-map", company_id) for row in networks]
    sources += [Source(f"device:{row['id']}", f"Network device {row.get('hostname') or row.get('ip_address')}", "network scan",
                       compact({"type": row.get("device_type"), "maker": row.get("vendor"), "address": row.get("ip_address"),
                                "notes": text(row.get("description"), 150), "state": row.get("state")}), "/network-map", company_id) for row in devices[:40]]
    sources += [Source(f"rack:{row['id']}", f"Rack {row['name']}", "rack register",
                       compact({"location": row.get("location"), "units": row.get("unit_count"), "items": row.get("item_count"),
                                "notes": text(row.get("description"), 200)}), "/racks", company_id) for row in racks]
    sources += [Source(f"website:{row['id']}", f"Website {row['name']}", "website register",
                       compact({"address": row["url"], "certificate_ends": day(row.get("certificate_expires_at"))[:10],
                                "domain_ends": day(row.get("domain_expires_at"))[:10]}), "/websites", company_id) for row in websites]
    sources += [Source(f"backup:{row['id']}", f"Backup {row['name']}", "backup register",
                       compact({"how_often": row.get("frequency"), "from": text(row.get("source"), 200), "to": text(row.get("destinations"), 200),
                                "notes": text(row.get("notes"), 200)}), f"/backups/{row['id']}", company_id) for row in backups]
    figures: list[tuple[str, object]] = [
        ("Assets", len(assets)), ("Servers, storage and network equipment", len(important)), ("Network devices seen", len(devices)),
        ("Networks", len(networks)), ("Backups", len(backups)), ("Most common equipment", ", ".join(f"{name} ({total})" for name, total in types.most_common(4)) or "None"),
    ]
    return figures, sources


async def _site_document(subject: Subject) -> Evidence:
    figures, sources = await environment(int(subject.id or 0))
    return Evidence(figures=figures, sources=sources)


register(
    Report(
        key="missing_articles", label="Articles worth writing", group="Knowledge", scope="portal", gather=_missing_articles, makes_tickets=False,
        description="Problems you keep solving that have no knowledge base article.",
        instructions="Suggest knowledge base articles that are missing. Suggest one only when several tickets or unanswered "
                     "questions show the need and no existing title covers it. Say who it is for and what it must explain.",
        sections=(Section("customers", "For customers", "things people could solve themselves"),
                  Section("technicians", "For technicians", "fixes the team repeats")),
        nothing="No solved tickets with steps, or poorly answered questions, in the last 60 days.",
    ),
    Report(
        key="article_review", label="Articles to check", group="Knowledge", scope="portal", gather=_article_review, makes_tickets=False,
        description="Articles that look out of date, repeat each other or disagree.",
        instructions="Review knowledge base articles. Say two articles disagree only when their text gives different instructions "
                     "for the same thing, and quote the difference. Say one is out of date only when its text names an old version, "
                     "a retired product or a past date.",
        sections=(Section("disagree", "Articles that disagree", "both articles and what differs"),
                  Section("outdated", "Probably out of date", "what is old and what to check"),
                  Section("merge", "Could be one article", "articles that say the same thing")),
        nothing="No article is past its review date, old or a near copy of another.",
    ),
    Report(
        key="site_document", label="Site summary", group="Knowledge", scope="company", gather=_site_document, makes_tickets=False,
        description="A readable summary of a customer\u2019s equipment, network, backups and websites, with what is missing.",
        instructions="Write site documentation a technician can read before a first visit. Group related equipment. Do not guess "
                     "how things connect; say when the records do not show it.",
        sections=(Section("equipment", "Main equipment", "servers, storage and what each is for"),
                  Section("network", "Network", "ranges, network equipment and racks"),
                  Section("services", "Backups and websites", "what protects and serves the business"),
                  Section("gaps", "Not recorded", "important details the records are missing")),
        nothing="MyPortal has no equipment, network, backup or website records for this company.",
    ),
)
