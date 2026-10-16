"""把召回结果拼成给 LLM 的上下文。

拼接顺序是有讲究的，**不是随便排**：

1. **口径基石**放最前 —— 订单状态码字典是所有指标的公共前提，模型每道题都要用；
2. **命中指标**紧随其后 —— 这是"该套哪个口径"的答案，最该被认真读；
3. **相关表结构**放后面 —— 信息量大但只是"字典"，按需查阅；
4. **字段取值**放最后 —— 用来消歧（用户说的"茶具"到底是不是一个类目名）。

另外每个表卡片里**只放字段名和注释**，不放索引、不放字符集。
那些是 DBA 关心的，不是问数关心的；塞进去只会稀释模型的注意力。
"""

from __future__ import annotations

from app.kb.metrics import PAID_SQL, UNREFUNDED_SQL, category_dimension_cte
from app.stores import Hit

# 无论召回什么都必须带上的一段。这就是"业务口径不能靠模型自由发挥"的落地方式。
FOUNDATION = f"""## 全局口径基石（所有查询都必须遵守）

订单状态 order_status 的完整含义：
- 101 订单生成未支付 / 102 下单未支付用户取消 / 103 下单未支付超期系统自动取消
- 201 支付完成商家未发货 / 202 已付款未发货用户申请退款 / 203 管理员退款操作确认退款成功
- 301 商家发货用户未确认 / 401 用户确认收货订单结束 / 402 超时系统自动确认收货订单结束

**成交订单**（以下统称"已支付订单"）：`order_status IN {PAID_SQL}`
**未退款订单**：`order_status IN {UNREFUNDED_SQL}`（排除了 202 申请退款中 与 203 已退款成功）

所有查询都要加 `del_flag = 0`（逻辑删除，1 表示已删除）。

### 按品类统计的标准写法（照抄，别自己另写）

类目分两级：商品基本挂在二级类目（`shop_category.level = 'L2'`），要归到一级类目。
**两个坑**：① 有个别商品直接挂一级类目，只 join 父类目会让它们凭空消失，必须用 COALESCE；
② 一笔订单可能有多条商品行，先 join 再 `SUM(订单金额)` 会把同一笔订单的金额重复累加，
所以**要先用 DISTINCT 把订单到类目的映射去重，再聚合**。

```sql
SELECT CATEGORY_NAME, SUM(...) AS metric
FROM shop_order o
JOIN (
    SELECT DISTINCT og.order_id AS order_id, COALESCE(pc.name, c.name) AS CATEGORY_NAME
    FROM shop_order_goods og
    JOIN shop_goods    g ON og.goods_id = g.id
    JOIN shop_category c ON g.category_id = c.id
    LEFT JOIN shop_category pc ON (c.level = 'L2' AND c.pid = pc.id)
    WHERE og.del_flag = 0
) cd ON o.id = cd.order_id
WHERE o.del_flag = 0 AND o.order_status IN {PAID_SQL}
GROUP BY CATEGORY_NAME
```

下面这段是同一逻辑的展开版（含订单商品的件数、单价等明细列），需要更细粒度时用：

```sql
{category_dimension_cte()}
```
"""


def _render_metrics(metrics: list[Hit]) -> str:
    if not metrics:
        return "## 命中指标\n（本轮没有命中已有指标定义，请基于下方的表结构自己组织 SQL，并在回答里说明你采用的口径）\n"
    lines = ["## 命中指标（口径已定死，直接按这个算，不要自己发明）", ""]
    for hit in metrics:
        lines.append(hit.text)
        lines.append("")
    return "\n".join(lines)


def _render_tables(tables: list[Hit]) -> str:
    if not tables:
        return "## 相关表结构\n（无）\n"
    lines = ["## 相关表结构", ""]
    for hit in tables:
        lines.append(hit.text)
        lines.append("")
    return "\n".join(lines)


def _render_values(values: list[Hit], limit: int = 25) -> str:
    if not values:
        return "## 相关的字段取值\n（无）\n"
    lines = [
        "## 相关的字段取值（用户提到的词如果出现在这里，**用等值匹配而不是 LIKE 模糊匹配**）",
        "",
    ]
    for hit in values[:limit]:
        lines.append(f"- {hit.text}")
    return "\n".join(lines) + "\n"


def build_context(recall_result) -> str:
    """组装完整上下文。``recall_result`` 是 RecallResult（避免循环导入，这里用鸭子类型）。"""
    sections = [
        FOUNDATION,
        _render_metrics(recall_result.metrics),
        _render_tables(recall_result.tables),
        _render_values(recall_result.values),
    ]
    return "\n".join(sections)
