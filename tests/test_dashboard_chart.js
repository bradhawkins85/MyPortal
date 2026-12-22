'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { draw, legendItems, ticks } = require('../app/static/js/dashboard_chart.js');

const panel = (chart, labels, ...values) => ({
  title: 'Example',
  chart,
  chart_data: { labels, series: values.map((items, index) => ({ name: `Y${index || ''}`, values: items })) },
});
const count = (markup, pattern) => (markup.match(pattern) || []).length;

test('a doughnut draws one coloured slice per label', () => {
  const doughnut = panel('doughnut', ['open', 'closed', 'pending'], [4, 3, 1]);
  const markup = draw(doughnut, 300, 200);
  const colours = [...markup.matchAll(/class="dashboard-chart__doughnut"[^>]*stroke="([^"]+)"/g)].map(match => match[1]);
  assert.equal(colours.length, 3);
  assert.equal(new Set(colours).size, 3);
  assert.deepEqual(legendItems(doughnut).map(item => item.name), ['open (4)', 'closed (3)', 'pending (1)']);
});

test('a doughnut folds a long tail into Other instead of repeating colours', () => {
  const doughnut = panel('doughnut', [...'abcdefghijk'], Array(11).fill(1));
  const items = legendItems(doughnut);
  assert.equal(items.length, 8);
  assert.equal(items.at(-1).name, 'Other (4)');
  assert.equal(new Set(items.map(item => item.colour)).size, 8);
});

test('labels on a date axis never overlap', () => {
  const dates = Array.from({ length: 30 }, (_, index) => `2026-12-${String(index + 1).padStart(2, '0')}`);
  for (const chart of ['line', 'area', 'bar']) {
    const markup = draw(panel(chart, dates, dates.map((_, index) => index)), 320, 200);
    const xs = [...markup.matchAll(/class="dashboard-chart__x" x="([\d.]+)"/g)].map(match => Number(match[1]));
    assert.ok(xs.length >= 2 && xs.length < 30, chart);
    xs.slice(1).forEach((x, index) => assert.ok(x - xs[index] >= 60, `${chart} ${xs}`));
    assert.ok(xs[0] >= 30 && xs.at(-1) <= 290, `${chart} labels stay inside the tile`);
  }
});

test('bars turn sideways when their names do not fit underneath', () => {
  const bars = panel('bar', ['waiting_on_client', 'in_progress', 'scheduled_onsite', 'closed'], [5, 3, 2, 1]);
  assert.match(draw(bars, 300, 200), />waiting_on_client</);
  assert.match(draw(bars, 300, 200), /class="dashboard-chart__y"/);
  assert.equal(count(draw(bars, 300, 200), /<rect /g), 4);
  assert.doesNotMatch(draw(bars, 900, 200), /class="dashboard-chart__y"/);
});

test('counts use whole-number gridlines', () => {
  assert.deepEqual(ticks(5), [0, 1, 2, 3, 4, 5]);
  assert.deepEqual(ticks(1), [0, 1]);
  assert.deepEqual(ticks(43), [0, 10, 20, 30, 40, 50]);
});

test('only charts with several series or slices get a legend', () => {
  assert.deepEqual(legendItems(panel('bar', ['a', 'b'], [1, 2])), []);
  assert.deepEqual(legendItems(panel('line', ['a', 'b'], [1, 2], [3, 4])).map(item => item.name), ['Y', 'Y1']);
});

test('labels are escaped and empty data draws nothing', () => {
  for (const chart of ['bar', 'line', 'area', 'doughnut']) {
    assert.doesNotMatch(draw(panel(chart, ['<img src=x>'], [1]), 300, 200), /<img/);
    assert.equal(draw(panel(chart, []), 300, 200), '');
  }
  assert.equal(draw(panel('doughnut', ['a'], [0]), 300, 200), '');
});
