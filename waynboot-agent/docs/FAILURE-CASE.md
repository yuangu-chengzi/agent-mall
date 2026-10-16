# 失败案例：会话记忆的越权读取

> 这是一个**真实发生过、已修复、并有回归测试钉住**的缺陷。代码锚点都给了，可以现场核对。

---

## 一、现象

客服 Agent 的会话记忆里保存着用户说过的全部内容。理论上只有本人能读到自己那一段。

**实际不是**：用户 B 带上自己的 token、使用用户 A 的 `session_id` 继续对话，
模型能看到用户 A 说过的**全部内容**——包括手机号这类个人信息。

复现路径（修复前的真实行为）：

```
用户 A（token-A）：POST /api/chat  {session_id: "web-abc", message: "我的手机号是 138****0001"}
用户 B（token-B）：POST /api/chat  {session_id: "web-abc", message: "继续"}
                   → 模型看到的上下文里包含 A 那句话
```

---

## 二、怎么发现的

**不是靠代码审查，是靠"换位攻击"。**

这个项目同时包含两块：一个开源的 Spring Boot 商城（`waynboot-mall`）和一个新增的 Agent 服务。
在给商城做源码审计时，发现了两个**越权读取（IDOR）**：

| 编号 | 位置 | 问题 |
|---|---|---|
| A15 | `GET /order/detail/{orderSn}` | 查询条件只有订单号，没有 `userId` —— 任意登录用户凭订单号可读到他人订单的收货人、手机号、地址 |
| A19 | `POST /pay/prepay` | 同上，可以拿别人的订单号发起支付 |

修完之后问了自己一个问题：

> **这两个 bug 的共同点是什么？我自己写的 Agent 里有没有同一类毛病？**

共同点是**把「标识符」当成了「凭证」**：订单号、`session_id` 都是**用户可见、可猜到、可传递**的，
它们只回答"这是哪一个"，不回答"这是谁的"。而校验归属必须依赖**服务端从凭证推导出的身份**。

带着这句话回头审 Agent 的会话记忆，问题当场就现形了——
`session_id` 由前端生成，却被**直接当作** Redis checkpointer 的 `thread_id`：

```python
# 修复前
config = {"configurable": {"thread_id": session_id, "token": token}}
```

`thread_id` 是记忆的存储主键。主键由谁决定，谁就能决定"读到谁的记忆"。
把它交给前端，等于把后端数据的归属权交给了调用方。

---

## 三、根因

**标识符 ≠ 凭证。**

`session_id` 的性质是"一个名字"：前端生成、放在 URL 和请求体里、可以随便起。
它天然不具备"归属"语义。用它当存储主键，就把**访问控制**降级成了**知道名字就能访问**。

这类问题的危险之处在于**它不会报错**：功能完全正常，测试全绿，
只有当你主动去构造"用别人的名字读"这个动作时才会暴露。

---

## 四、修复

把身份揉进存储键，让"同一个名字、不同的人"落到**不同的线程**：
[`app/graph/runner.py`](../app/graph/runner.py) 的 `resolve_thread_id()`

```python
def resolve_thread_id(session_id: str, token: str | None) -> str:
    if not token:
        return f"anon:{session_id}"
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    return f"{digest}:{session_id}"
```

三个设计点：

1. **身份从凭证派生**（`sha256(token)`），调用方碰不到别人的线程——除非拿到对方的 token。
2. **匿名会话退化为 `anon:{session_id}`**：这类会话碰不到个人数据（所有个人数据工具都要求登录），
   且 `session_id` 不可枚举，所以接受这个弱化。
3. **改动收敛在一处**：会话查询、清空接口复用同一个函数，
   保证"写进去的那个线程"和"读出来的那个线程"是同一个。

---

## 五、验证

回归测试：[`tests/test_session_memory.py`](../tests/test_session_memory.py) 的
`test_same_session_id_with_different_tokens_is_isolated`

```python
await run_turn(graph, session_id="web-abc", message="我的手机号是 13800000001",
               token="token-A", recursion_limit=8)
await run_turn(graph, session_id="web-abc", message="继续",
               token="token-B", recursion_limit=8)

# 断言：B 那一轮，模型只能看到「继续」，看不到 A 说过什么
assert [message.content for message in llm.calls[1][1:]] == ["继续"]
```

配套还有一条 `test_session_summary_is_scoped_to_the_caller`，验证**会话概览接口**
（`GET /api/sessions/{id}`）同样按身份隔离，返回 `None` 而不是别人的数据。

**为什么这两条测试比"手工点一遍"可靠**：它断言的是**模型实际收到的上下文**，
而不是接口的返回码。越权读取的返回码永远是 200——从响应上看不出任何异常。

---

## 六、代价（这次修复不是免费的）

| 影响 | 说明 |
|---|---|
| 升级前写入的老会话读不到了 | 等价于被清空。因为键的算法变了，旧键再也对不上。**接受了**：TTL 24 小时，影响面有限 |
| 用户在会话中途重新登录会开启新会话 | token 变了 → 派生键变了。语义上其实更正确（换了身份本就不该续用旧上下文） |
| 不解决"token 泄露" | 拿到 token 就能读到对应线程。这是所有基于 bearer token 的系统的共同前提，不在本次范围 |

第三条是**明确的边界**，不是遗漏：这次修的是"不花任何代价就能读别人的"，
token 泄露属于另一层（凭证本身的保护），需要网关、HTTPS、token 轮换那一套。

---

## 七、横向检查：同一类问题在这个项目里出现了三次

修完 A18 之后，把"**这个数据的主键/查询条件里，有没有用户可控的标识符？**"
变成了一条固定的检查项，回头扫了一遍相关代码：

| 位置 | 状态 |
|---|---|
| A15 订单详情 IDOR（mall） | 已修：`OrderValidationSupport.validateOrderOwner(order, userId)`，抛 5012 |
| A19 支付预下单 IDOR（mall） | 已修：控制器取 `MobileSecurityUtils.getUserId()` 传入，真机验证 B 付 A 的单被拦下 |
| A18 会话串号（Agent） | 已修：见本文 |
| Agent 的个人数据工具（订单查询/退款/加购物车） | 全部 **fail-closed**：拿不到身份就**拒绝**，而不是"查不到就返回空" |

最后一条值得展开：`fail-closed` 是刻意选的。

- **fail-open**（拿不到身份 → 当作匿名放行 → 返回空列表）看起来更"友好"，
  但它把**一个鉴权故障伪装成了"你没有订单"**，用户和运维都发现不了。
- **fail-closed**（拿不到身份 → 明确拒绝并提示登录）会**吵**，但吵得对：
  故障会立刻暴露，而不是安静地把数据边界搞错。

---

## 八、复盘：如果重来，怎么更早发现

1. **加一条静态检查规则**：任何直接用作存储键 / 查询条件的请求参数，
   都要求说明它的归属校验在哪。这条规则能同时拦住 A15、A19、A18 三个问题。
2. **越权测试应该和功能测试一起写**，而不是等审计。
   它们的形状是固定的：**用身份 B 去访问身份 A 的资源**，断言拒绝。
   本项目的做法是把它做成模板（`token-A` / `token-B` 两条会话），成本很低。
3. **最有价值的一步其实是"跨模块迁移"**：A15/A19 是在别人的代码里发现的，
   真正让我找到 A18 的，是问出"我自己的代码有没有同一类问题"。
   同一个错误往往会在一个系统里以不同面貌重复出现，修完一处就该去别处找一遍。
