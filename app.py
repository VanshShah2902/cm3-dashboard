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

# Caching is off: every request gets live Meta and Shopify figures. The dicts
# stay so that single-flight can hand a waiting caller the result of the fetch
# it waited on, which is not the same as reuse -- see _fresh_for() below.
CACHE_TTL = 0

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
    yest_orders = _get_orders(yest_str)
    yest_df = process_orders(yest_orders, campaigns, yest_str)
    print(f"[CM3] Yesterday matched: {len(yest_df)}")

    tables = build_tables(today_df, yest_df, spend, campaigns, date_str, yest_str)

    # Store what the engine just computed, for both products. This is the
    # only place the CM3 P&L gets today's numbers: before it existed the
    # table held nothing but the one-off workbook import, so the P&L could
    # show history and never the day you were looking at.
    #
    # Costs one database round trip and no extra Meta or Shopify calls --
    # the figures are already in hand. Deliberately swallowed inside
    # write_day(): a page that renders without having stored its history
    # is a far better failure than a page that 500s.
    try:
        from cm3_live import write_day
        write_day(date_str, tables, log=print)
    except Exception as e:
        print(f"[CM3 live] writer unavailable: {e}")

    return tables


_shared = {}
_shared_lock = threading.Lock()

# Holding the lock only around the dict let every concurrent caller miss and
# start its own pass. Four overlapping passes in 35 seconds blew Shopify's
# 2-calls/sec bucket, and the 429s came back as a screen of zeros. Now one
# fetch at a time per key, and whoever waited takes its result.
_inflight = {}
_inflight_lock = threading.Lock()


def _flight(key):
    """One lock per key, so only one fetch for that key runs at a time."""
    with _inflight_lock:
        lk = _inflight.get(key)
        if lk is None:
            lk = threading.Lock()
            _inflight[key] = lk
        return lk


def _generation(store, lock, key):
    """How many fetches for this key have completed so far."""
    with lock:
        done = store.get(key)
    return done['gen'] if done else 0


def _fetched_since(store, lock, key, gen_on_arrival):
    """A result that finished after this caller arrived, or None.

    This is deduplication, not caching. The figures finished downloading after
    the request came in, so they are exactly what a fetch started now would
    return; a caller is never handed anything from before its own arrival. The
    count is used rather than a timestamp because two calls in the same clock
    tick are indistinguishable on Windows, which would quietly reuse data.
    """
    with lock:
        done = store.get(key)
    return done['data'] if done and done['gen'] > gen_on_arrival else None


_orders = {}
_orders_lock = threading.Lock()


def _get_orders(date_str):
    """Live Shopify orders for a date, with concurrent callers deduplicated."""
    gen = _generation(_orders, _orders_lock, date_str)
    with _flight(f'orders_{date_str}'):
        shared = _fetched_since(_orders, _orders_lock, date_str, gen)
        if shared is not None:
            print(f"  Shopify {date_str}: taking the fetch that just finished")
            return shared

        data = fetch_shopify_orders(date_str)
        with _orders_lock:
            _orders[date_str] = {'data': data, 'gen': gen + 1}
        return data


def _get_shared_data(date_str):
    """Fetch spend + orders once, share between CM3 and Delta."""
    gen = _generation(_shared, _shared_lock, date_str)
    with _flight(f'shared_{date_str}'):
        shared = _fetched_since(_shared, _shared_lock, date_str, gen)
        if shared is not None:
            print(f"[Shared] {date_str}: taking the fetch that just finished")
            return shared

        print(f"[Shared] Fetching spend + orders for {date_str}...")
        spend = fetch_meta_spend(date_str)
        campaigns = build_campaign_dict(spend)
        today_orders = _get_orders(date_str)
        today_df = process_orders(today_orders, campaigns, date_str)
        data = {'spend': spend, 'campaigns': campaigns, 'today_orders': today_orders, 'today_df': today_df}

        with _shared_lock:
            _shared[date_str] = {'data': data, 'gen': gen + 1}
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
            if cached and (time.time() - cached['ts']) < CACHE_TTL:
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
            if cached and (time.time() - cached['ts']) < CACHE_TTL:
                return cached['data']

    data = _run_delta(date_str)
    with _cache_lock:
        _cache[cache_key] = {'data': data, 'ts': time.time()}
    return data


CVR_MAX_DATES = 3


_acct_days = {}
_acct_lock = threading.Lock()


def _account_day(date_str):
    """Per-account panel and real figures for one date.

    Shared by the CVR and the CPT tab, because both need the same
    account-level Meta call and the same Shopify frame. fetch_meta_cvr
    costs one request per account, so the result is cached per date rather
    than fetched again when the other tab is opened. Shopify order counts
    come from _get_shared_data, which is itself cached per date and shared
    with the AT/MT tab.

    Orders count transactions and units count what was in them; CVR uses
    the first and CPT the second, so both are carried here.
    """
    with _acct_lock:
        hit = _acct_days.get(date_str)
        if hit and (time.time() - hit['ts']) < CACHE_TTL:
            return hit['data']

    from config import CM3_TO_SHORT

    cvr = fetch_meta_cvr(date_str)
    df = _get_shared_data(date_str)['today_df']

    orders_by_acc, units_by_acc = {}, {}
    if len(df) > 0:
        for acc, grp in df.groupby('acc'):
            short = CM3_TO_SHORT.get(acc, acc)
            orders_by_acc[short] = len(grp)
            units_by_acc[short] = int(grp.units.sum())

    data = {'by_acc': {r['short']: r for r in cvr},
            'orders': orders_by_acc, 'units': units_by_acc}
    with _acct_lock:
        _acct_days[date_str] = {'data': data, 'ts': time.time()}
    return data


def _forget_account_days(dates):
    """Drop the cached per-date figures so a refresh really refetches."""
    with _acct_lock:
        for d in dates:
            _acct_days.pop(d, None)


ACC_SHORT_ORDER = ['MA1', 'MA2', 'MA3', 'MA4',
                   'FA1', 'FA2', 'FA3', 'FA4', 'FA5']


