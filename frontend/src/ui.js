import { blocked } from './lock.js';
import { S, MODES, bwPresets, clampToHwBand } from './state.js';
import { $, store, formatSpan, parseFreq, fmtMHz } from './utils.js';
import { getAudioPlayer, setOutputVolume, toggleAudioMse } from './audio.js';
import { syncDecoderStream } from './decoder.js';
import { setBandAutoMode, bandHintAt } from './waterfall.js';
import { setTuneStep, autoScaleFft } from './gestures.js';
import { setFabOpen, stepBw, setDemodFreq } from './fab.js';
import {
    registerMemoryHooks, initMemory, renderMemory,
    addBookmark, closeBmModal, getBookmarks,
} from './memory.js';

export { parseFreq };

const KEY = {
    sections: 'browSDR.sections',
    sidebar: 'browSDR.sidebarHidden',
    volume: 'browSDR.volume',
    muted: 'browSDR.muted',
};

let lastState = null;
let lastReconnects = 0;
let presetRangeKey = '';

export function toast(text, kind) {
    const host = $('toast-host');
    if (!host) return;
    while (host.children && host.children.length >= 3 && host.firstChild) {
        host.removeChild(host.firstChild);
    }
    const el = document.createElement('div');
    el.className = kind ? `toast ${kind}` : 'toast';
    if (typeof el.setAttribute === 'function') el.setAttribute('role', 'status');
    el.textContent = text;
    host.appendChild(el);
    setTimeout(() => {
        if (!el.parentNode) return;
        if (el.classList) el.classList.add('closing');
        setTimeout(() => { if (el.parentNode) el.parentNode.removeChild(el); }, 180);
    }, 3600);
}

function currentState() {
    const demodModeSelect = $('demod-mode');
    return {
        freq: Math.round(S.demodFreq),
        mode: demodModeSelect ? demodModeSelect.value : 'AM',
        bw: Math.round(S.demodBw),
    };
}

export function tuneTo(p) {
    if (blocked()) return;
    if (!p || !isFinite(p.freq)) return;
    const demodModeSelect = $('demod-mode');
    const demodBwSelect = $('demod-bw');
    if (p.mode && MODES.includes(p.mode) && demodModeSelect && demodModeSelect.value !== p.mode) {
        demodModeSelect.value = p.mode;
        if (demodModeSelect.onchange) demodModeSelect.onchange();
    }
    const modeNow = demodModeSelect ? demodModeSelect.value : 'AM';
    const list = bwPresets[modeNow] || [];
    const opt = demodBwSelect && demodBwSelect.options
        ? [...demodBwSelect.options].find(o => Number(o.value) === p.bw) : null;
    if (p.bw && list.includes(p.bw) && (!opt || !opt.disabled) && Math.round(S.demodBw) !== p.bw && demodBwSelect) {
        demodBwSelect.value = String(p.bw);
        if (demodBwSelect.onchange) demodBwSelect.onchange();
    }
    setDemodFreq(p.freq);
    renderMemory();
}

export function openSidebar() {
    const sidebar = $('sidebar');
    const overlay = $('sidebar-overlay');
    if (sidebar) sidebar.classList.add('open');
    if (overlay) overlay.classList.add('visible');
    syncDecoderStream();
}

export function closeSidebar() {
    const sidebar = $('sidebar');
    const overlay = $('sidebar-overlay');
    if (sidebar) sidebar.classList.remove('open');
    if (overlay) overlay.classList.remove('visible');
    syncDecoderStream();
}

const isPhone = () => !!(window.matchMedia && window.matchMedia('(max-width: 768px)').matches);
const prefersReducedMotion = () => !!(typeof window !== 'undefined'
    && typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches);

let sidebarResizeTimer = null;

