(function installCsrfFetch() {
  const nativeFetch = window.fetch.bind(window);
  const unsafeMethods = new Set(["POST", "PUT", "PATCH", "DELETE"]);
  const token = () => window.__lectureMateCsrfToken || "";

  window.fetch = (input, options = {}) => {
    const request = input instanceof Request ? input : null;
    const method = String(options.method || request?.method || "GET").toUpperCase();
    const url = new URL(typeof input === "string" ? input : input.url, window.location.href);
    if (!unsafeMethods.has(method) || url.origin !== window.location.origin || !token()) {
      return nativeFetch(input, options);
    }
    const headers = new Headers(request?.headers || {});
    new Headers(options.headers || {}).forEach((value, key) => headers.set(key, value));
    headers.set("X-CSRF-Token", token());
    return nativeFetch(input, { ...options, headers });
  };
})();
