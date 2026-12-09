import os
from dotenv import load_dotenv
load_dotenv()

API_VERSION = 'v21.0'
META_API_BASE = f'https://graph.facebook.com/{API_VERSION}'

SHOPIFY_STORE = os.getenv('SHOPIFY_STORE_DOMAIN', 'jaadudiet.myshopify.com')
SHOPIFY_TOKEN = os.getenv('SHOPIFY_ACCESS_TOKEN', '')
API_SECRET = os.getenv('API_SECRET', '')

SHOPIFY_STORES = [
    {
        'name': 'Jaadu Diet', 'short': 'JD',
        'domain': os.getenv('SHOPIFY_STORE_DOMAIN', 'jaadudiet.myshopify.com'),
        'token': os.getenv('SHOPIFY_ACCESS_TOKEN', ''),
        # Shopify's rate limit is per app per store, so a second custom app on
        # the same store gets its own independent bucket. Add more tokens here
        # and calls spread across them, failing over the moment one throttles.
        'tokens': [t for t in (
            os.getenv('SHOPIFY_ACCESS_TOKEN', ''),
            os.getenv('SHOPIFY_ACCESS_TOKEN_2', ''),
            os.getenv('SHOPIFY_ACCESS_TOKEN_3', ''),
        ) if t],
        'client_id': '', 'client_secret': '',
    },
    {
        'name': 'DSM', 'short': 'DSM',
        'domain': os.getenv('SHOPIFY_DSM_DOMAIN', 'dailysaladmix.myshopify.com'),
        'token': '',
        'client_id': os.getenv('SHOPIFY_DSM_CLIENT_ID', ''),
        'client_secret': os.getenv('SHOPIFY_DSM_CLIENT_SECRET', ''),
    },
    {
        'name': 'ZOC', 'short': 'ZOC',
        'domain': os.getenv('SHOPIFY_ZOC_DOMAIN', 'zerooilcooking.myshopify.com'),
        'token': '',
        'client_id': os.getenv('SHOPIFY_ZOC_CLIENT_ID', ''),
        'client_secret': os.getenv('SHOPIFY_ZOC_CLIENT_SECRET', ''),
    },
]

ACCOUNTS = [
    {'name': 'Jaadu Diet',      'id': os.getenv('ACCOUNT_1_ID', ''), 'token': os.getenv('ACCOUNT_1_TOKEN', ''), 'cm3': 'Acc 1',         'short': 'MA1', 'suffix': '015'},
    {'name': 'DBC 2',           'id': os.getenv('ACCOUNT_2_ID', ''), 'token': os.getenv('ACCOUNT_2_TOKEN', ''), 'cm3': 'Acc 2',         'short': 'MA2', 'suffix': '680'},
    {'name': 'MA3',             'id': os.getenv('ACCOUNT_3_ID', ''), 'token': os.getenv('ACCOUNT_3_TOKEN', ''), 'cm3': 'Acc 3',         'short': 'MA3', 'suffix': '044'},
    {'name': "Dr Bimal's",      'id': os.getenv('ACCOUNT_4_ID', ''), 'token': os.getenv('ACCOUNT_4_TOKEN', ''), 'cm3': 'Acc 4',         'short': 'MA4', 'suffix': '768'},
    {'name': 'FA1',             'id': os.getenv('ACCOUNT_5_ID', ''), 'token': os.getenv('ACCOUNT_5_TOKEN', ''), 'cm3': 'Flank MA 4',    'short': 'FA1', 'suffix': '389'},
    {'name': 'FA2',             'id': os.getenv('ACCOUNT_6_ID', ''), 'token': os.getenv('ACCOUNT_6_TOKEN', ''), 'cm3': 'Flank RS NPD',  'short': 'FA2', 'suffix': '204'},
    {'name': 'FA3',             'id': os.getenv('ACCOUNT_7_ID', ''), 'token': os.getenv('ACCOUNT_7_TOKEN', ''), 'cm3': 'FA3',           'short': 'FA3', 'suffix': '708'},
    {'name': 'FA4',             'id': os.getenv('ACCOUNT_8_ID', ''), 'token': os.getenv('ACCOUNT_8_TOKEN', ''), 'cm3': 'FA4',           'short': 'FA4', 'suffix': '550'},
    {'name': 'FA5',             'id': os.getenv('ACCOUNT_9_ID', ''), 'token': os.getenv('ACCOUNT_9_TOKEN', ''), 'cm3': 'FA5',           'short': 'FA5', 'suffix': '177'},
]

