import { S, CANVAS_FONT_MONO } from './state.js';
import { $, getUi, fmtBytes, fmtDuration, iconSvg } from './utils.js';
import { updateControl, scheduleSavePrefs } from './api.js';
import { updateBwOptions } from './gestures.js';
import { updateDisplay, getHotColor } from './waterfall.js';

const audioPlayer = new Audio();
let sourceBuffer = null;
let mediaSource = null;
let bufferQueue = [];
let bufferStatusElement = null;
let audioObjectUrl = null;
let audioReader = null;
let audioStopped = false;
let audioStreamGen = 0;
let audioBuffering = false;
let audioBufferTimer = null;

let pcmCtx = null;
let pcmGain = null;
let pcmAnalyser = null;
let pcmNextTime = 0;
let pcmSources = [];
let mseCtx = null;
let mseSource = null;
let mseAnalyser = null;
let outputVolume = 1.0;
let outputMuted = false;
let browserAudioRate = null;

const AUDIO_FFT_SIZE = 4096;
const AUDIO_FFT_MIN_FREQ = 50;
const AUDIO_FFT_MAX_FREQ_CAP = 16000;
const AUDIO_MEL_KNEE_HZ = 700;
const AUDIO_FFT_MIN_DB = -95;
const AUDIO_FFT_MAX_DB = -15;
const AUDIO_KEY_FREQS = [
    { f: 100, label: '100' },
    { f: 300, label: '300' },
    { f: 500, label: '500' },
    { f: 1000, label: '1k' },
    { f: 2000, label: '2k' },
    { f: 3000, label: '3k' },
    { f: 5000, label: '5k' },
    { f: 10000, label: '10k' },
    { f: 15000, label: '15k' },
];

let audioWfBuf = null;
let audioWfCtx = null;
let audioColImg = null;
let audioFreqData = null;
let audioFftRaf = 0;

let wakeLock = null;
let wakeLockPending = false;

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

export function getBrowserAudioRate() {
    if (browserAudioRate) return browserAudioRate;
    const AudioCtx = (typeof window !== 'undefined') && (window.AudioContext || window.webkitAudioContext);
    if (!AudioCtx) return null;
    try {
        const tmp = new AudioCtx();
        if (tmp && tmp.sampleRate > 0) browserAudioRate = tmp.sampleRate;
        if (tmp && typeof tmp.close === 'function') tmp.close().catch(() => {});
    } catch (e) { /* ignore */ }
    return browserAudioRate;
}

export function setOutputVolume(volume, muted) {
    outputVolume = Math.min(1, Math.max(0, Number(volume) || 0));
    outputMuted = !!muted;
    if (pcmGain && pcmCtx) {
        pcmGain.gain.setValueAtTime(outputMuted ? 0 : outputVolume, pcmCtx.currentTime);
    }
}

export function updateDenoiseUi() {
    const denoiseEnable = $('denoise-enable');
    const denoiseStrengthInput = $('denoise-strength');
    const denoiseStrengthValue = $('denoise-strength-value');
    const denoiseStrengthGroup = $('denoise-strength-group');
    const fabDenoiseEnable = $('fab-denoise-enable');
    const fabDenoiseStrengthInput = $('fab-denoise-strength');
    const fabDenoiseValue = $('fab-denoise-value');

    if (denoiseEnable) denoiseEnable.checked = S.denoiseOn;
    if (fabDenoiseEnable) fabDenoiseEnable.checked = S.denoiseOn;
    if (denoiseStrengthInput) {
        denoiseStrengthInput.disabled = !S.denoiseOn;
        denoiseStrengthInput.value = String(S.denoiseStrength);
    }
    if (fabDenoiseStrengthInput) {
        fabDenoiseStrengthInput.disabled = !S.denoiseOn;
        fabDenoiseStrengthInput.value = String(S.denoiseStrength);
    }
    const pct = Math.round(S.denoiseStrength * 100) + '%';
    if (denoiseStrengthValue) denoiseStrengthValue.innerText = pct;
    if (fabDenoiseValue) fabDenoiseValue.innerText = pct;
    if (denoiseStrengthGroup) denoiseStrengthGroup.classList.toggle('muted', !S.denoiseOn);
}

function sendDenoise() {
    S.denoiseTouchTs = Date.now();
    updateControl({
        denoise: S.denoiseOn,
        denoise_strength: S.denoiseStrength,
    });
    scheduleSavePrefs();
}

