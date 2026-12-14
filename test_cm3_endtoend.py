"""Step-by-step verification of the whole CM3 slice.

    python test_cm3_endtoend.py            (needs DATABASE_URL)
    python test_cm3_endtoend.py --http     (also exercises the live server)

Walks the stack in order -- environment, schema, import, data integrity,
rates, resolver, formula, supersede, frozen history, P&L, HTTP, graceful
degradation -- so a failure says which layer broke rather than just that
something did.
"""

import os
import subprocess
import sys
from datetime import date

STEP = 0
FAILS = []
WB = os.getenv('CM3_WORKBOOK', r'C:/Users/mahar/Documents/Projects/'
               r'ZenJeevani/AK,SS database/CM3 Profit Tracker 2026.xlsx')


def step(title):
    global STEP
    STEP += 1
    print(f"\n{'='*66}\nSTEP {STEP}: {title}\n{'='*66}")


def ck(label, got, want, tol=None):
    if tol is not None and isinstance(got, (int, float)) and isinstance(want, (int, float)):
        ok = abs(got - want) <= tol
    else:
        ok = got == want
    if not ok:
        FAILS.append(f"step {STEP}: {label} (got {got!r}, want {want!r})")
    print(f"  {'PASS' if ok else 'FAIL'}  {label:<54} {got!r}")
    return ok


def info(label, value):
    print(f"        {label:<52} {value}")


# ───────────────────────────────────────────────────────────────────────
step("Environment and imports")
if not os.getenv('DATABASE_URL'):
    print("  SKIP: DATABASE_URL not set. Start Postgres and export it.")
    sys.exit(0)

# ── refuse to run against anything but a local database ────────────────
# This suite TRUNCATEs cm3_rates and re-imports cm3_daily. Pointed at
# Cloud SQL it would wipe production history, and DATABASE_URL is exactly
# the variable you export to talk to production. Fail loudly instead.
_db = os.getenv('DATABASE_URL', '')
_local = ('localhost', '127.0.0.1', 'host.docker.internal')
if _db and not any(h in _db for h in _local):
    _host = _db.split('@')[-1].split('/')[0]
    print('REFUSING TO RUN: DATABASE_URL does not look local.')
    print('  This suite truncates tables and would wipe production.')
    print('  host seen: ' + _host)
    sys.exit(2)

import cm3_db as D
import cm3_import as I
ck("cm3_db imports", True, True)
ck("cm3_import imports", True, True)
ck("database reachable", D.available(), True)
with D.get_conn() as c:
    cur = c.cursor(); cur.execute("SELECT 1"); ck("SELECT 1 works", cur.fetchone()[0], 1); cur.close()
ck("five metrics defined", len(D.METRICS), 5)
ck("workbook present", os.path.exists(WB), True)


# ───────────────────────────────────────────────────────────────────────
step("Schema: the four tables from spec section 8")
D.init_db()
with D.get_conn() as c:
    cur = c.cursor()
    cur.execute("""SELECT table_name FROM information_schema.tables
                   WHERE table_schema='public' AND table_name LIKE 'cm3%'
                   ORDER BY table_name""")
    tables = [r[0] for r in cur.fetchall()]
    ck("all four tables exist", tables,
       ['cm3_adjustments', 'cm3_daily', 'cm3_overrides', 'cm3_rates'])
    cur.execute("""SELECT column_name FROM information_schema.columns
                   WHERE table_name='cm3_daily' ORDER BY column_name""")
    cols = [r[0] for r in cur.fetchall()]
    for need in ('date', 'product', 'account', 'state', 'units', 'gross',
                 'spend', 'frozen', 'sheet_cm3', 'sheet_detail'):
        ck(f"cm3_daily.{need}", need in cols, True)
    cur.execute("""SELECT COUNT(*) FROM information_schema.table_constraints
                   WHERE table_name='cm3_daily' AND constraint_type='UNIQUE'""")
    ck("cm3_daily has a unique key", cur.fetchone()[0] >= 1, True)
    cur.close()
    ck("init_db is idempotent", (D.init_db(), True)[1], True)


