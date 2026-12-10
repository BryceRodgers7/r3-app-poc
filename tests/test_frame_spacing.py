"""Giving NDI frames evenly spaced times (`app/media/frame_spacing.py`).

The made-up camera here behaves like the measured POVZoom cameras: receiver
times that scatter by some 15 ms and only move in 10 ms steps, and an even
timecode (recorded by a timing capture, not used for timing).
"""

from __future__ import annotations

import math
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from app.config.settings import AppSettings
from app.core.models import FeedDefinition
from app.core.telemetry import FeedMetrics
from app.media.frame_spacing import (
    GRID_HYSTERESIS,
    LOCK_FRAMES,
    SLIP_FRAMES,
    STARTUP_FRAMES,
    TIMECODE_META_CAPS,
    FrameClock,
    FrameTimingCapture,
)
from app.media.ndi_receiver import NDIReceiver
from app.media.pipeline_manager import PipelineManager
from app.media.source_factory import build_source_for_feed


def _load_gst() -> object | None:
    try:
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
    except (ImportError, ValueError):
        return None
    Gst.init(None)
    return Gst


_GST = _load_gst()
_HAS_NDISRC = _GST is not None and _GST.ElementFactory.find("ndisrc") is not None

MS = 1_000_000
SECOND = 1000 * MS
PERIOD = SECOND // 60
STEP = 10 * MS
EPOCH = 1_785_000_000 * SECOND  # a time-of-day timecode
START = 5 * SECOND  # receiver time of frame 0
WARM = STARTUP_FRAMES + LOCK_FRAMES  # frames before the clock locks


def _coarse(time_ns: int) -> int:
    return time_ns // STEP * STEP


def _receiver_time(i: int) -> int:
    scatter = (i * 7919) % 31 * MS // 2  # repeatable, 0 to 15 ms
    return _coarse(START + i * PERIOD + scatter)


def _camera(frames: int, *, first: int = 0, timecode_base: int = EPOCH):
    """`(receiver time, timecode)` for each frame."""
    return [
        (_receiver_time(i), timecode_base + i * PERIOD)
        for i in range(first, first + frames)
    ]


def _times(frames: int, *, first: int = 0) -> list[int]:
    """Receiver times only."""
    return [pts for pts, _ in _camera(frames, first=first)]


def _clock(**kwargs) -> FrameClock:
    """A clock as the NDI chain builds it: frames put on 60 fps slots."""
    return FrameClock("cam", output_fps=60.0, **kwargs)


def _run(clock: FrameClock, times: list[int]) -> list[int]:
    return [clock.space(pts) for pts in times]


def _run_camera(clock: FrameClock, frames) -> list[int]:
    """Run `(receiver time, timecode)` pairs."""
    return [clock.space(pts, timecode) for pts, timecode in frames]


def _gaps(times: list[int]) -> list[int]:
    return [later - earlier for earlier, later in zip(times, times[1:])]


def _odd_gaps(times: list[int], period: float = PERIOD) -> list[tuple[int, int]]:
    """`(index, gap)` for each gap more than 0.3 ms off `period`."""
    return [
        (i, gap) for i, gap in enumerate(_gaps(times)) if abs(gap - period) > 0.3 * MS
    ]


