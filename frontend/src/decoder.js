import { S, CANVAS_FONT_MONO } from './state.js';
import { $, getUi, isMobileViewport, decodeUtf8, fmtSI } from './utils.js';
import { PacketParser, decodeSpectrumDb } from './waterfall.js';

const DECODER_TONES = ['neutral', 'ok', 'warn', 'bad', 'info'];
const decoderSpecBuf = new Float32Array(512);
const decoderSpecLin = new Float32Array(512);
let densityCanvas = null;
let densityCtx = null;
let densityImg = null;

let decoderAbort = null;
let decoderRetryTimer = null;
let decoderStreamGen = 0;
let decoderActive = false;
let decoderSig = '';
let decoderAnimMode = '';
let decoderAnimActive = null;
let decoderSchema = null;
let decoderUpdaters = [];
let decoderSlotsById = {};

const hooks = {
    openSidebar: null,
};

export function registerDecoderHooks(h) {
    Object.assign(hooks, h);
}

export function updateDecoderModeTag(mode) {
    const decoderModeTag = $('decoder-mode-tag');
    if (decoderModeTag && mode) decoderModeTag.textContent = String(mode);
}

export function decoderPanelVisible() {
    const decoderPanel = $('decoder-panel');
    const sidebar = $('sidebar');
    if (!decoderPanel || !decoderPanel.open) return false;
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return false;
    if (isMobileViewport()) {
        return !!(sidebar && sidebar.classList && sidebar.classList.contains('open'));
    }
    return !(typeof document !== 'undefined' && document.body && document.body.classList
        && document.body.classList.contains('sidebar-hidden'));
}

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

export function applyDecoderSchema(schema) {
    const decoderView = $('decoder-view');
    if (!decoderView || !schema) return;
    decoderSchema = schema;
    if (schema.mode) updateDecoderModeTag(schema.mode);

    const widgets = Array.isArray(schema.widgets) ? schema.widgets : [];
    const curMode = schema.mode || '';
    const curActive = Boolean(schema.active);
    const sig = `${curMode}|${curActive ? 1 : 0}|${schema.title || ''}|${widgets.map(w => `${w.id || ''}:${w.type || 'text'}:${typeof w.slot === 'number' ? w.slot : ''}`).join(',')}`;
    if (sig === decoderSig) {
        for (let i = 0; i < widgets.length; i++) {
            const w = widgets[i];
            const slotId = typeof w.slot === 'number' ? w.slot : i;
            if (decoderSlotsById[slotId]) decoderSlotsById[slotId].schema = w;
        }
        return;
    }

    const shouldAnimate = curMode !== decoderAnimMode || curActive !== decoderAnimActive;
    decoderSig = sig;
    decoderAnimMode = curMode;
    decoderAnimActive = curActive;
    decoderUpdaters = [];
    decoderSlotsById = {};
    decoderView.innerHTML = '';
    if (decoderView.classList) {
        decoderView.classList.remove('dec-enter');
        if (shouldAnimate) {
            void decoderView.offsetWidth;
            decoderView.classList.add('dec-enter');
            setTimeout(() => {
                if (decoderView.classList) decoderView.classList.remove('dec-enter');
            }, 220);
        }
    }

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

export function handleDecoderPacket(packet) {
    if (!packet || packet.length < 1) return;
    const pktType = packet[0];
    if (pktType === 0x00) return;
    if (pktType === 0x03) {
        stopDecoderStream();
        return;
    }
    if (packet.length < 5) return;
    const dv = new DataView(packet.buffer, packet.byteOffset, packet.byteLength);
    const uid = dv.getUint32(1, true);

    if (pktType === 0x01) {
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
            if (pos + nPts * 2 + 1 > packet.length) break;
            const f32 = new Float32Array(nPts * 2);
            const step = (scale || 1.0) / 127.0;
            for (let i = 0; i < nPts; i++) {
                const qi = dv.getInt8(pos++);
                const qq = dv.getInt8(pos++);
                f32[i * 2] = qi * step;
                f32[i * 2 + 1] = qq * step;
            }
            const grid = packet[pos++];
            const needDens = grid * grid;
            if (pos + needDens > packet.length) break;
            const density = needDens > 0 ? packet.slice(pos, pos + needDens) : null;
            pos += needDens;
            delta = { scale, points_f32: f32, density, grid };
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

export function stopDecoderStream() {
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

export async function startDecoderStream() {
    if (!S.sessionId || !decoderPanelVisible()) return;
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
                `/stream/decoder/${encodeURIComponent(S.sessionId)}`,
                ac ? { signal: ac.signal } : undefined
            );
            if (!response.ok || !response.body) throw new Error(`decoder stream ${response.status}`);
            const reader = response.body.getReader();
            const parser = new PacketParser(handleDecoderPacket);
            retry = 0;
            for (; ;) {
                const { done, value } = await reader.read();
                if (done || gen !== decoderStreamGen) break;
                parser.push(value);
            }
        } catch (e) {
            if (gen !== decoderStreamGen || (e && e.name === 'AbortError')) return;
            console.error('Decoder stream error:', e);
        } finally {
            if (gen === decoderStreamGen && decoderPanelVisible()) {
                const delay = Math.min(4000, 500 * Math.pow(2, retry++));
                decoderRetryTimer = setTimeout(connect, delay);
            } else if (gen === decoderStreamGen) {
                decoderActive = false;
            }
        }
    };
    connect();
}

export function isDecoderStreamActive() {
    return decoderActive;
}

export function syncDecoderStream() {
    const visible = decoderPanelVisible();
    if (visible && S.sessionId && !decoderActive) {
        startDecoderStream();
    } else if (!visible && decoderActive) {
        stopDecoderStream();
    }
}

export function openDecoderPanel() {
    const decoderPanel = $('decoder-panel');
    if (!decoderPanel) return;
    decoderPanel.open = true;
    const ui = getUi();
    if (ui && ui.showSidebar) ui.showSidebar();
    else if (hooks.openSidebar && isMobileViewport()) hooks.openSidebar();
    syncDecoderStream();
    if (typeof decoderPanel.scrollIntoView === 'function') {
        try { decoderPanel.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); } catch (e) { /* ignore */ }
    }
}

export function initDecoderBindings() {
    const decoderPanel = $('decoder-panel');
    const decoderOpenBtn = $('decoder-open-btn');
    const fabDecoderBtn = $('fab-decoder-btn');
    if (decoderPanel) decoderPanel.addEventListener('toggle', syncDecoderStream);
    if (decoderOpenBtn) decoderOpenBtn.addEventListener('click', openDecoderPanel);
    if (fabDecoderBtn) fabDecoderBtn.addEventListener('click', openDecoderPanel);
    if (typeof document !== 'undefined' && document.addEventListener) {
        document.addEventListener('visibilitychange', syncDecoderStream);
    }
}
