"""Run this file manually with AstrBot's Python for interactive QR login."""
import asyncio
import os
from pathlib import Path
import stat
import time
import uuid

HOME = "https://www.douyin.com/"
PROFILE_CACHE_MAX_BYTES = 48 * 1024 * 1024
PROFILE_CACHE_MIN_AGE_SECONDS = 300.0
_PROFILE_CACHE_SUBDIRS = (
    Path("Default") / "Cache",
    Path("Default") / "Code Cache",
    Path("Default") / "GPUCache",
    Path("Default") / "DawnGraphiteCache",
    Path("Default") / "DawnWebGPUCache",
    Path("Default") / "Media Cache",
    Path("Default") / "Service Worker" / "CacheStorage",
    Path("Default") / "Service Worker" / "ScriptCache",
    Path("GrShaderCache"),
    Path("ShaderCache"),
    Path("GPUPersistentCache"),
    Path("component_crx_cache"),
    Path("extensions_crx_cache"),
    Path("Crashpad") / "reports",
)
_PROTECTED_SUFFIXES = (".sqlite", ".sqlite3", ".db", ".sqlite-wal", ".sqlite-shm", ".db-wal", ".db-shm")
_PROTECTED_NAMES = frozenset({"cookies", "cookies-journal", "lock", "lockfile", "singletonlock", "local state", "preferences"})
try:
    from astrbot.api import logger as log
except Exception:
    log = None


def _is_protected_profile_file(path: Path) -> bool:
    name = path.name.lower()
    if name in _PROTECTED_NAMES:
        return True
    return any(name.endswith(sfx) for sfx in _PROTECTED_SUFFIXES)


def _stat_is_reparse_or_symlink(st) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(st, "st_file_attributes", 0) & reparse_flag)


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return _stat_is_reparse_or_symlink(st)


def _has_reparse_between(root: Path, target: Path) -> bool:
    try:
        rel = target.relative_to(root)
    except ValueError:
        return True
    cur = root
    if _is_reparse_or_symlink(cur):
        return True
    for part in rel.parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            return True
    return False


def prune_profile_cache(
    directory,
    *,
    max_bytes: int = PROFILE_CACHE_MAX_BYTES,
    min_age_seconds: float = PROFILE_CACHE_MIN_AGE_SECONDS,
    now: float | None = None,
) -> dict:
    """Roll-evict oldest Chromium cache files in douyin_profile when over quota.

    Never touches Cookies, SQLite databases, login markers, symlinks, Windows reparse
    points / directory junctions, or recently modified / in-use files.
    """
    profile_raw = Path(directory) / "douyin_profile"
    try:
        profile_st = os.lstat(profile_raw)
    except OSError:
        return {"before_bytes": 0, "after_bytes": 0, "deleted_files": 0, "freed_bytes": 0}
    if _stat_is_reparse_or_symlink(profile_st) or not stat.S_ISDIR(profile_st.st_mode):
        return {"before_bytes": 0, "after_bytes": 0, "deleted_files": 0, "freed_bytes": 0}
    profile = profile_raw.resolve()
    ts_now = time.time() if now is None else float(now)
    cutoff = ts_now - max(0.0, float(min_age_seconds))
    limit = max(0, int(max_bytes))

    total_bytes = 0
    for root, dirs, files in os.walk(profile, followlinks=False):
        root_path = Path(root)
        if root_path != profile and _is_reparse_or_symlink(root_path):
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not _is_reparse_or_symlink(root_path / d)]
        for fname in files:
            fpath = root_path / fname
            try:
                st = os.lstat(fpath)
                if _stat_is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
                    continue
                total_bytes += st.st_size
            except OSError:
                continue

    if total_bytes <= limit:
        return {"before_bytes": total_bytes, "after_bytes": total_bytes, "deleted_files": 0, "freed_bytes": 0}

    candidates = []
    for rel in _PROFILE_CACHE_SUBDIRS:
        cur = profile_raw
        unsafe = False
        for part in rel.parts:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except OSError:
                unsafe = True
                break
            if _stat_is_reparse_or_symlink(st) or not stat.S_ISDIR(st.st_mode):
                unsafe = True
                break
        if unsafe:
            continue
        try:
            resolved_cdir = cur.resolve(strict=True)
            if resolved_cdir == profile or not resolved_cdir.is_relative_to(profile):
                continue
        except OSError:
            continue
        for root, dirs, files in os.walk(resolved_cdir, followlinks=False):
            root_path = Path(root)
            if _is_reparse_or_symlink(root_path):
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if not _is_reparse_or_symlink(root_path / d)]
            for fname in files:
                fpath = root_path / fname
                try:
                    if _is_protected_profile_file(fpath):
                        continue
                    st = os.lstat(fpath)
                    if _stat_is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
                        continue
                    if st.st_mtime > cutoff:
                        continue
                    candidates.append((st.st_mtime, st.st_size, fpath, resolved_cdir))
                except OSError:
                    continue

    candidates.sort(key=lambda item: (item[0], str(item[2])))
    remaining = total_bytes
    deleted = 0
    freed = 0
    for _, size, fpath, croot in candidates:
        if remaining <= limit:
            break
        try:
            if _has_reparse_between(croot, fpath):
                continue
            resolved_file = fpath.resolve(strict=True)
            if (
                resolved_file == croot
                or not resolved_file.is_relative_to(croot)
                or not resolved_file.is_relative_to(profile)
                or _is_protected_profile_file(resolved_file)
            ):
                continue
            fpath.unlink()
            remaining = max(0, remaining - size)
            freed += size
            deleted += 1
        except OSError:
            continue

    if deleted and log is not None:
        log.info(
            "Douyin profile cache pruned: deleted=%d freed=%.2fMiB remaining=%.2fMiB quota=%.2fMiB",
            deleted, freed / (1024 * 1024), remaining / (1024 * 1024), limit / (1024 * 1024),
        )
    return {"before_bytes": total_bytes, "after_bytes": remaining, "deleted_files": deleted, "freed_bytes": freed}


