# r3-app — Current Implementation Reference

This doc describes how the system **currently** works — the runtime
graph, the state machines, the threading model, the recording and
replay lifecycle, recovery semantics, and the load-bearing invariants
that aren't obvious from any single file.

**Companion docs:**

- [`r3_app_architecture.md`](r3_app_architecture.md) — target spec.
  This doc is the implementation; that doc is the goal. Cross-references
  use `§N.M` to point at sections of the target spec.
- [`GSTREAMER_INVARIANTS.md`](GSTREAMER_INVARIANTS.md) — GStreamer
  construction rules. Read before refactoring `pipeline_manager.py`.
- [`../ARCHITECTURE.md`](../ARCHITECTURE.md) — current code's object graph,
  written as a status snapshot. Substantial overlap with this doc;
  `ARCHITECTURE.md` is the older "design verdict" framing, this doc is
  the deep reference.

---

## Table of contents

1. [Application object graph](#1-application-object-graph)
2. [Per-feed seams (don't bypass)](#2-per-feed-seams-dont-bypass)
3. [State machines](#3-state-machines)
4. [Threading model](#4-threading-model)
5. [Recording lifecycle](#5-recording-lifecycle)
6. [Replay model](#6-replay-model)
7. [Recovery model](#7-recovery-model)
8. [Schema evolution](#8-schema-evolution)
9. [Storage layout](#9-storage-layout)
10. [Observability surfaces](#10-observability-surfaces)
11. [Operator UI invariants](#11-operator-ui-invariants)
12. [Layer map](#12-layer-map)

---

## 1. Application object graph

```
main.py
  └─ build_application
       ├─ AppSettings.load()                       # app/config/settings.py
       ├─ FileManager + MetadataDb + SessionManager  # app/storage/*
       ├─ build_default_application_coordinator    # app/core/application_coordinator.py
       │     ├─ FeedRegistry                       # one FeedDefinition per [[feeds]] row
       │     ├─ shared SegmentIndex (in-memory) + RecordingSegmentReplayStore
       │     ├─ SessionClock                       # one per app run, monotonic-anchored
       │     ├─ PlayManager                        # plays SQLite owner
       │     └─ for each enabled feed:
       │           Source (NDI / synthetic)
       │           PreviewOutput
       │           PipelineManager (owns the GStreamer graph + tee fan-out
       │                            + splitmuxsink-driven recording branch
       │                            that writes one MKV per segment +
       │                            inserts segment rows into MetadataDb +
       │                            SegmentIndex)
       │           FeedRuntime (bundles the above)
       │     └─ RecordingManager (just owns the global RecordingState machine)
       ├─ Two MultiFeedOutputRenderer instances (operator, program)
       ├─ Two PlaybackController instances built inside the coordinator
       │     (operator: full transport; program: live_only=True)
       └─ Two MainWindow instances (operator shows controls; program does not)
```

`ApplicationCoordinator` is the single owner of every long-lived runtime
object except the two `MainWindow`s (which `main.py` builds so the
coordinator stays UI-agnostic).

When started through `main()` (`build_application(prematch_setup=True)`),
two steps wrap the construction above: after the crash-recovery prompt the
**pre-match dialog** collects the match details and the camera layout
(skipped on Resume), and a **"Starting cameras…" window** is up while the
coordinator, the windows and the feeds are built and started. The camera
layout (`camera_layout.toml`) is layered over `[[feeds]]` inside
`FeedRegistry.build_default`, so it must be on `AppSettings.camera_layout`
before the coordinator is built. See [`PREMATCH.md`](PREMATCH.md).

### 1.1 Builder phase

`build_default_application_coordinator` runs **before** `initialize()`.
It builds the runtime graph but doesn't start any thread or open any
durable resource:

1. `FeedRegistry.build_default(settings)` — read `[[feeds]]` rows.
2. **Phase 7.A disk-budget assessment** — `assess_disk_budget(...)`
   runs and `_log_disk_budget_assessment` emits a single log line
   (`INFO`/`WARNING`/`ERROR` per verdict) **before any feed is
   constructed**, so the verdict appears at the top of the log file
   rather than buried under feed-startup noise. The corresponding
   **health event is deferred** to `initialize()` because the JSONL
   log isn't open yet.
3. Construct `RecordingManager`, `TelemetryHub`, `SegmentIndex`,
   `SessionClock`, `PlayManager`. Order matters here too:
   - `telemetry_hub.register_recording_state(...)` runs **before any
     feed registers a queue-depth sampler** so saturation-driven
     `RECORDING → RECORDING_ERROR` transitions have a target machine.
4. For each enabled feed: build source + `PipelineManager` +
   `FeedMetrics` + `FeedState` machine + `FeedRuntime`. Wire telemetry
   samplers, set metadata DB / segment index / session clock on each
   `PipelineManager`.

The coordinator instance is returned without anything started. The
two `PlaybackController`s are constructed in `__init__` (they need
the runtime list); their `initialize()` is deferred to step §1.2
below.

### 1.2 `initialize()` ordering

`ApplicationCoordinator.initialize(resume_session_id=None)` is
sequence-dependent. Reordering breaks specific things; the comments
below name what.

1. **Recovery scan happens before the coordinator is constructed.**
   `main._run_startup_recovery_flow` runs `mark_dirty_sessions` +
   `validate_session_segments` + `find_dirty_sessions` and shows the
   §11.4 dialog. By the time `initialize()` runs, every prior
   session's manifest is in `finalized` / `created` / `archived`
   state, and the operator's Resume choice (if any) is already
   threaded in via `resume_session_id`.
2. **Adopt-or-create the session.** Resume → `adopt_session(id)` (no
   directories created, no SQLite session row inserted, state machine
   loads at `DIRTY → CREATED`). Fresh → `start_new_session(label)`.
3. **`_populate_segment_index_from_resume(session_id)`** — only on
   the resume path. Without this, replay queries against the resumed
   session would only see segments produced *after* resume.
4. **`_setup_resume_continuation(session_paths)`** — only on the
   resume path. Detects the crashed game folder, computes earliest
   start + latest end across its segments, calls
   `session_clock.rebase(latest_end + 1ms)` so post-resume
   session-time values are strictly greater than pre-crash. Stashes
   `_ResumeContinuation`. Also runs
   `play_manager.auto_close_open_plays_for_session` here so the
   `UNIQUE(session_id, game_subdir, play_number)` check has a clean
   view before the next `start_game` runs.
5. **Open the health-events log** (`default_health_log().open(...)`).
   Opening earlier would risk recording into the previous session's
   log if it was still open; opening later would lose any startup
   events.
6. **`_emit_disk_budget_health_event()`** — emits the deferred
   Phase 7.A verdict event from §1.1. Goes into the now-open JSONL.
7. **Start every `FeedRuntime`.** Each connects its source and brings
   the GStreamer pipeline to PLAYING. Once started, each feed begins
   producing buffers and ticking metrics.
8. **Initialize both `PlaybackController`s.** Adds live-frame and
   live-overlay listeners; runs the first `refresh_recording_state()`
   so the overlays start at the right state.
9. **Start the `TelemetryHub`** — its periodic registrar (Qt-timer
   backed) begins firing the 1Hz log line + queue-depth sampling +
   health-event evaluation. Started last so all samplers are
   registered before the first tick.

The `_setup_resume_continuation` helper is **call-site-gated, not
internally gated** — it's only invoked from the resume branch. It
would be a defensive no-op on a fresh session (the "no `game_NNN/`
folder" bail-out fires), but the call-site discipline is what
prevents incorrect invocation.

---

## 2. Per-feed seams (don't bypass)

The graph is intentionally **per-feed**. Code that touches recording,
ingest, or replay must go through one of these seams:

- **`FeedRuntime`** — bundles `Source` + `PipelineManager` + `PreviewOutput`
  for one feed. Live-frame and live-overlay listeners attach here.
- **`PipelineManager`** (one per feed) — owns the GStreamer graph,
  the splitmuxsink recording branch, segment-row insertion, queue-depth
  sampling, audio dynamic wiring.
- **`RecordingManager`** — owns just the global `RecordingState`
  machine. After Phase 4.D it does not hold per-feed `Recorder`
  instances.
- **`RecordingSegmentReplayStore`** — the only contract the
  `PlaybackController`s use for replay eligibility / lookup.

Do not reintroduce a single global source, a single shared preview
surface, a per-feed `Recorder` class, or a per-feed `ReplayStore`
instance — the Phase 4.D removal of those was deliberate.

The `PreviewOutput` / `OutputRenderer` split is also intentional: a
feed's `PreviewOutput` is its own ingest sink, while referee and
operator windows render via `MultiFeedOutputRenderer`. They are not
collapsible.

---

## 3. State machines

Five state machines coexist. Four are independent authoritative
sources; the fifth (`AppState`) is a derived view computed on demand.

| Machine | Owner | Persisted | Drives |
|---|---|---|---|
| `FeedState` (per feed) | `PipelineManager` (via `set_feed_state`) | no | diagnostics widget, telemetry health events, `AppState` aggregator |
| `RecordingState` (global) | `RecordingManager` | no | `enable/disable_file_recording`, `replay_available` AND-gate, status overlay |
| `ReplayState` (per operator controller) | `PlaybackController.replay_state` | no | transport-method gating, replay overlay |
| `SessionState` (global) | `SessionManager._active_session_state` | yes — `session.json` per session | recovery dirty-detection, post-session processor refusal logic |
| `AppState` (derived) | `compute_app_state()` | no | top-level UI status row, diagnostics |

### 3.1 FeedState

**Source:** `app/core/feed_state.py`. Spec: §10.2.

States: `DISABLED`, `CONNECTING`, `LIVE`, `DEGRADED`, `DISCONNECTED`,
`RECONNECTING`, `FAILED`.

Producers:
- Live pipeline `ERROR` bus message → `DISCONNECTED` (via
  `_poll_bus_for_messages` in `pipeline_manager.py`).
- Sustained `qos` dropped-buffer rate ≥ 1.0/sec → `DEGRADED` (via
  `TelemetryHub`'s feed-state evaluator).
- Sustained record-queue saturation ≥ 75% for ≥ 2 ticks → `DEGRADED`
  (slice 3.B).
- Sustained preview-queue saturation ≥ 75% for ≥ 2 ticks → `DEGRADED`
  (slice 3.B).
- Telemetry zero-fps streak (3 samples) → `DISCONNECTED` (fallback for
  sources that never emit a bus error).

Side effects: the `make_feed_state_machine` factory installs an
`on_enter` hook that emits `feed_lost` / `feed_recovered` health events
on enter to / exit from the `_BAD_STATES` set.

### 3.2 RecordingState

**Source:** `app/core/recording_state.py`. Spec: §10.3.

States: `NOT_RECORDING`, `STARTING_RECORDING`, `RECORDING`,
`STOPPING_RECORDING`, `FINALIZING`, `RECORDING_ERROR`.

Producers (all in `ApplicationCoordinator.toggle_long_session_recording`):
- Start press: `NOT_RECORDING → STARTING_RECORDING → RECORDING`.
- Stop press: `RECORDING → STOPPING_RECORDING → FINALIZING → NOT_RECORDING`.
- Sustained record-queue saturation: `RECORDING → RECORDING_ERROR`
  (slice 3.B).

Recovery: from `RECORDING_ERROR`, the only allowed transitions are back
to `NOT_RECORDING` or `STARTING_RECORDING`.

### 3.3 ReplayState

**Source:** `app/core/replay_state.py`. Spec: §10.4 (after the Gap 6.1
edit — the doc no longer lists the old `REPLAY_AVAILABLE` state).

States: `REPLAY_UNAVAILABLE_NOT_RECORDING`, `LIVE_WHILE_RECORDING`,
`SEEKING`, `REPLAYING`, `PAUSED`, `SLOW_MOTION`, `JUMPING_TO_LIVE`,
`REPLAY_DEGRADED`.

Producers: every `PlaybackController` transport method
(`pause_playback`, `rewind_10_seconds`, `replay_current_play`,
`set_playback_rate`, `jump_to_live`) and the
`_sync_replay_state_with_recording_locked` observer that mirrors
`RecordingState` start/stop.

Notable transition rules (enforced by the FSM, leaked into transport
method shape):

- The FSM **rejects direct** transitions out of `LIVE_WHILE_RECORDING`
  to `SLOW_MOTION` or `REPLAYING` — only `SEEKING`, `PAUSED`, and
  `REPLAY_DEGRADED` are valid targets. Transport methods that enter
  replay from LIVE bounce through `SEEKING → REPLAYING` first.
- `JUMPING_TO_LIVE` is the only state from which a return to
  `LIVE_WHILE_RECORDING` (recording active) or
  `REPLAY_UNAVAILABLE_NOT_RECORDING` (recording stopped) is allowed.
- A recording-stop mid-replay drives
  `(any active replay state) → JUMPING_TO_LIVE → REPLAY_UNAVAILABLE_NOT_RECORDING`.

The set `ACTIVE_REPLAY_STATES = {SEEKING, REPLAYING, PAUSED, SLOW_MOTION, JUMPING_TO_LIVE}`
is exported and used by `_sync_replay_state_with_recording_locked` to
detect "we were in a replay when recording stopped."

### 3.4 SessionState

**Source:** `app/core/session_state.py`. Spec: §10.6 (Gap 6.2 rewrite).

States: `CREATED`, `RECORDING`, `STOPPED`, `FINALIZED`, `DIRTY`,
`ARCHIVED`.

**This is the only durably persisted state machine.** Every
transition writes `<session>/session.json` atomically (`tmp + replace`).
The absence of `finalized_at` in that JSON is the marker the §11.4
recovery scan reads on next launch to detect crashed sessions.

`session.json` fields (`SESSION_MANIFEST_SCHEMA_VERSION = 2`):
`schema_version`, `session_id`, `state`, `created_at`, `finalized_at`,
`match` and `cameras`. `match` is the pre-match snapshot (`date`,
`scheduled_start_time`, `venue`, `team_a`, `team_b`, `referee_1/2`,
`line_judge_1/2`; unset fields are null) and `cameras` is a list of
`{feed_id, short_name, viewport_order}` for the enabled feeds. Both are
taken once when the session is created and rewritten unchanged on every
transition; Resume keeps the values already on disk. They are null when
the session was created without the pre-match dialog. Files written
before version 2 have no `schema_version` (treat as 1) and no `match` or
`cameras`, so readers must treat both as optional.

Producers:
- `SessionManager.start_new_session` → `CREATED`.
- `ApplicationCoordinator.toggle_long_session_recording` → `RECORDING` /
  `STOPPED`.
- `SessionManager.close()` (typically at app shutdown) → `FINALIZED`.
- `SessionManager.adopt_session(session_id)` (Resume path) → loads at
  `DIRTY`, immediately drives `DIRTY → CREATED`.
- `session_recovery.mark_dirty_sessions` → `RECORDING/STOPPED → DIRTY`
  (writes the manifest directly, not through the state machine,
  because at scan time no live machine exists for prior sessions).

`STOPPED → FINALIZED` is **not** automatic per Stop press — between
games, `STOPPED` is the resting state. The transition only fires when
the session itself closes. Multiple `Start/Stop` cycles within one app
run all live in the same session.

### 3.5 AppState (derived)

**Source:** `app/core/application_state.py`. Spec: §10.1.

States (highest precedence first):
`SHUTTING_DOWN`, `ERROR`, `REPLAYING`, `PAUSED`, `SLOW_MOTION`,
`DEGRADED`, `RECORDING`, `PREVIEWING`, `STARTING`, `IDLE`.

`compute_app_state(feed_states, recording_state, replay_state,
shutting_down)` aggregates from the four authoritative machines. Not
itself a state machine — there's no transition table; the precedence
cascade is the rule.

`DEGRADED` is intentionally **below** the operator's active replay
states so that user-action context isn't buried under a side
indicator. The diagnostics widget surfaces all four sub-states
regardless, so the operator can still see what's degraded.

### 3.6 `StateMachine[E]` framework contracts

All four authoritative machines (3.1–3.4) are built on the generic
`StateMachine[E]` in `app/core/state_machine.py`. Three contracts the
framework enforces:

- **Same-state requests are silent no-ops.** `transition_to(target)`
  returns `False` and **does not fire `on_enter`** when `target ==
  current`. Side-effect-driven `on_enter` hooks therefore must not
  assume they run every time `transition_to(X)` is called with the
  current state X. They only run on a real change.
- **`on_enter` runs OUTSIDE the lock.** Mirrors the
  render-outside-lock pattern in `PlaybackController` (§4.3). Hooks
  may read state via the public `state` property, but recursive calls
  to `transition_to` from inside an `on_enter` hook would deadlock
  the internal `_lock`.
- **Invalid transitions surface as `invalid_transition` health
  events** with `metadata={"machine", "from", "to"}`. Bugs don't
  disappear silently into a `False` return value; they appear in
  `health_events.jsonl` for postmortem.
- **`StateMachine.force(target)` is the init-only escape hatch.**
  Bypasses the transitions table, no `on_enter` fires. Currently
  unused in production (`make_session_state_machine` accepts
  `initial_state` instead). Future code that needs to set state
  outside the validation rules should reuse `force()` rather than
  reinventing.

---

## 4. Threading model

### 4.1 Threads

Per app, at runtime:

- **Qt main thread** — UI, transport button presses, recording start/stop,
  Qt timer callbacks (`_on_replay_timer_tick`, `_on_overlay_timer_tick`),
  health-event emission from those.
- **GStreamer streaming thread (per pipeline)** — buffer probes
  (`_on_record_encoder_buffer_probe`, `_on_native_preview_buffer_probe`,
  `_on_record_branch_buffer_probe`, audio-presence probe), appsink
  `new-sample` signal handlers, splitmuxsink's `format-location-full`
  callback, `prepare-window-handle` sync bus messages.
- **Bus monitor thread (per pipeline)** — `_monitor_bus_loop` polls
  asynchronous bus messages (`ERROR`, `WARNING`, `INFO`, `EOS`, `QOS`,
  and `ELEMENT` for `splitmuxsink-fragment-closed`, which makes a
  segment final: its row is written to SQLite and the `SegmentIndex`,
  and it goes to the mid-session validator — see §5.9 and §7.2).
- **Frame feed thread (python_push only)** — `_feed_appsrc_loop`,
  pushes synthetic frames into `appsrc`. Native sources don't have
  one — they ingest natively.
- **Audio feed thread (python_push only)** — `_feed_audio_appsrc_loop`,
  same shape for audio.
- **splitmuxsink async-finalize worker** — internal to GStreamer when
  `async-finalize=True` is set. Writes the matroskamux trailer
  off-thread so the streaming thread doesn't block on disk flush.

### 4.2 Locks

Each lock has a single purpose; ordering is informal (no canonical
acquire order across all locks) but in practice nested acquisition is
limited:

| Lock | Owner | Protects | Type |
|---|---|---|---|
| `_pipeline_lock` | `PipelineManager` | tree mutations against streaming-thread reads | `threading.Lock` |
| `_metadata_lock` | `PipelineManager` | `_frame_metadata` ring buffer (python_push appsink callback) | `threading.Lock` |
| `_segment_close_lock` | `PipelineManager` | segments awaiting their file-closed message (streaming thread finalize vs. bus thread) | `threading.Lock` |
| `_write_lock` | `MetadataDb` | SQLite writes from streaming thread + Qt main thread | `threading.Lock` |
| `_lock` | `SegmentIndex` | per-feed list mutations | `threading.Lock` |
| `_lock` | `PlaybackController` | UiState + replay clock | **`threading.RLock`** |
| `_lock` | `PlayManager` | currently-open-play pointer | `threading.Lock` |
| `HealthEventLog._lock` | `HealthEventLog` | append-only JSONL writes | `threading.Lock` |

### 4.3 Cross-thread patterns

**State-under-lock + render-outside-lock (`PlaybackController`).**
Every transport method has the same shape: mutate UiState under
`self._lock`, capture the target session-time, drop the lock, call
`_render_at_session_time_ns(target)`, emit state. The render path
calls `OutputRenderer.show_frame(frame)`, which can emit Qt signals
that bounce back into the controller — holding the lock during render
would deadlock. **`self._lock` is `RLock`, not `Lock`,** because the
render path re-enters the controller to update
`feeds_in_freeze_frame` (`_render_at_session_time_ns` line ~686).

**SQLite cross-thread access (`MetadataDb`).** The connection is
opened with `check_same_thread=False` and every write is gated on
`_write_lock`. Segment inserts come from the bus monitor thread
(`splitmuxsink-fragment-closed`), the Qt main thread (recording stop,
post-session processor) and, rarely, the streaming thread (a close
message read before the next file's `format-location-full`). Reads are also serialized
through the lock for simplicity — replay queries are not
high-frequency.

**Segment bookkeeping across threads.** `SegmentBookkeeper`
(`app/media/segment_bookkeeping.py`) holds the open segment, the
segments waiting for their close message and the running times of
recent encoded buffers. The streaming thread feeds it
(`format-location-full`, `_on_record_encoder_buffer_probe`), the bus
thread and the Qt thread finish segments from it, so every method takes
its own lock. No database work happens on the streaming thread in the
normal path (§5.9); the SQLite write goes through
`MetadataDb._write_lock`.

**Qt-main-thread health events.** `record_health_event` is safe to
call from any thread (the `HealthEventLog` is fully locked). Health
events emitted from streaming-thread probes (e.g. `audio_missing`)
go through the same path as Qt-main-thread emissions.

---

## 5. Recording lifecycle

### 5.1 Pipeline construction

`PipelineManager._build_pipeline` (called once when the source
connects) builds the full graph:

```
SOURCE  (native NDI: ndisrc → ndisrcdemux → videoscale → videoconvert → videorate
         → capsfilter [NV12, target size + rate]   OR   python_push appsrc [BGR])
   ↓
videoconvert (only on python_push path)
   ↓
source_tee  ──┬──→  preview branch (per-mode)
              └──→  record branch (queue → valve → videoconvert → NV12/bt601 capsfilter → <encoder> → splitmuxsink)

audio_tee  ──┬──→  live audio (queue → valve → audioconvert → audioresample → wasapisink)
             └──→  audio_record drain appsink (always built — drains the tee even when audio_record into splitmuxsink is not wired)
             ↓ (Phase 9.C dynamic, conditional)
             audio_record branch (queue → valve → audioconvert → audioresample → opusenc → splitmuxsink.audio_%u)
```

`<encoder>` is selected by `app/media/encoder_factory.py` based on
`[media] hardware_acceleration`. For the live recording matrix
(MJPEG-in-MKV — see architecture §5.2), the candidates are `jpegenc`
(software; what `"auto"` uses) and `qsvjpegenc` (Intel QuickSync hardware
MJPEG, only with `"intel"`). QuickSync is opt-in because loading GStreamer's
`qsv` plugin can crash the process (`NDI_OPEN_BUGS.md` section 6), so with
`"auto"` the app never creates or loads it. The chosen element name is logged
at pipeline-build time and surfaced on `FeedMetricsSnapshot
.recording_encoder` for the diagnostics widget.

**NDI decoder.** The NDI library decodes the cameras' video itself. By
default (`[media] ndi_cuda_decode = false`) `configure_ndi_decoder`
(`app/media/ndi_decode.py`, called from `build_application` before any NDI
element exists) sets `CUDA_VISIBLE_DEVICES=-1` for the app's process, which
moves it from NVIDIA CUDA to the Windows decoder: the CUDA path cannot keep up
with six 1080p30 cameras (`NDI_OPEN_BUGS.md` section 8). The setting applies to
the whole process and is inherited by children, so `mp4_encode._run` removes it
for `ffmpeg`, which needs CUDA for NVENC. Anything else that starts a GPU child
process must do the same. A `CUDA_VISIBLE_DEVICES` set before launch is left
alone, in the app and in its children.

**Working pixel format (NDI).** The native ingest chain keeps video in
**NV12**, NDI's own YUV 4:2:x layout, instead of expanding it to BGR
(`[media] working_pixel_format`, default `"NV12"`; `"BGR"` restores the
old path). `d3d11videosink`, `jpegenc` and `qsvjpegenc` all take NV12
directly, so a frame is never converted to RGB and back.

- *Order.* The chain scales first, in the sender's format, then converts,
  so a 1080p source feeding a 720p target is converted at 720p
  (`NDIReceiver.build_native_chain`).
- *One colour conversion.* JPEG needs BT.601 (`GSTREAMER_INVARIANTS.md` §1);
  NDI HD is BT.709. The record branch's caps pin carries back through the
  pass-through elements in the chain, so the single 709 → 601 conversion
  happens in the ingest `videoconvert`; the preview sinks show data tagged
  601 and the record branch's own `videoconvert` passes frames through.
- *Record caps.* One string for every MJPEG encoder:
  `video/x-raw,format=NV12,colorimetry=bt601`. `qsvjpegenc` takes only
  NV12 / YUY2 / BGRA, so the old `format=I420` pin never linked and every
  start fell back to software `jpegenc`.
- *Hardware JPEG needs a flag fix.* `qsvjpegenc` marks every frame a delta
  unit, which stops `splitmuxsink` from ever cutting a file (one segment for
  the whole game). `_on_record_encoder_buffer_probe` clears the flag for the
  encoders listed in `ENCODERS_FLAGGING_DELTA_UNITS` (`GSTREAMER_INVARIANTS.md` §13).
- *Odd sizes.* NV12 needs an even target size. With the key unset, an odd
  size falls back to BGR with a warning; with `"NV12"` set explicitly it is
  a config error.
- *Unchanged:* the synthetic source stays BGR through its own
  `videoconvert`; the python-push preview branch converts to BGR itself.

Measured here (i7-1165G7, idle, 1080p30): one feed with two preview sinks and
JPEG recording used 0.78 cores with BGR, 0.60 with NV12 and 0.43 with NV12 +
`qsvjpegenc`; two feeds 1.20 / 0.78 / 0.53 cores per feed. In the real app
(two 1080p NDI feeds recording): 1.9–2.4 cores before, 1.55 with NV12 and
software `jpegenc`, 1.15 with NV12 and `qsvjpegenc`. Decoded colours match
the BGR path within about 2/255 on average (saturated colour bars within 3).

**Frame spacing (NDI).** The probe on the ingest `videorate`'s sink pad gives
each frame an evenly spaced time (`app/media/frame_spacing.py:FrameClock`,
`[media] ndi_frame_spacing`, on by default). Each pipeline build gets a fresh
`FrameClock`:

- Frames keep the receiver's times for the first 3 s after connecting (still
  settling), then 2 s while the clock locks: a straight line fitted to the
  receiver times, with a check that they scatter less than 0.6 of a frame. A
  sender whose frames are not that even keeps its times for good.
- Once locked, each frame takes the next slot of the clock. The clock's slot
  length and position follow the receiver times slowly (a 2 s loop, on errors
  averaged over 8 frames), so video stays with its audio and the other cameras:
  1 s averages within about 15 ms of the receiver times.
- Each time is then put on a slot of the chain's output rate (`videorate`'s),
  the one after the last frame's unless the clock is more than 0.75 of a slot
  from it (`GRID_HYSTERESIS`). `videorate` then passes frames one for one.
- A frame the camera never sent: from its NDI timecode, a step of a whole
  number of frames (two or more) followed by a step of one, with the receiver
  times agreeing; otherwise from the receiver times sitting about a whole frame
  ahead for 30 frames. The clock and the output slots skip that many slots, so
  the recording repeats a frame right there. The timecode is used only if its
  rate matched the receiver times' within 2% while locking.
- One odd frame changes nothing (two in a row 100 ms or more off are needed).
  Up to 2 s of missing frames are skipped slot by slot; a longer jump, time
  going back, or more than 6 slips in 10 s make the clock let go and lock again.

`counters()` feeds the per-second telemetry line: `spaced_pct`,
`spacer_stops` (let go) and `spacer_slips` (slots skipped).
`[media] ndi_timing_capture_seconds` makes each NDI feed write every frame's
times to `<base_data_dir>/logs/ndi_timing/` (`FrameTimingCapture`, on its own
writer thread). Why it exists, and measurements: `NDI_OPEN_BUGS.md` section 9.

Preview branch shape depends on `source.pipeline_mode`:

- **NATIVE** + not `force_python_push_preview` → native preview branch
  with `d3d11videosink` per window.
- **PYTHON_PUSH** OR escape-hatch → legacy `appsink → QImage` path.

### 5.2 Start (coordinator orchestration)

`ApplicationCoordinator.toggle_long_session_recording` Start path,
in this exact order:

1. **`RecordingState.NOT_RECORDING → STARTING_RECORDING`.**
2. **Decide game folder.** If `_resume_continuation` is set (Phase 7.D
   resume path, first Start after Resume): reuse
   `continuation.game_subdir`, take `game_start_session_time_ns`
   from the continuation, **clear `_resume_continuation` immediately**
   (one-shot — clearing before the per-feed loop ensures a partial
   failure can't leave a stale continuation that a retry would reuse).
   Otherwise: allocate a fresh `game_NNN/` via `find_next_game_index`
   and capture `session_clock.now_session_time_ns()` as the game start.
3. **For each enabled feed:**
   - Compute `start_fragment_index` via
     `find_next_fragment_index(feed_game_dir)` — scoped to the
     per-feed game folder, so a fresh game returns 0 (folder doesn't
     exist) and a resumed game returns `max+1` past pre-crash files.
     The dual-source variant
     (`find_next_fragment_index(recording_dir, db, session_id, feed_id)`)
     is used for the §11.4 quarantined-tail case where the file is
     gone but the DB row's `fragment_index` is still present.
   - Call `pipeline_manager.enable_file_recording(session_paths,
     feed_id, start_fragment_index, game_subdir)`.
4. **Set the per-game replay filter** —
   `replay_store.set_current_game_start_session_time(game_start_ns)`.
   For resume continuation this is the crashed game's earliest start
   so pre-crash segments stay visible; for a fresh game it's "now".
   A segment is in the game if it **ends after** that value. "Now" is
   read before step 3 takes effect, yet a camera's first frame can be
   stamped a few ms earlier; filtering on the segment's start dropped
   that camera's whole first segment and froze its replay tile.
5. **Open the play.** `play_manager.start_game(session_id,
   game_subdir, play_start_ns)`. Play #1 for a fresh game;
   `max(existing) + 1` on resume (the auto-close from
   `_setup_resume_continuation` already ran). `play_start_ns` is the
   *now* reading on a resumed game (so the new play starts at the
   resume moment, not at the crashed game's earliest), and equals
   `game_start_ns` on a fresh game.
6. **`RecordingState.STARTING_RECORDING → RECORDING`.**
7. **Drive the `SessionState` manifest forward.** Fires from both
   `CREATED → RECORDING` (first Start of the run) and
   `STOPPED → RECORDING` (multi-game flow — second/Nth Start within
   the same session). Without the second case, `session.json` would
   stay at `"stopped"` while game N+1 is actively recording, which
   is misleading for any external tool reading the manifest.
8. **Refresh both controllers' overlays.**
   `referee_controller.refresh_recording_state()` +
   `operator_controller.refresh_recording_state()` so the LIVE overlay
   updates immediately rather than waiting for the next live frame.

`pipeline_manager.enable_file_recording` itself:

- Branches on `_recording_was_disabled`. `_build_pipeline` sets it `True`
  for every new pipeline and the record valve stays closed until Start,
  so **every** Start, the first included, calls
  `_rebuild_splitmuxsink_locked` — see §5.5 below. (The non-rebuild
  branch, which late-builds the audio chain via
  `_ensure_audio_record_branch_built_locked`, is now a fallback only.)
  This matters: the first Start used to splice an `audio_%u` pad onto a
  splitmuxsink that was already mid-file, which could deadlock the feed
  ([GSTREAMER_INVARIANTS.md §12](GSTREAMER_INVARIANTS.md)).
- Open the record valve (`_set_branch_enabled("record", True)`).
- Set `_recording_running = True`, clear `_recording_was_disabled`.

If the feed has no pipeline at that moment (it is rebuilding, see §5.8)
`enable_file_recording` records the request and the reconnect arms
recording itself.

### 5.3 Stop (coordinator orchestration)

`ApplicationCoordinator.toggle_long_session_recording` Stop path,
in this exact order:

1. **`RecordingState.RECORDING → STOPPING_RECORDING`.**
2. **For each feed: `pipeline_manager.disable_file_recording()`** —
   the 300ms split-now ritual (§5.4 below). Each feed's last segment
   gets its trailer; the throwaway post-split segment is dropped from
   the DB.
3. **`RecordingState.STOPPING_RECORDING → FINALIZING → NOT_RECORDING`.**
4. **Close the play** —
   `play_manager.stop_game(session_clock.now_session_time_ns())`.
   Captured **after** recording stops, not before, so the play's
   `end_session_time_ns` aligns with the last frame the operator
   actually saw recorded (not with the moment the Stop button was
   pressed). The session-clock reading at this point sits past the
   splitmuxsink trailer write.
5. **Clear the per-game replay filter** —
   `replay_store.set_current_game_start_session_time(None)`. The
   recording-state gate already idles replay queries between games,
   but clearing avoids stale filter state.
6. **`SessionState.RECORDING → STOPPED`** (if the session machine was
   in `RECORDING` — defensive guard for paths that somehow reach Stop
   from a different state).
7. **Refresh both controllers' overlays.**

### 5.4 Stop (the 300ms split-now ritual, per feed)

`pipeline_manager.disable_file_recording`:

1. Emit `splitmuxsink.split-now` **while the valve is still open** so
   the next buffer triggers rotation. matroskamux writes the EBML
   trailer for the in-flight segment as part of that rotation.
2. Sleep 300ms — empirical, generous for 30 fps (one frame every
   33 ms) plus the trailer write itself (a few KB). On a slow disk
   this can be insufficient and the disable path falls back to
   "best-effort, may lack trailer" + a warning log.
3. Close the valve. Any post-split frames already captured into the
   throwaway "dud" segment are discarded.
4. If the segment counter advanced during the sleep (= split fired),
   stop tracking the post-split segment without recording it (it has
   a few frames at most and no trailer). The game's last real segment
   ended exactly where it began, and is indexed when its
   `fragment-closed` message arrives or in step 6.
5. `splitmuxsink.set_state(NULL)` to fully tear down. Every file is
   closed now.
6. `_finalize_closed_fragments` indexes the segments whose close
   message hasn't been read off the bus yet and, only when the split
   did not happen, the in-flight segment (ending one frame after its
   last buffer). See §5.9.
7. **`_flush_audio_mux_branch_locked()`** — sends `FLUSH_START` then
   `FLUSH_STOP(reset_time=False)` on the audio mux-branch's head
   queue's sink pad. Without this, opusenc's final partially-encoded
   packet (produced ~20–40 ms after the audio valve closed) gets
   stranded between `encoder.src` and the now-NULL old splitmuxsink's
   `audio_%u` pad. On the next game's rebuild the stranded packet
   would flow through the new splitmuxsink first, carrying the
   previous game's PTS into the new segment file. Flush events bypass
   the valve's `drop` filter and propagate through valve / convert /
   resample / encoder, dropping pending data at every stage. See
   [GSTREAMER_INVARIANTS.md §10](GSTREAMER_INVARIANTS.md). No-op for
   video-only sources (`_audio_record_encoder is None`).
8. Set `_recording_was_disabled = True`.

**Known artifact:** the rotation triggered by `split-now` opens an
empty/short "dud" segment file that we drop from the DB. The file
remains on disk and is unwatchable; the next-launch recovery scan
quarantines or marks it dirty. This is acceptable.

### 5.5 Stop/Start cycle (rebuild ordering)

State-cycling the existing splitmuxsink (NULL → PLAYING) is **not
sufficient** — splitmuxsink retains an internal "current file" pointer
across state changes, so post-Start buffers append to the previous
game's last file. `_rebuild_splitmuxsink_locked` builds a fresh
element from scratch, in this exact order:

1. Unlink `<encoder> → old splitmuxsink` (the encoder element name
   varies — `jpegenc` or `qsvjpegenc` per the encoder factory).
2. **Explicitly unlink the audio encoder's src pad from the old
   splitmuxsink's audio request pad, then call
   `old.release_request_pad(peer)`.** Mirrors the video unlink in
   step 1 — without it the encoder's src pad stays internally linked
   to the orphaned old audio pad past `pipeline.remove(old)` (gst
   doesn't auto-unlink across bin removal). Subsequent
   `encoder_src_pad.get_peer()` returns `None` (gst pad-tree quirk
   for orphaned-element peers), the defensive unlink in
   `_link_audio_encoder_to_splitmuxsink_locked` is skipped, and the
   new audio link returns `PadLinkReturn.WAS_LINKED`. That aborts
   the rebuild before step 8 (encoder → new sink) runs and the next
   game records zero segments. No-op for video-only feeds (encoder
   is `None`).
3. `old.set_state(NULL)`; remove from pipeline.
4. Build a fresh splitmuxsink with the same config; add to pipeline.
5. Point `self._splitmuxsink` at the new element. *(critical — the
   helpers below operate on whatever this attribute references.)*
6. Call `_ensure_audio_record_branch_built_locked` (Phase 9.C —
   late-build the audio chain if audio appeared since the pipeline was
   built and the chain wasn't built yet; this is how game 1 gets audio).
7. Call `_link_audio_encoder_to_splitmuxsink_locked` (Phase 7.G —
   re-link the existing audio encoder's src pad to the new
   splitmuxsink's `audio_%u` pad). **Only if the chain existed before
   step 6**: a chain just built in step 6 already requested and linked
   its own pad, and a second request would leave an empty audio stream
   that holds the video back.
8. `<encoder>.link(new_sink)`.
9. `new_sink.sync_state_with_parent()`.

**Order matters.** Reversing steps 6 / 7 with step 8 silently
produces video-only segments because of the audio-pad-request order
rule: see [GSTREAMER_INVARIANTS.md §3](GSTREAMER_INVARIANTS.md). On
top of that, `_link_audio_encoder_to_splitmuxsink_locked` itself does
a defensive `unlink(peer)` first, since the encoder's src pad is
still peer-linked to the *old* splitmuxsink at rebuild time
(GSTREAMER_INVARIANTS §5).

### 5.6 Per-game folder allocation

Per `r3_app_architecture.md` §6.2.1. Each Start press allocates a
fresh `game_NNN/` subdir under `<session>/recording/` via
`find_next_game_index` (`max(NNN) + 1`). The game folder owns:

- Per-feed segment files (`<feed_id>/segment_NNNNN.mkv`).
- The implicit Play #1 boundary (and any Next Play boundaries within
  the game).

`fragment_index` resets to 0 each game — per-game folder isolation
makes this safe (cross-game name collisions are impossible because the
game name is part of the path). For Phase 7.D resume continuation the
game folder already has files and `find_next_fragment_index` returns
`max+1` past them.

### 5.7 Audio dynamic wiring (Phase 9.C)

The audio chain is built in two parts:

- **Eagerly at pipeline construction** (`_build_audio_path_locked`):
  audio tee, source-side audio chain, live audio sink (wasapisink),
  no-op record-side appsink (drains the tee). Drain elements are
  named `audio_record_queue` / `audio_record_valve` /
  `audio_record_sink`.
- **Lazily on demand** (`_ensure_audio_record_branch_built_locked`):
  the record-into-splitmuxsink chain (`audioconvert → audioresample
  → opusenc → splitmuxsink.audio_%u`). Built only when:
  - `[recording] audio_enabled = true` in TOML, AND
  - the source's `_audio_format` is non-None, AND
  - the audio_record encoder isn't already built, AND
  - the audio-presence probe has observed at least one audio buffer
    on the tee, AND
  - the splitmuxsink exists.

  Mux-branch elements use the **`audio_record_mux_*` prefix** —
  `audio_record_mux_queue` / `audio_record_mux_valve` /
  `audio_record_mux_convert` / `audio_record_mux_resample` /
  `audio_record_mux_opusenc` — to avoid colliding with the drain's
  `audio_record_*` element names. See
  [GSTREAMER_INVARIANTS.md §9](GSTREAMER_INVARIANTS.md) for what
  silently breaks when the names collide.

`audio_record_mux_queue` holds 10 s (`AUDIO_RECORD_QUEUE_SECONDS`), with no
buffer or byte limit, so late video cannot make audio block the thread that
delivers both
([GSTREAMER_INVARIANTS.md §14](GSTREAMER_INVARIANTS.md)).

The audio-presence probe sits on the tee's **sink pad** so it sees
buffers regardless of whether the audio_record branch is wired yet. The
opusenc src probe (Phase 7.E) is separate and lives on the encoder's
permanent src pad (see [GSTREAMER_INVARIANTS.md §4](GSTREAMER_INVARIANTS.md)
for why it's not on the splitmuxsink request pad).

**Encoder-reference cleanup on partial-build failure.**
`_add_audio_record_branch_to_splitmuxsink` sets
`self._audio_record_encoder = encoder` BEFORE the encoder→splitmuxsink
link runs (the link helper depends on the encoder reference). If the
link helper raises, the partial build leaves an *orphan* encoder that
isn't actually parented to any pipeline yet. The construction code
wraps the link call in a `try`/`except` that resets
`_audio_record_encoder = None` on failure, so the next call to
`_ensure_audio_record_branch_built_locked` (e.g. on the next
Stop/Start cycle) treats the chain as "not yet built" and retries
cleanly. Without this cleanup, every subsequent rebuild would try to
relink the orphan encoder, raising `PadLinkReturn.WRONG_HIERARCHY`
and aborting the rebuild — leaving the next game with zero segments.
The same `_audio_record_encoder = None` cleanup also fires in the
later tee-link failure path. See
[GSTREAMER_INVARIANTS.md §9](GSTREAMER_INVARIANTS.md).

Edge cases:

- **Operator presses Start before audio's first buffer arrives** —
  Game 1 records video-only. Game 2 (after Stop/Start) re-evaluates
  and picks audio up if it's flowing by then.
- **Source produces audio mid-game** — Game 1 stays audio-less
  (splitmuxsink can't add a sink pad to a running mux). Game 2 has
  audio after the rebuild.
- **Source loses audio mid-game** — Game 1 stays with audio (chain in
  place but no buffers). The `audio_missing` health event fires after
  a 5s grace period.
- **Source never broadcasts audio** — `audio_missing` fires once at
  ~5s into the pipeline run; recording proceeds video-only for every
  game in the session. The most likely root cause when this fires is
  that the NDI sender app isn't including an audio stream — verify
  with NewTek's "NDI Studio Monitor" that the same `ndi_name` carries
  audio. The `ndi_receiver` log line `NDI demux pad-added: pad='audio'`
  is the canary: if it never appears, the source has no audio.

### 5.8 Mid-game rebuild (a feed is lost and reconnected)

`ReconnectSupervisor` → `FeedRuntime.rebuild` calls
`PipelineManager.stop_all()` then `connect_source()`, replacing the whole
GStreamer pipeline while the operator's game carries on. Recording is
carried across the gap like this:

1. `stop_all` notes that recording was armed
   (`_recording_resume_after_rebuild`), tears the pipeline down, and
   indexes the segments the old pipeline was writing (the open one ends
   one frame after its last buffer). This has to happen before the new
   pipeline starts, whose running time restarts at 0; the segment
   bookkeeper is then reset.
2. `_teardown_pipeline` drops every reference into the dead pipeline
   (`_audio_record_encoder`, `_splitmuxsink`, the audio-present flag…).
   Leaving the encoder set made the *next* game's rebuild try to link the
   dead pipeline's opusenc and fail with `WRONG_HIERARCHY`.
3. `connect_source` builds the new pipeline (record valve closed, as for
   any new pipeline) and, because the resume flag is set, starts
   `_resume_recording_worker`. It waits until video is arriving and audio
   has been seen or given up on (`RESUME_AUDIO_GRACE_SECONDS`), then calls
   the normal `enable_file_recording` with the old session paths, game
   folder and **segment counter** (so no filename is reused). Health events
   `recording_resumed` / `recording_resume_failed`.
4. An operator Start or Stop supersedes a pending resume; a Stop that lands
   while the worker is inside `enable_file_recording` is undone.

The new pipeline has its own base time, so its segments get their own
`pts_to_session_offset_ns` (one constant for that pipeline, §5.9) and
replay (which works in session time) is unaffected by the PTS restart.
`nearest_frame_location` orders a feed's segments by session time for
this reason. The PTS-time queries (`resolve`) can mis-rank segments
across the rebuild.

### 5.9 Segment bounds and when a segment is indexed

Implemented on `feature/fix-jitter` for the seam glitch
(`REPLAY_SEAM_GLITCH.md` §7.4 and §9). `SegmentBookkeeper`
(`app/media/segment_bookkeeping.py`) works in the pipeline's running time:

- **Start** of a segment = running time of the first buffer splitmuxsink
  passes to `format-location-full` (`_on_splitmuxsink_format_location`
  now receives it as `first_sample`).
- **End** (exclusive) = the next segment's start, which equals the
  `running-time` splitmuxsink reports in `splitmuxsink-fragment-closed`
  (cross-checked; a difference over 1 ms is logged). Consecutive
  segments meet exactly. A segment nothing rotated away from (Stop
  without a split, teardown) ends one frame after its last buffer.
- **Frame count** = encoded buffers whose running time is in
  `[start, end)`, noted by `_on_record_encoder_buffer_probe`. It equals
  the frames in the file.
- **Session time** = running time + `_running_time_to_monotonic_ns()` −
  `SessionClock.session_start_monotonic_ns`. The middle term is the
  pipeline's base time plus the pipeline clock's offset to
  `time.monotonic_ns()`, measured once per pipeline by paired clock reads
  (zero on `GstSystemClock`). It is logged at the first segment of a
  pipeline (`pipeline clock GstSystemClock, offset to time.monotonic_ns
  ...`), and a drift over 1 ms (or two monotonic ticks) is warned about.
  So `pts_to_session_offset_ns` is the same for every segment of one
  pipeline.
- **Indexed** (SQLite row, `SegmentIndex`, validator) when its file is
  closed: on `fragment-closed` (bus thread), or when splitmuxsink or the
  whole pipeline is set to NULL (`_finalize_closed_fragments`). Nothing
  is written from the streaming thread in the normal path, and a row is
  never written before its file's trailer.
- Rows carry `end_exclusive = 1` (`segments.end_exclusive`, added by
  `MetadataDb._add_missing_segment_columns_locked`; older rows read 0 and
  keep their inclusive-end meaning).
- `matroskamux` gets `timecodescale = 100 us` through `muxer-properties`,
  so file timestamps are within 0.05 ms of the GStreamer ones.

---

## 6. Replay model

### 6.1 Two-clock system

Replay queries operate in two timestamp domains:

- **PTS-time (per feed).** Each feed has its own monotonic
  `Gst.PTS_NS` timeline starting at 0 on the first buffer. Used by
  `RecordingSegmentReplayStore.resolve` (operator-target lookup) and
  by every `Segment` row's `start/end_pts_ns`.
- **Session-time (cross-feed, monotonic-anchored).** A single
  `SessionClock` instance per app run. `now_session_time_ns()` returns
  monotonic-anchored nanoseconds since the clock's origin. The
  `PipelineManager` maps each segment's running-time bounds onto it
  with one constant per pipeline (§5.9) and stamps the segment's
  `start_session_time_ns` / `end_session_time_ns` /
  `pts_to_session_offset_ns` fields when the segment is indexed. The
  replay layer uses session-time for all multi-feed queries (§8.6).
  Rows written before §5.9 took `start_session_time_ns` from a clock
  sample at the segment's first buffer instead.

The `PlaybackController` runs in **session-time** (slice 5.C) — the
replay clock advances `_playback_session_time_ns` and per-tick decode
goes through `nearest_frame_location(feed_id, session_time_ns)` for
every feed.

### 6.2 `nearest_frame_location` clamping rule

Spec: §8.6.1.

Returns a `SegmentReplayLocation` for any feed that has at least one
replayable segment. Decision tree:

1. Replay not available (`recording_state != RECORDING` or per-game
   filter excludes everything) → `None`.
2. Feed has no completed segments with session-time → `None`.
3. `session_time_ns` falls inside a segment → exact match,
   `is_freeze=False`. For `end_exclusive` rows (§5.9) a segment covers
   `[start, end)` and the answer is the frame **nearest** the time: the
   lookup uses `session_time + half a frame`, the frame period being
   `duration / frame_count`, and the location carries `frame_index`.
   The last half frame of a segment therefore shows the next segment's
   first frame, and consecutive segments leave no hole to freeze in.
   Older rows keep the inclusive `[start, end]` match by offset.
4. `session_time_ns` is **before** the feed's earliest segment → that
   earliest segment's first frame, `is_freeze=True`.
5. `session_time_ns` is **after** all segments **or** in a gap → the
   last frame of the latest segment ending at-or-before it
   (`is_freeze=True`). For older rows that is offset `duration_ns`.

Segments are ordered by session time (PTS restarts after a mid-game
rebuild). For `end_exclusive` rows, `latest_replayable_session_time` and
the upper bound of `available_session_time_range` are the session time
of the latest *frame* (end minus one frame), so the live edge resolves to
a real frame rather than a freeze. `frame_session_time(location)` gives
a resolved frame's exact session time (used by `step_frames`, §11.6).

The `is_freeze` flag selects the clamped freeze frame to render for a
feed without exact coverage at the target timestamp. It is still
recorded on `UiState.feeds_in_freeze_frame`, but no longer surfaces a
per-tile "FROZEN" badge — all video-feed chrome was removed (see
§11.5).

`resolve_session_time` is the strict counterpart — returns `None`
instead of clamping. Used by the rewind-target picker which wants to
know if there's actual coverage at the target.

### 6.3 Per-game replay scoping (Phase 7.B-ext)

`RecordingSegmentReplayStore` carries a
`_current_game_start_session_time_ns` filter, set by
`ApplicationCoordinator.toggle_long_session_recording` on each Start
press. All session-time queries
(`available_session_time_range`, `nearest_frame_location`,
`resolve_session_time`, `feeds_with_coverage_at`, per-feed
earliest/latest helpers) return only segments whose
`start_session_time_ns >= filter`.

Without this, after a Stop/Start cycle within one session the operator
could rewind into the previous game's recording and the status bar
would advertise stale ranges.

### 6.4 Replay-from-LIVE entry semantics

Slow-motion / pause / rewind from LIVE never anchor on "now" — they
anchor on `latest_replayable_session_time_ns`. Reason: "now" sits
inside the in-progress segment, which has no replay coverage, so
rendering at "now" would either freeze on a clamped frame or render
nothing.

- `set_playback_rate` from LIVE: snaps to `latest_replayable`,
  bounces FSM through `LIVE_WHILE_RECORDING → SEEKING → REPLAYING →
  SLOW_MOTION/PAUSED`.
- `_resolve_pause_anchor_locked` from LIVE: returns
  `latest_replayable`.
- `_resolve_rewind_target_locked` from LIVE: anchors on
  `latest_replayable`, subtracts `rewind_ns`. Anchor on the operator's
  current playback position from REPLAY/PAUSED so repeated clicks
  accumulate.

The bounce through `SEEKING → REPLAYING` is required because the FSM
rejects direct transitions out of `LIVE_WHILE_RECORDING` to anything
but `SEEKING`/`PAUSED`/`REPLAY_DEGRADED`. Future contributors who add
a new transport entry point from LIVE must keep the bounce.

### 6.5 Replay tick clamp

`_on_replay_timer_tick` clamps `target_session_time_ns = min(target,
latest_replayable)` on every tick. Without this, a 1.0x or
slow-motion replay would eventually advance past the live edge and
silently fall into the §8.6.1 "after coverage" freeze branch on every
feed. The clamp keeps replay tracking the live edge naturally.

### 6.6 Multi-feed render loop

`_render_at_session_time_ns(target)` iterates **every enabled feed**:

1. Look up `nearest_frame_location(feed_id, target, recording_state)`.
2. Decode via the per-feed `SegmentDecoder`. With more than one feed the
   decodes run in parallel on a small thread pool (`_decode_jobs`; cv2
   releases the GIL) and the results come back in feed order. The decoder
   reads `location.frame_index` when present. On open it reads the mkv block
   headers (`app/media/mkv_timestamps.py`, a few ms, no decoding): every
   frame's timestamp and where its bytes sit in the file
   (`read_video_frame_index`). The segments are MJPEG, so each frame is a
   standalone JPEG: **when the index is usable (JPEG frames, no lacing) the
   decoder reads just the wanted frame's bytes and decodes them with
   `cv2.imdecode`**, about 8 ms at 1080p for any frame, with no seek and no
   skipped-frame decodes (a small cache keeps the last 3 frames). Files that
   don't qualify, and a frame that fails to decode (the file then stays on
   OpenCV), use the OpenCV path: one `cv2.VideoCapture` per feed, opened
   lazily; a seek aims just before frame k's timestamp, checks
   `CAP_PROP_POS_MSEC` and reads forward. A request past the file's real end
   returns its last frame instead of `None`. `[replay] direct_jpeg_decode =
   false` forces OpenCV everywhere. See `docs/REPLAY_RANDOM_ACCESS_DESIGN.md`.
3. Push the frames into `OutputRenderer.show_frame` (which routes by
   `frame.feed_id`), on the Qt thread. Two paths get frames there:
   **clicks** (pause, step, jump, rewind, scrub) call
   `_render_at_session_time_ns`, which decodes and scales the feeds side by
   side and shows them in feed order before returning; **free-running replay**
   (the timer tick) calls `_submit_replay_frames`, which only looks up each
   feed's frame location and hands it to that feed's `ReplayFrameWorker`
   (`app/media/replay_frame_worker.py`) and returns. The worker thread decodes
   the frame and scales it to the tile (`OutputRenderer.prepare_frame` ->
   `VideoWidget.prepare_for_display`, which sets `MediaFrame.fitted`), and a
   queued signal wakes the UI thread, which takes the newest finished frame
   (`_deliver_replay_frames`) and shows it; `display_frame` hands the already
   scaled BGR pixels straight to Qt (`Format_BGR888`, no colour-conversion
   pass). **Latest wins:** a worker holds at most one waiting request, so a
   slow decode makes the replay skip frames, not queue them or slow the
   clock. Anything that decides the picture another way (a click, the clock
   stopping) starts a new `_replay_epoch`; frames finished under an older epoch
   are discarded when they reach the UI thread, as are frames that arrive after
   leaving REPLAY mode. A tile that is zoomed, or whose size changed since the
   frame was prepared, is scaled on the UI thread as before.
4. Track `is_freeze=True` results into `feeds_in_freeze_frame`.

**Cost, and why it matters.** On the click path the call runs on the Qt thread,
so its cost is how long the click takes. Free-running replay no longer pays
for decoding on the Qt thread: a tick costs the frame-location lookups plus
`show_frame` for whatever the workers finished (about 1 ms per feed at 960x540
for the pixmap), so the timer does not adapt. It ticks once per frame of
footage (`_replay_interval_ms(frame_period_ns)`: 33 ms at 29.97 fps, clamped
to 16-50 ms), and `replay frames feed=... shown_fps=... dropped_fps=...
decode_ms=...` is logged every 5 s while the clock runs. (The earlier design
decoded on the Qt thread and had `_adapt_replay_interval` slow the timer when
ticks got expensive; at 1080p with two feeds it settled at 500-800 ms per tick.)

On the OpenCV decode path `SegmentDecoder` reads (or skips up to 8 frames)
forward instead of seeking — an OpenCV seek steps back ~16 frames and
re-decodes forward, ~49 ms per feed per tick on 720p60 MJPEG and ~125 ms on
1080p, against ~4.5 / ~9 ms for a read, so once a tick ran past ~8 frames of
footage every tick sought. The direct JPEG path has no such cliff (flat ~9.5 ms
per call at 1080p for gaps of 1 to 30 frames). `SegmentDecoder` serializes its
`decode` / `close` calls with a lock, since a worker thread and a click can
reach the same decoder. Opening the next segment's file (~85 ms on the OpenCV
path; the direct path opens the mkv index and file instead) still happens on
the worker at each 4 s segment boundary; prefetching it is not done.

Every operator tile renders something on every tick during replay.
Feeds with no replayable segment yet are the only blank-tile state —
those keep showing whatever frame they last received.

### 6.7 Smooth `seconds_behind_live`

Counter advances with wall-clock during PAUSE/REPLAY (1 second per
real second). Computed in `_update_state_timestamps_locked` as
`(session_clock.now_session_time_ns() - playback_session_time_ns) /
1e9`. Independent of segment finalization cadence. Falls back to
`(latest_replayable - playback) / 1e9` when no SessionClock is
attached (test fixtures only).

### 6.8 `replay_available` AND-gate

`UiState.replay_available = (latest_replayable_session_time_ns is not None)
AND (recording_state == RECORDING)`. The per-game replay scope alone
isn't sufficient — between a Stop and the next Start, finalized
segments still satisfy "exist" but the operator UI must not advertise
replay (would invite operator action that the §10.4 gate would then
reject confusingly).

### 6.9 Jump-to-live multi-feed snap-back

`_latest_live_by_feed: dict[feed_id, MediaFrame]` is updated for every
feed on every live frame; `jump_to_live` re-shows each feed's
snapshot through the renderer so secondary tiles snap back alongside
the primary. Without this, secondary tiles would stay on whatever
replay frame they last rendered until the next live frame from each
source arrives.

### 6.10 Plays + Replay Play (Phase 7.H)

`PlayManager` owns the in-memory currently-open-play pointer and
persists boundary transitions to the `plays` SQLite table. Lifecycle
hooks fire from the Qt main thread:

- `start_game(session_id, game_subdir, start_session_time_ns)` —
  opens Play #1 (or `max+1` on Phase 7.D resume).
- `mark_next_play(now_session_time_ns)` — closes the current play,
  opens the next.
- `stop_game(end_session_time_ns)` — closes the current play.

Plays are operator-scoped (one sequence per game across all feeds),
not feed-scoped. The current play number is carried on
`UiState.current_play_number` / `PlaybackOverlayInfo.current_play_number`
and renders as `Play #N` on the diagnostic status bar
(`StatusBarWidget`, gated by `[ui] show_diagnostics`). It is no longer
drawn over the video — all on-feed chrome was removed (see §11.5).

The "Replay Play" transport seeks to the currently-open play's
`start_session_time_ns` (clamped defensively to the per-game replay
scope's earliest). Phase 8.D writes one
`<date>_<time>_game<N>_plays.json` sidecar per game during
post-session processing.

---

## 7. Recovery model

### 7.1 Dirty session detection

`session_recovery.mark_dirty_sessions` runs at app launch (before any
new session is created). Walks `<sessions_root>/session_*/session.json`.
A manifest with `state ∈ {recording, stopped}` and missing
`finalized_at` is rewritten in place (atomic `tmp + replace`) with
`state = "dirty"`. Idempotent: re-runs are no-ops.

Direct manifest write (not through the `SessionState` machine) is
deliberate — instantiating a live `SessionManifest` per session just
to mutate a JSON file would be wasteful, and there's no live machine
for a closed session anyway.

### 7.2 Segment validation + quarantine

`session_recovery.validate_session_segments` walks
`recording/` recursively (handles both legacy flat and per-game
nested layouts via `rglob`), feeds each `segment_*.{mkv,mov}` through
a `SegmentValidator` (default uses `cv2.VideoCapture`), and
reconciles against SQLite:

- **Valid file + matching `complete` DB row** → no action.
- **Invalid file + matching DB row** → move to `quarantine/`,
  update DB row → `quarantined`, point `file_path` at new location.
  Quarantine collisions get a `.recovered_NNN.` suffix so re-runs
  don't lose data.
- **Valid file + no DB row** → insert as `dirty` with synthetic PTS
  metadata (see §7.4 below).

Files not matching the `segment_NNNNN.(mkv|mov)` pattern are skipped
(zero-byte files, leftover tooling output, etc.).

**Mid-session validation (Phase 10.E).** While recording, each
finalized segment is also checked by the feed's `SegmentValidatorWorker`
(`app/core/segment_validator_worker.py`) with the same validator; a
failure quarantines the file, marks the row `quarantined`, evicts it
from the `SegmentIndex` (replay then holds the previous frame across the
hole) and emits `segment_quarantined_runtime`. Timing matters: with
`async-finalize`, a fragment's matroskamux trailer is still being written
after the next fragment opens, and a check at that instant fails on good
files. A segment is therefore only indexed and submitted once
splitmuxsink has reported its file closed (`splitmuxsink-fragment-closed`
on the bus thread), or once splitmuxsink / the pipeline is at NULL in
`disable_file_recording` and `stop_all` (§5.9). The worker also
re-checks a failed file once, after `retry_delay_seconds` (1s), before
quarantining it.

### 7.3 Resume continuation (Phase 7.D)

When the operator picks Resume in the §11.4 dialog:

1. `SessionManager.adopt_session(session_id)` loads existing
   `SessionPaths` and starts the `SessionState` machine at `DIRTY`,
   then immediately drives `DIRTY → CREATED`.
2. The coordinator's `initialize(resume_session_id=...)` rebuilds the
   `SegmentIndex` from SQLite via `load_segment_index_for_session`
   (`complete` and `dirty` rows only — quarantined / corrupt are
   excluded so they never surface in replay).
3. `_setup_resume_continuation(session_paths)` runs:
   - Walks `<recording>/` for the highest `game_NNN/` folder.
   - Filters loaded segments to that folder by path-component match
     (`Path.parts` inspection, not substring — avoids the
     `game_001 ⊂ game_0011` trap).
   - Computes `min(start_session_time_ns)` and
     `max(end_session_time_ns)` across them.
   - Calls `session_clock.rebase(latest_end + 1ms)` so post-resume
     session-time values don't overlap pre-crash ones.
   - Stashes `_ResumeContinuation(game_subdir, game_start_session_time_ns)`.
4. `PlayManager.auto_close_open_plays_for_session` closes any plays
   with NULL `end_session_time_ns` at the latest finalized segment's
   end, sets `auto_closed_on_crash = TRUE`.
5. The first `toggle_long_session_recording` Start press consumes the
   continuation: reuses `continuation.game_subdir` (no new game
   folder), sets the per-game filter to `game_start_session_time_ns`
   (so pre-crash segments stay visible), then clears
   `_resume_continuation`. Subsequent Stop/Start cycles in the
   resumed run behave normally.

`SessionClock.rebase()` is safe **only before** any buffer has been
processed by the new clock — calling it after the first segment's
first-buffer probe would corrupt that segment's
`start_session_time_ns`.

### 7.4 Recovery edge cases

**cv2 fallback policy.** `_default_segment_validator` returns
`is_valid=True` when cv2 isn't importable, so a stripped-down install
(or a future deployment that drops the cv2 dependency) doesn't
quarantine real recordings on every launch. Future contributors
considering a "stricter default" should account for that — the
existing default is deliberate.

**Recovered "dirty" segments have synthetic PTS.** The original
splitmuxsink-assigned PTS is gone after a crash (only held in memory by
the segment bookkeeper until splitmuxsink reports the file closed —
that didn't happen). `_build_dirty_segment` synthesizes
`start_pts_ns=0`, `duration_ns=cv2_duration`. Replay queries comparing
pre-crash and post-resume segments on the same feed mis-rank by PTS;
session-time queries are unaffected because session-time fields are
NULL on these rows, which silently excludes them (see §8.2).

**`find_next_fragment_index` consults BOTH disk AND DB.** Specifically
covers the §11.4 quarantined-tail edge case: file is gone from disk,
but the DB row at the original `fragment_index` is still present.
Without the DB consultation, the post-resume Start could pick a
`fragment_index` that filename-collides with the DB row's `file_path`.

**Resume offered only for the most recent dirty session.** The dialog
iterates dirty sessions in directory-sorted order; only `dirty[-1]`
is offered the Resume button. Older dirty sessions get only Finalize
and Discard. Reason: only one game folder can be the next-Start
target, the per-game replay filter takes one anchor, the clock
rebase takes one point. See `r3_app_architecture.md` §11.4.

**Resume manifest write happens twice.** `resolve_dirty_session(RESUME)`
writes `state = "created"` directly to the JSON, then
`SessionManager.adopt_session` runs the `DIRTY → CREATED` transition
through the state machine, which writes the same `created` state
again. Briefly inconsistent on disk (the first write is bypassing the
machine), but the second write is correct.

---

## 8. Schema evolution

The SQLite schema has migrated over time. Two facts matter for any
future migration:

### 8.1 Phase 7.F UNIQUE constraint migration

The `segments` table originally had `UNIQUE(session_id, feed_id,
fragment_index)`. Phase 7.B-ext made `fragment_index` reset per
game, and the per-game folder layout was added — so two games per
session shared a `fragment_index` and the constraint started silently
dropping segments after the first game's last fragment.

Phase 7.F replaced the constraint with `UNIQUE(file_path)`. The
migration in `MetadataDb._migrate_segments_unique_constraint_locked`
detects the legacy schema by substring-matching the stored CREATE
statement, then performs the rename + recreate + copy + drop dance
inside a transaction. Idempotent on already-migrated DBs.

### 8.2 Pre-5.A rows (NULL session-time fields)

Slice 5.A added `start_session_time_ns`, `end_session_time_ns`, and
`pts_to_session_offset_ns` to the `Segment` row. Rows created before
5.A have NULL values for these fields.

`SegmentIndex`'s session-time queries (`segments_overlapping_session_time`,
`feeds_with_coverage_at`, `earliest_session_time`,
`latest_replayable_session_time`, `cross_feed_session_time_range`)
**silently exclude** any segment whose session-time fields are NULL.
This is by design: pre-5.A rows predate the SessionClock origin so
they can't be safely placed on the session timeline.

PTS-time queries continue to work for those rows. The `Segment`
dataclass itself remains the same shape — the migration was additive,
not a schema change.

Practical implication: if you adopt a session created on a pre-5.A
build, its segments won't appear in any session-time replay. The
operator can still play them back via the older PTS-time path
(`RecordingSegmentReplayStore.resolve`), but `nearest_frame_location`
and the multi-feed render loop will skip them.

---

## 9. Storage layout

Mirrors `r3_app_architecture.md` §6.2 — that section is the
canonical reference. Quick visual:

```
<base_data_dir>/
  metadata.db                    # shared across every session
  sessions/
    session_001/
      session.json               # SessionState manifest
      logs/
        health_events.jsonl
      recording/
        game_001/                # one subdir per Start/Stop cycle
          ndi_main/
            segment_00000.mkv
            ...
        game_002/
          ndi_main/
            segment_00000.mkv
      processed/                 # post-session processor output (flat)
        2026-11-28_1900_game1_Main_Cam.mp4     # <date>_<time>_game<N>_<camera>.mp4
        2026-11-28_1900_game1_plays.json       # one per game, beside its MP4s
        2026-11-28_1900_game2_Main_Cam.mp4
        2026-11-28_1900_game2_plays.json
      quarantine/                # created on demand by recovery
        ndi_main/
          segment_00007.mkv
```

Key invariants (from §6.2.1):

- `session_NNN` is allocated at app launch via `FileManager.get_next_session_id`
  (`max(NNN) + 1`). One session per app run.
- `metadata.db` lives at the base level, not inside each session, so
  the post-session processor can address every session through one
  SQLite file.
- `recording/<game_NNN>/<feed_id>/segment_NNNNN.mkv` — `fragment_index`
  resets per game, per-game folder isolation prevents cross-game
  filename collisions.
- `quarantine/` is created lazily by the recovery scan only when
  something needs quarantining.
- `logs/` is created up front by `FileManager.create_session_paths`.
- `processed/` is created by the post-session processor; not present
  during recording. There is no per-game folder: the date, time and
  game number are in each filename, taken from the `match` block of
  `session.json` (falling back to the session's creation time), and the
  camera part is the manifest's `short_name` (or the feed id).
  `mp4_encode.mp4_output_path` / `plays_sidecar_path` are the only
  places that build these names.
- A `*.partial.mp4` only exists while an encode is running; the final
  name appears by atomic rename after the output's length has been
  checked against the segments, so any non-empty `.mp4` is complete.
- `.processing.lock` (PID inside) is shared by the in-app processor,
  `post_session_processor` and `mp4_encode`; a lock whose PID is dead
  is reclaimed.

---

## 10. Observability surfaces

### 10.1 TelemetryHub

Per-feed runtime counters (`source_fps`, `preview_fps`, `recording_fps`,
`dropped_per_sec`, `python_frames_per_sec`, `pipeline_mode`, queue
depths). Emits a 1Hz log line per feed plus health-event side effects:
`feed_lost` after 3 consecutive zero-source-fps samples (the threshold
constant `FEED_LOST_ZERO_SAMPLES = 3`), `disk_low` below 5% free
(`DISK_LOW_FRACTION = 0.05`), paired `feed_recovered` / `disk_recovered`
on recovery.

`register_queue_depth_sampler` runs `PipelineManager.sample_queue_depths`
once per tick; sustained record saturation drives `RecordingState
RECORDING_ERROR` and sustained preview saturation drives
`FeedState DEGRADED` (slice 3.B).

For native (NDI) feeds, `source_fps` is ticked by a probe on the
ingest `videorate`'s sink pad (`PipelineManager._on_ingest_frame_probe`,
which also re-times the frame, section 5.1)
— i.e. the sender's real rate, ahead of rate conversion and the tee.
It used to be ticked on the preview branch past the leaky preview
queue, which made it identical to `preview_fps`. `python_push` feeds
still tick it at the preview appsink.
`register_rate_conversion_sampler` runs
`PipelineManager.sample_rate_conversion` once per tick to turn the
ingest `videorate`'s cumulative `drop` / `duplicate` counters into
`rate_dropped_per_sec` / `rate_duplicated_per_sec` (logged as
`vrate_drop_per_s` / `vrate_dup_per_s`). A healthy `source_fps` with
sustained duplicates means the sender's PTS are uneven — the
signature of the `ndisrc` `timestamp-mode` problem in
[NDI_LOW_FPS_INVESTIGATION.md](NDI_LOW_FPS_INVESTIGATION.md). The
mode is per-feed (`[[feeds]] ndi_timestamp_mode`, default
`receive-time-vs-timestamp` via `NDIReceiver`).

`FeedMetrics.tick_source` also records the time between ingest frames.
The 1Hz line ends with `src_age_ms` (how long since the last frame; grows
by ~1000 per tick during a stall, -1 before the first frame) and
`src_gap_max_ms` (longest gap in the last ~2 s; the first line after a
stall ends reports the stall's full length). `source_fps` is a 5 s
average and smears a stall's start; these do not.

**Network diagnostics.** `app/core/network_diagnostics.py`, attached with
`TelemetryHub.set_network_diagnostics` and started / stopped by the hub's
own `start()` / `stop()`, samples on background threads (the Qt thread
only reads results under a lock): NIC rate, discards, errors, TCP
retransmits and UDP errors from `netstat`; a long-running `ping` child
per NDI sender, aimed at the machine name in the NDI source name;
adapter link speed from `Get-NetAdapter`. It must not touch NDI itself
(a second NDI context in the process made the app hang at exit, see
NETWORK_DIAGNOSTICS.md). It logs
`net ...` lines and, when the hub declares a feed lost, one
`feed_lost diagnostics` WARNING that joins the pipeline side (`src_age_ms`,
recording queue) with the network side (`context_for`), which is how an
"packets stopped" outage is told from an "ingest thread blocked" one
([NDI_OPEN_BUGS.md](NDI_OPEN_BUGS.md) §1). Settings: `[diagnostics]`.
Everything is stdlib plus child processes: `ctypes` is not guaranteed to
load on the target PCs. How to read the output:
[NETWORK_DIAGNOSTICS.md](NETWORK_DIAGNOSTICS.md).

**Invariants worth knowing before refactoring the hub:**

- **Qt-decoupled.** `start(periodic_registrar)` accepts a callable —
  production passes `_qt_periodic_registrar` (QTimer-backed) and tests
  drive `_log_all_snapshots` / `_log_disk_snapshot` directly without
  an event loop. Adding a Qt dependency to the hub would break unit
  tests that don't run an `QApplication`.
- **Saturation evaluation requires a 2-tick streak.** Single-tick
  spikes don't flap state (operator focusing/unfocusing windows,
  transient stalls). Threshold: 75% queue utilization, hardcoded.
  The `RECORDING → RECORDING_ERROR` transition only fires when
  currently `RECORDING` so a transient saturation during startup
  can't trip the error path.
- **Disk write-rate is volume-wide, not app-specific.** Computed
  from `shutil.disk_usage(path).free` deltas between samples, so it
  captures all writes to the underlying volume — including unrelated
  processes. The framing was "is the disk too slow?", not "how much
  is this app writing?".
- **`feed_recovered` has two emission paths.** (a) The `on_enter`
  hook on the `FeedState` machine itself (production path); (b) a
  legacy path inside `_evaluate_feed_health` for hubs without a
  registered state machine (tests/tooling that exercise the hub
  directly). Future code must avoid emitting `feed_recovered` from a
  third location — duplicate events would double-clear the dedup
  flag.

### 10.2 health_events.jsonl

`<session>/logs/health_events.jsonl` — append-only, one JSON object per
line. Schema in `r3_app_architecture.md` §14.6. `HealthEventLog` is
process-wide and thread-safe. Categories in active use:

- `feed_lost` / `feed_recovered`
- `disk_low` / `disk_recovered`
- `recording_started` / `recording_stopped` / `recording_error`
- `recording_branch_saturated` / `preview_branch_saturated`
- `recording_behind` / `recording_backpressure` (see "Recording backlog" below)
- `audio_missing`
- `disk_budget_warn` / `disk_budget_over`
- `session_dirty` / `session_finalized`
- `invalid_transition` (state-machine consistency check)

**Recording backlog (`telemetry.py`).** The recording queue is non-leaky and holds
at most one segment (4 s by default, its *time* limit; 256 buffers is never
reached at 30 fps). When it fills, the shared tee blocks, and the ingest probe
(in the same blocked path) reads zero, which used to look like a lost source and
got the feed rebuilt (the rebuild adds load, so one hiccup could snowball).
Each telemetry sample now also carries the queue's time level
(`FeedMetricsSnapshot.record_backlog_seconds`, `record_backlog_fraction`; logged
as `qrec_s=`), and:

- `recording_behind` (WARNING, banner "Recording behind live") opens after 2
  samples with >= 1.0 s of video waiting in the queue and clears after 2 samples
  under 0.5 s; `recording_backpressure` (ERROR, banner "Recording can't keep up
  - live video may stall") opens when the queue is >= 90% of its window. Neither
  touches any state machine (the older `recording_branch_saturated` rule, which
  counts buffers and cannot trip at 4 s / 30 fps, is unchanged). Both are only
  raised while `RecordingState` is `RECORDING`.
- A zero-ingest stall of 3 samples is **held, not declared lost,** while the
  recording queue is >= 90% full and the recording branch is still producing
  frames (`_decide_zero_ingest`). The feed is declared lost only if the queue is
  not full (nothing is blocking, so the source really stopped), or the queue is
  full and nothing has been recorded for 15 samples (the branch is wedged).

**De-duplication via `has_open_event` / `clear_open_event`.** The
`record_health_event(...)` API does NOT auto-deduplicate; producers
must check `has_open_event(category=..., feed_id=...)` before emitting,
and `clear_open_event(...)` when the condition recovers. The pattern is:

```python
if not log.has_open_event(category="feed_lost", feed_id=fid):
    log.record(severity=WARNING, category="feed_lost", ...)
# ... later, on recovery:
log.record(severity=INFO, category="feed_recovered", ...)
log.clear_open_event(category="feed_lost", feed_id=fid)
```

Used by `feed_lost` / `recording_branch_saturated` / `disk_low` /
`session_dirty` / `recording_error`. Categories that fire as one-off
informational events (`recording_started`, `recording_stopped`,
`session_finalized`, `invalid_transition`) skip the dedup pattern.

### 10.3 Bus logging

`app/media/gst_bus_log.py`. Every GStreamer bus message is logged with
`feed_id` + `pipeline_role` (`live` after Phase 4.D — the legacy
`replay` and `replay-audio` roles are gone). Filter is
`ERROR | WARNING | INFO | EOS | QOS`.

### 10.4 Diagnostics widget

Operator-window only. Shows per-feed FPS / drops/sec / pipeline_mode /
queue gauges, a transitional pipeline banner when any feed runs
`python_push` (escalates to high-contrast warning when
`[app] app_mode = "production"`), the disk-budget readout, and the
latest-replayable surface.

### 10.5 Latency samplers

`replay_seek` (operator-initiated lookups via the replay store) and
`segment_write_video` / `segment_write_audio` (hot-path writes). Counts
+ avg + p95 + max per tick. Wired through `LatencyRegistry`.

**Adding a new measurement** is a one-liner via `time_block(name)`:

```python
from app.core.telemetry import time_block

with time_block("my_op"):
    do_the_thing()
```

The contextmanager records into the module-level `_LATENCY_REGISTRY`
singleton. The hub's 1Hz log emitter pulls every named sampler that
has at least one sample in its trailing window. No registration step
is needed — first `time_block(name)` call creates the sampler.

---

## 11. UI invariants (referee + operator windows)

### 11.1 Two output channels

Referee and operator windows each have their own `PlaybackController`,
`MultiFeedOutputRenderer`, and `MainWindow`. The operator window is
`live_only` (locked to LIVE, used by the operator who runs Start/Stop
+ Next Play and watches the feed continuously); only the referee
window has pause / replay / slow / jump-to-live / Replay Play (used
occasionally by a referee to review a play). Long recording continues
regardless of what either window is showing.

### 11.2 Native preview path (slice 3.A.3 retry)

NATIVE-mode sources (NDI) feed `d3d11videosink` directly into each
`VideoWidget._live_surface` child window — no `appsink → MediaFrame
→ QImage` hop on the live path. Replay still goes through
`SegmentDecoder → display_frame → QLabel`;
`VideoWidget.set_video_surface_visible(enabled, live=...)` flips the
`QStackedLayout` between `_live_surface` (LIVE) and `_frame_label`
(REPLAY/PAUSED). `display_frame()` itself auto-flips to QLabel in
native mode for the same reason.

`[app] force_python_push_preview = true` is the escape hatch — falls
back to the qimage path even for NATIVE sources, useful if d3d11
misbehaves on local hardware. Cost: preview stays Python-bound
(~720p ceiling).

### 11.3 Long recording is opt-in

Sessions are created on app launch, but recording on disk only starts
when the operator presses "Start game recording"
(`ApplicationCoordinator.toggle_long_session_recording`). Until then,
recording branches drain into the no-op record-side appsink (so the
tee never back-pressures) and no segment files are created.

### 11.4 Status bar replay surface (Phase 7.B)

When `replay_available` is True, the status bar reads
`Replay covers M:SS – M:SS (latest finalized −Ns)`. When False, it
reads `Replay not yet available — first segment finalizing` (during
the first segment's lifetime) or `Replay unavailable: start game
recording first` (between games).

### 11.5 No chrome over the video feed

Nothing is drawn on top of the live/replay video tiles in either
window. A `VideoWidget` shows the feed (or a full-surface placeholder
when there is no video) and nothing else; `MultiFeedVideoPanel` keeps
only the per-tile title label *outside* the video area. A later
cleanup removed every on-feed overlay that earlier phases had added:

- the panel-level playback-status pill (mode / `Play #N` /
  behind-live / rate),
- the per-tile "Display NNN×NNN px" resolution chip,
- the per-tile amber "FROZEN" badge (Phase 6),
- the floating `RefereePlayBadge` (referee) and `OperatorStatusOverlay`
  (operator) play/clip counters,
- the `build_playback_overlay_lines` formatter that fed them.

The underlying data still flows on `UiState` /
`PlaybackOverlayInfo` (play number, `seconds_behind_live`, rate,
`feeds_in_freeze_frame`) and drives off-feed surfaces instead: the
camera-ribbon selector label keeps the play/clip numbers, the referee
Pause/Play button label reads the rate, and the diagnostic
`StatusBarWidget` (when `[ui] show_diagnostics`) shows the status
strip. `is_freeze` still selects the clamped freeze frame to render
(§6.2) — only its badge was removed.

`SegmentReplayLocation.is_freeze=True` for the three §8.6.1 clamping
branches (before-earliest / after-latest / in-gap), `False` for exact
coverage.

### 11.5.1 Control rail and video fit

Both windows put every control in one fixed-width column down the
right edge (`MainWindow._build_control_rail`), so the video panel gets
the window's full height. This departs from
[`window-layouts.pdf`](window-layouts.pdf) page 2, whose bottom strip
was thin because it held only a slider: the referee transport is now
nine rows of buttons, which would be a large height cost there. For a 16:9
grid on a roughly 16:9 monitor, height is the limiting dimension, so
the first ~125px of a side rail on a maximized 1080p window is free
while any bottom strip costs picture size immediately. The one case
that goes the other way is exactly two feeds on a large window: two
pictures don't fill a 16:9 panel, so a bottom strip would cost nothing
while the rail does.

Transient messages render in the rail (`TransientStatusLabel`, still
held as `MainWindow._status_bar`) rather than in a `QStatusBar`, for
the same reason.

`MultiFeedVideoPanel` picks its column count with `best_grid_columns`,
which scores each candidate by the 16:9 picture that fits in its cell.
It re-runs on resize as well as on camera show/hide, so a change in
window shape can reflow the grid. Reflows must not hide cells that stay
in the grid (that would flash the native d3d11 surface), and the frame
`QLabel` has an `Ignored` size policy because a pixmap otherwise sets
its minimum size, which would stop a tile from shrinking and let a
reflow push the window wider than the screen.

### 11.5.2 Button press feedback

Every button in the rail is a `ControlButton`
(`app/ui/control_button.py`). Two states sit on top of the stock
pressed look:

- **Flash** (amber, `FLASH_MS`): starts on `pressed`, so a press is
  acknowledged even when the click is instantaneous, when the click
  handler blocks the UI thread, or when the press disables the button
  (Challenge). End Game calls `flash()` again after its confirm modal,
  because the stop that follows blocks the UI thread for over a second.
  The seek bar's handle uses the same color while it is dragged.
- **Active** (blue): a latched highlight set from `UiState` in
  `_render_state`, never from the click, so it shows what the
  controller did rather than what the button assumed. Current
  playback rate, running inch rate, open time-out / challenge clip,
  marked clip (`UiState.current_clip_marked`), and visible camera feeds.

QSS rule order in `control_button_style` is load-bearing; see its
docstring. `_render_state` runs at up to 25 Hz, so `set_tone` and
`set_active` no-op when unchanged rather than re-polishing on each tick.

#### 11.5.3 Zoom and pan (referee window)

Each referee tile holds its own `FeedView`: a zoom factor plus the
source point at the middle of the tile, normalized to the picture.
`MultiFeedVideoPanel.enable_zoom_pan` turns it on; the operator window
never calls it. The zoom level shows in the tile's title because nothing
may be drawn over the video.

Inputs, all landing on the same `FeedView` through `feed_view.py`:

- **Mouse:** Ctrl+wheel zooms about the cursor, 1.25x a notch; a left
  drag pans once zoomed.
- **Touch:** two fingers pinch to zoom and pan in one gesture (the
  picture under the fingers follows them: `pinched`); one finger pans a
  zoomed tile. `VideoWidget.enable_zoom_pan` sets `WA_AcceptTouchEvents`,
  and touch is handled in `event()` because `QWidget` has no touch
  handler. Each event is read from the fingers' `lastPosition`, so no
  gesture state is kept. A finger landing is skipped as a baseline, and
  lifting one finger carries on as a one-finger pan with no jump.
  Rotation is ignored.
- **Windows sends a mouse press and drag with every touch** (source
  `MouseEventSynthesizedBySystem`). The mouse handlers ignore those, or a
  touch pan would apply twice.

**Zoom limit.** `MAX_ZOOM` is 8x on every tile. The native sink draws a
zoomed picture into a swapchain as large as the *whole* zoomed picture
(see the render rectangle notes below), and one surface has a ceiling:
`MAX_SURFACE_PIXELS` (9288x5224, the surface measured below) and Direct3D
11's 16384-pixel texture limit. `surface_zoom(tile)` is the zoom a tile
reaches that way: about 4x for a 2300x1300 tile, 7x for a tile of
1300x720, 8x and more for anything smaller.

Past that, `native_view` crops the frame **before** the sink, so the
rectangle only has to cover what is left. `PipelineManager` puts a
`videocrop` ahead of the referee window's sink (only that window zooms),
and the crop keeps a half or a quarter of the frame (`CROP_LEVELS`
1/2/4), which the render rectangle then draws at the remaining zoom. The
result is pixel-for-pixel what one big surface would show (checked on the
real sink: 100% of sampled pixels equal), with a surface that stays
bounded however far the zoom goes.

- The crop's *size* is one of three levels and changes only when the zoom
  leaves the current level's range, because changing it makes the sink
  renegotiate caps (a swapchain rebuild). Its *position* may slide freely:
  measured, 200 slides cause no renegotiation. The plan also keeps the
  current crop while the visible part stays inside it, so a pan moves the
  crop only now and then (an 8x pan across the whole frame changes it a
  handful of times, not on every step).
- The crop is `(left, top, right, bottom)` source pixels, rounded to even
  numbers (subsampled colour needs them). It is computed from the frame
  size, which `enable_zoom_pan(aspect, source_size)` is given as
  `target_frame_width x target_frame_height`: the native NDI chain pins
  the preview frame to exactly that.
- `VideoWidget` sends `native_crop_changed` ahead of
  `native_render_rect_changed` and only when the crop differs, so the
  rectangle always goes with the crop it was planned for. Nothing is
  atomic between the two, so a crop change can show one transitional
  frame. At crop `(0, 0, 0, 0)` `videocrop` is passthrough, so a tile that
  never needs it pays nothing, and a never-zoomed tile still sends
  nothing and keeps the sink's auto-sizing.
- `PipelineManager.set_native_preview_crop` stores the crop, and the
  branch builder re-applies it, so a branch rebuilt by a reconnect keeps
  it. `videocrop` refuses left + right (or top + bottom) at or over the
  frame, so each pair is set shrinking-side first.
- A tile with no frame size (no `source_size`) can't crop, and its limit
  is `surface_zoom`. A tile too big for the crop levels to hand over to
  each other (`surface_zoom` under 2, about 4600 px wide) is held to
  `surface_zoom` too.
- If a crop can't both hold everything the tile shows and fit the surface
  (a very tall letterboxed tile), the plan shows everything and lets the
  surface exceed the budget rather than cut visible picture off.
- Replay obeys the same limit, since one view serves live and replay. A
  view set on a small tile is kept as the referee set it, and shown capped
  on a tile that can't draw it; `VideoWidget._announce_zoom` reports the
  zoom actually drawn so the title never overstates it.

The view belongs to `VideoWidget`, which outlives a camera being hidden
on the ribbon and every live/replay switch. Normalizing it to the source
is what lets it survive a resize or grid reflow. `app/ui/feed_view.py` is
the pure geometry.

`VideoWidget._view` is what the referee set, and it is never rewritten
to fit the tile. Hiding other feeds can leave a tile the wrong shape to
show a view, so drawing uses a fitted copy (`_shown_view`) and the view
comes back intact with the tile.

The same view reaches the screen two ways:

- **Replay / python_push:** `_scaled_display_pixmap` crops the frame.
  Replay frames are full resolution, so the crop shows real detail.
- **Native live:** `PipelineManager.set_native_preview_render_rectangle`
  draws the d3d11 sink into a rectangle larger than its window, and the
  window clips it. Nothing upstream of the sink changes and there is no
  per-frame Python. Each change costs about 1 ms.

Native render rectangle behavior, measured on `d3d11videosink`
(GStreamer 1.28):

- Mouse input reaches Qt over the surface: the sink's child window is
  transparent to hit-testing. `QTest` events skip this routing, so it
  needs real Win32 input to verify.
- The GstVideoOverlay reset value `(-1, -1, -1, -1)` **blanks the
  picture.** An explicit rectangle also stops the sink tracking its
  window, so a tile that has ever been zoomed sends a rectangle on every
  resize, for good. `_native_rect_engaged` tracks this. A tile that has
  never been zoomed sends none and keeps the sink's auto-sizing.
- The rectangle survives hide/show, and one set before PLAYING takes
  effect. `PipelineManager` stores it and re-applies it on bind, so a
  sink rebuilt by a reconnect keeps the view.
- Oversizing the native child *widget* instead renders wrongly.
- The swapchain is as large as the rectangle. 4x of a maximized single
  tile is a 9288x5224 surface, which is the most any tile asks for
  (`MAX_SURFACE_PIXELS`); `native_view` crops the frame to stay under it.
- A bare `d3d11videosink` on the dev laptop (Iris Xe) survived rectangles up
  to 16000x8992, using about 1.2 GB of shared GPU memory (about 8 bytes a
  pixel). At 17000 wide it fails with "Internal data stream error": the
  16384 limit. That is why a large tile can't reach 8x by rectangle alone.

### 11.6 Referee step + inch transport

`PlaybackController.step_frames` is a pure seek-and-pause primitive: it
always lands in PAUSED and clamps to the replayable range and the
challenge fence (§14.D clip bounds). After the range clamp it snaps the
target onto the nearest recorded frame of the first feed that has one
there (`_snap_to_recorded_frame_locked`), so a run of steps can't drift
off the frames: `frame_period_ns` is a whole number of ns and the
recorded period usually isn't (29.97 fps = 33,366,700.03 ns). Every step
then moves exactly one frame on every feed, across segment seams too
(`REPLAY_SEAM_GLITCH.md` §9). Older rows aren't snapped.

**Inch controls.** `InchControlsWidget` (it replaced the jog wheel) has
two columns of buttons, backward on the left and forward on the right,
at 2, 3, 5, 8 and 10 frames per second. Each label adds the speed
that works out to, 1/round(`target_fps`/N), painted fainter
(`InchButton`). A button calls
`start_inching(±N)`: one frame is stepped at once, then one more every
1/N s from `_inch_timer`, with the same arithmetic as a step
(`_step_target_locked`). Ticks decode on the replay workers, like
free-running replay (§6). While it runs, the mode is REPLAY /
SLOW_MOTION with a playback rate of 0, and
`UiState.inch_frames_per_second` carries the signed rate (it lights the
button and makes Play/Pause read "Pause").

- It ends when any other transport action takes over. All of them start
  or stop the replay clock, and both of those call `_stop_inch_locked`,
  so a new transport method gets this by using the clock helpers. A
  challenge ending, End Game, a lost source and `shutdown` end it too.
  Showing or hiding a camera and zoom/pan do not.
- It holds paused at the end of the play in its direction of travel (the
  start of the play or of the recording going backward).
- The live edge is not an end: going forward past the newest finalized
  segment, it waits there for the next one.

**Auto-pause / resume policy.** `step_frames` itself never resumes,
but two gesture wrappers apply a configurable policy (defaults shown,
all under `[replay]`):

- **Seek bar** (`jog_wheel_resume_after_release`, default `true`; the
  key keeps its name from the removed jog wheel): `begin_jog()` captures
  the playback rate at press; `end_jog()` resumes at that rate on
  release (slow-mo is preserved; a pause, or inching, stays stopped).
  `false` keeps it paused.
- **Step buttons** (`step_button_resume_after_click`, default `false`):
  `step_frames_button()` captures the pre-click rate, steps, and stays
  paused by default; `true` resumes at the pre-click rate.
- **Clip-start hold** (`hold_paused_at_clip_start`, default `true`):
  overrides both of the above — when a seek or step lands the playhead
  at the start of the clip (the challenge fence's lower edge, else
  start-of-recording), it holds paused regardless.

`_resume_or_hold` centralizes the decision and only resumes when the
gesture actually left the controller in PAUSED, so a rejected or
degraded step never spuriously starts playback. The Rewind button is
unaffected — it already pauses when it crosses the clip-start fence.

**Review seek bar.** `ReviewSeekBar` sits under the video panel and
spans the clip under review: `UiState.review_range_ns` is the challenge
fence with its open end resolved, and `playback_position_ns` is the
replay clock. The Phase 14.C `ScrubberSlider` it follows ran the whole
replayable range, where most of the bar would be behind the fence. Same
challenge gate as the buttons. It stays on screen, greyed, outside a
challenge, because showing it on demand would resize the feeds at the
moment a challenge opens.

A press drives `seek_to_session_time` between
`begin_jog` and `end_jog`, so a seek pauses under the hand and resumes per
`jog_wheel_resume_after_release`. A seek renders every feed synchronously
on the UI thread (about 180 ms at four 1080p feeds), so mouse moves only
record the handle position and a 33 ms timer seeks to the latest one.
The seek clamps to what is replayable, so close to the live edge the
handle can snap back from the clip's end until the last segment
finalizes.

### 11.7 PlaybackController still leans on the primary feed

Some replay paths still center the primary feed (`_primary_runtime`,
`_primary_feed_id`) — `on_live_sample` only updates the overlay state
for the primary, the source-name surface is single-feed, etc. The
multi-feed render loop (Phase 5.C) is correct, but a few transport
edge cases haven't been fully de-primary'd. Not load-bearing for
current behavior; on the architecture-doc "Still open" list.

---

## 12. Layer map

- **`app/config/`** — `AppSettings` dataclass + TOML loader. `[source]`
  legacy single-feed, `[[feeds]]` multi-feed. See
  `r3_app_architecture.md` §13 for the shipped TOML schema.
  `prematch_config.py` — match details and camera layout data classes and
  their two app-owned config files (`match_details.toml`,
  `camera_layout.toml`); standard library only. See `PREMATCH.md`.
  `challenge_options.py` — the `[challenge]` category / outcome lists and
  their limits (40 / 15). See `CHALLENGES.md`.
- **`app/core/`**
  - `application_coordinator.py` — coordinator, recovery flow,
    Phase 7.D continuation.
  - `feed_registry.py` — `FeedDefinition` / `FeedRegistry`;
    `apply_camera_layout` layers the pre-match short names and order.
  - `challenge_manager.py` — the open challenge's timer + validation and
    the `<session>/challenges.json` store (no database). Independent of
    `ClipManager`; see `CHALLENGES.md`.
  - `playback_controller.py` — per-output transport, replay clock,
    multi-feed render. Replay-state machine lives here; one per
    operator output.
  - `app_state.py` — `UiState` dataclass (every per-output controller
    holds one).
  - `application_state.py` — top-level `AppState` enum + aggregator.
  - `feed_state.py` / `recording_state.py` / `replay_state.py` /
    `session_state.py` — the four authoritative state machines.
  - `state_machine.py` — generic `StateMachine[E]` framework that
    rejects illegal transitions and emits an `invalid_transition`
    health event.
  - `session_clock.py` — monotonic-anchored session clock,
    `now_session_time_ns()` + `rebase()` (Phase 7.D).
  - `play_manager.py` — `PlayManager` (currently-open-play pointer +
    `plays` SQLite owner).
  - `disk_budget.py` — Phase 7.A startup throughput estimator.
  - `health_events.py` — `HealthEventLog` (JSONL persistence).
  - `telemetry.py` — `TelemetryHub`, `FeedMetrics`, `RateCounter`,
    `LatencySampler`, `LatencyRegistry`, `DiskSampler`.
  - `signals.py` — Qt signal carriers.
  - `models.py` — `MediaFrame`, `AudioChunk`, `Segment`, `Play`,
    `ExportArtifact`, `SessionPaths`, `FeedPaths`, `PlaybackMode`,
    `FrameOverlayInfo`, `PlaybackOverlayInfo`, `IngestTelemetry`.
- **`app/media/`**
  - `pipeline_manager.py` — the GStreamer graph owner. By far the
    most invariant-dense file; see GSTREAMER_INVARIANTS.md and §5
    above.
  - `feed_runtime.py` — bundles source + pipeline + preview output.
  - `source_interface.py` / `source_factory.py` — pluggable ingest.
  - `ndi_receiver.py` — native NDI source bin (Phase 3.A.2).
  - `test_source.py` — synthetic dev fallback (python_push only).
  - `recording_manager.py` — `RecordingState` machine owner.
  - `output_renderer.py` — `OutputRenderer`,
    `MultiFeedOutputRenderer`, routes by `frame.feed_id`.
  - `preview_output.py` — per-feed preview-side ingest sink.
  - `replay_frame_worker.py` — per-feed latest-wins worker thread for
    free-running replay frames.
  - `segment_decoder.py` — replay frame decoder: direct JPEG decode via the
    mkv block index, `cv2.VideoCapture` as the fallback.
  - `mkv_timestamps.py` — mkv block-header walker: frame timestamps and
    byte positions (`read_video_frame_index`).
  - `frame_overlay.py` — overlay drawing for python_push frames.
  - `gst_bus_log.py` / `gst_ingest_telemetry.py` — observability
    helpers.
- **`app/storage/`**
  - `file_manager.py` — directory tree creation.
  - `metadata_db.py` — SQLite schema + the Phase 7.F migration.
  - `session_manager.py` — `SessionState` orchestration +
    `adopt_session` (Resume).
  - `segment_index.py` — in-memory hot-path query layer.
  - `segment_replay_store.py` — replay query layer over the index.
  - `session_recovery.py` — dirty marking, segment validation,
    `find_next_*_index` helpers.
- **`app/tools/`** — post-session processor entry points.
  `mp4_encode.py` is the encode engine (stdlib-only, imports nothing
  from the rest of `app`, also runnable on its own): ffmpeg lookup,
  GPU/CPU profile selection, segment checks, the audio-leak trim,
  verified atomic output, the session lock and output naming.
  `long_form_export.py` wraps it with the plan/DB layer
  (`LongFormExporter`, `export_all`, `export_artifacts` rows);
  `post_session_processor.py` builds the plan and is the CLI and the
  in-app entry (`run_post_process`, with `preflight_post_process` as its
  cheap pre-check); `clips_json_export.py` writes the `plays.json`
  sidecars.

  In-app flow: the operator window's "Post-process & Exit" link calls
  `preflight_post_process` **before** it stops the recording (a missing
  ffmpeg/ffprobe or metadata DB shows a message box and changes
  nothing), then asks (`PostProcessConfirmDialog`: a big default "Return
  to game" and a small "Process & Quit"; window-modal, so the referee
  window stays usable; it warns about a game still recording or an
  unsaved challenge). Only on "Process & Quit" does it stop the
  recording and open `PostProcessDialog`, whose `PostProcessWorker`
  (QThread) runs `run_post_process`. The dialog emits
  `processing_started` on the worker's first status line (or on success
  with nothing to encode), which calls
  `ApplicationCoordinator.stop_live_video`: both windows' tiles are
  blanked for good, then telemetry, both playback controllers and every
  `FeedRuntime` (preview and NDI input) are stopped. There is no way
  back; `shutdown()` repeats the stops at exit. Settings come
  from `[post_process]` in `app_settings.toml` (`gpu`, `ffmpeg_path`).
  The worker emits `status` as each item starts (two lines: the item,
  then the encode path), `progress` after each item, and `finished_run`
  once. The GPU test encode (~1 s) runs when the first item that needs
  encoding starts, so a re-run with everything already done skips it.
- **`app/ui/`** — `MainWindow` (re-used for referee + operator with
  flags), `operator_controls_widget` / `referee_controls_widget`,
  `inch_controls_widget` (referee transport), `multi_feed_video_panel`,
  `status_bar_widget`, `video_widget`, `diagnostics_widget`,
  `recovery_dialog`, the startup-only `prematch_dialog` /
  `prematch_flow` / `starting_cameras_window`, and the operator-only
  `challenge_dialog` (non-modal; opens on Challenge), and the referee-only
  `play_selector_widget` (step to an earlier play during a challenge). No
  widget draws over the video tiles (§11.5).
- **`tests/`** — fast unit tests using stdlib `unittest`. They mock or
  stub GStreamer where needed. Notable test contracts:
  - `test_replay_safety_invariants.py` — locks in §15.2 / §15.7
    "writing tail excluded" + transport methods take no FS-mutation
    actions.
  - `test_session_recovery.py` — covers `mark_dirty_sessions`,
    `validate_session_segments`, quarantine collisions, `find_next_*`.
  - `test_resume_continuation.py` — Phase 7.D continuation paths.
  - `test_session_clock.py` — including `SessionClockRebaseTests`
    (Phase 7.D `rebase()` safety contract).

---

## When to update this doc

Update when any of these shifts:

- New state machine, or new states / transitions on an existing one.
- New thread, lock, or cross-thread pattern.
- Recording or replay lifecycle changes (new step in start/stop, new
  buffer probe, new entry path into replay).
- Recovery model changes (new dirty-detection mechanism, new
  recovery action, new edge case).
- Schema migration.
- Storage layout change.

Don't update for:

- Bug fixes that don't change the contract.
- Renames of internal helpers.
- New tests that don't introduce a new contract.
- Doc-only changes elsewhere.
