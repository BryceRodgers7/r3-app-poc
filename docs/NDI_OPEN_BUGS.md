# Open NDI bugs — findings and where to pick up

Date: 2026-11-01, updated 2026-11-07
Hardware under test: Zowietek POV 4K cameras (`POVZoom-47800`, `POVZoom-55014`),
NDI over wired Ethernet to the dev PC, GStreamer 1.28.2 on MSYS2 UCRT64. The
first round used one camera; the second used two, at 1280x720@60.

> **Status (2026-11-07):** the cause of bug 1 is found and fixes for it, for the
> recording-recovery bugs it exposes, and for choppy replay are on branch
> `fix/begin-game-freeze-recovery-replay`. Verified in the real app with an
> interleaved A/B of the fresh-launch harness (12 launches of each tree, same
> cameras): **`main` stalled 13 of 24 feed starts (9 of 12 launches); the branch
> stalled 1 of 24 (1 of 12 launches)**, and every stalled feed on `main` left
> files with no database rows while the branch's feeds all indexed normally
> (section 1.4). **The freeze is much rarer but not gone**: the one branch stall
> has the same stack signature. Closing the rest needs ingest to push audio and
> video from separate threads (1.5, not done). Replay timings in 3.1 were
> measured offline, not yet by eye in the real app. Bug 2 (exit hang) is
> unchanged.

> **Update (2026-12-03):** bug 2 (exit hang), the usual startup crash
> (section 6) and the six-camera slowdown and freezing (section 8) are fixed. A
> second, rare startup crash is open (section 6.1). Two other reports are closed
> as not bugs (section 7).
> **Update (2026-12-10):** the dropped and repeated frames at 60 fps are fixed
> (section 9), confirmed on all six cameras with cables (sessions 077, 078).
> With six cameras, a group of feeds (those decoded on one GPU) can fall
> seconds behind live together when that GPU is overloaded; a maximized
> referee window with a zoomed tile, during a replay, does it (section 10,
> **open**).

Four-feed numbers in the older notes come from one camera configured as four
`[[feeds]]`. "Original code" means commit `0a894f1`, before any of the UI work.

---

## 1. A feed freezes at Begin Game, then its footage goes unindexed

### What happens

When recording starts, one or more feeds stop dead. Preview and recording both
stop, while other feeds carry on. About 8 seconds later the health check declares
the feed lost and rebuilds it. The picture comes back, so it looks recovered, but
**for the rest of that game the feed's segments never reach the database**, and
**the next game that feed records nothing at all** (1.3).

How often (two cameras, `app.log` from 2026-11-07): 8 of 26 feed starts across 13
game starts. Every one was a game-1 start after launch.

Timeline from one run (session 049, `ndi_1`):

| Time | Event |
|---|---|
| 19:08:24.245 | `Recording started for feed_id=ndi_1`. Its `source_fps` stops within about a second |
| 19:08:24.2 | `qrec` sits at `1/256`: the record queue is **not** backing up |
| 19:08:32.219 | `LIVE -> DISCONNECTED`, once `source_fps` (a 5 s average) has sat at 0 |
| 19:08:33.223 | `rebuild feed=ndi_1 starting`; 30-60 fps again 0.5 s later |
| 19:08:33.708 | It first logs `splitmuxsink opening segment index=0` |

### 1.1 The cause of the freeze: a circular wait

Found with native stack dumps taken from the running app while a feed was frozen
(`ndi_test_harness/stack.py`, two dumps 1.5 s apart, identical both times):

| Thread | Where it is stuck |
|---|---|
| `ndisrc` streaming thread | Inside a **serialized downstream query** (ALLOCATION) forwarded by the `tee` into the record `queue`, waiting for that queue to drain |
| `jpegenc` / record queue thread | Inside `splitmuxsink`'s video input, asleep on a condition variable |
| `splitmuxsink` output threads | Asleep in the output-side probe, waiting to be released |
| `matroskamux` aggregator thread | Waiting for data |

`splitmuxsink` 1.28 gathers input in GOPs. Its reference (video) stream waits in
`check_completed_gop` until **every** stream, including an audio stream that has
just been added and has no data yet, has delivered past the end of the GOP
(`gstsplitmuxsink.c`, lines 2873-2889 in 1.28.2). The audio can only come from the
`ndisrc` thread, because `ndisrcdemux` pushes audio and video from the same
thread; and that thread is blocked behind the video. Nothing breaks the wait
except tearing the pipeline down, which is what the 8 s rebuild does.

Why Begin Game: the record valve used to be opened by `connect_source`, so the
`splitmuxsink` was already mid-file when Begin Game requested its `audio_%u` pad
(the first Start took the "flag false" path, which late-builds the audio branch
onto the running element). Games 2+ build a fresh `splitmuxsink` with both pads
before any data flows, and did not stall.

Evidence for it, from the real app (harness, 2 cameras, 1280x720@60):

| Scenario | Stalled feed starts |
|---|---|
| Game 1 after a fresh launch (`launch_once.py`), the clean trials | **9 of 14** |
| Games 2-14 in one session (`cycle.py`) | **0 of 28** |
| Interleaved A/B, game 1 after a fresh launch: `main` | **13 of 24** (9 of 12 launches) |
| Interleaved A/B, game 1 after a fresh launch: the branch | **1 of 24** (1 of 12 launches) |

The headless GStreamer repro (real camera, no UI) **never** reproduced it: 0 of 42
recorded trials, with and without an injected upstream RECONFIGURE. What
triggers the serialized query in the real app is still **unknown**; the preview
windows are the likely source (resize, layout change, d3d11 reconfigure) but that
is not shown.

### 1.2 The fix (on the branch)

- `connect_source` no longer opens the record valve; `_build_pipeline` marks the
  new `splitmuxsink` as needing a fresh rebuild, so the **first Start takes the
  same path as every later game** (`_rebuild_splitmuxsink_locked`).
- `splitmuxsink` is built with `async-handling`. A closed record valve means it
  never prerolls, and without the property the pipeline's PAUSED to PLAYING change
  stays pending and an async preview sink (d3d11videosink is) gets no frames:
  measured 0 frames in 6 s, ~58 fps with it. This is what the old comment in
  `connect_source` ("closing it can block preroll") was warning about, so do not
  simply close the valve without it.
- `_rebuild_splitmuxsink_locked` no longer requests a second `audio_%u` pad when it
  has just built the audio chain. That would leave an empty audio stream, which
  stalls the video exactly as above. The first Start now reaches this path with no
  chain built, so it matters.

See [`GSTREAMER_INVARIANTS.md` §12](GSTREAMER_INVARIANTS.md).

A side effect worth knowing: segment 0 now opens at the click. Before, the
record branch was encoding all session into a temp "unrouted" folder (29-31 MB
files, 7.5 MB/s per feed) and Begin Game only redirected the *next* rotation, so
the first 0-4 s of every game went to the temp folder and were discarded.

### 1.3 The consequences, and their fixes (on the branch)

