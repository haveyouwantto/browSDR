import { $ } from './utils.js';
import { S } from './state.js';

let source = null;
let sourceSession = null;

function fmtBytes(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n <= 0) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let value = n;
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) {
        value /= 1024;
        unit += 1;
    }
    return `${value.toFixed(unit === 0 ? 0 : value >= 100 ? 0 : 1)} ${units[unit]}`;
}

function fmtNumber(value, digits = 2) {
    const n = Number(value);
    return Number.isFinite(n) ? n.toFixed(digits) : '--';
}

function fmtSampleRate(samplesPerSecond) {
    const n = Number(samplesPerSecond);
    if (!Number.isFinite(n) || n <= 0) return '0 sps';
    if (n >= 1e6) return `${(n / 1e6).toFixed(2)} Msps`;
    if (n >= 1e3) return `${(n / 1e3).toFixed(1)} ksps`;
    return `${n.toFixed(0)} sps`;
}

function fmtBitrate(bytesPerSecond) {
    const bits = Number(bytesPerSecond) * 8;
    if (!Number.isFinite(bits) || bits <= 0) return '0 kbit/s';
    if (bits >= 1e9) return `${(bits / 1e9).toFixed(2)} Gbit/s`;
    if (bits >= 1e6) return `${(bits / 1e6).toFixed(2)} Mbit/s`;
    return `${(bits / 1e3).toFixed(bits >= 1e4 ? 0 : 1)} kbit/s`;
}

function fmtByteRate(bytesPerSecond) {
    return `${fmtBytes(bytesPerSecond)}/s`;
}

function fmtUptime(seconds) {
    const n = Number(seconds);
    if (!Number.isFinite(n) || n < 0) return '--';
    let rest = Math.floor(n);
    const days = Math.floor(rest / 86400);
    rest %= 86400;
    const hours = Math.floor(rest / 3600);
    const minutes = Math.floor((rest % 3600) / 60);
    if (days) return `${days}d ${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}`;
    if (hours) return `${hours}:${String(minutes).padStart(2, '0')}`;
    return `${minutes}m`;
}

function setText(id, text, title) {
    const el = $(id);
    if (!el) return;
    el.textContent = text;
    if (title !== undefined) el.title = title;
}

function render(st) {
    if (!st || typeof st !== 'object') return;
    const os = st.os || {};
    const cpu = st.cpu || {};
    const mem = st.memory || {};
    const thr = st.throughput || {};
    const proc = st.process || {};
    const dsp = st.dsp || {};

    const osLabel = os.pretty || `${os.name || ''} ${os.release || ''}`.trim() || '--';
    setText('sys-os', osLabel, `${os.name || ''} ${os.release || ''} ${os.machine || ''}`.trim());
    setText('sys-cpu', `${fmtNumber(cpu.percent, 0)}% · ${cpu.cores || '?'} cores`);
    setText('sys-load', Array.isArray(cpu.load)
        ? cpu.load.map((v) => fmtNumber(v, 2)).join(' / ') : '--');
    setText('sys-mem', mem.total
        ? `${fmtBytes(mem.used)} / ${fmtBytes(mem.total)} (${fmtNumber(mem.percent, 0)}%)`
        : '--', mem.swap_total ? `Swap ${fmtBytes(mem.swap_used)} / ${fmtBytes(mem.swap_total)}` : '');
    setText('sys-clients', String(st.clients ?? 0));
    setText('sys-radios', String(st.worker_count ?? 0));
    setText('sys-throughput',
        `${fmtSampleRate(thr.samples_per_second)} · ${fmtByteRate(thr.bytes_per_second)}`,
        'SDR input rate; bytes use 8-byte complex64 ring samples');
    const net = st.network || {};
    const audio = st.audio || {};
    const audioBytes = Number(net.audio_bytes_per_second) || 0;
    setText('sys-audio',
        `${fmtSampleRate(audio.samples_per_second)} · ${fmtByteRate(audioBytes)}`,
        'actual audio sample rate; bytes are compressed audio sent to clients');
    const netTotal = Number(net.bytes_per_second) || 0;
    const parts = [
        ['audio', net.audio_bytes_per_second],
        ['fft', net.fft_bytes_per_second],
        ['decoder', net.decoder_bytes_per_second],
        ['events', net.events_bytes_per_second],
        ['other', net.other_bytes_per_second],
    ].filter(([, value]) => Number(value) > 0)
        .map(([name, value]) => `${name} ${fmtBitrate(value)}`);
    setText('sys-network', `${fmtBitrate(netTotal)} · ${fmtByteRate(netTotal)}`,
        parts.length ? `send breakdown: ${parts.join(' · ')}` : '');
    setText('sys-uptime', fmtUptime(os.uptime_s));
    setText('sys-process',
        `PID ${proc.pid ?? '--'} · ${proc.threads ?? '--'} thr · ${fmtNumber(proc.cpu_percent, 1)}% · ${fmtBytes(proc.rss)}`);
    setText('sys-filter', dsp.filter || '--');
    setText('sys-backend', dsp.backend || '--');
}

function openStream(panel) {
    if (source || typeof EventSource === 'undefined' || !panel || !panel.open || document.hidden) return;
    sourceSession = S.sessionId || '';
    const query = sourceSession ? `?session_id=${encodeURIComponent(sourceSession)}` : '';
    source = new EventSource(`/stream/system${query}`);
    source.addEventListener('system', (event) => {
        try {
            render(JSON.parse(event.data));
        } catch (_) {
            /* ignore a damaged event, keep the last values */
        }
    });
}

function closeStream() {
    if (!source) return;
    source.close();
    source = null;
    sourceSession = null;
}

export function refreshSystemStream() {
    if (!source) return;
    if ((S.sessionId || '') === (sourceSession || '')) return;
    const panel = document.querySelector
        ? document.querySelector('details.panel[data-key="system"]') : null;
    closeStream();
    if (panel && panel.open && !document.hidden) openStream(panel);
}

export function initSystemPanel() {
    if (typeof document === 'undefined' || typeof EventSource === 'undefined') return;
    const panel = document.querySelector
        ? document.querySelector('details.panel[data-key="system"]') : null;
    if (!panel) return;

    panel.addEventListener('toggle', () => {
        if (panel.open) openStream(panel);
        else closeStream();
    });
    if (typeof document.addEventListener === 'function') {
        document.addEventListener('visibilitychange', () => {
            if (document.hidden) closeStream();
            else if (panel.open) openStream(panel);
        });
    }
    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
        window.addEventListener('pagehide', closeStream);
    }
    if (panel.open) openStream(panel);
}
