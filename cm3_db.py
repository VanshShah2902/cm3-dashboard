"""
CM3 Profit Tracker storage: the four tables, and the rate resolver.

See docs/CM3_PROFIT_TRACKER_SPEC.html. Two things in here carry the weight
of that document and are worth reading before changing anything.

RATES ARE SUPERSEDED, NEVER EDITED
Setting a new value closes the previous rate's date range and opens a new
one, so changing a rate today cannot move last month's CM3. That is what
makes "what rate were we using on 14 November?" answerable at all. The
sheet this replaces had every rate hardcoded into each individual cell
(=88*C4, =111*C6, =C4*155), which is precisely why nobody could answer it:
the 88-vs-111 split across December follows neither date, state nor
account -- 294 rows at 111 and 65 at 88, typed by hand.

A MISSING RATE IS NOT ZERO
resolve() returns None for a rate that has no row covering the date, and
compute_cm3() then refuses to produce Total Costs or CM3 at all rather
than summing what it does have. A partial sum would read as a far better
CM3 than reality -- leaving logistics out of December would improve it by
about a lakh a week -- so an absent rate has to surface as "not set" and
never as a number.
"""

import os
from contextlib import contextmanager
from datetime import date, datetime, timedelta

import threading

import psycopg2
import psycopg2.extras
import psycopg2.pool

DATABASE_URL = os.getenv('DATABASE_URL', '')

# The five rates. Nothing outside this list can be stored, so a typo in a
# metric name fails loudly instead of creating a rate nothing reads --
# which is how the sheet's Setup tab ended up holding 163/83 while every
# formula used 155 and 88/111.
METRICS = (
    'net_revenue_pct',
    'platform_fee_pct',
    'marketing_gst_pct',
    'cogs_per_unit',
    'logistics_per_unit',
)

# Rates that multiply gross revenue, as opposed to unit counts. Kept
# explicit because mixing them up is silent: both are plain numbers.
PCT_METRICS = ('net_revenue_pct', 'platform_fee_pct', 'marketing_gst_pct')

ALL = 'all'          # the wildcard stored in product/state


def available():
    """Whether a database is configured. The dashboard must work without."""
    return bool(DATABASE_URL)


# Connections are pooled. Opening a fresh one per call meant an SSL
# handshake to Cloud SQL every time -- about 1.8s each -- and a single
# /api/cm3/config makes several, which is most of why it took 25 seconds.
# campaign-dashboard already runs with DB_POOL_MAX=3, so this matches the
# pattern already in the project.
DB_POOL_MAX = int(os.getenv('DB_POOL_MAX', '3'))
_pool = {'p': None}
_pool_lock = threading.Lock()


def _get_pool():
    if _pool['p'] is None:
        with _pool_lock:
            if _pool['p'] is None:
                _pool['p'] = psycopg2.pool.ThreadedConnectionPool(
                    1, DB_POOL_MAX, DATABASE_URL)
    return _pool['p']


@contextmanager
def get_conn():
    pool = _get_pool()
    conn = pool.getconn()
    try:
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            # The connection itself is broken; drop it rather than return
            # a poisoned one to the pool for the next caller to trip over.
            pool.putconn(conn, close=True)
            conn = None
        raise
    finally:
        if conn is not None:
            pool.putconn(conn)


# ═══════════════════════════════════════════════════════════
# Schema -- the four tables from spec section 8
# ═══════════════════════════════════════════════════════════

_schema_ready = {'done': False}


def init_db(force=False):
    """Create the four tables. Idempotent, and only does the work once.

    This used to run its full DDL -- four CREATE TABLE and three CREATE
    INDEX -- on EVERY request that touched the config or the P&L, because
    the routes called it defensively. Against Cloud SQL that was most of a
    25-second response. The statements are all IF NOT EXISTS, so after the
    first success there is nothing to do and the flag short-circuits it.
    """
    if _schema_ready['done'] and not force:
        return
    _init_db_now()
    _schema_ready['done'] = True