def _run_cvr(dates):
    """CVR per account across 1-3 dates, oldest first."""
    print(f"[CVR] Fetching Meta CVR for {', '.join(dates)}...")
    days = [_account_day(d) for d in dates]

    acc_order = ACC_SHORT_ORDER
    rows = []
    tots = [{'clicks': 0, 'purch': 0, 'orders': 0, 'spend': 0} for _ in dates]

    def _cell(clicks, purch, orders, spend):
        return {
            'clicks': clicks, 'purch': purch, 'orders': orders,
            'panel': round(purch / clicks * 100, 2) if clicks > 0 else 0,
            'real': round(orders / clicks * 100, 2) if clicks > 0 else 0,
            'spend': round(spend),
        }

    for short in acc_order:
        cells = []
        has_data = False
        for day in days:
            a = day['by_acc'].get(short, {})
            clicks = a.get('link_clicks', 0)
            purch = a.get('purchases', 0)
            orders = day['orders'].get(short, 0)
            if clicks or purch:
                has_data = True
            cells.append(_cell(clicks, purch, orders, a.get('spend', 0)))

        if not has_data:
            continue

        rows.append({'account': short, 'cells': cells})
        for i, c in enumerate(cells):
            tots[i]['clicks'] += c['clicks']
            tots[i]['purch'] += c['purch']
            tots[i]['orders'] += c['orders']
            tots[i]['spend'] += c['spend']

    totals = [_cell(t['clicks'], t['purch'], t['orders'], t['spend']) for t in tots]

    def _label(d):
        dt = datetime.strptime(d, '%Y-%m-%d')
        return f"{dt.day} {dt.strftime('%b')}"

    return {
        'dates': [{'date': d, 'label': _label(d)} for d in dates],
        'rows': rows,
        'totals': totals,
    }


def get_cvr(dates=None, fresh=False):
    """CVR for a list of dates (defaults to yesterday + today)."""
    now = _ist_now()
    if not dates:
        today = now.strftime('%Y-%m-%d')
        yest = (now - timedelta(days=1)).strftime('%Y-%m-%d')
        dates = [yest, today]

    # Oldest first, de-duplicated, capped
    dates = sorted(dict.fromkeys(dates))[:CVR_MAX_DATES]

    if fresh:
        with _shared_lock:
            for d in dates:
                _shared.pop(d, None)
        _forget_account_days(dates)

    cache_key = 'cvr_' + ','.join(dates)
    if not fresh:
        with _cache_lock:
            cached = _cache.get(cache_key)
            if cached and (time.time() - cached['ts']) < CACHE_TTL:
                return cached['data']

    data = _run_cvr(dates)
    with _cache_lock:
        _cache[cache_key] = {'data': data, 'ts': time.time()}
    return data


def _run_cpt(dates):
    """Panel CPT against real CPT, per account, across 1-3 dates.

    Both sides divide the same GST-inclusive spend, so the only thing that
    differs between them is what counts as a sale:

        panel CPT = spend x 1.18 / Meta purchases
        real  CPT = spend x 1.18 / Shopify units

    Real CPT is the definition used everywhere else in this dashboard
    (cm3_engine computes spend * 1.18 / units in every table), so the CPT
    column here agrees with the CPT column on the AT, MT, state and
    account tabs rather than quietly meaning something else.

    Putting ex-GST spend on the panel side would open an 18% gap between
    the two numbers that has nothing to do with attribution, which is the
    one thing this comparison is for.

    Note the denominators are not like for like, and deliberately so:
    Meta counts purchase events, Shopify units counts items sold. A basket
    of two shifts real CPT down without Meta seeing anything different.
    That is the same asymmetry the CVR tab already has between purchases
    and orders.
    """
    print(f"[CPT] Fetching Meta figures for {', '.join(dates)}...")
    days = [_account_day(d) for d in dates]

    rows = []
    tots = [{'spend': 0.0, 'purch': 0, 'units': 0, 'orders': 0}
            for _ in dates]

    def _cell(spend, purch, units, orders):
        gst = spend * 1.18
        return {
            'spend': round(spend),
            'purch': purch,
            'units': units,
            'orders': orders,
            # Derived, never summed -- a total CPT is the total spend over
            # the total units, not the mean of the rows above it.
            'panel': round(gst / purch) if purch > 0 else 0,
            'real': round(gst / units) if units > 0 else 0,
        }

    for short in ACC_SHORT_ORDER:
        cells = []
        has_data = False
        for day in days:
            a = day['by_acc'].get(short, {})
            spend = a.get('spend', 0) or 0
            purch = a.get('purchases', 0)
            units = day['units'].get(short, 0)
            orders = day['orders'].get(short, 0)
            if spend or purch or units:
                has_data = True
            cells.append(_cell(spend, purch, units, orders))

        if not has_data:
            continue

        rows.append({'account': short, 'cells': cells})
        for i, day in enumerate(days):
            a = day['by_acc'].get(short, {})
            tots[i]['spend'] += a.get('spend', 0) or 0
            tots[i]['purch'] += a.get('purchases', 0)
            tots[i]['units'] += day['units'].get(short, 0)
            tots[i]['orders'] += day['orders'].get(short, 0)

    totals = [_cell(t['spend'], t['purch'], t['units'], t['orders'])
              for t in tots]

    def _label(d):
        dt = datetime.strptime(d, '%Y-%m-%d')
        return f"{dt.day} {dt.strftime('%b')}"

    return {
        'dates': [{'date': d, 'label': _label(d)} for d in dates],
        'rows': rows,
        'totals': totals,
    }


def get_cpt(dates=None, fresh=False):
    """CPT for a list of dates (defaults to yesterday + today)."""
    now = _ist_now()
    if not dates:
        today = now.strftime('%Y-%m-%d')
        yest = (now - timedelta(days=1)).strftime('%Y-%m-%d')
        dates = [yest, today]

    dates = sorted(dict.fromkeys(dates))[:CVR_MAX_DATES]

    if fresh:
        with _shared_lock:
            for d in dates:
                _shared.pop(d, None)
        _forget_account_days(dates)

    cache_key = 'cpt_' + ','.join(dates)
    if not fresh:
        with _cache_lock:
            cached = _cache.get(cache_key)
            if cached and (time.time() - cached['ts']) < CACHE_TTL:
                return cached['data']

    data = _run_cpt(dates)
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
.cvr-picker { display: flex; flex-wrap: wrap; gap: 12px; align-items: flex-end; padding: 4px 0 2px; }
.cvr-picker label { display: flex; flex-direction: column; gap: 4px; font-size: 0.75rem; color: var(--fg2); font-weight: 600; }
.cvr-warn { margin-top: 8px; font-size: 0.8rem; color: var(--red); }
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

/* FA3's North / South bracket rows. The header row is a button: clicking
   or pressing Enter/Space reveals the states inside the bracket. */
