"""Keeping the NDI library off CUDA without taking CUDA from ffmpeg.

The environment is patched in every test, so nothing leaks into the test
process.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from app.config.settings import AppSettings
from app.media.ndi_decode import configure_ndi_decoder
from app.tools import mp4_encode

_CUDA = "CUDA_VISIBLE_DEVICES"
_MARKER = mp4_encode.APP_HID_CUDA_ENV


def _clean_environment(**extra: str):
    """`os.environ` without either variable, plus `extra`, restored afterwards."""
    base = {k: v for k, v in os.environ.items() if k not in (_CUDA, _MARKER)}
    base.update(extra)
    return mock.patch.dict(os.environ, base, clear=True)


class ConfigureNdiDecoderTests(unittest.TestCase):
    def test_cuda_is_hidden_and_marked_as_the_apps_doing(self) -> None:
        with _clean_environment():
            configure_ndi_decoder(use_cuda=False)
            self.assertEqual(os.environ[_CUDA], "-1")
            self.assertIn(_MARKER, os.environ)

    def test_use_cuda_leaves_the_environment_alone(self) -> None:
        with _clean_environment():
            configure_ndi_decoder(use_cuda=True)
            self.assertNotIn(_CUDA, os.environ)
            self.assertNotIn(_MARKER, os.environ)

    def test_a_value_the_user_set_is_kept_and_not_claimed(self) -> None:
        for use_cuda in (False, True):
            with self.subTest(use_cuda=use_cuda), _clean_environment(**{_CUDA: "0"}):
                with self.assertLogs("app.media.ndi_decode", level="WARNING"):
                    configure_ndi_decoder(use_cuda=use_cuda)
                self.assertEqual(os.environ[_CUDA], "0")
                self.assertNotIn(_MARKER, os.environ)

    def test_a_second_call_is_quiet(self) -> None:
        # The first call's own value must not be mistaken for the user's.
        with _clean_environment():
            configure_ndi_decoder(use_cuda=False)
            with self.assertNoLogs("app.media.ndi_decode", level="WARNING"):
                configure_ndi_decoder(use_cuda=False)
            self.assertIn(_MARKER, os.environ)


class FfmpegEnvironmentTests(unittest.TestCase):
    # A child that reports what it inherited.
    _REPORT = (
        "import os; print(os.environ.get('CUDA_VISIBLE_DEVICES', 'unset'), "
        f"os.environ.get('{_MARKER}', 'unset'))"
    )

    def _child_sees(self) -> str:
        result = mp4_encode._run([sys.executable, "-c", self._REPORT], timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_a_child_process_gets_cuda_back_after_the_app_hid_it(self) -> None:
        with _clean_environment():
            configure_ndi_decoder(use_cuda=False)
            self.assertEqual(self._child_sees(), "unset unset")
            # Only the child's copy changes.
            self.assertEqual(os.environ[_CUDA], "-1")

    def test_a_users_own_value_reaches_the_child(self) -> None:
        with _clean_environment(**{_CUDA: "-1"}):
            self.assertEqual(self._child_sees(), "-1 unset")

    def test_nothing_is_rewritten_when_the_app_hid_nothing(self) -> None:
        with _clean_environment():
            self.assertIsNone(mp4_encode._child_environment())


class NdiCudaDecodeSettingTests(unittest.TestCase):
    def _load(self, body: str) -> AppSettings:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "app_settings.toml"
            path.write_text(body, encoding="utf-8")
            return AppSettings.load(path)

    def test_off_unless_asked_for(self) -> None:
        self.assertFalse(self._load("[app]\ntarget_fps = 30.0\n").media_ndi_cuda_decode)

    def test_can_be_turned_on(self) -> None:
        self.assertTrue(self._load("[media]\nndi_cuda_decode = true\n").media_ndi_cuda_decode)

    def test_a_string_is_rejected(self) -> None:
        # "false" in quotes would read as true.
        with self.assertRaises(RuntimeError) as ctx:
            self._load('[media]\nndi_cuda_decode = "false"\n')
        self.assertIn("ndi_cuda_decode", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
