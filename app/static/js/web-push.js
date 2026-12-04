(function () {
  'use strict';

  var CONFIG_URL = '/notifications/push/config';
  var SUBSCRIBE_URL = '/notifications/push/subscribe';
  var cachedConfig = null;
  var cachedRegistration = null;

  function supported() {
    return 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
  }

  function config() {
    if (cachedConfig) return Promise.resolve(cachedConfig);
    return fetch(CONFIG_URL, { credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json', 'X-No-Loader': '1' } })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (value) { cachedConfig = value || {}; return cachedConfig; });
  }

  function registration() {
    if (cachedRegistration) return Promise.resolve(cachedRegistration);
    return navigator.serviceWorker.register('/notification-sw.js', { scope: '/', updateViaCache: 'none' })
      .then(function (value) {
        cachedRegistration = value;
        return value.update().catch(function () { return value; }).then(function () { return value; });
      });
  }

  function decodeKey(value) {
    var padding = '='.repeat((4 - (value.length % 4)) % 4);
    var raw = atob((value + padding).replace(/-/g, '+').replace(/_/g, '/'));
    var output = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i += 1) output[i] = raw.charCodeAt(i);
    return output;
  }

  function csrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.content || '';
  }

  function saveSubscription(subscription) {
    var json = subscription.toJSON();
    var portal = document.body?.dataset.notificationPortal || '';
    return fetch(SUBSCRIBE_URL, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': csrfToken(),
        'X-Requested-With': 'XMLHttpRequest',
      },
      body: JSON.stringify({ subscription: json, portal: portal }),
    }).then(function (response) { return response.ok ? response.json() : null; });
  }

  function ensureSubscription() {
    if (!supported() || Notification.permission !== 'granted') return Promise.resolve(null);
    return config().then(function (settings) {
      if (!settings.enabled || !settings.public_key) return null;
      return registration().then(function (worker) {
        return worker.pushManager.getSubscription().then(function (subscription) {
          if (!subscription) return worker.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: decodeKey(settings.public_key) });
          return subscription;
        }).then(function (subscription) {
          return subscription ? saveSubscription(subscription).then(function () { return subscription; }) : null;
        });
      });
    }).catch(function () { return null; });
  }

  function enable() {
    if (!supported()) return Promise.resolve({ ok: false, reason: 'unsupported' });
    return Notification.requestPermission().then(function (permission) {
      if (permission !== 'granted') return { ok: false, reason: 'permission_denied' };
      return ensureSubscription().then(function (subscription) { return { ok: !!subscription, subscription: subscription }; });
    }).catch(function () { return { ok: false, reason: 'failed' }; });
  }

  window.SultaanNotifications = {
    supported: supported,
    ensureSubscription: ensureSubscription,
    enable: enable,
  };
}());
