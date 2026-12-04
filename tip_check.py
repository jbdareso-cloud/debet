"""Football check for one tip - the AIs judge the facts, never guess, never just read the odds.

  Research   - verified stats (API-Football if available, football-data.co.uk: table position, form,
               home/away records, goals, shots, head-to-head) + Sonar web brief (injuries, suspensions,
               news, motivation - each with source and date)
  Grok       - goes through six factors (position, form, home/away, injuries & suspensions, news, need /
               motivation) and lists red flags with their source
  Claude     - verifies Grok's points against the research (drops anything unsupported), rates how well
               the FACTS support the tip (support 1-5, from the six factors), and gives one verdict:
               OK (green light) / CAUTION (red flag or weak support) / NO DATA (not enough research)
No probabilities. The odds are never used to judge a tip. Without enough research the answer is NO DATA.
"""

import json
import re
from datetime import datetime, timezone

import value_engine as ve
from debate_engine import _chat, _parse_json_object, parse_tip, summarize_usage

FACTORS = ("position", "form", "home_away", "injuries", "news", "need")
FACTOR_HELP = ("position = league table gap; form = last results and goals; home_away = home team's home record "
               "and away team's away record; injuries = confirmed injuries/suspensions; news = rotation, new "
               "manager, travel, schedule; need = what each team has to play for (title, Europe, relegation, "
               "nothing)")

SCAN_SYSTEM = (
    "You are a football analyst checking a betting tip against the facts. Go through six factors: "
    + FACTOR_HELP + ". For each factor say whether the RESEARCH supports the tip, works against it, or has "
    "no information. A red flag is a concrete, sourced fact that works against this specific tip (e.g. the "
    "tipped team's top scorer confirmed out, heavy rotation before a European game, 'Over 2.5' when both "
    "teams' recent games are low-scoring). Use ONLY facts in the research - if a factor isn't covered, say "
    "'no info'; never fill gaps from memory or guess. Ignore the odds: they are not evidence. JSON only."
)
SCAN_USER = """Tip: {match} - {market}
Match date: {match_date}

RESEARCH:
{brief}

Return exactly:
{{"factors": {{"position": "<for / against / no info: the fact>", "form": "...", "home_away": "...", "injuries": "...", "news": "...", "need": "..."}},
 "flags": [{{"issue": "<one sentence>", "evidence": "<the fact from the research>", "source": "<TEAM STATS / MATCH DATA / the site and date in the web brief>"}}]}}"""

REVIEW_SYSTEM = (
    "You are the senior reviewer. Check the first analyst's factors and red flags against the RESEARCH: keep "
    "only what the research clearly states (with its source), drop anything unsupported or guessed. Then:\n"
    "- data: GOOD (verified stats for both teams AND sourced team news), LIMITED (one of the two), NONE "
    "(no stats and no sourced facts).\n"
    "- support 1-5: how strongly the FACTS back this tip across the six factors (5 = clear table gap, form, "
    "home/away record and team news all point the same way; 3 = mixed; 1 = facts mostly against). The odds "
    "are NOT evidence - never use them.\n"
    "- verdict: NO DATA if data is NONE (never guess); CAUTION if you keep ANY red flag or support is 1-2; "
    "otherwise OK (green light). Keep a flag only if it is a real, sourced fact against this tip.\n"
    "Write 3-4 short plain-English summary lines with the key facts. No predictions or percentages. JSON only."
)
REVIEW_USER = """Tip: {match} - {market}

RESEARCH:
{brief}

FIRST ANALYST'S FACTORS:
{factors}

FIRST ANALYST'S RED FLAGS:
{flags}

Return exactly:
{{"data": "GOOD" or "LIMITED" or "NONE",
 "support": 1-5,
 "flags": [{{"issue": "<one sentence>", "source": "<source>"}}],
 "verdict": "OK" or "CAUTION" or "NO DATA",
 "summary": ["<3-4 short lines: table, form, home/away, injuries/news, need>"]}}"""

MAX_TOKENS = 2000  # only a ceiling (billed on what is used); 900 cut replies off before the JSON was finished
JSON_ONLY = ("\n\nDo any checking silently. Reply with the JSON object and nothing else: no working, no notes, "
             "no headings. The first character of your reply must be { and the last must be }.")


def _clean(items, keys, limit=4):
    out = []
    for f in items if isinstance(items, list) else []:
        if isinstance(f, dict) and str(f.get("issue") or "").strip():
            out.append({k: re.sub(r"\s+", " ", str(f.get(k) or "")).strip()[:240] for k in keys})
    return out[:limit]


def _ask(models, label, system, user, usage):
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user + JSON_ONLY}]
    text, model = _chat(models, messages, temperature=0.1, max_tokens=MAX_TOKENS, usage=usage, label=label)
    raw = _parse_json_object(text)
    if raw is None:  # wrote its working instead: ask once for just the answer, so the paid research isn't lost
        messages += [{"role": "assistant", "content": text},
                     {"role": "user", "content": "Now give only the final JSON object in the format asked for." + JSON_ONLY}]
        text, model = _chat(models, messages, temperature=0.1, max_tokens=MAX_TOKENS, usage=usage,
                            label=f"{label} retry")
        raw = _parse_json_object(text)
    if raw is None:
        raise RuntimeError(f"{label} did not return JSON: {text[:160]!r}")
    return raw, model


