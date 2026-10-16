"""导出 tool-call 全流程 trace（面试/评审材料用）。

## 为什么不走 HTTP 接口

``/api/chat`` 的响应里只有最终答复和有没有待确认动作，**工具的参数和返回值是看不到的**。
而"完整的工具调用流程样例"要的恰恰是这两样：模型从自然语言里抽出了什么参数、
工具又吐回了什么，才决定了它下一步干什么。

所以这个脚本**直接调 LangGraph 的 ``ainvoke``**，然后翻 ``state["messages"]``——
里面是完整的 ``AIMessage(tool_calls=[{name, args}])`` + ``ToolMessage(content=...)``。

顺带一提：这也是**没有为了出材料而改产品代码**。SSE 那条链路只推工具名（不该把
参数和业务数据推给前端），要在那儿加导出等于为了演示牺牲生产协议。

## 脱敏

要求里写明"经过脱敏"。这里在**渲染时**做，不是改数据源：
手机号打码、收货人/地址打码、超长的工具返回截断。原始消息原样留着，
方便核对——脱敏只影响落到文档里的那份。

用法::

    # 需要：Redis + mall(82) 在跑；Agent 不必起（本脚本自己装配图）
    .venv/Scripts/python.exe scripts/export_trace.py
    .venv/Scripts/python.exe scripts/export_trace.py --scenario A
    .venv/Scripts/python.exe scripts/export_trace.py --no-login   # 不带登录态跑
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage  # noqa: E402
from langgraph.types import Command  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.graph.builder import build_graph  # noqa: E402
from app.graph.llm import build_llm  # noqa: E402
from app.mall.client import MallClient  # noqa: E402
from app.memory import RedisCheckpointSaver  # noqa: E402
from app.memory.idempotency import IdempotencyStore  # noqa: E402
from app.tools import build_all_tools  # noqa: E402

MALL_BASE_URL = os.environ.get("AGENT_MALL_BASE_URL", "http://localhost:82")
MOBILE = os.environ.get("SMOKE_MOBILE", "13800000001")
OUT_DIR = Path(__file__).resolve().parent.parent / "docs" / "traces"

# 工具返回太长会淹没正文，截断到这么多字符（完整内容在"原始数据"里另存）
TOOL_OUTPUT_LIMIT = 1400

#: 手机号：保留前 3 后 4
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)(\d{4})(\d{4})(?!\d)")
#: JSON 里这些 key 的值一律打码（收货人、详细地址这类能定位到真人的字段）
_SENSITIVE_KEYS = {"mobile", "tel", "consignee", "address", "addressDetail", "name", "receiver"}
#: ``session_id`` 形如 ``<sha256(token)[:16]>:<会话名>``，前半段是从凭证派生的。
#: 虽然不是 token 本身、也反推不回去，但"从凭证派生出来的东西"同样不该出现在对外材料里。
_SESSION_ID_RE = re.compile(r"^([0-9a-f]{8,}):(.+)$")


# --------------------------------------------------------------------------- 场景


@dataclass
class Scenario:
    key: str
    title: str
    #: 这一轮展示什么。说明会写进文档，让读者知道该看什么
    focus: str
    turns: list[str] = field(default_factory=list)
    #: 需要登录态才有意义的场景（查订单等）
    need_login: bool = False
    #: 遇到待确认动作时是否自动点「确认」继续跑。
    #: ⚠️ 自动确认会**真的执行写操作**，所以默认关掉，只有显式传 ``--with-write`` 才开。
    #: 早先这里写死成 True，结果是：跑一次就把演示订单退掉了，第二次跑拿到的是
    #: "这笔已经退款中了"——**演示材料变成一次性的**。默认停在 interrupt 才是对的：
    #: 既展示了最重要的那个闸门，又不改任何数据，可以反复跑。
    auto_confirm: bool = False


SCENARIOS: list[Scenario] = [
    Scenario(
        key="A",
        title="本地工具 + 参数抽取（不依赖外部系统）",
        focus=(
            "看模型怎么把自然语言里的数字**抽成工具参数**。"
            "这两个工具都在本地（纯计算/纯查表），不调 mall，所以这条链路是最干净的对照。"
        ),
        turns=[
            "两件 199.5 元的商品，再加 12 块运费，一共是多少钱？",
            "你们的退货退款政策是什么？",
        ],
    ),
    Scenario(
        key="B",
        title="跨系统工具链：订单 → 物流（需要登录态）",
        focus=(
            "看**多步链路**：第一次工具返回的订单号，被模型用作第二次工具的参数。"
            "这是 tool-call 与「单次函数调用」的分水岭——参数来自上一步的结果，而不是用户说的话。"
        ),
        turns=[
            "帮我看看我最近的订单到哪了",
        ],
        need_login=True,
    ),
    Scenario(
        key="C",
        title="写操作 + 人工确认（interrupt 闸门）",
        focus=(
            "看**决策与执行分离**：模型可以决定「要退款」，但它**执行不了**——"
            "图会在 interrupt 处停下，等用户在确认卡片上点确认，才能继续。"
            "注意第一轮结束时工具**并没有被真正调用**。"
        ),
        turns=[
            "把我最近那笔订单退了吧",
        ],
        need_login=True,
        auto_confirm=True,
    ),
    Scenario(
        key="D",
        title="缺信息就问，不替用户假设（回归样例）",
        focus=(
            "这是**修过一个真实缺陷**之后补的回归样例："
            "早先点「找商品」按钮时，前端把「帮我找找有没有床垫」写死发了出去，"
            "用户还没说话，AI 就自作主张报了床垫的情况。"
            "现在的行为是：只说「找商品」这种没带任何线索的话，**应当反问**而不是猜。"
        ),
        turns=[
            "帮我找商品",
        ],
    ),
]


# --------------------------------------------------------------------------- 脱敏


def mask_text(text: str) -> str:
    """给自由文本打码（工具返回是 JSON 字符串，所以这里用文本级替换兜底）。"""
    return _PHONE_RE.sub(lambda m: f"{m.group(1)}****{m.group(3)}", text)


def mask_json(value: Any, key: str = "") -> Any:
    """递归给结构化数据打码。命中敏感 key 的字符串值整体替换掉。"""
    if isinstance(value, dict):
        return {k: mask_json(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_json(v, key) for v in value]
    if isinstance(value, str):
        if key == "session_id":
            m = _SESSION_ID_RE.match(value)
            return f"<身份前缀已隐去>:{m.group(2)}" if m else value
        if key in _SENSITIVE_KEYS and len(value) > 1:
            # 保留首字，其余打码——既脱敏又能看出"这里原本是个名字/地址"
            return value[0] + "*" * (len(value) - 1)
        return mask_text(value)
    return value


def pretty(raw: Any, limit: int = TOOL_OUTPUT_LIMIT) -> str:
    """把工具返回渲染成可读的 JSON 片段（超长截断）。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return mask_text(raw[:limit]) + ("…（已截断）" if len(raw) > limit else "")
    masked = mask_json(raw)
    text = json.dumps(masked, ensure_ascii=False, indent=2)
    if len(text) > limit:
        return text[:limit] + "\n…（已截断，完整内容见原始数据）"
    return text


