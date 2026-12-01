/* Band plan for the ribbon above the frequency scale.
 *
 * Frequencies are in Hz.  This is a practical, international overview and not
 * a regulatory reference: where ITU regions differ the widest common range is
 * used and the entry carries a `note`.
 *
 * Entry fields
 *   name  full name (tooltip)            short  label for narrow bars
 *   type  allocation type (colour)       lo/hi  edges in Hz
 *   mode  optional suggested demod mode  bw     suggested filter bandwidth
 *   note  optional remark shown in the tooltip
 *
 * Overlapping allocations are legal: the ribbon packs them into lanes
 * (layoutBandLanes) instead of drawing them on top of each other.
 */
const BAND_PLAN = [
    // ---- LF / MF
    { name: '2200 m amateur', short: '2200m', type: 'amateur', lo: 135_700, hi: 137_800, mode: 'CW', bw: 500 },
    { name: 'Long-wave broadcast', short: 'LW', type: 'broadcast', lo: 148_500, hi: 283_500, mode: 'AM', bw: 6000, note: 'ITU region 1' },
    { name: '630 m amateur', short: '630m', type: 'amateur', lo: 472_000, hi: 479_000, mode: 'CW', bw: 500 },
    { name: 'Marine distress 500 kHz', short: '500k', type: 'marine', lo: 495_000, hi: 505_000, mode: 'CW', bw: 500 },
    { name: 'Medium-wave broadcast', short: 'MW', type: 'broadcast', lo: 526_500, hi: 1_606_500, mode: 'AM', bw: 9000, note: '531-1602 kHz in region 1, 530-1700 kHz in region 2' },
    { name: 'MW expanded band', short: 'MW+', type: 'broadcast', lo: 1_606_500, hi: 1_705_000, mode: 'AM', bw: 9000, note: 'region 2' },
    { name: '160 m amateur', short: '160m', type: 'amateur', lo: 1_810_000, hi: 2_000_000, mode: 'LSB', bw: 2700 },
    { name: 'Marine MF distress 2182 kHz', short: '2182', type: 'marine', lo: 2_173_500, hi: 2_190_500, mode: 'USB', bw: 2700 },

    // ---- HF broadcast and utility
    { name: '120 m broadcast', short: '120m', type: 'broadcast', lo: 2_300_000, hi: 2_495_000, mode: 'AM', bw: 9000 },
    { name: 'WWV / time signal 2.5 MHz', short: 'WWV', type: 'time', lo: 2_495_000, hi: 2_505_000, mode: 'AM', bw: 3000 },
    { name: '90 m broadcast', short: '90m', type: 'broadcast', lo: 3_200_000, hi: 3_400_000, mode: 'AM', bw: 9000 },
    { name: '80 m amateur', short: '80m', type: 'amateur', lo: 3_500_000, hi: 3_800_000, mode: 'LSB', bw: 2700, note: '3.5-4.0 MHz in region 2' },
    { name: '75 m broadcast', short: '75m', type: 'broadcast', lo: 3_900_000, hi: 4_000_000, mode: 'AM', bw: 9000 },
    { name: '60 m broadcast', short: '60m BC', type: 'broadcast', lo: 4_750_000, hi: 5_060_000, mode: 'AM', bw: 9000 },
    { name: 'WWV / time signal 5 MHz', short: 'WWV', type: 'time', lo: 4_995_000, hi: 5_005_000, mode: 'AM', bw: 3000 },
    { name: '60 m amateur', short: '60m', type: 'amateur', lo: 5_351_500, hi: 5_366_500, mode: 'USB', bw: 2700 },
    { name: '49 m broadcast', short: '49m', type: 'broadcast', lo: 5_900_000, hi: 6_200_000, mode: 'AM', bw: 9000 },
    { name: '40 m amateur', short: '40m', type: 'amateur', lo: 7_000_000, hi: 7_200_000, mode: 'LSB', bw: 2700, note: '7.0-7.3 MHz in regions 2 and 3' },
    { name: '41 m broadcast', short: '41m', type: 'broadcast', lo: 7_200_000, hi: 7_450_000, mode: 'AM', bw: 9000 },
    { name: '31 m broadcast', short: '31m', type: 'broadcast', lo: 9_400_000, hi: 9_900_000, mode: 'AM', bw: 9000 },
    { name: 'WWV / time signal 10 MHz', short: 'WWV', type: 'time', lo: 9_995_000, hi: 10_005_000, mode: 'AM', bw: 3000 },
    { name: '30 m amateur', short: '30m', type: 'amateur', lo: 10_100_000, hi: 10_150_000, mode: 'CW', bw: 500, note: 'CW and digital modes only' },
    { name: '25 m broadcast', short: '25m', type: 'broadcast', lo: 11_600_000, hi: 12_100_000, mode: 'AM', bw: 9000 },
    { name: '22 m broadcast', short: '22m', type: 'broadcast', lo: 13_570_000, hi: 13_870_000, mode: 'AM', bw: 9000 },
    { name: '20 m amateur', short: '20m', type: 'amateur', lo: 14_000_000, hi: 14_350_000, mode: 'USB', bw: 2700 },
    { name: 'WWV / time signal 15 MHz', short: 'WWV', type: 'time', lo: 14_995_000, hi: 15_005_000, mode: 'AM', bw: 3000 },
    { name: '19 m broadcast', short: '19m', type: 'broadcast', lo: 15_100_000, hi: 15_800_000, mode: 'AM', bw: 9000 },
    { name: '16 m broadcast', short: '16m', type: 'broadcast', lo: 17_480_000, hi: 17_900_000, mode: 'AM', bw: 9000 },
    { name: '17 m amateur', short: '17m', type: 'amateur', lo: 18_068_000, hi: 18_168_000, mode: 'USB', bw: 2700 },
    { name: '15 m broadcast', short: '15m BC', type: 'broadcast', lo: 18_900_000, hi: 19_020_000, mode: 'AM', bw: 9000 },
    { name: 'WWV / time signal 20 MHz', short: 'WWV', type: 'time', lo: 19_995_000, hi: 20_005_000, mode: 'AM', bw: 3000 },
    { name: '15 m amateur', short: '15m', type: 'amateur', lo: 21_000_000, hi: 21_450_000, mode: 'USB', bw: 2700 },
    { name: '13 m broadcast', short: '13m', type: 'broadcast', lo: 21_450_000, hi: 21_850_000, mode: 'AM', bw: 9000 },
    { name: '12 m amateur', short: '12m', type: 'amateur', lo: 24_890_000, hi: 24_990_000, mode: 'USB', bw: 2700 },
    { name: '11 m broadcast', short: '11m', type: 'broadcast', lo: 25_670_000, hi: 26_100_000, mode: 'AM', bw: 9000 },
    { name: 'CB radio (11 m)', short: 'CB', type: 'CB', lo: 26_965_000, hi: 27_405_000, mode: 'AM', bw: 9000, note: 'AM/FM/SSB, 40 channels' },
    { name: '10 m amateur', short: '10m', type: 'amateur', lo: 28_000_000, hi: 29_700_000, mode: 'USB', bw: 2700 },

    // ---- VHF
    { name: '6 m amateur', short: '6m', type: 'amateur', lo: 50_000_000, hi: 54_000_000, mode: 'USB', bw: 2700, note: '50-52 MHz in region 1' },
    { name: '4 m amateur', short: '4m', type: 'amateur', lo: 70_000_000, hi: 70_500_000, mode: 'NFM', bw: 12500, note: 'UK and some of region 1' },
    { name: 'FM broadcast', short: 'FM', type: 'broadcast', lo: 87_500_000, hi: 108_000_000, mode: 'WFM', bw: 180000 },
    { name: 'Aeronautical navigation (VOR/ILS)', short: 'VOR/ILS', type: 'navigation', lo: 108_000_000, hi: 117_975_000, mode: 'AM', bw: 6000 },
    { name: 'Airband voice', short: 'Airband', type: 'aeronautical', lo: 118_000_000, hi: 137_000_000, mode: 'AM', bw: 9000, note: '121.5 MHz emergency, 8.33/25 kHz channels' },
    { name: 'Weather satellites (APT / LRPT)', short: 'WX sat', type: 'satellite', lo: 137_000_000, hi: 138_000_000, mode: 'NFM', bw: 25000 },
    { name: '2 m amateur', short: '2m', type: 'amateur', lo: 144_000_000, hi: 148_000_000, mode: 'NFM', bw: 12500, note: '144-146 MHz in region 1' },
    { name: 'Marine VHF', short: 'Marine', type: 'marine', lo: 156_000_000, hi: 162_025_000, mode: 'NFM', bw: 12500, note: 'channel 16 = 156.800 MHz' },
    { name: 'VHF land mobile / public safety', short: 'Land mobile', type: 'fixed', lo: 162_025_000, hi: 174_000_000, mode: 'NFM', bw: 12500 },
    { name: 'NOAA weather radio', short: 'NOAA WX', type: 'weather', lo: 162_400_000, hi: 162_550_000, mode: 'NFM', bw: 12500, note: 'region 2' },
    { name: 'VHF TV band III / DAB', short: 'DAB', type: 'broadcast', lo: 174_000_000, hi: 240_000_000, note: 'digital - not demodulated here' },
    { name: '1.25 m amateur', short: '1.25m', type: 'amateur', lo: 222_000_000, hi: 225_000_000, mode: 'NFM', bw: 12500, note: 'region 2' },
    { name: 'Military air (UHF)', short: 'Mil air', type: 'military', lo: 225_000_000, hi: 400_000_000, mode: 'AM', bw: 9000 },
    { name: 'Satellite UHF (military / amateur)', short: 'Sat UHF', type: 'satellite', lo: 240_000_000, hi: 270_000_000, mode: 'NFM', bw: 25000 },
    { name: '315 MHz ISM', short: '315', type: 'ISM', lo: 314_000_000, hi: 316_000_000, mode: 'NFM', bw: 25000, note: 'remotes, region 2' },
    { name: 'TETRA / professional mobile', short: 'TETRA', type: 'fixed', lo: 380_000_000, hi: 400_000_000, note: 'digital' },

    // ---- UHF
    { name: '70 cm amateur', short: '70cm', type: 'amateur', lo: 430_000_000, hi: 440_000_000, mode: 'NFM', bw: 12500, note: '430-440 MHz in region 1' },
    { name: '433 MHz ISM / LPD', short: '433 ISM', type: 'ISM', lo: 433_050_000, hi: 434_790_000, mode: 'NFM', bw: 25000 },
    { name: 'PMR446', short: 'PMR446', type: 'unlicensed', lo: 446_000_000, hi: 446_200_000, mode: 'NFM', bw: 12500 },
    { name: 'FRS / GMRS', short: 'FRS', type: 'unlicensed', lo: 462_550_000, hi: 467_725_000, mode: 'NFM', bw: 12500, note: 'region 2' },
    { name: 'UHF TV (DVB-T)', short: 'TV UHF', type: 'broadcast', lo: 470_000_000, hi: 694_000_000, note: 'digital - not demodulated here' },
    { name: 'Cellular 700 (LTE)', short: 'LTE 700', type: 'cellular', lo: 694_000_000, hi: 790_000_000 },
    { name: 'Cellular 800 (LTE)', short: 'LTE 800', type: 'cellular', lo: 791_000_000, hi: 862_000_000 },
    { name: '868 MHz ISM / SRD', short: '868', type: 'ISM', lo: 863_000_000, hi: 870_000_000, mode: 'NFM', bw: 25000, note: 'region 1' },
    { name: 'GSM 900 / LTE 900', short: 'GSM 900', type: 'cellular', lo: 880_000_000, hi: 960_000_000 },
    { name: '915 MHz ISM', short: '915', type: 'ISM', lo: 902_000_000, hi: 928_000_000, note: 'region 2' },
    { name: 'ADS-B / Mode S (1090 MHz)', short: 'ADS-B', type: 'aeronautical', lo: 1_089_000_000, hi: 1_091_000_000, note: 'digital' },

    // ---- L / S / C band
    { name: 'GNSS L5 / E5', short: 'L5', type: 'navigation', lo: 1_164_000_000, hi: 1_215_000_000 },
    { name: 'GNSS L2 / E6', short: 'L2', type: 'navigation', lo: 1_215_000_000, hi: 1_300_000_000 },
    { name: '23 cm amateur', short: '23cm', type: 'amateur', lo: 1_240_000_000, hi: 1_300_000_000, mode: 'NFM', bw: 25000 },
    { name: 'Radio astronomy (H line 1420.4 MHz)', short: 'HI line', type: 'scientific', lo: 1_400_000_000, hi: 1_427_000_000 },
    { name: 'Satellite L-band', short: 'Sat L', type: 'satellite', lo: 1_525_000_000, hi: 1_559_000_000 },
    { name: 'GNSS L1 / E1 / GLONASS', short: 'GNSS L1', type: 'navigation', lo: 1_559_000_000, hi: 1_610_000_000 },
    { name: 'Iridium', short: 'Iridium', type: 'satellite', lo: 1_616_000_000, hi: 1_626_500_000 },
    { name: 'Cellular 1800 (GSM / LTE)', short: 'LTE 1800', type: 'cellular', lo: 1_710_000_000, hi: 1_880_000_000 },
    { name: 'DECT', short: 'DECT', type: 'unlicensed', lo: 1_880_000_000, hi: 1_900_000_000, note: 'region 1' },
    { name: 'Cellular 1900 (PCS)', short: 'PCS', type: 'cellular', lo: 1_850_000_000, hi: 1_990_000_000, note: 'region 2' },
    { name: 'Cellular 2100 (UMTS / LTE)', short: 'LTE 2100', type: 'cellular', lo: 1_920_000_000, hi: 2_170_000_000 },
    { name: 'Satellite S-band', short: 'Sat S', type: 'satellite', lo: 2_170_000_000, hi: 2_300_000_000 },
    { name: '13 cm amateur', short: '13cm', type: 'amateur', lo: 2_300_000_000, hi: 2_450_000_000 },
    { name: '2.4 GHz ISM (WiFi / Bluetooth)', short: '2.4G ISM', type: 'ISM', lo: 2_400_000_000, hi: 2_483_500_000 },
    { name: 'Cellular 2600 (LTE)', short: 'LTE 2600', type: 'cellular', lo: 2_500_000_000, hi: 2_690_000_000 },
    { name: 'S-band radar', short: 'S radar', type: 'radar', lo: 2_700_000_000, hi: 3_400_000_000 },
    { name: '5G C-band', short: '5G', type: 'cellular', lo: 3_400_000_000, hi: 3_800_000_000 },
    { name: 'Satellite C-band', short: 'Sat C', type: 'satellite', lo: 3_700_000_000, hi: 4_200_000_000 },

    // ---- SHF / EHF
    { name: '5 GHz WiFi', short: '5G WiFi', type: 'WiFi', lo: 5_150_000_000, hi: 5_850_000_000 },
    { name: '5.8 GHz ISM', short: '5.8G ISM', type: 'ISM', lo: 5_725_000_000, hi: 5_875_000_000 },
    { name: '6 GHz WiFi', short: '6G WiFi', type: 'WiFi', lo: 5_925_000_000, hi: 7_125_000_000 },
    { name: 'X-band radar', short: 'X radar', type: 'radar', lo: 8_500_000_000, hi: 10_680_000_000 },
    { name: '3 cm amateur', short: '3cm', type: 'amateur', lo: 10_000_000_000, hi: 10_500_000_000 },
    { name: 'Satellite Ku-band', short: 'Sat Ku', type: 'satellite', lo: 10_700_000_000, hi: 12_750_000_000 },
    { name: 'Satellite Ka-band', short: 'Sat Ka', type: 'satellite', lo: 17_300_000_000, hi: 20_200_000_000 },
    { name: 'Water vapour line', short: 'H2O', type: 'scientific', lo: 22_000_000_000, hi: 22_300_000_000 },
    { name: '24 GHz ISM', short: '24G ISM', type: 'ISM', lo: 24_000_000_000, hi: 24_250_000_000 },
    { name: '5G mmWave 28 GHz', short: '5G 28G', type: 'cellular', lo: 27_500_000_000, hi: 28_350_000_000 },
    { name: '5G mmWave 39 GHz', short: '5G 39G', type: 'cellular', lo: 37_000_000_000, hi: 40_000_000_000 },
    { name: 'Satellite V-band', short: 'Sat V', type: 'satellite', lo: 40_000_000_000, hi: 42_500_000_000 },
    { name: '47 GHz amateur', short: '47G', type: 'amateur', lo: 47_000_000_000, hi: 47_200_000_000 },
    { name: '60 GHz ISM', short: '60G ISM', type: 'ISM', lo: 57_000_000_000, hi: 71_000_000_000 },
    { name: '76 GHz automotive radar', short: '76G radar', type: 'radar', lo: 76_000_000_000, hi: 81_000_000_000 },
    { name: '122 GHz ISM', short: '122G', type: 'ISM', lo: 122_000_000_000, hi: 123_000_000_000 },
    { name: '245 GHz ISM', short: '245G', type: 'ISM', lo: 244_000_000_000, hi: 246_000_000_000 }
];

