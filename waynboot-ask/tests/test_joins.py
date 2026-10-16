"""join 图推断的测试。

**用合成的小 schema**，不读真库快照：推理规则的正确性跟"本库长什么样"无关，
合成数据能把每条规则单独钉住，而且不依赖文件、跑得快。
最后有一个用真快照的冒烟测试，专门用来发现"库改了但规则没跟上"。

这里每个用例背后都对应一条实际踩过或差点踩到的坑，注释里写了原因。
"""

from __future__ import annotations

import pytest

from app.kb.joins import JoinGraph, infer_joins, load_join_graph
from app.kb.models import ColumnInfo, TableInfo


def col(name: str, comment: str = "", key: str = "") -> ColumnInfo:
    return ColumnInfo(name=name, type="int", comment=comment, key=key)


def table(name: str, comment: str, columns: list[ColumnInfo]) -> TableInfo:
    return TableInfo(name=name, comment=comment, columns=columns)


@pytest.fixture
def schema() -> list[TableInfo]:
    """一份刻意复刻本库"坑点"的小 schema。"""
    return [
        table("shop_order", "订单表", [
            col("id", "主键", "PRI"),
            col("user_id", "用户表的用户ID"),
            col("order_sn", "订单编号"),
            # 坑①：这一列名字里没有 _id，是**文本**不是外键。
            # 早期规则会把它推成 shop_order → shop_address 的假边。
            col("address", "收货具体地址"),
            # 坑②：这一列也不是外键（是"评论ID"但没按 _id 命名），
            # 不该被推成 shop_order → shop_comment。
            col("comments", "待评价订单商品数量"),
        ]),
        table("shop_order_goods", "订单商品表", [
            col("id", "主键", "PRI"),
            col("order_id", "订单表的订单ID"),
            # 坑③：goods_id 同时满足"精确 shop_goods"和"后缀 *_goods"
            # （shop_order_goods 也以 _goods 结尾）。取错就全盘皆错。
            col("goods_id", "商品表的商品ID"),
            col("product_id", "商品货品表的货品ID"),
        ]),
        table("shop_goods", "商品基本信息表", [
            col("id", "主键", "PRI"),
            col("category_id", "商品所属类目ID"),
        ]),
        table("shop_goods_product", "商品 SKU 表", [
            col("id", "主键", "PRI"),
            col("goods_id", "商品表的商品ID"),
        ]),
        table("shop_category", "类目表", [
            col("id", "主键", "PRI"),
            # 坑④：自关联（父类目）。补桥用不上，应当被丢掉而不是产生自环。
            col("pid", "父类目ID"),
        ]),
        table("shop_member", "用户表", [
            col("id", "主键", "PRI"),
            col("nickname", "用户昵称"),
        ]),
        table("shop_address", "收货地址表", [
            col("id", "主键", "PRI"),
            col("member_id", "用户表的用户ID"),
        ]),
        table("shop_comment", "评论表", [
            col("id", "主键", "PRI"),
            col("user_id", "用户表的用户ID"),
        ]),
    ]


def find(edges, left_table: str, left_column: str):
    return next((e for e in edges if e.left_table == left_table and e.left_column == left_column), None)


class TestInferenceRules:
    def test_exact_name_wins_over_suffix(self, schema):
        """坑③：``goods_id`` 必须指向 ``shop_goods``，不是 ``shop_order_goods``。

        两个表都以 ``_goods`` 结尾，只按后缀匹配会撞上先出现的那个。
        """
        edge = find(infer_joins(schema), "shop_order_goods", "goods_id")
        assert edge is not None
        assert edge.right_table == "shop_goods"

    def test_suffix_fallback_used_when_no_exact_match(self, schema):
        """没有 ``shop_product`` 这张表，得靠后缀兜到 ``shop_goods_product``。"""
        edge = find(infer_joins(schema), "shop_order_goods", "product_id")
        assert edge is not None
        assert edge.right_table == "shop_goods_product"

    def test_comment_rule_rescues_mismatched_names(self, schema):
        """坑⑤：``user_id`` 没有对应的 ``shop_user``，但注释写了"用户表的"，
        而 ``shop_member`` 的表注释正好是"用户表"。这一步是**名称规则救不回来**的部分。
        """
        edge = find(infer_joins(schema), "shop_order", "user_id")
        assert edge is not None
        assert edge.right_table == "shop_member"

    def test_non_id_column_never_becomes_an_edge(self, schema):
        """坑①：``address`` 是文本字段，不是外键。

        推断的**第一道闸**就是"列名必须以 _id/_pid 结尾"——少了这道闸，
        凡是有个同名表的列都会被当成外键，假边会淹没真边。
        """
        assert find(infer_joins(schema), "shop_order", "address") is None

    def test_plural_comments_column_not_an_edge(self, schema):
        """坑②：``comments`` 同理，不是 ``_id`` 结尾。"""
        assert find(infer_joins(schema), "shop_order", "comments") is None

    def test_self_reference_is_dropped(self, schema):
        """坑④：``shop_category.pid`` 指向自己，补桥场景用不到，丢掉。"""
        assert find(infer_joins(schema), "shop_category", "pid") is None

    def test_primary_key_never_scanned(self, schema):
        edges = infer_joins(schema)
        assert all(e.left_column != "id" for e in edges)


