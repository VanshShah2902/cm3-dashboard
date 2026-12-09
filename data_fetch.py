"""Fetch spend from Meta API and orders from Shopify API."""
import threading
import time
import requests
from datetime import datetime, timedelta
from config import ACCOUNTS, META_API_BASE, SHOPIFY_STORE, SHOPIFY_TOKEN, SHOPIFY_STORES

_token_cache = {}

# Shopify allows 2 calls/sec per app per store (a 40-call leaky bucket). Past
# that it answers 429 with a JSON body carrying no 'orders' key. That body used
# to be read as "this store had no orders", so a throttled fetch was drawn on
# the dashboard as real zeros. A failure must never look like an empty store.
#
# Two defences: spread calls over every app configured for the store and fail
# over the instant one throttles, and check the status code on every response.


class ShopifyFetchError(RuntimeError):
    """A Shopify request failed. Never treat this as 'no orders'."""


class ShopifyNotConfigured(RuntimeError):
    """A store has no credentials, so it is deliberately not fetched."""


_RETRY_STATUS = {500, 502, 503, 504}
_MAX_ATTEMPTS = 5

_rr = {}
_rr_lock = threading.Lock()


def _next_token(store_name, n):
    """Round-robin start index, so load spreads evenly across the apps."""
    with _rr_lock:
        i = _rr.get(store_name, 0) % n
        _rr[store_name] = (i + 1) % n
        return i


def _call_limit(resp):
    """(used, limit) from Shopify's bucket header, or (0, 0)."""
    try:
        used, limit = resp.headers.get('X-Shopify-Shop-Api-Call-Limit', '').split('/')
        return int(used), int(limit)
    except Exception:
        return 0, 0


def _shopify_get(url, params, store_name, tokens):
    """GET from Shopify, rotating apps and retrying throttles.

    Returns (parsed_json, response). Raises ShopifyFetchError rather than
    returning empty, so a failed call can never pass for a store with no
    orders.
    """
    delay = 1.0
    last = 'no attempt made'
    n = len(tokens)
    start = _next_token(store_name, n)

    for attempt in range(1, _MAX_ATTEMPTS + 1):
        for off in range(n):
            slot = (start + off) % n
            try:
                resp = requests.get(
                    url,
                    headers={'X-Shopify-Access-Token': tokens[slot]},
                    params=params, timeout=60)
            except Exception as e:
                last = f'request failed: {e}'
                continue

            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError:
                    last = 'HTTP 200 with a body that is not JSON'
                    continue
                used, limit = _call_limit(resp)
                if limit and used >= limit * 0.8:
                    # Nearly full. Let it drain rather than wait for the 429.
                    time.sleep(0.5)
                return data, resp

            if resp.status_code == 429:
                last = 'HTTP 429 (rate limited)'
                if n > 1:
                    print(f"  Shopify {store_name}: app {slot + 1} throttled, "
                          f"failing over to the next app")
                continue

            if resp.status_code in _RETRY_STATUS:
                last = f'HTTP {resp.status_code}'
                break

            # 401/402/403/404: another app or another wait will not help.
            raise ShopifyFetchError(
                f'Shopify {store_name}: HTTP {resp.status_code} - {resp.text[:200]}')

        if attempt == _MAX_ATTEMPTS:
            break
        print(f"  Shopify {store_name}: {last}, retrying in {delay:.0f}s "
              f"(attempt {attempt}/{_MAX_ATTEMPTS})")
        time.sleep(delay)
        delay = min(delay * 2, 16)

    raise ShopifyFetchError(
        f'Shopify {store_name}: {last} after {_MAX_ATTEMPTS} attempts '
        f'across {n} app(s)')


def _store_tokens(store):
    """Every usable access token for a store, newest config first."""
    tokens = [t for t in store.get('tokens', []) if t]
    if tokens:
        return tokens
    single = _get_shopify_token(store)
    return [single] if single else []

