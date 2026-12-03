"""Zero-dependency pure-Python ISO/IEC 18004 Byte-mode QR Code SVG generator (EC Level M)."""

from __future__ import annotations

import html
from typing import Final

# Version 1..8 parameters for Error Correction Level M:
# (total_codewords, ec_codewords_per_block, num_blocks_g1, data_cw_g1, num_blocks_g2, data_cw_g2, alignment_centers)
_VERSION_SPECS_M: Final[dict[int, tuple[int, int, int, int, int, int, tuple[int, ...]]]] = {
    1: (26, 10, 1, 16, 0, 0, ()),
    2: (44, 16, 1, 28, 0, 0, (6, 18)),
    3: (70, 26, 1, 44, 0, 0, (6, 22)),
    4: (100, 18, 2, 32, 0, 0, (6, 26)),
    5: (134, 24, 2, 43, 0, 0, (6, 30)),
    6: (172, 16, 4, 27, 0, 0, (6, 34)),
    7: (196, 18, 4, 31, 0, 0, (6, 22, 38)),
    8: (242, 22, 2, 38, 2, 39, (6, 24, 42)),
}

_VERSION_INFO_BITS: Final[dict[int, int]] = {
    7: 0x07C94,
    8: 0x085BC,
}


def _gf_init() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    val = 1
    for i in range(255):
        exp[i] = val
        log[val] = i
        val <<= 1
        if val & 0x100:
            val ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


_GF_EXP, _GF_LOG = _gf_init()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, root)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], ec_count: int) -> list[int]:
    gen = _rs_generator_poly(ec_count)
    res = list(data) + [0] * ec_count
    for i in range(len(data)):
        factor = res[i]
        if factor != 0:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], factor)
    return res[len(data) :]


def _pick_version(payload_len: int) -> int:
    for ver in sorted(_VERSION_SPECS_M):
        _, _, b1, d1, b2, d2, _ = _VERSION_SPECS_M[ver]
        data_capacity_bytes = b1 * d1 + b2 * d2
        header_bits = 4 + 8  # Byte mode (0100) + 8-bit length for versions 1..9
        if header_bits + payload_len * 8 <= data_capacity_bytes * 8:
            return ver
    raise ValueError("URL is too long for QR version 1..8")


def _encode_codewords(payload: bytes) -> tuple[int, list[int]]:
    ver = _pick_version(len(payload))
    _, ec_per_blk, b1, d1, b2, d2, _ = _VERSION_SPECS_M[ver]
    total_data_cw = b1 * d1 + b2 * d2

    bits: list[int] = []

    def _append_bits(value: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((value >> shift) & 1)

    _append_bits(0b0100, 4)
    _append_bits(len(payload), 8)
    for byte in payload:
        _append_bits(byte, 8)

    max_bits = total_data_cw * 8
    terminator_len = min(4, max_bits - len(bits))
    _append_bits(0, terminator_len)
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords: list[int] = []
    for i in range(0, len(bits), 8):
        cw = 0
        for b in bits[i : i + 8]:
            cw = (cw << 1) | b
        codewords.append(cw)

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < total_data_cw:
        codewords.append(pad_bytes[pad_idx % 2])
        pad_idx += 1

    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0
    for count, size in ((b1, d1), (b2, d2)):
        for _ in range(count):
            blk = codewords[offset : offset + size]
            offset += size
            data_blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, ec_per_blk))

    interleaved: list[int] = []
    max_data_len = max(len(blk) for blk in data_blocks)
    for idx in range(max_data_len):
        for blk in data_blocks:
            if idx < len(blk):
                interleaved.append(blk[idx])
    for idx in range(ec_per_blk):
        for blk in ec_blocks:
            interleaved.append(blk[idx])
    return ver, interleaved


