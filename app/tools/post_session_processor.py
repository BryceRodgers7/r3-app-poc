"""Post-session MP4 processor (Phase 8).

Phase 8.A — CLI scaffold + session validation:

  - Accept a session folder as input.
  - Refuse to run on active / dirty / non-finalized sessions.
  - File-lock the session for the duration of the run so two
    concurrent processes can't trample each other.
  - Read the segments table and produce a plan grouped by
    `(game_subdir, feed_id)`.
  - Print the plan; do not encode (8.B + 8.C).

Usage::

    python -m app.tools.post_session_processor <session_path>

Exit codes:
  0 — success (plan printed)
  2 — validation failure (wrong state, lock held, missing manifest, etc.)
  1 — unexpected error (programmer bug, IO error)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from app.core.models import SEGMENT_STATE_COMPLETE, Segment
from app.core.session_state import SESSION_MANIFEST_FILENAME, SessionState
from app.storage.metadata_db import MetadataDb
from app.tools import mp4_encode

LOGGER = logging.getLogger(__name__)

# The lock and the output folder are shared with the stand-alone encoder
# (`app/tools/mp4_encode.py`), so the two cannot run on one session at once
# and both write to the same place.
LOCK_FILENAME = mp4_encode.LOCK_FILENAME
PROCESSED_DIRNAME = mp4_encode.PROCESSED_DIRNAME


class ValidationError(RuntimeError):
    """Raised when the session can't be processed.

    The CLI catches this and exits with code 2. Distinct from
    `RuntimeError` so callers (tests, future GUI integrations) can
    react to validation failures specifically.
    """


@dataclass(frozen=True, slots=True)
class LongFormPlanItem:
    """One long-form MP4 artifact the processor would produce."""

    game_subdir: str
    feed_id: str
    segment_count: int
    total_duration_ns: int
    output_path: Path
    # Phase 8.B: ordered absolute paths of the segments that will be
    # concatenated into `output_path`. Populated by `build_plan` from
    # the SegmentIndex; the encoder uses this rather than re-querying
    # the DB during export. Tuple for hashability + dataclass frozen.
    segment_paths: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class ProcessingPlan:
    """The full plan for a session."""

    session_id: str
    long_form: list[LongFormPlanItem]


# --------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns the process exit code.

    Exit codes:
      0 — success (all artifacts encoded, or `--dry-run`).
      1 — partial success (one or more artifacts failed to encode).
      2 — pre-flight failure (validation, missing DB, missing ffmpeg, lock held).
    """
    args = _parse_args(argv)
    _configure_logging(args.verbose)

    session_path = args.session_path.resolve()
    LOGGER.info("processing session %s", session_path)

    try:
        validate_session_state(session_path)
    except ValidationError as exc:
        LOGGER.error("validation failed: %s", exc)
        return 2

    db_path = (args.metadata_db or _default_metadata_db_path(session_path)).resolve()
    if not db_path.exists():
        LOGGER.error("metadata database not found at %s", db_path)
        return 2

    # Resolve ffmpeg up front (unless `--dry-run`) so a missing binary
    # fails before we acquire the lock or open the DB. Phase 8.C will
    # bring its own `dry_run` plumbing into the artifact persistence
    # layer; for 8.B it just short-circuits encoding.
    exporter: "LongFormExporter | None" = None
    if not args.dry_run:
        from app.tools.long_form_export import (
            FfmpegNotFoundError,
            LongFormExporter,
        )
        try:
            exporter = LongFormExporter(
                ffmpeg_path=args.ffmpeg_path, gpu=not args.no_gpu
            )
        except FfmpegNotFoundError as exc:
            LOGGER.error("%s", exc)
            return 2

    try:
        with acquire_lock(session_path):
            # Phase 8.C: keep the DB open through encoding so the
            # exporter can read the `successful_artifact_keys` set and
            # write `export_artifacts` rows. The plan-building scope
            # is unchanged — `build_plan` reads segments and is done.
            db = MetadataDb(db_path)
            try:
                plan = build_plan(db, session_path)
                print_plan(plan)
                if args.dry_run or not plan.long_form:
                    return 0
                assert exporter is not None
                from app.tools.long_form_export import export_all
                results = export_all(
                    exporter,
                    plan.long_form,
                    segment_paths_for=lambda item: list(item.segment_paths),
                    db=db,
                    session_id=plan.session_id,
                    force=args.force,
                )
                # Phase 8.D: write `<game>/plays.json` sidecars,
                # one per game in the plan. Independent of MP4
                # encoding success — a play-marker file is useful
                # forensically even if some encodes failed.
                from app.tools.clips_json_export import (
                    write_plays_sidecars_for_session,
                )
                game_subdirs = [item.game_subdir for item in plan.long_form]
                sidecars = write_plays_sidecars_for_session(
                    db, session_path, game_subdirs
                )
            finally:
                db.close()
    except ValidationError as exc:
        LOGGER.error("%s", exc)
        return 2

    succeeded = [r for r in results if r.status == "success"]
    failed = [r for r in results if r.status == "failed"]
    skipped = [r for r in results if r.status == "skipped"]
    print(
        f"\nExport complete: {len(succeeded)} succeeded, "
        f"{len(failed)} failed, {len(skipped)} skipped."
    )
    if sidecars:
        print(f"plays.json sidecars: {len(sidecars)} written.")
    for r in skipped:
        print(
            f"  SKIPPED {r.plan_item.game_subdir}/{r.plan_item.feed_id}: "
            f"prior success row exists (use --force to re-encode)"
        )
    for r in failed:
        print(
            f"  FAILED  {r.plan_item.game_subdir}/{r.plan_item.feed_id}: "
            f"{(r.error_message or 'unknown error').splitlines()[0]}"
        )
    return 0 if not failed else 1


