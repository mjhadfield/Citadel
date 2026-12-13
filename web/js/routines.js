// The Routines page (#routines): Home Assistant's routines, viewed, scheduled, and built on the fly.
// Each routine card handles quick schedule tweaks (on/off, time, weekdays, Skip next, Run now) and opens a
// mobile-first sheet / desktop modal to create, edit, duplicate, reorder steps, or delete routines in Home Assistant.
//
// Everything is .rt* / [data-rt-*]; never reuse [data-act] or [data-date] (app.js and util.js treat those globally).
import * as api from './api.js';
import { $, esc, ico, toast } from './util.js';

const API = '/api/owner/routines';
const POLL_MS = 30000;
const DAYS = [['mon', 'Mon'], ['tue', 'Tue'], ['wed', 'Wed'], ['thu', 'Thu'], ['fri', 'Fri'], ['sat', 'Sat'], ['sun', 'Sun']];
const DAY_PRESETS = [
  ['Weekdays', ['mon', 'tue', 'wed', 'thu', 'fri']],
  ['Weekends', ['sat', 'sun']],
  ['Every day', ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']],
];
const WHITE_PRESETS = [
  ['Candle', 2200],
  ['Warm', 2700],
  ['Neutral', 3500],
  ['Cool', 4500],
  ['Daylight', 5500],
];
const COLOUR_SWATCHES = [
  ['Warm amber', [255, 166, 62]],
  ['Sunset', [255, 98, 42]],
  ['Crimson', [235, 45, 58]],
  ['Rose', [242, 72, 152]],
  ['Magenta', [200, 62, 245]],
  ['Violet', [139, 92, 246]],
  ['Cobalt', [56, 120, 255]],
  ['Cyan', [36, 208, 232]],
  ['Mint', [46, 224, 158]],
  ['Emerald', [46, 212, 92]],
];
const DELAY_PRESETS = [
  ['4 s', 4],
  ['10 s', 10],
  ['15 s', 15],
  ['30 s', 30],
  ['1 min', 60],
];
const STEP_META = {
  echo_say: { label: 'Echo speech', icon: 'vol' },
  light: { label: 'Light', icon: 'lamp' },
  scene: { label: 'Scene', icon: 'palette' },
  alexa_command: { label: 'Alexa command', icon: 'mic' },
  alexa_info: { label: 'Alexa info', icon: 'spark' },
  delay: { label: 'Wait', icon: 'history' },
  service: { label: 'HA service', icon: 'code' },
  raw: { label: 'Advanced HA step', icon: 'code' },
};

const root = $('#view-routines');
const dayFmt = new Intl.DateTimeFormat('en-GB', { weekday: 'short', day: 'numeric', month: 'short' });
const timeFmt = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit' });

let shell = null, dlg = null;
let V = null, C = null;
let active = false, started = false, loading = false, again = false, timer = null;
let armed = null, armTimer = null;          // routine card whose Run now is waiting for its second press
let busy = 0;                               // changes in flight: a poll landing mid-change would undo the optimistic update
let E = null;                               // active editor state inside <dialog>
let delArmTimer = null;
let stepSeq = 0;

function ensureMount() {
  if (!root || shell) return;
  root.innerHTML = '<div class="rt-shell" data-rt-shell></div><dialog class="rt-dlg" data-rt-dlg aria-labelledby="rt-dlg-title"></dialog>';
  shell = root.querySelector('[data-rt-shell]');
  dlg = root.querySelector('[data-rt-dlg]');
  shell.addEventListener('click', onClick);
  shell.addEventListener('change', onChange);
  shell.addEventListener('focusout', e => {
    if (e.target.matches?.('[data-rt-time]')) {
      if (!sendTime(e.target)) setTimeout(render);
    }
  });
  dlg.addEventListener('click', onDlgClick);
  dlg.addEventListener('input', onDlgInput);
  dlg.addEventListener('change', onDlgChange);
  dlg.addEventListener('close', onDlgClose);
}

export function onView(v) {
  ensureMount();
  const was = active;
  active = v === 'routines';
  if (active && !started) {
    started = true;
    document.addEventListener('visibilitychange', () => { if (active && !document.hidden) refresh(); });
  }
  if (active && !was) refresh();
  if (!active) { clearTimeout(timer); timer = null; }
}

async function refresh() {
  if (loading || busy) { again = true; return; }
  loading = true;
  clearTimeout(timer);
  try {
    V = await api.get(API);
  } catch (e) {
    V = { ...(V || { routines: [] }), available: false, error: e.message };
  } finally {
    loading = false;
  }
  render();
  if (again) { again = false; refresh(); return; }
  if (active && !document.hidden) timer = setTimeout(refresh, POLL_MS);
}

// ---- words & colour helpers ----------------------------------------------------------------------------------------

function when(iso) {
  const d = new Date(iso), today = new Date();
  const days = Math.round((new Date(d.getFullYear(), d.getMonth(), d.getDate()) - new Date(today.getFullYear(), today.getMonth(), today.getDate())) / 864e5);
  const day = days === 0 ? 'Today' : days === 1 ? 'Tomorrow' : days === -1 ? 'Yesterday' : dayFmt.format(d).replace(',', '');
  return `${day} at ${timeFmt.format(d)}`;
}

const lc = s => s.replace(/^(Today|Tomorrow|Yesterday)/, w => w.toLowerCase());

function status(r) {
  if (!r.available) return 'Not available in Home Assistant';
  if (!r.on) return 'Off';
  if (!r.days.length) return 'No days picked';
  if (r.skipped_run) return `Skipping ${lc(when(r.skipped_run))}` + (r.next_run ? ` · then ${lc(when(r.next_run))}` : '');
  return r.next_run ? `Next: ${lc(when(r.next_run))}` : 'Not due in the next two weeks';
}

const clamp = (n, lo, hi) => Math.max(lo, Math.min(hi, n));
const hexByte = n => clamp(Math.round(n), 0, 255).toString(16).padStart(2, '0');
const rgbToHex = rgb => `#${hexByte(rgb[0])}${hexByte(rgb[1])}${hexByte(rgb[2])}`;
const hexToRgb = hex => {
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || ''));
  if (!m) return [139, 92, 246];
  const n = parseInt(m[1], 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
};
function kelvinToRgb(k) {
  const t = clamp(k, 1500, 9000) / 100;
  const r = t <= 66 ? 255 : clamp(329.698727446 * ((t - 60) ** -0.1332047592), 0, 255);
  const g = t <= 66
    ? clamp(99.4708025861 * Math.log(t) - 161.1195681661, 0, 255)
    : clamp(288.1221695283 * ((t - 60) ** -0.0755148492), 0, 255);
  const b = t >= 66 ? 255 : t <= 19 ? 0 : clamp(138.5177312231 * Math.log(t - 10) - 305.0447927307, 0, 255);
  return [Math.round(r), Math.round(g), Math.round(b)];
}

