"""Give NDI frames evenly spaced times.

The Zowietek POVZoom cameras stamp their NDI *timestamp* in steps of about
10 ms, so at 60 fps the frame times `ndisrc` makes from it are about 10, 21 or
31 ms apart, and the ingest `videorate` used to drop a few real frames every
second and repeat others in their place (about 5% of a recording).

`FrameClock` gives each frame the next slot of a steady clock instead. The
clock's slot length and position slowly follow the receiver's own frame times,
so video stays on the receiver's clock, with its audio and the other cameras,
but evenly spaced. Where the camera skipped a frame, the clock skips a slot, so
the recording repeats a frame there, as it must at a fixed rate. Last, each time
is put on a slot of the output frame rate, so `videorate` passes the frames
through one for one.

The camera's NDI *timecode* does not set the timing. It was tried first: on the
POVZoom cameras one frame in about 117 carries a timecode 9 to 17 ms late, which
switched timecode spacing off about every 2 s (docs/NDI_OPEN_BUGS.md section 9).
It only says where the camera skipped a frame, so the repeat goes right there;
from the receiver times alone the clock can tell only some 20 frames later.
`FrameTimingCapture` records it, for judging a camera's timing.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
from pathlib import Path
import queue
import statistics
import threading
import time
from typing import Any

LOGGER = logging.getLogger(__name__)

# Caps naming the `ReferenceTimestampMeta` that carries the NDI timecode on
# every buffer from `ndisrc` (gst-plugins-rs).
TIMECODE_META_CAPS = "timestamp/x-ndi-timecode"

# Frames left alone after connecting (3 s at 60 fps). The receiver's own times
# are still settling then: measured, 1 s of video spanned 0.6 s of them.
STARTUP_FRAMES = 180
# Receiver times used to lock the clock (2 s at 60 fps), after the start-up wait.
LOCK_FRAMES = 120
# A frame source is locked only when its receiver times stay this close to a
# straight line (standard deviation, as a share of a frame). The POVZoom
# cameras' 10 ms steps give about 0.3; a sender with a varying frame rate more.
LOCK_MAX_SCATTER = 0.6
# How quickly the clock follows the receiver's times, in frames (2 s at 60 fps).
# Their slow wander (measured up to about 25 ms over 20 s) is followed to within
# a few milliseconds. Slower makes that wander look like missing frames.
FOLLOW_FRAMES = 120
# The clock's corrections are averaged over this many frames first, so the
# receiver times' scatter (about 5 ms) moves a frame by about a tenth of a
# millisecond at most: near one of `videorate`'s slot edges, a few tenths are
# enough to make it drop one frame and repeat the next. Much more averaging
# makes the clock follow too late.
SMOOTH_FRAMES = 8
# Frames over which the receiver times must sit a whole number of frames from
# the clock, on average, before it decides frames went missing (or came late).
SLIP_FRAMES = 30
# How close to a whole number of frames that must be, as a share of a frame.
# Anything nearer half a frame is the camera's timing shifting (measured: 14 ms
# at once), which the clock follows smoothly: slipping a slot for it left the
# clock half a frame off the other way, and it slipped back and forth.
SLIP_TOLERANCE = 0.3
# Two frames in a row this far from the clock are a gap or a jump in time: up
# to MAX_SLIP_FRAMES missing frames are skipped slot by slot; more, or time
# going back (the stream restarted), and the clock lets go and locks again. One
# such frame alone is only a late or early frame, and takes its slot.
JUMP_NS = 100_000_000
# Missing frames are skipped one slot each up to this many (2 s at 60 fps);
# more is a jump in time. Measured: a POVZoom camera sent nothing for 42 frames
# (700 ms) and carried on exactly where its clock said, timecode and all.
MAX_SLIP_FRAMES = 120
# A frame the camera skipped shows in its timecode at once: a step of a whole
# number of frames, two or more, then a step of one, each to within this share
# of a frame (measured: 2.00 to 2.07, then 0.93 to 1.00). One frame's timecode
# coming late, which the POVZoom cameras do about every 2 s, gives steps like
# 1.6 then 0.7 or 0.3, and is ignored. The receiver times must agree: over the
# two frames they must have jumped ahead of where they sat against the clock by
# at least half a frame per frame skipped.
TIMECODE_STEP_TOLERANCE = 0.25
# The timecode is used only when its frame period, measured while locking, is
# within this share of the receiver times' (POVZoom: 0.2% apart; the 47800's
# timecode runs at a tenth of real speed).
TIMECODE_RATE_TOLERANCE = 0.02
# Spaced frames are put on slots of the output frame rate, which `videorate`
# steps by too: whatever its starting point, the frames then sit at one fixed
# place in its slots. A frame moves to a slot further on (or back) only when
# the clock is this share of a slot past the halfway point. Without it, the
# clock's slow wander back and forth across one of `videorate`'s slot edges
# made it drop a frame and repeat another each time (measured: about one pair
# every 15 s per camera, as many as the frames the cameras never sent).
GRID_HYSTERESIS = 0.25
# More slips than this within SLIP_LIMIT_FRAMES means the frames are not evenly
# timed after all: the clock lets go and the frames keep the receiver's times.
SLIP_LIMIT = 6
SLIP_LIMIT_FRAMES = 600
# Used by `_keep_order`: a step back of more than twice this is the stream
# itself restarting, and is followed rather than held.
MAX_SHIFT_NS = 50_000_000
# A repeating message is logged at most this often per camera, with a count of
# how often it happened since. The telemetry counters see every occurrence.
LOG_INTERVAL_SECONDS = 60.0
# A timing capture's writer closes its file once no frame has come for this long
# (the pipeline was torn down before the capture's time was up).
CAPTURE_IDLE_SECONDS = 5.0


class FrameTimingCapture:
    """Write each frame's times to a CSV file for the first few seconds of a feed.

    `[media] ndi_timing_capture_seconds`. The columns are the frame's number,
    when it reached the probe (`time.monotonic_ns`), the receiver's time, the
    NDI timecode (empty when missing), the time it left with, and whether the
    spacer set that time. It is the raw material for judging a camera's timing
    (docs/NDI_OPEN_BUGS.md section 9).

    `record` runs on the streaming thread and only queues a tuple; a writer
    thread does the file work, so the disk never holds up a frame.
    """

    HEADER = "frame,arrival_ns,pts_ns,timecode_ns,out_ns,spaced\n"

    def __init__(self, path: Path, seconds: float) -> None:
        self.path = Path(path)
        self._limit_ns = int(seconds * 1_000_000_000)
        self._first_arrival_ns: int | None = None
        self._count = 0
        self._done = False
        self._rows: queue.SimpleQueue[tuple[Any, ...] | None] = queue.SimpleQueue()
        self._writer: threading.Thread | None = None

    @property
    def done(self) -> bool:
        return self._done

    def record(
        self,
        arrival_ns: int,
        pts_ns: int,
        timecode_ns: int | None,
        out_ns: int,
        spaced: bool,
    ) -> None:
        if self._done:
            return
        if self._first_arrival_ns is None:
            self._first_arrival_ns = arrival_ns
            self._writer = threading.Thread(
                target=self._write, name=f"frame-timing-{self.path.stem}", daemon=True
            )
            self._writer.start()
        elif arrival_ns - self._first_arrival_ns > self._limit_ns:
            self.close()
            return
        self._rows.put((self._count, arrival_ns, pts_ns, timecode_ns, out_ns, spaced))
        self._count += 1

    def close(self) -> None:
        """Stop recording; the writer finishes what is queued and closes the file."""
        if not self._done:
            self._done = True
            self._rows.put(None)

    def join(self, timeout: float | None = None) -> None:
        """Wait for the writer thread (tests)."""
        if self._writer is not None:
            self._writer.join(timeout)

    def _write(self) -> None:
        written = 0
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("w", encoding="ascii", newline="") as out:
                out.write(self.HEADER)
                finished = False
                while not finished:
                    try:
                        rows = [self._rows.get(timeout=CAPTURE_IDLE_SECONDS)]
                    except queue.Empty:
                        break
                    try:
                        while True:
                            rows.append(self._rows.get_nowait())
                    except queue.Empty:
                        pass
                    for row in rows:
                        if row is None:
                            finished = True
                            continue
                        frame, arrival, pts, timecode, out_ns, spaced = row
                        out.write(
                            f"{frame},{arrival},{pts},"
                            f"{'' if timecode is None else timecode},{out_ns},{int(spaced)}\n"
                        )
                        written += 1
                    out.flush()
        except OSError:
            LOGGER.exception("frame timing capture failed writing %s", self.path)
            return
        finally:
            self._done = True
        LOGGER.info("frame timing capture: wrote %d frames to %s", written, self.path)


class FrameClock:
    """Gives a camera's frames evenly spaced times. One instance per pipeline build.

    Each frame takes the next slot of a steady clock. The clock's slot length
    and position follow the receiver's own frame times slowly, so video stays
    with its audio and with the other cameras, but the receiver times' 10 ms
    steps never reach `videorate`. Where the camera skipped frames (its
    timecode says so at the next frame; failing that, the receiver times stay
    a whole frame or more ahead of the clock), the clock skips that many slots:
    a repeat in the recording, as there should be. After a jump in time (more
    than MAX_SLIP_FRAMES missing, or time going back), the frames keep the
    receiver's times while the clock locks again.

    With `output_fps` (the rate `videorate` makes), each frame's time is then
    put on a slot of that rate, the one after the last frame's unless the clock
    is more than half a slot plus GRID_HYSTERESIS away from it. So `videorate`
    repeats a frame only where the camera's rate needs it, and drops none for
    the clock's wander.

    Frames keep the receiver's times for the first 3 s after connecting, while
    the clock locks (2 s more), and for good if the receiver times are not even
    enough to lock to (a sender with a varying frame rate).

    With `enabled=False` it changes no time but still counts frames and feeds
    `capture`, so a camera's timing can be recorded with spacing turned off.

    Not thread-safe: it is driven by a pad probe on the camera's one streaming
    thread. `counters()` may be read from another thread; each value is a plain
    int, so a reader sees a slightly stale but never a torn value.
    """

    def __init__(
        self,
        feed_id: str,
        *,
        enabled: bool = True,
        output_fps: float | None = None,
        capture: FrameTimingCapture | None = None,
        clock: Callable[[], float] = time.monotonic,
        ns_clock: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self._feed_id = feed_id
        self._enabled = enabled
        self._grid_period = 1e9 / output_fps if output_fps else 0.0
        self._capture = capture
        self._clock = clock
        self._ns_clock = ns_clock
        self._meta_caps: Any | None = None
        # Counters (telemetry).
        self._frames = 0
        self._spaced_frames = 0
        self._stops = 0
        self._slips = 0
        # Logging: last time per message, and how often it happened since.
        self._logged_at: dict[str, float] = {}
        self._unlogged: dict[str, int] = {}
        self._said_uneven = False
        # Locking.
        self._startup_left = STARTUP_FRAMES
        self._history: list[int] = []
        self._timecode_steps: list[int] = []  # timecode steps seen while locking
        # The camera's timecode: the last frame's, its frame period (0: not
        # used), and a long step waiting for the next frame to confirm it.
        self._last_timecode: int | None = None
        self._timecode_period = 0.0
        self._timecode_gap = 0
        self._timecode_gap_error = 0.0  # the long step's frame: its error
        self._timecode_gap_base = 0.0  # the clock's average error before it
        # The clock, while locked.
        self._locked = False
        self._period = 0.0
        self._next = 0.0
        self._kp = 2.0 / FOLLOW_FRAMES
        self._ki = 1.0 / (FOLLOW_FRAMES * FOLLOW_FRAMES)
        self._smoothed_error = 0.0
        self._recent: list[float] = []
        self._recent_sum = 0.0
        self._slip_frames: list[int] = []
        self._far_off = False  # the last frame was JUMP_NS or more from its slot
        # The output rate's slots: where slot 0 is, and the last frame's slot
        # (None until the first frame after locking).
        self._grid_base = 0.0
        self._grid_slot: int | None = None
        self._grid_skip = 0  # slots the clock just skipped (or went back)
        # Keeping time moving forward across a change of method.
        self._last_out_ns: int | None = None
        self._last_was_changed = False
        self._last_was_spaced = False

    @property
    def active(self) -> bool:
        """True while frames take their times from the clock."""
        return self._locked

    @property
    def period_ns(self) -> float:
        """The clock's current slot length (0 while not locked)."""
        return self._period if self._locked else 0.0

    def counters(self) -> dict[str, int]:
        """Cumulative counts for the per-second telemetry line.

        `spacer_frames`: frames seen. `spacer_spaced`: frames whose time the
        clock set. `spacer_stops`: times the clock let go (a jump in time, or
        frame times it could not follow). `spacer_slips`: slots skipped for
        missing frames (or gone back for frames that came late).
        """
        return {
            "spacer_frames": self._frames,
            "spacer_spaced": self._spaced_frames,
            "spacer_stops": self._stops,
            "spacer_slips": self._slips,
        }

    def apply(self, buffer: Any, gst_module: Any) -> None:
        """Re-time a `Gst.Buffer` in place. Called from a pad probe.

        Writes `buffer.pts` directly; `GSTREAMER_INVARIANTS.md` section 15 says
        what makes that safe.
        """
        pts = buffer.pts
        if pts == gst_module.CLOCK_TIME_NONE:
            return
        capture = self._capture
        arrival_ns = self._ns_clock() if capture is not None else 0
        timecode = None
        if self._enabled or capture is not None:
            if self._meta_caps is None:
                self._meta_caps = gst_module.Caps.from_string(TIMECODE_META_CAPS)
            meta = buffer.get_reference_timestamp_meta(self._meta_caps)
            timecode = None if meta is None else meta.timestamp
        spaced = self.space(pts, timecode)
        if spaced != pts:
            buffer.pts = spaced
        if capture is not None:
            capture.record(arrival_ns, pts, timecode, spaced, self._last_was_spaced)
            if capture.done:
                self._capture = None

    def space(self, pts_ns: int, timecode_ns: int | None = None) -> int:
        """Return the time this frame should carry, often `pts_ns` unchanged."""
        self._frames += 1
        self._last_was_spaced = False
        if not self._enabled:
            return pts_ns
        timecode_step = None
        if timecode_ns is not None and self._last_timecode is not None:
            timecode_step = timecode_ns - self._last_timecode
        self._last_timecode = timecode_ns
        out = pts_ns
        spaced = False
        if self._startup_left > 0:
            self._startup_left -= 1
        elif self._locked:
            followed = self._follow(pts_ns, timecode_step)
            if followed is not None:
                out, spaced = self._on_grid(followed), True
            else:
                # It let go: this frame starts the new lock.
                self._try_lock(pts_ns, timecode_step)
        else:
            self._try_lock(pts_ns, timecode_step)
        if spaced:
            self._spaced_frames += 1
            self._last_was_spaced = True
        return self._keep_order(pts_ns, out, spaced)

    def _try_lock(self, pts_ns: int, timecode_step: int | None) -> None:
        """Collect receiver times; lock once they lie close to a straight line."""
        history = self._history
        if history and pts_ns < history[-1] - JUMP_NS:
            # Time went back: the stream restarted. (Two frames can share a
            # receiver time, or swap, when its 10 ms steps catch both.)
            history.clear()
            self._timecode_steps.clear()
        history.append(pts_ns)
        if timecode_step is not None and len(history) > 1:
            self._timecode_steps.append(timecode_step)
        if len(history) < LOCK_FRAMES:
            return
        count = len(history)
        mean_index = (count - 1) / 2.0
        base = history[0]
        mean_time = statistics.fmean(t - base for t in history)
        spread = sum((i - mean_index) ** 2 for i in range(count))
        slope = sum((i - mean_index) * (t - base - mean_time) for i, t in enumerate(history)) / spread
        scatter = statistics.pstdev(
            t - base - (mean_time + slope * (i - mean_index)) for i, t in enumerate(history)
        )
        history.clear()
        timecode_steps, self._timecode_steps = self._timecode_steps, []
        if slope <= 0 or scatter > LOCK_MAX_SCATTER * slope:
            if not self._said_uneven:
                self._said_uneven = True
                why = (
                    "do not move forward"
                    if slope <= 0
                    else f"are too uneven to space (scatter {scatter / 1e6:.1f} ms)"
                )
                LOGGER.info(
                    "frame spacing: %s frame times %s; keeping the receiver's frame times",
                    self._feed_id,
                    why,
                )
            return
        self._locked = True
        self._period = slope
        # The clock's slot for the next frame: one after the fitted line's last.
        self._next = base + mean_time + slope * (count - 1 - mean_index) + slope
        self._grid_slot = None
        self._grid_skip = 0
        self._timecode_period = 0.0
        if len(timecode_steps) >= count // 2:
            timecode_period = statistics.median(timecode_steps)
            if abs(timecode_period - slope) <= TIMECODE_RATE_TOLERANCE * slope:
                self._timecode_period = float(timecode_period)
        self._restart_following()
        self._log(
            "lock",
            "frame spacing: %s locked to %.3f ms per frame (%.3f fps); "
            "skipped frames found by %s",
            self._feed_id,
            slope / 1e6,
            1e9 / slope,
            "the camera's timecode" if self._timecode_period else "the receiver times only",
        )

    def _follow(self, pts_ns: int, timecode_step: int | None) -> int | None:
        """This frame's slot on the clock, or None when the clock let go."""
        period = self._period
        slot = self._next
        error = pts_ns - slot
        if abs(error) >= JUMP_NS:
            if not self._far_off:
                # Wait for the next frame to say whether time really jumped.
                self._far_off = True
                self._next = slot + period
                return round(slot)
            self._far_off = False
            frames = round(error / period)
            if 0 < frames <= MAX_SLIP_FRAMES:
                return self._slip(frames, slot, pts_ns)
            # Locking again from fresh frames places the clock better than
            # this one frame would.
            self._let_go("jump", f"time jumped {error / 1e6:+.0f} ms")
            return None
        self._far_off = False
        skipped = self._timecode_skipped(timecode_step, error)
        if skipped:
            return self._slip(skipped, slot, pts_ns)
        recent = self._recent
        recent.append(error)
        self._recent_sum += error
        if len(recent) > SLIP_FRAMES:
            self._recent_sum -= recent.pop(0)
        if (
            len(recent) == SLIP_FRAMES
            and abs(self._recent_sum / SLIP_FRAMES) >= (1 - SLIP_TOLERANCE) * period
        ):
            # The receiver times have sat about a frame or more away from the
            # clock. How many frames: the latest few say best (an old gap is
            # diluted in the average).
            latest = statistics.median(recent[-8:])
            frames = round(latest / period)
            if frames and abs(latest - frames * period) <= SLIP_TOLERANCE * period:
                return self._slip(frames, slot, pts_ns)
        return self._advance(slot, error)

    def _timecode_skipped(self, timecode_step: int | None, error: float) -> int:
        """Frames the timecode says the camera skipped just before the last frame.

        Decided one frame late: the step after a long one says whether frames
        were skipped (about one frame) or one timecode came late (short).
        """
        timecode_period = self._timecode_period
        gap, self._timecode_gap = self._timecode_gap, 0
        if not timecode_period or timecode_step is None:
            return 0
        steps = timecode_step / timecode_period
        whole = round(steps)
        if abs(steps - whole) > TIMECODE_STEP_TOLERANCE:
            return 0
        if gap:
            jump = (self._timecode_gap_error + error) / 2 - self._timecode_gap_base
            if whole == 1 and jump >= gap * self._period / 2:
                return gap
            return 0
        if 2 <= whole <= MAX_SLIP_FRAMES + 1:
            recent = self._recent
            self._timecode_gap = whole - 1
            self._timecode_gap_error = error
            self._timecode_gap_base = self._recent_sum / len(recent) if recent else 0.0
        return 0

    def _advance(self, slot: float, error: float) -> int:
        """Give this frame `slot`, then move the clock on by one slot."""
        period = self._period
        limited = max(-period / 2, min(period / 2, error))
        self._smoothed_error += (limited - self._smoothed_error) / SMOOTH_FRAMES
        self._next = slot + period + self._kp * self._smoothed_error
        self._period = period + self._ki * self._smoothed_error
        return round(slot)

    def _on_grid(self, time_ns: int) -> int:
        """Put a time the clock gave on a slot of the output rate."""
        period = self._grid_period
        if not period:
            return time_ns
        if self._grid_slot is None:
            # The first frame since locking places the slots.
            self._grid_base = float(time_ns)
            self._grid_slot = 0
            return time_ns
        position = (time_ns - self._grid_base) / period
        # A slot the clock skipped for a missing frame is skipped here too, so
        # the repeat lands where the frame is missing; the hysteresis band
        # would otherwise move it to wherever the clock next drifts out.
        slot = self._grid_slot + 1 + self._grid_skip
        self._grid_skip = 0
        if abs(position - slot) > 0.5 + GRID_HYSTERESIS:
            # Frames missing, or the camera's rate is not the output's: move
            # by whole slots (`videorate` repeats a frame, or drops one).
            slot = round(position)
        self._grid_slot = slot
        return round(self._grid_base + slot * period)

    def _slip(self, frames: int, slot: float, pts_ns: int) -> int | None:
        """Skip `frames` slots (frames went missing), or go back (negative)."""
        self._slips += abs(frames)
        slips = self._slip_frames
        slips.append(self._frames)
        while slips and slips[0] < self._frames - SLIP_LIMIT_FRAMES:
            slips.pop(0)
        if len(slips) > SLIP_LIMIT:
            self._let_go("uneven", "frame times keep moving away from an even clock")
            return None
        if frames > 0:
            self._log(
                "missing",
                "frame spacing: %s skipped %d slot(s) for frames the camera did not send",
                self._feed_id,
                frames,
            )
        else:
            self._log(
                "extra",
                "frame spacing: %s went back %d slot(s): frames came later than its clock",
                self._feed_id,
                -frames,
            )
        slot += frames * self._period
        self._grid_skip += frames
        self._restart_following()
        return self._advance(slot, pts_ns - slot)

    def _restart_following(self) -> None:
        """Forget the errors seen so far: the clock was just placed afresh."""
        self._smoothed_error = 0.0
        self._recent = []
        self._recent_sum = 0.0
        self._far_off = False
        self._timecode_gap = 0

    def _let_go(self, key: str, reason: str) -> None:
        """Back to the receiver's times; lock again from the next frames."""
        self._stops += 1
        self._locked = False
        self._history = []
        self._slip_frames = []
        self._far_off = False
        self._log(
            key,
            "frame spacing: %s back to the receiver's frame times: %s",
            self._feed_id,
            reason,
        )

    def _keep_order(self, pts_ns: int, out_ns: int, spaced: bool) -> int:
        """Stop a change of method from making time step backwards.

        Only frames at or just after a re-timed one are touched, so a camera
        that is never locked gets the receiver's times exactly. A step back of
        more than twice MAX_SHIFT_NS is the stream itself restarting.
        """
        last = self._last_out_ns
        if (
            last is not None
            and (spaced or self._last_was_changed)
            and last - 2 * MAX_SHIFT_NS <= out_ns <= last
        ):
            out_ns = last + 1
        self._last_was_changed = spaced or out_ns != pts_ns
        self._last_out_ns = out_ns
        return out_ns

    def _log(self, key: str, message: str, *args: object) -> None:
        """Log at most once a minute per message; say how often it happened since."""
        now = self._clock()
        self._unlogged[key] = self._unlogged.get(key, 0) + 1
        if now - self._logged_at.get(key, float("-inf")) < LOG_INTERVAL_SECONDS:
            return
        count = self._unlogged.pop(key)
        self._logged_at[key] = now
        if count > 1:
            LOGGER.info(message + " (%d times since the last such message)", *args, count)
        else:
            LOGGER.info(message, *args)
