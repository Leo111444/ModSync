/* ModSync Server — логика интерфейса. Состояние в Python, здесь отрисовка и ввод. */

'use strict';

const $  = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const S = {
  lang: 'ru',
  translations: {},
  version: '',
  settings: {},
  status: { running: false },
  build: {},
  ms: { state: 'off' },
  upnp: { state: 'off' },
  mods: { rows: [], total: 0, selected: 0 },
  pendingTracked: null,   // Set выбранных модов, пока не нажато «Применить»
  clients: [],
  whitelist: { steamids: [], count: 0, updated_at: 0 },
  blacklist: [],
  gh: { state: 'checking' },
  logLines: [],
  modsSort: { key: 'id', dir: 1 },
  filters: { mods: '', clients: '', wl: '', log: '' },
  hideTracker: true,
  scanning: false,
  page: 'dash',
  seg: 'clients',
  modsSeg: 'tracked',
  keepTree: { open: new Set(), items: new Map(), filter: '' },
  ready: false,
};

const MAX_LOG_LINES = 3000;
const ONLINE_WINDOW_SEC = 10 * 60;

const LOG_COLORS = {
  APP: '#8b949e', AUTH: '#cba6f7', UPNP: '#89b4fa', AUTOSTART: '#89b4fa', PORT: '#89b4fa',
  V2: '#a6e3a1', TRACKER: '#5c6680', MS: '#89dceb', SCAN: '#f9e2af', WATCH: '#f9e2af',
  SERVER: '#89b4fa', HTTP: '#7f8aa3', MODS: '#f9e2af', BAN: '#f38ba8', ERROR: '#f38ba8', WARN: '#fab387', JS: '#f38ba8',
};

// ── Перевод ─────────────────────────────────────────────────────

function t(key, vars) {
  const table = S.translations[S.lang] || S.translations.ru || {};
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
  $$('[data-copy]').forEach((el) => { el.title = t('tip_copy_address'); });
  document.documentElement.lang = S.lang;
  $('#sb-version').textContent = `ModSync Server v${S.version}`;
  $$('.lang-opt').forEach((b) => b.classList.toggle('active', b.dataset.lang === S.lang));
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

async function callResult(method, ...args) {
  const r = await call(method, ...args);
  if (r && r.ok === false && r.error) showToast(r.error);
  return r;
}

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
  error: (msg) => showModal(t('dlg_error_title'), msg, [{ label: 'OK', primary: true }]),
  toast: (p) => showToast(p.message || ''),

  settings: (s) => {
    S.settings = s || {};
    renderSettings();
    renderDashboard();
    renderKeepEntries();
  },

  status: (s) => {
    S.status = s || {};
    renderStatus();
    renderSettings();
  },

  build: (b) => {
    S.build = b || {};
    renderBuild();
  },

  publish_progress: (pct) => {
    S.build.progress = pct;
    renderBuild();
  },

  ms: (m) => {
    S.ms = m || { state: 'off' };
    renderMs();
  },

  upnp: (u) => {
    S.upnp = u || { state: 'off' };
    renderUpnp();
  },

  scanning: (on) => {
    S.scanning = !!on;
    $('#btn-scan').disabled = S.scanning;
  },

  mods: (m) => {
    S.mods = m || { rows: [] };
    S.pendingTracked = null;
    renderMods();
    renderDashboard();
    if (S.page === 'mods' && S.modsSeg === 'keep') reloadKeepTree();
  },

  clients: (rows) => {
    S.clients = rows || [];
    renderClients();
    renderDashboard();
  },

  whitelist: (w) => {
    S.whitelist = w || { steamids: [] };
    renderWhitelist();
  },

  blacklist: (rows) => {
    S.blacklist = rows || [];
    renderBlacklist();
    renderClients();
  },

  gh: (g) => {
    S.gh = g || {};
    renderGh();
  },
};

// ── Навигация ───────────────────────────────────────────────────

function showPage(name) {
  S.page = name;
  $$('.nav-item').forEach((b) => b.classList.toggle('active', b.dataset.page === name));
  $$('.page').forEach((p) => p.classList.toggle('hidden', p.id !== `page-${name}`));
  if (name === 'log') scrollLogToBottom();
  if (name === 'mods' && S.modsSeg === 'keep') reloadKeepTree();
}

function showSeg(name) {
  S.seg = name;
  $$('#page-players .seg').forEach((b) => b.classList.toggle('active', b.dataset.seg === name));
  $$('#page-players .seg-panel').forEach((p) => p.classList.toggle('hidden', p.id !== `seg-${name}`));
}

function showModsSeg(name) {
  S.modsSeg = name;
  $$('#mods-seg .seg').forEach((b) => b.classList.toggle('active', b.dataset.mseg === name));
  $$('.mseg-panel').forEach((p) => p.classList.toggle('hidden', p.id !== `mseg-${name}`));
  if (name === 'keep') reloadKeepTree();
}

// ── Общие помощники ─────────────────────────────────────────────

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function setSwitch(sel, on) {
  $(sel).setAttribute('aria-checked', on ? 'true' : 'false');
}

function switchOn(sel) {
  return $(sel).getAttribute('aria-checked') === 'true';
}