function summaryText(list) {
  if (!list.length) return 'No routines';
  const on = list.filter(r => r.on).length;
  if (list.length === 1) return on ? '1 routine · on' : '1 routine · off';
  return `${list.length} routines · ${on} on`;
}

// ---- main page rendering -------------------------------------------------------------------------------------------

const INKS = ['lc-1', 'lc-3', 'lc-5', 'lc-6'];          // LCARS inks each card in its own colour (as the Audio page)

function card(r, i) {
  const days = r.can_days
    ? `<div class="rt-days" role="group" aria-label="Days">${DAYS.map(([d, label]) =>
        `<button class="rt-day" type="button" data-rt-day="${d}" aria-pressed="${r.days.includes(d)}">${label}</button>`).join('')}</div>`
    : '';
  const skip = r.can_skip
    ? `<button class="rt-btn" type="button" data-rt-skip aria-pressed="${r.skip}" ${r.on && r.days.length ? '' : 'disabled'}>${ico('next')}<span>${r.skip ? "Don't skip" : 'Skip next'}</span></button>`
    : '';
  const run = r.can_run
    ? `<button class="rt-btn${armed === r.id ? ' is-armed' : ''}" type="button" data-rt-run ${r.running ? 'disabled' : ''}>${ico('play')}<span>${r.running ? 'Running…' : armed === r.id ? 'Run it now?' : 'Run now'}</span></button>`
    : '';
  return `<section class="card rt-card${r.on ? '' : ' is-off'}" data-rt-id="${esc(r.id)}" style="--lc-c: var(--${INKS[i % INKS.length]})"><div class="card__in">
    <div class="card__head">
      <span class="hud">${esc(r.name)}</span>
      <div class="rt-head-acts">
        <button class="rt-edit" type="button" data-rt-edit aria-label="Edit ${esc(r.name)}">${ico('edit')}<span>Edit</span></button>
        <button class="rt-sw" type="button" data-rt-on aria-pressed="${r.on}" aria-label="${esc(r.name)} on">${r.on ? 'On' : 'Off'}</button>
      </div>
    </div>
    <div class="card__body">
      <div class="rt-when">
        <input class="rt-time" type="time" step="60" value="${esc(r.time || '')}" aria-label="Time" data-rt-time>
        ${days}
      </div>
      <p class="rt-status${r.skipped_run ? ' is-skip' : ''}">${esc(status(r))}</p>
      <div class="rt-acts">${skip}${run}${r.last_run ? `<span class="rt-last">Last ran ${esc(lc(when(r.last_run)))}</span>` : ''}</div>
    </div></div></section>`;
}

function render() {
  ensureMount();
  if (!shell || !V) return;
  if (document.activeElement?.matches?.('.rt-card [data-rt-time]')) return;   // not under a time being typed (redrawn on leaving it)
  const list = V.routines || [];
  const canNew = V.configured !== false && V.available;
  let body;
  if (V.configured === false) {
    body = `<p class="rt-note">No Home Assistant token on this PC yet.</p>`;
  } else if (!list.length && V.available) {
    body = `<div class="rt-empty">
      <p class="rt-note">No routines in Home Assistant yet.</p>
      <button class="rt-add" type="button" data-rt-new>${ico('plus')}<span>New routine</span></button>
    </div>`;
  } else {
    body = `<div class="rt-grid">${list.map(card).join('')}</div>`;
  }
  shell.innerHTML = `<div class="rt${V.available ? '' : ' is-down'}">
    <div class="rt-top">
      <p class="rt-summary">${esc(V.configured === false ? 'Home Assistant not configured' : summaryText(list))}</p>
      <button class="rt-add" type="button" data-rt-new ${canNew ? '' : 'disabled'}>${ico('plus')}<span>New routine</span></button>
    </div>
    ${V.available ? '' : `<p class="rt-down">${ico('alert')}<span>${esc(V.error || "Home Assistant isn't answering")}</span></p>`}
    ${body}</div>`;
}

// ---- card quick actions --------------------------------------------------------------------------------------------

const find = el => {
  const id = el.closest('[data-rt-id]')?.dataset.rtId;
  return { id, r: (V?.routines || []).find(x => x.id === id) };
};

async function send(id, change, local) {
  const r = V.routines.find(x => x.id === id);
  const before = { ...r };
  if (local) { Object.assign(r, local); render(); }
  busy++;
  let ok = true;
  try {
    await api.post(`${API}/${encodeURIComponent(id)}`, change);
  } catch (e) {
    ok = false;
    Object.assign(r, before);
    toast(e.message);
  } finally {
    busy--;
  }
  refresh();
  return ok;
}

function onClick(e) {
  const b = e.target.closest('button');
  if (!b || b.disabled) return;
  if (b.matches('[data-rt-new]')) { openCreate(); return; }
  const { id, r } = find(b);
  if (!r) return;
  if (b.matches('[data-rt-edit]')) { openEdit(id, r); return; }
  if (b.matches('[data-rt-on]')) send(id, { on: !r.on }, { on: !r.on, next_run: null, skipped_run: null });
  else if (b.matches('[data-rt-day]')) {
    const d = b.dataset.rtDay, days = r.days.includes(d) ? r.days.filter(x => x !== d) : DAYS.map(x => x[0]).filter(x => x === d || r.days.includes(x));
    send(id, { days }, { days });
  } else if (b.matches('[data-rt-skip]')) send(id, { skip: !r.skip }, { skip: !r.skip });
  else if (b.matches('[data-rt-run]')) {
    clearTimeout(armTimer);
    if (armed !== id) {                     // the first press asks; it makes noise in a room, so a stray tap shouldn't run it
      armed = id; render();
      armTimer = setTimeout(() => { armed = null; render(); }, 4000);
      return;
    }
    armed = null;
    send(id, { run: true }, { running: true }).then(ok => { if (ok) toast(`${r.name} started`); });
  }
}

// A time box fires "change" as soon as each part is typed (the hour, then the minutes), so the time is sent when the
// box is left, or after a pause in typing, not on every change.
let timeTimer = null;
function onChange(e) {
  const input = e.target.closest('[data-rt-time]');
  if (!input) return;
  clearTimeout(timeTimer);
  timeTimer = setTimeout(() => sendTime(input), 2500);
}
function sendTime(input) {
  clearTimeout(timeTimer);
  const { id, r } = find(input);
  if (!r || !/^\d{2}:\d{2}$/.test(input.value) || input.value === r.time) return false;
  send(id, { time: input.value }, { time: input.value });
  return true;
}

// ---- routine editor dialog -----------------------------------------------------------------------------------------

const nextUid = () => ++stepSeq;

function hydrateStep(raw) {
  const s = { ...raw, _uid: nextUid() };
  if (s.type === 'service') {
    s.dataText = JSON.stringify(s.data || {}, null, 2);
    s.jsonError = null;
  }
  return s;
}

