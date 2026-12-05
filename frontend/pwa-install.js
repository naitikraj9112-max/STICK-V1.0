(function () {
  "use strict";

  const DISMISS_KEY = "stick-pwa-banner-dismissed-at";
  const DISMISS_TTL_MS = 7 * 24 * 60 * 60 * 1000;

  let deferredPrompt = null;
  let bannerEl = null;
  let modalEl = null;
  let copyBtnEl = null;

  function syncThemeColor(theme) {
    const clean = theme === "light" ? "light" : "dark";
    const color = clean === "light" ? "#f6f6f4" : "#090a0d";
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", color);
  }

  function isStandaloneMode() {
    return (
      window.matchMedia("(display-mode: standalone)").matches ||
      window.matchMedia("(display-mode: fullscreen)").matches ||
      window.navigator.standalone === true
    );
  }

  function detectPlatform() {
    const ua = navigator.userAgent || "";
    const isIPadOS =
      navigator.platform === "MacIntel" &&
      typeof navigator.maxTouchPoints === "number" &&
      navigator.maxTouchPoints > 1;
    const isIOS = /iPad|iPhone|iPod/i.test(ua) || isIPadOS;
    const isAndroid = /Android/i.test(ua);
    const isIOSSafari =
      isIOS &&
      /Safari/i.test(ua) &&
      !/CriOS|FxiOS|EdgiOS|OPiOS|DuckDuckGo|FBAN|FBAV|Instagram|Line/i.test(ua);
    const isMobileViewport =
      isIOS ||
      isAndroid ||
      window.innerWidth <= 1024 ||
      window.matchMedia("(pointer: coarse)").matches;
    return { isIOS, isAndroid, isIOSSafari, isMobileViewport };
  }

  function wasDismissedRecently() {
    try {
      const raw = localStorage.getItem(DISMISS_KEY);
      if (!raw) return false;
      return Date.now() - Number(raw) < DISMISS_TTL_MS;
    } catch (_) {
      return false;
    }
  }

  function markDismissed() {
    try {
      localStorage.setItem(DISMISS_KEY, String(Date.now()));
    } catch (_) { }
  }

  function registerServiceWorker() {
    if (
      "serviceWorker" in navigator &&
      (location.protocol === "https:" ||
        location.hostname === "127.0.0.1" ||
        location.hostname === "localhost")
    ) {
      navigator.serviceWorker.register("/sw.js").catch(() => { });
    }
  }

  function shareIconSvg() {
    return (
      '<span class="pwa-inline-icon" aria-hidden="true">' +
      '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">' +
      '<path d="M12 3v12"/><path d="M7 8l5-5 5 5"/><path d="M5 12v7a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-7"/>' +
      "</svg></span>"
    );
  }

  function menuDotsSvg() {
    return (
      '<span class="pwa-inline-icon" aria-hidden="true">' +
      '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor">' +
      '<circle cx="12" cy="5" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="12" cy="19" r="2"/>' +
      "</svg></span>"
    );
  }

  function ensureGuideModal() {
    if (modalEl) return modalEl;
    const el = document.createElement("div");
    el.className = "pwa-guide-backdrop hidden";
    el.id = "pwa-install-guide";
    el.setAttribute("role", "dialog");
    el.setAttribute("aria-modal", "true");
    el.setAttribute("aria-labelledby", "pwa-guide-title");
    el.innerHTML =
      '<div class="pwa-guide-card">' +
      '  <div class="pwa-guide-head">' +
      '    <img src="/static/icons/icon-192.png" width="46" height="46" alt="Stick">' +
      '    <div class="pwa-guide-head-text">' +
      '      <h3 id="pwa-guide-title">Install Stick app</h3>' +
      '      <p id="pwa-guide-subtitle">Add Stick to your Home Screen for full-screen voice decks.</p>' +
      "    </div>" +
      '    <button type="button" class="pwa-guide-close" id="pwa-guide-close" aria-label="Close install guide">✕</button>' +
      "  </div>" +
      '  <p class="pwa-guide-note hidden" id="pwa-guide-note"></p>' +
      '  <ol class="pwa-guide-steps" id="pwa-guide-steps"></ol>' +
      '  <div class="pwa-guide-footer">' +
      '    <button type="button" class="pwa-guide-btn secondary hidden" id="pwa-guide-copy">Copy link</button>' +
      '    <button type="button" class="pwa-guide-btn primary" id="pwa-guide-done">Got it</button>' +
      "  </div>" +
      "</div>";
    document.body.appendChild(el);

    el.addEventListener("click", (evt) => {
      if (evt.target === el) closeGuideModal();
    });
    el.querySelector("#pwa-guide-close").addEventListener("click", closeGuideModal);
    el.querySelector("#pwa-guide-done").addEventListener("click", closeGuideModal);
    copyBtnEl = el.querySelector("#pwa-guide-copy");
    copyBtnEl.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(window.location.href);
        copyBtnEl.textContent = "Link copied";
      } catch (_) {
        copyBtnEl.textContent = "Copy from address bar";
      }
      setTimeout(() => {
        if (copyBtnEl) copyBtnEl.textContent = "Copy link";
      }, 2200);
    });
    modalEl = el;
    return modalEl;
  }

  function openGuideModal(mode) {
    const el = ensureGuideModal();
    const { isIOS, isIOSSafari } = detectPlatform();
    const titleEl = el.querySelector("#pwa-guide-title");
    const subEl = el.querySelector("#pwa-guide-subtitle");
    const noteEl = el.querySelector("#pwa-guide-note");
    const stepsEl = el.querySelector("#pwa-guide-steps");

    if (mode === "ios" || isIOS) {
      titleEl.textContent = "Install Stick on iPhone & iPad";
      subEl.textContent = "Launch full-screen right from your Home Screen.";
      if (!isIOSSafari) {
        noteEl.textContent =
          "Tip: Apple restricts full Home Screen installs in some browsers. If Add to Home Screen is missing here, open this link in Safari.";
        noteEl.classList.remove("hidden");
        copyBtnEl.classList.remove("hidden");
      } else {
        noteEl.classList.add("hidden");
        copyBtnEl.classList.add("hidden");
      }
      stepsEl.innerHTML =
        '<li class="pwa-guide-step"><span class="pwa-step-num">1</span><span>Tap the <strong>Share</strong> button ' +
        shareIconSvg() +
        " in your browser toolbar.</span></li>" +
        '<li class="pwa-guide-step"><span class="pwa-step-num">2</span><span>Scroll down and tap <strong>Add to Home Screen</strong>.</span></li>' +
        '<li class="pwa-guide-step"><span class="pwa-step-num">3</span><span>Tap <strong>Add</strong> in the top-right corner to install Stick.</span></li>';
    } else {
      titleEl.textContent = "Install Stick on Android";
      subEl.textContent = "Install the web app for instant launch & offline fallback.";
      noteEl.classList.add("hidden");
      copyBtnEl.classList.add("hidden");
      stepsEl.innerHTML =
        '<li class="pwa-guide-step"><span class="pwa-step-num">1</span><span>Tap the browser menu ' +
        menuDotsSvg() +
        " in the top-right corner.</span></li>" +
        '<li class="pwa-guide-step"><span class="pwa-step-num">2</span><span>Tap <strong>Install app</strong> or <strong>Add to Home screen</strong>.</span></li>' +
        '<li class="pwa-guide-step"><span class="pwa-step-num">3</span><span>Confirm <strong>Install</strong> to add Stick to your launcher.</span></li>';
    }

    el.classList.remove("hidden");
  }

  function closeGuideModal() {
    if (modalEl) modalEl.classList.add("hidden");
  }

  async function triggerInstall() {
    if (deferredPrompt) {
      try {
        deferredPrompt.prompt();
        const choice = await deferredPrompt.userChoice;
        deferredPrompt = null;
        if (choice && choice.outcome === "accepted") {
          hideAllInstallUI();
          return;
        }
      } catch (_) {
        deferredPrompt = null;
      }
    }
    const { isIOS } = detectPlatform();
    openGuideModal(isIOS ? "ios" : "android");
  }

  function ensureBanner() {
    if (bannerEl) return bannerEl;
    const { isIOS } = detectPlatform();
    const el = document.createElement("aside");
    const useTopPlacement = Boolean(document.getElementById("workspace"));
    el.className = "pwa-install-banner hidden" + (useTopPlacement ? " is-top" : "");
    el.id = "pwa-install-banner";
    el.setAttribute("role", "region");
    el.setAttribute("aria-label", "Install Stick app");
    el.innerHTML =
      '<img class="pwa-install-icon" src="/static/icons/icon-192.png" width="42" height="42" alt="Stick">' +
      '<div class="pwa-install-copy">' +
      "  <strong>Install Stick app</strong>" +
      '  <span id="pwa-install-subtitle">' +
      (isIOS
        ? "Add to Home Screen for full-screen studio"
        : "Install for one-tap voice presentations") +
      "</span>" +
      "</div>" +
      '<div class="pwa-install-actions">' +
      '  <button type="button" class="pwa-install-cta" id="pwa-install-banner-cta">Install</button>' +
      '  <button type="button" class="pwa-install-dismiss" id="pwa-install-banner-dismiss" aria-label="Dismiss install banner">✕</button>' +
      "</div>";
    document.body.appendChild(el);
    el.querySelector("#pwa-install-banner-cta").addEventListener("click", triggerInstall);
    el.querySelector("#pwa-install-banner-dismiss").addEventListener("click", () => {
      markDismissed();
      el.classList.add("hidden");
    });
    bannerEl = el;
    return bannerEl;
  }

  function hideAllInstallUI() {
    if (bannerEl) bannerEl.classList.add("hidden");
    document.querySelectorAll("[data-pwa-install-trigger]").forEach((btn) => {
      btn.classList.add("hidden");
    });
  }

  function refreshInstallVisibility() {
    if (isStandaloneMode()) {
      document.documentElement.classList.add("pwa-standalone");
      hideAllInstallUI();
      return;
    }

    const { isIOS, isAndroid, isMobileViewport } = detectPlatform();
    if (!isMobileViewport || (!isIOS && !isAndroid && !deferredPrompt)) {
      hideAllInstallUI();
      return;
    }

    const triggers = document.querySelectorAll("[data-pwa-install-trigger]");
    const canOfferInstall = Boolean(deferredPrompt) || isIOS || isAndroid;
    triggers.forEach((btn) => {
      if (canOfferInstall) {
        btn.classList.remove("hidden");
        const label = btn.querySelector("[data-pwa-install-label]");
        if (label) {
          label.textContent = isIOS ? "Add to Home Screen" : "Install App";
        }
      } else {
        btn.classList.add("hidden");
      }
    });

    const shouldShowBanner =
      !wasDismissedRecently() && (Boolean(deferredPrompt) || isIOS);
    if (shouldShowBanner) {
      ensureBanner().classList.remove("hidden");
    } else if (bannerEl) {
      bannerEl.classList.add("hidden");
    }
  }

  function bindTriggers() {
    document.querySelectorAll("[data-pwa-install-trigger]").forEach((btn) => {
      if (btn.dataset.pwaBound === "1") return;
      btn.dataset.pwaBound = "1";
      btn.addEventListener("click", triggerInstall);
    });
  }

  function init() {
    registerServiceWorker();
    syncThemeColor(document.documentElement.dataset.theme || "dark");
    bindTriggers();
    refreshInstallVisibility();

    window.addEventListener("beforeinstallprompt", (event) => {
      event.preventDefault();
      deferredPrompt = event;
      refreshInstallVisibility();
    });

    window.addEventListener("appinstalled", () => {
      deferredPrompt = null;
      hideAllInstallUI();
    });

    const mediaStandalone = window.matchMedia("(display-mode: standalone)");
    if (mediaStandalone && typeof mediaStandalone.addEventListener === "function") {
      mediaStandalone.addEventListener("change", refreshInstallVisibility);
    }
  }

  window.StickPWA = {
    triggerInstall,
    openGuideModal,
    closeGuideModal,
    syncThemeColor,
    refreshInstallVisibility,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
