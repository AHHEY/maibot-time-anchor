"""Comprehensive unit & compatibility tests for local.time-anchor."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from maibot_sdk import PluginContext, PluginPaths  # noqa: E402
from maibot_sdk.config_widgets import ConfigWidgetSnapshot  # noqa: E402

from time_anchor.extractor import (  # noqa: E402
    apply_decision_with_guard,
    llm_extract,
    parse_custom_activities,
    rule_extract,
    should_analyze_reply,
)
from time_anchor.injection import (  # noqa: E402
    append_replyer_extra_prompt,
    inject_planner_volatile,
    is_main_planner_turn,
)
from time_anchor.models import ActivityAnchor, AnchorPhase, format_elapsed_cn  # noqa: E402
from time_anchor.prompts import (  # noqa: E402
    PLANNER_MARKER,
    REPLYER_MARKER,
    build_planner_block,
    build_replyer_block,
)
from time_anchor.store import TimeAnchorStore  # noqa: E402


def _load_plugin_module():
    spec = importlib.util.spec_from_file_location("local_time_anchor_plugin_under_test", PLUGIN_DIR / "plugin.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeSendRecorder:
    def __init__(self) -> None:
        self.sent_texts: list[tuple[str, str]] = []
        self.llm_calls: int = 0
        self.llm_handler: Any = None

    async def rpc_call(self, method: str, plugin_id: str, payload: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        del plugin_id, kwargs
        payload = payload or {}
        if method != "cap.call":
            return {"success": True}
        cap = payload.get("capability")
        args = payload.get("args") or {}
        if cap == "send.text":
            self.sent_texts.append((str(args.get("stream_id") or ""), str(args.get("text") or "")))
            return {"success": True}
        if cap == "llm.generate":
            self.llm_calls += 1
            if self.llm_handler is not None:
                return await self.llm_handler(args)
            return {"success": False, "response": ""}
        if cap == "chat.get_all_streams":
            return {"success": True, "streams": []}
        return {"success": True}


class TestManifestAndSDKContract(unittest.TestCase):
    def test_manifest_v2_validation_and_real_plugin_loader(self) -> None:
        os.environ.setdefault("MAIBOT_INSTANCE_DIR", str(PLUGIN_DIR.parent.parent))
        from src.plugin_runtime.runner.manifest_validator import ManifestValidator
        from src.plugin_runtime.runner.plugin_loader import PluginLoader

        validator = ManifestValidator(host_version="1.4.9")
        manifest_path = PLUGIN_DIR / "_manifest.json"
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = validator.parse_manifest(raw, source=str(manifest_path))
        self.assertIsNotNone(manifest, f"Manifest validation failed: {validator.errors}")
        self.assertEqual(validator.errors, [])
        self.assertEqual(validator.warnings, [])
        assert manifest is not None
        self.assertEqual(manifest.id, "local.time-anchor")

        # Simulate real PluginRunner single-plugin load
        loader = PluginLoader(host_version="1.4.9")
        meta = loader._load_single_plugin(
            manifest.id,
            PLUGIN_DIR,
            manifest,
            PLUGIN_DIR / "plugin.py",
        )
        self.assertIsNotNone(meta, f"PluginLoader failed: {loader._failed_plugins}")
        assert meta is not None
        self.assertEqual(meta.plugin_id, "local.time-anchor")
        self.assertEqual(meta.load_error, "")
        self.assertIsNotNone(meta.instance)

    def test_plugin_config_schema_components_and_widgets(self) -> None:
        mod = _load_plugin_module()
        plugin = mod.create_plugin()
        default_cfg = plugin.get_default_config()
        self.assertIn("plugin", default_cfg)
        self.assertEqual(default_cfg["plugin"]["config_version"], "1.0.0")

        plugin.set_plugin_config(default_cfg)
        schema = plugin.get_webui_config_schema(
            plugin_id="local.time-anchor",
            plugin_name="时间锚点",
            plugin_version="1.0.0",
        )
        self.assertIn("sections", schema)
        self.assertIn("runtime_widgets", schema)

        components = plugin.get_components()
        names = {(c["type"], c["name"]) for c in components}
        self.assertIn(("HOOK_HANDLER", "time_anchor_observe_receive"), names)
        self.assertIn(("HOOK_HANDLER", "time_anchor_planner_inject"), names)
        self.assertIn(("HOOK_HANDLER", "time_anchor_replyer_inject"), names)
        self.assertIn(("HOOK_HANDLER", "time_anchor_observe_send"), names)
        self.assertIn(("COMMAND", "time_anchor"), names)
        self.assertIn(("HOME_CARD", "time_anchor_card"), names)


class TestTimeAnchorStateMachineAndExtraction(unittest.TestCase):
    def setUp(self) -> None:
        self.specs = parse_custom_activities("")

    def test_cooking_scenario_prevents_one_minute_fast_forward(self) -> None:
        t0 = 1_700_000_000.0
        # t=0: bot says she is cooking
        self.assertTrue(should_analyze_reply("刚把菜下锅，正在做饭呢", None, self.specs))
        dec = rule_extract("刚把菜下锅，正在做饭呢", None, self.specs)
        self.assertEqual(dec.action, "start")
        self.assertEqual(dec.activity, "做饭")

        out = apply_decision_with_guard(
            dec,
            None,
            scope_key="global",
            session_id="private_1",
            source_text="刚把菜下锅，正在做饭呢",
            now_ts=t0,
        )
        self.assertEqual(out.kind, "created")
        anchor = out.anchor
        assert anchor is not None

        # t=+60s: LOCKED phase -> hard constraint generated
        t1 = t0 + 60.0
        self.assertEqual(anchor.evaluate_phase(t1), AnchorPhase.LOCKED)
        planner_block = build_planner_block(session_state=None, anchor=anchor, now_ts=t1)
        replyer_block = build_replyer_block(session_state=None, anchor=anchor, now_ts=t1)
        self.assertIn("物理时间约束【硬性】", planner_block)
        self.assertIn("吃饭", planner_block)
        self.assertIn("硬约束", replyer_block)

        # t=+120s: even if bot mistakenly says "已经在吃饭了" or "吃完了", guard blocks premature jump!
        t2 = t0 + 120.0
        bad_jump = rule_extract("已经在吃饭啦", anchor, self.specs)
        jump_out = apply_decision_with_guard(
            bad_jump,
            anchor,
            scope_key="global",
            session_id="private_1",
            source_text="已经在吃饭啦",
            now_ts=t2,
        )
        self.assertEqual(jump_out.kind, "blocked_fast_forward")
        assert jump_out.anchor is not None
        self.assertEqual(jump_out.anchor.activity, "做饭")
        self.assertEqual(jump_out.anchor.started_at, t0)

        bad_finish = rule_extract("已经做好了吃完了", anchor, self.specs)
        finish_out = apply_decision_with_guard(
            bad_finish,
            anchor,
            scope_key="global",
            session_id="private_1",
            source_text="已经做好了吃完了",
            now_ts=t2,
        )
        self.assertEqual(finish_out.kind, "blocked_fast_forward")

        # t=+18m: IN_PROGRESS
        t3 = t0 + 18 * 60.0
        self.assertEqual(anchor.evaluate_phase(t3), AnchorPhase.IN_PROGRESS)

        # t=+26m: COMPLETABLE -> natural transition to eating succeeds
        t4 = t0 + 26 * 60.0
        self.assertEqual(anchor.evaluate_phase(t4), AnchorPhase.COMPLETABLE)
        eat_dec = rule_extract("做好啦，我现在正在吃饭", anchor, self.specs)
        eat_out = apply_decision_with_guard(
            eat_dec,
            anchor,
            scope_key="global",
            session_id="private_1",
            source_text="做好啦，我现在正在吃饭",
            now_ts=t4,
        )
        self.assertEqual(eat_out.kind, "created")
        assert eat_out.anchor is not None
        self.assertEqual(eat_out.anchor.activity, "吃饭")

        # t=+90m from cooking start: EXPIRED
        self.assertEqual(anchor.evaluate_phase(t0 + 90 * 60.0), AnchorPhase.EXPIRED)

    def test_false_positive_guards_and_explicit_cancel(self) -> None:
        self.assertEqual(rule_extract("你在吃饭吗？", None, self.specs).action, "none")
        self.assertEqual(rule_extract("我昨天晚上自己做饭了", None, self.specs).action, "none")
        self.assertEqual(rule_extract("我没在做饭呢", None, self.specs).action, "none")
        self.assertEqual(rule_extract("明天再洗头吧", None, self.specs).action, "none")

        # Explicit cancel while LOCKED should switch to delivery
        t0 = 1_700_000_000.0
        cooking = ActivityAnchor.create(
            scope_key="global",
            activity="做饭",
            started_at=t0,
            min_duration_sec=12 * 60,
            expected_duration_sec=25 * 60,
            max_duration_sec=60 * 60,
        )
        cancel_dec = rule_extract("算了不做了，改点外卖吧", cooking, self.specs)
        self.assertEqual(cancel_dec.action, "cancel")
        out = apply_decision_with_guard(
            cancel_dec,
            cooking,
            scope_key="global",
            session_id="private_1",
            source_text="算了不做了，改点外卖吧",
            now_ts=t0 + 60.0,
        )
        self.assertEqual(out.kind, "created")
        assert out.anchor is not None
        self.assertEqual(out.anchor.activity, "等外卖")

    def test_format_elapsed_cn(self) -> None:
        self.assertEqual(format_elapsed_cn(0.2), "不到 1 秒")
        self.assertEqual(format_elapsed_cn(52), "52 秒")
        self.assertEqual(format_elapsed_cn(105), "1 分 45 秒")
        self.assertEqual(format_elapsed_cn(15 * 60), "15 分钟")
        self.assertEqual(format_elapsed_cn(72 * 60), "1 小时 12 分钟")


class TestConflictFreeInjectionAndCacheSafety(unittest.TestCase):
    def test_planner_injection_preserves_system_item_and_all_kwargs(self) -> None:
        system_item = {
            "item_type": "SystemMessageItem",
            "parts": [{"type": "text", "text": "[Private Humanizer] system prompt + [Body]"}],
        }
        user_item = {
            "item_type": "UserMessageItem",
            "parts": [{"type": "text", "text": "<message time=\"12:01:30\" user=\"主人\">\n现在呢？\n[MaiLife volatile]"}],
        }
        kwargs: dict[str, Any] = {
            "session_id": "private_u1",
            "tool_definitions": [{"name": "reply"}],
            "items": [deepcopy(system_item), deepcopy(user_item)],
            "item_schema_version": 2,
            "selected_history_count": 5,
            "built_message_count": 5,
            "selection_reason": "default",
            "custom_upstream_flag": "keep_me",
        }

        block = f"{PLANNER_MARKER}\n当前真实时间：12:01:35"
        modified = inject_planner_volatile(kwargs, block, PLANNER_MARKER)
        self.assertIsNotNone(modified)
        assert modified is not None

        # SystemMessageItem must remain byte-for-byte identical (protects KV Cache!)
        self.assertEqual(modified["items"][0], system_item)
        # Upstream volatile text in UserMessageItem preserved + TimeAnchor appended
        user_text = modified["items"][1]["parts"][0]["text"]
        self.assertIn("[MaiLife volatile]", user_text)
        self.assertIn(PLANNER_MARKER, user_text)
        # All original kwargs preserved (Host replaces kwargs wholesale)
        self.assertEqual(modified["custom_upstream_flag"], "keep_me")
        self.assertEqual(modified["tool_definitions"], [{"name": "reply"}])

        # Idempotency: injecting again returns None
        self.assertIsNone(inject_planner_volatile(modified, block, PLANNER_MARKER))

    def test_auxiliary_planner_turns_are_skipped(self) -> None:
        self.assertFalse(is_main_planner_turn({"tool_definitions": []}))
        self.assertTrue(is_main_planner_turn({"tool_definitions": [{"name": "reply"}]}))
        self.assertTrue(is_main_planner_turn({}))

    def test_replyer_extra_prompt_appends_without_clobbering_neighbors(self) -> None:
        kwargs = {
            "session_id": "private_u1",
            "extra_prompt": "[Private Humanizer]\n保持自然\n\n[MaiLife]\n午饭时段\n\n[Body]\n略微有点饿",
            "reply_message_id": "m123",
            "reply_tool_args": {"k": "v"},
        }
        block = f"{REPLYER_MARKER}\n当前 12:01:35，距上一条回复 45 秒。"
        modified = append_replyer_extra_prompt(kwargs, block, REPLYER_MARKER)
        assert modified is not None
        self.assertIn("[Private Humanizer]", modified["extra_prompt"])
        self.assertIn("[MaiLife]", modified["extra_prompt"])
        self.assertIn("[Body]", modified["extra_prompt"])
        self.assertIn(REPLYER_MARKER, modified["extra_prompt"])
        self.assertEqual(modified["reply_message_id"], "m123")
        self.assertEqual(modified["reply_tool_args"], {"k": "v"})

        # Idempotent
        self.assertIsNone(append_replyer_extra_prompt(modified, block, REPLYER_MARKER))


class TestAsyncPluginIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        mod = _load_plugin_module()
        self.plugin = mod.create_plugin()
        self.recorder = _FakeSendRecorder()
        ctx = PluginContext(
            plugin_id="local.time-anchor",
            rpc_call=self.recorder.rpc_call,
            paths=PluginPaths(
                data_dir=Path(self.tmp.name) / "data",
                runtime_dir=Path(self.tmp.name) / "runtime",
            ),
        )
        self.plugin._set_context(ctx)
        cfg = self.plugin.get_default_config()
        cfg["extraction"]["outbound_debounce_seconds"] = 0.5
        self.plugin.set_plugin_config(cfg)
        await self.plugin.on_load()

    async def asyncTearDown(self) -> None:
        await self.plugin.on_unload()

    async def test_end_to_end_receive_send_debounce_hybrid_fallback_and_injection(self) -> None:
        # 1. Incoming private message recorded via OBSERVE hook
        await self.plugin.on_receive_observe(
            message={
                "session_id": "priv_1",
                "message_info": {"user_info": {"user_id": "u1"}, "group_info": None},
                "processed_plain_text": "什么时候吃饭呀",
            }
        )

        # 2. Bot sends 3 split messages within 0.02s -> should debounce into ONE extraction!
        for chunk in ("刚进厨房呢", "在切菜", "正准备下锅做饭"):
            await self.plugin.on_send_after(
                sent=True,
                message={
                    "session_id": "priv_1",
                    "message_info": {"user_info": {"user_id": "bot"}, "group_info": None},
                    "processed_plain_text": chunk,
                },
            )
            await asyncio.sleep(0.01)

        await asyncio.sleep(0.65)
        # Hybrid tried fast_model once (failed in fake RPC) and cleanly fell back to rule engine
        self.assertEqual(self.recorder.llm_calls, 1)
        active = await self.plugin._ensure_store().get_active_anchor("global")
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.activity, "做饭")

        # 3. Planner & Replyer hooks inject active LOCKED anchor for private chat
        planner_res = await self.plugin.on_planner_before_request(
            session_id="priv_1",
            tool_definitions=[{"name": "reply"}],
            items=[
                {"item_type": "SystemMessageItem", "parts": [{"type": "text", "text": "SYS"}]},
                {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": "现在呢？"}]},
            ],
        )
        self.assertIn("modified_kwargs", planner_res)
        self.assertEqual(planner_res["modified_kwargs"]["items"][0]["parts"][0]["text"], "SYS")
        self.assertIn("做饭", planner_res["modified_kwargs"]["items"][1]["parts"][0]["text"])

        replyer_res = await self.plugin.on_replyer_before_request(
            session_id="priv_1",
            extra_prompt="[Existing Plugin]",
            reply_message_id="m9",
        )
        self.assertIn("modified_kwargs", replyer_res)
        self.assertIn("[Existing Plugin]", replyer_res["modified_kwargs"]["extra_prompt"])
        self.assertIn("做饭", replyer_res["modified_kwargs"]["extra_prompt"])

        # 4. Group chat is skipped by default (private_only)
        await self.plugin.on_receive_observe(
            message={
                "session_id": "grp_1",
                "message_info": {"user_info": {"user_id": "u2"}, "group_info": {"group_id": "g999"}},
                "processed_plain_text": "哈哈",
            }
        )
        grp_res = await self.plugin.on_replyer_before_request(session_id="grp_1", extra_prompt="orig")
        self.assertNotIn("modified_kwargs", grp_res)

    async def test_commands_widgets_and_persistence_reload(self) -> None:
        ok, text, level = await self.plugin.cmd_time_anchor(
            stream_id="priv_1",
            matched_groups={"args": "设定 洗澡 20"},
        )
        self.assertTrue(ok)
        self.assertEqual(level, 2)
        self.assertIn("洗澡", text)

        # Validate ConfigWidgetSnapshot against SDK Pydantic schema
        states = await self.plugin.get_config_widget_state()
        snap = ConfigWidgetSnapshot(widgets=self.plugin.config_widgets, states=states)
        self.assertIn("洗澡", snap.states["current_anchor"].text)
        self.assertFalse(snap.states["clear_anchor"].disabled)

        # Reload store from disk to verify persistence across restarts
        reloaded = TimeAnchorStore(self.plugin._ensure_store().state_path)
        await reloaded.load()
        persisted = await reloaded.get_active_anchor("global")
        self.assertIsNotNone(persisted)
        assert persisted is not None
        self.assertEqual(persisted.activity, "洗澡")

        # Clear via WebUI action
        await self.plugin.on_config_widget_action("clear_anchor")
        self.assertIsNone(await self.plugin._ensure_store().get_active_anchor("global"))

    async def test_hybrid_llm_extraction_clamps_underestimated_duration(self) -> None:
        captured_args: list[dict[str, Any]] = []

        async def fake_llm(args: dict[str, Any]) -> dict[str, Any]:
            captured_args.append(dict(args))
            return {
                "success": True,
                "response": json.dumps(
                    {
                        "action": "start",
                        "activity": "做饭",
                        "detail": "刚淘好米准备煮饭",
                        "min_minutes": 1,  # Deliberately too small; should be clamped up!
                        "expected_minutes": 20,
                        "max_minutes": 60,
                        "next_stage": "吃饭",
                    },
                    ensure_ascii=False,
                ),
            }

        self.recorder.llm_handler = fake_llm
        specs = parse_custom_activities("")
        dec = await llm_extract(
            "刚淘好米准备煮饭",
            None,
            specs,
            self.plugin.ctx.llm.generate,
            max_tokens=0,
            now_ts=time.time(),
        )
        self.assertIsNotNone(dec)
        assert dec is not None
        self.assertEqual(dec.activity, "做饭")
        self.assertGreaterEqual(dec.min_minutes, 8)
        self.assertNotIn("max_tokens", captured_args[-1])

        dec2 = await llm_extract(
            "刚淘好米准备煮饭",
            None,
            specs,
            self.plugin.ctx.llm.generate,
            max_tokens=1024,
            now_ts=time.time(),
        )
        self.assertIsNotNone(dec2)
        self.assertEqual(captured_args[-1].get("max_tokens"), 1024)


if __name__ == "__main__":
    unittest.main()
