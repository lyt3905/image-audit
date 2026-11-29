"""Compatibility entry points for the original GCC-only repair protocol."""
from .global_styles import LEGACY_BLIND_PROTOCOL
from .store_watermarks import blind_read, repair as repair_store, residual_repair as repair_residual, verify_readings


def residual_repair(rgb, mark):
    if not mark['watermark_id'].startswith('LIBRARY_GS_gcc-diagonal_'):
        raise ValueError('GCC_STYLE_REQUIRED')
    return repair_residual(rgb, mark)


def repair(source, marks, dest, inspector, product, observation, max_area):
    return repair_store(source,marks,dest,inspector,product,observation,max_area,protocol=LEGACY_BLIND_PROTOCOL)
