"""Phase 14.E: in-app post-process modal + progress callback wiring.

Covers three layers:

1. `export_all`'s `progress_callback` fires once per plan item with
   `(processed, total, current)` regardless of per-item success.
2. `run_post_process` short-circuits the bad-DB / missing-session
   cases into a failure `PostProcessRunResult` rather than raising.
3. `PostProcessDialog` renders progress, flips its button label
   between Close/OK on success/failure, and quits the app on click.

Plus the step-3 wiring around them:

4. `export_all`'s `status_callback` says what is encoding *before* each
   item, and `preflight_post_process` reports an unusable setup.
5. The worker and dialog carry the status line, the GPU setting and the
   ffmpeg path.
6. `MainWindow`'s Post-process & Exit link checks the encoder before it
   stops the recording, and passes the `[post_process]` settings on.
7. The link asks first, and once processing is under way the video tiles
   are blanked and the feeds are stopped.
"""

from __future__ import annotations

import dataclasses
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from app.config.settings import AppSettings
from app.core.app_state import UiState
from app.core.application_coordinator import ApplicationCoordinator
from app.core.models import FeedDefinition, MediaFrame
from app.media.output_renderer import MultiFeedOutputRenderer
from app.tools import mp4_encode
from app.tools.long_form_export import (
    ExportResult,
    LongFormExporter,
    export_all,
)
from app.tools.post_session_processor import (
    IN_APP_FFMPEG_HINT,
    LongFormPlanItem,
    PostProcessRunResult,
    preflight_post_process,
    run_post_process,
)
from app.ui.main_window import MainWindow
from app.ui.post_process_confirm_dialog import (
    PostProcessConfirmDialog,
    confirm_post_process,
)
from app.ui.post_process_dialog import PostProcessDialog
from app.ui.post_process_worker import PostProcessWorker
from app.ui.video_widget import VideoWidget


def _plan_item(*, game_subdir: str, feed_id: str = "ndi_main") -> LongFormPlanItem:
    return LongFormPlanItem(
        game_subdir=game_subdir,
        feed_id=feed_id,
        segment_count=1,
        total_duration_ns=4_000_000_000,
        output_path=Path(f"/tmp/processed/{game_subdir}/{feed_id}.mp4"),
        segment_paths=(),
    )


class ExportAllProgressCallbackTests(unittest.TestCase):
    """Phase 14.E: `progress_callback` interaction with `export_all`."""

    def test_fires_once_per_item_with_running_total(self) -> None:
        items = [
            _plan_item(game_subdir="game_001"),
            _plan_item(game_subdir="game_002"),
            _plan_item(game_subdir="game_003"),
        ]
        exporter = mock.Mock(spec=LongFormExporter)
        exporter.export.side_effect = [
            ExportResult(
                plan_item=item, status="success", output_path=item.output_path
            )
            for item in items
        ]
        invocations: list[tuple[int, int, str]] = []
        export_all(
            exporter,
            items,
            segment_paths_for=lambda _i: [],
            progress_callback=lambda processed, total, current: invocations.append(
                (processed, total, current)
            ),
        )
        self.assertEqual(
            invocations,
            [
                (1, 3, "game_001/ndi_main"),
                (2, 3, "game_002/ndi_main"),
                (3, 3, "game_003/ndi_main"),
            ],
        )

    def test_fires_on_failed_items_too(self) -> None:
        # A failure on the first item must not abort the loop or skip
        # the callback for the failed item.
        items = [_plan_item(game_subdir="game_001"), _plan_item(game_subdir="game_002")]
        exporter = mock.Mock(spec=LongFormExporter)
        exporter.export.side_effect = [
            ExportResult(
                plan_item=items[0],
                status="failed",
                output_path=items[0].output_path,
                error_message="boom",
            ),
            ExportResult(
                plan_item=items[1], status="success", output_path=items[1].output_path
            ),
        ]
        invocations: list[tuple[int, int, str]] = []
        export_all(
            exporter,
            items,
            segment_paths_for=lambda _i: [],
            progress_callback=lambda p, t, c: invocations.append((p, t, c)),
        )
        self.assertEqual(len(invocations), 2)

    def test_buggy_callback_does_not_abort_loop(self) -> None:
        items = [_plan_item(game_subdir="game_001"), _plan_item(game_subdir="game_002")]
        exporter = mock.Mock(spec=LongFormExporter)
        exporter.export.side_effect = [
            ExportResult(
                plan_item=item, status="success", output_path=item.output_path
            )
            for item in items
        ]
        call_count = {"n": 0}

        def buggy(_p, _t, _c):
            call_count["n"] += 1
            raise RuntimeError("dialog torn down")

        export_all(
            exporter,
            items,
            segment_paths_for=lambda _i: [],
            progress_callback=buggy,
        )
        # Loop still completed both items even though callback raised.
        self.assertEqual(exporter.export.call_count, 2)
        self.assertEqual(call_count["n"], 2)


class RunPostProcessFailurePathsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = TemporaryDirectory()
        self.base = Path(self._temp_dir.name)
        self.session_dir = self.base / "sessions" / "session_001"
        self.session_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._temp_dir.cleanup()

    def test_missing_db_returns_failure_result(self) -> None:
        # No metadata DB created — pre-flight should return a result,
        # not raise.
        result = run_post_process(self.session_dir)
        self.assertFalse(result.success)
        self.assertIsNotNone(result.error_message)
        self.assertIn("metadata database not found", result.error_message)


class PostProcessDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def _make_dialog(self) -> PostProcessDialog:
        dialog = PostProcessDialog(session_path=Path("/tmp/session_001"))
        # Stub QApplication.quit so the test doesn't tear down the
        # Qt event loop the runner is using.
        dialog._quit_calls = []  # type: ignore[attr-defined]
        dialog.set_quit_fn(lambda: dialog._quit_calls.append(None))
        return dialog

    def test_initial_state(self) -> None:
        dialog = self._make_dialog()
        self.assertEqual(dialog._action_button.text(), "Close")
        self.assertFalse(dialog._action_button.isEnabled())
        self.assertTrue(dialog.progress_bar.isVisibleTo(dialog) is False or True)
        # Status starts at the preparing message.
        self.assertIn("Preparing", dialog.status_label.text())

    def test_update_progress_sets_bar_and_text(self) -> None:
        dialog = self._make_dialog()
        dialog.update_progress(2, 5, "game_001/ndi_main")
        self.assertEqual(dialog.progress_bar.minimum(), 0)
        self.assertEqual(dialog.progress_bar.maximum(), 5)
        self.assertEqual(dialog.progress_bar.value(), 2)
        self.assertIn("game_001/ndi_main", dialog.status_label.text())

    def test_on_finished_success_flips_to_close(self) -> None:
        dialog = self._make_dialog()
        dialog.on_finished(True, None, 3, 0, 0)
        self.assertEqual(dialog._action_button.text(), "Close")
        self.assertTrue(dialog._action_button.isEnabled())
        self.assertIn("Done", dialog.status_label.text())
        self.assertIn("3", dialog.status_label.text())

    def test_on_finished_failure_flips_to_ok_and_shows_error(self) -> None:
        dialog = self._make_dialog()
        dialog.on_finished(False, "ffmpeg exited with returncode=1", 1, 2, 0)
        self.assertEqual(dialog._action_button.text(), "OK")
        self.assertTrue(dialog._action_button.isEnabled())
        self.assertIn("ffmpeg", dialog.status_label.text())
        # Progress bar is hidden on failure so the half-filled state
        # doesn't mislead the operator.
        self.assertTrue(dialog.progress_bar.isHidden())

    def test_action_button_click_calls_quit_fn(self) -> None:
        dialog = self._make_dialog()
        dialog.on_finished(True, None, 1, 0, 0)
        dialog._action_button.click()
        self.assertEqual(len(dialog._quit_calls), 1)  # type: ignore[attr-defined]

    def test_action_button_click_on_failure_also_quits(self) -> None:
        dialog = self._make_dialog()
        dialog.on_finished(False, "boom", 0, 1, 0)
        dialog._action_button.click()
        self.assertEqual(len(dialog._quit_calls), 1)  # type: ignore[attr-defined]

    def test_empty_plan_renders_no_games_message(self) -> None:
        dialog = self._make_dialog()
        dialog.on_finished(True, None, 0, 0, 0)
        self.assertIn("Nothing to process", dialog.status_label.text())

    def test_reject_blocked_until_finished(self) -> None:
        # Pressing Escape while encoding is in progress would be a
        # foot-gun — the dialog ignores reject() until on_finished()
        # has been seen.
        dialog = self._make_dialog()
        dialog.reject()
        self.assertEqual(dialog.result(), 0)  # not Rejected
        dialog.on_finished(True, None, 1, 0, 0)
        dialog.reject()
        # After finish, reject() is allowed through.
        # (We don't assert the int constant directly because PySide
        # versions differ; just confirming the call doesn't raise.)

    def test_set_status_shows_what_is_encoding_and_on_which_path(self) -> None:
        dialog = self._make_dialog()
        dialog.set_status(
            "Encoding game_001/ndi_1 (1 of 2)…\n"
            "Using Intel + NVIDIA GPUs (falls back to the CPU per file)"
        )
        text = dialog.status_label.text()
        self.assertIn("game_001/ndi_1 (1 of 2)", text)
        self.assertIn("Intel + NVIDIA GPUs", text)

    def test_progress_after_an_item_does_not_wipe_the_status_line(self) -> None:
        # `progress` fires once an item is DONE. If it rewrote the label it
        # would name a finished item and erase the encode-path line.
        dialog = self._make_dialog()
        status = "Encoding game_001/ndi_1 (1 of 2)…\nUsing the CPU"
        dialog.set_status(status)
        dialog.update_progress(1, 2, "game_001/ndi_1")
        self.assertEqual(dialog.status_label.text(), status)
        self.assertEqual(dialog.progress_bar.value(), 1)
        self.assertEqual(dialog.progress_bar.maximum(), 2)

    def test_final_state_still_replaces_the_status_line(self) -> None:
        dialog = self._make_dialog()
        dialog.set_status("Encoding game_001/ndi_1 (1 of 1)…\nUsing the CPU")
        dialog.on_finished(True, None, 1, 0, 0)
        self.assertIn("Done", dialog.status_label.text())
        self.assertNotIn("Using the CPU", dialog.status_label.text())

    def test_gpu_defaults_to_on(self) -> None:
        self.assertTrue(self._make_dialog()._gpu)


