"""Adaptive, lossless local repair. A failed region never publishes a partial image."""
from dataclasses import dataclass
from functools import lru_cache
import gc
import json
import os
import subprocess
import threading

import cv2
import numpy as np

from .contracts import ROOT


class RepairError(ValueError):
    """Repair could not safely complete under the current masks and resource limits."""


@dataclass(frozen=True)
class RepairPolicy:
    max_mask_fraction: float = .20
    max_image_pixels: int = 24_000_000
    max_regions: int = 128
    context: int = 32
    group_radius: int = 10
    simple_edge_density: float = .12
    simple_gradient_p85: float = 35
    simple_mask_pixels: int = 4096
    cpu_max_pixels: int = 180_000
    gpu_max_pixels: int = 1_050_000
    reserve_mib: int = 1024


def _policy():
    try:
        options = json.loads(os.environ.get("V3_REPAIR_POLICY_JSON", "{}"))
        if "V3_GPU_RESERVE_MIB" in os.environ:
            options["reserve_mib"] = int(os.environ["V3_GPU_RESERVE_MIB"])
        policy = RepairPolicy(**options)
        counts = (policy.max_image_pixels,policy.max_regions,policy.context,policy.group_radius,
                  policy.simple_mask_pixels,policy.cpu_max_pixels,policy.gpu_max_pixels)
        if (not all(type(n) is int and n>0 for n in counts) or type(policy.reserve_mib) is not int
            or policy.reserve_mib<0 or not 0<policy.max_mask_fraction<=1 or not 0<=policy.simple_edge_density<=1
            or not 0<=policy.simple_gradient_p85<=1024):
            raise ValueError("out-of-range threshold")
        return policy
    except (TypeError,ValueError) as exc:
        raise RepairError(f"INVALID_REPAIR_POLICY: {exc}") from exc


def _validate(rgb, remove, protect, policy):
    if not isinstance(rgb, np.ndarray) or rgb.ndim != 3 or rgb.shape[2] != 3 or rgb.dtype != np.uint8:
        raise RepairError("INVALID_RGB")
    if not 0 < rgb.shape[0]*rgb.shape[1] <= policy.max_image_pixels:
        raise RepairError("IMAGE_SIZE_LIMIT")
    for mask in (remove, protect):
        if not isinstance(mask, np.ndarray) or mask.shape != rgb.shape[:2] or mask.dtype != np.uint8:
            raise RepairError("INVALID_MASK")
        if np.any((mask != 0) & (mask != 255)):
            raise RepairError("INVALID_MASK")
    if np.any((remove != 0) & (protect != 0)):
        raise RepairError("PROTECTED_OVERLAP")
    if not 0 < np.count_nonzero(remove) / remove.size <= policy.max_mask_fraction:
        raise RepairError("EMPTY_OR_LARGE_MASK")


@lru_cache(maxsize=2)
def _load(device, path, signature, expected):
    from mye_c_automation.image_repairs_v2 import lama_torchscript
    return lama_torchscript(path, expected, device=device)


def _run_lama(rgb, mask, device, meta):
    resource = json.loads((ROOT / "models/resources.json").read_text("utf8"))["lama"]
    path = ROOT / resource["suggested_location"]
    if not path.is_file():
        raise RepairError("LAMA_UNAVAILABLE")
    stat = path.stat()
    model = _load(device, path, (stat.st_size, stat.st_mtime_ns, stat.st_ino), resource["baseline_sha256"])
    out = model(rgb, mask)
    meta.update(device=device, model_sha256=model.model_sha256, input_contract=model.input_contract)
    return out


_INFERENCE = threading.RLock()
_MIB = 1024**2


def _local_torch():
    # The driver reads its JIT cache location on initialization.
    for variable, directory in (("CUDA_CACHE_PATH","cuda-cache"), ("PYTORCH_KERNEL_CACHE_PATH","torch-kernels")):
        path = ROOT/"local"/directory
        path.mkdir(parents=True,exist_ok=True)
        os.environ[variable] = str(path)
    import torch
    return torch


def _cpu_lama(rgb, mask, policy, meta):
    if mask.size > policy.cpu_max_pixels:
        raise RepairError("LAMA_CPU_LIMIT")
    import torch
    previous = torch.get_num_threads()
    try:
        torch.set_num_threads(min(previous, 4))
        return _run_lama(rgb, mask, "cpu", meta)
    finally:
        torch.set_num_threads(previous)


