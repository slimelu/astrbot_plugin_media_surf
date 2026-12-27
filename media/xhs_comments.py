"""Read only the displayed first page of comments. No persistent browser profile."""

import asyncio
import json
import os
import tempfile
import re
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit


def count(value):
    value = str(value).strip()
    return value if re.fullmatch(r"\d{1,12}(?:\.\d{1,2})?[万亿wWkK]?\+?", value) else ""


def interactions(note):
    info = note.get("interactInfo")
    if not isinstance(info, dict):
        return {}
    return {label: n for key, label in (("likedCount", "点赞"), ("collectedCount", "收藏"),
                                       ("commentCount", "评论"), ("shareCount", "分享"))
            if (n := count(info.get(key)))}


def comments(rows, author="", *, reply=False, mobile_note=""):
    result = []
    if not isinstance(rows, list):
        return result
    for row in rows[:30]:
        if not isinstance(row, dict) or not isinstance(row.get("content"), str):
            continue
        if mobile_note and row.get("noteId", mobile_note if reply else None) != mobile_note:
            continue
        text = " ".join(row["content"][:1000].split())
        text = re.sub(r"[\ud800-\udfff]|https?://\S+|[@＠]\S+|(?:xsec_token|cookie|token)\s*[:=]\s*\S+"
                      r"|wxid[\w-]+|\d{5,}", "…", text, flags=re.I)
        if not text:
            continue
        user = row.get("user" if mobile_note else "userInfo")
        owner = row.get("isAuthor") is True or bool(author and isinstance(user, dict) and user.get("userId") == author)
        likes = count(row.get("likeViewCount")) or count(row.get("likeCount"))
        item = dict(text=text[:90 if reply else 180], likes=likes, author=owner)
        if not reply:
            item["replies"] = comments(row.get("subComments"), author, reply=True, mobile_note=mobile_note)
            item["reply_count"] = count(row.get("subCommentCount"))
        result.append(item)
        if len(result) >= (2 if reply else 15):
            break
    return result


def render(record):
    info = record.get("interactions") or {}
    if info:
        yield "互动：" + " · ".join(f"{k} {v}" for k, v in info.items())
    reason = record.get("comment_status")
    if reason in ("ok", "preview"):
        yield "精选预览评论（未登录仅可见前几条）：" if reason == "preview" else "首屏评论（页面顺序，仅作样本，不代表全部）："
        for row in record["comments"]:
            for prefix, item in [("• ", row), *(("  ↳ ", r) for r in row["replies"])]:
                likes = f"（{item['likes']}赞）" if item["likes"] else ""
                replies = item.get("reply_count")
                suffix = f" · {replies}条回复" if replies and replies != "0" else ""
                yield prefix + ("[作者] " if item["author"] else "") + item["text"] + likes + suffix
    elif reason == "empty":
        yield "评论区：页面显示暂无评论。"
    elif reason:
        message = {"login_required": "未登录或登录态已过期", "captcha_blocked": "触发安全验证，已停止",
                   "not_found": "页面不存在或不可见", "timeout": "读取超时", "busy": "其他笔记正在读取",
                   "no_link": "请重新提供完整分享链接"}.get(reason, "未能读取页面")
        yield f"评论区暂不可读：{message}。请勿推测评论内容。"


# Keep extraction local to the exact note. Never collect profile names or identifiers.
_DOM = r"""() => {
 const visible = s => [...document.querySelectorAll(s)].some(e => e.getClientRects().length);
 const text = document.body?.innerText?.slice(0, 3000) || '';
 if (/captcha|verify|risk/i.test(location.pathname) || visible('iframe[src*=captcha],.verify-container,#captcha,.captcha-container')
     || /安全验证|滑块验证|访问频繁|请完成验证|拖动滑块/.test(text)) return 'captcha_blocked';
 if (/login/i.test(location.pathname) || visible('.login-container,.login-modal,.login-mask')
     || /请先登录|登录后查看|扫码登录|登录后继续/.test(text)
     || window.__INITIAL_STATE__?.user?.loggedIn === false) return 'login_required';
 if (/笔记不存在|笔记已删除|该笔记暂时无法浏览|内容已失效/.test(text)) return 'not_found';
 const root = document.querySelector('.comments-container, .comments-el');
 if (!root) return null;
 const extract = el => ({
    content: (el.querySelector('.content .note-text, .content')?.innerText || '').slice(0,1000),
    likeCount: el.querySelector('.like .count, .like-wrapper .count')?.innerText,
    isAuthor: !!el.querySelector('.author-tag, .tag-author') || /作者/.test(el.querySelector('.author .tag')?.innerText || '')
 });
 const rows = [...root.querySelectorAll('.parent-comment')].slice(0,15).map(p => ({
    ...extract(p.querySelector('.comment-item') || p),
    subComments: [...p.querySelectorAll('.sub-comment-container .comment-item, .sub-comments .comment-item')].slice(0,2).map(extract)
 })).filter(r => r.content);
 if (rows.length) return rows;
 return /暂无评论|还没有评论|抢首评|共\s*0\s*条评论/.test(root.innerText) ? 'empty' : null;
}"""


