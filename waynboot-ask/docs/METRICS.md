# 业务指标口径

> ⚠️ **本文档由 `scripts/gen_metrics_doc.py` 从 `app/kb/metrics.py` 自动生成，不要手工改。**
> 要改口径就改代码，然后重跑生成脚本。

## 为什么这份东西必须存在

同一句"上个月销售额"，不同算法能差出一倍：算不算退款？算不算取消单？
用 `order_price` 还是 `actual_price`？按 `create_time` 还是 `pay_time` 划时间？

**这些不是技术问题，是业务口径问题。** 让模型每次自由发挥的结果就是
"同一个人问两次，答案不一样"——报表一旦这样，就没人信了。

所以口径在代码里写死，进提示词时直接给模型，模型只负责"选对指标 + 套对维度"。

---

## 口径基石

下面两个状态集合是所有指标的公共前提，改动会牵动几乎每一条指标：

| 名称 | 取值 | 含义 |
|---|---|---|
| 成交订单 | `order_status IN (201, 202, 203, 301, 401, 402)` | **付过款**的订单（含后来退掉的） |
| 未退款订单 | `order_status IN (201, 202, 301, 401, 402)` | 付过款且**没有被退款成功** |

未支付状态（不参与任何金额统计）：`(101, 102, 103)` —— 101 未支付 / 102 用户取消 / 103 超时取消。

**按品类汇总**必须用这段写法（两个坑都在里面）：

```sql
-- ① 有个别商品直接挂一级类目，只 join 父类目会让它们凭空消失 → 必须 COALESCE
-- ② 一笔订单有多条商品行，先 join 再 SUM(订单金额) 会重复累加 → 必须先 DISTINCT 去重
SELECT COALESCE(pc.name, c.name) AS category_name, SUM(...)
FROM shop_order o
JOIN (
    SELECT DISTINCT og.order_id AS order_id, COALESCE(pc.name, c.name) AS category_name
    FROM shop_order_goods og
    JOIN shop_goods    g ON og.goods_id = g.id
    JOIN shop_category c ON g.category_id = c.id
    LEFT JOIN shop_category pc
             ON (c.level = 'L2' AND c.pid = pc.id)
    WHERE og.del_flag = 0
) cd ON o.id = cd.order_id
WHERE o.del_flag = 0 AND o.order_status IN (201, 202, 203, 301, 401, 402)
GROUP BY category_name
```

---

## 指标清单

| # | 指标 | 标识 | 涉及表 |
|---|---|---|---|
| 1 | 成交总额 | `gmv` | `shop_order` |
| 2 | 净销售额 | `net_sales` | `shop_order` |
| 3 | 订单量 | `order_count` | `shop_order` |
| 4 | 客单价 | `avg_order_value` | `shop_order` |
| 5 | 销量 | `sales_volume` | `shop_order_goods`、`shop_order` |
| 6 | 退款率 | `refund_rate` | `shop_order`、`shop_payment_refund_flow` |
| 7 | 复购率 | `repurchase_rate` | `shop_order`、`shop_member` |
| 8 | 优惠券核销率 | `coupon_redemption_rate` | `shop_member_coupon`、`shop_coupon` |
| 9 | 秒杀销售额占比 | `seckill_sales_share` | `shop_order_activity_relation`、`shop_order_goods`、`shop_seckill_activity`、`shop_seckill_sku` |
| 10 | 好评率 | `positive_comment_rate` | `shop_comment`、`shop_goods` |
| 11 | 平均履约时长 | `avg_fulfillment_hours` | `shop_order`、`shop_order_status_log` |

---

## 1. 成交总额（`gmv`）

**常见问法**：销售额、GMV、成交额、营收、卖了多少钱、总收入、成交金额

**口径**：已支付订单的实付金额合计。**不扣退款**——只要钱到过账就算成交，对应的订单状态是 (201, 202, 203, 301, 401, 402)（不含 101/102/103 未支付单）。金额取 actual_price（实付费用，已经减过优惠券），不是 order_price。

**标准算法**：

```sql
SELECT SUM(o.actual_price) AS gmv
FROM shop_order o
WHERE o.del_flag = 0 AND o.order_status IN (201, 202, 203, 301, 401, 402)
```

**涉及表**：`shop_order`

**常用维度**：按天/月（o.create_time 或 o.pay_time）；按支付方式（o.pay_type）

> **注意**：跨月统计要注意时间字段的选择：create_time 是**下单**时间，pay_time 是**付款**时间。算销售额建议统一用 create_time，并在报表里注明，否则 23:50 下单、次日 00:00 付款的单会让两个月的数字都失真。

---

## 2. 净销售额（`net_sales`）

**常见问法**：净收入、扣退款销售额、实际收入、退款后收入

