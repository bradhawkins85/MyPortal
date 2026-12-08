(function (root) {
  'use strict';

  var GSM_BASIC =
    '@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !"#¤%&\'()*+,-./0123456789:;<=>?¡' +
    'ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà';
  var GSM_EXTENDED = '^{}\\[~]|€\f';
  var MIN_DIGITS = 6;
  var MAX_DIGITS = 15;
  var NUMBER_CHARS = /^[+0-9 ().-]+$/;

  function normaliseNewlines(text) {
    return String(text || '').replace(/\r\n?/g, '\n');
  }

  function countSegments(text) {
    var value = normaliseNewlines(text);
    var units = 0;
    var gsm = true;
    var index;
    for (index = 0; index < value.length; index += 1) {
      var character = value.charAt(index);
      if (GSM_BASIC.indexOf(character) !== -1) {
        units += 1;
      } else if (GSM_EXTENDED.indexOf(character) !== -1) {
        units += 2;
      } else {
        gsm = false;
        break;
      }
    }
    var single = gsm ? 160 : 70;
    var multi = gsm ? 153 : 67;
    if (!gsm) {
      units = value.length;
    }
    if (units === 0) {
      return { encoding: 'GSM-7', units: 0, perSegment: 160, segments: 0 };
    }
    var multipart = units > single;
    var perSegment = multipart ? multi : single;
    return {
      encoding: gsm ? 'GSM-7' : 'Unicode',
      units: units,
      perSegment: perSegment,
      segments: Math.ceil(units / perSegment),
    };
  }

  function digitsOf(value) {
    return value.replace(/\D/g, '');
  }

  function isValidNumber(value) {
    var digits = digitsOf(value).length;
    return NUMBER_CHARS.test(value) && digits >= MIN_DIGITS && digits <= MAX_DIGITS;
  }

  function splitNumbers(text) {
    var result = { valid: [], invalid: [] };
    var seen = {};
    String(text || '')
      .split(/[,;\r\n]+/)
      .forEach(function (part) {
        var item = part.trim();
        if (!item) {
          return;
        }
        var candidates = isValidNumber(item) || NUMBER_CHARS.test(item) ? [item] : item.split(/\s+/);
        candidates.forEach(function (candidate) {
          if (isValidNumber(candidate)) {
            var key = digitsOf(candidate);
            if (!seen[key]) {
              seen[key] = true;
              result.valid.push(candidate);
            }
          } else if (result.invalid.indexOf(candidate) === -1) {
            result.invalid.push(candidate);
          }
        });
      });
    return result;
  }

  var api = {
    countSegments: countSegments,
    splitNumbers: splitNumbers,
    digitsOf: digitsOf,
    normaliseNewlines: normaliseNewlines,
  };
  root.MyPortalSms = api;
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
})(typeof window !== 'undefined' ? window : globalThis);
