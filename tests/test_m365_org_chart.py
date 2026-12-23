from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader

from app.features.m365_admin import org_chart_routes as routes
from app.security.menu_permissions import MENU_PERMISSIONS
from app.services import m365_org_chart as service


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _staff(staff_id, first, last, title="Staff", manager=None, email=None, department=None):
    return {
        "id": staff_id,
        "first_name": first,
        "last_name": last,
        "job_title": title,
        "manager_name": manager,
        "email": email or f"{first.lower()}@example.com",
        "department": department,
    }


def _names(nodes):
    return [node.name for node in nodes]


def test_chart_runs_top_down_from_the_person_without_a_manager():
    chart = service.build_org_chart(
        [
            _staff(1, "Dana", "Director", "Director"),
            _staff(2, "Mia", "Manager", "Ops Manager", manager="Dana Director"),
            _staff(3, "Sam", "Smith", "Engineer", manager="Mia Manager"),
            _staff(4, "Alex", "Adams", "Engineer", manager="mia@example.com"),
            _staff(5, "Lee", "Long", "Accountant", manager="Director, Dana"),
        ],
        set(),
    )

    assert _names(chart.roots) == ["Dana Director"]
    director = chart.roots[0]
    assert _names(director.reports) == ["Lee Long", "Mia Manager"]
    assert _names(director.reports[1].reports) == ["Alex Adams", "Sam Smith"]
    assert director.team_size == 4
    assert chart.no_manager == []
    assert chart.shown_count == 5


def test_people_without_a_job_title_are_skipped_and_their_reports_move_up():
    chart = service.build_org_chart(
        [
            _staff(1, "Dana", "Director", "Director"),
            _staff(2, "Mia", "Manager", "  ", manager="Dana Director"),
            _staff(3, "Sam", "Smith", "Engineer", manager="Mia Manager"),
            _staff(4, "Nora", "None", None),
        ],
        set(),
    )

    assert _names(chart.roots[0].reports) == ["Sam Smith"]
    assert chart.without_job_title == 2
    assert chart.shown_count == 2
    assert chart.no_manager == []


def test_hidden_people_are_listed_separately_and_their_reports_move_up():
    chart = service.build_org_chart(
        [
            _staff(1, "Dana", "Director", "Director"),
            _staff(2, "Mia", "Manager", "Ops Manager", manager="Dana Director"),
            _staff(3, "Sam", "Smith", "Engineer", manager="Mia Manager"),
        ],
        {2},
    )

    assert _names(chart.roots[0].reports) == ["Sam Smith"]
    assert [person.name for person in chart.hidden] == ["Mia Manager"]


def test_hiding_the_top_person_promotes_their_reports():
    chart = service.build_org_chart(
        [
            _staff(1, "Dana", "Director", "Director"),
            _staff(2, "Mia", "Manager", "Ops Manager", manager="Dana Director"),
            _staff(3, "Sam", "Smith", "Engineer", manager="Mia Manager"),
        ],
        {1},
    )

    assert _names(chart.roots) == ["Mia Manager"]


def test_people_without_a_manager_or_team_are_listed_separately():
    chart = service.build_org_chart(
        [
            _staff(1, "Dana", "Director", "Director"),
            _staff(2, "Mia", "Manager", "Ops Manager", manager="Dana Director"),
            _staff(3, "Una", "Unassigned", "Receptionist"),
            _staff(4, "Gus", "Ghost", "Engineer", manager="Somebody Left"),
            _staff(5, "Hal", "Hidden-boss", "Tech", manager="Bea Boss"),
            _staff(6, "Bea", "Boss", "Lead"),
        ],
        {6},
    )

    assert _names(chart.roots) == ["Dana Director"]
    by_name = {person.name: person for person in chart.no_manager}
    assert list(by_name) == ["Gus Ghost", "Hal Hidden-boss", "Una Unassigned"]
    assert by_name["Una Unassigned"].manager_status == "none"
    assert by_name["Gus Ghost"].manager_status == "not_found"
    assert by_name["Gus Ghost"].listed_manager == "Somebody Left"
    assert by_name["Hal Hidden-boss"].manager_status == "not_shown"


def test_manager_loops_and_self_references_do_not_lose_anyone():
    chart = service.build_org_chart(
        [
            _staff(1, "Ann", "A", "Lead", manager="Bob B"),
            _staff(2, "Bob", "B", "Lead", manager="Ann A"),
            _staff(3, "Cat", "C", "Tech", manager="Cat C"),
        ],
        set(),
    )

    def walk(nodes):
        for node in nodes:
            yield node.staff_id
            yield from walk(node.reports)

    placed = list(walk(chart.roots)) + [person.staff_id for person in chart.no_manager]
    assert sorted(placed) == [1, 2, 3]
    assert [person.staff_id for person in chart.no_manager] == [3]


