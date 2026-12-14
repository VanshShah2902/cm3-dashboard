"""The CM3 formula must reproduce the sheet, and a missing rate must never
become a number.

Standalone: `python test_cm3_config.py`. Needs DATABASE_URL; skips with a
clear message if there is no database, so it is safe in CI without one.

The three things worth guarding:

  1. The formula. Section 4 of the spec is locked, and the 7 December
     MA1/Bihar row is the worked example it is locked against.
  2. A missing rate. Leaving logistics out of December flatters CM3 by
     about a lakh a week, so an absent rate has to stop Total Costs and
     CM3 being produced at all rather than quietly summing the rest.
  3. Supersede, not edit. A rate change must not move a day that the old
     rate covered -- that is the whole reason the config is dated.
"""

import os
import sys
from datetime import date

FAILS = 0


def check(label, got, want, tol=None):
    global FAILS
    if tol is not None and isinstance(got, (int, float)) and isinstance(want, (int, float)):
        ok = abs(got - want) <= tol
    else:
        ok = got == want
    if not ok:
        FAILS += 1
    print(f"{'ok  ' if ok else 'FAIL'} {label:<52} {got!r} vs {want!r}")


if not os.getenv('DATABASE_URL'):
    print("SKIP: DATABASE_URL not set (needs Postgres; see docs/ spec section 8)")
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

# ── the locked formula, against the sheet's own worked example ──────────
# 7 Dec 2026, MA1, Maharashtra, Arjuna Tea: 54 units, gross 33,626,
# CPU 424 (GST-inclusive) -> CPU+GST 22,896 -> spend 19,403.
RATES = {
    'net_revenue_pct': {'value': 0.80},
    'platform_fee_pct': {'value': 0.038},
    'marketing_gst_pct': {'value': 0.18},
    'cogs_per_unit': {'value': 155.0},
    'logistics_per_unit': {'value': 88.0},
}
c = D.compute_cm3(54, 33626, 22896 / 1.18, RATES)
check("net revenue  = gross x 80%", round(c['net_revenue'], 1), 26900.8)
check("platform fee = gross x 3.8%", round(c['platform_fee'], 3), 1277.788)
check("cogs         = units x 155", c['cogs'], 8370.0)
check("logistics    = units x 88", c['logistics'], 4752.0)
check("cpu+gst      = spend x 1.18", round(c['cpu_gst']), 22896, tol=1)
check("cpu is GST-inclusive (cpu+gst / units)", round(c['cpu']), 424, tol=1)
check("total costs  = the four cost lines", round(c['total_costs'], 2), 37295.79, tol=0.02)
check("cm3          = net - total", round(c['cm3'], 2), -10394.99, tol=0.02)
check("nothing missing", c['missing'], [])

# The Bihar row, which the spec uses to show a state override
c2 = D.compute_cm3(11, 7201, 5060 / 1.18, dict(RATES,
                   logistics_per_unit={'value': 111.0}))
check("Bihar at logistics 111 ties to the sheet",
      round(c2['cm3'], 2), -2498.84, tol=0.02)
check("and at 88 it does not", round(c2['cm3'], 2) == round(
      D.compute_cm3(11, 7201, 5060 / 1.18, RATES)['cm3'], 2), False)

# ── a missing rate is never zero ────────────────────────────────────────
gap = D.compute_cm3(54, 33626, 19403, dict(RATES, logistics_per_unit={'value': None}))
check("a missing rate is named", gap['missing'], ['logistics_per_unit'])
check("total costs is withheld, not partial", gap['total_costs'], None)
check("cm3 is withheld too", gap['cm3'], None)
check("the rates that ARE known still compute", gap['cogs'], 8370.0)
# The number that would have been shown had it summed what it had: a far
# better CM3 than reality, which is exactly why this must not happen.
partial = gap['net_revenue'] - (gap['platform_fee'] + gap['cogs'] + gap['cpu_gst'])
check("a partial sum would have flattered CM3", partial > -10394.99, True)

