"""Unit tests for the lightweight prefix-tag reply protocol in visual_media."""

from __future__ import annotations

import json
import logging
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest


def _install_astrbot_stubs():
    """Install lightweight astrbot stubs defensively when running outside AstrBot."""
    try:
        import astrbot.core.agent.message  # noqa: F401
        import astrbot.api.message_components  # noqa: F401
        return
    except ImportError:
        pass

    def _ensure_pkg(name: str) -> types.ModuleType:
        mod = sys.modules.get(name)
        if mod is None:
            mod = types.ModuleType(name)
            mod.__path__ = []
            sys.modules[name] = mod
        elif not hasattr(mod, "__path__"):
            mod.__path__ = []
        return mod

    def _ensure_mod(name: str) -> types.ModuleType:
        mod = sys.modules.get(name)
        if mod is None:
            mod = types.ModuleType(name)
            sys.modules[name] = mod
        return mod

    _ensure_pkg("astrbot")
    api_mod = _ensure_pkg("astrbot.api")
    if not hasattr(api_mod, "logger"):
        api_mod.logger = logging.getLogger("test.visual_media")
    if not hasattr(api_mod, "AstrBotConfig"):
        api_mod.AstrBotConfig = dict

    event_mod = _ensure_mod("astrbot.api.event")
    if not hasattr(event_mod, "MessageChain"):
        class MessageChain:
            def __init__(self, chain=None):
                self.chain = list(chain or [])

        event_mod.MessageChain = MessageChain
    if not hasattr(event_mod, "AstrMessageEvent"):
        class AstrMessageEvent:
            pass

        event_mod.AstrMessageEvent = AstrMessageEvent

    star_mod = _ensure_mod("astrbot.api.star")
    if not hasattr(star_mod, "StarTools"):
        class StarTools:
            @staticmethod
            def get_data_dir(name=""):
                return Path(".")

        star_mod.StarTools = StarTools
    if not hasattr(star_mod, "Context"):
        class Context:
            pass

        star_mod.Context = Context

    comp_mod = _ensure_mod("astrbot.api.message_components")
    if not hasattr(comp_mod, "Plain"):
        class Plain:
            def __init__(self, text=""):
                self.text = text

        comp_mod.Plain = Plain
    if not hasattr(comp_mod, "Image"):
        class Image:
            def __init__(self, file=""):
                self.file = file

            @staticmethod
            def fromFileSystem(path):
                return path

        comp_mod.Image = Image

    _ensure_pkg("astrbot.core")
    _ensure_pkg("astrbot.core.platform")
    msg_sess_mod = _ensure_mod("astrbot.core.platform.message_session")
    if not hasattr(msg_sess_mod, "MessageSession"):
        msg_sess_mod.MessageSession = SimpleNamespace(from_str=lambda s: s)
    _ensure_pkg("astrbot.core.agent")
    agent_msg_mod = _ensure_mod("astrbot.core.agent.message")
    if not hasattr(agent_msg_mod, "TextPart"):
        class _TempPart:
            def mark_as_temp(self):
                self._no_save = True
                return self

        class TextPart(_TempPart):
            def __init__(self, text=""):
                self.text = text

        agent_msg_mod.TextPart = TextPart
    if not hasattr(agent_msg_mod, "ImageURLPart"):
        class ImageURLPart:
            class ImageURL:
                def __init__(self, url=""):
                    self.url = url

            def __init__(self, image_url=None):
                self.image_url = image_url

            def mark_as_temp(self):
                self._no_save = True
                return self

        agent_msg_mod.ImageURLPart = ImageURLPart

    _ensure_pkg("astrbot.core.provider")
    provider_mod = _ensure_mod("astrbot.core.provider.provider")
    if not hasattr(provider_mod, "EmbeddingProvider"):
        provider_mod.EmbeddingProvider = object


_install_astrbot_stubs()

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from astrbot.api.message_components import Image, Plain
from astrbot_plugin_visual_media.core.tools import joint_reply, media_policy


class FakeEvent:
    def __init__(self, *, poke_supported: bool = True, generation_requested: bool = False):
        self.unified_msg_origin = "aiocqhttp:GroupMessage:908571786"
        self.message_obj = SimpleNamespace(message_id="msg-1")
        self._extras = {}
        self._cd_reply_poke_supported_v1 = poke_supported
        if generation_requested:
            self._extras["visual_media_generation_requested"] = True

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value


