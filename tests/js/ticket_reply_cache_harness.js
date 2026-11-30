// Browser harness for app/static/js/ticket_reply_cache.js.
// Prints a JSON result object; run by tests/test_ticket_reply_cache.py.
const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');

const SCRIPT = fs.readFileSync(
  path.join(__dirname, '..', '..', 'app', 'static', 'js', 'ticket_reply_cache.js'),
  'utf8',
);

const PAGE = `<!doctype html><html><body>
<button type="button" data-ticket-reply-cache-load data-ticket-reply-cache-target="ticket-reply-form" hidden>Load Previous Reply</button>
<form id="ticket-reply-form" action="/admin/tickets/7/replies" method="post" data-ticket-reply-cache data-ticket-reply-cache-ticket-id="7">
  <div data-rich-text-editor><div data-rich-text-content contenteditable="true"></div></div>
  <textarea name="body" data-rich-text-value></textarea>
  <input type="checkbox" name="emailRequester" value="true" checked data-ticket-reply-cache-field />
  <input type="checkbox" name="emailWatchers" value="true" checked data-ticket-reply-cache-field />
  <input type="checkbox" name="isInternal" value="true" data-ticket-reply-cache-field />
  <input type="checkbox" name="isResolutionStep" value="true" data-ticket-reply-cache-field />
  <input type="checkbox" name="isNotResolutionStep" value="true" data-ticket-reply-cache-field />
  <input type="number" name="minutesSpent" data-ticket-reply-cache-field />
  <select name="labourTypeId" data-ticket-reply-cache-field>
    <option value="1" selected>Support</option><option value="2">Project</option>
  </select>
  <input type="checkbox" name="isBillable" value="true" checked data-ticket-reply-cache-field />
</form>
<script>${SCRIPT}</script>
</body></html>`;

const FIELDS = `(() => {
  const form = document.getElementById('ticket-reply-form');
  const out = {};
  form.querySelectorAll('[data-ticket-reply-cache-field]').forEach((f) => {
    out[f.name] = f.type === 'checkbox' ? f.checked : f.value;
  });
  return out;
})()`;

(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext();
  await context.route('http://localhost/**', (route) =>
    route.fulfill({ status: 200, contentType: 'text/html', body: PAGE }),
  );
  const page = await context.newPage();
  const url = 'http://localhost/admin/tickets/7';
  await page.goto(url);

  // Draft a reply and change every option away from its default.
  await page.fill('[data-rich-text-content]', 'Draft reply text');
  await page.uncheck('[name="emailWatchers"]');
  await page.check('[name="isInternal"]');
  await page.check('[name="isNotResolutionStep"]');
  await page.fill('[name="minutesSpent"]', '25');
  await page.selectOption('[name="labourTypeId"]', '2');
  await page.uncheck('[name="isBillable"]');
  await page.waitForTimeout(900);

  // Reload: form starts with defaults; toggling an option while the reply is
  // empty must not discard the cached draft.
  await page.goto(url);
  await page.waitForTimeout(300);
  const buttonVisibleAfterReload = await page.isVisible('[data-ticket-reply-cache-load]');
  await page.check('[name="isResolutionStep"]');
  await page.waitForTimeout(900);
  const buttonVisibleAfterToggle = await page.isVisible('[data-ticket-reply-cache-load]');

  await page.click('[data-ticket-reply-cache-load]');
  await page.waitForTimeout(300);
  const restoredBody = await page.inputValue('[name="body"]');
  const restoredFields = await page.evaluate(FIELDS);

  await browser.close();

  process.stdout.write(
    JSON.stringify({ buttonVisibleAfterReload, buttonVisibleAfterToggle, restoredBody, restoredFields }),
  );
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
