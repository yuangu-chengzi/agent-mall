"""端到端验收：拿标准答案跟模型的回答逐个对。

## 为什么标准答案要"另写一遍 SQL"

不能拿 ``metrics.py`` 里的 ``formula`` 当答案——那样等于**用被测对象验证被测对象**：
指标定义写错了，脚本照样全绿。所以这里的每一条 ground truth 都是**独立手写**的，
跟指标定义是两份互不依赖的实现，对得上才说明两个都对。

## 这个脚本自己踩过的坑

第一版"退款率最高的品类"标准答案直接把 ``shop_order`` 和 ``shop_order_goods`` join 起来
再 ``SUM(o.actual_price)``——**一笔订单有几条商品行，销售额就被累加几遍**，
算出来的分母虚高、退款率偏低。而模型生成的 SQL 反而先做了 DISTINCT 去重，是对的。

现在标准答案用的是去重后的写法（``verify_category_refund_rate``）。
这件事本身值得记一笔：**"报表口径写错"最典型的形态就是 join 之后重复聚合**，
它不会报错，只会安安静静地给出一个错的数。

跑法：
    .venv/Scripts/python.exe scripts/verify_answers.py
退出码非 0 表示有验收项没过。
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.container import get_container  # noqa: E402

PAID = "(201, 202, 203, 301, 401, 402)"

# 标准答案 SQL —— 全部独立手写，不复用 metrics.py 的 formula
TRUTH_LAST_MONTH_GMV = f"""
SELECT ROUND(SUM(o.actual_price), 2) AS v
FROM shop_order o
WHERE o.del_flag = 0 AND o.order_status IN {PAID}
  AND o.create_time >= '2026-09-01' AND o.create_time < '2026-10-01'
"""

TRUTH_TOP5_VOLUME = f"""
SELECT og.goods_id AS goods_id, SUM(og.number) AS qty
FROM shop_order_goods og
JOIN shop_order o ON og.order_id = o.id
WHERE og.del_flag = 0 AND o.del_flag = 0 AND o.order_status IN {PAID}
GROUP BY og.goods_id
ORDER BY qty DESC, og.goods_id ASC
LIMIT 5
"""

TRUTH_CATEGORY_REFUND_RATE = f"""
SELECT cd.category_name AS category_name,
       ROUND(SUM(CASE WHEN o.refund_status = 2 THEN COALESCE(o.refund_amount, 0) ELSE 0 END)
             / NULLIF(SUM(o.actual_price), 0), 4) AS rate