class FakeMemeSelector:
    def __init__(self, allowed=True):
        self.allowed = allowed

    def is_path_allowed_for_event(self, path, event):
        return self.allowed


class FakePlugin:
    def __init__(self, *, allowed=True, send_enabled=True):
        self.plugin_config = SimpleNamespace(llm_joint_reply=True)
        self.meme_selector = FakeMemeSelector(allowed=allowed)
        self._send_enabled = send_enabled
        self.media_behavior = None

    def is_send_enabled_for_event(self, event):
        return self._send_enabled


def _make_plan(tmp_path: Path, *, poke_supported=True, generation_requested=False, count=2, allowed=True):
    plugin = FakePlugin(allowed=allowed)
    event = FakeEvent(
        poke_supported=poke_supported,
        generation_requested=generation_requested,
    )
    candidates = []
    for idx in range(1, count + 1):
        img_file = tmp_path / f"meme_{idx}.png"
        img_file.write_bytes(b"\x89PNG\r\n\x1a\n")
        candidates.append(
            {
                "path": str(img_file),
                "desc": f"表情{idx}描述",
                "overlay_text": f"配字{idx}",
                "emotion": "开心",
            }
        )
    plan = joint_reply.JointMemePlan(plugin, event, candidates)
    plan._offered_ids = tuple(range(1, count + 1))
    return plan, event, candidates


def test_capability_flags_exposed():
    assert joint_reply.JointMemePlan._prefix_tag_protocol_v1 is True
    assert joint_reply.JointMemePlan._poke_combos_v1 is True
    assert joint_reply.JointMemePlan._reply_actions_v1 is True
    assert joint_reply.JointMemePlan._reply_modes_v1 is True


def test_plain_text_and_multi_bubble_preserved(tmp_path):
    plan, _event, _ = _make_plan(tmp_path)
    text, chains = plan.resolve("这句接得不错\n\n吾辈也觉得挺有意思")
    assert text == "这句接得不错\n\n吾辈也觉得挺有意思"
    assert chains == []
    assert plan.reply_mode == "text"
    assert plan.requested_reply_mode == "text"
    assert plan.reply_reason == "plain_reply"
    assert plan.poke_target_uid == ""


def test_mid_body_tag_stays_literal_plain_text(tmp_path):
    plan, _event, _ = _make_plan(tmp_path)
    text, chains = plan.resolve("协议示例里写着 [MEME:1] 和 [POKE]，但这是普通正文")
    assert text == "协议示例里写着 [MEME:1] 和 [POKE]，但这是普通正文"
    assert chains == []
    assert plan.reply_mode == "text"


def test_user_requested_json_not_hijacked_as_reply_plan(tmp_path):
    plan, _event, _ = _make_plan(tmp_path)
    raw = '```json\n{"name": "夏目安安", "tags": ["文豪"]}\n```'
    text, chains = plan.resolve(raw)
    assert text == raw
    assert chains == []
    assert plan.reply_mode == "text"
    assert plan.reply_reason == "user_requested_format"


def test_meme_only_prefix_tag(tmp_path):
    plan, _event, candidates = _make_plan(tmp_path)
    text, chains = plan.resolve("[MEME:2]")
    assert text == ""
    assert len(chains) == 1
    assert len(chains[0].chain) == 1
    assert isinstance(chains[0].chain[0], Image)
    assert chains[0].chain[0].file == candidates[1]["path"]
    assert plan.reply_mode == "meme_only"
    assert plan.requested_reply_mode == "meme_only"
    assert "配字2" in chains[0]._cd_delivery_text_v1


def test_text_meme_prefix_tag_case_and_fullwidth_colon(tmp_path):
    plan, _event, candidates = _make_plan(tmp_path)
    text, chains = plan.resolve("[meme： 1]\n笑死\n\n这波不亏")
    assert text == ""
    assert len(chains) == 1
    assert isinstance(chains[0].chain[0], Plain)
    assert chains[0].chain[0].text == "笑死\n\n这波不亏"
    assert isinstance(chains[0].chain[1], Image)
    assert chains[0].chain[1].file == candidates[0]["path"]
    assert plan.reply_mode == "text_meme"
    assert plan.requested_reply_mode == "text_meme"
    assert chains[0]._cd_meme_fallback_text_v1 == "笑死\n\n这波不亏"


