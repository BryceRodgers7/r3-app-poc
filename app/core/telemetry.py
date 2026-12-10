"""Per-feed runtime telemetry counters and 1Hz snapshot logging.

This module is the foundation for the production-architecture observability
work (§12.1 / Phase 1). It is deliberately stdlib-only so it can be unit-tested
without Qt or GStreamer present.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import logging
import math
from pathlib import Path
import shutil
import threading
import time
from typing import Any, Optional

from app.core.feed_state import FeedState
from app.core.health_events import HealthEventLog, HealthSeverity, default_log
from app.core.state_machine import StateMachine

LOGGER = logging.getLogger(__name__)

FEED_LOST_ZERO_SAMPLES = 3
DISK_LOW_FRACTION = 0.05
# Phase 10.C: ERROR-tier disk threshold. Below this fraction, the
# pre-flight grace window won't keep recording alive much longer —
# surface as `disk_critical` so the 10.A banner goes red.
DISK_CRITICAL_FRACTION = 0.02
# Hard floor in bytes: even a 10TB disk is in trouble below 1GB free,
# regardless of percentage.
DISK_CRITICAL_MIN_FREE_BYTES = 1 * 1024 * 1024 * 1024
DROPPED_BUFFERS_DEGRADED_THRESHOLD = 1.0  # buffers/sec sustained → DEGRADED
# Phase 10.D: number of consecutive disk-sample ticks at-or-above
# the budget before emitting `disk_slow`. Three samples at the
# default 5s disk-tick interval ≈ 15 s of sustained overrun.
DISK_SLOW_STREAK_THRESHOLD = 3

# Recording backlog (how much video is waiting in the recording queue for the
# encoder and the disk). The queue is deliberately non-leaky and holds at most
# one segment (§4.4); when it fills, the shared tee blocks, and with it the
# ingest and the preview. These thresholds surface that BEFORE it happens, and
# keep a full queue from being mistaken for a lost source.
#
# `RECORD_BEHIND_WARN_SECONDS` / `_CLEAR_SECONDS` are the operator-warning
# thresholds (with hysteresis); `RECORD_BEHIND_STREAK` is how many consecutive
# samples (1 s each) must agree before the warning opens or clears.
RECORD_BEHIND_WARN_SECONDS = 1.0
RECORD_BEHIND_CLEAR_SECONDS = 0.5
RECORD_BEHIND_STREAK = 2
# A queue this full (of its time window or its buffer count) is holding the
# live pipeline: the ingest stalls because it is blocked, not because the
# source went away.
RECORD_BACKPRESSURE_FRACTION = 0.9
# Back-pressured AND recording nothing for this many consecutive samples (1 s
# each) means the recording branch is wedged, not just slow; only then is the
# feed treated as lost (and rebuilt) while its queue is full.
RECORD_STUCK_SAMPLES = 15


class RateCounter:
    """Rolling-window event-rate counter using monotonic time.

    `tick()` records that one event happened. `rate()` returns the mean rate
    over the trailing `window_seconds`. Thread-safe under a single internal
    lock so it is safe to call from GStreamer streaming threads.
    """

    __slots__ = ("_window", "_events", "_lock", "_clock")

    def __init__(
        self,
        window_seconds: float = 5.0,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self._window = float(window_seconds)
        self._events: deque[float] = deque()
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic

    def tick(self) -> None:
        """Record one event at the current monotonic time."""
        now = self._clock()
        with self._lock:
            self._events.append(now)
            self._evict_locked(now)

    def rate(self) -> float:
        """Return events per second over the trailing window."""
        now = self._clock()
        with self._lock:
            self._evict_locked(now)
            count = len(self._events)
            if count == 0:
                return 0.0
            return count / self._window

    def reset(self) -> None:
        """Drop all recorded events."""
        with self._lock:
            self._events.clear()

    def _evict_locked(self, now: float) -> None:
        cutoff = now - self._window
        events = self._events
        while events and events[0] < cutoff:
            events.popleft()


@dataclass(frozen=True, slots=True)
class FeedMetricsSnapshot:
    """Read-only view of one feed's counters at a moment in time.

    Slice 3.B added queue-depth gauges (`queue_depth_*` plus their
    configured `queue_max_*` caps). Both values come from the feed's
    `PipelineManager` via `TelemetryHub.register_queue_depth_sampler`;
    feeds that never register a sampler keep their values at zero so
    older callers don't have to special-case.
    """

    feed_id: str
    display_name: str
    source_fps: float
    preview_fps: float
    recording_fps: float
    dropped_per_sec: float = 0.0
    python_frames_per_sec: float = 0.0
    pipeline_mode: str = "python_push"
    # Phase 11.A: name of the GStreamer element actually wired into the
    # recording branch (e.g. "jpegenc" or "qsvjpegenc"). Surfaces in the
    # diagnostics widget so the operator can tell whether the hwaccel
    # path is engaged.
    recording_encoder: str = "jpegenc"
    queue_depth_preview: int = 0
    queue_depth_recording: int = 0
    queue_max_preview: int = 0
    queue_max_recording: int = 0
    # The recording queue by time: how much video is waiting in it, and the
    # window it is allowed to hold before it blocks. The window (one segment)
    # is what fills first, long before the buffer count does.
    queue_time_recording_ms: float = 0.0
    queue_max_time_recording_ms: float = 0.0
    # Ingest `videorate` drop / duplicate rates (native sources only).
    # Sustained duplicates with a healthy `source_fps` mean the sender's
    # PTS are uneven — see docs/NDI_LOW_FPS_INVESTIGATION.md.
    rate_dropped_per_sec: float = 0.0
    rate_duplicated_per_sec: float = 0.0
    # Ingest frame timing, unlike `source_fps` (a 5 s average that smears a
    # stall over several seconds). `source_age_ms` is how long ago the last
    # frame arrived (-1 before the first one): during a stall it grows by
    # ~1000 per tick, so the stall's start is visible to the second.
    # `source_gap_max_ms` is the longest gap between two consecutive frames
    # over the last ~2 s: it exposes micro-stalls the average hides, and the
    # first tick after a stall ends reports that stall's full length.
    source_age_ms: float = -1.0
    source_gap_max_ms: float = 0.0
    # NDI frame spacer (`app/media/frame_spacing.py`), over the last sample
    # interval: the share of frames whose time it set (-1 when the feed has no
    # spacer), how many times it jumped or went back to the receiver's own
    # times, and how many slots it skipped for frames the camera never sent.
    spaced_pct: float = -1.0
    spacer_stops: int = 0
    spacer_slips: int = 0

    @property
    def record_queue_saturation_pct(self) -> float:
        """Phase 10.D: recording queue depth as a percentage of capacity.

        Returns 0.0 when capacity is unknown (no sampler registered yet),
        which is also what an idle pipeline reports — cosmetic only,
        the state-machine producers in `_evaluate_queue_saturation`
        keep using the raw fields."""
        if self.queue_max_recording <= 0:
            return 0.0
        return min(
            100.0,
            (self.queue_depth_recording / self.queue_max_recording) * 100.0,
        )

    @property
    def record_backlog_seconds(self) -> float:
        """Seconds of video waiting in the recording queue (how far recording lags live)."""
        return max(0.0, self.queue_time_recording_ms) / 1000.0

    @property
    def record_backlog_fraction(self) -> float:
        """How full the recording queue is by whichever limit it reaches first (0.0-1.0).

        The time window (one segment) binds long before the buffer count does,
        so `record_queue_saturation_pct` (buffers only) stays low while the
        queue is already blocking the pipeline.
        """
        fractions = []
        if self.queue_max_time_recording_ms > 0:
            fractions.append(self.queue_time_recording_ms / self.queue_max_time_recording_ms)
        if self.queue_max_recording > 0:
            fractions.append(self.queue_depth_recording / self.queue_max_recording)
        return min(1.0, max(fractions, default=0.0))

    @property
    def preview_queue_saturation_pct(self) -> float:
        """Preview-side counterpart, useful for symmetric diagnostics."""
        if self.queue_max_preview <= 0:
            return 0.0
        return min(
            100.0,
            (self.queue_depth_preview / self.queue_max_preview) * 100.0,
        )


class FeedMetrics:
    """Per-feed counters wired at the ingest, preview, and recording seams.

    `tick_source` fires once per frame the source delivered. Native sources
    tick it on the ingest chain ahead of `videorate`, so it reports the
    sender's real rate rather than the rate-converted one; `python_push`
    sources tick it at the preview appsink. `tick_preview` and
    `tick_recording` fire on the respective tee branch sinks.
    `set_rate_conversion_totals` takes the ingest `videorate`'s cumulative
    drop / duplicate counters from a 1Hz sampler. `tick_python_frame` fires once
    per frame that round-tripped through Python; native sources never tick
    it and should report `0.0`. `tick_dropped` fires once per GStreamer QOS
    bus message on the live pipeline. `recording_fps` is expected to be
    zero whenever the operator has not started long-form game recording.
    `pipeline_mode` is a free-form string ("python_push" or "native")
    surfaced in the diagnostics widget.
    """

    __slots__ = (
        "feed_id",
        "display_name",
        "pipeline_mode",
        "recording_encoder",
        "_source",
        "_preview",
        "_recording",
        "_dropped",
        "_python_frames",
        "_queue_depth_preview",
        "_queue_depth_recording",
        "_queue_max_preview",
        "_queue_max_recording",
        "_queue_time_recording_ms",
        "_queue_max_time_recording_ms",
        "_clock",
        "_rate_totals",
        "_rate_dropped_per_sec",
        "_rate_duplicated_per_sec",
        "_spacer_totals",
        "_spaced_pct",
        "_spacer_stops",
        "_spacer_slips",
        "_gap_lock",
        "_last_source_at",
        "_gap_bucket",
        "_gap_cur_max",
        "_gap_prev_max",
    )

    def __init__(
        self,
        feed_id: str,
        display_name: str,
        *,
        pipeline_mode: str = "python_push",
        window_seconds: float = 5.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.feed_id = feed_id
        self.display_name = display_name
        self.pipeline_mode = pipeline_mode
        # Phase 11.A: starts as the software default; pipeline_manager
        # overwrites via `set_recording_encoder` once the encoder
        # factory has picked an element at pipeline-build time.
        self.recording_encoder = "jpegenc"
        self._source = RateCounter(window_seconds, clock=clock)
        self._preview = RateCounter(window_seconds, clock=clock)
        self._recording = RateCounter(window_seconds, clock=clock)
        self._dropped = RateCounter(window_seconds, clock=clock)
        self._python_frames = RateCounter(window_seconds, clock=clock)
        self._queue_depth_preview = 0
        self._queue_depth_recording = 0
        self._queue_max_preview = 0
        self._queue_max_recording = 0
        self._queue_time_recording_ms = 0.0
        self._queue_max_time_recording_ms = 0.0
        self._clock = clock or time.monotonic
        # (sample time, dropped total, duplicated total) from the last
        # `set_rate_conversion_totals` call; None until the first sample.
        self._rate_totals: tuple[float, int, int] | None = None
        self._rate_dropped_per_sec = 0.0
        self._rate_duplicated_per_sec = 0.0
        # (frames, spaced, stops, slips) from the frame spacer at the last sample.
        self._spacer_totals: tuple[int, int, int, int] | None = None
        self._spaced_pct = -1.0
        self._spacer_stops = 0
        self._spacer_slips = 0
        # Inter-frame gap tracking for `source_age_ms` / `source_gap_max_ms`.
        # The longest gap is kept per whole second (this one and the one
        # before it), so the snapshot's "last ~2 s" needs no per-frame list.
        self._gap_lock = threading.Lock()
        self._last_source_at: float | None = None
        self._gap_bucket = -1
        self._gap_cur_max = 0.0
        self._gap_prev_max = 0.0

    def tick_source(self) -> None:
        self._source.tick()
        now = self._clock()
        with self._gap_lock:
            last = self._last_source_at
            self._last_source_at = now
            if last is None:
                return
            gap = now - last
            bucket = int(now)
            if bucket == self._gap_bucket:
                if gap > self._gap_cur_max:
                    self._gap_cur_max = gap
            else:
                self._gap_prev_max = self._gap_cur_max if bucket - self._gap_bucket == 1 else 0.0
                self._gap_cur_max = gap
                self._gap_bucket = bucket

    def tick_preview(self) -> None:
        self._preview.tick()

    def tick_recording(self) -> None:
        self._recording.tick()

    def tick_dropped(self) -> None:
        self._dropped.tick()

    def tick_python_frame(self) -> None:
        self._python_frames.tick()

    def set_pipeline_mode(self, mode: str) -> None:
        self.pipeline_mode = mode

    def set_recording_encoder(self, element_name: str) -> None:
        """Phase 11.A: record which encoder element the factory picked."""
        self.recording_encoder = str(element_name)

    def set_queue_depths(
        self,
        *,
        preview_buffers: int = 0,
        recording_buffers: int = 0,
    ) -> None:
        """Update current queue-depth gauges (slice 3.B sampler)."""
        self._queue_depth_preview = max(0, int(preview_buffers))
        self._queue_depth_recording = max(0, int(recording_buffers))

    def set_queue_capacity(
        self,
        *,
        preview_max_buffers: int = 0,
        recording_max_buffers: int = 0,
    ) -> None:
        """Update the configured max queue depth (slice 3.B sampler)."""
        self._queue_max_preview = max(0, int(preview_max_buffers))
        self._queue_max_recording = max(0, int(recording_max_buffers))

    def set_queue_time(self, *, recording_ms: float = 0.0, recording_max_ms: float = 0.0) -> None:
        """Update the recording queue's time level and window (milliseconds)."""
        self._queue_time_recording_ms = max(0.0, float(recording_ms))
        self._queue_max_time_recording_ms = max(0.0, float(recording_max_ms))

    def set_rate_conversion_totals(
        self,
        *,
        dropped: int,
        duplicated: int,
        spacer_frames: int | None = None,
        spacer_spaced: int | None = None,
        spacer_stops: int | None = None,
        spacer_slips: int | None = None,
    ) -> None:
        """Update drop / duplicate rates from `videorate`'s cumulative counters.

        Rates are computed against the previous call. A total that goes
        backwards means the pipeline was rebuilt with a fresh `videorate`;
        that sample only re-baselines and reports zero.

        The `spacer_*` totals are the frame spacer's (None: no spacer). They
        become `spaced_pct`, `spacer_stops` and `spacer_slips` for the same
        interval.
        """
        self._set_spacer_totals(spacer_frames, spacer_spaced, spacer_stops, spacer_slips)
        now = self._clock()
        dropped = max(0, int(dropped))
        duplicated = max(0, int(duplicated))
        previous = self._rate_totals
        self._rate_totals = (now, dropped, duplicated)
        if previous is None:
            return
        prev_time, prev_dropped, prev_duplicated = previous
        elapsed = now - prev_time
        if elapsed <= 0 or dropped < prev_dropped or duplicated < prev_duplicated:
            self._rate_dropped_per_sec = 0.0
            self._rate_duplicated_per_sec = 0.0
            return
        self._rate_dropped_per_sec = (dropped - prev_dropped) / elapsed
        self._rate_duplicated_per_sec = (duplicated - prev_duplicated) / elapsed

    def _set_spacer_totals(
        self,
        frames: int | None,
        spaced: int | None,
        stops: int | None,
        slips: int | None,
    ) -> None:
        if frames is None or spaced is None or stops is None:
            self._spacer_totals = None
            self._spaced_pct = -1.0
            self._spacer_stops = 0
            self._spacer_slips = 0
            return
        current = tuple(max(0, int(value or 0)) for value in (frames, spaced, stops, slips))
        previous = self._spacer_totals
        self._spacer_totals = current
        if previous is None or any(now < before for now, before in zip(current, previous)):
            # First sample, or a fresh spacer after a rebuild: re-baseline.
            self._spaced_pct = -1.0
            self._spacer_stops = 0
            self._spacer_slips = 0
            return
        new_frames = current[0] - previous[0]
        self._spaced_pct = (
            100.0 * (current[1] - previous[1]) / new_frames if new_frames > 0 else 0.0
        )
        self._spacer_stops = current[2] - previous[2]
        self._spacer_slips = current[3] - previous[3]

    def _source_timing(self) -> tuple[float, float]:
        """`(age_ms, gap_max_ms)` of the ingest frames; age is -1 before the first."""
        now = self._clock()
        with self._gap_lock:
            last = self._last_source_at
            bucket = self._gap_bucket
            cur = self._gap_cur_max
            prev = self._gap_prev_max
        age_ms = -1.0 if last is None else max(0.0, now - last) * 1000.0
        # The current bucket counts for this second and the next; the one
        # before it only for this second, which keeps the window at ~2 s.
        age_buckets = int(now) - bucket
        gap = 0.0
        if bucket >= 0 and age_buckets <= 1:
            gap = cur
            if age_buckets <= 0:
                gap = max(gap, prev)
        return age_ms, gap * 1000.0

    def snapshot(self) -> FeedMetricsSnapshot:
        age_ms, gap_max_ms = self._source_timing()
        return FeedMetricsSnapshot(
            feed_id=self.feed_id,
            display_name=self.display_name,
            source_fps=self._source.rate(),
            preview_fps=self._preview.rate(),
            recording_fps=self._recording.rate(),
            dropped_per_sec=self._dropped.rate(),
            python_frames_per_sec=self._python_frames.rate(),
            pipeline_mode=self.pipeline_mode,
            recording_encoder=self.recording_encoder,
            queue_depth_preview=self._queue_depth_preview,
            queue_depth_recording=self._queue_depth_recording,
            queue_max_preview=self._queue_max_preview,
            queue_max_recording=self._queue_max_recording,
            queue_time_recording_ms=self._queue_time_recording_ms,
            queue_max_time_recording_ms=self._queue_max_time_recording_ms,
            rate_dropped_per_sec=self._rate_dropped_per_sec,
            rate_duplicated_per_sec=self._rate_duplicated_per_sec,
            source_age_ms=age_ms,
            source_gap_max_ms=gap_max_ms,
            spaced_pct=self._spaced_pct,
            spacer_stops=self._spacer_stops,
            spacer_slips=self._spacer_slips,
        )


