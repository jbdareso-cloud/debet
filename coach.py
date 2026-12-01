"""Weekly coach report: Claude explains the week's numbers in plain English (~$0.02 a week).

The CODE does all the maths (reports.weekly + the admin's logged bets); Claude only explains it and gives
1-3 concrete, cautious adjustments. Saved in settings as COACH_<monday> and shown in the Weekly summary.
"""

import json
from datetime import date, datetime, timedelta, timezone

import database as db
import reports
import value_engine as ve
from debate_engine import _chat, summarize_usage

SYSTEM = (
    "You are a calm, honest betting coach. You get one week of verified numbers computed by software. "
    "Explain them in plain, simple English for a bettor in Uganda: what went well, what didn't, and 1-3 "
    "concrete adjustments for next week. Base everything ONLY on the numbers given; say when a sample is too "
    "small to conclude anything. Encourage flat stakes and singles; never encourage chasing losses, bigger "
    "stakes after wins, or accumulators. No predictions. Under 170 words, short paragraphs or bullets."
)


def _bets_summary(monday, sunday):
    admins = db.list_users("admin")
    if not admins:
        return "no bets logged"
    bets = [b for b in db.list_user_bets(admins[0]["id"])
            if monday.isoformat() <= str(b["created_at"])[:10] <= sunday.isoformat()]
    if not bets:
        return "no bets logged this week"
    settled = [b for b in bets if b["status"] in ("WON", "LOST", "VOID")]
    stakes = [b["stake_amount"] for b in bets]
    return json.dumps({"bets": len(bets), "won": sum(b["status"] == "WON" for b in bets),
                       "lost": sum(b["status"] == "LOST" for b in bets),
                       "profit": round(sum(b["net_profit"] or 0 for b in settled), 2),
                       "smallest_stake": min(stakes), "largest_stake": max(stakes),
                       "accumulators": sum(b["bet_type"] != "Single" for b in bets)})


def facts(monday):
    w = reports.weekly(monday)
    d = w["daily"]
    pick = lambda s: {k: s[k] for k in ("tips", "won", "lost", "pending", "profit") if k in s} | {
        "win_rate": round(s["win_rate"], 2) if s.get("win_rate") is not None else None,
        "avg_odds": s.get("avg_odds")}
    return {
        "week": f"{w['monday']} to {w['sunday']}",
        "daily_tips_total_1_unit_each": pick(d["total"]),
        "daily_tips_by_market": [{"market": m["market"], **pick(m)} for m in d["markets"]],
        "red_flag_check": {"no_red_flags": pick(w["checks"]["OK"]), "caution": pick(w["checks"]["CAUTION"])},
        "my_logged_bets": _bets_summary(w["monday"], w["sunday"]),
    }


def write_report(monday):
    """Ask Claude for the week's coaching text and save it. Returns the text."""
    usage = []
    text, _ = _chat(ve.CLAUDE, [{"role": "system", "content": SYSTEM},
                                {"role": "user", "content": "THIS WEEK'S NUMBERS:\n" + json.dumps(facts(monday), indent=1)}],
                    temperature=0.3, max_tokens=700, usage=usage, label="Weekly coach (Claude)")
    db.update_setting(f"COACH_{monday.isoformat()}", text.strip())
    db.record_ai_cost("Weekly coach", (summarize_usage(usage) or {}).get("total_usd"))
    return text.strip()


def run_if_due(today=None, log=print):
    """On or after Monday: write last week's report once (skipped if there were no daily tips)."""
    today = today or datetime.now(timezone(timedelta(hours=3))).date()
    last_monday = today - timedelta(days=today.weekday() + 7)
    if db.get_setting(f"COACH_{last_monday.isoformat()}"):
        return None
    if not reports.weekly(last_monday)["daily"]["total"]["tips"]:
        return None
    text = write_report(last_monday)
    log(f"Weekly coach report written for the week of {last_monday}.")
    return text
