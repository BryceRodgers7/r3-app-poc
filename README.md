# Sports Replay POC

Windows desktop proof of concept for live sports replay using **Python** and **PySide6**, with a **GStreamer**-centered media path (preview, file recording, and rolling replay). Production ingest is **NDI-only**; a synthetic test source exists for camera-less development. See *Temporary vs intended to remain* below for which paths still go through Python.

**Developing on Windows:** the media layer loads **GStreamer** through **PyGObject** (`gi`). That stack is easiest with a coherent MSYS2 **UCRT64** Python and GStreamer install. If you see import or DLL issues outside that environment, read [docs/UCRT64_DEVELOPMENT.md](docs/UCRT64_DEVELOPMENT.md).

**Enabling NDI sources:** the `ndi` feed kind is served by GStreamer’s `ndisrc` element from `gst-plugins-rs`, plus the NewTek NDI runtime. For install and `ndi_name` configuration (including the full `HOSTNAME (Source)` form), see [docs/NDI_SETUP.md](docs/NDI_SETUP.md).

Target vs current design (multi-feed, two windows, future playback model) is described in [ARCHITECTURE.md](ARCHITECTURE.md).

## Run

1. Create and activate a virtual environment:
   `python -m venv .venv`
   `.venv\Scripts\activate`
2. Install dependencies. For the GStreamer code paths, include the **media** extra so **PyGObject** is installed:
   `python -m pip install -e ".[media]"`
3. On Windows, run from a context where the **UCRT64** GStreamer + `gi` stack matches the interpreter (see [docs/UCRT64_DEVELOPMENT.md](docs/UCRT64_DEVELOPMENT.md)).
4. Launch the app:
   `python main.py`

**Optional** `app_settings.toml` in the working directory sets ingest and paths (see [app/config/settings.py](app/config/settings.py)). If the file defines `[[feeds]]`, at least one feed must have `enabled = true` and the legacy `[source]` section is ignored. With no `[[feeds]]` table, the app uses a single feed from `[source]`.

## Post-session MP4 export (Phase 8)

After the recording app has been **shut down** and the session is **finalized**, run the post-session processor to produce one long-form MP4 per game per feed. Source MKV segments stay on disk untouched.

Dependencies:

- **ffmpeg and ffprobe** must be installed and either on PATH or passed via `--ffmpeg-path`. On MSYS2 UCRT64:
  `pacman -S mingw-w64-ucrt-x86_64-ffmpeg`
  Default install location is `C:\msys64\ucrt64\bin\ffmpeg.exe`, which is also searched when ffmpeg is not on PATH.

The same encoder runs three ways, all through `app/tools/mp4_encode.py`:

- **In the app**: the operator window's **Post-process & Exit** link (`run_post_process`). Before it stops the recording it checks that ffmpeg/ffprobe and the metadata database are usable; if not, it says why in a message box and changes nothing, so the operator can fix the setting and try again. It then asks for confirmation (a big **Return to game** button and a small **Process & Quit** one). Once processing is under way, the video on both windows goes blank and the feeds stop. While encoding, the dialog shows which file is running and which path is in use (Intel + NVIDIA GPUs, NVIDIA only, or the CPU). Configure it in `app_settings.toml`:

  ```toml
  [post_process]
  gpu = true                                         # false = CPU only
  ffmpeg_path = "C:/msys64/ucrt64/bin/ffmpeg.exe"    # only if not on PATH
  ```
- **`python -m app.tools.post_session_processor`** (below): DB-aware, also writes `plays.json` and the `export_artifacts` rows.
- **`python -m app.tools.mp4_encode <session>`** (or `python tools/make_mp4.py <session>`): needs no database, only the session folder. It also marks the session `finalized`. Use `--all` for every session, `--dry-run` to preview. It does not write `plays.json`. You can copy `app/tools/mp4_encode.py` alone to another PC; it needs only Python and ffmpeg.

Usage:

```
python -m app.tools.post_session_processor <session_path> [options]
```

Examples (Windows / Git Bash):

