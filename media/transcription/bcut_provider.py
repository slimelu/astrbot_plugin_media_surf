"""必剪 (BCut) ASR provider.

Cleaned-up version of the original `BcutTranscriber` that emits typed
`TranscriptResult` objects and surfaces failures via `TranscriptionError`.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import requests

from ..core.exceptions import TranscriptionError
from ..core.logging import get_logger
from ..core.types import TranscriptResult, TranscriptSegment
from ..public_http import checked_https_url, public_ip

logger = get_logger("MediaSurf/BCut")

API_BASE = "https://member.bilibili.com/x/bcut/rubick-interface"
ENDPOINT_CREATE = f"{API_BASE}/resource/create"
ENDPOINT_COMMIT = f"{API_BASE}/resource/create/complete"
ENDPOINT_TASK = f"{API_BASE}/task"
ENDPOINT_RESULT = f"{API_BASE}/task/result"
_UPLOAD_DOMAINS = ("hdslb.com", "bilibili.com", "bilivideo.com", "bilivideo.cn")

_HEADERS = {
    "User-Agent": "Bilibili/1.0.0 (https://www.bilibili.com)",
    "Content-Type": "application/json",
}

# Polling parameters
POLL_INTERVAL_SECONDS = 1.0
POLL_MAX_TRIES = 500


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TranscriptionError("cancelled", stage="asr")


def _upload_target(session, url, pins):
    """Pin each storage host for this upload while retaining its TLS identity."""
    try:
        if not isinstance(url, str):
            raise ValueError
        target = urlsplit(checked_https_url(url, _UPLOAD_DOMAINS))
        host = target.hostname
        if host not in pins:
            records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            addresses = [record[4][0] for record in records]
            if not addresses or not all(public_ip(ip) for ip in addresses):
                raise ValueError
            ip = min(addresses, key=lambda value: ":" in value)
            pins[host] = f"[{ip}]" if ":" in ip else ip
    except (OSError, ValueError):
        raise TranscriptionError("invalid upload address", stage="upload") from None
    address = pins[host]
    prefix = f"https://{address}/"
    adapter = session.adapters.get(prefix)
    if not adapter or adapter.poolmanager.connection_pool_kw.get("server_hostname") != host:
        if adapter:
            adapter.close()
        adapter = requests.adapters.HTTPAdapter()
        adapter.init_poolmanager(1, 1, server_hostname=host, assert_hostname=host)
        session.mount(prefix, adapter)
    return target._replace(netloc=address).geturl(), target.netloc


def _http_error(stage: str, exc: requests.RequestException) -> TranscriptionError:
    status = getattr(exc.response, "status_code", None)
    if type(status) is int and 100 <= status <= 599:
        reason = f"HTTP {status}"
    else:
        reason = "timed out" if isinstance(exc, requests.Timeout) else "network request failed"
    return TranscriptionError(reason, stage=stage)


def _api_error(stage: str, payload: dict) -> TranscriptionError:
    message = str(payload.get("message") or "").casefold()
    code = payload.get("code")
    reason = "service rejected request"
    if any(pattern in message for pattern in ("时长", "duration", "too long")):
        reason = "audio duration limit"
    elif any(pattern in message for pattern in ("空语音", "无语音", "empty speech", "no speech")):
        reason = "empty speech"
    if type(code) is int and -99999 <= code <= 99999:
        reason += f" (code {code})"
    return TranscriptionError(reason, stage=stage)


class BCutTranscriber:
    """Synchronous wrapper around 必剪 ASR.

    Bilibili exposes this for free; the API is HTTP+JSON with multipart
    upload to a presigned URL list. We deliberately stay synchronous so
    callers can run us via `loop.run_in_executor`.
    """

    def transcribe(
        self, file_path: str, cancel_event: threading.Event | None = None
    ) -> TranscriptResult:
        stage = "upload"
        try:
            with requests.Session() as session:
                session.trust_env = False
                payload = self._upload(session, file_path, cancel_event)
                _check_cancelled(cancel_event)
                stage = "create_task"
                task_id = self._create_task(session, payload["download_url"])
                stage = "poll"
                data = self._await_result(session, task_id, cancel_event)
            stage = "decode"
            return self._decode(data)
        except requests.RequestException as exc:
            raise _http_error(stage, exc) from None
        except (ValueError, TypeError, AttributeError, KeyError):
            raise TranscriptionError("invalid response structure", stage=stage) from None
        except OSError:
            raise TranscriptionError("audio file unreadable", stage=stage) from None

    @staticmethod
    def _decode(data: dict) -> TranscriptResult:
        result_json = json.loads(data["result"])
        segments: list[TranscriptSegment] = []
        full_pieces: list[str] = []
        for u in result_json.get("utterances", []):
            text = (u.get("transcript") or "").strip()
            if not text:
                continue
            start_ms = float(u.get("start_time", 0))
            end_ms = float(u.get("end_time", 0))
            segments.append(
                TranscriptSegment(
                    start=start_ms / 1000.0,
                    end=end_ms / 1000.0,
                    text=text,
                )
            )
            full_pieces.append(text)

        if not full_pieces:
            raise TranscriptionError("empty speech", stage="decode")
        return TranscriptResult(
            language=result_json.get("language", "zh"),
            full_text=" ".join(full_pieces).strip(),
            segments=tuple(segments),
            raw=result_json,
        )

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------
    def _upload(
        self,
        session: requests.Session,
        file_path: str,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        _check_cancelled(cancel_event)
        size = os.path.getsize(file_path)
        if not size:
            raise TranscriptionError("audio file is empty", stage="upload")

        meta = self._post_json(
            session,
            ENDPOINT_CREATE,
            {
                "type": 2,
                "name": "audio.mp3",
                "size": size,
                "ResourceFileType": "mp3",
                "model_id": "8",
            },
        )
        upload_urls = meta["upload_urls"]
        per_size = meta["per_size"]
        in_boss_key = meta["in_boss_key"]
        resource_id = meta["resource_id"]
        upload_id = meta["upload_id"]

        if type(per_size) is not int or per_size <= 0 or not isinstance(upload_urls, list):
            raise TranscriptionError("invalid response structure", stage="create_resource")
        etags: list[str] = []
        pins = {}
        with open(file_path, "rb") as fp:
            for url in upload_urls:
                _check_cancelled(cancel_event)
                if not (chunk := fp.read(min(per_size, size))):
                    break
                endpoint, host = _upload_target(session, url, pins)
                resp = session.put(endpoint, data=chunk, headers={"Content-Type": "application/octet-stream",
                                                                 "Host": host}, timeout=30, allow_redirects=False)
                resp.raise_for_status()
                if not 200 <= resp.status_code < 300:
                    raise TranscriptionError("unexpected upload response", stage="upload")
                etags.append(resp.headers.get("Etag", "").strip('"'))
            if fp.tell() != size:
                raise TranscriptionError("incomplete audio upload", stage="upload")
        _check_cancelled(cancel_event)
        return self._post_json(
            session,
            ENDPOINT_COMMIT,
            {
                "InBossKey": in_boss_key,
                "ResourceId": resource_id,
                "Etags": ",".join(etags),
                "UploadId": upload_id,
                "model_id": "8",
            },
        )

    def _create_task(self, session: requests.Session, download_url: str) -> str:
        payload = self._post_json(
            session,
            ENDPOINT_TASK,
            {"resource": download_url, "model_id": "8"},
        )
        return payload["task_id"]

    def _await_result(
        self,
        session: requests.Session,
        task_id: str,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        for attempt in range(POLL_MAX_TRIES):
            _check_cancelled(cancel_event)
            resp = session.get(
                ENDPOINT_RESULT,
                params={"model_id": 7, "task_id": task_id},
                headers=_HEADERS,
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("code") != 0:
                raise _api_error("poll", payload)
            data = payload["data"]
            state = data.get("state")
            if state == 4:
                return data
            if state == 3:
                raise _api_error("poll", data)
            # The standalone worker has no host and reserves stdout for JSON.
            if cancel_event is not None and attempt and attempt % 30 == 0:
                logger.info(f"BCut polling {attempt}/{POLL_MAX_TRIES}")
            if cancel_event is None:
                time.sleep(POLL_INTERVAL_SECONDS)
            else:
                cancel_event.wait(POLL_INTERVAL_SECONDS)
        raise TranscriptionError("timed out", stage="poll")

    def _post_json(
        self, session: requests.Session, url: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        stage = {ENDPOINT_CREATE: "create_resource", ENDPOINT_COMMIT: "commit_upload",
                 ENDPOINT_TASK: "create_task"}[url]
        try:
            resp = session.post(url, data=json.dumps(body), headers=_HEADERS, timeout=15)
            resp.raise_for_status()
            payload = resp.json()
        except requests.RequestException as exc:
            raise _http_error(stage, exc) from None
        if payload.get("code") != 0:
            raise _api_error(stage, payload)
        return payload["data"]
