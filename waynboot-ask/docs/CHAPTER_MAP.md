# 章节对应表：教程 ↔ 本项目

这份表是给你（学习者）用的：**Phase 1 我写的脚手架**对应教程的哪一块，
以及**哪些地方我们和教程不一样、为什么**。不一样的地方就是你的 Phase 2 作业。

教程在线地址：`https://didilili.github.io/ai-agents-from-zero/#/实战项目-电商问数/0-前言`
配套源码：`didilili/shopkeeper-agent`（★436，MIT）

---

## 一、先看清两边最大的差别

`shopkeeper-agent` 跑在一个**专门为教学造的数仓**（`docker/mysql/dw.sql`）上，
元数据是**手写进一张 meta 库**的（`docker/mysql/meta.sql`）。
我们跑在**真实的 waynboot-mall 库**（`wayn_shop`，41 张表）上，元数据**从
`information_schema` 现抽**。

这个差别不是"谁更好"，而是**两种工程取舍**：

| | 教程（shopkeeper-agent） | 我们（waynboot-ask） |
|---|---|---|
| 元数据来源 | 手写 meta 库（表/字段/指标/字段-指标关系） | 从 `information_schema` 自动抽 + 手写指标 |
| 优点 | 元数据可以写得很丰富（业务别名、同义词、字段口径备注） | 库结构变了不用手工同步，注释现成可用 |
| 缺点 | 库结构改了要手工维护两份 | 只能拿到注释里有的信息，业务别名要靠人工补 |
| 适合 | 数仓场景（结构稳定、口径复杂） | 业务库场景（结构常变、注释比较全） |

**对我们的实际影响**：`wayn_shop` 的中文注释覆盖率高（494 个字段里 482 个有注释），
所以自动抽取这条路走得通。但**"业务别名"这一块我们缺**——用户说"营业额"能不能命中
"成交总额"，现在完全靠 `metrics.py` 里手写的 `aliases`。
这就是为什么 `aliases` 那几行看着很啰嗦，其实每个词都有用。

---

## 二、逐模块对应

教程的目录结构（`app/` 下按职责分层）：

| 教程模块 / 节点 | 我们对应的文件 | 状态 |
|---|---|---|
| `conf/app_config.yaml` `app/conf/app_config.py` | [app/config.py](../app/config.py) | ✅ 已实现（改用 `.env` + pydantic-settings） |
| `clients/qdrant_client_manager.py` | [app/stores.py](../app/stores.py) `VectorStore` | ✅ |
| `clients/es_client_manager.py` | [app/stores.py](../app/stores.py) `FullTextStore` | ✅ |
| `clients/mysql_client_manager.py` | [app/db.py](../app/db.py) `ReadOnlyDB` | ✅ **额外加了 SQL 守卫**（教程没有） |
| `clients/embedding_client_manager.py` | [app/embedding.py](../app/embedding.py) | ✅ 换成了硅基流动 API（教程用本地 TEI） |
| `models/` `entities/`（SQLAlchemy ORM） | [app/kb/models.py](../app/kb/models.py)（dataclass） | ⚠️ 简化为 dataclass，没上 ORM |
| `repositories/mysql/meta/` | [app/kb/extractor.py](../app/kb/extractor.py) | ⚠️ 改为从 `information_schema` 抽 |
| `repositories/qdrant/column_qdrant_repository.py` | [app/stores.py](../app/stores.py) | ⚠️ **我们索引的是"表"，他们索引的是"字段"** ← 见下节 |
| `repositories/qdrant/metric_qdrant_repository.py` | 同上（`kind="metric"`） | ✅ |
| `repositories/es/value_es_repository.py` | [app/stores.py](../app/stores.py) `FullTextStore` | ✅ |
| `scripts/build_meta_knowledge.py` | [scripts/build_knowledge_base.py](../scripts/build_knowledge_base.py) | ✅ |
| `services/meta_knowledge_service.py` | [app/kb/builder.py](../app/kb/builder.py) | ✅ |
| `services/query_service.py` | [app/nl2sql/graph.py](../app/nl2sql/graph.py) | ✅ |
| `api/routers/query_router.py` | [app/api.py](../app/api.py) | ⚠️ 没做 SSE 流式（见下） |
| `prompts/`（独立模板文件） | [app/nl2sql/prompts.py](../app/nl2sql/prompts.py) | ⚠️ 写成 Python 常量，没做成模板文件 |

### LangGraph 节点逐个对应

教程的图有 12 个节点，我们的有 6 个。**少的那些就是你的活**：

