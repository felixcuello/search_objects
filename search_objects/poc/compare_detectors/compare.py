"""Compare the local OWLv2 detector with an OpenAI vision model on the sample photos.

For every photo in app/static/samples it:
  1. runs the local detector (app/services/detector.py) and times it,
  2. asks an OpenAI vision model for the same objects, with the same label list, and times it,
  3. matches both result sets by label and IoU, and
  4. saves one side-by-side image per photo plus a summary.json and a printed table.

Run it from the search_objects/ folder (needs torch/transformers for OWLv2 and an OPENAI_API_KEY):

    python poc/compare_detectors/compare.py
    python poc/compare_detectors/compare.py --model gpt-4.1 --samples comedor living
    python poc/compare_detectors/compare.py --skip-local --model <another-model>   # cheap: OpenAI only
    python poc/compare_detectors/compare.py --skip-local          # only the OpenAI side
    python poc/compare_detectors/compare.py --skip-openai         # only OWLv2 (no API key needed)

Results go to poc/compare_detectors/output/ (git-ignored). Each OpenAI call costs money:
the script prints the tokens used, so multiply them by the tariff of the model you chose.
"""

import argparse
import base64
import importlib.util
import io
import json
import os
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]  # the search_objects/ folder
SAMPLES_DIR = ROOT / "app" / "static" / "samples"
DETECTOR_FILE = ROOT / "app" / "services" / "detector.py"
OUTPUT_DIR = Path(__file__).resolve().parent / "output"

DEFAULT_MODEL = os.environ.get("COMPARE_OPENAI_MODEL", "gpt-4.1-mini")
MATCH_IOU = 0.5  # two boxes with the same label and at least this IoU count as the same object
COLORS = {"local": (230, 60, 60), "openai": (40, 110, 230)}


def load_detector_module():
    """Load services/detector.py by path, so the Flask app (and its database) is not imported."""
    spec = importlib.util.spec_from_file_location("detector_under_test", DETECTOR_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- OpenAI detector

PROMPT = """You are an object detector for photos of interiors (kitchens, living rooms, etc.).
Find every instance of the objects listed below. Use ONLY these labels, written exactly as given:
{labels}

For each instance return a tight bounding box (it must hug the visible object, not the surrounding area)
in INTEGER coordinates from 0 to 1000 relative to the image: x grows to the right and y grows downward,
with (0, 0) at the top-left corner and (1000, 1000) at the bottom-right corner, whatever the image shape.

Reply with JSON only, in this shape:
{{"objects": [{{"label": "<one of the labels>", "confidence": <0.0-1.0>,
"xmin": <int>, "ymin": <int>, "xmax": <int>, "ymax": <int>}}]}}
If the same kind of object appears several times, return one entry per instance.
Do not return objects that are not in the list."""


def detect_openai(
    image: Image.Image, labels: list[str], model: str, detail: str = "high"
) -> tuple[list[dict], dict]:
    """Ask the model for boxes. Returns (objects in pixels, usage dict)."""
    from openai import OpenAI

    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=88)
    data_uri = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    response = OpenAI().chat.completions.create(
        model=model,
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": PROMPT.format(labels="\n".join(f"- {l}" for l in labels))},
                    {"type": "image_url", "image_url": {"url": data_uri, "detail": detail}},
                ],
            }
        ],
    )
    usage = response.usage
    usage_info = {
        "input_tokens": getattr(usage, "prompt_tokens", None),
        "output_tokens": getattr(usage, "completion_tokens", None),
    }
    return parse_openai_objects(response.choices[0].message.content, image.size, labels), usage_info