function setSidebarHidden(hidden) {
    if (document.body && document.body.classList) document.body.classList.toggle('sidebar-hidden', hidden);
    store.set(KEY.sidebar, hidden);
    syncDecoderStream();
    if (sidebarResizeTimer) {
        clearTimeout(sidebarResizeTimer);
        sidebarResizeTimer = null;
    }
    const fireResize = () => {
        if (sidebarResizeTimer) {
            clearTimeout(sidebarResizeTimer);
            sidebarResizeTimer = null;
        }
        if (window.dispatchEvent) window.dispatchEvent(new Event('resize'));
    };
    const sidebar = $('sidebar');
    if (sidebar && typeof sidebar.addEventListener === 'function' && !prefersReducedMotion()) {
        const onEnd = (e) => {
            if (e && e.target !== sidebar) return;
            if (e && e.propertyName && e.propertyName !== 'margin-left') return;
            sidebar.removeEventListener('transitionend', onEnd);
            fireResize();
        };
        sidebar.addEventListener('transitionend', onEnd);
        sidebarResizeTimer = setTimeout(() => {
            sidebar.removeEventListener('transitionend', onEnd);
            fireResize();
        }, 360);
    } else {
        sidebarResizeTimer = setTimeout(fireResize, 340);
    }
}

export function showSidebar() {
    if (isPhone()) {
        openSidebar();
    } else if (document.body && document.body.classList && document.body.classList.contains('sidebar-hidden')) {
        setSidebarHidden(false);
    }
}

function toggleSidebar() {
    const sidebar = $('sidebar');
    if (isPhone()) {
        const open = sidebar && sidebar.classList.contains('open');
        if (open) closeSidebar(); else openSidebar();
    } else if (document.body && document.body.classList) {
        setSidebarHidden(!document.body.classList.contains('sidebar-hidden'));
    }
}

function initSections() {
    const saved = store.get(KEY.sections, {});
    if (!document.querySelectorAll) return;
    document.querySelectorAll('details.panel').forEach((d) => {
        const k = d.dataset.key;
        if (k && Object.prototype.hasOwnProperty.call(saved, k)) d.open = !!saved[k];
        d.addEventListener('toggle', () => {
            const cur = store.get(KEY.sections, {});
            cur[k] = d.open;
            store.set(KEY.sections, cur);
        });

        const summary = d.querySelector ? d.querySelector('summary') : null;
        if (!summary || typeof d.animate !== 'function') return;
        let seq = 0;
        let anim = null;
        let bodyAnim = null;
        const clearAnims = () => {
            if (anim) { try { anim.cancel(); } catch (err) { /* ignore */ } anim = null; }
            if (bodyAnim) { try { bodyAnim.cancel(); } catch (err) { /* ignore */ } bodyAnim = null; }
        };
        const finishStyles = (mySeq) => {
            if (mySeq !== seq) return;
            if (bodyAnim) { try { bodyAnim.cancel(); } catch (err) { /* ignore */ } bodyAnim = null; }
            d.style.height = '';
            d.style.overflow = '';
            if (d.classList) d.classList.remove('closing');
            anim = null;
        };
        summary.addEventListener('click', (e) => {
            if (prefersReducedMotion()) return;
            e.preventDefault();
            const mySeq = ++seq;
            clearAnims();
            const body = d.querySelector('.panel-body');
            const rectH = () => (typeof d.getBoundingClientRect === 'function' ? d.getBoundingClientRect().height : d.offsetHeight);
            const sumH = () => (typeof summary.getBoundingClientRect === 'function' ? summary.getBoundingClientRect().height : summary.offsetHeight);
            const bt = (typeof window !== 'undefined' && typeof window.getComputedStyle === 'function')
                ? (parseFloat(window.getComputedStyle(d).borderTopWidth) || 0) : 0;

            d.style.overflow = 'hidden';

            if (!d.open || (d.classList && d.classList.contains('closing'))) {
                if (d.classList) d.classList.remove('closing');
                const startH = rectH();
                d.open = true;
                d.style.height = '';
                const endH = rectH();
                anim = d.animate([{ height: `${startH}px` }, { height: `${endH}px` }], {
                    duration: 280,
                    easing: 'cubic-bezier(0.2, 0, 0, 1)',
                });
                if (body && typeof body.animate === 'function') {
                    bodyAnim = body.animate([
                        { opacity: 0, transform: 'translateY(-6px)' },
                        { opacity: 1, transform: 'translateY(0)' },
                    ], {
                        duration: 240,
                        easing: 'cubic-bezier(0.05, 0.7, 0.1, 1)',
                    });
                }
                anim.onfinish = () => finishStyles(mySeq);
                anim.oncancel = () => finishStyles(mySeq);
            } else {
                const startH = rectH();
                const endH = sumH() + bt;
                if (d.classList) d.classList.add('closing');
                anim = d.animate([{ height: `${startH}px` }, { height: `${endH}px` }], {
                    duration: 240,
                    easing: 'cubic-bezier(0.2, 0, 0, 1)',
                });
                if (body && typeof body.animate === 'function') {
                    bodyAnim = body.animate([
                        { opacity: 1, transform: 'translateY(0)' },
                        { opacity: 0, transform: 'translateY(-4px)' },
                    ], {
                        duration: 160,
                        easing: 'cubic-bezier(0.3, 0, 1, 1)',
                        fill: 'forwards',
                    });
                }
                anim.onfinish = () => {
                    if (mySeq !== seq) return;
                    d.open = false;
                    finishStyles(mySeq);
                };
                anim.oncancel = () => finishStyles(mySeq);
            }
        });
    });
}

