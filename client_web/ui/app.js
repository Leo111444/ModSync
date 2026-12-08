/* ModSync — лаунчер. Состояние живёт в Python, здесь отрисовка и ввод. */

'use strict';

const $  = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

// ── Состояние интерфейса ────────────────────────────────────────

const S = {
  lang: 'ru',
  translations: {},
  version: '',
  intervals: [10, 30, 60],
  config: {},
  server: {},
  launch: {},
  servers: [],
  serversLoaded: false,
  rows: [],
  modProgress: {},
  logLines: [],
  actions: {},
  gameRunning: false,
  p2p: { key: 'st_p2p_idle', level: '' },
  play: { step: 'idle' },
  progressPct: 0,
  sort: { key: 'status', dir: 1 },
  statusFilter: null,
  modsFilter: '',
  logFilter: '',
  page: 'home',
  gh: { state: 'checking' },
  localKeep: { entries: [], server_keep: [], manifest_known: false },
  tree: { open: new Set(), items: new Map(), filter: '', error: '' },
  ready: false,
};

const MAX_LOG_LINES = 2000;
const PLAY_RUNNING = ['checking', 'updating', 'starting_steam', 'launching', 'waiting_menu', 'connecting'];
const STATUS_ORDER = { rs_missing: 0, rs_outdated: 1, rs_extra: 2, rs_kept: 3, rs_local: 4, rs_ok: 5 };

const LOG_COLORS = {
  APP: '#8b949e', AUTH: '#cba6f7', UPnP: '#89b4fa', V2: '#a6e3a1', MS: '#89dceb',
  SCAN: '#f9e2af', AUTO: '#f9e2af', MOVE: '#fb923c', CFG: '#8b949e', INFO: '#8b949e',
  CHECK: '#89dceb', DIFF: '#89dceb', PING: '#89dceb', GAME: '#a6e3a1', VERIFY: '#f9e2af',
  PLAY: '#a5c8ff', LAUNCH: '#a5c8ff', SETUP: '#cba6f7', ERROR: '#f38ba8', WARN: '#fab387',
};

// ── Перевод ─────────────────────────────────────────────────────

function t(key, vars) {
  const table = S.translations[S.lang] || S.translations.en || {};
  let text = table[key];
  if (text === undefined) text = (S.translations.en || {})[key];
  if (text === undefined) return key;
  if (vars) {
    for (const [k, v] of Object.entries(vars)) text = text.split('{' + k + '}').join(String(v));
  }
  return text;
}

function applyTranslations() {
  $$('[data-i18n]').forEach((el) => { el.textContent = t(el.dataset.i18n); });
  $$('[data-i18n-ph]').forEach((el) => { el.placeholder = t(el.dataset.i18nPh); });
  document.documentElement.lang = S.lang;
  $('#sb-version').textContent = `ModSync Launcher v${S.version}`;
  $$('.lang-opt').forEach((b) => b.classList.toggle('active', b.dataset.lang === S.lang));
  renderGh();
  renderAll();
}

// ── Мост в Python ───────────────────────────────────────────────

function api() {
  return (window.pywebview && window.pywebview.api) || null;
}

async function call(method, ...args) {
  const a = api();
  if (!a || typeof a[method] !== 'function') {
    reportJsError(`api method missing: ${method}`);
    return null;
  }
  try {
    return await a[method](...args);
  } catch (e) {
    reportJsError(`api ${method}: ${e}`);
    return null;
  }
}

function reportJsError(text) {
  const a = api();
  if (a && typeof a.js_error === 'function') a.js_error(String(text)).catch(() => {});
}

window.addEventListener('error', (e) => reportJsError(`${e.message} @ ${e.filename}:${e.lineno}`));
window.addEventListener('unhandledrejection', (e) => reportJsError(`unhandled rejection: ${e.reason}`));

// ── События из Python ───────────────────────────────────────────

window.__ms_event = function (msg) {
  const { event, payload } = msg || {};
  const handler = EVENTS[event];
  if (!handler) return;
  try {
    handler(payload);
  } catch (e) {
    reportJsError(`event ${event}: ${e && e.stack ? e.stack : e}`);
  }
};

const EVENTS = {
  log: (p) => appendLog(p.ts, p.msg),

  status: (text) => {
    const el = $('#status-text');
    el.textContent = text;
    el.classList.toggle('error', text === 'error');
  },

  error: (msg) => showModal(t('dlg_error_title'), msg, [{ label: t('btn_ok'), primary: true }]),

  busy: (value) => {
    $('#mods-progress-row').classList.toggle('hidden', !value);
    if (!value) {
      $('#progress-fill').style.width = '0%';
      $('#progress-pct').textContent = '';
      $('#progress-speed').textContent = '';
      S.modProgress = {};
      renderRows();
    }
  },

  progress: (p) => {
    S.progressPct = p.pct;
    $('#progress-fill').style.width = p.pct + '%';
    $('#progress-pct').textContent = p.pct + '%';
    $('#progress-speed').textContent = p.speed >= 1
      ? p.speed.toFixed(1) + ' MB/s'
      : Math.round(p.speed * 1024) + ' KB/s';
    if (S.play.step === 'updating') renderPlay();
  },

  toast: (p) => showToast(p.title, p.message),

  rows: (rows) => {
    S.rows = rows || [];
    renderRows();
    renderTiles();
  },

  mod_progress: (mp) => {
    S.modProgress = mp || {};
    updateModProgress();
  },

  actions: (a) => {
    S.actions = a || {};
    S.gameRunning = !!S.actions.game_running;
    syncModsButtons();
    renderTiles();
    renderPlay();
  },

  p2p: (p) => {
    S.p2p = p || {};
    renderP2P();
  },

  servers: (list) => {
    S.servers = list || [];
    S.serversLoaded = true;
    renderServerSelect();
    if (W.open && W.step === 3) renderWizardServers();
  },

  server_info: (info) => {
    S.server = info || {};
    renderServer();
    renderSettingsServer();
    if (W.open) updateWizardButtons();
  },

  config: (patch) => {
    Object.assign(S.config, patch || {});
    renderSettings();
    if (W.open) syncWizardFromConfig();
  },

  game_status: (p) => {
    S.gameRunning = !!p.running;
    renderTiles();
    renderPlay();
  },

  github: (p) => {
    S.gh = p || {};
    renderGh();
  },

  local_keep: (p) => {
    S.localKeep = p || S.localKeep;
    renderLocalEntries();
    if (S.page === 'local') reloadTree();
  },

  play_state: (p) => {
    S.play = p || { step: 'idle' };
    if (S.play.step === 'eac_mismatch') {
      S.play = { step: 'idle' };
      askEacMismatch(p.server_eac);
    }
    if (S.play.step === 'cancelled') S.play = { step: 'idle' };
    renderPlay();
    if (S.play.step === 'done') {
      const marker = S.play;
      setTimeout(() => {
        if (S.play === marker) {
          S.play = { step: 'idle' };
          renderPlay();
        }
      }, 8000);
    }
  },
};

