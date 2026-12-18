# 第三方依赖和服务

本仓库的 [MIT 许可](LICENSE)适用于本项目贡献的代码与文档。发行包不附带 Python 运行时、模型、第三方 CLI、SDK 安装包或账号。安装脚本依据 [requirements.txt](requirements.txt) 将依赖下载到本机虚拟环境。各软件和服务的权利及使用限制以各自条款为准。

- [Cursor SDK](https://pypi.org/project/cursor-sdk/) 使用其自身许可。桥使用它的共用工具定义，使用 Cursor 后端时还需要有权使用的密钥和模型。
- [飞书开放平台](https://open.feishu.cn/) 的应用、权限和消息 API 受平台规则及组织策略约束。Python SDK 见 [lark-oapi](https://pypi.org/project/lark-oapi/)。
- [Codex CLI](https://developers.openai.com/codex/cli/) 和 [Antigravity CLI](https://antigravity.google/docs/install/) 由用户自行选择、获取并授权。
- 界面与系统组件使用 [pystray](https://pypi.org/project/pystray/)、[Pillow](https://pypi.org/project/Pillow/)、[psutil](https://pypi.org/project/psutil/)，内容解析使用 [markdown-it-py](https://pypi.org/project/markdown-it-py/)。可用 `.\.venv\Scripts\python.exe -m pip show 包名` 查看本机包信息。

项目由社区独立开发，与上述平台没有官方隶属关系。
