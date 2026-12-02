"""Authentication with shared Supabase accounts or an explicitly provisioned local store."""

import hashlib
import os
import secrets as _secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import requests

import auth_store

_TOKEN_DAYS = 7
_LOCKOUT_THRESHOLD = 5
_LOCKOUT_SECONDS = 60


class AuthUnavailable(RuntimeError):
    def __init__(self):
        super().__init__("账号服务暂时不可用，请稍后重试")


class RegistrationRejected(ValueError):
    pass


def uses_local_accounts() -> bool:
    return bool(os.environ.get("FINANCE_AUTH_DB"))


@contextmanager
def _local_connection(*, write=False):
    try:
        with auth_store.connect(write=write) as conn:
            yield conn
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise AuthUnavailable() from exc


def _sb_url() -> str:
    url = os.environ.get("SUPABASE_URL", "")
    return url.rstrip("/") + "/rest/v1" if url else ""


def _sb_headers() -> dict:
    key = os.environ.get("SUPABASE_KEY", "")
    return {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _sb_ready() -> bool:
    return bool(_sb_url() and os.environ.get("SUPABASE_KEY"))


def _sb_get(table: str, params: dict) -> list:
    if not _sb_ready():
        raise AuthUnavailable()
    try:
        r = requests.get(f"{_sb_url()}/{table}", headers=_sb_headers(), params=params, timeout=8)
        r.raise_for_status()
        rows = r.json()
    except (requests.RequestException, ValueError) as exc:
        raise AuthUnavailable() from exc
    if not isinstance(rows, list):
        raise AuthUnavailable()
    return rows


def _sb_post(table: str, data) -> bool:
    if not _sb_ready():
        return False
    try:
        r = requests.post(f"{_sb_url()}/{table}", headers=_sb_headers(), json=data, timeout=8)
        return r.ok
    except Exception:
        return False


def _sb_delete(table: str, params: dict) -> bool:
    if not _sb_ready():
        return False
    try:
        r = requests.delete(f"{_sb_url()}/{table}", headers=_sb_headers(), params=params, timeout=8)
        return r.ok
    except Exception:
        return False


def _sb_patch(table: str, data: dict, params: dict) -> bool:
    if not _sb_ready():
        return False
    try:
        r = requests.patch(f"{_sb_url()}/{table}", headers=_sb_headers(), json=data, params=params, timeout=8)
        return r.ok
    except Exception:
        return False


def _hash_pw(pw: str) -> str:
    salt = _secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 100000)
    return f"{salt}${h.hex()}"


def _user_exists(email: str) -> bool:
    return len(_sb_get("users", {"email": f"eq.{email}", "select": "email"})) > 0


_DUMMY_SALT = "0" * 32  # 邮箱不存在时用来跑一次陪跑哈希，抹平时序差异，见下面的说明


def _check_user(email: str, pw: str) -> tuple:
    """返回 (是否登录成功, 失败时的提示信息)。失败次数/锁定时间存在 users 表，跨会话/跨设备生效。"""
    if uses_local_accounts():
        with _local_connection(write=True) as conn:
            row = conn.execute(
                "SELECT password_hash, failed_attempts, locked_until FROM users WHERE email = ?",
                (email,),
            ).fetchone()

            def update(fields):
                conn.execute(
                    "UPDATE users SET failed_attempts = ?, locked_until = ?, "
                    "password_hash = COALESCE(?, password_hash) WHERE email = ?",
                    (fields["failed_attempts"], fields.get("locked_until"), fields.get("password_hash"), email),
                )

            return _verify_password(dict(row) if row else None, pw, update)

    rows = _sb_get("users", {
        "email": f"eq.{email}", "select": "email,password_hash,failed_attempts,locked_until",
    })
    return _verify_password(
        rows[0] if rows else None, pw,
        lambda fields: _sb_patch("users", fields, {"email": f"eq.{email}"}),
    )


