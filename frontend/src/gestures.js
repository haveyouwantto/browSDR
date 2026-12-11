import { blocked } from './lock.js';
import { S, bwPresets, bwDefaults, STICKY_KEY, TUNE_STEP_KEY, MAX_FFT_INPUT, TARGET_HZ_PER_BIN } from './state.js';
import { $, getUi, clamp01, store } from './utils.js';
import { updateControl, scheduleControl, applySettings, scheduleSavePrefs } from './api.js';
import {
    beginHistoryTransform, compensateZoomDb, getSpecSmooth, renderSpectrum,
    triggerAutoRange, updateDisplay, inRibbon, bandRibbonFreq, ribbonBandAt,
    applyBandHint, bandHintAt,
} from './waterfall.js';

const hooks = {
    getBrowserAudioRate: null,
    updateDecoderModeTag: null,
    updateRecordingUi: null,
    stopAudioMSE: null,
    startAudioMSE: null,
};

export function registerGestureHooks(h) {
    Object.assign(hooks, h);
}

export function isMwFreq(freq) {
    return freq >= 530000 && freq <= 1710000;
}

export function isAmMode(mode) {
    return mode === 'AM' || mode === 'SAM' || mode === 'SAM-U' || mode === 'SAM-L' || mode === 'SAM-B';
}

export function stickyStep(mode, freq) {
    if (isAmMode(mode)) return isMwFreq(freq) ? 9000 : 5000;
    if (mode === 'WWV') return 5000;
    if (mode === 'DRM') return 1000;
    if (mode === 'PSK31' || mode === 'RTTY' || mode === 'NAVTEX') return 100;
    if (mode === 'USB' || mode === 'LSB' || mode === 'DSB' || mode === 'CW') return 1000;
    if (mode === 'WFM') return 100000;
    if (mode === 'NFM') return 12500;
    return 1000;
}

export function setTuneStep(step, save = false) {
    S.tuneStep = Math.max(1, Math.round(Number(step) || 1));
    const tuneStepSelect = $('tune-step');
    if (tuneStepSelect) tuneStepSelect.value = String(S.tuneStep);
    if (save) {
        try {
            localStorage.setItem(TUNE_STEP_KEY, String(S.tuneStep));
        } catch (e) { /* ignore */ }
    }
}

export function applyStickyStep(force = false) {
    if (!S.stickyTuning) return false;
    const demodModeSelect = $('demod-mode');
    const mode = demodModeSelect ? demodModeSelect.value : 'AM';
    const def = stickyStep(mode, S.demodFreq);
    if (!force && def === S.tuneStep) return false;
    setTuneStep(def, false);
    return true;
}

export function applyStickyStepBand(oldFreq) {
    if (!S.stickyTuning) return false;
    const demodModeSelect = $('demod-mode');
    const mode = demodModeSelect ? demodModeSelect.value : 'AM';
    if (!isAmMode(mode)) return false;
    if (isMwFreq(oldFreq) === isMwFreq(S.demodFreq)) return false;
    return applyStickyStep(true);
}

export function snapTuneFreq(freq) {
    if (!(S.tuneStep > 0)) return Math.round(freq);
    return Math.round(freq / S.tuneStep) * S.tuneStep;
}

// last bandwidth used in each mode, kept across reloads
const BW_MEMORY_KEY = 'browSDR.modeBw';
const lastBw = (mode) => (store.get(BW_MEMORY_KEY, {}) || {})[mode];
const rememberBw = (mode, bw) => {
    store.set(BW_MEMORY_KEY, { ...store.get(BW_MEMORY_KEY, {}), [mode]: bw });
};

/** Starting width of a mode: its own default, else the middle of what is selectable. */
export function defaultBw(mode, allowed) {
    const want = bwDefaults[mode];
    if (want !== undefined && allowed.includes(want)) return want;
    return allowed[Math.floor(allowed.length / 2)];
}