def render_message(message: Any) -> list[str]:
    """把一条 LangChain 消息渲染成 markdown 段落。"""
    lines: list[str] = []

    if isinstance(message, HumanMessage):
        lines.append(f"**👤 用户**\n\n> {mask_text(str(message.content))}\n")

    elif isinstance(message, AIMessage):
        # 一条 AI 消息可能**同时**带文本和工具调用（模型先说"我查一下"再调工具）
        text = message.content if isinstance(message.content, str) else ""
        if text.strip():
            lines.append(f"**🤖 助手**\n\n{mask_text(text.strip())}\n")
        for call in getattr(message, "tool_calls", None) or []:
            name = call.get("name")
            args = call.get("args") or {}
            lines.append(f"**🔧 调用工具 `{name}`**\n")
            lines.append("```json")
            lines.append(json.dumps(mask_json(args), ensure_ascii=False, indent=2))
            lines.append("```\n")

    elif isinstance(message, ToolMessage):
        name = getattr(message, "name", "?")
        lines.append(f"**📦 `{name}` 返回**\n")
        lines.append("```json")
        lines.append(pretty(message.content))
        lines.append("```\n")

    return lines


# --------------------------------------------------------------------------- 登录


def seed_code(mobile: str) -> bool:
    """开发环境把验证码直接种进 Redis（和 smoke 脚本同一套做法）。"""
    try:
        import redis

        url = os.environ.get("AGENT_REDIS_URL", "redis://localhost:6379/0")
        client = redis.from_url(url, socket_connect_timeout=2)
        client.set(f"waynboot:mobile_code:{mobile}_1234", '"1"', ex=600)
        client.close()
        return True
    except Exception:  # noqa: BLE001
        return False


