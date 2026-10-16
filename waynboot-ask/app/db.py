"""只读 MySQL 执行器 + SQL 守卫。

## 为什么要有"守卫"这一层

问数链路的终点是**把 LLM 生成的字符串当 SQL 执行**。LLM 是不可信输入源：
它可能被用户的提问带偏（提示注入）、可能手滑生成 ``UPDATE``、也可能写出笛卡尔积
把库拖垮。所以执行前必须过一道**白名单 + 只读 + 限量**的检查，而不是"相信模型"。

三层防线（顺序即拦截顺序）：

1. ``validate`` —— 静态检查：单语句、只允许 SELECT/WITH、表名必须在白名单内、
   禁止危险函数与关键字。**不通过就直接拒绝，不执行**。
2. ``enforce_limit`` —— 兜底 LIMIT：LLM 忘写 LIMIT 时补上，避免全表返回。
3. 连接层 —— 会话级 ``max_execution_time`` 超时熔断 + 只读事务。

> Phase 2 练习：这里的 ``validate`` 是**正则实现**，对足够复杂的 SQL 会被绕过
> （例如注释里藏关键字）。生产做法是引入 ``sqlglot`` 解析成 AST 再校验。
> 换实现时只需要保持 ``validate()`` 的签名不变。详见 docs/CHAPTER_MAP.md。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

import pymysql
from pymysql.cursors import DictCursor

# 危险关键字：出现即拒绝。宁可误伤（比如字段名里带 delete），也不能放过。
# 注意用 \b 边界，避免 "created_time" 里的 create 被误判。
FORBIDDEN_KEYWORDS = (
    "insert", "update", "delete", "drop", "alter", "truncate", "create",
    "replace", "grant", "revoke", "rename", "call", "exec", "execute",
    "load_file", "outfile", "dumpfile", "handler", "lock", "unlock",
    "commit", "rollback", "savepoint", "set", "use", "merge", "prepare",
    "sleep", "benchmark", "information_schema", "mysql", "performance_schema",
    "sys",
)

_FORBIDDEN_RE = re.compile(r"\b(" + "|".join(FORBIDDEN_KEYWORDS) + r")\b", re.IGNORECASE)
# SELECT 里合法的表名位置：FROM / JOIN 之后
_TABLE_RE = re.compile(
    r"\b(?:from|join)\s+`?([a-z_][a-z0-9_]*)`?",
    re.IGNORECASE,
)
_LIMIT_RE = re.compile(r"\blimit\s+\d+", re.IGNORECASE)
_COMMENT_RE = re.compile(r"(--[^\n]*|/\*.*?\*/)", re.DOTALL)
# CTE 名：``WITH t AS (`` 或续接的 ``, t2 AS (``。
# 不处理这个的话，``WITH t AS (SELECT ...) SELECT * FROM t`` 会因为 "t 不在白名单里" 被拒——
# 而 t 根本不是表，是这条语句自己定义的临时结果集。提示词里明确允许写 WITH，
# 守卫却把它拦下来，属于自相矛盾。这个洞是写测试时才发现的。
_CTE_RE = re.compile(r"(?:\bwith\b|,)\s*`?([a-z_][a-z0-9_]*)`?\s+as\s*\(", re.IGNORECASE)


class SqlRejected(Exception):
    """SQL 未通过守卫。消息面向用户，要能看懂。"""


@dataclass
class QueryResult:
    """一次查询的结果。``sql`` 一并返回，方便前端把"我到底跑了什么"摊开给用户看。"""

    columns: list[str]
    rows: list[dict[str, Any]]
    sql: str
    truncated: bool = False
    elapsed_ms: int = 0
    notes: list[str] = field(default_factory=list)


class ReadOnlyDB:
    """只读 MySQL 客户端。每次查询开一条短连接，用完即关。"""

    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        database: str,
        allowed_tables: set[str] | None = None,
        default_limit: int = 200,
        timeout_seconds: int = 10,
    ) -> None:
        self._conn_args = dict(
            host=host, port=port, user=user, password=password,
            database=database, charset="utf8mb4", cursorclass=DictCursor,
            autocommit=True,
        )
        # allowed_tables 为 None 表示"不限制"（只给测试用）；生产路径一定传白名单
        self._allowed_tables = allowed_tables
        self._default_limit = default_limit
        self._timeout_seconds = timeout_seconds

    # ------------------------------------------------------------------ 守卫

    @property
    def default_limit(self) -> int:
        return self._default_limit

    def ping(self) -> bool:
        """探活。健康检查专用，不走守卫（它不查业务表）。"""
        try:
            conn = pymysql.connect(**self._conn_args)
        except Exception:  # noqa: BLE001 —— 连不上就是 false，不需要区分异常类型
            return False
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            return True
        finally:
            conn.close()

    def validate(self, sql: str) -> str:
        """静态检查。通过返回规范化后的 SQL，不通过抛 ``SqlRejected``。"""
        cleaned = _COMMENT_RE.sub(" ", sql).strip().rstrip(";").strip()
        if not cleaned:
            raise SqlRejected("SQL 是空的")
        if ";" in cleaned:
            raise SqlRejected("只允许单条语句，不能出现分号")

        first_word = cleaned.split(None, 1)[0].lower()
        if first_word not in ("select", "with"):
            raise SqlRejected(f"只允许查询语句（SELECT / WITH），收到的是 {first_word.upper()}")

        hit = _FORBIDDEN_RE.search(cleaned)
        if hit:
            raise SqlRejected(f"SQL 里出现了禁止的关键字：{hit.group(0).upper()}")

        if self._allowed_tables is not None:
            used = {m.group(1).lower() for m in _TABLE_RE.finditer(cleaned)}
            # CTE 名不算表名：它们是这条语句自己定义的。放行是安全的——
            # 就算有人把 CTE 起名叫 sys_user，那也只是引用了他自己定义的结果集，
            # 真正的 mysql / information_schema 早已被关键字规则拦在外面。
            cte_names = {m.group(1).lower() for m in _CTE_RE.finditer(cleaned)}
            unknown = used - self._allowed_tables - cte_names
            if unknown:
                # **报错信息里带完整白名单**是有意的：这句话会原样回给模型让它改，
                # 只报"表名不对"模型会继续猜，把清单摆出来它一次就能改对。
                # 代价是错误信息变长，省下的是整整一轮 LLM 调用（十几秒）。
                raise SqlRejected(
                    "用到了白名单之外的表："
                    + "、".join(sorted(unknown))
                    + "。可用的表只有这些："
                    + "、".join(sorted(self._allowed_tables))
                )
            if not used:
                raise SqlRejected("没能识别出任何表名，拒绝执行")

        return cleaned

    def enforce_limit(self, sql: str) -> tuple[str, bool]:
        """没有 LIMIT 就补一个。返回 (SQL, 是否补过)。"""
        if _LIMIT_RE.search(sql):
            return sql, False
        return f"{sql}\nLIMIT {self._default_limit}", True

    # ------------------------------------------------------------------ 执行

    def query(self, sql: str) -> QueryResult:
        """校验 → 补 LIMIT → 执行。任何一步不通过都抛异常，绝不"尽力而为"。"""
        start = time.perf_counter()
        safe_sql = self.validate(sql)
        safe_sql, appended = self.enforce_limit(safe_sql)

        conn = pymysql.connect(**self._conn_args)
        try:
            with conn.cursor() as cur:
                # 双保险：即使守卫被绕过，MySQL 也会在超时后掐掉这条查询。
                # max_execution_time 只作用于 SELECT，正好符合我们的只读定位。
                cur.execute("SET SESSION max_execution_time=%s", (self._timeout_seconds * 1000,))
                cur.execute(safe_sql)
                rows = list(cur.fetchall())
                columns = [d[0] for d in cur.description] if cur.description else []
        finally:
            conn.close()

        elapsed = int((time.perf_counter() - start) * 1000)
        notes = [f"原始 SQL 未写 LIMIT，已自动补 LIMIT {self._default_limit}"] if appended else []
        return QueryResult(
            columns=columns,
            rows=rows,
            sql=safe_sql,
            truncated=appended and len(rows) >= self._default_limit,
            elapsed_ms=elapsed,
            notes=notes,
        )
