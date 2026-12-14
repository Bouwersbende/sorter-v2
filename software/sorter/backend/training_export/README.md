# Training data export

When enabled, the backend records C-channels 2, 3 and 4 while the sorter is
running, as H.264 MP4 files with a data strip above every frame, plus one JSON
Lines file per camera holding the per-frame data:

```text
training_data_export/
  runs/<run-id>/
    c_channel_2/
      <start>_c2_8mbps_h264_nvenc_0001.mp4
      <start>_c2_8mbps_h264_nvenc_0002.mp4
      metadata.jsonl
    c_channel_3/
      ...
    c_channel_4/
      ...
```

`training_data_export/` is beside `local_state.sqlite` unless
`SORTER_TRAINING_DATA_EXPORT_PATH` points elsewhere. Files rotate every five
minutes so an interrupted run cannot damage a whole shift's video. Nothing is
deleted automatically; archive or remove copied runs before the disk fills.

## Turning it on

The export is off by default, because recording three cameras costs CPU,
memory and disk. Set `SORTER_TRAINING_DATA_EXPORT=1` before starting the
backend to record. While it is off, the recorder is never imported, no FFmpeg
process starts, and no camera frames are subscribed.

All the code is in this package. The rest of the backend reaches it through
the hooks in `__init__.py`:

| Caller | Hook |
|---|---|
| `main.py` | `start()` |
| `perception/inference.py` | `wants_detections()`, `offer_detection()` |
| `machine_investigation.py` | `append_event()`, `stop()`, `export_dir()` |

To remove the feature, delete this package, those call sites and
`tests/test_training_export.py`.

## How it records

The camera already delivers MJPEG. For each frame the recorder draws a small
strip (`strip.py`) and sends it, with the camera's JPEG bytes unchanged, to
one FFmpeg process per camera as two tracks of a Matroska stream, both at the
frame's capture time. FFmpeg decodes the JPEG, stacks the strip above it and
encodes H.264. Python never decodes camera pixels.

Work is split between the GPU and the CPU, and kept small enough that sorting
does not stutter:

- JPEG decoding uses NVDEC (`mjpeg_cuvid`) when a startup probe succeeds, else
  the CPU. If an NVDEC segment fails, that camera falls back to the CPU.
- Encoding uses NVENC when its probe succeeds, else libx264.
- The JPEG's full range is kept and flagged rather than converted, which at 4K
  would cost a CPU core. Decoder and encoder use small surface pools.
- FFmpeg runs at `nice 10`, so the sorter's threads always come first.
- While less than `SORTER_TRAINING_MIN_AVAILABLE_MB` of memory is available,
  the recorders close their segments and pause; they resume once 300 MB more
  is free. The skipped frames show up as `missed_before`.

Measured on a 6-core PC with a GTX 1050 Ti, recording C2 and C3 at 720p/30 fps
and C4 at 4K/12 fps took about half of one CPU core in total and about 700 MB
of memory.

Each frame waits up to 0.6 s for the detection made on it, so its strip shows
where the pieces were in that frame. When inference skipped the frame, the
strip uses the newest earlier detection and says how much older it is.

Frames are written as variable-frame-rate video at their capture times. If
frames are lost, the video has a real gap: it is not shortened, and no frame
is repeated to fill it. The backend logs a warning at most every 30 seconds
while frames are being missed.

## The data strip

Every frame of the video is the camera image with a strip stacked on top. The
strip is `10 × m` pixels high, where `m` is the module size: the frame width
divided by 320, rounded to an even number (4 at 1280 wide, 12 at 3840). Its
top six module rows are a barcode; the bottom four hold the same data as text:

```text
C3 2026-11-03 10:15:02.123 #12345 | det 40ms old | 2 pcs | T7 42.1% @51.2,20.3 | T9 -- @10.0,8.5
```

Every position is a percentage, so it means the same at any resolution:

- `along`: where the piece is along the channel, 0 % at the middle of the
  drop arc and 100 % where its centre reaches the real exit. Below 0 is behind
  the drop arc, above 100 inside the exit. It is measured in degrees around
  the channel, not pixels. `--` when the channel has no drop and exit arcs.
- `box`: the piece's box as x1, y1, x2, y2 in percent of the camera image's
  width and height (the image below the strip, not counting it).

The barcode is 320 modules across and six rows high, black for 0 and white
for 1, read row by row, most significant bit first. `strip.decode(image)`
reads it from a decoded frame, also after the video is scaled
proportionally, and returns None when its CRC does not match. Layout,
big-endian:

| Field | Type | Meaning |
|---|---|---|
| magic | 2 bytes | `SB` |
| version | u8 | strip format, 1 |
| channel | u8 | C-channel number |
| pieces seen | u8 | pieces on the channel |
| pieces stored | u8 | pieces that follow (at most 18) |
| seq | u32 | camera frame counter |
| t | f64 | capture time, Unix seconds |
| detection age | i16 | ms the detection is older than the frame; 32767 none |
| per piece: track | i16 | tracker id; -1 none |
| per piece: along | i16 | % × 100; -32768 none |
| per piece: x1 y1 x2 y2 | 4 × u16 | % × 100 |
| crc | u16 | CRC-16/CCITT of everything before it |

