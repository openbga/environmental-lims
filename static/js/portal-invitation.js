// Exchange the email fragment in a CSRF-protected POST. The response never echoes it.
(() => {
  const prefix = "#invite=";
  const status = document.getElementById("portal-invitation-status");
  const refusal = status.textContent;
  const csrf = document.getElementById("portal-invitation-proof").content.querySelector("input");
  let exchange = null;

  async function openInvitation() {
    if (!location.hash.startsWith(prefix)) return;
    const token = location.hash.slice(prefix.length);
    history.replaceState(null, "", location.pathname);
    document.getElementById("portal-invitation-password")?.remove();
    status.hidden = false;
    status.textContent = "Checking the invitation…";

    exchange?.abort();
    const controller = new AbortController();
    exchange = controller;
    try {
      const response = await fetch(location.pathname, {
        method: "POST",
        redirect: "error",
        signal: controller.signal,
        body: new URLSearchParams({invitation_token: token, csrfmiddlewaretoken: csrf.value}),
      });
      if (exchange !== controller) return;
      if (response.status === 204) {
        location.replace(location.pathname);
        return;
      }
    } catch {
      if (exchange !== controller) return;
    }
    status.textContent = refusal;
  }

  window.addEventListener("hashchange", openInvitation);
  openInvitation();
})();