// ── Навигация ───────────────────────────────────────────────────

function showPage(name) {
  S.page = name;
  $$('.nav-item').forEach((b) => b.classList.toggle('active', b.dataset.page === name));
  $$('.page').forEach((p) => p.classList.toggle('hidden', p.id !== `page-${name}`));
  if (name === 'log') scrollLogToBottom();
  if (name === 'local') reloadTree();
}

// ── Главная ─────────────────────────────────────────────────────

function renderAll() {
  renderServer();
  renderTiles();
  renderP2P();
  renderPlay();
  renderSettings();
  renderRows();
  renderLocalEntries();
  renderTree();
  renderLog();
}

function renderGh() {
  const a = $('#gh-status');
  const g = S.gh || {};
  a.className = g.state === 'update' ? 'update' : (g.state === 'uptodate' ? 'uptodate' : '');
  if (g.state === 'update') a.textContent = t('gh_update', { v: g.version });
  else if (g.state === 'uptodate') a.textContent = t('gh_uptodate');
  else if (g.state === 'error') a.textContent = t('gh_error');
  else a.textContent = t('gh_checking');
}

function renderServer() {
  const s = S.server || {};
  const nameEl = $('#srv-name');
  nameEl.textContent = s.name || t('srv_not_selected');
  nameEl.classList.toggle('empty', !s.name);

  const online = $('#srv-online');
  if (s.online === true) {
    online.textContent = t('srv_online');
    online.className = 'badge ok';
  } else if (s.online === false) {
    online.textContent = t('srv_offline');
    online.className = 'badge bad';
  } else {
    online.textContent = t('srv_unknown');
    online.className = 'badge';
  }

  const eac = $('#srv-eac');
  if (s.eac === true) {
    eac.textContent = t('srv_eac_on');
    eac.className = 'badge info';
  } else if (s.eac === false) {
    eac.textContent = t('srv_eac_off');
    eac.className = 'badge';
  } else {
    eac.textContent = t('srv_eac_unknown');
    eac.className = 'badge';
  }

  $('#srv-password').className = 'badge warn' + (s.has_password === true ? '' : ' hidden');
  $('#srv-whitelist').className = 'badge info' + (s.whitelist === true ? '' : ' hidden');

  $('#srv-address').textContent = s.host ? `${s.host}:${s.game_port}` : '—';
  $('#srv-port-source').textContent = s.host ? t(`port_src_${s.port_source || 'default'}`) : '';
}

function modsStats() {
  const stats = { total: S.rows.length, ok: 0, update: 0, extra: 0 };
  S.rows.forEach((r) => {
    if (r.status === 'rs_ok' || r.status === 'rs_kept') stats.ok += 1;
    if (r.action === 'ra_update') stats.update += 1;
    if (r.action === 'ra_move') stats.extra += 1;
  });
  return stats;
}

function renderTiles() {
  const st = modsStats();
  const mods = $('#tile-mods');
  if (!st.total) {
    mods.textContent = t('mods_not_checked');
    mods.className = 'tile-value dim';
  } else if (st.update) {
    mods.textContent = t('mods_need_update', { n: st.update });
    mods.className = 'tile-value warn';
  } else {
    let text = t('mods_up_to_date', { n: st.ok });
    if (st.extra) text += ` · ${t('mods_extras', { n: st.extra })}`;
    mods.textContent = text;
    mods.className = 'tile-value ok';
  }

  const badge = $('#nav-mods-badge');
  badge.textContent = st.update ? String(st.update) : '';
  badge.classList.toggle('hidden', !st.update);

  const game = $('#tile-game');
  game.textContent = S.gameRunning ? t('game_running') : t('game_closed');
  game.className = 'tile-value ' + (S.gameRunning ? 'ok' : 'dim');
}

function p2pText(p) {
  switch (p.key) {
    case 'p2p_verifying': return t('p2p_verifying', { pct: p.pct });
    case 'p2p_downloading': return t('p2p_downloading', { pct: p.pct, peers: p.peers });
    case 'st_seed_ok': return t('st_seed_ok', { method: p.method, spd: p.spd, peers: p.peers, s: plural(p.peers) });
    case 'st_seed_ok_idle': return t('st_seed_ok_idle', { method: p.method });
    default: return t(p.key || 'st_p2p_idle');
  }
}

function plural(n) {
  if (S.lang !== 'ru') return n === 1 ? '' : 's';
  const m10 = n % 10;
  if (m10 >= 2 && m10 <= 4) return 'а';
  return m10 === 1 ? '' : 'ов';
}

function renderP2P() {
  const text = p2pText(S.p2p);
  const pill = $('#p2p-status');
  pill.textContent = text;
  pill.className = 'p2p-pill ' + (S.p2p.level || '');
  const tile = $('#tile-p2p');
  tile.textContent = text;
  tile.className = 'tile-value small ' + ({ ok: 'ok', warn: 'warn', off: 'dim' }[S.p2p.level] || 'dim');
}

function playStepText(p) {
  switch (p.step) {
    case 'checking': return t('play_checking');
    case 'updating': return t('play_updating', { pct: S.progressPct || 0 });
    case 'starting_steam': return t('play_starting_steam');
    case 'launching': return t('play_launching');
    case 'waiting_menu': return t('play_waiting_menu');
    case 'connecting': return t('play_connecting', { host: p.host || S.server.host, port: p.port || S.server.game_port });
    default: return '';
  }
}

function renderPlay() {
  const btn = $('#btn-play');
  const label = $('#play-label');
  const status = $('#play-status');
  const running = PLAY_RUNNING.includes(S.play.step);

  btn.classList.toggle('busy', running);
  btn.classList.toggle('connect', !running && S.gameRunning);
  btn.disabled = running;
  $('#btn-cancel-play').classList.toggle('hidden', !running);

  const showProgress = S.play.step === 'updating';
  $('#play-progress').classList.toggle('hidden', !showProgress);
  $('#play-progress-fill').style.width = (S.progressPct || 0) + '%';

  if (running) {
    label.textContent = playStepText(S.play);
    status.textContent = '';
    status.className = 'play-status';
    return;
  }

  label.textContent = S.gameRunning ? t('btn_connect') : t('btn_play');

  const step = S.play.step;
  if (step === 'error') {
    status.textContent = S.play.message || t('play_error');
    status.className = 'play-status error';
  } else if (step === 'menu_timeout') {
    status.textContent = t('play_menu_timeout');
    status.className = 'play-status warn';
  } else if (step === 'connect_unconfirmed') {
    status.textContent = t('play_connect_unconfirmed');
    status.className = 'play-status warn';
  } else if (step === 'done') {
    status.textContent = t('play_done');
    status.className = 'play-status ok';
  } else {
    status.textContent = S.gameRunning ? t('play_hint_running') : t('play_hint_idle');
    status.className = 'play-status';
  }
}

