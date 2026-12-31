/*
 * MyPortal Outlook signature add-in event handlers.
 *
 * Served inside /outlook-addin/{id}/launch.js after MSAL.js and a
 * MYPORTAL_OUTLOOK_ADDIN config object. Runs in Outlook's event-based
 * runtime: it never shows UI, and every path ends with event.completed() so
 * composing is never blocked when MyPortal or Microsoft sign-in is unavailable.
 *
 * MSAL must not be created until Office is ready.  New and classic Outlook on
 * Windows can fire the launch event before Office has set up its nested app
 * authentication bridge; MSAL then silently returns a standard client whose
 * silent sign-in fails without any network request.
 *
 * Every wait has a time limit.  Office.onReady and MSAL's requests to
 * Outlook's sign-in bridge have none of their own, and classic Outlook leaves
 * a handler that never finishes running without any error.  Each stage is
 * logged with console.log, which classic Outlook writes to its add-in runtime
 * log, so a failure names the stage it stopped at.
 */
(function () {
  "use strict";

  var OFFICE_READY_WAIT_MS = 3000;
  var STEP_TIMEOUT_MS = 10000;

  var config = typeof MYPORTAL_OUTLOOK_ADDIN === "object" ? MYPORTAL_OUTLOOK_ADDIN : {};
  var clientPromise = null;
  var officeReady = waitForOffice();

  function log(message) {
    console.log("MyPortal signature: " + message);
  }

  function stageError(stage, error) {
    if (error && error.stage) {
      return error;
    }
    return { stage: stage, cause: error };
  }

  function withTimeout(promise, stage) {
    return new Promise(function (resolve, reject) {
      var timer = setTimeout(function () {
        reject(stageError(stage, {
          code: "timeout",
          message: "no answer after " + STEP_TIMEOUT_MS + " ms",
        }));
      }, STEP_TIMEOUT_MS);
      promise.then(function (value) {
        clearTimeout(timer);
        resolve(value);
      }, function (error) {
        clearTimeout(timer);
        reject(stageError(stage, error));
      });
    });
  }

  function waitForOffice() {
    return new Promise(function (resolve) {
      var settled = false;
      function settle(state) {
        if (!settled) {
          settled = true;
          log("Office " + state);
          resolve();
        }
      }
      setTimeout(function () {
        settle("not ready after " + OFFICE_READY_WAIT_MS + " ms; continuing");
      }, OFFICE_READY_WAIT_MS);
      try {
        Promise.resolve(Office.onReady()).then(function () {
          settle("ready");
        }, function (error) {
          settle("onReady failed (" + error + "); continuing");
        });
      } catch (error) {
        settle("onReady unavailable (" + error + "); continuing");
      }
    });
  }

  function bridgeState() {
    var scope = typeof window === "object" ? window : {};
    return "bridge=" + (scope.nestedAppAuthBridge ? "present" : "absent")
      + " initializer=" + (typeof scope.__initializeNestedAppAuth === "function" ? "present" : "absent");
  }

  function getClient() {
    if (!clientPromise) {
      clientPromise = officeReady.then(function () {
        log("creating sign-in client; " + bridgeState());
        return withTimeout(msal.createNestablePublicClientApplication({
          auth: {
            clientId: config.clientId,
            authority: "https://login.microsoftonline.com/common",
          },
        }), "sign-in-setup");
      });
    }
    return clientPromise;
  }

  function requestToken(client, scopes) {
    var scope = scopes[0];
    log("requesting token for " + scope);
    return withTimeout(client.acquireTokenSilent({ scopes: [scope] }), "sign-in")
      .catch(function (error) {
        if (scopes.length < 2) {
          throw error;
        }
        log("token for " + scope + " was refused (" + describe(error) + "); trying the next scope");
        return requestToken(client, scopes.slice(1));
      });
  }

  function getToken() {
    return getClient().then(function (client) {
      return requestToken(client, config.scopes || []);
    }).then(function (result) {
      log("token received");
      return result.accessToken;
    }, function (error) {
      clientPromise = null;
      throw stageError("sign-in", error);
    });
  }

  function describe(failure) {
    var cause = (failure && failure.cause) || failure || {};
    return [
      "stage=" + ((failure && failure.stage) || "unknown"),
      "code=" + (cause.errorCode || cause.code || cause.name || ""),
      "message=" + (cause.errorMessage || cause.message || String(cause)),
    ].join(" ");
  }

  function fetchSignature(token) {
    return withTimeout(fetch(config.signatureUrl, {
      method: "GET",
      headers: { Authorization: "Bearer " + token, Accept: "application/json" },
      credentials: "omit",
      cache: "no-store",
    }), "signature-api").then(function (response) {
      log("signature API returned " + response.status);
      if (response.status !== 200) {
        console.error("MyPortal signature API returned " + response.status);
        return null;
      }
      return response.json();
    });
  }

  function officeCall(method, args) {
    return new Promise(function (resolve, reject) {
      method.apply(null, args.concat(function (result) {
        if (result.status === Office.AsyncResultStatus.Succeeded) {
          resolve(result.value);
        } else {
          reject(result.error);
        }
      }));
    });
  }

  function insertSignature(event) {
    var item = Office.context.mailbox.item;
    log("compose event received");
    getToken()
      .then(fetchSignature)
      .then(function (data) {
        if (!data || !data.html) {
          log("no signature to insert");
          return null;
        }
        var disable = item.disableClientSignatureAsync
          ? officeCall(item.disableClientSignatureAsync.bind(item), [])
          : Promise.resolve();
        return withTimeout(disable.then(function () {
          return officeCall(item.body.setSignatureAsync.bind(item.body), [
            data.html,
            { coercionType: Office.CoercionType.Html },
          ]);
        }), "insert").then(function () {
          log("signature inserted");
        });
      })
      .catch(function (error) {
        console.error("MyPortal signature was not added: " + describe(error));
      })
      .then(function () {
        event.completed();
      });
  }

  Office.actions.associate("onNewMessageComposeHandler", insertSignature);
  Office.actions.associate("onNewAppointmentOrganizerHandler", insertSignature);
})();
