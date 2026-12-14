import json
import os

import pytest

import set_progress
import set_progress_saves
from set_progress import SetProgressTracker


@pytest.fixture
def stored(monkeypatch):
    state: dict = {"value": None}
    monkeypatch.setattr(set_progress, "get_set_progress_state", lambda: state["value"])
    monkeypatch.setattr(set_progress, "set_set_progress_state", lambda data: state.update(value=data))
    return state


INVENTORIES = {
    "set_75355": {"set_num": "75355", "name": "X-Wing", "parts": [
        {"part_num": "3001", "color_id": "5", "quantity": 3},
        {"part_num": "3002", "color_id": "1", "quantity": 2},
    ]},
}
OTHER_INVENTORIES = {
    "set_10300": {"set_num": "10300", "name": "DeLorean", "parts": [
        {"part_num": "3001", "color_id": "5", "quantity": 1},
    ]},
}


def found(tracker):
    return tracker.get_progress()["overall_found"]


def test_first_count_makes_an_auto_save_with_the_counts(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    assert set_progress_saves.list_saves() == []
    tracker.record("3001", "5", "set_75355")

    saves = set_progress_saves.list_saves()
    assert len(saves) == 1
    assert saves[0]["name"].startswith("Auto-save ")
    assert saves[0]["auto_named"] is True
    assert saves[0]["summary"]["found"] == 1
    assert tracker.active_save_id == saves[0]["id"]
    assert stored["value"]["active_save_id"] == saves[0]["id"]


def test_two_boxes_of_the_same_set_switch_back_and_forth(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    tracker.record("3001", "5", "set_75355")
    tracker.count_by_hand("set_75355", "3002", "1", 1, "elsewhere")
    first = tracker.save_run("75355 box 1")

    saved = tracker.start_new_run()
    assert saved["id"] == first["id"]
    assert found(tracker) == 0
    assert tracker.active_save_id is None

    tracker.record("3001", "5", "set_75355")
    tracker.record("3001", "5", "set_75355")
    second = tracker.save_run("75355 box 2")
    assert second["id"] != first["id"]

    loaded, left = tracker.switch_to(first["id"])
    assert loaded["name"] == "75355 box 1"
    assert left["id"] == second["id"]
    parts = {p["part_num"]: p for p in tracker.get_progress()["sets"][0]["parts"]}
    assert (parts["3001"]["quantity_sorted"], parts["3002"]["quantity_by_hand"]) == (1, 1)

    tracker.switch_to(second["id"])
    assert found(tracker) == 2
    assert {s["name"] for s in set_progress_saves.list_saves()} == {"75355 box 1", "75355 box 2"}


def test_switching_writes_the_latest_counts_of_the_run_left(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    first = tracker.save_run("box 1")
    tracker.start_new_run()
    tracker.save_run("box 2")
    tracker.switch_to(first["id"])
    tracker.record("3001", "5", "set_75355")  # within the throttle: file not written yet
    tracker.record("3001", "5", "set_75355")
    assert set_progress_saves.get(first["id"])["summary"]["found"] < 2
    tracker.start_new_run()
    assert set_progress_saves.get(first["id"])["summary"]["found"] == 2


def test_naming_an_auto_save_renames_it(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    tracker.record("3001", "5", "set_75355")
    auto_id = tracker.active_save_id
    named = tracker.save_run("  customer   box ")
    assert named["id"] == auto_id
    assert named["name"] == "customer box"
    assert named["auto_named"] is False
    with pytest.raises(ValueError):
        tracker.save_run("   ")


def test_a_reset_with_nothing_counted_makes_no_save(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    assert tracker.start_new_run() is None
    assert set_progress_saves.list_saves() == []


def test_a_save_for_other_sets_does_not_load(stored):
    other = SetProgressTracker(OTHER_INVENTORIES, "other")
    other_save = other.save_run("DeLorean")
    tracker = SetProgressTracker(INVENTORIES, "hash")
    with pytest.raises(ValueError, match="10300"):
        tracker.switch_to(other_save["id"])
    with pytest.raises(KeyError):
        tracker.switch_to("0" * 32)
    with pytest.raises(KeyError):
        tracker.switch_to("../escape")


def test_the_run_survives_losing_local_state(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    tracker.record("3001", "5", "set_75355")
    saved = tracker.save_run("box 1")
    stored["value"] = None  # the database is gone
    fresh = SetProgressTracker(INVENTORIES, "hash")
    assert found(fresh) == 0
    fresh.switch_to(saved["id"])
    assert found(fresh) == 1


def test_files_are_plain_json_and_a_broken_one_is_skipped(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    saved = tracker.save_run("box 1")
    folder = set_progress_saves.saves_dir()
    data = json.loads((folder / set_progress_saves.file_name(saved)).read_text())
    assert data["name"] == "box 1" and "progress" in data
    (folder / ("f" * 32 + ".json")).write_text("{not json")
    assert [s["id"] for s in set_progress_saves.list_saves()] == [saved["id"]]
    assert not [name for name in os.listdir(folder) if name.endswith(".tmp")]


def test_rename_and_delete(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    saved = tracker.save_run("box 1")
    assert set_progress_saves.rename(saved["id"], "box one")["name"] == "box one"
    set_progress_saves.delete(saved["id"])
    assert set_progress_saves.list_saves() == []
    with pytest.raises(KeyError):
        set_progress_saves.delete(saved["id"])


def test_the_file_is_named_after_the_save_and_follows_a_rename(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    saved = tracker.save_run("75355 customer box/2")
    folder = set_progress_saves.saves_dir()
    [path] = list(folder.glob("*.json"))
    assert path.name.startswith("75355-customer-box-2_20")
    assert path.name.endswith(f"_{saved['id']}.json")

    tracker.save_run("box two")
    [path] = list(folder.glob("*.json"))
    assert path.name.startswith("box-two_")
    assert set_progress_saves.get(saved["id"])["name"] == "box two"
    tracker.record("3001", "5", "set_75355")
    tracker.flush()
    assert [p.name for p in folder.glob("*.json")] == [path.name]


def test_a_crash_between_rename_and_cleanup_shows_the_save_once(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    saved = tracker.save_run("box 1")
    folder = set_progress_saves.saves_dir()
    [path] = list(folder.glob("*.json"))
    (folder / f"older-name_{saved['id']}.json").write_text(path.read_text())
    assert [s["id"] for s in set_progress_saves.list_saves()] == [saved["id"]]
    set_progress_saves.delete(saved["id"])
    assert list(folder.glob("*.json")) == []


def test_import_a_save_from_elsewhere_and_load_it(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    tracker.record("3001", "5", "set_75355")
    tracker.count_by_hand("set_75355", "3002", "1", 1, "elsewhere")
    saved = tracker.save_run("box 1")
    exported = set_progress_saves.get(saved["id"])
    set_progress_saves.delete(saved["id"])
    tracker.reset()

    imported = set_progress_saves.import_save(exported)
    assert (imported["id"], imported["name"]) == (saved["id"], "box 1")
    tracker.switch_to(imported["id"])
    assert found(tracker) == 2

    copy = set_progress_saves.import_save(exported)  # the same file again
    assert copy["id"] != saved["id"]
    assert copy["name"] == "box 1 (imported)"
    assert len(set_progress_saves.list_saves()) == 2


@pytest.mark.parametrize("bad", [
    [], "text", {"name": "x"}, {"progress": {"progress": ["nope"]}},
    {"progress": {"progress": {}}, "summary": {"sets": [{"name": "no id"}]}},
    {"progress": {}, "summary": {}},
])
def test_import_refuses_what_is_not_a_save(stored, bad):
    with pytest.raises(ValueError):
        set_progress_saves.import_save(bad)
    assert set_progress_saves.list_saves() == []
