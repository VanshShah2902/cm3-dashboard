"""CM3 Engine — matches Shopify orders to Meta campaigns, produces 6 report tables."""
import re
import os
import bz2
import json
import math
from collections import defaultdict
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from config import (
    ACCOUNTS, SUFFIX_TO_CM3, CM3_TO_SHORT, NAME_TO_CM3, NAME_TO_SHORT,
    STATE_GROUPS, REDIR_STATES, NCR_UP_DISTRICTS,
    STATE_LABELS, STATE_ABBR, STATE_ORDER,
    CAMPAIGN_STATE_PATTERNS,
    CAMPAIGN_MILK_PATTERNS, CAMPAIGN_CORE_PATTERNS,
    FA3_CM3, FA3_BRACKET_PATTERNS, FA3_BRACKET_FALLBACK, FA3_BRACKETS,
    FA3_BRACKET_LABELS,
    canonical_state, STATE_CANONICAL,
)

_MILK_RX = re.compile(CAMPAIGN_MILK_PATTERNS, re.I)
_CORE_RX = re.compile(CAMPAIGN_CORE_PATTERNS, re.I)


def _day_month(dt):
    """'2 Dec' — %-d is glibc-only, so build it without padding directives."""
    return f"{dt.day} {dt.strftime('%b')}"


def _clock(dt):
    """'9:05 PM' — likewise avoids %-I so it works off glibc too."""
    hour = dt.hour % 12 or 12
    return f"{hour}:{dt.strftime('%M %p')}"


def _load_pincode_db():
    """Load pincode geocoding database."""
    pins_path = os.path.join(os.path.dirname(__file__), 'pins.json.bz2')
    rows = [json.loads(l) for l in bz2.open(pins_path, 'rt') if l.strip()]
    pg = pd.DataFrame(rows)
    pg['Latitude'] = pd.to_numeric(pg.Latitude, errors='coerce')
    pg['Longitude'] = pd.to_numeric(pg.Longitude, errors='coerce')
    pg = pg.dropna(subset=['Latitude', 'Longitude'])
    pg = pg[(pg.Latitude.between(6, 37)) & (pg.Longitude.between(67, 98))]
    pg['pin'] = pg.Pincode.astype(int).astype(str).str.zfill(6)
    return pg

_PG = None
def get_pincode_db():
    global _PG
    if _PG is None:
        _PG = _load_pincode_db()
    return _PG


def haversine(lat, lon, arr):
    la1, lo1 = math.radians(lat), math.radians(lon)
    la2, lo2 = np.radians(arr[:, 0]), np.radians(arr[:, 1])
    a = np.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * np.cos(la2) * np.sin((lo2 - lo1) / 2) ** 2
    return 6371 * 2 * np.arcsin(np.sqrt(a))


# A campaign naming Delhi or NCR is a Delhi buy, whatever else the name
# mentions and whatever product it sells. Checked BEFORE
# CAMPAIGN_STATE_PATTERNS because that list is first-match-wins and tests
# UP (\bup\b) before Delhi: every "Delhi-UP", "Delhi (UP)" and
# "Delhi(hr+up)" campaign matched UP and was filed there -- 26 campaigns
# and Rs 3,445 of spend over seven days on 2026-12-12, 22% of everything
# UP appeared to be spending.
#
# The orders from those campaigns were never in UP. own_group() reads the
# shipping pincode and maps the NCR districts of UP -- Ghaziabad, Gautam
# Buddha Nagar, Meerut and the rest -- to NCR for every product. So Delhi
# earned the revenue while UP carried the cost: UP looked expensive, Delhi
# looked cheap, and neither CPT was real. This is the same fault that was
# fixed for Milk Tea on 2026-12-08; it was left in place for Arjuna Tea
# then, and this extends the rule to both.
#
# \bncr\b, not ncr. Unanchored it matches inside ordinary words: "MH State
# Camp 4 ... No Budget Increase" contains "in-CR-ease" and only escaped
# being filed as Delhi because MH is tested earlier in the list. Any
# campaign saying "increase" without an earlier state match would have
# landed in Delhi silently.
_DELHI_RX = re.compile(r'delhi|\bdl\b|\bncr\b')


def classify_campaign_state(name):
    t = name.lower()
    if _DELHI_RX.search(t):
        return 'NCR'
    for pat, st in CAMPAIGN_STATE_PATTERNS:
        if re.search(pat, t):
            return st
    return 'NCR'


def classify_fa3_bracket(name):
    """Return FA3's bracket code ('FA3_N' / 'FA3_S') from the campaign name.

    FA3 is split North/South rather than by state, and its campaigns say so
    in their names ("North Camp", "South Camp"). A name carrying neither
    marker is NOT guessed into a bracket -- it gets FA3_BRACKET_FALLBACK and
    stays visible as its own line, because folding it into North would
    silently move real spend into the wrong half of the country.
    """
    t = name.lower()
    for pat, br in FA3_BRACKET_PATTERNS:
        if re.search(pat, t):
            return br
    return FA3_BRACKET_FALLBACK


def campaign_segment(account_cm3, name):
    """The code a campaign's spend and orders are filed under.

    Every account but FA3 is filed by state. FA3 is filed by bracket, and
    its spend is redistributed to real states later from the pincodes on
    its orders -- see split_fa3_spend().
    """
    if account_cm3 == FA3_CM3:
        return classify_fa3_bracket(name)
    return classify_campaign_state(name)


def classify_campaign_kind(name):
    """Return 'milk' or 'core' from the campaign name.

    An explicit Milk Tea marker wins; an explicit Arjuna Tea marker is only
    consulted to keep ambiguous names on core. Anything unmarked is core,
    because most Arjuna Tea campaigns are not named for the product.
    """
    t = str(name)
    if _MILK_RX.search(t) and not _CORE_RX.search(t):
        return 'milk'
    return 'core'


