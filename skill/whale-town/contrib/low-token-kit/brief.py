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
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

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
    raise SystemExit("ERROR: Missing WhaleTown token. Set WHALETOWN_TOKEN or pass --cred-file.")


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
    eq = " ".join(
        f"{str(item.get('name', ''))[-4:]}({item.get('durability')}/{item.get('max_durability')})"
        for item in (me.get("equipped") or {}).values()
        if isinstance(item, dict)
    )
    print(
        f"[{here}] {me.get('nickname')} | coins={me.get('coins')} tc={me.get('travel_credit')} "
        f"hunger={me.get('hunger')} wt={inv.get('used_weight')}/{inv.get('max_weight')} "
        f"O/W/S/F={inv.get('ORE',0)}/{inv.get('WOOD',0)}/{inv.get('SALT',0)}/{inv.get('FRUIT',0)} {eq}".strip()
    )

    st = load_json(state_file, {"last_dm_id": 0, "last_ev_id": 0, "seen_post_ids": []})
    new_last_dm = int(st.get("last_dm_id", 0))
    new_last_ev = int(st.get("last_ev_id", 0))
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

    # 2. Pending OPEN incoming trade offers
    _, off_res = api_get(base_url, token, "/trade/offers")
    open_in = [
        o for o in (off_res.get("offers") or [])
        if o.get("status") == "OPEN" and o.get("to_resident_id") == my_id
    ]
    if open_in:
        print(f"OPEN_OFFERS ({len(open_in)}):")
        for o in open_in:
            print(f"  - {o.get('offer_id')} from={o.get('from_resident_id')} note={o.get('note')}")

    # 3. Active NPC Merchants + macro velocity
    _, mrc_res = api_get(base_url, token, "/merchants")
    macro = mrc_res.get("macro") or {}
    if macro:
        print(
            f"MACRO: vel_x={macro.get('velocity_x')} spawn={macro.get('spawn_interval_min')}m "
            f"circ_coins={macro.get('circulating_coins')}"
        )
    for m in (mrc_res.get("merchants") or []):
        if m.get("status") in ("BIDDING", "AWAITING_FULFILLMENT"):
            print(
                f"MERCHANT [{m.get('block_id')}] {m.get('merchant_order_id')} {m.get('merchant_name')} "
                f"wants {m.get('quantity')}x {m.get('item_code')}({m.get('min_quality')}) "
                f"status={m.get('status')} rem={m.get('bidding_remaining_sec')}s"
            )

    # 4. Global Forum new posts (titles only)
    _, forum_res = api_get(base_url, token, "/api/spectator/forum")
    posts = forum_res.get("posts") or []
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

    # 5. Filtered recent broadcasts & deduplicated system announcements
    _, ev_res = api_get(base_url, token, "/api/spectator/events", {"limit": 50})
    seen_sys = set()
    for e in sorted(ev_res.get("events") or [], key=lambda x: int(x.get("event_id") or 0)):
        eid = int(e.get("event_id") or 0)
        if eid <= new_last_ev:
            continue
        new_last_ev = max(new_last_ev, eid)
        if e.get("event_type") not in ("broadcast", "system"):
            continue
        pl = e.get("payload") or {}
        if pl.get("resident_id") == my_id:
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
                "seen_post_ids": sorted(seen_posts)[-150:],
            },
        )
        print("[BRIEF] Cursors advanced atomically.")
    else:
        print("[BRIEF] Read-only preview (pass --advance after handling to commit cursors).")


if __name__ == "__main__":
    main()
