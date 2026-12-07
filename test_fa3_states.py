"""Guards for FA3's bracket split and the state tables' arithmetic.

Run with:  python test_fa3_states.py

No test framework on purpose -- this has to be runnable on the box, in
Railway's image, or in a shell, without adding a dependency to a service
whose requirements.txt is four lines long.

Why these specific guards exist
-------------------------------
Each one is a bug that actually shipped, not a hypothetical:

* The AT matrix read 664 orders / 711 units while the State Summary
  directly beneath it read 662 / 709. STATE_ORDER omits HYD, AP, TS and
  JH, and the summaries iterated it, so rows in those states were
  filtered out of the table AND out of its total.

* FA3's campaigns ("North Camp" / "South Camp") match no state pattern, so
  classify_campaign_state() defaulted them to NCR and Delhi was credited
  with Maharashtra's and Tamil Nadu's sales.

* FA3's spend is split across states by unit share. If the parts stop
  summing to the whole, money is invented or lost silently -- nothing on
  the page would look wrong.

* The bracket rows are per (bracket, state). If a parent row were ever
  emitted by the engine, every aggregate that sums rows would double-count
  FA3.
"""

import sys

import pandas as pd

from cm3_engine import (
    build_campaign_dict, build_tables, build_delta_tables,
    split_fa3_spend, fa3_state_spend, classify_fa3_bracket, campaign_segment,
)

TS = pd.Timestamp('2026-12-07 14:30:00')
FAILS = []


def check(name, got, exp, tol=0):
    ok = abs(got - exp) <= tol if isinstance(got, (int, float)) else got == exp
    print(f"  {'ok  ' if ok else 'FAIL'} {name:52} {got!r:>12} vs {exp!r}")
    if not ok:
        FAILS.append(name)


def order(acc, state, units, total, br=None, kind='core'):
    return {'acc': acc, 'state': state, 'kind': kind, 'units': units,
            'Total': total, 'ts': TS, 'hour': 14, 'Name': 'o',
            'fa3_bracket': br}


def fixture():
    """FA3 selling in both halves, plus the four states STATE_ORDER omits."""
    today = pd.DataFrame([
        order('FA3', 'MH', 60, 60000, 'FA3_N'),
        order('FA3', 'KA', 30, 30000, 'FA3_N'),
        order('FA3', 'TN', 50, 50000, 'FA3_S'),
        order('FA3', 'MH', 20, 20000, 'FA3_S'),   # same state, both brackets
        order('FA3', 'AP', 8, 8000, 'FA3_S'),
        order('FA3', 'TS', 5, 5000, 'FA3_S'),
        order('FA3', 'HYD', 3, 3000, 'FA3_S'),
        order('Acc 1', 'JH', 4, 4000),
        order('Acc 1', 'NCR', 20, 20000),
    ])
    spend = [
        {'account': 'FA3', 'campaign_id': 'c1',
         'campaign_name': 'North Camp AT', 'spend': 10000.0},
        {'account': 'FA3', 'campaign_id': 'c2',
         'campaign_name': 'South Camp AT', 'spend': 8000.0},
        {'account': 'FA3', 'campaign_id': 'c4',
         'campaign_name': 'FA3 generic', 'spend': 500.0},
        {'account': 'Jaadu Diet', 'campaign_id': 'c3',
         'campaign_name': 'AT Hindi Delhi', 'spend': 7000.0},
    ]
    return today, spend


def test_bracket_classification():
    print("\nbracket classification")
    check("'North Camp' -> FA3_N", classify_fa3_bracket('North Camp'), 'FA3_N')
    check("'South Camp 2' -> FA3_S", classify_fa3_bracket('South Camp 2'), 'FA3_S')
    check("unmarked is not guessed into North",
          classify_fa3_bracket('FA3 generic'), 'FA3_U')
    check("FA3 campaign gets a bracket, not a state",
          campaign_segment('FA3', 'North Camp'), 'FA3_N')
    check("another account still gets a state",
          campaign_segment('Acc 1', 'AT Hindi Delhi'), 'NCR')


def test_spend_is_conserved():
    print("\nspend split conserves the total")
    orders = pd.DataFrame([
        order('FA3', 'MH', 60, 0, 'FA3_N'),
        order('FA3', 'KA', 30, 0, 'FA3_N'),
        order('FA3', 'TN', 50, 0, 'FA3_S'),
    ])
    spend = {('FA3', 'FA3_N', 'core'): 10000.0,
             ('FA3', 'FA3_S', 'core'): 8000.0,
             ('FA3', 'FA3_U', 'core'): 500.0,
             ('Acc 1', 'NCR', 'core'): 7000.0}
    out = split_fa3_spend(spend, orders)
    check("flattened total == input", round(sum(out.values()), 4),
          round(sum(spend.values()), 4), tol=1e-6)
    check("FA3 is no longer filed under NCR",
          ('FA3', 'NCR', 'core') in out, False)
    check("a bracket with no orders keeps its spend",
          out.get(('FA3', 'FA3_U', 'core')), 500.0)

    per_state, unspread = fa3_state_spend(spend, orders)
    bracketed = sum(sum(d.values()) for d in per_state.values()) + sum(unspread.values())
    check("per-bracket view sums to the same total", round(bracketed, 4),
          round(sum(v for (a, s, k), v in spend.items() if a == 'FA3'), 4),
          tol=1e-6)


