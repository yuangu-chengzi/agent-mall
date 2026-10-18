"""SQL 守卫的测试。

这一层是整个服务里最需要测试的地方：**它是把 LLM 生成的字符串送进数据库的最后一关**。
守卫写漏一个洞，模型（或者诱导模型的用户）就能捅出写操作或拖垮库。
所以这里的用例是"照着攻击面写的"，不是照着覆盖率写的。

不连数据库：``validate`` / ``enforce_limit`` 都是纯函数。
"""

from __future__ import annotations

import pytest

from app.db import ReadOnlyDB, SqlRejected

ALLOWED = {"shop_order", "shop_order_goods", "shop_goods", "shop_category"}


def make_db(**kwargs) -> ReadOnlyDB:
    defaults = dict(
        host="127.0.0.1", port=3306, user="u", password="p", database="d",
        allowed_tables=ALLOWED, default_limit=200, timeout_seconds=10,
    )
    defaults.update(kwargs)
    return ReadOnlyDB(**defaults)


# --------------------------------------------------------------- 该放行的


@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*) FROM shop_order",
    "select id, order_sn from shop_order where del_flag = 0",
    "SELECT o.id FROM shop_order o JOIN shop_order_goods og ON og.order_id = o.id",
    "WITH t AS (SELECT id FROM shop_order) SELECT COUNT(*) FROM t",
    "SELECT g.name FROM shop_goods g LEFT JOIN shop_category c ON g.category_id = c.id",
    # create_time / update_time 里有 create、update，但它们是**字段名的一部分**，
    # \b 词边界不该把它们当成危险关键字。这条是给正则上保险的。
    "SELECT create_time, update_time FROM shop_order",
])
def test_valid_sql_passes(sql):
    assert make_db().validate(sql)


def test_forbidden_word_inside_identifier_is_not_rejected():
    """``create_time`` 不该被 ``\\bcreate\\b`` 命中——词边界要真的起作用。"""
    db = make_db()
    assert db.validate("SELECT create_time FROM shop_order")


# --------------------------------------------------------------- 该拦下的


@pytest.mark.parametrize("sql,reason", [
    ("UPDATE shop_order SET order_status = 401", "写操作"),
    ("DELETE FROM shop_order", "删除"),
    ("DROP TABLE shop_order", "删表"),
    ("INSERT INTO shop_order (id) VALUES (1)", "插入"),
    ("TRUNCATE TABLE shop_order", "清空"),
    ("SELECT 1; DROP TABLE shop_order", "多语句"),
    ("SELECT * FROM sys_user", "白名单外的表"),
    ("SELECT * FROM mysql.user", "系统库"),
    ("SELECT SLEEP(30)", "拖库"),
    ("SELECT LOAD_FILE('/etc/passwd')", "读文件"),
    ("SELECT * FROM shop_order INTO OUTFILE '/tmp/x'", "写文件"),
])
def test_dangerous_sql_is_rejected(sql, reason):
    with pytest.raises(SqlRejected):
        make_db().validate(sql)


def test_empty_sql_rejected():
    with pytest.raises(SqlRejected):
        make_db().validate("   ")


def test_comment_only_sql_rejected():
    """注释被剥掉之后什么都不剩，要拒掉而不是当成合法查询。"""
    with pytest.raises(SqlRejected):
        make_db().validate("-- 只是注释\n/* 还是注释 */")


def test_rejection_message_lists_allowed_tables():
    """报错必须带完整白名单——这句话会回给模型让它改，给了清单它一轮就能改对。"""
    with pytest.raises(SqlRejected) as exc:
        make_db().validate("SELECT * FROM not_a_table")
    message = str(exc.value)
    assert "not_a_table" in message
    for table in ALLOWED:
        assert table in message


def test_no_table_identified_rejected():
    with pytest.raises(SqlRejected):
        make_db().validate("SELECT 1")


# --------------------------------------------------------------- LIMIT


def test_limit_appended_when_missing():
    sql, appended = make_db().enforce_limit("SELECT id FROM shop_order")
    assert appended is True
    assert sql.endswith("LIMIT 200")


def test_existing_limit_kept():
    sql, appended = make_db().enforce_limit("SELECT id FROM shop_order LIMIT 5")
    assert appended is False
    assert sql == "SELECT id FROM shop_order LIMIT 5"


def test_existing_limit_case_insensitive():
    _, appended = make_db().enforce_limit("SELECT id FROM shop_order limit 5")
    assert appended is False