function initSidebar() {
    const btn = $('sidebar-toggle');
    const closeBtn = $('sidebar-close');
    const overlay = $('sidebar-overlay');
    if (btn) btn.onclick = toggleSidebar;
    if (closeBtn) closeBtn.onclick = closeSidebar;
    if (overlay) overlay.onclick = closeSidebar;
    if (!isPhone() && store.get(KEY.sidebar, false) && document.body && document.body.classList) {
        document.body.classList.add('sidebar-hidden');
    }
    syncDecoderStream();
}

function setChip(text, cls, title) {
    const chip = $('conn-chip');
    if (!chip) return;
    chip.textContent = text;
    chip.className = 'chip ' + cls;
    chip.title = title || '';
}

export function checkPresetRange() {
    const r = S.hwFreqRange;
    const bands = r && r.bands && r.bands.length
        ? r.bands
        : (r ? [{ minimum: r.minimum, maximum: r.maximum }] : []);
    const key = bands.length
        ? bands.map((b) => b.minimum + '-' + b.maximum).join(',')
        : '0-1e12';
    if (key !== presetRangeKey) {
        renderHwBands();
        renderPresets();
    } else {
        renderHwBands();
    }
}

export function onStatus(st) {
    checkPresetRange();
    let state;
    if (!st) {
        state = 'offline';
        setChip('server offline', 'chip-bad', 'cannot reach the server - retrying');
    } else if (st.state === 'lost') {
        state = 'lost';
        setChip('device lost', 'chip-bad', st.error || 'waiting for the device to come back');
    } else if (st.state === 'searching' || st.connected === false) {
        state = 'searching';
        setChip('no device', 'chip-warn', st.error || 'waiting for a device to be plugged in');
    } else if (st.streaming === false) {
        state = 'starting';
        setChip('starting', 'chip-warn', 'device open, waiting for samples');
    } else {
        state = 'live';
        const rate = st.sample_rate ? ` ${(st.sample_rate / 1e6).toFixed(2)} MS/s` : '';
        const bw = st.analog_bandwidth ? `, analog bandwidth ${formatSpan(st.analog_bandwidth)}` : '';
        setChip('live' + rate, 'chip-ok', `connected${bw}`);
    }

    if (lastState !== null && state !== lastState) {
        if (state === 'lost') toast('Device lost - waiting for it to come back', 'warn');
        else if (state === 'offline') toast('Server not reachable', 'bad');
        else if (state === 'live' && lastState !== 'starting') {
            toast('Device connected', 'ok');
        }
    }
    if (st && st.reconnects > lastReconnects && state === 'live' && lastState === 'live') {
        toast('Device reconnected', 'ok');
    }
    if (st) lastReconnects = st.reconnects || 0;
    lastState = state;
}

