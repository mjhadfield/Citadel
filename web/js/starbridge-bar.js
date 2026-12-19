// The StarBridge page's header strip (#sb-bar in index.html): on desktop it takes the bookmarks' place, as the player
// does on the Music page and the usage bars on the Unreal page. StarBridge (:8780, framed) sends its tabs and status
// here (starbridge:status) once Citadel says hello (starbridge:host) on each load of the frame, and hides its own
// top bar while the strip is shown (`bar`: desktop only, so phones keep the page's own bar; told again on resize); the tabs here switch the frame's (starbridge:tab). Messages are only taken from that frame's
// window at the address it was opened at.
import { $, esc } from './util.js';

const TABS = [['cockpit', 'Cockpit'], ['log', 'Flight log'], ['captures', 'Captures']];
const barEl = $('#sb-bar');
const desktop = matchMedia('(min-width: 761px)');      // starbridge.css shows the strip from here up
let frame = null, origin = null, status = null, shown = '';

function render() {
  if (!barEl) return;
  const key = JSON.stringify(status);
  if (key === shown) return;
  shown = key;
  if (!status) { barEl.innerHTML = ''; return; }
  const s = status;
  const tabs = TABS.map(([id, label]) => `<button class="sc sbh-tab" type="button" data-sbh-tab="${id}"${s.tab === id ? ' aria-current="page"' : ''}>${label}</button>`).join('');
  const tone = ['ok', 'warn', 'bad'].includes(s.link?.tone) ? s.link.tone : '';
  const chips = [
    s.rec ? '<span class="sbh-chip sbh-chip--rec"><i class="sbh-dot sbh-dot--bad sbh-dot--pulse"></i>REC</span>' : '',
    s.source ? `<span class="sbh-chip">${esc(s.source)}</span>` : '',
    s.mode ? `<span class="sbh-chip">${esc(s.mode)}</span>` : '',
    s.ship ? `<span class="sbh-chip sbh-chip--ship" title="${esc(s.ship)}">${esc(s.ship)}</span>` : '',
    `<span class="sbh-chip"><i class="sbh-dot${tone ? ` sbh-dot--${tone}` : ''}"></i>${esc(s.link?.label || 'Connecting')}</span>`,
  ].join('');
  barEl.innerHTML = `<nav class="sbh-tabs" aria-label="StarBridge sections">${tabs}</nav><div class="sbh-status">${chips}</div>`;
}

const tellFrame = () => frame.contentWindow?.postMessage({ type: 'starbridge:host', v: 1, bar: desktop.matches }, origin);
function hello() {
  status = null;                                     // a fresh page: wait for it to say what it's showing
  render();
  tellFrame();
}

/** Called once the frame's address is set. */
export function attach(el, frameOrigin) {
  if (frame || !el || !frameOrigin) return;
  frame = el;
  origin = frameOrigin;
  frame.addEventListener('load', hello);
  desktop.addEventListener('change', tellFrame);
  addEventListener('message', e => {
    const m = e.data;
    if (e.source !== frame.contentWindow || e.origin !== origin || !m || m.type !== 'starbridge:status' || m.v !== 1) return;
    status = { tab: String(m.tab || ''), link: m.link || {}, source: String(m.source || ''), mode: String(m.mode || ''), ship: String(m.ship || ''), rec: !!m.rec };
    render();
  });
  barEl?.addEventListener('click', e => {
    const b = e.target.closest('[data-sbh-tab]');
    if (b) frame.contentWindow?.postMessage({ type: 'starbridge:tab', v: 1, tab: b.dataset.sbhTab }, origin);
  });
}
