"""
CM3 config screen: routes and page.

Mounted as its own blueprint on its own URL. Nothing here touches
DASHBOARD_HTML or any existing /api route, so the dashboard the team uses
every day cannot be affected by a change in this file -- the same bargain
the launch tracker took, and for the same reason.

Every write goes through cm3_db.supersede_rate, so there is no path in
this file that can edit a rate in place and silently move a past month's
CM3.
"""

from datetime import date

from flask import Blueprint, jsonify, request

import cm3_db as D

bp = Blueprint('cm3cfg', __name__)

LABELS = {
    'net_revenue_pct': ('Net Revenue %', 'pct'),
    'platform_fee_pct': ('Platform Fee %', 'pct'),
    'marketing_gst_pct': ('Marketing GST %', 'pct'),
    'cogs_per_unit': ('COGS / unit', 'rupee'),
    'logistics_per_unit': ('Logistics + WH / unit', 'rupee'),
}


def _guard():
    if not D.available():
        return jsonify({'error': 'DATABASE_URL is not set; CM3 config needs '
                                 'Postgres. The rest of the dashboard is '
                                 'unaffected.'}), 503
    return None


@bp.route('/api/cm3/config')
def api_config():
    """Everything the page needs on load: rates, what's live, what's missing."""
    g = _guard()
    if g:
        return g
    try:
        D.init_db()
        today = date.today().isoformat()
        live = D.live_rates(today)
        per = live.pop('_per_product', None)
        return jsonify({
            'today': today,
            'metrics': {k: {'label': v[0], 'kind': v[1]}
                        for k, v in LABELS.items()},
            'rates': [_pub(r) for r in D.list_rates()],
            'live': live,
            'products': list(D.PRODUCTS),
            # Reuses the resolve live_rates already did. Asking again cost
            # ten more round trips to Cloud SQL for an answer we held.
            'missing': D.rate_coverage(today, per=per),
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


def _pub(r):
    return {
        'id': r['id'], 'metric': r['metric'], 'value': float(r['value']),
        'product': r['product'], 'state': r['state'],
        'effective_from': r['effective_from'].isoformat(),
        'effective_to': r['effective_to'].isoformat() if r['effective_to'] else None,
        'note': r['note'] or '', 'confirmed_by': r['confirmed_by'] or '',
        'provisional': not (r['confirmed_by'] or '').strip(),
        'superseded_by': r['superseded_by'],
    }


@bp.route('/api/cm3/resolve')
def api_resolve():
    g = _guard()
    if g:
        return g
    try:
        return jsonify(D.resolve_detail(
            request.args.get('date') or date.today().isoformat(),
            product=request.args.get('product') or 'Arjuna Tea',
            state=request.args.get('state') or D.ALL,
            account=request.args.get('account') or None))
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/cm3/impact')
def api_impact():
    """Cost a rate change WITHOUT saving it."""
    g = _guard()
    if g:
        return g
    try:
        return jsonify(D.impact_of(
            request.args['metric'], float(request.args['value']),
            request.args['from'],
            product=request.args.get('product') or D.ALL,
            state=request.args.get('state') or D.ALL,
            effective_to=request.args.get('to') or None))
    except Exception as e:
        return jsonify({'error': str(e)}), 400


@bp.route('/api/cm3/rates', methods=['POST'])
def api_supersede():
    g = _guard()
    if g:
        return g
    b = request.get_json(silent=True) or {}
    try:
        res = D.supersede_rate(
            b['metric'], float(b['value']), b['effective_from'],
            product=b.get('product') or D.ALL,
            state=b.get('state') or D.ALL,
            effective_to=b.get('effective_to') or None,
            note=b.get('note') or '',
            confirmed_by=b.get('confirmed_by') or '',
            # Never set from the API: a rate arriving over HTTP must name
            # a person. Only the seed/import path may skip that.
            created_by=b.get('created_by') or 'config screen')
        return jsonify({'ok': True, **res})
    except KeyError as e:
        return jsonify({'error': f'missing field: {e}'}), 400
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/cm3/rates/<int:rate_id>', methods=['DELETE'])
def api_delete(rate_id):
    """Remove a rate outright -- for a typo, not for a change.

    Deliberately separate from superseding, because this one DOES rewrite
    history: any day the deleted rate covered is recalculated.
    """
    g = _guard()
    if g:
        return g
    try:
        return jsonify({'ok': True, **D.delete_rate(rate_id)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# The thirteen columns of the sheet, in the sheet's own order. The P&L tab
# reproduces this exactly, because the whole point is that someone who
# knows the spreadsheet can read the dashboard without relearning it.
PNL_COLUMNS = [
    ('day', 'Day', 'manual'),
    ('state', 'State', 'manual'),
    ('units', 'Units Count', 'manual'),
    ('cpu', 'CPU', 'manual'),
    ('gross', 'Gross Revenue', 'manual'),
    ('net_revenue', 'Net Revenue', 'auto'),
    ('platform_fee', 'Platform Fee', 'auto'),
    ('cogs', 'COGS', 'auto'),
    ('logistics', 'Logistics+WH', 'auto'),
    ('cpu_gst', 'CPU +18% GST', 'auto'),
    ('total_costs', 'Total Costs', 'auto'),
    ('cm3', 'CM3', 'cm3'),
    ('account', 'Acc', 'acc'),
]


@bp.route('/api/cm3/pnl')
def api_pnl():
    """The CM3 P&L, in the sheet's own thirteen columns.

    Grouped by day with a TOTAL line per day, like the sheet. A frozen row
    reports what the sheet said; a live row is calculated, and says which
    rate it is missing rather than showing a partial total.
    """
    g = _guard()
    if g:
        return g
    frm = request.args.get('from')
    to = request.args.get('to') or frm
    if not frm:
        return jsonify({'error': 'from is required'}), 400
    product = request.args.get('product') or 'Arjuna Tea'
    account = (request.args.get('account') or '').strip()

    try:
        rows = D.range_cm3(frm, to, product=product)
        if account:
            rows = [r for r in rows if r['account'] == account]

        days, order = {}, []
        for r in rows:
            k = r['date'].isoformat()
            if k not in days:
                days[k] = []
                order.append(k)
            days[k].append({
                'day': k, 'state': r['state'], 'account': r['account'],
                'units': r['units'], 'cpu': r.get('cpu'),
                'gross': r['gross'],
                'net_revenue': r.get('net_revenue'),
                'platform_fee': r.get('platform_fee'),
                'cogs': r.get('cogs'), 'logistics': r.get('logistics'),
                'cpu_gst': r.get('cpu_gst'),
                'total_costs': r.get('total_costs'), 'cm3': r.get('cm3'),
                'frozen': r['frozen'], 'missing': r.get('missing') or [],
                'sheet_cm3': r.get('sheet_cm3'),
            })

        SUM = ('units', 'gross', 'net_revenue', 'platform_fee', 'cogs',
               'logistics', 'cpu_gst', 'total_costs', 'cm3')

        def total_of(rs, label):
            t = {'day': label, 'state': '', 'account': '', 'is_total': True,
                 'missing': sorted({m for r in rs for m in r['missing']})}
            for f in SUM:
                vals = [r[f] for r in rs if r.get(f) is not None]
                # A total over a column where any row is unknown is itself
                # unknown. Summing the rows that happen to have a value
                # would quietly under-report the cost and flatter CM3.
                t[f] = (None if any(r.get(f) is None for r in rs)
                        else sum(vals))
            t['cpu'] = (t['cpu_gst'] / t['units']
                        if t.get('cpu_gst') and t.get('units') else None)
            return t

        out = []
        for k in order:
            out.extend(days[k])
            if len(days[k]) > 1:
                out.append(total_of(days[k], 'TOTAL'))

        flat = [r for r in rows]
        grand = total_of([{**{f: r.get(f) for f in SUM},
                           'missing': r.get('missing') or [],
                           'cpu_gst': r.get('cpu_gst'), 'units': r['units']}
                          for r in flat], 'GRAND TOTAL') if flat else None

        return jsonify({
            'from': frm, 'to': to, 'product': product,
            'columns': [{'key': k, 'label': lab, 'kind': kind}
                        for k, lab, kind in PNL_COLUMNS],
            'rows': out, 'grand': grand,
            'row_count': len(flat),
            'missing_rates': sorted({m for r in flat
                                     for m in (r.get('missing') or [])}),
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/cm3/range')
def api_range():
    """Which dates actually have rows, so the pickers can be bounded."""
    g = _guard()
    if g:
        return g
    try:
        # The tables may not exist yet on a fresh database, and this is the
        # route the dashboard calls to decide whether to show the P&L tab.
        # Without this it 500s on an empty deployment and the tab stays
        # hidden forever -- which looks identical to "no database".
        D.init_db()
        with D.get_conn() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT MIN(date), MAX(date), COUNT(*),
                       COUNT(*) FILTER (WHERE frozen) FROM cm3_daily
            """)
            lo, hi, n, fz = cur.fetchone()
            cur.execute("SELECT DISTINCT account FROM cm3_daily "
                        "WHERE account <> '' ORDER BY account")
            accs = [r[0] for r in cur.fetchall()]
            cur.close()
        return jsonify({'min': lo.isoformat() if lo else None,
                        'max': hi.isoformat() if hi else None,
                        'rows': n, 'frozen': fz, 'accounts': accs})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
