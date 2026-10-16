"""流式输出的测试。

只测两个**纯函数**（``_answer_token`` / ``_updates``）——真正的 SSE 链路已经在真机上
端到端验过了（四条 step、46 个 token 片段、done 里带 SQL 和行数，
而且**流式拼出来的文本与 done.answer 逐字一致**）。

这里盯的是那几个容易悄悄写错的地方：过滤条件放宽了会漏出噪音，
写窄了则一个字都流不出来。
"""

from __future__ import annotations

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage

from app.streaming import NODE_LABELS, _answer_token, _updates


def _chunk(node: str, message) -> tuple:
    return (message, {"langgraph_node": node})


class TestAnswerToken:
    def test_accepts_chunk_from_answer_node(self):
        """真实模型逐字输出时给的是 AIMessageChunk。"""
        assert _answer_token(_chunk("answer", AIMessageChunk(content="上月"))) == "上月"

    def test_accepts_whole_message_too(self):
        """「一次性返回」的模型（以及测试里的假模型）给的是整条 AIMessage。

        **只认 Chunk 的话，那种模型下一个字都流不出来**——而且表现是"流式接口没反应"，
        不会报错，很难查。
        """
        assert _answer_token(_chunk("answer", AIMessage(content="上个月销售额"))) == "上个月销售额"

    def test_ignores_other_nodes(self):
        """generate 节点也在调模型，它产出的是 JSON。不过滤的话用户会在结论里
        看到半截 ``{"sql": ...}`` 混进来。"""
        assert _answer_token(_chunk("generate", AIMessageChunk(content='{"sql":'))) == ""

    def test_ignores_non_ai_messages(self):
        assert _answer_token(_chunk("answer", HumanMessage(content="问题"))) == ""
        assert _answer_token(_chunk("answer", ToolMessage(content="工具结果", tool_call_id="c1"))) == ""

    def test_handles_block_content(self):
        """有些模型/网关把 content 给成分块列表，不是纯字符串。"""
        message = AIMessageChunk(content=[{"type": "text", "text": "上"}, {"type": "text", "text": "月"}])
        assert _answer_token(_chunk("answer", message)) == "上月"

    def test_tolerates_malformed_chunk(self):
        """载荷形状不对时返回空串，而不是抛异常把整条流打断。"""
        assert _answer_token(None) == ""
        assert _answer_token("不是元组") == ""
        assert _answer_token((1,)) == ""


class TestUpdates:
    def test_splits_node_outputs(self):
        assert _updates({"recall": {"tables": []}}) == [("recall", {"tables": []})]

    def test_tolerates_non_dict(self):
        assert _updates(None) == []
        assert _updates("x") == []


def test_answer_node_has_no_step_label() -> None:
    """``answer`` 刻意没有进度文案——这条是防回退的。

    ``updates`` 模式的进度是"节点**跑完**"才报的，所以给 answer 配一句
    "正在组织结论…"的话，它会出现在**答案已经流完之后**：用户先看完答案，
    再看到"正在组织结论"，像是出了错。（真机上就是这么看到的。）
    """
    assert "answer" not in NODE_LABELS
