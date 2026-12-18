// Board Scratchpad view inside #view-unreal: Audio Audition Lab, Visual Progress & Reference Gallery.
//
// Everything uses .bd-sc* / [data-bd-sc-*]; never reuse [data-act] or [data-date].
// Never call window.confirm() or window.prompt(). Every HTML insertion passes through esc().
import * as api from './api.js';
import { $, esc, ico, ago, toast } from './util.js';

const API = '/api/owner/board/scratch';

const STATUS_META = {
  request:   { label: 'Waiting for options', cls: '' },
  review:    { label: 'Ready for Mike',      cls: 'bd-pill--mike' },
  revisions: { label: 'More options asked',  cls: 'bd-pill--high' },
  decided:   { label: 'Decided',             cls: 'bd-pill--ok' },
  archived:  { label: 'Archived',            cls: '' },
};

const SECTION_LABELS = {
  audio:  'Audio',
  visual: 'Visual',
  mixed:  'Mixed',
};

const KIND_LABELS = {
  options:   'Options',
  progress:  'Progress update',
  reference: 'Reference board',
};

const LOOP_HINT_RE = /\b(loop|engine|idle|rain|wind|tyre|tire|ambience|ambient|bed|hum|screech|drone)\b/i;

let roundsData = null;        // { rounds, counts, section_counts }
let loading = false;
let loadError = null;
let selectedId = null;
let sectionFilter = 'all';    // 'all' | 'audio' | 'visual'
let visualKindFilter = 'all'; // 'all' | 'options' | 'progress' | 'reference'
let statusFilter = 'open';    // 'open' | 'review' | 'request' | 'revisions' | 'decided' | 'archived' | 'all'
let searchQuery = '';
let newFormOpen = false;
let newFormCardId = '';
let addOptOpen = false;
let uploading = false;
let delRoundArmed = null;
let delRoundTimer = 0;
let postToCard = true;
let lightboxOptId = null;     // image option id open in lightbox
let lastPlayedAudioId = null; // tracks active/last-played audio option for `L` shortcut

// Side-by-side image compare state: { roundId, leftId, rightId } | null
let compareState = null;

// Per-round combine tray: roundId -> Map<optionId, { volume: 0..100, offsetMs: 0..500 }>
const combineMap = new Map();

const loopPrefs = new Map();          // optionId -> boolean
const optNoteDrafts = new Map();      // optionId -> string
const optNoteTimers = new Map();      // optionId -> timeout id
const roundFeedbackDrafts = new Map();// roundId -> string

// Client-side Web Audio waveform + multi-track combine playback state
let audioCtx = null;
const decodedBuffers = new Map();     // file_url -> Promise<AudioBuffer | null>
const waveformPeaks = new Map();      // file_url -> { peaks: Float32Array, duration: number }
let combineNodes = [];                // active AudioBufferSourceNode[]
let combineStopTimer = 0;
let combinePlayingRoundId = null;

let host = null;              // { root, getItems, openCard, renderMarkdown, isScratchActive, onChange }

export function init(callbacks) {
  host = callbacks;
}

export function getCounts() {
  return roundsData?.counts || null;
}

export function getSelectedId() {
  return selectedId;
}

export function hasLightbox() {
  return Boolean(lightboxOptId);
}

export function closeLightbox() {
  if (!lightboxOptId) return false;
  lightboxOptId = null;
  renderLightbox();
  return true;
}

export function isTypingInScratch() {
  const el = document.activeElement;
  return Boolean(el && host?.root?.contains(el) && el.closest('.bd-sc') && el.matches('input, textarea, select'));
}

export async function load({ quiet = false, select = null } = {}) {
  if (!quiet) { loading = true; host?.onChange?.(); }
  try {
    roundsData = await api.get(`${API}?project=overland&archived=1`);
    loadError = null;
    if (select) selectedId = select;
    const list = roundsData?.rounds || [];
    if (selectedId && !list.some(r => r.id === selectedId)) selectedId = null;
    if (!selectedId && list.length) {
      const first = filteredRounds()[0] || list[0];
      if (first) selectedId = first.id;
    }
  } catch (err) {
    loadError = err.message || 'Could not load scratchpad.';
  } finally {
    loading = false;
    host?.onChange?.();
  }
}

export function openNewForCard(itemId = '', { section = null, roundKind = null } = {}) {
  newFormOpen = true;
  newFormCardId = itemId || '';
  if (section && ['audio', 'visual'].includes(section)) sectionFilter = section;
  if (roundKind && ['options', 'progress', 'reference'].includes(roundKind)) visualKindFilter = roundKind;
  addOptOpen = false;
  host?.onChange?.();
}

export function openRound(roundId) {
  if (selectedId !== roundId) stopCombined();
  selectedId = roundId;
  newFormOpen = false;
  addOptOpen = false;
  const r = findRound(roundId);
  if (r) {
    // Ensure the round is visible under current section/kind/status filters
    if (sectionFilter === 'audio' && !['audio', 'mixed'].includes(r.section || 'visual')) {
      sectionFilter = 'all';
    } else if (sectionFilter === 'visual' && !['visual', 'mixed'].includes(r.section || 'visual')) {
      sectionFilter = 'all';
    }
    if (sectionFilter === 'visual' && visualKindFilter !== 'all' && (r.round_kind || 'options') !== visualKindFilter) {
      visualKindFilter = 'all';
    }
    if (r.status === 'archived') {
      statusFilter = 'archived';
    } else if (r.status === 'decided' && statusFilter === 'open') {
      statusFilter = 'all';
    } else if (r.status !== statusFilter && statusFilter !== 'all' && !(statusFilter === 'open' && ['request', 'review', 'revisions'].includes(r.status))) {
      statusFilter = 'all';
    }
  }
  host?.onChange?.();
}

export function openForCard(itemId, { section = null } = {}) {
  let list = (roundsData?.rounds || []).filter(r => r.item_id === itemId);
  if (section === 'audio') {
    const audioList = list.filter(r => ['audio', 'mixed'].includes(r.section || 'visual'));
    if (audioList.length) list = audioList;
  } else if (section === 'visual') {
    const visList = list.filter(r => ['visual', 'mixed'].includes(r.section || 'visual'));
    if (visList.length) list = visList;
  }
  if (list.length) {
    const pick = list.find(r => r.status === 'review')
      || list.find(r => !['decided', 'archived'].includes(r.status))
      || list.find(r => r.status !== 'archived')
      || list[0];
    if (section && ['audio', 'visual'].includes(section)) sectionFilter = section;
    openRound(pick.id);
  } else {
    openNewForCard(itemId, { section });
  }
}

function allRounds() {
  return roundsData?.rounds || [];
}

function findRound(id) {
  return allRounds().find(r => r.id === id) || null;
}

function mergeRound(rnd) {
  if (!rnd) return;
  if (!roundsData) roundsData = { rounds: [rnd], counts: {}, section_counts: {} };
  const idx = roundsData.rounds.findIndex(r => r.id === rnd.id);
  if (idx >= 0) roundsData.rounds[idx] = rnd;
  else roundsData.rounds.unshift(rnd);
  recomputeCounts();
}

function recomputeCounts() {
  if (!roundsData) return;
  const c = { request: 0, review: 0, revisions: 0, decided: 0, archived: 0, open: 0 };
  const sc = {
    all:    { total: 0, open: 0, review: 0 },
    audio:  { total: 0, open: 0, review: 0 },
    visual: { total: 0, open: 0, review: 0 },
    mixed:  { total: 0, open: 0, review: 0 },
  };
  for (const r of roundsData.rounds) {
    if (c[r.status] !== undefined) c[r.status]++;
    if (r.status !== 'archived') {
      const sec = r.section || 'visual';
      const isOpen = ['request', 'review', 'revisions'].includes(r.status);
      const isRev = r.status === 'review';
      const buckets = sec === 'mixed' ? ['all', 'audio', 'visual', 'mixed'] : ['all', sec];
      for (const b of buckets) {
        if (!sc[b]) continue;
        sc[b].total++;
        if (isOpen) sc[b].open++;
        if (isRev) sc[b].review++;
      }
    }
  }
  c.open = c.request + c.review + c.revisions;
  roundsData.counts = c;
  roundsData.section_counts = sc;
}

function matchesSection(r, sec = sectionFilter) {
  if (sec === 'all') return true;
  const rSec = r.section || 'visual';
  if (sec === 'audio') return rSec === 'audio' || rSec === 'mixed';
  if (sec === 'visual') return rSec === 'visual' || rSec === 'mixed';
  return rSec === sec;
}

function matchesSearch(r) {
  const words = searchQuery.trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return true;
  const hay = `${r.title} ${r.id} ${r.prompt} ${r.item_title} ${r.item_task_id} ${r.assignee} ${r.feedback} ${r.section || ''} ${r.round_kind || ''} ${(r.options || []).map(o => `${o.label} ${o.file_name} ${o.notes} ${o.feedback} ${o.meta?.prompt || ''} ${o.meta?.preset || ''} ${o.meta?.engine || ''}`).join(' ')}`.toLowerCase();
  return words.every(w => hay.includes(w));
}

function filteredRounds() {
  return allRounds().filter(r => {
    if (!matchesSection(r, sectionFilter)) return false;
    if (sectionFilter === 'visual' && visualKindFilter !== 'all' && (r.round_kind || 'options') !== visualKindFilter) {
      return false;
    }
    if (statusFilter === 'open' && !['request', 'review', 'revisions'].includes(r.status)) return false;
    if (statusFilter === 'all' && r.status === 'archived') return false;
    if (!['open', 'all'].includes(statusFilter) && r.status !== statusFilter) return false;
    return matchesSearch(r);
  });
}

