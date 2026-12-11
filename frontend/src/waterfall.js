import { blocked } from './lock.js';
import { S, CANVAS_FONT_MONO, BAND_AUTO_MODE_KEY, bwPresets } from './state.js';
import { $, getUi, isMobileViewport, scaleHeight, formatFreq, formatScaleFreq, formatSpan, getNiceInterval, ICON_PATHS } from './utils.js';
import { BAND_PLAN, BAND_TYPE_COLORS, bandsAt, layoutBandLanes, fitBandLabel, formatBandFreq, formatBandRange } from './bandplan.js';
import { updateControl, scheduleSavePrefs } from './api.js';

const TICK_PX = 120;
const RIBBON_LANES = 2;
const LANE_H = 16;
const RIBBON_H = RIBBON_LANES * (LANE_H + 1) - 1;

const canvas = $('waterfall-canvas');
const ctx = canvas ? canvas.getContext('2d', { alpha: false }) : null;
const spectrumCanvas = $('spectrum-canvas');
const tctx = spectrumCanvas ? spectrumCanvas.getContext('2d') : null;
const scaleCanvas = $('scale-canvas');
const sctx = scaleCanvas ? scaleCanvas.getContext('2d') : null;
const bandTip = $('band-tip');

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

let bandRibbonView = null;
let ribbonLayout = [];
let lastFftView = null;
let scaleDragActive = false;