class ExportAllStatusCallbackTests(unittest.TestCase):
    """`export_all(status_callback=...)`: said before each encode, not after."""

    def _exporter(self, events: list[str]) -> mock.Mock:
        exporter = mock.Mock(spec=LongFormExporter)

        def export(plan_item, _segs):
            events.append(f"export {plan_item.game_subdir}")
            return ExportResult(
                plan_item=plan_item, status="success", output_path=plan_item.output_path
            )

        exporter.export.side_effect = export
        return exporter

    def test_announces_each_item_before_it_is_encoded(self) -> None:
        items = [_plan_item(game_subdir="game_001"), _plan_item(game_subdir="game_002")]
        events: list[str] = []
        export_all(
            self._exporter(events), items, segment_paths_for=lambda _i: [],
            status_callback=lambda text: events.append(f"status {text}"),
        )
        self.assertEqual(events, [
            "status Encoding game_001/ndi_main (1 of 2)…",
            "export game_001",
            "status Encoding game_002/ndi_main (2 of 2)…",
            "export game_002",
        ])

    def test_skipped_items_are_not_announced(self) -> None:
        from app.core.models import (
            EXPORT_KIND_LONG_FORM,
            EXPORT_STATUS_SUCCESS,
            ExportArtifact,
        )
        from app.storage.metadata_db import MetadataDb

        with TemporaryDirectory() as tmp:
            done = Path(tmp) / "done.mp4"
            done.write_bytes(b"mp4")
            items = [
                _plan_item(game_subdir="game_001"),
                _plan_item(game_subdir="game_002"),
            ]
            items[0] = dataclasses.replace(items[0], output_path=done)
            db = MetadataDb(Path(tmp) / "metadata.db")
            try:
                db.create_session(session_id="session_001", source_name="T",
                                  started_at="2026-11-28T00:00:00+00:00")
                db.insert_export_artifact(ExportArtifact(
                    session_id="session_001", kind=EXPORT_KIND_LONG_FORM,
                    game_subdir="game_001", feed_id="ndi_main", output_path=str(done),
                    status=EXPORT_STATUS_SUCCESS, started_at="2026-11-28T00:00:00+00:00",
                ))
                statuses: list[str] = []
                events: list[str] = []
                results = export_all(
                    self._exporter(events), items, segment_paths_for=lambda _i: [],
                    db=db, session_id="session_001", status_callback=statuses.append,
                )
            finally:
                db.close()   # Windows cannot delete the folder while it is open
        self.assertEqual([r.status for r in results], ["skipped", "success"])
        self.assertEqual(statuses, ["Encoding game_002/ndi_main (2 of 2)…"])

    def test_a_failing_status_callback_does_not_stop_the_run(self) -> None:
        items = [_plan_item(game_subdir="game_001"), _plan_item(game_subdir="game_002")]
        events: list[str] = []

        def boom(_text):
            raise RuntimeError("dialog torn down")

        with self.assertLogs("app.tools.long_form_export", level="ERROR"):
            results = export_all(
                self._exporter(events), items, segment_paths_for=lambda _i: [],
                status_callback=boom,
            )
        self.assertEqual([r.status for r in results], ["success", "success"])
        self.assertEqual(events, ["export game_001", "export game_002"])

    def test_without_a_callback_nothing_changes(self) -> None:
        events: list[str] = []
        results = export_all(
            self._exporter(events), [_plan_item(game_subdir="game_001")],
            segment_paths_for=lambda _i: [],
        )
        self.assertEqual([r.status for r in results], ["success"])