function bindDenoisePair(chk, slider) {
    if (chk) {
        chk.onchange = () => {
            S.denoiseOn = chk.checked;
            S.denoiseTouchTs = Date.now();
            updateDenoiseUi();
            sendDenoise();
        };
    }
    if (slider) {
        slider.oninput = () => {
            S.denoiseStrength = parseFloat(slider.value);
            S.denoiseTouchTs = Date.now();
            updateDenoiseUi();
        };
        slider.onchange = () => sendDenoise();
    }
}

export function syncWakeLock() {
    const wanted = S.audioStreaming && document.visibilityState !== 'hidden';
    if (wanted) {
        if (wakeLockPending || (wakeLock && !wakeLock.released)) return;
        if (typeof navigator === 'undefined' || !navigator.wakeLock) return;
        wakeLockPending = true;
        navigator.wakeLock.request('screen').then((lock) => {
            wakeLockPending = false;
            wakeLock = lock;
            lock.addEventListener('release', () => {
                if (wakeLock === lock) wakeLock = null;
            });
            if (!S.audioStreaming) syncWakeLock();
        }).catch(() => {
            wakeLockPending = false;
            wakeLock = null;
        });
        return;
    }

    if (wakeLock) {
        const lock = wakeLock;
        wakeLock = null;
        try {
            const p = lock.release();
            if (p && p.catch) p.catch(() => {});
        } catch (e) { /* already gone */ }
    }
}

export function setAudioUi() {
    const on = S.audioStreaming;
    const fabAudioBtn = $('fab-audio');
    if (fabAudioBtn) {
        const label = on ? 'Stop audio' : 'Start audio';
        fabAudioBtn.title = `${label} (Space)`;
        fabAudioBtn.setAttribute('aria-label', label);
        fabAudioBtn.classList.toggle('active', on);
    }
    const btn = $('start-audio-btn');
    if (btn) {
        btn.innerText = on ? 'STOP AUDIO' : 'START AUDIO';
        btn.style.opacity = on ? '0.8' : '';
    }
    syncWakeLock();
}

const WEBM_OPUS_MIME = 'audio/webm; codecs="opus"';
const BUFFER_FLOOR_OPUS = 0.08;
const BUFFER_FLOOR_MP3 = 0.14;
const BUFFER_FLOOR_PCM = 0.08;
const BUFFER_TARGET_MAX = 1.50;

export function createJitterTracker(minFloor = BUFFER_FLOOR_MP3) {
    return {
        minFloor,
        lastMs: 0,
        baseDt: 0.04,
        jitterSec: 0.0,
        peakGapSec: 0.0,
    };
}

export function jitterRecord(st, nowMs) {
    if (!st) return;
    if (st.lastMs > 0 && nowMs >= st.lastMs) {
        const dt = Math.min(2.0, (nowMs - st.lastMs) / 1000.0);
        const clampedDt = Math.max(0.01, Math.min(0.15, dt));
        st.baseDt += 0.05 * (clampedDt - st.baseDt);
        const gap = Math.max(0, dt - st.baseDt);
        if (gap > st.jitterSec) {
            st.jitterSec = 0.70 * st.jitterSec + 0.30 * gap;
        } else {
            st.jitterSec = 0.985 * st.jitterSec + 0.015 * gap;
        }
        st.peakGapSec = Math.max(gap, st.peakGapSec * 0.992);
    }
    st.lastMs = nowMs;
}

export function jitterBounds(st) {
    const floor = st ? st.minFloor : BUFFER_FLOOR_MP3;
    const jit = st ? st.jitterSec : 0.0;
    const peak = st ? st.peakGapSec : 0.0;
    const safety = Math.max(2.5 * jit, 1.25 * peak);
    const target = Math.max(floor, Math.min(BUFFER_TARGET_MAX, floor + safety));
    const dead = Math.max(0.03, Math.min(0.45, target * 0.35));
    const resume = Math.max(dead + 0.04, Math.min(1.45, target * 0.95));
    const max = Math.max(0.30, Math.min(2.50, target + Math.max(0.18, target * 0.65)));
    return { dead, resume, target, max };
}

let audioJitter = createJitterTracker(BUFFER_FLOOR_MP3);

