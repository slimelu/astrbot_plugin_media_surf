"""Shared storage for newly generated Tieba and Bilibili images."""

import json
import base64
import os
import re
from contextlib import contextmanager
from datetime import datetime
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from PIL import Image

from .media import IMAGE_LIMIT, jpeg
from .store import atomic_json, read_object, safe_text


DRAW_LIMIT = 12
MEME_LIMIT = 8
DRAWN_ID = re.compile(r'[0-9a-f]{12}')


def atomic_image(path, content):
    draft = path.with_name(f'.{uuid4().hex}.tmp')
    try:
        with draft.open('xb') as output:
            output.write(content)
        draft.replace(path)
    finally:
        draft.unlink(missing_ok=True)


class Gallery:
    def __init__(self, plugin_dir):
        self.directory = Path(plugin_dir) / 'drawn_gallery'
        self.index = self.directory / 'gallery.json'

    @classmethod
    def for_media_data(cls, media_data):
        return cls(Path(media_data) / 'tieba_dive')

    @contextmanager
    def _locked(self):
        if self.directory.resolve() != self.directory.parent.resolve() / self.directory.name:
            raise ValueError('invalid drawn gallery directory')
        with (self.directory / '.gallery.lock').open('a+b') as lock:
            lock.seek(0)
            # The OS releases the file lock when the handle closes, including after a crash.
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            yield

    def _records(self):
        if not self.index.is_file():
            return {}
        with self._locked():
            return read_object(self.index)

    def save(self, image, *, kind, category, prompt, meme_text):
        self.directory.mkdir(parents=True, exist_ok=True)
        with self._locked():
            records = read_object(self.index)
            code = uuid4().hex[:12]
            while code in records:
                code = uuid4().hex[:12]
            filename = code + ('.png' if kind == 'meme' else '.jpg')
            image_path = self.directory / filename
            records[code] = {
                'id': code, 'kind': kind, 'category': str(category or '')[:40],
                'prompt': prompt.strip()[:500], 'meme_text': meme_text,
                'filename': filename, 'created_at': datetime.now().astimezone().isoformat(),
            }
            atomic_image(image_path, image)
            try:
                atomic_json(self.index, records)
            except OSError:
                image_path.unlink(missing_ok=True)
                raise
            return code

    def _image_path(self, code, record):
        if not isinstance(code, str) or not DRAWN_ID.fullmatch(code) or not isinstance(record, dict):
            return None
        filename = record.get('filename')
        kind = record.get('kind')
        if kind not in ('meme', 'illustration') or filename != code + ('.png' if kind == 'meme' else '.jpg'):
            return None
        path = self.directory / filename
        return path if path.resolve().parent == self.directory.resolve() and path.is_file() else None

    def _read(self, code, record):
        path = self._image_path(code, record)
        if path is not None:
            with path.open('rb') as source:
                image = source.read(IMAGE_LIMIT + 1)
            if len(image) <= IMAGE_LIMIT:
                return image
        return None

    def read_jpeg(self, code):
        image, _ = self.read_post_image(code)
        return image

    def read_post_image(self, code):
        if not isinstance(code, str) or not DRAWN_ID.fullmatch(code):
            return None, ''
        try:
            record = self._records().get(code)
            image = self._read(code, record)
            if image is not None:
                kind = record['kind']
                return jpeg(image) if kind == 'meme' else image, kind
        except (OSError, ValueError, RuntimeError):
            pass
        return None, ''

    def data_url(self, code, *, record=None, thumbnail=False):
        try:
            if record is None:
                record = self._records().get(code)
            raw = self._read(code, record)
            if not raw:
                return ''
            with Image.open(BytesIO(raw), formats=('JPEG', 'PNG')) as image:
                mime = 'jpeg' if image.format == 'JPEG' else 'png'
                if thumbnail:
                    image.thumbnail((320, 320), Image.Resampling.LANCZOS)
                    output = BytesIO()
                    image.convert('RGB').save(output, format='JPEG', quality=80, optimize=True)
                    raw, mime = output.getvalue(), 'jpeg'
                else:
                    image.verify()
            return 'data:image/' + mime + ';base64,' + base64.b64encode(raw).decode('ascii')
        except (OSError, ValueError, RuntimeError, Image.DecompressionBombError):
            return ''

    def page(self, kind, limit, offset):
        records = [(code, row) for code, row in self._records().items()
                   if self._image_path(code, row) and (not kind or row['kind'] == kind)]
        records.sort(key=lambda item: str(item[1].get('created_at', '')), reverse=True)
        return [{**row, 'id': code, 'thumb_data_url': self.data_url(code, record=row, thumbnail=True)}
                for code, row in records[offset:offset + limit]]

    def delete(self, code):
        if not isinstance(code, str) or not DRAWN_ID.fullmatch(code) or not self.index.is_file():
            return False
        with self._locked():
            records = read_object(self.index)
            record = records.get(code)
            if not isinstance(record, dict):
                return False
            path = self._image_path(code, record)
            if path is not None:
                draft = path.with_name(f'.{code}.{uuid4().hex}.deleted')
                path.replace(draft)
            records.pop(code)
            try:
                atomic_json(self.index, records)
            except OSError:
                if path is not None:
                    draft.replace(path)
                raise
            if path is not None:
                draft.unlink(missing_ok=True)
            return True

    def prompt_context(self, *, secrets=()):
        try:
            records = self._records()
            available = [
                (code, record) for code, record in records.items() if self._image_path(code, record)
            ]
        except (OSError, ValueError, RuntimeError):
            return ''
        available.sort(key=lambda entry: (str(entry[1].get('created_at', '')), entry[0]))
        selected = available if len(available) <= 4 else [*available[:3], available[-1]]
        entries = []
        for code, record in selected:
            entry = {'id': code, 'kind': record['kind'],
                     'prompt': ' '.join(safe_text(record.get('prompt'), secrets).split())[:55]}
            for key, limit in (('category', 16), ('meme_text', 5)):
                if value := safe_text(record.get(key), secrets):
                    entry[key] = value[:limit]
            entries.append(entry)
        return '\n【自己自绘小画册】\n' + json.dumps(entries, ensure_ascii=False, separators=(',', ':')) if entries else ''
