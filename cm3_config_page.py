"""The CM3 rate config page.

Kept out of app.py, which is already 1,600 lines with a 900-line HTML
string in the middle of it.

Design note: there is no modal and no save dialog. Rates are added from a
row that is always on screen, the impact of what you have typed is costed
as you type, and the resolver re-runs whenever you change a field. The
earlier version hid every action behind a button, which meant four clicks
to answer "what rate applies to Bihar on the 7th".
"""

CONFIG_HTML = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CM3 Rate Config</title>
<style>
:root{
  --bg:#f5f6fa; --bg2:#ffffff; --bg3:#ebedf3; --fg:#1a1d27; --fg2:#6b7085;
  --accent:#4a6adf; --green:#16a34a; --red:#dc2626; --yellow:#d97706;
  --border:#d5d8e3;
  font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){
  --bg:#0f1117; --bg2:#1a1d27; --bg3:#242836; --fg:#e1e4ed; --fg2:#8b90a0;
  --accent:#6c8cff; --green:#34d399; --red:#f87171; --yellow:#fbbf24;
  --border:#2a2e3d; color-scheme:dark;}}
:root[data-theme="dark"]{
  --bg:#0f1117; --bg2:#1a1d27; --bg3:#242836; --fg:#e1e4ed; --fg2:#8b90a0;
  --accent:#6c8cff; --green:#34d399; --red:#f87171; --yellow:#fbbf24;
  --border:#2a2e3d; color-scheme:dark;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font-size:14px}
.wrap{max-width:1240px;margin:0 auto;
  padding:20px max(16px,env(safe-area-inset-right,0px)) 70px max(16px,env(safe-area-inset-left,0px))}
h1{font-size:1.3rem;margin:0 0 4px}
a{color:var(--accent)}
.sub{color:var(--fg2);font-size:.82rem;margin-bottom:18px}
.card{background:var(--bg2);border:1px solid var(--border);border-radius:10px;padding:16px;margin-bottom:16px}
.card h2{font-size:.72rem;text-transform:uppercase;letter-spacing:.06em;color:var(--fg2);margin:0 0 12px}
table{width:100%;border-collapse:collapse;font-size:.82rem}
th{text-align:left;color:var(--fg2);font-weight:600;font-size:.66rem;text-transform:uppercase;letter-spacing:.04em;padding:6px 8px;border-bottom:1px solid var(--border)}
td{padding:5px 8px;border-bottom:1px solid var(--border);vertical-align:middle}
tbody tr:hover td{background:var(--bg3)}
.num{text-align:right;font-variant-numeric:tabular-nums}
.mono{font-variant-numeric:tabular-nums}
.pill{display:inline-block;padding:1px 7px;border-radius:99px;font-size:.64rem;font-weight:700;letter-spacing:.03em;cursor:pointer;border:none}
.prov{background:rgba(217,119,6,.16);color:var(--yellow)}
.conf{background:rgba(22,163,74,.16);color:var(--green)}
.closed td{color:var(--fg2)}
.closed td.v{text-decoration:line-through}
.warn{background:rgba(217,119,6,.12);border:1px solid var(--yellow);color:var(--yellow);padding:10px 12px;border-radius:8px;font-size:.8rem;margin-bottom:14px}
.ok{background:rgba(22,163,74,.12);border:1px solid var(--green);color:var(--green);padding:8px 12px;border-radius:8px;font-size:.78rem;margin-bottom:12px}
.live-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(185px,1fr));gap:10px}
.live{background:var(--bg3);border-radius:8px;padding:10px 12px}
.live .k{font-size:.64rem;text-transform:uppercase;letter-spacing:.04em;color:var(--fg2)}
.live .v{font-size:1.05rem;font-weight:700;margin-top:3px;font-variant-numeric:tabular-nums}
.live .m{font-size:.66rem;color:var(--fg2);margin-top:2px}
.notset{color:var(--yellow)}
button{font:inherit;font-weight:600;border:none;border-radius:7px;padding:6px 13px;cursor:pointer;background:var(--accent);color:#fff}
button.ghost{background:transparent;border:1px solid var(--border);color:var(--fg)}
button.link{background:none;border:none;color:var(--fg2);padding:2px 5px;font-size:.7rem;text-decoration:underline;cursor:pointer}
button.link:hover{color:var(--red)}
button:disabled{opacity:.45;cursor:not-allowed}
input,select{font:inherit;background:var(--bg);color:var(--fg);border:1px solid var(--border);border-radius:7px;padding:5px 8px;min-width:0;width:100%}
input:focus,select:focus{outline:2px solid var(--accent);outline-offset:-1px}
label{display:block;font-size:.63rem;text-transform:uppercase;letter-spacing:.05em;color:var(--fg2);margin-bottom:3px}
.addrow td{background:var(--bg3);border-top:2px solid var(--accent)}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end}
.row>div{flex:1;min-width:110px}
.kv{display:flex;justify-content:space-between;gap:12px;padding:3px 0;font-size:.79rem}
.kv span:last-child{font-variant-numeric:tabular-nums;font-weight:600}
.pos{color:var(--green)}.neg{color:var(--red)}
.tiny{font-size:.72rem;color:var(--fg2)}
.lvl{font-size:.66rem;color:var(--fg2)}
.scroll{overflow-x:auto}
</style>
</head>
<body>
<div class="wrap">
  <h1>CM3 Rate Config</h1>
  <div class="sub">
    Rates are <strong>superseded, never edited</strong> &mdash; a new value closes
    the old date range and opens a new one, so changing a rate today cannot move
    last month&rsquo;s CM3. Leave <em>To</em> blank for an open-ended rate, or set it
    for a bounded window that overlays the standing rate and then stops.
    &nbsp;<a href="/">&larr; dashboard</a>
  </div>
  <div id="msg"></div>

  <div class="card">
    <h2>What&rsquo;s live right now &middot; <span id="today"></span></h2>
    <div class="live-grid" id="live"></div>
  </div>

  <div class="card">
    <h2>Rate table &mdash; type in the last row to add one</h2>
    <div class="scroll"><table id="rates"></table></div>
    <div id="impact" style="margin-top:12px"></div>
  </div>

  <div class="card">
    <h2>Resolve a date</h2>
    <div class="row" style="margin-bottom:12px">
      <div><label>Date</label><input type="date" id="rDate" onchange="doResolve()"></div>
      <div><label>Product</label><select id="rProduct" onchange="doResolve()">
        <option>Arjuna Tea</option><option>Milk Tea</option></select></div>
      <div><label>State</label><select id="rState" onchange="doResolve()"></select></div>
    </div>
    <div id="resolveOut"></div>
  </div>
