// The pages' background requests (polling, folder levels, dialogs) get 401 with an X-Login header
// once the login has ended (signed out elsewhere, new password, expired): open the sign-in page
// and come back to this page afterwards. Loaded in <head>, before every other script.
(function () {
  const fetch = window.fetch;
  let leaving = false;
  window.fetch = function () {
    return fetch.apply(this, arguments).then((r) => {
      const login = r.status === 401 && r.headers.get("X-Login");
      if (login && !leaving) {
        leaving = true;
        location.assign(login + "?next=" + encodeURIComponent(location.pathname + location.search));
      }
      return r;
    });
  };
  // For requests that repeat (live updates): cancelled when the page is left, before WebKit cancels
  // them itself and logs an error. The caller catches the AbortError like a lost connection.
  let polls = new AbortController();
  window.pollFetch = (url, options) => window.fetch(url, { ...options, signal: polls.signal });
  // The same for what a page asks by itself, without the user doing anything: such a request doesn't
  // extend the sign-in and never writes its cookie (webui.py should_set_cookie()).
  window.backgroundFetch = (url, options = {}) => window.pollFetch(url, { ...options, headers: { ...options.headers, "X-Background": "1" } });
  window.addEventListener("beforeunload", () => { polls.abort(); polls = new AbortController(); });   // (new: the user may stay)
})();
