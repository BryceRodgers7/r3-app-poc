#!/usr/bin/env python3
"""Play recorded camera MP4s as live NDI sources, to run the app without cameras.

    python tools/simulate_cameras.py                        # session_042, looping
    python tools/simulate_cameras.py --session session_039
    python tools/simulate_cameras.py a.mp4 b.mp4 c.mp4      # any H.264 + AAC MP4s
    python tools/simulate_cameras.py --once

Each file becomes one NDI source, "Camera 1", "Camera 2", ..., with its
audio. All of them play from one GStreamer pipeline, so they start together
and, looping, restart together at the end of the shortest file.

The tool also writes a test folder (default C:/SportsReplaySim) holding an
app_settings.toml that points the app at these sources and keeps its data in
<folder>/data. Run the app from that folder, in a second terminal:

    cd C:/SportsReplaySim
    python <repo>/main.py

The real app_settings.toml is only read, and nothing is written to the real
data folder. Needs the same Python and GStreamer as the app, with the NDI
plugin (docs/NDI_SETUP.md). Ctrl+C stops.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import threading
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from app.config.settings import CONFIG_FILENAME, AppSettings  # noqa: E402
from app.tools.mp4_encode import (  # noqa: E402
    PROCESSED_DIRNAME,
    camera_names,
    filename_prefix,
    mp4_output_path,
    read_manifest,
)

LOGGER = logging.getLogger("simulate_cameras")

DEFAULT_SESSION = "session_042"
DEFAULT_SIM_DIR = Path("C:/SportsReplaySim")
SETTINGS_MARKER = "# Written by tools/simulate_cameras.py; rewritten on every run."

_VIDEO_DECODERS = ("d3d11h264dec", "openh264dec")
_AUDIO_DECODERS = ("mfaacdec", "fdkaacdec", "faad", "avdec_aac")
_PREROLL_TIMEOUT_S = 30
# Room for the demuxer to run ahead on one stream while the other catches up.
_COMPRESSED_QUEUE = "queue max-size-buffers=0 max-size-bytes=0 max-size-time=2000000000"
# Decoded 1080p frames are 4 MB each, past a queue's default byte limit.
_VIDEO_QUEUE = "queue max-size-buffers=8 max-size-bytes=0 max-size-time=0"
_TABLE_HEADER = re.compile(r"^\s*\[\[?\s*([A-Za-z0-9_.\-]+)\s*\]\]?\s*(#.*)?$")
# What `make_mp4` puts in front of the camera name.
_MP4_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{4}_game\w+?_")


class SimulationError(Exception):
    """Something the user has to put right; the message says what."""


@dataclass(frozen=True, slots=True)
class Camera:
    """One simulated camera: the file it plays and how the app sees it."""

    number: int
    display_name: str
    path: Path

    @property
    def feed_id(self) -> str:
        return f"ndi_{self.number}"

    @property
    def stream_name(self) -> str:
        return f"Camera {self.number}"


@dataclass(frozen=True, slots=True)
class MediaInfo:
    duration_ns: int
    width: int
    height: int
    fps: int


# --------------------------------------------------------------------
# Which files
# --------------------------------------------------------------------


def session_cameras(session_dir: Path, game: int = 1) -> list[Camera]:
    """The session's MP4s for one game, in the order the cameras were laid out."""
    manifest = read_manifest(session_dir)
    if manifest is None:
        raise SimulationError(f"No readable session.json in {session_dir}")
    layout = sorted(
        manifest.get("cameras") or [], key=lambda c: c.get("viewport_order", 0)
    )
    if not layout:
        raise SimulationError(f"{session_dir.name}/session.json lists no cameras")
    names = camera_names(manifest)
    prefix = filename_prefix(session_dir, manifest)
    taken: set[Path] = set()
    cameras = []
    for entry in layout:
        feed_id = entry["feed_id"]
        path = mp4_output_path(
            session_dir / PROCESSED_DIRNAME, prefix, f"game_{game:03d}", feed_id, names, taken
        )
        if not path.is_file():
            raise SimulationError(
                f"Missing {path}\nMake the MP4s with: python tools/make_mp4.py {session_dir.name}"
            )
        cameras.append(Camera(len(cameras) + 1, names.get(feed_id) or feed_id, path))
    return cameras


