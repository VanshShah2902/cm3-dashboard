"""CM3 Intraday Dashboard — Flask web service."""
import os
import io
import json
import hashlib
import hmac
import threading
import time
from datetime import datetime, timedelta

from flask import Flask, request, jsonify, send_file, render_template_string
from dotenv import load_dotenv
load_dotenv()

from config import API_SECRET, ACCOUNTS, NAME_TO_CM3
from data_fetch import fetch_meta_spend, fetch_meta_spend_hourly, fetch_shopify_orders, fetch_meta_cvr, fetch_meta_campaign_insights
from cm3_engine import build_campaign_dict, process_orders, build_tables, build_delta_tables

app = Flask(__name__)

_cache = {}
_cache_lock = threading.Lock()

def _ist_now():
    from datetime import timezone
    return datetime.now(timezone(timedelta(hours=5, minutes=30)))

def _run_cm3(date_str=None):
    now = _ist_now()
    if date_str is None:
        date_str = now.strftime('%Y-%m-%d')
    yest_str = (datetime.strptime(date_str, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')

    shared = _get_shared_data(date_str)
    spend = shared['spend']
    campaigns = shared['campaigns']
    today_df = shared['today_df']

    print(f"[CM3] Fetching yesterday orders for {yest_str}...")
    yest_orders = fetch_shopify_orders(yest_str)
    yest_df = process_orders(yest_orders, campaigns, yest_str)
    print(f"[CM3] Yesterday matched: {len(yest_df)}")

    tables = build_tables(today_df, yest_df, spend, campaigns, date_str, yest_str)
    return tables


_shared = {}
_shared_lock = threading.Lock()

def _get_shared_data(date_str):
    """Fetch spend + orders once, share between CM3 and Delta."""
    with _shared_lock:
        cached = _shared.get(date_str)
        if cached and (time.time() - cached['ts']) < 90:
            return cached['data']

    print(f"[Shared] Fetching spend + orders for {date_str}...")
    spend = fetch_meta_spend(date_str)
    campaigns = build_campaign_dict(spend)
    today_orders = fetch_shopify_orders(date_str)
    today_df = process_orders(today_orders, campaigns, date_str)
    data = {'spend': spend, 'campaigns': campaigns, 'today_orders': today_orders, 'today_df': today_df}

    with _shared_lock:
        _shared[date_str] = {'data': data, 'ts': time.time()}
    return data


def _run_delta(date_str=None, shared=None):
    now = _ist_now()
    if date_str is None:
        date_str = now.strftime('%Y-%m-%d')

    print(f"[Delta] Fetching hourly spend for {date_str}...")
    hourly_spend = fetch_meta_spend_hourly(date_str)
    print(f"[Delta] Hourly spend rows: {len(hourly_spend)}")

    if shared is None:
        shared = _get_shared_data(date_str)

    slots = build_delta_tables(shared['today_df'], hourly_spend, shared['campaigns'], date_str)
    return {'date': date_str, 'slots': slots}


def get_cm3(date_str=None, fresh=False):
    now = _ist_now()
    if date_str is None:
        date_str = now.strftime('%Y-%m-%d')

    if fresh:
        with _shared_lock:
            _shared.pop(date_str, None)

    if not fresh:
        with _cache_lock:
            cached = _cache.get(date_str)
            if cached and (time.time() - cached['ts']) < 90:
                return cached['data']

    data = _run_cm3(date_str)
    with _cache_lock:
        _cache[date_str] = {'data': data, 'ts': time.time()}
    return data


def get_delta(date_str=None, fresh=False):
    now = _ist_now()
    if date_str is None:
        date_str = now.strftime('%Y-%m-%d')

    if fresh:
        with _shared_lock:
            _shared.pop(date_str, None)

    cache_key = f"delta_{date_str}"
    if not fresh:
        with _cache_lock:
            cached = _cache.get(cache_key)
            if cached and (time.time() - cached['ts']) < 300:
                return cached['data']

    data = _run_delta(date_str)
    with _cache_lock:
        _cache[cache_key] = {'data': data, 'ts': time.time()}
    return data


def _run_cvr(date_str=None):
    now = _ist_now()
    if date_str is None:
        date_str = now.strftime('%Y-%m-%d')
    yest_str = (datetime.strptime(date_str, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')

    print(f"[CVR] Fetching Meta CVR for {date_str} and {yest_str}...")
    today_cvr = fetch_meta_cvr(date_str)
    yest_cvr = fetch_meta_cvr(yest_str)

    shared = _get_shared_data(date_str)
    today_df = shared['today_df']

    yest_orders = fetch_shopify_orders(yest_str)
    yest_campaigns = build_campaign_dict(fetch_meta_spend(yest_str))
    yest_df = process_orders(yest_orders, yest_campaigns, yest_str)

    from config import NAME_TO_SHORT
    today_by_acc = {}
    for r in today_cvr:
        today_by_acc[r['short']] = r
    yest_by_acc = {}
    for r in yest_cvr:
        yest_by_acc[r['short']] = r

    shopify_today_acc = {}
    shopify_yest_acc = {}
    if len(today_df) > 0:
        from config import CM3_TO_SHORT
        for acc, grp in today_df.groupby('acc'):
            short = CM3_TO_SHORT.get(acc, acc)
            shopify_today_acc[short] = len(grp)
    if len(yest_df) > 0:
        from config import CM3_TO_SHORT
        for acc, grp in yest_df.groupby('acc'):
            short = CM3_TO_SHORT.get(acc, acc)
            shopify_yest_acc[short] = len(grp)

    acc_order = ['MA1', 'MA2', 'MA3', 'MA4', 'FA1', 'FA2', 'FA3', 'FA4', 'FA5']
    rows = []
    tot_y = {'clicks': 0, 'purch': 0, 'orders': 0}
    tot_t = {'clicks': 0, 'purch': 0, 'orders': 0}

    for short in acc_order:
        y = yest_by_acc.get(short, {})
        t = today_by_acc.get(short, {})
        y_clicks = y.get('link_clicks', 0)
        y_purch = y.get('purchases', 0)
        y_orders = shopify_yest_acc.get(short, 0)
        t_clicks = t.get('link_clicks', 0)
        t_purch = t.get('purchases', 0)
        t_orders = shopify_today_acc.get(short, 0)

        if y_clicks == 0 and t_clicks == 0 and y_purch == 0 and t_purch == 0:
            continue

        y_real = round(y_purch / y_clicks * 100, 2) if y_clicks > 0 else 0
        y_final = round(y_orders / y_clicks * 100, 2) if y_clicks > 0 else 0
        t_real = round(t_purch / t_clicks * 100, 2) if t_clicks > 0 else 0
        t_final = round(t_orders / t_clicks * 100, 2) if t_clicks > 0 else 0

        rows.append({
            'account': short,
            'y_clicks': y_clicks, 'y_purch': y_purch, 'y_orders': y_orders,
            'y_real': y_real, 'y_final': y_final,
            't_clicks': t_clicks, 't_purch': t_purch, 't_orders': t_orders,
            't_real': t_real, 't_final': t_final,
            'y_spend': round(y.get('spend', 0)), 't_spend': round(t.get('spend', 0)),
        })
        tot_y['clicks'] += y_clicks; tot_y['purch'] += y_purch; tot_y['orders'] += y_orders
        tot_t['clicks'] += t_clicks; tot_t['purch'] += t_purch; tot_t['orders'] += t_orders

    totals = {
        'y_clicks': tot_y['clicks'], 'y_purch': tot_y['purch'], 'y_orders': tot_y['orders'],
        'y_real': round(tot_y['purch'] / tot_y['clicks'] * 100, 2) if tot_y['clicks'] > 0 else 0,
        'y_final': round(tot_y['orders'] / tot_y['clicks'] * 100, 2) if tot_y['clicks'] > 0 else 0,
        't_clicks': tot_t['clicks'], 't_purch': tot_t['purch'], 't_orders': tot_t['orders'],
        't_real': round(tot_t['purch'] / tot_t['clicks'] * 100, 2) if tot_t['clicks'] > 0 else 0,
        't_final': round(tot_t['orders'] / tot_t['clicks'] * 100, 2) if tot_t['clicks'] > 0 else 0,
    }

    today_dt = datetime.strptime(date_str, '%Y-%m-%d')
    yest_dt = datetime.strptime(yest_str, '%Y-%m-%d')

    return {
        'rows': rows, 'totals': totals,
        'today_label': f"{today_dt.day} {today_dt.strftime('%b')}",
        'yest_label': f"{yest_dt.day} {yest_dt.strftime('%b')}",
        'date': date_str,
    }


def get_cvr(date_str=None, fresh=False):
    now = _ist_now()
    if date_str is None:
        date_str = now.strftime('%Y-%m-%d')

    if fresh:
        with _shared_lock:
            _shared.pop(date_str, None)

    cache_key = f"cvr_{date_str}"
    if not fresh:
        with _cache_lock:
            cached = _cache.get(cache_key)
            if cached and (time.time() - cached['ts']) < 90:
                return cached['data']

    data = _run_cvr(date_str)
    with _cache_lock:
        _cache[cache_key] = {'data': data, 'ts': time.time()}
    return data


DASHBOARD_HTML = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CM3 Intraday</title>
<style>
:root {
  --bg: #f5f6fa;
  --bg2: #ffffff;
  --bg3: #ebedf3;
  --fg: #1a1d27;
  --fg2: #6b7085;
  --accent: #4a6adf;
  --accent2: #3a56c5;
  --green: #16a34a;
  --red: #dc2626;
  --yellow: #d97706;
  --border: #d5d8e3;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #0f1117; --bg2: #1a1d27; --bg3: #242836;
    --fg: #e1e4ed; --fg2: #8b90a0;
    --accent: #6c8cff; --accent2: #4a6adf;
    --green: #34d399; --red: #f87171; --yellow: #fbbf24;
    --border: #2a2e3d; color-scheme: dark;
  }
}
:root[data-theme="dark"] {
  --bg: #0f1117; --bg2: #1a1d27; --bg3: #242836;
  --fg: #e1e4ed; --fg2: #8b90a0;
  --accent: #6c8cff; --accent2: #4a6adf;
  --green: #34d399; --red: #f87171; --yellow: #fbbf24;
  --border: #2a2e3d; color-scheme: dark;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background: var(--bg); color: var(--fg); min-height: 100vh; }
.container { max-width: 1200px; margin: 0 auto; padding: 16px; }

/* Header */
.header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 24px; padding: 16px 20px; background: var(--bg2); border-radius: 12px; border: 1px solid var(--border); }
.header h1 { font-size: 1.3rem; font-weight: 700; }
.header h1 span { color: var(--accent); }
.header-right { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.date-pick { background: var(--bg3); border: 1px solid var(--border); color: var(--fg); padding: 6px 12px; border-radius: 8px; font-size: 0.85rem; }
.btn { padding: 8px 16px; border-radius: 8px; border: none; cursor: pointer; font-size: 0.85rem; font-weight: 600; transition: all 0.2s; }
.btn-primary { background: var(--accent); color: #fff; }
.btn-primary:hover { background: var(--accent2); }
.btn-secondary { background: var(--bg3); color: var(--fg); border: 1px solid var(--border); }
.btn-secondary:hover { background: var(--border); }

/* Stats bar */
.stats-bar { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 12px; margin-bottom: 24px; }
.stat-card { background: var(--bg2); padding: 14px 16px; border-radius: 10px; border: 1px solid var(--border); }
.stat-card .label { font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--fg2); margin-bottom: 4px; }
.stat-card .value { font-size: 1.2rem; font-weight: 700; }

/* Table sections */
.section { margin-bottom: 28px; }
.section-title { font-size: 1rem; font-weight: 700; margin-bottom: 10px; display: flex; align-items: center; gap: 8px; }
.section-title .badge { font-size: 0.7rem; padding: 2px 8px; border-radius: 999px; background: var(--accent); color: #fff; font-weight: 600; }

.tbl-wrap { overflow-x: auto; border-radius: 10px; border: 1px solid var(--border); }
table { width: 100%; border-collapse: collapse; font-size: 0.82rem; }
thead th { background: var(--bg3); padding: 10px 12px; text-align: left; font-weight: 600; color: var(--fg2); font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.04em; white-space: nowrap; position: sticky; top: 0; }
thead th.num { text-align: right; }
tbody td { padding: 8px 12px; border-top: 1px solid var(--border); white-space: nowrap; }
tbody td.num { text-align: right; font-variant-numeric: tabular-nums; }
tbody tr:hover { background: rgba(108, 140, 255, 0.06); }
tfoot td { padding: 10px 12px; border-top: 2px solid var(--border); font-weight: 700; background: var(--bg3); }
tfoot td.num { text-align: right; }

.up { color: var(--green); }
.down { color: var(--red); }
.even { color: var(--fg2); }

/* Tabs */
.tabs { display: flex; gap: 4px; margin-bottom: 20px; background: var(--bg2); padding: 4px; border-radius: 10px; border: 1px solid var(--border); }
.tab { flex: 1; padding: 10px 16px; border: none; background: transparent; color: var(--fg2); font-size: 0.85rem; font-weight: 600; border-radius: 8px; cursor: pointer; transition: all 0.2s; }
.tab.active { background: var(--accent); color: #fff; }
.tab:not(.active):hover { background: var(--bg3); color: var(--fg); }

/* Slot header */
.slot-header { background: var(--accent); color: #fff; padding: 12px 18px; border-radius: 10px; margin: 24px 0 12px 0; font-size: 1rem; font-weight: 700; display: flex; justify-content: space-between; align-items: center; }
.slot-header .slot-stats { font-size: 0.82rem; font-weight: 400; opacity: 0.9; }

/* Slot picker */
.slot-picker { background: var(--bg2); padding: 14px 18px; border-radius: 10px; border: 1px solid var(--border); margin-bottom: 16px; display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.slot-picker label { font-weight: 600; font-size: 0.85rem; white-space: nowrap; }
.slot-picker select { flex: 1; min-width: 140px; background: var(--bg3); border: 1px solid var(--border); color: var(--fg); padding: 8px 12px; border-radius: 8px; font-size: 0.85rem; cursor: pointer; }
.slot-picker .vs { font-weight: 700; color: var(--accent); font-size: 0.9rem; }

/* Compare layout */
.compare-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
.compare-col { min-width: 0; }
@media (max-width: 900px) {
  .compare-grid { grid-template-columns: 1fr; }
}

/* Loading */
.loading { display: flex; align-items: center; justify-content: center; padding: 60px 20px; flex-direction: column; gap: 16px; }
.spinner { width: 36px; height: 36px; border: 3px solid var(--border); border-top-color: var(--accent); border-radius: 50%; animation: spin 0.8s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
.loading-text { color: var(--fg2); font-size: 0.9rem; }

/* Footer */
.footer { text-align: center; padding: 20px; color: var(--fg2); font-size: 0.75rem; border-top: 1px solid var(--border); margin-top: 20px; }

@media (max-width: 600px) {
  .header { flex-direction: column; align-items: flex-start; }
  .stats-bar { grid-template-columns: repeat(2, 1fr); }
  table { font-size: 0.75rem; }
  thead th, tbody td, tfoot td { padding: 6px 8px; }
}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>CM3 <span>Intraday</span></h1>
    <div class="header-right">
      <input type="date" id="datePick" class="date-pick">
      <button class="btn btn-primary" onclick="manualRefresh()">Refresh</button>
      <button class="btn btn-secondary" onclick="downloadExcel()">Download Excel</button>
      <button class="btn btn-secondary" id="themeBtn" onclick="toggleTheme()" title="Toggle theme">☀️</button>
    </div>
  </div>
  <div class="tabs">
    <button class="tab active" id="tabAt" onclick="switchTab('at')">AT</button>
    <button class="tab" id="tabMt" onclick="switchTab('mt')">MT</button>
    <button class="tab" id="tabDelta" onclick="switchTab('delta')">Delta (Hourly)</button>
    <button class="tab" id="tabCvr" onclick="switchTab('cvr')">CVR</button>
    <button class="tab" id="tabTop20" onclick="switchTab('top20')">Top 20</button>
  </div>
  <div id="content">
    <div class="loading">
      <div class="spinner"></div>
      <div class="loading-text">Fetching Meta spend & Shopify orders...</div>
    </div>
  </div>
  <div class="footer">CM3 Intraday Dashboard &bull; Data: Meta Marketing API + Shopify &bull; MA1-MA4, FA1-FA5</div>
</div>

<script>
const F = n => n != null ? n.toLocaleString('en-IN') : '—';
let currentTab = 'at';

function datePick() {
  return document.getElementById('datePick').value || '';
}

function switchTab(tab) {
  currentTab = tab;
  document.getElementById('tabAt').classList.toggle('active', tab === 'at');
  document.getElementById('tabMt').classList.toggle('active', tab === 'mt');
  document.getElementById('tabDelta').classList.toggle('active', tab === 'delta');
  document.getElementById('tabCvr').classList.toggle('active', tab === 'cvr');
  document.getElementById('tabTop20').classList.toggle('active', tab === 'top20');
  loadCurrent();
}

let isFresh = false;

async function loadCurrent() {
  if (currentTab === 'at' || currentTab === 'mt') await loadCm3();
  else if (currentTab === 'delta') await loadDelta();
  else if (currentTab === 'cvr') await loadCvr();
  else if (currentTab === 'top20') await loadTop20();
  isFresh = false;
}

function manualRefresh() {
  isFresh = true;
  loadCurrent();
}

// One /api/cm3 payload carries both AT and MT, so switching between those
// two tabs re-renders from cache instead of refetching.
let cm3Cache = null;
let cm3CacheKey = '';

async function loadCm3() {
  const el = document.getElementById('content');
  const d = datePick();
  if (!isFresh && cm3Cache && cm3CacheKey === d) {
    render(cm3Cache, currentTab);
    return;
  }
  el.innerHTML = '<div class="loading"><div class="spinner"></div><div class="loading-text">Fetching CM3 report...</div></div>';
  try {
    let url = d ? `/api/cm3?date=${d}` : '/api/cm3';
    if (isFresh) url += (url.includes('?') ? '&' : '?') + 'fresh=1';
    const r = await fetch(url);
    const j = await r.json();
    if (j.error) throw new Error(j.error);
    cm3Cache = j;
    cm3CacheKey = d;
    render(j, currentTab);
  } catch(e) {
    el.innerHTML = `<div class="loading"><div class="loading-text" style="color:var(--red)">Error: ${e.message}</div></div>`;
  }
}

async function loadDelta() {
  const el = document.getElementById('content');
  el.innerHTML = '<div class="loading"><div class="spinner"></div><div class="loading-text">Fetching hourly delta data...</div></div>';
  try {
    const d = datePick();
    let url = d ? `/api/delta?date=${d}` : '/api/delta';
    if (isFresh) url += (url.includes('?') ? '&' : '?') + 'fresh=1';
    const r = await fetch(url);
    const j = await r.json();
    if (j.error) throw new Error(j.error);
    renderDelta(j);
  } catch(e) {
    el.innerHTML = `<div class="loading"><div class="loading-text" style="color:var(--red)">Error: ${e.message}</div></div>`;
  }
}

async function loadCvr() {
  const el = document.getElementById('content');
  el.innerHTML = '<div class="loading"><div class="spinner"></div><div class="loading-text">Fetching CVR data...</div></div>';
  try {
    const d = datePick();
    let url = d ? `/api/cvr?date=${d}` : '/api/cvr';
    if (isFresh) url += (url.includes('?') ? '&' : '?') + 'fresh=1';
    const r = await fetch(url);
    const j = await r.json();
    if (j.error) throw new Error(j.error);
    renderCvr(j);
  } catch(e) {
    el.innerHTML = `<div class="loading"><div class="loading-text" style="color:var(--red)">Error: ${e.message}</div></div>`;
  }
}

function renderCvr(d) {
  const el = document.getElementById('content');
  if (!d.rows || d.rows.length === 0) {
    el.innerHTML = '<div class="loading"><div class="loading-text">No CVR data available yet.</div></div>';
    return;
  }
  const P = v => v != null ? v.toFixed(2) + '%' : '—';
  const yL = d.yest_label || 'Yesterday';
  const tL = d.today_label || 'Today';

  let html = '<div class="section"><div class="section-title">Conversion Rates</div>';
  html += '<div class="tbl-wrap"><table><thead>';
  html += `<tr><th rowspan="2">Account</th><th colspan="4" style="text-align:center;border-bottom:1px solid var(--border)">${yL}</th><th colspan="4" style="text-align:center;border-bottom:1px solid var(--border)">${tL}</th></tr>`;
  html += '<tr><th class="num">Clicks</th><th class="num">Panel CVR</th><th class="num">Orders</th><th class="num">Real CVR</th><th class="num">Clicks</th><th class="num">Panel CVR</th><th class="num">Orders</th><th class="num">Real CVR</th></tr>';
  html += '</thead><tbody>';
  for (const r of d.rows) {
    const yrCls = r.y_real >= 2 ? 'up' : r.y_real < 1 ? 'down' : '';
    const yfCls = r.y_final >= 2 ? 'up' : r.y_final < 1 ? 'down' : '';
    const trCls = r.t_real >= 2 ? 'up' : r.t_real < 1 ? 'down' : '';
    const tfCls = r.t_final >= 2 ? 'up' : r.t_final < 1 ? 'down' : '';
    html += `<tr><td><b>${r.account}</b></td>`;
    html += `<td class="num">${F(r.y_clicks)}</td><td class="num ${yrCls}"><b>${P(r.y_real)}</b></td><td class="num">${F(r.y_orders)}</td><td class="num ${yfCls}"><b>${P(r.y_final)}</b></td>`;
    html += `<td class="num">${F(r.t_clicks)}</td><td class="num ${trCls}"><b>${P(r.t_real)}</b></td><td class="num">${F(r.t_orders)}</td><td class="num ${tfCls}"><b>${P(r.t_final)}</b></td>`;
    html += '</tr>';
  }
  html += '</tbody>';
  if (d.totals) {
    const t = d.totals;
    html += '<tfoot><tr><td><b>Total</b></td>';
    html += `<td class="num">${F(t.y_clicks)}</td><td class="num"><b>${P(t.y_real)}</b></td><td class="num">${F(t.y_orders)}</td><td class="num"><b>${P(t.y_final)}</b></td>`;
    html += `<td class="num">${F(t.t_clicks)}</td><td class="num"><b>${P(t.t_real)}</b></td><td class="num">${F(t.t_orders)}</td><td class="num"><b>${P(t.t_final)}</b></td>`;
    html += '</tr></tfoot>';
  }
  html += '</table></div></div>';
  el.innerHTML = html;
}

function downloadExcel() {
  const d = datePick();
  const url = d ? `/api/cm3-excel?date=${d}` : '/api/cm3-excel';
  window.open(url, '_blank');
}

function render(d, which) {
  const el = document.getElementById('content');
  const h = d.header;
  const s = d[which === 'mt' ? 'mt' : 'at'];
  const label = which === 'mt' ? 'MT' : 'AT';
  let html = '';

  // Stats bar — overall spend plus this product's own totals
  const t = s.matrix.totals;
  html += '<div class="stats-bar">';
  html += `<div class="stat-card"><div class="label">Date</div><div class="value">${h.date}</div></div>`;
  html += `<div class="stat-card"><div class="label">Last Order</div><div class="value">${h.till}</div></div>`;
  html += `<div class="stat-card"><div class="label">${label} Orders</div><div class="value">${F(t.o)}</div></div>`;
  html += `<div class="stat-card"><div class="label">${label} Units</div><div class="value">${F(t.u)}</div></div>`;
  html += `<div class="stat-card"><div class="label">${label} CPT</div><div class="value">₹${F(t.cpt)}</div></div>`;
  html += `<div class="stat-card"><div class="label">${label} Spend</div><div class="value">₹${F(Math.round(t.s))}</div></div>`;
  html += `<div class="stat-card"><div class="label">Total Spend (all)</div><div class="value">₹${F(h.spend_total)}</div></div>`;
  html += '</div>';

  html += matrixTable(s.matrix, s.title);
  html += stateTable(s.state, label);
  html += accountTable(s.account, label);
  html += growthTable(s.growth, d.today_label, d.yest_label, label);
  html += stateGrowthTable(s.state_growth, d.today_label, d.yest_label, label);
  html += hourlyTable(s.hourly, d.today_label, d.yest_label, label);

  if (!s.matrix.rows.length && !t.u) {
    html += '<div class="loading"><div class="loading-text">No ' + label +
            ' data for this date.</div></div>';
  }
  el.innerHTML = html;
}

function matrixTable(t, title) {
  if (!t.rows.length && t.totals.u === 0) return '';
  let h = `<div class="section"><div class="section-title">${title} <span class="badge">${t.totals.u} units</span></div>`;
  h += '<div class="tbl-wrap"><table><thead><tr>';
  h += '<th>Segment</th><th class="num">Orders</th><th class="num">Units</th><th class="num">CPT</th><th class="num">Gross</th><th class="num">Raw Spend</th><th>Account</th>';
  h += '</tr></thead><tbody>';
  for (const r of t.rows) {
    h += `<tr><td>${r.segment}</td><td class="num">${r.orders}</td><td class="num">${r.units}</td><td class="num"><b>₹${F(r.cpt)}</b></td><td class="num">₹${F(r.gross)}</td><td class="num">₹${F(r.raw_spend)}</td><td>${r.account}</td></tr>`;
  }
  h += '</tbody><tfoot><tr>';
  h += `<td><b>Total</b></td><td class="num">${t.totals.o}</td><td class="num">${t.totals.u}</td><td class="num"><b>₹${F(t.totals.cpt)}</b></td><td class="num">₹${F(Math.round(t.totals.g))}</td><td class="num">₹${F(Math.round(t.totals.s))}</td><td></td>`;
  h += '</tr></tfoot></table></div></div>';
  return h;
}

function stateTable(t, label) {
  if (!t.rows.length) return '';
  let h = '<div class="section"><div class="section-title">State Summary (' + label + ') <span class="badge">' + t.totals.units + ' units</span></div>';
  h += '<div class="tbl-wrap"><table><thead><tr><th>#</th><th>State</th><th class="num">Orders</th><th class="num">Units</th><th class="num">CPT</th><th class="num">Gross</th><th class="num">Spend</th></tr></thead><tbody>';
  for (const r of t.rows) {
    h += `<tr><td>${r.rank}</td><td>${r.state}</td><td class="num">${r.orders}</td><td class="num">${r.units}</td><td class="num"><b>₹${F(r.cpt)}</b></td><td class="num">₹${F(r.gross)}</td><td class="num">₹${F(r.raw_spend)}</td></tr>`;
  }
  h += `</tbody><tfoot><tr><td></td><td><b>Total</b></td><td class="num">${t.totals.orders}</td><td class="num">${t.totals.units}</td><td class="num"><b>₹${F(t.totals.cpt)}</b></td><td class="num">₹${F(Math.round(t.totals.gross))}</td><td class="num">₹${F(Math.round(t.totals.raw_spend))}</td></tr></tfoot></table></div></div>`;
  return h;
}

function accountTable(t, label) {
  if (!t.rows.length) return '';
  let h = '<div class="section"><div class="section-title">Account Summary (' + label + ') <span class="badge">' + t.totals.units + ' units</span></div>';
  h += '<div class="tbl-wrap"><table><thead><tr><th>Account</th><th class="num">Orders</th><th class="num">Units</th><th class="num">CPT</th><th class="num">Gross</th><th class="num">Spend</th></tr></thead><tbody>';
  for (const r of t.rows) {
    h += `<tr><td>${r.account}</td><td class="num">${r.orders}</td><td class="num">${r.units}</td><td class="num"><b>₹${F(r.cpt)}</b></td><td class="num">₹${F(r.gross)}</td><td class="num">₹${F(r.raw_spend)}</td></tr>`;
  }
  h += `</tbody><tfoot><tr><td><b>Total</b></td><td class="num">${t.totals.orders}</td><td class="num">${t.totals.units}</td><td class="num"><b>₹${F(t.totals.cpt)}</b></td><td class="num">₹${F(Math.round(t.totals.gross))}</td><td class="num">₹${F(Math.round(t.totals.raw_spend))}</td></tr></tfoot></table></div></div>`;
  return h;
}

function growthTable(t, today, yest, label) {
  if (!t.rows.length) return '';
  let h = '<div class="section"><div class="section-title">Account Growth (' + label + ' Units)</div>';
  h += `<div class="tbl-wrap"><table><thead><tr><th>Account</th><th class="num">${yest}</th><th class="num">${today}</th><th class="num">Growth</th></tr></thead><tbody>`;
  for (const r of t.rows) {
    const cls = r.growth.startsWith('+') ? 'up' : r.growth.startsWith('-') ? 'down' : 'even';
    const bold = r.account === 'Overall' ? 'font-weight:700' : '';
    h += `<tr style="${bold}"><td>${r.account}</td><td class="num">${r.units_yest}</td><td class="num">${r.units_today}</td><td class="num ${cls}">${r.growth}</td></tr>`;
  }
  h += '</tbody></table></div></div>';
  return h;
}

function stateGrowthTable(t, today, yest, label) {
  if (!t.rows.length) return '';
  let h = '<div class="section"><div class="section-title">State Growth (' + label + ' Units)</div>';
  h += `<div class="tbl-wrap"><table><thead><tr><th>State</th><th class="num">${yest}</th><th class="num">${today}</th><th class="num">Growth</th></tr></thead><tbody>`;
  for (const r of t.rows) {
    const cls = r.growth.startsWith('+') ? 'up' : r.growth.startsWith('-') ? 'down' : 'even';
    const bold = r.state === 'Overall' ? 'font-weight:700' : '';
    h += `<tr style="${bold}"><td>${r.state}</td><td class="num">${r.units_yest}</td><td class="num">${r.units_today}</td><td class="num ${cls}">${r.growth}</td></tr>`;
  }
  h += '</tbody></table></div></div>';
  return h;
}

function hourlyTable(t, today, yest, label) {
  if (!t.rows.length) return '';
  let h = '<div class="section"><div class="section-title">Hour-by-Hour (' + label + ')</div>';
  h += `<div class="tbl-wrap"><table><thead><tr><th>Slot</th><th class="num">${yest} Units</th><th class="num">${today} Units</th><th class="num">%</th><th>Trend</th><th class="num">${yest} Orders</th><th class="num">${today} Orders</th><th class="num">%</th><th>Trend</th></tr></thead><tbody>`;
  for (const r of t.rows) {
    const uc = r.units_trend === 'Up' ? 'up' : r.units_trend === 'Down' ? 'down' : 'even';
    const oc = r.orders_trend === 'Up' ? 'up' : r.orders_trend === 'Down' ? 'down' : 'even';
    h += `<tr><td>${r.slot}</td><td class="num">${r.units_yest}</td><td class="num">${r.units_today}</td><td class="num ${uc}">${r.units_pct}</td><td class="${uc}">${r.units_trend}</td><td class="num">${r.orders_yest}</td><td class="num">${r.orders_today}</td><td class="num ${oc}">${r.orders_pct}</td><td class="${oc}">${r.orders_trend}</td></tr>`;
  }
  const tt = t.totals;
  const uc2 = tt.units_trend === 'Up' ? 'up' : tt.units_trend === 'Down' ? 'down' : 'even';
  const oc2 = tt.orders_trend === 'Up' ? 'up' : tt.orders_trend === 'Down' ? 'down' : 'even';
  h += `</tbody><tfoot><tr><td><b>Total</b></td><td class="num">${tt.units_yest}</td><td class="num">${tt.units_today}</td><td class="num ${uc2}"><b>${tt.units_pct}</b></td><td class="${uc2}">${tt.units_trend}</td><td class="num">${tt.orders_yest}</td><td class="num">${tt.orders_today}</td><td class="num ${oc2}"><b>${tt.orders_pct}</b></td><td class="${oc2}">${tt.orders_trend}</td></tr></tfoot></table></div></div>`;
  return h;
}

let deltaData = null;

function renderDelta(d) {
  const el = document.getElementById('content');
  if (!d.slots || d.slots.length === 0) {
    el.innerHTML = '<div class="loading"><div class="loading-text">No delta data available yet for this date.</div></div>';
    return;
  }
  deltaData = d;

  function opts(selIdx) {
    let h = '';
    for (let i = d.slots.length - 1; i >= 0; i--) {
      const s = d.slots[i];
      const tu = s.table1.totals.u + (s.table2.totals.u || 0);
      const to = s.table1.totals.o + (s.table2.totals.o || 0);
      const sel = i === selIdx ? ' selected' : '';
      h += `<option value="${i}"${sel}>${s.slot} (${to} ord, ${tu} u)</option>`;
    }
    return h;
  }

  const lastIdx = d.slots.length - 1;
  const prevIdx = Math.max(0, lastIdx - 1);

  let html = '<div class="slot-picker">';
  html += `<label>Slot A:</label><select id="slotA" onchange="showSlots()">${opts(prevIdx)}</select>`;
  html += '<span class="vs">vs</span>';
  html += `<label>Slot B:</label><select id="slotB" onchange="showSlots()">${opts(lastIdx)}</select>`;
  html += '</div>';
  html += '<div id="slotContent"></div>';
  el.innerHTML = html;
  showSlots();
}

function renderOneSlot(slot) {
  const t1 = slot.table1, t2 = slot.table2;
  const totalUnits = t1.totals.u + (t2.totals.u || 0);
  const totalSpend = Math.round(t1.totals.s + (t2.totals.s || 0));
  const totalOrders = t1.totals.o + (t2.totals.o || 0);

  let html = `<div class="slot-header"><span>${slot.slot}</span><span class="slot-stats">${totalOrders} ord &middot; ${totalUnits} u &middot; ₹${F(totalSpend)}</span></div>`;
  html += matrixTable(slot.table1, 'Arjuna Tea — ' + slot.slot);
  html += matrixTable(slot.table2, 'Black Leaf — ' + slot.slot);
  html += deltaStateTable(slot.table3, slot.slot);
  html += deltaAccTable(slot.table4, slot.slot);
  html += deltaGrowthTable(slot.table5, slot.slot);
  return html;
}

function showSlots() {
  if (!deltaData) return;
  const idxA = parseInt(document.getElementById('slotA').value);
  const idxB = parseInt(document.getElementById('slotB').value);
  const el = document.getElementById('slotContent');

  const colA = renderOneSlot(deltaData.slots[idxA]);
  const colB = renderOneSlot(deltaData.slots[idxB]);

  el.innerHTML = `<div class="compare-grid"><div class="compare-col">${colA}</div><div class="compare-col">${colB}</div></div>`;
}

function deltaStateTable(t, slot) {
  if (!t.rows.length) return '';
  let h = '<div class="section"><div class="section-title">State Summary (Core) — ' + slot + ' <span class="badge">' + t.totals.units + ' units</span></div>';
  h += '<div class="tbl-wrap"><table><thead><tr><th>#</th><th>State</th><th class="num">Orders</th><th class="num">Units</th><th class="num">CPT</th><th class="num">Gross</th><th class="num">Spend</th></tr></thead><tbody>';
  for (const r of t.rows) {
    h += `<tr><td>${r.rank}</td><td>${r.state}</td><td class="num">${r.orders}</td><td class="num">${r.units}</td><td class="num"><b>₹${F(r.cpt)}</b></td><td class="num">₹${F(r.gross)}</td><td class="num">₹${F(r.raw_spend)}</td></tr>`;
  }
  h += `</tbody><tfoot><tr><td></td><td><b>Total</b></td><td class="num">${t.totals.orders}</td><td class="num">${t.totals.units}</td><td class="num"><b>₹${F(t.totals.cpt)}</b></td><td class="num">₹${F(Math.round(t.totals.gross))}</td><td class="num">₹${F(Math.round(t.totals.raw_spend))}</td></tr></tfoot></table></div></div>`;
  return h;
}

function deltaAccTable(t, slot) {
  if (!t.rows.length) return '';
  let h = '<div class="section"><div class="section-title">Account Summary (Core) — ' + slot + ' <span class="badge">' + t.totals.units + ' units</span></div>';
  h += '<div class="tbl-wrap"><table><thead><tr><th>Account</th><th class="num">Orders</th><th class="num">Units</th><th class="num">CPT</th><th class="num">Gross</th><th class="num">Spend</th></tr></thead><tbody>';
  for (const r of t.rows) {
    h += `<tr><td>${r.account}</td><td class="num">${r.orders}</td><td class="num">${r.units}</td><td class="num"><b>₹${F(r.cpt)}</b></td><td class="num">₹${F(r.gross)}</td><td class="num">₹${F(r.raw_spend)}</td></tr>`;
  }
  h += `</tbody><tfoot><tr><td><b>Total</b></td><td class="num">${t.totals.orders}</td><td class="num">${t.totals.units}</td><td class="num"><b>₹${F(t.totals.cpt)}</b></td><td class="num">₹${F(Math.round(t.totals.gross))}</td><td class="num">₹${F(Math.round(t.totals.raw_spend))}</td></tr></tfoot></table></div></div>`;
  return h;
}

function deltaGrowthTable(t, slot) {
  if (!t.rows.length) return '';
  let h = '<div class="section"><div class="section-title">Account Units — ' + slot + '</div>';
  h += '<div class="tbl-wrap"><table><thead><tr><th>Account</th><th class="num">Units</th></tr></thead><tbody>';
  for (const r of t.rows) {
    const bold = r.account === 'Overall' ? 'font-weight:700' : '';
    h += `<tr style="${bold}"><td>${r.account}</td><td class="num">${r.units}</td></tr>`;
  }
  h += '</tbody></table></div></div>';
  return h;
}

// Top 20
let top20Account = 'MA1';
let top20Metric = 'spend';
let top20Data = null;

async function loadTop20() {
  const el = document.getElementById('content');
  el.innerHTML = '<div class="loading"><div class="spinner"></div><div class="loading-text">Fetching campaign data...</div></div>';
  try {
    const d = datePick();
    let url = '/api/top20';
    if (d) url += `?date=${d}`;
    if (isFresh) url += (url.includes('?') ? '&' : '?') + 'fresh=1';
    const r = await fetch(url);
    const j = await r.json();
    if (j.error) throw new Error(j.error);
    top20Data = j;
    renderTop20();
  } catch(e) {
    document.getElementById('content').innerHTML = `<div class="loading"><div class="loading-text" style="color:var(--red)">Error: ${e.message}</div></div>`;
  }
}

function onTop20AccChange() {
  top20Account = document.getElementById('top20Acc').value;
  renderTop20();
}
function onTop20MetChange() {
  top20Metric = document.getElementById('top20Met').value;
  renderTop20();
}

function renderTop20() {
  if (!top20Data) return;
  const el = document.getElementById('content');
  const d = top20Data;
  const accs = Object.keys(d.accounts).sort();
  if (!accs.includes(top20Account) && accs.length) top20Account = accs[0];

  let html = '<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:20px;padding:14px 18px;background:var(--bg2);border-radius:10px;border:1px solid var(--border)">';
  html += '<label style="font-weight:600;font-size:0.85rem">Account:</label>';
  html += '<select id="top20Acc" onchange="onTop20AccChange()" style="background:var(--bg3);border:1px solid var(--border);color:var(--fg);padding:8px 12px;border-radius:8px;font-size:0.85rem">';
  for (const a of accs) {
    html += `<option value="${a}"${a === top20Account ? ' selected' : ''}>${a}</option>`;
  }
  html += '</select>';
  html += '<label style="font-weight:600;font-size:0.85rem">Sort By:</label>';
  html += '<select id="top20Met" onchange="onTop20MetChange()" style="background:var(--bg3);border:1px solid var(--border);color:var(--fg);padding:8px 12px;border-radius:8px;font-size:0.85rem">';
  html += `<option value="spend"${top20Metric==='spend'?' selected':''}>Spend</option>`;
  html += `<option value="shopify_orders"${top20Metric==='shopify_orders'?' selected':''}>Shopify Orders</option>`;
  html += `<option value="purchases"${top20Metric==='purchases'?' selected':''}>Purchases (Meta)</option>`;
  html += `<option value="impressions"${top20Metric==='impressions'?' selected':''}>Impressions</option>`;
  html += `<option value="clicks"${top20Metric==='clicks'?' selected':''}>Clicks</option>`;
  html += '</select>';
  html += `<span style="color:var(--fg2);font-size:0.82rem">${d.date}</span>`;
  html += '</div>';

  const camps = (d.accounts[top20Account] || []).slice();
  camps.sort((a,b) => (b[top20Metric]||0) - (a[top20Metric]||0));
  const top = camps.slice(0, 20);

  if (!top.length) {
    html += '<div class="loading"><div class="loading-text">No campaigns for ' + top20Account + '</div></div>';
    el.innerHTML = html;
    return;
  }

  html += '<div class="section"><div class="section-title">Top 20 Campaigns — ' + top20Account + ' <span class="badge">' + top20Metric.replace('_',' ') + '</span></div>';
  html += '<div class="tbl-wrap"><table><thead><tr>';
  html += '<th>#</th><th>Campaign</th><th>IG</th><th class="num">Spend</th><th class="num">Impr</th><th class="num">CPM</th><th class="num">Clicks</th><th class="num">CPC</th><th class="num">CTR</th><th class="num">Purch</th><th class="num">CVR</th><th class="num">ATC</th><th class="num">Checkouts</th><th class="num" style="color:var(--green)">Shop Ord</th><th class="num" style="color:var(--green)">Shop Units</th><th class="num">CPT</th>';
  html += '</tr></thead><tbody>';

  for (let i = 0; i < top.length; i++) {
    const c = top[i];
    html += '<tr>';
    html += `<td>${i+1}</td>`;
    html += `<td style="max-width:350px;overflow:hidden;text-overflow:ellipsis" title="${c.name}">${c.name}</td>`;
    html += `<td style="color:var(--yellow);font-weight:600">${c.ig}</td>`;
    html += `<td class="num">₹${F(c.spend)}</td>`;
    html += `<td class="num">${F(c.impressions)}</td>`;
    html += `<td class="num">${c.cpm||'—'}</td>`;
    html += `<td class="num">${F(c.clicks)}</td>`;
    html += `<td class="num">${c.cpc||'—'}</td>`;
    html += `<td class="num">${c.ctr?c.ctr+'%':'—'}</td>`;
    html += `<td class="num">${c.purchases||'—'}</td>`;
    html += `<td class="num">${c.cvr?c.cvr+'%':'—'}</td>`;
    html += `<td class="num">${c.atc||'—'}</td>`;
    html += `<td class="num">${c.checkouts||'—'}</td>`;
    html += `<td class="num" style="color:var(--green);font-weight:600">${c.shopify_orders||'—'}</td>`;
    html += `<td class="num" style="color:var(--green);font-weight:600">${c.shopify_units||'—'}</td>`;
    html += `<td class="num"><b>${c.cpt?'₹'+F(c.cpt):'—'}</b></td>`;
    html += '</tr>';
  }
  html += '</tbody></table></div></div>';
  el.innerHTML = html;
}

// Theme
function toggleTheme() {
  const root = document.documentElement;
  const cur = root.getAttribute('data-theme');
  const next = cur === 'dark' ? 'light' : 'dark';
  root.setAttribute('data-theme', next);
  try { localStorage.setItem('cm3-theme', next); } catch(e) {}
  document.getElementById('themeBtn').textContent = next === 'dark' ? '☀️' : '🌙';
}
try {
  const saved = localStorage.getItem('cm3-theme');
  if (saved) {
    document.documentElement.setAttribute('data-theme', saved);
    document.getElementById('themeBtn').textContent = saved === 'dark' ? '☀️' : '🌙';
  }
} catch(e) {}

// Auto-refresh every hour on the hour
function scheduleAutoRefresh() {
  const now = new Date();
  const msToNextHour = (60 - now.getMinutes()) * 60000 - now.getSeconds() * 1000;
  setTimeout(() => {
    loadCurrent();
    setInterval(loadCurrent, 3600000);
  }, msToNextHour);
}

// Init
document.getElementById('datePick').valueAsDate = new Date();
loadCurrent();
scheduleAutoRefresh();
</script>
</body>
</html>'''


@app.route('/')
def index():
    return DASHBOARD_HTML


@app.route('/api/cm3')
def api_cm3():
    date_str = request.args.get('date')
    if date_str:
        try:
            datetime.strptime(date_str, '%Y-%m-%d')
        except ValueError:
            return jsonify({'error': 'Invalid date format, use YYYY-MM-DD'}), 400

    fresh = request.args.get('fresh') == '1'
    try:
        data = get_cm3(date_str, fresh=fresh)
        return jsonify(data)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/delta')
def api_delta():
    date_str = request.args.get('date')
    if date_str:
        try:
            datetime.strptime(date_str, '%Y-%m-%d')
        except ValueError:
            return jsonify({'error': 'Invalid date format, use YYYY-MM-DD'}), 400
    fresh = request.args.get('fresh') == '1'
    try:
        data = get_delta(date_str, fresh=fresh)
        return jsonify(data)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/cvr')
def api_cvr():
    date_str = request.args.get('date')
    if date_str:
        try:
            datetime.strptime(date_str, '%Y-%m-%d')
        except ValueError:
            return jsonify({'error': 'Invalid date format, use YYYY-MM-DD'}), 400
    fresh = request.args.get('fresh') == '1'
    try:
        data = get_cvr(date_str, fresh=fresh)
        return jsonify(data)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/cm3-excel')
def api_cm3_excel():
    import pandas as pd
    date_str = request.args.get('date')
    if date_str:
        try:
            datetime.strptime(date_str, '%Y-%m-%d')
        except ValueError:
            return jsonify({'error': 'Invalid date'}), 400

    try:
        data = get_cm3(date_str)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine='openpyxl') as writer:
        # Sheet 1: Arjuna Tea
        t1 = data['table1']
        if t1['rows']:
            df1 = pd.DataFrame(t1['rows'])
            df1.to_excel(writer, sheet_name='Arjuna Tea', index=False)

        # Sheet 2: Black Leaf Tea
        t2 = data['table2']
        if t2['rows']:
            df2 = pd.DataFrame(t2['rows'])
            df2.to_excel(writer, sheet_name='Black Leaf Tea', index=False)

        # Sheet 3: State Summary
        t3 = data['table3']
        if t3['rows']:
            df3 = pd.DataFrame(t3['rows'])
            df3.to_excel(writer, sheet_name='State Summary', index=False)

        # Sheet 4: Account Summary
        t4 = data['table4']
        if t4['rows']:
            df4 = pd.DataFrame(t4['rows'])
            df4.to_excel(writer, sheet_name='Account Summary', index=False)

        # Sheet 5: Growth
        t5 = data['table5']
        if t5['rows']:
            df5 = pd.DataFrame(t5['rows'])
            df5.to_excel(writer, sheet_name='Growth', index=False)

        # Sheet 6: Hourly
        t6 = data['table6']
        if t6['rows']:
            df6 = pd.DataFrame(t6['rows'])
            df6.to_excel(writer, sheet_name='Hourly', index=False)

    buf.seek(0)
    date_label = date_str or _ist_now().strftime('%Y-%m-%d')
    return send_file(buf, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     as_attachment=True, download_name=f'CM3_Report_{date_label}.xlsx')


@app.route('/api/top20')
def api_top20():
    """All campaigns with full metrics for a date. Sorting is done client-side."""
    import re
    date_str = request.args.get('date')
    if date_str:
        try:
            datetime.strptime(date_str, '%Y-%m-%d')
        except ValueError:
            return jsonify({'error': 'Invalid date format, use YYYY-MM-DD'}), 400

    fresh = request.args.get('fresh') == '1'
    now = _ist_now()
    if date_str is None:
        date_str = now.strftime('%Y-%m-%d')

    cache_key = f"top20_{date_str}"
    if not fresh:
        with _cache_lock:
            cached = _cache.get(cache_key)
            if cached and (time.time() - cached['ts']) < 90:
                return jsonify(cached['data'])

    try:
        insights = fetch_meta_campaign_insights(date_str)

        shared = _get_shared_data(date_str)
        today_df = shared['today_df']

        ig_rx = re.compile(r'\bIG\s*[\w]+', re.IGNORECASE)

        by_acc = {}
        for r in insights:
            acc = r['account']
            if acc not in by_acc:
                by_acc[acc] = {}
            cid = r['campaign_id']
            if cid not in by_acc[acc]:
                by_acc[acc][cid] = {
                    'name': r['campaign_name'], 'id': cid,
                    'spend': 0, 'impressions': 0, 'clicks': 0, 'purchases': 0,
                    'atc': 0, 'checkouts': 0, 'add_payment': 0,
                    'roas': 0, 'shopify_orders': 0, 'shopify_units': 0,
                }
            c = by_acc[acc][cid]
            c['spend'] += r['spend']
            c['impressions'] += r['impressions']
            c['clicks'] += r['clicks']
            c['purchases'] += r['purchases']
            c['atc'] += r['atc']
            c['checkouts'] += r['checkouts']
            c['add_payment'] += r['add_payment']

        short_to_cm3 = {a['short']: a['cm3'] for a in ACCOUNTS}
        cm3_to_short = {a['cm3']: a['short'] for a in ACCOUNTS}

        if len(today_df) > 0 and 'cid' in today_df.columns and 'acc' in today_df.columns:
            for _, row in today_df.iterrows():
                cm3_acc = row.get('acc', '')
                short = cm3_to_short.get(cm3_acc)
                if not short or short not in by_acc:
                    continue
                cid = str(row.get('cid', ''))
                if cid in by_acc[short]:
                    by_acc[short][cid]['shopify_orders'] += 1
                    by_acc[short][cid]['shopify_units'] += int(row.get('units', 1))

        result = {}
        for acc, camps in by_acc.items():
            camp_list = []
            for c in camps.values():
                impr = c['impressions']
                clicks = c['clicks']
                purch = c['purchases']
                spend = c['spend']
                c['cpm'] = round(spend / impr * 1000, 1) if impr > 0 else 0
                c['cpc'] = round(spend / clicks, 1) if clicks > 0 else 0
                c['ctr'] = round(clicks / impr * 100, 2) if impr > 0 else 0
                c['cvr'] = round(purch / clicks * 100, 2) if clicks > 0 else 0
                c['cpt'] = round(spend / c['shopify_orders']) if c['shopify_orders'] > 0 else 0
                c['roas'] = round(spend / purch, 1) if purch > 0 else 0
                m = ig_rx.search(c['name'])
                c['ig'] = m.group(0).upper() if m else '-'
                camp_list.append(c)
            result[acc] = camp_list

        resp_data = {'date': date_str, 'accounts': result}
        with _cache_lock:
            _cache[cache_key] = {'data': resp_data, 'ts': time.time()}

        return jsonify(resp_data)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/health')
def health():
    return jsonify({'status': 'ok', 'time': _ist_now().isoformat()})


if __name__ == '__main__':
    port = int(os.getenv('PORT', 5001))
    app.run(host='0.0.0.0', port=port, debug=True)
