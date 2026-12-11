import { S, CANVAS_FONT_MONO } from './state.js';
import { $ } from './utils.js';
import { getHotColor } from './colormap.js';

export const AUDIO_FFT_SIZE = 4096;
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

let mseCtx = null;
let mseSource = null;
let mseAnalyser = null;
let pcmAnalyser = null;

let audioWfBuf = null;
let audioWfCtx = null;
let audioColImg = null;
let audioFreqData = null;
let audioFftRaf = 0;

export function setPcmAnalyser(analyser) {
    pcmAnalyser = analyser;
}

export function ensureMseAnalyser(audioPlayer) {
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

export function drawAudioFftCanvas(stepWaterfall) {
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

export function stopAudioFftLoop() {
    if (audioFftRaf && typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(audioFftRaf);
    }
    audioFftRaf = 0;
}

export function syncAudioFftLoop() {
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