def _init_db_now():
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            -- One row per date x product x account x state. A date COLUMN,
            -- not a table per day: "5th to 10th" is then one query instead
            -- of six joins, and adding a column later is one change rather
            -- than four hundred. About 45 rows a day.
            CREATE TABLE IF NOT EXISTS cm3_daily (
                id           BIGSERIAL PRIMARY KEY,
                date         DATE NOT NULL,
                product      TEXT NOT NULL DEFAULT 'Arjuna Tea',
                account      TEXT NOT NULL DEFAULT '',
                state        TEXT NOT NULL DEFAULT '',
                orders       INTEGER DEFAULT 0,
                units        NUMERIC(14,2) DEFAULT 0,
                gross        NUMERIC(16,2) DEFAULT 0,
                spend        NUMERIC(16,2) DEFAULT 0,
                -- Where the row's inputs came from: 'sheet' (imported
                -- from the workbook) or 'live' (Shopify + Meta).
                source       TEXT NOT NULL DEFAULT 'live',
                -- frozen rows serve sheet_cm3 as-is and ignore the rate
                -- config; live rows are calculated and respond to it.
                -- Jun-Nov is frozen, December onwards is calculated --
                -- so December will NOT tie to the sheet, and the
                -- differences are the sheet's own errors.
                frozen       BOOLEAN NOT NULL DEFAULT FALSE,
                -- What the sheet itself reported, kept only for 'sheet'
                -- rows so the import can be reconciled line by line.
                sheet_cm3    NUMERIC(16,2),
                updated_at   TIMESTAMPTZ DEFAULT NOW(),
                -- No `source` in the key: one row per slice, whichever
                -- way its inputs arrived. Keying on source too would let
                -- an import and a live write become two rows for the same
                -- day and double every total.
                UNIQUE (date, product, account, state)
            );
            -- Verbatim copy of a frozen row's own derived columns. A
            -- 'sheet' row is never recalculated -- its numbers ARE the
            -- answer -- so the thirteen columns it reported are kept as
            -- they were rather than rebuilt from rates that, in the
            -- sheet, were hand-typed per cell and often disagreed.
            ALTER TABLE cm3_daily
                ADD COLUMN IF NOT EXISTS sheet_detail JSONB;

            CREATE INDEX IF NOT EXISTS idx_cm3_daily_date
                ON cm3_daily (date);
            CREATE INDEX IF NOT EXISTS idx_cm3_daily_lookup
                ON cm3_daily (date, product, state);

            -- The config. effective_to NULL means open-ended.
            CREATE TABLE IF NOT EXISTS cm3_rates (
                id             BIGSERIAL PRIMARY KEY,
                metric         TEXT NOT NULL,
                value          NUMERIC(16,6) NOT NULL,
                product        TEXT NOT NULL DEFAULT 'all',
                state          TEXT NOT NULL DEFAULT 'all',
                effective_from DATE NOT NULL,
                effective_to   DATE,
                note           TEXT DEFAULT '',
                -- Blank means provisional. The UI flags it, so a rate
                -- nobody has confirmed cannot quietly look official.
                confirmed_by   TEXT DEFAULT '',
                created_at     TIMESTAMPTZ DEFAULT NOW(),
                created_by     TEXT DEFAULT '',
                superseded_by  BIGINT
            );
            CREATE INDEX IF NOT EXISTS idx_cm3_rates_lookup
                ON cm3_rates (metric, effective_from, effective_to);

            -- Manual corrections to the three base inputs. The original
            -- value is kept, so an override is always reversible.
            CREATE TABLE IF NOT EXISTS cm3_overrides (
                id          BIGSERIAL PRIMARY KEY,
                date        DATE NOT NULL,
                product     TEXT NOT NULL,
                account     TEXT NOT NULL,
                state       TEXT NOT NULL,
                field       TEXT NOT NULL,
                old_value   NUMERIC(16,2),
                new_value   NUMERIC(16,2) NOT NULL,
                reason      TEXT NOT NULL,
                created_at  TIMESTAMPTZ DEFAULT NOW(),
                created_by  TEXT DEFAULT '',
                UNIQUE (date, product, account, state, field)
            );

            -- One-off cost lines. reason is NOT NULL on purpose: the spec
            -- asks that nothing is ever a mystery number.
            CREATE TABLE IF NOT EXISTS cm3_adjustments (
                id          BIGSERIAL PRIMARY KEY,
                date        DATE NOT NULL,
                product     TEXT NOT NULL,
                account     TEXT NOT NULL,
                state       TEXT NOT NULL,
                amount      NUMERIC(16,2) NOT NULL,
                reason      TEXT NOT NULL,
                created_at  TIMESTAMPTZ DEFAULT NOW(),
                created_by  TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_cm3_adj_date
                ON cm3_adjustments (date);
        """)
        cur.close()


# ═══════════════════════════════════════════════════════════
# Rates
# ═══════════════════════════════════════════════════════════

def list_rates():
    """Every rate row, newest effective_from first within each metric."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            SELECT * FROM cm3_rates
            ORDER BY metric, effective_from DESC, id DESC
        """)
        out = [dict(r) for r in cur.fetchall()]
        cur.close()
    return out


def _as_date(d):
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    return datetime.strptime(str(d)[:10], '%Y-%m-%d').date()


def resolve(day, product=ALL, state=ALL, metrics=METRICS):
    """Resolve each metric for one day/product/state.

    Precedence, most specific first, exactly as spec section 6 fixes it:
        1  state + product + date
        2  state + date
        3  product + date
        4  date only
        5  global default
    Returns {metric: {'value': float, 'level': int, 'rate_id': int, ...}}
    and {'value': None} where nothing covers the day -- never 0.
    """
    day = _as_date(day)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            SELECT * FROM cm3_rates
            WHERE metric = ANY(%s)
              AND effective_from <= %s
              AND (effective_to IS NULL OR effective_to >= %s)
        """, (list(metrics), day, day))
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()

    def level(r):
        p = r['product'] != ALL
        s = r['state'] != ALL
        if s and p:
            return 1
        if s:
            return 2
        if p:
            return 3
        return 4

    out = {}
    for m in metrics:
        cands = [r for r in rows if r['metric'] == m
                 and r['product'] in (ALL, product)
                 and r['state'] in (ALL, state)]
        if not cands:
            # Same keys as a hit, so every caller can read the shape
            # without guarding each field. A missing rate differs only in
            # carrying value=None -- never 0.
            out[m] = {'value': None, 'level': None, 'rate_id': None,
                      'scope': None, 'effective_from': None,
                      'effective_to': None, 'confirmed_by': '',
                      'provisional': True, 'note': ''}
            continue
        # Most specific wins. Within one scope a BOUNDED rate beats an
        # open one, because a bounded rate is an overlay for its window --
        # "Bihar logistics is 111 from the 5th to the 10th" has to win
        # over the standing rate for exactly those six days, then stop.
        # A later effective_from breaks any remaining tie.
        best = min(cands, key=lambda r: (
            level(r),
            0 if r['effective_to'] else 1,
            -r['effective_from'].toordinal(),
        ))
        out[m] = {
            'value': float(best['value']),
            'level': level(best),
            'rate_id': best['id'],
            'scope': f"{best['product']} / {best['state']}",
            'effective_from': best['effective_from'].isoformat(),
            'effective_to': best['effective_to'].isoformat() if best['effective_to'] else None,
            'confirmed_by': best['confirmed_by'] or '',
            'provisional': not (best['confirmed_by'] or '').strip(),
            'note': best['note'] or '',
        }
    return out