**Footage never indexed after a rebuild.** `FeedRuntime.rebuild` runs
`stop_all()`, `connect_source()`, `start_preview()` and nothing re-armed recording:
`stop_all` clears `_recording_running`, and the encoder and record probes return
early when it is False. The rebuilt `splitmuxsink` kept writing files that no probe
counted, and `_finalize_pending_segment_locked` dropped the empty segments at
DEBUG. Confirmed from today's log: all 8 frozen feeds opened segment files for the
rest of the game and indexed **none**; every healthy feed indexed `opened - 1`.

Fix: `stop_all` remembers recording was armed and indexes the partial segment;
`connect_source` starts a worker that re-arms recording through the normal
`enable_file_recording` once video is flowing and the audio decision has settled,
continuing the segment counter (`IMPLEMENTATION.md` §5.8).

**The next game records nothing.** `_teardown_pipeline` never cleared
`_audio_record_encoder`, so after a rebuild it pointed at the dead pipeline's
opusenc. The next Start's `splitmuxsink` rebuild tried to link it and raised
`WRONG_HIERARCHY` ("the next game will record zero segments"). This happened in 3
of 3 cases in the log history where a game-1 freeze was followed by a game 2
(2026-10-29 `ndi_2` and `ndi_5`, 2026-11-07 `ndi_5`), contradicting the earlier
note here that the next Begin Game "appears to clear it". Also, a rebuilt feed's
remaining game-1 footage had no audio branch at all.

Fix: teardown drops every per-pipeline reference. A Start pressed while a feed is
mid-rebuild is now remembered instead of dropped.

**Challenge shows the feed as disconnected.** Not a disconnect; the feed is live.
The referee replays from segment rows, and a feed with none is skipped
(`location is None` in `_render_at_session_time_ns`), so its tile keeps its
placeholder ("Awaiting video...", or the stale "Unable to connect to source.",
which is only ever set at startup). Fixed by the rows existing; the stale
placeholder text is still in section 3.

### 1.4 Verification (2026-11-07) and what is left

Interleaved A/B on the real app, two cameras at 1280x720@60, 12 fresh launches of
each tree (same random 5-20 s pre-click delay per pair), `run_ab`-style driver
around `launch_once.py` + `check_rows.py`:

| | `main` | branch |
|---|---|---|
| Launches with a stalled feed | **9 of 12** | **1 of 12** |
| Feed starts stalled | **13 of 24** | **1 of 24** |
| Feed footage vs database rows | every stalled feed that had written files: **files, 0 rows** (7 feeds in 6 launches; the other 6 stalled feeds had written nothing yet) | every feed: rows = files - 1, as for a healthy feed |
| Live preview rate before Begin Game | 60 and 60 in all 12 | 60 and 60 in all 12 |

- **The `async-handling` risk did not show up:** the preview branch ran at 60 fps
  at idle with the record valve closed in all 12 branch launches. That number is
  counted on the preview branch ahead of the d3d11 sinks, so it is not a look at
  the picture; eyeball the tiles too.
- **Recovery worked once for real.** In the branch's stalled launch the frozen feed
  was rebuilt after ~10 s, logged `recording re-armed after rebuild`
  (`recording_resumed`), wrote a new segment and indexed it. Its file for the
  frozen stretch was empty (0 bytes, one counted frame); the mid-session validator
  quarantined the row it was given. `stop_all` now skips indexing a segment file
  that has no data, so that row is no longer created.
- **Not yet exercised:** that the *next game* records for a rebuilt feed (the
  stale-encoder fix) is covered by unit tests only; and no zoom, replay-by-eye or
  Challenge pass was done on the branch.

### 1.5 What is left: the freeze is rarer, not gone

> **2026-12-03:** the same shared thread also deadlocked in mid-recording, there
> on a full audio record queue; that form is fixed (section 8). The query form
> described here is unchanged.

The one branch stall has the identical stack signature (the `ndisrc` thread in a
queue query wait, the record thread inside `splitmuxsink`'s input, output threads
asleep) and began within ~2 s of the click, i.e. while the new audio stream had not
yet delivered its first buffer. So the window is narrower, not closed. The fix
treats the condition for the circular wait (a stream added to a running
`splitmuxsink`) but not the other half: **one thread delivers both streams, and a
serialized query into the record queue can block it.**

The standard cure, not done here because it changes the live ingest chain and
needs another real-app run: give each demuxed stream its own thread, by putting a
`queue` after each `ndisrcdemux` pad in `NDIReceiver.build_native_chain` (video:
`queue ! videoconvert`, audio: `queue ! audioconvert`, linked in
`_on_ndisrcdemux_pad_added`). A query would then block only that stream's thread,
audio keeps reaching `splitmuxsink`, and the wait resolves. Decide whether the
video queue is leaky (a stalled record branch could never back up ingest, at the
price of dropping frames) and check it against `source_fps`/`vrate` telemetry and
latency. Verify with the same A/B.

---

## 2. Process can hang forever at exit (**fixed 2026-12-03**)

**Fix.** `python main.py` now ends with `TerminateProcess`, once the app's own
shutdown (`coordinator.shutdown`) and its non-daemon threads are done and logging
is flushed (`app/core/process_exit.py`, `main.run`). Every way out goes through
it, an unhandled error included. `atexit` handlers do not run.

Measured on six cameras with `qsvjpegenc`, closing the windows while recording:
the old exit hung 3 of 4 times, the new one 0 of 6. With the default encoder the
new exit hung 0 of 24 times (idle and recording). Scripts that build the app
themselves (`build_application`) must still terminate themselves, as the harness
drivers do.

The original report follows.

The window closes, `exit 0` is logged, and the process never ends. 2 of 12 NDI
runs. None in 3 exits on the original code, which is too few to clear it.

Native stack of the stuck process, taken with `ndi_test_harness/stack.py`:

```
NtWaitForSingleObject
WaitForSingleObjectEx
Processing.NDI.Lib.x64.dll   (15 frames, no symbols)
LdrShutdownProcess
RtlExitUserProcess
ExitProcess
Py_Exit
```

It is one thread, inside NDI's DLL teardown, waiting on a thread Windows has already
ended. `taskkill` fails and `Stop-Process` doesn't remove it: the process has
`HasExited = True` but stays listed with its ~450 MB until a reboot. Ending the
parent that spawned it does not release it either.

A lead, not proven: closing the windows destroys the native surfaces while pipelines
are running, so each feed logs `Output window was closed`, then `feed_lost`, and
`reconnect_supervisor` schedules a reconnect during shutdown. That also happens on
the original code. Stopping pipelines and receivers before the windows close would
address both. Calling `TerminateProcess` on ourselves after `exec()` returns avoids
the hang, because it skips DLL teardown, and all the harness drivers do this. It is
a workaround rather than a fix, as it would skip any cleanup that runs at exit.

**Trap, hit again on 2026-11-07:** call it with a typed 64-bit pseudo-handle,
`k32.TerminateProcess(wintypes.HANDLE(-1), code)`. Passing
`GetCurrentProcess()` through ctypes as a plain int can silently fail, and the
process then exits normally into the hang. `os._exit()` also runs the DLL detach and
hangs the same way. A one-line standalone script that opens an `ndisrc` can
produce these.