def parse_openai_objects(text: str, size: tuple[int, int], labels: list[str]) -> list[dict]:
    """Turn the model's JSON into pixel boxes; drop unknown labels and degenerate boxes."""
    width, height = size
    scale = 1000.0  # the prompt asks for integers from 0 to 1000
    try:
        raw = json.loads(text).get("objects", [])
    except (json.JSONDecodeError, AttributeError):
        return []
    objects = []
    for item in raw:
        try:
            label = item["label"]
            xmin, xmax = sorted((float(item["xmin"]), float(item["xmax"])))
            ymin, ymax = sorted((float(item["ymin"]), float(item["ymax"])))
        except (KeyError, TypeError, ValueError):
            continue
        if label not in labels:
            continue
        box = {
            "xmin": int(max(0.0, xmin) / scale * width),
            "ymin": int(max(0.0, ymin) / scale * height),
            "xmax": int(min(scale, xmax) / scale * width),
            "ymax": int(min(scale, ymax) / scale * height),
        }
        if box["xmax"] - box["xmin"] < 2 or box["ymax"] - box["ymin"] < 2:
            continue
        confidence = item.get("confidence")
        objects.append(
            {
                "code": label,
                "confidence": round(float(confidence), 3) if isinstance(confidence, (int, float)) else None,
                "box": box,
            }
        )
    return objects


# --------------------------------------------------------------------------- comparison

def iou(a: dict, b: dict) -> float:
    inter_w = min(a["xmax"], b["xmax"]) - max(a["xmin"], b["xmin"])
    inter_h = min(a["ymax"], b["ymax"]) - max(a["ymin"], b["ymin"])
    if inter_w <= 0 or inter_h <= 0:
        return 0.0
    inter = inter_w * inter_h
    area = lambda r: (r["xmax"] - r["xmin"]) * (r["ymax"] - r["ymin"])
    return inter / (area(a) + area(b) - inter)


def match_objects(local: list[dict], other: list[dict]) -> dict:
    """Greedy one-to-one matching by label and IoU, best pairs first."""
    pairs = sorted(
        (
            (iou(l["box"], o["box"]), i, j)
            for i, l in enumerate(local)
            for j, o in enumerate(other)
            if l["code"] == o["code"]
        ),
        reverse=True,
    )
    used_local, used_other, ious = set(), set(), []
    for value, i, j in pairs:
        if value < MATCH_IOU:
            break
        if i in used_local or j in used_other:
            continue
        used_local.add(i)
        used_other.add(j)
        ious.append(value)
    return {
        "matched": len(ious),
        "only_local": len(local) - len(ious),
        "only_openai": len(other) - len(ious),
        "mean_iou": round(sum(ious) / len(ious), 3) if ious else None,
    }


