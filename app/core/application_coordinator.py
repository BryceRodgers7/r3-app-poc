"""Top-level runtime coordinator for feeds and output sessions."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from typing import Any

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from app.config.settings import AppSettings
from app.core.session_clock import SessionClock


class _CoordinatorSignals(QObject):
    """Phase 14.D: cross-cutting Qt signals fired by the coordinator.

    Lives separately from `AppSignals` (per-controller) because these
    are coordinator-level events that don't belong to either
    PlaybackController's UiState bus. Today: just the challenge
    lockout state — wired by the referee MainWindow to the play badge.
    """

    challenge_state_changed = Signal(bool)
    # The challenge details screen's lifetime: started when the operator
    # presses Challenge, finished on Challenge Done or Discard. Separate
    # from `challenge_state_changed`, which tracks the referee lockout
    # (that one also ends on Next Play, Time-out and End Game).
    challenge_details_started = Signal()
    challenge_details_finished = Signal()
    # The play under review during a challenge changed (or the challenge
    # just opened): (play number under review, every reviewable play
    # number, oldest first). Drives the referee window's play selector.
    challenge_review_changed = Signal(int, list)

LOGGER = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class _ResumeContinuation:
    """Phase 7.D: state captured on resume so the first Start press
    after resume continues the crashed game in the same folder.

    Set by `_setup_resume_continuation` when the operator picks
    Resume in the recovery dialog AND there is a viable crashed game
    to continue (most-recent `game_NNN/` with at least one segment
    carrying populated session-time fields). Consumed and cleared by
    the first Start path of `toggle_long_session_recording`.
    """

    game_subdir: str
    game_start_session_time_ns: int
from app.core.application_state import AppState, compute_app_state
from app.core.challenge_manager import (
    TEAM_A,
    TEAM_B,
    ChallengeManager,
    ChallengeRecord,
    ChallengeStore,
    challenges_path,
)
from app.core.clip_manager import ClipManager
from app.core.disk_budget import (
    BudgetVerdict,
    DiskBudgetAssessment,
    assess_disk_budget,
    evaluate_disk_preflight,
)
from app.core.feed_registry import FeedRegistry
from app.core.feed_state import make_feed_state_machine
from app.core.health_events import HealthSeverity, default_log as default_health_log
from app.core.playback_controller import PlaybackController
from app.core.recording_state import RecordingState
from app.core.session_state import SessionState
from app.core.network_diagnostics import build_network_diagnostics
from app.core.telemetry import TelemetryHub
from app.media.feed_runtime import FeedRuntime
from app.media.source_interface import PipelineMode
from app.storage.segment_index import SegmentIndex
from app.storage.segment_replay_store import RecordingSegmentReplayStore
from app.media.output_renderer import MultiFeedOutputRenderer
from app.media.pipeline_manager import PipelineManager
from app.media.preview_output import PreviewOutput
from app.media.recording_manager import RecordingManager
from app.media.segment_decoder import SegmentDecoder
from app.media.source_factory import build_source_for_feed
from app.storage.session_manager import SessionManager
from app.storage.session_recovery import (
    GAME_DIR_FORMAT,
    find_next_fragment_index,
    find_next_game_index,
    load_segment_index_for_session,
)


class ApplicationCoordinator:
    """Own the full application runtime graph."""

    def __init__(
        self,
        settings: AppSettings,
        session_manager: SessionManager,
        feed_registry: FeedRegistry,
        feed_runtimes: dict[str, FeedRuntime],
        recording_manager: RecordingManager,
        telemetry_hub: TelemetryHub,
        referee_renderer: MultiFeedOutputRenderer,
        operator_renderer: MultiFeedOutputRenderer,
        segment_index: SegmentIndex | None = None,
        session_clock: SessionClock | None = None,
        disk_budget: DiskBudgetAssessment | None = None,
        clip_manager: ClipManager | None = None,
        disk_usage_fn: Callable[[Any], Any] | None = None,
    ) -> None:
        self._settings = settings
        self._session_manager = session_manager
        self.feed_registry = feed_registry
        self._feed_runtimes = feed_runtimes
        self._recording_manager = recording_manager
        self.telemetry_hub = telemetry_hub
        self.referee_renderer = referee_renderer
        self.operator_renderer = operator_renderer
        # Phase 7.A: stashed for `DiagnosticsWidget` and the health
        # event emitted from `initialize()`. None when the coordinator
        # was constructed without budget validation (older test paths).
        self.disk_budget = disk_budget
        # Phase 10.C: injection seam for the pre-flight disk-space
        # probe. Tests pass a fake; production uses `shutil.disk_usage`.
        self._disk_usage_fn: Callable[[Any], Any] = (
            disk_usage_fn if disk_usage_fn is not None else shutil.disk_usage
        )
        # Slice 4.B: shared per-app in-memory segment index. Each feed's
        # PipelineManager writes finalized segments here as they close.
        self.segment_index = segment_index if segment_index is not None else SegmentIndex()
        # Slice 4.C: replay query layer over the segment index. Read-only
        # consumers (operator transport methods, future export tooling)
        # use this rather than touching the index directly so eligibility
        # checks (§10.4 / §6.6) stay in one place.
        self.replay_store = RecordingSegmentReplayStore(self.segment_index)
        # Shared session clock — defaults to a fresh instance if the
        # caller didn't supply one (covers older test callers). The
        # builder below threads in the same instance the
        # PipelineManagers got, so the controller's `seconds_behind_live`
        # math is anchored to the same monotonic origin as the segment
        # rows it queries.
        self.session_clock = session_clock if session_clock is not None else SessionClock()
        # Phase 14.A: per-game clip boundary tracker (replaces the
        # pre-Phase-14 `play_manager`). None when the coordinator
        # was constructed without one (older test paths that bypass
        # `build_default_application_coordinator`). Must be set
        # BEFORE the PlaybackControllers below so they can read it.
        self.clip_manager = clip_manager

        primary_feed = feed_registry.get_primary_feed()
        enabled_feeds = feed_registry.get_enabled_feeds()
        enabled_runtimes = [feed_runtimes[f.feed_id] for f in enabled_feeds]
        # Phase 12.B: derive `frame_period_ns` from the configured
        # target FPS so `PlaybackController.step_frames` jogs by exactly
        # one source frame's worth of session-time per frame_delta unit.
        # `max(1, ...)` floor protects against a misconfigured
        # `target_fps <= 0` from sliding into a divide-by-zero or a
        # runaway step delta.
        target_fps = float(settings.target_fps) if settings.target_fps > 0 else 30.0
        frame_period_ns = max(1, int(round(1_000_000_000 / target_fps)))
        self.referee_controller = PlaybackController(
            feed_runtimes=enabled_runtimes,
            output_renderer=referee_renderer,
            recording_manager=recording_manager,
            replay_store=self.replay_store,
            default_source_name=primary_feed.display_name,
            session_role="referee",
            live_only=False,
            session_clock=self.session_clock,
            clip_manager=self.clip_manager,
            frame_period_ns=frame_period_ns,
            rewind_seconds=int(settings.replay_rewind_seconds),
            jog_wheel_resume_after_release=bool(
                settings.replay_jog_wheel_resume_after_release
            ),
            step_button_resume_after_click=bool(
                settings.replay_step_button_resume_after_click
            ),
            hold_paused_at_clip_start=bool(
                settings.replay_hold_paused_at_clip_start
            ),
            decoder_factory=lambda feed_id, source_name: SegmentDecoder(
                feed_id,
                source_name,
                direct_decode=bool(settings.replay_direct_jpeg_decode),
            ),
        )
        self.operator_controller = PlaybackController(
            feed_runtimes=enabled_runtimes,
            output_renderer=operator_renderer,
            recording_manager=recording_manager,
            replay_store=self.replay_store,
            default_source_name=primary_feed.display_name,
            session_role="operator",
            live_only=True,
            session_clock=self.session_clock,
            clip_manager=self.clip_manager,
            frame_period_ns=frame_period_ns,
            rewind_seconds=int(settings.replay_rewind_seconds),
        )
        self._session_started = False
        self._shutting_down = False
        # Phase 7.D: set on initialize() if the operator chose Resume
        # AND a viable crashed game exists; consumed by the first
        # toggle_long_session_recording start path.
        self._resume_continuation: _ResumeContinuation | None = None
        # Phase 14.D: coordinator-level signals (challenge lockout).
        self.signals = _CoordinatorSignals()
        # Tracks whether a challenge fence is currently installed on
        # the referee controller, so the lockout-clear paths only
        # emit when state actually changes.
        self._challenge_active = False
        # The challenge details screen's state: who challenged, category,
        # outcome and the timer. Independent of the clip / lockout above.
        self.challenge_manager = ChallengeManager(
            settings.challenge_categories, settings.challenge_outcomes
        )
        # The "Elapsed: h:mm" readout on the operator window: session-clock
        # time of the last Begin Game press, and of the End Game press once
        # the game has stopped (None while it is running).
        self._game_started_ns: int | None = None
        self._game_ended_ns: int | None = None

    def get_feed_pipeline_mode(self, feed_id: str) -> PipelineMode:
        """Return the configured ingest pipeline mode for `feed_id`.

        Returns `PYTHON_PUSH` if the feed is not registered (safe default
        — unknown feeds shouldn't accidentally trigger native rendering).
        """
        runtime = self._feed_runtimes.get(feed_id)
        if runtime is None:
            return PipelineMode.PYTHON_PUSH
        return runtime.source.pipeline_mode

    def bind_native_preview_window_handle(
        self, role: str, feed_id: str, window_handle: int
    ) -> None:
        """Bind a Qt window handle to the per-feed native preview sink.

        `role` is `"referee"` or `"operator"`. No-op when the feed's source
        runs in `python_push` mode (those sources render via the legacy
        QImage path and don't have native preview sinks to bind), or when
        the 3.A.3 `force_python_push_preview` escape hatch is on.
        """
        runtime = self._feed_runtimes.get(feed_id)
        if runtime is None:
            return
        if runtime.source.pipeline_mode != PipelineMode.NATIVE:
            return
        if self._settings.force_python_push_preview:
            return
        runtime.pipeline_manager.set_native_preview_window_handle(role, window_handle)

    def set_native_preview_render_rectangle(
        self, role: str, feed_id: str, rect: tuple[int, int, int, int]
    ) -> None:
        """Draw `feed_id`'s native preview into `rect` of its window.

        This is how a tile zooms and pans live video. No-op for feeds
        that aren't on the native path: those draw through `VideoWidget`,
        which applies the view itself.
        """
        if self.is_native_preview_active(feed_id):
            self._feed_runtimes[feed_id].pipeline_manager.set_native_preview_render_rectangle(
                role, rect
            )

    def set_native_preview_crop(
        self, role: str, feed_id: str, crop: tuple[int, int, int, int]
    ) -> None:
        """Cut `crop` source pixels off `feed_id`'s native preview before its sink.

        How a tile zooms live video past what one sink surface can draw.
        No-op for feeds that aren't on the native path, like
        `set_native_preview_render_rectangle`.
        """
        if self.is_native_preview_active(feed_id):
            self._feed_runtimes[feed_id].pipeline_manager.set_native_preview_crop(
                role, crop
            )

    def is_native_preview_active(self, feed_id: str) -> bool:
        """Return True when `feed_id` is using the d3d11 native-preview path."""
        runtime = self._feed_runtimes.get(feed_id)
        if runtime is None:
            return False
        if self._settings.force_python_push_preview:
            return False
        return runtime.source.pipeline_mode == PipelineMode.NATIVE

    def get_app_state(self) -> AppState:
        """Aggregate the four sub-state machines into the top-level `AppState`."""
        feed_states = [
            runtime.feed_state.state for runtime in self._feed_runtimes.values()
        ]
        replay_state = (
            self.referee_controller.replay_state.state
            if self.referee_controller.replay_state is not None
            else None
        )
        return compute_app_state(
            feed_states=feed_states,
            recording_state=self._recording_manager.recording_state.state,
            replay_state=replay_state,
            shutting_down=self._shutting_down,
        )

    def toggle_long_session_recording(self) -> None:
        """Start or stop game-length recording on every feed (operator control)."""
        # Phase 10.F: shutdown is in flight; ignore stray UI clicks.
        if getattr(self, "_shutting_down", False):
            return
        session_paths = self._session_manager.get_active_session_paths()
        if session_paths is None:
            self.referee_controller.signals.status_message.emit("No active session; cannot record.")
            return
        recording_sm = self._recording_manager.recording_state
        session_sm = self._session_manager.get_active_session_state()
        if self._recording_manager.is_any_recording():
            recording_sm.transition_to(RecordingState.STOPPING_RECORDING)
            for runtime in self._feed_runtimes.values():
                runtime.pipeline_manager.disable_file_recording()
            recording_sm.transition_to(RecordingState.FINALIZING)
            recording_sm.transition_to(RecordingState.NOT_RECORDING)
            # The operator window's Elapsed readout stops counting here.
            if self.session_clock is not None:
                self._game_ended_ns = self.session_clock.now_session_time_ns()
            # Phase 14.A: close the currently-open clip (whatever
            # type). Captured AFTER recording stops so the clip's
            # end aligns with the last frame the operator saw
            # recorded.
            if self.clip_manager is not None and self.session_clock is not None:
                self.clip_manager.stop_game(
                    self.session_clock.now_session_time_ns()
                )
            # Phase 14.D: End Game clears any active challenge lockout
            # (mirrors Next Play / Time-out). Done after stop_game so
            # the referee badge flips back to its neutral color before
            # the next-game UI state lands.
            self._clear_challenge_lockout()
            # Phase 7.B-ext: clear the per-game replay scope so a future
            # Start re-captures it. (The recording-state gate already
            # idles replay queries during the gap, but clearing avoids
            # stale filter state.)
            self.replay_store.set_current_game_start_session_time(None)
            if session_sm is not None and session_sm.state == SessionState.RECORDING:
                session_sm.transition_to(SessionState.STOPPED)
            self.referee_controller.refresh_recording_state()
            self.operator_controller.refresh_recording_state()
            self._emit_clip_status("Game recording stopped.")
            return
        # Phase 10.C: pre-flight disk-space check before any state moves.
        # Refuses Start when free space wouldn't cover one grace window
        # of recording, emits a `disk_full_blocked` health event so the
        # 10.A banner surfaces it, and leaves the Start button intact.
        if not self._check_disk_preflight(session_paths.recording_dir):
            return
        recording_sm.transition_to(RecordingState.STARTING_RECORDING)
        # Phase 7.D: if the operator picked Resume on launch and this
        # is the first Start press of the run, continue the crashed
        # game in its existing folder rather than allocating a fresh
        # `game_NNN/`. The continuation also carries the per-game
        # filter value (the crashed game's earliest start_session_time)
        # so pre-crash segments stay visible for replay.
        continuation = self._resume_continuation
        if continuation is not None:
            game_subdir = continuation.game_subdir
            game_start_session_time_ns: int | None = (
                continuation.game_start_session_time_ns
            )
            self._resume_continuation = None
            LOGGER.info(
                "continuing crashed game %s (game_start_ns=%d)",
                game_subdir,
                game_start_session_time_ns,
            )
        else:
            # Allocate a fresh `game_NNN` subdir under <session>/recording/
            # so each press of "Start game recording" gets its own folder.
            # The index is one past the highest existing `game_NNN` on
            # disk — see `find_next_game_index`. All feeds share the
            # same subdir so a game's segments stay grouped across the
            # camera fan-out.
            game_subdir = GAME_DIR_FORMAT.format(
                find_next_game_index(session_paths.recording_dir)
            )
            game_start_session_time_ns = (
                self.session_clock.now_session_time_ns()
                if self.session_clock is not None
                else None
            )
        game_dir = session_paths.recording_dir / game_subdir
        for runtime in self._feed_runtimes.values():
            # Per-game folder layout means segment names can safely
            # restart at 0 each game — there's no cross-game collision
            # risk because each game has its own folder. Scope
            # `find_next_fragment_index` to the per-feed game folder so
            # a fresh game returns 0 (folder doesn't exist yet) and a
            # resumed game (folder exists with pre-crash files)
            # continues past whatever's already there.
            feed_game_dir = game_dir / runtime.feed.feed_id
            start_index = find_next_fragment_index(feed_game_dir)
            runtime.pipeline_manager.enable_file_recording(
                session_paths,
                feed_id=runtime.feed.feed_id,
                start_fragment_index=start_index,
                game_subdir=game_subdir,
            )
        # The Elapsed readout counts from the Begin Game press (for a
        # Phase 7.D resume, from the crashed game's start).
        if game_start_session_time_ns is not None:
            self._game_started_ns = game_start_session_time_ns
            self._game_ended_ns = None
        # Phase 7.B-ext: scope replay queries to this game. For the
        # resume continuation case (Phase 7.D), this is the crashed
        # game's earliest start so pre-crash segments stay visible.
        if game_start_session_time_ns is not None:
            self.replay_store.set_current_game_start_session_time(
                game_start_session_time_ns
            )
        # Phase 14.A: open the first clip of this game. For a fresh
        # game ClipManager opens the pre-game clip (clip_number=0,
        # type='pre-game'); for a Phase 7.D resume continuation it
        # picks up where the crashed game left off (same type as
        # most-recently-closed clip, next clip_number, next
        # play_number when the matched type is 'play'). The clip's
        # start session_time is the NOW reading
        # (`game_start_session_time_ns` is the crashed game's
        # earliest in resume; for a fresh game both align).
        if (
            self.clip_manager is not None
            and self.session_clock is not None
        ):
            clip_start_ns = (
                self.session_clock.now_session_time_ns()
                if continuation is not None
                else game_start_session_time_ns
            )
            if clip_start_ns is not None:
                self.clip_manager.start_game(
                    session_id=session_paths.session_id,
                    game_subdir=game_subdir,
                    start_session_time_ns=clip_start_ns,
                )
        recording_sm.transition_to(RecordingState.RECORDING)
        # Phase 10.C: a successful Start clears any prior preflight
        # block so the banner dismisses (operator freed up space).
        self._clear_disk_full_blocked_marker()
        # Drive the session manifest forward on every Start press, not
        # just the first. After Stop, the session is in STOPPED; the
        # second game's Start needs to flip it back to RECORDING so
        # `session.json` accurately reflects "a game is being recorded
        # right now" — important for the dirty-detection rule on next
        # launch and for any external forensic tool reading the manifest.
        if session_sm is not None and session_sm.state in {
            SessionState.CREATED,
            SessionState.STOPPED,
        }:
            session_sm.transition_to(SessionState.RECORDING)
        self.referee_controller.refresh_recording_state()
        self.operator_controller.refresh_recording_state()
        self._emit_clip_status("Game recording started.")

    def _emit_clip_status(self, message: str) -> None:
        """Broadcast a status message to both windows.

        The Next Play / Time-out / Challenge / Mark Play buttons live
        on the operator window, but a referee watching the replay
        also wants to see "Timeout started." so the two windows stay
        in sync. Emit on both controllers' signal buses.
        """
        self.operator_controller.signals.status_message.emit(message)
        self.referee_controller.signals.status_message.emit(message)

    def _refresh_clip_state(self) -> None:
        """Force both controllers to re-emit UiState immediately.

        Without this, the Play/Clip overlay only refreshes when the
        next live frame ticks through `on_new_live_frame` — fine for
        the referee window (which runs the replay clock too), but
        the operator's live-only controller can sit silent between
        frames. Calling `refresh_recording_state` here re-runs
        `_update_state_timestamps_locked` (which pulls the latest
        `current_clip()` from ClipManager) and emits `state_changed`,
        so the operator counter overlay updates within one event-loop
        tick of the operator pressing the button.
        """
        self.operator_controller.refresh_recording_state()
        self.referee_controller.refresh_recording_state()

    def mark_next_play(self) -> None:
        """Close the currently-open clip and open the next play.

        Wired to the operator's Next Play button. Captures
        `session_clock.now_session_time_ns()` at the press moment so
        the clip boundary aligns with what the operator just saw on
        screen.

        No-op when:
          - recording isn't active (no current clip to advance)
          - the coordinator was constructed without a `ClipManager`
            (older test paths)
          - `session_clock` isn't attached
        """
        # Phase 10.F: shutdown drain may already be running; ignore.
        if getattr(self, "_shutting_down", False):
            return
        if not self._recording_manager.is_any_recording():
            self._emit_clip_status(
                "Start game recording before marking a play boundary."
            )
            return
        if self.clip_manager is None or self.session_clock is None:
            return
        next_clip = self.clip_manager.mark_next_play(
            self.session_clock.now_session_time_ns()
        )
        if next_clip is not None and next_clip.play_number is not None:
            self._emit_clip_status(f"Play #{next_clip.play_number} started.")
            # Phase 14.D: opening a new play clears any active
            # challenge lockout. Per spec, the referee window stays
            # paused at the current position — no auto-jump to live.
            self._clear_challenge_lockout()
        self._refresh_clip_state()

    def mark_timeout(self) -> None:
        """Close the currently-open clip and open a timeout clip.

        Wired to the operator's Time-out button. Rejected before
        the first Next Play press of the game (ClipManager surfaces
        the rejection as a returned None).
        """
        if getattr(self, "_shutting_down", False):
            return
        if not self._recording_manager.is_any_recording():
            self._emit_clip_status(
                "Start game recording before marking a timeout."
            )
            return
        if self.clip_manager is None or self.session_clock is None:
            return
        next_clip = self.clip_manager.mark_timeout(
            self.session_clock.now_session_time_ns()
        )
        if next_clip is not None:
            self._emit_clip_status("Timeout started.")
            # Phase 14.D: time-out clears the challenge lockout
            # (same rule as Next Play). The referee stays paused.
            self._clear_challenge_lockout()
        else:
            self._emit_clip_status(
                "Timeout unavailable until the first play has started."
            )
        self._refresh_clip_state()

    def mark_challenge(self) -> None:
        """Close the currently-open clip and open a challenge clip.

        Wired to the operator's Challenge button. Rejected before
        the first Next Play press AND when the current clip is
        already a challenge (no back-to-back challenges per spec).

        Phase 14.D: on success, also installs the challenge lockout
        fence on the referee controller. The fence pins the referee
        window to `[play.start, play.end]` until a later
        `mark_next_play` / `mark_timeout` / `stop_game` clears it.
        The operator controller is `live_only` so no fence applies.
        """
        if getattr(self, "_shutting_down", False):
            return
        if not self._recording_manager.is_any_recording():
            self._emit_clip_status(
                "Start game recording before starting a challenge."
            )
            return
        if self.clip_manager is None or self.session_clock is None:
            return
        challenges = getattr(self, "challenge_manager", None)
        if challenges is not None and challenges.is_active:
            # The details screen of the previous challenge is still open;
            # it must be finished (or discarded) first.
            self._emit_clip_status(
                "Finish the open challenge (Challenge Done) before starting another."
            )
            return
        now_ns = self.session_clock.now_session_time_ns()
        next_clip = self.clip_manager.mark_challenge(now_ns)
        if next_clip is not None:
            self._emit_clip_status("Challenge started.")
            # Phase 14.D: fence the referee at the just-closed play's
            # bounds and notify the play badge to flip red. The
            # bounds come from ClipManager's in-memory cache so
            # this is hot-path cheap.
            bounds = self.clip_manager.last_play_bounds()
            if bounds is not None:
                start_ns, end_ns = bounds
                self.referee_controller.replay_current_play(start_ns, end_ns)
                self._challenge_active = True
                self.signals.challenge_state_changed.emit(True)
            # Open the details screen's record: the timer starts now.
            self._start_challenge_record(next_clip, now_ns)
        else:
            self._emit_clip_status(
                "Challenge unavailable (no play started, or already in a challenge)."
            )
        self._refresh_clip_state()

    # ------------------------------------------------------------------
    # Challenge details (who challenged, category, outcome, timer)
    # ------------------------------------------------------------------

    def _start_challenge_record(self, challenge_clip: Any, now_ns: int) -> None:
        """Open the details record for the challenge that just started."""
        challenges = getattr(self, "challenge_manager", None)
        if challenges is None:
            return
        challenges.start(
            session_id=challenge_clip.session_id,
            game_subdir=challenge_clip.game_subdir,
            clip_number=challenge_clip.clip_number,
            # The challenge clip has no play number of its own; the play
            # that was just reviewed is the last one opened.
            play_number=self.clip_manager.current_play_number(),
            now_session_time_ns=now_ns,
        )
        self.signals.challenge_details_started.emit()
        self._announce_review_plays(challenges.active.play_number)

    def _closed_play_numbers(self) -> list[int]:
        """Play numbers the referee can review, oldest first.

        A failure reading the clips is logged and gives an empty list: it
        must never break the Challenge press that is asking.
        """
        try:
            return [
                int(clip.play_number)
                for clip in self.clip_manager.closed_plays()
                if clip.play_number is not None
            ]
        except Exception:
            LOGGER.exception("could not list the plays available for review")
            return []

    def _announce_review_plays(
        self, selected_play_number: int | None, plays: list[int] | None = None
    ) -> None:
        """Tell the referee's play selector what can be reviewed."""
        if plays is None:
            plays = self._closed_play_numbers()
        if selected_play_number is None and plays:
            selected_play_number = plays[-1]
        if selected_play_number is None:
            return
        self.signals.challenge_review_changed.emit(int(selected_play_number), plays)

    def review_challenge_play(self, play_number: int) -> bool:
        """Point the referee at another play of the game during a challenge.

        Wired to the referee's play selector. The operator may have pressed
        Next Play before the challenge was called, so the play to review is
        often an earlier one than the challenge opened on. Re-installs the
        referee's replay fence on that play (paused at its start, like the
        Challenge press does) and records it as the play under review on
        the open challenge.

        Only works while the challenge lockout is active; returns False
        (and does nothing) otherwise or when the play is unknown.
        """
        if getattr(self, "_shutting_down", False):
            return False
        if not getattr(self, "_challenge_active", False):
            return False
        closed = self.clip_manager.closed_plays()
        match = next((clip for clip in closed if clip.play_number == play_number), None)
        if match is None:
            self._emit_clip_status(f"Play {play_number} is not available to review.")
            return False
        self.referee_controller.replay_current_play(
            match.start_session_time_ns, match.end_session_time_ns
        )
        challenges = getattr(self, "challenge_manager", None)
        if challenges is not None:
            challenges.set_play_number(play_number)
        self._emit_clip_status(f"Reviewing play {play_number}.")
        self._announce_review_plays(
            play_number, [int(clip.play_number) for clip in closed if clip.play_number is not None]
        )
        return True

    def challenge_team_names(self) -> dict[str, str]:
        """Names offered as "team who challenged", keyed by side ("A" / "B").

        These are the Team A / Team B values stored by the pre-match
        dialog. A blank or missing name falls back to "Team A" / "Team B"
        so the operator always has two buttons to press.
        """
        match = getattr(self._settings, "match_details", None)
        team_a = (match.team_a if match is not None else None) or "Team A"
        team_b = (match.team_b if match is not None else None) or "Team B"
        return {TEAM_A: team_a, TEAM_B: team_b}

    def challenge_elapsed_seconds(self) -> float | None:
        """Seconds on the open challenge's timer, or None if none is open."""
        challenges = getattr(self, "challenge_manager", None)
        if challenges is None or self.session_clock is None:
            return None
        return challenges.elapsed_seconds(self.session_clock.now_session_time_ns())

    def complete_challenge(
        self, team_side: str, category: str, outcome: str
    ) -> ChallengeRecord | None:
        """Finish the open challenge: stop the timer and store the details.

        Wired to the Challenge Done button. Returns the stored record, or
        None when no challenge is open. Raises `ChallengeError` for a
        missing or unknown choice and `OSError` when `challenges.json`
        cannot be written; in both cases the challenge stays open so the
        operator can fix it and press Done again (the timer stays frozen
        at the first press).

        Also ends the referee's challenge lockout and returns the referee
        to live, the same as Next Play does. The `challenge` clip itself
        is untouched: it still ends on Next Play or Time-out.
        """
        challenges = getattr(self, "challenge_manager", None)
        if challenges is None or not challenges.is_active:
            return None
        paths = self._session_manager.get_active_session_paths()
        if paths is None or self.session_clock is None:
            return None
        store = ChallengeStore(challenges_path(paths.root_dir), paths.session_id)
        active = challenges.active
        assert active is not None
        names = self.challenge_team_names()
        record = challenges.build_record(
            challenge_number=store.next_number(active.game_subdir),
            team_side=team_side,
            team_name=names.get(team_side, ""),
            category=category,
            outcome=outcome,
            now_session_time_ns=self.session_clock.now_session_time_ns(),
        )
        store.append(record)  # raises OSError; the challenge stays open
        challenges.finish()
        LOGGER.info(
            "challenge recorded: %s #%d play=%s team=%s category=%r outcome=%r "
            "elapsed=%.3fs",
            record.game_subdir,
            record.challenge_number,
            record.play_number,
            record.team,
            record.category,
            record.outcome,
            record.elapsed_seconds,
        )
        self._clear_challenge_lockout()
        self.signals.challenge_details_finished.emit()
        self._emit_clip_status(
            f"Challenge recorded: {record.team}, {record.outcome} "
            f"({int(record.elapsed_seconds // 60)}:{int(record.elapsed_seconds % 60):02d})."
        )
        self._refresh_clip_state()
        return record

    def discard_challenge(self) -> None:
        """Drop the open challenge without storing anything (a mis-press)."""
        challenges = getattr(self, "challenge_manager", None)
        if challenges is None or challenges.discard() is None:
            return
        LOGGER.info("challenge discarded without a record")
        self._clear_challenge_lockout()
        self.signals.challenge_details_finished.emit()
        self._emit_clip_status("Challenge discarded; nothing was recorded.")
        self._refresh_clip_state()

    def game_elapsed_seconds(self) -> float | None:
        """Seconds since the operator pressed Begin Game, for "Elapsed: h:mm".

        Counts while the game is recording and holds its final value after
        End Game. None until a game has begun.
        """
        started = getattr(self, "_game_started_ns", None)
        if started is None or self.session_clock is None:
            return None
        ended = getattr(self, "_game_ended_ns", None)
        end = ended if ended is not None else self.session_clock.now_session_time_ns()
        return max(0.0, (end - started) / 1e9)

    def _clear_challenge_lockout(self) -> None:
        """Phase 14.D: drop the challenge fence if one is installed.

        Called from every lockout-clear path: `mark_next_play`,
        `mark_timeout`, and the stop branch of
        `toggle_long_session_recording`. Idempotent — safe to call
        when no fence is active. The `getattr` defaults absorb test
        stubs that bypass `__init__` via `__new__`.

        Phase 14.F.1: after dropping the fence, snap the referee
        controller back to the live edge. The referee window's
        purpose is to watch live by default and only review on demand
        during a challenge; once the challenge ends, the natural
        state is live again. Without this, the referee was left
        paused at the end of the just-reviewed play and had to
        manually return — confusing during a fast-moving game.
        """
        if not getattr(self, "_challenge_active", False):
            return
        self.referee_controller.clear_clip_bounds()
        self.referee_controller.jump_to_live()
        self._challenge_active = False
        signals = getattr(self, "signals", None)
        if signals is not None:
            signals.challenge_state_changed.emit(False)

    def toggle_clip_mark(self) -> None:
        """Flip the `marked` flag on the currently-open clip.

        Wired to the operator's Mark Play button. The flag is
        consumed by downstream tooling outside Phase 14 scope.
        """
        if getattr(self, "_shutting_down", False):
            return
        if self.clip_manager is None:
            return
        updated = self.clip_manager.toggle_clip_mark()
        if updated is not None:
            status = "marked" if updated.marked else "unmarked"
            self._emit_clip_status(f"Clip {status}.")
        self._refresh_clip_state()

    def _manifest_match(self) -> dict[str, str | None] | None:
        """The pre-match details for `session.json`, or None without a dialog."""
        match = getattr(self._settings, "match_details", None)
        return match.to_manifest_dict() if match is not None else None

    def _manifest_cameras(self) -> list[dict[str, object]]:
        """The enabled cameras for `session.json`, in viewport order.

        `short_name` is the feed's display name, which the pre-match
        layout has already replaced with the operator's short name.
        """
        return [
            {
                "feed_id": feed.feed_id,
                "short_name": feed.display_name,
                "viewport_order": position,
            }
            for position, feed in enumerate(self.feed_registry.get_enabled_feeds(), start=1)
        ]

    def initialize(self, *, resume_session_id: str | None = None) -> None:
        """Start storage, ingest, and playback sessions.

        Crash-recovery scan + §11.4 dirty-session prompt run *before*
        this method (in the application bootstrap) so the operator can
        resolve each dirty session before a new one is created. By the
        time `initialize` runs, all manifests on disk are in
        `finalized` / `created` / `archived` states.

        `resume_session_id`: when set, the coordinator adopts the named
        session instead of creating a new one. The §11.4 Resume action
        wires this through. The pre-crash `SegmentIndex` is rebuilt
        from SQLite so replay queries can address surviving segments,
        and each feed's `PipelineManager` is told to start its segment
        counter past the highest existing `segment_NNNNN.mkv` on disk
        so resumed recording doesn't collide.
        """
        if self._session_started:
            return
        if resume_session_id is not None:
            session_paths = self._session_manager.adopt_session(
                resume_session_id,
                match=self._manifest_match(),
                cameras=self._manifest_cameras(),
            )
            self._populate_segment_index_from_resume(session_paths.session_id)
            # Phase 7.D: detect the crashed game and rebase the new
            # SessionClock past its latest session_time so the first
            # Start press can continue the crashed game in the same
            # folder, with pre-crash + post-resume segments treated
            # as one continuous game by the per-game filter.
            self._setup_resume_continuation(session_paths)
        else:
            session_paths = self._session_manager.start_new_session(
                self.feed_registry.build_session_label(),
                match=self._manifest_match(),
                cameras=self._manifest_cameras(),
            )
        assert session_paths.logs_dir is not None  # set by SessionPaths.__post_init__
        default_health_log().open(
            session_paths.logs_dir / "health_events.jsonl",
            session_paths.session_id,
        )
        self._emit_disk_budget_health_event()
        for runtime in self._feed_runtimes.values():
            runtime.start(session_paths)
        self.referee_controller.initialize(session_paths.session_id)
        self.operator_controller.initialize(session_paths.session_id)
        self.telemetry_hub.set_disk_path(self._settings.base_data_dir)
        self.telemetry_hub.start(_qt_periodic_registrar)
        self._session_started = True

    def _check_disk_preflight(self, recording_dir: Path) -> bool:
        """Phase 10.C: refuse Start when free space < grace window.

        Returns True when sufficient (Start may proceed). On
        insufficient: records a `disk_full_blocked` health event,
        emits a status message, and returns False so the caller bails
        without driving any state transitions.
        """
        feed_defs = [runtime.feed for runtime in self._feed_runtimes.values()]
        result = evaluate_disk_preflight(
            recording_dir,
            feed_defs,
            self._settings,
            disk_usage_fn=self._disk_usage_fn,
        )
        if result.sufficient:
            return True
        free_mb = result.free_bytes / (1024.0 * 1024.0)
        required_mb = result.required_bytes / (1024.0 * 1024.0)
        message = (
            f"Disk too full to start recording: {free_mb:.0f} MB free, "
            f"{required_mb:.0f} MB required for {result.grace_seconds:.0f}s "
            f"grace window."
        )
        log = default_health_log()
        if not log.has_open_event(category="disk_full_blocked", feed_id=None):
            log.record(
                severity=HealthSeverity.ERROR,
                category="disk_full_blocked",
                message=message,
                metadata={
                    "free_bytes": result.free_bytes,
                    "required_bytes": result.required_bytes,
                    "grace_seconds": result.grace_seconds,
                    "estimated_mb_s": round(result.estimated_mb_s, 3),
                },
            )
        self.referee_controller.signals.status_message.emit(
            "Cannot start recording: insufficient free disk space."
        )
        LOGGER.warning("disk preflight refused Start: %s", message)
        return False

    def _clear_disk_full_blocked_marker(self) -> None:
        """Drop the `disk_full_blocked` open marker on a successful Start."""
        log = default_health_log()
        if log.has_open_event(category="disk_full_blocked", feed_id=None):
            log.clear_open_event(category="disk_full_blocked", feed_id=None)

    def _emit_disk_budget_health_event(self) -> None:
        """Surface a Phase 7.A disk-budget WARN / OVER verdict as a health event.

        The verdict was computed during `build_default_application_coordinator`
        (so the log line beats any feed startup noise); the JSONL log
        isn't open until `initialize()` has called `default_log().open(...)`,
        so the event itself is recorded here.
        """
        assessment = self.disk_budget
        if assessment is None or assessment.verdict is BudgetVerdict.OK:
            return
        category = (
            "disk_budget_over"
            if assessment.verdict is BudgetVerdict.OVER_BUDGET
            else "disk_budget_warn"
        )
        severity = (
            HealthSeverity.ERROR
            if assessment.verdict is BudgetVerdict.OVER_BUDGET
            else HealthSeverity.WARNING
        )
        default_health_log().record(
            severity=severity,
            category=category,
            message=(
                f"estimated recording write throughput {assessment.estimated_mb_s:.1f} MB/s "
                f"vs budget {assessment.budget_mb_s:.1f} MB/s "
                f"({assessment.feed_count} feed(s))"
            ),
            metadata={
                "estimated_mb_s": round(assessment.estimated_mb_s, 3),
                "budget_mb_s": round(assessment.budget_mb_s, 3),
                "feed_count": assessment.feed_count,
            },
        )

    # Small gap appended to the rebase anchor so post-resume session
    # times are STRICTLY greater than any pre-crash value. 1ms is more
    # than enough to dodge floating-point or coarse-clock equality.
    _RESUME_REBASE_GAP_NS = 1_000_000

    def _setup_resume_continuation(self, session_paths) -> None:
        """Phase 7.D: prepare the first Start after Resume to continue
        the crashed game.

        Walks the session's `recording/` directory for the highest
        `game_NNN/` folder (the crashed game), filters loaded
        segments to that folder, and computes:

        - earliest `start_session_time_ns` across the crashed game's
          segments — used as the per-game filter value when the
          operator presses Start, so pre-crash content stays visible
          to replay.
        - latest `end_session_time_ns` across the crashed game's
          segments — used to rebase the new `SessionClock` past it,
          so post-resume session_time is strictly greater than
          pre-crash and integer comparison stays meaningful.

        No-op (continuation stays None) if any of:
        - the recording dir doesn't exist or has no `game_NNN/` folder
        - no loaded segment lives under the crashed game folder
        - none of those segments have populated session-time fields
          (legacy / pre-5.A rows can't anchor the rebase)
        - no SessionClock is attached (test fixtures only)
        """
        if self.session_clock is None:
            return
        recording_root = session_paths.recording_dir
        if not recording_root.exists():
            return
        crashed_game_index = find_next_game_index(recording_root) - 1
        if crashed_game_index < 1:
            return
        crashed_game_subdir = GAME_DIR_FORMAT.format(crashed_game_index)
        crashed_game_segments = list(
            self._segments_under_game_subdir(crashed_game_subdir)
        )
        if not crashed_game_segments:
            return
        starts = [
            s.start_session_time_ns
            for s in crashed_game_segments
            if s.start_session_time_ns is not None
        ]
        ends = [
            s.end_session_time_ns
            for s in crashed_game_segments
            if s.end_session_time_ns is not None
        ]
        if not starts or not ends:
            return
        game_start_ns = min(starts)
        game_end_ns = max(ends)
        rebase_anchor_ns = game_end_ns + self._RESUME_REBASE_GAP_NS
        self.session_clock.rebase(rebase_anchor_ns)
        self._resume_continuation = _ResumeContinuation(
            game_subdir=crashed_game_subdir,
            game_start_session_time_ns=game_start_ns,
        )
        # Phase 14.A: auto-close any clip whose end_session_time_ns
        # is NULL (the operator never marked the close because the
        # app crashed). Use the latest finalized segment's end as
        # the fallback. This must run BEFORE the next `start_game`
        # so ClipManager can read the most-recently-closed clip to
        # decide what type to continue with on resume.
        if self.clip_manager is not None:
            self.clip_manager.auto_close_open_clips_for_session(
                session_id=session_paths.session_id,
                fallback_end_session_time_ns=game_end_ns,
            )
        LOGGER.info(
            "resume continuation: game=%s pre_crash_segments=%d game_start_ns=%d "
            "rebased_clock_to_ns=%d",
            crashed_game_subdir,
            len(crashed_game_segments),
            game_start_ns,
            rebase_anchor_ns,
        )

    def _segments_under_game_subdir(self, game_subdir: str):
        """Yield loaded segments whose file_path lies under `game_subdir`.

        Matches by path component to avoid the `game_001` / `game_0011`
        substring trap. Segments under the legacy flat layout
        (`recording/<feed_id>/...`) never match — pre-Phase-4.E
        sessions can't be resumed into the per-game continuation flow,
        which is correct because they have no game folder to continue.
        """
        for feed_id in self.segment_index.feed_ids():
            for segment in self.segment_index.all_for_feed(feed_id):
                if game_subdir in Path(segment.file_path).parts:
                    yield segment

    def _populate_segment_index_from_resume(self, session_id: str) -> None:
        """Seed the in-memory `SegmentIndex` from SQLite for an adopted session.

        Without this, replay queries against the resumed session would
        only see segments produced *after* resume — pre-crash segments
        would be invisible until they were re-added by some other path.
        Loads `complete` and `dirty` rows; quarantined / corrupt rows
        stay excluded.
        """
        db = self._session_manager.get_metadata_db()
        loaded = load_segment_index_for_session(db, session_id)
        for feed_id in loaded.feed_ids():
            for segment in loaded.all_for_feed(feed_id):
                self.segment_index.add(segment)

    def stop_live_video(self) -> None:
        """Blank both windows' video and stop every feed, for post-processing.

        Called once Post-process & Exit has started processing. That screen
        only leads to quitting, so nothing here can be restarted: previews,
        NDI input and replay all stop, and later operator actions are ignored.
        Recording must already be stopped. `shutdown()` still runs at exit
        and repeats these stops, which are all safe to repeat.
        """
        if getattr(self, "_shutting_down", False):
            return
        self._shutting_down = True
        LOGGER.info("post-processing: stopping live video on all feeds")
        # Blank first, so the tiles never show a frozen picture while the
        # pipelines are torn down.
        self.referee_renderer.blank()
        self.operator_renderer.blank()
        # Telemetry before the feeds, so feeds stopped on purpose aren't
        # sampled as outages.
        self.telemetry_hub.stop()
        self.referee_controller.shutdown()
        self.operator_controller.shutdown()
        for runtime in self._feed_runtimes.values():
            try:
                runtime.stop()
            except Exception:
                LOGGER.exception(
                    "stop_live_video: stop raised for feed=%s", runtime.feed.feed_id
                )
        LOGGER.info("post-processing: live video stopped")

    def shutdown(self) -> None:
        """Stop playback sessions and feed runtimes.

        Phase 10.F: when a game is in flight, drive the same clean stop
        sequence the operator's Stop press uses (`split-now` ritual via
        `disable_file_recording` + RecordingState `STOPPING_RECORDING →
        FINALIZING → NOT_RECORDING`) before tearing the runtimes down.
        Otherwise the in-flight segment lacks a matroskamux trailer and
        startup recovery on the next launch flags a needless dirty
        session.

        Order matters:
          1. `_shutting_down = True` so any concurrent UI clicks
             short-circuit (per `PlaybackController` shutdown gate +
             coordinator action gates below).
          2. `telemetry_hub.stop()` so saturation rules don't fight us
             during finalize.
          3. PlaybackController shutdown (timers down before transport
             gate triggers).
          4. Per-feed `disable_file_recording` if recording was active,
             then drive RecordingState through its terminal arc.
          5. Existing teardown path (`runtime.stop()`,
             `session_manager.close()`, `health_log.close()`).

        Per-feed exceptions during the drain are caught and logged
        (don't deadlock shutdown on a single broken feed); a SIGKILL
        or power loss falls through to the §11.4 dirty-session
        recovery path on next launch as before.
        """
        self._shutting_down = True
        challenges = getattr(self, "challenge_manager", None)
        if challenges is not None and challenges.is_active:
            # Nothing has been written for an unfinished challenge, so it
            # is lost at exit. Say so in the log rather than silently.
            LOGGER.warning(
                "shutdown with an unfinished challenge; its details were "
                "not recorded"
            )
        self.telemetry_hub.stop()
        self.referee_controller.shutdown()
        self.operator_controller.shutdown()
        self._drain_active_recording_locked()
        for runtime in self._feed_runtimes.values():
            runtime.stop()
        self._session_manager.close()
        default_health_log().close()

    def _drain_active_recording_locked(self) -> None:
        """Phase 10.F: clean-stop a recording in flight at shutdown."""
        if not self._recording_manager.is_any_recording():
            return
        recording_sm = self._recording_manager.recording_state
        try:
            recording_sm.transition_to(RecordingState.STOPPING_RECORDING)
        except Exception:
            LOGGER.exception("shutdown drain: STOPPING_RECORDING transition raised")
        for runtime in self._feed_runtimes.values():
            try:
                runtime.pipeline_manager.disable_file_recording()
            except Exception:
                LOGGER.exception(
                    "shutdown drain: disable_file_recording raised for feed=%s",
                    runtime.feed.feed_id,
                )
        try:
            recording_sm.transition_to(RecordingState.FINALIZING)
            recording_sm.transition_to(RecordingState.NOT_RECORDING)
        except Exception:
            LOGGER.exception(
                "shutdown drain: FINALIZING/NOT_RECORDING transitions raised"
            )
        # Phase 14.A parity with operator Stop: close any open clip
        # so its end-time is captured before the session manifest closes.
        if self.clip_manager is not None and self.session_clock is not None:
            try:
                self.clip_manager.stop_game(
                    self.session_clock.now_session_time_ns()
                )
            except Exception:
                LOGGER.exception("shutdown drain: clip_manager.stop_game raised")
        # Drop the per-game replay scope so any future read-back from
        # the persisted state doesn't carry a stale anchor.
        try:
            self.replay_store.set_current_game_start_session_time(None)
        except Exception:
            LOGGER.debug(
                "shutdown drain: replay_store reset raised", exc_info=True
            )
        # If the session manifest is still in RECORDING, drop it to
        # STOPPED before SessionManager.close() drives FINALIZED. The
        # state-machine transitions table only allows
        # STOPPED → FINALIZED and RECORDING → FINALIZED — both are
        # legal — but driving through STOPPED keeps the manifest's
        # state arc consistent with the operator's Stop press.
        session_sm = self._session_manager.get_active_session_state()
        if session_sm is not None and session_sm.state == SessionState.RECORDING:
            try:
                session_sm.transition_to(SessionState.STOPPED)
            except Exception:
                LOGGER.exception("shutdown drain: session STOPPED transition raised")


def build_default_application_coordinator(
    settings: AppSettings,
    session_manager: SessionManager,
    *,
    referee_renderer: MultiFeedOutputRenderer,
    operator_renderer: MultiFeedOutputRenderer,
) -> ApplicationCoordinator:
    """Build the default coordinator graph for the current app."""
    feed_registry = FeedRegistry.build_default(settings)
    enabled_feeds = feed_registry.get_enabled_feeds()

    # Phase 7.A: estimate aggregate disk-write throughput against the
    # configured budget and log it before any feed starts. Health-event
    # emission is deferred until `initialize()` opens the JSONL log.
    disk_budget = assess_disk_budget(enabled_feeds, settings)
    _log_disk_budget_assessment(disk_budget)

    recording_manager = RecordingManager()
    # Phase 10.D: hand the budget to the telemetry hub so it can fire
    # `disk_slow` when the sampled write rate exceeds it for ≥ 3 ticks.
    telemetry_hub = TelemetryHub(disk_budget_mb_s=settings.disk_budget_mb_s)
    segment_index = SegmentIndex()
    # Slice 5.A: one monotonic session clock for the whole app run. Each
    # PipelineManager uses it to stamp `pts_to_session_offset_ns` on
    # finalized segments so the replay layer can resolve session-time
    # to a per-feed `(segment, offset)` pair.
    session_clock = SessionClock()
    # Phase 14.A: per-game clip boundary tracker. Owns the
    # currently-open clip and persists boundary transitions to the
    # `clips` table.
    clip_manager = ClipManager(session_manager.get_metadata_db())
    feed_runtimes: dict[str, FeedRuntime] = {}

    # Slice 3.B: tell the telemetry hub how to drive saturation-based
    # transitions before any feed registers a sampler.
    telemetry_hub.register_recording_state(recording_manager.recording_state)

    for feed in feed_registry.get_enabled_feeds():
        source = build_source_for_feed(settings, feed)
        preview_output = PreviewOutput()
        pipeline_manager = PipelineManager(
            source=source,
            preview_output=preview_output,
            audio_enabled=settings.enable_embedded_audio,
            live_audio_monitor_enabled=settings.live_audio_monitor_enabled,
            recording_enabled=settings.recording_enabled,
            recording_segment_duration_seconds=settings.recording_segment_duration_seconds,
            recording_codec=settings.recording_codec,
            recording_container=settings.recording_container,
            recording_audio_enabled=settings.recording_audio_enabled,
            audio_bitrate=settings.audio_bitrate,
            force_python_push_preview=settings.force_python_push_preview,
            media_hardware_acceleration=settings.media_hardware_acceleration,
            preview_queue_policy=settings.media_preview_queue_policy,
            recording_queue_policy=settings.media_recording_queue_policy,
            encoder_settings=settings.recording_encoder_settings,
        )
        feed_metrics = telemetry_hub.register(feed.feed_id, feed.display_name)
        feed_metrics.set_pipeline_mode(source.pipeline_mode.value)
        pipeline_manager.set_feed_metrics(feed_metrics)
        feed_state = make_feed_state_machine(feed.feed_id, feed.display_name)
        pipeline_manager.set_feed_state(feed_state)
        # Phase 10.C: pipeline_manager drives RecordingState →
        # RECORDING_ERROR on ENOSPC bus errors.
        pipeline_manager.set_recording_state(recording_manager.recording_state)
        telemetry_hub.register_feed_state(feed.feed_id, feed_state)
        # Slice 3.B: hub samples queue depths from this pipeline once
        # per log tick; the bound-method captures the pipeline_manager.
        telemetry_hub.register_queue_depth_sampler(
            feed.feed_id, pipeline_manager.sample_queue_depths
        )
        # Ingest `videorate` drop / duplicate counters (native feeds;
        # python_push feeds' sampler returns None).
        telemetry_hub.register_rate_conversion_sampler(
            feed.feed_id, pipeline_manager.sample_rate_conversion
        )
        # Slice 3.C: visible startup log line per feed. Production-mode
        # warning is emitted by the diagnostics widget once the UI is
        # up; the log line below is enough to make the transitional
        # state visible from a tail of stdout/log file too.
        mode = source.pipeline_mode.value
        suffix = " (transitional)" if mode == "python_push" else " (clean)"
        LOGGER.info(
            "feed=%s pipeline=%s%s app_mode=%s",
            feed.feed_id,
            mode,
            suffix,
            settings.app_mode,
        )
        if settings.app_mode == "production" and mode == "python_push":
            LOGGER.warning(
                "feed=%s is using the transitional python_push pipeline "
                "while app_mode=production; preview path is GIL-bound. "
                "See Phase 3.A.3 in docs/r3_app_architecture.md.",
                feed.feed_id,
            )
        # Slice 4.B: each PipelineManager writes finalized segment rows
        # into the shared SQLite + in-memory index when its splitmuxsink
        # rotates files (or recording stops).
        pipeline_manager.set_metadata_db(session_manager.get_metadata_db())
        pipeline_manager.set_segment_index(segment_index)
        pipeline_manager.set_session_clock(session_clock)
        runtime = FeedRuntime(
            feed=feed,
            source=source,
            pipeline_manager=pipeline_manager,
            feed_state=feed_state,
        )
        # Phase 11.A: pipeline_manager calls back into the runtime when
        # the bus catches an encoder negotiation failure, so the
        # rebuild runs on a fresh thread (not the bus thread) and
        # bypasses the source-side reconnect supervisor.
        pipeline_manager.set_encoder_fallback_handler(
            runtime.request_encoder_software_fallback
        )
        feed_runtimes[feed.feed_id] = runtime

    # NIC counters, per-camera ping and NDI sender visibility, logged as
    # `net ...` lines and summarised when a feed is lost. The hub starts and
    # stops it with the rest of telemetry. See docs/NETWORK_DIAGNOSTICS.md.
    network_diagnostics = build_network_diagnostics(
        feed_registry.get_enabled_feeds(),
        enabled=settings.network_diagnostics,
        interval_seconds=settings.network_diagnostics_interval_seconds,
    )
    if network_diagnostics is not None:
        telemetry_hub.set_network_diagnostics(network_diagnostics)

    return ApplicationCoordinator(
        settings=settings,
        session_manager=session_manager,
        feed_registry=feed_registry,
        feed_runtimes=feed_runtimes,
        recording_manager=recording_manager,
        telemetry_hub=telemetry_hub,
        referee_renderer=referee_renderer,
        operator_renderer=operator_renderer,
        segment_index=segment_index,
        session_clock=session_clock,
        disk_budget=disk_budget,
        clip_manager=clip_manager,
    )


def _log_disk_budget_assessment(assessment: DiskBudgetAssessment) -> None:
    """Emit one log line per Phase 7.A budget verdict.

    OK → INFO, WARN → WARNING, OVER_BUDGET → ERROR. Recording is still
    allowed under WARN/OVER (operator-overridable per §13); the
    diagnostics widget surfaces the verdict so it stays visible.
    """
    msg = (
        "disk budget: estimated %.1f MB/s vs budget %.1f MB/s "
        "across %d feed(s) — %s"
    )
    args = (
        assessment.estimated_mb_s,
        assessment.budget_mb_s,
        assessment.feed_count,
        assessment.verdict.value,
    )
    if assessment.verdict is BudgetVerdict.OVER_BUDGET:
        LOGGER.error(msg, *args)
    elif assessment.verdict is BudgetVerdict.WARN:
        LOGGER.warning(msg, *args)
    else:
        LOGGER.info(msg, *args)


def _qt_periodic_registrar(interval_seconds: float, callback) -> "callable":
    """`QTimer`-backed periodic registrar for `TelemetryHub.start()`."""
    from PySide6.QtCore import QTimer

    timer = QTimer()
    timer.setInterval(int(interval_seconds * 1000))
    timer.timeout.connect(callback)
    timer.start()

    def cancel() -> None:
        timer.stop()
        timer.timeout.disconnect(callback)

    return cancel
