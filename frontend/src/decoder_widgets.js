import { CANVAS_FONT_MONO } from './state.js';
import { fmtSI } from './utils.js';

const decoderSpecLin = new Float32Array(512);
let densityCanvas = null;
let densityCtx = null;
let densityImg = null;

async function copyTextToClipboard(text) {
    if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch (e) { /* fall back to execCommand on HTTP LAN */ }
    }
    if (typeof document === 'undefined' || !document.body || !document.createElement) return false;
    try {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.setAttribute('readonly', '');
        ta.style.position = 'fixed';
        ta.style.left = '-9999px';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        if (typeof ta.select === 'function') ta.select();
        const ok = typeof document.execCommand === 'function' ? document.execCommand('copy') : false;
        document.body.removeChild(ta);
        return ok;
    } catch (e) {
        return false;
    }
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

    // Continuous 2D PDF density cloud (rendered beneath grid overlays and sample points)
    const g = (typeof w.grid === 'number' && w.grid > 0) ? (w.grid | 0) : 0;
    const dens = w.density;
    if (g > 0 && dens && dens.length >= g * g) {
        if (!densityCanvas && typeof document !== 'undefined' && document.createElement) {
            densityCanvas = document.createElement('canvas');
            densityCtx = densityCanvas && densityCanvas.getContext ? densityCanvas.getContext('2d') : null;
        }
        if (densityCtx && typeof densityCtx.createImageData === 'function'
            && typeof densityCtx.putImageData === 'function'
            && typeof c.drawImage === 'function') {
            if (densityCanvas.width !== g || densityCanvas.height !== g) {
                densityCanvas.width = g;
                densityCanvas.height = g;
                densityImg = null;
            }
            if (!densityImg || densityImg.width !== g || densityImg.height !== g) {
                densityImg = densityCtx.createImageData(g, g);
            }
        }
        if (densityImg && densityImg.data && densityCtx && typeof c.drawImage === 'function') {
            const px = densityImg.data;
            for (let gx = 0; gx < g; gx++) {
                const base = gx * g;
                for (let gy = 0; gy < g; gy++) {
                    const v = dens[base + gy];
                    const p = ((g - 1 - gy) * g + gx) * 4;
                    if (v <= 0) {
                        px[p] = 0;
                        px[p + 1] = 0;
                        px[p + 2] = 0;
                        px[p + 3] = 0;
                    } else {
                        px[p] = 138;
                        px[p + 1] = 180;
                        px[p + 2] = 248;
                        px[p + 3] = Math.min(255, v);
                    }
                }
            }
            densityCtx.putImageData(densityImg, 0, 0);
            c.save();
            if ('imageSmoothingEnabled' in c) c.imageSmoothingEnabled = true;
            if ('imageSmoothingQuality' in c) c.imageSmoothingQuality = 'high';
            c.drawImage(densityCanvas, cx - r, cy - r, 2 * r, 2 * r);
            c.restore();
        } else {
            const cw = (2 * r) / g;
            for (let gx = 0; gx < g; gx++) {
                const base = gx * g;
                for (let gy = 0; gy < g; gy++) {
                    const v = dens[base + gy];
                    if (v <= 0) continue;
                    const a = Math.min(1, v / 255);
                    c.fillStyle = `rgba(138, 180, 248, ${a.toFixed(3)})`;
                    c.fillRect(cx - r + gx * cw, cy + r - (gy + 1) * cw, cw + 0.5, cw + 0.5);
                }
            }
        }
    }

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

    c.strokeStyle = 'rgba(148, 163, 184, 0.16)';
    c.lineWidth = 1;
    for (let i = 0; i <= 3; i++) {
        const y = padT + (i / 3) * plotH;
        c.beginPath();
        c.moveTo(padL, y);
        c.lineTo(padL + plotW, y);
        c.stroke();
    }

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

    const unit = w.x_unit ? ' ' + w.x_unit : '';
    c.fillStyle = 'rgba(168, 174, 188, 0.78)';
    c.font = `500 9.5px ${CANVAS_FONT_MONO}`;
    c.textBaseline = 'bottom';
    c.textAlign = 'left';
    c.fillText(`${xMin}${unit}`, padL, height - 2);
    c.textAlign = 'right';
    c.fillText(`${xMax}${unit}`, width - padR, height - 2);
}

