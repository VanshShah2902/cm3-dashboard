"""
One-time import of the CM3 Profit Tracker workbook into cm3_daily.

The sheet is a source, never a dependency. Reading it live would need a
different parser for every month -- and two for October -- and would
re-import its known errors on every refresh. After this runs, the workbook
is read-only history.

Imported rows are marked source='sheet' and are FROZEN: their own thirteen
columns are kept verbatim in sheet_detail and are never recalculated. That
is deliberate. Every rate in the workbook is hardcoded into each
individual cell (=88*C4, =111*C6, =C4*155), and the logistics figure
follows neither date, state nor account -- 294 December rows at 111 and 65
at 88. There is no rule to re-derive, so the reported number is the record
of what was reported, and the import report names what looks wrong rather
than quietly fixing it.
"""

import datetime
import re
import json
import sys

import openpyxl

# The December layout. Earlier months differ -- July/August have no
# account column, June is order-level only in 'Ads Only', and October
# changes shape halfway down -- so each needs its own mapping and is
# handled separately rather than forced through this one.
DEC_COLS = {
    'day': 0, 'state': 1, 'units': 2, 'cpu': 3, 'gross': 4,
    'net_revenue': 5, 'platform_fee': 6, 'cogs': 7, 'logistics': 8,
    'cpu_gst': 9, 'total_costs': 10, 'cm3': 11, 'account': 12,
}

EXPECT = {'net_pct': 0.80, 'platform_pct': 0.038, 'cogs_unit': 155.0}

# September moved State and Acc to the END of the row; August, July and the
# 28aug-3sep tab did the same but have no Acc column at all; 'Ads Only'
# (June) is order-level with no State, no Acc and Orders where every other
# tab has Units. Four shapes, so four mappings -- forcing them through one
# is how the sheet's own structure drift became unreadable.
SEP_COLS = {
    'day': 0, 'units': 1, 'cpu': 2, 'gross': 3, 'net_revenue': 4,
    'platform_fee': 5, 'cogs': 6, 'logistics': 7, 'cpu_gst': 8,
    'total_costs': 9, 'cm3': 10, 'state': 11, 'account': 12,
}
AUG_COLS = dict(SEP_COLS)          # same, but Acc is absent
AUG_COLS.pop('account')

ADS_COLS = {
    'day': 0, 'units': 1, 'cpu': 2, 'gross': 3, 'platform_fee': 4,
    'cogs': 5, 'logistics': 6, 'cpu_gst': 7, 'total_costs': 8, 'cm3': 9,
    'state': 10,
}

# October changes its own layout partway down the month: from 20 October
# backwards, column B is empty and the state sits in column N instead,
# while Acc stays in M. Detected per row rather than by a row number, so
# a tab that switches back does not need another special case.
OCT_COLS = dict(DEC_COLS, state_alt=13)

# Order matters: a tab only contributes days no EARLIER tab has already
# claimed. The workbook overlaps itself -- '28aug to 3sep' repeats four
# August days and three September ones and has no day of its own, and
# July reaches back to 25 June where 'Ads Only' also has rows. Importing
# both copies silently doubled those days: 3 September Maharashtra came
# out at 466 units instead of 233. The month tabs are listed first and
# win; the slice tabs fill gaps only.
TABS = [
    ('Dec',           DEC_COLS, 'Arjuna Tea'),
    ('Nov',           DEC_COLS, 'Arjuna Tea'),
    ('Oct',           OCT_COLS, 'Arjuna Tea'),
    ('Sep',           SEP_COLS, 'Arjuna Tea'),
    ('Aug',           AUG_COLS, 'Arjuna Tea'),
    ('July',          AUG_COLS, 'Arjuna Tea'),
    ('Ads Only',      ADS_COLS, 'Arjuna Tea'),
    ('28aug to 3sep', AUG_COLS, 'Arjuna Tea'),
]

