![群间 V2](./cover.png)

# 群间视觉 · Visual Media

在「视觉工坊」管理表情、角色参考图和生图模板。支持批量上传、切图、查找相似图和恢复隔离图片。

## 2.7.0 升级说明

本扩展随群间系列同步到 2.7.0。本次功能更新集中在群间核心与群间记忆。升级时请先更新群间核心，再更新已安装的扩展，重启 AstrBot 并刷新面板。

## 2.6.3 升级说明

多名角色共用一张参考图时，解除其中一名角色的隔离会核对其他角色的隔离状态。修复重载后生图任务一直显示运行中，以及已删除任务重新出现的问题。

## 安装与使用

支持 AstrBot 4.29.4 及更高的 4.x 版本。请先安装并启用 [群间核心 v2](https://github.com/ysyhlly/astrbot_plugin_chat_dynamics)，再安装本扩展。在 AstrBot 插件市场按名称搜索，也可使用本仓库的 GitHub 地址安装。

1. 打开图库，添加一张可公开使用的图片并填写标签。群限定图片要指定目标群。
2. 用 `/找表情 开心` 按关键词检索。后台重复上传不会替你审核待审图片，需在图库中明确调整可见范围。
3. 如需生图或改图，单独配置图像服务。`/视觉模板` 可查看模板。

聊天识图由群间核心控制，和图库自动收录、生图权限分别配置。

[表情选择和可见范围](https://github.com/ysyhlly/astrbot-dynamics-v2/blob/main/docs/GROUP_STICKER_CHOICES.md) · [群间系列与升级说明](https://github.com/ysyhlly/astrbot-dynamics-v2#readme) · [早期版本许可与署名](./licenses/previous/)
