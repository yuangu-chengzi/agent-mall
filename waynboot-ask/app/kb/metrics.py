"""业务指标口径定义。

## 为什么这块要手写，而不是让模型自己推

同一句"上个月销售额"，不同算法能差出一倍：

- 算 ``order_price`` 还是 ``actual_price``？（前者减了优惠券，后者是真实到账）
- 算不算已退款的订单？（203 "退款成功" 的单，钱其实已经退回去了）
- 算不算 202 "已付款、用户申请退款中" 的单？（钱还在，但可能马上要退）
- 按 ``create_time`` 还是 ``pay_time`` 划时间范围？（跨月下单支付会把两个月的数都搅乱）

这些**不是技术问题，是业务口径问题**，让模型每次自由发挥的结果就是
"同一个人问两次，答案不一样"——报表一旦这样，就没人信了。

所以：口径在这里写死成常数，进提示词时直接给模型，模型只负责"选对指标 + 套对维度"，
不负责发明算法。改口径就改这个文件，改完重建一次知识库即可。

**这一份是"我们自己的口径"，不是行业标准**——真实公司里这份东西应该由业务方签字确认。
"""

from __future__ import annotations

from app.kb.models import MetricInfo

# ---------------------------------------------------------------------------
# 口径基石：两个订单状态集合。下面所有指标都复用它们，避免各写各的。
# ---------------------------------------------------------------------------

# 订单状态的完整含义（来自 shop_order.order_status 的字段注释）：
#   101 订单生成，未支付          102 下单未支付用户取消     103 下单未支付超期系统自动取消
#   201 支付完成，商家未发货       202 已付款未发货，用户申请退款
#   203 管理员执行退款操作，确认退款成功
#   301 商家发货，用户未确认       401 用户确认收货，订单结束
#   402 未确认但快递已送达，超时系统自动确认收货
UNPAID_STATUSES = (101, 102, 103)
PAID_STATUSES = (201, 202, 203, 301, 401, 402)      # 付过款（含后来退掉的）
UNREFUNDED_STATUSES = (201, 202, 301, 401, 402)     # 付过款且**没有被退款成功**

# 拼进 SQL 用的字面量。写成常量是为了让"改口径"只改一处。
PAID_SQL = "(201, 202, 203, 301, 401, 402)"
UNREFUNDED_SQL = "(201, 202, 301, 401, 402)"

# 类目汇总片段。**这一段是两个数据坑的补丁，别删**：
#   ① 商品 99% 挂在二级类目（L2），但有极少数直接挂一级（L1），
#      只 join 父类目会让这部分商品在所有"按品类"的报表里凭空消失；
#   ② MySQL 8 默认开 only_full_group_by，GROUP BY 里必须出现 SELECT 的表达式本身，
#      不能只写原字段名（会报 1055）。
CATEGORY_L1_JOIN = """LEFT JOIN shop_category pc
         ON (c.level = 'L2' AND c.pid = pc.id)"""
CATEGORY_L1_KEY = "COALESCE(pc.id, c.id)"
CATEGORY_L1_NAME = "COALESCE(pc.name, c.name)"


def category_dimension_cte() -> str:
    """把"订单商品 → 一级类目"这段常被复用的逻辑抽成一段固定 SQL。

    每个明细行先算好一级类目，外层再聚合。这样写有两个好处：
    一是口径只有一处；二是避免了"多表 join 后再聚合"导致的重复计数
    （一笔订单有几个商品行，join 后直接 SUM(actual_price) 会把订单金额算好几遍）。
    """
    return f"""
SELECT og.id            AS order_goods_id,
       og.order_id      AS order_id,
       og.goods_id      AS goods_id,
       og.number        AS number,
       og.price         AS price,
       {CATEGORY_L1_KEY}  AS category_id,
       {CATEGORY_L1_NAME} AS category_name
FROM shop_order_goods og
JOIN shop_order    o  ON og.order_id = o.id
JOIN shop_goods    g  ON og.goods_id = g.id
JOIN shop_category c  ON g.category_id = c.id
{CATEGORY_L1_JOIN}
WHERE og.del_flag = 0 AND o.del_flag = 0
  AND o.order_status IN {PAID_SQL}
""".strip()


