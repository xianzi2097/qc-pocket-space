"""小橙同学验收单（§3.13）——公开聊天浮窗的后端代理

覆盖：参数校验（缺字段/坏 role/超长）→ 400 信封 | 人设注入 → 成功信封 |
上游故障翻译成人话 → 502/9000（不漏网关细节）| 缺 key → 503 | 每 IP 限流 → 429/2029
"""
import time

import httpx
import pytest

from app import config
from app.routers import chat as chat_module


@pytest.fixture(autouse=True)
def _clean_chat_rate_limit():
    """测试共用同一来源 IP，逐例清空小橙限流计数，防止用例间互相锁死"""
    chat_module._hits.clear()
    yield
    chat_module._hits.clear()


def _payload(text: str = "你好", role: str = "user") -> dict:
    return {"messages": [{"role": role, "content": text}]}


def test_chat_rejects_missing_messages(client):
    res = client.post("/api/chat", json={})
    assert res.status_code == 400
    body = res.json()
    assert body["code"] == 1001          # 缺少参数：messages
    assert body["data"] is None


def test_chat_rejects_bad_role(client):
    res = client.post("/api/chat", json=_payload(role="system"))
    assert res.status_code == 400
    assert res.json()["code"] in (1001, 1002)


def test_chat_rejects_oversized_content(client):
    res = client.post("/api/chat", json=_payload(text="x" * 2001))
    assert res.status_code == 400
    assert res.json()["code"] == 1002


def test_chat_success_injects_persona(client, monkeypatch):
    seen: dict = {}

    async def fake_llm(messages: list) -> str:
        seen["messages"] = messages
        return "你好呀 🍊"

    monkeypatch.setattr(chat_module, "_call_llm", fake_llm)
    res = client.post("/api/chat", json=_payload("你好"))
    assert res.status_code == 200
    body = res.json()
    assert body["code"] == 0
    assert body["data"]["reply"] == "你好呀 🍊"
    # 人设 system 打头，前端消息原样跟在后面
    assert seen["messages"][0]["role"] == "system"
    assert "小橙" in seen["messages"][0]["content"]
    assert seen["messages"][1] == {"role": "user", "content": "你好"}


def test_chat_upstream_failure_translated(client, monkeypatch):
    """网关连不上 → 502/9000 且说人话，不把 httpx 细节漏给前端"""
    async def fake_post(*args, **kwargs):
        raise httpx.ConnectError("refused", request=httpx.Request("POST", "http://gw"))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(config, "LLM_API_KEY", "test-key")
    res = client.post("/api/chat", json=_payload("hi"))
    assert res.status_code == 502
    body = res.json()
    assert body["code"] == 9000
    assert "小橙" in body["msg"]
    assert "httpx" not in body["msg"].lower()


def test_chat_missing_key_returns_503(client, monkeypatch):
    monkeypatch.setattr(config, "LLM_API_KEY", "")
    res = client.post("/api/chat", json=_payload("hi"))
    assert res.status_code == 503
    assert res.json()["code"] == 9000


def test_chat_rate_limited_per_ip(client):
    for _ in range(chat_module._RATE_LIMIT):
        chat_module._hits["testclient"].append(time.monotonic())
    res = client.post("/api/chat", json=_payload("hi"))
    assert res.status_code == 429
    body = res.json()
    assert body["code"] == 2029
    assert "一分钟" in body["msg"]


def test_emoji_trim_enforces_single_tail_emoji():
    """emoji 治理：开头的删、总数>1 只留最后一个（模型违规也过不去的确定性闸门）"""
    out = chat_module._trim_emoji("😄 开头好 😊 中间内容 😂")
    assert out.strip().endswith("😂")
    assert "😄" not in out and "😊" not in out
    assert chat_module._trim_emoji("嗨，这是正常的一句话。") == "嗨，这是正常的一句话。"
    assert chat_module._trim_emoji("😊 只有开头的") .lstrip() .startswith("只有开头的")