FROM shop_order o
JOIN (
    SELECT DISTINCT og.order_id AS order_id, COALESCE(pc.name, c.name) AS category_name
    FROM shop_order_goods og
    JOIN shop_goods    g ON og.goods_id = g.id
    JOIN shop_category c ON g.category_id = c.id
    LEFT JOIN shop_category pc ON (c.level = 'L2' AND c.pid = pc.id)
    WHERE og.del_flag = 0
) cd ON o.id = cd.order_id
WHERE o.del_flag = 0 AND o.order_status IN {PAID}
GROUP BY cd.category_name
ORDER BY rate DESC
LIMIT 5
"""


def _to_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def compare_scalar(truth_rows: list[dict], model_rows: list[dict], tolerance: str = "0.01"):
    """比一个数：取两边结果里唯一的那个数值列。"""
    if not truth_rows:
        return False, "标准答案为空"
    if not model_rows:
        return False, "模型没返回任何数据行"
    truth_value = _to_decimal(list(truth_rows[0].values())[0])
    model_value = _to_decimal(list(model_rows[0].values())[0])
    diff = abs(truth_value - model_value)
    ok = diff <= Decimal(tolerance)
    return ok, f"标准={truth_value} 模型={model_value} 差={diff}"


def compare_top5_ids(truth_rows: list[dict], model_rows: list[dict]):
    """比 Top5 商品 id 集合（顺序也要对）。

    用集合会漏掉"顺序排错"，用列表又太严（并列第 5 名换个人很正常）。
    这里的折中：**集合必须完全一致**（说明选对了商品），顺序只报警告不判失败。
    """
    if not model_rows:
        return False, "模型没返回任何数据行"
    truth_ids = [int(r["goods_id"]) for r in truth_rows]
    model_ids = [int(r[list(r.keys())[0]]) for r in model_rows][:5]
    if set(truth_ids) != set(model_ids):
        return False, f"标准={truth_ids} 模型={model_ids}"
    if truth_ids != model_ids:
        return True, f"商品集合一致但顺序不同：标准={truth_ids} 模型={model_ids}（可接受）"
    return True, f"完全一致：{truth_ids}"


def compare_top_category(truth_rows: list[dict], model_rows: list[dict]):
    """比第一名品类名 + 退款率数值。"""
    if not model_rows:
        return False, "模型没返回任何数据行"
    truth_name = str(truth_rows[0]["category_name"])
    truth_rate = _to_decimal(truth_rows[0]["rate"])
    values = list(model_rows[0].values())
    model_name = str(values[0])
    try:
        model_rate = _to_decimal(values[1])
    except Exception:  # noqa: BLE001
        return False, f"模型返回的第二列不是数值：{values[1]!r}"
    ok = truth_name == model_name and abs(truth_rate - model_rate) <= Decimal("0.005")
    return ok, f"标准={truth_name}/{truth_rate} 模型={model_name}/{model_rate}"


@dataclass
class Check:
    name: str
    question: str
    truth_sql: str
    comparator: Callable[[list[dict], list[dict]], tuple[bool, str]]


CHECKS = [
    Check(
        name="上月销售额",
        question="上个月销售额是多少",
        truth_sql=TRUTH_LAST_MONTH_GMV,
        comparator=compare_scalar,
    ),
    Check(
        name="销量 Top5",
        question="销量最高的5个商品",
        truth_sql=TRUTH_TOP5_VOLUME,
        comparator=compare_top5_ids,
    ),
    Check(
        name="退款率最高的品类",
        question="退款率最高的品类",
        truth_sql=TRUTH_CATEGORY_REFUND_RATE,
        comparator=compare_top_category,
    ),
]


def main() -> int:
    parser = argparse.ArgumentParser(description="问数端到端验收")
    parser.add_argument("--verbose", action="store_true", help="打印模型生成的 SQL")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)-7s %(name)s | %(message)s")
    container = get_container()
    if container.graph is None:
        print("❌ LLM 没配置好")
        return 2

    print("=" * 80)
    print("标准答案（独立手写 SQL，不复用指标定义）")
    print("=" * 80)
    truths: dict[str, list[dict]] = {}
    for check in CHECKS:
        result = container.db.query(check.truth_sql)
        truths[check.name] = result.rows
        preview = result.rows[:3]
        print(f"\n【{check.name}】")
        for row in preview:
            print("   " + "  ".join(f"{k}={v}" for k, v in row.items()))
        if len(result.rows) > len(preview):
            print(f"   ...（共 {len(result.rows)} 行）")

    print()
    print("=" * 80)
    print("模型回答")
    print("=" * 80)

    passed, failed = 0, 0
    for check in CHECKS:
        start = time.perf_counter()
        state = container.graph.invoke({"question": check.question})
        elapsed = int((time.perf_counter() - start) * 1000)
        rows = state.get("rows") or []

        print(f"\n【{check.name}】{check.question}")
        # 反问（needs_clarification）时 answer 是空的，图直接 END。
        # 这是**正常分支**（提示词明确要求"缺必要限定条件就反问"），
        # 但对**固定验收**来说它是失败——同一个问题两次给出不同形态的结果，
        # 说明问法本身有歧义，应该把问题改清楚，而不是让它碰运气。
        # 原来这里直接 `state["answer"].splitlines()[0]`，遇到反问就 IndexError 崩掉，
        # 看起来像"代码坏了"，其实是"这题没问清楚"。
        if state.get("needs_clarification"):
            print(f"   🤔 反问了：{state['needs_clarification'][:90]}")
            print("   ❌ 不通过 — 固定验收的问题必须无歧义（把时间范围等限定条件写进问题里）")
            failed += 1
            continue

        answer = (state.get("answer") or "").strip()
        print(f"   答: {answer.splitlines()[0][:100] if answer else '(空)'}")
        if args.verbose and state.get("sql"):
            print(f"   SQL: {state['sql']}")

        ok, detail = check.comparator(truths[check.name], rows)
        print(f"   {'✅ 通过' if ok else '❌ 不通过'} — {detail}  ({elapsed}ms, {state.get('attempts', 0)} 次尝试)")
        passed += ok
        failed += (not ok)

    print()
    print("=" * 80)
    print(f"结果：{passed} 通过 / {failed} 不通过（共 {len(CHECKS)} 项）")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