# The sheet's labels drift between months -- October writes MH and NCR
# where December writes Maharashtra and Delhi NCR, July writes BR. These
# map onto the labels the dashboard already emits, so a month-on-month
# comparison stops being a manual exercise.
STATE_ALIASES = {
    'MH': 'Maharashtra', 'MAHARASHTRA': 'Maharashtra',
    'NCR': 'Delhi NCR', 'DELHI NCR': 'Delhi NCR', 'DELHI': 'Delhi NCR',
    'UP': 'Uttar Pradesh', 'UTTAR PRADESH': 'Uttar Pradesh',
    'WB': 'West Bengal', 'WEST BENGAL': 'West Bengal',
    'KA': 'Karnataka', 'KN': 'Karnataka', 'KARNATAKA': 'Karnataka',
    'BLR': 'Karnataka', 'BANGALORE': 'Karnataka',
    'TN': 'Tamil Nadu', 'TAMIL NADU': 'Tamil Nadu', 'CHENNAI': 'Tamil Nadu',
    'KL': 'Kerala', 'KERALA': 'Kerala',
    'BR': 'Bihar', 'BIHAR': 'Bihar',
    'RJ': 'Rajasthan', 'RM': 'Rajasthan', 'RAJASTHAN': 'Rajasthan',
    'APTS': 'APTS', 'AP': 'APTS', 'TS': 'APTS', 'TELANGANA': 'APTS',
    'HYD': 'APTS', 'HYDERABAD': 'APTS', 'ANDHRA PRADESH': 'APTS',
}

# "MA 1" and "Acc 1" are the same account as "MA1".
ACCOUNT_ALIASES = {
    'ACC 1': 'MA1', 'ACC 2': 'MA2', 'ACC 3': 'MA3', 'ACC 4': 'MA4',
    'ACC 5': 'MA5', 'ACC1': 'MA1', 'ACC2': 'MA2', 'ACC3': 'MA3',
    'ACC4': 'MA4', 'ACC5': 'MA5',
    'MA 1': 'MA1', 'MA 2': 'MA2', 'MA 3': 'MA3', 'MA 4': 'MA4',
    'MA 5': 'MA5',
    'FLANK RS NPD': 'FA2',
}


def norm_state(v):
    t = str(v or '').strip()
    if not t:
        return ''
    return STATE_ALIASES.get(t.upper(), t)


_ACC_RX = re.compile(r'^(?:FLANK\s+)?(MA|FA|ACC)\s*0*(\d+)$', re.I)


def norm_account(v):
    """'MA 1', 'Acc 1', 'FA 2', 'Flank MA 4' are all one account each.

    The sheet spells these at least four ways across the months, and the
    dashboard emits only the compact form, so a month-on-month comparison
    needs them reconciled or the same account appears twice.
    """
    t = str(v or '').strip()
    if not t:
        return ''
    hit = ACCOUNT_ALIASES.get(t.upper())
    if hit:
        return hit
    m = _ACC_RX.match(t)
    if m:
        kind = m.group(1).upper()
        return ('MA' if kind == 'ACC' else kind) + m.group(2)
    return t


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


# Jun-Nov is frozen history; December onwards is calculated from source
# and deliberately will not tie to the sheet. Mohit's call on 2026-12-11:
# the differences are the sheet's own errors, and he would rather see the
# correct figure than a faithful copy of a wrong one.
FROZEN_BEFORE = datetime.date(2026, 12, 1)


