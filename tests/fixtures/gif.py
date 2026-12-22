"""Minimal animated GIF encoder (stdlib only) for local test fixtures."""
import struct


def _lzw(indices, min_code_size=8):
    clear = 1 << min_code_size
    eoi = clear + 1
    out = bytearray()
    bitbuf = 0
    nbits = 0

    def emit(code, size):
        nonlocal bitbuf, nbits
        bitbuf |= code << nbits
        nbits += size
        while nbits >= 8:
            out.append(bitbuf & 0xFF)
            bitbuf >>= 8
            nbits -= 8

    table = {(i,): i for i in range(clear)}
    next_code = eoi + 1
    size = min_code_size + 1
    emit(clear, size)
    prefix = ()
    for idx in indices:
        cand = prefix + (idx,)
        if cand in table:
            prefix = cand
            continue
        emit(table[prefix], size)
        if next_code < 4096:
            table[cand] = next_code
            next_code += 1
            if next_code > (1 << size) and size < 12:
                size += 1
        else:
            emit(clear, size)
            table = {(i,): i for i in range(clear)}
            next_code = eoi + 1
            size = min_code_size + 1
        prefix = (idx,)
    if prefix:
        emit(table[prefix], size)
    emit(eoi, size)
    if nbits:
        out.append(bitbuf & 0xFF)
    return bytes(out)


def animated_gif(width, height, frames, delay_cs=4, palette=None):
    """frames: list of bytes objects (palette indices, len = width*height)."""
    if palette is None:
        palette = []
        for i in range(256):
            palette.append(((i * 37) % 256, (i * 91) % 256, (i * 53) % 256))
    gct = b"".join(struct.pack("BBB", *c) for c in palette)
    data = bytearray(b"GIF89a")
    data += struct.pack("<HHBBB", width, height, 0xF7, 0, 0)
    data += gct
    data += b"\x21\xFF\x0BNETSCAPE2.0\x03\x01\x00\x00\x00"  # loop forever
    for frame in frames:
        data += struct.pack("<BBBBHB", 0x21, 0xF9, 4, 0x04, delay_cs, 0) + b"\x00"
        data += struct.pack("<BHHHHB", 0x2C, 0, 0, width, height, 0)
        data.append(8)
        lz = _lzw(frame, 8)
        for i in range(0, len(lz), 255):
            chunk = lz[i:i + 255]
            data.append(len(chunk))
            data += chunk
        data.append(0)
    data.append(0x3B)
    return bytes(data)


def moving_bars(width=320, height=180, nframes=12):
    frames = []
    for f in range(nframes):
        row = bytes(((x + f * 9) // 8) % 256 for x in range(width))
        frames.append(row * height)
    return animated_gif(width, height, frames)


if __name__ == "__main__":
    import sys
    open(sys.argv[1], "wb").write(moving_bars())