def fa3_unit_shares(orders_df, fallback_df=None):
    """Units per (bracket, kind, real state) for FA3's orders.

    Returns {(bracket, kind): {state: units}}. fallback_df supplies the
    shares for a slice that has FA3 spend but no FA3 orders of its own --
    an hour that has started spending before its first order lands, say.
    """
    def _tally(d):
        out = defaultdict(lambda: defaultdict(int))
        if d is None or len(d) == 0 or 'fa3_bracket' not in d.columns:
            return out
        f = d[d.fa3_bracket.notna()]
        for (br, kind, st), g in f.groupby(['fa3_bracket', 'kind', 'state']):
            out[(br, kind)][st] += int(g.units.sum())
        return out

    shares = _tally(orders_df)
    if fallback_df is not None:
        for key, dist in _tally(fallback_df).items():
            shares.setdefault(key, dist)
    return shares


def _fa3_allocate(spend, dist):
    """Spread one bracket's spend over {state: units}.

    Returns [(state, amount)] whose amounts sum to `spend` exactly -- the
    largest state absorbs the remainder, so no paisa is created or lost by
    rounding. Ordering is deterministic (units desc, then state) so the
    same inputs always produce the same split.
    """
    total = sum(dist.values())
    if total <= 0:
        return []
    ordered = sorted(dist.items(), key=lambda kv: (-kv[1], kv[0]))
    parts, running = [], 0.0
    for st, units in ordered[1:]:
        amt = spend * units / total
        running += amt
        parts.append((st, amt))
    parts.insert(0, (ordered[0][0], spend - running))
    return parts


def fa3_state_spend(spend_map, orders_df, fallback_df=None):
    """FA3's spend resolved to (bracket, kind, state).

    This is the single source of truth for the split. split_fa3_spend()
    flattens it for the aggregate tables and the matrix reads it directly
    for the North / South brackets, so the expandable rows and State
    Summary can never disagree about a number.

    Returns (per_state, unspread) where
      per_state = {(bracket, kind): {state: spend}}
      unspread  = {(bracket, kind): spend}   -- brackets with no orders
    """
    shares = fa3_unit_shares(orders_df, fallback_df)
    per_state, unspread = {}, {}
    for (acc, seg, kind), spend in spend_map.items():
        if acc != FA3_CM3 or seg not in FA3_BRACKETS:
            continue
        parts = _fa3_allocate(spend, shares.get((seg, kind), {}))
        if not parts:
            unspread[(seg, kind)] = unspread.get((seg, kind), 0.0) + spend
            continue
        d = per_state.setdefault((seg, kind), {})
        for st, amt in parts:
            d[st] = d.get(st, 0.0) + amt
    return per_state, unspread


def split_fa3_spend(spend_map, orders_df, fallback_df=None):
    """Replace FA3's bracket spend with per-state spend.

    spend_map is {(acc, segment, kind): spend}. For FA3 the segment is a
    bracket, and this spreads that bracket's spend across the states its
    orders actually came from, weighted by units -- the agreed rule. Doing
    it here, before any table is built, is what lets state_summary(),
    State Growth and every CPT stay untouched: downstream code only ever
    sees ordinary (FA3, <real state>, kind) entries.

    A bracket with spend but no units keeps its spend on the bracket code,
    so it still appears and still counts toward the totals. Spreading it
    evenly would invent a geography the orders do not support.
    """
    per_state, unspread = fa3_state_spend(spend_map, orders_df, fallback_df)
    out = {}
    for (acc, seg, kind), spend in spend_map.items():
        if acc == FA3_CM3 and seg in FA3_BRACKETS:
            continue
        k = (acc, seg, kind)
        out[k] = out.get(k, 0.0) + spend
    for (seg, kind), d in per_state.items():
        for st, amt in d.items():
            k = (FA3_CM3, st, kind)
            out[k] = out.get(k, 0.0) + amt
    for (seg, kind), amt in unspread.items():
        k = (FA3_CM3, seg, kind)
        out[k] = out.get(k, 0.0) + amt
    return out


def fa3_matrix_rows(od, per_state, unspread, kind, acc_label):
    """FA3's matrix rows: one per (bracket, state), carrying the bracket.

    No parent/bracket-total row is emitted here on purpose. state_summary()
    and account_summary() both sum whatever rows they are given, so a
    parent row holding its children's totals would double-count every FA3
    number. The UI computes the bracket header from these children instead,
    which also keeps the two in step by construction.

    A state can appear under both brackets -- North and South can each sell
    in Maharashtra -- so these rows are keyed by the pair, and the state's
    own row in State Summary is the sum of them.
    """
    rows = []
    tot = {'o': 0, 'u': 0, 'g': 0.0, 's': 0.0}
    has_br = len(od) > 0 and 'fa3_bracket' in od.columns

    for br in FA3_BRACKETS:
        label = FA3_BRACKET_LABELS.get(br, br)
        spends = dict(per_state.get((br, kind), {}))
        if has_br:
            o_br = od[od.fa3_bracket == br]
            for st in o_br.state.dropna().unique():
                spends.setdefault(st, 0.0)
        else:
            o_br = od.iloc[0:0] if len(od) > 0 else od

        # Biggest state first, so the bracket reads top-down by size.
        for st in sorted(spends, key=lambda x: (-spends.get(x, 0.0), str(x))):
            o = o_br[o_br.state == st] if len(o_br) > 0 else o_br
            spend = float(spends.get(st, 0.0))
            n_orders = len(o) if len(o) > 0 else 0
            units = int(o.units.sum()) if len(o) > 0 else 0
            gross = float(o.Total.sum()) if len(o) > 0 else 0.0
            if n_orders == 0 and spend <= 0:
                continue
            rows.append({
                'segment': STATE_LABELS.get(st, st),
                'orders': n_orders, 'units': units,
                'cpt': round(spend * 1.18 / units) if units > 0 else 0,
                'gross': round(gross), 'raw_spend': round(spend),
                'account': acc_label, 'bracket': label,
            })
            tot['o'] += n_orders
            tot['u'] += units
            tot['g'] += gross
            tot['s'] += spend

        # Spend the bracket could not place on the map keeps its own line.
        left = float(unspread.get((br, kind), 0.0))
        if left > 0:
            rows.append({
                'segment': STATE_LABELS.get(br, br),
                'orders': 0, 'units': 0, 'cpt': 0,
                'gross': 0, 'raw_spend': round(left),
                'account': acc_label, 'bracket': label,
            })
            tot['s'] += left

    return rows, tot