const hooks = {
    renderFab: null,
    applyView: null,
    setDemodFreq: null,
    snapTuneFreq: null,
    applyStickyStepBand: null,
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

const hotLut = buildWaterfallLut();

export function getHotColor(v) {
    const i = Math.max(0, Math.min(255, v | 0)) * 3;
    return [hotLut[i], hotLut[i + 1], hotLut[i + 2]];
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

function bandColor(type) {
    return BAND_TYPE_COLORS[type] || BAND_TYPE_COLORS.other || '#64748b';
}

export function setBandAutoMode(on) {
    S.bandAutoMode = !!on;
    try { localStorage.setItem(BAND_AUTO_MODE_KEY, on ? '1' : '0'); } catch (e) { /* ignore */ }
}

function drawBandRibbon(w) {
    const span = S.actualSpan;
    if (!span || !tctx) { ribbonLayout = []; return; }
    const start = S.centerFreq - span / 2;
    bandRibbonView = { start, span, width: w };
    ribbonLayout = layoutBandLanes(start, start + span, w, RIBBON_LANES, BAND_PLAN);
    if (!ribbonLayout.length) return;

    const mobile = isMobileViewport();
    tctx.save();
    tctx.font = `500 ${mobile ? '11.5px' : '11px'} ${CANVAS_FONT_MONO}`;
    tctx.textAlign = 'center';
    tctx.textBaseline = 'middle';
    const measure = (t) => {
        const m = tctx.measureText ? tctx.measureText(t) : null;
        return (m && typeof m.width === 'number') ? m.width : 0;
    };
    for (const it of ribbonLayout) {
        const y = 2 + it.lane * (LANE_H + 1);
        const bw = it.x2 - it.x1;
        const col = bandColor(it.band.type);
        tctx.globalAlpha = 0.20;
        tctx.fillStyle = col;
        tctx.fillRect(it.x1, y, bw, LANE_H);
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

export function bandHintAt(freq) {
    return bandsAt(freq, BAND_PLAN).find(b => b.mode) || null;
}

export function applyBandHint(band) {
    if (blocked()) return;
    if (!band || !band.mode) return;
    const demodModeSelect = $('demod-mode');
    const demodBwSelect = $('demod-bw');
    if (demodModeSelect && demodModeSelect.value !== band.mode) {
        demodModeSelect.value = band.mode;
        if (demodModeSelect.onchange) demodModeSelect.onchange();
    }
    const list = bwPresets[band.mode] || [];
    if (band.bw && list.includes(band.bw) && Math.round(S.demodBw) !== band.bw && demodBwSelect) {
        demodBwSelect.value = String(band.bw);
        if (demodBwSelect.onchange) demodBwSelect.onchange();
    }
}

export function bandRibbonFreq(event) {
    if (!bandRibbonView || !spectrumCanvas) return null;
    const rect = spectrumCanvas.getBoundingClientRect();
    if (!rect.width) return null;
    const x = event.clientX - rect.left;
    return bandRibbonView.start + (x / rect.width) * bandRibbonView.span;
}

export function inRibbon(event) {
    if (!spectrumCanvas) return false;
    const rect = spectrumCanvas.getBoundingClientRect();
    const y = event.clientY - rect.top;
    return y >= 0 && y < RIBBON_H + 5;
}

function scaleFreq(event) {
    if (!(S.actualSpan > 0) || !scaleCanvas) return null;
    const rect = scaleCanvas.getBoundingClientRect();
    if (!rect.width) return null;
    const x = event.clientX - rect.left;
    return (S.centerFreq - S.actualSpan / 2) + (x / rect.width) * S.actualSpan;
}

export function ribbonBandAt(event, freq) {
    if (ribbonLayout.length && spectrumCanvas) {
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
    if (freq !== null) {
        return bandsAt(freq, BAND_PLAN)[0] || null;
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
    range.textContent = formatBandRange ? formatBandRange(b.lo, b.hi) : `${formatBandFreq(b.lo)} – ${formatBandFreq(b.hi)}`;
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

function drawSpectrumBookmarks(startFreq, endFreq, span, wLogical, hLogical) {
    S.bookmarkHits = [];
    const ui = getUi();
    if (!ui || !ui.getBookmarks || !(span > 0) || !tctx) return;
    const list = ui.getBookmarks()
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

    const star = typeof Path2D === 'function' ? new Path2D(ICON_PATHS.star) : null;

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
        const label = rawName.length > 20 ? rawName.slice(0, 19) + '\u2026' : rawName;
        const iconW = star ? fontSize + 3 : 0;
        const tw = iconW + measure(label);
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
        if (star) {
            tctx.save();
            tctx.translate(px + 5, py + (rowH - fontSize) / 2);
            tctx.scale(fontSize / 24, fontSize / 24);
            tctx.fill(star);
            tctx.restore();
        }
        tctx.fillText(label, px + 5 + iconW, py + rowH / 2 + 0.5);

        S.bookmarkHits.push({ x1: px, y1: py, x2: px + pw, y2: py + rowH, bm });
    }
    tctx.restore();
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

    drawBandRibbon(wLogical);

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

    drawSpectrumBookmarks(startFreq, endFreq, span, wLogical, hLogical);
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

export class PacketParser {
    constructor(onPacket) {
        this.onPacket = onPacket;
        this.buffer = new Uint8Array(1024 * 256);
        this.ptr = 0;
        this.inEscape = false;
    }

    push(chunk) {
        for (let i = 0; i < chunk.length; i++) {
            const b = chunk[i];

            if (b === 0x7E) {
                if (this.ptr > 0) this.onPacket(this.buffer.slice(0, this.ptr));
                this.ptr = 0;
                this.inEscape = false;
                continue;
            }
            if (b === 0x7D) {
                this.inEscape = true;
                continue;
            }
            const val = this.inEscape ? (b ^ 0x20) : b;
            this.inEscape = false;
            if (this.ptr < this.buffer.length) {
                this.buffer[this.ptr++] = val;
            } else {
                this.ptr = 0;
                this.inEscape = false;
            }
        }
    }
}

export function decodeSpectrumDb(binData, outBuf) {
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

const spectrumBuffer = new Float32Array(8192);
let fftAbort = null;
let fftReconnectTimer = null;
let fftStreamGen = 0;

export function handleFFTPacket(packet) {
    if (packet.length < 34) return;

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

export async function startFFTStream() {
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
            const response = await fetch(`/stream/fft_bin/${S.sessionId}`, ac ? { signal: ac.signal } : undefined);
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

export function initWaterfallBindings() {
    if (typeof window !== 'undefined' && window.addEventListener) {
        window.addEventListener('resize', resizeCanvas);
    }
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
            if (S.hwFreqRange && S.hwFreqRange.maximum > S.hwFreqRange.minimum) {
                return Math.min(S.hwFreqRange.maximum, Math.max(S.hwFreqRange.minimum, freq));
            }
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
