"""命令行问数：把一个自然语言问题跑完整条链路并打印细节。

比每次起 HTTP 服务再 curl 快得多，调提示词和排查召回时用它。

    .venv/Scripts/python.exe scripts/ask.py "上个月销售额是多少"
    .venv/Scripts/python.exe scripts/ask.py --quiet "销量最高的5个商品"
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.container import get_container  # noqa: E402


def render(question: str, state: dict, elapsed_ms: int, show_rows: bool) -> None:
    print("=" * 78)
    print(f"❓ {question}")
    print("-" * 78)

    tables = state.get("tables") or []
    metrics = state.get("metrics") or []
    print(f"🔍 召回表  : {', '.join(tables) or '(无)'}")
    print(f"🔍 召回指标: {', '.join(metrics) or '(无)'}")
    for note in state.get("recall_notes") or []:
        print(f"   ↳ {note}")

    if state.get("needs_clarification"):
        print(f"\n🤔 需要澄清: {state['needs_clarification']}")
        print(f"\n⏱  {elapsed_ms}ms")
        return

    if state.get("sql"):
        print(f"\n📝 生成 SQL:\n{state['sql']}")
    if state.get("explanation"):
        print(f"\n💡 口径说明: {state['explanation']}")
    for note in state.get("notes") or []:
        print(f"   ⚠ {note}")
    if state.get("error"):
        print(f"\n❌ 最后错误: {state['error']}")

    rows = state.get("rows") or []
    if show_rows and rows:
        cols = state.get("columns") or list(rows[0].keys())
        print(f"\n📊 结果（{len(rows)} 行）:")
        print("   " + " | ".join(str(c) for c in cols))
        for row in rows[:20]:
            print("   " + " | ".join("" if row.get(c) is None else str(row.get(c)) for c in cols))

    print(f"\n💬 {state.get('answer') or '(没有结论)'}")
    print(f"\n⏱  {elapsed_ms}ms · 尝试 {state.get('attempts', 0)} 次")


def main() -> int:
    parser = argparse.ArgumentParser(description="命令行问数")
    parser.add_argument("question", help="自然语言问题")
    parser.add_argument("--quiet", action="store_true", help="只打印结论")
    parser.add_argument("--no-rows", action="store_true", help="不打印明细行")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(levelname)-7s %(name)s | %(message)s",
    )

    container = get_container()
    if container.graph is None:
        print("❌ LLM 没配置好，检查 ASK_LLM_API_KEY 或环境变量 DEEPSEEK_API_KEY")
        return 2

    start = time.perf_counter()
    state = container.graph.invoke({"question": args.question})
    elapsed = int((time.perf_counter() - start) * 1000)

    if args.quiet:
        print(state.get("answer") or state.get("needs_clarification") or "(无输出)")
    else:
        render(args.question, state, elapsed, show_rows=not args.no_rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
