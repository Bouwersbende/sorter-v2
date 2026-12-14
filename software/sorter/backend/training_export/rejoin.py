"""Re-match frames to detections in recorded ``metadata.jsonl`` files.

Recorders before DETECTION_KEEP_S kept only the last 64 detections, so frames
written while the recorder ran behind the camera were recorded as having no
detection although their detection is in the same file. This rewrites each
frame's ``det_t`` and ``pieces`` from the detections, with the rule the
recorder uses now. The strip burned into the videos is not changed; for those
frames the metadata is right and the strip still says "no detection".

    uv run python -m training_export.rejoin training_data_export/runs/<run-id>

The original file is kept beside it as ``metadata.jsonl.orig``.
"""

from __future__ import annotations

import bisect
import json
import os
import sys
from pathlib import Path
from typing import Any

from training_export import strip
from training_export.recorder import DETECTION_KEEP_S


def _detections(path: Path) -> tuple[list[float], list[dict[str, Any]]]:
    found = []
    with open(path, encoding="utf-8") as lines:
        for line in lines:
            if '"detection"' not in line:
                continue
            record = json.loads(line)
            if record.get("type") != "detection":
                continue
            found.append({"t": float(record["t"]), "frame": record.get("frame"), "pieces": record.get("pieces")})
    found.sort(key=lambda detection: detection["t"])
    return [detection["t"] for detection in found], found


def rejoin(path: Path) -> tuple[int, int, int]:
    """Rewrite one metadata.jsonl; returns (frames, with detection before, after)."""
    times, detections = _detections(path)
    widths: dict[str, int] = {}
    frames = before = after = 0
    output = path.with_name(path.name + ".tmp")
    with open(path, encoding="utf-8") as lines, open(output, "w", encoding="utf-8") as out:
        for line in lines:
            record = json.loads(line)
            if record.get("type") == "segment":
                widths[record["video"]] = int(record.get("width") or 1)
            elif record.get("type") == "frame":
                frames += 1
                before += record.get("det_t") is not None
                t = float(record["t"])
                index = bisect.bisect_right(times, t) - 1
                detection = detections[index] if index >= 0 and t - times[index] <= DETECTION_KEEP_S else None
                _data, pieces = strip.payload(channel_id=0, seq=record["seq"], t=t, detection=detection,
                                              width=widths.get(record["video"], 1))
                record["det_t"] = detection["t"] if detection is not None else None
                record["pieces"] = pieces
                after += detection is not None
                line = json.dumps(record, separators=(",", ":"), default=str) + "\n"
            out.write(line)
    original = path.with_name(path.name + ".orig")
    if not original.exists():
        os.link(path, original)
    os.replace(output, path)
    return frames, before, after


def main(arguments: list[str]) -> int:
    if not arguments:
        print(__doc__)
        return 2
    for argument in arguments:
        root = Path(argument)
        paths = [root] if root.is_file() else sorted(root.glob("**/metadata.jsonl"))
        if not paths:
            print(f"{root}: no metadata.jsonl found")
        for path in paths:
            frames, before, after = rejoin(path)
            print(f"{path}: {frames} frames, with a detection {before} before, {after} now")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