let toggleMuteFn = null;

function initVolume() {
    const slider = $('volume');
    const btn = $('volume-btn');
    const waves = $('volume-waves');
    const audioPlayer = getAudioPlayer();
    if (!slider || !audioPlayer) return;

    let volume = Number(store.get(KEY.volume, 1));
    if (!isFinite(volume)) volume = 1;
    let muted = !!store.get(KEY.muted, false);

    const apply = () => {
        audioPlayer.volume = Math.min(1, Math.max(0, volume));
        audioPlayer.muted = muted;
        setOutputVolume(volume, muted);
        slider.value = String(volume);
        if (btn) btn.classList.toggle('muted', muted || volume === 0);
        if (waves) waves.style.display = (muted || volume === 0) ? 'none' : '';
    };
    slider.oninput = () => {
        volume = Number(slider.value);
        if (muted && volume > 0) muted = false;
        store.set(KEY.volume, volume);
        store.set(KEY.muted, muted);
        apply();
    };
    if (btn) btn.onclick = () => toggleMute();
    toggleMuteFn = () => {
        muted = !muted;
        store.set(KEY.muted, muted);
        apply();
        toast(muted ? 'Muted' : 'Unmuted');
    };
    if (typeof window !== 'undefined' && window.browsdrUi) {
        window.browsdrUi.toggleMute = toggleMuteFn;
    }
    apply();
}

function toggleMute() {
    if (toggleMuteFn) toggleMuteFn();
}

const QUICK_BANDS = [
    { label: 'MW 1 MHz', freq: 1000000, mode: 'AM', bw: 9000 },
    { label: '80 m', freq: 3700000, mode: 'LSB', bw: 2700 },
    { label: '49 m', freq: 6000000, mode: 'AM', bw: 9000 },
    { label: '40 m', freq: 7100000, mode: 'LSB', bw: 2700 },
    { label: '41 m', freq: 7300000, mode: 'AM', bw: 9000 },
    { label: '31 m', freq: 9650000, mode: 'AM', bw: 9000 },
    { label: '25 m', freq: 11850000, mode: 'AM', bw: 9000 },
    { label: '20 m', freq: 14200000, mode: 'USB', bw: 2700 },
    { label: '19 m', freq: 15400000, mode: 'AM', bw: 9000 },
    { label: 'CB', freq: 27185000, mode: 'AM', bw: 9000 },
    { label: '10 m', freq: 28400000, mode: 'USB', bw: 2700 },
    { label: 'FM', freq: 100000000, mode: 'WFM', bw: 180000 },
    { label: 'Air 121.5', freq: 121500000, mode: 'AM', bw: 9000 },
    { label: 'WX sat', freq: 137500000, mode: 'NFM', bw: 25000 },
    { label: '2 m', freq: 145500000, mode: 'NFM', bw: 12500 },
    { label: 'Marine 16', freq: 156800000, mode: 'NFM', bw: 12500 },
    { label: 'NOAA WX', freq: 162550000, mode: 'NFM', bw: 12500 },
    { label: '70 cm', freq: 433500000, mode: 'NFM', bw: 12500 },
    { label: 'PMR446', freq: 446006250, mode: 'NFM', bw: 12500 },
    { label: '2.4 G', freq: 2437000000, mode: 'RAW', bw: 2000000 },
    { label: '5 G', freq: 5180000000, mode: 'RAW', bw: 2000000 },
];