def login_via_mall() -> str:
    """直接打 mall 的登录接口拿 Sa-Token（agent 这时候还没起）。

    ⚠️ 两个容易踩的点（都踩过了）：
    1. 路径是 ``/login``，**不是** ``/user/login`` —— 后者在 Sa-Token 的鉴权拦截里，
       会返回 ``{"code":401,"msg":"没有权限"}``，看起来像"登录接口要登录"。
    2. mall 的成功响应是 ``{"code":200,"msg":...,"data":"<token>"}``，
       ``data`` 直接就是 token 字符串，不是对象。写成 ``["data"]["token"]`` 会 KeyError。
    """
    with httpx.Client(base_url=MALL_BASE_URL, timeout=15, trust_env=False) as client:
        if not seed_code(MOBILE):
            client.post("/login/code", json={"mobile": MOBILE})
        res = client.post("/login", json={"mobile": MOBILE, "yzm": "1234"})
        res.raise_for_status()
        payload = res.json()
        if payload.get("code") != 200:
            raise RuntimeError(f"登录失败：{payload.get('msg')}")
        return str(payload["data"])


# --------------------------------------------------------------------------- 跑场景


async def run_scenario(
    graph: Any, scenario: Scenario, token: str | None, *, allow_write: bool = False
) -> dict:
    """跑一个场景，收集每个回合的消息。"""
    session = f"trace-{scenario.key}-{uuid.uuid4().hex[:6]}"
    config = {
        "configurable": {
            "thread_id": f"{(token or 'anon')[:8]}:{session}",
            "token": token,
        },
        "recursion_limit": 16,
    }

    blocks: list[dict[str, Any]] = []
    seen = 0

    for turn in scenario.turns:
        state = await graph.ainvoke({"messages": [HumanMessage(content=turn)]}, config)
        messages = list(state.get("messages", []))
        blocks.append({"kind": "turn", "messages": messages[seen:]})
        seen = len(messages)

        # 停在写操作确认环节：先记录待确认动作，再（可选）自动确认
        interrupts = state.get("__interrupt__") or ()
        if not interrupts:
            continue

        payload = getattr(interrupts[0], "value", None)
        blocks.append({"kind": "interrupt", "payload": payload})
        if not (scenario.auto_confirm and allow_write):
            break

        state = await graph.ainvoke(Command(resume={"approved": True, "note": None}), config)
        messages = list(state.get("messages", []))
        blocks.append({"kind": "turn", "messages": messages[seen:], "after_confirm": True})
        seen = len(messages)

    return {"session": session, "blocks": blocks}


