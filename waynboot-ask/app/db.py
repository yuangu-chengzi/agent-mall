"""只读 MySQL 执行器 + SQL 守卫。

## 为什么要有"守卫"这一层

问数链路的终点是**把 LLM 生成的字符串当 SQL 执行**。LLM 是不可信输入源：
它可能被用户的提问带偏（提示注入）、可能手滑生成 ``UPDATE``、也可能写出笛卡尔积
把库拖垮。所以执行前必须过一道**白名单 + 只读 + 限量**的检查，而不是"相信模型"。

三层防线（顺序即拦截顺序）：

1. ``validate`` —— **解析成 AST 再检查**：单语句、只允许 SELECT、表白名单、
   禁止危险函数与可执行注释。不通过就直接拒绝，不执行。
2. ``enforce_limit`` —— 兜底 LIMIT：LLM 忘写 LIMIT 时补上，避免全表返回。
3. 连接层 —— 会话级 ``max_execution_time`` 超时熔断。

## 为什么从正则换成了 sqlglot（AST）

第一版是正则实现，有两个已知的洞：

1. **字符串字面量会被误当成语法**：``SELECT '-- 备注' AS x`` 里的 ``--`` 被当成注释，
   整条 SQL 被截断。失败方向是安全的（只会报错），但它**误伤合法查询**。
2. **正则是文本匹配，不是解析器**：注释里藏关键字、改写大小写、加多余空格……
   理论上都能绕。

换成 AST 之后这两条都消失了：``'-- 备注'`` 被正确识别为一个字符串字面量，
而"这是什么节点"取代了"文本里有没有这个词"——**判断依据从字面变成了结构**。

> 代价：多一个依赖，而且解析失败时的报错不如原来直白。
> 换来的是"能说清楚为什么安全"，而不只是"看起来拦住了"。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

import pymysql
import sqlglot
from pymysql.cursors import DictCursor
from sqlglot import exp

# 危险函数：按**函数名**拦，不是按关键字。AST 里 COUNT() / SUM() 这类是具名节点，
# 而 SLEEP() / LOAD_FILE() 这种 MySQL 内置但 sqlglot 没有专门建模的会落到
# ``exp.Anonymous``，它的 ``sql_name()`` 统一是 "ANONYMOUS"，**真名在 ``.this`` 里**。
# 这个坑不探一下是写不对的。
FORBIDDEN_FUNCTIONS = frozenset({
    "sleep", "benchmark", "load_file", "get_lock", "release_lock",
    "sys_exec", "sys_eval", "master_pos_wait",
})

# MySQL 的**可执行注释**：``/*! ... */`` 里的内容是会被执行的。
# 它只有这一种写法（``/*`` 后必须紧跟 ``!``），多一个空格就退化成普通注释，
# 所以检查这个字面量是完备的。
#
# 为什么单独拎出来：sqlglot 把 ``/*! ... */`` 当普通注释，**不会**在 AST 里体现出来；
# 如果不拦，就会出现"校验看着通过了，执行时却跑了注释里的东西"。
EXECUTABLE_COMMENT = "/*!"

_LIMIT_RE = re.compile(r"\blimit\s+\d+", re.IGNORECASE)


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
        """解析成 AST 后检查。通过返回原 SQL（已 strip），不通过抛 ``SqlRejected``。

        返回**原 SQL** 而不是从 AST 重新生成的版本：模型写的就是它要执行的，
        中间不该再插一层"我以为等价"的重写。加 LIMIT 那步也仍是文本追加。

        （注释原样留着——普通注释在 MySQL 里本来就是注释，没有执行风险；
        有执行风险的 ``/*!`` 已经在下面被显式拒绝。）
        """
        cleaned = (sql or "").strip()
        if not cleaned:
            raise SqlRejected("SQL 是空的")

        # MySQL 可执行注释必须在解析之前拦：sqlglot 把它当普通注释，
        # AST 里**看不见**它，放过去就等于"校验通过、执行时跑了注释里的东西"。
        if EXECUTABLE_COMMENT in cleaned:
            raise SqlRejected("不允许 MySQL 可执行注释（/*! ... */）")

        try:
            statements = [s for s in sqlglot.parse(cleaned, read="mysql") if s is not None]
        except sqlglot.errors.ParseError as exc:
            # 解析不了的一律拒绝。**顺带挡住了一些原本要单独判的写法**：
            # 比如 `SELECT ... INTO OUTFILE '/tmp/x'`，sqlglot 直接报 ParseError。
            raise SqlRejected(f"SQL 解析失败：{str(exc)[:120]}") from exc

        if not statements:
            raise SqlRejected("SQL 是空的")
        if len(statements) > 1:
            raise SqlRejected(f"只允许单条语句，解析出 {len(statements)} 条")

        statement = statements[0]
        if not isinstance(statement, (exp.Select, exp.Union)):
            # 这一条取代了原来"第一个词必须是 SELECT"的文本判断：
            # 现在看的是**解析出来的节点类型**，`UPDATE`/`DROP`/`INSERT` 各有自己的节点，
            # 无论怎么写、加多少空格注释都改变不了它是什么。
            raise SqlRejected(
                f"只允许查询语句（SELECT），解析出的是 {type(statement).__name__.upper()}"
            )

        for func in statement.find_all(exp.Func):
            # 具名函数（Count/Sum…）有正经的 sql_name()；MySQL 内置但 sqlglot 没建模的
            # （SLEEP/LOAD_FILE…）会落到 Anonymous，sql_name() 统一是 "ANONYMOUS"，
            # **真名在 .this 里**。
            name = func.sql_name() if func.sql_name() != "ANONYMOUS" else str(func.this)
            if name.lower() in FORBIDDEN_FUNCTIONS:
                raise SqlRejected(f"SQL 里出现了禁止的函数：{name.upper()}")

        if statement.find(exp.Into):
            raise SqlRejected("不允许 SELECT ... INTO")

        if self._allowed_tables is not None:
            # CTE 名不算表名：它们是这条语句自己定义的。
            # （AST 里 CTE 引用同样会被解析成 exp.Table，所以这一步仍然不能省，
            #  只是现在拿名字的方式从正则改成了 cte.alias。）
            cte_names = {c.alias.lower() for c in statement.find_all(exp.CTE) if c.alias}
            tables = [t for t in statement.find_all(exp.Table) if t.name]

            # ⚠️ **必须连库名一起校验**。只比表名的话，`SELECT * FROM other_db.shop_order`
            # 会因为「shop_order 在白名单里」而放行——而这个 MySQL 账号有全库权限，
            # 它真能读到别的库。这个洞是准备面试题时随手试出来的：
            # `t.name` 是 "shop_order"，跨库的库名在 `t.db` 里，之前完全没看。
            expected_db = (self._conn_args.get("database") or "").lower()
            for table in tables:
                schema = (table.db or "").lower()
                if schema and schema != expected_db:
                    raise SqlRejected(
                        f"不允许跨库查询：{table.db}.{table.name}"
                        f"（只允许访问 {expected_db}）"
                    )

            used = {t.name.lower() for t in tables}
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
            if not used - cte_names:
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