| 教程节点 | 我们 | 说明 |
|---|---|---|
| `extract_keywords`（jieba 抽关键词） | ❌ **没有** | 我们直接拿原始问题去检索。见作业 ① |
| `recall_column` | ❌ **没有** | 见下节"表级 vs 字段级" |
| `recall_metric` | ✅ [graph.py](../app/nl2sql/graph.py) `recall_node` | 合并在一个节点里 |
| `recall_value` | ✅ 同上 | 合并在一个节点里 |
| `filter_table` | ❌ **没有** | 我们没有"候选表太多需要二次过滤"的问题（只召回 5 张） |
| `filter_metric` | ❌ **没有** | 同上 |
| `merge_retrieved_info` | ✅ [recall.py](../app/retrieval/recall.py) `_dedupe` + 合并规则 | 合并逻辑在召回层，不在图里 |
| `add_extra_context` | ✅ [context.py](../app/retrieval/context.py) `FOUNDATION` | 我们把它做成了恒定上下文 |
| `generate_sql` | ✅ `generate_node` | |
| `validate_sql` | ✅ `validate_node` | 我们用正则守卫，教程用 LLM 校验 |
| `correct_sql` | ⚠️ **合并进了 `generate_node`** | 我们靠"把错误原因写回提示词"重试；教程是独立节点 |
| `run_sql` | ✅ `execute_node` | |

---

## 三、表级召回 vs 字段级召回（这一节的初版结论是错的，已订正）

**教程在字段级做向量召回**（`column_qdrant_repository`），**我们在表级做**。

我最初写这一节时的判断是：**字段级召回精度更高，应该改成字段级**。
**这个判断被实验推翻了**，过程值得完整记下来——它比结论有用。

### 实验：字段级到底有没有用

先用 `scripts/eval_recall.py` 跑基线（14 个问题，表级召回 top_k=5）：

```
表召回率：26/29 = 89.7%    完全通过：11/14
```

三个失败**全是同一张表 `shop_goods`**，排名分别是第 11、7、8 名。
注意 `shop_category` 都召回到了——缺的是链条中间那一环：

```
订单 → 订单商品 → [商品] → 类目
                     ↑ 这里断了
```

于是我的假设是："把 `shop_goods` 拆成字段级索引，`category_id 商品所属类目ID`
应该比整表卡片更贴近"品类"。**做了对照实验**：

| 索引文本 | "退款率最高的品类" 的相似度 |
|---|---|
| 【表级】`shop_goods` 整表卡片 | 0.4348 |
| 【字段级】`shop_goods.category_id 商品所属类目ID` | 0.4341 |

**没差别，是噪声。** 假设被推翻。

### 真正的原因

`shop_goods` 和"退款率最高的品类"**在语义上就是不相关的**。
它的相关性是**结构性的**——它是"订单商品"到"类目"之间的**桥**。
再好的向量模型也救不了，因为这不是检索问题，是**表关系**问题。

### 真正的解法：join 图补桥

`wayn_shop` **一个外键约束都没有**（ORM 项目的常态）。但注释把关系写出来了：

| 字段 | 注释 |
|---|---|
| `shop_order_goods.goods_id` | 商品表的商品ID |
| `shop_order_goods.order_id` | 订单表的订单ID |
| `shop_goods.category_id` | 商品所属类目ID |

**纯靠列名 + 注释就能推出 23 条关联**，再跑最短路：

```
shop_order_goods → shop_category 的最短路：
    ['shop_order_goods', 'shop_goods', 'shop_category']
                           ^^^^^^^^^^ 正是缺的那张
```

**所以作业 ① 换了。** 字段级召回仍然值得做，但它解决的不是这个问题
（它解决的是"表进来了、但模型挑错了字段"和提示词过大的问题），
优先级排在 join 图之后。

> **作业 ①（已实现，2026-10-09）**：从列名和注释**自动推 join 图**，
> 召回之后加一步"补桥"——把已召回的表按最短路连通，中间缺的表补进去。
>
> 代码在 [app/kb/joins.py](../app/kb/joins.py)（推断）和
> [recall.py](../app/retrieval/recall.py) 的「合并规则③」（补桥），
> 测试在 [tests/test_joins.py](../tests/test_joins.py)（22 项）。
>
> **验收结果**：`scripts/eval_recall.py --diff baseline.json`
> **26/29 → 29/29，11/14 → 14/14**，三个失败全部修复，无回退。
>
> ⚠️ 这块是 Claude 代写的（学习者表示独立写不出来）。**代价是这部分知识需要靠
> "讲出来"补回来**——见文末「自测题」。规则本身，以及当初为什么会推错，
> 都要能不看代码说清楚。

### 三条推断规则（逐级降级，顺序不能换）

