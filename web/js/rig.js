// The Rig page (#rig): unified PC fan cooling (Corsair iCUE LINK via OpenLinkHub + RTX 3080 Ti via CoolerControl)
// and RGB lighting (OpenLinkHub + OpenRGB).
// Everything uses .rg* / [data-rg-*]; never reuse [data-act] or [data-date].
import * as api from './api.js';
import { $, esc, ico, safeUrl, toast } from './util.js';

const API = '/api/owner/rig';
const POLL_MS = 5000;
const SEND_MS = 220;
const root = $('#view-rig');

const INKS = ['lc-1', 'lc-3', 'lc-5', 'lc-6'];
// Saturated swatches with zero stray third-channel white mix (gamma-corrected to linear LED PWM in app/rig.py).
const COLOUR_SWATCHES = [
  ['Red', [255, 0, 0]],
  ['Orange', [255, 85, 0]],
  ['Amber', [255, 165, 0]],
  ['Green', [0, 255, 0]],
  ['Mint', [0, 255, 130]],
  ['Cyan', [0, 230, 255]],
  ['Blue', [0, 70, 255]],
  ['Violet', [150, 0, 255]],
  ['Magenta', [255, 0, 210]],
  ['White', [255, 255, 255]],
];

let V = null;
let active = false, started = false, loading = false, again = false, timer = null;
let gen = 0;
let interacting = false;
let armedAllOff = false, armTimer = null;
let addingKind = null;                         // 'lighting' | 'cooling' | null
let armedDeleteKey = null, delArmTimer = null; // '<kind>:<id>' | null
const throttle = new Map();

// Persistent hidden file input outside root.innerHTML so 4 s polling never detaches it while the OS picker is open.
const cueInput = document.createElement('input');
cueInput.type = 'file';
cueInput.accept = '.cueprofile,.xml';
cueInput.hidden = true;
cueInput.addEventListener('change', () => {
  const file = cueInput.files?.[0];
  cueInput.value = '';
  if (!file) return;
  gen++;
  toast(`Importing ${file.name}…`);
  file.arrayBuffer().then(buf => fetch(`${API}/profiles/import-cue`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'X-Hub': '1', 'Content-Type': 'application/xml', 'X-Filename': encodeURIComponent(file.name) },
    body: buf,
  })).then(async res => {
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || res.statusText);
    toast(`Imported & applied "${data.profile?.name || file.name}"`);
    refresh();
  }).catch(err => toast(err.message || "Couldn't import .cueprofile"));
});

export function onView(v) {
  const was = active;
  active = v === 'rig';
  if (active && !started) {
    started = true;
    document.addEventListener('visibilitychange', () => { if (active && !document.hidden) refresh(); });
    root.addEventListener('click', onClick);
    root.addEventListener('change', onChange);
    root.addEventListener('input', onInput);
    root.addEventListener('submit', onSubmit);
    root.addEventListener('pointerdown', e => {
      if (e.target.closest?.('input[type="range"], input[type="color"], select')) interacting = true;
    });
    const endInteract = () => {
      if (!interacting) return;
      interacting = false;
      schedule(1200);
    };
    window.addEventListener('pointerup', endInteract);
    window.addEventListener('pointercancel', endInteract);
  }
  if (active && !was) refresh();
  if (!active) { clearTimeout(timer); timer = null; }
}

// ---- helpers -------------------------------------------------------------------------------------------------------

function clamp(n, lo, hi) { return Math.max(lo, Math.min(hi, n)); }

function rgbToHex(rgb) {
  const a = Array.isArray(rgb) && rgb.length === 3 ? rgb : [0, 200, 255];
  return '#' + a.map(c => clamp(Math.round(Number(c) || 0), 0, 255).toString(16).padStart(2, '0')).join('');
}

