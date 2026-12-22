'use strict';
// 千川实时盯盘 · 零依赖 Node 服务
// 原理：CDP 连接已登录的 Edge/Chrome，读取千川页面 DOM 上显示的数字
const http = require('http');
const fs = require('fs');
const path = require('path');

const CDP = process.env.QC_CDP || 'http://127.0.0.1:9222';
const PORT = Number(process.env.QC_PORT || 8791);
const DIR = __dirname;
const CFG_FILE = path.join(DIR, 'config.json');

function loadCfg() {
  const def = { baseRoi: 1.5, targetOrders: 10, refreshSec: 6, paybackRatio: 0.8 };
  try { return Object.assign(def, JSON.parse(fs.readFileSync(CFG_FILE, 'utf8'))); }
  catch { return def; }
}
function saveCfg(c) { fs.writeFileSync(CFG_FILE, JSON.stringify(c, null, 2), 'utf8'); }

// ---------- CDP 基础 ----------
async function listTabs() {
  const r = await fetch(CDP.replace(/\/$/, '') + '/json/list');
  if (!r.ok) throw new Error('CDP_HTTP_' + r.status);
  return r.json();
}
function connect(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    let seq = 0;
    const pending = new Map();
    ws.addEventListener('open', () => resolve(api));
    ws.addEventListener('error', () => reject(new Error('CDP_SOCKET_ERROR')));
    ws.addEventListener('message', (ev) => {
      const m = JSON.parse(ev.data);
      if (!m.id || !pending.has(m.id)) return;
      const { resolve: ok, reject: no } = pending.get(m.id);
      pending.delete(m.id);
      if (m.error) no(new Error(m.error.message || 'cdp_error'));
      else ok(m.result || {});
    });
    const api = {
      send(method, params = {}) {
        const id = ++seq;
        ws.send(JSON.stringify({ id, method, params }));
        return new Promise((resolve, reject) => {
          pending.set(id, { resolve, reject });
          setTimeout(() => {
            if (!pending.has(id)) return;
            pending.delete(id);
            reject(new Error('CDP_TIMEOUT_' + method));
          }, 8000);
        });
      },
      close: () => ws.close(),
    };
  });
}
function scoreTab(tab) {
  const url = String(tab.url || '');
  const title = String(tab.title || '');
  let s = 0;
  if (tab.type === 'page') s += 10;
  if (url.includes('qianchuan.jinritemai.com')) s += 30;
  if (url.includes('/board-next') || title.includes('直播大屏')) s += 80;
  if (url.includes('/uni-prom/overall')) s += 50;
  if (url.includes('/uni-prom/detail')) s += 40;
  if (url.includes('compass.jinritemai.com')) s += 20;
  return s;
}
async function findQianchuanTab() {
  const tabs = await listTabs();
  const pages = tabs.filter((t) => t.type === 'page');
  const candidates = pages
    .filter((t) => /jinritemai\.com/.test(String(t.url || '')))
    .map((t) => ({ ...t, score: scoreTab(t) }))
    .sort((a, b) => b.score - a.score);
  return { best: candidates[0] || null, tabs: pages.map((t) => ({ title: t.title, url: t.url })) };
}

