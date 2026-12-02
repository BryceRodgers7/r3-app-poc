#!/usr/bin/env python3
"""Stand-alone: turn recorded MKV segments into one MP4 per game per camera.

The implementation now lives in `app/tools/mp4_encode.py`, which the app's
"Post-process & Exit" button also uses. This script only keeps the old command
line working:

    python tools/make_mp4.py session_038
    python tools/make_mp4.py --all --root D:/SportsReplay
    python tools/make_mp4.py session_038 --no-gpu

To run the encoder on a PC without the rest of the repo, copy the single
file `app/tools/mp4_encode.py` there and run it directly; it needs only Python
and ffmpeg.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.tools.mp4_encode import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
