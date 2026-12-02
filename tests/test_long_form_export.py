"""Phase 8.B — long-form MP4 export tests.

The encoding itself (argument building, GPU/CPU profiles, the audio-leak
trim, length verification, atomic output) lives in `app/tools/mp4_encode.py`
and is tested in `tests/test_mp4_encode.py`. These tests cover what
`long_form_export` adds around it:

  - `LongFormExporter` locating ffmpeg/ffprobe and choosing its profiles.
  - `export` turning an engine outcome into an `ExportResult`.
  - The CLI (`post_session_processor.main`) exit codes.
  - The whole in-app path (`run_post_process`) against real ffmpeg, which
    is skipped when ffmpeg cannot be found.

Everything else stubs `mp4_encode._run`, so no GPU or ffmpeg is needed.
"""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from app.core.models import (
    CLIP_TYPE_PRE_GAME,
    EXPORT_STATUS_SUCCESS,
    SEGMENT_STATE_COMPLETE,
    Clip,
    Segment,
)
from app.storage.metadata_db import MetadataDb
from app.tools import mp4_encode
from app.tools.long_form_export import (
    ExportResult,
    FfmpegNotFoundError,
    LongFormExporter,
    export_all,
)
from app.tools.post_session_processor import LongFormPlanItem, run_post_process


def _plan_item(
    *,
    game_subdir: str = "game_001",
    feed_id: str = "ndi_main",
    output_path: Path | None = None,
    segment_paths: tuple[Path, ...] = (),
) -> LongFormPlanItem:
    return LongFormPlanItem(
        game_subdir=game_subdir,
        feed_id=feed_id,
        segment_count=len(segment_paths),
        total_duration_ns=4_000_000_000 * len(segment_paths),
        output_path=output_path or Path("/tmp/out.mp4"),
        segment_paths=segment_paths,
    )


def _fake_binaries(directory: Path) -> Path:
    """Placeholder ffmpeg + ffprobe files; returns the ffmpeg path."""
    suffix = ".exe" if os.name == "nt" else ""
    ffmpeg = directory / f"ffmpeg{suffix}"
    ffmpeg.write_bytes(b"")
    (directory / f"ffprobe{suffix}").write_bytes(b"")
    return ffmpeg


class FfmpegResolutionTests(unittest.TestCase):
    def test_explicit_path_used_when_exists(self) -> None:
        with TemporaryDirectory() as tmp:
            ffmpeg = _fake_binaries(Path(tmp))
            exporter = LongFormExporter(ffmpeg_path=ffmpeg)
            self.assertEqual(exporter.ffmpeg_path, ffmpeg.resolve())

    def test_explicit_path_missing_raises(self) -> None:
        with self.assertRaises(FfmpegNotFoundError) as cm:
            LongFormExporter(ffmpeg_path=Path("/nonexistent/ffmpeg.exe"))
        self.assertIn("does not exist", str(cm.exception))

    def test_ffprobe_is_required_alongside_ffmpeg(self) -> None:
        # The unreadable-segment check and the length check both need it.
        with TemporaryDirectory() as tmp:
            suffix = ".exe" if os.name == "nt" else ""
            ffmpeg = Path(tmp) / f"ffmpeg{suffix}"
            ffmpeg.write_bytes(b"")
            with mock.patch("app.tools.mp4_encode.shutil.which", return_value=None):
                with self.assertRaises(FfmpegNotFoundError) as cm:
                    LongFormExporter(ffmpeg_path=ffmpeg)
            self.assertIn("ffprobe", str(cm.exception))

    def test_path_lookup_when_no_override(self) -> None:
        # `shutil.which` returns whatever the OS PATH lookup yielded;
        # `Path()` normalizes, so compare via Path equality (avoids
        # "/" vs "\\" portability issues on Windows).
        with mock.patch("app.tools.mp4_encode.shutil.which") as which:
            which.return_value = "/fake/bin/ffmpeg"
            exporter = LongFormExporter()
            self.assertEqual(exporter.ffmpeg_path, Path("/fake/bin/ffmpeg"))

    def test_missing_ffmpeg_raises_with_install_hint(self) -> None:
        with mock.patch("app.tools.mp4_encode.shutil.which", return_value=None), \
                mock.patch.object(mp4_encode, "FALLBACK_FFMPEG_DIRS", ()):
            with self.assertRaises(FfmpegNotFoundError) as cm:
                LongFormExporter()
            self.assertIn("not found", str(cm.exception))
            self.assertIn("pacman", str(cm.exception))


class ProfileSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ffmpeg = _fake_binaries(Path(self._tmp.name))

    def test_pinned_profiles_skip_the_gpu_probe(self) -> None:
        with mock.patch("app.tools.long_form_export.plan_profiles") as plan:
            exporter = LongFormExporter(ffmpeg_path=self.ffmpeg, profiles=("cpu",))
            self.assertEqual(exporter.profiles, ("cpu",))
        plan.assert_not_called()

    def test_profiles_are_worked_out_lazily_and_once(self) -> None:
        with mock.patch(
            "app.tools.long_form_export.plan_profiles",
            return_value=("qsv+nvenc", "nvenc", "cpu"),
        ) as plan:
            exporter = LongFormExporter(ffmpeg_path=self.ffmpeg)
            plan.assert_not_called()   # constructing (or a --dry-run) costs nothing
            self.assertEqual(exporter.profiles, ("qsv+nvenc", "nvenc", "cpu"))
            exporter.profiles
        plan.assert_called_once()
        self.assertTrue(plan.call_args.kwargs["gpu"])

    def test_gpu_false_is_passed_through(self) -> None:
        with mock.patch(
            "app.tools.long_form_export.plan_profiles", return_value=("cpu",)
        ) as plan:
            LongFormExporter(ffmpeg_path=self.ffmpeg, gpu=False).profiles
        self.assertFalse(plan.call_args.kwargs["gpu"])


class FakeEngine:
    """Stands in for ffmpeg/ffprobe at the engine's three subprocess seams."""

    def __init__(self, *, returncode: int = 0, stderr: str = "",
                 fail_gpu: bool = False, segment_seconds: float = 4.0,
                 output_seconds: float = 8.0) -> None:
        self.returncode = returncode
        self.stderr = stderr
        self.fail_gpu = fail_gpu
        self.segment_seconds = segment_seconds
        self.output_seconds = output_seconds
        self.commands: list[list[str]] = []
        self.concat_lists: list[str] = []
        self.concat_paths: list[Path] = []

    def run(self, command, **kwargs):
        command = list(command)
        self.commands.append(command)
        concat_path = Path(command[command.index("-i") + 1])
        self.concat_paths.append(concat_path)
        self.concat_lists.append(concat_path.read_text(encoding="utf-8"))
        rc = self.returncode
        if self.fail_gpu and "h264_nvenc" in command:
            rc = 1
        if rc != 0:
            return subprocess.CompletedProcess(command, rc, "", self.stderr or "gpu failed")
        Path(command[-1]).write_bytes(b"x" * 100)
        return subprocess.CompletedProcess(command, 0, "", "")

    def probe(self, ffprobe, path):
        return self.output_seconds if Path(path).suffix == ".mp4" else self.segment_seconds

    def patch(self):
        return mock.patch.multiple(
            mp4_encode,
            _run=self.run,
            probe_duration=self.probe,
            probe_audio_leak=lambda ffprobe, segment: 0.0,
            probe_video_format=lambda ffprobe, segment: (1920, 1080, 30.0),
        )