// ---------- 页面读取表达式（照成熟项目：读 innerText + 表格 DOM） ----------
function buildReadExpression() {
  return `(() => {
    const clean = (v) => String(v == null ? '' : v).replace(/\\s+/g, ' ').trim();
    const num = (v) => {
      const raw = String(v == null ? '' : v);
      const normalized = raw.replaceAll(',', '');
      const m = normalized.match(/-?\\d+(?:\\.\\d+)?/);
      if (!m) return null;
      const parsed = parseFloat(m[0]);
      if (!Number.isFinite(parsed)) return null;
      const tail = normalized.slice(m.index + m[0].length, m.index + m[0].length + 4);
      return /万/.test(tail) ? Math.round(parsed * 10000 * 100) / 100 : parsed;
    };
    const money = (v) => Number.isFinite(v) ? Math.round(v * 100) / 100 : null;
    const text = clean(document.body && document.body.innerText || '');
    const firstNext = (t, from, labels) => {
      const idx = labels.map(x => t.indexOf(x, from)).filter(x => x >= 0);
      return idx.length ? Math.min(...idx) : -1;
    };
    const readField = (label, nextLabels) => {
      const i = text.indexOf(label);
      if (i < 0) return null;
      const start = i + label.length;
      const end = firstNext(text, start, nextLabels || []);
      const seg = text.slice(start, end >= 0 ? end : start + 80).trim();
      if (!seg || /^[-—–]/.test(seg)) return null;
      const m = seg.match(/-?\\d[\\d,]*(?:\\.\\d+)?/);
      return m ? num(m[0]) : null;
    };
    const m = {
      spend: readField('总消耗', ['成交', 'ROI', '订单']) ?? readField('消耗', ['成交', 'ROI', '订单']),
      gmv: readField('成交金额', ['ROI', '订单', '消耗']) ?? readField('GMV', ['ROI', '订单', '消耗']),
      roi: readField('ROI', ['订单', '消耗', '成交']) ?? readField('净成交ROI', ['订单', '消耗']),
      orders: readField('整体成交订单数', ['GPM', '成交']) ?? readField('成交订单数', ['GPM', '成交']) ?? readField('订单数', ['GPM', '成交']),
      orderCost: readField('成交订单成本', ['在线', 'ROI']),
      gpm: readField('千次观看成交金额', ['ROI', '在线']) ?? readField('GPM', ['ROI', '在线']),
      online: readField('实时在线人数', ['曝光', '观看']) ?? readField('在线人数', ['曝光', '观看']),
    };
    const metrics = {};
    for (const k of Object.keys(m)) { const v = money(m[k]); if (Number.isFinite(v)) metrics[k] = v; }

    // 表格：计划列表
    const rowSel = "tr,[role='row'],.arco-table-tr,.semi-table-row,.byted-table-row";
    const cellSel = "th,td,[role='columnheader'],[role='cell'],.arco-table-th,.arco-table-td,.semi-table-cell,.byted-table-cell";
    const goodLabel = (s) => /计划|消耗|ROI|订单|成交|投放/.test(s);
    const rows = Array.from(document.querySelectorAll(rowSel));
    let headerIdx = -1, header = null;
    for (let i = 0; i < Math.min(rows.length, 15); i++) {
      const cells = Array.from(rows[i].querySelectorAll(cellSel)).map(c => clean(c.innerText || c.textContent || ''));
      if (cells.filter(goodLabel).length >= 2 && cells.length >= 3) { header = cells; headerIdx = i; break; }
    }
    const plans = [];
    if (header) {
      const col = {};
      header.forEach((h, idx) => {
        if (/计划名称|广告计划|计划/.test(h) && col.name == null) col.name = idx;
        else if (/基础消耗/.test(h) && col.baseSpend == null) col.baseSpend = idx;
        else if (/总消耗|整体消耗|消耗/.test(h) && col.spend == null) col.spend = idx;
        else if (/ROI/.test(h) && col.roi == null) col.roi = idx;
        else if (/订单/.test(h) && col.orders == null) col.orders = idx;
        else if (/成交金额|GMV/.test(h) && col.gmv == null) col.gmv = idx;
      });
      for (let i = headerIdx + 1; i < rows.length && plans.length < 100; i++) {
        const cells = Array.from(rows[i].querySelectorAll(cellSel)).map(c => clean(c.innerText || c.textContent || ''));
        if (!cells.length) continue;
        const name = col.name != null ? cells[col.name] : cells[0];
        if (!name || /合计|总计|汇总/.test(name)) continue;
        const o = { name: name.slice(0, 60) };
        for (const k of Object.keys(col)) {
          if (k === 'name') continue;
          const v = cells[col[k]];
          o[k] = v == null ? null : num(v);
        }
        if (o.spend != null || o.roi != null || o.orders != null) plans.push(o);
      }
    }
    return {
      ok: true, url: location.href, title: document.title, time: Date.now(),
      metrics, plans, tableFound: !!header,
      hints: ['总消耗','消耗','ROI','成交订单数','成交金额','GPM','在线人数'].filter(k => text.includes(k)),
      sample: text.slice(0, 300),
    };
  })()`;
}

