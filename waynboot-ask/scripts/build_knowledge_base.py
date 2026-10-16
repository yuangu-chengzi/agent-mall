"""建/重建问数知识库。

先决条件：
    MySQL（3306）✅  mall 用哪个它就哪个
    Qdrant（6333）→ D:\\qdrant\\bin\\qdrant.exe，工作目录 D:\\qdrant
    Elasticsearch（9200）→ D:\\elasticsearch\\es\\elasticsearch-7.17.29\\bin\\elasticsearch.bat
    SiliconFlow 的 key（waynboot-agent/.env 里）

跑法：
    .venv/Scripts/python.exe scripts/build_knowledge_base.py
    .venv/Scripts/python.exe scripts/build_knowledge_base.py --refresh   # 重新抽表结构
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings  # noqa: E402
from app.kb.builder import build_knowledge_base  # noqa: E402

SNAPSHOT = Path(__file__).resolve().parent.parent / "data" / "schema_snapshot.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="建问数知识库")
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="忽略已有快照，重新从 information_schema 抽表结构（改了库结构时用）",
    )
    parser.add_argument(
        "--no-ik",
        action="store_true",
        help="不用 IK 分词器（换到没装插件的 ES 时用）",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )

    settings = get_settings()
    if not settings.embedding_configured:
        print("❌ 没有找到 Embedding API Key，检查 waynboot-agent/.env 的 AGENT_EMBEDDING_API_KEY")
        return 2

    print(f"MySQL  : {settings.mysql_dsn}")
    print(f"Qdrant : {settings.qdrant_url} / {settings.qdrant_collection}")
    print(f"ES     : {settings.es_url}")
    print(f"Embed  : {settings.embedding_model}（{settings.embedding_dim} 维）")
    print()

    snapshot = None if args.refresh else SNAPSHOT
    report = build_knowledge_base(settings, snapshot_path=snapshot, use_ik=not args.no_ik)
    print()
    print("✅ " + report.summary())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
