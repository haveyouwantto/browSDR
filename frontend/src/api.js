import { S, bwPresets, PREFS_KEY, DEV_PREFS_KEY, clampToHwBand } from './state.js';
import { $, getUi, formatSpan, readStorageJson, writeStorageJson } from './utils.js';

const hooks = {
    applyStatus: null,
    updateDisplay: null,
    restoreDevicePrefs: null,
    stopAudioMSE: null,
    startAudioMSE: null,
    startFFTStream: null,
    stopFFTStream: null,
    resizeCanvas: null,
    syncDecoderStream: null,
    stopDecoderStream: null,
    updateDecoderModeTag: null,
    updateDenoiseUi: null,
    updateSquelchUi: null,
    applySquelchStatus: null,
    updateBwOptions: null,
    applyStickyStep: null,
    maxZoom: null,
    clampSpan: null,
    sliderFromPpm: null,
    formatPpm: null,
    resetWaterfallOnDeviceSwitch: null,
    updateRecordingUi: null,
    onUiStatus: null,
    onUiRelayout: null,
    onUiRangeChange: null,
    onUiToast: null,
    systemSessionChanged: null,
};

export function registerApiHooks(h) {
    Object.assign(hooks, h);
}

export async function api(path, options) {
    const res = await fetch(path, options);
    if (!res.ok) throw new Error(`${path}: ${res.status}`);
    return res.json();
}

let pageUnloading = false;

