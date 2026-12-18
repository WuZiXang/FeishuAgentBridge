# Feishu Agent Bridge · 飞书机器人

把飞书里的消息交给 Windows 电脑上的 Codex、Cursor 或 Antigravity，在原对话收取回答、进度和附件。只需准备一个后端。每位部署者使用自己的飞书应用、账号和工作区。

[给安装 Agent 的说明](AIWorkFlow/Bridge/Setup.md#交给安装-agent) · [下载稳定版](https://github.com/WuZiXang/FeishuAgentBridge/releases/latest) · [配置飞书](AIWorkFlow/Bridge/Setup.md#配置飞书) · [日常使用](AIWorkFlow/Bridge/Setup.md#日常使用) · [工作流目录](AIWorkFlow/CATALOG.md)

## 把这个链接发给你的 Agent

https://github.com/WuZiXang/FeishuAgentBridge

**接到仓库链接的 Agent** 请先阅读 [AGENTS.md](AGENTS.md)、[CLAUDE.md](CLAUDE.md) 和 [安装指引](AIWorkFlow/Bridge/Setup.md#交给安装-agent)。用户有安装意图时，按指引检查环境、选择已安装的后端、准备缺失的配置，协助用户在本机授权并验收。最后询问是否将 `app.py` 加入当前用户的 Windows 启动项，未获明确同意就保持原状。不要在聊天里索取密钥。

## 自己安装

1. 使用普通 Windows 账号，将[发布包](https://github.com/WuZiXang/FeishuAgentBridge/releases/latest)完整解压到独立目录。安装 [Python 3.14](https://www.python.org/downloads/windows/)，包含 `py`、pip、venv 和 Tcl/Tk。选一个[后端](AIWorkFlow/Bridge/Setup.md#先选一个后端)并完成登录。
2. [创建飞书企业自建应用](AIWorkFlow/Bridge/Setup.md#配置飞书)，添加机器人，申请单聊收发权限，取得自己的 Open ID。
3. 双击 `setup.bat`。选择与安装目录互不包含的已有工作区，初次使用可以选独立的空文件夹。填写应用凭据和管理员 ID，保存并检查。密钥只在本机输入。
4. 运行 `run.bat`，等长连接接通，在飞书后台订阅接收消息并发布应用。单聊发送 `/状态`，再请机器人算一道简单算术题，验证桥和模型都能回复。
5. 按需选择[登录时自动启动](AIWorkFlow/Bridge/Setup.md#开机自动启动)。安装程序不会替你添加启动项。

## 团队和二次开发

- 初次只响应管理员单聊。按[团队设置](AIWorkFlow/Bridge/Setup.md#让团队使用)分别允许人员和群。群里要单独 @ 机器人，默认开话题，单聊默认直接回复。
- 任务开始时先查桥的 [AIWorkFlow](AIWorkFlow/README.md)，再查当前项目已有的工作流。普通工作目录无需额外文件。可复用回复、文件收发、历史检索、知识提炼和本机多 Agent 审核流程。
- [参数速查](AIWorkFlow/Bridge/Setup.md#参数速查)覆盖各后端、工作区、权限和本机协作。[开发说明](AIWorkFlow/Bridge/Setup.md#二次开发)介绍工具、MCP 和离线测试。[排错表](AIWorkFlow/Bridge/Setup.md#先看哪里排错)可帮助定位连接与授权问题。

这套程序适合个人和互相信任的小团队。请先读[安全说明](SECURITY.md)。运行数据、密钥和会话留在本机，发给机器人处理的内容可能会交给飞书和所选模型服务。

源码按 [MIT](LICENSE) 提供，可使用 **Use this template** 维护自己的副本。项目按发布时状态提供，不承诺持续维护。使用者自行检查[依赖及外部服务](NOTICE.md)、版本变化和权限范围。
