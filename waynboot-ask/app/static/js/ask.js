/* 电商问数页的前端逻辑。
 *
 * 三件事：把问题发出去、把流式事件渲染出来、把结果（SQL / 召回 / 表格）摊开。
 * 没有框架、没有构建——和商城页、客服页保持一致，这个项目整体就是这样。 */

const $ = (id) => document.getElementById(id);

/* ------------------------------ 小工具 ------------------------------ */

function esc(text) {
  const box = document.createElement("div");
  box.textContent = text == null ? "" : String(text);
  return box.innerHTML;
}

// 访问令牌（可选闸门，见后端 app/api.py 的 require_access_token）。
// 服务端没配 ASK_ACCESS_TOKEN 时它是空的，带了也无害。
const askToken = () => localStorage.getItem("ask.token") || "";

/* ------------------------------ 渲染 ------------------------------ */

function addTurn(kind) {
  const turn = document.createElement("div");
  turn.className = "turn " + kind;
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  turn.appendChild(bubble);
  $("turns").appendChild(turn);
  scrollToEnd();
  return bubble;
}

function addUser(text) {
  addTurn("user").textContent = text;
}

function addBot() {
  return addTurn("bot");
}

/** 结果面板：折起来只占一行，点开看细节。**默认折起**——
 *  一屏里塞三段 SQL 和两张表，用户会找不到答案在哪。 */
function panel(title, count, bodyHtml, open = false) {
  const box = document.createElement("details");
  box.className = "panel";
  if (open) box.open = true;
  box.innerHTML =
    `<summary>${esc(title)}${count ? `<span class="n">${esc(count)}</span>` : ""}</summary>` +
    `<div class="body">${bodyHtml}</div>`;
  return box;
}

function tableHtml(columns, rows) {
  if (!rows.length) return '<div class="meta">（没有查到数据）</div>';
  const head = columns.map((c) => `<th>${esc(c)}</th>`).join("");
  const body = rows
    .slice(0, 50)
    .map((row) => `<tr>${columns.map((c) => `<td>${esc(row[c])}</td>`).join("")}</tr>`)
    .join("");
  const more = rows.length > 50 ? `<div class="meta">共 ${rows.length} 行，只显示前 50 行</div>` : "";
  return `<div class="tscroll"><table><tr>${head}</tr>${body}</table></div>${more}`;
}

/** 把 done 事件渲染成"答案 + 若干可折叠面板"。 */
function renderResult(bubble, data) {
  bubble.classList.remove("ask", "err");

  if (data.needs_clarification) {
    // 反问不算失败——它是提示词明确要求的行为（缺必要限定条件时不要瞎猜）。
    // 所以样式上用"待补充"的暖色，而不是报错的红色。
    bubble.classList.add("ask");
    bubble.textContent = "需要你补充一下：" + data.needs_clarification;
    return;
  }

  bubble.textContent = data.answer || "（没有结论）";

  const host = $("turns");
  if (data.sql) {
    const explain = data.explanation ? `<div class="meta">${esc(data.explanation)}</div>` : "";
    const notes = (data.notes || []).map((n) => `<div class="note">${esc(n)}</div>`).join("");
    host.appendChild(panel("执行的 SQL", null, `<pre>${esc(data.sql)}</pre>${explain}${notes}`));
  }

  const recall = data.recall || {};
  if ((recall.tables || []).length || (recall.metrics || []).length) {
    const tags =
      (recall.tables || []).map((t) => `<span>表 ${esc(t)}</span>`).join("") +
      (recall.metric_names || []).map((m) => `<span>指标 ${esc(m)}</span>`).join("");
    const notes = (recall.recall_notes || []).map((n) => `<div class="note">${esc(n)}</div>`).join("");
    host.appendChild(panel("召回", `${(recall.tables || []).length} 表`, `<div class="tags">${tags}</div>${notes}`));
  }

  if (data.row_count) {
    host.appendChild(panel("查询结果", `${data.row_count} 行`, tableHtml(data.columns || [], data.rows || [])));
  }

  host.appendChild(
    panel("本轮信息", null,
      `<div class="meta">耗时 ${data.elapsed_ms}ms · 尝试 ${data.attempts} 次</div>`),
  );
  scrollToEnd();
}