```
# Default — print plan, encode each (game, feed) to <session>/processed/<date>_<time>_game<N>_<camera>.mp4
python -m app.tools.post_session_processor C:/SportsReplay/sessions/session_118 --ffmpeg-path C:/msys64/ucrt64/bin/ffmpeg.exe

# Plan only, no encoding
python -m app.tools.post_session_processor C:/SportsReplay/sessions/session_118 --dry-run
```

Or, to skip `--ffmpeg-path` on every run, add the bin dir to PATH for your shell:

```
export PATH="/c/msys64/ucrt64/bin:$PATH"
python -m app.tools.post_session_processor C:/SportsReplay/sessions/session_118
```

Behavior:

- **Refuses to run** on sessions in any state other than `finalized`. Use the recording app's recovery dialog to finalize a `dirty` / `stopped` session first.
- **File-locks** the session directory via `<session>/.processing.lock` (shared with `mp4_encode`) so concurrent runs fail-fast. The lock holds the owner's PID; a lock left by a crashed run is reclaimed automatically.
- **Encodes** to H.264 High 4.1 + AAC (128 kbps), limited-range yuv420p, `+faststart`, capped at 5 Mbps. By default it decodes on the Intel iGPU (`mjpeg_qsv`) and encodes on the NVIDIA GPU (`h264_nvenc`); a one-second test encode at start decides whether each GPU path works, and each file falls back to the next path (NVENC with CPU decode, then x264 on the CPU) if it fails. `--no-gpu` forces the CPU.
- **Checks before and after**: refuses to encode a game if any of its segments is unreadable (ffmpeg's concat would silently cut it out), skips 0-byte leftover segments, trims the audio-only prefix that games after the first start with, and discards an output whose length does not match the segments. The MP4 is written as `*.partial.mp4` and renamed only once it passes, so a crash never leaves a truncated file under the real name.
- **Output**: flat in `<session_path>/processed/`, one file per (game, camera): `<date>_<time>_game<N>_<camera short name>.mp4` (date and time are the match's, camera names come from `session.json`), plus `<date>_<time>_game<N>_plays.json` per game. There are no per-game folders.
- **Idempotent re-runs (Phase 8.C)**: every export attempt persists a row into the `export_artifacts` SQLite table. A subsequent run skips any `(kind, game, feed)` triple that already has a `success` row **and** whose MP4 is still on disk; a success row whose file was deleted is re-encoded. Failed attempts are retried automatically on re-run; pass `--force` to ignore prior successes too.
- **Session state**: the in-app path leaves `session.json` alone (the session state machine finalizes it on quit). `mp4_encode` marks a `dirty` or `finalized` session `finalized` when every output succeeded.
- **Exit codes:** `0` — all artifacts encoded (or all skipped, or `--dry-run`); `1` — one or more artifacts failed; `2` — pre-flight failure (validation, missing DB, missing ffmpeg, lock held).

Options:

- `--dry-run` — print the export plan and exit without encoding.
- `--force` — re-encode every artifact even when a prior `success` row exists.
- `--ffmpeg-path PATH` — override ffmpeg binary location (otherwise PATH, then `C:/msys64/ucrt64/bin`).
- `--no-gpu` — encode on the CPU only.
- `--metadata-db PATH` — override DB location (default `<session_path>/../../metadata.db`, i.e. `<base_data_dir>/metadata.db`).
- `-v` / `--verbose` — DEBUG-level logging.

Phase 8 (✅ shipped end-to-end) produces a long-form MP4 per `(game, feed)` plus a `<date>_<time>_game<N>_plays.json` sidecar per game describing the operator-marked play boundaries (`play_number`, `start_seconds` game-relative, `length_seconds`). Downstream tooling consumes the JSON to navigate the matching MP4. There are no short-clip MP4 outputs — that requirement was dropped in favor of the JSON sidecar + long-form MP4 combination. See [docs/r3_app_architecture.md](docs/r3_app_architecture.md) Phase 7 / 8 sequencing notes for details.

## Performance acceptance harness (Phase 11.D)

`tools/perf_acceptance.py` drives the recording stack headlessly against synthetic feeds, captures per-feed telemetry to a JSON profile, and applies the §16.3 pass/fail rules so a rig can verify "did I regress?" without a manual run. The harness builds the same coordinator graph production uses (under `QCoreApplication`, no widgets), so encoder, queue policy, and `splitmuxsink` are exercised end-to-end.

Usage:

```
# Smoke test — 1 feed, 30s, fail-fast
python -m tools.perf_acceptance --smoke

# Full multi-feed run (default 5 minutes)
python -m tools.perf_acceptance --feeds 4 --resolution 1280x720 --fps 30 --duration 300

# Override harness data directory so it does not mingle with operator session data
python -m tools.perf_acceptance --feeds 2 --duration 60 --data-dir C:/tmp/perf
```

Exit code: `0` on pass, `1` on any §16.3 failure.

Pass/fail rules (all must hold):

- Source FPS p50 within 1% of `--fps` for every feed.
- Recording FPS p50 within 1% of source FPS p50 for every feed.
- Preview and recording queue saturation peaks ≤ 75% for every feed.
- No `recording_branch_saturated` / `disk_full` / `disk_full_imminent` health events fired.

Profile artifacts:

- Written to `<base_data_dir>/perf_profiles/<hostname>/<utc_iso>_<feeds>x<WxH>.json`.
- Newest 50 retained per host; older artifacts pruned automatically.
- Schema includes per-feed `source_fps_{p50,p95,min}`, `recording_fps_{p50,p95,min}`, dropped-buffer max, queue saturation peaks, the run's full health-event log, and the resulting `passed` / `failures[]`.
- The diagnostics widget surfaces the most recent profile's pass/fail status, so a rig with no terminal open can still tell if it last passed acceptance.

Caveats:

- Synthetic feeds run on the `python_push` pipeline path, so the harness measures pipeline plumbing (encoder branch, queue saturation, splitmuxsink finalization, disk throughput), not real NDI ingest. The 720p@30 ceiling on the synthetic path applies — runs at 1080p with synthetic feeds are expected to surface saturation.
- Audio is forced off for harness runs because the synthetic source has no audio stream and `splitmuxsink` would stall waiting on it.
- The `--data-dir` default is `<cwd>/perf_acceptance_data` so harness sessions don't mingle with operator session data. Profile artifacts go under that directory's `perf_profiles/<hostname>/` unless `--profile-dir` overrides.

- **`kind = "ndi"`**: use the NDI receiver (GStreamer) for that feed. Production deployments use this exclusively.
- **`kind = "synthetic"`**: deterministic synthetic test pattern from [app/media/test_source.py](app/media/test_source.py). Dev-only fallback for machines without NDI hardware.

USB / OpenCV / GStreamer-camera ingest was removed in Phase 2.5; `kind = "auto"` now produces a startup error.

## GPU engine log

`tools/gpu_engine_log.ps1` logs every GPU engine's use once a second, for the app and for all programs, from Windows' `GPU Engine` performance counters (the numbers behind Task Manager's GPU graphs). It shows which GPU decodes the cameras' video and which one draws the tiles, and is the tool used for [docs/NDI_OPEN_BUGS.md](docs/NDI_OPEN_BUGS.md) section 10.

Start it before the app, from the repository folder in a second terminal; it waits for the app, then logs until the app exits:

```
powershell -NoProfile -ExecutionPolicy Bypass -File tools/gpu_engine_log.ps1
```

- Writes `gpu_engines_<date-time>.csv` in the current folder (`-Out` to choose), with columns `time,adapter,engine,all_pct,app_pct`: one row per GPU engine per second, e.g. `3d_0`, `videodecode_1`, `copy_5`, on a GPU named as Windows reports it.
- Prints a summary every 10 s: each GPU's drawing (3D) load, all programs and the app, and the app's video decoding.
- `-Seconds` caps the run (default 3600), `-NoWait` starts logging at once, and `-Process` names the app's processes (default: those starting with `python`).

## Current vertical slice

- **Two windows:** an **operator** window (live multiview, transport controls) and a **program** window (live multiview only), each with its own `PlaybackController` and `MultiFeedOutputRenderer`.
- A **new session** is created on startup; live preview runs for enabled feeds. **Long "game" recording to disk is not started automatically** — use **Start game recording** in the operator UI. Each press of Start allocates a fresh `game_NNN` subdir; segment files land at `{base_data_dir}/sessions/{session_id}/recording/<game_NNN>/<feed_id>/segment_NNNNN.mkv` (default `base_data_dir` is `C:\SportsReplay`, overridable in TOML).
- **Replay reads from the recorded segments** via `RecordingSegmentReplayStore` and per-feed `SegmentDecoder` (slice 4.C / 4.D). Replay is only available while recording is active; transport returns to the live state when recording stops.
- **Pause** freezes the viewed frame (operator output when not in program-live-only mode). The "behind live" counter advances at wall-clock rate (1s per real second) while paused or in replay.
- **Rewind 10s** switches the view to buffered content while ingest continues; repeated clicks accumulate. **Jump to live** returns to the newest frame.
- **Slow 1/2x** and **Slow 1/4x** (operator) adjust replay playback rate only — they do not auto-rewind. Ingest and disk recording are independent of the viewed rate.
- **Stop game recording** finalizes the in-flight segment (matroskamux trailer is forced via `splitmuxsink.split-now`) and clears all transport status back to fresh-startup state. The next Start creates a new `game_NNN` folder and a fresh splitmuxsink instance — no risk of appending to the previous game's last file. **Caveat:** the split-on-stop sequence leaves one short, trailer-less "dud" file at the tail of each game's folder that is not openable in media players. The startup recovery scan quarantines or marks it dirty on the next launch.
- **Mark plays during recording.** Every moment of a recording belongs to a play (Phase 7.H). Press **Start game recording** → Play #1 opens implicitly. Press **Next Play** to close the current play and open the next; press **Replay Play** to seek playback to the current play's start at 1.0x. Both buttons are greyed out when not recording. The current `Play #N` is tracked on playback state and shown on the diagnostic status bar's Play row and the camera-ribbon selector label; it is no longer drawn over the video (all on-feed chrome was removed). Plays persist to a SQLite `plays` table, scoped per-game (the counter resets each game).
- **Audio is dynamic** (Phase 9.C). The audio_record branch is wired into `splitmuxsink` only after a buffer probe sees an audio buffer flow from the source. NDI feeds without an audio stream produce video-only segments without operator intervention. `[recording] audio_enabled = false` is preserved as a manual override for forced video-only.

## Temporary vs intended to remain

**Temporary or transitional for this milestone**

- **Synthetic test source** in [app/media/test_source.py](app/media/test_source.py) — deterministic frame generator for dev environments without NDI hardware. Stays on the `python_push` path by design; not productionized.
- **NumPy / OpenCV BGR** `MediaFrame` payloads and pushing frames from Python into GStreamer in [app/media/pipeline_manager.py](app/media/pipeline_manager.py) — the graph is still described as transitional until Phase 3 lands native NDI ingest for production NDI feeds.
- The trailer-less "dud" file produced at the end of each game (see *Current vertical slice*) is an artifact of the current `split-now`-on-Stop strategy and may be eliminated by a cleaner finalize path later.

**Intended to remain (stable seams)**

- Source abstraction in [app/media/source_interface.py](app/media/source_interface.py)
- Per-feed `FeedRegistry`, `FeedRuntime`, and media coordination in [app/media/pipeline_manager.py](app/media/pipeline_manager.py)
- Native **splitmuxsink-driven** segmented recording owned by each feed's `PipelineManager`; segment metadata persisted via [app/storage/metadata_db.py](app/storage/metadata_db.py) and indexed in-memory by [app/storage/segment_index.py](app/storage/segment_index.py)
- Replay query layer in [app/storage/segment_replay_store.py](app/storage/segment_replay_store.py) and replay decoding in [app/media/segment_decoder.py](app/media/segment_decoder.py)
- Per-output view-state / transport in [app/core/playback_controller.py](app/core/playback_controller.py), anchored to [app/core/session_clock.py](app/core/session_clock.py) for smooth wall-clock-resolution status timestamps
- Crash recovery + dirty-session prompt in [app/storage/session_recovery.py](app/storage/session_recovery.py) and [app/ui/recovery_dialog.py](app/ui/recovery_dialog.py)
