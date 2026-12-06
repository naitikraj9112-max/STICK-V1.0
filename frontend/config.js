// Optional backend base URL when hosting frontend/ separately without reverse-proxy rewrites.
// Keep empty ("") for same-origin deployment or Vercel/Nginx proxy rewrites.
window.STICK_API_BASE = window.STICK_API_BASE || "";
(() => {
  const base = String(window.STICK_API_BASE || "").replace(/\/+$/, "");
  if (!base || typeof window.fetch !== "function") return;
  const nativeFetch = window.fetch.bind(window);
  window.fetch = (input, init = {}) => {
    if (typeof input === "string" && input.startsWith("/") && !input.startsWith("/static/")) {
      return nativeFetch(`${base}${input}`, { credentials: "include", ...init });
    }
    return nativeFetch(input, init);
  };
})();