def test_poke_only_and_poke_with_uid(tmp_path):
    plan, _event, _ = _make_plan(tmp_path, poke_supported=True)
    text, chains = plan.resolve("[POKE]")
    assert text == ""
    assert chains == []
    assert plan.reply_mode == "poke"
    assert plan.poke_target_uid == ""

    text2, chains2 = plan.resolve("[POKE:123456789]")
    assert text2 == ""
    assert chains2 == []
    assert plan.reply_mode == "poke"
    assert plan.poke_target_uid == "123456789"


def test_poke_text_prefix_tag(tmp_path):
    plan, _event, _ = _make_plan(tmp_path, poke_supported=True)
    text, chains = plan.resolve("[POKE:998877]\n别装睡了")
    assert text == "别装睡了"
    assert chains == []
    assert plan.reply_mode == "poke_text"
    assert plan.requested_reply_mode == "poke_text"
    assert plan.poke_target_uid == "998877"


def test_poke_meme_both_orders(tmp_path):
    plan, _event, candidates = _make_plan(tmp_path, poke_supported=True)
    text, chains = plan.resolve("[POKE]\n[MEME:2]")
    assert text == ""
    assert len(chains) == 1
    assert len(chains[0].chain) == 1
    assert isinstance(chains[0].chain[0], Image)
    assert chains[0].chain[0].file == candidates[1]["path"]
    assert plan.reply_mode == "poke_meme"
    assert plan.requested_reply_mode == "poke_meme"
    assert plan.poke_target_uid == ""

    text2, chains2 = plan.resolve("[MEME:1] [POKE:424242]")
    assert text2 == ""
    assert len(chains2) == 1
    assert chains2[0].chain[0].file == candidates[0]["path"]
    assert plan.reply_mode == "poke_meme"
    assert plan.poke_target_uid == "424242"


def test_poke_meme_with_body_text(tmp_path):
    plan, _event, candidates = _make_plan(tmp_path, poke_supported=True)
    text, chains = plan.resolve("[POKE:111]\n[MEME:1]\n起床了")
    assert text == ""
    assert len(chains) == 1
    assert isinstance(chains[0].chain[0], Plain)
    assert chains[0].chain[0].text == "起床了"
    assert isinstance(chains[0].chain[1], Image)
    assert chains[0].chain[1].file == candidates[0]["path"]
    assert plan.reply_mode == "poke_text"
    assert plan.poke_target_uid == "111"


def test_poke_unsupported_graceful_degradation(tmp_path):
    plan, _event, candidates = _make_plan(tmp_path, poke_supported=False)

    text, chains = plan.resolve("[POKE]\n你好啊")
    assert text == "你好啊"
    assert chains == []
    assert plan.reply_mode == "text"
    assert plan.poke_target_uid == ""
    assert plan.reply_reason == "poke_unsupported_fallback"

    text2, chains2 = plan.resolve("[POKE:123]\n[MEME:1]")
    assert text2 == ""
    assert len(chains2) == 1
    assert chains2[0].chain[0].file == candidates[0]["path"]
    assert plan.reply_mode == "meme_only"
    assert plan.poke_target_uid == ""

    text3, chains3 = plan.resolve("[POKE]")
    assert text3 == ""
    assert chains3 == []
    assert plan.reply_mode == "silent"
    assert plan.poke_target_uid == ""


