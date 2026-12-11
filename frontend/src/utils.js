export const $ = (id) => document.getElementById(id);

export function getUi() {
    if (typeof globalThis !== 'undefined' && globalThis.browsdrUi) return globalThis.browsdrUi;
    if (typeof window !== 'undefined' && window.browsdrUi) return window.browsdrUi;
    return null;
}

export const store = {
    get(key, fallback) {
        try {
            if (typeof localStorage === 'undefined') return fallback;
            const raw = localStorage.getItem(key);
            return raw === null ? fallback : JSON.parse(raw);
        } catch (e) { return fallback; }
    },
    set(key, value) {
        try {
            if (typeof localStorage === 'undefined') return;
            localStorage.setItem(key, JSON.stringify(value));
        } catch (e) { /* ignore */ }
    },
};

export function readStorageJson(key, fallback) {
    return store.get(key, fallback);
}

export function writeStorageJson(key, value) {
    store.set(key, value);
}

export function clamp01(v) {
    return v < 0 ? 0 : (v > 1 ? 1 : v);
}

export function isMobileViewport() {
    return typeof window !== 'undefined' && typeof window.innerWidth === 'number' && window.innerWidth <= 768;
}

export function scaleHeight() {
    return isMobileViewport() ? 26 : 24;
}

export function formatFreq(hz) {
    hz = Number(hz) || 0;
    if (Math.abs(hz) >= 1e6) return (hz / 1e6).toFixed(6).replace(/\.?0+$/, '') + ' MHz';
    if (Math.abs(hz) >= 1e3) return (hz / 1e3).toFixed(3).replace(/\.?0+$/, '') + ' kHz';
    return Math.round(hz) + ' Hz';
}

export function parseFreq(text) {
    const clean = String(text || '').trim().replace(/[,_\s]+(?=[0-9])/g, '');
    const m = /^((?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)\s*([kmg]?)(hz)?$/i.exec(clean);
    if (!m) return null;
    let v = Number(m[1]);
    if (!Number.isFinite(v)) return null;
    const prefix = m[2].toLowerCase();
    const hasHz = Boolean(m[3]);
    const hasExp = /e/i.test(m[1]);
    if (prefix === 'k') v *= 1e3;
    else if (prefix === 'm') v *= 1e6;
    else if (prefix === 'g') v *= 1e9;
    else if (!hasHz && !hasExp && v < 1e5) v *= 1e6;
    return Math.round(v);
}

export function fmtMHz(hz) {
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

export function formatScaleFreq(hz) {
    hz = Number(hz) || 0;
    if (Math.abs(hz) >= 1e9) return (hz / 1e9).toFixed(6).replace(/\.?0+$/, '') + ' G';
    if (Math.abs(hz) >= 1e6) return (hz / 1e6).toFixed(6).replace(/\.?0+$/, '') + ' M';
    if (Math.abs(hz) >= 1e3) return (hz / 1e3).toFixed(3).replace(/\.?0+$/, '') + ' k';
    return String(Math.round(hz));
}

export function formatSpan(hz) {
    if (hz >= 1e6) return (hz / 1e6).toFixed(3).replace(/\.?0+$/, '') + ' MHz';
    if (hz >= 1e3) return (hz / 1e3).toFixed(1).replace(/\.?0+$/, '') + ' kHz';
    return hz.toFixed(0) + ' Hz';
}

export function getNiceInterval(span, targetTicks) {
    const raw = span / Math.max(1, targetTicks);
    const exponent = Math.floor(Math.log10(raw));
    const fraction = raw / Math.pow(10, exponent);
    let nice = 10;
    if (fraction < 1.5) nice = 1;
    else if (fraction < 3) nice = 2;
    else if (fraction < 7) nice = 5;
    return nice * Math.pow(10, exponent);
}

export function bwLabel(bw) {
    bw = Math.round(Number(bw) || 0);
    if (bw < 1000) return String(bw);
    const k = bw / 1000;
    return (bw % 1000 ? k.toFixed(1) : k.toFixed(0)) + 'k';
}

const SI_PREFIXES = ['', 'K', 'M', 'G', 'T', 'P'];

export function fmtSI(value, unit = '') {
    const n = Number(value);
    if (!Number.isFinite(n)) return '--';
    const sign = n < 0 ? '-' : '';
    let v = Math.abs(n);
    let idx = 0;
    while (v >= 1000 && idx + 1 < SI_PREFIXES.length) {
        v /= 1000;
        idx++;
    }
    let num;
    if (idx === 0) num = String(Math.round(v));
    else if (v < 10) num = v.toFixed(2);
    else if (v < 100) num = v.toFixed(1);
    else num = v.toFixed(0);
    const suffix = SI_PREFIXES[idx] + unit;
    return suffix ? `${sign}${num} ${suffix}` : `${sign}${num}`;
}

export function fmtBytes(n) {
    return fmtSI(n, 'B');
}

export function fmtDuration(sec) {
    const s = Math.max(0, Math.floor(sec));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const pad = (v) => String(v).padStart(2, '0');
    return h > 0 ? `${h}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
}

const textDec = typeof TextDecoder !== 'undefined' ? new TextDecoder('utf-8') : null;

export function decodeUtf8(bytes) {
    if (textDec) return textDec.decode(bytes);
    let s = '';
    for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return s;
}

// Material Icons (filled, 24px grid), Apache-2.0
export const ICON_PATHS = {
    add: 'M19 13h-6v6h-2v-6H5v-2h6V5h2v6h6v2z',
    close: 'M19 6.41 17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z',
    edit: 'M3 17.25V21h3.75L17.81 9.94l-3.75-3.75L3 17.25zM20.71 7.04a.996.996 0 0 0 0-1.41l-2.34-2.34a.996.996 0 0 0-1.41 0l-1.83 1.83 3.75 3.75 1.83-1.83z',
    star: 'M12 17.27 18.18 21l-1.64-7.03L22 9.24l-7.19-.61L12 2 9.19 8.63 2 9.24l5.46 4.73L5.82 21z',
    record: 'M12 4a8 8 0 1 0 0 16 8 8 0 0 0 0-16z',
};

export function iconSvg(name, size = 24) {
    return `<svg class="md-icon" width="${size}" height="${size}" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="${ICON_PATHS[name]}"/></svg>`;
}
