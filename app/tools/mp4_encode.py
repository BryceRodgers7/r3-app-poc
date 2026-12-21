#!/usr/bin/env python3
"""Stand-alone MP4 encode engine: recorded MKV segments -> one MP4 per game per camera.

For each session it reads  <root>/sessions/<session>/recording/game_NNN/<feed_id>/segment_*.mkv,
concatenates the segments of each (game, camera) and encodes them to
<session>/processed/<date>_<scheduled time>_game<N>_<camera short_name>.mp4
(date, time and camera names come from the session's session.json).
When every game and camera has an MP4, session.json is marked finalized.

Encoding runs on the GPUs when it can (Intel Quick Sync decode, NVIDIA NVENC
encode) and falls back to the CPU (x264) per file when it cannot. Source MKVs
are never modified. Re-running skips MP4s that already exist.

This module uses only the standard library plus ffmpeg/ffprobe binaries, and
imports nothing from the rest of `app`, so it can be run on its own or copied
to another PC. The in-app "Post-process & Exit" path reuses the same functions.

    python -m app.tools.mp4_encode session_038
    python -m app.tools.mp4_encode --all --root D:/SportsReplay
    python -m app.tools.mp4_encode session_038 --dry-run
    python -m app.tools.mp4_encode session_038 --no-gpu

Exit codes: 0 all done, 1 at least one session or file failed,
2 could not start (ffmpeg missing, session refused, lock held).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Sequence

LOGGER = logging.getLogger(__name__)

DEFAULT_ROOT = Path("C:/SportsReplay")
MANIFEST_FILENAME = "session.json"
PROCESSED_DIRNAME = "processed"
# A game's play markers sit beside its MP4s: <prefix>_game<N>_plays.json.
PLAYS_SIDECAR_SUFFIX = "plays.json"
# Same name the in-app post-session processor uses, so the two cannot run on
# one session at the same time.
LOCK_FILENAME = ".processing.lock"

# A session in any other state (recording, stopped, created, archived) is
# skipped unless forced: it may be live, empty, or already shipped.
PROCESSABLE_STATES = frozenset({"finalized", "dirty"})

# Searched after PATH. MSYS2 UCRT64 is the documented dev setup and is often
# not on PATH.
FALLBACK_FFMPEG_DIRS = (Path("C:/msys64/ucrt64/bin"),)

GPU_ENCODER = "h264_nvenc"   # NVIDIA
GPU_DECODER = "mjpeg_qsv"    # Intel Quick Sync iGPU

PROFILE_QSV_NVENC = "qsv+nvenc"   # Intel decode, NVIDIA encode
PROFILE_NVENC = "nvenc"           # CPU decode, NVIDIA encode
PROFILE_CPU = "cpu"               # CPU decode, x264

STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

OUTCOME_DONE = "done"
OUTCOME_SKIPPED = "skipped"
OUTCOME_FAILED = "failed"

# If video starts later than audio by more than this in a game's first segment,
# the difference is an audio-only prefix from inter-game downtime. 50 ms
# tolerates the harmless ~20-30 ms stream-priming offset of a clean recording.
AUDIO_LEAK_THRESHOLD_SECONDS = 0.05

# An output whose length differs from the segments' total by more than this is
# treated as damaged (a dropped or skipped stretch) and discarded.
DURATION_TOLERANCE_MIN_SECONDS = 1.0
DURATION_TOLERANCE_FRACTION = 0.005

PROBE_TIMEOUT_SECONDS = 60
PROBE_WORKERS = 8
# A segment whose probe fails is probed once more, after this pause, before its
# camera's export is refused. Two exports in 99 (sessions 036 and 097) were
# refused over a segment that was intact and probed fine afterwards; each took
# about 61 s to fail, i.e. one ffprobe call ran into PROBE_TIMEOUT_SECONDS.
PROBE_RETRY_DELAY_SECONDS = 2.0

# No -s / -r: resolution and frame rate stay as they are in the input.
_CPU_VIDEO_ARGS = ("-c:v", "libx264", "-preset", "fast", "-crf", "23")
# p3 matches the decode-bound speed; p5 + -tune hq was ~40% slower for no real gain here.
_GPU_VIDEO_ARGS = ("-c:v", GPU_ENCODER, "-preset", "p3", "-rc", "vbr", "-cq", "23", "-b:v", "0")

# The MJPEG source is full-range; without out_range=tv the H.264 would carry the
# full-range flag (ffprobe shows yuvj420p) and some players look washed out.
_CPU_FILTER = "scale=out_range=tv"
# mjpeg_qsv hands back the full-range data labelled as limited range, so the
# input range must be stated or the output is not compressed to 16-235.
_QSV_FILTER = "scale=in_range=pc:out_range=tv"

# H.264 levels worth choosing between (ITU-T H.264 table A-1): name, maximum
# macroblocks (16x16) per second, maximum frame size in macroblocks. The level
# must cover the picture. NVENC refuses to open an encoder whose level is too low
# ("Could not open encoder: Invalid argument"), so a fixed 4.1 failed every 1080p60
# session (1080p60 is 489,600 macroblocks/s; 4.1 allows 245,760) and each camera
# silently fell back to the CPU.
_H264_LEVELS: tuple[tuple[str, int, int], ...] = (
    ("4.1", 245_760, 8_192),      # up to 1080p30
    ("4.2", 522_240, 8_704),      # 1080p60
    ("5.0", 589_824, 22_080),
    ("5.1", 983_040, 36_864),     # 4K30, 1080p120
    ("5.2", 2_073_600, 36_864),   # 4K60
)
DEFAULT_H264_LEVEL = "4.1"
# When the first segment cannot be probed for its size and frame rate: high
# enough for 1080p60 and anything smaller or slower.
UNKNOWN_FORMAT_H264_LEVEL = "4.2"


class FfmpegNotFoundError(RuntimeError):
    """ffmpeg or ffprobe could not be located."""


class SessionLockedError(RuntimeError):
    """Another processing run holds the session lock."""


@dataclass(frozen=True, slots=True)
class Profile:
    name: str
    input_args: tuple[str, ...]   # placed before -i
    video_args: tuple[str, ...]
    video_filter: str


PROFILES: dict[str, Profile] = {
    PROFILE_QSV_NVENC: Profile(PROFILE_QSV_NVENC, ("-c:v", GPU_DECODER), _GPU_VIDEO_ARGS, _QSV_FILTER),
    PROFILE_NVENC: Profile(PROFILE_NVENC, (), _GPU_VIDEO_ARGS, _CPU_FILTER),
    PROFILE_CPU: Profile(PROFILE_CPU, (), _CPU_VIDEO_ARGS, _CPU_FILTER),
}


@dataclass(frozen=True, slots=True)
class Tools:
    ffmpeg: str
    ffprobe: str


@dataclass(frozen=True, slots=True)
class EncodeJob:
    """One MP4 to produce: the ordered segments of a single game and camera."""

    label: str                    # "game_001/ndi_1", for logs and progress
    out: Path
    segments: tuple[Path, ...]


@dataclass(frozen=True, slots=True)
class EncodeResult:
    label: str
    out: Path
    status: str                   # STATUS_SUCCESS | STATUS_FAILED | STATUS_SKIPPED
    profile: str | None = None    # profile that produced the file
    error: str | None = None
    size_bytes: int | None = None
    media_seconds: float | None = None
    started_at: str = ""
    finished_at: str = ""


ProgressCallback = Callable[[int, int, str], None]


# --------------------------------------------------------------------
# Locating ffmpeg
# --------------------------------------------------------------------


CLI_FFMPEG_HINT = "or pass --ffmpeg C:/path/to/ffmpeg.exe."


def locate_tools(
    ffmpeg_override: str | Path | None = None,
    *,
    hint: str = CLI_FFMPEG_HINT,
) -> Tools:
    """Find ffmpeg and ffprobe; raise `FfmpegNotFoundError` with a fix hint.

    `hint` finishes the "not found" message; callers that are not a command
    line (the app) pass where *they* configure the path.
    """
    exe = ".exe" if os.name == "nt" else ""
    if ffmpeg_override is not None:
        ffmpeg = Path(ffmpeg_override)
        if not ffmpeg.exists():
            raise FfmpegNotFoundError(f"ffmpeg path {ffmpeg} does not exist")
    else:
        located = shutil.which("ffmpeg")
        if located is not None:
            ffmpeg = Path(located)
        else:
            ffmpeg = next(
                (d / f"ffmpeg{exe}" for d in FALLBACK_FFMPEG_DIRS if (d / f"ffmpeg{exe}").exists()),
                None,
            )
            if ffmpeg is None:
                raise FfmpegNotFoundError(
                    "ffmpeg not found on PATH. Install it (MSYS2: "
                    f"`pacman -S mingw-w64-ucrt-x86_64-ffmpeg`) {hint}"
                )
            LOGGER.info("ffmpeg not on PATH; using %s", ffmpeg)
    sibling = ffmpeg.parent / f"ffprobe{exe}"
    ffprobe = str(sibling) if sibling.exists() else shutil.which("ffprobe")
    if not ffprobe:
        raise FfmpegNotFoundError(f"ffprobe not found next to {ffmpeg} or on PATH")
    return Tools(ffmpeg=str(ffmpeg), ffprobe=ffprobe)


def _process_flags(*, low_priority: bool) -> int:
    if sys.platform != "win32":
        return 0
    flags = subprocess.CREATE_NO_WINDOW
    if low_priority:
        # Below-normal so a running app is not starved by the encode.
        flags |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
    return flags


CUDA_VISIBLE_ENV = "CUDA_VISIBLE_DEVICES"
# The app sets CUDA_VISIBLE_DEVICES=-1 on its own process to keep the NDI
# library off CUDA (app/media/ndi_decode.py), and sets this marker with it.
# ffmpeg would inherit both and lose NVENC.
APP_HID_CUDA_ENV = "R3_APP_HID_CUDA"


def _child_environment() -> dict[str, str] | None:
    """Environment for ffmpeg and ffprobe, or None to inherit ours unchanged."""
    if APP_HID_CUDA_ENV not in os.environ:
        return None
    env = dict(os.environ)
    del env[APP_HID_CUDA_ENV]
    env.pop(CUDA_VISIBLE_ENV, None)
    return env


def _run(command: Sequence[str], *, low_priority: bool = False, timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(command),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=_process_flags(low_priority=low_priority),
        check=False,
        env=_child_environment(),
    )


def _lists_codec(ffmpeg: str, flag: str, name: str) -> bool:
    try:
        result = _run([ffmpeg, "-hide_banner", flag], timeout=PROBE_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return re.search(rf"\s{re.escape(name)}\s", result.stdout) is not None


def has_encoder(ffmpeg: str, name: str) -> bool:
    """True when this ffmpeg build lists the encoder (not proof a GPU is present)."""
    return _lists_codec(ffmpeg, "-encoders", name)


def has_decoder(ffmpeg: str, name: str) -> bool:
    """True when this ffmpeg build lists the decoder (not proof a GPU is present)."""
    return _lists_codec(ffmpeg, "-decoders", name)


# --------------------------------------------------------------------
# Encode profiles
# --------------------------------------------------------------------


def h264_level(width: int, height: int, fps: float) -> str:
    """The lowest H.264 level in `_H264_LEVELS` that covers this picture and frame rate."""
    macroblocks = -(-width // 16) * -(-height // 16)   # ceil(w/16) * ceil(h/16)
    rate = macroblocks * fps
    for name, max_rate, max_frame in _H264_LEVELS:
        if macroblocks <= max_frame and rate <= max_rate:
            return name
    return _H264_LEVELS[-1][0]


def encode_args(profile: str, level: str = DEFAULT_H264_LEVEL) -> list[str]:
    spec = PROFILES[profile]
    return [
        "-map", "0:v:0", "-map", "0:a:0?",
        *spec.video_args,
        "-maxrate", "5000k", "-bufsize", "10000k",
        "-profile:v", "high", "-level", level, "-pix_fmt", "yuv420p",
        "-vf", spec.video_filter, "-color_range", "tv",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
    ]


def build_command(
    ffmpeg: str,
    list_file: Path,
    out: Path,
    profile: str,
    *,
    skip_seconds: float = 0.0,
    level: str = DEFAULT_H264_LEVEL,
) -> list[str]:
    """Full ffmpeg argv to encode the concat list to `out` with one profile.

    `skip_seconds` is an output-side `-ss` (after `-i`) that decodes and
    discards a leading audio-only prefix. Input-side `-ss` on the concat
    demuxer is rejected ("could not seek"), and `-avoid_negative_ts make_zero`
    then pins the kept timeline to 0. `level` is the H.264 level; see
    `h264_level`.
    """
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        *PROFILES[profile].input_args,
        "-f", "concat", "-safe", "0", "-i", str(list_file),
    ]
    if skip_seconds > 0:
        command += ["-ss", f"{skip_seconds:.6f}"]
    command += encode_args(profile, level)
    command += ["-avoid_negative_ts", "make_zero", str(out)]
    return command


def describe_profiles(chain: Sequence[str]) -> str:
    """Short, operator-facing description of what `chain` will encode with.

    Describes the first choice and notes that later ones are fallbacks, for
    example "Intel + NVIDIA GPUs (falls back to the CPU per file)".
    """
    if not chain:
        return "no encoder available"
    names = {
        PROFILE_QSV_NVENC: "Intel + NVIDIA GPUs",
        PROFILE_NVENC: "NVIDIA GPU",
        PROFILE_CPU: "the CPU",
    }
    first = names.get(chain[0], chain[0])
    if len(chain) > 1:
        return f"{first} (falls back to the CPU per file)"
    return first


def _make_probe_clip(tools: Tools, directory: Path) -> Path | None:
    """A one-second MJPEG MKV like the recorder's, for test-encoding profiles."""
    clip = directory / "probe.mkv"
    try:
        result = _run(
            [tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc=duration=1:size=640x360:rate=30",
             "-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-q:v", "3", str(clip)],
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return clip if result.returncode == 0 and clip.exists() else None


def _profile_works(tools: Tools, profile: str, clip: Path, directory: Path) -> bool:
    out = directory / f"probe_{profile.replace('+', '_')}.mp4"
    command = [
        tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        *PROFILES[profile].input_args, "-i", str(clip), *encode_args(profile), str(out),
    ]
    try:
        result = _run(command, low_priority=True, timeout=PROBE_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOGGER.warning("%s test encode could not run: %s", profile, exc)
        return False
    if result.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        LOGGER.warning("%s test encode failed: %s", profile, result.stderr.strip()[-300:])
        return False
    return True


def plan_profiles(tools: Tools, *, gpu: bool = True, verify: bool = True) -> tuple[str, ...]:
    """Encode profiles to try per file, best first; the CPU is always last.

    `-encoders` only shows what the ffmpeg build supports, not that a GPU is
    present, so with `verify` each GPU profile is test-encoded once up front.
    That keeps a machine without a usable GPU from paying for a failed attempt
    on every file. The per-file fallback in `encode_job` still covers a GPU
    that fails mid-run.
    """
    if not gpu:
        return (PROFILE_CPU,)
    if not has_encoder(tools.ffmpeg, GPU_ENCODER):
        LOGGER.warning("this ffmpeg has no %s encoder; using the CPU", GPU_ENCODER)
        return (PROFILE_CPU,)
    with tempfile.TemporaryDirectory(prefix="mp4enc_probe_") as tmp:
        directory = Path(tmp)
        clip = _make_probe_clip(tools, directory) if verify else None
        if verify and clip is None:
            LOGGER.warning("could not build a test clip; GPU profiles are not verified")

        def works(profile: str) -> bool:
            return clip is None or _profile_works(tools, profile, clip, directory)

        # NVENC is shared by both GPU profiles, so if it fails the Intel-decode
        # variant cannot work either.
        if not works(PROFILE_NVENC):
            LOGGER.warning("NVENC test encode failed; using the CPU")
            return (PROFILE_CPU,)
        chain: list[str] = []
        if not has_decoder(tools.ffmpeg, GPU_DECODER):
            LOGGER.warning("this ffmpeg has no %s decoder; decoding on the CPU", GPU_DECODER)
        elif works(PROFILE_QSV_NVENC):
            chain.append(PROFILE_QSV_NVENC)
        else:
            LOGGER.warning("Intel Quick Sync decode unavailable; decoding on the CPU")
        chain += [PROFILE_NVENC, PROFILE_CPU]
        return tuple(chain)


# --------------------------------------------------------------------
# Probing
# --------------------------------------------------------------------


def probe_duration(ffprobe: str, path: Path) -> float | None:
    """Duration in seconds, or None when the file cannot be read.

    Says why in the log (a timeout, an ffprobe that would not start, or ffprobe
    printing no duration), so a refused segment can be told apart from a slow one.
    """
    try:
        result = _run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        LOGGER.warning("ffprobe timed out after %ds on %s", PROBE_TIMEOUT_SECONDS, path.name)
        return None
    except OSError as exc:
        LOGGER.warning("ffprobe could not run on %s: %s", path.name, exc)
        return None
    try:
        return float(result.stdout.strip())
    except ValueError:
        LOGGER.warning("ffprobe gave no duration for %s (exit %s): %s",
                       path.name, result.returncode, result.stderr.strip()[-200:] or "no error text")
        return None


def probe_video_format(ffprobe: str, path: Path) -> tuple[int, int, float] | None:
    """(width, height, frames per second) of the first video stream, or None.

    None when the file cannot be probed or reports no usable frame rate; the
    caller then falls back to `UNKNOWN_FORMAT_H264_LEVEL`.
    """
    try:
        result = _run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,r_frame_rate", "-of", "csv=p=0", str(path)],
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        width_text, height_text, rate_text = result.stdout.strip().splitlines()[0].split(",")
        width, height = int(width_text), int(height_text)
        numerator, _, denominator = rate_text.partition("/")
        fps = float(numerator) / float(denominator or 1)
    except (ValueError, IndexError, ZeroDivisionError):
        return None
    if width <= 0 or height <= 0 or fps <= 0:
        return None
    return width, height, fps


def probe_audio_leak(ffprobe: str, segment: Path) -> float:
    """Seconds of audio-only data before the first video frame of `segment`.

    A game after the first in one app run starts with the audio that queued up
    during the inter-game downtime, while video takes a moment to deliver its
    first frame. Without a trim the MP4 opens on a blank video prefix. Returns
    0 when there is no leak, the segment has no audio, or probing fails (the
    best-effort fallback is the untrimmed encode).
    """
    try:
        result = _run(
            [ffprobe, "-v", "error", "-show_entries", "stream=codec_type,start_time",
             "-of", "json", str(segment)],
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        LOGGER.debug("ffprobe failed for %s", segment, exc_info=True)
        return 0.0
    if result.returncode != 0:
        return 0.0
    try:
        streams = json.loads(result.stdout).get("streams", [])
    except json.JSONDecodeError:
        return 0.0
    starts: dict[str, float] = {}
    for stream in streams:
        kind, raw = stream.get("codec_type"), stream.get("start_time")
        if raw is None or kind in starts:
            continue
        try:
            starts[kind] = float(raw)
        except (TypeError, ValueError):
            continue
    if "video" not in starts or "audio" not in starts:
        return 0.0
    delta = starts["video"] - starts["audio"]
    return delta if delta > AUDIO_LEAK_THRESHOLD_SECONDS else 0.0


def _probe_durations(ffprobe: str, paths: Sequence[Path]) -> list[float | None]:
    with ThreadPoolExecutor(max_workers=max(1, min(PROBE_WORKERS, len(paths)))) as pool:
        return list(pool.map(lambda p: probe_duration(ffprobe, p), paths))


def _probe_segment_durations(ffprobe: str, paths: Sequence[Path], label: str) -> list[float | None]:
    """`_probe_durations`, with each segment that failed probed once more.

    The second look comes after `PROBE_RETRY_DELAY_SECONDS`. A segment that is
    really damaged fails again at once (ffprobe rejects it in milliseconds), so
    a retry costs a damaged file only the pause; one that merely stalled the
    first probe is read normally.
    """
    durations = _probe_durations(ffprobe, paths)
    failed = [i for i, d in enumerate(durations) if d is None]
    if not failed:
        return durations
    LOGGER.warning("%s: could not read %s; checking again in %.0fs", label,
                   ", ".join(paths[i].name for i in failed), PROBE_RETRY_DELAY_SECONDS)
    if PROBE_RETRY_DELAY_SECONDS > 0:
        time.sleep(PROBE_RETRY_DELAY_SECONDS)
    for i, duration in zip(failed, _probe_durations(ffprobe, [paths[i] for i in failed])):
        if duration is not None:
            LOGGER.info("%s: %s read on the second try", label, paths[i].name)
            durations[i] = duration
    return durations


# --------------------------------------------------------------------
# Session lock
# --------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        # os.kill(pid, 0) would TERMINATE the process on Windows; ask politely.
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        process_query_limited_information, still_active, access_denied = 0x1000, 259, 5
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return ctypes.get_last_error() == access_denied   # exists, but not ours to query
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_lock_pid(lock_path: Path) -> int | None:
    try:
        return int(lock_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


@contextmanager
def session_lock(session_dir: Path) -> Iterator[Path]:
    """Claim `<session>/.processing.lock` for the duration of the run.

    Created atomically (`O_EXCL`) so two runs cannot both start. The file holds
    the owner's PID; a lock whose owner is no longer running (a crashed run)
    is reclaimed instead of blocking until someone deletes it by hand.
    """
    lock_path = session_dir / LOCK_FILENAME
    fd = None
    for attempt in (1, 2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            break
        except FileExistsError:
            holder = _read_lock_pid(lock_path)
            if attempt == 1 and holder is not None and not _pid_alive(holder):
                LOGGER.warning("%s: removing stale lock left by dead process %d", session_dir.name, holder)
                try:
                    lock_path.unlink()
                except OSError:
                    pass
                continue
            if holder is not None:
                raise SessionLockedError(
                    f"{session_dir.name} is being processed by another run (process {holder}); "
                    f"if that is wrong, delete {lock_path}"
                ) from None
            raise SessionLockedError(
                f"{lock_path} exists and its owner is unknown; delete it if no other run is active"
            ) from None
    assert fd is not None
    try:
        os.write(fd, str(os.getpid()).encode("utf-8"))
        os.close(fd)
        yield lock_path
    finally:
        try:
            lock_path.unlink()
        except OSError:
            LOGGER.warning("could not remove lock file %s", lock_path)


# --------------------------------------------------------------------
# Segments and encoding
# --------------------------------------------------------------------


def concat_line(path: Path) -> str:
    escaped = path.resolve().as_posix().replace("'", "'\\''")
    return f"file '{escaped}'\n"


def usable_segments(segments: Sequence[Path], label: str) -> list[Path]:
    """Drop 0-byte files. Stopping a recording leaves the next, never-written
    segment behind empty; it holds no video. A damaged non-empty file is kept
    so that it gets refused rather than silently cut out."""
    kept: list[Path] = []
    for path in segments:
        try:
            empty = path.stat().st_size == 0
        except OSError:
            kept.append(path)   # unreadable: let the probe refuse it by name
            continue
        if empty:
            LOGGER.warning("%s: skipping empty file %s", label, path.name)
        else:
            kept.append(path)
    return kept


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_output(
    result: subprocess.CompletedProcess,
    partial: Path,
    ffprobe: str,
    expected_seconds: float,
) -> str | None:
    """None when the encode produced a good file, else why not."""
    if result.returncode != 0:
        return f"ffmpeg exited {result.returncode}: {result.stderr.strip()[-500:]}"
    if not partial.exists() or partial.stat().st_size == 0:
        return "ffmpeg produced no output"
    actual = probe_duration(ffprobe, partial)
    if actual is None:
        return "the encoded file cannot be read"
    tolerance = max(DURATION_TOLERANCE_MIN_SECONDS, expected_seconds * DURATION_TOLERANCE_FRACTION)
    if abs(actual - expected_seconds) > tolerance:
        return f"output is {actual:.1f}s but the segments total {expected_seconds:.1f}s"
    return None


def encode_job(tools: Tools, job: EncodeJob, chain: Sequence[str]) -> EncodeResult:
    """Encode one game/camera. Never raises for an encode problem; the result says why.

    Refuses to start when any segment is unreadable: ffmpeg's concat demuxer
    silently skips a segment it cannot open, which would cut that stretch out
    of the game. The output is written as `*.partial.mp4` and only renamed
    into place once it passes the length check, so a crash cannot leave a
    truncated file under the final name. A profile whose output fails the
    check counts as failed and the next profile is tried.
    """
    started_at = _utc_now()
    started = time.monotonic()

    def failed(message: str) -> EncodeResult:
        LOGGER.error("%s: %s", job.label, message)
        return EncodeResult(job.label, job.out, STATUS_FAILED, error=message,
                            started_at=started_at, finished_at=_utc_now())

    segments = usable_segments(job.segments, job.label)
    if not segments:
        return failed("no non-empty segments to encode")
    durations = _probe_segment_durations(tools.ffprobe, segments, job.label)
    unreadable = [p.name for p, d in zip(segments, durations) if d is None]
    if unreadable:
        return failed(f"unreadable segment(s) {', '.join(unreadable)} (checked twice); not encoding")

    leak = probe_audio_leak(tools.ffprobe, segments[0])
    if leak > 0:
        LOGGER.info("%s: trimming %.3fs audio-only prefix from the first segment", job.label, leak)
    expected = max(0.0, sum(d for d in durations if d is not None) - leak)

    video_format = probe_video_format(tools.ffprobe, segments[0])
    if video_format is None:
        level = UNKNOWN_FORMAT_H264_LEVEL
        LOGGER.info("%s: could not read the picture size and frame rate; H.264 level %s", job.label, level)
    else:
        level = h264_level(*video_format)
        LOGGER.info("%s: %dx%d at %.2f fps, H.264 level %s", job.label, *video_format, level)

    try:
        job.out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return failed(f"cannot create {job.out.parent}: {exc}")
    partial = job.out.with_suffix(".partial.mp4")
    last_error = "no encode profile available"
    try:
        with tempfile.TemporaryDirectory(prefix="mp4enc_") as tmp:
            list_file = Path(tmp) / "segments.txt"
            list_file.write_text("".join(concat_line(p) for p in segments), encoding="utf-8")
            for index, profile in enumerate(chain):
                partial.unlink(missing_ok=True)
                LOGGER.info("%s: encoding %d segment(s) [%s]", job.label, len(segments), profile)
                try:
                    result = _run(build_command(tools.ffmpeg, list_file, partial, profile,
                                                skip_seconds=leak, level=level),
                                  low_priority=True)
                    error = _check_output(result, partial, tools.ffprobe, expected)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    error = f"could not run ffmpeg: {exc}"
                if error is None:
                    partial.replace(job.out)
                    elapsed = time.monotonic() - started
                    LOGGER.info("%s: done in %.0fs (%.1fx realtime) [%s]", job.label, elapsed,
                                expected / elapsed if elapsed > 0 else 0.0, profile)
                    return EncodeResult(job.label, job.out, STATUS_SUCCESS, profile=profile,
                                        size_bytes=job.out.stat().st_size, media_seconds=expected,
                                        started_at=started_at, finished_at=_utc_now())
                last_error = f"{profile}: {error}"
                partial.unlink(missing_ok=True)
                if index < len(chain) - 1:
                    LOGGER.warning("%s: %s; retrying with %s", job.label, last_error, chain[index + 1])
    finally:
        partial.unlink(missing_ok=True)   # also on Ctrl+C or an unexpected error
    return failed(last_error)


def already_encoded(out: Path) -> bool:
    """An MP4 only ever appears under its final name after passing verification
    (renamed from `.partial.mp4`), so any non-empty one is complete."""
    try:
        return out.stat().st_size > 0
    except OSError:
        return False


def run_jobs(
    tools: Tools,
    jobs: Sequence[EncodeJob],
    chain: Sequence[str],
    *,
    overwrite: bool = False,
    progress_callback: ProgressCallback | None = None,
) -> list[EncodeResult]:
    """Encode every job; one failure does not stop the rest.

    `progress_callback(processed, total, label)` fires after each job,
    including skipped ones.
    """
    results: list[EncodeResult] = []
    total = len(jobs)
    for index, job in enumerate(jobs, start=1):
        if not overwrite and already_encoded(job.out):
            LOGGER.info("%s: %s already done, skipping", job.label, job.out.name)
            results.append(EncodeResult(job.label, job.out, STATUS_SKIPPED))
        else:
            results.append(encode_job(tools, job, chain))
        if progress_callback is not None:
            try:
                progress_callback(index, total, job.label)
            except Exception:
                # A torn-down dialog must not abort the remaining encodes.
                LOGGER.exception("progress_callback raised")
    return results


# --------------------------------------------------------------------
# Session folders
# --------------------------------------------------------------------


def read_manifest(session_dir: Path) -> dict | None:
    try:
        manifest = json.loads((session_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return manifest if isinstance(manifest, dict) else None


def write_manifest(session_dir: Path, manifest: dict) -> None:
    path = session_dir / MANIFEST_FILENAME
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    tmp.replace(path)


def filename_prefix(session_dir: Path, manifest: dict) -> str:
    """`YYYY-MM-DD_HHMM` from the match block, else from the session's creation time."""
    match = manifest.get("match") or {}
    date, start = match.get("date"), match.get("scheduled_start_time")
    if date and start:
        return f"{date}_{str(start).replace(':', '')}"
    LOGGER.warning("%s: no match date/time in session.json; using the session's creation time", session_dir.name)
    try:
        created = datetime.fromisoformat(manifest["created_at"]).astimezone()
    except (KeyError, ValueError):
        created = datetime.fromtimestamp(session_dir.stat().st_mtime)
    return created.strftime("%Y-%m-%d_%H%M")


def safe_name(text: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", text).strip().replace(" ", "_")


def segment_files(camera_dir: Path) -> list[Path]:
    """The camera's `.mkv` segments in recording order (by trailing number)."""
    def number(path: Path) -> int:
        digits = re.findall(r"\d+", path.stem)
        return int(digits[-1]) if digits else 0

    return sorted(camera_dir.glob("*.mkv"), key=number)


def camera_names(manifest: dict | None) -> dict[str, str | None]:
    """feed_id -> short_name from the session manifest's camera list."""
    cameras = (manifest or {}).get("cameras") or []
    return {c["feed_id"]: c.get("short_name") for c in cameras if "feed_id" in c}


def _game_number(game_subdir: str) -> int | str:
    suffix = game_subdir.split("_", 1)[-1]
    return int(suffix) if suffix.isdigit() else suffix


def mp4_output_path(
    out_dir: Path,
    prefix: str,
    game_subdir: str,
    feed_id: str,
    names: dict[str, str | None],
    taken: set[Path],
) -> Path:
    """`<out_dir>/<prefix>_game<N>_<camera>.mp4`, unique within `taken`.

    The camera part is the manifest's short name (or the feed id). Two cameras
    sharing a short name get the feed id appended to the later one. Every
    caller that names an MP4 uses this, so the encoder, the in-app plan and
    the sidecar writer cannot drift apart.
    """
    camera = safe_name(names.get(feed_id) or feed_id) or feed_id
    stem = f"{prefix}_game{_game_number(game_subdir)}"
    out = out_dir / f"{stem}_{camera}.mp4"
    if out in taken:
        out = out_dir / f"{stem}_{camera}_{feed_id}.mp4"
    taken.add(out)
    return out


def plays_sidecar_path(out_dir: Path, prefix: str, game_subdir: str) -> Path:
    """`<out_dir>/<prefix>_game<N>_plays.json`, next to that game's MP4s."""
    return out_dir / f"{prefix}_game{_game_number(game_subdir)}_{PLAYS_SIDECAR_SUFFIX}"


def plan_jobs(session_dir: Path, manifest: dict) -> list[EncodeJob]:
    """One job per game directory and camera directory that has segments."""
    names = camera_names(manifest)
    prefix = filename_prefix(session_dir, manifest)
    out_dir = session_dir / PROCESSED_DIRNAME
    jobs: list[EncodeJob] = []
    taken: set[Path] = set()
    for game_dir in sorted((session_dir / "recording").glob("game_*")):
        if not game_dir.is_dir():
            continue
        for camera_dir in sorted(p for p in game_dir.iterdir() if p.is_dir()):
            segments = segment_files(camera_dir)
            if not segments:
                continue
            out = mp4_output_path(out_dir, prefix, game_dir.name, camera_dir.name, names, taken)
            jobs.append(EncodeJob(f"{game_dir.name}/{camera_dir.name}", out, tuple(segments)))
    return jobs


def _finalize_manifest(session_dir: Path) -> None:
    """Mark the session finalized. Re-read first: the encodes took a while."""
    manifest = read_manifest(session_dir)
    if manifest is None:
        LOGGER.warning("%s: session.json unreadable; not marking finalized", session_dir.name)
        return
    state = manifest.get("state")
    if state not in PROCESSABLE_STATES:
        LOGGER.info("%s: state is %r; session.json left unchanged", session_dir.name, state)
        return
    if state == "finalized" and manifest.get("finalized_at"):
        return
    manifest["state"] = "finalized"
    manifest["finalized_at"] = manifest.get("finalized_at") or _utc_now()
    write_manifest(session_dir, manifest)
    LOGGER.info("%s: session finalized", session_dir.name)


def _log_plan(session_dir: Path, jobs: Sequence[EncodeJob]) -> None:
    LOGGER.info("%s: %d MP4(s) to produce in %s", session_dir.name, len(jobs), session_dir / PROCESSED_DIRNAME)
    for job in jobs:
        size = sum(p.stat().st_size for p in job.segments if p.exists())
        note = "  (already done)" if already_encoded(job.out) else ""
        LOGGER.info("  %s: %d segment(s), %.2f GB -> %s%s", job.label, len(job.segments),
                    size / 1e9, job.out.name, note)


def process_session(
    session_dir: Path,
    tools: Tools | None,
    chain: Sequence[str],
    *,
    force: bool = False,
    overwrite: bool = False,
    dry_run: bool = False,
    progress_callback: ProgressCallback | None = None,
) -> str:
    """Encode every game/camera of one session; finalize it when all succeed.

    Returns OUTCOME_DONE, OUTCOME_SKIPPED (nothing to do or refused by state)
    or OUTCOME_FAILED. `tools` may be None only for a dry run.
    """
    manifest = read_manifest(session_dir)
    if manifest is None:
        LOGGER.error("%s: no readable %s", session_dir.name, MANIFEST_FILENAME)
        return OUTCOME_FAILED
    state = manifest.get("state")
    if state not in PROCESSABLE_STATES and not force:
        LOGGER.warning("%s: state is %r, skipping (use --force to override)", session_dir.name, state)
        return OUTCOME_SKIPPED
    jobs = plan_jobs(session_dir, manifest)
    if not jobs:
        LOGGER.warning("%s: no .mkv segments found", session_dir.name)
        return OUTCOME_SKIPPED
    if dry_run:
        _log_plan(session_dir, jobs)
        return OUTCOME_DONE
    assert tools is not None

    try:
        with session_lock(session_dir):
            results = run_jobs(tools, jobs, chain, overwrite=overwrite, progress_callback=progress_callback)
            if any(r.status == STATUS_FAILED for r in results):
                LOGGER.error("%s: not all outputs succeeded; session.json left unchanged", session_dir.name)
                return OUTCOME_FAILED
            _finalize_manifest(session_dir)
    except SessionLockedError as exc:
        LOGGER.error("%s", exc)
        return OUTCOME_FAILED
    LOGGER.info("%s: %d MP4(s) in %s", session_dir.name, len(jobs), session_dir / PROCESSED_DIRNAME)
    return OUTCOME_DONE


# --------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="mp4_encode", description=__doc__.split("\n\n")[0])
    parser.add_argument("sessions", nargs="*", help="session folder names, e.g. session_038")
    parser.add_argument("--all", action="store_true", help="process every session under the root")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help=f"data folder (default {DEFAULT_ROOT})")
    parser.add_argument("--ffmpeg", default=None, help="path to ffmpeg (default: PATH, then C:/msys64/ucrt64/bin)")
    parser.add_argument("--force", action="store_true", help="also process sessions in other states")
    parser.add_argument("--overwrite", action="store_true", help="re-encode MP4s that already exist")
    parser.add_argument("--dry-run", action="store_true", help="show what would be encoded and exit")
    parser.add_argument("--no-gpu", action="store_true", help="encode on the CPU only")
    parser.add_argument("--gpu", action="store_true", help=argparse.SUPPRESS)   # GPU is the default; kept for old commands
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    sessions_root = args.root / "sessions"
    if args.all:
        names = sorted(p.name for p in sessions_root.glob("session_*") if p.is_dir())
    else:
        names = list(args.sessions)
    if not names:
        LOGGER.error("name at least one session, or use --all")
        return 2

    tools: Tools | None = None
    chain: tuple[str, ...] = (PROFILE_CPU,)
    if not args.dry_run:
        try:
            tools = locate_tools(args.ffmpeg)
        except FfmpegNotFoundError as exc:
            LOGGER.error("%s", exc)
            return 2
        chain = plan_profiles(tools, gpu=not args.no_gpu)
        LOGGER.info("encode profiles, in order: %s", ", ".join(chain))

    outcomes = [
        process_session(sessions_root / name, tools, chain, force=args.force,
                        overwrite=args.overwrite, dry_run=args.dry_run)
        for name in names
    ]
    if OUTCOME_FAILED in outcomes:
        return 1
    # A session the user named explicitly but that was refused is a problem;
    # under --all, skipping archived/empty sessions is normal.
    if not args.all and OUTCOME_SKIPPED in outcomes:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