METRICS: tuple[MetricInfo, ...] = (
    MetricInfo(
        key="gmv",
        name="成交总额",
        aliases=["销售额", "GMV", "成交额", "营收", "卖了多少钱", "总收入", "成交金额"],
        definition=(
            "已支付订单的实付金额合计。**不扣退款**——只要钱到过账就算成交，"
            f"对应的订单状态是 {PAID_STATUSES}（不含 101/102/103 未支付单）。"
            "金额取 actual_price（实付费用，已经减过优惠券），不是 order_price。"
        ),
        formula=(
            "SELECT SUM(o.actual_price) AS gmv\n"
            "FROM shop_order o\n"
            f"WHERE o.del_flag = 0 AND o.order_status IN {PAID_SQL}"
        ),
        tables=["shop_order"],
        dimension_hints=["按天/月（o.create_time 或 o.pay_time）", "按支付方式（o.pay_type）"],
        notes=(
            "跨月统计要注意时间字段的选择：create_time 是**下单**时间，pay_time 是**付款**时间。"
            "算销售额建议统一用 create_time，并在报表里注明，否则 23:50 下单、次日 00:00 付款的单"
            "会让两个月的数字都失真。"
        ),
    ),
    MetricInfo(
        key="net_sales",
        name="净销售额",
        aliases=["净收入", "扣退款销售额", "实际收入", "退款后收入"],
        definition=(
            "成交总额减去退款成功金额。逐单算 ``actual_price - refund_amount``，"
            "没有退款的订单 refund_amount 为 0，不影响结果。"
            "与成交总额的差额就是退款损失。"
        ),
        formula=(
            "SELECT SUM(o.actual_price - COALESCE(o.refund_amount, 0)) AS net_sales\n"
            "FROM shop_order o\n"
            f"WHERE o.del_flag = 0 AND o.order_status IN {PAID_SQL}"
        ),
        tables=["shop_order"],
        dimension_hints=["按天/月", "按品类（用 COALESCE(pc.name, c.name) 归到一级类目）"],
        notes="问的是「净销售额」时不要直接拿成交总额回答，两者差额可能有百分之几。",
    ),
    MetricInfo(
        key="order_count",
        name="订单量",
        aliases=["订单数", "多少单", "成交量", "下单量", "成交笔数"],
        definition=(
            f"已支付订单的笔数，状态口径同成交总额（{PAID_STATUSES}）。"
            "**一个订单号算一单**，不是按商品件数。"
        ),
        formula=(
            "SELECT COUNT(*) AS order_count\n"
            "FROM shop_order o\n"
            f"WHERE o.del_flag = 0 AND o.order_status IN {PAID_SQL}"
        ),
        tables=["shop_order"],
        dimension_hints=["按天/月", "按用户（o.user_id）"],
        notes="注意与「销量」区分：一笔订单可以买 3 件商品，订单量 +1，销量 +3。",
    ),
    MetricInfo(
        key="avg_order_value",
        name="客单价",
        aliases=["AOV", "平均订单金额", "每单多少钱", "平均消费"],
        definition="成交总额 ÷ 订单量。**分母是订单数不是人数**——这是电商通行口径。",
        formula=(
            "SELECT SUM(o.actual_price) / NULLIF(COUNT(*), 0) AS avg_order_value\n"
            "FROM shop_order o\n"
            f"WHERE o.del_flag = 0 AND o.order_status IN {PAID_SQL}"
        ),
        tables=["shop_order"],
        dimension_hints=["按天/月", "按品类", "按用户等级"],
        notes="NULLIF(分母, 0) 用来防止空结果集时除零报错，写 SQL 时别漏。",
    ),
    MetricInfo(
        key="sales_volume",
        name="销量",
        aliases=["卖出多少件", "销售件数", "商品销量", "卖了多少个", "件数"],
        definition=(
            "已支付订单里的**商品件数合计**（``shop_order_goods.number`` 求和），"
            "不是订单数也不是金额。一个订单买 3 件同款，销量算 3。"
        ),
        formula=(
            "SELECT SUM(og.number) AS sales_volume\n"
            "FROM shop_order_goods og\n"
            "JOIN shop_order o ON og.order_id = o.id\n"
            f"WHERE og.del_flag = 0 AND o.del_flag = 0 AND o.order_status IN {PAID_SQL}"
        ),
        tables=["shop_order_goods", "shop_order"],
        dimension_hints=["按商品", "按品类", "按天/月"],
        notes=(
            "商品表 shop_goods 上有个 actual_sales 字段，那是商品自身维护的累计销量，"
            "与按订单口径现算的结果**可能对不上**（历史数据、退款回滚等原因）。"
            "做分析统一用订单口径现算，不要用 actual_sales。"
        ),
    ),
    MetricInfo(
        key="refund_rate",
        name="退款率",
        aliases=["退货率", "退款比例", "多少退款", "退款情况"],
        definition=(
            "**金额口径**：退款成功金额 ÷ 成交总额。退款成功以 ``shop_order.refund_status = 2`` 为准"
            "（0 未退款 / 1 申请中 / 2 退款成功 / 3 退款失败），分子取 ``refund_amount``。"
        ),
        formula=(
            "SELECT SUM(CASE WHEN o.refund_status = 2 THEN COALESCE(o.refund_amount, 0) ELSE 0 END)\n"
            "       / NULLIF(SUM(o.actual_price), 0) AS refund_rate\n"
            "FROM shop_order o\n"
            f"WHERE o.del_flag = 0 AND o.order_status IN {PAID_SQL}"
        ),
        tables=["shop_order", "shop_payment_refund_flow"],
        dimension_hints=["按品类", "按商品", "按天/月", "按退款原因（o.refund_content）"],
        notes=(
            "还有一种是**订单口径**：退款成功订单数 ÷ 成交订单数。两种口径结论可能不同"
            "（一单退 10 块钱 vs 一单退 5000 块钱，对金额口径和小订单口径的影响完全不一样）。"
            "被问到时先说清用的是哪种。"
        ),
    ),
    MetricInfo(
        key="repurchase_rate",
        name="复购率",
        aliases=["回购率", "二次购买率", "老客复购", "重复购买"],
        definition=(
            "在统计周期内下过 **≥2 笔**成交订单的用户数 ÷ 下过 ≥1 笔成交订单的用户数。"
            "按用户聚合后判断，不是按订单。"
        ),
        formula=(
            "SELECT SUM(CASE WHEN t.cnt >= 2 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS repurchase_rate\n"
            "FROM (\n"
            "    SELECT o.user_id, COUNT(*) AS cnt\n"
            "    FROM shop_order o\n"
            f"    WHERE o.del_flag = 0 AND o.order_status IN {PAID_SQL}\n"
            "    GROUP BY o.user_id\n"
            ") t"
        ),
        tables=["shop_order", "shop_member"],
        dimension_hints=["按天/月", "按用户等级（shop_member.user_level）"],
        notes="统计周期必须写清楚：「上个月复购率」和「全站复购率」完全是两个数。",
    ),
    MetricInfo(
        key="coupon_redemption_rate",
        name="优惠券核销率",
        aliases=["券使用率", "券核销", "优惠券用掉多少", "券效果"],
        definition=(
            "已使用的会员券数 ÷ 已领取的会员券总数。"
            "``shop_member_coupon.use_status``：0 未使用 / 1 已使用 / 2 已过期。"
        ),
        formula=(
            "SELECT SUM(CASE WHEN mc.use_status = 1 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS redemption_rate\n"
            "FROM shop_member_coupon mc\n"
            "WHERE mc.del_flag = 0"
        ),
        tables=["shop_member_coupon", "shop_coupon"],
        dimension_hints=["按券（mc.coupon_id / mc.title）", "按天/月"],
        notes=(
            "分母用「已领取」而不是券模板的「发放数量」（shop_coupon.num）——"
            "没被领走的券谈不上核销率。要衡量发放效果应该另算「领取率 = 已领 / 发放」。"
        ),
    ),
    MetricInfo(
        key="seckill_sales_share",
        name="秒杀销售额占比",
        aliases=["秒杀占比", "秒杀贡献", "秒杀卖了多少", "活动销售额占比"],
        definition=(
            "来自秒杀活动的成交金额 ÷ 全部成交总额。"
            "秒杀订单通过 ``shop_order_activity_relation``（activity_type = 1）关联，"
            "金额取 ``activity_price × number``（活动成交单价 × 数量），"
            "**不要用 shop_order_goods.price**，那是商品原价。"
        ),
        formula=(
            "SELECT SUM(CASE WHEN r.id IS NOT NULL THEN r.activity_price * r.number ELSE 0 END) AS seckill_amount,\n"
            "       SUM(og.price * og.number) AS total_amount,\n"
            "       SUM(CASE WHEN r.id IS NOT NULL THEN r.activity_price * r.number ELSE 0 END)\n"
            "         / NULLIF(SUM(og.price * og.number), 0) AS seckill_share\n"
            "FROM shop_order_goods og\n"
            "JOIN shop_order o ON og.order_id = o.id\n"
            "LEFT JOIN shop_order_activity_relation r\n"
            "       ON r.order_goods_id = og.id AND r.activity_type = 1\n"
            f"WHERE og.del_flag = 0 AND o.del_flag = 0 AND o.order_status IN {PAID_SQL}"
        ),
        tables=["shop_order_activity_relation", "shop_order_goods", "shop_seckill_activity", "shop_seckill_sku"],
        dimension_hints=["按活动（r.activity_id → shop_seckill_activity.name）", "按天/月"],
        notes=(
            "分母这里用的是「订单商品原价合计」而不是订单实付金额，因为要逐行判断是不是秒杀单。"
            "两种分母会有几个百分点的差，被追问口径时要说清楚。"
        ),
    ),
    MetricInfo(
        key="positive_comment_rate",
        name="好评率",
        aliases=["好评度", "满意率", "评分情况", "口碑", "评价怎么样"],
        definition=(
            "评分 ≥ 4 星的商品评价数 ÷ 全部商品评价数。"
            "``shop_comment.star`` 是 1–5 分，``type = 0`` 表示商品评价（1 是专题评价，不算）。"
        ),
        formula=(
            "SELECT SUM(CASE WHEN c.star >= 4 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS positive_rate,\n"
            "       AVG(c.star) AS avg_star\n"
            "FROM shop_comment c\n"
            "WHERE c.del_flag = 0 AND c.type = 0"
        ),
        tables=["shop_comment", "shop_goods"],
        dimension_hints=["按商品（c.value_id = shop_goods.id）", "按天/月"],
        notes="4 星及以上算好评是常见约定，不是硬标准；要改成 5 星口径就改这一处。",
    ),
    MetricInfo(
        key="avg_fulfillment_hours",
        name="平均履约时长",
        aliases=["发货时长", "履约时效", "多久发货", "平均发货时间"],
        definition=(
            "从**付款**到**发货**的平均小时数，取 ``pay_time`` 与 ``ship_time`` 的差。"
            "两个时间都为空的订单不参与计算。"
        ),
        formula=(
            "SELECT AVG(TIMESTAMPDIFF(HOUR, o.pay_time, o.ship_time)) AS avg_hours\n"
            "FROM shop_order o\n"
            "WHERE o.del_flag = 0\n"
            f"  AND o.order_status IN {PAID_SQL}\n"
            "  AND o.pay_time IS NOT NULL AND o.ship_time IS NOT NULL"
        ),
        tables=["shop_order", "shop_order_status_log"],
        dimension_hints=["按天/月", "按品类", "按仓库/地区"],
        notes=(
            "发货时间以订单表的 ship_time 为准。要看更细的流转（比如取消、退款各花了多久），"
            "用 shop_order_status_log（记录 source_status → target_status 的每次变更）。"
        ),
    ),
)


def metrics_by_key() -> dict[str, MetricInfo]:
    return {m.key: m for m in METRICS}