**口径**：成交总额减去退款成功金额。逐单算 ``actual_price - refund_amount``，没有退款的订单 refund_amount 为 0，不影响结果。与成交总额的差额就是退款损失。

**标准算法**：

```sql
SELECT SUM(o.actual_price - COALESCE(o.refund_amount, 0)) AS net_sales
FROM shop_order o
WHERE o.del_flag = 0 AND o.order_status IN (201, 202, 203, 301, 401, 402)
```

**涉及表**：`shop_order`

**常用维度**：按天/月；按品类（用 COALESCE(pc.name, c.name) 归到一级类目）

> **注意**：问的是「净销售额」时不要直接拿成交总额回答，两者差额可能有百分之几。

---

## 3. 订单量（`order_count`）

**常见问法**：订单数、多少单、成交量、下单量、成交笔数

**口径**：已支付订单的笔数，状态口径同成交总额（(201, 202, 203, 301, 401, 402)）。**一个订单号算一单**，不是按商品件数。

**标准算法**：

```sql
SELECT COUNT(*) AS order_count
FROM shop_order o
WHERE o.del_flag = 0 AND o.order_status IN (201, 202, 203, 301, 401, 402)
```

**涉及表**：`shop_order`

**常用维度**：按天/月；按用户（o.user_id）

> **注意**：注意与「销量」区分：一笔订单可以买 3 件商品，订单量 +1，销量 +3。

---

## 4. 客单价（`avg_order_value`）

**常见问法**：AOV、平均订单金额、每单多少钱、平均消费

**口径**：成交总额 ÷ 订单量。**分母是订单数不是人数**——这是电商通行口径。

**标准算法**：

```sql
SELECT SUM(o.actual_price) / NULLIF(COUNT(*), 0) AS avg_order_value
FROM shop_order o
WHERE o.del_flag = 0 AND o.order_status IN (201, 202, 203, 301, 401, 402)
```

**涉及表**：`shop_order`

**常用维度**：按天/月；按品类；按用户等级

> **注意**：NULLIF(分母, 0) 用来防止空结果集时除零报错，写 SQL 时别漏。

---

## 5. 销量（`sales_volume`）

**常见问法**：卖出多少件、销售件数、商品销量、卖了多少个、件数

**口径**：已支付订单里的**商品件数合计**（``shop_order_goods.number`` 求和），不是订单数也不是金额。一个订单买 3 件同款，销量算 3。

**标准算法**：

```sql
SELECT SUM(og.number) AS sales_volume
FROM shop_order_goods og
JOIN shop_order o ON og.order_id = o.id
WHERE og.del_flag = 0 AND o.del_flag = 0 AND o.order_status IN (201, 202, 203, 301, 401, 402)
```

**涉及表**：`shop_order_goods`、`shop_order`

**常用维度**：按商品；按品类；按天/月

> **注意**：商品表 shop_goods 上有个 actual_sales 字段，那是商品自身维护的累计销量，与按订单口径现算的结果**可能对不上**（历史数据、退款回滚等原因）。做分析统一用订单口径现算，不要用 actual_sales。

---

## 6. 退款率（`refund_rate`）

**常见问法**：退货率、退款比例、多少退款、退款情况

**口径**：**金额口径**：退款成功金额 ÷ 成交总额。退款成功以 ``shop_order.refund_status = 2`` 为准（0 未退款 / 1 申请中 / 2 退款成功 / 3 退款失败），分子取 ``refund_amount``。

**标准算法**：

```sql
SELECT SUM(CASE WHEN o.refund_status = 2 THEN COALESCE(o.refund_amount, 0) ELSE 0 END)
       / NULLIF(SUM(o.actual_price), 0) AS refund_rate
FROM shop_order o
WHERE o.del_flag = 0 AND o.order_status IN (201, 202, 203, 301, 401, 402)
```

**涉及表**：`shop_order`、`shop_payment_refund_flow`

**常用维度**：按品类；按商品；按天/月；按退款原因（o.refund_content）

> **注意**：还有一种是**订单口径**：退款成功订单数 ÷ 成交订单数。两种口径结论可能不同（一单退 10 块钱 vs 一单退 5000 块钱，对金额口径和小订单口径的影响完全不一样）。被问到时先说清用的是哪种。

---

## 7. 复购率（`repurchase_rate`）

**常见问法**：回购率、二次购买率、老客复购、重复购买

**口径**：在统计周期内下过 **≥2 笔**成交订单的用户数 ÷ 下过 ≥1 笔成交订单的用户数。按用户聚合后判断，不是按订单。

**标准算法**：

```sql
SELECT SUM(CASE WHEN t.cnt >= 2 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS repurchase_rate
FROM (
    SELECT o.user_id, COUNT(*) AS cnt
    FROM shop_order o
    WHERE o.del_flag = 0 AND o.order_status IN (201, 202, 203, 301, 401, 402)
    GROUP BY o.user_id
) t
```

