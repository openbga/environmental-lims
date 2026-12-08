// The login cookie rotates at sign-in. A separate, field-scoped cookie identifies
// the registration verified during that sign-in. Neither is used as a credential.
(function () {
  "use strict";

  function readCookie(name) {
    const prefix = name + "=";
    const values = document.cookie.split("; ").filter((part) => part.startsWith(prefix));
    return values.length === 1 ? values[0].slice(prefix.length) : "";
  }

  function current() {
    try {
      const [marker, scope, verifiedAt, until, extra] = readCookie("field_prepared_window").split(".");
      if (extra === undefined && /^[0-9a-f]{32}$/.test(marker) && marker === readCookie("field_login_window") &&
          /^[0-9a-f]{64}$/.test(scope) && /^[1-9]\d*$/.test(verifiedAt) &&
          Number.isSafeInteger(Number(until)) && Number(until) > Number(verifiedAt)) {
        return { scope, verifiedAt, loginMarker: marker, offlineUntil: Number(until) };
      }
    } catch {
      // Some browser privacy modes refuse cookie access.
    }
    return null;
  }

  function signIn() {
    try {
      return readCookie("field_login_window");
    } catch {
      return "";
    }
  }

  window.vrFieldIdentity = {
    current, signIn,
    sameSignIn(marker) {
      return Boolean(marker) && marker === signIn();
    },
    matches(scope, verifiedAt) {
      const binding = current();
      return binding !== null && binding.scope === scope && binding.verifiedAt === String(verifiedAt);
    },
  };

  let last = current();
  let lastSignIn = signIn();
  function check() {
    const next = current();
    const nextSignIn = signIn();
    if (next?.scope !== last?.scope || next?.verifiedAt !== last?.verifiedAt ||
        nextSignIn !== lastSignIn || next?.offlineUntil !== last?.offlineUntil) {
      last = next;
      lastSignIn = nextSignIn;
      document.dispatchEvent(new Event("vr:field-identity-changed"));
    }
  }
  window.addEventListener("pageshow", check);
  window.addEventListener("focus", check);
  document.addEventListener("visibilitychange", check);
  if (window.cookieStore) {
    window.cookieStore.addEventListener("change", check);
  } else {
    // Older browsers have no cookie-change event when another tab signs out.
    window.setInterval(() => { if (!document.hidden) check(); }, 1000);
  }
})();
