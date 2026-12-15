"""Reject source text that cannot plausibly belong to the requested clip."""

from __future__ import annotations

import math
from collections.abc import Iterable

from .types import TranscriptSegment


def validate_transcript(
    text: str,
    duration: float,
    segments: Iterable[TranscriptSegment] = (),
) -> None:
    """Validate text size and source timestamps without judging its meaning.

    Args:
        text: Full source transcript, before any prompt-length truncation.
        duration: Duration of the requested clip in seconds, if known.
        segments: Source timestamps, when the acquisition method provides them.

    Raises:
        ValueError: Text is empty, malformed, or exceeds a generous clip bound.
    """
    if not text.strip():
        raise ValueError("empty_transcript")
    duration = float(duration or 0)
    if not math.isfinite(duration) or duration < 0:
        raise ValueError("invalid_video_duration")
    # This deliberately allows fast speech in languages with long words.
    if duration and len("".join(text.split())) > max(400, duration * 30 + 200):
        raise ValueError("transcript_text_exceeds_video_duration")
    limit = duration + max(5, duration * 0.05)
    for segment in segments:
        start, end = float(segment.start), float(segment.end)
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start:
            raise ValueError("invalid_transcript_timestamps")
        if duration and end > limit:
            raise ValueError("transcript_timestamps_exceed_video_duration")