def supersede_rate(metric, value, effective_from, product=ALL, state=ALL,
                   note='', confirmed_by='', created_by='',
                   effective_to=None, allow_unconfirmed=False):
    """Open a new rate and close whatever it replaces at the same scope.

    This is the only way to change a rate. There is deliberately no update
    path: an edit in place would silently move CM3 for every day the old
    rate covered, which is the behaviour the spec rules out in section 6.

    Only a rate of the SAME scope is closed. A global rate is left alone
    when a state-specific one opens, because the state rate simply outranks
    it from that date -- closing the global would strip every other state.
    """
    if metric not in METRICS:
        raise ValueError(f"unknown metric: {metric}")
    # Every rate has to carry the name of whoever stands behind it. A rate
    # is a claim about money -- Rs 155 a unit, 3.8% of gross -- and the
    # one thing the old spreadsheet could never answer was who decided it
    # and when. Blank attribution is how 163/83 sat in the Setup tab for
    # months while every formula used 155 and 88.
    #
    # allow_unconfirmed is for the import and seed paths only: those rates
    # are READ OFF the workbook, so truthfully nobody confirmed them, and
    # they stay flagged provisional until somebody does.
    if not allow_unconfirmed and not (confirmed_by or '').strip():
        raise ValueError(
            "confirmed_by is required: name who confirmed this rate")
    eff = _as_date(effective_from)
    # A bounded window, for a rate that applies only for a stretch --
    # "Bihar logistics is 111 from the 5th to the 10th" is the worked
    # example in spec section 6, and without an end date it cannot be
    # expressed at all.
    end = _as_date(effective_to) if effective_to else None
    if end and end < eff:
        raise ValueError("effective_to is before effective_from")

    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO cm3_rates (metric, value, product, state,
                                   effective_from, effective_to, note,
                                   confirmed_by, created_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
        """, (metric, value, product, state, eff, end, note, confirmed_by,
              created_by))
        new_id = cur.fetchone()[0]

        # A BOUNDED rate does not close anything: it is an overlay for its
        # own window, and the rate it sits inside must resume when the
        # window ends. Only an open-ended rate supersedes.
        # A rate of the same scope starting on the SAME day is a
        # correction, not a supersede: it covered exactly the window this
        # one now covers, so there is no earlier period to preserve. It is
        # replaced outright. Refusing instead -- which is what this did --
        # made the commonest edit of all impossible: "COGS for Arjuna Tea
        # is 110 from 1 December" was rejected because 155 already started
        # on 1 December.
        replaced = _replace_same_start(cur, metric, product, state,
                                       new_id, eff, end)
        closed = 0
        if end is None:
            closed = _close_prior(cur, metric, product, state, new_id, eff)
            _reject_overlap(cur, metric, product, state, new_id, eff)
        else:
            _reject_bounded_clash(cur, metric, product, state, new_id,
                                  eff, end)
        cur.close()
    return {'rate_id': new_id, 'closed': closed, 'replaced': replaced}


def _replace_same_start(cur, metric, product, state, new_id, eff, end):
    """Drop a rate of identical scope, start date AND boundedness.

    Only an exact positional match is removed. A bounded window starting
    the same day as an open rate is an overlay, not a replacement, so the
    two must coexist.
    """
    cur.execute("""
        DELETE FROM cm3_rates
         WHERE metric = %s AND product = %s AND state = %s
           AND id <> %s AND effective_from = %s
           AND ((effective_to IS NULL AND %s::date IS NULL)
                OR effective_to = %s::date)
    """, (metric, product, state, new_id, eff, end, end))
    return cur.rowcount


def _close_prior(cur, metric, product, state, new_id, eff):
    """Close the open rate of identical scope the day before the new one
    starts. A rate that already ended keeps its range."""
    cur.execute("""
        UPDATE cm3_rates
           SET effective_to = %s, superseded_by = %s
         WHERE metric = %s AND product = %s AND state = %s
           AND id <> %s
           AND effective_from < %s
           AND (effective_to IS NULL OR effective_to >= %s)
    """, (eff - timedelta(days=1), new_id, metric, product, state,
          new_id, eff, eff))
    return cur.rowcount


def _reject_overlap(cur, metric, product, state, new_id, eff):
    """An open rate opening BEFORE an existing one of the same scope would
    overlap it. Refuse rather than let two rates cover one day, which would
    make the resolver's answer depend on row order."""
    cur.execute("""
        SELECT COUNT(*) FROM cm3_rates
         WHERE metric = %s AND product = %s AND state = %s
           AND id <> %s AND effective_from >= %s
           AND (effective_to IS NULL OR effective_to >= %s)
    """, (metric, product, state, new_id, eff, eff))
    if cur.fetchone()[0]:
        raise ValueError(
            "a later rate already covers this scope; supersede from a "
            "date after it, or correct that rate instead")


def _reject_bounded_clash(cur, metric, product, state, new_id, eff, end):
    """A bounded rate may sit inside an open one, but not across another
    bounded one of the same scope -- two bounded rates over one day have no
    defined winner."""
    cur.execute("""
        SELECT COUNT(*) FROM cm3_rates
         WHERE metric = %s AND product = %s AND state = %s
           AND id <> %s AND effective_to IS NOT NULL
           AND effective_from <= %s AND effective_to >= %s
    """, (metric, product, state, new_id, end, eff))
    if cur.fetchone()[0]:
        raise ValueError(
            "another bounded rate of this scope already covers part of "
            "that window")


def delete_rate(rate_id):
    """Remove a rate outright. For a genuine typo, not for a change.

    Reopens whatever this rate closed, so deleting a mistaken supersede
    restores the previous range instead of leaving a hole with no rate.
    """
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            UPDATE cm3_rates SET effective_to = NULL, superseded_by = NULL
             WHERE superseded_by = %s
        """, (rate_id,))
        reopened = cur.rowcount
        cur.execute("DELETE FROM cm3_rates WHERE id = %s", (rate_id,))
        gone = cur.rowcount
        cur.close()
    return {'deleted': gone, 'reopened': reopened}


# ═══════════════════════════════════════════════════════════
# The CM3 calculation (spec section 4, locked)
# ═══════════════════════════════════════════════════════════

def compute_cm3(units, gross, spend, rates, adjustment=0.0):
    """Apply the locked formula to one row's inputs.

    Returns the seven derived values, or marks them unavailable. `missing`
    names every rate that had no value; when it is non-empty, total_costs
    and cm3 are None rather than a partial sum. That is the whole point:
    omitting logistics from December would flatter CM3 by roughly a lakh a
    week, and a number that wrong is worse than no number.
    """
    need = {}
    missing = []
    for m in METRICS:
        v = (rates.get(m) or {}).get('value')
        if v is None:
            missing.append(m)
        need[m] = v

    units = float(units or 0)
    gross = float(gross or 0)
    spend = float(spend or 0)

    out = {'units': units, 'gross': gross, 'spend': spend,
           'missing': missing, 'adjustment': float(adjustment or 0)}

    gst = need['marketing_gst_pct']
    # CPU is GST-inclusive, which is why CPU+GST is cpu x units with no
    # further multiplication -- confirmed against the sheet's own =D4*C4.
    out['cpu_gst'] = spend * (1 + gst) if gst is not None else None
    out['cpu'] = (out['cpu_gst'] / units) if (out['cpu_gst'] is not None and units) else None

    out['net_revenue'] = gross * need['net_revenue_pct'] if need['net_revenue_pct'] is not None else None
    out['platform_fee'] = gross * need['platform_fee_pct'] if need['platform_fee_pct'] is not None else None
    out['cogs'] = units * need['cogs_per_unit'] if need['cogs_per_unit'] is not None else None
    out['logistics'] = units * need['logistics_per_unit'] if need['logistics_per_unit'] is not None else None

    parts = [out['platform_fee'], out['cogs'], out['logistics'], out['cpu_gst']]
    if any(p is None for p in parts) or out['net_revenue'] is None:
        out['total_costs'] = None
        out['cm3'] = None
    else:
        out['total_costs'] = sum(parts) + out['adjustment']
        out['cm3'] = out['net_revenue'] - out['total_costs']
    return out


def daily_rows(date_from, date_to, product=None):
    """Live + frozen rows in a range, with their overrides and adjustments."""
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            SELECT d.*,
                   COALESCE(a.total, 0) AS adjustment
              FROM cm3_daily d
              LEFT JOIN (
                   SELECT date, product, account, state, SUM(amount) AS total
                     FROM cm3_adjustments GROUP BY 1,2,3,4
              ) a ON a.date = d.date AND a.product = d.product
                 AND a.account = d.account AND a.state = d.state
             WHERE d.date BETWEEN %s AND %s
               AND (%s IS NULL OR d.product = %s)
             ORDER BY d.date, d.account, d.state
        """, (_as_date(date_from), _as_date(date_to), product, product))
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
    return rows


