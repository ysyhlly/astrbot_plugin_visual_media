# 更新日志

## 0.6.0 — 2026-12-01

- **轻量前缀标签联合回复协议**：`joint_reply.py` 与 `media_policy.py` 升级为纯文字默认 + `[MEME:<id>]` / `[POKE]` / `[SILENT]` 前缀标签解析（完整保留旧版 JSON 协议回退与元数据清理）。
- **Wave 1–3 创作与治理**：新增一键角色表情包套组、`/make_meme`、pHash 去重与众包策展界面、氛围切换抑制（`vibe_transition`）、多风格系列画作与表情演化 API。
- **稳定性与 2GB 低内存优化**：修复生成提示去重、动态机器人名称与 FAISS 重连，优化启动惰性导入并同步 `series_panels.py` Star stub 修复。

## 0.5.0 — 2026-11-26

- **正式版发布（GA）**：整合全部 `0.5.0-rc.x` `serve-image`/SSRF 安全加固、在途媒体保护、FAISS 锁解耦、`rank-bm25` 依赖声明与热重载修复。
- **静态规范修复**：清理 `tl/web_studio_service.py` 未使用的 `check_remote_url` 导入，全面通过 Ruff 门禁。

## 0.5.0-rc.10 — 2026-11-25

- 安全加固（Batch 1）：加固 `serve-image` 文件边界与 SSRF 防护，全面接入统一管理鉴权与 CSRF 校验。
- 数据与并发修复（Batch 2）：保护在途 `pending` 媒体不被误清，修复任务调度 `KeyError` 与 GIF 缓存锁竞争。
- 性能优化（Batch 3）：解耦 FAISS 锁与远程向量化网络 I/O，并将热点处理下沉后台线程。
- 依赖与发布治理（Batch 4）：声明 `rank-bm25` 依赖并保留纯 Python 优雅回退，加固发布打包、修复 `series_panels` 热重载并同步共享资产。

## 0.5.0-rc.9 — 2026-11-24

- 实时表情包检索独立零间隔并发通道（`call_interactive` + `interactive_embedding_lane`）与 512 条/10m 查询向量缓存，并行本地召回并在超时时回退，仅对 Top-K 在后台线程校验文件存在性。
- 调整 `SMART_EMBEDDING_BONUS_WEIGHT=0.42` 与语义直通门槛（`>=0.35 -> floor 0.10`），修复纯语义高相关候选全被过滤的问题，日志区分 `raw`/`accepted`。
- `openai_compat` 清理死代码、参考图 `asyncio.gather` 并行预处理、拒绝响应快速失败并将 `no_image_retry` 封顶为 1；`_cleanup_orphans` 移出主事件循环，新增 `pending/` 128 MB 上限并收紧磁盘总配额；同步最新 `series_panels.py`。

## 0.5.0-rc.8 — 2026-11-22

- 接入全系列共享 `ProviderBudget` 并发池与 Token/缓存遥测上报（覆盖角色校验、视觉解析、自然情绪分析与 VLM 调用服务），在队列繁忙时优雅降级不阻塞主控群聊回复。
- 下沉主控共享配置（SSOT）：统一解析共享时区、默认 Provider 兜底与 `exclude_groups` 排除护栏，单装未安装主控时保持完整独立运行。
- 同步按语言拆包的 `series-messages.js` 轻加载器（`series-messages-{en,ja,ru}.js` 按需懒加载）及统一 `series_panels.py`。

## 0.5.0-rc.7 — 2026-11-21

- 群间系列面板 v2：统一「群间视觉 · Visual Media」品牌图标与文案，新增系列摘要脉冲、群控矩阵状态、只读联邦搜索与今日生活手账钩子，同步共享 UI Kit。
- 修复表情来源记录与面板匹配：自动收录与偷图工具优先写入带完整适配器身份的 `umo:<UMO>` 来源（无 UMO 时回退 `group:`/`user:`）；面板搜索、分群计数与手账统一经 `origin_target_matches_scope` 兼容历史 `group:`/`user:` 自动收录表情并对完整 UMO 保持严格多适配器隔离。
- 修复 `tools/build_release.py` 根目录白名单遗漏 `logo.png`，确保生成的安装/源码 ZIP 根目录包含 `logo.png`。

## 0.5.0-rc.6 — 2026-11-20

- 统一 `metadata.yaml` 与 `VisualMediaPlugin.author` 的作者归属为 `ysyhlly`（保留 `plugin_id` 确保现有 KV 存储向后兼容）。

## 0.5.0-rc.5 — 2026-11-20

