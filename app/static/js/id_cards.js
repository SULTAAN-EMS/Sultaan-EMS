(() => {
  const yearSelect = document.getElementById('idcYear');
  const examSelect = document.getElementById('idcExam');
  const levelSelect = document.getElementById('idcLevel');
  const classChoices = document.getElementById('idcClassChoices');
  const classAllToggle = document.getElementById('idcClassAll');
  const classInputs = classChoices
    ? Array.from(classChoices.querySelectorAll('.idc-class-option'))
    : [];

  const filterExamOptions = () => {
    if (!yearSelect || !examSelect) return;
    const yearId = yearSelect.value;
    Array.from(examSelect.options).forEach((option) => {
      if (!option.value) return;
      const matchesYear = !yearId || option.dataset.yearId === yearId;
      option.hidden = !matchesYear;
      option.disabled = !matchesYear;
      if (!matchesYear && option.selected) examSelect.value = '';
    });
  };

  if (yearSelect && examSelect) {
    filterExamOptions();
    yearSelect.addEventListener('change', filterExamOptions);
    examSelect.addEventListener('change', () => {
      const option = examSelect.selectedOptions[0];
      if (option?.dataset.yearId && yearSelect.value !== option.dataset.yearId) {
        yearSelect.value = option.dataset.yearId;
        filterExamOptions();
      }
    });
  }

  const filterClassesByLevel = () => {
    if (!levelSelect || !classChoices) return;
    const level = levelSelect.value.trim();
    const yearId = yearSelect?.value || '';
    let hasMatchingClass = false;
    classInputs.forEach((input) => {
      const choice = input.closest('.idc-class-choice');
      if (!choice) return;
      const matchesLevel = !level || choice.dataset.level === level;
      const matchesYear = !yearId || choice.dataset.yearId === yearId;
      const isAvailable = matchesLevel && matchesYear;
      choice.hidden = !isAvailable;
      input.disabled = !isAvailable;
      hasMatchingClass = hasMatchingClass || isAvailable;
      if (!isAvailable) input.checked = false;
    });
    const hasSelectedClass = classInputs.some((input) => input.checked);
    if (classAllToggle) classAllToggle.checked = !hasSelectedClass;
    classChoices.dataset.filteredLevel = level;
    classChoices.dataset.hasMatchingClass = String(hasMatchingClass);
  };

  if (levelSelect && classChoices) {
    filterClassesByLevel();
    levelSelect.addEventListener('change', filterClassesByLevel);
    yearSelect?.addEventListener('change', filterClassesByLevel);
    classAllToggle?.addEventListener('change', () => {
      if (classAllToggle.checked) classInputs.forEach((input) => { input.checked = false; });
      filterClassesByLevel();
    });
    classInputs.forEach((input) => input.addEventListener('change', () => {
      if (input.checked && classAllToggle) classAllToggle.checked = false;
      filterClassesByLevel();
    }));
  }

  const ssnClassChoices = document.getElementById('idcSsnClassChoices');
  const ssnClassAllToggle = document.getElementById('idcSsnClassAll');
  const ssnClassInputs = ssnClassChoices
    ? Array.from(ssnClassChoices.querySelectorAll('.idc-ssn-class-option'))
    : [];
  if (ssnClassChoices && ssnClassAllToggle) {
    const syncSsnClasses = () => {
      const selected = ssnClassInputs.filter((input) => input.checked).length;
      ssnClassAllToggle.checked = selected === 0;
      ssnClassChoices.classList.toggle('has-selection', selected > 0);
    };
    ssnClassAllToggle.addEventListener('change', () => {
      if (ssnClassAllToggle.checked) ssnClassInputs.forEach((input) => { input.checked = false; });
      syncSsnClasses();
    });
    ssnClassInputs.forEach((input) => input.addEventListener('change', () => {
      if (input.checked) ssnClassAllToggle.checked = false;
      syncSsnClasses();
    }));
    syncSsnClasses();
  }

  const validityInput = document.getElementById('idcValidityMonths');
  const validitySummary = document.getElementById('idcValiditySummary');
  const validityMode = document.getElementById('idcValidityMode');
  const monthValidity = document.getElementById('idcMonthValidity');
  const rangeFields = document.getElementById('idcRangeFields');
  const validFromInput = document.getElementById('idcValidFrom');
  const validUntilInput = document.getElementById('idcValidUntil');
  const updateValidityMode = () => {
    const isRange = validityMode?.value === 'range';
    if (monthValidity) monthValidity.hidden = isRange;
    if (rangeFields) rangeFields.hidden = !isRange;
    if (validityInput) {
      validityInput.disabled = isRange;
      validityInput.required = !isRange;
    }
    [validFromInput, validUntilInput].forEach((input) => {
      if (!input) return;
      input.disabled = !isRange;
      input.required = isRange;
    });
    if (validUntilInput) {
      validUntilInput.min = isRange && validFromInput?.value ? validFromInput.value : '';
      validUntilInput.setCustomValidity(
        isRange && validFromInput?.value && validUntilInput.value && validUntilInput.value <= validFromInput.value
          ? 'Waqtiga dhammaadku waa inuu ka dambeeyaa waqtiga bilowga.'
          : ''
      );
    }
    if (validitySummary) {
      if (isRange && validFromInput?.value && validUntilInput?.value) {
        validitySummary.textContent = `${validFromInput.value.replace('T', ' ')} ilaa ${validUntilInput.value.replace('T', ' ')} EAT`;
      } else if (!isRange && validityInput?.value) {
        validitySummary.textContent = `${validityInput.value} bilood`;
      }
    }
  };
  validityMode?.addEventListener('change', updateValidityMode);
  [validFromInput, validUntilInput].forEach((input) => input?.addEventListener('input', updateValidityMode));
  updateValidityMode();
  if (validityInput) {
    const stepButtons = Array.from(document.querySelectorAll('[data-month-step]'));
    const presetButtons = Array.from(document.querySelectorAll('[data-validity-preset]'));
    const updateValidityControls = () => {
      const value = Number(validityInput.value);
      const valid = Number.isInteger(value) && value >= 1 && value <= 120;
      stepButtons.forEach((button) => {
        const step = Number(button.dataset.monthStep);
        button.disabled = !valid || (step < 0 && value <= 1) || (step > 0 && value >= 120);
      });
      presetButtons.forEach((button) => {
        button.setAttribute('aria-pressed', String(valid && value === Number(button.dataset.validityPreset)));
      });
      if (validitySummary && valid) validitySummary.textContent = `${value} bilood`;
    };

    stepButtons.forEach((button) => button.addEventListener('click', () => {
      const current = Number(validityInput.value) || 1;
      const step = Number(button.dataset.monthStep);
      validityInput.value = String(Math.max(1, Math.min(120, current + step)));
      validityInput.dispatchEvent(new Event('input', { bubbles: true }));
    }));
    presetButtons.forEach((button) => button.addEventListener('click', () => {
      validityInput.value = button.dataset.validityPreset;
      validityInput.dispatchEvent(new Event('input', { bubbles: true }));
    }));
    validityInput.addEventListener('input', updateValidityControls);
    updateValidityControls();
  }

  const form = document.getElementById('idcBulkForm');
  const selectAll = document.getElementById('idcSelectAll');
  const selectedCount = document.getElementById('idcSelectedCount');
  if (!form || !selectAll || !selectedCount) return;

  const checkboxes = Array.from(form.querySelectorAll('input[name="student_ids"]'));
  const updateSelectedCount = () => {
    const selected = checkboxes.filter((checkbox) => checkbox.checked).length;
    selectedCount.textContent = `${selected} la xushay`;
    selectAll.checked = checkboxes.length > 0 && selected === checkboxes.length;
    selectAll.indeterminate = selected > 0 && selected < checkboxes.length;
  };

  selectAll.addEventListener('change', () => {
    checkboxes.forEach((checkbox) => { checkbox.checked = selectAll.checked; });
    updateSelectedCount();
  });
  checkboxes.forEach((checkbox) => checkbox.addEventListener('change', updateSelectedCount));
  updateSelectedCount();
})();