def file_cameras(paths: Sequence[Path]) -> list[Camera]:
    """Cameras for files named on the command line, in that order."""
    cameras = []
    for number, path in enumerate(paths, start=1):
        if not path.is_file():
            raise SimulationError(f"No such file: {path}")
        name = _MP4_PREFIX.sub("", path.stem).replace("_", " ").strip()
        cameras.append(Camera(number, name or f"Camera {number}", path.resolve()))
    return cameras


# --------------------------------------------------------------------
# The test folder
# --------------------------------------------------------------------


def check_sim_dir(sim_dir: Path, real_data_dir: Path) -> None:
    """Refuse a test folder that would touch the real settings or recordings."""
    sim_dir = sim_dir.resolve()
    if sim_dir == REPO:
        raise SimulationError("The test folder cannot be the repository folder.")
    settings_file = sim_dir / CONFIG_FILENAME
    if settings_file.exists() and not settings_file.read_text(
        encoding="utf-8", errors="replace"
    ).startswith(SETTINGS_MARKER):
        raise SimulationError(
            f"{settings_file} was not written by this tool; choose another --sim-dir."
        )
    data = sim_dir / "data"
    real = real_data_dir.resolve()
    if data == real or data.is_relative_to(real) or real.is_relative_to(data):
        raise SimulationError(
            f"The test data folder {data} overlaps the real one, {real}; "
            "choose another --sim-dir."
        )


def _feed_tables(cameras: Sequence[Camera], host: str) -> str:
    # A JSON string is a valid TOML basic string.
    quote = json.dumps
    return "\n".join(
        "[[feeds]]\n"
        f"feed_id = {quote(camera.feed_id)}\n"
        f"display_name = {quote(camera.display_name)}\n"
        'kind = "ndi"\n'
        f"ndi_name = {quote(f'{host} ({camera.stream_name})')}\n"
        for camera in cameras
    )


def simulation_settings(
    real_text: str, cameras: Sequence[Camera], data_dir: Path, host: str
) -> str:
    """The real settings with the feeds and the data folder swapped out.

    Everything else is carried over, so the simulation runs the way the app
    is currently set up (frame rate, recording, replay options).
    """
    data_line = f"base_data_dir = {json.dumps(data_dir.as_posix())}"
    lines: list[str] = []
    table = ""
    placed = False
    for line in real_text.splitlines():
        header = _TABLE_HEADER.match(line)
        if header:
            table = header.group(1)
        if table in {"feeds", "source"}:
            continue
        if table == "app" and re.match(r"\s*base_data_dir\s*=", line):
            continue
        lines.append(line)
        if header and table == "app":
            lines.append(data_line)
            placed = True
    if not placed:
        lines += ["", "[app]", data_line]
    text = "\n".join(
        [SETTINGS_MARKER, *lines, "", _feed_tables(cameras, host)]
    )

    # Prove the edit changed only what it meant to.
    before, after = tomllib.loads(real_text), tomllib.loads(text)
    for data in (before, after):
        data.pop("feeds", None)
        data.pop("source", None)
        data.setdefault("app", {}).pop("base_data_dir", None)
    if before != after:
        raise SimulationError(f"Could not safely rewrite {CONFIG_FILENAME}.")
    return text


def write_sim_dir(
    sim_dir: Path, cameras: Sequence[Camera], real_settings: Path, host: str
) -> AppSettings:
    """Create the test folder and its settings; returns them as the app reads them."""
    real_text = (
        real_settings.read_text(encoding="utf-8-sig") if real_settings.exists() else ""
    )
    check_sim_dir(sim_dir, AppSettings.load(real_settings).base_data_dir)
    data_dir = sim_dir.resolve() / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    target = sim_dir / CONFIG_FILENAME
    target.write_text(
        simulation_settings(real_text, cameras, data_dir, host), encoding="utf-8"
    )
    return AppSettings.load(target)


# --------------------------------------------------------------------
# Sending
# --------------------------------------------------------------------


