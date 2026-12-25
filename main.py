"""Thin AstrBot Star entrypoint for astrbot_plugin_visual_media (Dynamics v2)."""
# ruff: noqa: E402

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

if "chat_dynamics.sdk" not in sys.modules:
    try:
        importlib.import_module("data.plugins.astrbot_plugin_chat_dynamics.sdk")
    except ImportError:
        pass

from .defaults import PLUGIN_VERSION
from .runtime import VisualMediaRuntime
from .services import command_images
from .services import commands as _cmd
from .services.llm_tools import EDIT_GUIDANCE

_extract_after_cmd, _extract_first_image_bytes = _cmd.extract_after_cmd, _cmd.extract_first_image_bytes
_scope_from_event, _sender_from_event = _cmd.scope_from_event, _cmd.sender_from_event
_stop_event, _suppress_llm, reply_result = _cmd.stop_event, _cmd.suppress_llm, _cmd.reply_result

try:
    from astrbot.api.event import AstrMessageEvent, MessageChain, filter
    from astrbot.api.message_components import Image, Plain
    from astrbot.api.star import Context, Star, StarTools, register
except ImportError:  # pragma: no cover - standalone / unit test runtime
    AstrMessageEvent = Context = Any  # type: ignore[misc, assignment]
    Image = Plain = MessageChain = None  # type: ignore[assignment]

    class _FallbackFilter:
        llm_tool = staticmethod(lambda name="": (lambda fn: (setattr(fn, "_astrbot_llm_tool_name", name or fn.__name__) or fn)))
        command = staticmethod(lambda name="": (lambda fn: (setattr(fn, "_astrbot_command_name", name or fn.__name__) or fn)))

    filter = _FallbackFilter()  # type: ignore[assignment]

    class Star:  # type: ignore[no-redef]
        def __init__(self, context: Any = None) -> None:
            self.context = context

    class StarTools:  # type: ignore[no-redef]
        get_data_dir = staticmethod(lambda name: Path(".") / "data" / name)

    register = lambda *_a, **_kw: (lambda cls: cls)  # type: ignore[no-redef]  # noqa: E731


def _reply_result(event: Any, res: dict[str, Any]) -> Any:
    return reply_result(event, res, image_cls=Image, plain_cls=Plain)


