"""多路召回：把用户的一句话变成"该看哪些表、套哪个指标、有哪些取值"。

## 三路各管什么

| 路线 | 找什么 | 引擎 | 为什么不能省 |
|---|---|---|---|
| 向量-表 | 该查哪几张表 | Qdrant | 「退款情况」和"退款流水表"字面不重合，只能靠语义 |
| 向量-指标 | 该套哪个口径 | Qdrant | 「上个月卖了多少钱」要命中"成交总额"这个口径 |
| 全文-取值 | 用户提到的具体值属于哪 | Elasticsearch | 「茶具」是 `shop_category.name` 的一个值，向量找不准 |

## 一条容易被忽略但很重要的规则

**指标命中时，它依赖的表必须一起进上下文。**

否则会出现这种荒唐情况：模型拿到了"退款率 = 退款成功金额 ÷ 成交总额"的口径，
却不知道 `shop_order` 里有 `refund_status` 和 `refund_amount` 这两个字段，
于是开始编字段名。口径和数据字典要**成对出现**才有用。

> Phase 2 练习（这几处刻意留得比较朴素，值得自己动手改）：
> 1. 合并策略现在是"按分数排序 + 去重"，可以换成 RRF（Reciprocal Rank Fusion）；
> 2. 没有查询改写（query rewriting）——「卖得最好的」其实该改写成「按销量降序」；
> 3. 没有重排（rerank）——可以用 bge-reranker 对 top-20 重排取 top-5。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.kb.joins import JoinGraph
from app.retrieval import context as context_mod
from app.stores import FullTextStore, Hit, VectorStore


@dataclass
class RecallResult:
    """一次召回的全部产物。``context`` 是最终要拼进提示词的那段文本。"""

    question: str
    tables: list[Hit] = field(default_factory=list)
    metrics: list[Hit] = field(default_factory=list)
    values: list[Hit] = field(default_factory=list)
    context: str = ""
    notes: list[str] = field(default_factory=list)

    def table_names(self) -> list[str]:
        return [h.name for h in self.tables]

    def metric_keys(self) -> list[str]:
        return [h.name for h in self.metrics]

    def summary(self) -> str:
        return (
            f"表 [{', '.join(self.table_names()) or '无'}] "
            f"指标 [{', '.join(self.metric_keys()) or '无'}] "
            f"取值 {len(self.values)} 条"
        )


def _dedupe(hits: list[Hit], limit: int) -> list[Hit]:
    """同名的只留分最高的那条，再按分数降序截断。

    为什么去重：向量和全文两路会召回同一个东西（比如"秒杀活动表"），
    重复喂给模型只会白占 token，还会让模型以为它更重要。
    """
    best: dict[str, Hit] = {}
    for hit in hits:
        current = best.get(hit.name)
        if current is None or hit.score > current.score:
            best[hit.name] = hit
    return sorted(best.values(), key=lambda h: h.score, reverse=True)[:limit]


def recall(
    question: str,
    *,
    embedding,
    vectors: VectorStore,
    fulltext: FullTextStore,
    table_top_k: int = 5,
    metric_top_k: int = 3,
    value_top_k: int = 8,
    always_tables: tuple[str, ...] = (),
    join_graph: JoinGraph | None = None,
    max_bridge_tables: int = 1,
) -> RecallResult:
    """跑三路召回并组装上下文。

    ``join_graph`` 为 None 时跳过补桥那一步（测试里常常不需要它）。
    ``max_bridge_tables`` 是"一座桥最多经过几张中间表"，
    默认 1（2 跳以内的连接才补）——中间表每多一张，提示词就多一大段表结构。
    """
    result = RecallResult(question=question)

    query_vector = embedding.embed_one(question)

    # ---- 第 1 路：向量找表 ----
    # 一次多取一些：后面"按名字补表"要在这批结果里找，重复查库纯属浪费
    all_table_hits = _dedupe(vectors.search(query_vector, top_k=64, kinds=("table",)), 64)
    result.tables = all_table_hits[:table_top_k]

    # ---- 第 2 路：向量找指标 ----
    metric_hits = vectors.search(query_vector, top_k=metric_top_k * 2, kinds=("metric",))
    result.metrics = _dedupe(metric_hits, metric_top_k)

    # ---- 第 3 路：全文找取值 ----
    try:
        result.values = fulltext.search(question, top_k=value_top_k)
    except Exception as exc:  # noqa: BLE001 —— ES 挂了不该让整个问数不可用，降级成两路
        result.notes.append(f"全文召回不可用（{type(exc).__name__}），本次只用向量召回")
        result.values = []

    # ---- 合并规则①：指标依赖的表必须补进来 ----
    have = {h.name for h in result.tables}
    by_name = {h.name: h for h in all_table_hits}
    added: list[str] = []
    for metric_hit in result.metrics:
        for table_name in metric_hit.payload.get("tables", []):
            if table_name in have or table_name not in by_name:
                continue
            result.tables.append(by_name[table_name])
            have.add(table_name)
            added.append(table_name)
    if added:
        result.notes.append("因指标依赖补充了表：" + "、".join(added))

    # ---- 合并规则②：调用方指定的表无条件带上 ----
    # （用于"就查这几张表"的固定场景，比如评测集）
    for table_name in always_tables:
        if table_name in have or table_name not in by_name:
            continue
        result.tables.append(by_name[table_name])
        have.add(table_name)

    # ---- 合并规则③：补桥，把已召回的表按 join 图连通 ----
    #
    # 前三步都是"按相似度选表"，但多表查询里还有一类关系是**语义无关、结构相关**的：
    #   问"退款率最高的品类" → 召回 订单 ✓ 订单商品 ✓ 类目 ✓，缺了中间的「商品」
    # `shop_goods` 和"退款率""品类"半点不像，向量再强也召不回来，
    # 它的作用是当桥：订单商品 --goods_id--> 商品 --category_id--> 类目。
    #
    # 所以这一步**不看相似度，只看图**。
    if join_graph is not None and max_bridge_tables > 0:
        recalled = [h.name for h in result.tables]
        bridges = [b for b in join_graph.bridges_for(recalled, max_bridge_tables) if b not in have]
        if bridges:
            # 注意：`vectors.fetch` 返回的 Hit 分数是 0（它不是靠相似度进来的）。
            # 这里**故意放在 `[:table_top_k]` 截断之后**追加，所以不受 top_k 限制、
            # 也不会被"按分数排序"挤掉——这两件事的先后顺序不能调。
            result.tables.extend(vectors.fetch(bridges, kind="table"))

            before = set(recalled)  # 补桥**之前**已有哪些表，用来解释这座桥连的是谁
            reasons = []
            for bridge in bridges:
                nbrs = sorted(n for n in join_graph.neighbors(bridge) if n in before)
                if len(nbrs) < 2:
                    continue
                a, b = nbrs[0], nbrs[1]
                edge_a = join_graph.edge_between(a, bridge)
                edge_b = join_graph.edge_between(bridge, b)
                if edge_a and edge_b:
                    reasons.append(
                        f"{a} 与 {b} 需经它相连"
                        f"（{edge_a.left_column} / {edge_b.left_column}）"
                    )
            detail = "；".join(reasons) if reasons else "补齐表间关联"
            result.notes.append(f"按 join 图补充桥接表：{'、'.join(bridges)} —— {detail}")

    result.context = context_mod.build_context(result)
    return result