function fmtTime(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function fmtAgo(ts) {
  if (!ts) return '—';
  const diff = Math.floor(Date.now() / 1000) - ts;
  if (diff < 60) return t('ago_now');
  if (diff < 3600) return t('ago_min', { n: Math.floor(diff / 60) });
  if (diff < 86400) return t('ago_hour', { n: Math.floor(diff / 3600) });
  return fmtTime(ts);
}

function humanBytes(n) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let x = Math.max(n || 0, 0);
  let i = 0;
  while (x >= 1024 && i < units.length - 1) { x /= 1024; i += 1; }
  return i === 0 ? `${x} ${units[i]}` : `${x.toFixed(i > 2 ? 2 : 1)} ${units[i]}`;
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    showToast(t('toast_copied', { text }));
  } catch (e) {
    reportJsError(`clipboard: ${e}`);
  }
}

// ── Отрисовка: обзор ────────────────────────────────────────────

function renderAll() {
  renderStatus();
  renderBuild();
  renderMs();
  renderUpnp();
  renderGh();
  renderDashboard();
  renderSettings();
  renderMods();
  renderKeepEntries();
  renderKeepTree();
  renderClients();
  renderWhitelist();
  renderBlacklist();
  renderLog();
}

function renderStatus() {
  const s = S.status;
  const running = !!s.running;
  $('#hero-dot').classList.toggle('on', running);
  $('#hero-title').textContent = running ? t('status_running') : t('status_stopped');

  const ext = $('#hero-addr-ext');
  ext.classList.toggle('hidden', !(running && s.external));
  ext.querySelector('code').textContent = s.external || '';
  const lan = $('#hero-addr-lan');
  lan.classList.toggle('hidden', !(running && s.lan));
  lan.querySelector('code').textContent = s.lan || '';
  $('#hero-ports').textContent = running ? t('lbl_ports', { http: s.port, p2p: s.torrent_port }) : t('hint_stopped');

  const btn = $('#btn-power');
  btn.classList.toggle('stop', running);
  $('#power-label').textContent = running ? t('btn_stop') : t('btn_start');

  const side = $('#side-status');
  side.classList.toggle('on', running);
  side.querySelector('span').textContent = running ? t('status_running') : t('status_stopped');

  $('#set-port').disabled = running;
  $('#set-auto-port').disabled = running;
  $('#set-autostart').disabled = running;
  $('#port-locked').classList.toggle('hidden', !running);
}

function renderBuild() {
  const b = S.build || {};
  const tile = $('#tile-build');
  const sub = $('#tile-build-sub');
  if (b.publishing || (b.progress >= 0 && b.progress !== undefined)) {
    tile.textContent = t('v2_publishing');
    tile.className = 'tile-value warn';
    sub.textContent = b.progress >= 0 ? `${b.progress}%` : '';
  } else if (!b.has_published) {
    tile.textContent = t('v2_not_published');
    tile.className = 'tile-value bad';
    sub.textContent = t('hint_publish_first');
  } else if (b.dirty) {
    tile.textContent = b.build_id;
    tile.className = 'tile-value warn';
    sub.textContent = t('lbl_build_dirty');
  } else {
    tile.textContent = b.build_id;
    tile.className = 'tile-value ok';
    sub.textContent = t('lbl_build_files', { n: b.file_count || 0 });
  }

  const seed = b.seed || {};
  const seedTile = $('#tile-seed');
  if (seed.peers !== undefined) {
    seedTile.textContent = t('lbl_peers', { n: seed.peers });
    seedTile.className = 'tile-value ' + (seed.peers > 0 ? 'ok' : 'dim');
    $('#tile-seed-sub').textContent = `↑ ${seed.rate_kb.toFixed(0)} KB/s · ${seed.uploaded_mb.toFixed(1)} MB`;
  } else {
    seedTile.textContent = S.status.running ? t('lbl_seed_idle') : '—';
    seedTile.className = 'tile-value dim';
    $('#tile-seed-sub').textContent = '';
  }

  const publishing = b.publishing || (b.progress !== undefined && b.progress >= 0);
  $('#publish-progress').classList.toggle('hidden', !publishing);
  $('#publish-progress-fill').style.width = `${Math.max(b.progress || 0, 0)}%`;
  $('#btn-publish').disabled = !!publishing;

  const badge = $('#nav-mods-badge');
  badge.textContent = '!';
  badge.classList.toggle('hidden', !(b.dirty || !b.has_published));
}

function msText(m) {
  switch (m.state) {
    case 'connecting': return [t('ms_connecting'), 'warn', ''];
    case 'registered': return [t('ms_registered'), 'ok', `token …${m.token_tail || ''}`];
    case 'error': return [t('ms_error'), 'bad', t('hint_ms_error')];
    case 'stopped': return [t('ms_waiting'), 'dim', t('hint_ms_waiting')];
    default: return [t('ms_off'), 'dim', t('hint_ms_off')];
  }
}

function renderMs() {
  const [text, cls, sub] = msText(S.ms);
  $('#tile-ms').textContent = text;
  $('#tile-ms').className = `tile-value ${cls}`;
  $('#tile-ms-sub').textContent = sub;
  $('#set-ms-status').textContent = S.ms.state === 'off' ? '' : text;
}

