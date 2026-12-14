"""
Nightly settle: re-run the engine for the days that have just closed.

Run as a Cloud Run Job, not an HTTP request. A full engine pass fetches
Meta and Shopify for every account and takes minutes; behind a request it
would be racing a timeout for no reason, and a job also retries cleanly
on its own.

Why it exists: cm3_daily is written whenever somebody views a date, so a
day is only as current as the last time a person happened to look at it.
Today is effectively live because the dashboard is always open, but a
closed day could keep whatever snapshot it had when it was last opened --
and orders go on settling for a while after midnight. This makes
"yesterday is correct" true without anyone having to click.

    DAYS=2   how many closed days to re-settle, ending yesterday.
             Two by default: yesterday, and the day before it, which is
             usually long settled and acts as a cheap check that nothing
             drifted.
"""

import os
import sys
import traceback
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def main():
    days = max(1, min(int(os.getenv('DAYS', '2')), 14))
    today = datetime.now(IST).date()
    targets = [(today - timedelta(days=n)).strftime('%Y-%m-%d')
               for n in range(1, days + 1)]

    print(f"[settle] IST now {datetime.now(IST):%Y-%m-%d %H:%M:%S}")
    print(f"[settle] re-settling {len(targets)} closed day(s): "
          f"{', '.join(targets)}")

    # Imported here rather than at module load so a configuration problem
    # is reported by this script's own logging, not as an import crash.
    from app import _run_cm3
    import cm3_live as L

    ok, failed = [], []
    for ds in targets:
        try:
            print(f"[settle] {ds}: running engine...")
            data = _run_cm3(ds)
            res = L.write_day(ds, data, log=print)
            n = res.get('written', 0)
            per = res.get('per_product', {})
            print(f"[settle] {ds}: {n} rows ("
                  + ", ".join(f"{p} {c}" for p, c in per.items()) + ")")
            ok.append(ds)
        except Exception as e:
            # One bad day must not cost the others. Meta rate limits and
            # Shopify 429s are both transient and both have happened here.
            failed.append(ds)
            print(f"[settle] {ds}: FAILED {e}")
            traceback.print_exc()

    print(f"[settle] done: {len(ok)} settled, {len(failed)} failed")
    if failed:
        print(f"[settle] failed days: {', '.join(failed)}")
    # Non-zero only when nothing at all got through, so Cloud Run retries
    # a total outage but does not retry a run that mostly worked.
    return 1 if (failed and not ok) else 0


if __name__ == '__main__':
    sys.exit(main())
