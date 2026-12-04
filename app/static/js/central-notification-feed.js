(function () {
  'use strict';

  var body = document.body;
  if (!body || !window.fetch) return;

  var portal = body.dataset.notificationPortal || '';
  var feedUrl = '/notifications/feed' + (portal ? '?portal=' + encodeURIComponent(portal) : '');
  var shell = document.createElement('div');
  shell.id = 'central-notification-feed';
  shell.className = 'central-notification-feed';
  shell.hidden = true;
  shell.innerHTML = '<div class="central-notification-backdrop" data-central-notification-close>' +
    '<section class="central-notification-card" role="dialog" aria-modal="true" aria-labelledby="central-notification-title">' +
      '<header class="central-notification-header">' +
        '<span class="central-notification-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"></path><path d="M10.3 21a1.9 1.9 0 0 0 3.4 0"></path></svg></span>' +
        '<div><small>OGEYSIISKA XAFIISKA IMTIXAANNADA</small><h2 id="central-notification-title"></h2><span class="central-notification-year">Ogeysiis rasmi ah</span></div>' +
        '<button type="button" class="central-notification-close" data-central-notification-close aria-label="Xir ogeysiiska">×</button>' +
      '</header>' +
      '<div class="central-notification-body"><p id="central-notification-message"></p><time id="central-notification-time"></time>' +
        '<div class="central-notification-actions"><button type="button" class="central-notification-push" id="central-notification-push" hidden><span class="central-notification-push__icon" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 8-3 8h18s-3-1-3-8"></path><path d="M10 20h4"></path></svg></span><span>Furo Ogeysiisyada</span></button><button type="button" class="central-notification-read" id="central-notification-read" hidden>Waan akhriyey</button></div>' +
      '</div>' +
    '</section>' +
  '</div>';
  body.appendChild(shell);

  var current = null;
  var queue = [];
  var known = new Set();
  var loading = false;
  var storagePrefix = 'sultaan:central-notification:';

  function itemKey(item) {
    return String(item.id) + ':' + String(item.revision || 1);
  }

  function storageFor(policy) {
    return policy === 'once' || policy === 'daily' ? window.localStorage : window.sessionStorage;
  }

  function dayKey() {
    var now = new Date();
    return now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0') + '-' + String(now.getDate()).padStart(2, '0');
  }

  function wasSeen(item) {
    try {
      var storage = storageFor(item.repeat_policy || 'visit');
      var value = storage.getItem(storagePrefix + itemKey(item));
      if (!value) return false;
      return item.repeat_policy === 'daily' ? value === dayKey() : true;
    } catch (_) {
      return false;
    }
  }

  function remember(item) {
    try {
      var storage = storageFor(item.repeat_policy || 'visit');
      storage.setItem(storagePrefix + itemKey(item), item.repeat_policy === 'daily' ? dayKey() : '1');
    } catch (_) {}
  }

  function eventUrl(id) {
    return '/notifications/' + encodeURIComponent(id) + '/event';
  }

  function postEvent(item, eventName) {
    if (!item) return Promise.resolve();
    var csrf = document.querySelector('meta[name="csrf-token"]');
    return fetch(eventUrl(item.id), {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
        'X-CSRFToken': csrf ? csrf.content : ''
      },
      body: JSON.stringify({ event: eventName })
    }).catch(function () {});
  }

  function formatTime(value) {
    var date = value ? new Date(value) : null;
    return date && !isNaN(date) ? date.toLocaleString('so-SO', { dateStyle: 'medium', timeStyle: 'short' }) : 'Ogeysiis cusub';
  }

  function close(itemEvent) {
    var item = current;
    shell.hidden = true;
    current = null;
    if (item) {
      remember(item);
      postEvent(item, itemEvent || 'closed').finally(renderNext);
    }
    else renderNext();
  }

  function renderNext() {
    if (current || !queue.length) return;
    current = queue.shift();
    var item = current;
    document.getElementById('central-notification-title').textContent = item.title || 'Ogeysiis';
    document.getElementById('central-notification-message').textContent = item.message || '';
    document.getElementById('central-notification-time').textContent = formatTime(item.created_at);
    var pushButton = document.getElementById('central-notification-push');
    var readButton = document.getElementById('central-notification-read');
    var needsPermission = item.send_push && 'Notification' in window && Notification.permission !== 'granted';
    pushButton.hidden = !needsPermission;
    readButton.hidden = needsPermission;
    readButton.textContent = item.url && item.url !== '/' ? 'Akhri oo fur' : 'Waan akhriyey';
    shell.hidden = false;
    postEvent(item, 'shown');
    window.setTimeout(function () {
      (needsPermission ? pushButton : readButton).focus();
    }, 30);
  }

  function receive(items) {
    (items || []).forEach(function (item) {
      // Teacher announcements already have their dedicated legacy modal.
      if (portal === 'teacher' && item.source_type === 'teacher_announcement') return;
      if (!item.show_popup || wasSeen(item)) return;
      var key = itemKey(item);
      if (known.has(key)) return;
      known.add(key);
      queue.push(item);
    });
    renderNext();
  }

  function load() {
    if (loading || document.visibilityState === 'hidden') return;
    loading = true;
    fetch(feedUrl, { credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json', 'X-No-Loader': '1' } })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) { if (data && Array.isArray(data.notifications)) receive(data.notifications); })
      .catch(function () {})
      .finally(function () { loading = false; });
  }

  document.getElementById('central-notification-read').addEventListener('click', function () {
    var item = current;
    if (!item) return;
    var target = item.url && item.url !== '/' ? item.url : '';
    shell.hidden = true;
    current = null;
    remember(item);
    postEvent(item, 'read').finally(function () {
      renderNext();
      if (target) window.location.assign(target);
    });
  });

  document.getElementById('central-notification-push').addEventListener('click', function () {
    if (!window.SultaanNotifications || !window.SultaanNotifications.enable) return;
    window.SultaanNotifications.enable().then(function (result) {
      if (result && result.ok) {
        document.getElementById('central-notification-push').hidden = true;
        var readButton = document.getElementById('central-notification-read');
        readButton.hidden = false;
        readButton.focus();
      }
    });
  });

  shell.addEventListener('click', function (event) {
    var trigger = event.target.closest('[data-central-notification-close]');
    if (!trigger || (trigger.classList.contains('central-notification-backdrop') && event.target !== trigger)) return;
    close('closed');
  });
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape' && !shell.hidden) close('closed');
  });
  document.addEventListener('visibilitychange', function () { if (document.visibilityState === 'visible') load(); });

  if (window.SultaanNotifications && window.SultaanNotifications.ensureSubscription) window.SultaanNotifications.ensureSubscription();
  load();
  window.setInterval(load, 30000);
}());
