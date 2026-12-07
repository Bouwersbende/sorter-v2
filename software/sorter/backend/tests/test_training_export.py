from __future__ import annotations

import json
import queue
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

import training_export
from training_export import recorder, strip


def test_nvenc_command_stacks_strip_on_matroska_input_into_vfr_h264_mp4():
    command = recorder.build_ffmpeg_command(
        "/usr/bin/ffmpeg", Path("c3.mp4.partial"), bitrate=8_000_000, role="c_channel_3",
        channel_id=3, choice=recorder.EncoderChoice("h264_nvenc", True, nvdec=True),
    )
    joined = " ".join(command)

    assert "-c:v:0 mjpeg_cuvid -surfaces 8 -f matroska -i -" in joined
    assert "[strip][image]vstack" in joined
    assert "setparams=range=pc" in joined
    assert "-c:v h264_nvenc" in joined
    assert "-fps_mode passthrough" in joined
    assert "-b:v 8000000" in joined
    assert command[-2:] == ["mp4", "c3.mp4.partial"]


def test_cpu_decode_converts_to_nv12_without_changing_range():
    command = recorder.build_ffmpeg_command(
        "ffmpeg", Path("c2.mp4.partial"), bitrate=8_000_000, role="c_channel_2",
        channel_id=2, choice=recorder.EncoderChoice("h264_nvenc", True),
    )
    joined = " ".join(command)

    assert "-c:v:0 mjpeg -threads 2" in joined
    assert "[0:v:0]scale=out_range=pc,format=nv12,setparams=range=pc" in joined


def test_software_fallback_is_still_h264():
    command = recorder.build_ffmpeg_command(
        "ffmpeg", Path("c4.mp4.partial"), bitrate=4_000_000, role="classification_channel",
        channel_id=4, choice=recorder.EncoderChoice("libx264", False),
    )

    assert command[command.index("-c:v") + 1] == "libx264"


def test_export_settings_have_safe_fallbacks(monkeypatch):
    monkeypatch.setenv("SORTER_TRAINING_VIDEO_BITRATE_MBIT", "bad")
    monkeypatch.setenv("SORTER_TRAINING_VIDEO_SEGMENT_SECONDS", "bad")

    assert recorder.target_bitrate() == 8_000_000
    assert recorder.segment_seconds() == 300


def test_export_is_off_by_default(monkeypatch):
    monkeypatch.delenv("SORTER_TRAINING_DATA_EXPORT", raising=False)
    assert not training_export.enabled()
    monkeypatch.setenv("SORTER_TRAINING_DATA_EXPORT", "1")
    assert training_export.enabled()


def test_disabled_export_starts_nothing_and_hooks_are_no_ops(monkeypatch):
    monkeypatch.delenv("SORTER_TRAINING_DATA_EXPORT", raising=False)
    camera_service = SimpleNamespace(get_capture_thread_for_role=lambda role: pytest.fail("camera used"))

    training_export.start(camera_service=camera_service, run_id="run")

    assert not training_export.wants_detections(2)
    assert not training_export.wants_detections(3)
    training_export.offer_detection(3, {"t": 1.0})
    training_export.append_event("run", {"kind": "track_assigned"})


class FakeSubscription:
    def __init__(self):
        self.queue = queue.Queue()
        self.dropped = 0


class FakeCapture:
    latest_frame = None

    def __init__(self):
        self.subscription = FakeSubscription()

    def subscribe_raw(self, maxsize=8):
        return self.subscription

    def unsubscribe_raw(self, sub):
        assert sub is self.subscription


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)


def _detection(t, pieces, frame=(640, 480)):
    return {"t": t, "frame": list(frame), "pieces": pieces, "detections": []}


def test_strip_round_trips_positions_as_percentages():
    detection = _detection(99.95, [
        {"b": [64, 48, 128, 96], "track": 7, "along": 42.25},
        {"b": [0, 0, 640, 480], "track": None, "along": None},
    ])
    nv12, pieces = strip.render(channel_id=3, seq=1234, t=100.0, detection=detection, width=1280)
    height = strip.strip_height(1280)
    assert len(nv12) == 1280 * height * 3 // 2

    decoded = strip.decode(np.frombuffer(nv12[:1280 * height], np.uint8).reshape(height, 1280))
    assert decoded["channel"] == 3
    assert decoded["seq"] == 1234
    assert decoded["t"] == 100.0
    assert decoded["detection_age_ms"] == 50
    assert decoded["pieces"] == pieces == [
        {"track": 7, "along": 42.25, "box": [10.0, 10.0, 20.0, 20.0]},
        {"track": None, "along": None, "box": [0.0, 0.0, 100.0, 100.0]},
    ]


