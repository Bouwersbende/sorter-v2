"""Recorder for the C2/C3/C4 training export; imported only when it is enabled.

The camera's own MJPEG bytes go straight into an FFmpeg process, together with
a small data strip (``strip.py``) per frame, both at the frame's capture time
in one Matroska stream. FFmpeg decodes the JPEG (NVDEC when its probe
succeeds), stacks the strip above it and encodes H.264 (NVENC when its probe
succeeds). Python never decodes camera pixels; it only draws the strip.

Each frame waits briefly for the detection of its own capture time, so the
strip shows where the pieces were in that frame, not a frame later.

Per-frame data is also written to one JSON Lines file per camera and run.
Every record carries the exact capture timestamp ``t``; detections and piece
events join to frames on that key.
"""

from __future__ import annotations

import collections
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from training_export import export_dir, strip

FORMAT_VERSION = 4
CHANNELS = ((2, "c_channel_2"), (3, "c_channel_3"), (4, "classification_channel"))
_SAFE_RUN = re.compile(r"[^A-Za-z0-9._-]+")
_DROP_WARNING_INTERVAL_S = 30.0
_MEMORY_WARNING_INTERVAL_S = 30.0
# A frame waits at most this long for the detection of its capture time.
_DETECTION_WAIT_S = 0.6
# Detections are kept this long, longer than the frame queue (256 frames) can
# fall behind, so a frame written late still finds the detection of its own
# capture time. A detection older than this never labels a frame.
DETECTION_KEEP_S = 30.0
_nvenc_probe: tuple[str, bool] | None = None
_nvdec_probe: tuple[str, bool] | None = None


def _run_key(run_id: str) -> str:
    cleaned = _SAFE_RUN.sub("-", run_id).strip(".-")[:80] or "run"
    if cleaned == run_id and len(run_id) <= 80:
        return cleaned
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:10]
    return f"{cleaned}-{digest}"


def run_dir(run_id: str) -> Path:
    return export_dir() / "runs" / _run_key(str(run_id))


def target_bitrate() -> int:
    try:
        return max(500_000, int(float(os.getenv("SORTER_TRAINING_VIDEO_BITRATE_MBIT", "8")) * 1_000_000))
    except ValueError:
        return 8_000_000


def segment_seconds() -> int:
    try:
        return max(30, int(os.getenv("SORTER_TRAINING_VIDEO_SEGMENT_SECONDS", "300")))
    except ValueError:
        return 300


def min_available_mb() -> int:
    """Below this much available memory the recorders pause, so recording can
    never push the machine into swapping or the OOM killer."""
    try:
        return max(0, int(os.getenv("SORTER_TRAINING_MIN_AVAILABLE_MB", "700")))
    except ValueError:
        return 700


def available_mb() -> int | None:
    try:
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return None


@dataclass(frozen=True)
class EncoderChoice:
    name: str
    hardware: bool
    # Decode the camera JPEG with NVDEC (mjpeg_cuvid) instead of on the CPU.
    nvdec: bool = False


def _ffmpeg_path() -> str | None:
    configured = os.getenv("SORTER_FFMPEG_PATH", "").strip()
    return configured or shutil.which("ffmpeg")


def _nvenc_available(ffmpeg: str) -> bool:
    global _nvenc_probe
    if _nvenc_probe is not None and _nvenc_probe[0] == ffmpeg:
        return _nvenc_probe[1]
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
        "-i", "testsrc2=size=640x480:rate=1", "-frames:v", "1",
        "-c:v", "h264_nvenc", "-f", "null", "-",
    ]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=8, check=False)
        available = result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        available = False
    _nvenc_probe = (ffmpeg, available)
    return available


