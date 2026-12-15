"""Run the existing BCut adapter in a process the owning media job can stop."""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import asdict
from pathlib import Path

from ..core.exceptions import TranscriptionError
from .bcut_provider import BCutTranscriber


def main() -> int:
    """Read one local MP3 and emit bounded transcript JSON without diagnostics.

    Returns:
        Zero for a valid result, or one for a failed or oversized transcript.
    """
    logging.disable(logging.CRITICAL)
    try:
        audio = Path(sys.argv[1])
        if not audio.is_file() or not 0 < audio.stat().st_size <= 20 * 1024 * 1024:
            return 1
        transcript = BCutTranscriber().transcribe(str(audio))
        if len(transcript.full_text) > 60000 or len(transcript.segments) > 5000:
            return 1
        output = json.dumps(
            {
                "full_text": transcript.full_text,
                "segments": [asdict(segment) for segment in transcript.segments],
            },
            ensure_ascii=True,
        ).encode("ascii")
        if len(output) > 1024 * 1024:
            return 1
        sys.stdout.buffer.write(output)
        return 0
    except TranscriptionError as exc:
        sys.stdout.buffer.write(json.dumps({"failure": {"stage": exc.stage, "reason": exc.reason}}).encode("ascii"))
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
