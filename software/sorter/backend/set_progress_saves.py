"""Saved set progress runs, one JSON file per save.

A run is one pass of real sets through the machine: say a second box of
75355. Its counts (sorted, counted by hand, moved) are saved here under a name
the operator picks, so the progress can be reset for the next box and the
first one loaded again later to finish its missing pieces.

The files live in ``set_progress_saves/`` next to ``local_state.sqlite``, apart
from the database on purpose: losing or resetting the database leaves the saves
alone, and a save can be copied off the machine as a plain file. Each file is
written to a temporary file first, synced, then renamed over the old one, so a
crash or power cut leaves either the old save or the new one, never half.

This module only reads and writes files. What goes in a save, and when it is
written, is up to ``SetProgressTracker`` (set_progress.py).
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SAVES_DIR_ENV = "SET_PROGRESS_SAVES_DIR"
FORMAT_VERSION = 1
NAME_MAX_LENGTH = 120
_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_SLUG_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_SLUG_MAX_LENGTH = 60
# An imported file larger than this is not a save.
IMPORT_MAX_BYTES = 5 * 1024 * 1024
_lock = threading.Lock()


def saves_dir() -> Path:
    env_path = os.getenv(SAVES_DIR_ENV)
    if isinstance(env_path, str) and env_path.strip():
        return Path(env_path).expanduser()
    import db

    return db.local_state_db_path().parent / "set_progress_saves"


def auto_name(at: float | None = None) -> str:
    return time.strftime("Auto-save %Y-%m-%d %H:%M", time.localtime(at if at is not None else time.time()))


def clean_name(name: Any) -> str:
    """A save's name, trimmed; raises ValueError when there is nothing left."""
    cleaned = " ".join(str(name or "").split())[:NAME_MAX_LENGTH]
    if not cleaned:
        raise ValueError("A save needs a name")
    return cleaned


def _check_id(save_id: Any) -> str:
    if not isinstance(save_id, str) or not _ID_PATTERN.match(save_id):
        raise KeyError(save_id)
    return save_id


def file_name(data: dict[str, Any]) -> str:
    """The save's file name: its name, the day and time it started, and its id,
    as in "75355-customer-box-2_2026-11-18_1432_<id>.json". The name part
    follows a rename; the id at the end is what the machine finds it by."""
    slug = _SLUG_UNSAFE.sub("-", str(data.get("name") or "")).strip("-._")[:_SLUG_MAX_LENGTH].strip("-._")
    started = time.strftime("%Y-%m-%d_%H%M", time.localtime(float(data.get("created_at") or 0.0)))
    return f"{slug or 'save'}_{started}_{data['id']}.json"


def _files(save_id: str) -> list[Path]:
    """Every file of a save, the newest first. Two only when a crash came
    between writing a renamed file and removing the old one."""
    folder = saves_dir()
    if not folder.is_dir():
        return []
    files = [
        path
        for path in folder.glob(f"*{save_id}.json")
        if path.stem == save_id or path.stem.endswith(f"_{save_id}")
    ]
    return sorted(files, key=lambda path: path.stat().st_mtime, reverse=True)


def _write(data: dict[str, Any]) -> None:
    """Write a save under its file name, then remove its files under any
    other name (from before a rename). Call with _lock held."""
    target = saves_dir() / file_name(data)
    _write_atomic(target, data)
    for path in _files(data["id"]):
        if path != target:
            try:
                path.unlink()
            except OSError as exc:
                logger.warning("Removing the old set progress save file %s failed: %s", path.name, exc)


def _write_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("Skipping unreadable set progress save %s: %s", path.name, exc)
        return None
    save_id = data.get("id") if isinstance(data, dict) else None
    if (
        not isinstance(save_id, str)
        or not _ID_PATTERN.match(save_id)
        or not (path.stem == save_id or path.stem.endswith(f"_{save_id}"))
    ):
        logger.warning("Skipping set progress save %s: not a save file", path.name)
        return None
    return data


def _meta(data: dict[str, Any]) -> dict[str, Any]:
    """A save without its counts: what the list of saves shows."""
    return {key: value for key, value in data.items() if key != "progress"}


def get(save_id: str) -> dict[str, Any]:
    """The whole save, counts too. Raises KeyError when there is none."""
    for path in _files(_check_id(save_id)):
        data = _read(path)
        if data is not None:
            return data
    raise KeyError(save_id)


def meta(save_id: str) -> dict[str, Any]:
    """A save without its counts. Raises KeyError when there is none."""
    return _meta(get(save_id))


def exists(save_id: str | None) -> bool:
    try:
        return bool(_files(_check_id(save_id)))
    except KeyError:
        return False


