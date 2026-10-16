"""建知识库：把元数据灌进 Qdrant（向量）和 Elasticsearch（全文）。

这是一个**离线批处理**，不是请求链路的一部分。跑一次几十秒，重建随时可以重来，
所以策略选了最省心的"全删重建"而不是增量合并——增量合并要处理"上游删了字段"
这类情况，复杂度和收益不成比例。

跑法：
    .venv/Scripts/python.exe scripts/build_knowledge_base.py
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from app.kb.extractor import (
    CORE_TABLES,
    connect,
    extract_field_values,
    extract_tables,
    load_snapshot,
    save_snapshot,
)
from app.kb.metrics import METRICS
from app.kb.models import FieldValue, MetricInfo, TableInfo
from app.stores import FullTextStore, VectorStore

logger = logging.getLogger(__name__)


@dataclass
class BuildReport:
    """建库结果。带这些数字是为了让"建好了没有"可验证，而不是靠感觉。"""

    tables: int = 0
    metrics: int = 0
    values: int = 0
    vectors: int = 0
    es_docs: int = 0
    embed_calls: int = 0
    elapsed_seconds: float = 0.0
    es_analyzer: str = "unknown"

    def summary(self) -> str:
        return (
            f"表 {self.tables} 张 / 指标 {self.metrics} 个 / 字段取值 {self.values} 条；"
            f"写入 Qdrant {self.vectors} 个向量、ES {self.es_docs} 篇文档；"
            f"耗时 {self.elapsed_seconds:.1f}s"
        )


def _table_payload(table: TableInfo) -> dict:
    return {
        "kind": "table",
        "name": table.name,
        "comment": table.comment,
        "columns": [c.name for c in table.columns],
        "text": table.to_text(),
    }


def _metric_payload(metric: MetricInfo) -> dict:
    return {
        "kind": "metric",
        "name": metric.key,
        "title": metric.name,
        "aliases": metric.aliases,
        "tables": metric.tables,
        "text": metric.to_text(),
    }


def _value_doc(value: FieldValue) -> dict:
    return {
        "id": f"{value.table}.{value.column}:{value.value}",
        "kind": "value",
        "table": value.table,
        "column": value.column,
        "value": value.value,
        "text": value.to_text(),
    }


def build_knowledge_base(
    settings,
    *,
    snapshot_path: Path | None = None,
    use_ik: bool = True,
    embedding=None,
) -> BuildReport:
    """建库主流程。``embedding`` 可注入，测试里换成不发网络的替身。"""
    start = time.perf_counter()
    report = BuildReport()

    # ---------- ① 拿表结构：优先用快照，没有就现抽 ----------
    tables: list[TableInfo] | None = None
    if snapshot_path and snapshot_path.exists():
        try:
            tables = load_snapshot(snapshot_path)
            logger.info("从快照读表结构：%s", snapshot_path)
        except Exception as exc:  # noqa: BLE001 —— 快照损坏就退回现抽，不该让建库失败
            logger.warning("读快照失败（%s），改为直接连库抽取", exc)

    conn = connect(settings)
    try:
        if tables is None:
            logger.info("从 information_schema 抽取表结构……")
            tables = extract_tables(conn, settings.mysql_database, CORE_TABLES)
            if snapshot_path:
                save_snapshot(tables, snapshot_path)
        report.tables = len(tables)

        logger.info("抽取字段取值……")
        values = extract_field_values(conn)
        report.values = len(values)
    finally:
        conn.close()

    # ---------- ② 向量化：表 + 指标 ----------
    # 为什么**不**给每个字段单独建向量：字段最终是跟着表一起喂给模型的，
    # 而 235 个字段级向量会让召回结果碎成"一堆字段名"，反而不好用。
    # 表级 + 指标级（27 条）足以定位，字段细节由表文档整体带出。
    if embedding is None:
        from app.embedding import SiliconFlowEmbedding

        embedding = SiliconFlowEmbedding(
            base_url=settings.embedding_base_url,
            api_key=settings.resolved_embedding_api_key,
            model=settings.embedding_model,
            dim=settings.embedding_dim,
            batch_size=settings.embedding_batch_size,
            timeout_seconds=settings.embedding_timeout_seconds,
        )

    # ``embed_text`` 和 ``display_text`` 是**两份不同的文本**：
    # 前者短、有区分度，用来算向量；后者全，存进 payload 给 LLM 看。
    # 这两者混用会让召回失效，原因见 TableInfo.to_embedding_text 的注释。
    docs: list[tuple[str, str, str, dict]] = []
    for table in tables:
        docs.append((
            f"table:{table.name}",
            table.to_embedding_text(),
            table.to_text(),
            _table_payload(table),
        ))
    for metric in METRICS:
        docs.append((
            f"metric:{metric.key}",
            metric.to_embedding_text(),
            metric.to_text(),
            _metric_payload(metric),
        ))
    report.metrics = len(METRICS)

    logger.info("向量化 %d 篇文档……", len(docs))
    vectors = embedding.embed([embed_text for _, embed_text, _, _ in docs])
    report.embed_calls = (len(docs) + settings.embedding_batch_size - 1) // settings.embedding_batch_size

    store = VectorStore(settings.qdrant_url, settings.qdrant_collection)
    store.recreate(settings.embedding_dim)
    report.vectors = store.upsert([
        (key, vector, {**payload, "text": display_text, "embed_text": embed_text})
        for (key, embed_text, display_text, payload), vector in zip(docs, vectors)
    ])

    # ---------- ③ 全文索引：字段取值 + 枚举字典 ----------
    fulltext = FullTextStore(settings.es_url)
    if not fulltext.ping():
        raise RuntimeError(
            f"连不上 Elasticsearch（{settings.es_url}）。"
            "先启动它再建库：D:/elasticsearch/es/elasticsearch-7.17.29/bin/elasticsearch.bat"
        )
    fulltext.recreate(use_ik=use_ik)
    report.es_docs = fulltext.bulk_index([_value_doc(v) for v in values])

    report.elapsed_seconds = time.perf_counter() - start
    logger.info("知识库构建完成：%s", report.summary())
    return report
