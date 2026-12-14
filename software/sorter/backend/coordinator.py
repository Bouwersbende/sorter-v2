from subsystems.shared_variables import SharedVariables
from irl.config import IRLInterface, IRLConfig
from global_config import GlobalConfig
from vision import VisionManager
from sorting_profile import mkSortingProfile
import queue
import time
from piece_transport import ClassificationChannelTransport
from subsystems.bus import TickBus


def syncSetProgressTracker(gc: GlobalConfig, sorting_profile) -> None:
    """Build gc.set_progress_tracker for the sorting profile (None when it has
    no sets), saving the one it replaces. Runs at startup too, so set
    progress can be viewed before the machine is homed."""
    existing_tracker = getattr(gc, "set_progress_tracker", None)
    if existing_tracker is not None:
        existing_tracker.flush()

    gc.set_progress_tracker = None
    if sorting_profile.is_set_based and sorting_profile.set_inventories:
        from set_progress import SetProgressTracker

        gc.set_progress_tracker = SetProgressTracker(
            sorting_profile.set_inventories,
            sorting_profile.artifact_hash,
        )
        _nameSetParts(gc, gc.set_progress_tracker)
    sorting_profile.setKitProgress(gc.set_progress_tracker)

    try:
        from server.set_progress_sync import getSetProgressSyncWorker

        getSetProgressSyncWorker().notify()
    except Exception:
        pass


def _nameSetParts(gc: GlobalConfig, tracker) -> None:
    """Set inventories often carry part and color numbers only. Name them,
    on a thread of its own, first from what the classifier called the
    pieces this machine has sorted, then the rest from Hive's catalog when
    a Hive is set up (one call per part the first time, cached on disk)."""
    import threading

    import hive_metadata
    import piece_records

    def lookup(part_num: str) -> str | None:
        metadata = hive_metadata.getPieceMetadata(gc, part_num)
        name = metadata.get("name") if isinstance(metadata, dict) else None
        return name if isinstance(name, str) and name.strip() else None

    def run() -> None:
        try:
            part_names, color_names = piece_records.knownNames()
            tracker.fill_color_names(color_names)
            tracker.fill_part_names(part_names.get, give_up_after=None)
            if hive_metadata.getPrimaryHiveTarget() is not None:
                tracker.fill_part_names(lookup)
        except Exception as exc:
            gc.logger.warning(f"Naming the set parts failed: {exc}")

    threading.Thread(target=run, daemon=True, name="set-part-names").start()


