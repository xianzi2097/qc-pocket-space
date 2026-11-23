"""验收单：机位码与学生提交（规范 §3.12）——匿名注册 / 点角标提交 / 老师列表下载

对应 tests 之外的前端约定：token 存 localStorage、红点轮询列表 + 本机 lastSeen。
"""
import io


def _register(client, token=None):
    payload = {"token": token} if token else {}
    resp = client.post("/api/scratch-codes", json=payload)
    assert resp.status_code == 200 and resp.json()["code"] == 0, resp.text
    return resp.json()["data"]


def _submit(client, code, token, data: bytes, teacher_id: str | None = None):
    """提交 sb3；teacher_id=学生所选老师（§3.12 必填，None 时用于验证 400）"""
    return client.put(
        f"/api/scratch-codes/{code}",
        headers={"Authorization": f"Bearer {token}"},
        data={} if teacher_id is None else {"teacher_id": teacher_id},
        files={"file": ("project.sb3", io.BytesIO(data), "application/octet-stream")},
    )


def _staff(client, login, **kw):
    """带老师权限的请求头（admin 即可，teacher/admin 同权限）"""
    return {"Authorization": f"Bearer {login(**kw)['token']}"}


def _make_teacher(client, login, username):
    """建一个老师号并登录，返回与 login() 同形状 {token, account}"""
    made = client.post("/api/accounts", json={
        "username": username, "password": "pass123", "role": "teacher",
    }, headers=_staff(client, login))
    assert made.status_code == 200, made.text
    return login(username=username, password="pass123")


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
    me = login()
    reg = _register(client)
    payload = b"sb3-bytes-v1"
    resp = _submit(client, reg["code"], reg["token"], payload,
                   teacher_id=me["account"]["id"])
    assert resp.status_code == 200 and resp.json()["code"] == 0, resp.text
    assert resp.json()["data"]["size"] == len(payload)

    listing = client.get("/api/scratch-codes", headers=_staff(client, login))
    items = {i["code"]: i for i in listing.json()["data"]["items"]}
    assert reg["code"] in items
    assert items[reg["code"]]["size"] == len(payload)
    assert items[reg["code"]]["updated_at"]


def test_submit_keeps_latest_only(client, login):
    """只留最新：同码二次提交覆盖，列表仍是一行"""
    me = login()
    reg = _register(client)
    _submit(client, reg["code"], reg["token"], b"old-version",
            teacher_id=me["account"]["id"])
    _submit(client, reg["code"], reg["token"], b"new-version-longer",
            teacher_id=me["account"]["id"])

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


def test_submit_rejects_empty_file(client, login):
    me = login()
    reg = _register(client)
    resp = _submit(client, reg["code"], reg["token"], b"",
                   teacher_id=me["account"]["id"])
    assert resp.status_code == 400
    assert resp.json()["code"] == 1002


def test_submit_requires_teacher_id(client):
    """没选老师 → 400（学生点提交必须先弹框选在线老师）"""
    reg = _register(client)
    resp = _submit(client, reg["code"], reg["token"], b"x")
    assert resp.status_code == 400
    assert resp.json()["code"] == 1002


def test_submit_rejects_unknown_teacher(client):
    """teacher_id 指向不存在的账号 → 400"""
    reg = _register(client)
    resp = _submit(client, reg["code"], reg["token"], b"x",
                   teacher_id="zzzzzzzzzzzz")
    assert resp.status_code == 400
    assert resp.json()["code"] == 1002


def test_submit_rejects_student_as_teacher(client, login):
    """学生账号不能当接收老师 → 400"""
    made = client.post("/api/accounts", json={
        "username": "scratch_stu2", "password": "pass123", "role": "student",
    }, headers=_staff(client, login))
    assert made.status_code == 200, made.text
    stu = login(username="scratch_stu2", password="pass123")
    reg = _register(client)
    resp = _submit(client, reg["code"], reg["token"], b"x",
                   teacher_id=stu["account"]["id"])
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
    me = login()
    reg = _register(client)
    payload = b"exact-sb3-bytes-001"
    _submit(client, reg["code"], reg["token"], payload,
            teacher_id=me["account"]["id"])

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


