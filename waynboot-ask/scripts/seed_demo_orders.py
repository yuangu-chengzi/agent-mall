"""造演示订单数据。

## 为什么要造

上游 SQL 自带的演示数据只有 5 笔订单、2 个会员，任何"按月趋势""品类排行"
的问题都答不出有意义的数字——而**问数服务最需要被验证的恰恰是"答案对不对"**。
数据太少的话，模型答错了你都不知道。

## 三条设计约束

1. **可撤销**。所有生成的行都带标记，``--clean`` 能一键删干净，不留垃圾：
   - 订单号前缀 ``DM``；会员手机号前缀 ``13900``；评价内容前缀 ``[演示]``
2. **可复现**。随机数用固定种子，同样的参数跑两次结果一样——
   否则"用手工 SQL 核对答案"这件事没法重复。
3. **像真的**。状态分布、履约时间、退款比例、金额区间都按电商的常见形态来，
   而不是均匀随机（均匀随机的数据会让"退款率最高的品类"这类问题失去区分度）。

跑法：
    .venv/Scripts/python.exe scripts/seed_demo_orders.py            # 造数据
    .venv/Scripts/python.exe scripts/seed_demo_orders.py --clean    # 删干净
"""

from __future__ import annotations

import argparse
import logging
import random
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings  # noqa: E402
from app.kb.extractor import connect  # noqa: E402

logger = logging.getLogger("seed")

# --- 标记常量 ---
#
# ⚠️ 删除条件一律用**主键区间**，不要用 LIKE 匹配字符串。
#
# 这里踩过一次真实的坑：最早 ``--clean`` 用 ``mobile LIKE '13900%'`` 认领数据，
# 而演示会员的手机号是 9 位（139000000），真实会员是 11 位（13900xxxxxx）——
# 前缀一模一样，结果**把一个真实会员（id=94）连着删了**。
# 那次损失很小（那个账号只有 4 张自动发的券，没有订单），但同类失误在别的表上
# 可能就是几百条订单。教训：**认领自己造的数据，要用自己完全掌控的维度**，
# 主键区间是这里唯一可靠的选择。
ORDER_SN_PREFIX = "DM"
COMMENT_PREFIX = "[演示]"
MEMBER_ID_BASE = 91000        # 91000 ~ 91059
ADDRESS_ID_BASE = 92000       # 92000 ~ 92059
COMMENT_ID_BASE = 93000       # 93000 ~ 93xxx
MEMBER_COUPON_ID_BASE = 96000  # 96000 ~ 96xxx
ORDER_ID_BASE = 910000        # 910001 ~ 910xxx

WINDOW_END_DT = datetime(2026, 9, 30, 23, 59, 59)

# 时间窗口：今天 2026-10-09，所以"上月"= 2026-09。
# 覆盖 2026-04 ~ 2026-09 共 6 个整月，够看月度趋势。
WINDOW_START = datetime(2026, 4, 1, 0, 0, 0)
WINDOW_END = datetime(2026, 9, 30, 23, 59, 59)

MEMBER_COUNT = 60
ORDER_COUNT = 400

# **非退款**状态的抽取权重。数字来自常见电商的粗略形态，不是精确统计。
# 关键是让"完成"占大头、让未支付占少数，这样比率类指标才有意义。
STATUS_WEIGHTS = {
    101: 4,    # 未支付
    102: 6,    # 未支付用户取消
    103: 4,    # 未支付超时取消
    201: 8,    # 已付款待发货
    301: 12,   # 已发货未确认
    401: 55,   # 确认收货（大头）
    402: 5,    # 系统自动确认
}
REFUND_STATUSES = (202, 203)   # 申请退款中 / 退款成功

