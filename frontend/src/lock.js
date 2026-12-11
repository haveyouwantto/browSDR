// Parameter lock (frontend only): freezes tuning, demodulation, RF and denoise settings.
import { S } from './state.js';
import { $, store, getUi } from './utils.js';

const KEY = 'browsdr.locked';
const SELECTORS = [
    '#tune-dial-row', '#fab-modes', '#fab-bw', '.gain-tool', '.denoise-tool', '#preset-list',
    '[data-key="hardware"] .panel-body', '.input-row:has(> #demod-freq-input)',
    '.input-row:has(> #demod-mode)', '.checkbox-label:has(> #denoise-enable)', '#denoise-strength-group',
];
let lastNotice = 0;

// true when locked; tells the user why nothing happened (throttled for wheel / key repeat)
export function blocked() {
    if (!S.locked) return false;
    const ui = getUi();
    if (ui && ui.toast && Date.now() - lastNotice > 3000) {
        lastNotice = Date.now();
        ui.toast('Controls are locked', 'warn');
    }
    return true;
}

function setLocked(on) {
    S.locked = on;
    for (const sel of SELECTORS) {
        const el = document.querySelector(sel);
        if (el) el.toggleAttribute('inert', on);
    }
    const btn = $('lock-btn');
    const label = on ? 'Unlock controls' : 'Lock controls';
    btn.title = label;
    btn.setAttribute('aria-label', label);
    btn.classList.toggle('active', on);
    $('fab-toggle').classList.toggle('locked', on);
}

export function initLock() {
    const btn = $('lock-btn');
    if (!btn) return;
    btn.addEventListener('click', () => {
        setLocked(!S.locked);
        store.set(KEY, S.locked);
    });
    setLocked(!!store.get(KEY, false));
}