export function updateBwOptions(mode, keep = lastBw(mode)) {
    const demodBwSelect = $('demod-bw');
    const list = bwPresets[mode] || [9000];
    const maxRate = mode === 'RAW' && hooks.getBrowserAudioRate ? hooks.getBrowserAudioRate() : null;
    const usable = maxRate ? list.filter(bw => bw <= maxRate) : list;
    const allowed = usable.length ? usable : [list[0]];
    if (demodBwSelect) {
        demodBwSelect.innerHTML = '';
        list.forEach(bw => {
            const opt = document.createElement('option');
            opt.value = bw;
            opt.innerText = bw >= 1000 ? (bw / 1000) + ' kHz' : bw + ' Hz';
            if (maxRate && bw > maxRate) opt.disabled = true;
            demodBwSelect.appendChild(opt);
        });
    }
    const def = (keep && allowed.includes(keep)) ? keep : defaultBw(mode, allowed);
    if (demodBwSelect) demodBwSelect.value = def;
    S.demodBw = def;
    rememberBw(mode, def);
}

const PPM_MAX = 200;
const PPM_STEPS = 1000;

export function ppmFromSlider(pos) {
    const p = Math.max(-PPM_STEPS, Math.min(PPM_STEPS, Number(pos) || 0));
    const u = p / PPM_STEPS;
    const ppm = Math.sign(u) * PPM_MAX * u * u;
    const abs = Math.abs(ppm);
    const q = abs < 0.1 ? 1000 : abs < 10 ? 100 : 10;
    return Math.round(ppm * q) / q;
}

export function sliderFromPpm(ppm) {
    const n = Math.max(-PPM_MAX, Math.min(PPM_MAX, Number(ppm) || 0));
    const u = Math.sign(n) * Math.sqrt(Math.abs(n) / PPM_MAX);
    return Math.round(u * PPM_STEPS);
}

export function formatPpm(v) {
    let n = Number(v) || 0;
    if (Math.abs(n) < 0.0005) n = 0;
    if (n === 0) return '0 ppm';
    const abs = Math.abs(n);
    const digits = abs >= 10 ? 1 : abs >= 0.1 ? 2 : 3;
    return `${n > 0 ? '+' : ''}${n.toFixed(digits)} ppm`;
}

export function setPpm(ppm, apply) {
    if (apply && blocked()) return;
    const n = Math.max(-PPM_MAX, Math.min(PPM_MAX, Number(ppm) || 0));
    const ppmSlider = $('ppm-slider');
    const ppmDisplay = $('ppm-display');
    if (ppmSlider) ppmSlider.value = sliderFromPpm(n);
    if (ppmDisplay) ppmDisplay.innerText = formatPpm(n);
    S.ppmTouchTs = Date.now();
    if (apply) applySettings({ frequency_correction: n });
}

export function autoScaleFft() {
    const fft = getSpecSmooth() || S.lastFFT;
    if (!fft || !fft.length) return;
    triggerAutoRange(fft);
    renderSpectrum(S.lastFFT);
}

export function maxZoom() {
    const canvas = $('waterfall-canvas');
    const width = Math.max(64, Math.min(canvas ? canvas.width : 1024, 8192));
    const target = S.sampleRate / (TARGET_HZ_PER_BIN * width);
    const cap = MAX_FFT_INPUT / width;
    return Math.max(1, Math.min(target, cap));
}

export function freqFromX(clientX, rect) {
    const u = (clientX - rect.left) / Math.max(1, rect.width);
    return S.centerFreq + (u - 0.5) * S.actualSpan;
}

export function markGesture() {
    S.gestureGuardUntil = performance.now() + 400;
}

let renderQueued = false;
export function requestRender() {
    if (renderQueued) return;
    renderQueued = true;
    requestAnimationFrame(() => {
        renderQueued = false;
        updateDisplay();
    });
}

export function spanLimits() {
    return [S.sampleRate / maxZoom(), S.sampleRate];
}

export function clampSpan(span) {
    const [lo, hi] = spanLimits();
    return Math.min(hi, Math.max(lo, span));
}

export function applyView(span, centre) {
    if (!isFinite(span) || !isFinite(centre)) return;
    beginHistoryTransform();
    span = clampSpan(span);

    const lo = S.hwCenterFreq - S.sampleRate / 2 + span / 2;
    const hi = S.hwCenterFreq + S.sampleRate / 2 - span / 2;
    centre = lo <= hi ? Math.min(hi, Math.max(lo, centre)) : S.hwCenterFreq;

    const prevZoom = S.zoom;
    S.zoom = S.sampleRate / span;
    compensateZoomDb(prevZoom, S.zoom);
    S.actualSpan = span;
    S.centerFreq = Math.round(centre);
    const zoomSlider = $('zoom-slider');
    const zoomDisplay = $('zoom-display');
    const mz = maxZoom();
    if (zoomSlider) zoomSlider.value = mz > 1 ? Math.log(S.zoom) / Math.log(mz) : 0;
    if (zoomDisplay) zoomDisplay.innerText = `x${S.zoom.toFixed(1)}`;

    markGesture();
    scheduleControl({ zoom: S.zoom, view_center_freq: S.centerFreq });
    scheduleSavePrefs();
    requestRender();
}

