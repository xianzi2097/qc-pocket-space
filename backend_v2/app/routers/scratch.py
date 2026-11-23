"""机位码与学生提交 — 规范 §3.12（匿名学生 → 死库存 → 老师列表/下载）

两张表：scratch_sessions（token → 三位机位码，24h 静默回收）
        scratch_submissions（一码一行只留最新，sb3 留磁盘 data_v2/scratch/）

学生侧（不登录，机位 token 即身份）：
  POST /api/scratch-codes              注册/续期 → {code, token}（存 localStorage）
  PUT  /api/scratch-codes/{code}       菜单栏按钮点击提交 sb3（覆盖式）
老师侧（登录）：
  GET  /api/scratch-codes              提交列表（红点轮询同一接口，本机比对 lastSeen）
  GET  /api/scratch-codes/{code}/download  最新 sb3 字节（新标签页只读打开）

设计要点（2026-11-23 与用户对齐）：
  · 零长连接：学生发、老师读，都是各自主动找公网服务器（NAT 里出外进）
  · 码只是显示名：老师瞄按钮用；身份是 token，拿别人的码提交会被 403
  · 无教室概念：学生不登录，系统不知道教室；服务器发码保证全局唯一
  · 码池自愈：24h 静默回收；池见底强踢最久未动的，注册永不卡死
"""
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Header, UploadFile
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
from ..models import ScratchSession, ScratchSubmission, new_id, now_str
from ..security import get_current_account

router = APIRouter(prefix="/api", tags=["scratch-codes"])

CODE_RE = re.compile(r"^[0-9]{3}$")
CODE_MIN, CODE_MAX = 100, 999
SESSION_TTL = timedelta(hours=24)
EVICT_BATCH = 20          # 码池见底时一次踢掉的最久未动会话数


class CodeRegister(BaseModel):
    token: str | None = None


# ---------------- 公共小工具 ----------------

def _check_code(code: str) -> str:
    if not CODE_RE.match(code) or not (CODE_MIN <= int(code) <= CODE_MAX):
        raise ApiError(E_PARAM_INVALID, "机位码须为 100~999 的三位数字", 400)
    return code


def _submission_path(code: str):
    return config.DATA_ROOT / "scratch" / f"{code}.sb3"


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
    db: DbSession = Depends(get_db),
    session: ScratchSession = Depends(get_scratch_session),
):
    """提交当前 sb3（菜单栏按钮点击）：覆盖式只留最新，流式落盘 + 同步行"""
    _check_code(code)
    if session.code != code:
        raise ApiError(E_FORBIDDEN, "机位码不匹配", 403)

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
            code=code, size=size, created_at=stamp, updated_at=stamp,
        ))
    else:
        row.size = size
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
    """提交列表（按最新提交倒序）：红点轮询与列表页共用"""
    _require_staff(account)
    rows = db.scalars(
        select(ScratchSubmission).order_by(ScratchSubmission.updated_at.desc())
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
    if row is None or not path.exists():
        raise ApiError(E_NOT_FOUND, "该机位暂无提交", 404)
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=f"{code}.sb3",
    )
