"""Purpose-limited group intake. The only path to review is an explicit QQ image marker."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, replace
from typing import Any

from chat_dynamics.sdk import TurnEvent, parse_aiocqhttp_umo

from . import persona_review as audit
from . import sticker_intake_media as media

try:
    from astrbot.api import logger
except ImportError:
    logger = logging.getLogger("visual_media.persona_intake")

_DECLINE = re.compile(
    r"隐私|私密|身份证|银行卡|病历|护照|验证码|聊天记录|群聊截图|个人信息|本人照片|自照|自拍|"
    r"(?:(?<![识特区分告])别(?!人|的)|不许|不要|不准|不想|不希望|不需要|不同意|不可以|不允许|禁止|严禁|请勿|不让|勿)"
    r"[^，,。！？!?；;\n]{0,14}(?:偷|拿|用|收|留|存|传|学|录|转|分析|识别|分享|看|截|下载|发图|公开)|"
    r"不外传|仅供查看|阅后即焚|只能看|不可转|禁止二传|拒绝收录|仅限私聊|不授权",
)
_LOCAL = re.compile(r"本群|咱群|群内|群友|小群|只在这|内部梗|群梗|群主|群规|群管|仅限群|仅本群")
_MAX_QUEUE = 3
_MAX_AGE = 360
_COOLDOWN = {"rejected": 6 * 3600, "low_score": 3600, "invalid_format": 120}


@dataclass(frozen=True, slots=True)
class Scope:
    umo: str
    group: str
    persona: str
    profile: audit.Profile
    group_only: bool
    created: float
    provider_id: str = audit.LOCAL_VISION

    @property
    def origin(self) -> str:
        return f"{self.umo.split(':', 1)[0]}:GroupMessage:{self.group}"


class PersonaIntake:
    """One outstanding job per group, bounded local review with no persistence of rejected inputs."""

    def __init__(self, owner: Any) -> None:
        self.owner = owner
        self.library = owner.library
        self.handle = owner.handle
        self.stats: Counter[str] = Counter()
        self._busy: dict[str, str] = {}
        self._recent: OrderedDict[tuple[str, str, str], float] = OrderedDict()
        self._inflight: set[str] = set()
        self._last: dict[str, float] = {}
        self._epochs: dict[str, int] = {}
        self.temp_dir = self.library.data_dir.parent.parent / "temp"

    def invalidate(self, event: Any) -> None:
        if event.umo in self._busy:
            self._epochs[event.umo] = self._epochs.get(event.umo, 0) + 1

    def announce(self) -> None:
        cfg = self.owner._cfg()
        if cfg.get("sticker_intake") == "persona_qq":
            logger.info("QQ persona intake ready enabled=%s local=%s profiles=%d",
                        bool(cfg.get("auto_collect_stickers")), audit.supports(cfg.get("vision_provider_id"), "vision"),
                        len(cfg.get("sticker_intake_personas") or ()))

    def _enabled(self, scope: Scope, epoch: int) -> bool:
        cfg = self.owner._cfg()
        if (self.handle.disposed or cfg.get("sticker_intake") != "persona_qq" or not cfg.get("auto_collect_stickers")
                or cfg.get("vision_provider_id") != scope.provider_id or not audit.supports(scope.provider_id, "vision")
                or scope.persona not in (cfg.get("sticker_intake_personas") or ())
                or self._epochs.get(scope.umo, 0) != epoch or time.monotonic() - scope.created > _MAX_AGE):
            return False
        return self.owner._target_allowed(
            scope.origin, mode=str(cfg.get("steal_target_filter_mode", "whitelist_first")),
            whitelist=list(cfg.get("steal_target_whitelist") or []), blacklist=list(cfg.get("steal_target_blacklist") or []),
        )

    def _allowed(self, scope: Scope, epoch: int) -> bool:
        if not self._enabled(scope, epoch):
            return False
        with self.library.store.pending_transaction():
            pref = self.library.store.get_preference(scope.group, scope.persona)
            return pref is None or (pref.auto_collect and pref.allow_stickers and pref.frequency != "off")

    def _skip(self, reason: str) -> None:
        self.stats[reason] += 1
        logger.debug("QQ persona intake skipped reason=%s", reason)

    def submit(self, event: TurnEvent, attachments: list[Any]) -> None:
        meta = event.metadata
        route = parse_aiocqhttp_umo(event.umo)
        if (event.is_bot or not event.group_id or meta.get("is_private") or not route or not route[1]
                or str(route[2]) != event.group_id or not event.persona_id
                or event.sender_id == meta.get("bot_id") or meta.get("image_blocked")):
            return
        indices = meta.get("qq_sticker_indices")
        if not isinstance(indices, (list, tuple)) or not indices:
            return
        self.stats["marked"] += 1
        words = event.text + "\n" + str(meta.get("reply_text") or meta.get("reply_to_text") or "")
        profile = audit.Profile.from_metadata(meta)
        if _DECLINE.search(words) or profile is None:
            return self._skip("privacy_or_profile")
        ts = time.monotonic()
        scope = Scope(event.umo, event.group_id, event.persona_id, profile, bool(_LOCAL.search(words)), ts,
                      self.owner._cfg().get("vision_provider_id"))
        epoch = self._epochs.get(scope.umo, 0)
        if not self._enabled(scope, epoch):
            return self._skip("disabled")
        if (scope.origin in self._busy.values() or len(self._busy) >= _MAX_QUEUE
                or ts - self._last.get(scope.origin, -60) < 12):
            return self._skip("busy")
        # Keep exactly one materialized, marked image. Never capture the event, sender or room history.
        item = next((attachments[i] for i in indices if type(i) is int and 0 <= i < len(attachments)
                     and isinstance(attachments[i], dict)), None)
        if not item:
            return self._skip("no_image")
        candidate = {k: item[k] for k in ("file_path", "url", "base64", "bytes") if k in item}
        self._busy[scope.umo] = scope.origin
        finished = asyncio.Event()
        self.owner._bg_collect_events.add(finished)
        key = ""

        def done() -> None:
            if finished.is_set():
                return
            if key:
                self._inflight.discard(key)
            self._busy.pop(scope.umo, None)
            self._epochs.pop(scope.umo, None)
            self.owner._bg_collect_events.discard(finished)
            finished.set()

        async def prepare() -> None:
            nonlocal key
            handed = False
            try:
                if not await asyncio.to_thread(self._allowed, scope, epoch):
                    self._skip("preference")
                    return
                cfg = self.owner._cfg()
                limit = min(media.MAX_BYTES, int(cfg.get("upload_max_mb", 20)) * 1024**2)
                raw = await asyncio.to_thread(media.read_materialized, candidate, self.temp_dir, limit)
                if not raw:
                    self._skip("missing")
                    return
                pic = await asyncio.to_thread(media.decode, raw)
                candidate.clear()
                if not self._enabled(scope, epoch):
                    return
                if why := await asyncio.to_thread(media.check, self.library.store, pic, cfg):
                    self._skip(why)
                    return
                fingerprint = (scope.persona, scope.origin, pic.sha)
                if (pic.sha in self._inflight or self._recent.get(fingerprint, 0) > time.monotonic()
                        or not self._enabled(scope, epoch)):
                    self._skip("recent")
                    return
                key = pic.sha
                self._inflight.add(key)
                self._last[scope.origin] = time.monotonic()
                if len(self._last) > 128:
                    self._last.pop(next(iter(self._last)))
                attempts = 0

                async def run() -> None:
                    nonlocal attempts
                    attempts += 1
                    try:
                        if attempts <= 2 and not finished.is_set() and await asyncio.to_thread(self._allowed, scope, epoch):
                            retry = await self._judge(scope, epoch, pic, fingerprint)
                            if retry and attempts == 1 and self._enabled(scope, epoch):
                                # Re-enter SDK admission behind other work, never sleep in a worker.
                                if self.handle.llm.submit_background(
                                    run, name="visual_media:persona_retry", timeout=65, on_drop=done, deferrable_umo=scope.umo,
                                ):
                                    self.stats["retry_queued"] += 1
                                    return
                                self._skip("retry_dropped")
                    except asyncio.CancelledError:
                        # SDK may requeue a preempted foreground-safe job. Its final drop calls done.
                        raise
                    except Exception as exc:
                        self._skip("review_" + type(exc).__name__)
                    done()

                handed = self.handle.llm.submit_background(run, name="visual_media:persona_review", timeout=65, on_drop=done, deferrable_umo=scope.umo)
                if not handed:
                    self._skip("queue")
            except Exception as exc:
                self._skip("prepare_" + type(exc).__name__)
            finally:
                if not handed:
                    done()

        try:
            if not self.handle.submit_io(prepare, name="visual_media:sticker_prepare", timeout=10, on_drop=done):
                done()
        except Exception:
            done()

    async def _judge(self, scope: Scope, epoch: int, pic: media.Picture, fingerprint: tuple[str, str, str]) -> bool:
        if why := await asyncio.to_thread(media.check, self.library.store, pic, self.owner._cfg()):
            self._skip(why)
            return False
        if not self._enabled(scope, epoch):
            return False
        self.stats["reviewed"] += 1
        result = await audit.review_result(self.handle.llm, pic.preview, scope.profile, pic.frames, scope.umo, provider_id=scope.provider_id)
        if not self._enabled(scope, epoch):
            return False
        verdict = result.verdict
        if verdict is None:
            outcome = result.outcome
            self._recent[fingerprint] = time.monotonic() + _COOLDOWN[outcome]
            self._recent.move_to_end(fingerprint)
            if len(self._recent) > 512:
                self._recent.popitem(last=False)
        else:
            self._recent.pop(fingerprint, None)
            if scope.group_only and verdict.scope == "public":
                verdict = replace(verdict, scope="group")
            outcome = await media.save(
                self.library.store, self.library.stickers_dir, pic, verdict, scope.origin,
                lambda: self._allowed(scope, epoch), self.owner._cfg,
            )
        self.stats[outcome] += 1
        logger.info("QQ persona intake outcome=%s frames=%d", outcome, pic.frames)
        return result.outcome == "invalid_format"
