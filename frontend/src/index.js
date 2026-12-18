import './style.css';
import {
    registerApiHooks, initApiBindings, flushSavePrefs, restoreGlobalPrefs,
    restoreDevicePrefs, applyStatus, register, reRegisterSession, updateControl,
    teardownSession, resumeSession,
} from './api.js';
import {
    registerWaterfallHooks, initWaterfallBindings, updateDisplay, resizeCanvas,
    startFFTStream, stopFFTStream, resetWaterfallOnDeviceSwitch, viewMapping, historyTransform,
    smoothSpectrum, handleFFTPacket, refreshFftFps, resetFftFps, getFftFps,
} from './waterfall.js';
import {
    registerGestureHooks, initControlBindings, updateBwOptions, applyStickyStep,
    applyStickyStepBand, maxZoom, clampSpan, sliderFromPpm, formatPpm, ppmFromSlider,
    setPpm, applyView, applyZoom, applyDbRange, setDbWindow, snapTuneFreq, autoScaleFft,
} from './gestures.js';
import {
    initAudioBindings, setAudioUi, updateBufferStatus, updateRecordingUi,
    updateDenoiseUi, updateSquelchUi, applySquelchStatus, startAudioMSE, stopAudioMSE, toggleAudioMse,
    getBrowserAudioRate, buildWavHeader, findMp3Sync, startRecording,
    stopRecording, recFeedChunk, createJitterTracker, jitterRecord, jitterBounds,
} from './audio.js';
import {
    registerDecoderHooks, initDecoderBindings, syncDecoderStream, stopDecoderStream,
    updateDecoderModeTag, handleDecoderPacket, openDecoderPanel,
    isDecoderStreamActive,
} from './decoder.js';
import {
    initFabBindings, buildDial, renderFab, stepBw, setDemodFreq, stepDemod,
} from './fab.js';
import { initUi, openSidebar, updateCanvasClock } from './ui.js';
import { initSystemPanel, refreshSystemStream } from './system.js';
import { initLock } from './lock.js';
import { bwLabel, fmtSI } from './utils.js';

registerApiHooks({
    applyStatus,
    updateDisplay,
    restoreDevicePrefs,
    stopAudioMSE,
    startAudioMSE,
    startFFTStream,
    stopFFTStream,
    resizeCanvas,
    syncDecoderStream,
    stopDecoderStream,
    updateDecoderModeTag,
    updateDenoiseUi,
    updateSquelchUi,
    applySquelchStatus,
    updateBwOptions,
    applyStickyStep,
    maxZoom,
    clampSpan,
    sliderFromPpm,
    formatPpm,
    resetWaterfallOnDeviceSwitch,
    updateRecordingUi,
    systemSessionChanged: refreshSystemStream,
});

registerWaterfallHooks({
    renderFab,
    applyView,
    setDemodFreq,
    snapTuneFreq,
    applyStickyStepBand,
    reRegisterSession,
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
    window.addEventListener('pagehide', teardownSession);
    window.addEventListener('unload', teardownSession);
    window.addEventListener('pageshow', (e) => {
        if (e && e.persisted) resumeSession();
    });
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
initSystemPanel();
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
        refreshFftFps,
        resetFftFps,
        getFftFps,
        updateSquelchUi,
        applySquelchStatus,
    });
}
