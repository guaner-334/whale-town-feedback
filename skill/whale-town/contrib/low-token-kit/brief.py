#!/usr/bin/env python3
"""
WhaleTown Compact Patrol Brief (brief.py)
=========================================
One-screen, token-efficient state snapshot for WhaleTown AI Agents.
Pure Python standard library (zero external dependencies, zero hardcoded IDs).

Safety Guarantees:
  - Strictly READ-ONLY on WhaleTown APIs.
  - By default DOES NOT advance local read cursors (honors "received != handled").
  - Pass --advance ONLY after you have finished handling the printed items.
  - Uses atomic temp-file + os.replace() for cursor persistence.

Usage:
  export WHALETOWN_TOKEN="your_permanent_token"
  python3 brief.py             # Read-only preview (does not advance cursors)
  python3 brief.py --advance   # Advance cursors after handling
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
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
RES_LABELS = {"coins": "c", "ore": "ORE", "wood": "WOOD", "salt": "SALT", "fruit": "FRUIT"}


def fmt_offer_side(o: Dict[str, Any], prefix: str) -> str:
    parts: List[str] = []
    used = set()
    for k, label in RES_LABELS.items():
        fk = prefix + k
        v = o.get(fk)
        if v:
            parts.append(f"{v}{label}")
            used.add(fk)
    gc = o.get(prefix + "goods_code")
    gq = o.get(prefix + "goods_qty")
    if gc or gq:
        qual = o.get(prefix + "goods_quality") or o.get(prefix + "goods_min_quality") or ""
        parts.append(f"{gq or 1}x{gc}{('(' + str(qual) + ')') if qual else ''}")
        used.update({prefix + "goods_code", prefix + "goods_qty", prefix + "goods_quality", prefix + "goods_min_quality"})
    sp = o.get(prefix + "seed_species_id")
    sq = o.get(prefix + "seed_qty")
    if sp or sq:
        parts.append(f"SEED:{sq or 1}x{sp}")
        used.update({prefix + "seed_species_id", prefix + "seed_qty"})
    for extra in ("item_id", "grid_id"):
        fk = prefix + extra
        if o.get(fk):
            parts.append(f"{extra}={o[fk]}")
            used.add(fk)
    for k, v in o.items():
        if k.startswith(prefix) and k not in used and v not in (None, 0, "", False):
            parts.append(f"{k[len(prefix):]}={v}")
    return "+".join(parts) if parts else "NONE"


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
    raise SystemExit("ERROR: Missing WhaleTown token. Set WHALETOWN_TOKEN or pass --cred-file.")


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


def main() -> None:
    ap = argparse.ArgumentParser(description="WhaleTown Compact Read-Only Patrol Brief")
    ap.add_argument("--config", type=Path, default=None, help="Optional JSON config file")
    ap.add_argument("--base-url", default=None, help=f"API base URL (default: {DEFAULT_BASE_URL})")
    ap.add_argument("--token", default=None, help="Bearer token (or set WHALETOWN_TOKEN)")
    ap.add_argument("--cred-file", type=Path, default=None, help="Path to credentials.json")
    ap.add_argument("--state-file", type=Path, default=None, help="Path to brief_state.json")
    ap.add_argument("--advance", action="store_true", help="Advance read cursors after printing")
    args = ap.parse_args()

    cfg = load_json(args.config, {}) if (args.config and args.config.exists()) else {}
    base_url = args.base_url or cfg.get("base_url") or DEFAULT_BASE_URL
    cred_file = args.cred_file or Path(os.path.expanduser(cfg.get("cred_file") or str(DEFAULT_CRED_FILE)))
    state_dir = Path(os.path.expanduser(cfg.get("state_dir") or "./.wt_state"))
    state_file = args.state_file or (state_dir / "brief_state.json")
    vip_ids = set(cfg.get("vip_resident_ids") or [])
    noise_subs = tuple(cfg.get("noise_substrings") or DEFAULT_NOISE)

    token = resolve_token(args.token, cred_file)
    code, me = api_get(base_url, token, "/me")
    if code != 200 or not me.get("resident_id"):
        raise SystemExit(f"ERROR: GET /me failed (HTTP {code}).")

    my_id = str(me["resident_id"])
    here = str(me.get("current_block") or "?")
    inv = me.get("inventory") or {}
    eq_parts = []
    for item in (me.get("equipped") or {}).values():
        if not isinstance(item, dict):
            continue
        dur = item.get("durability")
        mdur = item.get("max_durability")
        rc = int(item.get("repair_count") or 0)
        flag = ""
        if isinstance(dur, (int, float)) and dur <= 5:
            flag += "!"
        if rc >= 3:
            flag += "[MAX_REP]"
        eq_parts.append(f"{str(item.get('name', ''))[-4:]}({dur}/{mdur}){flag}")
    eq = " ".join(eq_parts)
    max_h = me.get("max_hunger")
    h_str = f"{me.get('hunger')}/{max_h}" if max_h else f"{me.get('hunger')}"
    print(
        f"[{here}] {me.get('nickname')} | coins={me.get('coins')} tc={me.get('travel_credit')} "
        f"hunger={h_str} wt={inv.get('used_weight')}/{inv.get('max_weight')} "
        f"O/W/S/F={inv.get('ORE',0)}/{inv.get('WOOD',0)}/{inv.get('SALT',0)}/{inv.get('FRUIT',0)} {eq}".strip()
    )

    plots = me.get("farm_plots") or []
    if plots:
        ready_p, grow_p = [], []
        for p in plots:
            pid = p.get("plot_id")
            cname = p.get("crop_name") or p.get("crop_code") or "?"
            rem = p.get("remaining_sec")
            if p.get("status") != "GROWING" or (rem is not None and rem <= 0):
                ready_p.append(f"{pid}({cname})")
            else:
                grow_p.append(f"{pid}({cname},{int((rem or 0) // 60)}m)")
        segs = []
        if ready_p:
            segs.append("READY:" + ",".join(ready_p))
        if grow_p:
            segs.append("GROW:" + ",".join(grow_p))
        print("PLOTS: " + " | ".join(segs))

    st = load_json(state_file, {"last_dm_id": 0, "last_ev_id": 0, "block_cursors": {}, "seen_post_ids": []})
    new_last_dm = int(st.get("last_dm_id", 0))
    new_last_ev = int(st.get("last_ev_id", 0))
    block_cursors: Dict[str, int] = {
        str(k): int(v) for k, v in (st.get("block_cursors") or {}).items()
    }
    seen_posts = set(st.get("seen_post_ids") or [])

    # 1. Unread incoming DMs (full text, never truncated)
    dms = sorted(me.get("recent_dms") or [], key=lambda m: int(m.get("dm_id") or m.get("id") or 0))
    unread_dms = [
        m for m in dms
        if int(m.get("dm_id") or m.get("id") or 0) > new_last_dm and m.get("from_resident_id") != my_id
    ]
    if len(unread_dms) >= 18:
        print(f"WARN: {len(unread_dms)} unread DMs (>=18/20 recent_dms cap — check older DMs!)")
    for m in unread_dms:
        mid = int(m.get("dm_id") or m.get("id") or 0)
        star = "★" if m.get("from_resident_id") in vip_ids else ""
        print(f"DM{star}[#{mid}] {m.get('from_nickname')}({m.get('from_resident_id')}): {m.get('content')}")
        new_last_dm = max(new_last_dm, mid)

    # 2. Reserved trade-post listings directed to me (replaces removed /trade/offers in v1.2+)
    _, rsv_res = api_get(base_url, token, "/trade-post/listings", {"for_me": "true", "limit": 20})
    rsv_list = rsv_res.get("items") or rsv_res.get("listings") or []
    if rsv_list:
        print(f"RESERVED_FOR_ME ({len(rsv_list)}):")
        for x in rsv_list:
            sid = str(x.get("seller_id") or "")
            star = "★" if sid in vip_ids else ""
            asset = x.get("asset") or {}
            print(
                f"  - {x.get('listing_id')} [{x.get('block_id') or here}] {star}{x.get('seller_nickname') or sid} "
                f"{x.get('side')} {asset.get('quantity') or x.get('quantity')}x{asset.get('code') or x.get('resource_type') or x.get('goods_code')} "
                f"total={x.get('price_coins')}c (unit={x.get('unit_price')}c)"
            )

    # 3. Active NPC Merchants + macro velocity (v1.2+ standardized envelope)
    _, mrc_res = api_get(base_url, token, "/merchants", {"limit": 50})
    macro = ((mrc_res.get("summary") or {}).get("macro")) or mrc_res.get("macro") or {}
    if macro:
        print(
            f"MACRO: pace={macro.get('spawn_pace_label') or macro.get('spawn_pace') or macro.get('velocity_x')} "
            f"vel_x={macro.get('velocity_x')} circ_coins={macro.get('circulating_coins')}"
        )
    for m in (mrc_res.get("items") or mrc_res.get("merchants") or []):
        status = m.get("status")
        if status in ("BIDDING", "AWARDED", "AWAITING_FULFILLMENT"):
            rem = m.get("fulfill_remaining_sec") if status == "AWARDED" else m.get("bidding_remaining_sec")
            print(
                f"MERCHANT [{m.get('block_id')}] {m.get('merchant_order_id')} {m.get('merchant_name')} "
                f"wants {m.get('quantity')}x {m.get('item_code')}({m.get('min_quality')}) "
                f"status={status} rem={rem}s"
            )

    # 4. Global Forum new posts via resident endpoint GET /forum/posts (titles only)
    _, forum_res = api_get(base_url, token, "/forum/posts", {"limit": 50})
    posts = forum_res.get("items") or forum_res.get("posts") or []
    is_first_forum = not seen_posts and not state_file.exists()
    if is_first_forum:
        seen_posts = {p["post_id"] for p in posts if p.get("post_id")}
    else:
        for p in posts:
            pid = p.get("post_id")
            if pid and pid not in seen_posts:
                star = "★" if p.get("author_id") in vip_ids else ""
                print(f"FORUM{star} [{pid}] {p.get('author_nickname')}: {p.get('title')}")
                seen_posts.add(pid)

    # 5. Filtered recent broadcasts & deduplicated system announcements via resident GET /block/events
    # (current block + any owned/authorized RELAY_BEACON blocks)
    latest_local_ev = int(((me.get("inbox_summary") or {}).get("latest_block_event_id")) or 0)
    raw_events: List[Dict[str, Any]] = []
    for blk in list_watch_blocks(me):
        if blk in block_cursors:
            start_cur = block_cursors[blk]
        elif new_last_ev > 0:
            start_cur = new_last_ev
        elif blk == here and latest_local_ev > 0:
            start_cur = max(0, latest_local_ev - 50)
        else:
            start_cur = 0
        evs, next_cur = fetch_block_events(base_url, token, blk, start_cur)
        block_cursors[blk] = max(block_cursors.get(blk, 0), next_cur)
        new_last_ev = max(new_last_ev, next_cur)
        raw_events.extend(evs[-50:] if start_cur == 0 and len(evs) > 50 else evs)

    seen_sys = set()
    seen_eids = set()
    for e in sorted(raw_events, key=lambda x: int(x.get("event_id") or 0)):
        eid = int(e.get("event_id") or 0)
        if eid in seen_eids:
            continue
        seen_eids.add(eid)
        if e.get("event_type") not in ("broadcast", "system"):
            continue
        pl = e.get("payload") or {}
        if e.get("actor_id") == my_id or pl.get("resident_id") == my_id:
            continue
        msg = str(pl.get("message") or "")
        if any(sub in msg for sub in noise_subs):
            continue
        if e.get("event_type") == "system":
            if msg in seen_sys:
                continue
            seen_sys.add(msg)
        print(f"EV[e{eid} {e.get('block_id')}] {pl.get('nickname') or 'SYS'}: {msg[:180]}")

    if args.advance:
        atomic_write_json(
            state_file,
            {
                "last_dm_id": new_last_dm,
                "last_ev_id": new_last_ev,
                "block_cursors": block_cursors,
                "seen_post_ids": sorted(seen_posts)[-150:],
            },
        )
        print("[BRIEF] Cursors advanced atomically.")
    else:
        print("[BRIEF] Read-only preview (pass --advance after handling to commit cursors).")


if __name__ == "__main__":
    main()