tbody tr.fa3-head { cursor: pointer; }
tbody tr.fa3-head:focus-visible {
  outline: 2px solid var(--accent, #6c8cff);
  outline-offset: -2px;
}
tbody tr.fa3-head .caret {
  display: inline-block;
  transition: transform 0.12s ease;
  opacity: 0.75;
}
tbody tr.fa3-head.open .caret { transform: rotate(90deg); }
/* The states behind the bracket, so the row is readable unexpanded. */
tbody tr.fa3-head .fa3-states {
  opacity: 0.6;
  font-size: 0.92em;
  white-space: normal;
}
tbody tr.fa3-kid > td { background: rgba(108, 140, 255, 0.04); }
tbody td.fa3-indent { padding-left: 32px; }
tfoot td { padding: 10px 12px; border-top: 2px solid var(--border); font-weight: 700; background: var(--bg3); }
tfoot td.num { text-align: right; }

.up { color: var(--green); }
.down { color: var(--red); }
.even { color: var(--fg2); }

/* Tabs */
.tabs { display: flex; gap: 4px; margin-bottom: 20px; background: var(--bg2); padding: 4px; border-radius: 10px; border: 1px solid var(--border); }
/* ── CM3 P&L: the sheet's own colour language ─────────────────────────
   Yellow = you type it, blue = calculated, green = CM3. Reproduced from
   the workbook deliberately: anyone who reads the spreadsheet should be
   able to read this without relearning which columns are inputs. Tuned
   for both themes rather than copied as literal hex, so the dark theme
   stays legible. */
.pnl-wrap { overflow-x: auto; }
table.pnl { border-collapse: collapse; font-size: .78rem; width: 100%; }
table.pnl th, table.pnl td { padding: 5px 9px; white-space: nowrap;
  border: 1px solid var(--border); text-align: right; }
table.pnl th { font-weight: 700; font-size: .68rem; text-align: center;
  position: sticky; top: 0; z-index: 2; }
table.pnl td.t { text-align: left; }
.pnl-title { background: #1e7a34; color: #fff; font-weight: 800;
  letter-spacing: .04em; text-align: center !important; font-size: .82rem; }
.pnl-band-manual { background: #fdf3c8; color: #6b5300; font-weight: 700;
  text-align: center !important; }
.pnl-band-auto { background: #1f5fa8; color: #fff; font-weight: 700;
  text-align: center !important; }
.pnl-h-manual { background: #fdf3c8; color: #6b5300; }
.pnl-h-auto   { background: #2a6fc0; color: #fff; }
.pnl-h-cm3    { background: #1e7a34; color: #fff; }
.pnl-h-acc    { background: #2a6fc0; color: #fff; }
td.c-manual { background: rgba(253,243,200,.55); color: #5a4800; }
td.c-cm3    { background: rgba(30,122,52,.12); font-weight: 700; }
td.c-acc    { background: rgba(42,111,192,.10); }
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
  --pnl-manual-bg: rgba(251,191,36,.13); --pnl-manual-fg: #fcd34d; } }
:root { --pnl-manual-bg: rgba(253,243,200,.55); --pnl-manual-fg: #5a4800; }
:root[data-theme="dark"] { --pnl-manual-bg: rgba(251,191,36,.13);
  --pnl-manual-fg: #fcd34d; }
td.c-manual { background: var(--pnl-manual-bg); color: var(--pnl-manual-fg); }
tr.pnl-total td { background: var(--bg3); font-weight: 800;
  border-top: 2px solid var(--fg2); }
tr.pnl-grand td { background: var(--bg3); font-weight: 800;
  border-top: 3px solid var(--accent); font-size: .82rem; }
tr.pnl-frozen td.t:first-child::after { content: ' \2731'; color: var(--fg2);
  font-size: .62rem; }
.pnl-neg { color: var(--red); }
.pnl-pos { color: var(--green); }
.pnl-unset { color: var(--yellow); font-style: italic; font-size: .72rem; }
.pnl-bar { display: flex; gap: 10px; flex-wrap: wrap; align-items: flex-end;
  margin-bottom: 12px; }
.pnl-bar label { display: block; font-size: .63rem; text-transform: uppercase;
  letter-spacing: .05em; color: var(--fg2); margin-bottom: 3px; }
.pnl-note { font-size: .72rem; color: var(--fg2); margin-top: 10px; }
.pnl-warn { background: rgba(217,119,6,.12); border: 1px solid var(--yellow);
  color: var(--yellow); padding: 9px 12px; border-radius: 8px;
  font-size: .78rem; margin-bottom: 12px; }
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
    <button class="tab" id="tabCpt" onclick="switchTab('cpt')">CPTs</button>
    <button class="tab" id="tabTop20" onclick="switchTab('top20')">Top 20</button>
    <button class="tab" id="tabPnl" onclick="switchTab('pnl')"
            style="display:none">CM3 P&amp;L</button>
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
  document.getElementById('tabCpt').classList.toggle('active', tab === 'cpt');
  document.getElementById('tabTop20').classList.toggle('active', tab === 'top20');
  document.getElementById('tabPnl').classList.toggle('active', tab === 'pnl');
  loadCurrent();
}

let isFresh = false;

// A tab's fetch can outlive the tab being switched away from, so each load
// takes a ticket and only the newest one is allowed to paint.
let loadSeq = 0;
const newLoad = () => ++loadSeq;
const stale = seq => seq !== loadSeq;

async function loadCurrent() {
  if (currentTab === 'at' || currentTab === 'mt') await loadCm3();
  else if (currentTab === 'delta') await loadDelta();
  else if (currentTab === 'cvr') await loadCvr();
  else if (currentTab === 'cpt') await loadCpt();
  else if (currentTab === 'top20') await loadTop20();
  else if (currentTab === 'pnl') await loadPnl();
  isFresh = false;
}

// ── CM3 P&L ───────────────────────────────────────────────────────────
// The sheet's thirteen columns, in the sheet's order, with the sheet's
// colour language: yellow is typed, blue is calculated, green is CM3.
// Deliberately identical so nobody has to relearn the layout.
//
// A row whose rate is missing shows "rate not set" in the affected cells
// instead of a number, and its day TOTAL goes unknown too. Summing only
// the rows that happen to have a value would under-report cost and make
// CM3 look better than it is.
let pnlFrom = '', pnlTo = '', pnlAcc = '', pnlProduct = 'Arjuna Tea';
let pnlBounds = null;

// The tab stays hidden until the server can actually serve it. The P&L
// needs Postgres, and this dashboard has run without one: shipping a
// visible button that 503s on click would be worse than not shipping the
// tab at all. One cheap call on load decides it, so the code can land
// before the database exists and light up by itself when it does.
async function revealPnlTabIfAvailable() {
  try {
    const r = await fetch('/api/cm3/range');
    if (!r.ok) return;
    const d = await r.json();
    if (d && !d.error && d.min) {
      document.getElementById('tabPnl').style.display = '';
      pnlBounds = d;
    }
  } catch (e) { /* no database: leave the tab hidden */ }
}

const R0 = n => n == null ? null : Math.round(n);
function pm(n, cls) {
  if (n == null) return '<span class="pnl-unset">rate not set</span>';
  const v = Math.round(n).toLocaleString('en-IN');
  if (!cls) return v;
  return `<span class="${n < 0 ? 'pnl-neg' : 'pnl-pos'}">${v}</span>`;
}

// Both products at once: Arjuna Tea on the left, Milk Tea on the right.
// They share a date and an account filter because the question being
// asked is always "how did the business do", not "how did one product
// do" -- and seeing one without the other is how a profitable product
// hides an unprofitable one.
function pnlTable(d, title) {
  if (!d || d.error) {
    return `<div class="pnl-warn">${title}: ${(d && d.error) || 'no data'}</div>`;
  }
  const cols = d.columns, span = cols.length;
  const cellCls = k => k === 'cm3' ? 'c-cm3' : k === 'account' ? 'c-acc'
    : ['units', 'cpu', 'gross'].includes(k) ? 'c-manual' : '';

  let h = '<div class="pnl-wrap"><table class="pnl">';
  h += `<thead>
    <tr><th class="pnl-title" colspan="${span}">${title.toUpperCase()}</th></tr>
    <tr><th class="pnl-band-manual" colspan="5">ENTER MANUALLY EVERY DAY</th>
        <th class="pnl-band-auto" colspan="${span - 5}">AUTO-CALCULATED &mdash; DO NOT TYPE HERE</th></tr>
    <tr>${cols.map(c => `<th class="pnl-h-${c.kind === 'cm3' ? 'cm3' : c.kind === 'acc' ? 'acc' : c.kind}">${
      c.kind === 'cm3' ? '\u2605 ' + c.label : c.label}</th>`).join('')}</tr>
  </thead><tbody>`;

  if (!d.rows.length) {
    h += `<tr><td class="t" colspan="${span}">No rows for this selection.</td></tr>`;
  }
  for (const r of d.rows) {
    const cls = r.is_total ? 'pnl-total' : (r.frozen ? 'pnl-frozen' : '');
    h += `<tr class="${cls}">`;
    for (const c of cols) {
      const k = c.key;
      if (k === 'day') h += `<td class="t">${r.is_total ? r.day : fmtDay(r.day)}</td>`;
      else if (k === 'state' || k === 'account') h += `<td class="t ${cellCls(k)}">${r[k] || ''}</td>`;
      else h += `<td class="${cellCls(k)}">${k === 'cm3' ? pm(r[k], true) : pm(r[k])}</td>`;
    }
    h += '</tr>';
  }
  if (d.grand) {
    h += '<tr class="pnl-grand">';
    for (const c of cols) {
      const k = c.key;
      if (k === 'day') h += '<td class="t">GRAND TOTAL</td>';
      else if (k === 'state' || k === 'account') h += '<td></td>';
      else h += `<td class="${cellCls(k)}">${k === 'cm3' ? pm(d.grand[k], true) : pm(d.grand[k])}</td>`;
    }
    h += '</tr>';
  }
  return h + '</tbody></table></div>';
}

async function loadPnl() {
  const el = document.getElementById('content');
  const seq = newLoad();
  if (!pnlBounds) {
    try {
      const r = await fetch('/api/cm3/range');
      pnlBounds = await r.json();
    } catch (e) { pnlBounds = {}; }
    if (pnlBounds && pnlBounds.error) {
      el.innerHTML = `<div class="pnl-warn">${pnlBounds.error}</div>`;
      return;
    }
  }
  // Outside the fetch block on purpose. revealPnlTabIfAvailable() now
  // populates pnlBounds at page load, so by the time anyone opens the tab
  // the block above is skipped -- and with the date defaults inside it,
  // pnlFrom stayed empty and the request went out with no `from`, which
  // the route rejects with "from is required".
  if (!pnlFrom && pnlBounds && pnlBounds.max) {
    pnlTo = pnlBounds.max;
    pnlFrom = pnlTo;
  }
  if (!pnlFrom) {
    el.innerHTML = '<div class="pnl-warn">No imported history yet. ' +
      'Run the workbook import to populate cm3_daily.</div>';
    return;
  }
  if (stale(seq)) return;
  el.innerHTML = '<div class="loading"><div class="spinner"></div>' +
    '<div class="loading-text">Building CM3 P&amp;L&hellip;</div></div>';

  const base = { from: pnlFrom, to: pnlTo };
  if (pnlAcc) base.account = pnlAcc;
  let at, mt;
  try {
    // Both products in parallel: they are independent queries and waiting
    // on them one after the other doubles the time for no reason.
    [at, mt] = await Promise.all(
      ['Arjuna Tea', 'Milk Tea'].map(p =>
        fetch('/api/cm3/pnl?' + new URLSearchParams({ ...base, product: p }))
          .then(r => r.json())));
  } catch (e) { at = { error: e.message }; mt = { error: e.message }; }
  if (stale(seq)) return;

  const accs = pnlBounds.accounts || [];
  let h = '<div class="pnl-bar">' +
    `<div><label>From</label><input type="date" value="${pnlFrom}"
      min="${pnlBounds.min || ''}" max="${pnlBounds.max || ''}"
      onchange="pnlFrom=this.value; if(pnlTo<pnlFrom)pnlTo=pnlFrom; loadPnl()"></div>` +
    `<div><label>To</label><input type="date" value="${pnlTo}"
      min="${pnlBounds.min || ''}" max="${pnlBounds.max || ''}"
      onchange="pnlTo=this.value; loadPnl()"></div>` +
    `<div><label>Account</label><select onchange="pnlAcc=this.value; loadPnl()">
      <option value="">all</option>
      ${accs.map(a => `<option ${a === pnlAcc ? 'selected' : ''}>${a}</option>`).join('')}
    </select></div>` +
    `<div><label>&nbsp;</label><a href="/cm3-config" class="tab"
       style="text-decoration:none;display:inline-block">Rate config</a></div>` +
    '</div>';

  const missing = [...new Set([...(at.missing_rates || []), ...(mt.missing_rates || [])])];
  if (missing.length) {
    h += `<div class="pnl-warn"><strong>${missing.join(', ')}</strong>
      has no rate for this period, so Total Costs and CM3 are not calculated
      for the days that need it. They show &ldquo;rate not set&rdquo; rather
      than a partial total, which would read far better than reality.
      <a href="/cm3-config" style="color:inherit">Set it in Rate config</a>.</div>`;
  }

  // Combined line first: the business figure, before either product's.
  const sum = (a, b, k) => {
    const x = (a.grand || {})[k], y = (b.grand || {})[k];
    return (x == null || y == null) ? null : x + y;
  };
  const both = {
    units: sum(at, mt, 'units'), gross: sum(at, mt, 'gross'),
    cogs: sum(at, mt, 'cogs'), cpu_gst: sum(at, mt, 'cpu_gst'),
    net_revenue: sum(at, mt, 'net_revenue'), cm3: sum(at, mt, 'cm3'),
  };
  h += '<div class="stats-bar" style="border-radius:8px;margin-bottom:12px">' +
    `<div class="stat"><div class="sl">Units (AT+MT)</div><div class="sv">${pm(both.units)}</div></div>` +
    `<div class="stat"><div class="sl">Gross Revenue</div><div class="sv">${pm(both.gross)}</div></div>` +
    `<div class="stat"><div class="sl">Net Revenue</div><div class="sv">${pm(both.net_revenue)}</div></div>` +
    `<div class="stat"><div class="sl">Spend +GST</div><div class="sv">${pm(both.cpu_gst)}</div></div>` +
    `<div class="stat"><div class="sl">Combined CM3</div><div class="sv">${pm(both.cm3, true)}</div></div>` +
    '</div>';

  // Side by side on a wide screen, stacked on a narrow one. Thirteen
  // columns each is a lot, so each table scrolls inside its own half
  // rather than pushing the page sideways.
  h += '<div style="display:flex;gap:14px;flex-wrap:wrap;align-items:flex-start">' +
       `<div style="flex:1;min-width:460px">${pnlTable(at, 'Arjuna Tea')}</div>` +
       `<div style="flex:1;min-width:460px">${pnlTable(mt, 'Milk Tea')}</div>` +
       '</div>';

  h += `<div class="pnl-note">${(at.row_count || 0) + (mt.row_count || 0)} rows.
    &#10033; marks a frozen row &mdash; imported from the sheet and reported
    exactly as it stood. From 1 December both products are written live from
    Shopify orders and Meta spend on every refresh, so a day fills in as its
    orders arrive.</div>`;
  el.innerHTML = h;
}

function fmtDay(iso) {
  const [y, m, dd] = iso.split('-').map(Number);
  const MON = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  return `${dd} ${MON[m-1]}`;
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
  const seq = newLoad();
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
    if (stale(seq)) return;
    render(j, currentTab);
  } catch(e) {
    if (stale(seq)) return;
    el.innerHTML = `<div class="loading"><div class="loading-text" style="color:var(--red)">Error: ${e.message}</div></div>`;
  }
}

async function loadDelta() {
  const seq = newLoad();
  const el = document.getElementById('content');
  el.innerHTML = '<div class="loading"><div class="spinner"></div><div class="loading-text">Fetching hourly delta data...</div></div>';
  try {
    const d = datePick();
    let url = d ? `/api/delta?date=${d}` : '/api/delta';
    if (isFresh) url += (url.includes('?') ? '&' : '?') + 'fresh=1';
    const r = await fetch(url);
    const j = await r.json();
    if (j.error) throw new Error(j.error);
    if (stale(seq)) return;
    renderDelta(j);
  } catch(e) {
    if (stale(seq)) return;
    el.innerHTML = `<div class="loading"><div class="loading-text" style="color:var(--red)">Error: ${e.message}</div></div>`;
  }
}

// The CVR and CPT tabs each compare up to 3 dates; empty slots are
// ignored. They keep separate selections -- changing the dates on one
// must not move the other -- but share the picker, so the two cannot
// drift apart in behaviour. `kind` namespaces the input ids.
let cvrDates = null;
let cptDates = null;

const getDates = kind => kind === 'cvr' ? cvrDates : cptDates;
function setDates(kind, v) { if (kind === 'cvr') cvrDates = v; else cptDates = v; }
const loadFor = kind => kind === 'cvr' ? loadCvr() : loadCpt();

function defaultDates() {
  const base = datePick() ? new Date(datePick() + 'T00:00:00') : new Date();
  // Format in local time — toISOString() would shift IST back a day
  const pad = n => String(n).padStart(2, '0');
  const iso = dt => dt.getFullYear() + '-' + pad(dt.getMonth() + 1) + '-' + pad(dt.getDate());
  const prev = new Date(base);
  prev.setDate(base.getDate() - 1);
  return [iso(prev), iso(base), ''];
}

function applyDates(kind) {
  const picked = [0, 1, 2]
    .map(i => (document.getElementById(kind + 'Date' + i) || {}).value || '')
    .filter(Boolean);
  if (!picked.length) {
    alertInline(kind, 'Pick at least one date');
    return;
  }
  setDates(kind, [picked[0] || '', picked[1] || '', picked[2] || '']);
  loadFor(kind);
}

function alertInline(kind, msg) {
  const w = document.getElementById(kind + 'Warn');
  if (w) { w.textContent = msg; w.style.display = 'block'; }
}

function datesPicker(kind) {
  const d = getDates(kind);
  const v = i => (d && d[i]) ? d[i] : '';
  let h = '<div class="section"><div class="section-title">Compare Dates ' +
          '<span class="badge">up to 3</span></div>';
  h += '<div class="cvr-picker">';
  for (let i = 0; i < 3; i++) {
    h += `<label>Date ${i + 1}${i === 2 ? ' (optional)' : ''}` +
         `<input type="date" id="${kind}Date${i}" class="date-pick" value="${v(i)}"></label>`;
  }
  h += `<button class="btn btn-primary" onclick="applyDates('${kind}')">Apply</button>`;
  h += `<button class="btn btn-secondary" onclick="setDates('${kind}', defaultDates()); loadFor('${kind}')">Reset</button>`;
  h += `</div><div id="${kind}Warn" class="cvr-warn" style="display:none"></div></div>`;
  return h;
}

// Keep a tab's picker in step with the dates the server actually used.
function syncDates(kind, dates) {
  if (!dates.length) return;
  setDates(kind, [dates[0] ? dates[0].date : '',
                  dates[1] ? dates[1].date : '',
                  dates[2] ? dates[2].date : '']);
}

async function loadCvr() {
  const seq = newLoad();
  const el = document.getElementById('content');
  if (!cvrDates) cvrDates = defaultDates();
  const picked = cvrDates.filter(Boolean);
  el.innerHTML = '<div class="loading"><div class="spinner"></div><div class="loading-text">Fetching CVR for ' + picked.length + ' date(s)...</div></div>';
  try {
    let url = '/api/cvr?dates=' + encodeURIComponent(picked.join(','));
    if (isFresh) url += '&fresh=1';
    const r = await fetch(url);
    const j = await r.json();
    if (j.error) throw new Error(j.error);
    if (stale(seq)) return;
    renderCvr(j);
  } catch(e) {
    if (stale(seq)) return;
    el.innerHTML = `<div class="loading"><div class="loading-text" style="color:var(--red)">Error: ${e.message}</div></div>`;
  }
}

function renderCvr(d) {
  const el = document.getElementById('content');
  const P = v => v != null ? v.toFixed(2) + '%' : '—';
  const cls = v => v >= 2 ? 'up' : v < 1 ? 'down' : '';
  const dates = d.dates || [];

  syncDates('cvr', dates);

  let html = datesPicker('cvr');

  if (!d.rows || d.rows.length === 0) {
    html += '<div class="loading"><div class="loading-text">No CVR data for these dates.</div></div>';
    el.innerHTML = html;
    return;
  }

  html += '<div class="section"><div class="section-title">Conversion Rates</div>';
  html += '<div class="tbl-wrap"><table><thead>';
  html += '<tr><th rowspan="2">Account</th>';
  for (const dt of dates) {
    html += `<th colspan="4" style="text-align:center;border-bottom:1px solid var(--border)">${dt.label}</th>`;
  }
  html += '</tr><tr>';
  for (const _ of dates) {
    html += '<th class="num">Clicks</th><th class="num">Panel CVR</th>' +
            '<th class="num">Orders</th><th class="num">Real CVR</th>';
  }
  html += '</tr></thead><tbody>';

  for (const r of d.rows) {
    html += `<tr><td><b>${r.account}</b></td>`;
    for (const c of r.cells) {
      html += `<td class="num">${F(c.clicks)}</td>` +
              `<td class="num ${cls(c.panel)}"><b>${P(c.panel)}</b></td>` +
              `<td class="num">${F(c.orders)}</td>` +
              `<td class="num ${cls(c.real)}"><b>${P(c.real)}</b></td>`;
    }
    html += '</tr>';
  }
  html += '</tbody>';

  if (d.totals && d.totals.length) {
    html += '<tfoot><tr><td><b>Total</b></td>';
    for (const c of d.totals) {
      html += `<td class="num">${F(c.clicks)}</td><td class="num"><b>${P(c.panel)}</b></td>` +
              `<td class="num">${F(c.orders)}</td><td class="num"><b>${P(c.real)}</b></td>`;
    }
    html += '</tr></tfoot>';
  }
  html += '</table></div></div>';
  el.innerHTML = html;
}

async function loadCpt() {
  const seq = newLoad();
  const el = document.getElementById('content');
  if (!cptDates) cptDates = defaultDates();
  const picked = cptDates.filter(Boolean);
  el.innerHTML = '<div class="loading"><div class="spinner"></div><div class="loading-text">Fetching CPT for ' + picked.length + ' date(s)...</div></div>';
  try {
    let url = '/api/cpt?dates=' + encodeURIComponent(picked.join(','));
    if (isFresh) url += '&fresh=1';
    const r = await fetch(url);
    const j = await r.json();
    if (j.error) throw new Error(j.error);
    if (stale(seq)) return;
    renderCpt(j);
  } catch(e) {
    if (stale(seq)) return;
    el.innerHTML = `<div class="loading"><div class="loading-text" style="color:var(--red)">Error: ${e.message}</div></div>`;
  }
}

function renderCpt(d) {
  const el = document.getElementById('content');
  const R = v => v ? '\u20b9' + v.toLocaleString('en-IN') : '\u2014';
  const dates = d.dates || [];

  // Real CPT is read against this account's own panel CPT, because the
  // gap between them is the whole point of the tab. A real CPT at or
  // below panel means Shopify found at least as many sales as Meta
  // claimed; well above it means Meta is counting conversions we cannot
  // see in orders. A flat rupee threshold would be meaningless across
  // accounts whose CPTs differ by an order of magnitude.
  const gapCls = (panel, real) => {
    if (!panel || !real) return '';
    if (real <= panel) return 'up';
    return real >= panel * 1.5 ? 'down' : '';
  };

  syncDates('cpt', dates);

  let html = datesPicker('cpt');

  if (!d.rows || d.rows.length === 0) {
    html += '<div class="loading"><div class="loading-text">No CPT data for these dates.</div></div>';
    el.innerHTML = html;
    return;
  }

  html += '<div class="section"><div class="section-title">Cost Per Transaction ' +
          '<span class="badge">incl. 18% GST</span></div>';
  html += '<div class="tbl-wrap"><table><thead>';
  html += '<tr><th rowspan="2">Account</th>';
  for (const dt of dates) {
    html += `<th colspan="5" style="text-align:center;border-bottom:1px solid var(--border)">${dt.label}</th>`;
  }
  html += '</tr><tr>';
  for (const _ of dates) {
    html += '<th class="num">Spend</th>' +
            '<th class="num">Purch</th><th class="num">Units</th>' +
            '<th class="num">Panel CPT</th><th class="num">Real CPT</th>';
  }
  html += '</tr></thead><tbody>';

  // The two denominators sit together and the two CPTs sit together, so
  // panel and real can be read against each other without the eye having
  // to jump a column.
  const cells = c =>
    `<td class="num">${R(c.spend)}</td>` +
    `<td class="num">${F(c.purch)}</td>` +
    `<td class="num">${F(c.units)}</td>` +
    `<td class="num"><b>${R(c.panel)}</b></td>` +
    `<td class="num ${gapCls(c.panel, c.real)}"><b>${R(c.real)}</b></td>`;

  for (const r of d.rows) {
    html += `<tr><td><b>${r.account}</b></td>`;
    for (const c of r.cells) html += cells(c);
    html += '</tr>';
  }
  html += '</tbody>';

  if (d.totals && d.totals.length) {
    html += '<tfoot><tr><td><b>Total</b></td>';
    for (const c of d.totals) html += cells(c);
    html += '</tr></tfoot>';
  }
  html += '</table></div>';
  html += '<div style="margin-top:8px;font-size:0.75rem;color:var(--fg2)">' +
          'Panel CPT = spend &times; 1.18 &divide; Meta purchases &nbsp;&bull;&nbsp; ' +
          'Real CPT = spend &times; 1.18 &divide; Shopify units, the same CPT ' +
          'the AT, MT, state and account tabs show.</div>';
  html += '</div>';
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
  html += `<div class="stat-card"><div class="label">${label} CPT</div><div class="value">${F(t.cpt)}</div></div>`;
  html += `<div class="stat-card"><div class="label">${label} Spend</div><div class="value">${F(Math.round(t.s))}</div></div>`;
  html += `<div class="stat-card"><div class="label">Total Spend (all)</div><div class="value">${F(h.spend_total)}</div></div>`;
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

// FA3 is reported by bracket (North / South), not by state, because its
// campaigns target a half of the country. The engine hands us one row per
// (bracket, state) with a `bracket` field set, and deliberately no parent
// row -- a parent carrying its children's totals would be double-counted
// by every aggregate that sums these rows. So the bracket header is
// computed here from its own children, which also means the header and
// the rows under it can never drift apart.
function fa3Group(rows, gid) {
  const sum = (k) => rows.reduce((a, r) => a + (r[k] || 0), 0);
  const o = sum('orders'), u = sum('units');
  const g = sum('gross'), sp = sum('raw_spend');
  // CPT is derived, never summed: it is spend x 1.18 / units.
  const cpt = u > 0 ? Math.round(sp * 1.18 / u) : 0;
  const label = rows[0].bracket;
  // The states inside this bracket, biggest first -- the bracket summary
  // the states sit behind, so the row reads without expanding it.
  const inner = rows.filter(r => r.units > 0).map(r => r.segment).join(', ');

  let h = `<tr class="fa3-head" data-g="${gid}" role="button" tabindex="0"`
        + ` aria-expanded="false" title="Click to show the states">`
        + `<td><span class="caret">&#9656;</span> <b>${label}</b>`
        + (inner ? ` <span class="fa3-states">(${inner})</span>` : '')
        + `</td>`
        + `<td class="num">${o}</td><td class="num">${u}</td>`
        + `<td class="num"><b>${F(cpt)}</b></td>`
        + `<td class="num">${F(g)}</td><td class="num">${F(Math.round(sp))}</td>`
        + `<td>${rows[0].account}</td></tr>`;
  for (const r of rows) {
    h += `<tr class="fa3-kid g${gid}" hidden>`
       + `<td class="fa3-indent">${r.segment}</td>`
       + `<td class="num">${r.orders}</td><td class="num">${r.units}</td>`
       + `<td class="num"><b>${F(r.cpt)}</b></td>`
       + `<td class="num">${F(r.gross)}</td><td class="num">${F(r.raw_spend)}</td>`
       + `<td>${r.account}</td></tr>`;
  }
  return h;
}

// Delegated once, so tables re-rendered later keep working without
// rebinding. Toggling `hidden` rather than style.display keeps the rows
// out of the accessibility tree too.
if (!window.__fa3Bound) {
  window.__fa3Bound = true;
  const toggle = (head) => {
    const gid = head.dataset.g;
    const open = head.getAttribute('aria-expanded') === 'true';
    head.setAttribute('aria-expanded', open ? 'false' : 'true');
    head.classList.toggle('open', !open);
    document.querySelectorAll('.fa3-kid.g' + gid)
            .forEach(el => { el.hidden = open; });
  };
  document.addEventListener('click', (e) => {
    const head = e.target.closest && e.target.closest('.fa3-head');
    if (head) toggle(head);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const head = e.target.closest && e.target.closest('.fa3-head');
    if (head) { e.preventDefault(); toggle(head); }
  });
}

let __fa3Gid = 0;

function matrixTable(t, title) {
  if (!t.rows.length && t.totals.u === 0) return '';
  let h = `<div class="section"><div class="section-title">${title} <span class="badge">${t.totals.u} units</span></div>`;
  h += '<div class="tbl-wrap"><table><thead><tr>';
  h += '<th>Segment</th><th class="num">Orders</th><th class="num">Units</th><th class="num">CPT</th><th class="num">Gross</th><th class="num">Raw Spend</th><th>Account</th>';
  h += '</tr></thead><tbody>';
  let pend = [];
  const flush = () => {
    if (pend.length) { h += fa3Group(pend, ++__fa3Gid); pend = []; }
  };
  for (const r of t.rows) {
    if (r.bracket) {
      // Rows arrive grouped by bracket; a change of bracket closes the
      // previous group.
      if (pend.length && pend[0].bracket !== r.bracket) flush();
      pend.push(r);
      continue;
    }
    flush();
    h += `<tr><td>${r.segment}</td><td class="num">${r.orders}</td><td class="num">${r.units}</td><td class="num"><b>${F(r.cpt)}</b></td><td class="num">${F(r.gross)}</td><td class="num">${F(r.raw_spend)}</td><td>${r.account}</td></tr>`;
  }
  flush();
  h += '</tbody><tfoot><tr>';
  h += `<td><b>Total</b></td><td class="num">${t.totals.o}</td><td class="num">${t.totals.u}</td><td class="num"><b>${F(t.totals.cpt)}</b></td><td class="num">${F(Math.round(t.totals.g))}</td><td class="num">${F(Math.round(t.totals.s))}</td><td></td>`;
  h += '</tr></tfoot></table></div></div>';
  return h;
}

function stateTable(t, label) {
  if (!t.rows.length) return '';
  let h = '<div class="section"><div class="section-title">State Summary (' + label + ') <span class="badge">' + t.totals.units + ' units</span></div>';
  h += '<div class="tbl-wrap"><table><thead><tr><th>#</th><th>State</th><th class="num">Orders</th><th class="num">Units</th><th class="num">CPT</th><th class="num">Gross</th><th class="num">Spend</th></tr></thead><tbody>';
  for (const r of t.rows) {
    h += `<tr><td>${r.rank}</td><td>${r.state}</td><td class="num">${r.orders}</td><td class="num">${r.units}</td><td class="num"><b>${F(r.cpt)}</b></td><td class="num">${F(r.gross)}</td><td class="num">${F(r.raw_spend)}</td></tr>`;
  }
  h += `</tbody><tfoot><tr><td></td><td><b>Total</b></td><td class="num">${t.totals.orders}</td><td class="num">${t.totals.units}</td><td class="num"><b>${F(t.totals.cpt)}</b></td><td class="num">${F(Math.round(t.totals.gross))}</td><td class="num">${F(Math.round(t.totals.raw_spend))}</td></tr></tfoot></table></div></div>`;
  return h;
}

function accountTable(t, label) {
  if (!t.rows.length) return '';
  let h = '<div class="section"><div class="section-title">Account Summary (' + label + ') <span class="badge">' + t.totals.units + ' units</span></div>';
  h += '<div class="tbl-wrap"><table><thead><tr><th>Account</th><th class="num">Orders</th><th class="num">Units</th><th class="num">CPT</th><th class="num">Gross</th><th class="num">Spend</th></tr></thead><tbody>';
  for (const r of t.rows) {
    h += `<tr><td>${r.account}</td><td class="num">${r.orders}</td><td class="num">${r.units}</td><td class="num"><b>${F(r.cpt)}</b></td><td class="num">${F(r.gross)}</td><td class="num">${F(r.raw_spend)}</td></tr>`;
  }
  h += `</tbody><tfoot><tr><td><b>Total</b></td><td class="num">${t.totals.orders}</td><td class="num">${t.totals.units}</td><td class="num"><b>${F(t.totals.cpt)}</b></td><td class="num">${F(Math.round(t.totals.gross))}</td><td class="num">${F(Math.round(t.totals.raw_spend))}</td></tr></tfoot></table></div></div>`;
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

  let html = `<div class="slot-header"><span>${slot.slot}</span><span class="slot-stats">${totalOrders} ord &middot; ${totalUnits} u &middot; ${F(totalSpend)}</span></div>`;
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
    h += `<tr><td>${r.rank}</td><td>${r.state}</td><td class="num">${r.orders}</td><td class="num">${r.units}</td><td class="num"><b>${F(r.cpt)}</b></td><td class="num">${F(r.gross)}</td><td class="num">${F(r.raw_spend)}</td></tr>`;
  }
  h += `</tbody><tfoot><tr><td></td><td><b>Total</b></td><td class="num">${t.totals.orders}</td><td class="num">${t.totals.units}</td><td class="num"><b>${F(t.totals.cpt)}</b></td><td class="num">${F(Math.round(t.totals.gross))}</td><td class="num">${F(Math.round(t.totals.raw_spend))}</td></tr></tfoot></table></div></div>`;
  return h;
}

function deltaAccTable(t, slot) {
  if (!t.rows.length) return '';
  let h = '<div class="section"><div class="section-title">Account Summary (Core) — ' + slot + ' <span class="badge">' + t.totals.units + ' units</span></div>';
  h += '<div class="tbl-wrap"><table><thead><tr><th>Account</th><th class="num">Orders</th><th class="num">Units</th><th class="num">CPT</th><th class="num">Gross</th><th class="num">Spend</th></tr></thead><tbody>';
  for (const r of t.rows) {
    h += `<tr><td>${r.account}</td><td class="num">${r.orders}</td><td class="num">${r.units}</td><td class="num"><b>${F(r.cpt)}</b></td><td class="num">${F(r.gross)}</td><td class="num">${F(r.raw_spend)}</td></tr>`;
  }
  h += `</tbody><tfoot><tr><td><b>Total</b></td><td class="num">${t.totals.orders}</td><td class="num">${t.totals.units}</td><td class="num"><b>${F(t.totals.cpt)}</b></td><td class="num">${F(Math.round(t.totals.gross))}</td><td class="num">${F(Math.round(t.totals.raw_spend))}</td></tr></tfoot></table></div></div>`;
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
  const seq = newLoad();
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
    if (stale(seq)) return;
    renderTop20();
  } catch(e) {
    if (stale(seq)) return;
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
    html += `<td class="num">${F(c.spend)}</td>`;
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
    html += `<td class="num"><b>${c.cpt?F(c.cpt):'—'}</b></td>`;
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
revealPnlTabIfAvailable();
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


def _dates_from_args():
    """Read ?dates= / ?date= for the compare-dates tabs.

    Returns (dates, error). `error` is a ready (payload, status) pair when
    the request is malformed, and None otherwise. Shared by the CVR and
    CPT tabs so the two cannot disagree about what a valid request is.

    ?dates=YYYY-MM-DD[,YYYY-MM-DD[,YYYY-MM-DD]] — ?date= still means that
    date compared against the day before it.
    """
    raw = request.args.get('dates', '')
    if raw:
        dates = [d.strip() for d in raw.split(',') if d.strip()]
    else:
        date_str = request.args.get('date')
        if date_str:
            try:
                dt = datetime.strptime(date_str, '%Y-%m-%d')
            except ValueError:
                return None, ({'error': 'Invalid date format, use YYYY-MM-DD'}, 400)
            dates = [(dt - timedelta(days=1)).strftime('%Y-%m-%d'), date_str]
        else:
            dates = []

    for d in dates:
        try:
            datetime.strptime(d, '%Y-%m-%d')
        except ValueError:
            return None, ({'error': f'Invalid date: {d}. Use YYYY-MM-DD'}, 400)
    if len(dates) > CVR_MAX_DATES:
        return None, ({'error': f'Pick at most {CVR_MAX_DATES} dates'}, 400)
    return dates, None


@app.route('/api/cvr')
def api_cvr():
    dates, err = _dates_from_args()
    if err:
        return jsonify(err[0]), err[1]

    fresh = request.args.get('fresh') == '1'
    try:
        data = get_cvr(dates, fresh=fresh)
        return jsonify(data)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/cpt')
def api_cpt():
    dates, err = _dates_from_args()
    if err:
        return jsonify(err[0]), err[1]

    fresh = request.args.get('fresh') == '1'
    try:
        data = get_cpt(dates, fresh=fresh)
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
            if cached and (time.time() - cached['ts']) < CACHE_TTL:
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


# ── CM3 rate config (spec docs/CM3_PROFIT_TRACKER_SPEC.html) ──────────
# Registered as a blueprint on its own URLs. It adds nothing to the
# existing routes and does not read DASHBOARD_HTML, so the dashboard the
# team uses every day cannot break because of a change in cm3_routes.py.
#
# Registration itself is guarded: without psycopg2 or DATABASE_URL the
# dashboard must still start and serve every existing tab, so a missing
# database costs the config screen and nothing else.
try:
    from cm3_routes import bp as _cm3_bp
    from cm3_config_page import CONFIG_HTML as _CM3_CONFIG_HTML

    app.register_blueprint(_cm3_bp)

    @app.route('/cm3-config')
    def cm3_config_page():
        return _CM3_CONFIG_HTML
except Exception as _e:                      # pragma: no cover
    print(f"CM3 config screen unavailable: {_e}")


@app.route('/api/health')
def health():
    return jsonify({'status': 'ok', 'time': _ist_now().isoformat()})


if __name__ == '__main__':
    port = int(os.getenv('PORT', 5001))
    app.run(host='0.0.0.0', port=port, debug=True)
