"""Regression coverage for the shared, ticket-style table column filters."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_shared_tables_build_typed_column_filter_menus() -> None:
    javascript = (ROOT / "app/static/js/tables.js").read_text(encoding="utf-8")

    assert "setupColumnFilters()" in javascript
    assert "data-table-column-filters-disabled" in javascript
    assert "table-column-filter__toggle" in javascript
    assert "data-table-column-filter-apply" in javascript
    assert "['greater', 'Greater than']" in javascript
    assert "['before', 'Before']" in javascript


def test_shared_table_filters_use_ticket_filter_visual_language() -> None:
    css = (ROOT / "app/static/css/app.css").read_text(encoding="utf-8")

    assert ".table-column-filter__panel" in css
    assert ".table-column-filter--active .table-column-filter__toggle" in css
    assert "var(--color-primary, #2563eb)" in css



def test_multi_option_filters_can_offer_a_fixed_list_of_values() -> None:
    javascript = (ROOT / "app/static/js/tables.js").read_text(encoding="utf-8")

    assert "function parseFilterValues(raw)" in javascript
    assert "header.getAttribute('data-filter-values')" in javascript
    assert "fixedValues ||" in javascript


def test_open_filter_panels_float_above_scrolling_table_wrappers() -> None:
    """Short tables sit in overflow-x: auto wrappers, which clipped the menu."""
    javascript = (ROOT / "app/static/js/tables.js").read_text(encoding="utf-8")

    assert "function positionColumnFilterPanel(panel, anchor)" in javascript
    assert "panel.style.position = 'fixed'" in javascript
    assert "window.addEventListener('scroll', repositionOpenPanels, true);" in javascript


def test_open_filter_panels_move_to_body_so_sticky_headers_cannot_clip_them() -> None:
    """The sticky thead's backdrop-filter made it the fixed panel's containing
    block, so short tables (e.g. Fail2ban recent connections) still clipped it."""
    javascript = (ROOT / "app/static/js/tables.js").read_text(encoding="utf-8")
    css = (ROOT / "app/static/css/app.css").read_text(encoding="utf-8")

    assert "function openColumnFilterPanel(menu)" in javascript
    assert "if (panel.parentNode !== document.body) document.body.append(panel);" in javascript
    assert "function closeColumnFilterPanel(menu)" in javascript
    assert "if (panel.parentNode !== menu) menu.append(panel);" in javascript
    assert "forEach(closeColumnFilterPanel)" in javascript
    panel_rule = css.split(".table-column-filter__panel {", 1)[1].split("}", 1)[0]
    assert "text-transform: none;" in panel_rule


def test_column_filters_offer_has_value_and_has_no_value() -> None:
    """Users can filter a column on whether it is filled in, without a value."""
    javascript = (ROOT / "app/static/js/tables.js").read_text(encoding="utf-8")

    assert "['has_value', 'Has a value'], ['no_value', 'Has no value']" in javascript
    assert ".concat(PRESENCE_FILTER_OPERATORS)" in javascript
    assert "if (filter.operator === 'has_value') return cellHasValue(cellValue);" in javascript
    assert "if (filter.operator === 'no_value') return !cellHasValue(cellValue);" in javascript
    # Multi-option columns get the operator picker too, so they can use presence checks.
    assert "['any_of', 'Is any of']" in javascript
    assert "if (type !== 'multi') panel.append(operator);" not in javascript


def test_ticket_column_filters_offer_has_value_and_has_no_value() -> None:
    javascript = (ROOT / "app/static/js/ticket_views.js").read_text(encoding="utf-8")

    assert "operators.push(['has_value', 'Has a value'], ['no_value', 'Has no value']);" in javascript
    assert "operator === 'has_value' || operator === 'no_value' || value !== ''" in javascript
    assert "return filter.operator === 'has_value' ? hasValue : !hasValue;" in javascript


def test_hidden_filter_value_controls_stay_hidden() -> None:
    css = (ROOT / "app/static/css/app.css").read_text(encoding="utf-8")

    assert ".table-column-filter__panel [hidden] { display: none; }" in css
    assert ".ticket-column-filter__panel [hidden] { display: none; }" in css


def test_macro_tables_bind_their_toolbar_search_by_data_table_id() -> None:
    """data_table emits data-table-id but no id, so the search box must find it by that."""
    javascript = (ROOT / "app/static/js/tables.js").read_text(encoding="utf-8")

    assert "const dataTableId = table.getAttribute('data-table-id');" in javascript
    assert "controllers.set(dataTableId, controller);" in javascript


def test_active_column_filters_are_listed_above_the_table_with_clear_buttons() -> None:
    """A filter on a hidden column was invisible, so techs could not find or
    remove it. Every filtered table now lists its filters above the table."""
    javascript = (ROOT / "app/static/js/tables.js").read_text(encoding="utf-8")
    css = (ROOT / "app/static/css/app.css").read_text(encoding="utf-8")

    assert "function renderActiveFilterBar(table, items, onClearAll)" in javascript
    assert "data-table-active-filter-remove" in javascript
    assert "data-table-active-filters-clear" in javascript
    assert "clearAll.textContent = 'Clear all filters';" in javascript
    assert "note.textContent = 'Column hidden';" in javascript
    assert "hidden: isColumnHidden(header)," in javascript
    assert "clearAllColumnFilters()" in javascript
    assert "this.table.addEventListener('table:columns-changed', () => this.renderActiveFilters());" in javascript
    # The header menu's own Clear button and the bar share one code path.
    assert "this.clearColumnFilters([key]);" in javascript
    assert "window.MyPortalActiveFilters = {" in javascript
    assert ".table-active-filters__chip--hidden-column" in css
    assert ".table-active-filters[hidden] { display: none; }" in css


def test_column_pickers_announce_visibility_changes_to_the_filter_bar() -> None:
    for script in ("table_columns.js", "ticket_columns.js"):
        javascript = (ROOT / "app/static/js" / script).read_text(encoding="utf-8")
        assert "new CustomEvent('table:columns-changed')" in javascript


def test_ticket_workspace_lists_and_clears_its_column_filters() -> None:
    javascript = (ROOT / "app/static/js/ticket_views.js").read_text(encoding="utf-8")

    assert "renderActiveFilterBar()" in javascript
    assert "window.MyPortalActiveFilters" in javascript
    assert "this.clearColumnFilters(Object.keys(this.filterState.columnFilters || {}))" in javascript
    assert "table.addEventListener('table:columns-changed', () => this.renderActiveFilterBar());" in javascript
