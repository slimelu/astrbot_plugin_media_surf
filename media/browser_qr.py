"""Local, single-owner browser logins. Only a bounded QR crop leaves this module."""
import asyncio
import base64
from contextlib import AsyncExitStack
from importlib.util import find_spec
import json
import math
import os
from pathlib import Path
import re
import struct
import sys
import time
from urllib.parse import urlsplit

from .core.tasks import cancel_tasks, drain
from .douyin_surf import login

TTL = 180
WINDOW_TTL = 300


def desktop_available() -> bool:
    return sys.platform in ("win32", "darwin") or (
        sys.platform.startswith("linux") and bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))
    )


URL = {"douyin": login.HOME, "xhs": "https://www.xiaohongshu.com/explore"}
QR = {
    "douyin": '.web-login-scan-code__content img, .web-login-scan-code__content canvas, '
              '#douyin-login-new-id :is(img[alt*="二维码"], [class*="qrcode" i] img, [class*="scan-code"] canvas), '
              'img[alt*="扫码登录"]',
    "xhs": '.login-container img.qrcode-img, .login-container .qrcode img, '
           '.login-container canvas.qrcode, .login-container img[alt*="二维码"]',
}
CHALLENGE = ('[id*="captcha" i]:visible, [class*="captcha" i]:visible, #verify-bar-box:visible, '
             '[class*="verify-slider"]:visible, [id*="bdturing"]:visible, iframe[src*="verify"]:visible')
MESSAGES = {
    "no_desktop": "本机没有可用桌面，请使用网页扫码登录。",
    "closed": "独立登录窗口已关闭。",
    "invalid_mode": "登录方式无效。",
    "playwright_missing": "请在 AstrBot 环境运行 python -m pip install -U playwright，再运行 python -m playwright install chromium。",
    "captcha_required": "需要人机验证，已关闭扫码窗口。请改用本地桌面浏览器登录并完成验证。",
    "job_missing": "请在 AstrBot 环境运行 python -m pip install pywin32，以启用浏览器进程保护。",
    "busy": "抖音冲浪正在使用登录资料，请稍后再试。",
    "error": "无法完成网页扫码，请尝试本地桌面浏览器登录。",
    "expired": "扫码已超时，请重新生成。",
    "cancelled": "本次扫码已取消。",
}


def _binary(directory):
    spec = find_spec("playwright")
    if not spec or not spec.origin:
        return None
    package = Path(spec.origin).parent / "driver/package"
    info = json.loads((package / "browsers.json").read_bytes())
    revision = next(b["revision"] for b in info["browsers"] if b["name"] == "chromium")
    default = {"win32": Path(os.getenv("LOCALAPPDATA", "")), "darwin": Path.home() / "Library/Caches"
               }.get(sys.platform, Path(os.getenv("XDG_CACHE_HOME", Path.home() / ".cache")))
    cache = os.getenv("PLAYWRIGHT_BROWSERS_PATH")
    root = package / ".local-browsers" if cache == "0" else Path(cache) if cache else default / "ms-playwright"
    for base in (Path(directory).parent.parent / "ms-playwright", root):
        folder = base / ("chromium-" + revision)
        if folder.is_dir():
            for name in ("chrome-win64/chrome.exe", "chrome-win/chrome.exe", "chrome-linux64/chrome",
                         "chrome-linux/chrome", "chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"):
                if path := next(folder.glob(name), None):
                    if path.is_file():
                        return path
    return None


def _contain_driver(pw, stack):
    if sys.platform != "win32":
        return
    import win32api
    import win32con
    import win32job

    # Attach before launch. A stuck driver or a failed launch cannot orphan Chrome.
    proc = pw._impl_obj._connection._transport._proc
    if proc.returncode is not None:
        raise RuntimeError()
    job = win32job.CreateJobObject(None, 'media-surf-' + os.urandom(16).hex())
    stack.callback(job.Close)
    cls = win32job.JobObjectExtendedLimitInformation
    info = win32job.QueryInformationJobObject(job, cls)
    info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, cls, info)
    handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, proc.pid)
    try:
        win32job.AssignProcessToJobObject(job, handle)
    finally:
        handle.Close()