def state_candidates(present):
    """STATE_ORDER first, then any other state code actually in the data.

    STATE_ORDER is a display order, not the set of states that can occur.
    It omits HYD, AP, TS and JH, so filtering on it drops those rows
    outright -- their orders, units, gross and spend never reach the State
    Summary and its total silently disagrees with the matrix above it.

    That could always happen (a non-UTM order can be allocated to any state
    in active_states(), which does include all four), but it became common
    once FA3's orders started taking their state from the pincode: a
    campaign-derived state collapsed Andhra, Telangana and Hyderabad into
    the single APTS code, while own_group() distinguishes them.

    So the list is built from the data and merely ordered by STATE_ORDER.
    Anything unexpected still shows up instead of vanishing.
    """
    order = list(STATE_ORDER)
    extra = sorted(st for st in present if st not in order)
    return order + extra


def build_campaign_dict(spend_rows):
    """Build campaign dictionary from spend data.
    Returns list of campaign tuples: (cid, acc, state, kind, spend, 'Active', name)
    """
    campaigns = {}
    for r in spend_rows:
        cid = r['campaign_id']
        acc_name = r['account']
        cm3_acc = NAME_TO_CM3.get(acc_name, acc_name)
        state = campaign_segment(cm3_acc, r['campaign_name'])
        kind = classify_campaign_kind(r['campaign_name'])

        key = (cid, kind)
        if key not in campaigns:
            campaigns[key] = {
                'cid': cid, 'acc': cm3_acc, 'state': state,
                'kind': kind, 'spend': 0.0, 'name': r['campaign_name'],
            }
        campaigns[key]['spend'] += r['spend']

    result = []
    for c in campaigns.values():
        result.append((c['cid'], c['acc'], c['state'], c['kind'], c['spend'], 'Active', c['name']))

    return result


