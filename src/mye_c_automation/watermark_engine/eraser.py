"""Offline, explicit-mask inpainting. Coordinates refer to the EXIF-oriented RGB raster."""
from dataclasses import dataclass, replace
import json
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import cv2
import numpy as np
from PIL import Image, ImageOps

from . import repair as engine


@dataclass
class Result:
    image: np.ndarray
    mask: np.ndarray
    changed: np.ndarray
    metrics: dict


def read_rgb(path):
    with Image.open(path) as im:
        oriented = ImageOps.exif_transpose(im)
        if "A" in oriented.getbands() or "transparency" in oriented.info:
            if oriented.convert("RGBA").getchannel("A").getextrema()[0] < 255:
                raise ValueError("source has transparency; supply an opaque RGB canvas")
        return np.array(oriented.convert("RGB"))


def read_mask(path):
    with Image.open(path) as im:
        oriented = ImageOps.exif_transpose(im)
        if "A" in oriented.getbands() or "transparency" in oriented.info:
            if oriented.convert("RGBA").getchannel("A").getextrema()[0] < 255:
                raise ValueError("transparent Mask requires conversion to an explicit binary plane")
        return np.array(oriented.convert("L"))


def _binary(mask, shape):
    a = np.asarray(mask)
    if a.shape != shape or a.dtype not in (np.bool_, np.uint8):
        raise ValueError("Mask must be an image-sized bool or uint8 plane")
    if np.any((a != 0) & (a != 1) & (a != 255)):
        raise ValueError("Mask must be binary (0/1 or 0/255)")
    return (a != 0).astype(np.uint8) * 255


def region_mask(shape, regions):
    """Accept pixel xyxy boxes (exclusive end) or detector records with polygon/bbox."""
    h, w = shape
    mask = np.zeros((h, w), np.uint8)
    for record in regions:
        if isinstance(record, dict) and record.get("polygon") is not None:
            pts = np.asarray(record["polygon"])
            if (pts.ndim != 2 or pts.shape[1] != 2 or len(pts) < 3 or
                    not np.issubdtype(pts.dtype, np.number) or not np.isfinite(pts).all() or np.any(pts < 0) or
                    np.any(pts[:, 0] >= w) or np.any(pts[:, 1] >= h)):
                raise ValueError("invalid native polygon vertices")
            cv2.fillPoly(mask, [np.rint(pts).astype(np.int32)], 255)
        else:
            box = record.get("bbox") if isinstance(record, dict) else record
            if box is None or len(box) != 4 or not all(isinstance(i, (int, np.integer)) for i in box):
                raise ValueError("expected four integer bbox coordinates")
            x0, y0, x1, y1 = box
            if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
                raise ValueError("bbox outside image or empty")
            mask[y0:y1, x0:x1] = 255
    return mask


def prepare_mask(image, mask, mode, expansion_radius=None, allowed_mask=None):
    mode = mode.lower().removesuffix("_mask")
    if mode not in {"fine", "expanded", "brush", "region"}:
        raise ValueError("unknown mask mode")
    base = _binary(mask, image.shape[:2])
    allowed = _binary(allowed_mask, base.shape) if allowed_mask is not None else None
    if allowed is not None and np.any((base != 0) & (allowed == 0)):
        raise ValueError("selection exceeds its allowed area")
    if not np.any(base):
        raise ValueError("empty edit mask")
    radius = 0
    if mode == "expanded":
        # Scale to the canvas and median height of the selected glyph fragments.
        _, _, stats, _ = cv2.connectedComponentsWithStats(base)
        glyph_height = float(np.median(stats[1:, cv2.CC_STAT_HEIGHT]))
        radius = expansion_radius if expansion_radius is not None else max(
            1, min(16, round(glyph_height * .12 + min(base.shape) / 1000)))
        if type(radius) is not int or not 1 <= radius <= max(base.shape):
            raise ValueError("invalid expansion radius")
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1,) * 2)
        base = cv2.dilate(base, kernel)
        if allowed is not None:
            base = cv2.bitwise_and(base, allowed)
    return base, mode, radius


def repair(image, mask=None, *, regions=None, backend="lama", mask_mode="brush",
           strategy="crop", context=64, expansion_radius=None, allowed_mask=None):
    """Return an unreviewed candidate. Every backend reads the same immutable source."""
    started = perf_counter()
    policy = engine._policy()
    if (not isinstance(image, np.ndarray) or image.dtype != np.uint8 or image.ndim != 3 or
            image.shape[2] != 3 or not 0 < image.shape[0] * image.shape[1] <= policy.max_image_pixels):
        raise ValueError("expected uint8 RGB within the configured image size limit")
    if (mask is None) == (regions is None):
        raise ValueError("supply exactly one of mask or regions")
    if strategy not in {"full", "crop"} or type(context) is not int or context < 0:
        raise ValueError("invalid inference strategy or context")
    if backend not in {"lama", "lama_cpu", "telea", "ns"}:
        raise ValueError("unknown repair backend")
    if regions is not None:
        mask = region_mask(image.shape[:2], regions)
    edit, mode, radius = prepare_mask(image, mask, mask_mode, expansion_radius, allowed_mask)
    h, w = edit.shape
    groups = ([(np.s_[:, :], edit, [0, 0, w, h])] if strategy == "full" else
              engine._groups(edit, replace(policy, context=context)))
    output = image.copy()
    records = []
    for roi, local, bounds in groups:
        source = np.ascontiguousarray(image[roi])
        occupied = np.ascontiguousarray(edit[roi])
        record = {"roi": bounds, "edit_pixels": int(np.count_nonzero(local)), "device": "cpu"}
        if backend == "lama":
            candidate = engine._lama(source, occupied, policy, record)
        elif backend == "lama_cpu":
            try:
                with engine._INFERENCE:
                    candidate = engine._cpu_lama(source, occupied, policy, record)
            except (ImportError, OSError) as exc:
                raise engine.RepairError(f"TORCH_UNAVAILABLE: {exc}") from exc
        else:
            method = cv2.INPAINT_TELEA if backend == "telea" else cv2.INPAINT_NS
            candidate = cv2.inpaint(source, occupied, 3, method)
        if candidate.shape != source.shape or candidate.dtype != np.uint8:
            raise ValueError("unexpected repair output shape or dtype")
        np.copyto(output[roi], candidate, where=(local != 0)[..., None])
        records.append(record)
    changed = np.any(output != image, axis=2).astype(np.uint8) * 255
    metrics = dict(status="UNREVIEWED_CANDIDATE", backend=backend, strategy=strategy,
                   context=context if strategy == "crop" else None, mask_mode=mode,
                   expansion_radius=radius, edit_pixels=int(np.count_nonzero(edit)),
                   changed_pixels=int(np.count_nonzero(changed)),
                   outside_changed=int(np.count_nonzero(changed[edit == 0])),
                   device=",".join(sorted({r["device"] for r in records})),
                   seconds=perf_counter() - started, regions=records,
                   gpu_peak_allocated_mib=max(r.get("gpu_peak_allocated_mib", 0) for r in records))
    return Result(output, edit, changed, metrics)


def save_result(output_root, original, result):
    """Save a new lossless run. Retries and simultaneous callers get separate directories."""
    directory = Path(output_root) / ("repair-" + uuid4().hex)
    directory.mkdir(parents=True, exist_ok=False)
    for name, data in [("original", original), ("mask", result.mask), ("changed", result.changed),
                       ("result", result.image)]:
        Image.fromarray(data).save(directory / (name + ".png"))
    (directory / "metrics.json").write_text(json.dumps(result.metrics, indent=2), encoding="utf-8")
    return directory