def _nvdec_available(ffmpeg: str) -> bool:
    global _nvdec_probe
    if _nvdec_probe is not None and _nvdec_probe[0] == ffmpeg:
        return _nvdec_probe[1]
    import cv2
    import numpy as np

    jpeg = cv2.imencode(".jpg", np.zeros((240, 320, 3), np.uint8))[1].tobytes()
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-c:v", "mjpeg_cuvid",
               "-f", "mjpeg", "-i", "-", "-f", "null", "-"]
    try:
        result = subprocess.run(command, input=jpeg, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=8, check=False)
        available = result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        available = False
    _nvdec_probe = (ffmpeg, available)
    return available


def choose_encoder(ffmpeg: str, logger: Any = None) -> EncoderChoice:
    decoder = os.getenv("SORTER_TRAINING_VIDEO_DECODER", "auto").strip().lower()
    nvdec = decoder not in {"software", "cpu"} and _nvdec_available(ffmpeg)
    if decoder in {"nvdec", "gpu"} and not nvdec and logger is not None:
        logger.warning("Training video requested NVDEC, but its decode probe failed; decoding on the CPU.")
    preference = os.getenv("SORTER_TRAINING_VIDEO_ENCODER", "auto").strip().lower()
    if preference in {"software", "libx264", "cpu"}:
        return EncoderChoice("libx264", False, nvdec)
    if _nvenc_available(ffmpeg):
        return EncoderChoice("h264_nvenc", True, nvdec)
    if preference in {"nvenc", "h264_nvenc", "gpu"} and logger is not None:
        logger.warning("Training video requested NVENC, but its encode probe failed; using libx264.")
    return EncoderChoice("libx264", False, nvdec)


def build_ffmpeg_command(ffmpeg: str, output: Path, *, bitrate: int, role: str,
                         channel_id: int, choice: EncoderChoice) -> list[str]:
    """Matroska on stdin (camera MJPEG + NV12 strip) -> strip stacked above
    the frame -> variable-frame-rate H.264/yuv420p MP4.

    Both tracks carry the frame's camera capture time, so FFmpeg pairs each
    strip with its own frame and missing frames stay real gaps in the video
    instead of being filled with copies or shortening the playback.

    The JPEG's full range is kept and flagged rather than converted, which at
    4K would cost a CPU core. Decoder and encoder use small surface pools, and
    the process runs at low priority, so it yields to sorting.
    """
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    if choice.nvdec:
        command += ["-c:v:0", "mjpeg_cuvid", "-surfaces", "8"]
    else:
        command += ["-c:v:0", "mjpeg", "-threads", "2"]
    # The CPU decoder gives planar 4:2:2, NVDEC gives NV12 already. Both are
    # labelled full range (setparams only relabels) so FFmpeg does not insert
    # a range conversion of the whole frame to match the strip.
    full_range = "setparams=range=pc:colorspace=bt470bg"
    image = "" if choice.nvdec else "scale=out_range=pc,format=nv12,"
    command += [
        "-f", "matroska", "-i", "-", "-an", "-filter_threads", "1",
        "-filter_complex",
        f"[0:v:0]{image}{full_range}[image];[0:v:1]{full_range}[strip];[strip][image]vstack=shortest=1[v]",
        "-map", "[v]", "-c:v", choice.name,
    ]
    if choice.hardware:
        command += [
            "-preset", os.getenv("SORTER_TRAINING_NVENC_PRESET", "p4"),
            "-tune", "hq", "-rc", "vbr", "-cq", "19", "-surfaces", "4", "-bf", "0", "-delay", "0",
        ]
    else:
        command += ["-preset", os.getenv("SORTER_TRAINING_X264_PRESET", "veryfast"), "-crf", "19",
                    "-threads", "2"]
    command += [
        "-b:v", str(bitrate), "-maxrate", str(round(bitrate * 1.5)), "-bufsize", str(bitrate * 2),
        "-fps_mode", "passthrough", "-video_track_timescale", "90000",
        "-movflags", "+faststart",
        "-metadata", "comment=" + json.dumps({
            "format": "sorter-training-video",
            "format_version": FORMAT_VERSION,
            "camera_role": role,
            "channel_id": channel_id,
            "encoder": choice.name,
            "decoder": "mjpeg_cuvid" if choice.nvdec else "mjpeg",
            "strip": {"version": strip.STRIP_VERSION, "columns": strip.COLUMNS,
                      "code_rows": strip.CODE_ROWS, "text_rows": strip.TEXT_ROWS},
            "metadata": "metadata.jsonl beside this file",
        }, separators=(",", ":")),
        "-metadata", f"title=Sorter C-channel {channel_id} training video",
        "-f", "mp4", str(output),
    ]
    return command


