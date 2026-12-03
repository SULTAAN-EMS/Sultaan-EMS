(function () {
  'use strict';

  var page = document.querySelector('[data-tracking-url]');
  if (!page) return;

  var trackingUrl = page.dataset.trackingUrl;
  var busy = false;

  function findAnnouncement(id) {
    var cards = document.querySelectorAll('[data-announcement-id]');
    for (var i = 0; i < cards.length; i += 1) {
      if (String(cards[i].dataset.announcementId) === String(id)) return cards[i];
    }
    return null;
  }

  function updateMetrics(card, metrics) {
    Object.keys(metrics || {}).forEach(function (name) {
      var node = card.querySelector('[data-tracking-metric="' + name + '"] b');
      if (!node) return;
      node.textContent = name === 'avg_duration' && metrics[name] !== null ? String(metrics[name]) + 's' : String(metrics[name] === null ? '--' : metrics[name]);
    });
  }

  function updateRows(card, rows) {
    (rows || []).forEach(function (row) {
      var matches = card.querySelectorAll('tr[data-teacher-id]');
      var tableRow = null;
      for (var i = 0; i < matches.length; i += 1) {
        if (String(matches[i].dataset.teacherId) === String(row.teacher_id)) {
          tableRow = matches[i];
          break;
        }
      }
      if (!tableRow) return;
      var status = tableRow.querySelector('[data-delivery-field="status"] .tn-delivery-status');
      if (status) {
        status.className = 'tn-delivery-status tn-delivery-status--' + row.status_class;
        status.textContent = row.status;
      }
      ['shown_at', 'action_at', 'duration', 'visit_day'].forEach(function (field) {
        var cell = tableRow.querySelector('[data-delivery-field="' + field + '"]');
        if (cell) cell.textContent = row[field];
      });
    });
  }

  function refresh() {
    if (busy || document.visibilityState === 'hidden') return;
    busy = true;
    fetch(trackingUrl, {
      credentials: 'same-origin',
      cache: 'no-store',
      headers: { Accept: 'application/json', 'X-No-Loader': '1' },
    })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) {
        if (!data || !data.announcements) return;
        Object.keys(data.announcements).forEach(function (id) {
          var card = findAnnouncement(id);
          if (!card) return;
          var item = data.announcements[id];
          updateMetrics(card, item.metrics);
          updateRows(card, item.rows);
        });
      })
      .catch(function () {})
      .finally(function () { busy = false; });
  }

  refresh();
  window.setInterval(refresh, 4000);
  window.addEventListener('pageshow', refresh);
}());