class Coordinator:
    def __init__(
        self,
        irl: IRLInterface,
        irl_config: IRLConfig,
        gc: GlobalConfig,
        vision: VisionManager,
        event_queue: queue.Queue,
    ):
        self.irl = irl
        self.irl_config = irl_config
        self.gc = gc
        self.logger = gc.logger
        self.vision = vision
        self.event_queue = event_queue
        self.bus = TickBus()
        self.gc.runtime_stats.setBusProvider(self.bus)
        self.shared = SharedVariables(gc=gc, bus=self.bus)
        self.sorting_profile = mkSortingProfile(gc)
        self._sync_set_progress_tracker()

        self.distribution_layout = irl.distribution_layout

        from subsystems.classification_channel.state_machine import (
            ClassificationChannelStateMachine,
        )
        from subsystems.distribution.state_machine import DistributionStateMachine
        from subsystems.feeder.pulse_perception.flow import PulsePerceptionFeeding

        self.transport = ClassificationChannelTransport()
        self.shared.transport = self.transport
        self.distribution = DistributionStateMachine(
            irl,
            gc,
            self.shared,
            self.sorting_profile,
            self.distribution_layout,
            event_queue,
            post_distribute_cooldown_s=float(
                getattr(irl_config.classification_channel_config, "post_distribute_cooldown_s", 0.0)
                or 0.0
            ),
        )
        self.classification = ClassificationChannelStateMachine(
            irl=irl,
            irl_config=irl_config,
            gc=gc,
            shared=self.shared,
            vision=vision,
            event_queue=event_queue,
            transport=self.transport,
        )
        self.feeder = PulsePerceptionFeeding(irl, irl_config, gc, self.shared, vision)
        self.gc.runtime_stats.observeStateTransition("feeder", None, "feeding")

    def _sync_set_progress_tracker(self) -> None:
        syncSetProgressTracker(self.gc, self.sorting_profile)

    def reload_sorting_profile(self) -> None:
        self.sorting_profile.reload()
        self._sync_set_progress_tracker()

    def _active_incident(self) -> dict | None:
        runtime_stats = getattr(self.gc, "runtime_stats", None)
        if runtime_stats is None or not hasattr(runtime_stats, "activeIncident"):
            return None
        try:
            incident = runtime_stats.activeIncident()
        except Exception:
            return None
        return incident if isinstance(incident, dict) else None

    def _hold_process_for_incident(self, incident: dict) -> None:
        kind = str(incident.get("kind") or "active_incident")
        reason = f"incident:{kind}"
        self.shared.set_classification_gate(False, reason=reason)
        self.shared.set_distribution_gate(False, reason=reason)
        if hasattr(self.gc, "runtime_stats"):
            self.gc.runtime_stats.observeBlockedReason("coordinator", "active_incident")

    def _classification_should_step_during_incident(self, incident: dict) -> bool:
        """The C4 stall watchdog keeps ticking during its own incident: its
        step is what notices the channel going clear and auto-resolves it.
        Other incidents are process-level holds: classification must not
        reopen the C3->C4 gate after the coordinator deliberately closed it."""
        return incident.get("source_kind") == "c4_stall_watchdog"

    def step(self) -> None:
        # GIL-stall detector: wall-clock vs this thread's CPU time. A large gap
        # means the control loop spent its tick waiting: on the GIL while
        # another thread held it (typically worker threads running YOLO and
        # image work), or on the serial bus. process_time() would count every
        # thread's CPU and hide the gap.
        _coord_cpu_t0 = time.thread_time()
        coordinator_started = time.perf_counter()
        self.bus.begin_tick()
        active_incident = self._active_incident()
        if active_incident is not None:
            self._hold_process_for_incident(active_incident)
            # A recovery procedure frees a stuck piece while the incident holds
            # everything else (recovery/).
            import recovery

            recovery.step(self.gc)
            if self._classification_should_step_during_incident(active_incident):
                classification_started = time.perf_counter()
                self.classification.step()
                self.gc.runtime_stats.observePerfMs(
                    "coordinator.step.classification_ms",
                    (time.perf_counter() - classification_started) * 1000.0,
                )
            self.gc.runtime_stats.observePerfMs(
                "coordinator.step.total_ms",
                (time.perf_counter() - coordinator_started) * 1000.0,
            )
            return
        distribution_started = time.perf_counter()
        self.distribution.step()
        self.gc.runtime_stats.observePerfMs(
            "coordinator.step.distribution_ms",
            (time.perf_counter() - distribution_started) * 1000.0,
        )
        classification_started = time.perf_counter()
        self.classification.step()
        self.gc.runtime_stats.observePerfMs(
            "coordinator.step.classification_ms",
            (time.perf_counter() - classification_started) * 1000.0,
        )
        feeder_started = time.perf_counter()
        self.feeder.step()
        self.gc.runtime_stats.observePerfMs(
            "coordinator.step.feeder_ms",
            (time.perf_counter() - feeder_started) * 1000.0,
        )
        _coord_wall_ms = (time.perf_counter() - coordinator_started) * 1000.0
        _coord_cpu_ms = (time.thread_time() - _coord_cpu_t0) * 1000.0
        self.gc.runtime_stats.observePerfMs(
            "coordinator.step.total_ms",
            _coord_wall_ms,
        )
        self.gc.runtime_stats.observePerfMs(
            "coordinator.step.cpu_ms",
            _coord_cpu_ms,
        )
        self.gc.runtime_stats.observePerfMs(
            "coordinator.step.gil_stall_ms",
            max(0.0, _coord_wall_ms - _coord_cpu_ms),
        )

    def cleanup(self) -> None:
        self.feeder.cleanup()
        self.classification.cleanup()
        self.distribution.cleanup()

    def pause(self) -> None:
        # Like cleanup, except the pieces on the classification channel keep
        # their classifications: after a pause, or a jam elsewhere, they go
        # where they were going instead of to misc.
        self.feeder.cleanup()
        self.classification.pause()
        self.distribution.cleanup()
