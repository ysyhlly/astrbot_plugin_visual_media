"""QQ (OneBot v11 / aiocqhttp / NapCat) sticker delivery helper delegating to `chat_dynamics.sdk`."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

logger = logging.getLogger("visual_media.qq_sticker")

try:
    from chat_dynamics.sdk import (
        STICKER_SUMMARY,
        build_qq_sticker_segments,
        is_sticker_attachment,
        parse_aiocqhttp_umo,
        resolve_aiocqhttp_client,
        resolve_sticker_file_value,
        try_send_qq_sticker,
        try_send_qq_sticker_for_event,
    )
except ImportError:  # pragma: no cover - fallback for older chat_dynamics SDK releases
    STICKER_SUMMARY = "[动画表情]"
    _MAX_STICKER_BYTES = 20 * 1024 * 1024

    def is_sticker_attachment(att: Any) -> bool:
        return isinstance(att, dict) and str(att.get("type") or "").strip().lower() == "sticker"

    def parse_aiocqhttp_umo(umo: str) -> tuple[str, bool, int] | None:
        parts = str(umo or "").strip().split(":", 2)
        if len(parts) != 3 or not parts[0].strip() or not parts[2].strip():
            return None
        pid, mtype, sid = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if mtype == "GroupMessage":
            is_group, raw_id = True, sid.split("_")[-1].strip()
        elif mtype == "FriendMessage":
            is_group, raw_id = False, sid
        else:
            return None
        return (pid, is_group, int(raw_id)) if (raw_id.isascii() and raw_id.isdigit() and int(raw_id) > 0) else None

    def resolve_aiocqhttp_client(context: Any, platform_id: str) -> Any | None:
        if context is None or not platform_id:
            return None
        plat = None
        if callable(get_inst := getattr(context, "get_platform_inst", None)):
            with contextlib.suppress(Exception):
                plat = get_inst(platform_id)
        if plat is None:
            return None
        meta = plat.meta() if callable(getattr(plat, "meta", None)) else getattr(plat, "meta", None)
        if str(getattr(meta, "name", "") or "").strip().lower() != "aiocqhttp":
            return None
        bot = plat.get_client() if callable(getattr(plat, "get_client", None)) else getattr(plat, "bot", None)
        return bot if (bot is not None and callable(getattr(bot, "call_action", None))) else None

    def _encode_local_sync(raw_path: str) -> str:
        val = str(raw_path or "").strip()
        if val.startswith("file://"):
            sp = urlsplit(val)
            val = unquote(sp.path or "")
            if len(val) >= 3 and val[0] == "/" and val[1].isalpha() and val[2] == ":":
                val = val[1:]
        p = Path(val)
        try:
            if not p.is_file() or not (0 < p.stat().st_size <= _MAX_STICKER_BYTES):
                return ""
            raw = p.read_bytes()
        except OSError:
            return ""
        return f"base64://{base64.b64encode(raw).decode('ascii')}" if raw else ""

    async def resolve_sticker_file_value(*, file_path: str = "", url: str = "", base64_data: str = "") -> str:
        for val in (str(file_path or "").strip(), str(url or "").strip()):
            if not val:
                continue
            if val.startswith(("base64://", "http://", "https://")):
                return val
            if encoded := await asyncio.to_thread(_encode_local_sync, val):
                return encoded
        b64 = str(base64_data or "").strip()
        return (b64 if b64.startswith("base64://") else f"base64://{b64}") if b64 else ""

    def build_qq_sticker_segments(file_val: str, *, reply_to_msg_id: str = "", summary: str = STICKER_SUMMARY) -> list[dict[str, Any]]:
        segs: list[dict[str, Any]] = []
        if qid := str(reply_to_msg_id or "").strip():
            segs.append({"type": "reply", "data": {"id": qid}})
        segs.append({"type": "image", "data": {"file": file_val, "sub_type": 1, "summary": summary or STICKER_SUMMARY}})
        return segs

    async def try_send_qq_sticker(context: Any, umo: str, attachment: dict[str, Any], *, reply_to_msg_id: str = "", summary: str = STICKER_SUMMARY, self_id: Any = None) -> bool:
        parsed = parse_aiocqhttp_umo(umo)
        if parsed is None or (bot := resolve_aiocqhttp_client(context, parsed[0])) is None:
            return False
        file_val = await resolve_sticker_file_value(file_path=str(attachment.get("file_path") or ""), url=str(attachment.get("url") or ""), base64_data=str(attachment.get("base64") or ""))
        if not file_val:
            return False
        segs = build_qq_sticker_segments(file_val, reply_to_msg_id=reply_to_msg_id, summary=summary)
        routing = {"self_id": self_id} if self_id else {}
        try:
            if parsed[1]:
                await bot.call_action("send_group_msg", group_id=parsed[2], message=segs, **routing)
            else:
                await bot.call_action("send_private_msg", user_id=parsed[2], message=segs, **routing)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Fallback QQ sticker send failed for %s: %s", umo, exc)
            return False

    async def try_send_qq_sticker_for_event(event: Any, file_path: str = "", *, url: str = "", base64_data: str = "", context: Any = None, reply_to_msg_id: str = "", summary: str = STICKER_SUMMARY) -> bool:
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        ok = await try_send_qq_sticker(context, umo, {"file_path": file_path, "url": url, "base64": base64_data}, reply_to_msg_id=reply_to_msg_id, summary=summary)
        if ok:
            with contextlib.suppress(Exception):
                event._has_send_oper = True
        return ok


__all__ = [
    "STICKER_SUMMARY",
    "build_qq_sticker_segments",
    "is_sticker_attachment",
    "parse_aiocqhttp_umo",
    "resolve_aiocqhttp_client",
    "resolve_sticker_file_value",
    "try_send_qq_sticker",
    "try_send_qq_sticker_for_event",
]