def _get_shopify_token(store):
    """Get access token for a Shopify store. Uses static token or client credentials grant."""
    if store.get('token'):
        return store['token']

    cid = store.get('client_id', '')
    secret = store.get('client_secret', '')
    if not cid or not secret:
        return None

    domain = store['domain']
    cached = _token_cache.get(domain)
    if cached and cached['expires_at'] > time.time():
        return cached['token']

    try:
        resp = requests.post(
            f"https://{domain}/admin/oauth/access_token",
            data={
                'grant_type': 'client_credentials',
                'client_id': cid,
                'client_secret': secret,
            },
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            timeout=30,
        )
        data = resp.json()
        token = data.get('access_token')
        expires_in = data.get('expires_in', 86399)
        if token:
            _token_cache[domain] = {
                'token': token,
                'expires_at': time.time() + expires_in - 300,
            }
            print(f"  Shopify {store['name']}: token refreshed (expires in {expires_in}s)")
            return token
        print(f"  Shopify {store['name']}: token exchange failed: {data}")
    except Exception as e:
        print(f"  Shopify {store['name']}: token exchange error: {e}")
    return None


def fetch_meta_cvr(date_str):
    """Fetch account-level CVR metrics (impressions, link clicks, purchases) for a date.
    Returns list of dicts: {account, impressions, link_clicks, purchases, spend}
    """
    rows = []
    for acc in ACCOUNTS:
        aid, token = acc['id'], acc['token']
        if not aid or not token:
            continue

        url = (
            f"{META_API_BASE}/act_{aid}/insights"
            f"?access_token={token}"
            f"&level=account"
            f"&fields=impressions,inline_link_clicks,actions,spend"
            f"&time_range={{\"since\":\"{date_str}\",\"until\":\"{date_str}\"}}"
        )

        try:
            resp = requests.get(url, timeout=60)
            data = resp.json()
        except Exception as e:
            print(f"  Meta CVR {acc['name']}: {e}")
            continue

        if 'error' in data:
            print(f"  Meta CVR {acc['name']} error: {data['error'].get('message', '')}")
            continue

        for r in data.get('data', []):
            purchases = 0
            for a in r.get('actions', []):
                if a.get('action_type') == 'offsite_conversion.fb_pixel_purchase':
                    purchases = int(a.get('value', 0))
                    break

            rows.append({
                'account': acc['name'],
                'short': acc['short'],
                'impressions': int(r.get('impressions', 0)),
                'link_clicks': int(r.get('inline_link_clicks', 0)),
                'purchases': purchases,
                'spend': float(r.get('spend', 0)),
            })

        print(f"  Meta CVR: {acc['name']} done")

    return rows


def fetch_meta_campaign_insights(date_str, account_short=None):
    """Fetch campaign-level insights with all metrics for a given date.
    If account_short is provided, only fetch for that account.
    """
    rows = []
    target_accs = ACCOUNTS
    if account_short:
        target_accs = [a for a in ACCOUNTS if a['short'] == account_short]

    for acc in target_accs:
        aid, token = acc['id'], acc['token']
        if not aid or not token:
            continue

        url = (
            f"{META_API_BASE}/act_{aid}/insights"
            f"?access_token={token}"
            f"&level=campaign"
            f"&fields=campaign_name,campaign_id,spend,impressions,inline_link_clicks,"
            f"actions,cost_per_action_type,website_purchase_roas"
            f"&time_range={{\"since\":\"{date_str}\",\"until\":\"{date_str}\"}}"
            f"&limit=500"
        )

        while url:
            try:
                resp = requests.get(url, timeout=60)
                data = resp.json()
            except Exception as e:
                print(f"  Meta campaign insights {acc['name']}: {e}")
                break

            if 'error' in data:
                print(f"  Meta campaign insights {acc['name']} error: {data['error'].get('message', '')}")
                break

            for r in data.get('data', []):
                spend = float(r.get('spend', 0))
                if spend <= 0:
                    continue

                purchases = 0
                atc = 0
                checkouts = 0
                add_payment = 0
                for a in r.get('actions', []):
                    at = a.get('action_type', '')
                    v = int(a.get('value', 0))
                    if at == 'offsite_conversion.fb_pixel_purchase':
                        purchases = v
                    elif at == 'offsite_conversion.fb_pixel_add_to_cart':
                        atc = v
                    elif at == 'offsite_conversion.fb_pixel_initiate_checkout':
                        checkouts = v
                    elif at == 'offsite_conversion.fb_pixel_add_payment_info':
                        add_payment = v

                roas_list = r.get('website_purchase_roas', [])
                roas = float(roas_list[0].get('value', 0)) if roas_list else 0

                impr = int(r.get('impressions', 0))
                clicks = int(r.get('inline_link_clicks', 0))

                rows.append({
                    'account': acc['short'],
                    'campaign_name': r.get('campaign_name', ''),
                    'campaign_id': r.get('campaign_id', ''),
                    'spend': round(spend),
                    'impressions': impr,
                    'clicks': clicks,
                    'purchases': purchases,
                    'atc': atc,
                    'checkouts': checkouts,
                    'add_payment': add_payment,
                    'roas': round(roas, 2),
                    'cpm': round(spend / impr * 1000, 1) if impr > 0 else 0,
                    'cpc': round(spend / clicks, 1) if clicks > 0 else 0,
                    'ctr': round(clicks / impr * 100, 2) if impr > 0 else 0,
                    'cvr': round(purchases / clicks * 100, 2) if clicks > 0 else 0,
                })

            url = data.get('paging', {}).get('next')
            if url:
                time.sleep(0.5)

        print(f"  Meta campaign insights: {acc['name']} done")

    return rows


