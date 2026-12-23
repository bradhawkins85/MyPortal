// Converts an automation's saved filters to the rows of the filter builder and back.
// toBuilder() returns null for filters the rows can't show exactly, so the editor
// keeps those as JSON instead of dropping part of them.
(function () {
  'use strict';

  const OPERATORS = {
    match: 'equals',
    equals: 'equals',
    not_equals: 'not_equals',
    in: 'in',
    not_in: 'not_in',
    greater_than: 'greater_than',
    gt: 'greater_than',
    greater_than_or_equal: 'greater_than_or_equal',
    gte: 'greater_than_or_equal',
    less_than: 'less_than',
    lt: 'less_than',
    less_than_or_equal: 'less_than_or_equal',
    lte: 'less_than_or_equal',
    starts_with: 'starts_with',
    ends_with: 'ends_with',
    contains: 'contains',
    not_contains: 'not_contains',
    regex: 'regex',
  };

  const isObject = (value) => Boolean(value) && typeof value === 'object' && !Array.isArray(value);

  // "Resolved,Closed" and ["Resolved", "Closed"] mean the same to "in" and "not in".
  const listValue = (operator, value) => {
    if (operator !== 'in' && operator !== 'not_in') {
      return value;
    }
    const items = typeof value === 'string' ? value.split(',').map((item) => item.trim()).filter(Boolean) : value;
    const plain = Array.isArray(items) && items.length > 0
      && items.every((item) => typeof item === 'string' && item && item === item.trim() && !item.includes(','));
    return plain ? items.join(', ') : value;
  };

  // One spelling for filters that mean the same, to compare what goes in with what comes out.
  const simplify = (node) => {
    if (!isObject(node)) {
      return { unsupported: node };
    }
    const keys = Object.keys(node);
    if (keys.length !== 1) {
      return { unsupported: node };
    }
    const [key] = keys;
    const value = node[key];
    if (key === 'all' || key === 'any') {
      if (!Array.isArray(value) || value.length < 1) {
        return { unsupported: node };
      }
      const clauses = value.map(simplify);
      return clauses.length === 1 ? clauses[0] : { [key]: clauses };
    }
    if (key === 'not') {
      return { not: simplify(value) };
    }
    if (OPERATORS[key] && isObject(value)) {
      const operator = OPERATORS[key];
      return { [operator]: Object.entries(value).map(([field, expected]) => [field, listValue(operator, expected)]) };
    }
    return { unsupported: node };
  };

  const valueType = (value) => {
    if (value === null) {
      return 'null';
    }
    return typeof value === 'boolean' || typeof value === 'number' ? typeof value : 'string';
  };

  const nodeToRow = (node) => {
    if (!isObject(node)) {
      return null;
    }
    const [key] = Object.keys(node);
    if (key === 'all' || key === 'any') {
      const child = Array.isArray(node[key]) ? nodeToRow(node[key][0]) : null;
      return child && { ...child, conditionType: key };
    }
    if (key === 'not') {
      const child = nodeToRow(node.not);
      return child && { ...child, conditionType: 'not' };
    }
    if (!OPERATORS[key] || !isObject(node[key]) || Object.keys(node[key]).length < 1) {
      return null;
    }
    const operator = OPERATORS[key];
    const [fieldPath, saved] = Object.entries(node[key])[0];
    const value = listValue(operator, saved);
    return {
      conditionType: 'match',
      fieldPath,
      operator,
      valueType: valueType(value),
      value: value === null ? '' : String(value),
    };
  };

  const typedValue = (type, raw) => {
    if (type === 'null') {
      return null;
    }
    if (type === 'boolean') {
      return String(raw).trim().toLowerCase() === 'true';
    }
    if (type === 'number') {
      const parsed = Number(String(raw).trim());
      return Number.isFinite(parsed) ? parsed : 0;
    }
    return String(raw);
  };

  const rowToNode = (row) => {
    const fieldPath = String(row.fieldPath || '').trim();
    if (!fieldPath) {
      return null;
    }
    const key = row.operator && row.operator !== 'equals' ? row.operator : 'match';
    const node = { [key]: { [fieldPath]: typedValue(row.valueType, row.value) } };
    if (row.conditionType === 'all' || row.conditionType === 'any') {
      return { [row.conditionType]: [node] };
    }
    return row.conditionType === 'not' ? { not: node } : node;
  };

  const fromBuilder = (state) => {
    const nodes = state.rows.map(rowToNode).filter(Boolean);
    if (nodes.length < 2) {
      return nodes[0] || null;
    }
    return { [state.match === 'any' ? 'any' : 'all']: nodes };
  };

  const toBuilder = (filters) => {
    if (!isObject(filters)) {
      return null;
    }
    const match = Array.isArray(filters.any) ? 'any' : 'all';
    const nodes = Array.isArray(filters[match]) ? filters[match] : [filters];
    const rows = nodes.map(nodeToRow);
    if (!rows.length || rows.some((row) => !row)) {
      return null;
    }
    const state = { match: rows.length > 1 ? match : 'all', rows };
    const saved = fromBuilder(state);
    return JSON.stringify(simplify(saved)) === JSON.stringify(simplify(filters)) ? state : null;
  };

  window.MyPortalAutomationFilters = { toBuilder, fromBuilder };
})();
