(function () {
  "use strict";

  const picker = document.getElementById("central-recipient-picker");
  if (!picker) return;

  const form = picker.closest("form");
  const audience = form && form.querySelector('[name="audience"]');
  const portal = form && form.querySelector('[name="portal_scope"]');
  const targetRole = document.getElementById("central-target-role");
  const roleField = form && form.querySelector("[data-role-field]");
  const recipientRole = document.getElementById("central-recipient-role");
  const search = document.getElementById("central-recipient-search");
  const studentFilters = document.getElementById("central-student-filters");
  const levelSelect = document.getElementById("central-recipient-level");
  const classSelect = document.getElementById("central-recipient-class");
  const results = document.getElementById("central-recipient-results");
  const selected = document.getElementById("central-selected-recipients");
  const payload = document.getElementById("central-recipient-payload");
  let chosen = [];
  let timer = null;
  let requestToken = 0;
  let initialStudentLevel = "";
  let initialStudentClass = "";

  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>'"]/g, function (char) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" }[char];
    });
  }

  function isSelected(id) {
    return chosen.some(function (item) { return String(item.id) === String(id); });
  }

  function recipientStyle(type) {
    return {
      teacher: { tone: "teacher", icon: "fa-chalkboard-user" },
      student: { tone: "student", icon: "fa-user-graduate" },
      invigilator: { tone: "invigilator", icon: "fa-shield-halved" },
      user: { tone: "admin", icon: "fa-user-gear" },
    }[type] || { tone: "default", icon: "fa-user" };
  }

  function photoUrl(path) {
    const value = String(path || "").trim();
    if (!value) return "";
    if (/^(https?:|data:|\/static\/)/i.test(value)) return value;
    if (value.indexOf("/uploads/") === 0) return "/static" + value;
    if (value.indexOf("uploads/") === 0) return "/static/" + value;
    return "/static/uploads/" + value.replace(/^\/+/, "");
  }

  function avatarMarkup(item, compact) {
    const style = recipientStyle(item.type);
    const photo = photoUrl(item.photo_path);
    const initials = String(item.label || "?").trim().split(/\s+/).slice(0, 2).map(function (word) { return word.charAt(0); }).join("").toUpperCase() || "?";
    const fallback = '<span class="central-avatar__fallback"><i class="fa-solid ' + style.icon + '" aria-hidden="true"></i><b>' + escapeHtml(initials) + '</b></span>';
    const image = photo ? '<img data-recipient-photo src="' + escapeHtml(photo) + '" alt="" loading="lazy">' : "";
    return '<span class="central-avatar central-avatar--' + style.tone + (compact ? ' central-avatar--compact' : '') + '">' + image + fallback + '</span>';
  }

  function hydrateAvatars(root) {
    root.querySelectorAll("img[data-recipient-photo]").forEach(function (image) {
      image.addEventListener("error", function () {
        image.remove();
      }, { once: true });
    });
  }

  function syncPayload() {
    payload.value = JSON.stringify(chosen.map(function (item) {
      return { type: item.type, id: String(item.id) };
    }));
  }

  function renderChosen() {
    selected.innerHTML = "";
    chosen.forEach(function (item) {
      const chip = document.createElement("span");
      chip.className = "central-recipient-chip";
      chip.innerHTML = avatarMarkup(item, true) + "<span><b>" + escapeHtml(item.label) + "</b><small>" + escapeHtml(item.meta || "") + "</small></span>";
      const remove = document.createElement("button");
      remove.type = "button";
      remove.setAttribute("aria-label", "Ka saar " + item.label);
      remove.innerHTML = "<i class=\"fa-solid fa-xmark\" aria-hidden=\"true\"></i>";
      remove.addEventListener("click", function () {
        chosen = chosen.filter(function (entry) { return String(entry.id) !== String(item.id); });
        renderChosen();
        syncPayload();
        renderResults();
      });
      chip.appendChild(remove);
      selected.appendChild(chip);
    });
    hydrateAvatars(selected);
    syncPayload();
  }

  function renderResults(items) {
    results.innerHTML = "";
    if (!items || !items.length) {
      results.innerHTML = '<div class="central-recipient-empty">Diiwaan rasmi ah lama helin. Magac ama ID kale ku raadi.</div>';
      return;
    }
    items.forEach(function (item) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "central-recipient-result" + (isSelected(item.id) ? " is-selected" : "");
      button.dataset.recipientType = recipientStyle(item.type).tone;
      button.setAttribute("role", "option");
      button.setAttribute("aria-selected", isSelected(item.id) ? "true" : "false");
      button.innerHTML = avatarMarkup(item, false) + "<span class=\"central-recipient-copy\"><b>" + escapeHtml(item.label) + "</b><small>" + escapeHtml(item.meta || "") + "</small></span><span class=\"central-recipient-action\"><i class=\"fa-solid " + (isSelected(item.id) ? "fa-check" : "fa-plus") + "\" aria-hidden=\"true\"></i></span>";
      button.addEventListener("click", function () {
        if (isSelected(item.id)) {
          chosen = chosen.filter(function (entry) { return String(entry.id) !== String(item.id); });
        } else {
          chosen.push(item);
        }
        renderChosen();
        renderResults(items);
      });
      results.appendChild(button);
    });
    hydrateAvatars(results);
  }

  function loadRecipients() {
    if (picker.classList.contains("is-hidden")) return;
    const role = recipientRole.value;
    const q = search.value.trim();
    if (role === "student" && !classSelect.value) {
      results.innerHTML = '<div class="central-recipient-empty">Dooro heerka iyo fasalka si liiska ardayda rasmiga ah loo soo bandhigo.</div>';
      return;
    }
    const token = ++requestToken;
    results.innerHTML = '<div class="central-recipient-empty">Diiwaannada rasmiga ah ayaa la raadinayaa...</div>';
    const params = new URLSearchParams({ role: role, q: q });
    if (role === "student") {
      if (levelSelect.value) params.set("level_id", levelSelect.value);
      if (classSelect.value) params.set("class_id", classSelect.value);
    }
    fetch("/admin/notifications/recipients?" + params.toString(), {
      credentials: "same-origin",
      headers: { Accept: "application/json" }
    }).then(function (response) {
      if (!response.ok) throw new Error("recipient-search-failed");
      return response.json();
    }).then(function (data) {
      if (token === requestToken) renderResults(data.recipients || []);
    }).catch(function () {
      if (token === requestToken) results.innerHTML = '<div class="central-recipient-empty">Raadinta xogta rasmiga ah way fashilantay. Mar kale isku day.</div>';
    });
  }

  function scheduleSearch() {
    window.clearTimeout(timer);
    timer = window.setTimeout(loadRecipients, 240);
  }

  function rolesForPortal() {
    const value = portal ? portal.value : "all";
    if (value === "all") return ["teacher", "student", "invigilator", "admin"];
    return ["teacher", "student", "invigilator", "admin"].indexOf(value) >= 0 ? [value] : [];
  }

  function filterRoleOptions() {
    const allowed = rolesForPortal();
    [recipientRole, targetRole].forEach(function (select) {
      if (!select) return;
      Array.from(select.options).forEach(function (option) {
        if (!option.value) {
          option.hidden = false;
          return;
        }
        option.hidden = allowed.indexOf(option.value) < 0;
      });
      if (select.value && allowed.indexOf(select.value) < 0) select.value = allowed[0] || "";
      select.disabled = !allowed.length;
    });
    return allowed;
  }

  function loadStudentOptions() {
    if (!levelSelect || !classSelect) return;
    const params = new URLSearchParams({ role: "student" });
    if (levelSelect.value) params.set("level_id", levelSelect.value);
    if (classSelect.value) params.set("class_id", classSelect.value);
    classSelect.disabled = !levelSelect.value;
    if (!levelSelect.value) {
      classSelect.innerHTML = '<option value="">Marka hore dooro heerka</option>';
      results.innerHTML = '<div class="central-recipient-empty">Dooro heerka iyo fasalka si liiska ardayda rasmiga ah loo soo bandhigo.</div>';
    }
    fetch("/admin/notifications/recipient-options?" + params.toString(), {
      credentials: "same-origin",
      headers: { Accept: "application/json" }
    }).then(function (response) {
      if (!response.ok) throw new Error("recipient-options-failed");
      return response.json();
    }).then(function (data) {
      if (!levelSelect.value) {
        levelSelect.innerHTML = '<option value="">Dooro heerka</option>' + (data.levels || []).map(function (item) {
          return '<option value="' + escapeHtml(item.id) + '">' + escapeHtml(item.label) + '</option>';
        }).join("");
        if (initialStudentLevel && (data.levels || []).some(function (item) { return String(item.id) === String(initialStudentLevel); })) {
          levelSelect.value = initialStudentLevel;
          initialStudentLevel = "";
          loadStudentOptions();
        }
        return;
      }
      const currentClass = classSelect.value;
      classSelect.innerHTML = '<option value="">Dooro fasalka</option>' + (data.classes || []).map(function (item) {
        return '<option value="' + escapeHtml(item.id) + '">' + escapeHtml(item.label) + '</option>';
      }).join("");
      classSelect.disabled = !(data.classes || []).length;
      if (currentClass && data.classes.some(function (item) { return String(item.id) === String(currentClass); })) {
        classSelect.value = currentClass;
      }
      if (initialStudentClass && (data.classes || []).some(function (item) { return String(item.id) === String(initialStudentClass); })) {
        classSelect.value = initialStudentClass;
        initialStudentClass = "";
        loadRecipients();
      }
    }).catch(function () {
      results.innerHTML = '<div class="central-recipient-empty">Heerarka iyo fasallada lama soo qaadi karin. Mar kale isku day.</div>';
    });
  }

  function setRole(role, clearChosen) {
    if (!role) return;
    if (clearChosen && chosen.length) chosen = [];
    recipientRole.value = role;
    targetRole.value = role;
    if (studentFilters) studentFilters.classList.toggle("is-hidden", role !== "student");
    if (role === "student") loadStudentOptions();
    renderChosen();
    scheduleSearch();
  }

  function updateVisibility() {
    const mode = audience ? audience.value : "all";
    const shouldPick = mode === "selected";
    const allowed = filterRoleOptions();
    picker.classList.toggle("is-hidden", !shouldPick);
    if (roleField) roleField.classList.toggle("is-hidden", mode !== "role");
    if (shouldPick && !allowed.length) {
      results.innerHTML = '<div class="central-recipient-empty">Portal-kan la doortay ma laha diiwaan qofeed oo lagu xusho. Dooro Dhammaan portals-ka ama doorasho kale.</div>';
      picker.classList.remove("is-hidden");
      return;
    }
    if (mode === "role") {
      const portalRole = portal && ["teacher", "student", "invigilator", "admin"].indexOf(portal.value) >= 0 ? portal.value : "";
      if (portalRole) targetRole.value = portalRole;
    }
    if (shouldPick) {
      if (recipientRole.value === "student") {
        if (studentFilters) studentFilters.classList.remove("is-hidden");
        loadStudentOptions();
      } else if (studentFilters) {
        studentFilters.classList.add("is-hidden");
      }
      loadRecipients();
    }
  }

  if (audience) audience.addEventListener("change", updateVisibility);
  if (portal) portal.addEventListener("change", function () {
    const previousRole = recipientRole ? recipientRole.value : "";
    filterRoleOptions();
    const portalRole = ["teacher", "student", "invigilator", "admin"].indexOf(portal.value) >= 0 ? portal.value : "";
    if (portalRole) setRole(portalRole, chosen.length > 0 && previousRole !== portalRole);
    updateVisibility();
  });
  if (recipientRole) recipientRole.addEventListener("change", function () { setRole(recipientRole.value, true); });
  if (search) search.addEventListener("input", scheduleSearch);
  if (levelSelect) levelSelect.addEventListener("change", function () {
    chosen = [];
    classSelect.value = "";
    renderChosen();
    loadStudentOptions();
    loadRecipients();
  });
  if (classSelect) classSelect.addEventListener("change", function () {
    chosen = [];
    renderChosen();
    loadRecipients();
  });

  let initial = [];
  try { initial = JSON.parse(picker.dataset.initialRecipients || "[]"); } catch (error) { initial = []; }
  if (initial.length) {
    const firstRole = initial[0].role || "teacher";
    recipientRole.value = firstRole;
    targetRole.value = firstRole;
    if (firstRole === "student" && studentFilters) {
      studentFilters.classList.remove("is-hidden");
      initialStudentLevel = initial[0].level_id ? String(initial[0].level_id) : "";
      initialStudentClass = initial[0].class_id ? String(initial[0].class_id) : "";
    }
    chosen = initial.map(function (item) {
      return { type: item.type, id: String(item.id), label: item.label || ("ID " + item.id), meta: item.meta || "" };
    });
    renderChosen();
  }
  updateVisibility();
})();

(function () {
  "use strict";

  const modal = document.getElementById("central-delete-modal");
  if (!modal) return;
  const cancel = modal.querySelector(".central-confirm-cancel");
  const confirm = modal.querySelector(".central-confirm-submit");
  const title = modal.querySelector(".central-confirm-title");
  let pendingForm = null;

  function closeModal() {
    modal.hidden = true;
    pendingForm = null;
    title.textContent = "";
  }

  document.querySelectorAll("[data-delete-notification]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      pendingForm = form;
      title.textContent = form.dataset.deleteNotification || "";
      modal.hidden = false;
      cancel.focus();
    });
  });

  cancel.addEventListener("click", closeModal);
  confirm.addEventListener("click", function () {
    if (!pendingForm) return;
    confirm.disabled = true;
    confirm.textContent = "Waa la tirtirayaa...";
    pendingForm.submit();
  });
  modal.addEventListener("click", function (event) {
    if (event.target === modal) closeModal();
  });
  document.addEventListener("keydown", function (event) {
    if (!modal.hidden && event.key === "Escape") closeModal();
  });
})();
