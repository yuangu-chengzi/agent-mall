"""从 ``app/kb/metrics.py`` 生成 ``docs/METRICS.md``。

**为什么用生成而不是手写**：口径文档一旦和代码不一致，就会出现
"文档说这么算、代码那么算"的情况，而这种不一致**没人会发现**——
直到某天报表数字对不上，两个人都坚称自己是对的。

生成就消除了这种可能：文档是代码的函数，改口径必须改代码，改完重跑一次。

    .venv/Scripts/python.exe scripts/gen_metrics_doc.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.kb.metrics import (  # noqa: E402
    CATEGORY_L1_JOIN,
    METRICS,
    PAID_SQL,
    UNPAID_STATUSES,
    UNREFUNDED_SQL,
)

OUT = Path(__file__).resolve().parent.parent / "docs" / "METRICS.md"

HEADER = f"""# 业务指标口径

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
| 成交订单 | `order_status IN {PAID_SQL}` | **付过款**的订单（含后来退掉的） |
| 未退款订单 | `order_status IN {UNREFUNDED_SQL}` | 付过款且**没有被退款成功** |

未支付状态（不参与任何金额统计）：`{UNPAID_STATUSES}` —— 101 未支付 / 102 用户取消 / 103 超时取消。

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
    {CATEGORY_L1_JOIN.replace(chr(10), chr(10) + "    ")}
    WHERE og.del_flag = 0
) cd ON o.id = cd.order_id
WHERE o.del_flag = 0 AND o.order_status IN {PAID_SQL}
GROUP BY category_name
```

---

## 指标清单

| # | 指标 | 标识 | 涉及表 |
|---|---|---|---|
"""


def main() -> int:
    parts = [HEADER]
    for i, metric in enumerate(METRICS, 1):
        tables = "、".join(f"`{t}`" for t in metric.tables)
        parts.append(f"| {i} | {metric.name} | `{metric.key}` | {tables} |\n")
    parts.append("\n---\n\n")

    for i, metric in enumerate(METRICS, 1):
        parts.append(f"## {i}. {metric.name}（`{metric.key}`）\n\n")
        if metric.aliases:
            parts.append("**常见问法**：" + "、".join(metric.aliases) + "\n\n")
        parts.append(f"**口径**：{metric.definition}\n\n")
        parts.append("**标准算法**：\n\n```sql\n" + metric.formula + "\n```\n\n")
        if metric.tables:
            parts.append("**涉及表**：" + "、".join(f"`{t}`" for t in metric.tables) + "\n\n")
        if metric.dimension_hints:
            parts.append("**常用维度**：" + "；".join(metric.dimension_hints) + "\n\n")
        if metric.notes:
            parts.append(f"> **注意**：{metric.notes}\n\n")
        parts.append("---\n\n")

    parts.append(
        "## 这些口径是怎么定的\n\n"
        "纯属本项目的**自有约定**，不是行业标准。真实公司里这份东西应该由业务方签字确认，\n"
        "并且要能回答「为什么这么定」——本文件每个指标下面的「注意」就是在回答这个问题。\n"
    )

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("".join(parts), encoding="utf-8")
    print(f"已生成 {OUT}（{len(METRICS)} 个指标，{OUT.stat().st_size} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