function renderUpnp() {
  const u = S.upnp;
  const map = {
    off: '',
    on: t('upnp_on_pending'),
    probing: t('upnp_probing'),
    ready: t('upnp_ready', { ip: u.ip || '' }),
    mapped: t('upnp_mapped', { ip: u.ip || '', port: u.port || '' }),
    error: t('upnp_error', { reason: u.message || '' }),
    failed: t('upnp_failed', { port: u.port || '', reason: u.message || '' }),
  };
  const statusEl = $('#set-upnp-status');
  statusEl.textContent = map[u.state] || '';
  statusEl.style.color = ['error', 'failed'].includes(u.state) ? 'var(--red)' : (u.state === 'mapped' ? 'var(--green)' : '');
}

function renderGh() {
  const a = $('#gh-status');
  a.className = '';
  if (S.gh.state === 'update') {
    a.textContent = t('gh_update', { v: S.gh.version });
    a.className = 'update';
    a.dataset.url = S.gh.url || '';
  } else if (S.gh.state === 'uptodate') {
    a.textContent = t('gh_uptodate');
    a.className = 'uptodate';
    a.dataset.url = '';
  } else if (S.gh.state === 'error') {
    a.textContent = t('gh_error');
    a.dataset.url = '';
  } else {
    a.textContent = t('gh_checking');
  }
}

function renderDashboard() {
  const st = S.settings;
  $('#kv-name').textContent = st.server_name || st.server_name_auto || '—';
  const port = st.game_port_override || st.game_port_auto;
  $('#kv-game-port').textContent = port ? `${port}${st.game_port_override ? ` (${t('lbl_manual')})` : ''}` : '—';
  $('#kv-eac').textContent = st.eac ? t('lbl_on') : t('lbl_off');
  $('#kv-eac').className = st.eac ? 'info' : '';
  $('#kv-password').textContent = st.has_password ? t('lbl_yes') : t('lbl_no');
  $('#kv-password').className = st.has_password ? 'warn' : '';
  $('#kv-access').textContent = st.auth_mode === 'open' ? t('btn_mode_open') : t('btn_mode_wl');
  setSwitch('#dash-listing', st.ms_listing);
  setSwitch('#dash-auto-publish', st.auto_publish);

  const now = Math.floor(Date.now() / 1000);
  const online = S.clients.filter((c) => now - c.last_seen < ONLINE_WINDOW_SEC).length;
  const syncing = S.clients.filter((c) => c.status === 'syncing').length;
  $('#tile-players').textContent = t('lbl_players_online', { n: online });
  $('#tile-players').className = 'tile-value ' + (online ? 'info' : 'dim');
  $('#tile-players-sub').textContent = syncing
    ? t('lbl_players_syncing', { n: syncing })
    : t('lbl_players_total', { n: S.clients.length });
  const badge = $('#nav-players-badge');
  badge.textContent = String(online);
  badge.classList.toggle('hidden', !online);
}

// ── Отрисовка: настройки ────────────────────────────────────────

function renderSettings() {
  const s = S.settings;
  const set = (sel, value) => {
    const node = $(sel);
    if (document.activeElement !== node) node.value = value ?? '';
  };
  set('#set-mods-path', s.mods_path);
  set('#set-serverconfig', s.serverconfig_path || '');
  $('#set-serverconfig').placeholder = t('ph_serverconfig_none');
  set('#set-server-name', s.server_name);
  $('#set-server-name').placeholder = s.server_name_auto || t('ph_server_name');
  set('#set-game-port', s.game_port_override);
  $('#set-game-port').placeholder = String(s.game_port_auto || 26900);
  set('#set-port', s.port);
  set('#set-restart-delay', s.restart_publish_delay);
  set('#set-exclude', (s.exclude_patterns || []).join('\n'));
  set('#auth-url', s.auth_url);
  $('#auth-key').placeholder = s.auth_key_set ? '••••••••' : t('ph_auth_key');

  setSwitch('#set-auto-port', s.auto_port);
  setSwitch('#set-upnp', s.upnp_enabled);
  setSwitch('#set-autostart', s.autostart);
  setSwitch('#set-listing', s.ms_listing);
  setSwitch('#set-auto-publish', s.auto_publish);
  setSwitch('#set-restart-watch', s.restart_watch);
  $('#set-restart-delay').disabled = !s.restart_watch;

  $$('.mode-card').forEach((c) => c.classList.toggle('active', c.dataset.mode === s.auth_mode));
  $('#wl-config').classList.toggle('hidden', s.auth_mode !== 'whitelist');
}

// ── Отрисовка: моды ─────────────────────────────────────────────

function trackedSet() {
  if (S.pendingTracked) return S.pendingTracked;
  return new Set(S.mods.rows.filter((r) => r.tracked).map((r) => r.id));
}

function pendingChanged() {
  if (!S.pendingTracked) return false;
  const orig = new Set(S.mods.rows.filter((r) => r.tracked).map((r) => r.id));
  if (orig.size !== S.pendingTracked.size) return true;
  for (const id of orig) if (!S.pendingTracked.has(id)) return true;
  return false;
}