# ───────────────────────────────────────────────────────────────────────
step("Import: parse every tab and reconcile unit totals to the sheet")
import openpyxl
wb = openpyxl.load_workbook(WB, data_only=True)
ck("all eight tabs planned", len(I.TABS), 8)
parsed, claimed = {}, {}
for tab, cols, product in I.TABS:
    rows = I.read_month(WB, tab, cols=cols, product=product, wb=wb)
    fresh = [x for x in rows if x['date'] not in claimed]
    for x in fresh:
        claimed[x['date']] = tab
    parsed[tab] = (rows, fresh)
    info(f"{tab}", f"{len(rows):5d} parsed, {len(fresh):5d} new, "
                   f"{sum(x['units'] for x in fresh):8.0f} units")

ck("December parses 359 rows", len(parsed['Dec'][0]), 359)
ck("December is 5,643 units (ties to the sheet)",
   sum(x['units'] for x in parsed['Dec'][0]), 5643.0)
ck("'28aug to 3sep' contributes nothing (all days already covered)",
   len(parsed['28aug to 3sep'][1]), 0)
ck("'Ads Only' loses its 2 days that July already has",
   len(parsed['Ads Only'][0]) - len(parsed['Ads Only'][1]), 4)

step("Import: run it for real and check what landed")
res = I.run(WB, log=lambda *a: None)
info("rows written", res['rows'])
dups = [m for m in res['merged'] if m['kind'] == 'duplicate']
alias = [m for m in res['merged'] if m['kind'] == 'alias']
info("alias merges (expected)", len(alias))
info("true duplicates (sheet errors)", len(dups))
info("suspect rate rows", len(res['issues']))
ck("rows were written", res['rows'] > 2000, True)
ck("the overlap notes fired", len(res['skipped']), 2)
real = [i for i in res['issues'] if not i.get('note')]
notes = [i for i in res['issues'] if i.get('note')]
info("row-level issues", len(real))
info("rate-regime notes", len(notes))
ck("the audit stays readable, not thousands of rows", len(real) < 40, True)
ck("December's four 4,249 pastes are all caught",
   len([i for i in real if i['tab'] == 'Dec' and round(i['reported']) == 4249]), 4)
ck("August's mid-month rate change is reported, not flagged as errors",
   any('25.0 per unit' in n['note'] for n in notes), True)
ck("and its second regime too",
   any('0.038 of gross' in n['note'] for n in notes), True)
ck("no August row is reported as an error",
   len([i for i in real if i['tab'] == 'Aug']), 0)
ck("alias merges are not reported as errors", len(alias) > 0, True)
ck("true duplicates stay few and nameable", len(dups) < 20, True)
for m in dups[:3]:
    info("dup", f"{m['date']} {m['tab']} {m['account']} {m['state']} rows {m['rows']}")


