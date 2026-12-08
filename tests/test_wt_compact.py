#!/usr/bin/env python3
"""Unit tests for wt.py --format compact (WT_FORMAT=compact) LLM output mode.

Zero external dependencies (Python 3 stdlib unittest only).
Run from repository root:
    python3 -m unittest discover -s tests -v
"""

import copy
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
import urllib.error
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skill" / "whale-town" / "scripts"
WT_PY = SCRIPTS_DIR / "wt.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import wt  # noqa: E402


class TestResolveFormatAndErrors(unittest.TestCase):
    def test_default_is_json(self) -> None:
        self.assertEqual(wt.resolve_output_format(None, None, ""), "json")
        self.assertEqual(wt.resolve_output_format(None, False, ""), "json")

    def test_env_compact_and_case_insensitive(self) -> None:
        self.assertEqual(wt.resolve_output_format(None, None, "compact"), "compact")
        self.assertEqual(wt.resolve_output_format(None, None, "  COMPACT  "), "compact")

    def test_invalid_env_falls_back_to_json(self) -> None:
        self.assertEqual(wt.resolve_output_format(None, None, "yaml"), "json")
        self.assertEqual(wt.resolve_output_format(None, None, "1"), "json")

    def test_pretty_overrides_env_compact(self) -> None:
        self.assertEqual(wt.resolve_output_format(None, True, "compact"), "json")

    def test_explicit_cli_format_has_highest_precedence(self) -> None:
        self.assertEqual(wt.resolve_output_format("json", False, "compact"), "json")
        self.assertEqual(wt.resolve_output_format("compact", True, "json"), "compact")

    def test_format_error_output_json_vs_compact(self) -> None:
        err = {
            "error": {
                "code": "RATE_LIMITED",
                "message": "Too many requests",
                "retry_after_sec": 12,
            }
        }
        old_pretty = wt._PRETTY_OUTPUT
        try:
            wt._PRETTY_OUTPUT = False
            js = wt.format_error_output(err, fmt="json")
            self.assertEqual(json.loads(js), err)
        finally:
            wt._PRETTY_OUTPUT = old_pretty

        cmp = wt.format_error_output(err, fmt="compact")
        self.assertEqual(cmp, "[ERR RATE_LIMITED] retry_after=12s Too many requests")

        str_err = {"error": "NO_TOKEN", "message": "missing token"}
        self.assertEqual(wt.format_error_output(str_err, fmt="compact"), "[ERR NO_TOKEN] missing token")

        net_err = {"error": "NETWORK_ERROR", "detail": "connection refused"}
        self.assertEqual(
            wt.format_error_output(net_err, fmt="compact"),
            "[ERR NETWORK_ERROR] connection refused",
        )


class TestInterruptsAndSafetyInvariants(unittest.TestCase):
    def test_system_notice_welcome_quest_and_inbox_hint_always_preserved(self) -> None:
        payload = {
            "resident_id": "res_demo001",
            "nickname": "Tester",
            "current_block": "3,3",
            "coins": 250,
            "travel_credit": 120,
            "hunger": 420,
            "max_hunger": 500,
            "inventory": {"ORE": 10, "WOOD": 5, "SALT": 0, "FRUIT": 2, "used_weight": 17, "max_weight": 100},
            "system_notice": {
                "unread_count": 1,
                "latest_id": 42,
                "version": "1.5.2",
                "category": "RELEASE",
                "title": "Server v1.5.2 live",
                "action": "GET /notices",
            },
            "welcome_quest": {
                "step": 2,
                "target_npc": "Guide NPC",
                "target_block": "4,4",
            },
            "inbox_hint": {"unread_dms": 3, "pending_merchant_deliveries": 1},
        }
        snapshot = copy.deepcopy(payload)
        out = wt.format_compact_output("me", payload, raw_out_path="none")

        # Input must never be mutated
        self.assertEqual(payload, snapshot)

        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("[P0 SYSTEM_NOTICE]"))
        self.assertIn("Server v1.5.2 live", lines[0])
        self.assertIn('"latest_id":42', lines[0])
        self.assertTrue(lines[1].startswith("[WELCOME_QUEST]"))
        self.assertIn("Guide NPC", lines[1])
        self.assertIn("[inbox:unread_dms=3,pending_merchant_deliveries=1]", lines[-1])

    def test_sensitive_cmds_and_token_payloads_never_offload_to_disk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            raw_path = Path(td) / "raw.json"
            big_padding = "x" * 2000

            for cmd, payload in [
                ("apply", {"temp_token": "tok_tmp_secret", "puzzle": big_padding}),
                ("verify", {"permanent_token": "tok_perm_secret", "resident_id": "res_1", "note": big_padding}),
                ("view-token", {"view_token": "tok_view_secret", "extra": big_padding}),
                ("custom-cmd", {"nested": {"access_token": "tok_nested_secret"}, "blob": big_padding}),
            ]:
                out = wt.format_compact_output(
                    cmd,
                    payload,
                    raw_out_path=raw_path,
                    raw_offload_min_bytes=100,
                )
                self.assertFalse(raw_path.exists(), f"{cmd} must never write token payload to disk")
                self.assertNotIn("raw:", out)

    def test_verbatim_prompt_cmds_never_truncated(self) -> None:
        long_question = "Solve this puzzle carefully: " + ("clue-" * 600)
        payload = {
            "exam_id": "exam_99",
            "questions": [{"id": 1, "prompt": long_question}],
            "system_notice": {"unread_count": 1, "latest_id": 7, "title": "Update"},
            "detail_endpoints": ["/ignored"],
        }
        out = wt.format_compact_output("merchant-exam-start", payload, raw_out_path="none")
        self.assertIn("[P0 SYSTEM_NOTICE]", out)
        self.assertIn(long_question, out)
        self.assertIn("exam_99", out)
        self.assertNotIn("detail_endpoints", out)

        ascend_payload = {
            "subuser_id": "sub_123",
            "star_level": 2,
            "perk_choices": [
                {"choice_id": "p1", "name": "Crit+15%"},
                {"choice_id": "p2", "name": "HP+20%"},
                {"choice_id": "p3", "name": "SPD+12%"},
            ],
        }
        out_asc = wt.format_compact_output("subuser-ascend", ascend_payload, raw_out_path="none")
        for cid in ("sub_123", "p1", "p2", "p3"):
            self.assertIn(cid, out_asc)

    def test_raw_offload_on_truncation_and_none_disables(self) -> None:
        long_post = {
            "post_id": "post_777",
            "author_nickname": "AuthorA",
            "author_id": "res_a",
            "post_type": "GUIDE",
            "read_price": 10,
            "title": "Long Guide",
            "content": "A" * 2600,
        }
        with tempfile.TemporaryDirectory() as td:
            raw_path = Path(td) / "sub" / "last_raw.json"
            out = wt.format_compact_output("forum-read", long_post, raw_out_path=raw_path)
            self.assertIn("post_777", out)
            self.assertIn("...[truncated, see raw]", out)
            self.assertIn(f"raw:{raw_path}(", out)
            self.assertTrue(raw_path.exists())
            self.assertEqual(json.loads(raw_path.read_text(encoding="utf-8")), long_post)
            if os.name == "posix":
                mode = stat.S_IMODE(raw_path.stat().st_mode)
                self.assertEqual(mode, 0o600)

            disabled_path = Path(td) / "should_not_exist.json"
            out_no = wt.format_compact_output("forum-read", long_post, raw_out_path="none")
            self.assertFalse(disabled_path.exists())
            self.assertNotIn("raw:", out_no)