def test_matrix_and_state_summary_agree():
    """The regression that shipped: two tables, two different totals."""
    print("\nmatrix total == state summary total")
    today, spend = fixture()
    t = build_tables(today, today.copy(), spend,
                     build_campaign_dict(spend), '2026-12-07', '2026-12-06')
    m, ss = t['table1'], t['table3']
    check("orders", ss['totals']['orders'], m['totals']['o'])
    check("units", ss['totals']['units'], m['totals']['u'])
    # Each row is rounded independently, so the sums may differ by a rupee
    # per row. A real leak is a whole state's worth, not single digits.
    check("spend within rounding", ss['totals']['raw_spend'],
          round(m['totals']['s']), tol=len(ss['rows']))

    # AP / TS / HYD are reported as APTS and JH as BR -- one row per
    # region, whether the state came from a campaign name or a pincode.
    # They must be counted, but NOT on rows of their own: three lines for
    # one region is what this replaced.
    present = {r['state'] for r in ss['rows']}
    for code in ('APTS', 'BR'):
        check(f"{code} present in State Summary", code in present, True)
    for code in ('AP', 'TS', 'HYD', 'JH'):
        check(f"{code} folded away, not its own row", code in present, False)

    apts = next(r for r in ss['rows'] if r['state'] == 'APTS')
    check("APTS carries the AP+TS+HYD units", apts['units'], 16)
    br = next(r for r in ss['rows'] if r['state'] == 'BR')
    check("BR carries the Jharkhand units", br['units'], 4)

    growth = {r['state'] for r in t['table7']['rows']}
    for label in ('APTS', 'Bihar'):
        check(f"{label} present in State Growth", label in growth, True)
    for label in ('Andhra Pradesh', 'Telangana', 'Hyderabad', 'Jharkhand'):
        check(f"{label} not a separate State Growth row",
              label in growth, False)


def test_no_double_counting():
    print("\nno parent row, so nothing is counted twice")
    today, spend = fixture()
    t = build_tables(today, today.copy(), spend,
                     build_campaign_dict(spend), '2026-12-07', '2026-12-06')
    m, ss, acs = t['table1'], t['table3'], t['table4']

    fa3 = next(r for r in acs['rows'] if r['account'] == 'FA3')
    check("FA3 keeps its whole spend", fa3['raw_spend'], 18500, tol=2)
    check("FA3 keeps its whole units", fa3['units'], 176)

    seen = {}
    for r in ss['rows']:
        seen[r['state']] = seen.get(r['state'], 0) + 1
    check("no state listed twice in State Summary",
          max(seen.values()), 1)

    # Maharashtra sells under both brackets: two detail rows, one summary row.
    mh_rows = [r for r in m['rows'] if r['segment'] == 'Maharashtra']
    mh_flat = next(r for r in ss['rows'] if r['state'] == 'MH')
    check("Maharashtra appears once per bracket", len(mh_rows), 2)
    check("nested MH units == flat MH units",
          sum(r['units'] for r in mh_rows), mh_flat['units'])
    check("nested MH spend == flat MH spend",
          sum(r['raw_spend'] for r in mh_rows), mh_flat['raw_spend'], tol=2)

    for r in m['rows']:
        if r['account'] == 'FA3':
            check_name = "every FA3 row carries a bracket"
            if not r.get('bracket'):
                check(check_name, False, True)
                break
    else:
        check("every FA3 row carries a bracket", True, True)
    check("no other account carries a bracket",
          any(r.get('bracket') for r in m['rows'] if r['account'] != 'FA3'),
          False)


def test_hourly_path():
    print("\nhourly slots carry the same guarantees")
    today, spend = fixture()
    camps = build_campaign_dict(spend)
    slots = build_delta_tables(today, [dict(r, hour=14) for r in spend],
                               camps, '2026-12-07')
    check("one slot built", len(slots), 1)
    rows = slots[0]['table1']['rows']
    fa3 = [r for r in rows if r['account'] == 'FA3']
    check("hourly FA3 rows exist", bool(fa3), True)
    check("hourly FA3 rows all carry a bracket",
          all(r.get('bracket') for r in fa3), True)
    check("hourly slot spend == input", sum(r['raw_spend'] for r in rows),
          25500, tol=len(rows))


def main():
    for fn in (test_bracket_classification, test_spend_is_conserved,
               test_matrix_and_state_summary_agree, test_no_double_counting,
               test_hourly_path):
        fn()
    print()
    if FAILS:
        print(f"FAILED ({len(FAILS)}):")
        for f in FAILS:
            print(f"  - {f}")
        return 1
    print("all checks passed")
    return 0


if __name__ == '__main__':
    sys.exit(main())
