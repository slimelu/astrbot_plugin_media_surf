"""Local, single-owner browser logins. Only a bounded QR crop leaves this module."""
import asyncio
import base64
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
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

from .core.logging import get_logger
from .core.tasks import cancel_tasks, drain
from .douyin_surf import login

log = get_logger("BrowserQR")
TTL = 180
WINDOW_TTL = 300
XHS_QR_WAIT = 40


def desktop_available() -> bool:
    return sys.platform in ("win32", "darwin") or (
        sys.platform.startswith("linux") and bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))
    )


URL = {"douyin": login.HOME, "xhs": "https://www.xiaohongshu.com/explore"}
XHS_DIALOG = ':is(.login-container,.login-modal,.login-mask,[role="dialog"][aria-label*="登录"])'
QR = {
    "douyin": '.web-login-scan-code__content img, .web-login-scan-code__content canvas, '
              '#douyin-login-new-id :is(img[alt*="二维码"], [class*="qrcode" i] img, [class*="scan-code"] canvas), '
              'img[alt*="扫码登录"]',
    "xhs": XHS_DIALOG + ' :is(img,canvas):is([class*="qrcode" i],[class*="qr-code" i],[alt*="二维码"],[alt*="扫码登录"]), '
           + XHS_DIALOG + ' :is(.qrcode,.qr-code,.qrcode-container,.qrcode-box) :is(img,canvas)',
}
CHALLENGE = ('[id*="captcha" i]:visible, [class*="captcha" i]:visible, #verify-bar-box:visible, '
             '[class*="verify-slider"]:visible, [id*="bdturing"]:visible, iframe[src*="verify"]:visible')
