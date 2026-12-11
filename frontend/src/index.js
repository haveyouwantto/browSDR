import './style.css';
import {
    registerApiHooks, initApiBindings, flushSavePrefs, restoreGlobalPrefs,
    restoreDevicePrefs, applyStatus, register, updateControl,
} from './api.js';
import {
    registerWaterfallHooks, initWaterfallBindings, updateDisplay, resizeCanvas,
    startFFTStream, resetWaterfallOnDeviceSwitch, viewMapping, historyTransform,
    smoothSpectrum, handleFFTPacket,
} from './waterfall.js';
import {
    registerGestureHooks, initControlBindings, updateBwOptions, applyStickyStep,
    applyStickyStepBand, maxZoom, clampSpan, sliderFromPpm, formatPpm, ppmFromSlider,
    setPpm, applyView, applyZoom, applyDbRange, setDbWindow, snapTuneFreq, autoScaleFft,
} from './gestures.js';
import {
    initAudioBindings, setAudioUi, updateBufferStatus, updateRecordingUi,
    updateDenoiseUi, startAudioMSE, stopAudioMSE, toggleAudioMse,
    getBrowserAudioRate, buildWavHeader, findMp3Sync, startRecording,
    stopRecording, recFeedChunk, createJitterTracker, jitterRecord, jitterBounds,
} from './audio.js';
import {
    registerDecoderHooks, initDecoderBindings, syncDecoderStream,
    updateDecoderModeTag, handleDecoderPacket, openDecoderPanel,
    isDecoderStreamActive,
} from './decoder.js';
import {
    initFabBindings, buildDial, renderFab, stepBw, setDemodFreq, stepDemod,
} from './fab.js';
import { initUi, openSidebar, updateCanvasClock } from './ui.js';
import { initLock } from './lock.js';
import { bwLabel, fmtSI } from './utils.js';

registerApiHooks({
    applyStatus,
    updateDisplay,
    restoreDevicePrefs,
    stopAudioMSE,
    startAudioMSE,
    startFFTStream,
    resizeCanvas,
    syncDecoderStream,
    updateDecoderModeTag,
    updateDenoiseUi,
    updateBwOptions,
    applyStickyStep,
    maxZoom,
    clampSpan,
    sliderFromPpm,
    formatPpm,
    resetWaterfallOnDeviceSwitch,
    updateRecordingUi,
});

registerWaterfallHooks({
    renderFab,
    applyView,
    setDemodFreq,
    snapTuneFreq,
    applyStickyStepBand,
});

registerGestureHooks({
    getBrowserAudioRate,
    updateDecoderModeTag,
    updateRecordingUi,
    stopAudioMSE,
    startAudioMSE,
});

registerDecoderHooks({
    openSidebar,
});

// Boot sequence
updateBwOptions('AM');
buildDial();
restoreGlobalPrefs();
if (typeof window !== 'undefined' && window.addEventListener) {
    window.addEventListener('beforeunload', flushSavePrefs);
}
applyStickyStep(true);
setAudioUi();
updateBufferStatus(null);
updateRecordingUi();

initApiBindings();
initWaterfallBindings();
initControlBindings();
initAudioBindings();
initDecoderBindings();
initFabBindings();
initUi();
initLock();

register();

// Expose test/inspection hooks on globalThis (used by headless gesture & UI tests)
if (typeof globalThis !== 'undefined') {
    Object.assign(globalThis, {
        applyZoom,
        applyDbRange,
        setDbWindow,
        applyView,
        historyTransform,
        viewMapping,
        smoothSpectrum,
        setDemodFreq,
        stepDemod,
        renderFab,
        stepBw,
        bwLabel,
        fmtSI,
        toggleAudioMse,
        stopAudioMSE,
        autoScaleFft,
        ppmFromSlider,
        sliderFromPpm,
        setPpm,
        buildWavHeader,
        findMp3Sync,
        startRecording,
        stopRecording,
        recFeedChunk,
        createJitterTracker,
        jitterRecord,
        jitterBounds,
        handleDecoderPacket,
        openDecoderPanel,
        syncDecoderStream,
        isDecoderStreamActive,
        updateControl,
        updateCanvasClock,
        handleFFTPacket,
    });
}