function renderMods() {
  const tracked = trackedSet();
  const orig = new Set(S.mods.rows.filter((r) => r.tracked).map((r) => r.id));
  let rows = S.mods.rows.slice();
  if (S.filters.mods) rows = rows.filter((r) => r.id.toLowerCase().includes(S.filters.mods));
  const { key, dir } = S.modsSort;
  rows.sort((a, b) => {
    const av = key === 'id' ? a.id.toLowerCase() : a[key];
    const bv = key === 'id' ? b.id.toLowerCase() : b[key];
    if (av < bv) return -dir;
    if (av > bv) return dir;
    return 0;
  });

  const body = $('#mods-body');
  body.textContent = '';
  const frag = document.createDocumentFragment();
  rows.forEach((r) => {
    const on = tracked.has(r.id);
    const tr = el('tr', (on ? '' : 'untracked') + (on !== orig.has(r.id) ? ' changed' : ''));
    tr.dataset.mod = r.id;
    const c0 = el('td');
    const cb = el('input', 'check');
    cb.type = 'checkbox';
    cb.checked = on;
    c0.appendChild(cb);
    tr.append(c0, el('td', '', r.id), el('td', 'num mono', r.files ? String(r.files) : '–'),
      el('td', 'num mono', r.size ? humanBytes(r.size) : '–'));
    frag.appendChild(tr);
  });
  body.appendChild(frag);
  $('#mods-empty').classList.toggle('hidden', rows.length > 0);

  const selBytes = S.mods.rows.filter((r) => tracked.has(r.id)).reduce((acc, r) => acc + (r.size || 0), 0);
  $('#mods-summary').textContent = t('lbl_mods_summary', { total: S.mods.rows.length, sel: tracked.size, size: humanBytes(selBytes) });
  const changed = pendingChanged();
  $('#btn-mods-apply').disabled = !changed;
  $('#mods-pending').classList.toggle('hidden', !changed);

  $$('#page-mods th.sortable').forEach((th) => {
    const old = th.querySelector('.arrow');
    if (old) old.remove();
    if (th.dataset.sort === S.modsSort.key) th.appendChild(el('span', 'arrow', S.modsSort.dir > 0 ? '▲' : '▼'));
  });
}

function toggleMod(id, on) {
  const set = new Set(trackedSet());
  if (on) set.add(id); else set.delete(id);
  S.pendingTracked = set;
  renderMods();
}

// ── Отрисовка: не перезаписывать у игроков ──────────────────────

function svgIcon(id, cls) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  if (cls) svg.setAttribute('class', cls);
  const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  use.setAttribute('href', `#${id}`);
  svg.appendChild(use);
  return svg;
}

function isMask(entry) {
  return entry.includes('*') || entry.includes('?');
}

function renderKeepEntries() {
  const entries = S.settings.keep_local || [];
  const box = $('#keep-entries');
  if (!box) return;
  box.textContent = '';
  entries.forEach((e) => {
    const row = el('div', 'keep-row');
    row.appendChild(svgIcon(isMask(e) ? 'i-file' : 'i-lock', 'keep-icon'));
    const main = el('div', 'keep-main');
    main.appendChild(el('div', 'keep-path', e));
    row.appendChild(main);
    if (isMask(e)) row.appendChild(el('span', 'tag mask', t('tag_mask')));
    const rm = el('button', 'btn btn-sm', t('btn_remove'));
    rm.addEventListener('click', async () => applyKeepResult(await callResult('set_keep_local', e, false)));
    row.appendChild(rm);
    box.appendChild(row);
  });
  $('#keep-empty').classList.toggle('hidden', entries.length > 0);
  $('#mseg-keep-count').textContent = entries.length ? String(entries.length) : '';

  const state = $('#keep-publish-state');
  const live = S.settings.keep_local_published;
  state.textContent = live ? t('keep_live') : t('keep_pending');
  state.classList.toggle('warn', !live);
}

function applyKeepResult(r) {
  if (!r || !r.ok) return;
  S.settings.keep_local = r.keep_local;
  S.settings.keep_local_published = r.published;
  renderKeepEntries();
  reloadKeepTree();
}

async function loadKeepDir(rel) {
  const r = await call('keep_tree', rel);
  if (r) S.keepTree.items.set(rel, r.items || []);
}

async function reloadKeepTree() {
  const open = Array.from(S.keepTree.open);
  S.keepTree.items = new Map();
  await loadKeepDir('');
  for (const rel of open) await loadKeepDir(rel);
  renderKeepTree();
}

async function toggleKeepDir(rel) {
  if (S.keepTree.open.has(rel)) {
    S.keepTree.open.delete(rel);
  } else {
    S.keepTree.open.add(rel);
    if (!S.keepTree.items.has(rel)) await loadKeepDir(rel);
  }
  renderKeepTree();
}

