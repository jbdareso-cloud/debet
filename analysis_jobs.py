"""Run a batch of tip checks in the background so it survives a locked phone, a closed tab or a refresh.

Each tip gets a red-flag check and a match summary (tip_check.py): research, Grok's scan, Claude's review.
The page only starts the job and then reads its progress from the database; each tip is saved the moment
its check finishes. (The old prediction engine - probabilities, Platinum/Gold/Silver - is no longer run.)
"""

import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

import database as db
import tip_check as tc
from debate_engine import parse_tip

WORKERS = 2  # more parallel calls trigger OpenRouter "402 ... in-flight requests" errors
CLIENT_TIPS_PAUSED = False  # True shows clients a 'paused' notice and publishes nothing


def publish_client_days(tip_ids):
    """After each check run: rebuild and publish the client tiers for the days checked - the clear (no red
    flag) tips, safest first, as Platinum / Gold / Silver. Flagged tips are never published."""
    if CLIENT_TIPS_PAUSED:
        return
    import client_tiers as ct  # here, to keep this module light for the scheduled run
    days = {str(t.get("match_date"))[:10] for t in (db.get_tip(i) for i in tip_ids) if t and t.get("match_date")}
    for day in sorted(days):
        try:
            data = ct.build_day(day, checks_only=True)
            if data:
                db.save_client_day(day, data, publish=True)
            elif (db.get_client_day(day) or {}).get("published_at"):  # nothing clear any more: take it down
                db.save_client_day(day, {"day": day, "acca": None, "mode": "checks", "platinum": None,
                                         "gold": None, "silver": None}, publish=False)
        except Exception as exc:  # publishing must never break the checks themselves
            print(f"[DeBet] publishing tiers for {day} failed: {exc}", flush=True)


def start(entries, notes, default_date):
    """entries: [{"line", "group", "slot_number"}]. Returns the job id; work continues in a thread."""
    job_id = db.create_job(len(entries))
    threading.Thread(target=_run, args=(job_id, entries, notes, default_date), daemon=True,
                     name=f"debet-job-{job_id}").start()
    return job_id


def run_now(entries, notes, default_date):
    """Same as start(), but waits for the job to finish (for the scheduled daily run). Returns the job id."""
    job_id = db.create_job(len(entries))
    _run(job_id, entries, notes, default_date)
    return job_id


def _save(entry, result, error, default_date):
    tip = parse_tip(entry["line"])
    db.delete_failed_duplicates(tip["match_name"], tip["market"])
    cost = ((result or {}).get("cost") or {}).get("total_usd") if result else None
    if result:
        fields = tc.tip_fields(result, entry["group"], entry["slot_number"], default_date)
    else:
        fields = {"match_name": tip["match_name"], "user_proposed_tip": tip["market"], "odds": tip["odds"],
                  "tip_group": entry["group"], "slot_number": entry["slot_number"], "match_date": default_date,
                  "full_debate_log": f"Check failed: {error}"}
    fields["ai_cost"] = cost
    saved = db.save_tip(**fields)
    db.record_ai_cost("Tip check", cost)
    return saved["id"], cost or 0


def _run(job_id, entries, notes, default_date):
    tip_ids, total_cost, verdicts = [], 0.0, []
    try:
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(tc.check_tip, e["line"], notes, default_date): e for e in entries}
            for done, fut in enumerate(as_completed(futures), 1):
                entry = futures[fut]
                result, error = None, None
                try:
                    result = fut.result()
                    verdicts.append(result["verdict"])
                except Exception as exc:  # one bad tip must not stop the batch
                    error = str(exc)
                    cost = (getattr(exc, "debate_cost", None) or {}).get("total_usd")
                    db.record_ai_cost("Tip check (failed)", cost)
                    total_cost += cost or 0
                try:
                    tid, cost = _save(entry, result, error, default_date)
                    tip_ids.append(tid)
                    total_cost += cost
                except Exception as exc:
                    print(f"[DeBet job {job_id}] saving {entry['line']!r} failed: {exc}", flush=True)
                db.update_job(job_id, done=done, tip_ids=tip_ids, cost_usd=round(total_cost, 4),
                              message=f"Checked {done} of {len(entries)}...")
        ok, caution, no_data = verdicts.count("OK"), verdicts.count("CAUTION"), verdicts.count("NO DATA")
        failed = len(entries) - len(verdicts)
        message = (f"Checked {len(verdicts)} tip(s): {ok} green light, {caution} caution, {no_data} no data"
                   + (f", {failed} failed" if failed else "") + ".")
        db.update_job(job_id, status="done", message=message, cost_usd=round(total_cost, 4))
        publish_client_days(tip_ids)
    except Exception as exc:
        traceback.print_exc()
        db.update_job(job_id, status="failed", message=f"Check stopped: {exc}", tip_ids=tip_ids,
                      cost_usd=round(total_cost, 4))
