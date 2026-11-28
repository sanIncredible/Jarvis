"""
Setup tagging: entry context frozen at fill -> trade_log setup_* fields -> setup_expectancy buckets.
Runs entirely in a temp dir; no broker, Telegram or live-file I/O.
"""
import sys, json, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import order_engine as oe
import trade_post_mortem as tpm
import setup_expectancy as se

fails = []
def check(n, c, x=""):
    print(("PASS " if c else "FAIL ") + n + (f"  [{x}]" if (x and not c) else ""))
    if not c: fails.append(n)

tmp = Path(tempfile.mkdtemp(prefix="setuptag_"))
oe.SCRIPT_DIR = tmp
oe.ORDERS_LOG_FILE = tmp / "orders_log.json"
(tmp / "orders_log.json").write_text("[]", encoding="utf-8")
tpm.TRADE_LOG_JSON = tmp / "tl.json"; tpm.TRADE_LOG_CSV = tmp / "tl.csv"
tpm.TRACKED_HOLDINGS_FILE = tmp / "tracked_holdings.json"
oe.load_config = lambda: {}
oe.load_market_regime = lambda: {"state_code": "SELECTIVE", "swing_allocation_pct": 50}
oe._journal_open_stop = lambda s: 0.0
oe.clear_exit_marker = lambda s: None
(tmp / "candidates_merged.json").write_text(json.dumps({"as_of": "28 Nov", "candidates": [
    {"symbol": "AAA", "source": "eod", "sources": ["nr90", "eod"], "tier": "TIER 1B", "grade": "A",
     "total_score": 178.3, "rs_rating": 93, "proj_rvol": 0.8, "flags": ["👑 52W High"], "atr14": 4.2},
    {"symbol": "IPOX", "source": "ipo", "sources": ["ipo"], "ipo_setup": "LDH_BREAK", "grade": "B"}]}), encoding="utf-8")

# 1. capture_entry_context
c = oe.capture_entry_context("aaa", mode_label="AGG")
check("ctx in_candidates", c["in_candidates"] is True)
check("ctx sources sorted", c["sources"] == ["eod", "nr90"], c.get("sources"))
check("ctx regime", c["regime"] == "SELECTIVE")
check("ctx mode", c["entry_mode"] == "AGG")
off = oe.capture_entry_context("ZZZ")
check("off-list ctx", off["in_candidates"] is False and "regime" in off)
(tmp / "cm_bad").write_text("x")
oe.SCRIPT_DIR = tmp / "missing"; bad = oe.capture_entry_context("AAA"); oe.SCRIPT_DIR = tmp
check("missing candidates file never raises", bad["in_candidates"] is False)

# 2. fill stores context + entry_atr; pyramid keeps the original context
oe.update_tracked_holding_on_fill("AAA", "DHAN", "MTF", 10, 100.0, 96.0, entry_context=c)
th = json.loads((tmp / "tracked_holdings.json").read_text(encoding="utf-8"))
check("fill stores entry_context", th["AAA"]["entry_context"]["source"] == "eod")
check("fill seeds entry_atr", th["AAA"].get("entry_atr") == 4.2)
oe.update_tracked_holding_on_fill("AAA", "DHAN", "MTF", 5, 104.0, 100.0, entry_context=oe.capture_entry_context("ZZZ"))
th = json.loads((tmp / "tracked_holdings.json").read_text(encoding="utf-8"))
check("pyramid keeps first context", th["AAA"]["entry_context"]["source"] == "eod")
oe.update_tracked_holding_on_fill("NOCTX", "DHAN", "MTF", 10, 50.0, 48.0)
th = json.loads((tmp / "tracked_holdings.json").read_text(encoding="utf-8"))
check("default ctx computed when none passed", th["NOCTX"]["entry_context"]["in_candidates"] is False)

# 3. post-mortem copies setup fields
meta = {"entry_price": 100.0, "initial_sl": 96.0, "initial_sl_locked": True, "entry_date": "2026-11-20",
        "qty": 10, "broker": "DHAN", "entry_context": c}
r = tpm.record_trade_post_mortem("AAA", 108.0, 10, broker="DHAN", meta=meta, dispatch_telegram=False)
check("record setup_source", r.get("setup_source") == "eod", r.get("setup_source"))
check("record setup_sources", r.get("setup_sources") == ["eod", "nr90"])
check("record regime", r.get("regime_at_entry") == "SELECTIVE")
check("record R", r.get("realized_r") == 2.0, r.get("realized_r"))
r2 = tpm.record_trade_post_mortem("OLD", 95.0, 10, broker="DHAN",
                                  meta={"entry_price": 100.0, "initial_sl": 96.0, "initial_sl_locked": True, "qty": 10},
                                  dispatch_telegram=False)
check("legacy row untagged", r2.get("setup_tagged") is False and r2.get("setup_source") is None)
r3 = tpm.record_trade_post_mortem("ZZZ", 99.0, 10, broker="DHAN",
                                  meta={"entry_price": 100.0, "initial_sl": 96.0, "initial_sl_locked": True, "qty": 10,
                                        "entry_context": off}, dispatch_telegram=False)
check("off-list source label", r3.get("setup_source") == "off_list")

# 4. expectancy report
se.TRADE_LOG_JSON = tpm.TRADE_LOG_JSON
rep = se.build_report(se.load_trades())
check("report totals", rep["total"] == 3 and rep["tagged"] == 2, (rep["total"], rep["tagged"]))
each = {t["bucket"]: t for t in rep["by"]["each_list"]}
check("each_list counts multi-membership", each["eod"]["n"] == 1 and each["nr90"]["n"] == 1)
check("off_list bucket", "off_list" in each)
check("too-few verdict", each["eod"]["verdict"] == "too few")
txt = se.format_telegram(rep, None)
check("telegram card renders", "SETUP EXPECTANCY" in txt and "eod" in txt)
check("console renders", "[source]" in se.format_console(rep))
se.TRADE_LOG_JSON = tmp / "nope.json"
check("empty log safe", se.build_report(se.load_trades())["total"] == 0)

print("\nFAILED:", fails or "none")
sys.exit(1 if fails else 0)
