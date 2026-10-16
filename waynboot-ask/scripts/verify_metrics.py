"""把 ``app/kb/metrics.py`` 里的每个指标真跑一遍。

**为什么值得单独写个脚本**：口径定义很容易写成"看起来对但跑不通"——
字段名写错、表名改了、`GROUP BY` 撞上 `only_full_group_by`、
除零没兜住……这些只有真执行才会暴露。定义文件的正确性 = 能跑出结果。

跑法：
    .venv/Scripts/python.exe scripts/verify_metrics.py
退出码非 0 表示有指标挂了。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings  # noqa: E402
from app.db import ReadOnlyDB, SqlRejected  # noqa: E402
from app.kb.metrics import METRICS  # noqa: E402


def main() -> int:
    settings = get_settings()
    db = ReadOnlyDB(
        host=settings.mysql_host,
        port=settings.mysql_port,
        user=settings.mysql_user,
        password=settings.resolved_mysql_password,
        database=settings.mysql_database,
        allowed_tables=None,  # 这里是自检，不是用户查询，不做白名单
        default_limit=settings.query_default_limit,
        timeout_seconds=settings.query_timeout_seconds,
    )

    failed: list[tuple[str, str]] = []
    print(f"共 {len(METRICS)} 个指标，逐个执行：\n")
    for metric in METRICS:
        try:
            result = db.query(metric.formula)
        except SqlRejected as exc:
            failed.append((metric.key, f"被守卫拒绝：{exc}"))
            print(f"  ✗ {metric.key:26s} 被守卫拒绝：{exc}")
            continue
        except Exception as exc:  # noqa: BLE001 —— 自检脚本要兜住所有异常并继续跑下一个
            failed.append((metric.key, str(exc)))
            print(f"  ✗ {metric.key:26s} {type(exc).__name__}: {exc}")
            continue

        # 只打印第一行的键值对，够看出"跑通了"和"结果是啥"
        row = result.rows[0] if result.rows else {}
        shown = "  ".join(f"{k}={v}" for k, v in list(row.items())[:4])
        print(f"  ✓ {metric.key:26s} {result.elapsed_ms:>4}ms  {shown}")

    print()
    if failed:
        print(f"❌ {len(failed)} 个指标没通过：")
        for key, msg in failed:
            print(f"   - {key}: {msg}")
        return 1
    print(f"✅ {len(METRICS)} 个指标全部执行成功")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