// True when freq falls inside any band the hardware actually supports.
// Devices with disjoint ranges (MT7921: 2.19-2.61 and 4.5-6.2 GHz) must not be
// tested against a single min/max hull, or everything above 2.61 GHz is offered
// even though the 2.61-4.5 GHz gap cannot be tuned.
function freqInHwBands(freq) {
    if (!S.hwFreqRange) return true;
    const r = S.hwFreqRange;
    const bands = r.bands && r.bands.length ? r.bands : [{ minimum: r.minimum, maximum: r.maximum }];
    return bands.some((b) => freq >= b.minimum && freq <= b.maximum);
}

export function renderPresets() {
    const host = $('preset-list');
    if (!host) return;
    const r = S.hwFreqRange;
    const bands = r && r.bands && r.bands.length
        ? r.bands
        : (r ? [{ minimum: r.minimum, maximum: r.maximum }] : []);
    presetRangeKey = bands.map((b) => b.minimum + '-' + b.maximum).join(',');
    host.innerHTML = '';
    QUICK_BANDS.forEach((p) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'chip-btn';
        b.textContent = p.label;
        b.title = `${fmtMHz(p.freq)} ${p.mode}`;
        b.disabled = !freqInHwBands(p.freq);
        b.addEventListener('click', () => tuneTo(p));
        host.appendChild(b);
    });
}

// Show every usable band in the Hardware panel, so a second range such as the
// 5 GHz one is visible instead of being hidden behind the first band's maximum.
export function renderHwBands() {
    const el = $('hw-bands');
    if (!el) return;
    const r = S.hwFreqRange;
    if (!r) { el.textContent = '-'; return; }
    const bands = r.bands && r.bands.length
        ? r.bands
        : [{ minimum: r.minimum, maximum: r.maximum }];
    el.textContent = '';
    bands.forEach((b) => {
        const row = document.createElement('div');
        row.textContent = `${fmtMHz(b.minimum)} \u2013 ${fmtMHz(b.maximum)}`;
        el.appendChild(row);
    });
}

const MODE_KEY_CYCLE = {
    1: ['AM', 'SAM', 'SAM-U', 'SAM-L', 'SAM-B'],
    2: ['USB', 'LSB', 'DSB'],
};
const MODE_KEYS = { 3: 'LSB', 4: 'CW', 5: 'NFM', 6: 'WFM', 7: 'RAW' };

function typing(target) {
    if (!target || !target.tagName) return false;
    const t = target.tagName;
    return t === 'INPUT' || t === 'SELECT' || t === 'TEXTAREA' || target.isContentEditable === true;
}

function toggleHelp(force) {
    const m = $('help-modal');
    if (!m) return;
    m.hidden = force === undefined ? !m.hidden : !force;
}

function stepTuneStepSize(dir) {
    const tuneStepSelect = $('tune-step');
    if (!tuneStepSelect || !tuneStepSelect.options) return;
    const opts = [...tuneStepSelect.options].map(o => Number(o.value));
    let i = opts.indexOf(Number(tuneStepSelect.value));
    if (i < 0) i = 0;
    i = Math.min(opts.length - 1, Math.max(0, i + dir));
    setTuneStep(opts[i], true);
    toast(`Step ${opts[i] >= 1000 ? opts[i] / 1000 + ' kHz' : opts[i] + ' Hz'}`);
}

function askFrequency() {
    if (blocked()) return;
    if (typeof prompt !== 'function') return;
    const text = prompt('Frequency (MHz, or add k for kHz, g for GHz):', '');
    if (text === null || !text.trim()) return;
    const f = parseFreq(text);
    if (f === null || f <= 0) { toast('Not a frequency: ' + text, 'bad'); return; }
    const hint = bandHintAt(f);
    if (S.bandAutoMode && hint) tuneTo({ freq: f, mode: hint.mode, bw: hint.bw });
    else setDemodFreq(f);
}