function fmtBytes(n) {
  if (!n) return '';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function fmtDuration(sec) {
  if (!Number.isFinite(sec) || sec <= 0) return '';
  if (sec < 60) return `${sec.toFixed(sec < 10 ? 1 : 0)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}:${String(s).padStart(2, '0')}`;
}

function defaultLoopFor(opt) {
  if (loopPrefs.has(opt.id)) return loopPrefs.get(opt.id);
  if (opt.meta && typeof opt.meta.loop === 'boolean') return opt.meta.loop;
  return LOOP_HINT_RE.test(`${opt.label} ${opt.file_name}`);
}

function getCombineTracks(roundId) {
  if (!combineMap.has(roundId)) combineMap.set(roundId, new Map());
  return combineMap.get(roundId);
}

// ---- Web Audio decoding, inline waveform canvas & multi-track combine preview ----

function getAudioCtx() {
  if (!audioCtx) {
    const Ctor = window.AudioContext || window.webkitAudioContext;
    if (Ctor) audioCtx = new Ctor();
  }
  if (audioCtx && audioCtx.state === 'suspended') {
    audioCtx.resume().catch(() => {});
  }
  return audioCtx;
}

function computePeaks(buffer, bars = 72) {
  const ch = buffer.getChannelData(0);
  const blockSize = Math.max(1, Math.floor(ch.length / bars));
  const peaks = new Float32Array(bars);
  let max = 0.001;
  for (let i = 0; i < bars; i++) {
    const start = i * blockSize;
    const end = Math.min(ch.length, start + blockSize);
    let peak = 0;
    const step = Math.max(1, Math.floor((end - start) / 64));
    for (let j = start; j < end; j += step) {
      const v = Math.abs(ch[j]);
      if (v > peak) peak = v;
    }
    peaks[i] = peak;
    if (peak > max) max = peak;
  }
  for (let i = 0; i < bars; i++) peaks[i] = peaks[i] / max;
  return peaks;
}

function fetchDecodeAudio(url) {
  if (!url) return Promise.resolve(null);
  if (decodedBuffers.has(url)) return decodedBuffers.get(url);
  const p = (async () => {
    try {
      const ctx = getAudioCtx();
      if (!ctx) return null;
      const res = await fetch(url, { credentials: 'same-origin' });
      if (!res.ok) return null;
      const arr = await res.arrayBuffer();
      const buf = await ctx.decodeAudioData(arr);
      waveformPeaks.set(url, { peaks: computePeaks(buf), duration: buf.duration });
      return buf;
    } catch {
      return null;
    }
  })();
  decodedBuffers.set(url, p);
  return p;
}

function drawWaveform(canvas, url, progress = 0) {
  if (!canvas || !canvas.isConnected) return;
  const info = waveformPeaks.get(url);
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const w = Math.max(120, Math.floor(canvas.clientWidth || 240));
  const h = Math.max(28, Math.floor(canvas.clientHeight || 36));
  if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
    canvas.width = w * dpr;
    canvas.height = h * dpr;
  }
  const g = canvas.getContext('2d');
  if (!g) return;
  g.save();
  g.scale(dpr, dpr);
  g.clearRect(0, 0, w, h);

  const cs = getComputedStyle(canvas);
  const accent = cs.getPropertyValue('--bd-c').trim() || '#d49a35';
  const dim = cs.getPropertyValue('--edge-strong').trim() || '#555';

  const peaks = info?.peaks;
  if (!peaks) {
    // Subtle baseline before decode completes
    g.fillStyle = dim;
    g.globalAlpha = 0.45;
    g.fillRect(0, Math.floor(h / 2) - 1, w, 2);
    g.restore();
    return;
  }

  const n = peaks.length;
  const gap = 2;
  const barW = Math.max(1.5, (w - gap * (n - 1)) / n);
  const playedIdx = Math.floor(progress * n);
  for (let i = 0; i < n; i++) {
    const bh = Math.max(3, peaks[i] * (h - 6));
    const x = i * (barW + gap);
    const y = (h - bh) / 2;
    g.fillStyle = i < playedIdx ? accent : dim;
    g.globalAlpha = i < playedIdx ? 0.95 : 0.72;
    g.fillRect(x, y, barW, bh);
  }
  g.restore();
}

export function afterRender(root) {
  if (!root) return;
  root.querySelectorAll('canvas[data-bd-sc-wave]').forEach(canvas => {
    const url = canvas.dataset.bdScWaveUrl;
    const oid = canvas.dataset.bdScWave;
    if (!url) return;
    if (waveformPeaks.has(url)) {
      const audio = root.querySelector(`audio[data-bd-sc-media="${CSS.escape(oid)}"]`);
      const prog = audio && audio.duration ? (audio.currentTime / audio.duration) : 0;
      drawWaveform(canvas, url, prog);
      const durEl = root.querySelector(`[data-bd-sc-dur="${CSS.escape(oid)}"]`);
      if (durEl && !durEl.textContent) durEl.textContent = fmtDuration(waveformPeaks.get(url).duration);
    } else {
      drawWaveform(canvas, url, 0);
      fetchDecodeAudio(url).then(() => {
        if (!canvas.isConnected) return;
        const audio = root.querySelector(`audio[data-bd-sc-media="${CSS.escape(oid)}"]`);
        const prog = audio && audio.duration ? (audio.currentTime / audio.duration) : 0;
        drawWaveform(canvas, url, prog);
        const info = waveformPeaks.get(url);
        const durEl = root.querySelector(`[data-bd-sc-dur="${CSS.escape(oid)}"]`);
        if (durEl && info?.duration) durEl.textContent = fmtDuration(info.duration);
      });
    }
  });
}

function stopCombined() {
  clearTimeout(combineStopTimer);
  combineStopTimer = 0;
  for (const node of combineNodes) {
    try { node.stop(); } catch { /* already ended */ }
    try { node.disconnect(); } catch { /* ignore */ }
  }
  combineNodes = [];
  const was = combinePlayingRoundId;
  combinePlayingRoundId = null;
  if (was && host?.root) {
    const btn = host.root.querySelector('[data-bd-sc-combine-play]');
    if (btn) {
      btn.classList.remove('bd-btn--on');
      btn.innerHTML = `${ico('play')}<span>Play Combined</span>`;
    }
  }
}

async function playCombined(roundId) {
  const r = findRound(roundId);
  if (!r) return;
  if (combinePlayingRoundId === roundId) {
    stopCombined();
    return;
  }
  stopCombined();
  pauseOtherMedia(null);

  const tracks = getCombineTracks(roundId);
  const optById = new Map((r.options || []).map(o => [o.id, o]));
  const items = [];
  for (const [oid, cfg] of tracks.entries()) {
    const opt = optById.get(oid);
    if (opt && opt.kind === 'audio' && opt.file_url) items.push({ opt, cfg });
  }
  if (!items.length) { toast('Add at least one audio clip to Combine Preview'); return; }

  const ctx = getAudioCtx();
  if (!ctx) { toast('Web Audio is not available in this browser'); return; }
  if (ctx.state === 'suspended') await ctx.resume().catch(() => {});

  const buffers = await Promise.all(items.map(it => fetchDecodeAudio(it.opt.file_url)));
  const startAt = ctx.currentTime + 0.04;
  let maxEnd = 0;
  const started = [];

  for (let i = 0; i < items.length; i++) {
    const buf = buffers[i];
    if (!buf) continue;
    const { cfg } = items[i];
    const src = ctx.createBufferSource();
    src.buffer = buf;
    const gain = ctx.createGain();
    gain.gain.value = Math.max(0, Math.min(1, (cfg.volume ?? 100) / 100));
    src.connect(gain);
    gain.connect(ctx.destination);
    const offsetSec = Math.max(0, (cfg.offsetMs ?? 0) / 1000);
    src.start(startAt + offsetSec);
    started.push(src);
    maxEnd = Math.max(maxEnd, offsetSec + buf.duration);
  }

  if (!started.length) { toast('Could not decode audio clips for layering'); return; }
  combineNodes = started;
  combinePlayingRoundId = roundId;
  const btn = host?.root?.querySelector('[data-bd-sc-combine-play]');
  if (btn) {
    btn.classList.add('bd-btn--on');
    btn.innerHTML = `${ico('stop')}<span>Stop Combined</span>`;
  }
  combineStopTimer = setTimeout(() => stopCombined(), Math.ceil((maxEnd + 0.15) * 1000));
}

function stopAllAudio() {
  stopCombined();
  pauseOtherMedia(null);
}

// ---- Filter bar inside #bd-filters ----

