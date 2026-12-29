"""Prompt Template Library and Quota / Rate Limits Governance services."""

from __future__ import annotations

import re
import time
import uuid
from datetime import datetime
from typing import Any

from ..defaults import SUPPORTED_ASPECT_RATIOS, scope_candidates
from ..store import GovernanceStore
from .sticker_utils import normalize_labels

_TID_RE = re.compile(r"^[\w-]{1,64}$")
_VALID_SCOPE_TYPES = frozenset({"global", "group", "user"})
_scope_candidates = scope_candidates


def _local_day_start_ts() -> float:
    now = datetime.now().astimezone()
    return datetime(now.year, now.month, now.day, tzinfo=now.tzinfo).timestamp()


def format_deny_reason(reason: str) -> str:
    raw = str(reason or "").strip().strip("'\"")
    if raw.startswith("group_not_whitelisted"):
        return "当前群聊未在生图白名单内，暂不可使用生图功能。"
    if raw.startswith("group_blacklisted"):
        return "当前群聊已禁用生图功能。"
    if raw.startswith("global_rate_limit_exceeded"):
        detail = raw.split(":", 1)[1] if ":" in raw else ""
        return f"全服生图请求过于频繁（上限 {detail}），请稍后再试。" if detail else "全服生图请求过于频繁，请稍后再试。"
    if raw.startswith("session_rate_limit_exceeded"):
        detail = raw.split(":", 1)[1] if ":" in raw else ""
        return f"当前会话生图请求过于频繁（上限 {detail}），请稍后再试。" if detail else "当前会话生图请求过于频繁，请稍后再试。"
    if raw.startswith("daily_quota_exceeded"):
        detail = raw.split("(", 1)[1].rstrip(")") if "(" in raw else ""
        return f"今日生图额度已用完（{detail}），请明天再来。" if detail else "今日生图额度已用完，请明天再来。"
    if raw.startswith("rule_rate_limit_exceeded"):
        return "触发限流规则，请稍后再试。"
    if raw == "generation_disabled_by_policy":
        return "当前群聊已关闭生图权限。"
    if raw == "prompt is required.":
        return "请提供有效的画面描述。"
    if raw.startswith("Prompt template not found:"):
        tid = raw.split(":", 1)[1].strip()
        return f"未找到指定的提示词模板「{tid}」，可使用 /视觉模板 查看可用模板。"
    if raw.startswith("Character profile not found:"):
        ckey = raw.split(":", 1)[1].strip()
        return f"未找到角色参考档案「{ckey}」，可使用 /视觉角色 查看已配置角色。"
    if raw.startswith("Reference file missing on disk:"):
        return "参考图片文件已失效或被清理，请重新附带图片或先执行 /生图。"
    if raw.startswith("Reference path outside allowed directories:"):
        return "参考图片路径不受允许。"
    if "requires image_api_key" in raw:
        return "尚未配置生图 API Key，请联系管理员在后台「视觉工坊」完成配置。"
    if raw == "timeout":
        return "生图超时，请稍后重试。"
    if raw == "background_queue_full":
        return "当前生图队列已满，请稍后再试。"
    return raw or "请求被限流或权限策略拒绝。"


