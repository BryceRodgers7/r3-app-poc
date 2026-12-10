# GStreamer Pipeline Invariants

This document captures GStreamer-specific construction rules that the
pipeline depends on but that aren't obvious from reading the high-level
architecture. They are easy to violate during a refactor; each one was
learned from a concrete failure mode that took meaningful debugging time.

This is not aspirational — every rule is enforced by the current code in
`app/media/pipeline_manager.py`. Cross-references below use `file:line`
format so a future contributor can read the original context.

---

## 1. Color-space pinning before `jpegenc`

**Rule.** A `capsfilter` enforcing `format=NV12,colorimetry=bt601` MUST sit
between the source-side videoconvert and the JPEG encoder (`jpegenc` or
`qsvjpegenc`) on the recording branch.

**Why.** JPEG has no standardized colorimetry tag, so every player decodes
JPEG content assuming BT.601. NDI / production camera sources deliver
BT.709. Without this capsfilter, `videoconvert` would forward BT.709
straight into the encoder, the file would be tagged BT.709 (or nothing),
and downstream players would apply the BT.601 YUV→RGB matrix to BT.709
content — colors visibly shift (skin tones turn ruddy, greens go olive).
Pinning caps here forces `videoconvert` to do the 709→601 conversion
*before* the encode, so the encoded JPEG content actually matches what
decoders expect.

**The format is NV12, not I420.** The pin used to be `format=I420`, which
`qsvjpegenc` can never link to (its sink takes NV12 / YUY2 / BGRA only), so
the hardware encoder was silently replaced by software `jpegenc` on every
start. `jpegenc` takes NV12 as readily as I420, so one string serves both.

**Where the conversion happens.** NV12 is also the ingest working format
(`NDIReceiver.working_caps_string`), and that capsfilter deliberately leaves
colorimetry unset. Caps negotiation carries this pin back through the
pass-through elements (videorate, tee, the preview `videoconvert`), so the
single 709→601 conversion runs in the ingest `videoconvert` and the record
branch's `videoconvert` passes frames through; the preview sinks show data
tagged BT.601, which is correct. Do not pin colorimetry in the working
caps, and do not put a non-pass-through element between the ingest
`videoconvert` and the tee, or the conversion silently moves (still
correct, but it costs ~0.05 core per feed more and runs per branch).
`tests/test_native_yuv.py::NegotiatedChainTests` asserts this.

**Code:** `pipeline_manager.py:_recording_encode_caps_string` and
`_add_record_branch_via_splitmuxsink` (the `encode_caps` element).

---

## 2. `async=False` on every appsink and on the audio sink

**Rule.** Every `appsink` and the live audio sink (`wasapisink`) must be
configured with `async=False`.

**Why.** When a sink is `async=True` (the GStreamer default), it gates
the parent pipeline's `PAUSED → PLAYING` transition on receiving its
preroll buffer. With NDI sources that have no audio (NDI Tools Screen
Capture, muted mic, audio-disabled camera), the audio sink would never
receive a buffer, never preroll, and the entire pipeline would stay
stuck in `PAUSED` forever — preview freezes, recording never starts.
Setting `async=False` makes those sinks non-gating: the pipeline
transitions to `PLAYING` whether or not the sink ever sees a buffer.

The same rule applies to the preview / record / audio-record appsinks
even on sources that *do* produce data — there's no scenario where you
want a downstream consumer to gate the upstream live pipeline.

**Code:** `pipeline_manager.py:913-915` (preview appsink),
`1639-1644` (live audio sink), `1879` (record-side appsink drains).

---

## 3. Splitmuxsink `audio_%u` request order

**Rule.** When wiring audio into `splitmuxsink`, request the `audio_%u`
sink pad on splitmuxsink **before** linking the encoder's src pad to it.
Reversing the order silently produces video-only segments.

**Why.** `splitmuxsink` instantiates an internal `matroskamux` and
forwards request pads through to it. `matroskamux` decides on its
caps configuration (video-only vs muxed) at the moment the first sink
pad is requested. If the encoder's src pad is linked first, the muxer
sees only the video pad and commits to video-only. The subsequent
`audio_%u` request appears to succeed but never produces audio output.

Requesting the `audio_%u` pad first lets the muxer see "video + audio"
during caps negotiation; the encoder.src → audio_pad link then succeeds
and audio actually muxes in.

**Code:** `pipeline_manager.py:1672-1685` (initial wiring),
`1842-1865` (re-link helper, used on splitmuxsink rebuild).

---

## 4. Audio probe on encoder's permanent src pad, not splitmuxsink request pad

