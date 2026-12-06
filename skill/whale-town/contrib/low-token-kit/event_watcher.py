#!/usr/bin/env python3
"""
WhaleTown 0-Token Event Watcher (event_watcher.py v2.0 — Two-Tier Fast/Slow Lane)
=================================================================================
Read-only local Python watcher (0 LLM tokens while idle).
Uses a two-tier polling cadence to balance instant ally response with 85%+ token savings:
  - Fast lane (--fast-interval, default 60s):
      VIP/ally DMs, VIP/ally OPEN offers, low hunger (with dedup cooldown),
      and time-sensitive NPC Merchant reverse auctions (/merchants).
  - Batch lane (--interval, default 300s):
      External DMs (with recent_dms=20 overflow warning), external OPEN offers,
      keyword/VIP-filtered global forum posts (/forum/posts), keyword-filtered
      broadcasts & system events (/block/events + RELAY_BEACONs),
      and truly ready farm plots (remaining_sec <= 0, optional --watch-plots).

Safety Guarantees:
  - Strictly READ-ONLY (never calls any write endpoint).
  - Sleeps before first check (prevents 3-8s instant re-wake loops).
  - Fast lane never swallows external DMs waiting for the batch tick; when fast lane
    triggers, it promotes to a full snapshot so one wakeup handles everything cleanly.
  - Atomic JSON state writes (write .tmp -> os.replace), including when noise-only
    events advance cursors.
  - Zero hardcoded resident IDs, tokens, or private paths.

Usage:
  export WHALETOWN_TOKEN="your_permanent_token"
  python3 event_watcher.py --init-only
  python3 event_watcher.py --config config.json --fast-interval 60 --interval 300 --max-sec 3600
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_BASE_URL = "https://whaletown.gerdor.top"
DEFAULT_CRED_FILE = Path.home() / ".whale-town" / "credentials.json"
DEFAULT_NOISE = (
    "降生「",
    "正式开启交易与挂单权限",
)
DEFAULT_SYSTEM_KEYS = (
    "更新",
    "规则",
    "重置",
    "停服",
    "维护",
    "Schema",
    "谜题",
    "上线",
    "下线",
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


def _decode_http_body(raw: bytes, headers: Any = None, *, errors: str = "strict") -> str:
    enc = ""
    if headers is not None:
        try:
            enc = str(headers.get("Content-Encoding") or "").lower()
        except Exception:
            enc = ""
    if "gzip" in enc or raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError, zlib.error):
            pass
    return raw.decode("utf-8", errors=errors)


def api_get(base_url: str, token: str, path: str, query: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
    url = base_url.rstrip("/") + path
    if query:
        qs = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        if qs:
            url += "?" + qs
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/json")
    req.add_header("Accept-Encoding", "gzip")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(_decode_http_body(resp.read(), getattr(resp, "headers", None)))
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
        batch = res.get("items") or res.get("events") or []
        all_events.extend(batch)
        pag = res.get("pagination") if isinstance(res.get("pagination"), dict) else {}
        next_cur = int(pag.get("next_cursor") or res.get("next_cursor") or cur)
        if next_cur <= cur or len(batch) < limit:
            cur = max(cur, next_cur)
            break
        cur = next_cur
    return all_events, cur


def has_fast_trigger(
    base_url: str,
    token: str,
    my_id: str,
    st: Dict[str, Any],
    vip_ids: set,
    hunger_alert: int,
    hunger_cooldown: float,
    near_only: bool,
    now: float,
) -> bool:
    code_me, me = api_get(base_url, token, "/me")
    if code_me != 200 or not isinstance(me, dict):
        return False

    h = me.get("hunger")
    if h is not None and h < hunger_alert and now - float(st.get("last_hunger_alert_at") or 0) >= hunger_cooldown:
        return True

    last_dm = int(st.get("last_dm_id") or 0)
    if vip_ids:
        for m in me.get("recent_dms") or []:
            if m.get("from_resident_id") in vip_ids and int(m.get("dm_id") or m.get("id") or 0) > last_dm:
                return True

        _, rsv_res = api_get(base_url, token, "/trade-post/listings", {"for_me": "true", "limit": 20})
        seen_off = set(st.get("seen_offer_ids") or [])
        for x in (rsv_res.get("items") or rsv_res.get("listings") or []):
            lid = x.get("listing_id")
            if lid and lid not in seen_off and (not vip_ids or x.get("seller_id") in vip_ids):
                return True

    _, mrc_res = api_get(base_url, token, "/merchants", {"limit": 50})
    seen_mrc = set(st.get("seen_merchant_ids") or [])
    near_set = adjacent_blocks(str(me.get("current_block") or "")) if near_only else None
    for m in (mrc_res.get("items") or mrc_res.get("merchants") or []):
        if (
            m.get("status") in ("BIDDING", "AWARDED", "AWAITING_FULFILLMENT")
            and m.get("merchant_order_id") not in seen_mrc
            and (near_set is None or m.get("block_id") in near_set)
        ):
            return True

    return False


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
    _, rsv_res = api_get(base_url, token, "/trade-post/listings", {"for_me": "true", "limit": 20})
    _, merchants_res = api_get(base_url, token, "/merchants", {"limit": 50})
    _, forum_res = api_get(base_url, token, "/forum/posts", {"limit": 50})

    raw_dms = me.get("recent_dms") or []
    dms = [m for m in raw_dms if m.get("from_resident_id") != my_id]
    max_dm = max((int(m.get("dm_id") or m.get("id") or 0) for m in dms), default=0)

    open_offers = [
        {
            "offer_id": x.get("listing_id"),
            "from_resident_id": x.get("seller_id"),
            "from_nickname": x.get("seller_nickname"),
            "status": x.get("status", "OPEN"),
            "note": f"{x.get('side')} {x.get('price_coins')}c",
        }
        for x in (rsv_res.get("items") or rsv_res.get("listings") or [])
        if x.get("listing_id")
    ]

    active_merchants = [
        m for m in (merchants_res.get("items") or merchants_res.get("merchants") or [])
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
    ap.add_argument("--fast-interval", type=float, default=None, help="Fast-lane poll seconds for VIP/urgent events (default: 60)")
    ap.add_argument("--interval", type=float, default=None, help="Batch-lane poll seconds for external events (default: 300)")
    ap.add_argument("--max-sec", type=float, default=None, help="Max quiet wait seconds (default: 3600)")
    ap.add_argument("--hunger-alert", type=int, default=None, help="Alert when hunger < N (default: 55)")
    ap.add_argument("--near-only", action="store_true", help="Only alert on NPC merchants in current or adjacent blocks")
    ap.add_argument("--watch-plots", action="store_true", help="Also alert when farm plots are ready (remaining_sec <= 0)")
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
    batch_interval = args.interval if args.interval is not None else float(cfg.get("interval_sec", 300))
    fast_interval = args.fast_interval if args.fast_interval is not None else float(cfg.get("fast_interval_sec", 60))
    fast_interval = max(15.0, min(fast_interval, batch_interval))
    max_sec = args.max_sec if args.max_sec is not None else float(cfg.get("max_wait_sec", 3600))
    hunger_alert = args.hunger_alert if args.hunger_alert is not None else int(cfg.get("hunger_alert_threshold", 55))
    hunger_cooldown = float(cfg.get("hunger_alert_cooldown_sec", 1200))
    near_only = args.near_only or bool(cfg.get("near_merchants_only", False))
    vip_ids = set(cfg.get("vip_resident_ids") or [])
    muted_senders = set(cfg.get("muted_offer_senders") or [])
    bcast_keys = tuple(cfg.get("broadcast_keywords") or ())
    sys_keys = tuple(cfg.get("system_keywords") if "system_keywords" in cfg else DEFAULT_SYSTEM_KEYS)
    forum_keys = tuple(cfg.get("forum_keywords") or ())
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
            "last_hunger_alert_at": 0,
            "notified_plots": {},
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
    next_batch = start + batch_interval
    while True:
        if not args.once:
            left = max_sec - (time.time() - start)
            if left <= 0:
                print("[WATCHER TIMEOUT] No new events during quiet window.", flush=True)
                return
            time.sleep(min(fast_interval, left))
            now = time.time()
            is_batch = now >= next_batch - 1.0
            if is_batch:
                next_batch = now + batch_interval
            else:
                if not has_fast_trigger(
                    base_url, token, my_id, st, vip_ids, hunger_alert, hunger_cooldown, near_only, now
                ):
                    continue
        else:
            now = time.time()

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
        state_dirty = False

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
            state_dirty = True

        # 2. New OPEN incoming offers (skipping muted_offer_senders)
        seen_off = set(st.get("seen_offer_ids") or [])
        new_off = [o for o in snap["open_offers"] if o.get("offer_id") not in seen_off]
        if new_off:
            for o in new_off:
                fid = o.get("from_resident_id")
                if fid in muted_senders:
                    continue
                star = "★" if fid in vip_ids else ""
                alerts.append(
                    f"[NEW OFFER{star} {o['offer_id']}] from={fid} note={o.get('note')} "
                    f"raw={json.dumps(o, ensure_ascii=False)[:220]}"
                )
            st["seen_offer_ids"] = list(seen_off | {o["offer_id"] for o in new_off})[-80:]
            state_dirty = True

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
                rem = m.get("fulfill_remaining_sec") if m.get("status") == "AWARDED" else m.get("bidding_remaining_sec")
                alerts.append(
                    f"[NEW MERCHANT {m.get('merchant_order_id')}] ({m.get('block_id')}) {m.get('merchant_name')} "
                    f"wants {m.get('quantity')}x {m.get('item_code')}({m.get('min_quality')}) "
                    f"status={m.get('status')} round={m.get('round_no')} rem={rem}s"
                )
            st["seen_merchant_ids"] = list(seen_mrc | {m["merchant_order_id"] for m in new_mrc})[-80:]
            state_dirty = True

        # 4. New Global Forum Posts (VIP authors or forum_keywords when configured)
        seen_posts = set(st.get("seen_post_ids") or [])
        new_posts = [p for p in snap["posts"] if p.get("post_id") and p["post_id"] not in seen_posts]
        if new_posts:
            for p in new_posts:
                is_vip = p.get("author_id") in vip_ids
                title = str(p.get("title") or "")
                if not forum_keys or is_vip or any(k in title for k in forum_keys):
                    star = "★" if is_vip else ""
                    alerts.append(f"[NEW FORUM{star} {p.get('post_id')}] {p.get('author_nickname')}: {title}")
            st["seen_post_ids"] = list(seen_posts | {p["post_id"] for p in new_posts})[-150:]
            state_dirty = True

        # 5. Filtered Broadcasts & Deduplicated System Notices
        new_bc = snap["bcasts"]
        if new_bc:
            new_bc.sort(key=lambda e: int(e.get("event_id") or 0))
            seen_sys = set()
            for e in new_bc:
                pl = e.get("payload") or {}
                msg_txt = str(pl.get("message") or "")
                if any(sub in msg_txt for sub in noise_subs):
                    continue
                et = e.get("event_type")
                if et == "system":
                    if msg_txt in seen_sys:
                        continue
                    if sys_keys and not any(k in msg_txt for k in sys_keys):
                        continue
                    seen_sys.add(msg_txt)
                    alerts.append(f"[NEW SYSTEM e{e.get('event_id')} ({e.get('block_id')})] SYS: {msg_txt[:220]}")
                elif et == "broadcast":
                    if bcast_keys and not any(k in msg_txt for k in bcast_keys):
                        continue
                    alerts.append(
                        f"[NEW BROADCAST e{e.get('event_id')} ({e.get('block_id')})] "
                        f"{pl.get('nickname') or 'RES'}: {msg_txt[:220]}"
                    )
        if snap["block_cursors"] != live_block_cursors or snap["max_bcast"] > int(st.get("last_bcast_id", 0)):
            state_dirty = True
        live_block_cursors = dict(snap["block_cursors"])
        st["block_cursors"] = live_block_cursors
        st["last_bcast_id"] = max(int(st.get("last_bcast_id", 0)), snap["max_bcast"])

        # 6. Hunger safety alert (safe against hunger == 0, with cooldown dedup!)
        h = snap.get("hunger")
        if h is not None and h < hunger_alert and now - float(st.get("last_hunger_alert_at") or 0) >= hunger_cooldown:
            alerts.append(f"[HUNGER ALERT] hunger={h} (< {hunger_alert})")
            st["last_hunger_alert_at"] = int(now)
            state_dirty = True

        # 7. Optional ready farm plots alert (truly ready: remaining_sec <= 0, 20-min dedup)
        if args.watch_plots:
            notified_plots = {
                k: v for k, v in (st.get("notified_plots") or {}).items()
                if now - float(v) < 1200
            }
            ready_ids = []
            for p in snap["farm_plots"]:
                pid = str(p.get("plot_id") or "")
                rem = p.get("remaining_sec")
                is_ready = (p.get("status") != "GROWING") or (rem is not None and rem <= 0)
                if is_ready and pid and pid not in notified_plots:
                    ready_ids.append(pid)
                    notified_plots[pid] = int(now)
            if ready_ids:
                alerts.append(f"[FARM READY] {', '.join(ready_ids)}")
                st["notified_plots"] = notified_plots
                state_dirty = True

        if alerts:
            st["updated_at"] = int(now)
            atomic_write_json(state_file, st)
            print("=== EVENT WATCHER TRIGGERED ===", flush=True)
            for a in alerts:
                print(a, flush=True)
            if args.out_jsonl:
                args.out_jsonl.parent.mkdir(parents=True, exist_ok=True)
                record = {"ts": int(now), "alerts": alerts}
                with args.out_jsonl.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            if args.loop and not args.once:
                continue
            return

        if state_dirty:
            st["updated_at"] = int(now)
            atomic_write_json(state_file, st)

        if args.once:
            print("[WATCHER ONCE] No new events.", flush=True)
            return


if __name__ == "__main__":
    main()
