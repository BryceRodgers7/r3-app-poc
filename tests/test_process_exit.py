"""The app's way out: no DLL unload, so the NDI library cannot hang it.

The real behaviour is checked in child processes, because the function ends
the process that calls it. `main.run` is checked with the exit stubbed out.
"""

from __future__ import annotations

import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import main

_REPO = Path(__file__).resolve().parents[1]

_CHILD = """
    import atexit, logging, pathlib, sys, threading, time
    from app.core.process_exit import exit_without_dll_unload

    folder = pathlib.Path(sys.argv[1])
    logging.basicConfig(filename=folder / "child.log", level=logging.INFO)
    atexit.register(lambda: (folder / "atexit-ran").touch())

    def finish_work():
        time.sleep(0.3)
        (folder / "thread-finished").touch()

    threading.Thread(target=finish_work, daemon=False).start()
    logging.getLogger("child").info("last words")
    print("on stdout")
    exit_without_dll_unload(int(sys.argv[2]))
    (folder / "returned").touch()
"""


class ExitWithoutDllUnloadTests(unittest.TestCase):
    def _run_child(self, folder: str, code: int) -> subprocess.CompletedProcess:
        env = dict(os.environ, PYTHONPATH=str(_REPO), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run(
            [sys.executable, "-c", textwrap.dedent(_CHILD), folder, str(code)],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
            cwd=_REPO,
        )

    def test_keeps_the_exit_code_and_finishes_the_app_work_first(self) -> None:
        for code in (0, 7):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as folder:
                result = self._run_child(folder, code)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertTrue(os.path.exists(os.path.join(folder, "thread-finished")))
                self.assertIn("last words", Path(folder, "child.log").read_text())
                self.assertIn("on stdout", result.stdout)
                self.assertFalse(os.path.exists(os.path.join(folder, "returned")))

    @unittest.skipUnless(sys.platform == "win32", "TerminateProcess is Windows-only")
    def test_does_not_go_through_the_normal_exit_path(self) -> None:
        # `atexit` running would mean the process took the ordinary way out,
        # which ends in the DLL unload that can hang.
        with tempfile.TemporaryDirectory() as folder:
            result = self._run_child(folder, 0)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(os.path.exists(os.path.join(folder, "atexit-ran")))


class _Exited(Exception):
    pass


class MainRunTests(unittest.TestCase):
    def _exit_code_for(self, **main_behaviour: object) -> int:
        with (
            mock.patch.object(main, "main", **main_behaviour),
            mock.patch.object(main, "exit_without_dll_unload", side_effect=_Exited) as leave,
            mock.patch("sys.stderr", new_callable=io.StringIO),
        ):
            with self.assertRaises(_Exited):
                main.run()
        return leave.call_args.args[0]

    def test_the_event_loop_result_is_the_exit_code(self) -> None:
        self.assertEqual(self._exit_code_for(return_value=0), 0)
        self.assertEqual(self._exit_code_for(return_value=3), 3)

    def test_system_exit_goes_the_same_way(self) -> None:
        self.assertEqual(self._exit_code_for(side_effect=SystemExit()), 0)
        self.assertEqual(self._exit_code_for(side_effect=SystemExit(4)), 4)
        self.assertEqual(self._exit_code_for(side_effect=SystemExit("bad config")), 1)

    def test_an_unhandled_error_is_logged_and_goes_the_same_way(self) -> None:
        with self.assertLogs("main", level="CRITICAL") as logs:
            code = self._exit_code_for(side_effect=RuntimeError("boom"))
        self.assertEqual(code, 1)
        self.assertIn("boom", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