def fetch_meta_spend(date_str):
    """Fetch adset-level spend for a given date from all accounts.
    Returns list of dicts: {account, campaign_name, campaign_id, adset_name, adset_id, spend}
    """
    rows = []
    for acc in ACCOUNTS:
        aid, token = acc['id'], acc['token']
        if not aid or not token:
            continue

        url = (
            f"{META_API_BASE}/act_{aid}/insights"
            f"?access_token={token}"
            f"&level=adset"
            f"&fields=adset_name,adset_id,campaign_name,campaign_id,spend"
            f"&time_range={{\"since\":\"{date_str}\",\"until\":\"{date_str}\"}}"
            f"&time_increment=1"
            f"&limit=500"
        )

        while url:
            try:
                resp = requests.get(url, timeout=60)
                data = resp.json()
            except Exception as e:
                print(f"  Meta spend {acc['name']}: {e}")
                break

            if 'error' in data:
                print(f"  Meta spend {acc['name']} error: {data['error'].get('message', '')}")
                break

            for r in data.get('data', []):
                spend = float(r.get('spend', 0))
                if spend > 0:
                    rows.append({
                        'account': acc['name'],
                        'campaign_name': r.get('campaign_name', ''),
                        'campaign_id': r.get('campaign_id', ''),
                        'adset_name': r.get('adset_name', ''),
                        'adset_id': r.get('adset_id', ''),
                        'spend': spend,
                    })

            url = data.get('paging', {}).get('next')
            if url:
                time.sleep(0.5)

        print(f"  Meta spend: {acc['name']} done")

    return rows


def fetch_meta_spend_hourly(date_str):
    """Fetch adset-level spend broken down by hour for a given date.
    Returns list of dicts with extra 'hour' field (0-23).
    """
    rows = []
    for acc in ACCOUNTS:
        aid, token = acc['id'], acc['token']
        if not aid or not token:
            continue

        url = (
            f"{META_API_BASE}/act_{aid}/insights"
            f"?access_token={token}"
            f"&level=adset"
            f"&fields=adset_name,adset_id,campaign_name,campaign_id,spend"
            f"&time_range={{\"since\":\"{date_str}\",\"until\":\"{date_str}\"}}"
            f"&time_increment=1"
            f"&breakdowns=hourly_stats_aggregated_by_advertiser_time_zone"
            f"&limit=500"
        )

        while url:
            try:
                resp = requests.get(url, timeout=60)
                data = resp.json()
            except Exception as e:
                print(f"  Meta hourly {acc['name']}: {e}")
                break

            if 'error' in data:
                print(f"  Meta hourly {acc['name']} error: {data['error'].get('message', '')}")
                break

            for r in data.get('data', []):
                spend = float(r.get('spend', 0))
                if spend > 0:
                    hour_range = r.get('hourly_stats_aggregated_by_advertiser_time_zone', '00:00:00 - 00:59:59')
                    hour = int(hour_range.split(':')[0])
                    rows.append({
                        'account': acc['name'],
                        'campaign_name': r.get('campaign_name', ''),
                        'campaign_id': r.get('campaign_id', ''),
                        'adset_name': r.get('adset_name', ''),
                        'adset_id': r.get('adset_id', ''),
                        'spend': spend,
                        'hour': hour,
                    })

            url = data.get('paging', {}).get('next')
            if url:
                time.sleep(0.5)

        print(f"  Meta hourly: {acc['name']} done")

    return rows