// Sort choice per table, kept when the decoder view is rebuilt.
const tableSort = new Map();
const tableCollator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
// Material "arrow_upward"
const SORT_ICON = 'M4 12l1.41 1.41L11 7.83V20h2V7.83l5.58 5.59L20 12l-8-8-8 8z';

// Numbers compare as numbers (so -41 < -25); empty cells stay at the bottom.
function sortTableRows(rows, col, dir) {
    return [...rows].sort((a, b) => {
        const x = String(a[col]);
        const y = String(b[col]);
        if (x === '' || y === '') return (x === '') - (y === '');
        const nx = Number(x);
        const ny = Number(y);
        const c = Number.isFinite(nx) && Number.isFinite(ny) ? nx - ny : tableCollator.compare(x, y);
        return dir * c;
    });
}

function markdownCell(value) {
    return String(value ?? '')
        .replace(/\\/g, '\\\\')
        .replace(/\|/g, '\\|')
        .replace(/\r?\n/g, ' ');
}

function markdownTable(columns, rows) {
    const line = (cells) => `| ${cells.map(markdownCell).join(' | ')} |`;
    return [
        line(columns),
        `| ${columns.map(() => '---').join(' | ')} |`,
        ...rows.map((row) => line(columns.map((_, i) => row[i] ?? ''))),
    ].join('\n');
}

function eyeReadRaw(payload, pos, points, out, offset) {
    for (let i = 0; i < points; i++) {
        const b = payload[pos + i];
        out[offset + i] = b > 127 ? b - 256 : b;
    }
    return pos + points;
}

function eyeReadEncoded(payload, pos, points, out, offset) {
    const flags = payload[pos++];
    if (flags & 0x80) return eyeReadRaw(payload, pos, points, out, offset);
    const half = points >> 1;
    const s0 = (flags & 1) ? 85 : -85;
    const s1 = (flags & 2) ? 85 : -85;
    for (let i = 0; i < points; i++) {
        const b = payload[pos + i];
        const residual = b > 127 ? b - 256 : b;
        const ideal = i < half ? s0 : s1;
        const value = ideal + residual;
        out[offset + i] = value < -127 ? -127 : value > 127 ? 127 : value;
    }
    return pos + points;
}

function applyEyeUpdate(nw, state) {
    const traces = nw.traces | 0;
    const points = nw.points | 0;
    const payload = nw.eye_payload;
    const mode = nw.eye_mode | 0;
    if (!payload) return null;
    if (mode === 0 || mode === 1) {
        const data = new Int8Array(traces * points);
        let pos = 0;
        const read = mode === 0 ? eyeReadRaw : eyeReadEncoded;
        for (let t = 0; t < traces; t++) pos = read(payload, pos, points, data, t * points);
        return { traces, points, data };
    }
    if (mode !== 2 && mode !== 3) return null;
    if (!state || state.traces !== traces || state.points !== points) return null;
    const data = new Int8Array(state.data);
    const shift = payload[0] | 0;
    const nNew = payload[1] | 0;
    const nPatch = payload[2] | 0;
    if (shift < 0 || shift > traces || nNew < 0) return null;
    if (shift > 0) data.copyWithin(0, shift * points, traces * points);
    const baseRow = traces - nNew;
    if (baseRow < 0) return null;
    const read = mode === 3 ? eyeReadEncoded : eyeReadRaw;
    let pos = 3;
    for (let i = 0; i < nNew; i++) {
        pos = read(payload, pos, points, data, (baseRow + i) * points);
    }
    for (let i = 0; i < nPatch; i++) {
        if (pos >= payload.length) return null;
        const row = payload[pos++];
        if (row >= traces) return null;
        pos = read(payload, pos, points, data, row * points);
    }
    return { traces, points, data };
}