def list_saves() -> list[dict[str, Any]]:
    """Every save, without its counts, the most recently updated first."""
    folder = saves_dir()
    if not folder.is_dir():
        return []
    by_id: dict[str, dict[str, Any]] = {}
    for path in folder.glob("*.json"):
        data = _read(path)
        if data is None:
            continue
        known = by_id.get(data["id"])
        if known is None or float(data.get("updated_at") or 0.0) > float(known.get("updated_at") or 0.0):
            by_id[data["id"]] = data
    saves = sorted(by_id.values(), key=lambda data: float(data.get("updated_at") or 0.0), reverse=True)
    return [_meta(data) for data in saves]


def create(
    *, name: str, auto_named: bool, artifact_hash: str, progress: dict[str, Any], summary: dict[str, Any]
) -> dict[str, Any]:
    now = time.time()
    data = {
        "format": FORMAT_VERSION,
        "id": uuid.uuid4().hex,
        "name": clean_name(name),
        "auto_named": auto_named,
        "created_at": now,
        "updated_at": now,
        "artifact_hash": artifact_hash,
        "progress": progress,
        "summary": summary,
    }
    with _lock:
        _write(data)
    return _meta(data)


def update_progress(
    save_id: str, *, artifact_hash: str, progress: dict[str, Any], summary: dict[str, Any]
) -> dict[str, Any]:
    """Write new counts into a save. Raises KeyError when it is gone."""
    with _lock:
        data = get(save_id)
        data.update(
            artifact_hash=artifact_hash,
            progress=progress,
            summary=summary,
            updated_at=time.time(),
        )
        _write(data)
    return _meta(data)


def rename(save_id: str, name: str) -> dict[str, Any]:
    """Rename a save, its file too."""
    with _lock:
        data = get(save_id)
        data["name"] = clean_name(name)
        data["auto_named"] = False
        _write(data)
    return _meta(data)


def delete(save_id: str) -> None:
    with _lock:
        files = _files(_check_id(save_id))
        if not files:
            raise KeyError(save_id)
        for path in files:
            path.unlink(missing_ok=True)


def _counts(value: Any) -> dict[str, dict[str, Any]]:
    """A save's {set: {part: count}} map, or ValueError."""
    if not isinstance(value, dict) or not all(
        isinstance(parts, dict) and all(isinstance(key, str) for key in parts) for parts in value.values()
    ):
        raise ValueError("Its counts are not in the shape of a set progress save")
    return value


def import_save(data: Any) -> dict[str, Any]:
    """Add a save file from elsewhere (a copy taken off this machine or
    another one). It keeps its id unless a save here already has it; then it
    comes in as a copy, its name ending in "(imported)". Raises ValueError
    when it is not a save file."""
    if not isinstance(data, dict) or not isinstance(data.get("progress"), dict):
        raise ValueError("That file is not a set progress save")
    snapshot = data["progress"]
    progress = _counts(snapshot.get("progress") or {})
    by_hand = _counts(snapshot.get("by_hand") or {})
    raw_summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    try:
        sets = [
            {
                "id": str(s["id"]),
                "set_num": str(s.get("set_num") or s["id"]),
                "name": str(s.get("name") or s.get("set_num") or s["id"]),
                "found": int(s.get("found") or 0),
                "needed": int(s.get("needed") or 0),
            }
            for s in raw_summary.get("sets") or []
            if isinstance(s, dict)
        ]
    except (KeyError, TypeError, ValueError):
        raise ValueError("Its summary is not in the shape of a set progress save") from None
    if not sets and not progress and not by_hand:
        raise ValueError("That save has no sets in it")
    summary = {
        "found": sum(s["found"] for s in sets),
        "needed": sum(s["needed"] for s in sets),
        "sets": sets,
    }
    now = time.time()

    def stamp(value: Any) -> float:
        return float(value) if isinstance(value, (int, float)) and 0 < value <= now + 86400 else now

    name = clean_name(data.get("name") or "Imported run")
    with _lock:
        save_id = data.get("id")
        if not isinstance(save_id, str) or not _ID_PATTERN.match(save_id) or exists(save_id):
            if isinstance(save_id, str) and exists(save_id):
                name = clean_name(f"{name} (imported)")
            save_id = uuid.uuid4().hex
        imported = {
            "format": FORMAT_VERSION,
            "id": save_id,
            "name": name,
            "auto_named": bool(data.get("auto_named")),
            "created_at": stamp(data.get("created_at")),
            "updated_at": stamp(data.get("updated_at")),
            "imported_at": now,
            "artifact_hash": str(data.get("artifact_hash") or ""),
            "progress": {"progress": progress, "by_hand": by_hand},
            "summary": summary,
        }
        _write(imported)
    return _meta(imported)