//: ribbon / legend colours by allocation type
const BAND_TYPE_COLORS = {
    broadcast: '#f59e0b',
    amateur: '#38bdf8',
    aeronautical: '#a78bfa',
    marine: '#22d3ee',
    ISM: '#f472b6',
    cellular: '#34d399',
    WiFi: '#60a5fa',
    satellite: '#c084fc',
    navigation: '#facc15',
    radar: '#f87171',
    military: '#ef4444',
    scientific: '#2dd4bf',
    unlicensed: '#e879f9',
    CB: '#fb923c',
    weather: '#4ade80',
    time: '#fde047',
    fixed: '#94a3b8',
    other: '#64748b'
};

//: stable legend order (only types present in the current view are shown)
const BAND_TYPE_ORDER = [
    'broadcast', 'amateur', 'aeronautical', 'navigation', 'marine', 'weather',
    'time', 'CB', 'unlicensed', 'ISM', 'cellular', 'WiFi', 'satellite',
    'radar', 'military', 'scientific', 'fixed', 'other'
];

/* ------------------------------------------------------------------ helpers
 * Pure functions (no DOM): they are unit tested in tests/test_bandplan.js.
 */

/** Every allocation containing ``freq``, most specific (narrowest) first. */
function bandsAt(freq, plan) {
    const list = plan || BAND_PLAN;
    return list
        .filter(b => freq >= b.lo && freq <= b.hi)
        .sort((a, b) => (a.hi - a.lo) - (b.hi - b.lo));
}