def _gpu_lama(rgb, mask, policy, meta):
    import torch
    from filelock import FileLock, Timeout
    if not torch.cuda.is_available():
        raise RepairError("CUDA_UNAVAILABLE")
    if mask.size > policy.gpu_max_pixels:
        raise RepairError("LAMA_GPU_ROI_LIMIT")
    lock = ROOT / "local/v3-locks/gpu0.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(str(lock), timeout=15):
            free, total = torch.cuda.mem_get_info(0)
            free_mib = free/_MIB
            meta["cuda_free_before_mib"] = round(free_mib,2)
            # WDDM can expose a larger allocation budget than physical free VRAM.
            # Use the lower live estimate when NVIDIA's own monitor is available.
            try:
                uuid = str(getattr(torch.cuda.get_device_properties(0), "uuid", "") or "")
                gpu_id = ("GPU-"+uuid.removeprefix("GPU-") if uuid else
                          os.environ.get("CUDA_VISIBLE_DEVICES","0").split(",")[0])
                raw = subprocess.check_output(["nvidia-smi", "--id="+gpu_id, "--query-gpu=memory.free",
                                               "--format=csv,noheader,nounits"], timeout=3,
                                              text=True, stderr=subprocess.DEVNULL)
                meta["physical_free_before_mib"] = int(raw.strip())
                free_mib = min(free_mib, meta["physical_free_before_mib"])
            except (ValueError, OSError, subprocess.SubprocessError):
                pass
            # Bounds include the weights, FFT workspace and ROI activations. CUDA
            # still reports allocator failures when fragmentation defeats this estimate.
            estimate = 384 + mask.size * 0.0024
            meta.update(free_before_mib=round(free_mib, 2), total_mib=round(total/_MIB, 2),
                        estimate_mib=round(estimate, 2), reserve_mib=policy.reserve_mib)
            if free_mib < policy.reserve_mib + estimate:
                raise RepairError("GPU_RESERVE_LIMIT")
            torch.cuda.reset_peak_memory_stats(0)
            out = _run_lama(rgb, mask, "cuda:0", meta)
            torch.cuda.synchronize(0)
            meta["gpu_peak_allocated_mib"] = round(torch.cuda.max_memory_allocated(0)/_MIB, 2)
            return out
    except Timeout as exc:
        raise RepairError("GPU_BUSY") from exc


def _lama(rgb, mask, policy, meta):
    try:
        torch = _local_torch()
    except (ImportError, OSError) as exc:
        raise RepairError("TORCH_UNAVAILABLE") from exc
    with _INFERENCE:
        try:
            return _gpu_lama(rgb, mask, policy, meta)
        except (ValueError, RuntimeError, torch.jit.Error, OSError) as exc:
            # TorchScript can wrap CUDA OOM in RuntimeError. Preserve the actual
            # backend message while unwinding the GPU frame before cache eviction.
            meta["fallback_reason"] = f"{type(exc).__name__}: {exc}"[:600]
            release = not isinstance(exc, RepairError) or str(exc) == "GPU_RESERVE_LIMIT"
        if release:
            _load.cache_clear()
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        try:
            return _cpu_lama(rgb, mask, policy, meta)
        except (ValueError, RuntimeError, torch.jit.Error, OSError) as exc:
            raise RepairError(f"{exc} (GPU fallback: {meta['fallback_reason']})") from exc


def _groups(mask, policy):
    d = policy.group_radius*2+1
    grouped = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (d,d)))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(grouped, connectivity=8)
    if count-1 > policy.max_regions:
        raise RepairError("TOO_MANY_MASK_REGIONS")
    height, width = mask.shape
    for i in range(1, count):
        x,y,w,h = map(int, stats[i,:4])
        x0,y0 = max(0,x-policy.context), max(0,y-policy.context)
        x1,y1 = min(width,x+w+policy.context), min(height,y+h+policy.context)
        region = np.s_[y0:y1,x0:x1]
        local = np.where(labels[region] == i, mask[region], 0).astype(np.uint8)
        yield region, local, [x0,y0,x1,y1]