</div>
<script>
const STATES=['all','Maharashtra','Delhi NCR','Uttar Pradesh','West Bengal',
  'Karnataka','Tamil Nadu','Kerala','Bihar','APTS','Rajasthan','Jharkhand'];
let CFG=null, impactTimer=null, resolveTimer=null;

const money=n=>n==null?'\u2014':'\u20b9'+Math.round(n).toLocaleString('en-IN');
const signed=n=>n==null?'\u2014':(n>0?'+':'')+'\u20b9'+Math.round(n).toLocaleString('en-IN');
function fmtVal(metric,v){
  if(v==null)return 'not set';
  const kind=(CFG&&CFG.metrics[metric])?CFG.metrics[metric].kind:'rupee';
  return kind==='pct' ? (+(v*100).toFixed(4))+'%' : '\u20b9'+(+v);
}
// Feedback for an action goes NEXT TO the action, never to a banner at the
// top of the page. The add row sits below a long rate table, so a
// top-of-page error is off-screen for the person who caused it: a rejected
// Add looked like a button that simply did nothing.
function note(html,cls,where){
  const el=document.getElementById(where||'impact');
  if(!el)return;
  el.innerHTML=html?`<div class="${cls||'ok'}">${html}</div>`:'';
  if(html&&cls!=='warn')setTimeout(()=>{if(el.firstChild)el.innerHTML='';},6000);
}

async function load(keepAdd){
  const r=await fetch('/api/cm3/config');
  CFG=await r.json();
  if(CFG.error){document.getElementById('msg').innerHTML=
    '<div class="warn">'+CFG.error+'</div>';return;}
  document.getElementById('today').textContent=CFG.today;
  const d=document.getElementById('rDate');
  if(!d.value)d.value=CFG.today;
  const sel=document.getElementById('rState');
  if(!sel.options.length)sel.innerHTML=STATES.map(s=>`<option>${s}</option>`).join('');
  renderWarn(); renderLive(); renderRates(keepAdd); doResolve();
}

function renderWarn(){
  // The only thing the top banner is for: a standing gap in the config,
  // not feedback about something you just clicked.
  const el=document.getElementById('msg');
  if(!CFG.missing.length){return;}
  const names=CFG.missing.map(m=>CFG.metrics[m].label).join(', ');
  // Stated plainly rather than hidden: with a rate missing, Total Costs
  // and CM3 are not computed at all, because a partial sum would read as
  // a much better CM3 than reality.
  el.innerHTML='<div class="warn"><strong>'+names+'</strong> has no rate for today. '+
    'Until it is set, <strong>Total Costs and CM3 are not calculated</strong> for '+
    'December onwards &mdash; the P&amp;L shows &ldquo;rate not set&rdquo; rather than a '+
    'partial total, which would look far better than reality.</div>';
}