def process_orders(orders_data, campaign_list, date_str):
    """Process Shopify orders and match to campaigns.
    Returns DataFrame of matched orders.
    """
    if not orders_data:
        return pd.DataFrame()

    df = pd.DataFrame(orders_data)
    n_raw = len(df)

    df = df.drop_duplicates('Name').copy()
    df['ts'] = pd.to_datetime(df['Created at'], utc=True).dt.tz_convert('Asia/Kolkata')
    df['date'] = df['ts'].dt.date
    df['hour'] = df['ts'].dt.hour

    target_date = pd.Timestamp(date_str).date()
    df = df[df['date'] == target_date].copy()

    if len(df) == 0:
        return pd.DataFrame()

    # Filter test orders
    def is_test(r):
        t = r['Total']
        sn = str(r['Shipping Name']).lower()
        if r['Source'] == 'shopify_draft_order':
            return True
        if any(k in sn for k in ('test', 'vansh shah', 'mohit patel')):
            return True
        if t in (30, 60, 90, 120, 150, 98, 128, 158, 188, 218):
            return True
        if t <= 300 and t % 30 == 0:
            return True
        if 68 <= t <= 368 and (t - 68) % 30 == 0:
            return True
        if r['Lineitem price'] in (30.0, 98.0):
            return True
        return False

    df = df[~df.apply(is_test, axis=1)].copy()

    # Classify products
    ln = df['Lineitem name'].str.lower()
    df['is_black'] = ln.str.contains('black leaf tea', na=False)
    df['is_core'] = ln.str.contains('arjuna', na=False) & ~ln.str.contains('milk tea|black tea|black leaf tea', na=False)
    df = df[df.is_black | df.is_core].copy()

    if len(df) == 0:
        return pd.DataFrame()

    # Calculate units
    def calc_units(r):
        n = r['Lineitem name'].lower()
        q = r['Lineitem quantity']
        return (3 if 'pack of 3' in n else 2 if 'pack of 2' in n else 1) * q
    df['units'] = df.apply(calc_units, axis=1)
    df['kind'] = np.where(df.is_black, 'milk', 'core')

    # Build CID lookup
    CID = {r[0]: r for r in campaign_list}

    # UTM matching
    rx = re.compile(r'(?:utm_campaign|campaign_id|utm_id)[:=]\s*(\d+)')
    df['cid'] = df['Note Attributes'].apply(lambda s: (rx.search(str(s)).group(1) if rx.search(str(s)) else None))
    df['cid_known'] = df.cid.isin(CID)
    df['acc'] = df.cid.map(lambda c: CID[c][1] if c in CID else None)
    df['state'] = df.cid.map(lambda c: CID[c][2] if c in CID else None)
    df['src'] = np.where(df.cid.isna(), 'non-utm', np.where(df.cid_known, 'utm', 'unknown-cid'))

    # The campaign decides the bucket: an order attributed to a campaign is
    # counted under that campaign's kind whichever product was bought, so a
    # Black Leaf order on an Arjuna Tea campaign reports under Arjuna Tea.
    # Unmatched orders keep the kind implied by the product they contain.
    df['product_kind'] = df['kind']
    if df.cid_known.any():
        df.loc[df.cid_known, 'kind'] = df.loc[df.cid_known, 'cid'].map(
            lambda c: CID[c][3])

    # Pincode-based allocation for non-UTM orders
    pg = get_pincode_db()
    pin_ll = pg.groupby('pin')[['Latitude', 'Longitude']].mean()
    pre3 = pg.assign(p3=pg.pin.str[:3]).groupby('p3')[['Latitude', 'Longitude']].mean()
    pin_meta = pg.drop_duplicates('pin').set_index('pin')[['State', 'District']]

    STATE2GROUP = {st: g for g, sts in STATE_GROUPS.items() for st in sts}
    for st, g in REDIR_STATES.items():
        STATE2GROUP[st] = g

    # Build coverage arrays
    dist = pg.groupby(['State', 'District'])[['Latitude', 'Longitude']].median().reset_index()
    stmed = dist.groupby('State')[['Latitude', 'Longitude']].median()

    def _far(r):
        if r.State not in stmed.index:
            return 999
        m = stmed.loc[r.State]
        return haversine(m.Latitude, m.Longitude, np.array([[r.Latitude, r.Longitude]]))[0]

    dist['far'] = dist.apply(_far, axis=1)
    dist = dist[dist.far < 700]
    dist['pgroup'] = dist.State.map(STATE2GROUP)

    _ncr_up = dist[(dist.State == 'UTTAR PRADESH') & dist.District.str.upper().isin(NCR_UP_DISTRICTS)]
    dist.loc[_ncr_up.index, 'pgroup'] = 'NCR'

    cover = {}
    for g in ['MH', 'NCR', 'UP', 'BR', 'WB', 'KA', 'TN', 'KL', 'AP']:
        vals = dist[dist.pgroup == g][['Latitude', 'Longitude']].to_numpy()
        if len(vals) > 0:
            cover[g] = vals

    tel_d = dist[dist.State == 'TELANGANA']
    if len(tel_d) > 0:
        cover['TS'] = tel_d[['Latitude', 'Longitude']].to_numpy()

    hyd_pins = pg[(pg.State == 'TELANGANA') & pg.pin.str.startswith('500')]
    if len(hyd_pins) > 0:
        hyd_d = hyd_pins.groupby('District')[['Latitude', 'Longitude']].median()
        cover['HYD'] = hyd_d[['Latitude', 'Longitude']].to_numpy()

    dist_ll = dist.set_index(['State', 'District'])[['Latitude', 'Longitude']]

    # Active states per kind
    camp_df = pd.DataFrame(campaign_list, columns=['cid', 'acc', 'state', 'kind', 'spend', 'deliv', 'name'])

    def pool_for(kind, state):
        # FA3 is deliberately absent from every pool. Its campaigns carry a
        # bracket (FA3_N / FA3_S), never a state code, so they match no
        # `state` here and FA3 never receives a non-UTM order.
        #
        # That is the intent, not a side effect of the codes: a non-UTM
        # order carries no evidence tying it to a North or South campaign.
        # FA3 used to collect a share of the non-UTM NCR orders only because
        # classify_campaign_state() defaulted it to NCR -- an accident of a
        # fallback, not an attribution. Those orders now stay with the
        # accounts that genuinely target NCR.
        c = camp_df[(camp_df.kind == kind) & (camp_df.state == state) & (camp_df.spend > 0)]
        ok = {'Acc 1', 'Acc 2', 'Acc 3', 'Acc 4', 'FA3', 'FA4', 'FA5'}
        c = c[c.acc.isin(ok)]
        c = c[c.state != 'APTS']
        out = c.groupby('acc').spend.sum()
        if kind == 'milk' and out.empty:
            c2 = camp_df[(camp_df.kind == kind) & (camp_df.state == state) & (camp_df.spend > 0)]
            out = c2.groupby('acc').spend.sum()
        return out

    def active_states(kind):
        out = []
        for s in ['MH', 'NCR', 'UP', 'WB', 'HYD', 'AP', 'TS', 'KA', 'TN', 'KL', 'BR', 'JH']:
            if len(pool_for(kind, s)) > 0:
                out.append(s)
        return out

    ACT = {k: active_states(k) for k in ('core', 'milk')}

    def own_group(pin):
        if pin not in pin_meta.index:
            return None
        st = pin_meta.loc[pin, 'State']
        g = STATE2GROUP.get(st)
        if g == 'TELANGANA':
            return 'HYD' if pin.startswith('500') else 'TS'
        if g == 'UP' and str(pin_meta.loc[pin, 'District']).upper() in NCR_UP_DISTRICTS:
            return 'NCR'
        return g

    def locate(r):
        pin = re.sub(r'\D', '', str(r['Shipping Zip']))[:6]
        if pin in pin_meta.index:
            k = (pin_meta.loc[pin, 'State'], pin_meta.loc[pin, 'District'])
            if k in dist_ll.index:
                return dist_ll.loc[k].tolist(), pin
        if pin[:3] in pre3.index:
            return pre3.loc[pin[:3]].tolist(), pin
        return None, pin

    # FA3: move each order to the state its pincode actually says.
    #
    # Every other account files an order under the state of the campaign
    # that won it, because those campaigns target a state. FA3's target a
    # half of the country, so the campaign cannot name the state -- only the
    # delivery pincode can. df.state currently holds FA3's BRACKET (from
    # campaign_segment); keep that in its own column and replace state with
    # the real one, so the order lands in the Maharashtra / Karnataka / ...
    # row it belongs to in State Summary and State Growth.
    #
    # An order whose pincode is unknown stays on its bracket rather than
    # being dropped or guessed into a state.
    df['fa3_bracket'] = None
    _fa3 = df.state.isin(FA3_BRACKETS)
    if _fa3.any():
        df.loc[_fa3, 'fa3_bracket'] = df.loc[_fa3, 'state']
        for i in df[_fa3].index:
            pin = re.sub(r'\D', '', str(df.at[i, 'Shipping Zip']))[:6]
            og = own_group(pin)
            if og:
                # Fold to the code the dashboard reports in: own_group()
                # separates Andhra, Telangana and Hyderabad, while every
                # campaign-derived state calls that region APTS. Without
                # this, FA3's southern orders opened AP and TS rows of
                # their own underneath the APTS row -- one region on three
                # lines.
                df.at[i, 'state'] = canonical_state(og)

    # Allocate non-UTM orders
    assigned = {}
    for i, r in df[df.src.isin(['non-utm', 'unknown-cid'])].iterrows():
        ll, pin = locate(r)
        og = own_group(pin)
        kind = r['kind']

        if og and og in ACT.get(kind, []):
            best = og
        else:
            if ll is None:
                continue
            best, bd = None, 1e18
            for s_ in ACT.get(kind, []):
                if s_ not in cover:
                    continue
                d_ = haversine(ll[0], ll[1], cover[s_]).min()
                if d_ < bd:
                    best, bd = s_, d_

        if best is None:
            continue

        df.at[i, 'state'] = best

        if r['src'] == 'unknown-cid':
            cid_val = str(r['cid'])
            df.at[i, 'acc'] = SUFFIX_TO_CM3.get(cid_val[-3:])
            continue

        pool = pool_for(kind, best)
        if pool.empty:
            continue
        w = pool / pool.sum()
        key = (kind, best)
        cnt = assigned.setdefault(key, {a: 0 for a in w.index})
        n = sum(cnt.values()) + 1
        acc = max(w.index, key=lambda a: (w[a] * n - cnt[a], w[a]))
        cnt[acc] += 1
        df.at[i, 'acc'] = acc

    final = df[df.acc.notna()].copy()
    return final