def test_ambiguous_manager_names_match_no_one():
    chart = service.build_org_chart(
        [
            _staff(1, "Chris", "Lee", "Director", email="chris1@example.com"),
            _staff(2, "Chris", "Lee", "Director", email="chris2@example.com"),
            _staff(3, "Sam", "Smith", "Engineer", manager="Chris Lee"),
            _staff(4, "Pat", "Park", "Engineer", manager="chris2@example.com"),
        ],
        set(),
    )

    assert _names(chart.roots) == ["Chris Lee"]
    assert chart.roots[0].staff_id == 2
    assert {person.name: person.manager_status for person in chart.no_manager}["Sam Smith"] == "not_found"


@pytest.mark.anyio("asyncio")
async def test_set_hidden_rejects_staff_outside_the_company(monkeypatch):
    monkeypatch.setattr(service, "list_active_staff", AsyncMock(return_value=[_staff(1, "Dana", "D")]))
    hide = AsyncMock()
    monkeypatch.setattr(service.org_chart_repo, "hide_staff", hide)

    with pytest.raises(LookupError):
        await service.set_hidden(5, 99, True, 1)
    hide.assert_not_awaited()

    await service.set_hidden(5, 1, True, 7)
    hide.assert_awaited_once_with(5, 1, 7)


@pytest.mark.anyio("asyncio")
async def test_hide_route_audits_and_redirects(monkeypatch):
    monkeypatch.setattr(routes, "_context", AsyncMock(return_value=({"id": 9}, 5, None)))
    set_hidden = AsyncMock(return_value={"first_name": "Dana", "last_name": "Director"})
    monkeypatch.setattr(routes.org_chart_service, "set_hidden", set_hidden)
    audit = AsyncMock()
    monkeypatch.setattr(routes.audit_service, "record", audit)

    response = await routes.hide_from_org_chart(object(), 3)

    assert response.status_code == 303
    assert set_hidden.await_args.args == (5, 3, True, 9)
    assert audit.await_args.kwargs["action"] == "m365.org_chart.hide"
    assert routes._context.await_args.kwargs == {"write": True}


@pytest.mark.anyio("asyncio")
async def test_show_route_handles_unknown_staff(monkeypatch):
    monkeypatch.setattr(routes, "_context", AsyncMock(return_value=({"id": 9}, 5, None)))
    monkeypatch.setattr(routes.org_chart_service, "set_hidden", AsyncMock(side_effect=LookupError()))
    audit = AsyncMock()
    monkeypatch.setattr(routes.audit_service, "record", audit)

    response = await routes.show_on_org_chart(object(), 3)

    assert response.status_code == 303
    audit.assert_not_awaited()


def test_menu_permission_registered():
    keys = {p.key: p for p in MENU_PERMISSIONS}
    assert keys["menu.m365.org_chart"].group == "Office 365"


def test_migration_creates_hidden_staff_table():
    sql = (Path(__file__).parent.parent / "migrations" / "652_m365_org_chart_hidden_staff.sql").read_text()
    assert sql.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS m365_org_chart_hidden_staff" in sql
    assert "UNIQUE (company_id, staff_id)" in sql


def test_sidebar_links_the_org_chart():
    base = (Path(__file__).parent.parent / "app" / "templates" / "base.html").read_text()
    assert base.count('href="/m365/org-chart"') == 2
    assert "menu_access.get('menu.m365.org_chart')" in base


def test_template_renders_chart_sections_and_hide_forms():
    chart = service.build_org_chart(
        [
            _staff(1, "Dana", "Director", "Director"),
            _staff(2, "Mia", "Manager", "Ops Manager", manager="Dana Director"),
            _staff(3, "Una", "Unassigned", "Receptionist"),
            _staff(4, "Hal", "Hidden", "Tech"),
            _staff(5, "Gus", "Ghost", "Engineer", manager="Somebody Left"),
        ],
        {4},
    )
    base = "".join("{% block " + b + " %}{% endblock %}" for b in ("header_actions", "styles", "content", "scripts"))
    env = Environment(loader=ChoiceLoader([DictLoader({"base.html": base}), FileSystemLoader("app/templates")]))
    html = env.get_template("m365/org_chart.html").render(
        chart=chart, can_write=True, csrf_token="tok", static_url=lambda p: p,
    )

    tree = html.split('class="orgc-canvas"', 1)[1].split("orgc-unassigned-title", 1)[0]
    assert "Dana Director" in tree and "Mia Manager" in tree
    assert "Una Unassigned" not in tree
    assert "/m365/org-chart/staff/2/hide" in html
    assert "/m365/org-chart/staff/4/show" in html
    assert "/m365/org-chart/staff/4/hide" not in html
    assert "Somebody Left" in html
    assert 'name="_csrf" value="tok"' in html

    read_only = env.get_template("m365/org_chart.html").render(
        chart=chart, can_write=False, csrf_token="tok", static_url=lambda p: p,
    )
    assert "/m365/org-chart/staff/" not in read_only