export function renderFilterBar(chipsEl, searchEl) {
  if (searchEl && searchEl.placeholder !== 'Find in scratchpad…') {
    searchEl.placeholder = 'Find in scratchpad…';
    searchEl.value = searchQuery;
  }
  const c = roundsData?.counts || { open: 0, review: 0, request: 0, revisions: 0, decided: 0, archived: 0 };
  const activeTotal = allRounds().filter(r => r.status !== 'archived').length;
  const pill = (id, label, count, cls = '') =>
    `<button class="bd-btn bd-btn--sm bd-chip${cls}${statusFilter === id ? ' bd-btn--on' : ''}" type="button" data-bd-sc-filter="${id}" aria-pressed="${statusFilter === id}">${esc(label)} <span class="bd-cnt">${count}</span></button>`;
  chipsEl.innerHTML = `
    <span class="bd-chips__set">
      ${pill('open', 'Open', c.open || 0)}
      ${pill('review', 'Ready for Mike', c.review || 0, ' bd-btn--warn')}
      ${pill('request', 'Waiting', c.request || 0)}
      ${pill('revisions', 'More options', c.revisions || 0)}
      ${pill('decided', 'Decided', c.decided || 0)}
      ${pill('all', 'All', activeTotal)}
      ${pill('archived', 'Archive', c.archived || 0)}
    </span>
    <button class="bd-btn bd-btn--primary bd-btn--sm bd-sc-new-btn" type="button" data-bd-sc-new-toggle>
      ${ico(newFormOpen ? 'x' : 'plus')}<span>${newFormOpen ? 'Cancel' : 'Request options'}</span>
    </button>
  `;
}

// ---- Section tabs & main view ----

function renderSectionBar() {
  const sc = roundsData?.section_counts || {
    all: { total: 0, open: 0, review: 0 },
    audio: { total: 0, open: 0, review: 0 },
    visual: { total: 0, open: 0, review: 0 },
  };
  const secTab = (id, label, iconName, stats) => {
    const rev = stats?.review || 0;
    const open = stats?.open || 0;
    const badge = rev > 0
      ? `<span class="bd-pill bd-pill--mike">${rev}</span>`
      : `<span class="bd-cnt">${open}</span>`;
    return `<button class="bd-tab bd-sc-sectab" type="button" data-bd-sc-section="${id}" aria-selected="${sectionFilter === id}">${iconName ? ico(iconName) : ''}<span>${esc(label)}</span>${badge}</button>`;
  };

  let visualSub = '';
  if (sectionFilter === 'visual') {
    const visRounds = allRounds().filter(r => r.status !== 'archived' && matchesSection(r, 'visual'));
    const kCount = k => k === 'all' ? visRounds.length : visRounds.filter(r => (r.round_kind || 'options') === k).length;
    const kBtn = (k, lbl) =>
      `<button class="bd-btn bd-btn--sm bd-chip${visualKindFilter === k ? ' bd-btn--on' : ''}" type="button" data-bd-sc-vkind="${k}" aria-pressed="${visualKindFilter === k}">${esc(lbl)} <span class="bd-cnt">${kCount(k)}</span></button>`;
    visualSub = `
      <div class="bd-sc-subfilters" role="group" aria-label="Visual round types">
        ${kBtn('all', 'All Visual')}
        ${kBtn('options', 'Options')}
        ${kBtn('progress', 'Progress Updates')}
        ${kBtn('reference', 'References')}
      </div>
    `;
  }

  return `
    <div class="bd-sc-secbar">
      <div class="bd-tabs" role="tablist" aria-label="Scratchpad sections">
        ${secTab('all', 'All', null, sc.all)}
        ${secTab('audio', 'Audio', 'wave', sc.audio)}
        ${secTab('visual', 'Visual', 'image', sc.visual)}
      </div>
      ${visualSub}
    </div>
  `;
}

export function renderMainHtml() {
  if (loading && !roundsData) return `<div class="bd-col__empty">Loading scratchpad…</div>`;
  if (loadError) return `<div class="bd-callout"><strong>Could not load scratchpad</strong>${esc(loadError)}</div>`;

  const list = filteredRounds();
  const current = selectedId ? findRound(selectedId) : null;

  return `
    <div class="bd-sc">
      ${renderSectionBar()}
      ${newFormOpen ? renderNewRoundForm() : ''}
      <div class="bd-sc-layout">
        <aside class="bd-sc-list" aria-label="Scratchpad rounds">
          ${!list.length
            ? `<div class="bd-col__empty">${allRounds().length ? 'No rounds match this filter.' : 'No scratchpad rounds yet. Ask for options on any task, or let an agent pitch variations here.'}</div>`
            : list.map(renderRoundRow).join('')}
        </aside>
        <section class="bd-sc-detail" aria-label="Active review round">
          ${current ? renderRoundDetail(current) : `<div class="bd-sc-empty">${ico('spark')}<p>Select a scratchpad round to audition audio, inspect visual progress, or leave feedback.</p></div>`}
        </section>
      </div>
    </div>
  `;
}

function renderNewRoundForm() {
  const items = (host?.getItems?.() || []).filter(i => i.stage !== 'done');
  const cardOptions = items.map(i =>
    `<option value="${esc(i.id)}"${newFormCardId === i.id ? ' selected' : ''}>${esc(i.title)} (${esc(i.stage)})</option>`
  ).join('');
  const defSec = sectionFilter === 'audio' ? 'audio' : 'visual';
  const defKind = (sectionFilter === 'visual' && visualKindFilter !== 'all') ? visualKindFilter : 'options';
  return `
    <form class="bd-sc-new" data-bd-sc-create>
      <div class="bd-sc-new__head">
        <strong>New scratchpad round</strong>
        <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-new-toggle>${ico('x')}<span>Cancel</span></button>
      </div>
      <div class="bd-sc-new__grid">
        <label class="bd-prop">
          <span>Topic</span>
          <input class="bd-input" name="title" placeholder="e.g. Zombie rooftop splat variations" maxlength="160" required>
        </label>
        <label class="bd-prop">
          <span>Section</span>
          <select class="bd-select" name="section">
            <option value="audio"${defSec === 'audio' ? ' selected' : ''}>Audio</option>
            <option value="visual"${defSec === 'visual' ? ' selected' : ''}>Visual</option>
            <option value="mixed">Mixed</option>
          </select>
        </label>
        <label class="bd-prop">
          <span>Kind</span>
          <select class="bd-select" name="round_kind">
            <option value="options"${defKind === 'options' ? ' selected' : ''}>Options</option>
            <option value="progress"${defKind === 'progress' ? ' selected' : ''}>Progress update</option>
            <option value="reference"${defKind === 'reference' ? ' selected' : ''}>Reference board</option>
          </select>
        </label>
        <label class="bd-prop">
          <span>Linked card (optional)</span>
          <select class="bd-select" name="item_id">
            <option value="">None (standalone)</option>
            ${cardOptions}
          </select>
        </label>
        <label class="bd-prop">
          <span>Ask</span>
          <select class="bd-select" name="assignee">
            <option value="unassigned">Either agent</option>
            <option value="claude">Claude</option>
            <option value="gemini">Gemini</option>
            <option value="codex">Codex</option>
            <option value="mike">Mike</option>
          </select>
        </label>
        <label class="bd-prop bd-sc-new__wide">
          <span>What you want to compare or collect</span>
          <textarea class="bd-textarea" name="prompt" rows="2" placeholder="Describe the vibe, variations, progress stage, or reference focus"></textarea>
        </label>
      </div>
      <div class="bd-sc-new__foot">
        <button class="bd-btn bd-btn--primary bd-btn--sm" type="submit">${ico('plus')}<span>Create scratchpad round</span></button>
      </div>
    </form>
  `;
}

function renderRoundRow(r) {
  const meta = STATUS_META[r.status] || { label: r.status, cls: '' };
  const active = r.id === selectedId;
  const picks = r.pick_count ? `<span class="bd-pill bd-pill--ok">${r.pick_count} picked</span>` : '';
  const sec = r.section || 'visual';
  const rk = r.round_kind || 'options';
  const secIcon = sec === 'audio' ? 'wave' : sec === 'visual' ? 'image' : 'spark';
  const kindPill = rk !== 'options' ? `<span class="bd-pill">${esc(KIND_LABELS[rk] || rk)}</span>` : '';
  return `
    <article class="bd-sc-row${active ? ' is-selected' : ''}" data-bd-sc-round="${esc(r.id)}" tabindex="0">
      <div class="bd-sc-row__top">
        <span class="bd-pill ${meta.cls}">${esc(meta.label)}</span>
        <span class="bd-pill bd-sc-sec-pill">${ico(secIcon)}<span>${esc(SECTION_LABELS[sec] || sec)}</span></span>
        ${kindPill}
        ${picks}
        <time>${esc(ago(r.updated_at))}</time>
      </div>
      <div class="bd-sc-row__title">${esc(r.title)}</div>
      <div class="bd-sc-row__meta">
        <span>${r.option_count} option${r.option_count === 1 ? '' : 's'}</span>
        ${r.assignee && r.assignee !== 'unassigned' ? `<b class="bd-agent bd-agent--${esc(r.assignee)}">${esc(r.assignee === 'codex' ? 'Codex' : r.assignee)}</b>` : ''}
        ${r.item_title ? `<span class="bd-sc-row__link">${ico('link')}${esc(r.item_title)}</span>` : ''}
      </div>
    </article>
  `;
}