async function onPlayClick() {
  S.progressPct = 0;
  if (S.gameRunning) {
    await call('connect_to_server');
  } else {
    await call('play', false);
  }
}

async function askEacMismatch(serverEac) {
  const choice = await showModal(
    t('eac_title'),
    serverEac ? t('eac_server_on_text') : t('eac_server_off_text'),
    [
      { label: t('btn_cancel'), value: 'cancel' },
      { label: t('btn_play_anyway'), value: 'anyway' },
      { label: t('btn_eac_switch_play'), value: 'switch', primary: true },
    ]);
  if (choice === 'switch') {
    S.launch = (await call('set_launch_options', { eac: !!serverEac })) || S.launch;
    renderLaunchOptions();
    await call('play', false);
  } else if (choice === 'anyway') {
    await call('play', true);
  } else {
    renderPlay();
  }
}

// ── Моды ────────────────────────────────────────────────────────

function syncModsButtons() {
  const a = S.actions;
  $('#btn-check').disabled = !a.can_check;
  $('#btn-download').disabled = !a.can_download;
  $('#btn-fix').disabled = !a.can_fix;
  $('#btn-cancel').classList.toggle('hidden', !a.can_cancel);
}

function visibleRows() {
  let rows = S.rows.slice();
  if (S.statusFilter) rows = rows.filter((r) => r.status === S.statusFilter);
  if (S.modsFilter) rows = rows.filter((r) => r.id.toLowerCase().includes(S.modsFilter));
  const { key, dir } = S.sort;
  rows.sort((a, b) => {
    let av;
    let bv;
    if (key === 'status') {
      av = STATUS_ORDER[a.status] ?? 9;
      bv = STATUS_ORDER[b.status] ?? 9;
    } else {
      av = (a[key] || '').toLowerCase();
      bv = (b[key] || '').toLowerCase();
    }
    if (av < bv) return -dir;
    if (av > bv) return dir;
    return a.id.toLowerCase() < b.id.toLowerCase() ? -1 : 1;
  });
  return rows;
}

function shortHash(h) {
  if (!h) return '';
  if (h === 'extra' || h === 'local-differs') return h;
  return h.length > 12 ? h.slice(0, 12) + '…' : h;
}

function renderRows() {
  const body = $('#mods-body');
  const rows = visibleRows();
  body.textContent = '';
  const frag = document.createDocumentFragment();

  rows.forEach((r) => {
    const tr = document.createElement('tr');
    tr.dataset.mod = r.id;
    tr.title = t('tip_open_mod');

    const name = document.createElement('td');
    name.className = 'name';
    name.textContent = r.id;

    const status = document.createElement('td');
    const pill = document.createElement('span');
    pill.className = `status-pill ${r.status}`;
    pill.textContent = t(r.status);
    status.appendChild(pill);

    const action = document.createElement('td');
    action.className = 'action';
    if (r.action !== 'ra_none') action.textContent = t(r.action);
    else if (r.kept) action.textContent = t('ra_kept', { n: r.kept });

    const progress = document.createElement('td');
    progress.className = 'progress-cell';
    progress.dataset.progressFor = r.id;

    const sh = document.createElement('td');
    sh.className = 'hash';
    sh.textContent = shortHash(r.server_hash);

    const lh = document.createElement('td');
    lh.className = 'hash';
    lh.textContent = shortHash(r.local_hash);

    tr.append(name, status, action, progress, sh, lh);
    frag.appendChild(tr);
  });

  body.appendChild(frag);
  const empty = $('#mods-empty');
  empty.classList.toggle('hidden', rows.length > 0);
  empty.textContent = S.rows.length === 0 ? t('lbl_no_mods') : t('lbl_nothing_found');

  renderSummary();
  renderSortArrows();
  updateModProgress();
}

function updateModProgress() {
  $$('[data-progress-for]').forEach((td) => {
    const info = S.modProgress[td.dataset.progressFor];
    if (!info || !info.total) {
      td.textContent = '';
      return;
    }
    let bar = td.querySelector('.mod-progress');
    if (!bar) {
      td.textContent = '';
      bar = document.createElement('div');
      bar.className = 'mod-progress';
      bar.appendChild(document.createElement('i'));
      const label = document.createElement('span');
      label.className = 'mod-progress-label';
      td.append(bar, label);
    }
    bar.querySelector('i').style.width = info.pct + '%';
    td.querySelector('.mod-progress-label').textContent = info.pct + '%';
  });
}

function renderSummary() {
  const counts = { rs_missing: 0, rs_outdated: 0, rs_extra: 0, rs_kept: 0, rs_local: 0, rs_ok: 0 };
  S.rows.forEach((r) => { counts[r.status] = (counts[r.status] || 0) + 1; });
  const labels = {
    rs_ok: 'lbl_summary_ok', rs_outdated: 'lbl_summary_outdated',
    rs_missing: 'lbl_summary_missing', rs_extra: 'lbl_summary_extra',
    rs_kept: 'lbl_summary_kept', rs_local: 'lbl_summary_local',
  };
  const box = $('#summary');
  box.textContent = '';
  Object.entries(counts).forEach(([status, n]) => {
    if (!n) return;
    const chip = document.createElement('button');
    chip.className = `chip ${status}${S.statusFilter === status ? ' active' : ''}`;
    chip.dataset.status = status;
    const dot = document.createElement('span');
    dot.className = 'dot';
    const text = document.createElement('span');
    text.textContent = `${n} ${t(labels[status])}`;
    chip.append(dot, text);
    box.appendChild(chip);
  });
}

function renderSortArrows() {
  $$('th.sortable').forEach((th) => {
    const old = th.querySelector('.arrow');
    if (old) old.remove();
    if (th.dataset.sort === S.sort.key) {
      const a = document.createElement('span');
      a.className = 'arrow';
      a.textContent = S.sort.dir > 0 ? '▲' : '▼';
      th.appendChild(a);
    }
  });
}

// ── Мои изменения ───────────────────────────────────────────────

function svgIcon(id, cls) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  if (cls) svg.setAttribute('class', cls);
  const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  use.setAttribute('href', `#${id}`);
  svg.appendChild(use);
  return svg;
}