def check_tip(tip_text, extra_notes="", default_match_date=None):
    """Research + Grok scan + Claude review for one tip. Returns a result dict (see tip_fields)."""
    usage = []
    try:
        tip = parse_tip(tip_text)
        g = ve.gather(tip, default_match_date, usage)
        brief = g["brief"] + (f"\n\nBETTOR'S NOTES: {extra_notes.strip()}" if extra_notes and extra_notes.strip() else "")
        common = {"match": tip["match_name"], "market": tip["market"], "brief": brief}  # odds deliberately left out
        scan, grok_model = _ask(ve.GROK, "Football check (Grok)", SCAN_SYSTEM,
                                SCAN_USER.format(match_date=g["match_date"] or "unknown", **common), usage)
        grok_flags = _clean(scan.get("flags"), ("issue", "evidence", "source"))
        raw_factors = scan.get("factors") if isinstance(scan.get("factors"), dict) else {}
        factors = {k: re.sub(r"\s+", " ", str(raw_factors.get(k) or "no info")).strip()[:200] for k in FACTORS}
        listed = "\n".join(f"- {f['issue']} (evidence: {f['evidence']}; source: {f['source']})" for f in grok_flags) or "(none)"
        review, claude_model = _ask(ve.CLAUDE, "Senior review (Claude)", REVIEW_SYSTEM,
                                    REVIEW_USER.format(flags=listed, factors=json.dumps(factors, indent=1), **common),
                                    usage)
    except Exception as exc:
        exc.debate_cost = summarize_usage(usage)
        raise
    flags = _clean(review.get("flags"), ("issue", "source"))
    data = str(review.get("data") or "NONE").upper()
    try:
        support = max(1, min(5, int(review.get("support"))))
    except (TypeError, ValueError):
        support = None
    has_stats = "TEAM STATS (" in g["brief"] or "MATCH DATA (verified" in g["brief"]
    claude_says = str(review.get("verdict") or "").upper()
    # Never a green light without research: no verified stats and no more than scraps of news = NO DATA.
    if data == "NONE" or (not has_stats and data != "GOOD") or support is None or claude_says.startswith("NO"):
        verdict = "NO DATA"
    elif flags or support <= 2:  # your rule: any kept red flag means the tip is not sent
        verdict = "CAUTION"
    else:
        verdict = "OK"
    summary = [re.sub(r"\s+", " ", str(s)).strip() for s in (review.get("summary") or []) if str(s).strip()][:4]
    return {**tip, "match_date": g["match_date"], "date_warning": g["date_warning"],
            "competition": g["meta"].get("competition") or None, "brief": g["brief"], "brief_model": g["brief_model"],
            "grok_flags": grok_flags, "factors": factors, "grok_model": grok_model, "claude_model": claude_model,
            "flags": flags, "data": data, "support": support, "verdict": verdict, "summary": summary,
            "cost": summarize_usage(usage), "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def tip_fields(r, group, slot, default_date=None):
    """Keyword args for database.save_tip from a check_tip() result."""
    flags_txt = "; ".join(f"{f['issue']} [{f['source']}]" for f in r["flags"]) or None
    grok_txt = "\n".join(f"- {f['issue']} | {f['evidence']} | {f['source']}" for f in r["grok_flags"]) or "(none)"
    factors_txt = "\n".join(f"- {k}: {v}" for k, v in r["factors"].items())
    log = (f"=== RESEARCH ({r['brief_model']}) ===\n{r['brief']}\n\n"
           f"=== FOOTBALL CHECK ({r['grok_model']}) ===\nFactors:\n{factors_txt}\nRed flags:\n{grok_txt}\n\n"
           f"=== SENIOR REVIEW ({r['claude_model']}) - {r['verdict']} · data {r['data']} · support "
           f"{r['support'] or '-'}/5 ===\n"
           + ("Kept flags:\n" + "\n".join(f"- {f['issue']} [{f['source']}]" for f in r["flags"]) if r["flags"]
              else "No red flags kept.")
           + "\n\nSummary:\n" + "\n".join(f"- {s}" for s in r["summary"]))
    return {"match_name": r["match_name"], "user_proposed_tip": r["market"], "odds": r["odds"],
            "match_date": r.get("match_date") or default_date, "competition": r.get("competition"),
            "tip_group": group, "slot_number": slot, "decision": r["verdict"],
            "ai_verdict": {"OK": "PLAY AS IS", "CAUTION": "PLAY REDUCED STAKE"}.get(r["verdict"], "AVOID"),
            "confidence_score": r["support"], "risk_factor": flags_txt, "edge_summary": json.dumps(r["summary"]),
            "full_debate_log": log}