function initKeys() {
    if (typeof document === 'undefined' || !document.addEventListener) return;
    document.addEventListener('keydown', (e) => {
        if (e.ctrlKey || e.metaKey) return;
        const bmOpen = $('bm-modal') && !$('bm-modal').hidden;
        const helpOpen = $('help-modal') && !$('help-modal').hidden;
        const advOpen = $('adv-modal') && !$('adv-modal').hidden;
        if (e.key === 'Escape') {
            if (bmOpen) closeBmModal();
            else if (helpOpen) toggleHelp(false);
            else if (S.fabOpen) setFabOpen(false);
            return;
        }
        if (bmOpen || helpOpen || advOpen) return;
        if (typing(e.target)) return;
        const onButton = e.target && e.target.tagName === 'BUTTON';
        const k = e.key;
        const mult = e.shiftKey ? 10 : (e.altKey ? 100 : 1);
        let handled = true;
        const demodModeSelect = $('demod-mode');

        if (k === 'ArrowLeft') setDemodFreq(S.demodFreq - mult * S.tuneStep);
        else if (k === 'ArrowRight') setDemodFreq(S.demodFreq + mult * S.tuneStep);
        else if (k === 'ArrowUp') stepTuneStepSize(+1);
        else if (k === 'ArrowDown') stepTuneStepSize(-1);
        else if (k === '[') stepBw(-1);
        else if (k === ']') stepBw(+1);
        else if (k === ' ' && !onButton) toggleAudioMse();
        else if (k === 'm' || k === 'M') toggleMute();
        else if (k === 'a' || k === 'A') autoScaleFft();
        else if (k === 'b' || k === 'B') addBookmark();
        else if (k === 'f' || k === 'F') askFrequency();
        else if (k === 's' || k === 'S') toggleSidebar();
        else if (k === '?' || k === '/') toggleHelp();
        else if ((MODE_KEY_CYCLE[k] || MODE_KEYS[k]) && blocked()) {
            handled = true;
        } else if (MODE_KEY_CYCLE[k] && demodModeSelect) {
            const list = MODE_KEY_CYCLE[k];
            const idx = list.indexOf(demodModeSelect.value);
            demodModeSelect.value = idx >= 0 ? list[(idx + 1) % list.length] : list[0];
            if (demodModeSelect.onchange) demodModeSelect.onchange();
        } else if (MODE_KEYS[k] && demodModeSelect) {
            demodModeSelect.value = MODE_KEYS[k];
            if (demodModeSelect.onchange) demodModeSelect.onchange();
        } else handled = false;

        if (handled) e.preventDefault();
    });

    const help = $('help-btn');
    if (help) help.addEventListener('click', () => toggleHelp());
    const close = $('help-close');
    if (close) close.addEventListener('click', () => toggleHelp(false));
    const modal = $('help-modal');
    if (modal) modal.addEventListener('click', (e) => { if (e.target === modal) toggleHelp(false); });
}

export function relayout() {
    const topbar = $('topbar');
    const dial = $('tune-dial-row');
    const modes = $('fab-modes');
    const slotDial = $('slot-dial');
    const slotModes = $('slot-modes');
    const fabDialSlot = $('fab-dial-slot');
    const fabModesSlot = $('fab-modes-slot');
    if (!dial || !modes || !slotDial || !slotModes || !fabDialSlot || !fabModesSlot) return;

    const put = (node, parent) => {
        if (node.parentNode !== parent) parent.appendChild(node);
    };
    const w = window.innerWidth;
    if (w < 769) {
        put(dial, fabDialSlot);
        fabDialSlot.hidden = false;
        slotDial.hidden = true;
        put(modes, fabModesSlot);
        fabModesSlot.hidden = false;
        slotModes.hidden = true;
    } else {
        put(dial, slotDial);
        slotDial.hidden = false;
        fabDialSlot.hidden = true;
        if (w >= 1200) {
            put(modes, slotModes);
            slotModes.hidden = false;
            fabModesSlot.hidden = true;
            if (topbar && topbar.scrollWidth > topbar.clientWidth + 1) {
                put(modes, fabModesSlot);
                slotModes.hidden = true;
                fabModesSlot.hidden = false;
            }
        } else {
            put(modes, fabModesSlot);
            fabModesSlot.hidden = false;
            slotModes.hidden = true;
        }
    }
}