def _verify_password(row, pw, update) -> tuple:
    if row is None:
        # 邮箱不存在时如果直接返回，会比"邮箱存在但密码错"（下面要多跑一次
        # PBKDF2，100000次迭代不是免费的）明显快很多——错误文案虽然统一成
        # 了同一句"邮箱或密码不正确"（见下面的注释），但响应时间的差异本身
        # 就是个侧信道，攻击者掐表就能测出一个邮箱有没有注册过，等于文案层
        # 面做的防枚举白做了。这里陪跑一次同样成本的哈希运算，把两条路径的
        # 耗时拉平，不真正用于任何判断。
        hashlib.pbkdf2_hmac("sha256", pw.encode(), _DUMMY_SALT.encode(), 100000)
        return False, "邮箱或密码不正确"

    locked_until = row.get("locked_until")
    if locked_until:
        try:
            lu = datetime.fromisoformat(locked_until.replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            if now < lu:
                wait = int((lu - now).total_seconds()) + 1
                return False, f"密码错误次数过多，请等待 {wait} 秒后重试"
        except Exception:
            pass

    stored = row["password_hash"]
    ok = False
    upgrade_hash = None
    try:
        salt, h = stored.split("$", 1)
        computed = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 100000).hex()
        ok = _secrets.compare_digest(computed, h)
    except Exception:
        pass
    if not ok and _secrets.compare_digest(hashlib.sha256(pw.encode()).hexdigest(), stored):
        ok = True
        new_salt = os.urandom(16).hex()
        upgrade_hash = f"{new_salt}${hashlib.pbkdf2_hmac('sha256', pw.encode(), new_salt.encode(), 100000).hex()}"

    if ok:
        patch = {"failed_attempts": 0, "locked_until": None}
        if upgrade_hash:
            patch["password_hash"] = upgrade_hash
        update(patch)
        return True, ""

    attempts = (row.get("failed_attempts") or 0) + 1
    if attempts >= _LOCKOUT_THRESHOLD:
        locked_at = (datetime.now(timezone.utc) + timedelta(seconds=_LOCKOUT_SECONDS)).isoformat()
        update({"failed_attempts": 0, "locked_until": locked_at})
        return False, f"密码连续错误{_LOCKOUT_THRESHOLD}次，请等待{_LOCKOUT_SECONDS}秒后重试"
    update({"failed_attempts": attempts, "locked_until": None})
    # 剩余次数只在内部计数，不回显——之前"还有N次机会"只在邮箱存在时才会出现，
    # 攻击者靠这条文案有没有就能试出邮箱是否注册过；跟邮箱不存在时的提示统一成
    # 同一句，不泄露账号是否存在。
    return False, "邮箱或密码不正确"


def _register_user(email: str, pw_hash: str) -> None:
    if not _sb_post("users", {"email": email, "password_hash": pw_hash}):
        raise AuthUnavailable()


def register_local_user(email: str, password: str, invite: str) -> None:
    if not invite:
        raise RegistrationRejected("请输入管理员提供的一次性邀请码")
    if not 12 <= len(password) <= 256:
        raise RegistrationRejected("密码须为12至256位")
    try:
        created = auth_store.consume_invite(email, invite, _hash_pw(password))
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise AuthUnavailable() from exc
    if not created:
        raise RegistrationRejected("邀请码无效、已使用或已过期，请核对邮箱")


def _create_token(email: str) -> str:
    token = _secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    exp = (now + timedelta(days=_TOKEN_DAYS)).isoformat()
    if uses_local_accounts():
        with _local_connection(write=True) as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now.isoformat(),))
            conn.execute(
                "INSERT INTO sessions(digest, email, expires_at) VALUES (?, ?, ?)",
                (auth_store.digest(token), email, exp),
            )
        return token
    _sb_delete("sessions", {"email": f"eq.{email}", "expires_at": f"lt.{now.isoformat()}"})
    if not _sb_post("sessions", {"token": token, "email": email, "expires_at": exp}):
        raise AuthUnavailable()
    return token


def _validate_token(token: str):
    try:
        if uses_local_accounts():
            with _local_connection() as conn:
                row = conn.execute(
                    "SELECT email FROM sessions WHERE digest = ? AND expires_at > ?",
                    (auth_store.digest(token), datetime.now(timezone.utc).isoformat()),
                ).fetchone()
                return row["email"] if row else None
        rows = _sb_get("sessions", {
            "token": f"eq.{token}", "expires_at": f"gt.{datetime.now(timezone.utc).isoformat()}", "select": "email"
        })
    except AuthUnavailable:
        return None
    return rows[0]["email"] if rows else None


def _invalidate_token(token: str):
    if uses_local_accounts():
        with _local_connection(write=True) as conn:
            conn.execute("DELETE FROM sessions WHERE digest = ?", (auth_store.digest(token),))
        return True
    return _sb_delete("sessions", {"token": f"eq.{token}"})