def validate_session_state(session_path: Path) -> dict:
    """Read `session.json` and refuse anything other than `finalized`.

    Raises `ValidationError` with an explicit message naming the wrong
    state. Returns the parsed manifest dict on success — callers that
    want session metadata (created_at, finalized_at) can use the
    returned dict instead of re-reading the file.
    """
    manifest_path = session_path / SESSION_MANIFEST_FILENAME
    if not manifest_path.exists():
        raise ValidationError(
            f"no {SESSION_MANIFEST_FILENAME} at {manifest_path} — "
            f"is {session_path} actually a session folder?"
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError(
            f"{manifest_path} is not valid JSON: {exc}"
        ) from exc
    if not isinstance(manifest, dict):
        raise ValidationError(
            f"{manifest_path} is not a JSON object"
        )
    state = manifest.get("state")
    if state != SessionState.FINALIZED.value:
        # Use the SessionState enum so the error message matches the
        # actual state names the recording app writes. Unknown states
        # surface as-is rather than being silently rewritten.
        valid_states = {s.value for s in SessionState}
        if state in valid_states:
            raise ValidationError(
                f"session state is {state!r}; processor only runs on "
                f"{SessionState.FINALIZED.value!r} sessions. Use the "
                f"recording app's recovery dialog to finalize a "
                f"dirty/stopped session before processing."
            )
        raise ValidationError(
            f"session state is {state!r}; expected one of "
            f"{sorted(valid_states)}"
        )
    return manifest


@contextmanager
def acquire_lock(session_path: Path) -> Iterator[Path]:
    """Atomically claim `<session>/.processing.lock` for the duration.

    Delegates to `mp4_encode.session_lock`: created with `O_CREAT |
    O_EXCL` so two concurrent processors fail-fast rather than
    corrupting each other's outputs. The lock file holds the owner's
    PID, and a lock whose owner is no longer running (a crashed run) is
    reclaimed automatically instead of waiting for someone to delete it.

    Raises `ValidationError` when another live run holds the lock.
    """
    try:
        with mp4_encode.session_lock(session_path) as lock_path:
            yield lock_path
    except mp4_encode.SessionLockedError as exc:
        raise ValidationError(str(exc)) from exc


def build_plan(db: MetadataDb, session_path: Path) -> ProcessingPlan:
    """Group completed segments by (game_subdir, feed_id) into export plan items.

    Segments under the legacy flat layout (`recording/<feed_id>/...`,
    no `game_NNN/` parent) are skipped — Phase 8 only exports
    per-game artifacts and the flat layout has no game grouping.
    A `WARNING` is logged so the operator notices.

    Writing-state segments are excluded per §6.6 / §15.7 — a
    not-yet-finalized segment isn't safely readable.

    Each item's `output_path` is `<session>/processed/<date>_<time>_game<N>_
    <camera>.mp4`, with date, time and camera names read from `session.json`.
    """
    session_id = session_path.name
    segments = db.segments_for_session(session_id)
    grouped: dict[tuple[str, str], list[Segment]] = defaultdict(list)
    skipped_legacy = 0
    skipped_writing = 0
    for segment in segments:
        if segment.state != SEGMENT_STATE_COMPLETE:
            skipped_writing += 1
            continue
        game_subdir = _game_subdir_for_segment(segment)
        if game_subdir is None:
            skipped_legacy += 1
            continue
        grouped[(game_subdir, segment.feed_id)].append(segment)

    if skipped_legacy:
        LOGGER.warning(
            "skipped %d legacy flat-layout segments (no game_NNN/ parent)",
            skipped_legacy,
        )
    if skipped_writing:
        LOGGER.info(
            "skipped %d non-complete segments (state != %r)",
            skipped_writing,
            SEGMENT_STATE_COMPLETE,
        )

    items: list[LongFormPlanItem] = []
    processed_dir = session_path / PROCESSED_DIRNAME
    # Outputs are named from the session manifest, the same way the
    # stand-alone encoder names them: <date>_<time>_game<N>_<camera>.mp4,
    # flat in `processed/`.
    manifest = mp4_encode.read_manifest(session_path) or {}
    prefix = mp4_encode.filename_prefix(session_path, manifest)
    camera_names = mp4_encode.camera_names(manifest)
    taken: set[Path] = set()
    for (game_subdir, feed_id), segs in sorted(grouped.items()):
        # Sort segments by fragment_index so the concat order matches
        # the recording timeline rather than DB insert order.
        segs.sort(key=lambda s: s.fragment_index)
        total_duration_ns = sum(s.duration_ns for s in segs)
        output_path = mp4_encode.mp4_output_path(
            processed_dir, prefix, game_subdir, feed_id, camera_names, taken
        )
        items.append(
            LongFormPlanItem(
                game_subdir=game_subdir,
                feed_id=feed_id,
                segment_count=len(segs),
                total_duration_ns=total_duration_ns,
                output_path=output_path,
                segment_paths=tuple(Path(s.file_path) for s in segs),
            )
        )
    return ProcessingPlan(session_id=session_id, long_form=items)


def print_plan(plan: ProcessingPlan) -> None:
    """Render a plan to stdout in operator-friendly form."""
    print(f"Session: {plan.session_id}")
    if not plan.long_form:
        print("  (no exportable per-game segments found)")
        return
    print(f"Long-form artifacts to export: {len(plan.long_form)}")
    for item in plan.long_form:
        duration_s = item.total_duration_ns / 1_000_000_000
        print(
            f"  {item.game_subdir}/{item.feed_id}: "
            f"{item.segment_count} segments, "
            f"{duration_s:6.1f}s  ->  {item.output_path}"
        )


@dataclass(frozen=True, slots=True)
class PostProcessRunResult:
    """Outcome of a single in-app post-processing run.

    Phase 14.E: the `PostProcessDialog` shows `error_message` on
    failure and quits the app on success. `succeeded`/`failed`/`skipped`
    counts populate the dialog's final status text; an empty plan
    counts as success.
    """

    success: bool
    error_message: str | None
    succeeded: int
    failed: int
    skipped: int


# Finishes the "ffmpeg not found" message for the app (the CLI's own hint
# names `--ffmpeg`, which does not exist in a GUI).
IN_APP_FFMPEG_HINT = (
    "or set ffmpeg_path under [post_process] in app_settings.toml."
)


def preflight_post_process(
    *,
    metadata_db_path: Path,
    ffmpeg_path: Path | None = None,
) -> str | None:
    """Why `run_post_process` cannot work right now, or None if it can.

    Cheap (no encoding, no GPU test), so the app calls it **before** it stops
    the recording: a missing ffmpeg is then reported while the operator can
    still decide what to do, not after the game has already been stopped.
    The message is meant to be shown to the operator as is.
    """
    if not metadata_db_path.exists():
        return f"metadata database not found at {metadata_db_path}"
    try:
        mp4_encode.locate_tools(
            ffmpeg_path.resolve() if ffmpeg_path is not None else None,
            hint=IN_APP_FFMPEG_HINT,
        )
    except mp4_encode.FfmpegNotFoundError as exc:
        return str(exc)
    return None


def run_post_process(
    session_path: Path,
    *,
    metadata_db_path: Path | None = None,
    ffmpeg_path: Path | None = None,
    force: bool = False,
    gpu: bool = True,
    progress_callback: Callable[[int, int, str], None] | None = None,
    status_callback: Callable[[str], None] | None = None,
) -> PostProcessRunResult:
    """Phase 14.E: non-CLI entry point for the in-app modal.

    Same flow as `main()` minus argparse / logging.basicConfig / stdout
    plan-printing. Returns a `PostProcessRunResult` instead of an exit
    code so the dialog can render the outcome.

    `gpu=True` (the default) uses the Intel iGPU + NVIDIA GPU when a test
    encode shows they work, with a per-file CPU fallback; `gpu=False`
    encodes on the CPU only.

    `progress_callback` is forwarded into `export_all` and fires once
    per plan item. The callback receives `(processed, total, current)`
    where `current` is `"<game_subdir>/<feed_id>"`.

    `status_callback(text)` receives a short, human-readable line each
    time an item starts encoding, in two lines: what is encoding
    (`"Encoding game_001/ndi_1 (2 of 3)…"`) and which encode path is in use
    (`"Using Intel + NVIDIA GPUs (falls back to the CPU per file)"`). The
    GPU test encode runs when the first item starts, so a run where every
    item is already done never pays for it; "Checking GPU encoders…" is
    reported while it runs.

    Pre-flight validation (`preflight_post_process`):
      - metadata DB must exist
      - ffmpeg and ffprobe must resolve
      - no other processing run holds the session lock

    Note that the in-app path **does not** require the session
    manifest to be in `FINALIZED` state — the operator is running
    this from within the live app, so the session is still
    `STOPPED` (recording just ended) or `RECORDING`. The CLI's
    `main()` enforces FINALIZED for the post-shutdown retry path;
    the live app trusts that `toggle_long_session_recording()` has
    finalized all segments before this entry point runs.

    Errors are returned as `success=False, error_message=str` rather
    than raised — the dialog displays the message verbatim.
    """
    session_path = session_path.resolve()
    db_path = (
        metadata_db_path or _default_metadata_db_path(session_path)
    ).resolve()
    problem = preflight_post_process(
        metadata_db_path=db_path, ffmpeg_path=ffmpeg_path
    )
    if problem is not None:
        return PostProcessRunResult(False, problem, 0, 0, 0)

    # Import here to mirror the CLI's lazy resolution — keeps a missing
    # ffmpeg binary from breaking module import for unrelated callers.
    from app.tools.long_form_export import (
        FfmpegNotFoundError,
        LongFormExporter,
        export_all,
    )
    from app.tools.clips_json_export import write_plays_sidecars_for_session

    try:
        exporter = LongFormExporter(ffmpeg_path=ffmpeg_path, gpu=gpu)
    except FfmpegNotFoundError as exc:
        return PostProcessRunResult(False, str(exc), 0, 0, 0)

    encode_path_line: str | None = None

    def report_status(text: str) -> None:
        """Forward `text` plus the encode path, working the path out once.

        Called by `export_all` just before an item is encoded, which is the
        first moment `exporter.profiles` is worth computing.
        """
        nonlocal encode_path_line
        if encode_path_line is None:
            if gpu:
                status_callback("Checking GPU encoders…")
            encode_path_line = (
                f"Using {mp4_encode.describe_profiles(exporter.profiles)}"
            )
        status_callback(f"{text}\n{encode_path_line}")

    try:
        with acquire_lock(session_path):
            db = MetadataDb(db_path)
            try:
                plan = build_plan(db, session_path)
                if not plan.long_form:
                    # No artifacts to encode — sidecar pass still runs
                    # against any existing clips, but with no games in
                    # the plan there's nothing to write.
                    return PostProcessRunResult(True, None, 0, 0, 0)
                results = export_all(
                    exporter,
                    plan.long_form,
                    segment_paths_for=lambda item: list(item.segment_paths),
                    db=db,
                    session_id=plan.session_id,
                    force=force,
                    progress_callback=progress_callback,
                    status_callback=(
                        report_status if status_callback is not None else None
                    ),
                )
                game_subdirs = [item.game_subdir for item in plan.long_form]
                write_plays_sidecars_for_session(db, session_path, game_subdirs)
            finally:
                db.close()
    except ValidationError as exc:
        return PostProcessRunResult(False, str(exc), 0, 0, 0)
    except Exception as exc:
        LOGGER.exception("run_post_process: unexpected failure")
        return PostProcessRunResult(False, repr(exc), 0, 0, 0)

    succeeded = sum(1 for r in results if r.status == "success")
    failed = sum(1 for r in results if r.status == "failed")
    skipped = sum(1 for r in results if r.status == "skipped")
    if failed:
        first_error = next(
            (r.error_message for r in results if r.status == "failed"),
            "one or more artifacts failed to encode",
        )
        return PostProcessRunResult(
            False,
            first_error or "one or more artifacts failed to encode",
            succeeded,
            failed,
            skipped,
        )
    return PostProcessRunResult(True, None, succeeded, failed, skipped)


# --------------------------------------------------------------------
# Internals
# --------------------------------------------------------------------


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="post_session_processor",
        description=(
            "Generate MP4 deliverables from a finalized session's recording "
            "segments. Default behavior: validate, print the plan, encode "
            "each artifact via ffmpeg. Use `--dry-run` to skip encoding."
        ),
    )
    parser.add_argument(
        "session_path",
        type=Path,
        help="Path to the session folder, e.g. C:/SportsReplay/sessions/session_001",
    )
    parser.add_argument(
        "--metadata-db",
        type=Path,
        default=None,
        help=(
            "Override the metadata DB path (default: <session_path>/../../metadata.db)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the export plan and exit without encoding.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Re-encode artifacts even if a previous run already produced a "
            "successful export. Default behavior is idempotent — artifacts "
            "with a success row in `export_artifacts` are skipped."
        ),
    )
    parser.add_argument(
        "--ffmpeg-path",
        type=Path,
        default=None,
        help=(
            "Override the ffmpeg binary location. Default: PATH lookup via "
            "shutil.which. Useful on MSYS2 UCRT64 where ffmpeg may live at "
            "/ucrt64/bin/ffmpeg.exe but isn't on the Git Bash PATH."
        ),
    )
    parser.add_argument(
        "--no-gpu",
        action="store_true",
        help=(
            "Encode on the CPU only. By default the Intel iGPU (decode) and "
            "NVIDIA GPU (encode) are used when a test encode shows they work, "
            "with a per-file CPU fallback."
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Verbose logging (DEBUG level).",
    )
    return parser.parse_args(argv)


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def _default_metadata_db_path(session_path: Path) -> Path:
    """Return `<base>/metadata.db` given `<base>/sessions/<session_id>`.

    Mirrors `AppSettings.metadata_db_path` derivation: the recording
    app stores sessions under `base_data_dir/sessions/` and the DB at
    `base_data_dir/metadata.db`. Two parents up from the session
    folder lands at `base_data_dir`.
    """
    return session_path.parent.parent / "metadata.db"


def _game_subdir_for_segment(segment: Segment) -> str | None:
    """Return the `game_NNN` path component of `segment.file_path`, or None.

    Per-game layout is `<recording_dir>/<game_subdir>/<feed_id>/segment_*.mkv`.
    Legacy flat layout (`<recording_dir>/<feed_id>/segment_*.mkv`) has
    no `game_*` component — return None so the caller can skip.
    Path-component match (not substring) avoids the `game_001` ⊂
    `game_0011` trap.
    """
    for part in Path(segment.file_path).parts:
        if part.startswith("game_") and part[len("game_"):].isdigit():
            return part
    return None


if __name__ == "__main__":
    sys.exit(main())
