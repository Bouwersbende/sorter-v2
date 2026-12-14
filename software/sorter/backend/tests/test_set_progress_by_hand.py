import pytest

import set_progress
from set_progress import SetProgressTracker


@pytest.fixture
def stored(monkeypatch):
    state: dict = {"value": None}
    monkeypatch.setattr(set_progress, "get_set_progress_state", lambda: state["value"])
    monkeypatch.setattr(set_progress, "set_set_progress_state", lambda data: state.update(value=data))
    return state


INVENTORIES = {
    "zakje1": {"set_num": "zakje1", "name": "Zakje 1", "parts": [
        {"part_num": "3001", "color_id": "5", "quantity": 3},
        {"part_num": "3002", "color_id": "-1", "quantity": 1},
    ]},
}


def part(tracker, part_num):
    return next(p for p in tracker.get_progress()["sets"][0]["parts"] if p["part_num"] == part_num)


def test_hand_counts_add_to_sorted_and_fill_the_kit(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    tracker.record("3001", "5", "zakje1")
    tracker.count_by_hand("zakje1", "3001", "5", 1, "bins")
    tracker.count_by_hand("zakje1", "3001", "5", 5, "elsewhere")  # capped at what is still missing

    p = part(tracker, "3001")
    assert (p["quantity_found"], p["quantity_sorted"], p["quantity_moved"], p["quantity_by_hand"]) == (3, 1, 1, 1)
    assert tracker.get_progress()["sets"][0]["total_found"] == 3
    assert tracker.isFull("zakje1", "3001", "5")
    tracker.record("3001", "5", "zakje1")  # a full part takes no more
    assert part(tracker, "3001")["quantity_sorted"] == 1
    with pytest.raises(ValueError):
        tracker.count_by_hand("zakje1", "3001", "5", 1, "elsewhere")


def test_take_back_starts_at_the_named_source_then_takes_sorted(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    tracker.record("3001", "5", "zakje1")
    tracker.count_by_hand("zakje1", "3001", "5", 1, "bins")
    tracker.count_by_hand("zakje1", "3001", "5", 1, "elsewhere")
    tracker.count_by_hand("zakje1", "3001", "5", -2, "elsewhere")

    p = part(tracker, "3001")
    assert (p["quantity_sorted"], p["quantity_by_hand"], p["quantity_moved"]) == (1, 0, 0)
    tracker.count_by_hand("zakje1", "3001", "5", -1, "elsewhere")  # a wrong piece the machine sorted
    p = part(tracker, "3001")
    assert (p["quantity_found"], p["quantity_sorted"]) == (0, 0)
    assert tracker.get_progress()["sets"][0]["total_found"] == 0
    with pytest.raises(ValueError):
        tracker.count_by_hand("zakje1", "3001", "5", -1, "elsewhere")


def test_hand_counts_survive_a_restart_and_go_on_reset(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    tracker.count_by_hand("zakje1", "3002", "-1", 1, "bins")

    restored = SetProgressTracker(INVENTORIES, "hash")
    assert part(restored, "3002")["quantity_moved"] == 1
    assert restored.get_sync_payload()["items"][1]["quantity_found"] == 1

    restored.reset()
    assert part(restored, "3002")["quantity_found"] == 0
    assert part(SetProgressTracker(INVENTORIES, "hash"), "3002")["quantity_moved"] == 0


def test_unknown_part_or_source_is_refused(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    with pytest.raises(ValueError):
        tracker.count_by_hand("zakje1", "9999", "5", 1, "elsewhere")
    with pytest.raises(ValueError):
        tracker.count_by_hand("zakje1", "3001", "5", 1, "floor")


def test_part_names_are_filled_in(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    tracker.fill_part_names(lambda num: {"3001": "Brick 2 x 4"}.get(num))
    assert part(tracker, "3001")["part_name"] == "Brick 2 x 4"
    assert part(tracker, "3002")["part_name"] is None


def test_color_names_are_filled_in(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    tracker.fill_color_names({"5": "Red"})
    assert part(tracker, "3001")["color_name"] == "Red"
    assert part(tracker, "3002")["color_name"] is None


def test_emptying_the_other_bins_keeps_moved_pieces_found_but_stops_hiding_new_ones(stored):
    tracker = SetProgressTracker(INVENTORIES, "hash")
    tracker.count_by_hand("zakje1", "3001", "5", 2, "bins")
    assert tracker.settle_moved({"3001": 5}) == 0  # the bins still hold them all
    assert tracker.settle_moved({"3001": 1}) == 1  # one is gone from the records
    p = part(tracker, "3001")
    assert (p["quantity_found"], p["quantity_moved"], p["quantity_by_hand"]) == (2, 1, 1)
    assert tracker.settle_moved({}) == 1  # emptied
    p = part(tracker, "3001")
    assert (p["quantity_found"], p["quantity_moved"], p["quantity_by_hand"]) == (2, 0, 2)
    assert stored["value"]["by_hand"]["zakje1"]["5-3001"] == [2, 0]