# ── adjustment flows into total costs ───────────────────────────────────
adj = D.compute_cm3(54, 33626, 22896 / 1.18, RATES, adjustment=400)
check("an adjustment raises total costs by its amount",
      round(adj['total_costs'] - c['total_costs'], 2), 400.0)
check("and lowers cm3 by the same",
      round(c['cm3'] - adj['cm3'], 2), 400.0)

# ── resolver precedence ─────────────────────────────────────────────────
D.init_db()
SCRATCH = 'marketing_gst_pct'      # restored at the end
before = D.resolve('2026-12-07')[SCRATCH]['value']

r = D.resolve('2026-12-07', product='Arjuna Tea', state='Bihar')
check("cogs resolves by product + date (level 3)",
      r['cogs_per_unit']['level'], 3)
check("a date-only rate is level 4",
      r['net_revenue_pct']['level'], 4)
check("logistics is deliberately unset",
      r['logistics_per_unit']['value'], None)
check("an unset rate still reports a full shape",
      sorted(r['logistics_per_unit']), sorted(r['net_revenue_pct']))

# COGS exists only per product, so resolving for 'all' must not claim it
# is missing -- that bug made the config screen show "NOT SET" while two
# good rates sat in the table.
check("cogs is not reported missing just because it is per-product",
      'cogs_per_unit' in D.rate_coverage(), False)
live = D.live_rates('2026-12-07')
check("and the live panel shows it per product",
      live['cogs_per_unit']['uniform'], False)
check("Arjuna Tea reads 155",
      live['cogs_per_unit']['by_product']['Arjuna Tea']['value'], 155.0)
check("Milk Tea reads 90",
      live['cogs_per_unit']['by_product']['Milk Tea']['value'], 90.0)

# ── superseding must not move the past ──────────────────────────────────
old = D.resolve('2026-09-15')['net_revenue_pct']['value']
res = D.supersede_rate('net_revenue_pct', 0.75, '2026-12-20',
                       note='test', created_by='test', confirmed_by='test')
check("superseding closed the open rate", res['closed'], 1)
check("the new rate applies from its own date",
      D.resolve('2026-12-20')['net_revenue_pct']['value'], 0.75)
check("a day before it is untouched",
      D.resolve('2026-09-15')['net_revenue_pct']['value'], old)
check("and so is today", D.resolve('2026-12-11')['net_revenue_pct']['value'], 0.80)

D.delete_rate(res['rate_id'])
check("deleting it reopens what it closed",
      D.resolve('2026-12-20')['net_revenue_pct']['value'], 0.80)
# A typo in a metric name must fail loudly. The sheet's Setup tab held
# 163/83 that nothing read, while every formula used 155 and 88/111 --
# a rate nobody reads is worse than no rate.
refused = False
try:
    D.supersede_rate('made_up_rate', 1, '2026-01-01')
except ValueError:
    refused = True
check("an unknown metric is refused", refused, True)

# ── bounded windows (spec section 6's worked example) ───────────────────
# "Bihar logistics is 111 from the 5th to the 10th" cannot be expressed
# without an end date, and a bounded rate has to overlay the standing one
# for exactly its window and then stop.
base = D.supersede_rate('logistics_per_unit', 111, '2026-12-01',
                        created_by='test', confirmed_by='test')
win = D.supersede_rate('logistics_per_unit', 130, '2026-12-05',
                       effective_to='2026-12-06', state='Bihar',
                       created_by='test', confirmed_by='test')
check("a bounded rate closes nothing", win['closed'], 0)
check("the day before the window keeps the standing rate",
      D.resolve('2026-12-04', state='Bihar')['logistics_per_unit']['value'], 111.0)
check("inside the window the overlay wins",
      D.resolve('2026-12-05', state='Bihar')['logistics_per_unit']['value'], 130.0)
check("on its last day too",
      D.resolve('2026-12-06', state='Bihar')['logistics_per_unit']['value'], 130.0)
check("and the standing rate resumes after it",
      D.resolve('2026-12-07', state='Bihar')['logistics_per_unit']['value'], 111.0)
