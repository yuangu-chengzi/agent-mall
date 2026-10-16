"""跑召回评测，报每个必需表的**排名**。

## 为什么报排名，而不是只报"缺了哪张表"

"缺了 shop_category" 这句话没法指导行动——是差一名，还是差十名？
- 差一名（第 6，top_k=5）→ 调大 top_k 或微调索引文本就够了
- 差十名（第 15）→ 说明这张表的索引文本**根本没承载这个问题**，得换思路

这两个结论对应完全不同的改法，只看"缺了"是分不出来的。

## 改召回的标准流程

    # 改之前先存一份基线
    .venv/Scripts/python.exe scripts/eval_recall.py --save baseline.json

    # 改代码……

    # 改完对比
    .venv/Scripts/python.exe scripts/eval_recall.py --diff baseline.json

**只看通过数涨没涨**。涨了但某一条从"差一名"变成"差十名"，也要回头看。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.container import get_container  # noqa: E402
from app.retrieval.recall import recall  # noqa: E402
from scripts.recall_eval_set import CASES  # noqa: E402

# 取满一点：一共就 16 张表，全捞回来才能算出真实排名
RANK_DEPTH = 32


def evaluate(container, show_all: bool, use_bridge: bool = True) -> dict:
    """跑一遍评测，返回结构化结果（既能打印也能存盘对比）。"""
    from app.retrieval import context as context_mod  # noqa: F401  仅为确保模块已加载

    results = []
    for case in CASES:
        vec = container.embedding.embed_one(case.question)

        # 全量排名：用来算"差几名"
        ranked = [h.name for h in container.vectors.search(vec, top_k=RANK_DEPTH, kinds=("table",))]

        # 走真实召回链路（含指标补充表、join 补桥等合并规则）
        recalled_result = recall(
            case.question,
            embedding=container.embedding,
            vectors=container.vectors,
            fulltext=container.fulltext,
            join_graph=container.join_graph if use_bridge else None,
        )
        recalled = set(recalled_result.table_names())

        missing = case.need_tables - recalled
        ranks = {
            t: (ranked.index(t) + 1 if t in ranked else None)
            for t in sorted(case.need_tables)
        }
        # 字段可见性：表级召回下"表进了就等于字段都有"，字段级召回后这条才开始有意义
        missing_fields = {
            f for f in case.need_fields if f.split(".")[0] not in recalled
        }

        results.append({
            "question": case.question,
            "need": sorted(case.need_tables),
            "recalled": sorted(recalled),
            "missing": sorted(missing),
            "ranks": ranks,
            "missing_fields": sorted(missing_fields),
            "extra": sorted(recalled - case.need_tables),
            "passed": not missing,
        })

    return {"results": results}


def render(data: dict, show_all: bool) -> int:
    results = data["results"]
    total_need = sum(len(r["need"]) for r in results)
    total_missing = sum(len(r["missing"]) for r in results)
    passed = sum(1 for r in results if r["passed"])

    for r in results:
        if r["passed"] and not show_all:
            print(f"  ✅ {r['question']}")
            continue
        flag = "✅" if r["passed"] else "❌"
        print(f"  {flag} {r['question']}")
        if not r["passed"]:
            for t in r["missing"]:
                rank = r["ranks"].get(t)
                where = f"排第 {rank} 名（top_k=5 没进去）" if rank else "根本没出现在候选里"
                print(f"       缺 {t} —— {where}")
            print(f"       实际召回：{', '.join(r['recalled'])}")
        elif show_all:
            print(f"       召回：{', '.join(r['recalled'])}")

    print()
    print("=" * 74)
    rate = (total_need - total_missing) / total_need if total_need else 0
    print(f"表召回率：{total_need - total_missing}/{total_need} = {rate:.1%}")
    print(f"完全通过的问题：{passed}/{len(results)}")
    return 0 if passed == len(results) else 1


def diff_against(data: dict, baseline_path: Path) -> None:
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    old = {r["question"]: r for r in baseline["results"]}

    print()
    print("=" * 74)
    print(f"与基线对比（{baseline_path.name}）")
    print("=" * 74)
    improved, regressed = [], []
    for r in data["results"]:
        before = old.get(r["question"])
        if not before:
            continue
        before_missing = set(before["missing"])
        after_missing = set(r["missing"])
        if after_missing < before_missing:
            improved.append((r["question"], sorted(before_missing - after_missing)))
        elif after_missing > before_missing:
            regressed.append((r["question"], sorted(after_missing - before_missing)))

    for q, tables in improved:
        print(f"  ✅ 变好：{q} —— 补回了 {'、'.join(tables)}")
    for q, tables in regressed:
        print(f"  ❌ 变差：{q} —— 丢了 {'、'.join(tables)}")

    old_rate = sum(len(x["missing"]) for x in baseline["results"])
    new_rate = sum(len(x["missing"]) for x in data["results"])
    delta = old_rate - new_rate
    print()
    if delta > 0:
        print(f"净改善：缺失的表少了 {delta} 个")
    elif delta < 0:
        print(f"净退步：缺失的表多了 {-delta} 个 ← 要回头看改坏了什么")
    else:
        print("净变化：0（没有任何一条变化）")


def main() -> int:
    parser = argparse.ArgumentParser(description="召回评测")
    parser.add_argument("--save", type=Path, help="把本次结果存成 JSON（作为下次的基线）")
    parser.add_argument("--diff", type=Path, help="与已保存的基线对比")
    parser.add_argument("--all", action="store_true", help="连通过的也打印召回明细")
    parser.add_argument(
        "--no-bridge",
        action="store_true",
        help="关掉 join 图补桥（用来复现补桥之前的状态：26/29）",
    )
    args = parser.parse_args()

    if args.no_bridge:
        # 这是给"现场复现"用的开关：关掉补桥应该回到 26/29。
        # 能一键复现"改之前是什么样"，比在文档里写一段"当时是 26/29"有说服力得多——
        # 前者可以当场验，后者只能信。
        print("⚠️ --no-bridge：已关掉 join 图补桥，用来复现补桥之前的状态\n")

    logging.basicConfig(level=logging.WARNING, format="%(levelname)-7s %(name)s | %(message)s")
    container = get_container()

    print("=" * 74)
    print(f"召回评测（{len(CASES)} 个问题，表级召回 top_k=5）")
    print("=" * 74)
    data = evaluate(container, show_all=args.all, use_bridge=not args.no_bridge)
    code = render(data, show_all=args.all)

    if args.save:
        args.save.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n基线已存：{args.save}")

    if args.diff and args.diff.exists():
        diff_against(data, args.diff)

    return code


if __name__ == "__main__":
    raise SystemExit(main())
