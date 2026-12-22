/* Draws dashboard graph tiles as SVG, sized in real pixels so the text stays readable. */
(function (root) {
  'use strict';

  // Fixed order: neighbouring colours stay distinguishable with colour blindness.
  const COLOURS = Array.from({length: 8}, (_, index) => `var(--dash-series-${index + 1})`);
  const CHARACTER = 6.2;
  const LINE = 16;

  const esc = value => String(value ?? '').replace(/[&<>"']/g, character => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[character]);
  const number = value => Number(value) || 0;
  const round = value => Math.round(value * 10) / 10;
  const display = value => number(value).toLocaleString(undefined, {maximumFractionDigits: 2});
  const textWidth = value => String(value ?? '').length * CHARACTER;
  const colour = index => COLOURS[index % COLOURS.length];
  const isDate = value => /^\d{4}-\d{2}(-\d{2})?/.test(String(value));

  function shorten(value, width) {
    const text = String(value ?? '');
    if (textWidth(text) <= width) return text;
    return `${text.slice(0, Math.max(1, Math.floor(width / CHARACTER) - 1))}…`;
  }

  function read(panel) {
    const data = panel.chart_data || {};
    const labels = data.labels || [];
    const series = data.series || [];
    return labels.length && series.length ? {labels, series} : null;
  }

  // One slice per label, or per series when the report has several.
  function slices(data) {
    const all = (data.series.length === 1
      ? data.labels.map((name, index) => ({name, value: number(data.series[0].values[index])}))
      : data.series.map(item => ({name: item.name, value: item.values.reduce((sum, value) => sum + number(value), 0)}))
    ).filter(slice => slice.value > 0);
    if (all.length <= COLOURS.length) return all;
    all.sort((a, b) => b.value - a.value);
    const rest = all.splice(COLOURS.length - 1);
    return [...all, {name: 'Other', value: rest.reduce((sum, slice) => sum + slice.value, 0)}];
  }

  function legendItems(panel) {
    const data = read(panel);
    if (!data) return [];
    if (panel.chart === 'doughnut') {
      return slices(data).map((slice, index) => ({name: `${slice.name} (${display(slice.value)})`, colour: colour(index)}));
    }
    if (data.series.length < 2) return [];
    return data.series.map((item, index) => ({name: item.name, colour: colour(index)}));
  }

  function ticks(max) {
    const rough = Math.max(max, 0) / 5 || 1;
    const power = 10 ** Math.floor(Math.log10(rough));
    let step = [1, 2, 5, 10].map(size => size * power).find(size => size >= rough);
    if (Number.isInteger(max)) step = Math.max(1, step);
    const count = Math.max(1, Math.ceil(max / step - 1e-9));
    return Array.from({length: count + 1}, (_, index) => Number((index * step).toPrecision(12)));
  }

  function doughnut(data, width, height) {
    const parts = slices(data);
    const total = parts.reduce((sum, slice) => sum + slice.value, 0);
    if (!total) return '';
    const size = Math.min(width, height);
    const stroke = size * .17;
    const radius = round((size - stroke) / 2 - 1);
    if (radius <= 1) return '';
    const middle = {x: width / 2, y: height / 2};
    const at = share => {
      const angle = share * 2 * Math.PI - Math.PI / 2;
      return `${(middle.x + radius * Math.cos(angle)).toFixed(2)} ${(middle.y + radius * Math.sin(angle)).toFixed(2)}`;
    };
    const gap = 2 / (2 * Math.PI * radius);
    let start = 0;
    const marks = parts.map((slice, index) => {
      const share = slice.value / total;
      const end = start + Math.max(share - gap, share / 2);
      const arc = parts.length === 1
        ? `M${at(0)}A${radius} ${radius} 0 1 1 ${at(.5)}A${radius} ${radius} 0 1 1 ${at(0)}`
        : `M${at(start)}A${radius} ${radius} 0 ${end - start > .5 ? 1 : 0} 1 ${at(end)}`;
      start += share;
      return `<path class="dashboard-chart__doughnut" d="${arc}" stroke="${colour(index)}" stroke-width="${round(stroke)}"><title>${esc(slice.name)}: ${display(slice.value)}</title></path>`;
    }).join('');
    return `${marks}<text class="dashboard-chart__total" x="${middle.x}" y="${middle.y}" text-anchor="middle" dominant-baseline="central">${display(total)}</text>`;
  }

  function sidewaysBars(data, width, height, max) {
    const names = Math.min(width * .45, Math.max(...data.labels.map(textWidth)) + 4);
    const left = names + 8;
    const right = width - textWidth(display(max)) - 8;
    const band = height / data.labels.length;
    const thickness = Math.min(22, Math.max(2, (band - 4) / data.series.length));
    return data.labels.map((label, index) => {
      const middle = band * (index + .5);
      const bars = data.series.map((item, seriesIndex) => {
        const value = Math.max(0, number(item.values[index]));
        const length = value / max * (right - left);
        const y = middle + (seriesIndex - data.series.length / 2) * thickness;
        const amount = data.series.length === 1
          ? `<text x="${round(left + length + 5)}" y="${round(middle)}" dominant-baseline="central">${display(item.values[index])}</text>` : '';
        return `<rect x="${round(left)}" y="${round(y + 1)}" width="${round(length)}" height="${round(Math.max(1, thickness - 2))}" rx="2" fill="${colour(seriesIndex)}"><title>${esc(label)} · ${esc(item.name)}: ${display(item.values[index])}</title></rect>${amount}`;
      }).join('');
      return `<text class="dashboard-chart__y" x="${round(names)}" y="${round(middle)}" text-anchor="end" dominant-baseline="central">${esc(shorten(label, names))}<title>${esc(label)}</title></text>${bars}`;
    }).join('');
  }

  function draw(panel, width, height) {
    const data = read(panel);
    if (!data || width <= 0 || height <= 0) return '';
    if (panel.chart === 'doughnut') return doughnut(data, width, height);

    const {labels, series} = data;
    const highest = Math.max(0, ...series.flatMap(item => item.values.map(number)));
    const scale = ticks(highest);
    const top = scale.at(-1);
    const plot = {left: Math.max(...scale.map(tick => textWidth(display(tick)))) + 8, right: width - 6, top: 16, bottom: height - 20};
    const isBar = panel.chart === 'bar';
    const slot = (plot.right - plot.left) / labels.length;
    const widest = Math.max(...labels.map(textWidth));
    if (isBar && widest + 6 > slot && !labels.every(isDate) && height / labels.length >= LINE) {
      return sidewaysBars(data, width, height, Math.max(highest, 1));
    }

    const xAt = index => isBar || labels.length === 1
      ? plot.left + slot * (index + .5)
      : plot.left + index * (plot.right - plot.left) / (labels.length - 1);
    const yAt = value => plot.bottom - Math.max(0, number(value)) / top * (plot.bottom - plot.top);
    // Skip gridlines and labels that would touch their neighbour.
    const every = Math.max(1, Math.ceil(LINE * (scale.length - 1) / Math.max(1, plot.bottom - plot.top)));
    let marks = scale.filter((_, index) => index % every === 0).map(tick => {
      const y = round(yAt(tick));
      return `<line class="dashboard-chart__grid" x1="${plot.left}" x2="${plot.right}" y1="${y}" y2="${y}"/><text x="${plot.left - 6}" y="${y}" text-anchor="end" dominant-baseline="central">${display(tick)}</text>`;
    }).join('');

    const labelWidth = Math.min(widest, 110);
    let edge = -Infinity;
    labels.forEach((label, index) => {
      const text = shorten(label, labelWidth);
      const half = textWidth(text) / 2;
      const x = Math.min(width - half, Math.max(half, xAt(index)));
      if (x - half < edge + 8) return;
      edge = x + half;
      marks += `<text class="dashboard-chart__x" x="${round(x)}" y="${height - 5}" text-anchor="middle">${esc(text)}<title>${esc(label)}</title></text>`;
    });

    if (isBar) {
      const bar = Math.min(48, slot * .8 / series.length);
      labels.forEach((label, index) => series.forEach((item, seriesIndex) => {
        const x = xAt(index) + (seriesIndex - series.length / 2) * bar;
        const y = yAt(item.values[index]);
        marks += `<rect x="${round(x + .5)}" y="${round(y)}" width="${round(Math.max(1, bar - 1))}" height="${round(plot.bottom - y)}" rx="2" fill="${colour(seriesIndex)}"><title>${esc(label)} · ${esc(item.name)}: ${display(item.values[index])}</title></rect>`;
        if (series.length === 1 && textWidth(display(item.values[index])) + 2 <= slot) {
          marks += `<text x="${round(xAt(index))}" y="${round(y - 4)}" text-anchor="middle">${display(item.values[index])}</text>`;
        }
      }));
      return marks;
    }

    series.forEach((item, seriesIndex) => {
      const points = labels.map((_, index) => `${round(xAt(index))},${round(yAt(item.values[index]))}`).join(' ');
      if (panel.chart === 'area') marks += `<polygon points="${round(xAt(0))},${plot.bottom} ${points} ${round(xAt(labels.length - 1))},${plot.bottom}" fill="${colour(seriesIndex)}" opacity=".22"/>`;
      marks += `<polyline points="${points}" fill="none" stroke="${colour(seriesIndex)}" stroke-width="2" stroke-linejoin="round"/>`;
      labels.forEach((label, index) => {
        marks += `<circle class="dashboard-chart__point" cx="${round(xAt(index))}" cy="${round(yAt(item.values[index]))}" r="${labels.length > 40 ? 2 : 3.5}" fill="${colour(seriesIndex)}"><title>${esc(label)} · ${esc(item.name)}: ${display(item.values[index])}</title></circle>`;
      });
    });
    return marks;
  }

  const api = {draw, legendItems, ticks};
  root.MyPortalDashboardChart = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
