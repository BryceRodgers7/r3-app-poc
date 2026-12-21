"""MP4 encode engine tests (`app/tools/mp4_encode.py`).

Most tests stub ffmpeg/ffprobe so they pin the engine's decisions (profile
fallback, refusing damaged input, accounting for the audio-leak trim, session
locking) without a GPU. `RealFfmpegTests` runs the actual binaries on tiny
generated clips and is skipped when ffmpeg cannot be found.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from app.tools import mp4_encode as enc
from app.tools.mp4_encode import (
    OUTCOME_DONE,
    OUTCOME_FAILED,
    OUTCOME_SKIPPED,
    PROFILE_CPU,
    PROFILE_NVENC,
    PROFILE_QSV_NVENC,
    STATUS_FAILED,
    STATUS_SKIPPED,
    STATUS_SUCCESS,
    EncodeJob,
    SessionLockedError,
    Tools,
)

FAKE_TOOLS = Tools(ffmpeg="ffmpeg", ffprobe="ffprobe")


def _touch(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _manifest(state: str = "finalized", **extra) -> dict:
    manifest = {
        "schema_version": 2,
        "session_id": "session_001",
        "state": state,
        "created_at": "2026-11-28T12:00:00+00:00",
        "match": {"date": "2026-11-28", "scheduled_start_time": "19:00"},
        "cameras": [{"feed_id": "cam_a", "short_name": "Cam A", "viewport_order": 1}],
    }
    manifest.update(extra)
    return manifest


def _write_session(root: Path, name: str = "session_001", state: str = "finalized") -> Path:
    session = root / "sessions" / name
    session.mkdir(parents=True)
    (session / "session.json").write_text(json.dumps(_manifest(state)), encoding="utf-8")
    return session


class CommandTests(unittest.TestCase):
    def test_encode_args_carry_the_quality_settings(self) -> None:
        for profile in (PROFILE_QSV_NVENC, PROFILE_NVENC, PROFILE_CPU):
            args = enc.encode_args(profile)
            self.assertIn("+faststart", args)
            self.assertEqual(args[args.index("-color_range") + 1], "tv")
            self.assertEqual(args[args.index("-maxrate") + 1], "5000k")
            self.assertEqual(args[args.index("-c:a") + 1], "aac")

    def test_profiles_pick_the_right_codecs_and_range_filter(self) -> None:
        self.assertIn("libx264", enc.encode_args(PROFILE_CPU))
        self.assertIn("h264_nvenc", enc.encode_args(PROFILE_NVENC))
        self.assertIn("scale=in_range=pc:out_range=tv", enc.encode_args(PROFILE_QSV_NVENC))
        self.assertIn("scale=out_range=tv", enc.encode_args(PROFILE_NVENC))

    def test_intel_decode_option_comes_before_the_input(self) -> None:
        command = enc.build_command("ffmpeg", Path("list.txt"), Path("out.mp4"), PROFILE_QSV_NVENC)
        self.assertLess(command.index("mjpeg_qsv"), command.index("-i"))
        cpu = enc.build_command("ffmpeg", Path("list.txt"), Path("out.mp4"), PROFILE_CPU)
        self.assertNotIn("mjpeg_qsv", cpu)

    def test_skip_seconds_is_an_output_option(self) -> None:
        command = enc.build_command("ffmpeg", Path("list.txt"), Path("out.mp4"), PROFILE_CPU, skip_seconds=2.5)
        self.assertGreater(command.index("-ss"), command.index("-i"))
        self.assertEqual(command[command.index("-ss") + 1], "2.500000")
        self.assertEqual(command[-3:-1], ["-avoid_negative_ts", "make_zero"])
        self.assertEqual(command[-1], "out.mp4")

    def test_no_skip_option_without_a_leak(self) -> None:
        command = enc.build_command("ffmpeg", Path("list.txt"), Path("out.mp4"), PROFILE_CPU)
        self.assertNotIn("-ss", command)

    def test_timeline_is_always_pinned_to_zero(self) -> None:
        # Regression: games after the first inherit the GStreamer pipeline's
        # running clock, so their segments start at e.g. 0:42. Without
        # `-avoid_negative_ts make_zero` the MP4 opened at that offset.
        command = enc.build_command("ffmpeg", Path("list.txt"), Path("out.mp4"), PROFILE_CPU)
        self.assertEqual(command[command.index("-avoid_negative_ts") + 1], "make_zero")

    def test_concat_demuxer_flags_precede_the_list(self) -> None:
        command = enc.build_command("ffmpeg", Path("list.txt"), Path("out.mp4"), PROFILE_CPU)
        index = command.index("-i")
        self.assertEqual(command[index - 4:index], ["-f", "concat", "-safe", "0"])
        self.assertEqual(command[index + 1], "list.txt")

    def test_concat_line_escapes_quotes(self) -> None:
        line = enc.concat_line(Path("/tmp/it's/seg.mkv"))
        self.assertTrue(line.startswith("file '"))
        self.assertIn("'\\''", line)

    def test_level_defaults_to_4_1_and_can_be_raised(self) -> None:
        for profile in (PROFILE_QSV_NVENC, PROFILE_NVENC, PROFILE_CPU):
            default = enc.encode_args(profile)
            self.assertEqual(default[default.index("-level") + 1], "4.1")
            raised = enc.encode_args(profile, "4.2")
            self.assertEqual(raised[raised.index("-level") + 1], "4.2")

    def test_build_command_passes_the_level_through(self) -> None:
        command = enc.build_command("ffmpeg", Path("list.txt"), Path("out.mp4"), PROFILE_NVENC, level="4.2")
        self.assertEqual(command[command.index("-level") + 1], "4.2")


class H264LevelTests(unittest.TestCase):
    """Regression: a fixed `-level 4.1` made NVENC refuse every 1080p60 session."""

    def test_up_to_1080p30_stays_at_4_1(self) -> None:
        for size in ((640, 360), (1280, 720), (1920, 1080)):
            self.assertEqual(enc.h264_level(*size, 30.0), "4.1", size)
        self.assertEqual(enc.h264_level(1920, 1080, 29.97), "4.1")
        self.assertEqual(enc.h264_level(1280, 720, 60.0), "4.1")

    def test_1080p60_needs_4_2(self) -> None:
        self.assertEqual(enc.h264_level(1920, 1080, 60.0), "4.2")
        self.assertEqual(enc.h264_level(1920, 1080, 59.94), "4.2")

    def test_bigger_or_faster_pictures_get_higher_levels(self) -> None:
        self.assertEqual(enc.h264_level(3840, 2160, 30.0), "5.1")
        self.assertEqual(enc.h264_level(1920, 1080, 120.0), "5.1")
        self.assertEqual(enc.h264_level(3840, 2160, 60.0), "5.2")

    def test_beyond_the_table_uses_the_highest_level(self) -> None:
        self.assertEqual(enc.h264_level(7680, 4320, 60.0), "5.2")

    def test_sizes_round_up_to_whole_macroblocks(self) -> None:
        # 1080 is not a multiple of 16: it is coded as 1088 (68 macroblock rows).
        self.assertEqual(enc.h264_level(1920, 1080, 30.0), "4.1")
        self.assertEqual(enc.h264_level(1920, 1089, 60.0), "4.2")


class ProbeVideoFormatTests(unittest.TestCase):
    def _probe(self, stdout: str, returncode: int = 0):
        completed = subprocess.CompletedProcess([], returncode, stdout, "")
        with mock.patch.object(enc, "_run", return_value=completed):
            return enc.probe_video_format("ffprobe", Path("seg.mkv"))

    def test_reads_size_and_frame_rate(self) -> None:
        self.assertEqual(self._probe("1920,1080,60/1\r\n"), (1920, 1080, 60.0))

    def test_fractional_frame_rate(self) -> None:
        width, height, fps = self._probe("1920,1080,30000/1001\n")
        self.assertEqual((width, height), (1920, 1080))
        self.assertAlmostEqual(fps, 29.97, places=2)

    def test_unusable_output_is_none(self) -> None:
        for text in ("", "garbage", "1920,1080", "1920,1080,0/0", "1920,1080,0/1", "0,0,30/1", "a,b,c/d"):
            self.assertIsNone(self._probe(text), text)

    def test_a_failed_probe_is_none(self) -> None:
        self.assertIsNone(self._probe("1920,1080,60/1", returncode=1))
        with mock.patch.object(enc, "_run", side_effect=subprocess.TimeoutExpired("ffprobe", 60)):
            self.assertIsNone(enc.probe_video_format("ffprobe", Path("seg.mkv")))
        with mock.patch.object(enc, "_run", side_effect=OSError("no ffprobe")):
            self.assertIsNone(enc.probe_video_format("ffprobe", Path("seg.mkv")))


class PlanningTests(unittest.TestCase):
    def test_prefix_from_match_block(self) -> None:
        self.assertEqual(enc.filename_prefix(Path("s"), _manifest()), "2026-11-28_1900")

    def test_prefix_falls_back_to_creation_time(self) -> None:
        manifest = _manifest(match={})
        prefix = enc.filename_prefix(Path("s"), manifest)
        self.assertRegex(prefix, r"^\d{4}-\d{2}-\d{2}_\d{4}$")

    def test_safe_name_strips_illegal_characters(self) -> None:
        self.assertEqual(enc.safe_name('Cam: "A"/1 '), "Cam_A1")

    def test_segments_sort_numerically_not_alphabetically(self) -> None:
        with TemporaryDirectory() as tmp:
            camera = Path(tmp)
            for n in (2, 10, 1):
                _touch(camera / f"segment_{n}.mkv")
            self.assertEqual([p.name for p in enc.segment_files(camera)],
                             ["segment_1.mkv", "segment_2.mkv", "segment_10.mkv"])

    def test_usable_segments_drops_zero_byte_files(self) -> None:
        with TemporaryDirectory() as tmp:
            good = _touch(Path(tmp) / "segment_00000.mkv")
            empty = _touch(Path(tmp) / "segment_00001.mkv", b"")
            self.assertEqual(enc.usable_segments([good, empty], "x"), [good])

    def test_plan_names_outputs_from_the_manifest(self) -> None:
        with TemporaryDirectory() as tmp:
            session = Path(tmp) / "session_001"
            _touch(session / "recording" / "game_001" / "cam_a" / "segment_00000.mkv")
            _touch(session / "recording" / "game_002" / "cam_a" / "segment_00000.mkv")
            jobs = enc.plan_jobs(session, _manifest())
            self.assertEqual([j.out.name for j in jobs],
                             ["2026-11-28_1900_game1_Cam_A.mp4", "2026-11-28_1900_game2_Cam_A.mp4"])
            self.assertEqual(jobs[0].out.parent, session / "processed")   # flat, no game folder
            self.assertEqual(jobs[0].label, "game_001/cam_a")

    def test_plan_skips_cameras_without_segments(self) -> None:
        with TemporaryDirectory() as tmp:
            session = Path(tmp) / "session_001"
            (session / "recording" / "game_001" / "cam_a").mkdir(parents=True)
            self.assertEqual(enc.plan_jobs(session, _manifest()), [])

    def test_two_cameras_with_one_short_name_get_distinct_files(self) -> None:
        with TemporaryDirectory() as tmp:
            session = Path(tmp) / "session_001"
            manifest = _manifest(cameras=[{"feed_id": "cam_a", "short_name": "Cam"},
                                          {"feed_id": "cam_b", "short_name": "Cam"}])
            for cam in ("cam_a", "cam_b"):
                _touch(session / "recording" / "game_001" / cam / "segment_00000.mkv")
            names = [j.out.name for j in enc.plan_jobs(session, manifest)]
            self.assertEqual(len(set(names)), 2)

    def test_unlisted_camera_uses_its_feed_id(self) -> None:
        with TemporaryDirectory() as tmp:
            session = Path(tmp) / "session_001"
            _touch(session / "recording" / "game_001" / "ndi_9" / "segment_00000.mkv")
            jobs = enc.plan_jobs(session, _manifest(cameras=[]))
            self.assertTrue(jobs[0].out.name.endswith("_game1_ndi_9.mp4"))


class NamingTests(unittest.TestCase):
    """The helpers every caller uses, so the encoder, the in-app plan and the
    sidecar writer name files identically."""

    def test_camera_names_reads_the_manifest(self) -> None:
        manifest = _manifest(cameras=[{"feed_id": "a", "short_name": "Cam A"}, {"short_name": "no id"}])
        self.assertEqual(enc.camera_names(manifest), {"a": "Cam A"})
        self.assertEqual(enc.camera_names(None), {})
        self.assertEqual(enc.camera_names({}), {})

    def test_mp4_output_path_uses_short_name_and_unpadded_game_number(self) -> None:
        out = enc.mp4_output_path(Path("p"), "2026-11-28_1900", "game_012", "cam_a", {"cam_a": "Cam A"}, set())
        self.assertEqual(out, Path("p") / "2026-11-28_1900_game12_Cam_A.mp4")

    def test_mp4_output_path_falls_back_to_the_feed_id(self) -> None:
        out = enc.mp4_output_path(Path("p"), "x", "game_001", "ndi_3", {}, set())
        self.assertEqual(out.name, "x_game1_ndi_3.mp4")

    def test_a_repeated_short_name_gets_the_feed_id_appended(self) -> None:
        taken: set[Path] = set()
        names = {"a": "Cam", "b": "Cam"}
        first = enc.mp4_output_path(Path("p"), "x", "game_001", "a", names, taken)
        second = enc.mp4_output_path(Path("p"), "x", "game_001", "b", names, taken)
        self.assertEqual(first.name, "x_game1_Cam.mp4")
        self.assertEqual(second.name, "x_game1_Cam_b.mp4")

    def test_the_same_camera_in_another_game_does_not_collide(self) -> None:
        taken: set[Path] = set()
        one = enc.mp4_output_path(Path("p"), "x", "game_001", "a", {"a": "Cam"}, taken)
        two = enc.mp4_output_path(Path("p"), "x", "game_002", "a", {"a": "Cam"}, taken)
        self.assertEqual((one.name, two.name), ("x_game1_Cam.mp4", "x_game2_Cam.mp4"))

    def test_plays_sidecar_sits_beside_the_mp4s_for_that_game(self) -> None:
        self.assertEqual(
            enc.plays_sidecar_path(Path("p"), "2026-11-28_1900", "game_002"),
            Path("p") / "2026-11-28_1900_game2_plays.json",
        )

    def test_unnumbered_game_folder_keeps_its_suffix(self) -> None:
        out = enc.mp4_output_path(Path("p"), "x", "game_final", "a", {}, set())
        self.assertEqual(out.name, "x_gamefinal_a.mp4")


class LocateToolsTests(unittest.TestCase):
    EXE = ".exe" if os.name == "nt" else ""

    def _binaries(self, directory: Path, *, ffprobe: bool = True) -> Path:
        ffmpeg = _touch(directory / f"ffmpeg{self.EXE}", b"")
        if ffprobe:
            _touch(directory / f"ffprobe{self.EXE}", b"")
        return ffmpeg

    def test_override_is_used_with_its_sibling_ffprobe(self) -> None:
        with TemporaryDirectory() as tmp:
            ffmpeg = self._binaries(Path(tmp))
            tools = enc.locate_tools(ffmpeg)
            self.assertEqual(Path(tools.ffmpeg), ffmpeg)
            self.assertEqual(Path(tools.ffprobe), ffmpeg.parent / f"ffprobe{self.EXE}")

    def test_override_that_does_not_exist_raises(self) -> None:
        with self.assertRaises(enc.FfmpegNotFoundError) as cm:
            enc.locate_tools(Path("/nonexistent/ffmpeg.exe"))
        self.assertIn("does not exist", str(cm.exception))

    def test_ffprobe_is_required(self) -> None:
        with TemporaryDirectory() as tmp, mock.patch.object(enc.shutil, "which", return_value=None):
            ffmpeg = self._binaries(Path(tmp), ffprobe=False)
            with self.assertRaises(enc.FfmpegNotFoundError) as cm:
                enc.locate_tools(ffmpeg)
            self.assertIn("ffprobe", str(cm.exception))

    def test_path_lookup_wins_over_the_fallback_folder(self) -> None:
        with TemporaryDirectory() as tmp, TemporaryDirectory() as fallback:
            on_path = self._binaries(Path(tmp))
            self._binaries(Path(fallback))
            with mock.patch.object(enc.shutil, "which", return_value=str(on_path)), \
                    mock.patch.object(enc, "FALLBACK_FFMPEG_DIRS", (Path(fallback),)):
                self.assertEqual(Path(enc.locate_tools().ffmpeg), on_path)

    def test_fallback_folder_is_searched_when_not_on_path(self) -> None:
        with TemporaryDirectory() as fallback:
            ffmpeg = self._binaries(Path(fallback))
            with mock.patch.object(enc.shutil, "which", return_value=None), \
                    mock.patch.object(enc, "FALLBACK_FFMPEG_DIRS", (Path(fallback),)):
                self.assertEqual(Path(enc.locate_tools().ffmpeg), ffmpeg)

    def test_nowhere_to_be_found_raises_with_an_install_hint(self) -> None:
        with mock.patch.object(enc.shutil, "which", return_value=None), \
                mock.patch.object(enc, "FALLBACK_FFMPEG_DIRS", ()):
            with self.assertRaises(enc.FfmpegNotFoundError) as cm:
                enc.locate_tools()
            self.assertIn("pacman", str(cm.exception))
            self.assertIn("--ffmpeg", str(cm.exception))

    def test_a_caller_can_say_where_it_configures_the_path(self) -> None:
        # The app has no --ffmpeg flag; its message must point at the setting.
        with mock.patch.object(enc.shutil, "which", return_value=None), \
                mock.patch.object(enc, "FALLBACK_FFMPEG_DIRS", ()):
            with self.assertRaises(enc.FfmpegNotFoundError) as cm:
                enc.locate_tools(hint="or set ffmpeg_path in app_settings.toml.")
            self.assertIn("ffmpeg_path in app_settings.toml", str(cm.exception))
            self.assertNotIn("--ffmpeg", str(cm.exception))


class DescribeProfilesTests(unittest.TestCase):
    def test_full_gpu_chain(self) -> None:
        self.assertEqual(
            enc.describe_profiles((PROFILE_QSV_NVENC, PROFILE_NVENC, PROFILE_CPU)),
            "Intel + NVIDIA GPUs (falls back to the CPU per file)",
        )

    def test_nvenc_only_chain(self) -> None:
        self.assertEqual(
            enc.describe_profiles((PROFILE_NVENC, PROFILE_CPU)),
            "NVIDIA GPU (falls back to the CPU per file)",
        )

    def test_cpu_only_has_nothing_to_fall_back_to(self) -> None:
        self.assertEqual(enc.describe_profiles((PROFILE_CPU,)), "the CPU")

    def test_empty_chain(self) -> None:
        self.assertEqual(enc.describe_profiles(()), "no encoder available")


class ProbeAudioLeakTests(unittest.TestCase):
    """`probe_audio_leak` reads ffprobe's per-stream start times."""

    def _probe(self, stdout: str, returncode: int = 0) -> float:
        result = subprocess.CompletedProcess([], returncode, stdout, "")
        with mock.patch.object(enc, "_run", return_value=result):
            return enc.probe_audio_leak("ffprobe", Path("seg.mkv"))

    @staticmethod
    def _streams(**start_times: str) -> str:
        return json.dumps({"streams": [{"codec_type": k, "start_time": v} for k, v in start_times.items()]})

    def test_detects_a_leak_above_the_threshold(self) -> None:
        # Real numbers from a recorded game 2: audio first PTS 68.643 s, video
        # first PTS 100.667 s, a 32.024 s audio-only prefix (a blank video lead-in).
        leak = self._probe(self._streams(audio="68.643000", video="100.667000"))
        self.assertAlmostEqual(leak, 32.024, places=3)

    def test_normal_priming_offset_is_not_a_leak(self) -> None:
        self.assertEqual(self._probe(self._streams(video="8.000000", audio="8.023000")), 0.0)

    def test_video_starting_first_is_never_a_negative_trim(self) -> None:
        self.assertEqual(self._probe(self._streams(video="5.000000", audio="5.100000")), 0.0)

    def test_segment_without_audio_has_no_leak(self) -> None:
        self.assertEqual(self._probe(self._streams(video="5.000000")), 0.0)

    def test_stream_without_a_start_time_is_ignored(self) -> None:
        payload = json.dumps({"streams": [{"codec_type": "audio"}, {"codec_type": "video", "start_time": "3.0"}]})
        self.assertEqual(self._probe(payload), 0.0)

    def test_ffprobe_failure_means_no_trim(self) -> None:
        self.assertEqual(self._probe("garbage", returncode=1), 0.0)

    def test_unparseable_output_means_no_trim(self) -> None:
        self.assertEqual(self._probe("not json"), 0.0)

    def test_unrunnable_ffprobe_means_no_trim(self) -> None:
        with mock.patch.object(enc, "_run", side_effect=OSError("no such file")):
            self.assertEqual(enc.probe_audio_leak("ffprobe", Path("seg.mkv")), 0.0)
        with mock.patch.object(enc, "_run", side_effect=subprocess.TimeoutExpired("ffprobe", 10)):
            self.assertEqual(enc.probe_audio_leak("ffprobe", Path("seg.mkv")), 0.0)


