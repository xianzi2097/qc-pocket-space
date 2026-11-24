"""验收单：每日自动备份（M4 ② · app/backup.py）

覆盖：
  · do_backup 产出 zip：含数据库一致快照 + 磁盘文件（账货都在包里）
  · db 及其 WAL/SHM 不重复入包（快照已覆盖）
  · 保留策略：只清自己的前缀（v2_auto_），保留 keep 份
  · 备份落在 DATA_ROOT 同级 backups/（测试环境天然隔离到临时目录）
  · 空包防线（2026-11-24 修，11/18~20 三天空包事故）：
      空包/半成品/截断包一律删除且不入账，绝不冒充成功推迟下次 24h
"""
import io
import os
import time
import zipfile

import pytest

from app import backup, config


def test_backup_zip_contains_db_and_files(client, login):
    # 造一点真实数据（一个资产 + 一个文件）
    token = login()["token"]
    asset = client.post("/api/assets",
                        json={"bucket": "reference", "name": "备份用"},
                        headers={"Authorization": f"Bearer {token}"}).json()["data"]
    client.post(f"/api/assets/{asset['id']}/files/upload", data={"path": "keep.txt"},
                files={"file": ("keep.txt", b"in-data", "application/octet-stream")},
                headers={"Authorization": f"Bearer {token}"})

    name = backup.do_backup()
    path = backup.BACKUP_ROOT / name
    assert path.is_file()

    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        assert f"data_v2/{config.DB_PATH.name}" in names         # 数据库一致快照
        assert not any(n.endswith((".db-wal", ".db-shm")) for n in names)  # 不重复
        assert any(n.endswith("keep.txt") for n in names)        # 磁盘文件也在
        # 快照是完整的库（能读出表）
        import io, sqlite3, tempfile, os
        snap = zf.read(f"data_v2/{config.DB_PATH.name}")
        fd, tmp = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            with open(tmp, "wb") as f:
                f.write(snap)
            conn = sqlite3.connect(tmp)
            try:
                tables = {r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                assert "assets" in tables and "trash" in tables
            finally:
                conn.close()
        finally:
            os.unlink(tmp)


def test_cleanup_keeps_only_own_prefix(client, login, monkeypatch, tmp_path):
    monkeypatch.setattr(backup, "BACKUP_ROOT", tmp_path)
    # 造 4 份自己的 + 2 份 V1 的
    for i in range(4):
        (tmp_path / f"v2_auto_2026010{i}_000000.zip").write_bytes(b"x")
    (tmp_path / "auto_20260101_000000.zip").write_bytes(b"v1")   # V1 的不许碰
    (tmp_path / "manual_v1.zip").write_bytes(b"v1")

    backup._cleanup_old(keep=2)
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == ["auto_20260101_000000.zip", "manual_v1.zip",
                    "v2_auto_20260102_000000.zip", "v2_auto_20260103_000000.zip"]


def test_backup_root_is_isolated_from_v1():
    # 生产：DATA_ROOT 同级 backups/（与 V1 同址但前缀隔离）；测试：临时目录同级
    assert backup.BACKUP_ROOT == config.DATA_ROOT.parent / "backups"
    assert backup._PREFIX == "v2_auto_"


# ---------------- 空包防线（2026-11-24 修 · 11/18~20 事故回归） ----------------

def test_backup_rejects_empty_zip(client, monkeypatch, tmp_path):
    """0 条目空包 → 判失败且不留文件（曾被当成功、把下次备份推迟 24h）"""
    monkeypatch.setattr(backup, "BACKUP_ROOT", tmp_path)
    empty_data = tmp_path / "empty_data"
    empty_data.mkdir()
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "no_such.db")   # 跳过快照
    monkeypatch.setattr(config, "DATA_ROOT", empty_data)               # rglob 无文件

    with pytest.raises(RuntimeError, match="空包"):
        backup.do_backup()
    assert list(tmp_path.glob("v2_auto_*.zip")) == []   # 空包必须删掉


def test_backup_failure_cleans_partial_zip(client, monkeypatch, tmp_path):
    """写包中途异常 → 半成品必须删干净（否则 with 收尾留 22 字节空包入账）"""
    monkeypatch.setattr(backup, "BACKUP_ROOT", tmp_path)

    def _boom(*_a, **_k):
        raise RuntimeError("模拟快照炸了")

    monkeypatch.setattr(backup, "_snapshot_db", _boom)
    with pytest.raises(RuntimeError, match="模拟快照炸了"):
        backup.do_backup()
    assert list(tmp_path.glob("v2_auto_*.zip")) == []   # 半成品不许残留


def test_last_backup_ts_ignores_bad_zips(client, monkeypatch, tmp_path):
    """空包/截断包不入账——否则垃圾包会把下次备份推迟 24h（事故放大器）"""
    monkeypatch.setattr(backup, "BACKUP_ROOT", tmp_path)
    # ① 22 字节合法空包（事故现场形态），mtime 最新
    (tmp_path / "v2_auto_20261118_000108.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    # ② 截断包（进程被硬杀的残留形态）
    (tmp_path / "v2_auto_20261119_000109.zip").write_bytes(b"PK\x03\x04" + b"\x00" * 100)
    # ③ 真正的好包，但 mtime 故意拨旧——若前两个入账，返回值就会错
    good = tmp_path / "v2_auto_20261123_131459.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("data_v2/x.txt", b"ok")
    good.write_bytes(buf.getvalue())
    old = time.time() - 86400
    os.utime(good, (old, old))

    assert backup._last_backup_ts() == pytest.approx(good.stat().st_mtime)