async def _close(callback):
    await asyncio.wait_for(callback(), 4)


async def _driver(manager, stack):
    # Finish binding the driver even when the request is cancelled mid-handshake.
    jobs = AsyncExitStack()
    stack.push_async_callback(jobs.aclose)
    stack.push_async_callback(_close, manager.__aexit__)
    try:
        pw = await asyncio.wait_for(manager.start(), 9)
    except TimeoutError:
        proc = getattr(manager._connection._transport, "_proc", None)
        if proc and proc.returncode is None:
            proc.kill()
        raise
    _contain_driver(pw, jobs)
    return pw


RISK_URL = re.compile(r"captcha|bdturing|/verify(?:[/_?]|$)|/challenge|/website-login/verify", re.I)


class Captcha(Exception):
    pass


async def _guard(ctx, page, site):
    for frame in (item for tab in ctx.pages for item in tab.frames):
        if (RISK_URL.search(frame.url)
                or await frame.locator(CHALLENGE).count()
                or await frame.get_by_text(re.compile(
                    r"人机验证|安全验证|滑块|拖动拼图|请完成验证|访问验证|验证码验证|请完成下方验证|verify you are human", re.I
                )).filter(visible=True).count()):
            raise Captcha()
    url = urlsplit(page.url)
    if url.scheme != "https" or url.hostname not in (urlsplit(URL[site]).hostname, urlsplit(URL[site]).hostname[4:]):
        raise ValueError()


def _square(w, h):
    return 80 <= min(w, h) <= max(w, h) <= 512 and abs(w - h) <= max(w, h) * .08


async def _crop(element):
    box = await element.bounding_box(timeout=800)
    if not box or not _square(box["width"], box["height"]):
        raise ValueError()
    png = await element.screenshot(type="png", scale="css", timeout=1200)
    if (not 64 <= len(png) <= 256 * 1024 or not png.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR")
            or not png.endswith(b"IEND\xaeB\x60\x82") or not _square(*struct.unpack(">II", png[16:24]))):
        raise ValueError()
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _result(phase):
    return {"phase": phase, "message": MESSAGES.get(phase, "")}