def _build_matrix_base(version: int) -> tuple[list[list[bool]], list[list[bool]]]:
    size = 17 + 4 * version
    modules = [[False] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def _set(r: int, c: int, val: bool) -> None:
        modules[r][c] = val
        reserved[r][c] = True

    def _place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    _set(r, c, False)
                else:
                    in_outer = dr in (0, 6) or dc in (0, 6)
                    in_inner = 2 <= dr <= 4 and 2 <= dc <= 4
                    _set(r, c, in_outer or in_inner)

    _place_finder(0, 0)
    _place_finder(0, size - 7)
    _place_finder(size - 7, 0)

    for i in range(8, size - 8):
        val = i % 2 == 0
        if not reserved[6][i]:
            _set(6, i, val)
        if not reserved[i][6]:
            _set(i, 6, val)

    _, _, _, _, _, _, align_centers = _VERSION_SPECS_M[version]
    for r_c in align_centers:
        for c_c in align_centers:
            if reserved[r_c][c_c]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    is_dark = max(abs(dr), abs(dc)) in (0, 2)
                    _set(r_c + dr, c_c + dc, is_dark)

    _set(size - 8, 8, True)

    # Reserve format info strips
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True

    # Place version info for version >= 7
    if version in _VERSION_INFO_BITS:
        v_bits = _VERSION_INFO_BITS[version]
        for idx in range(18):
            bit = bool((v_bits >> idx) & 1)
            r = idx // 3
            c = size - 11 + (idx % 3)
            _set(r, c, bit)
            _set(c, r, bit)

    return modules, reserved


def _apply_format_info(modules: list[list[bool]], mask_id: int) -> None:
    size = len(modules)
    # Format data for EC Level M is 00 (2 bits) + mask_id (3 bits)
    data = (0b00 << 3) | mask_id
    rem = data << 10
    for i in range(14, 9, -1):
        if rem & (1 << i):
            rem ^= 0x537 << (i - 10)
    fmt = ((data << 10) | rem) ^ 0x5412

    for i in range(15):
        bit = bool((fmt >> i) & 1)
        if i < 6:
            modules[8][i] = bit
        elif i < 8:
            modules[8][i + 1] = bit
        else:
            modules[8][size - 15 + i] = bit

        if i < 8:
            modules[size - 1 - i][8] = bit
        elif i < 9:
            modules[7][8] = bit
        else:
            modules[14 - i][8] = bit


def _mask_bit(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2 + (r * c) % 3) % 2) == 0
    return (((r + c) % 2 + (r * c) % 3) % 2) == 0


def _penalty_score(modules: list[list[bool]]) -> int:
    size = len(modules)
    score = 0

    for row in modules:
        run_val = row[0]
        run_len = 1
        for val in row[1:]:
            if val == run_val:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_val = val
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)

    for c in range(size):
        run_val = modules[0][c]
        run_len = 1
        for r in range(1, size):
            val = modules[r][c]
            if val == run_val:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_val = val
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)

    for r in range(size - 1):
        for c in range(size - 1):
            v = modules[r][c]
            if v == modules[r][c + 1] == modules[r + 1][c] == modules[r + 1][c + 1]:
                score += 3

    dark_count = sum(1 for row in modules for v in row if v)
    percent = (dark_count * 100) // (size * size)
    score += min(abs(percent - (percent // 5) * 5 - 50) // 5, abs((percent // 5) * 5 - 50) // 5) * 10
    return score


def encode_qr_matrix(text: str) -> list[list[bool]]:
    """Return a 2D boolean QR module matrix (True = dark square)."""
    version, codewords = _encode_codewords(text.encode("utf-8"))
    base_modules, reserved = _build_matrix_base(version)
    size = len(base_modules)

    bit_stream: list[bool] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bit_stream.append(bool((cw >> shift) & 1))

    best_modules: list[list[bool]] | None = None
    best_score = 10**9

    for mask_id in range(8):
        grid = [row[:] for row in base_modules]
        bit_idx = 0
        col = size - 1
        upward = True
        while col > 0:
            if col == 6:
                col -= 1
            row_range = range(size - 1, -1, -1) if upward else range(size)
            for r in row_range:
                for dc in (0, -1):
                    c = col + dc
                    if reserved[r][c]:
                        continue
                    bit = bit_stream[bit_idx] if bit_idx < len(bit_stream) else False
                    bit_idx += 1
                    grid[r][c] = bit ^ _mask_bit(mask_id, r, c)
            col -= 2
            upward = not upward

        _apply_format_info(grid, mask_id)
        score = _penalty_score(grid)
        if score < best_score:
            best_score = score
            best_modules = grid

    assert best_modules is not None
    return best_modules


def render_qr_svg(text: str, *, box_size: int = 8, quiet_zone: int = 3) -> str:
    """Render an offline crisp SVG QR code for the given URL or text."""
    matrix = encode_qr_matrix(text)
    size = len(matrix)
    full_units = size + quiet_zone * 2
    px = full_units * box_size

    paths: list[str] = []
    for r, row in enumerate(matrix):
        for c, dark in enumerate(row):
            if dark:
                x = c + quiet_zone
                y = r + quiet_zone
                paths.append(f"M{x},{y}h1v1h-1z")

    d_attr = "".join(paths)
    escaped_label = html.escape(text)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {full_units} {full_units}" '
        f'width="{px}" height="{px}" role="img" aria-label="QR code for {escaped_label}" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{full_units}" height="{full_units}" fill="#ffffff"/>'
        f'<path d="{d_attr}" fill="#0f172a"/>'
        f"</svg>"
    )
