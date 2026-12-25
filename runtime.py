"""Framework-agnostic runtime wiring store, services, SDK v2 hooks, and REST API."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from chat_dynamics.sdk import ExtensionHandle, register_extension

from .api import register_visual_api
from .character_check import validate_change
from .defaults import (
    API_PREFIX,
    DEFAULT_JOB_TIMEOUT,
    PLUGIN_ID,
    PLUGIN_VERSION,
    apply_visual_config_patch,
    build_visual_config_payload,
    load_config_overrides,
    mask_visual_config,
    normalize_base_visual_config,
)
from .services import (
    BuiltinImageBackend,
    CharacterChecker,
    GenerationService,
    PromptTemplateService,
    QuotaLimitService,
    StickerLibraryService,
    StickerSplitter,
    VisualCommandService,
    VisualToolSuite,
)
from .store import GovernanceStore, StickerFeedbackStore, VisualStore


class VisualMediaRuntime:
    """Wires VisualStore, GovernanceStore, domain services, SDK v2 hooks, and REST API."""

    def __init__(self, data_dir: str | Path, config: dict[str, Any] | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._config_path = self.data_dir / "visual_config.json"
        self._base_config = normalize_base_visual_config(config)
        self.config = load_config_overrides(self._config_path, self._base_config)
        self.handle: ExtensionHandle | None = None
        self.store = VisualStore(self.data_dir / "visual_media.sqlite3")
        self.gov_store = GovernanceStore(self.store)
        self.feedback_store = StickerFeedbackStore(self.store)
        self.library: StickerLibraryService | None = None
        self.splitter = StickerSplitter()
        self.templates: PromptTemplateService | None = None
        self.limits: QuotaLimitService | None = None
        self.generation: GenerationService | None = None
        self.tools: VisualToolSuite | None = None
        self.commands: VisualCommandService | None = None

    def get_config_view(self) -> dict[str, Any]:
        return mask_visual_config(self.config)

    def get_config_payload(self) -> dict[str, Any]:
        return build_visual_config_payload(self.config)

    def _activate_models(self, patch):
        binding = getattr(self, "_model_binding", None)
        key = "character_check_provider"
        # Restoring the original selection must remain possible. The runtime checker
        # will report unsupported legacy settings without sending any image.
        if binding and key in patch and patch[key] != binding.native()[key]:
            validate_change(self.config, {**self.config, **patch})
        self.config.update(patch)
        self.library.embedding_provider_id = str(self.config.get("embedding_provider_id") or "")
        self.generation.checker.provider_id = str(self.config.get("character_check_provider") or "")

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        binding = getattr(self, "_model_binding", None)
        if binding:
            keys = []
            if patch.get("reset"):
                from .defaults import get_config_manager
                group = str(patch.get("group_id") or "").strip()
                keys = [it["key"] for g in get_config_manager().groups if not group or g["id"] == group for it in g["items"]]
            patch = binding.protect(patch, reset_keys=keys)
        return apply_visual_config_patch(self, patch, self._config_path)

    def start(self) -> ExtensionHandle:
        self.store.init()
        self.gov_store.ensure_tables()
        self.feedback_store.ensure_tables()
        handle = register_extension(
            plugin_id=PLUGIN_ID,
            version=PLUGIN_VERSION,
            title="视觉工坊",
            description="表情包图库、统一切图器、角色参考形象与多模态生图改图。",
            official=True,
            api_prefix=API_PREFIX,
        )
        self.handle = handle
        cfg_get = lambda: self.config  # noqa: E731
        self.library = StickerLibraryService(
            self.store,
            self.data_dir,
            llm=handle.llm,
            default_frequency=str(self.config.get("default_sticker_frequency", "auto")),
            enable_embeddings=bool(self.config.get("enable_embedding_search", True)),
            embedding_provider_id=str(self.config.get("embedding_provider_id", "")),
            config_getter=cfg_get,
        )
        self.templates = PromptTemplateService(self.gov_store)
        self.limits = QuotaLimitService(self.gov_store, config_getter=cfg_get)
        backend = BuiltinImageBackend(
            provider=str(self.config.get("image_provider", "google")),
            api_base=str(self.config.get("image_api_base", "")),
            api_key=str(self.config.get("image_api_key", "")),
            model=str(self.config.get("image_model", "gemini-2.5-flash-image-preview")),
            timeout=float(self.config.get("total_timeout", DEFAULT_JOB_TIMEOUT)),
            output_dir=self.data_dir / "generated",
            proxy=str(self.config.get("proxy", "")),
            max_attempts=int(self.config.get("max_attempts_per_key", 3)),
            smart_retry=bool(self.config.get("enable_smart_retry", True)),
        )
        checker = CharacterChecker(
            llm=handle.llm,
            enabled=bool(self.config.get("character_check_enabled", False)),
            provider_id=str(self.config.get("character_check_provider", "")),
            max_images=int(self.config.get("character_check_max_images", 2)),
            timeout=float(self.config.get("character_check_timeout", 60)),
        )
        self.generation = GenerationService(
            handle,
            self.store,
            self.library,
            self.data_dir,
            backend=backend,
            checker=checker,
            templates=self.templates,
            limits=self.limits,
            config_getter=cfg_get,
        )
        self.tools = VisualToolSuite(
            handle,
            self.library,
            self.generation,
            auto_collect_default=bool(self.config.get("auto_collect_stickers", False)),
            config_getter=cfg_get,
            feedback_store=self.feedback_store,
        )
        routes = getattr(handle.hub, "model_routes", None)
        if routes is not None:
            self._model_binding = routes.bind(handle, lambda: self.config, self._activate_models,
                                              lambda: self.store.fetchone("SELECT 1 FROM sticker_embeddings LIMIT 1"))
        self.tools.register_hooks()
        self.commands = VisualCommandService(self.library, self.splitter, self.generation)
        register_visual_api(
            handle,
            store=self.store,
            library=self.library,
            splitter=self.splitter,
            generation=self.generation,
            templates=self.templates,
            limits=self.limits,
            get_config=self.get_config_payload,
            update_config=self.update_config,
        )
        return handle

    def stop(self) -> None:
        if self.generation is not None:
            self.generation.stop()
        if self.handle is not None:
            self.handle.dispose()
            self.handle = None
        self.store.close()