def read_month(path, tab, cols=DEC_COLS, product='Arjuna Tea', wb=None):
    """Parse one month tab into row dicts. Skips TOTAL and header rows.

    `cols` differs per tab because the sheet's own layout drifts -- see
    the four mappings above. A column the tab does not have is simply
    absent from the mapping and comes back None, which is how July and
    August (no Acc column) import with state but no account attribution.
    """
    wb = wb or openpyxl.load_workbook(path, data_only=True)
    ws = wb[tab]
    need = max(cols.values())
    out = []
    for i, r in enumerate(ws.iter_rows(min_row=1, max_row=ws.max_row,
                                       values_only=True), 1):
        if len(r) <= need:
            continue
        day = r[cols['day']]
        if not isinstance(day, datetime.datetime):
            continue                      # headers, TOTAL rows, blanks
        units = _num(r[cols['units']])
        if not units:
            continue                      # a zero-unit row carries no CM3
        raw_state = r[cols['state']] if 'state' in cols else ''
        if not str(raw_state or '').strip() and 'state_alt' in cols                 and len(r) > cols['state_alt']:
            raw_state = r[cols['state_alt']]
        rec = {'row': i, 'tab': tab, 'date': day.date(),
               'frozen': day.date() < FROZEN_BEFORE,
               'product': product,
               'raw_state': str(raw_state or ''),
               'raw_account': str(r[cols['account']] or '') if 'account' in cols else '',
               'state': norm_state(raw_state),
               'account': norm_account(r[cols['account']]) if 'account' in cols else '',
               'units': float(units)}
        for k in ('cpu', 'gross', 'net_revenue', 'platform_fee', 'cogs',
                  'logistics', 'cpu_gst', 'total_costs', 'cm3'):
            rec[k] = _num(r[cols[k]]) if k in cols else None
        # spend is not a column: the sheet stores CPU (GST-inclusive) and
        # derives CPU+GST as cpu x units, so spend comes back out of it.
        rec['spend'] = (rec['cpu_gst'] / 1.18) if rec['cpu_gst'] else 0.0
        out.append(rec)
    return out

# How each derived column relates to its inputs. Platform fee has TWO
# possible bases and the workbook uses both: June and July charge a flat
# 25 per unit (100% of their rows), September onwards takes 3.8% of gross,
# and August is the switchover, split 62/38. Which basis a tab used is
# detected rather than assumed.
_BASES = {
    'platform_fee': (('gross', 'of gross'), ('units', 'per unit')),
    'net_revenue': (('gross', 'of gross'),),
    'cogs': (('units', 'per unit'),),
    'logistics': (('units', 'per unit'),),
}


def _mode(values):
    """Most common value, and the share of rows holding it."""
    if not values:
        return None, 0.0
    counts = {}
    for v in values:
        counts[v] = counts.get(v, 0) + 1
    best = max(counts.items(), key=lambda kv: kv[1])
    return best[0], best[1] / len(values)


def _basis_for(rows, field):
    """Pick the basis this tab actually used, and its modal rate.

    Self-calibrating on purpose. Auditing every month against December's
    rates flagged 2,631 rows -- the whole of July and August -- because
    those months genuinely used different rates, not because anything was
    wrong. Comparing a row against its OWN tab's dominant pattern flags
    what actually stands out.
    """
    best = (None, None, 0.0)
    for denom, label in _BASES[field]:
        vals = [round(x[field] / x[denom], 4) for x in rows
                if x.get(field) is not None and x.get(denom)]
        v, share = _mode(vals)
        if v is not None and share > best[2]:
            best = (v, (denom, label), share)
    return best


# Fewest rows in a day before its own pattern is trusted. Below this there
# is no majority to deviate from and flagging would be guesswork -- July
# often has only two or three rows in a day.
MIN_DAY_ROWS = 5