function hexToRgb(hex) {
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || '').trim());
  if (!m) return null;
  const n = parseInt(m[1], 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

function themeAccentRgb() {
  const cs = getComputedStyle(document.documentElement);
  const raw = (cs.getPropertyValue('--accent') || cs.getPropertyValue('--lc-1') || '#00d2ff').trim();
  if (raw.startsWith('#')) return hexToRgb(raw) || [0, 210, 255];
  const m = raw.match(/rgba?\((\d+)[,\s]+(\d+)[,\s]+(\d+)/i);
  return m ? [+m[1], +m[2], +m[3]] : [0, 210, 255];
}

function tempClass(t, warnAt, hotAt) {
  if (t == null) return '';
  if (t >= hotAt) return ' rg-stat--hot';
  if (t >= warnAt) return ' rg-stat--warm';
  return '';
}

function fmtMode(m) {
  return String(m || '').replace(/[-_]+/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
}

function isEditing() {
  if (interacting || addingKind) return true;
  const el = document.activeElement;
  return Boolean(el && root.contains(el) && el.matches('select, input'));
}

function schedule(ms = POLL_MS) {
  clearTimeout(timer);
  if (active && !document.hidden) timer = setTimeout(() => { if (!isEditing()) refresh(); else schedule(1500); }, ms);
}

function sendThrottled(key, fn) {
  const now = performance.now();
  const prev = throttle.get(key);
  if (prev?.timer) clearTimeout(prev.timer);
  const wait = prev ? Math.max(0, SEND_MS - (now - prev.at)) : 0;
  if (wait === 0) {
    throttle.set(key, { at: now, timer: null });
    fn();
  } else {
    throttle.set(key, { at: prev.at, timer: setTimeout(() => { throttle.set(key, { at: performance.now(), timer: null }); fn(); }, wait) });
  }
}

async function refresh() {
  if (!active) return;
  if (loading) { again = true; return; }
  loading = true; again = false;
  const myGen = gen;
  try {
    const data = await api.get(API);
    if (myGen === gen) {
      V = data;
      if (!isEditing()) render();
    }
  } catch (err) {
    if (!V) root.innerHTML = `<div class="rg"><div class="rg-warn">${esc(err.message || "Couldn't load Rig status.")}</div></div>`;
  } finally {
    loading = false;
    if (again) refresh();
    else schedule();
  }
}

async function post(path, body, okMsg = null) {
  gen++;
  try {
    const res = await api.post(`${API}${path}`, body);
    if (res?.warnings?.length) toast(res.warnings[0]);
    else if (okMsg) toast(okMsg);
    schedule(600);
  } catch (err) {
    toast(err.message || 'Command failed');
    schedule(400);
  }
}

// ---- rendering -----------------------------------------------------------------------------------------------------

function render() {
  if (!V) return;
  const t = V.temps || {};
  const svcs = V.services || {};
  const offline = Object.entries(svcs).filter(([, s]) => !s.ok).map(([k, s]) => `${k}: ${s.error || 'offline'}`);

  const activePreset = V.active_preset;
  const presetBtns = (V.presets || []).map(p =>
    `<button class="rg-preset${activePreset === p.id ? ' is-active' : ''}" type="button" data-rg-preset="${esc(p.id)}" aria-pressed="${activePreset === p.id}">${esc(p.label)}</button>`
  ).join('');
  const modeBadge = activePreset === 'manual'
    ? '<span class="rg-badge rg-badge--warn">Manual override</span>'
    : activePreset === 'custom'
      ? '<span class="rg-badge">Custom mix</span>'
      : '';

  const hotspotTitle = t.gpu_hotspot != null ? ` title="Hotspot ${t.gpu_hotspot} °C"` : '';
  const tempsHtml = `
    <div class="rg-temps" aria-label="Temperatures">
      <span class="rg-stat${tempClass(t.cpu, 75, 85)}"><span>CPU</span><b>${t.cpu != null ? `${t.cpu.toFixed(0)}°C` : '—'}</b></span>
      <span class="rg-stat${tempClass(t.gpu, 72, 82)}"${hotspotTitle}><span>GPU</span><b>${t.gpu != null ? `${t.gpu.toFixed(0)}°C` : '—'}</b></span>
      <span class="rg-stat${tempClass(t.coolant, 40, 45)}"><span>Coolant</span><b>${t.coolant != null ? `${t.coolant.toFixed(1)}°C` : '—'}</b></span>
    </div>`;

  const topHtml = `
    <div class="rg-top">
      ${tempsHtml}
      <div class="rg-presets" role="group" aria-label="Cooling presets">
        ${presetBtns}
        ${modeBadge}
      </div>
    </div>`;

  const warnHtml = offline.length
    ? `<div class="rg-warn" role="status">${ico('alert')}<span>${esc(offline.join(' · '))}</span></div>`
    : '';

  root.innerHTML = `
    <div class="rg">
      ${topHtml}
      ${warnHtml}
      <div class="rg-grid">
        <div class="rg-col">
          ${renderCoolingColumn()}
        </div>
        <div class="rg-col">
          ${renderLightingColumn()}
        </div>
      </div>
    </div>`;
}

function renderProfilesStrip(kind) {
  const isLight = kind === 'lighting';
  const list = (isLight ? V.lighting_profiles : V.cooling_profiles) || [];
  const activeId = isLight ? V.active_lighting_profile : V.active_cooling_profile;
  const activeProf = list.find(p => p.id === activeId) || null;
  const dirty = Boolean((isLight ? V.lighting_profile_dirty : V.cooling_profile_dirty) && activeProf);
  const delKey = activeProf ? `${kind}:${activeProf.id}` : null;

  const pills = list.map(p => {
    const isAct = p.id === activeId;
    let dotHtml = '';
    if (isLight) {
      if (Array.isArray(p.gradient) && p.gradient.length >= 2) {
        const stops = p.gradient.map(rgbToHex).join(', ');
        dotHtml = `<span class="rg-prof-dot rg-prof-dot--grad" style="background:linear-gradient(135deg, ${stops})"></span>`;
      } else {
        dotHtml = `<span class="rg-prof-dot"${p.rgb ? ` style="--p-col:${rgbToHex(p.rgb)}"` : ''}></span>`;
      }
    }
    return `
      <button class="rg-prof${isAct ? ' is-active' : ''}" type="button" data-rg-prof-apply="${esc(p.id)}" data-rg-prof-kind="${kind}" aria-pressed="${isAct}">
        ${dotHtml}
        <span>${esc(p.name)}</span>
        <span class="rg-prof__sub">${esc(p.summary)}</span>
      </button>`;
  }).join('');

  const updateBtn = activeProf
    ? `<button class="rg-btn${dirty ? ' rg-btn--accent' : ''}" type="button" data-rg-prof-update="${esc(activeProf.id)}" data-rg-prof-kind="${kind}" title="Save current ${kind} into ${esc(activeProf.name)}">${ico('save')}<span>Update</span></button>`
    : '';
  const delBtn = activeProf
    ? `<button class="rg-btn rg-btn--danger${armedDeleteKey === delKey ? ' is-armed' : ''}" type="button" data-rg-prof-del="${esc(activeProf.id)}" data-rg-prof-kind="${kind}">${armedDeleteKey === delKey ? `Delete ${esc(activeProf.name)}?` : 'Delete'}</button>`
    : '';
  const importBtn = isLight && addingKind !== kind
    ? `<button class="rg-btn" type="button" data-rg-import-cue-btn title="Import a Corsair iCUE .cueprofile file">${ico('upload')}<span>Import .cueprofile</span></button>`
    : '';

  const placeholder = isLight ? 'Theme name (e.g. Cyberpunk)' : 'Cooling name (e.g. Quiet AI)';
  const saveCtrl = addingKind === kind
    ? `<form class="rg-prof-form" data-rg-prof-form="${kind}">
         <input class="rg-input" name="name" maxlength="40" placeholder="${placeholder}" required autocomplete="off">
         <button class="rg-btn rg-btn--accent" type="submit">${ico('save')}<span>Save</span></button>
         <button class="rg-btn" type="button" data-rg-prof-cancel>Cancel</button>
       </form>`
    : `<button class="rg-btn" type="button" data-rg-prof-new="${kind}">${ico('plus')}<span>Save</span></button>`;

  return `
    <div class="rg-profiles" aria-label="Saved ${kind} profiles">
      <div class="rg-profiles__list">
        <span class="rg-bulk__label">Saved</span>
        ${pills || '<span class="rg-row__temp">None yet</span>'}
      </div>
      <div class="rg-profiles__acts">
        ${updateBtn}
        ${delBtn}
        ${importBtn}
        ${saveCtrl}
      </div>
    </div>`;
}

function renderCoolingColumn() {
  const cooling = V.cooling || {};
  const hub = cooling.link_hub;
  const gpu = cooling.gpu;
  const kb = V.keyboard;
  const links = V.links || {};

  const headLinks = [
    links.openlinkhub ? `<a class="rg-btn" href="${esc(safeUrl(links.openlinkhub))}" target="_blank" rel="noopener">${ico('ext')}<span>OpenLinkHub</span></a>` : '',
    links.coolercontrol ? `<a class="rg-btn" href="${esc(safeUrl(links.coolercontrol))}" target="_blank" rel="noopener">${ico('ext')}<span>CoolerControl</span></a>` : '',
  ].filter(Boolean).join('');

  const header = `<h2 class="rg-pane-title"><span class="rg-pane-title__left">Cooling</span><span class="rg-pane-title__links">${headLinks}</span></h2>`;
  return `${header}${renderProfilesStrip('cooling')}${renderLinkHubCard(hub)}${renderGpuCard(gpu)}${renderKeyboardCard(kb)}`;
}

function renderLinkHubCard(hub) {
  if (!hub) {
    return `<section class="card rg-card" data-ink="lc-1"><div class="card__in"><div class="card__head"><h3>Corsair iCUE LINK</h3></div><div class="card__body"><span class="rg-row__temp">OpenLinkHub isn't connected.</span></div></div></section>`;
  }
  const profOpts = (hub.profiles || ['Quiet', 'Normal', 'Performance', 'Manual']).map(p =>
    `<option value="${esc(p)}">${esc(p)}</option>`
  ).join('');
  const allManualDuty = hub.manual_fan_duty ?? 50;

  // Put AIO pump first so it's immediately visible, then fans in channel order.
  const ordered = [...(hub.channels || [])].sort((a, b) => (a.kind === 'aio' ? -1 : b.kind === 'aio' ? 1 : a.channel_id - b.channel_id));
  const rows = ordered.map(ch => {
    const opts = (hub.profiles || ['Quiet', 'Normal', 'Performance', 'Manual']).map(p =>
      `<option value="${esc(p)}"${ch.profile === p ? ' selected' : ''}>${esc(p)}</option>`
    ).join('');
    const duty = ch.duty ?? (ch.kind === 'aio' ? (hub.manual_pump_duty ?? 70) : allManualDuty);
    const kindBadge = ch.kind === 'aio' ? '<span class="rg-badge rg-badge--accent">AIO Pump</span>' : '';
    const tempTxt = ch.temp != null ? `<span class="rg-row__temp">${ch.temp.toFixed(1)}°C</span>` : '';
    const manualRow = ch.is_manual
      ? `<div class="rg-row__manual">
           <span class="rg-bulk__label">${ch.kind === 'aio' ? 'Pump ≥50%' : 'Manual'}</span>
           <input class="rg-range" type="range" min="${ch.min_duty}" max="100" step="5" value="${duty}" data-rg-link-duty="${ch.channel_id}" aria-label="${esc(ch.label)} speed percent">
           <span class="rg-pct" data-rg-pct-for="link-${ch.channel_id}">${duty}%</span>
         </div>`
      : '';
    return `
      <div class="rg-row${ch.is_manual ? ' is-manual' : ''}">
        <div class="rg-row__info">
          <span class="rg-row__name">${esc(ch.label)}</span>
          ${kindBadge}
          <span class="rg-row__rpm">${ch.rpm} RPM</span>
          ${tempTxt}
        </div>
        <div class="rg-row__ctrl">
          <select class="rg-select" data-rg-link-profile="${ch.channel_id}" aria-label="${esc(ch.label)} profile">${opts}</select>
        </div>
        ${manualRow}
      </div>`;
  }).join('');

  return `
    <section class="card rg-card" data-ink="lc-1">
      <div class="card__in">
        <div class="card__head">
          <h3>${esc(hub.name)}</h3>
          <span class="rg-card__meta">${hub.channels.length} channels · fw ${esc(hub.firmware)}</span>
        </div>
        <div class="card__body">
          <div class="rg-bulk">
            <span class="rg-bulk__label">All channels</span>
            <select class="rg-select" data-rg-link-all-profile aria-label="Apply profile to all LINK channels">
              <option value="">Set all…</option>
              ${profOpts}
            </select>
            <div class="rg-bulk__slider">
              <span class="rg-bulk__label">Manual</span>
              <input class="rg-range" type="range" min="20" max="100" step="5" value="${allManualDuty}" data-rg-link-duty="-1" aria-label="Manual speed for all LINK channels">
              <span class="rg-pct" data-rg-pct-for="link--1">${allManualDuty}%</span>
            </div>
          </div>
          <div class="rg-rows">${rows}</div>
        </div>
      </div>
    </section>`;
}

function renderGpuCard(gpu) {
  if (!gpu) {
    return `<section class="card rg-card" data-ink="lc-3"><div class="card__in"><div class="card__head"><h3>GPU Cooling</h3></div><div class="card__body"><span class="rg-row__temp">CoolerControl isn't connected.</span></div></div></section>`;
  }
  const profs = gpu.profiles || [];
  const allProfOpts = profs.map(p => `<option value="${esc(p.uid)}">${esc(p.name)}</option>`).join('');
  const firstDuty = gpu.channels?.[0]?.duty ?? 50;

  const rows = (gpu.channels || []).map(ch => {
    const opts = [
      ...profs.map(p => `<option value="${esc(p.uid)}"${!ch.is_manual && ch.profile_uid === p.uid ? ' selected' : ''}>${esc(p.name)}</option>`),
      `<option value="__manual__"${ch.is_manual ? ' selected' : ''}>Manual</option>`,
    ].join('');
    const duty = ch.speed_fixed ?? ch.duty ?? 50;
    const manualRow = ch.is_manual
      ? `<div class="rg-row__manual">
           <span class="rg-bulk__label">Manual</span>
           <input class="rg-range" type="range" min="0" max="100" step="5" value="${duty}" data-rg-gpu-duty="${esc(ch.name)}" aria-label="${esc(ch.label)} speed percent">
           <span class="rg-pct" data-rg-pct-for="gpu-${esc(ch.name)}">${duty}%</span>
         </div>`
      : '';
    return `
      <div class="rg-row${ch.is_manual ? ' is-manual' : ''}">
        <div class="rg-row__info">
          <span class="rg-row__name">${esc(ch.label)}</span>
          <span class="rg-row__rpm">${ch.rpm != null ? `${ch.rpm} RPM` : '—'}${ch.duty != null ? ` · ${ch.duty}%` : ''}</span>
        </div>
        <div class="rg-row__ctrl">
          <select class="rg-select" data-rg-gpu-profile="${esc(ch.name)}" aria-label="${esc(ch.label)} profile">${opts}</select>
        </div>
        ${manualRow}
      </div>`;
  }).join('');

  return `
    <section class="card rg-card" data-ink="lc-3">
      <div class="card__in">
        <div class="card__head">
          <h3>${esc(gpu.name)}</h3>
          <span class="rg-card__meta">NVML · CoolerControl</span>
        </div>
        <div class="card__body">
          <div class="rg-bulk">
            <span class="rg-bulk__label">All GPU fans</span>
            <select class="rg-select" data-rg-gpu-all-profile aria-label="Apply profile to all GPU fans">
              <option value="">Set all…</option>
              ${allProfOpts}
            </select>
            <div class="rg-bulk__slider">
              <span class="rg-bulk__label">Manual</span>
              <input class="rg-range" type="range" min="0" max="100" step="5" value="${firstDuty}" data-rg-gpu-duty="all" aria-label="Manual speed for all GPU fans">
              <span class="rg-pct" data-rg-pct-for="gpu-all">${firstDuty}%</span>
            </div>
          </div>
          <div class="rg-rows">${rows}</div>
        </div>
      </div>
    </section>`;
}

function renderKeyboardCard(kb) {
  if (!kb) return '';
  const opts = (kb.profiles || []).map(p => `<option value="${esc(p)}"${p === kb.active_profile ? ' selected' : ''}>${esc(p)}</option>`).join('');
  const macroBtn = kb.macros_url
    ? `<a class="rg-btn" href="${esc(safeUrl(kb.macros_url))}" target="_blank" rel="noopener">${ico('ext')}<span>Macros (${kb.macros_count ?? 0})</span></a>`
    : '';
  return `
    <section class="card rg-card" data-ink="lc-5">
      <div class="card__in">
        <div class="card__head">
          <h3>${esc(kb.name)}</h3>
          <span class="rg-card__meta">fw ${esc(kb.firmware)}</span>
        </div>
        <div class="card__body">
          <div class="rg-k100">
            <div class="rg-k100__left">
              <span class="rg-bulk__label">Profile</span>
              <select class="rg-select" data-rg-kb-profile aria-label="Keyboard profile">${opts}</select>
            </div>
            ${macroBtn}
          </div>
        </div>
      </div>
    </section>`;
}

function renderFxCard(fx) {
  if (!fx?.active || !fx.scene) return '';
  const sc = fx.scene;
  const layerPills = (sc.layers || []).map(L => {
    const col = L.color ? rgbToHex(L.color) : (L.stops?.[0] ? rgbToHex(L.stops[0]) : '#00d2ff');
    const dir = L.type === 'wave' || L.type === 'streak' || L.type === 'surge' ? (L.direction < 0 ? ' ←' : ' →') : '';
    const tgt = L.target && L.target !== 'all' ? ` · ${L.target}` : '';
    return `<span class="rg-fx__layer"><span class="rg-prof-dot" style="--p-col:${col}"></span><span>${esc(L.type)}${dir}${esc(tgt)}</span></span>`;
  }).join('');
  const spd = Number(fx.speed ?? 1).toFixed(2);
  const reactOn = Boolean(fx.reactive);
  const ledsTxt = fx.leds ? `${fx.leds} LEDs · ${fx.devices} devices` : 'Running';
  return `
    <section class="card rg-card" data-ink="lc-5">
      <div class="card__in">
        <div class="card__head">
          <h3>${esc(sc.name || 'Live Scene')}</h3>
          <span class="rg-badge rg-badge--accent">Live</span>
          <span class="rg-card__meta">${esc(ledsTxt)}</span>
        </div>
        <div class="card__body">
          <div class="rg-fx">
            <div class="rg-fx__layers">${layerPills}</div>
            <div class="rg-fx__ctrl">
              <span class="rg-bulk__label">Speed</span>
              <input class="rg-range" type="range" min="0.25" max="2.5" step="0.05" value="${spd}" data-rg-fx-speed aria-label="Scene speed">
              <span class="rg-pct" data-rg-pct-for="fx-speed">${spd}×</span>
              <button class="rg-btn${reactOn ? ' rg-btn--accent' : ''}" type="button" data-rg-fx-reactive aria-pressed="${reactOn}" title="Toggle K100 on-press glow and ripple"><span>On-press</span></button>
              <button class="rg-btn" type="button" data-rg-fx-stop>${ico('stop')}<span>Stop</span></button>
            </div>
          </div>
        </div>
      </div>
    </section>`;
}

function renderLightingColumn() {
  const lighting = V.lighting || { master: { any_on: false, brightness: 100, rgb: [0, 200, 255] }, zones: [], fx: null };
  const master = lighting.master || {};
  const zones = lighting.zones || [];
  const fx = lighting.fx || null;
  const onCount = zones.filter(z => z.on).length;
  const masterHex = rgbToHex(master.rgb);
  const masterBrt = master.brightness ?? 100;

  const swatches = COLOUR_SWATCHES.map(([label, rgb]) =>
    `<button class="rg-swatch" type="button" style="--sw:${rgbToHex(rgb)}" title="${esc(label)}" aria-label="Set all RGB to ${esc(label)}" data-rg-swatch="${rgb.join(',')}"></button>`
  ).join('');

  const allOffLabel = armedAllOff ? 'Turn all off?' : 'All off';

  const masterCard = `
    <section class="card rg-card" data-ink="lc-6">
      <div class="card__in">
        <div class="card__head">
          <h3>All RGB</h3>
          <span class="rg-card__meta">${onCount} of ${zones.length} on</span>
        </div>
        <div class="card__body">
          <div class="rg-rgb-master">
            <div class="rg-swatches">${swatches}</div>
            <div class="rg-rgb-actions">
              <label class="rg-picker-wrap">
                <input class="rg-picker" type="color" value="${masterHex}" data-rg-rgb-picker="all" aria-label="Master RGB colour">
                <span>Colour</span>
              </label>
              <button class="rg-btn" type="button" data-rg-match-theme>${ico('palette')}<span>Match theme</span></button>
              <button class="rg-btn" type="button" data-rg-all-on>All on</button>
              <button class="rg-btn rg-btn--danger${armedAllOff ? ' is-armed' : ''}" type="button" data-rg-all-off${!master.any_on ? ' disabled' : ''}>${allOffLabel}</button>
            </div>
            <div class="rg-bright-row">
              <span class="rg-bulk__label">Brightness</span>
              <input class="rg-range" type="range" min="0" max="100" step="5" value="${masterBrt}" data-rg-rgb-bright="all" aria-label="Master RGB brightness">
              <span class="rg-pct" data-rg-pct-for="rgb-all">${masterBrt}%</span>
            </div>
          </div>
        </div>
      </div>
    </section>`;

  const zoneCards = zones.map((z, i) => {
    const ink = INKS[i % INKS.length];
    const hex = rgbToHex(z.rgb);
    const modeOpts = (z.modes || [z.mode]).map(m =>
      `<option value="${esc(m)}"${m.toLowerCase() === String(z.mode || '').toLowerCase() ? ' selected' : ''}>${esc(fmtMode(m))}</option>`
    ).join('');
    return `
      <section class="card rg-card rg-zone${z.on ? '' : ' is-off'}" data-ink="${ink}">
        <div class="card__in">
          <div class="card__head">
            <div class="rg-zone__head">
              <span class="rg-dot" style="--z-col:${hex}"></span>
              <h3 class="rg-zone__title">${esc(z.name)}</h3>
            </div>
            <button class="rg-switch" type="button" aria-pressed="${z.on}" data-rg-zone-toggle="${esc(z.id)}">${z.on ? 'On' : 'Off'}</button>
          </div>
          <div class="card__body">
            <div class="rg-zone__row">
              <select class="rg-select" data-rg-zone-mode="${esc(z.id)}" aria-label="${esc(z.name)} mode">${modeOpts}</select>
              <input class="rg-picker" type="color" value="${hex}" data-rg-rgb-picker="${esc(z.id)}" aria-label="${esc(z.name)} colour">
            </div>
            <div class="rg-bright-row">
              <input class="rg-range" type="range" min="0" max="100" step="5" value="${z.brightness ?? 100}" data-rg-rgb-bright="${esc(z.id)}" aria-label="${esc(z.name)} brightness">
              <span class="rg-pct" data-rg-pct-for="rgb-${esc(z.id)}">${z.brightness ?? 100}%</span>
            </div>
          </div>
        </div>
      </section>`;
  }).join('');

  return `
    <h2 class="rg-pane-title"><span class="rg-pane-title__left">RGB Lighting</span></h2>
    ${renderProfilesStrip('lighting')}
    ${renderFxCard(fx)}
    ${masterCard}
    <div class="rg-zones">${zoneCards}</div>`;
}

// ---- event handlers ------------------------------------------------------------------------------------------------

function onClick(e) {
  const profApply = e.target.closest('[data-rg-prof-apply]');
  if (profApply) {
    const pid = profApply.dataset.rgProfApply;
    const kind = profApply.dataset.rgProfKind;
    const list = (kind === 'lighting' ? V?.lighting_profiles : V?.cooling_profiles) || [];
    const p = list.find(x => x.id === pid);
    armedDeleteKey = null;
    if (V) {
      if (kind === 'lighting') { V.active_lighting_profile = pid; V.lighting_profile_dirty = false; }
      else { V.active_cooling_profile = pid; V.cooling_profile_dirty = false; }
      render();
    }
    post(`/profiles/${encodeURIComponent(kind)}/${encodeURIComponent(pid)}/apply`, {}, p ? `Applied ${p.name}` : 'Profile applied');
    return;
  }

  const profUpdate = e.target.closest('[data-rg-prof-update]');
  if (profUpdate) {
    const pid = profUpdate.dataset.rgProfUpdate;
    const kind = profUpdate.dataset.rgProfKind;
    const list = (kind === 'lighting' ? V?.lighting_profiles : V?.cooling_profiles) || [];
    const p = list.find(x => x.id === pid);
    armedDeleteKey = null;
    gen++;
    api.put(`${API}/profiles/${encodeURIComponent(kind)}/${encodeURIComponent(pid)}`, {}).then(() => {
      toast(p ? `Updated ${p.name}` : 'Profile updated');
      refresh();
    }).catch(err => toast(err.message || "Couldn't update profile"));
    return;
  }

  const profDel = e.target.closest('[data-rg-prof-del]');
  if (profDel) {
    const pid = profDel.dataset.rgProfDel;
    const kind = profDel.dataset.rgProfKind;
    const key = `${kind}:${pid}`;
    if (armedDeleteKey !== key) {
      armedDeleteKey = key;
      clearTimeout(delArmTimer);
      delArmTimer = setTimeout(() => { armedDeleteKey = null; render(); }, 4000);
      render();
      return;
    }
    armedDeleteKey = null;
    clearTimeout(delArmTimer);
    gen++;
    api.del(`${API}/profiles/${encodeURIComponent(kind)}/${encodeURIComponent(pid)}`).then(() => {
      toast('Profile deleted');
      refresh();
    }).catch(err => toast(err.message || "Couldn't delete profile"));
    return;
  }

  if (e.target.closest('[data-rg-fx-reactive]')) {
    const next = !Boolean(V?.lighting?.fx?.reactive);
    if (V?.lighting?.fx) { V.lighting.fx.reactive = next; render(); }
    post('/fx', { action: 'params', reactive: next }, next ? 'On-press reactive on' : 'On-press reactive off');
    return;
  }

  if (e.target.closest('[data-rg-fx-stop]')) {
    if (V?.lighting?.fx) { V.lighting.fx.active = false; render(); }
    post('/fx', { action: 'stop' }, 'Live scene stopped');
    return;
  }

  if (e.target.closest('[data-rg-import-cue-btn]')) {
    if (!cueInput.isConnected) document.body.append(cueInput);
    cueInput.click();
    return;
  }

  const profNew = e.target.closest('[data-rg-prof-new]');
  if (profNew) {
    addingKind = profNew.dataset.rgProfNew;
    render();
    root.querySelector(`[data-rg-prof-form="${addingKind}"] input[name="name"]`)?.focus();
    return;
  }

  if (e.target.closest('[data-rg-prof-cancel]')) {
    addingKind = null;
    render();
    return;
  }

  const presetBtn = e.target.closest('[data-rg-preset]');
  if (presetBtn) {
    const preset = presetBtn.dataset.rgPreset;
    if (V) { V.active_preset = preset; render(); }
    post('/preset', { preset }, `Cooling set to ${preset[0].toUpperCase() + preset.slice(1)}`);
    return;
  }

  const sw = e.target.closest('[data-rg-swatch]');
  if (sw) {
    const rgb = sw.dataset.rgSwatch.split(',').map(Number);
    applyLocalRgb('all', { on: true, rgb });
    post('/rgb', { target: 'all', on: true, rgb });
    return;
  }

  if (e.target.closest('[data-rg-match-theme]')) {
    const rgb = themeAccentRgb();
    applyLocalRgb('all', { on: true, rgb });
    post('/rgb', { target: 'all', on: true, rgb }, 'RGB matched to theme');
    return;
  }

  if (e.target.closest('[data-rg-all-on]')) {
    applyLocalRgb('all', { on: true });
    post('/rgb', { target: 'all', on: true });
    return;
  }

  if (e.target.closest('[data-rg-all-off]')) {
    if (!armedAllOff) {
      armedAllOff = true;
      clearTimeout(armTimer);
      armTimer = setTimeout(() => { armedAllOff = false; render(); }, 4000);
      render();
      return;
    }
    armedAllOff = false;
    clearTimeout(armTimer);
    applyLocalRgb('all', { on: false });
    post('/rgb', { target: 'all', on: false }, 'All PC RGB off');
    return;
  }

  const zToggle = e.target.closest('[data-rg-zone-toggle]');
  if (zToggle) {
    const zid = zToggle.dataset.rgZoneToggle;
    const zone = V?.lighting?.zones?.find(z => z.id === zid);
    const nextOn = !(zone?.on);
    applyLocalRgb(zid, { on: nextOn });
    post('/rgb', { target: zid, on: nextOn });
  }
}

function onSubmit(e) {
  const form = e.target.closest('[data-rg-prof-form]');
  if (!form) return;
  e.preventDefault();
  const kind = form.dataset.rgProfForm;
  const name = (new FormData(form).get('name') || '').toString().trim();
  if (!name || !kind) return;
  addingKind = null;
  gen++;
  api.post(`${API}/profiles`, { kind, name }).then(() => {
    toast(`Saved ${kind} profile "${name}"`);
    refresh();
  }).catch(err => {
    toast(err.message || "Couldn't save profile");
    render();
  });
}

function onChange(e) {
  const el = e.target;

  if (el.matches('[data-rg-link-all-profile]')) {
    const profile = el.value;
    if (!profile) return;
    post('/cooling/link', { channel_id: -1, profile }, `LINK fans set to ${profile}`);
    el.value = '';
    return;
  }

  if (el.matches('[data-rg-link-profile]')) {
    const chId = Number(el.dataset.rgLinkProfile);
    const profile = el.value;
    if (profile === 'Manual') {
      const ch = V?.cooling?.link_hub?.channels?.find(c => c.channel_id === chId);
      const duty = ch?.kind === 'aio' ? Math.max(50, V?.cooling?.link_hub?.manual_pump_duty ?? 70) : (V?.cooling?.link_hub?.manual_fan_duty ?? 50);
      if (ch) { ch.profile = 'Manual'; ch.is_manual = true; ch.duty = duty; render(); }
      post('/cooling/link', { channel_id: chId, duty });
    } else {
      post('/cooling/link', { channel_id: chId, profile });
    }
    return;
  }

  if (el.matches('[data-rg-gpu-all-profile]')) {
    const profile_uid = el.value;
    if (!profile_uid) return;
    post('/cooling/gpu', { channel: 'all', profile_uid }, 'GPU fan profile applied');
    el.value = '';
    return;
  }

  if (el.matches('[data-rg-gpu-profile]')) {
    const chName = el.dataset.rgGpuProfile;
    const val = el.value;
    if (val === '__manual__') {
      const ch = V?.cooling?.gpu?.channels?.find(c => c.name === chName);
      const duty = ch?.duty ?? 50;
      if (ch) { ch.is_manual = true; ch.speed_fixed = duty; ch.profile_name = 'Manual'; render(); }
      post('/cooling/gpu', { channel: chName, duty });
    } else {
      post('/cooling/gpu', { channel: chName, profile_uid: val });
    }
    return;
  }

  if (el.matches('[data-rg-kb-profile]')) {
    post('/keyboard/profile', { profile: el.value }, `K100 profile: ${el.value}`);
    return;
  }

  if (el.matches('[data-rg-zone-mode]')) {
    const zid = el.dataset.rgZoneMode;
    const mode = el.value;
    applyLocalRgb(zid, { mode, on: mode.toLowerCase() !== 'off' });
    post('/rgb', { target: zid, mode });
    return;
  }

  if (el.matches('[data-rg-rgb-picker]')) {
    const target = el.dataset.rgRgbPicker;
    const rgb = hexToRgb(el.value);
    if (!rgb) return;
    applyLocalRgb(target, { on: true, rgb });
    post('/rgb', { target, on: true, rgb });
  }
}

function onInput(e) {
  const el = e.target;

  if (el.matches('[data-rg-fx-speed]')) {
    const speed = Number(el.value);
    const lbl = root.querySelector('[data-rg-pct-for="fx-speed"]');
    if (lbl) lbl.textContent = `${speed.toFixed(2)}×`;
    sendThrottled('fx-speed', () => post('/fx', { action: 'params', speed }));
    return;
  }

  if (el.matches('[data-rg-link-duty]')) {
    const chId = Number(el.dataset.rgLinkDuty);
    const duty = Number(el.value);
    const lbl = root.querySelector(`[data-rg-pct-for="link-${chId}"]`);
    if (lbl) lbl.textContent = `${duty}%`;
    sendThrottled(`link-${chId}`, () => post('/cooling/link', { channel_id: chId, duty }));
    return;
  }

  if (el.matches('[data-rg-gpu-duty]')) {
    const chName = el.dataset.rgGpuDuty;
    const duty = Number(el.value);
    const lbl = root.querySelector(`[data-rg-pct-for="gpu-${CSS.escape(chName)}"]`);
    if (lbl) lbl.textContent = `${duty}%`;
    sendThrottled(`gpu-${chName}`, () => post('/cooling/gpu', { channel: chName, duty }));
    return;
  }

  if (el.matches('[data-rg-rgb-bright]')) {
    const target = el.dataset.rgRgbBright;
    const brightness = Number(el.value);
    const lbl = root.querySelector(`[data-rg-pct-for="rgb-${CSS.escape(target)}"]`);
    if (lbl) lbl.textContent = `${brightness}%`;
    sendThrottled(`rgb-brt-${target}`, () => post('/rgb', { target, brightness }));
    return;
  }

  if (el.matches('[data-rg-rgb-picker]')) {
    const target = el.dataset.rgRgbPicker;
    const rgb = hexToRgb(el.value);
    if (!rgb) return;
    sendThrottled(`rgb-col-${target}`, () => post('/rgb', { target, on: true, rgb }));
  }
}

function applyLocalRgb(target, patch) {
  if (!V?.lighting) return;
  const zones = target === 'all' ? V.lighting.zones : V.lighting.zones.filter(z => z.id === target);
  for (const z of zones) {
    if (patch.on !== undefined) z.on = patch.on;
    if (patch.rgb) z.rgb = patch.rgb;
    if (patch.mode) z.mode = patch.mode;
    if (patch.brightness !== undefined) z.brightness = patch.brightness;
  }
  if (target === 'all') {
    if (patch.rgb) V.lighting.master.rgb = patch.rgb;
    if (patch.brightness !== undefined) V.lighting.master.brightness = patch.brightness;
  }
  V.lighting.master.any_on = V.lighting.zones.some(z => z.on);
  V.lighting.master.on = V.lighting.zones.length > 0 && V.lighting.zones.every(z => z.on);
  render();
}
