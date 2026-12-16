/**
 * Nail Atelier — Mini App API client, auth headers, and confirmation helper
 */

function resolveMiniAppPrefix(pathname) {
  const path = String(pathname || "");
  const miniAppIndex = path.lastIndexOf("/miniapp/");
  return miniAppIndex >= 0 ? path.slice(0, miniAppIndex) : "";
}

async function requestMiniAppApi(prefix, path, options = {}, authContext = {}) {
  const headers = {
    "Content-Type": "application/json",
    ...(options.headers || {}),
  };

  if (authContext.tg?.initData) {
    headers["X-Telegram-Init-Data"] = authContext.tg.initData;
  } else if (authContext.isDev) {
    headers["X-Dev-User-Id"] = authContext.devUserId;
  }

  const response = await fetch(`${prefix}${path}`, { ...options, headers });
  if (!response.ok) {
    let detail = "Ошибка сервера";
    try {
      const errJson = await response.json();
      detail = errJson.detail || detail;
      if (Array.isArray(detail)) {
        detail = detail.map((e) => e.msg || JSON.stringify(e)).join(", ");
      }
    } catch (_) {}
    const err = new Error(detail);
    err.status = response.status;
    err.detail = detail;
    throw err;
  }
  return response.json();
}

function confirmMiniAppAction(message, onConfirm) {
  const webApp = window.Telegram?.WebApp;
  const canShowNative =
    typeof webApp?.showConfirm === "function" &&
    (typeof webApp.isVersionAtLeast !== "function" || webApp.isVersionAtLeast("6.2"));
  if (canShowNative) {
    try {
      webApp.showConfirm(message, (ok) => {
        if (ok) onConfirm();
      });
      return;
    } catch (_) {
      // Fallback to browser confirm when native WebApp dialog is unsupported
    }
  }
  if (typeof confirm === "function" && confirm(message)) {
    onConfirm();
  }
}
