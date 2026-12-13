export const CANVAS_FONT_MONO = '"JetBrains Mono", "Cascadia Mono", "Consolas", "Roboto Mono", ui-monospace, monospace';

export const MODES = ['AM', 'SAM', 'SAM-U', 'SAM-L', 'SAM-B', 'DSB', 'USB', 'LSB', 'CW', 'NFM', 'WFM', 'RAW', 'PSK31', 'RTTY', 'NAVTEX', 'WWV', 'DRM', 'BLE', 'WIFI'];

export const MODE_GROUPS = {
    AM: ['AM', 'SAM', 'SAM-U', 'SAM-L', 'SAM-B'],
    SSB: ['USB', 'LSB', 'DSB'],
};

export const ADV_DECODERS = [
    {
        mode: 'PSK31',
        name: 'PSK31',
        desc: 'Narrowband HF keyboard chat (G3PLX Varicode)',
    },
    {
        mode: 'RTTY',
        name: 'RTTY',
        desc: 'Classic FSK radioteletype (ITA2 Baudot)',
    },
    {
        mode: 'NAVTEX',
        name: 'NAVTEX',
        desc: 'Maritime safety / SITOR-B FEC (170 / 200 Hz)',
    },
    {
        mode: 'WWV',
        name: 'WWV',
        desc: 'NIST WWV / WWVH time code (progressive UTC reveal)',
    },
    {
        mode: 'DRM',
        name: 'DRM',
        desc: 'Digital Radio Mondiale (MF/HF broadcast)',
    },
    {
        mode: 'BLE',
        name: 'BLE',
        desc: 'Bluetooth LE advertisements (data only, 2.4 GHz)',
    },
    {
        mode: 'WIFI',
        name: 'Wi-Fi',
        desc: 'Wi-Fi beacons: SSID, BSSID, security (data only)',
    },
];

export const ADV_MODES = ADV_DECODERS.map(d => d.mode);
export const FAB_MODES = ['AM', 'SSB', 'CW', 'NFM', 'WFM', 'RAW', 'ADV'];

export const bwPresets = {
    'AM': [3000, 6000, 9000, 12000],
    'SAM': [3000, 6000, 9000, 12000],
    'SAM-U': [2400, 3000, 4500, 6000],
    'SAM-L': [2400, 3000, 4500, 6000],
    'SAM-B': [3000, 6000, 9000, 12000],
    'DSB': [3000, 5000, 6000, 9000],
    'USB': [1800, 2400, 2700, 3000, 3200],
    'LSB': [1800, 2400, 2700, 3000, 3200],
    'CW': [250, 500, 1000],
    'NFM': [12500, 15000, 25000],
    'WFM': [180000, 200000, 250000],
    'RAW': [24000, 48000, 96000, 192000, 384000],
    'PSK31': [250, 500, 1000],
    'RTTY': [500, 1000, 2400],
    'NAVTEX': [500, 1000, 2400],
    'WWV': [3000, 6000, 9000],
    'DRM': [4500, 5000, 9000, 10000, 18000, 20000],
    'BLE': [2000000],
    'WIFI': [5000000],
};

//: bandwidth a mode starts with, the first time it is selected (its own remembered
//: width wins afterwards).  Every mode of ``bwPresets`` needs an entry here.
export const bwDefaults = {
    'AM': 9000,
    'SAM': 9000,
    'SAM-U': 4500,
    'SAM-L': 4500,
    'SAM-B': 9000,
    'DSB': 6000,
    'USB': 2700,
    'LSB': 2700,
    'CW': 500,
    'NFM': 15000,
    'WFM': 200000,
    'RAW': 48000,
    'PSK31': 500,
    'RTTY': 1000,
    'NAVTEX': 1000,
    'WWV': 6000,
    'DRM': 10000,
    'BLE': 2000000,
    'WIFI': 5000000,
};

export const PREFS_KEY = 'browSDR.prefs';
export const DEV_PREFS_KEY = 'browSDR.devPrefs';
export const STICKY_KEY = 'browSDR.stickyTuning';
export const TUNE_STEP_KEY = 'browSDR.tuneStep';
export const BAND_AUTO_MODE_KEY = 'browSDR.bandAutoMode';

export const MAX_FFT_INPUT = 1 << 21;
export const TARGET_HZ_PER_BIN = 5;

let initialBandAutoMode = true;
try { initialBandAutoMode = localStorage.getItem(BAND_AUTO_MODE_KEY) !== '0'; } catch (e) { /* ignore */ }

let initialSticky = true;
try { initialSticky = localStorage.getItem(STICKY_KEY) !== '0'; } catch (e) { /* ignore */ }

let initialTuneStep = 1000;
try {
    const saved = parseInt(localStorage.getItem(TUNE_STEP_KEY), 10);
    if (Number.isFinite(saved) && saved > 0) initialTuneStep = saved;
} catch (e) { /* ignore */ }

export const S = {
    sessionId: null,
    locked: false,
    centerFreq: 100000000,
    demodFreq: 100000000,
    hwCenterFreq: 100000000,
    sampleRate: 2048000,
    zoom: 1,
    actualSpan: 2048000,
    demodBw: 6000,
    fftMin: -110,
    fftMax: -20,
    fftEnabled: true,
    lastFFT: null,
    autoRangeDone: false,
    firstFFTTime: null,
    status: null,
    gainRange: { min: 0, max: 42, step: 0.1, value: 21, auto: true },
    currentDeviceId: null,
    devicesList: [],
    hwFreqRange: null,
    bandAutoMode: initialBandAutoMode,
    stickyTuning: initialSticky,
    tuneStep: initialTuneStep,
    gestureGuardUntil: 0,
    ppmTouchTs: 0,
    prefsSaveReady: false,
    prefsSaveTimer: null,
    audioStreaming: false,
    activeAudioRaw: false,
    pcmStreamRate: 48000,
    denoiseOn: false,
    denoiseStrength: 1.0,
    denoiseTouchTs: 0,
    squelchOn: false,
    squelchDb: -70,
    squelchTouchTs: 0,
    fabOpen: false,
    bookmarkHits: [],
};

/**
 * Clamp a frequency to the nearest usable band reported by the device.
 * Devices like the MT7921 report disjoint ranges (e.g. 2.19-2.61 GHz and
 * 4.5-6.2 GHz); collapsing them into one min/max hull would make the dead
 * zone between them look tunable.
 */
export function clampToHwBand(freq) {
    const r = S.hwFreqRange;
    if (!r) return freq;
    const f = Number(freq);
    if (!isFinite(f)) return freq;
    const bands = r.bands && r.bands.length ? r.bands : [{ minimum: r.minimum, maximum: r.maximum }];
    for (const b of bands) {
        if (f >= b.minimum && f <= b.maximum) return f;   // already inside
    }
    // outside every band: snap to the edge of the closest one
    let best = bands[0], bestD = Infinity;
    for (const b of bands) {
        const d = f < b.minimum ? b.minimum - f : f - b.maximum;
        if (d < bestD) { bestD = d; best = b; }
    }
    return f < best.minimum ? best.minimum : best.maximum;
}
