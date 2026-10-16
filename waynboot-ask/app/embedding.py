"""向量化：硅基流动（SiliconFlow）的 OpenAI 兼容 Embedding 接口。

选它而不是本地跑 HuggingFace 的原因（见 docs/DECISIONS.md D2）：

- 本机是 Windows + 没有独显，``sentence-transformers`` 拉模型要几百 MB，
  首次加载还要等十几秒，每次重启服务都重来一遍；
- 走 API 只依赖网络，元数据一共就几百条文本，一次建库几分钱。

**为什么单独抽一个类而不是直接调 httpx**：测试里要能换成一个不发网络的替身，
否则每跑一次单测就要花真钱、还依赖外网。
"""

from __future__ import annotations

import hashlib
import logging

import httpx

logger = logging.getLogger(__name__)


class EmbeddingError(Exception):
    """向量化失败。带上 provider 的原始信息，方便定位是配额还是网络问题。"""


class SiliconFlowEmbedding:
    """硅基流动 Embedding 客户端（也可用于任何 OpenAI 兼容的 ``/embeddings`` 接口）。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        dim: int,
        batch_size: int = 32,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._model = model
        self._dim = dim
        self._batch_size = max(1, batch_size)
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_seconds),
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
        )

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def model(self) -> str:
        return self._model

    def close(self) -> None:
        self._client.close()

    def embed(self, texts: list[str]) -> list[list[float]]:
        """批量向量化。内部按 ``batch_size`` 分批，顺序与入参一一对应。

        为什么不让调用方自己分批：分批是**接口的硬约束**（单次请求体有大小上限），
        不是业务逻辑，藏在客户端里调用方就不用惦记。
        """
        if not texts:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            chunk = texts[start : start + self._batch_size]
            vectors.extend(self._embed_chunk(chunk))
        return vectors

    def embed_one(self, text: str) -> list[float]:
        return self.embed([text])[0]

    def _embed_chunk(self, chunk: list[str]) -> list[list[float]]:
        try:
            resp = self._client.post(
                "/embeddings",
                json={"model": self._model, "input": chunk, "encoding_format": "float"},
            )
        except httpx.HTTPError as exc:
            raise EmbeddingError(f"调用 Embedding 接口失败（网络层）：{exc}") from exc

        if resp.status_code != 200:
            # 把 provider 的原话带出来：401 是 key 不对，400 常见于模型名写错
            raise EmbeddingError(
                f"Embedding 接口返回 {resp.status_code}：{resp.text[:300]}"
            )

        payload = resp.json()
        items = sorted(payload.get("data", []), key=lambda d: d.get("index", 0))
        vectors = [item["embedding"] for item in items]
        if len(vectors) != len(chunk):
            raise EmbeddingError(
                f"返回条数与请求不一致：请求 {len(chunk)} 条，返回 {len(vectors)} 条"
            )
        for vec in vectors:
            if len(vec) != self._dim:
                raise EmbeddingError(
                    f"向量维度与配置不符：配置 {self._dim}，实际 {len(vec)}。"
                    "改模型时要同步改 ASK_EMBEDDING_DIM，否则 Qdrant 建集合会失败。"
                )
        return vectors


class HashEmbedding:
    """离线替身：把文本散列成确定性向量，**只给测试用**。

    它没有任何语义（"订单"和"销售额"的相似度不会更高），所以只能验证
    "链路通不通、维度对不对、批量顺序有没有错位"，不能用来评估召回质量。
    单测不联网、不花钱、可重复，代价就是换个角度骗不了自己。
    """

    def __init__(self, dim: int = 1024) -> None:
        self._dim = dim

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def model(self) -> str:
        return "hash-embedding(for-test)"

    def close(self) -> None:  # 与真实实现保持同一接口
        return None

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]

    def embed_one(self, text: str) -> list[float]:
        return self._vector(text)

    def _vector(self, text: str) -> list[float]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        # 32 字节摘要循环铺满 dim 维，再归一化到 [-1, 1]
        raw = [digest[i % len(digest)] / 255.0 * 2 - 1 for i in range(self._dim)]
        norm = sum(v * v for v in raw) ** 0.5 or 1.0
        return [v / norm for v in raw]