class BrowserQR:
    def __init__(self, services):
        self.services = services
        self.locks = {site: asyncio.Lock() for site in URL}
        self.sessions = {}
        self.closed = False

    def status(self, site="xhs"):
        try:
            ready = bool(_binary(self.services.data_dir))
        except Exception:
            ready = False
        source = getattr(getattr(self.services, "xhs", None), "source", None)
        return {"logged_in": bool(source and source.logged_in()), "playwright_ready": ready,
                "desktop_available": desktop_available(),
                "mode": self.sessions.get(site, {}).get("mode", "qr"),
                "storage_mode": "dpapi" if sys.platform == "win32" else "memory"}

    async def start(self, site, attempt="", mode="qr"):
        if mode not in ("qr", "window"):
            return _result("invalid_mode")
        if mode == "window" and not desktop_available():
            return dict(_result("no_desktop"), mode=mode, desktop_available=False)
        async with self.locks[site]:
            if previous := self.sessions.get(site):
                await cancel_tasks(previous["task"])
            if self.closed:
                return _result("cancelled")
            state = {"attempt": attempt, "mode": mode, "data": _result("starting"), "ready": asyncio.Event()}
            self.sessions[site] = state
            state["task"] = asyncio.create_task(self._run(site, state))
        try:
            async with asyncio.timeout(1):
                await state["ready"].wait()
        except TimeoutError:
            pass  # The dashboard can poll while the page is still loading.
        except asyncio.CancelledError:
            if self.sessions.get(site) is state:
                await self.cancel(site, attempt)
            raise
        if self.sessions.get(site) is not state:
            return dict(_result("cancelled"), mode=mode, desktop_available=desktop_available())
        return self.poll(site, attempt)

    def poll(self, site, attempt=""):
        state = self.sessions.get(site)
        if state and state["attempt"] == attempt:
            return dict(state["data"], mode=state["mode"], desktop_available=desktop_available())
        return dict(_result("cancelled"), mode="qr", desktop_available=desktop_available())

    async def cancel(self, site, attempt=None):
        async with self.locks[site]:
            state = self.sessions.get(site)
            if state and (attempt is None or attempt == state["attempt"]):
                await cancel_tasks(state["task"])
                self.sessions.pop(site)
        return _result("cancelled")

    async def close_all(self):
        self.closed = True
        await asyncio.gather(*(self.cancel(site) for site in URL))

    async def _run(self, site, state):
        phase = "cancelled"
        try:
            ttl = WINDOW_TTL if state["mode"] == "window" else TTL
            state["deadline"] = time.monotonic() + ttl
            async with asyncio.timeout(ttl):
                if site == "douyin":
                    dy = self.services.douyin_surf
                    if dy.lock.locked():
                        phase = "busy"
                        return
                    async with dy.lock:
                        if await self._browse(site, state) is None:
                            phase = "closed"
                            return
                        (dy.root / "douyin_login.ok").touch()
                        login.unpause(dy.root)
                        dy.failed, dy.pause_reason = False, ""
                        dy.session = dy.generation = None
                        dy.hot_cache = (0, [])
                else:
                    rows = await self._browse(site, state)
                    if rows is None:
                        phase = "closed"
                        return
                    self.services.xhs.source.save_cookies(rows, qr=True)
                phase = "confirmed"
        except (ImportError, FileNotFoundError) as exc:
            phase = "job_missing" if str(getattr(exc, "name", "")).startswith("win32") else "playwright_missing"
        except TimeoutError:
            phase = "expired" if time.monotonic() >= state["deadline"] else "error"
        except Exception:
            phase = "error"
        finally:
            if state["data"]["phase"] != "captcha_required":
                state["data"] = _result(phase)
                if state["mode"] == "window" and phase in ("error", "expired"):
                    state["data"]["message"] = ("登录超时，窗口已关闭。" if phase == "expired"
                                                else "独立窗口登录失败，请检查本机桌面及浏览器。")
            state["ready"].set()

    async def _browse(self, site, state):
        from playwright.async_api import async_playwright

        binary = _binary(self.services.data_dir)
        if not binary:
            raise FileNotFoundError()
        if any(os.getenv(k) for k in ("DEBUG", "DEBUGP", "PWDEBUG", "SSLKEYLOGFILE", "CHROME_LOG_FILE")):
            raise RuntimeError()
        options = dict(executable_path=binary, headless=state["mode"] == "qr", timeout=9000,
                       args=["--no-proxy-server", "--disable-background-networking", "--disable-sync", "--mute-audio"],
                       env={k: v for k, v in os.environ.items() if k.lower() not in
                            ("http_proxy", "https_proxy", "all_proxy")})
        stack = AsyncExitStack()
        try:
            pw = await drain(asyncio.create_task(_driver(async_playwright(), stack)))
            if site == "douyin":
                ctx = await pw.chromium.launch_persistent_context(self.services.douyin_surf.root / "douyin_profile", **options)
            else:
                browser = await pw.chromium.launch(**options)
                stack.push_async_callback(_close, browser.close)
                ctx = await browser.new_context()
            stack.push_async_callback(_close, ctx.close)
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()

            if state["mode"] == "window":
                try:
                    return await self._window(site, state, page, ctx)
                except Exception:
                    if page.is_closed() or (ctx.browser and not ctx.browser.is_connected()):
                        return None
                    raise

            def check_response(response):
                headers = response.headers
                if (headers.get("x-tt-verify-passport-decision") or headers.get("x-vc-bdturing-parameters")
                        or headers.get("x-captcha-required")
                        or RISK_URL.search(headers.get("location", ""))
                        or response.request.resource_type == "document" and RISK_URL.search(response.url)):
                    state["data"] = _result("captcha_required")
                    scan.cancel()

            ctx.on("response", check_response)
            scan = asyncio.create_task(self._scan(site, state, page, ctx))
            try:
                try:
                    result = await scan
                except Captcha:
                    raise
                except Exception:
                    await _guard(ctx, page, site)
                    raise
                if state["data"]["phase"] == "captcha_required":
                    raise Captcha()
                return result
            except Captcha:
                state["data"] = _result("captcha_required")
                raise
            finally:
                ctx.remove_listener("response", check_response)
        finally:
            await drain(asyncio.create_task(stack.aclose()))

    @staticmethod
    async def _credentials(site, ctx):
        url = URL[site]
        keys = ("sessionid", "sessionid_ss", "sid_tt") if site == "douyin" else ("web_session",)
        domain = urlsplit(url).hostname
        rows = [c for c in await ctx.cookies([url]) if c["domain"].lstrip(".") in (domain, domain[4:])
                and (c.get("expires", -1) == -1 or c["expires"] > time.time())]
        return rows, {c["name"]: c["value"] for c in rows if c["name"] in keys and c["value"]}

    async def _window(self, site, state, page, ctx):
        # Ignore old profile credentials and the initial Xiaohongshu guest session.
        _, baseline = await self._credentials(site, ctx)
        await page.goto(URL[site], wait_until="commit", timeout=15000)
        first_sample = True
        state["data"] = dict(phase="waiting", expires_in=math.ceil(state["deadline"] - time.monotonic()))
        state["ready"].set()
        while not page.is_closed():
            await asyncio.sleep(1.2)
            if page.is_closed():
                break
            rows, current = await self._credentials(site, ctx)
            if site == "xhs" and first_sample:
                first_sample = False
                baseline = current
                continue
            if (any(value != baseline.get(key) for key, value in current.items())
                    and (site == "douyin" or self.services.xhs.source.logged_in(rows))):
                return rows
        return None

    async def _scan(self, site, state, page, ctx):
        url = URL[site]
        baseline = {}
        # A guest may receive a web_session while the login dialog is still open.
        dialog = page.locator(".login-container").filter(visible=True).first if site == "xhs" else None

        await page.goto(url, wait_until="commit", timeout=15000)
        clicked = False
        qr = page.locator(QR[site]).filter(visible=True).first
        while True:
            await _guard(ctx, page, site)
            rows, current = await self._credentials(site, ctx)
            if state["data"]["phase"] == "waiting":
                if (any(value != baseline.get(key) for key, value in current.items())
                        and (site == "douyin" or self.services.xhs.source.logged_in(rows)
                             and not await dialog.is_visible())):
                    await _guard(ctx, page, site)
                    return rows
            elif await qr.is_visible():
                baseline = current
                image = await _crop(qr)
                await _guard(ctx, page, site)
                remaining = math.ceil(state["deadline"] - time.monotonic())
                state["data"] = dict(phase="waiting", qr_data_url=image, expires_in=remaining)
                state["ready"].set()
            elif time.monotonic() > state["deadline"] - TTL + 30:
                raise ValueError()
            elif not clicked:
                button = page.locator('button, [role="button"], .login-btn, .login-button, '
                                      '[data-e2e="top-login-button"]').filter(
                                          has_text=re.compile(r"^\s*登录\s*$"), visible=True).first
                if await button.is_visible():
                    await _guard(ctx, page, site)
                    await button.click(timeout=800)
                    clicked = True
            await asyncio.sleep(.4)