function renderLive(){
  // A metric can resolve differently per product -- COGS always does --
  // so a single figure is only shown when every product agrees.
  document.getElementById('live').innerHTML=Object.keys(CFG.metrics).map(m=>{
    const v=CFG.live[m]||{}, label=CFG.metrics[m].label;
    if(v.uniform){
      const unset=v.value==null;
      const meta=unset?'needs confirmation':`${v.scope} &middot; since ${v.effective_from}`;
      return `<div class="live"><div class="k">${label}</div>
        <div class="v ${unset?'notset':''}">${unset?'\u26a0 NOT SET':fmtVal(m,v.value)}</div>
        <div class="m">${meta}${(!unset&&v.provisional)?
          ' &middot; <span class="pill prov">provisional</span>':''}</div></div>`;
    }
    const parts=Object.entries(v.by_product||{}).map(([p,x])=>{
      const u=x.value==null;
      return `<div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline">
        <span class="m">${p}</span>
        <span class="v ${u?'notset':''}" style="font-size:.95rem">${
          u?'\u26a0 not set':fmtVal(m,x.value)}</span></div>`;}).join('');
    return `<div class="live"><div class="k">${label}</div>
      <div style="margin-top:4px">${parts}</div></div>`;
  }).join('');
}

function renderRates(keepAdd){
  const ms=Object.keys(CFG.metrics);
  const byMetric={};
  CFG.rates.forEach(r=>{(byMetric[r.metric]=byMetric[r.metric]||[]).push(r)});
  let h='<thead><tr><th>Metric</th><th class="num">Value</th><th>Product</th>'+
        '<th>State</th><th>From</th><th>To</th><th>Confirmed by</th><th></th></tr></thead><tbody>';
  for(const m of ms){
    const rows=byMetric[m]||[];
    if(!rows.length){
      h+=`<tr><td>${CFG.metrics[m].label}</td><td colspan="7" class="notset">no rate set</td></tr>`;
      continue;
    }
    rows.forEach(r=>{
      const open=!r.effective_to;
      // A bounded rate is an overlay, not a closed one -- say which.
      const bounded=!!r.effective_to && !r.superseded_by;
      h+=`<tr class="${(!open&&r.superseded_by)?'closed':''}">
        <td>${CFG.metrics[m].label}</td>
        <td class="num v">${fmtVal(m,r.value)}</td>
        <td>${r.product}</td><td>${r.state}</td>
        <td class="mono">${r.effective_from}</td>
        <td class="mono">${r.effective_to
            ? r.effective_to+(bounded?' <span class="tiny">(window)</span>':'')
            : '<span class="tiny">open</span>'}</td>
        <td>${r.confirmed_by
            ? `<span class="pill conf">${r.confirmed_by}</span>`
            : `<button class="pill prov" onclick="confirmRate(${r.id},'${m}')"
                 title="Click to record who confirmed this">provisional</button>`}</td>
        <td><button class="link" onclick="del(${r.id})"
             title="For a typo. This DOES rewrite history.">delete</button></td></tr>`;
    });
  }
  // Always-present add row: no modal, no "add" button to find first.
  h+=`<tr class="addrow">
    <td><select id="aMetric" onchange="queueImpact()">
      ${ms.map(m=>`<option value="${m}">${CFG.metrics[m].label}</option>`).join('')}
    </select></td>
    <td><input id="aValue" placeholder="111 or 0.038" oninput="queueImpact()"
        onkeydown="if(event.key==='Enter')save()"></td>
    <td><select id="aProduct" onchange="queueImpact()">
      <option value="all">all</option><option>Arjuna Tea</option><option>Milk Tea</option></select></td>
    <td><select id="aState" onchange="queueImpact()">
      ${STATES.map(s=>`<option value="${s}">${s}</option>`).join('')}</select></td>
    <td><input type="date" id="aFrom" value="${CFG.today}" onchange="queueImpact()"></td>
    <td><input type="date" id="aTo" placeholder="open" onchange="queueImpact()"></td>
    <td><input id="aBy" placeholder="who confirmed *" required
        oninput="this.style.borderColor=this.value.trim()?'':'var(--red)'"
        style="border-color:var(--red)"></td>
    <td><button id="saveBtn" onclick="save()">Add</button></td></tr>`;
  document.getElementById('rates').innerHTML=h+'</tbody>';
  if(keepAdd)Object.entries(keepAdd).forEach(([k,v])=>{
    const el=document.getElementById(k); if(el)el.value=v;});
}

