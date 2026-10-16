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

import logging
import time

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.container import get_container
from app.kb.metrics import METRICS

logger = logging.getLogger(__name__)
router = APIRouter()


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


@router.post("/api/ask", response_model=AskResponse)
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
    rows = state.get("rows") or []
    metrics = state.get("metrics") or []

    return AskResponse(
        question=question,
        answer=state.get("answer") or "",
        sql=state.get("sql") or None,
        explanation=state.get("explanation") or None,
        needs_clarification=state.get("needs_clarification") or None,
        columns=state.get("columns") or [],
        rows=rows if req.include_rows else [],
        row_count=len(rows),
        recall={
            "tables": state.get("tables") or [],
            "metrics": metrics,
            "metric_names": [m.name for m in METRICS if m.key in metrics],
            "recall_notes": state.get("recall_notes") or [],
        },
        notes=state.get("notes") or [],
        attempts=state.get("attempts") or 0,
        elapsed_ms=elapsed,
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


@router.get("/api/metrics")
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