function defaultStep(type) {
  const echos = C?.echos || [];
  const cmdEcho = echos.find(e => e.supports_commands && e.device_id) || echos.find(e => e.device_id);
  const sayEcho = echos.find(e => e.announce_entity || e.speak_entity);
  const firstLight = (C?.lights || [])[0];
  const firstScene = (C?.scenes || [])[0];
  const firstSkill = (C?.info_skills || [])[0]?.id || 'fun_fact';

  switch (type) {
    case 'echo_say':
      return hydrateStep({
        type: 'echo_say',
        entity_id: sayEcho?.announce_entity || sayEcho?.speak_entity || '',
        message: '',
      });
    case 'light':
      return hydrateStep({
        type: 'light',
        entity_id: firstLight?.entity_id || '',
        state: 'on',
        brightness: 75,
        color_mode: 'keep',
        kelvin: null,
        rgb: null,
        transition: null,
      });
    case 'scene':
      return hydrateStep({
        type: 'scene',
        entity_id: firstScene?.entity_id || '',
        transition: null,
      });
    case 'alexa_command':
      return hydrateStep({
        type: 'alexa_command',
        device_id: cmdEcho?.device_id || '',
        text_command: '',
      });
    case 'alexa_info':
      return hydrateStep({
        type: 'alexa_info',
        device_id: cmdEcho?.device_id || '',
        info_skill: firstSkill,
      });
    case 'delay':
      return hydrateStep({ type: 'delay', seconds: 4 });
    case 'service':
      return hydrateStep({ type: 'service', action: '', entity_id: '', target: null, data: {} });
    default:
      return hydrateStep({ type: 'delay', seconds: 4 });
  }
}

async function loadCatalog(force = false) {
  if (C && !force) return C;
  C = await api.get(`${API}/catalog`);
  return C;
}

function showDlg() {
  ensureMount();
  if (!dlg) return;
  if (!dlg.open) dlg.showModal();
  renderDialog();
}

function closeDlg() {
  clearTimeout(delArmTimer);
  delArmTimer = null;
  if (dlg?.open) dlg.close();
  if (dlg) dlg.innerHTML = '';
  E = null;
}

function onDlgClose() {
  clearTimeout(delArmTimer);
  delArmTimer = null;
  if (dlg) dlg.innerHTML = '';
  E = null;
}

async function openCreate() {
  clearTimeout(delArmTimer);
  E = {
    mode: 'create',
    id: null,
    name: '',
    on: true,
    time: '07:30',
    days: ['mon', 'tue', 'wed', 'thu', 'fri'],
    steps: [],
    loading: true,
    saving: false,
    error: null,
    deleteArmed: false,
  };
  showDlg();
  try {
    await loadCatalog(true);
    if (!E) return;
    E.loading = false;
  } catch (err) {
    if (!E) return;
    E.loading = false;
    E.error = err.message;
  }
  renderDialog();
}

async function openEdit(rid, cardData) {
  clearTimeout(delArmTimer);
  E = {
    mode: 'edit',
    id: rid,
    name: cardData?.name || '',
    on: cardData?.on ?? true,
    time: cardData?.time || '07:30',
    days: [...(cardData?.days || [])],
    steps: [],
    loading: true,
    saving: false,
    error: null,
    deleteArmed: false,
  };
  showDlg();
  try {
    const [, detail] = await Promise.all([
      loadCatalog(true),
      api.get(`${API}/${encodeURIComponent(rid)}`),
    ]);
    if (!E) return;
    E.name = detail.name || E.name;
    E.on = Boolean(detail.on);
    E.time = detail.time || E.time;
    E.days = [...(detail.days || [])];
    E.steps = (detail.steps || []).map(hydrateStep);
    E.loading = false;
  } catch (err) {
    if (!E) return;
    E.loading = false;
    E.error = err.message;
  }
  renderDialog();
}

function echoForNotify(eid) {
  const echos = C?.echos || [];
  return echos.find(e => e.announce_entity === eid || e.speak_entity === eid) || null;
}

function echoModeForNotify(eid) {
  return String(eid || '').endsWith('_speak') ? 'speak' : 'announce';
}

function lightInfo(eid) {
  return (C?.lights || []).find(l => l.entity_id === eid) || null;
}

function renderEchoSayStep(s, idx) {
  const echos = C?.echos || [];
  const current = echoForNotify(s.entity_id);
  const mode = echoModeForNotify(s.entity_id);
  const canSpeak = Boolean(current?.speak_entity);
  const canAnnounce = Boolean(current?.announce_entity);
  const selectedKey = current ? (current.device_id || current.name) : '';

  const opts = echos.length
    ? echos.map(e => {
        const key = e.device_id || e.name;
        return `<option value="${esc(key)}" ${key === selectedKey ? 'selected' : ''}>${esc(e.name)}</option>`;
      }).join('')
    : '';
  const fallbackOpt = !current && s.entity_id
    ? `<option value="" selected>${esc(s.entity_id)}</option>`
    : (!current ? '<option value="" selected>Pick an Echo…</option>' : '');

  return `<div class="rt-step-fields">
    <div class="rt-row2">
      <label class="rt-field"><span>Echo</span>
        <select class="rt-select" data-rt-step-field="echo_target" data-rt-step-idx="${idx}">
          ${fallbackOpt}${opts}
        </select>
      </label>
      <div class="rt-field"><span>Delivery</span>
        <div class="rt-seg" role="group" aria-label="Echo delivery">
          <button type="button" data-rt-echo-mode="announce" data-rt-step-idx="${idx}" aria-pressed="${mode === 'announce'}" ${canAnnounce || !current ? '' : 'disabled'}>Announce</button>
          <button type="button" data-rt-echo-mode="speak" data-rt-step-idx="${idx}" aria-pressed="${mode === 'speak'}" ${canSpeak ? '' : 'disabled'}>Speak</button>
        </div>
      </div>
    </div>
    <label class="rt-field"><span>Message</span>
      <textarea class="rt-textarea" rows="2" maxlength="500" placeholder="Good morning Mike, please wake up." data-rt-step-field="message" data-rt-step-idx="${idx}">${esc(s.message || '')}</textarea>
    </label>
  </div>`;
}

