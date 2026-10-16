"""从 ``information_schema`` 抽元数据。

**不手写表结构清单**，而是从库里读——理由很实在：

- 手写的清单会过时。上游改了字段、加了注释，手写的那份不会自己跟着变。
- 中文注释是现成的业务词典。本库 494 个字段里 482 个有注释，这是免费的语义来源。
- ``information_schema`` 是 MySQL 自带的元数据视图，不依赖任何外部工具。

产出会落一份 JSON 快照到 ``data/schema_snapshot.json``：既能 diff 出"这周表结构变了"，
也让建索引过程可复现（不联网也能重建）。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pymysql
from pymysql.cursors import DictCursor

from app.kb.models import ColumnInfo, FieldValue, TableInfo

logger = logging.getLogger(__name__)

# 选进知识库的核心表。挑选标准：
#   ① 能支撑"销售额/销量/退款率/客单价/复购/优惠券/秒杀/评价"这几类常见提问；
#   ② 每张表都真的会被问数用到，不凑数。
#
# 原计划 15 张，实到 16 张：把 shop_order_activity_relation 加回来了。
# 原因很具体——**不加它就没法把订单归因到秒杀活动**（订单表本身不记录活动 id），
# "秒杀活动带来多少销售额"这类问题就成了空话。
# 被排除的 25 张及原因见 docs/METADATA.md。
CORE_TABLES: tuple[str, ...] = (
    # --- 交易主线 ---
    "shop_order",                     # 订单主表：GMV、订单量、客单价都从这算
    "shop_order_goods",               # 订单商品：销量 Top、品类归属靠它
    "shop_order_status_log",          # 订单状态流转：履约时长、超时分析
    "shop_payment_flow",              # 支付流水：支付渠道、支付成功率
    "shop_payment_refund_flow",       # 退款流水：退款金额、退款原因
    "shop_order_activity_relation",   # 订单↔营销活动：秒杀效果归因
    # --- 商品与类目 ---
    "shop_goods",                     # 商品主数据
    "shop_goods_product",             # 商品 SKU：规格、价格、库存
    "shop_category",                  # 类目：所有"按品类"的问题都要它
    # --- 用户 ---
    "shop_member",                    # 会员：注册、等级、性别
    "shop_address",                   # 收货地址：**地区维度的唯一来源**
    # --- 营销 ---
    "shop_coupon",                    # 优惠券模板：面额、门槛、发放量
    "shop_member_coupon",             # 会员持券：领取与核销
    "shop_seckill_activity",          # 秒杀活动：活动配置与时间
    "shop_seckill_sku",               # 秒杀 SKU：单品维度的活动库存与已售
    # --- 口碑 ---
    "shop_comment",                   # 评价：评分、内容
)

# 估算行数低于这个值时，宁可真数一遍：information_schema 的估算值在小表上很离谱
# （本库 shop_member 有数据却估成 0），喂给模型会误导它。
EXACT_COUNT_THRESHOLD = 10_000

# 需要抽"真实取值"的字段。抽出来的值进 Elasticsearch 做字面检索，
# 让"茶具""床品""广东省"这类**具体取值**能被找到。
#
# 只收"可枚举的维度值"——**不要把长文本塞进来**。
# 一开始把 shop_comment.content（评价正文）也列上了，后来拿掉了：
# 那是**数据**不是**元数据**，索引进知识库只会污染召回
# （用户问"退款"，可能召回一条写着"退了货"的评论，而不是退款相关的表）。
# 判断标准：这个值会不会被用户当成**筛选条件**说出来？会，才收。
#
# ⚠️ 字段名必须和库里的真名**逐字对上**。最初凭印象写了
# `shop_member.city` / `province`，而这张表根本没有这两列——不核对 schema 的话
# 会在建索引那一步才炸。地区的唯一来源是 shop_address。
VALUE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("shop_category", "name"),        # 品类名：茶具、床品件套……
    ("shop_goods", "name"),           # 商品名：用户会直接问某个商品
    ("shop_goods", "keywords"),       # 商品关键词（逗号分隔，需拆开）
    ("shop_address", "province"),     # 地区维度
    ("shop_address", "city"),
    ("shop_address", "county"),
    ("shop_coupon", "title"),         # 券名
    ("shop_seckill_activity", "name"),# 秒杀活动名
)

# 枚举值的**中文标签**：从字段注释里人工整理出来的状态码字典。
#
# 这批数据比"真实取值"还重要：用户永远说「待发货的订单」，不会说「order_status=201」。
# 没有这张表，模型只能靠猜——而数字状态码猜错的代价是**答案直接错**。
# 注释里的原文就是权威来源，整理时逐条抄，不要凭印象。
ENUM_VALUES: tuple[tuple[str, str, str, str], ...] = (
    # (表, 字段, 值, 中文标签)
    ("shop_order", "order_status", "101", "订单生成未支付"),
    ("shop_order", "order_status", "102", "下单未支付用户取消"),
    ("shop_order", "order_status", "103", "下单未支付超期系统自动取消"),
    ("shop_order", "order_status", "201", "支付完成商家未发货"),
    ("shop_order", "order_status", "202", "已付款未发货用户申请退款"),
    ("shop_order", "order_status", "203", "管理员退款操作确认退款成功"),
    ("shop_order", "order_status", "301", "商家发货用户未确认"),
    ("shop_order", "order_status", "401", "用户确认收货订单结束"),
    ("shop_order", "order_status", "402", "超时系统自动确认收货订单结束"),
    ("shop_order", "refund_status", "0", "未退款"),
    ("shop_order", "refund_status", "1", "申请退款"),
    ("shop_order", "refund_status", "2", "退款成功"),
    ("shop_order", "refund_status", "3", "退款失败"),
    ("shop_order", "pay_type", "1", "微信支付"),
    ("shop_order", "pay_type", "2", "支付宝支付"),
    ("shop_member_coupon", "use_status", "0", "未使用"),
    ("shop_member_coupon", "use_status", "1", "已使用"),
    ("shop_member_coupon", "use_status", "2", "已过期"),
    ("shop_coupon", "status", "0", "下架"),
    ("shop_coupon", "status", "1", "上架"),
    ("shop_coupon", "type", "1", "注册赠送"),
    ("shop_coupon", "type", "2", "普通使用"),
    ("shop_seckill_activity", "status", "0", "草稿"),
    ("shop_seckill_activity", "status", "1", "已发布"),
    ("shop_seckill_activity", "status", "2", "已下架"),
    ("shop_order_activity_relation", "activity_type", "1", "秒杀活动"),
    ("shop_order_activity_relation", "inventory_status", "0", "已冻结"),
    ("shop_order_activity_relation", "inventory_status", "1", "已确认"),
    ("shop_order_activity_relation", "inventory_status", "2", "已释放"),
    ("shop_member", "user_level", "0", "普通用户"),
    ("shop_member", "user_level", "1", "VIP用户"),
    ("shop_member", "user_level", "2", "高级VIP用户"),
    ("shop_member", "gender", "0", "未知"),
    ("shop_member", "gender", "1", "男"),
    ("shop_member", "gender", "2", "女"),
    ("shop_goods", "is_on_sale", "1", "已上架"),
    ("shop_goods", "is_on_sale", "0", "未上架"),
    ("shop_comment", "type", "0", "商品评论"),
    ("shop_comment", "type", "1", "专题评论"),
    ("shop_category", "level", "L1", "一级类目"),
    ("shop_category", "level", "L2", "二级类目"),
)


def connect(settings) -> pymysql.connections.Connection:
    """按配置连库。口令走 ``settings.resolved_mysql_password``（可能来自 local-env.bat）。"""
    return pymysql.connect(
        host=settings.mysql_host,
        port=settings.mysql_port,
        user=settings.mysql_user,
        password=settings.resolved_mysql_password,
        database=settings.mysql_database,
        charset="utf8mb4",
        cursorclass=DictCursor,
    )


def _exact_row_count(conn, table: str) -> int:
    """真数一遍行数。

    表名来自本模块的常量 ``CORE_TABLES``，不是外部输入，所以这里可以拼字符串。
    **任何来自用户或 LLM 的表名都不许这样拼**——那才是 SQL 注入。
    """
    with conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) AS c FROM `{table}`")
        return int(cur.fetchone()["c"])


def extract_tables(conn, database: str, tables: tuple[str, ...]) -> list[TableInfo]:
    """读表注释 + 字段注释 + 行数。

    行数为什么不一概精确统计：``COUNT(*)`` 在 InnoDB 上要扫索引，大表（千万行级）
    会拖慢建库。所以**小表精确数、大表沿用估算值**并标记出来——模型看到
    "约 1200 万行"和"3 行"时给的查询策略本来就不该一样。
    """
    with conn.cursor() as cur:
        # 表级信息：注释、行数（information_schema.TABLES.TABLE_ROWS 在 InnoDB 上是估算值，
        # 只用来给模型一个"这表大不大"的直觉，不参与任何计算）
        placeholders = ",".join(["%s"] * len(tables))
        cur.execute(
            f"""
            SELECT TABLE_NAME, TABLE_COMMENT, TABLE_ROWS
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN ({placeholders})
            """,
            (database, *tables),
        )
        table_rows = {r["TABLE_NAME"]: r for r in cur.fetchall()}

        cur.execute(
            f"""
            SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY,
                   COLUMN_COMMENT, COLUMN_DEFAULT
            FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN ({placeholders})
            ORDER BY TABLE_NAME, ORDINAL_POSITION
            """,
            (database, *tables),
        )
        columns_by_table: dict[str, list[ColumnInfo]] = {}
        for r in cur.fetchall():
            columns_by_table.setdefault(r["TABLE_NAME"], []).append(
                ColumnInfo(
                    name=r["COLUMN_NAME"],
                    type=r["COLUMN_TYPE"],
                    nullable=r["IS_NULLABLE"] == "YES",
                    key=r["COLUMN_KEY"] or "",
                    comment=(r["COLUMN_COMMENT"] or "").strip(),
                    default=r["COLUMN_DEFAULT"],
                )
            )

    result: list[TableInfo] = []
    for name in tables:
        meta = table_rows.get(name)
        if meta is None:
            # 表不存在时**大声报错**而不是跳过：静默跳过会让人以为知识库是全的
            raise RuntimeError(f"表 {name} 在 {database} 里不存在，请检查 CORE_TABLES")
        estimate = meta["TABLE_ROWS"]
        if estimate is None or estimate < EXACT_COUNT_THRESHOLD:
            row_count = _exact_row_count(conn, name)
        else:
            row_count = estimate
        result.append(
            TableInfo(
                name=name,
                comment=(meta["TABLE_COMMENT"] or "").strip(),
                columns=columns_by_table.get(name, []),
                row_count=row_count,
            )
        )
    return result


def extract_field_values(conn, max_per_column: int = 500) -> list[FieldValue]:
    """抽字段的真实取值 + 手工整理的枚举字典。

    为什么要限量：``shop_goods.name`` 这类高基数字段在生产库上可能有几十万行，
    全抽出来既慢又没意义（用户不会去问第 87 万个商品）。取前 N 个足够覆盖
    "常见取值能被检索到"这个目标——这是个**召回率换成本**的取舍，值得写清楚。
    """
    values: list[FieldValue] = []

    # ① 手工字典：状态码 → 中文
    for table, column, value, label in ENUM_VALUES:
        values.append(
            FieldValue(table=table, column=column, value=value, label=label, extra={"source": "enum"})
        )

    # ② 从库里现抽的真实取值
    with conn.cursor() as cur:
        for table, column in VALUE_COLUMNS:
            # 表名/字段名来自本模块常量，不是外部输入；仍然用反引号包住以防关键字冲突
            cur.execute(
                f"SELECT DISTINCT `{column}` AS v FROM `{table}` "
                f"WHERE `{column}` IS NOT NULL AND `{column}` <> '' LIMIT {int(max_per_column)}"
            )
            seen: set[str] = set()
            for row in cur.fetchall():
                raw = str(row["v"]).strip()
                if not raw:
                    continue
                # keywords 是逗号分隔的多值字段，拆开单独索引，否则整串只算一个"值"
                pieces = [p.strip() for p in raw.split(",")] if column == "keywords" else [raw]
                for piece in pieces:
                    if not piece or piece in seen:
                        continue
                    seen.add(piece)
                    values.append(
                        FieldValue(table=table, column=column, value=piece, extra={"source": "db"})
                    )
    return values


def save_snapshot(tables: list[TableInfo], path: Path) -> None:
    """把抽取结果落成 JSON 快照，便于 diff 与离线重建。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [t.to_dict() for t in tables]
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("表结构快照已写入 %s（%d 张表）", path, len(tables))


def load_snapshot(path: Path) -> list[TableInfo]:
    """读回 JSON 快照。建索引时不连库也能跑。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    tables: list[TableInfo] = []
    for item in raw:
        cols = [ColumnInfo(**c) for c in item.get("columns", [])]
        tables.append(
            TableInfo(
                name=item["name"],
                comment=item.get("comment", ""),
                columns=cols,
                row_count=item.get("row_count"),
            )
        )
    return tables
