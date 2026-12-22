// The login cookie rotates at sign-in. A separate, field-scoped cookie identifies
// the registration verified during that sign-in. Neither is used as a credential.
(function () {
  "use strict";

  function readCookie(name) {
    const prefix = name + "=";
    const values = document.cookie.split("; ").filter((part) => part.startsWith(prefix));
    return values.length === 1 ? values[0].slice(prefix.length) : "";
  }

  // A lab switch replaces the login cookie. A grant arriving late for
  // another lab cannot select a window, even if it outlives the switch.
  function loginSuffix() {
    const names = document.cookie.split("; ").map((part) => part.split("=")[0])
      .filter((name) => /^field_login_window(?:_[0-9]+)?$/.test(name));
    return names.length === 1 ? names[0].slice("field_login_window".length) : null;
  }

  function current() {
    try {
      const suffix = loginSuffix();
      if (suffix === null) return null;
      const [marker, scope, verifiedAt, until, extra] = readCookie("field_prepared_window" + suffix).split(".");
      if (extra === undefined && /^[0-9a-f]{32}$/.test(marker) && marker === readCookie("field_login_window" + suffix) &&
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
      const suffix = loginSuffix();
      return suffix === null ? "" : readCookie("field_login_window" + suffix);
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
