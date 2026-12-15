"""Single-flight QR account renewal with a durable handover."""

import asyncio
import re
from contextlib import contextmanager

from ..auth.cookies import AUTH_FIELDS, credential_key, device_cookies
from ..core.logging import get_logger
from .api import APIError, CredentialsChanged


logger = get_logger("MediaSurf/BiliSurf")
_PASSPORT = "https://passport.bilibili.com/x/passport-login/web"
_CORRESPOND = "https://www.bilibili.com/correspond/1/"
_PENDING_CONFIRM = "_pending_confirm_token"
_RSA_PUBLIC_KEY = b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDLgd2OAkcGVtoE3ThUREbio0Eg
Uc/prcajMKXvkCKFCWhJYJcLkcM2DKKcSeFpD/j6Boy538YXnR6VhcuUJOhH2x71
nzPjfdTcqMz7djHum0qSZA0AyCBDABUqCrfNgCiJ00Ra7GmRj+YCK1NJEuewlb40
JNrRuoEUXpabUzGB8QIDAQAB
-----END PUBLIC KEY-----"""


def _correspond_path(timestamp):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    algorithm = hashes.SHA256()
    public_key = serialization.load_pem_public_key(_RSA_PUBLIC_KEY)
    return public_key.encrypt(
        f"refresh_{timestamp}".encode(),
        padding.OAEP(mgf=padding.MGF1(algorithm), algorithm=algorithm, label=None),
    ).hex()


def _report(step, error):
    logger.warning("B站续期失败 step=%s http=%s code=%s (%s)", step,
                   error.http_status if isinstance(error, APIError) and error.http_status is not None else "-",
                   error.business_code if isinstance(error, APIError) and error.business_code is not None else "-",
                   type(error).__name__)


@contextmanager
def _step(name):
    try:
        yield
    except CredentialsChanged:
        raise
    except Exception as error:
        _report(name, error)
        raise


class RenewalProtocol:
    def __init__(self, transport):
        self.transport = transport

    async def needs_refresh(self, old):
        with _step("cookie/info"):
            result, _ = await self.transport.request(
                "GET", _PASSPORT + "/cookie/info", params={"csrf": old["bili_jct"]}, cookies=old,
            )
            current = result.get("data")
            if not isinstance(current, dict) or type(current.get("refresh")) is not bool:
                raise APIError(-1, http_status=200, business_code=0)
            if not current["refresh"]:
                return None
            try:
                timestamp = int(current.get("timestamp") or 0)
            except (TypeError, ValueError, OverflowError):
                timestamp = 0
            if timestamp <= 0:
                raise APIError(-1, http_status=200, business_code=0)
            return timestamp

    async def refresh(self, old, timestamp):
        with _step("correspond/1"):
            html, _ = await self.transport.request(
                "GET", _CORRESPOND + _correspond_path(timestamp), cookies=old, as_text=True,
            )
            match = re.search(r"""<div\s+id=["']1-name["']\s*>\s*([^<\s]+)\s*</div>""", html)
            if not match:
                raise APIError(-1, http_status=200)
        with _step("cookie/refresh"):
            result, set_cookies = await self.transport.request(
                "POST", _PASSPORT + "/cookie/refresh", cookies=old,
                data={"csrf": old["bili_jct"], "refresh_csrf": match[1],
                      "refresh_token": old["refresh_token"], "source": "main_web"},
            )
            updates = {key: value for key, value in set_cookies.items() if value and key not in {"buvid3", "buvid4"}}
            data = result.get("data")
            updates["refresh_token"] = data.get("refresh_token") if isinstance(data, dict) else None
            return updates

    async def confirm(self, current, old_token):
        with _step("confirm/refresh"):
            await self.transport.request(
                "POST", _PASSPORT + "/confirm/refresh", cookies=current,
                data={"csrf": current["bili_jct"], "refresh_token": old_token},
            )
        return True


class CredentialRefresh:
    def __init__(self, get, save, protocol, *, replace=None):
        self.get = get
        self.save = save
        self.replace = replace
        self.protocol = protocol
        self._lock = asyncio.Lock()
        self.checked_identity = ""
        self.validated = False

    def _save(self, identity, cookies):
        if self.replace is not None:
            return self.replace(identity, cookies)
        return credential_key(self.get()) == identity and self.save(cookies)

    async def _confirm(self, current, old_token):
        identity = credential_key(current)
        try:
            confirmed = await self.protocol.confirm(current, old_token)
        except CredentialsChanged:
            return "credentials_changed"
        except APIError as error:
            if error.business_code == -101 and credential_key(self.get()) == identity:
                return "login_expired"
            confirmed = False
        except Exception:
            confirmed = False

        latest = self.get()
        if credential_key(latest) != identity:
            return "credentials_changed"
        # Retry failed confirmation after a reload using the protected cookie store.
        # Private fields are stripped from request headers and downloader cookies.
        pending = "" if confirmed else old_token
        if latest.get(_PENDING_CONFIRM, "") != pending:
            if not self._save(identity, {**latest, _PENDING_CONFIRM: pending}):
                if credential_key(self.get()) != identity:
                    return "credentials_changed"
                logger.warning("B站续期确认状态落盘失败")
        return "refreshed" if confirmed else "refreshed_unconfirmed"

    async def run(self):
        identity = credential_key(self.get())
        async with self._lock:
            old = self.get()
            self.checked_identity = identity
            self.validated = False
            if credential_key(old) != identity:
                return "credentials_changed"
            if not all(old.get(field) for field in AUTH_FIELDS):
                return "login_required"
            try:
                timestamp = await self.protocol.needs_refresh(old)
                if credential_key(self.get()) != identity:
                    return "credentials_changed"
                if timestamp is None:
                    self.validated = True
                    pending = old.get(_PENDING_CONFIRM)
                    return await self._confirm(old, pending) if pending else "current"
                updates = await self.protocol.refresh(old, timestamp)
                latest = self.get()
                if credential_key(latest) != identity:
                    return "credentials_changed"
                if not all(isinstance(updates.get(key), str) and updates[key]
                           for key in ("SESSDATA", "bili_jct", "refresh_token")):
                    _report("cookie/refresh", APIError(-1, http_status=200, business_code=0))
                    return "incomplete_credentials"
                current = {**latest, **updates, **device_cookies(latest)}
                if current["DedeUserID"] != old["DedeUserID"] or current["refresh_token"] == old["refresh_token"]:
                    _report("cookie/refresh", APIError(-1, http_status=200, business_code=0))
                    return "incomplete_credentials"
                current[_PENDING_CONFIRM] = old["refresh_token"]
                saved = self._save(identity, current)
                self.checked_identity = credential_key(current)
                if not saved or credential_key(self.get()) != self.checked_identity:
                    self.checked_identity = identity
                    return "save_failed"
                self.validated = True
            except CredentialsChanged:
                return "credentials_changed"
            except APIError as error:
                if credential_key(self.get()) != identity:
                    return "credentials_changed"
                return "login_expired" if error.business_code == -101 else "refresh_failed"
            except Exception:
                return "refresh_failed"
            return await self._confirm(current, old["refresh_token"])