function keepTreeRow(item, depth) {
  const on = item.marked || item.inherited || item.by_mask;
  const row = el('div', 'tree-row' + (on ? ' marked' : '') + (item.excluded ? ' excluded' : ''));
  row.style.paddingLeft = `${8 + depth * 18}px`;

  const chev = el('button', 'tree-chev' + (item.is_dir ? '' : ' leaf'));
  if (item.is_dir) {
    chev.appendChild(svgIcon('i-chevron'));
    chev.classList.toggle('open', S.keepTree.open.has(item.rel));
    chev.addEventListener('click', () => toggleKeepDir(item.rel));
  }
  row.appendChild(chev);

  const cb = el('input', 'tree-check');
  cb.type = 'checkbox';
  cb.checked = on;
  cb.disabled = item.inherited || item.by_mask || item.excluded;
  if (item.inherited) cb.title = t('tip_inherited');
  cb.addEventListener('change', async () => {
    const want = cb.checked;
    cb.checked = !want;
    applyKeepResult(await callResult('set_keep_local', item.rel, want));
  });
  row.appendChild(cb);

  row.appendChild(svgIcon(item.is_dir ? 'i-folder' : 'i-file', 'tree-icon'));
  const name = el('span', 'tree-name' + (item.is_dir ? ' dir' : ''), item.name);
  if (item.is_dir) name.addEventListener('click', () => toggleKeepDir(item.rel));
  row.appendChild(name);

  const tags = el('span', 'tree-tags');
  if (item.excluded) tags.appendChild(el('span', 'tag excluded', t('tag_excluded')));
  if (item.by_mask) tags.appendChild(el('span', 'tag mask', t('tag_by_mask')));
  row.appendChild(tags);
  row.appendChild(el('span', 'tree-size', item.is_dir ? '' : humanBytes(item.size)));
  return row;
}

function renderKeepTree() {
  const box = $('#keep-tree');
  if (!box) return;
  box.textContent = '';
  const frag = document.createDocumentFragment();
  const filter = S.keepTree.filter;
  const walk = (rel, depth) => {
    let items = S.keepTree.items.get(rel) || [];
    if (depth === 0 && filter) items = items.filter((i) => i.name.toLowerCase().includes(filter));
    items.forEach((item) => {
      frag.appendChild(keepTreeRow(item, depth));
      if (item.is_dir && S.keepTree.open.has(item.rel)) walk(item.rel, depth + 1);
    });
  };
  walk('', 0);
  box.appendChild(frag);
  $('#keep-tree-empty').classList.toggle('hidden', (S.keepTree.items.get('') || []).length > 0);
}

// ── Отрисовка: игроки ───────────────────────────────────────────

function renderClients() {
  const banned = new Set(S.blacklist.map((b) => b.steamid));
  let rows = S.clients.slice();
  if (S.filters.clients) {
    const f = S.filters.clients;
    rows = rows.filter((c) => c.steamid.includes(f) || (c.ip || '').includes(f));
  }
  const body = $('#clients-body');
  body.textContent = '';
  const frag = document.createDocumentFragment();
  rows.forEach((c) => {
    const tr = el('tr');
    const sid = el('td');
    const link = el('span', 'sid-link', c.steamid);
    link.title = t('tip_open_profile');
    link.addEventListener('click', () => call('open_steam_profile', c.steamid));
    sid.appendChild(link);

    const statusKey = banned.has(c.steamid) ? 'banned' : c.status;
    const status = el('td');
    status.appendChild(el('span', `pill ${statusKey}`, t(`client_${statusKey}`)));

    const p2p = el('td');
    if (c.p2p === 1) p2p.appendChild(el('span', 'pill on', t('lbl_on')));
    else if (c.p2p === 0) p2p.appendChild(el('span', 'pill off', t('lbl_off')));
    else p2p.textContent = '—';

    const actions = el('td', 'actions');
    const copy = el('button', 'btn btn-sm btn-ghost', t('btn_copy'));
    copy.addEventListener('click', () => copyText(c.steamid));
    actions.appendChild(copy);
    if (!banned.has(c.steamid)) {
      const ban = el('button', 'btn btn-sm btn-danger', t('btn_ban'));
      ban.addEventListener('click', () => confirmBan(c.steamid));
      actions.appendChild(ban);
    }

    const build = el('td', 'mono', c.build || '—');
    if (c.build_current) build.style.color = 'var(--accent)';
    tr.append(sid, status, el('td', '', fmtAgo(c.last_seen)), el('td', 'mono', c.ip || ''), build, p2p, actions);
    frag.appendChild(tr);
  });
  body.appendChild(frag);
  $('#clients-empty').classList.toggle('hidden', rows.length > 0);
  $('#seg-clients-count').textContent = String(S.clients.length);
}

async function confirmBan(steamid) {
  const ok = await showModal(t('dlg_ban_title'), t('dlg_ban_text', { sid: steamid }), [
    { label: t('btn_cancel'), value: false },
    { label: t('btn_ban'), value: true, danger: true },
  ]);
  if (ok) await callResult('ban', steamid);
}

function renderWhitelist() {
  const w = S.whitelist;
  $('#auth-status').textContent = w.updated_at
    ? t('lbl_auth_synced', { n: w.count, time: fmtTime(w.updated_at) })
    : t('lbl_auth_never');
  let ids = (w.steamids || []).slice();
  if (S.filters.wl) ids = ids.filter((s) => s.includes(S.filters.wl));
  const body = $('#wl-body');
  body.textContent = '';
  const frag = document.createDocumentFragment();
  ids.forEach((sid) => {
    const tr = el('tr');
    const cell = el('td');
    const link = el('span', 'sid-link', sid);
    link.addEventListener('click', () => call('open_steam_profile', sid));
    cell.appendChild(link);
    const actions = el('td', 'actions');
    const copy = el('button', 'btn btn-sm btn-ghost', t('btn_copy'));
    copy.addEventListener('click', () => copyText(sid));
    actions.appendChild(copy);
    tr.append(cell, actions);
    frag.appendChild(tr);
  });
  body.appendChild(frag);
  $('#wl-empty').classList.toggle('hidden', ids.length > 0);
  $('#seg-wl-count').textContent = String(w.count || 0);
}

