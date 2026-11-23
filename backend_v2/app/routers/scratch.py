"""机位码与学生提交 — 规范 §3.12（匿名学生选老师 → 死库存 → 老师只读自己名下）

三张表：scratch_sessions（token → 三位机位码，24h 静默回收）
        scratch_submissions（一码一行只留最新、记 teacher_id，sb3 留磁盘 data_v2/scratch_submissions/）
        teacher_presence（老师心跳，30s TTL 在线判定）

学生侧（不登录，机位 token 即身份）：
  POST /api/scratch-codes              注册/续期 → {code, token}（存 localStorage）
  GET  /api/scratch-codes/teachers     在线老师列表（选老师弹框用，匿名可读）
  PUT  /api/scratch-codes/{code}       菜单栏按钮提交 sb3（multipart file + teacher_id 必填）
老师侧（登录）：
  GET  /api/scratch-codes              提交列表（仅本人名下；红点轮询同一接口）
  POST /api/scratch-codes/presence     心跳 upsert last_seen（菜单栏每 5s，§1.7）
  GET  /api/scratch-codes/{code}/download  最新 sb3 字节（仅本人名下，新标签页打开）

设计要点（2026-11-23 与用户对齐）：
  · 零长连接：学生发、老师读，都是各自主动找公网服务器（NAT 里出外进）
  · 码只是显示名：老师瞄按钮用；身份是 token，拿别人的码提交会被 403
  · 选老师隔离：学生提交前弹框选在线老师；列表/下载按 teacher_id 隔离（跨教室互不可见）
  · 码池自愈：24h 静默回收；池见底强踢最久未动的，注册永不卡死
"""
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, Header, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from .. import config
from ..db import get_db
from ..envelope import (
    E_FILE_TOO_LARGE,
    E_FORBIDDEN,
    E_INTERNAL,
    E_NOT_FOUND,
    E_PARAM_INVALID,
    E_STORAGE_FULL,
    E_TOKEN_EXPIRED,
    ApiError,
    ok,
)
from ..models import (
    Account,
    ScratchSession,
    ScratchSubmission,
    TeacherPresence,
    new_id,
    now_str,
)
from ..security import get_current_account

router = APIRouter(prefix="/api", tags=["scratch-codes"])

CODE_RE = re.compile(r"^[0-9]{3}$")
CODE_MIN, CODE_MAX = 100, 999
SESSION_TTL = timedelta(hours=24)
EVICT_BATCH = 20          # 码池见底时一次踢掉的最久未动会话数
ONLINE_TTL_SECONDS = 30   # 老师心跳 5s 一次，>30s 视为离线（选老师列表过滤）


class CodeRegister(BaseModel):
    token: str | None = None


# ---------------- 公共小工具 ----------------

def _check_code(code: str) -> str:
    if not CODE_RE.match(code) or not (CODE_MIN <= int(code) <= CODE_MAX):
        raise ApiError(E_PARAM_INVALID, "机位码须为 100~999 的三位数字", 400)
    return code


def _submission_path(code: str):
    return config.DATA_ROOT / "scratch_submissions" / f"{code}.sb3"


def _require_staff(account):
    if account.role not in ("teacher", "admin"):
        raise ApiError(E_FORBIDDEN, "仅教师可查看学生提交", 403)
    return account


def _drop_submission(db: DbSession, code: str) -> None:
    row = db.get(ScratchSubmission, code)
    if row is not None:
        db.delete(row)
    _submission_path(code).unlink(missing_ok=True)


def _free_codes(db: DbSession) -> list[str]:
    """回收过期会话后返回空闲码；池见底则强踢最久未动的（自愈，不挡注册）"""
    cutoff = (datetime.now() - SESSION_TTL).strftime("%Y-%m-%d %H:%M:%S")
    for row in db.scalars(select(ScratchSession).where(ScratchSession.last_seen < cutoff)):
        _drop_submission(db, row.code)
        db.delete(row)
    db.commit()

    used = set(db.scalars(select(ScratchSession.code)).all())
    free = [str(n) for n in range(CODE_MIN, CODE_MAX + 1) if str(n) not in used]
    if not free:
        oldest = db.scalars(
            select(ScratchSession).order_by(ScratchSession.last_seen).limit(EVICT_BATCH)
        ).all()
        for row in oldest:
            _drop_submission(db, row.code)
            db.delete(row)
        db.commit()
        used = set(db.scalars(select(ScratchSession.code)).all())
        free = [str(n) for n in range(CODE_MIN, CODE_MAX + 1) if str(n) not in used]
    return free


def get_scratch_session(
    authorization: str | None = Header(None),
    db: DbSession = Depends(get_db),
) -> ScratchSession:
    """机位 token 鉴权（与账号体系无关）：Bearer 后查 scratch_sessions"""
    if not authorization or not authorization.startswith("Bearer "):
        raise ApiError(E_TOKEN_EXPIRED, "机位会话无效，请刷新页面", 401)
    row = db.get(ScratchSession, authorization[7:].strip())
    if row is None:
        raise ApiError(E_TOKEN_EXPIRED, "机位会话无效，请刷新页面", 401)
    return row


# ---------------- 学生侧 ----------------

