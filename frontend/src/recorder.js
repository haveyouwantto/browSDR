import { S } from './state.js';
import { $, getUi, fmtBytes, fmtDuration, iconSvg } from './utils.js';

export const WEBM_OPUS_MIME = 'audio/webm; codecs="opus"';
const WEBM_CLUSTER_TAG = new Uint8Array([0x1f, 0x43, 0xb6, 0x75]);

let activeMseCodec = 'mp3';
let webmInitHeader = null;
let webmInitSearch = new Uint8Array(0);

let recording = false;
let recIsRaw = false;
let recCodec = 'mp3';
let recSampleRate = 48000;
let recChunks = [];
let recBytes = 0;
let recStartTs = 0;
let recStartFreq = 0;
let recStartMode = 'AM';
let recTimer = null;
let recordings = [];

const hooks = {
    startAudioMSE: null,
};

export function registerRecorderHooks(h) {
    Object.assign(hooks, h);
}

export function shouldUseOpusMse() {
    const serverOpus = !!(S.status && Array.isArray(S.status.audio_codecs) && S.status.audio_codecs.includes('opus'));
    return serverOpus && typeof MediaSource !== 'undefined' && MediaSource.isTypeSupported(WEBM_OPUS_MIME);
}

export function setActiveMseCodec(codec) {
    activeMseCodec = codec;
}

export function getActiveMseCodec() {
    return activeMseCodec;
}

export function isRecording() {
    return recording;
}

export function isRecordingRaw() {
    return recIsRaw;
}

export function setRecSampleRate(rate) {
    if (recording && recIsRaw) recSampleRate = rate;
}

export function resetWebmInit() {
    webmInitHeader = null;
    webmInitSearch = new Uint8Array(0);
}

function findBytes(haystack, needle) {
    outer: for (let i = 0; i + needle.length <= haystack.length; i++) {
        for (let j = 0; j < needle.length; j++) {
            if (haystack[i + j] !== needle[j]) continue outer;
        }
        return i;
    }
    return -1;
}

export function captureWebmInit(chunk) {
    if (webmInitHeader) return;
    const prev = webmInitSearch;
    const merged = new Uint8Array(prev.length + chunk.length);
    merged.set(prev, 0);
    merged.set(chunk, prev.length);
    const idx = findBytes(merged, WEBM_CLUSTER_TAG);
    if (idx > 0) {
        webmInitHeader = merged.slice(0, idx);
        webmInitSearch = new Uint8Array(0);
    } else if (merged.length < 4096) {
        webmInitSearch = merged;
    }
}

function recFilename(freqHz, mode, isRaw, sampleRate, codec = 'mp3') {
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
    const ext = codec === 'webm' ? 'webm' : 'mp3';
    return `browSDR_${ts}_${fTag}_${safeMode}.${ext}`;
}

export function findMp3Sync(buf) {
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

export function buildWavHeader(dataBytes, sampleRate, channels = 2) {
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

export function recFeedChunk(chunk) {
    if (!recording || !chunk || !chunk.length) return;
    let slice = chunk;
    if (!recIsRaw && recBytes === 0) {
        if (recCodec === 'webm') {
            const isEbml = slice.length >= 4
                && slice[0] === 0x1a && slice[1] === 0x45 && slice[2] === 0xdf && slice[3] === 0xa3;
            if (!isEbml) {
                const idx = findBytes(slice, WEBM_CLUSTER_TAG);
                if (idx < 0 || !webmInitHeader) return;
                recChunks.push(new Uint8Array(webmInitHeader));
                recBytes += webmInitHeader.length;
                slice = slice.subarray(idx);
            }
        } else {
            const off = findMp3Sync(slice);
            if (off > 0) slice = slice.subarray(off);
            if (!slice.length) return;
        }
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

export function updateRecordingUi() {
    const recToggleBtn = $('rec-toggle-btn');
    const recStatusEl = $('rec-status');
    const recCountEl = $('rec-count');
    const demodModeSelect = $('demod-mode');
    if (recToggleBtn) {
        recToggleBtn.innerText = recording ? 'STOP RECORDING' : 'START RECORDING';
        recToggleBtn.classList.toggle('recording', recording);
    }
    if (recStatusEl) {
        if (recording) {
            const elapsed = (Date.now() - recStartTs) / 1000;
            const fmtLabel = recIsRaw
                ? `WAV ${Math.round(recSampleRate / 1000)}k`
                : (recCodec === 'webm' ? 'Opus' : 'MP3');
            recStatusEl.innerHTML = `<span class="rec-live">${iconSvg('record', 10)} REC ${fmtDuration(elapsed)}</span> · ${fmtLabel} · ${fmtBytes(recBytes)}`;
        } else {
            const isRawNow = demodModeSelect && demodModeSelect.value === 'RAW';
            const idleCodec = S.audioStreaming
                ? (activeMseCodec === 'opus' ? 'Opus' : 'MP3')
                : (shouldUseOpusMse() ? 'Opus' : 'MP3');
            recStatusEl.innerHTML = `<span class="muted-text">Idle (${isRawNow ? 'WAV IQ' : idleCodec})</span>`;
        }
    }
    if (recCountEl) {
        recCountEl.textContent = recordings.length ? String(recordings.length) : '';
    }
}

function renderRecordingsList() {
    const recListEl = $('rec-list');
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
        del.innerHTML = iconSvg('close', 18);
        del.setAttribute('aria-label', 'Remove recording');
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

export function startRecording() {
    if (recording) return;
    const demodModeSelect = $('demod-mode');
    const modeNow = demodModeSelect ? demodModeSelect.value : 'AM';
    recIsRaw = S.audioStreaming ? S.activeAudioRaw : (modeNow === 'RAW');
    recCodec = recIsRaw ? 'wav' : ((S.audioStreaming ? activeMseCodec === 'opus' : shouldUseOpusMse()) ? 'webm' : 'mp3');
    recSampleRate = recIsRaw ? (S.audioStreaming ? S.pcmStreamRate : (S.demodBw || 48000)) : 48000;
    recChunks = [];
    recBytes = 0;
    recStartTs = Date.now();
    recStartFreq = S.demodFreq;
    recStartMode = modeNow;
    recording = true;
    if (recTimer) clearInterval(recTimer);
    recTimer = setInterval(updateRecordingUi, 500);
    updateRecordingUi();
    if (!S.audioStreaming && hooks.startAudioMSE) hooks.startAudioMSE();
    const ui = getUi();
    const label = recIsRaw ? 'WAV IQ' : (recCodec === 'webm' ? 'Opus' : 'MP3');
    if (ui && ui.toast) ui.toast(`Recording started (${label})`, 'ok');
}

export function stopRecording() {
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
    const filename = recFilename(recStartFreq, recStartMode, recIsRaw, recSampleRate, recCodec);
    let blob;
    if (recIsRaw) {
        const hdr = buildWavHeader(totalBytes, recSampleRate, 2);
        blob = new Blob([hdr, ...chunks], { type: 'audio/wav' });
    } else if (recCodec === 'webm') {
        blob = new Blob(chunks, { type: 'audio/webm' });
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
        format: recIsRaw ? `WAV ${Math.round(recSampleRate / 1000)}k` : (recCodec === 'webm' ? 'Opus' : 'MP3'),
    };
    recordings.unshift(entry);
    renderRecordingsList();
    try { triggerDownload(url, filename); } catch (e) { /* ignore in headless tests */ }
    const ui = getUi();
    if (ui && ui.toast) ui.toast(`Saved ${filename}`, 'ok');
    return entry;
}

export function toggleRecording() {
    if (recording) stopRecording();
    else startRecording();
}