class PromptTemplateService:
    """Manages reusable image generation prompt templates."""

    def __init__(self, gov_store: GovernanceStore) -> None:
        self.gov_store = gov_store

    def list_templates(self, *, category: str = "", keyword: str = "") -> list[dict[str, Any]]:
        return self.gov_store.list_templates(category=category, keyword=keyword)

    def get_template(self, template_id: str) -> dict[str, Any] | None:
        return self.gov_store.get_template(template_id)

    def upsert_template(self, data: dict[str, Any]) -> dict[str, Any]:
        tid = str(data.get("template_id") or "").strip() or f"tpl_{uuid.uuid4().hex[:8]}"
        if not _TID_RE.fullmatch(tid):
            raise ValueError("template_id must be 1-64 alphanumeric/underscore/hyphen characters.")
        prompt = str(data.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("prompt is required for a prompt template.")
        ar = str(data.get("aspect_ratio") or "1:1").strip()
        if ar not in SUPPORTED_ASPECT_RATIOS:
            ar = "1:1"
        res = str(data.get("resolution") or "1K").strip().upper()
        if res not in {"1K", "2K", "4K"}:
            res = "1K"
        return self.gov_store.upsert_template(
            {
                "template_id": tid,
                "name": str(data.get("name") or tid).strip()[:80],
                "category": str(data.get("category") or "general").strip()[:32],
                "prompt": prompt,
                "negative_prompt": str(data.get("negative_prompt") or "").strip()[:1000],
                "aspect_ratio": ar,
                "resolution": res,
                "tags": normalize_labels(data.get("tags"), max_items=8),
            }
        )

    def delete_template(self, template_id: str) -> bool:
        return self.gov_store.delete_template(template_id)

    def render(self, template_id: str, user_prompt: str = "", *, record_use: bool = False) -> dict[str, Any]:
        tpl = self.gov_store.get_template(template_id)
        if tpl is None:
            raise KeyError(f"Prompt template not found: {template_id}")
        clean_user = str(user_prompt or "").strip()
        raw_tpl = tpl["prompt"]
        if "{prompt}" in raw_tpl:
            rendered = raw_tpl.replace("{prompt}", clean_user).strip(" ,，")
        elif clean_user:
            rendered = f"{raw_tpl}, {clean_user}"
        else:
            rendered = raw_tpl
        if record_use:
            self.gov_store.increment_template_use(template_id)
        return {
            "template_id": tpl["template_id"],
            "name": tpl["name"],
            "prompt": rendered,
            "negative_prompt": tpl["negative_prompt"],
            "aspect_ratio": tpl["aspect_ratio"],
            "resolution": tpl["resolution"],
        }


class QuotaLimitService:
    """Enforces per-group, per-user, and global generation quotas and rate limits."""

    def __init__(self, gov_store: GovernanceStore, config_getter: Any = None) -> None:
        self.gov_store = gov_store
        self._config_getter = config_getter

    def _cfg(self) -> dict[str, Any]:
        if callable(self._config_getter):
            val = self._config_getter()
            if isinstance(val, dict):
                return val
        return {}

    def list_state(self) -> dict[str, Any]:
        cfg = self._cfg()
        day_start = _local_day_start_ts()
        win_start = time.time() - max(5, int(cfg.get("global_rate_limit_period_seconds", 60)))
        return {
            "group_limit_mode": str(cfg.get("group_limit_mode", "none")),
            "group_limit_list": list(cfg.get("group_limit_list") or []),
            "global_rate_limit": {
                "enabled": bool(cfg.get("global_rate_limit_enabled", False)),
                "period_seconds": int(cfg.get("global_rate_limit_period_seconds", 60)),
                "max_requests": int(cfg.get("global_rate_limit_max_requests", 5)),
            },
            "default_rate_limit": {
                "enabled": bool(cfg.get("default_rate_limit_enabled", False)),
                "period_seconds": int(cfg.get("default_rate_limit_period_seconds", 60)),
                "max_requests": int(cfg.get("default_rate_limit_max_requests", 5)),
            },
            "rules": self.gov_store.list_rules(),
            "usage": {
                "today_total": self.gov_store.count_usage(since_ts=day_start),
                "recent_window_total": self.gov_store.count_usage(since_ts=win_start),
                "today_by_scope": self.gov_store.usage_by_scope(since_ts=day_start),
            },
        }

    def upsert_rule(self, data: dict[str, Any]) -> dict[str, Any]:
        rid = str(data.get("rule_id") or "").strip() or f"rule_{uuid.uuid4().hex[:8]}"
        if not _TID_RE.fullmatch(rid):
            raise ValueError("rule_id must be 1-64 alphanumeric/underscore/hyphen characters.")
        stype = str(data.get("scope_type") or "group").strip()
        if stype not in _VALID_SCOPE_TYPES:
            raise ValueError(f"scope_type must be one of {sorted(_VALID_SCOPE_TYPES)}.")
        return self.gov_store.upsert_rule({**data, "rule_id": rid, "scope_type": stype})

    def delete_rule(self, rule_id: str) -> bool:
        return self.gov_store.delete_rule(rule_id)

    def reset_usage(self, *, scope_id: str = "") -> int:
        return self.gov_store.reset_usage(scope_id=scope_id)

    def check_allowed(self, *, group_id: str = "", user_id: str = "") -> tuple[bool, str]:
        """Check group allow/deny list, global/default rate limits, and custom quota rules."""
        cfg = self._cfg()
        now = time.time()
        day_start = _local_day_start_ts()
        group_id, user_id = str(group_id or "").strip(), str(user_id or "").strip()

        mode = str(cfg.get("group_limit_mode", "none"))
        glist = {str(g).strip() for g in (cfg.get("group_limit_list") or []) if str(g).strip()}
        group_cands = _scope_candidates(group_id)
        if group_cands and mode == "whitelist" and not (group_cands & glist):
            return False, f"group_not_whitelisted:{group_id}"
        if group_cands and mode == "blacklist" and bool(group_cands & glist):
            return False, f"group_blacklisted:{group_id}"

        if bool(cfg.get("global_rate_limit_enabled", False)):
            period = max(5, int(cfg.get("global_rate_limit_period_seconds", 60)))
            limit = max(1, int(cfg.get("global_rate_limit_max_requests", 5)))
            if self.gov_store.count_usage(since_ts=now - period) >= limit:
                return False, f"global_rate_limit_exceeded:{limit}/{period}s"

        scope_id = group_id or user_id
        if scope_id and bool(cfg.get("default_rate_limit_enabled", False)):
            period = max(5, int(cfg.get("default_rate_limit_period_seconds", 60)))
            limit = max(1, int(cfg.get("default_rate_limit_max_requests", 5)))
            if self.gov_store.count_usage(scope_type="group" if group_id else "user", scope_id=scope_id,
                                          session_only=True, since_ts=now - period) >= limit:
                return False, f"session_rate_limit_exceeded:{limit}/{period}s"

        for rule in self.gov_store.list_rules():
            if not rule["enabled"]:
                continue
            target_ids: set[str] | None = None
            if rule["scope_type"] == "global":
                target_ids = None
            elif rule["scope_type"] == "group":
                if not group_id or (rule["scope_id"] and rule["scope_id"] not in group_cands):
                    continue
                target_ids = group_cands
                if rule["scope_id"].count(":") == 2:
                    target_ids = {rule["scope_id"]}
            elif rule["scope_type"] == "user":
                if not user_id or (rule["scope_id"] and rule["scope_id"] != user_id):
                    continue
                target_ids = {user_id}

            if rule["daily_limit"] > 0:
                used = self.gov_store.count_usage(
                    scope_type="" if rule["scope_type"] == "global" else rule["scope_type"],
                    scope_ids=target_ids,
                    since_ts=day_start,
                )
                if used >= rule["daily_limit"]:
                    return False, f"daily_quota_exceeded:{rule['rule_id']}({used}/{rule['daily_limit']})"
            if rule["max_requests"] > 0:
                used_win = self.gov_store.count_usage(
                    scope_type="" if rule["scope_type"] == "global" else rule["scope_type"],
                    scope_ids=target_ids,
                    since_ts=now - rule["period_seconds"],
                )
                if used_win >= rule["max_requests"]:
                    return False, f"rule_rate_limit_exceeded:{rule['rule_id']}"
        return True, ""

    def record_job(self, *, group_id: str = "", user_id: str = "", job_id: str = "") -> None:
        group_id, user_id = str(group_id or "").strip(), str(user_id or "").strip()
        if group_id and user_id and not job_id:
            job_id = f"usage_{uuid.uuid4().hex}"
        recorded = False
        if group_id:
            self.gov_store.record_usage("group", group_id, job_id=job_id)
            recorded = True
        if user_id:
            self.gov_store.record_usage("user", user_id, job_id=job_id)
            recorded = True
        if not recorded:
            self.gov_store.record_usage("global", "global", job_id=job_id)

    def release_job(self, job_id: str) -> int:
        return self.gov_store.delete_usage_by_job(job_id)