---

## 3. Smaller things

| Item | Detail |
|---|---|
| Closing the windows while recording loses the segment in progress (**open**, found 2026-12-03) | Most feeds' last file is 0 bytes although the database has a row for it, so up to one segment (4 s) per camera is lost. Pressing End Game first finalizes normally. Seen with both the old and new exit path, and with `qsvjpegenc` and `jpegenc`. Not investigated |
| Choppy 1x replay (**fixed on the branch**, section 3.1) | Two feeds replayed at about 8 frames/s |
| Black tiles entering replay | At four feeds, tiles sit black for up to about 270 ms when a challenge opens, then fill one at a time. `set_video_surface_visible(live=False)` flips to the QLabel layer before the first decoded frame arrives. Worse on the original code |
| One-frame layout glitch on hide/show | A tile being shown can render tiny in its corner for one frame while neighbours are mid-layout. Rare: about 1 in 24 transitions on both versions. Native windows move before Qt finishes the layout pass |
| Maximize/restore dark frame | One or two frames of the window mid-resize, pictures intact. Flagged more on the new layout (7 of 12 against 3 of 12), though the score counts dark clothing and the new layout has more letterbox, so that isn't a clean comparison |
| Clicks block during replay | About 180 ms at four feeds, 55 ms at one, measured before the replay fix in 3.1. Each seek renders every feed on the UI thread. Likely much better now; re-measure |
| Segment boundary hitch in replay | Opening the next segment's file costs ~85 ms and happens inside the tick every 4 s per feed. Prefetching it in the decoder is not done |
| Repeated / skipped frames when stepping across a segment seam | Not NDI-specific. Segment times disagree with the files and a hole sits between segments. Causes, measurements and the 6-8 feed / 60 fps outlook are in [`REPLAY_SEAM_GLITCH.md`](REPLAY_SEAM_GLITCH.md) |
| Stale "Unable to connect to source." | Set once in `PlaybackController.initialize` and never cleared; shows on any tile that has no replay frame. Clear it when a feed connects |
| False error at startup | `recording_branch_saturated` (ERROR) can fire while feeds connect, before any recording. The queue drains in about 3 s and nothing is lost. May no longer happen now the record valve is closed at startup |
| False disk-budget error at startup (**open**, seen 2026-12-10) | `disk_budget_over` (ERROR) estimated 213.6 MB/s for six 1080p60 cameras against a 200 MB/s budget; session 077 wrote about 75 MB/s. The estimate takes MJPEG as a tenth of raw RGB (`disk_budget.py`); these cameras' footage comes out at about a twentieth to a thirtieth |
| Network pings can go to a stale address (**open**, seen 2026-12-10) | `network_diagnostics` pings each camera by name, which Windows resolves when the ping starts. In session 078, 55066's name still resolved to its old Wi-Fi address (192.168.0.70) after its Wi-Fi was turned off, so all 173 pings were lost while its video was fine. In 077, 55011 and 55066 were pinged at their Wi-Fi addresses. Pinging the address the video comes from would avoid it (not checked whether the NDI receiver exposes it) |
| `audio_missing` warning timing | The check now runs from the ingest probe, since the record branch's probe no longer sees buffers before Start |
| Pre-existing test failures | `test_returns_only_dirty_sessions`, `test_disk_log_emits_after_set_path`, and on Python 3.12 `test_sampler_totals_reach_snapshot`. The first two fail on the original code too. (`test_long_form_export` `MainCliEncodingTests` used to be listed here; those tests were rewritten for the `mp4_encode` engine and pass.) |
| Intermittent test-process crash | The whole test process sometimes died with Windows `0xc0000374` (heap corruption), printing no summary and exiting 127 under Git Bash. One cause was the real `qsvjpegenc` tests in `tests/test_native_yuv.py`: it is the bug in section 6, and they now run only with `R3_TEST_QSV=1`. `python -X faulthandler -m unittest ...` shows the stack of any other crash |

### 3.1 Choppy 1x replay

Replay runs on the Qt thread, not the GPU path live uses. A 40 ms timer (25 ticks/s,
against 60 fps footage) drove a decode and a Qt draw of every feed. Measured on a
real 720p60 MJPEG segment, idle machine, offscreen Qt:

| Step | Before | After |
|---|---|---|
| Decode, `set(POS_MSEC)` + `read()` every tick | ~49 ms/feed | ~9 ms at 25 Hz, ~4.4 ms at 60 Hz |
| Display (`cvtColor`, `QImage.copy`, full-size `QPixmap`, Qt smooth-scale) | 6-10 ms/feed | cv2 resize first, then tile-sized work |
| Whole tick, two feeds | ~118 ms (about 8 replay frames/s) | ~17-26 ms |

Why the seek was so slow: OpenCV's FFmpeg backend steps back about 16 frames and
decodes forward to the target, so one seek costs ~11 decodes (4.5 ms each). Fix on
the branch: read or skip forward sequentially and seek only for a real jump;
decode feeds in parallel; pace the timer from the measured tick cost in whole
60 fps frame steps. Two feeds now replay at about 30 frames/s, one feed can run at
60. Not done: moving decode and drawing off the Qt thread, which is what 60 fps
with several feeds would need. `IMPLEMENTATION.md` §6.6.

---

## 4. Zoom, pan and the seek bar: what wasn't exercised

Tested with real mouse input on the real pipeline (59 of 59). `IMPLEMENTATION.md`
§11.5.3 and §11.6 have the design. Not exercised for real:

- Zoom surviving an actual reconnect. Only unit-tested
  (`test_rebuilt_sink_gets_the_view_back`).
- The seek bar at the very end of a just-finished play, where the last segment
  hasn't finalized and the handle should snap back.
- The largest zoom surface, about 9288x5224 (4x of a maximized single tile), ran
  only in a bare test. The full app reached 4636x2552. VRAM use wasn't measured,
  and a weaker production GPU could behave differently.
- The real camera, zoomed, during a feed freeze.
- The replay display change (3.1) was checked against the zoom/pan unit tests and
  pixel assertions, not with the real mouse.
- Touch pinch and pan, and 8x zoom (`feature/touch-zoom-pan`). Real Win32
  touch was injected (`InjectTouchInput`) into the real referee window, with
  synthetic feeds and with a live NDI test pattern on the real native d3d11
  sink: 8.00x by pinch on a maximized single tile, the sink cropped to half
  the frame, panning, and back to 1x (15 of 15 checks). A bare tile over a
  native child surface was also touch-tested. A forced-crop A/B against the
  uncropped picture matched on 100% of sampled pixels. Not done: a physical
  touchscreen, the real camera (the test pattern delivers about 1 fps), and
  a screen big enough to need the quarter-frame crop for real (that level
  was only exercised with a lowered surface budget).
- The crop path never asks for a surface bigger than the 9288x5224 above, so
  8x does not add VRAM use. That surface's VRAM use is still unmeasured in the
  full app. Crop changes (a level switch, or a pan past the crop) can show one
  transitional frame, because the crop and rectangle are two separate
  property sets; not seen in testing.

