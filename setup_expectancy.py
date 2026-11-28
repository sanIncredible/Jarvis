#!/usr/bin/env python3
"""
setup_expectancy.py
===================
Which setups actually pay? Groups closed trades in trade_log.json by the setup snapshot frozen at entry
(order_engine.capture_entry_context -> trade_post_mortem setup_* fields) and reports per bucket:
trades, win %, avg R, profit factor, avg win / avg loss, expectancy in Rs.

Rows without a valid R base (r_valid False) are excluded from R stats. Rows logged before tagging existed
are counted as "untagged" so the share of measurable trades is visible.

  python setup_expectancy.py                 # console report, all closed trades
  python setup_expectancy.py --days 30       # last 30 days of exits
  python setup_expectancy.py --notify        # post the card to Telegram 'reports'
"""
import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
TRADE_LOG_JSON = BASE_DIR / "trade_log.json"
MIN_N_FOR_VERDICT = 8  # below this, a bucket is shown but not judged


def load_trades(days: Optional[int] = None) -> List[Dict[str, Any]]:
    try:
        rows = json.loads(TRADE_LOG_JSON.read_text(encoding="utf-8"))
    except Exception:
        return []
    rows = rows if isinstance(rows, list) else list(rows.values())
    if days:
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        rows = [r for r in rows if str(r.get("exit_date") or "") >= cutoff]
    return rows


def stats(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    rr = [float(r["realized_r"]) for r in rows if r.get("r_valid", True) and r.get("realized_r") is not None]
    if not rr:
        return None
    wins = [x for x in rr if x > 0]
    losses = [x for x in rr if x <= 0]
    pnl = [float(r.get("pnl_inr") or 0) for r in rows]
    gross_loss = abs(sum(losses))
    return {
        "n": len(rr),
        "win_pct": round(100.0 * len(wins) / len(rr)),
        "avg_r": round(sum(rr) / len(rr), 2),
        "pf": round(sum(wins) / gross_loss, 2) if gross_loss > 0 else None,
        "avg_win_r": round(sum(wins) / len(wins), 2) if wins else 0.0,
        "avg_loss_r": round(sum(losses) / len(losses), 2) if losses else 0.0,
        "pnl_inr": round(sum(pnl)),
        "exp_inr": round(sum(pnl) / len(pnl)) if pnl else 0,
    }


def _verdict(s: Dict[str, Any]) -> str:
    if s["n"] < MIN_N_FOR_VERDICT:
        return "too few"
    if s["avg_r"] >= 0.3:
        return "EDGE"
    if s["avg_r"] <= -0.2:
        return "BLEEDING"
    return "flat"


def build_report(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    tagged = [r for r in rows if r.get("setup_tagged")]
    dims = {
        "source": lambda r: r.get("setup_source") or "?",
        "each_list": None,  # multi-membership: a trade counts once in every list it was on
        "confluence": lambda r: f"{len(r.get('setup_sources') or [])} lists" if r.get("setup_in_candidates") else "off-list",
        "regime": lambda r: r.get("regime_at_entry") or "?",
        "tier": lambda r: r.get("setup_tier") or "?",
        "grade": lambda r: r.get("setup_grade") or "?",
        "mode": lambda r: r.get("entry_mode") or "?",
        "ipo_setup": lambda r: r.get("setup_ipo") or "-",
    }
    out = {"total": len(rows), "tagged": len(tagged), "overall": stats(rows), "overall_tagged": stats(tagged), "by": {}}
    for name, key in dims.items():
        groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for r in tagged:
            if name == "each_list":
                for s in (r.get("setup_sources") or ["off_list"]):
                    groups[s].append(r)
            else:
                groups[key(r)].append(r)
        table = []
        for k, g in groups.items():
            s = stats(g)
            if s:
                table.append({"bucket": k, **s, "verdict": _verdict(s)})
        table.sort(key=lambda x: (-x["n"], -x["avg_r"]))
        out["by"][name] = table
    return out


def format_console(rep: Dict[str, Any]) -> str:
    L = [f"Closed trades: {rep['total']} | tagged with setup: {rep['tagged']}"]
    o = rep.get("overall")
    if o:
        L.append(f"ALL      n={o['n']} win={o['win_pct']}% avgR={o['avg_r']} PF={o['pf']} pnl=Rs{o['pnl_inr']:,}")
    if not rep["tagged"]:
        L.append("No tagged trades yet - tags start with fills after this deploy.")
        return "\n".join(L)
    hdr = f"  {'bucket':<22}{'n':>4}{'win%':>6}{'avgR':>7}{'PF':>6}{'avgW':>6}{'avgL':>7}{'Rs/trade':>10}  verdict"
    for dim, table in rep["by"].items():
        if not table:
            continue
        L.append(f"\n[{dim}]\n{hdr}")
        for t in table:
            pf = "-" if t["pf"] is None else t["pf"]
            L.append(f"  {str(t['bucket'])[:22]:<22}{t['n']:>4}{t['win_pct']:>6}{t['avg_r']:>7}{pf!s:>6}"
                     f"{t['avg_win_r']:>6}{t['avg_loss_r']:>7}{t['exp_inr']:>10,}  {t['verdict']}")
    return "\n".join(L)


def format_telegram(rep: Dict[str, Any], days: Optional[int]) -> str:
    span = f"last {days}d" if days else "all time"
    L = ["📊 <b>SETUP EXPECTANCY</b> (" + span + ")", "━━━━━━━━━━━━━━━━━━━━━━",
         f"Trades: {rep['total']} • tagged: {rep['tagged']}"]
    o = rep.get("overall")
    if o:
        L.append(f"All: win {o['win_pct']}% • avg {o['avg_r']}R • PF {o['pf']} • ₹{o['pnl_inr']:,}")
    icon = {"EDGE": "🟢", "BLEEDING": "🔴", "flat": "⚪", "too few": "▫️"}
    for dim, title in (("each_list", "By scanner list"), ("regime", "By regime at entry"), ("confluence", "By confluence")):
        table = rep["by"].get(dim) or []
        if table:
            L.append(f"\n<b>{title}</b>")
            for t in table[:6]:
                L.append(f"{icon[t['verdict']]} {t['bucket']}: n={t['n']} • {t['win_pct']}% • {t['avg_r']}R • ₹{t['exp_inr']:,}/trade")
    if not rep["tagged"]:
        L.append("\n<i>No tagged trades yet — tagging starts with new fills.</i>")
    L.append(f"\n<i>Verdict needs ≥{MIN_N_FOR_VERDICT} trades per bucket.</i>")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description="Per-setup expectancy from trade_log.json")
    ap.add_argument("--days", type=int, default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--notify", action="store_true")
    a = ap.parse_args()
    rep = build_report(load_trades(a.days))
    if a.json:
        print(json.dumps(rep, indent=2))
    else:
        print(format_console(rep))
    if a.notify:
        try:
            from telegram_bot import send_topic_alert
            send_topic_alert("reports", format_telegram(rep, a.days))
        except Exception as e:
            print(f"Telegram notification error: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
