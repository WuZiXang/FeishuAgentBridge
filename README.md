# Feishu Agent Bridge

在飞书里给本机 AI 发消息，让它读项目、整理资料、分析附件，或在授权目录中修改文件。对话在原来的单聊、群聊或话题里继续。你用自己的电脑、飞书企业自建应用和模型账号，通过[长连接](https://open.feishu.cn/document/ukTMukTMukTM/uYDNxYjL2QTM24iN0EjN/event-subscription-configure-)收消息，无需公网服务器。

**Windows · Python 3.14 · Codex / Cursor / Antigravity 三选一 · MIT**

[下载 v1.0.0](https://github.com/WuZiXang/FeishuAgentBridge/releases/tag/v1.0.0)　|　[交给 Agent 安装](AGENTS.md)　|　[配置飞书](docs/Feishu.md)　|　[日常使用](docs/Usage.md)　|　[二次开发](docs/Development.md)

> **收到仓库链接的安装 Agent 请先读 [AGENTS.md](AGENTS.md)**。用户希望部署时，按顺序检查环境、准备配置、引导用户在本机输入凭据并完成验收。无需用户向聊天发送密钥。
>
> **使用范围**　适合个人和互相信任的团队。机器人能在电脑上处理文件，内容可能发送给模型服务。请先读[安全说明](SECURITY.md)，用虚构示例试跑。此版本独立发布，后续更新、平台兼容和技术支持没有保证。

## 装好后，试着发四条消息

| 在单聊中逐条发送 | 预期结果 |
| --- | --- |
| `/状态` | 看见后端、当前目录和排队状态 |
| 请读 notes.md，按负责人列出未完成事项。 | 林夏两项，周舟一项，已完成的事项不列出 |
| 这三项中，哪两件事有先后关系？ | 先确定书目，再打印提纲 |
| `/newchat` | 下一句开启新上下文，旧记录仍可在本机查看 |

这个任务使用 [个人助手示例](examples/personal/notes.md)。也可以用 [会议排期代码](examples/dev/README.md) 和 [团队交接工作流](examples/team/AIWorkFlow/README.md) 体验读代码、按业务规则整理交接。

## 自己安装

1. 下载 [Release](https://github.com/WuZiXang/FeishuAgentBridge/releases/tag/v1.0.0) 的 Windows 源码包并完整解压到独立目录，或用 Git 克隆。使用普通 Windows 账号，安装 [Python 3.14](https://www.python.org/downloads/windows/) 和 `py` 启动器，保留 pip、venv 和 Tcl/Tk。
2. 在[后端与参数](docs/Configuration.md)中挑一个自己可用的后端，确认能在本机登录。其他两个可以不配。
3. 按[飞书配置第 1、2 步](docs/Feishu.md)创建自建应用，添加机器人、开单聊权限并取得当前应用下自己的 Open ID。
4. 双击 `setup.bat`。它创建专用 `.venv`、安装固定依赖、初始化空会话库并打开配置窗口。填写管理员 Open ID、App ID、App Secret，初次保留 `examples/personal`。选择 Cursor 时还要填模型 ID 和 API Key。密钥只在本机输入。
5. 保存并检查，双击 `run.bat`。保持窗口运行，按[飞书配置第 3 至 5 步](docs/Feishu.md#3-先在本机连上飞书)保存长连接、订阅消息并发布应用。发布生效后再发送上面的测试问题。

关闭窗口会缩到托盘。要结束程序，请点“退出并断开”。电脑关机或休眠时无法及时回复。升级、迁移和重装前请先备份本地文件。

## 接到自己的项目

- **日常对话**　支持排队、进度卡片、停止任务、引用、群话题、图片和附件。云文档按应用权限和目标资源的分享范围读取。详见[用法和命令](docs/Usage.md)。
- **团队使用**　初始仅管理员可以单聊。给同事登记角色、单独允许指定群，再按群设置默认工作区、模型和记忆。详见[团队设置](docs/Usage.md#让团队使用)。
- **扩展底座**　工作区可以只有普通文件。需要自定义流程时，参考 [AIWorkFlow 示例](examples/team/AIWorkFlow/CATALOG.md)。要加工具、接 MCP 或新后端，请读[开发指南](docs/Development.md)。
- **离线诊断**　在安装目录运行 `.\setup.bat check`，按 `needs` 补齐参数。`ready` 仅表示本机检查通过。连不上、收不到消息或没有模型回复时，逐项查[排错表](docs/Feishu.md#先看哪里排错)。

## 版本与复用

本版本提供通用桥接源码、测试、文档和虚构示例。可用 GitHub 的 **Use this template** 创建自己的独立项目。运行配置、登录信息、对话和附件应留在本机。自行发布时，请另外检查 Git 历史、暂存文件、测试数据和截图。

本仓库代码按 [MIT 许可](LICENSE)提供。外部服务、模型、命令行工具和依赖包各自适用其服务条款或许可。见[依赖说明](NOTICE.md)。