- 优化表情分析与联合挑选的前缀缓存稳定性、像素预览预算控制及辅助提示词拆分（VM-1..VM-4）。
- 合并生产环境验证的空目录缓存、图库版本号追踪与成本优化改进。

## 0.5.0-rc.4

支持在原版 AstrBot 4.29.4 的插件区域直接切换已更新的群间面板。入口和目标均需更新，左侧菜单保留入口。

## 0.5.0-rc.3 — 2026-11-18

角色图交付的联动测试等待真实的队列释放事件，覆盖先交付图像、后完成后台检查的场景。

## 0.5.0-rc.2 — 2026-11-18

系列面板显示安装版本及源码短提交号。

## 0.5.0-rc.1 — 2026-11-17

整合视觉工坊、媒体任务与结果回执、世界视觉参考及表情习惯；包含表情元数据保护、任务可靠性与错误信息脱敏修复。保留上游许可证与来源声明。

## 0.5.0-beta.1.worldrefs.2.reliability.1.memenotes.1

- Filter echoed internal meme descriptions from plain and structured replies; preserve code examples and validate actual meme selection separately.
- Mark image history as internal context and omit request-local candidate IDs.

# 更新记录

## 0.5.0-beta.1.worldrefs.2（私有测试版）

- 新增 `reload_bootstrap.ensure_current` 热重载子模块刷新，与其他群间系列插件对齐。
- 统一工坊与子视图公共层资源引用（`series-ui.css` / `series-panels.js`），消除 CSS `@import` 串行阻塞与 20 份重复静态副本，清理孤立历史构建产物（约 498 KB）。
- 为 `media_behavior`、`media_library`、`media_tasks` 三处 SQLite 存储补齐启动期 `WAL + synchronous=NORMAL`、连接级 `busy_timeout=5000` 与确定性连接关闭。
- 将 `MediaLibrary.reference_path()` 由全量线性扫描优化为带实时可见性校验与自动重建的 `O(1)` 哈希缓存。

## 0.5.0-beta.1.worldrefs.1（私有测试版）

- 角色参考图支持缩略图选择、搜索分页、放大及排序，角色卡片显示封面。
- 总览、角色页和创作台共用生成任务卡，区分生成、核对及交付阶段。
- 新增按原参数重试、参考图对照、原会话重发已有图片；恢复动作带确认与幂等控制。
- 历史信息缺失或提交结果未知时不自动猜测、重复生成；既有世界书角色参考联动保持不变。
- 新增恢复与前端交互回归，未公开发布。

## 0.4.0-beta.2（私有测试版）

- 发送前校验重新读取偏好总开关，关闭后已预取的回合也不会继续套用旧偏好。
- 数据库写入失败纳入审计丢失计数，排队写入与直接写入采用一致口径；记账失败不将已发送的图片变成发送失败。
- 角色生图后台回传保留任务号，使生成、核对和真实图片交付可关联。
- 后台生图只有收到本任务预期图片的当前会话回执才计为图片交付；纯文字通知、其他图片和发往其他会话均不能冒充该任务已交付。
- 增加真实 AstrBot 构建器及 Chat Dynamics 联动钩子的隔离回放；网络、平台发送和测试数据隔离，不发送 QQ 测试消息。

## 0.4.0-beta.1（私有测试版）

- 修正通用图片工具的发送归档：严格核对请求目标与宿主回执，跨会话发送记录到目标会话，不给目标虚构成员身份，也不消耗来源会话的媒体状态。
- 角色核对拒绝矛盾、无依据及格式异常结果；缺图与只检查部分图片不会宣称全部通过。
- 新增媒体偏好、去重、相似图降序、审计保留策略及角色核对的配置项；关闭记录不关闭去重或成员偏好。
- 图片指纹使用流式读取及缓存；数据库与图像计算移到线程，同步发送校验使用预加载内存状态；卸载前等待日志写入结束。
- 旧行为库升级保留原数据；迁移工具关闭 SQLite 连接后再发布目录，配置原子发布失败可回退重试。
- FAISS 改为可选加速依赖，提供已测试依赖约束、私有安装包与完整源码包构建工具。
- 修正数据库操作跨过任务截止时间后被误记为用户取消的问题，保留租约提交与清理结果；清理旧导航的多余翻译项。
- 更新安装、配置、测试、兼容性与发布说明。未公开发布。

## 0.3.0

新增按成员的表达偏好、跨回合去重、媒体决策记录和生成后角色外观核对。

## 0.2.0

整合表情库与生图引擎，增加统一控制台、角色档案、生成图入库及 Chat Dynamics 媒体选择联动。
