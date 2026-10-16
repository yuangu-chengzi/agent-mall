"""召回评测集：哪些问题、必须召回哪些表和字段。

## 为什么要有这个文件

"我觉得召回变好了"不是结论。改召回策略（换索引文本、加一路召回、调 top_k）
几乎总能找到几个"看起来更顺"的例子，**但也会悄悄弄坏别的例子**——
而坏掉的那些你平时不会去问。

所以先有一把尺子：一组固定的问题 + 每个问题**必须**出现的表。
改完跑一遍，通过数涨了才算变好，跌了就得回头看改坏了什么。

## need_fields 是干什么的

当前是**表级召回**：一张表被召回，它的全部字段就都进提示词了。
所以现在这个字段填了也不影响通过与否——但它标出了**"这个字段很重要"**这个事实。

等你做完字段级召回，模型看到的将不再是"整张表"，而是"被召回的若干字段"。
到那时 need_fields 才开始真正生效：**某个表召回了、但关键字段没召回到，SQL 照样写错**。
这也是为什么字段级召回必须配一个把字段归并回表的节点——两件事是一体的。

## 维护约定

- `need_tables` 只写**答案正确性所必需**的表，不要写"可以顺便看看的"。
- 拿不准就问自己：不 join 这张表，能不能算出正确答案？不能，才写进来。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RecallCase:
    question: str
    need_tables: set[str]
    need_fields: set[str] = field(default_factory=set)
    why: str = ""


CASES: list[RecallCase] = [
    # ---------------- 简单：单表 ----------------
    RecallCase(
        question="上个月销售额是多少",
        need_tables={"shop_order"},
        need_fields={"shop_order.actual_price", "shop_order.order_status", "shop_order.create_time"},
        why="最简单的一类，单表聚合。用来确认改动没有把这条基线弄坏。",
    ),
    RecallCase(
        question="平均发货时间是多少",
        need_tables={"shop_order"},
        need_fields={"shop_order.pay_time", "shop_order.ship_time"},
        why="要 pay_time 和 ship_time 两个时间字段，且都要判空。",
    ),
    RecallCase(
        question="每个月有多少订单",
        need_tables={"shop_order"},
        need_fields={"shop_order.create_time", "shop_order.order_status"},
        why="时间分组。",
    ),
    RecallCase(
        question="一共有多少会员",
        need_tables={"shop_member"},
        why="纯计数，单表。考察「会员」这个词有没有正确指向 shop_member。",
    ),
    RecallCase(
        question="各支付方式的订单占比",
        need_tables={"shop_order"},
        need_fields={"shop_order.pay_type"},
        why="pay_type 只在 shop_order 上，容易和 shop_payment_flow.pay_channel 混。",
    ),
    RecallCase(
        question="优惠券核销率是多少",
        need_tables={"shop_member_coupon"},
        need_fields={"shop_member_coupon.use_status"},
        why="容易误召 shop_coupon（券模板），必须落到会员持券表。",
    ),

    # ---------------- 中等：2~3 表 ----------------
    RecallCase(
        question="哪个省的订单金额最高",
        need_tables={"shop_order", "shop_address"},
        need_fields={"shop_address.province", "shop_order.actual_price"},
        why=(
            "**特殊的 join 路径**：shop_order 上没有 address_id，"
            "只能靠 user_id → shop_address.member_id 关联，而且一个会员可能有多个地址。"
            "这条是用来验证「能不能把地区维度正确接上订单」的。"
        ),
    ),
    RecallCase(
        question="差评最多的商品是哪个",
        need_tables={"shop_comment", "shop_goods"},
        need_fields={"shop_comment.star", "shop_comment.type", "shop_comment.value_id"},
        why="shop_comment.value_id 是商品 id（type=0 时），这个隐式关联容易漏。",
    ),
    RecallCase(
        question="VIP用户的复购率",
        need_tables={"shop_member", "shop_order"},
        need_fields={"shop_member.user_level", "shop_order.user_id"},
        why="需要会员表的 user_level 做筛选，是典型的「指标 + 维度」跨表。",
    ),
    RecallCase(
        question="库存最紧张的商品有哪些",
        need_tables={"shop_goods_product", "shop_goods"},
        need_fields={"shop_goods_product.number", "shop_goods_product.locked_stock"},
        why="库存字段在 SKU 表不在商品表上。",
    ),

    # ---------------- 困难：4 张表以上 ----------------
    RecallCase(
        question="退款率最高的品类",
        need_tables={"shop_order", "shop_order_goods", "shop_goods", "shop_category"},
        need_fields={
            "shop_order.refund_status", "shop_order.refund_amount", "shop_order.actual_price",
            "shop_goods.category_id", "shop_category.pid", "shop_category.name",
        },
        why="四表链路：订单 → 订单商品 → 商品 → 类目。少任何一张都算不出品类维度。",
    ),
    RecallCase(
        question="退款金额最多的商品属于哪个品类",
        need_tables={"shop_order", "shop_order_goods", "shop_goods", "shop_category"},
        need_fields={"shop_order.refund_amount", "shop_order.refund_status", "shop_goods.category_id"},
        why="和上一条同构，但问法不同——用来验证不是碰巧命中的。",
    ),
    RecallCase(
        question="秒杀活动带来了多少销售额",
        need_tables={"shop_order_activity_relation", "shop_order_goods", "shop_order"},
        need_fields={
            "shop_order_activity_relation.activity_price",
            "shop_order_activity_relation.order_goods_id",
        },
        why=(
            "**最容易漏的一条**：订单表本身不记录活动 id，必须靠 shop_order_activity_relation "
            "才能把订单归因到活动。这张表名字长、语义偏，正是表级召回的软肋。"
        ),
    ),
    RecallCase(
        question="每个品类的销量和退款率分别是多少",
        need_tables={"shop_order", "shop_order_goods", "shop_goods", "shop_category"},
        need_fields={"shop_order_goods.number", "shop_goods.category_id"},
        why="一次要同时算销量和退款率两个指标，涉及的表全都要在。",
    ),
]


def total_needed_tables() -> int:
    return sum(len(c.need_tables) for c in CASES)
