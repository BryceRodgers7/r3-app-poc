"""GStreamer-centered media graph orchestration for the replay application."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from fractions import Fraction
import importlib
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any

import numpy as np

from datetime import datetime, timezone

from app.core.feed_state import FeedState
from app.core.recording_state import RecordingState
from app.core.segment_validator_worker import SegmentValidatorWorker
from app.core.health_events import (
    HealthSeverity,
    default_log as default_health_log,
    record_health_event,
)
from app.core.models import (
    AudioFormat,
    FrameOverlayInfo,
    IngestTelemetry,
    MediaFrame,
    SEGMENT_STATE_COMPLETE,
    Segment,
    SessionPaths,
)
from app.config.settings import _VALID_CODEC_CONTAINER_PAIRS
from app.core.session_clock import SessionClock
from app.core.state_machine import StateMachine
from app.core.telemetry import FeedMetrics
from app.media.encoder_factory import (
    ENCODERS_FLAGGING_DELTA_UNITS,
    EncoderSelection,
    select_encoder,
    validate_segment_duration,
)
from app.media.frame_overlay import render_frame_overlay
from app.media.gst_bus_log import log_bus_message
from app.media.segment_bookkeeping import (
    FinishedFragment,
    FragmentRecord,
    SegmentBookkeeper,
)
from app.media.source_interface import PipelineMode
from app.media.preview_output import PreviewOutput
from app.media.source_interface import SourceInterface
from app.storage.metadata_db import MetadataDb
from app.storage.segment_index import SegmentIndex

LOGGER = logging.getLogger(__name__)

# How much audio may wait in front of `splitmuxsink` for its video. See
# `_add_audio_record_branch_to_splitmuxsink`.
AUDIO_RECORD_QUEUE_SECONDS = 10


def _is_enospc_error(error: Any, debug: str, Gst: Any) -> bool:
    """Recognise ENOSPC on the GStreamer bus (Phase 10.C).

    Tries the GLib quark/code path first (works when the error
    propagates as `Gst.ResourceError.NO_SPACE_LEFT`), then falls back
    to a substring scan on the human-readable message + debug. The
    fallback covers oddly-wrapped errors and environments where the
    GLib bindings differ.
    """
    try:
        resource_quark = Gst.ResourceError.quark()
        no_space_code = Gst.ResourceError.NO_SPACE_LEFT
        if hasattr(error, "matches") and error.matches(resource_quark, no_space_code):
            return True
    except Exception:
        pass
    text = (str(error) + " " + (debug or "")).lower()
    return "no space left" in text or "enospc" in text


def _is_negotiation_error(error: Any, debug: str, Gst: Any) -> bool:
    """Recognise a caps-negotiation failure on the GStreamer bus (Phase 11.A).

    Negotiation failures surface as `GstCoreError.NEGOTIATION` from the
    encoder element when the upstream caps don't match what the encoder
    accepts (typical for hwaccel encoders with strict format/colorspace
    requirements). The fallback also covers oddly-wrapped errors via a
    substring scan of the human-readable text — same pattern as
    `_is_enospc_error`.
    """
    try:
        core_quark = Gst.CoreError.quark()
        negotiation_code = Gst.CoreError.NEGOTIATION
        if hasattr(error, "matches") and error.matches(core_quark, negotiation_code):
            return True
    except Exception:
        pass
    text = (str(error) + " " + (debug or "")).lower()
    return (
        "not-negotiated" in text
        or "could not negotiate" in text
        or "internal data stream error" in text and "encoder" in text
    )


def unrouted_segments_dir() -> Path:
    """Folder used when splitmuxsink asks for a filename outside an active session.

    Splitmuxsink's `format-location` callback can fire during pipeline
    startup, caps propagation, muxer reset, or state-cycling — before
    `enable_file_recording` has set the session pointers. The callback
    must return a path, so we route those throwaway files into a known
    folder we own and purge on startup, rather than dropping them in cwd.
    """
    return Path(tempfile.gettempdir()) / "r3-app-unrouted-segments"


def purge_unrouted_segments() -> None:
    """Remove leftover unrouted-segment files from prior runs."""
    folder = unrouted_segments_dir()
    if not folder.exists():
        return
    for entry in folder.iterdir():
        try:
            if entry.is_file():
                entry.unlink()
        except OSError:
            LOGGER.exception("could not remove unrouted segment %s", entry)


# matroskamux stores timestamps in steps of `timecodescale` (default 1 ms).
# 100 us keeps file timestamps within 0.05 ms of the GStreamer timestamps,
# so positioning by container timestamp stays exact at 30 and 60 fps
# (docs/REPLAY_SEAM_GLITCH.md §8.2 item 1, verified in §7.2 E4 / E5).
_MATROSKA_TIMECODESCALE_NS = 100_000


def _clock_to_monotonic_offset_ns(clock: Any, *, samples: int) -> int:
    """`time.monotonic_ns()` minus `clock.get_time()`, from paired reads.

    Keeps the read bracketed most tightly by the two monotonic samples
    (about 1 us apart). Zero when the pipeline runs on GStreamer's
    system clock, which is the same counter (REPLAY_SEAM_GLITCH.md §7.2 E1).
    """
    best_width: int | None = None
    best_offset = 0
    for _ in range(max(1, samples)):
        before = time.monotonic_ns()
        clock_ns = int(clock.get_time())
        after = time.monotonic_ns()
        width = after - before
        if best_width is None or width < best_width:
            best_width = width
            best_offset = (before + after) // 2 - clock_ns
    return best_offset


def _clock_drift_tolerance_ns() -> int:
    """How far the clock mapping may move before it is worth a warning.

    On Python before 3.13, Windows' `time.monotonic` ticks every ~15.6 ms,
    so the tolerance follows the clock's resolution.
    """
    try:
        resolution_ns = int(time.get_clock_info("monotonic").resolution * 1e9)
    except Exception:
        resolution_ns = 0
    return max(1_000_000, 2 * resolution_ns)


@dataclass(slots=True)
class _FrameMetadata:
    """Tracks source-side metadata while buffers fan out through GStreamer."""

    frame_overlay: FrameOverlayInfo


class PipelineManager:
    """Owns the transitional GStreamer media graph for the PoC.

    The current source still comes from Python via `SourceInterface.read_frame()`,
    but frames now enter a real `appsrc -> tee -> branches` pipeline. This keeps
    tee/fan-out explicit today and makes it straightforward to swap in an NDI or
    other native GStreamer source bin later.
    """

    def __init__(
        self,
        source: SourceInterface,
        preview_output: PreviewOutput,
        audio_enabled: bool = True,
        live_audio_monitor_enabled: bool = True,
        recording_enabled: bool = True,
        recording_segment_duration_seconds: float = 4.0,
        recording_codec: str = "mjpeg",
        recording_container: str = "mkv",
        recording_audio_enabled: bool = True,
        audio_bitrate: int = 128_000,
        force_python_push_preview: bool = False,
        media_hardware_acceleration: str = "auto",
        preview_queue_policy: dict[str, Any] | None = None,
        recording_queue_policy: dict[str, Any] | None = None,
        encoder_settings: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._source = source
        self._preview_output = preview_output
        self._audio_enabled = audio_enabled
        self._live_audio_monitor_enabled = live_audio_monitor_enabled
        self._recording_enabled = recording_enabled
        # Slice 4.F: only mux audio into segments when the operator has
        # explicitly opted in AND the source has audio capability.
        self._recording_audio_enabled = recording_audio_enabled
        self._audio_bitrate = max(8_000, int(audio_bitrate))
        # Slice 3.A.3 escape hatch — when True, force the appsink/QImage
        # path even on NATIVE-mode sources.
        self._force_python_push_preview = force_python_push_preview
        # Phase 11.A: hwaccel preference threaded down from AppSettings.
        # `_force_software_encoder` flips sticky-True if the bus-error
        # path catches an encoder negotiation failure — subsequent
        # rebuilds within this process pin to software.
        self._media_hardware_acceleration = media_hardware_acceleration
        # Phase 11.C: queue policy + encoder settings. None defaults
        # reproduce the values that were hardcoded before 11.C, so
        # tests and ad-hoc construction stay byte-identical to the
        # pre-11.C pipeline.
        self._preview_queue_policy: dict[str, Any] = (
            dict(preview_queue_policy) if preview_queue_policy is not None
            else {"leaky": 2, "max_buffers": 4, "max_size_time_ms": 200}
        )
        self._recording_queue_policy: dict[str, Any] = (
            dict(recording_queue_policy) if recording_queue_policy is not None
            else {"leaky": 0, "max_buffers": 256, "max_size_time_ms": None}
        )
        self._encoder_settings: dict[str, dict[str, Any]] | None = (
            encoder_settings
        )
        self._force_software_encoder: bool = False
        self._record_branch_encoder_selection: EncoderSelection | None = None
        # True when the encoder in the pipeline flags intra-only frames as
        # delta units (qsvjpegenc); the encoder-src probe then clears the flag.
        self._record_encoder_needs_keyframe_flag = False
        # Phase 11.B follow-up: when the audio_record chain build
        # fails (qtmux refusing late audio_%u request pads is the
        # main case), this latches True and the lazy chain build is
        # skipped on every subsequent Start. Without this latch, game
        # 2's rebuild path successfully wires audio into a fresh
        # qtmux instance — but then ProRes-encode + qtmux audio/video
        # interleaving has been observed to wedge the pipeline within
        # seconds. Sticking to video-only after first failure keeps
        # recording reliable across all games in a session.
        self._audio_record_permanently_disabled: bool = False
        # Phase 11.A: handler invoked when the bus catches an encoder
        # negotiation failure. Wired by ApplicationCoordinator to the
        # owning FeedRuntime — bypasses the DISCONNECTED →
        # ReconnectSupervisor path (the source is fine, only the
        # encoder needs replacement).
        self._encoder_fallback_handler: Callable[[], None] | None = None
        self._preview_running = False
        self._recording_running = False
        self._frame_callback: Callable[[MediaFrame], None] | None = None
        self._feed_metrics: FeedMetrics | None = None
        self._feed_state: StateMachine[FeedState] | None = None
        # Phase 10.C: when ENOSPC fires on the bus, drive the global
        # recording state machine to RECORDING_ERROR rather than
        # `FeedState → DISCONNECTED` (the source is fine; the disk is
        # the problem). None when not attached (e.g. test fixtures).
        self._recording_state: StateMachine[RecordingState] | None = None
        # Phase 10.E: per-feed mid-session validator. Costs nothing
        # until the first finalize submits a task — `submit()` lazily
        # spins the daemon thread. Tests can swap the validator
        # function via `set_segment_validator(...)`.
        self._segment_validator_worker = SegmentValidatorWorker(
            self._source.get_feed_id()
        )
        # Segment bounds from splitmuxsink's own reports
        # (docs/REPLAY_SEAM_GLITCH.md §7.4 step 1): the open segment, the
        # ones waiting for `splitmuxsink-fragment-closed`, and the running
        # times of recent encoded buffers. A segment reaches the DB, the
        # index and the validator only once its file is closed.
        self._segment_bookkeeper = SegmentBookkeeper()
        # The record encoder's current GstSegment, for PTS -> running time.
        self._record_encoder_segment: Any | None = None
        # ((pipeline generation, base time), monotonic - pipeline clock):
        # running time + base time + that offset = time.monotonic_ns().
        self._clock_mapping: tuple[tuple[int, int], int] | None = None
        self._clock_drift_warned: bool = False

        self._Gst: Any | None = None
        self._GstVideo: Any | None = None
        self._pipeline: Any | None = None
        self._appsrc: Any | None = None
        self._audio_appsrc: Any | None = None
        self._native_audio_src_pad: Any | None = None
        # Native sources' ingest `videorate`, polled by
        # `sample_rate_conversion` for drop / duplicate counters.
        self._ingest_rate_element: Any | None = None
        # Re-times native frames in `_on_ingest_frame_probe`; set per build.
        self._frame_spacer: Any | None = None
        self._bus: Any | None = None
        self._tee_request_pads: list[Any] = []
        self._audio_tee_request_pads: list[Any] = []
        self._branch_valves: dict[str, Any] = {}
        self._audio_branch_valves: dict[str, Any] = {}
        # Slice 3.B: queue elements stored per-branch so the telemetry
        # hub can sample `current-level-buffers` periodically. Keys
        # match the branch names ("preview", "record").
        self._branch_queues: dict[str, Any] = {}
        # Configured caps per branch — populated alongside the queue
        # element so saturation calc has both the level and the limit.
        self._branch_queue_caps: dict[str, dict[str, int]] = {}
        self._preview_sink: Any | None = None
        self._preview_sink_factory_name: str | None = None
        self._referee_preview_sink: Any | None = None
        self._operator_preview_sink: Any | None = None
        self._referee_window_handle: int | None = None
        self._operator_window_handle: int | None = None
        self._referee_render_rect: tuple[int, int, int, int] | None = None
        self._operator_render_rect: tuple[int, int, int, int] | None = None
        # The referee window's crop of the frame (left, top, right, bottom
        # source pixels), applied by `videocrop` ahead of its sink. Kept so a
        # rebuilt branch gets it back, like the render rectangle.
        self._referee_crop: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._referee_crop_element: Any | None = None
        self._preview_probe_pad: Any | None = None
        self._preview_probe_id: int | None = None
        self._video_window_handle: int | None = None

        self._frame_feed_thread: threading.Thread | None = None
        self._audio_feed_thread: threading.Thread | None = None
        self._bus_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._pipeline_lock = threading.Lock()

        self._frame_duration_ns = 0
        self._audio_format: AudioFormat | None = None
        self._audio_stream_start_timestamp: float | None = None
        self._stream_start_timestamp: float | None = None
        self._frame_metadata: OrderedDict[int, _FrameMetadata] = OrderedDict()
        self._metadata_lock = threading.Lock()
        self._live_sample_callback: Callable[[FrameOverlayInfo], None] | None = None
        # Phase 4.A: native segmented recording state.
        self._splitmuxsink: Any | None = None
        self._recording_session_paths: SessionPaths | None = None
        self._recording_feed_id: str | None = None
        # Per-recording-session segment counter. Reset to 0 each time the
        # operator clicks Start, so segments land as
        # segment_00000.mkv, segment_00001.mkv, …. Splitmuxsink's own
        # `fragment_id` parameter is unreliable for this — it increments
        # during startup state transitions before any buffer is written.
        self._recording_segment_counter: int = 0
        self._recording_segment_duration_seconds: float = max(
            0.5, float(recording_segment_duration_seconds)
        )
        # Phase 4.B: finished segments are written to the metadata DB and
        # the segment index (see `_segment_bookkeeper` for how they are
        # bounded).
        self._metadata_db: MetadataDb | None = None
        self._segment_index: SegmentIndex | None = None
        # Slice 5.A: session-clock reference (per-app monotonic origin).
        # Segment session times are the pipeline's running time mapped
        # onto this clock's origin (`_running_time_to_monotonic_ns`).
        self._session_clock: SessionClock | None = None
        # Bug-fix flag: set on `disable_file_recording`. The next
        # `enable_file_recording` checks it and rebuilds the
        # splitmuxsink element entirely. State-cycling the existing
        # splitmuxsink (NULL → PLAYING) doesn't fully reset its
        # internal "current file" pointer — buffers after re-enable
        # appended to the previous game's file. A fresh element
        # guarantees a fresh `format-location` call for the new game.
        self._recording_was_disabled: bool = False
        # Refs needed to rebuild the splitmuxsink in place: jpegenc's
        # src pad links into splitmuxsink, and the branch name
        # determines the element's GST name. Captured during
        # `_add_record_branch_via_splitmuxsink`.
        self._record_branch_encoder: Any | None = None
        self._record_branch_name: str | None = None
        # Phase 7.G bug-fix: the audio_record opusenc, captured during
        # `_add_audio_record_branch_to_splitmuxsink`. The rebuild path
        # (`_rebuild_splitmuxsink_locked`) needs it to re-link audio
        # into the freshly built splitmuxsink — without this,
        # game_002+ silently lost their audio stream because the new
        # splitmuxsink had no `audio_%u` pad requested. None when the
        # audio chain was never wired (recording_audio_enabled=False
        # or source has no audio).
        self._audio_record_encoder: Any | None = None
        # Each press of "Start game recording" gets its own subfolder
        # under `<session>/recording/`. Captured here at enable time;
        # `_on_splitmuxsink_format_location` builds the per-segment
        # path as `<session>/recording/<game_subdir>/<feed_id>/segment_NNNNN.mkv`.
        # When `None`, segments fall back to the legacy
        # `<session>/recording/<feed_id>/segment_NNNNN.mkv` layout —
        # kept for the format-location fallback path and tests.
        self._recording_game_subdir: str | None = None
        self._recording_codec: str = recording_codec.strip().lower() or "mjpeg"
        self._recording_container: str = recording_container.strip().lower() or "mkv"
        # Phase 11.B: validate against the same matrix `AppSettings.load`
        # uses. Defense in depth — the config loader already gates this,
        # but PipelineManager is also constructed directly from tests
        # and ad-hoc tooling that may bypass the loader.
        if (
            self._recording_codec,
            self._recording_container,
        ) not in _VALID_CODEC_CONTAINER_PAIRS:
            accepted = ", ".join(
                f"{c}+{x}" for c, x in sorted(_VALID_CODEC_CONTAINER_PAIRS)
            )
            raise RuntimeError(
                f"Unsupported recording codec/container pair "
                f"codec={self._recording_codec!r} "
                f"container={self._recording_container!r}. "
                f"Accepted: {accepted}."
            )
        # Phase 11.C: GOP / segment-duration consistency check. No-op
        # for intra-frame codecs (mjpeg / prores / dnxhr), but the
        # seam catches sub-zero durations and gates future long-GOP
        # codec additions.
        validate_segment_duration(
            self._recording_codec,
            self._recording_segment_duration_seconds,
        )
        # Phase 7.E + 9.C: audio-presence detection.
        #
        # `_audio_present_observed` is set by a buffer probe on the
        # audio tee's sink pad as soon as the first audio buffer
        # flows from the source. This is the signal Phase 9.C uses
        # to decide whether to build the audio_record branch into
        # splitmuxsink; without an observed buffer the branch is
        # never built and recordings are silently video-only.
        #
        # `_audio_record_first_buffer_at_ns` (Phase 7.E) is set by a
        # later probe on opusenc.src, which only exists once the
        # audio_record branch HAS been built. Together with
        # `_pipeline_started_monotonic_ns` it drives the
        # `audio_missing` health-event grace check — informational
        # since 9.C, no longer a freeze warning.
        self._pipeline_started_monotonic_ns: int | None = None
        self._audio_present_observed: bool = False
        self._audio_record_first_buffer_at_ns: int | None = None
        self._audio_missing_warned: bool = False
        # Stale-PTS drop floor for `_on_audio_record_buffer_probe`.
        # Armed by `_arm_audio_stale_pts_drop_locked` at every Start press;
        # the probe drops audio buffers whose PTS is older than this
        # floor (i.e., stranded opus packets carrying a prior game's
        # PTS — the leak documented in `r3_app_architecture.md` §6.2.2
        # / `GSTREAMER_INVARIANTS.md` §10). Cleared by the probe itself
        # once a fresh-PTS buffer flows so steady-state recording isn't
        # taxed by per-buffer comparisons.
        self._audio_stale_pts_drop_floor_ns: int | None = None
        # Mid-game rebuild support. `stop_all` (called by
        # `FeedRuntime.rebuild` after a feed is declared lost) tears the
        # pipeline down and clears `_recording_running`; without these the
        # rebuilt pipeline kept writing segment files that no probe
        # counted, so the feed's footage never reached the metadata DB.
        # `_recording_resume_after_rebuild` records that recording was armed
        # when the old pipeline went away; `connect_source` then starts a
        # worker that re-arms it once the new pipeline is delivering.
        # `_pipeline_generation` lets that worker notice it was superseded;
        # `_ingest_frame_count` is how it knows video is flowing again.
        self._recording_resume_after_rebuild: bool = False
        self._pipeline_generation: int = 0
        self._ingest_frame_count: int = 0

    def describe_architecture(self) -> str:
        """Describe the current tee/fan-out architecture."""
        return (
            "SourceInterface (native or appsrc) -> tee -> "
            "[preview branch, splitmuxsink-driven recording branch] + "
            "audio tee -> [live audio sink (optional)]"
        )

    def start_preview(self) -> None:
        """Start the preview branch without affecting recording."""
        self._preview_running = True
        self._preview_output.show_placeholder_message("Starting live preview...")
        self._set_branch_enabled("preview", True)

    def enable_file_recording(
        self,
        session_paths: SessionPaths,
        feed_id: str | None = None,
        *,
        start_fragment_index: int = 0,
        game_subdir: str | None = None,
    ) -> None:
        """Open the record branch's valve so segmented recording starts (Phase 4.A).

        The actual writing is done by `splitmuxsink` downstream of the
        valve; we just need to let buffers through and tell the
        `format-location` callback which session/feed to write under.

        `start_fragment_index` lets the §11.4 Resume path seed the
        counter past the highest pre-crash segment file so the resumed
        recording doesn't overwrite or reuse a filename. Default 0
        (fresh session) preserves the original behavior.
        """
        if self._splitmuxsink is None:
            # No pipeline right now: the feed is between `stop_all` and
            # `connect_source` (rebuilding), or has not connected yet.
            # Remember the request so the (re)connect arms recording for
            # this game instead of silently leaving the feed out of it.
            LOGGER.warning(
                "enable_file_recording called but recording branch is not "
                "configured (feed down?); will arm recording when it connects."
            )
            self._recording_session_paths = session_paths
            self._recording_feed_id = feed_id or self._source.get_feed_id()
            self._recording_game_subdir = game_subdir
            self._recording_segment_counter = max(0, int(start_fragment_index))
            self._recording_resume_after_rebuild = True
            return
        # An explicit Start supersedes any automatic re-arm still pending
        # from a mid-game rebuild.
        self._recording_resume_after_rebuild = False
        self._recording_session_paths = session_paths
        self._recording_feed_id = feed_id or self._source.get_feed_id()
        self._recording_game_subdir = game_subdir
        # Reset our private segment counter so each recording session
        # starts at the requested fragment index. Splitmuxsink's
        # internal `fragment_id` is unreliable (it increments during
        # startup state transitions before any buffer is written), so
        # we always pick the filename ourselves via the
        # `format-location` callback.
        self._recording_segment_counter = max(0, int(start_fragment_index))
        # Pre-create the per-feed dir so format-location's mkdir is a
        # no-op cache hit on the streaming thread. When `game_subdir` is
        # set, nest under `<recording>/<game_subdir>/<feed_id>/` so we
        # don't leave a stray empty `<recording>/<feed_id>/` alongside
        # the game folder.
        if game_subdir:
            target_dir = (
                session_paths.recording_dir / game_subdir / self._recording_feed_id
            )
        else:
            target_dir = (
                session_paths.get_feed_paths(self._recording_feed_id).recording_dir
            )
        target_dir.mkdir(parents=True, exist_ok=True)
        # If a prior `disable_file_recording` shut down splitmuxsink
        # (NULL state, file got its trailer), rebuild it as a fresh
        # element. The state-cycle approach (NULL → PLAYING) didn't
        # actually clear splitmuxsink's internal "current file"
        # pointer, so buffers after re-enable kept appending to the
        # previous game's last file. A fresh element guarantees
        # `format-location` fires for the new game's first segment.
        if self._recording_was_disabled and self._splitmuxsink is not None:
            try:
                self._rebuild_splitmuxsink_locked()
            except Exception:
                LOGGER.exception(
                    "splitmuxsink rebuild raised on re-enable for feed_id=%s — "
                    "subsequent game will record zero segments. Inspect the "
                    "stack trace and the bus log.",
                    self._recording_feed_id,
                )
                record_health_event(
                    severity=HealthSeverity.ERROR,
                    category="recording_error",
                    message=(
                        f"splitmuxsink rebuild raised on re-enable for "
                        f"feed_id={self._recording_feed_id}; the next game "
                        f"will record zero segments."
                    ),
                    feed_id=self._recording_feed_id,
                )
        else:
            # Phase 9.C: first Start (no prior rebuild). If audio has
            # been observed since pipeline construction, late-build the
            # audio_record branch BEFORE we open the recording valve so
            # the first segment's matroskamux sees the audio pad during
            # caps negotiation. (For qtmux/.mov this attempt will fail
            # because qtmux refuses late audio_%u pads — game 1 records
            # video-only with .mov. Fix A's chain-cleanup helper keeps
            # game 2+ from cascading on the failure.)
            self._ensure_audio_record_branch_built_locked()
        # Arm the stale-PTS drop on the audio probe BEFORE opening the
        # valve, so any opus packet stranded on encoder.src across the
        # Stop/Start boundary is dropped before it can reach the new
        # splitmuxsink. See `r3_app_architecture.md` §6.2.2 (per-game
        # recording contract) and `GSTREAMER_INVARIANTS.md` §11.
        self._arm_audio_stale_pts_drop_locked()
        self._set_branch_enabled("record", True)
        self._recording_running = True
        self._recording_was_disabled = False
        LOGGER.info(
            "Recording started for feed_id=%s, segments under %s",
            self._recording_feed_id,
            target_dir,
        )

    def disable_file_recording(self) -> None:
        """Close the record branch's valve so segmented recording stops (Phase 4.A).

        Three things have to happen for the user-visible last segment of
        a game to be playable on disk:

        1. matroskamux must see EOS on its sink pads (otherwise it never
           writes the EBML trailer — the file becomes a truncated stream
           with no seek index, which is what produced "no video, time
           keeps counting" in replay).
        2. The OLD segment's DB row must be written *with* the trailer
           in place, so `size_bytes` reflects reality.
        3. We must NOT then record the post-rotation segment that
           splitmuxsink opens — that one only contains a few frames at
           most and would itself be missing a trailer.

        The mechanism is `split-now`: emitted while the valve is still
        open, splitmuxsink rotates on the next buffer, which sends EOS to
        the OLD muxer (trailer write) and runs `format-location-full` for
        a NEW segment, whose first buffer is exactly where the OLD one
        ends. The OLD one is indexed when its `fragment-closed` message
        arrives, or below once splitmuxsink is at NULL. After a brief
        sleep to let the rotation + async-finalize worker thread
        complete, we close the valve and stop tracking the new
        (post-split) segment.
        """
        # The operator is ending the game: a resume still pending from a
        # mid-game rebuild must not restart recording afterwards.
        self._recording_resume_after_rebuild = False
        # Lets an in-flight resume worker notice a Stop that landed while
        # it was inside `enable_file_recording`.
        self._recording_disable_count = getattr(self, "_recording_disable_count", 0) + 1
        counter_before = self._recording_segment_counter

        # 1. Emit split-now while buffers can still reach splitmuxsink.
        if self._splitmuxsink is not None:
            try:
                self._splitmuxsink.emit("split-now")
                LOGGER.info(
                    "split-now emitted on disable for feed_id=%s",
                    self._recording_feed_id,
                )
            except Exception:
                LOGGER.exception(
                    "split-now emission failed for feed_id=%s",
                    self._recording_feed_id,
                )

        # 2. Wait for the next buffer to arrive at splitmuxsink (so the
        # split actually fires) plus enough headroom for async-finalize's
        # worker thread to write the matroskamux trailer to disk. ~300ms
        # is generous for 30fps + the trailer write itself (a few KB).
        time.sleep(0.3)

        # 3. Close the valve. Any post-split frames already captured into
        # the throwaway segment are discarded below.
        self._recording_running = False
        self._set_branch_enabled("record", False)

        # 4. If split-now fired, the OLD segment ended where the
        # post-split one began. The post-split segment is a throwaway:
        # stop tracking it so it never becomes a tiny, trailer-less DB
        # row that confuses replay.
        split_fired = self._recording_segment_counter > counter_before
        if split_fired:
            self._segment_bookkeeper_or_new().drop_current()
            LOGGER.info(
                "disable: split-now confirmed for feed_id=%s; "
                "dropping partial post-split segment",
                self._recording_feed_id,
            )
        else:
            LOGGER.warning(
                "disable: split-now did not fire for feed_id=%s "
                "within timeout; finalizing in-flight segment as "
                "best-effort (may lack trailer)",
                self._recording_feed_id,
            )

        # 5. Tear splitmuxsink down. enable_file_recording rebuilds it.
        if self._splitmuxsink is not None and self._Gst is not None:
            try:
                state_change = self._splitmuxsink.set_state(self._Gst.State.NULL)
                LOGGER.info(
                    "splitmuxsink → NULL on disable for feed_id=%s, result=%s",
                    self._recording_feed_id,
                    state_change.value_nick if hasattr(state_change, "value_nick") else state_change,
                )
            except Exception:
                LOGGER.exception(
                    "splitmuxsink NULL transition failed on disable for feed_id=%s",
                    self._recording_feed_id,
                )
        # At NULL every fragment file is closed: index the segments whose
        # close message hasn't been read off the bus yet, and the
        # in-flight one when the split didn't happen.
        self._finalize_closed_fragments(include_current=not split_fired)

        # 6. Flush the audio mux-branch so no opus packet survives the
        # gap between games.
        #
        # When the audio_record_mux_valve closed in step 3, opusenc was
        # likely mid-window. It produced ONE final packet from the
        # partially-encoded data — and that packet then got stranded
        # between encoder.src and the (now-NULL/removed) old
        # splitmuxsink's audio_%u pad. When the next game's rebuild
        # re-links encoder.src to the new splitmuxsink, that stranded
        # packet flows through FIRST, carrying the previous game's PTS
        # (~24s when game 2 starts at ~39s, in a typical case).
        #
        # In the post-processed MP4 with `-avoid_negative_ts make_zero`,
        # ffmpeg's per-stream timestamp shift is computed from the
        # smallest PTS (the stale audio packet) — pushing video by the
        # gap-between-games (~15s) past the audio's t=0. The user sees
        # the new game's MP4 timeline starting with ~15s of audio
        # before any video appears.
        #
        # FLUSH_START / FLUSH_STOP events propagate downstream from the
        # mux_queue's sink pad through valve / convert / resample /
        # encoder, dropping any pending buffer and clearing the
        # encoder's internal window state. They pass through the valve
        # regardless of `drop` setting (events bypass the drop filter).
        # After flushing, the mux-branch holds no stale state; the next
        # game's first audio packet has the new game's PTS, aligned
        # with the new game's first video frame.
        self._flush_audio_mux_branch_locked()

        self._recording_was_disabled = True
        LOGGER.info(
            "Recording stopped for feed_id=%s",
            self._recording_feed_id,
        )

    def stop_preview(self) -> None:
        """Stop only the preview branch."""
        self._preview_running = False
        self._set_branch_enabled("preview", False)

    def stop_all(self) -> None:
        """Stop all branches, tear down the pipeline, and disconnect the source."""
        self._preview_running = False
        # If recording was armed, remember it: `FeedRuntime.rebuild` calls
        # this mid-game, and `connect_source` re-arms recording on the new
        # pipeline (see `_schedule_recording_resume`).
        was_recording = bool(getattr(self, "_recording_running", False))
        if was_recording:
            self._recording_resume_after_rebuild = True
        self._recording_running = False
        self._stop_event.set()

        for branch_name in ("preview", "record"):
            self._set_branch_enabled(branch_name, False)

        if self._appsrc is not None:
            try:
                self._appsrc.emit("end-of-stream")
            except Exception:
                pass

        if self._frame_feed_thread is not None:
            self._frame_feed_thread.join(timeout=2.0)
            self._frame_feed_thread = None

        if self._audio_feed_thread is not None:
            self._audio_feed_thread.join(timeout=2.0)
            self._audio_feed_thread = None

        if self._bus_thread is not None:
            self._bus_thread.join(timeout=2.0)
            self._bus_thread = None

        self._teardown_pipeline()
        self._source.disconnect_source()
        keeper = self._segment_bookkeeper_or_new()
        if was_recording:
            # Index the segments the old pipeline was writing so the
            # footage recorded before the dropout stays replayable. The
            # pipeline is at NULL, so every file is closed and the bus
            # thread that would have read their close messages has exited.
            # This has to happen before the new pipeline starts: its
            # running time restarts at 0.
            current = keeper.current()
            if current is not None and self._bytes_written(current.file_path) <= 0:
                # A feed that froze right after Start has a segment file
                # that never got any data. Indexing it would only hand
                # replay a file it can't open.
                LOGGER.info(
                    "not indexing %s after teardown: nothing was written to it",
                    current.file_path,
                )
                keeper.drop_current()
            self._finalize_closed_fragments(include_current=True)
        keeper.reset()
        # Phase 10.E: drain the validator worker so any finalized
        # segments still in its queue get checked before the pipeline
        # is rebuilt or torn down for good. 5s budget is generous —
        # cv2-based validation of a 4s segment is sub-second.
        worker = self._segment_validator_worker
        if worker is not None:
            try:
                worker.shutdown(timeout=5.0)
            except Exception:
                LOGGER.debug(
                    "segment_validator_worker shutdown raised", exc_info=True
                )
        # Reset for the next start (10.B reconnect path lands here too).
        self._segment_validator_worker = SegmentValidatorWorker(
            self._source.get_feed_id()
        )

    @staticmethod
    def _bytes_written(file_path: str) -> int:
        try:
            return Path(file_path).stat().st_size
        except OSError:
            return 0

    def is_source_connected(self) -> bool:
        """Return whether the underlying ingest source is connected."""
        return self._source.is_connected()

    def connect_source(self) -> bool:
        """Connect the source and build the GStreamer pipeline."""
        if not self._source.connect_source():
            return False

        try:
            self._ensure_gstreamer_loaded()
            self._build_pipeline()
            self._start_pipeline_threads()
            # The record valve stays CLOSED until `enable_file_recording`.
            # It used to be opened here "to keep the branch draining the
            # tee, because closing it can block preroll and stall the
            # preview". That worry was real: a closed valve left the
            # pipeline's PAUSED->PLAYING change pending and the preview got
            # no frames. `_build_splitmuxsink_element` now sets
            # `async-handling` on splitmuxsink, which removes that
            # dependency. Leaving the valve open instead had made
            # splitmuxsink encode and write throwaway files all session and
            # left Begin Game splicing an audio pad onto an element that
            # was already mid-file; that splice is what deadlocked a feed
            # (docs/NDI_OPEN_BUGS.md, bug 1). Closed, the first Start takes
            # the same fresh-splitmuxsink path as every later game.
        except Exception:
            self._teardown_pipeline()
            self._source.disconnect_source()
            raise
        if self._recording_resume_after_rebuild:
            self._schedule_recording_resume()
        return True

    # Mid-game rebuild: how long the resume worker waits for the new
    # pipeline to deliver video, and for the audio decision to settle,
    # before re-arming recording.
    RESUME_VIDEO_FRAMES = 30
    RESUME_AUDIO_GRACE_SECONDS = 2.0
    RESUME_GIVE_UP_SECONDS = 45.0

    def _schedule_recording_resume(self) -> None:
        """Re-arm recording on a rebuilt pipeline once it is delivering.

        `stop_all` + `connect_source` replace the whole pipeline when a
        feed is declared lost, but the operator's game is still running.
        Nothing used to re-enable recording on the new pipeline, so its
        splitmuxsink wrote files that no probe counted and the feed's
        segments never reached the DB. The audio branch can only be added
        before video flows into splitmuxsink, so this waits until video is
        arriving and audio has either been seen or given up on, then runs
        the normal `enable_file_recording` path on a worker thread.
        """
        generation = self._pipeline_generation
        feed_id = self._recording_feed_id or self._source.get_feed_id()
        threading.Thread(
            target=self._resume_recording_worker,
            args=(generation,),
            name=f"recording-resume-{feed_id}",
            daemon=True,
        ).start()

    def _resume_recording_worker(self, generation: int) -> None:
        started = time.monotonic()
        video_flowing_since: float | None = None
        while time.monotonic() - started < self.RESUME_GIVE_UP_SECONDS:
            if (
                generation != self._pipeline_generation
                or self._stop_event.is_set()
                or not self._recording_resume_after_rebuild
            ):
                # Superseded by another rebuild (which schedules its own
                # worker), a shutdown, or an explicit Start/Stop.
                return
            if self._ingest_frame_count >= self.RESUME_VIDEO_FRAMES:
                now = time.monotonic()
                if video_flowing_since is None:
                    video_flowing_since = now
                audio_settled = (
                    not self._recording_audio_enabled
                    or self._audio_format is None
                    or self._audio_present_observed
                    or now - video_flowing_since >= self.RESUME_AUDIO_GRACE_SECONDS
                )
                if audio_settled:
                    break
            time.sleep(0.1)
        else:
            LOGGER.warning(
                "recording resume for feed_id=%s gave up after %.0fs: no video "
                "from the rebuilt pipeline",
                self._recording_feed_id,
                self.RESUME_GIVE_UP_SECONDS,
            )
            record_health_event(
                severity=HealthSeverity.WARNING,
                category="recording_resume_failed",
                message=(
                    f"feed={self._recording_feed_id}: no video from the rebuilt "
                    f"pipeline within {self.RESUME_GIVE_UP_SECONDS:.0f}s; this "
                    f"feed is not recording."
                ),
                feed_id=self._recording_feed_id,
            )
            return

        session_paths = self._recording_session_paths
        if session_paths is None or generation != self._pipeline_generation:
            return
        feed_id = self._recording_feed_id
        disables_before = getattr(self, "_recording_disable_count", 0)
        try:
            # `enable_file_recording` clears the pending flag; the segment
            # counter carries on from the old pipeline so no filename is
            # reused.
            self.enable_file_recording(
                session_paths,
                feed_id,
                start_fragment_index=self._recording_segment_counter,
                game_subdir=self._recording_game_subdir,
            )
        except Exception:
            LOGGER.exception("recording resume failed for feed_id=%s", feed_id)
            record_health_event(
                severity=HealthSeverity.ERROR,
                category="recording_resume_failed",
                message=f"feed={feed_id}: re-arming recording after a rebuild raised.",
                feed_id=feed_id,
            )
            return
        if getattr(self, "_recording_disable_count", 0) != disables_before:
            # The operator pressed Stop while we were re-arming; undo it.
            LOGGER.info(
                "recording resume for feed_id=%s raced with Stop; disabling again",
                feed_id,
            )
            self.disable_file_recording()
            return
        LOGGER.info("recording re-armed after rebuild for feed_id=%s", feed_id)
        record_health_event(
            severity=HealthSeverity.INFO,
            category="recording_resumed",
            message=f"feed={feed_id}: recording re-armed after a pipeline rebuild.",
            feed_id=feed_id,
        )

    def set_frame_callback(self, callback: Callable[[MediaFrame], None]) -> None:
        """Register the legacy preview-frame callback."""
        self._frame_callback = callback

    def set_live_sample_callback(self, callback: Callable[[FrameOverlayInfo], None]) -> None:
        """Register the controller callback for live-preview frame metadata."""
        self._live_sample_callback = callback

    def set_feed_metrics(self, metrics: FeedMetrics | None) -> None:
        """Attach a `FeedMetrics` instance for per-branch FPS counting."""
        self._feed_metrics = metrics

    def set_feed_state(self, state_machine: StateMachine[FeedState] | None) -> None:
        """Attach the per-feed state machine driven by bus events."""
        self._feed_state = state_machine

    def set_recording_state(
        self, state_machine: StateMachine[RecordingState] | None
    ) -> None:
        """Attach the global recording state machine (Phase 10.C).

        Used to drive `RECORDING → RECORDING_ERROR` on ENOSPC bus
        errors so the disk-full case is distinguishable from a feed
        disconnect."""
        self._recording_state = state_machine

    def set_encoder_fallback_handler(
        self, handler: Callable[[], None] | None
    ) -> None:
        """Phase 11.A: register the encoder-fallback callback.

        Invoked from the bus-error path when caps negotiation fails on
        the recording-branch encoder. The handler must pin the next
        pipeline build to software (`force_software_encoder()`) and
        schedule a rebuild — *without* going through `FeedState
        .DISCONNECTED`, since the source is healthy and the
        ReconnectSupervisor's backoff isn't appropriate for an
        encoder-side fault.
        """
        self._encoder_fallback_handler = handler

    def force_software_encoder(self) -> None:
        """Phase 11.A: pin subsequent pipeline builds to software.

        Sticky-True for the rest of the process. A hwaccel element
        that has failed caps negotiation once is unlikely to succeed
        on retry within the same driver/runtime state; flipping this
        flag avoids a thrash loop between hwaccel retry and
        software fallback.
        """
        self._force_software_encoder = True

    def set_segment_validator_worker(
        self,
        worker: SegmentValidatorWorker | None,
    ) -> None:
        """Replace the Phase 10.E mid-session validator worker.

        Pass None to disable mid-session validation entirely (rare —
        chiefly for tests that exercise the finalize path without
        wanting a daemon thread spawned)."""
        old = self._segment_validator_worker
        self._segment_validator_worker = worker
        if old is not None and old is not worker:
            try:
                old.shutdown(timeout=1.0)
            except Exception:
                LOGGER.debug(
                    "old segment_validator_worker shutdown raised", exc_info=True
                )

    def set_metadata_db(self, db: MetadataDb | None) -> None:
        """Attach the SQLite metadata-db that segment rows are written to (slice 4.B)."""
        self._metadata_db = db

    def set_segment_index(self, index: SegmentIndex | None) -> None:
        """Attach the in-memory segment index that finalized segments are added to (slice 4.B)."""
        self._segment_index = index

    def set_session_clock(self, clock: SessionClock | None) -> None:
        """Attach the per-app monotonic session clock (slice 5.A).

        Segment session times are the pipeline's running time mapped onto
        this clock's origin, one constant per pipeline
        (`_running_time_to_monotonic_ns`), so replay queries can resolve
        session-time to a `(segment, offset_in_segment_ns)` pair without
        rerunning a per-feed PTS-mapping query (§8.3 / §6.3).
        """
        self._session_clock = clock

    def set_video_window_handle(self, window_handle: int) -> None:
        """Attach the active embedded video sink to a Qt-owned native child window."""
        self._video_window_handle = int(window_handle)
        with self._pipeline_lock:
            self._bind_active_video_sink_locked()

    def set_preview_window_handle(self, window_handle: int) -> None:
        """Backward-compatible wrapper for the shared video surface handle."""
        self.set_video_window_handle(window_handle)

    def set_native_preview_window_handle(self, role: str, window_handle: int) -> None:
        """Bind one of the per-window native preview sinks to a Qt window handle.

        `role` must be `"referee"` or `"operator"`. No-op for python_push
        sources (their preview path uses an appsink and renders via QImage).
        """
        if role not in {"referee", "operator"}:
            raise ValueError(f"Unknown native preview window role: {role!r}")
        with self._pipeline_lock:
            if role == "referee":
                self._referee_window_handle = int(window_handle)
                sink = self._referee_preview_sink
            else:
                self._operator_window_handle = int(window_handle)
                sink = self._operator_preview_sink
            if sink is None:
                # Pipeline not built yet (or not native) — handle stored
                # for later; the binding happens once native preview
                # branches exist. For native sources the binding is also
                # performed at the end of `_build_pipeline`.
                return
            self._bind_named_video_sink_locked(sink, int(window_handle))

    def set_native_preview_render_rectangle(
        self, role: str, rect: tuple[int, int, int, int]
    ) -> None:
        """Draw a per-window native preview sink into `rect` of its window.

        `rect` is `(x, y, width, height)` and may overhang the window,
        which clips it. That is how a tile zooms and pans live video:
        nothing upstream of the sink changes and there is no per-frame
        work. Stored so a sink rebuilt by a reconnect keeps the view.
        """
        if role not in {"referee", "operator"}:
            raise ValueError(f"Unknown native preview window role: {role!r}")
        with self._pipeline_lock:
            if role == "referee":
                self._referee_render_rect = rect
                sink = self._referee_preview_sink
            else:
                self._operator_render_rect = rect
                sink = self._operator_preview_sink
            if sink is not None:
                self._apply_render_rectangle_locked(sink)

    def set_native_preview_crop(
        self, role: str, crop: tuple[int, int, int, int]
    ) -> None:
        """Cut `crop` = `(left, top, right, bottom)` source pixels off the frame before a window's sink.

        This is how a tile zooms live video past what one sink surface can
        draw: the sink then only has to draw what is left. Only the referee
        window zooms, so only its branch has a crop element. `(0, 0, 0, 0)`
        passes the frame through untouched. Stored so a rebuilt branch
        keeps it.
        """
        if role != "referee":
            raise ValueError(f"Only the referee preview crops, not {role!r}")
        if len(crop) != 4 or any(int(value) < 0 for value in crop):
            raise ValueError(f"Crop must be four non-negative pixel counts: {crop!r}")
        with self._pipeline_lock:
            self._referee_crop = tuple(int(value) for value in crop)  # type: ignore[assignment]
            self._apply_referee_crop_locked()

    def _apply_referee_crop_locked(self) -> None:
        """Give the referee's `videocrop` its stored crop, if it exists yet.

        Each side pair is set shrinking-side first, so left + right (and
        top + bottom) never exceed the frame on the way to a valid pair,
        which `videocrop` would refuse.
        """
        element = self._referee_crop_element
        if element is None:
            return
        left, top, right, bottom = self._referee_crop
        try:
            for first, second, new_first, new_second in (
                ("left", "right", left, right),
                ("top", "bottom", top, bottom),
            ):
                if new_first <= element.get_property(first):
                    order = ((first, new_first), (second, new_second))
                else:
                    order = ((second, new_second), (first, new_first))
                for name, value in order:
                    element.set_property(name, value)
        except Exception:
            LOGGER.exception("Failed to set the referee preview crop %s", self._referee_crop)

    def _apply_render_rectangle_locked(self, sink: Any) -> None:
        """Give `sink` its stored render rectangle, if it has one."""
        rect = (
            self._referee_render_rect
            if sink == self._referee_preview_sink
            else self._operator_render_rect
        )
        if rect is None:
            return
        try:
            sink.set_render_rectangle(*rect)
            return
        except Exception as exc:
            LOGGER.debug(
                "video-sink direct set_render_rectangle failed for %s: %s",
                sink.get_name(),
                exc,
            )
        GstVideo = self._GstVideo
        if GstVideo is None:
            return
        try:
            GstVideo.VideoOverlay.set_render_rectangle(sink, *rect)
        except Exception:
            LOGGER.exception("Failed to set render rectangle on %s", sink.get_name())

    def _bind_named_video_sink_locked(self, sink: Any, window_handle: int) -> None:
        """Bind one specific sink to a window handle via GstVideoOverlay.

        Slice 3.A.3 retry: logs the sink name + handle + binding path
        taken so when something goes sideways on hardware we can see
        which sink actually got a usable handle. The two paths are:

        - direct `sink.set_window_handle(handle)` — works on some
          PyGObject builds where the GstVideoOverlay introspection
          attaches the method directly.
        - `GstVideo.VideoOverlay.set_window_handle(sink, handle)` —
          the canonical interface call; works everywhere but only if
          GstVideo was loaded.
        """
        sink_name = sink.get_name() if sink is not None else "<None>"
        if sink is None or window_handle is None:
            LOGGER.warning(
                "video-sink bind skipped: sink=%s handle=%r",
                sink_name,
                window_handle,
            )
            return
        try:
            sink.set_window_handle(window_handle)
            LOGGER.info(
                "video-sink bound via direct: sink=%s handle=0x%x",
                sink_name,
                int(window_handle),
            )
            self._apply_render_rectangle_locked(sink)
            return
        except Exception as exc:
            LOGGER.debug(
                "video-sink direct set_window_handle failed for %s: %s",
                sink_name,
                exc,
            )
        GstVideo = self._GstVideo
        if GstVideo is None:
            LOGGER.warning(
                "video-sink bind skipped: GstVideo unavailable, sink=%s",
                sink_name,
            )
            return
        try:
            GstVideo.VideoOverlay.set_window_handle(sink, window_handle)
            LOGGER.info(
                "video-sink bound via GstVideoOverlay: sink=%s handle=0x%x",
                sink_name,
                int(window_handle),
            )
            self._apply_render_rectangle_locked(sink)
        except Exception:
            LOGGER.exception(
                "Failed to bind video sink %s to window handle 0x%x",
                sink_name,
                int(window_handle),
            )

    def refresh_active_video_output(self) -> None:
        """Ask the active embedded video sink to redraw into the current window."""
        with self._pipeline_lock:
            self._bind_active_video_sink_locked(expose=True)

    def refresh_preview_overlay(self) -> None:
        """Backward-compatible wrapper for refreshing the active video sink."""
        self.refresh_active_video_output()

    def get_preview_sink_name(self) -> str | None:
        """Return the selected preview sink factory name."""
        return self._preview_sink_factory_name

    def get_source_name(self) -> str:
        """Return the current source display name."""
        return self._source.get_display_name()

    def get_source_feed_id(self) -> str:
        """Return the current source feed identifier."""
        return self._source.get_feed_id()

    def get_source_status_message(self) -> str | None:
        """Return the current non-fatal source status message."""
        return self._source.get_status_message()

    def get_ingest_telemetry(self) -> IngestTelemetry | None:
        """Return raw vs target ingest resolution/FPS from the live source."""
        return self._source.get_ingest_telemetry()

    def _ensure_gstreamer_loaded(self) -> None:
        if self._Gst is not None:
            return

        try:
            gi = importlib.import_module("gi")
            gi.require_version("Gst", "1.0")
            gi.require_version("GstVideo", "1.0")
            gst_module = importlib.import_module("gi.repository.Gst")
            gst_video_module = importlib.import_module("gi.repository.GstVideo")
        except Exception as exc:
            raise RuntimeError(
                "GStreamer via PyGObject is required for the current PipelineManager implementation."
            ) from exc

        gst_module.init(None)
        self._Gst = gst_module
        self._GstVideo = gst_video_module

    def _build_pipeline(self) -> None:
        with self._pipeline_lock:
            if self._pipeline is not None:
                return

            Gst = self._Gst
            assert Gst is not None

            width, height = self._source.get_frame_size()
            fps_fraction = Fraction(str(self._source.get_nominal_fps())).limit_denominator(1000)
            self._frame_duration_ns = max(1, int(Gst.SECOND * fps_fraction.denominator / fps_fraction.numerator))

            pipeline = Gst.Pipeline.new("sports-replay-pipeline")
            tee = self._make_element("tee", "source_tee")
            pipeline.add(tee)

            if self._source.pipeline_mode == PipelineMode.NATIVE:
                chain = self._source.build_native_chain(Gst)
                if chain is None:
                    raise RuntimeError(
                        f"Native source {self._source.get_feed_id()!r} did not "
                        f"build an element chain; check `connect_source()` "
                        f"succeeded and required plugins are installed."
                    )
                # Add each native source element to the parent pipeline,
                # then run the source's static-link step now that they share
                # a parent.
                for element in chain["elements"]:
                    pipeline.add(element)
                if not self._source.link_native_chain_static():
                    raise RuntimeError(
                        "Native source failed to link its static element chain."
                    )
                video_src = chain["video_src_pad"]
                tee_sink = tee.get_static_pad("sink")
                if (
                    video_src is None
                    or tee_sink is None
                    or video_src.link(tee_sink) != Gst.PadLinkReturn.OK
                ):
                    raise RuntimeError(
                        "Failed to link the native video src pad into the video tee."
                    )
                self._native_audio_src_pad = chain["audio_src_pad"]
                ingest_frame_pad = chain.get("ingest_frame_pad")
                if ingest_frame_pad is not None:
                    ingest_frame_pad.add_probe(
                        Gst.PadProbeType.BUFFER,
                        self._on_ingest_frame_probe,
                        None,
                    )
                self._ingest_rate_element = chain.get("rate_element")
                self._frame_spacer = chain.get("frame_spacer")
                self._appsrc = None
            else:
                appsrc = self._make_element("appsrc", "source_appsrc")
                source_convert = self._make_element("videoconvert", "source_convert")
                appsrc.set_property("is-live", True)
                appsrc.set_property("format", Gst.Format.TIME)
                appsrc.set_property("block", True)
                appsrc.set_property("do-timestamp", False)
                appsrc.set_property(
                    "caps",
                    Gst.Caps.from_string(
                        "video/x-raw,format=BGR,"
                        f"width={width},height={height},"
                        f"framerate={fps_fraction.numerator}/{fps_fraction.denominator}"
                    ),
                )
                pipeline.add(appsrc)
                pipeline.add(source_convert)
                if not appsrc.link(source_convert) or not source_convert.link(tee):
                    raise RuntimeError("Failed to link the GStreamer source path.")
                self._native_source_bin = None
                self._ingest_rate_element = None
                self._frame_spacer = None
                self._appsrc = appsrc

            self._pipeline = pipeline
            self._bus = pipeline.get_bus()
            if self._bus is not None:
                self._bus.enable_sync_message_emission()
                self._bus.connect("sync-message::element", self._on_bus_sync_message)
            self._tee_request_pads.clear()
            self._audio_tee_request_pads.clear()
            self._branch_valves.clear()
            self._audio_branch_valves.clear()
            self._preview_sink = None
            self._preview_sink_factory_name = None
            self._preview_probe_pad = None
            self._preview_probe_id = None

            self._add_branch("preview")
            self._add_branch("record")
            self._build_audio_path_locked()

            # If window handles were registered before the pipeline was
            # built, bind them to the freshly-created native preview sinks.
            # Slice 3.A.3 retry: log pre-bind state so it's clear from
            # the run log whether both sinks got handles before the
            # pipeline transitions to PLAYING.
            LOGGER.info(
                "native-preview pre-bind: referee_sink=%s referee_handle=%r "
                "operator_sink=%s operator_handle=%r",
                self._referee_preview_sink.get_name() if self._referee_preview_sink else None,
                self._referee_window_handle,
                self._operator_preview_sink.get_name() if self._operator_preview_sink else None,
                self._operator_window_handle,
            )
            if self._referee_preview_sink is not None and self._referee_window_handle is not None:
                self._bind_named_video_sink_locked(
                    self._referee_preview_sink, self._referee_window_handle
                )
            if self._operator_preview_sink is not None and self._operator_window_handle is not None:
                self._bind_named_video_sink_locked(
                    self._operator_preview_sink, self._operator_window_handle
                )

            state_change = pipeline.set_state(Gst.State.PLAYING)
            if state_change == Gst.StateChangeReturn.FAILURE:
                raise RuntimeError("Failed to move the GStreamer pipeline to PLAYING.")
            # Phase 7.E: anchor the audio-missing grace timer. The
            # _on_record_branch_buffer_probe checks elapsed time vs
            # this anchor and emits a health event if `recording_audio_enabled`
            # is True but no audio buffer has arrived after the grace.
            self._pipeline_started_monotonic_ns = time.monotonic_ns()
            self._pipeline_generation += 1
            self._ingest_frame_count = 0
            # The splitmuxsink built above has never seen data. Treating it
            # as "previously disabled" makes the first Start take the same
            # path as every later game: `enable_file_recording` replaces it
            # with a fresh element that gets its audio_%u pad (and video
            # link) BEFORE any video flows. Adding the audio pad to an
            # element already mid-file is what deadlocked a feed at Begin
            # Game (docs/NDI_OPEN_BUGS.md, bug 1).
            self._recording_was_disabled = True

    def _configure_preview_queue(self, queue: Any, branch_name: str) -> None:
        """Apply the §4.3 preview queue policy.

        Leaky-downstream by default so a slow preview drops frames
        rather than pushing back on the source tee, time-bounded, with
        a small buffer-count cap as a secondary guard. Phase 11.C made
        these values overridable via `[media.queue_policy.preview]`.
        """
        policy = self._preview_queue_policy
        leaky = int(policy["leaky"])
        max_size_buffers = int(policy["max_buffers"])
        max_size_time_ns = int(policy["max_size_time_ms"]) * 1_000_000
        try:
            queue.set_property("leaky", leaky)
            queue.set_property("max-size-buffers", max_size_buffers)
            queue.set_property("max-size-time", max_size_time_ns)
            queue.set_property("max-size-bytes", 0)
        except Exception:
            LOGGER.exception("Failed to configure preview queue policy")
        self._branch_queues[branch_name] = queue
        self._branch_queue_caps[branch_name] = {
            "max_size_buffers": max_size_buffers,
            "max_size_time_ns": max_size_time_ns,
        }

    def _configure_record_queue(self, queue: Any, branch_name: str) -> None:
        """Apply the §4.4 record queue policy.

        Non-leaky by default: pressure on the recording branch must
        surface as a `RECORDING_ERROR` health event rather than
        silently dropping buffers. Time-bounded at one segment's worth
        of frames (auto-derived from `recording_segment_duration_seconds`)
        unless the operator has set an explicit `max_size_time_ms` in
        `[media.queue_policy.recording]`. Phase 11.C made these values
        overridable.
        """
        Gst = self._Gst
        assert Gst is not None
        policy = self._recording_queue_policy
        leaky = int(policy["leaky"])
        max_size_buffers = int(policy["max_buffers"])
        configured_time_ms = policy.get("max_size_time_ms")
        if configured_time_ms is None:
            # Default — derive one segment's worth of nanoseconds.
            max_size_time_ns = int(
                self._recording_segment_duration_seconds * Gst.SECOND
            )
        else:
            max_size_time_ns = int(configured_time_ms) * 1_000_000
        try:
            queue.set_property("leaky", leaky)
            queue.set_property("max-size-buffers", max_size_buffers)
            queue.set_property("max-size-time", max_size_time_ns)
            queue.set_property("max-size-bytes", 0)
        except Exception:
            LOGGER.exception("Failed to configure record queue policy")
        self._branch_queues[branch_name] = queue
        self._branch_queue_caps[branch_name] = {
            "max_size_buffers": max_size_buffers,
            "max_size_time_ns": max_size_time_ns,
        }

    def sample_queue_depths(self) -> dict[str, dict[str, int]]:
        """Read `current-level-*` from each tracked branch queue.

        Returns a mapping from branch name to a dict with `buffers`,
        `time_ns`, and the configured max for each. Used by the
        telemetry hub's periodic sampler. Errors are swallowed and
        return zero — a flaky element shouldn't break the diagnostics
        widget.
        """
        out: dict[str, dict[str, int]] = {}
        for name, queue in self._branch_queues.items():
            try:
                buffers = int(queue.get_property("current-level-buffers") or 0)
                time_ns = int(queue.get_property("current-level-time") or 0)
            except Exception:
                buffers = 0
                time_ns = 0
            caps = self._branch_queue_caps.get(name, {})
            out[name] = {
                "buffers": buffers,
                "time_ns": time_ns,
                "max_buffers": int(caps.get("max_size_buffers", 0)),
                "max_time_ns": int(caps.get("max_size_time_ns", 0)),
            }
        return out

    def sample_rate_conversion(self) -> dict[str, int] | None:
        """Read the ingest `videorate`'s cumulative `drop` / `duplicate` counters.

        Also the frame spacer's cumulative counters (`spacer_frames`,
        `spacer_spaced`, `spacer_stops`, `spacer_slips`) when the feed has one.

        Returns None for sources without an ingest rate converter
        (`python_push`) or before the pipeline is built. Used by the
        telemetry hub's periodic sampler; errors are swallowed like
        `sample_queue_depths`.
        """
        element = self._ingest_rate_element
        if element is None:
            return None
        try:
            totals = {
                "dropped": int(element.get_property("drop") or 0),
                "duplicated": int(element.get_property("duplicate") or 0),
            }
            spacer = self._frame_spacer
            if spacer is not None:
                totals.update(spacer.counters())
            return totals
        except Exception:
            return None

    def _add_branch(self, branch_name: str) -> None:
        if branch_name == "preview":
            self._add_preview_branch(branch_name)
            return
        if branch_name == "record":
            self._add_record_branch_via_splitmuxsink(branch_name)
            return
        raise RuntimeError(f"Unknown branch_name {branch_name!r}")

    def _add_preview_branch(self, branch_name: str) -> None:
        """Pick the preview branch shape based on the source's pipeline mode.

        Slice 3.A.3 (retry): NATIVE sources go through
        `_add_native_preview_branch` (d3d11videosink rendering directly
        into the window's child surface — no Python pixel hop). The
        original 3.A.3 attempt was reverted because of a "third
        Direct3D11 renderer window" symptom; the most likely cause was
        the legacy replay pipeline's d3d11videosink (which 4.D removed
        entirely), so this retry should not reproduce that failure.

        `force_python_push_preview` is the operator-level escape hatch
        — flip it on in `app_settings.toml` if the d3d11 path
        misbehaves on the local hardware.

        `python_push` sources (synthetic test source) always take the
        appsink path; they have no native GStreamer source to feed
        d3d11videosink anyway.
        """
        if (
            self._source.pipeline_mode == PipelineMode.NATIVE
            and not self._force_python_push_preview
        ):
            self._add_native_preview_branch(branch_name)
            return
        self._add_python_push_preview_branch(branch_name)

    def _add_python_push_preview_branch(self, branch_name: str) -> None:
        """Legacy preview branch used by python_push (synthetic) sources.

        Frames flow `tee → queue → valve → videoconvert → appsink`; the
        appsink emits `new-sample` and `_on_preview_sample` reshapes the
        buffer into a NumPy `MediaFrame` for QImage rendering.

        Slice 3.B: explicit §4.3 queue policy — leaky downstream so a
        slow preview consumer drops frames rather than back-pressuring
        the source tee, and time-bounded at 200 ms so the preview never
        falls more than that behind live. The policy is codified here
        rather than left as queue defaults so 3.A.3 / NDI hardware
        retries can't accidentally regress it.
        """
        assert self._pipeline is not None
        Gst = self._Gst
        assert Gst is not None

        queue = self._make_element("queue", f"{branch_name}_queue")
        valve = self._make_element("valve", f"{branch_name}_valve")
        convert = self._make_element("videoconvert", f"{branch_name}_convert")
        sink = self._make_element("appsink", f"{branch_name}_sink")

        self._configure_preview_queue(queue, branch_name)
        valve.set_property("drop", True)
        sink.set_property("emit-signals", True)
        sink.set_property("sync", False)
        # async=False prevents this sink from gating the pipeline's
        # PAUSED→PLAYING transition on preroll.
        sink.set_property("async", False)
        sink.set_property("drop", True)
        sink.set_property("max-buffers", 2)
        sink.set_property("caps", Gst.Caps.from_string("video/x-raw,format=BGR"))
        sink.connect("new-sample", self._on_preview_sample)

        self._pipeline.add(queue)
        self._pipeline.add(valve)
        self._pipeline.add(convert)
        self._pipeline.add(sink)

        if not queue.link(valve) or not valve.link(convert) or not convert.link(sink):
            raise RuntimeError(f"Failed to link the {branch_name} branch.")

        tee_src_pad = self._request_tee_pad()
        queue_sink_pad = queue.get_static_pad("sink")
        if tee_src_pad.link(queue_sink_pad) != Gst.PadLinkReturn.OK:
            raise RuntimeError(f"Failed to link tee output to the {branch_name} branch.")

        queue.sync_state_with_parent()
        valve.sync_state_with_parent()
        convert.sync_state_with_parent()
        sink.sync_state_with_parent()

        self._branch_valves[branch_name] = valve
        self._preview_sink = sink
        self._preview_sink_factory_name = "appsink-preview"

    def _add_native_preview_branch(self, branch_name: str) -> None:
        """Native preview branch (slice 3.A.3).

        Frames flow `tee → queue → valve → videoconvert → preview_tee →
        [operator d3d11videosink, program d3d11videosink]`. There is no
        appsink on the preview path — frames never enter Python on the hot
        path. A buffer pad probe on `videoconvert.src` ticks per-feed
        metrics and synthesizes a `FrameOverlayInfo` so the operator's
        `PlaybackController` state machine still sees frame-arrival events.
        """
        assert self._pipeline is not None
        Gst = self._Gst
        assert Gst is not None

        queue = self._make_element("queue", f"{branch_name}_queue")
        valve = self._make_element("valve", f"{branch_name}_valve")
        convert = self._make_element("videoconvert", f"{branch_name}_convert")
        preview_tee = self._make_element("tee", f"{branch_name}_window_tee")
        referee_sink, referee_factory = self._make_video_sink(
            f"{branch_name}_referee_sink"
        )
        operator_sink, operator_factory = self._make_video_sink(
            f"{branch_name}_operator_sink"
        )

        self._configure_preview_queue(queue, branch_name)
        valve.set_property("drop", True)
        for sink in (referee_sink, operator_sink):
            self._set_property_if_supported(sink, "sync", False)
            self._set_property_if_supported(sink, "async", False)
            self._set_property_if_supported(sink, "force-aspect-ratio", True)

        for element in (queue, valve, convert, preview_tee, referee_sink, operator_sink):
            self._pipeline.add(element)

        if not (queue.link(valve) and valve.link(convert) and convert.link(preview_tee)):
            raise RuntimeError(f"Failed to link the {branch_name} branch head.")

        # Each window's sink consumes its own request-pad off the per-branch tee.
        # Each per-window queue is leaky-downstream + time-bounded so a
        # blocked window (minimized, occluded, dead d3d11 device) drops
        # frames rather than back-pressuring the source tee and freezing
        # the whole pipeline. This is the §4.3 policy applied to the
        # native-preview window queues — the head queue already has it
        # via _configure_preview_queue.
        for sink, label in (
            (referee_sink, "referee"),
            (operator_sink, "operator"),
        ):
            sink_queue = self._make_element("queue", f"{branch_name}_{label}_queue")
            try:
                sink_queue.set_property("leaky", 2)  # GST_QUEUE_LEAK_DOWNSTREAM
                sink_queue.set_property("max-size-buffers", 4)
                sink_queue.set_property("max-size-time", 200_000_000)  # 200 ms
                sink_queue.set_property("max-size-bytes", 0)
            except Exception:
                LOGGER.exception(
                    "Failed to configure %s native-preview queue policy", label
                )
            self._pipeline.add(sink_queue)
            if label == "referee":
                # Zoomed live video is cropped here when one sink surface
                # can't draw it. At (0, 0, 0, 0) the element passes frames
                # straight through.
                crop = self._make_element(
                    "videocrop", f"{branch_name}_referee_crop"
                )
                self._pipeline.add(crop)
                if not (sink_queue.link(crop) and crop.link(sink)):
                    raise RuntimeError(
                        "Failed to link the referee preview queue to its video sink."
                    )
                self._referee_crop_element = crop
                self._apply_referee_crop_locked()
                crop.sync_state_with_parent()
            elif not sink_queue.link(sink):
                raise RuntimeError(
                    f"Failed to link the {label} preview queue to its video sink."
                )
            tee_pad = preview_tee.request_pad_simple("src_%u")
            if tee_pad is None:
                tee_pad = preview_tee.get_request_pad("src_%u")
            sink_queue_sink_pad = sink_queue.get_static_pad("sink")
            if (
                tee_pad is None
                or sink_queue_sink_pad is None
                or tee_pad.link(sink_queue_sink_pad) != Gst.PadLinkReturn.OK
            ):
                raise RuntimeError(
                    f"Failed to fan {label} preview branch off the per-branch tee."
                )
            sink_queue.sync_state_with_parent()
            sink.sync_state_with_parent()

        # Link the source tee → branch head.
        source_tee_pad = self._request_tee_pad()
        queue_sink_pad = queue.get_static_pad("sink")
        if source_tee_pad.link(queue_sink_pad) != Gst.PadLinkReturn.OK:
            raise RuntimeError(
                f"Failed to link source tee output to the {branch_name} branch."
            )

        queue.sync_state_with_parent()
        valve.sync_state_with_parent()
        convert.sync_state_with_parent()
        preview_tee.sync_state_with_parent()

        # Buffer probe for metrics + state tracking. Runs on the streaming
        # thread but does no pixel-data work — just a pts read and metric
        # tick — so it doesn't block the GIL.
        convert_src_pad = convert.get_static_pad("src")
        if convert_src_pad is not None:
            convert_src_pad.add_probe(
                Gst.PadProbeType.BUFFER,
                self._on_native_preview_buffer_probe,
                None,
            )

        self._branch_valves[branch_name] = valve
        # `_preview_sink` is the operator-window sink — that's the one the
        # legacy `_video_window_handle` setter binds to, mirroring the
        # replay-sink convention.
        self._preview_sink = referee_sink
        self._preview_sink_factory_name = referee_factory
        self._referee_preview_sink = referee_sink
        self._operator_preview_sink = operator_sink

    def _on_native_preview_buffer_probe(self, _pad: Any, info: Any, _user: Any) -> Any:
        """Buffer probe for native preview: ticks metrics + frame-overlay state.

        Runs on the GStreamer streaming thread for every buffer that crosses
        videoconvert.src. Deliberately does NO pixel-data work — pulls only
        the buffer's PTS and feeds the existing `_live_sample_callback` so
        the operator's `PlaybackController` keeps its state machine in sync.
        """
        Gst = self._Gst
        if Gst is None:
            return Gst.PadProbeReturn.OK if Gst is not None else 0
        # `tick_source` lives on the ingest chain (`_on_ingest_frame_probe`);
        # this point is past the leaky preview queue, so it only sees what
        # the preview kept.
        if self._feed_metrics is not None and self._preview_running:
            self._feed_metrics.tick_preview()
        if self._preview_running and self._live_sample_callback is not None:
            buffer = info.get_buffer()
            pts_seconds: float | None = None
            frame_id: int | None = None
            if buffer is not None:
                if buffer.pts != Gst.CLOCK_TIME_NONE:
                    pts_seconds = float(buffer.pts) / float(Gst.SECOND)
                if buffer.offset != Gst.BUFFER_OFFSET_NONE:
                    frame_id = int(buffer.offset)
            overlay = FrameOverlayInfo(
                feed_id=self._source.get_feed_id(),
                source_name=self._source.get_display_name(),
                frame_id=frame_id,
                capture_timestamp=pts_seconds if pts_seconds is not None else time.time(),
            )
            try:
                self._live_sample_callback(overlay)
            except Exception:
                LOGGER.exception("native preview live_sample_callback raised")
        return Gst.PadProbeReturn.OK

    def _on_ingest_frame_probe(self, _pad: Any, info: Any, _user: Any) -> Any:
        """Once per frame a native source delivered: re-time it, and count it.

        Sits on the ingest chain ahead of `videorate` and the tee. So a time
        changed here is what rate conversion, preview and recording all see,
        and the count is the sender's real rate, not the converted one. Only
        the buffer's time is touched, never its pixels.
        """
        spacer = self._frame_spacer
        if spacer is not None:
            try:
                spacer.apply(info.get_buffer(), self._Gst)
            except Exception:
                # Once, not per frame: carry on with the receiver's own times.
                self._frame_spacer = None
                LOGGER.exception(
                    "frame spacing failed for feed_id=%s; turned off until the "
                    "pipeline is rebuilt",
                    self._source.get_feed_id(),
                )
        if self._feed_metrics is not None:
            self._feed_metrics.tick_source()
        self._ingest_frame_count += 1
        # The record branch's own probe used to run this check, but the
        # record valve is now closed until Start, so run it here too.
        # `_maybe_warn_audio_missing` fires at most once.
        self._maybe_warn_audio_missing()
        return self._Gst.PadProbeReturn.OK

    def _add_record_branch_via_splitmuxsink(self, branch_name: str) -> None:
        """Native segmented recording branch (Phase 4.A).

        Replaces the old `appsink → MuxedMediaWriter` path. Element shape::

            tee → queue → valve → videoconvert → jpegenc → splitmuxsink

        `splitmuxsink` writes one MKV file per segment under
        `<session>/recording/<feed_id>/segment_NNNNN.mkv`. Filename is
        chosen by the `format-location` callback so we can interpolate
        session paths and feed ids that aren't known until the operator
        clicks "Start game recording". The valve stays closed (drop=True)
        until `enable_file_recording` opens it; closing it again on
        `disable_file_recording` stops feeding the muxer (the current
        segment's tail may be slightly truncated, acceptable per §6.5
        — slice 4.E quarantines/recovers incomplete segments).

        A buffer probe on `videoconvert.src` ticks `tick_recording`
        whenever frames are flowing, so the diagnostics widget continues
        to show recording activity.
        """
        assert self._pipeline is not None
        Gst = self._Gst
        assert Gst is not None

        queue = self._make_element("queue", f"{branch_name}_queue")
        valve = self._make_element("valve", f"{branch_name}_valve")
        convert = self._make_element("videoconvert", f"{branch_name}_convert")
        self._configure_record_queue(queue, branch_name)
        # Phase 11.B caps follow-up: pin the format to whatever the
        # selected encoder accepts. MJPEG wants 4:2:0 BT.601; ProRes
        # wants 10-bit 4:2:2; DNxHR (LB/SQ/HQ) wants 8-bit 4:2:2. See
        # `_recording_encode_caps_string` for the rationale.
        encode_caps = self._make_element("capsfilter", f"{branch_name}_encode_caps")
        encode_caps.set_property(
            "caps",
            Gst.Caps.from_string(self._recording_encode_caps_string()),
        )
        # Phase 11.A: pick the encoder element via the factory.
        # Sticky-software fallback when a prior pipeline build saw the
        # hwaccel element fail caps negotiation; otherwise probes
        # `Gst.ElementFactory.find()` per the requested hwaccel.
        encoder_selection = select_encoder(
            hwaccel=self._media_hardware_acceleration,
            codec=self._recording_codec,
            gst_module=Gst,
            force_software=self._force_software_encoder,
            encoder_settings=self._encoder_settings,
        )
        encoder = self._make_element(
            encoder_selection.element_name,
            f"{branch_name}_{encoder_selection.element_name}",
        )
        for prop_name, prop_value in encoder_selection.factory_args.items():
            encoder.set_property(prop_name, prop_value)
        splitmuxsink = self._build_splitmuxsink_element(branch_name)

        valve.set_property("drop", True)

        for element in (queue, valve, convert, encode_caps, encoder, splitmuxsink):
            self._pipeline.add(element)

        if not (
            queue.link(valve)
            and valve.link(convert)
            and convert.link(encode_caps)
        ):
            raise RuntimeError(
                f"Failed to link queue/valve/convert/encode_caps for "
                f"branch={branch_name}"
            )

        # Phase 11.A: hwaccel encoders can refuse the caps that
        # encode_caps pins (driver-specific). `qsvjpegenc` always
        # refused the old `format=I420` pin because it only takes
        # NV12 / YUY2 / BGRA; the pin is NV12 now, so it links. When the
        # link fails AND the chosen encoder is hwaccel, swap in the
        # software fallback in-place so the pipeline can still build,
        # set the sticky software flag for the rest of the process,
        # and emit a `hwaccel_negotiation_failed` WARNING.
        feed_id_for_log = self._source.get_feed_id()
        if not encode_caps.link(encoder):
            if encoder_selection.is_software_fallback:
                raise RuntimeError(
                    f"software encoder {encoder_selection.element_name} "
                    f"failed to link from encode_caps for branch={branch_name}"
                )
            failed_element_name = encoder_selection.element_name
            LOGGER.warning(
                "encoder %s failed to link from encode_caps for feed=%s — "
                "swapping in software fallback",
                failed_element_name,
                feed_id_for_log,
            )
            record_health_event(
                severity=HealthSeverity.WARNING,
                category="hwaccel_negotiation_failed",
                message=(
                    f"feed={feed_id_for_log}: {failed_element_name} could not "
                    f"link to upstream caps "
                    f"({self._recording_encode_caps_string()}) — "
                    f"falling back to software encoder."
                ),
                feed_id=feed_id_for_log,
                metadata={
                    "failed_element": failed_element_name,
                    "requested_hwaccel": encoder_selection.requested_hwaccel,
                    "stage": "build_time_link",
                    "encode_caps": self._recording_encode_caps_string(),
                },
            )
            self._pipeline.remove(encoder)
            self._force_software_encoder = True
            encoder_selection = select_encoder(
                hwaccel=self._media_hardware_acceleration,
                codec=self._recording_codec,
                gst_module=Gst,
                force_software=True,
                encoder_settings=self._encoder_settings,
            )
            encoder = self._make_element(
                encoder_selection.element_name,
                f"{branch_name}_{encoder_selection.element_name}",
            )
            for prop_name, prop_value in encoder_selection.factory_args.items():
                encoder.set_property(prop_name, prop_value)
            self._pipeline.add(encoder)
            if not encode_caps.link(encoder):
                raise RuntimeError(
                    f"software encoder {encoder_selection.element_name} also "
                    f"failed to link from encode_caps for branch={branch_name}"
                )

        if not encoder.link(splitmuxsink):
            raise RuntimeError(
                f"Failed to link encoder {encoder_selection.element_name} → "
                f"splitmuxsink for branch={branch_name}"
            )

        tee_src_pad = self._request_tee_pad()
        queue_sink_pad = queue.get_static_pad("sink")
        if tee_src_pad.link(queue_sink_pad) != Gst.PadLinkReturn.OK:
            raise RuntimeError(
                f"Failed to link tee output to the {branch_name} branch."
            )

        # Buffer probe for the recording-fps metric. Runs on the streaming
        # thread; ticks a counter and returns. No pixel-data work.
        convert_src_pad = convert.get_static_pad("src")
        if convert_src_pad is not None:
            convert_src_pad.add_probe(
                Gst.PadProbeType.BUFFER,
                self._on_record_branch_buffer_probe,
                None,
            )

        # Slice 4.B: probe the encoder's src so each segment's frame count
        # is the number of *encoded* buffers (what splitmuxsink writes to
        # disk) whose running time falls inside it. The probe also sees
        # downstream events, to keep the segment for the PTS -> running
        # time conversion.
        encoder_src_pad = encoder.get_static_pad("src")
        if encoder_src_pad is not None:
            encoder_src_pad.add_probe(
                Gst.PadProbeType.BUFFER | Gst.PadProbeType.EVENT_DOWNSTREAM,
                self._on_record_encoder_buffer_probe,
                None,
            )

        for element in (queue, valve, convert, encode_caps, encoder, splitmuxsink):
            element.sync_state_with_parent()

        self._branch_valves[branch_name] = valve
        self._splitmuxsink = splitmuxsink
        # Capture refs needed by the rebuild path / first-start
        # splitmuxsink build.
        self._record_branch_encoder = encoder
        self._record_branch_encoder_selection = encoder_selection
        # Read by `_on_record_encoder_buffer_probe`, which is already on
        # the encoder's src pad; set after any in-place software fallback
        # so it describes the encoder that is actually in the pipeline.
        self._record_encoder_needs_keyframe_flag = (
            encoder_selection.element_name in ENCODERS_FLAGGING_DELTA_UNITS
        )
        self._record_branch_name = branch_name

        # Surface the choice: INFO log + diagnostics field. `hwaccel_fallback`
        # health event fires only when an unrequested fallback happened
        # (operator asked for hwaccel and got software). "auto" and "none"
        # mean software on purpose, so no event fires for them.
        LOGGER.info(
            "recording encoder feed=%s codec=%s element=%s reason=%s",
            feed_id_for_log,
            self._recording_codec,
            encoder_selection.element_name,
            encoder_selection.reason,
        )
        if self._feed_metrics is not None:
            self._feed_metrics.set_recording_encoder(encoder_selection.element_name)
        if (
            encoder_selection.is_software_fallback
            and encoder_selection.requested_hwaccel not in ("auto", "none")
            and not self._force_software_encoder
        ):
            record_health_event(
                severity=HealthSeverity.INFO,
                category="hwaccel_fallback",
                message=(
                    f"feed={feed_id_for_log}: requested hardware_acceleration="
                    f"{encoder_selection.requested_hwaccel} but using "
                    f"{encoder_selection.element_name} — {encoder_selection.reason}"
                ),
                feed_id=feed_id_for_log,
                metadata={
                    "requested_hwaccel": encoder_selection.requested_hwaccel,
                    "codec": self._recording_codec,
                    "fallback_element": encoder_selection.element_name,
                    "reason": encoder_selection.reason,
                },
            )

    def _recording_muxer_factory(self) -> str:
        """Phase 11.B: muxer element name for the chosen container.

        `matroskamux` for MKV (existing); `qtmux` for MOV (the natural
        ProRes / DNxHR pairing). The codec/container pair was already
        validated against `_VALID_CODEC_CONTAINER_PAIRS` at __init__,
        so an unexpected value here is a programming error.

        Probes `Gst.ElementFactory.find()` for the muxer at call time
        and surfaces a clear error if it isn't registered — matroskamux
        and qtmux both ship in `gst-plugins-good`, so a miss usually
        means a fundamentally broken GStreamer install.
        """
        if self._recording_container == "mkv":
            muxer = "matroskamux"
        elif self._recording_container == "mov":
            muxer = "qtmux"
        else:
            raise AssertionError(
                f"unexpected recording_container={self._recording_container!r} "
                f"(should have been caught by __init__ validator)"
            )
        Gst = self._Gst
        if Gst is not None and not Gst.ElementFactory.find(muxer):
            raise RuntimeError(
                f"GStreamer muxer element {muxer!r} is not registered "
                f"(needed for recording_container={self._recording_container!r}). "
                f"Both matroskamux and qtmux ship with gst-plugins-good — "
                f"check that the GStreamer install is complete."
            )
        return muxer

    def _recording_encode_caps_string(self) -> str:
        """Phase 11.B caps follow-up: pick the videoconvert→encoder
        capsfilter constraint per codec.

        Each encoder accepts a different pixel-format set:

        - `jpegenc` / `qsvjpegenc` (MJPEG): NV12 (8-bit 4:2:0, the
          ingest working format). `jpegenc` takes NV12 as readily as
          I420 (same CPU, same output), and `qsvjpegenc` takes only
          NV12 / YUY2 / BGRA, so one caps string serves both and
          the hardware encoder links. Pinned to BT.601 colorimetry
          because JPEG has no standardized colorimetry tag — players
          decode assuming BT.601, so the source's BT.709 must be
          converted upstream of the encoder to keep colors stable.
          Caps negotiation moves that one conversion to the ingest
          chain (see `NDIReceiver.working_caps_string`), so the
          record branch's `videoconvert` normally just passes frames.
        - `avenc_prores_ks` / `avenc_prores`: I422_10LE only (10-bit
          4:2:2). 8-bit and 4:2:0 are rejected outright.
        - `avenc_dnxhd` (DNxHR LB/SQ/HQ): Y42B (8-bit 4:2:2).
          Higher-bit-depth profiles (HQX/444) want 10-bit but they're
          out of 11.B/C scope.

        Colorimetry pinning is JPEG-specific; ProRes/DNxHR carry
        proper colorimetry tags in the bitstream + container, so
        videoconvert is free to pass the source's colorimetry through.
        """
        if self._recording_codec == "mjpeg":
            return "video/x-raw,format=NV12,colorimetry=bt601"
        if self._recording_codec == "prores":
            return "video/x-raw,format=I422_10LE"
        if self._recording_codec == "dnxhr":
            return "video/x-raw,format=Y42B"
        raise AssertionError(
            f"unexpected recording_codec={self._recording_codec!r} "
            f"(should have been caught by __init__ validator)"
        )

    def _segment_extension(self) -> str:
        """Phase 11.B: file extension matching the muxer's container."""
        if self._recording_container == "mkv":
            return "mkv"
        if self._recording_container == "mov":
            return "mov"
        raise AssertionError(
            f"unexpected recording_container={self._recording_container!r}"
        )

    def _build_splitmuxsink_element(self, branch_name: str) -> Any:
        """Create + configure a `splitmuxsink` element.

        Factored out so `_rebuild_splitmuxsink_locked` (called on the
        second-and-subsequent Start) can reuse identical configuration
        without duplicating the property/signal wiring.
        """
        Gst = self._Gst
        assert Gst is not None
        sink = self._make_element("splitmuxsink", f"{branch_name}_splitmuxsink")
        max_size_time_ns = int(self._recording_segment_duration_seconds * Gst.SECOND)
        sink.set_property("max-size-time", max_size_time_ns)
        sink.set_property("muxer-factory", self._recording_muxer_factory())
        # `async-finalize=True` finalizes closed segments on a worker thread
        # so the streaming thread never blocks on disk flush.
        self._set_property_if_supported(sink, "async-finalize", True)
        # splitmuxsink is a bin whose output only prerolls once a buffer
        # reaches it, and the record valve stays closed until Start. Left
        # alone, the parent pipeline reports its PAUSED->PLAYING change as
        # ASYNC forever and a live preview sink (d3d11videosink is async)
        # receives no frames at all. `async-handling` makes the bin absorb
        # its children's async state changes instead of passing them up.
        # Measured: preview 0 fps without it, ~58 fps with it.
        self._set_property_if_supported(sink, "async-handling", True)
        if self._recording_muxer_factory() == "matroskamux":
            self._set_matroska_timecodescale(sink)
        # `format-location-full` (not `format-location`) hands over the
        # first buffer of each new file: its running time is where the
        # new segment starts and the previous one ends.
        sink.connect("format-location-full", self._on_splitmuxsink_format_location)
        return sink

    def _set_matroska_timecodescale(self, sink: Any) -> None:
        """Store mkv timestamps in 100 us steps instead of 1 ms."""
        Gst = self._Gst
        try:
            sink.set_property(
                "muxer-properties",
                Gst.Structure.new_from_string(
                    f"properties,timecodescale=(gint64){_MATROSKA_TIMECODESCALE_NS}"
                ),
            )
        except Exception as exc:
            LOGGER.warning(
                "could not set matroskamux timecodescale (%s); segment files "
                "keep 1 ms timestamps",
                exc,
            )

    def _rebuild_splitmuxsink_locked(self) -> None:
        """Replace the existing splitmuxsink with a fresh instance.

        Called on Start after a previous Stop. State-cycling the
        existing splitmuxsink (NULL → PLAYING) wasn't enough — its
        internal "current file" pointer survived the cycle, so
        post-Start buffers appended to the previous game's last file
        instead of triggering a fresh `format-location` call. A new
        element instance has no such state.

        Steps:
          1. Unlink encoder → old splitmuxsink.
          2. Set old splitmuxsink to NULL (defensive — disable should
             have done this already, but a no-op repeat is safe).
          3. Remove old splitmuxsink from the pipeline.
          4. Build a fresh splitmuxsink with the same config.
          5. Add to pipeline, link encoder → new splitmuxsink.
          6. `sync_state_with_parent` to bring it to PLAYING.
          7. Update `self._splitmuxsink` to point at the new instance.
        """
        if (
            self._splitmuxsink is None
            or self._record_branch_encoder is None
            or self._record_branch_name is None
            or self._pipeline is None
            or self._Gst is None
        ):
            LOGGER.warning(
                "rebuild_splitmuxsink: prerequisites missing; skipping rebuild "
                "(splitmuxsink=%s encoder=%s branch=%s pipeline=%s Gst=%s)",
                self._splitmuxsink is not None,
                self._record_branch_encoder is not None,
                self._record_branch_name is not None,
                self._pipeline is not None,
                self._Gst is not None,
            )
            return
        old = self._splitmuxsink
        encoder = self._record_branch_encoder
        branch_name = self._record_branch_name
        LOGGER.info(
            "rebuild_splitmuxsink: starting for feed_id=%s",
            self._recording_feed_id,
        )
        try:
            encoder.unlink(old)
        except Exception:
            LOGGER.exception(
                "rebuild_splitmuxsink: unlink encoder → old failed"
            )
        # Explicitly unlink the audio encoder's src pad from the OLD
        # splitmuxsink's audio_%u request pad BEFORE we remove `old` from
        # the pipeline.
        #
        # Without this, the encoder src pad stays internally linked to
        # the orphaned old audio_%u pad past `pipeline.remove(old)`. The
        # `_link_audio_encoder_to_splitmuxsink_locked` helper later in
        # rebuild relies on `encoder_src_pad.get_peer()` to detect a
        # stale linkage and unlink defensively — but that call returns
        # `None` once the peer's parent element has been removed from a
        # bin (despite the linkage still existing internally). Defensive
        # unlink is skipped, then `link(new_audio_pad)` returns
        # `PadLinkReturn.WAS_LINKED` and the rebuild raises. End result:
        # video chain never gets linked to new sink either, no buffers
        # reach splitmuxsink, no segment files written for game N+1.
        # Releasing the request pad after the unlink also avoids leaking
        # request pads on the orphaned old element.
        if self._audio_record_encoder is not None:
            encoder_src_pad = self._audio_record_encoder.get_static_pad("src")
            if encoder_src_pad is not None:
                peer = encoder_src_pad.get_peer()
                if peer is not None:
                    try:
                        encoder_src_pad.unlink(peer)
                        LOGGER.info(
                            "rebuild_splitmuxsink: unlinked encoder.src ↔ "
                            "old splitmuxsink audio request pad"
                        )
                    except Exception:
                        LOGGER.exception(
                            "rebuild_splitmuxsink: unlink encoder.src ↔ old "
                            "audio pad failed"
                        )
                    try:
                        old.release_request_pad(peer)
                    except Exception:
                        LOGGER.debug(
                            "rebuild_splitmuxsink: release_request_pad on old "
                            "raised",
                            exc_info=True,
                        )
        try:
            old.set_state(self._Gst.State.NULL)
        except Exception:
            LOGGER.debug(
                "rebuild_splitmuxsink: old set_state(NULL) raised",
                exc_info=True,
            )
        try:
            removed_ok = self._pipeline.remove(old)
            LOGGER.info(
                "rebuild_splitmuxsink: pipeline.remove(old) returned %s",
                removed_ok,
            )
        except Exception:
            LOGGER.exception(
                "rebuild_splitmuxsink: pipeline.remove(old) failed"
            )
        new_sink = self._build_splitmuxsink_element(branch_name)
        added_ok = self._pipeline.add(new_sink)
        LOGGER.info(
            "rebuild_splitmuxsink: pipeline.add(new) returned %s",
            added_ok,
        )
        # Update the splitmuxsink reference now so downstream helpers
        # (`_ensure_audio_record_branch_built_locked` ⇒
        # `_add_audio_record_branch_to_splitmuxsink`) operate on the
        # NEW sink, not the freshly-removed old one.
        self._splitmuxsink = new_sink
        # Phase 9.C: if audio was observed for the first time between
        # the previous game and this one, build the audio_record
        # branch now so this game's segments get audio. No-op when
        # the branch is already built (the second helper below
        # re-links it) or when audio still hasn't been seen.
        audio_chain_existed = self._audio_record_encoder is not None
        self._ensure_audio_record_branch_built_locked()
        # Phase 7.G: re-attach the existing audio_record chain BEFORE
        # the element is brought up. Order matters for matroskamux
        # caps negotiation (see comment in
        # `_add_audio_record_branch_to_splitmuxsink`). No-op when
        # `_audio_record_encoder` is None (audio never observed).
        #
        # Skipped when the chain was only just built above: that build
        # already requested `audio_%u` on `new_sink` and linked the
        # encoder. Requesting a second pad would leave the first one
        # empty, and splitmuxsink holds the video back until every
        # stream (including an empty audio one) has data. The first
        # Start of a session now reaches this path with no chain built.
        if audio_chain_existed:
            self._link_audio_encoder_to_splitmuxsink_locked(new_sink)
        link_ok = encoder.link(new_sink)
        LOGGER.info(
            "rebuild_splitmuxsink: encoder.link(new) returned %s element=%s",
            link_ok,
            encoder.get_name() if hasattr(encoder, "get_name") else "?",
        )
        if not link_ok:
            raise RuntimeError(
                "rebuild_splitmuxsink: failed to link encoder → new splitmuxsink"
            )
        # `sync_state_with_parent()` returns a `bool`. If False, the
        # new splitmuxsink failed to enter the parent's state and
        # would silently never call `format-location` — which is
        # exactly the symptom of "no MKV files for game 2+". Surface
        # the return value loudly.
        sync_ok = new_sink.sync_state_with_parent()
        if sync_ok:
            LOGGER.info(
                "splitmuxsink rebuilt for feed_id=%s "
                "(sync_state_with_parent returned True; "
                "fresh format-location callback ready)",
                self._recording_feed_id,
            )
        else:
            LOGGER.error(
                "rebuild_splitmuxsink: sync_state_with_parent returned %s for "
                "feed_id=%s — new splitmuxsink may be stuck in NULL/READY and "
                "will not write any segments. Inspect the bus log for the "
                "underlying error.",
                sync_ok,
                self._recording_feed_id,
            )
            record_health_event(
                severity=HealthSeverity.ERROR,
                category="recording_error",
                message=(
                    f"splitmuxsink rebuild failed to sync to parent state for "
                    f"feed_id={self._recording_feed_id}; game N+1 will record "
                    f"zero segments."
                ),
                feed_id=self._recording_feed_id,
            )

    def _on_splitmuxsink_format_location(
        self, _splitmuxsink: Any, fragment_id: int, first_sample: Any = None
    ) -> str:
        """Pick a per-segment filename and start tracking the new segment.

        Connected to `format-location-full`, which also passes the first
        buffer of the new file (`first_sample`).

        Uses our own `_recording_segment_counter` rather than splitmuxsink's
        `fragment_id` argument — splitmuxsink's counter increments during
        pipeline startup events (caps propagation, muxer reset, state
        changes) before any buffer is actually written, which would make
        the first real segment land as `segment_00003.mkv` or similar.
        Resetting our counter on each `enable_file_recording` call keeps
        filenames predictable: every new recording session starts at
        `segment_00000.mkv`.

        The first buffer's running time is where this segment starts and
        the previous one ends (docs/REPLAY_SEAM_GLITCH.md §7.4 step 1).
        No database work happens here, on the streaming thread: the
        previous segment is indexed once splitmuxsink reports its file
        closed (`_on_segment_file_closed`).

        If the callback fires without an active session (defensive — the
        upstream valve should be closed in that case), fall back to a temp
        path so the caller doesn't crash.
        """
        if self._recording_session_paths is None or self._recording_feed_id is None:
            fallback_dir = unrouted_segments_dir()
            fallback_dir.mkdir(parents=True, exist_ok=True)
            tmp = (
                fallback_dir
                / f"_unrouted_segment_{fragment_id:05d}.{self._segment_extension()}"
            ).resolve()
            LOGGER.warning(
                "splitmuxsink requested format-location without an active "
                "recording session; writing to %s",
                tmp,
            )
            return str(tmp)
        # Per-game folder layout: each Start press of "Start game
        # recording" gets its own subfolder under `recording/`. The
        # operator can copy a single game's footage off the system by
        # grabbing one folder. Falls back to the legacy flat layout
        # when no game_subdir was specified (tests, ad-hoc tooling).
        if self._recording_game_subdir:
            base_dir = (
                self._recording_session_paths.recording_dir
                / self._recording_game_subdir
                / self._recording_feed_id
            )
        else:
            feed_paths = self._recording_session_paths.get_feed_paths(
                self._recording_feed_id
            )
            base_dir = feed_paths.recording_dir
        base_dir.mkdir(parents=True, exist_ok=True)
        index = self._recording_segment_counter
        self._recording_segment_counter += 1
        path = base_dir / f"segment_{index:05d}.{self._segment_extension()}"
        LOGGER.info(
            "splitmuxsink opening segment index=%d (gst fragment_id=%d) "
            "feed_id=%s path=%s",
            index,
            fragment_id,
            self._recording_feed_id,
            path,
        )
        self._open_fragment_record(index, path, first_sample)
        return str(path)

    def _segment_bookkeeper_or_new(self) -> SegmentBookkeeper:
        """The segment bookkeeper (created on first use by `__new__` test stubs)."""
        keeper = getattr(self, "_segment_bookkeeper", None)
        if keeper is None:
            keeper = self._segment_bookkeeper = SegmentBookkeeper()
        return keeper

    def _open_fragment_record(self, index: int, path: Path, first_sample: Any) -> None:
        """Register the segment splitmuxsink just opened."""
        keeper = self._segment_bookkeeper_or_new()
        bounds = self._sample_running_time(first_sample)
        if bounds is None:
            # Only `format-location-full` passes the first buffer. Without
            # it neither this segment's start nor the previous one's end
            # is known, and indexing guessed bounds is what caused the
            # seam glitch, so neither is indexed.
            LOGGER.warning(
                "splitmuxsink opened %s without its first buffer; this segment "
                "and the previous one are not indexed",
                path,
            )
            keeper.drop_current()
            return
        start_running_time_ns, start_pts_ns = bounds
        assert self._recording_session_paths is not None
        assert self._recording_feed_id is not None
        record = FragmentRecord(
            session_id=self._recording_session_paths.session_id,
            feed_id=self._recording_feed_id,
            fragment_index=index,
            file_path=str(path),
            created_at=datetime.now(timezone.utc).isoformat(),
            start_running_time_ns=start_running_time_ns,
            start_pts_ns=start_pts_ns,
            running_time_to_monotonic_ns=self._running_time_to_monotonic_ns(),
        )
        finished = keeper.open_fragment(record)
        if finished is not None:
            # The previous file's close message was read before this
            # callback ran (rare); it is complete, so index it now.
            self._finalize_fragment(finished)

    def _sample_running_time(self, sample: Any) -> tuple[int, int] | None:
        """`(running_time_ns, pts_ns)` of a GstSample's buffer, or None."""
        Gst = getattr(self, "_Gst", None)
        if sample is None or Gst is None:
            return None
        try:
            buffer = sample.get_buffer()
            pts = buffer.pts if buffer is not None else Gst.CLOCK_TIME_NONE
            if pts == Gst.CLOCK_TIME_NONE:
                return None
            running_time = pts
            segment = sample.get_segment()
            if segment is not None:
                converted = segment.to_running_time(Gst.Format.TIME, pts)
                if converted != Gst.CLOCK_TIME_NONE:
                    running_time = converted
            return int(running_time), int(pts)
        except Exception:
            LOGGER.exception("could not read the first buffer's timestamp")
            return None

    def _running_time_to_monotonic_ns(self) -> int | None:
        """Constant that maps this pipeline's running time to `time.monotonic_ns()`.

        `running_time + base_time` is the pipeline clock's time when a
        buffer is due; adding the clock's offset to the monotonic clock
        gives a `time.monotonic_ns()` value, which `SessionClock` counts
        from. One constant per pipeline (base time), measured once by
        paired clock reads (accurate to ~1 us), so segment times carry no
        per-segment sampling error (docs/REPLAY_SEAM_GLITCH.md §7.4 step 1).

        Also step 0 of that section: logs which clock the pipeline runs on
        and warns if the mapping drifts (it can't with GStreamer's system
        clock, which is the same counter as `time.monotonic_ns()`).
        Returns None without a running pipeline.
        """
        Gst = self._Gst
        pipeline = getattr(self, "_pipeline", None)
        if Gst is None or pipeline is None:
            return None
        try:
            clock = pipeline.get_clock()
            base_time = pipeline.get_base_time()
        except Exception:
            return None
        if clock is None or base_time is None or base_time == Gst.CLOCK_TIME_NONE:
            return None
        key = (int(getattr(self, "_pipeline_generation", 0)), int(base_time))
        mapping = getattr(self, "_clock_mapping", None)
        if mapping is None or mapping[0] != key:
            offset_ns = _clock_to_monotonic_offset_ns(clock, samples=64)
            self._clock_mapping = (key, offset_ns)
            self._clock_drift_warned = False
            self._log_pipeline_clock(clock, offset_ns)
            return int(base_time) + offset_ns
        offset_ns = mapping[1]
        drift_ns = _clock_to_monotonic_offset_ns(clock, samples=8) - offset_ns
        if abs(drift_ns) > _clock_drift_tolerance_ns() and not getattr(
            self, "_clock_drift_warned", False
        ):
            self._clock_drift_warned = True
            LOGGER.warning(
                "feed %s: the pipeline clock moved %.3f ms against "
                "time.monotonic_ns since recording started; segment session "
                "times will drift (docs/REPLAY_SEAM_GLITCH.md §7.4 step 3)",
                self._recording_feed_id,
                drift_ns / 1e6,
            )
        return int(base_time) + offset_ns

    def _log_pipeline_clock(self, clock: Any, offset_ns: int) -> None:
        try:
            clock_type = clock.__gtype__.name
        except Exception:
            clock_type = type(clock).__name__
        LOGGER.info(
            "feed %s: pipeline clock %s, offset to time.monotonic_ns %+.4f ms",
            self._recording_feed_id,
            clock_type,
            offset_ns / 1e6,
        )
        if clock_type != "GstSystemClock":
            LOGGER.warning(
                "feed %s: pipeline runs on %s, not GstSystemClock; segment "
                "session times assume it keeps pace with time.monotonic_ns "
                "(docs/REPLAY_SEAM_GLITCH.md §7.4 step 3)",
                self._recording_feed_id,
                clock_type,
            )

    def _on_record_encoder_buffer_probe(self, _pad: Any, info: Any, _user: Any) -> Any:
        """Note each encoded buffer's running time for frame counting.

        Runs on the streaming thread once per encoded buffer, upstream of
        splitmuxsink, and also sees downstream events so it can keep the
        pad's segment for the PTS -> running time conversion. Only the
        buffer's timestamp is read. Frames are attributed to segments by
        timestamp when a segment finishes (`SegmentBookkeeper`), so when a
        buffer passes here relative to a file switch doesn't matter.

        One flag is also corrected, for the encoders in
        `ENCODERS_FLAGGING_DELTA_UNITS`: every MJPEG frame is a key frame,
        but `qsvjpegenc` marks them all delta units, and `splitmuxsink`
        then never starts a new file (nor does matroskamux write them as
        key-frame SimpleBlocks, which the replay frame index expects).
        Clearing it touches only the buffer's flags, no pixel data.
        """
        Gst = self._Gst
        if Gst is None:
            return 0
        probe_type = info.type
        if probe_type & Gst.PadProbeType.EVENT_DOWNSTREAM:
            event = info.get_event()
            if event is not None and event.type == Gst.EventType.SEGMENT:
                self._record_encoder_segment = event.parse_segment()
            return Gst.PadProbeReturn.OK
        buf = info.get_buffer()
        if (
            buf is not None
            and getattr(self, "_record_encoder_needs_keyframe_flag", False)
            and buf.has_flags(Gst.BufferFlags.DELTA_UNIT)
        ):
            buf.unset_flags(Gst.BufferFlags.DELTA_UNIT)
        if buf is None or buf.pts == Gst.CLOCK_TIME_NONE:
            return Gst.PadProbeReturn.OK
        running_time = buf.pts
        segment = getattr(self, "_record_encoder_segment", None)
        if segment is not None:
            converted = segment.to_running_time(Gst.Format.TIME, buf.pts)
            if converted != Gst.CLOCK_TIME_NONE:
                running_time = converted
        self._segment_bookkeeper_or_new().note_buffer(int(running_time))
        return Gst.PadProbeReturn.OK

    def _nominal_frame_duration_ns(self) -> int:
        return int(getattr(self, "_frame_duration_ns", 0) or 33_333_333)

    def _finalize_closed_fragments(self, *, include_current: bool) -> None:
        """Index the segments whose files are closed (splitmuxsink at NULL).

        `include_current` also finishes the open segment, which nothing
        rotated away from (Stop without a split, or a teardown).
        """
        keeper = self._segment_bookkeeper_or_new()
        finished = keeper.finish_closing()
        if include_current:
            last = keeper.finish_current(
                nominal_frame_duration_ns=self._nominal_frame_duration_ns()
            )
            if last is not None:
                finished.append(last)
        for fragment in finished:
            self._finalize_fragment(fragment)

    def _finalize_fragment(self, finished: FinishedFragment) -> None:
        """Write a finished segment to the DB + index and queue its validation.

        The file is closed by now (that is what makes it finished), so the
        validator can open it straight away.
        """
        record = finished.record
        file_path = Path(record.file_path)
        try:
            size_bytes = file_path.stat().st_size if file_path.exists() else 0
        except OSError:
            size_bytes = 0
        duration_ns = finished.duration_ns
        frame_count = finished.frame_count
        if frame_count <= 0:
            # No encoded buffer was attributed to it (should not happen).
            # Estimate from the duration so replay can still position in it.
            frame_count = max(1, round(duration_ns / self._nominal_frame_duration_ns()))
            LOGGER.warning(
                "segment %s: no buffers attributed; frame count estimated as %d",
                file_path.name,
                frame_count,
            )
        start_session_time_ns: int | None = None
        end_session_time_ns: int | None = None
        pts_to_session_offset_ns: int | None = None
        clock = self._session_clock
        if clock is not None and record.running_time_to_monotonic_ns is not None:
            to_session_ns = (
                record.running_time_to_monotonic_ns - clock.session_start_monotonic_ns
            )
            start_session_time_ns = record.start_running_time_ns + to_session_ns
            end_session_time_ns = finished.end_running_time_ns + to_session_ns
            pts_to_session_offset_ns = start_session_time_ns - record.start_pts_ns
        segment = Segment(
            session_id=record.session_id,
            feed_id=record.feed_id,
            fragment_index=record.fragment_index,
            file_path=str(file_path),
            codec=self._recording_codec,
            container=self._recording_container,
            start_pts_ns=record.start_pts_ns,
            end_pts_ns=record.start_pts_ns + duration_ns,
            duration_ns=duration_ns,
            frame_count_estimate=frame_count,
            size_bytes=size_bytes,
            state=SEGMENT_STATE_COMPLETE,
            created_at=record.created_at,
            finalized_at=datetime.now(timezone.utc).isoformat(),
            start_session_time_ns=start_session_time_ns,
            end_session_time_ns=end_session_time_ns,
            pts_to_session_offset_ns=pts_to_session_offset_ns,
            end_exclusive=True,
        )
        if self._metadata_db is not None:
            try:
                seg_id = self._metadata_db.insert_segment(segment)
                segment = replace(segment, segment_id=seg_id)
            except Exception as exc:
                LOGGER.exception(
                    "Failed to insert segment metadata for %s: %s",
                    file_path,
                    exc,
                )
        if self._segment_index is not None:
            self._segment_index.add(segment)
        LOGGER.info(
            "finalized segment %s: frames=%d bytes=%d duration_ms=%.3f",
            file_path.name,
            segment.frame_count_estimate,
            segment.size_bytes,
            segment.duration_ns / 1e6,
        )
        # Phase 10.E: queue the segment for background validation. If
        # the validator finds it corrupt, the worker quarantines the
        # file, marks the DB row, evicts from the index, and emits a
        # `segment_quarantined_runtime` health event. Validation runs
        # on a daemon thread so finalize itself stays cheap.
        session_paths = self._recording_session_paths
        if session_paths is not None and segment.feed_id:
            try:
                quarantine_dir = session_paths.get_feed_paths(segment.feed_id).quarantine_dir
                self._submit_segment_validation(
                    segment, quarantine_dir, self._metadata_db, self._segment_index
                )
            except Exception:
                LOGGER.exception(
                    "segment-validator submit failed for %s", file_path
                )

    def _on_segment_file_closed(self, location: str, running_time_ns: int | None = None) -> None:
        """Bus-thread handler for splitmuxsink's `splitmuxsink-fragment-closed`.

        Indexes the segment whose file just closed. Its end was already
        fixed by the next segment's first buffer; `running_time_ns` (the
        message's own value, equal to it) is only cross-checked.
        """
        finished = self._segment_bookkeeper_or_new().fragment_closed(
            location, running_time_ns
        )
        if finished is not None:
            self._finalize_fragment(finished)

    def _submit_segment_validation(
        self,
        segment: Segment,
        quarantine_dir: Path,
        metadata_db: Any,
        segment_index: Any,
    ) -> None:
        worker = getattr(self, "_segment_validator_worker", None)
        if worker is None:
            return
        try:
            worker.submit(
                segment,
                quarantine_dir=quarantine_dir,
                metadata_db=metadata_db,
                segment_index=segment_index,
            )
        except Exception:
            LOGGER.exception(
                "segment-validator submit failed for %s", segment.file_path
            )

    def _on_record_branch_buffer_probe(self, _pad: Any, _info: Any, _user: Any) -> Any:
        """Tick the recording-fps metric when the operator is actively recording."""
        Gst = self._Gst
        if Gst is None:
            return 0  # Gst.PadProbeReturn.OK
        if self._recording_running and self._feed_metrics is not None:
            self._feed_metrics.tick_recording()
        # Phase 7.E: piggyback the audio-missing grace check on the
        # video record probe. Cheap (a couple of None comparisons +
        # one subtraction in the common case).
        self._maybe_warn_audio_missing()
        return Gst.PadProbeReturn.OK

    def _on_audio_record_buffer_probe(
        self, _pad: Any, info: Any, _user: Any
    ) -> Any:
        """Phase 7.E: capture the moment the first audio record-branch
        buffer flowed past opusenc. Used by `_maybe_warn_audio_missing`
        to differentiate "audio chain wired and producing" from "audio
        chain wired but source has no audio".

        Also enforces the per-game data-quality contract by dropping
        audio buffers whose PTS predates the current game's start
        (`_audio_stale_pts_drop_floor_ns`). The disable-time flush in
        `_flush_audio_mux_branch_locked` is supposed to clear opusenc's
        pending state across Stop/Start, but observation on
        session_177 / session_178 shows ONE stranded opus packet
        reliably survives — its PTS is from somewhere in the prior
        game's encoding window, and on game N+1 it becomes seg 0's
        first audio sample, dragging the file's start_time tens of
        seconds before the first video frame. The floor is armed at
        every `enable_file_recording` and cleared by the probe itself
        once a fresh-PTS buffer passes, so steady-state recording is
        unaffected. See `r3_app_architecture.md` §6.2.2 and
        `GSTREAMER_INVARIANTS.md` §11.
        """
        Gst = self._Gst
        if Gst is None:
            return 0
        floor = self._audio_stale_pts_drop_floor_ns
        if floor is not None:
            buffer = None
            try:
                buffer = info.get_buffer()
            except Exception:
                pass
            pts = buffer.pts if buffer is not None else None
            if (
                pts is not None
                and pts != Gst.CLOCK_TIME_NONE
                and pts < floor
            ):
                LOGGER.info(
                    "dropping stranded audio buffer pts=%dns floor=%dns "
                    "feed_id=%s — opus packet from prior game's encoding "
                    "window survived disable-time flush",
                    pts, floor, self._recording_feed_id,
                )
                return Gst.PadProbeReturn.DROP
            # Fresh-PTS buffer (or unknown PTS — pass through rather than
            # gamble on dropping a buffer we can't classify). Disarm so
            # steady-state recording skips this branch entirely.
            self._audio_stale_pts_drop_floor_ns = None
        if self._audio_record_first_buffer_at_ns is None:
            self._audio_record_first_buffer_at_ns = time.monotonic_ns()
        return Gst.PadProbeReturn.OK

    AUDIO_MISSING_GRACE_SECONDS = 5.0

    def _maybe_warn_audio_missing(self) -> None:
        """Emit a `category=audio_missing` health event once when
        recording audio is configured but the source produced no audio
        within the grace window.

        Phase 9.C: this warning is informational — recording proceeds
        in video-only mode without any preview stall. Before 9.C, the
        same condition caused a recording-queue back-pressure freeze.
        The health event still fires so the operator can verify their
        feed is producing the audio they expected.

        Called from the video record-branch buffer probe so the check
        runs at video-buffer cadence — no separate timer thread.
        """
        if self._audio_missing_warned:
            return
        if not self._recording_audio_enabled:
            return
        if self._audio_present_observed:
            return
        if self._pipeline_started_monotonic_ns is None:
            return
        elapsed_ns = time.monotonic_ns() - self._pipeline_started_monotonic_ns
        if elapsed_ns < int(self.AUDIO_MISSING_GRACE_SECONDS * 1_000_000_000):
            return
        self._audio_missing_warned = True
        feed_id = self._source.get_feed_id() if self._source is not None else None
        record_health_event(
            severity=HealthSeverity.WARNING,
            category="audio_missing",
            message=(
                f"no audio buffer arrived from feed within "
                f"{self.AUDIO_MISSING_GRACE_SECONDS:.0f}s; recording in "
                f"video-only mode (Phase 9.C). If you expected audio, "
                f"check the NDI sender's audio configuration."
            ),
            feed_id=feed_id,
            metadata={
                "grace_seconds": self.AUDIO_MISSING_GRACE_SECONDS,
                "elapsed_ns": elapsed_ns,
            },
        )

    def _build_audio_path_locked(self) -> None:
        assert self._pipeline is not None
        Gst = self._Gst
        assert Gst is not None

        audio_format = self._source.get_audio_format()
        if not self._audio_enabled or not self._source.supports_embedded_audio() or audio_format is None:
            self._audio_format = None
            self._audio_appsrc = None
            return

        self._audio_format = audio_format
        tee = self._make_element("tee", "audio_tee")
        self._pipeline.add(tee)

        if self._source.pipeline_mode == PipelineMode.NATIVE:
            audio_src = self._native_audio_src_pad
            audio_tee_sink = tee.get_static_pad("sink")
            if (
                audio_src is None
                or audio_tee_sink is None
                or audio_src.link(audio_tee_sink) != Gst.PadLinkReturn.OK
            ):
                raise RuntimeError(
                    "Failed to link the native audio src pad into the audio tee."
                )
            self._audio_appsrc = None
        else:
            appsrc = self._make_element("appsrc", "audio_appsrc")
            convert = self._make_element("audioconvert", "audio_convert")
            resample = self._make_element("audioresample", "audio_resample")

            appsrc.set_property("is-live", True)
            appsrc.set_property("format", Gst.Format.TIME)
            appsrc.set_property("block", True)
            appsrc.set_property("do-timestamp", False)
            appsrc.set_property(
                "caps",
                Gst.Caps.from_string(
                    "audio/x-raw,"
                    f"format={audio_format.sample_format},"
                    f"rate={audio_format.sample_rate},"
                    f"channels={audio_format.channels},"
                    "layout=interleaved"
                ),
            )

            self._pipeline.add(appsrc)
            self._pipeline.add(convert)
            self._pipeline.add(resample)
            if not appsrc.link(convert) or not convert.link(resample) or not resample.link(tee):
                raise RuntimeError("Failed to link the GStreamer audio source path.")
            self._audio_appsrc = appsrc

        self._add_live_audio_branch()
        # Phase 9.C: always drain the record-side of the tee via a
        # no-op appsink so the tee never back-pressures, regardless
        # of whether the audio_record branch into splitmuxsink ends
        # up being built. The audio_record branch is built lazily
        # (`_ensure_audio_record_branch_built_locked`) only when an
        # audio buffer is actually observed flowing through the tee.
        # If the source has no audio, the branch is never built and
        # splitmuxsink stays video-only — no stall, no freeze.
        self._add_audio_appsink_branch("record", self._on_record_audio_sample)
        # Phase 9.C: presence detector. Probe the tee's sink pad
        # (the input from the source) so we see audio buffers as
        # soon as the source emits any.
        self._install_audio_presence_probe_locked(tee)

    def _add_live_audio_branch(self) -> None:
        assert self._pipeline is not None
        Gst = self._Gst
        assert Gst is not None

        queue = self._make_element("queue", "audio_preview_queue")
        valve = self._make_element("valve", "audio_preview_valve")
        convert = self._make_element("audioconvert", "audio_preview_convert")
        resample = self._make_element("audioresample", "audio_preview_resample")
        sink, _sink_name = self._make_audio_sink("audio_preview_sink")

        valve.set_property("drop", True)
        self._set_property_if_supported(sink, "sync", False)
        # async=False: don't gate the parent pipeline's PAUSED→PLAYING
        # transition on this audio sink prerolling. With NDI sources that
        # have no audio (e.g. Screen Capture), the audio chain has no
        # upstream data and would otherwise hold the pipeline in PAUSED
        # forever.
        self._set_property_if_supported(sink, "async", False)

        self._pipeline.add(queue)
        self._pipeline.add(valve)
        self._pipeline.add(convert)
        self._pipeline.add(resample)
        self._pipeline.add(sink)
        if not queue.link(valve) or not valve.link(convert) or not convert.link(resample) or not resample.link(sink):
            raise RuntimeError("Failed to link the live audio branch.")

        tee_src_pad = self._request_audio_tee_pad()
        queue_sink_pad = queue.get_static_pad("sink")
        if tee_src_pad.link(queue_sink_pad) != Gst.PadLinkReturn.OK:
            raise RuntimeError("Failed to link audio tee output to the live audio branch.")

        for element in (queue, valve, convert, resample, sink):
            element.sync_state_with_parent()
        self._audio_branch_valves["preview"] = valve

    def _add_audio_record_branch_to_splitmuxsink(self) -> None:
        """Wire audio into the same splitmuxsink the video record branch uses (slice 4.F).

        Element shape::

            audio_tee → queue → valve → audioconvert → audioresample
                      → opusenc → splitmuxsink.audio_%u

        Implementation notes:

        - **Pad request order matters.** We request the `audio_%u` pad
          on `splitmuxsink` *before* linking the encoder so the
          internal muxer (`matroskamux`) sees the audio pad during caps
          negotiation. Requesting it after the muxer has already
          committed to a video-only configuration is what most likely
          caused the 4.A.bis freeze.
        - **opusenc** is in `gst-plugins-base` (universally available
          on UCRT64). Bitrate comes from `audio_bitrate` (matches the
          live-audio chain).
        - The valve starts closed (`drop=True`) and is opened in
          lockstep with the video valve by `enable_file_recording` /
          `disable_file_recording`. That keeps audio and video segment
          boundaries aligned.
        """
        assert self._pipeline is not None
        assert self._splitmuxsink is not None
        Gst = self._Gst
        assert Gst is not None

        # Element names use the `audio_record_mux_` prefix to avoid
        # colliding with the drain appsink branch built unconditionally at
        # pipeline-init by `_add_audio_appsink_branch("record", ...)`. The
        # drain owns `audio_record_queue` / `audio_record_valve` /
        # `audio_record_sink`. Reusing those names here would cause
        # `pipeline.add(...)` to silently fail (GStreamer rejects duplicate
        # element names in a bin), leaving the new elements orphaned and
        # the link chain broken — which is exactly what Phase 9.C
        # accidentally introduced. The `_mux_` infix marks "this is the
        # branch that goes INTO splitmuxsink", to distinguish it from the
        # drain.
        queue = self._make_element("queue", "audio_record_mux_queue")
        valve = self._make_element("valve", "audio_record_mux_valve")
        convert = self._make_element("audioconvert", "audio_record_mux_convert")
        resample = self._make_element("audioresample", "audio_record_mux_resample")
        encoder = self._make_element("opusenc", "audio_record_mux_opusenc")

        valve.set_property("drop", True)
        encoder.set_property("bitrate", self._audio_bitrate)
        # One `ndisrc` thread delivers a camera's audio and video, and
        # `splitmuxsink` holds audio until the video for that time arrives.
        # If this queue fills while video is late, that thread blocks here and
        # the video never comes: a deadlock only a rebuild breaks. So it must
        # hold more audio than video can be late by; the default 1 s did not
        # (docs/GSTREAMER_INVARIANTS.md section 14).
        queue.set_property("max-size-buffers", 0)
        queue.set_property("max-size-bytes", 0)
        queue.set_property("max-size-time", AUDIO_RECORD_QUEUE_SECONDS * Gst.SECOND)

        for element in (queue, valve, convert, resample, encoder):
            self._pipeline.add(element)

        if not (
            queue.link(valve)
            and valve.link(convert)
            and convert.link(resample)
            and resample.link(encoder)
        ):
            raise RuntimeError("Failed to link the audio_record branch head.")

        encoder_src_pad = encoder.get_static_pad("src")
        if encoder_src_pad is None:
            raise RuntimeError("opusenc src pad missing")
        # Phase 7.E: detect "audio chain is wired but source produced
        # no audio" by capturing the timestamp of the first buffer
        # leaving opusenc. The grace check in
        # `_on_record_branch_buffer_probe` reads this field. Probe is
        # installed once, here, on the encoder's permanent src pad
        # (NOT on the splitmuxsink request pad which gets reassigned
        # when splitmuxsink is rebuilt for a new game).
        encoder_src_pad.add_probe(
            Gst.PadProbeType.BUFFER,
            self._on_audio_record_buffer_probe,
            None,
        )
        # Phase 7.G: store encoder reference + perform the
        # encoder→splitmuxsink link via the shared helper. The helper
        # is also called from `_rebuild_splitmuxsink_locked` so the
        # audio chain gets re-attached to each fresh splitmuxsink.
        #
        # If the link helper raises, clear the stored encoder reference
        # so the next call to `_ensure_audio_record_branch_built_locked`
        # treats the chain as "not built" rather than "built but with
        # an orphaned encoder we can no longer link." Without this
        # cleanup, a partial-build leaves `_audio_record_encoder`
        # pointing at an orphan element, and every subsequent rebuild
        # raises `WRONG_HIERARCHY` from the link helper.
        self._audio_record_encoder = encoder
        # Phase 11.B follow-up: if the encoder→splitmuxsink link fails
        # (qtmux refuses late audio_%u after stream-start), the audio
        # chain elements (queue/valve/convert/resample/encoder) are
        # already in the pipeline. They MUST be removed here, or the
        # next rebuild's `pipeline.add(audio_record_mux_*)` call hits
        # "Name 'audio_record_mux_queue' is not unique in bin" and the
        # new elements are silently dropped → cascading WRONG_HIERARCHY
        # on the next link attempt → game 2 freeze.
        try:
            self._link_audio_encoder_to_splitmuxsink_locked(self._splitmuxsink)
        except Exception:
            self._audio_record_encoder = None
            self._discard_audio_record_chain_elements(
                queue, valve, convert, resample, encoder
            )
            raise

        tee_src_pad = self._request_audio_tee_pad()
        queue_sink_pad = queue.get_static_pad("sink")
        if tee_src_pad.link(queue_sink_pad) != Gst.PadLinkReturn.OK:
            self._audio_record_encoder = None
            self._discard_audio_record_chain_elements(
                queue, valve, convert, resample, encoder
            )
            raise RuntimeError(
                "Failed to link audio tee output to the audio_record branch."
            )

        for element in (queue, valve, convert, resample, encoder):
            element.sync_state_with_parent()
        self._audio_branch_valves["record"] = valve
        LOGGER.info(
            "Audio record branch wired into splitmuxsink at %d bps (opus).",
            self._audio_bitrate,
        )

    def _discard_audio_record_chain_elements(self, *elements: Any) -> None:
        """Phase 11.B follow-up: best-effort cleanup of partially-built
        audio_record chain elements when the splitmuxsink link fails.

        Called from the `_add_audio_record_branch_to_splitmuxsink`
        exception handlers. Sets each element to NULL and removes it
        from the pipeline so the next rebuild attempt doesn't trip
        over name collisions ('Name X is not unique in bin'). Any
        per-element exception is logged and swallowed — we're already
        on the error path and the goal is to leave the pipeline in a
        salvageable state for the next game.

        Also latches `_audio_record_permanently_disabled = True` so
        subsequent rebuilds skip the audio chain build entirely. The
        most likely failure cause (qtmux refusing late audio_%u request
        pads) recovers on the rebuild path's fresh qtmux — but enabling
        audio + video on qtmux mid-session has shown to overwhelm the
        ProRes encoder + interleaving timing, causing NDI to disconnect.
        Better to record video-only consistently than to flicker between
        broken audio attempts and source disconnects.
        """
        self._audio_record_permanently_disabled = True
        LOGGER.warning(
            "audio_record chain disabled for the rest of this process "
            "(latched after first failure). subsequent games will "
            "record video-only."
        )
        if self._pipeline is None or self._Gst is None:
            return
        for element in elements:
            if element is None:
                continue
            try:
                element.set_state(self._Gst.State.NULL)
            except Exception:
                LOGGER.debug(
                    "discard_audio_record_chain: set_state(NULL) raised "
                    "for %r",
                    element,
                    exc_info=True,
                )
            try:
                self._pipeline.remove(element)
            except Exception:
                LOGGER.debug(
                    "discard_audio_record_chain: pipeline.remove raised "
                    "for %r",
                    element,
                    exc_info=True,
                )

    def _install_audio_presence_probe_locked(self, tee: Any) -> None:
        """Phase 9.C: detect the first audio buffer that flows through
        the tee from the source.

        `_audio_present_observed` becomes the source of truth for the
        Phase 9.C "should we build the audio_record branch?" decision.
        Probe is on the tee's sink pad so we see audio independent of
        whether the audio_record branch has been built yet.
        """
        Gst = self._Gst
        if Gst is None:
            return
        sink_pad = tee.get_static_pad("sink")
        if sink_pad is None:
            LOGGER.warning(
                "audio tee has no sink pad — audio-presence detection disabled"
            )
            return
        sink_pad.add_probe(
            Gst.PadProbeType.BUFFER,
            self._on_audio_presence_probe,
            None,
        )

    def _on_audio_presence_probe(
        self, _pad: Any, _info: Any, _user: Any
    ) -> Any:
        """Set the sticky `_audio_present_observed` flag on first buffer."""
        Gst = self._Gst
        if Gst is None:
            return 0
        if not self._audio_present_observed:
            self._audio_present_observed = True
            LOGGER.info(
                "audio detected on tee for feed_id=%s; audio_record branch "
                "will be wired into splitmuxsink at next Start / rebuild",
                self._source.get_feed_id() if self._source is not None else "?",
            )
        return Gst.PadProbeReturn.OK

    def _ensure_audio_record_branch_built_locked(self) -> None:
        """Phase 9.C: build the audio_record branch on demand.

        No-op if any of:
        - `[recording] audio_enabled = false` in TOML (manual override
          for operators who want video-only by policy).
        - The audio infrastructure wasn't built (source has no audio
          capability — `_audio_format` is None).
        - The audio_record branch is already built (encoder exists).
        - No audio buffer has been observed on the tee yet.

        Called at "Start game recording" (initial wiring) and at
        `_rebuild_splitmuxsink_locked` (Stop/Start cycle) so a source
        that gains audio between games picks it up on the next game.
        """
        if not self._recording_audio_enabled:
            return
        if self._audio_record_permanently_disabled:
            return
        if self._audio_format is None:
            return
        if self._audio_record_encoder is not None:
            return
        if not self._audio_present_observed:
            return
        if self._splitmuxsink is None:
            return
        try:
            self._add_audio_record_branch_to_splitmuxsink()
        except Exception:
            LOGGER.exception(
                "Phase 9.C: late-build of audio_record branch failed; "
                "this game will record video-only"
            )

    def _arm_audio_stale_pts_drop_locked(self) -> None:
        """Set the stale-PTS drop floor for the audio record probe.

        Called from `enable_file_recording` on every Start press. The
        floor is the current pipeline running-time minus a 1-second
        tolerance — any audio buffer whose PTS is older than that is
        treated as a stranded packet from a prior game and dropped by
        `_on_audio_record_buffer_probe`. The 1-second tolerance covers
        normal sub-frame priming offsets and small clock-skew without
        accidentally dropping legitimate first-game audio (which
        arrives within a few hundred ms of the running clock).

        No-op when the audio mux chain isn't built (video-only feed
        or `[recording] audio_enabled = false`) — there's no probe
        installed to read the floor.
        """
        if (
            self._audio_record_encoder is None
            or self._pipeline is None
            or self._Gst is None
        ):
            return
        Gst = self._Gst
        clock = self._pipeline.get_clock()
        if clock is None:
            return
        try:
            now = clock.get_time()
            base_time = self._pipeline.get_base_time()
        except Exception:
            return
        if now == Gst.CLOCK_TIME_NONE or base_time == Gst.CLOCK_TIME_NONE:
            return
        running_time_ns = int(now) - int(base_time)
        if running_time_ns <= 0:
            # Game 1 on a fresh pipeline: no prior state could exist.
            # Don't bother arming.
            return
        tolerance_ns = 1_000_000_000  # 1 s
        floor = max(0, running_time_ns - tolerance_ns)
        self._audio_stale_pts_drop_floor_ns = floor
        LOGGER.info(
            "armed stale-PTS audio drop, floor=%dns running_time=%dns "
            "feed_id=%s",
            floor, running_time_ns, self._recording_feed_id,
        )

    def _flush_audio_mux_branch_locked(self) -> None:
        """Drop any pending buffers and encoder window state in the
        audio_record_mux chain.

        Called from `disable_file_recording` after the audio valve
        closes, so the next game starts with a clean chain. Events are
        sent on the head queue's SINK pad — they propagate downstream
        through valve / audioconvert / audioresample / opusenc, dropping
        pending data at every stage. Flush events pass through valves
        regardless of `drop` setting, so this works even though the
        valve was just closed.

        No-op when:
        - The audio mux chain was never built (video-only source, or
          `[recording] audio_enabled = false`).
        - The pipeline isn't constructed yet (defensive — shouldn't
          happen at disable time).
        """
        if (
            self._audio_record_encoder is None
            or self._pipeline is None
            or self._Gst is None
        ):
            return
        Gst = self._Gst
        head_queue = self._pipeline.get_by_name("audio_record_mux_queue")
        if head_queue is None:
            LOGGER.warning(
                "flush_audio_mux: audio_record_mux_queue not found; "
                "stale opus packets may carry into the next game"
            )
            return
        sink_pad = head_queue.get_static_pad("sink")
        if sink_pad is None:
            return
        try:
            sink_pad.send_event(Gst.Event.new_flush_start())
            # `reset_time=False` keeps the running clock; we don't want
            # the pipeline's running-time to reset just because we
            # flushed an internal branch.
            sink_pad.send_event(Gst.Event.new_flush_stop(False))
            LOGGER.info(
                "audio_record_mux chain flushed for feed_id=%s",
                self._recording_feed_id,
            )
        except Exception:
            LOGGER.exception(
                "audio_record_mux flush raised for feed_id=%s",
                self._recording_feed_id,
            )

    def _link_audio_encoder_to_splitmuxsink_locked(
        self, splitmuxsink: Any
    ) -> None:
        """Phase 7.G: request `audio_%u` on `splitmuxsink` and link the
        existing audio_record opusenc to it.

        Called twice in a recording's lifetime: once during initial
        audio-chain construction (`_add_audio_record_branch_to_splitmuxsink`),
        and again on every Stop/Start cycle from `_rebuild_splitmuxsink_locked`.
        Without the second call, games after the first record video-only
        because the rebuilt splitmuxsink has no `audio_%u` pad and the
        encoder's src pad is dangling.

        No-op when `_audio_record_encoder` is None — that's the
        `recording_audio_enabled=False` / video-only-source path.
        """
        encoder = self._audio_record_encoder
        if encoder is None or self._Gst is None:
            return
        Gst = self._Gst
        # Pad request order matches the initial wiring: `audio_%u`
        # FIRST, link encoder.src AFTER. Reversing order is what
        # caused the 4.A.bis freeze referenced in the original
        # comments above.
        audio_sink_pad = splitmuxsink.request_pad_simple("audio_%u")
        if audio_sink_pad is None:
            audio_sink_pad = splitmuxsink.get_request_pad("audio_%u")
        if audio_sink_pad is None:
            raise RuntimeError(
                "splitmuxsink does not expose an audio_%u request pad on rebuild."
            )
        encoder_src_pad = encoder.get_static_pad("src")
        if encoder_src_pad is None:
            raise RuntimeError("opusenc src pad missing on audio re-link")
        # Defensive: if encoder.src is already peer-linked (to the old
        # splitmuxsink that's about to be removed), unlink first.
        # GStreamer would otherwise raise on the new link attempt.
        peer = encoder_src_pad.get_peer()
        if peer is not None:
            encoder_src_pad.unlink(peer)
        link_result = encoder_src_pad.link(audio_sink_pad)
        if link_result != Gst.PadLinkReturn.OK:
            raise RuntimeError(
                f"Failed to link opusenc.src to splitmuxsink.audio_%u "
                f"(PadLinkReturn={link_result!r}, e.g. WAS_LINKED means "
                f"the encoder src pad is still peer-linked to a stale "
                f"old splitmuxsink audio pad — see "
                f"_rebuild_splitmuxsink_locked for the explicit-unlink fix)."
            )

    def _add_audio_appsink_branch(self, branch_name: str, sample_handler: Callable[[Any], Any]) -> None:
        assert self._pipeline is not None
        Gst = self._Gst
        assert Gst is not None

        queue = self._make_element("queue", f"audio_{branch_name}_queue")
        valve = self._make_element("valve", f"audio_{branch_name}_valve")
        sink = self._make_element("appsink", f"audio_{branch_name}_sink")

        valve.set_property("drop", True)
        sink.set_property("emit-signals", True)
        sink.set_property("sync", False)
        sink.set_property("async", False)
        sink.set_property("max-buffers", 32)
        sink.connect("new-sample", sample_handler)

        self._pipeline.add(queue)
        self._pipeline.add(valve)
        self._pipeline.add(sink)
        if not queue.link(valve) or not valve.link(sink):
            raise RuntimeError(f"Failed to link the {branch_name} audio branch.")

        tee_src_pad = self._request_audio_tee_pad()
        queue_sink_pad = queue.get_static_pad("sink")
        if tee_src_pad.link(queue_sink_pad) != Gst.PadLinkReturn.OK:
            raise RuntimeError(f"Failed to link audio tee output to the {branch_name} branch.")

        queue.sync_state_with_parent()
        valve.sync_state_with_parent()
        sink.sync_state_with_parent()
        self._audio_branch_valves[branch_name] = valve

    def _request_tee_pad(self) -> Any:
        assert self._pipeline is not None
        tee = self._pipeline.get_by_name("source_tee")
        assert tee is not None

        request_pad = tee.request_pad_simple("src_%u")
        if request_pad is None:
            request_pad = tee.get_request_pad("src_%u")
        if request_pad is None:
            raise RuntimeError("Failed to request a tee source pad.")

        self._tee_request_pads.append(request_pad)
        return request_pad

    def _request_audio_tee_pad(self) -> Any:
        assert self._pipeline is not None
        tee = self._pipeline.get_by_name("audio_tee")
        assert tee is not None

        request_pad = tee.request_pad_simple("src_%u")
        if request_pad is None:
            request_pad = tee.get_request_pad("src_%u")
        if request_pad is None:
            raise RuntimeError("Failed to request an audio tee source pad.")

        self._audio_tee_request_pads.append(request_pad)
        return request_pad

    def _make_element(self, factory_name: str, element_name: str) -> Any:
        Gst = self._Gst
        assert Gst is not None

        element = Gst.ElementFactory.make(factory_name, element_name)
        if element is None:
            raise RuntimeError(f"Failed to create GStreamer element '{factory_name}'.")
        return element

    def _make_video_sink(self, element_name: str) -> tuple[Any, str]:
        Gst = self._Gst
        assert Gst is not None

        for factory_name in ("d3d11videosink", "glimagesink", "d3dvideosink"):
            if Gst.ElementFactory.find(factory_name) is None:
                continue
            sink = Gst.ElementFactory.make(factory_name, element_name)
            if sink is not None:
                LOGGER.info("Selected video sink %s for %s", factory_name, element_name)
                return sink, factory_name

        raise RuntimeError(
            "Failed to create an embedded preview video sink. "
            "Tried d3d11videosink, glimagesink, and d3dvideosink."
        )

    def _make_audio_sink(self, element_name: str) -> tuple[Any, str]:
        Gst = self._Gst
        assert Gst is not None

        for factory_name in ("wasapisink", "directsoundsink", "autoaudiosink", "fakesink"):
            if Gst.ElementFactory.find(factory_name) is None:
                continue
            sink = Gst.ElementFactory.make(factory_name, element_name)
            if sink is not None:
                LOGGER.info("Selected audio sink %s for %s", factory_name, element_name)
                return sink, factory_name

        raise RuntimeError(
            "Failed to create an audio sink. Tried wasapisink, directsoundsink, autoaudiosink, and fakesink."
        )

    def _set_property_if_supported(self, element: Any, property_name: str, value: Any) -> None:
        try:
            element.set_property(property_name, value)
        except Exception:
            pass

    def _start_pipeline_threads(self) -> None:
        with self._pipeline_lock:
            if self._frame_feed_thread is not None and self._frame_feed_thread.is_alive():
                return

            self._stop_event.clear()

            # Native sources stream frames directly through GStreamer; the
            # appsrc feed loop is only needed for python_push sources.
            if self._source.pipeline_mode == PipelineMode.PYTHON_PUSH:
                self._frame_feed_thread = threading.Thread(
                    target=self._feed_appsrc_loop,
                    name="gst-appsrc-feed",
                    daemon=True,
                )
                self._frame_feed_thread.start()

                if self._audio_appsrc is not None and self._audio_feed_thread is None:
                    self._audio_feed_thread = threading.Thread(
                        target=self._feed_audio_appsrc_loop,
                        name="gst-audio-appsrc-feed",
                        daemon=True,
                    )
                    self._audio_feed_thread.start()

            self._bus_thread = threading.Thread(
                target=self._monitor_bus_loop,
                name="gst-bus-watch",
                daemon=True,
            )
            self._bus_thread.start()

    def _feed_appsrc_loop(self) -> None:
        Gst = self._Gst
        assert Gst is not None

        while not self._stop_event.is_set():
            frame = self._source.read_frame()
            if frame is None:
                continue

            if self._feed_metrics is not None:
                # Each iteration of this loop is one frame round-tripping
                # through Python — count it for the §3.A diagnostics readout.
                self._feed_metrics.tick_python_frame()

            if self._appsrc is None:
                break

            frame_overlay = FrameOverlayInfo.from_media_frame(frame, feed_id=frame.feed_id)
            # Burn immutable frame metadata once before tee fan-out so live preview,
            # rolling replay storage, and recorded output stay visually consistent.
            frame_array = np.ascontiguousarray(render_frame_overlay(frame.image_bgr, frame_overlay))
            gst_buffer = Gst.Buffer.new_allocate(None, frame_array.nbytes, None)
            gst_buffer.fill(0, frame_array.tobytes())
            gst_buffer.offset = frame.frame_id
            if self._stream_start_timestamp is None:
                self._stream_start_timestamp = frame.timestamp
            running_timestamp = max(0.0, frame.timestamp - self._stream_start_timestamp)
            gst_buffer.pts = int(running_timestamp * Gst.SECOND)
            gst_buffer.dts = gst_buffer.pts
            gst_buffer.duration = self._frame_duration_ns

            with self._metadata_lock:
                self._frame_metadata[frame.frame_id] = _FrameMetadata(
                    frame_overlay=frame_overlay,
                )
                while len(self._frame_metadata) > 4096:
                    self._frame_metadata.popitem(last=False)

            flow_return = self._appsrc.emit("push-buffer", gst_buffer)
            if flow_return != Gst.FlowReturn.OK and not self._stop_event.is_set():
                self._preview_output.show_placeholder_message(
                    f"GStreamer source push failed: {flow_return}"
                )
                break

    def _feed_audio_appsrc_loop(self) -> None:
        Gst = self._Gst
        assert Gst is not None

        while not self._stop_event.is_set():
            if self._audio_appsrc is None:
                break
            chunk = self._source.read_audio_chunk()
            if chunk is None:
                time.sleep(0.005)
                continue

            gst_buffer = Gst.Buffer.new_allocate(None, len(chunk.data), None)
            gst_buffer.fill(0, chunk.data)
            if self._audio_stream_start_timestamp is None:
                self._audio_stream_start_timestamp = chunk.timestamp
            running_timestamp = max(0.0, chunk.timestamp - self._audio_stream_start_timestamp)
            gst_buffer.pts = int(running_timestamp * Gst.SECOND)
            gst_buffer.dts = gst_buffer.pts
            gst_buffer.duration = int(chunk.duration_seconds * Gst.SECOND)

            flow_return = self._audio_appsrc.emit("push-buffer", gst_buffer)
            if flow_return != Gst.FlowReturn.OK and not self._stop_event.is_set():
                LOGGER.warning("GStreamer audio source push failed: %s", flow_return)
                break

    def _monitor_bus_loop(self) -> None:
        Gst = self._Gst
        assert Gst is not None

        interesting_messages = (
            Gst.MessageType.ERROR
            | Gst.MessageType.WARNING
            | Gst.MessageType.INFO
            | Gst.MessageType.EOS
            | Gst.MessageType.QOS
            # `splitmuxsink-fragment-closed` makes a segment final: it is
            # indexed and validated then.
            | Gst.MessageType.ELEMENT
        )
        while not self._stop_event.is_set():
            if self._poll_bus_for_messages(
                self._bus,
                interesting_messages,
                int(Gst.SECOND / 20),
                pipeline_role="live",
                fatal=True,
            ):
                break

    def _poll_bus_for_messages(
        self,
        bus: Any,
        interesting_messages: Any,
        timeout_ns: int,
        *,
        pipeline_role: str,
        fatal: bool,
    ) -> bool:
        if bus is None:
            return False

        message = bus.timed_pop_filtered(timeout_ns, interesting_messages)
        if message is None:
            return False

        Gst = self._Gst
        feed_id = self._source.get_feed_id()
        mtype = message.type

        if mtype == Gst.MessageType.ERROR:
            error, debug = message.parse_error()
            summary = str(error)
            details = debug or ""
            log_bus_message(
                feed_id=feed_id,
                pipeline_role=pipeline_role,
                type_name="ERROR",
                summary=summary,
                details=details,
            )
            # Phase 10.C: classify ENOSPC (filesink ran out of disk)
            # separately from a generic source loss. Disk full is a
            # recording-state condition, not a source-state condition,
            # and the operator response is different (free space and
            # restart, not "the camera is broken").
            is_enospc = _is_enospc_error(error, details, Gst)
            if is_enospc:
                if not default_health_log().has_open_event(
                    category="disk_full_during_record", feed_id=feed_id
                ):
                    default_health_log().record(
                        severity=HealthSeverity.ERROR,
                        category="disk_full_during_record",
                        message=(
                            f"feed={feed_id}: ENOSPC while writing recording — "
                            f"{summary}"
                        ),
                        feed_id=feed_id,
                        metadata={"summary": summary, "details": details},
                    )
                if (
                    self._recording_state is not None
                    and self._recording_state.state
                    in {RecordingState.RECORDING, RecordingState.STARTING_RECORDING}
                ):
                    self._recording_state.transition_to(
                        RecordingState.RECORDING_ERROR
                    )
            elif (
                pipeline_role == "live"
                and self._record_branch_encoder_selection is not None
                and not self._record_branch_encoder_selection.is_software_fallback
                and not self._force_software_encoder
                and _is_negotiation_error(error, details, Gst)
            ):
                # Phase 11.A: encoder-side caps negotiation failure.
                # The source is healthy; only the encoder needs
                # replacement. Flip the sticky software flag, fire the
                # fallback handler (which schedules the rebuild on a
                # fresh thread — see FeedRuntime), and skip the
                # DISCONNECTED transition so the ReconnectSupervisor
                # doesn't enter its source-side backoff.
                failed_selection = self._record_branch_encoder_selection
                record_health_event(
                    severity=HealthSeverity.WARNING,
                    category="hwaccel_negotiation_failed",
                    message=(
                        f"feed={feed_id}: {failed_selection.element_name} "
                        f"failed caps negotiation — falling back to software "
                        f"encoder. {summary}"
                    ),
                    feed_id=feed_id,
                    metadata={
                        "failed_element": failed_selection.element_name,
                        "requested_hwaccel": failed_selection.requested_hwaccel,
                        "summary": summary,
                        "details": details,
                    },
                )
                self.force_software_encoder()
                if self._encoder_fallback_handler is not None:
                    try:
                        self._encoder_fallback_handler()
                    except Exception:
                        LOGGER.exception(
                            "encoder fallback handler raised for feed=%s",
                            feed_id,
                        )
                else:
                    LOGGER.warning(
                        "encoder negotiation failed for feed=%s but no "
                        "fallback handler is registered — "
                        "_force_software_encoder is set, but a manual "
                        "rebuild is required",
                        feed_id,
                    )
            elif self._feed_state is not None and pipeline_role == "live":
                # ERROR on the live ingest pipeline means we lost the source.
                self._feed_state.transition_to(FeedState.DISCONNECTED)
            if fatal:
                placeholder = details or summary
                self._preview_output.show_placeholder_message(f"GStreamer error: {placeholder}")
                self._stop_event.set()
                return True
            return False

        if mtype == Gst.MessageType.QOS:
            # QOS messages indicate dropped buffers somewhere downstream.
            # Count them on the feed metrics; sustained drops drive the state
            # machine to DEGRADED via the telemetry hub's evaluation path.
            if self._feed_metrics is not None and pipeline_role == "live":
                self._feed_metrics.tick_dropped()
            log_bus_message(
                feed_id=feed_id,
                pipeline_role=pipeline_role,
                type_name="QOS",
            )
            return False

        if mtype == Gst.MessageType.WARNING:
            warn, debug = message.parse_warning()
            log_bus_message(
                feed_id=feed_id,
                pipeline_role=pipeline_role,
                type_name="WARNING",
                summary=str(warn),
                details=debug or "",
            )
            return False

        if mtype == Gst.MessageType.INFO:
            info, debug = message.parse_info()
            log_bus_message(
                feed_id=feed_id,
                pipeline_role=pipeline_role,
                type_name="INFO",
                summary=str(info),
                details=debug or "",
            )
            return False

        if mtype == Gst.MessageType.EOS:
            log_bus_message(
                feed_id=feed_id,
                pipeline_role=pipeline_role,
                type_name="EOS",
            )
            if fatal:
                self._preview_output.show_placeholder_message("GStreamer pipeline reached EOS.")
                self._stop_event.set()
                return True
            return False

        if mtype == Gst.MessageType.ELEMENT:
            structure = message.get_structure()
            if (
                structure is not None
                and structure.get_name() == "splitmuxsink-fragment-closed"
            ):
                location = structure.get_string("location")
                if location:
                    running_time_ns: int | None = None
                    try:
                        value = structure.get_value("running-time")
                        if value is not None:
                            running_time_ns = int(value)
                    except Exception:
                        running_time_ns = None
                    self._on_segment_file_closed(location, running_time_ns)
            return False

        return False

    def _on_bus_sync_message(self, _bus: Any, message: Any) -> None:
        structure = message.get_structure()
        if structure is None or structure.get_name() != "prepare-window-handle":
            return
        # Native preview (slice 3.A.3): bind whichever per-window sink is
        # asking for a window handle, matched against the stored per-role
        # handles. This is the canonical GstVideoOverlay protocol — without
        # it d3d11videosink creates its own top-level window.
        src_name = message.src.get_name() if message.src is not None else "<None>"
        LOGGER.info(
            "prepare-window-handle from sink=%s; "
            "referee_handle=%r operator_handle=%r",
            src_name,
            self._referee_window_handle,
            self._operator_window_handle,
        )
        if (
            self._referee_preview_sink is not None
            and message.src == self._referee_preview_sink
        ):
            if self._referee_window_handle is None:
                LOGGER.warning(
                    "prepare-window-handle for operator sink but no "
                    "operator handle stored yet (likely Qt winId race) — "
                    "d3d11videosink will create its own window."
                )
                return
            with self._pipeline_lock:
                self._bind_named_video_sink_locked(
                    self._referee_preview_sink, self._referee_window_handle
                )
            return
        if (
            self._operator_preview_sink is not None
            and message.src == self._operator_preview_sink
        ):
            if self._operator_window_handle is None:
                LOGGER.warning(
                    "prepare-window-handle for program sink but no "
                    "program handle stored yet (likely Qt winId race) — "
                    "d3d11videosink will create its own window."
                )
                return
            with self._pipeline_lock:
                self._bind_named_video_sink_locked(
                    self._operator_preview_sink, self._operator_window_handle
                )
            return
        if message.src == self._preview_sink:
            with self._pipeline_lock:
                self._bind_video_sink_locked(message.src)
            return
        LOGGER.warning(
            "prepare-window-handle from unrecognized sink=%s — likely "
            "the source of the unintended third window.",
            src_name,
        )

    def _set_branch_enabled(self, branch_name: str, enabled: bool) -> None:
        valve = self._branch_valves.get(branch_name)
        if valve is not None:
            valve.set_property("drop", not enabled)
        audio_valve = self._audio_branch_valves.get(branch_name)
        if audio_valve is not None:
            audio_enabled = enabled
            if branch_name == "preview":
                audio_enabled = enabled and self._live_audio_monitor_enabled
            audio_valve.set_property("drop", not audio_enabled)

    def _bind_active_video_sink_locked(self, expose: bool = True) -> None:
        self._bind_video_sink_locked(self._preview_sink, expose=expose)

    def _bind_video_sink_locked(self, sink: Any | None, expose: bool = True) -> None:
        if sink is None or self._video_window_handle is None:
            return

        try:
            sink.set_window_handle(self._video_window_handle)
        except Exception:
            GstVideo = self._GstVideo
            if GstVideo is None:
                return
            try:
                GstVideo.VideoOverlay.set_window_handle(sink, self._video_window_handle)
            except Exception:
                return

        if expose and hasattr(sink, "expose"):
            try:
                sink.expose()
            except Exception:
                GstVideo = self._GstVideo
                if GstVideo is None:
                    return
                try:
                    GstVideo.VideoOverlay.expose(sink)
                except Exception:
                    pass

    def _on_preview_buffer(self, _pad: Any, info: Any) -> Any:
        Gst = self._Gst
        assert Gst is not None

        buffer = info.get_buffer()
        if buffer is None:
            return Gst.PadProbeReturn.OK

        frame_id = int(buffer.offset) if buffer.offset != Gst.BUFFER_OFFSET_NONE else None
        metadata: _FrameMetadata | None
        with self._metadata_lock:
            metadata = self._frame_metadata.get(frame_id) if frame_id is not None else None

        return Gst.PadProbeReturn.OK

    def _on_preview_sample(self, sink: Any) -> Any:
        Gst = self._Gst
        assert Gst is not None

        sample = sink.emit("pull-sample")
        frame = self._sample_to_media_frame(sample)
        if frame is not None:
            if self._feed_metrics is not None:
                self._feed_metrics.tick_source()
                if self._preview_running:
                    self._feed_metrics.tick_preview()
            if self._preview_running:
                if self._frame_callback is not None:
                    self._frame_callback(frame)
                if self._live_sample_callback is not None:
                    self._live_sample_callback(
                        FrameOverlayInfo.from_media_frame(frame, feed_id=frame.feed_id)
                    )
        return Gst.FlowReturn.OK

    def _on_record_audio_sample(self, sink: Any) -> Any:
        # Audio recording (muxed into the splitmuxsink segments) is deferred
        # to slice 4.F. For now drain the appsink so it doesn't
        # back-pressure the audio tee.
        Gst = self._Gst
        assert Gst is not None
        sink.emit("pull-sample")
        return Gst.FlowReturn.OK

    def _sample_to_media_frame(self, sample: Any) -> MediaFrame | None:
        if sample is None:
            return None

        Gst = self._Gst
        assert Gst is not None

        buffer = sample.get_buffer()
        caps = sample.get_caps()
        if buffer is None or caps is None or caps.get_size() == 0:
            return None

        structure = caps.get_structure(0)
        width = int(structure.get_value("width"))
        height = int(structure.get_value("height"))

        success, map_info = buffer.map(Gst.MapFlags.READ)
        if not success:
            return None

        try:
            frame_array = np.frombuffer(map_info.data, dtype=np.uint8).reshape((height, width, 3)).copy()
        finally:
            buffer.unmap(map_info)

        frame_id = int(buffer.offset) if buffer.offset != Gst.BUFFER_OFFSET_NONE else 0
        with self._metadata_lock:
            metadata = self._frame_metadata.get(frame_id)

        frame_overlay = self._build_frame_overlay(frame_id=frame_id, metadata=metadata)

        return MediaFrame(
            frame_id=frame_id,
            timestamp=frame_overlay.capture_timestamp or time.time(),
            image=frame_array,
            source_name=frame_overlay.source_name or self._source.get_display_name(),
            feed_id=frame_overlay.feed_id or self._source.get_feed_id(),
        )

    def _build_frame_overlay(
        self,
        *,
        frame_id: int | None,
        metadata: _FrameMetadata | None,
    ) -> FrameOverlayInfo:
        if metadata is not None:
            return metadata.frame_overlay
        return FrameOverlayInfo(
            feed_id=self._source.get_feed_id(),
            source_name=self._source.get_display_name(),
            frame_id=frame_id,
            capture_timestamp=time.time(),
        )

    def _teardown_pipeline(self) -> None:
        with self._pipeline_lock:
            if self._pipeline is None:
                return

            Gst = self._Gst
            assert Gst is not None

            tee = self._pipeline.get_by_name("source_tee")
            audio_tee = self._pipeline.get_by_name("audio_tee")
            self._pipeline.set_state(Gst.State.NULL)

            if self._preview_probe_pad is not None and self._preview_probe_id is not None:
                self._preview_probe_pad.remove_probe(self._preview_probe_id)

            if tee is not None:
                for request_pad in self._tee_request_pads:
                    tee.release_request_pad(request_pad)
            if audio_tee is not None:
                for request_pad in self._audio_tee_request_pads:
                    audio_tee.release_request_pad(request_pad)

            self._tee_request_pads.clear()
            self._audio_tee_request_pads.clear()
            self._branch_valves.clear()
            self._audio_branch_valves.clear()
            self._preview_sink = None
            self._preview_sink_factory_name = None
            self._preview_probe_pad = None
            self._preview_probe_id = None
            self._pipeline = None
            self._ingest_rate_element = None
            self._frame_spacer = None
            self._appsrc = None
            self._audio_appsrc = None
            self._bus = None
            self._stream_start_timestamp = None
            self._audio_stream_start_timestamp = None
            self._audio_format = None
            self._record_encoder_segment = None
            # Per-pipeline recording state. These all reference elements of
            # the pipeline that was just torn down. Leaving them set made
            # the rebuilt pipeline's next Start try to link the DEAD
            # pipeline's opusenc into the new splitmuxsink
            # (PadLinkReturn.WRONG_HIERARCHY), so that feed recorded zero
            # segments in the following game. The new pipeline re-detects
            # audio and rebuilds the chain itself.
            self._audio_record_encoder = None
            self._audio_present_observed = False
            self._audio_record_first_buffer_at_ns = None
            self._audio_stale_pts_drop_floor_ns = None
            self._splitmuxsink = None
            self._record_branch_encoder = None
            with self._metadata_lock:
                self._frame_metadata.clear()