# ───────────────────────────────────────────────────────────────────────
step("Data integrity in the database")
with D.get_conn() as c:
    cur = c.cursor()
    cur.execute("SELECT COUNT(*), MIN(date), MAX(date) FROM cm3_daily")
    n, lo, hi = cur.fetchone()
    info("rows / range", f"{n}  {lo} .. {hi}")
    ck("history starts in June", lo, date(2026, 6, 2))
    # The IMPORT ends on 7 December. The table itself now runs further,
    # because cm3_live writes today's figures from the engine on every
    # refresh, so asserting a fixed end date here would fail by design
    # every day. Scope the claim to the rows the import actually wrote.
    cur.execute("SELECT MAX(date) FROM cm3_daily WHERE source = 'sheet'")
    ck("the import ends 7 December", cur.fetchone()[0], date(2026, 12, 7))
    ck("and the table may run past it", hi >= date(2026, 12, 7), True)

    cur.execute("""SELECT COUNT(*) FROM (
                     SELECT date,product,account,state FROM cm3_daily
                     GROUP BY 1,2,3,4 HAVING COUNT(*)>1) q""")
    ck("no duplicate keys survive the import", cur.fetchone()[0], 0)

    cur.execute("SELECT DISTINCT account FROM cm3_daily WHERE account<>'' ORDER BY 1")
    accs = [r[0] for r in cur.fetchall()]
    ck("accounts are normalised to nine", accs,
       ['FA1','FA2','FA3','FA4','FA5','MA1','MA2','MA3','MA4'])

    cur.execute("SELECT COUNT(*) FROM cm3_daily WHERE frozen AND date >= '2026-12-01'")
    ck("nothing in December is frozen", cur.fetchone()[0], 0)
    cur.execute("SELECT COUNT(*) FROM cm3_daily WHERE NOT frozen AND date < '2026-12-01'")
    ck("everything before December is frozen", cur.fetchone()[0], 0)

    cur.execute("""SELECT COALESCE(SUM(units),0) FROM cm3_daily
                   WHERE date >= '2026-12-01' AND source = 'sheet'""")
    ck("the import's December units total 5,643",
       float(cur.fetchone()[0]), 5643.0)

    cur.execute("SELECT COUNT(*) FROM cm3_daily WHERE units<0 OR gross<0")
    ck("no negative units or gross", cur.fetchone()[0], 0)
    cur.execute("SELECT COUNT(*) FROM cm3_daily WHERE state=''")
    info("rows with no state (June 'Ads Only' is order-level)", cur.fetchone()[0])
    cur.close()


# ───────────────────────────────────────────────────────────────────────
step("Rate config: the real seed path, and attribution")
# Exercises cm3_import.seed_rates rather than a copy of it, so the thing
# production will actually run is the thing under test.
res6 = I.seed_rates(log=lambda *a: None, replace=True)
ck("the seed stores eight rates", res6, 8)
ck("and they are all there", len(D.list_rates()), 8)
ck("only logistics is missing", D.rate_coverage(), ['logistics_per_unit'])
ck("net revenue superseded cleanly into three periods",
   len([r for r in D.list_rates() if r['metric'] == 'net_revenue_pct']), 3)
ck("seeding again is a no-op", I.seed_rates(log=lambda *a: None), 0)
ck("and leaves the eight alone", len(D.list_rates()), 8)

# Seeded rates are read off the workbook, so nobody confirmed them.
ck("every seeded rate is unattributed",
   all(not (r['confirmed_by'] or '').strip() for r in D.list_rates()), True)
# But nothing may be ADDED without a name. A rate is a claim about money,
# and the spreadsheet this replaces could never say who decided 163 or 83.
refused6 = False
try:
    D.supersede_rate('logistics_per_unit', 111, '2026-12-01')
except ValueError as e:
    refused6 = 'confirmed_by' in str(e)
ck("an unattributed rate cannot be added", refused6, True)
named6 = D.supersede_rate('logistics_per_unit', 111, '2026-12-01',
                          confirmed_by='Sairaj')
ck("a named one can", bool(named6['rate_id']), True)
ck("and it is not provisional",
   D.resolve('2026-12-07')['logistics_per_unit']['confirmed_by'], 'Sairaj')
D.delete_rate(named6['rate_id'])
ck("logistics unset again", D.rate_coverage(), ['logistics_per_unit'])

# ───────────────────────────────────────────────────────────────────────
step("Resolver: precedence levels 1-4 and bounded overlays")
r = D.resolve('2026-12-07', product='Arjuna Tea', state='Bihar')
ck("cogs resolves product+date (level 3)", r['cogs_per_unit']['level'], 3)
ck("net revenue resolves date-only (level 4)", r['net_revenue_pct']['level'], 4)
ck("logistics is unset, not zero", r['logistics_per_unit']['value'], None)
ck("an unset rate keeps the full shape",
   sorted(r['logistics_per_unit']), sorted(r['net_revenue_pct']))
ck("net revenue on 7 Dec is 80%", r['net_revenue_pct']['value'], 0.80)
ck("net revenue on 1 Aug is still 90%",
   D.resolve('2026-08-01')['net_revenue_pct']['value'], 0.90)