---

## 5. Testing against the real app

Scripts are in [`ndi_test_harness/`](ndi_test_harness/); its README has the commands.

Traps that cost real time:

- **`cycle.py` cannot reproduce bug 1.** It repeats Begin/End Game in one session,
  so only its first cycle is a game 1; the rest take the benign game-2+ path
  (0 of 28 stalls). Use `launch_once.py`, one fresh launch per game 1.
- **Wipe the harness data folder between launches.** A launch that ends without
  closing the session leaves it dirty, and the next launch stops on the
  resume/discard dialog and waits for a human. A driver that ignores this keeps
  opening windows.
- **Stopping a background task does not stop a loop it started.** Check with a
  process listing (`launch_once`, `run_launches`, `main.py`) before assuming the
  desktop is quiet.
- **Don't run two NDI pipelines on the same cameras at once** (the real app plus a
  headless test): it taints both. Rates shift and so does CPU.
- **A headless repro must use an async preview sink.** `fakesink async=False` hides
  the closed-valve preroll stall of 1.2; the real `d3d11videosink` is async.
- **Native stacks find what logs can't.** `stack.py` on the running app, while the
  feed is frozen, identified bug 1 in one run after many log-only attempts.
  Symbols are only the exported ones, so names inside GStreamer plugins are
  approximate: read the thread shapes, not the function names.
- **Never `QTest.qWait` when driving the real app.** It holds the GIL for the whole
  wait (one background-thread tick per second, against about 660 with a
  `QEventLoop`). That stalls every Python pad probe, which fakes NDI connection
  failures, near-zero `source_fps` and a jammed record queue. One run showed 96
  false failures this way.
- **`QWidget.grab()` can't see NDI video.** It's a native child window. Read the
  screen instead: GDI `BitBlt` of the desktop DC includes the d3d11 surfaces.
- **QTest input skips native window routing.** Whether input reaches Qt over a sink
  can only be shown with real Win32 input, which moves the real pointer.
- **Don't chain `QApplication.activeModalWidget().button(...)`.** The temporary
  wrapper dies and raises "already deleted", leaving a real dialog on screen. Hold
  the modal in a local.
- **`d3d11videosink` reset:** `set_render_rectangle(-1, -1, -1, -1)` blanks the
  picture. See `IMPLEMENTATION.md` §11.5.3.
- **For "did I cause this?", run the original code.** `git archive <commit> app
  main.py tests | tar -x -C <dir>`, then point `R3_REPO` at it. Check the commit
  first: `HEAD` moves.

---

## 6. Crash at startup, heap corruption (**fixed 2026-12-03**)

### What happened

Some launches died with Windows `0xc0000374` (heap corruption, `ntdll.dll`) just
after the first camera's video sinks were created. Relaunching usually worked.

### Cause

Loading GStreamer's Intel `qsv` plugin, which happens when the first
`qsvjpegenc` element is created. It is not this app's code: two lines reproduce
it, with no cameras, NDI or Qt.

```bash
python -c "import gi; gi.require_version('Gst', '1.0'); from gi.repository import Gst; Gst.init(None); Gst.ElementFactory.make('qsvjpegenc')"
```

Run it 20 times; on the dev PC between a fifth and a half of the runs died. The
native stack goes from the plugin's registration through Intel's media runtime
(`libmfx64-gen.dll`) and `d3d11.dll` into Intel's DXVA driver
(`igd11dxva64.dll`, `igddxvacommon64.dll`), which frees a block that has been
written past its end. Seen with Intel graphics driver 32.0.101.8132, Windows 11
build 26300, GStreamer 1.28.9, Core Ultra 7 265. Creating a Direct3D 11 device,
Qt, NDI or the video sinks first did not prevent it.

The stacks came from a small debugger run with the Windows debug heap, which
reports the damaged block (`Heap block ... modified ... past requested size`)
even on runs that would otherwise survive it.

### Fix

The app no longer loads the plugin unless asked. `[media]
hardware_acceleration = "auto"` (the default) records with software `jpegenc`;
`"intel"` still selects `qsvjpegenc` (`app/media/encoder_factory.py`).

| Real app startups under the debug heap | Heap faults |
|---|---|
| With `qsvjpegenc` | 8 of 14 |
| With `jpegenc` | 0 of 24 |

After the change, 80 further startups without a debugger had no crash.

The cost is CPU, about one more core: recording six 1080p30 feeds took 2.9 cores
against 2.0 with `qsvjpegenc` (Core Ultra 7 265), with no frames lost and replay
running.

**Before setting `"intel"`** on a PC, or after a graphics driver update, run the
command above at least 20 times. Any crash means leave it on `"auto"`. MP4
post-processing also uses Quick Sync, but in separate `ffmpeg` processes, so it
cannot take the app down.

### 6.1 A second, rare crash is still open

The same `0xc0000374`, once, about 5 s after launch while the camera streams were
connecting, in a run with `jpegenc` and `CUDA_VISIBLE_DEVICES=-1`. Quick Sync was
not loaded: the Windows crash report lists neither `libgstqsv.dll` nor
`libmfx64-gen.dll`. That setting makes NDI decode through Media Foundation and
Intel's DXVA driver (`msmpeg2vdec.dll`, `igd11dxva64.dll` were loaded), the same
driver family as above, but the cause is **not established**. Seen once in about
140 launches with the setting; none in about 100 without it. 70 launches under
the debugger did not catch it. A native dump needs Windows Error Reporting
`LocalDumps` (admin) set for `python3.14.exe`.

**That setting is now the default** (section 8), so any launch is exposed.
Relaunching works. If it turns out to be frequent, `[media] ndi_cuda_decode =
true` goes back to the CUDA path, at the cost of six-camera 1080p.

---

## 7. Closed, not bugs

Closed on 2026-12-03 at the owner's decision. Recorded so they are not reopened
from older notes.

- `POVZoom-55014` sometimes delivering no video on connect (`ndisrcdemux`:
  `Could not demultiplex stream`).
- Feeds stalling mid-game in the sessions recorded 2026-11-26 to 2026-11-30.

---

## 8. Six 1080p cameras: slow, then freezing (**fixed 2026-12-03**)

### What happened

Six NDI HX cameras at 1080p30 ran at about 26 fps each even before recording.
Once recording, feeds froze and were rebuilt over and over. Six at 720p were
fine. The network, CPU and disk were not the limit.

### Two causes

- **A decode ceiling.** With an NVIDIA card the NDI library (6.4.0.2) decodes
  through CUDA, and on the dev PC (RTX A1000) tops out near **157 frames/s of
  1080p per process**. Receiving only, with no app: four or five cameras held
  30 fps, six ran at 23-28, and the same six split between two processes all
  held 30.
- **A deadlock** that the lateness then triggered: the 1 s audio record queue
  filled and blocked the thread that delivers both audio and video
  (`GSTREAMER_INVARIANTS.md` section 14). Same family as bug 1.

### Fix