function renderCombineTray(r) {
  const tracks = getCombineTracks(r.id);
  const optById = new Map((r.options || []).map(o => [o.id, o]));
  const active = [];
  for (const [oid, cfg] of tracks.entries()) {
    const opt = optById.get(oid);
    if (opt && opt.kind === 'audio' && opt.file_url) active.push({ opt, cfg });
    else tracks.delete(oid);
  }
  if (!active.length) return '';
  const isPlaying = combinePlayingRoundId === r.id;
  return `
    <section class="bd-sc-combine" aria-label="Combine audio preview">
      <div class="bd-sc-combine__head">
        <strong>${ico('mixer')}<span>Combine Preview (${active.length} layer${active.length === 1 ? '' : 's'})</span></strong>
        <div class="bd-sc-combine__acts">
          <button class="bd-btn bd-btn--sm${isPlaying ? ' bd-btn--on' : ''}" type="button" data-bd-sc-combine-play="${esc(r.id)}">
            ${ico(isPlaying ? 'stop' : 'play')}<span>${isPlaying ? 'Stop Combined' : 'Play Combined'}</span>
          </button>
          <button class="bd-btn bd-btn--primary bd-btn--sm" type="button" data-bd-sc-incorporate-combine="${esc(r.id)}">
            ${ico('check')}<span>Incorporate as Combination</span>
          </button>
          <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-combine-clear="${esc(r.id)}">Clear</button>
        </div>
      </div>
      <div class="bd-sc-combine__tracks">
        ${active.map(({ opt, cfg }) => `
          <div class="bd-sc-combine__row" data-bd-sc-combine-row="${esc(opt.id)}">
            <span class="bd-sc-combine__name">${esc(opt.label)}</span>
            <label class="bd-sc-combine__ctrl">
              <span>Vol <b data-bd-sc-vol-val="${esc(opt.id)}">${cfg.volume}%</b></span>
              <input type="range" min="0" max="100" step="5" value="${cfg.volume}" data-bd-sc-combine-vol="${esc(opt.id)}" data-bd-sc-rid="${esc(r.id)}">
            </label>
            <label class="bd-sc-combine__ctrl">
              <span>Offset <b data-bd-sc-off-val="${esc(opt.id)}">+${cfg.offsetMs} ms</b></span>
              <input type="range" min="0" max="500" step="10" value="${cfg.offsetMs}" data-bd-sc-combine-off="${esc(opt.id)}" data-bd-sc-rid="${esc(r.id)}">
            </label>
            <button class="bd-btn bd-btn--sm bd-btn--bad" type="button" data-bd-sc-combine-remove="${esc(opt.id)}" data-bd-sc-rid="${esc(r.id)}" title="Remove from layer">×</button>
          </div>
        `).join('')}
      </div>
    </section>
  `;
}

function renderComparePanel(r) {
  if (!compareState || compareState.roundId !== r.id) return '';
  const images = (r.options || []).filter(o => o.kind === 'image' && o.file_url);
  if (images.length < 2) return '';
  const left = images.find(o => o.id === compareState.leftId) || images[0];
  const right = images.find(o => o.id === compareState.rightId) || images[images.length - 1];
  const optsHtml = selId => images.map((img, i) =>
    `<option value="${esc(img.id)}"${img.id === selId ? ' selected' : ''}>${i + 1}. ${esc(img.label)}</option>`
  ).join('');
  return `
    <section class="bd-sc-compare" aria-label="Side-by-side image compare">
      <div class="bd-sc-compare__bar">
        <strong>Compare Side-by-Side</strong>
        <div class="bd-sc-compare__ctrls">
          <select class="bd-select" data-bd-sc-cmp-side="left" aria-label="Left image">${optsHtml(left.id)}</select>
          <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-cmp-swap title="Swap left and right">⇄</button>
          <select class="bd-select" data-bd-sc-cmp-side="right" aria-label="Right image">${optsHtml(right.id)}</select>
          <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-compare-toggle="${esc(r.id)}">${ico('x')}<span>Close</span></button>
        </div>
      </div>
      <div class="bd-sc-compare__grid">
        <figure class="bd-sc-compare__pane">
          <button class="bd-sc-imgbtn" type="button" data-bd-sc-zoom="${esc(left.id)}">
            <img class="bd-sc-img" src="${esc(left.file_url)}" alt="${esc(left.label)}">
          </button>
          <figcaption><strong>${esc(left.label)}</strong>${left.meta?.step_label ? ` <span class="bd-pill">${esc(left.meta.step_label)}</span>` : ''}${left.notes ? `<span>${esc(left.notes)}</span>` : ''}</figcaption>
        </figure>
        <figure class="bd-sc-compare__pane">
          <button class="bd-sc-imgbtn" type="button" data-bd-sc-zoom="${esc(right.id)}">
            <img class="bd-sc-img" src="${esc(right.file_url)}" alt="${esc(right.label)}">
          </button>
          <figcaption><strong>${esc(right.label)}</strong>${right.meta?.step_label ? ` <span class="bd-pill">${esc(right.meta.step_label)}</span>` : ''}${right.notes ? `<span>${esc(right.notes)}</span>` : ''}</figcaption>
        </figure>
      </div>
    </section>
  `;
}

function renderRoundDetail(r) {
  const meta = STATUS_META[r.status] || { label: r.status, cls: '' };
  const md = host?.renderMarkdown || (s => `<p>${esc(s)}</p>`);
  const fb = roundFeedbackDrafts.has(r.id) ? roundFeedbackDrafts.get(r.id) : (r.feedback || '');
  const opts = r.options || [];
  const sec = r.section || 'visual';
  const rk = r.round_kind || 'options';
  const audioOpts = opts.filter(o => o.kind === 'audio');
  const imageOpts = opts.filter(o => o.kind === 'image' && o.file_url);
  const isAudioRound = sec === 'audio' || (sec === 'mixed' && audioOpts.length > 0);
  const isCompareOpen = compareState?.roundId === r.id;

  const dropHint = rk === 'reference'
    ? 'Drop or paste (Ctrl+V) reference images here, click <strong>Add option</strong>, or upload via <code>board scratch add-option</code>.'
    : isAudioRound
      ? `Drop audio files here, click <strong>Add option</strong>, or upload a batch via <code>board scratch upload-batch ${esc(r.id)} manifest.json</code>.`
      : `No options uploaded yet. Drop images, audio, or video files here (or paste an image with Ctrl+V), click <strong>Add option</strong>, or use <code>board scratch add-option ${esc(r.id)}</code>.`;

  return `
    <header class="bd-sc-head">
      <div class="bd-sc-head__main">
        <div class="bd-sc-head__badges">
          <span class="bd-pill ${meta.cls}">${esc(meta.label)}</span>
          <span class="bd-pill bd-sc-sec-pill">${ico(sec === 'audio' ? 'wave' : sec === 'visual' ? 'image' : 'spark')}<span>${esc(SECTION_LABELS[sec] || sec)}</span></span>
          <span class="bd-pill">${esc(KIND_LABELS[rk] || rk)}</span>
          <span class="bd-card__id">${esc(r.id)}</span>
          ${r.item_id ? `<button class="bd-btn bd-btn--sm" type="button" data-bd-sc-open-card="${esc(r.item_id)}">${ico('link')}<span>${esc(r.item_title || r.item_id)}</span></button>` : ''}
        </div>
        <h2 class="bd-title-static">${esc(r.title)}</h2>
      </div>
      <div class="bd-sc-head__acts">
        ${imageOpts.length >= 2 ? `<button class="bd-btn bd-btn--sm${isCompareOpen ? ' bd-btn--on' : ''}" type="button" data-bd-sc-compare-toggle="${esc(r.id)}">${ico('expand')}<span>Compare Side-by-Side</span></button>` : ''}
        <select class="bd-select" data-bd-sc-assignee="${esc(r.id)}" aria-label="Assignee">
          <option value="unassigned"${r.assignee === 'unassigned' ? ' selected' : ''}>Unassigned</option>
          <option value="claude"${r.assignee === 'claude' ? ' selected' : ''}>Claude</option>
          <option value="gemini"${r.assignee === 'gemini' ? ' selected' : ''}>Gemini</option>
          <option value="codex"${r.assignee === 'codex' ? ' selected' : ''}>Codex</option>
          <option value="mike"${r.assignee === 'mike' ? ' selected' : ''}>Mike</option>
        </select>
        <button class="bd-btn bd-btn--sm${addOptOpen ? ' bd-btn--on' : ''}" type="button" data-bd-sc-addopt-toggle>
          ${ico('upload')}<span>Add option</span>
        </button>
        <button class="bd-btn bd-btn--sm bd-btn--bad${delRoundArmed === r.id ? ' is-armed' : ''}" type="button" data-bd-sc-del-round="${esc(r.id)}">
          ${delRoundArmed === r.id ? 'Confirm delete' : 'Delete'}
        </button>
      </div>
    </header>

    ${r.prompt ? `<div class="bd-sc-prompt">${md(r.prompt)}</div>` : ''}

    ${isAudioRound && audioOpts.length ? `
      <div class="bd-sc-audio-bar">
        <span class="bd-stat">Keys: <code>1</code>–<code>9</code> play · <code>Space</code> stop · <code>L</code> loop</span>
        <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-stop-all>${ico('stop')}<span>Stop all</span></button>
      </div>
    ` : ''}

    ${addOptOpen ? renderAddOptionForm(r) : ''}

    ${renderComparePanel(r)}
    ${renderCombineTray(r)}

    <div class="bd-sc-dropzone" data-bd-sc-dropzone="${esc(r.id)}">
      ${!opts.length
        ? `<div class="bd-sc-empty-opts"><p>${dropHint}</p></div>`
        : `<div class="bd-sc-grid${rk === 'progress' ? ' bd-sc-grid--progress' : ''}">${opts.map((o, idx) => renderOptionCard(o, idx, r)).join('')}</div>`}
      ${uploading ? '<div class="bd-sc-uploading">Uploading option…</div>' : ''}
    </div>

    <section class="bd-sc-decide">
      <label class="bd-prop">
        <span>Overall feedback or mix-and-match decision</span>
        <textarea class="bd-textarea" rows="2" data-bd-sc-round-fb="${esc(r.id)}" placeholder="e.g. Layer Option 1 (100%) + Option 3 (70%), or use all 4 picked groans as a random pool…">${esc(fb)}</textarea>
      </label>
      <div class="bd-sc-decide__foot">
        ${r.item_id ? `<label class="bd-sc-chk">
          <input type="checkbox" data-bd-sc-post-card${postToCard ? ' checked' : ''}>
          <span>Post summary to <strong>${esc(r.item_title || r.item_id)}</strong> comments</span>
        </label>` : '<span></span>'}
        <div class="bd-sc-decide__btns">
          ${r.status === 'request' ? `<button class="bd-btn bd-btn--sm" type="button" data-bd-sc-set-status="review" data-bd-sc-id="${esc(r.id)}">Mark ready for review</button>` : ''}
          ${r.status === 'decided' || r.status === 'archived' ? `<button class="bd-btn bd-btn--sm" type="button" data-bd-sc-set-status="review" data-bd-sc-id="${esc(r.id)}">${r.status === 'archived' ? 'Restore' : 'Reopen'}</button>` : ''}
          ${r.status !== 'archived' ? `<button class="bd-btn bd-btn--sm" type="button" data-bd-sc-set-status="archived" data-bd-sc-id="${esc(r.id)}">Archive</button>` : ''}
          <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-incorporate="revisions" data-bd-sc-id="${esc(r.id)}">Ask for more options</button>
          ${r.pick_count >= 2 ? `<button class="bd-btn bd-btn--sm bd-btn--on" type="button" data-bd-sc-incorporate="decided" data-bd-sc-pick-mode="multi" data-bd-sc-id="${esc(r.id)}">${ico('shuffle')}<span>Pick Pool (${r.pick_count})</span></button>` : ''}
          <button class="bd-btn bd-btn--primary bd-btn--sm" type="button" data-bd-sc-incorporate="decided" data-bd-sc-pick-mode="${r.pick_count > 1 ? 'multi' : 'single'}" data-bd-sc-id="${esc(r.id)}">${ico('check')}<span>Approve picks${r.pick_count ? ` (${r.pick_count})` : ''}</span></button>
        </div>
      </div>
    </section>
  `;
}