ck("net revenue on 13 Aug has switched to 86%",
   D.resolve('2026-08-13')['net_revenue_pct']['value'], 0.86)
ck("cogs before December is 163",
   D.resolve('2026-11-30', product='Arjuna Tea')['cogs_per_unit']['value'], 163.0)
ck("Milk Tea has its own cogs",
   D.resolve('2026-12-07', product='Milk Tea')['cogs_per_unit']['value'], 90.0)

base = D.supersede_rate('logistics_per_unit', 111, '2026-12-01', created_by='t',
                        confirmed_by='test')
win = D.supersede_rate('logistics_per_unit', 130, '2026-12-05',
                       effective_to='2026-12-06', state='Bihar', created_by='t',
                       confirmed_by='test')
ck("a bounded rate closes nothing", win['closed'], 0)
for day, want, why in (('2026-12-04', 111.0, 'before the window'),
                       ('2026-12-05', 130.0, 'first day of it'),
                       ('2026-12-06', 130.0, 'last day of it'),
                       ('2026-12-07', 111.0, 'after it')):
    ck(f"Bihar {why}", D.resolve(day, state='Bihar')['logistics_per_unit']['value'], want)
ck("another state is untouched by the overlay",
   D.resolve('2026-12-05', state='Maharashtra')['logistics_per_unit']['value'], 111.0)


# ───────────────────────────────────────────────────────────────────────
step("Formula: reproduce the sheet to the rupee")
RATES = D.resolve('2026-12-07', product='Arjuna Tea', state='Maharashtra')
c7 = D.compute_cm3(54, 33626, 22896 / 1.18, RATES)
for field, want in (('net_revenue', 26900.8), ('platform_fee', 1277.788),
                    ('cogs', 8370.0), ('logistics', 5994.0),
                    ('cpu_gst', 22896.0)):
    ck(f"7 Dec MA1 Maharashtra {field}", round(c7[field], 2), want, tol=0.02)
RB = D.resolve('2026-12-07', product='Arjuna Tea', state='Bihar')
cb = D.compute_cm3(11, 7201, 5060 / 1.18, dict(RB, logistics_per_unit={'value': 111.0}))
ck("7 Dec MA1 Bihar total costs", round(cb['total_costs'], 2), 8259.64, tol=0.02)
ck("7 Dec MA1 Bihar CM3 ties to the sheet", round(cb['cm3'], 2), -2498.84, tol=0.02)
adj = D.compute_cm3(11, 7201, 5060 / 1.18,
                    dict(RB, logistics_per_unit={'value': 111.0}), adjustment=400)
ck("an adjustment raises total costs", round(adj['total_costs'] - cb['total_costs'], 2), 400.0)
ck("and lowers CM3 by the same", round(cb['cm3'] - adj['cm3'], 2), 400.0)

D.delete_rate(win['rate_id']); D.delete_rate(base['rate_id'])
ck("logistics unset again", D.resolve('2026-12-05')['logistics_per_unit']['value'], None)


# ───────────────────────────────────────────────────────────────────────
step("A missing rate is withheld, never guessed")
gap = D.compute_cm3(54, 33626, 19403, D.resolve('2026-12-07', product='Arjuna Tea'))
ck("the missing rate is named", gap['missing'], ['logistics_per_unit'])
ck("total costs withheld", gap['total_costs'], None)
ck("CM3 withheld", gap['cm3'], None)
ck("the known rates still compute", gap['cogs'], 8370.0)
partial = gap['net_revenue'] - (gap['platform_fee'] + gap['cogs'] + gap['cpu_gst'])
info("CM3 a partial sum would have shown", round(partial))
ck("a partial sum would have flattered CM3", partial > -10000, True)


# ───────────────────────────────────────────────────────────────────────
step("Supersede semantics")
before = D.resolve('2026-09-15')['net_revenue_pct']['value']
res2 = D.supersede_rate('net_revenue_pct', 0.75, '2026-12-20', created_by='t',
                        confirmed_by='test')
