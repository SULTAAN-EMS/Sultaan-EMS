(function () {
  'use strict';

  var shell = document.getElementById('teacher-announcement-shell');
  if (!shell) return;

  var feedUrl = shell.dataset.feedUrl;
  var readBase = shell.dataset.readBase;
  var dismissBase = shell.dataset.dismissBase;
  var csrfToken = shell.dataset.csrfToken || '';
  var queue = [];
  var current = null;
  var storageKey = 'sultaan_teacher_device_notifications';

  function notifiedIds() {
    try {
      var value = JSON.parse(localStorage.getItem(storageKey) || '[]');
      return Array.isArray(value) ? value.map(String) : [];
    } catch (_) {
      return [];
    }
  }

  function rememberDeviceNotification(id) {
    var ids = notifiedIds().filter(function (value) { return value !== String(id); });
    ids.push(String(id));
    localStorage.setItem(storageKey, JSON.stringify(ids.slice(-80)));
  }

  function endpoint(template, id) {
    return template.replace(/0\/?$/, String(id));
  }

  function postAction(url) {
    return fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'X-CSRFToken': csrfToken, 'X-Requested-With': 'XMLHttpRequest' },
    }).catch(function () { return null; });
  }

  function hideModal() {
    shell.hidden = true;
    current = null;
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
    shell.hidden = false;
  }

  function showDeviceNotification(item) {
    if (!item.send_device || !('Notification' in window) || Notification.permission !== 'granted') return;
    var ids = notifiedIds();
    if (ids.indexOf(String(item.id)) !== -1) return;
    try {
      new Notification(item.title, { body: item.message, tag: 'teacher-announcement-' + item.id });
      rememberDeviceNotification(item.id);
    } catch (_) {}
  }

  function receive(items) {
    var known = queue.map(function (item) { return String(item.id); });
    if (current) known.push(String(current.id));
    items.forEach(function (item) {
      showDeviceNotification(item);
      if (known.indexOf(String(item.id)) === -1) {
        queue.push(item);
        known.push(String(item.id));
      }
    });
    renderNext();
  }

  function load() {
    fetch(feedUrl, { credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json', 'X-No-Loader': '1' } })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) { if (data && Array.isArray(data.announcements)) receive(data.announcements); })
      .catch(function () {});
  }

  document.getElementById('teacher-announcement-read').addEventListener('click', function () {
    if (!current) return;
    var item = current;
    hideModal();
    postAction(endpoint(readBase, item.id)).finally(renderNext);
  });
  shell.addEventListener('click', function (event) {
    if (!event.target.closest('[data-announcement-close]')) return;
    if (!current) return;
    var item = current;
    hideModal();
    postAction(endpoint(dismissBase, item.id)).finally(renderNext);
  });
  document.getElementById('teacher-announcement-enable').addEventListener('click', function () {
    if (!('Notification' in window)) return;
    Notification.requestPermission().then(function (permission) {
      document.getElementById('teacher-announcement-enable').hidden = permission === 'granted';
      if (permission === 'granted' && current) showDeviceNotification(current);
    }).catch(function () {});
  });

  load();
  window.setInterval(load, 60000);
}());
