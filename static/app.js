/* browSDR frontend
 *
 * Spectrum frames arrive as gzip'ed SLIP packets:
 *   header = <dddff  (hw_center, view_center, sample_rate, zoom, span)
 *   body   = int16 dB*10 + 7/15 bit deltas
 */

let sessionId = null;
let centerFreq = 100000000;     // displayed view centre
let demodFreq = 100000000;      // demodulator centre
let hwCenterFreq = 100000000;   // hardware (LO) centre
let sampleRate = 2048000;
let zoom = 1;
let actualSpan = 2048000;

let status = null;              // last /api/status reply
let gainRange = { min: 0, max: 42, step: 0.1, value: 21, auto: true };

const canvas = document.getElementById('waterfall-canvas');
const ctx = canvas.getContext('2d', { alpha: false });
const spectrumCanvas = document.getElementById('spectrum-canvas');
const tctx = spectrumCanvas.getContext('2d');
const scaleCanvas = document.getElementById('scale-canvas');
const sctx = scaleCanvas.getContext('2d');

const BAND_PLAN_DATA = (typeof BAND_PLAN !== 'undefined') ? BAND_PLAN : [];
const BAND_COLORS = (typeof BAND_TYPE_COLORS !== 'undefined') ? BAND_TYPE_COLORS : {};
let bandRibbonView = null;
//: one frequency label (and grid line) per this many CSS pixels
const TICK_PX = 120;
//: band ribbon overlaid at the top of the spectrum canvas (semi-transparent)
const RIBBON_LANES = 2;
const LANE_H = 16;
const RIBBON_H = RIBBON_LANES * (LANE_H + 1) - 1;
const SCALE_H = 24;
const CANVAS_FONT_MONO = '"JetBrains Mono", "Cascadia Mono", "Consolas", "Roboto Mono", ui-monospace, monospace';
function isMobileViewport() {
    return typeof window !== 'undefined' && typeof window.innerWidth === 'number' && window.innerWidth <= 768;
}
function scaleHeight() {
    return isMobileViewport() ? 26 : 24;
}
const BAND_AUTO_MODE_KEY = 'browSDR.bandAutoMode';
let bandAutoMode = true;
try { bandAutoMode = localStorage.getItem(BAND_AUTO_MODE_KEY) !== '0'; } catch (e) { /* ignore */ }
let ribbonLayout = [];
const bandTip = document.getElementById('band-tip');

// double buffered waterfall: blitting a canvas onto itself every frame is slow
const wfBuffer = document.createElement('canvas');
const wfCtx = wfBuffer.getContext('2d', { alpha: false });
// gesture snapshot: every frame of a pan/zoom chain is rebuilt from this copy,
// so the history is resampled exactly once instead of once per pointer event
const wfSnapshot = document.createElement('canvas');
const wfSnapshotCtx = wfSnapshot.getContext('2d', { alpha: false });

//: axis mapping the pixels currently in wfBuffer belong to
let wfView = null;
//: mapping of the pixels stored in wfSnapshot (null if no chain is running)
let wfSnapView = null;
let wfTransformUntil = 0;
let wfRebuildKey = '';
//: ImageData of the most recent spectrum row
let lastRow = null;

const waterfallHeight = 512;
let autoRangeDone = false;
let firstFFTTime = null;
let lastFFT = null;

let fftMin = -110;
let fftMax = -20;

/*
 * Zoom amplitude compensation.
 *
 * A display bin covers span / width = sample_rate / (zoom * width) of the
 * band, so as the view is zoomed in each bin collects 1/zoom as much noise
 * power: the noise floor of the FFT drops by 10*log10(zoom) while coherent
 * carriers stay put.  Left alone the whole trace sinks out of the dB window
 * the deeper you zoom.  The window is therefore moved down by exactly that
 * amount whenever the zoom changes, so the trace keeps its height on screen
 * and only the dB range (axis labels, min/max inputs) moves.
 *
 * The bin values themselves are never touched: this is a display range
 * offset, not a gain applied to the spectrum.
 */
function zoomFloorDb(z) {
    return 10 * Math.log10(Math.max(1, z));
}

function compensateZoomDb(prevZoom, newZoom) {
    if (!isFinite(prevZoom) || !isFinite(newZoom)) return;
    const shift = zoomFloorDb(prevZoom) - zoomFloorDb(newZoom);   // <0 zooming in
    if (!shift) return;
    // keep full precision internally: a pinch delivers hundreds of tiny zoom
    // steps, and rounding each one would accumulate into visible drift
    fftMin += shift;
    fftMax += shift;
    fftMinInput.value = Math.round(fftMin * 10) / 10;
    fftMaxInput.value = Math.round(fftMax * 10) / 10;
}

/*
 * Height smoothing for the spectrum (upper) pane: fast attack, slow decay.
 * Real peaks still jump up on the frame they appear, while the noise grass
 * settles instead of flickering frame to frame.  Only the drawn trace is
 * smoothed - the waterfall keeps the raw bins.
 */
const SPEC_ATTACK = 0.55;
const SPEC_DECAY = 0.16;
let specSmooth = null;

function smoothSpectrum(fft) {
    if (!fft || !fft.length) return null;
    if (!specSmooth || specSmooth.length !== fft.length) {
        specSmooth = Float32Array.from(fft);
        return specSmooth;
    }
    for (let i = 0; i < fft.length; i++) {
        const v = fft[i];
        const s = specSmooth[i];
        specSmooth[i] = s + (v - s) * (v > s ? SPEC_ATTACK : SPEC_DECAY);
    }
    return specSmooth;
}

//: suppress server echoes of zoom/centre while a gesture is in flight
let gestureGuardUntil = 0;
const demodFreqInput = document.getElementById('demod-freq-input');

const zoomSlider = document.getElementById('zoom-slider');
const zoomDisplay = document.getElementById('zoom-display');
const gainSlider = document.getElementById('gain-slider');
const gainDisplay = document.getElementById('gain-display');
const gainAuto = document.getElementById('gain-auto');
const fftMinInput = document.getElementById('fft-min');
const fftMaxInput = document.getElementById('fft-max');
const fftFpsSelect = document.getElementById('fft-fps-select');
const demodModeSelect = document.getElementById('demod-mode');
const demodBwSelect = document.getElementById('demod-bw');
const tuneStepSelect = document.getElementById('tune-step');
const stickyTuningCheckbox = document.getElementById('sticky-tuning');
const sampleRateSelect = document.getElementById('sample-rate-select');
const antennaSelect = document.getElementById('antenna-select');
const bandwidthSelect = document.getElementById('bandwidth-select');
const ppmSlider = document.getElementById('ppm-slider');
const ppmDisplay = document.getElementById('ppm-display');
//: last time the ppm slider was touched (polled status must not fight it)
let ppmTouchTs = 0;
const deviceLabel = document.getElementById('device-label');
const stereoIndicator = document.getElementById('stereo-indicator');
const spanDisplay = document.getElementById('span-display');

let demodBw = 6000;

// ---------------------------------------------------------- quick controls FAB
const fabWrap = document.getElementById('fab-wrap');
const fabToggle = document.getElementById('fab-toggle');
const fabPanel = document.getElementById('fab-panel');
const fabInfo = document.getElementById('fab-info');
const fabModesEl = document.getElementById('fab-modes');
const fabBwValue = document.getElementById('fab-bw-value');
const fabBwDown = document.getElementById('fab-bw-down');
const fabBwUp = document.getElementById('fab-bw-up');
const fabAudioBtn = document.getElementById('fab-audio');
const fabAutoBtn = document.getElementById('fab-auto');
const tuneDial = document.getElementById('tune-dial');

const deviceSelect = document.getElementById('device-select');
const hwDeviceSelect = document.getElementById('hw-device-select');
const hwRemoveBtn = document.getElementById('hw-remove-btn');
const hwFoundSelect = document.getElementById('hw-found-select');
const hwScanBtn = document.getElementById('hw-scan-btn');
const hwAddBtn = document.getElementById('hw-add-btn');
let currentDeviceId = null;
let devicesList = [];

const MODE_GROUPS = {
    AM: ['AM', 'SAM', 'SAM-U', 'SAM-L'],
    USB: ['USB', 'LSB', 'DSB'],
};
const ADV_DECODERS = [
    {
        mode: 'PSK31',
        name: 'PSK31',
        badge: '31.25 Bd · BPSK',
        desc: 'Narrowband HF keyboard chat (G3PLX Varicode)',
    },
    {
        mode: 'RTTY',
        name: 'RTTY',
        badge: '45.45 Bd · 170 Hz',
        desc: 'Classic FSK radioteletype (ITA2 Baudot)',
    },
];
const ADV_MODES = ADV_DECODERS.map(d => d.mode);
const FAB_MODES = ['AM', 'USB', 'CW', 'NFM', 'WFM', 'RAW', 'ADV'];

const advModal = document.getElementById('adv-modal');
const advCloseBtn = document.getElementById('adv-close');
const advSearchInput = document.getElementById('adv-search');
const advListEl = document.getElementById('adv-list');
let fabOpen = false;
let fabDigits = '';
let fabRepeatDelay = null;
let fabRepeatTimer = null;
let hwFreqRange = null;

function setFabOpen(open) {
    fabOpen = !!open;
    if (fabPanel) fabPanel.hidden = !fabOpen;
    if (fabToggle) {
        fabToggle.classList.toggle('open', fabOpen);
        fabToggle.setAttribute('aria-expanded', String(fabOpen));
    }
    if (fabOpen) renderFab(true);
}

fabToggle.addEventListener('click', (e) => {
    e.stopPropagation();
    setFabOpen(!fabOpen);
});
fabBwDown.addEventListener('click', () => stepBw(-1));
fabBwUp.addEventListener('click', () => stepBw(+1));
fabAutoBtn.addEventListener('click', () => autoScaleFft());
fabAudioBtn.addEventListener('click', () => toggleAudioMse());

/** Compact bandwidth label: 9000 -> "9k", 2700 -> "2.7k", 250 -> "250". */
function bwLabel(bw) {
    bw = Math.round(Number(bw) || 0);
    if (bw < 1000) return String(bw);
    const k = bw / 1000;
    return (bw % 1000 ? k.toFixed(1) : k.toFixed(0)) + 'k';
}

/** Step the filter bandwidth through the enabled presets of the current mode. */
function stepBw(dir) {
    const mode = demodModeSelect.value;
    const all = bwPresets[mode] || [];
    const maxRate = mode === 'RAW' ? getBrowserAudioRate() : null;
    const usable = maxRate ? all.filter(bw => bw <= maxRate) : all;
    const list = usable.length ? usable : (all.length ? [all[0]] : []);
    if (!list.length) return;
    const cur = Math.round(demodBw);
    let i = list.indexOf(cur);
    if (i < 0) {
        i = 0;
        for (let k = 1; k < list.length; k++) {
            if (Math.abs(list[k] - cur) < Math.abs(list[i] - cur)) i = k;
        }
    }
    i = (i + dir + list.length) % list.length;
    demodBwSelect.value = String(list[i]);
    demodBwSelect.onchange();
    renderFab(true);
}

document.addEventListener('pointerdown', (e) => {
    if (!fabOpen) return;
    if (fabWrap && fabWrap.contains(e.target)) return;
    setFabOpen(false);
});
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
        if (advModal && !advModal.hidden) { closeAdvModal(); return; }
        if (fabOpen) setFabOpen(false);
    }
});

function renderAdvList() {
    if (!advListEl) return;
    const q = (advSearchInput ? advSearchInput.value : '').trim().toLowerCase();
    const cur = demodModeSelect ? demodModeSelect.value : '';
    const items = ADV_DECODERS.filter(d => !q
        || d.name.toLowerCase().includes(q)
        || d.badge.toLowerCase().includes(q)
        || d.desc.toLowerCase().includes(q));
    advListEl.innerHTML = '';
    if (!items.length) {
        const empty = document.createElement('div');
        empty.className = 'adv-empty';
        empty.textContent = 'No matching decoders';
        advListEl.appendChild(empty);
        return;
    }
    for (const d of items) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = `adv-item${cur === d.mode ? ' active' : ''}`;
        btn.dataset.advMode = d.mode;

        const top = document.createElement('div');
        top.className = 'adv-item-top';
        const name = document.createElement('span');
        name.className = 'adv-item-name';
        name.textContent = d.name;
        const badge = document.createElement('span');
        badge.className = 'adv-item-badge';
        badge.textContent = d.badge;
        top.appendChild(name);
        top.appendChild(badge);

        const desc = document.createElement('div');
        desc.className = 'adv-item-desc';
        desc.textContent = d.desc;

        btn.appendChild(top);
        btn.appendChild(desc);
        btn.onclick = () => selectAdvDecoder(d.mode);
        advListEl.appendChild(btn);
    }
}

function openAdvModal() {
    if (!advModal) return;
    if (advSearchInput) advSearchInput.value = '';
    renderAdvList();
    advModal.hidden = false;
    if (advSearchInput && typeof advSearchInput.focus === 'function') {
        advSearchInput.focus();
    }
}

function closeAdvModal() {
    if (advModal) advModal.hidden = true;
}

function selectAdvDecoder(mode) {
    if (!mode || !demodModeSelect) return;
    demodModeSelect.value = mode;
    demodModeSelect.onchange();
    renderFab(true);
    closeAdvModal();
    if (typeof openDecoderPanel === 'function') openDecoderPanel();
}

if (advCloseBtn) advCloseBtn.addEventListener('click', closeAdvModal);
if (advSearchInput) advSearchInput.addEventListener('input', renderAdvList);
if (advModal) {
    advModal.addEventListener('click', (e) => {
        if (e.target === advModal) closeAdvModal();
    });
}
if (typeof document !== 'undefined' && document.addEventListener) {
    const blockPageGesture = (e) => { if (e && e.preventDefault) e.preventDefault(); };
    document.addEventListener('gesturestart', blockPageGesture, { passive: false });
    document.addEventListener('gesturechange', blockPageGesture, { passive: false });
}

/** 12 digit dial: one column per power of ten. */
function buildDial() {
    tuneDial.innerHTML = '';
    for (let place = 11; place >= 0; place--) {
        const cell = document.createElement('div');
        cell.className = 'tune-digit';
        cell.dataset.place = String(place);

        const up = document.createElement('button');
        up.className = 'half up';
        up.type = 'button';
        up.setAttribute('aria-label', `+${Math.pow(10, place)} Hz`);

        const value = document.createElement('span');
        value.className = 'digit-value';
        value.textContent = '0';

        const dn = document.createElement('button');
        dn.className = 'half dn';
        dn.type = 'button';
        dn.setAttribute('aria-label', `-${Math.pow(10, place)} Hz`);

        cell.appendChild(up);
        cell.appendChild(value);
        cell.appendChild(dn);
        tuneDial.appendChild(cell);

        if (place > 0 && place % 3 === 0) {
            const sep = document.createElement('span');
            sep.className = 'digit-sep';
            sep.textContent = ',';
            tuneDial.appendChild(sep);
        }
    }
}

function stopFabRepeat() {
    if (fabRepeatDelay) { clearTimeout(fabRepeatDelay); fabRepeatDelay = null; }
    if (fabRepeatTimer) { clearInterval(fabRepeatTimer); fabRepeatTimer = null; }
}

function stepDemod(place, dir) {
    const delta = dir * Math.pow(10, place);
    setDemodFreq(demodFreq + delta);
}

tuneDial.addEventListener('pointerdown', (e) => {
    const half = e.target.closest ? e.target.closest('.half') : null;
    if (!half) return;
    const cell = half.closest('.tune-digit');
    if (!cell) return;
    e.preventDefault();
    const place = Number(cell.dataset.place);
    const dir = half.classList.contains('up') ? 1 : -1;
    stopFabRepeat();
    stepDemod(place, dir);
    fabRepeatDelay = setTimeout(() => {
        fabRepeatTimer = setInterval(() => stepDemod(place, dir), 90);
    }, 420);
});
tuneDial.addEventListener('pointerup', stopFabRepeat);
tuneDial.addEventListener('pointercancel', stopFabRepeat);
tuneDial.addEventListener('pointerleave', stopFabRepeat);
// sliding off the digit also stops the auto-repeat
tuneDial.addEventListener('pointerout', (e) => {
    const from = e.target.closest ? e.target.closest('.half') : null;
    const to = e.relatedTarget && e.relatedTarget.closest
        ? e.relatedTarget.closest('.half') : null;
    if (from && !to) stopFabRepeat();
});

tuneDial.addEventListener('wheel', (e) => {
    const cell = e.target.closest ? e.target.closest('.tune-digit') : null;
    e.preventDefault();
    if (cell) {
        stepDemod(Number(cell.dataset.place), e.deltaY < 0 ? 1 : -1);
    } else {
        setDemodFreq(demodFreq + (e.deltaY < 0 ? 1 : -1) * tuneStep);
    }
}, { passive: false });

/** Change the demodulator frequency (and follow it with the hardware). */
function setDemodFreq(freq) {
    if (!isFinite(freq)) return;
    let f = Math.round(freq);
    const lo = hwFreqRange ? hwFreqRange.minimum : 0;
    const hi = hwFreqRange ? hwFreqRange.maximum : 999999999999;
    f = Math.min(hi, Math.max(lo, f));
    if (f === Math.round(demodFreq)) return;
    const oldFreq = demodFreq;
    demodFreq = f;
    demodFreqInput.value = f;

    applyStickyStepBand(oldFreq);
    // the server recentres the hardware when the filter no longer fits the
    // analog bandwidth; the new centre arrives with the spectrum header
    scheduleControl({ demod_freq: demodFreq });
    scheduleSavePrefs();
    requestRender();
}

function cycleModeGroup(groupKey) {
    const list = MODE_GROUPS[groupKey];
    if (!list) return groupKey;
    const idx = list.indexOf(demodModeSelect.value);
    return idx >= 0 ? list[(idx + 1) % list.length] : list[0];
}

function fabModeButton(mode) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'wide';
    b.dataset.mode = mode;
    b.textContent = mode;
    if (mode === 'ADV') {
        b.title = 'Advanced digital decoders';
        b.onclick = () => openAdvModal();
        return b;
    }
    if (MODE_GROUPS[mode]) {
        b.title = `${MODE_GROUPS[mode].join(' / ')} - click to cycle`;
    }
    b.onclick = () => {
        const next = MODE_GROUPS[mode] ? cycleModeGroup(mode) : mode;
        demodModeSelect.value = next;
        demodModeSelect.onchange();
        renderFab(true);
    };
    return b;
}

function renderFab(force) {
    // --- digits (always live because the dial is docked in the desktop top bar)
    const digits = String(Math.max(0, Math.round(demodFreq))).padStart(12, '0').slice(-12);
    if (digits !== fabDigits || force) {
        fabDigits = digits;
        // leading zeros are dimmed, the first significant digit is not
        const firstSignificant = digits.search(/[1-9]/);
        const cells = tuneDial.querySelectorAll('.tune-digit');
        for (let i = 0; i < cells.length; i++) {
            const cell = cells[i];
            const place = Number(cell.dataset.place);
            const idx = 11 - place;
            const span = cell.querySelector('.digit-value');
            if (span) span.textContent = digits[idx];
            const dim = firstSignificant < 0 ? place > 0 : idx < firstSignificant;
            cell.classList.toggle('dim', dim);
        }
    }

    // --- centre / span info
    if (fabOpen || force) {
        fabInfo.textContent = `${formatFreq(hwCenterFreq)} · ${formatSpan(actualSpan)}`;
    }

    // --- modes
    if (force || !fabModesEl.childElementCount) {
        fabModesEl.innerHTML = '';
        FAB_MODES.forEach((m) => fabModesEl.appendChild(fabModeButton(m)));
    }
    const curMode = demodModeSelect.value;
    const isAdv = ADV_MODES.includes(curMode);
    for (const b of fabModesEl.children) {
        const m = b.dataset.mode;
        if (m === 'ADV') {
            b.textContent = isAdv ? curMode : 'ADV';
            b.classList.toggle('active', isAdv);
            b.classList.remove('sync');
            continue;
        }
        const group = MODE_GROUPS[m];
        if (group) {
            const inGroup = group.includes(curMode);
            b.textContent = inGroup ? curMode : group[0];
            b.classList.toggle('active', inGroup);
            b.classList.toggle('sync', m === 'AM' && inGroup && curMode !== 'AM');
        } else {
            b.classList.toggle('active', m === curMode);
            b.classList.remove('sync');
        }
    }

    // --- filter bandwidth stepper (< 9k >)
    fabBwValue.textContent = bwLabel(demodBw);
}

