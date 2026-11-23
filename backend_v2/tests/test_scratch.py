"""验收单：机位码与学生提交（规范 §3.12）——匿名注册 / 点角标提交 / 老师列表下载

对应 tests 之外的前端约定：token 存 localStorage、红点轮询列表 + 本机 lastSeen。
"""
import io


def _register(client, token=None):
    payload = {"token": token} if token else {}
    resp = client.post("/api/scratch-codes", json=payload)
    assert resp.status_code == 200 and resp.json()["code"] == 0, resp.text
    return resp.json()["data"]


def _submit(client, code, token, data: bytes):
    return client.put(
        f"/api/scratch-codes/{code}",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("project.sb3", io.BytesIO(data), "application/octet-stream")},
    )


def _staff(client, login, **kw):
    """带老师权限的请求头（admin 即可，teacher/admin 同权限）"""
    return {"Authorization": f"Bearer {login(**kw)['token']}"}


# ---------------- 学生侧：注册 ----------------

def test_register_issues_valid_code_and_token(client):
    data = _register(client)
    assert data["code"].isdigit() and len(data["code"]) == 3
    assert 100 <= int(data["code"]) <= 999
    assert len(data["token"]) == 32


def test_register_reclaims_same_code_with_token(client):
    first = _register(client)
    again = _register(client, token=first["token"])
    assert again["code"] == first["code"]
    assert again["token"] == first["token"]


def test_register_ignores_unknown_token(client):
    """token 失效（过期被回收）→ 静默换新码，不让学生卡死"""
    data = _register(client, token="f" * 32)
    assert data["token"] != "f" * 32
    assert 100 <= int(data["code"]) <= 999


def test_register_codes_are_unique_per_session(client):
    codes = {_register(client)["code"] for _ in range(5)}
    assert len(codes) == 5


# ---------------- 学生侧：提交 ----------------

def test_submit_stores_file_and_appears_in_list(client, login):
    reg = _register(client)
    payload = b"sb3-bytes-v1"
    resp = _submit(client, reg["code"], reg["token"], payload)
    assert resp.status_code == 200 and resp.json()["code"] == 0, resp.text
    assert resp.json()["data"]["size"] == len(payload)

    listing = client.get("/api/scratch-codes", headers=_staff(client, login))
    items = {i["code"]: i for i in listing.json()["data"]["items"]}
    assert reg["code"] in items
    assert items[reg["code"]]["size"] == len(payload)
    assert items[reg["code"]]["updated_at"]


def test_submit_keeps_latest_only(client, login):
    """只留最新：同码二次提交覆盖，列表仍是一行"""
    reg = _register(client)
    _submit(client, reg["code"], reg["token"], b"old-version")
    _submit(client, reg["code"], reg["token"], b"new-version-longer")

    items = [
        i for i in client.get(
            "/api/scratch-codes", headers=_staff(client, login),
        ).json()["data"]["items"]
        if i["code"] == reg["code"]
    ]
    assert len(items) == 1
    assert items[0]["size"] == len(b"new-version-longer")


def test_submit_requires_session_token(client):
    resp = client.put(
        "/api/scratch-codes/100",
        files={"file": ("p.sb3", io.BytesIO(b"x"), "application/octet-stream")},
    )
    assert resp.status_code == 401
    assert resp.json()["code"] == 2003


def test_submit_rejects_wrong_code(client):
    """拿别人的码提交 → 403（码只是显示名，身份是 token）"""
    reg = _register(client)
    resp = _submit(client, "999" if reg["code"] != "999" else "100",
                   reg["token"], b"x")
    assert resp.status_code == 403
    assert resp.json()["code"] == 2005


def test_submit_rejects_bad_code_format(client):
    reg = _register(client)
    resp = _submit(client, "99", reg["token"], b"x")
    assert resp.status_code == 400
    assert resp.json()["code"] == 1002


def test_submit_rejects_empty_file(client):
    reg = _register(client)
    resp = _submit(client, reg["code"], reg["token"], b"")
    assert resp.status_code == 400
    assert resp.json()["code"] == 1002


# ---------------- 老师侧：列表 / 下载 ----------------

def test_list_requires_login(client):
    assert client.get("/api/scratch-codes").status_code == 401


def test_list_forbidden_for_student(client, login):
    """学生号登进来也看不了列表（403，非 401——区分没登录/没权限）"""
    created = client.post("/api/accounts", json={
        "username": "scratch_stu", "password": "pass123", "role": "student",
    }, headers=_staff(client, login))
    assert created.status_code == 200, created.text
    stu = client.post("/api/auth/login", json={
        "username": "scratch_stu", "password": "pass123",
    }).json()["data"]
    resp = client.get(
        "/api/scratch-codes",
        headers={"Authorization": f"Bearer {stu['token']}"},
    )
    assert resp.status_code == 403
    assert resp.json()["code"] == 2005


def test_download_returns_exact_bytes(client, login):
    reg = _register(client)
    payload = b"exact-sb3-bytes-001"
    _submit(client, reg["code"], reg["token"], payload)

    resp = client.get(
        f"/api/scratch-codes/{reg['code']}/download",
        headers=_staff(client, login),
    )
    assert resp.status_code == 200
    assert resp.content == payload
    assert f"{reg['code']}.sb3" in resp.headers.get("content-disposition", "")


def test_download_missing_submission_404(client, login):
    """999 是池尾码：注册按最小空闲码发放，跑完整轮也发不到它"""
    resp = client.get(
        "/api/scratch-codes/999/download",
        headers=_staff(client, login),
    )
    assert resp.status_code == 404
    assert resp.json()["code"] == 1004


def test_download_requires_login(client):
    assert client.get("/api/scratch-codes/100/download").status_code == 401


def test_download_rejects_bad_code_format(client, login):
    resp = client.get(
        "/api/scratch-codes/abc/download",
        headers=_staff(client, login),
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == 1002
