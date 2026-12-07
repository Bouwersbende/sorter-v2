"""C2/C3/C4 training-data export.

Everything for the training export lives in this package. The rest of the
backend touches it only through the small hooks below, and each hook is a
cheap no-op unless an export is running:

* ``main.py`` calls :func:`start` once perception is up.
* ``perception/inference.py`` calls :func:`wants_detections` before it builds
  a detection payload, then :func:`offer_detection`.
* ``machine_investigation.py`` calls :func:`append_event` and :func:`stop`,
  and shows :func:`export_dir` on its status page.

The export is off by default; set ``SORTER_TRAINING_DATA_EXPORT=1`` to record.
While it is off the recorder module is never imported, no FFmpeg is started,
and no camera frames are subscribed. To remove the feature, delete this
package and those call sites.

See ``README.md`` in this directory for the file format.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

_EVENT_KINDS = {
    "track_assigned",
    "track_handover",
    "capture_started",
    "capture_finished",
    "classification_decision",
    "brickognize_response",
}
_manager_lock = threading.Lock()
_manager: Any = None


def enabled() -> bool:
    return os.getenv("SORTER_TRAINING_DATA_EXPORT", "0").strip().lower() in {
        "1", "true", "yes", "on",
    }


def export_dir() -> Path:
    override = os.getenv("SORTER_TRAINING_DATA_EXPORT_PATH")
    if override and override.strip():
        return Path(override).expanduser()
    import db

    return db.local_state_db_path().parent / "training_data_export"


def start(*, camera_service: Any, run_id: str, logger: Any = None) -> None:
    global _manager
    stop()
    if not enabled():
        return
    from training_export.recorder import TrainingVideoExport

    manager = TrainingVideoExport(camera_service, str(run_id), logger)
    if manager.start():
        with _manager_lock:
            _manager = manager


def stop() -> None:
    global _manager
    with _manager_lock:
        manager, _manager = _manager, None
    if manager is not None:
        manager.stop()


def wants_detections(channel_id: int) -> bool:
    manager = _manager
    return manager is not None and manager.records(channel_id)


def offer_detection(channel_id: int, payload: dict[str, Any]) -> None:
    manager = _manager
    if manager is not None:
        manager.offer_detection(channel_id, payload)


def append_event(run_id: str | None, payload: dict[str, Any]) -> None:
    manager = _manager
    if manager is None or payload.get("kind") not in _EVENT_KINDS:
        return
    if run_id is None or str(run_id) == manager.run_id:
        manager.append_event({
            "piece": payload.get("piece_uuid"),
            "kind": payload.get("kind"),
            "t": payload.get("at"),
            "data": payload.get("data"),
        })