def _has_cookie_store(profile):
    default = profile / "Default"
    return (default / "Network/Cookies").is_file() or (default / "Cookies").is_file()


def diagnostics(directory, *, failed=False, reason=""):
    """Only check marker existence. Never open the profile or read credentials."""
    directory = Path(directory)
    profile = directory / "douyin_profile"
    ready = _has_cookie_store(profile)
    paused = failed or (directory / "douyin_paused").exists()
    if failed:
        message = "无法保存暂停状态，请检查数据目录权限。"
    elif reason in {"login", "logout", "expired", "unknown-session"} or not ready:
        message = "登录未完成或已过期，请重新扫码。"
    elif reason in {"bdturing", "passport", "restricted", "verification", "challenge-or-login"}:
        message = "抖音要求验证，请在独立浏览器中完成验证。"
    else:
        message = "读取已暂停，请检查登录与平台验证状态。"
    return {"profile_status": "ready" if ready else "incomplete" if profile.is_dir() else "missing",
            "login_saved": (directory / "douyin_login.ok").is_file(),
            "paused": bool(paused), "pause_reason": message if paused else ""}


def unpause(directory):
    """Only clear our pause marker. A manual resume never certifies a login."""
    (Path(directory) / "douyin_paused").unlink(missing_ok=True)


def _cleanup(marker):
    # Only our own child with this launch's unique flag and its descendants.
    import psutil
    leftovers = []
    for proc in psutil.Process().children(recursive=True):
        try:
            if proc.name().lower() == "chrome.exe" and marker in proc.cmdline():
                leftovers.extend(proc.children(recursive=True))
                leftovers.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    for proc in reversed(leftovers):
        try:
            proc.terminate()
        except psutil.NoSuchProcess:
            pass
    if leftovers and psutil.wait_procs(leftovers, timeout=2)[1]:
        raise RuntimeError("profile still busy")


async def session(directory, *, interactive=False):
    directory = Path(directory)
    if not interactive and not _has_cookie_store(directory / "douyin_profile"):
        return None
    marker = "--media-surf-session=" + uuid.uuid4().hex
    try:
        async with asyncio.timeout(None if interactive else 18):
            return await _open(directory, interactive, marker)
    finally:
        if not interactive:
            await asyncio.wait_for(asyncio.to_thread(_cleanup, marker), 4)
            try:
                await asyncio.to_thread(prune_profile_cache, directory)
            except Exception as exc:
                if log is not None:
                    log.debug("Douyin profile cache prune skipped (%s)", type(exc).__name__)


async def _open(directory, interactive, marker):
    from playwright.async_api import async_playwright

    profile = directory / "douyin_profile"
    if any(os.getenv(k) for k in ("DEBUG", "PWDEBUG", "SSLKEYLOGFILE", "CHROME_LOG_FILE")):
        raise RuntimeError("unsafe debug environment")
    env = {k: v for k, v in os.environ.items() if k.lower() not in
           ("http_proxy", "https_proxy", "all_proxy")}
    args = ["--no-proxy-server", "--disable-background-networking", "--disable-sync", marker]
    if not interactive:
        args += ["--disable-gpu", "--mute-audio", "--disable-webgl", "--disk-cache-size=20971520", "--host-resolver-rules=MAP * ~NOTFOUND"]
    async with async_playwright() as pw:
        root = directory.parent.parent / "ms-playwright"
        binary = root / Path(pw.chromium.executable_path).parent.parent.name / "chrome-win64/chrome.exe"
        if not binary.is_file():
            binary = Path(pw.chromium.executable_path)
        ctx = await pw.chromium.launch_persistent_context(
            profile, executable_path=binary, headless=not interactive, offline=not interactive,
            args=args, env=env, timeout=9000)
        try:
            if interactive:
                await ctx.pages[0].goto(HOME, wait_until="commit", timeout=25000)
                await asyncio.to_thread(input, "请手动扫码并完成验证，登录后保持窗口打开，回车保存并关闭。")
            cookies = [c for c in await ctx.cookies([HOME])
                       if c["domain"].lstrip(".") in ("douyin.com", "www.douyin.com")]
            jar = {c["name"]: c["value"] for c in cookies}
            if not any(jar.get(k) for k in ("sessionid", "sessionid_ss", "sid_tt")):
                return None
            ua = await ctx.pages[0].evaluate("navigator.userAgent")
            expiry = min([float("inf")] + [c["expires"] for c in cookies
                         if c["name"] in ("sessionid", "sessionid_ss", "sid_tt") and c["expires"] > 0])
            return jar, ua.replace("HeadlessChrome/", "Chrome/"), expiry
        finally:
            await asyncio.wait_for(ctx.close(), 5)


if __name__ == "__main__":
    data = Path(__file__).resolve().parents[4] / "plugin_data/astrbot_plugin_media_surf"
    try:
        if not asyncio.run(session(data, interactive=True)):
            raise RuntimeError("no session")
        (data / "douyin_login.ok").touch()
        unpause(data)
        print("扫码完成，已解除暂停。")
    except Exception:
        print("未确认登录，请检查独立浏览器和登录状态。")
        raise SystemExit(1)
