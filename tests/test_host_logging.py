import ast
import logging
from pathlib import Path

from astrbot_plugin_media_surf.media.core.logging import get_logger


def test_no_stdlib_logging_in_plugin():
    root = Path(__file__).resolve().parents[1]
    for path in root.rglob("*.py"):
        if "tests" in path.relative_to(root).parts:
            continue
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if isinstance(node, ast.Import):
                assert all(n.name.split(".")[0] != "logging" for n in node.names), path
            elif isinstance(node, ast.ImportFrom) and not node.level:
                assert node.module.split(".")[0] != "logging", path


def test_tagged_host_logging(caplog):
    caplog.set_level(logging.INFO, logger="astrbot")
    log = get_logger("Test")
    log.debug("hidden")
    log.set_debug(True)
    for level in ("debug", "info", "warning", "error"):
        getattr(log, level)("level=%s", level)
    try:
        raise ValueError("sample")
    except ValueError:
        log.exception("failed %s", "sample")
    records = [r for r in caplog.records if r.getMessage().startswith("[Test]")]
    assert [r.getMessage() for r in records] == [
        "[Test] DBG level=debug", "[Test] level=info", "[Test] level=warning",
        "[Test] level=error", "[Test] failed sample",
    ]
    assert records[-1].exc_info[0] is ValueError
