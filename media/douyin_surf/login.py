"""Run this file manually with AstrBot's Python for interactive QR login."""
import asyncio
import os
import sys
from pathlib import Path
import uuid

HOME = "https://www.douyin.com/"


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


async def _open(directory, interactive, marker):
    from playwright.async_api import async_playwright

    profile = directory / "douyin_profile"
    if any(os.getenv(k) for k in ("DEBUG", "PWDEBUG", "SSLKEYLOGFILE", "CHROME_LOG_FILE")):
        raise RuntimeError("unsafe debug environment")
    env = {k: v for k, v in os.environ.items() if k.lower() not in
           ("http_proxy", "https_proxy", "all_proxy")}
    args = ["--no-proxy-server", "--disable-background-networking", "--disable-sync", marker]
    if not interactive:
        args += ["--disable-gpu", "--mute-audio", "--disable-webgl", "--host-resolver-rules=MAP * ~NOTFOUND"]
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
        sys.stdout.write("扫码完成，已解除暂停。\n")
    except Exception:
        sys.stdout.write("未确认登录，请检查独立浏览器和登录状态。\n")
        raise SystemExit(1)