**涉及表**：`shop_order`、`shop_member`

**常用维度**：按天/月；按用户等级（shop_member.user_level）

> **注意**：统计周期必须写清楚：「上个月复购率」和「全站复购率」完全是两个数。

---

## 8. 优惠券核销率（`coupon_redemption_rate`）

**常见问法**：券使用率、券核销、优惠券用掉多少、券效果

**口径**：已使用的会员券数 ÷ 已领取的会员券总数。``shop_member_coupon.use_status``：0 未使用 / 1 已使用 / 2 已过期。

**标准算法**：

```sql
SELECT SUM(CASE WHEN mc.use_status = 1 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS redemption_rate
FROM shop_member_coupon mc
WHERE mc.del_flag = 0
```

**涉及表**：`shop_member_coupon`、`shop_coupon`

**常用维度**：按券（mc.coupon_id / mc.title）；按天/月

> **注意**：分母用「已领取」而不是券模板的「发放数量」（shop_coupon.num）——没被领走的券谈不上核销率。要衡量发放效果应该另算「领取率 = 已领 / 发放」。

---

## 9. 秒杀销售额占比（`seckill_sales_share`）

**常见问法**：秒杀占比、秒杀贡献、秒杀卖了多少、活动销售额占比

**口径**：来自秒杀活动的成交金额 ÷ 全部成交总额。秒杀订单通过 ``shop_order_activity_relation``（activity_type = 1）关联，金额取 ``activity_price × number``（活动成交单价 × 数量），**不要用 shop_order_goods.price**，那是商品原价。

**标准算法**：

```sql
SELECT SUM(CASE WHEN r.id IS NOT NULL THEN r.activity_price * r.number ELSE 0 END) AS seckill_amount,
       SUM(og.price * og.number) AS total_amount,
       SUM(CASE WHEN r.id IS NOT NULL THEN r.activity_price * r.number ELSE 0 END)
         / NULLIF(SUM(og.price * og.number), 0) AS seckill_share
FROM shop_order_goods og
JOIN shop_order o ON og.order_id = o.id
LEFT JOIN shop_order_activity_relation r
       ON r.order_goods_id = og.id AND r.activity_type = 1
WHERE og.del_flag = 0 AND o.del_flag = 0 AND o.order_status IN (201, 202, 203, 301, 401, 402)
```

**涉及表**：`shop_order_activity_relation`、`shop_order_goods`、`shop_seckill_activity`、`shop_seckill_sku`

**常用维度**：按活动（r.activity_id → shop_seckill_activity.name）；按天/月

> **注意**：分母这里用的是「订单商品原价合计」而不是订单实付金额，因为要逐行判断是不是秒杀单。两种分母会有几个百分点的差，被追问口径时要说清楚。

---

## 10. 好评率（`positive_comment_rate`）

**常见问法**：好评度、满意率、评分情况、口碑、评价怎么样

**口径**：评分 ≥ 4 星的商品评价数 ÷ 全部商品评价数。``shop_comment.star`` 是 1–5 分，``type = 0`` 表示商品评价（1 是专题评价，不算）。

**标准算法**：

```sql
SELECT SUM(CASE WHEN c.star >= 4 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS positive_rate,
       AVG(c.star) AS avg_star
FROM shop_comment c
WHERE c.del_flag = 0 AND c.type = 0
```

**涉及表**：`shop_comment`、`shop_goods`

**常用维度**：按商品（c.value_id = shop_goods.id）；按天/月

> **注意**：4 星及以上算好评是常见约定，不是硬标准；要改成 5 星口径就改这一处。

---

## 11. 平均履约时长（`avg_fulfillment_hours`）

**常见问法**：发货时长、履约时效、多久发货、平均发货时间

**口径**：从**付款**到**发货**的平均小时数，取 ``pay_time`` 与 ``ship_time`` 的差。两个时间都为空的订单不参与计算。

**标准算法**：

```sql
SELECT AVG(TIMESTAMPDIFF(HOUR, o.pay_time, o.ship_time)) AS avg_hours
FROM shop_order o
WHERE o.del_flag = 0
  AND o.order_status IN (201, 202, 203, 301, 401, 402)
  AND o.pay_time IS NOT NULL AND o.ship_time IS NOT NULL
```

**涉及表**：`shop_order`、`shop_order_status_log`

**常用维度**：按天/月；按品类；按仓库/地区

> **注意**：发货时间以订单表的 ship_time 为准。要看更细的流转（比如取消、退款各花了多久），用 shop_order_status_log（记录 source_status → target_status 的每次变更）。

---

## 这些口径是怎么定的

纯属本项目的**自有约定**，不是行业标准。真实公司里这份东西应该由业务方签字确认，
并且要能回答「为什么这么定」——本文件每个指标下面的「注意」就是在回答这个问题。
