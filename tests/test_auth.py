"""auth.py 的纯逻辑单元测试——不碰真实 Supabase，用 monkeypatch 换掉网络层。

覆盖今晚复核过的那部分：密码哈希/校验的正确性，以及修掉的时序侧信道
（邮箱不存在时也要跑一次陪跑哈希，两条路径耗时应当接近）。
"""

import hashlib
import time

import pytest

import auth


def test_hash_pw_roundtrip():
    """_hash_pw 产出的哈希，用同样的密码能验证通过；salt 每次不同。"""
    h1 = auth._hash_pw("correct horse battery staple")
    h2 = auth._hash_pw("correct horse battery staple")
    assert h1 != h2, "两次哈希应该用不同的随机salt，结果不能相同"

    salt, digest = h1.split("$", 1)
    recomputed = hashlib.pbkdf2_hmac(
        "sha256", "correct horse battery staple".encode(), salt.encode(), 100000
    ).hex()
    assert recomputed == digest, "用同一个salt重算应该得到同一个哈希"


def test_hash_pw_wrong_password_fails():
    h = auth._hash_pw("right-password")
    salt, digest = h.split("$", 1)
    wrong = hashlib.pbkdf2_hmac("sha256", "wrong-password".encode(), salt.encode(), 100000).hex()
    assert wrong != digest


def test_check_user_nonexistent_email_no_leak_in_message(monkeypatch):
    """邮箱不存在时的报错文案，必须跟"邮箱存在但密码错"完全一样——
    不能让攻击者靠文案内容判断邮箱是否注册过。"""
    monkeypatch.setattr(auth, "_sb_get", lambda table, params: [])
    ok, msg = auth._check_user("nobody@nowhere.invalid", "whatever")
    assert ok is False
    assert msg == "邮箱或密码不正确"


def test_check_user_timing_equalized_for_nonexistent_email(monkeypatch):
    """今晚修的时序侧信道：邮箱不存在时也要陪跑一次同成本的PBKDF2，
    耗时应该接近"邮箱存在但密码错"那条路径，而不是明显更快。
    用宽松的阈值（3倍）避免这个测试本身在慢速CI机器上偶发失败——
    目的是抓"完全没跑陪跑哈希"这种量级的回归，不是精确测时序。"""
    monkeypatch.setattr(auth, "_sb_get", lambda table, params: [])

    t0 = time.perf_counter()
    auth._check_user("nobody@nowhere.invalid", "whatever")
    elapsed_missing = time.perf_counter() - t0

    # 单独测一次"真实哈希"耗时做参照，不经过_check_user的其它逻辑
    t0 = time.perf_counter()
    hashlib.pbkdf2_hmac("sha256", b"whatever", b"0" * 32, 100000)
    elapsed_one_hash = time.perf_counter() - t0

    assert elapsed_missing >= elapsed_one_hash * 0.5, (
        f"邮箱不存在的路径耗时({elapsed_missing:.4f}s)明显小于一次PBKDF2"
        f"耗时({elapsed_one_hash:.4f}s)，陪跑哈希可能被跳过了，时序侧信道回归了"
    )


def test_check_user_correct_password_succeeds(monkeypatch):
    stored = auth._hash_pw("s3cr3t")
    monkeypatch.setattr(
        auth,
        "_sb_get",
        lambda table, params: [
            {"email": "a@b.com", "password_hash": stored, "failed_attempts": 0, "locked_until": None}
        ],
    )
    patched = {}
    monkeypatch.setattr(auth, "_sb_patch", lambda table, data, params: patched.update(data) or True)

    ok, msg = auth._check_user("a@b.com", "s3cr3t")
    assert ok is True
    assert msg == ""
    assert patched.get("failed_attempts") == 0


def test_check_user_wrong_password_fails_without_leaking(monkeypatch):
    stored = auth._hash_pw("s3cr3t")
    monkeypatch.setattr(
        auth,
        "_sb_get",
        lambda table, params: [
            {"email": "a@b.com", "password_hash": stored, "failed_attempts": 0, "locked_until": None}
        ],
    )
    monkeypatch.setattr(auth, "_sb_patch", lambda table, data, params: True)

    ok, msg = auth._check_user("a@b.com", "wrong-guess")
    assert ok is False
    assert msg == "邮箱或密码不正确"


def test_check_user_legacy_sha256_hash_gets_upgraded(monkeypatch):
    """老账号（迁移前用纯sha256存的密码）登录一次后，应该自动升级成
    带salt的PBKDF2格式，不需要用户重新设置密码。"""
    legacy_hash = hashlib.sha256("old-password".encode()).hexdigest()
    monkeypatch.setattr(
        auth,
        "_sb_get",
        lambda table, params: [
            {"email": "legacy@b.com", "password_hash": legacy_hash, "failed_attempts": 0, "locked_until": None}
        ],
    )
    patched = {}
    monkeypatch.setattr(auth, "_sb_patch", lambda table, data, params: patched.update(data) or True)

    ok, msg = auth._check_user("legacy@b.com", "old-password")
    assert ok is True
    new_hash = patched.get("password_hash", "")
    assert "$" in new_hash, "升级后应该是salt$digest格式，不再是裸sha256"
    assert new_hash != legacy_hash


