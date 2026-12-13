import { S } from './state.js';
import { $, getUi, isMobileViewport, decodeUtf8 } from './utils.js';
import { PacketParser, decodeSpectrumDb } from './stream_codec.js';
import { createDecoderSlot } from './decoder_widgets.js';

const DECODER_TONES = ['neutral', 'ok', 'warn', 'bad', 'info'];
const decoderSpecBuf = new Float32Array(512);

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
        } else if (wtype === 'eye') {
            if (pos + 5 > packet.length) break;
            const mode = packet[pos++];
            const traces = dv.getUint16(pos, true);
            const points = dv.getUint16(pos + 2, true);
            pos += 4;
            let need;
            if (mode === 0) {
                need = traces * points;
            } else if (mode === 1) {
                need = traces * (points + 1);
            } else if (mode === 2 || mode === 3) {
                if (pos + 3 > packet.length) break;
                const nNew = packet[pos + 1];
                const nPatch = packet[pos + 2];
                const rowBytes = mode === 3 ? points + 1 : points;
                need = 3 + nNew * rowBytes + nPatch * (1 + rowBytes);
            } else {
                break;
            }
            if (pos + need > packet.length) break;
            const payload = packet.slice(pos, pos + need);
            pos += need;
            delta = { traces, points, eye_mode: mode, eye_payload: payload };
        } else if (wtype === 'table') {
            if (pos + 4 > packet.length) break;
            const slen = dv.getUint32(pos, true);
            pos += 4;
            if (pos + slen > packet.length) break;
            try {
                delta = JSON.parse(decodeUtf8(packet.subarray(pos, pos + slen)));
            } catch (_) { /* skip a damaged table, keep reading */ }
            pos += slen;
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
            if (response.status === 404) {
                stopDecoderStream();
                return;
            }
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
