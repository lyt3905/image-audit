"""Match complete, separately enclosed shop graphics from a framed approval crop."""
import cv2
import numpy as np


def _unframed_interval(ink, axis):
    filled = ink.mean(axis=axis) >= .88
    inside = np.flatnonzero(~filled)
    if inside.size < .82 * len(filled):
        return 0, 0
    return int(inside[0]), int(inside[-1] + 1)


def isolated_graphic(tile):
    h, w = tile.shape[:2]
    if min(h, w) < 16:
        return None
    field = np.median(tile.reshape(-1, 3), axis=0)
    ink = np.abs(tile.astype(np.int16) - field).max(axis=2) > 30
    if not .06 < ink.mean() < .52:
        return None
    l, r = _unframed_interval(ink, 0)
    t, b = _unframed_interval(ink, 1)
    if l >= r or t >= b or (l, t, r, b) == (0, 0, w, h):
        return None
    inner = ink[t:b, l:r]
    count, labels, stats, _ = cv2.connectedComponentsWithStats(inner.astype(np.uint8))
    keep = stats[:, cv2.CC_STAT_AREA] >= max(6, .0006 * inner.size)
    keep[0] = False
    # Colour bleed from a JPEG frame may leave a sparse row still attached
    # to the margin. A substantial component touching it could be a clipped mark.
    for i in range(1, count):
        x, y, width, height, _ = stats[i]
        if keep[i] and (x == 0 or y == 0 or x + width == r-l or y + height == b-t):
            if min(width, height) <= 2:
                keep[i] = False
            else:
                return None
    core = keep[labels].astype(np.uint8)
    x, y, width, height = cv2.boundingRect(core)
    if min(width, height) < 10:
        return None
    pad = max(3, round(.045 * min(width, height)))
    crop = tile[t+max(0,y-pad):t+min(b-t,y+height+pad),
                l+max(0,x-pad):l+min(r-l,x+width+pad)]
    # Multiple distinct hues bind the symbol as well as any lettering.
    hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV)
    colours = hsv[:, :, 0][hsv[:, :, 1] > 100]
    histogram = np.bincount(colours // 15, minlength=12)
    if np.count_nonzero(histogram >= max(14, .02 * len(colours))) < 2:
        return None
    return crop


def _complete(observed, reference):
    actual = cv2.GaussianBlur(observed, (5, 5), 1.2)
    expected = cv2.GaussianBlur(reference, (5, 5), 1.2)
    field = np.median(expected.reshape(-1, 3), axis=0)
    ink = np.abs(expected.astype(np.int16) - field).max(axis=2) > 45
    delta = np.abs(actual.astype(np.int16) - expected.astype(np.int16)).max(axis=2)
    for band in np.array_split(np.arange(reference.shape[1]), 8):
        selected = ink[:, band]
        if selected.sum() < 12:
            continue
        correlation = cv2.matchTemplate(actual[:, band], expected[:, band], cv2.TM_CCOEFF_NORMED)[0, 0]
        if correlation < .93 or (delta[:, band][selected] < 68).mean() < .84:
            return False
    hsv = cv2.cvtColor(expected, cv2.COLOR_RGB2HSV)
    for hue in np.unique(hsv[:, :, 0] // 15):
        colour = (hsv[:, :, 0] // 15 == hue) & (hsv[:, :, 1] > 110) & ink
        if colour.sum() >= max(12, .008 * ink.sum()) and np.median(delta[colour]) > 46:
            return False
    return ink.sum() >= 64


def locate(target, gray, crop, scales):
    """Correlation proposes a translation; verify hue and detail across the full design."""
    h, w = crop.shape[:2]
    sizes = dict.fromkeys((round(w * sx), round(h * sy)) for sx, sy in scales)
    for width, height in sizes:
        if min(width, height) < 12 or width > gray.shape[1] or height > gray.shape[0]:
            continue
        reference = cv2.resize(crop, (width, height))
        pattern = cv2.cvtColor(reference, cv2.COLOR_RGB2GRAY)
        scores = cv2.matchTemplate(gray, pattern, cv2.TM_CCOEFF_NORMED)
        for _ in range(32):
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score < .88:
                break
            if _complete(target[y:y+height, x:x+width], reference):
                yield x, y, x+width, y+height
            scores[max(0,y-height//2):y+height//2+1, max(0,x-width//2):x+width//2+1] = -1

