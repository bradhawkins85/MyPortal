const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '..', 'app/static/js/message_templates.js'), 'utf8');

function loadStrip() {
  const pattern = source.match(/const EDITOR_URL_PREFIX = .*;\n/);
  const fn = source.match(/function stripEditorUrlPrefix\(html\) \{[\s\S]*?\n {2}\}\n/);
  assert.ok(pattern && fn, 'stripEditorUrlPrefix helper missing');
  return new Function(`${pattern[0]}${fn[0]}; return stripEditorUrlPrefix;`)();
}

test('rich editor keeps link values as typed', () => {
  assert.match(source, /linkNoPrefix: true/);
  assert.match(source, /stripEditorUrlPrefix\(sunEditor\.getContents\(true\)\)/);
  assert.match(source, /sunEditor\.setContents\(stripEditorUrlPrefix\(html\)\)/);
});

test('drops the editor page prefix in front of a token', () => {
  const strip = loadStrip();
  assert.equal(
    strip('<a href="https://portal.example.com/admin/message-templates/12/edit/{{ticket.booking_url}}">Book</a>'),
    '<a href="{{ticket.booking_url}}">Book</a>',
  );
  assert.equal(
    strip('<a href="https://portal.example.com/admin/message-templates/new/{{ ticket.booking_url }}">x</a>'),
    '<a href="{{ ticket.booking_url }}">x</a>',
  );
  assert.equal(
    strip("<img src='https://p.example.com/admin/message-templates/3/edit/{{company.logo}}'>"),
    "<img src='{{company.logo}}'>",
  );
});

test('leaves other links alone', () => {
  const strip = loadStrip();
  const html = '<a href="https://example.com/admin/message-templates/3/edit">t</a>'
    + '<a href="https://example.com/x/{{ticket.id}}">t</a><a href="{{ticket.booking_url}}">b</a>'
    + '<p>/admin/message-templates/1/edit/{{ticket.id}}</p>';
  assert.equal(strip(html), html);
  assert.equal(strip(null), '');
});