def _cache_resolver(rows, extra=None):
    """Resolve rates once per (date, product, state) instead of per row.

    Without this a week of 359 rows is 359 round trips for identical
    answers. `extra` overlays a proposed rate so an impact preview can be
    costed without writing anything.
    """
    cache = {}

    def get(day, product, state):
        key = (day, product, state)
        if key not in cache:
            r = resolve(day, product=product, state=state)
            if extra:
                for m, v in extra.items():
                    r = dict(r)
                    r[m] = dict(r.get(m) or {}, value=v)
            cache[key] = r
        return cache[key]
    return get


def range_cm3(date_from, date_to, product=None, extra_rates=None):
    """CM3 for a range. Frozen rows report what the sheet said; live rows
    are calculated. The two are counted separately so a frozen floor is
    never silently added to a calculated figure."""
    rows = daily_rows(date_from, date_to, product)
    get = _cache_resolver(rows, extra=extra_rates)
    out = []
    for r in rows:
        if r['frozen']:
            det = r['sheet_detail'] or {}
            out.append({**{k: r[k] for k in
                           ('date', 'product', 'account', 'state')},
                        'units': float(r['units']), 'gross': float(r['gross']),
                        'frozen': True, 'missing': [],
                        'cm3': float(r['sheet_cm3']) if r['sheet_cm3'] is not None else None,
                        **{k: det.get(k) for k in
                           ('cpu', 'net_revenue', 'platform_fee', 'cogs',
                            'logistics', 'cpu_gst', 'total_costs')},
                        'sheet_cm3': float(r['sheet_cm3']) if r['sheet_cm3'] is not None else None})
            continue
        rates = get(r['date'], r['product'], r['state'])
        c = compute_cm3(r['units'], r['gross'], r['spend'], rates,
                        adjustment=r['adjustment'])
        out.append({**{k: r[k] for k in
                       ('date', 'product', 'account', 'state')},
                    'frozen': False,
                    'sheet_cm3': float(r['sheet_cm3']) if r['sheet_cm3'] is not None else None,
                    **c})
    return out


