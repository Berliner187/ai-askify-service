/* Борт: мягкая навигация, шторки, действия без перезагрузки. Только textContent/innerHTML из своих шаблонов. */
(() => {
  'use strict';
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const live = $('#live'), sheet = $('#sheet'), panel = $('[data-form-root]', sheet), toastEl = $('#toast');
  const csrf = () => $('meta[name=csrf]').content;
  let colState = null, toastTimer = null;

  async function request(url, { method = 'GET', body = null, fragment = false } = {}) {
    const headers = { 'X-Requested-With': 'XMLHttpRequest' };
    if (method !== 'GET') headers['X-CSRFToken'] = csrf();
    if (fragment) headers['X-Fragment'] = '1';
    return fetch(url, { method, body, headers, credentials: 'same-origin' });
  }
  const isJSON = (res) => (res.headers.get('content-type') || '').includes('json');

  /* ── toast ── */
  function toast(text, { undo = null, error = false, warn = false } = {}) {
    clearTimeout(toastTimer);
    $('[data-toast-text]', toastEl).textContent = text;
    const btn = $('[data-toast-undo]', toastEl);
    btn.hidden = !undo;
    btn._undo = undo;
    toastEl.classList.toggle('is-error', error);
    toastEl.classList.toggle('is-warn', warn);
    toastEl.hidden = false;
    toastTimer = setTimeout(() => (toastEl.hidden = true), warn ? 5200 : undo ? 5000 : 2600);
  }
  $('[data-toast-undo]', toastEl).addEventListener('click', async (e) => {
    const u = e.currentTarget._undo;
    toastEl.hidden = true;
    if (!u) return;
    const res = await request(u.url, { method: 'POST', body: new URLSearchParams(u.data) });
    if (res.ok) refresh(); else toast('Не удалось отменить', { error: true });
  });

  /* ── подгрузка страниц без перезагрузки ── */
  function setActive(path) {
    const key = path === '/tracker/' ? 'today' : path.startsWith('/tracker/m/') ? 'month'
      : path.startsWith('/tracker/y/') ? 'year'
      : path.startsWith('/tracker/backlog') ? 'backlog'
      : path.startsWith('/tracker/projects') || path.startsWith('/tracker/p/') ? 'projects'
      : path.startsWith('/tracker/archive') ? 'archive'
      : path.startsWith('/tracker/settings') ? 'settings' : '';
    $$('[data-nav]').forEach((a) => a.classList.toggle('on', a.dataset.nav.split(' ').includes(key)));
  }
  function syncQuick() {
    const ctx = $('[data-ctx]', live);
    $$('[data-quick] input').forEach((i) => {
      if (!i.dataset.base) i.dataset.base = i.placeholder;
      i.placeholder = (ctx && ctx.dataset.quickLabel && i.closest('.side')) ? ctx.dataset.quickLabel : i.dataset.base;
    });
  }
  function applyState() {
    syncQuick();
    const cols = $('[data-cols]', live);
    if (cols) {
      const a = colState || ($('[data-col=doing] .task', cols) ? 'doing' : 'todo');
      cols.dataset.active = a;
      $$('[data-col-tab]').forEach((b) => b.classList.toggle('on', b.dataset.colTab === a));
    }
  }
  async function load(url, { push = false } = {}) {
    live.classList.add('is-loading');
    try {
      const res = await request(url, { fragment: true });
      if (res.redirected || !res.ok) { location.href = url; return; }
      live.innerHTML = await res.text();
      if (push) { history.pushState({}, '', url); window.scrollTo(0, 0); }
      setActive(new URL(url, location.origin).pathname);
      applyState();
    } catch (_) { location.href = url; } finally { live.classList.remove('is-loading'); }
  }
  const refresh = () => load(location.pathname + location.search);
  window.addEventListener('popstate', () => load(location.pathname + location.search));

  /* ── шторка ── */
  /* Модальная шторка по WCAG: фокус внутрь при открытии, Tab не уходит за шторку, Esc закрывает,
     при закрытии фокус возвращается на элемент, который открыл шторку. */
  let opener = null;
  const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]):not([type=hidden]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
  function closeSheet() {
    if (sheet.hidden) return;
    sheet.hidden = true; panel.innerHTML = ''; document.body.style.overflow = '';
    if (opener && document.contains(opener)) opener.focus();
    opener = null;
  }
  function trapFocus(e) {
    if (e.key !== 'Tab' || sheet.hidden) return;
    const items = $$(FOCUSABLE, panel).filter((el) => el.offsetParent !== null);
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }
  async function openSheet(url, from = document.activeElement) {
    const res = await request(url);
    if (!res.ok) { toast('Не получилось открыть', { error: true }); return; }
    opener = from;
    panel.innerHTML = await res.text();
    sheet.hidden = false; document.body.style.overflow = 'hidden';
    syncSheet();
    const f = $('[autofocus]', panel) || $(FOCUSABLE, panel); if (f) f.focus();
  }
  function syncSheet() {
    const st = $('input[name=status]:checked', panel), w = $('[data-wait-fields]', panel);
    if (w) w.hidden = !(st && st.value === 'waiting');
    const p = $('select[name=project]', panel), d = $('select[name=direction]', panel);
    if (p && d) {
      [...d.options].forEach((o) => { const ok = !o.value || o.dataset.project === p.value; o.hidden = !ok; o.disabled = !ok; });
      if (d.selectedOptions[0] && d.selectedOptions[0].disabled) d.value = '';
      d.closest('label').hidden = ![...d.options].some((o) => o.value && !o.disabled);
    }
  }
  function newTaskUrl(base) {
    const ctx = $('[data-ctx]', live), p = new URLSearchParams();
    if (ctx && ctx.dataset.plan) p.set('plan', ctx.dataset.plan);
    if (ctx && ctx.dataset.project) p.set('project', ctx.dataset.project);
    if (ctx && ctx.dataset.direction) p.set('direction', ctx.dataset.direction);
    return p.toString() ? `${base}?${p}` : base;
  }

  /* ── результат действия ── */
  function done(j, { closeAfter = true } = {}) {
    if (!j.ok) { toast(j.error || 'Ошибка', { error: true }); return false; }
    if (closeAfter && !sheet.hidden) closeSheet();
    if (j.status === 'done' && navigator.vibrate) navigator.vibrate(12);
    if (j.msg) toast(j.msg, { undo: j.undo || null, warn: !!j.warn });
    refresh();
    return true;
  }
  async function post(url, data) {
    const res = await request(url, { method: 'POST', body: data instanceof FormData ? data : new URLSearchParams(data || {}) });
    if (res.status === 404) { location.reload(); return { ok: false, error: 'Нет доступа' }; }
    return isJSON(res) ? res.json() : { ok: false, error: 'Ошибка сервера' };
  }

  /* ── клики ── */
  document.addEventListener('click', async (e) => {
    const t = e.target;
    const soft = t.closest('a[data-soft]');
    if (soft && !e.metaKey && !e.ctrlKey && !e.shiftKey && e.button === 0) {
      e.preventDefault(); load(soft.getAttribute('href'), { push: true }); return;
    }
    if (t.closest('[data-close]')) { closeSheet(); return; }

    const nt = t.closest('[data-new-task]');
    if (nt) { openSheet(newTaskUrl(nt.dataset.sheetUrl), nt); return; }

    const check = t.closest('[data-check]');
    if (check) {
      const card = check.closest('.task');
      if (card.classList.contains('is-pending')) return;
      card.classList.add('is-pending');
      const j = await post(card.dataset.statusUrl, { status: 'next' });
      if (!done(j)) card.classList.remove('is-pending');
      return;
    }
    const act = t.closest('[data-post]');
    if (act) {
      if (act.dataset.confirm && !confirm(act.dataset.confirm)) return;
      const j = await post(act.dataset.post, Object.fromEntries(new URLSearchParams(act.dataset.fields || '')));
      done(j); return;
    }
    const open = t.closest('[data-sheet-url]');
    if (open) { openSheet(open.dataset.sheetUrl, open); return; }

    const tab = t.closest('[data-col-tab]');
    if (tab) { colState = tab.dataset.colTab; applyState(); return; }

    const flt = t.closest('[data-filter]');
    if (flt) {
      $$('[data-filter]').forEach((b) => b.classList.toggle('on', b === flt));
      $$('[data-project]', live).forEach((g) => (g.hidden = flt.dataset.filter !== 'all' && g.dataset.project !== flt.dataset.filter));
      return;
    }
    const chip = t.closest('[data-date]');
    if (chip) {
      const input = $('input[type=date]', chip.parentElement);
      if (chip.dataset.date === '') input.value = '';
      else {
        const d = new Date(document.body.dataset.today + 'T00:00:00');
        d.setDate(d.getDate() + Number(chip.dataset.date));
        input.value = [d.getFullYear(), String(d.getMonth() + 1).padStart(2, '0'), String(d.getDate()).padStart(2, '0')].join('-');
      }
      $$('[data-date]', chip.parentElement).forEach((b) => b.classList.toggle('on', b === chip));
    }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !sheet.hidden) closeSheet();
    trapFocus(e);
    // N — новая задача (не в полях ввода, не с модификаторами)
    if ((e.key === 'n' || e.key === 'т') && !e.metaKey && !e.ctrlKey && !e.altKey && sheet.hidden
        && !/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) {
      const b = $('[data-new-task]'); if (b) { e.preventDefault(); openSheet(newTaskUrl(b.dataset.sheetUrl), b); }
    }
    // Q — курсор в быстрый ввод
    if ((e.key === 'q' || e.key === 'й') && !e.metaKey && !e.ctrlKey && !e.altKey && sheet.hidden
        && !/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) {
      const i = $$('[data-quick] input').find((x) => x.offsetParent !== null); if (i) { e.preventDefault(); i.focus(); }
    }
  });

  /* ── формы ── */
  document.addEventListener('submit', async (e) => {
    const form = e.target.closest('form[data-ajax]');
    if (!form) return;
    e.preventDefault();
    const btn = $('[type=submit]', form); if (btn) btn.disabled = true;
    try {
      const res = await request(form.action, { method: 'POST', body: new FormData(form) });
      if (isJSON(res)) {
        const j = await res.json();
        if (form.hasAttribute('data-silent')) { if (!j.ok) toast(j.error || 'Ошибка', { error: true }); return; }
        done(j);
      } else if (res.status === 404) { location.reload(); }
      else { form.closest('[data-form-root]').innerHTML = await res.text(); syncSheet(); const f = $('.err', panel); if (f) f.scrollIntoView({ block: 'center' }); }
    } catch (_) { toast('Нет связи', { error: true }); }
    finally { if (btn) btn.disabled = false; }
  });
  document.addEventListener('change', (e) => {
    if (e.target.matches('[data-autosave]')) e.target.form.requestSubmit();
    if (e.target.matches('input[name=status], select[name=project]') && panel.contains(e.target)) syncSheet();
  });

  /* ── быстрый ввод в бэклог: Enter — и задача записана ── */
  document.addEventListener('submit', async (e) => {
    const form = e.target.closest('form[data-quick]');
    if (!form) return;
    e.preventDefault();
    const input = $('input[name=title]', form), title = input.value.trim();
    if (!title) return;
    const data = { title };
    const ctx = $('[data-ctx]', live);
    if (ctx && ctx.dataset.project) data.project = ctx.dataset.project;
    if (ctx && ctx.dataset.direction) data.direction = ctx.dataset.direction;
    input.disabled = true;
    try {
      const j = await post(form.dataset.url, data);
      if (j.ok) input.value = '';
      done(j);
    } catch (_) { toast('Нет связи', { error: true }); }
    finally { input.disabled = false; input.focus(); }
  });

  setActive(location.pathname);
  applyState();
})();
