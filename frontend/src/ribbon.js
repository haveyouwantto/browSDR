import { blocked } from './lock.js';
import { S, CANVAS_FONT_MONO, BAND_AUTO_MODE_KEY, bwPresets } from './state.js';
import { $, getUi, isMobileViewport, formatScaleFreq, ICON_PATHS } from './utils.js';
import { BAND_PLAN, BAND_TYPE_COLORS, bandsAt, layoutBandLanes, fitBandLabel, formatBandFreq, formatBandRange } from './bandplan.js';

const RIBBON_LANES = 2;
const LANE_H = 16;
export const RIBBON_H = RIBBON_LANES * (LANE_H + 1) - 1;

const spectrumCanvas = $('spectrum-canvas');
const bandTip = $('band-tip');

let bandRibbonView = null;
let ribbonLayout = [];

function bandColor(type) {
    return BAND_TYPE_COLORS[type] || BAND_TYPE_COLORS.other || '#64748b';
}

export function setBandAutoMode(on) {
    S.bandAutoMode = !!on;
    try { localStorage.setItem(BAND_AUTO_MODE_KEY, on ? '1' : '0'); } catch (e) { /* ignore */ }
}

export function drawBandRibbon(tctx, w) {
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

export function showBandTip(event, freq) {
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

export function hideBandTip() {
    if (bandTip) bandTip.hidden = true;
}

export function drawSpectrumBookmarks(tctx, startFreq, endFreq, span, wLogical, hLogical) {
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