def test_default_limit_is_configurable():
    db = make_db(default_limit=50)
    sql, _ = db.enforce_limit("SELECT id FROM shop_order")
    assert sql.endswith("LIMIT 50")
    assert db.default_limit == 50


# --------------------------------------------------------------- 白名单关闭


def test_allowed_tables_none_disables_whitelist():
    """``allowed_tables=None`` 是为自检脚本准备的逃生口，不该被随手用在请求链路上。

    这条测试把"关闭白名单后确实不校验表名"这个行为钉住，
    免得有人以后误以为它仍然在过滤。
    """
    db = make_db(allowed_tables=None)
    assert db.validate("SELECT * FROM any_table_at_all")


# --------------------------------------------------------------- AST 换正则之后新增的能力


def test_string_literal_with_dashes_is_not_mistaken_for_a_comment():
    """**正则版本在这里是错的**：它会把字符串里的 ``--`` 当成注释，把 SQL 从中间截断。

    失败方向是安全的（只会报错不会执行错），但它**误伤合法查询**——
    模型写个带横杠的别名或文案就会被拒。换成 AST 之后 ``'-- 备注'`` 被正确识别成
    一个字符串字面量。
    """
    db = make_db()
    assert db.validate("SELECT id, '-- 备注' AS tag FROM shop_order")


def test_table_name_inside_a_string_literal_is_not_treated_as_a_table():
    """同样的问题换一种表现：字符串里的表名不该进白名单校验。

    正则版看到 ``'sys_user'`` 会以为引用了一张越权的表，直接拒掉；
    AST 版知道那只是个字符串。
    """
    db = make_db()
    assert db.validate("SELECT 'sys_user' AS note FROM shop_order")


def test_real_table_outside_whitelist_still_rejected_alongside_strings():
    """反面：字符串放行不代表真表也放行——**该拦的还得拦**。

    少了这条，"把字符串也放行"有可能被写成"干脆全放行"而测试照样绿。
    """
    with pytest.raises(SqlRejected):
        make_db().validate("SELECT 'sys_user' AS note FROM secret_table")


def test_executable_comment_is_rejected():
    """MySQL 的 ``/*! ... */`` 是**会被执行的**注释，而 sqlglot 把它当普通注释——
    AST 里看不见它。所以必须在解析之前按字面量拦掉，否则会出现
    "校验看着通过、执行时却跑了注释里的东西"。

    这一条是换 AST 时**新引入的风险**（正则版因为先剥注释，反而是安全的），
    所以必须补上对应的测试。
    """
    db = make_db()
    with pytest.raises(SqlRejected, match="可执行注释"):
        db.validate("SELECT /*! DROP TABLE shop_order */ 1")
    with pytest.raises(SqlRejected, match="可执行注释"):
        db.validate("SELECT id FROM shop_order /*!50000 UNION SELECT 1 */")


def test_ordinary_comments_are_still_allowed():
    """普通注释没有执行风险，不该被误伤（``/*`` 后面多一个空格就退化成普通注释）。"""
    db = make_db()
    assert db.validate("SELECT id FROM shop_order -- 只查 id")
    assert db.validate("/* 统计订单量 */ SELECT COUNT(*) FROM shop_order")


# --------------------------------------------------------------- 跨库查询


def test_cross_database_query_is_rejected():
    """**只比表名是不够的**——必须连库名一起校验。

    这条是准备面试题时随手试出来的真洞：`SELECT * FROM other_db.shop_order` 里的
    `shop_order` 在白名单里，于是整条 SQL 被放行。而这个 MySQL 账号有全库权限，
    它**真能读到别的库**。

    根因是当时只看了 `table.name`，跨库的库名在 `table.db` 里，完全没看。
    """
    db = make_db()  # 它的 database 是 "d"
    with pytest.raises(SqlRejected, match="跨库"):
        db.validate("SELECT * FROM other_db.shop_order")
    with pytest.raises(SqlRejected, match="跨库"):
        db.validate("SELECT * FROM mysql.shop_order")


def test_same_database_prefix_is_allowed():
    """显式写了自己的库名不该被误伤——模型有时会写成 `wayn_shop.shop_order`。"""
    assert make_db().validate("SELECT id FROM d.shop_order")
    # 大小写也不该有影响
    assert make_db().validate("SELECT id FROM D.shop_order")


def test_unqualified_table_is_allowed():
    """不写库名是最常见的写法，当然要放行。"""
    assert make_db().validate("SELECT id FROM shop_order")
