"""The CPT tab must agree with the CPT shown everywhere else.

Standalone: `python test_cpt_tab.py`, non-zero exit on failure.

Real CPT on this tab is the same quantity cm3_engine computes in the AT,
MT, state and account tables -- spend x 1.18 / units. If the two ever
drift apart the dashboard would show one account two different CPTs on
two tabs, which is worse than showing none.
"""

import sys

import app

FAILS = 0


def check(label, got, want):
    global FAILS
    ok = got == want
    if not ok:
        FAILS += 1
    print(f"{'ok  ' if ok else 'FAIL'} {label:<48} {got!r} vs {want!r}")


def fake_day(per_acc):
    """Build what _account_day() returns, from {short: (spend, purch, units,
    orders)}."""
    return {
        'by_acc': {s: {'short': s, 'spend': v[0], 'purchases': v[1]}
                   for s, v in per_acc.items()},
        'units': {s: v[2] for s, v in per_acc.items()},
        'orders': {s: v[3] for s, v in per_acc.items()},
    }


def run(days):
    real = app._account_day
    it = iter(days)
    app._account_day = lambda d: next(it)
    try:
        return app._run_cpt(['2026-12-07', '2026-12-08'][:len(days)])
    finally:
        app._account_day = real


print('-- 1. panel and real CPT are computed as documented')
d = run([fake_day({'FA1': (1000.0, 20, 50, 40)})])
row = d['rows'][0]
c = row['cells'][0]
check('the account appears', row['account'], 'FA1')
check('spend is rounded rupees', c['spend'], 1000)
check('panel CPT = spend x 1.18 / purchases', c['panel'], round(1000 * 1.18 / 20))
check('real CPT = spend x 1.18 / units', c['real'], round(1000 * 1.18 / 50))
check('purchases carried', c['purch'], 20)
check('units carried', c['units'], 50)

print()
print('-- 2. it matches cm3_engine, which is the point')
import cm3_engine  # noqa: E402  (imported for the comparison only)
spend, units = 1234.56, 37
engine_cpt = round(spend * 1.18 / units)
d = run([fake_day({'FA1': (spend, 11, units, 9)})])
check('same CPT as every other tab', d['rows'][0]['cells'][0]['real'],
      engine_cpt)

print()
print('-- 3. a zero denominator is 0, not a crash')
d = run([fake_day({'FA1': (500.0, 0, 0, 0)})])
c = d['rows'][0]['cells'][0]
check('no purchases -> panel 0', c['panel'], 0)
check('no units -> real 0', c['real'], 0)
check('but the row still shows, because spend is real', c['spend'], 500)

print()
print('-- 4. an account with nothing at all is left out')
d = run([fake_day({'FA1': (0, 0, 0, 0), 'MA1': (100.0, 2, 3, 3)})])
check('only the active account', [r['account'] for r in d['rows']], ['MA1'])

print()
print('-- 5. totals are derived, never averaged')
day = fake_day({'MA1': (1000.0, 10, 100, 90),    # real CPT 12
                'MA2': (9000.0, 10, 10, 10)})    # real CPT 1062
d = run([day])
tot = d['totals'][0]
check('total spend sums', tot['spend'], 10000)
check('total units sum', tot['units'], 110)
check('total purchases sum', tot['purch'], 20)
check('total real CPT = total spend x 1.18 / total units',
      tot['real'], round(10000 * 1.18 / 110))
mean = round((d['rows'][0]['cells'][0]['real']
              + d['rows'][1]['cells'][0]['real']) / 2)
check('and is NOT the mean of the rows', tot['real'] == mean, False)
check('total panel CPT likewise', tot['panel'], round(10000 * 1.18 / 20))

print()
print('-- 6. account order and multi-date shape')
d = run([fake_day({'FA2': (10.0, 1, 1, 1), 'MA1': (10.0, 1, 1, 1)}),
         fake_day({'FA2': (20.0, 2, 2, 2), 'MA1': (20.0, 2, 2, 2)})])
check('MA before FA, as the other tabs order them',
      [r['account'] for r in d['rows']], ['MA1', 'FA2'])
check('one cell per date', [len(r['cells']) for r in d['rows']], [2, 2])
check('two date labels', len(d['dates']), 2)
check('labels are human', d['dates'][0]['label'], '7 Dec')
check('totals: one per date', len(d['totals']), 2)

print()
print('-- 7. both sides use GST-inclusive spend, so the gap is real')
# 10 Meta purchases, 10 Shopify units: identical counts must give an
# identical CPT, or the two columns are not comparable at all.
d = run([fake_day({'FA1': (800.0, 10, 10, 10)})])
c = d['rows'][0]['cells'][0]
check('equal counts give equal CPTs', c['panel'], c['real'])

print()
if FAILS:
    print(f'{FAILS} check(s) failed')
    sys.exit(1)
print('all checks passed')