async function confirmRate(id,metric){
  const who=prompt('Who confirmed this rate?');
  if(!who)return;
  // No update path exists on purpose, so confirming re-states the rate
  // from its own start date with a name attached.
  const r=CFG.rates.find(x=>x.id===id);
  await fetch('/api/cm3/rates/'+id,{method:'DELETE'});
  const res=await fetch('/api/cm3/rates',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({metric:r.metric,value:r.value,product:r.product,
      state:r.state,effective_from:r.effective_from,
      effective_to:r.effective_to,note:r.note,confirmed_by:who})});
  const d=await res.json();
  if(d.error)note(d.error,'warn'); else note('Confirmed by '+who+'.');
  load();
}

async function del(id){
  if(!confirm('Delete this rate?\n\nSuperseding is usually what you want -- it keeps '+
    'the old rate on the days it applied. Deleting rewrites history: every day this '+
    'rate covered is recalculated.'))return;
  await fetch('/api/cm3/rates/'+id,{method:'DELETE'});
  note('Rate deleted.'); load();
}

function addForm(){
  return {metric:document.getElementById('aMetric').value,
    value:document.getElementById('aValue').value,
    product:document.getElementById('aProduct').value,
    state:document.getElementById('aState').value,
    effective_from:document.getElementById('aFrom').value,
    effective_to:document.getElementById('aTo').value,
    confirmed_by:document.getElementById('aBy').value};
}

function queueImpact(){clearTimeout(impactTimer);impactTimer=setTimeout(showImpact,300);}

async function showImpact(){
  const f=addForm(), el=document.getElementById('impact');
  if(f.value===''){el.innerHTML='<div class="tiny">Type a value above to see '+
    'what it would do before you add it.</div>';return;}
  const q=new URLSearchParams({metric:f.metric,value:f.value,from:f.effective_from,
    product:f.product,state:f.state});
  if(f.effective_to)q.set('to',f.effective_to);
  const r=await fetch('/api/cm3/impact?'+q); const d=await r.json();
  if(d.error){el.innerHTML='<div class="warn">'+d.error+'</div>';return;}
  if(!d.rows){
    // Why nothing moves is more useful than "0 rows": almost always the
    // dates are outside the calculated period rather than the rate being
    // wrong. Frozen history never responds to a rate.
    el.innerHTML=`<div class="tiny">No calculated rows between
      <strong>${f.effective_from}</strong> and
      <strong>${f.effective_to||'open'}</strong> for that scope, so nothing moves.
      Days before 1 December are frozen and never respond to a rate change.</div>`;
    return;}
  const cls=d.delta==null?'':(d.delta>0?'pos':'neg');
  el.innerHTML=`<div style="background:var(--bg3);border-radius:8px;padding:10px 12px">
    <div class="kv"><span>Would affect</span><span>${d.days} days &middot; ${d.rows} rows &middot; ${Math.round(d.units).toLocaleString('en-IN')} units</span></div>
    <div class="kv"><span>You asked from</span><span class="mono">${f.effective_from} &rarr; ${f.effective_to||'open'}</span></div>
    <div class="kv"><span>Calculated data covers</span><span class="mono">${d.from} &rarr; ${d.to}</span></div>
    <div class="kv"><span>CM3 now</span><span>${d.before==null?'not calculable':money(d.before)}</span></div>
    <div class="kv"><span>CM3 after</span><span>${money(d.after)}</span></div>
    <div class="kv"><span>Change</span><span class="${cls}">${d.delta==null?'\u2014':signed(d.delta)}</span></div>
    ${d.before==null?'<div class="tiny" style="margin-top:6px">No &ldquo;before&rdquo; figure: '+
      'a rate is still missing, so CM3 cannot be calculated yet. Adding this may be '+
      'what makes it calculable.</div>':''}</div>`;
}