- `[media] ndi_cuda_decode = false`, the default, hides CUDA from the app's
  process so the NDI library uses the Windows decoder (Media Foundation / DXVA).
  `ffmpeg` still gets CUDA for NVENC. `IMPLEMENTATION.md` section 5.1.
- The audio record queue holds 10 s.

### Measured (six 1080p30 cameras)

| Run | Received | Feed losses | Quarantined segments |
|---|---|---|---|
| Before, 90 s recording | 105 of 180 fps | 18 | 21 |
| Both fixes, 5.5 min recording with three replays | 180 fps | 0 | 0 |
| Queue fix only (`ndi_cuda_decode = true`), 150 s | about 152 fps | 0 | 0 |

Under the overload of the last row the files are padded to 30 fps with duplicate
frames, so both parts matter. Post-process & Exit, run from the app with CUDA
hidden, encoded all six cameras with `qsv+nvenc`.

Not tested: a PC whose only GPU is NVIDIA, and games longer than a few minutes.

---

## 9. A few dropped and repeated frames every second at 60 fps (**fixed 2026-12-10, confirmed on six cameras**)

### What happened

Recordings of 60 fps cameras held 2-7% repeated frames, even with nothing else
wrong, and as many real frames were missing: `videorate` was dropping some
frames and repeating others to fill the gaps.

### Cause

Six cameras probed together for 90 s (1080p60):

- Every camera's NDI **timestamp** moves in steps of about 10 ms. `ndisrc`'s
  `receive-time-vs-timestamp` frame times keep that spacing (mostly 11 or 21 ms
  instead of 16.7).
- The NDI **timecode** is evenly spaced on the five POVZoom 4K cameras. Three
  send time of day, two count from camera start-up.
- The 47800 camera (a cheaper, different model) has a timecode that runs at a
  tenth of real speed.
- Frames also arrive in pairs about every 33 ms. That is not the cause: the
  frame times come from the timestamp, not from arrival.

Another `timestamp-mode` is not the answer: `timestamp` gave every frame a time
of 0.

### First fix: spacing by the timecode (2026-12-04, replaced)

Each frame took its time from the camera's NDI timecode. Live it only halved
the repeats: 2.2-3.2% in sessions 066, 072 and 075, against 5.0-5.9% in
sessions 059 and 060. On the POVZoom cameras one frame in about 117 carries a
timecode 9-17 ms late (steps of 16.7, then 25-33, then 0.1-8 ms). That switched
the spacing off every 1-2 s, and it took a second to come back.

### Fix: a frame clock (2026-12-10)

`FrameClock` in `app/media/frame_spacing.py` (`IMPLEMENTATION.md` section 5.1):

- Each frame takes the next slot of a clock that follows the receiver's times
  slowly, so video stays with its audio and the other cameras.
- Each time is put on a slot of the output rate, so `videorate` passes the
  frames one for one.
- Where the camera skipped frames, the clock skips slots, so the recording
  repeats a frame right there. The timecode only says where those gaps are.
- One odd frame changes nothing.

Off switch: `[media] ndi_frame_spacing = false`. The first version's
`ndi_timecode_spacing` is now refused, with a message naming the new key.

The telemetry line gains `spaced_pct`, `spacer_stops` and `spacer_slips` per
second. `[media] ndi_timing_capture_seconds` writes each frame's arrival,
receiver time, timecode and new time to `<base_data_dir>/logs/ndi_timing/`. The
design was built from those captures.

### What the cameras do

