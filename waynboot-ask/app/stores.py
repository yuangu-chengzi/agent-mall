"""两个检索引擎的封装：Qdrant（向量）+ Elasticsearch（全文）。

## 为什么是"两个"而不是一个

因为它们擅长的事根本不同，这是本项目最该记住的一个判断：

- **向量**擅长"意思像"。「销售额」「营收」「卖了多少钱」字面上没有一个字相同，
  但语义接近，向量能找回来。反过来，向量对"精确取值"很不敏感——
  问「茶具类目」，它可能把「餐具」「杯具」一起召回。
- **全文**擅长"字对字"。「茶具」就是要精确命中 `shop_category.name = '茶具'`，
  IK 分词 + 倒排索引干这个比向量准得多，而且能给出"到底是什么值、属于哪个字段"。

所以索引分两份，检索时**并行跑完再合并**（多路召回），这也是 shopkeeper-agent
里"混合检索"那一章想讲的事。

> Phase 2 练习：现在两路召回的合并策略是最朴素的「按分数排序去重」（见 retrieval/recall.py）。
> 可以试着换成 RRF（Reciprocal Rank Fusion），比较召回质量差异。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from elasticsearch import Elasticsearch, helpers
from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchAny,
    MatchValue,
    PointStruct,
    VectorParams,
)

logger = logging.getLogger(__name__)

# UUIDv5 的命名空间：同一个逻辑 key 永远算出同一个 point id，
# 于是"重建索引"是幂等覆盖而不是产生一堆重复点。
_POINT_NAMESPACE = uuid.UUID("6f1d0d3c-8f9a-4b2e-9c7d-1a2b3c4d5e6f")


@dataclass
class Hit:
    """一路召回的结果。``score`` 只在同一路内部可比，跨路比较没有意义。"""

    kind: str            # table / column / metric / value
    name: str            # 表名 / 字段名 / 指标 key / 取值
    text: str            # 给 LLM 看的原文
    score: float
    source: str          # vector / fulltext
    payload: dict[str, Any]


class VectorStore:
    """Qdrant 封装。只暴露本服务用得到的三件事：建集合、写点、查点。"""

    def __init__(self, url: str, collection: str) -> None:
        self._client = QdrantClient(url=url)
        self._collection = collection

    @property
    def collection(self) -> str:
        return self._collection

    def recreate(self, dim: int) -> None:
        """删掉重建。建知识库是离线批处理，重建比"增量合并"简单可靠得多。"""
        if self._client.collection_exists(self._collection):
            self._client.delete_collection(self._collection)
        self._client.create_collection(
            collection_name=self._collection,
            # COSINE 是文本向量的默认选择。Qdrant 会在写入时把向量归一化，
            # 所以这里不需要自己先除模长。
            vectors_config=VectorParams(size=dim, distance=Distance.COSINE),
        )
        logger.info("Qdrant 集合已重建：%s（dim=%d）", self._collection, dim)

    def upsert(self, docs: list[tuple[str, list[float], dict[str, Any]]]) -> int:
        """写入。``docs`` 是 ``(逻辑key, 向量, payload)`` 三元组列表。"""
        if not docs:
            return 0
        points = [
            PointStruct(
                id=str(uuid.uuid5(_POINT_NAMESPACE, key)),
                vector=vector,
                payload=payload,
            )
            for key, vector, payload in docs
        ]
        self._client.upsert(collection_name=self._collection, points=points, wait=True)
        return len(points)

    def search(
        self,
        vector: list[float],
        top_k: int = 8,
        kinds: tuple[str, ...] | None = None,
    ) -> list[Hit]:
        """按向量找最近的若干条。``kinds`` 可按类型过滤（只找指标、只找表……）。"""
        query_filter = None
        if kinds:
            query_filter = Filter(
                should=[FieldCondition(key="kind", match=MatchValue(value=k)) for k in kinds]
            )
        # 注意：qdrant-client 1.19 已经没有 ``client.search()`` 了，只有 ``query_points()``。
        # 网上大量 1.7 时代的示例代码照抄会直接 AttributeError。
        response = self._client.query_points(
            collection_name=self._collection,
            query=vector,
            limit=top_k,
            query_filter=query_filter,
            with_payload=True,
        )
        hits: list[Hit] = []
        for point in response.points:
            payload = dict(point.payload or {})
            hits.append(
                Hit(
                    kind=str(payload.get("kind", "")),
                    name=str(payload.get("name", "")),
                    text=str(payload.get("text", "")),
                    score=float(point.score),
                    source="vector",
                    payload=payload,
                )
            )
        return hits

    def fetch(self, names: list[str], kind: str = "table") -> list[Hit]:
        """按名字精确取回若干条（不走向量检索）。

        为什么需要这个方法：**补桥进来的表可能根本没被召回**，
        它不在 ``search`` 的结果里，也就拿不到它的文档文本。
        但提示词需要的正是那段文本（表结构 + 字段），所以得单独捞一次。

        注意这里返回的 ``score`` 一律是 0——它不代表"不相关"，
        而是"这条不是靠相似度进来的"。用分数排序的代码要小心别把它挤掉。
        """
        if not names:
            return []
        points, _ = self._client.scroll(
            collection_name=self._collection,
            scroll_filter=Filter(
                must=[
                    FieldCondition(key="kind", match=MatchValue(value=kind)),
                    FieldCondition(key="name", match=MatchAny(any=names)),
                ]
            ),
            limit=len(names),
            with_payload=True,
        )
        hits: list[Hit] = []
        for point in points:
            payload = dict(point.payload or {})
            hits.append(
                Hit(
                    kind=str(payload.get("kind", "")),
                    name=str(payload.get("name", "")),
                    text=str(payload.get("text", "")),
                    score=0.0,
                    source="graph",
                    payload=payload,
                )
            )
        # 按传入顺序排好：scroll 不保证返回顺序，而这里的顺序会被原样带进提示词
        order = {name: i for i, name in enumerate(names)}
        hits.sort(key=lambda h: order.get(h.name, len(order)))
        return hits

    def count(self) -> int:
        return int(self._client.count(self._collection, exact=True).count)


class FullTextStore:
    """Elasticsearch 封装，只用来索引和检索**字段的真实取值**。

    索引名独立成 ``ask_*`` 前缀：mall 自己的商品索引还在同一个 ES 里跑着
    （``ES_GOODS_INDEX``），绝不能碰。
    """

    def __init__(self, url: str, index: str = "ask_field_value") -> None:
        self._client = Elasticsearch(url)
        self._index = index

    @property
    def index(self) -> str:
        return self._index

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except Exception:  # noqa: BLE001 —— ping 失败就是"没起来"，不需要区分异常类型
            return False

    def recreate(self, use_ik: bool = True) -> None:
        """删掉重建索引。

        ``use_ik``：本机 ES 装过自编译的 IK 分词器，中文能真正按词切；
        换到没装插件的 ES 上会自动退化成 standard（按字切，效果差但不会建不起来）。
        """
        if self._client.indices.exists(index=self._index):
            self._client.indices.delete(index=self._index)

        analyzer = "ik_max_word" if use_ik else "standard"
        search_analyzer = "ik_smart" if use_ik else "standard"
        body = {
            "settings": {"number_of_shards": 1, "number_of_replicas": 0},
            "mappings": {
                "properties": {
                    # text 是要被检索的主字段：把"表.字段 的取值：xxx（中文标签）"整句丢进来，
                    # 这样用户问「广东省」能同时匹配到值和它的归属字段。
                    "text": {
                        "type": "text",
                        "analyzer": analyzer,
                        "search_analyzer": search_analyzer,
                    },
                    # value 用 keyword：精确过滤用（比如限定"只在 category.name 里找"）
                    "value": {"type": "keyword"},
                    "table": {"type": "keyword"},
                    "column": {"type": "keyword"},
                    "kind": {"type": "keyword"},
                }
            },
        }
        try:
            self._client.indices.create(index=self._index, body=body)
        except Exception as exc:  # noqa: BLE001
            # 多半是 analyzer 不存在（IK 没装）。降级重建，别让建库整个失败。
            logger.warning("用 %s 建索引失败（%s），降级为 standard", analyzer, exc)
            if not use_ik:
                raise
            self.recreate(use_ik=False)
            return
        logger.info("ES 索引已重建：%s（analyzer=%s）", self._index, analyzer)

    def bulk_index(self, docs: list[dict[str, Any]]) -> int:
        if not docs:
            return 0
        actions = [
            {"_index": self._index, "_id": doc["id"], "_source": doc}
            for doc in docs
        ]
        success, errors = helpers.bulk(self._client, actions, refresh=True, raise_on_error=False)
        if errors:
            logger.error("ES 写入有 %d 条失败，第一条：%s", len(errors), errors[0])
        return int(success)

    def search(self, query: str, top_k: int = 8) -> list[Hit]:
        """对字段取值做全文检索。"""
        if not query.strip():
            return []
        body = {
            "query": {
                "multi_match": {
                    "query": query,
                    "fields": ["text^3", "value^5"],  # 值本身权重更高
                    "type": "best_fields",
                }
            }
        }
        response = self._client.search(index=self._index, body=body, size=top_k)
        hits: list[Hit] = []
        for item in response["hits"]["hits"]:
            src = item["_source"]
            hits.append(
                Hit(
                    kind=str(src.get("kind", "value")),
                    name=str(src.get("value", "")),
                    text=str(src.get("text", "")),
                    score=float(item["_score"] or 0.0),
                    source="fulltext",
                    payload=dict(src),
                )
            )
        return hits

    def count(self) -> int:
        try:
            return int(self._client.count(index=self._index)["count"])
        except Exception:  # noqa: BLE001
            return 0
