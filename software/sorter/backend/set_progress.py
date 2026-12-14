import logging
import threading
import time
from typing import Any, Callable

import set_progress_saves
from local_state import get_set_progress_state, set_set_progress_state

logger = logging.getLogger(__name__)

AUTO_SAVE_INTERVAL_SEC = 5.0
# How often, at most, the run's save file follows the counts while sorting.
# Switching runs, starting a new one, saving by hand and stopping the machine
# write it at once.
SAVE_FILE_INTERVAL_SEC = 60.0
ANY_COLOR_ID = "-1"
# Where a piece counted by hand came from: one of the bins that is not a set's
# own (Overig, Discard), moved there from the "Pieces to move into the bags"
# list, or anywhere else (another bag, the floor). Both count as found; the
# pick list leaves the moved ones out of what is still waiting in the bins.
HAND_SOURCES = ("bins", "elsewhere")
# After this many part names in a row come back empty, Hive is taken to be
# out of reach and the rest are left as part numbers.
_NAME_LOOKUP_GIVE_UP_AFTER = 10


def _found(entry: dict[str, Any]) -> int:
    """Everything counted for a part: sorted by the machine plus counted by hand."""
    return entry["quantity_found"] + entry["quantity_by_hand"] + entry["quantity_moved"]


class SetProgressTracker:
    """Each set's parts and how many of each have been found: sorted into the
    set's bag by the machine (quantity_found on an entry), plus what the
    operator counted by hand (quantity_by_hand, quantity_moved). Everything that
    reads progress (the page, Hive, whether a bag is full) sees the sum."""

    def __init__(self, set_inventories: dict[str, dict[str, Any]], artifact_hash: str):
        self._lock = threading.RLock()
        self._artifact_hash = artifact_hash
        self._dirty = False
        self._last_saved_at = 0.0
        self._state_token = 0
        # The saved run (set_progress_saves) these counts belong to; None until
        # something is counted, then an auto-save is made for them.
        self._active_save_id: str | None = None
        self._save_file_dirty = False
        self._last_save_file_write = 0.0
        # Build lookup: key = "{color_id}-{part_num}" -> list of entries for matching sets.
        self._part_lookup: dict[str, list[dict[str, Any]]] = {}
        self._set_info: dict[str, dict[str, Any]] = {}
        self._set_parts: dict[str, list[dict[str, Any]]] = {}

        for raw_category_id, inventory_data in set_inventories.items():
            category_id, set_info, parts = self._normalize_inventory(raw_category_id, inventory_data)
            total_needed = 0
            merged_entries: dict[tuple[str, str], dict[str, Any]] = {}
            for part in parts:
                entry = self._merge_part_entry(
                    merged_entries,
                    category_id=category_id,
                    set_info=set_info,
                    part=part,
                )
                total_needed += int(part["quantity"])

            for entry in merged_entries.values():
                key = f"{entry['color_id']}-{entry['part_num']}"
                self._part_lookup.setdefault(key, []).append(entry)
                self._set_parts.setdefault(category_id, []).append(entry)
            self._set_info[category_id] = {
                **set_info,
                "total_needed": total_needed,
                "total_found": 0,
            }

        self._load()

    def _normalize_inventory(
        self,
        raw_category_id: str,
        inventory_data: dict[str, Any] | list[dict[str, Any]],
    ) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
        # Legacy artifacts stored inventories by set number while categories used "set_{set_num}".
        if isinstance(inventory_data, list):
            category_id = raw_category_id if raw_category_id.startswith("set_") else f"set_{raw_category_id}"
            return (
                category_id,
                {
                    "set_num": raw_category_id.removeprefix("set_"),
                    "name": raw_category_id.removeprefix("set_"),
                    "img_url": None,
                    "year": None,
                    "num_parts": None,
                },
                inventory_data,
            )

        parts = inventory_data.get("parts")
        if not isinstance(parts, list):
            parts = []
        return (
            raw_category_id,
            {
                "set_num": str(inventory_data.get("set_num") or raw_category_id),
                "name": str(inventory_data.get("name") or inventory_data.get("set_num") or raw_category_id),
                "img_url": inventory_data.get("img_url"),
                "year": inventory_data.get("year"),
                "num_parts": inventory_data.get("num_parts"),
            },
            parts,
        )

    def _merge_part_entry(
        self,
        entries: dict[tuple[str, str], dict[str, Any]],
        *,
        category_id: str,
        set_info: dict[str, Any],
        part: dict[str, Any],
    ) -> dict[str, Any]:
        part_num = str(part["part_num"])
        color_id = str(part["color_id"])
        key = (part_num, color_id)
        entry = entries.get(key)
        if entry is None:
            entry = {
                "category_id": category_id,
                "set_num": set_info["set_num"],
                "name": set_info["name"],
                "img_url": set_info["img_url"],
                "year": set_info["year"],
                "num_parts": set_info["num_parts"],
                "part_num": part_num,
                "color_id": color_id,
                "part_name": part.get("part_name"),
                "color_name": part.get("color_name"),
                "quantity_needed": 0,
                "quantity_found": 0,
                "quantity_by_hand": 0,
                "quantity_moved": 0,
            }
            entries[key] = entry
        else:
            if not entry.get("part_name") and part.get("part_name"):
                entry["part_name"] = part.get("part_name")
            if not entry.get("color_name") and part.get("color_name"):
                entry["color_name"] = part.get("color_name")

        entry["quantity_needed"] += int(part["quantity"])
        return entry

    def record(self, part_id: str, color_id: str, category_id: str) -> None:
        """Record a sorted piece when it belongs to one of the tracked set rules."""
        if category_id not in self._set_info:
            return
        exact_key = f"{str(color_id)}-{str(part_id)}"
        wildcard_key = f"{ANY_COLOR_ID}-{str(part_id)}"
        with self._lock:
            entries = [*self._part_lookup.get(exact_key, [])]
            if wildcard_key != exact_key:
                entries.extend(self._part_lookup.get(wildcard_key, []))
            for entry in entries:
                if entry["category_id"] == category_id and _found(entry) < entry["quantity_needed"]:
                    entry["quantity_found"] += 1
                    self._set_info[category_id]["total_found"] += 1
                    self._changed()
                    self._maybe_save()
                    return

    def count_by_hand(
        self, category_id: str, part_num: str, color_id: str, delta: int, source: str
    ) -> None:
        """Count pieces of one of a set's parts that the operator found by hand
        (delta > 0), or take pieces back (delta < 0), for instance one the
        machine sorted into the bag that turned out to be wrong. Never more than
        the set needs, never below zero. A take-back comes off `source` first,
        then the other hand count, then what the machine sorted. Raises
        ValueError for an unknown set, part or source, or a count that has
        nothing to change."""
        if source not in HAND_SOURCES:
            raise ValueError(f"source must be one of {HAND_SOURCES}")
        if not isinstance(delta, int) or delta == 0:
            raise ValueError("delta must be a non-zero whole number")
        with self._lock:
            if category_id not in self._set_info:
                raise ValueError(f"No set {category_id} in the active profile")
            entry = next(
                (
                    entry
                    for entry in self._set_parts.get(category_id, [])
                    if entry["part_num"] == str(part_num) and entry["color_id"] == str(color_id)
                ),
                None,
            )
            if entry is None:
                raise ValueError(f"Set {category_id} has no part {part_num} in color {color_id}")
            if delta > 0:
                change = min(delta, entry["quantity_needed"] - _found(entry))
                if change <= 0:
                    raise ValueError("That part is already complete")
                entry["quantity_moved" if source == "bins" else "quantity_by_hand"] += change
            else:
                first, second = (
                    ("quantity_moved", "quantity_by_hand")
                    if source == "bins"
                    else ("quantity_by_hand", "quantity_moved")
                )
                remaining = -delta
                change = 0
                for field in (first, second, "quantity_found"):
                    taken = min(remaining, entry[field])
                    entry[field] -= taken
                    remaining -= taken
                    change -= taken
                if change == 0:
                    raise ValueError("No pieces of that part were found yet")
            self._set_info[category_id]["total_found"] += change
            self._changed()
            self.save()

    def set_ids(self) -> set[str]:
        with self._lock:
            return set(self._set_info)

    def settle_moved(self, in_other_bins: dict[str, int]) -> int:
        """The bins that are not a set's own were emptied (some of them):
        keep at most as many pieces of a part marked moved out of them as they
        still hold, {part_num: count}; the rest stay found, counted by hand
        now. Returns how many were settled."""
        with self._lock:
            by_part: dict[str, list[dict[str, Any]]] = {}
            for entries in self._set_parts.values():
                for entry in entries:
                    if entry["quantity_moved"] > 0:
                        by_part.setdefault(entry["part_num"], []).append(entry)
            settled = 0
            for part_num, entries in by_part.items():
                excess = sum(e["quantity_moved"] for e in entries) - max(int(in_other_bins.get(part_num, 0)), 0)
                for entry in entries:
                    if excess <= 0:
                        break
                    taken = min(excess, entry["quantity_moved"])
                    entry["quantity_moved"] -= taken
                    entry["quantity_by_hand"] += taken
                    excess -= taken
                    settled += taken
            if settled:
                self._changed()
                self.save()
            return settled

    def fill_color_names(self, names: dict[str, str]) -> None:
        """Name the colors the inventory left without a name, from {color_id: name}."""
        with self._lock:
            for entries in self._set_parts.values():
                for entry in entries:
                    if not entry.get("color_name") and names.get(entry["color_id"]):
                        entry["color_name"] = names[entry["color_id"]]

    def fill_part_names(
        self,
        lookup: Callable[[str], str | None],
        *,
        give_up_after: int | None = _NAME_LOOKUP_GIVE_UP_AFTER,
    ) -> None:
        """Give every part the inventory left without a name one, from
        `lookup(part_num)`. A remote lookup is slow (a Hive call per part), so
        run it off the control loop; it stops after `give_up_after` misses in a
        row, taking the remote to be out of reach (None: never)."""
        with self._lock:
            unnamed = sorted({
                entry["part_num"]
                for entries in self._set_parts.values()
                for entry in entries
                if not entry.get("part_name")
            })
        misses_in_a_row = 0
        for part_num in unnamed:
            try:
                name = lookup(part_num)
            except Exception:
                name = None
            if not name:
                misses_in_a_row += 1
                if give_up_after is not None and misses_in_a_row >= give_up_after:
                    return
                continue
            misses_in_a_row = 0
            with self._lock:
                for entries in self._set_parts.values():
                    for entry in entries:
                        if entry["part_num"] == part_num and not entry.get("part_name"):
                            entry["part_name"] = name

    def _changed(self) -> None:
        self._dirty = True
        self._save_file_dirty = True
        self._state_token += 1

    def isFull(self, category_id: str, part_id: str, color_id: str) -> bool:
        """Whether a kit already has every piece of this part and color it
        needs, so the next one should go on to the next rule. A part the kit
        lists under an ID the tracker does not count never blocks it."""
        if category_id not in self._set_info:
            return False
        entries = [
            entry
            for key in (f"{color_id}-{part_id}", f"{ANY_COLOR_ID}-{part_id}")
            for entry in self._part_lookup.get(key, [])
            if entry["category_id"] == category_id
        ]
        return bool(entries) and all(_found(entry) >= entry["quantity_needed"] for entry in entries)

    def reset(self) -> None:
        """Start the active set inventory again without changing bin contents.
        The counts made by hand go too. The run they belonged to keeps its
        save file as it was last written; use start_new_run to write it first."""
        with self._lock:
            self._zero()
            self._active_save_id = None
            self._save_file_dirty = False
            self._changed()
            self.save()

    def _zero(self) -> None:
        for entries in self._set_parts.values():
            for entry in entries:
                entry["quantity_found"] = 0
                entry["quantity_by_hand"] = 0
                entry["quantity_moved"] = 0
        for info in self._set_info.values():
            info["total_found"] = 0

    # -- Saved runs ---------------------------------------------------------

    @property
    def active_save_id(self) -> str | None:
        with self._lock:
            return self._active_save_id

    def summary(self) -> dict[str, Any]:
        """What a save shows without its counts: found and needed, per set too."""
        with self._lock:
            return self._summary()

    def _summary(self) -> dict[str, Any]:
        sets = [
            {
                "id": category_id,
                "set_num": info["set_num"],
                "name": info["name"],
                "found": info["total_found"],
                "needed": info["total_needed"],
            }
            for category_id, info in self._set_info.items()
        ]
        return {
            "found": sum(s["found"] for s in sets),
            "needed": sum(s["needed"] for s in sets),
            "sets": sets,
        }

    def _write_save_file(self, *, force: bool) -> dict[str, Any] | None:
        """Write the counts into the active run's save file, making an
        auto-save first when there is none and something has been counted.
        Without `force` it waits SAVE_FILE_INTERVAL_SEC between writes. A
        failed write is logged, never raised: sorting goes on."""
        summary = self._summary()
        active = self._active_save_id
        if active is None and summary["found"] == 0:
            return None
        if active is not None and not self._save_file_dirty:
            return None
        if (
            active is not None
            and not force
            and time.time() - self._last_save_file_write < SAVE_FILE_INTERVAL_SEC
        ):
            return None
        try:
            if active is not None and set_progress_saves.exists(active):
                meta = set_progress_saves.update_progress(
                    active,
                    artifact_hash=self._artifact_hash,
                    progress=self._snapshot(),
                    summary=summary,
                )
            else:
                meta = set_progress_saves.create(
                    name=set_progress_saves.auto_name(),
                    auto_named=True,
                    artifact_hash=self._artifact_hash,
                    progress=self._snapshot(),
                    summary=summary,
                )
                self._active_save_id = meta["id"]
                self._dirty = True
        except Exception as exc:
            logger.warning("Writing the set progress save failed: %s", exc)
            return None
        self._save_file_dirty = False
        self._last_save_file_write = time.time()
        if self._dirty:
            self.save()
        return meta

    def flush(self) -> None:
        """Save the counts and write the run's save file now."""
        with self._lock:
            self.save()
            self._write_save_file(force=True)

    def save_run(self, name: str | None = None) -> dict[str, Any]:
        """Save the counts as a run: into the run they belong to, or as a new
        one, named `name` or after the time. A name renames the run. Raises
        ValueError for an empty name, OSError when the file cannot be written."""
        cleaned = set_progress_saves.clean_name(name) if name is not None else None
        with self._lock:
            summary = self._summary()
            active = self._active_save_id
            if active is not None and set_progress_saves.exists(active):
                meta = set_progress_saves.update_progress(
                    active,
                    artifact_hash=self._artifact_hash,
                    progress=self._snapshot(),
                    summary=summary,
                )
                if cleaned is not None and cleaned != meta["name"]:
                    meta = set_progress_saves.rename(active, cleaned)
            else:
                meta = set_progress_saves.create(
                    name=cleaned or set_progress_saves.auto_name(),
                    auto_named=cleaned is None,
                    artifact_hash=self._artifact_hash,
                    progress=self._snapshot(),
                    summary=summary,
                )
                self._active_save_id = meta["id"]
            self._save_file_dirty = False
            self._last_save_file_write = time.time()
            self._dirty = True
            self.save()
            return meta

    def start_new_run(self) -> dict[str, Any] | None:
        """Write the current run's save file, then start from zero with no
        run. Returns the run that was saved, if there was one."""
        with self._lock:
            saved = self._close_run()
            self.reset()
            return saved

    def _close_run(self) -> dict[str, Any] | None:
        """Write the current run's save file, if it has one or anything is
        counted, and return that run."""
        saved = self._write_save_file(force=True)
        if saved is None and self._active_save_id is not None:
            try:
                saved = set_progress_saves.meta(self._active_save_id)
            except KeyError:
                saved = None
        return saved

    def switch_to(self, save_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Load a saved run's counts, after writing the current run's save
        file. Returns (the run loaded, the run left, if any). Raises KeyError
        for an unknown save, ValueError for one whose sets are not in the
        active profile."""
        with self._lock:
            data = set_progress_saves.get(save_id)
            snapshot = data.get("progress") if isinstance(data.get("progress"), dict) else {}
            saved_sets = {
                str(s.get("id"))
                for s in (data.get("summary") or {}).get("sets", [])
                if isinstance(s, dict)
            } | set((snapshot.get("progress") or {}).keys())
            if saved_sets and not saved_sets & set(self._set_info):
                names = ", ".join(
                    str(s.get("set_num") or s.get("id"))
                    for s in (data.get("summary") or {}).get("sets", [])
                    if isinstance(s, dict)
                ) or "other sets"
                raise ValueError(
                    f"\"{data.get('name')}\" is for {names}, which the active sorting profile "
                    "does not have. Switch to that profile first."
                )
            left = self._close_run() if self._active_save_id != save_id else None
            self._zero()
            self._apply(snapshot)
            self._active_save_id = save_id
            self._changed()
            # The file already holds these counts.
            self._save_file_dirty = False
            self._last_save_file_write = time.time()
            self.save()
            return set_progress_saves.meta(save_id), left

    def get_progress(self) -> dict[str, Any]:
        """Get per-set progress summary. A part's quantity_found counts the
        pieces found by hand too; quantity_sorted is the machine's share."""
        with self._lock:
            return self._progress()

    def _progress(self) -> dict[str, Any]:
        sets = []
        overall_needed = 0
        overall_found = 0
        for category_id, info in self._set_info.items():
            needed = info["total_needed"]
            found = info["total_found"]
            overall_needed += needed
            overall_found += found
            pct = (found / needed * 100) if needed > 0 else 0
            sets.append({
                "id": category_id,
                "set_num": info["set_num"],
                "name": info["name"],
                "img_url": info["img_url"],
                "year": info["year"],
                "num_parts": info["num_parts"],
                "total_needed": needed,
                "total_found": found,
                "pct": round(pct, 1),
                "parts": [
                    {
                        "part_num": entry["part_num"],
                        "color_id": entry["color_id"],
                        "part_name": entry.get("part_name"),
                        "color_name": entry.get("color_name"),
                        "quantity_needed": entry["quantity_needed"],
                        "quantity_found": _found(entry),
                        "quantity_sorted": entry["quantity_found"],
                        "quantity_by_hand": entry["quantity_by_hand"],
                        "quantity_moved": entry["quantity_moved"],
                    }
                    for entry in self._set_parts.get(category_id, [])
                ],
            })
        overall_pct = (overall_found / overall_needed * 100) if overall_needed > 0 else 0
        return {
            "active_save_id": self._active_save_id,
            "overall_needed": overall_needed,
            "overall_found": overall_found,
            "overall_pct": round(overall_pct, 1),
            "sets": sets,
        }

    def get_report_items(self) -> list[dict[str, Any]]:
        """Get flat list of items for Hive progress reporting."""
        with self._lock:
            return self._report_items()

    def _report_items(self) -> list[dict[str, Any]]:
        items = []
        for category_id, entries in self._set_parts.items():
            for entry in entries:
                items.append({
                    "category_id": category_id,
                    "set_num": entry["set_num"],
                    "name": entry["name"],
                    "part_num": entry["part_num"],
                    "color_id": entry["color_id"],
                    "part_name": entry.get("part_name"),
                    "color_name": entry.get("color_name"),
                    "quantity_needed": entry["quantity_needed"],
                    "quantity_found": _found(entry),
                })
        return items

    def get_sync_payload(self) -> dict[str, Any]:
        return {
            "artifact_hash": self._artifact_hash,
            "items": self.get_report_items(),
            "state_token": self._state_token,
        }

    def _snapshot(self) -> dict[str, Any]:
        """The counts: "progress" holds what the machine sorted, as it always
        has; "by_hand" holds [counted by hand, moved from the bins] per part."""
        progress_data: dict[str, dict[str, int]] = {}
        by_hand: dict[str, dict[str, list[int]]] = {}
        for category_id, entries in self._set_parts.items():
            for entry in entries:
                part_key = f"{entry['color_id']}-{entry['part_num']}"
                progress_data.setdefault(category_id, {})[part_key] = entry["quantity_found"]
                if entry["quantity_by_hand"] or entry["quantity_moved"]:
                    by_hand.setdefault(category_id, {})[part_key] = [
                        entry["quantity_by_hand"],
                        entry["quantity_moved"],
                    ]
        return {"progress": progress_data, "by_hand": by_hand}

    def save(self) -> None:
        """Persist progress to local SQLite state, and now and then into the
        run's save file."""
        with self._lock:
            if self._dirty or get_set_progress_state() is None:
                data = {
                    "artifact_hash": self._artifact_hash,
                    "updated_at": time.time(),
                    "active_save_id": self._active_save_id,
                    **self._snapshot(),
                }
                set_set_progress_state(data)
                self._dirty = False
                self._last_saved_at = time.time()
            self._write_save_file(force=False)

    def _maybe_save(self) -> None:
        if not self._dirty:
            return
        if self._last_saved_at == 0.0 or (time.time() - self._last_saved_at) >= AUTO_SAVE_INTERVAL_SEC:
            self.save()

    def _load(self) -> None:
        """Load progress from local SQLite state if artifact hash matches."""
        data = get_set_progress_state()
        if not isinstance(data, dict):
            return
        if data.get("artifact_hash") != self._artifact_hash:
            return  # Profile changed, start fresh
        active = data.get("active_save_id")
        self._active_save_id = active if isinstance(active, str) and active else None
        restored_any = self._apply(data)
        self._last_saved_at = float(data.get("updated_at") or 0.0)
        if restored_any:
            self._state_token = 1

    def _apply(self, data: dict[str, Any]) -> bool:
        """Put saved counts (as _snapshot makes them) on the parts, each
        capped at what the part needs; parts the profile does not have are
        dropped. Returns whether anything was found."""
        progress = data.get("progress") if isinstance(data.get("progress"), dict) else {}
        by_hand = data.get("by_hand") if isinstance(data.get("by_hand"), dict) else {}
        restored_any = False
        for category_id in self._set_info:
            parts = progress.get(category_id) if isinstance(progress.get(category_id), dict) else {}
            hand_parts = by_hand.get(category_id) if isinstance(by_hand.get(category_id), dict) else {}
            if not parts and not hand_parts:
                continue
            restored_found = 0
            for entry in self._set_parts.get(category_id, []):
                part_key = f"{entry['color_id']}-{entry['part_num']}"
                room = entry["quantity_needed"]
                entry["quantity_found"] = min(int(parts.get(part_key, 0) or 0), room)
                room -= entry["quantity_found"]
                hand = hand_parts.get(part_key)
                if isinstance(hand, list) and len(hand) == 2:
                    entry["quantity_by_hand"] = min(max(int(hand[0] or 0), 0), room)
                    room -= entry["quantity_by_hand"]
                    entry["quantity_moved"] = min(max(int(hand[1] or 0), 0), room)
                restored_found += _found(entry)
            self._set_info[category_id]["total_found"] = restored_found
            if restored_found > 0:
                restored_any = True
        return restored_any