export function applyZoom(newZoom, anchorFreq) {
    if (!isFinite(newZoom)) return;
    const z = Math.min(maxZoom(), Math.max(1, newZoom));
    const span = clampSpan(S.sampleRate / z);
    const span0 = S.actualSpan > 0 ? S.actualSpan : S.sampleRate;
    const u = isFinite(anchorFreq)
        ? (anchorFreq - (S.centerFreq - span0 / 2)) / span0
        : 0.5;
    const centre = isFinite(anchorFreq)
        ? anchorFreq - (u - 0.5) * span
        : S.centerFreq;
    applyView(span, centre);
}

export function clampRange(range) {
    return Math.min(180, Math.max(5, range));
}

export function dbAt(frac) {
    return S.fftMax - frac * (S.fftMax - S.fftMin);
}

export function setDbWindow(topDb, range) {
    if (!isFinite(topDb)) return;
    range = clampRange(range);
    let hi = topDb;
    let lo = hi - range;
    if (hi > 50) { hi = 50; lo = hi - range; }
    if (lo < -200) { lo = -200; hi = lo + range; }

    S.fftMin = Math.round(lo * 10) / 10;
    S.fftMax = Math.round(hi * 10) / 10;
    const fftMinInput = $('fft-min');
    const fftMaxInput = $('fft-max');
    if (fftMinInput) fftMinInput.value = S.fftMin;
    if (fftMaxInput) fftMaxInput.value = S.fftMax;
    markGesture();
    scheduleSavePrefs();
    renderSpectrum(S.lastFFT);
}

export function applyDbRange(newRange, anchorFrac) {
    if (!isFinite(newRange)) return;
    anchorFrac = clamp01(isFinite(anchorFrac) ? anchorFrac : 0.5);
    const range = clampRange(newRange);
    const anchorDb = dbAt(anchorFrac);
    setDbWindow(anchorDb + anchorFrac * range, range);
}

export function applyPanFreq(center0, dxFrac) {
    applyView(S.actualSpan, center0 - dxFrac * S.actualSpan);
}

export function applyPanDb(anchorDb, range, frac) {
    setDbWindow(anchorDb + clamp01(frac) * range, range);
}

export function tuneAt(clientX, rect) {
    if (blocked()) return;
    const oldFreq = S.demodFreq;
    const raw = S.centerFreq + (clientX - rect.left) / Math.max(1, rect.width) * S.actualSpan
        - S.actualSpan / 2;
    S.demodFreq = snapTuneFreq(raw);
    const demodFreqInput = $('demod-freq-input');
    if (demodFreqInput) demodFreqInput.value = S.demodFreq;
    applyStickyStepBand(oldFreq);
    scheduleControl({ demod_freq: S.demodFreq });
    scheduleSavePrefs();
    requestRender();
}