export function updateBufferStatus(bufferLength, state = null) {
    if (!bufferStatusElement) bufferStatusElement = $('buffer-status');
    if (!bufferStatusElement) return;
    if (bufferLength === null) {
        bufferStatusElement.innerHTML = '<span style="color: #6b7280;">No audio</span>';
        bufferStatusElement.title = '';
        return;
    }
    const color = state === 'waiting' ? '#f59e0b' : '#10b981';
    const waitingTag = state === 'waiting'
        ? '<span style="color: #94a3b8; font-size: 0.78em;">waiting</span>'
        : '';
    const bounds = jitterBounds(audioJitter);
    const codecTag = S.activeAudioRaw ? 'PCM' : (activeMseCodec === 'opus' ? 'Opus' : 'MP3');
    bufferStatusElement.title = `${codecTag} · target ${Math.round(bounds.target * 1000)} ms · jitter ${Math.round(audioJitter.jitterSec * 1000)} ms`;
    bufferStatusElement.innerHTML = `
        <div style="display: flex; align-items: center; justify-content: flex-end; gap: 6px; line-height: 1.2;">
            ${waitingTag}
            <span style="color: ${color}; font-weight: 600;">${iconSvg('record', 10)} ${bufferLength.toFixed(2)}s</span>
        </div>`;
}

function tickAudioBuffer() {
    if (!S.audioStreaming) {
        updateBufferStatus(null);
        return;
    }
    const bounds = jitterBounds(audioJitter);
    if (S.activeAudioRaw) {
        if (!pcmCtx) {
            updateBufferStatus(null);
            return;
        }
        const bufferLength = Math.max(0, pcmNextTime - pcmCtx.currentTime);
        updateBufferStatus(bufferLength, audioBuffering ? 'waiting' : 'optimal');
        return;
    }
    if (!audioPlayer || audioPlayer.buffered.length === 0) {
        updateBufferStatus(null);
        return;
    }
    const ranges = audioPlayer.buffered;
    const bufferedStart = ranges.start(0);
    const lastIdx = ranges.length - 1;
    const bufferedEnd = ranges.end(lastIdx);
    // If MSE produced a gap between ranges and playback stalled at the end of an
    // earlier range, jump into the live range so playback does not hang.
    if (lastIdx > 0) {
        const cur = audioPlayer.currentTime;
        const lastStart = ranges.start(lastIdx);
        if (cur < lastStart) {
            for (let i = 0; i < lastIdx; i++) {
                if (cur >= ranges.end(i) - 0.05 && cur < ranges.start(i + 1)) {
                    try {
                        audioPlayer.currentTime = Math.max(ranges.start(lastIdx), bufferedEnd - bounds.target);
                    } catch (e) { /* ignore */ }
                    break;
                }
            }
        }
    }
    let bufferLength = bufferedEnd - audioPlayer.currentTime;

    if (bufferLength > bounds.max + 0.45) {
        try {
            audioPlayer.currentTime = Math.max(bufferedStart, bufferedEnd - bounds.target);
            bufferLength = bufferedEnd - audioPlayer.currentTime;
            audioPlayer.playbackRate = 1.0;
        } catch (e) { /* ignore */ }
    } else if (bufferLength > bounds.max) {
        if (audioPlayer.playbackRate !== 1.04) audioPlayer.playbackRate = 1.04;
    } else if (bufferLength <= bounds.target + 0.04 && audioPlayer.playbackRate !== 1.0) {
        audioPlayer.playbackRate = 1.0;
    }

    if (sourceBuffer && !sourceBuffer.updating && mediaSource && mediaSource.readyState === 'open'
        && audioPlayer.currentTime - bufferedStart > 12.0) {
        try {
            sourceBuffer.remove(bufferedStart, audioPlayer.currentTime - 4.0);
        } catch (e) { /* ignore */ }
    }

    if (audioBuffering) {
        if (bufferLength >= bounds.resume) {
            audioBuffering = false;
            audioPlayer.play().catch(err => console.error('resume failed', err));
        }
        updateBufferStatus(bufferLength, 'waiting');
        return;
    }

    if (bufferLength < bounds.dead) {
        audioBuffering = true;
        if (audioPlayer.playbackRate !== 1.0) audioPlayer.playbackRate = 1.0;
        audioPlayer.pause();
        updateBufferStatus(bufferLength, 'waiting');
        return;
    }

    updateBufferStatus(bufferLength, 'optimal');
}