def test_invalid_meme_id_fallbacks(tmp_path):
    plan, _event, _ = _make_plan(tmp_path, poke_supported=True, count=2)

    # Out of range with text -> degrades to text
    text, chains = plan.resolve("[MEME:99]\n笑死我了")
    assert text == "笑死我了"
    assert chains == []
    assert plan.reply_mode == "text"
    assert plan.requested_reply_mode == "text_meme"
    assert plan.reply_reason == "invalid_meme_id_fallback"

    # Non-integer meme id with text -> degrades to text without leaking tag
    text2, chains2 = plan.resolve("[MEME:abc]\n还是发字吧")
    assert text2 == "还是发字吧"
    assert chains2 == []
    assert plan.reply_mode == "text"
    assert plan.reply_reason == "invalid_meme_id_fallback"

    # Out of range alone -> degrades to silent
    text3, chains3 = plan.resolve("[MEME:99]")
    assert text3 == ""
    assert chains3 == []
    assert plan.reply_mode == "silent"
    assert plan.requested_reply_mode == "meme_only"
    assert plan.reply_reason == "invalid_meme_id_fallback"

    # Poke + invalid meme -> degrades to poke
    text4, chains4 = plan.resolve("[POKE:555]\n[MEME:99]")
    assert text4 == ""
    assert chains4 == []
    assert plan.reply_mode == "poke"
    assert plan.requested_reply_mode == "poke_meme"
    assert plan.poke_target_uid == "555"
    assert plan.reply_reason == "invalid_meme_id_fallback"

    # Candidate disallowed / unavailable -> meme_unavailable fallback
    plan_unavail, _, _ = _make_plan(tmp_path, poke_supported=True, count=2, allowed=False)
    text5, chains5 = plan_unavail.resolve("[MEME:1]\n算了直接说")
    assert text5 == "算了直接说"
    assert chains5 == []
    assert plan_unavail.reply_mode == "text"
    assert plan_unavail.reply_reason == "meme_unavailable"


def test_duplicate_leading_tags_consumed(tmp_path):
    plan, _event, candidates = _make_plan(tmp_path)
    text, chains = plan.resolve("[MEME:1]\n[MEME:2]\n只用第一张")
    assert text == ""
    assert len(chains) == 1
    assert chains[0].chain[0].text == "只用第一张"
    assert chains[0].chain[1].file == candidates[0]["path"]
    assert plan.reply_mode == "text_meme"


def test_silent_bare_and_with_narration(tmp_path):
    plan, _event, _ = _make_plan(tmp_path)

    # Bare [SILENT]
    text, chains = plan.resolve("[SILENT]")
    assert text == ""
    assert chains == []
    assert plan.reply_mode == "silent"
    assert plan.requested_reply_mode == "silent"
    assert plan.narration == ""

    # [SILENT] + single-line narration on next line
    text2, chains2 = plan.resolve("[SILENT]\n（夏目安安垂眼翻着笔记本，暂未回应）")
    assert text2 == ""
    assert chains2 == []
    assert plan.reply_mode == "narration"
    assert plan.requested_reply_mode == "silent"
    assert plan.narration == "（夏目安安垂眼翻着笔记本，暂未回应）"

    # [SILENT] + same-line ASCII parens narration -> normalized to full-width parens
    text3, chains3 = plan.resolve("[silent](夏目安安暂未回应)")
    assert text3 == ""
    assert chains3 == []
    assert plan.reply_mode == "narration"
    assert plan.narration == "（夏目安安暂未回应）"

    # [SILENT] + overlong narration -> clipped <= 120 chars including parens
    long_body = "夏目安安" + "很安静地看着窗外" * 25
    plan.resolve(f"[SILENT]\n{long_body}")
    assert plan.reply_mode == "narration"
    assert plan.narration.startswith("（") and plan.narration.endswith("）")
    assert len(plan.narration) <= 120

    # [SILENT] overrides [MEME]/[POKE]
    text4, chains4 = plan.resolve("[SILENT]\n[MEME:1]")
    assert text4 == ""
    assert chains4 == []
    assert plan.reply_mode == "silent"
    assert plan.narration == ""


def test_after_generation_guards(tmp_path):
    plan, _event, _ = _make_plan(tmp_path, poke_supported=True, generation_requested=True)

    with pytest.raises(ValueError, match="silent_after_generation"):
        plan.resolve("[SILENT]")

    with pytest.raises(ValueError, match="poke_after_generation"):
        plan.resolve("[POKE]")

    # Meme tag with text after generation -> drops meme, returns plain text
    text, chains = plan.resolve("[MEME:1]\n画好了，拿去吧")
    assert text == "画好了，拿去吧"
    assert chains == []
    assert plan.reply_mode == "text"
    assert plan.reply_reason == "native_generation_tool"