/* ------------------------------ 提问 ------------------------------ */

let busy = false;

async function ask(question) {
  if (busy || !question.trim()) return;
  busy = true;
  $("send").disabled = true;

  addUser(question);
  const bubble = addBot();
  const steps = document.createElement("div");
  steps.className = "steps";
  // 进度条挂在气泡**前面**（先看到"在做什么"，再看到答案），所以插到 turns 上、
  // 让它排在气泡上面。
  $("turns").insertBefore(steps, bubble.parentElement);

  try {
    const res = await fetch("/api/ask/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Ask-Token": askToken() },
      body: JSON.stringify({ question }),
    });

    if (res.status === 401) {
      const input = prompt("这个服务开启了访问令牌（ASK_ACCESS_TOKEN），请粘贴：");
      if (input) {
        localStorage.setItem("ask.token", input.trim());
        steps.remove();
        $("turns").removeChild(bubble.parentElement);
        busy = false;
        $("send").disabled = false;
        return ask(question);
      }
      bubble.classList.add("err");
      bubble.textContent = "需要访问令牌才能查询。";
      return;
    }
    if (!res.ok) {
      bubble.classList.add("err");
      bubble.textContent = await res.text();
      return;
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let streamed = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buffer.indexOf("\n\n")) >= 0) {
        const frame = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        const ev = frame.match(/^event: (.*)$/m);
        const dt = frame.match(/^data: (.*)$/m);
        if (!ev || !dt) continue;
        let data;
        try { data = JSON.parse(dt[1]); } catch { continue; }

        if (ev[1] === "step") {
          const line = document.createElement("div");
          line.className = "s";
          line.textContent = data.label;
          steps.querySelectorAll(".s").forEach((s) => s.classList.add("done"));
          steps.appendChild(line);
          scrollToEnd();
        } else if (ev[1] === "token") {
          streamed += data.text;
          bubble.textContent = streamed;
          scrollToEnd();
        } else if (ev[1] === "done") {
          // 用 done 里那份**权威结果**覆盖流式拼出来的文本。
          // 逐字流出来的不保证等于最终答复（分块边界、模型重试、空结果分支都会让它对不上）。
          steps.querySelectorAll(".s").forEach((s) => s.classList.add("done"));
          renderResult(bubble, data);
        }
      }
    }
  } catch (e) {
    bubble.classList.add("err");
    bubble.textContent = "连接失败：" + e.message;
  } finally {
    busy = false;
    $("send").disabled = false;
  }
}

function scrollToEnd() {
  $("main").scrollTop = $("main").scrollHeight;
}

/* ------------------------------ 初始化 ------------------------------ */

const SAMPLES = [
  "上个月销售额是多少",
  "销量最高的5个商品",
  "退款率最高的品类",
  "待发货的订单有多少",
  "哪个省的订单金额最高",
  "平均履约时长是多少",
  "各支付方式的订单占比",
];

function renderQuick() {
  SAMPLES.forEach((q) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = q;
    btn.onclick = () => ask(q);
    $("quick").appendChild(btn);
  });
}

function renderHint() {
  $("turns").innerHTML =
    '<div class="hint">用一句话问点什么。数据来自 <b>wayn_shop</b>（16 张核心表 / 11 个业务指标）。<br>' +
    "回答里附了<b>执行的 SQL</b> 和<b>召回的表与指标</b>——" +
    "问数系统最怕「答案看着像对的」，把推算过程摊开，你才能自己核对。</div>";
}

async function checkHealth() {
  const chip = $("health");
  try {
    const body = await (await fetch("/api/health")).json();
    const bad = body.degraded || [];
    chip.textContent = bad.length ? `${bad.length} 项依赖异常` : "依赖正常";
    chip.className = "chip " + (bad.length ? "bad" : "ok");
    if (bad.length) chip.title = bad.join("、");
  } catch {
    chip.textContent = "服务不可达";
    chip.className = "chip bad";
  }
}

function bindComposer() {
  const input = $("input");
  $("send").onclick = () => {
    const v = input.value;
    input.value = "";
    ask(v);
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      $("send").click();
    }
  });
}

renderQuick();
renderHint();
bindComposer();
checkHealth();
