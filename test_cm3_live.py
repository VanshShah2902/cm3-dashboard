"""The engine's own numbers must reach cm3_daily, for both products.

Standalone: `python test_cm3_live.py`. Needs a LOCAL DATABASE_URL.

Before this existed, cm3_daily held nothing but the one-off workbook
import: the P&L could show history and never the day you were looking at.
The engine was already computing exactly the right shape for both
products and throwing it away after drawing the AT and MT tabs.

Three things worth guarding, all of which fail quietly:

  1. raw_spend is Meta spend BEFORE GST. compute_cm3 multiplies by 1.18
     itself, so writing a GST-inclusive figure would inflate every cost
     by 18% and nothing would look obviously wrong.
  2. Frozen history must never be rewritten. Jun-Nov is a record of what
     was reported, and opening an old date must not recompute it.
  3. A row with spend but no orders has to be kept. Spend that produced
     nothing is a loss, not an absence, and dropping it would silently
     improve every CM3 it touched.
"""

import datetime
import os
import sys

FAILS = 0


def check(label, got, want):
    global FAILS
    ok = got == want
    if not ok:
        FAILS += 1
    print(f"{'ok  ' if ok else 'FAIL'} {label:<56} {got!r}")


_db = os.getenv('DATABASE_URL', '')
_local = ('localhost', '127.0.0.1', 'host.docker.internal')
if not _db:
    print("SKIP: DATABASE_URL not set")
    sys.exit(0)
if not any(h in _db for h in _local):
    print('REFUSING TO RUN: DATABASE_URL does not look local.')
    print('  This suite writes and deletes rows.')
    sys.exit(2)

import cm3_db as D
import cm3_live as L

D.init_db()
DAY = '2026-12-20'          # beyond the imported range, safe to scribble on


def engine(at_rows, mt_rows):
    """A minimal stand-in for what build_tables returns."""
    return {'at': {'matrix': {'rows': at_rows}},
            'mt': {'matrix': {'rows': mt_rows}}}


def clean():
    with D.get_conn() as c:
        cur = c.cursor()
        cur.execute("DELETE FROM cm3_daily WHERE date = %s", (DAY,))
        cur.close()


def stored(product=None):
    with D.get_conn() as c:
        cur = c.cursor()
        cur.execute("""SELECT product, account, state, orders, units, gross, spend
                       FROM cm3_daily WHERE date = %s
                       AND (%s::text IS NULL OR product = %s)
                       ORDER BY product, account, state""",
                    (DAY, product, product))
        rows = cur.fetchall()
        cur.close()
    return rows


# ── both products land, with the right shape ───────────────────────────
clean()
res = L.write_day(DAY, engine(
    [{'account': 'MA1', 'segment': 'Maharashtra', 'units': 10,
      'orders': 8, 'gross': 6000, 'raw_spend': 2000, 'cpt': 236}],
    [{'account': 'MA1', 'segment': 'Bihar', 'units': 4,
      'orders': 3, 'gross': 1800, 'raw_spend': 500, 'cpt': 147}]),
    log=lambda *a: None)
check("both products written", res['written'], 2)
check("counted per product", res['per_product'],
      {'Arjuna Tea': 1, 'Milk Tea': 1})
rows = stored()
check("two rows stored", len(rows), 2)
check("Arjuna Tea row intact", rows[0][:7],
      ('Arjuna Tea', 'MA1', 'Maharashtra', 8, 10, 6000, 2000))
check("Milk Tea row intact", rows[1][:7],
      ('Milk Tea', 'MA1', 'Bihar', 3, 4, 1800, 500))

# ── spend is stored PRE-GST, so compute_cm3 can add it ─────────────────
# The engine's own cpt is raw_spend * 1.18 / units; if we stored a
# GST-inclusive figure the formula would apply 18% twice.
rates = {'net_revenue_pct': {'value': 0.80},
         'platform_fee_pct': {'value': 0.038},
         'marketing_gst_pct': {'value': 0.18},
         'cogs_per_unit': {'value': 155.0},
         'logistics_per_unit': {'value': 111.0}}
c = D.compute_cm3(10, 6000, 2000, rates)
check("cpu+gst reproduces the engine's own figure", round(c['cpu_gst']), 2360)
check("and so does cpu per unit", round(c['cpu']), 236)

# ── idempotent: the same day written twice is still one row ────────────
L.write_day(DAY, engine(
    [{'account': 'MA1', 'segment': 'Maharashtra', 'units': 12,
      'orders': 9, 'gross': 7000, 'raw_spend': 2100}], []),
    log=lambda *a: None)
rows = stored('Arjuna Tea')
check("rewriting a day updates rather than duplicates", len(rows), 1)
check("and the new figures win", rows[0][3:7], (9, 12, 7000, 2100))

# ── spend with no orders is kept ───────────────────────────────────────
clean()
L.write_day(DAY, engine(
    [{'account': 'FA5', 'segment': 'Kerala', 'units': 0,
      'orders': 0, 'gross': 0, 'raw_spend': 900}], []),
    log=lambda *a: None)
rows = stored('Arjuna Tea')
check("a spend-only row survives", len(rows), 1)
check("with its spend intact", float(rows[0][6]), 900.0)
gap = D.compute_cm3(0, 0, 900, rates)
check("and it costs money with nothing to show",
      round(gap['cm3']), -1062)

# ── frozen history is untouchable ──────────────────────────────────────
check("a date before LIVE_FROM is refused",
      L.write_day('2026-11-30', engine(
          [{'account': 'MA1', 'segment': 'Bihar', 'units': 999,
            'orders': 999, 'gross': 9, 'raw_spend': 9}], []),
          log=lambda *a: None).get('skipped'), 'before LIVE_FROM')
check("LIVE_FROM is 1 December", L.LIVE_FROM, datetime.date(2026, 12, 1))

# Even inside the live window, a row marked frozen must not move.
clean()
with D.get_conn() as c:
    cur = c.cursor()
    cur.execute("""INSERT INTO cm3_daily
                   (date, product, account, state, orders, units, gross,
                    spend, source, frozen)
                   VALUES (%s,'Arjuna Tea','MA1','Goa',1,1,100,50,'sheet',TRUE)""",
                (DAY,))
    cur.close()
L.write_day(DAY, engine(
    [{'account': 'MA1', 'segment': 'Goa', 'units': 777,
      'orders': 777, 'gross': 777, 'raw_spend': 777}], []),
    log=lambda *a: None)
rows = [r for r in stored('Arjuna Tea') if r[2] == 'Goa']
check("a frozen row is not overwritten", rows[0][3:7], (1, 1, 100, 50))

# ── malformed input must not raise ─────────────────────────────────────
clean()
for bad, label in (({}, 'an empty payload'),
                   ({'at': {}}, 'a payload with no matrix'),
                   ({'at': {'matrix': {'rows': []}}}, 'an empty row list')):
    r = L.write_day(DAY, bad, log=lambda *a: None)
    check(f"{label} writes nothing and does not raise", r['written'], 0)

clean()
print("\n" + ("all checks passed" if not FAILS else f"{FAILS} FAILED"))
sys.exit(1 if FAILS else 0)
