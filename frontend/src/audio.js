import { S } from './state.js';
import { $, iconSvg } from './utils.js';
import { updateControl, scheduleSavePrefs } from './api.js';
import { updateBwOptions } from './gestures.js';
import { updateDisplay } from './waterfall.js';
import {
    AUDIO_FFT_SIZE, setPcmAnalyser, ensureMseAnalyser,
    drawAudioFftCanvas, stopAudioFftLoop, syncAudioFftLoop,
} from './audio_fft.js';
import {
    WEBM_OPUS_MIME, registerRecorderHooks, shouldUseOpusMse,
    setActiveMseCodec, getActiveMseCodec, isRecording, isRecordingRaw, setRecSampleRate,
    resetWebmInit, captureWebmInit, findMp3Sync, buildWavHeader,
    recFeedChunk, updateRecordingUi, startRecording, stopRecording, toggleRecording,
} from './recorder.js';

export {
    findMp3Sync, buildWavHeader, recFeedChunk,
    updateRecordingUi, startRecording, stopRecording, toggleRecording,
};

const audioPlayer = new Audio();
let sourceBuffer = null;
let mediaSource = null;
let bufferQueue = [];
let bufferStatusElement = null;
let audioObjectUrl = null;
let audioReader = null;
let audioAbort = null;
let audioStopped = false;
let audioStreamGen = 0;
let audioBuffering = false;
let audioBufferTimer = null;

let pcmCtx = null;
let pcmGain = null;
let pcmNextTime = 0;
let pcmSources = [];
let outputVolume = 1.0;
let outputMuted = false;
let browserAudioRate = null;

let wakeLock = null;
let wakeLockPending = false;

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

/* ---------------------------------------------------------------------------
 * Server-side squelch: the gate itself runs in the demodulator (channel power
 * vs. threshold), the UI only chooses on/off and the threshold.
 * ------------------------------------------------------------------------- */

export function updateSquelchUi() {
    const enable = $('squelch-enable');
    const level = $('squelch-level');
    const value = $('squelch-level-value');
    const stateEl = $('squelch-state');
    const group = $('squelch-group');

    const demodModeSelect = $('demod-mode');
    const isRaw = !!demodModeSelect && demodModeSelect.value === 'RAW';

    if (enable) {
        enable.checked = S.squelchOn;
        enable.disabled = isRaw;
    }
    if (level) {
        level.disabled = !S.squelchOn || isRaw;
        level.value = String(S.squelchDb);
    }
    if (value) value.innerText = `${Math.round(S.squelchDb)} dBFS`;
    if (group) group.classList.toggle('muted', isRaw);
    if (stateEl) {
        if (isRaw) {
            stateEl.className = 'muted-text';
            stateEl.innerText = 'n/a in RAW';
        } else if (!S.squelchOn) {
            stateEl.className = 'muted-text';
            stateEl.innerText = 'off';
        }
    }
}

/** Paint the live gate state pushed by the server (``squelch_open``/``level``). */
export function applySquelchStatus(sess) {
    const stateEl = $('squelch-state');
    if (!stateEl || !sess) return;
    const demodModeSelect = $('demod-mode');
    const isRaw = !!demodModeSelect && demodModeSelect.value === 'RAW';
    if (isRaw || !sess.squelch) {
        updateSquelchUi();
        return;
    }
    const lvl = Number(sess.squelch_level);
    const lvlTag = isFinite(lvl) ? ` ${lvl.toFixed(0)}` : '';
    if (sess.squelch_open) {
        stateEl.className = 'squelch-live open';
        stateEl.innerText = `open${lvlTag}`;
    } else {
        stateEl.className = 'squelch-live closed';
        stateEl.innerText = `muted${lvlTag}`;
    }
}

function sendSquelch() {
    S.squelchTouchTs = Date.now();
    updateControl({
        squelch: S.squelchOn,
        squelch_db: Math.round(S.squelchDb),
    });
    scheduleSavePrefs();
}