# 一级类目 → 退款概率。
#
# **这里是故意的**：让"居家"这个大类目有显著更高的退款率，
# 这样「退款率最高的品类」才有一个**稳定、可验收**的答案。
#
# 第一版是"给退款状态加权重"的写法，结果验收时出问题：
# 小类目（服装只有 6 单）随机到 1 笔退款就是 16.67%，直接盖过大类目；
# 而大类目（居家 283 单）要 4.24%，样本大反而显得"退款少"。
# 这不是数据造得不对——**小样本比率天然不稳，真实分析里也会遇到**，
# 但作为"拿来核对答案"的演示数据，需要一个确定的结果。
# 所以改成按类目直接定退款概率，让大样本类目拿到高退款率。
#
# 顺带一提：真实业务里遇到小类目比率畸高，标准做法是**加最小样本量门槛**
# （比如订单数 < 20 的类目不参与排名），这条经验已写进指标 notes。
# 金额定得偏高（22%），是为了让居家在**两种退款率口径下都是第一名**：
# 只看"退款金额 ÷ 销售额"时，一笔小额订单就能把某个小类目顶到 30%+，
# 所以必须让大样本类目的优势足够大，结论才不会随口径切换而翻盘。
CATEGORY_REFUND_RATE = {
    1005000: 0.22,   # 居家（家具/床品/被枕等，物流破损多，符合常识）
}
DEFAULT_REFUND_RATE = 0.03

PROVINCES = [
    ("广东省", "深圳市", "南山区", "518000"),
    ("广东省", "广州市", "天河区", "510000"),
    ("浙江省", "杭州市", "西湖区", "310000"),
    ("江苏省", "南京市", "鼓楼区", "210000"),
    ("北京市", "北京市", "朝阳区", "100000"),
    ("上海市", "上海市", "浦东新区", "200000"),
    ("四川省", "成都市", "武侯区", "610000"),
    ("湖北省", "武汉市", "洪山区", "430000"),
    ("陕西省", "西安市", "雁塔区", "710000"),
    ("福建省", "厦门市", "思明区", "361000"),
]

GOOD_COMMENTS = [
    "质量很好，和描述一致，物流也快。",
    "用了几天，手感舒服，做工细。",
    "包装严实，没有磕碰，满意的一次购物。",
    "性价比高，会回购。",
    "颜色和图片一样，家里人都说好看。",
]
BAD_COMMENTS = [
    "收到有磕碰，联系客服处理中。",
    "实物和图片有点色差，一般般。",
    "物流太慢了，等了一周多。",
]


def _executemany(cur, sql: str, rows: list[tuple]) -> int:
    if not rows:
        return 0
    cur.executemany(sql, rows)
    return len(rows)


def _id_range(base: int, span: int) -> str:
    return f"BETWEEN {base} AND {base + span}"


def clean(conn) -> None:
    """按**主键区间**删掉上次生成的数据。**顺序很重要**：先删子表再删主表。

    订单相关的子表没有固定的自增 id（它们跟着 order_id 走），所以先框出订单 id
    区间，再用 ``order_id BETWEEN`` 删子表。
    """
    cur = conn.cursor()
    order_range = _id_range(ORDER_ID_BASE + 1, ORDER_COUNT + 10)

    deleted: dict[str, int] = {}
    for table in (
        "shop_order_goods",
        "shop_order_status_log",
        "shop_payment_flow",
        "shop_payment_refund_flow",
        "shop_order_activity_relation",
    ):
        cur.execute(f"DELETE FROM {table} WHERE order_id {order_range}")
        deleted[table] = cur.rowcount

    cur.execute(f"DELETE FROM shop_order WHERE id {order_range}")
    deleted["shop_order"] = cur.rowcount
    cur.execute(f"DELETE FROM shop_member WHERE id {_id_range(MEMBER_ID_BASE, MEMBER_COUNT + 10)}")
    deleted["shop_member"] = cur.rowcount
    cur.execute(f"DELETE FROM shop_address WHERE id {_id_range(ADDRESS_ID_BASE, MEMBER_COUNT + 10)}")
    deleted["shop_address"] = cur.rowcount
    cur.execute(f"DELETE FROM shop_comment WHERE id {_id_range(COMMENT_ID_BASE, 5000)}")
    deleted["shop_comment"] = cur.rowcount
    cur.execute(f"DELETE FROM shop_member_coupon WHERE id {_id_range(MEMBER_COUPON_ID_BASE, 5000)}")
    deleted["shop_member_coupon"] = cur.rowcount
    conn.commit()

    print("已清理演示数据（按主键区间认领，不碰任何真实数据）：")
    for table, count in deleted.items():
        print(f"   {table:32s} -{count}")
    print("   （订单相关表是 0 也正常：上次可能没造过）")