function drawEyeWidget(canvas, w) {
    if (!canvas || !canvas.getContext) return;
    const c = canvas.getContext('2d');
    if (!c) return;
    const dpr = (typeof window !== 'undefined' && window.devicePixelRatio) || 1;
    const width = Math.max(140, canvas.clientWidth || 240);
    const height = Math.max(110, canvas.clientHeight || 150);
    const pixelWidth = Math.round(width * dpr);
    const pixelHeight = Math.round(height * dpr);
    if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
        canvas.width = pixelWidth;
        canvas.height = pixelHeight;
    }
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.clearRect(0, 0, width, height);
    // decision threshold and the two symbol instants
    c.strokeStyle = 'rgba(148, 163, 184, 0.3)';
    c.lineWidth = 1;
    c.beginPath();
    c.moveTo(0, height / 2);
    c.lineTo(width, height / 2);
    for (const x of [width / 2, 1, width - 1]) {
        c.moveTo(x, 0);
        c.lineTo(x, height);
    }
    c.stroke();
    const { eye_i8: data, traces = 0, points = 0 } = w;
    if (!data || points < 2) return;
    c.strokeStyle = 'rgba(138, 180, 248, 0.35)'; // --primary
    for (let t = 0; t < traces; t++) {
        c.beginPath();
        for (let i = 0; i < points; i++) {
            const x = (i / (points - 1)) * width;
            const y = height / 2 - (data[t * points + i] / 127) * (height / 2 - 2);
            if (i) c.lineTo(x, y);
            else c.moveTo(x, y);
        }
        c.stroke();
    }
}