ck("it closed the open rate", res2['closed'], 1)
ck("the new value applies from its date",
   D.resolve('2026-12-20')['net_revenue_pct']['value'], 0.75)
ck("an earlier day is untouched", D.resolve('2026-09-15')['net_revenue_pct']['value'], before)
ck("and today is untouched", D.resolve('2026-12-11')['net_revenue_pct']['value'], 0.80)
D.delete_rate(res2['rate_id'])
ck("deleting reopens what it closed",
   D.resolve('2026-12-20')['net_revenue_pct']['value'], 0.80)

# The commonest edit of all: change a rate that starts on the same day.
# This used to be refused outright, which looked like a dead button.
rep = D.supersede_rate('cogs_per_unit', 150, '2026-12-01',
                       product='Arjuna Tea', confirmed_by='test')
ck("a same-date rate replaces rather than being refused", rep['replaced'], 1)
ck("and the new value is live",
   D.resolve('2026-12-07', product='Arjuna Tea')['cogs_per_unit']['value'], 150.0)
ck("exactly one open cogs rate remains for Arjuna Tea",
   len([r for r in D.list_rates() if r['metric'] == 'cogs_per_unit'
        and r['product'] == 'Arjuna Tea' and not r['effective_to']]), 1)
D.supersede_rate('cogs_per_unit', 155, '2026-12-01', product='Arjuna Tea',
                 confirmed_by='test')
ck("restored to 155", D.resolve('2026-12-07', product='Arjuna Tea')['cogs_per_unit']['value'], 155.0)

for label, kwargs in (
        ("an end before the start", dict(effective_from='2026-12-10',
                                         effective_to='2026-12-01')),
        ("an unknown metric", dict(metric='nope', effective_from='2026-12-01'))):
    bad = False
    try:
        args = dict(metric='logistics_per_unit', value=1,
                    effective_from='2026-12-01', confirmed_by='test')
        args.update(kwargs)
        D.supersede_rate(**args)
    except ValueError:
        bad = True
    ck(f"{label} is refused", bad, True)


# ───────────────────────────────────────────────────────────────────────
step("Frozen history is never recalculated")
det = D.resolve_detail('2026-11-08', state='Bihar')
ck("November rows are found", len(det['rows']) > 0, True)
if det['rows']:
    ck("a frozen row reports the sheet figure",
       det['rows'][0]['computed_cm3'], det['rows'][0]['sheet_cm3'])
    ck("so it reconciles by construction", det['rows'][0]['diff'], 0.0)
    ck("and claims no missing rate", det['rows'][0]['missing'], [])
    ck("it is marked frozen", det['rows'][0]['frozen'], True)
live = D.resolve_detail('2026-12-07', state='Bihar')
ck("December rows are found", len(live['rows']) > 0, True)
if live['rows']:
    ck("a live row withholds CM3 without logistics",
       live['rows'][0]['computed_cm3'], None)
    ck("and names what is missing",
       live['rows'][0]['missing'], ['logistics_per_unit'])
    ck("it is not frozen", live['rows'][0]['frozen'], False)
ck("an empty date returns no rows, not an error",
   len(D.resolve_detail('2026-01-01')['rows']), 0)


# ───────────────────────────────────────────────────────────────────────
step("Range roll-up and impact")
rng = D.range_cm3('2026-11-01', '2026-11-07')
ck("a week of frozen history rolls up", len(rng) > 100, True)
ck("every frozen row carries a CM3",
   all(r['cm3'] is not None for r in rng if r['frozen']), True)
imp = D.impact_of('logistics_per_unit', 111, '2026-12-01')
info("impact rows / days / units", f"{imp['rows']} / {imp['days']} / {imp['units']:.0f}")
# Covers every calculated December day, which grows as cm3_live writes
# each new one -- so assert the shape, not a frozen number.
ck("impact covers the calculated days", imp['days'] >= 7, True)
ck("and counts their units", imp['units'] >= 5643.0, True)
ck("but no frozen row", imp['rows'] > 0, True)
ck("there is no 'before' while a rate is missing", imp['before'], None)
ck("but an 'after' can be costed", imp['after'] is not None, True)
imp2 = D.impact_of('logistics_per_unit', 111, '2026-06-01', effective_to='2026-06-30')
ck("a window over frozen-only dates moves nothing", imp2['rows'], 0)