export function updateControl(params) {
    if (!S.sessionId || pageUnloading) return Promise.resolve();
    const sid = S.sessionId;
    return fetch(`/control/${encodeURIComponent(sid)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(params),
    }).then((res) => {
        if (res.status === 404 && S.sessionId === sid && !pageUnloading && !reRegistering) {
            reRegisterSession();
        }
        return res;
    }).catch(e => console.error('control failed', e));
}

let pendingParams = {};
let controlTimer = null;
export function scheduleControl(params) {
    if (pageUnloading) return;
    Object.assign(pendingParams, params);
    if (controlTimer !== null) return;
    controlTimer = setTimeout(() => {
        controlTimer = null;
        const payload = pendingParams;
        pendingParams = {};
        updateControl(payload);
    }, 50);
}

export async function applySettings(params) {
    try {
        const body = S.currentDeviceId ? { device_id: S.currentDeviceId, ...params } : params;
        const data = await api('/api/settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        if (data.status_detail) applyStatus(data.status_detail);
    } catch (e) {
        console.error('settings failed', e);
    }
}

export function fillSelect(select, values, current, formatter) {
    if (!select) return;
    select.innerHTML = '';
    (values || []).forEach(v => {
        const opt = document.createElement('option');
        opt.value = v;
        opt.innerText = formatter ? formatter(v) : v;
        select.appendChild(opt);
    });
    if (current !== undefined && current !== null) select.value = current;
}

export function applyDevicesList(devices) {
    if (!Array.isArray(devices)) return;
    S.devicesList = devices;
    const hwDeviceSelect = $('hw-device-select');
    const hwRemoveBtn = $('hw-remove-btn');
    if (hwDeviceSelect) {
        const prev = hwDeviceSelect.value;
        hwDeviceSelect.innerHTML = '';
        devices.forEach((d) => {
            const opt = document.createElement('option');
            opt.value = d.id;
            const stateTag = d.connected === false ? ' (offline)' : '';
            opt.textContent = `${d.name || d.id}${stateTag}`;
            hwDeviceSelect.appendChild(opt);
        });
        if (S.currentDeviceId && devices.some(d => d.id === S.currentDeviceId)) {
            hwDeviceSelect.value = S.currentDeviceId;
        } else if (prev && devices.some(d => d.id === prev)) {
            hwDeviceSelect.value = prev;
        }
    }
    if (hwRemoveBtn) hwRemoveBtn.hidden = devices.length <= 1;
}

export async function switchDevice(deviceId) {
    if (!S.sessionId || !deviceId || deviceId === S.currentDeviceId) return;
    flushSavePrefs();
    const hwDeviceSelect = $('hw-device-select');
    const zoomSlider = $('zoom-slider');
    const zoomDisplay = $('zoom-display');
    const demodFreqInput = $('demod-freq-input');
    try {
        const data = await api(`/api/session/${S.sessionId}/device`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ device_id: deviceId }),
        });
        S.currentDeviceId = data.device_id;
        if (hooks.resetWaterfallOnDeviceSwitch) hooks.resetWaterfallOnDeviceSwitch();
        S.autoRangeDone = false;
        S.firstFFTTime = null;
        S.hwFreqRange = null;

        S.hwCenterFreq = data.center_freq;
        S.centerFreq = data.center_freq;
        S.demodFreq = data.demod_freq !== undefined ? data.demod_freq : data.center_freq;
        S.sampleRate = data.sample_rate;
        S.zoom = 1;
        S.actualSpan = S.sampleRate;
        if (zoomSlider) zoomSlider.value = 0;
        if (zoomDisplay) zoomDisplay.innerText = 'x1.0';
        if (demodFreqInput) demodFreqInput.value = Math.round(S.demodFreq);

        if (data.status_detail) applyStatus(data.status_detail);
        restoreDevicePrefs(S.currentDeviceId);
        scheduleSavePrefs();
        if (hooks.updateDisplay) hooks.updateDisplay();
        if (S.audioStreaming) {
            if (hooks.stopAudioMSE) hooks.stopAudioMSE();
            if (hooks.startAudioMSE) hooks.startAudioMSE();
        }
        const dev = S.devicesList.find(d => d.id === deviceId);
        const ui = getUi();
        if (ui && ui.toast) ui.toast(`Switched to ${dev ? dev.name : deviceId}`, 'ok');
    } catch (e) {
        console.error('switchDevice failed', e);
        if (hwDeviceSelect && S.currentDeviceId) hwDeviceSelect.value = S.currentDeviceId;
    }
}

export async function scanHardwareDevices() {
    const hwFoundSelect = $('hw-found-select');
    const hwAddBtn = $('hw-add-btn');
    if (!hwFoundSelect) return;
    try {
        const data = await api('/api/devices');
        const found = (data.devices || []).filter(d => d.driver !== 'audio');
        hwFoundSelect.innerHTML = '';
        if (!found.length) {
            const opt = document.createElement('option');
            opt.value = '';
            opt.textContent = 'No extra devices found';
            hwFoundSelect.appendChild(opt);
            if (hwAddBtn) hwAddBtn.disabled = true;
            return;
        }
        found.forEach((d) => {
            const parts = [];
            if (d.driver) parts.push(`driver=${d.driver}`);
            if (d.serial) parts.push(`serial=${d.serial}`);
            const markup = parts.join(',') || Object.entries(d).map(([k, v]) => `${k}=${v}`).join(',');
            const opt = document.createElement('option');
            opt.value = markup;
            opt.textContent = d.label || `${d.driver || 'sdr'} ${d.serial || ''}`.trim() || markup;
            hwFoundSelect.appendChild(opt);
        });
        if (hwAddBtn) hwAddBtn.disabled = false;
    } catch (e) {
        console.error('scanHardwareDevices failed', e);
    }
}

export async function addHardwareDevice() {
    const hwFoundSelect = $('hw-found-select');
    if (!hwFoundSelect || !hwFoundSelect.value) return;
    try {
        const markup = hwFoundSelect.value;
        const label = hwFoundSelect.options[hwFoundSelect.selectedIndex]?.textContent || markup;
        const data = await api('/api/devices/add', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ source: 'soapy', soapy_device: markup, name: label, persist: true }),
        });
        if (data.workers) applyDevicesList(data.workers);
        if (data.device_id) await switchDevice(data.device_id);
    } catch (e) {
        console.error('addHardwareDevice failed', e);
    }
}

export async function removeHardwareDevice() {
    if (!S.currentDeviceId || S.devicesList.length <= 1) return;
    try {
        const removing = S.currentDeviceId;
        const data = await api(`/api/devices/${encodeURIComponent(removing)}`, { method: 'DELETE' });
        if (data.workers) applyDevicesList(data.workers);
        const st = await api(`/api/status?session_id=${encodeURIComponent(S.sessionId || '')}`);
        if (st.device_id) S.currentDeviceId = st.device_id;
        applyStatus(st);
    } catch (e) {
        console.error('removeHardwareDevice failed', e);
    }
}

export function applyStatus(st) {
    if (!st) return;
    S.status = st;
    if (st.audio_codecs && hooks.updateRecordingUi) hooks.updateRecordingUi();
    if (st.device_id) S.currentDeviceId = st.device_id;
    if (st.devices) applyDevicesList(st.devices);
    const dev = st.device || {};
    if (dev.sample_rate) S.sampleRate = dev.sample_rate;
    if (st.center_freq !== undefined && Math.abs(st.center_freq - S.hwCenterFreq) > 1) {
        S.hwCenterFreq = st.center_freq;
        S.centerFreq = st.center_freq;
    }

    const deviceLabel = $('device-label');
    const sampleRateSelect = $('sample-rate-select');
    const antennaSelect = $('antenna-select');
    const bandwidthSelect = $('bandwidth-select');
    const ppmSlider = $('ppm-slider');
    const ppmDisplay = $('ppm-display');
    const gainSlider = $('gain-slider');
    const gainDisplay = $('gain-display');
    const gainAuto = $('gain-auto');
    const cfi = $('center-freq-input');

    if (deviceLabel) {
        deviceLabel.innerText = `${dev.driver || st.source || '?'} ${dev.hardware || ''} ${dev.stream_format ? '(' + dev.stream_format + ')' : ''}`.trim();
    }

    const rates = (dev.sample_rates || []);
    if (rates.length) {
        fillSelect(sampleRateSelect, rates, String(Math.round(st.sample_rate || S.sampleRate)),
            r => formatSpan(Number(r)));
    } else {
        fillSelect(sampleRateSelect, [st.sample_rate], String(Math.round(st.sample_rate || S.sampleRate)),
            r => formatSpan(Number(r)));
    }

    const antennas = dev.antennas || [];
    fillSelect(antennaSelect, antennas.length ? antennas : ['-'], dev.antenna || (antennas[0] || '-'));
    if (antennaSelect) antennaSelect.disabled = antennas.length <= 1;

    const bws = (dev.bandwidths || []);
    const bwValues = ['0'].concat(bws.map(b => String(Math.round(b))));
    fillSelect(bandwidthSelect, bwValues, String(Math.round(st.bandwidth || 0)),
        b => (Number(b) === 0 ? 'Auto' : formatSpan(Number(b))));

    // Keep EVERY usable band: the MT7921 reports two disjoint ranges
    // (2.19-2.61 GHz and 4.5-6.2 GHz) and clamping to ranges[0] alone made
    // 5 GHz unreachable. `minimum`/`maximum` stay as the outer hull for
    // callers that only need a coarse bound; `bands` drives exact clamping.
    const frs = (dev.frequency_range || []).filter(r => r && r.maximum > r.minimum);
    if (frs.length) {
        S.hwFreqRange = {
            minimum: Math.min(...frs.map(r => r.minimum)),
            maximum: Math.max(...frs.map(r => r.maximum)),
            bands: frs.map(r => ({ minimum: r.minimum, maximum: r.maximum })),
        };
    } else {
        S.hwFreqRange = null;
    }

    if (ppmSlider) {
        if (dev.frequency_correction_supported === false) {
            ppmSlider.disabled = true;
            ppmSlider.title = 'this driver has no ppm correction';
        } else {
            ppmSlider.disabled = false;
        }
        const ppm = st.frequency_correction !== undefined ? st.frequency_correction : dev.frequency_correction;
        if (ppm !== undefined && ppm !== null && Date.now() - S.ppmTouchTs > 3000) {
            if (hooks.sliderFromPpm) ppmSlider.value = hooks.sliderFromPpm(ppm);
            if (ppmDisplay && hooks.formatPpm) ppmDisplay.innerText = hooks.formatPpm(ppm);
        }
    }

    if (dev.gain && gainSlider && gainAuto) {
        S.gainRange = dev.gain;
        gainSlider.min = S.gainRange.min;
        gainSlider.max = S.gainRange.max;
        gainSlider.step = S.gainRange.step || 0.1;
        if (!gainAuto.checked && gainDisplay) {
            gainSlider.value = S.gainRange.value;
            gainDisplay.innerText = `${Number(S.gainRange.value).toFixed(1)} dB`;
        }
        gainAuto.checked = String(st.gain_mode || 'auto') === 'auto';
    }

    if (cfi) cfi.value = Math.round(S.centerFreq);
    if (hooks.updateDisplay) hooks.updateDisplay();
    const ui = getUi();
    if (ui && ui.onRangeChange) ui.onRangeChange();
}

export function flushSavePrefs() {
    if (!S.prefsSaveReady) return;
    const fftEnableCb = $('fft-enable-checkbox');
    const fftFpsSelect = $('fft-fps-select');
    const demodModeSelect = $('demod-mode');
    writeStorageJson(PREFS_KEY, {
        deviceId: S.currentDeviceId,
        fftMin: S.fftMin,
        fftMax: S.fftMax,
        fftFps: (fftFpsSelect && Number(fftFpsSelect.value) >= 1) ? Number(fftFpsSelect.value) : 20,
        fftEnabled: fftEnableCb ? !!fftEnableCb.checked : true,
        denoise: !!S.denoiseOn,
        denoiseStrength: S.denoiseStrength,
        squelch: !!S.squelchOn,
        squelchDb: Math.round(S.squelchDb),
    });
    if (S.currentDeviceId) {
        const all = readStorageJson(DEV_PREFS_KEY, {});
        all[S.currentDeviceId] = {
            demodFreq: Math.round(S.demodFreq),
            demodMode: demodModeSelect ? demodModeSelect.value : 'AM',
            demodBw: Math.round(S.demodBw),
            zoom: S.zoom,
            viewCenterFreq: Math.round(S.centerFreq),
        };
        writeStorageJson(DEV_PREFS_KEY, all);
    }
}

export function scheduleSavePrefs() {
    if (!S.prefsSaveReady) return;
    if (S.prefsSaveTimer !== null) return;
    S.prefsSaveTimer = setTimeout(() => {
        S.prefsSaveTimer = null;
        flushSavePrefs();
    }, 150);
}

export function restoreGlobalPrefs() {
    const p = readStorageJson(PREFS_KEY, null);
    if (!p || typeof p !== 'object') return;
    const fftMinInput = $('fft-min');
    const fftMaxInput = $('fft-max');
    const fftFpsSelect = $('fft-fps-select');
    const fftEnableCb = $('fft-enable-checkbox');
    if (isFinite(p.fftMin) && isFinite(p.fftMax) && p.fftMax - p.fftMin >= 5) {
        S.fftMin = Number(p.fftMin);
        S.fftMax = Number(p.fftMax);
        if (fftMinInput) fftMinInput.value = S.fftMin;
        if (fftMaxInput) fftMaxInput.value = S.fftMax;
        S.autoRangeDone = true;
    }
    if (fftFpsSelect && isFinite(p.fftFps) && Number(p.fftFps) >= 1) {
        const v = String(Math.round(Number(p.fftFps)));
        if ([...fftFpsSelect.options].some(o => o.value === v)) fftFpsSelect.value = v;
    }
    if (fftEnableCb && typeof p.fftEnabled === 'boolean') {
        fftEnableCb.checked = p.fftEnabled;
        S.fftEnabled = p.fftEnabled;
    } else if (fftEnableCb) {
        S.fftEnabled = !!fftEnableCb.checked;
    }
    if (typeof p.denoise === 'boolean') S.denoiseOn = p.denoise;
    if (isFinite(p.denoiseStrength)) {
        S.denoiseStrength = Math.min(1, Math.max(0, Number(p.denoiseStrength)));
    }
    S.denoiseTouchTs = Date.now();
    if (hooks.updateDenoiseUi) hooks.updateDenoiseUi();
    if (typeof p.squelch === 'boolean') S.squelchOn = p.squelch;
    if (isFinite(p.squelchDb)) {
        S.squelchDb = Math.min(-20, Math.max(-110, Number(p.squelchDb)));
    }
    S.squelchTouchTs = Date.now();
    if (hooks.updateSquelchUi) hooks.updateSquelchUi();
}

export function restoreDevicePrefs(devId) {
    const fftEnableCb = $('fft-enable-checkbox');
    const fftFpsSelect = $('fft-fps-select');
    const demodModeSelect = $('demod-mode');
    const demodFreqInput = $('demod-freq-input');
    const zoomSlider = $('zoom-slider');
    const zoomDisplay = $('zoom-display');
    const ctrl = {
        fft_enabled: fftEnableCb ? !!fftEnableCb.checked : true,
        fft_fps: (fftFpsSelect && Number(fftFpsSelect.value) >= 1) ? Number(fftFpsSelect.value) : 20,
        denoise: !!S.denoiseOn,
        denoise_strength: S.denoiseStrength,
        squelch: !!S.squelchOn,
        squelch_db: Math.round(S.squelchDb),
    };
    const all = readStorageJson(DEV_PREFS_KEY, {});
    const dp = devId ? all[devId] : null;
    if (dp && typeof dp === 'object') {
        if (dp.demodMode && bwPresets[dp.demodMode] && demodModeSelect) {
            demodModeSelect.value = dp.demodMode;
            if (hooks.updateBwOptions) hooks.updateBwOptions(dp.demodMode, Number(dp.demodBw) || undefined);
            ctrl.demod_mode = demodModeSelect.value;
            ctrl.demod_bw = S.demodBw;
        }
        if (isFinite(dp.demodFreq)) {
            const lo = S.hwFreqRange ? S.hwFreqRange.minimum : 0;
            const hi = S.hwFreqRange ? S.hwFreqRange.maximum : 999999999999;
            S.demodFreq = Math.min(hi, Math.max(lo, Math.round(Number(dp.demodFreq))));
            if (demodFreqInput) demodFreqInput.value = S.demodFreq;
            ctrl.demod_freq = S.demodFreq;
        }
        if (hooks.applyStickyStep) hooks.applyStickyStep(true);
        if (isFinite(dp.zoom) && Number(dp.zoom) >= 1 && S.sampleRate > 0 && hooks.maxZoom && hooks.clampSpan) {
            const mz = hooks.maxZoom();
            const z = Math.min(mz, Math.max(1, Number(dp.zoom)));
            const span = hooks.clampSpan(S.sampleRate / z);
            const lo = S.hwCenterFreq - S.sampleRate / 2 + span / 2;
            const hi = S.hwCenterFreq + S.sampleRate / 2 - span / 2;
            const targetC = isFinite(dp.viewCenterFreq) ? Number(dp.viewCenterFreq) : S.demodFreq;
            S.centerFreq = lo <= hi ? Math.round(Math.min(hi, Math.max(lo, targetC))) : S.hwCenterFreq;
            S.zoom = S.sampleRate / span;
            S.actualSpan = span;
            if (zoomSlider) zoomSlider.value = mz > 1 ? Math.log(S.zoom) / Math.log(mz) : 0;
            if (zoomDisplay) zoomDisplay.innerText = `x${S.zoom.toFixed(1)}`;
            ctrl.zoom = S.zoom;
            ctrl.view_center_freq = S.centerFreq;
        }
    }
    updateControl(ctrl);
}

let eventsSource = null;
let eventsRetryTimer = null;
let pingTimer = null;
let reRegistering = false;

function beaconUnregister(sid) {
    if (!sid) return;
    const url = `/unregister/${encodeURIComponent(sid)}`;
    let sent = false;
    if (typeof navigator !== 'undefined' && typeof navigator.sendBeacon === 'function') {
        try { sent = navigator.sendBeacon(url, ''); } catch (e) { /* ignore */ }
    }
    if (!sent && typeof fetch === 'function') {
        try { fetch(url, { method: 'POST', keepalive: true }).catch(() => {}); } catch (e) { /* ignore */ }
    }
}

function stopPingTimer() {
    if (pingTimer !== null) {
        clearInterval(pingTimer);
        pingTimer = null;
    }
}

function startPingTimer() {
    stopPingTimer();
    if (typeof setInterval !== 'function' || typeof fetch !== 'function') return;
    pingTimer = setInterval(() => {
        if (!S.sessionId || pageUnloading || reRegistering) return;
        const sid = S.sessionId;
        fetch(`/api/session/${encodeURIComponent(sid)}/ping`, { method: 'POST', keepalive: true })
            .then((res) => {
                if (res && res.status === 404 && S.sessionId === sid && !pageUnloading && !reRegistering) {
                    reRegisterSession();
                }
            })
            .catch(() => { /* offline handled by EventSource */ });
    }, 15000);
}

export function applyStatusUpdate(st) {
    if (!st) return;
    if (st.error) console.warn('SDR error:', st.error);
    if (st.devices) applyDevicesList(st.devices);
    if (st.sample_rate && Math.abs(st.sample_rate - S.sampleRate) > 1) applyStatus(st);
    const ui = getUi();
    if (ui && ui.onStatus) ui.onStatus(st);
}

export function applySessionUpdate(s) {
    if (!s) return;
    if (hooks.updateDecoderModeTag && s.mode) hooks.updateDecoderModeTag(s.mode);
    const fftFpsSelect = $('fft-fps-select');
    const stereoIndicator = $('stereo-indicator');
    if (fftFpsSelect && typeof s.fft_fps === 'number') {
        const v = String(Math.round(s.fft_fps));
        if ([...fftFpsSelect.options].some(o => o.value === v)) {
            fftFpsSelect.value = v;
        }
    }
    if (stereoIndicator) {
        if (s.mode === 'WFM') {
            stereoIndicator.innerText = `Stereo: ${s.stereo ? 'locked' : 'mono'} (pilot ${s.pilot.toFixed(3)})`;
        } else if (s.mode === 'RAW') {
            const fsK = Math.round((s.audio_fs || 48000) / 1000);
            stereoIndicator.innerText = `Mode: RAW ${fsK} kS/s s16`;
        } else {
            stereoIndicator.innerText = `Mode: ${s.mode} ${s.bw >= 1000 ? (s.bw / 1000) + 'k' : s.bw + 'Hz'}`;
        }
    }
    if (Date.now() - S.denoiseTouchTs > 1500) {
        let changed = false;
        if (typeof s.denoise === 'boolean' && s.denoise !== S.denoiseOn) {
            S.denoiseOn = s.denoise;
            changed = true;
        }
        if (typeof s.denoise_strength === 'number'
            && Math.abs(s.denoise_strength - S.denoiseStrength) > 0.001) {
            S.denoiseStrength = s.denoise_strength;
            changed = true;
        }
        if (changed && hooks.updateDenoiseUi) hooks.updateDenoiseUi();
    }
    if (hooks.applySquelchStatus) hooks.applySquelchStatus(s);
    if (Date.now() - S.squelchTouchTs > 1500) {
        let changed = false;
        if (typeof s.squelch === 'boolean' && s.squelch !== S.squelchOn) {
            S.squelchOn = s.squelch;
            changed = true;
        }
        if (typeof s.squelch_db === 'number' && Math.abs(s.squelch_db - S.squelchDb) > 0.5) {
            S.squelchDb = s.squelch_db;
            changed = true;
        }
        if (changed && hooks.updateSquelchUi) hooks.updateSquelchUi();
    }
}

export async function reRegisterSession() {
    if (reRegistering || pageUnloading) return;
    reRegistering = true;
    const prevSid = S.sessionId;
    if (prevSid) {
        S.sessionId = null;
        beaconUnregister(prevSid);
    }
    const demodModeSelect = $('demod-mode');
    const spectrumCanvas = $('spectrum-canvas');
    const fftEnableCb = $('fft-enable-checkbox');
    const fftFpsSelect = $('fft-fps-select');
    try {
        const qs = S.currentDeviceId ? `?device_id=${encodeURIComponent(S.currentDeviceId)}` : '';
        const data = await api(`/register${qs}`);
        if (pageUnloading) {
            beaconUnregister(data.session_id);
            return;
        }
        S.sessionId = data.session_id;
        if (hooks.systemSessionChanged) hooks.systemSessionChanged();
        if (data.device_id) S.currentDeviceId = data.device_id;
        if (data.devices) applyDevicesList(data.devices);
        if (data.status) {
            applyStatus(data.status);
            const ui = getUi();
            if (ui && ui.onStatus) ui.onStatus(data.status);
        }
        await updateControl({
            demod_freq: S.demodFreq,
            demod_mode: demodModeSelect ? demodModeSelect.value : 'AM',
            demod_bw: S.demodBw,
            view_center_freq: S.centerFreq,
            zoom: S.zoom,
            canvas_width: spectrumCanvas ? Math.max(64, spectrumCanvas.width || 1024) : 1024,
            fft_enabled: fftEnableCb ? fftEnableCb.checked : true,
            fft_fps: fftFpsSelect ? parseInt(fftFpsSelect.value, 10) || 20 : 20,
            denoise: S.denoiseOn,
            denoise_strength: S.denoiseStrength,
            squelch: S.squelchOn,
            squelch_db: Math.round(S.squelchDb),
        });
        startEventStream();
        startPingTimer();
        if (hooks.syncDecoderStream) hooks.syncDecoderStream();
        if (hooks.startFFTStream) hooks.startFFTStream();
        if (S.audioStreaming) {
            if (hooks.stopAudioMSE) hooks.stopAudioMSE();
            if (hooks.startAudioMSE) hooks.startAudioMSE();
        }
    } catch (e) {
        if (!eventsRetryTimer) {
            eventsRetryTimer = setTimeout(() => {
                eventsRetryTimer = null;
                reRegisterSession();
            }, 2000);
        }
    } finally {
        reRegistering = false;
    }
}

export function stopEventStream() {
    if (eventsRetryTimer) {
        clearTimeout(eventsRetryTimer);
        eventsRetryTimer = null;
    }
    if (eventsSource) {
        try { eventsSource.close(); } catch (e) { /* ignore */ }
        eventsSource = null;
    }
}

export function teardownSession() {
    pageUnloading = true;
    const sid = S.sessionId;
    S.sessionId = null;
    beaconUnregister(sid);
    stopPingTimer();
    flushSavePrefs();
    if (controlTimer !== null) {
        clearTimeout(controlTimer);
        controlTimer = null;
    }
    pendingParams = {};
    stopEventStream();
    if (hooks.stopFFTStream) hooks.stopFFTStream();
    if (hooks.stopDecoderStream) hooks.stopDecoderStream();
    if (hooks.stopAudioMSE) hooks.stopAudioMSE();
}

export function resumeSession() {
    pageUnloading = false;
    if (!S.sessionId && !reRegistering) reRegisterSession();
}

export function startEventStream() {
    if (!S.sessionId || pageUnloading || typeof EventSource === 'undefined') return;
    stopEventStream();
    const es = new EventSource(`/stream/events/${encodeURIComponent(S.sessionId)}`);
    eventsSource = es;

    es.addEventListener('state', (ev) => {
        if (eventsSource !== es) return;
        try {
            const payload = JSON.parse(ev.data);
            if (payload.status) applyStatusUpdate(payload.status);
            if (payload.session) applySessionUpdate(payload.session);
        } catch (e) {
            console.error('Event stream parse error:', e);
        }
    });

    es.addEventListener('reset', () => {
        if (eventsSource !== es) return;
        try { es.close(); } catch (e) { /* ignore */ }
        eventsSource = null;
        reRegisterSession();
    });

    es.onerror = () => {
        if (eventsSource !== es) return;
        const ui = getUi();
        if (ui && ui.onStatus) ui.onStatus(null);
        if (es.readyState === EventSource.CLOSED) {
            eventsSource = null;
            if (!eventsRetryTimer && !pageUnloading) {
                eventsRetryTimer = setTimeout(() => {
                    eventsRetryTimer = null;
                    startEventStream();
                }, 2000);
            }
        }
    };
}

export async function register() {
    pageUnloading = false;
    const saved = readStorageJson(PREFS_KEY, {});
    const qs = saved && saved.deviceId ? `?device_id=${encodeURIComponent(saved.deviceId)}` : '';
    const data = await api(`/register${qs}`);
    if (pageUnloading) {
        beaconUnregister(data.session_id);
        return;
    }
    S.sessionId = data.session_id;
    if (hooks.systemSessionChanged) hooks.systemSessionChanged();
    if (data.device_id) S.currentDeviceId = data.device_id;
    S.hwCenterFreq = data.center_freq;
    S.centerFreq = data.center_freq;
    S.demodFreq = data.demod_freq !== undefined ? data.demod_freq : data.center_freq;
    S.sampleRate = data.sample_rate;
    S.actualSpan = S.sampleRate;
    if (data.devices) applyDevicesList(data.devices);
    if (data.status) applyStatus(data.status);

    if (hooks.applyStickyStep) hooks.applyStickyStep(true);
    restoreDevicePrefs(S.currentDeviceId);
    S.prefsSaveReady = true;
    scheduleSavePrefs();

    if (hooks.updateDisplay) hooks.updateDisplay();
    if (hooks.startFFTStream) hooks.startFFTStream();
    startEventStream();
    startPingTimer();
    if (hooks.syncDecoderStream) hooks.syncDecoderStream();
    if (hooks.resizeCanvas) {
        hooks.resizeCanvas();
        requestAnimationFrame(hooks.resizeCanvas);
    }
    scanHardwareDevices();
}

export function initApiBindings() {
    const hwDeviceSelect = $('hw-device-select');
    const hwScanBtn = $('hw-scan-btn');
    const hwAddBtn = $('hw-add-btn');
    const hwRemoveBtn = $('hw-remove-btn');
    if (hwDeviceSelect) hwDeviceSelect.onchange = () => switchDevice(hwDeviceSelect.value);
    if (hwScanBtn) hwScanBtn.onclick = () => scanHardwareDevices();
    if (hwAddBtn) hwAddBtn.onclick = () => addHardwareDevice();
    if (hwRemoveBtn) hwRemoveBtn.onclick = () => removeHardwareDevice();
}
