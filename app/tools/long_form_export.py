"""Phase 8.B — long-form MP4 export (DB-aware wrapper around the encode engine).

The encoding itself lives in `app/tools/mp4_encode.py`, a stdlib-only module
that also runs on its own. For each `(game_subdir, feed_id)` plan item this
module hands the item's completed segments to that engine, which:

  1. Drops empty segments and refuses the run if any other segment is still
     unreadable after a second look (ffmpeg's concat demuxer would silently
     cut it out).
  2. Trims the audio-only prefix games after the first start with.
  3. Encodes on the Intel iGPU + NVIDIA GPU when they work, falling back to
     the CPU per file (see `mp4_encode.plan_profiles`).
  4. Writes `<name>.partial.mp4`, checks its length against the segments, and
     only then renames it into place.

What stays here is what needs the metadata DB and the plan: the
`ExportResult` shape, `export_all`'s skip-if-already-done layer, the
`export_artifacts` rows, and the progress callback.

Source MKV files are read-only. Output goes to
`<session>/processed/<date>_<time>_game<N>_<camera>.mp4` (see
`post_session_processor.build_plan`).

ffmpeg and ffprobe are the dependency: install them with
`pacman -S mingw-w64-ucrt-x86_64-ffmpeg` on MSYS2 UCRT64 (or via
choco/scoop on Windows). `--ffmpeg-path` on the CLI overrides
auto-detection.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

from app.core.models import (
    EXPORT_KIND_LONG_FORM,
    EXPORT_STATUS_FAILED,
    EXPORT_STATUS_SUCCESS,
    ExportArtifact,
)
from app.storage.metadata_db import MetadataDb
from app.tools.mp4_encode import (
    EncodeJob,
    FfmpegNotFoundError,
    already_encoded,
    encode_job,
    locate_tools,
    plan_profiles,
)
from app.tools.post_session_processor import LongFormPlanItem

__all__ = [
    "ExportResult",
    "FfmpegNotFoundError",
    "LongFormExporter",
    "export_all",
]

LOGGER = logging.getLogger(__name__)

# Phase 8.C: per-run "skipped" status that's tracked in the result
# stream but NOT persisted to the export_artifacts table — skipping
# means an earlier successful row already covers this artifact, so
# inserting another would just be noise.
_RESULT_STATUS_SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class ExportResult:
    """Outcome of a single long-form export attempt.

    Phase 8.C: success / failed results are persisted into the
    `export_artifacts` table; `skipped` results indicate a prior
    successful artifact exists and the operator did not pass `--force`.

    `profile` names the encode path that produced the file (for example
    `qsv+nvenc` or `cpu`); it is logged but not persisted.
    """

    plan_item: LongFormPlanItem
    status: str  # 'success' | 'failed' | 'skipped'
    output_path: Path
    error_message: str | None = None
    size_bytes: int | None = None
    started_at: str | None = None
    finalized_at: str | None = None
    profile: str | None = None


class LongFormExporter:
    """Encodes `(game_subdir, feed_id)` plan items to MP4 via the shared engine."""

    def __init__(
        self,
        ffmpeg_path: Path | None = None,
        *,
        gpu: bool = True,
        profiles: Sequence[str] | None = None,
    ) -> None:
        """Locate ffmpeg/ffprobe (raising `FfmpegNotFoundError` on a miss).

        `gpu=False` restricts encoding to the CPU. `profiles` pins the exact
        profile chain and skips the GPU test-encode (used by tests); by
        default the chain is worked out lazily on the first export, so
        building an exporter, or a `--dry-run`, costs nothing.
        """
        override = ffmpeg_path.resolve() if ffmpeg_path is not None else None
        self._tools = locate_tools(override)
        self._gpu = gpu
        self._profiles: tuple[str, ...] | None = (
            tuple(profiles) if profiles is not None else None
        )

    @property
    def ffmpeg_path(self) -> Path:
        return Path(self._tools.ffmpeg)

    @property
    def profiles(self) -> tuple[str, ...]:
        """Encode profiles tried per file, best first (the CPU is last)."""
        if self._profiles is None:
            self._profiles = plan_profiles(self._tools, gpu=self._gpu)
            LOGGER.info("encode profiles, in order: %s", ", ".join(self._profiles))
        return self._profiles

    def export(
        self,
        plan_item: LongFormPlanItem,
        segment_paths: list[Path],
    ) -> ExportResult:
        """Encode one plan item. Returns a result; does not raise on
        encode failure (so a single bad segment doesn't abort the
        whole batch).
        """
        if not segment_paths:
            now = datetime.now(timezone.utc).isoformat()
            return ExportResult(
                plan_item=plan_item,
                status="failed",
                output_path=plan_item.output_path,
                error_message="no segments resolved on disk",
                started_at=now,
                finalized_at=now,
            )

        job = EncodeJob(
            label=f"{plan_item.game_subdir}/{plan_item.feed_id}",
            out=plan_item.output_path,
            segments=tuple(segment_paths),
        )
        outcome = encode_job(self._tools, job, self.profiles)
        return ExportResult(
            plan_item=plan_item,
            status=outcome.status,
            output_path=plan_item.output_path,
            error_message=outcome.error,
            size_bytes=outcome.size_bytes,
            started_at=outcome.started_at,
            finalized_at=outcome.finished_at,
            profile=outcome.profile,
        )


def export_all(
    exporter: LongFormExporter,
    plan_items: Iterable[LongFormPlanItem],
    segment_paths_for: "callable",
    *,
    db: MetadataDb | None = None,
    session_id: str | None = None,
    force: bool = False,
    progress_callback: Callable[[int, int, str], None] | None = None,
    status_callback: Callable[[str], None] | None = None,
) -> list[ExportResult]:
    """Run `exporter.export` for every plan item, collecting results.

    `segment_paths_for(plan_item)` is supplied by the caller (the CLI
    main) so this function stays decoupled from the SegmentIndex.

    Phase 8.C: when `db` and `session_id` are provided, this function
    becomes the persistence + idempotency point:

      - Before encoding, look up the set of `(kind, game_subdir, feed_id)`
        triples that already have a successful export row. An item in
        that set is returned as `status='skipped'` without invoking
        ffmpeg, **provided its MP4 is still on disk** and non-empty. A
        success row whose file was deleted is re-encoded. (An MP4 only
        ever appears under its final name after the engine has verified
        it, so a non-empty file is a complete one.)
      - After each encode attempt (success or failure), insert an
        `ExportArtifact` row. Failed attempts are NOT replaced or
        deleted on retry — every attempt persists, providing forensic
        history.
      - `force=True` ignores the success set and re-encodes everything.

    `db` and `session_id` are optional so existing callers / tests
    that only need the encode-and-collect-results flow keep working
    without DB plumbing.

    Phase 14.E: `progress_callback(processed, total, current_item)`
    fires once per plan item after the encode attempt (success,
    failure, or skip). `current_item` is `"<game_subdir>/<feed_id>"`.
    `processed` counts from 1; `total` is `len(plan_items)`. The
    in-app PostProcessDialog routes this onto its progress bar +
    status label; the CLI path passes None and behavior is unchanged.

    `status_callback(text)` fires *before* each item that will actually be
    encoded (not for skipped ones) with a line like
    `"Encoding game_001/ndi_1 (2 of 3)…"`, so the dialog can say what is
    running while it runs; `progress_callback` only fires once the item is
    done.
    """
    plan_items_list = list(plan_items)
    total = len(plan_items_list)
    persist = db is not None and session_id is not None
    if persist and not force:
        already_done = db.successful_artifact_keys(session_id)
    else:
        already_done = set()

    results: list[ExportResult] = []
    for index, plan_item in enumerate(plan_items_list, start=1):
        artifact_key = (
            EXPORT_KIND_LONG_FORM,
            plan_item.game_subdir,
            plan_item.feed_id,
        )
        has_success_row = artifact_key in already_done
        if has_success_row and already_encoded(plan_item.output_path):
            LOGGER.info(
                "skipping %s/%s — prior success row exists and %s is on disk "
                "(pass --force to re-encode)",
                plan_item.game_subdir,
                plan_item.feed_id,
                plan_item.output_path.name,
            )
            results.append(
                ExportResult(
                    plan_item=plan_item,
                    status=_RESULT_STATUS_SKIPPED,
                    output_path=plan_item.output_path,
                )
            )
        else:
            if has_success_row:
                LOGGER.warning(
                    "%s/%s has a success row but %s is missing; re-encoding",
                    plan_item.game_subdir,
                    plan_item.feed_id,
                    plan_item.output_path,
                )
            if status_callback is not None:
                try:
                    status_callback(
                        f"Encoding {plan_item.game_subdir}/{plan_item.feed_id} "
                        f"({index} of {total})…"
                    )
                except Exception:
                    LOGGER.exception("status_callback raised")
            segment_paths = segment_paths_for(plan_item)
            result = exporter.export(plan_item, segment_paths)
            results.append(result)
            if persist:
                _persist_result_locked(
                    db, session_id, plan_item, result
                )
        if progress_callback is not None:
            try:
                progress_callback(
                    index,
                    total,
                    f"{plan_item.game_subdir}/{plan_item.feed_id}",
                )
            except Exception:
                # A buggy callback (e.g. dialog torn down mid-run)
                # must not abort the export loop — log and continue.
                LOGGER.exception("progress_callback raised")
    return results


def _persist_result_locked(
    db: MetadataDb,
    session_id: str,
    plan_item: LongFormPlanItem,
    result: ExportResult,
) -> None:
    """Insert an `ExportArtifact` row mirroring `result`.

    'skipped' results never reach this function; only success/failure
    attempts are persisted. The artifact's `duration_ns` comes from
    the plan (sum of segment durations) — the actual MP4 duration may
    differ slightly due to encoder timing, but the plan value is the
    authoritative "intended" duration and is what the operator sees
    in the readout.
    """
    status = (
        EXPORT_STATUS_SUCCESS
        if result.status == "success"
        else EXPORT_STATUS_FAILED
    )
    artifact = ExportArtifact(
        session_id=session_id,
        kind=EXPORT_KIND_LONG_FORM,
        game_subdir=plan_item.game_subdir,
        feed_id=plan_item.feed_id,
        output_path=str(result.output_path),
        status=status,
        error_message=result.error_message,
        size_bytes=result.size_bytes,
        duration_ns=plan_item.total_duration_ns,
        started_at=result.started_at or "",
        finalized_at=result.finalized_at,
    )
    try:
        db.insert_export_artifact(artifact)
    except Exception:
        LOGGER.exception(
            "failed to persist export_artifact row for %s/%s",
            plan_item.game_subdir,
            plan_item.feed_id,
        )