export function attachGestures(el) {
    if (!el) return;
    const spectrumCanvas = $('spectrum-canvas');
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
                dx: sepX,
                dy: sepY,
                axis: sepX >= sepY ? 'h' : 'v',
                span: S.actualSpan,
                range: S.fftMax - S.fftMin,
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
                if (Math.abs(dx) >= Math.abs(dy)) {
                    mode = 'pan';
                    pan0 = { center: S.centerFreq, x: tap.x };
                } else {
                    mode = 'dbpan';
                    pan0 = {
                        y: tap.y,
                        range: S.fftMax - S.fftMin,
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
            const rx = pinch0.dx >= 16
                ? Math.max(0.25, Math.abs(a.x - b.x) / pinch0.dx) : 1;
            const span = clampSpan(pinch0.span / rx);
            const u = (mx - rect.left) / Math.max(1, rect.width);
            applyView(span, pinch0.freq - (u - 0.5) * span);
        } else {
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
                if (el === spectrumCanvas && S.bookmarkHits.length) {
                    const lx = e.clientX - rect.left;
                    const ly = e.clientY - rect.top;
                    hitBm = S.bookmarkHits.find(h => lx >= h.x1 && lx <= h.x2 && ly >= h.y1 && ly <= h.y2);
                }
                const ui = getUi();
                if (hitBm && ui && ui.tuneTo) {
                    ui.tuneTo(hitBm.bm);
                } else {
                    if (el === spectrumCanvas && S.bandAutoMode && inRibbon(e)) {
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
            applyDbRange((S.fftMax - S.fftMin) * Math.exp(dy * 0.0015), frac);
        } else {
            applyZoom(S.zoom * Math.exp(-dy * 0.0025), freqFromX(e.clientX, rect));
        }
    }, { passive: false });
}

export function initControlBindings() {
    const tuneStepSelect = $('tune-step');
    const stickyTuningCheckbox = $('sticky-tuning');
    const demodModeSelect = $('demod-mode');
    const demodBwSelect = $('demod-bw');
    const stereoIndicator = $('stereo-indicator');
    const gainSlider = $('gain-slider');
    const gainDisplay = $('gain-display');
    const gainAuto = $('gain-auto');
    const sampleRateSelect = $('sample-rate-select');
    const antennaSelect = $('antenna-select');
    const bandwidthSelect = $('bandwidth-select');
    const ppmSlider = $('ppm-slider');
    const ppmDisplay = $('ppm-display');
    const ppmZeroBtn = $('ppm-zero-btn');
    const fftMinInput = $('fft-min');
    const fftMaxInput = $('fft-max');
    const autoRangeBtn = $('auto-range-btn');
    const zoomSlider = $('zoom-slider');
    const setCenterBtn = $('set-center-btn');
    const setDemodBtn = $('set-demod-btn');
    const fftEnableCb = $('fft-enable-checkbox');
    const fftFpsSelect = $('fft-fps-select');

    if (stickyTuningCheckbox) {
        stickyTuningCheckbox.checked = S.stickyTuning;
        stickyTuningCheckbox.onchange = () => {
            S.stickyTuning = stickyTuningCheckbox.checked;
            try { localStorage.setItem(STICKY_KEY, S.stickyTuning ? '1' : '0'); } catch (e) { /* ignore */ }
            if (S.stickyTuning) applyStickyStep(true);
        };
    }

    if (tuneStepSelect) {
        tuneStepSelect.value = String(S.tuneStep);
        if (tuneStepSelect.value !== String(S.tuneStep)) {
            S.tuneStep = parseInt(tuneStepSelect.value, 10) || 1000;
            tuneStepSelect.value = String(S.tuneStep);
        }
        tuneStepSelect.onchange = () => {
            setTuneStep(parseInt(tuneStepSelect.value, 10), true);
        };
    }

    if (demodModeSelect) {
        demodModeSelect.onchange = () => {
            const mode = demodModeSelect.value;
            // remembered width first, then the mode's own default
            updateBwOptions(mode);
            applyStickyStep(true);
            const ctrlPromise = updateControl({ demod_mode: mode, demod_bw: S.demodBw });
            if (stereoIndicator) stereoIndicator.innerText = 'Stereo: -';
            if (hooks.updateDecoderModeTag) hooks.updateDecoderModeTag(mode);
            scheduleSavePrefs();
            updateDisplay();
            if (hooks.updateRecordingUi) hooks.updateRecordingUi();
            if (S.audioStreaming && (mode === 'RAW') !== S.activeAudioRaw) {
                ctrlPromise.then(() => {
                    if (!S.audioStreaming) return;
                    if (hooks.stopAudioMSE) hooks.stopAudioMSE();
                    if (hooks.startAudioMSE) hooks.startAudioMSE();
                });
            }
        };
    }

    if (demodBwSelect) {
        demodBwSelect.onchange = () => {
            S.demodBw = parseInt(demodBwSelect.value, 10);
            if (demodModeSelect) rememberBw(demodModeSelect.value, S.demodBw);
            const ctrlPromise = updateControl({ demod_bw: S.demodBw });
            scheduleSavePrefs();
            updateDisplay();
            if (S.audioStreaming && demodModeSelect && demodModeSelect.value === 'RAW') {
                ctrlPromise.then(() => {
                    if (!S.audioStreaming) return;
                    if (hooks.stopAudioMSE) hooks.stopAudioMSE();
                    if (hooks.startAudioMSE) hooks.startAudioMSE();
                });
            }
        };
    }

    if (gainSlider && gainDisplay) {
        gainSlider.oninput = () => {
            const val = parseFloat(gainSlider.value);
            gainDisplay.innerText = `${val.toFixed(1)} dB`;
        };
        gainSlider.onchange = () => {
            if (gainAuto) gainAuto.checked = false;
            applySettings({ gain: parseFloat(gainSlider.value), auto_gain: false });
        };
    }
    if (gainAuto) {
        gainAuto.onchange = () => {
            if (gainAuto.checked) {
                applySettings({ auto_gain: true });
            } else if (gainSlider) {
                applySettings({ gain: parseFloat(gainSlider.value), auto_gain: false });
            }
        };
    }
    if (sampleRateSelect) {
        sampleRateSelect.onchange = () => applySettings({ sample_rate: Number(sampleRateSelect.value) });
    }
    if (antennaSelect) {
        antennaSelect.onchange = () => applySettings({ antenna: antennaSelect.value });
    }
    if (bandwidthSelect) {
        bandwidthSelect.onchange = () => applySettings({ bandwidth: Number(bandwidthSelect.value) });
    }
    if (ppmSlider && ppmDisplay) {
        ppmSlider.oninput = () => {
            const n = ppmFromSlider(ppmSlider.value);
            ppmDisplay.innerText = formatPpm(n);
            S.ppmTouchTs = Date.now();
        };
        ppmSlider.onchange = () => setPpm(ppmFromSlider(ppmSlider.value), true);
    }
    if (ppmZeroBtn) ppmZeroBtn.onclick = () => setPpm(0, true);

    if (fftMinInput) {
        fftMinInput.oninput = () => {
            S.fftMin = Math.min(parseFloat(fftMinInput.value), S.fftMax - 5);
            fftMinInput.value = S.fftMin;
            scheduleSavePrefs();
            renderSpectrum(S.lastFFT);
        };
    }
    if (fftMaxInput) {
        fftMaxInput.oninput = () => {
            S.fftMax = Math.max(parseFloat(fftMaxInput.value), S.fftMin + 5);
            fftMaxInput.value = S.fftMax;
            scheduleSavePrefs();
            renderSpectrum(S.lastFFT);
        };
    }
    if (autoRangeBtn) autoRangeBtn.onclick = () => autoScaleFft();
    if (zoomSlider) {
        zoomSlider.oninput = () => {
            applyZoom(Math.pow(maxZoom(), parseFloat(zoomSlider.value)), S.demodFreq);
        };
    }
    if (setCenterBtn) {
        setCenterBtn.onclick = () => {
            const cfi = $('center-freq-input');
            const f = parseFloat(cfi ? cfi.value : '');
            if (!isFinite(f)) return;
            const oldFreq = S.demodFreq;
            S.hwCenterFreq = f;
            S.centerFreq = f;
            updateControl({ center_freq: f, view_center_freq: f });
            S.demodFreq = f;
            applyStickyStepBand(oldFreq);
            updateControl({ demod_freq: f });
            updateDisplay();
        };
    }
    if (setDemodBtn) {
        setDemodBtn.onclick = () => {
            const dfi = $('demod-freq-input');
            const f = parseFloat(dfi ? dfi.value : '');
            if (!isFinite(f)) return;
            const oldFreq = S.demodFreq;
            S.demodFreq = f;
            applyStickyStepBand(oldFreq);
            updateControl({ demod_freq: f });
            scheduleSavePrefs();
            updateDisplay();
        };
    }
    if (fftEnableCb) {
        S.fftEnabled = !!fftEnableCb.checked;
        fftEnableCb.onchange = (e) => {
            S.fftEnabled = !!e.target.checked;
            updateControl({ fft_enabled: S.fftEnabled });
            scheduleSavePrefs();
            updateDisplay();
            syncFftBtn();
        };
        // top-bar toggle mirrors the Display panel checkbox
        const fftBtn = $('top-fft-btn');
        const syncFftBtn = () => {
            if (fftBtn) fftBtn.setAttribute('aria-pressed', String(S.fftEnabled));
        };
        syncFftBtn();
        if (fftBtn) {
            fftBtn.onclick = () => {
                fftEnableCb.checked = !S.fftEnabled;
                fftEnableCb.onchange({ target: fftEnableCb });
            };
        }
    }
    if (fftFpsSelect) {
        fftFpsSelect.onchange = () => {
            updateControl({ fft_fps: Number(fftFpsSelect.value) });
            scheduleSavePrefs();
        };
    }

    attachGestures($('waterfall-canvas'));
    attachGestures($('spectrum-canvas'));
}