class ExportTests(unittest.TestCase):
    """Drive `LongFormExporter.export` against the stubbed engine seams."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.ffmpeg = _fake_binaries(self.tmp)
        self.out = self.tmp / "processed" / "2026-11-28_1900_game1_Cam.mp4"
        self.segments = []
        for i in range(2):
            seg = self.tmp / f"seg_{i:02d}.mkv"
            seg.write_bytes(b"seg")
            self.segments.append(seg)

    def _exporter(self, profiles=("cpu",)) -> LongFormExporter:
        return LongFormExporter(ffmpeg_path=self.ffmpeg, profiles=profiles)

    def test_no_segments_returns_failed_without_running_ffmpeg(self) -> None:
        item = _plan_item(output_path=self.out)
        fake = FakeEngine()
        with fake.patch():
            result = self._exporter().export(item, [])
        self.assertEqual(fake.commands, [])
        self.assertEqual(result.status, "failed")
        self.assertIn("no segments", result.error_message)

    def test_success_returns_size_profile_and_publishes_atomically(self) -> None:
        item = _plan_item(output_path=self.out, segment_paths=tuple(self.segments))
        fake = FakeEngine()
        with fake.patch():
            result = self._exporter().export(item, self.segments)

        self.assertEqual(result.status, "success")
        self.assertEqual(result.output_path, self.out)
        self.assertEqual(result.size_bytes, 100)
        self.assertEqual(result.profile, "cpu")
        self.assertIsNone(result.error_message)
        self.assertTrue(result.started_at and result.finalized_at)
        self.assertTrue(self.out.exists())
        self.assertFalse(self.out.with_suffix(".partial.mp4").exists())
        # ffmpeg wrote to .partial.mp4; the final name appears only after the check.
        self.assertTrue(fake.commands[0][-1].endswith(".partial.mp4"))
        # The concat list named both segments, in order.
        lines = [l for l in fake.concat_lists[0].splitlines() if l.strip()]
        self.assertEqual(len(lines), 2)
        self.assertIn("seg_00.mkv", lines[0])
        self.assertIn("seg_01.mkv", lines[1])
        # Source files are never modified.
        self.assertTrue(all(s.read_bytes() == b"seg" for s in self.segments))

    def test_failure_captures_stderr_and_publishes_nothing(self) -> None:
        item = _plan_item(output_path=self.out, segment_paths=tuple(self.segments))
        fake = FakeEngine(returncode=1, stderr="ffmpeg: invalid file foo.mkv")
        with fake.patch():
            result = self._exporter().export(item, self.segments)
        self.assertEqual(result.status, "failed")
        self.assertIn("exited 1", result.error_message)
        self.assertIn("invalid file foo.mkv", result.error_message)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.out.with_suffix(".partial.mp4").exists())

    def test_concat_list_cleaned_up_after_run(self) -> None:
        item = _plan_item(output_path=self.out, segment_paths=tuple(self.segments))
        fake = FakeEngine()
        with fake.patch():
            self._exporter().export(item, self.segments)
        self.assertEqual(len(fake.concat_paths), 1)
        self.assertFalse(fake.concat_paths[0].exists())

    def test_failed_gpu_profile_falls_back_and_the_result_says_which_worked(self) -> None:
        item = _plan_item(output_path=self.out, segment_paths=tuple(self.segments))
        fake = FakeEngine(fail_gpu=True)
        with fake.patch():
            result = self._exporter(profiles=("qsv+nvenc", "nvenc", "cpu")).export(item, self.segments)
        self.assertEqual(result.status, "success")
        self.assertEqual(result.profile, "cpu")
        self.assertEqual(len(fake.commands), 3)

    def test_empty_segment_files_are_not_encoded(self) -> None:
        empty = self.tmp / "seg_empty.mkv"
        empty.write_bytes(b"")
        item = _plan_item(output_path=self.out, segment_paths=(empty,))
        fake = FakeEngine()
        with fake.patch():
            result = self._exporter().export(item, [empty])
        self.assertEqual(result.status, "failed")
        self.assertIn("no non-empty segments", result.error_message)
        self.assertEqual(fake.commands, [])

    def test_wrong_length_output_is_reported_failed(self) -> None:
        item = _plan_item(output_path=self.out, segment_paths=tuple(self.segments))
        fake = FakeEngine(output_seconds=3.0)   # segments total 8 s
        with fake.patch():
            result = self._exporter().export(item, self.segments)
        self.assertEqual(result.status, "failed")
        self.assertIn("3.0s", result.error_message)
        self.assertFalse(self.out.exists())


class ExportAllTests(unittest.TestCase):
    def test_iterates_all_items_collecting_results(self) -> None:
        items = [
            _plan_item(game_subdir=f"game_{i:03d}")
            for i in range(1, 4)
        ]
        exporter = mock.Mock(spec=LongFormExporter)
        exporter.export.side_effect = [
            ExportResult(plan_item=items[0], status="success", output_path=items[0].output_path),
            ExportResult(plan_item=items[1], status="failed", output_path=items[1].output_path, error_message="boom"),
            ExportResult(plan_item=items[2], status="success", output_path=items[2].output_path),
        ]
        results = export_all(exporter, items, segment_paths_for=lambda i: [])
        self.assertEqual([r.status for r in results], ["success", "failed", "success"])
        self.assertEqual(exporter.export.call_count, 3)


class MainCliEncodingTests(unittest.TestCase):
    """End-to-end main(): verifies dry-run, ffmpeg-missing, and the
    success/failure exit codes via the stubbed engine."""

    def setUp(self) -> None:
        self._temp_dir = TemporaryDirectory()
        base = Path(self._temp_dir.name)
        self.sessions_root = base / "sessions"
        self.session_dir = self.sessions_root / "session_001"
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = base / "metadata.db"

        # Create a finalized session manifest + DB with one segment
        # so build_plan returns one artifact.
        manifest = {
            "session_id": "session_001",
            "state": "finalized",
            "created_at": "2026-04-28T00:00:00+00:00",
            "finalized_at": "2026-04-28T01:00:00+00:00",
        }
        (self.session_dir / "session.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        from test_metadata_db_segments import _make_segment  # type: ignore[import-not-found]

        recording = self.session_dir / "recording"
        self.seg_path = recording / "game_001" / "ndi_main" / "segment_00000.mkv"
        self.seg_path.parent.mkdir(parents=True, exist_ok=True)
        self.seg_path.write_bytes(b"seg")

        db = MetadataDb(self.db_path)
        try:
            db.create_session(
                session_id="session_001",
                source_name="Test",
                started_at="2026-04-28T00:00:00+00:00",
            )
            db.insert_segment(_make_segment(
                fragment_index=0, file_path=str(self.seg_path)
            ))
        finally:
            db.close()

    def tearDown(self) -> None:
        self._temp_dir.cleanup()

    def test_dry_run_returns_zero_without_invoking_ffmpeg(self) -> None:
        from app.tools.post_session_processor import main
        with mock.patch.object(mp4_encode, "_run") as run:
            rc = main([
                str(self.session_dir),
                "--metadata-db", str(self.db_path),
                "--dry-run",
            ])
        run.assert_not_called()
        self.assertEqual(rc, 0)

    def test_missing_ffmpeg_returns_two(self) -> None:
        from app.tools.post_session_processor import main
        with mock.patch("app.tools.mp4_encode.shutil.which", return_value=None), \
                mock.patch.object(mp4_encode, "FALLBACK_FFMPEG_DIRS", ()):
            rc = main([
                str(self.session_dir),
                "--metadata-db", str(self.db_path),
            ])
        self.assertEqual(rc, 2)

    def test_main_returns_zero_when_all_succeed(self) -> None:
        from app.tools.post_session_processor import main
        with TemporaryDirectory() as fakebin_dir:
            fake_ffmpeg = _fake_binaries(Path(fakebin_dir))
            fake = FakeEngine(segment_seconds=4.0, output_seconds=4.0)
            with fake.patch():
                rc = main([
                    str(self.session_dir),
                    "--metadata-db", str(self.db_path),
                    "--ffmpeg-path", str(fake_ffmpeg),
                    "--no-gpu",
                ])
        self.assertEqual(rc, 0)
        # One flat MP4 in processed/, no game folder.
        produced = [p for p in (self.session_dir / "processed").iterdir() if p.suffix == ".mp4"]
        self.assertEqual(len(produced), 1)
        self.assertTrue(produced[0].name.endswith("_game1_ndi_main.mp4"))
        self.assertFalse((self.session_dir / "processed" / "game_001").exists())

    def test_main_returns_one_when_some_fail(self) -> None:
        from app.tools.post_session_processor import main
        with TemporaryDirectory() as fakebin_dir:
            fake_ffmpeg = _fake_binaries(Path(fakebin_dir))
            fake = FakeEngine(returncode=1, stderr="encoding broke")
            with fake.patch():
                rc = main([
                    str(self.session_dir),
                    "--metadata-db", str(self.db_path),
                    "--ffmpeg-path", str(fake_ffmpeg),
                    "--no-gpu",
                ])
        self.assertEqual(rc, 1)

    def test_no_gpu_flag_reaches_the_exporter(self) -> None:
        from app.tools.post_session_processor import main
        with TemporaryDirectory() as fakebin_dir:
            fake_ffmpeg = _fake_binaries(Path(fakebin_dir))
            with mock.patch(
                "app.tools.long_form_export.plan_profiles", return_value=("cpu",)
            ) as plan, FakeEngine(output_seconds=4.0).patch():
                main([str(self.session_dir), "--metadata-db", str(self.db_path),
                      "--ffmpeg-path", str(fake_ffmpeg), "--no-gpu"])
                self.assertFalse(plan.call_args.kwargs["gpu"])
            self.assertTrue(mp4_encode.already_encoded(next(
                (self.session_dir / "processed").glob("*.mp4"))))


def _real_tools() -> mp4_encode.Tools | None:
    try:
        return mp4_encode.locate_tools()
    except mp4_encode.FfmpegNotFoundError:
        return None


@unittest.skipUnless(_real_tools(), "ffmpeg/ffprobe not available")
class InAppPostProcessRealFfmpegTests(unittest.TestCase):
    """The whole "Post-process & Exit" path, minus the Qt dialog, on real files.

    `run_post_process` is exactly what the dialog's worker thread calls.
    """

    def setUp(self) -> None:
        self.tools = _real_tools()
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.session = base / "sessions" / "session_001"
        self.db_path = base / "metadata.db"
        camera = self.session / "recording" / "game_001" / "cam_a"
        camera.mkdir(parents=True)
        # The live app calls this while the session is still STOPPED.
        (self.session / "session.json").write_text(json.dumps({
            "session_id": "session_001",
            "state": "stopped",
            "created_at": "2026-11-28T12:00:00+00:00",
            "match": {"date": "2026-11-28", "scheduled_start_time": "19:00"},
            "cameras": [{"feed_id": "cam_a", "short_name": "Cam A", "viewport_order": 1}],
        }), encoding="utf-8")
        self.db = MetadataDb(self.db_path)
        self.addCleanup(self.db.close)
        self.db.create_session(session_id="session_001", source_name="Test",
                               started_at="2026-11-28T12:00:00+00:00")
        for i in range(2):
            path = camera / f"segment_{i:05d}.mkv"
            self._make_segment(path, seconds=1)
            self.db.insert_segment(Segment(
                session_id="session_001", feed_id="cam_a", fragment_index=i,
                file_path=str(path), codec="mjpeg", container="mkv",
                start_pts_ns=i * 1_000_000_000, end_pts_ns=(i + 1) * 1_000_000_000,
                duration_ns=1_000_000_000, frame_count_estimate=30, size_bytes=path.stat().st_size,
                state=SEGMENT_STATE_COMPLETE, created_at="2026-11-28T12:00:00+00:00",
                finalized_at="2026-11-28T12:00:01+00:00",
            ))
        clip_id = self.db.insert_clip(Clip(
            session_id="session_001", game_subdir="game_001", clip_number=0,
            type=CLIP_TYPE_PRE_GAME, play_number=None, marked=False,
            start_session_time_ns=0, created_at="2026-11-28T12:00:00+00:00",
        ))
        self.db.close_clip(clip_id, 2_000_000_000)

    def _make_segment(self, path: Path, *, seconds: int) -> None:
        subprocess.run(
            [self.tools.ffmpeg, "-v", "error", "-y",
             "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
             "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=320x240:rate=30",
             "-map", "1:v", "-map", "0:a", "-c:v", "mjpeg", "-pix_fmt", "yuvj420p",
             "-q:v", "5", "-c:a", "libopus", str(path)],
            check=True, capture_output=True,
        )

    def _run(self, **kwargs):
        progress: list[tuple[int, int, str]] = []
        result = run_post_process(
            self.session, metadata_db_path=self.db_path,
            ffmpeg_path=Path(self.tools.ffmpeg), gpu=False,
            progress_callback=lambda p, t, c: progress.append((p, t, c)), **kwargs,
        )
        return result, progress

    def test_encodes_flat_names_writes_sidecar_and_leaves_the_session_state_alone(self) -> None:
        result, progress = self._run()

        self.assertTrue(result.success, result.error_message)
        self.assertEqual((result.succeeded, result.failed, result.skipped), (1, 0, 0))
        self.assertEqual(progress, [(1, 1, "game_001/cam_a")])

        processed = self.session / "processed"
        mp4 = processed / "2026-11-28_1900_game1_Cam_A.mp4"
        self.assertTrue(mp4.exists())
        duration = mp4_encode.probe_duration(self.tools.ffprobe, mp4)
        self.assertAlmostEqual(duration, 2.0, delta=0.3)
        # The plays sidecar is flat too, next to the MP4.
        sidecar = processed / "2026-11-28_1900_game1_plays.json"
        self.assertEqual(json.loads(sidecar.read_text())["game_subdir"], "game_001")
        self.assertEqual(sorted(p.name for p in processed.iterdir()),
                         [mp4.name, sidecar.name])   # no game folder, no .partial, no lock
        # session.json belongs to the session state machine, which finalizes it on quit.
        self.assertEqual(json.loads((self.session / "session.json").read_text())["state"], "stopped")
        self.assertFalse((self.session / mp4_encode.LOCK_FILENAME).exists())
        # One persisted success row pointing at the flat file.
        rows = self.db.export_artifacts_for_session("session_001")
        self.assertEqual([(r.status, r.output_path) for r in rows],
                         [(EXPORT_STATUS_SUCCESS, str(mp4))])

    def test_rerun_skips_and_a_deleted_mp4_is_re_encoded(self) -> None:
        first, _ = self._run()
        self.assertTrue(first.success)
        mp4 = next((self.session / "processed").glob("*.mp4"))

        again, _ = self._run()
        self.assertTrue(again.success)
        self.assertEqual((again.succeeded, again.skipped), (0, 1))

        mp4.unlink()
        redo, _ = self._run()
        self.assertTrue(redo.success)
        self.assertEqual((redo.succeeded, redo.skipped), (1, 0))
        self.assertTrue(mp4.exists())

    def test_a_damaged_segment_fails_the_run_and_publishes_nothing(self) -> None:
        bad = self.session / "recording" / "game_001" / "cam_a" / "segment_00001.mkv"
        bad.write_bytes(b"this is not a matroska file")
        result, _ = self._run()
        self.assertFalse(result.success)
        self.assertEqual(result.failed, 1)
        self.assertIn("segment_00001.mkv", result.error_message)
        self.assertEqual(list((self.session / "processed").glob("*.mp4")), [])
        self.assertFalse((self.session / mp4_encode.LOCK_FILENAME).exists())

    def test_lock_held_by_a_live_run_is_reported(self) -> None:
        with mp4_encode.session_lock(self.session):
            result, _ = self._run()
        self.assertFalse(result.success)
        self.assertIn("another run", result.error_message)

    def _run_with_status(self, *, gpu: bool, **kwargs):
        statuses: list[str] = []
        result = run_post_process(
            self.session, metadata_db_path=self.db_path,
            ffmpeg_path=Path(self.tools.ffmpeg), gpu=gpu,
            status_callback=statuses.append, **kwargs,
        )
        return result, statuses

    def test_status_says_what_is_encoding_and_on_which_path(self) -> None:
        result, statuses = self._run_with_status(gpu=False)
        self.assertTrue(result.success, result.error_message)
        # CPU-only: there is no GPU test to announce.
        self.assertEqual(statuses, ["Encoding game_001/cam_a (1 of 1)…\nUsing the CPU"])

    def test_a_gpu_run_announces_the_test_encode_before_the_first_item(self) -> None:
        with mock.patch("app.tools.long_form_export.plan_profiles",
                        return_value=("cpu",)) as plan:
            result, statuses = self._run_with_status(gpu=True)
        self.assertTrue(result.success, result.error_message)
        plan.assert_called_once()
        self.assertTrue(plan.call_args.kwargs["gpu"])
        self.assertEqual(statuses, [
            "Checking GPU encoders…",
            "Encoding game_001/cam_a (1 of 1)…\nUsing the CPU",
        ])

    def test_a_run_with_nothing_to_encode_never_runs_the_gpu_test(self) -> None:
        first, _ = self._run()
        self.assertTrue(first.success)
        with mock.patch("app.tools.long_form_export.plan_profiles") as plan:
            again, statuses = self._run_with_status(gpu=True)
        self.assertTrue(again.success)
        self.assertEqual((again.succeeded, again.skipped), (0, 1))
        plan.assert_not_called()
        self.assertEqual(statuses, [])


if __name__ == "__main__":
    unittest.main()
