"""CLI and pipeline runner for dpu-swim-fanatic.
Designed for near-real-time updates as weekend meet times flow in and zero wasted compute when idle.
"""

from __future__ import annotations
import argparse
import datetime
import json
import sys
from pathlib import Path
from typing import Any

from .benchmarks import load_or_refresh_benchmarks, load_or_refresh_team_bests
from .meets import fetch_hytek_realtime_meet, fetch_swimcloud_meet_for_team
from .evaluator import evaluate_meet_swims
from .selection import run_ncaa_selection_simulation
from .report import generate_markdown_report, write_dashboard_payload
from .utils import format_time


def _is_meet_active_window(m_cfg: dict[str, Any], today: datetime.date) -> bool:
    """Return True if `today` falls within [start_date - 1 day, end_date + 2 days] of `m_cfg`."""
    try:
        start = datetime.date.fromisoformat(m_cfg["start_date"]) - datetime.timedelta(days=1)
        end = datetime.date.fromisoformat(m_cfg["end_date"]) + datetime.timedelta(days=2)
        return start <= today <= end
    except Exception:
        return False


def is_within_active_meet_window(settings: dict[str, Any], today_str: str | None = None) -> bool:
    """Return True if today falls within [start_date - 1 day, end_date + 2 days] of any configured meet."""
    today = datetime.date.fromisoformat(today_str) if today_str else datetime.date.today()
    return any(_is_meet_active_window(m, today) for m in settings.get("meets", []))