# ---------------- 选老师：归属隔离 ----------------

def test_list_scoped_to_own_teacher(client, login):
    """跨教室隔离：B 名下的提交，A 的列表看不到（反之亦然）"""
    b = _make_teacher(client, login, "scratch_tchr_b")
    a = login()   # admin 最后登（D41 单端登录：建号时的再登会顶掉前一个 token）
    reg = _register(client)
    _submit(client, reg["code"], reg["token"], b"for-b",
            teacher_id=b["account"]["id"])

    def codes(who):
        r = client.get("/api/scratch-codes",
                       headers={"Authorization": f"Bearer {who['token']}"})
        assert r.status_code == 200
        return {i["code"] for i in r.json()["data"]["items"]}

    assert reg["code"] in codes(b)
    assert reg["code"] not in codes(a)


def test_download_scoped_to_own_teacher(client, login):
    """码只有三位可枚举：B 名下的提交，A 下载也必须 404（防横向越权）"""
    b = _make_teacher(client, login, "scratch_tchr_d")
    a = login()   # admin 最后登（D41 单端登录：建号时的再登会顶掉前一个 token）
    reg = _register(client)
    _submit(client, reg["code"], reg["token"], b"secret-b",
            teacher_id=b["account"]["id"])
    resp = client.get(
        f"/api/scratch-codes/{reg['code']}/download",
        headers={"Authorization": f"Bearer {a['token']}"},
    )
    assert resp.status_code == 404
    assert resp.json()["code"] == 1004


# ---------------- 在线老师：心跳 / 选老师列表 ----------------

def test_presence_requires_login(client):
    assert client.post("/api/scratch-codes/presence").status_code == 401


def test_presence_forbidden_for_student(client, login):
    made = client.post("/api/accounts", json={
        "username": "scratch_stu3", "password": "pass123", "role": "student",
    }, headers=_staff(client, login))
    assert made.status_code == 200, made.text
    stu = login(username="scratch_stu3", password="pass123")
    resp = client.post(
        "/api/scratch-codes/presence",
        headers={"Authorization": f"Bearer {stu['token']}"},
    )
    assert resp.status_code == 403
    assert resp.json()["code"] == 2005


def test_teachers_list_shows_only_online(client, login):
    """匿名可读；没心跳的老师不出现，心跳后出现（30s TTL）"""
    c = _make_teacher(client, login, "scratch_tchr_c")   # 从没心跳过

    def online():
        r = client.get("/api/scratch-codes/teachers")
        assert r.status_code == 200 and r.json()["code"] == 0
        return {t["id"]: t["username"] for t in r.json()["data"]["items"]}

    assert c["account"]["id"] not in online()            # 没心跳 → 不在线
    r = client.post("/api/scratch-codes/presence",
                    headers={"Authorization": f"Bearer {c['token']}"})
    assert r.status_code == 200 and r.json()["code"] == 0
    after = online()
    assert c["account"]["id"] in after                   # 心跳 → 在线
    assert after[c["account"]["id"]] == "scratch_tchr_c"  # 带 username 供学生显示


def test_teachers_list_hides_stale(client, login):
    """心跳超过 30s → 视为离线（把 last_seen 拨回过去验证）"""
    me = login()
    r = client.post("/api/scratch-codes/presence",
                    headers={"Authorization": f"Bearer {me['token']}"})
    assert r.status_code == 200

    from app.db import SessionLocal
    from app.models import TeacherPresence
    db = SessionLocal()
    try:
        row = db.get(TeacherPresence, me["account"]["id"])
        assert row is not None
        row.last_seen = "2000-01-01 00:00:00"
        db.commit()
    finally:
        db.close()

    items = client.get("/api/scratch-codes/teachers").json()["data"]["items"]
    assert me["account"]["id"] not in {t["id"] for t in items}