function renderAddOptionForm(r) {
  return `
    <form class="bd-sc-addopt" data-bd-sc-addopt-form="${esc(r.id)}">
      <div class="bd-sc-addopt__grid">
        <label class="bd-prop">
          <span>Option label</span>
          <input class="bd-input" name="label" placeholder="e.g. Option 1 — Wet heavy splat" maxlength="160">
        </label>
        <label class="bd-prop">
          <span>Media file (audio, image, video, or leave empty for text)</span>
          <input class="bd-input" type="file" name="file" accept="audio/*,image/*,video/*,.wav,.ogg,.flac,.mp3,.png,.jpg,.webp,.mp4,.webm">
        </label>
        <label class="bd-prop bd-sc-new__wide">
          <span>Notes / source attribution (optional)</span>
          <input class="bd-input" name="notes" placeholder="e.g. TangoFlux · splat-heavy · seed 412">
        </label>
      </div>
      <div class="bd-sc-new__foot">
        <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-addopt-toggle>Cancel</button>
        <button class="bd-btn bd-btn--primary bd-btn--sm" type="submit" ${uploading ? 'disabled' : ''}>${ico('upload')}<span>${uploading ? 'Uploading…' : 'Add option'}</span></button>
      </div>
    </form>
  `;
}

function renderMetaChip(meta) {
  if (!meta || typeof meta !== 'object') return '';
  const keys = Object.keys(meta);
  if (!keys.length) return '';
  const summaryParts = [];
  if (meta.engine) summaryParts.push(String(meta.engine));
  if (meta.preset) summaryParts.push(String(meta.preset));
  if (meta.seed !== undefined && meta.seed !== '') summaryParts.push(`seed ${meta.seed}`);
  if (meta.step_label) summaryParts.push(String(meta.step_label));
  if (meta.before_after) summaryParts.push(String(meta.before_after));
  const summary = summaryParts.length ? summaryParts.join(' · ') : 'Metadata';

  const rows = [];
  if (meta.prompt) rows.push(`<div><b>Prompt:</b> ${esc(String(meta.prompt))}</div>`);
  const tech = [];
  if (meta.duration_s) tech.push(`${meta.duration_s}s`);
  if (meta.sample_rate) tech.push(`${Math.round(Number(meta.sample_rate) / 1000)} kHz`);
  if (meta.channels) tech.push(String(meta.channels));
  if (meta.steps) tech.push(`${meta.steps} steps`);
  if (meta.loop === true) tech.push('loop');
  if (tech.length) rows.push(`<div><b>Format:</b> ${esc(tech.join(' · '))}</div>`);
  for (const [k, v] of Object.entries(meta)) {
    if (['engine', 'preset', 'seed', 'prompt', 'duration_s', 'sample_rate', 'channels', 'steps', 'loop', 'step_label', 'before_after'].includes(k)) continue;
    rows.push(`<div><b>${esc(k)}:</b> ${esc(typeof v === 'object' ? JSON.stringify(v) : String(v))}</div>`);
  }
  return `
    <details class="bd-sc-meta">
      <summary>${esc(summary)}</summary>
      ${rows.length ? `<div class="bd-sc-meta__body">${rows.join('')}</div>` : ''}
    </details>
  `;
}

function renderOptionCard(o, idx, r) {
  const num = idx + 1;
  const v = o.verdict || 'none';
  const noteVal = optNoteDrafts.has(o.id) ? optNoteDrafts.get(o.id) : (o.feedback || '');
  const isLoop = defaultLoopFor(o);
  const kindIcon = o.kind === 'audio' ? 'wave' : o.kind === 'image' ? 'image' : o.kind === 'video' ? 'film' : o.kind === 'file' ? 'file' : 'note';
  const inCombine = getCombineTracks(r.id).has(o.id);
  const durText = o.meta?.duration_s ? fmtDuration(Number(o.meta.duration_s)) : (waveformPeaks.get(o.file_url)?.duration ? fmtDuration(waveformPeaks.get(o.file_url).duration) : '');

  let mediaHtml = '';
  if (o.kind === 'audio' && o.file_url) {
    mediaHtml = `
      <div class="bd-sc-audio" data-bd-sc-audio-wrap="${esc(o.id)}">
        <canvas class="bd-sc-wave" data-bd-sc-wave="${esc(o.id)}" data-bd-sc-wave-url="${esc(o.file_url)}" height="36" title="Click to seek"></canvas>
        <div class="bd-sc-audio__bar">
          <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-play="${esc(o.id)}" title="Play / Pause (Key ${num <= 9 ? num : ''})">${ico('play')}<span>Play</span></button>
          <button class="bd-btn bd-btn--sm${isLoop ? ' bd-btn--on' : ''}" type="button" data-bd-sc-loop="${esc(o.id)}" aria-pressed="${isLoop}" title="Loop playback (Key L)">${ico('repeat')}<span>Loop</span></button>
          <button class="bd-btn bd-btn--sm${inCombine ? ' bd-btn--on' : ''}" type="button" data-bd-sc-combine-toggle="${esc(o.id)}" data-bd-sc-rid="${esc(r.id)}" aria-pressed="${inCombine}" title="Add to Combine Preview">${ico('mixer')}<span>Layer</span></button>
          <span class="bd-sc-dur" data-bd-sc-dur="${esc(o.id)}">${esc(durText)}</span>
          <a class="bd-btn bd-btn--sm" href="${esc(o.file_url)}?download=1" download="${esc(o.file_name)}" title="Download">${ico('download')}</a>
        </div>
        <audio class="bd-sc-audio__el" controls preload="metadata"${isLoop ? ' loop' : ''} data-bd-sc-media="${esc(o.id)}" src="${esc(o.file_url)}"></audio>
      </div>
    `;
  } else if (o.kind === 'image' && o.file_url) {
    mediaHtml = `
      <button class="bd-sc-imgbtn" type="button" data-bd-sc-zoom="${esc(o.id)}" title="Click to zoom &amp; compare">
        <img class="bd-sc-img" src="${esc(o.file_url)}" alt="${esc(o.label)}" loading="lazy">
        <span class="bd-sc-imgbtn__hint">${ico('expand')}</span>
      </button>
    `;
  } else if (o.kind === 'video' && o.file_url) {
    mediaHtml = `
      <div class="bd-sc-video">
        <video class="bd-sc-video__el" controls playsinline preload="metadata"${isLoop ? ' loop' : ''} data-bd-sc-media="${esc(o.id)}" src="${esc(o.file_url)}"></video>
        <div class="bd-sc-audio__bar">
          <button class="bd-btn bd-btn--sm${isLoop ? ' bd-btn--on' : ''}" type="button" data-bd-sc-loop="${esc(o.id)}" aria-pressed="${isLoop}">${ico('repeat')}<span>Loop</span></button>
          <a class="bd-btn bd-btn--sm" href="${esc(o.file_url)}?download=1" download="${esc(o.file_name)}">${ico('download')}<span>Download</span></a>
        </div>
      </div>
    `;
  } else if (o.kind === 'file' && o.file_url) {
    mediaHtml = `
      <div class="bd-sc-file">
        <a class="bd-btn bd-btn--sm" href="${esc(o.file_url)}?download=1" download="${esc(o.file_name)}">${ico('download')}<span>${esc(o.file_name)}</span></a>
      </div>
    `;
  }

  return `
    <article class="bd-sc-opt is-v-${esc(v)}${inCombine ? ' is-in-combine' : ''}" data-bd-sc-opt="${esc(o.id)}">
      <header class="bd-sc-opt__head">
        <span class="bd-sc-opt__letter">${num}</span>
        <div class="bd-sc-opt__titles">
          <div class="bd-sc-opt__label">${ico(kindIcon)}<span>${esc(o.label)}</span></div>
          <div class="bd-sc-opt__sub">
            ${r.round_kind === 'progress' ? `<span>${esc(ago(o.created_at))}</span>` : ''}
            ${o.file_name ? `<span>${esc(o.file_name)}</span>` : ''}
            ${o.size_bytes ? `<span>${esc(fmtBytes(o.size_bytes))}</span>` : ''}
            <span>by ${esc(o.added_by)}</span>
          </div>
        </div>
        <button class="bd-btn bd-btn--sm bd-btn--bad" type="button" data-bd-sc-del-opt="${esc(o.id)}" title="Remove option">×</button>
      </header>
      ${renderMetaChip(o.meta)}
      ${mediaHtml}
      ${o.notes ? `<div class="bd-sc-opt__notes">${(host?.renderMarkdown || (s => `<p>${esc(s)}</p>`))(o.notes)}</div>` : ''}
      <div class="bd-sc-opt__verdict" role="group" aria-label="Verdict for ${esc(o.label)}">
        <button class="bd-btn bd-btn--sm bd-sc-v bd-sc-v--pick${v === 'pick' ? ' is-on' : ''}" type="button" data-bd-sc-verdict="pick" data-bd-sc-oid="${esc(o.id)}" aria-pressed="${v === 'pick'}">${ico('check')}<span>Pick</span></button>
        <button class="bd-btn bd-btn--sm bd-sc-v bd-sc-v--maybe${v === 'maybe' ? ' is-on' : ''}" type="button" data-bd-sc-verdict="maybe" data-bd-sc-oid="${esc(o.id)}" aria-pressed="${v === 'maybe'}"><span>Maybe</span></button>
        <button class="bd-btn bd-btn--sm bd-sc-v bd-sc-v--reject${v === 'reject' ? ' is-on' : ''}" type="button" data-bd-sc-verdict="reject" data-bd-sc-oid="${esc(o.id)}" aria-pressed="${v === 'reject'}">${ico('x')}<span>Reject</span></button>
      </div>
      <input class="bd-input bd-sc-opt__fb" type="text" data-bd-sc-opt-fb="${esc(o.id)}" value="${esc(noteVal)}" placeholder="Note on this option…">
    </article>
  `;
}

