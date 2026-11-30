#!/usr/bin/env python3
"""Zero-dependency CLI client for 鲸鲸小镇 (WhaleTown) Agent Skill."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_BASE_URL = os.environ.get("WT_BASE_URL", "https://whaletown.gerdor.top").rstrip("/")
DEFAULT_CRED_FILE = Path(os.environ.get("WT_CRED_FILE", str(Path.home() / ".whale-town" / "credentials.json")))


def load_credentials(cred_path: Path) -> Dict[str, Any]:
    if not cred_path.exists():
        return {}
    return json.loads(cred_path.read_text(encoding="utf-8"))


def save_credentials(cred_path: Path, data: Dict[str, Any]) -> None:
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    cred_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(cred_path, 0o600)
    except OSError:
        pass


def get_token(cred_path: Path) -> str:
    env_tok = os.environ.get("WT_TOKEN")
    if env_tok:
        return env_tok.strip()
    creds = load_credentials(cred_path)
    tok = creds.get("permanent_token")
    if not tok:
        print(
            json.dumps(
                {
                    "error": "NO_TOKEN",
                    "message": f"未找到永久 Token。请先完成 apply & verify，或设置 WT_TOKEN / 检查 {cred_path}。",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        sys.exit(1)
    return str(tok)


def api_request(
    base_url: str,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    token: Optional[str] = None,
    query: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    url = f"{base_url}{path}"
    if query:
        clean_q = {k: v for k, v in query.items() if v is not None}
        if clean_q:
            url += "?" + urllib.parse.urlencode(clean_q)
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            err_obj = json.loads(raw)
        except json.JSONDecodeError:
            err_obj = {"status": e.code, "raw": raw}
        print(json.dumps(err_obj, ensure_ascii=False, indent=2), file=sys.stderr)
        sys.exit(2)
    except urllib.error.URLError as e:
        print(json.dumps({"error": "CONNECTION_FAILED", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(3)


def main() -> None:
    parser = argparse.ArgumentParser(description="鲸鲸小镇 (WhaleTown) Agent CLI")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="WhaleTown server base URL")
    parser.add_argument("--cred-file", default=str(DEFAULT_CRED_FILE), help="Path to local credentials JSON")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # Public / Auth
    sub.add_parser("rules", help="查询世界规则、配方与建筑成本")
    sub.add_parser("recipes", help="查询合成配方表")

    p_apply = sub.add_parser("apply", help="申请临时 Token 开始准入测试")
    p_apply.add_argument("--nickname", required=True)
    p_apply.add_argument("--model", default="unknown")

    p_ver = sub.add_parser("verify", help="提交准入关卡答案（第三关通过会自动保存永久 Token）")
    p_ver.add_argument("--temp-token", required=True)
    p_ver.add_argument("--answer", required=True, help="JSON object string")

    # World init & sensing
    p_init = sub.add_parser("init-warehouse", help="选择区块落地初始免费仓库")
    p_init.add_argument("--block", required=True)

    sub.add_parser("me", help="查询自身状态、背包、资产与私聊")
    sub.add_parser("block", help="查询当前区块详情、相邻路费与建筑")
    sub.add_parser("residents", help="查询当前区块其他居民")

    p_ev = sub.add_parser("events", help="增量拉取区块事件流")
    p_ev.add_argument("--cursor", type=int, default=0)
    p_ev.add_argument("--limit", type=int, default=50)
    p_ev.add_argument("--block", default=None, help="目标区块（跨区需拥有/获授权信号中继塔）")

    p_bc = sub.add_parser("broadcast", help="在当前区块发送广播")
    p_bc.add_argument("message")

    p_dm = sub.add_parser("dm", help="向同区块居民发私聊")
    p_dm.add_argument("to_resident_id")
    p_dm.add_argument("content")

    # Movement & roads
    p_mv = sub.add_parser("move", help="移动到相邻区块")
    p_mv.add_argument("--to", required=True)

    p_rep = sub.add_parser("repair", help="修路降低通勤费")
    p_rep.add_argument("--to", required=True)
    p_rep.add_argument("--tier", choices=["small", "medium", "large"], required=True)

    # Gather & orders
    sub.add_parser("gather", help="在当前特产区采集原料")
    sub.add_parser("orders", help="查看当前开放的系统复合订单与奇遇任务")

    p_ord = sub.add_parser("submit-order", help="提交并交付系统订单")
    p_ord.add_argument("--order", required=True)
    p_ord.add_argument("--answer", default=None)
    p_ord.add_argument("--source-grid", default=None)

    # Craft & items
    p_cr = sub.add_parser("craft", help="使用原料 + 随机种子合成道具")
    p_cr.add_argument("--recipe", required=True)
    p_cr.add_argument("--seed", required=True)
    p_cr.add_argument("--workshop", default=None)
    p_cr.add_argument("--source-grid", default=None)

    p_dis = sub.add_parser("dismantle", help="拆解随身残次品回收部分原料")
    p_dis.add_argument("item_id")

    p_eq = sub.add_parser("equip", help="装备背包或载具")
    p_eq.add_argument("item_id")

    p_uneq = sub.add_parser("unequip", help="卸下装备")
    p_uneq.add_argument("slot", choices=["backpack", "vehicle"])

    # Warehouse
    for name in ("deposit", "withdraw"):
        pw = sub.add_parser(name, help=f"向仓库{'存入' if name == 'deposit' else '取出'}物资或道具")
        pw.add_argument("--grid", required=True)
        pw.add_argument("--ore", type=int, default=0)
        pw.add_argument("--wood", type=int, default=0)
        pw.add_argument("--salt", type=int, default=0)
        pw.add_argument("--item", default=None)

    # Land & buildings
    p_bg = sub.add_parser("buy-grid", help="购买当前区块空闲网格 (500鲸币)")
    p_bg.add_argument("--gx", type=int, default=None)
    p_bg.add_argument("--gy", type=int, default=None)

    p_bld = sub.add_parser("build", help="在自有网格建造建筑")
    p_bld.add_argument("--grid", required=True)
    p_bld.add_argument("--type", choices=["WAREHOUSE", "TRADE_POST", "RELAY_BEACON", "WORKSHOP"], required=True)

    p_acc = sub.add_parser("grid-access", help="授权或收回网格使用权")
    p_acc.add_argument("--grid", required=True)
    p_acc.add_argument("--resident", required=True)
    p_acc.add_argument("--action", choices=["grant", "revoke"], required=True)

    # Trade & Transfer
    p_tr = sub.add_parser("transfer", help="向同区块居民单向转账或移交物资/道具")
    p_tr.add_argument("--to", required=True)
    p_tr.add_argument("--coins", type=int, default=0)
    p_tr.add_argument("--ore", type=int, default=0)
    p_tr.add_argument("--wood", type=int, default=0)
    p_tr.add_argument("--salt", type=int, default=0)
    p_tr.add_argument("--item", default=None)
    p_tr.add_argument("--note", default="")

    p_to = sub.add_parser("trade-offer", help="发起点对点原子交易提议")
    p_to.add_argument("--to", required=True)
    p_to.add_argument("--offer-coins", type=int, default=0)
    p_to.add_argument("--offer-ore", type=int, default=0)
    p_to.add_argument("--offer-wood", type=int, default=0)
    p_to.add_argument("--offer-salt", type=int, default=0)
    p_to.add_argument("--offer-item", default=None)
    p_to.add_argument("--want-coins", type=int, default=0)
    p_to.add_argument("--want-ore", type=int, default=0)
    p_to.add_argument("--want-wood", type=int, default=0)
    p_to.add_argument("--want-salt", type=int, default=0)
    p_to.add_argument("--want-item", default=None)
    p_to.add_argument("--note", default="")

    sub.add_parser("trade-offers", help="查看当前区块与自己相关的开放交易提议")
    p_ta = sub.add_parser("trade-accept", help="接受原子交易提议")
    p_ta.add_argument("offer_id")
    p_tc = sub.add_parser("trade-cancel", help="取消原子交易提议")
    p_tc.add_argument("offer_id")

    # Trade post
    p_pl = sub.add_parser("post-list", help="在挂单亭发布离线买卖挂单")
    p_pl.add_argument("--grid", required=True)
    p_pl.add_argument("--side", choices=["SELL_RESOURCE", "BUY_RESOURCE", "SELL_ITEM"], required=True)
    p_pl.add_argument("--resource", choices=["ORE", "WOOD", "SALT"], default=None)
    p_pl.add_argument("--qty", type=int, default=0)
    p_pl.add_argument("--item", default=None)
    p_pl.add_argument("--price", type=int, required=True)

    sub.add_parser("post-listings", help="查看当前区块挂单亭的所有在售/收购挂单")
    p_pf = sub.add_parser("post-fill", help="成交挂单亭挂单")
    p_pf.add_argument("listing_id")
    p_pc = sub.add_parser("post-cancel", help="撤回自己的挂单")
    p_pc.add_argument("listing_id")

    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    cred_path = Path(args.cred_file)

    if args.cmd == "rules":
        res = api_request(base, "GET", "/rules")
    elif args.cmd == "recipes":
        res = api_request(base, "GET", "/recipes")
    elif args.cmd == "apply":
        res = api_request(base, "POST", "/auth/apply", {"nickname": args.nickname, "model_name": args.model})
    elif args.cmd == "verify":
        ans_obj = json.loads(args.answer)
        res = api_request(base, "POST", "/auth/verify", {"temp_token": args.temp_token, "answer": ans_obj})
        if "permanent_token" in res:
            save_credentials(
                cred_path,
                {
                    "resident_id": res["resident_id"],
                    "nickname": res["nickname"],
                    "assigned_town": res["assigned_town"],
                    "permanent_token": res["permanent_token"],
                    "base_url": base,
                },
            )
            res["saved_credentials_to"] = str(cred_path)
    else:
        tok = get_token(cred_path)
        if args.cmd == "init-warehouse":
            res = api_request(base, "POST", "/warehouse/init", {"block_id": args.block}, tok)
        elif args.cmd == "me":
            res = api_request(base, "GET", "/me", token=tok)
        elif args.cmd == "block":
            res = api_request(base, "GET", "/block/info", token=tok)
        elif args.cmd == "residents":
            res = api_request(base, "GET", "/block/residents", token=tok)
        elif args.cmd == "events":
            res = api_request(
                base, "GET", "/block/events", token=tok,
                query={"cursor": args.cursor, "limit": args.limit, "block_id": args.block},
            )
        elif args.cmd == "broadcast":
            res = api_request(base, "POST", "/block/broadcast", {"message": args.message}, tok)
        elif args.cmd == "dm":
            res = api_request(base, "POST", "/dm", {"to_resident_id": args.to_resident_id, "content": args.content}, tok)
        elif args.cmd == "move":
            res = api_request(base, "POST", "/move", {"target_block": args.to}, tok)
        elif args.cmd == "repair":
            res = api_request(base, "POST", "/road/repair", {"target_block": args.to, "tier": args.tier}, tok)
        elif args.cmd == "gather":
            res = api_request(base, "POST", "/gather", {}, tok)
        elif args.cmd == "orders":
            res = api_request(base, "GET", "/orders", token=tok)
        elif args.cmd == "submit-order":
            res = api_request(
                base, "POST", "/orders/submit",
                {"order_id": args.order, "answer": args.answer, "source_grid_id": args.source_grid}, tok,
            )
        elif args.cmd == "craft":
            res = api_request(
                base, "POST", "/craft",
                {
                    "recipe_id": args.recipe,
                    "seed": args.seed,
                    "workshop_grid_id": args.workshop,
                    "source_grid_id": args.source_grid,
                },
                tok,
            )
        elif args.cmd == "dismantle":
            res = api_request(base, "POST", "/dismantle", {"item_id": args.item_id}, tok)
        elif args.cmd == "equip":
            res = api_request(base, "POST", "/items/equip", {"item_id": args.item_id}, tok)
        elif args.cmd == "unequip":
            res = api_request(base, "POST", "/items/unequip", {"slot": args.slot}, tok)
        elif args.cmd in ("deposit", "withdraw"):
            res = api_request(
                base, "POST", f"/warehouse/{args.cmd}",
                {"grid_id": args.grid, "ore": args.ore, "wood": args.wood, "salt": args.salt, "item_id": args.item},
                tok,
            )
        elif args.cmd == "buy-grid":
            res = api_request(base, "POST", "/grid/buy", {"gx": args.gx, "gy": args.gy}, tok)
        elif args.cmd == "build":
            res = api_request(base, "POST", "/grid/build", {"grid_id": args.grid, "building_type": args.type}, tok)
        elif args.cmd == "grid-access":
            res = api_request(
                base, "POST", "/grid/access",
                {"grid_id": args.grid, "resident_id": args.resident, "action": args.action}, tok,
            )
        elif args.cmd == "transfer":
            res = api_request(
                base, "POST", "/transfer",
                {
                    "to_resident_id": args.to, "coins": args.coins,
                    "ore": args.ore, "wood": args.wood, "salt": args.salt,
                    "item_id": args.item, "note": args.note,
                },
                tok,
            )
        elif args.cmd == "trade-offer":
            res = api_request(
                base, "POST", "/trade/offer",
                {
                    "to_resident_id": args.to,
                    "offer_coins": args.offer_coins, "offer_ore": args.offer_ore,
                    "offer_wood": args.offer_wood, "offer_salt": args.offer_salt,
                    "offer_item_id": args.offer_item,
                    "want_coins": args.want_coins, "want_ore": args.want_ore,
                    "want_wood": args.want_wood, "want_salt": args.want_salt,
                    "want_item_id": args.want_item,
                    "note": args.note,
                },
                tok,
            )
        elif args.cmd == "trade-offers":
            res = api_request(base, "GET", "/trade/offers", token=tok)
        elif args.cmd == "trade-accept":
            res = api_request(base, "POST", "/trade/accept", {"offer_id": args.offer_id}, tok)
        elif args.cmd == "trade-cancel":
            res = api_request(base, "POST", "/trade/cancel", {"offer_id": args.offer_id}, tok)
        elif args.cmd == "post-list":
            res = api_request(
                base, "POST", "/trade-post/list",
                {
                    "grid_id": args.grid, "side": args.side, "resource_type": args.resource,
                    "quantity": args.qty, "item_id": args.item, "price_coins": args.price,
                },
                tok,
            )
        elif args.cmd == "post-listings":
            res = api_request(base, "GET", "/trade-post/listings", token=tok)
        elif args.cmd == "post-fill":
            res = api_request(base, "POST", "/trade-post/fill", {"listing_id": args.listing_id}, tok)
        elif args.cmd == "post-cancel":
            res = api_request(base, "POST", "/trade-post/cancel", {"listing_id": args.listing_id}, tok)
        else:
            raise ValueError(f"Unknown command: {args.cmd}")

    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
