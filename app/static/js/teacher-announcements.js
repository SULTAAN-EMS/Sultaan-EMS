(function () {
  'use strict';

  var shell = document.getElementById('teacher-announcement-shell');
  if (!shell) return;

  var feedUrl = shell.dataset.feedUrl;
  var readBase = shell.dataset.readBase;
  var dismissBase = shell.dataset.dismissBase;
  var deviceBase = shell.dataset.deviceBase;
  var csrfToken = shell.dataset.csrfToken || '';
  var queue = [];
  var current = null;
  var openedAt = 0;
  var visibleStartedAt = 0;
  var visibleMilliseconds = 0;
  var loading = false;
  var visitStorageKey = 'sultaan_teacher_announcement_visit_id';
  var visitDayStorageKey = 'sultaan_teacher_announcement_visit_day';

  function visitId() {
    var now = new Date();
    var day = now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0') + '-' + String(now.getDate()).padStart(2, '0');
    try {
      var savedDay = sessionStorage.getItem(visitDayStorageKey);
      var savedId = sessionStorage.getItem(visitStorageKey);
      if (savedDay !== day || !savedId) {
        savedId = (window.crypto && window.crypto.randomUUID) ? window.crypto.randomUUID() : (Date.now() + '-' + Math.random().toString(36).slice(2));
        sessionStorage.setItem(visitDayStorageKey, day);
        sessionStorage.setItem(visitStorageKey, savedId);
      }
      return savedId;
    } catch (_) {
      return 'legacy-' + Date.now();
    }
  }

  function endpoint(template, id) {
    // Flask's generated URLs place the placeholder ID between path segments,
    // for example `/notifications/0/read`, rather than at the end.
    return template.replace(/\/0(?=\/|$)/, '/' + String(id));
  }

  function itemKey(item) {
    return String(item.id) + ':' + String(item.revision || 1);
  }

  function postAction(url, payload) {
    var options = {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'X-CSRFToken': csrfToken,
        'X-Requested-With': 'XMLHttpRequest',
        'X-Teacher-Visit-Id': visitId(),
      },
    };
    if (payload) {
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(payload);
    }
    return fetch(url, options).catch(function () { return null; });
  }

  function hideModal() {
    shell.hidden = true;
    current = null;
    openedAt = 0;
    visibleStartedAt = 0;
    visibleMilliseconds = 0;
  }

  function renderNext() {
    if (current || !queue.length) return;
    current = queue.shift();
    if (!current.show_popup) {
      current = null;
      renderNext();
      return;
    }
    document.getElementById('teacher-announcement-title').textContent = current.title;
    document.getElementById('teacher-announcement-message').textContent = current.message;
    var date = current.created_at ? new Date(current.created_at) : null;
    document.getElementById('teacher-announcement-time').textContent = date && !isNaN(date) ? date.toLocaleString('so-SO', { dateStyle: 'medium', timeStyle: 'short' }) : 'Ogeysiis cusub';
    var enable = document.getElementById('teacher-announcement-enable');
    enable.hidden = !(current.send_device && 'Notification' in window && Notification.permission !== 'granted');
    openedAt = Date.now();
    visibleMilliseconds = 0;
    visibleStartedAt = document.visibilityState === 'visible' ? openedAt : 0;
    shell.hidden = false;
  }

  function showDeviceNotification(item) {
    if (!item.send_device || !('Notification' in window) || Notification.permission !== 'granted') return;
    if (window.SultaanNotifications && window.SultaanNotifications.ensureSubscription) {
      window.SultaanNotifications.ensureSubscription();
    }
    try {
      new Notification(item.title, { body: item.message, tag: 'teacher-announcement-' + item.id });
      postAction(endpoint(deviceBase, item.id));
    } catch (_) {}
  }

  function durationSeconds() {
    if (!openedAt) return null;
    var activeMilliseconds = visibleMilliseconds;
    if (visibleStartedAt) activeMilliseconds += Date.now() - visibleStartedAt;
    return Math.max(0, Math.round(activeMilliseconds / 1000));
  }

  function receive(items) {
    var known = queue.map(itemKey);
    if (current) known.push(itemKey(current));
    items.forEach(function (item) {
      showDeviceNotification(item);
      if (known.indexOf(itemKey(item)) === -1) {
        queue.push(item);
        known.push(itemKey(item));
      }
    });
    renderNext();
  }

  function load() {
    if (loading || document.visibilityState === 'hidden') return;
    loading = true;
    fetch(feedUrl, { credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json', 'X-No-Loader': '1', 'X-Teacher-Visit-Id': visitId() } })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) { if (data && Array.isArray(data.announcements)) receive(data.announcements); })
      .catch(function () {})
      .finally(function () { loading = false; });
  }

  document.getElementById('teacher-announcement-read').addEventListener('click', function () {
    if (!current) return;
    var item = current;
    var duration = durationSeconds();
    hideModal();
    postAction(endpoint(readBase, item.id), { duration_seconds: duration }).finally(renderNext);
  });
  shell.addEventListener('click', function (event) {
    var closeTrigger = event.target.closest('[data-announcement-close]');
    if (!closeTrigger) return;
    if (closeTrigger.classList.contains('teacher-announcement-backdrop') && event.target !== closeTrigger) return;
    if (!current) return;
    var item = current;
    var duration = durationSeconds();
    hideModal();
    postAction(endpoint(dismissBase, item.id), { duration_seconds: duration }).finally(renderNext);
  });
  document.getElementById('teacher-announcement-enable').addEventListener('click', function () {
    if (!('Notification' in window)) return;
    if (window.SultaanNotifications && window.SultaanNotifications.enable) {
      window.SultaanNotifications.enable().then(function (result) {
        if (result && result.ok) {
          document.getElementById('teacher-announcement-enable').hidden = true;
          if (current) showDeviceNotification(current);
        }
      });
      return;
    }
    Notification.requestPermission().then(function (permission) {
      document.getElementById('teacher-announcement-enable').hidden = permission === 'granted';
      if (permission === 'granted' && current) showDeviceNotification(current);
    }).catch(function () {});
  });

  document.addEventListener('visibilitychange', function () {
    if (!current || !openedAt) return;
    if (document.visibilityState === 'hidden') {
      if (visibleStartedAt) visibleMilliseconds += Date.now() - visibleStartedAt;
      visibleStartedAt = 0;
    } else if (!visibleStartedAt) {
      visibleStartedAt = Date.now();
    }
  });

  load();
  window.setInterval(load, 60000);
  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'visible') load();
  });
}());