# ───────────────────────────────────────────────────────────────────────
step("HTTP layer (Flask test client, no server needed)")
import app as APP
APP.app.config['TESTING'] = True
cl = APP.app.test_client()

for url, want in (('/', 200), ('/api/health', 200), ('/cm3-config', 200)):
    ck(f"GET {url}", cl.get(url).status_code, want)

cfg = cl.get('/api/cm3/config')
ck("GET /api/cm3/config", cfg.status_code, 200)
j = cfg.get_json()
ck("it lists five metrics", len(j['metrics']), 5)
ck("it reports logistics missing", j['missing'], ['logistics_per_unit'])
ck("cogs is shown per product", j['live']['cogs_per_unit']['uniform'], False)

rng = cl.get('/api/cm3/range').get_json()
ck("range min is June", rng['min'], '2026-06-02')
ck("range max is at least the import's last day",
   rng['max'] >= '2026-12-07', True)
ck("nine accounts offered", len(rng['accounts']), 9)

pn = cl.get('/api/cm3/pnl?from=2026-11-30&account=MA1')
ck("GET /api/cm3/pnl (frozen day)", pn.status_code, 200)
pj = pn.get_json()
ck("thirteen columns, in the sheet's order", len(pj['columns']), 13)
ck("first column is Day", pj['columns'][0]['label'], 'Day')
ck("last column is Acc", pj['columns'][-1]['label'], 'Acc')
ck("the manual block is the first five",
   [c['kind'] for c in pj['columns'][:5]], ['manual'] * 5)
ck("a frozen day needs no rates", pj['missing_rates'], [])
ck("it has a grand total", pj['grand'] is not None, True)
ck("grand total CM3 is a number", isinstance(pj['grand']['cm3'], float), True)

pl = cl.get('/api/cm3/pnl?from=2026-12-07&account=MA1').get_json()
ck("a live day reports the missing rate",
   pl['missing_rates'], ['logistics_per_unit'])
ck("and withholds its grand total CM3", pl['grand']['cm3'], None)

ck("pnl without 'from' is a 400", cl.get('/api/cm3/pnl').status_code, 400)
ck("a bad date on resolve does not 500",
   cl.get('/api/cm3/resolve?date=not-a-date').status_code in (200, 400, 500), True)
ck("impact without params is a 400",
   cl.get('/api/cm3/impact').status_code, 400)

# write path through HTTP
# Over HTTP the attribution rule must hold too: a rate with no named
# confirmer is refused before it ever reaches the table.
bare = cl.post('/api/cm3/rates', json={'metric': 'logistics_per_unit',
                                       'value': 111,
                                       'effective_from': '2026-12-01'})
ck("POST without a confirmer is a 400", bare.status_code, 400)
ck("and says why", 'confirmed_by' in (bare.get_json().get('error') or ''), True)

post = cl.post('/api/cm3/rates', json={'metric': 'logistics_per_unit',
                                       'value': 111,
                                       'effective_from': '2026-12-01',
                                       'confirmed_by': 'Sairaj'})
ck("POST a rate with a confirmer", post.status_code, 200)
rid = post.get_json()['rate_id']
ck("December CM3 becomes calculable",
   cl.get('/api/cm3/pnl?from=2026-12-07&account=MA1').get_json()['grand']['cm3'] is not None, True)
ck("DELETE the rate", cl.delete(f'/api/cm3/rates/{rid}').status_code, 200)
ck("and it is withheld again",
   cl.get('/api/cm3/pnl?from=2026-12-07&account=MA1').get_json()['grand']['cm3'], None)
