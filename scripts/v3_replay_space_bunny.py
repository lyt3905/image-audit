"""Replay the five reviewed Space-Bunny selections locally, without a model gateway."""
import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image

from mye_c_automation.watermark_engine import eraser

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "docs/v3/space-bunny-lama/cases.json"


def replay(case, output, verify):
    source = ROOT / case["source"]
    if hashlib.sha256(source.read_bytes()).hexdigest() != case["source_sha256"]:
        raise ValueError(f"Source changed for {case['id']}")
    original = eraser.read_rgb(source)
    height, width = original.shape[:2]
    boxes = []
    for selection in case["remove"]:
        x0, y0, x1, y1 = selection["quad"]
        # The five cached responses use inclusive xyxy on a 0–1000 canvas.
        boxes.append([round(x0*(width-1)/1000), round(y0*(height-1)/1000),
                      round(x1*(width-1)/1000)+1, round(y1*(height-1)/1000)+1])

    directory = output / case["id"]
    directory.mkdir()
    cached = {}
    for variant, ids in (("all", range(1, len(boxes)+1)), ("confirmed", case["confirmed"])):
        ids = tuple(ids)
        if ids not in cached:
            restored = original
            if ids:
                result = eraser.repair(original, regions=[boxes[i-1] for i in ids],
                                       backend="lama", mask_mode="expanded", expansion_radius=4,
                                       strategy="crop", context=32)
                if result.metrics["outside_changed"]:
                    raise ValueError("Modified pixels outside the repair mask")
                restored = result.image
            cached[ids] = restored
        image = cached[ids]
        if verify and hashlib.sha256(image.tobytes()).hexdigest() != case["expected"][variant]:
            raise ValueError(f"Pixel mismatch for {case['id']} / {variant}")
        Image.fromarray(image).save(directory / (variant+".png"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New directory for the replayed images.")
    parser.add_argument("--verify", action="store_true", help="Compare decoded RGB hashes with the approved run.")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output directory.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent) as temp:
        staging = Path(temp) / "results"
        staging.mkdir()
        for case in json.loads(MANIFEST.read_text(encoding="utf8"))["cases"]:
            replay(case, staging, args.verify)
        staging.rename(args.output)
    print(args.output)


if __name__ == "__main__":
    main()