async function readPage() {
  const { best, tabs } = await findQianchuanTab();
  if (!best) return { ok: false, error: '未找到千川/罗盘页面。请先在调试浏览器里登录千川并打开数据页。', tabs };
  if (!best.webSocketDebuggerUrl) return { ok: false, error: '页面不可调试连接。', tabs };
  const c = await connect(best.webSocketDebuggerUrl);
  try {
    await c.send('Runtime.enable').catch(() => null);
    const r = await c.send('Runtime.evaluate', {
      expression: buildReadExpression(), returnByValue: true, awaitPromise: true,
    });
    const data = r.result && r.result.value;
    if (!data) return { ok: false, error: '页面读取为空，可能仍在加载。', tabs };
    return Object.assign(data, { tabs, tabTitle: best.title, tabUrl: best.url });
  } finally { c.close(); }
}

// ---------- HTTP 服务 ----------
const PAGE = `<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>千川实时盯盘</title>
<style>
:root{--bg:#faf7f2;--card:#fff;--ink:#2b2b2b;--ink3:#7a7a7a;--line:#eae2d4;--gold:#b8892b;--goldp:#f6efd9;--ok:#1f9254;--warn:#c9801b;--bad:#c0392b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,"Microsoft YaHei",sans-serif;padding:18px}
h1{font-size:19px;margin:0 0 4px}h2{font-size:14px;margin:18px 0 8px}.sub{color:var(--ink3);font-size:12px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin-bottom:12px}
.row{display:flex;gap:10px;flex-wrap:wrap}.kpi{flex:1;min-width:110px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
.kpi .k{font-size:11px;color:var(--ink3)}.kpi .v{font-size:22px;font-weight:600;margin-top:4px}
table{width:100%;border-collapse:collapse;font-size:12px}th,td{padding:8px 6px;text-align:left;border-bottom:1px solid var(--line)}
th{color:var(--ink3);font-weight:500}td.name{max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.badge{display:inline-block;padding:2px 8px;border-radius:10px;font-size:11px}.b-ok{background:#e6f5ec;color:var(--ok)}.b-warn{background:#fbf0dc;color:var(--warn)}.b-bad{background:#fbe9e7;color:var(--bad)}.b-mute{background:#eee;color:var(--ink3)}
button{border:0;background:var(--gold);color:#fff;padding:7px 14px;border-radius:8px;font-size:12px;cursor:pointer}
input{width:80px;padding:5px 7px;border:1px solid var(--line);border-radius:6px;font-size:12px}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px}.on{background:var(--ok)}.off{background:var(--bad)}
.note{font-size:12px;color:var(--ink3);line-height:1.7}.err{color:var(--bad);font-size:12px}
</style></head><body>
<h1>千川实时盯盘</h1>
<div class="sub">自动读取已登录千川页面的数字 · 只读不操作 · <span id="status"></span></div>
<div class="card">
  <div class="row" style="align-items:center">
    <div class="note" style="flex:1">保本ROI <input id="baseRoi" type="number" step="0.1"></div>
    <div class="note">目标单量 <input id="targetOrders" type="number" step="1"></div>
    <div class="note">刷新(秒) <input id="refreshSec" type="number" step="1"></div>
    <button onclick="saveCfg()">保存参数</button>
    <button onclick="readNow()">立即读取</button>
  </div>
  <div class="note" style="margin-top:8px">判断规则：ROI≥保本ROI 且 订单≥目标单量 → <span style="color:var(--ok)">达标</span>；订单不足 → <span style="color:var(--warn)">单量不足</span>；ROI低于保本 → <span style="color:var(--bad)">未达标</span>。参数按你自己的 SOP 填。</div>
</div>
<div id="err" class="err"></div>
<div class="row" id="kpis"></div>
<h2>计划列表（页面表格）</h2>
<div class="card"><div id="plans" class="note">等待读取…</div></div>
<h2>页面指标</h2>
<div class="card"><div id="metrics" class="note">—</div></div>
<div class="card note">
<b>怎么用：</b><br>
1. 双击「启动千川盯盘.bat」→ 会打开一个专用浏览器窗口。<br>
2. 在这个窗口里登录千川，打开你要盯的页面（直播大屏 / 计划列表 / 罗盘）。<br>
3. 本看板每 N 秒自动读一次页面上的数字，无需截图、无需填数。<br>
4. 数据直接来自千川页面显示值；页面改版或没打开时读不到，属正常现象。
</div>
<script>
let CFG={};
const $=id=>document.getElementById(id);
async function api(p,opt){const r=await fetch(p,opt);return r.json()}
function badge(t,c){return '<span class="badge '+c+'">'+t+'</span>'}
function fmt(v){if(v==null)return '—';return typeof v==='number'?v.toLocaleString('zh-CN',{maximumFractionDigits:2}):v}
function judge(roi,orders){
  if(roi==null&&orders==null)return badge('数据不全','b-mute');
  if(orders!=null&&orders<CFG.targetOrders)return badge('单量不足','b-warn');
  if(roi!=null&&orders!=null&&roi>=CFG.baseRoi)return badge('达标','b-ok');
  if(roi!=null&&roi<CFG.baseRoi)return badge('未达标','b-bad');
  if(roi!=null)return badge('ROI待确认单量','b-warn');
  return badge('观察','b-mute');
}
function render(d){
  $('err').textContent=d.error||'';
  const st=$('status');
  st.innerHTML='<span class="dot '+(d.ok?'on':'off')+'"></span>'+(d.ok?'已连接 '+(d.tabTitle||''):'未连接');
  const m=d.metrics||{};
  const kp=[['总消耗',m.spend],['成交金额',m.gmv],['ROI',m.roi],['成交订单',m.orders],['在线人数',m.online]];
  $('kpis').innerHTML=kp.map(x=>'<div class="kpi"><div class="k">'+x[0]+'</div><div class="v">'+fmt(x[1])+'</div></div>').join('');
  const plans=d.plans||[];
  if(plans.length){
    $('plans').innerHTML='<table><tr><th>计划</th><th>消耗</th><th>ROI</th><th>订单</th><th>判断</th></tr>'+
      plans.map(p=>'<tr><td class="name" title="'+p.name+'">'+p.name+'</td><td>'+fmt(p.spend)+'</td><td>'+fmt(p.roi)+'</td><td>'+fmt(p.orders)+'</td><td>'+judge(p.roi,p.orders)+'</td></tr>').join('')+'</table>';
  }else{
    $('plans').innerHTML='<div class="note">'+(d.ok?(d.tableFound?'表格已找到但没有可解析的计划行':'当前页面没有计划表格，试试打开「计划列表」页'):'等待连接')+'</div>';
  }
  $('metrics').innerHTML=Object.keys(m).length?Object.keys(m).map(k=>k+': '+fmt(m[k])).join('　·　'):(d.sample?'页面文本样本：'+d.sample:'—');
}
async function readNow(){try{render(await api('/api/read'))}catch(e){$('err').textContent='读取失败：'+e.message}}
async function saveCfg(){
  const c={baseRoi:+$('baseRoi').value,targetOrders:+$('targetOrders').value,refreshSec:+$('refreshSec').value};
  await api('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(c)});
  await init();
}
async function init(){
  CFG=await api('/api/config');
  $('baseRoi').value=CFG.baseRoi;$('targetOrders').value=CFG.targetOrders;$('refreshSec').value=CFG.refreshSec;
  await readNow();
  setTimeout(init,Math.max(3,CFG.refreshSec||6)*1000);
}
init();
</script></body></html>`;