@router.post("/scratch-codes")
def register_code(payload: CodeRegister, db: DbSession = Depends(get_db)):
    """注册/续期机位码：带旧 token 原样续期（刷新不换码），否则发空闲码"""
    if payload.token:
        row = db.get(ScratchSession, payload.token)
        if row is not None:
            row.last_seen = now_str()
            db.commit()
            return ok({"code": row.code, "token": row.token})

    free = _free_codes(db)
    if not free:
        raise ApiError(E_INTERNAL, "机位码池已满", 503)
    row = ScratchSession(
        token=new_id(32), code=free[0], created_at=now_str(), last_seen=now_str(),
    )
    db.add(row)
    db.commit()
    return ok({"code": row.code, "token": row.token})


@router.put("/scratch-codes/{code}")
async def submit_code(
    code: str,
    file: UploadFile = File(...),
    teacher_id: str | None = Form(None),
    db: DbSession = Depends(get_db),
    session: ScratchSession = Depends(get_scratch_session),
):
    """提交当前 sb3（菜单栏按钮点击）：覆盖式只留最新，流式落盘 + 同步行"""
    _check_code(code)
    if session.code != code:
        raise ApiError(E_FORBIDDEN, "机位码不匹配", 403)
    # 选老师（§3.12 必填）：学生先弹框选在线老师，这里校验账号真实且是老师/管理员
    if not teacher_id:
        raise ApiError(E_PARAM_INVALID, "请先选择老师", 400)
    teacher = db.get(Account, teacher_id)
    if teacher is None or teacher.role not in ("teacher", "admin"):
        raise ApiError(E_PARAM_INVALID, "老师不存在或角色不对", 400)

    limit = config.UPLOAD_MAX_BYTES
    path = _submission_path(code)
    size = 0
    try:
        with open(path, "wb") as out:
            while True:
                chunk = file.file.read(64 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise ApiError(E_FILE_TOO_LARGE, "文件过大", 413)
                out.write(chunk)
    except ApiError:
        path.unlink(missing_ok=True)
        raise
    except OSError:
        path.unlink(missing_ok=True)
        raise ApiError(E_STORAGE_FULL, "磁盘写入失败", 507)
    if size == 0:
        path.unlink(missing_ok=True)
        raise ApiError(E_PARAM_INVALID, "提交内容为空", 400)

    stamp = now_str()
    row = db.get(ScratchSubmission, code)
    if row is None:
        db.add(ScratchSubmission(
            code=code, teacher_id=teacher_id, size=size,
            created_at=stamp, updated_at=stamp,
        ))
    else:
        row.size = size
        row.teacher_id = teacher_id   # 改选老师：最新份跟着走
        row.updated_at = stamp
    session.last_seen = stamp
    db.commit()
    return ok({"code": code, "size": size, "updated_at": stamp})


# ---------------- 老师侧 ----------------

@router.get("/scratch-codes")
def list_codes(
    db: DbSession = Depends(get_db),
    account=Depends(get_current_account),
):
    """提交列表（按最新提交倒序，仅本人名下）：红点轮询与菜单弹框共用"""
    _require_staff(account)
    rows = db.scalars(
        select(ScratchSubmission)
        .where(ScratchSubmission.teacher_id == str(account.id))
        .order_by(ScratchSubmission.updated_at.desc())
    ).all()
    return ok({"items": [
        {
            "code": r.code,
            "size": r.size,
            "created_at": r.created_at,
            "updated_at": r.updated_at,
        }
        for r in rows
    ]})


@router.get("/scratch-codes/{code}/download")
def download_code(
    code: str,
    db: DbSession = Depends(get_db),
    account=Depends(get_current_account),
):
    """最新 sb3 字节（新标签页只读打开；后端只存字节、永不解析——D14）"""
    _require_staff(account)
    _check_code(code)
    row = db.get(ScratchSubmission, code)
    path = _submission_path(code)
    # 归属隔离：码只有三位可枚举，别人名下的一律 404（不泄露存在性）
    if row is None or row.teacher_id != str(account.id) or not path.exists():
        raise ApiError(E_NOT_FOUND, "该机位暂无提交", 404)
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=f"{code}.sb3",
    )


@router.post("/scratch-codes/presence")
def touch_presence(
    account=Depends(get_current_account),
    db: DbSession = Depends(get_db),
):
    """老师心跳：upsert 本人 last_seen（打开 Scratch 后菜单栏每 5s 一次，§1.7 动作端点）"""
    _require_staff(account)
    stamp = now_str()
    row = db.get(TeacherPresence, str(account.id))
    if row is None:
        db.add(TeacherPresence(teacher_id=str(account.id), last_seen=stamp))
    else:
        row.last_seen = stamp
    db.commit()
    return ok({"last_seen": stamp})


@router.get("/scratch-codes/teachers")
def online_teachers(db: DbSession = Depends(get_db)):
    """在线老师列表（匿名可读）：30s 内有心跳的 {id, username}，学生提交前选老师"""
    cutoff = (
        datetime.now() - timedelta(seconds=ONLINE_TTL_SECONDS)
    ).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.execute(
        select(Account, TeacherPresence.last_seen)
        .join(TeacherPresence, Account.id == TeacherPresence.teacher_id)
        .where(TeacherPresence.last_seen >= cutoff)
        .where(Account.role.in_(("teacher", "admin")))
        .order_by(Account.username)
    ).all()
    return ok({"items": [
        {"id": str(a.id), "username": a.username} for a, _ in rows
    ]})