class SpacingTests(unittest.TestCase):
    def test_coarse_times_come_out_evenly_spaced(self) -> None:
        times = _times(1800)
        out = _run(_clock(), times)
        received = _gaps(times)
        self.assertGreater(max(received) - min(received), 15 * MS)
        self.assertEqual(_odd_gaps(out[WARM:]), [])

    def test_the_receivers_times_are_kept_on_average(self) -> None:
        # Audio and the other cameras stay on the receiver's clock.
        times = _times(1800)
        out = _run(_clock(), times)
        shift = [new - pts for new, pts in zip(out, times)][WARM:]
        self.assertLess(abs(sum(shift) / len(shift)), 1 * MS)
        self.assertLess(max(map(abs, shift)), 20 * MS)

    def test_nothing_changes_until_the_clock_has_locked(self) -> None:
        times = _times(WARM)
        clock = _clock()
        self.assertEqual(_run(clock, times), times)
        self.assertTrue(clock.active)
        self.assertAlmostEqual(clock.period_ns, PERIOD, delta=0.05 * MS)

    def test_receiver_times_still_settling_at_connect_are_waited_out(self) -> None:
        # Measured: right after connecting, receiver time runs slow for a bit.
        times = _times(600)
        for i in range(STARTUP_FRAMES):
            times[i] = START + i * PERIOD * 6 // 10
        clock = _clock()
        active = []
        for pts in times:
            clock.space(pts)
            active.append(clock.active)
        self.assertEqual(active.index(True), WARM - 1)
        self.assertTrue(all(active[WARM:]))

    def test_one_late_or_early_frame_changes_nothing(self) -> None:
        # The lesson of the timecode version: one odd frame must not stop it.
        for shift in (30 * MS, -30 * MS, 400 * MS, -400 * MS):
            with self.subTest(shift_ms=shift // MS):
                times = _times(900)
                times[600] += shift
                clock = _clock()
                out = _run(clock, times)
                self.assertEqual(_odd_gaps(out[WARM:]), [])
                self.assertEqual(clock.counters()["spacer_slips"], 0)
                self.assertEqual(clock.counters()["spacer_stops"], 0)

    def test_a_skipped_frame_is_repeated_where_the_camera_skipped_it(self) -> None:
        # The timecode shows the gap at once; the next frame confirms it.
        # Measured: one camera sent nothing for 42 frames, another for 20.
        for missing in (1, 2, 12, 42, 100):
            with self.subTest(missing=missing):
                frames = _camera(1200)
                del frames[600 : 600 + missing]
                clock = _clock()
                out = _run_camera(clock, frames)
                odd = _odd_gaps(out[WARM:])
                self.assertEqual(len(odd), 1, odd)
                index, gap = odd[0]
                self.assertEqual(WARM + index, 600)  # between frames 600 and 601
                self.assertAlmostEqual(gap, (missing + 1) * PERIOD, delta=0.3 * MS)
                self.assertEqual(clock.counters()["spacer_slips"], missing)

    def test_the_repeat_lands_at_the_gap_wherever_the_slots_sit(self) -> None:
        # The receiver times move 10 ms earlier first, which the clock follows
        # while the output slots stay put (within GRID_HYSTERESIS of it).
        for shift in (10 * MS, -10 * MS):
            with self.subTest(shift_ms=shift // MS):
                frames = _camera(1500)
                frames = [
                    (pts - shift * min(1.0, max(0.0, (i - 400) / 200)), timecode)
                    for i, (pts, timecode) in enumerate(frames)
                ]
                frames = [(round(pts), timecode) for pts, timecode in frames]
                del frames[1000]
                clock = _clock()
                out = _run_camera(clock, frames)
                odd = _odd_gaps(out[WARM:])
                self.assertEqual([WARM + index for index, _ in odd], [1000])
                self.assertAlmostEqual(odd[0][1], 2 * PERIOD, delta=0.3 * MS)

    def test_a_late_timecode_is_not_a_skipped_frame(self) -> None:
        # The POVZoom cameras, about every 2 s: one timecode 9 to 17 ms late,
        # sometimes the next a little late too (measured steps 1.6 then 0.7).
        for late, next_late in ((10 * MS, 0), (16 * MS, 0), (10 * MS, 5 * MS)):
            with self.subTest(late_ms=late // MS, next_late_ms=next_late // MS):
                frames = _camera(1200)
                pts, timecode = frames[600]
                frames[600] = (pts, timecode + late)
                pts, timecode = frames[601]
                frames[601] = (pts, timecode + next_late)
                clock = _clock()
                out = _run_camera(clock, frames)
                self.assertEqual(_odd_gaps(out[WARM:]), [])
                self.assertEqual(clock.counters()["spacer_slips"], 0)

    def test_a_timecode_jump_the_receiver_times_do_not_show_is_ignored(self) -> None:
        frames = _camera(1200)
        frames[600:] = [(pts, timecode + PERIOD) for pts, timecode in frames[600:]]
        clock = _clock()
        out = _run_camera(clock, frames)
        self.assertEqual(_odd_gaps(out[WARM:]), [])
        self.assertEqual(clock.counters()["spacer_slips"], 0)

    def test_a_timecode_at_another_rate_is_not_used(self) -> None:
        # The 47800's timecode runs at about a tenth of real speed.
        frames = [(pts, EPOCH + i * PERIOD // 10) for i, (pts, _) in enumerate(_camera(1200))]
        del frames[600]
        clock = _clock()
        with self.assertLogs("app.media.frame_spacing", level="INFO") as logs:
            out = _run_camera(clock, frames)
        self.assertIn("the receiver times only", logs.output[0])
        odd = _odd_gaps(out[WARM:])
        self.assertEqual(len(odd), 1, odd)
        self.assertGreater(WARM + odd[0][0], 610)  # found later, from the receiver times

    def test_missing_frames_are_found_from_the_receiver_times_alone(self) -> None:
        # No timecode: the clock sees the gap some 20 frames later.
        for missing in (1, 2, 12):
            with self.subTest(missing=missing):
                times = _times(1200)
                del times[600 : 600 + missing]
                clock = _clock()
                out = _run(clock, times)
                odd = _odd_gaps(out[WARM:])
                self.assertEqual(len(odd), 1, odd)
                index, gap = odd[0]
                self.assertAlmostEqual(gap, (missing + 1) * PERIOD, delta=0.3 * MS)
                self.assertLessEqual(WARM + index, 600 + SLIP_FRAMES)
                self.assertEqual(clock.counters()["spacer_slips"], missing)
                # Back on the receiver's times afterwards.
                shift = [new - pts for new, pts in zip(out, times)][-120:]
                self.assertLess(abs(sum(shift) / len(shift)), 3 * MS)

    def test_a_sudden_shift_short_of_a_frame_is_followed_without_slipping(self) -> None:
        # Seen on 55013: its frames all came 14 ms later from one frame on,
        # with the clock already a few ms ahead. Slipping a slot for that left
        # the clock half a frame off the other way, and it slipped back and forth.
        times = _times(2400)
        times[1200:] = [pts + 12 * MS for pts in times[1200:]]
        clock = _clock()
        out = _run(clock, times)
        counts = clock.counters()
        self.assertEqual((counts["spacer_slips"], counts["spacer_stops"]), (0, 0))
        # The clock glides 12 ms: at most one move to the next output slot.
        self.assertLessEqual(len(_odd_gaps(out[WARM:])), 1)
        shift = [new - pts for new, pts in zip(out, times)][-600:]
        self.assertLess(abs(sum(shift) / len(shift)), (0.5 + GRID_HYSTERESIS) * PERIOD)

    def test_a_wobble_across_a_slot_edge_moves_no_frame(self) -> None:
        # The clock follows a slow wander of 10 ms, 0.6 of a slot each way:
        # past the halfway point, but within GRID_HYSTERESIS of it.
        times = [
            pts + round(10 * MS * math.sin(2 * math.pi * (i - WARM) / 2400))
            for i, pts in enumerate(_times(6000))
        ]
        out = _run(_clock(), times)
        self.assertEqual(_odd_gaps(out[WARM:]), [])

    def test_a_slower_camera_is_repeated_only_where_its_rate_needs(self) -> None:
        for fps, frames in ((59.94, 6000), (50.0, 1200)):
            with self.subTest(fps=fps):
                period = SECOND / fps
                times = [
                    _coarse(START + round(i * period) + (i * 7919) % 31 * MS // 2)
                    for i in range(frames)
                ]
                out = _run(_clock(), times)
                gaps = _gaps(out[WARM + 60 :])
                slots = [round(gap / PERIOD) for gap in gaps]
                self.assertEqual(set(slots) - {1, 2}, set())
                self.assertTrue(all(abs(gap - n * SECOND / 60) < 1 for gap, n in zip(gaps, slots)))
                needed = len(gaps) * (60 / fps - 1)  # repeats a 60 fps output needs
                self.assertLessEqual(abs(slots.count(2) - needed), 1)

    def test_the_output_slots_stay_with_the_receiver(self) -> None:
        # Five minutes, the receiver's clock 2000 ppm slower than nominal.
        period = PERIOD * 1.002
        times = [
            _coarse(START + round(i * period) + (i * 7919) % 31 * MS // 2)
            for i in range(18_000)
        ]
        clock = _clock()
        out = _run(clock, times)
        self.assertEqual(clock.counters()["spacer_slips"], 0)
        # Seconds' averages, as audio sync sees it: off by at most a slot's
        # hysteresis band and the clock's own following.
        shift = [new - pts for new, pts in zip(out, times)][WARM:]
        means = [sum(shift[i : i + 60]) / 60 for i in range(0, len(shift) - 60, 60)]
        self.assertLess(max(map(abs, means)), (0.5 + GRID_HYSTERESIS) * PERIOD + 3 * MS)


class ClockTests(unittest.TestCase):
    """The clock itself, without the output rate's slots."""

    def test_slow_wander_of_the_receiver_times_is_followed(self) -> None:
        # Measured on the POVZoom cameras: some 25 ms over 20 s.
        times = [
            pts + round(25 * MS * math.sin(2 * math.pi * i / 2400))
            for i, pts in enumerate(_times(9000))
        ]
        clock = FrameClock("cam")
        out = _run(clock, times)
        counts = clock.counters()
        self.assertEqual((counts["spacer_slips"], counts["spacer_stops"]), (0, 0))
        steps = _gaps(out[WARM:])
        self.assertLess(max(steps) - min(steps), 0.5 * MS)
        shift = [new - pts for new, pts in zip(out, times)][WARM:]
        self.assertLess(max(map(abs, shift)), 25 * MS)

    def test_its_own_frame_rate_is_kept(self) -> None:
        for fps in (59.94, 30.0, 50.0):
            with self.subTest(fps=fps):
                period = SECOND / fps
                times = [
                    _coarse(START + round(i * period) + (i * 7919) % 31 * MS // 2)
                    for i in range(1200)
                ]
                clock = FrameClock("cam")
                out = _run(clock, times)
                self.assertEqual(_odd_gaps(out[WARM + 60 :], period), [])

    def test_a_drifting_clock_is_followed(self) -> None:
        # Five minutes, the receiver's clock 2000 ppm slower than nominal.
        period = PERIOD * 1.002
        times = [
            _coarse(START + round(i * period) + (i * 7919) % 31 * MS // 2)
            for i in range(18_000)
        ]
        clock = FrameClock("cam")
        out = _run(clock, times)
        self.assertEqual(clock.counters()["spacer_slips"], 0)
        self.assertAlmostEqual(clock.period_ns, period, delta=0.002 * MS)
        late = [new - pts for new, pts in zip(out, times)][-600:]
        self.assertLess(abs(sum(late) / len(late)), 2 * MS)


class FallbackTests(unittest.TestCase):
    def test_uneven_frame_times_are_left_alone(self) -> None:
        # A sender whose frames really come at uneven times: 0 to 40 ms late.
        times = [START + i * PERIOD + (i * 7919) % 41 * MS for i in range(1200)]
        clock = _clock()
        with self.assertLogs("app.media.frame_spacing", level="INFO") as logs:
            out = _run(clock, times)
        self.assertEqual(out, times)
        self.assertFalse(clock.active)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("too uneven", logs.output[0])

    def test_time_standing_still_is_left_alone(self) -> None:
        # Not made "increasing": only re-timed frames are kept in order.
        times = [START] * 600
        clock = _clock()
        self.assertEqual(_run(clock, times), times)
        self.assertFalse(clock.active)

    def test_a_jump_forward_is_followed(self) -> None:
        # The stream stalled for five seconds.
        times = _times(600) + _times(600, first=900)
        clock = _clock()
        with self.assertLogs("app.media.frame_spacing", level="INFO") as logs:
            out = _run(clock, times)
        self.assertTrue(any("time jumped +5" in line for line in logs.output))
        self.assertEqual(clock.counters()["spacer_stops"], 1)
        # Frame 600 takes its slot while the clock waits for frame 601 to
        # confirm the jump; from there it locks again.
        self.assertEqual(_odd_gaps(out[WARM:601]), [])
        self.assertGreater(out[601] - out[600], 4 * SECOND)
        relocked = 601 + LOCK_FRAMES
        self.assertEqual(out[601:relocked], times[601:relocked])
        self.assertTrue(clock.active)
        self.assertEqual(_odd_gaps(out[relocked:]), [])

    def test_receiver_time_restarting_is_followed_not_held(self) -> None:
        # Holding times above the old ones would freeze the picture.
        clock = _clock()
        before = _run(clock, _times(600))
        restart = [i * PERIOD for i in range(600)]
        with self.assertLogs("app.media.frame_spacing", level="INFO"):
            after = _run(clock, restart)
        self.assertLess(max(after[1:]), before[-1] - SECOND)
        self.assertEqual(after[1:60], restart[1:60])
        self.assertTrue(clock.active)
        self.assertEqual(_odd_gaps(after[1:]), [])

    def test_a_change_of_frame_rate_is_relearned(self) -> None:
        # The camera was switched from 60 to 50 fps without reconnecting.
        times = _times(600)
        last = times[-1]
        times += [last + i * SECOND // 50 for i in range(1, 900)]
        clock = _clock()
        with self.assertLogs("app.media.frame_spacing", level="INFO") as logs:
            out = _run(clock, times)
        self.assertTrue(
            any("back to the receiver's frame times" in line for line in logs.output)
        )
        self.assertTrue(clock.active)
        self.assertAlmostEqual(clock.period_ns, SECOND / 50, delta=0.05 * MS)
        slots = [round(gap / PERIOD) for gap in _gaps(out[-300:])]
        self.assertEqual(set(slots), {1, 2})  # 50 fps on 60 fps slots
        self.assertGreater(min(_gaps(out[WARM:])), 0)


class CounterTests(unittest.TestCase):
    def test_frames_spaced_frames_stops_and_slips_are_counted(self) -> None:
        times = _times(600) + _times(600, first=602)  # two frames missing
        times += _times(600, first=1800)  # a jump
        clock = _clock()
        with self.assertLogs("app.media.frame_spacing", level="INFO"):
            _run(clock, times)
        counts = clock.counters()
        self.assertEqual(counts["spacer_frames"], 1800)
        self.assertEqual(counts["spacer_slips"], 2)
        self.assertEqual(counts["spacer_stops"], 1)
        # Not spaced: the start, and while it locked again after the jump.
        self.assertEqual(counts["spacer_spaced"], 1800 - WARM - LOCK_FRAMES)

    def test_switched_off_it_counts_but_changes_nothing(self) -> None:
        times = _times(600)
        clock = FrameClock("cam", enabled=False)
        self.assertEqual(_run(clock, times), times)
        self.assertFalse(clock.active)
        self.assertEqual(
            clock.counters(),
            {"spacer_frames": 600, "spacer_spaced": 0, "spacer_stops": 0, "spacer_slips": 0},
        )

    def test_repeated_messages_are_logged_once_a_minute_with_a_count(self) -> None:
        now = [0.0]
        clock = FrameClock("cam", clock=lambda: now[0])
        with self.assertLogs("app.media.frame_spacing", level="INFO") as logs:
            clock._log("missing", "event %s", "a")
            clock._log("missing", "event %s", "b")
            clock._log("missing", "event %s", "c")
            now[0] = 61.0
            clock._log("missing", "event %s", "d")
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            ["event a", "event d (3 times since the last such message)"],
        )


class _FakeBuffer:
    """Just enough of a `Gst.Buffer` for `FrameClock.apply`."""

    def __init__(self, pts: int, timecode: int | None) -> None:
        self.pts = pts
        self._timecode = timecode

    def get_reference_timestamp_meta(self, _caps):
        if self._timecode is None:
            return None
        return SimpleNamespace(timestamp=self._timecode)


_FAKE_GST = SimpleNamespace(
    CLOCK_TIME_NONE=2**64 - 1, Caps=SimpleNamespace(from_string=lambda text: text)
)


class TimingCaptureTests(unittest.TestCase):
    def _rows(self, capture: FrameTimingCapture) -> list[list[str]]:
        capture.join(10)
        lines = capture.path.read_text(encoding="ascii").splitlines()
        self.assertEqual(lines[0] + "\n", FrameTimingCapture.HEADER)
        return [line.split(",") for line in lines[1:]]

    def test_each_frame_is_written_for_the_capture_time_only(self) -> None:
        frames = _camera(WARM + 120)
        arrivals = [START + i * PERIOD for i in range(len(frames))]
        clock = iter(arrivals)
        with TemporaryDirectory() as folder:
            capture = FrameTimingCapture(Path(folder) / "cam.csv", seconds=1.0)
            spacer = FrameClock("cam", capture=capture, ns_clock=lambda: next(clock))
            out = []
            with self.assertLogs("app.media.frame_spacing", level="INFO") as logs:
                for pts, timecode in frames:
                    buffer = _FakeBuffer(pts, timecode)
                    spacer.apply(buffer, _FAKE_GST)
                    out.append(buffer.pts)
                rows = self._rows(capture)
            self.assertTrue(any("wrote 61 frames" in line for line in logs.output))
        self.assertEqual(len(rows), 61)  # frames 0..60 arrive within 1 s of the first
        frame, arrival, pts, timecode, out_ns, spaced = rows[5]
        self.assertEqual(int(frame), 5)
        self.assertEqual(int(arrival), arrivals[5])
        self.assertEqual(int(pts), frames[5][0])
        self.assertEqual(int(timecode), frames[5][1])
        self.assertEqual(int(out_ns), out[5])
        self.assertEqual(spaced, "0")  # still in the start-up wait
        self.assertTrue(capture.done)

    def test_a_missing_timecode_is_an_empty_field(self) -> None:
        with TemporaryDirectory() as folder:
            capture = FrameTimingCapture(Path(folder) / "cam.csv", seconds=10.0)
            spacer = FrameClock("cam", enabled=False, capture=capture)
            spacer.apply(_FakeBuffer(START, None), _FAKE_GST)
            capture.close()
            with self.assertLogs("app.media.frame_spacing", level="INFO"):
                rows = self._rows(capture)
        self.assertEqual(rows[0][3], "")
        self.assertEqual(rows[0][4], str(START))

    def test_a_frame_without_a_time_is_skipped(self) -> None:
        with TemporaryDirectory() as folder:
            capture = FrameTimingCapture(Path(folder) / "cam.csv", seconds=10.0)
            spacer = FrameClock("cam", capture=capture)
            spacer.apply(_FakeBuffer(_FAKE_GST.CLOCK_TIME_NONE, EPOCH), _FAKE_GST)
            spacer.apply(_FakeBuffer(START, EPOCH), _FAKE_GST)
            capture.close()
            with self.assertLogs("app.media.frame_spacing", level="INFO"):
                rows = self._rows(capture)
        self.assertEqual([row[0] for row in rows], ["0"])
        self.assertEqual(spacer.counters()["spacer_frames"], 1)


class SettingTests(unittest.TestCase):
    def _load(self, body: str) -> AppSettings:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "app_settings.toml"
            path.write_text(body, encoding="utf-8")
            return AppSettings.load(path)

    def _source(self, settings: AppSettings) -> NDIReceiver:
        feed = FeedDefinition(
            feed_id="ndi_1", display_name="One", source_kind="ndi", ndi_name="CAM"
        )
        return build_source_for_feed(settings, feed)

    def test_on_by_default(self) -> None:
        settings = self._load("[app]\ntarget_fps = 60.0\n")
        self.assertTrue(settings.media_ndi_frame_spacing)
        self.assertTrue(self._source(settings)._frame_spacing)

    def test_can_be_turned_off(self) -> None:
        settings = self._load("[media]\nndi_frame_spacing = false\n")
        self.assertFalse(self._source(settings)._frame_spacing)

    def test_a_string_is_rejected(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            self._load('[media]\nndi_frame_spacing = "false"\n')
        self.assertIn("ndi_frame_spacing", str(ctx.exception))

    def test_the_old_name_says_the_new_one(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            self._load("[media]\nndi_timecode_spacing = false\n")
        self.assertIn("ndi_frame_spacing", str(ctx.exception))

    def test_timing_capture_is_off_by_default(self) -> None:
        settings = self._load("[app]\ntarget_fps = 60.0\n")
        self.assertEqual(settings.media_ndi_timing_capture_seconds, 0.0)
        self.assertEqual(self._source(settings)._timing_capture_seconds, 0.0)

    def test_timing_capture_goes_under_the_data_folder(self) -> None:
        settings = self._load(
            '[app]\nbase_data_dir = "D:/data"\n[media]\nndi_timing_capture_seconds = 120\n'
        )
        source = self._source(settings)
        self.assertEqual(source._timing_capture_seconds, 120.0)
        self.assertEqual(source._timing_capture_dir, Path("D:/data/logs/ndi_timing"))

    def test_a_bad_timing_capture_is_rejected(self) -> None:
        for bad in ("-1", "true", '"60"'):
            with self.subTest(value=bad):
                with self.assertRaises(RuntimeError) as ctx:
                    self._load(f"[media]\nndi_timing_capture_seconds = {bad}\n")
                self.assertIn("ndi_timing_capture_seconds", str(ctx.exception))


class IngestProbeTests(unittest.TestCase):
    def test_a_failing_spacer_is_dropped_and_frames_still_count(self) -> None:
        def broken(_buffer, _gst) -> None:
            raise RuntimeError("boom")

        pm = PipelineManager.__new__(PipelineManager)
        pm._Gst = SimpleNamespace(PadProbeReturn=SimpleNamespace(OK="ok"))
        pm._source = SimpleNamespace(get_feed_id=lambda: "ndi_1")
        pm._feed_metrics = FeedMetrics(feed_id="ndi_1", display_name="One")
        pm._ingest_frame_count = 0
        pm._audio_missing_warned = True
        pm._frame_spacer = SimpleNamespace(apply=broken)
        info = SimpleNamespace(get_buffer=lambda: None)

        with self.assertLogs("app.media.pipeline_manager", level="ERROR") as logs:
            self.assertEqual(pm._on_ingest_frame_probe(None, info, None), "ok")
            self.assertEqual(pm._on_ingest_frame_probe(None, info, None), "ok")
        self.assertEqual(len(logs.records), 1)
        self.assertIsNone(pm._frame_spacer)
        self.assertEqual(pm._ingest_frame_count, 2)


@unittest.skipUnless(_HAS_NDISRC, "GStreamer ndisrc plugin not installed")
class NativeChainTests(unittest.TestCase):
    def _chain(self, **kwargs) -> dict:
        receiver = NDIReceiver(
            source_name="One",
            feed_id="ndi_1",
            ndi_name="CAM",
            frame_width=1280,
            frame_height=720,
            target_fps=60.0,
            **kwargs,
        )
        self.assertTrue(receiver.connect_source())
        return receiver.build_native_chain(_GST)

    def test_each_build_gets_a_fresh_spacer(self) -> None:
        first, second = self._chain()["frame_spacer"], self._chain()["frame_spacer"]
        self.assertIsInstance(first, FrameClock)
        self.assertIsNot(first, second)
        # Its output slots are the chain's own frame rate.
        self.assertAlmostEqual(first._grid_period, SECOND / 60, places=3)

    def test_no_spacer_when_turned_off(self) -> None:
        self.assertIsNone(self._chain(frame_spacing=False)["frame_spacer"])

    def test_a_capture_with_spacing_off_gets_a_switched_off_spacer(self) -> None:
        with TemporaryDirectory() as folder:
            with self.assertLogs("app.media.ndi_receiver", level="INFO") as logs:
                spacer = self._chain(
                    frame_spacing=False,
                    timing_capture_seconds=30,
                    timing_capture_dir=Path(folder),
                )["frame_spacer"]
        self.assertIsInstance(spacer, FrameClock)
        self.assertFalse(spacer._enabled)
        self.assertIsNotNone(spacer._capture)
        self.assertTrue(any("frame timing capture for feed_id=ndi_1" in line for line in logs.output))


@unittest.skipUnless(_GST is not None, "PyGObject / GStreamer not available")
class RealVideorateTests(unittest.TestCase):
    """The real probe path: PTS rewritten after scale + convert, read by videorate."""

    FRAMES = 3600  # a minute

    def _run_pipeline(self, spacer: FrameClock | None) -> tuple[int, int, list[int]]:
        """`(videorate drops, videorate repeats, frame times at its input)`."""
        Gst = _GST
        pipeline = Gst.parse_launch(
            "appsrc name=src format=time caps=video/x-raw,format=UYVY,width=64,"
            "height=36,framerate=0/1 ! videoscale ! videoconvert ! "
            "video/x-raw,format=NV12,width=32,height=18 ! "
            "videorate name=rate skip-to-first=true ! "
            "video/x-raw,framerate=60/1 ! fakesink sync=false"
        )
        rate = pipeline.get_by_name("rate")
        seen: list[int] = []

        def probe(_pad, info):
            if spacer is not None:
                spacer.apply(info.get_buffer(), Gst)
            seen.append(info.get_buffer().pts)
            return Gst.PadProbeReturn.OK

        rate.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, probe)
        meta_caps = Gst.Caps.from_string(TIMECODE_META_CAPS)
        source = pipeline.get_by_name("src")
        pipeline.set_state(Gst.State.PLAYING)
        for pts, timecode in _camera(self.FRAMES):
            buffer = Gst.Buffer.new_wrapped(bytes(64 * 36 * 2))
            buffer.pts = pts
            buffer.add_reference_timestamp_meta(meta_caps, timecode, Gst.CLOCK_TIME_NONE)
            source.emit("push-buffer", buffer)
        source.emit("end-of-stream")
        message = pipeline.get_bus().timed_pop_filtered(
            60 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR
        )
        counts = rate.get_property("drop"), rate.get_property("duplicate")
        pipeline.set_state(Gst.State.NULL)
        self.assertIsNotNone(message)
        self.assertEqual(message.type, Gst.MessageType.EOS)
        return counts[0], counts[1], seen

    def test_spacing_stops_videorate_dropping_and_repeating(self) -> None:
        drop_before, repeat_before, untouched = self._run_pipeline(None)
        spacer = _clock()
        drop_after, repeat_after, spaced = self._run_pipeline(spacer)

        self.assertEqual(len(spaced), self.FRAMES)
        self.assertTrue(spacer.active)
        # The timecode meta came through scale and convert to the probe.
        self.assertGreater(spacer._timecode_period, 0, "the timecode did not reach the probe")
        self.assertNotEqual(spaced, untouched)
        # The first five seconds run on receiver times in both.
        self.assertGreater(drop_before, 5 * max(1, drop_after))
        self.assertGreater(repeat_before, 5 * max(1, repeat_after))


if __name__ == "__main__":
    unittest.main()
