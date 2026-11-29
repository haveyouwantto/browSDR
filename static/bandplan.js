/* Band plan data for the ribbon.
 *
 * Frequencies are in Hz.  This is an illustrative international plan, not a
 * regulatory reference: entries are intentionally broad and overlapping
 * allocations (e.g. the 70 cm amateur band and the 433 MHz ISM slot) are kept
 * as separate entries so the narrow one can be drawn on top.
 *
 * The list deliberately goes far beyond the tuning range of the current SDR:
 * 2.4 GHz, 5/6 GHz, 10 GHz, 24 GHz, 47 GHz, 60 GHz and the 122/245 GHz ISM
 * slots are included for future hardware.
 */
const BAND_PLAN = [
    // LF / MF / HF
    { name: '2200m', type: 'amateur', lo: 135_700, hi: 137_800 },
    { name: 'LW broadcast', type: 'broadcast', lo: 148_500, hi: 283_500 },
    { name: '630m', type: 'amateur', lo: 472_000, hi: 479_000 },
    { name: 'MW broadcast', type: 'broadcast', lo: 530_000, hi: 1_710_000 },
    { name: '160m', type: 'amateur', lo: 1_800_000, hi: 2_000_000 },
    { name: '80m', type: 'amateur', lo: 3_500_000, hi: 4_000_000 },
    { name: '60m', type: 'amateur', lo: 5_351_500, hi: 5_366_500 },
    { name: '40m', type: 'amateur', lo: 7_000_000, hi: 7_300_000 },
    { name: '41m broadcast', type: 'broadcast', lo: 7_100_000, hi: 7_600_000 },
    { name: '31m broadcast', type: 'broadcast', lo: 9_400_000, hi: 9_900_000 },
    { name: '30m', type: 'amateur', lo: 10_100_000, hi: 10_150_000 },
    { name: '25m broadcast', type: 'broadcast', lo: 11_600_000, hi: 12_100_000 },
    { name: '22m broadcast', type: 'broadcast', lo: 13_570_000, hi: 13_870_000 },
    { name: '20m', type: 'amateur', lo: 14_000_000, hi: 14_350_000 },
    { name: '19m broadcast', type: 'broadcast', lo: 15_100_000, hi: 15_800_000 },
    { name: '16m broadcast', type: 'broadcast', lo: 17_480_000, hi: 17_900_000 },
    { name: '17m', type: 'amateur', lo: 18_068_000, hi: 18_168_000 },
    { name: '15m', type: 'amateur', lo: 21_000_000, hi: 21_450_000 },
    { name: '13m broadcast', type: 'broadcast', lo: 21_450_000, hi: 21_850_000 },
    { name: '12m', type: 'amateur', lo: 24_890_000, hi: 24_990_000 },
    { name: '11m broadcast', type: 'broadcast', lo: 25_670_000, hi: 26_100_000 },
    { name: 'CB', type: 'CB', lo: 26_965_000, hi: 27_405_000 },
    { name: '10m', type: 'amateur', lo: 28_000_000, hi: 29_700_000 },
    { name: '6m', type: 'amateur', lo: 50_000_000, hi: 54_000_000 },

    // VHF / UHF
    { name: 'FM broadcast', type: 'broadcast', lo: 87_500_000, hi: 108_000_000 },
    { name: 'Airband', type: 'aeronautical', lo: 108_000_000, hi: 137_000_000 },
    { name: '2m', type: 'amateur', lo: 144_000_000, hi: 148_000_000 },
    { name: 'Marine VHF', type: 'marine', lo: 156_000_000, hi: 174_000_000 },
    { name: 'DAB', type: 'broadcast', lo: 174_000_000, hi: 240_000_000 },
    { name: '1.25m', type: 'amateur', lo: 222_000_000, hi: 225_000_000 },
    { name: 'Military air', type: 'military', lo: 225_000_000, hi: 400_000_000 },
    { name: '315 MHz ISM', type: 'ISM', lo: 315_000_000, hi: 316_000_000 },
    { name: '70cm', type: 'amateur', lo: 430_000_000, hi: 440_000_000 },
    { name: '70cm ISM', type: 'ISM', lo: 433_050_000, hi: 434_790_000 },
    { name: 'PMR446', type: 'unlicensed', lo: 446_000_000, hi: 446_200_000 },
    { name: 'TV UHF', type: 'broadcast', lo: 470_000_000, hi: 862_000_000 },
    { name: 'Cellular 800', type: 'cellular', lo: 791_000_000, hi: 862_000_000 },
    { name: '868 MHz ISM', type: 'ISM', lo: 863_000_000, hi: 870_000_000 },
    { name: 'Cellular 900', type: 'cellular', lo: 880_000_000, hi: 960_000_000 },
    { name: '915 ISM', type: 'ISM', lo: 902_000_000, hi: 928_000_000 },

    // L / S / C band
    { name: 'GNSS L2', type: 'navigation', lo: 1_215_000_000, hi: 1_240_000_000 },
    { name: '23cm', type: 'amateur', lo: 1_240_000_000, hi: 1_300_000_000 },
    { name: 'Radio astronomy', type: 'scientific', lo: 1_400_000_000, hi: 1_427_000_000 },
    { name: 'Satellite L-band', type: 'satellite', lo: 1_525_000_000, hi: 1_610_000_000 },
    { name: 'GNSS L1', type: 'navigation', lo: 1_563_000_000, hi: 1_587_000_000 },
    { name: 'Cellular 1800', type: 'cellular', lo: 1_710_000_000, hi: 1_880_000_000 },
    { name: 'Cellular 1900', type: 'cellular', lo: 1_850_000_000, hi: 1_990_000_000 },
    { name: 'Cellular 2100', type: 'cellular', lo: 1_920_000_000, hi: 2_170_000_000 },
    { name: 'Satellite S-band', type: 'satellite', lo: 2_000_000_000, hi: 2_300_000_000 },
    { name: '13cm', type: 'amateur', lo: 2_300_000_000, hi: 2_450_000_000 },
    { name: '2.4 GHz ISM', type: 'ISM', lo: 2_400_000_000, hi: 2_483_500_000 },
    { name: 'Cellular 2600', type: 'cellular', lo: 2_500_000_000, hi: 2_690_000_000 },
    { name: 'S-band radar', type: 'radar', lo: 2_700_000_000, hi: 3_500_000_000 },
    { name: 'C-Band 5G', type: 'cellular', lo: 3_300_000_000, hi: 3_800_000_000 },
    { name: 'Satellite C-band', type: 'satellite', lo: 3_700_000_000, hi: 4_200_000_000 },

    // SHF
    { name: '5 GHz WiFi', type: 'WiFi', lo: 5_150_000_000, hi: 5_850_000_000 },
    { name: '5.8 GHz ISM', type: 'ISM', lo: 5_725_000_000, hi: 5_875_000_000 },
    { name: '6 GHz WiFi', type: 'WiFi', lo: 5_925_000_000, hi: 7_125_000_000 },
    { name: 'X-band radar', type: 'radar', lo: 8_500_000_000, hi: 10_680_000_000 },
    { name: '10 GHz', type: 'amateur', lo: 10_000_000_000, hi: 10_500_000_000 },
    { name: 'Satellite Ku-band', type: 'satellite', lo: 10_700_000_000, hi: 12_750_000_000 },
    { name: 'Satellite Ka-band', type: 'satellite', lo: 17_300_000_000, hi: 20_200_000_000 },
    { name: 'Water vapour', type: 'scientific', lo: 22_000_000_000, hi: 22_300_000_000 },
    { name: '24 GHz ISM', type: 'ISM', lo: 24_000_000_000, hi: 24_250_000_000 },
    { name: '5G mmWave 28 GHz', type: 'cellular', lo: 27_500_000_000, hi: 28_350_000_000 },
    { name: '5G mmWave 39 GHz', type: 'cellular', lo: 37_000_000_000, hi: 40_000_000_000 },
    { name: 'Satellite V-band', type: 'satellite', lo: 37_500_000_000, hi: 42_500_000_000 },
    { name: '47 GHz', type: 'amateur', lo: 47_000_000_000, hi: 47_200_000_000 },
    { name: '60 GHz ISM', type: 'ISM', lo: 57_000_000_000, hi: 71_000_000_000 },
    { name: '76 GHz radar', type: 'radar', lo: 76_000_000_000, hi: 81_000_000_000 },

    // EHF
    { name: '122 GHz ISM', type: 'ISM', lo: 122_000_000_000, hi: 123_000_000_000 },
    { name: '245 GHz ISM', type: 'ISM', lo: 244_000_000_000, hi: 246_000_000_000 }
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
    fixed: '#94a3b8',
    other: '#64748b'
};

//: stable legend order (only types present in the current view are shown)
const BAND_TYPE_ORDER = [
    'broadcast', 'amateur', 'aeronautical', 'marine', 'ISM', 'cellular',
    'WiFi', 'satellite', 'navigation', 'radar', 'military', 'scientific',
    'unlicensed', 'CB', 'fixed', 'other'
];