## metadata.jsonl

One JSON object per line. `t` is always the camera's capture timestamp (Unix
seconds), and is the join key between all record types and between cameras.

| `type` | Fields | Meaning |
|---|---|---|
| `segment` | `v`, `video`, `ch`, `role`, `encoder`, `decoder`, `bitrate`, `t`, `width`, `height`, `strip_height` | A new MP4 file starts; `width`/`height` are the camera image's |
| `frame` | `video`, `i`, `t`, `seq`, `missed_before`, `det_t`, `pieces` | Frame `i` (0-based) of `video`, with the pieces its strip shows |
| `detection` | `t`, `infer_ms`, `conf`, `frame`, `crop`, `pieces`, `detections`, `merged` | Model result for the frame with the same `t` |
| `event` | `piece`, `kind`, `t`, `data` | Piece event (track, capture, classification) |
| `segment_end` | `video`, `frames`, `ok` | The MP4 file is closed; `frames` should match its frame count |

`missed_before` counts camera frames lost just before this one. `seq` is the
camera's frame counter; each camera counts independently. `det_t` is the `t`
of the detection the strip used, or null when there was none yet.

A frame's `pieces` match its strip: `track`, `along` and `box` in percent, as
above. A detection's `pieces` are the final on-channel pieces, leading first,
in camera pixels (`b`) with `track`, `zone` (0 none, 1 drop, 2 exit, 3
precise) and `along`; `frame` is the image size they refer to. Its
`detections` are every box in the crop: `b` (x1, y1, x2, y2), `primary` and
`margin` zone flags, and `track`. A classification event only appears once
its result exists, so it normally comes later than the first detection of
that piece.

A detection is written when inference finishes, so it can appear after its
frame. Near a rotation it can follow the next `segment` record; join on `t`,
not on line order.

The recorder keeps 30 seconds of detections, so a frame written while the
recorder runs behind the camera still gets its own detection. Runs recorded
before that kept only 64, and frames written more than about 4 seconds late
were recorded with no detection. To re-match the frames of such a run (the
original file stays beside it as `metadata.jsonl.orig`; the strip in the
videos is not changed):

```bash
uv run python -m training_export.rejoin training_data_export/runs/<run-id>
```

Reading frame `i` of a video, without the strip:

```python
import cv2, json

frames = [r for r in map(json.loads, open("metadata.jsonl")) if r["type"] == "frame"]
segment = next(r for r in map(json.loads, open("metadata.jsonl"))
               if r["type"] == "segment" and r["video"] == video_name)
cap = cv2.VideoCapture(video_path)
for record in (r for r in frames if r["video"] == video_name):
    ok, image = cap.read()  # image is frame record["i"]
    camera_image = image[segment["strip_height"]:]
```

## Video format

H.264, 4:2:0 full range (`yuvj420p`), MP4, variable frame rate. Any decoder
works, including NVDEC on a training computer. The MP4 comment field names
the channel, encoder, decoder, strip layout and format version.
`ffprobe -show_streams -show_format <file>` inspects one file.

FFmpeg must be on `PATH` (or set `SORTER_FFMPEG_PATH`). If it is missing, the
backend logs a warning and sorts without recording.

## Settings

| Environment variable | Default | Purpose |
|---|---:|---|
| `SORTER_TRAINING_DATA_EXPORT` | `0` | Set to `1` to record |
| `SORTER_TRAINING_DATA_EXPORT_PATH` | beside `local_state.sqlite` | Export root on another disk |
| `SORTER_FFMPEG_PATH` | `ffmpeg` on `PATH` | Explicit FFmpeg executable |
| `SORTER_TRAINING_VIDEO_DECODER` | `auto` | `auto`, `nvdec`, or `software` |
| `SORTER_TRAINING_VIDEO_ENCODER` | `auto` | `auto`, `nvenc`, or `software` |
| `SORTER_TRAINING_VIDEO_BITRATE_MBIT` | `8` | Target H.264 bitrate |
| `SORTER_TRAINING_VIDEO_SEGMENT_SECONDS` | `300` | File rotation interval |
| `SORTER_TRAINING_MIN_AVAILABLE_MB` | `700` | Pause recording below this much available memory |
| `SORTER_TRAINING_NVENC_PRESET` | `p4` | NVENC preset |
| `SORTER_TRAINING_X264_PRESET` | `veryfast` | CPU fallback preset |

Format version 3 recordings (C3 and C4 only) have no strip; they hold the
same image and metadata without the `pieces`, `det_t` and size fields.
Recordings from before version 3 have an older strip drawn above each image
that `strip.decode` does not read.
