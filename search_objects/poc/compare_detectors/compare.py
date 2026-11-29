"""Compare the local OWLv2 detector with a remote detector on the sample photos.

The remote side is an OpenAI vision model (--remote openai, the default) or a detector hosted
on Replicate (--remote replicate, default model c-barron/owlv2).

For every photo in app/static/samples it:
  1. runs the local detector (app/services/detector.py) and times it,
  2. asks an OpenAI vision model for the same objects, with the same label list, and times it,
  3. matches both result sets by label and IoU, and
  4. saves one side-by-side image per photo plus a summary.json and a printed table.

Run it from the search_objects/ folder (needs torch/transformers for OWLv2 and an OPENAI_API_KEY):

    python poc/compare_detectors/compare.py
    python poc/compare_detectors/compare.py --model gpt-4.1 --samples comedor living
    python poc/compare_detectors/compare.py --skip-local --model <another-model>   # cheap: OpenAI only
    python poc/compare_detectors/compare.py --remote replicate      # needs REPLICATE_API_TOKEN
    python poc/compare_detectors/compare.py --remote replicate --skip-local --samples living
    python poc/compare_detectors/compare.py --skip-local          # only the OpenAI side
    python poc/compare_detectors/compare.py --skip-remote         # only OWLv2 (no API key needed)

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
        "only_remote": len(other) - len(ious),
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


# --------------------------------------------------------------------------- Replicate detector

REPLICATE_MODEL = "c-barron/owlv2"
NMS_IOU = 0.5  # the local detector applies NMS at 0.5; the hosted one may not, so we do it here too


def nms(objects: list[dict], threshold: float = NMS_IOU) -> list[dict]:
    """Greedy non-maximum suppression over all labels, like the local detector does."""
    kept = []
    for obj in sorted(objects, key=lambda o: o["confidence"] or 0, reverse=True):
        if all(iou(obj["box"], other["box"]) < threshold for other in kept):
            kept.append(obj)
    return kept


def parse_replicate_objects(output, labels: list[str], size: tuple[int, int]) -> list[dict]:
    """Turn the hosted detector output into the same shape as the local detector.

    The expected output is {"detections": [{"label", "score", "xmin", "ymin", "xmax", "ymax"}]}
    in pixels. Unknown labels are dropped.
    """
    width, height = size
    detections = output.get("detections", []) if isinstance(output, dict) else []
    objects = []
    for item in detections:
        try:
            label = item["label"]
            box = {
                "xmin": int(max(0, float(item["xmin"]))),
                "ymin": int(max(0, float(item["ymin"]))),
                "xmax": int(min(width, float(item["xmax"]))),
                "ymax": int(min(height, float(item["ymax"]))),
            }
            score = round(float(item["score"]), 3)
        except (KeyError, TypeError, ValueError):
            continue
        if label in labels and box["xmax"] > box["xmin"] and box["ymax"] > box["ymin"]:
            objects.append({"code": label, "confidence": score, "box": box})
    return nms(objects)


def detect_replicate(
    image: Image.Image, labels: list[str], model: str, threshold: float
) -> tuple[list[dict], dict]:
    """Run a hosted OWLv2 on Replicate. Returns (objects in pixels, usage dict).

    usage has the seconds Replicate says the model ran (predict_time): multiply it by the price per
    second of the GPU shown on the model page to get the cost. A cold start (the first call after
    the model was idle) can take minutes and is not part of predict_time.
    """
    import replicate

    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=92)
    buffer.name = "image.jpg"
    buffer.seek(0)
    version = replicate.models.get(model).latest_version
    last_error = None
    # The model page examples send "prompts" as a list; if it is rejected, try a comma-separated string.
    for prompts in (labels, ",".join(labels)):
        buffer.seek(0)
        try:
            prediction = replicate.predictions.create(
                version=version,
                input={"image": buffer, "prompts": prompts, "threshold": threshold},
            )
            prediction.wait()
        except Exception as error:  # noqa: BLE001 - show the API message and try the other format
            last_error = error
            continue
        if prediction.status == "succeeded":
            usage = {"predict_seconds": (prediction.metrics or {}).get("predict_time")}
            return parse_replicate_objects(prediction.output, labels, image.size), usage
        last_error = prediction.error
    raise RuntimeError(f"Replicate prediction failed: {last_error}")


# --------------------------------------------------------------------------- main

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--remote", default="openai", choices=["openai", "replicate"],
                        help="which remote detector to compare against the local one (default openai)")
    parser.add_argument("--model", default=None,
                        help=f"model of the remote detector (openai default {DEFAULT_MODEL}, replicate default {REPLICATE_MODEL})")
    parser.add_argument(
        "--detail", default="high", choices=["low", "high", "auto"],
        help="image detail sent to OpenAI (default high: more tokens, finer boxes)",
    )
    parser.add_argument("--samples", nargs="*", help="sample ids to run (default: all of static/samples)")
    parser.add_argument("--threshold", type=float, default=0.3,
                        help="score threshold for OWLv2, local and Replicate (default 0.3)")
    parser.add_argument("--skip-local", action="store_true")
    parser.add_argument("--skip-remote", "--skip-openai", dest="skip_remote", action="store_true")
    args = parser.parse_args()
    args.model = args.model or (DEFAULT_MODEL if args.remote == "openai" else REPLICATE_MODEL)

    if not args.skip_remote:
        needed = "OPENAI_API_KEY" if args.remote == "openai" else "REPLICATE_API_TOKEN"
        if not os.environ.get(needed):
            print(f"{needed} is not set (use --skip-remote to run only the local detector).")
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

    # One folder per remote model, so runs do not overwrite each other.
    out_dir = OUTPUT_DIR / (args.remote + "-" + args.model.replace("/", "_"))
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for photo in photos:
        image = Image.open(photo).convert("RGB")
        row = {"sample": photo.stem, "size": list(image.size)}

        local, remote = [], []
        if detector:
            started = time.perf_counter()
            local = detector.detect_objects(image, threshold=args.threshold)
            row["local_seconds"] = round(time.perf_counter() - started, 2)
            row["local_count"] = len(local)
        if not args.skip_remote:
            started = time.perf_counter()
            if args.remote == "openai":
                remote, usage = detect_openai(image, labels, args.model, args.detail)
            else:
                remote, usage = detect_replicate(image, labels, args.model, args.threshold)
            row["remote_seconds"] = round(time.perf_counter() - started, 2)
            row["remote_count"] = len(remote)
            row["remote_usage"] = usage
        if detector and not args.skip_remote:
            row["match"] = match_objects(local, remote)

        title_local = f"OWLv2 local: {len(local)} objects" + (
            f", {row['local_seconds']}s" if "local_seconds" in row else ""
        )
        title_remote = f"{args.remote} {args.model}: {len(remote)} objects" + (
            f", {row['remote_seconds']}s" if "remote_seconds" in row else ""
        )
        side_by_side(image, local, remote, title_local, title_remote).save(
            out_dir / f"{photo.stem}.jpg", quality=90
        )
        row["local"] = local
        row["remote"] = remote
        rows.append(row)
        print(f"done {photo.stem}", flush=True)

    (out_dir / "summary.json").write_text(
        json.dumps({"remote": args.remote, "model": args.model, "rows": rows}, indent=2)
    )
    print_table(rows, args)
    print(f"\nImages and summary.json saved in {out_dir}")
    return 0


def print_table(rows: list[dict], args) -> None:
    print(f"\n{'sample':<20}{'local':>7}{'remote':>8}{'match':>7}{'only L':>8}{'only R':>8}{'IoU':>7}"
          f"{'t local':>9}{'t remote':>10}")
    for r in rows:
        m = r.get("match", {})
        print(
            f"{r['sample']:<20}{r.get('local_count', '-'):>7}{r.get('remote_count', '-'):>8}"
            f"{m.get('matched', '-'):>7}{m.get('only_local', '-'):>8}{m.get('only_remote', '-'):>8}"
            f"{str(m.get('mean_iou', '-')):>7}{str(r.get('local_seconds', '-')):>9}"
            f"{str(r.get('remote_seconds', '-')):>10}"
        )
    usages = [r["remote_usage"] for r in rows if "remote_usage" in r]
    if usages and args.remote == "openai":
        tin = sum(u["input_tokens"] or 0 for u in usages)
        tout = sum(u["output_tokens"] or 0 for u in usages)
        n = len(usages)
        print(f"\n{args.model}: {tin} input / {tout} output tokens in {n} photos "
              f"(avg {tin // n} in / {tout // n} out per photo).")
        print("Multiply the averages by your model's price per token to get the cost per detection.")
    elif usages:
        seconds = [u["predict_seconds"] for u in usages if u.get("predict_seconds") is not None]
        if seconds:
            print(f"\nReplicate predict_time: avg {sum(seconds) / len(seconds):.2f}s per photo "
                  f"(max {max(seconds):.2f}s).")
            print("Multiply by the price per second of the model's GPU (model page) for the cost per detection.")
            print("The first photo may be slow if the model was cold; t remote includes queue and cold start.")
    print("Legend: match = same label and IoU >= 0.5; only L / only R = found by just one side.")


if __name__ == "__main__":
    sys.exit(main())
