"""`tools/simulate_cameras.py`: file choice, the test folder and the pipeline.

Sending itself needs GStreamer and the NDI runtime and is not covered here.
"""

from __future__ import annotations

import json
import tempfile
import tomllib
import unittest
from pathlib import Path

from app.config.settings import AppSettings
from tools import simulate_cameras as sim


REAL_SETTINGS = """\
# a comment that mentions [[feeds]]
[app]
base_data_dir = "C:\\\\SportsReplay"
target_fps = 30.00

[source]
kind = "synthetic"

[recording]
codec = "mjpeg"

[[feeds]]
feed_id = "ndi_1"
display_name = "NDI-55011"
kind = "ndi"
ndi_name = "POVZOOM-55011 (POVZoom-55011)"

[replay]
rewind_seconds = 7
"""


class _TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)


class SessionCameraTests(_TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.session = self.root / "session_042"
        (self.session / "processed").mkdir(parents=True)
        manifest = {
            "match": {"date": "2026-12-02", "scheduled_start_time": "19:00"},
            # Listed out of order: `viewport_order` decides.
            "cameras": [
                {"feed_id": "ndi_2", "short_name": "Side B Baseline", "viewport_order": 2},
                {"feed_id": "ndi_1", "short_name": "Side A RB", "viewport_order": 1},
            ],
        }
        (self.session / "session.json").write_text(json.dumps(manifest), encoding="utf-8")

    def _mp4(self, camera: str, game: int = 1) -> None:
        name = f"2026-12-02_1900_game{game}_{camera}.mp4"
        (self.session / "processed" / name).write_bytes(b"x")

    def test_cameras_follow_the_session_layout(self) -> None:
        self._mp4("Side_A_RB")
        self._mp4("Side_B_Baseline")
        cameras = sim.session_cameras(self.session)
        self.assertEqual(
            [(c.stream_name, c.feed_id, c.display_name) for c in cameras],
            [
                ("Camera 1", "ndi_1", "Side A RB"),
                ("Camera 2", "ndi_2", "Side B Baseline"),
            ],
        )
        self.assertTrue(all(c.path.is_file() for c in cameras))

    def test_the_game_number_picks_the_files(self) -> None:
        self._mp4("Side_A_RB", game=2)
        self._mp4("Side_B_Baseline", game=2)
        cameras = sim.session_cameras(self.session, game=2)
        self.assertIn("_game2_", cameras[0].path.name)

    def test_a_missing_mp4_says_how_to_make_it(self) -> None:
        self._mp4("Side_A_RB")
        with self.assertRaises(sim.SimulationError) as raised:
            sim.session_cameras(self.session)
        self.assertIn("make_mp4.py session_042", str(raised.exception))

    def test_a_missing_session_is_reported(self) -> None:
        with self.assertRaises(sim.SimulationError):
            sim.session_cameras(self.root / "session_999")


class FileCameraTests(_TempDirTestCase):
    def test_names_come_from_the_files_in_the_order_given(self) -> None:
        first = self.root / "2026-12-02_1900_game1_Side_A_RB.mp4"
        second = self.root / "baseline.mp4"
        for path in (first, second):
            path.write_bytes(b"x")
        cameras = sim.file_cameras([first, second])
        self.assertEqual([c.display_name for c in cameras], ["Side A RB", "baseline"])
        self.assertEqual([c.number for c in cameras], [1, 2])

    def test_a_missing_file_is_reported(self) -> None:
        with self.assertRaises(sim.SimulationError):
            sim.file_cameras([self.root / "nope.mp4"])


class TestFolderTests(_TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.cameras = [
            sim.Camera(1, "Side A RB", self.root / "a.mp4"),
            sim.Camera(2, 'The "far" side', self.root / "b.mp4"),
        ]
        self.real = self.root / "repo_app_settings.toml"
        self.real.write_text(REAL_SETTINGS, encoding="utf-8")

    def test_only_the_feeds_and_the_data_folder_change(self) -> None:
        text = sim.simulation_settings(
            REAL_SETTINGS, self.cameras, Path("D:/Sim/data"), "MYPC"
        )
        data = tomllib.loads(text)
        self.assertEqual(data["app"], {"base_data_dir": "D:/Sim/data", "target_fps": 30.0})
        self.assertEqual(data["recording"], {"codec": "mjpeg"})
        self.assertEqual(data["replay"], {"rewind_seconds": 7})
        self.assertNotIn("source", data)
        self.assertEqual(
            [(f["feed_id"], f["display_name"], f["ndi_name"]) for f in data["feeds"]],
            [
                ("ndi_1", "Side A RB", "MYPC (Camera 1)"),
                ("ndi_2", 'The "far" side', "MYPC (Camera 2)"),
            ],
        )

    def test_works_without_any_real_settings(self) -> None:
        text = sim.simulation_settings("", self.cameras, Path("D:/Sim/data"), "MYPC")
        self.assertEqual(tomllib.loads(text)["app"]["base_data_dir"], "D:/Sim/data")

    def test_the_app_loads_what_is_written_and_the_real_file_is_untouched(self) -> None:
        sim_dir = self.root / "sim"
        settings = sim.write_sim_dir(sim_dir, self.cameras, self.real, "MYPC")
        self.assertEqual(settings.base_data_dir, (sim_dir / "data").resolve())
        self.assertTrue(settings.base_data_dir.is_dir())
        self.assertEqual(len(settings.feeds_table_rows), 2)
        self.assertEqual(
            AppSettings.load(sim_dir / "app_settings.toml").replay_rewind_seconds, 7
        )
        self.assertEqual(self.real.read_text(encoding="utf-8"), REAL_SETTINGS)

    def test_a_second_run_rewrites_its_own_file(self) -> None:
        sim_dir = self.root / "sim"
        sim.write_sim_dir(sim_dir, self.cameras, self.real, "MYPC")
        settings = sim.write_sim_dir(sim_dir, self.cameras[:1], self.real, "MYPC")
        self.assertEqual(len(settings.feeds_table_rows), 1)

    def test_refuses_settings_it_did_not_write(self) -> None:
        theirs = self.root / "mine"
        theirs.mkdir()
        (theirs / "app_settings.toml").write_text(REAL_SETTINGS, encoding="utf-8")
        with self.assertRaises(sim.SimulationError):
            sim.write_sim_dir(theirs, self.cameras, self.real, "MYPC")
        self.assertEqual(
            (theirs / "app_settings.toml").read_text(encoding="utf-8"), REAL_SETTINGS
        )

    def test_refuses_the_repository_folder(self) -> None:
        with self.assertRaises(sim.SimulationError):
            sim.check_sim_dir(sim.REPO, Path("C:/SportsReplay"))

    def test_refuses_to_share_the_real_data_folder(self) -> None:
        real_data = self.root / "real"
        for sim_dir in (real_data, real_data / "sim"):
            with self.subTest(sim_dir=sim_dir):
                with self.assertRaises(sim.SimulationError):
                    sim.check_sim_dir(sim_dir, real_data)
        # The test data folder itself being the real one.
        with self.assertRaises(sim.SimulationError):
            sim.check_sim_dir(self.root / "x", self.root / "x" / "data")


class PipelineTests(unittest.TestCase):
    INFO = sim.MediaInfo(duration_ns=1, width=1920, height=1080, fps=30)

    def _branch(self, decoder: str) -> str:
        camera = sim.Camera(2, "B", Path("C:/some folder/b.mp4"))
        return sim.camera_pipeline(camera, self.INFO, decoder, "mfaacdec")

    def test_a_camera_is_sent_with_its_audio_under_its_stream_name(self) -> None:
        text = self._branch("d3d11h264dec")
        self.assertIn('location="C:/some folder/b.mp4"', text)
        self.assertIn('ndi-name="Camera 2"', text)
        self.assertIn("framerate=30/1", text)
        self.assertIn("c2.video", text)
        self.assertIn("c2.audio", text)

    def test_only_the_gpu_decoder_needs_a_download(self) -> None:
        self.assertIn("d3d11download", self._branch("d3d11h264dec"))
        self.assertNotIn("d3d11download", self._branch("openh264dec"))


if __name__ == "__main__":
    unittest.main()
