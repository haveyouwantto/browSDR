import { blocked } from './lock.js';
import { S, MODES, bwPresets } from './state.js';
import { $, store, formatSpan, iconSvg } from './utils.js';
import { BAND_PLAN, bandsAt } from './bandplan.js';
import { getAudioPlayer, setOutputVolume, toggleAudioMse } from './audio.js';
import { syncDecoderStream } from './decoder.js';
import { setBandAutoMode, bandHintAt } from './waterfall.js';
import { setTuneStep, autoScaleFft } from './gestures.js';
import { setFabOpen, stepBw, setDemodFreq } from './fab.js';

const KEY = {
    sections: 'browSDR.sections',
    sidebar: 'browSDR.sidebarHidden',
    bookmarks: 'browSDR.bookmarks',
    recent: 'browSDR.recent',
    usage: 'browSDR.freqUse',
    volume: 'browSDR.volume',
    muted: 'browSDR.muted',
};

const RECENT_MAX = 10;
const TOP_MAX = 5;
const DWELL_MS = 3000;

let lastState = null;
let lastReconnects = 0;
let bookmarks = store.get(KEY.bookmarks, []);
let recent = store.get(KEY.recent, []);
let usage = store.get(KEY.usage, {});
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

export function parseFreq(text) {
    const m = /^\s*([0-9]*\.?[0-9]+)\s*([kmg]?)(?:hz)?\s*$/i.exec(String(text || ''));
    if (!m) return null;
    let v = parseFloat(m[1]);
    const unit = m[2].toLowerCase();
    if (unit === 'k') v *= 1e3;
    else if (unit === 'm') v *= 1e6;
    else if (unit === 'g') v *= 1e9;
    else if (v < 1e5) v *= 1e6;
    return Math.round(v);
}

function fmtMHz(hz) {
    const trim = (v, max, min) => {
        let t = v.toFixed(max).replace(/0+$/, '');
        const dot = t.indexOf('.');
        const dec = dot < 0 ? 0 : t.length - dot - 1;
        if (dec < min) t = v.toFixed(min);
        return t.replace(/\.$/, '');
    };
    if (hz >= 1e9) return trim(hz / 1e9, 6, 3) + ' GHz';
    if (hz >= 1e6) return trim(hz / 1e6, 6, 3) + ' MHz';
    if (hz >= 1e3) return trim(hz / 1e3, 3, 0) + ' kHz';
    return Math.round(hz) + ' Hz';
}