/* ------------------------------------------------------------------ utils */

function formatFreq(hz) {
    hz = Number(hz) || 0;
    if (Math.abs(hz) >= 1e6) return (hz / 1e6).toFixed(6).replace(/\.?0+$/, "") + " MHz";
    if (Math.abs(hz) >= 1e3) return (hz / 1e3).toFixed(3).replace(/\.?0+$/, "") + " kHz";
    return Math.round(hz) + " Hz";
}

function formatScaleFreq(hz) {
    hz = Number(hz) || 0;
    if (Math.abs(hz) >= 1e9) return (hz / 1e9).toFixed(6).replace(/\.?0+$/, "") + " G";
    if (Math.abs(hz) >= 1e6) return (hz / 1e6).toFixed(6).replace(/\.?0+$/, "") + " M";
    if (Math.abs(hz) >= 1e3) return (hz / 1e3).toFixed(3).replace(/\.?0+$/, "") + " k";
    return String(Math.round(hz));
}

function formatSpan(hz) {
    if (hz >= 1e6) return (hz / 1e6).toFixed(3).replace(/\.?0+$/, "") + " MHz";
    if (hz >= 1e3) return (hz / 1e3).toFixed(1).replace(/\.?0+$/, "") + " kHz";
    return hz.toFixed(0) + " Hz";
}

function getNiceInterval(span, targetTicks) {
    const raw = span / Math.max(1, targetTicks);
    const exponent = Math.floor(Math.log10(raw));
    const fraction = raw / Math.pow(10, exponent);
    let nice = 10;
    if (fraction < 1.5) nice = 1;
    else if (fraction < 3) nice = 2;
    else if (fraction < 7) nice = 5;
    return nice * Math.pow(10, exponent);
}

/* ---------------------------------------------------------------- canvas */

function resizeCanvas() {
    const dpi = window.devicePixelRatio || 1;
    const sh = scaleHeight();

    const wfW = Math.max(1, Math.round(canvas.clientWidth * dpi));
    const wfH = Math.max(1, Math.round(canvas.clientHeight * dpi));
    if (canvas.width !== wfW || canvas.height !== wfH) {
        canvas.width = wfW;
        canvas.height = wfH;
        wfBuffer.width = wfW;
        wfBuffer.height = wfH;
        wfCtx.fillStyle = '#0f1115';
        wfCtx.fillRect(0, 0, wfW, wfH);
        wfView = null;
        wfSnapView = null;
        wfRebuildKey = '';
        lastRow = null;
    }

    const spW = Math.max(1, Math.round(spectrumCanvas.clientWidth * dpi));
    const spH = Math.max(1, Math.round(spectrumCanvas.clientHeight * dpi));
    if (spectrumCanvas.width !== spW || spectrumCanvas.height !== spH) {
        spectrumCanvas.width = spW;
        spectrumCanvas.height = spH;
        tctx.setTransform(dpi, 0, 0, dpi, 0, 0);
    }

    scaleCanvas.style.height = sh + 'px';
    scaleCanvas.width = Math.max(1, Math.round(scaleCanvas.clientWidth * dpi));
    scaleCanvas.height = Math.max(1, Math.round(sh * dpi));
    sctx.setTransform(dpi, 0, 0, dpi, 0, 0);

    if (sessionId) updateControl({ canvas_width: canvas.width });
    updateDisplay();
}

window.addEventListener('resize', resizeCanvas);

/* ------------------------------------------------------------------- api */

async function api(path, options) {
    const res = await fetch(path, options);
    if (!res.ok) throw new Error(`${path}: ${res.status}`);
    return res.json();
}