**Rule.** The Phase 7.E audio-presence probe goes on `opusenc.src_pad`,
NOT on the `splitmuxsink.audio_%u` request pad it links to.

**Why.** Splitmuxsink request pads get *reassigned* every time
splitmuxsink is rebuilt (Phase 7.G's Stop/Start cycle). A probe
installed on a request pad would be silently dropped on the first
Stop/Start. The encoder's static src pad is permanent for the lifetime
of the pipeline.

**Code:** `pipeline_manager.py:1715-1726`.

---

## 5. Defensive unlink before re-linking on splitmuxsink rebuild

**Rule.** Before linking `opusenc.src` to a freshly-built splitmuxsink's
`audio_%u` pad on rebuild, check whether `opusenc.src` is still
peer-linked to the OLD splitmuxsink and `unlink(peer)` first.

**Why.** When `_rebuild_splitmuxsink_locked` swaps the splitmuxsink
element, the encoder's src pad is still peer-linked to the old element
(which has been removed from the pipeline but not destroyed). Calling
`encoder_src_pad.link(new_audio_sink_pad)` without unlinking first
returns `Gst.PadLinkReturn.WAS_LINKED`, leaves the encoder pointing at
the dead old sink, and silently produces audio-less recordings.

**Code:** `pipeline_manager.py:1856-1865`.

---

## 6. Buffer probes must do no pixel-data work

**Rule.** Buffer pad probes installed on hot-path elements
(`videoconvert.src` for native preview, `convert.src` for record,
`jpegenc.src` for segment metadata, audio tee sink for presence
detection) must read only `buffer.pts` / `buffer.offset`, increment
counters, or set sticky flags. They must not map the buffer, copy
pixel data, or call into Python code that does either.

**Why.** Probes run on the GStreamer streaming thread, which holds the
GIL while the probe runs. A probe that maps and processes pixel data
runs *every frame* and serializes the entire pipeline behind the GIL —
preview latency balloons and the source tee back-pressures. The
existing probes are intentionally minimal: they tick metrics, capture
timestamps, or set "I have seen at least one of these" booleans.
Anything heavier belongs on an appsink branch with its own queue, not
in a probe.

One probe also writes: the ingest probe sets the buffer's time (section 15).

**Code:** `pipeline_manager.py:1055-1089` (native preview probe —
explicit "no pixel-data work" comment), `1367-1399` (jpegenc probe —
PTS + counter only), `1485-1496` (record-branch probe — counter +
audio-missing grace check).

---

## 7. `format-location` before active recording session: route to `unrouted_segments_dir()`

**Rule.** `splitmuxsink`'s `format-location` callback must always return
a writable path, even when `enable_file_recording` has not been called
yet. The current code routes those throwaway requests into
`tempfile.gettempdir() / "r3-app-unrouted-segments"` and purges the
folder on next launch.

**Why.** `format-location` can fire during pipeline startup (caps
propagation), muxer reset, state cycling, or splitmuxsink rebuild —
all paths that may run before the operator ever clicks "Start game
recording." If the callback returns `None`, splitmuxsink raises and
takes the pipeline down. If it returns a path inside the active
session's `recording/<game_NNN>/<feed_id>/`, those throwaway segments
get tracked as real segments and confuse replay. Routing to a known
temp folder lets us purge them deterministically.

**Code:** `pipeline_manager.py:46-68` (helpers), `1310-1319` (callback).

---

## 8. `do-timestamp=False` on `appsrc` + manual PTS computation

**Rule.** The python_push appsrc (synthetic source's video and audio)
must be configured with `do-timestamp=False`. Buffer PTS is computed
manually as `int((frame.timestamp - stream_start_timestamp) * Gst.SECOND)`
where `stream_start_timestamp` is the first frame's timestamp captured
on the first push.

**Why.** `do-timestamp=True` makes appsrc stamp buffers with the
pipeline's running clock at *push time*, not the source's actual
capture time. That introduces a wall-clock-dependent jitter and breaks
the session-time math (Phase 5.A), which assumes monotonically
increasing PTS that maps cleanly to session time through one offset per
pipeline (`IMPLEMENTATION.md` §5.9). Manual PTS, anchored on the first
frame's timestamp so the first segment's PTS starts at 0, gives the
segment bookkeeping a clean running-time domain.

**Code:** `pipeline_manager.py:706-717` (video appsrc),
`1592-1602` (audio appsrc), `2031-2036` (video PTS computation),
`2066-2071` (audio PTS computation).

---

## 9. Element names must not collide between coexisting tee branches

**Rule.** When two branches off the same tee are built at different
times (e.g. one eagerly at pipeline construction, one lazily on
demand), their element names must be distinct. The drain branch on
the audio tee owns `audio_record_queue` / `audio_record_valve` /
`audio_record_sink`; the mux-branch (Phase 9.C late-build) uses an
`audio_record_mux_*` prefix to avoid collision.

**Why.** GStreamer rejects duplicate element names within a bin.
`pipeline.add(element)` returns `False` (silently — no exception)
when a sibling with the same name already exists. Subsequent
`element.link()` calls on the unparented element return `False`
because both pads have no parent bin in common. The link chain
fails, the build raises a `RuntimeError("Failed to link the
audio_record branch head.")`, the exception is caught upstream by
`_ensure_audio_record_branch_built_locked`, and the audio chain
never gets wired. The recording proceeds video-only and the failure
appears in `app.log` only as the caught traceback — no crash, no
operator-visible warning beyond the `audio_missing` health event,
which fires for any video-only run regardless of cause.

Even worse: a partial-build can store an *orphan* encoder reference
(`self._audio_record_encoder = encoder` set before the link to
splitmuxsink raises). Subsequent rebuild attempts then call
`_link_audio_encoder_to_splitmuxsink_locked` against the orphan,
which raises `PadLinkReturn.WRONG_HIERARCHY` and aborts the entire
splitmuxsink rebuild — leaving the next game's recording with zero
segments. The `_add_audio_record_branch_to_splitmuxsink` helper now
clears `_audio_record_encoder = None` on any link-helper failure to
break the orphan chain.

**Code:** `pipeline_manager.py:1799-1817` (mux-branch element
construction), `1979-1999` (drain element construction). Regression
test in `tests/test_audio_relink_on_rebuild.py::AudioRecordBranchNameCollisionTests`
greps the source to assert no name reuse between the two helpers.

---

## 10. Flush the audio mux-branch on Stop

**Context.** The recording side must uphold the per-game data-quality
contract spelled out in [`r3_app_architecture.md`](r3_app_architecture.md)
§6.2.2: each game's MKV segments contain only data from that game's
recording window, with audio and video PTS aligned (within normal
sub-frame priming offsets) so post-session output starts at 0:00.
The invariants in this section are the recording-side mechanisms
that uphold that contract; each one closes a specific leakage path
that has been observed to violate it.

**Rule.** `disable_file_recording` must call
`_flush_audio_mux_branch_locked()` after the audio valve closes.
The helper sends `FLUSH_START` then `FLUSH_STOP(reset_time=False)`
on the head queue's sink pad, which propagates downstream through
valve / audioconvert / audioresample / opusenc, dropping pending
buffers and resetting the encoder's window state.

**Why.** When the audio valve closes during Stop, opusenc is
typically mid-encoding-window and produces ONE final packet from
its partially-encoded data ~20–40 ms later. That packet flows from
`encoder.src` toward splitmuxsink, but splitmuxsink is being torn
down (`split-now` rotation, then `set_state(NULL)`). The packet
gets stranded between `encoder.src` and the now-orphaned old
splitmuxsink's `audio_%u` pad. When the next game's
`_rebuild_splitmuxsink_locked` re-links `encoder.src` to a fresh
splitmuxsink, that stranded packet is the *first* thing to flow
through — carrying the previous game's PTS into the new game's
first segment.

In the post-processed MP4, ffmpeg's `-avoid_negative_ts make_zero`
shift is computed from the smallest input timestamp (the stale
audio packet) — pushing video by the gap-between-games (~15 seconds
in a typical case) past audio's t=0. The user sees the new game's
MP4 start with ~15 seconds of audio before any video appears.
Flush events bypass the valve's `drop` filter, so this works even
though the valve is closed at the time the flush is sent.

**Code:** `pipeline_manager.py:_flush_audio_mux_branch_locked` and
its call from `disable_file_recording` step 6. Regression tests in
`tests/test_audio_relink_on_rebuild.py::AudioMuxBranchFlushTests`.

---

## 11. Drop stranded audio buffers on game start

**Rule.** `enable_file_recording` must call
`_arm_audio_stale_pts_drop_locked()` after the splitmuxsink rebuild
and audio relink, but BEFORE opening the recording valve. The arming
sets a per-game floor (`current_running_time - 1 s`) that
`_on_audio_record_buffer_probe` reads to drop any audio buffer
arriving at `opusenc.src` whose PTS predates the floor. The probe
disarms itself the moment a fresh-PTS buffer flows, so steady-state
recording bears no per-buffer cost.

**Why.** §10's flush is necessary but not sufficient. Empirical
evidence on session_177 and session_178 (and likely every multi-game
session before the fix) shows that even with `_flush_audio_mux_branch_locked()`
running on Stop, **exactly one** opus packet survives onto
`opusenc.src` carrying a PTS from somewhere inside the prior game's
encoding window — typically several to many seconds older than the
new game's actual Start press. That packet flows the moment the
encoder is relinked to the new splitmuxsink and becomes game N+1
seg 0's first audio sample. The matroska demuxer reports the file's
`format.start_time` as that stale audio PTS, while the first video
frame's PTS reflects the actual game start, opening a gap of
`game_N_to_N+1_downtime` seconds that the post-processor cannot
hide without `-ss`-trimming the leak.

The pad probe is a defense-in-depth net: it doesn't matter
*precisely* why the flush leaks one packet (opusenc internal pool,
upstream queue residue, request-pad relink semantics — investigation
across multiple sessions has not pinned a single root cause). The
contract from `r3_app_architecture.md` §6.2.2 is that no buffer
older than the current game's Start may reach disk; a buffer probe
that drops by PTS comparison enforces this directly.

**Why arm AFTER rebuild but BEFORE the valve opens.** The relink
inside `_rebuild_splitmuxsink_locked` is what allows the stranded
buffer to flow at all (it sat unmovable on `opusenc.src` while
splitmuxsink was at NULL). Arming after the relink means the floor
is correct relative to the new game's running time. Arming before
the valve opens means the probe is in place by the time the first
real audio buffer arrives.

**Code:** `pipeline_manager.py:_arm_audio_stale_pts_drop_locked` +
the floor check at the top of `_on_audio_record_buffer_probe` +
the call site in `enable_file_recording` (immediately after audio
chain handling, before `_set_branch_enabled("record", True)`).

---

## 12. Never give a running splitmuxsink a new stream; keep the record valve closed with `async-handling`

**Rule.** Every stream a splitmuxsink will mux (its `video` pad **and** its
`audio_%u` pad) must be requested on a fresh element **before** any data
flows into it. Do not request a pad on a splitmuxsink that has already
received buffers. And because the record valve stays closed until Start,
build splitmuxsink with `async-handling=TRUE`.

**Why — the freeze.** splitmuxsink 1.28 gathers input in GOPs: the
reference (video) stream waits in `check_completed_gop` until *every*
stream, including a just-added audio stream that has no data yet, has
delivered past the end of the GOP. A new audio pad therefore holds the
video back until its first buffer arrives. That is harmless on its own,
but here audio and video both come from **one** `ndisrc` streaming thread
(`ndisrcdemux` pushes them in turn). If that thread is, at that moment,
inside a *serialized downstream query* (an ALLOCATION query after any
upstream RECONFIGURE), it blocks in the record `queue` until the queue
drains; the queue is stuck behind splitmuxsink's video wait; the audio the
video is waiting for can only come from the blocked thread. A circular wait
no one breaks: preview and recording freeze together and only the health
check's rebuild ~8 s later clears it. Native stacks taken during a freeze
showed exactly this: the `ndisrc` thread in a queue-query condition wait,
the `jpegenc` thread inside splitmuxsink's input, splitmuxsink's output
threads asleep, `matroskamux`'s aggregator thread waiting for data.

The always-open record valve made this the normal case at the first Begin
Game: the splitmuxsink was already mid-file when the audio pad was
requested. Games 2+ requested both pads on a fresh element and never
stalled (0 of 28 feed starts, against 9 of 14 for game 1 under the same
harness).

**Why `async-handling`.** A splitmuxsink with a closed valve never receives
a buffer, so never prerolls. Left alone, the parent pipeline's
PAUSED→PLAYING change stays pending and an async preview sink (d3d11videosink
is) is never started: measured 0 frames in 6 s, against ~58 fps with the
property. This is why the old code kept the valve open, and why simply
closing it is wrong. A headless repro using `fakesink async=False` for the
preview does not show it; use an async sink.

**Do not** reintroduce:

- `connect_source` opening the record valve (it also made splitmuxsink
  encode and write throwaway files to the temp "unrouted" folder all
  session);
- a second `audio_%u` request when the audio chain was only just built (an
  empty stream stalls the video the same way).

**Code:** `pipeline_manager.py:_build_splitmuxsink_element` (property),
`connect_source` (valve), `_build_pipeline` (sets `_recording_was_disabled`),
`_rebuild_splitmuxsink_locked` (`audio_chain_existed`). Tests:
`tests/test_rebuild_recovery.py`. Investigation: [`NDI_OPEN_BUGS.md`](NDI_OPEN_BUGS.md) bug 1.

---

## 13. Hardware JPEG frames must be key frames before `splitmuxsink`

**Rule.** For `qsvjpegenc`, clear `Gst.BufferFlags.DELTA_UNIT` on every
encoded buffer before it reaches `splitmuxsink`. The encoder-src probe
`_on_record_encoder_buffer_probe` does this for every element named in
`encoder_factory.ENCODERS_FLAGGING_DELTA_UNITS`. A new hardware MJPEG
encoder must be checked for the same flag (`identity silent=false` after the
encoder prints the buffer flags) and added to that set if it sets it.

**Why.** Every MJPEG frame is a key frame, but `qsvjpegenc` marks each one
`delta-unit`. `splitmuxsink` only starts a new file at a key frame, so it never
rotates: the segment stays open, writes 0 bytes until teardown, then holds the
whole game (measured: 300 frames, one 10 MB file instead of three). Replay
only reads closed segments, so nothing would ever be replayable, while every
telemetry counter (all taken upstream of the encoder) still looked healthy. A
delta-flagged frame is also written by `matroskamux` as a BlockGroup rather
than a key-frame SimpleBlock, which the replay frame index
(`read_video_frame_index`) does not parse. `jpegparse` does not set the flag.

**Code:** `pipeline_manager.py:_on_record_encoder_buffer_probe`,
`encoder_factory.py:ENCODERS_FLAGGING_DELTA_UNITS`. Tests:
`tests/test_native_yuv.py::EncoderKeyframeFlagTests` (the real-element case
shows one file without the fix and several with it).

---

## 14. The audio record queue must outwait late video

**Rule.** `audio_record_mux_queue` holds 10 s of audio
(`AUDIO_RECORD_QUEUE_SECONDS`) with its buffer and byte limits off. It must
always hold more than a camera's video can arrive late by.

**Why.** `ndisrcdemux` pushes a camera's audio and video from one thread, and
`splitmuxsink` takes audio only as far as the video it has. With the default
1 s queue, late video let the queue fill, the thread blocked pushing audio,
and the video the muxer was waiting for could then never be pushed. Preview and
recording stopped dead, with the video record queue empty and this one full,
until the health check rebuilt the feed about 8 s later. Seen with six 1080p
cameras while NDI decoding was overloaded: 18 rebuilds in 90 s, against none in
150 s under the same overload with the 10 s queue.

**Not the whole of it.** The one shared thread can still be blocked another way,
by a serialized query into the record queue (`NDI_OPEN_BUGS.md` section 1.5).
Giving each demuxed stream its own thread is what would close that.

**Code:** `pipeline_manager.py:_add_audio_record_branch_to_splitmuxsink`.
Tests: `tests/test_audio_dynamic_wiring.py::AudioRecordQueueSizeTests`.

---

## 15. Re-timing a frame is only safe upstream of every tee

**Rule.** `_on_ingest_frame_probe` assigns `buffer.pts` on the ingest
`videorate`'s sink pad. Keep that probe where each buffer has a single user:
upstream of `videorate` and of every `tee`. Change only the time; add no meta
there and map nothing.

**Why.** A Python probe holds its own reference to the buffer, so GStreamer
counts it as not writable. Assigning the field works anyway and skips the check
that would otherwise protect a shared buffer: past a tee, another branch would
see its frame's time change under it. Calls that do check, such as
`add_reference_timestamp_meta`, fail there with a GStreamer-CRITICAL.

The probe reads the NDI timecode from the buffer's `ReferenceTimestampMeta`, so
anything added between `ndisrcdemux` and `videorate` must keep that meta. If it
is lost, frames are still spaced, but a frame the camera skipped is found some
20 frames late, and its repeat lands there instead of at the gap.

**Code:** `app/media/frame_spacing.py:FrameClock.apply`. Tests:
`tests/test_frame_spacing.py::RealVideorateTests` (the meta survives scale and
convert, and `videorate` sees the new time).

---

## When to add a new invariant here

If you introduce a GStreamer rule whose violation causes a non-obvious
runtime failure (silent data loss, pipeline freeze, color shift, caps
negotiation collapse, etc.), document it here. The bar is "a future
contributor doing a reasonable refactor would otherwise re-break this."
Things that are obvious from reading the surrounding code (queue
linkage, `sync_state_with_parent` after add) don't need a doc entry.
