/* Shared admin loading system. Only the four approved designs are available. */
(function () {
  'use strict';

  var ALLOWED_DESIGNS = [20, 36, 38, 42];
  var DEFAULT_DESIGN = 42;
  var activeOverlay = null;
  var activeDesignId = DEFAULT_DESIGN;
  var currentPct = 0;
  var progressTimer = null;
  var hideFrame = null;
  var safetyTimer = null;
  var navigationTimer = null;
  var asyncLoaderTimer = null;
  var pendingAsyncRequests = 0;
  var asyncLoaderVisible = false;
  var ASYNC_LOADER_DELAY = 180;
  var isHiding = false;

  function normaliseDesign(value) {
    var id = Number(value);
    return ALLOWED_DESIGNS.indexOf(id) !== -1 ? id : DEFAULT_DESIGN;
  }

  function badgeMarkup() {
    return '<div class="sultan-badge-container">' +
      '<svg class="sultan-crown-svg crown" viewBox="0 0 100 60" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><defs><linearGradient id="sultanCrownGoldGrad" x1="0%" y1="0%" x2="0%" y2="100%"><stop offset="0%" stop-color="#fff2b0"/><stop offset="45%" stop-color="#f6d365"/><stop offset="100%" stop-color="#d9a521"/></linearGradient></defs><polygon points="5,55 5,25 22,40 32,15 50,35 68,15 78,40 95,25 95,55" fill="url(#sultanCrownGoldGrad)" stroke="#b9860f" stroke-width="1.5" stroke-linejoin="round"/><path d="M50,4 L52.3,9.4 L58.1,9.9 L53.7,13.8 L55,19.5 L50,16.2 L45,19.5 L46.3,13.8 L41.9,9.9 L47.7,9.4 Z" fill="url(#sultanCrownGoldGrad)" stroke="#b9860f" stroke-width="1.2" stroke-linejoin="round"/><path d="M20,15.5 L21.5,19 L25.2,19.3 L22.4,21.8 L23.2,25.4 L20,23.4 L16.8,25.4 L17.6,21.8 L14.8,19.3 L18.5,19 Z" fill="url(#sultanCrownGoldGrad)" stroke="#b9860f" stroke-width="1" stroke-linejoin="round"/><path d="M80,15.5 L81.5,19 L85.2,19.3 L82.4,21.8 L83.2,25.4 L80,23.4 L76.8,25.4 L77.6,21.8 L74.8,19.3 L78.5,19 Z" fill="url(#sultanCrownGoldGrad)" stroke="#b9860f" stroke-width="1" stroke-linejoin="round"/><rect x="6" y="54" width="88" height="3" rx="1.5" fill="url(#sultanCrownGoldGrad)" stroke="#b9860f" stroke-width=".8"/></svg>' +
      '<div class="sultan-circle-stage"><div class="sultan-water-fill" id="sultanWaterFill" style="top:100%"></div><div class="sultan-circle-pct"><span class="pct-val" id="loaderPctText">0</span>%</div></div><div class="sultan-text-title">SULTAAN</div></div>';
  }

  function buildLoaderHTML(designId) {
    switch (normaliseDesign(designId)) {
      case 20:
        return '<div class="loader-card dual-ring-card"><div class="dual-ring-stage royal"><div class="ring-outer"></div><div class="ring-inner"></div><div class="dual-ring-pct"><span class="pct-val" id="loaderPctText">0</span>%</div></div></div>';
      case 36:
        return '<div class="loader-card"><div class="eq-wrap"><span class="eq-bar"></span><span class="eq-bar"></span><span class="eq-bar"></span><span class="eq-bar"></span><span class="eq-bar"></span></div><div class="wave-pct"><span class="pct-val" id="loaderPctText">0</span>%</div></div>';
      case 38:
        return '<div class="loader-card"><div class="flip-card-stage"><div class="flip-card-inner"><div><span class="pct-val" id="loaderPctText">0</span>%</div></div></div></div>';
      case 42:
      default:
        return badgeMarkup();
    }
  }

  function parseIds(value) {
    if (typeof value === 'string') {
      try { value = JSON.parse(value); } catch (_) { value = []; }
    }
    return Array.isArray(value) ? value.map(Number) : [];
  }

  function currentDesign(explicit) {
    if (explicit) return normaliseDesign(explicit);
    var config = window.SYSTEM_LOADER_CONFIG || {};
    var deleted = parseIds(config.deletedDesigns).filter(function (id) { return id !== DEFAULT_DESIGN && ALLOWED_DESIGNS.indexOf(id) !== -1; });
    var pool = parseIds(config.rotationPool).filter(function (id) { return ALLOWED_DESIGNS.indexOf(id) !== -1 && deleted.indexOf(id) === -1; });
    if (config.rotationEnabled && pool.length) {
      if (!window.__adminLoaderPageDesign) window.__adminLoaderPageDesign = pool[Math.floor(Math.random() * pool.length)];
      return window.__adminLoaderPageDesign;
    }
    var chosen = normaliseDesign(config.design || window.SYSTEM_LOADER_DESIGN || DEFAULT_DESIGN);
    return deleted.indexOf(chosen) === -1 ? chosen : DEFAULT_DESIGN;
  }

  function overlay() {
    var element = document.getElementById('admin-global-loader');
    if (!element) {
      element = document.createElement('div');
      element.id = 'admin-global-loader';
      element.className = 'admin-loader-overlay';
      document.body.appendChild(element);
    }
    return element;
  }

  // Background requests use a thin progress rail so the page remains stable.
  // A full-screen loader is reserved for real page navigation only.
  function asyncProgress() {
    var element = document.getElementById('admin-async-progress');
    if (!element) {
      element = document.createElement('div');
      element.id = 'admin-async-progress';
      element.className = 'admin-async-progress';
      element.setAttribute('aria-hidden', 'true');
      document.body.appendChild(element);
    }
    return element;
  }

  function showAsyncProgress() {
    asyncProgress().classList.add('active');
  }

  function hideAsyncProgress() {
    var element = document.getElementById('admin-async-progress');
    if (element) element.classList.remove('active');
  }

  function updateProgress(value) {
    currentPct = Math.max(0, Math.min(100, Number(value) || 0));
    var text = document.getElementById('loaderPctText');
    if (text) text.textContent = Math.round(currentPct);
    var water = document.getElementById('sultanWaterFill');
    if (water) water.style.top = (100 - currentPct) + '%';
  }

  function clearTimers() {
    if (progressTimer) clearInterval(progressTimer);
    if (safetyTimer) clearTimeout(safetyTimer);
    if (hideFrame) cancelAnimationFrame(hideFrame);
    if (navigationTimer) clearTimeout(navigationTimer);
    if (asyncLoaderTimer) clearTimeout(asyncLoaderTimer);
    progressTimer = safetyTimer = hideFrame = navigationTimer = asyncLoaderTimer = null;
  }

  function showLoader(designId, initialPct) {
    clearTimers();
    isHiding = false;
    activeDesignId = currentDesign(designId);
    activeOverlay = overlay();
    activeOverlay.innerHTML = buildLoaderHTML(activeDesignId);
    activeOverlay.classList.remove('fade-out');
    activeOverlay.classList.add('active');
    updateProgress(initialPct || 0);
    progressTimer = setInterval(function () {
      // This is only a waiting indicator. It must never claim completion
      // before the browser/network lifecycle reports that work is complete.
      updateProgress(Math.min(86, currentPct + (currentPct < 65 ? 2.2 : .55)));
    }, 65);
    safetyTimer = setTimeout(forceClear, 6000);
  }

  function forceClear() {
    clearTimers();
    hideAsyncProgress();
    if (activeOverlay) {
      activeOverlay.classList.remove('active', 'fade-out');
      activeOverlay.innerHTML = '';
    }
    activeOverlay = null;
    asyncLoaderVisible = false;
    isHiding = false;
    currentPct = 0;
  }

  function hideLoader() {
    if (!activeOverlay || isHiding) return;
    isHiding = true;
    clearTimers();
    // 100% is reserved for a real completion signal: page load, fetch
    // response, or XHR loadend. The UI no longer counts to 100 on its own.
    updateProgress(100);
    activeOverlay.classList.add('fade-out');
    asyncLoaderVisible = false;
    setTimeout(forceClear, 180);
  }

  function skipLoader(url, options) {
    var value = String(url || '').toLowerCase();
    var headers = options && options.headers;
    return value.indexOf('autosave') !== -1 || value.indexOf('favicon') !== -1 || value.indexOf('status') !== -1 ||
      value.indexOf('/admin/books/api') !== -1 ||
      value.indexOf('/api/ping') !== -1 || value.indexOf('/delivered') !== -1 ||
      (options && (options.noLoader || (headers && (headers['X-No-Loader'] || headers['x-no-loader']))));
  }

  function showForNavigation() {
    sessionStorage.setItem('admin_loader_active', 'true');
    // Navigation must not cover the current page or change its geometry.
    // Keep only a lightweight progress rail while the browser changes pages.
    if (navigationTimer) clearTimeout(navigationTimer);
    navigationTimer = setTimeout(function () {
      navigationTimer = null;
      showAsyncProgress();
    }, 240);
  }

  function pageLoaderDisabled() {
    return Boolean((window.SYSTEM_LOADER_CONFIG || {}).disablePageLoader);
  }

  function beginAsyncLoader() {
    pendingAsyncRequests += 1;
    if (pendingAsyncRequests !== 1 || activeOverlay || asyncLoaderTimer) return;
    asyncLoaderTimer = setTimeout(function () {
      asyncLoaderTimer = null;
      if (pendingAsyncRequests > 0 && !activeOverlay) {
        asyncLoaderVisible = true;
        showAsyncProgress();
      }
    }, ASYNC_LOADER_DELAY);
  }

  function endAsyncLoader() {
    pendingAsyncRequests = Math.max(0, pendingAsyncRequests - 1);
    if (pendingAsyncRequests !== 0) return;
    if (asyncLoaderTimer) {
      clearTimeout(asyncLoaderTimer);
      asyncLoaderTimer = null;
    }
    if (asyncLoaderVisible) {
      asyncLoaderVisible = false;
      hideAsyncProgress();
    }
  }

  function finishNavigationWhenReady() {
    // Do not keep the whole admin page behind the overlay while a secondary
    // image or non-critical asset is still loading. DOMContentLoaded means the
    // server-rendered shell and blocking styles are ready for interaction.
    var finish = function () {
      window.requestAnimationFrame(function () {
        window.setTimeout(hideAsyncProgress, 0);
      });
    };
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', finish, { once: true });
    } else {
      finish();
    }
  }

  function shouldShowNavigationLoader(event, link) {
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return false;
    if (link.dataset.noLoader !== undefined || link.target || link.hasAttribute('download')) return false;
    var href = link.getAttribute('href') || '';
    if (!href || href.charAt(0) === '#' || href.indexOf('javascript:') === 0 || href.indexOf('mailto:') === 0 || href.indexOf('tel:') === 0) return false;
    if (link.dataset.navLoader !== undefined) return true;
    try {
      var destination = new URL(href, window.location.href);
      if (destination.origin !== window.location.origin) return false;
      // Same-document links do not unload the page, so showing a full-screen
      // loader here would leave the user staring at an unnecessary overlay.
      if (destination.pathname === window.location.pathname && destination.search === window.location.search) return false;
    } catch (_) {
      return false;
    }
    return true;
  }

  document.addEventListener('DOMContentLoaded', function () {
    document.addEventListener('submit', function (event) {
      var form = event.target;
      if (form && !event.defaultPrevented && !form.dataset.noLoader && !form.matches('[data-autosave-form], [data-security-settings]')) showForNavigation();
    });
    document.addEventListener('click', function (event) {
      var link = event.target.closest('a[href], [data-nav-loader]');
      if (shouldShowNavigationLoader(event, link)) showForNavigation();
    });
  });

  window.addEventListener('pageshow', function (event) {
    if (event.persisted) {
      forceClear();
      sessionStorage.removeItem('admin_loader_active');
      return;
    }
    var navigationLoaderActive = sessionStorage.getItem('admin_loader_active') === 'true';
    sessionStorage.removeItem('admin_loader_active');
    if (navigationLoaderActive && !pageLoaderDisabled()) {
      showAsyncProgress();
      finishNavigationWhenReady();
    } else if (pageLoaderDisabled()) {
      forceClear();
    }
  });
  window.addEventListener('popstate', forceClear);

  var originalFetch = window.fetch;
  window.__rawFetch = originalFetch;
  if (originalFetch) {
    window.fetch = function () {
      var args = arguments;
      var url = typeof args[0] === 'string' ? args[0] : args[0] && args[0].url;
      var bypass = skipLoader(url, args[1]);
      if (!bypass) beginAsyncLoader();
      return originalFetch.apply(this, args).then(function (response) { if (!bypass) endAsyncLoader(); return response; }, function (error) { if (!bypass) endAsyncLoader(); throw error; });
    };
  }

  var originalOpen = XMLHttpRequest.prototype.open;
  var originalSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function () { this._loaderUrl = arguments[1]; return originalOpen.apply(this, arguments); };
  XMLHttpRequest.prototype.send = function () {
    var bypass = skipLoader(this._loaderUrl);
    if (!bypass) {
      beginAsyncLoader();
      this.addEventListener('loadend', endAsyncLoader, { once: true });
    }
    return originalSend.apply(this, arguments);
  };

  window.AdminLoader = {
    show: function (designId) { showLoader(designId); },
    setProgress: updateProgress,
    hide: hideLoader,
    buildLoaderHTML: buildLoaderHTML
  };
  document.dispatchEvent(new CustomEvent('admin-loader-ready'));
})();
