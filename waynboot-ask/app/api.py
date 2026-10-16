"""HTTP 接口。

只有四个：

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | ``/api/ask`` | 问数主入口 |
| GET | ``/api/health`` | 依赖探活 |
| GET | ``/api/metrics`` | 列出全部指标口径（给人看的，也是调试召回的工具） |
| GET | ``/`` | 一个极简的自测页面 |

## 为什么返回里要带 SQL 和召回结果

问数系统最怕的是"答案看着像对的"。把 ``sql``、``recall``、``notes`` 一起返回，
用户（以及验收脚本）就能**自己核对这条答案是怎么算出来的**。
黑盒答案在报表场景里没人敢用。
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.container import get_container
from app.kb.metrics import METRICS
from app.streaming import stream_ask

logger = logging.getLogger(__name__)
router = APIRouter()


async def require_access_token(request: Request) -> None:
    """可选的访问令牌闸门（配置 ``ASK_ACCESS_TOKEN`` 后启用）。

    用 ``secrets.compare_digest`` 而不是 ``==``：字符串比较会在第一个不同的字符处返回，
    理论上能被计时攻击逐个字符试出来。这类闸门虽然挡不住有耐心的攻击者，
    但也没必要在"比较"这一步先输一次。

    **刻意不覆盖 ``/api/health``**：编排系统要用它判断实例是否活着，那时候还没有业务凭证；
    而且它只报依赖通不通，不返回任何业务数据。
    """
    expected = (request.app.state.settings.access_token or "").strip()
    if not expected:
        return
    provided = request.headers.get("X-Ask-Token", "")
    if not secrets.compare_digest(provided, expected):
        logger.warning("拒绝访问：X-Ask-Token 缺失或不匹配 path=%s", request.url.path)
        raise HTTPException(status_code=401, detail="缺少或错误的 X-Ask-Token")


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=500, description="自然语言问题")
    include_rows: bool = Field(True, description="是否在响应里带上明细行（验收/调试用）")


class AskResponse(BaseModel):
    question: str
    answer: str
    sql: str | None = None
    explanation: str | None = None
    needs_clarification: str | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[dict] = Field(default_factory=list)
    row_count: int = 0
    recall: dict = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
    attempts: int = 0
    elapsed_ms: int = 0


@router.post("/api/ask", response_model=AskResponse, dependencies=[Depends(require_access_token)])
def ask(req: AskRequest) -> AskResponse:
    """主入口。留意这里是 **def 不是 async def**：

    整条链路（embedding 调用、LLM 生成、MySQL 查询、ES 检索）全是同步阻塞 IO，
    写成 ``async def`` 反而会阻塞事件循环；用普通 ``def`` FastAPI 会把它丢进
    线程池跑，并发性能更好。这是 FastAPI 里一个很容易踩反的点。
    """
    container = get_container()
    if container.graph is None:
        raise HTTPException(
            status_code=503,
            detail="LLM 未配置，无法问数。检查 ASK_LLM_API_KEY 或环境变量 DEEPSEEK_API_KEY。",
        )

    question = req.question.strip()
    start = time.perf_counter()

    try:
        state = container.graph.invoke({"question": question})
    except Exception as exc:  # noqa: BLE001 —— 图内的意外异常要带着上下文抛给用户
        logger.exception("问数流程异常")
        raise HTTPException(status_code=500, detail=f"问数失败：{type(exc).__name__}: {exc}") from exc

    elapsed = int((time.perf_counter() - start) * 1000)
    return to_response(state, question, elapsed_ms=elapsed, include_rows=req.include_rows)


def to_response(state: dict, question: str, *, elapsed_ms: int, include_rows: bool = True) -> AskResponse:
    """把图的最终状态组装成响应体。

    **抽出来是为了让流式和非流式两条路返回同一个形状**：前端只需要会渲染一种结构，
    而"流到最后拿到的 done"和"直接 POST /api/ask"能互换。
    两份各写一遍的话，改了一处忘了另一处是迟早的事。
    """
    rows = state.get("rows") or []
    metrics = state.get("metrics") or []
    return AskResponse(
        question=question,
        answer=state.get("answer") or "",
        sql=state.get("sql") or None,
        explanation=state.get("explanation") or None,
        needs_clarification=state.get("needs_clarification") or None,
        columns=state.get("columns") or [],
        rows=rows if include_rows else [],
        row_count=len(rows),
        recall={
            "tables": state.get("tables") or [],
            "metrics": metrics,
            "metric_names": [m.name for m in METRICS if m.key in metrics],
            "recall_notes": state.get("recall_notes") or [],
        },
        notes=state.get("notes") or [],
        attempts=state.get("attempts") or 0,
        elapsed_ms=elapsed_ms,
    )


@router.post("/api/ask/stream", dependencies=[Depends(require_access_token)])
async def ask_stream(req: AskRequest) -> StreamingResponse:
    """问数（流式）。事件协议见 ``app/streaming.py`` 的模块注释。

    这里是 **``async def``**，和上面那个 ``def`` 正好相反——因为 ``graph.astream``
    本身就是异步迭代器，在异步上下文里才能边跑边吐。上面那个走的是同步阻塞 IO，
    所以用线程池；两条路的取舍不同，不是写错了。
    """
    container = get_container()
    if container.graph is None:
        raise HTTPException(
            status_code=503,
            detail="LLM 未配置，无法问数。检查 ASK_LLM_API_KEY 或环境变量 DEEPSEEK_API_KEY。",
        )

    question = req.question.strip()
    started = time.perf_counter()

    async def event_source() -> AsyncIterator[str]:
        async for event in stream_ask(container.graph, question):
            payload = event["data"]
            # done 事件的载荷要和非流式接口**完全一致**，所以在这里统一组装。
            if event["event"] == "done" and "question" in payload:
                payload = to_response(
                    payload, question,
                    elapsed_ms=int((time.perf_counter() - started) * 1000),
                    include_rows=req.include_rows,
                ).model_dump()
            # ⚠️ 必须先过 jsonable_encoder 再 json.dumps。
            # 查询结果里是 MySQL 的 Decimal / datetime，直接 dumps 会抛
            # "Object of type Decimal is not JSON serializable"——
            # 而那是在**流已经开始了之后**才抛，表现是"连接莫名其妙断在半路"，
            # 连 done 都发不出去（踩过）。非流式接口没事，是因为 FastAPI 帮它做了这一步。
            yield (
                f"event: {event['event']}\n"
                f"data: {json.dumps(jsonable_encoder(payload), ensure_ascii=False)}\n\n"
            )

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # 有些反代会缓冲流式响应，那样 SSE 就完全失去意义了
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/health")
def health() -> dict:
    container = get_container()
    status = container.health()
    # "ok" 只表示服务活着；依赖挂了要让调用方一眼看出来，而不是等它 500
    degraded = [k for k, v in status.items() if isinstance(v, str) and v.startswith("fail")]
    return {
        "service": "waynboot-ask",
        "status": "degraded" if degraded else "ok",
        "degraded": degraded,
        "dependencies": status,
    }


@router.get("/api/metrics", dependencies=[Depends(require_access_token)])
def list_metrics() -> dict:
    """把 11 个指标的口径原样吐出来。给使用者核对，也是排查"答得不对"的第一步。"""
    return {
        "count": len(METRICS),
        "metrics": [
            {
                "key": m.key,
                "name": m.name,
                "aliases": m.aliases,
                "definition": m.definition,
                "formula": m.formula,
                "tables": m.tables,
                "dimension_hints": m.dimension_hints,
                "notes": m.notes,
            }
            for m in METRICS
        ],
    }