function bandShort(freq) {
    const b = bandsAt(freq, BAND_PLAN)[0];
    return b ? (b.short || b.name) : '';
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
    const key = S.hwFreqRange
        ? S.hwFreqRange.minimum + '-' + S.hwFreqRange.maximum : '0-1e12';
    if (key !== presetRangeKey) renderPresets();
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

const chanKey = (f) => String(Math.round(f / 1000));

function saveMemory() {
    store.set(KEY.bookmarks, bookmarks);
    store.set(KEY.recent, recent);
    store.set(KEY.usage, usage);
}

function addBookmark() {
    const cur = currentState();
    if (!(cur.freq > 0)) return;
    const band = bandShort(cur.freq);
    const existing = bookmarks.find(b => Math.abs(b.freq - cur.freq) < 1 && b.mode === cur.mode);
    const suggestion = existing ? existing.name : `${band ? band + ' ' : ''}${fmtMHz(cur.freq)}`.trim();
    const name = (typeof prompt === 'function') ? prompt('Name for this frequency:', suggestion) : suggestion;
    if (name === null) return;
    const label = name.trim() || suggestion;
    if (existing) {
        existing.name = label;
        existing.bw = cur.bw;
    } else {
        bookmarks.push({ id: Date.now().toString(36), name: label, ...cur });
    }
    saveMemory();
    renderMemory();
    toast(`Saved "${label}"`, 'ok');
}

function removeBookmark(id) {
    bookmarks = bookmarks.filter(b => b.id !== id);
    saveMemory();
    renderMemory();
}

function renameBookmark(id) {
    const b = bookmarks.find(x => x.id === id);
    if (!b || typeof prompt !== 'function') return;
    const name = prompt('Rename bookmark:', b.name);
    if (name === null || !name.trim()) return;
    b.name = name.trim();
    saveMemory();
    renderMemory();
}

function commitUse(cur) {
    const k = chanKey(cur.freq);
    recent = recent.filter(r => chanKey(r.freq) !== k);
    recent.unshift({ ...cur, ts: Date.now() });
    recent.length = Math.min(recent.length, RECENT_MAX);
    const u = usage[k] || { count: 0 };
    usage[k] = { freq: cur.freq, mode: cur.mode, bw: cur.bw, count: u.count + 1, last: Date.now() };
    const keys = Object.keys(usage);
    if (keys.length > 200) {
        keys.sort((a, b) => (usage[a].count - usage[b].count) || (usage[a].last - usage[b].last));
        for (const old of keys.slice(0, keys.length - 150)) delete usage[old];
    }
    saveMemory();
    renderMemory();
}

function memItem(entry, opts) {
    const li = document.createElement('li');
    li.className = 'mem-item';
    if (Math.abs(entry.freq - S.demodFreq) < 1) li.classList.add('current');
    li.title = 'click to tune';
    li.addEventListener('click', (e) => {
        if (e.target.closest && e.target.closest('.mem-del')) return;
        tuneTo(entry);
    });

    const main = document.createElement('div');
    main.className = 'mem-main';
    const name = document.createElement('span');
    name.className = 'mem-name';
    name.textContent = opts.name || bandShort(entry.freq) || fmtMHz(entry.freq);
    const sub = document.createElement('span');
    sub.className = 'mem-sub';
    sub.textContent = fmtMHz(entry.freq) + (opts.extra ? '  ' + opts.extra : '');
    main.appendChild(name);
    main.appendChild(sub);
    if (opts.onRename) name.addEventListener('dblclick', (e) => { e.stopPropagation(); opts.onRename(); });

    const mode = document.createElement('span');
    mode.className = 'mem-mode';
    mode.textContent = entry.mode || '';

    li.appendChild(main);
    if (entry.mode) li.appendChild(mode);
    if (opts.onDelete) {
        const del = document.createElement('button');
        del.className = 'mem-del';
        del.type = 'button';
        del.title = 'remove';
        del.innerHTML = iconSvg('close', 18);
        del.setAttribute('aria-label', 'Remove');
        del.addEventListener('click', (e) => { e.stopPropagation(); opts.onDelete(); });
        li.appendChild(del);
    }
    return li;
}

function fill(listId, items) {
    const ul = $(listId);
    if (!ul) return;
    ul.innerHTML = '';
    items.forEach((li) => ul.appendChild(li));
}

function renderMemory() {
    fill('bm-list', bookmarks
        .slice()
        .sort((a, b) => a.freq - b.freq)
        .map(b => memItem(b, {
            name: b.name,
            onDelete: () => removeBookmark(b.id),
            onRename: () => renameBookmark(b.id),
        })));

    const top = Object.keys(usage)
        .map(k => usage[k])
        .filter(u => u.count >= 2)
        .sort((a, b) => (b.count - a.count) || (b.last - a.last))
        .slice(0, TOP_MAX);
    fill('top-list', top.map(u => memItem(u, {
        extra: `\u00d7${u.count}`,
        onDelete: () => { delete usage[chanKey(u.freq)]; saveMemory(); renderMemory(); },
    })));

    fill('recent-list', recent.map(r => memItem(r, {
        onDelete: () => {
            recent = recent.filter(x => x !== r);
            saveMemory();
            renderMemory();
        },
    })));

    const n = $('bm-count');
    if (n) n.textContent = bookmarks.length ? String(bookmarks.length) : '';
}

function exportMemory() {
    const blob = new Blob([JSON.stringify({ version: 1, bookmarks }, null, 2)],
        { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'browsdr-bookmarks.json';
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
}

function importMemory(file) {
    const reader = new FileReader();
    reader.onload = () => {
        try {
            const data = JSON.parse(String(reader.result));
            const list = Array.isArray(data) ? data : data.bookmarks;
            let added = 0;
            for (const b of list || []) {
                const freq = Number(b.freq);
                if (!isFinite(freq) || freq <= 0) continue;
                const mode = MODES.includes(b.mode) ? b.mode : 'AM';
                if (bookmarks.some(x => Math.abs(x.freq - freq) < 1 && x.mode === mode)) continue;
                bookmarks.push({
                    id: Date.now().toString(36) + added,
                    name: String(b.name || fmtMHz(freq)).slice(0, 60),
                    freq: Math.round(freq), mode, bw: Number(b.bw) || undefined,
                });
                added++;
            }
            saveMemory();
            renderMemory();
            toast(`Imported ${added} bookmark${added === 1 ? '' : 's'}`, 'ok');
        } catch (e) {
            toast('Not a valid bookmark file', 'bad');
        }
    };
    reader.readAsText(file);
}

function initMemory() {
    const bind = (id, fn) => { const el = $(id); if (el) el.addEventListener('click', fn); };
    bind('bm-add', addBookmark);
    bind('bm-add-side', addBookmark);
    bind('recent-clear', () => { recent = []; saveMemory(); renderMemory(); });
    bind('bm-export', exportMemory);
    bind('bm-import', () => { const f = $('bm-file'); if (f) f.click(); });
    const file = $('bm-file');
    if (file) file.addEventListener('change', () => {
        if (file.files && file.files[0]) importMemory(file.files[0]);
        file.value = '';
    });
    renderMemory();

    let pendingSig = '';
    let committed = '';
    let dwellTimer = null;
    let lastShown = 0;

    function handleTune() {
        const cur = currentState();
        const rounded = Math.round(cur.freq);
        if (rounded !== lastShown) {
            lastShown = rounded;
            renderMemory();
        }
        const sig = cur.freq + '|' + cur.mode;
        if (sig === pendingSig) return;
        pendingSig = sig;
        if (dwellTimer) {
            clearTimeout(dwellTimer);
            dwellTimer = null;
        }
        if (cur.freq > 0 && sig !== committed) {
            dwellTimer = setTimeout(() => {
                dwellTimer = null;
                const latest = currentState();
                const latestSig = latest.freq + '|' + latest.mode;
                if (latestSig === pendingSig && latestSig !== committed && latest.freq > 0) {
                    committed = latestSig;
                    commitUse(latest);
                }
            }, DWELL_MS);
        }
    }
    if (typeof window !== 'undefined' && window.browsdrUi) {
        window.browsdrUi.onTune = handleTune;
    }
    handleTune();
}

const QUICK_BANDS = [
    { label: 'MW 1 MHz', freq: 1000000, mode: 'AM', bw: 9000 },
    { label: '49 m', freq: 6000000, mode: 'AM', bw: 9000 },
    { label: '41 m', freq: 7300000, mode: 'AM', bw: 9000 },
    { label: '31 m', freq: 9650000, mode: 'AM', bw: 9000 },
    { label: '25 m', freq: 11850000, mode: 'AM', bw: 9000 },
    { label: '19 m', freq: 15400000, mode: 'AM', bw: 9000 },
    { label: '80 m', freq: 3700000, mode: 'LSB', bw: 2700 },
    { label: '40 m', freq: 7100000, mode: 'LSB', bw: 2700 },
    { label: '20 m', freq: 14200000, mode: 'USB', bw: 2700 },
    { label: '10 m', freq: 28400000, mode: 'USB', bw: 2700 },
    { label: 'CB', freq: 27185000, mode: 'AM', bw: 9000 },
    { label: 'FM', freq: 100000000, mode: 'WFM', bw: 180000 },
    { label: 'Air 121.5', freq: 121500000, mode: 'AM', bw: 9000 },
    { label: 'WX sat', freq: 137500000, mode: 'NFM', bw: 25000 },
    { label: '2 m', freq: 145500000, mode: 'NFM', bw: 12500 },
    { label: 'Marine 16', freq: 156800000, mode: 'NFM', bw: 12500 },
    { label: 'NOAA WX', freq: 162550000, mode: 'NFM', bw: 12500 },
    { label: '70 cm', freq: 433500000, mode: 'NFM', bw: 12500 },
    { label: 'PMR446', freq: 446006250, mode: 'NFM', bw: 12500 },
];

export function renderPresets() {
    const host = $('preset-list');
    if (!host) return;
    const lo = S.hwFreqRange ? S.hwFreqRange.minimum : 0;
    const hi = S.hwFreqRange ? S.hwFreqRange.maximum : 1e12;
    presetRangeKey = lo + '-' + hi;
    host.innerHTML = '';
    QUICK_BANDS.forEach((p) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'chip-btn';
        b.textContent = p.label;
        b.title = `${fmtMHz(p.freq)} ${p.mode}`;
        b.disabled = p.freq < lo || p.freq > hi;
        b.addEventListener('click', () => tuneTo(p));
        host.appendChild(b);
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
        const helpOpen = $('help-modal') && !$('help-modal').hidden;
        if (e.key === 'Escape') {
            if (helpOpen) toggleHelp(false);
            else if (S.fabOpen) setFabOpen(false);
            return;
        }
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
        getBookmarks: () => bookmarks.slice(),
    };
    if (typeof window !== 'undefined') window.browsdrUi = uiApi;
    if (typeof globalThis !== 'undefined') globalThis.browsdrUi = uiApi;

    initSections();
    initSidebar();
    initPanel();
    initVolume();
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
