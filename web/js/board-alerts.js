// What is waiting for Mike on the Unreal board, shown on every page: a count on the menu, and an alert in the corner when
// a card reaches Review or an agent asks something (Mike, 2026-12-13: "I should always be notified"; not on the phone).
//
// The server names each occasion (board.attention: `key`), so a card that goes back and lands again alerts again. Opening
// the card settles its alert, Later brings it back in an hour, and either counts in every Citadel window on this device.
import * as api from './api.js';
import { openCard } from './board.js';
import { $, esc } from './util.js';

const SEEN = 'board-alerts-seen';      // { key: when to show it again (ms), or 0 for never }
const LATER_MS = 60 * 60 * 1000;
const SHOWN = 3;

let waiting = [], box = null, timer = 0, html = '';

function seen() { try { return JSON.parse(localStorage.getItem(SEEN)) || {}; } catch { return {}; } }
function remember(key, until) {
  const known = new Set(waiting.map(w => w.key));
  const next = Object.fromEntries(Object.entries(seen()).filter(([k]) => known.has(k)));   // finished occasions drop out
  next[key] = until;
  try { localStorage.setItem(SEEN, JSON.stringify(next)); } catch { /* storage blocked: it may show again */ }
  render();
}

const NAMES = { claude: 'Claude', gemini: 'Gemini' };
function alertHtml(w) {
  const who = NAMES[w.assignee] || 'An agent';
  const title = w.kind === 'review' ? `${who} finished ${w.title}` : w.kind === 'question' ? `${who} has a question about ${w.title}` : `${w.title} needs you`;
  return `<section class="bd-alert" data-key="${esc(w.key)}">
    <div class="bd-alert__top"><span class="bd-pill bd-pill--mike">Needs Mike</span><span>Overland</span></div>
    <h2 class="bd-alert__title">${esc(title)}</h2>
    ${w.text ? `<p class="bd-alert__text">${w.kind === 'review' ? 'Please check: ' : ''}${esc(w.text)}</p>` : ''}
    <div class="bd-alert__acts">
      <a class="bd-btn bd-btn--primary bd-btn--sm" href="#unreal" data-bd-alert-open="${esc(w.id)}">${w.kind === 'review' ? 'Review' : 'Open'}</a>
      <button class="bd-btn bd-btn--sm" type="button" data-bd-alert-later>Later</button>
    </div></section>`;
}

function render() {
  const link = $('.rail a[data-view="unreal"]');
  let count = $('.rail__cnt', link);
  if (!waiting.length) count?.remove();
  else {
    if (!count) { count = document.createElement('span'); count.className = 'rail__cnt'; link.append(count); }
    count.textContent = waiting.length;
    count.setAttribute('aria-label', `${waiting.length} waiting for you`);
  }

  const known = seen(), now = Date.now();
  const due = waiting.filter(w => w.alert && (known[w.key] === undefined || (known[w.key] && known[w.key] <= now)));
  const extra = due.length - SHOWN;
  const next = due.slice(0, SHOWN).map(alertHtml).join('')
    + (extra > 0 ? `<a class="bd-btn bd-btn--sm" href="#unreal">${extra} more on the board</a>` : '');
  if (next !== html) { html = next; box.innerHTML = next; }

  clearTimeout(timer);
  const later = waiting.map(w => known[w.key]).filter(t => t > now);
  if (later.length) timer = setTimeout(render, Math.min(...later) - now + 500);
}

async function load() {
  try { waiting = (await api.get('/api/owner/board/attention')).items; } catch { return; /* keep what is shown */ }
  render();
}

export function start() {
  box = document.createElement('div');
  box.className = 'bd-alerts bd';
  box.setAttribute('role', 'status');
  box.setAttribute('aria-live', 'polite');
  document.body.append(box);
  box.addEventListener('click', e => {
    const open = e.target.closest('[data-bd-alert-open]');
    if (open) openCard(open.dataset.bdAlertOpen);      // app.js follows the link itself
    else if (e.target.closest('[data-bd-alert-later]')) remember(e.target.closest('[data-key]').dataset.key, Date.now() + LATER_MS);
  });
  addEventListener('board:open', e => {
    for (const w of waiting.filter(x => x.id === e.detail)) remember(w.key, 0);
  });
  addEventListener('storage', e => { if (e.key === SEEN) render(); });
  api.subscribe(load, ok => { if (ok) load(); }, '/api/owner/events', ['board']);
  load();
}