function mk(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function humanBytes(n) {
  const units = ['B', 'KB', 'MB', 'GB'];
  let x = Math.max(n || 0, 0);
  let i = 0;
  while (x >= 1024 && i < units.length - 1) { x /= 1024; i += 1; }
  return i === 0 ? `${x} ${units[i]}` : `${x.toFixed(1)} ${units[i]}`;
}

/** Что значит отметка для этой записи — одна строка под путём. */
function entryStatus(e) {
  if (e.on_server === null || e.on_server === undefined) return [t('entry_unknown'), 'dim'];
  if (!e.on_server) return [e.exists ? t('entry_own') : t('entry_gone'), e.exists ? 'own' : 'dim'];
  if (!e.exists) return [t('entry_missing'), 'dim'];
  if (e.differs > 0) return [`${t('entry_server')} · ${t('entry_differs', { n: e.differs })}`, 'warn'];
  return [`${t('entry_server')} · ${t('entry_same')}`, 'frozen'];
}

function renderLocalEntries() {
  const lk = S.localKeep || {};
  const entries = lk.entries || [];
  const box = $('#local-entries');
  box.textContent = '';
  entries.forEach((e) => {
    const row = mk('div', 'keep-row');
    row.appendChild(svgIcon(e.on_server ? 'i-lock' : 'i-folder', 'keep-icon' + (e.on_server ? ' server' : ' own')));
    const main = mk('div', 'keep-main');
    main.appendChild(mk('div', 'keep-path', e.rel));
    const [text, cls] = entryStatus(e);
    main.appendChild(mk('div', `keep-status ${cls}`, text));
    row.appendChild(main);

    const actions = mk('div', 'keep-actions');
    if (e.exists) {
      const open = mk('button', 'btn btn-sm btn-ghost', t('btn_open'));
      open.addEventListener('click', () => call('open_local_path', e.rel));
      actions.appendChild(open);
    }
    if (e.on_server) {
      const restore = mk('button', 'btn btn-sm btn-warn', t('btn_restore'));
      restore.addEventListener('click', () => restoreServerVersion(e.rel));
      actions.appendChild(restore);
    } else {
      const unmark = mk('button', 'btn btn-sm', t('btn_unmark'));
      unmark.addEventListener('click', () => setKeep(e.rel, false, false));
      actions.appendChild(unmark);
    }
    row.appendChild(actions);
    box.appendChild(row);
  });
  $('#local-empty').classList.toggle('hidden', entries.length > 0);
  $('#local-count').textContent = entries.length ? String(entries.length) : '';

  const sk = lk.server_keep || [];
  const note = $('#local-server-keep');
  note.classList.toggle('hidden', !sk.length);
  note.textContent = sk.length ? t('local_server_keep', { list: sk.join(', ') }) : '';

  const differs = entries.filter((e) => e.on_server && e.differs > 0).length;
  const badge = $('#nav-local-badge');
  badge.textContent = differs ? String(differs) : '';
  badge.classList.toggle('hidden', !differs);
}

async function loadTreeDir(rel) {
  const r = await call('local_tree', rel);
  if (!r) return;
  if (!rel) S.tree.error = r.error || '';
  S.tree.items.set(rel, r.items || []);
}

/** Перечитать корень и раскрытые папки: после отметки меняются флаги у потомков. */
async function reloadTree() {
  const open = Array.from(S.tree.open);
  S.tree.items = new Map();
  await loadTreeDir('');
  for (const rel of open) {
    await loadTreeDir(rel);
    if (!S.tree.items.get(rel)) S.tree.open.delete(rel);
  }
  renderTree();
}

async function toggleTreeDir(rel) {
  if (S.tree.open.has(rel)) {
    S.tree.open.delete(rel);
  } else {
    S.tree.open.add(rel);
    if (!S.tree.items.has(rel)) await loadTreeDir(rel);
  }
  renderTree();
}

function treeRow(item, depth) {
  const row = mk('div', 'tree-row' + (item.marked || item.inherited ? ' marked' : ''));
  row.style.paddingLeft = `${8 + depth * 18}px`;

  const chev = mk('button', 'tree-chev' + (item.is_dir ? '' : ' leaf'));
  if (item.is_dir) {
    chev.appendChild(svgIcon('i-chevron'));
    chev.classList.toggle('open', S.tree.open.has(item.rel));
    chev.addEventListener('click', () => toggleTreeDir(item.rel));
  }
  row.appendChild(chev);

  const cb = mk('input', 'tree-check');
  cb.type = 'checkbox';
  cb.checked = item.marked || item.inherited;
  cb.disabled = item.inherited;
  cb.title = item.inherited ? t('tip_inherited') : '';
  cb.addEventListener('change', () => {
    const on = cb.checked;
    cb.checked = !on; // вернём после ответа Python
    setKeep(item.rel, on, item.on_server === true);
  });
  row.appendChild(cb);

  row.appendChild(svgIcon(item.is_dir ? 'i-folder' : 'i-file', 'tree-icon'));
  const name = mk('span', 'tree-name', item.name);
  if (item.is_dir) {
    name.classList.add('dir');
    name.addEventListener('click', () => toggleTreeDir(item.rel));
  }
  row.appendChild(name);

  const tags = mk('span', 'tree-tags');
  if (depth === 0 && item.on_server === true) tags.appendChild(mk('span', 'tag server', t('badge_server')));
  if (depth === 0 && item.on_server === false) {
    // без отметки такой мод уедет в disabled_mods; с отметкой — свой мод игрока
    tags.appendChild(item.marked
      ? mk('span', 'tag own', t('badge_own'))
      : mk('span', 'tag extra', t('badge_not_server')));
  }
  if (item.server_keep) tags.appendChild(mk('span', 'tag skeep', t('badge_server_keep')));
  if ((item.marked || item.inherited) && item.on_server) tags.appendChild(mk('span', 'tag frozen', t('badge_frozen')));
  if (item.differs > 0) {
    const d = mk('span', 'tag differs', `≠ ${item.differs}`);
    d.title = t('tip_differs', { n: item.differs });
    tags.appendChild(d);
  }
  row.appendChild(tags);
  row.appendChild(mk('span', 'tree-size', item.is_dir ? '' : humanBytes(item.size)));
  return row;
}

function renderTree() {
  const box = $('#local-tree');
  if (!box) return;
  box.textContent = '';
  const frag = document.createDocumentFragment();
  const filter = S.tree.filter;
  const walk = (rel, depth) => {
    let items = S.tree.items.get(rel) || [];
    if (depth === 0 && filter) items = items.filter((i) => i.name.toLowerCase().includes(filter));
    items.forEach((item) => {
      frag.appendChild(treeRow(item, depth));
      if (item.is_dir && S.tree.open.has(item.rel)) walk(item.rel, depth + 1);
    });
  };
  walk('', 0);
  box.appendChild(frag);
  const empty = $('#local-tree-empty');
  const none = !(S.tree.items.get('') || []).length;
  empty.classList.toggle('hidden', !none);
  empty.textContent = S.tree.error === 'no_mods_dir' ? t('local_no_mods_dir') : t('lbl_no_mods');
}

async function setKeep(rel, on, onServer) {
  if (on && onServer) {
    const ok = await showModal(t('dlg_keep_server_title'), t('dlg_keep_server_text', { path: rel }), [
      { label: t('btn_cancel'), value: false },
      { label: t('btn_keep_anyway'), value: true, primary: true },
    ]);
    if (!ok) return;
  }
  const state = await call('set_local_keep', rel, on);
  if (state) S.localKeep = state;
  renderLocalEntries();
  await reloadTree();
}

async function restoreServerVersion(rel) {
  const ok = await showModal(t('dlg_restore_title'), t('dlg_restore_text', { path: rel }), [
    { label: t('btn_cancel'), value: false },
    { label: t('btn_restore'), value: true, primary: true },
  ]);
  if (!ok) return;
  const state = await call('restore_server_version', rel);
  if (state) S.localKeep = state;
  renderLocalEntries();
  await reloadTree();
}

// ── Лог ─────────────────────────────────────────────────────────

function appendLog(ts, msg) {
  S.logLines.push({ ts, msg });
  if (S.logLines.length > MAX_LOG_LINES) S.logLines.splice(0, S.logLines.length - MAX_LOG_LINES);
  if (!matchesLogFilter(msg)) return;
  const atBottom = isLogAtBottom();
  $('#log-view').appendChild(logLineEl(ts, msg));
  if (atBottom) scrollLogToBottom();
}

function logColor(msg) {
  const lower = msg.toLowerCase();
  if (lower.includes('error') || msg.includes('❌')) return LOG_COLORS.ERROR;
  if (lower.includes('warn') || msg.includes('⚠')) return LOG_COLORS.WARN;
  const m = msg.match(/^\[([A-Za-z0-9_-]+)\]/);
  if (m) {
    const key = Object.keys(LOG_COLORS).find((k) => k.toUpperCase() === m[1].toUpperCase());
    if (key) return LOG_COLORS[key];
  }
  return '#cdd6f4';
}

function logLineEl(ts, msg) {
  const line = document.createElement('span');
  line.className = 'log-line';
  const tsEl = document.createElement('span');
  tsEl.className = 'ts';
  tsEl.textContent = `[${ts}] `;
  const msgEl = document.createElement('span');
  msgEl.style.color = logColor(msg);
  msgEl.textContent = msg;
  line.append(tsEl, msgEl);
  return line;
}

function matchesLogFilter(msg) {
  return !S.logFilter || msg.toLowerCase().includes(S.logFilter);
}

function isLogAtBottom() {
  const el = $('#log-scroll');
  return el.scrollHeight - el.scrollTop - el.clientHeight < 40;
}

function scrollLogToBottom() {
  const el = $('#log-scroll');
  el.scrollTop = el.scrollHeight;
}

function renderLog() {
  const view = $('#log-view');
  view.textContent = '';
  const frag = document.createDocumentFragment();
  S.logLines.filter((l) => matchesLogFilter(l.msg)).forEach((l) => frag.appendChild(logLineEl(l.ts, l.msg)));
  view.appendChild(frag);
  scrollLogToBottom();
}

// ── Настройки ───────────────────────────────────────────────────

function setSwitch(sel, on) {
  $(sel).setAttribute('aria-checked', on ? 'true' : 'false');
}

function switchOn(sel) {
  return $(sel).getAttribute('aria-checked') === 'true';
}

function renderSettings() {
  const c = S.config;
  const steamid = $('#steamid-input');
  if (document.activeElement !== steamid) steamid.value = c.steamid || '';
  const hasSteam = !!(c.steamid || '').trim();
  steamid.readOnly = hasSteam;
  $('#btn-steam-login').disabled = hasSteam;

  $('#game-exe').value = c.game_exe || '';
  $('#mods-dir').value = c.mods_dir || '';
  if (document.activeElement !== $('#server-input')) $('#server-input').value = c.server_url || '';

  setSwitch('#sw-autocheck', c.auto_check_enabled);
  setSwitch('#sw-automode', c.auto_mode);
  setSwitch('#sw-share', c.p2p_share);

  const sel = $('#interval-select');
  if (!sel.options.length) {
    S.intervals.forEach((m) => {
      const opt = document.createElement('option');
      opt.value = String(m);
      opt.textContent = `${m} min`;
      sel.appendChild(opt);
    });
  }
  sel.value = String(c.check_interval_min || 30);

  setManualMode(!!c.manual_server);
  renderServerSelect();
  renderSettingsServer();
  renderLaunchOptions();
}

function renderServerSelect() {
  const sel = $('#server-select');
  const saved = S.config.server_url || '';
  sel.textContent = '';
  if (!S.servers.length) {
    const opt = document.createElement('option');
    opt.value = '';
    opt.textContent = t('wz_no_servers');
    sel.appendChild(opt);
    return;
  }
  S.servers.forEach((s) => {
    const opt = document.createElement('option');
    opt.value = s.url;
    opt.textContent = `${s.online ? '● ' : '○ '}${s.name}  [${s.host}:${s.port}]`;
    if (s.url === saved) opt.selected = true;
    sel.appendChild(opt);
  });
}

function renderSettingsServer() {
  const s = S.server || {};
  const input = $('#game-port-input');
  input.placeholder = t('ph_game_port', { port: s.port_source === 'master' ? s.game_port : 26900 });
  if (document.activeElement !== input) input.value = s.port_source === 'manual' ? String(s.game_port) : '';
}

function renderLaunchOptions() {
  const l = S.launch || {};
  setSwitch('#opt-eac', l.eac);
  setSwitch('#opt-skip-intro', l.skip_intro);
  setSwitch('#set-eac', l.eac);
  setSwitch('#set-skip-intro', l.skip_intro);
  setSwitch('#set-skip-news', l.skip_news);
  const extra = $('#set-extra-args');
  if (document.activeElement !== extra) extra.value = l.extra_args || '';
}

function setManualMode(manual) {
  $('#server-select').classList.toggle('hidden', manual);
  $('#btn-refresh-servers').classList.toggle('hidden', manual);
  $('#server-input').classList.toggle('hidden', !manual);
  $('#btn-ping').classList.toggle('hidden', !manual);
  $('#btn-manual').classList.toggle('on', manual);
}

async function setLaunch(patch) {
  const result = await call('set_launch_options', patch);
  if (result) S.launch = result;
  renderLaunchOptions();
}

async function setLang(lang) {
  S.lang = lang === 'en' ? 'en' : 'ru';
  await call('set_lang', S.lang);
  applyTranslations();
  if (W.open) renderWizard();
}

// ── Тосты и модальные окна ──────────────────────────────────────

function showToast(title, message, timeout = 8000) {
  const el = document.createElement('div');
  el.className = 'toast';
  const t1 = document.createElement('div');
  t1.className = 'toast-title';
  t1.textContent = title || 'ModSync';
  const t2 = document.createElement('div');
  t2.className = 'toast-msg';
  t2.textContent = message;
  el.append(t1, t2);
  el.addEventListener('click', () => dismissToast(el));
  $('#toasts').appendChild(el);
  setTimeout(() => dismissToast(el), timeout);
}

function dismissToast(el) {
  if (!el.isConnected || el.classList.contains('leaving')) return;
  el.classList.add('leaving');
  setTimeout(() => el.remove(), 200);
}

function showModal(title, body, buttons) {
  return new Promise((resolve) => {
    $('#modal-title').textContent = title;
    $('#modal-body').textContent = body;
    const actions = $('#modal-actions');
    actions.textContent = '';
    (buttons || [{ label: t('btn_close') }]).forEach((b) => {
      const btn = document.createElement('button');
      btn.className = 'btn' + (b.primary ? ' btn-accent' : '');
      btn.textContent = b.label;
      btn.addEventListener('click', () => {
        $('#modal').classList.add('hidden');
        resolve(b.value !== undefined ? b.value : true);
      });
      actions.appendChild(btn);
    });
    $('#modal').classList.remove('hidden');
  });
}

// ── Мастер первого запуска ──────────────────────────────────────

const W = {
  open: false,
  step: 1,
  total: 6,
  steamSkipped: false,
  detected: null,
};

function openWizard() {
  W.open = true;
  W.step = 1;
  W.steamSkipped = false;
  $('#wz-accept').checked = !!S.config.accepted_rules;
  $('#wizard').classList.remove('hidden');
  renderWizard();
}

function closeWizard() {
  W.open = false;
  $('#wizard').classList.add('hidden');
}

function renderWizard() {
  const dots = $('#wz-dots');
  dots.textContent = '';
  for (let i = 1; i <= W.total; i += 1) {
    const d = document.createElement('i');
    if (i < W.step) d.className = 'done';
    if (i === W.step) d.className = 'current';
    dots.appendChild(d);
  }
  $('#wz-step-label').textContent = t('wz_step', { n: W.step, total: W.total });
  $$('.wz-step').forEach((s) => s.classList.toggle('active', Number(s.dataset.step) === W.step));

  $$('[data-wz-lang]').forEach((b) => b.classList.toggle('on', b.dataset.wzLang === S.lang));
  $('#wz-rules').textContent = t('rules_text');

  $('#wz-back').classList.toggle('hidden', W.step === 1);
  $('#wz-next').textContent = W.step === W.total ? t('btn_finish') : t('btn_next');

  if (W.step === 2) renderWizardGame();
  if (W.step === 3) renderWizardServers();
  if (W.step === 4) renderWizardSteam();
  if (W.step === 5) renderWizardSync();
  if (W.step === 6) renderWizardSummary();
  updateWizardButtons();
}

function steamIdValid(value) {
  return /^7656119\d{10}$/.test((value || '').trim());
}

function updateWizardButtons() {
  let canNext = true;
  if (W.step === 1) canNext = $('#wz-accept').checked;
  if (W.step === 2) canNext = !!S.config.game_exe;
  if (W.step === 3) canNext = !!(S.config.server_url || '').trim();
  if (W.step === 4) canNext = steamIdValid(S.config.steamid);
  $('#wz-next').disabled = !canNext;

  const whitelist = S.server && S.server.whitelist === true;
  $('#wz-skip').classList.toggle('hidden', !(W.step === 4 && !whitelist && !steamIdValid(S.config.steamid)));
}

function syncWizardFromConfig() {
  if (W.step === 2) renderWizardGame();
  if (W.step === 4) renderWizardSteam();
  updateWizardButtons();
}

async function wizardEnterGame() {
  if (!S.config.game_exe) {
    const found = await call('auto_find_game');
    if (found && found.found) Object.assign(S.config, found);
  }
  renderWizardGame();
  updateWizardButtons();
}

function renderWizardGame() {
  const box = $('#wz-game-state');
  box.textContent = '';
  if (S.config.game_exe) {
    box.className = 'wz-result ok';
    const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    use.setAttribute('href', '#i-check');
    icon.appendChild(use);
    const text = document.createElement('div');
    const title = document.createElement('b');
    title.textContent = t('wz_game_found');
    const path = document.createElement('div');
    path.className = 'muted small';
    path.textContent = S.config.game_exe;
    text.append(title, path);
    box.append(icon, text);
  } else {
    box.className = 'wz-result warn';
    box.textContent = t('wz_game_not_found');
  }
}

function renderWizardServers() {
  const box = $('#wz-servers');
  box.textContent = '';
  const manual = $('#wz-manual-toggle').checked;
  box.classList.toggle('hidden', manual);
  $('#wz-manual-url').classList.toggle('hidden', !manual);

  if (!S.serversLoaded) {
    const p = document.createElement('p');
    p.className = 'muted';
    p.textContent = t('wz_loading_servers');
    box.appendChild(p);
    return;
  }
  if (!S.servers.length) {
    const p = document.createElement('p');
    p.className = 'muted';
    p.textContent = t('wz_no_servers');
    box.appendChild(p);
    return;
  }

  S.servers.forEach((s) => {
    const item = document.createElement('button');
    item.className = 'wz-server' + (s.url === S.config.server_url && !manual ? ' selected' : '');
    const dot = document.createElement('span');
    dot.className = 'srv-dot' + (s.online ? ' on' : '');
    const main = document.createElement('div');
    main.className = 'srv-main';
    const title = document.createElement('div');
    title.className = 'srv-title';
    title.textContent = s.name;
    const sub = document.createElement('div');
    sub.className = 'srv-sub';
    const parts = [`${s.host}`];
    if (s.eac === true) parts.push(t('srv_eac_on'));
    if (s.eac === false) parts.push(t('srv_eac_off'));
    if (s.has_password) parts.push(t('srv_password'));
    if (s.whitelist) parts.push(t('srv_whitelist'));
    sub.textContent = parts.join(' · ');
    main.append(title, sub);
    item.append(dot, main);
    item.addEventListener('click', async () => {
      S.config.server_url = s.url;
      S.config.manual_server = false;
      await call('set_manual_server', false);
      await call('set_server_url', s.url);
      renderWizardServers();
      updateWizardButtons();
    });
    box.appendChild(item);
  });
}

async function renderWizardSteam() {
  const input = $('#wz-steamid');
  if (document.activeElement !== input) input.value = S.config.steamid || '';
  $('#wz-whitelist-note').classList.toggle('hidden', !(S.server && S.server.whitelist === true));

  const found = $('#wz-steam-found');
  if (W.detected === null) {
    W.detected = (await call('detect_steam_account')) || { found: false };
  }
  const d = W.detected;
  found.textContent = '';
  if (d.found && d.steamid !== S.config.steamid) {
    found.className = 'wz-result';
    const text = document.createElement('div');
    text.style.flex = '1';
    const title = document.createElement('b');
    title.textContent = t('wz_steam_found', { name: d.name || d.steamid });
    const sid = document.createElement('div');
    sid.className = 'muted small';
    sid.textContent = d.steamid;
    text.append(title, sid);
    const use = document.createElement('button');
    use.className = 'btn btn-accent btn-sm';
    use.textContent = t('btn_use_account');
    use.addEventListener('click', async () => {
      S.config.steamid = d.steamid;
      await call('set_steamid', d.steamid);
      renderWizardSteam();
      updateWizardButtons();
    });
    found.append(text, use);
    found.classList.remove('hidden');
  } else {
    found.classList.add('hidden');
  }
  updateWizardButtons();
}

function renderWizardSync() {
  setSwitch('#wz-p2p', S.config.p2p_share !== false);
  setSwitch('#wz-autocheck', S.config.auto_check_enabled !== false);
  setSwitch('#wz-automode', !!S.config.auto_mode);
  const eac = S.server && S.server.eac !== null && S.server.eac !== undefined ? S.server.eac : S.launch.eac;
  setSwitch('#wz-eac', !!eac);
}

function renderWizardSummary() {
  const dl = $('#wz-summary');
  dl.textContent = '';
  const add = (label, value) => {
    const dt = document.createElement('dt');
    dt.textContent = label;
    const dd = document.createElement('dd');
    dd.textContent = value;
    dl.append(dt, dd);
  };
  add(t('wz_sum_game'), S.config.game_exe || t('wz_sum_none'));
  add(t('wz_sum_server'), S.server.name ? `${S.server.name} (${S.server.host}:${S.server.game_port})` : (S.config.server_url || t('wz_sum_none')));
  add(t('wz_sum_steam'), S.config.steamid || t('wz_sum_none'));
}

async function wizardSaveSync() {
  const p2p = switchOn('#wz-p2p');
  const autocheck = switchOn('#wz-autocheck');
  const automode = switchOn('#wz-automode');
  const eac = switchOn('#wz-eac');

  if (p2p !== (S.config.p2p_share !== false)) await call('set_share', p2p);
  await call('set_autocheck', autocheck, S.config.check_interval_min || 30);
  if (automode !== !!S.config.auto_mode) await call('set_auto_mode', automode);
  Object.assign(S.config, { p2p_share: p2p, auto_check_enabled: autocheck, auto_mode: automode });
  await setLaunch({ eac });
  renderSettings();
}

async function wizardNext() {
  if ($('#wz-next').disabled) return;
  if (W.step === 3 && $('#wz-manual-toggle').checked) {
    const url = $('#wz-manual-url').value.trim();
    await call('set_manual_server', true);
    await call('set_server_url', url);
    Object.assign(S.config, { server_url: url, manual_server: true });
  }
  if (W.step === 5) await wizardSaveSync();
  if (W.step === W.total) {
    S.config.setup_done = true;
    S.config.accepted_rules = true;
    closeWizard();
    renderSettings();
    await call('complete_setup');
    return;
  }
  W.step += 1;
  renderWizard();
  if (W.step === 2) wizardEnterGame();
}

function bindWizard() {
  $('#wz-accept').addEventListener('change', updateWizardButtons);
  $$('[data-wz-lang]').forEach((b) => b.addEventListener('click', () => setLang(b.dataset.wzLang)));
  $('#wz-next').addEventListener('click', wizardNext);
  $('#wz-back').addEventListener('click', () => {
    if (W.step > 1) {
      W.step -= 1;
      renderWizard();
    }
  });
  $('#wz-skip').addEventListener('click', () => {
    W.steamSkipped = true;
    W.step += 1;
    renderWizard();
  });
  $('#wz-exit').addEventListener('click', () => call('quit_app'));

  $('#wz-select-exe').addEventListener('click', async () => {
    const r = await call('select_game_exe');
    if (r && r.found) Object.assign(S.config, r);
    renderWizardGame();
    updateWizardButtons();
  });

  $('#wz-manual-toggle').addEventListener('change', async () => {
    const manual = $('#wz-manual-toggle').checked;
    // ручной режим включаем сразу: иначе пришедший список серверов подменит адрес
    S.config.manual_server = manual;
    await call('set_manual_server', manual);
    if (manual) {
      S.config.server_url = $('#wz-manual-url').value.trim();
    } else if (S.servers.length) {
      S.config.server_url = S.servers[0].url;
      await call('set_server_url', S.config.server_url);
    }
    renderWizardServers();
    updateWizardButtons();
  });

  $('#wz-manual-url').addEventListener('input', (e) => {
    S.config.server_url = e.target.value.trim();
    updateWizardButtons();
  });

  $('#wz-manual-url').addEventListener('change', (e) => call('set_server_url', e.target.value.trim()));

  $('#wz-steamid').addEventListener('input', async (e) => {
    const value = e.target.value.trim();
    S.config.steamid = value;
    if (steamIdValid(value) || !value) await call('set_steamid', value);
    updateWizardButtons();
  });

  $('#wz-steam-login').addEventListener('click', () => call('steam_login'));

  ['#wz-p2p', '#wz-autocheck', '#wz-automode', '#wz-eac'].forEach((sel) => {
    $(sel).addEventListener('click', (e) => {
      e.preventDefault();
      setSwitch(sel, !switchOn(sel));
    });
  });
}

// ── Обработчики ─────────────────────────────────────────────────

function bindEvents() {
  $$('.nav-item').forEach((b) => b.addEventListener('click', () => showPage(b.dataset.page)));

  // главная
  $('#btn-play').addEventListener('click', onPlayClick);
  $('#btn-cancel-play').addEventListener('click', () => call('cancel_play'));
  $('#btn-change-server').addEventListener('click', () => showPage('settings'));
  $('#opt-eac').addEventListener('click', (e) => { e.preventDefault(); setLaunch({ eac: !switchOn('#opt-eac') }); });
  $('#opt-skip-intro').addEventListener('click', (e) => { e.preventDefault(); setLaunch({ skip_intro: !switchOn('#opt-skip-intro') }); });

  // моды
  $('#btn-check').addEventListener('click', () => call('check_updates'));
  $('#btn-download').addEventListener('click', () => call('download'));
  $('#btn-cancel').addEventListener('click', () => call('cancel_update'));
  $('#btn-fix').addEventListener('click', () => call('fix_extras'));

  $('#mods-filter').addEventListener('input', (e) => {
    S.modsFilter = e.target.value.trim().toLowerCase();
    renderRows();
  });

  $('#summary').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip');
    if (!chip) return;
    S.statusFilter = S.statusFilter === chip.dataset.status ? null : chip.dataset.status;
    renderRows();
  });

  $$('th.sortable').forEach((th) => {
    th.addEventListener('click', () => {
      const key = th.dataset.sort;
      S.sort = S.sort.key === key ? { key, dir: -S.sort.dir } : { key, dir: 1 };
      renderRows();
    });
  });

  $('#local-filter').addEventListener('input', (e) => {
    S.tree.filter = e.target.value.trim().toLowerCase();
    renderTree();
  });

  $('#mods-body').addEventListener('dblclick', (e) => {
    const tr = e.target.closest('tr');
    if (tr && tr.dataset.mod) call('open_mod_folder', tr.dataset.mod);
  });

  // настройки: сервер
  $('#server-select').addEventListener('change', (e) => {
    S.config.server_url = e.target.value;
    call('set_server_url', e.target.value);
  });

  $('#server-input').addEventListener('change', (e) => {
    S.config.server_url = e.target.value.trim();
    call('set_server_url', S.config.server_url);
  });

  $('#btn-manual').addEventListener('click', () => {
    const manual = !$('#btn-manual').classList.contains('on');
    S.config.manual_server = manual;
    setManualMode(manual);
    call('set_manual_server', manual);
    if (manual && !$('#server-input').value.trim()) $('#server-input').value = $('#server-select').value || '';
  });

  $('#btn-refresh-servers').addEventListener('click', () => call('refresh_servers'));
  $('#btn-ping').addEventListener('click', () => call('ping'));

  $('#game-port-input').addEventListener('change', async (e) => {
    const value = e.target.value.replace(/\D/g, '');
    e.target.value = value;
    const info = await call('set_game_port', value);
    if (info) {
      S.server = info;
      renderServer();
      renderSettingsServer();
    }
  });

  // настройки: Steam
  $('#btn-steam-login').addEventListener('click', () => call('steam_login'));
  $('#btn-steam-change').addEventListener('click', () => call('steam_change_account'));
  $('#steamid-input').addEventListener('change', (e) => call('set_steamid', e.target.value.trim()));

  // настройки: игра
  $('#btn-find-game').addEventListener('click', async () => {
    const r = await call('select_game_exe');
    if (r && r.found) {
      Object.assign(S.config, r);
      renderSettings();
    }
  });

  $('#btn-browse-mods').addEventListener('click', async () => {
    const r = await call('select_mods_dir');
    if (r && r.found) {
      Object.assign(S.config, r);
      renderSettings();
    }
  });

  $('#btn-open-mods').addEventListener('click', () => call('open_mods_folder'));

  // настройки: запуск
  $('#set-eac').addEventListener('click', () => setLaunch({ eac: !switchOn('#set-eac') }));
  $('#set-skip-intro').addEventListener('click', () => setLaunch({ skip_intro: !switchOn('#set-skip-intro') }));
  $('#set-skip-news').addEventListener('click', () => setLaunch({ skip_news: !switchOn('#set-skip-news') }));
  $('#set-extra-args').addEventListener('change', (e) => setLaunch({ extra_args: e.target.value }));

  // настройки: синхронизация
  $('#sw-autocheck').addEventListener('click', () => {
    const on = !switchOn('#sw-autocheck');
    setSwitch('#sw-autocheck', on);
    S.config.auto_check_enabled = on;
    call('set_autocheck', on, parseInt($('#interval-select').value, 10));
  });

  $('#interval-select').addEventListener('change', () => {
    S.config.check_interval_min = parseInt($('#interval-select').value, 10);
    call('set_autocheck', switchOn('#sw-autocheck'), S.config.check_interval_min);
  });

  $('#sw-automode').addEventListener('click', () => {
    const on = !switchOn('#sw-automode');
    setSwitch('#sw-automode', on);
    S.config.auto_mode = on;
    call('set_auto_mode', on);
  });

  $('#sw-share').addEventListener('click', () => {
    const on = !switchOn('#sw-share');
    setSwitch('#sw-share', on);
    S.config.p2p_share = on;
    call('set_share', on);
    if (!on) EVENTS.p2p({ key: 'st_p2p_disabled', level: 'off' });
  });

  // настройки: прочее
  $$('.lang-opt').forEach((b) => b.addEventListener('click', () => setLang(b.dataset.lang)));
  $('#gh-status').addEventListener('click', (e) => {
    e.preventDefault();
    if (S.gh.state === 'update') call('open_url', 'https://github.com/Leo111444/ModSync/releases/latest');
  });
  $('#btn-rules').addEventListener('click', () => showModal(t('rules_title'), t('rules_text'), [{ label: t('btn_close'), primary: true }]));
  $('#btn-restart-setup').addEventListener('click', async () => {
    await call('restart_setup');
    S.config.setup_done = false;
    W.detected = null;
    openWizard();
  });

  // лог
  $('#log-filter').addEventListener('input', (e) => {
    S.logFilter = e.target.value.trim().toLowerCase();
    renderLog();
  });

  $('#btn-copy-log').addEventListener('click', async () => {
    const text = S.logLines.filter((l) => matchesLogFilter(l.msg)).map((l) => `[${l.ts}] ${l.msg}`).join('\n');
    try {
      await navigator.clipboard.writeText(text);
      showToast('ModSync', t('log_copied'), 2500);
    } catch (err) {
      reportJsError(`clipboard: ${err}`);
    }
  });

  $('#btn-clear-log').addEventListener('click', () => {
    S.logLines = [];
    renderLog();
    showToast('ModSync', t('log_cleared'), 2000);
  });

  // ссылки в боковом меню
  $$('.foot-links a[data-url]').forEach((a) => {
    a.addEventListener('click', (e) => {
      e.preventDefault();
      call('open_url', a.dataset.url);
    });
  });

  // модальное окно с одной кнопкой закрывается по Escape и клику по фону
  $('#modal').addEventListener('click', (e) => {
    if (e.target.id !== 'modal') return;
    const btns = $('#modal-actions').children;
    if (btns.length === 1) btns[0].click();
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !$('#modal').classList.contains('hidden')) {
      const btns = $('#modal-actions').children;
      if (btns.length === 1) btns[0].click();
    }
    if (e.key === 'F5') e.preventDefault();
  });

  bindWizard();
}