function initPanel() {
    const panel = $('fab-panel');
    if (panel && panel.querySelectorAll) {
        panel.querySelectorAll('.menu-actions button').forEach((b) => {
            b.addEventListener('click', () => setFabOpen(false));
        });
    }
    relayout();
    if (typeof window !== 'undefined' && window.addEventListener) {
        window.addEventListener('resize', relayout);
    }
}

function pad2(n) {
    return n < 10 ? '0' + n : String(n);
}

export function updateCanvasClock(now) {
    const localEl = $('canvas-clock-local');
    const utcEl = $('canvas-clock-utc');
    if (!localEl && !utcEl) return;
    const d = (now && typeof now.getHours === 'function') ? now : new Date();
    if (localEl) {
        localEl.textContent = `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
    }
    if (utcEl) {
        utcEl.textContent = `UTC ${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())}`;
    }
}

function initCanvasClock() {
    const localEl = $('canvas-clock-local');
    const utcEl = $('canvas-clock-utc');
    if (!localEl && !utcEl) return;
    const tick = () => {
        const now = new Date();
        updateCanvasClock(now);
        const delay = Math.max(50, 1005 - now.getMilliseconds());
        const t = setTimeout(tick, delay);
        if (t && typeof t.unref === 'function') t.unref();
    };
    tick();
}

function initRipples() {
    if (typeof document === 'undefined' || !document.addEventListener) return;
    document.addEventListener('pointerdown', (e) => {
        if (prefersReducedMotion()) return;
        if (e.button !== undefined && e.button !== 0) return;
        const target = e.target && e.target.closest
            ? e.target.closest('button:not(.half), .panel > summary, .mem-item')
            : null;
        if (!target || target.disabled || typeof target.getBoundingClientRect !== 'function') return;
        if (target.classList && target.classList.contains('rec-item')) return;
        const rect = target.getBoundingClientRect();
        if (!(rect.width > 0 && rect.height > 0)) return;
        const size = Math.max(rect.width, rect.height) * 1.15;
        const hasCoords = typeof e.clientX === 'number' && typeof e.clientY === 'number' && (e.clientX || e.clientY);
        const x = (hasCoords ? (e.clientX - rect.left) : rect.width / 2) - size / 2;
        const y = (hasCoords ? (e.clientY - rect.top) : rect.height / 2) - size / 2;
        const wave = document.createElement('span');
        wave.className = 'md-ripple-wave';
        wave.style.width = `${size}px`;
        wave.style.height = `${size}px`;
        wave.style.left = `${x}px`;
        wave.style.top = `${y}px`;
        const cleanup = () => {
            if (wave.parentNode) wave.parentNode.removeChild(wave);
        };
        if (wave.addEventListener) {
            wave.addEventListener('animationend', cleanup, { once: true });
        }
        setTimeout(cleanup, 520);
        target.appendChild(wave);
    });
}

export function initUi() {
    const uiApi = {
        onStatus,
        onRangeChange: checkPresetRange,
        onTune: () => {},
        tuneTo,
        parseFreq,
        toast,
        toggleMute: null,
        relayout,
        showSidebar,
        updateCanvasClock,
        getBookmarks,
    };
    if (typeof window !== 'undefined') window.browsdrUi = uiApi;
    if (typeof globalThis !== 'undefined') globalThis.browsdrUi = uiApi;

    initSections();
    initSidebar();
    initPanel();
    initVolume();
    registerMemoryHooks({
        toast,
        tuneTo,
        setFabOpen,
        currentState,
    });
    initMemory();
    initKeys();
    initRipples();
    initCanvasClock();
    renderPresets();

    const auto = $('band-auto-mode');
    if (auto) {
        auto.checked = S.bandAutoMode;
        auto.addEventListener('change', () => setBandAutoMode(auto.checked));
    }

    checkPresetRange();
}
