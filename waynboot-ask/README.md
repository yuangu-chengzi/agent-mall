# waynboot-ask · 电商问数

自然语言 → 多路召回 → SQL 生成 → 校验 → 执行。跑在 **waynboot-mall 的真实库**（`wayn_shop`）上。

> 这是 `waynboot-agent`（客服 Agent）的**姊妹服务**，独立进程、独立 venv、独立端口。
> 学习用的教程对照表在 [docs/CHAPTER_MAP.md](docs/CHAPTER_MAP.md)。

---

## 它解决什么问题

业务同学不会写 SQL，数据同学记不住 41 张表的结构。把问题直接丢给大模型，
典型翻车姿势是：**表选错、字段选错、指标口径理解错**。

所以链路是这样的：

```
用户提问
   │
   ├─► 向量召回（Qdrant）  ── 该查哪几张表、该套哪个指标
   ├─► 全文召回（ES）      ── 用户提到的"茶具""广东省"是哪个字段的哪个值
   │
   ├─► 上下文组装 ── 口径基石 + 命中指标（含标准 SQL）+ 表结构 + 字段取值
   │
   ├─► LLM 生成 SQL
   ├─► 守卫校验（白名单 / 只读 / 补 LIMIT）── 不通过就带着错误原因重写
   ├─► 执行（会话级超时熔断）
   └─► LLM 组织结论
```

**每一步都发生在一个 LangGraph 状态机里**，因为流程里有环（生成→校验→执行，
失败要带着原因回去重写）。图的形状见 [app/nl2sql/graph.py](app/nl2sql/graph.py)。

---

## 快速开始

### 1. 前置中间件

| 组件 | 地址 | 启动方式 |
|---|---|---|
| MySQL | 3306 | 你本来的 |
| **Qdrant** | 6333 | `D:\qdrant\bin\qdrant.exe`（工作目录设 `D:\qdrant`） |
| **Elasticsearch** | 9200 | `D:\elasticsearch\es\elasticsearch-7.17.29\bin\elasticsearch.bat` |

Qdrant 是本项目新增的，Windows 单文件版，不需要 Docker。
首次运行会在工作目录生成 `storage/`。

### 2. 配置

```bash
cp .env.example .env
```

真密钥**不用**写进 `.env`——`app/config.py` 会自动回退到既有的两处：

- MySQL 口令 → 仓库根目录 `local-env.bat`
- Embedding Key → `waynboot-agent/.env` 的 `AGENT_EMBEDDING_API_KEY`
- LLM Key → 环境变量 `DEEPSEEK_API_KEY`

**真密钥只存一处**，不复制第二份（复制必然漂移）。

### 3. 建知识库

```bash
.venv/Scripts/python.exe scripts/build_knowledge_base.py
```

约 3 秒。产出：Qdrant 27 个向量（16 张表 + 11 个指标）、ES 443 篇文档（字段取值 + 状态码字典）。
加 `--refresh` 会重新从 `information_schema` 抽表结构（改了库结构时用）。

### 4. 造演示数据（可选，但强烈建议）

上游 SQL 自带的演示数据只有 **5 笔订单、2 个会员**，任何"按月趋势""品类排行"
的问题都答不出有意义的数字。

```bash
.venv/Scripts/python.exe scripts/seed_demo_orders.py          # 造
.venv/Scripts/python.exe scripts/seed_demo_orders.py --clean  # 删干净
```

产出：400 笔订单（跨 2026-04 ~ 2026-09）、60 个会员、560+ 订单商品行、
900+ 状态流转日志、340+ 支付流水、120+ 评价。

**可撤销**：删除条件一律用主键区间，不会碰任何真实数据。

### 5. 起服务

```bash
.venv/Scripts/python.exe -m uvicorn app.main:app --port 8400
```

浏览器打开 <http://localhost:8400> —— 有个自测页，能把召回结果和生成的 SQL 都摊开看。

---

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/ask` | 问数主入口，`{"question": "上个月销售额是多少"}` |
| GET | `/api/health` | 依赖探活（MySQL / Qdrant / ES / 两个 key） |
| GET | `/api/metrics` | 列出全部 11 个指标口径 |
| GET | `/` | 自测页 |

响应里**一定带上** `sql`、`recall`、`notes`——问数系统最怕"答案看着像对的"，
把推算过程摊开，用户才能自己核对。

---

## 命令速查

```bash
# 跑测试（52 项，不联网、不连库）
.venv/Scripts/python.exe -m pytest -q

# 命令行问数（比起服务再 curl 快，调提示词时用它）
.venv/Scripts/python.exe scripts/ask.py "上个月销售额是多少"

