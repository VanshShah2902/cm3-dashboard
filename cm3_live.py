"""
Write the engine's own numbers into cm3_daily, for both products.

Until now cm3_daily was filled only by the one-off workbook import, and
everything the engine computed on a refresh was drawn once and thrown
away. That is the whole gap: the P&L could show history but never today.

The engine already produces exactly the shape the table needs, per
product, in at.matrix and mt.matrix:

    {account, segment, units, orders, gross, raw_spend, cpt}

and raw_spend is the Meta spend BEFORE GST -- verified against the
engine's own cpt, which is raw_spend * 1.18 / units, on 62 of 62 Arjuna
Tea rows and 14 of 14 Milk Tea rows. compute_cm3() multiplies by 1.18
itself, so the figure drops straight in with no adjustment.

Rows carrying spend but no orders are included deliberately. Spend that
produced nothing is not an absence of data, it is a loss, and dropping it
would quietly improve every CM3 it touched.
"""

import datetime
import os

# Live writing starts here. Before this date cm3_daily holds the frozen
# workbook import, which is a record of what was reported and must not be
# recomputed; from here it holds what Shopify and Meta actually say.
LIVE_FROM = datetime.date(
    *(int(x) for x in os.getenv('CM3_LIVE_FROM', '2026-12-01').split('-')))

# engine key -> the product name stored in cm3_daily
PRODUCTS = {'at': 'Arjuna Tea', 'mt': 'Milk Tea'}


def _as_date(d):
    if isinstance(d, datetime.date):
        return d
    return datetime.datetime.strptime(str(d)[:10], '%Y-%m-%d').date()


def rows_from_engine(data, product_key):
    """Pull one product's account x state rows out of an engine result."""
    block = (data or {}).get(product_key) or {}
    matrix = block.get('matrix') or {}
    return matrix.get('rows') or []


def write_day(date_str, data, log=print):
    """Upsert one day's engine output for both products. Never raises.

    Called straight after the engine runs, so it costs one database round
    trip and no extra Meta or Shopify calls. It must never be able to take
    the dashboard down with it -- a page that renders without having
    written its history is a far better failure than a page that 500s.
    """
    try:
        return _write_day(date_str, data, log)
    except Exception as e:
        log(f"[CM3 live] not written for {date_str} ({e})")
        return {'written': 0, 'error': str(e)}


def _write_day(date_str, data, log=print):
    import cm3_db as D
    from psycopg2.extras import execute_batch

    day = _as_date(date_str)
    if day < LIVE_FROM:
        # Jun-Nov is frozen history. Opening an old date must not rewrite
        # what the sheet reported for it.
        return {'written': 0, 'skipped': 'before LIVE_FROM'}

    payload, per_product = [], {}
    for key, product in PRODUCTS.items():
        rows = rows_from_engine(data, key)
        per_product[product] = len(rows)
        for r in rows:
            account = (r.get('account') or '').strip()
            state = (r.get('segment') or '').strip()
            if not account and not state:
                continue
            payload.append((
                day, product, account, state,
                int(r.get('orders') or 0),
                float(r.get('units') or 0),
                float(r.get('gross') or 0),
                float(r.get('raw_spend') or 0),
            ))

    if not payload:
        return {'written': 0, 'per_product': per_product}

    D.init_db()
    with D.get_conn() as conn:
        cur = conn.cursor()
        # frozen rows are excluded in the WHERE of the DO UPDATE, so an
        # imported day can never be overwritten even if someone sets
        # CM3_LIVE_FROM earlier by mistake. sheet_cm3 is left alone: it is
        # what the workbook claimed, kept for comparison, and the engine
        # has no business editing it.
        execute_batch(cur, """
            INSERT INTO cm3_daily (date, product, account, state,
                                   orders, units, gross, spend,
                                   source, frozen)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'live',FALSE)
            ON CONFLICT (date, product, account, state) DO UPDATE SET
                orders = EXCLUDED.orders,
                units  = EXCLUDED.units,
                gross  = EXCLUDED.gross,
                spend  = EXCLUDED.spend,
                source = 'live',
                updated_at = NOW()
            WHERE NOT cm3_daily.frozen
        """, payload, page_size=200)
        cur.close()

    log(f"[CM3 live] {date_str}: wrote "
        + ", ".join(f"{p} {n}" for p, n in per_product.items()))
    return {'written': len(payload), 'per_product': per_product}


def backfill(date_from, date_to, runner, log=print):
    """Re-run the engine for a range and store each day.

    `runner` is the engine entry point -- passed in rather than imported
    so this module stays free of app.py, which imports it.
    """
    start, end = _as_date(date_from), _as_date(date_to)
    if start < LIVE_FROM:
        start = LIVE_FROM
    out, day = {}, start
    while day <= end:
        ds = day.strftime('%Y-%m-%d')
        try:
            res = write_day(ds, runner(ds), log)
            out[ds] = res.get('written', 0)
            log(f"  {ds}: {out[ds]} rows")
        except Exception as e:
            out[ds] = f"ERROR {e}"
            log(f"  {ds}: ERROR {e}")
        day += datetime.timedelta(days=1)
    return out