async function startAudioPCM(gen) {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) {
        console.error('Web Audio API not supported in this browser');
        return;
    }

    try {
        const response = await fetch(`/audio/${S.sessionId}.pcm`);
        if (!response.ok || !response.body) throw new Error(`PCM stream ${response.status}`);
        if (audioStopped || gen !== audioStreamGen) return;

        const streamRate = Math.max(8000, Number(response.headers.get('X-Audio-Sample-Rate')) || 48000);
        const fmt = (response.headers.get('X-Audio-Format') || 's16le').toLowerCase();
        const isS16 = fmt !== 'f32le';
        const FRAME_BYTES = isS16 ? 4 : 8;
        S.pcmStreamRate = streamRate;
        if (recording && recIsRaw) recSampleRate = streamRate;

        pcmCtx = new AudioCtx();
        if (pcmCtx.sampleRate > 0) browserAudioRate = pcmCtx.sampleRate;
        if (pcmCtx.state === 'suspended') {
            await pcmCtx.resume().catch(() => {});
        }
        const demodModeSelect = $('demod-mode');
        if (demodModeSelect && demodModeSelect.value === 'RAW') {
            const prevBw = S.demodBw;
            updateBwOptions('RAW', S.demodBw);
            if (S.demodBw !== prevBw) {
                updateControl({ demod_bw: S.demodBw });
                updateDisplay();
            }
        }
        pcmGain = pcmCtx.createGain();
        pcmGain.gain.setValueAtTime(outputMuted ? 0 : outputVolume, pcmCtx.currentTime);
        pcmAnalyser = pcmCtx.createAnalyser();
        pcmAnalyser.fftSize = AUDIO_FFT_SIZE;
        pcmAnalyser.smoothingTimeConstant = 0.35;
        pcmGain.connect(pcmAnalyser);
        pcmAnalyser.connect(pcmCtx.destination);
        pcmNextTime = pcmCtx.currentTime + 0.35;
        audioBuffering = true;

        let decimate = 1;
        try {
            pcmCtx.createBuffer(2, 16, streamRate);
        } catch (e) {
            decimate = Math.max(2, Math.ceil(streamRate / 192000));
        }

        let carry = new Uint8Array(0);
        const pendingBuffers = [];
        let queuedSec = 0;

        const flushPending = () => {
            if (!pcmCtx || audioStopped) return;
            const now = pcmCtx.currentTime;
            if (pcmNextTime < now) pcmNextTime = now + 0.15;
            while (pendingBuffers.length > 0) {
                const abuf = pendingBuffers.shift();
                const src = pcmCtx.createBufferSource();
                src.buffer = abuf;
                src.connect(pcmGain);
                src.start(pcmNextTime);
                pcmNextTime += abuf.duration;
                pcmSources.push(src);
                src.onended = () => {
                    const idx = pcmSources.indexOf(src);
                    if (idx >= 0) pcmSources.splice(idx, 1);
                };
            }
        };

        const reader = response.body.getReader();
        audioReader = reader;
        for (; ;) {
            const { done, value } = await reader.read();
            if (done || audioStopped || gen !== audioStreamGen) break;
            if (value && value.length) {
                jitterRecord(audioJitter, performance.now());
            }
            const merged = new Uint8Array(carry.length + value.length);
            merged.set(carry, 0);
            merged.set(value, carry.length);
            const usable = Math.floor(merged.length / FRAME_BYTES) * FRAME_BYTES;
            carry = merged.subarray(usable);
            if (usable === 0) continue;

            const nFrames = usable / FRAME_BYTES;
            const aligned = merged.slice(0, usable);
            if (recording && recIsRaw) {
                if (isS16) {
                    recFeedChunk(aligned);
                } else {
                    const f32 = new Float32Array(aligned.buffer);
                    const i16 = new Int16Array(f32.length);
                    for (let i = 0; i < f32.length; i++) {
                        i16[i] = Math.max(-32768, Math.min(32767, Math.round(f32[i] * 32768)));
                    }
                    recFeedChunk(new Uint8Array(i16.buffer));
                }
            }
            const outFrames = decimate > 1 ? Math.floor(nFrames / decimate) : nFrames;
            if (outFrames <= 0) continue;
            const abuf = pcmCtx.createBuffer(2, outFrames, streamRate / decimate);
            const left = abuf.getChannelData(0);
            const right = abuf.getChannelData(1);
            if (isS16) {
                const i16 = new Int16Array(aligned.buffer);
                const scale = 1.0 / 32768.0;
                for (let i = 0; i < outFrames; i++) {
                    const j = i * decimate * 2;
                    left[i] = i16[j] * scale;
                    right[i] = i16[j + 1] * scale;
                }
            } else {
                const f32 = new Float32Array(aligned.buffer);
                for (let i = 0; i < outFrames; i++) {
                    const j = i * decimate * 2;
                    left[i] = f32[j];
                    right[i] = f32[j + 1];
                }
            }

            const pcmBounds = jitterBounds(audioJitter);
            if (audioBuffering) {
                pendingBuffers.push(abuf);
                queuedSec += abuf.duration;
                if (queuedSec >= pcmBounds.target) {
                    audioBuffering = false;
                    pcmNextTime = pcmCtx.currentTime + 0.04;
                    flushPending();
                }
            } else {
                const lag = pcmNextTime - pcmCtx.currentTime;
                if (lag > pcmBounds.max + 0.35) continue;
                pendingBuffers.push(abuf);
                flushPending();
            }
        }
    } catch (e) {
        if (!audioStopped) console.error('PCM fetch error:', e);
    }
}