# 端到端验收：拿独立手写的标准答案跟模型回答对
.venv/Scripts/python.exe scripts/verify_answers.py

# 逐个执行 11 个指标 SQL，确认口径定义能跑通
.venv/Scripts/python.exe scripts/verify_metrics.py

# 改了口径之后重新生成文档
.venv/Scripts/python.exe scripts/gen_metrics_doc.py
```

---

## 目录结构

```
waynboot-ask/
├── app/
│   ├── config.py           配置（含"真密钥只存一处"的回退链）
│   ├── db.py               只读 MySQL 执行器 + SQL 守卫 ← 最该读的一个文件
│   ├── embedding.py        硅基流动 bge-m3（含离线替身 HashEmbedding）
│   ├── stores.py           Qdrant + Elasticsearch 封装
│   ├── container.py        依赖装配（启动时就能发现配错）
│   ├── api.py              HTTP 接口
│   ├── main.py             入口 + 自测页
│   ├── kb/                 元数据知识库
│   │   ├── models.py         表/字段/指标/取值的数据模型
│   │   ├── extractor.py      从 information_schema 抽 + 状态码字典
│   │   ├── questions.py      "每张表能回答什么问题" ← 召回质量的关键
│   │   ├── metrics.py        11 个指标口径 ← 业务知识的集中地
│   │   └── builder.py        建库编排
│   ├── retrieval/          多路召回
│   │   ├── recall.py         三路召回 + 合并规则
│   │   └── context.py        上下文组装（含"口径基石"）
│   └── nl2sql/             NL2SQL
│       ├── prompts.py        提示词
│       └── graph.py          LangGraph 状态机 ← 第二个该读的文件
├── scripts/                建库 / 造数 / 问数 / 验收
├── tests/                  52 项单元测试
└── docs/
    ├── CHAPTER_MAP.md      教程章节 ↔ 本项目文件（学习用，先看这个）
    ├── METRICS.md          指标口径（自动生成，别手工改）
    ├── METADATA.md         选表理由与建索引细节
    └── DECISIONS.md        设计决策与踩过的坑
```

---

## 验收结果

三个问题，标准答案用**独立手写**的 SQL 算（不复用指标定义，避免"用被测对象验证被测对象"）：

| 问题 | 结果 |
|---|---|
| 上个月销售额是多少 | ✅ 55,527.20 元，与标准答案一致 |
| 销量最高的 5 个商品 | ✅ Top5 完全一致 |
| 退款率最高的品类 | ✅ 居家 14.91%，与标准答案一致 |

跑 `scripts/verify_answers.py` 可复现。三项都是**第一次尝试**就通过。

---

## 召回质量

`scripts/eval_recall.py` 是召回的尺子：14 个问题、29 张必需表，报出每张缺表的**排名**
（"差一名"和"差十名"对应完全不同的改法）。

| 阶段 | 表召回率 | 完全通过 |
|---|---|---|
| 只有向量召回 + 指标补充表 | 26/29 = 89.7% | 11/14 |
| 加上 **join 图补桥**（[joins.py](app/kb/joins.py)） | **29/29 = 100%** | **14/14** |

三个失败原本全是缺 `shop_goods`——它和"退款率""品类"**在语义上就是不相关的**，
它的作用是当桥（订单商品 → 商品 → 类目），所以向量再强也召不回来。
解决办法不是更好的检索，而是**从注释自动推 join 图，再把断开的表按最短路连通**。

改召回的标准流程（别靠感觉）：

```bash
.venv/Scripts/python.exe scripts/eval_recall.py --save baseline.json   # 改之前存基线
# …… 改代码 ……
.venv/Scripts/python.exe scripts/eval_recall.py --diff baseline.json   # 只看通过数涨没涨
```

---

## 已知不足

诚实列出来，其中大部分是**故意留的 Phase 2 作业**（详见 [CHAPTER_MAP.md](docs/CHAPTER_MAP.md)）：

1. **向量召回是表级，不是字段级** —— 表进来了字段就都有，所以不影响正确性；
   影响的是"模型在 30 个字段里挑错"和提示词体积。（**注意：字段级召回解决不了缺表问题**，
   那条已经被 join 补桥解掉了，详见 CHAPTER_MAP 第三节的实验记录）
2. **SQL 守卫是正则**，不是 AST —— 不能正确处理字符串字面量里的注释符号。
3. **没有关键词抽取**（教程用 jieba）—— 长问题会失焦。
4. **没有 SSE 流式** —— 用户要等 5~10 秒才看到东西。
5. **没有前端工程** —— 只有一个自测页。
6. **没有权限控制** —— 任何人访问都能查全量数据。生产环境接进去之前必须加。
7. **join 图是启动时建一次的快照** —— 库结构变了要重启服务。