def run_pipeline(
    repo_root: Path,
    force_benchmarks: bool = False,
    smart_live_gate: bool = False,
    meet_filter: str | None = None,
    use_cached_benchmarks: bool = False,
) -> int:
    settings_path = repo_root / "config" / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))

    if smart_live_gate and not is_within_active_meet_window(settings):
        print("[gate] No active DePauw meet window today. Skipping live poll to save compute.")
        return 0

    cache_path = repo_root / "data" / "cache" / "benchmarks.json"
    print("[1/3] Refreshing NCAC & NCAA DIII Top 50 benchmarks from SwimCloud JSON API...")
    benchmarks = load_or_refresh_benchmarks(
        settings=settings,
        cache_path=cache_path,
        force_refresh=force_benchmarks and not use_cached_benchmarks,
        max_age_hours=9999.0 if use_cached_benchmarks else 2.0,
    )
    team_bests_path = repo_root / "data" / "cache" / "team_bests.json"
    team_bests = load_or_refresh_team_bests(
        settings=settings,
        cache_path=team_bests_path,
        force_refresh=force_benchmarks and not use_cached_benchmarks,
        max_age_hours=9999.0 if use_cached_benchmarks else 6.0,
    )

    raw_meets: list[dict[str, Any]] = []
    evaluated_meets: list[dict[str, Any]] = []
    team_codes = settings["team"]["hytek_codes"]

    print("[2/3] Fetching and evaluating meet results...")
    for m_cfg in settings.get("meets", []):
        mid = m_cfg["id"]
        if meet_filter and meet_filter.lower() not in mid.lower() and meet_filter.lower() not in m_cfg["name"].lower():
            continue

        mname = m_cfg["name"]
        stype = m_cfg.get("source_type", "swimcloud")
        live_url = m_cfg.get("live_url")
        sc_id = m_cfg.get("swimcloud_meet_id")
        local_override = repo_root / "data" / "meets" / f"{mid}.json"
        out_meet_cache = repo_root / "data" / "meets" / f"{mid}_cached.json"

        meet_raw: dict[str, Any] | None = None

        # 1. For live Hy-Tek meets, use cached completed meet if already finished (unless --refresh-benchmarks is explicitly passed)
        if stype == "hytek_realtime" and live_url and out_meet_cache.exists() and not force_benchmarks:
            try:
                cached_meet = json.loads(out_meet_cache.read_text(encoding="utf-8"))
                if cached_meet.get("splashes") and not cached_meet.get("is_live_or_active", False):
                    meet_raw = cached_meet
                    print(f"  -> Loaded cached completed meet data for {mname} ({len(meet_raw['splashes'])} splashes)")
            except Exception:
                pass

        if not meet_raw and stype == "hytek_realtime" and live_url and not use_cached_benchmarks:
            print(f"  -> Polling Hy-Tek Real-Time Results for {mname} ({live_url})...")
            try:
                meet_raw = fetch_hytek_realtime_meet(
                    base_url=live_url,
                    target_team_codes=team_codes,
                    meet_id=mid,
                    meet_name=mname,
                )
            except Exception as e:
                print(f"  [warn] Live Hy-Tek fetch failed for {mname}: {e}")

        # 2. Check local override if present
        if (not meet_raw or not meet_raw.get("splashes")) and local_override.exists():
            print(f"  -> Loading local meet data from {local_override}...")
            meet_raw = json.loads(local_override.read_text(encoding="utf-8"))

        # 3. Query SwimCloud JSON API for the meet (only for active-window meets or uncached meets unless --refresh-benchmarks is passed)
        meet_active = _is_meet_active_window(m_cfg, datetime.date.today())
        if (not meet_raw or not meet_raw.get("splashes")) and sc_id and not use_cached_benchmarks:
            if not meet_active and out_meet_cache.exists() and not force_benchmarks:
                try:
                    cached_meet = json.loads(out_meet_cache.read_text(encoding="utf-8"))
                    if cached_meet.get("splashes"):
                        meet_raw = cached_meet
                        print(f"  -> Loaded cached past SwimCloud meet data for {mname} ({len(meet_raw['splashes'])} splashes)")
                except Exception:
                    pass

            if not meet_raw or not meet_raw.get("splashes"):
                print(f"  -> Querying SwimCloud JSON API for {mname} (Meet #{sc_id})...")
                try:
                    sc_data = fetch_swimcloud_meet_for_team(
                        settings=settings,
                        swimcloud_meet_id=int(sc_id),
                        meet_id=mid,
                        meet_name=mname,
                        genders=m_cfg.get("genders"),
                    )
                    if sc_data.get("splashes"):
                        meet_raw = sc_data
                except Exception as e:
                    print(f"  [warn] SwimCloud meet fetch failed for {mname}: {e}")

        # 4. Fallback to cached meet splashes if network was unavailable or offline mode
        if (not meet_raw or not meet_raw.get("splashes")) and out_meet_cache.exists():
            try:
                cached_meet = json.loads(out_meet_cache.read_text(encoding="utf-8"))
                if cached_meet.get("splashes"):
                    meet_raw = cached_meet
                    print(f"  -> Loaded cached meet data for {mname} ({len(meet_raw['splashes'])} splashes)")
            except Exception:
                pass

        if not meet_raw:
            meet_raw = {
                "meet_id": mid,
                "meet_name": mname,
                "source": "Pending upload to SwimCloud / Live Stats",
                "total_event_files": 0,
                "completed_event_files": 0,
                "is_live_or_active": False,
                "splashes": [],
            }

        # Avoid overwriting a fuller cached meet with a partial rate-limited fetch
        if out_meet_cache.exists() and meet_raw.get("splashes"):
            try:
                prev_cached = json.loads(out_meet_cache.read_text(encoding="utf-8"))
                if len(prev_cached.get("splashes", [])) > len(meet_raw["splashes"]):
                    print(f"  [warn] Keeping fuller cached data for {mname} ({len(prev_cached['splashes'])} > {len(meet_raw['splashes'])})")
                    meet_raw = prev_cached
            except Exception:
                pass

        if meet_raw.get("splashes") or not out_meet_cache.exists():
            out_meet_cache.parent.mkdir(parents=True, exist_ok=True)
            out_meet_cache.write_text(json.dumps(meet_raw, indent=2), encoding="utf-8")

        raw_meets.append(meet_raw)

    # Merge any faster individual swims from this season's fetched meets into team_bests (covers live Hy-Tek meets not yet on SwimCloud)
    for m_raw in raw_meets:
        for sp in m_raw.get("splashes", []):
            if sp.get("is_relay"):
                continue
            g = sp["gender"]
            eid = sp["event_id"]
            name = sp["swimmer_name"]
            sec = sp["time_sec"]
            sw_key = name.lower()
            for bucket in ("sb", "pb"):
                ev_map = team_bests.setdefault(bucket, {}).setdefault(g, {}).setdefault(eid, {})
                if sw_key not in ev_map or sec < ev_map[sw_key]["time_sec"]:
                    ev_map[sw_key] = {
                        "name": name,
                        "time_sec": sec,
                        "time_str": format_time(sec),
                        "date": sp.get("date") or "",
                        "meet_id": m_raw["meet_id"],
                        "meet_name": m_raw["meet_name"],
                    }

    for meet_raw in raw_meets:
        mname = meet_raw["meet_name"]
        evaluated = evaluate_meet_swims(meet_raw, benchmarks, settings, team_bests=team_bests)
        evaluated_meets.append(evaluated)
        s = evaluated["summary"]
        print(
            f"     {mname}: {s['total_swims']} unique swimmer/event entries -> "
            f"{s['notable_swims']} notable (D3 Top 24/16: {s['d3_highlight']} [Top 50: {s['d3_top50']}], "
            f"NCAA B-Cut: {s['ncaa_b_cut']}, Qualifier Line: {s['nationals_invite']}, "
            f"NCAC Top 16/8: {s['ncac_top']}, Bubble: {s['on_bubble']}, PB: {s['pb_count']}, SB: {s['sb_count']})"
        )

    print("[3/4] Running NCAA DIII Championship Selection Simulation ('If Selection Were Today')...")
    selection_sim = run_ncaa_selection_simulation(benchmarks, evaluated_meets, settings)
    for g_code, g_sim in selection_sim.items():
        c = g_sim["counts"]
        print(
            f"     {g_sim['gender_label']}: {c['final_unique_swimmers']}/{c['swimmer_cap']} swimmer cap "
            f"(+{c['diving_reserved']} divers = {c['total_cap']} total) | "
            f"Step 1: {c['step1_unique_swimmers']} -> Step 2 Relays: +{c['step2_relay_only_initial']} -> "
            f"Step 5 Added: {c['step5_total_entries_added']} entries | "
            f"DePauw Invited Entries: {c['depauw_invited_entries_count']} ({c['depauw_unique_qualified_swimmers']} athletes)"
        )

    print("[4/4] Writing Markdown report and GitHub Pages dashboard data...")
    md_report = generate_markdown_report(evaluated_meets, benchmarks, settings)
    report_path = repo_root / "REPORT.md"
    report_path.write_text(md_report, encoding="utf-8")

    dashboard_json = repo_root / "docs" / "data" / "dashboard.json"
    dashboard_js = repo_root / "docs" / "data" / "dashboard.js"
    write_dashboard_payload(
        evaluated_meets,
        benchmarks,
        settings,
        output_json_path=dashboard_json,
        output_js_path=dashboard_js,
        selection_sim=selection_sim,
    )
    print(f"Done! Report written to {report_path} and dashboard payload to {dashboard_json}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="DePauw Swim Fanatic — Notable Swim Tracker")
    parser.add_argument("--refresh-benchmarks", action="store_true", help="Force refresh of SwimCloud NCAC/DIII benchmarks")
    parser.add_argument("--use-cache", action="store_true", help="Use cached benchmarks and meet splashes without network calls")
    parser.add_argument("--smart-gate", action="store_true", help="Exit immediately with 0 compute if not inside an active meet date window")
    parser.add_argument("--meet", type=str, default=None, help="Filter to a specific meet ID or name substring")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    return run_pipeline(
        repo_root=repo_root,
        force_benchmarks=args.refresh_benchmarks,
        smart_live_gate=args.smart_gate,
        meet_filter=args.meet,
        use_cached_benchmarks=args.use_cache,
    )


if __name__ == "__main__":
    sys.exit(main())
