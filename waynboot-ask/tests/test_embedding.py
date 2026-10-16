"""向量化客户端的测试。

真实实现要联网花钱，所以这里全部用 ``HashEmbedding`` 替身 + 一个假的 HTTP 客户端。
验证的是**接口契约**（批量顺序、维度校验、错误信息），不是语义质量——
语义好不好只能靠 ``scripts/verify_answers.py`` 那种端到端跑。
"""

from __future__ import annotations

import httpx
import pytest

from app.embedding import EmbeddingError, HashEmbedding, SiliconFlowEmbedding


class TestHashEmbedding:
    """替身本身也要测：它是所有单测的基础，它错了别的测试就全是假绿。"""

    def test_dimension_matches_configured(self):
        assert len(HashEmbedding(dim=64).embed_one("x")) == 64

    def test_deterministic(self):
        """同样的输入必须给同样的向量，否则测试无法重复。"""
        emb = HashEmbedding(dim=32)
        assert emb.embed_one("订单") == emb.embed_one("订单")

    def test_different_text_differs(self):
        emb = HashEmbedding(dim=32)
        assert emb.embed_one("订单") != emb.embed_one("商品")

    def test_batch_order_matches_input(self):
        """批量接口最容易出的错是**顺序错位**——第 3 条文本配了第 1 个向量。"""
        emb = HashEmbedding(dim=32)
        texts = ["甲", "乙", "丙", "丁"]
        vectors = emb.embed(texts)
        assert vectors == [emb.embed_one(t) for t in texts]

    def test_vectors_are_normalised(self):
        vec = HashEmbedding(dim=128).embed_one("归一化检查")
        norm = sum(v * v for v in vec) ** 0.5
        assert abs(norm - 1.0) < 1e-9

    def test_empty_input(self):
        assert HashEmbedding().embed([]) == []


def _client_with(handler) -> SiliconFlowEmbedding:
    """造一个把 HTTP 层换成假 handler 的客户端。"""
    emb = SiliconFlowEmbedding(
        base_url="https://example.invalid/v1", api_key="k",
        model="m", dim=4, batch_size=2,
    )
    emb._client = httpx.Client(
        base_url="https://example.invalid/v1",
        transport=httpx.MockTransport(handler),
    )
    return emb


class TestSiliconFlowEmbedding:
    def test_parses_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path.endswith("/embeddings")
            return httpx.Response(200, json={
                "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]
            })

        emb = _client_with(handler)
        assert emb.embed_one("x") == [0.1, 0.2, 0.3, 0.4]

    def test_sorts_by_index_not_arrival_order(self):
        """服务端返回的顺序**不保证**与请求一致，必须按 index 重排。

        这条如果错了，表现是"召回结果偶尔莫名其妙"——最难查的那种 bug。
        """
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "data": [
                    {"index": 1, "embedding": [1.0, 1.0, 1.0, 1.0]},
                    {"index": 0, "embedding": [0.0, 0.0, 0.0, 0.0]},
                ]
            })

        emb = _client_with(handler)
        assert emb.embed(["first", "second"]) == [[0.0] * 4, [1.0] * 4]

    def test_batching_splits_requests(self):
        """batch_size=2 时 5 条文本应该发 3 次请求（2+2+1）。"""
        calls: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json as _json

            payload = _json.loads(request.content)
            batch = payload["input"]
            calls.append(len(batch))
            return httpx.Response(200, json={
                "data": [{"index": i, "embedding": [0.1, 0.2, 0.3, 0.4]}
                         for i in range(len(batch))]
            })

        emb = _client_with(handler)
        result = emb.embed(["a", "b", "c", "d", "e"])
        assert calls == [2, 2, 1]
        assert len(result) == 5

    def test_wrong_dimension_raises(self):
        """维度对不上要**立刻报错**，不能等 Qdrant 建集合时才炸。"""
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}]})

        emb = _client_with(handler)
        with pytest.raises(EmbeddingError, match="维度"):
            emb.embed_one("x")

    def test_count_mismatch_raises(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * 4}]})

        emb = _client_with(handler)
        with pytest.raises(EmbeddingError, match="条数"):
            emb.embed(["a", "b"])

    def test_http_error_carries_provider_message(self):
        """401/400 要带上 provider 的原话——不然只能靠猜是 key 问题还是模型名写错。"""
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text="invalid api key")

        emb = _client_with(handler)
        with pytest.raises(EmbeddingError, match="401"):
            emb.embed_one("x")

    def test_network_error_raises_embedding_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("boom")

        emb = _client_with(handler)
        with pytest.raises(EmbeddingError, match="网络层"):
            emb.embed_one("x")