def _browse(url, cookies, playwright):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    with ExitStack() as stack:
        browser = playwright.chromium.launch(headless=True, timeout=3500)
        stack.callback(browser.close)
        context = browser.new_context(service_workers="block", accept_downloads=False)
        stack.callback(context.close)
        context.add_cookies(cookies)
        page = context.new_page()
        stack.callback(page.close)
        blocked = []

        def response(res):
            path = urlsplit(res.url).path.lower()
            if res.status in (406, 429) or re.search(r"/(?:captcha|verify|risk)", path):
                blocked.insert(0, "captcha_blocked")
            elif res.request.resource_type == "document" or "/comment/" in path:
                if res.status == 401 or "/login" in path:
                    blocked.append("login_required")
                elif res.status in (404, 410):
                    blocked.append("not_found")
                elif res.status == 403:
                    blocked.insert(0, "captcha_blocked")

        def restrict(route):
            req = route.request
            dest = urlsplit(req.url)
            host = dest.hostname or ""
            if (blocked or dest.scheme != "https" or dest.port not in (443, None)
                    or req.method not in ("GET", "HEAD", "OPTIONS")
                    or req.resource_type in ("image", "font", "media")
                    or not (host in {"www.xiaohongshu.com", "xiaohongshu.com", "edith.xiaohongshu.com"}
                            or host.endswith(".xhscdn.com"))):
                route.abort()
            else:
                route.fallback()

        context.route("**/*", restrict)
        page.on("response", response)
        try:
            page.goto(url, wait_until="commit", timeout=4500)
            deadline = time.monotonic() + 5
            while not blocked and time.monotonic() < deadline:
                value = page.evaluate(_DOM)
                if blocked:
                    break
                if isinstance(value, str):
                    return value, []
                if value:
                    current = urlsplit(page.url)
                    if (current.scheme != "https" or current.hostname not in {"www.xiaohongshu.com", "xiaohongshu.com"}
                            or current.path.rstrip("/").split("/")[-1] != urlsplit(url).path.rstrip("/").split("/")[-1]):
                        return "not_found", []
                    rows = comments(value)
                    return ("ok", rows) if rows else ("unavailable", [])
                page.wait_for_timeout(120)
        except BrowserTimeout:
            return (blocked[0] if blocked else "timeout"), []
        return (blocked[0] if blocked else "timeout"), []


async def _worker(url, cookies):
    """Send secrets over stdin only. Bind the idle child to a kill-on-close job before it can launch Chrome."""
    import win32api
    import win32job
    from .core.tasks import drain

    profile = tempfile.TemporaryDirectory(prefix="xhs-read-")
    job = win32job.CreateJobObject(None, "")
    proc = None
    try:
        limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", str(Path(__file__).resolve()), creationflags=subprocess.CREATE_NO_WINDOW,
            env=dict(os.environ, TMP=profile.name, TEMP=profile.name, TMPDIR=profile.name,
                     DEBUG="", PWDEBUG="", NODE_DEBUG=""),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
        try:
            proc = await drain(spawn)
        finally:
            if not spawn.cancelled() and not spawn.exception():
                proc = spawn.result()
        handle = win32api.OpenProcess(0x0101, False, proc.pid)  # SET_QUOTA | TERMINATE
        try:
            win32job.AssignProcessToJobObject(job, handle)
        finally:
            handle.Close()
        data, _ = await proc.communicate(json.dumps([url, cookies]).encode())
        return json.loads(data) if proc.returncode == 0 else ("unavailable", [])
    finally:
        job.Close()
        try:
            if proc and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass  # Job closure already reaped the worker.
                await drain(asyncio.create_task(proc.wait()))
        finally:
            await drain(asyncio.create_task(asyncio.to_thread(profile.cleanup)))


