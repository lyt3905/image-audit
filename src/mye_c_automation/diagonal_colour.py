"""Locate a transparent cyan letter stencil and invert its calibrated RGB overprint."""
from functools import lru_cache
from pathlib import Path
import hashlib

import cv2
import numpy as np
from PIL import Image


def _local_chroma(rgb):
    red, green, blue = rgb.astype(np.float32).transpose(2, 0, 1)
    chroma = .5 * (green + blue) - red
    contrast = chroma - cv2.GaussianBlur(chroma, (0, 0), 4)
    noise = cv2.GaussianBlur(np.abs(contrast), (0, 0), 4)
    return np.clip(contrast / (2 + noise), -3, 3)


def _kernel(shape):
    sharp = cv2.GaussianBlur(shape.astype(np.float32), (0, 0), 1)
    return sharp - cv2.GaussianBlur(sharp, (0, 0), 4)


def relative_positions(rgb, stencil):
    height, width = rgb.shape[:2]
    local = _local_chroma(rgb)
    boxes = []
    for scale in dict.fromkeys((round(width / 800, 2), 1.)):
        w, h = round(stencil.shape[1] * scale), round(stencil.shape[0] * scale)
        if min(w, h) < 12 or w > width or h > height:
            continue
        shape = cv2.resize(stencil, (w, h), interpolation=cv2.INTER_NEAREST)
        kernel = _kernel(shape)
        scores = cv2.matchTemplate(local, kernel, cv2.TM_CCORR) / np.abs(kernel).sum()
        for _ in range(20):
            _, best, _, (x, y) = cv2.minMaxLoc(scores)
            if best < .32:
                break
            tile = local[y:y+h, x:x+w]
            sections = np.array_split(tile * kernel, 3, axis=1)
            weights = np.array_split(np.abs(kernel), 3, axis=1)
            evidence = [part.sum()/weight.sum() for part, weight in zip(sections, weights)]
            if min(evidence) > .035 and np.median(evidence) > .23:
                boxes.append([x/width, y/height, (x+w)/width, (y+h)/height])
            scores[max(0, y-h//3):y+h//3+1, max(0, x-w//3):x+w//3+1] = -1
    return boxes


@lru_cache(maxsize=1)
def _profile():
    # Per-channel white-background attenuation of this approved, translucent print.
    path = Path(__file__).parent / 'assets/global-222-white-deficit.png'
    if hashlib.sha256(path.read_bytes()).hexdigest() != '2434de9f5ab0c2c32351bedbc34f6bd7044dd48bb5a1ca9c74f90be06c64a5b4':
        raise ValueError('STYLE_REFERENCE_CHANGED')
    with Image.open(path) as im:
        return np.asarray(im.convert('RGB'), dtype=np.float32) / 135


def _fit(src, shape, profile):
    # A white calibration strip can be anywhere within the wordmark. Its
    # surrounding unprinted pixels must independently support the same colour.
    clean = (cv2.dilate(shape, np.ones((7, 7), np.uint8)) == 0).astype(np.float32)
    mass = cv2.GaussianBlur(clean, (0, 0), 7)
    ground = cv2.GaussianBlur(clean * src.min(2), (0, 0), 7) / np.maximum(.001, mass)
    median = cv2.medianBlur(src.astype(np.uint8), 13)
    white = (ground > 251) & (median.min(2) > 246) & (src.min(2) > 182)
    test = white & (shape > 0)
    # The fit has a single opacity parameter and needs both light and heavy
    # printed pixels. A large product may expose just the end of the word.
    if test.sum() < 55 or np.ptp(profile[:, :, 0][test]) < .35:
        return None
    best = None
    for dx in (0., -.5, .5, -1., 1.):
        for dy in (0., -.5, .5, -1., 1.):
            q = cv2.warpAffine(profile, np.float32([[1, 0, dx], [0, 1, dy]]), (shape.shape[1], shape.shape[0]))
            good = (q[:, :, 0] > .20) & white
            if good.sum() < 55:
                continue
            gain = np.median((255 - src[:, :, 0])[good] / q[:, :, 0][good])
            if not 12 < gain < 62:
                continue
            difference = (255-src[test]) - gain*q[test]
            error = np.minimum(16, np.abs(difference)).mean()
            if best is None or error < best[0]:
                best = error, gain*q
    if best is None or best[0] > 4.2:
        return None
    return best[1], white


def invert_cyan(rgb, bounds, stencil):
    left, top, right, bottom = bounds
    source = rgb[top:bottom, left:right].astype(np.float32)
    size = (right-left, bottom-top)
    shape = cv2.resize(stencil, size, interpolation=cv2.INTER_NEAREST)
    kernel = _kernel(shape)
    score = (_local_chroma(source) * kernel).sum() / np.abs(kernel).sum()
    if score < .30:
        return None
    fit = _fit(source, shape, cv2.resize(_profile(), size, interpolation=cv2.INTER_LINEAR))
    if fit is None:
        return None
    deficit, white = fit
    # The red channel of this cyan ink carries its opacity. Undo the overprint
    # pixel by pixel so underlying highlights, texture and edges stay in place.
    alpha = np.minimum(.35, deficit[:, :, :1]/255)
    candidate = np.clip((source + deficit - 255*alpha)/(1-alpha), 0, 255)
    support = deficit[:, :, 0] > .6
    ground = (~support).astype(np.float32)
    weight = cv2.GaussianBlur(ground, (0, 0), 3)[:, :, None]
    mean = cv2.GaussianBlur(source*ground[:, :, None], (0, 0), 3) / np.maximum(.001, weight)
    moment = cv2.GaussianBlur(source**2*ground[:, :, None], (0, 0), 3) / np.maximum(.001, weight)
    spread = np.sqrt(np.maximum(0, moment - mean**2)).max(2)
    # Only replace a locally flat surface when the fitted inverse agrees.
    smooth = support & (weight[:, :, 0]>.11) & (spread<4) & (np.abs(candidate-mean).max(2)<12)
    candidate[smooth] = mean[smooth]
    known_white = support & white & (np.abs(255-source-deficit).max(2)<10)
    candidate[known_white] = 255
    candidate[~support] = source[~support]
    proposed = np.rint(candidate).astype(np.uint8)
    residual = abs((_local_chroma(proposed) * kernel).sum()/np.abs(kernel).sum())
    if residual > .20 or residual > .42*score:
        return None
    mask = np.zeros(rgb.shape[:2], np.uint8)
    mask[top:bottom, left:right] = np.any(proposed != source, axis=2).astype(np.uint8)*255
    output = rgb.copy()
    output[top:bottom, left:right] = proposed
    return mask, output, dict(method='CALIBRATED_CYAN_OVERPRINT', initial_stencil_score=round(float(score), 4),
                              residual_stencil_score=round(float(residual), 4))