function pumpSourceBuffer() {
    if (audioStopped || !sourceBuffer || sourceBuffer.updating || !mediaSource || mediaSource.readyState !== 'open') {
        return;
    }
    if (bufferQueue.length === 0) return;
    const nextChunk = bufferQueue.shift();
    try {
        sourceBuffer.appendBuffer(nextChunk);
    } catch (e) {
        if (e && e.name === 'QuotaExceededError' && audioPlayer && audioPlayer.buffered.length > 0) {
            const start = audioPlayer.buffered.start(0);
            const cutEnd = Math.max(start, audioPlayer.currentTime - 1.0);
            if (cutEnd > start) {
                bufferQueue.unshift(nextChunk);
                try {
                    sourceBuffer.remove(start, cutEnd);
                    return;
                } catch (re) { /* ignore */ }
            }
        }
        console.error('appendBuffer failed', e);
    }
}

function shouldUseOpusMse() {
    const serverOpus = !!(S.status && Array.isArray(S.status.audio_codecs) && S.status.audio_codecs.includes('opus'));
    return serverOpus && typeof MediaSource !== 'undefined' && MediaSource.isTypeSupported(WEBM_OPUS_MIME);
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

const WEBM_CLUSTER_TAG = new Uint8Array([0x1f, 0x43, 0xb6, 0x75]);

function captureWebmInit(chunk) {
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

export async function startAudioMSE() {
    if (S.audioStreaming) return;
    const gen = ++audioStreamGen;
    audioStopped = false;
    audioBuffering = false;
    S.audioStreaming = true;
    const demodModeSelect = $('demod-mode');
    S.activeAudioRaw = demodModeSelect && demodModeSelect.value === 'RAW';
    webmInitHeader = null;
    webmInitSearch = new Uint8Array(0);
    const useOpus = !S.activeAudioRaw && shouldUseOpusMse();
    activeMseCodec = useOpus ? 'opus' : 'mp3';
    audioJitter = createJitterTracker(
        S.activeAudioRaw ? BUFFER_FLOOR_PCM : (useOpus ? BUFFER_FLOOR_OPUS : BUFFER_FLOOR_MP3),
    );
    setAudioUi();
    if (!audioBufferTimer) {
        audioBufferTimer = setInterval(tickAudioBuffer, 100);
    }

    if (S.activeAudioRaw) {
        startAudioPCM(gen);
        syncAudioFftLoop();
        return;
    }

    audioPlayer.playbackRate = 1.0;
    ensureMseAnalyser();
    syncAudioFftLoop();

    mediaSource = new MediaSource();
    audioObjectUrl = URL.createObjectURL(mediaSource);
    audioPlayer.src = audioObjectUrl;

    mediaSource.addEventListener('sourceopen', async () => {
        if (audioStopped || gen !== audioStreamGen) return;
        const mime = useOpus ? WEBM_OPUS_MIME : 'audio/mpeg';
        if (!MediaSource.isTypeSupported(mime)) {
            console.error(`MSE: ${mime} not supported by this browser`);
            return;
        }
        sourceBuffer = mediaSource.addSourceBuffer(mime);
        try {
            sourceBuffer.mode = useOpus ? 'segments' : 'sequence';
        } catch (e) { /* some implementations disallow changing mode */ }
        sourceBuffer.addEventListener('updateend', () => {
            if (gen === audioStreamGen) pumpSourceBuffer();
        });

        try {
            const url = useOpus ? `/audio/${S.sessionId}.webm` : `/audio/${S.sessionId}.mp3`;
            const response = await fetch(url);
            if (useOpus && response.status === 501) {
                if (S.status) S.status.audio_codecs = ['mp3'];
                stopAudioMSE();
                startAudioMSE();
                return;
            }
            if (!response.ok || !response.body) throw new Error(`Audio stream ${response.status}`);
            if (audioStopped || gen !== audioStreamGen) return;
            const reader = response.body.getReader();
            audioReader = reader;
            for (; ;) {
                const { done, value } = await reader.read();
                if (done || audioStopped || gen !== audioStreamGen) break;
                if (value && value.length) {
                    jitterRecord(audioJitter, performance.now());
                    if (useOpus) captureWebmInit(value);
                }
                if (recording && !recIsRaw && value && value.length) {
                    recFeedChunk(value);
                }
                if (value && value.length) {
                    if (bufferQueue.length > 200) bufferQueue.shift();
                    bufferQueue.push(value);
                    pumpSourceBuffer();
                }
            }
            if (!audioStopped && gen === audioStreamGen && mediaSource && mediaSource.readyState === 'open') {
                mediaSource.endOfStream();
            }
        } catch (e) {
            if (!audioStopped && gen === audioStreamGen) console.error('MSE fetch error:', e);
        }
    });

    audioPlayer.play().catch(err => console.error('MSE playback start failed', err));
}

export function stopAudioMSE() {
    audioStreamGen++;
    if (recording) stopRecording();
    if (audioBufferTimer) {
        clearInterval(audioBufferTimer);
        audioBufferTimer = null;
    }
    audioStopped = true;
    S.audioStreaming = false;
    audioBuffering = false;
    S.activeAudioRaw = false;
    setAudioUi();

    if (audioReader) {
        try { audioReader.cancel(); } catch (e) { /* already closed */ }
        audioReader = null;
    }
    if (pcmSources.length) {
        pcmSources.forEach((s) => { try { s.stop(); } catch (e) { /* ignore */ } });
        pcmSources = [];
    }
    if (pcmCtx) {
        try { pcmCtx.close(); } catch (e) { /* ignore */ }
        pcmCtx = null;
        pcmGain = null;
        pcmAnalyser = null;
        pcmNextTime = 0;
    }
    audioPlayer.pause();
    audioPlayer.removeAttribute('src');
    try { audioPlayer.load(); } catch (e) { /* not supported everywhere */ }
    if (audioObjectUrl) {
        try { URL.revokeObjectURL(audioObjectUrl); } catch (e) { /* ignore */ }
        audioObjectUrl = null;
    }
    if (mediaSource && mediaSource.readyState === 'open') {
        try { mediaSource.endOfStream(); } catch (e) { /* ignore */ }
    }
    sourceBuffer = null;
    mediaSource = null;
    bufferQueue = [];
    activeMseCodec = 'mp3';
    webmInitHeader = null;
    webmInitSearch = new Uint8Array(0);
    audioPlayer.playbackRate = 1.0;
    updateBufferStatus(null);
    stopAudioFftLoop();
    drawAudioFftCanvas(false);
}

export function toggleAudioMse() {
    if (S.audioStreaming) stopAudioMSE();
    else startAudioMSE();
}

export function getAudioPlayer() {
    return audioPlayer;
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
    if (!S.audioStreaming) startAudioMSE();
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

export function initAudioBindings() {
    bindDenoisePair($('denoise-enable'), $('denoise-strength'));
    bindDenoisePair($('fab-denoise-enable'), $('fab-denoise-strength'));
    updateDenoiseUi();

    if (typeof document !== 'undefined' && document.addEventListener) {
        document.addEventListener('visibilitychange', syncWakeLock);
    }

    const startAudioBtn = $('start-audio-btn');
    if (startAudioBtn) startAudioBtn.onclick = () => toggleAudioMse();

    const recToggleBtn = $('rec-toggle-btn');
    if (recToggleBtn) recToggleBtn.onclick = () => toggleRecording();

    const audioPanel = $('audio-panel');
    if (audioPanel && typeof audioPanel.addEventListener === 'function') {
        audioPanel.addEventListener('toggle', () => {
            if (audioPanel.open) {
                drawAudioFftCanvas(false);
                syncAudioFftLoop();
            } else {
                stopAudioFftLoop();
            }
        });
    }
    if (typeof window !== 'undefined' && window.addEventListener) {
        window.addEventListener('resize', () => drawAudioFftCanvas(false));
    }
    drawAudioFftCanvas(false);
}

function ensureMseAnalyser() {
    if (mseAnalyser) {
        if (mseCtx && mseCtx.state === 'suspended') mseCtx.resume().catch(() => {});
        return mseAnalyser;
    }
    const AudioCtx = (typeof window !== 'undefined') && (window.AudioContext || window.webkitAudioContext);
    if (!AudioCtx) return null;
    try {
        mseCtx = new AudioCtx();
        mseSource = mseCtx.createMediaElementSource(audioPlayer);
        mseAnalyser = mseCtx.createAnalyser();
        mseAnalyser.fftSize = AUDIO_FFT_SIZE;
        mseAnalyser.smoothingTimeConstant = 0.35;
        mseSource.connect(mseAnalyser);
        mseAnalyser.connect(mseCtx.destination);
        if (mseCtx.state === 'suspended') mseCtx.resume().catch(() => {});
        return mseAnalyser;
    } catch (e) {
        mseCtx = null;
        mseSource = null;
        mseAnalyser = null;
        return null;
    }
}

function getActiveAudioAnalyser() {
    return S.activeAudioRaw ? pcmAnalyser : mseAnalyser;
}

function audioFftRange(analyser) {
    const sr = (analyser && analyser.context && analyser.context.sampleRate) || 48000;
    const nyquist = Math.max(1000, sr / 2);
    const fMin = AUDIO_FFT_MIN_FREQ;
    const fMax = Math.max(fMin * 2, Math.min(AUDIO_FFT_MAX_FREQ_CAP, nyquist));
    const mMin = Math.log(1 + fMin / AUDIO_MEL_KNEE_HZ);
    const mMax = Math.log(1 + fMax / AUDIO_MEL_KNEE_HZ);
    return { fMin, fMax, mMin, mMax, mSpan: mMax - mMin, nyquist };
}

function drawAudioFftCanvas(stepWaterfall) {
    const canvas = $('audio-fft-canvas');
    if (!canvas) return;
    const ctx = canvas.getContext('2d', { alpha: false });
    if (!ctx) return;

    const wLogical = Math.max(1, canvas.clientWidth || 260);
    const hLogical = Math.max(1, canvas.clientHeight || 140);
    const dpi = (typeof window !== 'undefined' && window.devicePixelRatio) ? window.devicePixelRatio : 1;
    const cw = Math.max(1, Math.round(wLogical * dpi));
    const ch = Math.max(1, Math.round(hLogical * dpi));
    if (canvas.width !== cw || canvas.height !== ch) {
        canvas.width = cw;
        canvas.height = ch;
    }

    if (!audioWfBuf) {
        audioWfBuf = document.createElement('canvas');
        audioWfCtx = audioWfBuf.getContext('2d', { alpha: false });
    }
    if (!audioWfCtx) return;

    if (audioWfBuf.width !== wLogical || audioWfBuf.height !== hLogical) {
        audioWfBuf.width = wLogical;
        audioWfBuf.height = hLogical;
        audioWfCtx.fillStyle = '#0f1115';
        audioWfCtx.fillRect(0, 0, wLogical, hLogical);
        audioColImg = null;
    }

    const analyser = getActiveAudioAnalyser();
    const { fMin, fMax, mMin, mSpan, nyquist } = audioFftRange(analyser);

    if (stepWaterfall && analyser && S.audioStreaming) {
        const nBins = analyser.frequencyBinCount;
        if (!audioFreqData || audioFreqData.length !== nBins) {
            audioFreqData = new Float32Array(nBins);
        }
        analyser.getFloatFrequencyData(audioFreqData);

        if (!audioColImg && typeof audioWfCtx.createImageData === 'function') {
            audioColImg = audioWfCtx.createImageData(1, hLogical);
        }
        if (audioColImg) {
            audioWfCtx.globalCompositeOperation = 'copy';
            audioWfCtx.drawImage(audioWfBuf, -1, 0);
            audioWfCtx.globalCompositeOperation = 'source-over';

            const hzPerBin = nyquist / nBins;
            const dbRange = Math.max(1, AUDIO_FFT_MAX_DB - AUDIO_FFT_MIN_DB);
            const data = audioColImg.data;

            for (let y = 0; y < hLogical; y++) {
                const uTop = 1 - y / hLogical;
                const uBot = 1 - (y + 1) / hLogical;
                const fLow = AUDIO_MEL_KNEE_HZ * (Math.exp(mMin + mSpan * uBot) - 1);
                const fHigh = AUDIO_MEL_KNEE_HZ * (Math.exp(mMin + mSpan * uTop) - 1);
                const b0 = fLow / hzPerBin;
                const b1 = fHigh / hzPerBin;

                let db;
                if (b1 - b0 <= 1) {
                    const bm = Math.max(0, Math.min(nBins - 1, (b0 + b1) * 0.5));
                    const i0 = Math.floor(bm);
                    const i1 = Math.min(nBins - 1, i0 + 1);
                    const t = bm - i0;
                    db = audioFreqData[i0] * (1 - t) + audioFreqData[i1] * t;
                } else {
                    const i0 = Math.max(0, Math.floor(b0));
                    const i1 = Math.min(nBins - 1, Math.ceil(b1));
                    db = -Infinity;
                    for (let i = i0; i <= i1; i++) {
                        if (audioFreqData[i] > db) db = audioFreqData[i];
                    }
                }

                const norm = (db - AUDIO_FFT_MIN_DB) / dbRange;
                const v = Math.max(0, Math.min(255, Math.round(norm * 255)));
                const [r, g, b] = getHotColor(v);
                const p = y * 4;
                data[p] = r;
                data[p + 1] = g;
                data[p + 2] = b;
                data[p + 3] = 255;
            }
            audioWfCtx.putImageData(audioColImg, wLogical - 1, 0);
        }
    }

    ctx.save();
    if (ctx.setTransform) ctx.setTransform(dpi, 0, 0, dpi, 0, 0);
    ctx.fillStyle = '#0f1115';
    ctx.fillRect(0, 0, wLogical, hLogical);
    ctx.drawImage(audioWfBuf, 0, 0, wLogical, hLogical);

    const gutterW = 32;
    ctx.fillStyle = 'rgba(15, 17, 21, 0.72)';
    ctx.fillRect(0, 0, gutterW, hLogical);

    ctx.font = `500 10px ${CANVAS_FONT_MONO}`;
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    let lastLabelY = Infinity;

    for (const kf of AUDIO_KEY_FREQS) {
        if (kf.f < fMin || kf.f > fMax) continue;
        const u = (Math.log(1 + kf.f / AUDIO_MEL_KNEE_HZ) - mMin) / mSpan;
        const y = (1 - u) * hLogical;
        if (y < 7 || y > hLogical - 7) continue;

        ctx.strokeStyle = 'rgba(148, 163, 184, 0.16)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(gutterW, Math.round(y) + 0.5);
        ctx.lineTo(wLogical, Math.round(y) + 0.5);
        ctx.stroke();

        if (Math.abs(lastLabelY - y) >= 14) {
            ctx.strokeStyle = 'rgba(148, 163, 184, 0.45)';
            ctx.beginPath();
            ctx.moveTo(gutterW - 4, Math.round(y) + 0.5);
            ctx.lineTo(gutterW, Math.round(y) + 0.5);
            ctx.stroke();

            ctx.fillStyle = '#cbd5e1';
            ctx.fillText(kf.label, gutterW - 6, y);
            lastLabelY = y;
        }
    }
    ctx.restore();
}

function stopAudioFftLoop() {
    if (audioFftRaf && typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(audioFftRaf);
    }
    audioFftRaf = 0;
}

function syncAudioFftLoop() {
    const audioPanel = $('audio-panel');
    const visible = !audioPanel || audioPanel.open !== false;
    if (!S.audioStreaming || !visible || typeof requestAnimationFrame !== 'function') {
        stopAudioFftLoop();
        return;
    }
    if (audioFftRaf) return;
    const tick = () => {
        audioFftRaf = 0;
        const panel = $('audio-panel');
        if (!S.audioStreaming || (panel && panel.open === false)) return;
        drawAudioFftCanvas(true);
        audioFftRaf = requestAnimationFrame(tick);
    };
    audioFftRaf = requestAnimationFrame(tick);
}