def build_campaign_dict_hourly(hourly_spend_rows):
    """Build campaign dict per hour from hourly spend data.
    Returns dict: hour -> list of campaign tuples.
    """
    by_hour = defaultdict(list)
    for r in hourly_spend_rows:
        by_hour[r['hour']].append(r)
    return {h: build_campaign_dict(rows) for h, rows in by_hour.items()}


def build_delta_tables(today_df, hourly_spend_rows, campaign_list, today_str):
    """Build delta tables for each hourly slot.
    Returns list of slot dicts, each containing 5 tables.
    """
    if len(today_df) == 0:
        return []

    last_hour = today_df.hour.max()
    camp_df = pd.DataFrame(campaign_list, columns=['cid', 'acc', 'state', 'kind', 'spend', 'deliv', 'name'])

    SEQ_STATES = ['MH', 'NCR', 'UP', 'WB', 'KA', 'TN', 'KL', 'BR', 'JH', 'APTS', 'RJ']
    ACC_ORDER = ['Acc 1', 'Acc 2', 'Acc 3', 'Acc 4', 'Flank MA 4', 'Flank RS NPD', 'FA3', 'FA4', 'FA5']
    ACCS_SHORT = {'MA1': 'Acc 1', 'MA2': 'Acc 2', 'MA3': 'Acc 3', 'MA4': 'Acc 4', 'FA1': 'Flank MA 4', 'FA2': 'Flank RS NPD', 'FA3': 'FA3', 'FA4': 'FA4', 'FA5': 'FA5'}

    hourly_spend = defaultdict(lambda: defaultdict(float))
    for r in hourly_spend_rows:
        cm3_acc = NAME_TO_CM3.get(r['account'], r['account'])
        state = campaign_segment(cm3_acc, r['campaign_name'])
        kind = classify_campaign_kind(r['campaign_name'])
        hourly_spend[r['hour']][(cm3_acc, state, kind)] += r['spend']

    # Spread FA3's bracket spend to real states hour by hour, using that
    # hour's own orders and falling back to the day's mix for an hour that
    # has spent but not yet sold.
    fa3_hour_view = {}
    for h in list(hourly_spend):
        h_orders = today_df[today_df.hour == h] if len(today_df) > 0 else today_df
        _raw = dict(hourly_spend[h])
        hourly_spend[h] = split_fa3_spend(_raw, h_orders, fallback_df=today_df)
        # Same allocation kept per bracket, for the nested slot rows.
        fa3_hour_view[h] = fa3_state_spend(_raw, h_orders, fallback_df=today_df)

    slots = []
    for h in range(0, last_hour + 1):
        h_orders = today_df[today_df.hour == h]
        h_spend = hourly_spend.get(h, {})
        if len(h_orders) == 0 and not h_spend:
            continue

        a = h % 12 or 12
        b = (h + 1) % 12 or 12
        ap = 'AM' if h < 12 else 'PM'
        bp = 'AM' if (h + 1) % 24 < 12 else 'PM'
        slot_label = f"{a}–{b} {ap}" if ap == bp else f"{a} {ap}–{b} {bp}"

        def _matrix(kind):
            od = h_orders[h_orders.kind == kind] if len(h_orders) > 0 else pd.DataFrame()
            rows = []
            tot = {'o': 0, 'u': 0, 'g': 0.0, 's': 0.0}
            for acc in ACC_ORDER:
                if acc == FA3_CM3:
                    _ps, _un = fa3_hour_view.get(h, ({}, {}))
                    f_rows, f_tot = fa3_matrix_rows(
                        od[od.acc == acc] if len(od) > 0 else od,
                        _ps, _un, kind, CM3_TO_SHORT.get(acc, acc))
                    rows.extend(f_rows)
                    for _k in ('o', 'u', 'g', 's'):
                        tot[_k] += f_tot[_k]
                    continue

                states = list(SEQ_STATES)
                if len(od) > 0:
                    have = set(od[od.acc == acc].state.dropna())
                else:
                    have = set()
                have |= {s for (a_, s, k), v in h_spend.items() if a_ == acc and k == kind and v > 0}
                states += [s for s in sorted(have) if s not in states]

                for st in states:
                    o = od[(od.acc == acc) & (od.state == st)] if len(od) > 0 else pd.DataFrame()
                    spend = float(h_spend.get((acc, st, kind), 0.0))
                    if len(o) == 0 and spend <= 0:
                        continue
                    n_orders = len(o)
                    units = int(o.units.sum()) if len(o) > 0 else 0
                    gross = float(o.Total.sum()) if len(o) > 0 else 0
                    gst_spend = spend * 1.18
                    cpt = round(gst_spend / units) if units > 0 else 0

                    rows.append({
                        'segment': STATE_LABELS.get(st, st),
                        'orders': n_orders, 'units': units, 'cpt': cpt,
                        'gross': round(gross), 'raw_spend': round(spend),
                        'account': CM3_TO_SHORT.get(acc, acc),
                    })
                    tot['o'] += n_orders
                    tot['u'] += units
                    tot['g'] += gross
                    tot['s'] += spend
            tot['cpt'] = round(tot['s'] * 1.18 / tot['u']) if tot['u'] > 0 else 0
            return rows, tot

        core_rows, core_tot = _matrix('core')
        milk_rows, milk_tot = _matrix('milk')

        # State summary from core
        state_data = defaultdict(lambda: [0, 0, 0.0, 0.0])
        for r in core_rows:
            # canonical_state() so AP / TS / HYD land on the APTS row and
            # JH on BR, whichever path produced the code.
            abbr = canonical_state(STATE_ABBR.get(r['segment'], r['segment']))
            d = state_data[abbr]
            d[0] += r['orders']; d[1] += r['units']; d[2] += r['gross']; d[3] += r['raw_spend']
        state_rows = []
        # STATE_ORDER plus any FA3 bracket that kept its spend because it
        # had no orders to spread across. Without this the bracket's code
        # sits outside STATE_ORDER and its spend is dropped from the table
        # and from the total, understating FA3.
        _cand = state_candidates(state_data)
        ranked = sorted(
            [(st, state_data[st]) for st in _cand if st in state_data and (state_data[st][0] > 0 or state_data[st][3] > 0)],
            key=lambda x: -x[1][1]
        )
        for rank, (st, d) in enumerate(ranked, 1):
            cpt = round(d[3] * 1.18 / d[1]) if d[1] > 0 else 0
            state_rows.append({'rank': rank, 'state': st, 'orders': d[0], 'units': d[1], 'cpt': cpt, 'gross': round(d[2]), 'raw_spend': round(d[3])})
        state_tot = {
            'orders': sum(r['orders'] for r in state_rows), 'units': sum(r['units'] for r in state_rows),
            'gross': sum(r['gross'] for r in state_rows), 'raw_spend': sum(r['raw_spend'] for r in state_rows),
        }
        state_tot['cpt'] = round(state_tot['raw_spend'] * 1.18 / state_tot['units']) if state_tot['units'] > 0 else 0

        # Account summary from core
        acc_data = defaultdict(lambda: [0, 0, 0.0, 0.0])
        for r in core_rows:
            d = acc_data[r['account']]
            d[0] += r['orders']; d[1] += r['units']; d[2] += r['gross']; d[3] += r['raw_spend']
        acc_rows = []
        for an in ['MA1', 'MA2', 'MA3', 'MA4', 'FA1', 'FA2', 'FA3', 'FA4', 'FA5']:
            if an in acc_data:
                d = acc_data[an]
                cpt = round(d[3] * 1.18 / d[1]) if d[1] > 0 else 0
                acc_rows.append({'account': an, 'orders': d[0], 'units': d[1], 'cpt': cpt, 'gross': round(d[2]), 'raw_spend': round(d[3])})
        acc_tot = {
            'orders': sum(r['orders'] for r in acc_rows), 'units': sum(r['units'] for r in acc_rows),
            'gross': sum(r['gross'] for r in acc_rows), 'raw_spend': sum(r['raw_spend'] for r in acc_rows),
        }
        acc_tot['cpt'] = round(acc_tot['raw_spend'] * 1.18 / acc_tot['units']) if acc_tot['units'] > 0 else 0

        # Account growth (this hour's units per account)
        tc = h_orders[h_orders.kind == 'core'] if len(h_orders) > 0 else pd.DataFrame(columns=['units', 'acc'])
        growth_rows = []
        for name, acode in list(ACCS_SHORT.items()) + [('Overall', None)]:
            if len(tc) > 0:
                u = int(tc[tc.acc == acode].units.sum()) if acode else int(tc.units.sum())
            else:
                u = 0
            growth_rows.append({'account': name, 'units': u})

        slots.append({
            'slot': slot_label,
            'hour': h,
            'table1': {'rows': core_rows, 'totals': core_tot, 'title': f'Arjuna Tea (Core)'},
            'table2': {'rows': milk_rows, 'totals': milk_tot, 'title': f'Black Leaf Tea'},
            'table3': {'rows': state_rows, 'totals': state_tot},
            'table4': {'rows': acc_rows, 'totals': acc_tot},
            'table5': {'rows': growth_rows},
        })

    return slots