def camera_pipeline(
    camera: Camera, info: MediaInfo, video_decoder: str, audio_decoder: str
) -> str:
    """One camera's branch of the sender pipeline, in gst-launch syntax."""
    n = camera.number
    download = " ! d3d11download" if video_decoder.startswith("d3d11") else ""
    return (
        f'filesrc location="{camera.path.as_posix()}" ! qtdemux name=d{n} '
        f"d{n}.video_0 ! {_COMPRESSED_QUEUE} ! h264parse ! {video_decoder}{download} "
        "! videoconvert ! videorate "
        f"! video/x-raw,format=UYVY,colorimetry=bt709,framerate={info.fps}/1 "
        f"! {_VIDEO_QUEUE} ! c{n}.video "
        f"d{n}.audio_0 ! {_COMPRESSED_QUEUE} ! aacparse ! {audio_decoder} "
        "! audioconvert ! audioresample "
        "! audio/x-raw,format=F32LE,rate=48000,channels=2,layout=interleaved "
        f"! queue ! c{n}.audio "
        f'ndisinkcombiner name=c{n} ! ndisink name=s{n} ndi-name="{camera.stream_name}"'
    )


def _load_gst():
    try:
        import gi

        gi.require_version("Gst", "1.0")
        gi.require_version("GstPbutils", "1.0")
        from gi.repository import Gst, GstPbutils
    except (ImportError, ValueError) as exc:
        raise SimulationError(
            f"GStreamer is not available to this Python ({exc}). "
            "Run it the way you run main.py."
        ) from exc
    Gst.init(None)
    return Gst, GstPbutils


def _first_available(Gst, names: Sequence[str]) -> str:
    for name in names:
        if Gst.ElementFactory.find(name) is not None:
            return name
    raise SimulationError(f"GStreamer has none of: {', '.join(names)}")


def probe(Gst, GstPbutils, camera: Camera) -> MediaInfo:
    discoverer = GstPbutils.Discoverer.new(15 * Gst.SECOND)
    try:
        found = discoverer.discover_uri(Gst.filename_to_uri(str(camera.path)))
    except Exception as exc:
        raise SimulationError(f"Cannot read {camera.path}: {exc}") from exc
    videos, audios = found.get_video_streams(), found.get_audio_streams()

    def codec(stream) -> str:
        return stream.get_caps().get_structure(0).get_name()

    if not videos or codec(videos[0]) != "video/x-h264":
        raise SimulationError(f"{camera.path.name}: needs H.264 video")
    # The app records audio with every feed and stalls if none arrives.
    if not audios or codec(audios[0]) != "audio/mpeg":
        raise SimulationError(f"{camera.path.name}: needs an AAC audio track")
    video = videos[0]
    rate = video.get_framerate_num() / max(1, video.get_framerate_denom())
    return MediaInfo(
        duration_ns=found.get_duration(),
        width=video.get_width(),
        height=video.get_height(),
        fps=round(rate) or 30,
    )


def play(Gst, pipeline, end_ns: int, *, loop: bool, stop: threading.Event) -> None:
    """Run the pipeline to `end_ns`, over and over when looping, until `stop`."""
    bus = pipeline.get_bus()

    def failure(message) -> SimulationError:
        error, debug = message.parse_error()
        return SimulationError(f"{message.src.get_name()}: {error.message}\n{debug}")

    def rewind() -> None:
        # All files from 0 to the same end, so they start and finish together.
        if not pipeline.seek(
            1.0, Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
            Gst.SeekType.SET, 0, Gst.SeekType.SET, end_ns,
        ):
            raise SimulationError("GStreamer refused to seek in these files.")

    pipeline.set_state(Gst.State.PAUSED)
    changed, _state, _pending = pipeline.get_state(_PREROLL_TIMEOUT_S * Gst.SECOND)
    if changed != Gst.StateChangeReturn.SUCCESS:
        message = bus.pop_filtered(Gst.MessageType.ERROR)
        if message is not None:
            raise failure(message)
        raise SimulationError("The files did not start playing.")
    rewind()
    pipeline.set_state(Gst.State.PLAYING)
    passes = 1
    while not stop.is_set():
        message = bus.timed_pop_filtered(
            100 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS
        )
        if message is None:
            continue
        if message.type == Gst.MessageType.ERROR:
            raise failure(message)
        if not loop:
            return
        # EOS arrives once every source has finished, and restarting then
        # leaves only a few tens of ms between passes. Queueing the next pass
        # in advance (a segment seek) does not work here: `ndisinkcombiner`
        # loses its time offset and the pass is not paced.
        passes += 1
        LOGGER.info("looping: pass %d", passes)
        rewind()