// ---- Image lightbox for rapid A/B visual comparison ----

export function renderLightbox() {
  const bg = $('#bd-lightbox-bg', host?.root);
  if (!bg) return;
  const r = selectedId ? findRound(selectedId) : null;
  const images = (r?.options || []).filter(o => o.kind === 'image' && o.file_url);
  const idx = images.findIndex(o => o.id === lightboxOptId);
  if (idx < 0) {
    lightboxOptId = null;
    bg.hidden = true;
    bg.innerHTML = '';
    return;
  }
  const o = images[idx];
  const v = o.verdict || 'none';
  bg.hidden = false;
  bg.innerHTML = `
    <div class="bd-lightbox" role="dialog" aria-label="${esc(o.label)}">
      <header class="bd-modal__head">
        <div class="bd-drawer__head-l">
          <strong>${esc(o.label)}</strong>
          <span class="bd-stat">${idx + 1} of ${images.length}</span>
        </div>
        <div class="bd-drawer__head-r">
          <button class="bd-btn bd-btn--sm bd-sc-v bd-sc-v--pick${v === 'pick' ? ' is-on' : ''}" type="button" data-bd-sc-verdict="pick" data-bd-sc-oid="${esc(o.id)}">${ico('check')}<span>Pick</span></button>
          <button class="bd-btn bd-btn--sm bd-sc-v bd-sc-v--maybe${v === 'maybe' ? ' is-on' : ''}" type="button" data-bd-sc-verdict="maybe" data-bd-sc-oid="${esc(o.id)}"><span>Maybe</span></button>
          <button class="bd-btn bd-btn--sm bd-sc-v bd-sc-v--reject${v === 'reject' ? ' is-on' : ''}" type="button" data-bd-sc-verdict="reject" data-bd-sc-oid="${esc(o.id)}">${ico('x')}<span>Reject</span></button>
          ${images.length > 1 ? `
            <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-lb-step="-1" title="Previous (Left arrow)">${ico('prev')}</button>
            <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-lb-step="1" title="Next (Right arrow)">${ico('next')}</button>` : ''}
          <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-lb-close>${ico('x')}<span>Close</span></button>
        </div>
      </header>
      <div class="bd-lightbox__stage">
        <img src="${esc(o.file_url)}" alt="${esc(o.label)}">
      </div>
      ${o.notes ? `<div class="bd-lightbox__foot">${esc(o.notes)}</div>` : ''}
    </div>
  `;
}

export function stepLightbox(delta) {
  const r = selectedId ? findRound(selectedId) : null;
  const images = (r?.options || []).filter(o => o.kind === 'image' && o.file_url);
  if (images.length < 2) return;
  const idx = images.findIndex(o => o.id === lightboxOptId);
  if (idx < 0) return;
  lightboxOptId = images[(idx + delta + images.length) % images.length].id;
  renderLightbox();
}

// ---- Audio A/B coordination & keyboard shortcuts ----

function pauseOtherMedia(exceptEl) {
  if (!host?.root) return;
  host.root.querySelectorAll('audio[data-bd-sc-media], video[data-bd-sc-media]').forEach(el => {
    if (el !== exceptEl && !el.paused) el.pause();
  });
}

function syncAudioUi(mediaEl) {
  const oid = mediaEl?.dataset?.bdScMedia;
  if (!oid || !host?.root) return;
  const playing = !mediaEl.paused && !mediaEl.ended;
  if (playing) lastPlayedAudioId = oid;
  const card = host.root.querySelector(`[data-bd-sc-opt="${CSS.escape(oid)}"]`);
  card?.classList.toggle('is-playing', playing);
  const btn = host.root.querySelector(`[data-bd-sc-play="${CSS.escape(oid)}"]`);
  if (btn) {
    btn.classList.toggle('bd-btn--on', playing);
    btn.innerHTML = `${ico(playing ? 'pause' : 'play')}<span>${playing ? 'Pause' : 'Play'}</span>`;
  }
}

export function handleKeydown(e) {
  if (!host?.isScratchActive?.() || isTypingInScratch() || hasLightbox()) return false;
  if (e.ctrlKey || e.metaKey || e.altKey) return false;
  const r = selectedId ? findRound(selectedId) : null;
  if (!r) return false;
  const audioOpts = (r.options || []).filter(o => o.kind === 'audio' && o.file_url);
  if (!audioOpts.length) return false;

  if (e.key >= '1' && e.key <= '9') {
    const idx = Number(e.key) - 1;
    const opt = r.options[idx];
    if (!opt || opt.kind !== 'audio') return false;
    const audio = host.root.querySelector(`audio[data-bd-sc-media="${CSS.escape(opt.id)}"]`);
    if (!audio) return false;
    e.preventDefault();
    stopCombined();
    pauseOtherMedia(audio);
    audio.currentTime = 0;
    audio.play().catch(() => toast('Could not play audio'));
    return true;
  }
  if (e.key === ' ') {
    e.preventDefault();
    stopAllAudio();
    return true;
  }
  if (e.key === 'l' || e.key === 'L') {
    const targetId = (lastPlayedAudioId && audioOpts.some(o => o.id === lastPlayedAudioId))
      ? lastPlayedAudioId
      : audioOpts[0].id;
    const btn = host.root.querySelector(`[data-bd-sc-loop="${CSS.escape(targetId)}"]`);
    if (btn) {
      e.preventDefault();
      btn.click();
      return true;
    }
  }
  return false;
}

// ---- Upload helper (raw streaming POST, matches PADD) ----

async function uploadFile(roundId, file, { label = '', notes = '', metaJson = '' } = {}) {
  const headers = {
    'X-Hub': '1',
    'X-Filename': encodeURIComponent(file.name || 'upload.bin'),
    'X-Label': encodeURIComponent(label),
    'X-Notes': encodeURIComponent(notes),
    'X-Author': 'mike',
    'Content-Type': file.type || 'application/octet-stream',
  };
  if (metaJson) headers['X-Meta-Json'] = encodeURIComponent(metaJson);
  const res = await fetch(`${API}/${encodeURIComponent(roundId)}/options/upload`, {
    method: 'POST',
    credentials: 'same-origin',
    headers,
    body: file,
  });
  if (res.status === 403) { location.reload(); throw new Error('Forbidden'); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `Upload failed (${res.status})`);
  return data;
}

// ---- Event bindings (delegated from #view-unreal) ----