def build_tables(today_df, yest_df, spend_rows, campaign_list, today_str, yest_str):
    """Build the CM3 report tables as a full set per product kind.

    Arjuna Tea and Milk Tea each get the same six tables over their own
    orders and spend. table1..table7 stay aliased to the Arjuna set (plus
    the Milk matrix) so the Excel export and older clients keep working.
    """
    camp_df = pd.DataFrame(campaign_list, columns=['cid', 'acc', 'state', 'kind', 'spend', 'deliv', 'name'])

    # Spend by account
    spend_by_acc = defaultdict(float)
    for r in spend_rows:
        spend_by_acc[r['account']] += r['spend']
    total_spend = sum(spend_by_acc.values())

    # Last order time — the cutoff that makes yesterday comparable to today
    if len(today_df) > 0:
        last_ts = today_df.ts.max()
        last_hour = last_ts.hour
        last_time = last_ts.time()
        last_str = _clock(last_ts)
    else:
        last_hour = 0
        last_time = None
        last_str = 'N/A'

    # Campaign spend by (acc, state, kind).
    #
    # FA3's entries arrive keyed by BRACKET, not state, so they are spread
    # across the states its orders actually came from before anything reads
    # this map. Everything downstream -- the matrix, state_summary(), State
    # Growth, every CPT -- then sees plain (acc, state, kind) keys and needs
    # no FA3 special case of its own.
    _raw_spend = camp_df.groupby(['acc', 'state', 'kind']).spend.sum().to_dict()
    camp_spend = split_fa3_spend(_raw_spend, today_df)
    # The same allocation, kept per bracket, so the matrix can nest states
    # under North / South. Both come from fa3_state_spend(), so the nested
    # rows and the flat aggregates cannot disagree.
    fa3_per_state, fa3_unspread = fa3_state_spend(_raw_spend, today_df)

    SEQ_STATES = ['MH', 'NCR', 'UP', 'WB', 'KA', 'TN', 'KL', 'BR', 'JH', 'APTS', 'RJ']
    ACC_ORDER = ['Acc 1', 'Acc 2', 'Acc 3', 'Acc 4', 'Flank MA 4', 'Flank RS NPD', 'FA3', 'FA4', 'FA5']
    ACC_SHORTS = ['MA1', 'MA2', 'MA3', 'MA4', 'FA1', 'FA2', 'FA3', 'FA4', 'FA5']
    ACCS_MAP = {'MA1': 'Acc 1', 'MA2': 'Acc 2', 'MA3': 'Acc 3', 'MA4': 'Acc 4',
                'FA1': 'Flank MA 4', 'FA2': 'Flank RS NPD', 'FA3': 'FA3',
                'FA4': 'FA4', 'FA5': 'FA5'}
    EMPTY_COLS = ['units', 'acc', 'hour', 'ts', 'kind', 'state', 'Total', 'Name']
    KIND_TITLE = {'core': 'Arjuna Tea (AT)', 'milk': 'Milk Tea (MT)'}

    def build_matrix(kind):
        rows = []
        tot = {'o': 0, 'u': 0, 'g': 0.0, 's': 0.0}
        od = today_df[today_df.kind == kind] if len(today_df) > 0 else pd.DataFrame()

        for acc in ACC_ORDER:
            if acc == FA3_CM3:
                # FA3 is nested by bracket, not listed by state.
                f_rows, f_tot = fa3_matrix_rows(
                    od[od.acc == acc] if len(od) > 0 else od,
                    fa3_per_state, fa3_unspread, kind,
                    CM3_TO_SHORT.get(acc, acc))
                rows.extend(f_rows)
                for k_, k2 in (('o', 'o'), ('u', 'u'), ('g', 'g'), ('s', 's')):
                    tot[k_] += f_tot[k2]
                continue

            states = list(SEQ_STATES)
            if len(od) > 0:
                have = set(od[od.acc == acc].state.dropna())
            else:
                have = set()
            have |= {s for (a, s, k), v in camp_spend.items() if a == acc and k == kind and v > 0}
            states += [s for s in sorted(have) if s not in states]

            for st in states:
                o = od[(od.acc == acc) & (od.state == st)] if len(od) > 0 else pd.DataFrame()
                spend = float(camp_spend.get((acc, st, kind), 0.0))
                if len(o) == 0 and spend <= 0:
                    continue
                n_orders = len(o)
                units = int(o.units.sum()) if len(o) > 0 else 0
                gross = float(o.Total.sum()) if len(o) > 0 else 0
                gst_spend = spend * 1.18
                cpt = round(gst_spend / units) if units > 0 else 0

                rows.append({
                    'segment': STATE_LABELS.get(st, st),
                    'orders': n_orders,
                    'units': units,
                    'cpt': cpt,
                    'gross': round(gross),
                    'raw_spend': round(spend),
                    'account': CM3_TO_SHORT.get(acc, acc),
                })
                tot['o'] += n_orders
                tot['u'] += units
                tot['g'] += gross
                tot['s'] += spend

        tot['cpt'] = round(tot['s'] * 1.18 / tot['u']) if tot['u'] > 0 else 0
        return rows, tot

    def state_summary(matrix_rows):
        data = defaultdict(lambda: [0, 0, 0.0, 0.0])
        for r in matrix_rows:
            # See the note in the Arjuna state summary.
            abbr = canonical_state(STATE_ABBR.get(r['segment'], r['segment']))
            d = data[abbr]
            d[0] += r['orders']
            d[1] += r['units']
            d[2] += r['gross']
            d[3] += r['raw_spend']

        rows = []
        # See the note in the Arjuna state summary: FA3 brackets that kept
        # their spend must still be ranked, or that spend leaves the table.
        _cand = state_candidates(data)
        ranked = sorted(
            [(st, data[st]) for st in _cand
             if st in data and (data[st][0] > 0 or data[st][3] > 0)],
            key=lambda x: -x[1][1]
        )
        for rank, (st, d) in enumerate(ranked, 1):
            cpt = round(d[3] * 1.18 / d[1]) if d[1] > 0 else 0
            rows.append({
                'rank': rank, 'state': st,
                'orders': d[0], 'units': d[1], 'cpt': cpt,
                'gross': round(d[2]), 'raw_spend': round(d[3]),
            })
        tot = {
            'orders': sum(d['orders'] for d in rows),
            'units': sum(d['units'] for d in rows),
            'gross': sum(d['gross'] for d in rows),
            'raw_spend': sum(d['raw_spend'] for d in rows),
        }
        tot['cpt'] = round(tot['raw_spend'] * 1.18 / tot['units']) if tot['units'] > 0 else 0
        return rows, tot

    def account_summary(matrix_rows):
        data = defaultdict(lambda: [0, 0, 0.0, 0.0])
        for r in matrix_rows:
            d = data[r['account']]
            d[0] += r['orders']
            d[1] += r['units']
            d[2] += r['gross']
            d[3] += r['raw_spend']

        rows = []
        for an in ACC_SHORTS:
            if an in data:
                d = data[an]
                cpt = round(d[3] * 1.18 / d[1]) if d[1] > 0 else 0
                rows.append({
                    'account': an, 'orders': d[0], 'units': d[1],
                    'cpt': cpt, 'gross': round(d[2]), 'raw_spend': round(d[3]),
                })
        tot = {
            'orders': sum(d['orders'] for d in rows),
            'units': sum(d['units'] for d in rows),
            'gross': sum(d['gross'] for d in rows),
            'raw_spend': sum(d['raw_spend'] for d in rows),
        }
        tot['cpt'] = round(tot['raw_spend'] * 1.18 / tot['units']) if tot['units'] > 0 else 0
        return rows, tot

    def acc_units(d, acc_code):
        if len(d) == 0:
            return 0
        if acc_code is None:
            return int(d.units.sum())
        return int(d[d.acc == acc_code].units.sum())

    def state_units(d, st_code):
        """Units in a state, counting the finer pincode codes under it.

        An order's state can be AP / TS / HYD / JH when it came from a
        pincode rather than a campaign name. Those are reported as APTS
        and BR, so match on the canonical code or State Growth shows a
        region twice and its Overall row stops matching the rows above.
        """
        if len(d) == 0:
            return 0
        if st_code is None:
            return int(d.units.sum())
        codes = {st_code} | {k for k, v in STATE_CANONICAL.items()
                             if v == st_code}
        return int(d[d.state.isin(codes)].units.sum())

    def pct_change(a, b):
        if a > 0:
            return f"{(b - a) / a * 100:+.1f}%"
        return f"0 → {b}" if b else "0.0%"

    def trend(a, b):
        return 'Up' if b > a else 'Down' if b < a else 'Even'

    def hour_label(h):
        a = h % 12 or 12
        b = (h + 1) % 12 or 12
        ap = 'AM' if h < 12 else 'PM'
        bp = 'AM' if h + 1 < 12 else 'PM'
        if h + 1 == 24:
            bp = 'AM'
        if ap == bp:
            return f"{a}–{b} {ap}"
        return f"{a} {ap}–{b} {bp}"

    def kind_tables(kind):
        """The same six tables, over one product kind's data."""
        rows, tot = build_matrix(kind)
        s_rows, s_tot = state_summary(rows)
        a_rows, a_tot = account_summary(rows)

        tc = today_df[today_df.kind == kind] if len(today_df) > 0 \
            else pd.DataFrame(columns=EMPTY_COLS)
        if len(yest_df) > 0:
            sc = yest_df[yest_df.kind == kind].copy()
            if last_time is not None:
                sc = sc[(sc.hour < last_hour) |
                        ((sc.hour == last_hour) & (sc.ts.dt.time <= last_time))]
        else:
            sc = pd.DataFrame(columns=EMPTY_COLS)

        # Account-wise growth
        growth_rows = []
        for name, acode in list(ACCS_MAP.items()) + [('Overall', None)]:
            u_yest = acc_units(sc, acode)
            u_today = acc_units(tc, acode)
            growth_rows.append({
                'account': name, 'units_yest': u_yest, 'units_today': u_today,
                'growth': pct_change(u_yest, u_today),
            })

        # State-wise growth
        #
        # Built from the states present in the data, not from STATE_ORDER
        # alone: that list omits HYD, AP, TS and JH, so looping it drops
        # those states from this table and its Overall row then disagrees
        # with the per-state rows above it. See state_candidates().
        state_growth_rows = []
        _present = set()
        for _d in (sc, tc):
            if len(_d) > 0:
                _present |= {canonical_state(x) for x in _d.state.dropna()}
        for st in state_candidates(_present):
            u_yest = state_units(sc, st)
            u_today = state_units(tc, st)
            if u_yest == 0 and u_today == 0:
                continue
            state_growth_rows.append({
                'state': STATE_LABELS.get(st, st),
                'units_yest': u_yest, 'units_today': u_today,
                'growth': pct_change(u_yest, u_today),
            })
        su_yest = state_units(sc, None)
        su_today = state_units(tc, None)
        state_growth_rows.append({
            'state': 'Overall', 'units_yest': su_yest, 'units_today': su_today,
            'growth': pct_change(su_yest, su_today),
        })

        # Hour-by-hour
        def units_by_hour(d, h):
            return int(d[d.hour == h].units.sum()) if len(d) else 0

        def orders_by_hour(d, h):
            return d[d.hour == h].Name.nunique() if len(d) else 0

        hourly_rows = []
        tot_us = tot_ut = tot_os = tot_ot = 0
        for h in range(0, last_hour + 1):
            lbl = hour_label(h)
            if h == last_hour:
                lbl += f" (till {last_str})"
            us, ut = units_by_hour(sc, h), units_by_hour(tc, h)
            os_, ot = orders_by_hour(sc, h), orders_by_hour(tc, h)
            tot_us += us
            tot_ut += ut
            tot_os += os_
            tot_ot += ot
            hourly_rows.append({
                'slot': lbl,
                'units_yest': us, 'units_today': ut,
                'units_pct': pct_change(us, ut), 'units_trend': trend(us, ut),
                'orders_yest': os_, 'orders_today': ot,
                'orders_pct': pct_change(os_, ot), 'orders_trend': trend(os_, ot),
            })
        hourly_tot = {
            'units_yest': tot_us, 'units_today': tot_ut,
            'units_pct': pct_change(tot_us, tot_ut), 'units_trend': trend(tot_us, tot_ut),
            'orders_yest': tot_os, 'orders_today': tot_ot,
            'orders_pct': pct_change(tot_os, tot_ot), 'orders_trend': trend(tot_os, tot_ot),
        }

        return {
            'title': KIND_TITLE.get(kind, kind),
            'matrix': {'rows': rows, 'totals': tot, 'title': KIND_TITLE.get(kind, kind)},
            'state': {'rows': s_rows, 'totals': s_tot},
            'account': {'rows': a_rows, 'totals': a_tot},
            'growth': {'rows': growth_rows},
            'state_growth': {'rows': state_growth_rows},
            'hourly': {'rows': hourly_rows, 'totals': hourly_tot},
        }

    at = kind_tables('core')
    mt = kind_tables('milk')

    today_dt = pd.Timestamp(today_str)
    yest_dt = pd.Timestamp(yest_str)

    return {
        'header': {
            'date': _day_month(today_dt),
            'till': last_str,
            'spend_total': round(total_spend),
            'spend_parts': {NAME_TO_SHORT.get(a, a): round(v) for a, v in spend_by_acc.items()},
        },
        'today_str': today_str,
        'yest_str': yest_str,
        'today_label': _day_month(today_dt),
        'yest_label': _day_month(yest_dt),
        'at': at,
        'mt': mt,
        # Legacy aliases — Excel export and older clients read these.
        'table1': at['matrix'],
        'table2': mt['matrix'],
        'table3': at['state'],
        'table4': at['account'],
        'table5': at['growth'],
        'table6': at['hourly'],
        'table7': at['state_growth'],
    }