Captured from three POVZoom cameras (55011, 55013, 55066) at 1080p60,
2026-12-09/10, four minutes each, with the cameras on Wi-Fi (see "Wi-Fi
against cables" below):

- Receiver times move in 10 ms steps, scatter about 5 ms around their trend,
  and wander up to about 25 ms over 20 s. Once, on 55013, they all moved 14 ms
  at once.
- The cameras really do skip frames, 12-23 in four minutes each by their own
  timecode, sometimes many at once: 42 frames (0.7 s) on 55011, 20 on 55066.
  The receiver times then carry on exactly where the clock said. On the PC's
  clock they send 59.91-59.94 fps on average: 60 fps less the skipped frames,
  not a 59.94 fps camera (see "60 fps, not 59.94" below).
- So on Wi-Fi a 60 fps recording of them needs 0.09-0.17% repeated frames.
  That was the floor there; it was 0.39% and 0.23% in a run with those two
  long gaps.
- Frames arrive in bursts, with 80-190 ms gaps about once a second; the
  receiver times do not follow those.
- With cables (session 077 below) they skip far less: they send 59.99-60.00
  fps, and a recording needs 0.01-0.05% repeats. 55013 was the exception in
  sessions 077 and 078, at 59.93 fps either way (about one frame skipped every
  15 s by its own timecode); in session 089 it sent 59.995 fps with no skips.

### Measured

Repeats were counted from the recorded MJPEG segments (consecutive packets with
equal CRCs), in 240 s recordings of the three cameras above, which filmed a
screen showing a 1/60 s timer.

| | Repeated frames | Repeats the cameras' own skips need |
|---|---|---|
| No spacing (sessions 059, 060) | 5.0-5.9% | |
| Timecode spacing (session 072) | 2.2-2.7% | |
| Frame clock (final run, 2026-12-10) | 0.11%, 0.16%, 0.15% | 0.09%, 0.17%, 0.13% |

In that final run no camera's clock let go, every second was 100% spaced,
`videorate` dropped 2 frames per camera in four minutes, and 50 of the 51 gaps
the cameras left (by their timecode) got their repeat right at the gap.

The same captured times, run through the real `videorate`: 3.0-4.5 drops a
second with the receiver's times, 0-3 in four minutes with the frame clock.

On the filmed timer, where the camera skipped a frame the recording reads, for
example, 41, 42, 42, 44 or 01, 03, 03, 04: the gap and the held frame sit side
by side. Before `FrameClock` placed the repeat from the timecode, the same gap
showed as a jump, then a separate repeat about 20 frames later.

Video stays within about 15 ms of the receiver's times (1 s averages).

### Session 076 (2026-12-10)

The same three cameras at 1080p60, on Wi-Fi, with the PC on wired Ethernet
(1 Gbps), recorded for 6 min 5 s. Repeats counted the same way:

| | 55011 | 55013 | 55066 |
|---|---|---|---|
| Frames recorded | 21,921 | 21,886 | 21,904 |
| Slots with no frame | 0 | 0 | 0 |
| Repeated frames | 29 (0.13%) | 25 (0.11%) | 28 (0.13%) |
| Repeats in the same second as a skipped slot | 25 | 21 | 25 |
| Frames `videorate` dropped | 3 | 1 | 1 |

- Every repeat is a single frame. The cameras sent about 59.93 fps on the PC's
  clock, so the repeats sit at the floor measured above.
- No clock let go, and every second was 100% spaced.
- Each drop has a repeat 3-9 s away with no skipped slot near it (on 55011:
  08:16:21 then 08:16:24, 08:17:09 then 08:17:12, 08:17:55 then 08:17:59), so
  the picture runs one frame off for a few seconds. Probably the clock drifting
  across a slot boundary of the output rate (`_on_grid`). Unverified: no timing
  capture ran. That is no more than the final run's 2 per camera in four
  minutes. 6 other repeats have neither a skipped slot nor a drop near them.
- The Wi-Fi was better than in the final run (camera pings 6 ms against
  13-16 ms, and fewer lost), with the same result. Frames arrived in bursts
  with gaps up to 169 ms, and the recording queue never held more than 2
  frames. The PC logged no discards or errors. 7 pings to the cameras were
  lost, never two in a row, with no effect on the video.

### Session 077: six cameras with cables (2026-12-10)

All six cameras at 1080p60, each on a cable to the switch that the PC is also
cabled to (55011, 55013 and 55066 also still had Wi-Fi on), recorded for 9 min (09:16:22-09:25:20), with
`ndi_timing_capture_seconds = 900`. Every slot of every camera holds a frame,
and no segment has a timestamp gap. From 09:21:58 to 09:24:40 three cameras
fell seconds behind live (section 10). The table covers the 5.5 minutes before
that:

| | 55011 | 55013 | 55014 | 55037 | 55066 | 47800 |
|---|---|---|---|---|---|---|
| Frames sent a second, on the PC's clock | 59.993 | 59.929 | 60.000 | 59.995 | 60.002 | 59.994 |
| Repeated frames | 0.025% | 0.12% | 0.036% | 0.020% | 0.020% | 0.025% |
| Frames `videorate` dropped | 3 | 1 | 4 | 3 | 2 | 3 |

Repeats were counted in the recorded segments, as above; frame rates come from
the timing captures (300 s).

- No clock let go, and every second was 100% spaced.
- With cables, five of the six cameras skip almost no frames: one repeat every
  45-85 s, against one every 12-15 s with the same cameras on Wi-Fi (session
  076). Wi-Fi caused most of the floor measured above.
- The 47800, whose timecode runs at a tenth of real speed, was spaced from the
  receiver's times alone, with the same result as the others.
- 55013 still needs about 0.12% repeats, as on Wi-Fi. Its timecode, over
  290 s, has 189 steps of two frames; 170 of them are followed by a step of
  zero (one late timecode, not a skip), which leaves about 19 frames really
  skipped, one every 15 s. It is the same with its Wi-Fi off (session 078).
- With Wi-Fi still on, 55013 pinged like Wi-Fi (about 5 ms, 4 lost), so its
  video may have used it. 55011 and 55066 were pinged at the addresses they
  used on Wi-Fi in session 076 and answered in about 60 ms, typical of an idle
  Wi-Fi radio. Session 078, with their Wi-Fi off, gave the same repeats, so it
  made no difference here.
- 1-4 drops per camera in 5.5 minutes, as before. The timing captures from
  this run hold the data to explain them; not analyzed yet.

### Session 078: camera Wi-Fi off (2026-12-10)

The same six cameras at 1080p60, with Wi-Fi turned off in 55011, 55013 and
55066, recorded for 6 min (10:08:32-10:14:39). Every camera that answered
pings did so in 0.5 ms. Every slot holds a frame, and no segment has a
timestamp gap. Three feeds fell behind live twice from 10:11:28 (section 10);
the 178 s before that:

| | 55011 | 55013 | 55014 | 55037 | 55066 | 47800 |
|---|---|---|---|---|---|---|
| Repeated frames | 0.028% | 0.14% | 0.056% | 0.26% | 0.037% | 0.047% |

- 55013 on a cable still repeats 0.14%. It sends 59.937 fps: by its own
  timecode it really skips about one frame every 16 s (11 in 180 s), and about
  100 of its timecodes come late. The skips are the camera's own.
- 55037's 0.26% comes from its clock letting go once, at 10:09:22.
- The rest repeat 0.03-0.06%, as in session 077.

### Session 089 (2026-12-10)

The same six cameras on cables, recorded for 21.7 min (12:39:03-13:00:46),
with the app set to the A1000 for its drawing (section 10). Every slot holds a
frame, and no segment has a timestamp gap. Outside a 2-minute episode in which
four feeds fell behind live (section 10):

| | 55011 | 55013 | 55014 | 55037 | 55066 | 47800 |
|---|---|---|---|---|---|---|
| Repeated frames | 0.013% | 0.011% | 0.010% | 0.011% | 0.042% | 0.052% |

55013 sent 59.995 fps, with no skipped frames and no late timecodes in 450 s
of capture, unlike sessions 077 and 078. What changed is not known.

### 60 fps, not 59.94: keep `target_fps = 60`

The cameras average about 59.93 fps on the PC's clock (session 076: 59.929,
59.934, 59.926, counted as frames recorded, less repeats, plus drops). That is
60 fps less the frames they skip. They are not 59.94 fps (60000/1001) cameras,
the usual "60 fps" mismatch (`REPLAY_SEAM_GLITCH.md` section 8.2, item 2).

`target_fps` only sets the rate the app writes: `videorate`'s caps and the
clock's slots (`_output_fps` in `ndi_receiver.py`). NDI cannot ask a camera for
a rate, so the camera sends the same frames at any setting. The setting decides
how many slots each second has to fill, and so how many repeats there are.

At a 60 fps output, a 59.94 camera needs a repeat every 16.7 s without fail. In
session 076 each camera went much longer with no repeat and no drop:

| | 55011 | 55013 | 55066 |
|---|---|---|---|
| Longest stretch with no repeat and no drop | 57 s | 43 s | 49 s |
| Repeats a 59.94 camera would need in it | 3.4 | 2.6 | 2.9 |

- The clock can take up at most a frame or two of drift: 0.75 of a slot on the
  output grid, and video stays within about 15 ms of the receiver's times. So
  in those stretches the cameras sent 60 frames a second.
- The repeats come 1.5-57 s apart, not evenly, and 71 of 82 land where the
  timecode shows a missing frame. The final run saw 42 frames skipped at once,
  which a rate mismatch cannot do.
- With cables (session 077), five cameras sent 59.99-60.00 fps. 55013 sent
  59.93 fps, from frames its own timecode shows skipped, not from a 59.94
  clock.

So keep `target_fps = 60`. At 59.94, `videorate` would drop a real frame about
every 16.7 s while a camera sends 60, and its skips would still need their
repeats. At any fixed output rate, the repeats cannot go below the camera's own
skips.

### Wi-Fi against cables

Until session 077, every live run of the frame clock had the cameras on Wi-Fi
and the PC on wired Ethernet: session 076 by the operator's account, the final
run by its pings. Pings to the cameras, and the longest gap between frames each
second (median per run):

| | Camera pings (median) | Pings lost | Longest gap between frames each second |
|---|---|---|---|
| Dec 4-5 (sessions 059-066) | 0.5 ms | 5 of about 8,000 | 56 ms |
| Final run (2026-12-09/10), Wi-Fi | 13-16 ms | 12-17 of about 378 a run | 87-93 ms |
| Session 076, Wi-Fi | 6.3 ms | 6 of about 675 | 72 ms |
| Session 077, cabled cameras (55014, 55037, 47800) | 0.5 ms | 0 of about 780 | 52-60 ms |

