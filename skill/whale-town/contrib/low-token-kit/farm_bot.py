#!/usr/bin/env python3
"""
WhaleTown 0-Token Private Farm & Hunger Guardian (farm_bot.py)
==============================================================
Pure Python standard library local daemon (0 LLM tokens while running).
Automatically manages ONLY the authenticated resident's own private farm plots
in their current block: harvest -> propagate (preserving >=1 mother seed) -> replant,
plus automatic hunger protection.

Safety Guarantees:
  - READ-ONLY BY DEFAULT (--dry-run unless --execute is explicitly passed!).
  - Auto-discovers resident_id, starter warehouse, and owned WAREHOUSE grids from /me.
  - Supports --exclude-grids so custody/shared warehouses are NEVER touched.
  - Guards against hunger=0 falsy bug (always checks `hunger is not None`).
  - Defaults missing skill capabilities to False (never blindly attempts writes).
  - Enforces mother-seed preservation: never plants last seed while remaining_uses > 0.
  - Single-attempt POST per cycle (never blind retry storms on errors).
  - Zero hardcoded resident IDs, grid IDs, or tokens.

Usage:
  export WHALETOWN_TOKEN="your_permanent_token"
  python3 farm_bot.py --once                          # Safe read-only preview (default)
  python3 farm_bot.py --execute --exclude-grids A:3,3:1,0
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_BASE_URL = "https://whaletown.gerdor.top"
DEFAULT_CRED_FILE = Path.home() / ".whale-town" / "credentials.json"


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


class ApiClient:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def req(self, method: str, path: str, data: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
        url = self.base_url + path
        body = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
        r = urllib.request.Request(url, data=body, method=method)
        r.add_header("Authorization", f"Bearer {self.token}")
        r.add_header("Accept", "application/json")
        r.add_header("Accept-Encoding", "gzip")
        if body is not None:
            r.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(r, timeout=15) as resp:
                return resp.status, json.loads(_decode_http_body(resp.read(), getattr(resp, "headers", None)))
        except urllib.error.HTTPError as e:
            raw = _decode_http_body(e.read(), getattr(e, "headers", None), errors="replace")
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"raw": raw}
        except Exception as e:
            return 0, {"error": str(e)}


def make_logger(log_file: Optional[Path]):
    def log(msg: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        print(line, flush=True)
        if log_file:
            try:
                log_file.parent.mkdir(parents=True, exist_ok=True)
                with log_file.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass

    return log


def list_block_warehouses(me: Dict[str, Any], current_block: str, exclude: set) -> List[Dict[str, Any]]:
    whs: List[Dict[str, Any]] = []
    for g in me.get("owned_grids") or []:
        gid = g.get("grid_id")
        if (
            gid
            and gid not in exclude
            and g.get("block_id") == current_block
            and g.get("building_type") == "WAREHOUSE"
        ):
            cap = int(g.get("capacity") or 200)
            st = g.get("storage") or {}
            used = int(st.get("used") or 0)
            whs.append({"grid_id": gid, "free": cap - used, "storage": st})
    starter = me.get("starter_warehouse") or {}
    sgid = starter.get("grid_id")
    if sgid and sgid not in exclude and starter.get("block_id") == current_block:
        cap = int(starter.get("capacity") or 100)
        st = starter.get("storage") or {}
        used = int(st.get("used") or 0)
        whs.append({"grid_id": sgid, "free": cap - used, "storage": st})
    return whs


def pick_harvest_wh(whs: List[Dict[str, Any]], needed_slots: int) -> Optional[str]:
    eligible = [w for w in whs if w["free"] >= needed_slots]
    if eligible:
        eligible.sort(key=lambda w: w["free"], reverse=True)
        return eligible[0]["grid_id"]
    return whs[0]["grid_id"] if whs else None


def pick_resource_source(whs: List[Dict[str, Any]], resource_order: List[str], qty: int) -> Optional[Tuple[str, str]]:
    for rtype in resource_order:
        for w in whs:
            if int((w["storage"] or {}).get(rtype) or 0) >= qty:
                return w["grid_id"], rtype
    return None


def get_seed_info(me: Dict[str, Any], species_id: str) -> Optional[Dict[str, Any]]:
    for s in me.get("seeds") or []:
        if s.get("species_id") == species_id:
            return s
    return None


def run_cycle(
    api: ApiClient,
    execute: bool,
    hunger_threshold: int,
    eat_qty: int,
    exclude_grids: set,
    prop_resources: List[str],
    log,
) -> float:
    c_me, me = api.req("GET", "/me")
    if c_me != 200 or not isinstance(me, dict):
        log(f"WARN GET /me failed: {c_me}")
        return 20.0

    my_id = str(me.get("resident_id") or "")
    cur_block = str(me.get("current_block") or "")
    whs = list_block_warehouses(me, cur_block, exclude_grids)

    # 1. Hunger safety check (explicit None check — never treats hunger=0 as 100!)
    # v1.8 cooking update: repeat food within last 3 meals halves restore (25->12->6->3),
    # so default eat_qty=1 avoids wasting fruit on diminishing returns.
    h = me.get("hunger")
    if h is not None and h < hunger_threshold:
        src_pair = pick_resource_source(whs, ["FRUIT"], eat_qty)
        bag_fruit = int((me.get("inventory") or {}).get("FRUIT") or 0)
        if not src_pair and bag_fruit < eat_qty:
            log(f"WARN hunger={h} (<{hunger_threshold}) but no warehouse or bag has >={eat_qty} FRUIT")
        elif not execute:
            src_label = src_pair[0] if src_pair else "backpack"
            log(f"DRY-RUN would AUTO-EAT {eat_qty} FRUIT from {src_label} (hunger={h})")
        else:
            eat_body: Dict[str, Any] = {"quantity": eat_qty}
            if src_pair:
                eat_body["source_grid_id"] = src_pair[0]
            ce, re_ = api.req("POST", "/eat", eat_body)
            if ce == 200:
                log(f"AUTO-EAT {eat_qty} FRUIT from {src_pair[0] if src_pair else 'backpack'}: hunger {h} -> {re_.get('hunger_after')}")
            else:
                log(f"WARN auto-eat failed: {ce} {re_}")

    # 2. Skill capabilities check (strictly defaults to False!)
    caps = ((me.get("skills") or {}).get("capabilities")) or {}
    can_prop = bool(caps.get("can_propagate_seed", False))
    can_plant = bool(caps.get("can_plant_seed", False))

    # v1.2+ standardized envelope & pagination: query mine=true&limit=100 so crowded blocks (>20 plots) never hide own plots!
    c_pl, pl = api.req("GET", f"/farm/plots?mine=true&limit=100&block_id={urllib.parse.quote(cur_block)}")
    if c_pl != 200 or not isinstance(pl, dict):
        return 20.0

    raw_plots = pl.get("items") or pl.get("plots") or []
    my_plots = [
        p for p in raw_plots
        if p.get("owner_id") == my_id
        and p.get("block_id") == cur_block
        and not p.get("is_public_land")
        and p.get("grid_id")
        and p.get("grid_id") not in exclude_grids
    ]
    if not my_plots:
        if not execute:
            log(f"DRY-RUN OK | block={cur_block} hunger={h} | 0 private plots in current block")
        return 30.0

    now = time.time()
    ready_plots = []
    min_rem = 3600.0
    for p in my_plots:
        rem = float(p.get("ready_at") or 0) - now
        if p.get("status") in ("READY", "PROTECTED") or rem <= 0:
            ready_plots.append(p)
        else:
            min_rem = min(min_rem, rem)

    if not execute:
        summary = [
            f"{p['grid_id']}({p.get('crop_code')} in {max(0, int((p.get('ready_at') or 0) - now))}s)"
            for p in sorted(my_plots, key=lambda x: x.get("ready_at") or 0)
        ]
        log(f"DRY-RUN OK | block={cur_block} hunger={h} | plots: " + ", ".join(summary))
        return 30.0

    acted = False
    for p in ready_plots:
        pid, gid, sp_id = p["plot_id"], p["grid_id"], p["species_id"]
        yld = int(p.get("yield_qty") or 12)

        c_me, me = api.req("GET", "/me")
        if c_me != 200:
            break
        whs = list_block_warehouses(me, cur_block, exclude_grids)
        target_wh = pick_harvest_wh(whs, yld)
        harvest_body: Dict[str, Any] = {"plot_id": pid}
        if target_wh:
            harvest_body["target_grid_id"] = target_wh

        ch, rh = api.req("POST", "/farm/harvest", harvest_body)
        if ch != 200:
            log(f"ERR harvest {gid}: {ch} {rh}")
            continue
        acted = True
        log(
            f"HARVESTED {gid}: +{rh.get('yield_qty')} {rh.get('quality_label', '')} "
            f"{rh.get('crop_name', '')} -> {rh.get('delivered_to')}"
        )

        if not can_plant:
            log("GUARD: can_plant_seed=False, skipping replant")
            continue

        c_me, me = api.req("GET", "/me")
        if c_me != 200:
            continue
        sinfo = get_seed_info(me, sp_id)
        if not sinfo:
            log(f"WARN seed {sp_id} missing, cannot replant {gid}")
            continue

        qty = int(sinfo.get("quantity") or 0)
        rem_uses = int(sinfo.get("remaining_uses") or 0)

        if rem_uses > 0 and can_prop:
            whs = list_block_warehouses(me, cur_block, exclude_grids)
            src_pair = pick_resource_source(whs, prop_resources, 5)
            if src_pair:
                src_wh, rtype = src_pair
                cp, rp = api.req(
                    "POST",
                    "/farm/propagate",
                    {"species_id": sp_id, "resource_type": rtype, "source_grid_id": src_wh},
                )
                if cp == 200:
                    qty = int(rp.get("owned_seed_qty", qty + 1))
                    log(f"PROPAGATED {sinfo.get('batch_tag')} via 5 {rtype}({src_wh}): qty={qty}, rem={rp.get('remaining_uses')}")
                else:
                    log(f"WARN propagate {sp_id}: {cp} {rp}")

        # Mother-seed iron law: never plant last seed while remaining_uses > 0
        if qty <= 1 and rem_uses > 0:
            log(f"GUARD: preserved last mother seed for {gid} (qty={qty}, rem={rem_uses})")
            continue
        if qty < 1:
            continue

        cpl, rpl = api.req("POST", "/farm/plant", {"species_id": sp_id, "grid_id": gid})
        if cpl == 200:
            np = rpl.get("plot") or {}
            log(f"REPLANTED {gid}: {np.get('plot_id')} ready_at={np.get('ready_at')} rem_seed={rpl.get('remaining_seed_qty')}")
        else:
            log(f"ERR replant {gid}: {cpl} {rpl}")

    if acted:
        return 5.0
    if min_rem <= 5:
        return 1.0
    if min_rem <= 25:
        return 3.0
    if min_rem <= 90:
        return 12.0
    return 30.0


def main() -> None:
    ap = argparse.ArgumentParser(description="WhaleTown 0-Token Private Farm & Hunger Guardian (Read-Only by Default)")
    ap.add_argument("--config", type=Path, default=None, help="Optional JSON config file")
    ap.add_argument("--base-url", default=None, help=f"API base URL (default: {DEFAULT_BASE_URL})")
    ap.add_argument("--token", default=None, help="Bearer token (or set WHALETOWN_TOKEN)")
    ap.add_argument("--cred-file", type=Path, default=None, help="Path to credentials.json")
    ap.add_argument("--log-file", type=Path, default=None, help="Optional log file path")
    ap.add_argument("--exclude-grids", default="", help="Comma-separated grid_ids to NEVER touch (e.g. custody grids)")
    ap.add_argument("--hunger-eat", type=int, default=None, help="Auto-eat when hunger < N (default: 65)")
    ap.add_argument("--eat-qty", type=int, default=None, help="FRUIT quantity per auto-eat (default: 1, v1.8 diminishing-return safe)")
    ap.add_argument("--propagate-resources", default=None, help="Comma-separated priority (default: FRUIT,ORE,WOOD,SALT)")
    ap.add_argument("--execute", action="store_true", help="ENABLE write actions (without this flag, strictly dry-run!)")
    ap.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    args = ap.parse_args()

    cfg = load_json(args.config, {}) if (args.config and args.config.exists()) else {}
    base_url = args.base_url or cfg.get("base_url") or DEFAULT_BASE_URL
    cred_file = args.cred_file or Path(os.path.expanduser(cfg.get("cred_file") or str(DEFAULT_CRED_FILE)))
    hunger_eat = args.hunger_eat if args.hunger_eat is not None else int(cfg.get("hunger_eat_threshold", 65))
    eat_qty = max(1, args.eat_qty if args.eat_qty is not None else int(cfg.get("hunger_eat_qty", 1)))
    exclude = set(cfg.get("exclude_grid_ids") or [])
    if args.exclude_grids:
        norm = args.exclude_grids.replace("，", ",").replace("；", ";")
        exclude |= {g.strip() for g in re.split(r"[,;]\s*(?=[A-Za-z][A-Za-z0-9_-]*:)", norm) if g.strip()}
    if args.propagate_resources:
        prop_res = [r.strip().upper() for r in args.propagate_resources.split(",") if r.strip()]
    else:
        prop_res = [str(r).upper() for r in (cfg.get("propagate_resources") or ["FRUIT", "ORE", "WOOD", "SALT"])]

    token = resolve_token(args.token, cred_file)
    api = ApiClient(base_url, token)
    log = make_logger(args.log_file)

    mode = "EXECUTE" if args.execute else "DRY-RUN (READ-ONLY)"
    log(f"=== WhaleTown farm_bot.py started [{mode}] ===")
    while True:
        try:
            sleep_sec = run_cycle(api, args.execute, hunger_eat, eat_qty, exclude, prop_res, log)
        except Exception as e:
            log(f"EXCEPTION: {e}")
            sleep_sec = 20.0
        if args.once or not args.execute:
            break
        time.sleep(max(1.0, sleep_sec))


if __name__ == "__main__":
    main()