function renderLightStep(s, idx) {
  const lights = C?.lights || [];
  const rooms = lights.filter(l => l.is_group);
  const bulbs = lights.filter(l => !l.is_group);
  const info = lightInfo(s.entity_id);
  const lo = info?.min_kelvin || 2000;
  const hi = info?.max_kelvin || 6500;
  const canTemp = info ? Boolean(info.supports?.color_temp) : true;
  const canRgb = info ? Boolean(info.supports?.color) : true;

  const opt = l => `<option value="${esc(l.entity_id)}" ${l.entity_id === s.entity_id ? 'selected' : ''}>${esc(l.room_name && !l.is_group ? `${l.room_name} · ${l.name}` : l.name)}</option>`;
  const unknownOpt = !info && s.entity_id ? `<option value="${esc(s.entity_id)}" selected>${esc(s.entity_id)}</option>` : (!s.entity_id ? '<option value="" selected>Pick a light…</option>' : '');
  const groups = [
    rooms.length ? `<optgroup label="Rooms">${rooms.map(opt).join('')}</optgroup>` : '',
    bulbs.length ? `<optgroup label="Lights">${bulbs.map(opt).join('')}</optgroup>` : '',
  ].join('');

  let onControls = '';
  if (s.state !== 'off') {
    const bVal = s.brightness ?? 75;
    const bChips = [25, 50, 75, 100].map(pct =>
      `<button type="button" class="rt-chip" data-rt-bright="${pct}" data-rt-step-idx="${idx}" aria-pressed="${s.brightness === pct}">${pct}%</button>`
    ).join('');
    const clearBright = s.brightness != null
      ? `<button type="button" class="rt-link" data-rt-bright-clear data-rt-step-idx="${idx}">Keep current</button>`
      : '';

    let colourBody = '';
    if (s.color_mode === 'kelvin') {
      const k = clamp(s.kelvin || 3500, lo, hi);
      const presets = WHITE_PRESETS.filter(([, val]) => val >= lo - 250 && val <= hi + 250).map(([label, val]) => {
        const target = clamp(val, lo, hi);
        const swatch = rgbToHex(kelvinToRgb(target));
        return `<button type="button" class="rt-preset" data-rt-kelvin="${target}" data-rt-step-idx="${idx}" aria-pressed="${Math.abs(k - target) <= 200}">
          <span class="rt-swdot" style="--sw:${swatch}"></span><span>${esc(label)}</span></button>`;
      }).join('');
      colourBody = `<div class="rt-presets">${presets}</div>
        <div class="rt-range-row">
          <input class="rt-range rt-range--kelvin" type="range" min="${lo}" max="${hi}" step="50" value="${k}" data-rt-step-field="kelvin" data-rt-step-idx="${idx}" aria-label="White warmth">
          <output class="rt-out" data-rt-out="kelvin">${k} K</output>
        </div>`;
    } else if (s.color_mode === 'rgb') {
      const rgb = Array.isArray(s.rgb) ? s.rgb : [139, 92, 246];
      const hex = rgbToHex(rgb);
      const swatches = COLOUR_SWATCHES.map(([label, c]) => {
        const swHex = rgbToHex(c);
        const active = Math.abs(rgb[0] - c[0]) + Math.abs(rgb[1] - c[1]) + Math.abs(rgb[2] - c[2]) < 45;
        return `<button type="button" class="rt-swatch" data-rt-rgb="${c.join(',')}" data-rt-step-idx="${idx}" aria-label="${esc(label)}" title="${esc(label)}" aria-pressed="${active}" style="--sw:${swHex}"></button>`;
      }).join('');
      colourBody = `<div class="rt-swatches">${swatches}</div>
        <label class="rt-color-pick">
          <input type="color" value="${esc(hex)}" data-rt-step-field="color_hex" data-rt-step-idx="${idx}" aria-label="Custom colour">
          <span>Custom colour (${esc(hex)})</span>
        </label>`;
    }

    onControls = `<div class="rt-subbox">
      <div class="rt-subbox__head">
        <span>Brightness</span>
        <output class="rt-out" data-rt-out="brightness">${s.brightness != null ? `${s.brightness}%` : 'Keep'}</output>
        ${clearBright}
      </div>
      <div class="rt-range-row">
        <input class="rt-range" type="range" min="1" max="100" step="1" value="${bVal}" data-rt-step-field="brightness" data-rt-step-idx="${idx}" aria-label="Brightness">
      </div>
      <div class="rt-chips">${bChips}</div>
    </div>
    ${canTemp || canRgb ? `<div class="rt-subbox">
      <div class="rt-subbox__head"><span>Colour</span></div>
      <div class="rt-seg" role="group" aria-label="Light colour mode">
        <button type="button" data-rt-light-mode="keep" data-rt-step-idx="${idx}" aria-pressed="${s.color_mode === 'keep'}">Keep</button>
        ${canTemp ? `<button type="button" data-rt-light-mode="kelvin" data-rt-step-idx="${idx}" aria-pressed="${s.color_mode === 'kelvin'}">White</button>` : ''}
        ${canRgb ? `<button type="button" data-rt-light-mode="rgb" data-rt-step-idx="${idx}" aria-pressed="${s.color_mode === 'rgb'}">Colour</button>` : ''}
      </div>
      ${colourBody}
    </div>` : ''}`;
  }

  return `<div class="rt-step-fields">
    <div class="rt-row2">
      <label class="rt-field"><span>Light</span>
        <select class="rt-select" data-rt-step-field="entity_id" data-rt-step-idx="${idx}">${unknownOpt}${groups}</select>
      </label>
      <div class="rt-field"><span>Action</span>
        <div class="rt-seg" role="group" aria-label="Light power">
          <button type="button" data-rt-light-state="on" data-rt-step-idx="${idx}" aria-pressed="${s.state !== 'off'}">Turn on</button>
          <button type="button" data-rt-light-state="off" data-rt-step-idx="${idx}" aria-pressed="${s.state === 'off'}">Turn off</button>
        </div>
      </div>
    </div>
    ${onControls}
    <label class="rt-field rt-field--inline"><span>Fade (seconds, optional)</span>
      <input class="rt-input rt-input--num" type="number" min="0" max="60" step="0.5" placeholder="Instant" value="${s.transition ?? ''}" data-rt-step-field="transition" data-rt-step-idx="${idx}">
    </label>
  </div>`;
}

function renderSceneStep(s, idx) {
  const scenes = C?.scenes || [];
  const byRoom = new Map();
  for (const sc of scenes) {
    const key = sc.room_name || 'Scenes';
    if (!byRoom.has(key)) byRoom.set(key, []);
    byRoom.get(key).push(sc);
  }
  const known = scenes.some(sc => sc.entity_id === s.entity_id);
  const unknownOpt = !known && s.entity_id ? `<option value="${esc(s.entity_id)}" selected>${esc(s.entity_id)}</option>` : (!s.entity_id ? '<option value="" selected>Pick a scene…</option>' : '');
  const groups = [...byRoom.entries()].map(([room, items]) =>
    `<optgroup label="${esc(room)}">${items.map(sc =>
      `<option value="${esc(sc.entity_id)}" ${sc.entity_id === s.entity_id ? 'selected' : ''}>${esc(sc.scene_name || sc.name)}</option>`
    ).join('')}</optgroup>`
  ).join('');

  return `<div class="rt-step-fields">
    <label class="rt-field"><span>Hue scene</span>
      <select class="rt-select" data-rt-step-field="entity_id" data-rt-step-idx="${idx}">${unknownOpt}${groups}</select>
    </label>
    <label class="rt-field rt-field--inline"><span>Fade (seconds, optional)</span>
      <input class="rt-input rt-input--num" type="number" min="0" max="60" step="0.5" placeholder="Instant" value="${s.transition ?? ''}" data-rt-step-field="transition" data-rt-step-idx="${idx}">
    </label>
  </div>`;
}