With cables the repeats fell from 0.11-0.13% to 0.02-0.04% (session 077). So
Wi-Fi caused most of the skipped frames, and most of the floor measured on
Wi-Fi.

### Not yet checked

- A full game, and unplugging and reconnecting a camera mid-game (each
  pipeline build gets a fresh clock: 5 s of the receiver's own times).
- Audio against picture, by ear and eye.
- What causes the few drops, each paired with a repeat a few seconds away. The
  timing captures from sessions 077 and 078 (`<base_data_dir>/logs/ndi_timing/`,
  2026-12-10 09:16 and 10:08) hold the data.
- An A/B in one sitting with `ndi_frame_spacing = false`. The "before" numbers
  are from earlier sessions and from the captured times above.

---

## 10. A group of feeds falls behind live together (**open**, found 2026-12-10)

### What happens

With six cameras at 1080p60, a group of feeds (three, or four in session 089)
falls behind live together, their delays matching to within tens of
milliseconds, then catches up by delivering 65-75 frames a second. The other
feeds stay within about 50 ms. In the live tiles the group is visibly out of
step with the rest; in the recording it repeats and drops frames and runs
behind the other cameras.

| Session | Feeds behind | How far | Recording of those feeds | While |
|---|---|---|---|---|
| 060 (2026-12-04) | 1, 3, 5 | Down to about 35 fps | | Worst during an 88 s Snipping Tool screen recording |
| 077 (09:21:58-09:24:40) | 1, 3, 5 | 2-3 s, 5 s at worst | 5.4-6.4% repeats, freezes up to 31 frames, 245-458 drops; about 2 s (up to 2.9 s) behind the other cameras | Replay use in a challenge review |
| 078 (10:11:28-10:12:31) | 4, 5, 6 | 0.2-0.3 s | | Each replay play |
| 078 (10:13:30-10:14:40) | 4, 5, 6 | Up to about 1 s | About 1% repeats, freezes up to 3 frames; up to 0.6 s behind the other cameras | No replay; Task Manager open around then |
| 084 (12:01:00-12:02:40) | 2, 4, 6 | Up to 4.5 s | Up to 4 s behind the other cameras | Not known |
| 088 (12:21:50-12:22:50) | 1, 5, 6, then 2, 3, 4 | Up to 0.5 s, then 0.36 s | | Replay plays in a challenge |
| 089 (12:46:45-12:48:40) | 1, 2, 3, 5 | Up to 6.0 s | 6.4-7.5% repeats, freezes up to 32 frames, 101-147 drops; up to 5.4 s behind the other cameras | Replay plays; the app's own drawing load jumped (below) |
| 093 (14:28:30-14:28:55) | 2, 5, 6 | Up to 1.2 s | | Referee window maximized, a tile zoomed and panned, replay playing (below) |
| 093 (14:31:50-14:32:20) | all six | 0.12-0.2 s | | The same, repeated; replay itself down to 4-7 frames a second |

In 078 the operator saw the live tiles go out of sync with Task Manager open
(the operator called it Process Explorer at the time), and come back into sync
once it was closed. Task Manager showed the
Intel GPU at 97%, the NVIDIA A1000 at 34% and the CPU at 35%. Each feed's frame
clock lets go many times in an episode (15-16 in 077, 9-11 in 089): it is built
for even frame times, and these are not.

### Which feeds: the streams one GPU decodes

| Session | Order the feeds' video started | Feeds behind |
|---|---|---|
| 060 | 6, 1, 2, 3, 4, 5 | 1, 3, 5 |
| 077 | 4, 5, 2, 1, 6, 3 | 1, 3, 5 |
| 078 | 3, 4, 2, 5, 1, 6 | 4, 5, 6 |
| 084 | 1, 5, 3, 6, 2, 4 | 2, 4, 6 |
| 088 | 5, 1, 6, 2, 3, 4 | 1, 5, 6, then 2, 3, 4 |
| 089 | 6, 5, 3, 2, 1, 4 | 1, 2, 3, 5 |
| 093 | 6, 5, 2, 1, 3, 4 | 2, 5, 6 |

The order is that of the `NDI demux pad-added ... pad='video'` lines in
`app.log`. Which cameras fall behind changes from run to run (55037 and 47800
were fine in 077 and behind in 078), so it is not the cameras or their
settings. In 060, 077 and 078 the group was the 2nd, 4th and 6th to start, but
084 and 089 break that, so the start order does not predict it. What fits every
run is that the group is the streams decoded on one GPU (next section): three
and three in most runs, and in 089, by the GPU loads, four on the A1000 and two
on the Intel GPU, with the four falling behind.

### GPU readings (sessions 088 and 089)

Windows' `GPU Engine` performance counters give each process's use of each
engine of each GPU, every second. They were logged during sessions 088, 089
and 091 with `tools/gpu_engine_log.ps1` (README, "GPU engine log"), which
reads `\GPU Engine(*)\Utilization Percentage` and names each GPU as Windows
reports it.

- The app decodes video on both GPUs: python uses both video-decode engines of
  the Intel GPU and both of the A1000. The NDI library splits the streams.
- From the loads, a 1080p60 stream costs about 12.5% of an Intel decode engine
  and about 9% of an A1000 one. That fits three and three in 088 (Intel 24% +
  13%, A1000 14% + 13%) and two and four in 089 (Intel 13% + 13%, A1000 18% +
  18%).
- On this PC both monitors are on the Intel GPU (motherboard outputs); the
  A1000 drives no display. Windows draws the desktop on the Intel GPU (30-35%
  of its drawing engine with the app running).

Setting `python.exe` and `python3.14.exe` (`C:\msys64\ucrt64\bin`) to "High
performance" in Windows Settings > System > Display > Graphics, on
2026-12-10, moved the app's drawing to the A1000 (36-40% of its drawing
engine, plus 6% of a copy engine for the cross-GPU copies; the app's share of
the Intel drawing engine fell to 12-13%). It did not move the decoding, and it
did not stop the lag (sessions 088 and 089).

### What sets it off: a large referee window with a zoomed tile (session 093)

Session 093 (2026-12-10, setting above in place, three and three split)
tried one thing at a time during a replay, then together. The figure is the
app's own share of the Intel drawing engine (the engine as a whole in
brackets); the feeds' delays are against live.

| What was on screen (session 093) | App's share of the Intel drawing engine | Feeds |
|---|---|---|
| Normal window, live only | 17-19% (43-58%) | 20-50 ms |
| Normal window, replay at 1x (14:22:30-14:22:55) | 19-22% (61-66%) | about 60 ms |
| A tile zoomed and panned, replay at 1x (14:23:15-14:23:40) | 34-39% (69-74%) | about 60 ms |
| Slow motion, 1/6x (14:24:35-14:25:10) | 18-20% | 40-67 ms |
| Stepping frame by frame, paused (14:25:35-14:26:05) | 18-19% | within 70 ms |
| Referee window enlarged, live only (14:26:10-14:27:10) | 30-31% (50-57%) | within 80 ms |
| Enlarged, replay at 1x (14:27:15-14:27:40) | 34-37% (69-77%) | 63-96 ms |
| Maximized, replay at 1x (14:28:00-14:28:20) | 39-41% (71-80%) | 70-125 ms |
| **Maximized, a tile zoomed and panned, replay at 1x (14:28:30-14:28:50)** | **74-78% (91-97%)**; A1000 71-82% | **2, 5 and 6 up to 1.2 s behind**; the others under 0.35 s |
| **The same, repeated (14:31:50-14:32:15)** | **70-72% (94-99%)**; A1000 73-77% | all six 0.12-0.2 s behind |
| Maximized on the other monitor, zoomed, replay (14:32:35-14:32:56) | 53-56% (89-92%) | 100-147 ms |
| The same, live only (14:33:00-14:33:35) | 48-49% (64-80%) | 83-139 ms |

