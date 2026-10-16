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