def impact_of(metric, value, effective_from, product=ALL, state=ALL,
              effective_to=None):
    """What a proposed rate change would do, before saving it.

    Only live rows can move; frozen history is excluded by definition.
    Returns None for either total when the rate set is still incomplete,
    so the preview says "cannot be calculated" rather than inventing a
    baseline of zero.
    """
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT MIN(date), MAX(date), COUNT(*), COALESCE(SUM(units),0)
              FROM cm3_daily
             WHERE NOT frozen AND date >= %s
               AND (%s::date IS NULL OR date <= %s::date)
               AND (%s = 'all' OR product = %s)
               AND (%s = 'all' OR state = %s)
        """, (_as_date(effective_from),
              _as_date(effective_to) if effective_to else None,
              _as_date(effective_to) if effective_to else None,
              product, product, state, state))
        lo, hi, n, units = cur.fetchone()
        cur.close()
    if not n:
        return {'rows': 0, 'days': 0, 'units': 0, 'before': None,
                'after': None, 'delta': None, 'from': None, 'to': None}

    def total(extra):
        rows = range_cm3(lo, hi, product=None if product == ALL else product,
                         extra_rates=extra)
        live = [r for r in rows if not r['frozen']]
        if any(r['cm3'] is None for r in live):
            return None
        return sum(r['cm3'] for r in live)

    before = total(None)
    after = total({metric: float(value)})
    return {
        'rows': n, 'days': (hi - lo).days + 1, 'units': float(units),
        'from': lo.isoformat(), 'to': hi.isoformat(),
        'before': before, 'after': after,
        'delta': None if (before is None or after is None) else after - before,
    }


def resolve_detail(day, product='Arjuna Tea', state=ALL, account=None):
    """The resolver panel: which rates apply, and does the result tie out.

    The reconciliation line is the point. Every phase of this project is
    verified by taking a day that exists in both places and checking it
    row by row, so the screen that shows the rates should also show
    whether they reproduce the sheet -- otherwise that check stays a
    manual exercise nobody repeats.
    """
    day = _as_date(day)
    rates = resolve(day, product=product, state=state)

    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            SELECT * FROM cm3_daily
             WHERE date = %s AND product = %s
               AND (%s = 'all' OR state = %s)
               AND (%s IS NULL OR account = %s)
             ORDER BY account, state
        """, (day, product, state, state, account, account))
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()

    out = []
    for r in rows:
        sheet = float(r['sheet_cm3']) if r['sheet_cm3'] is not None else None
        if r['frozen']:
            # A frozen row is not recalculated -- the sheet's figure IS the
            # answer for it, which is the whole meaning of frozen. Running
            # it through the rate config instead reported "rate not set"
            # for every pre-December row, because December's rates have no
            # business applying to September.
            out.append({
                'account': r['account'], 'state': r['state'],
                'frozen': True,
                'units': float(r['units']), 'gross': float(r['gross']),
                'computed_cm3': sheet, 'sheet_cm3': sheet, 'diff': 0.0,
                'missing': [],
            })
            continue
        c = compute_cm3(r['units'], r['gross'], r['spend'], rates)
        diff = None
        if sheet is not None and c['cm3'] is not None:
            diff = c['cm3'] - sheet
        out.append({
            'account': r['account'], 'state': r['state'],
            'frozen': False,
            'units': float(r['units']), 'gross': float(r['gross']),
            'computed_cm3': c['cm3'], 'sheet_cm3': sheet, 'diff': diff,
            'missing': c['missing'],
        })
    return {'date': day.isoformat(), 'product': product, 'state': state,
            'rates': rates, 'rows': out}


