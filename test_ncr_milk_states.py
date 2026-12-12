"""Guards for NCR sub-region campaigns ("MT NCR UP", "MT NCR HR").

Run with:  python test_ncr_milk_states.py

No test framework on purpose -- same reasoning as test_fa3_states.py.

Why this guard exists
---------------------
CAMPAIGN_STATE_PATTERNS is first-match-wins and tests UP before NCR, so
"MT NCR UP Camp 1" matched \bup\b and its spend was filed under Uttar
Pradesh. The orders those campaigns produce are already moved into NCR by
NCR_UP_DISTRICTS, so Delhi NCR was credited with revenue it had not paid
for while UP carried spend that earned nothing. Measured against live
campaign names on 2026-12-08: 8 Milk Tea campaigns across all six CM3
accounts, Rs 5,711.23 of spend over seven days.

"MT NCR HR" was already landing on NCR, but only because the pattern list
has no Haryana rule -- it fell through to the `ncr` alternative. That is an
accident, not a decision, so test_hr_survives_a_haryana_pattern() pins it.

The rule WAS Milk Tea only, and Arjuna Tea kept the old behaviour. That
split ended on 2026-12-12: a campaign naming Delhi or NCR is a Delhi buy
whatever it sells, so "NCR UP Camp 1 IG6 ABO F" on Jaadu Diet now reports
NCR like its Milk Tea namesakes. The same change moved 26 Arjuna Tea
"Delhi-UP" / "Delhi (UP)" campaigns out of UP, Rs 3,445 of weekly spend,
whose orders had always been counted in NCR by shipping pincode.

Every campaign name below is real, taken from the live accounts.
"""

import re
import sys

import config
from cm3_engine import classify_campaign_state, campaign_segment

FAILS = []


def check(name, got, exp):
    ok = got == exp
    print(f"  {'ok  ' if ok else 'FAIL'} {name:50} {got!r:>7} vs {exp!r}")
    if not ok:
        FAILS.append(name)


# (campaign name, expected state) -- the 19 live names carrying "NCR"
MILK_NCR_UP = [
    'NCR UP MT IG5 Camp 1 ABO F',          # DBC 2
    'MT NCR UP Camp 1 IG8 ABO L',          # DBC 2
    'NCR UP MT Camp1 IG 8 ABO  F',         # FA2
    'MT NCR UP Camp 1 IG6 ABO L',          # MA3 / FA1
    'MT NCR UP Camp 1 IG3 ABO L',          # Jaadu Diet / Dr Bimal's
    'MT NCR UP Camp 1 IG5 ABO L',          # FA2
]
MILK_NCR_HR = [
    'MT NCR HR Camp 1 IG3 ABO L',          # Dr Bimal's
    'MT NCR HR Camp 1 IG5 ABO L',          # FA2
    'MT NCR HR Camp 1 IG6 ABO L',          # DBC 2 / FA1
    'MT NCR HR Camp 1 IG7 ABO L',          # MA3
    'NCR HR MT Camp 1 IG6 ABO',            # Jaadu Diet
    'NCR HR MT Camp1 IG 8 ABO  F',         # FA2
    'NCR HR MT IG5 Camp 1 ABO',            # DBC 2
]
MILK_PLAIN_NCR = [
    'DELHI (NCR) MT Camp 1 IG5 CPT',       # Jaadu Diet
    'DELHI NCR MT Camp 1 IG8 ABO',         # Dr Bimal's
]


def test_milk_ncr_campaigns_report_ncr():
    print("Milk Tea campaigns named for an NCR sub-region -> NCR")
    for nm in MILK_NCR_UP + MILK_NCR_HR + MILK_PLAIN_NCR:
        check(nm, classify_campaign_state(nm), 'NCR')


def test_arjuna_ncr_up_now_reports_ncr():
    print("Arjuna Tea follows the same rule as Milk Tea")
    # Jaadu Diet. This used to assert UP, deliberately -- the NCR rule was
    # scoped to Milk Tea when it was written. Mohit's call on 2026-12-12
    # was that "NCR UP" means the NCR districts of UP whatever the
    # product, which is also where own_group() has always put the orders.
    check('NCR UP Camp 1 IG6 ABO F',
          classify_campaign_state('NCR UP Camp 1 IG6 ABO F'), 'NCR')