def audit(rows):
    """Name rows that contradict the other rows of THEIR OWN DAY.

    The granularity is the point. Auditing against December's rates
    flagged 2,631 rows, because July and August genuinely used different
    ones. Auditing against each tab's dominant rate still flagged 166,
    because August changed rate partway through itself -- 1-12 August
    charges 25 per unit at 90% net revenue, and the rest of the month
    3.8% of gross at 86%.

    A day is the unit where a rate really is constant, so comparing a row
    with its own day's majority asks the only question worth asking of
    frozen history: not "does this match what we use now", which it need
    not, but "does this row contradict the rows beside it". That is
    exactly what the 4,249 platform fee pasted into otherwise-normal days
    looks like.

    Rate CHANGES are reported separately, as information rather than as
    errors.
    """
    issues = []
    rows = [x for x in rows if x.get('product') == 'Arjuna Tea']
    if not rows:
        return issues

    by_day = {}
    for x in rows:
        by_day.setdefault(x['date'], []).append(x)

    for field in ('platform_fee', 'net_revenue', 'cogs'):
        seen_regimes = {}
        for day in sorted(by_day):
            drows = by_day[day]
            if len(drows) < MIN_DAY_ROWS:
                continue
            modal, basis, share = _basis_for(drows, field)
            if modal is None or share < 0.5:
                continue
            denom, label = basis
            seen_regimes.setdefault((modal, label), []).append(day)
            for x in drows:
                got, base = x.get(field), x.get(denom)
                if got is None or not base:
                    continue
                implied = got / base
                if abs(implied - modal) > abs(modal) * 0.01:
                    issues.append({
                        'row': x['row'], 'tab': x.get('tab', ''),
                        'date': day.isoformat(),
                        'account': x['account'], 'state': x['state'],
                        'metric': field, 'basis': label,
                        'implied': round(implied, 4), 'expected': modal,
                        'reported': got,
                        'should_be': round(base * modal, 2),
                    })

        # More than one regime in a tab is a rate change, not a fault.
        if len(seen_regimes) > 1:
            for (modal, label), days in sorted(
                    seen_regimes.items(), key=lambda kv: min(kv[1])):
                issues.append({
                    'row': 0, 'tab': rows[0].get('tab', ''),
                    'date': min(days).isoformat(), 'account': '',
                    'state': '', 'metric': field, 'basis': label,
                    'implied': None, 'expected': modal,
                    'reported': None, 'should_be': None,
                    'note': (f"{modal} {label} on {len(days)} day(s), "
                             f"{min(days)} to {max(days)}"),
                })
    return issues

def collapse_duplicates(rows):
    """Merge rows sharing (date, product, account, state), and classify why.

    Two quite different things land here and must not be reported alike:

    ALIAS merges are expected and correct. October writes MH where
    December writes Maharashtra, and Andhra, Telangana and Hyderabad are
    reported as one APTS row -- which is what the dashboard already does.
    Normalising the labels is the entire point of the import, so these are
    counted, not flagged.

    DUPLICATE merges are a sheet error: two rows with the IDENTICAL raw
    label for one day, such as MA3 / Maharashtra appearing twice on 6 and
    7 December. From their position -- right after MA3's block and right
    before MA4's -- they look like MA4 rows with the wrong account label.

    Either way the group is SUMMED, because both rows claim the same slice
    and summing is the only merge that keeps the day's units and gross
    intact. Letting the upsert collapse them instead silently dropped 102
    units, which is the one outcome worse than a wrong label.
    """
    groups = {}
    for x in rows:
        k = (x['date'], x['product'], x['account'], x['state'])
        g = groups.setdefault(k, [])
        g.append(x)

    out, merged = [], []
    for k, grp in groups.items():
        base = dict(grp[0])
        if len(grp) > 1:
            for x in grp[1:]:
                for f in ('units', 'gross', 'spend', 'net_revenue',
                          'platform_fee', 'cogs', 'logistics', 'cpu_gst',
                          'total_costs', 'cm3'):
                    if x.get(f) is not None:
                        base[f] = (base.get(f) or 0) + x[f]
            # CPU is a rate, not a total, so it is re-derived not added.
            if base.get('cpu_gst') and base.get('units'):
                base['cpu'] = base['cpu_gst'] / base['units']
            raw_states = {str(x.get('raw_state') or x['state']) for x in grp}
            raw_accs = {str(x.get('raw_account') or x['account']) for x in grp}
            kind = ('duplicate' if len(raw_states) == 1 and len(raw_accs) == 1
                    else 'alias')
            merged.append({
                'kind': kind,
                'date': k[0].isoformat(), 'account': k[2], 'state': k[3],
                'tab': base.get('tab', ''),
                'rows': [x['row'] for x in grp],
                'raw_states': sorted(raw_states),
                'units': base['units'], 'gross': base['gross'],
                'note': ('two rows with the same label for one day; summed '
                         'to keep the day total intact -- check the account '
                         'label') if kind == 'duplicate' else
                        ('sub-regions combined under one label, as the '
                         'dashboard already reports them'),
            })
        out.append(base)
    return out, merged