PRODUCTS = ('Arjuna Tea', 'Milk Tea')


def live_rates(day=None, products=PRODUCTS):
    """What applies today, resolved per product.

    Resolving once with product='all' is wrong for the summary panel: a
    rate scoped to a product correctly does NOT match a query for 'all',
    so COGS -- which only ever exists per product -- came back "not set"
    while two perfectly good rates were sitting in the table. Each product
    is resolved on its own and the panel shows the ones that differ.
    """
    day = day or date.today()
    per = {p: resolve(day, product=p) for p in products}
    out = {'_per_product': per}      # reusable by rate_coverage

    for m in METRICS:
        vals = {p: per[p][m] for p in products}
        distinct = {(v['value'], v['scope']) for v in vals.values()}
        out[m] = {
            'by_product': vals,
            # One entry when every product agrees, so the panel shows a
            # single figure rather than repeating it per product.
            'uniform': len(distinct) == 1,
            'value': next(iter(vals.values()))['value'] if len(distinct) == 1 else None,
        }
        if len(distinct) == 1:
            out[m].update({k: next(iter(vals.values()))[k]
                           for k in ('scope', 'effective_from', 'provisional',
                                     'level', 'confirmed_by')})
    return out


def rate_coverage(day=None, products=PRODUCTS, per=None):
    """Metrics with no rate for ANY product today. Drives the warning.

    A metric set for one product but not another is not "missing" -- it is
    reported per product instead, so the warning stays about genuine gaps.

    `per` lets a caller that has already resolved every product hand the
    result in. Without it this did one query per metric PER PRODUCT -- ten
    round trips to say which of five rates were absent, which live_rates
    had just answered. Against Cloud SQL that was 24 seconds.
    """
    day = day or date.today()
    if per is None:
        per = {p: resolve(day, product=p) for p in products}
    return [m for m in METRICS
            if all(per[p][m]['value'] is None for p in products)]