class CommentReader:
    def __init__(self):
        self.cache = {}
        self.lock = asyncio.Semaphore(1)
        self.cooldown = (0, "")
        self.epoch = 0

    def clear_cooldown(self):
        self.epoch += 1
        self.cooldown = (0, "")
        self.cache.clear()

    def block(self, reason, *, epoch=None):
        if epoch is not None and epoch != self.epoch:
            return
        if self.cooldown[1] == "captcha_blocked" and self.cooldown[0] > time.monotonic():
            return
        self.cache.clear()
        self.cooldown = time.monotonic() + 600, reason

    def _cached(self, note_id, source, *, allow_auth=False):
        now = time.monotonic()
        if allow_auth:
            auth_key = (note_id, True)
            expiry, result, _ = self.cache.get(auth_key, (0, None, True))
            if expiry > now:
                if not source.logged_in():
                    self.cache.pop(auth_key, None)
                else:
                    return result, True
            elif auth_key in self.cache:
                self.cache.pop(auth_key, None)
        anon_key = (note_id, False)
        expiry, result, _ = self.cache.get(anon_key, (0, None, False))
        if expiry > now:
            if not (allow_auth and source.logged_in() and self.cooldown[0] <= now) or result[0] in ("ok", "empty"):
                return result, False
        elif anon_key in self.cache:
            self.cache.pop(anon_key, None)
        if self.cooldown[0] > now and self.cooldown[1] == "captcha_blocked":
            return (self.cooldown[1], []), False

    def _save(self, note_id, result, *, needs_login=True, epoch=None):
        if epoch is not None and epoch != self.epoch:
            return result
        ttl = 900 if result[0] in ("ok", "preview", "empty") else 60
        cache_key = (note_id, bool(needs_login))
        self.cache.pop(cache_key, None)
        self.cache[cache_key] = time.monotonic() + ttl, result, bool(needs_login)
        if len(self.cache) > 64:
            self.cache.pop(next(iter(self.cache)))
        return result

    async def read(self, note_id, url, source, *, initial=None, budget=10, authenticated=False, allow_auth=False):
        can_auth = bool(allow_auth)
        if not url:
            return "no_link", [], False
        if initial:
            if authenticated and not can_auth:
                initial = None
            else:
                saved = self._save(note_id, ("ok", initial), needs_login=bool(authenticated))
                return saved[0], saved[1], bool(authenticated)
        if cached := self._cached(note_id, source, allow_auth=can_auth):
            (status, rows), used_auth = cached
            return status, rows, used_auth
        if budget < 1:
            return "timeout", [], False
        acquired = False
        epoch = self.epoch
        try:
            async with asyncio.timeout(min(10, budget)):
                async with self.lock:
                    acquired = True
                    epoch = self.epoch
                    if cached := self._cached(note_id, source, allow_auth=can_auth):
                        (status, rows), used_auth = cached
                        return status, rows, used_auth
                    if can_auth and source.logged_in() and self.cooldown[0] <= time.monotonic():
                        current = source._cookies
                        cookies = [dict(c, secure=True) for c in source._validated(current)]
                        result = await _worker(url, cookies)
                        if epoch == self.epoch:
                            if result[0] == "captcha_blocked":
                                self.block(result[0], epoch=epoch)
                                return result[0], result[1], False
                            if result[0] == "login_required":
                                self.block(result[0], epoch=epoch)
                            elif current == source._cookies and source.logged_in() and result[0] != "unavailable":
                                saved = self._save(note_id, result, needs_login=True, epoch=epoch)
                                return saved[0], saved[1], True
                        elif result[0] != "login_required":
                            return result[0], result[1], result[0] in ("ok", "preview", "empty")
                    if self.cooldown[0] > time.monotonic() and self.cooldown[1] == "captcha_blocked":
                        return "captcha_blocked", [], False
                    result = await source.mobile_comments(url)
                    if result[0] == "captcha_blocked":
                        self.block(result[0], epoch=epoch)
                        return result[0], result[1], False
                    saved = self._save(note_id, result, needs_login=False, epoch=epoch)
                    return saved[0], saved[1], False
        except TimeoutError:
            res = self._save(note_id, ("timeout", []), needs_login=False, epoch=epoch) if acquired else ("busy", [])
            return res[0], res[1], False
        except Exception:
            res = self._save(note_id, ("unavailable", []), needs_login=False, epoch=epoch)
            return res[0], res[1], False


if __name__ == "__main__":
    from playwright.sync_api import sync_playwright

    target, credentials = json.load(sys.stdin)
    with sync_playwright() as driver:
        output = _browse(target, credentials, driver)
    print(json.dumps(output))
