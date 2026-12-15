"""Run one yt-dlp job. URLs and in-memory cookies travel only over stdin."""

import json
import sys
from dataclasses import fields
from pathlib import Path

import yt_dlp

from ..core.exceptions import DownloadError
from .ytdlp_downloader import YtDlpDownloader


def main():
    work, url, quality, cookies = json.load(sys.stdin.buffer)
    downloader = YtDlpDownloader(work)
    downloader._cookie_snapshot = cookies
    try:
        audio = downloader.download_audio(url, quality=quality)
        Path(audio.file_path).replace(Path(work) / "result.mp3")
        result = {field.name: getattr(audio, field.name) for field in fields(audio) if field.name != "file_path"}
        result["raw_info"] = yt_dlp.YoutubeDL.sanitize_info(result["raw_info"])
    except DownloadError as exc:
        result = {"failure": exc.user_message}
    sys.stdout.buffer.write(json.dumps(result).encode("ascii"))


if __name__ == "__main__":
    main()
