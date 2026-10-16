"""FastAPI 入口。

    cd waynboot-ask
    .venv/Scripts/python.exe -m uvicorn app.main:app --port 8400

浏览器打开 http://localhost:8400 有自测页面。
"""

from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from app.api import router
from app.config import get_settings

settings = get_settings()
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)

app = FastAPI(
    title="waynboot-ask 电商问数",
    description="自然语言 → 多路召回 → SQL 生成 → 校验 → 执行。跑在 wayn_shop 上。",
    version="0.1.0",
)
app.include_router(router)


# 极简自测页。**不做前端工程**（用户明确说了前端先不急）——
# 但这个页面能把召回结果和生成的 SQL 都摊开显示，排查问题比 curl 方便得多。
_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>电商问数 · waynboot-ask</title>
<style>
  body{font-family:system-ui,-apple-system,"Microsoft YaHei",sans-serif;max-width:900px;
       margin:0 auto;padding:24px;background:#f6f7f9;color:#24292f}
  h1{font-size:20px;margin:0 0 4px}
  .sub{color:#6b7280;font-size:13px;margin-bottom:18px}
  form{display:flex;gap:8px;margin-bottom:8px}
  input{flex:1;padding:10px 12px;border:1px solid #d0d7de;border-radius:8px;font-size:15px}
  button{padding:10px 18px;border:0;border-radius:8px;background:#2563eb;color:#fff;
         font-size:15px;cursor:pointer}
  button:disabled{background:#93b4f5;cursor:default}
  .chips{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:18px}
  .chip{padding:4px 10px;border:1px solid #d0d7de;border-radius:99px;background:#fff;
        font-size:12px;cursor:pointer;color:#374151}
  .card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:14px 16px;margin-bottom:12px}
  .card h3{margin:0 0 8px;font-size:13px;color:#6b7280;font-weight:600;letter-spacing:.3px}
  .answer{font-size:16px;line-height:1.7;white-space:pre-wrap}
  pre{background:#0d1117;color:#c9d1d9;padding:12px;border-radius:8px;overflow:auto;
      font-size:12.5px;line-height:1.5;margin:0}
  table{border-collapse:collapse;width:100%;font-size:13px}
  th,td{border:1px solid #e5e7eb;padding:6px 9px;text-align:left}
  th{background:#f6f8fa}
  .tags span{display:inline-block;background:#eef2ff;color:#4338ca;border-radius:6px;
             padding:2px 8px;margin:0 6px 6px 0;font-size:12px}
  .note{color:#9a6700;font-size:12.5px}
  .meta{color:#6b7280;font-size:12px}
  .err{color:#b91c1c}
</style></head><body>
<h1>电商问数</h1>
<div class="sub">waynboot-ask · 自然语言 → 召回 → SQL → 校验 → 执行 · 数据源 <code>wayn_shop</code></div>
<form id="f"><input id="q" placeholder="用一句话问点什么，比如：上个月销售额是多少" autocomplete="off">
<button id="go">问</button></form>
<div class="chips" id="chips"></div>
<div id="out"></div>
<script>
const SAMPLES = ["上个月销售额是多少","销量最高的5个商品","退款率最高的品类",
                 "待发货的订单有多少","哪个省的订单最多","平均履约时长是多少",
                 "有多少会员","差评都有哪些"];
const chips = document.getElementById('chips');
SAMPLES.forEach(s => {
  const b = document.createElement('span');
  b.className = 'chip'; b.textContent = s;
  b.onclick = () => { document.getElementById('q').value = s; ask(); };
  chips.appendChild(b);
});
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function ask() {
  const q = document.getElementById('q').value.trim();
  if (!q) return;
  const out = document.getElementById('out'), go = document.getElementById('go');
  go.disabled = true; out.innerHTML = '<div class="card">查询中…</div>';
  try {
    const r = await fetch('/api/ask', {method:'POST', headers:{'Content-Type':'application/json'},
                                       body: JSON.stringify({question: q})});
    const d = await r.json();
    if (!r.ok) { out.innerHTML = '<div class="card err">' + esc(d.detail || '请求失败') + '</div>'; return; }
    let html = '<div class="card"><h3>结论</h3><div class="answer">' + esc(d.answer) + '</div>'
             + '<div class="meta" style="margin-top:8px">耗时 ' + d.elapsed_ms + 'ms · 尝试 '
             + d.attempts + ' 次 · 返回 ' + d.row_count + ' 行</div></div>';
    if (d.recall && (d.recall.tables.length || d.recall.metrics.length)) {
      html += '<div class="card"><h3>召回</h3><div class="tags">'
            + d.recall.tables.map(t => '<span>表 ' + esc(t) + '</span>').join('')
            + d.recall.metric_names.map(m => '<span>指标 ' + esc(m) + '</span>').join('')
            + '</div>';
      if (d.recall.recall_notes.length)
        html += '<div class="note">' + d.recall.recall_notes.map(esc).join('<br>') + '</div>';
      html += '</div>';
    }
    if (d.sql) html += '<div class="card"><h3>执行的 SQL</h3><pre>' + esc(d.sql) + '</pre>'
                     + (d.explanation ? '<div class="meta" style="margin-top:8px">' + esc(d.explanation) + '</div>' : '')
                     + (d.notes.length ? '<div class="note" style="margin-top:6px">' + d.notes.map(esc).join('<br>') + '</div>' : '')
                     + '</div>';
    if (d.rows && d.rows.length) {
      const cols = Object.keys(d.rows[0]);
      html += '<div class="card"><h3>结果（前 20 行）</h3><table><tr>'
            + cols.map(c => '<th>' + esc(c) + '</th>').join('') + '</tr>'
            + d.rows.slice(0,20).map(row => '<tr>' + cols.map(c => '<td>' + esc(row[c]) + '</td>').join('') + '</tr>').join('')
            + '</table></div>';
    }
    out.innerHTML = html;
  } catch (e) {
    out.innerHTML = '<div class="card err">请求出错：' + esc(e.message) + '</div>';
  } finally { go.disabled = false; }
}
document.getElementById('f').onsubmit = e => { e.preventDefault(); ask(); };
</script></body></html>
"""


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return _PAGE