/**
 * Pack the allocations visible in [start, end] into ``maxLanes`` lanes.
 *
 * Interval partitioning on pixel positions: sorted by start (wider first on
 * ties), each bar goes into the first lane that is free at its left edge.
 * Bars narrower than ``minPx`` are skipped; anything that does not fit in
 * ``maxLanes`` is left out (still reachable through the tooltip).
 *
 * Returns [{band, x1, x2, lane, clippedL, clippedR}] with x in 0..widthPx.
 */
function layoutBandLanes(start, end, widthPx, maxLanes, plan, minPx) {
    const list = plan || BAND_PLAN;
    const span = end - start;
    if (!(span > 0) || !(widthPx > 0)) return [];
    const px = widthPx / span;
    const min = minPx === undefined ? 1.5 : minPx;
    const items = [];
    for (const band of list) {
        if (band.hi < start || band.lo > end) continue;
        const x1 = (Math.max(band.lo, start) - start) * px;
        const x2 = (Math.min(band.hi, end) - start) * px;
        if (x2 - x1 < min) continue;
        items.push({ band, x1, x2, lane: -1,
                     clippedL: band.lo < start, clippedR: band.hi > end });
    }
    items.sort((a, b) => a.x1 - b.x1 || (b.x2 - b.x1) - (a.x2 - a.x1));
    const laneEnd = new Array(maxLanes).fill(-Infinity);
    const placed = [];
    for (const it of items) {
        for (let l = 0; l < maxLanes; l++) {
            if (laneEnd[l] <= it.x1 + 0.5) {
                it.lane = l;
                laneEnd[l] = it.x2 + 1;          // 1 px gap between neighbours
                placed.push(it);
                break;
            }
        }
    }
    return placed;
}