function bindSquelch() {
    const enable = $('squelch-enable');
    const level = $('squelch-level');
    if (enable) {
        enable.onchange = () => {
            S.squelchOn = !!enable.checked;
            S.squelchTouchTs = Date.now();
            updateSquelchUi();
            sendSquelch();
        };
    }
    if (level) {
        level.oninput = () => {
            S.squelchDb = parseFloat(level.value);
            S.squelchTouchTs = Date.now();
            updateSquelchUi();
        };
        level.onchange = () => sendSquelch();
    }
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
    const codecTag = S.activeAudioRaw ? 'PCM' : (getActiveMseCodec() === 'opus' ? 'Opus' : 'MP3');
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

    const ac = typeof AbortController !== 'undefined' ? new AbortController() : null;
    audioAbort = ac;
    try {
        const response = await fetch(`/audio/${encodeURIComponent(S.sessionId)}.pcm`, ac ? { signal: ac.signal } : undefined);
        if (response.status === 404) {
            stopAudioMSE();
            return;
        }
        if (!response.ok || !response.body) throw new Error(`PCM stream ${response.status}`);
        if (audioStopped || gen !== audioStreamGen) {
            try { response.body.cancel(); } catch (e) { /* ignore */ }
            return;
        }

        const streamRate = Math.max(8000, Number(response.headers.get('X-Audio-Sample-Rate')) || 48000);
        const fmt = (response.headers.get('X-Audio-Format') || 's16le').toLowerCase();
        const isS16 = fmt !== 'f32le';
        const FRAME_BYTES = isS16 ? 4 : 8;
        S.pcmStreamRate = streamRate;
        setRecSampleRate(streamRate);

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
        const analyser = pcmCtx.createAnalyser();
        analyser.fftSize = AUDIO_FFT_SIZE;
        analyser.smoothingTimeConstant = 0.35;
        pcmGain.connect(analyser);
        analyser.connect(pcmCtx.destination);
        setPcmAnalyser(analyser);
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
            if (isRecording() && isRecordingRaw()) {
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
        if (!audioStopped && !(e && e.name === 'AbortError')) console.error('PCM fetch error:', e);
    } finally {
        if (audioAbort === ac) audioAbort = null;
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

export async function startAudioMSE() {
    if (S.audioStreaming) return;
    const gen = ++audioStreamGen;
    audioStopped = false;
    audioBuffering = false;
    S.audioStreaming = true;
    const demodModeSelect = $('demod-mode');
    S.activeAudioRaw = demodModeSelect && demodModeSelect.value === 'RAW';
    resetWebmInit();
    const useOpus = !S.activeAudioRaw && shouldUseOpusMse();
    setActiveMseCodec(useOpus ? 'opus' : 'mp3');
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
    ensureMseAnalyser(audioPlayer);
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

        const ac = typeof AbortController !== 'undefined' ? new AbortController() : null;
        audioAbort = ac;
        try {
            const url = useOpus ? `/audio/${encodeURIComponent(S.sessionId)}.webm` : `/audio/${encodeURIComponent(S.sessionId)}.mp3`;
            const response = await fetch(url, ac ? { signal: ac.signal } : undefined);
            if (useOpus && response.status === 501) {
                if (S.status) S.status.audio_codecs = ['mp3'];
                stopAudioMSE();
                startAudioMSE();
                return;
            }
            if (response.status === 404) {
                stopAudioMSE();
                return;
            }
            if (!response.ok || !response.body) throw new Error(`Audio stream ${response.status}`);
            if (audioStopped || gen !== audioStreamGen) {
                try { response.body.cancel(); } catch (e) { /* ignore */ }
                return;
            }
            const reader = response.body.getReader();
            audioReader = reader;
            for (; ;) {
                const { done, value } = await reader.read();
                if (done || audioStopped || gen !== audioStreamGen) break;
                if (value && value.length) {
                    jitterRecord(audioJitter, performance.now());
                    if (useOpus) captureWebmInit(value);
                }
                if (isRecording() && !isRecordingRaw() && value && value.length) {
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
            if (!audioStopped && gen === audioStreamGen && !(e && e.name === 'AbortError')) {
                console.error('MSE fetch error:', e);
            }
        } finally {
            if (audioAbort === ac) audioAbort = null;
        }
    });

    audioPlayer.play().catch(err => console.error('MSE playback start failed', err));
}

export function stopAudioMSE() {
    audioStreamGen++;
    if (isRecording()) stopRecording();
    if (audioBufferTimer) {
        clearInterval(audioBufferTimer);
        audioBufferTimer = null;
    }
    audioStopped = true;
    S.audioStreaming = false;
    audioBuffering = false;
    S.activeAudioRaw = false;
    setAudioUi();

    if (audioAbort) {
        try { audioAbort.abort(); } catch (e) { /* ignore */ }
        audioAbort = null;
    }
    if (audioReader) {
        try { audioReader.cancel(); } catch (e) { /* already closed */ }
        audioReader = null;
    }
    if (pcmSources.length) {
        pcmSources.forEach((s) => {
            try { s.stop(); } catch (e) { /* ignore */ }
            try { s.disconnect(); } catch (e) { /* ignore */ }
        });
        pcmSources = [];
    }
    if (pcmGain) {
        try { pcmGain.disconnect(); } catch (e) { /* ignore */ }
        pcmGain = null;
    }
    if (pcmCtx) {
        try { pcmCtx.close().catch(() => {}); } catch (e) { /* ignore */ }
        pcmCtx = null;
        setPcmAnalyser(null);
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
    setActiveMseCodec('mp3');
    resetWebmInit();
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

export function initAudioBindings() {
    registerRecorderHooks({ startAudioMSE });
    bindDenoisePair($('denoise-enable'), $('denoise-strength'));
    bindDenoisePair($('fab-denoise-enable'), $('fab-denoise-strength'));
    updateDenoiseUi();
    bindSquelch();
    updateSquelchUi();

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
