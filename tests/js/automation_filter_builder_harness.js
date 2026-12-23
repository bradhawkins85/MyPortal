// Browser harness for the filter builder in app/static/js/automation.js.
// Reads {html, screenshot} from stdin and prints JSON; run by tests/test_automation_filter_builder.py.
const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');

const js = (name) => fs.readFileSync(path.join(__dirname, '..', '..', 'app', 'static', 'js', name), 'utf8');
const css = (name) => fs.readFileSync(path.join(__dirname, '..', '..', 'app', 'static', 'css', name), 'utf8');
const { pages, screenshots } = JSON.parse(fs.readFileSync(0, 'utf8'));

const STATE = () => {
  const shown = (selector) => {
    const element = document.querySelector(selector);
    return Boolean(element) && element.getClientRects().length > 0;
  };
  return {
    saved: document.getElementById('automation-filters-data').value,
    rows: document.querySelectorAll('.automation-filters__row').length,
    match: shown('[data-filter-match]') ? document.querySelector('[data-filter-match]').value : null,
    list: shown('[data-filter-builder-list]'),
    add: shown('[data-filter-add-condition]'),
    json: shown('#automation-filters-advanced'),
    note: shown('[data-filter-builder-note]'),
    error: shown('[data-filter-builder-error]'),
  };
};

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage();
  const open = async (name) => {
    await page.setContent(`<style>${css('app.css')}</style><style>${css('automation_flow.css')}</style>
      <form onsubmit="return false">${pages[name]}<button id="save">Save</button></form>`);
    await page.addScriptTag({ content: js('automation_filters.js') });
    await page.addScriptTag({ content: js('automation.js') });
    await page.evaluate(() => document.readyState !== 'loading' && document.dispatchEvent(new Event('DOMContentLoaded')));
    if (screenshots) {
      await page.screenshot({ path: `${screenshots}/filters-${name}.png` });
    }
  };
  const result = {};

  await open('any');
  result.any = await page.evaluate(STATE);
  await page.selectOption('[data-filter-match]', 'all');
  result.switched = await page.evaluate(STATE);
  await page.click('[data-filter-advanced-toggle]');
  result.asJson = await page.evaluate(STATE);
  await page.fill('#automation-filters-advanced', '{"any": [{"match": {"a": "1"}}, {"match": {"b": "2"}}, {"match": {"c": "3"}}]}');
  await page.click('[data-filter-advanced-toggle]');
  result.fromJson = await page.evaluate(STATE);

  await open('nested');
  result.nested = await page.evaluate(STATE);
  await page.click('[data-filter-advanced-toggle]');
  result.refused = await page.evaluate(STATE);
  await page.click('#save');
  result.nestedSaved = await page.evaluate(STATE);

  await open('empty');
  result.empty = await page.evaluate(STATE);
  await page.click('[data-filter-add-condition]');
  result.added = await page.evaluate(STATE);

  await browser.close();
  console.log(JSON.stringify(result));
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