def load_reference_data(conn):
    """读商品、SKU、类目。演示订单必须挂在**真实存在的商品**上，
    否则"按品类统计"会因为 join 不上而少算。"""
    cur = conn.cursor()
    cur.execute("""
        SELECT g.id, g.name, g.goods_sn, g.category_id, g.retail_price, g.pic_url, g.unit,
               COALESCE(pc.id, c.id) AS l1_id, COALESCE(pc.name, c.name) AS l1_name
        FROM shop_goods g
        JOIN shop_category c ON g.category_id = c.id
        LEFT JOIN shop_category pc ON (c.level = 'L2' AND c.pid = pc.id)
        WHERE g.del_flag = 0 AND g.is_on_sale = 1
    """)
    goods = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT id, goods_id, specifications, price, number FROM shop_goods_product WHERE del_flag = 0")
    skus_by_goods: dict[int, list[dict]] = {}
    for r in cur.fetchall():
        skus_by_goods.setdefault(r["goods_id"], []).append(dict(r))
    return goods, skus_by_goods


def fetch_valid_password_hash(cur) -> str:
    """借一个**真实存在**的会员密文来用。

    为什么不能把 ``password`` 留空：mall 的手机验证码登录走的是
    ``loginService.login(mobile, SysConstants.DEFAULT_PASSWORD)``——
    它拿默认密码 ``123456`` 去和**库里的密文**做 BCrypt 比对；
    密文为空时 ``validatePassword`` 直接抛 5102「用户账号或密码错误」。

    第一版演示会员的 ``password`` 写的是空串，结果 **60 个会员一个都登不进去**。
    症状还很误导：报的是"账号或密码错误"，看起来像会员不存在。
    这个坑直到跑前端契约冒烟（它需要第二个账号验 A19 越权）才暴露。

    复用别人的密文是安全的：BCrypt 每条自带盐，但**同一个明文的不同密文都能通过校验**，
    而这些演示会员本来就共用同一个默认密码。

    库里一个有效密文都没有时返回空串（宁可造出登不进去的会员，
    也不要凭空编一个哈希——编出来的那个一定过不了校验）。
    """
    cur.execute(
        "SELECT password FROM shop_member WHERE password IS NOT NULL AND password <> '' LIMIT 1"
    )
    row = cur.fetchone()
    return row["password"] if row else ""


