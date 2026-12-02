"""Focused tests for TOML-backed application settings."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from app.config.settings import AppSettings
from app.core.feed_registry import FeedRegistry
from app.core.models import FeedDefinition
from app.media.source_factory import build_source_for_feed


class AppSettingsTests(unittest.TestCase):
    def test_load_returns_defaults_when_file_is_missing(self) -> None:
        settings = AppSettings.load(Path("missing_app_settings.toml"))

        self.assertEqual(settings.default_source_kind, "synthetic")
        self.assertIsNone(settings.ndi_source_name)
        self.assertEqual(settings.default_feed_id, "feed_main")
        # Slice 3.C default — production warnings are off until opted in.
        self.assertEqual(settings.app_mode, "development")

    def test_load_accepts_production_app_mode(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[app]
app_mode = "production"
""".strip(),
                encoding="utf-8",
            )
            settings = AppSettings.load(config_path)
        self.assertEqual(settings.app_mode, "production")

    def test_load_rejects_unknown_app_mode(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[app]
app_mode = "staging"
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                AppSettings.load(config_path)

    def test_load_reads_source_configuration_from_toml(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[app]
base_data_dir = 'D:\\ReplayData'
target_fps = 29.97
enable_embedded_audio = true
live_audio_monitor_enabled = false
audio_sample_rate = 44100
audio_channels = 1
audio_bitrate = 96000

[source]
kind = "ndi"
display_name = "NDI Bench Camera"
feed_id = "feed_ndi"
ndi_name = "OBS-PC (Camera)"
""".strip(),
                encoding="utf-8",
            )

            settings = AppSettings.load(config_path)

        self.assertEqual(settings.base_data_dir, Path(r"D:\ReplayData"))
        self.assertEqual(settings.target_fps, 29.97)
        self.assertEqual(settings.default_source_kind, "ndi")
        self.assertEqual(settings.default_source_name, "NDI Bench Camera")
        self.assertEqual(settings.default_feed_id, "feed_ndi")
        self.assertEqual(settings.ndi_source_name, "OBS-PC (Camera)")
        self.assertTrue(settings.enable_embedded_audio)
        self.assertFalse(settings.live_audio_monitor_enabled)
        self.assertEqual(settings.audio_sample_rate, 44100)
        self.assertEqual(settings.audio_channels, 1)
        self.assertEqual(settings.audio_bitrate, 96000)

    def test_load_rejects_legacy_auto_kind_with_migration_hint(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[source]
kind = "auto"
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                AppSettings.load(config_path)
        self.assertIn("Phase 2.5", str(ctx.exception))

    def test_feed_registry_uses_loaded_source_settings(self) -> None:
        settings = AppSettings(
            default_feed_id="feed_ndi",
            default_source_name="Program Camera",
            default_source_kind="ndi",
            ndi_source_name="Program NDI",
        )

        registry = FeedRegistry.build_default(settings)
        feed = registry.get_primary_feed()

        self.assertEqual(feed.feed_id, "feed_ndi")
        self.assertEqual(feed.display_name, "Program Camera")
        self.assertEqual(feed.source_kind, "ndi")
        self.assertEqual(feed.ndi_name, "Program NDI")

    def test_media_hardware_acceleration_defaults_to_auto(self) -> None:
        # No [media] table in TOML — default kicks in.
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[app]
target_fps = 30.0
""".strip(),
                encoding="utf-8",
            )
            settings = AppSettings.load(config_path)
        self.assertEqual(settings.media_hardware_acceleration, "auto")

    def test_media_hardware_acceleration_round_trip(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[media]
hardware_acceleration = "intel"
""".strip(),
                encoding="utf-8",
            )
            settings = AppSettings.load(config_path)
        self.assertEqual(settings.media_hardware_acceleration, "intel")

    def _load_media(self, body: str, app_body: str = "") -> AppSettings:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                (f"[app]\n{app_body}\n" if app_body else "") + body,
                encoding="utf-8",
            )
            return AppSettings.load(config_path)

    def test_working_pixel_format_defaults_to_nv12(self) -> None:
        self.assertEqual(AppSettings().media_working_pixel_format, "NV12")
        self.assertEqual(self._load_media("[media]\n").media_working_pixel_format, "NV12")

    def test_working_pixel_format_round_trip_is_case_insensitive(self) -> None:
        settings = self._load_media('[media]\nworking_pixel_format = "bgr"\n')
        self.assertEqual(settings.media_working_pixel_format, "BGR")

    def test_working_pixel_format_rejects_unknown_values(self) -> None:
        with self.assertRaises(RuntimeError) as raised:
            self._load_media('[media]\nworking_pixel_format = "I420"\n')
        self.assertIn("working_pixel_format", str(raised.exception))

    def test_nv12_with_an_odd_target_size_is_rejected_when_asked_for(self) -> None:
        with self.assertRaises(RuntimeError) as raised:
            self._load_media(
                '[media]\nworking_pixel_format = "NV12"\n',
                app_body="target_frame_width = 1281\ntarget_frame_height = 720",
            )
        self.assertIn("even", str(raised.exception))

    def test_odd_target_size_without_the_key_falls_back_to_bgr(self) -> None:
        # Configs that predate NV12 keep running.
        settings = self._load_media(
            "[media]\n",
            app_body="target_frame_width = 641\ntarget_frame_height = 361",
        )
        self.assertEqual(settings.media_working_pixel_format, "BGR")

    def test_bgr_accepts_an_odd_target_size(self) -> None:
        settings = self._load_media(
            '[media]\nworking_pixel_format = "BGR"\n',
            app_body="target_frame_width = 641\ntarget_frame_height = 361",
        )
        self.assertEqual(settings.media_working_pixel_format, "BGR")

    def test_queue_policy_defaults_match_pre_11c_constants(self) -> None:
        # Phase 11.C regression guardrail: the defaults must match
        # what was hardcoded in `pipeline_manager.py` since Phase 3.B.
        # If anyone ever bumps these we want the test to flag it.
        settings = AppSettings()
        self.assertEqual(
            settings.media_preview_queue_policy,
            {"leaky": 2, "max_buffers": 4, "max_size_time_ms": 200},
        )
        self.assertEqual(
            settings.media_recording_queue_policy,
            {"leaky": 0, "max_buffers": 256, "max_size_time_ms": None},
        )

    def test_queue_policy_partial_override_merges_with_defaults(self) -> None:
        # Setting only `max_buffers` keeps the other two at default.
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[media.queue_policy.recording]
max_buffers = 16
""".strip(),
                encoding="utf-8",
            )
            settings = AppSettings.load(config_path)
        self.assertEqual(
            settings.media_recording_queue_policy,
            {"leaky": 0, "max_buffers": 16, "max_size_time_ms": None},
        )

    def test_queue_policy_rejects_invalid_leaky(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[media.queue_policy.preview]
leaky = 5
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                AppSettings.load(config_path)
        self.assertIn("leaky", str(ctx.exception))

    def test_queue_policy_rejects_zero_max_buffers(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[media.queue_policy.preview]
max_buffers = 0
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                AppSettings.load(config_path)

    def test_encoder_settings_defaults(self) -> None:
        settings = AppSettings()
        self.assertEqual(settings.recording_encoder_settings["mjpeg"]["quality"], 85)
        self.assertEqual(
            settings.recording_encoder_settings["prores"]["profile"], "lt"
        )
        self.assertEqual(
            settings.recording_encoder_settings["dnxhr"]["profile"], "lb"
        )

    def test_encoder_settings_round_trip(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[recording.encoder_settings.mjpeg]
quality = 60
""".strip(),
                encoding="utf-8",
            )
            settings = AppSettings.load(config_path)
        self.assertEqual(
            settings.recording_encoder_settings["mjpeg"]["quality"], 60
        )
        # Defaults preserved for codecs that aren't on the live path
        # but whose entries the encoder factory still uses internally.
        self.assertEqual(
            settings.recording_encoder_settings["prores"]["profile"], "lt"
        )
        self.assertEqual(
            settings.recording_encoder_settings["dnxhr"]["profile"], "lb"
        )

    def test_encoder_settings_rejects_quality_out_of_range(self) -> None:
        for bad in (0, 101):
            with self.subTest(quality=bad):
                with TemporaryDirectory() as temp_dir:
                    config_path = Path(temp_dir) / "app_settings.toml"
                    config_path.write_text(
                        f"""
[recording.encoder_settings.mjpeg]
quality = {bad}
""".strip(),
                        encoding="utf-8",
                    )
                    with self.assertRaises(RuntimeError):
                        AppSettings.load(config_path)

    def test_encoder_settings_rejects_unknown_codec_key(self) -> None:
        # Phase 11.B follow-up: the live recording matrix is
        # MJPEG-only, so even prores/dnxhr keys under
        # `encoder_settings` are rejected at config-load.
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[recording.encoder_settings.dnxhr]
profile = "lb"
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                AppSettings.load(config_path)
        self.assertIn("dnxhr", str(ctx.exception))

    def test_encoder_settings_rejects_unknown_codec(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[recording.encoder_settings.h264]
quality = 80
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                AppSettings.load(config_path)

    def test_recording_accepts_mjpeg_mkv(self) -> None:
        # Phase 11.B follow-up: live recording matrix is MJPEG+MKV only.
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[recording]
codec = "mjpeg"
container = "mkv"
""".strip(),
                encoding="utf-8",
            )
            settings = AppSettings.load(config_path)
        self.assertEqual(settings.recording_codec, "mjpeg")
        self.assertEqual(settings.recording_container, "mkv")

    def test_recording_rejects_prores_with_export_hint(self) -> None:
        # ProRes is rejected at config-load with a hint pointing at
        # the post-session processor for archive deliverables.
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[recording]
codec = "prores"
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                AppSettings.load(config_path)
        self.assertIn("prores", str(ctx.exception))
        self.assertIn("post-session processor", str(ctx.exception))

    def test_recording_rejects_dnxhr_with_export_hint(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[recording]
codec = "dnxhr"
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                AppSettings.load(config_path)
        self.assertIn("dnxhr", str(ctx.exception))
        self.assertIn("post-session processor", str(ctx.exception))

    def test_recording_rejects_mov_container(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[recording]
container = "mov"
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                AppSettings.load(config_path)
        self.assertIn("mov", str(ctx.exception))

    def test_recording_rejects_unknown_codec(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[recording]
codec = "h264"
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                AppSettings.load(config_path)
        self.assertIn("h264", str(ctx.exception))

    def test_recording_rejects_unknown_container(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[recording]
container = "mp4"
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                AppSettings.load(config_path)
        self.assertIn("mp4", str(ctx.exception))

    def test_media_hardware_acceleration_rejects_unknown_value(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[media]
hardware_acceleration = "vulkan"
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                AppSettings.load(config_path)
        self.assertIn("hardware_acceleration", str(ctx.exception))

    def test_load_reads_feeds_array_for_multi_feed(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[app]
target_fps = 30.0

[[feeds]]
feed_id = "a"
display_name = "Synthetic A"
kind = "synthetic"

[[feeds]]
feed_id = "b"
display_name = "NDI B"
kind = "ndi"
ndi_name = "Sender 1"
""".strip(),
                encoding="utf-8",
            )

            settings = AppSettings.load(config_path)

        self.assertEqual(len(settings.feeds_table_rows), 2)
        registry = FeedRegistry.build_default(settings)
        enabled = registry.get_enabled_feeds()
        self.assertEqual(len(enabled), 2)
        self.assertEqual(enabled[0].feed_id, "a")
        self.assertEqual(enabled[0].source_kind, "synthetic")
        self.assertEqual(enabled[1].source_kind, "ndi")
        self.assertEqual(enabled[1].ndi_name, "Sender 1")

    def test_load_rejects_legacy_auto_kind_in_feeds_table(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[[feeds]]
feed_id = "legacy"
kind = "auto"
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                AppSettings.load(config_path)
        self.assertIn("Phase 2.5", str(ctx.exception))

    def test_source_chain_reports_embedded_audio_capability_for_ndi(self) -> None:
        settings = AppSettings(default_source_kind="ndi")
        ndi_source = build_source_for_feed(
            settings,
            FeedDefinition(
                feed_id="ndi",
                display_name="NDI",
                source_kind="ndi",
                ndi_name="Sender",
            ),
        )
        synthetic_source = build_source_for_feed(
            settings,
            FeedDefinition(
                feed_id="dev",
                display_name="Dev",
                source_kind="synthetic",
            ),
        )

        self.assertTrue(ndi_source.supports_embedded_audio())
        self.assertFalse(synthetic_source.supports_embedded_audio())


class NdiTimestampModeSettingsTests(unittest.TestCase):
    """`ndi_timestamp_mode` on `[[feeds]]` rows and the legacy `[source]` block."""

    def _load(self, toml_text: str) -> AppSettings:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(toml_text.strip(), encoding="utf-8")
            return AppSettings.load(config_path)

    def test_unset_mode_is_none_so_receiver_default_applies(self) -> None:
        settings = self._load(
            """
[[feeds]]
feed_id = "cam"
kind = "ndi"
ndi_name = "Sender"
"""
        )
        self.assertIsNone(settings.feeds_table_rows[0]["ndi_timestamp_mode"])
        feed = FeedRegistry.build_default(settings).get_primary_feed()
        self.assertIsNone(feed.ndi_timestamp_mode)
        self.assertIsNone(AppSettings().ndi_timestamp_mode)

    def test_feeds_row_mode_round_trips_to_feed_definition(self) -> None:
        settings = self._load(
            """
[[feeds]]
feed_id = "pov"
kind = "ndi"
ndi_name = "POV"
ndi_timestamp_mode = "Receive-Time"

[[feeds]]
feed_id = "obs"
kind = "ndi"
ndi_name = "OBS"
ndi_timestamp_mode = "auto"
"""
        )
        feeds = FeedRegistry.build_default(settings).get_enabled_feeds()
        # Values are normalized to the lower-case ndisrc enum nicks.
        self.assertEqual(feeds[0].ndi_timestamp_mode, "receive-time")
        self.assertEqual(feeds[1].ndi_timestamp_mode, "auto")

    def test_legacy_source_block_mode_round_trips(self) -> None:
        settings = self._load(
            """
[source]
kind = "ndi"
ndi_name = "Sender"
ndi_timestamp_mode = "timestamp"
"""
        )
        self.assertEqual(settings.ndi_timestamp_mode, "timestamp")
        feed = FeedRegistry.build_default(settings).get_primary_feed()
        self.assertEqual(feed.ndi_timestamp_mode, "timestamp")

    def test_unknown_mode_rejected_in_feeds_row(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            self._load(
                """
[[feeds]]
feed_id = "cam"
kind = "ndi"
ndi_name = "Sender"
ndi_timestamp_mode = "smooth"
"""
            )
        self.assertIn("ndi_timestamp_mode", str(ctx.exception))
        self.assertIn("receive-time-vs-timestamp", str(ctx.exception))

    def test_unknown_mode_rejected_in_source_block(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            self._load(
                """
[source]
kind = "ndi"
ndi_name = "Sender"
ndi_timestamp_mode = "smooth"
"""
            )
        self.assertIn("[source]", str(ctx.exception))


class ReplayBlockTests(unittest.TestCase):
    """Phase 12.B: `[replay]` block parsing."""

    def test_default_replay_frame_step_count_is_one(self) -> None:
        settings = AppSettings()
        self.assertEqual(settings.replay_frame_step_count, 1)

    def test_load_reads_frame_step_count(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[replay]
frame_step_count = 5
""".strip(),
                encoding="utf-8",
            )
            settings = AppSettings.load(config_path)
        self.assertEqual(settings.replay_frame_step_count, 5)

    def test_load_rejects_zero_frame_step_count(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[replay]
frame_step_count = 0
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                AppSettings.load(config_path)
        self.assertIn("frame_step_count", str(ctx.exception))

    def test_load_rejects_negative_frame_step_count(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[replay]
frame_step_count = -3
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                AppSettings.load(config_path)

    def test_load_rejects_non_integer_frame_step_count(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[replay]
frame_step_count = 2.5
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                AppSettings.load(config_path)

    def test_empty_replay_block_keeps_default(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[replay]
""".strip(),
                encoding="utf-8",
            )
            settings = AppSettings.load(config_path)
        self.assertEqual(settings.replay_frame_step_count, 1)


class ReplayAutoPauseFlagTests(unittest.TestCase):
    """Jog-wheel / step-button auto-pause `[replay]` flags."""

    def test_defaults(self) -> None:
        settings = AppSettings()
        self.assertTrue(settings.replay_jog_wheel_resume_after_release)
        self.assertFalse(settings.replay_step_button_resume_after_click)
        self.assertTrue(settings.replay_hold_paused_at_clip_start)

    def test_load_reads_flags(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[replay]
jog_wheel_resume_after_release = false
step_button_resume_after_click = true
hold_paused_at_clip_start = false
""".strip(),
                encoding="utf-8",
            )
            settings = AppSettings.load(config_path)
        self.assertFalse(settings.replay_jog_wheel_resume_after_release)
        self.assertTrue(settings.replay_step_button_resume_after_click)
        self.assertFalse(settings.replay_hold_paused_at_clip_start)

    def test_load_rejects_non_bool_flag(self) -> None:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(
                """
[replay]
jog_wheel_resume_after_release = "yes"
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx:
                AppSettings.load(config_path)
        self.assertIn("jog_wheel_resume_after_release", str(ctx.exception))


class ReplayDirectJpegDecodeFlagTests(unittest.TestCase):
    """`[replay] direct_jpeg_decode`: read replay frames straight from their JPEG bytes."""

    def _load(self, body: str) -> AppSettings:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(body.strip(), encoding="utf-8")
            return AppSettings.load(config_path)

    def test_on_by_default(self) -> None:
        self.assertTrue(AppSettings().replay_direct_jpeg_decode)
        self.assertTrue(self._load("[replay]\nrewind_seconds = 5").replay_direct_jpeg_decode)

    def test_can_be_turned_off(self) -> None:
        settings = self._load("[replay]\ndirect_jpeg_decode = false")
        self.assertFalse(settings.replay_direct_jpeg_decode)

    def test_rejects_a_non_bool(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            self._load('[replay]\ndirect_jpeg_decode = "off"')
        self.assertIn("direct_jpeg_decode", str(ctx.exception))


class PostProcessBlockTests(unittest.TestCase):
    """`[post_process]`: GPU use and the ffmpeg location for Post-process & Exit."""

    def _load(self, toml_text: str) -> AppSettings:
        with TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "app_settings.toml"
            config_path.write_text(toml_text, encoding="utf-8")
            return AppSettings.load(config_path)

    def test_defaults_use_the_gpu_and_search_for_ffmpeg(self) -> None:
        settings = AppSettings()
        self.assertTrue(settings.post_process_gpu)
        self.assertIsNone(settings.post_process_ffmpeg_path)

    def test_a_file_without_the_block_keeps_the_defaults(self) -> None:
        settings = self._load("[ui]\nshow_diagnostics = false")
        self.assertTrue(settings.post_process_gpu)
        self.assertIsNone(settings.post_process_ffmpeg_path)

    def test_empty_block_keeps_the_defaults(self) -> None:
        settings = self._load("[post_process]")
        self.assertTrue(settings.post_process_gpu)
        self.assertIsNone(settings.post_process_ffmpeg_path)

    def test_gpu_can_be_turned_off(self) -> None:
        self.assertFalse(self._load("[post_process]\ngpu = false").post_process_gpu)

    def test_gpu_can_be_stated_as_on(self) -> None:
        self.assertTrue(self._load("[post_process]\ngpu = true").post_process_gpu)

    def test_ffmpeg_path_is_read(self) -> None:
        settings = self._load(
            "[post_process]\nffmpeg_path = 'D:/tools/ffmpeg/bin/ffmpeg.exe'"
        )
        self.assertEqual(
            settings.post_process_ffmpeg_path, Path("D:/tools/ffmpeg/bin/ffmpeg.exe")
        )

    def test_blank_ffmpeg_path_means_search(self) -> None:
        settings = self._load('[post_process]\nffmpeg_path = "   "')
        self.assertIsNone(settings.post_process_ffmpeg_path)

    def test_a_quoted_gpu_value_is_rejected_not_read_as_true(self) -> None:
        # bool("false") is True in Python; a quoted value must not turn the
        # GPU on by accident.
        for raw in ('"false"', '"off"', "0", "1"):
            with self.subTest(raw=raw):
                with self.assertRaises(RuntimeError) as ctx:
                    self._load(f"[post_process]\ngpu = {raw}")
                self.assertIn("gpu", str(ctx.exception))
                self.assertIn("[post_process]", str(ctx.exception))

    def test_a_non_string_ffmpeg_path_is_rejected(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            self._load("[post_process]\nffmpeg_path = 5")
        self.assertIn("ffmpeg_path", str(ctx.exception))

    def test_the_example_file_documents_the_block(self) -> None:
        example = Path(__file__).resolve().parent.parent / "app_settings.toml.example"
        text = example.read_text(encoding="utf-8")
        self.assertIn("[post_process]", text)
        self.assertIn("gpu", text)
        self.assertIn("ffmpeg_path", text)


if __name__ == "__main__":
    unittest.main()