export function createDecoderSlot(w) {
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
                if (nw.format === 'si_bytes' && nw.value !== undefined && nw.value !== '--' && nw.value !== '') {
                    const n = Number(nw.value);
                    valTxt.textContent = Number.isFinite(n) ? fmtSI(n, 'B') : String(nw.value);
                } else {
                    valTxt.textContent = nw.value !== undefined ? String(nw.value) : '--';
                }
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
    if (type === 'eye') {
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
        cvs.className = 'dec-canvas dec-constellation';
        el.appendChild(head);
        el.appendChild(cvs);
        let eyeState = null;
        return {
            el,
            update(nw) {
                lbl.textContent = nw.label || '';
                sub.textContent = '2 symbols';
                const next = applyEyeUpdate(nw, eyeState);
                if (!next) return;
                eyeState = next;
                drawEyeWidget(cvs, {
                    ...nw,
                    traces: next.traces,
                    points: next.points,
                    eye_i8: next.data,
                });
            },
        };
    }

    if (type === 'table') {
        const el = document.createElement('div');
        el.className = 'dec-table';
        const head = document.createElement('div');
        head.className = 'dec-mltext-head';
        const lbl = document.createElement('span');
        const copyBtn = document.createElement('button');
        copyBtn.type = 'button';
        copyBtn.className = 'dec-mltext-btn';
        copyBtn.textContent = 'Copy';
        head.appendChild(lbl);
        head.appendChild(copyBtn);
        const scroller = document.createElement('div');
        scroller.className = 'dec-table-scroll';
        const table = document.createElement('table');
        const thead = document.createElement('thead');
        const tbody = document.createElement('tbody');
        table.appendChild(thead);
        table.appendChild(tbody);
        scroller.appendChild(table);
        el.appendChild(head);
        el.appendChild(scroller);

        const key = w.id || 'table';
        let columns = [];
        let rows = [];
        let shown = [];
        let headerSig = null;
        let headers = [];

        const fillBody = () => {
            const sort = tableSort.get(key);
            const col = sort ? columns.indexOf(sort.name) : -1;
            shown = col < 0 ? rows : sortTableRows(rows, col, sort.dir);
            headers.forEach(({ th }, n) => {
                th.setAttribute('aria-sort', n !== col ? 'none' : sort.dir > 0 ? 'ascending' : 'descending');
            });
            // replacing only the body keeps the scroll position and header focus
            tbody.replaceChildren(...shown.map((cells) => {
                const tr = document.createElement('tr');
                for (const value of cells) {
                    const td = document.createElement('td');
                    td.textContent = String(value); // never innerHTML: off-air data
                    tr.appendChild(td);
                }
                return tr;
            }));
        };
        // click cycles ascending -> descending -> the decoder's own order
        const toggleSort = (name) => {
            const sort = tableSort.get(key);
            if (!sort || sort.name !== name) tableSort.set(key, { name, dir: 1 });
            else if (sort.dir > 0) tableSort.set(key, { name, dir: -1 });
            else tableSort.delete(key);
            fillBody();
        };
        const buildHeader = () => {
            const tr = document.createElement('tr');
            headers = columns.map((name) => {
                const th = document.createElement('th');
                const button = document.createElement('button');
                button.type = 'button';
                const text = document.createElement('span');
                text.textContent = String(name);
                const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
                icon.setAttribute('viewBox', '0 0 24 24');
                icon.setAttribute('aria-hidden', 'true');
                const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
                path.setAttribute('d', SORT_ICON);
                icon.appendChild(path);
                button.appendChild(text);
                button.appendChild(icon);
                button.onclick = () => toggleSort(name);
                th.appendChild(button);
                tr.appendChild(th);
                return { th };
            });
            thead.replaceChildren(tr);
        };
        copyBtn.onclick = async () => {
            const ok = await copyTextToClipboard(markdownTable(columns, shown));
            copyBtn.textContent = ok ? 'Copied' : 'Failed';
            setTimeout(() => { copyBtn.textContent = 'Copy'; }, 1200);
        };
        return {
            el,
            update(nw) {
                lbl.textContent = nw.label || '';
                if (!Array.isArray(nw.columns) || !Array.isArray(nw.rows)) return;
                columns = nw.columns;
                rows = nw.rows;
                const sig = JSON.stringify(columns);
                if (sig !== headerSig) {
                    headerSig = sig;
                    buildHeader();
                }
                fillBody();
            },
        };
    }

    if (type === 'mltext_inc') {
        const el = document.createElement('div');
        el.className = 'dec-mltext';
        const head = document.createElement('div');
        head.className = 'dec-mltext-head';
        const lbl = document.createElement('span');
        const actions = document.createElement('div');
        actions.className = 'dec-mltext-actions';

        const copyBtn = document.createElement('button');
        copyBtn.type = 'button';
        copyBtn.className = 'dec-mltext-btn dec-mltext-copy';
        copyBtn.textContent = 'Copy';

        const clearBtn = document.createElement('button');
        clearBtn.type = 'button';
        clearBtn.className = 'dec-mltext-btn dec-mltext-clear';
        clearBtn.textContent = 'Clear';

        actions.appendChild(copyBtn);
        actions.appendChild(clearBtn);
        head.appendChild(lbl);
        head.appendChild(actions);

        const body = document.createElement('pre');
        body.className = 'dec-mltext-body';
        el.appendChild(head);
        el.appendChild(body);

        const maxLines = Math.max(20, Number(w.max_lines) || 200);
        const maxChars = 16384;
        let bufText = '';
        let copyTimer = null;

        copyBtn.onclick = async () => {
            if (!bufText) {
                copyBtn.textContent = 'Empty';
                if (copyTimer) clearTimeout(copyTimer);
                copyTimer = setTimeout(() => { copyBtn.textContent = 'Copy'; }, 900);
                return;
            }
            const ok = await copyTextToClipboard(bufText);
            copyBtn.textContent = ok ? 'Copied' : 'Failed';
            if (copyBtn.classList && copyBtn.classList.toggle) copyBtn.classList.toggle('copied', ok);
            if (copyTimer) clearTimeout(copyTimer);
            copyTimer = setTimeout(() => {
                copyBtn.textContent = 'Copy';
                if (copyBtn.classList && copyBtn.classList.remove) copyBtn.classList.remove('copied');
            }, 1200);
        };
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