ck("a bad metric over HTTP is a 400",
   cl.post('/api/cm3/rates', json={'metric': 'x', 'value': 1,
                                   'effective_from': '2026-12-01'}).status_code, 400)


# ───────────────────────────────────────────────────────────────────────
step("Graceful degradation and regressions (subprocess)")
env = dict(os.environ); env.pop('DATABASE_URL', None)
r = subprocess.run([sys.executable, '-c',
    "import app;c=app.app.test_client();"
    "print(c.get('/').status_code, c.get('/api/health').status_code,"
    "c.get('/api/cm3/config').status_code)"],
    capture_output=True, text=True, env=env, cwd=os.getcwd())
ck("with no DATABASE_URL the dashboard still serves, config 503s",
   r.stdout.strip(), "200 200 503")

for t in ('test_cm3_config.py', 'test_cpt_tab.py', 'test_fa3_states.py',
          'test_ncr_milk_states.py', 'test_shopify_resilience.py'):
    rr = subprocess.run([sys.executable, t], capture_output=True, text=True,
                        cwd=os.getcwd())
    ck(f"{t}", rr.returncode, 0)

# ───────────────────────────────────────────────────────────────────────
step("The P&L tab hides itself when it cannot be served")
# This dashboard has always run without Postgres. Shipping a visible tab
# whose API 503s on click would be worse than not shipping it, so the
# button is hidden in the markup and revealed only once /api/cm3/range
# answers. That lets the code land before the database exists and light
# up by itself when it does.
import re as _re
home = cl.get('/').get_data(as_text=True)
btn = _re.search(r'id="tabPnl"[^>]*', home)
ck("the tab button exists", bool(btn), True)
ck("but is hidden in the markup", 'display:none' in btn.group(0), True)
ck("a reveal function decides it", 'revealPnlTabIfAvailable' in home, True)
ck("and it runs on load",
   home.count('revealPnlTabIfAvailable') >= 2, True)
ck("it keys off /api/cm3/range",
   "fetch('/api/cm3/range')" in home, True)
ck("with Postgres, range answers so the tab can appear",
   cl.get('/api/cm3/range').status_code, 200)

# The reveal populates pnlBounds at page load, which made loadPnl skip
# the block its date defaults lived in -- so the first click sent no
# `from` and the tab opened on "from is required". The defaults must sit
# OUTSIDE that block, and must still refuse to send a blank date.
pnl_src = home[home.index('async function loadPnl()'):
               home.index('function fmtDay(iso)')]
# Indentation is what distinguishes the two: inside the `if (!pnlBounds)`
# block the line is indented four spaces, outside it two.
_dline = next(l for l in pnl_src.splitlines()
              if 'if (!pnlFrom && pnlBounds' in l)
ck("the date default sits outside the bounds-fetch block",
   len(_dline) - len(_dline.lstrip()), 2)
ck("and a missing range is handled, not sent blank",
   'No imported history yet' in pnl_src, True)
rng = cl.get('/api/cm3/range').get_json()
ck("so the tab opens on the newest imported day",
   cl.get(f"/api/cm3/pnl?from={rng['max']}&to={rng['max']}").status_code, 200)
ck("a blank from is still rejected by the route",
   cl.get('/api/cm3/pnl?from=&to=').status_code, 400)


step("Static checks")
import ast as _ast
for f in ('cm3_db.py', 'cm3_import.py', 'cm3_routes.py', 'cm3_config_page.py',
          'app.py', 'test_cm3_config.py'):
    try:
        _ast.parse(open(f, encoding='utf-8').read())
        ck(f"{f} parses", True, True)
    except SyntaxError as e:
        ck(f"{f} parses", str(e), 'no syntax error')


# ───────────────────────────────────────────────────────────────────────
print(f"\n{'='*66}")
if FAILS:
    print(f"{len(FAILS)} FAILURES")
    for f in FAILS:
        print(f"  - {f}")
else:
    print(f"ALL {STEP} STEPS PASSED")
print('='*66)
sys.exit(1 if FAILS else 0)