def _low_priority(command: list[str]) -> list[str]:
    """Run FFmpeg niced, so the sorter's own threads always come first."""
    nice = shutil.which("nice")
    return [nice, "-n", "10", *command] if nice else command


class FfmpegMp4Encoder:
    def __init__(self, command_for, output: Path, header: bytes):
        self.output = output
        # An interrupted encoder must not leave a file that looks like a valid
        # training MP4 to a simple ``*.mp4`` copy job.
        self.partial = output.with_suffix(output.suffix + ".partial")
        self.partial.parent.mkdir(parents=True, exist_ok=True)
        self.process = subprocess.Popen(_low_priority(command_for(self.partial)), stdin=subprocess.PIPE,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.frames = 0
        self._send(header)

    def _send(self, data: bytes) -> None:
        if self.process.stdin is None or self.process.poll() is not None:
            raise RuntimeError("FFmpeg training-video encoder stopped")
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def write(self, frame: bytes) -> None:
        self._send(frame)
        self.frames += 1

    def close(self) -> tuple[bool, str]:
        if self.process.stdin is not None:
            try:
                self.process.stdin.close()
            except OSError:
                pass
        try:
            returncode = self.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                returncode = self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                returncode = self.process.wait(timeout=5)
        error = ""
        if self.process.stderr is not None:
            error = self.process.stderr.read().decode("utf-8", errors="replace").strip()
            self.process.stderr.close()
        if returncode == 0 and self.partial.exists():
            self.partial.replace(self.output)
            return True, error
        return False, error or f"FFmpeg exited with status {returncode}"

def _sorting() -> bool:
    try:
        from defs.sorter_controller import SorterLifecycle
        from server import shared_state

        controller = shared_state.controller_ref
        return controller is not None and controller.state == SorterLifecycle.RUNNING
    except Exception:
        return False


@dataclass
class _PendingFrame:
    jpeg: bytes
    t: float
    seq: int
    missed: int
    arrived: float


class CameraTrainingRecorder:
    def __init__(self, *, capture: Any, role: str, channel_id: int, root: Path,
                 ffmpeg: str, choice: EncoderChoice, logger: Any):
        self.capture = capture
        self.role = role
        self.channel_id = channel_id
        self.directory = root / f"c_channel_{channel_id}"
        self.ffmpeg = ffmpeg
        self.choice = choice
        self.logger = logger
        self.bitrate = target_bitrate()
        self.stop_event = threading.Event()
        self.subscription: Any = None
        self.thread: threading.Thread | None = None
        # Filled by the inference and investigation threads; drained and
        # written by the recorder thread. deque append/popleft are atomic.
        self._side_records: collections.deque[dict[str, Any]] = collections.deque(maxlen=4096)
        # Room for DETECTION_KEEP_S of detections while the recorder thread waits on FFmpeg.
        self._detections_in: collections.deque[dict[str, Any]] = collections.deque(maxlen=1024)
        # Recorder thread only: the last DETECTION_KEEP_S of detections,
        # oldest first, and frames waiting for the detection of their capture time.
        self._detections: collections.deque[dict[str, Any]] = collections.deque()
        self._pending: collections.deque[_PendingFrame] = collections.deque()
        self._metadata: TextIO | None = None
        self._encoder: FfmpegMp4Encoder | None = None
        self._encoder_started_at = 0.0
        self._encoder_size: tuple[int, int] | None = None
        self._last_written_t = 0.0
        self._segment_index = 0
        self._last_sequence: int | None = None
        self._dropped_seen = 0
        self._drops_since_warning = 0
        self._drop_warning_at = 0.0
        self._raw_warning_at = 0.0
        self._memory_low = False
        self._memory_checked_at = 0.0
        self._memory_warning_at = 0.0

    def start(self) -> None:
        self.subscription = self.capture.subscribe_raw(maxsize=256)
        self.thread = threading.Thread(target=self._loop, name=f"training-video-c{self.channel_id}", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=30)
        if self.subscription is not None:
            self.capture.unsubscribe_raw(self.subscription)

    def offer_detection(self, payload: dict[str, Any]) -> None:
        self._detections_in.append({"type": "detection", **payload})

    def append_event(self, payload: dict[str, Any]) -> None:
        self._side_records.append({"type": "event", **payload})

    def _write_record(self, record: dict[str, Any]) -> None:
        if self._metadata is None:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._metadata = open(self.directory / "metadata.jsonl", "a", encoding="utf-8", buffering=1 << 16)
        self._metadata.write(json.dumps(record, separators=(",", ":"), default=str) + "\n")

    def _drain_side_records(self) -> None:
        while self._side_records:
            self._write_record(self._side_records.popleft())

    def _take_detections(self) -> None:
        while self._detections_in:
            detection = self._detections_in.popleft()
            self._detections.append(detection)
            self._write_record(detection)
        if self._detections:
            oldest = float(self._detections[-1]["t"]) - DETECTION_KEEP_S
            while float(self._detections[0]["t"]) < oldest:
                self._detections.popleft()

    def _detection_for(self, timestamp: float) -> dict[str, Any] | None:
        """The newest detection made on this frame or an earlier one."""
        for detection in reversed(self._detections):
            if float(detection["t"]) <= timestamp:
                return detection if timestamp - float(detection["t"]) <= DETECTION_KEEP_S else None
        return None

    def _open_encoder(self, timestamp: float, size: tuple[int, int]) -> None:
        self._segment_index += 1
        started = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(timestamp))
        filename = (f"{started}_c{self.channel_id}_{self.bitrate / 1_000_000:g}mbps_"
                    f"{self.choice.name}_{self._segment_index:04d}.mp4")
        self._encoder = FfmpegMp4Encoder(
            lambda partial: build_ffmpeg_command(
                self.ffmpeg, partial, bitrate=self.bitrate, role=self.role,
                channel_id=self.channel_id, choice=self.choice,
            ),
            self.directory / filename,
            strip.matroska_header(*size),
        )
        self._encoder_started_at = timestamp
        self._encoder_size = size
        self._write_record({
            "type": "segment", "v": FORMAT_VERSION, "video": filename, "ch": self.channel_id,
            "role": self.role, "encoder": self.choice.name,
            "decoder": "mjpeg_cuvid" if self.choice.nvdec else "mjpeg",
            "bitrate": self.bitrate, "t": timestamp, "width": size[0], "height": size[1],
            "strip_height": strip.strip_height(size[0]),
        })

    def _close_encoder(self) -> None:
        encoder, self._encoder = self._encoder, None
        if encoder is not None:
            ok, error = encoder.close()
            self._write_record({"type": "segment_end", "video": encoder.output.name,
                                "frames": encoder.frames, "ok": ok})
            if not ok:
                self.logger.warning(f"C{self.channel_id} training-video encode failed: {error}")
                if self.choice.nvdec:
                    self.choice = EncoderChoice(self.choice.name, self.choice.hardware, False)
                    self.logger.warning(f"C{self.channel_id} training video now decodes on the CPU instead of NVDEC.")
        if self._metadata is not None:
            self._metadata.flush()

    def _jpeg_for(self, jpeg: bytes | None, timestamp: float) -> bytes | None:
        """Encode a non-MJPEG source while its exact frame is still current."""
        if jpeg is not None:
            return jpeg
        import cv2

        latest = self.capture.latest_frame
        if latest is not None and abs(float(latest.timestamp) - timestamp) <= 0.002:
            ok, encoded = cv2.imencode(".jpg", latest.raw, [cv2.IMWRITE_JPEG_QUALITY, 95])
            if ok:
                return encoded.tobytes()
        now = time.monotonic()
        if now - self._raw_warning_at >= 10:
            self._raw_warning_at = now
            self.logger.warning(
                f"C{self.channel_id} training video cannot obtain exact raw camera frames; "
                "configure the camera for MJPG capture."
            )
        return None

    def _missed_frames(self, sequence: int) -> int:
        """Frames lost since the last write: camera-tee drops or sequence gaps."""
        queue_drops = self.subscription.dropped - self._dropped_seen
        self._dropped_seen = self.subscription.dropped
        gap = sequence - self._last_sequence - 1 if self._last_sequence is not None else 0
        missed = max(queue_drops, gap, 0)
        self._drops_since_warning += missed
        now = time.monotonic()
        if self._drops_since_warning and now - self._drop_warning_at >= _DROP_WARNING_INTERVAL_S:
            self.logger.warning(
                f"C{self.channel_id} training video missed {self._drops_since_warning} frames "
                f"in the last {_DROP_WARNING_INTERVAL_S:g}s."
            )
            self._drops_since_warning = 0
            self._drop_warning_at = now
        return missed

    def _accept_frame(self, jpeg: bytes | None, timestamp: float, sequence: int) -> None:
        jpeg = self._jpeg_for(jpeg, timestamp)
        missed = self._missed_frames(sequence)
        self._last_sequence = sequence
        if jpeg is not None:
            self._pending.append(_PendingFrame(jpeg, timestamp, sequence, missed, time.monotonic()))

    def _write_ready(self, *, flush: bool = False) -> None:
        """Write the frames whose detection is in, or that waited long enough."""
        now = time.monotonic()
        newest = float(self._detections[-1]["t"]) if self._detections else None
        while self._pending:
            frame = self._pending[0]
            if not (flush or (newest is not None and newest >= frame.t)
                    or now - frame.arrived >= _DETECTION_WAIT_S):
                break
            self._pending.popleft()
            self._record_frame(frame)

    def _record_frame(self, frame: _PendingFrame) -> None:
        size = strip.jpeg_size(frame.jpeg)
        if size is None or frame.t <= self._last_written_t:
            return
        if self._encoder is not None and (frame.t - self._encoder_started_at >= segment_seconds()
                                          or size != self._encoder_size):
            self._close_encoder()
        if self._encoder is None:
            self._open_encoder(frame.t, size)
        assert self._encoder is not None
        detection = self._detection_for(frame.t)
        strip_frame, pieces = strip.render(channel_id=self.channel_id, seq=frame.seq, t=frame.t,
                                           detection=detection, width=size[0])
        self._write_record({"type": "frame", "video": self._encoder.output.name,
                            "i": self._encoder.frames, "t": frame.t, "seq": frame.seq,
                            "missed_before": frame.missed,
                            "det_t": detection["t"] if detection is not None else None,
                            "pieces": pieces})
        self._encoder.write(strip.matroska_frame(frame.t - self._encoder_started_at, frame.jpeg, strip_frame))
        self._last_written_t = frame.t

    def _check_memory(self) -> bool:
        """True while there is too little memory to record. Pausing closes the
        open segment, which frees FFmpeg's buffers and GPU context."""
        now = time.monotonic()
        if now - self._memory_checked_at < 2.0:
            return self._memory_low
        self._memory_checked_at = now
        available = available_mb()
        floor = min_available_mb()
        if available is None:
            self._memory_low = False
        elif self._memory_low:
            self._memory_low = available < floor + 300
        else:
            self._memory_low = available < floor
        if self._memory_low and now - self._memory_warning_at >= _MEMORY_WARNING_INTERVAL_S:
            self._memory_warning_at = now
            self.logger.warning(
                f"C{self.channel_id} training video paused: {available} MB memory available, "
                f"needs {floor} MB (SORTER_TRAINING_MIN_AVAILABLE_MB)."
            )
        return self._memory_low

    def _idle(self) -> None:
        self._close_encoder()
        self._side_records.clear()
        self._detections_in.clear()
        self._detections.clear()
        self._pending.clear()
        self._last_sequence = None
        self._dropped_seen = self.subscription.dropped
        self._discard_queued()

    def _discard_queued(self) -> None:
        try:
            while True:
                self.subscription.queue.get_nowait()
        except queue.Empty:
            pass

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                if not _sorting():
                    if self._encoder is not None:
                        self._take_detections()
                        self._write_ready(flush=True)
                        self._drain_side_records()
                    self._idle()
                    self.stop_event.wait(0.2)
                    continue
                if self._check_memory():
                    if self._encoder is not None:
                        self._take_detections()
                        self._write_ready(flush=True)
                        self._drain_side_records()
                        self._close_encoder()
                    # Frames skipped here show up as missed_before on resume.
                    self._pending.clear()
                    self._discard_queued()
                    self.stop_event.wait(0.2)
                    continue
                try:
                    jpeg, timestamp, sequence = self.subscription.queue.get(timeout=0.05)
                    self._accept_frame(jpeg, float(timestamp), int(sequence))
                except queue.Empty:
                    pass
                self._take_detections()
                self._write_ready()
                self._drain_side_records()
            except Exception as exc:
                self.logger.warning(f"C{self.channel_id} training-video recorder: {exc}")
                self._pending.clear()
                try:
                    self._close_encoder()
                except Exception:
                    pass
                self.stop_event.wait(1.0)
        try:
            if self._encoder is not None:
                self._take_detections()
                self._write_ready(flush=True)
                self._drain_side_records()
            self._close_encoder()
            if self._metadata is not None:
                self._metadata.close()
                self._metadata = None
        except Exception as exc:
            self.logger.warning(f"C{self.channel_id} training-video finalization: {exc}")