const server = http.createServer(async (req, res) => {
  const u = new URL(req.url, 'http://x');
  const p = u.pathname;
  const json = (obj, code = 200) => {
    res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Access-Control-Allow-Origin': '*' });
    res.end(JSON.stringify(obj));
  };
  try {
    if (p === '/' || p === '/index.html') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      res.end(PAGE);
    } else if (p === '/api/config' && req.method === 'GET') {
      json(loadCfg());
    } else if (p === '/api/config' && req.method === 'POST') {
      let body = '';
      for await (const c of req) body += c;
      const patch = JSON.parse(body || '{}');
      const cfg = Object.assign(loadCfg(), patch);
      saveCfg(cfg);
      json({ ok: true, cfg });
    } else if (p === '/api/tabs') {
      try { json({ ok: true, tabs: (await findQianchuanTab()).tabs }); }
      catch (e) { json({ ok: false, error: e.message, hint: '请先运行启动脚本打开调试浏览器' }); }
    } else if (p === '/api/read') {
      try { json(await readPage()); }
      catch (e) { json({ ok: false, error: e.message }); }
    } else {
      res.writeHead(404); res.end('not found');
    }
  } catch (e) { json({ ok: false, error: e.message }); }
});

if (require.main === module) {
  server.listen(PORT, '127.0.0.1', () => {
    console.log('千川实时盯盘已启动: http://127.0.0.1:' + PORT);
    console.log('CDP 目标: ' + CDP);
  });
}

module.exports = { buildReadExpression, readPage, findQianchuanTab, connect, listTabs };
