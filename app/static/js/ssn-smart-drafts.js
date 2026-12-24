(function () {
  "use strict";

  var STORAGE_PREFIX = "ssn-smart-draft:";
  var EXCLUDED_TYPES = { hidden: true, password: true, file: true, submit: true, button: true, reset: true };

  function storageKey(form, explicitKey) {
    return STORAGE_PREFIX + (explicitKey || form.dataset.ssnDraftKey || "form");
  }

  function canUseStorage() {
    try {
      var key = STORAGE_PREFIX + "probe";
      localStorage.setItem(key, "1");
      localStorage.removeItem(key);
      return true;
    } catch (error) {
      return false;
    }
  }

  function fields(form) {
    return Array.from(form.elements || []).filter(function (field) {
      if (!field.name || EXCLUDED_TYPES[field.type]) return false;
      if (field.name === "csrf_token") return false;
      return field.tagName === "INPUT" || field.tagName === "SELECT" || field.tagName === "TEXTAREA";
    });
  }

  function read(form) {
    var data = {};
    fields(form).forEach(function (field) {
      if (field.type === "checkbox" || field.type === "radio") data[field.name] = field.checked;
      else data[field.name] = field.value;
    });
    return data;
  }

  function hasUsefulDraft(data) {
    return Object.keys(data || {}).some(function (key) {
      return key !== "savedAt" && data[key] !== "" && data[key] !== false && data[key] !== null && data[key] !== undefined;
    });
  }

  function noticeFor(form) {
    var scope = form.closest ? form.closest("[data-ssn-draft-scope]") : null;
    return scope ? scope.querySelector("[data-ssn-draft-notice]") : null;
  }

  function save(form, explicitKey) {
    if (!canUseStorage()) return;
    try {
      var data = read(form);
      data.savedAt = Date.now();
      localStorage.setItem(storageKey(form, explicitKey), JSON.stringify(data));
    } catch (error) {
      // Storage is optional; the form must continue working if it is blocked.
    }
  }

  function load(form, explicitKey) {
    if (!canUseStorage()) return false;
    var data;
    try {
      data = JSON.parse(localStorage.getItem(storageKey(form, explicitKey)) || "null");
    } catch (error) {
      data = null;
    }
    if (!data || !hasUsefulDraft(data)) return false;
    var restored = false;
    fields(form).forEach(function (field) {
      if (!(field.name in data) || field.value) return;
      if (field.type === "checkbox" || field.type === "radio") field.checked = Boolean(data[field.name]);
      else field.value = data[field.name] == null ? "" : data[field.name];
      field.dispatchEvent(new Event(field.tagName === "SELECT" ? "change" : "input", { bubbles: true }));
      restored = restored || Boolean(field.value || field.checked);
    });
    var notice = noticeFor(form);
    if (notice && restored) notice.hidden = false;
    return restored;
  }

  function clear(form, explicitKey) {
    try { localStorage.removeItem(storageKey(form, explicitKey)); } catch (error) {}
    var notice = noticeFor(form);
    if (notice) notice.hidden = true;
  }

  function bind(form, explicitKey) {
    if (!form || !canUseStorage()) return { restored: false, clear: function () {} };
    var key = explicitKey || form.dataset.ssnDraftKey;
    var restored = load(form, key);
    fields(form).forEach(function (field) {
      field.addEventListener("input", function () { save(form, key); });
      field.addEventListener("change", function () { save(form, key); });
    });
    return { restored: restored, clear: function () { clear(form, key); } };
  }

  window.ssnSmartDrafts = { bind: bind, save: save, load: load, clear: clear };

  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("form[data-ssn-draft-key]").forEach(function (form) {
      bind(form);
    });
  });
}());