def seed(conn, seed_value: int = 20261009) -> dict[str, int]:
    rng = random.Random(seed_value)
    cur = conn.cursor()
    counts: dict[str, int] = {}

    default_password_hash = fetch_valid_password_hash(cur)
    if not default_password_hash:
        logger.warning("库里没有可借用的密文，演示会员将无法通过手机验证码登录")

    goods, skus_by_goods = load_reference_data(conn)
    if not goods:
        raise RuntimeError("商品表里没有上架商品，先跑 scripts/seed_demo_goods.py")
    # 只保留有 SKU 的商品：订单商品行的 product_id 需要有真实来源
    goods = [g for g in goods if skus_by_goods.get(g["id"])]
    logger.info("可用商品 %d 个", len(goods))

    # 按一级类目把商品分组。**每笔订单只从一个类目里选商品**——这是个刻意的约束，
    # 为的是消掉一个真实的分析口径难题：
    # 一笔订单里既有"毛巾"又有"被芯"时，"这笔订单属于哪个品类"就没有唯一答案了。
    # 生成端按第一个商品算、SQL 端按全部商品行算，两边结果必然对不上。
    # 真实业务里这是要跟业务方掰扯清楚的口径问题；演示数据里直接绕开它。
    goods_by_l1: dict[int, list[dict]] = {}
    for g in goods:
        goods_by_l1.setdefault(g["l1_id"], []).append(g)
    l1_ids = list(goods_by_l1.keys())
    l1_weights = [len(goods_by_l1[i]) for i in l1_ids]

    # ---------- 会员 ----------
    members = []
    for i in range(MEMBER_COUNT):
        mid = MEMBER_ID_BASE + i
        gender = rng.choice([1, 2])
        created = WINDOW_START - timedelta(days=rng.randint(0, 400))
        members.append((
            mid, default_password_hash, gender, datetime(1990 + i % 20, 1 + i % 12, 1 + i % 28),
            f"demo{i}@example.com", WINDOW_END, "127.0.0.1",
            rng.choices([0, 1, 2], weights=[70, 22, 8])[0],
            f"演示用户{i:02d}", f"13900{i:06d}", "", "", "",
            0, created, created,
        ))
    counts["shop_member"] = _executemany(cur, """
        INSERT INTO shop_member
        (id, password, gender, birthday, email, last_login_time, last_login_ip,
         user_level, nickname, mobile, avatar, weixin_openid, session_key,
         status, create_time, update_time)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, members)

    # ---------- 收货地址 ----------
    addresses = []
    for i, m in enumerate(members):
        aid = ADDRESS_ID_BASE + i
        province, city, county, code = rng.choice(PROVINCES)
        addresses.append((
            aid, f"演示{i:02d}", m[0], province, city, county,
            f"{rng.randint(1, 200)}号{rng.randint(1, 30)}栋{rng.randint(101, 2500)}室",
            code, code, m[9], 1, WINDOW_START, WINDOW_START,
        ))
    counts["shop_address"] = _executemany(cur, """
        INSERT INTO shop_address
        (id, name, member_id, province, city, county, address_detail, area_code,
         postal_code, tel, is_default, create_time, update_time)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, addresses)

    # ---------- 优惠券持有 ----------
    cur.execute("SELECT id, title, discount, min FROM shop_coupon WHERE del_flag = 0")
    coupons = [dict(r) for r in cur.fetchall()]
    member_coupons = []
    mc_id = MEMBER_COUPON_ID_BASE
    for m in members:
        for c in rng.sample(coupons, min(3, len(coupons))):
            use_status = rng.choices([0, 1, 2], weights=[45, 35, 20])[0]
            member_coupons.append((
                mc_id, m[0], c["title"], c["id"], c["discount"], c["min"],
                WINDOW_END + timedelta(days=30),
                use_status,
                WINDOW_START + timedelta(days=rng.randint(0, 170)) if use_status == 1 else None,
                None, WINDOW_START, WINDOW_START,
            ))
            mc_id += 1
    counts["shop_member_coupon"] = _executemany(cur, """
        INSERT INTO shop_member_coupon
        (id, user_id, title, coupon_id, discount, min, expire_time, use_status,
         used_time, order_id, create_time, update_time)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, member_coupons)

    # ---------- 订单 ----------
    #
    # 分两步生成，**不是**为了代码好看，是因为一步做不到：
    #
    # 退款率要按类目"定量分配"（居家必须明显高于其他类目），
    # 但某张单属于哪个类目要等商品选完才知道。所以先造出所有订单草稿，
    # 按类目分组、算好每类该有几笔退款、随机指派到具体订单，最后再落库。
    #
    # 为什么不用"每单独立掷骰子"（先前的写法）：小类目只有 5~25 单，
    # 掷出 1 笔退款就是 20%，轻轻松松盖过 293 单的大类目。
    # 演示数据要的是**确定的、可核算的答案**，随机波动会把验收变成猜谜。
    status_pool = list(STATUS_WEIGHTS.keys())
    status_weights = list(STATUS_WEIGHTS.values())
    window_seconds = int((WINDOW_END - WINDOW_START).total_seconds())

    drafts: list[dict] = []
    order_id = ORDER_ID_BASE
    for seq in range(ORDER_COUNT):
        order_id += 1
        member = rng.choice(members)
        address = addresses[member[0] - MEMBER_ID_BASE]
        created = WINDOW_START + timedelta(seconds=rng.randint(0, window_seconds))

        # 先按商品数量加权挑一个一级类目，再**只从这个类目里**挑商品
        l1_id = rng.choices(l1_ids, weights=l1_weights)[0]
        pool = goods_by_l1[l1_id]
        picks = rng.sample(pool, min(rng.choices([1, 2, 3], weights=[68, 24, 8])[0], len(pool)))
        lines = []
        goods_price = Decimal("0.00")
        for g in picks:
            sku = rng.choice(skus_by_goods[g["id"]])
            qty = rng.choices([1, 2, 3, 4], weights=[70, 18, 9, 3])[0]
            price = Decimal(str(sku["price"] or g["retail_price"] or 99))
            goods_price += price * qty
            lines.append((g, sku, qty, price))

        freight = Decimal("0.00") if goods_price >= 199 else Decimal("12.00")
        coupon_price = Decimal("0.00")
        if coupons and rng.random() < 0.35:
            usable = [c for c in coupons if Decimal(str(c["min"])) <= goods_price]
            if usable:
                coupon_price = Decimal(str(rng.choice(usable)["discount"]))
        order_price = goods_price + freight - coupon_price
        if order_price < Decimal("0.01"):
            order_price = Decimal("0.01")

        drafts.append({
            "order_id": order_id,
            "seq": seq,
            "member": member,
            "address": address,
            "created": created,
            "order_sn": f"{ORDER_SN_PREFIX}{created:%Y%m%d}{seq:05d}",
            "lines": lines,
            "goods_price": goods_price,
            "freight": freight,
            "coupon_price": coupon_price,
            "order_price": order_price,
            "actual_price": order_price,
            "l1_id": picks[0]["l1_id"],
            "l1_name": picks[0]["l1_name"],
            "status": None,
        })

    # ---- 按类目分配退款名额 ----
    by_category: dict[str, list[dict]] = {}
    for d in drafts:
        by_category.setdefault(d["l1_name"], []).append(d)

    for cat_name, group in by_category.items():
        cat_id = group[0]["l1_id"]
        rate = CATEGORY_REFUND_RATE.get(cat_id, DEFAULT_REFUND_RATE)
        quota = round(len(group) * rate)
        # 名额是"取整后"的确定值，不再掷骰子——这样换个随机种子，
        # "哪个类目退款率最高"的结论也不会翻盘
        refunded = rng.sample(group, quota)
        refunded_ids = {d["order_id"] for d in refunded}
        for d in group:
            if d["order_id"] in refunded_ids:
                d["status"] = rng.choice(REFUND_STATUSES)
            else:
                # 退款单已抽走，剩下的从非退款状态里选
                d["status"] = rng.choices(status_pool, weights=status_weights)[0]

    orders, order_goods, status_logs, payments, refunds = [], [], [], [], []
    paid_total = Decimal("0.00")
    status_counts: dict[int, int] = {}

    for d in drafts:
        order_id = d["order_id"]
        member = d["member"]
        address = d["address"]
        created = d["created"]
        order_sn = d["order_sn"]
        lines = d["lines"]
        goods_price = d["goods_price"]
        freight = d["freight"]
        coupon_price = d["coupon_price"]
        order_price = d["order_price"]
        actual_price = d["actual_price"]
        status = d["status"]
        status_counts[status] = status_counts.get(status, 0) + 1

        is_paid = status not in (101, 102, 103)
        pay_time = created + timedelta(minutes=rng.randint(1, 180)) if is_paid else None
        ship_time = None
        confirm_time = None
        end_time = None
        refund_status, refund_amount, refund_time, refund_content = 0, Decimal("0.00"), None, None

        if status in (301, 401, 402):
            ship_time = pay_time + timedelta(hours=rng.randint(3, 72))
        if status in (401, 402):
            confirm_time = ship_time + timedelta(days=rng.randint(1, 12))
            end_time = confirm_time
        if status == 102:
            end_time = created + timedelta(hours=rng.randint(1, 20))
        if status == 103:
            end_time = created + timedelta(hours=24)
        if status == 202:
            refund_status = 1
            refund_time = pay_time + timedelta(days=rng.randint(0, 5))
            refund_content = rng.choice(["不喜欢", "拍错了", "物流太慢", "有破损"])
        if status == 203:
            refund_status = 2
            refund_amount = actual_price
            refund_time = pay_time + timedelta(days=rng.randint(1, 7))
            refund_content = rng.choice(["质量问题", "与描述不符", "七天无理由", "物流破损"])

        orders.append((
            order_id, member[0], order_sn, status,
            0 if refund_status == 0 else 3,
            member[8], member[9], f"{address[3]}{address[4]}{address[5]}{address[6]}", "",
            goods_price, freight, coupon_price, order_price, actual_price,
            f"DEMOPAY{order_id}" if is_paid else None, pay_time,
            rng.choice([1, 2]) if is_paid else None,
            f"SF{order_id}" if ship_time else None, "顺丰速运" if ship_time else None, ship_time,
            refund_status, refund_amount, None, refund_content, refund_time,
            confirm_time, 0, end_time, created, created, 0,
        ))
        if is_paid:
            paid_total += actual_price

        for g, sku, qty, price in lines:
            order_goods.append((
                order_id, g["id"], g["name"], g["goods_sn"], sku["id"], qty, price,
                sku["specifications"] or "[]", g["pic_url"] or "", 0, created, created, 0,
            ))

        # 状态流转日志：把这条订单实际走过的路记全
        path = [101]
        if is_paid:
            path.append(201)
        if status in (301, 401, 402):
            path.append(301)
        if status in (401, 402):
            path.append(status)
        if status in (102, 103):
            path.append(status)
        if status in (202, 203):
            path.append(status)
        log_time = created
        for i in range(1, len(path)):
            log_time = log_time + timedelta(minutes=rng.randint(5, 600))
            if log_time > WINDOW_END:
                log_time = WINDOW_END
            status_logs.append((
                order_id, order_sn, path[i - 1], path[i],
                "ORDER_FLOW", "SYSTEM" if path[i] in (103, 402) else "USER", "demo",
                1, None, None, log_time, log_time,
            ))

        if is_paid and pay_time:
            payments.append((
                f"demo:{order_sn}", order_id, order_sn, f"DEMOPAY{order_id}",
                "wechat" if rng.random() < 0.7 else "alipay", actual_price, 1,
                pay_time, pay_time,
            ))
        if status in REFUND_STATUSES:
            # 退款流水只在**退款成功**（203）时生成——202 是"申请中"，
            # 钱还没退出去，记流水会与"退款金额"口径打架
            if status == 203:
                refunds.append((
                    f"demorefund:{order_sn}", order_id, order_sn, f"DEMOREF{order_id}",
                    "wechat", refund_amount, 2, refund_time, refund_time,
                ))

    counts["shop_order"] = _executemany(cur, """
        INSERT INTO shop_order
        (id, user_id, order_sn, order_status, aftersale_status, consignee, mobile, address, message,
         goods_price, freight_price, coupon_price, order_price, actual_price,
         pay_id, pay_time, pay_type, ship_sn, ship_channel, ship_time,
         refund_status, refund_amount, refund_type, refund_content, refund_time,
         confirm_time, comments, order_end_time, create_time, update_time, del_flag)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, orders)

    counts["shop_order_goods"] = _executemany(cur, """
        INSERT INTO shop_order_goods
        (order_id, goods_id, goods_name, goods_sn, product_id, number, price,
         specifications, pic_url, comment, create_time, update_time, del_flag)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, order_goods)

    counts["shop_order_status_log"] = _executemany(cur, """
        INSERT INTO shop_order_status_log
        (order_id, order_sn, source_status, target_status, change_type, operator_type,
         operator_id, success, fail_reason, remark, create_time, update_time)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, status_logs)

    counts["shop_payment_flow"] = _executemany(cur, """
        INSERT INTO shop_payment_flow
        (flow_key, order_id, order_sn, pay_id, pay_channel, pay_amount, status, create_time, update_time)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, payments)

    counts["shop_payment_refund_flow"] = _executemany(cur, """
        INSERT INTO shop_payment_refund_flow
        (refund_key, order_id, order_sn, refund_id, refund_channel, refund_amount, status, create_time, update_time)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, refunds)

    # ---------- 评价 ----------
    # 好评占多数（真实电商的常态），差评集中在少数订单上
    comments = []
    comment_id = COMMENT_ID_BASE
    confirmed_ids = [
        (o[0], o[1]) for o in orders if o[3] in (401, 402)
    ]
    for oid, uid in rng.sample(confirmed_ids, int(len(confirmed_ids) * 0.55)):
        cur.execute("SELECT goods_id FROM shop_order_goods WHERE order_id = %s LIMIT 1", (oid,))
        row = cur.fetchone()
        if not row:
            continue
        good = rng.random() < 0.82
        star = rng.choice([5, 4]) if good else rng.choice([1, 2, 3])
        content = COMMENT_PREFIX + rng.choice(GOOD_COMMENTS if good else BAD_COMMENTS)
        created = WINDOW_START + timedelta(seconds=rng.randint(0, window_seconds))
        comments.append((comment_id, row["goods_id"], 0, "", content, "", uid, 0, "[]", star, created, created, 0))
        comment_id += 1
    counts["shop_comment"] = _executemany(cur, """
        INSERT INTO shop_comment
        (id, value_id, type, avatar, content, admin_content, user_id,
         has_picture, pic_urls, star, create_time, update_time, del_flag)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, comments)

    # ---------- 回写商品累计销量 ----------
    # 让 shop_goods.actual_sales 与订单口径大致对得上。
    # 注意：指标定义里明确说了"分析要用订单口径现算，不要用 actual_sales"，
    # 这里回写只是为了让商品详情页显示的数字不至于离谱。
    cur.execute(f"""
        UPDATE shop_goods g
        SET g.actual_sales = (
            SELECT COALESCE(SUM(og.number), 0)
            FROM shop_order_goods og
            JOIN shop_order o ON og.order_id = o.id
            WHERE og.goods_id = g.id AND og.del_flag = 0 AND o.del_flag = 0
              AND o.order_status IN (201,202,203,301,401,402)
        )
        WHERE g.id IN (SELECT DISTINCT goods_id FROM shop_order_goods)
    """)
    counts["goods_actual_sales_updated"] = cur.rowcount

    conn.commit()

    print(f"\n生成的订单状态分布（共 {ORDER_COUNT} 笔，成交总额 {paid_total} 元）：")
    for s in sorted(status_counts):
        print(f"   {s}  {status_counts[s]:>4} 笔")

    # 直接从库里读回来核对，而不是打印内存里的计数——**内存里的数已经是"以为对的"，
    # 只有从库里查回来的才是"真的写进去了"**。这里还有个具体的坑：
    # 订单表 join 订单商品表会按商品行数放大，所以必须 COUNT(DISTINCT o.id)，
    # 否则"支付数"会凭空多出一截（先前打印的 358 笔就是这么来的）。
    print("\n按一级类目的退款情况（回查数据库，COUNT DISTINCT 订单）")
    print("—— 用来验收「退款率最高的品类」：")
    cur.execute("""
        SELECT COALESCE(pc.name, c.name) AS l1,
               COUNT(DISTINCT CASE WHEN o.order_status IN (202,203) THEN o.id END) AS refunded,
               COUNT(DISTINCT CASE WHEN o.order_status IN (201,202,203,301,401,402) THEN o.id END) AS paid
        FROM shop_order o
        JOIN shop_order_goods og ON og.order_id = o.id AND og.del_flag = 0
        JOIN shop_goods g ON og.goods_id = g.id
        JOIN shop_category c ON g.category_id = c.id
        LEFT JOIN shop_category pc ON (c.level = 'L2' AND c.pid = pc.id)
        WHERE o.del_flag = 0 AND o.order_sn LIKE %s
        GROUP BY l1
        ORDER BY refunded / NULLIF(paid, 0) DESC
    """, (f"{ORDER_SN_PREFIX}%",))
    for r in cur.fetchall():
        rate = (r["refunded"] / r["paid"]) if r["paid"] else 0
        print(f"   {r['l1']:<8} 退款 {r['refunded']:>3} / 支付 {r['paid']:>3} = {rate:6.2%}")
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description="造/删演示订单数据")
    parser.add_argument("--clean", action="store_true", help="只删除演示数据，不生成")
    parser.add_argument("--seed", type=int, default=20261009, help="随机种子（固定种子=结果可复现）")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")
    settings = get_settings()
    conn = connect(settings)
    try:
        if args.clean:
            clean(conn)
            return 0
        # 先生成前先清一遍，保证脚本可重复执行（幂等）
        clean(conn)
        print()
        counts = seed(conn, args.seed)
        print("\n写入结果：")
        for table, count in counts.items():
            print(f"   {table:32s} +{count}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
