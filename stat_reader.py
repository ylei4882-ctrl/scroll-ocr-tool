"""Read the command's fixed-format digit strips using their own 0-9 reference.
No language model, text OCR, installed fonts or remote service are needed.
"""
import cv2
import numpy as np
from PIL import Image

from handoff import parse_rows, valid_row

# Offset and number of monospaced cells in each field.
FIELDS = ((0, 10), (12, 4), (18, 10), (30, 10), (42, 5))


def spans(active):
    edges = np.flatnonzero(np.diff(np.r_[0, active.astype(np.int8), 0]))
    return list(zip(edges[::2], edges[1::2]))


def _read_row(bitmap, gray):
    xs = np.flatnonzero(bitmap.any(axis=0))
    if len(xs) < 80:
        return None
    # Separate the five fields by the four double spaces.
    gaps = np.diff(xs)
    cuts = np.sort(np.argsort(gaps)[-4:])
    runs = np.split(xs, cuts+1)
    centers = np.array([(x[0]+x[-1])/2 for x in runs])
    expected = np.array([start+(count-1)/2 for start, count in FIELDS])
    pitch = (centers[-1]-centers[0])/(expected[-1]-expected[0])
    if pitch < 4 or min(gaps[cuts]) < 1.4*pitch:
        return None
    if max(abs(centers - centers[0] - (expected-expected[0])*pitch)) > .6*pitch:
        return None

    # Prefer exact ink bounds when the font leaves a gap between all digits.
    bounds = {}
    for run, (offset, count) in zip(runs, FIELDS):
        groups = np.split(run, np.flatnonzero(np.diff(run) > 1)+1)
        if len(groups) == count:
            for k, group in enumerate(groups):
                bounds[offset+k] = (group[0], group[-1]+1)

    def glyph(index):
        center = centers[0] + (index-4.5)*pitch
        left, right = bounds.get(index, (max(0, round(center-pitch/2)), round(center+pitch/2)))
        cell = bitmap[:, left:right]
        cols = np.flatnonzero(cell.any(axis=0))
        if not len(cols):
            raise ValueError("统计图中有空缺，请放大字号并截全数字表。")
        ink = cell[:, cols[0]:cols[-1]+1]
        norm = cv2.resize(ink, (14, 20), interpolation=cv2.INTER_LINEAR)
        return cv2.GaussianBlur(norm, (3, 3), 0).astype(np.float32)/255

    keys = np.stack([glyph(i) for i in range(10)])
    fields = []
    for offset, length in FIELDS[1:]:
        number = 0
        for i in range(offset, offset+length):
            errors = np.mean(np.square(keys-glyph(i)), axis=(1, 2))
            best = int(np.argmin(errors))
            if errors[best] > .25:
                return None
            number = 10*number + best
        fields.append(number)
    record = tuple(fields)
    if valid_row(record):
        return record

    # Fractional desktop scaling blends strokes across pixels. Sample the
    # original gray levels on a regular grid and accept only a verified row.
    pitch_fit, zero = np.polyfit(expected, centers, 1)
    patches = []
    for i in range(47):
        tile = cv2.getRectSubPix(gray, (round(pitch_fit), gray.shape[0]),
                                 (float(zero + i*pitch_fit), (gray.shape[0]-1)/2))
        patches.append(tile.astype(np.float32))
    best = []
    for digit in patches[:10]:
        best.append(np.stack([np.roll(digit, dx, axis=1) for dx in (-1, 0, 1)]))
    templates = np.stack(best)
    decoded = []
    for offset, length in FIELDS[1:]:
        n = 0
        for tile in patches[offset:offset+length]:
            score = ((templates-tile)**2).mean(axis=(2, 3)).min(axis=1)
            n = 10*n + int(score.argmin())
        decoded.append(n)
    return tuple(decoded) if valid_row(decoded) else record


def read_image(image: Image.Image):
    """Extract valid blocks from one terminal screenshot; allow overlapping screens."""
    gray = np.asarray(image.convert("L"))
    _, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    if np.mean(bw) > 127:
        bw = 255 - bw
    rows = []
    for top, bottom in spans(np.count_nonzero(bw, axis=1) > 3):
        if bottom-top < 6:
            continue
        record = _read_row(bw[top:bottom], gray[top:bottom])
        if record is not None:
            rows.append(record)
    if not rows:
        raise ValueError("未读到统计表。请用等宽字体，只框选完整数字行，保留每行左侧的 0123456789。")
    return rows


def read_report(images):
    return parse_rows([row for image in images for row in read_image(image)])


HEX = "0123456789abcdef"


def _parts(row, pitch):
    xs = np.flatnonzero(row.any(axis=0))
    return np.split(xs, np.flatnonzero(np.diff(xs) > .83*pitch)+1)


