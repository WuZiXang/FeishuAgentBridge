# 选择后端与配置参数

[回到首页](../README.md) · [飞书后台](Feishu.md) · [权限说明](../SECURITY.md)

## 先选一个后端

初装时只启用一个。已在使用的 CLI 以启动飞书桥的 Windows 账号登录。请用该账号的普通终端验证安装，避免使用管理员权限。服务商账号、可选模型、用量和费用由使用者自行管理。

| 选择 | 安装及本机验证 | 向导填写 |
| --- | --- | --- |
| [Codex CLI](https://developers.openai.com/codex/cli/) | 可用 npm 安装 `npm install -g @openai/codex`。运行 `codex --version`、`codex login` 和 `codex login status`，在个人终端完成授权。`codex exec --help` 应有 `--ignore-user-config`、`--sandbox` 和 `--add-dir` | 选择 `codex`。模型可留空；找不到命令时在配置中指定 `codex_bin` |
| [Cursor SDK](https://cursor.com/docs/sdk) | 向导安装 Python SDK。使用自己有权使用的 Cursor API Key 和账号支持的本地模型 ID。仅登录编辑器不足以完成 SDK 配置 | 选择 `cursor`，填写模型 ID 和密钥。也可预先设置 `CURSOR_API_KEY` |
| [Antigravity CLI](https://antigravity.google/docs/install/) | 安装 Windows 版 `agy`，运行 `agy login` 和 `agy models`。命令说明见[官方参考](https://antigravity.google/docs/cli/reference/) | 选择 `antigravity`。模型可留空；找不到命令时指定 `antigravity_bin` |

同一套程序可以启用多个后端。例如，先在本机完成两个后端的登录，退出桥，在 `config.json` 中只调整下列两项，再检查并重启。

```json
{
  "default_backend": "codex",
  "enabled_backends": ["codex", "antigravity"]
}
```

在“群”页为群或单聊单独选择。切换会打开新上下文。停用某个后端前先取消对应绑定。Codex 和 Antigravity 使用各自的本机授权。共用的工具定义依赖 `cursor-sdk` 包，单独启用其他后端无需 Cursor 账号。

## 安装命令

在解压目录打开 PowerShell。安装脚本不会改系统 Python 的包。第一次安装需要联网下载依赖。不要把运行过的完整目录分享给他人。

| 命令 | 作用 |
| --- | --- |
| `.\setup.bat` | 安装依赖、准备空库、打开本机向导 |
| `.\setup.bat prepare --backend codex` | 新建时指定后端，跳过窗口。已有配置请用不带选项的 `prepare` |
| `.\setup.bat wizard` | 打开向导，留空的已有密钥不会被清除。更换应用建议新装一份 |
| `.\setup.bat check` | 仅检查本机，正常退出码 0，缺项返回 1。不会请求飞书或调用模型 |
| `.\run.bat` | 打开窗口，自动启动监听 |

已有虚拟环境时也可以运行 `.\.venv\Scripts\python.exe tools\setup_bridge.py check`。准备时探测到安装的程序不能证明登录有效。`ready` 是本机结果，`needs` 是待检查字段，`detected` 是探测到的候选后端。若 `py` 找不到，检查 Python 启动器和 `py -3.14 --version`。依赖失败时在安装目录运行 `.\.venv\Scripts\python.exe -m pip check`，确认网络和软件源可用后重试向导。

## 参数速查

文件使用 UTF-8 JSON。Windows 路径可写成 `D:/Projects/Demo`，相对路径基于安装目录。配置文件名不含 `.example`。首次安装后只调整要改的键。手改前先退出桥，保存后重新启动。示例值均为虚构或空白。

### [config.json 模板](../config.example.json)

| 键 | 怎样填写 |
| --- | --- |
| `workspace` | 已存在的默认目录。初始为 `examples/personal`。自己的项目放在桥目录外，勿使用包含机器人目录的父目录 |
| `extra_workspaces` | 别名到现有路径的 JSON 对象。仅这些目录和默认目录可供远程换绑。[示例](Usage.md) |
| `owner_open_ids` | 固定管理员 ID 数组，至少一人，使用当前应用下以 `ou_` 开头的 Open ID |
| `allowed_chat_ids` | 允许的群 ID 数组，以 `oc_` 开头。`[]` 禁用群聊。无需填单聊 ID |
| `bot_name` | 卡片标题，1 至 40 字。群里 @ 仍使用飞书后台名称 |
| `default_backend`、`enabled_backends` | 默认后端和启用列表。默认值须在列表中。只用 `codex`、`cursor`、`antigravity` |
| `codex_bin`、`antigravity_bin` | 可执行文件路径。留空自动找。使用非标准路径时应指定可信的本地程序 |
| `codex_model`、`antigravity_model` | 可留空，或用对应 CLI 支持的模型 ID |
| `codex_effort`、`antigravity_effort` | 留空跟随后端。可在“设置”页选思考强度，仅使用该模型支持的档位 |
| `model_id`、`model_params` | Cursor 的模型 ID 和附加参数对象。仅启用 Cursor 时需要 ID，附加参数可保留 `{}` |
| `codex_fast`、`cursor_fast` | 初始保持模板值。不同账号支持的加速档位和额度消耗不同，修改后开新对话验证 |
| `antigravity_proxy`、`antigravity_no_proxy` | 可选，给该子进程使用的代理 URL 和额外直连主机列表。无代理留空。不要在 URL 中放口令 |
| `workspace_mcp` | 默认 `false`。只为受信工作区显式启用，见[开发说明](Development.md) |
| `bridge_timeout_sec` | Cursor 桥通信超时秒数，初始值 90。与一次任务的总耗时不同 |
| `new_chat_command` | 保留 `/newchat`，桥内快捷指令按此写法识别 |
| `local_api_host`、`local_api_port` | 可选本机协作，只允许 `127.0.0.1`。默认端口 8765，未配置密钥时不开启 |

### [secrets.json 模板](../secrets.example.json)

| 键 | 来源 |
| --- | --- |
| `app_id`、`app_secret` | 飞书自建应用的“凭证与基础信息”。只在本机填 |
| `cursor_api_key` | 只给 Cursor。读取顺序为环境变量 `CURSOR_API_KEY`、本机文件 `.cursor_api_key`、此字段 |
| `local_api_token` | 默认空。启用本机协作时用密码管理器生成至少 32 字符的随机密钥 |
| `local_api_edit_token` | 默认空。确实需要可修改任务时再设置独立随机密钥，至少 32 字符且与前一项不同 |

本机协作仅适用于同一台可信电脑。配置第一把密钥并启动监听后，可以在另一个本机终端运行下面的只读示例。它会调用所选模型，可能消耗额度。脚本在本机取用密钥。默认不传编辑权限，切勿把这个端口转发出去。

```powershell
.\.venv\Scripts\python.exe tools\agent_collab.py --target codex --label "示例核对" --workspace default --task "从 notes.md 提取待办数量"
```

如需开放单轮编辑，先检查[安全说明](../SECURITY.md)，再配置第二把密钥。该轮明确传 `--mode editable` 和 `--workspace`。对话续接不会自动保留写权限。其他参数见 `tools\agent_collab.py --help`。