def test_strip_without_detection_says_so_and_fails_crc_when_damaged():
    nv12, pieces = strip.render(channel_id=4, seq=1, t=5.0, detection=None, width=640)
    height = strip.strip_height(640)
    luma = np.frombuffer(nv12[:640 * height], np.uint8).reshape(height, 640).copy()

    assert pieces == []
    assert strip.decode(luma)["detection_age_ms"] is None
    luma[: strip.module_px(640), 200:260] = 255 - luma[: strip.module_px(640), 200:260]
    assert strip.decode(luma) is None


def test_jpeg_size_reads_the_frame_header():
    jpeg = cv2.imencode(".jpg", np.zeros((72, 128, 3), np.uint8))[1].tobytes()
    assert strip.jpeg_size(jpeg) == (128, 72)
    assert strip.jpeg_size(b"not a jpeg") is None


def test_channel_progress_runs_from_drop_middle_to_exit_entry():
    from perception.arcs import channelProgressPct

    assert channelProgressPct(90.0, 90.0) == 0.0
    assert channelProgressPct(45.0, 90.0) == 50.0
    assert channelProgressPct(0.0, 90.0) == 100.0
    assert channelProgressPct(-9.0, 90.0) == 110.0
    assert channelProgressPct(10.0, None) is None


def _recorder(tmp_path, capture, channel_id=3):
    return recorder.CameraTrainingRecorder(
        capture=capture, role=f"c_channel_{channel_id}", channel_id=channel_id, root=tmp_path,
        ffmpeg="ffmpeg", choice=recorder.EncoderChoice("libx264", False),
        logger=SimpleNamespace(warning=lambda message: None),
    )


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg not installed")
def test_recorder_writes_every_frame_with_its_own_strip(tmp_path, monkeypatch):
    monkeypatch.setattr(recorder, "_sorting", lambda: True)
    capture = FakeCapture()
    rec = _recorder(tmp_path, capture)
    rec.start()
    base = time.time()
    for index in range(12):
        image = np.full((480, 640, 3), index * 20, np.uint8)
        jpeg = cv2.imencode(".jpg", image)[1].tobytes()
        sequence = index + 1 if index < 6 else index + 3  # two frames lost after frame 6
        t = base + index / 30
        capture.subscription.queue.put((jpeg, t, sequence))
        # The detection of each frame arrives after the frame itself.
        time.sleep(0.01)
        rec.offer_detection(_detection(t, [{"b": [index * 40, 0, index * 40 + 40, 48],
                                            "track": index, "along": index * 5.0}]))
    _wait_for(lambda: not capture.subscription.queue.qsize() and not rec._pending)
    time.sleep(0.2)
    rec.stop()

    directory = tmp_path / "c_channel_3"
    records = [json.loads(line) for line in (directory / "metadata.jsonl").read_text().splitlines()]
    frames = [r for r in records if r["type"] == "frame"]
    assert [r["i"] for r in frames] == list(range(12))
    assert [r["missed_before"] for r in frames] == [0] * 6 + [2] + [0] * 5
    assert [r["det_t"] for r in frames] == [r["t"] for r in frames]
    assert frames[3]["pieces"] == [{"track": 3, "along": 15.0, "box": [18.75, 0.0, 25.0, 10.0]}]
    assert any(r["type"] == "detection" and r["t"] == frames[0]["t"] for r in records)
    segment = next(r for r in records if r["type"] == "segment")
    assert (segment["v"], segment["width"], segment["height"]) == (4, 640, 480)
    end = next(r for r in records if r["type"] == "segment_end")
    assert end == {"type": "segment_end", "video": frames[0]["video"], "frames": 12, "ok": True}

    video = directory / frames[0]["video"]
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-show_entries",
         "stream=codec_name,width,height,nb_read_frames", "-of", "json", str(video)],
        capture_output=True, text=True, check=True,
    )
    stream = json.loads(probe.stdout)["streams"][0]
    assert stream == {"codec_name": "h264", "width": 640, "height": 480 + strip.strip_height(640),
                      "nb_read_frames": "12"}

    # Every decoded frame carries its own strip, through H.264 compression.
    video_capture = cv2.VideoCapture(str(video))
    for record in frames:
        ok, image = video_capture.read()
        assert ok
        decoded = strip.decode(image)
        assert decoded is not None
        assert decoded["seq"] == record["seq"]
        assert decoded["pieces"] == record["pieces"]
        assert decoded["detection_age_ms"] == 0


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg not installed")
def test_recorder_pauses_while_memory_is_low(tmp_path, monkeypatch):
    monkeypatch.setattr(recorder, "_sorting", lambda: True)
    monkeypatch.setattr(recorder, "available_mb", lambda: 100)
    warnings = []
    capture = FakeCapture()
    rec = _recorder(tmp_path, capture)
    rec.logger = SimpleNamespace(warning=warnings.append)
    rec.start()
    jpeg = cv2.imencode(".jpg", np.zeros((48, 64, 3), np.uint8))[1].tobytes()
    capture.subscription.queue.put((jpeg, time.time(), 1))
    _wait_for(lambda: not capture.subscription.queue.qsize())
    time.sleep(0.1)
    rec.stop()

    assert not (tmp_path / "c_channel_3").exists()
    assert any("paused" in message for message in warnings)


