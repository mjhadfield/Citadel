// Header usage strip for #unreal (#bd-usage-bar in index.html): full-width 3-column telemetry bar
// showing live 5-hour and 7-day usage bars for Claude, Gemini (Antigravity), and Codex.
import * as api from './api.js';
import { $, esc, ico, ago, toast } from './util.js';

const API = '/api/owner/board/usage';
const POLL_MS = 60_000;
const TICK_MS = 30_000;
const WIN_5H_S = 5 * 3600;
const WIN_7D_S = 7 * 86400;

const barEl = $('#bd-usage-bar');
let active = false;
let bound = false;
let data = null;
let refreshing = false;
let pollTimer = 0;
let tickTimer = 0;

function fmtCountdown(resetsAt, now) {
  if (!resetsAt) return '';
  const diff = Math.round(resetsAt - now);
  if (diff <= 0) return 'Reset';
  const mins = Math.ceil(diff / 60);
  if (mins < 60) return `${mins}m`;
  const hrs = Math.floor(mins / 60);
  const remM = mins % 60;
  if (hrs < 24) return remM ? `${hrs}h ${remM}m` : `${hrs}h`;
  const days = Math.floor(hrs / 24);
  const remH = hrs % 24;
  return remH ? `${days}d ${remH}h` : `${days}d`;
}

function heatOf(pct) {
  if (pct == null) return '';
  if (pct >= 90) return 'crit';
  if (pct >= 75) return 'warn';
  return '';
}

function fmtWin(w, now, durationS) {
  if (!w) return null;
  const isReset = w.reset || (w.resets_at && now >= w.resets_at);
  let elapsedPct = null;
  if (!isReset && w.resets_at && durationS) {
    const rem = w.resets_at - now;
    if (rem > 0 && rem <= durationS) {
      elapsedPct = Math.round(Math.max(0, Math.min(100, ((durationS - rem) / durationS) * 100)));
    }
  }
  return {
    pct: isReset ? 0 : Math.round(w.used_pct ?? 0),
    reset: !!isReset,
    countdown: fmtCountdown(w.resets_at, now),
    elapsedPct,
  };
}

function tooltipFor(a, now) {
  const lines = [a.label];
  if (a.status !== 'ok') {
    lines.push(a.note || 'No usage data yet');
    return lines.join('\n');
  }
  const fh = fmtWin(a.five_hour, now, WIN_5H_S);
  const wk = fmtWin(a.weekly, now, WIN_7D_S);
  if (fh) lines.push(`5-hour window: ${fh.pct}% used${fh.elapsedPct != null ? ` · ${fh.elapsedPct}% elapsed` : ''}${fh.countdown ? ` (${fh.reset ? 'reset' : `resets in ${fh.countdown}`})` : ''}`);
  if (wk) lines.push(`7-day window: ${wk.pct}% used${wk.elapsedPct != null ? ` · ${wk.elapsedPct}% elapsed` : ''}${wk.countdown ? ` (${wk.reset ? 'reset' : `resets in ${wk.countdown}`})` : ''}`);
  if (a.updated_at) lines.push(`Updated ${ago(a.updated_at)}`);
  if (a.note) lines.push(a.note);
  return lines.join('\n');
}

function renderRow(label, win) {
  if (!win) {
    return `<div class="bdu-row is-na">
      <span class="bdu-lbl">${esc(label)}</span>
      <span class="bdu-track" aria-hidden="true"></span>
      <span class="bdu-pct">—</span>
      <span class="bdu-rst"></span>
    </div>`;
  }
  const heat = heatOf(win.pct);
  const pace = win.elapsedPct != null
    ? `<span class="bdu-pace" style="left:${win.elapsedPct}%"></span>`
    : '';
  return `<div class="bdu-row" data-heat="${esc(heat)}">
    <span class="bdu-lbl">${esc(label)}</span>
    <span class="bdu-track" aria-hidden="true"><i style="width:${win.pct}%"></i>${pace}</span>
    <span class="bdu-pct">${win.pct}%</span>
    <span class="bdu-rst">${esc(win.countdown)}</span>
  </div>`;
}

function renderCell(a, now) {
  const id = esc(a.id || '');
  const label = esc(a.label || a.id || '');
  const tip = esc(tooltipFor(a, now));
  if (a.status !== 'ok') {
    const msg = a.status === 'waiting' ? 'Waiting for next turn' : a.status === 'unavailable' ? 'Not set up' : 'Unavailable';
    return `<div class="bdu-cell bdu-cell--${id} is-empty" title="${tip}">
      <span class="bdu-tag">${label}</span>
      <span class="bdu-msg">${esc(msg)}</span>
    </div>`;
  }
  const fh = fmtWin(a.five_hour, now, WIN_5H_S);
  const wk = fmtWin(a.weekly, now, WIN_7D_S);
  return `<div class="bdu-cell bdu-cell--${id}" title="${tip}">
    <span class="bdu-tag">${label}</span>
    <div class="bdu-bars">
      ${renderRow('5h', fh)}
      ${renderRow('7d', wk)}
    </div>
  </div>`;
}

function render() {
  if (!barEl) return;
  if (!data || !Array.isArray(data.agents)) {
    barEl.innerHTML = '';
    return;
  }
  const now = Date.now() / 1000;
  const cells = data.agents.map(a => renderCell(a, now)).join('');
  barEl.innerHTML = `<div class="bdu-grid">${cells}</div>`
    + `<button type="button" class="btn btn--icon bdu-refresh${refreshing ? ' is-busy' : ''}" data-bdu-refresh title="Refresh usage windows" aria-label="Refresh usage windows">${ico('refresh')}</button>`;
}

export async function load({ quiet = true } = {}) {
  if (!barEl) return;
  try {
    data = await api.get(API);
    render();
  } catch (err) {
    if (!quiet) toast(err.message || 'Could not load usage windows');
  }
}

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  render();
  try {
    data = await api.post(`${API}/refresh`, {});
  } catch (err) {
    toast(err.message || 'Could not refresh usage windows');
  } finally {
    refreshing = false;
    render();
  }
}

function startTimers() {
  stopTimers();
  pollTimer = setInterval(() => {
    if (!active || document.hidden || document.documentElement.dataset.gaming === '1') return;
    load({ quiet: true });
  }, POLL_MS);
  tickTimer = setInterval(() => {
    if (!active || document.hidden || !data) return;
    render();
  }, TICK_MS);
}

function stopTimers() {
  clearInterval(pollTimer); pollTimer = 0;
  clearInterval(tickTimer); tickTimer = 0;
}

export function onView(isUnreal) {
  if (!bound && barEl) {
    bound = true;
    barEl.addEventListener('click', e => {
      if (e.target.closest('[data-bdu-refresh]')) refresh();
    });
  }
  const was = active;
  active = !!isUnreal;
  if (active && !was) {
    load({ quiet: true });
    startTimers();
  } else if (!active && was) {
    stopTimers();
  }
}