class SessionLockTests(unittest.TestCase):
    def test_lock_is_created_and_released(self) -> None:
        with TemporaryDirectory() as tmp:
            session = Path(tmp)
            with enc.session_lock(session) as lock:
                self.assertTrue(lock.exists())
                self.assertEqual(int(lock.read_text()), os.getpid())
            self.assertFalse((session / enc.LOCK_FILENAME).exists())

    def test_second_claim_is_refused_while_the_owner_lives(self) -> None:
        with TemporaryDirectory() as tmp:
            with enc.session_lock(Path(tmp)):
                with self.assertRaises(SessionLockedError) as cm:
                    with enc.session_lock(Path(tmp)):
                        pass
                self.assertIn(str(os.getpid()), str(cm.exception))
            self.assertFalse((Path(tmp) / enc.LOCK_FILENAME).exists())

    def test_lock_of_a_dead_process_is_reclaimed(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        with TemporaryDirectory() as tmp:
            (Path(tmp) / enc.LOCK_FILENAME).write_text(str(child.pid))
            with enc.session_lock(Path(tmp)) as lock:
                self.assertEqual(int(lock.read_text()), os.getpid())

    def test_lock_with_unknown_owner_is_not_reclaimed(self) -> None:
        with TemporaryDirectory() as tmp:
            lock = Path(tmp) / enc.LOCK_FILENAME
            lock.write_text("not a pid")
            with self.assertRaises(SessionLockedError):
                with enc.session_lock(Path(tmp)):
                    pass
            self.assertTrue(lock.exists())

    def test_pid_alive(self) -> None:
        self.assertTrue(enc._pid_alive(os.getpid()))
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.assertFalse(enc._pid_alive(child.pid))
        self.assertFalse(enc._pid_alive(0))


class FakeFfmpeg:
    """Stands in for `_run` and `probe_duration` around `encode_job`."""

    def __init__(self, *, fail_gpu: bool = False, output_seconds: float | None = None,
                 segment_seconds: float = 10.0, unreadable: tuple[str, ...] = (),
                 flaky: dict[str, int] | None = None,
                 video_format: tuple[int, int, float] | None = (1920, 1080, 30.0)) -> None:
        self.video_format = video_format
        self.fail_gpu = fail_gpu
        self.output_seconds = output_seconds
        self.segment_seconds = segment_seconds
        self.unreadable = unreadable
        # name -> how many probes of that segment fail before one succeeds
        self.flaky = dict(flaky or {})
        self.probes: dict[str, int] = {}
        self.encodes: list[list[str]] = []
        self.concat_lists: list[str] = []

    def run(self, command, **kwargs):
        command = list(command)
        self.encodes.append(command)
        self.concat_lists.append(Path(command[command.index("-i") + 1]).read_text(encoding="utf-8"))
        if self.fail_gpu and "h264_nvenc" in command:
            return subprocess.CompletedProcess(command, 1, "", "No NVENC capable devices found")
        Path(command[-1]).write_bytes(b"mp4")
        return subprocess.CompletedProcess(command, 0, "", "")

    def probe(self, ffprobe, path):
        path = Path(path)
        self.probes[path.name] = self.probes.get(path.name, 0) + 1
        if path.name in self.unreadable:
            return None
        if self.flaky.get(path.name, 0) > 0:
            self.flaky[path.name] -= 1
            return None
        if path.suffix == ".mp4":
            return self.output_seconds
        return self.segment_seconds

    def patch(self, leak: float = 0.0):
        # No pause before the second look at an unreadable segment: tests stay fast.
        stack = mock.patch.multiple(enc, _run=self.run, probe_duration=self.probe,
                                    PROBE_RETRY_DELAY_SECONDS=0.0,
                                    probe_audio_leak=lambda ffprobe, segment: leak,
                                    probe_video_format=lambda ffprobe, segment: self.video_format)
        return stack


class EncodeJobTests(unittest.TestCase):
    def _job(self, tmp: str, count: int = 2, empty_tail: bool = False) -> EncodeJob:
        camera = Path(tmp) / "recording" / "game_001" / "cam_a"
        segments = [_touch(camera / f"segment_{i:05d}.mkv") for i in range(count)]
        if empty_tail:
            segments.append(_touch(camera / f"segment_{count:05d}.mkv", b""))
        return EncodeJob("game_001/cam_a", Path(tmp) / "processed" / "out.mp4", tuple(segments))

    def test_success_renames_into_place_and_leaves_no_partial(self) -> None:
        with TemporaryDirectory() as tmp:
            fake = FakeFfmpeg(output_seconds=20.0)
            with fake.patch():
                result = enc.encode_job(FAKE_TOOLS, self._job(tmp), (PROFILE_CPU,))
            self.assertEqual(result.status, STATUS_SUCCESS)
            self.assertEqual(result.profile, PROFILE_CPU)
            self.assertTrue((Path(tmp) / "processed" / "out.mp4").exists())
            self.assertFalse((Path(tmp) / "processed" / "out.partial.mp4").exists())
            self.assertEqual(result.media_seconds, 20.0)

    def test_failed_gpu_profile_falls_back_to_the_next(self) -> None:
        with TemporaryDirectory() as tmp:
            fake = FakeFfmpeg(fail_gpu=True, output_seconds=20.0)
            with fake.patch():
                result = enc.encode_job(FAKE_TOOLS, self._job(tmp),
                                        (PROFILE_QSV_NVENC, PROFILE_NVENC, PROFILE_CPU))
            self.assertEqual(result.status, STATUS_SUCCESS)
            self.assertEqual(result.profile, PROFILE_CPU)
            self.assertEqual(len(fake.encodes), 3)

    def test_wrong_length_output_is_discarded_and_retried(self) -> None:
        with TemporaryDirectory() as tmp:
            fake = FakeFfmpeg(output_seconds=12.0)   # segments total 20 s
            with fake.patch():
                result = enc.encode_job(FAKE_TOOLS, self._job(tmp), (PROFILE_NVENC, PROFILE_CPU))
            self.assertEqual(result.status, STATUS_FAILED)
            self.assertEqual(len(fake.encodes), 2)   # the next profile was tried
            self.assertIn("12.0s", result.error)
            self.assertFalse((Path(tmp) / "processed" / "out.mp4").exists())
            self.assertFalse((Path(tmp) / "processed" / "out.partial.mp4").exists())

    def test_small_length_difference_is_tolerated(self) -> None:
        with TemporaryDirectory() as tmp:
            fake = FakeFfmpeg(output_seconds=20.4)
            with fake.patch():
                result = enc.encode_job(FAKE_TOOLS, self._job(tmp), (PROFILE_CPU,))
            self.assertEqual(result.status, STATUS_SUCCESS)

    def test_unreadable_segment_is_refused_without_running_ffmpeg(self) -> None:
        with TemporaryDirectory() as tmp:
            fake = FakeFfmpeg(output_seconds=20.0, unreadable=("segment_00001.mkv",))
            with fake.patch():
                result = enc.encode_job(FAKE_TOOLS, self._job(tmp), (PROFILE_CPU,))
            self.assertEqual(result.status, STATUS_FAILED)
            self.assertIn("segment_00001.mkv", result.error)
            self.assertEqual(fake.encodes, [])

    def test_unreadable_segment_is_probed_a_second_time_before_it_is_refused(self) -> None:
        with TemporaryDirectory() as tmp:
            fake = FakeFfmpeg(output_seconds=20.0, unreadable=("segment_00001.mkv",))
            with fake.patch():
                with self.assertLogs(enc.LOGGER, level="WARNING") as logs:
                    result = enc.encode_job(FAKE_TOOLS, self._job(tmp), (PROFILE_CPU,))
            self.assertEqual(result.status, STATUS_FAILED)
            self.assertIn("checked twice", result.error)
            self.assertEqual(fake.probes["segment_00001.mkv"], 2)
            self.assertEqual(fake.probes["segment_00000.mkv"], 1)   # a readable one is not probed again
            self.assertTrue(any("checking again" in line for line in logs.output))

    def test_segment_that_reads_on_the_second_probe_is_encoded(self) -> None:
        # The session 036 / 097 failure: one probe of an intact segment fails, the next works.
        with TemporaryDirectory() as tmp:
            fake = FakeFfmpeg(output_seconds=20.0, flaky={"segment_00001.mkv": 1})
            with fake.patch():
                with self.assertLogs(enc.LOGGER, level="INFO") as logs:
                    result = enc.encode_job(FAKE_TOOLS, self._job(tmp), (PROFILE_CPU,))
            self.assertEqual(result.status, STATUS_SUCCESS)
            self.assertEqual(len(fake.encodes), 1)
            self.assertEqual(fake.probes["segment_00001.mkv"], 2)
            # Success also proves the recovered segment counted toward the expected length:
            # leaving its 10 s out would make the 20 s output fail the length check.
            self.assertTrue(any("read on the second try" in line for line in logs.output))

    def test_second_probe_waits_the_retry_delay(self) -> None:
        with TemporaryDirectory() as tmp:
            fake = FakeFfmpeg(output_seconds=20.0, flaky={"segment_00000.mkv": 1})
            with fake.patch(), mock.patch.object(enc, "PROBE_RETRY_DELAY_SECONDS", 1.5), \
                    mock.patch.object(enc.time, "sleep") as sleep:
                result = enc.encode_job(FAKE_TOOLS, self._job(tmp), (PROFILE_CPU,))
            self.assertEqual(result.status, STATUS_SUCCESS)
            sleep.assert_called_once_with(1.5)

    def test_all_segments_readable_means_no_pause_and_no_second_probe(self) -> None:
        with TemporaryDirectory() as tmp:
            fake = FakeFfmpeg(output_seconds=20.0)
            with fake.patch(), mock.patch.object(enc, "PROBE_RETRY_DELAY_SECONDS", 1.5), \
                    mock.patch.object(enc.time, "sleep") as sleep:
                result = enc.encode_job(FAKE_TOOLS, self._job(tmp), (PROFILE_CPU,))
            self.assertEqual(result.status, STATUS_SUCCESS)
            sleep.assert_not_called()
            self.assertEqual(fake.probes["segment_00000.mkv"], 1)
            self.assertEqual(fake.probes["segment_00001.mkv"], 1)

    def test_empty_segment_is_left_out_of_the_concat_list(self) -> None:
        with TemporaryDirectory() as tmp:
            fake = FakeFfmpeg(output_seconds=20.0)
            with fake.patch():
                result = enc.encode_job(FAKE_TOOLS, self._job(tmp, empty_tail=True), (PROFILE_CPU,))
            self.assertEqual(result.status, STATUS_SUCCESS)
            self.assertEqual(fake.concat_lists[0].count("file '"), 2)
            self.assertNotIn("segment_00002", fake.concat_lists[0])

    def test_audio_leak_is_trimmed_and_taken_off_the_expected_length(self) -> None:
        with TemporaryDirectory() as tmp:
            fake = FakeFfmpeg(output_seconds=18.0)   # 20 s of segments minus a 2 s leak
            with fake.patch(leak=2.0):
                result = enc.encode_job(FAKE_TOOLS, self._job(tmp), (PROFILE_CPU,))
            self.assertEqual(result.status, STATUS_SUCCESS)
            self.assertIn("-ss", fake.encodes[0])
            self.assertEqual(result.media_seconds, 18.0)

    def test_no_segments_fails(self) -> None:
        with TemporaryDirectory() as tmp:
            job = EncodeJob("g/c", Path(tmp) / "out.mp4", ())
            self.assertEqual(enc.encode_job(FAKE_TOOLS, job, (PROFILE_CPU,)).status, STATUS_FAILED)

    def _level_used(self, video_format) -> str:
        with TemporaryDirectory() as tmp:
            fake = FakeFfmpeg(output_seconds=20.0, video_format=video_format)
            with fake.patch():
                result = enc.encode_job(FAKE_TOOLS, self._job(tmp), (PROFILE_NVENC,))
            self.assertEqual(result.status, STATUS_SUCCESS)
            command = fake.encodes[0]
            return command[command.index("-level") + 1]

    def test_1080p30_is_encoded_at_level_4_1(self) -> None:
        self.assertEqual(self._level_used((1920, 1080, 30.0)), "4.1")

    def test_1080p60_is_encoded_at_level_4_2(self) -> None:
        # The recorded segments' real format decides the level, so a 60 fps
        # session reaches NVENC with a level it accepts.
        self.assertEqual(self._level_used((1920, 1080, 60.0)), "4.2")

    def test_unreadable_format_uses_a_level_that_covers_1080p60(self) -> None:
        self.assertEqual(self._level_used(None), "4.2")


class ProbeDurationTests(unittest.TestCase):
    """`probe_duration` returns None on any failure and logs which kind."""

    def test_a_timeout_is_logged_as_a_timeout(self) -> None:
        timed_out = subprocess.TimeoutExpired("ffprobe", enc.PROBE_TIMEOUT_SECONDS)
        with mock.patch.object(enc, "_run", side_effect=timed_out):
            with self.assertLogs(enc.LOGGER, level="WARNING") as logs:
                self.assertIsNone(enc.probe_duration("ffprobe", Path("segment_00100.mkv")))
        self.assertIn("timed out", logs.output[0])
        self.assertIn("segment_00100.mkv", logs.output[0])

    def test_ffprobe_that_cannot_start_is_logged(self) -> None:
        with mock.patch.object(enc, "_run", side_effect=OSError("no such file")):
            with self.assertLogs(enc.LOGGER, level="WARNING") as logs:
                self.assertIsNone(enc.probe_duration("ffprobe", Path("segment_00001.mkv")))
        self.assertIn("could not run", logs.output[0])

    def test_no_duration_in_the_output_is_logged_with_ffprobes_message(self) -> None:
        result = subprocess.CompletedProcess([], 1, "", "EBML header parsing failed\n")
        with mock.patch.object(enc, "_run", return_value=result):
            with self.assertLogs(enc.LOGGER, level="WARNING") as logs:
                self.assertIsNone(enc.probe_duration("ffprobe", Path("segment_00001.mkv")))
        self.assertIn("EBML header parsing failed", logs.output[0])

    def test_a_duration_is_returned_without_a_warning(self) -> None:
        result = subprocess.CompletedProcess([], 0, "4.000000\n", "")
        with mock.patch.object(enc, "_run", return_value=result):
            with self.assertNoLogs(enc.LOGGER, level="WARNING"):
                self.assertEqual(enc.probe_duration("ffprobe", Path("segment_00001.mkv")), 4.0)


class RunJobsTests(unittest.TestCase):
    def test_existing_output_is_skipped_and_progress_reported(self) -> None:
        with TemporaryDirectory() as tmp:
            done = _touch(Path(tmp) / "done.mp4")
            todo = Path(tmp) / "todo.mp4"
            jobs = [EncodeJob("a/b", done, ()), EncodeJob("c/d", todo, ())]
            calls: list[tuple[int, int, str]] = []

            def fake_encode(tools, job, chain):
                return enc.EncodeResult(job.label, job.out, STATUS_SUCCESS)

            with mock.patch.object(enc, "encode_job", fake_encode):
                results = enc.run_jobs(FAKE_TOOLS, jobs, (PROFILE_CPU,),
                                       progress_callback=lambda *a: calls.append(a))
            self.assertEqual([r.status for r in results], [STATUS_SKIPPED, STATUS_SUCCESS])
            self.assertEqual(calls, [(1, 2, "a/b"), (2, 2, "c/d")])

    def test_overwrite_re_encodes_existing_output(self) -> None:
        with TemporaryDirectory() as tmp:
            done = _touch(Path(tmp) / "done.mp4")
            with mock.patch.object(enc, "encode_job",
                                   lambda t, j, c: enc.EncodeResult(j.label, j.out, STATUS_SUCCESS)):
                results = enc.run_jobs(FAKE_TOOLS, [EncodeJob("a/b", done, ())], (PROFILE_CPU,), overwrite=True)
            self.assertEqual(results[0].status, STATUS_SUCCESS)

    def test_zero_byte_output_is_not_treated_as_done(self) -> None:
        with TemporaryDirectory() as tmp:
            self.assertFalse(enc.already_encoded(_touch(Path(tmp) / "x.mp4", b"")))
            self.assertFalse(enc.already_encoded(Path(tmp) / "missing.mp4"))

    def test_one_failure_does_not_stop_the_rest_and_bad_callback_is_survived(self) -> None:
        with TemporaryDirectory() as tmp:
            jobs = [EncodeJob("a", Path(tmp) / "a.mp4", ()), EncodeJob("b", Path(tmp) / "b.mp4", ())]
            statuses = iter([STATUS_FAILED, STATUS_SUCCESS])

            def fake_encode(tools, job, chain):
                return enc.EncodeResult(job.label, job.out, next(statuses))

            def boom(*args):
                raise RuntimeError("dialog gone")

            with mock.patch.object(enc, "encode_job", fake_encode):
                with self.assertLogs(enc.LOGGER, level="ERROR"):
                    results = enc.run_jobs(FAKE_TOOLS, jobs, (PROFILE_CPU,), progress_callback=boom)
            self.assertEqual([r.status for r in results], [STATUS_FAILED, STATUS_SUCCESS])


class ProcessSessionTests(unittest.TestCase):
    def _session_with_segment(self, tmp: str, state: str) -> Path:
        session = _write_session(Path(tmp), state=state)
        _touch(session / "recording" / "game_001" / "cam_a" / "segment_00000.mkv")
        return session

    def _fake_run_jobs(self, status: str):
        def fake(tools, jobs, chain, **kwargs):
            return [enc.EncodeResult(j.label, j.out, status) for j in jobs]
        return fake

    def test_dirty_session_is_finalized_after_success(self) -> None:
        with TemporaryDirectory() as tmp:
            session = self._session_with_segment(tmp, "dirty")
            with mock.patch.object(enc, "run_jobs", self._fake_run_jobs(STATUS_SUCCESS)):
                outcome = enc.process_session(session, FAKE_TOOLS, (PROFILE_CPU,))
            self.assertEqual(outcome, OUTCOME_DONE)
            manifest = enc.read_manifest(session)
            self.assertEqual(manifest["state"], "finalized")
            self.assertIn("finalized_at", manifest)
            self.assertFalse((session / enc.LOCK_FILENAME).exists())

    def test_failure_leaves_the_manifest_alone(self) -> None:
        with TemporaryDirectory() as tmp:
            session = self._session_with_segment(tmp, "dirty")
            with mock.patch.object(enc, "run_jobs", self._fake_run_jobs(STATUS_FAILED)):
                outcome = enc.process_session(session, FAKE_TOOLS, (PROFILE_CPU,))
            self.assertEqual(outcome, OUTCOME_FAILED)
            self.assertEqual(enc.read_manifest(session)["state"], "dirty")
            self.assertFalse((session / enc.LOCK_FILENAME).exists())

    def test_live_session_is_skipped_unless_forced(self) -> None:
        with TemporaryDirectory() as tmp:
            session = self._session_with_segment(tmp, "recording")
            with mock.patch.object(enc, "run_jobs", side_effect=self._fake_run_jobs(STATUS_SUCCESS)) as run:
                self.assertEqual(enc.process_session(session, FAKE_TOOLS, (PROFILE_CPU,)), OUTCOME_SKIPPED)
                run.assert_not_called()
                self.assertEqual(enc.process_session(session, FAKE_TOOLS, (PROFILE_CPU,), force=True), OUTCOME_DONE)
            # Forced onto a non-finalizable state: encode, but never rewrite the state.
            self.assertEqual(enc.read_manifest(session)["state"], "recording")

    def test_forced_archived_session_is_not_moved_back_to_finalized(self) -> None:
        with TemporaryDirectory() as tmp:
            session = self._session_with_segment(tmp, "archived")
            with mock.patch.object(enc, "run_jobs", self._fake_run_jobs(STATUS_SUCCESS)):
                enc.process_session(session, FAKE_TOOLS, (PROFILE_CPU,), force=True)
            self.assertEqual(enc.read_manifest(session)["state"], "archived")

    def test_missing_manifest_fails_and_empty_session_is_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            bare = Path(tmp) / "session_001"
            bare.mkdir()
            self.assertEqual(enc.process_session(bare, FAKE_TOOLS, (PROFILE_CPU,)), OUTCOME_FAILED)
            empty = _write_session(Path(tmp), "session_002")
            self.assertEqual(enc.process_session(empty, FAKE_TOOLS, (PROFILE_CPU,)), OUTCOME_SKIPPED)

    def test_lock_held_by_another_run_fails_without_encoding(self) -> None:
        with TemporaryDirectory() as tmp:
            session = self._session_with_segment(tmp, "finalized")
            (session / enc.LOCK_FILENAME).write_text(str(os.getpid()))
            with mock.patch.object(enc, "run_jobs", side_effect=self._fake_run_jobs(STATUS_SUCCESS)) as run:
                self.assertEqual(enc.process_session(session, FAKE_TOOLS, (PROFILE_CPU,)), OUTCOME_FAILED)
                run.assert_not_called()
            self.assertTrue((session / enc.LOCK_FILENAME).exists())   # not ours to remove

    def test_dry_run_needs_no_ffmpeg_and_writes_nothing(self) -> None:
        with TemporaryDirectory() as tmp:
            session = self._session_with_segment(tmp, "finalized")
            self.assertEqual(enc.process_session(session, None, (), dry_run=True), OUTCOME_DONE)
            self.assertFalse((session / "processed").exists())
            self.assertFalse((session / enc.LOCK_FILENAME).exists())


class MainTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(enc.logging, "basicConfig")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_sessions_named_is_a_usage_error(self) -> None:
        self.assertEqual(enc.main([]), 2)

    def test_missing_ffmpeg_exits_2(self) -> None:
        with TemporaryDirectory() as tmp:
            _write_session(Path(tmp))
            with mock.patch.object(enc, "locate_tools", side_effect=enc.FfmpegNotFoundError("nope")):
                self.assertEqual(enc.main(["session_001", "--root", tmp]), 2)

    def test_named_session_in_wrong_state_exits_2_but_under_all_exits_0(self) -> None:
        with TemporaryDirectory() as tmp:
            _write_session(Path(tmp), state="created")
            self.assertEqual(enc.main(["session_001", "--root", tmp, "--dry-run"]), 2)
            self.assertEqual(enc.main(["--all", "--root", tmp, "--dry-run"]), 0)

    def test_failed_session_exits_1(self) -> None:
        with TemporaryDirectory() as tmp:
            (Path(tmp) / "sessions" / "session_001").mkdir(parents=True)   # no session.json
            self.assertEqual(enc.main(["session_001", "--root", tmp, "--dry-run"]), 1)

    def test_no_gpu_flag_gives_a_cpu_only_chain(self) -> None:
        with TemporaryDirectory() as tmp:
            _write_session(Path(tmp))
            seen: list[tuple[str, ...]] = []
            with mock.patch.object(enc, "locate_tools", return_value=FAKE_TOOLS), \
                    mock.patch.object(enc, "process_session",
                                      side_effect=lambda s, t, chain, **kw: seen.append(tuple(chain)) or OUTCOME_DONE):
                enc.main(["session_001", "--root", tmp, "--no-gpu"])
            self.assertEqual(seen, [(PROFILE_CPU,)])

    def test_legacy_gpu_flag_is_still_accepted(self) -> None:
        self.assertEqual(enc._parse_args(["--gpu", "session_001"]).sessions, ["session_001"])


class ProfilePlanningTests(unittest.TestCase):
    def test_gpu_off_is_cpu_only(self) -> None:
        self.assertEqual(enc.plan_profiles(FAKE_TOOLS, gpu=False), (PROFILE_CPU,))

    def test_build_without_nvenc_is_cpu_only(self) -> None:
        with mock.patch.object(enc, "has_encoder", return_value=False):
            self.assertEqual(enc.plan_profiles(FAKE_TOOLS), (PROFILE_CPU,))

    def test_nvenc_that_fails_its_test_encode_drops_every_gpu_profile(self) -> None:
        tested: list[str] = []

        def works(tools, profile, clip, directory):
            tested.append(profile)
            return False

        with mock.patch.object(enc, "has_encoder", return_value=True), \
                mock.patch.object(enc, "_make_probe_clip", return_value=Path("clip.mkv")), \
                mock.patch.object(enc, "_profile_works", works):
            self.assertEqual(enc.plan_profiles(FAKE_TOOLS), (PROFILE_CPU,))
        self.assertEqual(tested, [PROFILE_NVENC])   # the Intel variant is not even tried

    def test_full_gpu_chain_when_everything_works(self) -> None:
        with mock.patch.object(enc, "has_encoder", return_value=True), \
                mock.patch.object(enc, "has_decoder", return_value=True), \
                mock.patch.object(enc, "_make_probe_clip", return_value=Path("clip.mkv")), \
                mock.patch.object(enc, "_profile_works", return_value=True):
            self.assertEqual(enc.plan_profiles(FAKE_TOOLS), (PROFILE_QSV_NVENC, PROFILE_NVENC, PROFILE_CPU))

    def test_missing_intel_decoder_keeps_nvenc(self) -> None:
        with mock.patch.object(enc, "has_encoder", return_value=True), \
                mock.patch.object(enc, "has_decoder", return_value=False), \
                mock.patch.object(enc, "_make_probe_clip", return_value=Path("clip.mkv")), \
                mock.patch.object(enc, "_profile_works", return_value=True):
            self.assertEqual(enc.plan_profiles(FAKE_TOOLS), (PROFILE_NVENC, PROFILE_CPU))

    def test_intel_decode_that_fails_its_test_keeps_nvenc(self) -> None:
        with mock.patch.object(enc, "has_encoder", return_value=True), \
                mock.patch.object(enc, "has_decoder", return_value=True), \
                mock.patch.object(enc, "_make_probe_clip", return_value=Path("clip.mkv")), \
                mock.patch.object(enc, "_profile_works",
                                  side_effect=lambda t, profile, c, d: profile != PROFILE_QSV_NVENC):
            self.assertEqual(enc.plan_profiles(FAKE_TOOLS), (PROFILE_NVENC, PROFILE_CPU))


def _real_tools() -> Tools | None:
    try:
        return enc.locate_tools()
    except enc.FfmpegNotFoundError:
        return None


@unittest.skipUnless(_real_tools(), "ffmpeg/ffprobe not available")
class RealFfmpegTests(unittest.TestCase):
    """Runs the real binaries on tiny generated clips (CPU profile only)."""

    def setUp(self) -> None:
        self.tools = _real_tools()
        # The damaged-segment test would otherwise wait out the second-look pause.
        patcher = mock.patch.object(enc, "PROBE_RETRY_DELAY_SECONDS", 0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _segment(self, path: Path, seconds: int, *, video_delay: float = 0.0) -> Path:
        """An MJPEG + Opus MKV like the recorder writes; `video_delay` makes an audio-only prefix."""
        path.parent.mkdir(parents=True, exist_ok=True)
        video = ["-itsoffset", str(video_delay)] if video_delay else []
        audio_seconds = seconds + video_delay
        command = [self.tools.ffmpeg, "-v", "error", "-y",
                   "-f", "lavfi", "-i", f"sine=frequency=440:duration={audio_seconds}",
                   *video, "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=320x240:rate=30",
                   "-map", "1:v", "-map", "0:a", "-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-q:v", "5",
                   "-c:a", "libopus", str(path)]
        subprocess.run(command, check=True, capture_output=True)
        return path

    def _duration(self, path: Path) -> float:
        value = enc.probe_duration(self.tools.ffprobe, path)
        self.assertIsNotNone(value, f"{path} unreadable")
        return value

    def test_end_to_end_names_trims_empty_tail_and_finalizes(self) -> None:
        with TemporaryDirectory() as tmp:
            session = _write_session(Path(tmp), state="dirty")
            camera = session / "recording" / "game_002" / "cam_a"
            self._segment(camera / "segment_00000.mkv", 2, video_delay=1.0)   # 1 s audio-only prefix
            self._segment(camera / "segment_00001.mkv", 2)
            _touch(camera / "segment_00002.mkv", b"")                          # never-written tail

            outcome = enc.process_session(session, self.tools, (PROFILE_CPU,))

            self.assertEqual(outcome, OUTCOME_DONE)
            out = session / "processed" / "2026-11-28_1900_game2_Cam_A.mp4"
            self.assertTrue(out.exists())
            self.assertAlmostEqual(self._duration(out), 4.0, delta=0.3)       # 5 s of source minus the 1 s leak
            self.assertEqual(enc.read_manifest(session)["state"], "finalized")
            self.assertEqual(list((session / "processed").glob("*.partial.mp4")), [])

    def test_damaged_segment_is_refused_and_nothing_is_published(self) -> None:
        with TemporaryDirectory() as tmp:
            session = _write_session(Path(tmp), state="dirty")
            camera = session / "recording" / "game_001" / "cam_a"
            self._segment(camera / "segment_00000.mkv", 1)
            _touch(camera / "segment_00001.mkv", b"this is not a matroska file")

            outcome = enc.process_session(session, self.tools, (PROFILE_CPU,))

            self.assertEqual(outcome, OUTCOME_FAILED)
            self.assertEqual(list((session / "processed").glob("*.mp4")), [])
            self.assertEqual(enc.read_manifest(session)["state"], "dirty")

    def test_rerun_skips_finished_output(self) -> None:
        with TemporaryDirectory() as tmp:
            session = _write_session(Path(tmp))
            self._segment(session / "recording" / "game_001" / "cam_a" / "segment_00000.mkv", 1)
            self.assertEqual(enc.process_session(session, self.tools, (PROFILE_CPU,)), OUTCOME_DONE)
            out = next((session / "processed").glob("*.mp4"))
            first = out.stat().st_mtime_ns
            self.assertEqual(enc.process_session(session, self.tools, (PROFILE_CPU,)), OUTCOME_DONE)
            self.assertEqual(out.stat().st_mtime_ns, first)

    def test_cpu_probe_clip_can_be_built_and_cpu_profile_works(self) -> None:
        with TemporaryDirectory() as tmp:
            clip = enc._make_probe_clip(self.tools, Path(tmp))
            self.assertIsNotNone(clip)
            self.assertTrue(enc._profile_works(self.tools, PROFILE_CPU, clip, Path(tmp)))

    def test_probe_video_format_reads_a_real_segment(self) -> None:
        with TemporaryDirectory() as tmp:
            segment = self._segment(Path(tmp) / "segment_00000.mkv", 1)
            self.assertEqual(enc.probe_video_format(self.tools.ffprobe, segment), (320, 240, 30.0))

    def _nvenc_available(self, tmp: Path) -> bool:
        if not enc.has_encoder(self.tools.ffmpeg, enc.GPU_ENCODER):
            return False
        clip = enc._make_probe_clip(self.tools, tmp)
        return clip is not None and enc._profile_works(self.tools, PROFILE_NVENC, clip, tmp)

    def test_1080p60_encodes_on_the_gpu_with_the_chosen_level(self) -> None:
        """Skipped without a working NVENC. With one it guards the real bug:
        NVENC rejected `-level 4.1` for 1080p60 ("Invalid argument")."""
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            if not self._nvenc_available(directory):
                self.skipTest("no working NVENC encoder on this machine")
            clip = directory / "segment_00000.mkv"
            subprocess.run(
                [self.tools.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=1:size=1920x1080:rate=60",
                 "-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-q:v", "5", str(clip)],
                check=True, capture_output=True)
            video_format = enc.probe_video_format(self.tools.ffprobe, clip)
            self.assertEqual(video_format, (1920, 1080, 60.0))
            level = enc.h264_level(*video_format)
            self.assertEqual(level, "4.2")
            listing = directory / "list.txt"
            listing.write_text(enc.concat_line(clip), encoding="utf-8")
            out = directory / "out.mp4"
            result = subprocess.run(
                enc.build_command(self.tools.ffmpeg, listing, out, PROFILE_NVENC, level=level),
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr[-400:])
            self.assertGreater(out.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