function renderBlacklist() {
  const body = $('#bl-body');
  body.textContent = '';
  const frag = document.createDocumentFragment();
  S.blacklist.forEach((b) => {
    const tr = el('tr');
    const cell = el('td');
    const link = el('span', 'sid-link', b.steamid);
    link.addEventListener('click', () => call('open_steam_profile', b.steamid));
    cell.appendChild(link);
    const actions = el('td', 'actions');
    const unban = el('button', 'btn btn-sm', t('btn_unban'));
    unban.addEventListener('click', () => callResult('unban', b.steamid));
    actions.appendChild(unban);
    tr.append(cell, el('td', '', fmtTime(b.added_at)), el('td', 'muted', b.reason || ''), actions);
    frag.appendChild(tr);
  });
  body.appendChild(frag);
  $('#bl-empty').classList.toggle('hidden', S.blacklist.length > 0);
  $('#seg-bl-count').textContent = String(S.blacklist.length);
}

// ── Лог ─────────────────────────────────────────────────────────

function logTag(msg) {
  const m = msg.match(/^\[([A-Za-z0-9_-]+)\]/);
  return m ? m[1].toUpperCase() : '';
}

function logVisible(msg) {
  if (S.hideTracker && logTag(msg) === 'TRACKER') return false;
  return !S.filters.log || msg.toLowerCase().includes(S.filters.log);
}

function logColor(msg) {
  const lower = msg.toLowerCase();
  if (lower.includes('error') || lower.includes('ошибка') || msg.includes('❌')) return LOG_COLORS.ERROR;
  if (lower.includes('warn') || msg.includes('⚠')) return LOG_COLORS.WARN;
  return LOG_COLORS[logTag(msg)] || '#cdd6f4';
}

function logLineEl(ts, msg) {
  const line = el('span', 'log-line');
  const tsEl = el('span', 'ts', `[${ts}] `);
  const msgEl = el('span', '', msg);
  msgEl.style.color = logColor(msg);
  line.append(tsEl, msgEl);
  return line;
}

function appendLog(ts, msg) {
  S.logLines.push({ ts, msg });
  if (S.logLines.length > MAX_LOG_LINES) S.logLines.splice(0, S.logLines.length - MAX_LOG_LINES);
  if (!logVisible(msg)) return;
  const scroll = $('#log-scroll');
  const atBottom = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 40;
  $('#log-view').appendChild(logLineEl(ts, msg));
  if (atBottom) scrollLogToBottom();
}

function scrollLogToBottom() {
  const scroll = $('#log-scroll');
  scroll.scrollTop = scroll.scrollHeight;
}

function renderLog() {
  const view = $('#log-view');
  view.textContent = '';
  const frag = document.createDocumentFragment();
  S.logLines.filter((l) => logVisible(l.msg)).forEach((l) => frag.appendChild(logLineEl(l.ts, l.msg)));
  view.appendChild(frag);
  scrollLogToBottom();
}

// ── Тосты и модальные окна ──────────────────────────────────────

function showToast(message, timeout = 3500) {
  const node = el('div', 'toast', message);
  node.addEventListener('click', () => dismiss(node));
  $('#toasts').appendChild(node);
  setTimeout(() => dismiss(node), timeout);
}

function dismiss(node) {
  if (!node.isConnected || node.classList.contains('leaving')) return;
  node.classList.add('leaving');
  setTimeout(() => node.remove(), 200);
}

function showModal(title, body, buttons, rich = false) {
  return new Promise((resolve) => {
    $('#modal-title').textContent = title;
    const bodyEl = $('#modal-body');
    bodyEl.classList.toggle('rich', rich);
    // rich — только для наших статичных строк перевода с разметкой (<b>, <br>)
    if (rich) bodyEl.innerHTML = body; else bodyEl.textContent = body;
    const actions = $('#modal-actions');
    actions.textContent = '';
    (buttons || [{ label: 'OK' }]).forEach((b) => {
      const btn = el('button', 'btn' + (b.primary ? ' btn-accent' : '') + (b.danger ? ' btn-danger' : ''), b.label);
      btn.addEventListener('click', () => {
        $('#modal').classList.add('hidden');
        resolve(b.value !== undefined ? b.value : true);
      });
      actions.appendChild(btn);
    });
    $('#modal').classList.remove('hidden');
  });
}

// ── Обработчики ─────────────────────────────────────────────────

function bindSwitch(sel, handler) {
  $(sel).addEventListener('click', (e) => {
    e.preventDefault();
    if ($(sel).disabled) return;
    handler(!switchOn(sel));
  });
}

