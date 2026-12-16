"""Build a top-down org chart from active staff and their listed managers.

Managers are recorded on a staff member as free text (``manager_name``), so
each one is matched to another active staff member by full name, by
"Last, First" or by email address.

People without a job title, and people hidden from the chart, are left off;
anyone reporting to them is drawn under the nearest manager above them who is
shown. People with no manager assigned (or whose listed manager cannot be
found) and nobody reporting to them are listed separately.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from app.repositories import m365_org_chart as org_chart_repo
from app.repositories import staff as staff_repo


@dataclass
class OrgChartNode:
    staff_id: int
    name: str
    job_title: str
    department: str
    email: str
    initials: str
    reports: list["OrgChartNode"] = field(default_factory=list)

    @property
    def team_size(self) -> int:
        """Everyone shown below this person on the chart."""
        return sum(1 + report.team_size for report in self.reports)


@dataclass
class OrgChartPerson:
    staff_id: int
    name: str
    job_title: str
    department: str
    email: str
    initials: str
    listed_manager: str = ""
    # "none": no manager listed; "not_found": the listed manager is not an
    # active staff member; "not_shown": the manager is hidden or has no title.
    manager_status: str = "none"


@dataclass
class OrgChart:
    roots: list[OrgChartNode]
    no_manager: list[OrgChartPerson]
    hidden: list[OrgChartPerson]
    without_job_title: int
    shown_count: int


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def _key(value: Any) -> str:
    return _clean(value).casefold()


def _full_name(staff: dict[str, Any]) -> str:
    return _clean(f"{staff.get('first_name') or ''} {staff.get('last_name') or ''}")


def _initials(name: str) -> str:
    parts = [part for part in name.split(" ") if part]
    if not parts:
        return "?"
    letters = parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")
    return letters.upper()


def _manager_lookup(staff: Iterable[dict[str, Any]]) -> dict[str, int]:
    """Map every way a manager may be written to that staff member's ID.

    A name shared by two people is ambiguous, so it matches neither.
    """
    lookup: dict[str, int] = {}
    ambiguous: set[str] = set()
    for member in staff:
        staff_id = int(member["id"])
        first = _clean(member.get("first_name"))
        last = _clean(member.get("last_name"))
        keys = {_key(f"{first} {last}"), _key(f"{last}, {first}"), _key(f"{last} {first}")}
        email = _key(member.get("email"))
        if email:
            keys.add(email)
        for key in keys:
            if not key or key == ",":
                continue
            if key in lookup and lookup[key] != staff_id:
                ambiguous.add(key)
            lookup.setdefault(key, staff_id)
    for key in ambiguous:
        lookup.pop(key, None)
    return lookup


def build_org_chart(staff: list[dict[str, Any]], hidden_ids: set[int]) -> OrgChart:
    """Arrange active staff into a top-down chart."""
    members = {int(member["id"]): member for member in staff}
    lookup = _manager_lookup(members.values())

    manager_of: dict[int, int | None] = {}
    for staff_id, member in members.items():
        listed = _clean(member.get("manager_name"))
        manager_id = lookup.get(_key(listed)) if listed else None
        manager_of[staff_id] = manager_id if manager_id != staff_id else None

    def is_shown(staff_id: int) -> bool:
        return staff_id not in hidden_ids and bool(_clean(members[staff_id].get("job_title")))

    def shown_manager(staff_id: int) -> int | None:
        """Nearest manager above this person who is on the chart."""
        seen = {staff_id}
        current = manager_of.get(staff_id)
        while current is not None and current not in seen:
            if is_shown(current):
                return current
            seen.add(current)
            current = manager_of.get(current)
        return None

    shown_ids = [staff_id for staff_id in members if is_shown(staff_id)]
    parent: dict[int, int | None] = {staff_id: shown_manager(staff_id) for staff_id in shown_ids}

    # Two people listed as each other's manager would never reach the top;
    # break each loop so everyone still appears once.
    for staff_id in sorted(shown_ids):
        path: list[int] = []
        current: int | None = staff_id
        while current is not None and current not in path:
            path.append(current)
            current = parent.get(current)
        if current is not None:
            parent[current] = None

    def describe(staff_id: int) -> dict[str, Any]:
        member = members[staff_id]
        name = _full_name(member) or _clean(member.get("email")) or f"Staff #{staff_id}"
        return {
            "staff_id": staff_id,
            "name": name,
            "job_title": _clean(member.get("job_title")),
            "department": _clean(member.get("department")),
            "email": _clean(member.get("email")),
            "initials": _initials(name),
        }

    nodes = {staff_id: OrgChartNode(**describe(staff_id)) for staff_id in shown_ids}
    for staff_id in shown_ids:
        parent_id = parent[staff_id]
        if parent_id is not None:
            nodes[parent_id].reports.append(nodes[staff_id])

    def sort_tree(node: OrgChartNode) -> None:
        node.reports.sort(key=lambda report: (report.name.casefold(), report.staff_id))
        for report in node.reports:
            sort_tree(report)

    roots: list[OrgChartNode] = []
    no_manager: list[OrgChartPerson] = []
    for staff_id in shown_ids:
        if parent[staff_id] is not None:
            continue
        node = nodes[staff_id]
        if node.reports:
            sort_tree(node)
            roots.append(node)
        else:
            listed = _clean(members[staff_id].get("manager_name"))
            if not listed:
                status = "none"
            elif manager_of[staff_id] is None:
                status = "not_found"
            else:
                status = "not_shown"
            no_manager.append(
                OrgChartPerson(**describe(staff_id), listed_manager=listed, manager_status=status)
            )

    roots.sort(key=lambda node: (-node.team_size, node.name.casefold(), node.staff_id))
    no_manager.sort(key=lambda person: (person.name.casefold(), person.staff_id))
    hidden = sorted(
        (OrgChartPerson(**describe(staff_id)) for staff_id in members if staff_id in hidden_ids),
        key=lambda person: (person.name.casefold(), person.staff_id),
    )
    without_job_title = sum(
        1
        for staff_id, member in members.items()
        if staff_id not in hidden_ids and not _clean(member.get("job_title"))
    )
    return OrgChart(
        roots=roots,
        no_manager=no_manager,
        hidden=hidden,
        without_job_title=without_job_title,
        shown_count=len(shown_ids),
    )


async def list_active_staff(company_id: int) -> list[dict[str, Any]]:
    """Enabled, current staff for the company (excluding package mailboxes)."""
    return await staff_repo.list_staff(
        company_id,
        enabled=True,
        exclude_ex_staff=True,
        exclude_package_staff=True,
    )


@dataclass
class OrgChartRow:
    """One person in the table view of the chart."""

    name: str
    job_title: str
    department: str
    email: str
    reports_to: str
    level: int
    direct_reports: int
    team_size: int
    on_chart: bool = True
    manager_status: str = "none"


def table_rows(chart: OrgChart) -> list[OrgChartRow]:
    """Everyone shown, in chart order, then the people with no manager assigned."""
    rows: list[OrgChartRow] = []

    def walk(node: OrgChartNode, level: int, manager: str) -> None:
        rows.append(
            OrgChartRow(
                name=node.name,
                job_title=node.job_title,
                department=node.department,
                email=node.email,
                reports_to=manager,
                level=level,
                direct_reports=len(node.reports),
                team_size=node.team_size,
            )
        )
        for report in node.reports:
            walk(report, level + 1, node.name)

    for root in chart.roots:
        walk(root, 0, "")
    for person in chart.no_manager:
        rows.append(
            OrgChartRow(
                name=person.name,
                job_title=person.job_title,
                department=person.department,
                email=person.email,
                reports_to=person.listed_manager,
                level=0,
                direct_reports=0,
                team_size=0,
                on_chart=False,
                manager_status=person.manager_status,
            )
        )
    return rows


async def get_org_chart(company_id: int) -> OrgChart:
    staff = await list_active_staff(company_id)
    hidden_ids = await org_chart_repo.list_hidden_staff_ids(company_id)
    return build_org_chart(staff, hidden_ids)


async def set_hidden(company_id: int, staff_id: int, hidden: bool, user_id: int | None) -> dict[str, Any]:
    """Hide or show an active staff member. Raises ``LookupError`` when unknown."""
    staff = await list_active_staff(company_id)
    member = next((item for item in staff if int(item["id"]) == staff_id), None)
    if member is None:
        raise LookupError("Staff member not found")
    if hidden:
        await org_chart_repo.hide_staff(company_id, staff_id, user_id)
    else:
        await org_chart_repo.show_staff(company_id, staff_id)
    return member