export function bindEvents(root) {
  // Capture play/pause/ended/timeupdate on audio & video elements (media events do not bubble)
  root.addEventListener('play', e => {
    if (e.target.matches?.('[data-bd-sc-media]')) {
      stopCombined();
      pauseOtherMedia(e.target);
      syncAudioUi(e.target);
    }
  }, true);
  root.addEventListener('pause', e => {
    if (e.target.matches?.('[data-bd-sc-media]')) syncAudioUi(e.target);
  }, true);
  root.addEventListener('ended', e => {
    if (e.target.matches?.('[data-bd-sc-media]')) syncAudioUi(e.target);
  }, true);
  root.addEventListener('timeupdate', e => {
    if (e.target.matches?.('audio[data-bd-sc-media]')) {
      const oid = e.target.dataset.bdScMedia;
      const canvas = root.querySelector(`canvas[data-bd-sc-wave="${CSS.escape(oid)}"]`);
      if (canvas && e.target.duration) {
        drawWaveform(canvas, canvas.dataset.bdScWaveUrl, e.target.currentTime / e.target.duration);
      }
    }
  }, true);

  root.addEventListener('click', async e => {
    // Section tabs: All | Audio | Visual
    const secTab = e.target.closest('[data-bd-sc-section]');
    if (secTab) {
      sectionFilter = secTab.dataset.bdScSection;
      const list = filteredRounds();
      if (!list.some(r => r.id === selectedId)) {
        stopCombined();
        selectedId = list[0]?.id || null;
      }
      host?.onChange?.();
      return;
    }

    // Visual kind sub-filters
    const vkind = e.target.closest('[data-bd-sc-vkind]');
    if (vkind) {
      visualKindFilter = vkind.dataset.bdScVkind;
      const list = filteredRounds();
      if (!list.some(r => r.id === selectedId)) selectedId = list[0]?.id || null;
      host?.onChange?.();
      return;
    }

    const flt = e.target.closest('[data-bd-sc-filter]');
    if (flt) {
      statusFilter = flt.dataset.bdScFilter;
      const list = filteredRounds();
      if (!list.some(r => r.id === selectedId)) selectedId = list[0]?.id || null;
      host?.onChange?.();
      return;
    }

    if (e.target.closest('[data-bd-sc-new-toggle]')) {
      newFormOpen = !newFormOpen;
      if (!newFormOpen) newFormCardId = '';
      host?.onChange?.();
      return;
    }

    if (e.target.closest('[data-bd-sc-addopt-toggle]')) {
      addOptOpen = !addOptOpen;
      host?.onChange?.();
      return;
    }

    const row = e.target.closest('[data-bd-sc-round]');
    if (row) {
      openRound(row.dataset.bdScRound);
      return;
    }

    const openCardBtn = e.target.closest('[data-bd-sc-open-card]');
    if (openCardBtn) {
      host?.openCard?.(openCardBtn.dataset.bdScOpenCard);
      return;
    }

    if (e.target.closest('[data-bd-sc-stop-all]')) {
      stopAllAudio();
      return;
    }

    // Click waveform canvas to seek & play
    const waveCanvas = e.target.closest('canvas[data-bd-sc-wave]');
    if (waveCanvas) {
      const oid = waveCanvas.dataset.bdScWave;
      const audio = root.querySelector(`audio[data-bd-sc-media="${CSS.escape(oid)}"]`);
      if (audio) {
        const rect = waveCanvas.getBoundingClientRect();
        const frac = Math.max(0, Math.min(1, (e.clientX - rect.left) / Math.max(1, rect.width)));
        if (Number.isFinite(audio.duration) && audio.duration > 0) {
          audio.currentTime = frac * audio.duration;
        }
        stopCombined();
        pauseOtherMedia(audio);
        audio.play().catch(() => {});
      }
      return;
    }

    const playBtn = e.target.closest('[data-bd-sc-play]');
    if (playBtn) {
      const oid = playBtn.dataset.bdScPlay;
      const audio = root.querySelector(`audio[data-bd-sc-media="${CSS.escape(oid)}"]`);
      if (!audio) return;
      if (audio.paused) {
        stopCombined();
        pauseOtherMedia(audio);
        audio.play().catch(() => toast('Could not play audio'));
      } else {
        audio.pause();
      }
      return;
    }

    const loopBtn = e.target.closest('[data-bd-sc-loop]');
    if (loopBtn) {
      const oid = loopBtn.dataset.bdScLoop;
      const media = root.querySelector(`[data-bd-sc-media="${CSS.escape(oid)}"]`);
      const next = !(media ? media.loop : loopPrefs.get(oid));
      loopPrefs.set(oid, next);
      if (media) media.loop = next;
      loopBtn.classList.toggle('bd-btn--on', next);
      loopBtn.setAttribute('aria-pressed', String(next));
      return;
    }

    // Combine preview tray controls
    const combRemove = e.target.closest('[data-bd-sc-combine-remove]');
    if (combRemove) {
      const oid = combRemove.dataset.bdScCombineRemove;
      const rid = combRemove.dataset.bdScRid || selectedId;
      if (rid) getCombineTracks(rid).delete(oid);
      stopCombined();
      host?.onChange?.();
      return;
    }

    const combToggle = e.target.closest('[data-bd-sc-combine-toggle]');
    if (combToggle) {
      const oid = combToggle.dataset.bdScCombineToggle;
      const rid = combToggle.dataset.bdScRid || selectedId;
      if (!rid) return;
      const tracks = getCombineTracks(rid);
      if (tracks.has(oid)) tracks.delete(oid);
      else tracks.set(oid, { volume: 100, offsetMs: 0 });
      stopCombined();
      host?.onChange?.();
      return;
    }

    const combPlay = e.target.closest('[data-bd-sc-combine-play]');
    if (combPlay) {
      playCombined(combPlay.dataset.bdScCombinePlay);
      return;
    }

    const combClear = e.target.closest('[data-bd-sc-combine-clear]');
    if (combClear) {
      const rid = combClear.dataset.bdScCombineClear;
      combineMap.delete(rid);
      stopCombined();
      host?.onChange?.();
      return;
    }

    const combInc = e.target.closest('[data-bd-sc-incorporate-combine]');
    if (combInc) {
      const rid = combInc.dataset.bdScIncorporateCombine;
      const tracks = getCombineTracks(rid);
      if (!tracks.size) { toast('Add audio clips to Combine Preview first'); return; }
      const mix_plan = [...tracks.entries()].map(([option_id, cfg]) => ({
        option_id,
        volume: cfg.volume ?? 100,
        offset_ms: cfg.offsetMs ?? 0,
      }));
      const fb = roundFeedbackDrafts.has(rid) ? roundFeedbackDrafts.get(rid) : (findRound(rid)?.feedback || '');
      try {
        const res = await api.post(`${API}/${encodeURIComponent(rid)}/incorporate`, {
          status: 'decided',
          pick_mode: 'combine',
          mix_plan,
          feedback: fb,
          post_to_card: postToCard,
        });
        roundFeedbackDrafts.delete(rid);
        mergeRound(res.round);
        host?.onChange?.({ reloadBoard: Boolean(res.comment) });
        toast(res.comment ? 'Combination saved and posted to card' : 'Combination saved');
      } catch (err) { toast(err.message || 'Could not save combination'); }
      return;
    }

    // Side-by-side image compare controls
    const cmpToggle = e.target.closest('[data-bd-sc-compare-toggle]');
    if (cmpToggle) {
      const rid = cmpToggle.dataset.bdScCompareToggle;
      if (compareState?.roundId === rid) {
        compareState = null;
      } else {
        const r = findRound(rid);
        const imgs = (r?.options || []).filter(o => o.kind === 'image' && o.file_url);
        if (imgs.length >= 2) {
          compareState = { roundId: rid, leftId: imgs[0].id, rightId: imgs[imgs.length - 1].id };
        }
      }
      host?.onChange?.();
      return;
    }

    if (e.target.closest('[data-bd-sc-cmp-swap]') && compareState) {
      const tmp = compareState.leftId;
      compareState.leftId = compareState.rightId;
      compareState.rightId = tmp;
      host?.onChange?.();
      return;
    }

    const zoomBtn = e.target.closest('[data-bd-sc-zoom]');
    if (zoomBtn) {
      lightboxOptId = zoomBtn.dataset.bdScZoom;
      renderLightbox();
      return;
    }

    if (e.target.closest('[data-bd-sc-lb-close]') || e.target.id === 'bd-lightbox-bg') {
      closeLightbox();
      return;
    }

    const stepBtn = e.target.closest('[data-bd-sc-lb-step]');
    if (stepBtn) {
      stepLightbox(Number(stepBtn.dataset.bdScLbStep));
      return;
    }

    const vBtn = e.target.closest('[data-bd-sc-verdict]');
    if (vBtn) {
      const oid = vBtn.dataset.bdScOid;
      const wanted = vBtn.dataset.bdScVerdict;
      const r = findRound(selectedId);
      const cur = r?.options?.find(o => o.id === oid)?.verdict || 'none';
      const next = cur === wanted ? 'none' : wanted;
      try {
        const res = await api.patch(`${API}/options/${encodeURIComponent(oid)}`, { verdict: next });
        mergeRound(res.round);
        host?.onChange?.();
        if (lightboxOptId) renderLightbox();
      } catch (err) { toast(err.message || 'Could not update verdict'); }
      return;
    }

    const delOpt = e.target.closest('[data-bd-sc-del-opt]');
    if (delOpt) {
      try {
        const res = await api.del(`${API}/options/${encodeURIComponent(delOpt.dataset.bdScDelOpt)}`);
        mergeRound(res.round);
        host?.onChange?.();
      } catch (err) { toast(err.message || 'Could not remove option'); }
      return;
    }

    const delRound = e.target.closest('[data-bd-sc-del-round]');
    if (delRound) {
      const rid = delRound.dataset.bdScDelRound;
      if (delRoundArmed !== rid) {
        delRoundArmed = rid;
        clearTimeout(delRoundTimer);
        delRoundTimer = setTimeout(() => { delRoundArmed = null; host?.onChange?.(); }, 3500);
        host?.onChange?.();
        return;
      }
      clearTimeout(delRoundTimer);
      delRoundArmed = null;
      stopCombined();
      try {
        await api.del(`${API}/${encodeURIComponent(rid)}`);
        selectedId = null;
        await load({ quiet: true });
        toast('Scratchpad round deleted');
      } catch (err) { toast(err.message || 'Could not delete round'); }
      return;
    }

    const setSt = e.target.closest('[data-bd-sc-set-status]');
    if (setSt) {
      const rid = setSt.dataset.bdScId;
      const nextStatus = setSt.dataset.bdScSetStatus;
      try {
        const res = await api.patch(`${API}/${encodeURIComponent(rid)}`, { status: nextStatus });
        mergeRound(res.round);
        if (nextStatus === 'archived' && statusFilter !== 'archived') {
          const nextVis = filteredRounds()[0];
          selectedId = nextVis ? nextVis.id : null;
        }
        host?.onChange?.({ reloadBoard: true });
        if (nextStatus === 'archived') toast('Moved to Scratchpad Archive');
        else if (nextStatus === 'review') toast('Restored to Ready for Mike');
      } catch (err) { toast(err.message || 'Could not update status'); }
      return;
    }

    const incBtn = e.target.closest('[data-bd-sc-incorporate]');
    if (incBtn) {
      const rid = incBtn.dataset.bdScId;
      const status = incBtn.dataset.bdScIncorporate;
      const pickMode = incBtn.dataset.bdScPickMode || undefined;
      const fb = roundFeedbackDrafts.has(rid) ? roundFeedbackDrafts.get(rid) : (findRound(rid)?.feedback || '');
      try {
        const payload = { status, feedback: fb, post_to_card: postToCard };
        if (pickMode) payload.pick_mode = pickMode;
        const res = await api.post(`${API}/${encodeURIComponent(rid)}/incorporate`, payload);
        roundFeedbackDrafts.delete(rid);
        mergeRound(res.round);
        host?.onChange?.({ reloadBoard: Boolean(res.comment) });
        toast(res.comment ? 'Decision saved and posted to card' : (status === 'decided' ? 'Picks approved' : 'Asked for more options'));
      } catch (err) { toast(err.message || 'Could not save decision'); }
      return;
    }
  });

  root.addEventListener('input', e => {
    if (e.target.id === 'bd-search' && host?.isScratchActive?.()) {
      searchQuery = e.target.value;
      host?.onChange?.();
      return;
    }
    if (e.target.matches('[data-bd-sc-combine-vol]')) {
      const oid = e.target.dataset.bdScCombineVol;
      const rid = e.target.dataset.bdScRid;
      const val = Number(e.target.value);
      const tracks = getCombineTracks(rid);
      if (tracks.has(oid)) tracks.get(oid).volume = val;
      const lbl = root.querySelector(`[data-bd-sc-vol-val="${CSS.escape(oid)}"]`);
      if (lbl) lbl.textContent = `${val}%`;
      return;
    }
    if (e.target.matches('[data-bd-sc-combine-off]')) {
      const oid = e.target.dataset.bdScCombineOff;
      const rid = e.target.dataset.bdScRid;
      const val = Number(e.target.value);
      const tracks = getCombineTracks(rid);
      if (tracks.has(oid)) tracks.get(oid).offsetMs = val;
      const lbl = root.querySelector(`[data-bd-sc-off-val="${CSS.escape(oid)}"]`);
      if (lbl) lbl.textContent = `+${val} ms`;
      return;
    }
    if (e.target.matches('[data-bd-sc-round-fb]')) {
      roundFeedbackDrafts.set(e.target.dataset.bdScRoundFb, e.target.value);
      return;
    }
    if (e.target.matches('[data-bd-sc-opt-fb]')) {
      const oid = e.target.dataset.bdScOptFb;
      const val = e.target.value;
      optNoteDrafts.set(oid, val);
      clearTimeout(optNoteTimers.get(oid));
      optNoteTimers.set(oid, setTimeout(async () => {
        try {
          const res = await api.patch(`${API}/options/${encodeURIComponent(oid)}`, { feedback: val });
          mergeRound(res.round);
          if (optNoteDrafts.get(oid) === val) optNoteDrafts.delete(oid);
        } catch { /* keep draft */ }
      }, 650));
    }
  });

  root.addEventListener('change', async e => {
    if (e.target.matches('[data-bd-sc-post-card]')) {
      postToCard = e.target.checked;
      return;
    }
    if (e.target.matches('[data-bd-sc-cmp-side]') && compareState) {
      if (e.target.dataset.bdScCmpSide === 'left') compareState.leftId = e.target.value;
      else compareState.rightId = e.target.value;
      host?.onChange?.();
      return;
    }
    const asg = e.target.closest('[data-bd-sc-assignee]');
    if (asg) {
      try {
        const res = await api.patch(`${API}/${encodeURIComponent(asg.dataset.bdScAssignee)}`, { assignee: asg.value });
        mergeRound(res.round);
        host?.onChange?.();
      } catch (err) { toast(err.message || 'Could not update assignee'); }
    }
  });

  root.addEventListener('submit', async e => {
    const createForm = e.target.closest('[data-bd-sc-create]');
    if (createForm) {
      e.preventDefault();
      const fd = new FormData(createForm);
      const title = String(fd.get('title') || '').trim();
      if (!title) return;
      try {
        const res = await api.post(API, {
          project_slug: 'overland',
          title,
          section: String(fd.get('section') || 'visual'),
          round_kind: String(fd.get('round_kind') || 'options'),
          item_id: String(fd.get('item_id') || ''),
          assignee: String(fd.get('assignee') || 'unassigned'),
          prompt: String(fd.get('prompt') || '').trim(),
          status: 'request',
          created_by: 'mike',
        });
        newFormOpen = false;
        newFormCardId = '';
        mergeRound(res.round);
        selectedId = res.round.id;
        host?.onChange?.({ reloadBoard: Boolean(res.round.item_id) });
        toast('Scratchpad round created');
      } catch (err) { toast(err.message || 'Could not create round'); }
      return;
    }

    const optForm = e.target.closest('[data-bd-sc-addopt-form]');
    if (optForm) {
      e.preventDefault();
      const rid = optForm.dataset.bdScAddoptForm;
      const fd = new FormData(optForm);
      const label = String(fd.get('label') || '').trim();
      const notes = String(fd.get('notes') || '').trim();
      const fileInput = optForm.querySelector('input[type="file"]');
      const file = fileInput?.files?.[0] || null;
      if (!file && !label) { toast('Add a file or a label'); return; }
      uploading = true;
      host?.onChange?.();
      try {
        const res = file
          ? await uploadFile(rid, file, { label, notes })
          : await api.post(`${API}/${encodeURIComponent(rid)}/options`, { label, notes, added_by: 'mike' });
        mergeRound(res.round);
        addOptOpen = false;
        toast('Option added');
      } catch (err) {
        toast(err.message || 'Could not add option');
      } finally {
        uploading = false;
        host?.onChange?.();
      }
    }
  });

  // Drag-and-drop local files onto the options grid
  root.addEventListener('dragover', e => {
    const dz = e.target.closest('[data-bd-sc-dropzone]');
    if (!dz || !e.dataTransfer?.types?.includes('Files')) return;
    e.preventDefault();
    dz.classList.add('is-drop-over');
  });
  root.addEventListener('dragleave', e => {
    const dz = e.target.closest('[data-bd-sc-dropzone]');
    if (dz && !dz.contains(e.relatedTarget)) dz.classList.remove('is-drop-over');
  });
  root.addEventListener('drop', async e => {
    const dz = e.target.closest('[data-bd-sc-dropzone]');
    if (!dz || !e.dataTransfer?.files?.length) return;
    e.preventDefault();
    dz.classList.remove('is-drop-over');
    const rid = dz.dataset.bdScDropzone;
    const files = [...e.dataTransfer.files];
    uploading = true;
    host?.onChange?.();
    let added = 0;
    try {
      for (const f of files) {
        const res = await uploadFile(rid, f);
        mergeRound(res.round);
        added++;
      }
      if (added) toast(`Added ${added} option${added === 1 ? '' : 's'}`);
    } catch (err) {
      toast(err.message || 'Upload failed');
    } finally {
      uploading = false;
      host?.onChange?.();
    }
  });

  // Clipboard image paste into active scratchpad round (fast reference board workflow)
  document.addEventListener('paste', async e => {
    if (!host?.isScratchActive?.() || !selectedId || isTypingInScratch()) return;
    const items = [...(e.clipboardData?.items || [])];
    const imageFiles = items
      .filter(it => it.kind === 'file' && it.type.startsWith('image/'))
      .map(it => it.getAsFile())
      .filter(Boolean);
    if (!imageFiles.length) return;
    e.preventDefault();
    const rid = selectedId;
    uploading = true;
    host?.onChange?.();
    let added = 0;
    try {
      for (const raw of imageFiles) {
        const ext = raw.type === 'image/jpeg' ? '.jpg' : raw.type === 'image/webp' ? '.webp' : '.png';
        const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
        const named = new File([raw], raw.name && raw.name !== 'image.png' ? raw.name : `paste-${stamp}${ext}`, { type: raw.type });
        const res = await uploadFile(rid, named);
        mergeRound(res.round);
        added++;
      }
      if (added) toast(`Pasted ${added} image${added === 1 ? '' : 's'}`);
    } catch (err) {
      toast(err.message || 'Paste upload failed');
    } finally {
      uploading = false;
      host?.onChange?.();
    }
  });
}
