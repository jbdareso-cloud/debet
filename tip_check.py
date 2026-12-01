"""Red-flag check + match summary for one tip - the AIs do what they're good at, not predicting winners.

  Research   - verified stats (API-Football if available, football-data.co.uk) + Sonar web brief
  Grok       - scans the research for concrete reasons the tip could fail (each with its source)
  Claude     - checks every flag against the research (drops anything unsupported), decides
               OK (no red flags) / CAUTION, and writes a 3-4 line plain-English summary of the match
No probabilities, no picks. Whether flags help is measured in the weekly summary (OK vs CAUTION tips).
"""

import json
import re
from datetime import datetime, timezone

import value_engine as ve
from debate_engine import _chat, _parse_json_object, parse_tip, summarize_usage

SCAN_SYSTEM = (
    "You check football betting tips for red flags. A red flag is a CONCRETE, sourced reason this specific "
    "tip could fail: a key player confirmed injured or suspended, heavy rotation expected (e.g. before a "
    "European game), a team with nothing to play for, a new manager or turmoil, long travel or a congested "
    "schedule, or statistics in the research that clearly contradict the tip (e.g. 'Over 2.5' when both "
    "teams' recent games are low-scoring). Ordinary uncertainty is NOT a red flag. Only use facts in the "
    "research; never invent. Reply with JSON only."
)
SCAN_USER = """Tip: {match} - {market}{odds}
Match date: {match_date}

RESEARCH:
{brief}

Return exactly: {{"flags": [{{"issue": "<one sentence>", "evidence": "<the fact from the research>", "source": "<where it came from: TEAM STATS / MATCH DATA / the site and date in the web brief>"}}]}}
Return an empty list if there are no concrete red flags."""

REVIEW_SYSTEM = (
    "You are the final reviewer of football betting-tip red flags. Keep a flag only if the research clearly "
    "supports it with a concrete fact AND it matters for this specific market; drop anything vague, "
    "unsourced or not in the research. Then write a short, plain-English match summary for the bettor. "
    "Never predict the result or give percentages. Reply with JSON only."
)
REVIEW_USER = """Tip: {match} - {market}{odds}

RESEARCH:
{brief}

FLAGS RAISED BY THE FIRST CHECKER:
{flags}

Return exactly:
{{"flags": [{{"issue": "<one sentence>", "source": "<source>"}}],
 "verdict": "OK" or "CAUTION",
 "summary": ["<3-4 short lines: form, key numbers, anything important for this tip>"]}}
Use CAUTION only if at least one kept flag is serious for this market."""

MAX_TOKENS = 900


def _clean(items, keys, limit=4):
    out = []
    for f in items if isinstance(items, list) else []:
        if isinstance(f, dict) and str(f.get("issue") or "").strip():
            out.append({k: re.sub(r"\s+", " ", str(f.get(k) or "")).strip()[:240] for k in keys})
    return out[:limit]


def _ask(models, label, system, user, usage):
    text, model = _chat(models, [{"role": "system", "content": system}, {"role": "user", "content": user}],
                        temperature=0.1, max_tokens=MAX_TOKENS, usage=usage, label=label)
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
        odds = f" @ {tip['odds']:.2f}" if tip.get("odds") else ""
        common = {"match": tip["match_name"], "market": tip["market"], "odds": odds, "brief": brief}
        scan, grok_model = _ask(ve.GROK, "Red-flag scan (Grok)", SCAN_SYSTEM,
                                SCAN_USER.format(match_date=g["match_date"] or "unknown", **common), usage)
        grok_flags = _clean(scan.get("flags"), ("issue", "evidence", "source"))
        listed = "\n".join(f"- {f['issue']} (evidence: {f['evidence']}; source: {f['source']})" for f in grok_flags) or "(none)"
        review, claude_model = _ask(ve.CLAUDE, "Red-flag review (Claude)", REVIEW_SYSTEM,
                                    REVIEW_USER.format(flags=listed, **common), usage)
    except Exception as exc:
        exc.debate_cost = summarize_usage(usage)
        raise
    flags = _clean(review.get("flags"), ("issue", "source"))
    verdict = "CAUTION" if str(review.get("verdict")).upper().startswith("CAUTION") and flags else "OK"
    summary = [re.sub(r"\s+", " ", str(s)).strip() for s in (review.get("summary") or []) if str(s).strip()][:4]
    return {**tip, "match_date": g["match_date"], "date_warning": g["date_warning"],
            "competition": g["meta"].get("competition") or None, "brief": g["brief"], "brief_model": g["brief_model"],
            "grok_flags": grok_flags, "grok_model": grok_model, "claude_model": claude_model,
            "flags": flags, "verdict": verdict, "summary": summary, "cost": summarize_usage(usage),
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def tip_fields(r, group, slot, default_date=None):
    """Keyword args for database.save_tip from a check_tip() result."""
    flags_txt = "; ".join(f"{f['issue']} [{f['source']}]" for f in r["flags"]) or None
    grok_txt = "\n".join(f"- {f['issue']} | {f['evidence']} | {f['source']}" for f in r["grok_flags"]) or "(none)"
    log = (f"=== RESEARCH ({r['brief_model']}) ===\n{r['brief']}\n\n"
           f"=== RED-FLAG SCAN ({r['grok_model']}) ===\n{grok_txt}\n\n"
           f"=== REVIEW ({r['claude_model']}) - {r['verdict']} ===\n"
           + ("Kept flags:\n" + "\n".join(f"- {f['issue']} [{f['source']}]" for f in r["flags"]) if r["flags"]
              else "No red flags kept.")
           + "\n\nSummary:\n" + "\n".join(f"- {s}" for s in r["summary"]))
    return {"match_name": r["match_name"], "user_proposed_tip": r["market"], "odds": r["odds"],
            "match_date": r.get("match_date") or default_date, "competition": r.get("competition"),
            "tip_group": group, "slot_number": slot, "decision": r["verdict"],
            "ai_verdict": "PLAY AS IS" if r["verdict"] == "OK" else "PLAY REDUCED STAKE",
            "risk_factor": flags_txt, "edge_summary": json.dumps(r["summary"]), "full_debate_log": log}
