"""Make the textures of an Earth with its water taken away.

usage: python dry_earth.py <assets folder>
Reads nasa_day21k.jpg (land and sea floor shading), nasa_topo21k.jpg (land)
and sss_spec.tif (white where there is sea); writes dry.jpg and sea.png.
"""
import sys
from pathlib import Path

import numpy as np
from PIL import Image

Image.MAX_IMAGE_PIXELS = None
home = Path(sys.argv[1])
wet = Image.open(home / "nasa_day21k.jpg").convert("RGB")
land = Image.open(home / "nasa_topo21k.jpg").convert("RGB")
sea = Image.open(home / "sss_spec.tif").convert("L")
sea.save(home / "sea.png")
sea_big = sea.resize(wet.size, Image.BILINEAR)
deep = np.array([70, 50, 36], dtype=np.float32)
shallow = np.array([176, 142, 104], dtype=np.float32)
out = Image.new("RGB", wet.size)
band = 600
for top in range(0, wet.size[1], band):
    box = (0, top, wet.size[0], min(top + band, wet.size[1]))
    w = np.asarray(wet.crop(box), dtype=np.float32)
    ground = np.asarray(land.crop(box), dtype=np.float32)
    m = np.asarray(sea_big.crop(box), dtype=np.float32)[..., None] / 255.0
    light = (w.mean(axis=2, keepdims=True) - 8.0) / 60.0
    light = np.clip(light, 0.0, 1.0) ** 0.7
    floor = deep + (shallow - deep) * light
    mixed = ground * (1.0 - m) + floor * m
    out.paste(Image.fromarray(np.clip(mixed, 0, 255).astype(np.uint8)), box)
out.save(home / "dry.jpg", quality=92)
small = out.resize((1350, 675))
small.save(home / "dry_preview.jpg", quality=85)
print("dry", out.size)
