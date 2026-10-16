# 工具调用（tool-call）流程样例

本目录是 `scripts/export_trace.py` 的产出，**直接从真实运行的 Agent 导出**，
不是手写的示意。每次运行都会覆盖，内容随时间/模型版本可能略有差异。

## 怎么生成的

```bash
# 前置：Redis(6379) + mall(82) 在跑；Agent 本身不用起（脚本自己装配图）
.venv/Scripts/python.exe scripts/export_trace.py

# 只跑某个场景
.venv/Scripts/python.exe scripts/export_trace.py --scenario B

# 真的执行写操作（默认停在确认卡片，不改任何数据）
.venv/Scripts/python.exe scripts/export_trace.py --with-write
```

脚本**不走 HTTP 接口**，而是直接调 LangGraph 的 `ainvoke`，然后翻 `state["messages"]`。
原因：`/api/chat` 的响应里只有最终答复，**工具的参数和返回值看不到**，
而这两样恰恰是"完整的工具调用流程"要展示的核心。

## 脱敏处理

| 项 | 处理 |
|---|---|
| 手机号 | 保留前 3 后 4（`138****0001`） |
| 收货人 / 详细地址 / 姓名 | 保留首字，其余打码 |
| 会话 ID 里的身份前缀 | 整体隐去（它是 `sha256(token)` 的前 16 位，虽不可逆但仍是凭证派生值） |
| 登录 token | **从不进入消息树**（它只在图的 config 里，不写入 state），所以天然不会出现 |
| 超长的工具返回 | 截断到 1400 字符并标注 |

> 订单号、商品名保留原样——它们是演示库里的数据，去掉反而看不懂流程。

## 四个场景

| 场景 | 展示什么 | 工具调用次数 |
|---|---|---|
| **A** — [本地工具 + 参数抽取](scenario-A.md) | 模型把自然语言里的数字**抽成工具参数**（`199.5*2+12`）；本地工具不依赖外部系统，是最干净的对照 | 2 |
| **B** — [跨系统工具链：订单 → 物流](scenario-B.md) | **多步链路**：第一次工具返回的订单号，被当作第二次工具的参数。这是 tool-call 与"单次函数调用"的分水岭 | 3 |
| **C** — [写操作 + 人工确认](scenario-C.md) | **决策与执行分离**：模型能决定"要退款"，但**执行不了**——图停在 interrupt，等用户确认。注意调用 `request_refund` 之后**没有工具返回**，因为工具根本没跑 | 3 |
| **D** — [缺信息就问，不替用户假设](scenario-D.md) | 修过一个真实缺陷之后补的回归样例：只说「帮我找商品」这种没有线索的话时，应当**反问**而不是猜 | 0 |

## 关于可重复性（踩过的坑）

场景 C 最早写成"自动确认"，结果**跑一次就把演示订单退掉了**——第二次跑拿到的是
"这笔已经退款中了"，演示材料变成一次性的。

现在默认**停在 interrupt 不执行写操作**：既展示了最重要的那个闸门，
又不改任何数据，可以无限次重跑。要演示完整的写入链路才加 `--with-write`，
此时会真的提交退款，需要先复位数据：

```sql
UPDATE shop_order SET order_status=201, aftersale_status=0, refund_status=0,
       refund_amount=0, refund_time=NULL, refund_content=NULL
 WHERE id = 900005;
DELETE FROM shop_order_status_log WHERE order_id = 900005 AND change_type = 'USER_REFUND';
```

（这条 SQL 反过来说明了这套设计的一个真实约束：**写操作的演示天然不可重复**，
因为它会改变世界。所以演示材料要么停在闸门前，要么准备好复位手段。）