| # | 规则 | 例子 | 为什么必须有这一级 |
|---|---|---|---|
| 前提 | 列名必须以 `_id` / `_pid` 结尾 | — | 不加这道闸，`shop_order.address`（文本）会推出假边 |
| ① | 精确匹配 `shop_<base>` | `goods_id` → `shop_goods` | **必须排第一**：后缀匹配会让 `goods_id` 同时命中 `shop_goods` 和 `shop_order_goods` |
| ② | 注释里的「XX表的」 | `user_id` → `shop_member` | 兜住命名对不上的：没有 `shop_user`，但注释写"用户表的用户ID" |
| ③ | 最短后缀匹配 | `product_id` → `shop_goods_product` | 兜住注释也对不上的：注释写的是"商品货品表" |

> **作业 ①b（原 ①，降级）**：字段级召回。理由改成"提高字段选择的精度、减小提示词"，
> 不要指望它解决缺表问题。

---

## 四、我们没有、但值得加的（按性价比排序）

### 作业 ②：关键词抽取（对应 `extract_keywords`）

教程用 jieba 先把问题切成关键词，再拿关键词去检索。
我们现在直接拿**整句**去检索——对"上个月销售额是多少"这种短句没问题，
但遇到长问题（"我想看看上个月居家类目下卖得最好的十件商品分别退了多少钱"）就会失焦。

**动手点**：[app/retrieval/recall.py](../app/retrieval/recall.py) 的 `recall()` 之前加一步关键词抽取，
两路检索分别用整句和关键词跑，再合并。

### 作业 ③：SQL 校验换成 AST（对应 `validate_sql`）

我们的守卫是**正则实现**（[app/db.py](../app/db.py) 的 `validate`），
已知会被绕过：注释里藏关键字、字符串字面量里的词被误伤。
生产做法是引入 `sqlglot` 把 SQL 解析成 AST 再校验（能精确知道哪些是表名、哪些是字符串）。

**动手点**：保持 `validate()` 签名不变，换掉内部实现，然后把 `tests/test_db_guard.py` 跑绿。

### 作业 ④：独立的 `correct_sql` 节点

教程把"生成"和"纠正"拆成两个节点，各自有提示词。
我们现在是同一个节点、靠往提示词里追加一段错误说明来纠正。
拆开的好处是**纠正的提示词可以写得更聚焦**（只讲怎么改错，不重复讲怎么生成）。

### 作业 ⑤：SSE 流式返回

教程用 SSE 把每个节点的进度实时推给前端（"正在召回…""正在生成 SQL…"）。
我们是一次性返回，用户要等 5~10 秒才看到东西。

**动手点**：`graph.stream()` 代替 `graph.invoke()`，用 `StreamingResponse` 推出去。

---

## 五、自测题（合上代码回答）

做完一块之后用来检查"是不是真的懂了"。**答不上来是正常的学习时刻**，
回去重读对应注释比继续往前推有用。

**关于 join 图与补桥：**

1. 为什么不能直接用外键推关系？—— 去看 `information_schema.TABLE_CONSTRAINTS`，
   外键数是几？那你还靠什么？
2. 三道推断规则的**顺序**为什么不能换？如果把"最短后缀匹配"提到第一位，
   `goods_id` 会被推成什么？
3. 前提条件"列名必须以 `_id`/`_pid` 结尾"是为了挡住哪个具体的假边？
   不挡会怎样？
4. 补桥进来的表，它的 `Hit.score` 是多少？为什么它不会被 `top_k` 截掉？
   这个顺序如果调过来（先截断再补桥）会发生什么？
5. 为什么只补 1 张中间表？如果一个问题需要补 3 张，你怎么判断该不该补？

**关于召回整体：**

6. 一句话说清"为什么 `shop_goods` 没被向量召回，不是模型的问题"。
7. `_dedupe` 里为什么按名字去重而不是按 id？去重之后按什么排序？

---

## 六、Phase 1 我做完的、你不用重做的

这些是"脚手架"性质、纯工程体力活，做了也不涨本事，所以我代做了：

- ✅ 三个存储的客户端封装（Qdrant / ES / MySQL）
- ✅ 元数据抽取（`information_schema`）
- ✅ **11 个业务指标的口径定义**（[app/kb/metrics.py](../app/kb/metrics.py)）—— 这个是业务知识，不是技术
- ✅ 演示数据生成（400 笔订单、60 个会员、跨 6 个月）
- ✅ `/api/ask` 接口 + 极简自测页
- ✅ SQL 守卫（白名单 / 只读 / 限流）
- ✅ 52 项单元测试

**别重做这些**。你要做的是上面那 5 个作业——那些才是面试会问的。
