"""从列名和注释自动推断表之间的关联（join 图）。

## 解决什么问题

召回是**按相似度**捞表的，而相似度只认"语义像不像"。但多表查询里有另一类关系：
**结构关系**——两张表在语义上八竿子打不着，却必须通过第三张表才能连起来。

最典型的例子（评测集里真实翻车的那条）：

```
问："退款率最高的品类"
召回：shop_order ✓  shop_order_goods ✓  shop_category ✓     —— 唯独缺了 shop_goods
```

`shop_goods`（商品表）和"退款率""品类"在语义上**就是不相关的**，
它的作用是**当桥**：`shop_order_goods.goods_id → shop_goods.id → shop_goods.category_id → shop_category.id`。
再强的向量模型也救不了，因为这不是检索问题。

## 关系从哪来

`wayn_shop` **一个外键约束都没有**（`information_schema.TABLE_CONSTRAINTS` 里外键数是 0），
这是用 ORM 的项目的常态——关系写在代码里，没落到库上。

但**注释把关系写出来了**：

| 字段 | 注释 |
|---|---|
| `shop_order_goods.goods_id` | 商品表的商品ID |
| `shop_order_goods.order_id` | 订单表的订单ID |
| `shop_goods.category_id` | 商品所属类目ID |

所以三路信号就够了：**列名后缀 → 表注释 → 最短后缀匹配**，逐级降级。
实测在本库能推出 23 条正确的边，零手工。
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from itertools import combinations

from app.kb.models import TableInfo

# 只认这两类列名。**这是整个推断的前提，不能省**——
# 不加的话 `shop_order.address`（注释是"收货具体地址"，是文本不是外键）
# 会推出 `shop_order → shop_address` 这条假边。
_ID_SUFFIX_RE = re.compile(r"_?(?:id|pid)$", re.IGNORECASE)
# 注释里的「XX表的」——中文注释里最常见的写法
_COMMENT_TABLE_RE = re.compile(r"([一-龥]{1,8})表的")


@dataclass(frozen=True)
class JoinEdge:
    """一条关联。``left_column`` 是左表上指向右表的那个列。"""

    left_table: str
    left_column: str
    right_table: str
    reason: str

    def describe(self) -> str:
        return f"{self.left_table}.{self.left_column} → {self.right_table}（{self.reason}）"


def _guess_target(
    table: str, column: str, comment: str, tables: dict[str, TableInfo]
) -> tuple[str, str] | None:
    """猜一个 ``xxx_id`` 列指向哪张表。返回 ``(目标表, 推断依据)`` 或 None。

    三级降级，**顺序不能换**：
    """
    if not _ID_SUFFIX_RE.search(column):
        return None
    base = _ID_SUFFIX_RE.sub("", column).lower()
    if not base:
        return None
    names = tables.keys()

    # ① 精确匹配 shop_<base>
    #    必须排第一位，因为后缀匹配会把 goods_id 同时命中 shop_goods 和 shop_order_goods。
    #    **这是第一版踩过的坑**：23 条边里有 4 条指向了 shop_order_goods。
    exact = f"shop_{base}"
    if exact in names:
        return exact, f"列名精确匹配 {exact}"

    # ② 注释里的「XX表的」——用来兜住命名对不上的情况
    #    例：shop_order.user_id 的注释是"用户表的用户ID"，而 user 并没有对应的 shop_user 表
    #    （会员表叫 shop_member，它的表注释正是"用户表"）
    m = _COMMENT_TABLE_RE.search(comment or "")
    if m:
        wanted = m.group(1) + "表"
        hits = [t for t in names if (tables[t].comment or "").strip() == wanted]
        if len(hits) == 1:
            return hits[0], f"注释「{wanted}」"

    # ③ 最短后缀匹配，兜底
    #    例：product_id → shop_goods_product（注释写的是"商品货品表"，与表注释对不上）
    suffix_hits = sorted((t for t in names if t.endswith("_" + base)), key=len)
    if suffix_hits:
        return suffix_hits[0], f"后缀 *_{base}"

    return None


def infer_joins(tables: list[TableInfo]) -> list[JoinEdge]:
    """扫一遍所有字段，推出全部关联。"""
    by_name = {t.name: t for t in tables}
    edges: list[JoinEdge] = []
    for table in tables:
        for col in table.columns:
            # id 是主键自己不参与；del_flag/version 之类不可能是外键
            if col.name.lower() in ("id", "del_flag", "version"):
                continue
            guess = _guess_target(table.name, col.name, col.comment, by_name)
            if guess is None:
                continue
            target, reason = guess
            if target == table.name:
                continue  # 自关联（比如 shop_category.pid）这里用不上，跳过
            edges.append(
                JoinEdge(
                    left_table=table.name,
                    left_column=col.name,
                    right_table=target,
                    reason=reason,
                )
            )
    return edges


class JoinGraph:
    """表之间的无向连通图。

    为什么按**无向**处理：join 是两个方向都能走的（`a JOIN b ON a.x = b.id` 和
    `b JOIN a ON b.id = a.x` 完全等价）。有向图会让"能不能连通"这个问题
    取决于你从哪头出发，对补桥没有意义。
    """

    def __init__(self, edges: list[JoinEdge]) -> None:
        self._edges = list(edges)
        self._adj: dict[str, dict[str, JoinEdge]] = {}
        for edge in edges:
            self._adj.setdefault(edge.left_table, {})[edge.right_table] = edge
            # 反向也连上，但边对象仍是原来那条，方便回头查"这两张表靠哪个字段关联"
            self._adj.setdefault(edge.right_table, {})[edge.left_table] = edge

    @property
    def edges(self) -> list[JoinEdge]:
        return list(self._edges)

    @property
    def tables(self) -> set[str]:
        return set(self._adj)

    def neighbors(self, table: str) -> set[str]:
        return set(self._adj.get(table, {}))

    def edge_between(self, a: str, b: str) -> JoinEdge | None:
        return self._adj.get(a, {}).get(b)

    def shortest_path(self, src: str, dst: str) -> list[str] | None:
        """BFS 找最短路。图只有十几张表，怎么算都够快。

        返回**包含首尾**的表名列表（`['a','x','b']`），
        找不到路或首尾同一张表时返回 None。
        """
        if src == dst or src not in self._adj or dst not in self._adj:
            return None
        # BFS（而不是 DFS）是刻意的：要找的是**最短**路径，
        # 因为中间表每多一张，提示词就多一大段、模型的注意力就更散一分。
        queue: deque[tuple[str, list[str]]] = deque([(src, [src])])
        seen = {src}
        while queue:
            node, path = queue.popleft()
            for nxt in self._adj.get(node, {}):
                if nxt in seen:
                    continue
                new_path = [*path, nxt]
                if nxt == dst:
                    return new_path
                seen.add(nxt)
                queue.append((nxt, new_path))
        return None

    def bridges_for(self, recalled: list[str], max_intermediate: int = 1) -> list[str]:
        """算出"想让这批表互相连通，还缺哪些中间表"。

        ``max_intermediate=1`` 表示只补 1 张中间表（2 跳以内的连接）。
        更长的路径不补——中间表每多一张，提示词就多一大段表结构，
        模型的注意力会被稀释，往往得不偿失。这是个**可以调的取舍**，不是定论。
        """
        present = {t for t in recalled if t}
        needed: set[str] = set()
        for a, b in combinations(sorted(present), 2):
            path = self.shortest_path(a, b)
            if path is None:
                continue
            intermediates = path[1:-1]
            if 0 < len(intermediates) <= max_intermediate:
                needed.update(intermediates)
        return sorted(needed - present)

    def describe(self) -> str:
        lines = [f"join 图：{len(self._adj)} 张表 / {len(self._edges)} 条关联"]
        lines.extend("  " + e.describe() for e in self._edges)
        return "\n".join(lines)


def load_join_graph(tables: list[TableInfo]) -> JoinGraph:
    return JoinGraph(infer_joins(tables))
