'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { countSegments, splitNumbers } = require('../app/static/js/sms_message_utils.js');

test('countSegments handles empty text', () => {
  assert.deepEqual(countSegments(''), { encoding: 'GSM-7', units: 0, perSegment: 160, segments: 0 });
});

test('countSegments GSM-7 boundaries', () => {
  assert.equal(countSegments('a'.repeat(160)).segments, 1);
  const two = countSegments('a'.repeat(161));
  assert.equal(two.units, 161);
  assert.equal(two.perSegment, 153);
  assert.equal(two.segments, 2);
  assert.equal(two.encoding, 'GSM-7');
});

test('countSegments counts extension characters twice', () => {
  const euro = countSegments('€'.repeat(80));
  assert.equal(euro.units, 160);
  assert.equal(euro.segments, 1);
  const bracket = countSegments('['.repeat(81));
  assert.equal(bracket.units, 162);
  assert.equal(bracket.segments, 2);
});

test('countSegments switches to Unicode', () => {
  const one = countSegments('日'.repeat(70));
  assert.equal(one.encoding, 'Unicode');
  assert.equal(one.segments, 1);
  const two = countSegments('日'.repeat(71));
  assert.equal(two.perSegment, 67);
  assert.equal(two.segments, 2);
  const emoji = countSegments('😀');
  assert.equal(emoji.encoding, 'Unicode');
  assert.equal(emoji.units, 2);
});

test('splitNumbers separates valid and invalid and drops duplicates', () => {
  const result = splitNumbers('+61 400 111 222, 0400111222\n0400 111 222; 12 abc');
  assert.deepEqual(result.valid, ['+61 400 111 222', '0400111222']);
  assert.deepEqual(result.invalid, ['12', 'abc']);
});

test('splitNumbers rejects odd characters and short numbers', () => {
  const result = splitNumbers('(02) 9999-8888, 12345, 04x0011122, +1.555.123.4567');
  assert.deepEqual(result.valid, ['(02) 9999-8888', '+1.555.123.4567']);
  assert.deepEqual(result.invalid, ['12345', '04x0011122']);
  assert.deepEqual(splitNumbers(''), { valid: [], invalid: [] });
});

test('countSegments boundaries at 306 and 307 GSM units', () => {
  assert.equal(countSegments('a'.repeat(306)).segments, 2);
  assert.equal(countSegments('a'.repeat(307)).segments, 3);
});

test('countSegments treats one emoji in GSM text as Unicode', () => {
  const mixed = countSegments('hello 😀 world');
  assert.equal(mixed.encoding, 'Unicode');
  assert.equal(mixed.units, 14);
  assert.equal(countSegments('a'.repeat(69) + '😀').segments, 2);
});

test('countSegments counts CRLF and CR as one newline', () => {
  assert.equal(countSegments('a\r\nb').units, 3);
  assert.equal(countSegments('a\rb').units, 3);
  assert.equal(countSegments('a\nb').units, 3);
});

test('splitNumbers allows at most 15 digits', () => {
  const result = splitNumbers('0400 111 222 0400 333 444, +123456789012345, +1234567890123456');
  assert.deepEqual(result.valid, ['+123456789012345']);
  assert.deepEqual(result.invalid, ['0400 111 222 0400 333 444', '+1234567890123456']);
});