def render_scenario(scenario: Scenario, data: dict, index: int) -> tuple[str, int]:
    """渲染成 markdown。返回 (文本, 工具调用次数)。"""
    parts: list[str] = [f"## 场景 {scenario.key}：{scenario.title}\n"]
    parts.append(f"> **看什么**：{scenario.focus}\n")

    tool_calls = 0
    turn_no = 0
    for block in data["blocks"]:
        if block["kind"] == "interrupt":
            payload = block["payload"] or {}
            parts.append("**⏸ 图在此暂停（interrupt）——等待用户确认**\n")
            parts.append("```json")
            parts.append(pretty(payload, limit=900))
            parts.append("```\n")
            parts.append(
                "> 注意：**到这里为止，写操作一个都没执行**。"
                "确认之前工具没有真正跑，所以「要不要退款」的决定权始终在用户手里。\n"
            )
            continue

        turn_no += 1
        suffix = "（用户确认后）" if block.get("after_confirm") else ""
        parts.append(f"### 第 {turn_no} 轮{suffix}\n")
        for message in block["messages"]:
            if isinstance(message, AIMessage):
                tool_calls += len(getattr(message, "tool_calls", None) or [])
            parts.extend(render_message(message))
        parts.append("")

    body = "\n".join(parts)
    header = (
        f"<!-- 由 scripts/export_trace.py 生成，时间 {datetime.now():%Y-%m-%d %H:%M} -->\n"
        f"<!-- 会话 {data['session']} -->\n\n"
    )
    return header + body, tool_calls


# --------------------------------------------------------------------------- 主流程


async def main() -> int:
    parser = argparse.ArgumentParser(description="导出 tool-call trace")
    parser.add_argument("--scenario", help="只跑某个场景（A/B/C/D）")
    parser.add_argument("--no-login", action="store_true", help="不带登录态跑")
    parser.add_argument(
        "--with-write",
        action="store_true",
        help="允许写操作场景真的执行（默认停在确认卡片刻，不改任何数据）",
    )
    args = parser.parse_args()

    if args.with_write:
        print("[WARN] 已开启 --with-write：场景 C 会**真的提交退款**，演示数据会被消耗\n")

    settings = get_settings()
    if not settings.llm_configured:
        print("❌ 没有 LLM Key")
        return 2

    token: str | None = None
    if not args.no_login:
        try:
            token = login_via_mall()
            print(f"[OK]   登录成功（token 前 8 位 {token[:8]}…，不会写进文档）")
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] 登录失败（{type(exc).__name__}），需要登录态的场景会走降级：{exc}")

    mall = MallClient(settings.mall_base_url, timeout=settings.mall_timeout_seconds)
    saver = RedisCheckpointSaver.from_settings(settings)
    idempotency = IdempotencyStore.from_settings(settings)
    graph = build_graph(
        llm=build_llm(settings),
        tools=build_all_tools(mall, idempotency),
        checkpointer=saver,
        history_max_messages=settings.history_max_messages,
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    index_lines = ["# Tool-call 流程样例（脱敏）\n"]
    total_calls = 0

    try:
        for i, scenario in enumerate(SCENARIOS, 1):
            if args.scenario and scenario.key != args.scenario.upper():
                continue
            if scenario.need_login and token is None:
                print(f"[SKIP] 场景 {scenario.key} 需要登录态")
                continue

            print(f"[RUN]  场景 {scenario.key}：{scenario.title}")
            try:
                data = await run_scenario(graph, scenario, token, allow_write=args.with_write)
            except Exception as exc:  # noqa: BLE001 —— 单个场景失败不该中断整份导出
                print(f"[FAIL] 场景 {scenario.key} 执行失败：{type(exc).__name__}: {exc}")
                continue

            body, calls = render_scenario(scenario, data, i)
            total_calls += calls
            path = OUT_DIR / f"scenario-{scenario.key}.md"
            path.write_text(body, encoding="utf-8")
            index_lines.append(
                f"- **场景 {scenario.key}**：{scenario.title} —— {calls} 次工具调用 → "
                f"[`docs/traces/scenario-{scenario.key}.md`](traces/scenario-{scenario.key}.md)"
            )
            print(f"[OK]   {path}（{calls} 次工具调用）")

        (OUT_DIR / "README.md").write_text("\n".join(index_lines) + "\n", encoding="utf-8")
        print(f"\n共 {total_calls} 次工具调用，索引见 {OUT_DIR / 'README.md'}")
    finally:
        await mall.aclose()
        await saver.aclose()
        await idempotency.aclose()

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