def _glyphs(row, xs, count, pitch):
    """Measure pitch for each run separately to avoid drift on long digests."""
    width = xs[-1] - xs[0] + 1
    step = (width + .23*pitch) / count
    if abs(width/pitch - count + .23) > .54:
        raise ValueError("列宽异常，请使用等宽字体并截全输出。")
    cells = np.split(xs, np.flatnonzero(np.diff(xs) > 1)+1)
    if len(cells) != count:
        # If two glyphs touch, cut at the thinnest column near each cell edge.
        weights = np.count_nonzero(row, axis=0).astype(float)
        cuts = []
        for i in range(1, count):
            x = xs[0] + (i-.115)*step
            nearby = np.arange(max(1, round(x-.21*step)), min(len(weights), round(x+.21*step)+1))
            costs = np.minimum(weights[nearby-1], weights[nearby]) + np.abs(nearby-x)*.3
            cuts.append(nearby[costs.argmin()])
        cells = np.split(xs, np.searchsorted(xs, cuts))
    for cell in cells:
        if len(cell) == 0:
            raise ValueError("字符不完整，请重截。")
        ink = row[:, cell[0]:cell[-1]+1]
        ys = np.flatnonzero(ink.any(axis=1))
        ink = ink[ys[0]:ys[-1]+1]
        tile = cv2.resize(ink, (16, 22), interpolation=cv2.INTER_AREA)
        yield cv2.GaussianBlur(tile, (3, 3), 0).astype(np.float32)/255


def _key(row, alphabet, xs=None):
    if xs is None:
        xs = np.flatnonzero(row.any(axis=0))
    pitch = (xs[-1] - xs[0] + 1) / (len(alphabet)-.23)
    if pitch < 5 or np.max(np.diff(xs)) > .87*pitch:
        raise ValueError("请截全开头的字模行，并放大等宽字体。")
    keys = np.stack(list(_glyphs(row, xs, len(alphabet), pitch)))

    def decode(row, group, count=None):
        n = count or round((group[-1] - group[0] + 1) / pitch + .23)
        refs = keys if count else keys[:10]
        if n < 1 or n > (64 if count else 14):
            raise ValueError("统计列长度异常，请检查截图。")
        result = ""
        for tile in _glyphs(row, group, n, pitch):
            errors = np.mean((refs-tile)**2, axis=(1, 2))
            first, second = np.argsort(errors)[:2]
            if errors[first] > .125 or errors[second]-errors[first] < .008:
                raise ValueError("数字或校验值不清晰，请放大字体后重截。")
            result += alphabet[first]
        return result

    return pitch, decode


def read_simple(image, check, detailed=False):
    """Read only the reference, wc and digest, or self-keyed awk rows."""
    gray = np.asarray(image.convert("L"))
    _, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    if np.mean(bw) > 127:
        bw = 255 - bw
    rows = [bw[a:b] for a, b in spans(bw.any(axis=1)) if b-a >= 5]
    results = []
    # A standalone reference has no word spaces. An awk row has six gaps.
    if len(rows) >= 3:
        xs = np.flatnonzero(rows[0].any(axis=0))
        if xs.size and np.max(np.diff(xs), initial=0) < (xs[-1]-xs[0]+1)/21:
            ref, wc, digest = rows[:3]
            pitch, decode = _key(ref, HEX)
            counts = _parts(wc, pitch)
            parts = _parts(digest, pitch)
            if len(counts) != 2 or len(parts) not in (1, 2):
                raise ValueError("请截取字模、wc 和校验值三行，不要包含输入命令或提示符。")
            lf, size = (int(decode(wc, g)) for g in counts)
            if check == "cksum":
                if len(parts) != 2 or int(decode(digest, parts[1])) != size:
                    raise ValueError("cksum 与 wc 的字节数不符，请检查截图。")
                value = decode(digest, parts[0])
                if int(value) > 0xffffffff:
                    raise ValueError("cksum 数值越界，请重截。")
            else:
                length = {"md5sum": 32, "sha256sum": 64}[check]
                value = decode(digest, parts[0], length)
            results.append((0, (lf, size, value)))
            rows = rows[3:]
    for row in rows:
        if not detailed:
            raise ValueError("请仅框选命令返回的三行，放大字号并保留首行。")
        xs = np.flatnonzero(row.any(axis=0))
        # Locate the six spaces after the 10-digit key and five numbers.
        if len(xs) < 40:
            raise ValueError("分段行缺列，请重截。")
        groups = np.split(xs, np.sort(np.argsort(np.diff(xs))[-6:])+1)
        pitch, decode = _key(row, HEX[:10], groups[0])
        if len(_parts(row, pitch)) != 7:
            raise ValueError("分段行列宽异常，请检查是否折行。")
        end, *numbers = [int(decode(row, g)) for g in groups[1:]]
        if end <= 0:
            raise ValueError("分段行号异常，请重截。")
        results.append((end, tuple(numbers)))
    if not results:
        raise ValueError("请截取完整的三行汇总，或包含字模的分段行。")
    return results