// ── Запуск ──────────────────────────────────────────────────────

async function boot() {
  if (S.ready) return;
  S.ready = true;

  const data = await call('get_bootstrap');
  if (!data) {
    reportJsError('bootstrap failed');
    return;
  }

  S.translations = data.translations || {};
  S.version = data.version || '';
  S.intervals = data.intervals || S.intervals;

  const st = data.state || {};
  S.lang = st.lang || 'ru';
  S.config = st.config || {};
  S.server = st.server || {};
  S.launch = st.launch || {};
  S.servers = st.servers || [];
  S.serversLoaded = S.servers.length > 0;
  S.rows = st.rows || [];
  S.localKeep = st.local_keep || S.localKeep;
  S.actions = st.actions || {};
  S.gameRunning = !!st.game_running;
  S.play = { step: st.play_step || 'idle' };
  S.p2p = S.config.p2p_share ? { key: 'st_p2p_idle', level: '' } : { key: 'st_p2p_disabled', level: 'off' };

  bindEvents();
  applyTranslations();
  syncModsButtons();

  if (!S.config.setup_done) openWizard();

  // фоновые задачи стартуют всегда: мастеру нужен список серверов
  await call('ui_ready');
}

window.addEventListener('pywebviewready', boot);
if (window.pywebview && window.pywebview.api) boot();