/** Longest of [full name, short name] that fits in ``maxPx`` (or ''). */
function fitBandLabel(band, maxPx, measure) {
    const options = [band.name, band.short].filter(Boolean);
    for (const text of options) {
        if (measure(text) <= maxPx) return text;
    }
    return '';
}

/** Format a frequency compactly (GHz / MHz / kHz / Hz). */
function formatBandFreq(hz) {
    if (hz >= 1e9) {
        return (hz / 1e9).toFixed(hz >= 1e10 ? 1 : 3).replace(/\.?0+$/, '') + ' GHz';
    }
    if (hz >= 1e6) return (hz / 1e6).toFixed(3).replace(/\.?0+$/, '') + ' MHz';
    if (hz >= 1e3) return (hz / 1e3).toFixed(1).replace(/\.?0+$/, '') + ' kHz';
    return Math.round(hz) + ' Hz';
}

/** Format a frequency range compactly, sharing the unit when lo and hi match. */
function formatBandRange(lo, hi) {
    const a = formatBandFreq(lo);
    const b = formatBandFreq(hi);
    const ua = a.split(' ');
    const ub = b.split(' ');
    if (ua.length === 2 && ub.length === 2 && ua[1] === ub[1]) {
        return `${ua[0]}–${ub[0]} ${ub[1]}`;
    }
    return `${a} – ${b}`;
}

if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
        BAND_PLAN, BAND_TYPE_COLORS, BAND_TYPE_ORDER, bandsAt,
        layoutBandLanes, fitBandLabel, formatBandFreq, formatBandRange
    };
}