function echoDeviceOptions(selectedId, requireCommands = false) {
  const all = (C?.echos || []).filter(e => e.device_id);
  const list = requireCommands ? all.filter(e => e.supports_commands) : all;
  const pool = list.length ? list : all;
  const known = pool.some(e => e.device_id === selectedId);
  const prefix = !known && selectedId
    ? `<option value="${esc(selectedId)}" selected>${esc(selectedId)}</option>`
    : (!selectedId ? '<option value="" selected>Pick an Echo…</option>' : '');
  return prefix + pool.map(e =>
    `<option value="${esc(e.device_id)}" ${e.device_id === selectedId ? 'selected' : ''}>${esc(e.name)}</option>`
  ).join('');
}

function renderAlexaCommandStep(s, idx) {
  return `<div class="rt-step-fields">
    <label class="rt-field"><span>Echo</span>
      <select class="rt-select" data-rt-step-field="device_id" data-rt-step-idx="${idx}">${echoDeviceOptions(s.device_id, true)}</select>
    </label>
    <label class="rt-field"><span>Command (as spoken to Alexa)</span>
      <input class="rt-input" type="text" maxlength="300" placeholder="play DJ on Spotify" value="${esc(s.text_command || '')}" data-rt-step-field="text_command" data-rt-step-idx="${idx}">
    </label>
    <div class="rt-chips">
      <button type="button" class="rt-chip" data-rt-cmd-fill="play DJ on Spotify" data-rt-step-idx="${idx}">Play DJ on Spotify</button>
      <button type="button" class="rt-chip" data-rt-cmd-fill="stop" data-rt-step-idx="${idx}">Stop audio</button>
    </div>
  </div>`;
}

function renderAlexaInfoStep(s, idx) {
  const skills = C?.info_skills || [];
  const known = skills.some(k => k.id === s.info_skill);
  const opts = (!known && s.info_skill ? `<option value="${esc(s.info_skill)}" selected>${esc(s.info_skill)}</option>` : '')
    + skills.map(k => `<option value="${esc(k.id)}" ${k.id === s.info_skill ? 'selected' : ''}>${esc(k.label)}</option>`).join('');

  return `<div class="rt-step-fields">
    <div class="rt-row2">
      <label class="rt-field"><span>Echo</span>
        <select class="rt-select" data-rt-step-field="device_id" data-rt-step-idx="${idx}">${echoDeviceOptions(s.device_id, true)}</select>
      </label>
      <label class="rt-field"><span>Info skill</span>
        <select class="rt-select" data-rt-step-field="info_skill" data-rt-step-idx="${idx}">${opts}</select>
      </label>
    </div>
  </div>`;
}

function renderDelayStep(s, idx) {
  const chips = DELAY_PRESETS.map(([label, secs]) =>
    `<button type="button" class="rt-chip" data-rt-delay="${secs}" data-rt-step-idx="${idx}" aria-pressed="${Number(s.seconds) === secs}">${esc(label)}</button>`
  ).join('');
  return `<div class="rt-step-fields">
    <div class="rt-chips">${chips}</div>
    <label class="rt-field rt-field--inline"><span>Wait (seconds)</span>
      <input class="rt-input rt-input--num" type="number" min="1" max="3600" step="1" value="${esc(s.seconds ?? 4)}" data-rt-step-field="seconds" data-rt-step-idx="${idx}">
    </label>
  </div>`;
}

function renderServiceStep(s, idx) {
  return `<div class="rt-step-fields">
    <div class="rt-row2">
      <label class="rt-field"><span>Service action</span>
        <input class="rt-input rt-mono" type="text" placeholder="domain.action" value="${esc(s.action || '')}" data-rt-step-field="action" data-rt-step-idx="${idx}">
      </label>
      <label class="rt-field"><span>Entity ID (optional)</span>
        <input class="rt-input rt-mono" type="text" placeholder="switch.example" value="${esc(s.entity_id || '')}" data-rt-step-field="svc_entity" data-rt-step-idx="${idx}">
      </label>
    </div>
    <label class="rt-field"><span>Data JSON</span>
      <textarea class="rt-textarea rt-mono" rows="3" spellcheck="false" data-rt-step-field="dataText" data-rt-step-idx="${idx}">${esc(s.dataText ?? '{}')}</textarea>
    </label>
    ${s.jsonError ? `<p class="rt-step-err">${esc(s.jsonError)}</p>` : ''}
  </div>`;
}

function renderRawStep(s) {
  return `<div class="rt-step-fields">
    <p class="rt-raw-note">Preserved Home Assistant action block (keep, reorder, or remove).</p>
    <pre class="rt-raw">${esc(JSON.stringify(s.raw, null, 2))}</pre>
  </div>`;
}

function renderStepCard(s, idx, total) {
  const meta = STEP_META[s.type] || STEP_META.raw;
  let inner = '';
  if (s.type === 'echo_say') inner = renderEchoSayStep(s, idx);
  else if (s.type === 'light') inner = renderLightStep(s, idx);
  else if (s.type === 'scene') inner = renderSceneStep(s, idx);
  else if (s.type === 'alexa_command') inner = renderAlexaCommandStep(s, idx);
  else if (s.type === 'alexa_info') inner = renderAlexaInfoStep(s, idx);
  else if (s.type === 'delay') inner = renderDelayStep(s, idx);
  else if (s.type === 'service') inner = renderServiceStep(s, idx);
  else inner = renderRawStep(s);

  return `<article class="rt-step" data-rt-step-uid="${s._uid}" data-rt-step-idx="${idx}">
    <div class="rt-step__head">
      <span class="rt-step__num">${idx + 1}</span>
      <span class="rt-step__kind">${ico(meta.icon)}<span>${esc(meta.label)}</span></span>
      <div class="rt-step__acts">
        <button class="rt-icon-btn" type="button" data-rt-move="up" data-rt-step-idx="${idx}" aria-label="Move step up" ${idx === 0 ? 'disabled' : ''}>${ico('up')}</button>
        <button class="rt-icon-btn" type="button" data-rt-move="down" data-rt-step-idx="${idx}" aria-label="Move step down" ${idx === total - 1 ? 'disabled' : ''}>${ico('down')}</button>
        <button class="rt-icon-btn rt-icon-btn--bad" type="button" data-rt-remove data-rt-step-idx="${idx}" aria-label="Remove step">${ico('x')}</button>
      </div>
    </div>
    ${inner}
  </article>`;
}