@dataclass(frozen=True, slots=True)
class LatencySnapshot:
    """Roll-up of one named latency sampler over the trailing window."""

    name: str
    count: int
    avg_ms: float
    max_ms: float
    p95_ms: float


class LatencySampler:
    """Rolling-window latency aggregator for one named operation.

    `record(duration_seconds)` adds a sample; `snapshot()` returns the count,
    mean, max, and p95 over the trailing `window_seconds`. Thread-safe.
    """

    __slots__ = ("name", "_window", "_samples", "_lock", "_clock")

    def __init__(
        self,
        name: str,
        *,
        window_seconds: float = 5.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not name:
            raise ValueError("name must be non-empty")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self.name = name
        self._window = float(window_seconds)
        self._samples: deque[tuple[float, float]] = deque()
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic

    def record(self, duration_seconds: float) -> None:
        if duration_seconds < 0:
            return
        now = self._clock()
        with self._lock:
            self._samples.append((now, duration_seconds))
            self._evict_locked(now)

    def snapshot(self) -> LatencySnapshot:
        now = self._clock()
        with self._lock:
            self._evict_locked(now)
            if not self._samples:
                return LatencySnapshot(name=self.name, count=0, avg_ms=0.0, max_ms=0.0, p95_ms=0.0)
            durations = sorted(d for _, d in self._samples)
        count = len(durations)
        avg = sum(durations) / count
        max_d = durations[-1]
        p95_index = max(0, int(math.ceil(0.95 * count)) - 1)
        p95 = durations[p95_index]
        return LatencySnapshot(
            name=self.name,
            count=count,
            avg_ms=avg * 1000.0,
            max_ms=max_d * 1000.0,
            p95_ms=p95 * 1000.0,
        )

    def reset(self) -> None:
        with self._lock:
            self._samples.clear()

    def _evict_locked(self, now: float) -> None:
        cutoff = now - self._window
        samples = self._samples
        while samples and samples[0][0] < cutoff:
            samples.popleft()


class LatencyRegistry:
    """Thread-safe registry of named latency samplers."""

    def __init__(self, *, window_seconds: float = 5.0) -> None:
        self._window = window_seconds
        self._samplers: dict[str, LatencySampler] = {}
        self._lock = threading.Lock()

    def sampler(self, name: str) -> LatencySampler:
        with self._lock:
            existing = self._samplers.get(name)
            if existing is not None:
                return existing
            sampler = LatencySampler(name, window_seconds=self._window)
            self._samplers[name] = sampler
            return sampler

    def snapshots(self) -> list[LatencySnapshot]:
        with self._lock:
            samplers = list(self._samplers.values())
        return [s.snapshot() for s in samplers]

    def reset(self) -> None:
        with self._lock:
            self._samplers.clear()


_LATENCY_REGISTRY = LatencyRegistry()


def record_latency(name: str, duration_seconds: float) -> None:
    """Record one latency sample under `name` in the global registry."""
    _LATENCY_REGISTRY.sampler(name).record(duration_seconds)


def latency_snapshots() -> list[LatencySnapshot]:
    """Snapshot every named latency sampler in the global registry."""
    return _LATENCY_REGISTRY.snapshots()


def reset_latency_registry() -> None:
    """Drop all global latency samplers. For test isolation."""
    _LATENCY_REGISTRY.reset()


@contextmanager
def time_block(name: str) -> Iterator[None]:
    """Time the body and record under `name` in the global registry.

        with time_block("segment_write_video"):
            writer.push_buffer(buf)
    """
    start = time.monotonic()
    try:
        yield
    finally:
        record_latency(name, time.monotonic() - start)


@dataclass(frozen=True, slots=True)
class DiskSnapshot:
    """Read-only view of disk capacity and recent write rate."""

    path: str
    available: bool
    free_bytes: int = 0
    total_bytes: int = 0
    write_mb_s_estimate: float = 0.0


class DiskSampler:
    """Free-space + sustained-write-rate sampler for one filesystem path.

    Write rate is estimated from the change in `shutil.disk_usage(path).free`
    between successive `sample()` calls. This intentionally captures *all*
    writes to the underlying volume, not just this app's writes — for Phase 1
    the goal is "is the disk too slow?", not per-process accounting. Negative
    deltas (a delete elsewhere on the volume) clamp to 0.

    The sampler is safe to construct before `path` exists; the first sample
    after the path appears returns `available=True` with `write_mb_s = 0.0`
    (no baseline yet).
    """

    __slots__ = ("_path", "_clock", "_disk_usage_fn", "_lock", "_last_free", "_last_time")

    def __init__(
        self,
        path: Path | str | None,
        *,
        clock: Callable[[], float] | None = None,
        disk_usage_fn: Callable[[Any], Any] | None = None,
    ) -> None:
        self._path: Path | None = Path(path) if path is not None else None
        self._clock = clock or time.monotonic
        self._disk_usage_fn = disk_usage_fn or shutil.disk_usage
        self._lock = threading.Lock()
        self._last_free: int | None = None
        self._last_time: float | None = None

    def set_path(self, path: Path | str | None) -> None:
        """Change the path being sampled and reset baseline state."""
        with self._lock:
            self._path = Path(path) if path is not None else None
            self._last_free = None
            self._last_time = None

    def sample(self) -> DiskSnapshot:
        with self._lock:
            path = self._path
        if path is None:
            return DiskSnapshot(path="", available=False)
        try:
            usage = self._disk_usage_fn(path)
        except (OSError, FileNotFoundError):
            with self._lock:
                self._last_free = None
                self._last_time = None
            return DiskSnapshot(path=str(path), available=False)

        now = self._clock()
        write_rate = 0.0
        with self._lock:
            if self._last_free is not None and self._last_time is not None:
                dt = now - self._last_time
                if dt > 0:
                    bytes_consumed = self._last_free - usage.free
                    if bytes_consumed > 0:
                        write_rate = bytes_consumed / dt / (1024.0 * 1024.0)
            self._last_free = usage.free
            self._last_time = now

        return DiskSnapshot(
            path=str(path),
            available=True,
            free_bytes=usage.free,
            total_bytes=usage.total,
            write_mb_s_estimate=write_rate,
        )


class TelemetryHub:
    """Owner of per-feed metrics, disk metrics, and periodic log emission.

    The hub is intentionally decoupled from Qt: `start()` accepts a periodic-
    callback registrar so the production app can pass a `QTimer`-backed driver
    while tests can drive the log methods directly.
    """

    def __init__(
        self,
        *,
        log_interval_seconds: float = 1.0,
        disk_interval_seconds: float = 5.0,
        health_log: HealthEventLog | None = None,
        disk_budget_mb_s: float | None = None,
    ) -> None:
        if log_interval_seconds <= 0:
            raise ValueError("log_interval_seconds must be positive")
        if disk_interval_seconds <= 0:
            raise ValueError("disk_interval_seconds must be positive")
        self._log_interval = float(log_interval_seconds)
        self._disk_interval = float(disk_interval_seconds)
        self._feeds: dict[str, FeedMetrics] = {}
        self._disk_sampler: DiskSampler | None = None
        self._latest_disk_snapshot: DiskSnapshot | None = None
        self._lock = threading.Lock()
        self._stop_callbacks: list[Callable[[], None]] = []
        self._started = False
        self._health_log = health_log if health_log is not None else default_log()
        self._zero_fps_streak: dict[str, int] = {}
        self._feed_states: dict[str, StateMachine[FeedState]] = {}
        # Slice 3.B: per-feed callbacks that return current queue depths.
        # The callback's return shape mirrors `PipelineManager.sample_queue_depths`:
        # `{branch_name: {"buffers": int, "time_ns": int, "max_buffers": int, "max_time_ns": int}}`.
        self._queue_depth_samplers: dict[
            str, Callable[[], dict[str, dict[str, int]]]
        ] = {}
        # Per-feed callbacks returning the ingest `videorate`'s cumulative
        # `{"dropped": int, "duplicated": int}`, or None when the feed has
        # no rate converter. Mirrors `PipelineManager.sample_rate_conversion`.
        self._rate_conversion_samplers: dict[
            str, Callable[[], dict[str, int] | None]
        ] = {}
        # Streak counters for the §4.4 saturation health rules.
        self._record_saturated_streak: dict[str, int] = {}
        self._preview_saturated_streak: dict[str, int] = {}
        # Recording-backlog warning state, per feed: consecutive samples at /
        # above the warn level and below the clear level, and consecutive
        # samples at the back-pressure level.
        self._record_behind_streak: dict[str, int] = {}
        self._record_clear_streak: dict[str, int] = {}
        self._record_backpressure_streak: dict[str, int] = {}
        # Feeds whose zero-ingest stall is being held as back-pressure rather
        # than declared lost: feed_id -> consecutive samples in which the
        # recording branch also produced nothing.
        self._backpressure_hold: dict[str, int] = {}
        self._recording_state: StateMachine[Any] | None = None
        # Phase 10.D: aggregate disk-write budget (MB/s) the
        # `_evaluate_disk_throughput` rule compares against. None
        # disables the evaluation (test fixtures that never set it).
        self._disk_budget_mb_s: float | None = (
            float(disk_budget_mb_s) if disk_budget_mb_s is not None else None
        )
        self._disk_slow_streak = 0
        # Optional network context (NIC counters, per-camera ping, NDI
        # discovery) logged alongside a feed-lost verdict. Anything with a
        # `context_for(feed_id) -> str` method; see `network_diagnostics`.
        self._network_diagnostics: Any = None

    def set_network_diagnostics(self, diagnostics: Any) -> None:
        """Attach the provider whose context is logged when a feed is lost."""
        with self._lock:
            self._network_diagnostics = diagnostics

    def register(self, feed_id: str, display_name: str) -> FeedMetrics:
        """Create and store a `FeedMetrics` for `feed_id`."""
        if not feed_id:
            raise ValueError("feed_id must be non-empty")
        with self._lock:
            if feed_id in self._feeds:
                return self._feeds[feed_id]
            metrics = FeedMetrics(feed_id=feed_id, display_name=display_name)
            self._feeds[feed_id] = metrics
            return metrics

    def metrics_for(self, feed_id: str) -> Optional[FeedMetrics]:
        with self._lock:
            return self._feeds.get(feed_id)

    def register_feed_state(
        self, feed_id: str, state_machine: StateMachine[FeedState]
    ) -> None:
        """Attach a per-feed state machine so the hub can drive transitions."""
        with self._lock:
            self._feed_states[feed_id] = state_machine

    def feed_state(self, feed_id: str) -> StateMachine[FeedState] | None:
        with self._lock:
            return self._feed_states.get(feed_id)

    def register_queue_depth_sampler(
        self,
        feed_id: str,
        sampler: Callable[[], dict[str, dict[str, int]]],
    ) -> None:
        """Register a callback that returns current queue depths for a feed.

        The callback is invoked once per `_log_all_snapshots` tick (1Hz
        by default). Its return shape mirrors
        `PipelineManager.sample_queue_depths`. Errors are caught and
        logged so a flaky pipeline never breaks the diagnostics widget.
        """
        with self._lock:
            self._queue_depth_samplers[feed_id] = sampler

    def register_rate_conversion_sampler(
        self,
        feed_id: str,
        sampler: Callable[[], dict[str, int] | None],
    ) -> None:
        """Register a callback returning the feed's ingest `videorate` counters.

        Invoked once per `_log_all_snapshots` tick, like the queue-depth
        sampler. Errors are caught and logged.
        """
        with self._lock:
            self._rate_conversion_samplers[feed_id] = sampler

    def register_recording_state(self, state_machine: StateMachine[Any]) -> None:
        """Attach the global `RecordingState` machine for saturation-driven errors."""
        with self._lock:
            self._recording_state = state_machine

    def snapshot(self) -> list[FeedMetricsSnapshot]:
        """Snapshot every registered feed in registration order."""
        with self._lock:
            return [m.snapshot() for m in self._feeds.values()]

    def set_disk_path(
        self,
        path: Path | str | None,
        *,
        sampler: DiskSampler | None = None,
    ) -> None:
        """Configure the disk sampler.

        Pass an explicit `sampler` for tests; otherwise a default
        `DiskSampler` is constructed for `path`.
        """
        with self._lock:
            if sampler is not None:
                self._disk_sampler = sampler
            elif self._disk_sampler is None:
                self._disk_sampler = DiskSampler(path)
            else:
                self._disk_sampler.set_path(path)
            self._latest_disk_snapshot = None

    def disk_snapshot(self) -> DiskSnapshot | None:
        """Return the most recent disk sample, or None if never sampled."""
        with self._lock:
            return self._latest_disk_snapshot

    def start(
        self,
        periodic_registrar: Callable[[float, Callable[[], None]], Callable[[], None]],
    ) -> None:
        """Begin periodic log emission.

        `periodic_registrar(interval_seconds, callback) -> cancel_fn` schedules
        `callback` to fire every `interval_seconds`; the returned `cancel_fn`
        stops it. The hub registers two callbacks: the per-feed log at
        `log_interval_seconds`, and (if a disk sampler is configured) the disk
        log at `disk_interval_seconds`.
        """
        if self._started:
            return
        self._stop_callbacks.append(
            periodic_registrar(self._log_interval, self._log_all_snapshots)
        )
        if self._disk_sampler is not None:
            self._stop_callbacks.append(
                periodic_registrar(self._disk_interval, self._log_disk_snapshot)
            )
        self._started = True
        # Its own background threads do the sampling; a failure to start it
        # must never stop the feeds' own telemetry.
        with self._lock:
            diagnostics = self._network_diagnostics
        if diagnostics is not None:
            try:
                diagnostics.start()
            except Exception:
                LOGGER.warning("network diagnostics failed to start", exc_info=True)

    def stop(self) -> None:
        if not self._started:
            return
        callbacks = list(self._stop_callbacks)
        self._stop_callbacks.clear()
        self._started = False
        for cancel in callbacks:
            try:
                cancel()
            except Exception:
                LOGGER.debug("telemetry cancel raised", exc_info=True)
        with self._lock:
            diagnostics = self._network_diagnostics
        if diagnostics is not None:
            try:
                diagnostics.stop()
            except Exception:
                LOGGER.debug("network diagnostics stop raised", exc_info=True)

    def _log_all_snapshots(self) -> None:
        """Emit periodic INFO log lines for feeds and latency samplers."""
        # Pull queue-depth gauges into FeedMetrics before snapshotting so
        # both the log line and the saturation evaluator see the same
        # value within one tick.
        self._refresh_queue_depths()
        self._refresh_rate_conversion()
        for snap in self.snapshot():
            LOGGER.info(
                "telemetry feed_id=%s source_fps=%.2f preview_fps=%.2f recording_fps=%.2f "
                "vrate_drop_per_s=%.2f vrate_dup_per_s=%.2f qprv=%d/%d qrec=%d/%d "
                "qrec_s=%.1f src_age_ms=%.0f src_gap_max_ms=%.0f "
                "spaced_pct=%.0f spacer_stops=%d spacer_slips=%d",
                snap.feed_id,
                snap.source_fps,
                snap.preview_fps,
                snap.recording_fps,
                snap.rate_dropped_per_sec,
                snap.rate_duplicated_per_sec,
                snap.queue_depth_preview,
                snap.queue_max_preview,
                snap.queue_depth_recording,
                snap.queue_max_recording,
                snap.record_backlog_seconds,
                snap.source_age_ms,
                snap.source_gap_max_ms,
                snap.spaced_pct,
                snap.spacer_stops,
                snap.spacer_slips,
            )
            self._evaluate_feed_health(snap)
            self._evaluate_queue_saturation(snap)
            self._evaluate_recording_backlog(snap)
        for lat in latency_snapshots():
            if lat.count == 0:
                continue
            LOGGER.info(
                "telemetry latency name=%s count=%d avg_ms=%.2f p95_ms=%.2f max_ms=%.2f",
                lat.name,
                lat.count,
                lat.avg_ms,
                lat.p95_ms,
                lat.max_ms,
            )

    def _refresh_queue_depths(self) -> None:
        """Pull per-feed queue depths from registered samplers into `FeedMetrics`."""
        with self._lock:
            samplers = list(self._queue_depth_samplers.items())
            feeds = dict(self._feeds)
        for feed_id, sampler in samplers:
            metrics = feeds.get(feed_id)
            if metrics is None:
                continue
            try:
                depths = sampler()
            except Exception:
                LOGGER.exception(
                    "queue-depth sampler raised for %s; skipping update", feed_id
                )
                continue
            preview = depths.get("preview", {})
            record = depths.get("record", {})
            metrics.set_queue_depths(
                preview_buffers=int(preview.get("buffers", 0) or 0),
                recording_buffers=int(record.get("buffers", 0) or 0),
            )
            metrics.set_queue_capacity(
                preview_max_buffers=int(preview.get("max_buffers", 0) or 0),
                recording_max_buffers=int(record.get("max_buffers", 0) or 0),
            )
            metrics.set_queue_time(
                recording_ms=float(record.get("time_ns", 0) or 0) / 1_000_000.0,
                recording_max_ms=float(record.get("max_time_ns", 0) or 0) / 1_000_000.0,
            )

    def _refresh_rate_conversion(self) -> None:
        """Pull per-feed `videorate` counters from registered samplers into `FeedMetrics`."""
        with self._lock:
            samplers = list(self._rate_conversion_samplers.items())
            feeds = dict(self._feeds)
        for feed_id, sampler in samplers:
            metrics = feeds.get(feed_id)
            if metrics is None:
                continue
            try:
                totals = sampler()
            except Exception:
                LOGGER.exception(
                    "rate-conversion sampler raised for %s; skipping update", feed_id
                )
                continue
            if totals is None:
                continue
            metrics.set_rate_conversion_totals(
                dropped=int(totals.get("dropped", 0) or 0),
                duplicated=int(totals.get("duplicated", 0) or 0),
                spacer_frames=totals.get("spacer_frames"),
                spacer_spaced=totals.get("spacer_spaced"),
                spacer_stops=totals.get("spacer_stops"),
                spacer_slips=totals.get("spacer_slips"),
            )

    def _evaluate_queue_saturation(self, snap: FeedMetricsSnapshot) -> None:
        """Drive recording/feed states from sustained queue saturation (§4.4).

        Two heuristics, both with a two-tick streak guard:

        - Recording branch ≥ 75% of `queue_max_recording` for ≥ 2 ticks
          → `RecordingState.RECORDING → RECORDING_ERROR` and a
          `recording_branch_saturated` health event. The state-machine
          transition only fires when we're currently in `RECORDING` so
          a transient saturation while starting up doesn't trip the
          error path.
        - Preview branch ≥ 75% of `queue_max_preview` for ≥ 2 ticks
          → `FeedState.LIVE → DEGRADED`. Transient single-tick spikes
          are common when the operator focuses/unfocuses a window and
          should not flap the state.
        """
        rec_streak = self._record_saturated_streak.get(snap.feed_id, 0)
        if snap.queue_max_recording > 0 and (
            snap.queue_depth_recording / max(1, snap.queue_max_recording) >= 0.75
        ):
            rec_streak += 1
        else:
            rec_streak = 0
        self._record_saturated_streak[snap.feed_id] = rec_streak
        if rec_streak == 2:
            recording_state = self._recording_state
            if recording_state is not None:
                # Avoid a cyclic import (recording_state ↔ telemetry) — the
                # enum value comparison is by string, matching our
                # `state_machine.transition_to` API which accepts the enum.
                from app.core.recording_state import RecordingState

                if recording_state.state == RecordingState.RECORDING:
                    try:
                        recording_state.transition_to(RecordingState.RECORDING_ERROR)
                    except Exception:
                        LOGGER.exception(
                            "telemetry: failed to drive RECORDING→RECORDING_ERROR"
                        )
            if not self._health_log.has_open_event(
                category="recording_branch_saturated", feed_id=snap.feed_id
            ):
                self._health_log.record(
                    severity=HealthSeverity.ERROR,
                    category="recording_branch_saturated",
                    message=(
                        f"Recording queue saturated on {snap.display_name} "
                        f"({snap.queue_depth_recording}/{snap.queue_max_recording})."
                    ),
                    feed_id=snap.feed_id,
                )
        elif rec_streak == 0:
            self._health_log.clear_open_event(
                category="recording_branch_saturated", feed_id=snap.feed_id
            )

        prv_streak = self._preview_saturated_streak.get(snap.feed_id, 0)
        if snap.queue_max_preview > 0 and (
            snap.queue_depth_preview / max(1, snap.queue_max_preview) >= 0.75
        ):
            prv_streak += 1
        else:
            prv_streak = 0
        self._preview_saturated_streak[snap.feed_id] = prv_streak
        if prv_streak == 2:
            feed_state = self.feed_state(snap.feed_id)
            if feed_state is not None and feed_state.state == FeedState.LIVE:
                try:
                    feed_state.transition_to(FeedState.DEGRADED)
                except Exception:
                    LOGGER.exception(
                        "telemetry: failed to drive %s LIVE→DEGRADED", snap.feed_id
                    )

    def _evaluate_feed_health(self, snap: FeedMetricsSnapshot) -> None:
        """Drive the per-feed state machine from observed counters.

        Two heuristics run here:
          - sustained zero source-fps (`FEED_LOST_ZERO_SAMPLES`) → DISCONNECTED.
            Acts as a fallback for sources that never raise a bus ERROR.
          - sustained QOS drops (`DROPPED_BUFFERS_DEGRADED_THRESHOLD`/sec) →
            DEGRADED.

        Health events for `feed_lost` / `feed_recovered` / `feed_degraded`
        are emitted by the state machine's `on_enter` hook (see
        `feed_state.make_feed_state_machine`); the hub does not record them
        directly.
        """
        feed_state = self.feed_state(snap.feed_id)

        if snap.source_fps == 0.0:
            streak = self._zero_fps_streak.get(snap.feed_id, 0) + 1
            self._zero_fps_streak[snap.feed_id] = streak
            holding = snap.feed_id in self._backpressure_hold
            if streak == FEED_LOST_ZERO_SAMPLES or holding:
                self._decide_zero_ingest(snap, feed_state, streak, holding)
            return

        # source_fps > 0
        if self._zero_fps_streak.get(snap.feed_id):
            self._zero_fps_streak[snap.feed_id] = 0
        self._backpressure_hold.pop(snap.feed_id, None)

        if feed_state is None:
            # Legacy recovery path (no state machine registered).
            if self._health_log.has_open_event(
                category="feed_lost", feed_id=snap.feed_id
            ):
                self._health_log.record(
                    severity=HealthSeverity.INFO,
                    category="feed_recovered",
                    message=f"Frames resumed from {snap.display_name}.",
                    feed_id=snap.feed_id,
                )
                self._health_log.clear_open_event(
                    category="feed_lost", feed_id=snap.feed_id
                )
            return

        # State-machine driven recovery + degradation evaluation.
        if snap.dropped_per_sec >= DROPPED_BUFFERS_DEGRADED_THRESHOLD:
            if feed_state.state == FeedState.LIVE:
                feed_state.transition_to(FeedState.DEGRADED)
        else:
            if feed_state.state == FeedState.DEGRADED:
                feed_state.transition_to(FeedState.LIVE)

    def _decide_zero_ingest(
        self,
        snap: FeedMetricsSnapshot,
        feed_state: StateMachine[FeedState] | None,
        streak: int,
        holding: bool,
    ) -> None:
        """No ingest frames for `FEED_LOST_ZERO_SAMPLES` samples: lost source, or back-pressure?

        A full recording queue blocks the shared tee, and the ingest probe
        sits in the path that blocks, so a backed-up recording branch makes
        the ingest read zero too. Rebuilding the feed then fixes nothing (the
        machine is just behind) and adds work, which is how one hiccup used to
        snowball. So while the recording queue is full and the recording
        branch is still producing frames, the stall is held as back-pressure
        (`recording_backpressure` is the operator-visible event) and the feed
        stays as it is. The feed is declared lost only when

        - the queue is NOT full (nothing is holding the pipeline, so the
          source really has stopped), or
        - the queue is full but the recording branch has produced nothing for
          `RECORD_STUCK_SAMPLES` samples (it is wedged, not slow).
        """
        feed_id = snap.feed_id
        backpressured = snap.record_backlog_fraction >= RECORD_BACKPRESSURE_FRACTION
        if backpressured:
            if not holding:
                LOGGER.warning(
                    "telemetry: %s has had no ingest frames for %ds but its recording "
                    "queue is full (%.1f s behind); treating it as back-pressure, not a "
                    "lost source",
                    snap.display_name,
                    streak,
                    snap.record_backlog_seconds,
                )
                self._backpressure_hold[feed_id] = 0
            stuck = self._backpressure_hold[feed_id]
            stuck = stuck + 1 if snap.recording_fps == 0.0 else 0
            self._backpressure_hold[feed_id] = stuck
            if stuck < RECORD_STUCK_SAMPLES:
                return
            LOGGER.warning(
                "telemetry: %s recording queue is full and nothing has been recorded "
                "for %d s; the recording branch looks wedged, declaring the feed lost",
                snap.display_name,
                stuck,
            )
        elif holding:
            LOGGER.warning(
                "telemetry: %s recording queue has drained but no ingest frames have "
                "resumed; declaring the feed lost",
                snap.display_name,
            )
        self._backpressure_hold.pop(feed_id, None)
        self._declare_feed_lost(snap, feed_state, streak)

    def _declare_feed_lost(
        self,
        snap: FeedMetricsSnapshot,
        feed_state: StateMachine[FeedState] | None,
        streak: int,
    ) -> None:
        if feed_state is not None:
            if feed_state.state in {FeedState.LIVE, FeedState.DEGRADED}:
                self._log_lost_context(snap, streak)
                feed_state.transition_to(FeedState.DISCONNECTED)
        elif not self._health_log.has_open_event(category="feed_lost", feed_id=snap.feed_id):
            # Legacy path for hubs without a registered state machine
            # (kept for tests and tooling that exercise the hub
            # directly).
            self._log_lost_context(snap, streak)
            self._health_log.record(
                severity=HealthSeverity.WARNING,
                category="feed_lost",
                message=f"No frames observed from {snap.display_name} for {streak}s.",
                feed_id=snap.feed_id,
            )

    def _log_lost_context(self, snap: FeedMetricsSnapshot, streak: int) -> None:
        """One WARNING line that says what the pipeline and the network looked like.

        A lost feed is either "packets stopped arriving" (camera, cable, Wi-Fi,
        switch) or "packets arrive but the ingest thread is blocked" (see
        docs/NDI_OPEN_BUGS.md section 1). The pipeline half of the answer is
        `src_age_ms` and the recording queue; the network half comes from
        `network_diagnostics.context_for`. Read together, they separate the
        two. This must never raise: it runs on the verdict path.
        """
        with self._lock:
            diagnostics = self._network_diagnostics
        network = "net_diag=off"
        if diagnostics is not None:
            try:
                network = diagnostics.context_for(snap.feed_id)
            except Exception:
                LOGGER.debug("network diagnostics context failed", exc_info=True)
                network = "net_diag=error"
        LOGGER.warning(
            "feed_lost diagnostics feed_id=%s zero_ingest_samples=%d source_fps=%.2f "
            "src_age_ms=%.0f src_gap_max_ms=%.0f qrec=%d/%d qrec_s=%.1f %s",
            snap.feed_id,
            streak,
            snap.source_fps,
            snap.source_age_ms,
            snap.source_gap_max_ms,
            snap.queue_depth_recording,
            snap.queue_max_recording,
            snap.record_backlog_seconds,
            network,
        )

    def _evaluate_recording_backlog(self, snap: FeedMetricsSnapshot) -> None:
        """Warn the operator while recording falls behind live, before the pipeline stalls.

        `recording_behind` (WARNING) opens after `RECORD_BEHIND_STREAK` samples
        with at least `RECORD_BEHIND_WARN_SECONDS` of video waiting in the
        recording queue; `recording_backpressure` (ERROR) opens when the queue
        is full enough that it is holding the live pipeline. Both clear after
        `RECORD_BEHIND_STREAK` samples below `RECORD_BEHIND_CLEAR_SECONDS`, so
        the banner doesn't flap. Neither changes any state machine: a recording
        that is merely behind is still a recording (the §4.4 saturation rule,
        which does end the recording state, is separate and unchanged).
        """
        feed_id = snap.feed_id
        backlog = snap.record_backlog_seconds
        has_time_data = snap.queue_max_time_recording_ms > 0

        recording_state = self._recording_state
        if recording_state is not None:
            from app.core.recording_state import RecordingState  # see `_evaluate_queue_saturation`

            if recording_state.state != RecordingState.RECORDING:
                # Not recording: a queue that fills at startup or around Stop
                # is not a recording problem. Drop any warning left over.
                self._record_behind_streak[feed_id] = 0
                self._record_clear_streak[feed_id] = 0
                self._record_backpressure_streak[feed_id] = 0
                self._health_log.clear_open_event(category="recording_behind", feed_id=feed_id)
                self._health_log.clear_open_event(
                    category="recording_backpressure", feed_id=feed_id
                )
                return

        if has_time_data and backlog >= RECORD_BEHIND_WARN_SECONDS:
            self._record_behind_streak[feed_id] = self._record_behind_streak.get(feed_id, 0) + 1
            self._record_clear_streak[feed_id] = 0
        elif not has_time_data or backlog < RECORD_BEHIND_CLEAR_SECONDS:
            self._record_clear_streak[feed_id] = self._record_clear_streak.get(feed_id, 0) + 1
            self._record_behind_streak[feed_id] = 0
        else:  # between the two levels: neither opening nor clearing
            self._record_behind_streak[feed_id] = 0
            self._record_clear_streak[feed_id] = 0

        if has_time_data and snap.record_backlog_fraction >= RECORD_BACKPRESSURE_FRACTION:
            self._record_backpressure_streak[feed_id] = (
                self._record_backpressure_streak.get(feed_id, 0) + 1
            )
        else:
            self._record_backpressure_streak[feed_id] = 0

        if self._record_behind_streak.get(feed_id, 0) >= RECORD_BEHIND_STREAK and not (
            self._health_log.has_open_event(category="recording_behind", feed_id=feed_id)
        ):
            self._health_log.record(
                severity=HealthSeverity.WARNING,
                category="recording_behind",
                message=(
                    f"Recording is {backlog:.1f} s behind live on {snap.display_name} "
                    f"(this machine can't keep up with the video)."
                ),
                feed_id=feed_id,
            )
        if self._record_backpressure_streak.get(feed_id, 0) >= RECORD_BEHIND_STREAK and not (
            self._health_log.has_open_event(category="recording_backpressure", feed_id=feed_id)
        ):
            self._health_log.record(
                severity=HealthSeverity.ERROR,
                category="recording_backpressure",
                message=(
                    f"Recording queue full on {snap.display_name} ({backlog:.1f} s behind): "
                    f"live video may stall until it catches up."
                ),
                feed_id=feed_id,
            )
        if self._record_clear_streak.get(feed_id, 0) >= RECORD_BEHIND_STREAK:
            self._health_log.clear_open_event(category="recording_behind", feed_id=feed_id)
            self._health_log.clear_open_event(category="recording_backpressure", feed_id=feed_id)

    def _log_disk_snapshot(self) -> None:
        """Sample disk usage and emit one INFO log line."""
        sampler = self._disk_sampler
        if sampler is None:
            return
        snap = sampler.sample()
        with self._lock:
            self._latest_disk_snapshot = snap
        if not snap.available:
            LOGGER.info("telemetry disk path=%s available=false", snap.path or "?")
            return
        free_gb = snap.free_bytes / (1024.0 ** 3)
        total_gb = snap.total_bytes / (1024.0 ** 3)
        LOGGER.info(
            "telemetry disk path=%s free_gb=%.2f total_gb=%.2f write_mb_s=%.2f",
            snap.path,
            free_gb,
            total_gb,
            snap.write_mb_s_estimate,
        )
        self._evaluate_disk_health(snap)
        self._evaluate_disk_throughput(snap)

    def _evaluate_disk_throughput(self, snap: DiskSnapshot) -> None:
        """Phase 10.D: emit `disk_slow` when sustained write rate exceeds
        the configured `disk_budget_mb_s`.

        Streak-based: fires when the over-budget run hits
        `DISK_SLOW_STREAK_THRESHOLD` consecutive samples (default 3),
        clears as soon as one sample is back at-or-below budget.
        Mirrors the pattern in `_evaluate_queue_saturation` so the
        operator sees a steady state, not flapping events.

        The `recording_branch_saturated` event already covers a
        wedged splitmuxsink at the queue level — `disk_slow` is
        separate so the JSONL log distinguishes "the disk is too
        slow" from "this feed's recording queue is full." They can
        co-occur (saturation is often *caused* by slow disk).
        """
        budget = self._disk_budget_mb_s
        if budget is None or budget <= 0:
            return
        if not snap.available:
            return
        over_budget = snap.write_mb_s_estimate >= budget
        if over_budget:
            self._disk_slow_streak += 1
        else:
            self._disk_slow_streak = 0
        if self._disk_slow_streak == DISK_SLOW_STREAK_THRESHOLD:
            if not self._health_log.has_open_event(
                category="disk_slow", feed_id=None
            ):
                self._health_log.record(
                    severity=HealthSeverity.WARNING,
                    category="disk_slow",
                    message=(
                        f"Disk write rate {snap.write_mb_s_estimate:.1f} MB/s "
                        f"exceeds budget {budget:.1f} MB/s on {snap.path}."
                    ),
                    metadata={
                        "path": snap.path,
                        "write_mb_s": round(snap.write_mb_s_estimate, 3),
                        "budget_mb_s": round(budget, 3),
                        "streak": self._disk_slow_streak,
                    },
                )
        elif self._disk_slow_streak == 0 and self._health_log.has_open_event(
            category="disk_slow", feed_id=None
        ):
            self._health_log.clear_open_event(
                category="disk_slow", feed_id=None
            )

    def _evaluate_disk_health(self, snap: DiskSnapshot) -> None:
        """Emit a health event when free disk space drops below the threshold.

        Two tiers (Phase 10.C):

        - `disk_low` (WARNING) — free fraction < `DISK_LOW_FRACTION`.
        - `disk_critical` (ERROR) — free fraction < `DISK_CRITICAL_FRACTION`
          OR free bytes < `DISK_CRITICAL_MIN_FREE_BYTES`. The byte
          floor catches very large disks where 5% is still many GB
          but 0.5% might be < 1GB — recording will hit ENOSPC soon
          regardless of percentage.

        Critical implies low (the lower threshold is strictly more
        free space than the critical threshold), so the disk_low
        marker is also held open while critical is open.
        """
        if snap.total_bytes <= 0:
            return
        fraction_free = snap.free_bytes / snap.total_bytes
        is_low = fraction_free < DISK_LOW_FRACTION
        is_critical = (
            fraction_free < DISK_CRITICAL_FRACTION
            or snap.free_bytes < DISK_CRITICAL_MIN_FREE_BYTES
        )

        if is_low:
            if not self._health_log.has_open_event(category="disk_low", feed_id=None):
                self._health_log.record(
                    severity=HealthSeverity.WARNING,
                    category="disk_low",
                    message=(
                        f"Disk free space is {fraction_free * 100:.1f}% on {snap.path}."
                    ),
                    metadata={
                        "path": snap.path,
                        "free_bytes": snap.free_bytes,
                        "total_bytes": snap.total_bytes,
                    },
                )
        elif self._health_log.has_open_event(category="disk_low", feed_id=None):
            self._health_log.record(
                severity=HealthSeverity.INFO,
                category="disk_recovered",
                message=f"Disk free space recovered to {fraction_free * 100:.1f}%.",
                metadata={"path": snap.path},
            )
            self._health_log.clear_open_event(category="disk_low", feed_id=None)

        if is_critical:
            if not self._health_log.has_open_event(
                category="disk_critical", feed_id=None
            ):
                free_gb = snap.free_bytes / (1024.0 ** 3)
                self._health_log.record(
                    severity=HealthSeverity.ERROR,
                    category="disk_critical",
                    message=(
                        f"Disk space critically low: {fraction_free * 100:.1f}% "
                        f"({free_gb:.2f} GB free) on {snap.path}."
                    ),
                    metadata={
                        "path": snap.path,
                        "free_bytes": snap.free_bytes,
                        "total_bytes": snap.total_bytes,
                    },
                )
        elif self._health_log.has_open_event(
            category="disk_critical", feed_id=None
        ):
            self._health_log.clear_open_event(
                category="disk_critical", feed_id=None
            )