function updateControl(params) {
    if (!sessionId) return Promise.resolve();
    return fetch(`/control/${sessionId}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(params)
    }).catch(e => console.error('control failed', e));
}

// gestures fire at pointer-move rate: coalesce them into <=20 requests/s
let pendingParams = {};
let controlTimer = null;
function scheduleControl(params) {
    Object.assign(pendingParams, params);
    if (controlTimer !== null) return;
    controlTimer = setTimeout(() => {
        controlTimer = null;
        const payload = pendingParams;
        pendingParams = {};
        updateControl(payload);
    }, 50);
}

async function applySettings(params) {
    try {
        const body = currentDeviceId ? { device_id: currentDeviceId, ...params } : params;
        const data = await api('/api/settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        if (data.status_detail) applyStatus(data.status_detail);
    } catch (e) {
        console.error('settings failed', e);
    }
}

function applyDevicesList(devices) {
    if (!Array.isArray(devices)) return;
    devicesList = devices;
    const fillDevSelect = (sel) => {
        if (!sel) return;
        const prev = sel.value;
        sel.innerHTML = '';
        devices.forEach((d) => {
            const opt = document.createElement('option');
            opt.value = d.id;
            const stateTag = d.connected === false ? ' (offline)' : '';
            opt.textContent = `${d.name || d.id}${stateTag}`;
            sel.appendChild(opt);
        });
        if (currentDeviceId && devices.some(d => d.id === currentDeviceId)) {
            sel.value = currentDeviceId;
        } else if (prev && devices.some(d => d.id === prev)) {
            sel.value = prev;
        }
    };
    fillDevSelect(deviceSelect);
    fillDevSelect(hwDeviceSelect);
    if (deviceSelect) {
        const wasHidden = deviceSelect.hidden;
        deviceSelect.hidden = devices.length <= 1;
        if (wasHidden !== deviceSelect.hidden && typeof browsdrUi !== 'undefined' && browsdrUi.relayout) {
            browsdrUi.relayout();
        }
    }
    if (hwRemoveBtn) hwRemoveBtn.hidden = devices.length <= 1;
}

async function switchDevice(deviceId) {
    if (!sessionId || !deviceId || deviceId === currentDeviceId) return;
    flushSavePrefs();
    try {
        const data = await api(`/api/session/${sessionId}/device`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ device_id: deviceId })
        });
        currentDeviceId = data.device_id;
        wfView = null;
        wfSnapView = null;
        wfRebuildKey = '';
        lastRow = null;
        specSmooth = null;
        autoRangeDone = false;
        firstFFTTime = null;
        hwFreqRange = null;
        wfCtx.fillStyle = '#0f1115';
        wfCtx.fillRect(0, 0, wfBuffer.width, wfBuffer.height);

        hwCenterFreq = data.center_freq;
        centerFreq = data.center_freq;
        demodFreq = data.demod_freq !== undefined ? data.demod_freq : data.center_freq;
        sampleRate = data.sample_rate;
        zoom = 1;
        actualSpan = sampleRate;
        if (zoomSlider) zoomSlider.value = 0;
        if (zoomDisplay) zoomDisplay.innerText = 'x1.0';
        if (demodFreqInput) demodFreqInput.value = Math.round(demodFreq);

        if (data.status_detail) applyStatus(data.status_detail);
        restoreDevicePrefs(currentDeviceId);
        scheduleSavePrefs();
        updateDisplay();
        if (audioStreaming) {
            stopAudioMSE();
            startAudioMSE();
        }
        const dev = devicesList.find(d => d.id === deviceId);
        if (typeof browsdrUi !== 'undefined' && browsdrUi.toast) {
            browsdrUi.toast(`Switched to ${dev ? dev.name : deviceId}`, 'ok');
        }
    } catch (e) {
        console.error('switchDevice failed', e);
        if (deviceSelect && currentDeviceId) deviceSelect.value = currentDeviceId;
        if (hwDeviceSelect && currentDeviceId) hwDeviceSelect.value = currentDeviceId;
    }
}

async function scanHardwareDevices() {
    if (!hwFoundSelect) return;
    try {
        const data = await api('/api/devices');
        const found = (data.devices || []).filter(d => d.driver !== 'audio');
        hwFoundSelect.innerHTML = '';
        if (!found.length) {
            const opt = document.createElement('option');
            opt.value = '';
            opt.textContent = 'No extra devices found';
            hwFoundSelect.appendChild(opt);
            if (hwAddBtn) hwAddBtn.disabled = true;
            return;
        }
        found.forEach((d) => {
            const parts = [];
            if (d.driver) parts.push(`driver=${d.driver}`);
            if (d.serial) parts.push(`serial=${d.serial}`);
            const markup = parts.join(',') || Object.entries(d).map(([k, v]) => `${k}=${v}`).join(',');
            const opt = document.createElement('option');
            opt.value = markup;
            opt.textContent = d.label || `${d.driver || 'sdr'} ${d.serial || ''}`.trim() || markup;
            hwFoundSelect.appendChild(opt);
        });
        if (hwAddBtn) hwAddBtn.disabled = false;
    } catch (e) {
        console.error('scanHardwareDevices failed', e);
    }
}

async function addHardwareDevice() {
    if (!hwFoundSelect || !hwFoundSelect.value) return;
    try {
        const markup = hwFoundSelect.value;
        const label = hwFoundSelect.options[hwFoundSelect.selectedIndex]?.textContent || markup;
        const data = await api('/api/devices/add', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ source: 'soapy', soapy_device: markup, name: label, persist: true })
        });
        if (data.workers) applyDevicesList(data.workers);
        if (data.device_id) await switchDevice(data.device_id);
    } catch (e) {
        console.error('addHardwareDevice failed', e);
    }
}

async function removeHardwareDevice() {
    if (!currentDeviceId || devicesList.length <= 1) return;
    try {
        const removing = currentDeviceId;
        const data = await api(`/api/devices/${encodeURIComponent(removing)}`, { method: 'DELETE' });
        if (data.workers) applyDevicesList(data.workers);
        const st = await api(`/api/status?session_id=${encodeURIComponent(sessionId || '')}`);
        if (st.device_id) currentDeviceId = st.device_id;
        applyStatus(st);
    } catch (e) {
        console.error('removeHardwareDevice failed', e);
    }
}

if (deviceSelect) deviceSelect.onchange = () => switchDevice(deviceSelect.value);
if (hwDeviceSelect) hwDeviceSelect.onchange = () => switchDevice(hwDeviceSelect.value);
if (hwScanBtn) hwScanBtn.onclick = () => scanHardwareDevices();
if (hwAddBtn) hwAddBtn.onclick = () => addHardwareDevice();
if (hwRemoveBtn) hwRemoveBtn.onclick = () => removeHardwareDevice();

function fillSelect(select, values, current, formatter) {
    select.innerHTML = '';
    (values || []).forEach(v => {
        const opt = document.createElement('option');
        opt.value = v;
        opt.innerText = formatter ? formatter(v) : v;
        select.appendChild(opt);
    });
    if (current !== undefined && current !== null) select.value = current;
}

function applyStatus(st) {
    if (!st) return;
    status = st;
    if (st.device_id) currentDeviceId = st.device_id;
    if (st.devices) applyDevicesList(st.devices);
    const dev = st.device || {};
    if (dev.sample_rate) sampleRate = dev.sample_rate;
    if (st.center_freq !== undefined && Math.abs(st.center_freq - hwCenterFreq) > 1) {
        hwCenterFreq = st.center_freq;
        centerFreq = st.center_freq;
    }

    deviceLabel.innerText = `${dev.driver || st.source || '?'} ${dev.hardware || ''} ${dev.stream_format ? '(' + dev.stream_format + ')' : ''}`.trim();

    const rates = (dev.sample_rates || []).filter(r => r >= 250e3 && r <= 20e6);
    if (rates.length) {
        fillSelect(sampleRateSelect, rates, String(Math.round(st.sample_rate || sampleRate)),
            r => formatSpan(Number(r)));
    } else {
        fillSelect(sampleRateSelect, [st.sample_rate], String(Math.round(st.sample_rate || sampleRate)),
            r => formatSpan(Number(r)));
    }

    const antennas = dev.antennas || [];
    fillSelect(antennaSelect, antennas.length ? antennas : ['-'], dev.antenna || (antennas[0] || '-'));
    antennaSelect.disabled = antennas.length <= 1;

    const bws = (dev.bandwidths || []);
    const bwValues = ['0'].concat(bws.map(b => String(Math.round(b))));
    fillSelect(bandwidthSelect, bwValues, String(Math.round(st.bandwidth || 0)),
        b => (Number(b) === 0 ? 'Auto' : formatSpan(Number(b))));

    const fr = (dev.frequency_range || [])[0];
    if (fr && fr.maximum > fr.minimum) {
        hwFreqRange = { minimum: fr.minimum, maximum: fr.maximum };
    }

    // crystal correction: the value lives in the worker, capability in the driver
    if (dev.frequency_correction_supported === false) {
        ppmSlider.disabled = true;
        ppmSlider.title = 'this driver has no ppm correction';
    } else {
        ppmSlider.disabled = false;
    }
    const ppm = st.frequency_correction !== undefined ? st.frequency_correction : dev.frequency_correction;
    if (ppm !== undefined && ppm !== null && Date.now() - ppmTouchTs > 3000) {
        ppmSlider.value = sliderFromPpm(ppm);
        ppmDisplay.innerText = formatPpm(ppm);
    }

    if (dev.gain) {
        gainRange = dev.gain;
        gainSlider.min = gainRange.min;
        gainSlider.max = gainRange.max;
        gainSlider.step = gainRange.step || 0.1;
        if (!gainAuto.checked) {
            gainSlider.value = gainRange.value;
            gainDisplay.innerText = `${Number(gainRange.value).toFixed(1)} dB`;
        }
        gainAuto.checked = String(st.gain_mode || 'auto') === 'auto';
    }

    document.getElementById('center-freq-input').value = Math.round(centerFreq);
    updateDisplay();
    if (typeof browsdrUi !== 'undefined' && browsdrUi.onRangeChange) {
        browsdrUi.onRangeChange();
    }
}

const PREFS_KEY = 'browSDR.prefs';
const DEV_PREFS_KEY = 'browSDR.devPrefs';
let prefsSaveReady = false;
let prefsSaveTimer = null;

function readStorageJson(key, fallback) {
    try {
        if (typeof localStorage === 'undefined') return fallback;
        const raw = localStorage.getItem(key);
        return raw ? JSON.parse(raw) : fallback;
    } catch (e) {
        return fallback;
    }
}

function writeStorageJson(key, value) {
    try {
        if (typeof localStorage === 'undefined') return;
        localStorage.setItem(key, JSON.stringify(value));
    } catch (e) { /* ignore */ }
}

function flushSavePrefs() {
    if (!prefsSaveReady) return;
    const fftEnableCb = document.getElementById('fft-enable-checkbox');
    writeStorageJson(PREFS_KEY, {
        deviceId: currentDeviceId,
        fftMin,
        fftMax,
        fftFps: (fftFpsSelect && Number(fftFpsSelect.value) >= 1) ? Number(fftFpsSelect.value) : 20,
        fftEnabled: fftEnableCb ? !!fftEnableCb.checked : true,
        denoise: !!denoiseOn,
        denoiseStrength,
    });
    if (currentDeviceId) {
        const all = readStorageJson(DEV_PREFS_KEY, {});
        all[currentDeviceId] = {
            demodFreq: Math.round(demodFreq),
            demodMode: demodModeSelect ? demodModeSelect.value : 'AM',
            demodBw: Math.round(demodBw),
            zoom,
            viewCenterFreq: Math.round(centerFreq),
        };
        writeStorageJson(DEV_PREFS_KEY, all);
    }
}

function scheduleSavePrefs() {
    if (!prefsSaveReady) return;
    if (prefsSaveTimer !== null) return;
    prefsSaveTimer = setTimeout(() => {
        prefsSaveTimer = null;
        flushSavePrefs();
    }, 150);
}

function restoreGlobalPrefs() {
    const p = readStorageJson(PREFS_KEY, null);
    if (!p || typeof p !== 'object') return;
    if (isFinite(p.fftMin) && isFinite(p.fftMax) && p.fftMax - p.fftMin >= 5) {
        fftMin = Number(p.fftMin);
        fftMax = Number(p.fftMax);
        if (fftMinInput) fftMinInput.value = fftMin;
        if (fftMaxInput) fftMaxInput.value = fftMax;
        autoRangeDone = true;
    }
    if (fftFpsSelect && isFinite(p.fftFps) && Number(p.fftFps) >= 1) {
        const v = String(Math.round(Number(p.fftFps)));
        if ([...fftFpsSelect.options].some(o => o.value === v)) fftFpsSelect.value = v;
    }
    const fftEnableCb = document.getElementById('fft-enable-checkbox');
    if (fftEnableCb && typeof p.fftEnabled === 'boolean') {
        fftEnableCb.checked = p.fftEnabled;
    }
    if (typeof p.denoise === 'boolean') denoiseOn = p.denoise;
    if (isFinite(p.denoiseStrength)) {
        denoiseStrength = Math.min(1, Math.max(0, Number(p.denoiseStrength)));
    }
    denoiseTouchTs = Date.now();
    updateDenoiseUi();
}

function restoreDevicePrefs(devId) {
    const fftEnableCb = document.getElementById('fft-enable-checkbox');
    const ctrl = {
        fft_enabled: fftEnableCb ? !!fftEnableCb.checked : true,
        fft_fps: (fftFpsSelect && Number(fftFpsSelect.value) >= 1) ? Number(fftFpsSelect.value) : 20,
        denoise: !!denoiseOn,
        denoise_strength: denoiseStrength,
    };
    const all = readStorageJson(DEV_PREFS_KEY, {});
    const dp = devId ? all[devId] : null;
    if (dp && typeof dp === 'object') {
        if (dp.demodMode && bwPresets[dp.demodMode] && demodModeSelect) {
            demodModeSelect.value = dp.demodMode;
            updateBwOptions(dp.demodMode, Number(dp.demodBw) || undefined);
            ctrl.demod_mode = demodModeSelect.value;
            ctrl.demod_bw = demodBw;
        }
        if (isFinite(dp.demodFreq)) {
            const lo = hwFreqRange ? hwFreqRange.minimum : 0;
            const hi = hwFreqRange ? hwFreqRange.maximum : 999999999999;
            demodFreq = Math.min(hi, Math.max(lo, Math.round(Number(dp.demodFreq))));
            if (demodFreqInput) demodFreqInput.value = demodFreq;
            ctrl.demod_freq = demodFreq;
        }
        applyStickyStep(true);
        if (isFinite(dp.zoom) && Number(dp.zoom) >= 1 && sampleRate > 0) {
            const z = Math.min(maxZoom(), Math.max(1, Number(dp.zoom)));
            const span = clampSpan(sampleRate / z);
            const lo = hwCenterFreq - sampleRate / 2 + span / 2;
            const hi = hwCenterFreq + sampleRate / 2 - span / 2;
            const targetC = isFinite(dp.viewCenterFreq) ? Number(dp.viewCenterFreq) : demodFreq;
            centerFreq = lo <= hi ? Math.round(Math.min(hi, Math.max(lo, targetC))) : hwCenterFreq;
            zoom = sampleRate / span;
            actualSpan = span;
            if (zoomSlider) zoomSlider.value = maxZoom() > 1 ? Math.log(zoom) / Math.log(maxZoom()) : 0;
            if (zoomDisplay) zoomDisplay.innerText = `x${zoom.toFixed(1)}`;
            ctrl.zoom = zoom;
            ctrl.view_center_freq = centerFreq;
        }
    }
    updateControl(ctrl);
}

async function register() {
    const saved = readStorageJson(PREFS_KEY, {});
    const qs = saved && saved.deviceId ? `?device_id=${encodeURIComponent(saved.deviceId)}` : '';
    const data = await api(`/register${qs}`);
    sessionId = data.session_id;
    if (data.device_id) currentDeviceId = data.device_id;
    hwCenterFreq = data.center_freq;
    centerFreq = data.center_freq;
    demodFreq = data.demod_freq !== undefined ? data.demod_freq : data.center_freq;
    sampleRate = data.sample_rate;
    actualSpan = sampleRate;
    if (data.devices) applyDevicesList(data.devices);
    if (data.status) applyStatus(data.status);

    applyStickyStep(true);
    restoreDevicePrefs(currentDeviceId);
    prefsSaveReady = true;
    scheduleSavePrefs();

    updateDisplay();
    startFFTStream();
    startEventStream();
    if (typeof syncDecoderStream === 'function') syncDecoderStream();
    resizeCanvas();
    requestAnimationFrame(resizeCanvas);
    scanHardwareDevices();
}

/* --------------------------------------------------------- fft transport */

class PacketParser {
    constructor(onPacket) {
        this.onPacket = onPacket;
        this.buffer = new Uint8Array(1024 * 256);
        this.ptr = 0;
        this.inEscape = false;
    }

    push(chunk) {
        for (let i = 0; i < chunk.length; i++) {
            const b = chunk[i];

            if (b === 0x7E) {                       // end of frame
                if (this.ptr > 0) this.onPacket(this.buffer.slice(0, this.ptr));
                this.ptr = 0;
                this.inEscape = false;
                continue;
            }
            if (b === 0x7D) {                       // escape
                this.inEscape = true;
                continue;
            }
            const val = this.inEscape ? (b ^ 0x20) : b;
            this.inEscape = false;
            if (this.ptr < this.buffer.length) {
                this.buffer[this.ptr++] = val;
            } else {
                this.ptr = 0;                       // overflow: drop frame
                this.inEscape = false;
            }
        }
    }
}

const spectrumBuffer = new Float32Array(8192);

let fftAbort = null;
let fftReconnectTimer = null;
let fftStreamGen = 0;

async function startFFTStream() {
    if (fftReconnectTimer) {
        clearTimeout(fftReconnectTimer);
        fftReconnectTimer = null;
    }
    if (fftAbort) {
        try { fftAbort.abort(); } catch (e) { /* ignore */ }
        fftAbort = null;
    }
    const gen = ++fftStreamGen;
    let retry = 0;
    const connect = async () => {
        if (gen !== fftStreamGen) return;
        const ac = typeof AbortController !== 'undefined' ? new AbortController() : null;
        fftAbort = ac;
        try {
            const response = await fetch(`/stream/fft_bin/${sessionId}`, ac ? { signal: ac.signal } : undefined);
            if (!response.ok) throw new Error(`stream ${response.status}`);
            const reader = response.body.getReader();
            const parser = new PacketParser(handleFFTPacket);
            retry = 0;
            for (; ;) {
                const { done, value } = await reader.read();
                if (done || gen !== fftStreamGen) break;
                parser.push(value);
            }
        } catch (e) {
            if (gen !== fftStreamGen || (e && e.name === 'AbortError')) return;
            console.error('FFT stream error:', e);
        } finally {
            if (gen === fftStreamGen) {
                const delay = Math.min(5000, 500 * Math.pow(2, retry++));
                fftReconnectTimer = setTimeout(connect, delay);
            }
        }
    };
    connect();
}

function decodeSpectrumDb(binData, outBuf) {
    if (!binData || binData.length < 2) return 0;
    const view = new DataView(binData.buffer, binData.byteOffset, binData.byteLength);
    const maxBins = outBuf.length;

    let prev = view.getInt16(0, false);
    outBuf[0] = prev / 10.0;
    let count = 1;
    let offset = 2;

    while (offset < binData.length && count < maxBins) {
        const b = binData[offset++];
        let delta;
        if (b < 128) {
            delta = (b >= 64) ? b - 128 : b;
        } else {
            if (offset >= binData.length) break;
            delta = ((b & 0x7F) << 8) | binData[offset++];
            if (delta >= 0x4000) delta -= 0x8000;
        }
        prev += delta;
        outBuf[count++] = prev / 10.0;
    }
    return count;
}

function handleFFTPacket(packet) {
    if (packet.length < 34) return;                 // header + at least one bin

    const dv = new DataView(packet.buffer, packet.byteOffset, packet.byteLength);
    const hwCenter = dv.getFloat64(0, true);
    const viewCenter = dv.getFloat64(8, true);
    const sRate = dv.getFloat64(16, true);
    const zoomVal = dv.getFloat32(24, true);
    const actSpan = dv.getFloat32(28, true);

    hwCenterFreq = hwCenter;
    sampleRate = sRate;
    // the server may recentre the hardware (filter vs analog bandwidth)
    const cfi = document.getElementById('center-freq-input');
    if (cfi && document.activeElement !== cfi && Number(cfi.value) !== hwCenter) {
        cfi.value = hwCenter;
    }
    // ignore the echoed view parameters for a moment after a pinch/wheel:
    // frames already in flight still describe the previous span
    if (performance.now() > gestureGuardUntil) {
        if (viewCenter !== centerFreq || zoomVal !== zoom || actSpan !== actualSpan) {
            // the view moved for us (another client, hardware change): move the
            // stored history with it, exactly like a gesture would
            beginHistoryTransform();
            centerFreq = viewCenter;
            compensateZoomDb(zoom, zoomVal);   // keep the trace where it is
            zoom = zoomVal;
            actualSpan = actSpan || sampleRate / zoom;
            updateDisplay();
        }
    }

    const count = decodeSpectrumDb(packet.subarray(32), spectrumBuffer);

    lastFFT = spectrumBuffer.subarray(0, count);
    smoothSpectrum(lastFFT);
    renderSpectrum(lastFFT);
    renderWaterfall(lastFFT);
    updateLevel(lastFFT);

    if (!firstFFTTime) firstFFTTime = Date.now();
    if (!autoRangeDone && Date.now() - firstFFTTime > 2000) {
        triggerAutoRange(specSmooth || lastFFT);
        autoRangeDone = true;
    }
}

/* ------------------------------------------------------- level readout */

const levelBar = document.getElementById('level-bar');
const levelText = document.getElementById('level-text');
let levelTs = 0;
let levelDb = -200;

/** RF edges (Hz) of the demodulator filter, as drawn on the spectrum. */
function passbandEdges() {
    const mode = demodModeSelect.value;
    if (mode === 'USB' || mode === 'SAM-U') return [demodFreq, demodFreq + demodBw];
    if (mode === 'LSB' || mode === 'SAM-L') return [demodFreq - demodBw, demodFreq];
    return [demodFreq - demodBw / 2, demodFreq + demodBw / 2];
}

/** Peak level inside the passband (fast attack, slow decay), 10 updates/s. */
function updateLevel(fft) {
    const now = performance.now();
    if (now - levelTs < 100) return;
    levelTs = now;
    if (!fft || !fft.length || !(actualSpan > 0)) return;
    const n = fft.length;
    const [lo, hi] = passbandEdges();
    const start = centerFreq - actualSpan / 2;
    let i0 = Math.floor((lo - start) / actualSpan * n);
    let i1 = Math.ceil((hi - start) / actualSpan * n);
    if (i1 < 0 || i0 > n - 1) {                 // passband not in the view
        if (levelText) levelText.textContent = '--';
        if (levelBar) levelBar.style.width = '0%';
        return;
    }
    i0 = Math.max(0, i0);
    i1 = Math.max(i0, Math.min(n - 1, i1));
    let peak = -Infinity;
    for (let i = i0; i <= i1; i++) if (fft[i] > peak) peak = fft[i];
    levelDb = (peak > levelDb || levelDb < -150) ? peak : levelDb + (peak - levelDb) * 0.25;
    if (levelText) levelText.textContent = `${levelDb.toFixed(0)} dB`;
    if (levelBar) {
        const frac = Math.min(1, Math.max(0, (levelDb - fftMin) / Math.max(1, fftMax - fftMin)));
        levelBar.style.width = (frac * 100).toFixed(0) + '%';
    }
}

function triggerAutoRange(fft) {
    if (!fft || !fft.length) return;
    let sum = 0;
    let max = -200;
    for (let i = 0; i < fft.length; i++) {
        sum += fft[i];
        if (fft[i] > max) max = fft[i];
    }
    const avg = sum / fft.length;
    fftMin = Math.round(avg - 6);   // fftMin/fftMax are already the shown range
    fftMax = Math.round(max + 3);
    fftMinInput.value = fftMin;
    fftMaxInput.value = fftMax;
    scheduleSavePrefs();
}

/* ------------------------------------------------------------- rendering */

/* Perceptually uniform Material dark-slate palette generated in Oklab/Oklch
 * (strictly monotonic lightness L 0.177 -> 0.975, equal Oklab arc-length
 * steps, zero sRGB gamut clipping, anchored to UI surface/ok/warn tokens). */
function linearToSrgb(c) {
    const x = c < 0 ? 0 : (c > 1 ? 1 : c);
    return x <= 0.0031308 ? 12.92 * x : 1.055 * Math.pow(x, 1.0 / 2.4) - 0.055;
}

function oklabToRgb(L, a, b) {
    const l = Math.pow(L + 0.3963377774 * a + 0.2158037573 * b, 3);
    const m = Math.pow(L - 0.1055613458 * a - 0.0638541728 * b, 3);
    const s = Math.pow(L - 0.0894841775 * a - 1.2914855480 * b, 3);
    const rl = +4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s;
    const gl = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s;
    const bl = -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s;
    return [
        Math.round(linearToSrgb(rl) * 255),
        Math.round(linearToSrgb(gl) * 255),
        Math.round(linearToSrgb(bl) * 255),
    ];
}

function buildWaterfallLut() {
    const cPts = [[0.00, 0.009], [0.24, 0.078], [0.50, 0.115], [0.70, 0.108], [0.85, 0.116], [1.00, 0.017]];
    const hPts = [[0.00, 264.0], [0.24, 257.0], [0.50, 248.0], [0.70, 178.0], [0.85, 84.0], [1.00, 85.0]];
    const evalPts = (pts, u) => {
        for (let i = 1; i < pts.length; i++) {
            const [u0, v0] = pts[i - 1];
            const [u1, v1] = pts[i];
            if (u <= u1) {
                const s = (u - u0) / (u1 - u0);
                return v0 + (v1 - v0) * (s * s * (3.0 - 2.0 * s));
            }
        }
        return pts[pts.length - 1][1];
    };

    const nFine = 2048;
    const pts = new Array(nFine);
    const arc = new Float64Array(nFine);
    for (let i = 0; i < nFine; i++) {
        const u = i / (nFine - 1);
        const L = 0.177 + 0.798 * u;
        const C = evalPts(cPts, u);
        const h = evalPts(hPts, u) * (Math.PI / 180.0);
        pts[i] = [L, C * Math.cos(h), C * Math.sin(h)];
        if (i > 0) {
            const p0 = pts[i - 1];
            const p1 = pts[i];
            const dL = p1[0] - p0[0];
            const da = p1[1] - p0[1];
            const db = p1[2] - p0[2];
            arc[i] = arc[i - 1] + Math.sqrt(dL * dL + da * da + db * db);
        }
    }

    const totalArc = arc[nFine - 1];
    const lut = new Uint8Array(256 * 3);
    let j = 0;
    for (let idx = 0; idx < 256; idx++) {
        const target = (idx / 255.0) * totalArc;
        while (j + 1 < nFine && arc[j + 1] < target) j++;
        let lab;
        if (j + 1 < nFine) {
            const frac = (target - arc[j]) / Math.max(1e-12, arc[j + 1] - arc[j]);
            lab = [
                pts[j][0] + (pts[j + 1][0] - pts[j][0]) * frac,
                pts[j][1] + (pts[j + 1][1] - pts[j][1]) * frac,
                pts[j][2] + (pts[j + 1][2] - pts[j][2]) * frac,
            ];
        } else {
            lab = pts[nFine - 1];
        }
        const [r, g, b] = oklabToRgb(lab[0], lab[1], lab[2]);
        lut[idx * 3] = r;
        lut[idx * 3 + 1] = g;
        lut[idx * 3 + 2] = b;
    }
    return lut;
}

/* precomputed 256 entry colour lookup table */
const hotLut = buildWaterfallLut();

function getHotColor(v) {
    const i = Math.max(0, Math.min(255, v | 0)) * 3;
    return [hotLut[i], hotLut[i + 1], hotLut[i + 2]];
}

/* ------------------------------------------------ waterfall history moves */

function viewMapping() {
    return {
        center: centerFreq,
        span: actualSpan,
        max: fftMax,
        range: Math.max(1e-6, fftMax - fftMin),
    };
}

/**
 * Where the pixels of view ``prev`` have to be drawn in view ``next``.
 *
 * Only the *frequency* axis is mapped onto the heat map: pan is a horizontal
 * translation, zoom a horizontal scale.  The waterfall's vertical axis is
 * time, so dB changes (pan or zoom of the level axis) must never move the
 * stored history - they only affect the colour mapping of new rows.
 */
function historyTransform(prev, next, w) {
    return {
        xScale: prev.span / next.span,
        dx: ((prev.center - prev.span / 2) - (next.center - next.span / 2)) / next.span * w,
        yScale: 1,
        dy: 0,
    };
}

/** Start (or continue) a pan/zoom chain; snapshots the image once. */
function beginHistoryTransform() {
    const now = performance.now();
    const active = wfSnapView !== null && now <= wfTransformUntil;
    wfTransformUntil = now + 250;
    const w = wfBuffer.width;
    const h = wfBuffer.height;
    if (active || !wfView || w < 2 || h < 2) return;

    if (wfSnapshot.width !== w) wfSnapshot.width = w;
    if (wfSnapshot.height !== h) wfSnapshot.height = h;
    wfSnapshotCtx.globalCompositeOperation = 'copy';
    wfSnapshotCtx.drawImage(wfBuffer, 0, 0);
    wfSnapView = { ...wfView };
    wfRebuildKey = '';
}

function transformActive() {
    return wfSnapView !== null && performance.now() <= wfTransformUntil;
}

/** Redraw the snapshot on the current axes (single resample from the original). */
function rebuildFromSnapshot() {
    const w = wfBuffer.width;
    const h = wfBuffer.height;
    if (!wfSnapView || w < 2 || h < 2) return;

    const key = `${centerFreq}|${actualSpan}|${fftMax}|${fftMin}`;
    if (key === wfRebuildKey) return;
    wfRebuildKey = key;

    const t = historyTransform(wfSnapView, viewMapping(), w);
    // pure pans snap to whole pixels, so a long drag does not smear the image
    const dx = Math.abs(t.xScale - 1) < 1e-3 ? Math.round(t.dx) : t.dx;

    wfCtx.globalCompositeOperation = 'copy';
    wfCtx.fillStyle = '#0f1115';
    wfCtx.fillRect(0, 0, w, h);
    wfCtx.globalCompositeOperation = 'source-over';
    // vertical extent unchanged: rows stay where they are, only time scrolls
    wfCtx.drawImage(wfSnapshot, 0, 0, w, h, dx, 0, w * t.xScale, h);
}

function putTopRow() {
    if (!lastRow || lastRow.width !== wfBuffer.width) return;
    wfCtx.putImageData(lastRow, 0, 0);
}

let rowImage = null;

function buildRow(fft) {
    const w = wfBuffer.width;
    if (!rowImage || rowImage.width !== w) rowImage = new ImageData(w, 1);
    const row = rowImage;
    const data = row.data;
    const range = Math.max(1e-6, fftMax - fftMin);
    const scale = 255 / range;
    const n = fft.length;

    for (let x = 0; x < w; x++) {
        const i = Math.min(n - 1, Math.floor(x * n / w));
        let v = ((fft[i] - fftMin) * scale) | 0;
        if (v < 0) v = 0; else if (v > 255) v = 255;
        const o = v * 3;
        const p = x * 4;
        data[p] = hotLut[o];
        data[p + 1] = hotLut[o + 1];
        data[p + 2] = hotLut[o + 2];
        data[p + 3] = 255;
    }
    return row;
}

function renderWaterfall(fft) {
    const w = wfBuffer.width;
    const h = wfBuffer.height;
    if (w < 1 || h < 1) return;

    if (fft && fft.length) lastRow = buildRow(fft);
    if (!lastRow) return;

    if (transformActive()) {
        // panning/zooming: history is the snapshot re-mapped onto the new axes
        rebuildFromSnapshot();
        putTopRow();
    } else {
        wfSnapView = null;
        // normal operation: scroll down one row and add the newest on top
        wfCtx.globalCompositeOperation = 'copy';
        wfCtx.drawImage(wfBuffer, 0, 1);
        wfCtx.globalCompositeOperation = 'source-over';
        putTopRow();
    }
    wfView = viewMapping();

    ctx.drawImage(wfBuffer, 0, 0);
}

/** Repaint during a gesture (no new spectrum row yet). */
function redrawWaterfall() {
    if (!transformActive()) return;
    rebuildFromSnapshot();
    putTopRow();
    wfView = viewMapping();
    ctx.drawImage(wfBuffer, 0, 0);
}

function drawFrequencyScale() {
    const wLogical = scaleCanvas.clientWidth;
    const mobile = isMobileViewport();
    const sh = scaleHeight();
    sctx.clearRect(0, 0, wLogical, sh);
    sctx.fillStyle = '#0f1115';
    sctx.fillRect(0, 0, wLogical, sh);

    // ticks and frequency labels only (band ribbon lives on top of spectrum)
    const y0 = 0;
    sctx.strokeStyle = 'rgba(148, 163, 184, 0.42)';
    sctx.fillStyle = '#a8aebc';
    sctx.font = `500 ${mobile ? '13.5px' : '12.5px'} ${CANVAS_FONT_MONO}`;
    sctx.textAlign = 'center';

    const span = actualSpan;
    const startFreq = centerFreq - span / 2;
    const endFreq = centerFreq + span / 2;
    const targetTicks = Math.max(3, Math.floor(wLogical / (mobile ? 130 : TICK_PX)));
    const interval = getNiceInterval(span, targetTicks);
    const firstTick = Math.ceil(startFreq / interval) * interval;

    sctx.beginPath();
    sctx.moveTo(0, y0 + 0.5);
    sctx.lineTo(wLogical, y0 + 0.5);
    sctx.stroke();

    for (let f = firstTick; f <= endFreq; f += interval) {
        if (f < 0) continue;                       // below 0 Hz is only an alias
        const x = ((f - startFreq) / span) * wLogical;
        if (x < -10 || x > wLogical + 10) continue;
        sctx.beginPath();
        sctx.moveTo(x, y0);
        sctx.lineTo(x, y0 + 5);
        sctx.stroke();
        sctx.fillText(formatScaleFreq(f), x, y0 + (mobile ? 21 : 19));
    }
}

/* ---------------------------------------------------------- band plan */


function bandColor(type) {
    return BAND_COLORS[type] || BAND_COLORS.other || '#64748b';
}

function setBandAutoMode(on) {
    bandAutoMode = !!on;
    try { localStorage.setItem(BAND_AUTO_MODE_KEY, on ? '1' : '0'); } catch (e) { /* ignore */ }
}

/** Draw the allocations as semi-transparent lanes at the top of the spectrum. */
function drawBandRibbon(w) {
    const span = actualSpan;
    if (!span || typeof layoutBandLanes !== 'function') { ribbonLayout = []; return; }
    const start = centerFreq - span / 2;
    bandRibbonView = { start, span, width: w };
    ribbonLayout = layoutBandLanes(start, start + span, w, RIBBON_LANES, BAND_PLAN_DATA);
    if (!ribbonLayout.length) return;

    const mobile = isMobileViewport();
    tctx.save();
    tctx.font = `500 ${mobile ? '11.5px' : '11px'} ${CANVAS_FONT_MONO}`;
    tctx.textAlign = 'center';
    tctx.textBaseline = 'middle';
    const measure = (t) => (tctx.measureText ? tctx.measureText(t).width : 0) || 0;
    for (const it of ribbonLayout) {
        const y = 2 + it.lane * (LANE_H + 1);
        const bw = it.x2 - it.x1;
        const col = bandColor(it.band.type);
        tctx.globalAlpha = 0.20;
        tctx.fillStyle = col;
        tctx.fillRect(it.x1, y, bw, LANE_H);
        // solid edge caps: where a bar is cut off by the view they are left out
        tctx.globalAlpha = 0.72;
        if (!it.clippedL) tctx.fillRect(it.x1, y, 2, LANE_H);
        if (!it.clippedR) tctx.fillRect(it.x2 - 2, y, 2, LANE_H);
        if (bw > 24) {
            const label = fitBandLabel(it.band, bw - 8, measure);
            if (label) {
                tctx.globalAlpha = 0.85;
                tctx.fillStyle = '#f8fafc';
                tctx.fillText(label, (it.x1 + it.x2) / 2, y + LANE_H / 2 + 0.5);
            }
        }
    }
    tctx.restore();
}

/** Mode / filter suggested by the most specific allocation at ``freq``. */
function bandHintAt(freq) {
    if (typeof bandsAt !== 'function') return null;
    return bandsAt(freq, BAND_PLAN_DATA).find(b => b.mode) || null;
}

function applyBandHint(band) {
    if (!band || !band.mode) return;
    if (demodModeSelect.value !== band.mode) {
        demodModeSelect.value = band.mode;
        demodModeSelect.onchange();
    }
    const list = bwPresets[band.mode] || [];
    if (band.bw && list.includes(band.bw) && Math.round(demodBw) !== band.bw) {
        demodBwSelect.value = String(band.bw);
        demodBwSelect.onchange();
    }
}

function bandRibbonFreq(event) {
    if (!bandRibbonView) return null;
    const rect = spectrumCanvas.getBoundingClientRect();
    if (!rect.width) return null;
    const x = event.clientX - rect.left;
    return bandRibbonView.start + (x / rect.width) * bandRibbonView.span;
}

/** True when the pointer is in the band ribbon at the top of the spectrum. */
function inRibbon(event) {
    const rect = spectrumCanvas.getBoundingClientRect();
    const y = event.clientY - rect.top;
    return y >= 0 && y < RIBBON_H + 5;
}

function scaleFreq(event) {
    if (!(actualSpan > 0)) return null;
    const rect = scaleCanvas.getBoundingClientRect();
    if (!rect.width) return null;
    const x = event.clientX - rect.left;
    return (centerFreq - actualSpan / 2) + (x / rect.width) * actualSpan;
}

/** Drawn ribbon bar under the pointer, or most specific allocation at ``freq``. */
function ribbonBandAt(event, freq) {
    if (ribbonLayout.length) {
        const rect = spectrumCanvas.getBoundingClientRect();
        const x = event.clientX - rect.left;
        const y = event.clientY - rect.top;
        for (const it of ribbonLayout) {
            const top = 2 + it.lane * (LANE_H + 1);
            if (x >= it.x1 && x <= it.x2 && y >= top && y <= top + LANE_H) {
                return it.band;
            }
        }
    }
    if (freq !== null && typeof bandsAt === 'function') {
        return bandsAt(freq, BAND_PLAN_DATA)[0] || null;
    }
    return null;
}

function showBandTip(event, freq) {
    if (!bandTip) return;
    const b = ribbonBandAt(event, freq);
    if (!b) { bandTip.hidden = true; return; }
    bandTip.innerHTML = '';

    const row = document.createElement('div');
    row.className = 'tip-row';
    const dot = document.createElement('span');
    dot.className = 'tip-dot';
    dot.style.background = bandColor(b.type);
    const name = document.createElement('span');
    name.className = 'tip-name';
    name.textContent = b.name;
    row.appendChild(dot);
    row.appendChild(name);
    if (b.mode) {
        const mode = document.createElement('span');
        mode.className = 'tip-mode';
        mode.textContent = b.mode;
        row.appendChild(mode);
    }
    bandTip.appendChild(row);

    const range = document.createElement('div');
    range.className = 'tip-range';
    range.textContent = (typeof formatBandRange === 'function')
        ? formatBandRange(b.lo, b.hi)
        : `${formatBandFreq(b.lo)} – ${formatBandFreq(b.hi)}`;
    bandTip.appendChild(range);

    bandTip.hidden = false;
    const tipW = bandTip.offsetWidth || 220;
    const x = Math.min(event.clientX + 14, (window.innerWidth || 1200) - tipW - 10);
    bandTip.style.left = Math.max(4, x) + 'px';
    bandTip.style.top = (event.clientY + 18) + 'px';
}

function hideBandTip() {
    if (bandTip) bandTip.hidden = true;
}

spectrumCanvas.addEventListener('mousemove', (event) => {
    const freq = bandRibbonFreq(event);
    if (freq === null) return;
    if (inRibbon(event)) {
        const hit = !!ribbonBandAt(event, freq);
        spectrumCanvas.style.cursor = hit ? 'pointer' : 'crosshair';
        showBandTip(event, freq);
    } else {
        spectrumCanvas.style.cursor = 'crosshair';
        hideBandTip();
    }
});

spectrumCanvas.addEventListener('mouseleave', () => {
    hideBandTip();
    spectrumCanvas.style.cursor = 'crosshair';
});

/** Double click on a ribbon bar: zoom the view to that allocation. */
spectrumCanvas.addEventListener('dblclick', (event) => {
    const freq = bandRibbonFreq(event);
    if (freq === null || !inRibbon(event)) return;
    const band = ribbonBandAt(event, freq);
    if (!band) return;
    const span = Math.min(sampleRate, Math.max((band.hi - band.lo) * 1.1, 20000));
    applyView(span, (band.lo + band.hi) / 2);
});

scaleCanvas.addEventListener('click', (event) => {
    const freq = scaleFreq(event);
    if (freq !== null) setDemodFreq(snapTuneFreq(freq));
});

scaleCanvas.addEventListener('wheel', (event) => {
    event.preventDefault();
    setDemodFreq(demodFreq + (event.deltaY < 0 ? 1 : -1) * tuneStep);
}, { passive: false });

function renderSpectrum(fft) {
    const wLogical = spectrumCanvas.clientWidth;
    const hLogical = spectrumCanvas.clientHeight;
    tctx.clearRect(0, 0, wLogical, hLogical);

    const span = actualSpan;
    const startFreq = centerFreq - span / 2;
    const endFreq = centerFreq + span / 2;

    // frequency grid
    const mobile = isMobileViewport();
    const targetFTicks = Math.max(3, Math.floor(wLogical / (mobile ? 130 : TICK_PX)));
    const fInterval = getNiceInterval(span, targetFTicks);
    const firstFTick = Math.ceil(startFreq / fInterval) * fInterval;
    tctx.strokeStyle = 'rgba(148, 163, 184, 0.14)';
    tctx.lineWidth = 1;
    for (let f = firstFTick; f <= endFreq; f += fInterval) {
        if (f < 0) continue;
        const x = ((f - startFreq) / span) * wLogical;
        tctx.beginPath();
        tctx.moveTo(x, 0);
        tctx.lineTo(x, hLogical);
        tctx.stroke();
    }

    // dB grid
    const dBRange = Math.max(1, fftMax - fftMin);
    const aInterval = getNiceInterval(dBRange, Math.max(4, Math.floor(hLogical / 42)));
    const firstATick = Math.ceil(fftMin / aInterval) * aInterval;
    tctx.fillStyle = 'rgba(168, 174, 188, 0.84)';
    tctx.font = `500 ${mobile ? '13px' : '12px'} ${CANVAS_FONT_MONO}`;
    tctx.textAlign = 'left';
    for (let db = firstATick; db <= fftMax; db += aInterval) {
        const y = hLogical - ((db - fftMin) / dBRange) * hLogical;
        tctx.beginPath();
        tctx.strokeStyle = 'rgba(148, 163, 184, 0.14)';
        tctx.moveTo(0, y);
        tctx.lineTo(wLogical, y);
        tctx.stroke();
        tctx.fillText(db.toFixed(0), 4, y - 2);
    }

    // semi-transparent band-plan ribbon at the top of the spectrum
    drawBandRibbon(wLogical);

    // trace (smoothed heights; the waterfall uses the raw bins)
    const trace = (specSmooth && fft && specSmooth.length === fft.length)
        ? specSmooth : fft;
    if (trace && trace.length > 0) {
        tctx.beginPath();
        tctx.strokeStyle = '#8ab4f8';
        tctx.lineWidth = 1.5;
        const n = trace.length;
        for (let i = 0; i < n; i++) {
            const x = (i / (n - 1)) * wLogical;
            const y = hLogical - ((trace[i] - fftMin) / dBRange) * hLogical;
            if (i === 0) tctx.moveTo(x, y);
            else tctx.lineTo(x, y);
        }
        tctx.stroke();

        tctx.lineTo(wLogical, hLogical);
        tctx.lineTo(0, hLogical);
        tctx.closePath();
        tctx.fillStyle = 'rgba(138, 180, 248, 0.13)';
        tctx.fill();
    }

    // demodulator passband overlay
    const [dStart, dEnd] = passbandEdges();
    const x1 = ((dStart - startFreq) / span) * wLogical;
    const x2 = ((dEnd - startFreq) / span) * wLogical;

    // USB/LSB/SAM-U/SAM-L are one-sided in frequency; AM/SAM/DSB/CW/NFM/WFM/RAW
    // are symmetric.  Draw that passband over the full canvas height; the
    // tuner centre is the demodulator frequency and gets a distinct colour.
    tctx.fillStyle = 'rgba(138, 180, 248, 0.16)';
    tctx.fillRect(x1, 0, x2 - x1, hLogical);

    const cx = ((demodFreq - startFreq) / span) * wLogical;
    tctx.fillStyle = '#f0c36d';
    tctx.fillRect(cx - 1, 0, 2, hLogical);

    drawSpectrumBookmarks(startFreq, endFreq, span, wLogical, hLogical);
}

let bookmarkHits = [];

function drawSpectrumBookmarks(startFreq, endFreq, span, wLogical, hLogical) {
    bookmarkHits = [];
    if (typeof browsdrUi === 'undefined' || !browsdrUi.getBookmarks || !(span > 0)) return;
    const list = browsdrUi.getBookmarks()
        .filter(b => b && isFinite(b.freq) && b.freq >= startFreq && b.freq <= endFreq)
        .sort((a, b) => a.freq - b.freq);
    if (!list.length) return;

    const mobile = isMobileViewport();
    const fontSize = mobile ? 13 : 12;
    const rowH = mobile ? 22 : 20;
    const rowGap = 4;
    const rowEnds = [-Infinity, -Infinity, -Infinity];
    const measure = (txt) => {
        const m = tctx.measureText ? tctx.measureText(txt) : null;
        return (m && typeof m.width === 'number') ? m.width : txt.length * 7.5;
    };

    tctx.save();
    tctx.font = `500 ${fontSize}px ${CANVAS_FONT_MONO}`;
    tctx.textBaseline = 'middle';
    tctx.textAlign = 'left';

    for (const bm of list) {
        const bx = ((bm.freq - startFreq) / span) * wLogical;
        tctx.strokeStyle = 'rgba(240, 195, 109, 0.55)';
        tctx.lineWidth = 1;
        if (tctx.setLineDash) tctx.setLineDash([4, 3]);
        tctx.beginPath();
        tctx.moveTo(bx, 0);
        tctx.lineTo(bx, hLogical);
        tctx.stroke();
        if (tctx.setLineDash) tctx.setLineDash([]);

        const rawName = String(bm.name || formatScaleFreq(bm.freq));
        const label = '\u2605 ' + (rawName.length > 20 ? rawName.slice(0, 19) + '\u2026' : rawName);
        const tw = measure(label);
        const pw = tw + 10;
        const px = Math.min(Math.max(4, bx - pw / 2), Math.max(4, wLogical - pw - 4));

        let row = -1;
        for (let r = 0; r < rowEnds.length; r++) {
            if (rowEnds[r] + 4 <= px) {
                row = r;
                break;
            }
        }
        if (row < 0) continue;
        rowEnds[row] = px + pw;
        const py = RIBBON_H + 6 + row * (rowH + rowGap);

        tctx.fillStyle = 'rgba(22, 24, 30, 0.88)';
        tctx.fillRect(px, py, pw, rowH);
        tctx.strokeStyle = 'rgba(240, 195, 109, 0.75)';
        tctx.lineWidth = 1;
        tctx.strokeRect(px + 0.5, py + 0.5, pw - 1, rowH - 1);
        tctx.fillStyle = '#fde047';
        tctx.fillText(label, px + 5, py + rowH / 2 + 0.5);

        bookmarkHits.push({ x1: px, y1: py, x2: px + pw, y2: py + rowH, bm });
    }
    tctx.restore();
}

function updateDisplay() {
    redrawWaterfall();
    const centerEl = document.getElementById('center-freq-display');
    if (centerEl) centerEl.innerText = formatFreq(centerFreq);
    const demodEl = document.getElementById('demod-freq-display');
    if (demodEl) demodEl.innerText = `Demod: ${formatFreq(demodFreq)}`;
    if (spanDisplay) spanDisplay.innerText = `Span: ${formatSpan(actualSpan)}`;
    const mobileStatus = document.getElementById('mobile-status');
    if (mobileStatus) mobileStatus.innerText = formatFreq(demodFreq);

    drawFrequencyScale();
    renderSpectrum(lastFFT);
    renderFab(false);
    if (typeof browsdrUi !== 'undefined' && browsdrUi.onTune) browsdrUi.onTune();
}

/* -------------------------------------------------------------- controls */

const bwPresets = {
    'AM': [3000, 6000, 9000, 12000],
    'SAM': [3000, 6000, 9000, 12000],
    'SAM-U': [2400, 3000, 4500, 6000],
    'SAM-L': [2400, 3000, 4500, 6000],
    'DSB': [3000, 5000, 6000, 9000],
    'USB': [1800, 2400, 2700, 3000, 3200],
    'LSB': [1800, 2400, 2700, 3000, 3200],
    'CW': [250, 500, 1000],
    'NFM': [12500, 15000, 25000],
    'WFM': [180000, 200000, 250000],
    'RAW': [24000, 48000, 96000, 192000, 384000],
    'PSK31': [250, 500, 1000],
    'RTTY': [500, 1000, 2400],
};

/* ------------------------------------------------------- sticky tuning */

//: remember the switch / manual step across reloads
const STICKY_KEY = 'browSDR.stickyTuning';
const TUNE_STEP_KEY = 'browSDR.tuneStep';
let stickyTuning = true;
try { stickyTuning = localStorage.getItem(STICKY_KEY) !== '0'; } catch (e) { /* ignore */ }
if (stickyTuningCheckbox) stickyTuningCheckbox.checked = stickyTuning;

/** Medium-wave broadcast band (Hz). */
function isMwFreq(freq) {
    return freq >= 530000 && freq <= 1710000;
}

function isAmMode(mode) {
    return mode === 'AM' || mode === 'SAM' || mode === 'SAM-U' || mode === 'SAM-L';
}

/** Default tuning step for a mode, with the AM/SAM MW exception. */
function stickyStep(mode, freq) {
    if (isAmMode(mode)) return isMwFreq(freq) ? 9000 : 5000;
    if (mode === 'PSK31' || mode === 'RTTY') return 100;
    if (mode === 'USB' || mode === 'LSB' || mode === 'DSB' || mode === 'CW') return 1000;
    if (mode === 'WFM') return 100000;
    if (mode === 'NFM') return 12500;
    return 1000;                    // RAW
}

let tuneStep = 1000;
try {
    const saved = parseInt(localStorage.getItem(TUNE_STEP_KEY), 10);
    if (Number.isFinite(saved) && saved > 0) tuneStep = saved;
} catch (e) { /* ignore */ }
if (tuneStepSelect) {
    tuneStepSelect.value = String(tuneStep);
    if (tuneStepSelect.value !== String(tuneStep)) {
        tuneStep = parseInt(tuneStepSelect.value, 10) || 1000;
        tuneStepSelect.value = String(tuneStep);
    }
}

function setTuneStep(step, save = false) {
    tuneStep = Math.max(1, Math.round(Number(step) || 1));
    if (tuneStepSelect) tuneStepSelect.value = String(tuneStep);
    if (save) {
        try {
            localStorage.setItem(TUNE_STEP_KEY, String(tuneStep));
        } catch (e) { /* ignore */ }
    }
}

/** Apply the current mode/band step.  Returns true if the step changed. */
function applyStickyStep(force = false) {
    if (!stickyTuning) return false;
    const def = stickyStep(demodModeSelect.value, demodFreq);
    if (!force && def === tuneStep) return false;
    setTuneStep(def, false);
    return true;
}

/** Re-apply the AM/SAM step when tuning crosses the MW boundary. */
function applyStickyStepBand(oldFreq) {
    if (!stickyTuning) return false;
    const mode = demodModeSelect.value;
    if (!isAmMode(mode)) return false;
    if (isMwFreq(oldFreq) === isMwFreq(demodFreq)) return false;
    return applyStickyStep(true);
}

function snapTuneFreq(freq) {
    if (!(tuneStep > 0)) return Math.round(freq);
    return Math.round(freq / tuneStep) * tuneStep;
}

if (tuneStepSelect) {
    tuneStepSelect.onchange = () => {
        setTuneStep(parseInt(tuneStepSelect.value, 10), true);
    };
}

if (stickyTuningCheckbox) {
    stickyTuningCheckbox.onchange = () => {
        stickyTuning = stickyTuningCheckbox.checked;
        try {
            localStorage.setItem(STICKY_KEY, stickyTuning ? '1' : '0');
        } catch (e) { /* ignore */ }
        if (stickyTuning) applyStickyStep(true);
    };
}

let browserAudioRate = null;

function getBrowserAudioRate() {
    if (browserAudioRate) return browserAudioRate;
    const AudioCtx = (typeof window !== 'undefined') && (window.AudioContext || window.webkitAudioContext);
    if (!AudioCtx) return null;
    try {
        const tmp = new AudioCtx();
        if (tmp && tmp.sampleRate > 0) browserAudioRate = tmp.sampleRate;
        if (tmp && typeof tmp.close === 'function') tmp.close().catch(() => {});
    } catch (e) { /* ignore */ }
    return browserAudioRate;
}

function updateBwOptions(mode, keep) {
    const list = bwPresets[mode] || [9000];
    const maxRate = mode === 'RAW' ? getBrowserAudioRate() : null;
    const usable = maxRate ? list.filter(bw => bw <= maxRate) : list;
    const allowed = usable.length ? usable : [list[0]];
    demodBwSelect.innerHTML = '';
    list.forEach(bw => {
        const opt = document.createElement('option');
        opt.value = bw;
        opt.innerText = bw >= 1000 ? (bw / 1000) + ' kHz' : bw + ' Hz';
        if (maxRate && bw > maxRate) opt.disabled = true;
        demodBwSelect.appendChild(opt);
    });
    const def = (keep && allowed.includes(keep)) ? keep : allowed[Math.floor(allowed.length / 2)];
    demodBwSelect.value = def;
    demodBw = def;
}

demodModeSelect.onchange = () => {
    const mode = demodModeSelect.value;
    updateBwOptions(mode, demodBw);
    applyStickyStep(true);
    const ctrlPromise = updateControl({ demod_mode: mode, demod_bw: demodBw });
    if (stereoIndicator) stereoIndicator.innerText = 'Stereo: -';
    if (typeof updateDecoderModeTag === 'function') updateDecoderModeTag(mode);
    scheduleSavePrefs();
    updateDisplay();
    if (typeof updateRecordingUi === 'function') updateRecordingUi();
    if (audioStreaming && (mode === 'RAW') !== activeAudioRaw) {
        ctrlPromise.then(() => {
            if (!audioStreaming) return;
            stopAudioMSE();
            startAudioMSE();
        });
    }
};

demodBwSelect.onchange = () => {
    demodBw = parseInt(demodBwSelect.value, 10);
    const ctrlPromise = updateControl({ demod_bw: demodBw });
    scheduleSavePrefs();
    updateDisplay();
    if (audioStreaming && demodModeSelect.value === 'RAW') {
        ctrlPromise.then(() => {
            if (!audioStreaming) return;
            stopAudioMSE();
            startAudioMSE();
        });
    }
};

gainSlider.oninput = () => {
    const val = parseFloat(gainSlider.value);
    gainDisplay.innerText = `${val.toFixed(1)} dB`;
};

gainSlider.onchange = () => {
    gainAuto.checked = false;
    applySettings({ gain: parseFloat(gainSlider.value), auto_gain: false });
};

gainAuto.onchange = () => {
    if (gainAuto.checked) {
        applySettings({ auto_gain: true });
    } else {
        applySettings({ gain: parseFloat(gainSlider.value), auto_gain: false });
    }
};

sampleRateSelect.onchange = () => {
    applySettings({ sample_rate: Number(sampleRateSelect.value) });
};

antennaSelect.onchange = () => {
    applySettings({ antenna: antennaSelect.value });
};

bandwidthSelect.onchange = () => {
    applySettings({ bandwidth: Number(bandwidthSelect.value) });
};

/* --- crystal (ppm) correction -------------------------------------- */

/*
 * The slider is a taper, not the ppm value itself: position ±PPM_STEPS maps
 * to ppm by a square law, so one arrow-key press is a few hundredths of a ppm
 * next to zero (where everyone ends up hunting for the last few Hz) and ~0.4
 * ppm at the ends.  The API and config always carry the real ppm value.
 */
const PPM_MAX = 200;
const PPM_STEPS = 1000;

/** slider position (-1000..1000) -> ppm */
function ppmFromSlider(pos) {
    const p = Math.max(-PPM_STEPS, Math.min(PPM_STEPS, Number(pos) || 0));
    const u = p / PPM_STEPS;
    const ppm = Math.sign(u) * PPM_MAX * u * u;
    const abs = Math.abs(ppm);
    const q = abs < 0.1 ? 1000 : abs < 10 ? 100 : 10;   // 0.001 / 0.01 / 0.1 ppm
    return Math.round(ppm * q) / q;
}

/** ppm -> slider position (inverse of ppmFromSlider) */
function sliderFromPpm(ppm) {
    const n = Math.max(-PPM_MAX, Math.min(PPM_MAX, Number(ppm) || 0));
    const u = Math.sign(n) * Math.sqrt(Math.abs(n) / PPM_MAX);
    return Math.round(u * PPM_STEPS);
}

function formatPpm(v) {
    let n = Number(v) || 0;
    if (Math.abs(n) < 0.0005) n = 0;                // no "-0.000 ppm"
    if (n === 0) return '0 ppm';
    const abs = Math.abs(n);
    const digits = abs >= 10 ? 1 : abs >= 0.1 ? 2 : 3;   // fine values, fine labels
    return `${n > 0 ? '+' : ''}${n.toFixed(digits)} ppm`;
}

function setPpm(ppm, apply) {
    const n = Math.max(-PPM_MAX, Math.min(PPM_MAX, Number(ppm) || 0));
    ppmSlider.value = sliderFromPpm(n);
    ppmDisplay.innerText = formatPpm(n);
    ppmTouchTs = Date.now();
    if (apply) applySettings({ frequency_correction: n });
}

ppmSlider.oninput = () => {
    const n = ppmFromSlider(ppmSlider.value);
    ppmDisplay.innerText = formatPpm(n);
    ppmTouchTs = Date.now();
};
ppmSlider.onchange = () => setPpm(ppmFromSlider(ppmSlider.value), true);
document.getElementById('ppm-zero-btn').onclick = () => setPpm(0, true);

fftMinInput.oninput = () => {
    fftMin = Math.min(parseFloat(fftMinInput.value), fftMax - 5);
    fftMinInput.value = fftMin;
    scheduleSavePrefs();
    renderSpectrum(lastFFT);
};
fftMaxInput.oninput = () => {
    fftMax = Math.max(parseFloat(fftMaxInput.value), fftMin + 5);
    fftMaxInput.value = fftMax;
    scheduleSavePrefs();
    renderSpectrum(lastFFT);
};

document.getElementById('auto-range-btn').onclick = () => autoScaleFft();

/** Fit the level window to the current spectrum (AUTO in the quick panel). */
function autoScaleFft() {
    const fft = specSmooth || lastFFT;
    if (!fft || !fft.length) return;
    triggerAutoRange(fft);
    renderSpectrum(lastFFT);
}

zoomSlider.oninput = () => {
    applyZoom(Math.pow(maxZoom(), parseFloat(zoomSlider.value)), demodFreq);
};

/* ---------------------------------------------------- zoom + dB range */

function clamp01(v) {
    return v < 0 ? 0 : (v > 1 ? 1 : v);
}

//: must match MAX_FFT_INPUT in sdr_worker.py (IQ samples per FFT frame)
const MAX_FFT_INPUT = 1 << 21;
//: target resolution at maximum zoom
const TARGET_HZ_PER_BIN = 5;

function maxZoom() {
    const width = Math.max(64, Math.min(canvas.width, 8192));
    // zoom needed for TARGET_HZ_PER_BIN, bounded by the server sample budget
    const target = sampleRate / (TARGET_HZ_PER_BIN * width);
    const cap = MAX_FFT_INPUT / width;
    return Math.max(1, Math.min(target, cap));
}

function freqFromX(clientX, rect) {
    const u = (clientX - rect.left) / Math.max(1, rect.width);
    return centerFreq + (u - 0.5) * actualSpan;
}

function markGesture() {
    gestureGuardUntil = performance.now() + 400;
}

// gestures update at pointer rate; coalesce the canvas redraw to one frame
let renderQueued = false;
function requestRender() {
    if (renderQueued) return;
    renderQueued = true;
    requestAnimationFrame(() => {
        renderQueued = false;
        updateDisplay();
    });
}

function spanLimits() {
    return [sampleRate / maxZoom(), sampleRate];
}

function clampSpan(span) {
    const [lo, hi] = spanLimits();
    return Math.min(hi, Math.max(lo, span));
}

/**
 * Apply a view (span + centre) in one go.  Zoom and pan are deliberately not
 * separate operations here: a gesture always produces both, and this is the
 * only place that writes them, so the two can never fight each other.
 */
function applyView(span, centre) {
    if (!isFinite(span) || !isFinite(centre)) return;
    beginHistoryTransform();
    span = clampSpan(span);

    const lo = hwCenterFreq - sampleRate / 2 + span / 2;
    const hi = hwCenterFreq + sampleRate / 2 - span / 2;
    centre = lo <= hi ? Math.min(hi, Math.max(lo, centre)) : hwCenterFreq;

    const prevZoom = zoom;
    zoom = sampleRate / span;
    compensateZoomDb(prevZoom, zoom);
    actualSpan = span;
    centerFreq = Math.round(centre);
    zoomSlider.value = maxZoom() > 1 ? Math.log(zoom) / Math.log(maxZoom()) : 0;
    zoomDisplay.innerText = `x${zoom.toFixed(1)}`;

    markGesture();
    scheduleControl({ zoom: zoom, view_center_freq: centerFreq });
    scheduleSavePrefs();
    requestRender();
}

/** Zoom keeping ``anchorFreq`` pinned under the fingers/cursor. */
function applyZoom(newZoom, anchorFreq) {
    if (!isFinite(newZoom)) return;
    const z = Math.min(maxZoom(), Math.max(1, newZoom));
    const span = clampSpan(sampleRate / z);
    const span0 = actualSpan > 0 ? actualSpan : sampleRate;
    const u = isFinite(anchorFreq)
        ? (anchorFreq - (centerFreq - span0 / 2)) / span0
        : 0.5;
    const centre = isFinite(anchorFreq)
        ? anchorFreq - (u - 0.5) * span
        : centerFreq;
    applyView(span, centre);
}

function clampRange(range) {
    return Math.min(180, Math.max(5, range));
}

/** dB value shown at ``frac`` (0 = top = fftMax, 1 = bottom = fftMin). */
function dbAt(frac) {
    return fftMax - frac * (fftMax - fftMin);
}

/** Write the level window; ``topDb`` is the dB value at the top edge. */
function setDbWindow(topDb, range) {
    if (!isFinite(topDb)) return;
    // NOT a history transform: the vertical axis is time, the dB window only
    // changes the colour mapping of the rows drawn from now on
    range = clampRange(range);
    let hi = topDb;
    let lo = hi - range;
    if (hi > 50) { hi = 50; lo = hi - range; }
    if (lo < -200) { lo = -200; hi = lo + range; }

    fftMin = Math.round(lo * 10) / 10;
    fftMax = Math.round(hi * 10) / 10;
    fftMinInput.value = fftMin;
    fftMaxInput.value = fftMax;
    markGesture();
    scheduleSavePrefs();
    renderSpectrum(lastFFT);
}

/** Zoom the level axis around ``anchorFrac`` (0..1 from the top). */
function applyDbRange(newRange, anchorFrac) {
    if (!isFinite(newRange)) return;
    anchorFrac = clamp01(isFinite(anchorFrac) ? anchorFrac : 0.5);
    const range = clampRange(newRange);
    const anchorDb = dbAt(anchorFrac);
    setDbWindow(anchorDb + anchorFrac * range, range);
}

/* ------------------------------------------------------ one-finger drag */

/** Pan frequency (horizontal) or the dB window (vertical). */
/** Pan the frequency axis from a drag offset (fraction of the view width). */
function applyPanFreq(center0, dxFrac) {
    applyView(actualSpan, center0 - dxFrac * actualSpan);
}

/** Pan the level axis from a drag (the dB value under the finger follows it). */
function applyPanDb(anchorDb, range, frac) {
    setDbWindow(anchorDb + clamp01(frac) * range, range);
}

/* ------------------------------------------------------- gestures */

function tuneAt(clientX, rect) {
    const oldFreq = demodFreq;
    const raw = centerFreq + (clientX - rect.left) / Math.max(1, rect.width) * actualSpan
        - actualSpan / 2;
    demodFreq = snapTuneFreq(raw);
    demodFreqInput.value = demodFreq;
    applyStickyStepBand(oldFreq);
    scheduleControl({ demod_freq: demodFreq });
    scheduleSavePrefs();
    requestRender();
}

/**
 * Waterfall/spectrum direct manipulation:
 *   pinch horizontally    -> zoom (anchor stays under the fingers)
 *   pinch vertically      -> FFT dB range
 *   one-finger horizontal -> drag the view centre (pan)
 *   wheel / trackpad      -> zoom,  shift+wheel -> dB range
 *   tap / click           -> tune the demodulator
 */
function attachGestures(el) {
    const points = new Map();
    let mode = null;
    let tap = null;
    let pan0 = null;
    let pinch0 = null;
    const rectOf = () => el.getBoundingClientRect();

    el.style.touchAction = 'none';

    el.addEventListener('pointerdown', (e) => {
        if (e.pointerType === 'mouse' && e.button !== 0) return;
        try { el.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
        points.set(e.pointerId, { x: e.clientX, y: e.clientY });

        if (points.size === 1) {
            mode = 'tap';
            pan0 = null;
            tap = { x: e.clientX, y: e.clientY, moved: false };
        } else if (points.size === 2) {
            const [a, b] = [...points.values()];
            const rect = rectOf();
            mode = 'pinch';
            tap = null;
            const sepX = Math.abs(a.x - b.x);
            const sepY = Math.abs(a.y - b.y);
            const frac0 = clamp01(((a.y + b.y) / 2 - rect.top) / Math.max(1, rect.height));
            pinch0 = {
                // raw separations: a purely vertical/horizontal pinch has a
                // zero spread on the other axis, which must mean "no change"
                dx: sepX,
                dy: sepY,
                // 45 degree rule: the finger direction picks the axis
                axis: sepX >= sepY ? 'h' : 'v',
                span: actualSpan,
                range: fftMax - fftMin,
                // frequency + level under the fingers when the gesture started
                freq: freqFromX((a.x + b.x) / 2, rect),
                frac: frac0,
                anchorDb: dbAt(frac0),
            };
        }
    });

    el.addEventListener('pointermove', (e) => {
        if (!points.has(e.pointerId)) return;
        points.set(e.pointerId, { x: e.clientX, y: e.clientY });

        const rect = rectOf();
        if (mode === 'tap' && tap) {
            const dx = e.clientX - tap.x;
            const dy = e.clientY - tap.y;
            if (!tap.moved) {
                if (Math.hypot(dx, dy) <= 8) return;
                tap.moved = true;
                // strict 45 degree split between the two axes
                if (Math.abs(dx) >= Math.abs(dy)) {
                    mode = 'pan';
                    // anchor at the touch-down point so the whole drag counts
                    pan0 = { center: centerFreq, x: tap.x };
                } else {
                    mode = 'dbpan';
                    pan0 = {
                        y: tap.y,
                        range: fftMax - fftMin,
                        anchorDb: dbAt((tap.y - rect.top) / Math.max(1, rect.height)),
                    };
                }
            }
        }
        if (mode === 'pan' && pan0) {
            applyPanFreq(pan0.center, (e.clientX - pan0.x) / Math.max(1, rect.width));
            return;
        }
        if (mode === 'dbpan' && pan0) {
            const frac = (e.clientY - rect.top) / Math.max(1, rect.height);
            applyPanDb(pan0.anchorDb, pan0.range, frac);
            return;
        }
        if (mode !== 'pinch' || !pinch0 || points.size < 2) return;

        const [a, b] = [...points.values()];
        const mx = (a.x + b.x) / 2;
        const my = (a.y + b.y) / 2;
        if (pinch0.axis === 'h') {
            // horizontal pinch: spread zooms, midpoint drag pans - both at once
            const rx = pinch0.dx >= 16
                ? Math.max(0.25, Math.abs(a.x - b.x) / pinch0.dx) : 1;
            const span = clampSpan(pinch0.span / rx);
            const u = (mx - rect.left) / Math.max(1, rect.width);
            applyView(span, pinch0.freq - (u - 0.5) * span);
        } else {
            // vertical pinch: spread changes the dB range, midpoint drag pans
            // the level window; 5% dead zone so jitter does not wobble it
            const ry = pinch0.dy >= 16
                ? Math.max(0.25, Math.abs(a.y - b.y) / pinch0.dy) : 1;
            const dev = ry - 1;
            const eff = 1 + Math.sign(dev) * Math.max(0, Math.abs(dev) - 0.05);
            const range = clampRange(pinch0.range / (eff || 1));
            const frac = (my - rect.top) / Math.max(1, rect.height);
            setDbWindow(pinch0.anchorDb + clamp01(frac) * range, range);
        }
    });

    const finish = (e) => {
        if (!points.has(e.pointerId)) return;
        const wasTap = mode === 'tap' && tap && !tap.moved;
        points.delete(e.pointerId);

        if (points.size < 2) pinch0 = null;
        if (points.size === 0) {
            if (wasTap && e.type === 'pointerup') {
                const rect = rectOf();
                let hitBm = null;
                if (el === spectrumCanvas && bookmarkHits.length) {
                    const lx = e.clientX - rect.left;
                    const ly = e.clientY - rect.top;
                    hitBm = bookmarkHits.find(h => lx >= h.x1 && lx <= h.x2 && ly >= h.y1 && ly <= h.y2);
                }
                if (hitBm && typeof browsdrUi !== 'undefined' && browsdrUi.tuneTo) {
                    browsdrUi.tuneTo(hitBm.bm);
                } else {
                    if (el === spectrumCanvas && bandAutoMode && inRibbon(e)) {
                        const rFreq = bandRibbonFreq(e);
                        const band = ribbonBandAt(e, rFreq);
                        applyBandHint(band && band.mode ? band : (rFreq !== null ? bandHintAt(rFreq) : null));
                    }
                    tuneAt(e.clientX, rect);
                }
            }
            mode = null;
            tap = null;
            pan0 = null;
        } else {
            // one finger left after a pinch: never treat it as a tap
            mode = 'drag';
            tap = null;
        }
    };
    el.addEventListener('pointerup', finish);
    el.addEventListener('pointercancel', finish);

    el.addEventListener('wheel', (e) => {
        e.preventDefault();
        const rect = rectOf();
        const unit = e.deltaMode === 1 ? 16 : (e.deltaMode === 2 ? rect.height : 1);
        const dy = e.deltaY * unit;
        if (e.shiftKey) {
            const frac = clamp01((e.clientY - rect.top) / Math.max(1, rect.height));
            applyDbRange((fftMax - fftMin) * Math.exp(dy * 0.0015), frac);
        } else {
            // trackpad pinch (ctrl+wheel) and plain wheel both zoom
            applyZoom(zoom * Math.exp(-dy * 0.0025), freqFromX(e.clientX, rect));
        }
    }, { passive: false });
}

document.getElementById('set-center-btn').onclick = () => {
    const f = parseFloat(document.getElementById('center-freq-input').value);
    if (!isFinite(f)) return;
    const oldFreq = demodFreq;
    hwCenterFreq = f;
    centerFreq = f;
    updateControl({ center_freq: f, view_center_freq: f });
    // retune the demodulator with the hardware so the channel is followed
    demodFreq = f;
    applyStickyStepBand(oldFreq);
    updateControl({ demod_freq: f });
    updateDisplay();
};

document.getElementById('set-demod-btn').onclick = () => {
    const f = parseFloat(document.getElementById('demod-freq-input').value);
    if (!isFinite(f)) return;
    const oldFreq = demodFreq;
    demodFreq = f;
    applyStickyStepBand(oldFreq);
    updateControl({ demod_freq: f });
    scheduleSavePrefs();
    updateDisplay();
};

attachGestures(canvas);
attachGestures(spectrumCanvas);

document.getElementById('fft-enable-checkbox').onchange = (e) => {
    updateControl({ fft_enabled: e.target.checked });
    scheduleSavePrefs();
};

fftFpsSelect.onchange = () => {
    updateControl({ fft_fps: Number(fftFpsSelect.value) });
    scheduleSavePrefs();
};

/* ---------------------------------------------------------------- audio */

const audioPlayer = new Audio();
let sourceBuffer = null;
let mediaSource = null;
let bufferQueue = [];
let bufferStatusElement = null;
let audioObjectUrl = null;
let audioReader = null;
let audioStreaming = false;
let audioStopped = false;
let audioBuffering = false;
let activeAudioRaw = false;

/* lossless PCM playback (Web Audio API) for RAW IQ mode */
let pcmCtx = null;
let pcmGain = null;
let pcmNextTime = 0;
let pcmSources = [];
let pcmStreamRate = 48000;
let outputVolume = 1.0;
let outputMuted = false;

function setOutputVolume(volume, muted) {
    outputVolume = Math.min(1, Math.max(0, Number(volume) || 0));
    outputMuted = !!muted;
    if (pcmGain && pcmCtx) {
        pcmGain.gain.setValueAtTime(outputMuted ? 0 : outputVolume, pcmCtx.currentTime);
    }
}

/* server-side Wiener denoise (sidebar + bottom-right panel synced) */
const denoiseEnable = document.getElementById('denoise-enable');
const denoiseStrengthInput = document.getElementById('denoise-strength');
const denoiseStrengthValue = document.getElementById('denoise-strength-value');
const denoiseStrengthGroup = document.getElementById('denoise-strength-group');
const fabDenoiseEnable = document.getElementById('fab-denoise-enable');
const fabDenoiseStrengthInput = document.getElementById('fab-denoise-strength');
const fabDenoiseValue = document.getElementById('fab-denoise-value');
let denoiseOn = false;
let denoiseStrength = 1.0;
let denoiseTouchTs = 0;

function updateDenoiseUi() {
    if (denoiseEnable) denoiseEnable.checked = denoiseOn;
    if (fabDenoiseEnable) fabDenoiseEnable.checked = denoiseOn;
    if (denoiseStrengthInput) {
        denoiseStrengthInput.disabled = !denoiseOn;
        denoiseStrengthInput.value = String(denoiseStrength);
    }
    if (fabDenoiseStrengthInput) {
        fabDenoiseStrengthInput.disabled = !denoiseOn;
        fabDenoiseStrengthInput.value = String(denoiseStrength);
    }
    const pct = Math.round(denoiseStrength * 100) + '%';
    if (denoiseStrengthValue) denoiseStrengthValue.innerText = pct;
    if (fabDenoiseValue) fabDenoiseValue.innerText = pct;
    if (denoiseStrengthGroup) denoiseStrengthGroup.classList.toggle('muted', !denoiseOn);
}

function sendDenoise() {
    denoiseTouchTs = Date.now();
    updateControl({
        denoise: denoiseOn,
        denoise_strength: denoiseStrength,
    });
    scheduleSavePrefs();
}

function bindDenoisePair(chk, slider) {
    if (chk) {
        chk.onchange = () => {
            denoiseOn = chk.checked;
            denoiseTouchTs = Date.now();
            updateDenoiseUi();
            sendDenoise();
        };
    }
    if (slider) {
        slider.oninput = () => {
            denoiseStrength = parseFloat(slider.value);
            denoiseTouchTs = Date.now();
            updateDenoiseUi();
        };
        slider.onchange = () => sendDenoise();
    }
}
bindDenoisePair(denoiseEnable, denoiseStrengthInput);
bindDenoisePair(fabDenoiseEnable, fabDenoiseStrengthInput);
updateDenoiseUi();

/* ------------------------------------------------------- screen wake lock */

/*
 * Keep the display awake while audio plays.  The browser drops the lock
 * whenever the page is hidden, so it is re-taken on visibilitychange; and it
 * is only available in a secure context (https or localhost), where the whole
 * thing is a no-op.
 */
let wakeLock = null;
let wakeLockPending = false;

function syncWakeLock() {
    const wanted = audioStreaming && document.visibilityState !== 'hidden';

    if (wanted) {
        if (wakeLockPending || (wakeLock && !wakeLock.released)) return;
        if (typeof navigator === 'undefined' || !navigator.wakeLock) return;
        wakeLockPending = true;
        navigator.wakeLock.request('screen').then((lock) => {
            wakeLockPending = false;
            wakeLock = lock;
            lock.addEventListener('release', () => {
                if (wakeLock === lock) wakeLock = null;
            });
            // the user may have stopped the audio while we were acquiring
            if (!audioStreaming) syncWakeLock();
        }).catch(() => {
            wakeLockPending = false;
            wakeLock = null;
        });
        return;
    }

    if (wakeLock) {
        const lock = wakeLock;
        wakeLock = null;
        try {
            const p = lock.release();
            if (p && p.catch) p.catch(() => {});
        } catch (e) { /* already gone */ }
    }
}

document.addEventListener('visibilitychange', syncWakeLock);

/** Mirror the audio state on the sidebar and quick tune panel buttons. */
function setAudioUi() {
    const on = audioStreaming;
    if (fabAudioBtn) {
        fabAudioBtn.textContent = on ? 'STOP' : 'AUDIO';
        fabAudioBtn.classList.toggle('active', on);
    }
    const btn = document.getElementById('start-audio-btn');
    if (btn) {
        btn.innerText = on ? 'STOP AUDIO' : 'START AUDIO';
        btn.style.opacity = on ? '0.8' : '';
    }
    syncWakeLock();
}

// No speed changes, ever: playback is always 1x.  If the buffer drains below
// BUFFER_DEAD, pause and wait for it to refill to BUFFER_RESUME before
// resuming.  This keeps SSTV and other timing-sensitive decoders stable.
const BUFFER_DEAD = 0.45;
const BUFFER_RESUME = 0.90;
const BUFFER_MAX = 2.00;
const BUFFER_TARGET = 1.00;

let audioBufferTimer = null;

function tickAudioBuffer() {
    if (!audioStreaming) {
        updateBufferStatus(null);
        return;
    }
    if (activeAudioRaw) {
        if (!pcmCtx) {
            updateBufferStatus(null);
            return;
        }
        const bufferLength = Math.max(0, pcmNextTime - pcmCtx.currentTime);
        updateBufferStatus(bufferLength, audioBuffering ? 'waiting' : 'optimal', 1.0);
        return;
    }
    if (!audioPlayer || audioPlayer.buffered.length === 0) {
        updateBufferStatus(null);
        return;
    }
    const bufferedStart = audioPlayer.buffered.start(0);
    const bufferedEnd = audioPlayer.buffered.end(audioPlayer.buffered.length - 1);
    let bufferLength = bufferedEnd - audioPlayer.currentTime;

    if (bufferLength > BUFFER_MAX) {
        try {
            audioPlayer.currentTime = Math.max(bufferedStart, bufferedEnd - BUFFER_TARGET);
            bufferLength = bufferedEnd - audioPlayer.currentTime;
        } catch (e) { /* ignore */ }
    }
    if (sourceBuffer && !sourceBuffer.updating && audioPlayer.currentTime - bufferedStart > 12.0) {
        try {
            sourceBuffer.remove(bufferedStart, audioPlayer.currentTime - 4.0);
        } catch (e) { /* ignore */ }
    }

    if (audioBuffering) {
        if (bufferLength >= BUFFER_RESUME) {
            audioBuffering = false;
            audioPlayer.play().catch(err => console.error('resume failed', err));
        }
        updateBufferStatus(bufferLength, 'waiting', 1.0);
        return;
    }

    if (bufferLength < BUFFER_DEAD) {
        audioBuffering = true;
        audioPlayer.pause();
        updateBufferStatus(bufferLength, 'waiting', 1.0);
        return;
    }

    if (audioPlayer.playbackRate !== 1.0) audioPlayer.playbackRate = 1.0;
    updateBufferStatus(bufferLength, 'optimal', 1.0);
}

async function startAudioPCM() {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) {
        console.error('Web Audio API not supported in this browser');
        return;
    }

    try {
        const response = await fetch(`/audio/${sessionId}.pcm`);
        if (!response.ok || !response.body) throw new Error(`PCM stream ${response.status}`);
        if (audioStopped) return;

        const streamRate = Math.max(8000, Number(response.headers.get('X-Audio-Sample-Rate')) || 48000);
        const fmt = (response.headers.get('X-Audio-Format') || 's16le').toLowerCase();
        const isS16 = fmt !== 'f32le';
        const FRAME_BYTES = isS16 ? 4 : 8; // 2 channels * (int16 or float32)
        pcmStreamRate = streamRate;
        if (recording && recIsRaw) recSampleRate = streamRate;

        pcmCtx = new AudioCtx();
        if (pcmCtx.sampleRate > 0) browserAudioRate = pcmCtx.sampleRate;
        if (pcmCtx.state === 'suspended') {
            await pcmCtx.resume().catch(() => {});
        }
        if (demodModeSelect && demodModeSelect.value === 'RAW') {
            const prevBw = demodBw;
            updateBwOptions('RAW', demodBw);
            if (demodBw !== prevBw) {
                updateControl({ demod_bw: demodBw });
                updateDisplay();
            }
        }
        pcmGain = pcmCtx.createGain();
        pcmGain.gain.setValueAtTime(outputMuted ? 0 : outputVolume, pcmCtx.currentTime);
        pcmGain.connect(pcmCtx.destination);
        pcmNextTime = pcmCtx.currentTime + 0.35;
        audioBuffering = true;

        let decimate = 1;
        try {
            pcmCtx.createBuffer(2, 16, streamRate);
        } catch (e) {
            // Some browsers cap AudioBuffer sampleRate (e.g. 192 kHz)
            decimate = Math.max(2, Math.ceil(streamRate / 192000));
        }

        let carry = new Uint8Array(0);
        const pendingBuffers = [];
        let queuedSec = 0;

        const flushPending = () => {
            if (!pcmCtx || audioStopped) return;
            const now = pcmCtx.currentTime;
            if (pcmNextTime < now) pcmNextTime = now + 0.15;
            while (pendingBuffers.length > 0) {
                const abuf = pendingBuffers.shift();
                const src = pcmCtx.createBufferSource();
                src.buffer = abuf;
                src.connect(pcmGain);
                src.start(pcmNextTime);
                pcmNextTime += abuf.duration;
                pcmSources.push(src);
                src.onended = () => {
                    const idx = pcmSources.indexOf(src);
                    if (idx >= 0) pcmSources.splice(idx, 1);
                };
            }
        };

        const reader = response.body.getReader();
        audioReader = reader;
        for (; ;) {
            const { done, value } = await reader.read();
            if (done || audioStopped) break;
            const merged = new Uint8Array(carry.length + value.length);
            merged.set(carry, 0);
            merged.set(value, carry.length);
            const usable = Math.floor(merged.length / FRAME_BYTES) * FRAME_BYTES;
            carry = merged.subarray(usable);
            if (usable === 0) continue;

            const nFrames = usable / FRAME_BYTES;
            const aligned = merged.slice(0, usable);
            if (recording && recIsRaw) {
                if (isS16) {
                    recFeedChunk(aligned);
                } else {
                    const f32 = new Float32Array(aligned.buffer);
                    const i16 = new Int16Array(f32.length);
                    for (let i = 0; i < f32.length; i++) {
                        i16[i] = Math.max(-32768, Math.min(32767, Math.round(f32[i] * 32768)));
                    }
                    recFeedChunk(new Uint8Array(i16.buffer));
                }
            }
            const outFrames = decimate > 1 ? Math.floor(nFrames / decimate) : nFrames;
            if (outFrames <= 0) continue;
            const abuf = pcmCtx.createBuffer(2, outFrames, streamRate / decimate);
            const left = abuf.getChannelData(0);
            const right = abuf.getChannelData(1);
            if (isS16) {
                const i16 = new Int16Array(aligned.buffer);
                const scale = 1.0 / 32768.0;
                for (let i = 0; i < outFrames; i++) {
                    const j = i * decimate * 2;
                    left[i] = i16[j] * scale;
                    right[i] = i16[j + 1] * scale;
                }
            } else {
                const f32 = new Float32Array(aligned.buffer);
                for (let i = 0; i < outFrames; i++) {
                    const j = i * decimate * 2;
                    left[i] = f32[j];
                    right[i] = f32[j + 1];
                }
            }

            if (audioBuffering) {
                pendingBuffers.push(abuf);
                queuedSec += abuf.duration;
                if (queuedSec >= 0.45) {
                    audioBuffering = false;
                    pcmNextTime = pcmCtx.currentTime + 0.05;
                    flushPending();
                }
            } else {
                const lag = pcmNextTime - pcmCtx.currentTime;
                if (lag > 1.8) {
                    // drop incoming excess chunk instead of overlapping scheduled audio
                    continue;
                }
                pendingBuffers.push(abuf);
                flushPending();
            }
        }
    } catch (e) {
        if (!audioStopped) console.error('PCM fetch error:', e);
    }
}

async function startAudioMSE() {
    if (audioStreaming) return;
    audioStopped = false;
    audioBuffering = false;
    audioStreaming = true;
    activeAudioRaw = demodModeSelect && demodModeSelect.value === 'RAW';
    setAudioUi();
    if (!audioBufferTimer) {
        audioBufferTimer = setInterval(tickAudioBuffer, 100);
    }

    if (activeAudioRaw) {
        startAudioPCM();
        return;
    }

    audioPlayer.playbackRate = 1.0;

    mediaSource = new MediaSource();
    audioObjectUrl = URL.createObjectURL(mediaSource);
    audioPlayer.src = audioObjectUrl;

    mediaSource.addEventListener('sourceopen', async () => {
        if (audioStopped) return;
        const mime = 'audio/mpeg';
        if (!MediaSource.isTypeSupported(mime)) {
            console.error('MSE: audio/mpeg not supported by this browser');
            return;
        }
        sourceBuffer = mediaSource.addSourceBuffer(mime);
        sourceBuffer.mode = 'sequence';
        sourceBuffer.addEventListener('updateend', () => {
            if (bufferQueue.length > 0 && !sourceBuffer.updating) {
                try {
                    sourceBuffer.appendBuffer(bufferQueue.shift());
                } catch (e) {
                    console.error('appendBuffer failed', e);
                }
            }
        });

        try {
            const response = await fetch(`/audio/${sessionId}.mp3`);
            const reader = response.body.getReader();
            audioReader = reader;
            for (; ;) {
                const { done, value } = await reader.read();
                if (done || audioStopped) break;
                if (recording && !recIsRaw && value && value.length) {
                    recFeedChunk(value);
                }
                if (sourceBuffer.updating || bufferQueue.length > 0) {
                    // keep the queue bounded
                    if (bufferQueue.length > 100) bufferQueue.shift();
                    bufferQueue.push(value);
                } else {
                    sourceBuffer.appendBuffer(value);
                }
            }
            if (!audioStopped && mediaSource.readyState === 'open') mediaSource.endOfStream();
        } catch (e) {
            if (!audioStopped) console.error('MSE fetch error:', e);
        }
    });

    audioPlayer.play().catch(err => console.error('MSE playback start failed', err));
}

/** Tear the stream down and reset everything, so a restart works cleanly. */
function stopAudioMSE() {
    if (recording) stopRecording();
    if (audioBufferTimer) {
        clearInterval(audioBufferTimer);
        audioBufferTimer = null;
    }
    audioStopped = true;
    audioStreaming = false;
    audioBuffering = false;
    activeAudioRaw = false;
    setAudioUi();

    if (audioReader) {
        try { audioReader.cancel(); } catch (e) { /* already closed */ }
        audioReader = null;
    }
    if (pcmSources.length) {
        pcmSources.forEach((s) => { try { s.stop(); } catch (e) { /* ignore */ } });
        pcmSources = [];
    }
    if (pcmCtx) {
        try { pcmCtx.close(); } catch (e) { /* ignore */ }
        pcmCtx = null;
        pcmGain = null;
        pcmNextTime = 0;
    }
    audioPlayer.pause();
    audioPlayer.removeAttribute('src');
    try { audioPlayer.load(); } catch (e) { /* not supported everywhere */ }
    if (audioObjectUrl) {
        try { URL.revokeObjectURL(audioObjectUrl); } catch (e) { /* ignore */ }
        audioObjectUrl = null;
    }
    if (mediaSource && mediaSource.readyState === 'open') {
        try { mediaSource.endOfStream(); } catch (e) { /* ignore */ }
    }
    sourceBuffer = null;
    mediaSource = null;
    bufferQueue = [];
    updateBufferStatus(null);
}

function toggleAudioMse() {
    if (audioStreaming) stopAudioMSE();
    else startAudioMSE();
}

function updateBufferStatus(bufferLength, state = null, rate = 1.0) {
    if (!bufferStatusElement) bufferStatusElement = document.getElementById('buffer-status');
    if (!bufferStatusElement) return;
    if (bufferLength === null) {
        bufferStatusElement.innerHTML = '<span style="color: #6b7280;">No audio</span>';
        return;
    }
    let color = '#10b981';
    let icon = '●';
    if (state === 'waiting') { color = '#f59e0b'; icon = '⏸'; }
    const rateText = state === 'waiting' ? 'waiting · 1x' : '1.00x';
    bufferStatusElement.innerHTML = `
        <div style="display: flex; flex-direction: column; align-items: flex-end; line-height: 1.2;">
            <span style="color: ${color}; font-weight: 600;">${icon} ${bufferLength.toFixed(2)}s</span>
            <span style="color: #94a3b8; font-size: 0.7em;">${rateText}</span>
        </div>`;
}

document.getElementById('start-audio-btn').onclick = () => toggleAudioMse();

/* ----------------------------------------------------- browser recording */

const recToggleBtn = document.getElementById('rec-toggle-btn');
const recStatusEl = document.getElementById('rec-status');
const recListEl = document.getElementById('rec-list');
const recCountEl = document.getElementById('rec-count');

let recording = false;
let recIsRaw = false;
let recSampleRate = 48000;
let recChunks = [];
let recBytes = 0;
let recStartTs = 0;
let recStartFreq = 0;
let recStartMode = 'AM';
let recTimer = null;
let recordings = [];

function fmtBytes(n) {
    if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
    if (n >= 1024) return (n / 1024).toFixed(0) + ' KB';
    return n + ' B';
}

function fmtDuration(sec) {
    const s = Math.max(0, Math.floor(sec));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const pad = (v) => String(v).padStart(2, '0');
    return h > 0 ? `${h}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
}

function recFilename(freqHz, mode, isRaw, sampleRate) {
    const d = new Date(recStartTs || Date.now());
    const p = (v) => String(v).padStart(2, '0');
    const ts = `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}_${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`;
    let fTag;
    if (freqHz >= 1e9) fTag = (freqHz / 1e9).toFixed(4).replace(/\.?0+$/, '') + 'GHz';
    else if (freqHz >= 1e6) fTag = (freqHz / 1e6).toFixed(4).replace(/\.?0+$/, '') + 'MHz';
    else if (freqHz >= 1e3) fTag = (freqHz / 1e3).toFixed(2).replace(/\.?0+$/, '') + 'kHz';
    else fTag = Math.round(freqHz) + 'Hz';
    const safeMode = String(mode || 'AM').replace(/[^A-Za-z0-9_-]/g, '');
    if (isRaw) {
        const rateK = Math.round((sampleRate || 48000) / 1000) + 'k';
        return `browSDR_${ts}_${fTag}_RAW_${rateK}.wav`;
    }
    return `browSDR_${ts}_${fTag}_${safeMode}.mp3`;
}

function findMp3Sync(buf) {
    for (let i = 0; i + 2 < buf.length; i++) {
        if (buf[i] === 0xff &&
            (buf[i + 1] & 0xe6) === 0xe2 &&
            (buf[i + 1] & 0x18) !== 0x08 &&
            (buf[i + 2] & 0xf0) !== 0xf0 &&
            (buf[i + 2] & 0x0c) !== 0x0c) {
            return i;
        }
    }
    return 0;
}

function buildWavHeader(dataBytes, sampleRate, channels = 2) {
    const buf = new ArrayBuffer(44);
    const v = new DataView(buf);
    const writeStr = (off, s) => { for (let i = 0; i < s.length; i++) v.setUint8(off + i, s.charCodeAt(i)); };
    const bits = 16;
    const blockAlign = channels * (bits / 8);
    const byteRate = sampleRate * blockAlign;
    const riffSize = Math.min(0xffffffff, 36 + dataBytes);
    const subData = Math.min(0xffffffff, dataBytes);
    writeStr(0, 'RIFF');
    v.setUint32(4, riffSize, true);
    writeStr(8, 'WAVE');
    writeStr(12, 'fmt ');
    v.setUint32(16, 16, true);
    v.setUint16(20, 1, true);
    v.setUint16(22, channels, true);
    v.setUint32(24, sampleRate, true);
    v.setUint32(28, byteRate, true);
    v.setUint16(32, blockAlign, true);
    v.setUint16(34, bits, true);
    writeStr(36, 'data');
    v.setUint32(40, subData, true);
    return new Uint8Array(buf);
}

function recFeedChunk(chunk) {
    if (!recording || !chunk || !chunk.length) return;
    let slice = chunk;
    if (!recIsRaw && recBytes === 0) {
        const off = findMp3Sync(slice);
        if (off > 0) slice = slice.subarray(off);
        if (!slice.length) return;
    }
    recChunks.push(new Uint8Array(slice));
    recBytes += slice.length;
}

function triggerDownload(url, filename) {
    if (!document.body) return;
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
}

function updateRecordingUi() {
    if (recToggleBtn) {
        recToggleBtn.innerText = recording ? 'STOP RECORDING' : 'START RECORDING';
        recToggleBtn.classList.toggle('recording', recording);
    }
    if (recStatusEl) {
        if (recording) {
            const elapsed = (Date.now() - recStartTs) / 1000;
            const fmtLabel = recIsRaw ? `WAV ${Math.round(recSampleRate / 1000)}k` : 'MP3';
            recStatusEl.innerHTML = `<span class="rec-live">● REC ${fmtDuration(elapsed)}</span> · ${fmtLabel} · ${fmtBytes(recBytes)}`;
        } else {
            const isRawNow = demodModeSelect && demodModeSelect.value === 'RAW';
            recStatusEl.innerHTML = `<span class="muted-text">Idle (${isRawNow ? 'WAV IQ' : 'MP3'})</span>`;
        }
    }
    if (recCountEl) {
        recCountEl.textContent = recordings.length ? String(recordings.length) : '';
    }
}

function renderRecordingsList() {
    if (!recListEl) return;
    recListEl.innerHTML = '';
    for (const item of recordings) {
        const li = document.createElement('li');
        li.className = 'mem-item rec-item';
        const main = document.createElement('div');
        main.className = 'mem-main';
        const name = document.createElement('span');
        name.className = 'mem-name';
        name.textContent = item.filename;
        name.title = item.filename;
        const sub = document.createElement('span');
        sub.className = 'mem-sub';
        sub.textContent = `${fmtDuration(item.duration)} · ${fmtBytes(item.size)} · ${item.format}`;
        main.appendChild(name);
        main.appendChild(sub);

        const dl = document.createElement('button');
        dl.type = 'button';
        dl.className = 'rec-dl';
        dl.textContent = 'Save';
        dl.title = 'Download recording';
        dl.onclick = () => triggerDownload(item.url, item.filename);

        const del = document.createElement('button');
        del.type = 'button';
        del.className = 'mem-del';
        del.textContent = '\u00d7';
        del.title = 'Remove recording';
        del.onclick = () => {
            try { URL.revokeObjectURL(item.url); } catch (e) { /* ignore */ }
            recordings = recordings.filter((x) => x.id !== item.id);
            renderRecordingsList();
            updateRecordingUi();
        };

        li.appendChild(main);
        li.appendChild(dl);
        li.appendChild(del);
        recListEl.appendChild(li);
    }
    updateRecordingUi();
}

function startRecording() {
    if (recording) return;
    const modeNow = demodModeSelect ? demodModeSelect.value : 'AM';
    recIsRaw = audioStreaming ? activeAudioRaw : (modeNow === 'RAW');
    recSampleRate = recIsRaw ? (audioStreaming ? pcmStreamRate : (demodBw || 48000)) : 48000;
    recChunks = [];
    recBytes = 0;
    recStartTs = Date.now();
    recStartFreq = demodFreq;
    recStartMode = modeNow;
    recording = true;
    if (recTimer) clearInterval(recTimer);
    recTimer = setInterval(updateRecordingUi, 500);
    updateRecordingUi();
    if (!audioStreaming) startAudioMSE();
    if (typeof browsdrUi !== 'undefined' && browsdrUi.toast) {
        browsdrUi.toast(`Recording started (${recIsRaw ? 'WAV IQ' : 'MP3'})`, 'ok');
    }
}

function stopRecording() {
    if (!recording) return null;
    recording = false;
    if (recTimer) {
        clearInterval(recTimer);
        recTimer = null;
    }
    const totalBytes = recBytes;
    const chunks = recChunks;
    recChunks = [];
    recBytes = 0;

    if (!totalBytes || !chunks.length) {
        updateRecordingUi();
        return null;
    }

    const duration = recIsRaw
        ? totalBytes / (Math.max(8000, recSampleRate) * 4)
        : Math.max(0, (Date.now() - recStartTs) / 1000);
    const filename = recFilename(recStartFreq, recStartMode, recIsRaw, recSampleRate);
    let blob;
    if (recIsRaw) {
        const hdr = buildWavHeader(totalBytes, recSampleRate, 2);
        blob = new Blob([hdr, ...chunks], { type: 'audio/wav' });
    } else {
        blob = new Blob(chunks, { type: 'audio/mpeg' });
    }
    const url = URL.createObjectURL(blob);
    const entry = {
        id: Date.now().toString(36) + Math.random().toString(36).slice(2, 6),
        filename,
        url,
        size: blob.size,
        duration,
        format: recIsRaw ? `WAV ${Math.round(recSampleRate / 1000)}k` : 'MP3',
    };
    recordings.unshift(entry);
    renderRecordingsList();
    try { triggerDownload(url, filename); } catch (e) { /* ignore in headless tests */ }
    if (typeof browsdrUi !== 'undefined' && browsdrUi.toast) {
        browsdrUi.toast(`Saved ${filename}`, 'ok');
    }
    return entry;
}

function toggleRecording() {
    if (recording) stopRecording();
    else startRecording();
}

if (recToggleBtn) recToggleBtn.onclick = () => toggleRecording();

/* --------------------------------------------------------------- sidebar */

const sidebar = document.getElementById('sidebar');
const toggleBtn = document.getElementById('sidebar-toggle');
const closeBtn = document.getElementById('sidebar-close');
const overlay = document.getElementById('sidebar-overlay');

function openSidebar() {
    sidebar.classList.add('open');
    overlay.classList.add('visible');
    if (typeof syncDecoderStream === 'function') syncDecoderStream();
}
function closeSidebar() {
    sidebar.classList.remove('open');
    overlay.classList.remove('visible');
    if (typeof syncDecoderStream === 'function') syncDecoderStream();
}
if (toggleBtn) toggleBtn.onclick = openSidebar;
if (closeBtn) closeBtn.onclick = closeSidebar;
if (overlay) overlay.onclick = closeSidebar;

/* ------------------------------------------------------------------ boot */

updateBwOptions('AM');
buildDial();
restoreGlobalPrefs();
if (typeof window !== 'undefined' && window.addEventListener) {
    window.addEventListener('beforeunload', flushSavePrefs);
}
// show the sticky step immediately; register() re-applies it for the
// actual hardware frequency once the session is known
applyStickyStep(true);
setAudioUi();
updateBufferStatus(null);
updateRecordingUi();
let eventsSource = null;
let eventsRetryTimer = null;
let reRegistering = false;

function applyStatusUpdate(st) {
    if (!st) return;
    if (st.error) console.warn('SDR error:', st.error);
    if (st.devices) applyDevicesList(st.devices);
    if (st.sample_rate && Math.abs(st.sample_rate - sampleRate) > 1) applyStatus(st);
    if (typeof browsdrUi !== 'undefined') browsdrUi.onStatus(st);
}

function applySessionUpdate(s) {
    if (!s) return;
    if (typeof updateDecoderModeTag === 'function' && s.mode) updateDecoderModeTag(s.mode);
    if (fftFpsSelect && typeof s.fft_fps === 'number') {
        const v = String(Math.round(s.fft_fps));
        if ([...fftFpsSelect.options].some(o => o.value === v)) {
            fftFpsSelect.value = v;
        }
    }
    if (stereoIndicator) {
        if (s.mode === 'WFM') {
            stereoIndicator.innerText = `Stereo: ${s.stereo ? 'locked' : 'mono'} (pilot ${s.pilot.toFixed(3)})`;
        } else if (s.mode === 'RAW') {
            const fsK = Math.round((s.audio_fs || 48000) / 1000);
            stereoIndicator.innerText = `Mode: RAW ${fsK} kS/s s16`;
        } else {
            stereoIndicator.innerText = `Mode: ${s.mode} ${s.bw >= 1000 ? (s.bw / 1000) + 'k' : s.bw + 'Hz'}`;
        }
    }
    // sync denoise from the server unless the user just changed it
    if (Date.now() - denoiseTouchTs > 1500) {
        let changed = false;
        if (typeof s.denoise === 'boolean' && s.denoise !== denoiseOn) {
            denoiseOn = s.denoise;
            changed = true;
        }
        if (typeof s.denoise_strength === 'number'
            && Math.abs(s.denoise_strength - denoiseStrength) > 0.001) {
            denoiseStrength = s.denoise_strength;
            changed = true;
        }
        if (changed) updateDenoiseUi();
    }
}

async function reRegisterSession() {
    if (reRegistering) return;
    reRegistering = true;
    try {
        const qs = currentDeviceId ? `?device_id=${encodeURIComponent(currentDeviceId)}` : '';
        const data = await api(`/register${qs}`);
        sessionId = data.session_id;
        if (data.device_id) currentDeviceId = data.device_id;
        if (data.devices) applyDevicesList(data.devices);
        if (data.status) {
            applyStatus(data.status);
            if (typeof browsdrUi !== 'undefined') browsdrUi.onStatus(data.status);
        }
        const fftEnableCb = document.getElementById('fft-enable-checkbox');
        await updateControl({
            demod_freq: demodFreq,
            demod_mode: demodModeSelect ? demodModeSelect.value : 'AM',
            demod_bw: demodBw,
            view_center_freq: centerFreq,
            zoom,
            canvas_width: spectrumCanvas ? Math.max(64, spectrumCanvas.width || 1024) : 1024,
            fft_enabled: fftEnableCb ? fftEnableCb.checked : true,
            fft_fps: fftFpsSelect ? parseInt(fftFpsSelect.value, 10) || 20 : 20,
            denoise: denoiseOn,
            denoise_strength: denoiseStrength,
        });
        startEventStream();
        if (typeof syncDecoderStream === 'function') syncDecoderStream();
        startFFTStream();
        if (audioStreaming) {
            stopAudioMSE();
            startAudioMSE();
        }
    } catch (e) {
        if (!eventsRetryTimer) {
            eventsRetryTimer = setTimeout(() => {
                eventsRetryTimer = null;
                reRegisterSession();
            }, 2000);
        }
    } finally {
        reRegistering = false;
    }
}

function startEventStream() {
    if (!sessionId || typeof EventSource === 'undefined') return;
    if (eventsRetryTimer) {
        clearTimeout(eventsRetryTimer);
        eventsRetryTimer = null;
    }
    if (eventsSource) {
        try { eventsSource.close(); } catch (e) { /* ignore */ }
        eventsSource = null;
    }
    const es = new EventSource(`/stream/events/${encodeURIComponent(sessionId)}`);
    eventsSource = es;

    es.addEventListener('state', (ev) => {
        if (eventsSource !== es) return;
        try {
            const payload = JSON.parse(ev.data);
            if (payload.status) applyStatusUpdate(payload.status);
            if (payload.session) applySessionUpdate(payload.session);
        } catch (e) {
            console.error('Event stream parse error:', e);
        }
    });

    es.addEventListener('reset', () => {
        if (eventsSource !== es) return;
        try { es.close(); } catch (e) { /* ignore */ }
        eventsSource = null;
        reRegisterSession();
    });

    es.onerror = () => {
        if (eventsSource !== es) return;
        if (typeof browsdrUi !== 'undefined') browsdrUi.onStatus(null);
        if (es.readyState === EventSource.CLOSED) {
            eventsSource = null;
            if (!eventsRetryTimer) {
                eventsRetryTimer = setTimeout(() => {
                    eventsRetryTimer = null;
                    startEventStream();
                }, 2000);
            }
        }
    };
}

/* -------------------------------------------- decoder telemetry (SSE + UI) */

const decoderPanel = document.getElementById('decoder-panel');
const decoderView = document.getElementById('decoder-view');
const decoderModeTag = document.getElementById('decoder-mode-tag');
const decoderOpenBtn = document.getElementById('decoder-open-btn');
const fabDecoderBtn = document.getElementById('fab-decoder-btn');

let decoderAbort = null;
let decoderRetryTimer = null;
let decoderStreamGen = 0;
let decoderActive = false;
let decoderSig = '';
let decoderSchema = null;
let decoderUpdaters = [];
let decoderSlotsById = {};
let decoderLastPayload = null;
const decoderSpecBuf = new Float32Array(512);
const decoderSpecLin = new Float32Array(512);
const decoderTextDec = typeof TextDecoder !== 'undefined' ? new TextDecoder('utf-8') : null;
const DECODER_TONES = ['neutral', 'ok', 'warn', 'bad', 'info'];

function decodeUtf8(bytes) {
    if (decoderTextDec) return decoderTextDec.decode(bytes);
    let s = '';
    for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return s;
}

function updateDecoderModeTag(mode) {
    if (decoderModeTag && mode) decoderModeTag.textContent = String(mode);
}

function decoderPanelVisible() {
    if (!decoderPanel || !decoderPanel.open) return false;
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return false;
    if (typeof isMobileViewport === 'function' && isMobileViewport()) {
        return !!(sidebar && sidebar.classList && sidebar.classList.contains('open'));
    }
    return !(typeof document !== 'undefined' && document.body && document.body.classList
        && document.body.classList.contains('sidebar-hidden'));
}

function drawConstellationWidget(canvas, w) {
    if (!canvas || !canvas.getContext) return;
    const c = canvas.getContext('2d');
    if (!c) return;
    const dpr = (typeof window !== 'undefined' && window.devicePixelRatio) || 1;
    const width = Math.max(140, canvas.clientWidth || 240);
    const height = Math.max(110, canvas.clientHeight || 150);
    const pw = Math.round(width * dpr);
    const ph = Math.round(height * dpr);
    if (canvas.width !== pw || canvas.height !== ph) {
        canvas.width = pw;
        canvas.height = ph;
    }
    if (typeof c.setTransform === 'function') c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.clearRect(0, 0, width, height);

    const cx = width / 2;
    const cy = height / 2;
    const r = Math.max(24, Math.min(width, height) * 0.42);

    // reference grid & unit circles
    c.strokeStyle = 'rgba(148, 163, 184, 0.16)';
    c.lineWidth = 1;
    for (const frac of [0.5, 1.0]) {
        c.beginPath();
        c.arc(cx, cy, r * frac, 0, Math.PI * 2);
        c.stroke();
    }
    c.strokeStyle = 'rgba(148, 163, 184, 0.28)';
    c.beginPath();
    c.moveTo(cx - r * 1.12, cy);
    c.lineTo(cx + r * 1.12, cy);
    c.moveTo(cx, cy - r * 1.12);
    c.lineTo(cx, cy + r * 1.12);
    c.stroke();

    const axes = Array.isArray(w.axes) && w.axes.length >= 2 ? w.axes : ['I', 'Q'];
    c.fillStyle = 'rgba(168, 174, 188, 0.75)';
    c.font = `500 10px ${CANVAS_FONT_MONO}`;
    c.textAlign = 'right';
    c.textBaseline = 'bottom';
    c.fillText(String(axes[0]), cx + r * 1.1, cy - 3);
    c.textAlign = 'left';
    c.textBaseline = 'top';
    c.fillText(String(axes[1]), cx + 4, cy - r * 1.1);

    const scale = (typeof w.scale === 'number' && w.scale > 0) ? w.scale : 1.0;

    // optional ideal constellation reference points (e.g. QAM grid)
    if (Array.isArray(w.ref) && w.ref.length) {
        c.strokeStyle = 'rgba(138, 180, 248, 0.45)';
        c.lineWidth = 1;
        for (const pt of w.ref) {
            if (!Array.isArray(pt) || pt.length < 2) continue;
            const px = cx + (pt[0] / scale) * r;
            const py = cy - (pt[1] / scale) * r;
            c.strokeRect(px - 3, py - 3, 6, 6);
        }
    }

    c.fillStyle = 'rgba(138, 180, 248, 0.88)';
    if (w.points_f32 && w.points_f32.length >= 2) {
        const arr = w.points_f32;
        for (let i = 0; i + 1 < arr.length; i += 2) {
            const px = cx + Math.max(-1.15, Math.min(1.15, arr[i] / scale)) * r;
            const py = cy - Math.max(-1.15, Math.min(1.15, arr[i + 1] / scale)) * r;
            c.fillRect(px - 1.5, py - 1.5, 3, 3);
        }
    } else {
        const pts = Array.isArray(w.points) ? w.points : [];
        for (let i = 0; i < pts.length; i++) {
            const pt = pts[i];
            if (!Array.isArray(pt) || pt.length < 2) continue;
            const px = cx + Math.max(-1.15, Math.min(1.15, pt[0] / scale)) * r;
            const py = cy - Math.max(-1.15, Math.min(1.15, pt[1] / scale)) * r;
            c.fillRect(px - 1.5, py - 1.5, 3, 3);
        }
    }
}

function drawSpectrumWidget(canvas, w) {
    if (!canvas || !canvas.getContext) return;
    const c = canvas.getContext('2d');
    if (!c) return;
    const dpr = (typeof window !== 'undefined' && window.devicePixelRatio) || 1;
    const width = Math.max(160, canvas.clientWidth || 240);
    const height = Math.max(84, canvas.clientHeight || 120);
    const pw = Math.round(width * dpr);
    const ph = Math.round(height * dpr);
    if (canvas.width !== pw || canvas.height !== ph) {
        canvas.width = pw;
        canvas.height = ph;
    }
    if (typeof c.setTransform === 'function') c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.clearRect(0, 0, width, height);

    const padL = 6;
    const padR = 6;
    const padT = 14;
    const padB = 16;
    const plotW = Math.max(20, width - padL - padR);
    const plotH = Math.max(20, height - padT - padB);

    const yMin = typeof w.y_min === 'number' ? w.y_min : -85;
    const yMax = typeof w.y_max === 'number' ? w.y_max : 5;
    const ySpan = Math.max(1, yMax - yMin);
    const xMin = typeof w.x_min === 'number' ? w.x_min : 0;
    const xMax = typeof w.x_max === 'number' ? w.x_max : 1;
    const xSpan = Math.max(1e-6, xMax - xMin);

    // horizontal dB grid
    c.strokeStyle = 'rgba(148, 163, 184, 0.16)';
    c.lineWidth = 1;
    for (let i = 0; i <= 3; i++) {
        const y = padT + (i / 3) * plotH;
        c.beginPath();
        c.moveTo(padL, y);
        c.lineTo(padL + plotW, y);
        c.stroke();
    }

    // named markers (e.g. 19k pilot, 38k L-R, 57k RDS)
    if (Array.isArray(w.markers)) {
        c.font = `500 9.5px ${CANVAS_FONT_MONO}`;
        c.textAlign = 'center';
        c.textBaseline = 'top';
        for (const m of w.markers) {
            if (typeof m.x !== 'number' || m.x < xMin || m.x > xMax) continue;
            const mx = padL + ((m.x - xMin) / xSpan) * plotW;
            c.save();
            c.strokeStyle = m.color || 'rgba(250, 204, 21, 0.55)';
            if (typeof c.setLineDash === 'function') c.setLineDash([3, 3]);
            c.beginPath();
            c.moveTo(mx, padT);
            c.lineTo(mx, padT + plotH);
            c.stroke();
            c.restore();
            if (m.label) {
                c.fillStyle = m.color || '#facc15';
                c.fillText(String(m.label), mx, 2);
            }
        }
    }

    // spectrum trace: dB -> linear magnitude -> Lanczos-3 sinc interpolation -> dB
    const data = w.data && typeof w.data.length === 'number' ? w.data : null;
    if (data && data.length >= 2) {
        const n = Math.min(data.length, decoderSpecLin.length);
        for (let i = 0; i < n; i++) {
            decoderSpecLin[i] = Math.pow(10, data[i] * 0.05);
        }
        const a = 3;
        const floorLin = Math.pow(10, (yMin - 6) * 0.05);
        const steps = Math.max(n, Math.min(480, Math.round(plotW * 1.5)));
        const invLn10 = 1.0 / Math.LN10;

        c.beginPath();
        for (let s = 0; s < steps; s++) {
            const u = (s / (steps - 1)) * (n - 1);
            const k0 = Math.floor(u);
            const k1 = Math.min(n - 1, k0 + 1);
            let amp;
            if (Math.abs(u - k0) < 1e-6) {
                amp = decoderSpecLin[k0];
            } else {
                let acc = 0.0;
                let wsum = 0.0;
                const jEnd = k0 + a;
                for (let j = k0 - a + 1; j <= jEnd; j++) {
                    const jj = j < 0 ? 0 : (j >= n ? n - 1 : j);
                    const dx = u - j;
                    let wgt;
                    if (Math.abs(dx) < 1e-6) {
                        wgt = 1.0;
                    } else {
                        const px = Math.PI * dx;
                        const pxa = px / a;
                        wgt = (Math.sin(px) / px) * (Math.sin(pxa) / pxa);
                    }
                    acc += decoderSpecLin[jj] * wgt;
                    wsum += wgt;
                }
                const interp = wsum > 0 ? (acc / wsum) : decoderSpecLin[k0];
                const localMin = Math.min(decoderSpecLin[k0], decoderSpecLin[k1]);
                amp = Math.max(localMin, interp);
            }
            if (!(amp > floorLin)) amp = floorLin;
            const db = 20.0 * Math.log(amp) * invLn10;
            const x = padL + (s / (steps - 1)) * plotW;
            const frac = Math.max(0, Math.min(1, (db - yMin) / ySpan));
            const y = padT + (1 - frac) * plotH;
            if (s === 0) c.moveTo(x, y);
            else c.lineTo(x, y);
        }
        c.strokeStyle = '#8ab4f8';
        c.lineWidth = 1.4;
        c.stroke();

        c.lineTo(padL + plotW, padT + plotH);
        c.lineTo(padL, padT + plotH);
        c.closePath();
        c.fillStyle = 'rgba(138, 180, 248, 0.14)';
        c.fill();
    }

    // axis labels
    const unit = w.x_unit ? ' ' + w.x_unit : '';
    c.fillStyle = 'rgba(168, 174, 188, 0.78)';
    c.font = `500 9.5px ${CANVAS_FONT_MONO}`;
    c.textBaseline = 'bottom';
    c.textAlign = 'left';
    c.fillText(`${xMin}${unit}`, padL, height - 2);
    c.textAlign = 'right';
    c.fillText(`${xMax}${unit}`, width - padR, height - 2);
}

function createDecoderSlot(w) {
    const type = w.type || 'text';
    if (type === 'badge') {
        const el = document.createElement('div');
        el.className = 'dec-badge';
        const lbl = document.createElement('span');
        lbl.className = 'dec-badge-lbl';
        const val = document.createElement('span');
        val.className = 'dec-badge-val';
        el.appendChild(lbl);
        el.appendChild(val);
        return {
            el,
            update(nw) {
                el.className = `dec-badge dec-tone-${nw.tone || 'neutral'}`;
                lbl.textContent = nw.label || '';
                val.textContent = nw.value !== undefined ? String(nw.value) : '';
            },
        };
    }
    if (type === 'metric') {
        const el = document.createElement('div');
        el.className = 'dec-metric';
        const lbl = document.createElement('div');
        lbl.className = 'dec-metric-lbl';
        const valRow = document.createElement('div');
        valRow.className = 'dec-metric-val';
        const valTxt = document.createElement('span');
        const unit = document.createElement('span');
        unit.className = 'dec-metric-unit';
        valRow.appendChild(valTxt);
        valRow.appendChild(unit);
        el.appendChild(lbl);
        el.appendChild(valRow);
        return {
            el,
            update(nw) {
                lbl.textContent = nw.label || '';
                valRow.className = `dec-metric-val dec-tone-${nw.tone || 'neutral'}`;
                valTxt.textContent = nw.value !== undefined ? String(nw.value) : '--';
                unit.textContent = nw.unit ? String(nw.unit) : '';
            },
        };
    }
    if (type === 'meter') {
        const el = document.createElement('div');
        el.className = 'dec-meter';
        const head = document.createElement('div');
        head.className = 'dec-meter-head';
        const lbl = document.createElement('span');
        const val = document.createElement('span');
        val.className = 'dec-meter-val';
        head.appendChild(lbl);
        head.appendChild(val);
        const track = document.createElement('div');
        track.className = 'dec-meter-track';
        const fill = document.createElement('div');
        fill.className = 'dec-meter-fill';
        track.appendChild(fill);
        el.appendChild(head);
        el.appendChild(track);
        return {
            el,
            update(nw) {
                const min = typeof nw.min === 'number' ? nw.min : 0;
                const max = typeof nw.max === 'number' ? nw.max : 1;
                const raw = typeof nw.value === 'number' ? nw.value : min;
                const pct = Math.max(0, Math.min(100, ((raw - min) / Math.max(1e-9, max - min)) * 100));
                lbl.textContent = nw.label || '';
                val.textContent = nw.display !== undefined ? String(nw.display) : `${Math.round(pct)}%`;
                fill.className = `dec-meter-fill dec-tone-${nw.tone || 'info'}`;
                fill.style.width = `${pct.toFixed(1)}%`;
            },
        };
    }
    if (type === 'constellation' || type === 'spectrum') {
        const el = document.createElement('div');
        el.className = 'dec-plot';
        const head = document.createElement('div');
        head.className = 'dec-plot-head';
        const lbl = document.createElement('span');
        const sub = document.createElement('span');
        sub.className = 'dec-plot-sub';
        head.appendChild(lbl);
        head.appendChild(sub);
        const cvs = document.createElement('canvas');
        cvs.className = `dec-canvas ${type === 'spectrum' ? 'dec-spectrum' : 'dec-constellation'}`;
        el.appendChild(head);
        el.appendChild(cvs);
        return {
            el,
            update(nw) {
                lbl.textContent = nw.label || '';
                if (type === 'constellation') {
                    const axes = Array.isArray(nw.axes) && nw.axes.length >= 2 ? nw.axes : ['I', 'Q'];
                    sub.textContent = `${axes[0]} / ${axes[1]}`;
                    drawConstellationWidget(cvs, nw);
                } else {
                    const u = nw.x_unit ? ' ' + nw.x_unit : '';
                    sub.textContent = (typeof nw.x_min === 'number' && typeof nw.x_max === 'number')
                        ? `${nw.x_min}–${nw.x_max}${u}` : '';
                    drawSpectrumWidget(cvs, nw);
                }
            },
        };
    }
    if (type === 'mltext_inc') {
        const el = document.createElement('div');
        el.className = 'dec-mltext';
        const head = document.createElement('div');
        head.className = 'dec-mltext-head';
        const lbl = document.createElement('span');
        const clearBtn = document.createElement('button');
        clearBtn.type = 'button';
        clearBtn.className = 'dec-mltext-clear';
        clearBtn.textContent = 'Clear';
        head.appendChild(lbl);
        head.appendChild(clearBtn);
        const body = document.createElement('pre');
        body.className = 'dec-mltext-body';
        el.appendChild(head);
        el.appendChild(body);
        const maxLines = Math.max(20, Number(w.max_lines) || 200);
        const maxChars = 16384;
        let bufText = '';
        clearBtn.onclick = () => {
            bufText = '';
            body.textContent = '';
        };
        return {
            el,
            update(nw) {
                lbl.textContent = nw.label || '';
                const nearBottom = (body.scrollHeight - body.scrollTop - body.clientHeight) < 28;
                let changed = false;
                if (nw.clear) {
                    const nextText = nw.value !== undefined ? String(nw.value) : '';
                    if (nextText !== bufText) {
                        bufText = nextText;
                        changed = true;
                    }
                } else if (nw.value !== undefined && nw.value !== '') {
                    bufText += String(nw.value);
                    changed = true;
                }
                if (changed) {
                    if (bufText.length > maxChars) {
                        bufText = bufText.slice(bufText.length - maxChars);
                    }
                    const nl = String.fromCharCode(10);
                    const lines = bufText.split(nl);
                    if (lines.length > maxLines) {
                        bufText = lines.slice(lines.length - maxLines).join(nl);
                    }
                    body.textContent = bufText;
                    if (nearBottom) body.scrollTop = body.scrollHeight;
                }
            },
        };
    }
    // 'text' and fallback for any unknown widget type
    const el = document.createElement('div');
    el.className = 'dec-text';
    const lbl = document.createElement('div');
    lbl.className = 'dec-text-lbl';
    const val = document.createElement('div');
    val.className = 'dec-text-val';
    el.appendChild(lbl);
    el.appendChild(val);
    return {
        el,
        update(nw) {
            lbl.textContent = nw.label || '';
            val.className = `dec-text-val${nw.mono ? ' mono' : ''}`;
            val.textContent = nw.value !== undefined ? String(nw.value) : '';
        },
    };
}

function applyDecoderSchema(schema) {
    if (!decoderView || !schema) return;
    decoderSchema = schema;
    if (schema.mode) updateDecoderModeTag(schema.mode);

    const widgets = Array.isArray(schema.widgets) ? schema.widgets : [];
    const sig = `${schema.schema_id || ''}|${schema.title || ''}|${widgets.map(w => `${w.id || ''}:${w.type || 'text'}`).join(',')}`;
    if (sig === decoderSig) return;

    decoderSig = sig;
    decoderUpdaters = [];
    decoderSlotsById = {};
    decoderView.innerHTML = '';

    if (schema.title) {
        const head = document.createElement('div');
        head.className = 'dec-head';
        const title = document.createElement('span');
        title.className = 'dec-title';
        title.textContent = schema.title;
        head.appendChild(title);
        decoderView.appendChild(head);
    }

    let badgeRow = null;
    let metricGrid = null;
    for (let i = 0; i < widgets.length; i++) {
        const w = widgets[i];
        const slot = createDecoderSlot(w);
        const entry = { schema: w, update: slot.update };
        const slotId = typeof w.slot === 'number' ? w.slot : i;
        decoderUpdaters.push(entry);
        decoderSlotsById[slotId] = entry;
        if (w.type === 'badge') {
            metricGrid = null;
            if (!badgeRow) {
                badgeRow = document.createElement('div');
                badgeRow.className = 'dec-badges';
                decoderView.appendChild(badgeRow);
            }
            badgeRow.appendChild(slot.el);
        } else if (w.type === 'metric') {
            badgeRow = null;
            if (!metricGrid) {
                metricGrid = document.createElement('div');
                metricGrid.className = 'dec-metrics';
                decoderView.appendChild(metricGrid);
            }
            metricGrid.appendChild(slot.el);
        } else {
            badgeRow = null;
            metricGrid = null;
            decoderView.appendChild(slot.el);
        }
    }
}

function applyDecoderData(pkt) {
    if (!decoderView || !pkt || !decoderSchema) return;
    if (pkt.schema_id && decoderSchema.schema_id && pkt.schema_id !== decoderSchema.schema_id) return;
    decoderLastPayload = pkt;
    const values = pkt.values && typeof pkt.values === 'object' ? pkt.values : {};
    for (let i = 0; i < decoderUpdaters.length; i++) {
        const slot = decoderUpdaters[i];
        const id = slot.schema.id;
        const delta = id !== undefined ? values[id] : null;
        slot.update(delta ? Object.assign({}, slot.schema, delta) : slot.schema);
    }
}

function renderDecoderTelemetry(payload) {
    if (!decoderView || !payload) return;
    applyDecoderSchema(payload);
    const widgets = Array.isArray(payload.widgets) ? payload.widgets : [];
    for (let i = 0; i < widgets.length && i < decoderUpdaters.length; i++) {
        decoderUpdaters[i].update(widgets[i]);
    }
}

function handleDecoderPacket(packet) {
    if (!packet || packet.length < 1) return;
    const pktType = packet[0];
    if (pktType === 0x00) return;                 // keepalive
    if (pktType === 0x03) {                       // session reset
        stopDecoderStream();
        return;
    }
    if (packet.length < 5) return;
    const dv = new DataView(packet.buffer, packet.byteOffset, packet.byteLength);
    const uid = dv.getUint32(1, true);

    if (pktType === 0x01) {                       // schema JSON (once per change)
        try {
            const schema = JSON.parse(decodeUtf8(packet.subarray(5)));
            if (schema.schema_uid === undefined) schema.schema_uid = uid;
            applyDecoderSchema(schema);
        } catch (e) {
            console.error('Decoder binary schema error:', e);
        }
        return;
    }

    if (pktType !== 0x02 || !decoderSchema) return;
    if (decoderSchema.schema_uid !== undefined && (decoderSchema.schema_uid >>> 0) !== uid) return;

    decoderLastPayload = packet;
    let pos = 5;
    while (pos < packet.length) {
        const slotId = packet[pos++];
        const entry = decoderSlotsById[slotId];
        if (!entry) break;
        const wtype = entry.schema.type || 'text';
        let delta = null;

        if (wtype === 'badge' || wtype === 'metric') {
            if (pos + 2 > packet.length) break;
            const tone = DECODER_TONES[packet[pos++]] || 'neutral';
            const slen = packet[pos++];
            if (pos + slen > packet.length) break;
            const val = decodeUtf8(packet.subarray(pos, pos + slen));
            pos += slen;
            delta = { value: val, tone };
        } else if (wtype === 'meter') {
            if (pos + 6 > packet.length) break;
            const tone = DECODER_TONES[packet[pos++]] || 'info';
            const fval = dv.getFloat32(pos, true);
            pos += 4;
            const dlen = packet[pos++];
            if (pos + dlen > packet.length) break;
            const disp = decodeUtf8(packet.subarray(pos, pos + dlen));
            pos += dlen;
            delta = { value: fval, display: disp, tone };
        } else if (wtype === 'constellation') {
            if (pos + 6 > packet.length) break;
            const scale = dv.getFloat32(pos, true);
            const nPts = dv.getUint16(pos + 4, true);
            pos += 6;
            if (pos + nPts * 2 > packet.length) break;
            const f32 = new Float32Array(nPts * 2);
            const step = (scale || 1.0) / 127.0;
            for (let i = 0; i < nPts; i++) {
                const qi = dv.getInt8(pos++);
                const qq = dv.getInt8(pos++);
                f32[i * 2] = qi * step;
                f32[i * 2 + 1] = qq * step;
            }
            delta = { scale, points_f32: f32 };
        } else if (wtype === 'spectrum') {
            if (pos + 2 > packet.length) break;
            const encLen = dv.getUint16(pos, true);
            pos += 2;
            if (pos + encLen > packet.length) break;
            const count = decodeSpectrumDb(packet.subarray(pos, pos + encLen), decoderSpecBuf);
            pos += encLen;
            delta = { data: decoderSpecBuf.subarray(0, count) };
        } else if (wtype === 'mltext_inc') {
            if (pos + 3 > packet.length) break;
            const flags = packet[pos++];
            const slen = dv.getUint16(pos, true);
            pos += 2;
            if (pos + slen > packet.length) break;
            const val = decodeUtf8(packet.subarray(pos, pos + slen));
            pos += slen;
            delta = { value: val, clear: Boolean(flags & 0x01) };
        } else {
            if (pos + 2 > packet.length) break;
            const slen = dv.getUint16(pos, true);
            pos += 2;
            if (pos + slen > packet.length) break;
            const val = decodeUtf8(packet.subarray(pos, pos + slen));
            pos += slen;
            delta = { value: val };
        }

        if (delta) entry.update(Object.assign({}, entry.schema, delta));
    }
}

function stopDecoderStream() {
    decoderStreamGen++;
    decoderActive = false;
    if (decoderRetryTimer) {
        clearTimeout(decoderRetryTimer);
        decoderRetryTimer = null;
    }
    if (decoderAbort) {
        try { decoderAbort.abort(); } catch (e) { /* ignore */ }
        decoderAbort = null;
    }
}

async function startDecoderStream() {
    if (!sessionId || !decoderPanelVisible()) return;
    stopDecoderStream();
    const gen = decoderStreamGen;
    decoderActive = true;
    let retry = 0;

    const connect = async () => {
        if (gen !== decoderStreamGen || !decoderPanelVisible()) return;
        const ac = typeof AbortController !== 'undefined' ? new AbortController() : null;
        decoderAbort = ac;
        try {
            const response = await fetch(
                `/stream/decoder/${encodeURIComponent(sessionId)}`,
                ac ? { signal: ac.signal } : undefined
            );
            if (!response.ok) throw new Error(`decoder stream ${response.status}`);
            const reader = response.body.getReader();
            const parser = new PacketParser(handleDecoderPacket);
            retry = 0;
            for (;;) {
                const { done, value } = await reader.read();
                if (done || gen !== decoderStreamGen) break;
                parser.push(value);
            }
        } catch (e) {
            if (gen !== decoderStreamGen || (e && e.name === 'AbortError')) return;
            console.error('Decoder stream error:', e);
        } finally {
            if (gen === decoderStreamGen && decoderPanelVisible()) {
                const delay = Math.min(5000, 500 * Math.pow(2, retry++));
                decoderRetryTimer = setTimeout(connect, delay);
            } else if (gen === decoderStreamGen) {
                decoderActive = false;
            }
        }
    };
    connect();
}

function isDecoderStreamActive() {
    return decoderActive;
}

function syncDecoderStream() {
    if (decoderPanelVisible() && sessionId) {
        if (!decoderActive) startDecoderStream();
    } else {
        stopDecoderStream();
    }
}

function openDecoderPanel() {
    if (typeof browsdrUi !== 'undefined' && browsdrUi.showSidebar) {
        browsdrUi.showSidebar();
    } else if (sidebar && sidebar.classList && !sidebar.classList.contains('open')) {
        openSidebar();
    }
    if (decoderPanel) {
        decoderPanel.open = true;
        if (typeof decoderPanel.scrollIntoView === 'function') {
            decoderPanel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
    }
    syncDecoderStream();
}

if (decoderPanel) decoderPanel.addEventListener('toggle', syncDecoderStream);
if (decoderOpenBtn) decoderOpenBtn.addEventListener('click', openDecoderPanel);
if (fabDecoderBtn) fabDecoderBtn.addEventListener('click', openDecoderPanel);
if (typeof document !== 'undefined' && document.addEventListener) {
    document.addEventListener('visibilitychange', syncDecoderStream);
}
if (demodModeSelect) updateDecoderModeTag(demodModeSelect.value);

register().catch(e => console.error('register failed', e));
