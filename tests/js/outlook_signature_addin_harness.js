// Runs app/static/js/outlook_signature_addin.js against stubbed Office and
// MSAL globals and prints a JSON trace of what happened.
// Usage: node outlook_signature_addin_harness.js <handler.js> <scenario>
"use strict";
const fs = require("fs");
const vm = require("vm");

const [handlerPath, scenario] = process.argv.slice(2);
const trace = [];
let resolveReady;
let bridgeReady = false;
let pcaCreations = 0;
let officeNeverReady = false;
let bridgeHangs = false;
let tokenHangs = false;
let defaultScopeRefused = false;
const never = () => new Promise(() => {});

const sandbox = {
  console: {
    warn: (...a) => trace.push(["warn", String(a[0])]),
    error: (...a) => trace.push(["error", String(a[0])]),
    info() {},
    log: (...a) => trace.push(["log", String(a[0])]),
  },
  Promise,
  // Time limits run 100x faster so hang scenarios finish quickly.
  setTimeout: (fn, ms) => setTimeout(fn, ms / 100),
  clearTimeout,
  MYPORTAL_OUTLOOK_ADDIN: { clientId: "c", scopes: ["c/.default", "c/access_as_user"], signatureUrl: "https://x/api/outlook-addin/signature" },
  fetch: async () => ({ status: 200, json: async () => ({ html: "<p>sig</p>" }) }),
  msal: {
    createNestablePublicClientApplication: async () => {
      pcaCreations += 1;
      if (bridgeHangs) return never();
      const nested = bridgeReady;
      return {
        acquireTokenSilent: async (request) => {
          trace.push(["scope", request.scopes.join(" ")]);
          if (tokenHangs) return never();
          if (defaultScopeRefused && request.scopes[0].endsWith("/.default")) {
            const e = new Error("consent_required"); e.errorCode = "consent_required"; throw e;
          }
          if (!nested) { const e = new Error("no_account_error"); e.errorCode = "no_account_error"; throw e; }
          return { accessToken: "token" };
        },
      };
    },
  },
};
const handlers = {};
let body = null;
sandbox.Office = {
  AsyncResultStatus: { Succeeded: "succeeded" },
  CoercionType: { Html: "html" },
  onReady: (cb) => {
    if (officeNeverReady) return never();
    const p = new Promise((r) => { resolveReady = r; }).then(() => { if (cb) cb(); });
    return p;
  },
  actions: { associate: (name, fn) => { handlers[name] = fn; } },
  context: {
    mailbox: {
      item: {
        disableClientSignatureAsync: (cb) => cb({ status: "succeeded" }),
        body: { setSignatureAsync: (html, opts, cb) => { body = html; cb({ status: "succeeded" }); } },
      },
    },
  },
};

vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(handlerPath, "utf8"), sandbox);

function fire() {
  return new Promise((resolve) => handlers.onNewMessageComposeHandler({ completed: () => resolve() }));
}

(async () => {
  if (scenario === "event-before-ready") {
    // Outlook fires the compose event before Office (and its NAA bridge) is ready.
    const done = fire();
    await new Promise((r) => setTimeout(r, 10));
    bridgeReady = true;
    resolveReady();
    await done;
  } else if (scenario === "retry-after-failure") {
    // The first event gets no bridge; a later one must not reuse that client.
    resolveReady();
    await fire();
    bridgeReady = true;
    await fire();
  } else if (scenario === "office-never-ready") {
    // Classic Outlook's event runtime may never settle Office.onReady.
    officeNeverReady = true;
    bridgeReady = true;
    await fire();
  } else if (scenario === "bridge-never-answers") {
    // Outlook's sign-in bridge never answers MSAL's GetInitContext request.
    bridgeHangs = true;
    resolveReady();
    await fire();
  } else if (scenario === "default-scope-refused") {
    // Outlook on the web might refuse the .default token; access_as_user works there.
    defaultScopeRefused = true;
    bridgeReady = true;
    resolveReady();
    await fire();
  } else if (scenario === "token-never-answers") {
    // The bridge is set up but never answers the silent token request.
    tokenHangs = true;
    bridgeReady = true;
    resolveReady();
    await fire();
  }
  process.stdout.write(JSON.stringify({ body, pcaCreations, trace }));
})();
