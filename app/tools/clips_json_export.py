"""`plays.json` sidecar per game (Phase 8.D, updated in 14.A/14.E).

For each game in a finalized session, write a single
`<session>/processed/<date>_<time>_game<N>_plays.json` describing the
operator-marked clips. It sits beside that game's MP4s
(`<date>_<time>_game<N>_<camera>.mp4`), which editors and scoring tools
seek inside using the JSON. There is no per-game folder; the date, time
and game number in the filename say which game it belongs to.

Phase 14.A: the data source is the new `clips` table. Every clip
type is emitted (pre-game, play, timeout, challenge) along with the
`marked` flag so downstream tooling can filter as needed.

Phase 14.E: the Python module was renamed `plays_json_export` →
`clips_json_export` to match the new vocabulary. The on-disk
sidecar filename stays `plays.json` so downstream consumers don't
need a coordinated cut-over.

Shape::

    {
      "session_id": "session_NNN",
      "game_subdir": "game_NNN",
      "clip_count": 3,
      "play_count": 2,
      "game_duration_seconds": 7.7,
      "clips": [
        {"clip_number": 0, "type": "pre-game", "play_number": null, "marked": false,
         "start_seconds": 0.0, "length_seconds": 0.4},
        {"clip_number": 1, "type": "play", "play_number": 1, "marked": false,
         "start_seconds": 0.4, "length_seconds": 4.1},
        {"clip_number": 2, "type": "play", "play_number": 2, "marked": true,
         "start_seconds": 4.5, "length_seconds": 3.2}
      ]
    }

The `game_subdir` field inside the JSON still names the recording
folder (`game_NNN`) the clips came from, so the payload is unchanged
even though the file is no longer in a folder of that name.

`start_seconds` is **game-relative** (zero is the first clip's
start). `length_seconds` is the clip's duration.
`auto_closed_on_crash` clips are included normally — the JSON
doesn't distinguish them because consumers don't need to.

Open clips (`end_session_time_ns is None`) are excluded with a
warning — by the time the post-processor runs the session must be
finalized, so every clip should be closed; an open clip is a sign
of a recovery edge case.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from app.core.models import Clip
from app.storage.metadata_db import MetadataDb
from app.tools import mp4_encode
from app.tools.post_session_processor import PROCESSED_DIRNAME

LOGGER = logging.getLogger(__name__)

# The sidecar's filename ends with this: `<date>_<time>_game<N>_plays.json`.
PLAYS_SIDECAR_FILENAME = mp4_encode.PLAYS_SIDECAR_SUFFIX


def plays_sidecar_path(
    session_path: Path, game_subdir: str, *, prefix: str | None = None
) -> Path:
    """Where `game_subdir`'s sidecar goes: `processed/<prefix>_game<N>_plays.json`.

    `prefix` is the `<date>_<time>` part of the MP4 names, read from
    `session.json` unless the caller already has it (so a loop over several
    games reads the manifest once).
    """
    if prefix is None:
        manifest = mp4_encode.read_manifest(session_path) or {}
        prefix = mp4_encode.filename_prefix(session_path, manifest)
    return mp4_encode.plays_sidecar_path(
        session_path / PROCESSED_DIRNAME, prefix, game_subdir
    )


def write_plays_sidecar(
    db: MetadataDb,
    session_path: Path,
    game_subdir: str,
    *,
    prefix: str | None = None,
) -> Path:
    """Write `<session>/processed/<date>_<time>_game<N>_plays.json`.

    Always writes (overwrites any existing file) — the JSON is small,
    deterministic, and a regenerate-on-every-run policy is simpler
    than tracking idempotency.

    Returns the path written.
    """
    session_id = session_path.name
    clips = db.clips_for_game(session_id=session_id, game_subdir=game_subdir)
    payload = _build_payload(
        session_id=session_id,
        game_subdir=game_subdir,
        clips=clips,
    )
    output_path = plays_sidecar_path(session_path, game_subdir, prefix=prefix)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )
    LOGGER.info(
        "wrote plays sidecar: %s (%d clip(s), %d play(s))",
        output_path,
        payload["clip_count"],
        payload["play_count"],
    )
    return output_path


def write_plays_sidecars_for_session(
    db: MetadataDb,
    session_path: Path,
    game_subdirs: list[str],
) -> list[Path]:
    """Write one sidecar per game in the supplied list.

    `game_subdirs` is supplied by the caller (typically the unique
    set of game_subdirs from the long-form export plan) so we don't
    need to re-scan the recording folder.
    """
    written: list[Path] = []
    manifest = mp4_encode.read_manifest(session_path) or {}
    prefix = mp4_encode.filename_prefix(session_path, manifest)
    for game_subdir in sorted(set(game_subdirs)):
        try:
            written.append(
                write_plays_sidecar(db, session_path, game_subdir, prefix=prefix)
            )
        except Exception:
            LOGGER.exception(
                "failed to write plays sidecar for %s", game_subdir
            )
    return written


def _build_payload(
    *,
    session_id: str,
    game_subdir: str,
    clips: list[Clip],
) -> dict:
    closed_clips = [c for c in clips if c.end_session_time_ns is not None]
    skipped_open = len(clips) - len(closed_clips)
    if skipped_open:
        LOGGER.warning(
            "%s/%s has %d open clip(s) (no end_session_time_ns) — "
            "excluded from sidecar; expected for a finalized session",
            session_id,
            game_subdir,
            skipped_open,
        )

    if not closed_clips:
        return {
            "session_id": session_id,
            "game_subdir": game_subdir,
            "clip_count": 0,
            "play_count": 0,
            "game_duration_seconds": 0.0,
            "clips": [],
        }

    game_origin_ns = closed_clips[0].start_session_time_ns
    last_end_ns = max(c.end_session_time_ns for c in closed_clips)  # type: ignore[type-var]
    game_duration_seconds = max(0.0, (last_end_ns - game_origin_ns) / 1_000_000_000.0)

    clips_payload = []
    play_count = 0
    for clip in closed_clips:
        assert clip.end_session_time_ns is not None
        start_seconds = (clip.start_session_time_ns - game_origin_ns) / 1_000_000_000.0
        length_seconds = (
            clip.end_session_time_ns - clip.start_session_time_ns
        ) / 1_000_000_000.0
        if clip.is_play:
            play_count += 1
        clips_payload.append(
            {
                "clip_number": clip.clip_number,
                "type": clip.type,
                "play_number": clip.play_number,
                "marked": clip.marked,
                "start_seconds": round(start_seconds, 3),
                "length_seconds": round(length_seconds, 3),
            }
        )

    return {
        "session_id": session_id,
        "game_subdir": game_subdir,
        "clip_count": len(clips_payload),
        "play_count": play_count,
        "game_duration_seconds": round(game_duration_seconds, 3),
        "clips": clips_payload,
    }
