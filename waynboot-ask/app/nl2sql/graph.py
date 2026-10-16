"""问数主流程（LangGraph 状态机）。

## 为什么这里用 LangGraph，而不是几个函数顺序调用

因为**流程里有环**：生成的 SQL 可能校验不过（用了白名单外的表），
或者执行时报错（字段名写错、GROUP BY 违规）。这时要带着"上次错在哪"回去重写。
"重试"听着像三行 for 循环，但真正让它值得画成图的是**状态要跨轮传递**：
第二次生成必须知道第一次为什么失败，否则模型只会把同一个错误再犯一遍。

```
        ┌──────────────────────────────┐
        ▼                              │
  recall ──▶ generate ──▶ validate ──▶ execute ──▶ answer ──▶ END
                 ▲          │            │
                 │          │            │
                 └──────────┴────────────┘
                   校验/执行失败，带着 error 回到 generate
                   （attempts 到上限就放弃并如实告知）
```

## 三个"不"

- **不猜**：缺必要限定条件时走 clarification 出口，不编默认值。
- **不裸奔**：生成的 SQL 必须过 ``ReadOnlyDB.validate``（白名单 + 只读 + 限量）。
- **不硬撑**：重试用完还失败就如实说失败，绝不返回一条没跑成的 SQL 假装成功。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph

from app.nl2sql import prompts

logger = logging.getLogger(__name__)

MAX_GENERATE_ATTEMPTS = 3


class AskState(TypedDict, total=False):
    """图的状态。所有节点共享它，**只增不改**（每个节点返回要更新的键）。"""

    question: str
    # 召回
    context: str
    tables: list[str]
    metrics: list[str]
    recall_notes: list[str]
    # 生成
    sql: str
    explanation: str
    needs_clarification: str
    attempts: int
    error: str
    # 执行
    columns: list[str]
    rows: list[dict[str, Any]]
    notes: list[str]
    # 结论
    answer: str


def _extract_json(text: str) -> dict[str, Any]:
    """从模型输出里抠出 JSON 对象。

    为什么不直接 ``json.loads``：模型偶尔会加代码栅栏、加"好的，这是结果："，
    或者把 JSON 后面再跟一段解释。这几种都很常见，硬解会 100% 失败。
    先直接解，不行再退化成"抓第一个花括号块"。
    """
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise ValueError(f"模型输出不是合法 JSON：{text[:200]}") from exc
    raise ValueError(f"模型输出里找不到 JSON：{text[:200]}")


def build_graph(*, llm, embedding, vectors, fulltext, db, join_graph=None):
    """组装并编译状态图。

    依赖全部由参数注入（而不是在节点里 import 全局单例），
    这样测试里可以传替身：假 LLM、假向量库、假数据库。
    ``join_graph`` 传 None 就不做补桥，测试里常常不需要。
    """

    # ---------------------------------------------------------------- 召回
    def recall_node(state: AskState) -> dict[str, Any]:
        from app.retrieval.recall import recall

        result = recall(
            state["question"],
            embedding=embedding,
            vectors=vectors,
            fulltext=fulltext,
            join_graph=join_graph,
        )
        logger.info("召回完成：%s", result.summary())
        return {
            "context": result.context,
            "tables": result.table_names(),
            "metrics": result.metric_keys(),
            "recall_notes": result.notes,
        }

    # ---------------------------------------------------------------- 生成
    def generate_node(state: AskState) -> dict[str, Any]:
        attempt = state.get("attempts", 0) + 1
        prompt = prompts.build_sql_user_prompt(state["question"], state["context"])

        # 把上一次的失败原因带回给模型——这是"重试"能起作用的关键。
        # 只说"再试一次"，模型大概率原样再错一遍。
        error = state.get("error")
        if error:
            prompt += (
                f"\n\n# 上一次尝试失败了，请修正\n"
                f"上次生成的 SQL：\n{state.get('sql') or '(未生成)'}\n\n"
                f"失败原因：{error}\n"
                f"请针对这个原因改写，不要重复同样的错误。"
            )

        response = llm.invoke([
            {"role": "system", "content": prompts.SQL_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ])
        payload = _extract_json(response.content)

        return {
            "attempts": attempt,
            "sql": payload.get("sql") or "",
            "explanation": payload.get("explanation") or "",
            "needs_clarification": payload.get("needs_clarification") or "",
            "error": "",
        }

    # ---------------------------------------------------------------- 校验
    def validate_node(state: AskState) -> dict[str, Any]:
        sql = (state.get("sql") or "").strip()
        if not sql:
            return {"error": "模型没有生成 SQL"}
        try:
            safe_sql = db.validate(sql)
        except Exception as exc:  # SqlRejected
            logger.warning("SQL 校验不通过：%s", exc)
            return {"error": str(exc)}
        # 守卫做的是"能不能执行"，这里额外做一次语义提醒：
        # 没写 LIMIT 不算错（执行层会补），但要让用户知道结果被截断过
        safe_sql, appended = db.enforce_limit(safe_sql)
        notes = list(state.get("notes") or [])
        if appended:
            notes.append(f"模型没写 LIMIT，已自动补上（最多 {db.default_limit} 行）")
        return {"sql": safe_sql, "error": "", "notes": notes}

    # ---------------------------------------------------------------- 执行
    def execute_node(state: AskState) -> dict[str, Any]:
        try:
            result = db.query(state["sql"])
        except Exception as exc:  # noqa: BLE001 —— 数据库报错原因很多，都要能回到重试
            logger.warning("SQL 执行失败：%s", exc)
            return {"error": f"数据库执行报错：{exc}"}
        return {
            "columns": result.columns,
            "rows": result.rows,
            "notes": list(state.get("notes") or []) + result.notes,
            "error": "",
        }

    # ---------------------------------------------------------------- 结论
    def answer_node(state: AskState) -> dict[str, Any]:
        rows = state.get("rows") or []
        if not rows:
            # 空结果不必再问模型一次，直接给结论——省钱也更快，而且不会出现
            # "模型对着一张空表编出一段分析"这种事
            return {"answer": "没有查到符合条件的数据。可以检查一下时间范围或筛选条件是否写得太窄。"}

        response = llm.invoke([
            {"role": "system", "content": prompts.ANSWER_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": prompts.build_answer_user_prompt(
                    question=state["question"],
                    sql=state["sql"],
                    columns=state.get("columns") or [],
                    rows=rows,
                    notes=list(state.get("notes") or []),
                ),
            },
        ])
        return {"answer": response.content.strip()}

    # ---------------------------------------------------------------- 失败
    def fail_node(state: AskState) -> dict[str, Any]:
        """重试用完仍然失败时的出口。

        **一定要有这么一个节点**：如果让图直接 END，调用方会拿到一个
        既没有 answer 也没有 needs_clarification 的空结果，前端只能显示空白，
        用户完全不知道发生了什么。宁可给一句"我失败了 + 为什么"。
        """
        reason = state.get("error") or "未知原因"
        return {
            "answer": (
                f"没能完成这次查询（已尝试 {state.get('attempts', 0)} 次）。\n"
                f"最后的失败原因：{reason}\n"
                "可以换个说法再问一次，或者把问题拆得更具体一些（比如明确时间范围）。"
            )
        }

    # ---------------------------------------------------------------- 分支
    def after_generate(state: AskState) -> str:
        """模型选择了反问，还是给了 SQL？"""
        if state.get("needs_clarification"):
            return "ask"
        if state.get("attempts", 0) > MAX_GENERATE_ATTEMPTS:
            return "give_up"
        return "validate"

    def after_validate(state: AskState) -> str:
        if not state.get("error"):
            return "execute"
        if state.get("attempts", 0) >= MAX_GENERATE_ATTEMPTS:
            return "give_up"
        return "retry"

    def after_execute(state: AskState) -> str:
        if not state.get("error"):
            return "answer"
        if state.get("attempts", 0) >= MAX_GENERATE_ATTEMPTS:
            return "give_up"
        return "retry"

    # ---------------------------------------------------------------- 组装
    graph = StateGraph(AskState)
    graph.add_node("recall", recall_node)
    graph.add_node("generate", generate_node)
    graph.add_node("validate", validate_node)
    graph.add_node("execute", execute_node)
    graph.add_node("answer", answer_node)
    graph.add_node("fail", fail_node)

    graph.set_entry_point("recall")
    graph.add_edge("recall", "generate")
    graph.add_conditional_edges(
        "generate",
        after_generate,
        # "ask" 直接结束：模型已经给出了反问，那句话就在 needs_clarification 里
        {"validate": "validate", "ask": END, "give_up": "fail"},
    )
    graph.add_conditional_edges(
        "validate",
        after_validate,
        {"execute": "execute", "retry": "generate", "give_up": "fail"},
    )
    graph.add_conditional_edges(
        "execute",
        after_execute,
        {"answer": "answer", "retry": "generate", "give_up": "fail"},
    )
    graph.add_edge("answer", END)
    graph.add_edge("fail", END)

    return graph.compile()
