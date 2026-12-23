"""Local AI: run the few PyTorch ops Apple's GPU (MPS) refuses on the CPU, so --gpu-only keeps working.

With --gpu-only (which this host needs for speed, see setup/newhost.py COMFY_START_CMD) images and
intermediate tensors live on the GPU. MPS's adaptive pooling only handles sizes that divide evenly,
and "area" resizing (torch.nn.functional.interpolate(mode="area"), e.g. comfy.utils.common_upscale
in TextEncodeQwenImageEditPlus) is built on it, so a reference image whose size does not divide
fails with "Adaptive pool MPS: input sizes must be divisible by output sizes". PYTORCH_ENABLE_MPS_FALLBACK
does not cover this (the op exists, it just refuses), so this wraps the three adaptive_avg_pool
functions: try on the GPU as before; on exactly that error (or the 3d op missing on MPS), compute on
the CPU and move the result back. Results are bit-identical to the CPU's; it costs milliseconds for
one image and changes nothing else. No nodes are added.
"""
import functools

import torch.nn.functional as F


def _cpu_retry(fn):
    @functools.wraps(fn)
    def wrapped(input, *args, **kwargs):
        try:
            return fn(input, *args, **kwargs)
        except RuntimeError as e:
            # "divisible": the 1d/2d refusal above; "not currently implemented": the 3d op, missing on
            # MPS altogether (PYTORCH_ENABLE_MPS_FALLBACK covers it only when the env var is set)
            msg = str(e)
            if getattr(input, "device", None) is None or input.device.type != "mps" or not (
                    "divisible" in msg or "not currently implemented for the MPS device" in msg):
                raise
            return fn(input.cpu(), *args, **kwargs).to(input.device)
    wrapped._local_ai_mps_compat = True
    return wrapped


for _name in ("adaptive_avg_pool1d", "adaptive_avg_pool2d", "adaptive_avg_pool3d"):
    _fn = getattr(F, _name, None)
    # (_mtplx_mps_compat: the same patch under its name before the rename, 2026-12-22)
    if _fn is not None and not getattr(_fn, "_local_ai_mps_compat", False) \
            and not getattr(_fn, "_mtplx_mps_compat", False):
        # interpolate() looks these up as module globals, so replacing the attribute covers it too
        setattr(F, _name, _cpu_retry(_fn))

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