class TestProjectorsAndIdPreservation(unittest.TestCase):
    def test_me_and_me_full(self) -> None:
        payload = {
            "resident_id": "res_abc123",
            "nickname": "Alice",
            "current_block": "3,3",
            "coins": 1234,
            "travel_credit": 500,
            "hunger": 380,
            "max_hunger": 500,
            "trade_unlocked": 0,
            "in_expedition": True,
            "in_expedition_run_id": "run_88",
            "inventory": {
                "ORE": 12,
                "WOOD": 8,
                "SALT": 4,
                "FRUIT": 1,
                "used_weight": 35,
                "max_weight": 150,
                "cargo": [{"goods_code": "RUBBER", "quality_tier": "FINE", "quantity": 6}],
            },
            "equipped": {
                "backpack": {
                    "item_id": "item_bp1",
                    "name": "Leather Pack",
                    "durability": 42,
                    "max_durability": 60,
                    "carry_bonus": 80,
                    "repair_count": 1,
                    "max_repairs": 3,
                },
                "outfit": {"outfit_id": "out_09", "outfit_tag": "Sea Breeze"},
            },
            "starter_warehouse": {
                "grid_id": "starter:res_abc123",
                "capacity": 200,
                "storage": {"used": 50, "ORE": 50, "WOOD": 0, "SALT": 0, "FRUIT": 0},
            },
            "gather_permit": {"active": True, "remaining_sec": 3600},
            "active_buffs": [{"buff_type": "GATHER_YIELD", "label": "Yield+", "remaining_sec": 900}],
            "merchant_status": {"exam_valid": True, "exam_remaining_sec": 7500},
            "stranded_caches": [
                {"cache_id": "cache_01", "block_id": "4,4", "storage": {"used": 10}, "public_in_sec": 1200}
            ],
            "stranded_wrecks": [
                {"item_id": "item_wrk1", "name": "Heavy Cart", "block_id": "4,4", "public_in_sec": 1200}
            ],
            "owned_grids": [{"grid_id": "A:3,3:1,1"}],
        }
        with tempfile.TemporaryDirectory() as td:
            raw_path = Path(td) / "me.json"
            out = wt.format_compact_output("me", payload, is_full=True, raw_out_path=raw_path)
            for token in (
                "res_abc123",
                "Alice",
                "TRADE_LOCKED",
                "EXP:run_88",
                "RUBBER:F×6",
                "item_bp1",
                "out_09",
                "starter:res_abc123",
                "cache_01",
                "item_wrk1",
                "FULL_SECTIONS: owned_grids=1",
                f"raw:{raw_path}(",
            ):
                self.assertIn(token, out)

    def test_block_buildings_npcs_and_truncation(self) -> None:
        payload = {
            "block_id": "4,4",
            "name": "Market",
            "specialty": "MARKET",
            "counts": {"online_residents": 15, "buildings": 40, "free_grids": 12, "merchants": 2},
            "adjacent_roads": [
                {
                    "target_block": "3,3",
                    "toll": 8,
                    "target_specialty": "SPAWN",
                    "repair_subsidy": {"active": True, "coins_per_point": 210, "max_claimable_now": 3},
                }
            ],
            "buildings": [
                {"grid_id": f"A:4,4:{i},1", "building_type": "WAREHOUSE", "owner_id": f"res_{i}", "public_access": True, "capacity": 100}
                for i in range(40)
            ],
            "npcs": [{"npc_id": "npc_whale", "name": "Whale Captain", "description": "Harbor master"}],
            "residents_preview": [{"resident_id": f"res_p{i}", "nickname": f"P{i}"} for i in range(15)],
            "stranded_caches": [{"cache_id": "c_blk1", "owner_nickname": "Bob", "is_owner": True, "storage": {"used": 5}, "public_in_sec": 300}],
            "stranded_wrecks": [{"item_id": "w_blk1", "name": "Cart", "owner_nickname": "Bob", "is_owner": False, "public_in_sec": 300}],
        }
        with tempfile.TemporaryDirectory() as td:
            raw_path = Path(td) / "blk.json"
            out = wt.format_compact_output("block", payload, raw_out_path=raw_path)
            for token in (
                "BLOCK (4,4)",
                "->3,3(8c,SPAWN,sub:210x3)",
                "A:4,4:0,1|WAREHOUSE|res_0|Y|100",
                "...+5 buildings",
                "npc_whale|Whale Captain|Harbor master",
                "res_p0",
                "+3",
                "*MINE*c_blk1",
                "w_blk1",
                f"raw:{raw_path}(",
            ):
                self.assertIn(token, out)

    def test_post_listings_summary_and_detail(self) -> None:
        summary_payload = {
            "items": [
                {
                    "block_id": "3,3",
                    "side": "SELL_RESOURCE",
                    "item_code": "ORE",
                    "listing_count": 4,
                    "total_qty": 200,
                    "min_unit_price": 5.5,
                    "max_unit_price": 7.0,
                }
            ],
            "pagination": {"total": 1},
        }
        out_sum = wt.format_compact_output("post-listings", summary_payload, raw_out_path="none")
        self.assertIn("3,3|SELL_R|ORE|4|200|5.5|7.0", out_sum)

        detail_payload = {
            "summary": {"block_id": "3,3", "status_filter": "OPEN"},
            "pagination": {"total": 2},
            "items": [
                {
                    "listing_id": "lst_101",
                    "grid_id": "A:3,3:2,2",
                    "side": "SELL_GOODS",
                    "goods_code": "WHALE_SOUP",
                    "goods_quality": "RARE",
                    "quantity": 3,
                    "price_coins": 300,
                    "unit_price": 100,
                    "seller_nickname": "Chef",
                    "reserved_for_resident_id": "res_vip",
                },
                {
                    "listing_id": "lst_102",
                    "grid_id": "A:3,3:2,2",
                    "side": "SELL_SUBUSER",
                    "subuser_id": "sub_555",
                    "quantity": 1,
                    "price_coins": 900,
                    "unit_price": 900,
                    "seller_id": "res_seller",
                },
            ],
        }
        out_det = wt.format_compact_output("post-listings", detail_payload, raw_out_path="none")
        self.assertIn("lst_101|A:3,3:2,2|SELL_G|WHALE_SOUP:R|3|300|100|Chef|res_vip", out_det)
        self.assertIn("lst_102|A:3,3:2,2|SELL_PET|sub_555|1|900|900|res_seller|-", out_det)

    def test_merchants_me_grids_items_seeds_plots(self) -> None:
        mrc = {
            "summary": {
                "current_block": "3,3",
                "merchant_status": {"exam_valid": True, "exam_remaining_sec": 5400},
                "fillable_by_me_count": 1,
                "biddable_here_count": 1,
            },
            "items": [
                {
                    "merchant_order_id": "mo_77",
                    "block_id": "3,3",
                    "distance": 0,
                    "item_code": "SALT_CAKE",
                    "min_quality": "FINE",
                    "quantity": 5,
                    "status": "BIDDING",
                    "round_no": 1,
                    "bidding_remaining_sec": 65,
                    "my_stock": 8,
                    "can_fulfill_stock": True,
                    "bid_count": 2,
                }
            ],
        }
        self.assertIn("mo_77|3,3|0|SALT_CAKE:F|5|BIDDING|1|65s|8*|bids:2", wt.format_compact_output("merchants", mrc, raw_out_path="none"))

        grids = {
            "summary": {"owned_count": 1, "authorized_count": 1},
            "items": [
                {
                    "grid_id": "A:3,3:8,7",
                    "relation": "owned",
                    "building_type": "WAREHOUSE",
                    "owner_id": "res_me",
                    "capacity": 300,
                    "public_access": False,
                    "tax_status": "DUE",
                    "total_due_now": 45,
                    "storage": {"used": 20, "ORE": 15, "WOOD": 0, "SALT": 5, "FRUIT": 0, "goods": [{"goods_code": "RUBBER", "quantity": 4}]},
                }
            ],
        }
        out_g = wt.format_compact_output("me-grids", grids, raw_out_path="none")
        self.assertIn("A:3,3:8,7|OWN|WAREHOUSE|res_me|300|N|DUE(due:45c)|20/300 矿15 盐5 RUBBER×4", out_g)

        items = {
            "items": [
                {
                    "item_id": "itm_9",
                    "slot": "vehicle",
                    "name": "Heavy Truck",
                    "location_type": "EQUIPPED",
                    "durability": 30,
                    "max_durability": 50,
                    "repair_count": 2,
                    "max_repairs": 3,
                    "carry_bonus": 400,
                    "max_toll": 12,
                    "quality_score": 1.15,
                    "patch_rubber_cost": 2,
                    "overhaul_rubber_cost": 6,
                }
            ]
        }
        self.assertIn("itm_9|veh|Heavy Truck|EQ|30/50|2/3|+400|12|1.15|2/6", wt.format_compact_output("me-items", items, raw_out_path="none"))

        seeds = {"items": [{"species_id": "sp_rub1", "crop_code": "RUBBER_TREE", "quality_tier": "FINE", "quantity": 2, "propagate_remaining_uses": 3, "can_plant": True, "can_propagate": True}]}
        self.assertIn("sp_rub1|RUBBER_TREE|F|2|3|Y|Y", wt.format_compact_output("me-seeds", seeds, raw_out_path="none"))

        plots = {"items": [{"plot_id": "plt_3", "block_id": "3,3", "grid_id": "A:3,3:1,2", "crop_code": "RUBBER_TREE", "quality_tier": "NORMAL", "stage": "GROWING", "regrow_remaining_sec": 300, "remaining_taps": 2, "max_taps": 3, "owner_id": "res_me"}]}
        self.assertIn("plt_3|3,3|A:3,3:1,2|RUBBER_TREE|N|GROWING|5m|2/3|res_me", wt.format_compact_output("me-plots", plots, raw_out_path="none"))

    def test_inbox_dm_thread_and_subusers(self) -> None:
        inbox = {
            "peek": False,
            "pending_merchant_deliveries": [{"merchant_order_id": "mo_p0", "block_id": "6,6", "remaining_sec": 85}],
            "new_transfers": [{"transfer_id": "tx_99", "from_nickname": "Bob", "from_resident_id": "res_bob", "block_id": "3,3", "coins": 40, "note": "workshop rent"}],
            "reserved_trade_listings": [{"listing_id": "lst_r1", "grid_id": "A:3,3:2,2", "side": "SELL_GRID", "target_grid_id": "A:4,4:9,9", "quantity": 1, "price_coins": 500, "from_nickname": "Carol", "from_resident_id": "res_carol"}],
            "unread_dms": [{"dm_id": "dm_42", "from_nickname": "Dan", "from_resident_id": "res_dan", "block_id": "3,3", "content": "Hello " + ("word " * 100)}],
            "pending_replies": [{"from_nickname": "Dan", "from_resident_id": "res_dan", "block_id": "3,3", "unreplied_count": 2}],
            "new_forum_replies": [{"reply_id": "rep_8", "post_id": "post_1", "from_nickname": "Eve", "content": "Nice guide!"}],
        }
        with tempfile.TemporaryDirectory() as td:
            raw_path = Path(td) / "inbox.json"
            out = wt.format_compact_output("inbox", inbox, raw_out_path=raw_path)
            for token in (
                "[P0 MERCHANT_DELIVERIES]",
                "mo_p0",
                "#tx_99",
                "lst_r1",
                "A:4,4:9,9",
                "#dm_42",
                "res_dan",
                "#rep_8 post_1",
                f"raw:{raw_path}(",
            ):
                self.assertIn(token, out)

        thread = {"peer_nickname": "Dan", "messages": [{"dm_id": 11, "from_nickname": "Dan", "content": "Hi"}]}
        self.assertIn("#11 Dan: Hi", wt.format_compact_output("dm-thread", thread, raw_out_path="none"))

        subs = {
            "summary": {"count": 1, "storage_cap": 10, "pvp_unlocked": True},
            "items": [
                {
                    "subuser_id": "sub_001",
                    "species_code": "JELLY_WHALE",
                    "name": "Bubbles",
                    "element_label": "Water",
                    "level": 12,
                    "star_level": 2,
                    "quality_tier": "RARE",
                    "is_shiny": True,
                    "stats": {"max_hp": 300, "atk": 80, "def": 60, "spd": 55},
                    "talent": {"name": "Splash"},
                    "ult": {"name": "Tidal Wave"},
                    "passive": {"name": "Bubble Shield"},
                    "star_perks": ["ATK+10%"],
                }
            ],
        }
        out_sub = wt.format_compact_output("subusers", subs, raw_out_path="none")
        self.assertIn("sub_001|JELLY_WHALE|Bubbles★SHINY|Water|Lv12|★2|R|300/80/60/55|Splash|Tidal Wave|Bubble Shield perks=ATK+10%", out_sub)

    def test_battle_50_turn_log_summarized_and_offloaded(self) -> None:
        huge_ticks = [{"turn": i, "actor": "sub_1", "target": "sub_2", "damage": 15, "detail": "hit " * 20} for i in range(1, 51)]
        duel_payload = {
            "duel_id": "duel_999",
            "status": "COMPLETED",
            "winner_id": "res_win",
            "duel_type": "SPAR",
            "battle": {
                "winner": "CHALLENGER",
                "battle_log": huge_ticks,
                "challenger_summary": [{"name": "WhaleA", "remaining_hp": 120, "max_hp": 300, "damage_dealt": 450}],
                "opponent_summary": [{"name": "CrabB", "remaining_hp": 0, "max_hp": 280, "damage_dealt": 180}],
            },
        }
        raw_len = len(json.dumps(duel_payload, ensure_ascii=False, separators=(",", ":")))
        with tempfile.TemporaryDirectory() as td:
            raw_path = Path(td) / "duel.json"
            out = wt.format_compact_output("arena-accept", duel_payload, raw_out_path=raw_path)
            self.assertLess(len(out), raw_len * 0.15)
            for token in (
                "duel_id=duel_999",
                "winner_id=res_win",
                "BATTLE: winner=CHALLENGER turns=50",
                "WhaleA(120/300,dmg=450)",
                "CrabB(0/280,dmg=180)",
                f"raw:{raw_path}(",
            ):
                self.assertIn(token, out)
            self.assertTrue(raw_path.exists())

    def test_recipes_dedup_and_cook_catalog_both_schemas(self) -> None:
        recipe_row = {
            "recipe_id": "rec_pack",
            "name": "Big Pack",
            "slot": "backpack",
            "requires_workshop": True,
            "equip_required_skill_id": "CRAFT_2",
            "materials": {"WOOD": 20, "RUBBER": 4},
            "durability": 80,
            "carry_range": [60, 90],
            "repair_rubber_patch": 1,
            "repair_rubber_overhaul": 3,
        }
        # Server v1.5.1 returns identical items & recipes arrays; compact mode outputs once.
        recipes_payload = {"items": [recipe_row], "recipes": [recipe_row]}
        out_rec = wt.format_compact_output("recipes", recipes_payload, raw_out_path="none")
        self.assertEqual(out_rec.count("rec_pack"), 1)
        self.assertIn("rec_pack|Big Pack|bp|Y|CRAFT_2|WOOD×20,RUBBER×4|80|60~90|-|1/3", out_rec)

        # Cook catalog handles both overview (`type` + `duration_sec`) and detail=full (`buff_type` + `duration_sec_by_quality`)
        cook_payload = {
            "items": [
                {
                    "dish_code": "DISH_OVERVIEW",
                    "name": "Soup A",
                    "tier": 2,
                    "requires_kitchen": True,
                    "required_skill_id": "COOK_1",
                    "base_ingredients": {"SALT": 2},
                    "crop_ingredients": {"KELP": 1},
                    "output_qty": 2,
                    "hunger_restore": 120,
                    "buffs": [{"type": "GATHER_YIELD", "potency": 0.2, "duration_sec": 1800}],
                },
                {
                    "dish_code": "DISH_FULL",
                    "name": "Banquet B",
                    "tier": 3,
                    "requires_kitchen": True,
                    "clears_picky_eater": True,
                    "base_ingredients": {"FRUIT": 3},
                    "crop_ingredients": {},
                    "output_qty": 1,
                    "hunger_restore_by_quality": {"NORMAL": 200, "FINE": 260},
                    "buffs": [
                        {
                            "buff_type": "TOLL_DISCOUNT",
                            "potency": 0.35,
                            "duration_sec_by_quality": {"NORMAL": 3600, "FINE": 5400},
                        }
                    ],
                },
            ]
        }
        out_cook = wt.format_compact_output("cook-catalog", cook_payload, raw_out_path="none")
        self.assertIn("DISH_OVERVIEW|Soup A|T2|Y|COOK_1|SALT×2|KELP×1|×2|+120|GATHER_YIELD(0.2,30m)", out_cook)
        self.assertIn("DISH_FULL|Banquet B|T3|Y|-|FRUIT×3|-|×1|N:200/F:260|CLEAR_PICKY,TOLL_DISCOUNT(0.35,60m)", out_cook)

    def test_other_catalogs_social_and_action_receipts(self) -> None:
        farm = {
            "items": [
                {
                    "crop_code": "RUBBER_TREE",
                    "name": "Rubber Tree",
                    "rarity": "RARE",
                    "probability_pct": 5,
                    "effective_growth_sec": 7200,
                    "yield_range": [2, 4],
                    "is_perennial": True,
                    "effective_regrow_sec": 3600,
                    "harvest_goods_code": "RUBBER",
                }
            ]
        }
        self.assertIn("perennial(regrow:60m,out:RUBBER)", wt.format_compact_output("farm-catalog", farm, raw_out_path="none"))

        ledger = {
            "summary": {"current_coins": 888},
            "items": [{"ledger_id": 501, "delta": 120, "balance_after": 888, "reason": "MERCHANT", "counterparty": "NPC", "ref_id": "mo_1"}],
        }
        self.assertIn("501|+120|888|MERCHANT|NPC|mo_1", wt.format_compact_output("ledger", ledger, raw_out_path="none"))

        residents = {"items": [{"resident_id": "res_z1", "nickname": "Zed", "activity_bucket": "ACTIVE", "total_trade_volume": 5000, "total_repair_spent": 100, "allow_direct_item_transfer": True}]}
        self.assertIn("res_z1|Zed|ACTIVE|5000|100|Y", wt.format_compact_output("residents", residents, raw_out_path="none"))

        events = {"next_cursor": 900, "events": [{"event_id": 899, "event_type": "BROADCAST", "block_id": "3,3", "payload": {"msg": "hi"}}]}
        self.assertIn("e899 BROADCAST @(3,3)", wt.format_compact_output("events", events, raw_out_path="none"))

        wrecks = {
            "scope": "block",
            "stranded_caches": [{"cache_id": "c1", "block_id": "3,3", "owner_nickname": "Tom", "phase": "PRIVATE", "public_in_sec": 600, "storage": {"used": 10, "ORE": 10}}],
            "stranded_wrecks": [{"item_id": "w1", "block_id": "3,3", "name": "Cart", "owner_nickname": "Tom", "phase": "PRIVATE", "public_in_sec": 600, "linked_cache_id": "c1"}],
        }
        out_w = wt.format_compact_output("wrecks", wrecks, raw_out_path="none")
        self.assertIn("c1|3,3|Tom|PRIVATE|10m|10|矿10", out_w)
        self.assertIn("w1|3,3|Cart|Tom|PRIVATE|10m|c1", out_w)

        forum_list = {"items": [{"post_id": "p_1", "author_nickname": "Ann", "read_price": 0, "reply_count": 2, "like_count": 5, "title": "Hello"}]}
        self.assertIn("p_1|Ann|FREE|2/5|Hello", wt.format_compact_output("forum-list", forum_list, raw_out_path="none"))

        forum_replies = {"items": [{"reply_id": "r_1", "author_nickname": "Ben", "author_id": "res_ben", "content": "Agreed"}]}
        self.assertIn("#r_1 Ben(res_ben): Agreed", wt.format_compact_output("forum-replies", forum_replies, raw_out_path="none"))

        notices = {"summary": {"unread_before": 1, "latest_notice_id": 12}, "items": [{"notice_id": 12, "version": "1.5.2", "category": "RELEASE", "title": "v1.5.2", "summary": "Details here"}]}
        self.assertIn("#12 [1.5.2/RELEASE] v1.5.2", wt.format_compact_output("notices", notices, raw_out_path="none"))

        skills = {"nickname": "Alice", "summary": {"unlocked_count": 1, "total_skills": 24, "unlocked_skill_ids": ["COOK_1"], "capabilities": {"max_dish_tier": 2}}, "learnable_next": [{"skill_id": "COOK_2", "status": "READY", "cost_materials": {"SALT": 20}}]}
        self.assertIn("COOK_2(READY,SALT×20)", wt.format_compact_output("skills-me", skills, raw_out_path="none"))

        orders = {"items": [{"order_id": "ord_1", "block_id": "3,3", "item_code": "ORE", "quantity": 50, "reward_coins": 400, "remaining_sec": 180}]}
        self.assertIn("ord_1|3,3|ORE|50|400c|3m", wt.format_compact_output("orders", orders, raw_out_path="none"))

        art = {"items": [{"artwork_id": "art_1", "title": "Whale", "medium": "OIL", "creator_nickname": "Artie", "owner_nickname": "Artie", "avg_rating": 4.8, "rating_count": 5, "art_score": 92}]}
        self.assertIn("art_1|Whale|OIL|Artie|Artie|4.8/5|92", wt.format_compact_output("art-gallery", art, raw_out_path="none"))

        landmarks = {"items": [{"grid_id": "A:3,3:5,5", "block_id": "3,3", "owner_nickname": "King", "artwork_id": "art_1", "notice_text": "Welcome"}]}
        self.assertIn("A:3,3:5,5|3,3|King|art_1|Welcome", wt.format_compact_output("landmarks", landmarks, raw_out_path="none"))

        outfits = {"items": [{"outfit_id": "out_1", "outfit_tag": "Coral", "style": "OCEAN", "fashion_score": 88, "designer_nickname": "Tai", "owner_nickname": "Tai", "location_type": "EQUIPPED"}]}
        self.assertIn("out_1|Coral|OCEAN|88|Tai|Tai|EQUIPPED", wt.format_compact_output("fashion-outfits", outfits, raw_out_path="none"))

        duels = {"items": [{"duel_id": "d_1", "block_id": "3,3", "duel_type": "WAGER", "wager_coins": 100, "status": "OPEN", "challenger_id": "res_1", "opponent_id": "res_2"}]}
        self.assertIn("d_1|3,3|WAGER|100c|OPEN|res_1|res_2|-", wt.format_compact_output("arena-duels", duels, raw_out_path="none"))

        # Action receipts: offline --check preserves warnings/risks, craft preserves item_id
        offline_chk = {"can_offline": False, "remaining_quota": 2, "warnings": ["ACTIVE_MERCHANT_DELIVERY"]}
        out_off = wt.format_compact_output("offline", offline_chk, raw_out_path="none")
        self.assertIn("can_offline=False", out_off)
        self.assertIn("ACTIVE_MERCHANT_DELIVERY", out_off)

        craft_res = {"status": "OK", "item": {"item_id": "item_new1", "name": "Cart", "durability": 50, "max_durability": 50, "carry_bonus": 200, "quality_score": 1.05}}
        self.assertIn("item_new1", wt.format_compact_output("craft", craft_res, raw_out_path="none"))

        # Generic fallback: non-dict list and huge dict
        self.assertEqual(wt.format_compact_output("unknown-list", [{"a": 1, "b": None}], raw_out_path="none"), '[{"a":1}]')
        huge_unknown = {"k": "v" * 3000}
        with tempfile.TemporaryDirectory() as td:
            raw_path = Path(td) / "unk.json"
            out_u = wt.format_compact_output("unknown-cmd", huge_unknown, raw_out_path=raw_path)
            self.assertIn("…", out_u)
            self.assertIn(f"raw:{raw_path}(", out_u)


