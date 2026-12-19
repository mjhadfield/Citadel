// Settings: everything the owner can change without touching files. Each tab is a small render function
// returning HTML; forms submit to the validated owner API and the page re-renders from fresh config.
import * as api from './api.js';
import { $, $$, esc, ico, hhmm, ago, toast, isoOf } from './util.js';
import { THEMES, FAMILY_LABEL, applySpec, applySyncedLook, family, familyOf, mode, setMode, setStyle, setTheme, specOf, style, stylesForFamily, syncStyles, theme } from './theme.js';
import { GROUPS, TOKENS, alpha, derive, opacityOf, solid, tokensFor } from './palette.js';
import * as motion from './motion.js';

const NAV_GROUPS = [
  { id: 'interface', label: 'Interface', sections: ['appearance', 'profiles', 'navigation'] },
  { id: 'home', label: 'Home & apps', sections: ['workspace', 'calendar', 'notifications'] },
  { id: 'content', label: 'Content & feeds', sections: ['news', 'spotify', 'gigs', 'vinyl'] },
  { id: 'system', label: 'System', sections: ['devices', 'system'] },
];
const SECTIONS = {
  appearance:    { label: 'Appearance',          icon: 'palette', tabs: [['theme', 'Theme & display'], ['styles', 'Custom styles']] },
  profiles:      { label: 'Profiles',            icon: 'cards',   tabs: [['layout', 'Home layout'], ['header', 'Header & sync'], ['manage', 'Manage profiles']] },
  navigation:    { label: 'Navigation',          icon: 'list',    tabs: [['pages', 'Pages'], ['groups', 'Desktop groups'], ['bookmarks', 'Bookmarks bar']] },
  workspace:     { label: 'Apps & access',       icon: 'grid',    tabs: [['links', 'Links'], ['projects', 'Projects'], ['remote', 'Remote access']] },
  calendar:      { label: 'Calendar & local',    icon: 'cal',     tabs: [['google', 'Google Calendar'], ['ical', 'iCal & horizon'], ['weather', 'Weather'], ['bins', 'Bins']] },
  notifications: { label: 'Notifications',       icon: 'alarm',   tabs: [['banner', 'Home banner'], ['push', 'Phone push']] },
  news:          { label: 'News',                icon: 'news',    tabs: [['front', 'Front page'], ['sections', 'Sections & feeds'], ['learning', 'Learning & rules'], ['f1', 'F1 spoiler shield']] },
  spotify:       { label: 'Spotify & playlists', icon: 'wave',    tabs: [['connect', 'Spotify'], ['playlists', 'Playlists'], ['services', 'External services'], ['tools', 'Housekeeping']] },
  gigs:          { label: 'Gigs & artists',      icon: 'bolt',    tabs: [['booked', 'Booked gigs'], ['radar', 'Gig radar'], ['artists', 'Followed artists']] },
  vinyl:         { label: 'Releases & vinyl',    icon: 'disc',    tabs: [['preorders', 'Pre-orders'], ['shops', 'Vinyl shops'], ['releases', 'Album releases']] },
  devices:       { label: 'Devices & screens',   icon: 'server',  tabs: [['enrolled', 'Devices'], ['tv', 'TV & screens']] },
  system:        { label: 'System & logs',       icon: 'gear',    tabs: [['schedule', 'Schedule & backups'], ['logs', 'Event log'], ['about', 'About']] },
};
const LEGACY_HASH = {
  links: ['workspace', 'links'], projects: ['workspace', 'projects'], remote: ['workspace', 'remote'],
  widgets: ['calendar', 'google'], appearance: ['appearance', 'theme'], profiles: ['profiles', 'layout'],
  navigation: ['navigation', 'pages'], music: ['gigs', 'booked'], listen: ['spotify', 'connect'],
  news: ['news', 'front'], screens: ['devices', 'enrolled'], maintenance: ['system', 'schedule'],
  about: ['system', 'about'],
};
function parseRoute(hash = location.hash) {
  const raw = String(hash || '').replace(/^#/, '').trim();
  if (!raw) return ['appearance', 'theme'];
  const [head, tail] = raw.split('/', 2);
  if (SECTIONS[head]) {
    const tabs = SECTIONS[head].tabs;
    return [head, tabs.some(t => t[0] === tail) ? tail : tabs[0][0]];
  }
  return LEGACY_HASH[head] ? [...LEGACY_HASH[head]] : ['appearance', 'theme'];
}
// LCARS screen overlays to try (Settings → Appearance → Overlay; lcars.css). 'scan' = the Citadel scanlines, the default.
const LC_OVERLAYS = [['scan', 'Scanlines'], ['none', 'None'], ['vignette', 'Vignette'], ['dots', 'Dot grid'], ['bands', 'Bands'], ['tint', 'Tinted']];
const panel = $('#panel');
let cfg = null, live = null, liveState = null, extras = { artists: { artists: [], music_db: false }, gigs: [] };   // config, live widget status, artists + gigs
let maint = { jobs: [], log_counts: {}, backups: [], now: 0 }, logs = { items: [], sources: [], counts: {} };   // schedule table + event log
const logf = { level: 'warning', source: '', q: '' };                                                      // the log's current filter
let [section, subtab] = parseRoute(location.hash);
let editing = null;                     // {kind:'link'|'project', id} | {kind, id:'new'}
let enrol = null;                       // last generated enrolment link
let musicCfg = null, musicLink = null, gcalLink = null;   // Music settings + last Spotify / Google Calendar login links
let newsExtra = { learning: null, f1: null };   // the News page's learned topics + rules, and its F1 shield's status
const svcTests = {};                    // service id -> {ok, message} from its Test button

// A dashboard card can link straight to "add one of these" (e.g. Next gig's small + button) with ?add=<kind>,
// instead of only landing on the tab and leaving the person to find the button themselves.
const searchParams = new URLSearchParams(location.search);
const addParam = searchParams.get('add');
const scopeParam = searchParams.get('scope');
if (addParam === 'gig') { section = 'gigs'; subtab = 'booked'; editing = { kind: 'gig', id: 'new' }; }
if (addParam === 'remote') { section = 'workspace'; subtab = 'remote'; editing = { kind: 'remote', id: 'new' }; }
if (addParam || scopeParam) history.replaceState(null, '', `${location.pathname}#${section}/${subtab}`);   // don't reopen it again on every refresh

const VALID_MOTIONS = new Set(['off', 'calm', 'lively']);
const VALID_OVERLAYS = new Set(['scan', 'none', 'vignette', 'dots', 'bands', 'tint']);
let lastSyncAt = 0;

function hostLook() {
  try { return window.parent !== window ? window.parent.citadelLook || null : null; } catch { return null; }
}

function activeSyncGroup() {
  const fromHost = hostLook()?.group();
  if (fromHost) return fromHost;
  if (liveState?.profile?.look_sync_group) return liveState.profile.look_sync_group;
  const pid = cfg?.devices?.find(d => d.current)?.profile_id || 'default';
  return cfg?.profiles?.find(p => p.id === pid)?.look_sync_group || '';
}

function currentOverlay() {
  try {
    const v = localStorage.getItem('lc-overlay') || 'scan';
    return VALID_OVERLAYS.has(v) ? v : 'scan';
  } catch { return 'scan'; }
}

function applySyncedOverlay(ov) {
  if (!ov || !VALID_OVERLAYS.has(ov) || ov === currentOverlay()) return;
  try { localStorage.setItem('lc-overlay', ov); } catch { /* private window: this page only */ }
  if (ov === 'scan') delete document.documentElement.dataset.lcOverlay;
  else document.documentElement.dataset.lcOverlay = ov;
}

function applySyncedMotion(lv) {
  if (!lv || !VALID_MOTIONS.has(lv) || lv === motion.savedLevel()) return;
  motion.saveLevel(lv);
}

function syncFromProfile(prof) {
  if (!prof?.look_sync_group || !prof?.look_sync || prof.look_sync.updated_at <= lastSyncAt) return false;
  lastSyncAt = prof.look_sync.updated_at;
  const changed = applySyncedLook(prof.look_sync, cfg?.appearance?.styles);
  applySyncedMotion(prof.look_sync.motion);
  applySyncedOverlay(prof.look_sync.overlay);
  return changed;
}

function pushLookSync() {
  const host = hostLook();
  if (host) return host.push();
  const g = activeSyncGroup();
  if (!g) return Promise.resolve(null);
  return api.put(`/api/owner/profiles/look/${encodeURIComponent(g)}`, {
    mode: mode(), theme: theme(), style: style(), motion: motion.savedLevel(), overlay: currentOverlay(),
  }).then(r => { if (r?.updated_at) lastSyncAt = Math.max(lastSyncAt, r.updated_at); return r; }).catch(() => null);
}

// ---- small builders (all dynamic text goes through esc()) -----------------------------------------------
const field = (label, control, hint = '', cls = '') => `<label class="field ${cls}"><span class="field__l">${esc(label)}</span>${control}${hint ? `<span class="field__h">${hint}</span>` : ''}</label>`;
const input = (name, value = '', attrs = '') => `<input class="input" name="${name}" value="${esc(value)}" ${attrs}>`;
const select = (name, options, value) => `<select class="input" name="${name}">${options.map(o => { const [v, l] = Array.isArray(o) ? o : [o, o]; return `<option value="${esc(v)}"${String(v) === String(value) ? ' selected' : ''}>${esc(l)}</option>`; }).join('')}</select>`;
const check = (name, label, on, hint = '') => `<label class="check"><input type="checkbox" name="${name}"${on ? ' checked' : ''}><span>${esc(label)}</span>${hint ? `<small>${hint}</small>` : ''}</label>`;
const card = (title, intro, body, tools = '') => `<section class="card sx__card"><div class="card__in"><div class="card__head"><span class="hud">${esc(title)}</span><span class="card__tools">${tools}</span></div>
  <div class="card__body card__body--flush">${intro ? `<p class="sx__intro">${intro}</p>` : ''}${body}</div></div></section>`;
const act = (name, label, extra = '', cls = '') => `<button type="button" class="btn ${cls}" data-do="${name}" ${extra}>${label}</button>`;
const val = (form, name) => form.elements[name]?.value.trim() ?? '';
const on = (form, name) => !!form.elements[name]?.checked;

/** Pinned items always sort above unpinned ones, so a move only makes sense within the same group. */
const sameGroup = (list, i, d) => !!list[i + d] && list[i + d].pinned === list[i].pinned;

// ---- Links --------------------------------------------------------------------------------------------------
const LINK_VIEWS = [
  ['for_media', 'Use as Media view'], ['for_music', 'Use as Companion view'], ['for_sql', 'Use as SQL DB view'],
  ['for_ai', 'Use as Odysseus view'], ['for_house', 'Use as House view'], ['for_casino', 'Use as Casino view'],
  ['for_labels', 'Use as Labels view'], ['for_holodeck', 'Use as Holodeck view'], ['for_lab', 'Use as HomeLab view'],
  ['for_sensors', 'Use as Fleet view'], ['for_vitals', 'Use as Vitals view'], ['for_mtg', 'Use as MTG view'],
  ['for_starbridge', 'Use as StarBridge view'],
];

function linkForm(l = {}) {
  const assigned = LINK_VIEWS.filter(([k]) => l[k]).length;
  return `<form class="form" data-form="link" data-id="${esc(l.id || '')}">
    <div class="form-grid">
      ${field('Name', input('name', l.name, 'required maxlength="60"'))}
      ${field('Subtitle', input('subtitle', l.subtitle, 'maxlength="80" placeholder="e.g. 192.168.0.70:8096"'))}
      ${field('Address', input('url', l.url, 'required type="url" placeholder="https://…"'))}
      ${field('Icon', select('icon', cfg.icons, l.icon || 'globe'))}
      ${field('Status check address (optional)', input('health_url', l.health_url, 'type="url" placeholder="https://…/health"'), '', 'wide')}
    </div>
    <div class="checks">
      ${check('pinned', 'Pin to the top', l.pinned, '')}
      ${check('is_primary', 'Highlight this tile', l.is_primary)}
      ${check('show_guest', 'Show on the guest page', l.show_guest, '')}
      ${check('more', 'Only in the expanded Launchpad', l.tier === 'more')}
    </div>
    <details class="sx-fold"${assigned ? ' open' : ''}>
      <summary>Assign to a Citadel page${assigned ? ` <span class="chip chip--new">${assigned} assigned</span>` : ''}</summary>
      <div class="checks checks--grid">
        ${LINK_VIEWS.map(([k, label]) => check(k, label, l[k], '')).join('')}
      </div>
    </details>
    <div class="form-actions">${act('cancel', 'Cancel')}<button class="btn btn--solid" type="submit">Save link</button></div></form>`;
}

function linksTab() {
  const rows = cfg.links.map((l, i) => editing?.kind === 'link' && editing.id === l.id
    ? `<li class="item item--edit">${linkForm(l)}</li>`
    : `<li class="item"><span class="item__icon">${ico(l.icon)}</span>
        <div class="item__main"><b>${esc(l.name)}</b>${l.pinned ? '<span class="chip chip--new">Pinned</span>' : ''}${l.is_primary ? '<span class="chip chip--new">Highlighted</span>' : ''}${l.show_guest ? '<span class="chip chip--vinyl">Guest</span>' : ''}${l.tier === 'more' ? '<span class="chip">Expanded only</span>' : ''}${l.for_media ? '<span class="chip chip--vinyl">Media view</span>' : ''}${l.for_music ? '<span class="chip chip--vinyl">Companion view</span>' : ''}${l.for_sql ? '<span class="chip chip--vinyl">SQL DB view</span>' : ''}
          <div class="item__sub">${esc(l.subtitle)}${l.subtitle ? ' · ' : ''}${esc(l.url)}</div></div>
        <div class="item__acts">
          ${act('pin-link', ico('pin'), `data-id="${l.id}" data-to="${!l.pinned}" aria-label="${l.pinned ? 'Unpin' : 'Pin to top'}" title="${l.pinned ? 'Unpin' : 'Pin to top'}"`, `btn--icon${l.pinned ? ' is-pinned' : ''}`)}
          ${act('move-link', ico('up'), `data-i="${i}" data-d="-1" aria-label="Move up" ${sameGroup(cfg.links, i, -1) ? '' : 'disabled'}`, 'btn--icon')}
          ${act('move-link', ico('down'), `data-i="${i}" data-d="1" aria-label="Move down" ${sameGroup(cfg.links, i, 1) ? '' : 'disabled'}`, 'btn--icon')}
          ${act('edit-link', 'Edit', `data-id="${l.id}"`)}${act('delete-link', 'Delete', `data-id="${l.id}" data-name="${esc(l.name)}"`, 'btn--danger')}</div></li>`).join('');
  const adding = editing?.kind === 'link' && editing.id === 'new' ? `<li class="item item--edit">${linkForm()}</li>` : '';
  return card('Links', '',
    `<div class="bar-actions">${act('new-link', `${ico('play')}Add link`, '', 'btn--go')}</div><ul class="items">${adding}${rows}</ul>`);
}

// ---- Projects -------------------------------------------------------------------------------------------------
const envText = env => Object.entries(env || {}).map(([k, v]) => `${k}=${v}`).join('\n');

function projectForm(p = null) {
  const isNew = !p;
  p = p || { kind: 'web', lan_visible: true, enabled: true, env: {}, show_projects: true };
  return `<form class="form" data-form="project" data-slug="${esc(p.slug || '')}">
    <div class="form-grid">
      ${field('Name', input('name', p.name, 'required maxlength="60"'))}
      ${field('Id', input('slug', p.slug, `${isNew ? 'required pattern="[a-z0-9][a-z0-9\\-]*" maxlength="40"' : 'readonly'}`), isNew ? 'Lowercase letters, digits and dashes. Can’t be changed later.' : '')}
      ${field('Description', input('description', p.description, 'maxlength="120"'), '', 'wide')}
      ${field('Type', select('kind', [['web', 'Web app (has a port)'], ['desktop', 'Desktop app (window)']], p.kind))}
      ${field('Port', input('port', p.port ?? '', 'type="number" min="1" max="65535"'), '')}
      ${field('Open at', input('url', p.url, 'placeholder="http://{host}:8642/"'), '<code>{host}</code> = the address you opened Citadel with; <code>{ip}</code> = this PC’s LAN address.', 'wide')}
      ${field('Working directory', input('cwd', p.cwd, 'required placeholder="/home/you/Projects/App"'), p.cwd_exists === false ? '<span style="color:#fda4af">This folder doesn’t exist on this machine.</span>' : '', 'wide')}
      ${field('Start command', `<textarea class="input" name="command" rows="2" required spellcheck="false">${esc(p.command || '')}</textarea>`, 'Not run through a shell: no <code>&&</code>, pipes or <code>$VARS</code>.', 'wide')}
      ${field('Environment (optional)', `<textarea class="input" name="env" rows="2" spellcheck="false" placeholder="KEY=value (one per line)">${esc(envText(p.env))}</textarea>`, '', 'wide')}
      ${field('Launchpad icon', select('icon', cfg.icons, p.icon || (p.kind === 'desktop' ? 'play' : 'server')), '')}
    </div>
    <div class="checks">
      ${check('pinned', 'Pin to the top', p.pinned, '')}
      ${check('show_projects', 'Show in Services', p.show_projects, '')}
      ${check('show_launchpad', 'Show in Launchpad', p.show_launchpad, '')}
      ${check('autostart', 'Autostart', p.autostart, 'Starts when this PC starts. Also in Start all / Stop all.')}
      ${check('local_only', 'Only reachable from this PC', !p.lan_visible, '')}
      ${check('enabled', 'Show on the dashboard', p.enabled, 'Also stops it.')}
      ${check('for_music', 'Use for the Companion page', p.for_music, '')}
      ${check('for_sql', 'Use for the SQL DB page', p.for_sql, '')}
    </div>
    <div class="form-actions">${act('cancel', 'Cancel')}<button class="btn btn--solid" type="submit">Save project</button></div></form>`;
}

function projectsTab() {
  const rows = cfg.projects.map((p, i) => editing?.kind === 'project' && editing.id === p.slug
    ? `<li class="item item--edit">${projectForm(p)}</li>`
    : `<li class="item"><span class="item__icon">${ico(p.kind === 'web' ? 'server' : 'cards')}</span>
        <div class="item__main"><b>${esc(p.name)}</b>${p.pinned ? '<span class="chip chip--new">Pinned</span>' : ''}<span class="chip">${p.kind === 'web' ? `:${esc(p.port ?? '?')}` : 'Desktop'}</span>${p.show_projects ? '' : '<span class="chip chip--warn">Not in Services</span>'}${p.autostart ? '<span class="chip">Autostart</span>' : ''}${p.for_music ? '<span class="chip chip--vinyl">Companion view</span>' : ''}${p.for_sql ? '<span class="chip chip--vinyl">SQL DB view</span>' : ''}${p.lan_visible ? '' : '<span class="chip chip--warn">This PC only</span>'}${p.enabled ? '' : '<span class="chip">Hidden</span>'}${p.cwd_exists ? '' : '<span class="chip chip--warn">Folder missing</span>'}
          <div class="item__sub">${esc(p.command)}</div></div>
        <div class="item__acts">
          ${act('launchpad-project', `${ico('grid')}Launchpad`, `data-id="${esc(p.slug)}" data-to="${!p.show_launchpad}" aria-pressed="${!!p.show_launchpad}" title="${p.show_launchpad ? 'On the Launchpad — click to take it off' : 'Not on the Launchpad — click to add it'}"`, `btn--toggle${p.show_launchpad ? ' is-on' : ''}`)}
          ${act('pin-project', ico('pin'), `data-id="${esc(p.slug)}" data-to="${!p.pinned}" aria-label="${p.pinned ? 'Unpin' : 'Pin to top'}" title="${p.pinned ? 'Unpin' : 'Pin to top'}"`, `btn--icon${p.pinned ? ' is-pinned' : ''}`)}
          ${act('move-project', ico('up'), `data-i="${i}" data-d="-1" aria-label="Move up" ${sameGroup(cfg.projects, i, -1) ? '' : 'disabled'}`, 'btn--icon')}
          ${act('move-project', ico('down'), `data-i="${i}" data-d="1" aria-label="Move down" ${sameGroup(cfg.projects, i, 1) ? '' : 'disabled'}`, 'btn--icon')}
          ${act('edit-project', 'Edit', `data-id="${esc(p.slug)}"`)}${act('delete-project', 'Delete', `data-id="${esc(p.slug)}" data-name="${esc(p.name)}"`, 'btn--danger')}</div></li>`).join('');
  const adding = editing?.kind === 'project' && editing.id === 'new' ? `<li class="item item--edit">${projectForm()}</li>` : '';
  return card('Projects', '',
    `<div class="bar-actions">${act('new-project', `${ico('play')}Add project`, '', 'btn--go')}</div><ul class="items">${adding}${rows}</ul>`);
}

// ---- Remote access (the Home page's Remote Access tile) ------------------------------------------------------------
function remoteForm(r = {}) {
  return `<form class="form" data-form="remote" data-id="${esc(r.id || '')}">
    <div class="form-grid">
      ${field('Name', input('name', r.name, 'required maxlength="40" placeholder="e.g. Probe-1 desktop"'))}
      ${field('VNC address', input('address', r.address, 'required maxlength="253" spellcheck="false" placeholder="e.g. probe-1.local"'), 'Host name or IP address. Only for a server not on the usual port 5900: <code>host:1</code> is port 5901, <code>host::5905</code> is port 5905.')}
      ${field('Viewer', select('viewer', [['krdc', 'KRDC (scales to the window)'], ['tigervnc', 'TigerVNC'], ['none', 'None (monitoring only, no tile)']], r.viewer || 'krdc'))}
      ${field('Wake-on-LAN MAC address', input('mac', r.mac, 'maxlength="17" spellcheck="false" autocomplete="off" placeholder="blank = no wake"'))}
      ${field('Monitoring SSH user', input('ssh_user', r.ssh_user, 'maxlength="32" spellcheck="false" autocomplete="off" placeholder="blank = not monitored"'), 'Set up once with <code>tools/machines_setup.py</code>.')}
    </div>
    <div class="checks">${check('always_on', 'Always on', r.always_on, 'Remind me when it’s been off for a while.')}</div>
    <div class="form-actions">${act('cancel', 'Cancel')}<button class="btn btn--solid" type="submit">Save device</button></div></form>`;
}

function remoteTab() {
  const list = cfg.remote;
  const rows = list.map((r, i) => editing?.kind === 'remote' && editing.id === r.id
    ? `<li class="item item--edit">${remoteForm(r)}</li>`
    : `<li class="item"><span class="item__icon">${ico('desk')}</span>
        <div class="item__main"><b>${esc(r.name)}</b><div class="item__sub">${esc(r.address)} · ${r.viewer === 'tigervnc' ? 'TigerVNC' : r.viewer === 'none' ? 'no remote desktop' : 'KRDC'}${r.mac ? ' · wakes' : ''}${r.ssh_user ? ' · monitored' : ''}${r.always_on ? ' · always on' : ''}</div></div>
        <div class="item__acts">
          ${act('move-remote', ico('up'), `data-i="${i}" data-d="-1" aria-label="Move up" ${i > 0 ? '' : 'disabled'}`, 'btn--icon')}
          ${act('move-remote', ico('down'), `data-i="${i}" data-d="1" aria-label="Move down" ${i < list.length - 1 ? '' : 'disabled'}`, 'btn--icon')}
          ${act('edit-remote', 'Edit', `data-id="${r.id}"`)}${act('delete-remote', 'Delete', `data-id="${r.id}" data-name="${esc(r.name)}"`, 'btn--danger')}</div></li>`).join('');
  const adding = editing?.kind === 'remote' && editing.id === 'new' ? `<li class="item item--edit">${remoteForm()}</li>` : '';
  return card('Remote access', 'Each device is a tile on Home that opens a VNC viewer on this PC.',
    `<div class="bar-actions">${act('new-remote', `${ico('play')}Add device`, '', 'btn--go')}</div><ul class="items">${adding}${rows}</ul>`);
}

// ---- Widgets ----------------------------------------------------------------------------------------------------
/** `label` names what synced, for a card with more than one ("Most read: synced 14:05"). */
function statusLine(w, id = '', label = '') {
  if (!w) return '';
  const attrs = `${id ? ` data-status="${id}"` : ''}${label ? ` data-label="${esc(label)}"` : ''}`, pre = label ? `${esc(label)}: ` : '';
  if (w.error) return `<div class="status-line status-line--err"${attrs}><span class="dot dot--bad"></span>${pre}Last refresh failed: ${esc(w.error)}${w.fetched_at ? ` — showing data from ${esc(hhmm(w.fetched_at))}` : ''}</div>`;
  if (w.fetched_at) return `<div class="status-line"${attrs}><span class="dot dot--ok"></span>${pre}${label ? 'synced' : 'Synced'} ${esc(hhmm(w.fetched_at))}</div>`;
  return `<div class="status-line"${attrs}><span class="dot"></span>${pre}${w.configured ? 'Waiting for the first sync…' : 'Not set up yet'}</div>`;
}

// ---- Bookmarks (the "shortcuts" widget): a Bookmarks button and the first four across the top of the dashboard,
// the rest in its drop-down. Order here is the order there. -----------------------------------------------------
const SC_MODES = [['site', 'Site’s own icon'], ['builtin', 'Citadel icon'], ['image', 'Image address'], ['letter', 'First letter']];
function scPreview(x) {
  const got = (live?.shortcuts?.data?.shortcuts || []).find(s => s.id === x.id);
  const mode = x.icon_mode || 'site';
  if (mode === 'builtin') return ico(x.icon || 'globe');
  if (got?.img && (mode === 'site' || mode === 'image')) return `<img src="${esc(got.img)}" alt="">`;
  return `<span class="sc-row__letter">${esc(((x.label || '').trim() || (x.url || '?').replace(/^https?:\/\/(www\.)?/, '')).charAt(0).toUpperCase() || '?')}</span>`;
}
const scRow = (x = {}) => {
  const mode = x.icon_mode || 'site';
  return `<div class="sc-row" data-sc data-id="${esc(x.id || '')}">
  <span class="sc-row__preview" title="Current icon">${scPreview(x)}</span>
  ${field('Label', input('sc_label', x.label || '', 'maxlength="30" placeholder="Optional"'))}
  ${field('Address', input('sc_url', x.url || '', 'type="url" placeholder="https://…" spellcheck="false"'), '', 'sc-row__url')}
  ${field('Icon', select('sc_mode', SC_MODES, mode))}
  ${field('Citadel icon', select('sc_icon', cfg.icons, x.icon || 'globe'), '', `sc-row__opt${mode === 'builtin' ? '' : ' is-hidden'}`)}
  ${field('Image address', input('sc_image', x.image || '', 'type="url" placeholder="https://…/logo.png" spellcheck="false"'), '', `sc-row__opt${mode === 'image' ? '' : ' is-hidden'}`)}
  <span class="sc-row__tools">${act('sc-up', ico('up'), 'aria-label="Move up" title="Move up"', 'btn--icon')}${act('sc-down', ico('down'), 'aria-label="Move down" title="Move down"', 'btn--icon')}${act('sc-remove', 'Remove', '', 'btn--danger')}</span></div>`;
};

function shortcutsCard() {
  const s = cfg.widgets.shortcuts.settings, failed = live?.shortcuts?.data?.failed || [];
  return card('Bookmarks — the top bar', '',
    `${statusLine(live?.shortcuts, 'shortcuts')}${failed.length ? `<div class="status-line"><span class="dot"></span>No icon found for ${esc(failed.join(', '))} — showing its first letter.</div>` : ''}
    <form class="form" data-form="shortcuts" style="padding:0 18px 12px">
      <div class="checks" style="margin-bottom:6px">${check('sc_show', 'Show the bookmarks bar', s.show, '')}</div>
      <div id="scs">${s.shortcuts.map(scRow).join('')}</div>
      <div class="bar-actions" style="padding:10px 0 4px">${act('sc-add', `${ico('plus')}Add bookmark`, '', 'btn--go')}${cfg.links.length ? act('sc-import', `${ico('globe')}Copy in from Links`, 'title="Adds a bookmark for each Launchpad link not already here — the links themselves are left alone"') : ''}</div>
      <div class="form-actions">${act('refresh-widget', 'Refresh icons', 'data-id="shortcuts"')}<button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

function weatherCard() {
  const s = cfg.widgets.weather?.settings;
  if (!s) return '';
  return card('Weather — 5-day forecast',
    'Open-Meteo (no API key needed). Leave location blank to reuse Gig Radar’s coordinates.',
    `${statusLine(live?.weather, 'weather')}<form class="form" data-form="weather" style="padding:0 18px 12px">
      <div class="form-grid">
        ${field('Location (latitude, longitude)', input('latlong', s.latlong, 'placeholder="Leave blank to use Gig Radar’s location"'))}
        ${field('Place label (optional)', input('place', s.place, 'maxlength="60" placeholder="e.g. Salford"'))}
      </div>
      <div class="form-actions">${act('refresh-widget', 'Sync now', 'data-id="weather"')}<button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

function binsCard() {
  const s = cfg.widgets.bins.settings;
  const hours = Array.from({ length: 24 }, (_, h) => [h, `${String(h).padStart(2, '0')}:00`]);
  return card('Bins — Salford City Council',
    'Find your property reference (UPRN) at <a href="https://www.findmyaddress.co.uk/search" target="_blank" rel="noopener">findmyaddress.co.uk</a>.',
    `${statusLine(live?.bins, 'bins')}<form class="form" data-form="bins" style="padding:0 18px 12px">
      <div class="form-grid">
        ${field('Property reference (UPRN)', input('uprn', s.uprn, 'inputmode="numeric" pattern="\\d{5,14}" placeholder="e.g. 123456789012"'))}
        ${field('“Put the bin out” reminder from', select('put_out_hour', hours, s.put_out_hour), '')}
      </div>
      <div class="checks"><span class="field__l">Remind me about</span>${Object.entries(cfg.streams).map(([k, t]) => check(`stream_${k}`, t, s.alert_streams.includes(k))).join('')}</div>
      <div class="form-actions">${act('refresh-widget', 'Sync now', 'data-id="bins"')}<button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

// The reminder strip along the top of Home. Bins have their own choice above; these are the other kinds.
const ALERT_KINDS = [
  ['releases', 'Album releases', 'The day before and the day an album on the Releases card comes out.'],
  ['f1', 'F1 sessions', 'From three hours before qualifying, a sprint or the race. Session names only, never results.'],
  ['onsale', 'Ticket on-sales', 'When tickets (or a presale) for a gig on your radar go on sale today or tomorrow.'],
  ['fresh', 'Fresh announcements', 'A newly announced album, gig or vinyl pre-order by one of your top artists, for a day.'],
  ['down', 'Something’s down', 'A running project or a Launchpad service that has stopped answering for 10 minutes, this PC short of memory or disk, or Vinyl Radar unable to read a store.'],
  ['machines', 'Other machines', 'A disk nearly full, a machine running hot for 5 minutes, the RAID not healthy, or an “Always on” device off for 10 minutes.'],
];

function notificationsCard() {
  const s = cfg.alerts;
  return card('Notifications — the reminder strip',
    'Reminders along the top of Home. Each one has a ✕ to dismiss it everywhere, TVs included; next time’s (next week’s bin, the next race) still shows.',
    `<form class="form" data-form="alerts" style="padding:0 18px 12px">
      <div class="checks"><span class="field__l">Remind me about</span>${ALERT_KINDS.map(([k, t, hint]) => check(`al_${k}`, t, s[k], hint)).join('')}</div>
      <div class="form-grid" style="margin-top:14px">${field('“Top artists” for fresh announcements', input('top_artists', s.top_artists, 'type="number" min="1" max="500"'), 'Every pinned artist, plus this many of your most-played followed artists.')}</div>
      <div class="form-actions"><button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

const PUSH_KINDS = [
  ['onsale', 'Ticket on-sales & presales', 'Morning heads-up plus an urgent alert right before tickets drop (bypasses quiet hours).'],
  ['radar_new', 'New gigs on your radar', 'When Ticketmaster spots a new show near you by a top artist.'],
  ['gig_day', 'Gig days', 'Tomorrow and today reminders for your upcoming gigs.'],
  ['bins', 'Bin days', 'Evening-before and morning bin reminders.'],
  ['f1', 'F1 sessions', 'Three hours before qualifying, sprints and the race.'],
  ['releases', 'Album releases', 'The day before and the day an album comes out.'],
  ['vinyl', 'Vinyl pre-orders', 'Pre-orders due in the next week.'],
  ['down', 'Something’s down', 'A project or service offline, or low memory or disk space.'],
  ['machines', 'Other machines', 'Disk, temperature, RAID, or offline alerts on watched machines.'],
];

function pushCard() {
  const p = cfg.push || { configured: false, key_path: '', devices: [], settings: {} };
  const s = p.settings || {};
  const status = !p.configured
    ? `<div class="status-line"><span class="dot"></span>Add your Firebase service-account JSON at <code>${esc(p.key_path)}</code> to enable Android push.</div>`
    : p.devices.length
      ? `<div class="status-line"><span class="dot dot--ok"></span>Ready · ${p.devices.length} phone${p.devices.length === 1 ? '' : 's'} registered (${p.devices.map(d => esc(d.name)).join(', ')})</div>`
      : '<div class="status-line"><span class="dot dot--warn"></span>Open Citadel on your Android phone (on home Wi-Fi) to register it.</div>';
  const hours = Array.from({ length: 24 }, (_, h) => [h, `${String(h).padStart(2, '0')}:00`]);
  const leads = [[5, '5 minutes before'], [10, '10 minutes before'], [15, '15 minutes before'], [30, '30 minutes before'], [60, '1 hour before'], [120, '2 hours before']];
  return card('Phone push notifications',
    'Instant alerts sent straight to the Citadel Android app via Firebase Cloud Messaging — works even when Tailscale is off.',
    `${status}
    <form class="form" data-form="push" style="padding:0 18px 12px">
      <div class="checks" style="margin-bottom:12px">${check('push_enabled', 'Enable Android push notifications', s.enabled !== false)}</div>
      <div class="checks"><span class="field__l">Send to my phone</span>${PUSH_KINDS.map(([k, t, hint]) => check(`push_${k}`, t, !!s[k], hint)).join('')}</div>
      <div class="form-grid" style="margin-top:14px">
        ${field('Pre-sale urgent warning', select('onsale_lead_min', leads, s.onsale_lead_min ?? 15))}
        ${field('Morning heads-up from', select('morning_hour', hours, s.morning_hour ?? 8))}
        ${field('Quiet hours from', select('quiet_start', hours, s.quiet_start ?? 23))}
        ${field('Quiet hours until', select('quiet_end', hours, s.quiet_end ?? 8), 'Equal times disable quiet hours.')}
      </div>
      <div class="form-actions">${act('test-push', 'Send test', p.configured && p.devices.length ? '' : 'disabled')}<button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

const calRow = (c = {}) => `<div class="cal-row" data-cal data-id="${esc(c.id || '')}">
  ${field('Name', input('cal_name', c.name || 'Calendar', 'maxlength="40"'))}
  ${field('Colour', select('cal_colour', cfg.colours, c.colour || 'violet'))}
  ${field('Secret iCal address', input('cal_url', '', `type="password" autocomplete="off" spellcheck="false" placeholder="${c.has_url ? '•••• saved — leave blank to keep' : 'https://calendar.google.com/…/basic.ics'}"`), '', 'wide-m')}
  ${check('cal_home', 'Home tile', c.home !== false)}
  ${act('remove-cal', 'Remove', '', 'btn--danger')}</div>`;

function googleCalendarCard() {
  const s = cfg.widgets.diary.settings;
  const g = s.google || {};
  const syncedN = (g.calendars || []).filter(c => c.selected).length;
  const homeN = (g.calendars || []).filter(c => c.selected && c.home).length;
  const status = !g.configured
    ? '<div class="status-line"><span class="dot"></span>Add a Google Cloud OAuth Client ID and Client secret, save, then Connect.</div>'
    : g.expired
      ? '<div class="status-line status-line--err"><span class="dot dot--bad"></span>Google Calendar sign-in has expired — Reconnect below.</div>'
      : g.connected
        ? `<div class="status-line"><span class="dot dot--ok"></span>Connected${g.account ? ` as ${esc(g.account)}` : ''} · ${syncedN} in Schedule, ${homeN} on Home tile</div>`
        : '<div class="status-line"><span class="dot dot--warn"></span>Not connected yet.</div>';
  const link = gcalLink ? `<div class="form-grid" style="margin-top:12px">${field('Open this in a browser on the Citadel PC', `<input class="input" readonly data-select-all value="${esc(gcalLink)}">`,
    'Google only sends OAuth sign-ins back to 127.0.0.1, so finish on this PC. Afterwards every device sees your calendars.', 'wide')}</div>
    <div class="form-actions"><a class="btn btn--go" href="${esc(gcalLink)}" target="_blank" rel="noopener">Open Google sign-in</a></div>` : '';
  const calChecks = g.connected && (g.calendars || []).length
    ? `<div class="checks" style="margin-top:14px"><span class="field__l">Calendars</span>
        <div style="display:grid;gap:8px;margin-top:4px">${g.calendars.map(c =>
          `<div data-gcal-row style="display:flex;align-items:center;flex-wrap:wrap;gap:10px 18px;padding:8px 10px;border:1px solid var(--edge);background:var(--surface-2)">
            <span style="display:inline-flex;align-items:center;gap:8px;flex:1 1 180px;min-width:0;font-weight:600;color:var(--silver-hi)">
              <i style="display:inline-block;width:10px;height:10px;border-radius:2px;flex:none;background:${esc(c.colour || '#7986cb')}"></i>
              <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(c.name)}</span>
              ${c.primary ? '<span class="chip">Primary</span>' : ''}
            </span>
            <label class="check" style="margin:0"><input type="checkbox" name="gcal_pick" value="${esc(c.id)}"${c.selected ? ' checked' : ''}><span>Sync (Schedule)</span></label>
            <label class="check" style="margin:0"><input type="checkbox" name="gcal_home" value="${esc(c.id)}"${c.selected && c.home ? ' checked' : ''}${c.selected ? '' : ' disabled'}><span>Home tile</span></label>
          </div>`
        ).join('')}</div></div>`
    : '';
  const colourPick = g.connected
    ? `<div class="form-grid" style="margin-top:14px">${field('Event colours', select('colour_mode', [['google', "Google's own colours"], ['theme', 'Match Citadel theme']], g.colour_mode || 'google'))}</div>`
    : '';
  return card('Calendar — Google Calendar API',
    'Google Calendar API (<a href="https://console.cloud.google.com/apis/credentials" target="_blank" rel="noopener">Google Cloud Console</a>). Set the OAuth consent screen to <b>In production</b> so refresh tokens do not expire after 7 days, and add this <b>Authorised redirect URI</b>:',
    `<div style="padding:0 18px 10px"><input class="input" readonly data-select-all value="${esc(g.redirect_uri || '')}" aria-label="Redirect URI"></div>${status}${statusLine(live?.diary, 'diary')}
    <form class="form" data-form="diary-google" style="padding:0 18px 12px">
      <div class="form-grid">
        ${field('Client ID', input('google_client_id', g.client_id || '', 'placeholder="…apps.googleusercontent.com" spellcheck="false"'))}
        ${field('Client secret', input('google_client_secret', '', `type="password" autocomplete="off" spellcheck="false" placeholder="${g.has_client_secret ? '•••• saved — leave blank to keep' : 'paste it here'}"`))}
      </div>
      ${calChecks}${colourPick}
      <div class="form-actions">
        ${g.connected ? act('gcal-refresh', 'Refresh calendars') + act('gcal-logout', 'Disconnect', '', 'btn--danger') : ''}
        ${g.configured ? act('gcal-login', g.connected || g.expired ? 'Reconnect' : 'Connect Google', '', 'btn--go') : ''}
        ${act('refresh-widget', 'Sync now', 'data-id="diary"')}
        <button class="btn btn--solid" type="submit">Save</button>
      </div>${link}</form>`);
}

function diaryCard() {
  const s = cfg.widgets.diary.settings;
  return card('Calendar — iCal feeds & horizon',
    'Optional secret iCal addresses for non-Google calendars (or alongside Google Calendar API above).',
    `<form class="form" data-form="diary" style="padding:0 18px 12px">
      <div id="cals">${s.calendars.length ? s.calendars.map(calRow).join('') : '<p class="field__h" data-cals-empty>No iCal feeds configured.</p>'}</div>
      <div class="bar-actions" style="padding:10px 0 0">${act('add-cal', `${ico('play')}Add calendar`, '', 'btn--go')}</div>
      <div class="form-grid" style="margin-top:14px">${field('Look ahead (days)', input('horizon_days', s.horizon_days, 'type="number" min="7" max="365"'))}</div>
      <div class="form-actions">${act('refresh-widget', 'Sync now', 'data-id="diary"')}<button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

// ---- Music & news ------------------------------------------------------------------------------------------------------
const today = () => { const d = new Date(); return isoOf(d.getFullYear(), d.getMonth(), d.getDate()); };
const SOURCE_LABEL = { 'music-companion': 'Music Companion', manual: 'Added by you' };

function gigForm(g = {}) {
  const isEdit = Boolean(g.id);
  return `<form class="form" data-form="gig" data-id="${esc(g.id || '')}"><div class="form-grid">
      ${field('Artist', input('artist', g.artist, 'required maxlength="80"'))}
      ${field('Date', input('date', g.date, 'required type="date"'))}
      ${field('Venue', input('venue', g.venue, 'maxlength="80"'))}
      ${field('City', input('city', g.city, 'maxlength="60"'))}
      ${field('Doors (optional)', input('doors', g.doors, 'type="time"'))}
      ${field('Ticket link (optional)', input('ticket_url', g.ticket_url || '', 'type="url" placeholder="https://…"'))}
      ${field('Notes (optional)', input('notes', g.notes, 'maxlength="200" placeholder="e.g. block B, meeting Sam at 5"'), '', 'wide')}
    </div><div class="form-actions">${act('cancel', 'Cancel')}${isEdit ? act('dup-gig', 'Duplicate', `data-id="${g.id}"`) : ''}<button class="btn btn--solid" type="submit">${isEdit ? 'Save gig' : 'Add gig'}</button></div></form>`;
}

function gigsCard() {
  const dupAfter = editing?.kind === 'gig' && editing.id === 'new' && extras.gigs.some(x => x.id === editing.afterId) ? editing.afterId : null;
  const rows = extras.gigs.map(g => {
    if (editing?.kind === 'gig' && editing.id === g.id) return `<li class="item item--edit">${gigForm(g)}</li>`;
    const row = `<li class="item"><span class="item__icon">${ico('bolt')}</span>
        <div class="item__main"><b>${esc(g.artist)}</b>${g.date < today() ? '<span class="chip">Past</span>' : ''}
          <div class="item__sub">${esc(g.date)}${g.venue || g.city ? ` · ${esc([g.venue, g.city].filter(Boolean).join(', '))}` : ''}${g.doors ? ` · doors ${esc(g.doors)}` : ''}</div></div>
        <div class="item__acts">${act('edit-gig', 'Edit', `data-id="${g.id}"`)}${act('dup-gig', 'Duplicate', `data-id="${g.id}"`)}${act('delete-gig', 'Delete', `data-id="${g.id}" data-name="${esc(g.artist)}"`, 'btn--danger')}</div></li>`;
    return dupAfter === g.id ? `${row}<li class="item item--edit">${gigForm(editing.seed)}</li>` : row;
  }).join('');
  const adding = editing?.kind === 'gig' && editing.id === 'new' && !dupAfter ? `<li class="item item--edit">${gigForm(editing.seed)}</li>` : '';
  return card('Booked gigs', '',
    `<div class="bar-actions">${act('new-gig', `${ico('play')}Add gig`, '', 'btn--go')}</div><ul class="items">${adding}${rows || (adding ? '' : '<li class="item"><span class="field__h">No gigs yet.</span></li>')}</ul>`);
}

function artistsCard() {
  const list = extras.artists.artists;
  const muted = list.filter(a => a.status === 'mute').length;
  const opt = (v, l, cur) => `<option value="${v}"${cur === v ? ' selected' : ''}>${l}</option>`;
  const rows = list.map(a => `<li class="item" data-artist-row="${esc(a.name.toLowerCase())}"><span class="item__icon">${ico('disc')}</span>
      <div class="item__main"><b>${esc(a.name)}</b>${a.status === 'pin' ? '<span class="chip chip--new">Pinned</span>' : ''}${a.status === 'mute' ? '<span class="chip chip--warn">Muted</span>' : ''}
        <div class="item__sub">${esc(SOURCE_LABEL[a.source] || a.source)}${a.weight ? ` · score ${Math.round(a.weight)}` : ''}</div></div>
      <div class="item__acts"><select class="input input--sm" data-artist-status data-id="${a.id}" aria-label="Status of ${esc(a.name)}">${opt('follow', 'Follow', a.status)}${opt('pin', 'Pin', a.status)}${opt('mute', 'Mute', a.status)}</select>
        ${act('remove-artist', 'Remove', `data-id="${a.id}" data-name="${esc(a.name)}"`, 'btn--danger')}</div></li>`).join('');
  return card('Artists you follow', `${list.length} followed, ${muted} muted. <b>Pin</b> checks them first; <b>Mute</b> hides them.`,
    `<form class="bar-actions" data-form="artist-add" style="flex-wrap:wrap">
       <input class="input" name="name" required maxlength="80" placeholder="Follow an artist…" style="max-width:260px"><button class="btn btn--go" type="submit">Follow</button>
       ${act('resync', 'Resync from Music Companion', extras.artists.music_db ? '' : 'disabled title="Music Companion\'s database wasn\'t found"')}
       <input class="input" data-artist-filter placeholder="Filter this list…" style="max-width:220px;margin-left:auto" aria-label="Filter artists"></form>
     <ul class="items items--scroll">${rows || '<li class="item"><span class="field__h">No artists yet — follow one above, or resync from Music Companion.</span></li>'}</ul>`);
}

const typeChecks = (types, selected) => types.map(t => check(`type_${t}`, t, selected.includes(t))).join('');

function releasesCard() {
  const s = cfg.widgets.releases.settings;
  return card('Releases — new albums', '',
    `${statusLine(live?.releases, 'releases')}<form class="form" data-form="releases" style="padding:0 18px 12px"><div class="form-grid">
      ${field('Look back (days)', input('lookback_days', s.lookback_days, 'type="number" min="14" max="730"'), '')}
      ${field('Look ahead (days)', input('horizon_days', s.horizon_days, 'type="number" min="30" max="730"'), '')}
      ${field('Artists per sync', input('batch', s.batch, 'type="number" min="5" max="80"'), '')}
      </div><div class="checks"><span class="field__l">Include</span>${typeChecks(['Album', 'EP', 'Single'], s.types)}
        ${check('include_extras', 'Live albums, compilations and soundtracks', s.include_extras, '')}</div>
      <div class="form-actions">${act('refresh-widget', 'Sync now', 'data-id="releases"')}<button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

const shopRow = (x = {}) => `<div class="feedcfg shopcfg" data-shop data-id="${esc(x.id || '')}" data-kind="${esc(x.kind || 'shopify')}">
  ${input('s_name', x.name || '', 'placeholder="Name" maxlength="40" aria-label="Store name"')}${input('s_url', x.url || '', 'type="url" placeholder="https://store.example" aria-label="Store address"')}
  ${x.kind === 'wix' ? input('s_coll', '', 'placeholder="(whole shop)" disabled aria-label="Wix shops are watched whole"')
    : (x.kind === 'svart' || x.kind === 'plastichead') ? input('s_coll', '', 'placeholder="(pre-orders)" disabled aria-label="Watched automatically"')
    : input('s_coll', x.collection || '', `placeholder="${x.kind === 'juno' ? 'metal,rock,punk-hardcore' : 'pre-orders'}" maxlength="120" aria-label="${x.kind === 'juno' ? 'Juno sections' : 'Pre-order collection'}"`)}
  ${check('s_on', 'On', x.enabled !== false)}${act('check-shop', 'Check')}${act('remove-shop', 'Remove', '', 'btn--danger')}</div>`;

function vinylCard() {
  const s = cfg.widgets.vinyl.settings;
  return card('Vinyl radar — pre-orders', 'Shopify stores: the address plus the pre-order collection (<code>store.example/collections/<b>pre-orders</b></code>). Juno: genre sections, e.g. <code>metal,rock</code>.',
    `${statusLine(live?.vinyl, 'vinyl')}<form class="form" data-form="vinyl" style="padding:0 18px 12px">
      <div id="shops"><div class="field__l shopcfg__head"><span>Store</span><span>Address</span><span>Pre-order collection / Juno sections</span></div>${s.shops.map(shopRow).join('')}</div>
      <div class="bar-actions" style="padding:10px 0 4px">${act('add-shop', `${ico('play')}Add store`, '', 'btn--go')}</div>
      <div class="form-actions">${act('refresh-widget', 'Sync now', 'data-id="vinyl"')}<button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

const FULL_DATE = /^\d{4}-\d{2}-\d{2}$/;

/** The add form and the edit form are the same fields; editing fills them in, and a blank cover keeps the current one. */
function preorderForm(p = null) {
  const m = p?.meta || {};
  return `<form class="form" data-form="purchase" data-id="${p ? p.id : ''}"${p ? '' : ' style="padding:0 18px 12px"'}><div class="form-grid">
      ${field('Artist', input('artist', p?.artist || '', 'required maxlength="80"'))}
      ${field('Title', input('title', p?.title || '', 'required maxlength="200"'))}
      ${field('Variant (optional)', input('variant', m.variant || '', 'maxlength="120" placeholder="e.g. Ltd. clear vinyl"'))}
      ${field('Bought from (optional)', input('shop', m.shop || '', 'maxlength="60" placeholder="e.g. Metal Injection"'))}
      ${field('Release date (optional — leave blank if TBC)', input('date', p?.date && FULL_DATE.test(p.date) ? p.date : '', 'type="date"'))}
      ${field('Store/product page link (optional)', input('product_url', p?.url || '', 'type="url" placeholder="https://…"'), '', 'wide')}
      ${field(p ? 'New cover image address (optional)' : 'Cover image address (optional)', input('image_url', '', `type="url" placeholder="${p ? (m.image ? 'leave blank to keep the current cover' : 'https://…') : 'https://…'}"`), '', 'wide')}
      </div><div class="form-actions">${p ? act('cancel', 'Cancel') : ''}<button class="btn btn--solid" type="submit">${p ? 'Save changes' : 'Add purchase'}</button></div></form>`;
}

function purchasesCard() {
  const list = live?.vinyl?.data?.preorders || [];
  const rows = list.map(p => editing?.kind === 'preorder' && editing.id === p.id ? `<li class="item item--edit">${preorderForm(p)}</li>`
    : `<li class="item"><span class="item__icon">${ico('disc')}</span>
        <div class="item__main"><b>${esc(p.artist || '')}${p.artist ? ' — ' : ''}${esc(p.title)}</b>
          <div class="item__sub">${esc([p.meta?.variant || p.meta?.format, p.meta?.shop, p.date || 'TBC'].filter(Boolean).join(' · '))}</div></div>
        <div class="item__acts">${act('edit-preorder', 'Edit', `data-id="${p.id}"`)}</div></li>`).join('');
  return card('Vinyl pre-orders', 'Your confirmed pre-orders — correct one if it was bought somewhere else or as a different variant; a store’s later syncs won’t undo it. Below, add a record bought from a store that isn’t tracked.',
    `<ul class="items">${rows || '<li class="item"><span class="field__h">No confirmed pre-orders yet.</span></li>'}</ul>
     <div class="field__l" style="padding:14px 18px 6px">Add a purchase</div>${preorderForm()}`);
}

function radarCard() {
  const s = cfg.widgets.radar.settings;
  return card('Gig radar — Ticketmaster', 'Needs a free API key from <a href="https://developer.ticketmaster.com/" target="_blank" rel="noopener">developer.ticketmaster.com</a>.',
    `${statusLine(live?.radar, 'radar')}<form class="form" data-form="radar" style="padding:0 18px 12px"><div class="form-grid">
      ${field('API key', input('api_key', '', `type="password" autocomplete="off" spellcheck="false" placeholder="${s.has_api_key ? '•••• saved — leave blank to keep' : 'paste your Consumer Key'}"`), '', 'wide')}
      ${field('Your location (latitude, longitude)', input('latlong', s.latlong, 'placeholder="53.4808,-2.2426"'), 'Google Maps: right-click a place to copy its coordinates.')}
      ${field('Radius (miles)', input('radius_miles', s.radius_miles, 'type="number" min="5" max="500"'))}
      ${field('Artists per sync', input('batch', s.batch, 'type="number" min="5" max="300"'))}
      </div><div class="form-actions">${act('refresh-widget', 'Sync now', 'data-id="radar"')}<button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

// ---- News: front page, F1 spoiler shield, what it's learned, sections and their feeds -------------------------------------
const lines = text => String(text || '').split('\n').map(l => l.trim()).filter(Boolean);
const shortGp = name => String(name || '').replace(/ Grand Prix.*/, ' GP');
const when = epoch => new Date(epoch * 1000).toLocaleString('en-GB', { weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });

function newsFrontCard() {
  const s = cfg.widgets.news.settings;
  return card('News — front page', 'What the <a href="/#news">News page</a> opens on: the BBC’s and the Guardian’s <b>Most read</b> top 5s beside each section’s lead stories. Each section’s own tab shows its latest stories, with near-duplicates from different outlets merged into one.',
    `${statusLine(live?.news, 'news', 'Feeds')}${statusLine(live?.mostread, 'mostread', 'BBC Most read')}${statusLine(live?.guardianread, 'guardianread', 'Guardian Most read')}<form class="form" data-form="news-front" style="padding:0 18px 12px">
      <div class="checks">${check('most_read', 'Show the BBC’s Most read top 5', s.most_read, 'Read from bbc.co.uk once an hour.')}
        ${check('most_read_guardian', 'Show the Guardian’s Most read top 5', s.most_read_guardian, 'News and sport only, read from theguardian.com once an hour.')}</div>
      <div class="form-grid">
        ${field('Stories per section on the front page', select('front_per_section', [2, 3, 4, 5, 6, 8], s.front_per_section))}
        ${field('A section’s “latest” covers', select('latest_hours', [[12, '12 hours'], [24, '24 hours'], [48, '2 days'], [72, '3 days'], [168, 'a week']], s.latest_hours))}
        ${field('Stories shown per section', select('latest_cap', [10, 15, 20, 30, 40, 50], s.latest_cap), 'The rest are a click away in the Archive.')}
      </div><div class="form-actions">${act('refresh-widget', 'Sync now', 'data-id="news"')}<button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

function newsShieldCard() {
  const s = cfg.widgets.news.settings, f1 = newsExtra.f1;
  if (!f1) return card('F1 spoiler shield', '', '<p class="sx__intro">Couldn’t load the shield’s status.</p>');
  const sh = f1.shield || {};
  const status = !f1.enabled ? '<div class="status-line"><span class="dot"></span>Off — F1 stories show as normal.</div>'
    : sh.locked && sh.reason !== 'race' ? `<div class="status-line status-line--err"><span class="dot dot--warn"></span>On, hiding every F1-looking story: the calendar ${sh.reason === 'stale' ? 'is out of date' : 'hasn’t loaded yet'}.</div>`
    : sh.locked ? `<div class="status-line status-line--err"><span class="dot dot--warn"></span>Locked: ${esc(sh.rounds.map(r => shortGp(r.name)).join(', '))} — F1 stories since ${esc(when(sh.since))} are hidden until you mark it watched.</div>`
    : `<div class="status-line"><span class="dot dot--ok"></span>Ready${sh.next ? ` — locks at ${esc(shortGp(sh.next.name))} ${esc((sh.next.first_label || '').toLowerCase())}, ${esc(when(sh.next.first_session))}` : ''}.</div>`;
  const now = Date.now() / 1000;
  const started = (f1.rounds || []).filter(r => r.first_session && r.first_session <= now);
  const watched = s.f1_watched && s.f1_watched.season === f1.season ? s.f1_watched.round : '';
  const opts = [['', 'Not set — races over a week old count as watched'], [0, 'None this season yet'], ...started.map(r => [r.round, `Round ${r.round} · ${shortGp(r.name)} (${new Date(r.race * 1000).toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })})`])];
  return card('F1 spoiler shield', 'From each race weekend’s first session (sprint qualifying on a sprint weekend), F1 stories are hidden everywhere on the News page — Most read and the Archive included — until you say you’ve watched that race. Hidden headlines never even reach the browser. The calendar comes from the free <a href="https://api.jolpi.ca/" target="_blank" rel="noopener">Jolpica F1 API</a>, once a day.',
    `${status}${statusLine(live?.f1cal, 'f1cal', 'Calendar')}<form class="form" data-form="news-f1" style="padding:0 18px 12px" data-season="${esc(f1.season ?? '')}">
      <div class="checks">${check('f1_shield', 'Hide F1 spoilers', f1.enabled)}</div>
      <div class="form-grid">
        ${field('Watched up to', select('f1_watched', opts, watched), 'Or use “I’ve watched it” on the News page.')}
        ${field('Also treat these as F1 (one per line)', `<textarea class="input" name="f1_extra_terms" rows="3" spellcheck="false" placeholder="e.g. Toto Wolff&#10;Silverstone">${esc((s.f1_extra_terms || []).join('\n'))}</textarea>`, 'Drivers, teams and the weekend’s venue are already known.')}
      </div><div class="form-actions">${act('refresh-widget', 'Update calendar', 'data-id="f1cal"')}<button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

function newsLearningCard() {
  const L = newsExtra.learning;
  if (!L) return '';
  const kindName = { p: 'name', c: 'category', w: 'word', s: 'outlet' };
  const max = Math.max(1, ...L.topics.map(t => Math.abs(t.weight)));
  const topic = t => `<li class="lrn"><span class="lrn__label">${esc(t.label)} <small>${kindName[t.kind] || ''}</small></span>
      <span class="lrn__bar"><i class="${t.weight > 0 ? 'up' : 'down'}" style="width:${Math.round(Math.abs(t.weight) / max * 100)}%"></i></span>
      ${act('forget-topic', ico('x'), `data-key="${esc(t.key)}" aria-label="Forget ${esc(t.label)}" title="Forget this"`, 'btn--icon')}</li>`;
  const liked = L.topics.filter(t => t.weight > 0).slice(0, 15), disliked = L.topics.filter(t => t.weight < 0).slice(0, 15);
  const secName = id => cfg.widgets.news.settings.sections.find(x => x.id === id)?.name || id;
  const rules = L.rules.map(r => `<li class="item" style="grid-template-columns:minmax(0,1fr) auto"><div class="item__main"><b>${esc(r.term)}</b>${r.kind === 'source' ? '<span class="chip">outlet</span>' : ''}<span class="chip">${r.section ? esc(secName(r.section)) : 'everywhere'}</span></div>
      <div class="item__acts">${act('delete-rule', 'Remove', `data-id="${r.id}"`, 'btn--danger')}</div></li>`).join('');
  const secOpts = [['', 'Everywhere'], ...cfg.widgets.news.settings.sections.map(x => [x.id, `Only in ${x.name}`])];
  return card('What the News page has learned', 'Every 👍 or 👎 nudges the names, categories and words in that story (and a little, its outlet). Stories you’ve clearly gone off wait under “held back for you” on their section’s tab rather than disappearing. Old votes fade over a couple of months.',
    `<div class="lrn-cols"><div><h4 class="lrn__h">More of</h4>${liked.length ? `<ul class="lrn-list">${liked.map(topic).join('')}</ul>` : '<p class="sx__intro">Nothing yet — 👍 a story you liked.</p>'}</div>
      <div><h4 class="lrn__h">Less of</h4>${disliked.length ? `<ul class="lrn-list">${disliked.map(topic).join('')}</ul>` : '<p class="sx__intro">Nothing yet.</p>'}</div></div>
     <h4 class="lrn__h" style="padding:6px 18px 0">Never show</h4><ul class="items">${rules || '<li class="item"><span class="dim">No rules yet. Add one here, or pick one after a 👎.</span></li>'}</ul>
     <form class="form" data-form="news-rule" style="padding:0 18px 12px"><div class="form-grid">
       ${field('Never show stories about', input('term', '', 'maxlength="60" placeholder="e.g. Love Island" required'))}
       ${field('Where', select('section', secOpts, ''))}
     </div><div class="form-actions">${L.topics.length ? act('reset-learning', 'Forget everything learned', '', 'btn--danger') : ''}<button class="btn btn--solid" type="submit">Add rule</button></div></form>`);
}

const feedStatus = id => {
  const st = live?.news?.data?.feeds?.[id];
  if (!st) return '';
  return st.ok ? `<span class="feedcfg__st">✓ ${st.last24} in the last 24 h · ${st.items} in the feed</span>` : `<span class="feedcfg__st feedcfg__st--err">✗ ${esc(st.error)}</span>`;
};
const feedRow = (f = {}) => `<div class="feedcfg" data-feed data-id="${esc(f.id || '')}">
  ${input('f_name', f.name || '', 'placeholder="Name" maxlength="40" aria-label="Feed name"')}${input('f_url', f.url || '', 'type="url" placeholder="https://…/feed" aria-label="Feed address"')}
  ${check('f_on', 'On', f.enabled !== false)}<span class="feedcfg__acts">${act('test-feed', 'Test')}${act('remove-feed', 'Remove', '', 'btn--danger')}</span>
  <div class="feedcfg__result">${f.id ? feedStatus(f.id) : ''}</div></div>`;

function sectionBlock(sec, i, n, open = false) {
  const s = cfg.widgets.news.settings;
  const have = new Set(sec.feeds.map(f => f.url));
  const sugg = (s.suggested[sec.id] || []).filter(f => !have.has(f.url));
  const title = (sec.name || '').trim() || 'New section';
  const feedCount = sec.feeds.length;
  return `<details class="nsec" data-sec data-id="${esc(sec.id || '')}"${open ? ' open' : ''}>
    <summary class="nsec__summary">
      <span class="nsec__summary-main">
        <b data-sec-title>${esc(title)}</b>
        ${sec.enabled === false ? '<span class="chip chip--warn">Off</span>' : ''}
        ${sec.front !== false ? '<span class="chip">Front page</span>' : ''}
        <span class="chip">${feedCount} ${feedCount === 1 ? 'feed' : 'feeds'}</span>
        ${sec.personal ? '<span class="chip chip--new">My artists</span>' : ''}
      </span>
      <span class="nsec__acts">
        ${act('move-sec', ico('up'), `data-d="-1" aria-label="Move up" ${i === 0 ? 'disabled' : ''}`, 'btn--icon')}
        ${act('move-sec', ico('down'), `data-d="1" aria-label="Move down" ${i === n - 1 ? 'disabled' : ''}`, 'btn--icon')}
      </span>
    </summary>
    <div class="nsec__body">
      <div class="nsec__head">${input('s_name', sec.name || '', 'maxlength="30" placeholder="Section name" aria-label="Section name" required')}
        ${check('s_on', 'On', sec.enabled !== false)}${check('s_front', 'On the front page', sec.front !== false)}
        <label class="nsec__with"><span>Front-page tile</span><select class="input" name="s_with" aria-label="Front-page tile">${[['', 'Its own'], ...cfg.widgets.news.settings.sections.filter(x => x.id !== sec.id).map(x => [x.id, `Shared with ${x.name}`])].map(([v, l]) => `<option value="${esc(v)}"${(sec.front_with || '') === v ? ' selected' : ''}>${esc(l)}</option>`).join('')}</select></label>${sec.id === 'music' || sec.personal ? check('s_personal', 'Only stories about my artists', !!sec.personal, 'From Music Companion: artists you play, own on vinyl or have seen live. “Everything” is a click away on the page.') : ''}
        <span class="nsec__acts">${act('remove-sec', 'Remove section', '', 'btn--danger')}</span></div>
      <p class="nsec__hint">Feeds, in order of preference — when several carry the same story, the first one keeps it.</p>
      <div data-feeds>${sec.feeds.map(feedRow).join('')}</div>
      <div class="bar-actions" style="padding:10px 0 4px">${sugg.length ? `<select class="input nsec__sugg" data-suggest aria-label="Suggested sources"><option value="">Add a suggested source…</option>${sugg.map(f => `<option value="${esc(f.url)}" data-name="${esc(f.name)}">${esc(f.name)}</option>`).join('')}</select>` : ''}${act('add-feed', `${ico('plus')}Custom feed`, '', 'btn--go')}</div>
      <div class="form-grid" style="margin-top:8px">
        ${field('Hide stories mentioning (one per line)', `<textarea class="input" name="s_exclude" rows="3" spellcheck="false" placeholder="e.g. Strictly">${esc((sec.exclude || []).join('\n'))}</textarea>`)}
        ${field('Only show stories mentioning (one per line)', `<textarea class="input" name="s_include" rows="3" spellcheck="false" placeholder="Empty = everything">${esc((sec.include || []).join('\n'))}</textarea>`)}
        ${field('Keep in the archive for (days)', input('s_keep', sec.keep_days ?? 30, 'type="number" min="3" max="365"'), 'Saved and 👍 stories are kept for good.')}
      </div>
      <details class="nsec__lean"${(sec.favour || []).length || (sec.play_down || []).length ? ' open' : ''}><summary>Leanings — what this section favours and plays down</summary>
        <div class="form-grid" style="margin-top:8px">
          ${field('Favour (one per line)', `<textarea class="input" name="s_favour" rows="5" spellcheck="false" placeholder="e.g. space&#10;physics">${esc((sec.favour || []).join('\n'))}</textarea>`, 'Stories mentioning these move up.')}
          ${field('Play down (one per line)', `<textarea class="input" name="s_play_down" rows="5" spellcheck="false" placeholder="e.g. climate&#10;weather">${esc((sec.play_down || []).join('\n'))}</textarea>`, 'These sink down the list but aren’t hidden. A word, a feed’s own category (e.g. “Climate change”), or part of an address starting with “/” (e.g. /weather/).')}
        </div></details>
    </div>
  </details>`;
}

function newsSectionsCard() {
  const s = cfg.widgets.news.settings;
  return card('Sections and sources', `Reputable outlets only: tabloid sites (The Sun, the Mail, the Express, the Star, the Mirror, the Daily Record, Metro) are always refused, and their stories are dropped even if another feed links to them.`,
    `<form class="form" data-form="news-sections" style="padding:0 18px 12px"><div id="nsecs">${s.sections.map((x, i) => sectionBlock(x, i, s.sections.length)).join('')}</div>
      <div class="bar-actions" style="padding:12px 0 0">${act('add-sec', `${ico('plus')}Add section`, '', 'btn--go')}</div>
      <div class="form-actions">${act('refresh-widget', 'Sync now', 'data-id="news"')}<button class="btn btn--solid" type="submit">Save sections</button></div></form>`);
}

/** After a move/add/remove, only the first section can't go up and only the last can't go down. */
function renumberSections() {
  const all = $$('#nsecs [data-sec]');
  all.forEach((el, i) => { const [up, down] = $$('[data-do="move-sec"]', el); up.disabled = i === 0; down.disabled = i === all.length - 1; });
}

// ---- Music page: Spotify, the outside services, playlist defaults ----------------------------------------------------------
const svcResult = id => svcTests[id] ? `<div class="status-line${svcTests[id].ok ? '' : ' status-line--err'}"><span class="dot ${svcTests[id].ok ? 'dot--ok' : 'dot--bad'}"></span>${esc(svcTests[id].message)}</div>` : '';
const svcField = (svc, f) => field(f.label, input(`svc_${f.name}`, f.secret ? '' : svc.values[f.name],
  f.secret ? `type="password" autocomplete="off" spellcheck="false" placeholder="${svc.has[f.name] ? '•••• saved — leave blank to keep' : esc(f.placeholder || 'paste it here')}"` : `placeholder="${esc(f.placeholder)}" spellcheck="false"`));

function spotifyCard() {
  const sp = musicCfg.spotify, svc = musicCfg.services.find(x => x.id === 'spotify');
  const until = sp.login_until ? new Date(sp.login_until * 1000).toLocaleDateString('en-GB', { day: 'numeric', month: 'long', year: 'numeric' }) : '';
  const status = !svc.configured ? '<div class="status-line"><span class="dot"></span>Add your Spotify app’s client ID and secret, then Connect.</div>'
    : sp.expired ? '<div class="status-line status-line--err"><span class="dot dot--bad"></span>The login has run out (they last six months) — Connect again.</div>'
    : sp.connected ? `<div class="status-line${sp.days_left <= 14 ? ' status-line--err' : ''}"><span class="dot ${sp.days_left <= 14 ? 'dot--warn' : 'dot--ok'}"></span>Connected${sp.user ? ` as ${esc(sp.user)}` : ''} — login good until ${esc(until)} (${sp.days_left} days)</div>`
    : '<div class="status-line"><span class="dot dot--warn"></span>Not connected yet.</div>';
  const link = musicLink ? `<div class="form-grid" style="margin-top:12px">${field('Open this in a browser on the Citadel PC', `<input class="input" readonly data-select-all value="${esc(musicLink)}">`,
    'Spotify only sends logins back to 127.0.0.1, so it has to finish on this PC. Afterwards every device can use the Music page.', 'wide')}</div>
    <div class="form-actions"><a class="btn btn--go" href="${esc(musicLink)}" target="_blank" rel="noopener">Open the login page</a></div>` : '';
  return card('Spotify', `Uses your own Spotify app (<a href="https://developer.spotify.com/dashboard" target="_blank" rel="noopener">developer dashboard</a>; Premium needed). Add this <b>Redirect URI</b> to the app’s settings:`,
    `<div style="padding:0 18px 10px"><input class="input" readonly data-select-all value="${esc(sp.redirect_uri)}" aria-label="Redirect URI"></div>${status}${svcResult('spotify')}
    <form class="form" data-form="music-spotify" style="padding:0 18px 12px"><div class="form-grid">${svc.fields.map(f => svcField(svc, f)).join('')}</div>
      <div class="checks">${check('svc_enabled', 'Use Spotify', svc.enabled)}</div>
      <div class="form-actions">${sp.connected ? act('svc-test', 'Test', 'data-id="spotify"') + act('spotify-logout', 'Disconnect', '', 'btn--danger') : ''}
        ${svc.configured ? act('spotify-login', sp.connected ? 'Reconnect' : 'Connect', '', 'btn--go') : ''}<button class="btn btn--solid" type="submit">Save</button></div>${link}</form>`);
}

function playlistDefaultsCard() {
  const s = musicCfg.settings;
  return card('Playlists', '', `<form class="form" data-form="music-defaults" style="padding:0 18px 12px"><div class="form-grid">
      ${field('Name prefix on Spotify', input('prefix', s.prefix, 'maxlength="24"'), 'Every playlist Citadel makes is named with this in front.')}
      ${field('Rotating playlists refresh at', input('rotate_at', s.rotate_at, 'type="time"'))}
      ${field('Start the Spotify desktop app with', input('desktop_command', s.desktop_command, 'spellcheck="false"'), 'Used by Open Spotify on the Music page.', 'wide')}
    </div><div class="checks">${check('public', 'New playlists are public', s.public)}</div>
    <div class="form-actions"><button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

function servicesCard() {
  const rows = musicCfg.services.filter(x => x.id !== 'spotify').map(svc => `<div class="svc-row" data-svc="${esc(svc.id)}">
      <div class="svc-row__head"><b>${esc(svc.name)}</b>${svc.always_on ? '' : check('svc_enabled', 'On', svc.enabled)}${svc.link ? `<a class="feed__link" href="${esc(svc.link)}" target="_blank" rel="noopener">${svc.fields.length ? 'get a key' : 'site'}</a>` : ''}
        <span class="dim">${!svc.configured ? (svc.id === 'companion' ? '· database not found' : '· needs setting up') : ''}</span>${act('svc-test', 'Test', `data-id="${esc(svc.id)}"`)}</div>
      <p class="field__h" style="margin:4px 0 8px">${esc(svc.blurb)}${svc.path ? ` <code>${esc(svc.path)}</code>` : ''}</p>
      ${svc.fields.length ? `<div class="form-grid">${svc.fields.map(f => svcField(svc, f)).join('')}</div>` : ''}${svcResult(svc.id)}</div>`).join('');
  return card('Music services', 'Where the Music page gets what Spotify doesn’t give personal apps any more. Adding a service later is one file in <code>app/music/services/</code>.',
    `<form class="form" data-form="music-services" style="padding:0 18px 12px">${rows}<div class="form-actions"><button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

function musicHousekeepingCard() {
  return card('Housekeeping', '', `<div class="bar-actions">${act('music-discover', 'Refresh Discover now')}${act('music-forget', 'Forget Spotify matches', '', 'btn--danger')}</div>
    <p class="sx__intro">Songs are matched on Spotify once and remembered; forgetting makes them all look again (picks you made by hand are kept).</p>`);
}

const needMusic = fn => () => (musicCfg ? fn() : card('Spotify & playlists', '<span class="spin"></span>', ''));

// ---- Screens & devices ------------------------------------------------------------------------------------------
const PANEL_LABELS = { bins: ['Bins', ''], gigs: ['Next gig', ''], diary: ['Calendar', 'Anyone who can see the TV will see your events.'] };

function screensCard() {
  const s = cfg.screens;
  return card('TV / screens', '',
    `<form class="form" data-form="screens" style="padding:0 18px 12px">
      <div class="checks"><span class="field__l">Panels</span>${cfg.tv_panels.map(k => check(`panel_${k}`, PANEL_LABELS[k][0], s.panels.includes(k), PANEL_LABELS[k][1])).join('')}
        ${check('show_alerts', 'Show reminders banner (bin night, next event)', s.show_alerts)}</div>
      <div class="form-grid" style="margin-top:14px">${field('Seconds per panel', input('rotate_seconds', s.rotate_seconds, 'type="number" min="5" max="300"'))}</div>
      <div class="form-actions"><a class="btn" href="/tv" target="_blank" rel="noopener">Preview</a><button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

const pairCard = () => card('Pair a screen',
  'On the TV, open <code>' + esc(cfg.public_url) + '/tv</code> and enter the code it shows.',
  `<form class="form" data-form="pair" style="padding:0 18px 14px"><div class="form-grid">
    ${field('Code shown on the TV', input('code', '', 'required maxlength="8" autocomplete="off" placeholder="ABC-123"'))}
    ${field('Name it', input('name', 'Games room TV', 'maxlength="60"'))}</div>
    <div class="form-actions"><button class="btn btn--solid" type="submit">Pair screen</button></div></form>`);

const roleChip = r => (r === 'owner' ? '<span class="chip chip--new">Owner</span>' : '<span class="chip chip--vinyl">Screen</span>');

function devicesCard() {
  const profOpts = cur => [`<option value=""${!cur ? ' selected' : ''}>Default</option>`,
    ...cfg.profiles.filter(p => !p.is_default).map(p => `<option value="${esc(p.id)}"${cur === p.id ? ' selected' : ''}>${esc(p.name)}</option>`)].join('');
  const rows = cfg.devices.map(d => `<li class="item"><span class="item__icon">${ico(d.role === 'owner' ? 'home' : 'server')}</span>
    <div class="item__main"><b>${esc(d.name)}</b>${roleChip(d.role)}${d.current ? '<span class="chip">This device</span>' : ''}
      <div class="item__sub">last seen ${esc(ago(d.last_seen))}${d.user_agent ? ` · ${esc(d.user_agent.slice(0, 70))}` : ''}</div></div>
    <div class="item__acts">${d.role === 'owner' ? `<select class="input input--sm device-prof" data-device-profile data-id="${esc(d.id)}" aria-label="Profile for ${esc(d.name)}">${profOpts(d.profile_id)}</select>` : ''}${act('rename-device', 'Rename', `data-id="${esc(d.id)}" data-name="${esc(d.name)}"`)}${d.current ? '' : act('revoke-device', 'Revoke', `data-id="${esc(d.id)}" data-name="${esc(d.name)}"`, 'btn--danger')}</div></li>`).join('');
  return card('Devices', '', `<ul class="items">${rows}</ul>`);
}

function enrolCard() {
  const profOpts = [`<option value="">Default profile</option>`,
    ...cfg.profiles.filter(p => !p.is_default).map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`)].join('');
  const result = enrol ? `<div class="enrol"><div class="enrol__qr">${enrol.qr_svg}</div><div>
      <p class="sx__intro" style="padding:0 0 10px">Open on the new device or scan the code. Works once, for 15 minutes.</p>
      <input class="input" readonly value="${esc(enrol.url)}" data-select-all aria-label="Enrolment link"></div></div>` : '';
  return card('Add an owner device', '',
    `<div class="bar-actions"><select class="input input--sm device-prof" id="enrol-profile" aria-label="Profile for new device">${profOpts}</select>${act('new-enrol', `${ico('play')}Create a one-time link`, '', 'btn--go')}</div>${result}`);
}

// ---- Maintenance & logs ----------------------------------------------------------------------------------------------
const STATUS = { ok: ['dot--ok', 'Working'], running: ['dot--warn', 'Running now'], failing: ['dot--bad', 'Failing'], stale: ['dot--bad', 'Hasn’t synced for a while'],
  waiting: ['dot', 'Waiting for its first run'], 'not set up': ['dot', 'Not set up'] };
const dayStart = d => new Date(d.getFullYear(), d.getMonth(), d.getDate());
/** "04:00", "yesterday 04:00", "tomorrow 04:00", or "Mon 28 Sep 04:00". */
function whenLabel(epoch) {
  if (!epoch) return '—';
  const d = new Date(epoch * 1000), days = Math.round((dayStart(d) - dayStart(new Date())) / 86400000), hm = hhmm(epoch);
  return days === 0 ? `today ${hm}` : days === 1 ? `tomorrow ${hm}` : days === -1 ? `yesterday ${hm}` : `${d.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' })} ${hm}`;
}
const dur = s => (s == null ? '' : s < 1 ? '<1 s' : s < 90 ? `${Math.round(s)} s` : `${Math.round(s / 60)} min`);
const minLabel = s => (s >= 3600 ? `${s / 3600} h` : s >= 120 ? `${Math.round(s / 60)} min` : `${s} s`);

/** The cells of a schedule row that change as syncs happen; the editor next to them is never re-rendered under your hands. */
function jobStatusHtml(j) {
  const [dot, label] = STATUS[j.status] || ['dot', j.status];
  const next = j.next_run == null ? '—' : j.next_run <= maint.now ? 'due now' : whenLabel(j.next_run);
  const last = j.last_run ? `${whenLabel(j.last_run)}${j.seconds != null ? ` · ${dur(j.seconds)}` : ''}` : 'never';
  const fail = j.streak ? ` <span class="chip chip--warn">${j.streak} failed${j.streak === 1 ? '' : ' in a row'}</span>` : '';
  return `<span class="dot ${dot}" title="${esc(label)}"></span><div><span class="sched__state">${esc(label)}</span>${fail}
    <div class="item__sub sched__msg" title="${esc(j.message)}">${esc(j.message || (j.status === 'not set up' ? (j.hint || 'Add its key or address on its settings page') : ''))}</div>
    <div class="item__sub">last ${esc(last)} · next ${esc(next)}</div></div>`;
}

function scheduleEditor(j) {
  const sc = j.schedule, every = sc.mode === 'every';
  const unitS = !every ? 3600 : sc.seconds % 3600 === 0 ? 3600 : sc.seconds % 60 === 0 ? 60 : 1, amount = every ? sc.seconds / unitS : 1;     // the biggest unit that divides evenly
  return `<form class="sched__edit" data-form="schedule" data-id="${esc(j.id)}" aria-label="Schedule for ${esc(j.title)}">
    <select class="input input--sm" name="mode" data-sched-mode aria-label="How often">${[['daily', 'Daily at'], ['every', 'Every']].map(([v, l]) => `<option value="${v}"${sc.mode === v ? ' selected' : ''}>${l}</option>`).join('')}</select>
    <input class="input input--sm" type="time" name="at" value="${esc(sc.mode === 'daily' ? sc.at : (j.default_text.match(/\d\d:\d\d/) || ['04:00'])[0])}" ${every ? 'hidden' : ''} aria-label="Time of day">
    <span class="sched__every" ${every ? '' : 'hidden'}><input class="input input--sm" type="number" name="amount" min="1" max="10080" value="${amount}" aria-label="Interval"><select class="input input--sm" name="unit" aria-label="Unit">${[[1, 'sec'], [60, 'min'], [3600, 'hours']].map(([v, l]) => `<option value="${v}"${unitS === v ? ' selected' : ''}>${l}</option>`).join('')}</select></span>
    <button class="btn" type="submit">Save</button></form>`;
}

function jobRow(j) {
  const kind = j.local ? '<span class="chip">local</span>' : '';
  return `<li class="sched" data-job="${esc(j.id)}">
    <div class="sched__name"><b>${esc(j.title)}</b>${kind}<div class="item__sub">${esc(j.schedule_text)}${j.schedule_text === j.default_text ? '' : ` · default ${esc(j.default_text)}`}${j.min_interval >= 3600 ? ` · at most every ${esc(minLabel(j.min_interval))}` : ''}</div></div>
    ${scheduleEditor(j)}
    <div class="sched__status" data-job-status="${esc(j.id)}">${jobStatusHtml(j)}</div>
    <div class="item__acts">${act('run-job', 'Run now', `data-id="${esc(j.id)}" title="Run ${esc(j.title)} now"`)}${j.schedule_text === j.default_text ? '' : act('sched-default', 'Default', `data-id="${esc(j.id)}" title="Back to ${esc(j.default_text)}"`)}</div></li>`;
}

function scheduleCard() {
  const sync = maint.jobs.filter(j => j.kind === 'sync'), house = maint.jobs.filter(j => j.kind === 'maintenance');
  const bad = maint.jobs.filter(j => ['failing', 'stale'].includes(j.status));
  const banner = bad.length ? `<div class="status-line status-line--err"><span class="dot dot--bad"></span>${bad.map(j => `<b>${esc(j.title)}</b>`).join(', ')} ${bad.length === 1 ? 'needs' : 'need'} attention — see the message beneath ${bad.length === 1 ? 'it' : 'each'}, and the log below.</div>` : '';
  return card('Schedule', '',
    `${banner}<div class="sched__head"><span>Job</span><span>Schedule</span><span>Status</span><span></span></div>
     <ul class="items sched__list">${sync.map(jobRow).join('')}</ul>
     <div class="sx__sub hud">Housekeeping</div><ul class="items sched__list">${house.map(jobRow).join('')}</ul>
     <p class="sx__intro">Backups (last 7): <code>${esc(cfg.paths.database.replace(/[^/]+$/, ''))}backups/</code> — ${maint.backups.length ? esc(maint.backups.join(', ')) : 'none yet'}. To restore: stop the service, copy one over <code>hub.sqlite</code>, start it.</p>`,
    `<button class="btn" type="button" data-do="maint-refresh">Refresh</button>`);
}

const LEVEL_CHIP = { info: '<span class="chip">info</span>', warning: '<span class="chip chip--warn">warning</span>', error: '<span class="chip chip--bad">error</span>' };
function logRowHtml(e) {
  const d = new Date(e.ts * 1000);
  const when = `${d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })} ${hhmm(e.ts)}`;
  return `<li class="logrow logrow--${esc(e.level)}"><span class="logrow__t mono">${esc(when)}</span>${LEVEL_CHIP[e.level] || ''}<span class="logrow__s mono">${esc(e.source)}</span>
    <div class="logrow__m">${esc(e.message)}${e.detail ? `<details><summary>details</summary><pre>${esc(e.detail)}</pre></details>` : ''}</div></li>`;
}
function logListHtml() {
  if (!logs.items.length) return `<li class="item"><span class="field__h">${logf.level === 'warning' && !logf.q && !logf.source ? 'No warnings or errors — all quiet.' : 'Nothing matches that filter.'}</span></li>`;
  return logs.items.map(logRowHtml).join('') + (logs.items.length >= 200 ? '<li class="item"><span class="field__h">Showing the newest 200 — narrow the filter to see older entries.</span></li>' : '');
}

function logCard() {
  const c = logs.counts || {};
  const seg = [['warning', 'Problems'], ['all', 'Everything'], ['error', 'Errors only']].map(([v, l]) => `<button type="button" class="btn${logf.level === v ? ' is-on' : ''}" data-do="log-level" data-level="${v}">${l}</button>`).join('');
  return card('Event log', `Last 24 hours: <b>${c.error || 0}</b> errors, <b>${c.warning || 0}</b> warnings.`,
    `<div class="bar-actions logbar">${seg}
       <select class="input input--sm" data-log-source aria-label="Source"><option value="">All sources</option>${logs.sources.map(x => `<option value="${esc(x)}"${logf.source === x ? ' selected' : ''}>${esc(x)}</option>`).join('')}</select>
       <input class="input input--sm" data-log-q placeholder="Search…" value="${esc(logf.q)}" style="max-width:200px" aria-label="Search the log">
       ${act('maint-refresh', 'Refresh')}${act('log-clear', 'Clear log', '', 'btn--danger')}</div>
     <ul class="logrows" id="loglist">${logListHtml()}</ul>`);
}

const maintenanceTab = () => scheduleCard() + logCard();
const needsAttention = () => maint.jobs.some(j => ['failing', 'stale'].includes(j.status));
const logUrl = () => `/api/owner/logs?level=${logf.level}&limit=200${logf.source ? `&source=${encodeURIComponent(logf.source)}` : ''}${logf.q ? `&q=${encodeURIComponent(logf.q)}` : ''}`;
async function loadMaint() { [maint, logs] = await Promise.all([api.get('/api/owner/maintenance'), api.get(logUrl())]); }
/** Re-read and repaint just the changing parts (status cells + the log list) — never the schedule editors. */
async function paintMaint() {
  await loadMaint();
  maint.jobs.forEach(j => { const el = $(`[data-job-status="${CSS.escape(j.id)}"]`); if (el) el.innerHTML = jobStatusHtml(j); });
  const list = $('#loglist'); if (list) list.innerHTML = logListHtml();
  const secBtn = $('[data-sec="system"]'), subBtn = $('[data-subtab="schedule"]');
  if (secBtn) secBtn.classList.toggle('has-attn', needsAttention());
  if (subBtn) subBtn.classList.toggle('has-attn', needsAttention());
}

// ---- Appearance: Day/Night, Theme, and Styles -------------------------------------------------------------------------
// A device picks its mode (Day/Night), its theme (Citadel, LCARS, LCARS 25 or Borg) and a style for that theme's family
// (built-in Standard, COM/SCI/ENG/ENT for LCARS, or a custom style). Every style has a Day half and a Night half. Basic
// sets each half's four colours (primary, secondary, third, panel), see-through panels and a background picture, and
// palette.js works every other colour out from them; Advanced shows every colour token for both halves, and any one
// changed there is kept as an override (half.tokens) while the rest keep following Basic.
const FIT_LABELS = { cover: 'Fill the screen', contain: 'Show all of it', tile: 'Tile', center: 'Centre, actual size' };
const MODE_LABEL = { day: 'Day', night: 'Night' };
const BASIC = [['accent', 'Primary'], ['secondary', 'Secondary'], ['third', 'Third'], ['panel', 'Panel']];
const baseOf = (fam, m) => (cfg.appearance.base[fam] || cfg.appearance.base.citadel)[m];
const overrides = s => Object.keys(s?.day?.tokens || {}).length + Object.keys(s?.night?.tokens || {}).length;

function themePreview(t, m = mode()) {
  const isThemeTile = 'family' in t && !t.day && !t.night;
  const fam = t.family || familyOf(t.id);
  const std = stylesForFamily(fam)[0];
  const h = t[m] || std[m];
  const bg = h.background?.file ? `<img src="/backgrounds/${esc(h.background.file)}" alt="">` : '';
  const base = m === 'day' ? (fam === 'borg' ? '#e8efe9' : '#f2e8d5') : (fam === 'borg' ? '#030704' : '#07060a');
  const cls = t.id === 'lcars25' ? ' tp--lcars tp--lcars25' : fam === 'lcars' ? ' tp--lcars' : fam === 'borg' ? ' tp--borg' : '';
  const panelCol = isThemeTile && fam === 'lcars' && m === 'night' ? '#050407' : h.panel;
  const accentCol = isThemeTile && t.id === 'lcars25' && m === 'night' ? '#8577e0' : h.accent;
  return `<span class="tp${cls}" style="--tp-panel:${esc(panelCol)};--tp-accent:${esc(accentCol)};--tp-base:${base}">${bg}
    <span class="tp__card"><span class="tp__tick"></span><span class="tp__line"></span><span class="tp__line tp__line--short"></span></span></span>`;
}

const pct = (n, v, min, max, step) => `<span class="range"><input type="range" name="${n}" min="${min}" max="${max}" step="${step}" value="${v}"><output>${v}%</output></span>`;
function halfFields(m, h = {}, fam = 'citadel') {
  const bg = h.background || {}, base = baseOf(fam, m);
  const colour = ([k, label]) => { const v = h[k] || base[k];
    return field(label, `<span class="colour"><input type="color" name="${m}_${k}" value="${esc(v)}"><code>${esc(v)}</code>${k === 'panel' ? act('panel-reset', 'Reset', `data-half="${m}" title="Back to ${MODE_LABEL[m]}’s own panel colour"`, 'btn--icon-text') : ''}</span>`, ''); };
  return `<fieldset class="half" data-half="${m}"><legend>${ico(m === 'day' ? 'sun' : 'moon')}${MODE_LABEL[m]}</legend>
    <div class="form-grid">
      ${BASIC.map(colour).join('')}
      ${field('Panel see-through', pct(`${m}_panel_opacity`, h.panel_opacity ?? 100, 30, 100, 5), '')}
    </div>
    <div class="field__l" style="margin-top:14px">Background picture</div>
    <div class="bgpick">
      <span class="bgpick__thumb">${bg.file ? `<img src="/backgrounds/${esc(bg.file)}" alt="">` : '<span>None</span>'}</span>
      <label class="btn btn--go">${ico('plus')}Choose a picture…<input type="file" accept="image/jpeg,image/png,image/webp,image/gif" data-bg-file data-half="${m}" hidden></label>
      ${act('bg-remove', 'Remove', `data-half="${m}"${bg.file ? '' : ' hidden'}`)}
      <input type="hidden" name="${m}_bg_file" value="${esc(bg.file || '')}">
    </div>
    <div class="form-grid" style="margin-top:12px">
      ${field('Fit', select(`${m}_fit`, cfg.appearance.fits.map(f => [f, FIT_LABELS[f]]), bg.fit || 'cover'))}
      ${field('Dim the picture', pct(`${m}_dim`, bg.dim ?? 40, 0, 90, 5), '')}
    </div>
    <div class="checks">${check(`${m}_glow`, 'Accent glow in the corners', bg.glow !== false)}</div></fieldset>`;
}

/** Advanced: one row per colour token, a cell for Day and one for Night. A cell's value is filled in by paintTokens
 * (Basic's when it isn't overridden); data-set marks an override. */
function tokenCell(name, label, m, a, s) {
  const set = s[m]?.tokens?.[name];
  return `<span class="tok"${set ? ' data-set' : ''} data-tok="${esc(name)}" data-half="${m}"${set ? ` data-v="${esc(set)}"` : ''}>
    <input type="color" aria-label="${MODE_LABEL[m]} ${esc(label)}">${a ? '<input type="range" min="0" max="100" step="1" aria-label="Opacity">' : ''}
    <code></code><button type="button" class="tok__reset" data-do="tok-reset" title="Back to Basic">${ico('x')}</button></span>`;
}
function tokenTables(s) {
  return GROUPS.map(([g, label, only]) => {
    const rows = TOKENS.filter(x => x[2] === g).map(([name, l, , a]) => `<div class="tok-row"><span class="tok-row__l">${esc(l)}<small>${esc(name)}</small></span>
      ${tokenCell(name, l, 'day', a, s)}${tokenCell(name, l, 'night', a, s)}</div>`).join('');
    return `<details class="toks" open${only ? ` data-only="${only}"` : ''}><summary>${esc(label)}</summary>
      <div class="tok-row tok-row--head"><span></span><span>${ico('sun')}Day</span><span>${ico('moon')}Night</span></div>${rows}</details>`;
  }).join('');
}

function styleForm(s, view = 'basic') {
  const fam = s.family || family();
  return `<form class="form" data-form="style" data-id="${esc(s.id || '')}" data-view="${view}" data-family="${fam}">
    <div class="form-grid">
      ${field('Name', input('name', s.name || '', 'required maxlength="40" placeholder="e.g. Midnight blue"'))}
      ${field('Family', select('family', cfg.appearance.families.map(k => [k, FAMILY_LABEL[k] || k]), fam), 'LCARS styles work on both LCARS and LCARS 25.')}
      ${field('Preview', select('preview', [['night', 'Night'], ['day', 'Day']], mode()))}
    </div>
    <div class="bar-actions modepick theme-views">${[['basic', 'Basic'], ['advanced', 'Advanced']].map(([k, l]) =>
      `<button type="button" class="btn${k === view ? ' btn--go' : ''}" data-do="style-view" data-view="${k}" aria-pressed="${k === view}">${l}</button>`).join('')}
      <button type="button" class="chip chip--new" data-do="style-view" data-view="advanced" data-tok-count hidden></button></div>
    <div class="theme-basic"><div class="halves">${halfFields('day', s.day, fam)}${halfFields('night', s.night, fam)}</div>
    <p class="field__h" style="margin-top:6px">JPEG, PNG, WebP or GIF pictures, up to ${cfg.appearance.max_background_mb} MB. Previews live; nothing is kept until you save.</p></div>
    <div class="theme-adv">${tokenTables(s)}<div class="bar-actions">${act('tok-reset-all', 'Reset all to Basic')}</div></div>
    <div class="form-actions">${act('cancel', 'Cancel')}<button class="btn btn--solid" type="submit">${s.id ? 'Save style' : 'Create style'}</button></div></form>`;
}

/** A token cell's value: its colour, with the opacity range's see-through when it has one. */
function cellValue(c) {
  const col = c.querySelector('input[type=color]').value, r = c.querySelector('input[type=range]');
  return r ? alpha(col, Number(r.value)) : col;
}
/** The style the editor form describes right now (for the live preview and for saving). */
function readHalf(f, m, fam) {
  const el = n => f.elements[`${m}_${n}`], names = new Set(tokensFor(fam).map(x => x[0]));
  const tokens = Object.fromEntries($$(`.tok[data-half="${m}"][data-set]`, f).filter(c => names.has(c.dataset.tok)).map(c => [c.dataset.tok, c.dataset.v || cellValue(c)]));
  return { accent: el('accent').value, secondary: el('secondary').value, third: el('third').value, panel: el('panel').value, panel_opacity: Number(el('panel_opacity').value),
    background: { file: el('bg_file').value, fit: el('fit').value, dim: Number(el('dim').value), glow: el('glow').checked }, tokens };
}
function readStyle(f) {
  const fam = f.elements.family.value;
  return { name: val(f, 'name'), family: fam, day: readHalf(f, 'day', fam), night: readHalf(f, 'night', fam) };
}
/** Fill Advanced's cells: overridden ones show their own value, the rest what Basic works out right now. */
function paintTokens(f, s) {
  const derived = { day: derive(s.day, 'day', s.family), night: derive(s.night, 'night', s.family) };
  $$('.tok', f).forEach(c => {
    const v = c.dataset.v || derived[c.dataset.half][c.dataset.tok] || '#000000';
    const col = c.querySelector('input[type=color]'), r = c.querySelector('input[type=range]');
    if (document.activeElement !== col) col.value = solid(v);
    if (r && document.activeElement !== r) r.value = opacityOf(v);
    c.querySelector('code').textContent = v;
  });
  const n = overrides(s), chip = $('[data-tok-count]', f);
  chip.hidden = !n || f.dataset.view === 'advanced';
  chip.textContent = `${n} advanced change${n === 1 ? '' : 's'}`;
}
function previewStyle(f) {
  f.dataset.family = f.elements.family.value;
  const s = readStyle(f);
  applySpec(specOf(s, s.family), f.elements.preview.value);
  paintTokens(f, s);
  $$('.range output', f).forEach(o => { o.textContent = `${o.previousElementSibling.value}%`; });
  $$('.colour', f).forEach(c => { c.querySelector('code').textContent = c.querySelector('input').value; });
}

function appearanceParts() {
  const customs = cfg.appearance.styles, curTheme = theme(), curFam = family(), curStyle = style(), m = mode();
  const builtins = stylesForFamily(curFam);
  const famCustoms = customs.filter(s => s.family === curFam);
  const syncGroup = activeSyncGroup();
  const badgeText = syncGroup ? 'Synced' : 'On this device';
  const modes = ['day', 'night'].map(k => `<button type="button" class="btn${k === m ? ' btn--go' : ''}" data-do="use-mode" data-mode="${k}" aria-pressed="${k === m}">${ico(k === 'day' ? 'sun' : 'moon')}${MODE_LABEL[k]}</button>`).join('');
  const themeTiles = THEMES.map(t => `<button type="button" class="themepick${t.id === curTheme ? ' is-current' : ''}" data-do="use-theme" data-id="${esc(t.id)}" aria-pressed="${t.id === curTheme}">
      ${themePreview(t)}<span class="themepick__name">${esc(t.name)}${t.id === curTheme ? `<small>${ico('check')}${badgeText}</small>` : ''}</span></button>`).join('');
  const styleTiles = [
    ...builtins.map(s => ({ ...s, key: s.id, family: curFam })),
    ...famCustoms.map(s => ({ ...s, key: `c:${s.id}` })),
  ].map(s => `<button type="button" class="themepick${s.key === curStyle ? ' is-current' : ''}" data-do="use-style" data-id="${esc(s.key)}" aria-pressed="${s.key === curStyle}">
      ${themePreview(s)}<span class="themepick__name">${esc(s.name)}${s.key === curStyle ? `<small>${ico('check')}${badgeText}</small>` : ''}</span></button>`).join('');
  const rows = famCustoms.map(s => editing?.kind === 'style' && editing.id === s.id ? `<li class="item item--edit">${styleForm(s, editing.view)}</li>`
    : `<li class="item"><span class="item__icon item__icon--theme">${themePreview(s)}</span>
        <div class="item__main"><b>${esc(s.name)}</b>${`c:${s.id}` === curStyle ? `<span class="chip chip--new">${syncGroup ? 'Synced' : 'This device'}</span>` : ''}${s.day.background.file || s.night.background.file ? '<span class="chip">Background</span>' : ''}${overrides(s) ? '<span class="chip">Advanced</span>' : ''}
          <div class="item__sub">Day primary ${esc(s.day.accent)} · Night primary ${esc(s.night.accent)}</div></div>
        <div class="item__acts">${act('edit-style', 'Edit', `data-id="${esc(s.id)}"`)}${act('copy-style', 'Duplicate', `data-id="${esc(s.id)}"`)}${act('delete-style', 'Delete', `data-id="${esc(s.id)}" data-name="${esc(s.name)}"`, 'btn--danger')}</div></li>`).join('');
  const lv = motion.savedLevel(), motionRow = (curFam !== 'lcars' && curFam !== 'borg') ? ''
    : `<div class="bar-actions modepick modepick--motion"><span class="field__l">Motion</span>${motion.LEVEL_NAMES.map(([k, label]) =>
      `<button type="button" class="btn${k === lv ? ' btn--go' : ''}" data-do="use-motion" data-level="${k}" aria-pressed="${k === lv}">${label}</button>`).join('')}</div>`;
  const ovCur = currentOverlay();
  const overlayRow = curFam !== 'lcars' ? ''
    : `<div class="bar-actions modepick modepick--motion"><span class="field__l">Overlay</span>${LC_OVERLAYS.map(([k, label]) =>
      `<button type="button" class="btn${k === ovCur ? ' btn--go' : ''}" data-do="use-overlay" data-overlay="${k}" aria-pressed="${k === ovCur}">${label}</button>`).join('')}</div>`;
  const adding = editing?.kind === 'style' && editing.id === 'new' ? `<li class="item item--edit">${styleForm(editing.seed || { family: curFam }, editing.view)}</li>` : '';
  const themeIntro = syncGroup ? `Synced across the <code>${esc(syncGroup)}</code> profile group.` : '';
  return { curFam, builtins, themeIntro, modes, themeTiles, motionRow, overlayRow, styleTiles, adding, rows };
}

function appearanceThemeTab() {
  const { curFam, themeIntro, modes, themeTiles, motionRow, overlayRow, styleTiles } = appearanceParts();
  return card('Theme', themeIntro,
    `<div class="bar-actions modepick">${modes}</div><div class="themepicks">${themeTiles}</div>${motionRow}${overlayRow}`)
    + card(`${FAMILY_LABEL[curFam]} styles`, '',
    `<div class="themepicks">${styleTiles}</div>
     <div class="bar-actions">${act('goto-subtab', `${ico('palette')}Manage custom styles`, 'data-subtab="styles"', 'btn--go')}</div>`);
}

function appearanceStylesTab() {
  const { curFam, builtins, adding, rows } = appearanceParts();
  return card(`Custom styles · ${FAMILY_LABEL[curFam]}`, 'Create from any built-in style, or edit your own colours and backgrounds.',
    `<div class="bar-actions modepick modepick--motion"><span class="field__l">New style</span>${builtins.map(s => act('new-style', `${ico('plus')}${esc(s.name)}`, `data-from="${esc(s.id)}"`)).join('')}</div>
     <ul class="items">${adding}${rows || (adding ? '' : '<li class="item"><span class="field__h">No custom styles in this family yet.</span></li>')}</ul>`);
}

// ---- Profiles: per-device Home screen layouts, rail side, header items, and optional look sync ---------------------
let profSel = null;                     // active profile id in Profiles tab
let profDraft = null;                   // mutable copy of the selected profile while editing
const cardLabel = id => cfg?.home_cards?.find(c => c.id === id)?.label || id;
const ROW_HEIGHTS = [[0.75, 'Compact'], [1.0, 'Normal'], [1.15, 'Balanced'], [1.3, 'Tall']];
const CARD_SPANS = [[0, 'Auto'], [3, 'Quarter (3)'], [4, 'Third (4)'], [6, 'Half (6)'], [8, 'Two-thirds (8)'], [12, 'Full (12)']];

function ensureDraft() {
  const activeId = liveState?.profile?.id || 'default';
  if (!profSel || !cfg.profiles.some(p => p.id === profSel)) profSel = activeId;
  if (!profDraft || profDraft.id !== profSel) {
    const src = cfg.profiles.find(p => p.id === profSel) || cfg.profiles[0];
    profDraft = structuredClone(src);
  }
  return profDraft;
}

function computePreviewSpans(cards) {
  if (!cards.length) return [];
  const saved = cards.map(c => (Number(c.span) || 0) === 0 ? 0 : Math.max(2, Math.min(12, Number(c.span))));
  const autoIdx = saved.map((s, i) => (s === 0 ? i : -1)).filter(i => i >= 0);
  if (autoIdx.length) {
    const fixedIdx = saved.map((s, i) => (s > 0 ? i : -1)).filter(i => i >= 0);
    let fixedSum = fixedIdx.reduce((t, i) => t + saved[i], 0);
    const minAuto = autoIdx.length * 2;
    const out = [...saved];
    if (fixedIdx.length && fixedSum > 12 - minAuto) {
      const budget = Math.max(fixedIdx.length, 12 - minAuto);
      const scaled = fixedIdx.map(i => Math.max(1, Math.round(saved[i] * budget / fixedSum)));
      let diff = budget - scaled.reduce((a, b) => a + b, 0);
      const order = scaled.map((v, k) => [v, k]).sort((a, b) => b[0] - a[0]).map(x => x[1]);
      for (let k = 0; k < Math.abs(diff); k++) {
        const j = order[k % order.length];
        if (diff > 0) scaled[j]++; else if (scaled[j] > 1) scaled[j]--;
      }
      fixedIdx.forEach((i, k) => { out[i] = scaled[k]; });
      fixedSum = fixedIdx.reduce((t, i) => t + out[i], 0);
    }
    const rem = Math.max(autoIdx.length, 12 - fixedSum);
    const base = Math.floor(rem / autoIdx.length), extra = rem % autoIdx.length;
    autoIdx.forEach((i, k) => { out[i] = base + (k < extra ? 1 : 0); });
    return out;
  }
  const total = saved.reduce((a, b) => a + b, 0);
  if (total === 12) return saved;
  const out = saved.map(s => Math.max(1, Math.round(s * 12 / total)));
  let diff = 12 - out.reduce((a, b) => a + b, 0);
  if (diff !== 0) {
    const order = diff < 0 ? out.map((v, k) => [v, k]).sort((a, b) => b[0] - a[0]).map(x => x[1]) : out.map((_, k) => k);
    let guard = 0;
    while (diff !== 0 && guard++ < 48) {
      for (const j of order) {
        if (!diff) break;
        if (diff > 0) { out[j]++; diff--; } else if (out[j] > 1) { out[j]--; diff++; }
      }
    }
  }
  return out;
}

function profileContextBar() {
  const p = ensureDraft(), activeId = liveState?.profile?.id || 'default';
  const picker = cfg.profiles.map(x => `<button type="button" class="btn${x.id === p.id ? ' btn--go' : ''}" data-do="prof-pick" data-id="${esc(x.id)}" aria-pressed="${x.id === p.id}">${esc(x.name)}${x.id === activeId ? '<span class="chip chip--new">In use here</span>' : ''}</button>`).join('');
  return `<div class="sx__ctx"><span class="field__l">Profile</span><div class="sx__ctx-picks">${picker}</div>${act('prof-to-nav', 'Edit navigation →', `data-id="${esc(p.id)}"`, 'sx__ctx-link')}</div>`;
}

function profilesLayoutTab() {
  const p = ensureDraft();
  const placed = new Set(p.home.rows.flatMap(r => r.cards.map(c => c.id)));
  const hiddenCards = (cfg.home_cards || []).filter(c => !placed.has(c.id));
  const monitoringPlaced = placed.has('monitoring');

  const previewRows = p.home.rows.map(r => {
    const spans = computePreviewSpans(r.cards);
    const cells = r.cards.map((c, ci) => `<div class="prof-prev__cell" style="grid-column:span ${spans[ci]}"><b>${esc(cardLabel(c.id))}</b><small>${spans[ci]}/12</small></div>`).join('');
    return `<div class="prof-prev__row" style="flex:${r.height || 1}">${cells}</div>`;
  }).join('');

  const rowBlocks = p.home.rows.map((r, ri) => {
    const hVal = Number(r.height) || 1;
    const hOpts = ROW_HEIGHTS.some(([v]) => Math.abs(v - hVal) < 0.01) ? ROW_HEIGHTS : [...ROW_HEIGHTS, [hVal, `Custom (${hVal})`]];
    const cardRows = r.cards.map((c, ci) => {
      const sVal = Number(c.span) || 0;
      const sOpts = CARD_SPANS.some(([v]) => v === sVal) ? CARD_SPANS : [...CARD_SPANS, [sVal, `${sVal} cols`]];
      return `<div class="prof-card-row" data-prof-card data-row="${ri}" data-col="${ci}">
        <span class="prof-card-row__name">${esc(cardLabel(c.id))}</span>
        <select class="input input--sm" data-prof-span data-row="${ri}" data-col="${ci}" aria-label="Width for ${esc(cardLabel(c.id))}">${sOpts.map(([v, l]) => `<option value="${v}"${v === sVal ? ' selected' : ''}>${esc(l)}</option>`).join('')}</select>
        <span class="sc-row__tools">
          ${act('prof-card-move', ico('up'), `data-row="${ri}" data-col="${ci}" data-dr="-1" data-dc="0" title="Move to row above" aria-label="Move to row above"${ri === 0 ? ' disabled' : ''}`, 'btn--icon')}
          ${act('prof-card-move', ico('down'), `data-row="${ri}" data-col="${ci}" data-dr="1" data-dc="0" title="Move to row below" aria-label="Move to row below"${ri >= p.home.rows.length - 1 ? ' disabled' : ''}`, 'btn--icon')}
          ${act('prof-card-move', '←', `data-row="${ri}" data-col="${ci}" data-dr="0" data-dc="-1" title="Move left" aria-label="Move left"${ci === 0 ? ' disabled' : ''}`, 'btn--icon')}
          ${act('prof-card-move', '→', `data-row="${ri}" data-col="${ci}" data-dr="0" data-dc="1" title="Move right" aria-label="Move right"${ci >= r.cards.length - 1 ? ' disabled' : ''}`, 'btn--icon')}
          ${act('prof-card-hide', ico('x'), `data-row="${ri}" data-col="${ci}" title="Hide from Home" aria-label="Hide ${esc(cardLabel(c.id))}"`, 'btn--icon')}
        </span></div>`;
    }).join('');
    return `<div class="prof-row" data-prof-row="${ri}">
      <div class="prof-row__head"><b>Row ${ri + 1}</b>
        <select class="input input--sm" data-prof-height data-row="${ri}" aria-label="Row ${ri + 1} height">${hOpts.map(([v, l]) => `<option value="${v}"${Math.abs(v - hVal) < 0.01 ? ' selected' : ''}>${esc(l)}</option>`).join('')}</select>
        ${p.home.rows.length > 1 ? act('prof-row-del', 'Remove row', `data-row="${ri}"`, 'btn--danger') : ''}</div>
      <div class="prof-row__cards">${cardRows}</div></div>`;
  }).join('');

  const addRowBtns = p.home.rows.map((_, ri) => `<option value="${ri}">Row ${ri + 1}</option>`).join('');
  const hiddenTray = hiddenCards.length
    ? `<div class="prof-hidden"><div class="sx__sub hud" style="margin:0 0 8px">Hidden cards</div><div class="prof-hidden__list">${hiddenCards.map(c => `<div class="prof-hidden__item"><span>${esc(c.label)}</span>
        ${p.home.rows.length > 1 ? `<select class="input input--sm" data-prof-add-row aria-label="Row for ${esc(c.label)}">${addRowBtns}</select>` : ''}
        ${act('prof-card-add', `${ico('plus')}Add`, `data-id="${esc(c.id)}"`, 'btn--go')}</div>`).join('')}</div></div>` : '';

  return card(`Home layout · ${p.name} (${p.home.rows.length} / 4 rows)`, '',
    `<form class="form" data-form="profile" style="padding:0 18px 14px">
      <div class="prof-prev" aria-label="Home layout preview">${previewRows}</div>
      <div class="prof-rows">${rowBlocks}</div>
      <div class="bar-actions" style="padding:10px 0 4px">
        ${act('prof-row-add', `${ico('plus')}Add row`, p.home.rows.length >= 4 || !hiddenCards.length ? 'disabled' : '', 'btn--go')}
        ${!monitoringPlaced ? `<span style="margin-left:auto">${check('show_monitoring_card', 'Show Monitoring card on smaller screens', p.home.show_monitoring_card)}</span>` : ''}
      </div>
      ${hiddenTray}
      <div class="form-actions">${act('prof-reset', 'Load default layout')}<button class="btn btn--solid" type="submit">Save profile</button></div>
    </form>`);
}

function profilesHeaderTab() {
  const p = ensureDraft();
  const deskPath = p.rail === 'right' ? `/desk/left?wall&profile=${p.id}#home` : `/?profile=${p.id}#home`;
  const directUrl = `${cfg.public_url}${deskPath}`;
  return card(`Header & sync · ${p.name}`, '',
    `<form class="form" data-form="profile" style="padding:0 18px 14px">
      <div class="bar-actions modepick" style="padding:4px 0 12px"><span class="field__l">Navigation rail</span>
        ${[['left', 'Left (standard)'], ['right', 'Right (mirrored)']].map(([k, l]) => `<button type="button" class="btn${p.rail === k ? ' btn--go' : ''}" data-do="prof-rail" data-rail="${k}" aria-pressed="${p.rail === k}">${esc(l)}</button>`).join('')}
      </div>
      <div class="checks">
        ${check('show_host', 'Show host & IP address', p.header.show_host)}
        ${check('show_readout', 'Show live PC readout', p.header.show_readout)}
        ${check('show_volume', 'Show GoXLR volume buttons', p.header.show_volume)}
        ${check('show_bookmarks', 'Show Bookmarks bar', p.header.show_bookmarks)}
      </div>
      <div class="form-grid" style="margin-top:12px">
        ${field('Theme & Day/Night sync group (optional)', input('look_sync_group', p.look_sync_group || '', 'maxlength="32" pattern="[a-z0-9-]*" placeholder="e.g. gaming-desk (blank = independent)"'), 'Profiles sharing a group name stay in the same Theme, Style, Day/Night mode, Motion and Overlay.')}
        ${field('Direct window address', `<input class="input" readonly value="${esc(directUrl)}" data-select-all aria-label="Direct profile address">`, 'Open directly or assign a device in Devices &amp; screens.')}
      </div>
      <div class="form-actions"><button class="btn btn--solid" type="submit">Save profile</button></div>
    </form>`);
}

function profilesManageTab() {
  const p = ensureDraft();
  const tmpls = (cfg.profile_templates || []).map(t => `<option value="${esc(t.id)}">${esc(t.label)}</option>`).join('');
  return card(`Manage · ${p.name}`, 'Profiles set their own Home cards, header items, rail side and Navigation.',
    `<div class="bar-actions">
       ${act('prof-dup', 'Duplicate')}
       ${act('prof-rename', 'Rename')}
       ${p.is_default ? '' : act('prof-del', 'Delete', `data-id="${esc(p.id)}" data-name="${esc(p.name)}"`, 'btn--danger')}
     </div>
     <form class="form prof-new" data-form="profile-create" style="padding:0 18px 16px">
       <div class="prof-new__row">
         ${input('name', '', 'required maxlength="40" placeholder="New profile name (e.g. Gaming Left)"')}
         <select class="input" name="template" aria-label="Template">${tmpls}</select>
         <button class="btn btn--go" type="submit">${ico('plus')}Create profile</button>
       </div>
     </form>`);
}

// ---- Navigation: page names, which pages a phone has tabs for (the rest go under More), which the desktop rail shows,
// the order, and the desktop rail's groups (each page sits under one, or none). Every device shares one set unless a
// profile (or legacy device) saves its own. Home stays first; Curate, Audio and Settings keep their place at the foot (Ops). ----
let navScope = scopeParam || null;                    // 'shared' | 'profile:<id>' | 'device'
const navProfileId = () => (navScope?.startsWith('profile:') ? navScope.slice(8) : null);
const navSet = () => {
  const n = cfg.navigation, pid = navProfileId();
  if (pid) return n.profiles?.[pid] || n.shared;
  return navScope === 'device' ? (n.device || n.shared) : n.shared;
};
const navHasOwn = () => {
  const n = cfg.navigation, pid = navProfileId();
  if (pid) return !!n.profiles?.[pid];
  return navScope === 'device' && !!n.device;
};
const navRow = (p, groups) => `<div class="nav-row" data-nav data-id="${esc(p.id)}"${p.movable ? ' data-movable' : ''}>
  <span class="sc-row__preview">${ico(p.icon)}</span>
  ${input('nav_label', p.label, `maxlength="${cfg.navigation.max_label}" placeholder="${esc(p.default)}" aria-label="Name"`)}
  ${p.movable && groups.length ? select('nav_group', [['', 'No group'], ...groups.map(g => [g.id, g.label])], p.group).replace('<select', '<select aria-label="Group"') : '<span></span>'}
  <span class="nav-row__checks">
    <label class="check"><input type="checkbox" name="nav_phone"${p.phone ? ' checked' : ''}${p.id === 'home' ? ' disabled' : ''}><span>On phones</span></label>
    <label class="check"><input type="checkbox" name="nav_rail"${p.rail ? ' checked' : ''}${p.id === 'home' || p.id === 'settings' ? ' disabled' : ''}><span>On desktop</span></label>
  </span>
  <span class="sc-row__tools">${p.movable ? act('nav-up', ico('up'), 'aria-label="Move up" title="Move up"', 'btn--icon') + act('nav-down', ico('down'), 'aria-label="Move down" title="Move down"', 'btn--icon') : ''}</span></div>`;

const navGroupRow = (g = { id: `g${Date.now().toString(36)}`, label: '' }) => `<div class="nav-row nav-row--group" data-navgroup data-id="${esc(g.id)}">
  <span class="sc-row__preview">${ico('list')}</span>
  ${input('ng_label', g.label, `maxlength="${cfg.navigation.max_label}" required aria-label="Group name"`)}
  <span class="sc-row__tools">${act('ng-up', ico('up'), 'aria-label="Move up" title="Move up"', 'btn--icon')}${act('ng-down', ico('down'), 'aria-label="Move down" title="Move down"', 'btn--icon')}${act('ng-drop', 'Remove', '', 'btn--danger')}</span></div>`;
// The page list under the same headings as the rail: pages with no group straight under Home, then each group, then Ops
function navRows({ pages, groups }) {
  const names = Object.fromEntries(groups.map(g => [g.id, g.label]));
  let last = '';
  return pages.map(p => {
    const g = p.movable ? p.group : p.id === 'home' ? '' : 'ops';
    const head = g && g !== last ? `<div class="nav-head">${esc(names[g] || 'Ops')}</div>` : '';
    last = g;
    return head + navRow(p, groups);
  }).join('');
}

function navScopeState() {
  const n = cfg.navigation, activePid = liveState?.profile?.id || 'default';
  const activeUsesProf = !!n.profiles?.[activePid];
  const inUse = activeUsesProf ? `profile:${activePid}` : (n.device ? 'device' : 'shared');
  if (!navScope || (navScope === 'device' && !n.device) || (navProfileId() && !cfg.profiles.some(p => p.id === navProfileId()))) {
    navScope = inUse;
  }
  const scopeList = [
    ['shared', 'Every device', 'users'],
    ...cfg.profiles.map(p => [`profile:${p.id}`, p.name, 'cards']),
    ...(n.device ? [['device', 'This device (legacy)', 'phone']] : []),
  ];
  const scopes = scopeList.map(([k, label, icon]) =>
    `<button type="button" class="btn${k === navScope ? ' btn--go' : ''}" data-do="nav-scope" data-scope="${esc(k)}" aria-pressed="${k === navScope}">${ico(icon)}${esc(label)}${k === inUse ? '<span class="chip chip--new">In use here</span>' : ''}</button>`).join('');
  return { n, set: navSet(), hasOwn: navHasOwn(), scopes };
}

function navPagesTab() {
  const { set, hasOwn, scopes } = navScopeState();
  return card('Pages', '',
    `<div class="bar-actions modepick">${scopes}</div>
    <form class="form" data-form="navigation" style="padding:0 18px 12px">
      <div id="navs">${navRows(set)}</div>
      <div class="form-actions">${hasOwn ? act('nav-forget', 'Use every device’s') : ''}${act('nav-reset', 'Reset')}<button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

function navGroupsTab() {
  const { n, set, scopes } = navScopeState();
  return card('Desktop groups', '',
    `<div class="bar-actions modepick">${scopes}</div>
    <form class="form" data-form="navgroups" style="padding:0 18px 12px">
      <div id="navgroups">${set.groups.map(g => navGroupRow(g)).join('')}</div>
      <div class="form-actions">${act('ng-add', `${ico('plus')}Add group`, set.groups.length >= n.max_groups ? 'disabled' : '', 'btn--go')}<button class="btn btn--solid" type="submit">Save</button></div></form>`);
}

// ---- About -----------------------------------------------------------------------------------------------------
function aboutTab() {
  const rows = [['Version', cfg.version], ['Host', `${cfg.host} · ${cfg.ip}`], ['Address', cfg.public_url], ['Database', cfg.paths.database], ['Projects folder', cfg.paths.projects],
    ['Links / projects / devices', `${cfg.links.length} / ${cfg.projects.length} / ${cfg.devices.length}`]];
  return card('About', 'To move Citadel, copy <code>data/hub.sqlite</code> and <code>.env</code>.',
    `<ul class="items">${rows.map(([k, v]) => `<li class="item" style="grid-template-columns:200px 1fr"><span class="field__l">${esc(k)}</span><span class="mono" style="word-break:break-all">${esc(v)}</span></li>`).join('')}</ul>`);
}

const VIEWS = {
  'appearance/theme': appearanceThemeTab,
  'appearance/styles': appearanceStylesTab,
  'profiles/layout': profilesLayoutTab,
  'profiles/header': profilesHeaderTab,
  'profiles/manage': profilesManageTab,
  'navigation/pages': navPagesTab,
  'navigation/groups': navGroupsTab,
  'navigation/bookmarks': shortcutsCard,
  'workspace/links': linksTab,
  'workspace/projects': projectsTab,
  'workspace/remote': remoteTab,
  'calendar/google': googleCalendarCard,
  'calendar/ical': diaryCard,
  'calendar/weather': weatherCard,
  'calendar/bins': binsCard,
  'notifications/banner': notificationsCard,
  'notifications/push': pushCard,
  'news/front': newsFrontCard,
  'news/sections': newsSectionsCard,
  'news/learning': newsLearningCard,
  'news/f1': newsShieldCard,
  'spotify/connect': needMusic(spotifyCard),
  'spotify/playlists': needMusic(playlistDefaultsCard),
  'spotify/services': needMusic(servicesCard),
  'spotify/tools': needMusic(musicHousekeepingCard),
  'gigs/booked': gigsCard,
  'gigs/radar': radarCard,
  'gigs/artists': artistsCard,
  'vinyl/preorders': purchasesCard,
  'vinyl/shops': vinylCard,
  'vinyl/releases': releasesCard,
  'devices/enrolled': () => devicesCard() + enrolCard(),
  'devices/tv': () => screensCard() + pairCard(),
  'system/schedule': scheduleCard,
  'system/logs': logCard,
  'system/about': aboutTab,
};

function goRoute(nextSec, nextSub = null) {
  const sec = SECTIONS[nextSec] ? nextSec : 'appearance';
  const tabs = SECTIONS[sec].tabs;
  section = sec;
  subtab = nextSub && tabs.some(t => t[0] === nextSub) ? nextSub : tabs[0][0];
  editing = null;
  history.replaceState(null, '', `#${section}/${subtab}`);
  render();
}

function render() {
  if (editing?.kind !== 'style') { syncStyles(cfg.appearance.styles, cfg.appearance.migrated_presets); applySpec(); }   // ends any live preview; picks up edits made elsewhere
  const attn = needsAttention();
  $('#tabs').innerHTML = NAV_GROUPS.map(g => `<div class="sx__group" data-group="${esc(g.id)}">
    <div class="sx__group-label">${esc(g.label)}</div>
    <div class="sx__group-list">${g.sections.map(id => {
      const s = SECTIONS[id];
      return `<button type="button" role="tab" data-sec="${id}" aria-selected="${id === section}"${id === 'system' && attn ? ' class="has-attn"' : ''}>${ico(s.icon)}<span>${esc(s.label)}</span></button>`;
    }).join('')}</div></div>`).join('');
  const jump = $('#section-jump');
  if (jump) {
    jump.innerHTML = NAV_GROUPS.map(g => `<optgroup label="${esc(g.label)}">${g.sections.map(id =>
      `<option value="${id}"${id === section ? ' selected' : ''}>${esc(SECTIONS[id].label)}</option>`).join('')}</optgroup>`).join('');
  }
  const sec = SECTIONS[section];
  if (!sec.tabs.some(t => t[0] === subtab)) subtab = sec.tabs[0][0];
  const ctx = section === 'profiles' ? profileContextBar() : '';
  const body = VIEWS[`${section}/${subtab}`]();
  panel.innerHTML = `<div class="sx__head">
      <h1 class="sx__title">${esc(sec.label)}</h1>
      <nav class="sx__subtabs" role="tablist" aria-label="${esc(sec.label)} tabs">
        ${sec.tabs.map(([id, label]) => `<button type="button" role="tab" data-subtab="${id}" aria-selected="${id === subtab}"${section === 'system' && id === 'schedule' && attn ? ' class="has-attn"' : ''}>${esc(label)}</button>`).join('')}
      </nav>
    </div>
    ${ctx}
    <div class="sx__content">${body}</div>`;
  motion.phaseAll($('.sx__content') || panel);
}

async function load() {
  musicCfg = await api.get('/api/owner/music').catch(() => null);
  [newsExtra.learning, newsExtra.f1] = await Promise.all([api.get('/api/owner/news/learning').catch(() => null), api.get('/api/owner/news/f1').catch(() => null)]);
  [cfg, liveState, extras.artists, extras.gigs] = await Promise.all([api.get('/api/owner/config'), api.get('/api/owner/state'), api.get('/api/owner/artists'), api.get('/api/owner/gigs').then(r => r.gigs), loadMaint()]).then(r => r.slice(0, 4));
  live = liveState.widgets;
  if (!hostLook()) syncFromProfile(liveState.profile);
  profDraft = null;
  render();
}

async function run(fn, ok) {
  try { await fn(); if (ok) toast(ok); await load(); } catch (e) { toast(e.message); }
}

// ---- events ---------------------------------------------------------------------------------------------------------
$('#tabs').addEventListener('click', e => {
  const b = e.target.closest('[data-sec]');
  if (b) goRoute(b.dataset.sec);
});
$('#section-jump')?.addEventListener('change', e => {
  goRoute(e.target.value);
});
addEventListener('hashchange', () => {
  const [nextSec, nextSub] = parseRoute(location.hash);
  if (nextSec !== section || nextSub !== subtab) { section = nextSec; subtab = nextSub; editing = null; render(); }
});
panel.addEventListener('invalid', e => {
  const d = e.target.closest('details.nsec');
  if (d && !d.open) d.open = true;
}, true);

panel.addEventListener('change', e => {
  const gpick = e.target.closest('input[name="gcal_pick"]');
  if (gpick) {
    const h = gpick.closest('[data-gcal-row]')?.querySelector('input[name="gcal_home"]');
    if (h) { h.disabled = !gpick.checked; h.checked = gpick.checked; }
    return;
  }
  const file = e.target.closest('[data-bg-file]');
  if (file?.files?.[0]) {
    const f = file.closest('form'), half = file.closest('[data-half]'), m = file.dataset.half, pic = file.files[0];
    file.value = '';
    if (pic.size > cfg.appearance.max_background_mb * 1_000_000) { toast(`Pictures up to ${cfg.appearance.max_background_mb} MB, please`); return; }
    toast('Uploading…');
    fetch('/api/owner/appearance/backgrounds', { method: 'POST', headers: { 'X-Hub': '1', 'Content-Type': pic.type || 'application/octet-stream' }, body: pic })
      .then(async r => { const j = await r.json().catch(() => ({})); if (!r.ok) throw new Error(j.detail || `Upload failed (${r.status})`); return j; })
      .then(({ file: name }) => {
        f.elements[`${m}_bg_file`].value = name;
        $('.bgpick__thumb', half).innerHTML = `<img src="/backgrounds/${esc(name)}" alt="">`;
        half.querySelector('[data-do="bg-remove"]').hidden = false;
        previewStyle(f); toast('Picture added — save the style to keep it');
      }).catch(err => toast(err.message));
    return;
  }
  const sf = e.target.closest('[data-form="style"]');
  if (sf) { previewStyle(sf); return; }
  const scMode = e.target.closest('[name=sc_mode]');
  if (scMode) {
    const row = scMode.closest('[data-sc]');
    row.querySelector('[name=sc_icon]').closest('.field').classList.toggle('is-hidden', scMode.value !== 'builtin');
    row.querySelector('[name=sc_image]').closest('.field').classList.toggle('is-hidden', scMode.value !== 'image');
    return;
  }
  const mode = e.target.closest('[data-sched-mode]');
  if (mode) {                                                                    // show the time box for "Daily at", the number box for "Every"
    const f = mode.form, every = mode.value === 'every';
    f.elements.at.hidden = every; f.querySelector('.sched__every').hidden = !every;
    return;
  }
  const sugg = e.target.closest('[data-suggest]');
  if (sugg) {                                                                    // a suggested source becomes a feed row, ready to save
    const opt = sugg.selectedOptions[0];
    if (opt?.value) { $('[data-feeds]', sugg.closest('[data-sec]')).insertAdjacentHTML('beforeend', feedRow({ name: opt.dataset.name, url: opt.value })); opt.remove(); }
    sugg.value = '';
    return;
  }
  const src = e.target.closest('[data-log-source]');
  if (src) { logf.source = src.value; run(async () => {}); return; }
  const devProf = e.target.closest('[data-device-profile]');
  if (devProf) {
    run(() => api.patch(`/api/owner/devices/${devProf.dataset.id}`, { profile_id: devProf.value || null }), 'Profile assigned');
    return;
  }
  const profHeight = e.target.closest('[data-prof-height]');
  if (profHeight && profDraft) {
    profDraft.home.rows[Number(profHeight.dataset.row)].height = Number(profHeight.value);
    render();
    return;
  }
  const profSpan = e.target.closest('[data-prof-span]');
  if (profSpan && profDraft) {
    profDraft.home.rows[Number(profSpan.dataset.row)].cards[Number(profSpan.dataset.col)].span = Number(profSpan.value);
    render();
    return;
  }
  const pf = e.target.closest('[data-form="profile"]');
  if (pf && profDraft) {
    if (pf.elements.show_host) {
      profDraft.header = {
        show_host: on(pf, 'show_host'),
        show_readout: on(pf, 'show_readout'),
        show_volume: on(pf, 'show_volume'),
        show_bookmarks: on(pf, 'show_bookmarks'),
      };
    }
    if (pf.elements.show_monitoring_card) profDraft.home.show_monitoring_card = on(pf, 'show_monitoring_card');
    if (pf.elements.look_sync_group) profDraft.look_sync_group = val(pf, 'look_sync_group');
    return;
  }
  const sel = e.target.closest('[data-artist-status]');
  if (sel) run(() => api.patch(`/api/owner/artists/${sel.dataset.id}`, { status: sel.value }), 'Updated');
});
let logTimer;
panel.addEventListener('input', e => {
  const sf = e.target.closest('[data-form="style"]');
  if (sf && !e.target.matches('[data-bg-file]')) {
    const cell = e.target.closest('.tok');
    if (cell) { cell.dataset.set = ''; cell.dataset.v = cellValue(cell); }       // changed in Advanced: now an override
    previewStyle(sf);
    return;
  }
  const lq = e.target.closest('[data-log-q]');
  if (lq) { clearTimeout(logTimer); logTimer = setTimeout(() => { logf.q = lq.value.trim(); paintMaint().catch(err => toast(err.message)); }, 300); return; }
  const secName = e.target.closest('[data-sec] [name="s_name"]');
  if (secName) {
    const t = $('[data-sec-title]', secName.closest('[data-sec]'));
    if (t) t.textContent = secName.value.trim() || 'New section';
    return;
  }
  const box = e.target.closest('[data-artist-filter]');
  if (!box) return;
  const q = box.value.trim().toLowerCase();
  $$('[data-artist-row]').forEach(r => { r.hidden = !!q && !r.dataset.artistRow.includes(q); });
});

panel.addEventListener('focusin', e => { if (e.target.matches('[data-select-all]')) e.target.select(); });

panel.addEventListener('click', e => {
  const sub = e.target.closest('[data-subtab]');
  if (sub && !sub.dataset.do) { goRoute(section, sub.dataset.subtab); return; }
  const b = e.target.closest('[data-do]');
  if (!b) return;
  const d = b.dataset;
  switch (b.dataset.do) {
    case 'cancel': editing = null; render(); break;
    case 'goto-subtab': goRoute(d.section || section, d.subtab); break;
    case 'prof-to-nav':
      navScope = `profile:${d.id}`;
      goRoute('navigation', 'pages');
      break;
    case 'use-theme': {
      setTheme(d.id, cfg.appearance.styles); pushLookSync(); render();
      api.post('/api/owner/theme/sync-hardware', { family: familyOf(d.id) }).catch(() => {});
      const g = activeSyncGroup();
      toast(g ? `Theme synced across ${g}` : 'Theme set for this device'); break;
    }
    case 'use-style': {
      setStyle(d.id, cfg.appearance.styles); pushLookSync(); render();
      const g = activeSyncGroup();
      toast(g ? `Style synced across ${g}` : 'Style set for this device'); break;
    }
    case 'use-mode': setMode(d.mode); pushLookSync(); render(); break;
    case 'use-motion': motion.saveLevel(d.level); pushLookSync(); render(); break;
    case 'use-overlay': {
      try { localStorage.setItem('lc-overlay', d.overlay); } catch { /* private window: this page only */ }
      if (d.overlay === 'scan') delete document.documentElement.dataset.lcOverlay; else document.documentElement.dataset.lcOverlay = d.overlay;
      pushLookSync(); render(); break;
    }
    case 'new-style': {
      const curFam = family();
      const base = stylesForFamily(curFam).find(x => x.id === d.from) || stylesForFamily(curFam)[0];
      const seed = structuredClone(base);
      seed.id = ''; seed.name = ''; seed.family = curFam;
      section = 'appearance'; subtab = 'styles';
      history.replaceState(null, '', `#${section}/${subtab}`);
      editing = { kind: 'style', id: 'new', seed };
      render(); $('[data-form="style"] [name=name]')?.focus(); previewStyle($('[data-form="style"]')); break;
    }
    case 'style-view': {
      const f = b.closest('form'); f.dataset.view = d.view; if (editing) editing.view = d.view;
      $$('.theme-views [data-view]:not([data-tok-count])', f).forEach(x => { const on = x.dataset.view === d.view; x.classList.toggle('btn--go', on); x.setAttribute('aria-pressed', on); });
      previewStyle(f); break;
    }
    case 'tok-reset': { const c = b.closest('.tok'); delete c.dataset.set; delete c.dataset.v; previewStyle(b.closest('form')); break; }
    case 'tok-reset-all': { const f = b.closest('form'); $$('.tok[data-set]', f).forEach(c => { delete c.dataset.set; delete c.dataset.v; }); previewStyle(f); break; }
    case 'edit-style': section = 'appearance'; subtab = 'styles'; history.replaceState(null, '', `#${section}/${subtab}`); editing = { kind: 'style', id: d.id }; render(); previewStyle($('[data-form="style"]')); break;
    case 'copy-style': { const s = cfg.appearance.styles.find(x => x.id === d.id); section = 'appearance'; subtab = 'styles'; history.replaceState(null, '', `#${section}/${subtab}`); editing = { kind: 'style', id: 'new', seed: { ...structuredClone(s), id: '', name: `${s.name} copy`.slice(0, 40) } }; render(); previewStyle($('[data-form="style"]')); break; }
    case 'delete-style': if (confirm(`Delete the “${d.name}” style? Any device using it goes back to Standard.`)) run(() => api.del(`/api/owner/appearance/styles/${d.id}`), 'Style deleted'); break;
    case 'panel-reset': { const f = b.closest('form'); f.elements[`${d.half}_panel`].value = baseOf(f.elements.family.value, d.half).panel; previewStyle(f); break; }
    case 'bg-remove': { const f = b.closest('form'); f.elements[`${d.half}_bg_file`].value = ''; $('.bgpick__thumb', b.closest('[data-half]')).innerHTML = '<span>None</span>'; b.hidden = true; previewStyle(f); break; }
    case 'new-link': editing = { kind: 'link', id: 'new' }; render(); $('[data-form="link"] input')?.focus(); break;
    case 'edit-link': editing = { kind: 'link', id: Number(d.id) }; render(); break;
    case 'new-project': editing = { kind: 'project', id: 'new' }; render(); $('[data-form="project"] input')?.focus(); break;
    case 'new-remote': editing = { kind: 'remote', id: 'new' }; render(); $('[data-form="remote"] input')?.focus(); break;
    case 'edit-remote': editing = { kind: 'remote', id: Number(d.id) }; render(); break;
    case 'delete-remote': if (confirm(`Delete “${d.name}” from Remote access?`)) run(() => api.del(`/api/owner/remote/${d.id}`), 'Device deleted'); break;
    case 'move-remote': {
      const list = cfg.remote, i = Number(d.i), j = i + Number(d.d);
      if (j < 0 || j >= list.length) break;
      [list[i], list[j]] = [list[j], list[i]];
      run(() => api.post('/api/owner/remote/reorder', { ids: list.map(x => x.id) }));
      break;
    }
    case 'edit-project': editing = { kind: 'project', id: d.id }; render(); break;
    case 'pin-link': run(() => api.post(`/api/owner/links/${d.id}/pin`, { pinned: d.to === 'true' }), d.to === 'true' ? 'Pinned' : 'Unpinned'); break;
    case 'launchpad-project': run(() => api.post(`/api/owner/projects/${d.id}/launchpad`, { show: d.to === 'true' }), d.to === 'true' ? 'Added to the Launchpad' : 'Taken off the Launchpad'); break;
    case 'pin-project': run(() => api.post(`/api/owner/projects/${d.id}/pin`, { pinned: d.to === 'true' }), d.to === 'true' ? 'Pinned' : 'Unpinned'); break;
    case 'new-gig': editing = { kind: 'gig', id: 'new' }; render(); $('[data-form="gig"] input')?.focus(); break;
    case 'edit-gig': editing = { kind: 'gig', id: Number(d.id) }; render(); break;
    case 'dup-gig': {
      const gid = Number(d.id), f = b.closest('[data-form="gig"]');
      const src = f
        ? { artist: val(f, 'artist'), date: val(f, 'date'), venue: val(f, 'venue'), city: val(f, 'city'), doors: val(f, 'doors'), ticket_url: val(f, 'ticket_url'), notes: val(f, 'notes') }
        : extras.gigs.find(x => x.id === gid);
      if (!src) break;
      editing = { kind: 'gig', id: 'new', afterId: gid, seed: { ...src, id: '' } };
      render();
      const inp = $('[data-form="gig"] input[name="artist"]');
      inp?.focus(); inp?.select();
      break;
    }
    case 'edit-preorder': editing = { kind: 'preorder', id: Number(d.id) }; render(); break;
    case 'delete-gig': if (confirm(`Delete the ${d.name} gig?`)) run(() => api.del(`/api/owner/gigs/${d.id}`), 'Gig deleted'); break;
    case 'remove-artist': if (confirm(`Stop following ${d.name}? Their found items will disappear.`)) run(() => api.del(`/api/owner/artists/${d.id}`), 'Removed'); break;
    case 'resync': run(async () => { const r = await api.post('/api/owner/artists/resync'); toast(`Music Companion: ${r.added} new artist${r.added === 1 ? '' : 's'} followed, ${r.updated} refreshed`); }); break;
    case 'spotify-login': run(async () => { const r = await api.post('/api/owner/music/spotify/login'); musicLink = r.url;
      if (['127.0.0.1', 'localhost'].includes(location.hostname)) window.open(r.url, '_blank', 'noopener'); }, ['127.0.0.1', 'localhost'].includes(location.hostname) ? 'Opened Spotify’s login page' : 'Open the link below on the Citadel PC'); break;
    case 'spotify-logout': if (confirm('Disconnect Spotify? Playlists stay on your account; Citadel just stops updating them.')) run(async () => { await api.post('/api/owner/music/spotify/logout'); musicLink = null; }, 'Disconnected'); break;
    case 'gcal-login': run(async () => { const r = await api.post('/api/owner/diary/google/login'); gcalLink = r.url;
      if (['127.0.0.1', 'localhost'].includes(location.hostname)) window.open(r.url, '_blank', 'noopener'); }, ['127.0.0.1', 'localhost'].includes(location.hostname) ? 'Opened Google sign-in page' : 'Open the link below on the Citadel PC'); break;
    case 'gcal-logout': if (confirm('Disconnect Google Calendar? Your calendars stay untouched; Citadel just stops syncing them.')) run(async () => { await api.post('/api/owner/diary/google/logout'); gcalLink = null; }, 'Disconnected'); break;
    case 'gcal-refresh': run(async () => { await api.post('/api/owner/diary/google/calendars/refresh'); }, 'Calendar list refreshed'); break;
    case 'svc-test': b.disabled = true; b.textContent = 'Testing…';
      api.post(`/api/owner/music/services/${d.id}/test`).then(r => { svcTests[d.id] = r; render(); }).catch(err => toast(err.message)); break;
    case 'music-forget': if (confirm('Forget every Spotify match? They’ll be looked up again as playlists are built.')) run(async () => { const r = await api.del('/api/owner/music/matches'); toast(`Forgot ${r.forgotten} matches`); }); break;
    case 'music-discover': run(() => api.post('/api/owner/music/discover/refresh'), 'Discover is being worked out — a minute or two'); break;
    case 'add-shop': $('#shops').insertAdjacentHTML('beforeend', shopRow()); $('#shops [data-shop]:last-child input')?.focus(); break;
    case 'remove-shop': b.closest('[data-shop]').remove(); break;
    case 'check-shop': {
      const row = b.closest('[data-shop]');
      const url = row.querySelector('[name=s_url]').value.trim(), collection = row.querySelector('[name=s_coll]').value.trim();
      if (!url) { toast('Enter the store’s address first'); break; }
      b.disabled = true; b.textContent = 'Checking…';
      api.post('/api/owner/shops/check', { url, collection, kind: row.dataset.kind || 'shopify' })
        .then(r => toast(r.ok ? `${r.vinyl_preorders} vinyl pre-orders among ${r.products} products (${r.currency || 'currency unknown'}). e.g. ${r.sample.slice(0, 2).join(' · ')}${r.note ? ` — ${r.note}` : ''}` : r.error))
        .catch(err => toast(err.message))
        .finally(() => { b.disabled = false; b.textContent = 'Check'; });
      break;
    }
    case 'add-feed': { const list = $('[data-feeds]', b.closest('[data-sec]')); list.insertAdjacentHTML('beforeend', feedRow()); $('[data-feed]:last-child input', list)?.focus(); break; }
    case 'remove-feed': b.closest('[data-feed]').remove(); break;
    case 'test-feed': {
      const row = b.closest('[data-feed]'), url = row.querySelector('[name=f_url]').value.trim(), out = $('.feedcfg__result', row);
      if (!url) { toast('Enter the feed’s address first'); break; }
      b.disabled = true; b.textContent = 'Testing…';
      api.post('/api/owner/news/test-feed', { url })
        .then(r => {
          out.innerHTML = r.ok ? `<span class="feedcfg__st">✓ ${esc(r.title || 'A feed')} — ${r.items} stories, ${r.last24} in the last 24 h${r.images ? `, ${r.images} with pictures` : ''}. e.g. “${esc(r.sample[0] || '')}”</span>` : `<span class="feedcfg__st feedcfg__st--err">✗ ${esc(r.error)}</span>`;
          const name = row.querySelector('[name=f_name]');
          if (r.ok && !name.value.trim() && r.title) name.value = r.title.slice(0, 40);
        })
        .catch(err => toast(err.message)).finally(() => { b.disabled = false; b.textContent = 'Test'; });
      break;
    }
    case 'move-sec': {
      e.preventDefault(); e.stopPropagation();
      const sec = b.closest('[data-sec]'), other = Number(d.d) < 0 ? sec.previousElementSibling : sec.nextElementSibling;
      if (other) { Number(d.d) < 0 ? other.before(sec) : other.after(sec); renumberSections(); }
      break;
    }
    case 'remove-sec': {
      const sec = b.closest('[data-sec]'), name = sec.querySelector('[name=s_name]').value.trim() || 'this section';
      if ($$('[data-sec]').length < 2) { toast('Keep at least one section'); break; }
      if (confirm(`Remove ${name}? Its stories go once you save (anything saved or liked stays in the Archive).`)) { sec.remove(); renumberSections(); }
      break;
    }
    case 'add-sec': {
      $('#nsecs').insertAdjacentHTML('beforeend', sectionBlock({ name: '', enabled: true, front: true, keep_days: 30, feeds: [], include: [], exclude: [] }, 1, 1, true));
      renumberSections(); $('#nsecs [data-sec]:last-child [name=s_name]')?.focus();
      break;
    }
    case 'forget-topic': run(() => api.del(`/api/owner/news/learning/topics?key=${encodeURIComponent(d.key)}`), 'Forgotten'); break;
    case 'delete-rule': run(() => api.del(`/api/owner/news/rules/${d.id}`), 'Rule removed'); break;
    case 'reset-learning': if (confirm('Forget everything the News page has learned from your 👍 and 👎? Your “Never show” rules stay.')) run(() => api.post('/api/owner/news/learning/reset'), 'Learning reset'); break;
    case 'delete-link': if (confirm(`Delete the “${d.name}” link?`)) run(() => api.del(`/api/owner/links/${d.id}`), 'Link deleted'); break;
    case 'delete-project': if (confirm(`Delete “${d.name}”? It will be stopped first. Your project's files are not touched.`)) run(() => api.del(`/api/owner/projects/${d.id}`), 'Project deleted'); break;
    case 'move-link': case 'move-project': {
      const isLink = b.dataset.do === 'move-link';
      const list = isLink ? cfg.links : cfg.projects;
      const i = Number(d.i), j = i + Number(d.d);
      if (j < 0 || j >= list.length) break;
      [list[i], list[j]] = [list[j], list[i]];
      run(() => api.post(`/api/owner/${isLink ? 'links' : 'projects'}/reorder`, { ids: list.map(x => (isLink ? x.id : x.slug)) }));
      break;
    }
    case 'refresh-widget': run(async () => { await api.post(`/api/owner/widgets/${d.id}/refresh`); await new Promise(r => setTimeout(r, 2500)); }, 'Syncing…'); break;
    case 'run-job': run(async () => { await api.post(`/api/owner/maintenance/${d.id}/run`); await new Promise(r => setTimeout(r, 1500)); }, 'Started'); break;
    case 'sched-default': run(() => api.put(`/api/owner/maintenance/${d.id}/schedule`, { mode: 'default' }), 'Back to the default schedule'); break;
    case 'maint-refresh': paintMaint().then(() => toast('Refreshed')).catch(err => toast(err.message)); break;
    case 'log-level': logf.level = d.level; run(async () => {}); break;
    case 'log-clear': if (confirm('Clear the whole event log?')) run(() => api.del('/api/owner/logs'), 'Log cleared'); break;
    case 'add-cal': $('[data-cals-empty]')?.remove(); $('#cals').insertAdjacentHTML('beforeend', calRow()); break;
    case 'sc-add': $('#scs').insertAdjacentHTML('beforeend', scRow()); $('#scs [data-sc]:last-child [name=sc_label]')?.focus(); break;
    case 'sc-remove': b.closest('[data-sc]').remove(); break;
    case 'nav-up': { const r = b.closest('[data-nav]'), o = r.previousElementSibling; if (o?.hasAttribute('data-movable')) o.before(r); b.focus(); break; }
    case 'nav-down': { const r = b.closest('[data-nav]'), o = r.nextElementSibling; if (o?.hasAttribute('data-movable')) o.after(r); b.focus(); break; }
    case 'nav-scope': navScope = d.scope; render(); break;
    case 'ng-up': { const r = b.closest('[data-navgroup]'); r.previousElementSibling?.before(r); b.focus(); break; }
    case 'ng-down': { const r = b.closest('[data-navgroup]'); r.nextElementSibling?.after(r); b.focus(); break; }
    case 'ng-drop': b.closest('[data-navgroup]').remove(); $('[data-do="ng-add"]').disabled = false; break;
    case 'ng-add': $('#navgroups').insertAdjacentHTML('beforeend', navGroupRow()); $('#navgroups [data-navgroup]:last-child [name=ng_label]')?.focus(); b.disabled = $$('#navgroups [data-navgroup]').length >= cfg.navigation.max_groups; break;
    case 'nav-forget': {
      const pid = navProfileId();
      if (pid) run(async () => { await api.del(`/api/owner/navigation/profile/${encodeURIComponent(pid)}`); }, 'This profile uses every device’s again');
      else run(async () => { await api.del('/api/owner/navigation/device'); navScope = 'shared'; }, 'This device uses every device’s again');
      break;
    }
    case 'nav-reset': {
      const pid = navProfileId(), who = pid ? ` on ${cfg.profiles.find(p => p.id === pid)?.name || pid}` : navScope === 'device' ? ' on this device' : ' for every device';
      if (confirm(`Put every page back to its own name, place, tabs and group, and the groups back to Command, Science and Engineering${who}?`)) {
        run(() => api.put('/api/owner/navigation', { pages: [], device: navScope === 'device', ...(pid ? { profile_id: pid } : {}) }), 'Navigation reset');
      }
      break;
    }
    case 'prof-pick': profSel = d.id; profDraft = null; render(); break;
    case 'prof-rail': if (profDraft) { profDraft.rail = d.rail === 'right' ? 'right' : 'left'; render(); } break;
    case 'prof-dup': {
      const p = ensureDraft(), n = prompt('Name the copy', `${p.name} copy`.slice(0, 40));
      if (n?.trim()) run(async () => { const created = await api.post('/api/owner/profiles', { name: n.trim(), copy_from: p.id }); profSel = created.id; profDraft = null; }, 'Profile created');
      break;
    }
    case 'prof-rename': {
      const p = ensureDraft(), n = prompt('Name this profile', p.name);
      if (n?.trim()) run(async () => {
        await api.put(`/api/owner/profiles/${encodeURIComponent(p.id)}`, { name: n.trim(), rail: p.rail, header: p.header, home: p.home, look_sync_group: p.look_sync_group });
      }, 'Renamed');
      break;
    }
    case 'prof-del': if (confirm(`Delete the “${d.name}” profile? Any devices using it go back to Default.`)) run(async () => {
      await api.del(`/api/owner/profiles/${encodeURIComponent(d.id)}`);
      profSel = 'default'; profDraft = null;
    }, 'Profile deleted'); break;
    case 'prof-card-move': if (profDraft) {
      const ri = Number(d.row), ci = Number(d.col), dr = Number(d.dr), dc = Number(d.dc);
      const rows = profDraft.home.rows;
      if (dc !== 0) {
        const list = rows[ri].cards, j = ci + dc;
        if (j >= 0 && j < list.length) { [list[ci], list[j]] = [list[j], list[ci]]; render(); }
      } else if (dr !== 0) {
        const target = ri + dr;
        if (target >= 0 && target < rows.length) {
          const [moved] = rows[ri].cards.splice(ci, 1);
          rows[target].cards.push(moved);
          if (!rows[ri].cards.length) rows.splice(ri, 1);
          render();
        }
      }
      break;
    }
    case 'prof-card-hide': if (profDraft) {
      const ri = Number(d.row), ci = Number(d.col), rows = profDraft.home.rows;
      if (rows.length === 1 && rows[0].cards.length <= 1) { toast('Keep at least one card on Home'); break; }
      rows[ri].cards.splice(ci, 1);
      if (!rows[ri].cards.length) rows.splice(ri, 1);
      render();
      break;
    }
    case 'prof-card-add': if (profDraft) {
      const selRow = b.closest('.prof-hidden__item')?.querySelector('[data-prof-add-row]');
      const ri = selRow ? Number(selRow.value) : (profDraft.home.rows.length - 1);
      const row = profDraft.home.rows[ri] || profDraft.home.rows[0];
      if (row.cards.length >= 6) { toast('A row holds at most 6 cards — add another row first'); break; }
      row.cards.push({ id: d.id, span: 0 });
      render();
      break;
    }
    case 'prof-row-add': if (profDraft && profDraft.home.rows.length < 4) {
      const placed = new Set(profDraft.home.rows.flatMap(r => r.cards.map(c => c.id)));
      const next = (cfg.home_cards || []).find(c => !placed.has(c.id));
      if (!next) break;
      profDraft.home.rows.push({ height: 1.0, cards: [{ id: next.id, span: 0 }] });
      render();
      break;
    }
    case 'prof-row-del': if (profDraft && profDraft.home.rows.length > 1) {
      profDraft.home.rows.splice(Number(d.row), 1);
      render();
      break;
    }
    case 'prof-reset': if (profDraft) {
      const def = cfg.profiles.find(x => x.is_default);
      if (def) {
        profDraft.header = { show_host: true, show_readout: true, show_volume: true, show_bookmarks: true };
        profDraft.home = {
          rows: [
            { height: 1.15, cards: [{ id: 'now', span: 3 }, { id: 'gigs', span: 3 }, { id: 'diary', span: 3 }, { id: 'remote', span: 3 }] },
            { height: 1.0, cards: [{ id: 'releases', span: 4 }, { id: 'vinyl', span: 4 }, { id: 'radar', span: 4 }] },
            { height: 0.95, cards: [{ id: 'projects', span: 4 }, { id: 'launchpad', span: 4 }, { id: 'system', span: 4 }] },
          ],
          show_monitoring_card: true,
        };
        render();
        toast('Default layout loaded — press Save profile to keep it');
      }
      break;
    }
    case 'sc-up': { const r = b.closest('[data-sc]'); if (r.previousElementSibling) r.previousElementSibling.before(r); break; }
    case 'sc-down': { const r = b.closest('[data-sc]'); if (r.nextElementSibling) r.nextElementSibling.after(r); break; }
    case 'sc-import': {
      const have = new Set($$('[data-sc] [name=sc_url]').map(i => i.value.trim()));
      const fresh = cfg.links.filter(l => !have.has(l.url));
      fresh.forEach(l => $('#scs').insertAdjacentHTML('beforeend', scRow({ label: l.name, url: l.url, icon_mode: 'site' })));
      toast(fresh.length ? `Added ${fresh.length} — press Save to keep them` : 'Every link is already here');
      break;
    }
    case 'remove-cal': b.closest('[data-cal]').remove(); break;
    case 'new-enrol': run(async () => {
      const pid = $('#enrol-profile')?.value || null;
      enrol = await api.post('/api/owner/devices/enrol', { role: 'owner', name: 'New owner device', profile_id: pid });
    }); break;
    case 'rename-device': { const n = prompt('Name this device', d.name); if (n?.trim()) run(() => api.patch(`/api/owner/devices/${d.id}`, { name: n.trim() }), 'Renamed'); break; }
    case 'revoke-device': if (confirm(`Revoke “${d.name}”? It will be signed out straight away.`)) run(() => api.del(`/api/owner/devices/${d.id}`), 'Device revoked'); break;
    case 'test-push': api.post('/api/owner/push/test', {}).then(r => toast(r.failed ? `Sent ${r.sent}, failed ${r.failed}` : `Test sent to ${r.sent} phone${r.sent === 1 ? '' : 's'}`)).catch(err => toast(err.message)); break;
  }
});

function parseEnv(text) {
  const env = {};
  for (const line of text.split('\n').map(l => l.trim()).filter(Boolean)) {
    const i = line.indexOf('=');
    if (i < 1) throw new Error(`Environment: “${line}” should look like KEY=value`);
    env[line.slice(0, i).trim()] = line.slice(i + 1).trim();
  }
  return env;
}

panel.addEventListener('submit', e => {
  e.preventDefault();
  const f = e.target, kind = f.dataset.form;
  if (kind === 'link') {
    const body = { name: val(f, 'name'), subtitle: val(f, 'subtitle'), url: val(f, 'url'), icon: val(f, 'icon'), health_url: val(f, 'health_url') || null,
      is_primary: on(f, 'is_primary'), show_guest: on(f, 'show_guest'), tier: on(f, 'more') ? 'more' : 'main', pinned: on(f, 'pinned'), for_media: on(f, 'for_media'), for_music: on(f, 'for_music'), for_sql: on(f, 'for_sql'), for_ai: on(f, 'for_ai'), for_house: on(f, 'for_house'), for_casino: on(f, 'for_casino'), for_labels: on(f, 'for_labels'), for_holodeck: on(f, 'for_holodeck'), for_lab: on(f, 'for_lab'), for_sensors: on(f, 'for_sensors'), for_vitals: on(f, 'for_vitals'), for_mtg: on(f, 'for_mtg'), for_starbridge: on(f, 'for_starbridge') };
    const id = f.dataset.id;
    run(async () => { await (id ? api.put(`/api/owner/links/${id}`, body) : api.post('/api/owner/links', body)); editing = null; }, 'Link saved');
  } else if (kind === 'profile-create') {
    const name = val(f, 'name'), template = val(f, 'template') || 'default';
    run(async () => {
      const created = await api.post('/api/owner/profiles', { name, template });
      profSel = created.id; profDraft = null;
      section = 'profiles'; subtab = 'layout';
      history.replaceState(null, '', `#${section}/${subtab}`);
    }, 'Profile created');
  } else if (kind === 'profile') {
    const p = ensureDraft();
    const body = {
      name: p.name, rail: p.rail,
      header: f.elements.show_host
        ? { show_host: on(f, 'show_host'), show_readout: on(f, 'show_readout'), show_volume: on(f, 'show_volume'), show_bookmarks: on(f, 'show_bookmarks') }
        : { ...p.header },
      home: {
        rows: p.home.rows.map(r => ({ height: Number(r.height) || 1, cards: r.cards.map(c => ({ id: c.id, span: Number(c.span) || 0 })) })),
        show_monitoring_card: f.elements.show_monitoring_card ? on(f, 'show_monitoring_card') : p.home.show_monitoring_card,
      },
      look_sync_group: f.elements.look_sync_group ? val(f, 'look_sync_group') : (p.look_sync_group || ''),
    };
    run(async () => { await api.put(`/api/owner/profiles/${encodeURIComponent(p.id)}`, body); profDraft = null; }, 'Profile saved');
  } else if (kind === 'navigation') {
    const pages = $$('[data-nav]', f).map(r => ({ id: r.dataset.id, label: $('[name=nav_label]', r).value.trim(), phone: $('[name=nav_phone]', r).checked, rail: $('[name=nav_rail]', r).checked,
      ...($('[name=nav_group]', r) ? { group: $('[name=nav_group]', r).value } : {}) }));
    const pid = navProfileId(), device = navScope === 'device';
    run(() => api.put('/api/owner/navigation', { pages, device, ...(pid ? { profile_id: pid } : {}) }),
      pid ? `Saved for ${cfg.profiles.find(p => p.id === pid)?.name || pid}` : device ? 'Saved for this device' : 'Saved for every device');
  } else if (kind === 'navgroups') {
    // The groups alone: the pages go back as they're saved (a removed group's pages fall to no group)
    const groups = $$('[data-navgroup]', f).map(r => ({ id: r.dataset.id, label: $('[name=ng_label]', r).value.trim() }));
    const pages = navSet().pages.map(({ id, label, default: d, phone, rail, group }) => ({ id, label: label === d ? '' : label, phone, rail, group }));
    const pid = navProfileId(), device = navScope === 'device';
    run(() => api.put('/api/owner/navigation', { pages, groups, device, ...(pid ? { profile_id: pid } : {}) }),
      pid ? `Groups saved for ${cfg.profiles.find(p => p.id === pid)?.name || pid}` : device ? 'Groups saved for this device' : 'Groups saved for every device');
  } else if (kind === 'project') {
    let env;
    try { env = parseEnv(val(f, 'env')); } catch (err) { toast(err.message); return; }
    const body = { name: val(f, 'name'), description: val(f, 'description'), kind: val(f, 'kind'), url: val(f, 'url') || null,
      port: val(f, 'port') ? Number(val(f, 'port')) : null, cwd: val(f, 'cwd'), command: val(f, 'command'), env, lan_visible: !on(f, 'local_only'), enabled: on(f, 'enabled'), pinned: on(f, 'pinned'),
      show_projects: on(f, 'show_projects'), show_launchpad: on(f, 'show_launchpad'), autostart: on(f, 'autostart'), icon: val(f, 'icon'), for_music: on(f, 'for_music'), for_sql: on(f, 'for_sql') };
    const slug = f.dataset.slug;
    run(async () => {
      const res = await (slug ? api.put(`/api/owner/projects/${slug}`, body) : api.post('/api/owner/projects', { ...body, slug: val(f, 'slug') }));
      editing = null;
      if (res.warnings?.length) setTimeout(() => toast(res.warnings.join(' ')), 300);
    }, 'Project saved');
  } else if (kind === 'remote') {
    const body = { name: val(f, 'name'), address: val(f, 'address'), viewer: val(f, 'viewer'), ssh_user: val(f, 'ssh_user'), always_on: f.elements.always_on.checked, mac: val(f, 'mac') }, id = f.dataset.id;
    run(async () => { await (id ? api.put(`/api/owner/remote/${id}`, body) : api.post('/api/owner/remote', body)); editing = null; }, 'Device saved');
  } else if (kind === 'style') {
    const s = readStyle(f), id = f.dataset.id;
    run(async () => {
      const saved = await (id ? api.put(`/api/owner/appearance/styles/${id}`, s) : api.post('/api/owner/appearance/styles', s));
      editing = null;
      if (!id && saved.family === family()) { setStyle(`c:${saved.id}`, [saved]); pushLookSync(); }   // a brand-new style in this family: use it straight away
    }, id ? 'Style saved' : 'Style created');
  } else if (kind === 'shortcuts') {
    const shortcuts = $$('[data-sc]', f).map(r => ({
      id: r.dataset.id || undefined, label: r.querySelector('[name=sc_label]').value.trim(), url: r.querySelector('[name=sc_url]').value.trim(),
      icon_mode: r.querySelector('[name=sc_mode]').value, icon: r.querySelector('[name=sc_icon]').value, image: r.querySelector('[name=sc_image]').value.trim(),
    })).filter(x => x.url || x.label);                                        // an untouched "Add shortcut" row is ignored
    run(() => api.put('/api/owner/widgets/shortcuts/settings', { show: on(f, 'sc_show'), shortcuts }), 'Shortcuts saved — fetching icons');
  } else if (kind === 'weather') {
    run(() => api.put('/api/owner/widgets/weather/settings', { latlong: val(f, 'latlong'), place: val(f, 'place') }), 'Weather saved — syncing');
  } else if (kind === 'bins') {
    run(() => api.put('/api/owner/widgets/bins/settings', { uprn: val(f, 'uprn'), put_out_hour: Number(val(f, 'put_out_hour')),
      alert_streams: Object.keys(cfg.streams).filter(k => on(f, `stream_${k}`)) }), 'Bins saved — syncing');
  } else if (kind === 'diary-google') {
    const body = { google_client_id: val(f, 'google_client_id') };
    const sec = val(f, 'google_client_secret');
    if (sec) body.google_client_secret = sec;
    if (f.elements.colour_mode) body.colour_mode = val(f, 'colour_mode') || 'google';
    if (cfg.widgets.diary.settings.google?.connected) {
      const picked = $$('input[name="gcal_pick"]:checked', f).map(el => el.value);
      const pickedSet = new Set(picked);
      body.google_calendar_ids = picked;
      body.google_home_calendar_ids = $$('input[name="gcal_home"]:checked', f).map(el => el.value).filter(id => pickedSet.has(id));
    }
    run(() => api.put('/api/owner/widgets/diary/settings', body), 'Google Calendar settings saved');
  } else if (kind === 'diary') {
    const calendars = $$('[data-cal]', f)
      .map(r => ({ id: r.dataset.id || undefined, name: r.querySelector('[name=cal_name]').value.trim() || 'Calendar', colour: r.querySelector('[name=cal_colour]').value,
        home: r.querySelector('[name=cal_home]')?.checked !== false,
        ...(r.querySelector('[name=cal_url]').value.trim() ? { url: r.querySelector('[name=cal_url]').value.trim() } : {}) }))
      .filter(c => c.id || c.url);                                          // an untouched "Add calendar" row is ignored
    run(() => api.put('/api/owner/widgets/diary/settings', { calendars, horizon_days: Number(val(f, 'horizon_days')) || 93 }), 'Calendars saved — syncing');
  } else if (kind === 'screens') {
    run(() => api.put('/api/owner/screens', { panels: cfg.tv_panels.filter(k => on(f, `panel_${k}`)), rotate_seconds: Number(val(f, 'rotate_seconds')) || 12, show_alerts: on(f, 'show_alerts') }), 'Screen settings saved');
  } else if (kind === 'gig') {
    const body = { artist: val(f, 'artist'), date: val(f, 'date'), venue: val(f, 'venue'), city: val(f, 'city'), doors: val(f, 'doors'), ticket_url: val(f, 'ticket_url') || null, notes: val(f, 'notes') };
    const id = f.dataset.id;
    run(async () => { await (id ? api.put(`/api/owner/gigs/${id}`, body) : api.post('/api/owner/gigs', body)); editing = null; }, 'Gig saved');
  } else if (kind === 'purchase') {
    const body = { artist: val(f, 'artist'), title: val(f, 'title'), variant: val(f, 'variant'), shop: val(f, 'shop'), date: val(f, 'date') || null, image_url: val(f, 'image_url') || null, product_url: val(f, 'product_url') || null };
    const id = f.dataset.id;
    if (id) run(async () => { const r = await api.put(`/api/owner/vinyl/preorders/${id}`, body); editing = null; toast(r.cover === false ? 'Saved — but that cover image couldn’t be fetched, so the old one was kept' : 'Pre-order updated'); });
    else run(async () => { await api.post('/api/owner/vinyl/preorders', body); }, 'Added — see Confirmed Pre-orders on Vinyl radar');
  } else if (kind === 'artist-add') {
    run(async () => { await api.post('/api/owner/artists', { name: val(f, 'name') }); }, 'Following — checking for new music');
  } else if (kind === 'alerts') {
    run(() => api.put('/api/owner/alerts/settings', { ...Object.fromEntries(ALERT_KINDS.map(([k]) => [k, on(f, `al_${k}`)])), top_artists: Number(val(f, 'top_artists')) || 50 }), 'Saved');
  } else if (kind === 'push') {
    run(() => api.put('/api/owner/push/settings', {
      enabled: on(f, 'push_enabled'),
      ...Object.fromEntries(PUSH_KINDS.map(([k]) => [k, on(f, `push_${k}`)])),
      onsale_lead_min: Number(val(f, 'onsale_lead_min')) || 15,
      morning_hour: Number(val(f, 'morning_hour')),
      quiet_start: Number(val(f, 'quiet_start')),
      quiet_end: Number(val(f, 'quiet_end')),
    }), 'Saved');
  } else if (kind === 'releases') {
    run(() => api.put('/api/owner/widgets/releases/settings', { lookback_days: Number(val(f, 'lookback_days')), horizon_days: Number(val(f, 'horizon_days')), batch: Number(val(f, 'batch')), types: ['Album', 'EP', 'Single'].filter(t => on(f, `type_${t}`)), include_extras: on(f, 'include_extras') }), 'Saved');
  } else if (kind === 'vinyl') {
    const shops = $$('[data-shop]', f).map(r => ({ id: r.dataset.id || undefined, kind: r.dataset.kind || 'shopify', name: r.querySelector('[name=s_name]').value.trim(), url: r.querySelector('[name=s_url]').value.trim(),
      collection: r.querySelector('[name=s_coll]').value.trim(), enabled: r.querySelector('[name=s_on]').checked })).filter(x => x.name || x.url);
    run(() => api.put('/api/owner/widgets/vinyl/settings', { shops }), 'Saved — syncing');
  } else if (kind === 'radar') {
    run(() => api.put('/api/owner/widgets/radar/settings', { latlong: val(f, 'latlong'), radius_miles: Number(val(f, 'radius_miles')), batch: Number(val(f, 'batch')), api_key: val(f, 'api_key') }), 'Saved — syncing');
  } else if (kind === 'news-front') {
    run(() => api.put('/api/owner/widgets/news/settings', { most_read: on(f, 'most_read'), most_read_guardian: on(f, 'most_read_guardian'), front_per_section: Number(val(f, 'front_per_section')), latest_hours: Number(val(f, 'latest_hours')), latest_cap: Number(val(f, 'latest_cap')) }), 'Saved');
  } else if (kind === 'news-f1') {
    const round = val(f, 'f1_watched'), season = Number(f.dataset.season);
    run(() => api.put('/api/owner/widgets/news/settings', { f1_shield: on(f, 'f1_shield'), f1_extra_terms: lines(val(f, 'f1_extra_terms')),
      f1_watched: round === '' || !season ? null : { season, round: Number(round) } }), 'Saved');
  } else if (kind === 'news-rule') {
    run(async () => { await api.post('/api/owner/news/rules', { term: val(f, 'term'), section: val(f, 'section') || null }); }, 'Rule added');
  } else if (kind === 'news-sections') {
    const sections = $$('[data-sec]', f).map(el => ({
      id: el.dataset.id || undefined, name: el.querySelector('[name=s_name]').value.trim(), enabled: el.querySelector('[name=s_on]').checked,
      front: el.querySelector('[name=s_front]').checked, keep_days: Number(el.querySelector('[name=s_keep]').value) || 30,
      exclude: lines(el.querySelector('[name=s_exclude]').value), include: lines(el.querySelector('[name=s_include]').value),
      favour: lines(el.querySelector('[name=s_favour]').value), play_down: lines(el.querySelector('[name=s_play_down]').value),
      personal: !!el.querySelector('[name=s_personal]')?.checked, front_with: el.querySelector('[name=s_with]')?.value || null,
      feeds: $$('[data-feed]', el).map(r => ({ id: r.dataset.id || undefined, name: r.querySelector('[name=f_name]').value.trim(), url: r.querySelector('[name=f_url]').value.trim(),
        enabled: r.querySelector('[name=f_on]').checked })).filter(x => x.name || x.url),
    }));
    run(() => api.put('/api/owner/widgets/news/settings', { sections }), 'Saved — syncing');
  } else if (kind === 'schedule') {
    const every = val(f, 'mode') === 'every';
    const body = every ? { mode: 'every', seconds: Math.round(Number(val(f, 'amount')) * Number(val(f, 'unit'))) } : { mode: 'daily', at: val(f, 'at') };
    run(() => api.put(`/api/owner/maintenance/${f.dataset.id}/schedule`, body), 'Schedule saved');
  } else if (kind === 'music-spotify') {
    const svc = { enabled: on(f, 'svc_enabled') };
    musicCfg.services.find(x => x.id === 'spotify').fields.forEach(x => { svc[x.name] = val(f, `svc_${x.name}`); });
    run(() => api.put('/api/owner/music/settings', { services: { spotify: svc } }), 'Spotify settings saved');
  } else if (kind === 'music-defaults') {
    run(() => api.put('/api/owner/music/settings', { prefix: f.elements.prefix.value, public: on(f, 'public'), rotate_at: val(f, 'rotate_at'), desktop_command: val(f, 'desktop_command') }), 'Saved');
  } else if (kind === 'music-services') {
    const services = {};
    $$('[data-svc]', f).forEach(row => {
      const svc = musicCfg.services.find(x => x.id === row.dataset.svc), out = {};
      if (!svc.always_on) out.enabled = !!row.querySelector('[name=svc_enabled]')?.checked;
      svc.fields.forEach(x => { out[x.name] = row.querySelector(`[name=svc_${x.name}]`).value.trim(); });
      services[svc.id] = out;
    });
    run(() => api.put('/api/owner/music/settings', { services }), 'Saved');
  } else if (kind === 'pair') {
    run(async () => { await api.post('/api/owner/pair', { code: val(f, 'code'), name: val(f, 'name') || 'TV' }); }, 'Screen paired');
  }
});

/** When a widget or synced look changes, update in place without clobbering open forms. */
let statusTimer;
api.subscribe(() => {
  clearTimeout(statusTimer);
  statusTimer = setTimeout(async () => {
    try {
      const s = await api.get('/api/owner/state');
      live = s.widgets;
      $$('[data-status]').forEach(el => { const w = live[el.dataset.status]; if (w) el.outerHTML = statusLine(w, el.dataset.status, el.dataset.label || ''); });
      if (!hostLook()) {
        liveState = s;
        if (syncFromProfile(s.profile) || (s.profile?.look_sync_group && section === 'appearance' && !editing)) render();
      }
      if (section === 'system') await paintMaint();
    } catch { /* transient */ }
  }, 500);
}, () => {});

// The device's look changed on the dashboard (or another tab): theme.js has applied it; the Appearance tab shows the
// current choice, so it redraws (not while a custom theme is open in the editor).
document.addEventListener('theme:change', () => { if (section === 'appearance' && !editing) render(); });
addEventListener('storage', e => {
  if ((e.key === null || e.key === 'motion' || e.key === 'lc-overlay') && section === 'appearance' && !editing) render();
});

motion.init();
await load();
document.documentElement.classList.remove('lc-boot', 'brg-boot');    // boot animations are the dashboard's; theme-init sets them everywhere
if (addParam === 'gig') $('[data-form="gig"] input')?.focus();