def _shut_down(Gst, pipeline) -> None:
    worker = threading.Thread(
        target=pipeline.set_state, args=(Gst.State.NULL,), daemon=True
    )
    worker.start()
    worker.join(5.0)


def _exit_now(code: int) -> None:
    """End the process without unloading the NDI library, which can hang."""
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess(wintypes.HANDLE(-1), code)
    os._exit(code)


# --------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Play recorded camera MP4s as NDI sources for the app."
    )
    parser.add_argument("files", nargs="*", type=Path, help="MP4s, one per camera (instead of a session)")
    parser.add_argument("--session", default=DEFAULT_SESSION, help="session folder name (default: %(default)s)")
    parser.add_argument("--game", type=int, default=1, help="game number within the session (default: 1)")
    parser.add_argument("--root", type=Path, default=None, help="data folder holding sessions/ (default: from app_settings.toml)")
    parser.add_argument("--sim-dir", type=Path, default=DEFAULT_SIM_DIR, help="test folder to run the app from (default: %(default)s)")
    parser.add_argument("--once", action="store_true", help="play once instead of looping")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        real_settings_path = REPO / CONFIG_FILENAME
        real_settings = AppSettings.load(real_settings_path)
        if args.files:
            cameras = file_cameras(args.files)
        else:
            root = args.root or real_settings.base_data_dir
            cameras = session_cameras(root / "sessions" / args.session, args.game)

        Gst, GstPbutils = _load_gst()
        for element in ("ndisink", "ndisinkcombiner"):
            _first_available(Gst, (element,))
        video_decoder = _first_available(Gst, _VIDEO_DECODERS)
        audio_decoder = _first_available(Gst, _AUDIO_DECODERS)
        infos = [probe(Gst, GstPbutils, camera) for camera in cameras]

        host = os.environ.get("COMPUTERNAME", "localhost").upper()
        settings = write_sim_dir(args.sim_dir, cameras, real_settings_path, host)
        pipeline = Gst.parse_launch(
            " ".join(
                camera_pipeline(camera, info, video_decoder, audio_decoder)
                for camera, info in zip(cameras, infos)
            )
        )
    except SimulationError as exc:
        LOGGER.error("%s", exc)
        return 1

    end_ns = min(info.duration_ns for info in infos)
    for camera, info in zip(cameras, infos):
        LOGGER.info(
            "%s (%s): %s  [%dx%d, %d fps, %.1f s]",
            camera.stream_name, camera.display_name, camera.path.name,
            info.width, info.height, info.fps, info.duration_ns / 1e9,
        )
        if info.fps != round(settings.target_fps):
            LOGGER.warning(
                "  note: this file is %d fps but the app's target_fps is %g",
                info.fps, settings.target_fps,
            )
    sim_dir = args.sim_dir.resolve()
    LOGGER.info(
        "\n%s %.1f s (the shortest file). Test settings: %s\n"
        "The app keeps its test data in %s\n\n"
        "Now, in a second terminal:\n"
        '    cd "%s"\n'
        '    python "%s"\n\n'
        "Sending as %s (Camera 1-%d). Ctrl+C stops.",
        "Playing once for" if args.once else "Looping every",
        end_ns / 1e9,
        (sim_dir / CONFIG_FILENAME).as_posix(),
        settings.base_data_dir.as_posix(),
        sim_dir.as_posix(),
        (REPO / "main.py").as_posix(),
        host,
        len(cameras),
    )

    code = 0
    try:
        play(Gst, pipeline, end_ns, loop=not args.once, stop=threading.Event())
    except KeyboardInterrupt:
        LOGGER.info("stopping")
    except SimulationError as exc:
        LOGGER.error("%s", exc)
        code = 1
    _shut_down(Gst, pipeline)
    _exit_now(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