def write_rows(rows, log=print):
    """Upsert parsed rows as frozen source='sheet' history."""
    import cm3_db as D
    from psycopg2.extras import execute_batch, Json

    payload = []
    for x in rows:
        detail = {k: x.get(k) for k in
                  ('cpu', 'net_revenue', 'platform_fee', 'cogs', 'logistics',
                   'cpu_gst', 'total_costs', 'cm3', '_logistics_rate')}
        payload.append((x['date'], x['product'], x['account'], x['state'],
                        0, x['units'], x['gross'] or 0, x['spend'] or 0,
                        'sheet', x['frozen'], x['cm3'], Json(detail)))

    with D.get_conn() as conn:
        cur = conn.cursor()
        execute_batch(cur, """
            INSERT INTO cm3_daily (date, product, account, state, orders,
                                   units, gross, spend, source, frozen,
                                   sheet_cm3, sheet_detail)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (date, product, account, state) DO UPDATE SET
                units = EXCLUDED.units,
                gross = EXCLUDED.gross,
                spend = EXCLUDED.spend,
                frozen = EXCLUDED.frozen,
                sheet_cm3 = EXCLUDED.sheet_cm3,
                sheet_detail = EXCLUDED.sheet_detail,
                updated_at = NOW()
        """, payload, page_size=200)
        cur.close()
    log(f"  imported {len(payload)} rows")
    return len(payload)


def run(path, tabs=None, log=print):
    """Import every month tab, earliest-listed tab winning each date."""
    wb = openpyxl.load_workbook(path, data_only=True)
    plan = TABS if tabs is None else [t for t in TABS if t[0] in tabs]
    all_issues, per_tab, skipped = [], [], []
    everything, claimed = [], {}

    for tab, cols, product in plan:
        if tab not in wb.sheetnames:
            log(f"  {tab}: not in workbook, skipped")
            continue
        rows = read_month(path, tab, cols=cols, product=product, wb=wb)
        # A date already supplied by an earlier tab is not imported again.
        fresh = [x for x in rows if x['date'] not in claimed]
        dropped = sorted({x['date'] for x in rows if x['date'] in claimed})
        for x in fresh:
            claimed[x['date']] = tab
        all_issues += audit(fresh)
        everything += fresh
        per_tab.append((tab, len(fresh), sum(x['units'] for x in fresh)))
        if dropped:
            skipped.append({'tab': tab, 'days': len(dropped),
                            'first': dropped[0].isoformat(),
                            'last': dropped[-1].isoformat(),
                            'owner': claimed[dropped[0]]})

    rows, merged = collapse_duplicates(everything)
    total = write_rows(rows, log)

    for tab, n, u in per_tab:
        log(f"  {tab:16s} {n:5d} rows  {u:9.0f} units")
    log(f"  {'TOTAL':16s} {total:5d} rows after merging "
        f"({len(everything)} parsed, {len(merged)} merged)")
    return {'rows': total, 'issues': all_issues, 'merged': merged,
            'per_tab': per_tab, 'skipped': skipped}

