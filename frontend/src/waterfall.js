import { blocked } from './lock.js';
import { S, CANVAS_FONT_MONO, clampToHwBand } from './state.js';
import { $, getUi, isMobileViewport, scaleHeight, formatFreq, formatScaleFreq, formatSpan, getNiceInterval } from './utils.js';
import { updateControl, scheduleSavePrefs } from './api.js';
import { hotLut, getHotColor } from './colormap.js';
import { PacketParser, decodeSpectrumDb } from './stream_codec.js';
import {
    setBandAutoMode, drawBandRibbon, bandHintAt, applyBandHint,
    bandRibbonFreq, inRibbon, ribbonBandAt, showBandTip, hideBandTip,
    drawSpectrumBookmarks,
} from './ribbon.js';

export {
    getHotColor,
    PacketParser, decodeSpectrumDb,
    setBandAutoMode, bandHintAt, applyBandHint, bandRibbonFreq, inRibbon, ribbonBandAt,
};

const TICK_PX = 120;

const canvas = $('waterfall-canvas');
const ctx = canvas ? canvas.getContext('2d', { alpha: false }) : null;
const spectrumCanvas = $('spectrum-canvas');
const tctx = spectrumCanvas ? spectrumCanvas.getContext('2d') : null;
const scaleCanvas = $('scale-canvas');
const sctx = scaleCanvas ? scaleCanvas.getContext('2d') : null;

const wfBuffer = document.createElement('canvas');
const wfCtx = wfBuffer.getContext('2d', { alpha: false });
const wfSnapshot = document.createElement('canvas');
const wfSnapshotCtx = wfSnapshot.getContext('2d', { alpha: false });

let wfView = null;
let wfSnapView = null;
let wfTransformUntil = 0;
let wfRebuildKey = '';
let lastRow = null;
let rowImage = null;
let specSmooth = null;

let lastFftView = null;
let scaleDragActive = false;

const hooks = {
    renderFab: null,
    applyView: null,
    setDemodFreq: null,
    snapTuneFreq: null,
    applyStickyStepBand: null,
    reRegisterSession: null,
};

export function registerWaterfallHooks(h) {
    Object.assign(hooks, h);
}

export function resetWaterfallOnDeviceSwitch() {
    wfView = null;
    wfSnapView = null;
    wfRebuildKey = '';
    lastRow = null;
    specSmooth = null;
    lastFftView = null;
    if (wfCtx) {
        wfCtx.fillStyle = '#0f1115';
        wfCtx.fillRect(0, 0, wfBuffer.width, wfBuffer.height);
    }
}

export function getSpecSmooth() {
    return specSmooth;
}

export function zoomFloorDb(z) {
    return 10 * Math.log10(Math.max(1, z));
}

export function compensateZoomDb(prevZoom, newZoom) {
    if (!isFinite(prevZoom) || !isFinite(newZoom)) return;
    const shift = zoomFloorDb(prevZoom) - zoomFloorDb(newZoom);
    if (!shift) return;
    S.fftMin += shift;
    S.fftMax += shift;
    const fftMinInput = $('fft-min');
    const fftMaxInput = $('fft-max');
    if (fftMinInput) fftMinInput.value = Math.round(S.fftMin * 10) / 10;
    if (fftMaxInput) fftMaxInput.value = Math.round(S.fftMax * 10) / 10;
}

const SPEC_ATTACK = 0.55;
const SPEC_DECAY = 0.16;

