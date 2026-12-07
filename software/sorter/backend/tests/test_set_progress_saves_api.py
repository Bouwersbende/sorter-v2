"""The saved runs routes: save, load, rename, delete, and a reset that saves
the run and empties the bins."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import server.api as api
import server.shared_state as shared_state
from server.routers import bins
from set_progress import SetProgressTracker

class _Logger:
    def info(self, *_args) -> None:
        pass

    debug = warning = error = info


INVENTORIES = {
    "set_75355": {"set_num": "75355", "name": "X-Wing", "parts": [
        {"part_num": "3001", "color_id": "5", "quantity": 3},
    ]},
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_STATE_DB_PATH", str(tmp_path / "local_state.sqlite"))
    cleared: list[str] = []
    monkeypatch.setattr(bins, "clear_bin_contents", lambda *, scope: cleared.append(scope) or {})
    monkeypatch.setattr(api, "getSetProgressSyncWorker", lambda: SimpleNamespace(notify=lambda: None))
    tracker = SetProgressTracker(INVENTORIES, "hash")
    monkeypatch.setattr(shared_state, "gc_ref", SimpleNamespace(set_progress_tracker=tracker, logger=_Logger()))
    test_client = TestClient(api.app)
    test_client.tracker = tracker
    test_client.cleared = cleared
    return test_client


def test_save_reset_load_rename_delete(client):
    client.tracker.record("3001", "5", "set_75355")
    saved = client.post("/api/set-progress/saves", json={"name": "box 1"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["message"] == 'Saved as "box 1".'

    reset = client.post("/api/set-progress/reset").json()
    assert reset["progress"]["overall_found"] == 0
    assert reset["progress"]["active_save_id"] is None
    assert reset["message"].startswith('Saved "box 1"')
    assert client.cleared == ["all"]

    listing = client.get("/api/set-progress/saves").json()
    assert [(s["name"], s["loadable"]) for s in listing["saves"]] == [("box 1", True)]
    save_id = listing["saves"][0]["id"]

    loaded = client.post(f"/api/set-progress/saves/{save_id}/load").json()
    assert loaded["progress"]["overall_found"] == 1
    assert loaded["progress"]["active_save_id"] == save_id

    assert client.delete(f"/api/set-progress/saves/{save_id}").status_code == 409  # loaded now
    renamed = client.patch(f"/api/set-progress/saves/{save_id}", json={"name": "box one"})
    assert renamed.json()["name"] == "box one"
    assert client.patch(f"/api/set-progress/saves/{save_id}", json={"name": " "}).status_code == 400

    client.post("/api/set-progress/reset")
    assert client.delete(f"/api/set-progress/saves/{save_id}").status_code == 200
    assert client.get("/api/set-progress/saves").json()["saves"] == []
    assert client.post(f"/api/set-progress/saves/{save_id}/load").status_code == 404
    assert client.post("/api/set-progress/saves/nonsense/load").status_code == 404


def test_download_then_import_loads_it(client):
    client.tracker.record("3001", "5", "set_75355")
    save_id = client.post("/api/set-progress/saves", json={"name": "box 1"}).json()["progress"]["active_save_id"]
    file = client.get(f"/api/set-progress/saves/{save_id}/file")
    assert file.status_code == 200
    assert f'filename="box-1_' in file.headers["content-disposition"]

    client.post("/api/set-progress/reset")
    client.delete(f"/api/set-progress/saves/{save_id}")
    imported = client.post("/api/set-progress/saves/import", content=file.content).json()
    assert imported["message"] == 'Imported and loaded "box 1".'
    assert imported["progress"]["overall_found"] == 1
    assert imported["progress"]["active_save_id"] == save_id

    assert client.post("/api/set-progress/saves/import", content=b"not json").status_code == 400
    assert client.post("/api/set-progress/saves/import", content=b"{}").status_code == 400


def test_empty_other_bins_empties_only_the_bins_that_are_no_sets(client, monkeypatch):
    layout = [[[["set_75355"], ["misc"]], [["overig"], []]]]
    monkeypatch.setattr(bins, "_current_bin_categories", lambda: layout)
    monkeypatch.setattr(bins, "get_bin_contents", lambda: {"bins": [
        {"layer_index": 0, "section_index": 0, "bin_index": 1, "piece_count": 4, "items": []},
        {"layer_index": 0, "section_index": 1, "bin_index": 0, "piece_count": 6, "items": []},
    ]})
    emptied: list[tuple] = []
    monkeypatch.setattr(
        bins, "clear_bin_contents",
        lambda **kw: emptied.append((kw["scope"], kw["layer_index"], kw["section_index"], kw["bin_index"])),
    )
    preview = client.post("/api/set-progress/empty-other-bins?dry_run=true").json()
    assert [(b["category_ids"], b["piece_count"]) for b in preview["bins"]] == [(["misc"], 4), (["overig"], 6)]
    assert emptied == []

    done = client.post("/api/set-progress/empty-other-bins").json()
    assert emptied == [("bin", 0, 0, 1), ("bin", 0, 1, 0)]
    assert "10 pieces" in done["message"]
