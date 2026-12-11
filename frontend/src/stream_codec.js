// HDLC-like framing parser and delta-coded spectrum dB decoder for binary streams.

export class PacketParser {
    constructor(onPacket) {
        this.onPacket = onPacket;
        this.buffer = new Uint8Array(1024 * 256);
        this.ptr = 0;
        this.inEscape = false;
    }

    push(chunk) {
        for (let i = 0; i < chunk.length; i++) {
            const b = chunk[i];

            if (b === 0x7E) {
                if (this.ptr > 0) this.onPacket(this.buffer.slice(0, this.ptr));
                this.ptr = 0;
                this.inEscape = false;
                continue;
            }
            if (b === 0x7D) {
                this.inEscape = true;
                continue;
            }
            const val = this.inEscape ? (b ^ 0x20) : b;
            this.inEscape = false;
            if (this.ptr < this.buffer.length) {
                this.buffer[this.ptr++] = val;
            } else {
                this.ptr = 0;
                this.inEscape = false;
            }
        }
    }
}

export function decodeSpectrumDb(binData, outBuf) {
    if (!binData || binData.length < 2) return 0;
    const view = new DataView(binData.buffer, binData.byteOffset, binData.byteLength);
    const maxBins = outBuf.length;

    let prev = view.getInt16(0, false);
    outBuf[0] = prev / 10.0;
    let count = 1;
    let offset = 2;

    while (offset < binData.length && count < maxBins) {
        const b = binData[offset++];
        let delta;
        if (b < 128) {
            delta = (b >= 64) ? b - 128 : b;
        } else {
            if (offset >= binData.length) break;
            delta = ((b & 0x7F) << 8) | binData[offset++];
            if (delta >= 0x4000) delta -= 0x8000;
        }
        prev += delta;
        outBuf[count++] = prev / 10.0;
    }
    return count;
}
