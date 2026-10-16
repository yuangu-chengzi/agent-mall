"""SSE 流式输出：把问数的执行过程翻译成一串事件。

## 为什么值得做

一次问数要 5~10 秒（召回 + 生成 SQL + 执行 + 组织结论，其中两次 LLM 调用占大头）。
一次性返回就是**盯着空白等 8 秒**——用户不知道是在跑还是卡住了。
流式先把"现在在干什么"推出去，体感完全不同。

事件协议（前端按 ``event`` 分发，每个事件的 ``data`` 都是一行 JSON）::

    event: step   data: {"node": "recall", "label": "正在召回相关的表和指标…"}
    event: token  data: {"text": "上个月"}
    event: done   data: {...与 POST /api/ask 的响应体完全一致...}

## 两个刻意的取舍

**① 只流 `answer` 节点的 token，不流 `generate` 的。**
生成那步的产出是 JSON（``{"sql": "...", "explanation": "..."}``），
把半截 JSON 一个字一个字推给用户是**纯粹的噪音**。进度由 ``step`` 事件给，
用户看到"正在生成 SQL…"就够了。

**② 最后仍然发一个完整的 `done`，而不是让前端自己拼。**
逐字流出来的文本**不保证**等于最终答复（分块边界、模型重试、空结果分支都会让它对不上）。
前端拿 ``done`` 里那份**权威结果**去覆盖，就不会出现"流出来的和最后存的不是一回事"。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk

logger = logging.getLogger(__name__)

#: 流式模式：``messages`` 给逐字文本，``updates`` 给"哪个节点跑完了"（用来报进度）
STREAM_MODES = ["messages", "updates"]

#: 节点 → 给用户看的进度文案。
#:
#: 为什么手写而不是拿节点名直接展示：``recall`` / ``nl2sql`` 这种名字是给开发者看的，
#: 用户看到会一头雾水。
#:
#: **刻意没有 ``answer``**：``updates`` 模式的进度是"节点**跑完**"才报的，
#: 给 answer 也配一句"正在组织结论…"的话，它会出现在**答案已经流完之后**——
#: 用户先看到完整答案，再看到"正在组织结论"，像是出了错。
#: 这个节点的进度本来就由 token 本身表达，不需要额外报。
NODE_LABELS: dict[str, str] = {
    "recall": "正在召回相关的表和指标…",
    "generate": "正在生成 SQL…",
    "validate": "正在校验 SQL…",
    "execute": "正在执行查询…",
    "fail": "遇到问题了",
}

#: 只从这个节点流 token（见模块注释的取舍①）
_TOKEN_NODE = "answer"


def _text_of(content: Any) -> str:
    """兼容 ``content`` 的两种形态：纯字符串、或分块列表（不同模型/网关格式不一）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(block.get("text", "")) if isinstance(block, dict) else str(block)
            for block in content
        )
    return ""


async def stream_ask(graph: Any, question: str) -> AsyncIterator[dict[str, Any]]:
    """跑一次问数并逐段产出事件。"""
    state: dict[str, Any] = {"question": question}

    try:
        async for mode, chunk in graph.astream({"question": question}, stream_mode=STREAM_MODES):
            if mode == "messages":
                text = _answer_token(chunk)
                if text:
                    yield {"event": "token", "data": {"text": text}}
            elif mode == "updates":
                for node, output in _updates(chunk):
                    label = NODE_LABELS.get(node)
                    if label:
                        yield {"event": "step", "data": {"node": node, "label": label}}
                    # 各节点返回的就是要合进 state 的那部分，攒起来当最终状态用。
                    # 这样不用给图配 checkpointer——它本来就不需要跨请求保存任何东西。
                    if isinstance(output, dict):
                        state.update(output)
    except Exception as exc:  # noqa: BLE001
        # 流式路径同样**不能静默断线**：出错也要发一个 done，
        # 把原因写进 answer 里，否则前端只会看到一个莫名其妙结束的连接。
        logger.exception("问数流式执行失败：%s", exc)
        yield {
            "event": "done",
            "data": {"question": question, "answer": f"问数失败：{type(exc).__name__}: {exc}",
                     "degraded": True, "reason": "error"},
        }
        return

    yield {"event": "done", "data": state}


def _answer_token(chunk: Any) -> str:
    """从 ``stream_mode="messages"`` 的载荷里取 answer 节点的文本片段。

    两个过滤都不能少：
    1. **只认 answer 节点**——generate 节点也在调模型，不过滤的话用户会在结论里
       看到半截 JSON 混进来。
    2. **同时接受 AIMessage 与 AIMessageChunk**：真实模型逐字输出时是 Chunk，
       而"一次性返回"的模型（以及测试里的假模型）给的是整条 Message——
       只认 Chunk 的话一个字都流不出来。
    """
    if not isinstance(chunk, tuple) or len(chunk) != 2:
        return ""
    message, metadata = chunk
    if metadata.get("langgraph_node") != _TOKEN_NODE:
        return ""
    if not isinstance(message, (AIMessage, AIMessageChunk)):
        return ""
    return _text_of(message.content)


def _updates(chunk: Any) -> list[tuple[str, Any]]:
    """``stream_mode="updates"`` 的载荷是 ``{节点名: 节点输出}``。"""
    if not isinstance(chunk, dict):
        return []
    return [(str(node), output) for node, output in chunk.items() if isinstance(node, str)]