- The app's drawing cost grows with the referee window's size and with zoom,
  and is lower when fewer frames are shown (slow motion, stepping). Both
  monitors are 1920x1080 at 60 Hz, so moving the window between them changes
  nothing by itself.
- With both a maximized window and a zoomed tile, both GPUs' drawing engines
  fill up during a replay, and the replay itself drops to 3-7 frames a second
  per camera (replay decoding 42-57 ms a frame, against 22-28 ms).
- How far the live feeds fall behind varies: 1.2 s for a group the first time,
  0.2 s for all six the second. They catch up within about 5 s of the load
  dropping.

### Session 089 (before 093): what did not set it off

| Test (session 089, setting above in place) | Result |
|---|---|
| Replay alone (12:40:24-12:40:49, 12:46:04-12:46:40) | Nothing |
| Task Manager alone, live view (12:42-12:44) | Nothing |
| A window over the tiles, live view (12:54) | Nothing |
| A window over the replay tiles, with a replay playing (12:56:36-12:57:02) | Nothing |
| Task Manager in replay mode, with a replay playing (12:58-13:00) | Nothing |
| Session 091 (three and three split): Task Manager covering both screens, a challenge open, then a replay for 2.5 min with Task Manager's Performance tab on the GPU page (13:29:30-13:33:56) | Nothing |
| 12:46:45-12:49:10, Task Manager open (which tab is not known) | Below |

At 12:46:45 the app's own share of the Intel drawing engine went from 13% to
44-73% (the engine as a whole to 86-99%), and the A1000's drawing engine from
about 40-50% to 68-83%. The four feeds on the A1000 then fell behind while
replay played, to 6 s at 12:48:35. They caught up within 4 s of the replay
stopping (12:48:36), although the load stayed high, and the load dropped back
to normal the moment Task Manager closed (about 12:49:10), not when the
challenge closed (12:49:39). So the lag needed both the extra load and a replay
playing.

Task Manager did not cause the load at 12:42 or 12:58, nor in session 091
with it covering both screens and showing its GPU graphs through a 2.5-minute
replay. The jump at 12:46:45 matches session 093's maximized window with a
zoomed tile (the same app share and engine totals), and the operator confirmed
zooming and resizing the referee window during that challenge. Task Manager
closing at 12:49:10 was a coincidence of timing.

### Cause

The NDI library decodes with the Windows video decoder (`[media]
ndi_cuda_decode = false`) and splits the streams between the PC's two GPUs.
When one GPU is overloaded, the streams it decodes fall behind together; the
frames queue on the receiving side, which is why they arrive faster than real
time once it clears. The overload comes mostly from the app itself: its cost
of putting six live tiles (and the replay) on screen grows with the referee
window's size and with zoom (session 093). Which GPU gets overloaded depends on
where that drawing lands: in 060-084 the Intel GPU (which also drives the
display and, before the setting above, all the app's drawing); since the
setting, both, with the A1000 doing the app's drawing and the Intel GPU the
copies to the screen. Other programs on the Intel GPU (a screen recording in
060) add to it.

Where the cost comes from (from the code, not yet measured piece by piece):

- During replay each referee tile's live d3d11 surface keeps running, hidden
  behind the replay picture, at 60 fps (`VideoWidget.display_frame`: "leaves
  the d3d11 native surface running invisibly behind it"). Zooming a tile in
  replay also re-sizes that hidden surface (`_set_view` calls
  `_push_native_render_rect` whatever is on show), so the GPUs draw a large
  zoomed live picture nobody sees, while the replay itself is drawn on the CPU
  path (`visible_source_rect`, which already crops to the visible part).
- A zoomed live tile draws the whole zoomed picture, not just the part shown.
  `app/ui/feed_view.py` gives the d3d11 sink a render rectangle as big as the
  zoomed picture, which the tile's window then clips, so the sink's swapchain
  grows with the square of the zoom: a 640x360 tile at 4x is drawn at
  2560x1440, at 8x at 5120x2880 (seven times a 1920x1080 screen), 60 times a
  second. It crops the frame before the sink (`native_view`, crop levels 1/2
  and 1/4) only when that rectangle would pass `MAX_SURFACE_PIXELS`
  (9288x5224), because level 1 (no crop) is tried first.
- Bigger tiles (a larger or maximized referee window) mean bigger swapchains
  for all six live tiles, even unzoomed.
- With the app drawing on the A1000 and the monitors on the Intel GPU, each
  presented frame is also copied to the Intel GPU, so both GPUs carry it.

From the timing captures (delay = arrival at the app less the camera's
timecode, against the same camera's first minute) and the logs:

- The group's delays match to within tens of milliseconds in every 2 s,
  including small joint bumps before the main events.
- Not the network: pings to the cabled cameras stayed at 0.5 ms, and the
  network adapter logged no discards or errors.
- Not the disk: writes held at about 75 MB/s, and the recording queues stayed
  nearly empty.
- When it happens, replay's decoding (on the CPU, `cv2.imdecode`) slows too:
  from 20-30 ms to 33-62 ms a frame (077, 078, 088). In 089, without the
  extra load, it took 20-27 ms.

Decoding everything on the A1000 is not an option as things stand: the CUDA
path tops out at about 157 frames a second of 1080p (section 8), and six
cameras at 60 fps need 360.

### Next

- Stop drawing what is not on show: while a tile shows replay, do not push a
  zoomed render rectangle to its hidden live surface (send it when the tile
  returns to live), and consider pausing the hidden live surfaces altogether
  during replay. Mind the black-tiles-entering-replay issue (section 3) when
  changing what runs behind the replay.
- Make zoom cheap: crop the frame to the visible part before the sink at every
  zoom, so a zoomed tile's swapchain stays near the tile's size. The smallest
  change is for `native_view` to prefer the most-cropped level that still holds
  the view (1/2 from 2x, 1/4 from 4x) instead of level 1; that keeps the
  surface within 1-4 times the tile's area instead of up to 64 times. Then
  repeat session 093's maximized + zoom + replay test with the GPU engines
  logged.
- Take the display off the Intel GPU: plug the monitors into the A1000 (needs
  mini DisplayPort cables). Then decide whether to keep the "High performance"
  setting.
- Consider capping how far a feed may fall behind live (drop frames to catch
  up), so the referee's views stay in step even when a GPU is overloaded.