async function save(){
  const btn=document.getElementById('saveBtn'); btn.disabled=true;
  const f=addForm();
  if(f.value===''){note('Enter a value first.','warn');btn.disabled=false;return;}
  // Required, and checked here so the reason appears next to the field
  // rather than after a round-trip. A rate is a claim about money, and
  // the one thing the old spreadsheet could never answer was who decided
  // it -- 163/83 sat in its Setup tab for months, attributable to nobody.
  if(!f.confirmed_by.trim()){
    note('<strong>Confirmed by</strong> is required — name who '+
         'confirmed this rate. Every rate has to be attributable to a '+
         'person.','warn');
    btn.disabled=false;
    const el=document.getElementById('aBy'); if(el)el.focus();
    return;
  }
  const r=await fetch('/api/cm3/rates',{method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify(f)});
  const d=await r.json(); btn.disabled=false;
  if(d.error){note(d.error,'warn');return;}
  const bits=[];
  if(d.replaced)bits.push('replaced the rate that started the same day');
  if(d.closed)bits.push(`closed ${d.closed} earlier rate`);
  if(f.effective_to)bits.push('bounded window \u2014 the standing rate resumes after it');
  note(`Added ${CFG.metrics[f.metric].label} = ${f.value}`+
       (bits.length?` (${bits.join('; ')})`:'')+'.');
  load({aMetric:f.metric,aFrom:f.effective_from});
}

function doResolve(){clearTimeout(resolveTimer);resolveTimer=setTimeout(runResolve,150);}

async function runResolve(){
  if(!CFG)return;
  const q=new URLSearchParams({date:document.getElementById('rDate').value,
    product:document.getElementById('rProduct').value,
    state:document.getElementById('rState').value});
  const el=document.getElementById('resolveOut');
  const r=await fetch('/api/cm3/resolve?'+q); const d=await r.json();
  if(d.error){el.innerHTML='<div class="warn">'+d.error+'</div>';return;}
  const LVL={1:'state + product + date',2:'state + date',3:'product + date',4:'date range only'};
  let h='<div class="scroll"><table><thead><tr><th>Metric</th><th class="num">Resolved</th>'+
        '<th>Why</th></tr></thead><tbody>';
  for(const m of Object.keys(CFG.metrics)){
    const v=d.rates[m]||{};
    h+=`<tr><td>${CFG.metrics[m].label}</td>
      <td class="num ${v.value==null?'notset':''}">${v.value==null?'not set':fmtVal(m,v.value)}</td>
      <td class="lvl">${v.level?LVL[v.level]+' (level '+v.level+')'+
        (v.effective_to?' &middot; bounded window':''):'\u2014 no rate covers this date'}</td></tr>`;
  }
  h+='</tbody></table></div>';

  if(!d.rows.length){
    h+='<div class="tiny" style="margin-top:10px">No rows for that date and scope. '+
       'Imported history runs from 2 June to 7 December.</div>';
  }else{
    // The reconciliation column is the point of this panel: it turns each
    // phase's "check a day against the sheet row by row" into one glance.
    h+='<div class="scroll" style="margin-top:12px"><table><thead><tr><th>Acc</th><th>State</th>'+
       '<th class="num">Units</th><th class="num">Gross</th><th class="num">Computed CM3</th>'+
       '<th class="num">Sheet CM3</th><th class="num">Diff</th></tr></thead><tbody>';
    let tc=0,ts=0,anyMissing=false,frozen=0;
    d.rows.forEach(x=>{
      if(x.frozen)frozen++;
      if(x.computed_cm3!=null)tc+=x.computed_cm3; else anyMissing=true;
      if(x.sheet_cm3!=null)ts+=x.sheet_cm3;
      const dc=x.diff==null?'':(Math.abs(x.diff)<0.01?'pos':'neg');
      h+=`<tr><td>${x.account||'\u2014'}</td><td>${x.state}</td>
        <td class="num">${x.units}</td><td class="num">${money(x.gross)}</td>
        <td class="num">${x.computed_cm3==null?
          '<span class="notset">rate not set</span>':money(x.computed_cm3)}</td>
        <td class="num">${money(x.sheet_cm3)}</td>
        <td class="num ${dc}">${x.diff==null?'\u2014':signed(x.diff)}</td></tr>`;});
    h+=`<tr style="font-weight:700"><td colspan="4">TOTAL</td>
      <td class="num">${anyMissing?'<span class="notset">not calculable</span>':money(tc)}</td>
      <td class="num">${money(ts)}</td>
      <td class="num">${anyMissing?'\u2014':signed(tc-ts)}</td></tr></tbody></table></div>`;
    h+=`<div class="tiny" style="margin-top:8px">${
      frozen===d.rows.length
      ? 'These rows are <strong>frozen</strong> &mdash; imported from the sheet and '+
        'reported exactly as it stood, so Computed and Sheet agree by construction.'
      : 'Diff is expected to be non-zero from 1 December: the sheet hand-typed its '+
        'rates per cell, so the computed figure is the corrected one.'}</div>`;
  }
  el.innerHTML=h;
}

load();
</script>
</body>
</html>'''
