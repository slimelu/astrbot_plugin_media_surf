import ast
import logging
import subprocess
import sys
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
                if node.module == "astrbot":
                    assert all(n.name != "logger" for n in node.names), path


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


def test_worker_without_host():
    root = Path(__file__).resolve().parents[1]
    check = '''
import sys
sys.modules["astrbot"] = None
sys.path.insert(0, sys.argv[1])
from media import overseas_extract
assert overseas_extract.web.logger is None
assert overseas_extract.web.fallback_proxy("not a url") is None
'''
    subprocess.run([sys.executable, "-I", "-B", "-c", check, str(root)], check=True, timeout=25,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def test_worker_modules_use_the_host_logger():
    from astrbot.api import logger
    from astrbot_plugin_media_surf.media import activity, daily_brief_web

    assert activity.logger is daily_brief_web.logger is logger
