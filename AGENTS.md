# AGENTS.md — 换智能体必读

新智能体接手本仓库前先读完这份。改环境/部署方式时同步更新它。

## 一、Python 环境地图（最重要，装错=白装）

| 环境 | 位置 | 职责 |
|---|---|---|
| 便携 Python | `runtime/python/` | **后端的 Python：site-packages 进 git、随包分发，用户下载即跑、无需自建虚拟环境**；后端 .venv 也由它所建 |
| 后端 .venv | `backend_v2/.venv/` | 开发机专用（**不进 git**）；面板启动后端时优先用它 |
| 启动器 .venv | `labs_dev/qx-launcher/.venv/` | 只跑 GUI（本机 Python 所建），与后端无关，**后端依赖绝不装入** |

**装包铁律（后端依赖一律以 `backend_v2/requirements.txt` 为准）：**
- **便携版必须装齐**——它是用户端唯一运行时，漏装=用户端启动即崩（httpx 事故即此）：`runtime\python\python.exe -m pip install -r backend_v2\requirements.txt`
- 开发机若存在 `backend_v2/.venv`（面板优先用它）也按同一清单装：`backend_v2\.venv\Scripts\python.exe -m pip install -r backend_v2\requirements.txt`
- 两处互相隔离（`include-system-site-packages=false`），装一边另一边看不见

## 二、部署链

```
源码仓 commit + push → build（改了前端 src 才需要）→ 产物 commit + push
→ SSH 服务器 git pull → 控制面板点 🟢 重启
```

- push ≠ 上线，服务器 pull 由用户拍板
- 改了 `qx-dashboard-ts/src` 必须 `npm run build` 再提交产物
- 启动服务**唯一入口 = 控制面板点 🟢**，绝不手敲 uvicorn/bat

## 三、测试

- 后端：`cd backend_v2 && .venv\Scripts\python -m pytest`（pre-push 自动跑全量）
- 前端 e2e：`../labs_dev/qx-dashboard-ts/e2e/`（跑前清 `HTTP_PROXY/HTTPS_PROXY`）
- 测试用临时库，绝不碰真库 `data_v2/codenova_v2.db`

## 四、备份与日志

| 项 | 位置 | 说明 |
|---|---|---|
| 自动备份 | `backups/` | 启动器 `auto_*` + 后端 `v2_auto_*` 前缀隔离，各留 14 份 |
| 后端日志 | `logs/backend.log` | 2MB×4 轮转；服务器在 `C:\QC-Packet\logs\` |
| 运行数据 | `data_v2/` | 不进 git；大文件在 `data_v2/assets/` |

## 五、已知坑

- **httpx 事故（2026-11-27）**：新依赖只装了便携、没装 .venv → 控制面板启动即崩、绕过控制面板的进程却正常，症状极具迷惑性。装包永远先想"控制面板用哪套"
- 2026-11-30 环境定稿：便携版=后端随包运行时（site-packages 进 git，便携版改动必须 commit+push 才能到用户）；启动器独立环境绝不碰后端依赖；便携版已按 requirements.txt 补齐（含曾缺失的 httpx）
- 服务器常驻 8001+8002 两个后端端口是已知现象；Caddy 只认 8002
- wmic 看到每端口两个 python 进程 = venv 启动器父子对，不是四个后端
- 上传上限在 `backend_v2/app/config.py` 的 `UPLOAD_MAX_BYTES`（改完要服务器 pull + 重启才生效）
- 空备份包防线在 `backend_v2/app/backup.py`（2026-11-24 修），别回退
