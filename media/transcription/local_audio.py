"""Run the BCut adapter in a cancellable worker for local media evidence."""

import json
import os
import sys
from pathlib import Path

from ..core.exceptions import TranscriptionError
from ..media_io import run_media_worker

LOCAL_ASR_TIMEOUT = 150
LOCAL_ASR_MAX_BYTES = 1024 * 1024


async def transcribe_local_audio(audio: Path) -> dict:
    """Run existing BCut in a killable worker, never a detached thread."""
    inherited = {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATH", "LANG", "LC_ALL"}
    environment = {key: value for key, value in os.environ.items() if key.upper() in inherited}
    environment.update(PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", PYTHONIOENCODING="utf-8")
    output = await run_media_worker(
        sys.executable, "-B", "-m", "media.transcription.bcut_worker", str(audio.resolve()),
        cwd=str(Path(__file__).resolve().parents[2]),
        env=environment,
        timeout=LOCAL_ASR_TIMEOUT, limit=LOCAL_ASR_MAX_BYTES, error="asr_worker_failed",
    )
    payload = json.loads(output)
    if not isinstance(payload, dict):
        raise TypeError("invalid_asr_payload")
    if failure := payload.get("failure"):
        raise TranscriptionError(failure["reason"], stage=failure["stage"])
    return payload