def draw(image: Image.Image, objects: list[dict], color: tuple, title: str) -> Image.Image:
    canvas = image.copy()
    painter = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()
    line = max(2, image.width // 400)
    for obj in objects:
        b = obj["box"]
        painter.rectangle([b["xmin"], b["ymin"], b["xmax"], b["ymax"]], outline=color, width=line)
        text = obj["code"] if obj["confidence"] is None else f"{obj['code']} {obj['confidence']:.2f}"
        painter.text((b["xmin"] + 3, b["ymin"] + 3), text, fill=color, font=font)
    painter.rectangle([0, 0, image.width, 18], fill=(0, 0, 0))
    painter.text((5, 3), title, fill=(255, 255, 255), font=font)
    return canvas


def side_by_side(image, local, openai_objects, title_local, title_openai) -> Image.Image:
    left = draw(image, local, COLORS["local"], title_local)
    right = draw(image, openai_objects, COLORS["openai"], title_openai)
    canvas = Image.new("RGB", (left.width + right.width, left.height))
    canvas.paste(left, (0, 0))
    canvas.paste(right, (left.width, 0))
    return canvas


# --------------------------------------------------------------------------- main

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"OpenAI vision model (default {DEFAULT_MODEL})")
    parser.add_argument(
        "--detail", default="high", choices=["low", "high", "auto"],
        help="image detail sent to OpenAI (default high: more tokens, finer boxes)",
    )
    parser.add_argument("--samples", nargs="*", help="sample ids to run (default: all of static/samples)")
    parser.add_argument("--threshold", type=float, default=0.3, help="OWLv2 score threshold (default 0.3)")
    parser.add_argument("--skip-local", action="store_true")
    parser.add_argument("--skip-openai", action="store_true")
    args = parser.parse_args()

    if not args.skip_openai and not os.environ.get("OPENAI_API_KEY"):
        print("OPENAI_API_KEY is not set (use --skip-openai to run only the local detector).")
        return 1

    detector = None if args.skip_local else load_detector_module()
    labels = list(
        detector.FURNITURE_LABELS if detector else load_detector_module().FURNITURE_LABELS
    )

    photos = sorted(SAMPLES_DIR.glob("*.jpg"))
    if args.samples:
        photos = [p for p in photos if p.stem in args.samples]
    if not photos:
        print(f"No sample photos found in {SAMPLES_DIR}")
        return 1

    out_dir = OUTPUT_DIR / args.model.replace("/", "_")  # one folder per model, runs do not overwrite
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for photo in photos:
        image = Image.open(photo).convert("RGB")
        row = {"sample": photo.stem, "size": list(image.size)}

        local, openai_objects = [], []
        if detector:
            started = time.perf_counter()
            local = detector.detect_objects(image, threshold=args.threshold)
            row["local_seconds"] = round(time.perf_counter() - started, 2)
            row["local_count"] = len(local)
        if not args.skip_openai:
            started = time.perf_counter()
            openai_objects, usage = detect_openai(image, labels, args.model, args.detail)
            row["openai_seconds"] = round(time.perf_counter() - started, 2)
            row["openai_count"] = len(openai_objects)
            row["openai_usage"] = usage
        if detector and not args.skip_openai:
            row["match"] = match_objects(local, openai_objects)

        title_local = f"OWLv2 local: {len(local)} objects" + (
            f", {row['local_seconds']}s" if "local_seconds" in row else ""
        )
        title_openai = f"{args.model}: {len(openai_objects)} objects" + (
            f", {row['openai_seconds']}s" if "openai_seconds" in row else ""
        )
        side_by_side(image, local, openai_objects, title_local, title_openai).save(
            out_dir / f"{photo.stem}.jpg", quality=90
        )
        row["local"] = local
        row["openai"] = openai_objects
        rows.append(row)
        print(f"done {photo.stem}", flush=True)

    (out_dir / "summary.json").write_text(
        json.dumps({"model": args.model, "detail": args.detail, "rows": rows}, indent=2)
    )
    print_table(rows, args.model)
    print(f"\nImages and summary.json saved in {out_dir}")
    return 0


def print_table(rows: list[dict], model: str) -> None:
    print(f"\n{'sample':<20}{'local':>7}{'openai':>8}{'match':>7}{'only L':>8}{'only O':>8}{'IoU':>7}"
          f"{'t local':>9}{'t openai':>10}{'tokens in/out':>16}")
    for r in rows:
        m = r.get("match", {})
        usage = r.get("openai_usage", {})
        print(
            f"{r['sample']:<20}{r.get('local_count', '-'):>7}{r.get('openai_count', '-'):>8}"
            f"{m.get('matched', '-'):>7}{m.get('only_local', '-'):>8}{m.get('only_openai', '-'):>8}"
            f"{str(m.get('mean_iou', '-')):>7}{str(r.get('local_seconds', '-')):>9}"
            f"{str(r.get('openai_seconds', '-')):>10}"
            f"{str(usage.get('input_tokens', '-')) + '/' + str(usage.get('output_tokens', '-')):>16}"
        )
    totals = [r["openai_usage"] for r in rows if "openai_usage" in r]
    if totals:
        tin = sum(u["input_tokens"] or 0 for u in totals)
        tout = sum(u["output_tokens"] or 0 for u in totals)
        n = len(totals)
        print(f"\n{model}: {tin} input / {tout} output tokens in {n} photos "
              f"(avg {tin // n} in / {tout // n} out per photo).")
        print("Multiply the averages by your model's price per token to get the cost per detection.")
    print("Legend: match = same label and IoU >= 0.5; only L / only O = found by just one side.")


if __name__ == "__main__":
    sys.exit(main())
