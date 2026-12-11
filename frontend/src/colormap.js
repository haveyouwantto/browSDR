// Perceptual Oklab waterfall colour lookup table (256 RGB entries).

function linearToSrgb(c) {
    const x = c < 0 ? 0 : (c > 1 ? 1 : c);
    return x <= 0.0031308 ? 12.92 * x : 1.055 * Math.pow(x, 1.0 / 2.4) - 0.055;
}

function oklabToRgb(L, a, b) {
    const l = Math.pow(L + 0.3963377774 * a + 0.2158037573 * b, 3);
    const m = Math.pow(L - 0.1055613458 * a - 0.0638541728 * b, 3);
    const s = Math.pow(L - 0.0894841775 * a - 1.2914855480 * b, 3);
    const rl = +4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s;
    const gl = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s;
    const bl = -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s;
    return [
        Math.round(linearToSrgb(rl) * 255),
        Math.round(linearToSrgb(gl) * 255),
        Math.round(linearToSrgb(bl) * 255),
    ];
}

function buildWaterfallLut() {
    const cPts = [[0.00, 0.009], [0.24, 0.078], [0.50, 0.115], [0.70, 0.108], [0.85, 0.116], [1.00, 0.017]];
    const hPts = [[0.00, 264.0], [0.24, 257.0], [0.50, 248.0], [0.70, 178.0], [0.85, 84.0], [1.00, 85.0]];
    const evalPts = (pts, u) => {
        for (let i = 1; i < pts.length; i++) {
            const [u0, v0] = pts[i - 1];
            const [u1, v1] = pts[i];
            if (u <= u1) {
                const s = (u - u0) / (u1 - u0);
                return v0 + (v1 - v0) * (s * s * (3.0 - 2.0 * s));
            }
        }
        return pts[pts.length - 1][1];
    };

    const nFine = 2048;
    const pts = new Array(nFine);
    const arc = new Float64Array(nFine);
    for (let i = 0; i < nFine; i++) {
        const u = i / (nFine - 1);
        const L = 0.177 + 0.798 * u;
        const C = evalPts(cPts, u);
        const h = evalPts(hPts, u) * (Math.PI / 180.0);
        pts[i] = [L, C * Math.cos(h), C * Math.sin(h)];
        if (i > 0) {
            const p0 = pts[i - 1];
            const p1 = pts[i];
            const dL = p1[0] - p0[0];
            const da = p1[1] - p0[1];
            const db = p1[2] - p0[2];
            arc[i] = arc[i - 1] + Math.sqrt(dL * dL + da * da + db * db);
        }
    }

    const totalArc = arc[nFine - 1];
    const lut = new Uint8Array(256 * 3);
    let j = 0;
    for (let idx = 0; idx < 256; idx++) {
        const target = (idx / 255.0) * totalArc;
        while (j + 1 < nFine && arc[j + 1] < target) j++;
        let lab;
        if (j + 1 < nFine) {
            const frac = (target - arc[j]) / Math.max(1e-12, arc[j + 1] - arc[j]);
            lab = [
                pts[j][0] + (pts[j + 1][0] - pts[j][0]) * frac,
                pts[j][1] + (pts[j + 1][1] - pts[j][1]) * frac,
                pts[j][2] + (pts[j + 1][2] - pts[j][2]) * frac,
            ];
        } else {
            lab = pts[nFine - 1];
        }
        const [r, g, b] = oklabToRgb(lab[0], lab[1], lab[2]);
        lut[idx * 3] = r;
        lut[idx * 3 + 1] = g;
        lut[idx * 3 + 2] = b;
    }
    return lut;
}

export const hotLut = buildWaterfallLut();

export function getHotColor(v) {
    const i = Math.max(0, Math.min(255, v | 0)) * 3;
    return [hotLut[i], hotLut[i + 1], hotLut[i + 2]];
}