async function setListing(on) {
  if (!on) {
    const ok = await showModal(t('dlg_listing_off_title'), t('dlg_listing_off_text'), [
      { label: t('btn_cancel'), value: false },
      { label: t('btn_disable'), value: true, danger: true },
    ]);
    if (!ok) return;
  }
  S.settings.ms_listing = on;
  setSwitch('#set-listing', on);
  setSwitch('#dash-listing', on);
  await call('set_listing', on);
}

async function setAutoPublish(on) {
  S.settings.auto_publish = on;
  setSwitch('#set-auto-publish', on);
  setSwitch('#dash-auto-publish', on);
  await call('set_auto_publish', on);
}

async function setLang(lang) {
  S.lang = lang === 'en' ? 'en' : 'ru';
  await call('set_lang', S.lang);
  applyTranslations();
}

function numericValue(input, max) {
  const digits = input.value.replace(/\D/g, '').slice(0, String(max).length);
  input.value = digits;
  return digits;
}

function bindEvents() {
  $$('.nav-item').forEach((b) => b.addEventListener('click', () => showPage(b.dataset.page)));
  $$('#page-players .seg').forEach((b) => b.addEventListener('click', () => showSeg(b.dataset.seg)));
  $$('#mods-seg .seg').forEach((b) => b.addEventListener('click', () => showModsSeg(b.dataset.mseg)));

  // моды: не перезаписывать у игроков
  $('#keep-filter').addEventListener('input', (e) => { S.keepTree.filter = e.target.value.trim().toLowerCase(); renderKeepTree(); });
  $('#btn-keep-mask').addEventListener('click', async () => {
    const r = await callResult('add_keep_mask', $('#keep-mask').value);
    if (r && r.ok) {
      $('#keep-mask').value = '';
      applyKeepResult(r);
    }
  });
  $('#keep-mask').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('#btn-keep-mask').click(); });

  // обзор
  $('#btn-power').addEventListener('click', async () => {
    if (!S.status.running) {
      await callResult('start_server');
      return;
    }
    const ok = await showModal(t('dlg_stop_title'), t('dlg_stop_text'), [
      { label: t('btn_cancel'), value: false },
      { label: t('btn_stop'), value: true, danger: true },
    ]);
    if (ok) await callResult('stop_server');
  });

  $$('[data-copy]').forEach((b) => b.addEventListener('click', () => {
    const text = b.dataset.copy === 'ext' ? S.status.external : S.status.lan;
    if (text) copyText(text);
  }));

  $('#btn-publish').addEventListener('click', () => call('publish'));
  $('#btn-scan').addEventListener('click', () => call('scan'));
  bindSwitch('#dash-auto-publish', setAutoPublish);
  bindSwitch('#dash-listing', setListing);

  // моды
  $('#mods-body').addEventListener('click', (e) => {
    const tr = e.target.closest('tr');
    if (!tr || !tr.dataset.mod) return;
    const cb = tr.querySelector('input.check');
    const on = e.target === cb ? cb.checked : !cb.checked;
    toggleMod(tr.dataset.mod, on);
  });
  $('#mods-filter').addEventListener('input', (e) => { S.filters.mods = e.target.value.trim().toLowerCase(); renderMods(); });
  $('#btn-mods-all').addEventListener('click', () => { S.pendingTracked = new Set(S.mods.rows.map((r) => r.id)); renderMods(); });
  $('#btn-mods-none').addEventListener('click', () => { S.pendingTracked = new Set(); renderMods(); });
  $('#btn-mods-apply').addEventListener('click', async () => {
    const ids = Array.from(trackedSet());
    await callResult('apply_tracked_mods', ids);
    showToast(t('toast_mods_applied', { n: ids.length }));
  });
  $$('#page-mods th.sortable').forEach((th) => th.addEventListener('click', () => {
    const key = th.dataset.sort;
    S.modsSort = S.modsSort.key === key ? { key, dir: -S.modsSort.dir } : { key, dir: key === 'id' ? 1 : -1 };
    renderMods();
  }));

  // игроки
  $('#clients-filter').addEventListener('input', (e) => { S.filters.clients = e.target.value.trim(); renderClients(); });
  $('#wl-filter').addEventListener('input', (e) => { S.filters.wl = e.target.value.trim(); renderWhitelist(); });
  $$('.mode-card').forEach((c) => c.addEventListener('click', async () => {
    S.settings.auth_mode = c.dataset.mode;
    renderSettings();
    renderDashboard();
    await call('set_auth_mode', c.dataset.mode);
  }));
  $('#auth-url').addEventListener('change', (e) => call('set_auth_url', e.target.value.trim()));
  $('#auth-key').addEventListener('change', async (e) => {
    const key = e.target.value.trim();
    await call('set_auth_key', key);
    e.target.value = '';
    S.settings.auth_key_set = !!key;
    renderSettings();
  });
  $('#btn-sync-auth').addEventListener('click', async () => {
    $('#btn-sync-auth').disabled = true;
    const r = await call('sync_auth_now');
    $('#btn-sync-auth').disabled = false;
    if (r) showToast(r.ok ? t('toast_auth_ok', { n: r.count }) : t('toast_auth_fail', { error: r.error }));
  });
  $('#btn-guide').addEventListener('click', () => call('open_whitelist_guide'));
  $('#btn-bl-add').addEventListener('click', async () => {
    const sid = numericValue($('#bl-input'), 99999999999999999);
    if (!sid) return;
    const r = await callResult('ban', sid);
    if (r && r.ok) $('#bl-input').value = '';
  });
  $('#bl-input').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('#btn-bl-add').click(); });

  // настройки
  $('#set-mods-path').addEventListener('change', (e) => call('set_mods_path', e.target.value.trim()));
  $('#btn-select-mods').addEventListener('click', () => call('select_mods_folder'));
  $('#btn-select-serverconfig').addEventListener('click', async () => {
    const r = await callResult('select_serverconfig');
    if (r && r.ok && !r.name_found) showToast(t('toast_no_server_name'));
  });
  $('#set-server-name').addEventListener('change', (e) => {
    S.settings.server_name = e.target.value.trim();
    call('set_server_name', S.settings.server_name);
    renderDashboard();
  });
  $('#set-game-port').addEventListener('change', (e) => callResult('set_game_port', numericValue(e.target, 65535)));
  $('#set-port').addEventListener('change', (e) => callResult('set_port', numericValue(e.target, 65535)));
  $('#set-restart-delay').addEventListener('change', (e) => {
    const v = numericValue(e.target, 900);
    call('set_restart_watch', switchOn('#set-restart-watch'), v ? parseInt(v, 10) : 60);
  });

  $('#set-exclude').addEventListener('change', async (e) => {
    const patterns = await call('set_exclude_patterns', e.target.value);
    if (patterns) showToast(t('toast_exclude_saved', { n: patterns.length }));
  });
  $('#btn-exclude-default').addEventListener('click', async () => {
    const text = (S.settings.exclude_patterns_default || []).join('\n');
    $('#set-exclude').value = text;
    const patterns = await call('set_exclude_patterns', text);
    if (patterns) showToast(t('toast_exclude_saved', { n: patterns.length }));
  });

  bindSwitch('#set-auto-port', (on) => callResult('set_auto_port', on));
  bindSwitch('#set-upnp', (on) => { setSwitch('#set-upnp', on); call('set_upnp', on); });
  bindSwitch('#set-autostart', (on) => callResult('set_autostart', on));
  bindSwitch('#set-listing', setListing);
  bindSwitch('#set-auto-publish', setAutoPublish);
  bindSwitch('#set-restart-watch', (on) => {
    setSwitch('#set-restart-watch', on);
    call('set_restart_watch', on, parseInt($('#set-restart-delay').value, 10) || 60);
  });
  $('#btn-ms-help').addEventListener('click', () => showModal(t('dlg_ms_help_title'), t('dlg_ms_help_text'), [{ label: 'OK', primary: true }], true));
  $$('.lang-opt').forEach((b) => b.addEventListener('click', () => setLang(b.dataset.lang)));
  $('#btn-open-appdata').addEventListener('click', () => call('open_appdata'));

  // лог
  $('#log-filter').addEventListener('input', (e) => { S.filters.log = e.target.value.trim().toLowerCase(); renderLog(); });
  bindSwitch('#log-hide-tracker', (on) => { setSwitch('#log-hide-tracker', on); S.hideTracker = on; renderLog(); });
  $('#btn-copy-log').addEventListener('click', () => {
    copyText(S.logLines.filter((l) => logVisible(l.msg)).map((l) => `[${l.ts}] ${l.msg}`).join('\n'));
  });
  $('#btn-clear-log').addEventListener('click', () => { S.logLines = []; renderLog(); });

  // ссылки
  $$('.foot-links a[data-url]').forEach((a) => a.addEventListener('click', (e) => { e.preventDefault(); call('open_url', a.dataset.url); }));
  $('#gh-status').addEventListener('click', (e) => {
    e.preventDefault();
    if (e.currentTarget.dataset.url) call('open_url', e.currentTarget.dataset.url);
  });

  $('#modal').addEventListener('click', (e) => {
    if (e.target.id !== 'modal') return;
    const btns = $('#modal-actions').children;
    if (btns.length === 1) btns[0].click();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !$('#modal').classList.contains('hidden')) {
      const btns = $('#modal-actions').children;
      btns[0].click();
    }
    if (e.key === 'F5') e.preventDefault();
  });

  // «N мин назад» у игроков устаревает само — перерисовываем раз в минуту
  setInterval(() => { renderClients(); renderDashboard(); }, 60000);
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
  const st = data.state || {};
  S.version = st.version || '';
  S.lang = st.lang || 'ru';
  S.settings = st.settings || {};
  S.status = st.status || {};
  S.build = st.build || {};
  S.ms = st.ms || { state: 'off' };
  S.upnp = st.upnp || { state: 'off' };
  S.mods = st.mods || { rows: [] };
  S.clients = st.clients || [];
  S.whitelist = st.whitelist || { steamids: [] };
  S.blacklist = st.blacklist || [];
  S.gh = st.gh || { state: 'checking' };

  bindEvents();
  applyTranslations();
  showPage('dash');
  showSeg('clients');
  await call('ui_ready');
}

window.addEventListener('pywebviewready', boot);
if (window.pywebview && window.pywebview.api) boot();