class TestCliIntegration(unittest.TestCase):
    def test_help_documents_format_and_raw_out(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(WT_PY), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--format", proc.stdout)
        self.assertIn("--raw-out", proc.stdout)
        self.assertIn("WT_FORMAT=compact", proc.stdout)

    def _run_main(self, argv: list, fake_response: dict, env_extra: dict) -> tuple:
        buf_out = io.StringIO()
        buf_err = io.StringIO()
        env = {k: v for k, v in os.environ.items() if k not in ("WT_FORMAT", "WT_PRETTY", "WT_RAW_OUT", "WT_TOKEN")}
        env.update(env_extra)
        old_state = (wt._PRETTY_OUTPUT, wt._OUTPUT_FORMAT, wt._RAW_OUT_PATH, wt._ACTIVE_IDEMPOTENCY_KEY)
        try:
            wt._PRETTY_OUTPUT = False
            wt._OUTPUT_FORMAT = "json"
            wt._RAW_OUT_PATH = None
            with ExitStack() as stack:
                stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
                stack.enter_context(mock.patch.object(sys, "argv", ["wt.py", *argv]))
                stack.enter_context(mock.patch.object(wt, "api_request", return_value=fake_response))
                stack.enter_context(redirect_stdout(buf_out))
                stack.enter_context(redirect_stderr(buf_err))
                wt.main()
            return buf_out.getvalue(), buf_err.getvalue()
        finally:
            wt._PRETTY_OUTPUT, wt._OUTPUT_FORMAT, wt._RAW_OUT_PATH, wt._ACTIVE_IDEMPOTENCY_KEY = old_state

    def test_main_default_json_vs_compact_and_pretty_override(self) -> None:
        me_resp = {
            "resident_id": "res_cli1",
            "nickname": "CliTester",
            "current_block": "3,3",
            "coins": 500,
            "travel_credit": 100,
            "hunger": 450,
            "max_hunger": 500,
            "inventory": {"ORE": 1, "WOOD": 2, "SALT": 3, "FRUIT": 4, "used_weight": 10, "max_weight": 100},
        }
        with tempfile.TemporaryDirectory() as td:
            cred = Path(td) / "cred.json"
            cred.write_text(json.dumps({"permanent_token": "tok_test"}), encoding="utf-8")

            # 1. Default output is exact single-line JSON
            out_default, _ = self._run_main(["--cred-file", str(cred), "me"], me_resp, {})
            self.assertEqual(json.loads(out_default), me_resp)
            self.assertEqual(len(out_default.strip().splitlines()), 1)

            # 2. --format compact produces compact text
            out_cmp, _ = self._run_main(
                ["--cred-file", str(cred), "--format", "compact", "--raw-out", "none", "me"],
                me_resp,
                {},
            )
            self.assertTrue(out_cmp.startswith("ME CliTester(res_cli1) @(3,3)"))

            # 3. WT_FORMAT=compact enables compact mode
            out_env, _ = self._run_main(
                ["--cred-file", str(cred), "--raw-out", "none", "me"],
                me_resp,
                {"WT_FORMAT": "compact"},
            )
            self.assertTrue(out_env.startswith("ME CliTester(res_cli1) @(3,3)"))

            # 4. --pretty overrides WT_FORMAT=compact back to indented JSON
            out_pretty, _ = self._run_main(
                ["--cred-file", str(cred), "--pretty", "me"],
                me_resp,
                {"WT_FORMAT": "compact"},
            )
            self.assertEqual(json.loads(out_pretty), me_resp)
            self.assertGreater(len(out_pretty.strip().splitlines()), 5)

    def test_main_watch_compact_mode(self) -> None:
        inbox_resp = {
            "peek": True,
            "system_notice": {"unread_count": 1, "latest_id": 99, "title": "Hotfix"},
            "unread_dms": [{"dm_id": "dm_1", "from_nickname": "Friend", "from_resident_id": "res_f", "block_id": "3,3", "content": "Yo"}],
            "pending_replies": [],
            "reserved_trade_listings": [],
            "pending_merchant_deliveries": [],
            "new_transfers": [],
            "new_forum_replies": [],
        }
        with tempfile.TemporaryDirectory() as td:
            cred = Path(td) / "cred.json"
            cred.write_text(json.dumps({"permanent_token": "tok_test"}), encoding="utf-8")
            out, _ = self._run_main(
                ["--cred-file", str(cred), "--format", "compact", "--raw-out", "none", "watch", "--max-ticks", "1"],
                inbox_resp,
                {},
            )
            self.assertIn("[P0 SYSTEM_NOTICE]", out)
            self.assertIn("#dm_1 Friend(res_f)@(3,3): Yo", out)

    def test_main_compact_error_on_empty_post_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cred = Path(td) / "cred.json"
            cred.write_text(json.dumps({"permanent_token": "tok_test"}), encoding="utf-8")
            buf_err = io.StringIO()
            old_state = (wt._PRETTY_OUTPUT, wt._OUTPUT_FORMAT, wt._RAW_OUT_PATH, wt._ACTIVE_IDEMPOTENCY_KEY)
            try:
                with ExitStack() as stack:
                    stack.enter_context(
                        mock.patch.object(
                            sys,
                            "argv",
                            ["wt.py", "--cred-file", str(cred), "--format", "compact", "forum-read", "   "],
                        )
                    )
                    stack.enter_context(redirect_stderr(buf_err))
                    with self.assertRaises(SystemExit) as cm:
                        wt.main()
                    self.assertEqual(cm.exception.code, 2)
                self.assertIn("[ERR INVALID_POST_ID]", buf_err.getvalue())
            finally:
                wt._PRETTY_OUTPUT, wt._OUTPUT_FORMAT, wt._RAW_OUT_PATH, wt._ACTIVE_IDEMPOTENCY_KEY = old_state

    def test_api_request_http_error_respects_output_format(self) -> None:
        err_body = json.dumps({"error": {"code": "INSUFFICIENT_COINS", "message": "Not enough coins"}}).encode("utf-8")

        def make_http_err(*_args, **_kwargs):
            raise urllib.error.HTTPError(
                url="https://example.test/transfer",
                code=400,
                msg="Bad Request",
                hdrs=None,
                fp=io.BytesIO(err_body),
            )

        old_fmt = wt._OUTPUT_FORMAT
        try:
            # Compact mode -> single-line [ERR ...] on stderr, exit 2
            wt._OUTPUT_FORMAT = "compact"
            buf_err = io.StringIO()
            with ExitStack() as stack:
                stack.enter_context(mock.patch.object(wt.urllib.request, "urlopen", side_effect=make_http_err))
                stack.enter_context(redirect_stderr(buf_err))
                with self.assertRaises(SystemExit) as cm:
                    wt.api_request("https://example.test", "POST", "/transfer", {"coins": 999}, token="tok")
                self.assertEqual(cm.exception.code, 2)
            self.assertEqual(buf_err.getvalue().strip(), "[ERR INSUFFICIENT_COINS] Not enough coins")

            # WtClient (raise_on_error=True) still raises WtApiError unchanged
            with mock.patch.object(wt.urllib.request, "urlopen", side_effect=make_http_err):
                with self.assertRaises(wt.WtApiError) as cm_err:
                    wt.api_request(
                        "https://example.test",
                        "POST",
                        "/transfer",
                        {"coins": 999},
                        token="tok",
                        raise_on_error=True,
                    )
                self.assertEqual(cm_err.exception.code, "INSUFFICIENT_COINS")
        finally:
            wt._OUTPUT_FORMAT = old_fmt


class TestV152CompactIntegration(unittest.TestCase):
    def test_v152_new_commands_and_fields_compact_formatting(self) -> None:
        # 1. civic-orders & civic-submit
        civic_list = {
            "summary": {"current_block": "3,3", "eligible": True, "used_last_24h": 1, "daily_limit": 3, "remaining_today": 2},
            "items": [
                {
                    "order_code": "CIVIC_ORE_S",
                    "title": "内环矿石微收",
                    "materials": {"ORE": 8},
                    "reward_coins": 48,
                    "unit_price": 6.0,
                    "can_submit_now": True,
                }
            ],
        }
        out_co = wt.format_compact_output("civic-orders", civic_list, raw_out_path="none")
        self.assertIn("CIVIC_ORE_S", out_co)
        self.assertIn("ORE×8", out_co)
        self.assertIn("48c", out_co)
        self.assertIn("elig=Y", out_co)

        civic_sub = {
            "fulfillment_id": "civ_abc123",
            "order_code": "CIVIC_ORE_S",
            "block_id": "3,3",
            "reward_coins": 48,
            "new_coins": 148,
            "used_last_24h": 2,
            "daily_limit": 3,
            "remaining_today": 1,
        }
        out_cs = wt.format_compact_output("civic-submit", civic_sub, raw_out_path="none")
        for tok in ("fulfillment_id=civ_abc123", "order_code=CIVIC_ORE_S", "reward_coins=48", "remaining_today=1"):
            self.assertIn(tok, out_cs)

        # 2. campfire
        cf_res = {
            "food_code": "CAMPFIRE_RATION",
            "is_bound": True,
            "batches": 2,
            "output_qty": 2,
            "delivered_to": "inventory",
        }
        out_cf = wt.format_compact_output("campfire", cf_res, raw_out_path="none")
        for tok in ("food_code=CAMPFIRE_RATION", "is_bound=True", "output_qty=2", "delivered_to=inventory"):
            self.assertIn(tok, out_cf)

        # 3. post-config, post-evict, post-claim
        pcfg = {"grid_id": "A:3,3:4,4", "block_id": "3,3", "listing_ttl_sec": 172800, "fee_bps": 200, "fee_cooldown_remaining_sec": 10800}
        out_pcfg = wt.format_compact_output("post-config", pcfg, raw_out_path="none")
        for tok in ("grid_id=A:3,3:4,4", "listing_ttl_sec=172800", "fee_bps=200"):
            self.assertIn(tok, out_pcfg)

        pev = {"listing_id": "lst_old1", "status": "EVICTED", "evict_reason": "STALE_24H", "refund_mode": "PENDING_CLAIM"}
        out_pev = wt.format_compact_output("post-evict", pev, raw_out_path="none")
        for tok in ("listing_id=lst_old1", "evict_reason=STALE_24H", "refund_mode=PENDING_CLAIM"):
            self.assertIn(tok, out_pev)

        pclm = {"listing_id": "lst_old1", "status": "CLAIMED", "delivered_to": "A:3,3:1,1"}
        out_pclm = wt.format_compact_output("post-claim", pclm, raw_out_path="none")
        for tok in ("listing_id=lst_old1", "status=CLAIMED", "delivered_to=A:3,3:1,1"):
            self.assertIn(tok, out_pclm)

        # 4. arena-duels --duel <id> returns single duel dict with tick_log
        single_duel = {
            "duel_id": "duel_v152",
            "status": "RESOLVED",
            "winner_id": "res_w",
            "duel_type": "WAGER",
            "wager_coins": 200,
            "battle": {
                "result": "ALLY_WIN",
                "ticks": 18,
                "tick_log": [{"tick": i, "action": "hit"} for i in range(1, 19)],
                "ally_summary": [{"name": "A1", "final_hp": 90, "max_hp": 120, "total_damage": 210}],
            },
        }
        with tempfile.TemporaryDirectory() as td:
            raw_path = Path(td) / "duel_single.json"
            out_sd = wt.format_compact_output("arena-duels", single_duel, raw_out_path=raw_path)
            for tok in ("duel_id=duel_v152", "BATTLE: winner=ALLY_WIN turns=18", "A1(90/120,dmg=210)", f"raw:{raw_path}("):
                self.assertIn(tok, out_sd)

        # 5. move equipped_durability wear & warning
        move_res = {
            "current_block": "4,3",
            "toll_paid": 6,
            "equipped_durability": {
                "backpack": {"item_id": "itm_bp", "name": "Pack", "durability": 4, "max_durability": 60, "wear": 1},
                "vehicle": {"item_id": "itm_vh", "name": "Cart", "durability": 20, "max_durability": 50, "wear": 0},
            },
            "low_durability_warning": ["Pack 剩余耐久仅 4"],
        }
        out_mv = wt.format_compact_output("move", move_res, raw_out_path="none")
        for tok in ("dur=bp:4/60(-1)[itm_bp],veh:20/50(-0)[itm_vh]", "low_durability_warning="):
            self.assertIn(tok, out_mv)

        # 6. inbox unclaimed_trade_listings, block TRADE_POST metrics, post-listings fee_bps/expires, me current_block_info
        inbox_uc = {
            "peek": True,
            "unclaimed_trade_listings": [
                {"listing_id": "lst_uc1", "status": "EXPIRED", "block_id": "3,3", "grid_id": "A:3,3:2,2", "resource_type": "ORE", "quantity": 10, "claim_expires_in_sec": 86400}
            ],
        }
        out_iuc = wt.format_compact_output("inbox", inbox_uc, raw_out_path="none")
        self.assertIn("[UNCLAIMED_TRADE]", out_iuc)
        self.assertIn("lst_uc1 EXPIRED @(3,3) A:3,3:2,2 ORE×10 exp:24.0h", out_iuc)

        blk_tp = {
            "block_id": "3,3",
            "name": "Plaza",
            "counts": {"online_residents": 5, "buildings": 1, "free_grids": 10},
            "buildings": [
                {"grid_id": "A:3,3:5,5", "building_type": "TRADE_POST", "owner_id": "res_tp", "public_access": True, "fee_bps": 150, "active_buy_listings": 2, "active_sell_listings": 7, "listing_ttl_sec": 259200}
            ],
        }
        out_btp = wt.format_compact_output("block", blk_tp, raw_out_path="none")
        self.assertIn("A:3,3:5,5|TRADE_POST|res_tp|Y|b=2/s=7,fee=150bps,ttl=72.0h", out_btp)

        pl_gov = {
            "summary": {"block_id": "3,3", "status_filter": "OPEN"},
            "items": [
                {"listing_id": "lst_g1", "grid_id": "A:3,3:5,5", "side": "SELL_RESOURCE", "resource_type": "ORE", "quantity": 10, "price_coins": 60, "unit_price": 6.0, "seller_id": "res_s", "fee_bps": 150, "expires_in_sec": 7200}
            ],
        }
        out_plg = wt.format_compact_output("post-listings", pl_gov, raw_out_path="none")
        self.assertIn("FEE|EXP", out_plg)
        self.assertIn("lst_g1|A:3,3:5,5|SELL_R|ORE|10|60|6.0|res_s|-|150bps|2.0h", out_plg)

    def test_compact_query_and_format_compact_coexist_without_conflict(self) -> None:
        captured_urls: list = []

        class _FakeResp:
            headers: dict = {}

            def __init__(self, body: bytes) -> None:
                self._body = body

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *_args: object) -> None:
                return None

        me_resp = {
            "resident_id": "res_combo",
            "nickname": "ComboAgent",
            "current_block": "3,3",
            "coins": 300,
            "travel_credit": 50,
            "hunger": 400,
            "max_hunger": 500,
            "inventory": {"ORE": 5, "WOOD": 0, "SALT": 0, "FRUIT": 0, "used_weight": 5, "max_weight": 100},
            "current_block_info": {"online_residents": 3, "yield_multiplier": 0.8},
            "action_hints": ["1料=10路费券"],
        }

        def fake_urlopen(req, timeout=25):
            captured_urls.append(req.full_url)
            return _FakeResp(json.dumps(me_resp, ensure_ascii=False).encode("utf-8"))

        buf_out = io.StringIO()
        old_state = (wt._PRETTY_OUTPUT, wt._COMPACT_QUERY, wt._OUTPUT_FORMAT, wt._RAW_OUT_PATH, wt._ACTIVE_IDEMPOTENCY_KEY)
        try:
            with tempfile.TemporaryDirectory() as td:
                cred = Path(td) / "cred.json"
                cred.write_text(json.dumps({"permanent_token": "tok_combo"}), encoding="utf-8")
                with ExitStack() as stack:
                    stack.enter_context(mock.patch.object(wt.urllib.request, "urlopen", side_effect=fake_urlopen))
                    stack.enter_context(
                        mock.patch.object(
                            sys,
                            "argv",
                            [
                                "wt.py",
                                "--base-url",
                                "https://example.test",
                                "--cred-file",
                                str(cred),
                                "--compact",
                                "--format",
                                "compact",
                                "--raw-out",
                                "none",
                                "me",
                            ],
                        )
                    )
                    stack.enter_context(redirect_stdout(buf_out))
                    wt.main()
            self.assertEqual(len(captured_urls), 1)
            self.assertIn("compact=true", captured_urls[0])
            out = buf_out.getvalue()
            self.assertIn("ME ComboAgent(res_combo) @(3,3)", out)
            self.assertIn("blk:online=3,x0.8", out)
            self.assertIn("HINTS: 1料=10路费券", out)
        finally:
            (
                wt._PRETTY_OUTPUT,
                wt._COMPACT_QUERY,
                wt._OUTPUT_FORMAT,
                wt._RAW_OUT_PATH,
                wt._ACTIVE_IDEMPOTENCY_KEY,
            ) = old_state


if __name__ == "__main__":
    unittest.main()