MESSAGES = {
    "qr_missing": "未能识别有效的小红书登录二维码，请重试或在本机点击「打开独立登录窗口」。",
    "no_desktop": "本机没有可用桌面，请使用网页扫码登录。",
    "closed": "独立登录窗口已关闭。",
    "invalid_mode": "登录方式无效。",
    "playwright_missing": "请在 AstrBot 环境运行 python -m pip install -U playwright，再运行 python -m playwright install chromium。",
    "captcha_required": "需要人机验证，已关闭扫码窗口。请改用本地桌面浏览器登录并完成验证。",
    "job_missing": "请在 AstrBot 环境运行 python -m pip install pywin32，以启用浏览器进程保护。",
    "busy": "冲浪正在使用登录资料，请稍后再试。",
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
    try:
        await asyncio.wait_for(callback(), 4)
    except Exception as exc:
        log.warning("浏览器关闭失败 (%s)", type(exc).__name__)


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


def _qr_reason(png):
    import cv2
    import numpy as np

    gray = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return "decode_failed"
    bordered = cv2.copyMakeBorder(gray, 24, 24, 24, 24, cv2.BORDER_CONSTANT, value=255)
    text, points, _ = cv2.QRCodeDetector().detectAndDecode(bordered)
    if points is None:
        return "decode_failed"
    if len(text.strip()) <= 10:
        return "empty_qr"
    try:
        url = urlsplit(text.strip().lower())
        host = url.hostname or ""
    except ValueError:
        return "non_login_qr"
    official = any(host == d or host.endswith("." + d) for d in ("xiaohongshu.com", "xhslink.com"))
    if not ((official and url.scheme in ("https", "http")) or url.scheme == "xhsdiscover"):
        return "non_login_qr"
    route = (host if url.scheme == "xhsdiscover" else "") + url.path
    if re.search(r"download|app[-_]?store|install|open[-_]?app", route + "?" + url.query):
        return "non_login_qr"
    if not (re.search(r"(?:^|[/_-])(?:login|sign[-_]?in|qr[-_]?code)(?:$|[/_-])", route)
            or re.search(r"(?:^|&)(?:type|scene|action)=(?:login|qr[-_]?login)(?:&|$)", url.query)):
        return "non_login_qr"
    return "ok"


async def _xhs_image(candidates, limit):
    for element in await candidates.all():
        if time.monotonic() >= limit:
            break
        tag = "unknown"
        try:
            tag = await element.evaluate("el => el.tagName", timeout=800)
            png = await _crop(element)
            reason = await asyncio.to_thread(_qr_reason, png)
        except Exception:
            reason = "decode_failed"
        log.info("xhs qr tag=%s decoded=%s result=%s", tag, reason in ("ok", "non_login_qr"), reason)
        if reason == "ok":
            return _data_url(png)
    return None


async def _crop(element):
    box = await element.bounding_box(timeout=800)
    if not box or not _square(box["width"], box["height"]):
        raise ValueError()
    png = await element.screenshot(type="png", scale="css", timeout=1200)
    if (not 64 <= len(png) <= 256 * 1024 or not png.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR")
            or not png.endswith(b"IEND\xaeB\x60\x82") or not _square(*struct.unpack(">II", png[16:24]))):
        raise ValueError()
    return png


def _data_url(png):
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _result(phase):
    return {"phase": phase, "message": MESSAGES.get(phase, "")}


def _identity(rows):
    return sorted((c["name"], c["domain"], c["path"], c["value"]) for c in rows
                  if c["name"] in ("web_session", "a1"))


def _listen_xhs(page, state):
    pending = state["responses"] = []

    def capture(response):
        url = urlsplit(response.url)
        host = url.hostname or ""
        if (url.scheme == "https" and (host == "xiaohongshu.com" or host.endswith(".xiaohongshu.com"))
                and url.path in ("/api/sns/web/v2/user/me", "/api/sns/web/v1/user/selfinfo")):
            pending.append(response)
            del pending[:-16]

    page.on("response", capture)


async def _responses(state, session):
    pending = state["responses"]
    for _ in range(len(pending)):
        response = pending.pop(0)
        guest, valid = None, False
        try:
            if response.status != 200:
                continue
            cookies = await response.request.header_value("cookie") or ""
            if "web_session=" + session not in (part.strip() for part in cookies.split(";")):
                continue
            async with asyncio.timeout(2):
                body = await response.json()
            data = body.get("data") or {}
            basic = data.get("basic_info")
            if not isinstance(basic, dict):
                basic = {}
            guest = data.get("guest", basic.get("guest"))
            valid = any(isinstance(v, str) and v.strip() for v in
                        (data.get("user_id"), data.get("red_id"), basic.get("nickname")))
            if guest is True or basic.get("guest") is True:
                state["guest_session"] = session
                state.pop("verified_session", None)
            elif (body.get("success", True) is True and body.get("code", 0) == 0 and valid
                  and (guest is False or guest is None and "guest" not in data and "guest" not in basic)):
                state["verified_session"] = session
                if guest is False:
                    state.pop("guest_session", None)
        except Exception:
            log.info("xhs mode=%s source=response_invalid status=%s", state["mode"], response.status)
        finally:
            log.info("xhs mode=%s source=response status=%s guest=%s id=%s", state["mode"],
                     response.status, guest if isinstance(guest, bool) else None, valid)


_XHS_STATE = """() => {
    const unwrap = x => x?._value ?? x?.value ?? x;
    const user = unwrap(window.__INITIAL_STATE__?.user);
    const info = unwrap(user?.userInfo);
    const guest = unwrap(info?.guest) ?? unwrap(user?.guest);
    const id = [unwrap(info?.userId), unwrap(info?.redId)].some(x => typeof x === 'string' && !!x.trim());
    return {logged: unwrap(user?.loggedIn) === true, id,
            guest: guest === undefined ? null : guest !== false || unwrap(user?.guest) === true};
}"""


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
                    surf = getattr(self.services, "xhs_surf", None)
                    if surf and surf.lock.locked():
                        phase = "busy"
                        return
                    async with surf.lock if surf else nullcontext():
                        rows = await self._browse(site, state)
                        if rows is None:
                            phase = "closed"
                            return
                        self.services.xhs.source.save_cookies(rows, qr=True)
                        if surf:
                            surf.signed_in()
                phase = "confirmed"
        except (ImportError, FileNotFoundError) as exc:
            phase = "job_missing" if str(getattr(exc, "name", "")).startswith("win32") else "playwright_missing"
        except TimeoutError:
            phase = "expired" if time.monotonic() >= state["deadline"] else "error"
        except Exception as exc:
            phase = "error"
            if site == "xhs" and state["mode"] == "qr" and state["data"]["phase"] == "starting":
                phase = "qr_missing"
                log.warning("小红书二维码获取失败，阶段=%s，异常=%s", state.get("step", "启动"), type(exc).__name__)
        finally:
            for key in ("responses", "guest_session", "verified_session"):
                state.pop(key, None)
            if state["data"]["phase"] != "captcha_required":
                state["data"] = _result(phase)
                if state["mode"] == "window" and phase in ("error", "expired"):
                    state["data"]["message"] = ("登录超时，窗口已关闭。" if phase == "expired"
                                                else "独立窗口登录失败，请检查本机桌面及浏览器。")
            state["ready"].set()

    @asynccontextmanager
    async def browser(self, profile=None, *, headless=True, read_only=False):
        from playwright.async_api import async_playwright

        binary = _binary(self.services.data_dir)
        if not binary:
            raise FileNotFoundError()
        if any(os.getenv(k) for k in ("DEBUG", "DEBUGP", "PWDEBUG", "SSLKEYLOGFILE", "CHROME_LOG_FILE")):
            raise RuntimeError()
        options = dict(executable_path=binary, headless=headless, timeout=9000,
                       args=["--no-proxy-server", "--disable-background-networking", "--disable-sync", "--mute-audio"],
                       env={k: v for k, v in os.environ.items() if k.lower() not in
                            ("http_proxy", "https_proxy", "all_proxy")})
        stack = AsyncExitStack()
        try:
            pw = await drain(asyncio.create_task(_driver(async_playwright(), stack)))
            if profile is not None:
                if read_only:
                    options.update(service_workers="block", accept_downloads=False)
                ctx = await pw.chromium.launch_persistent_context(profile, **options)
                if read_only and ctx.browser:
                    stack.push_async_callback(_close, ctx.browser.close)
            else:
                browser = await pw.chromium.launch(**options)
                stack.push_async_callback(_close, browser.close)
                ctx = await browser.new_context()
            stack.push_async_callback(_close, ctx.close)
            yield ctx
        finally:
            try:
                await drain(asyncio.create_task(stack.aclose()))
            except Exception as exc:
                log.warning("浏览器资源清理失败 (%s)", type(exc).__name__)

    async def _browse(self, site, state):
        # A fresh QR login must not silently reuse an already signed-in session.
        profile = self.services.douyin_surf.root / "douyin_profile" if site == "douyin" else None
        async with self.browser(profile, headless=state["mode"] == "qr") as ctx:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()

            if site == "xhs":
                _listen_xhs(page, state)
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

    @staticmethod
    async def _credentials(site, ctx):
        url = URL[site]
        keys = ("sessionid", "sessionid_ss", "sid_tt") if site == "douyin" else ("web_session",)
        domain = urlsplit(url).hostname
        rows = [c for c in await ctx.cookies([url]) if c["domain"].lstrip(".") in (domain, domain[4:])
                and (c.get("expires", -1) == -1 or c["expires"] > time.time())]
        return rows, {c["name"]: c["value"] for c in rows if c["name"] in keys and c["value"]}

    async def _xhs_login(self, page, ctx, rows, state):
        if not self.services.xhs.source.logged_in(rows):
            return None
        mode = state["mode"]
        session = next(c["value"] for c in rows if c["name"] == "web_session")
        try:
            await _guard(ctx, page, "xhs")
            if await page.locator(XHS_DIALOG).filter(visible=True).count():
                return None
            await _responses(state, session)
            source = "response"
            if state.get("verified_session") != session:
                vue = await page.evaluate(_XHS_STATE)
                log.info("xhs mode=%s source=vue guest=%s id=%s", mode, vue["guest"], vue["id"])
                if vue["guest"] is True:
                    return None
                if vue["logged"] and vue["id"]:
                    source = "vue"
                else:
                    source = "fetch"
                    status = await page.evaluate("""async () => {
                        const res = await fetch('/api/sns/web/v2/user/me', {
                            credentials: 'same-origin', cache: 'no-store', redirect: 'error',
                            signal: AbortSignal.timeout(4000)
                        });
                        await res.arrayBuffer();
                        return res.status;
                    }""")
                    log.info("xhs mode=%s source=fetch status=%s", mode, status)
            await _guard(ctx, page, "xhs")
            await _responses(state, session)
            if state.get("guest_session") == session or state["responses"]:
                return None
            if source != "vue" and state.get("verified_session") != session:
                return None
            latest, _ = await self._credentials("xhs", ctx)
            if _identity(latest) == _identity(rows) and not state["responses"]:
                log.info("xhs mode=%s source=%s verified", mode, source)
                return latest
        except Exception:
            log.info("xhs mode=%s source=verification_failed", mode)
        return None

    async def _window(self, site, state, page, ctx):
        # Only Douyin reuses a persistent login profile.
        _, baseline = await self._credentials(site, ctx)
        await page.goto(URL[site], wait_until="commit", timeout=15000)
        state["data"] = dict(phase="waiting", expires_in=math.ceil(state["deadline"] - time.monotonic()))
        state["ready"].set()
        while not page.is_closed():
            await asyncio.sleep(1.2)
            if page.is_closed():
                break
            rows, current = await self._credentials(site, ctx)
            if site == "xhs":
                if current.get("web_session") == baseline.get("web_session"):
                    continue
                if verified := await self._xhs_login(page, ctx, rows, state):
                    return verified
                await asyncio.sleep(2)
            elif any(value != baseline.get(key) for key, value in current.items()):
                return rows
        return None

    async def _scan(self, site, state, page, ctx):
        url = URL[site]
        baseline = {}
        dialog = page.locator(XHS_DIALOG).filter(visible=True).first if site == "xhs" else None
        state["step"] = "导航"
        await page.goto(url, wait_until="commit", timeout=15000)
        clicked = False
        candidates = page.locator(QR[site]).filter(visible=True)
        qr = candidates.first
        limit = time.monotonic() + XHS_QR_WAIT if site == "xhs" else state["deadline"] - TTL + 30
        state["step"] = "等待登录入口"
        while True:
            await _guard(ctx, page, site)
            rows, current = await self._credentials(site, ctx)
            if state["data"]["phase"] == "waiting":
                if site == "xhs":
                    if not await dialog.is_visible():
                        if verified := await self._xhs_login(page, ctx, rows, state):
                            return verified
                        await asyncio.sleep(3)
                elif any(value != baseline.get(key) for key, value in current.items()):
                    await _guard(ctx, page, site)
                    return rows
            elif time.monotonic() > limit:
                raise ValueError()
            elif await qr.is_visible():
                baseline = current
                state["step"] = "截取二维码"
                if site == "xhs":
                    image = await _xhs_image(candidates, limit)
                    if not image:
                        await asyncio.sleep(.4)
                        continue
                else:
                    image = _data_url(await _crop(qr))
                await _guard(ctx, page, site)
                remaining = math.ceil(state["deadline"] - time.monotonic())
                state["data"] = dict(phase="waiting", qr_data_url=image, expires_in=remaining)
                state["ready"].set()
            elif dialog is not None and await dialog.is_visible():
                state["step"] = "等待弹窗二维码"
            elif not clicked:
                selector = 'button, [role="button"], .login-btn, .login-button, [data-e2e="top-login-button"]'
                if site == "xhs":
                    selector += ', #login-btn, .login-btn-wrapper, .side-bar .login, header .login'
                button = page.locator(selector).filter(has_text=re.compile(r"^\s*登录\s*$"), visible=True).first
                if await button.is_visible():
                    await _guard(ctx, page, site)
                    state["step"] = "点击登录"
                    await button.click(timeout=3000 if site == "xhs" else 800)
                    clicked = True
                    state["step"] = "等待登录弹窗"
            await asyncio.sleep(.4)