SUFFIX_TO_CM3 = {a['suffix']: a['cm3'] for a in ACCOUNTS}
CM3_TO_SHORT = {a['cm3']: a['short'] for a in ACCOUNTS}
NAME_TO_CM3 = {a['name']: a['cm3'] for a in ACCOUNTS}
NAME_TO_SHORT = {a['name']: a['short'] for a in ACCOUNTS}

STATE_GROUPS = {
    'MH': ['MAHARASHTRA'],
    'NCR': ['DELHI', 'HARYANA', 'PUNJAB', 'CHANDIGARH', 'UTTARAKHAND', 'HIMACHAL PRADESH', 'JAMMU AND KASHMIR', 'LADAKH'],
    'UP': ['UTTAR PRADESH'],
    'BR': ['BIHAR', 'CHHATTISGARH', 'JHARKHAND'],
    'WB': ['WEST BENGAL', 'ODISHA', 'ASSAM', 'ARUNACHAL PRADESH', 'MEGHALAYA', 'TRIPURA', 'MIZORAM', 'MANIPUR', 'NAGALAND', 'SIKKIM', 'ANDAMAN AND NICOBAR ISLANDS'],
    'KA': ['KARNATAKA'],
    'TN': ['TAMIL NADU', 'PUDUCHERRY'],
    'KL': ['KERALA', 'LAKSHADWEEP'],
    'AP': ['ANDHRA PRADESH'],
    'TELANGANA': ['TELANGANA'],
}

REDIR_STATES = {'RAJASTHAN': 'MH', 'MADHYA PRADESH': 'MH', 'GUJARAT': 'MH', 'GOA': 'MH'}

NCR_UP_DISTRICTS = {'MEERUT', 'BULANDSHAHR', 'MUZAFFARNAGAR', 'HAPUR', 'SHAMLI', 'GHAZIABAD', 'GAUTAM BUDDHA NAGAR', 'BAGHPAT'}

STATE_LABELS = {
    'MH': 'Maharashtra', 'NCR': 'Delhi NCR', 'UP': 'Uttar Pradesh',
    'WB': 'West Bengal', 'HYD': 'Hyderabad', 'AP': 'Andhra Pradesh',
    'TS': 'Telangana', 'KA': 'Karnataka', 'TN': 'Tamil Nadu',
    'KL': 'Kerala', 'BR': 'Bihar', 'JH': 'Jharkhand',
    'APTS': 'APTS', 'RJ': 'Rajasthan',
}

STATE_ABBR = {v: k for k, v in STATE_LABELS.items()}

STATE_ORDER = ['MH', 'NCR', 'UP', 'WB', 'KA', 'TN', 'KL', 'BR', 'APTS', 'RJ']

# Product bucket is decided by the CAMPAIGN NAME, not the ad set name and not
# the product on the order: every order attributed to a campaign is counted
# under that campaign's kind. Only Milk Tea is detected explicitly — most
# Arjuna Tea campaigns don't carry "AT"/"Arjuna Tea" in the name at all, so
# core is the default.
CAMPAIGN_MILK_PATTERNS = r'\bmt\b|milk\s*tea|black\s*leaf\s*tea|black\s*leaf|\bblt\b'
CAMPAIGN_CORE_PATTERNS = r'\bat\b|arjuna\s*tea|\barjuna\b'

CAMPAIGN_STATE_PATTERNS = [
    (r"\bapts?\b", "APTS"), (r"rajaasthan|rajasthan|jaipur|\brj\b", "RJ"),
    (r"uttar pradesh|lucknow|kanpur|\bup\b|bhojpuri", "UP"),
    (r"\bmh\b|maharashtra|mumbai|pune|marathi", "MH"),
    (r"delhi|\bdl\b|ncr|meerut|punjab|\bat tf\b|diwali sale", "NCR"),
    (r"west bengal|\bwb\b|mp_wb|_wb_|darjeeling|alipurduar|kolkata|\bben\b|bengali", "WB"),
    (r"\bhy|hyder", "APTS"), (r"\bap\b|visakha|andhra", "APTS"),
    (r"telang|\bts\b|telugu", "APTS"),
    (r"\btn\b|tamil", "TN"), (r"\bkl\b|kerala|malayalam", "KL"),
    (r"\bkn\b|kar|bengal?ore|belgaum|kannada", "KA"),
    (r"bihar|\bbr\b|mp_br|_br_", "BR"), (r"\bjh\b|jharkhand", "BR"),
    (r"\bhin\b|hindi\b|hindi |hindi", "NCR"),
    (r"\beng\b|english\b| eng | hin ", "NCR"),
]