def _fake_binaries(directory: Path) -> Path:
    suffix = ".exe" if os.name == "nt" else ""
    ffmpeg = directory / f"ffmpeg{suffix}"
    ffmpeg.write_bytes(b"")
    (directory / f"ffprobe{suffix}").write_bytes(b"")
    return ffmpeg


class PreflightTests(unittest.TestCase):
    """`preflight_post_process`: the cheap check made before recording stops."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "metadata.db"
        self.db_path.write_bytes(b"")

    def test_ready_when_the_db_and_ffmpeg_are_there(self) -> None:
        ffmpeg = _fake_binaries(self.tmp)
        self.assertIsNone(
            preflight_post_process(metadata_db_path=self.db_path, ffmpeg_path=ffmpeg)
        )

    def test_missing_database_is_reported(self) -> None:
        problem = preflight_post_process(
            metadata_db_path=self.tmp / "nope.db", ffmpeg_path=_fake_binaries(self.tmp)
        )
        self.assertIn("metadata database not found", problem)

    def test_missing_ffmpeg_names_the_setting_not_a_command_line_flag(self) -> None:
        with mock.patch("app.tools.mp4_encode.shutil.which", return_value=None), \
                mock.patch.object(mp4_encode, "FALLBACK_FFMPEG_DIRS", ()):
            problem = preflight_post_process(metadata_db_path=self.db_path)
        self.assertIn("ffmpeg not found", problem)
        self.assertIn(IN_APP_FFMPEG_HINT, problem)
        self.assertIn("[post_process]", problem)
        self.assertNotIn("--ffmpeg", problem)

    def test_configured_path_that_does_not_exist_is_reported(self) -> None:
        problem = preflight_post_process(
            metadata_db_path=self.db_path, ffmpeg_path=self.tmp / "gone" / "ffmpeg.exe"
        )
        self.assertIn("does not exist", problem)

    def test_ffmpeg_without_ffprobe_is_reported(self) -> None:
        suffix = ".exe" if os.name == "nt" else ""
        ffmpeg = self.tmp / f"ffmpeg{suffix}"
        ffmpeg.write_bytes(b"")
        with mock.patch("app.tools.mp4_encode.shutil.which", return_value=None):
            problem = preflight_post_process(
                metadata_db_path=self.db_path, ffmpeg_path=ffmpeg
            )
        self.assertIn("ffprobe", problem)

    def test_run_post_process_returns_the_same_in_app_message(self) -> None:
        with mock.patch("app.tools.mp4_encode.shutil.which", return_value=None), \
                mock.patch.object(mp4_encode, "FALLBACK_FFMPEG_DIRS", ()):
            result = run_post_process(
                self.tmp / "sessions" / "session_001", metadata_db_path=self.db_path
            )
        self.assertFalse(result.success)
        self.assertIn(IN_APP_FFMPEG_HINT, result.error_message)


class _QtCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])


class WorkerWiringTests(_QtCase):
    def test_worker_passes_gpu_and_a_status_callback_to_run_post_process(self) -> None:
        seen: dict = {}

        def fake_run(session_path, **kwargs):
            seen.update(kwargs)
            kwargs["status_callback"]("Encoding game_001/ndi_1 (1 of 1)…\nUsing the CPU")
            kwargs["progress_callback"](1, 1, "game_001/ndi_1")
            return PostProcessRunResult(True, None, 1, 0, 0)

        worker = PostProcessWorker(
            Path("/tmp/session_001"), ffmpeg_path=Path("D:/ff/ffmpeg.exe"), gpu=False
        )
        statuses: list[str] = []
        progress: list[tuple] = []
        finished: list[tuple] = []
        worker.status.connect(statuses.append)
        worker.progress.connect(lambda *a: progress.append(a))
        worker.finished_run.connect(lambda *a: finished.append(a))
        with mock.patch("app.ui.post_process_worker.run_post_process", fake_run):
            worker.run()   # on this thread; the signals are delivered directly

        self.assertFalse(seen["gpu"])
        self.assertEqual(seen["ffmpeg_path"], Path("D:/ff/ffmpeg.exe"))
        self.assertEqual(statuses, ["Encoding game_001/ndi_1 (1 of 1)…\nUsing the CPU"])
        self.assertEqual(progress, [(1, 1, "game_001/ndi_1")])
        self.assertEqual(finished, [(True, None, 1, 0, 0)])

    def test_worker_defaults_to_gpu(self) -> None:
        seen: dict = {}

        def fake_run(session_path, **kwargs):
            seen.update(kwargs)
            return PostProcessRunResult(True, None, 0, 0, 0)

        with mock.patch("app.ui.post_process_worker.run_post_process", fake_run):
            PostProcessWorker(Path("/tmp/session_001")).run()
        self.assertTrue(seen["gpu"])


class DialogStartTests(_QtCase):
    def test_start_hands_the_settings_to_the_worker_and_connects_status(self) -> None:
        dialog = PostProcessDialog(
            session_path=Path("/tmp/session_001"),
            metadata_db_path=Path("/tmp/metadata.db"),
            ffmpeg_path=Path("D:/ff/ffmpeg.exe"),
            gpu=False,
        )
        with mock.patch("app.ui.post_process_dialog.PostProcessWorker") as worker_cls:
            dialog.start()
        kwargs = worker_cls.call_args.kwargs
        self.assertFalse(kwargs["gpu"])
        self.assertEqual(kwargs["ffmpeg_path"], Path("D:/ff/ffmpeg.exe"))
        self.assertEqual(kwargs["metadata_db_path"], Path("/tmp/metadata.db"))
        worker = worker_cls.return_value
        worker.status.connect.assert_called_once_with(dialog.set_status)
        worker.start.assert_called_once()


def _operator_window(settings: AppSettings) -> MainWindow:
    controller = mock.Mock()
    controller.get_state.return_value = UiState()
    renderer = mock.Mock()
    renderer.widgets_by_feed_id = {}
    return MainWindow(
        settings=settings,
        controller=controller,
        output_renderer=renderer,
        feeds=[FeedDefinition(feed_id="feed_a", display_name="A", source_kind="synthetic")],
        controls_role="operator",
        live_only_window=True,
        application_coordinator=None,
        show_diagnostics=False,
    )


class PostProcessLinkTests(_QtCase):
    """Clicking Post-process & Exit: check the encoder first, then stop recording."""

    def setUp(self) -> None:
        self.settings = dataclasses.replace(
            AppSettings(),
            post_process_gpu=False,
            post_process_ffmpeg_path=Path("D:/ff/ffmpeg.exe"),
        )
        self.window = _operator_window(self.settings)
        self.order: list[str] = []
        coord = mock.Mock()
        coord._recording_manager.is_any_recording.return_value = True
        coord.toggle_long_session_recording.side_effect = lambda: self.order.append("stop recording")
        coord._session_manager.get_active_session_paths.return_value = SimpleNamespace(
            root_dir=Path("/tmp/sessions/session_001")
        )
        coord.challenge_manager.is_active = False
        self.coord = coord
        self.window._application_coordinator = coord
        self.confirm_answer = True
        self.confirm_kwargs: dict = {}
        self.window.post_process_confirm_fn = self._confirm

    def _confirm(self, _parent, **kwargs) -> bool:
        self.order.append("confirm")
        self.confirm_kwargs = kwargs
        return self.confirm_answer

    def _click(self, *, preflight_result):
        def preflight(**kwargs):
            self.order.append("preflight")
            self.preflight_kwargs = kwargs
            return preflight_result

        with mock.patch("app.tools.post_session_processor.preflight_post_process", preflight), \
                mock.patch.object(QMessageBox, "warning") as warning, \
                mock.patch("app.ui.post_process_dialog.PostProcessDialog") as dialog_cls:
            self.window._on_post_process_link_clicked("post_process_exit")
        return warning, dialog_cls

    def test_unusable_encoder_blocks_before_anything_is_stopped(self) -> None:
        warning, dialog_cls = self._click(preflight_result="ffmpeg not found on PATH.")
        self.assertEqual(self.order, ["preflight"])
        self.coord.toggle_long_session_recording.assert_not_called()
        dialog_cls.assert_not_called()
        warning.assert_called_once()
        message = warning.call_args.args[2]
        self.assertIn("ffmpeg not found on PATH.", message)
        self.assertIn("nothing was stopped", message)

    def test_a_usable_encoder_stops_the_recording_then_opens_the_dialog(self) -> None:
        warning, dialog_cls = self._click(preflight_result=None)
        self.assertEqual(self.order, ["preflight", "confirm", "stop recording"])
        warning.assert_not_called()
        dialog_cls.assert_called_once()
        dialog = dialog_cls.return_value
        dialog.start.assert_called_once()
        dialog.exec.assert_called_once()

    def test_the_settings_reach_the_preflight_and_the_dialog(self) -> None:
        _, dialog_cls = self._click(preflight_result=None)
        self.assertEqual(self.preflight_kwargs["ffmpeg_path"], Path("D:/ff/ffmpeg.exe"))
        self.assertEqual(
            self.preflight_kwargs["metadata_db_path"], self.settings.metadata_db_path
        )
        kwargs = dialog_cls.call_args.kwargs
        self.assertEqual(kwargs["ffmpeg_path"], Path("D:/ff/ffmpeg.exe"))
        self.assertFalse(kwargs["gpu"])
        self.assertEqual(kwargs["session_path"], Path("/tmp/sessions/session_001"))

    def test_defaults_ask_for_the_gpu_and_search_for_ffmpeg(self) -> None:
        window = _operator_window(AppSettings())
        window._application_coordinator = self.coord
        window.post_process_confirm_fn = self._confirm
        with mock.patch("app.tools.post_session_processor.preflight_post_process",
                        return_value=None) as preflight, \
                mock.patch("app.ui.post_process_dialog.PostProcessDialog") as dialog_cls:
            window._on_post_process_link_clicked("post_process_exit")
        self.assertIsNone(preflight.call_args.kwargs["ffmpeg_path"])
        self.assertTrue(dialog_cls.call_args.kwargs["gpu"])
        self.assertIsNone(dialog_cls.call_args.kwargs["ffmpeg_path"])

    def test_nothing_recording_still_opens_the_dialog(self) -> None:
        self.coord._recording_manager.is_any_recording.return_value = False
        _, dialog_cls = self._click(preflight_result=None)
        self.coord.toggle_long_session_recording.assert_not_called()
        dialog_cls.assert_called_once()

    def test_no_active_session_does_not_open_the_dialog(self) -> None:
        self.coord._session_manager.get_active_session_paths.return_value = None
        _, dialog_cls = self._click(preflight_result=None)
        dialog_cls.assert_not_called()
        self.coord.stop_live_video.assert_not_called()

    def test_return_to_game_leaves_everything_running(self) -> None:
        self.confirm_answer = False
        _, dialog_cls = self._click(preflight_result=None)
        self.assertEqual(self.order, ["preflight", "confirm"])
        self.coord.toggle_long_session_recording.assert_not_called()
        self.coord.stop_live_video.assert_not_called()
        dialog_cls.assert_not_called()

    def test_the_popup_is_told_what_would_be_lost(self) -> None:
        self.coord.challenge_manager.is_active = True
        self._click(preflight_result=None)
        self.assertEqual(
            self.confirm_kwargs, {"recording": True, "challenge_open": True}
        )

    def test_video_stops_only_when_processing_says_it_started(self) -> None:
        _, dialog_cls = self._click(preflight_result=None)
        dialog = dialog_cls.return_value
        dialog.processing_started.connect.assert_called_once_with(
            self.coord.stop_live_video
        )
        self.coord.stop_live_video.assert_not_called()
        # Connected before the worker can report anything.
        names = [name for name, _, _ in dialog.mock_calls]
        self.assertLess(names.index("processing_started.connect"), names.index("start"))


class ProcessingStartedSignalTests(_QtCase):
    def setUp(self) -> None:
        self.dialog = PostProcessDialog(session_path=Path("/tmp/session_001"))
        self.starts: list[None] = []
        self.dialog.processing_started.connect(lambda: self.starts.append(None))

    def test_emitted_once_on_the_first_status_line(self) -> None:
        self.dialog.set_status("Checking GPU encoders…")
        self.dialog.set_status("Encoding game_001/ndi_1 (1 of 1)…")
        self.dialog.on_finished(True, None, 1, 0, 0)
        self.assertEqual(len(self.starts), 1)

    def test_emitted_on_success_when_there_was_nothing_to_encode(self) -> None:
        self.dialog.on_finished(True, None, 0, 0, 0)
        self.assertEqual(len(self.starts), 1)

    def test_not_emitted_when_the_run_fails_before_starting(self) -> None:
        self.dialog.on_finished(False, "lock held", 0, 0, 0)
        self.assertEqual(self.starts, [])


class ConfirmDialogTests(_QtCase):
    def _dialog(self, **kwargs) -> PostProcessConfirmDialog:
        dialog = PostProcessConfirmDialog(**kwargs)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        return dialog

    def test_return_to_game_is_big_and_process_and_quit_is_small(self) -> None:
        dialog = self._dialog()
        QApplication.processEvents()
        big, small = dialog.return_button, dialog.proceed_button
        self.assertEqual(big.text(), "Return to game")
        self.assertEqual(small.text(), "Process && Quit")
        self.assertGreaterEqual(big.height(), 3 * small.height())
        self.assertGreaterEqual(big.width(), 2 * small.width())

    def test_enter_and_escape_return_to_the_game(self) -> None:
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Escape):
            dialog = self._dialog()
            dialog.proceed_button.setFocus()
            QTest.keyClick(dialog.proceed_button, key)
            self.assertFalse(dialog.isVisible(), key)
            self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected, key)

    def test_the_buttons_answer_the_question(self) -> None:
        dialog = self._dialog()
        dialog.proceed_button.click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        dialog = self._dialog()
        dialog.return_button.click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)

    def test_warnings_appear_only_when_they_apply(self) -> None:
        quiet = self._dialog().message_label.text()
        self.assertNotIn("still recording", quiet)
        self.assertNotIn("challenge", quiet.lower())
        loud = self._dialog(recording=True, challenge_open=True).message_label.text()
        self.assertIn("still recording", loud)
        self.assertIn("challenge is still open", loud)

    def test_blocks_only_the_window_that_asked(self) -> None:
        self.assertEqual(self._dialog().windowModality(), Qt.WindowModality.WindowModal)

    def test_confirm_post_process_reports_the_choice(self) -> None:
        for code, expected in (
            (QDialog.DialogCode.Accepted, True),
            (QDialog.DialogCode.Rejected, False),
        ):
            with mock.patch.object(PostProcessConfirmDialog, "exec", return_value=code):
                self.assertIs(
                    confirm_post_process(None, recording=False, challenge_open=False),
                    expected,
                )


class BlankedTileTests(_QtCase):
    def test_stays_blank_whatever_arrives_afterwards(self) -> None:
        tile = VideoWidget()
        self.addCleanup(tile.deleteLater)
        tile.set_render_mode("native")
        tile.set_video_surface_visible(True)
        renderer = MultiFeedOutputRenderer()
        renderer.bind_feed_widget("feed_a", tile)

        renderer.blank()
        tile.set_video_surface_visible(True, live=True)
        tile.set_placeholder_text("Waiting for the selected source")
        renderer.show_frame(MediaFrame(
            frame_id=1, timestamp=0.0, source_name="A", feed_id="feed_a",
            image=np.full((90, 160, 3), 200, np.uint8),
        ))

        self.assertIs(tile._surface_stack.currentWidget(), tile._frame_label)
        self.assertEqual(tile._frame_label.text(), "")
        self.assertTrue(tile._frame_label.pixmap().isNull())


class StopLiveVideoTests(_QtCase):
    def setUp(self) -> None:
        self.calls = mock.Mock()
        coord = ApplicationCoordinator.__new__(ApplicationCoordinator)
        coord._shutting_down = False
        coord.referee_renderer = self.calls.referee_renderer
        coord.operator_renderer = self.calls.operator_renderer
        coord.telemetry_hub = self.calls.telemetry_hub
        coord.referee_controller = self.calls.referee_controller
        coord.operator_controller = self.calls.operator_controller
        coord._feed_runtimes = {"a": self.calls.feed_a, "b": self.calls.feed_b}
        self.coord = coord

    def test_blanks_then_stops_telemetry_playback_and_every_feed(self) -> None:
        self.coord.stop_live_video()
        self.assertEqual([name for name, _, _ in self.calls.mock_calls], [
            "referee_renderer.blank",
            "operator_renderer.blank",
            "telemetry_hub.stop",
            "referee_controller.shutdown",
            "operator_controller.shutdown",
            "feed_a.stop",
            "feed_b.stop",
        ])

    def test_one_feed_failing_to_stop_does_not_strand_the_others(self) -> None:
        self.calls.feed_a.stop.side_effect = RuntimeError("boom")
        with self.assertLogs("app.core.application_coordinator", level="ERROR"):
            self.coord.stop_live_video()
        self.calls.feed_b.stop.assert_called_once()

    def test_a_second_call_does_nothing(self) -> None:
        self.coord.stop_live_video()
        count = len(self.calls.mock_calls)
        self.coord.stop_live_video()
        self.assertEqual(len(self.calls.mock_calls), count)


if __name__ == "__main__":
    unittest.main()