if __name__ == '__main__':
    import os
    if not os.getenv('DATABASE_URL'):
        sys.exit("set DATABASE_URL first")
    res = run(sys.argv[1], tabs=tuple(sys.argv[2:]) or None)
    for sk in res.get('skipped', []):
        print(f"  NOTE: {sk['tab']} repeats {sk['days']} day(s) "
              f"({sk['first']}..{sk['last']}) already imported from "
              f"{sk['owner']}; not imported twice.")
    dups = [m for m in res['merged'] if m['kind'] == 'duplicate']
    aliases = [m for m in res['merged'] if m['kind'] == 'alias']
    if aliases:
        print('')
        print(f'=== LABEL MERGES (expected): {len(aliases)} ===')
        print('    sub-regions combined under one label, e.g. AP/TS/HYD -> APTS')
    if dups:
        print('')
        print(f'=== TRUE DUPLICATES (check these): {len(dups)} ===')
        for m in dups:
            print(f"  {m['date']} {m['tab']:6s} {m['account']:5s} "
                  f"{m['state']:14s} rows {m['rows']} -> "
                  f"units {m['units']:g} gross {m['gross']:g}")
    print(f"\n=== IMPORT REPORT: {len(res['issues'])} suspect rows ===")
    for i in res['issues']:
        print(f"  r{i['row']:<5d} {i['date']} {i['account']:5s} "
              f"{i['state']:14s} {i['metric']:18s} "
              f"reported {i['reported']:>10.2f} should be {i['should_be']:>10.2f}")


# The rates the workbook settles beyond doubt, with the dates the import
# audit actually found rather than the ones the spec summarised.
#
# Two corrections the data forced. Net revenue switched 90% -> 86% on
# 13 AUGUST, not 1 August: 1-12 August computes at 0.90 across every row.
# And platform fee was a flat 25 PER UNIT until 13 August -- 100% of July
# rows and 38% of August's -- only becoming 3.8% of gross from the 13th.
# The five-rate config has no way to express a per-unit platform fee, so
# no platform rate is claimed before that date rather than a wrong one.
# Every one of those days is frozen, so nothing is calculated from it.
#
# Logistics is deliberately absent. Mohit's call on 2026-12-11: rather
# than seed a provisional figure, leave it unset so Total Costs and CM3
# read "rate not set" for December until Sairaj confirms the real one.
# Leaving it out of the sum instead would have flattered CM3 by roughly
# a lakh a week.
SEED_RATES = [
    ('net_revenue_pct',   0.90, '2026-06-01', 'all',        'RTO assumption, early'),
    ('net_revenue_pct',   0.86, '2026-08-13', 'all',        'switched mid-August, per the sheet'),
    ('net_revenue_pct',   0.80, '2026-09-01', 'all',        '=E4*0.8 in the Dec sheet'),
    ('platform_fee_pct',  0.038, '2026-08-13', 'all',       'before this the sheet charged 25/unit'),
    ('marketing_gst_pct', 0.18, '2026-06-01', 'all',        'GST on ad spend'),
    ('cogs_per_unit',     163,  '2026-06-01', 'Arjuna Tea', 'Setup tab'),
    ('cogs_per_unit',     155,  '2026-12-01', 'Arjuna Tea', '=C4*155 in the Dec sheet'),
    ('cogs_per_unit',     90,   '2026-10-01', 'Milk Tea',   'Copy of SMTetup col E'),
]


def seed_rates(log=print, replace=False):
    """Load the workbook-derived rates into an empty config.

    These are stored UNCONFIRMED on purpose. They were read off the
    workbook's own formulas, so truthfully nobody signed them off, and
    the screen flags them provisional until somebody does. Every other
    way of adding a rate requires a name -- see supersede_rate.

    Idempotent: does nothing when rates already exist, so it is safe to
    call on every boot. `replace=True` wipes first, for a rebuild.
    """
    import cm3_db as D

    D.init_db()
    existing = D.list_rates()
    if existing and not replace:
        log(f"  seed_rates: {len(existing)} rates already present, leaving them")
        return 0
    if replace and existing:
        with D.get_conn() as conn:
            cur = conn.cursor()
            cur.execute("TRUNCATE cm3_rates")
            cur.close()
        log(f"  seed_rates: cleared {len(existing)} existing rates")

    n = 0
    for metric, value, frm, product, note in SEED_RATES:
        D.supersede_rate(metric, value, frm, product=product, note=note,
                         created_by='seed', allow_unconfirmed=True)
        n += 1
    log(f"  seed_rates: {n} rates seeded (all provisional until confirmed)")
    log(f"  seed_rates: logistics_per_unit deliberately NOT seeded -- "
        f"December CM3 stays 'rate not set' until it is confirmed")
    return n