def test_template_lays_out_teams_vertically_with_wrapping_peers():
    """Staff without reports wrap side by side; managers stack below them."""
    chart = service.build_org_chart(
        [
            _staff(1, "Dana", "Director", "Director"),
            _staff(2, "Mia", "Manager", "Ops Manager", manager="Dana Director"),
            _staff(3, "Ava", "Assistant", "Assistant", manager="Dana Director"),
            _staff(4, "Tom", "Tech", "Tech", manager="Mia Manager"),
            _staff(5, "Tia", "Tech", "Tech", manager="Mia Manager"),
        ],
        set(),
    )
    base = "".join("{% block " + b + " %}{% endblock %}" for b in ("header_actions", "styles", "content", "scripts"))
    env = Environment(loader=ChoiceLoader([DictLoader({"base.html": base}), FileSystemLoader("app/templates")]))
    html = env.get_template("m365/org_chart.html").render(
        chart=chart, can_write=False, csrf_token="tok", static_url=lambda p: p,
    )

    tree = html.split('class="orgc-canvas"', 1)[1].split("orgc-unassigned-title", 1)[0]
    # Dana's reports: the assistant sits in the wrapping peer row, ahead of Mia's team.
    dana_reports = tree.split('id="orgc-reports-1"', 1)[1]
    assert dana_reports.index("orgc-peers") < dana_reports.index("Ava Assistant")
    assert dana_reports.index("Ava Assistant") < dana_reports.index("Mia Manager")
    assert 'class="orgc-branch orgc-branch--team"' in dana_reports
    # Mia's two techs share one peer row.
    mia_reports = tree.split('id="orgc-reports-2"', 1)[1]
    assert mia_reports.count("orgc-peers") == 1
    assert mia_reports.count("orgc-peer-list") == 1
    css = Path("app/static/css/m365_org_chart.css").read_text()
    assert "width: max-content" not in css
    assert "flex-wrap: wrap" in css.split("\n.orgc-peer-list {", 1)[1].split("}", 1)[0]


def _export_chart():
    return service.build_org_chart(
        [
            _staff(1, "Dana", "Director", "Director", department="Leadership"),
            _staff(2, "Mia", "Manager", "Ops Manager", manager="Dana Director"),
            _staff(3, "Ava", "Assistant", "Assistant", manager="Dana Director"),
            _staff(4, "Tom", "Tech", "Tech", manager="Mia Manager"),
            _staff(5, "Una", "Unassigned", "Receptionist"),
            _staff(6, "Gus", "Ghost", "Engineer", manager="Somebody Left"),
            _staff(7, "Hal", "Hidden", "Tech", manager="Dana Director"),
        ],
        {7},
    )


def test_table_rows_follow_the_chart_then_list_people_without_a_manager():
    rows = service.table_rows(_export_chart())

    assert [(row.name, row.level, row.reports_to) for row in rows] == [
        ("Dana Director", 0, ""),
        ("Ava Assistant", 1, "Dana Director"),
        ("Mia Manager", 1, "Dana Director"),
        ("Tom Tech", 2, "Mia Manager"),
        ("Gus Ghost", 0, "Somebody Left"),
        ("Una Unassigned", 0, ""),
    ]
    dana = rows[0]
    assert (dana.direct_reports, dana.team_size, dana.department) == (2, 3, "Leadership")
    assert rows[4].on_chart is False and rows[4].manager_status == "not_found"
    assert "Hal Hidden" not in [row.name for row in rows]


def _pdf_env():
    return Environment(loader=FileSystemLoader("app/templates"), autoescape=True)


def test_pdf_template_shows_the_chart_and_the_table():
    chart = _export_chart()
    html = _pdf_env().get_template("m365/org_chart_pdf.html").render(
        chart=chart, rows=service.table_rows(chart), company={"name": "Acme <Pty>"},
        generated="16 Dec 2026 05:00 UTC",
    )

    drawing = html.split('class="pdf-chart"', 1)[1].split('class="pdf-table"', 1)[0]
    assert "Dana Director" in drawing and "Tom Tech" in drawing
    assert "Una Unassigned" not in drawing
    table = html.split('class="pdf-table"', 1)[1]
    assert table.count("<tr") == 1 + 6
    assert "Somebody Left" in table and "Manager not found" in table
    assert "Acme &lt;Pty&gt;" in html
    assert "Hal Hidden" not in html