def _fetch_single_store_orders(store, date_str, end_date_str):
    """Fetch orders from a single Shopify store."""
    store_domain = store['domain']
    store_name = store['name']
    tokens = _store_tokens(store)

    if not tokens or not store_domain:
        raise ShopifyNotConfigured(store_name)

    created_min = f"{date_str}T00:00:00+05:30"
    created_max = f"{end_date_str}T23:59:59+05:30"

    base_url = f"https://{store_domain}/admin/api/2024-01/orders.json"

    store_orders = []
    params = {
        'created_at_min': created_min,
        'created_at_max': created_max,
        'status': 'any',
        'limit': 250,
    }

    page = 0
    url = base_url
    while url:
        data, resp = _shopify_get(url, params if page == 0 else None, store_name, tokens)

        orders = data.get('orders', [])
        if not orders:
            break

        for order in orders:
            base = {
                'Name': order.get('name', ''),
                'Created at': order.get('created_at', ''),
                'Total': float(order.get('total_price', 0)),
                'Source': order.get('source_name', ''),
                'Shipping Name': '',
                'Shipping Zip': '',
                'Note Attributes': '',
                'Store': store_name,
            }

            shipping = order.get('shipping_address') or {}
            base['Shipping Name'] = shipping.get('name', '')
            base['Shipping Zip'] = str(shipping.get('zip', ''))

            note_attrs = order.get('note_attributes', [])
            if note_attrs:
                base['Note Attributes'] = ' '.join(
                    f"{a.get('name', '')}:{a.get('value', '')}" for a in note_attrs
                )

            line_items = order.get('line_items', [])
            if not line_items:
                store_orders.append({**base, 'Lineitem name': '', 'Lineitem quantity': 0, 'Lineitem price': 0.0})
            else:
                for li in line_items:
                    store_orders.append({
                        **base,
                        'Lineitem name': li.get('name', ''),
                        'Lineitem quantity': int(li.get('quantity', 1)),
                        'Lineitem price': float(li.get('price', 0)),
                    })

        link_header = resp.headers.get('Link', '')
        url = None
        if 'rel="next"' in link_header:
            for part in link_header.split(','):
                if 'rel="next"' in part:
                    url = part.split('<')[1].split('>')[0]
                    break

        page += 1
        time.sleep(0.5)

    print(f"  Shopify {store_name}: {len(store_orders)} line items fetched ({date_str} to {end_date_str})")
    return store_orders


def fetch_shopify_orders(date_str, end_date_str=None):
    """Fetch Shopify orders from all configured stores for a date (or date range).
    Returns list of flattened order-lineitem dicts with 'Store' field.
    """
    if end_date_str is None:
        end_date_str = date_str

    all_orders = []
    fetched, skipped = [], []
    for store in SHOPIFY_STORES:
        try:
            all_orders.extend(_fetch_single_store_orders(store, date_str, end_date_str))
            fetched.append(store['name'])
        except ShopifyNotConfigured as e:
            # No credentials at all: this store is deliberately not wired up.
            skipped.append(str(e))

    if skipped:
        print(f"  Shopify: no credentials for {', '.join(skipped)}, skipped")

    if not fetched:
        # Every store unreachable means a broken config, not a quiet day.
        raise ShopifyFetchError(
            'Shopify: no store could be fetched; check the access tokens')

    print(f"  Shopify total: {len(all_orders)} line items from {len(fetched)} stores")
    return all_orders