class TrainingVideoExport:
    def __init__(self, camera_service: Any, run_id: str, logger: Any):
        self.camera_service = camera_service
        self.run_id = str(run_id)
        self.logger = logger
        self.recorders: dict[int, CameraTrainingRecorder] = {}

    def start(self) -> bool:
        ffmpeg = _ffmpeg_path()
        if ffmpeg is None:
            self.logger.warning(
                "Training MP4 export is enabled but FFmpeg was not found; install FFmpeg or set SORTER_FFMPEG_PATH."
            )
            return False
        choice = choose_encoder(ffmpeg, self.logger)
        root = run_dir(self.run_id)
        for channel_id, role in CHANNELS:
            capture = self.camera_service.get_capture_thread_for_role(role)
            if capture is None:
                self.logger.warning(f"Training MP4 export cannot record C{channel_id}: camera role {role} is unavailable.")
                continue
            recorder = CameraTrainingRecorder(
                capture=capture, role=role, channel_id=channel_id, root=root,
                ffmpeg=ffmpeg, choice=choice, logger=self.logger,
            )
            recorder.start()
            self.recorders[channel_id] = recorder
        if self.recorders:
            mode = "NVIDIA NVENC" if choice.hardware else "libx264 (CPU fallback)"
            decode = "NVDEC" if choice.nvdec else "the CPU"
            self.logger.info(
                f"Training MP4 export started for channels {sorted(self.recorders)}: decoding on {decode}, "
                f"encoding with {mode}; H.264 at {target_bitrate() / 1_000_000:g} Mbit/s with the data strip."
            )
        return bool(self.recorders)

    def stop(self) -> None:
        for recorder in list(self.recorders.values()):
            recorder.stop()
        self.recorders.clear()

    def records(self, channel_id: int) -> bool:
        return int(channel_id) in self.recorders

    def offer_detection(self, channel_id: int, payload: dict[str, Any]) -> None:
        recorder = self.recorders.get(int(channel_id))
        if recorder is not None:
            recorder.offer_detection(payload)

    def append_event(self, payload: dict[str, Any]) -> None:
        for recorder in self.recorders.values():
            recorder.append_event(payload)
