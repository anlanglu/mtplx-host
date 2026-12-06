#!/usr/bin/env python3
"""Tiled Real-ESRGAN upscaler for the MTPLX image service (Phase 3).

Writes an upscaled PNG to --output; the original is untouched. Weights live
in ~/.mtplx/upscaler/models/<hf-name> (fetched from mlx-community on
Hugging Face, BSD-3), discovered via REALESRGAN_MLX_WEIGHTS_DIR. Alpha is
preserved by upscaling the RGB with Real-ESRGAN and the alpha channel with
a lanczos resize.
"""
import argparse
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "py"))

import numpy as np
from PIL import Image
from realesrgan_mlx.config import VARIANTS
from realesrgan_mlx.pipeline_mlx import make_upsampler, upscale_image


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--scale", type=int, default=2, choices=(2, 4))
    ap.add_argument("--weights", default="RealESRGAN_x4plus",
                    choices=sorted(VARIANTS))
    ap.add_argument("--weights-dir", default=str(HERE / "models"),
                    help="parent dir holding <hf-name> subdirs")
    ap.add_argument("--tile", type=int, default=256,
                    help="tile size px; caps peak memory on big images")
    a = ap.parse_args()

    if a.weights not in VARIANTS:
        print(f"unknown weights '{a.weights}'; known: "
              + ", ".join(sorted(VARIANTS)), file=sys.stderr)
        return 3
    pack = Path(a.weights_dir) / VARIANTS[a.weights].hf_name
    if not (pack / "model.safetensors").is_file():
        print(f"upscaler weights not found: {pack}/model.safetensors",
              file=sys.stderr)
        return 3
    os.environ["REALESRGAN_MLX_WEIGHTS_DIR"] = str(Path(a.weights_dir))

    img = Image.open(a.input)
    alpha = None
    if img.mode in ("RGBA", "LA", "PA"):
        alpha = img.convert("RGBA").getchannel("A")
        img = img.convert("RGB")
    elif img.mode != "RGB":
        img = img.convert("RGB")

    up = make_upsampler(a.weights, tile=a.tile)
    out = upscale_image(a.input, up, outscale=float(a.scale))
    out_img = Image.fromarray(out)

    if alpha is not None:
        out_img.putalpha(alpha.resize(out_img.size, Image.LANCZOS))
    Path(a.output).parent.mkdir(parents=True, exist_ok=True)
    out_img.save(a.output)
    print(f"upscaled {a.input} -> {a.output} ({out_img.size[0]}x{out_img.size[1]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