def test_legacy_json_fallback_all_modes(tmp_path):
    plan, _event, candidates = _make_plan(tmp_path, poke_supported=True)

    # Legacy reply_mode=text (with code fence)
    payload = '```json\n{"reply_mode":"text","text":"旧协议也能回","meme_id":null,"narration":""}\n```'
    text, chains = plan.resolve(payload)
    assert text == "旧协议也能回"
    assert chains == []
    assert plan.reply_mode == "text"

    # Legacy reply_mode=text_meme
    text2, chains2 = plan.resolve(
        json.dumps({"reply_mode": "text_meme", "text": "配张图", "meme_id": 2, "narration": ""})
    )
    assert text2 == ""
    assert len(chains2) == 1
    assert chains2[0].chain[0].text == "配张图"
    assert chains2[0].chain[1].file == candidates[1]["path"]
    assert plan.reply_mode == "text_meme"

    # Legacy reply_mode=poke_text with poke_target_uid
    text3, chains3 = plan.resolve(
        json.dumps(
            {
                "reply_mode": "poke_text",
                "text": "戳你一下",
                "meme_id": None,
                "narration": "",
                "poke_target_uid": "777888",
            }
        )
    )
    assert text3 == "戳你一下"
    assert chains3 == []
    assert plan.reply_mode == "poke_text"
    assert plan.poke_target_uid == "777888"

    # Legacy reply_mode=poke_meme
    text4, chains4 = plan.resolve(
        json.dumps(
            {
                "reply_mode": "poke_meme",
                "text": "",
                "meme_id": 1,
                "narration": "",
                "poke_target_uid": "666",
            }
        )
    )
    assert text4 == ""
    assert len(chains4) == 1
    assert chains4[0].chain[0].file == candidates[0]["path"]
    assert plan.reply_mode == "poke_meme"
    assert plan.poke_target_uid == "666"

    # Legacy reply_mode=silent with narration
    text5, chains5 = plan.resolve(
        json.dumps(
            {
                "reply_mode": "silent",
                "text": "",
                "meme_id": None,
                "narration": "（夏目安安暂未回应）",
            }
        )
    )
    assert text5 == ""
    assert chains5 == []
    assert plan.reply_mode == "narration"
    assert plan.requested_reply_mode == "silent"
    assert plan.narration == "（夏目安安暂未回应）"

    # Legacy media=meme without reply_mode
    text6, chains6 = plan.resolve(
        json.dumps({"media": "meme", "text": "老格式", "meme_id": 1})
    )
    assert text6 == ""
    assert len(chains6) == 1
    assert plan.reply_mode == "text_meme"

    # Malformed legacy reply JSON still raises invalid_joint_meme_plan
    with pytest.raises(ValueError, match="invalid_joint_meme_plan"):
        plan.resolve('{"reply_mode": "text", "text": "broken')


def test_media_policy_prompts_use_prefix_tags_and_stay_static():
    # Static MEDIA_POLICY has no JSON boilerplate and uses [MEME:编号]
    assert "[MEME:编号]" in media_policy.MEDIA_POLICY
    assert "JSON 计划" not in media_policy.MEDIA_POLICY
    assert '"reply_mode"' not in media_policy.MEDIA_POLICY

    # selection_prompt stays byte-identical across turns with different candidate counts/IDs
    p1 = media_policy.selection_prompt(
        candidate_count=0,
        tool_set=None,
        reply_modes=True,
        poke_supported=True,
        candidate_ids=(),
    )
    p2 = media_policy.selection_prompt(
        candidate_count=3,
        tool_set=SimpleNamespace(tools=[SimpleNamespace(name="gemini_image_generation", active=True)]),
        reply_modes=True,
        poke_supported=True,
        candidate_ids=(1, 2, 3),
    )
    assert p1 == p2
    assert "[MEME:编号]" in p1
    assert "[POKE]" in p1
    assert "[SILENT]" in p1
    assert '"reply_mode"' not in p1

    # Standalone selection_prompt (reply_modes=False) also uses prefix tags, not JSON wrapper
    p_standalone = media_policy.selection_prompt(candidate_count=2, reply_modes=False)
    assert "[MEME:编号]" in p_standalone
    assert '{"media":' not in p_standalone

    # Per-turn state prompt mentions [MEME:编号] cleanly
    state_with = media_policy.selection_state_prompt((1, 2), None, attached_previews=2)
    assert "1、2" in state_with
    assert "[MEME:编号]" in state_with

    state_empty = media_policy.selection_state_prompt((), None)
    assert "不要写 [MEME:编号]" in state_empty
    assert "JSON" not in media_policy.turn_media_context(0, None)