function renderDialog({ scrollToUid = null, resetScroll = false } = {}) {
  if (!dlg || !E) return;
  const prevScroll = resetScroll ? 0 : (dlg.querySelector('[data-rt-dlg-body]')?.scrollTop ?? 0);
  const title = E.copyOf ? `Duplicate ${E.copyOf}` : E.mode === 'create' ? 'New routine' : `Edit ${E.name || 'routine'}`;
  const canManage = C ? C.can_manage !== false : true;

  let body;
  if (E.loading) {
    body = `<div class="rt-dlg__loading">Loading Home Assistant devices and routine…</div>`;
  } else {
    const dayBtns = DAYS.map(([d, label]) =>
      `<button class="rt-day" type="button" data-rt-ed-day="${d}" aria-pressed="${E.days.includes(d)}">${label}</button>`
    ).join('');
    const presetBtns = DAY_PRESETS.map(([label, arr]) => {
      const same = arr.length === E.days.length && arr.every((d, i) => E.days[i] === d);
      return `<button class="rt-chip" type="button" data-rt-ed-preset="${arr.join(',')}" aria-pressed="${same}">${esc(label)}</button>`;
    }).join('');
    const stepsHtml = E.steps.length
      ? E.steps.map((s, i) => renderStepCard(s, i, E.steps.length)).join('')
      : `<p class="rt-steps-empty">No steps yet. Tap a step below to build what this routine does.</p>`;

    const addButtons = [
      ['echo_say', 'Echo speech', 'vol'],
      ['light', 'Light', 'lamp'],
      ['scene', 'Scene', 'palette'],
      ['alexa_command', 'Alexa command', 'mic'],
      ['alexa_info', 'Alexa info', 'spark'],
      ['delay', 'Wait', 'history'],
      ['service', 'HA service', 'code'],
    ].map(([type, label, icon]) =>
      `<button type="button" class="rt-add-step" data-rt-add-step="${type}">${ico(icon)}<span>${esc(label)}</span></button>`
    ).join('');

    body = `
      ${C && C.can_manage === false ? `<p class="rt-down">${ico('alert')}<span>Citadel's Home Assistant user is not an administrator, so changes cannot be saved here.</span></p>` : ''}
      ${E.error ? `<p class="rt-dlg__err" role="alert">${esc(E.error)}</p>` : ''}
      <section class="rt-sec">
        <h3 class="rt-sec__title">Schedule</h3>
        <div class="rt-sched-grid">
          <label class="rt-field"><span>Routine name</span>
            <input class="rt-input" type="text" maxlength="60" placeholder="Morning routine" value="${esc(E.name)}" data-rt-ed-field="name" ${E.saving ? 'disabled' : ''}>
          </label>
          <div class="rt-sched-row">
            <label class="rt-field"><span>Time</span>
              <input class="rt-time rt-time--ed" type="time" step="60" value="${esc(E.time)}" data-rt-ed-field="time" ${E.saving ? 'disabled' : ''}>
            </label>
            <div class="rt-field"><span>Enabled</span>
              <button class="rt-sw rt-sw--ed" type="button" data-rt-ed-on aria-pressed="${E.on}">${E.on ? 'On' : 'Off'}</button>
            </div>
          </div>
          <div class="rt-field"><span>Days</span>
            <div class="rt-days" role="group" aria-label="Days">${dayBtns}</div>
            <div class="rt-chips">${presetBtns}</div>
          </div>
        </div>
      </section>
      <section class="rt-sec">
        <div class="rt-sec__head">
          <h3 class="rt-sec__title">Steps</h3>
          <span class="rt-sec__count">${E.steps.length} ${E.steps.length === 1 ? 'step' : 'steps'}</span>
        </div>
        <div class="rt-steps">${stepsHtml}</div>
      </section>
      <section class="rt-sec">
        <h3 class="rt-sec__title">Add a step</h3>
        <div class="rt-add-steps">${addButtons}</div>
      </section>`;
  }

  const editBtns = E.mode === 'edit' && !E.loading
    ? `<div class="rt-dlg__foot-left">
        <button class="rt-btn" type="button" data-rt-duplicate ${E.saving || !canManage ? 'disabled' : ''}>${ico('copy')}<span>Duplicate</span></button>
        <button class="rt-del${E.deleteArmed ? ' is-armed' : ''}" type="button" data-rt-delete ${E.saving || !canManage ? 'disabled' : ''}>${ico('bin')}<span>${E.deleteArmed ? 'Tap again to delete' : 'Delete routine'}</span></button>
      </div>`
    : '';

  dlg.innerHTML = `<div class="rt-dlg__panel">
    <header class="rt-dlg__head">
      <h2 class="rt-dlg__title" id="rt-dlg-title">${esc(title)}</h2>
      <button class="rt-icon-btn" type="button" data-rt-close aria-label="Close editor">${ico('x')}</button>
    </header>
    <div class="rt-dlg__body" data-rt-dlg-body>${body}</div>
    <footer class="rt-dlg__foot">
      ${editBtns}
      <div class="rt-dlg__foot-right">
        <button class="rt-btn" type="button" data-rt-close ${E.saving ? 'disabled' : ''}>Cancel</button>
        <button class="rt-save" type="button" data-rt-save ${E.loading || E.saving || !canManage ? 'disabled' : ''}>${ico('save')}<span>${E.saving ? 'Saving…' : E.mode === 'create' ? 'Create routine' : 'Save changes'}</span></button>
      </div>
    </footer>
  </div>`;
  const bodyEl = dlg.querySelector('[data-rt-dlg-body]');
  if (bodyEl) bodyEl.scrollTop = prevScroll;
  if (scrollToUid != null) {
    dlg.querySelector(`[data-rt-step-uid="${scrollToUid}"]`)?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }
}

// ---- dialog input/change (preserve focus on typing!) ---------------------------------------------------------------

function onDlgInput(e) {
  if (!E) return;
  const t = e.target;
  if (t.matches('[data-rt-ed-field="name"]')) { E.name = t.value; return; }
  if (t.matches('[data-rt-ed-field="time"]')) { E.time = t.value; return; }
  const idx = Number(t.dataset.rtStepIdx);
  const s = E.steps[idx];
  if (!s) return;
  const field = t.dataset.rtStepField;
  if (field === 'message') s.message = t.value;
  else if (field === 'text_command') s.text_command = t.value;
  else if (field === 'seconds') s.seconds = t.value === '' ? '' : Number(t.value);
  else if (field === 'transition') s.transition = t.value === '' ? null : Number(t.value);
  else if (field === 'action') s.action = t.value;
  else if (field === 'svc_entity') s.entity_id = t.value;
  else if (field === 'dataText') {
    s.dataText = t.value;
    s.jsonError = null;
  } else if (field === 'brightness') {
    s.brightness = Number(t.value);
    const out = t.closest('.rt-subbox')?.querySelector('[data-rt-out="brightness"]');
    if (out) out.textContent = `${s.brightness}%`;
  } else if (field === 'kelvin') {
    s.kelvin = Number(t.value);
    const out = t.closest('.rt-subbox')?.querySelector('[data-rt-out="kelvin"]');
    if (out) out.textContent = `${s.kelvin} K`;
  } else if (field === 'color_hex') {
    s.rgb = hexToRgb(t.value);
    const lbl = t.closest('.rt-color-pick')?.querySelector('span');
    if (lbl) lbl.textContent = `Custom colour (${t.value})`;
  }
}

function onDlgChange(e) {
  if (!E) return;
  const t = e.target;
  if (t.matches('[data-rt-ed-field="time"]')) { E.time = t.value; return; }
  const idx = Number(t.dataset.rtStepIdx);
  const s = E.steps[idx];
  if (!s) return;
  const field = t.dataset.rtStepField;
  if (field === 'echo_target') {
    const echo = (C?.echos || []).find(x => (x.device_id || x.name) === t.value);
    if (echo) {
      const wasSpeak = echoModeForNotify(s.entity_id) === 'speak';
      s.entity_id = (wasSpeak && echo.speak_entity) ? echo.speak_entity : (echo.announce_entity || echo.speak_entity || '');
    }
    renderDialog();
  } else if (field === 'entity_id') {
    s.entity_id = t.value;
    if (s.type === 'light') {
      const info = lightInfo(s.entity_id);
      if (info) {
        if (s.color_mode === 'kelvin' && !info.supports?.color_temp) s.color_mode = 'keep';
        if (s.color_mode === 'rgb' && !info.supports?.color) s.color_mode = 'keep';
        if (s.kelvin != null) s.kelvin = clamp(s.kelvin, info.min_kelvin, info.max_kelvin);
      }
      renderDialog();
    }
  } else if (field === 'device_id') {
    s.device_id = t.value;
  } else if (field === 'info_skill') {
    s.info_skill = t.value;
  } else if (field === 'brightness' || field === 'kelvin' || field === 'color_hex') {
    onDlgInput(e);
    renderDialog();
  }
}

function onDlgClick(e) {
  if (!E) return;
  const b = e.target.closest('button');
  if (!b || b.disabled) return;

  if (b.matches('[data-rt-close]')) { closeDlg(); return; }
  if (b.matches('[data-rt-ed-on]')) { E.on = !E.on; renderDialog(); return; }
  if (b.matches('[data-rt-ed-day]')) {
    const d = b.dataset.rtEdDay;
    E.days = E.days.includes(d)
      ? E.days.filter(x => x !== d)
      : DAYS.map(x => x[0]).filter(x => x === d || E.days.includes(x));
    renderDialog();
    return;
  }
  if (b.matches('[data-rt-ed-preset]')) {
    E.days = b.dataset.rtEdPreset.split(',').filter(Boolean);
    renderDialog();
    return;
  }
  if (b.matches('[data-rt-add-step]')) {
    const step = defaultStep(b.dataset.rtAddStep);
    E.steps.push(step);
    E.error = null;
    renderDialog({ scrollToUid: step._uid });
    return;
  }

  const idx = Number(b.dataset.rtStepIdx);
  const s = E.steps[idx];
  if (s && b.matches('[data-rt-move]')) {
    const dir = b.dataset.rtMove === 'up' ? -1 : 1;
    const swap = idx + dir;
    if (swap >= 0 && swap < E.steps.length) {
      [E.steps[idx], E.steps[swap]] = [E.steps[swap], E.steps[idx]];
      renderDialog();
    }
    return;
  }
  if (s && b.matches('[data-rt-remove]')) {
    E.steps.splice(idx, 1);
    renderDialog();
    return;
  }
  if (s && b.matches('[data-rt-echo-mode]')) {
    const echo = echoForNotify(s.entity_id);
    if (echo) {
      s.entity_id = b.dataset.rtEchoMode === 'speak'
        ? (echo.speak_entity || echo.announce_entity || s.entity_id)
        : (echo.announce_entity || echo.speak_entity || s.entity_id);
      renderDialog();
    }
    return;
  }
  if (s && b.matches('[data-rt-light-state]')) {
    s.state = b.dataset.rtLightState;
    renderDialog();
    return;
  }
  if (s && b.matches('[data-rt-bright]')) {
    s.brightness = Number(b.dataset.rtBright);
    renderDialog();
    return;
  }
  if (s && b.matches('[data-rt-bright-clear]')) {
    s.brightness = null;
    renderDialog();
    return;
  }
  if (s && b.matches('[data-rt-light-mode]')) {
    const m = b.dataset.rtLightMode;
    s.color_mode = m;
    if (m === 'kelvin' && s.kelvin == null) {
      const info = lightInfo(s.entity_id);
      s.kelvin = clamp(3500, info?.min_kelvin || 2000, info?.max_kelvin || 6500);
    }
    if (m === 'rgb' && !Array.isArray(s.rgb)) s.rgb = [139, 92, 246];
    renderDialog();
    return;
  }
  if (s && b.matches('[data-rt-kelvin]')) {
    s.color_mode = 'kelvin';
    s.kelvin = Number(b.dataset.rtKelvin);
    renderDialog();
    return;
  }
  if (s && b.matches('[data-rt-rgb]')) {
    s.color_mode = 'rgb';
    s.rgb = b.dataset.rtRgb.split(',').map(Number);
    renderDialog();
    return;
  }
  if (s && b.matches('[data-rt-cmd-fill]')) {
    s.text_command = b.dataset.rtCmdFill;
    renderDialog();
    return;
  }
  if (s && b.matches('[data-rt-delay]')) {
    s.seconds = Number(b.dataset.rtDelay);
    renderDialog();
    return;
  }

  if (b.matches('[data-rt-save]')) { saveDialog(); return; }
  if (b.matches('[data-rt-duplicate]')) { duplicateDialog(); return; }
  if (b.matches('[data-rt-delete]')) { deleteDialog(); }
}

// A free name for a copy. Checked against ids as well as names: a routine keeps its Home Assistant id when renamed, so
// a renamed "Morning copy" would still make the next "Morning copy" a 409. (The slug matches routines.slugify_routine.)
function copyName(name) {
  const slug = n => n.normalize('NFKD').replace(/[^\x00-\x7f]/g, '').toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 50).replace(/_+$/, '');
  const list = V?.routines || [];
  const base = name.trim().replace(/ copy( \d+)?$/i, '') || 'Routine';
  for (let n = 1; ; n++) {
    const tail = n === 1 ? ' copy' : ` copy ${n}`;
    const out = base.slice(0, 40).trimEnd() + tail;       // short enough that the 50-character id keeps the number
    if (n > 99 || !list.some(r => r.id === slug(out) || r.name.toLowerCase() === out.toLowerCase())) return out;
  }
}

// Turns the open editor into a new routine with everything now on screen (unsaved edits too). Nothing is sent to Home
// Assistant until "Create routine", and the original stays as it was last saved.
function duplicateDialog() {
  if (!E || E.mode !== 'edit' || E.loading || E.saving) return;
  clearTimeout(delArmTimer);
  const from = String(E.name || '').trim() || 'routine';
  Object.assign(E, { mode: 'create', id: null, copyOf: from, name: copyName(from), error: null, deleteArmed: false });
  renderDialog({ resetScroll: true });
  dlg.querySelector('[data-rt-ed-field="name"]')?.select();
}

function buildPayload() {
  const name = String(E.name || '').trim();
  if (!name) return { error: 'Enter a routine name.' };
  if (!/^\d{2}:\d{2}$/.test(E.time || '')) return { error: 'Pick a valid time.' };
  if (!E.steps.length) return { error: 'Add at least one step to the routine.' };

  const outSteps = [];
  for (let i = 0; i < E.steps.length; i++) {
    const s = E.steps[i];
    const n = i + 1;
    if (s.type === 'echo_say') {
      if (!s.entity_id) return { error: `Step ${n}: pick an Echo.` };
      const msg = String(s.message || '').trim();
      if (!msg) return { error: `Step ${n}: enter a message for Alexa to say.` };
      outSteps.push({ type: 'echo_say', entity_id: s.entity_id, message: msg });
    } else if (s.type === 'light') {
      if (!s.entity_id) return { error: `Step ${n}: pick a light.` };
      const tr = s.transition === '' || s.transition == null ? null : Number(s.transition);
      if (tr != null && (Number.isNaN(tr) || tr < 0 || tr > 60)) return { error: `Step ${n}: fade must be 0 to 60 seconds.` };
      if (s.state === 'off') {
        outSteps.push({ type: 'light', entity_id: s.entity_id, state: 'off', transition: tr });
      } else {
        outSteps.push({
          type: 'light',
          entity_id: s.entity_id,
          state: 'on',
          brightness: s.brightness ?? null,
          color_mode: s.color_mode || 'keep',
          kelvin: s.color_mode === 'kelvin' ? Number(s.kelvin || 3500) : null,
          rgb: s.color_mode === 'rgb' ? (s.rgb || [139, 92, 246]) : null,
          transition: tr,
        });
      }
    } else if (s.type === 'scene') {
      if (!s.entity_id) return { error: `Step ${n}: pick a scene.` };
      const tr = s.transition === '' || s.transition == null ? null : Number(s.transition);
      if (tr != null && (Number.isNaN(tr) || tr < 0 || tr > 60)) return { error: `Step ${n}: fade must be 0 to 60 seconds.` };
      outSteps.push({ type: 'scene', entity_id: s.entity_id, transition: tr });
    } else if (s.type === 'alexa_command') {
      if (!s.device_id) return { error: `Step ${n}: pick an Echo.` };
      const cmd = String(s.text_command || '').trim();
      if (!cmd) return { error: `Step ${n}: enter a command for Alexa.` };
      outSteps.push({ type: 'alexa_command', device_id: s.device_id, text_command: cmd });
    } else if (s.type === 'alexa_info') {
      if (!s.device_id) return { error: `Step ${n}: pick an Echo.` };
      if (!s.info_skill) return { error: `Step ${n}: pick an info skill.` };
      outSteps.push({ type: 'alexa_info', device_id: s.device_id, info_skill: s.info_skill });
    } else if (s.type === 'delay') {
      const secs = Math.round(Number(s.seconds));
      if (!Number.isFinite(secs) || secs < 1 || secs > 3600) return { error: `Step ${n}: wait must be 1 to 3600 seconds.` };
      outSteps.push({ type: 'delay', seconds: secs });
    } else if (s.type === 'service') {
      const act = String(s.action || '').trim();
      if (!/^[a-z0-9_]+\.[a-z0-9_]+$/.test(act)) return { error: `Step ${n}: service action must look like domain.action.` };
      let parsedData = {};
      try {
        const rawTxt = String(s.dataText || '').trim();
        parsedData = rawTxt ? JSON.parse(rawTxt) : {};
        if (!parsedData || typeof parsedData !== 'object' || Array.isArray(parsedData)) throw new Error('Data must be a JSON object');
        s.jsonError = null;
      } catch (err) {
        s.jsonError = err.message;
        return { error: `Step ${n}: invalid JSON data (${err.message}).` };
      }
      outSteps.push({
        type: 'service',
        action: act,
        entity_id: String(s.entity_id || '').trim() || null,
        target: s.target || null,
        data: parsedData,
      });
    } else if (s.type === 'raw') {
      outSteps.push({ type: 'raw', raw: s.raw });
    }
  }

  return {
    payload: {
      name,
      on: Boolean(E.on),
      time: E.time,
      days: [...E.days],
      steps: outSteps,
    },
  };
}

async function saveDialog() {
  if (!E || E.saving) return;
  const { payload, error } = buildPayload();
  if (error) {
    E.error = error;
    renderDialog();
    dlg.querySelector('[data-rt-dlg-body]')?.scrollTo({ top: 0, behavior: 'smooth' });
    return;
  }

  E.saving = true;
  E.error = null;
  renderDialog();
  try {
    if (E.mode === 'create') {
      await api.post(API, payload);
      toast(`Created ${payload.name}`);
    } else {
      await api.put(`${API}/${encodeURIComponent(E.id)}`, payload);
      toast(`Saved ${payload.name}`);
    }
    closeDlg();
    refresh();
  } catch (err) {
    if (!E) return;
    E.saving = false;
    E.error = err.message;
    renderDialog();
    dlg.querySelector('[data-rt-dlg-body]')?.scrollTo({ top: 0, behavior: 'smooth' });
  }
}

async function deleteDialog() {
  if (!E || E.mode !== 'edit' || E.saving) return;
  if (!E.deleteArmed) {
    E.deleteArmed = true;
    clearTimeout(delArmTimer);
    delArmTimer = setTimeout(() => {
      if (E) { E.deleteArmed = false; renderDialog(); }
    }, 4000);
    renderDialog();
    return;
  }
  clearTimeout(delArmTimer);
  const name = E.name || E.id;
  E.saving = true;
  E.error = null;
  renderDialog();
  try {
    await api.del(`${API}/${encodeURIComponent(E.id)}`);
    closeDlg();
    toast(`Deleted ${name}`);
    refresh();
  } catch (err) {
    if (!E) return;
    E.saving = false;
    E.deleteArmed = false;
    E.error = err.message;
    renderDialog();
  }
}
