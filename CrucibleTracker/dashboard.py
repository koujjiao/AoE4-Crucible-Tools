"""从 crucible.db 生成统计看板 dashboard.html（双击用浏览器打开）。
python dashboard.py            → 生成并自动打开
python dashboard.py --no-open
"""
import argparse
import json
import os
import webbrowser

from store import Store

HERE = os.path.dirname(os.path.abspath(__file__))

# 文明 ID → 名字。已确认：106553 = 英格兰人，9005920 = 苏格兰人。其余可以自己在 civ_names.json 里补。
CIV_NAMES = {"106553": "英格兰人", "9005920": "苏格兰人", "133008": "罗斯人"}

TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>炼狱增益统计</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
.viz-root{color-scheme:light;--surface-0:#f6f6f4;--surface-1:#ffffff;--border:#e3e3e0;--text-primary:#191919;
 --text-secondary:#666666;--series-1:#257de0;--track:#ececea}
@media (prefers-color-scheme: dark){.viz-root{color-scheme:dark;--surface-0:#111111;--surface-1:#191919;--border:#2c2c2c;
 --text-primary:#efefef;--text-secondary:#9c9c9c;--series-1:#338ced;--track:#2a2a2a}}
*{box-sizing:border-box}
body{margin:0;font-family:"Microsoft YaHei UI","PingFang SC",system-ui,sans-serif}
.viz-root{background:var(--surface-0);color:var(--text-primary);min-height:100vh;padding:24px 28px 48px}
h1{font-size:20px;margin:0 0 4px} .sub{color:var(--text-secondary);font-size:13px;margin-bottom:18px}
.filters{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:18px;font-size:13px}
.filters label{color:var(--text-secondary)} select,input{font:inherit;padding:5px 8px;border:1px solid var(--border);
 border-radius:6px;background:var(--surface-1);color:var(--text-primary)} input[type=number]{width:64px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:22px}
.tile{background:var(--surface-1);border:1px solid var(--border);border-radius:10px;padding:14px 16px}
.tile .k{font-size:12px;color:var(--text-secondary)} .tile .v{font-size:26px;font-weight:600;margin-top:4px;font-variant-numeric:tabular-nums}
.tile .n{font-size:12px;color:var(--text-secondary);margin-top:2px}
.card{background:var(--surface-1);border:1px solid var(--border);border-radius:10px;padding:6px 0 4px;margin-bottom:22px;overflow-x:auto}
.card h2{font-size:15px;margin:10px 16px 8px}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{padding:7px 12px;text-align:left;border-top:1px solid var(--border);white-space:nowrap}
th{color:var(--text-secondary);font-weight:500;cursor:pointer;user-select:none;border-top:none}
th.num,td.num{text-align:right;font-variant-numeric:tabular-nums}
td.desc{white-space:normal;color:var(--text-secondary);min-width:260px;max-width:460px}
.bar{display:flex;align-items:center;gap:8px;min-width:170px}
.bar .t{flex:1;height:8px;background:var(--track);border-radius:4px;overflow:hidden}
.bar .f{height:100%;background:var(--series-1);border-radius:0 4px 4px 0}
.bar .l{width:44px;text-align:right;font-variant-numeric:tabular-nums}
.muted{color:var(--text-secondary)} .empty{padding:24px 16px;color:var(--text-secondary)}
</style></head>
<body><div class="viz-root">
<h1>帝国时代4 · 炼狱增益统计</h1>
<div class="sub" id="sub"></div>
<div class="filters">
 <label>只算存活 ≥</label><input type="number" id="minMin" min="0" max="45" value="__THRESHOLD__"><label>分钟</label>
 <label>　文明</label><select id="fCiv"></select>
 <label>　任务</label><select id="fMission"></select>
 <label>　难度</label><select id="fDiff"></select>
</div>
<div class="tiles" id="tiles"></div>
<div class="card"><h2>增益排行</h2><table id="boonTable"></table></div>
<div class="card"><h2>对局记录</h2><table id="runTable"></table></div>
</div>
<script>
const D = __DATA__;
const CIV = __CIV__;
const $ = id => document.getElementById(id);
const civName = k => k ? (CIV[k] || ('文明 ' + k)) : '未知';
const fmt = s => s == null ? '?' : (Math.floor(s/60) + ' 分 ' + (s%60) + ' 秒');
const pct = x => (x*100).toFixed(0) + '%';
function opts(sel, vals){ sel.innerHTML = '<option value="">全部</option>' + [...new Set(vals)].filter(v=>v).sort()
  .map(v=>`<option value="${v}">${v}</option>`).join(''); }
opts($('fCiv'), D.runs.map(r=>civName(r.civ_key)));
opts($('fMission'), D.runs.map(r=>r.mission));
opts($('fDiff'), D.runs.map(r=>r.difficulty));
let sortKey = 'appear', sortDir = -1;

function render(){
  const minS = (+$('minMin').value || 0) * 60;
  const fc = $('fCiv').value, fm = $('fMission').value, fd = $('fDiff').value;
  const finished = D.runs.filter(r => r.ended_at);
  const runs = finished.filter(r => (r.duration_s||0) >= minS && (!fc || civName(r.civ_key)===fc)
     && (!fm || r.mission===fm) && (!fd || r.difficulty===fd));
  const ids = new Set(runs.map(r=>r.id));
  const offers = D.offers.filter(o => ids.has(o.run_id));
  const offerById = Object.fromEntries(offers.map(o=>[o.id,o]));
  const apps = D.appearances.filter(a => offerById[a.offer_id]);
  const desc = Object.fromEntries(D.boons.map(b=>[b.name,b.description]));
  const S = {};
  for (const a of apps){
    const s = S[a.name] ||= {name:a.name, appear:0, decided:0, chosen:0, rerolled:0, reset:0, runs:new Set()};
    const o = offerById[a.offer_id];
    s.appear++; s.runs.add(o.run_id);
    if (o.status==='chosen'){ s.decided++; if (o.chosen_name===a.name) s.chosen++; }
    if (o.status==='rerolled') s.rerolled++;
    if (o.status==='reset') s.reset++;
  }
  const rows = Object.values(S).map(s => ({...s, runs:s.runs.size, resets:s.rerolled+s.reset, rate: s.decided ? s.chosen/s.decided : 0}));
  rows.sort((a,b) => (a[sortKey] > b[sortKey] ? 1 : a[sortKey] < b[sortKey] ? -1 : 0) * sortDir);

  const avg = runs.length ? Math.round(runs.reduce((t,r)=>t+(r.duration_s||0),0)/runs.length) : null;
  const chosenN = offers.filter(o=>o.status==='chosen').length;
  const rerollN = offers.filter(o=>o.status==='rerolled').length, resetN = offers.filter(o=>o.status==='reset').length;
  $('sub').textContent = `数据库里共 ${finished.length} 局，按当前条件计入 ${runs.length} 局 · 生成于 __GENERATED__`;
  $('tiles').innerHTML = [
    ['计入局数', runs.length, `共 ${finished.length} 局`],
    ['平均存活', avg==null?'—':fmt(avg), `门槛 ${minS/60} 分钟`],
    ['三选一组数', offers.length, `已选 ${chosenN}`],
    ['重置次数', rerollN + resetN, `每局 ${runs.length?((rerollN+resetN)/runs.length).toFixed(1):'—'}`],
    ['见过的增益', rows.length, `出现 ${apps.length} 次`],
  ].map(([k,v,n])=>`<div class="tile"><div class="k">${k}</div><div class="v">${v}</div><div class="n">${n}</div></div>`).join('');

  const cols = [['name','增益',''],['appear','出现次数','num'],['runs','出现局数','num'],['chosen','被选次数','num'],
                ['rate','选取率',''],['resets','被重置','num'],['desc','描述','']];
  const maxRate = 1;
  $('boonTable').innerHTML = rows.length ? '<tr>' + cols.map(([k,l,c])=>`<th class="${c}" data-k="${k}">${l}${sortKey===k?(sortDir<0?' ↓':' ↑'):''}</th>`).join('') + '</tr>' +
    rows.map(r => `<tr><td>${r.name}</td><td class="num">${r.appear}</td><td class="num">${r.runs}</td><td class="num">${r.chosen}</td>
      <td><div class="bar" title="${r.name}：出现在已选择的 ${r.decided} 组里，选了 ${r.chosen} 次"><div class="t"><div class="f" style="width:${r.rate/maxRate*100}%"></div></div>
      <span class="l">${r.decided?pct(r.rate):'—'}</span></div></td><td class="num">${r.resets}</td><td class="desc">${desc[r.name]||''}</td></tr>`).join('')
    : '<tr><td class="empty">还没有符合条件的数据。打满门槛时长的一局之后再来看。</td></tr>';
  document.querySelectorAll('#boonTable th').forEach(th => th.onclick = () => {
    const k = th.dataset.k; if (k==='desc') return;
    sortDir = (sortKey===k) ? -sortDir : (k==='name' ? 1 : -1); sortKey = k; render(); });

  const recent = [...finished].reverse();
  $('runTable').innerHTML = recent.length ? '<tr><th>#</th><th>时间</th><th>任务</th><th>难度</th><th>文明</th><th class="num">存活</th><th>结果</th><th>奖牌</th><th class="num">三选一</th><th class="num">重置</th><th>计入</th></tr>' +
    recent.map(r => { const ro = D.offers.filter(o=>o.run_id===r.id), n = ro.length; const ok = ids.has(r.id);
      const rr = ro.filter(o=>o.status==='rerolled').length, rs = ro.filter(o=>o.status==='reset').length;
      return `<tr class="${ok?'':'muted'}"><td>${r.id}</td><td>${new Date(r.started_at*1000).toLocaleString('zh-CN',{hour12:false})}</td>
      <td>${r.mission||'—'}</td><td>${r.difficulty||'—'}</td><td>${civName(r.civ_key)}</td><td class="num">${fmt(r.duration_s)}</td>
      <td>${r.outcome||'—'}</td><td>${r.medal||'—'}</td><td class="num">${n}</td><td class="num">${rr + rs}</td><td>${ok?'✓':'—'}</td></tr>`; }).join('')
    : '<tr><td class="empty">还没有对局记录。</td></tr>';
}
['minMin','fCiv','fMission','fDiff'].forEach(id => $(id).oninput = render);
render();
</script></body></html>"""


def build(db, out, threshold=25):
    import datetime
    data = Store(db).export()
    civ = dict(CIV_NAMES)
    extra = os.path.join(HERE, "civ_names.json")
    if os.path.exists(extra):
        civ.update(json.load(open(extra, encoding="utf-8")))
    html = (TEMPLATE.replace("__DATA__", json.dumps(data, ensure_ascii=False))
            .replace("__CIV__", json.dumps(civ, ensure_ascii=False))
            .replace("__THRESHOLD__", str(threshold))
            .replace("__GENERATED__", datetime.datetime.now().strftime("%Y-%m-%d %H:%M")))
    with open(out, "w", encoding="utf-8") as f:
        f.write(html)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(HERE, "crucible.db"))
    ap.add_argument("--out", default=os.path.join(HERE, "dashboard.html"))
    ap.add_argument("--min", type=int, default=25, help="默认只算存活 ≥ 多少分钟的局（看板里也能改）")
    ap.add_argument("--no-open", action="store_true")
    a = ap.parse_args()
    p = build(a.db, a.out, a.min)
    print("已生成", p)
    if not a.no_open:
        webbrowser.open("file:///" + p.replace("\\", "/"))