# ── FA3: bracket by campaign, state by pincode ──────────────────────────
#
# FA3's campaigns are named "North Camp" / "South Camp" and match none of
# the CAMPAIGN_STATE_PATTERNS above, so classify_campaign_state() fell
# through to its `return 'NCR'` default and the whole account reported as
# Delhi NCR -- spend and orders alike. That was a fallback being read as a
# fact: FA3 does not target NCR, it targets a half of the country.
#
# So FA3 is handled differently from every other account:
#   * its campaigns carry a BRACKET (North / South), not a state
#   * its orders take their REAL state from the Shopify pincode
#   * its spend is split across those real states in proportion to the
#     bracket's units in each state, so each state row keeps a usable CPT
#     and the per-state spends still sum to FA3's actual spend
FA3_CM3 = 'FA3'

FA3_BRACKET_PATTERNS = [
    (r'\bnorth\b|\bnth\b|\bn camp\b', 'FA3_N'),
    (r'\bsouth\b|\bsth\b|\bs camp\b', 'FA3_S'),
]

# An FA3 campaign carrying neither marker is NOT guessed into a bracket --
# it gets its own code so it stays visible instead of inflating North.
FA3_BRACKET_FALLBACK = 'FA3_U'

FA3_BRACKETS = ('FA3_N', 'FA3_S', 'FA3_U')

FA3_BRACKET_LABELS = {
    'FA3_N': 'North',
    'FA3_S': 'South',
    'FA3_U': 'Unbracketed',
}

# A bracket code survives as a segment in two cases, and this one label
# has to read correctly for both:
#   * the bracket spent money but had no orders to spread it across
#   * an order in the bracket had a pincode we could not map to a state
# Either way the row means "FA3 money or orders we could not place on the
# map", and it must stay visible: the spend is real and the totals have to
# include it. One label per code also keeps STATE_ABBR invertible, so
# state_summary() can map the row back and never drops it.
FA3_UNMAPPED_LABELS = {
    'FA3_N': 'North (unmapped)',
    'FA3_S': 'South (unmapped)',
    'FA3_U': 'Unbracketed (unmapped)',
}

STATE_LABELS.update(FA3_UNMAPPED_LABELS)

# STATE_ABBR was inverted from STATE_LABELS further up, before the FA3
# labels existed. Rebuild it so state_summary() can map an FA3 no-order
# row back to its code; otherwise the label falls through as its own key,
# lands outside STATE_ORDER, and that bracket's spend disappears from the
# State Summary total instead of being reported.
STATE_ABBR = {v: k for k, v in STATE_LABELS.items()}


# ── Pincode state codes -> the codes the dashboard reports in ───────────
#
# own_group() derives a state from the delivery pincode and distinguishes
# Andhra (AP), Telangana (TS), Hyderabad (HYD) and Jharkhand (JH). The
# rest of the dashboard does not: CAMPAIGN_STATE_PATTERNS folds Andhra,
# Telangana and Hyderabad into the single APTS bucket and Jharkhand into
# BR, and STATE_ORDER lists only APTS and BR.
#
# Leaving the finer codes in place put AP and TS on their own rows beneath
# APTS in State Summary -- the same region counted on three lines instead
# of one. Folding them here keeps one row per reporting region however the
# state was derived, from a campaign name or from a pincode.
STATE_CANONICAL = {
    'AP': 'APTS',
    'TS': 'APTS',
    'HYD': 'APTS',
    'JH': 'BR',
}


def canonical_state(code):
    """The code a state is reported under. Unknown codes pass through."""
    return STATE_CANONICAL.get(code, code)