export function smoothSpectrum(fft, bypass = false) {
    if (!fft || !fft.length) return null;
    if (bypass || !specSmooth || specSmooth.length !== fft.length) {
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

export function viewMapping() {
    return {
        center: S.centerFreq,
        span: S.actualSpan,
        max: S.fftMax,
        range: Math.max(1e-6, S.fftMax - S.fftMin),
    };
}

export function historyTransform(prev, next, w) {
    return {
        xScale: prev.span / next.span,
        dx: ((prev.center - prev.span / 2) - (next.center - next.span / 2)) / next.span * w,
        yScale: 1,
        dy: 0,
    };
}

export function beginHistoryTransform() {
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

function rebuildFromSnapshot() {
    const w = wfBuffer.width;
    const h = wfBuffer.height;
    if (!wfSnapView || w < 2 || h < 2) return;

    const key = `${S.centerFreq}|${S.actualSpan}|${S.fftMax}|${S.fftMin}`;
    if (key === wfRebuildKey) return;
    wfRebuildKey = key;

    const t = historyTransform(wfSnapView, viewMapping(), w);
    const dx = Math.abs(t.xScale - 1) < 1e-3 ? Math.round(t.dx) : t.dx;

    wfCtx.globalCompositeOperation = 'copy';
    wfCtx.fillStyle = '#0f1115';
    wfCtx.fillRect(0, 0, w, h);
    wfCtx.globalCompositeOperation = 'source-over';
    wfCtx.drawImage(wfSnapshot, 0, 0, w, h, dx, 0, w * t.xScale, h);
}

function putTopRow() {
    if (!lastRow || lastRow.width !== wfBuffer.width) return;
    wfCtx.putImageData(lastRow, 0, 0);
}

function buildRow(fft) {
    const w = wfBuffer.width;
    if (!rowImage || rowImage.width !== w) rowImage = new ImageData(w, 1);
    const row = rowImage;
    const data = row.data;
    const range = Math.max(1e-6, S.fftMax - S.fftMin);
    const scale = 255 / range;
    const n = fft.length;
    const shifted = lastFftView && lastFftView.span > 0 && S.actualSpan > 0
        && (Math.abs(lastFftView.center - S.centerFreq) > 1 || Math.abs(lastFftView.span - S.actualSpan) > 1);
    const viewStart = S.centerFreq - S.actualSpan / 2;
    const fftStart = shifted ? lastFftView.center - lastFftView.span / 2 : 0;
    const fftSpan = shifted ? lastFftView.span : 1;

    for (let x = 0; x < w; x++) {
        let i;
        if (shifted) {
            const f = viewStart + (x / w) * S.actualSpan;
            i = Math.floor(((f - fftStart) / fftSpan) * n);
            if (i < 0 || i >= n) {
                const p = x * 4;
                data[p] = 15;
                data[p + 1] = 17;
                data[p + 2] = 21;
                data[p + 3] = 255;
                continue;
            }
        } else {
            i = Math.min(n - 1, Math.floor(x * n / w));
        }
        let v = ((fft[i] - S.fftMin) * scale) | 0;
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

function drawWaterfallDisabledOverlay() {
    if (!ctx || !canvas || S.fftEnabled !== false) return;
    const w = canvas.width;
    const h = canvas.height;
    if (w < 4 || h < 4) return;
    const dpi = canvas.clientWidth > 0 ? (w / canvas.clientWidth) : (window.devicePixelRatio || 1);
    const mobile = isMobileViewport();
    const fontSize = Math.round((mobile ? 14 : 13) * dpi);
    const label = 'FFT not enabled';

    ctx.save();
    ctx.fillStyle = 'rgba(15, 17, 21, 0.58)';
    ctx.fillRect(0, 0, w, h);

    ctx.font = `600 ${fontSize}px ${CANVAS_FONT_MONO}`;
    const m = ctx.measureText ? ctx.measureText(label) : null;
    const tw = (m && typeof m.width === 'number') ? m.width : label.length * fontSize * 0.62;
    const padX = Math.round(16 * dpi);
    const padY = Math.round(9 * dpi);
    const bw = Math.min(w - Math.round(16 * dpi), tw + padX * 2);
    const bh = fontSize + padY * 2;
    const bx = (w - bw) * 0.5;
    const by = (h - bh) * 0.5;
    const rad = Math.round(8 * dpi);

    ctx.fillStyle = 'rgba(22, 24, 30, 0.92)';
    ctx.strokeStyle = 'rgba(148, 163, 184, 0.35)';
    ctx.lineWidth = Math.max(1, dpi);
    if (typeof ctx.beginPath === 'function' && typeof ctx.roundRect === 'function') {
        ctx.beginPath();
        ctx.roundRect(bx, by, bw, bh, rad);
        ctx.fill();
        ctx.stroke();
    } else {
        ctx.fillRect(bx, by, bw, bh);
        ctx.strokeRect(bx, by, bw, bh);
    }

    ctx.fillStyle = '#cbd5e1';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(label, w * 0.5, h * 0.5 + 0.5 * dpi);
    ctx.restore();
}

export function renderWaterfall(fft) {
    if (!ctx) return;
    const w = wfBuffer.width;
    const h = wfBuffer.height;
    if (w < 1 || h < 1) return;

    if (fft && fft.length) lastRow = buildRow(fft);
    if (!lastRow) {
        if (S.fftEnabled === false) {
            ctx.fillStyle = '#0f1115';
            ctx.fillRect(0, 0, canvas.width, canvas.height);
            drawWaterfallDisabledOverlay();
        }
        return;
    }

    if (transformActive()) {
        rebuildFromSnapshot();
        putTopRow();
    } else {
        wfSnapView = null;
        wfCtx.globalCompositeOperation = 'copy';
        wfCtx.drawImage(wfBuffer, 0, 1);
        wfCtx.globalCompositeOperation = 'source-over';
        putTopRow();
    }
    wfView = viewMapping();

    ctx.drawImage(wfBuffer, 0, 0);
    drawWaterfallDisabledOverlay();
}

export function redrawWaterfall() {
    if (!ctx) return;
    if (transformActive()) {
        rebuildFromSnapshot();
        putTopRow();
        wfView = viewMapping();
        ctx.drawImage(wfBuffer, 0, 0);
        drawWaterfallDisabledOverlay();
        return;
    }
    if (S.fftEnabled === false) {
        if (wfBuffer.width > 0 && wfBuffer.height > 0) {
            ctx.drawImage(wfBuffer, 0, 0);
        } else {
            ctx.fillStyle = '#0f1115';
            ctx.fillRect(0, 0, canvas.width, canvas.height);
        }
        drawWaterfallDisabledOverlay();
    } else if (wfView && wfBuffer.width > 0 && wfBuffer.height > 0) {
        ctx.drawImage(wfBuffer, 0, 0);
    }
}

export function drawFrequencyScale() {
    if (!scaleCanvas || !sctx) return;
    const wLogical = scaleCanvas.clientWidth;
    const mobile = isMobileViewport();
    const sh = scaleHeight();
    sctx.clearRect(0, 0, wLogical, sh);
    sctx.fillStyle = '#0f1115';
    sctx.fillRect(0, 0, wLogical, sh);

    const y0 = 0;
    sctx.strokeStyle = 'rgba(148, 163, 184, 0.42)';
    sctx.fillStyle = '#a8aebc';
    sctx.font = `500 ${mobile ? '13.5px' : '12.5px'} ${CANVAS_FONT_MONO}`;
    sctx.textAlign = 'center';

    const span = S.actualSpan;
    const startFreq = S.centerFreq - span / 2;
    const endFreq = S.centerFreq + span / 2;
    const targetTicks = Math.max(3, Math.floor(wLogical / (mobile ? 130 : TICK_PX)));
    const interval = getNiceInterval(span, targetTicks);
    const firstTick = Math.ceil(startFreq / interval) * interval;

    sctx.beginPath();
    sctx.moveTo(0, y0 + 0.5);
    sctx.lineTo(wLogical, y0 + 0.5);
    sctx.stroke();

    for (let f = firstTick; f <= endFreq; f += interval) {
        if (f < 0) continue;
        const x = ((f - startFreq) / span) * wLogical;
        if (x < -10 || x > wLogical + 10) continue;
        sctx.beginPath();
        sctx.moveTo(x, y0);
        sctx.lineTo(x, y0 + 5);
        sctx.stroke();
        sctx.fillText(formatScaleFreq(f), x, y0 + (mobile ? 21 : 19));
    }
}

function scaleFreq(event) {
    if (!(S.actualSpan > 0) || !scaleCanvas) return null;
    const rect = scaleCanvas.getBoundingClientRect();
    if (!rect.width) return null;
    const x = event.clientX - rect.left;
    return (S.centerFreq - S.actualSpan / 2) + (x / rect.width) * S.actualSpan;
}

export function passbandEdges() {
    const demodModeSelect = $('demod-mode');
    const mode = demodModeSelect ? demodModeSelect.value : 'AM';
    if (mode === 'USB' || mode === 'SAM-U') return [S.demodFreq, S.demodFreq + S.demodBw];
    if (mode === 'LSB' || mode === 'SAM-L') return [S.demodFreq - S.demodBw, S.demodFreq];
    return [S.demodFreq - S.demodBw / 2, S.demodFreq + S.demodBw / 2];
}

let levelTs = 0;
let levelDb = -200;

export function updateLevel(fft) {
    const now = performance.now();
    if (now - levelTs < 100) return;
    levelTs = now;
    if (!fft || !fft.length || !(S.actualSpan > 0)) return;
    const n = fft.length;
    const [lo, hi] = passbandEdges();
    const start = S.centerFreq - S.actualSpan / 2;
    let i0 = Math.floor((lo - start) / S.actualSpan * n);
    let i1 = Math.ceil((hi - start) / S.actualSpan * n);
    const levelText = $('level-text');
    const levelBar = $('level-bar');
    if (i1 < 0 || i0 > n - 1) {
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
        const frac = Math.min(1, Math.max(0, (levelDb - S.fftMin) / Math.max(1, S.fftMax - S.fftMin)));
        levelBar.style.width = (frac * 100).toFixed(0) + '%';
    }
}

export function triggerAutoRange(fft) {
    if (!fft || !fft.length) return;
    let sum = 0;
    let max = -200;
    for (let i = 0; i < fft.length; i++) {
        sum += fft[i];
        if (fft[i] > max) max = fft[i];
    }
    const avg = sum / fft.length;
    S.fftMin = Math.round(avg - 6);
    S.fftMax = Math.round(max + 3);
    const fftMinInput = $('fft-min');
    const fftMaxInput = $('fft-max');
    if (fftMinInput) fftMinInput.value = S.fftMin;
    if (fftMaxInput) fftMaxInput.value = S.fftMax;
    scheduleSavePrefs();
}

export function renderSpectrum(fft) {
    if (!spectrumCanvas || !tctx) return;
    const wLogical = spectrumCanvas.clientWidth;
    const hLogical = spectrumCanvas.clientHeight;
    tctx.clearRect(0, 0, wLogical, hLogical);

    const span = S.actualSpan;
    const startFreq = S.centerFreq - span / 2;
    const endFreq = S.centerFreq + span / 2;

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

    const dBRange = Math.max(1, S.fftMax - S.fftMin);
    const aInterval = getNiceInterval(dBRange, Math.max(4, Math.floor(hLogical / 42)));
    const firstATick = Math.ceil(S.fftMin / aInterval) * aInterval;
    tctx.fillStyle = 'rgba(168, 174, 188, 0.84)';
    tctx.font = `500 ${mobile ? '13px' : '12px'} ${CANVAS_FONT_MONO}`;
    tctx.textAlign = 'left';
    for (let db = firstATick; db <= S.fftMax; db += aInterval) {
        const y = hLogical - ((db - S.fftMin) / dBRange) * hLogical;
        tctx.beginPath();
        tctx.strokeStyle = 'rgba(148, 163, 184, 0.14)';
        tctx.moveTo(0, y);
        tctx.lineTo(wLogical, y);
        tctx.stroke();
        tctx.fillText(db.toFixed(0), 4, y - 2);
    }

    drawBandRibbon(tctx, wLogical);

    const trace = (specSmooth && fft && specSmooth.length === fft.length) ? specSmooth : fft;
    if (trace && trace.length > 0) {
        const fftCenter = lastFftView ? lastFftView.center : S.centerFreq;
        const fftSpan = (lastFftView && lastFftView.span > 0) ? lastFftView.span : span;
        const fftStart = fftCenter - fftSpan / 2;
        const n = trace.length;
        let xFirst = 0;
        let xLast = wLogical;
        tctx.beginPath();
        tctx.strokeStyle = '#8ab4f8';
        tctx.lineWidth = 1.5;
        for (let i = 0; i < n; i++) {
            const f = fftStart + (i / (n - 1)) * fftSpan;
            const x = ((f - startFreq) / span) * wLogical;
            const y = hLogical - ((trace[i] - S.fftMin) / dBRange) * hLogical;
            if (i === 0) {
                xFirst = x;
                tctx.moveTo(x, y);
            } else {
                tctx.lineTo(x, y);
            }
            if (i === n - 1) xLast = x;
        }
        tctx.stroke();

        tctx.lineTo(xLast, hLogical);
        tctx.lineTo(xFirst, hLogical);
        tctx.closePath();
        tctx.fillStyle = 'rgba(138, 180, 248, 0.13)';
        tctx.fill();
    }

    const [dStart, dEnd] = passbandEdges();
    const x1 = ((dStart - startFreq) / span) * wLogical;
    const x2 = ((dEnd - startFreq) / span) * wLogical;
    tctx.fillStyle = 'rgba(138, 180, 248, 0.16)';
    tctx.fillRect(x1, 0, x2 - x1, hLogical);

    const cx = ((S.demodFreq - startFreq) / span) * wLogical;
    tctx.fillStyle = '#f0c36d';
    tctx.fillRect(cx - 1, 0, 2, hLogical);

    drawSpectrumBookmarks(tctx, startFreq, endFreq, span, wLogical, hLogical);
}

export function updateDisplay() {
    redrawWaterfall();
    const centerEl = $('center-freq-display');
    if (centerEl) centerEl.innerText = formatFreq(S.centerFreq);
    const demodEl = $('demod-freq-display');
    if (demodEl) demodEl.innerText = `Demod: ${formatFreq(S.demodFreq)}`;
    const spanDisplay = $('span-display');
    if (spanDisplay) spanDisplay.innerText = `Span: ${formatSpan(S.actualSpan)}`;
    const mobileStatus = $('mobile-status');
    if (mobileStatus) mobileStatus.innerText = formatFreq(S.demodFreq);

    drawFrequencyScale();
    renderSpectrum(S.lastFFT);
    if (hooks.renderFab) hooks.renderFab(false);
    const ui = getUi();
    if (ui && ui.onTune) ui.onTune();
}

export function resizeCanvas() {
    if (!canvas || !ctx || !spectrumCanvas || !tctx || !scaleCanvas || !sctx) return;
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

    if (S.sessionId) updateControl({ canvas_width: canvas.width });
    updateDisplay();
}

const spectrumBuffer = new Float32Array(8192);
let fftAbort = null;
let fftReconnectTimer = null;
let fftStreamGen = 0;

// -- measured FFT frame rate (Display panel readout) ----------------------
let fpsFrames = 0;
let fpsWindowStart = 0;
let fpsValue = 0;
let fpsIdleTicks = 0;

function paintFftFps() {
    const el = $('fft-fps-live');
    if (!el) return;
    if (fpsValue > 0) {
        el.textContent = `${fpsValue >= 100 ? fpsValue.toFixed(0) : fpsValue.toFixed(1)} fps`;
        el.classList.remove('muted');
    } else {
        el.textContent = '--';
        el.classList.add('muted');
    }
}

/** Recompute the measured FFT rate; called once per second by the UI ticker. */
export function refreshFftFps() {
    const now = performance.now();
    if (!fpsWindowStart) {
        fpsWindowStart = now;
        fpsFrames = 0;
        return 0;
    }
    const dt = (now - fpsWindowStart) / 1000;
    if (dt <= 0) return fpsValue;
    fpsValue = fpsFrames / dt;
    fpsFrames = 0;
    fpsWindowStart = now;
    // two idle windows in a row means the stream really stopped
    if (fpsValue < 0.05) {
        fpsIdleTicks += 1;
        if (fpsIdleTicks >= 2) fpsValue = 0;
    } else {
        fpsIdleTicks = 0;
    }
    paintFftFps();
    return fpsValue;
}

/** Forget the measurement (stream stopped / session changed). */
export function resetFftFps() {
    fpsFrames = 0;
    fpsWindowStart = 0;
    fpsValue = 0;
    fpsIdleTicks = 0;
    paintFftFps();
}

export function getFftFps() {
    return fpsValue;
}

export function handleFFTPacket(packet) {
    if (packet.length < 34) return;
    fpsFrames += 1;

    const dv = new DataView(packet.buffer, packet.byteOffset, packet.byteLength);
    const hwCenter = dv.getFloat64(0, true);
    const viewCenter = dv.getFloat64(8, true);
    const sRate = dv.getFloat64(16, true);
    const zoomVal = dv.getFloat32(24, true);
    const actSpan = dv.getFloat32(28, true);

    const prevFftView = lastFftView;
    const actSpanVal = actSpan || sRate / zoomVal;
    lastFftView = { center: viewCenter, span: actSpanVal };
    const viewChanged = !prevFftView
        || Math.abs(prevFftView.center - viewCenter) > 1
        || Math.abs(prevFftView.span - actSpanVal) > 1;
    if (!scaleDragActive) {
        S.hwCenterFreq = hwCenter;
        S.sampleRate = sRate;
        const cfi = $('center-freq-input');
        if (cfi && document.activeElement !== cfi && Number(cfi.value) !== hwCenter) {
            cfi.value = hwCenter;
        }
    }
    if (!scaleDragActive && performance.now() > S.gestureGuardUntil) {
        if (viewCenter !== S.centerFreq || zoomVal !== S.zoom || actSpan !== S.actualSpan) {
            beginHistoryTransform();
            S.centerFreq = viewCenter;
            compensateZoomDb(S.zoom, zoomVal);
            S.zoom = zoomVal;
            S.actualSpan = actSpanVal;
            updateDisplay();
        }
    }

    const count = decodeSpectrumDb(packet.subarray(32), spectrumBuffer);
    S.lastFFT = spectrumBuffer.subarray(0, count);
    const skipSmooth = scaleDragActive || performance.now() <= S.gestureGuardUntil || viewChanged;
    smoothSpectrum(S.lastFFT, skipSmooth);
    renderSpectrum(S.lastFFT);
    renderWaterfall(S.lastFFT);
    updateLevel(S.lastFFT);

    if (!S.firstFFTTime) S.firstFFTTime = Date.now();
    if (!S.autoRangeDone && Date.now() - S.firstFFTTime > 2000) {
        triggerAutoRange(specSmooth || S.lastFFT);
        S.autoRangeDone = true;
    }
}

export function stopFFTStream() {
    fftStreamGen++;
    resetFftFps();
    if (fftReconnectTimer) {
        clearTimeout(fftReconnectTimer);
        fftReconnectTimer = null;
    }
    if (fftAbort) {
        try { fftAbort.abort(); } catch (e) { /* ignore */ }
        fftAbort = null;
    }
}

export async function startFFTStream() {
    stopFFTStream();
    if (!S.sessionId) return;
    const gen = fftStreamGen;
    let retry = 0;
    const connect = async () => {
        if (gen !== fftStreamGen || !S.sessionId) return;
        const ac = typeof AbortController !== 'undefined' ? new AbortController() : null;
        fftAbort = ac;
        let sessionGone = false;
        try {
            const response = await fetch(`/stream/fft_bin/${encodeURIComponent(S.sessionId)}`, ac ? { signal: ac.signal } : undefined);
            if (response.status === 404) {
                sessionGone = true;
                stopFFTStream();
                if (hooks.reRegisterSession) hooks.reRegisterSession();
                return;
            }
            if (!response.ok || !response.body) throw new Error(`stream ${response.status}`);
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
            if (fftAbort === ac) fftAbort = null;
            if (!sessionGone && gen === fftStreamGen && S.sessionId) {
                const delay = Math.min(5000, 500 * Math.pow(2, retry++));
                fftReconnectTimer = setTimeout(connect, delay);
            }
        }
    };
    connect();
}

export function initWaterfallBindings() {
    if (typeof window !== 'undefined' && window.addEventListener) {
        window.addEventListener('resize', resizeCanvas);
    }
    // 1 Hz ticker for the measured FFT rate readout
    if (typeof setInterval === 'function') {
        setInterval(refreshFftFps, 1000);
    }
    paintFftFps();
    if (spectrumCanvas) {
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
        spectrumCanvas.addEventListener('dblclick', (event) => {
            const freq = bandRibbonFreq(event);
            if (freq === null || !inRibbon(event)) return;
            const band = ribbonBandAt(event, freq);
            if (!band || !hooks.applyView) return;
            const span = Math.min(S.sampleRate, Math.max((band.hi - band.lo) * 1.1, 20000));
            hooks.applyView(span, (band.lo + band.hi) / 2);
        });
    }
    if (scaleCanvas) {
        const clampHwCenterFreq = (freq) => {
            if (S.hwFreqRange) return Math.max(0, clampToHwBand(freq));
            return Math.max(0, freq);
        };
        let scaleDrag = null;
        let suppressScaleClick = false;
        scaleCanvas.style.touchAction = 'none';

        scaleCanvas.addEventListener('pointerdown', (e) => {
            if (e.pointerType === 'mouse' && e.button !== 0) return;
            suppressScaleClick = false;
            if (blocked()) return;
            try { scaleCanvas.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
            scaleDrag = {
                pointerId: e.pointerId,
                startX: e.clientX,
                center0: S.centerFreq,
                active: false,
            };
        });

        scaleCanvas.addEventListener('pointermove', (e) => {
            if (!scaleDrag || e.pointerId !== scaleDrag.pointerId) return;
            const dx = e.clientX - scaleDrag.startX;
            if (!scaleDrag.active) {
                if (Math.abs(dx) <= 8) return;
                scaleDrag.active = true;
                scaleDragActive = true;
                scaleCanvas.classList.add('hw-drag');
            }
            const rect = scaleCanvas.getBoundingClientRect();
            const span = S.actualSpan > 0 ? S.actualSpan : S.sampleRate;
            const nextCenter = clampHwCenterFreq(scaleDrag.center0 - (dx / Math.max(1, rect.width)) * span);
            beginHistoryTransform();
            S.centerFreq = nextCenter;
            S.gestureGuardUntil = performance.now() + 400;
            updateDisplay();
        });

        const finishScaleDrag = (e) => {
            if (!scaleDrag || e.pointerId !== scaleDrag.pointerId) return;
            const wasActive = scaleDrag.active;
            const center0 = scaleDrag.center0;
            scaleDrag = null;
            scaleDragActive = false;
            scaleCanvas.classList.remove('hw-drag');
            if (!wasActive) return;

            suppressScaleClick = true;
            if (e.type === 'pointercancel') {
                beginHistoryTransform();
                S.centerFreq = center0;
                updateDisplay();
                return;
            }

            const newHwCenter = Math.round(clampHwCenterFreq(S.centerFreq));
            S.hwCenterFreq = newHwCenter;
            S.centerFreq = newHwCenter;
            const cfi = $('center-freq-input');
            if (cfi) cfi.value = newHwCenter;

            const halfBw = S.sampleRate / 2;
            const oldDemod = S.demodFreq;
            if (S.demodFreq < newHwCenter - halfBw || S.demodFreq > newHwCenter + halfBw) {
                S.demodFreq = newHwCenter;
                const dfi = $('demod-freq-input');
                if (dfi) dfi.value = newHwCenter;
                if (hooks.applyStickyStepBand) hooks.applyStickyStepBand(oldDemod);
            }

            S.gestureGuardUntil = performance.now() + 400;
            updateControl({
                center_freq: newHwCenter,
                view_center_freq: newHwCenter,
                demod_freq: Math.round(S.demodFreq),
            });
            scheduleSavePrefs();
            updateDisplay();
        };

        scaleCanvas.addEventListener('pointerup', finishScaleDrag);
        scaleCanvas.addEventListener('pointercancel', finishScaleDrag);

        scaleCanvas.addEventListener('click', (event) => {
            if (suppressScaleClick) {
                suppressScaleClick = false;
                return;
            }
            const freq = scaleFreq(event);
            if (freq !== null && hooks.setDemodFreq && hooks.snapTuneFreq) {
                hooks.setDemodFreq(hooks.snapTuneFreq(freq));
            }
        });
        scaleCanvas.addEventListener('wheel', (event) => {
            event.preventDefault();
            if (hooks.setDemodFreq) {
                hooks.setDemodFreq(S.demodFreq + (event.deltaY < 0 ? 1 : -1) * S.tuneStep);
            }
        }, { passive: false });
    }
}