@register("astrbot_plugin_visual_media", "ysyhlly", "群间视觉 v2：表情包图库、切图、角色参考与多模态生图。", PLUGIN_VERSION)
class VisualMediaPlugin(Star):
    """Thin AstrBot Star plugin delegating commands, tools, and REST API to VisualMediaRuntime."""

    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        super().__init__(context)
        self.config = dict(config or {})
        self.runtime = VisualMediaRuntime(Path(StarTools.get_data_dir("astrbot_plugin_visual_media")), self.config)

    async def initialize(self) -> None:
        self.runtime.start()

    async def terminate(self) -> None:
        self.runtime.stop()

    async def _run_simple(self, event: Any, res_coro: Any):
        _suppress_llm(event)
        try:
            yield _reply_result(event, await res_coro)
        finally:
            _stop_event(event)

    @filter.command("视觉帮助")
    async def cmd_visual_help(self, event: AstrMessageEvent):
        assert self.runtime.commands is not None
        _suppress_llm(event)
        try:
            yield _reply_result(event, {"ok": True, "text": self.runtime.commands.help_text()})
        finally:
            _stop_event(event)

    @filter.command("找表情")
    async def cmd_find_sticker(self, event: AstrMessageEvent, query: str = ""):
        assert self.runtime.commands is not None
        _suppress_llm(event)
        try:
            res = await self.runtime.commands.cmd_search_sticker(event, _extract_after_cmd(event, query))
            if not await _cmd.try_deliver_sticker_result(event, res, context=self.context, runtime=self.runtime):
                yield _reply_result(event, res)
        finally:
            _stop_event(event)

    @filter.command("生图")
    async def cmd_generate(self, event: AstrMessageEvent, prompt: str = ""):
        assert self.runtime.commands is not None
        _suppress_llm(event)
        try:
            fp = _extract_after_cmd(event, prompt)
            if fp and self.runtime.commands.precheck_generate(event, fp) is None and callable(getattr(event, "plain_result", None)):
                yield event.plain_result("🎨 正在绘制图片，请稍候...")
            yield _reply_result(event, await self.runtime.commands.cmd_generate(event, fp))
        finally:
            _stop_event(event)

    @filter.command("改图")
    async def cmd_edit(self, event: AstrMessageEvent, prompt: str = ""):
        assert self.runtime.commands is not None
        _suppress_llm(event)
        try:
            fp = _extract_after_cmd(event, prompt)
            source = await self.runtime.commands.prepare_edit(event, fp)
            if (fp and not source.error and callable(getattr(event, "plain_result", None))
                    and self.runtime.commands.precheck_edit(event, fp, has_image=bool(source.data or source.job_label)) is None):
                target = source.job_label or "附带或引用的原图"
                yield event.plain_result(f"🖌️ 正在修改{target}，请稍候...")
            yield _reply_result(event, await self.runtime.commands.cmd_edit(event, fp, image_input=source))
        finally:
            _stop_event(event)

    @filter.command("角色生图")
    async def cmd_char_gen(self, event: AstrMessageEvent, character: str = "", prompt: str = ""):
        assert self.runtime.commands is not None
        _suppress_llm(event)
        try:
            rest = _extract_after_cmd(event, f"{character} {prompt}".strip())
            parts = rest.split(None, 1) if rest else []
            ck, fp = (parts[0] if parts else character), (parts[1] if len(parts) > 1 else (prompt if not parts else ""))
            if ck and fp and self.runtime.commands.precheck_character_generate(event, ck, fp) is None and callable(getattr(event, "plain_result", None)):
                yield event.plain_result(f"🎨 正在为角色「{ck}」绘制图片，请稍候...")
            yield _reply_result(event, await self.runtime.commands.cmd_character_generate(event, ck, fp))
        finally:
            _stop_event(event)

    @filter.command("视觉角色")
    async def cmd_list_chars(self, event: AstrMessageEvent):
        assert self.runtime.commands is not None
        async for item in self._run_simple(event, self.runtime.commands.cmd_list_characters()):
            yield item

    @filter.command("视觉模板")
    async def cmd_list_templates(self, event: AstrMessageEvent):
        assert self.runtime.commands is not None
        async for item in self._run_simple(event, self.runtime.commands.cmd_list_templates()):
            yield item

    @filter.command("切图")
    async def cmd_split(self, event: AstrMessageEvent, grid: str = ""):
        assert self.runtime.commands is not None
        async for item in self._run_simple(
            event, self.runtime.commands.cmd_split(event, _extract_after_cmd(event, grid), image_bytes=await _extract_first_image_bytes(event))
        ):
            yield item

    async def _deliver_tool_job(self, event: Any, res: dict[str, Any]) -> dict[str, Any]:
        job = res.get("job") or {}
        paths = list(job.get("output_paths") or []) if res.get("ok") else []
        return await _cmd.deliver_tool_result(
            event, res, paths, image_cls=Image, chain_cls=MessageChain, context=self.context,
            handle=self.runtime.handle, metadata={"job_id": str(job.get("job_id") or "")},
        )

    @filter.llm_tool(name="visual_search_stickers")
    async def visual_search_stickers(self, event: AstrMessageEvent, query: str, character: str = "", limit: int = 5) -> dict[str, Any]:
        """按情绪、图上文字、标签或角色检索表情包图库。

        Args:
            query(string): 检索关键词、情绪或图上文字。
            character(string): 可选的角色标识过滤。
            limit(number): 返回条数上限（1-12）。
        """
        assert self.runtime.tools is not None
        return await self.runtime.tools.tool_search_stickers(query, character=character, limit=limit, scope_key=_scope_from_event(event))

    @filter.llm_tool(name="visual_send_sticker")
    async def visual_send_sticker(self, event: AstrMessageEvent, sticker_id: str) -> dict[str, Any]:
        """按 sticker_id 发送图库表情包到当前会话，并记录防重复回执。

        Args:
            sticker_id(string): 由 visual_search_stickers 返回的表情包 ID。
        """
        assert self.runtime.tools is not None
        res = await self.runtime.tools.tool_send_sticker(sticker_id, scope_key=_scope_from_event(event))
        return await _cmd.deliver_tool_result(
            event, res, [str(res.get("file_path") or "")] if res.get("ok") else [], image_cls=Image, chain_cls=MessageChain,
            context=self.context, as_sticker=True, handle=self.runtime.handle, runtime=self.runtime, sticker_id=str(res.get("sticker_id") or ""),
        )

    @filter.llm_tool(name="visual_generate_image")
    async def visual_generate_image(
        self, event: AstrMessageEvent, prompt: str, character_key: str = "", template_id: str = "", aspect_ratio: str = "", resolution: str = ""
    ) -> dict[str, Any]:
        """根据文本提示词、可选角色参考形象或提示词模板生成图片并发送到当前会话。

        Args:
            prompt(string): 画面内容描述提示词。
            character_key(string): 可选的角色参考标识。
            template_id(string): 可选的提示词模板 ID。
            aspect_ratio(string): 可选画面比例（如 1:1、16:9、3:4）。
            resolution(string): 可选分辨率（1K/2K/4K）。
        """
        assert self.runtime.tools is not None
        res = await self.runtime.tools.tool_generate_image(
            prompt, character_key=character_key, template_id=template_id, aspect_ratio=aspect_ratio,
            resolution=resolution, scope_key=_scope_from_event(event), requester_user=_sender_from_event(event),
        )
        return await self._deliver_tool_job(event, res)

    @filter.llm_tool(name="visual_edit_image")
    async def visual_edit_image(self, event: AstrMessageEvent, prompt: str, reference_ids: list[str] | None = None, character_key: str = "") -> dict[str, Any]:
        """仅编辑图库图片或角色参考。聊天图片请引导用户附带或引用原图并发送 /改图 <修改要求>。

        Args:
            prompt(string): 具体的图像修改指令。
            reference_ids(array): 图库返回的参考图片 ID 列表，禁止使用聊天图片 ID 或路径。
            character_key(string): 可选的角色参考标识。
        """
        assert self.runtime.tools is not None
        if command_images.has_image_input(event, unresolved_reply=False):
            return {"ok": False, "delivered": False, "error": "chat_image_requires_command", "message": EDIT_GUIDANCE}
        res = await self.runtime.tools.tool_edit_image(
            prompt, reference_ids=reference_ids, character_key=character_key,
            scope_key=_scope_from_event(event), requester_user=_sender_from_event(event),
        )
        return await self._deliver_tool_job(event, res)

    @filter.llm_tool(name="visual_list_characters")
    async def visual_list_characters(self, event: AstrMessageEvent) -> dict[str, Any]:
        """查询已保存的角色档案与参考形象列表。"""
        assert self.runtime.tools is not None
        return await self.runtime.tools.tool_list_characters()

    @filter.llm_tool(name="visual_list_templates")
    async def visual_list_templates(self, event: AstrMessageEvent, category: str = "") -> dict[str, Any]:
        """查询可用的图像生成提示词模板列表。

        Args:
            category(string): 可选的模板分类过滤。
        """
        assert self.runtime.tools is not None
        return await self.runtime.tools.tool_list_templates(category=category)


__all__ = ["VisualMediaPlugin", "VisualMediaRuntime"]