def test_pdf_template_without_reporting_lines_explains_why():
    chart = service.build_org_chart([_staff(5, "Una", "Unassigned", "Receptionist")], set())
    html = _pdf_env().get_template("m365/org_chart_pdf.html").render(
        chart=chart, rows=service.table_rows(chart), company=None, generated="today",
    )
    assert "No reporting lines yet" in html
    assert "Una Unassigned" in html.split('class="pdf-table"', 1)[1]


@pytest.mark.anyio("asyncio")
async def test_export_pdf_route_renders_audits_and_downloads(monkeypatch):
    monkeypatch.setattr(routes, "_context", AsyncMock(return_value=({"id": 9}, 5, None)))
    monkeypatch.setattr(routes.org_chart_service, "get_org_chart", AsyncMock(return_value=_export_chart()))
    monkeypatch.setattr(routes.company_repo, "get_company_by_id", AsyncMock(return_value={"name": "Acme Pty Ltd"}))
    audit = AsyncMock()
    monkeypatch.setattr(routes.audit_service, "record", audit)
    rendered: list[str] = []

    async def fake_render(html: str) -> bytes:
        rendered.append(html)
        return b"%PDF-1.7 fake"

    monkeypatch.setattr(routes, "_html_to_pdf", fake_render)
    monkeypatch.setattr(routes, "_main", lambda: type("M", (), {"templates": type("T", (), {"env": _pdf_env()})()})())

    response = await routes.export_org_chart_pdf(object())

    assert response.status_code == 200
    assert response.media_type == "application/pdf"
    assert response.body == b"%PDF-1.7 fake"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="org-chart-acme-pty-ltd-') and disposition.endswith('.pdf"')
    assert response.headers["cache-control"] == "no-store"
    assert "Tom Tech" in rendered[0]
    assert audit.await_args.kwargs["action"] == "m365.org_chart.export"
    assert audit.await_args.kwargs["after"] == {"company_id": 5, "format": "pdf"}
    assert routes._context.await_args.kwargs == {}


@pytest.mark.anyio("asyncio")
async def test_export_pdf_route_respects_page_access(monkeypatch):
    denied = object()
    monkeypatch.setattr(routes, "_context", AsyncMock(return_value=(None, None, denied)))
    assert await routes.export_org_chart_pdf(object()) is denied


def test_page_offers_pdf_export():
    chart = _export_chart()
    base = "".join("{% block " + b + " %}{% endblock %}" for b in ("header_actions", "styles", "content", "scripts"))
    env = Environment(loader=ChoiceLoader([DictLoader({"base.html": base}), FileSystemLoader("app/templates")]))
    html = env.get_template("m365/org_chart.html").render(
        chart=chart, can_write=False, csrf_token="tok", static_url=lambda p: p,
    )
    assert 'href="/m365/org-chart/export.pdf"' in html
    assert "Export to PDF" in html


def test_pdf_staff_table_stays_within_the_page_width():
    """Long unbroken emails and titles must wrap, not push the table off the page."""
    from weasyprint import HTML

    long_email = "chong.yeechua.executiveassistanttothechiefexecutive@biglaboratoriesaustralia.com.au"
    staff = [_staff(1, "Chong Yew", "Chua", "Executive", email=long_email, department="Leadership")]
    staff += [
        _staff(
            index,
            f"Person{index}",
            "Withaverylonglastnamethatdoesnotbreak",
            "Seniorprincipalinfrastructureandoperationsengineer",
            manager="Chong Yew Chua",
            email=f"person{index}.withaverylonglastnamethatdoesnotbreak@biglaboratoriesaustralia.com.au",
            department="Infrastructureandoperationsdepartment",
        )
        for index in range(2, 6)
    ]
    chart = service.build_org_chart(staff, set())
    html = _pdf_env().get_template("m365/org_chart_pdf.html").render(
        chart=chart, rows=service.table_rows(chart), company={"name": "Big Laboratories"}, generated="today",
    )
    html = html.replace("<style>", "<style>body { font-family: 'DejaVu Sans', sans-serif !important; }", 1)
    document = HTML(string=html).render()

    def boxes(box):
        yield box
        for child in getattr(box, "children", []) or []:
            yield from boxes(child)

    overflowing = []
    for number, page in enumerate(document.pages, start=1):
        page_box = page._page_box
        right_edge = page_box.margin_width() - page_box.margin_right
        for box in boxes(page_box):
            if box is page_box or not hasattr(box, "border_width"):
                continue
            box_right = box.position_x + box.margin_left + box.border_width()
            if box_right > right_edge + 0.5:
                overflowing.append((number, type(box).__name__, round(box_right - right_edge, 1)))
    assert overflowing == []
