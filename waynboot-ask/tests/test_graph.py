"""LangGraph 主流程的测试。

**全程不联网、不连库**：LLM 换成返回预设 JSON 的假对象，DB 换成记账用的假对象，
向量库/ES 换成固定结果的假对象。这样能稳定地复现"第一次失败、第二次成功"这类
真实世界里偶发、测试里必须必然的场景。

要验证的四件事：
1. 正常路径：召回 → 生成 → 校验 → 执行 → 写结论
2. 重试路径：SQL 校验不过时，**要把失败原因带回给模型**再试一次
3. 反问路径：信息不足时走 clarification，不去查库
4. 放弃路径：重试用完还失败，要**如实说失败**而不是假装成功
"""

from __future__ import annotations

import json

import pytest

from app.nl2sql.graph import MAX_GENERATE_ATTEMPTS, build_graph
from app.stores import Hit


# ------------------------------------------------------------------ 替身


class FakeLLM:
    """按顺序吐出预设的回复。调用次数和收到的提示词都记下来供断言。"""

    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self.calls: list[list[dict]] = []

    def invoke(self, messages):
        self.calls.append(messages)
        if not self._replies:
            raise AssertionError("FakeLLM 收到的调用次数超出预期")
        content = self._replies.pop(0)
        return type("Msg", (), {"content": content})()

    @property
    def prompts(self) -> list[str]:
        return [m[-1]["content"] for m in self.calls]


class FakeEmbedding:
    def embed_one(self, text: str) -> list[float]:
        return [0.0] * 8

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] * 8 for _ in texts]


class FakeVectors:
    def search(self, vector, top_k=8, kinds=None):
        if kinds == ("metric",):
            return [Hit(kind="metric", name="gmv", text="指标 成交总额 口径…", score=0.9,
                        source="vector", payload={"kind": "metric", "name": "gmv",
                                                  "tables": ["shop_order"]})]
        return [Hit(kind="table", name="shop_order", text="数据表 shop_order…", score=0.8,
                    source="vector", payload={"kind": "table", "name": "shop_order"})]


class FakeFulltext:
    def search(self, query, top_k=8):
        return []


class FakeDB:
    """假数据库：按预设的"第几次调用抛错"来决定行为，用来演重试。"""

    def __init__(self, *, fail_validate: dict[int, str] | None = None,
                 fail_query: dict[int, str] | None = None,
                 rows: list[dict] | None = None) -> None:
        self.default_limit = 200
        self._fail_validate = fail_validate or {}
        self._fail_query = fail_query or {}
        self._rows = rows if rows is not None else [{"gmv": 12345.67}]
        self.validate_calls = 0
        self.query_calls = 0

    def validate(self, sql: str) -> str:
        self.validate_calls += 1
        if self.validate_calls in self._fail_validate:
            raise ValueError(self._fail_validate[self.validate_calls])
        return sql

    def enforce_limit(self, sql: str):
        return sql, False

    def query(self, sql: str):
        self.query_calls += 1
        if self.query_calls in self._fail_query:
            raise RuntimeError(self._fail_query[self.query_calls])
        return type("R", (), {
            "columns": list(self._rows[0].keys()) if self._rows else [],
            "rows": self._rows, "sql": sql, "notes": [],
        })()


def sql_reply(sql: str, explanation: str = "用了成交总额口径") -> str:
    return json.dumps({"sql": sql, "explanation": explanation, "needs_clarification": None},
                      ensure_ascii=False)


def clarify_reply(question: str) -> str:
    return json.dumps({"sql": None, "explanation": None, "needs_clarification": question},
                      ensure_ascii=False)


def build(llm, db):
    return build_graph(llm=llm, embedding=FakeEmbedding(), vectors=FakeVectors(),
                       fulltext=FakeFulltext(), db=db)


# ------------------------------------------------------------------ 正常路径


def test_happy_path():
    llm = FakeLLM([sql_reply("SELECT SUM(actual_price) FROM shop_order LIMIT 1"),
                   "上月销售额是 12345.67 元。"])
    state = build(llm, FakeDB()).invoke({"question": "上月销售额"})
    assert state["sql"].startswith("SELECT")
    assert state["rows"] == [{"gmv": 12345.67}]
    assert "12345.67" in state["answer"]
    assert state["attempts"] == 1
    assert state["tables"] == ["shop_order"]
    assert state["metrics"] == ["gmv"]