def test_prepare_joint_reply_injects_prefix_policy_for_cd_and_standalone(tmp_path):
    import asyncio

    img_file = tmp_path / "meme_1.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    candidate = {"path": str(img_file), "desc": "摸鱼", "overlay_text": "开摆"}

    class DummyEngine:
        def is_command_event(self, event):
            return False

    plugin = FakePlugin(allowed=True)
    plugin._emoji_sender_engine = DummyEngine()

    # 1) chat_dynamics 3-tuple path
    event_cd = FakeEvent(poke_supported=True)
    event_cd._cd_joint_meme_supported_v1 = True
    event_cd._cd_reply_modes_v1 = True
    event_cd._cd_visual_reply_policy_supported_v1 = True
    event_cd._stealer_joint_meme_plan_v1 = joint_reply.JointMemePlan(
        plugin, event_cd, [candidate]
    )
    req_cd = SimpleNamespace(
        system_prompt="base",
        extra_user_content_parts=[],
        func_tool=None,
    )
    ok = asyncio.run(joint_reply.prepare_joint_reply(plugin, event_cd, req_cd))
    assert ok is True
    plan_obj, static_policy, render_state = req_cd._cd_visual_reply_policy_v1
    assert plan_obj is event_cd._stealer_joint_meme_plan_v1
    assert static_policy == media_policy.MEDIA_POLICY
    assert "[MEME:编号]" in static_policy
    assert "JSON 计划" not in static_policy
    rendered = render_state((1,), None)
    assert "[MEME:编号]" in rendered
    assert "1" in rendered

    # 2) standalone path (no _cd_visual_reply_policy_supported_v1)
    event_sa = FakeEvent(poke_supported=True)
    event_sa._cd_joint_meme_supported_v1 = True
    event_sa._cd_reply_modes_v1 = True
    event_sa._cd_visual_reply_policy_supported_v1 = False
    event_sa._stealer_joint_meme_plan_v1 = joint_reply.JointMemePlan(
        plugin, event_sa, [candidate]
    )
    req_sa = SimpleNamespace(
        system_prompt="base",
        extra_user_content_parts=[],
        func_tool=None,
    )
    ok_sa = asyncio.run(joint_reply.prepare_joint_reply(plugin, event_sa, req_sa))
    assert ok_sa is True
    assert "[MEME:编号]" in req_sa.system_prompt
    assert "[POKE]" in req_sa.system_prompt
    assert "[SILENT]" in req_sa.system_prompt
    assert '"reply_mode"' not in req_sa.system_prompt


def test_zero_candidates_meme_tag_fallback(tmp_path):
    plan, _event, _ = _make_plan(tmp_path, count=0)

    text, chains = plan.resolve("[MEME:1]\n没图也照聊")
    assert text == "没图也照聊"
    assert chains == []
    assert plan.reply_mode == "text"
    assert plan.reply_reason == "invalid_meme_id_fallback"

    text2, chains2 = plan.resolve("[MEME:1]")
    assert text2 == ""
    assert chains2 == []
    assert plan.reply_mode == "silent"
    assert plan.reply_reason == "invalid_meme_id_fallback"


def test_echoed_history_note_stripped_after_prefix_tag(tmp_path):
    plan, _event, candidates = _make_plan(tmp_path)
    note = f'[{joint_reply.MEME_HISTORY_LABEL}：{{"desc":"old"}}]'
    text, chains = plan.resolve(f"[MEME:1]\n{note}")
    assert text == ""
    assert len(chains) == 1
    assert len(chains[0].chain) == 1
    assert isinstance(chains[0].chain[0], Image)
    assert chains[0].chain[0].file == candidates[0]["path"]
    assert plan.reply_mode == "meme_only"


def test_legacy_json_poke_meme_unavailable_degrades_to_poke(tmp_path):
    plan, _event, _ = _make_plan(tmp_path, poke_supported=True, allowed=False)
    text, chains = plan.resolve(
        json.dumps(
            {
                "reply_mode": "poke_meme",
                "text": "",
                "meme_id": 1,
                "narration": "",
                "poke_target_uid": "321",
            }
        )
    )
    assert text == ""
    assert chains == []
    assert plan.reply_mode == "poke"
    assert plan.poke_target_uid == "321"
    assert plan.reply_reason == "meme_unavailable"


