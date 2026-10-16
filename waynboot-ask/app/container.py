"""依赖装配（进程级单例）。

集中在一个模块里建，而不是散在各个 ``get_xxx()`` 里，理由是**启动时就能发现配错**：
Embedding key 没配、DeepSeek key 没配，应该在进程起来的那一刻就报出来，
而不是等用户问了第一个问题才 500。

测试里要换替身，直接调 ``set_container(Container(...))``。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.db import ReadOnlyDB
from app.embedding import SiliconFlowEmbedding
from app.kb.extractor import CORE_TABLES
from app.stores import FullTextStore, VectorStore

logger = logging.getLogger(__name__)


@dataclass
class Container:
    """问数服务跑起来需要的全部外部依赖。"""

    settings: Any
    db: ReadOnlyDB
    embedding: Any
    vectors: VectorStore
    fulltext: FullTextStore
    llm: Any
    graph: Any
    join_graph: Any = None

    def health(self) -> dict[str, Any]:
        """逐项探活。**每一项都单独 try**——一个挂了不该让整个健康检查报"未知错误"。"""
        status: dict[str, Any] = {}

        status["mysql"] = "ok" if self.db.ping() else "fail: 连不上"

        try:
            status["qdrant"] = f"ok（{self.vectors.count()} 个向量）"
        except Exception as exc:  # noqa: BLE001
            status["qdrant"] = f"fail: {type(exc).__name__}"

        try:
            status["elasticsearch"] = (
                f"ok（{self.fulltext.count()} 篇文档）" if self.fulltext.ping() else "fail: ping 不通"
            )
        except Exception as exc:  # noqa: BLE001
            status["elasticsearch"] = f"fail: {type(exc).__name__}"

        status["embedding"] = "configured" if self.settings.embedding_configured else "missing key"
        status["llm"] = "configured" if self.settings.llm_configured else "missing key"
        return status


def build_llm(settings):
    """建 LLM 客户端。DeepSeek 走 OpenAI 兼容协议，所以直接用 langchain-openai。"""
    from langchain_openai import ChatOpenAI

    if not settings.llm_configured:
        logger.warning("没有配置 LLM Key（ASK_LLM_API_KEY 或 DEEPSEEK_API_KEY），问数会不可用")
        return None

    return ChatOpenAI(
        model=settings.llm_model,
        base_url=settings.llm_base_url,
        api_key=settings.resolved_llm_api_key,
        temperature=settings.llm_temperature,  # 写 SQL 要确定性，温度固定为 0
        timeout=settings.llm_timeout_seconds,
        max_retries=1,
    )


def build_join_graph(settings):
    """建 join 图（表之间靠哪些字段关联）。

    优先读表结构快照（`data/schema_snapshot.json`，建库时落的），读不到就连库现抽。
    图本身是**离线产物**，进程启动时建一次就固定了——库结构不变它就不会变。

    设计上宁可"读不到就降级成不做补桥"，也不要让服务起不来：
    补桥是锦上添花的一步，缺了它召回率会掉几个点，但不该让整个问数不可用。
    """
    from app.kb.extractor import CORE_TABLES, connect, extract_tables, load_snapshot
    from app.kb.joins import load_join_graph

    snapshot = Path(__file__).resolve().parent.parent / "data" / "schema_snapshot.json"
    tables = None
    if snapshot.exists():
        try:
            tables = load_snapshot(snapshot)
            logger.info("join 图：从快照读表结构 %s", snapshot)
        except Exception as exc:  # noqa: BLE001 —— 快照坏了不该让服务起不来
            logger.warning("读表结构快照失败（%s），改为连库现抽", exc)

    if tables is None:
        try:
            conn = connect(settings)
            try:
                tables = extract_tables(conn, settings.mysql_database, CORE_TABLES)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("连库抽表结构也失败了（%s），本次不做 join 补桥", exc)
            return None

    graph = load_join_graph(tables)
    logger.info("join 图已建立：%d 张表 / %d 条关联", len(graph.tables), len(graph.edges))
    return graph


def build_container() -> Container:
    settings = get_settings()

    db = ReadOnlyDB(
        host=settings.mysql_host,
        port=settings.mysql_port,
        user=settings.mysql_user,
        password=settings.resolved_mysql_password,
        database=settings.mysql_database,
        # 白名单来自 CORE_TABLES：模型只能碰这 16 张，
        # 想查 sys_user / tool_qiniu_config 这些表会被守卫直接拒掉
        allowed_tables=set(CORE_TABLES),
        default_limit=settings.query_default_limit,
        timeout_seconds=settings.query_timeout_seconds,
    )

    embedding = SiliconFlowEmbedding(
        base_url=settings.embedding_base_url,
        api_key=settings.resolved_embedding_api_key,
        model=settings.embedding_model,
        dim=settings.embedding_dim,
        batch_size=settings.embedding_batch_size,
        timeout_seconds=settings.embedding_timeout_seconds,
    )

    vectors = VectorStore(settings.qdrant_url, settings.qdrant_collection)
    fulltext = FullTextStore(settings.es_url)
    llm = build_llm(settings)

    join_graph = build_join_graph(settings)

    graph = None
    if llm is not None:
        from app.nl2sql.graph import build_graph

        graph = build_graph(
            llm=llm, embedding=embedding, vectors=vectors, fulltext=fulltext, db=db,
            join_graph=join_graph,
        )

    return Container(
        settings=settings,
        db=db,
        embedding=embedding,
        vectors=vectors,
        fulltext=fulltext,
        llm=llm,
        graph=graph,
        join_graph=join_graph,
    )


_container: Container | None = None


def get_container() -> Container:
    global _container
    if _container is None:
        _container = build_container()
    return _container


def set_container(container: Container | None) -> None:
    """测试用：注入替身或重置。"""
    global _container
    _container = container