check("another state is unaffected throughout",
      D.resolve('2026-12-05', state='Maharashtra')['logistics_per_unit']['value'], 111.0)

backwards = False
try:
    D.supersede_rate('logistics_per_unit', 5, '2026-12-10',
                     effective_to='2026-12-01', confirmed_by='test')
except ValueError:
    backwards = True
check("an end date before the start is refused", backwards, True)

clash = False
try:
    D.supersede_rate('logistics_per_unit', 9, '2026-12-06',
                     effective_to='2026-12-08', state='Bihar',
                     confirmed_by='test')
except ValueError:
    clash = True
check("two bounded windows over one day are refused", clash, True)

D.delete_rate(win['rate_id'])
D.delete_rate(base['rate_id'])
check("logistics is unset again afterwards",
      D.resolve('2026-12-05', state='Bihar')['logistics_per_unit']['value'], None)

# ── a frozen row is never recalculated ──────────────────────────────────
# Imported history reports what the sheet reported. Running it through
# today's rate config showed "rate not set" against every pre-December
# row, because December's rates have no business applying to September.
det = D.resolve_detail('2026-11-08', state='Bihar')
if det['rows']:
    r0 = det['rows'][0]
    check("a frozen row reports the sheet figure", r0['computed_cm3'],
          r0['sheet_cm3'])
    check("so it reconciles by construction", r0['diff'], 0.0)
    check("and claims no missing rate", r0['missing'], [])
else:
    check("November history is imported", bool(det['rows']), True)

live = D.resolve_detail('2026-12-07', state='Bihar')
if live['rows']:
    check("a live row still withholds CM3 without logistics",
          live['rows'][0]['computed_cm3'], None)
    check("and names what is missing",
          live['rows'][0]['missing'], ['logistics_per_unit'])


# -- every rate must name who confirmed it --------------------------------
# A rate is a claim about money. The one thing the old spreadsheet could
# never answer was who decided 163 or 83, which is how those sat in its
# Setup tab for months while every formula used 155 and 88.
for kw, label in (({}, 'a blank name'),
                  ({'confirmed_by': ''}, 'an empty string'),
                  ({'confirmed_by': '   '}, 'whitespace only')):
    refused = False
    try:
        D.supersede_rate('logistics_per_unit', 99, '2026-12-01', **kw)
    except ValueError as e:
        refused = 'confirmed_by' in str(e)
    check(f"{label} is refused", refused, True)

ok = D.supersede_rate('logistics_per_unit', 99, '2026-12-01',
                      confirmed_by='Sairaj')
check("a named confirmer is accepted", bool(ok['rate_id']), True)
check("and the name is stored",
      D.resolve('2026-12-07')['logistics_per_unit']['confirmed_by'], 'Sairaj')
check("so it is not provisional",
      D.resolve('2026-12-07')['logistics_per_unit']['provisional'], False)
D.delete_rate(ok['rate_id'])

# The import and seed paths read rates OFF the workbook, so truthfully
# nobody confirmed them; they must still be storable, and must stay
# flagged provisional until somebody attributes them.
seed = D.supersede_rate('logistics_per_unit', 99, '2026-12-01',
                        allow_unconfirmed=True, created_by='seed')
check("the seed path may store an unconfirmed rate", bool(seed['rate_id']), True)
check("and it reads back as provisional",
      D.resolve('2026-12-07')['logistics_per_unit']['provisional'], True)
D.delete_rate(seed['rate_id'])
check("logistics is unset again", D.rate_coverage(), ['logistics_per_unit'])

HTML = open('cm3_config_page.py', encoding='utf-8').read()
check("the add row marks the field required", 'id="aBy"' in HTML
      and 'required' in HTML.split('id="aBy"')[1][:160], True)
check("and the save is blocked before the round-trip",
      "if(!f.confirmed_by.trim())" in HTML, True)


print("\n" + ("all checks passed" if not FAILS else f"{FAILS} FAILED"))
sys.exit(1 if FAILS else 0)