def test_arjuna_delhi_beats_up():
    print("A Delhi campaign is a Delhi buy, even when the name says UP too")
    # All real, all Arjuna Tea, all previously filed under UP because
    # CAMPAIGN_STATE_PATTERNS is first-match-wins and tests up before
    # delhi. 26 campaigns, Rs 3,445 over seven days on 2026-12-12.
    for nm in ('AT Delhi-UP Camp 1 16 ABO',
               'AT Delhi (UP) Camp 71 IG 16 CPT',
               'AT DELHI (UP) Camp 2 IG 3D ABO',
               'AT Delhi - UP  State Camp 62 IG 3D Arjuna Tea CPT ABO',
               'AT Delhi(hr+up) Camp 1 16+18 CBO',
               'Delhi UP Camp 11 ABO IG 6 CPT',
               'Delhi (UP) Camp 23  Static ABO 16'):
        check(nm, classify_campaign_state(nm), 'NCR')


def test_ncr_needs_a_word_boundary():
    print("'ncr' must not match inside an ordinary word")
    # The pattern was an unanchored `ncr`, which matches the "ncr" inside
    # "Increase". This real campaign only escaped being filed as Delhi
    # because MH is tested earlier in the list; a campaign saying
    # "increase" with no earlier state match would have landed in Delhi
    # with nothing to show it had.
    check('MH State Camp 4 IG5+18 Arjuna Tea 1-1-1 No Budget Increase',
          classify_campaign_state(
              'MH State Camp 4 IG5+18 Arjuna Tea 1-1-1 No Budget Increase'),
          'MH')
    check('AT Increase Reach Camp 1',
          classify_campaign_state('AT Increase Reach Camp 1'), 'NCR')


def test_hr_survives_a_haryana_pattern():
    print("NCR HR is correct by rule, not by a missing Haryana pattern")
    original = config.CAMPAIGN_STATE_PATTERNS
    patched = [(r'\bhr\b|haryana|gurgaon|gurugram', 'HR')] + list(original)
    try:
        config.CAMPAIGN_STATE_PATTERNS[:] = patched
        for nm in MILK_NCR_HR:
            check(nm + ' (+HR rule)', classify_campaign_state(nm), 'NCR')
        # ...and a non-NCR Haryana campaign would correctly take the new rule
        check('MT Haryana Camp 1',
              classify_campaign_state('MT Haryana Camp 1'), 'HR')
    finally:
        config.CAMPAIGN_STATE_PATTERNS[:] = original


def test_non_ncr_campaigns_are_untouched():
    print("Campaigns without NCR in the name are unaffected")
    for nm, exp in [
        ('MT Uttar Pradesh Camp 1 IG8 ABO', 'UP'),
        ('MT MH Camp 1 IG8 ABO', 'MH'),
        ('MH (MAIN) MT IG8 CAMP 1 ABO F 1.1.1', 'MH'),
        ('MT DELHI Camp 1 IG3 ABO L', 'NCR'),
        ('MT WB Camp 1 IG5 ABO', 'WB'),
        ('MT TN Camp 1 IG5 ABO', 'TN'),
    ]:
        check(nm, classify_campaign_state(nm), exp)


def test_fa3_still_files_by_bracket():
    print("FA3 is filed by bracket, and the NCR override must not intercept")
    # FA3 goes through classify_fa3_bracket, never the state path. A name
    # carrying both "MT" and "NCR" must still come back as a bracket.
    check('MT NCR UP North Camp',
          campaign_segment(config.FA3_CM3, 'MT NCR UP North Camp'), 'FA3_N')
    check('MT NCR UP South Camp',
          campaign_segment(config.FA3_CM3, 'MT NCR UP South Camp'), 'FA3_S')


def main():
    for fn in (test_milk_ncr_campaigns_report_ncr,
               test_arjuna_ncr_up_now_reports_ncr,
        test_arjuna_delhi_beats_up,
        test_ncr_needs_a_word_boundary,
               test_hr_survives_a_haryana_pattern,
               test_non_ncr_campaigns_are_untouched,
               test_fa3_still_files_by_bracket):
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