def test_recorder_far_behind_still_finds_each_frames_detection(tmp_path):
    rec = _recorder(tmp_path, FakeCapture())
    base = 1000.0
    # 20 s of detections at 15 Hz arrive before the recorder gets to the first frame.
    for index in range(300):
        rec.offer_detection(_detection(base + index / 15, [{"b": [index, 0, index + 10, 10]}]))
    rec._take_detections()
    assert rec._detection_for(base + 5 / 15)["pieces"] == [{"b": [5, 0, 15, 10]}]
    assert rec._detection_for(base - 1) is None

    # Detections older than DETECTION_KEEP_S are dropped and never label a frame.
    rec.offer_detection(_detection(base + 100, []))
    rec._take_detections()
    assert len(rec._detections) == 1
    assert rec._detection_for(base + 99) is None
    assert rec._detection_for(base + 100 + recorder.DETECTION_KEEP_S + 1) is None
    rec._metadata.close()


def test_rejoin_rematches_frames_written_without_their_detection(tmp_path):
    from training_export import rejoin

    path = tmp_path / "metadata.jsonl"
    records = [{"type": "segment", "video": "a.mp4", "t": 10.0, "width": 640, "height": 480}]
    records += [{"type": "frame", "video": "a.mp4", "i": i, "t": 10.0 + i, "seq": i, "missed_before": 0,
                 "det_t": None, "pieces": []} for i in range(3)]
    records += [{"type": "detection", **_detection(10.0, [{"b": [0, 0, 64, 48], "track": 7, "along": 50.0}])},
                {"type": "detection", **_detection(11.5, [])}]
    path.write_text("".join(json.dumps(r) + "\n" for r in records))

    assert rejoin.rejoin(path) == (3, 0, 3)
    frames = [r for r in map(json.loads, path.read_text().splitlines()) if r["type"] == "frame"]
    assert [r["det_t"] for r in frames] == [10.0, 10.0, 11.5]
    assert frames[0]["pieces"] == [{"track": 7, "along": 50.0, "box": [0.0, 0.0, 10.0, 10.0]}]
    assert frames[2]["pieces"] == []
    assert (tmp_path / "metadata.jsonl.orig").read_text() == "".join(json.dumps(r) + "\n" for r in records)


def test_export_records_c2_c3_and_c4():
    assert [channel for channel, _role in recorder.CHANNELS] == [2, 3, 4]


def test_inference_offers_pieces_with_channel_progress(monkeypatch):
    import math

    from perception.capture import CaptureWorker
    from perception.channel import buildChannelDef
    from perception.inference import InferenceWorker
    from perception.runtime import StubRuntime
    from perception.state import LatestStateSlot
    from perception.tests.test_no_camera_crossover import FakeCapture as FakeCameraThread
    from perception.tests.test_no_camera_crossover import _annulus_polygon

    def bbox_at(angle_deg):
        x = 50.0 + 30.0 * math.cos(math.radians(angle_deg))
        y = 50.0 + 30.0 * math.sin(math.radians(angle_deg))
        return (int(x - 4), int(y - 4), int(x + 4), int(y + 4))

    channel = buildChannelDef(
        channel_id=2, polygon=_annulus_polygon((50, 50), 20, 40), frame_shape=(100, 100),
        section_zero_angle=0.0, drop_arc=(75.0, 105.0), exit_arc=(255.0, 285.0), precise_arc=None,
    )
    ys, xs = np.nonzero(channel.mask)
    crop_x, crop_y = int(xs.min()), int(ys.min())
    boxes = [bbox_at(90.0), bbox_at(172.5)]
    offered = []
    monkeypatch.setattr(training_export, "wants_detections", lambda channel_id: channel_id == 2)
    monkeypatch.setattr(training_export, "offer_detection", lambda channel_id, payload: offered.append(payload))
    camera = FakeCameraThread()
    worker = InferenceWorker(
        capture=CaptureWorker(source_id="c_channel_2", capture_thread=camera),
        runtime=StubRuntime((x1 - crop_x, y1 - crop_y, x2 - crop_x, y2 - crop_y) for x1, y1, x2, y2 in boxes),
        channel_def=channel, slot=LatestStateSlot(),
    )
    worker.start()
    try:
        deadline = time.monotonic() + 2.0
        ts = 0.0
        while not offered and time.monotonic() < deadline:
            ts += 0.05
            camera.push(timestamp=ts)
            time.sleep(0.02)
    finally:
        worker.stop()

    assert worker.errors == 0 and offered, (worker.inferences, worker.errors)
    payload = offered[0]
    assert payload["frame"] == [100, 100]
    along = sorted(piece["along"] for piece in payload["pieces"])
    # The drop arc's middle is 0 %, halfway to the exit about 50 %.
    assert along[0] == pytest.approx(0.0, abs=4)
    assert along[1] == pytest.approx(50.0, abs=4)
