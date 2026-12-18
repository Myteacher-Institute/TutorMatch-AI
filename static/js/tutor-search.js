/* Tutor list page: custom dropdowns, live filtering and search suggestions. */
(function () {
  const form = document.querySelector('.tutor-toolbar');
  const results = document.getElementById('tutor-results');
  if (!form || !results) return;

  const search = form.querySelector('input[name="q"]');
  const suggestBox = document.getElementById('tutor-suggestions');

  /* ---------- Custom dropdowns (the real <select> stays in the form) ---------- */
  const dropdowns = [];

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  function enhance(select) {
    const wrap = el('div', 'mtc-select');
    const button = el('button', 'mtc-select-button');
    button.type = 'button';
    button.setAttribute('aria-haspopup', 'listbox');
    button.setAttribute('aria-expanded', 'false');

    const icon = el('i', `fa-solid ${select.dataset.icon}`);
    const label = el('span', 'mtc-select-label');
    button.append(icon, label, el('i', 'fa-solid fa-chevron-down mtc-select-caret'));

    const panel = el('div', 'mtc-select-panel');
    panel.hidden = true;
    const list = el('ul');
    list.setAttribute('role', 'listbox');
    let filter = null;
    if (select.options.length > 8) {
      filter = el('input', 'mtc-select-filter');
      filter.type = 'text';
      filter.placeholder = 'Type to find...';
      filter.setAttribute('aria-label', 'Find an option');
      panel.append(filter);
    }
    panel.append(list);

    const items = Array.from(select.options).map((option) => {
      const item = el('li', '', option.textContent.trim());
      item.tabIndex = -1;
      item.setAttribute('role', 'option');
      item.title = option.textContent.trim();
      item.addEventListener('click', () => {
        select.value = option.value;
        sync();
        close();
        button.focus();
        select.dispatchEvent(new Event('change', { bubbles: true }));
      });
      list.append(item);
      return item;
    });

    function sync() {
      label.textContent = select.options[select.selectedIndex].textContent.trim();
      items.forEach((item, i) => item.setAttribute('aria-selected', i === select.selectedIndex));
    }
    function close() {
      panel.hidden = true;
      button.setAttribute('aria-expanded', 'false');
    }
    function open() {
      dropdowns.forEach((other) => other.close());
      panel.hidden = false;
      button.setAttribute('aria-expanded', 'true');
      if (filter) {
        filter.value = '';
        items.forEach((item) => { item.hidden = false; });
        filter.focus();
      } else {
        items[select.selectedIndex].focus();
      }
    }

    button.addEventListener('click', () => (panel.hidden ? open() : close()));
    button.addEventListener('keydown', (event) => {
      if (event.key === 'ArrowDown') { event.preventDefault(); open(); }
    });
    panel.addEventListener('keydown', (event) => {
      const shown = items.filter((item) => !item.hidden);
      const at = shown.indexOf(document.activeElement);
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        const next = at + (event.key === 'ArrowDown' ? 1 : -1);
        if (shown.length) shown[(next + shown.length) % shown.length].focus();
      } else if (event.key === 'Enter') {
        event.preventDefault();
        const target = at >= 0 ? shown[at] : shown[0];
        if (target) target.click();
      } else if (event.key === 'Escape') {
        close();
        button.focus();
      }
    });
    if (filter) {
      filter.addEventListener('input', () => {
        const wanted = filter.value.trim().toLowerCase();
        items.forEach((item) => { item.hidden = !item.textContent.toLowerCase().includes(wanted); });
      });
    }

    wrap.append(button, panel);
    button.setAttribute('aria-label', select.getAttribute('aria-label'));
    select.hidden = true;
    select.after(wrap);
    sync();
    dropdowns.push({ wrap, close });
  }

  form.querySelectorAll('select').forEach(enhance);
  document.addEventListener('click', (event) => {
    dropdowns.forEach((d) => { if (!d.wrap.contains(event.target)) d.close(); });
    if (!event.target.closest('.tutor-toolbar-search')) hideSuggestions();
  });

  /* ---------- Live results ---------- */
  let resultsRequest = null;
  let resultsTimer = null;

  function currentParams() {
    const params = new URLSearchParams(new FormData(form));
    Array.from(params.entries()).forEach(([key, value]) => {
      if (!value || (key === 'sort' && value === 'recommended')) params.delete(key);
    });
    return params;
  }

  function markActiveChip() {
    const subject = form.elements.subject.value;
    document.querySelectorAll('.tutor-category-chips a').forEach((chip) => {
      chip.classList.toggle('is-active', (chip.dataset.subject || '') === subject);
    });
  }

  async function updateResults() {
    const params = currentParams().toString();
    const url = params ? `${location.pathname}?${params}` : location.pathname;
    if (resultsRequest) resultsRequest.abort();
    resultsRequest = new AbortController();
    results.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(url, {
        headers: { 'X-Requested-With': 'XMLHttpRequest' },
        signal: resultsRequest.signal,
      });
      if (!response.ok) return;
      results.innerHTML = await response.text();
      history.replaceState(null, '', url);
      markActiveChip();
      results.removeAttribute('aria-busy');
    } catch (error) {
      if (error.name !== 'AbortError') results.removeAttribute('aria-busy');
    }
  }

  function scheduleResults() {
    clearTimeout(resultsTimer);
    resultsTimer = setTimeout(updateResults, 250);
  }

  form.addEventListener('change', (event) => {
    if (event.target.tagName === 'SELECT') updateResults();
  });
  form.elements.max_rate.addEventListener('input', scheduleResults);
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    hideSuggestions();
    updateResults();
  });

  /* ---------- Suggestions ---------- */
  const ICONS = { tutor: 'fa-user', subject: 'fa-book-open', location: 'fa-location-dot' };
  let suggestRequest = null;
  let suggestTimer = null;
  let active = -1;

  function hideSuggestions() {
    clearTimeout(suggestTimer);
    if (suggestRequest) suggestRequest.abort();
    suggestBox.hidden = true;
    search.setAttribute('aria-expanded', 'false');
    active = -1;
  }

  function choose(suggestion) {
    if (suggestion.url) {
      location.href = suggestion.url;
      return;
    }
    search.value = suggestion.label;
    hideSuggestions();
    updateResults();
  }

  function showSuggestions(list) {
    suggestBox.replaceChildren(...list.map((suggestion) => {
      const item = el('li');
      item.setAttribute('role', 'option');
      item.append(
        el('i', `fa-solid ${ICONS[suggestion.type]}`),
        el('span', '', suggestion.label),
        el('small', '', suggestion.type),
      );
      item.addEventListener('click', () => choose(suggestion));
      item.suggestion = suggestion;
      return item;
    }));
    active = -1;
    suggestBox.hidden = !list.length;
    search.setAttribute('aria-expanded', String(!!list.length));
  }

  async function loadSuggestions() {
    if (suggestRequest) suggestRequest.abort();
    const text = search.value.trim();
    if (text.length < 2) { suggestBox.hidden = true; return; }
    suggestRequest = new AbortController();
    try {
      const response = await fetch(`${search.dataset.suggestUrl}?q=${encodeURIComponent(text)}`, {
        signal: suggestRequest.signal,
      });
      if (response.ok) showSuggestions((await response.json()).suggestions);
    } catch (error) {
      if (error.name !== 'AbortError') hideSuggestions();
    }
  }

  search.addEventListener('input', () => {
    scheduleResults();
    clearTimeout(suggestTimer);
    suggestTimer = setTimeout(loadSuggestions, 200);
  });
  search.addEventListener('keydown', (event) => {
    const items = Array.from(suggestBox.children);
    if (event.key === 'Escape') { hideSuggestions(); return; }
    if (suggestBox.hidden || !items.length) return;
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      active = event.key === 'ArrowDown'
        ? (active + 1) % items.length
        : (active <= 0 ? items.length - 1 : active - 1);
      items.forEach((item, i) => item.setAttribute('aria-selected', i === active));
    } else if (event.key === 'Enter' && active >= 0) {
      event.preventDefault();
      choose(items[active].suggestion);
    }
  });
})();