@pytest.mark.parametrize("failure", ["unconfigured", "connection", "http"])
def test_account_lookup_distinguishes_outage_from_bad_credentials(monkeypatch, failure):
    if failure == "unconfigured":
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("SUPABASE_KEY", raising=False)
    else:
        monkeypatch.setenv("SUPABASE_URL", "https://auth.example.invalid")
        monkeypatch.setenv("SUPABASE_KEY", "test")
        if failure == "connection":
            def get(*args, **kwargs):
                raise auth.requests.ConnectionError("test outage")
        else:
            def get(*args, **kwargs):
                response = auth.requests.Response()
                response.status_code = 503
                return response
        monkeypatch.setattr(auth.requests, "get", get)
    with pytest.raises(auth.AuthUnavailable, match="账号服务暂时不可用"):
        auth._check_user("a@example.invalid", "test-password")


def test_failed_writes_do_not_report_registration_or_session_success(monkeypatch):
    monkeypatch.setattr(auth, "_sb_post", lambda table, data: False)
    monkeypatch.setattr(auth, "_sb_delete", lambda table, params: True)
    with pytest.raises(auth.AuthUnavailable):
        auth._register_user("a@example.invalid", "test-hash")
    with pytest.raises(auth.AuthUnavailable):
        auth._create_token("a@example.invalid")


def test_api_register_and_login_report_storage_write_failure(monkeypatch):
    from fastapi.testclient import TestClient
    import api

    monkeypatch.setattr(auth, "_sb_post", lambda table, data: False)
    monkeypatch.setattr(auth, "_sb_get", lambda table, params: [])
    monkeypatch.setattr(auth, "_sb_delete", lambda table, params: True)
    client = TestClient(api.app)
    credentials = {"email": "a@example.invalid", "password": "test-password"}

    response = client.post("/api/auth/register", json=credentials)
    assert response.status_code == 503

    monkeypatch.setattr(auth, "_check_user", lambda email, password: (True, ""))
    response = client.post("/api/auth/login", json=credentials)
    assert response.status_code == 503
    assert not response.cookies


@pytest.fixture
def local_accounts(tmp_path, monkeypatch):
    import auth_store

    directory = tmp_path / "accounts"
    directory.mkdir(mode=0o700)
    monkeypatch.setenv("FINANCE_AUTH_DB", str(directory / "auth.sqlite"))
    auth_store.initialize()
    return auth_store


def test_invite_binds_email_and_is_consumed_once(local_accounts):
    from concurrent.futures import ThreadPoolExecutor

    email = "Owner@example.invalid"
    invite = local_accounts.issue_invite(email)
    password = "test-password-for-owner"

    with pytest.raises(auth.RegistrationRejected):
        auth.register_local_user(email.lower(), password, invite)

    def register():
        try:
            auth.register_local_user(email, password, invite)
        except auth.RegistrationRejected:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: register(), range(2))) == [False, True]

    assert auth._check_user(email, password) == (True, "")
    with pytest.raises(ValueError, match="already exists"):
        local_accounts.issue_invite(email)


def test_expired_invitation_and_session_are_rejected(local_accounts):
    email = "owner@example.invalid"
    password = "test-password-for-owner"
    invite = local_accounts.issue_invite(email)
    with local_accounts.connect(write=True) as conn:
        conn.execute("UPDATE invites SET expires_at = '2000-01-01' WHERE email = ?", (email,))
    with pytest.raises(auth.RegistrationRejected):
        auth.register_local_user(email, password, invite)
    auth.register_local_user(email, password, local_accounts.issue_invite(email))
    token = auth._create_token(email)
    with local_accounts.connect(write=True) as conn:
        row = conn.execute("SELECT digest FROM sessions").fetchone()
        assert row["digest"] == local_accounts.digest(token)
        conn.execute("UPDATE sessions SET expires_at = '2000-01-01'")
    assert auth._validate_token(token) is None


def test_api_invite_login_me_and_logout(local_accounts):
    from fastapi.testclient import TestClient
    import api

    client = TestClient(api.app, base_url="https://testserver")
    email = "owner@example.invalid"
    credentials = {"email": email, "password": "test-password-for-owner"}

    assert client.post("/api/auth/register", json=credentials).status_code == 400
    invite = local_accounts.issue_invite(email)
    assert client.post("/api/auth/register", json={**credentials, "invite": invite}).status_code == 200
    assert client.get("/api/auth/me").status_code == 401
    response = client.post("/api/auth/login", json=credentials)
    assert response.status_code == 200
    assert client.get("/api/auth/me").json() == {"email": email}
    assert client.post("/api/auth/logout").status_code == 200
    assert auth._validate_token(response.json()["token"]) is None
    assert client.get("/api/auth/me").status_code == 401


def test_missing_local_store_never_falls_back_to_supabase(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    path = tmp_path / "missing.sqlite"
    monkeypatch.setenv("FINANCE_AUTH_DB", str(path))
    with pytest.raises(auth.AuthUnavailable):
        auth._check_user("owner@example.invalid", "test-password-for-owner")
    assert auth._validate_token("token") is None
    assert not path.exists()


def test_recovered_email_reads_existing_watchlist(local_accounts, tmp_path, monkeypatch):
    import tracker

    monkeypatch.setattr(tracker, "_DB_PATH", tmp_path / "tracker.sqlite")
    monkeypatch.setattr(tracker, "_db_initialized", False)
    email = "Owner@example.invalid"
    assert tracker.add_watch_only(email, "AAPL", "Apple", "US")
    assert tracker.add_watch_only("other@example.invalid", "MSFT", "Microsoft", "US")

    auth.register_local_user(email, "local-test-password", local_accounts.issue_invite(email))
    verified_email = auth._validate_token(auth._create_token(email))
    assert [row["symbol"] for row in tracker.get_positions(verified_email)] == ["AAPL"]
