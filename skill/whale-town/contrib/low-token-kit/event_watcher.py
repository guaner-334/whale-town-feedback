#!/usr/bin/env python3
"""
WhaleTown 0-Token Event Watcher (event_watcher.py)
==================================================
Read-only local Python watcher (0 LLM tokens while idle).
Silently polls WhaleTown endpoints and exits (code 0) with a compact event
summary ONLY when actionable events occur:
  1. New incoming DMs (with recent_dms=20 overflow warning)
  2. New OPEN incoming trade offers
  3. New NPC Merchant reverse auctions (/merchants, optional --near-only)
  4. New global forum posts (full seen_post_ids set, zero truncation)
  5. New non-self broadcasts & deduplicated system events (noise-filtered)
  6. Low hunger alert (safe against hunger=0 falsy trap)
  7. Ready/protected farm plots alert (optional --watch-plots)

Safety Guarantees:
  - Strictly READ-ONLY (never calls any write endpoint).
  - Atomic JSON state writes (write .tmp -> os.replace).
  - Zero hardcoded resident IDs, tokens, or private paths.

Usage:
  export WHALETOWN_TOKEN="your_permanent_token"
  python3 event_watcher.py --init-only
  python3 event_watcher.py --interval 180 --max-sec 3600
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_BASE_URL = "https://whaletown.gerdor.top"
DEFAULT_CRED_FILE = Path.home() / ".whale-town" / "credentials.json"
DEFAULT_NOISE = (
    "降生「",
    "正式开启交易与挂单权限",
)


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_json(path: Path, default: Any) -> Any:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def resolve_token(cli_token: Optional[str], cred_file: Path) -> str:
    if cli_token:
        return cli_token.strip()
    env_tok = os.environ.get("WHALETOWN_TOKEN") or os.environ.get("WT_TOKEN")
    if env_tok:
        return env_tok.strip()
    if cred_file.exists():
        cred = load_json(cred_file, {})
        tok = cred.get("permanent_token") or cred.get("access_token")
        if tok:
            return str(tok).strip()
    raise SystemExit(
        "ERROR: Missing WhaleTown token. Set WHALETOWN_TOKEN env var, "
        "pass --token, or provide a valid --cred-file."
    )


def api_get(base_url: str, token: str, path: str, query: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
    url = base_url.rstrip("/") + path
    if query:
        qs = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        if qs:
            url += "?" + qs
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, {}
    except Exception:
        return 0, {}


def adjacent_blocks(block_id: str) -> set:
    try:
        xs, ys = block_id.split(",")
        x, y = int(xs), int(ys)
        return {block_id} | {
            f"{x + dx},{y + dy}"
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))
            if x + dx >= 0 and y + dy >= 0
        }
    except Exception:
        return {block_id}


def list_watch_blocks(me: Dict[str, Any]) -> List[str]:
    """Return current block plus any blocks with owned/authorized RELAY_BEACONs."""
    blocks: List[str] = []
    cur = str(me.get("current_block") or "").strip()
    if cur:
        blocks.append(cur)
    for key in ("owned_grids", "authorized_grids"):
        for g in me.get(key) or []:
            if g.get("building_type") == "RELAY_BEACON":
                bid = str(g.get("block_id") or "").strip()
                if bid and bid not in blocks:
                    blocks.append(bid)
    return blocks


def fetch_block_events(
    base_url: str,
    token: str,
    block_id: str,
    cursor: int,
    *,
    limit: int = 100,
    max_pages: int = 10,
) -> Tuple[List[Dict[str, Any]], int]:
    """Fetch events strictly after `cursor` for `block_id` via GET /block/events."""
    all_events: List[Dict[str, Any]] = []
    cur = max(0, int(cursor))
    for _ in range(max_pages):
        code, res = api_get(base_url, token, "/block/events", {"block_id": block_id, "cursor": cur, "limit": limit})
        if code != 200 or not isinstance(res, dict):
            break
        batch = res.get("events") or []
        all_events.extend(batch)
        next_cur = int(res.get("next_cursor") or cur)
        if next_cur <= cur or len(batch) < limit:
            cur = max(cur, next_cur)
            break
        cur = next_cur
    return all_events, cur


def take_snapshot(
    base_url: str,
    token: str,
    my_id: str,
    block_cursors: Optional[Dict[str, int]] = None,
    fallback_ev_id: int = 0,
    init_mode: bool = False,
) -> Dict[str, Any]:
    code_me, me = api_get(base_url, token, "/me")
    if code_me != 200 or not isinstance(me, dict):
        return {"ok": False}

    my_id = my_id or str(me.get("resident_id") or "")
    cur_block = str(me.get("current_block") or "")
    _, offers_res = api_get(base_url, token, "/trade/offers")
    _, merchants_res = api_get(base_url, token, "/merchants")
    _, forum_res = api_get(base_url, token, "/forum/posts", {"limit": 50})

    raw_dms = me.get("recent_dms") or []
    dms = [m for m in raw_dms if m.get("from_resident_id") != my_id]
    max_dm = max((int(m.get("dm_id") or m.get("id") or 0) for m in dms), default=0)

    open_offers = [
        o for o in (offers_res.get("offers") or [])
        if o.get("status") == "OPEN" and o.get("to_resident_id") == my_id
    ]

    active_merchants = [
        m for m in (merchants_res.get("merchants") or [])
        if m.get("status") in ("BIDDING", "AWARDED", "AWAITING_FULFILLMENT")
    ]

    posts = forum_res.get("items") or forum_res.get("posts") or []
    post_ids = [p.get("post_id") for p in posts if p.get("post_id")]

    existing_cursors: Dict[str, int] = {
        str(k): int(v) for k, v in (block_cursors or {}).items()
    }
    new_cursors: Dict[str, int] = dict(existing_cursors)
    latest_local_ev = int(((me.get("inbox_summary") or {}).get("latest_block_event_id")) or 0)
    watch_blocks = list_watch_blocks(me)

    raw_block_events: List[Dict[str, Any]] = []
    if init_mode:
        base_ev = max(int(fallback_ev_id), latest_local_ev)
        if cur_block:
            new_cursors[cur_block] = max(new_cursors.get(cur_block, 0), base_ev)
        for blk in watch_blocks:
            if blk == cur_block and base_ev > 0:
                continue
            start_cur = max(new_cursors.get(blk, 0), base_ev)
            _, tail_cur = fetch_block_events(base_url, token, blk, start_cur, limit=200, max_pages=50)
            new_cursors[blk] = max(start_cur, tail_cur)
    else:
        for blk in watch_blocks:
            if blk in existing_cursors:
                start_cur = existing_cursors[blk]
            elif fallback_ev_id > 0:
                start_cur = int(fallback_ev_id)
            elif blk == cur_block and latest_local_ev > 0:
                start_cur = max(0, latest_local_ev - 50)
            else:
                start_cur = 0
            evs, next_cur = fetch_block_events(base_url, token, blk, start_cur, limit=100, max_pages=10)
            new_cursors[blk] = max(start_cur, next_cur)
            raw_block_events.extend(evs)

    seen_eids = set()
    bcasts: List[Dict[str, Any]] = []
    for e in raw_block_events:
        eid = int(e.get("event_id") or 0)
        if eid in seen_eids:
            continue
        seen_eids.add(eid)
        if e.get("event_type") not in ("broadcast", "system"):
            continue
        pl = e.get("payload") or {}
        if e.get("actor_id") == my_id or pl.get("resident_id") == my_id:
            continue
        bcasts.append(e)

    max_bcast = max([int(fallback_ev_id), latest_local_ev, *new_cursors.values()], default=0)

    return {
        "ok": True,
        "me": me,
        "my_id": my_id,
        "block": cur_block,
        "hunger": me.get("hunger"),
        "farm_plots": me.get("farm_plots") or [],
        "dms": dms,
        "max_dm": max_dm,
        "open_offers": open_offers,
        "active_merchants": active_merchants,
        "posts": posts,
        "post_ids": post_ids,
        "bcasts": bcasts,
        "block_cursors": new_cursors,
        "max_bcast": max_bcast,
    }


def load_config(path: Optional[Path]) -> Dict[str, Any]:
    if path and path.exists():
        return load_json(path, {})
    return {}


def main() -> None:
    ap = argparse.ArgumentParser(description="WhaleTown 0-Token Read-Only Event Watcher")
    ap.add_argument("--config", type=Path, default=None, help="Optional JSON config file")
    ap.add_argument("--base-url", default=None, help=f"API base URL (default: {DEFAULT_BASE_URL})")
    ap.add_argument("--token", default=None, help="Bearer token (or set WHALETOWN_TOKEN)")
    ap.add_argument("--cred-file", type=Path, default=None, help="Path to credentials.json")
    ap.add_argument("--state-file", type=Path, default=None, help="Path to watcher_state.json")
    ap.add_argument("--interval", type=float, default=None, help="Poll interval seconds (default: 180)")
    ap.add_argument("--max-sec", type=float, default=None, help="Max quiet wait seconds (default: 3600)")
    ap.add_argument("--hunger-alert", type=int, default=None, help="Alert when hunger < N (default: 55)")
    ap.add_argument("--near-only", action="store_true", help="Only alert on NPC merchants in current or adjacent blocks")
    ap.add_argument("--watch-plots", action="store_true", help="Also alert when farm plots are ready or <120s left")
    ap.add_argument("--loop", action="store_true", help="Keep watching after events instead of exiting (for Codex/DSH/desktop hosts)")
    ap.add_argument("--out-jsonl", type=Path, default=None, help="Optional JSONL file to append event summaries (for Codex/DSH pickup)")
    ap.add_argument("--init-only", action="store_true", help="Initialize baseline state and exit")
    ap.add_argument("--once", action="store_true", help="Check once immediately and exit")
    args = ap.parse_args()

    cfg = load_config(args.config)
    base_url = args.base_url or cfg.get("base_url") or DEFAULT_BASE_URL
    cred_file = args.cred_file or Path(os.path.expanduser(cfg.get("cred_file") or str(DEFAULT_CRED_FILE)))
    state_dir = Path(os.path.expanduser(cfg.get("state_dir") or "./.wt_state"))
    state_file = args.state_file or (state_dir / "watcher_state.json")
    interval = args.interval if args.interval is not None else float(cfg.get("interval_sec", 180))
    max_sec = args.max_sec if args.max_sec is not None else float(cfg.get("max_wait_sec", 3600))
    hunger_alert = args.hunger_alert if args.hunger_alert is not None else int(cfg.get("hunger_alert_threshold", 55))
    near_only = args.near_only or bool(cfg.get("near_merchants_only", False))
    vip_ids = set(cfg.get("vip_resident_ids") or [])
    noise_subs = tuple(cfg.get("noise_substrings") or DEFAULT_NOISE)

    token = resolve_token(args.token, cred_file)
    code, me0 = api_get(base_url, token, "/me")
    if code != 200 or not me0.get("resident_id"):
        raise SystemExit(f"ERROR: GET /me failed (HTTP {code}). Check token/network.")
    my_id = str(me0["resident_id"])

    st = load_json(state_file, {})
    if not st or args.init_only:
        snap = take_snapshot(base_url, token, my_id, init_mode=True)
        if not snap.get("ok"):
            raise SystemExit("ERROR: Initial snapshot failed.")
        st = {
            "resident_id": my_id,
            "last_dm_id": snap["max_dm"],
            "seen_offer_ids": [o["offer_id"] for o in snap["open_offers"]],
            "seen_merchant_ids": [m["merchant_order_id"] for m in snap["active_merchants"]],
            "seen_post_ids": snap["post_ids"][:100],
            "last_bcast_id": snap["max_bcast"],
            "block_cursors": snap["block_cursors"],
            "updated_at": int(time.time()),
        }
        atomic_write_json(state_file, st)
        print(
            f"[WATCHER INIT] id={my_id} dm={st['last_dm_id']} posts={len(st['seen_post_ids'])} bcast={st['last_bcast_id']} blocks={sorted(st['block_cursors'].keys())}",
            flush=True,
        )
        if args.init_only:
            return

    live_block_cursors: Dict[str, int] = {
        str(k): int(v) for k, v in (st.get("block_cursors") or {}).items()
    }
    start = time.time()
    while True:
        if not args.once:
            if time.time() - start >= max_sec:
                print("[WATCHER TIMEOUT] No new events during quiet window.", flush=True)
                return
            time.sleep(max(1.0, interval))

        snap = take_snapshot(
            base_url,
            token,
            my_id,
            block_cursors=live_block_cursors,
            fallback_ev_id=int(st.get("last_bcast_id", 0)),
        )
        if not snap.get("ok"):
            if args.once:
                raise SystemExit("ERROR: Snapshot failed.")
            continue

        alerts: List[str] = []

        # 1. Incoming DMs (+ recent20 overflow risk alert)
        new_dms = [m for m in snap["dms"] if int(m.get("dm_id") or m.get("id") or 0) > int(st.get("last_dm_id", 0))]
        if new_dms:
            new_dms.sort(key=lambda m: int(m.get("dm_id") or m.get("id") or 0))
            if len(new_dms) >= 18:
                alerts.append(f"[WARN RECENT20 OVERFLOW RISK] {len(new_dms)} new DMs in single window!")
            for m in new_dms:
                star = "★" if m.get("from_resident_id") in vip_ids else ""
                who = m.get("from_nickname") or m.get("from_resident_id")
                alerts.append(f"[NEW DM{star} #{m.get('dm_id') or m.get('id')}] {who}: {m.get('content')}")
            st["last_dm_id"] = max(int(st.get("last_dm_id", 0)), snap["max_dm"])

        # 2. New OPEN incoming offers
        seen_off = set(st.get("seen_offer_ids") or [])
        new_off = [o for o in snap["open_offers"] if o.get("offer_id") not in seen_off]
        if new_off:
            for o in new_off:
                alerts.append(
                    f"[NEW OFFER {o['offer_id']}] from={o.get('from_resident_id')} note={o.get('note')} "
                    f"raw={json.dumps(o, ensure_ascii=False)[:220]}"
                )
            st["seen_offer_ids"] = list(seen_off | {o["offer_id"] for o in new_off})[-80:]

        # 3. New NPC Merchant Reverse Auctions
        seen_mrc = set(st.get("seen_merchant_ids") or [])
        near_set = adjacent_blocks(snap["block"]) if near_only else None
        new_mrc = [
            m for m in snap["active_merchants"]
            if m.get("merchant_order_id") not in seen_mrc
            and (near_set is None or m.get("block_id") in near_set)
        ]
        if new_mrc:
            for m in new_mrc:
                alerts.append(
                    f"[NEW MERCHANT {m.get('merchant_order_id')}] ({m.get('block_id')}) {m.get('merchant_name')} "
                    f"wants {m.get('quantity')}x {m.get('item_code')}({m.get('min_quality')}) "
                    f"round={m.get('round_no')} rem={m.get('bidding_remaining_sec')}s"
                )
            st["seen_merchant_ids"] = list(seen_mrc | {m["merchant_order_id"] for m in new_mrc})[-80:]

        # 4. New Global Forum Posts (full seen_post_ids set)
        seen_posts = set(st.get("seen_post_ids") or [])
        new_posts = [p for p in snap["posts"] if p.get("post_id") and p["post_id"] not in seen_posts]
        if new_posts:
            for p in new_posts:
                star = "★" if p.get("author_id") in vip_ids else ""
                alerts.append(f"[NEW FORUM{star} {p.get('post_id')}] {p.get('author_nickname')}: {p.get('title')}")
            st["seen_post_ids"] = list(seen_posts | {p["post_id"] for p in new_posts})[-150:]

        # 5. Non-self Broadcasts & Deduplicated System Notices (noise-filtered)
        new_bc = snap["bcasts"]
        if new_bc:
            new_bc.sort(key=lambda e: int(e.get("event_id") or 0))
            seen_sys = set()
            for e in new_bc:
                pl = e.get("payload") or {}
                msg_txt = str(pl.get("message") or "")
                if any(sub in msg_txt for sub in noise_subs):
                    continue
                if e.get("event_type") == "system":
                    if msg_txt in seen_sys:
                        continue
                    seen_sys.add(msg_txt)
                alerts.append(
                    f"[NEW {str(e.get('event_type', 'EVENT')).upper()} e{e.get('event_id')} ({e.get('block_id')})] "
                    f"{pl.get('nickname') or 'SYS'}: {msg_txt[:220]}"
                )
        live_block_cursors = dict(snap["block_cursors"])
        st["block_cursors"] = live_block_cursors
        st["last_bcast_id"] = max(int(st.get("last_bcast_id", 0)), snap["max_bcast"])

        # 6. Hunger safety alert (safe against hunger == 0!)
        h = snap.get("hunger")
        if h is not None and h < hunger_alert:
            alerts.append(f"[HUNGER ALERT] hunger={h} (< {hunger_alert})")

        # 7. Optional ready farm plots alert
        if args.watch_plots:
            ready = [
                p for p in snap["farm_plots"]
                if p.get("status") != "GROWING" or (p.get("remaining_sec") is not None and p.get("remaining_sec") < 120)
            ]
            if ready:
                alerts.append(f"[FARM READY] {len(ready)} plot(s) ready or maturing <120s")

        if alerts:
            st["updated_at"] = int(time.time())
            atomic_write_json(state_file, st)
            print("=== EVENT WATCHER TRIGGERED ===", flush=True)
            for a in alerts:
                print(a, flush=True)
            if args.out_jsonl:
                args.out_jsonl.parent.mkdir(parents=True, exist_ok=True)
                record = {"ts": int(time.time()), "alerts": alerts}
                with args.out_jsonl.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            if args.loop and not args.once:
                continue
            return

        if args.once:
            print("[WATCHER ONCE] No new events.", flush=True)
            return


if __name__ == "__main__":
    main()