def test_metric_dependency_pulls_table_into_context():
    """指标命中了，它依赖的表必须被补进上下文——否则模型知道口径却不知道字段名。"""
    state = build(FakeLLM([sql_reply("SELECT 1 FROM shop_order LIMIT 1"), "ok"]),
                  FakeDB()).invoke({"question": "上月销售额"})
    assert "shop_order" in state["tables"]


def test_empty_result_skips_llm_answer_call():
    """空结果不该再叫一次 LLM——省一次调用，也从根上杜绝"对空表编分析"。"""
    llm = FakeLLM([sql_reply("SELECT 1 FROM shop_order LIMIT 1")])
    state = build(llm, FakeDB(rows=[])).invoke({"question": "某个月的数据"})
    assert "没有查到" in state["answer"]
    assert len(llm.calls) == 1  # 只生成了 SQL，没有第二次调用


# ------------------------------------------------------------------ 重试路径


def test_validate_failure_retries_with_reason():
    """校验失败后重试，**并且要把失败原因写进第二次的提示词**。

    这是整张图存在的理由：只说"再试一次"，模型大概率原样再错一遍。
    """
    llm = FakeLLM([
        sql_reply("SELECT * FROM secret_table LIMIT 1"),
        sql_reply("SELECT SUM(actual_price) FROM shop_order LIMIT 1"),
        "重试后成功。",
    ])
    db = FakeDB(fail_validate={1: "用到了白名单之外的表：secret_table"})
    state = build(llm, db).invoke({"question": "销售额"})

    assert db.query_calls == 1
    assert state["attempts"] == 2
    second_prompt = llm.prompts[1]
    assert "secret_table" in second_prompt
    assert "上一次尝试失败了" in second_prompt


def test_query_failure_retries():
    llm = FakeLLM([
        sql_reply("SELECT bad_column FROM shop_order LIMIT 1"),
        sql_reply("SELECT SUM(actual_price) FROM shop_order LIMIT 1"),
        "修好了。",
    ])
    db = FakeDB(fail_query={1: "Unknown column 'bad_column'"})
    state = build(llm, db).invoke({"question": "销售额"})
    assert state["attempts"] == 2
    assert "bad_column" in llm.prompts[1]
    assert state["answer"] == "修好了。"


def test_gives_up_after_max_attempts_and_says_so():
    """**不能硬撑**：重试用完还失败，必须如实说失败，绝不返回一条没跑成的 SQL 假装成功。"""
    llm = FakeLLM([sql_reply("SELECT * FROM nope LIMIT 1") for _ in range(MAX_GENERATE_ATTEMPTS)])
    db = FakeDB(fail_validate={i: "表不合法" for i in range(1, MAX_GENERATE_ATTEMPTS + 1)})
    state = build(llm, db).invoke({"question": "销售额"})

    assert db.query_calls == 0
    assert state["attempts"] == MAX_GENERATE_ATTEMPTS
    assert "没能完成" in state["answer"]
    assert "表不合法" in state["answer"]


# ------------------------------------------------------------------ 反问路径


def test_clarification_short_circuits_without_querying():
    """信息不足时反问，**坚决不去查库**——查了就会给出一个基于编造默认值的答案。"""
    llm = FakeLLM([clarify_reply("你要看哪个时间段的销售额？")])
    db = FakeDB()
    state = build(llm, db).invoke({"question": "销售额是多少"})
    assert state["needs_clarification"] == "你要看哪个时间段的销售额？"
    assert db.query_calls == 0
    assert db.validate_calls == 0
    assert not state.get("answer")


# ------------------------------------------------------------------ JSON 解析


@pytest.mark.parametrize("raw", [
    '{"sql": "SELECT 1", "explanation": null, "needs_clarification": null}',
    '```json\n{"sql": "SELECT 1", "explanation": null, "needs_clarification": null}\n```',
    '好的，这是结果：\n{"sql": "SELECT 1", "explanation": null, "needs_clarification": null}',
    '{"sql": "SELECT 1", "explanation": null, "needs_clarification": null}\n希望有帮助！',
])
def test_extract_json_tolerates_model_chatter(raw):
    """模型加代码栅栏、加前后缀都是常态，硬解会 100% 失败。"""
    llm = FakeLLM([raw, "答完了"])
    state = build(llm, FakeDB()).invoke({"question": "x"})
    assert state["sql"] == "SELECT 1"


def test_extract_json_rejects_garbage():
    llm = FakeLLM(["我不知道该怎么写成 SQL"])
    with pytest.raises(ValueError, match="找不到 JSON"):
        build(llm, FakeDB()).invoke({"question": "x"})