class TestShortestPath:
    def test_finds_the_bridge(self, schema):
        """核心用例：订单商品到类目**必须**经过商品表。

        `shop_order_goods` 和 `shop_category` 在语义上毫无关系，
        这条路只能靠图走出来。
        """
        g = load_join_graph(schema)
        assert g.shortest_path("shop_order_goods", "shop_category") == [
            "shop_order_goods", "shop_goods", "shop_category",
        ]

    def test_returns_none_for_same_table(self, schema):
        assert load_join_graph(schema).shortest_path("shop_goods", "shop_goods") is None

    def test_returns_none_for_unknown_table(self, schema):
        assert load_join_graph(schema).shortest_path("shop_goods", "nope") is None

    def test_direction_does_not_matter(self, schema):
        """图按无向处理：join 两个方向都能走。"""
        g = load_join_graph(schema)
        assert g.shortest_path("shop_category", "shop_order_goods") == [
            "shop_category", "shop_goods", "shop_order_goods",
        ]


class TestBridges:
    def test_finds_missing_bridge(self, schema):
        g = load_join_graph(schema)
        # 模拟召回：订单商品 + 类目都进来了，中间的"商品"没进来
        bridges = g.bridges_for(["shop_order_goods", "shop_category"])
        assert bridges == ["shop_goods"]

    def test_no_bridge_when_already_connected(self, schema):
        g = load_join_graph(schema)
        assert g.bridges_for(["shop_order_goods", "shop_goods"]) == []

    def test_does_not_return_tables_already_recalled(self, schema):
        """桥接表当然不该把已经在的结果再算一遍。"""
        g = load_join_graph(schema)
        assert "shop_goods" not in g.bridges_for(
            ["shop_order_goods", "shop_goods", "shop_category"]
        )

    def test_max_intermediate_zero_disables_bridging(self, schema):
        g = load_join_graph(schema)
        assert g.bridges_for(["shop_order_goods", "shop_category"], max_intermediate=0) == []

    def test_long_path_is_not_bridged_by_default(self, schema):
        """多跳缺口默认不补——中间表越多，提示词越臃肿、模型注意力越散。

        ``shop_address → shop_member → shop_order → shop_order_goods → shop_goods``
        要走 3 张中间表。
        """
        g = load_join_graph(schema)
        assert g.bridges_for(["shop_address", "shop_goods"], max_intermediate=1) == []

    def test_long_path_would_be_bridged_if_limit_raised(self, schema):
        """上一条测的必须是**上限在起作用**，而不是"压根没有路"。

        少了这条，"上限写死了"和"图建错了"这两种失败会长得一模一样。
        """
        g = load_join_graph(schema)
        bridges = g.bridges_for(["shop_address", "shop_goods"], max_intermediate=3)
        assert bridges == ["shop_member", "shop_order", "shop_order_goods"]

    def test_single_table_needs_no_bridge(self, schema):
        g = load_join_graph(schema)
        assert g.bridges_for(["shop_goods"]) == []


class TestRealSnapshot:
    """对着真快照跑一遍，专门抓"库结构改了但规则没跟上"。

    前面那些用例用的是合成 schema，规则改了它们会拦住；
    但**本库新增了字段**（比如某天有人加了个 `xxx_id`）这一层只能靠这条测试发现。
    """

    @pytest.fixture
    def real_graph(self):
        from pathlib import Path

        from app.kb.extractor import load_snapshot

        snapshot = Path(__file__).resolve().parent.parent / "data" / "schema_snapshot.json"
        if not snapshot.exists():
            pytest.skip("没有表结构快照，先跑 scripts/build_knowledge_base.py")
        return load_join_graph(load_snapshot(snapshot))

    def test_known_edges_present(self, real_graph):
        """几条关键边必须存在，否则品类维度就断了。"""
        for a, b in [
            ("shop_goods", "shop_category"),
            ("shop_order_goods", "shop_goods"),
            ("shop_order_goods", "shop_order"),
            ("shop_order", "shop_member"),
        ]:
            assert real_graph.edge_between(a, b) is not None, f"缺了 {a} - {b} 的关联"

    def test_no_false_edge_from_address_column(self, real_graph):
        """`shop_order.address` 是文本字段，绝不能推出到 shop_address 的边。"""
        assert real_graph.edge_between("shop_order", "shop_address") is None

    def test_bridge_found_for_category_chain(self, real_graph):
        """评测集里真实翻车的那条：订单商品 → 类目，桥是商品表。"""
        assert real_graph.bridges_for(["shop_order_goods", "shop_category"]) == ["shop_goods"]

    def test_graph_is_connected_enough(self, real_graph):
        """16 张表应该是一整个连通分量——如果裂成几块，
        说明有表没被任何规则连上，补桥在那几块之间就失效了。"""
        from collections import deque

        tables = sorted(real_graph.tables)
        seen = {tables[0]}
        queue = deque([tables[0]])
        while queue:
            node = queue.popleft()
            for nxt in real_graph.neighbors(node):
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        assert seen == set(tables), f"这些表没连上：{sorted(set(tables) - seen)}"
