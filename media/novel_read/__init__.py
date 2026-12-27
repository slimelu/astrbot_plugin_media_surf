"""Novel and short-essay reading capability for Media Surf."""

from .ingest import ParsedBook, parse_book_bytes, parse_book_file
from .service import NovelReadService
from .sources import (
    ReaderClient,
    StaticSourceEngine,
    UnsupportedDynamicRuleError,
    clean_book_sources,
)
from .store import NovelStore

__all__ = [
    "NovelReadService",
    "NovelStore",
    "ParsedBook",
    "ReaderClient",
    "StaticSourceEngine",
    "UnsupportedDynamicRuleError",
    "clean_book_sources",
    "parse_book_bytes",
    "parse_book_file",
]
