# 安装、配置与验收

[首页](../../README.md) · [选择后端](#先选一个后端) · [配置飞书](#配置飞书) · [开机自动启动](#开机自动启动) · [参数速查](#参数速查) · [日常使用](#日常使用) · [排错表](#先看哪里排错) · [二次开发](#二次开发)

## 交给安装 Agent

先读[安全说明](../../SECURITY.md)及[桥目录](CATALOG.md)。以下流程适用于用户希望在自己的 Windows 电脑上安装或配置机器人。如果只在了解项目或处理工作区任务，无需安装。

1. 检查本机是否已有安装和用户批准的工作区。用 `py -3.14 --version`、`py -3.14 -m pip --version`、`py -3.14 -c "import tkinter, venv"` 检查环境，用 `Get-Command codex,agy -ErrorAction SilentlyContinue` 探测命令。缺少 Python 时从 [Windows 安装页](https://www.python.org/downloads/windows/)准备 3.14。不要读取账号缓存、口令或历史消息。
2. 有现成安装先检查版本和 `.\setup.bat check`，升级按 [Remote.md](Remote.md) 操作，保留本机数据。新安装选择独立的可写目录，避开业务仓库和自动同步目录。在选好的父目录运行以下命令，或从[稳定版](https://github.com/WuZiXang/FeishuAgentBridge/releases/latest)下载 ZIP，对照 SHA-256 后完整解压。

```powershell
git clone --branch v1.1.0 --depth 1 --single-branch https://github.com/WuZiXang/FeishuAgentBridge.git
Set-Location -LiteralPath .\FeishuAgentBridge
```

3. 按用户选择或已有登录确定一个[可用后端](#先选一个后端)。账号、费用或权限范围不明确时再询问。没有约定工作区时，请用户在向导里选择独立目录。只在首次创建时指定已经确定的非敏感参数，如 `--backend codex`、`--name "我的助手"`、`--workspace "已授权目录"`、`--model "可用模型ID"`。已有配置仅运行不带这些选项的命令。

```powershell
.\setup.bat prepare
```

4. 检查返回 JSON 中的 `ready`、`needs`、`detected`。即使退出码是 0 也可能有待填字段。按[参数速查](#参数速查)只补缺少的必要设置。群聊、工作区 MCP、SVN 提交和本机协作默认关闭。不要擅自开放权限或端口，不要改 Git 远端或上传工作区。
5. 按[飞书步骤](#配置飞书)引导用户创建应用、查 ID。运行 `.\setup.bat wizard`，请用户在本机窗口填写凭据和管理员 ID。不要在聊天、命令行、日志中传递凭据，不要截屏或观察输入。已有完整配置可跳过向导。
6. 运行 `.\setup.bat check`。退出码为 0 且 `ready=true` 才启动 `.\run.bat`。避免重复启动。保持长连接，指导用户在飞书后台配置事件、发布应用，完成[单聊验收](#5-验收)。真实消息、模型费用和组织发布按用户授予的范围处理。
7. **安装收尾时主动询问用户是否加入启动项**。按[开机自动启动](#开机自动启动)处理，等用户明确答复，不要代替用户同意。交接时说明安装位置、工作区、后端、开放范围、启动和退出方式、自启选择。分别报告本机检查、飞书接通和模型回复，未亲自验证的项目写明待联调。排查时仅给出脱敏后的错误摘要。

## 开机自动启动

请向使用者提问

> 是否将 `app.py` 加入当前 Windows 用户的启动项，让飞书机器人在开机登录后自动启动并开始监听？

未答复、拒绝或尚未授权时，保持现有设置。之后仍可用 `run.bat` 启动。

明确同意后，由安装 Agent 或使用者按以下步骤操作。

1. 按 Win+R 输入 `shell:startup`，打开当前用户的启动文件夹。检查是否已有指向本次安装的快捷方式，避免重复添加或覆盖其他安装。
2. 在该文件夹新建 **Feishu Agent Bridge** 快捷方式。目标为 `"<安装目录>\.venv\Scripts\pythonw.exe" "<安装目录>\app.py"`，用实际绝对路径替换两处占位符，并把“起始位置”设为安装目录。只创建快捷方式，保留原文件位置。
3. 核对快捷方式属性。下次登录后，在托盘或窗口检查是否已经监听。无需为验证强制重启电脑。若要取消，只移除本次创建的快捷方式。移动安装目录前先更新或移除该快捷方式。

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

## 配置飞书

本页对应中国大陆飞书的企业自建应用。先用自己的账号完成单聊，确认没问题再开放团队。部署电脑需要能访问飞书和所选模型服务，长连接由电脑主动建立，无需公网 IP、入站端口或群 Webhook。

| 步骤 | 在哪里操作 | 完成标志 |
| --- | --- | --- |
| 1. 创建应用 | 飞书开发者后台 | 已添加机器人，拿到应用凭据 |
| 2. 找到管理员 | API 调试台 | 拿到这个应用下自己的 Open ID |
| 3. 配置并启动 | 运行机器 | 日志出现“飞书长连接已接通” |
| 4. 订阅并发布 | 飞书开发者后台 | 生效版本已订阅接收消息 |
| 5. 验收 | 飞书客户端 | 本地指令和 AI 问答都成功 |

## 1. 创建应用并开通单聊

1. 在 [开发者后台](https://open.feishu.cn/app) 选择“创建企业自建应用”，设置应用名称、说明和图标。初次使用建议新建独立的测试应用。
2. 打开“添加应用能力”，添加“机器人”。以后在飞书里搜应用显示名称来找到它。
3. 进入“权限管理”，申请下方两项**应用身份**权限。可用“批量导入/导出权限”粘贴 JSON，再逐项确认新增权限。后台没有批量入口时直接搜索权限标识。
4. 进入“凭证与基础信息”，找到 App ID 和 App Secret。**只在安装电脑上输入密钥**，不要通过聊天、截图、命令行参数或工单传给协助部署的 Agent。

```json
{
  "scopes": {
    "tenant": [
      "im:message.p2p_msg:readonly",
      "im:message:send_as_bot"
    ],
    "user": []
  }
}
```

这两项分别用于接收与机器人的单聊消息、以应用身份发送消息和更新自己的卡片。只开这两项时，群列表、表情、历史补拉等功能可能出现权限不足提示。先按下文验证单聊，按需增加权限。参见 [飞书机器人示例](https://open.feishu.cn/document/uAjLw4CM/ukzMukzMukzM/feishu-cards/quick-start)、[更新卡片](https://open.feishu.cn/document/server-docs/im-v1/message-card/patch)。

## 2. 获取管理员 Open ID

在 [API 调试台](https://open.feishu.cn/api-explorer) 中先切到**刚创建的应用**。搜索“发送消息”，在查询参数中选择 `open_id`，点旁边的“复制 Open ID”或获取 ID 的入口。在人员选择框中选自己，复制成员 ID。部分界面显示的是 `receive_id_type`，也可以选择带 `user_id_type` 的用户接口，选 `open_id` 后使用相同的取 ID 入口。这里只查 ID，不需要实际发送请求。

确认它以 `ou_` 开头，对应自己本人，填入 `owner_open_ids`。同一个人在不同应用中的 ID 不同。切换应用时需重新获取，旧的用户与会话数据也应分开存放。参见 [飞书官方图解](https://open.feishu.cn/document/faq/trouble-shooting/how-to-obtain-openid)。

## 3. 先在本机连上飞书

按 [安装说明](../../README.md) 准备 Windows、Python 3.14 和一个后端。双击 `setup.bat` 准备本机配置，对照下表填写并点“保存并检查”。首次体验保留初始的空群列表 `allowed_chat_ids`。

| 向导字段 | 初次配置 |
| --- | --- |
| 默认后端 | 选这台电脑已经准备好的一个后端。 |
| 回复卡片标题 | 可以保留默认。飞书中 @ 使用的名称由应用后台决定。 |
| 工作区 | 选择已有的独立目录，不能与安装目录相互包含。 |
| 管理员 open_id | 在本机粘贴第 2 步查到的自己的 ID。 |
| 飞书 App ID、飞书 App Secret | 对照第 1 步填写同一应用的凭据。密钥由本人在本机输入。 |
| Cursor 模型、Cursor API Key | 选 Cursor 时填写账号可用模型和凭据，已通过环境变量配置密钥可留空。选择另两个后端时使用本机命令行登录。 |

填写完成后可在安装目录运行 `.\setup.bat check` 检查配置字段和依赖。这一步不会核对远端应用权限。双击 `run.bat`，若已停止则在窗口点“启动监听”。打开“日志”确认出现 **飞书长连接已接通**。保留程序运行，回到开放平台。此时没有机器人回复属于正常现象，事件还未配置。

## 4. 订阅消息，发布应用

1. 打开“事件与回调”中的“事件配置”，编辑订阅方式，选“使用长连接接收事件”并保存。后台会检查连接，未接通时先回到第 3 步。参见 [长连接配置图解](https://open.feishu.cn/document/ukTMukTMukTM/uYDNxYjL2QTM24iN0EjN/event-subscription-configure-)。
2. 在同一页面“添加事件”，选择 **接收消息** `im.message.receive_v1`。勾选已申请的单聊权限，保存。要使用群聊时另外申请下表的群 @ 权限。
3. 如果二次开发要接收卡片按钮或表单的交互，在“回调配置”中另选长连接，再添加“卡片回传交互” `card.action.trigger`。单纯显示进度或结果卡片可跳过此项。[回调说明](https://open.feishu.cn/document/event-subscription-guide/callback-subscription/receive-and-handle-callbacks)
4. 打开“版本管理与发布”，创建版本，填写版本号和说明，确认可用范围包含自己。提交发布，按所在组织的要求等待审批并确认版本已生效。以后修改权限、事件或可用范围时，也要检查是否需要重新发版。[消息与应用可用范围常见问题](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/guide/faq)

## 5. 验收

在飞书客户端搜索机器人，在单聊逐条发送下面三句话，等上一条收到回复再继续。

| 发送内容 | 应观察到的结果 |
| --- | --- |
| `/状态` | 当前后端、模型、工作区和排队数。此步只检查桥与飞书的收发。 |
| 只用数字回答，12 乘 7 是多少？ | 84。此步验证模型回复。 |
| 上一个答案再加 3，只回复数字。 | 87。此步验证续聊。 |

**验收通过后**，按 [日常使用](#日常使用) 切到自己的工作区。部署 Agent 可以做本地检查并列出仍需真人操作的几步。没有看到真实应答时应记录为“待联调”。

## 按功能增配

在“权限管理”中逐项搜索标识。若平台调整了权限名称，以当前后台对应接口显示的权限为准。消息权限见 [飞书消息概述](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1) 和 [权限列表](https://open.feishu.cn/document/develop-robots/add-bot-to-external-group?lang=zh-CN)。应用对外共享与本项目开源是两回事，组织内部使用时保持对外共享关闭。

| 需要的功能 | 应用权限 | 还需做的事 |
| --- | --- | --- |
| 群聊 @ | `im:message.group_at_msg:readonly` | 沿用接收消息事件。把机器人加入测试群，配置本地群和人员准入。 |
| 查看群列表、群名或成员 | `im:chat:readonly`，按需加 `im:chat.members:read` | 在窗口“群”页核对群名和群 ID。 |
| 进群和退群通知 | `im:chat.members:bot_access` | 添加 `im.chat.member.bot.added_v1` 和 `im.chat.member.bot.deleted_v1` 事件。 |
| 从窗口主动退群 | `im:chat.members:write_only` | 权限也涉及增删成员，初次体验可跳过。 |
| 上传、下载聊天附件 | `im:resource` | 回传文件还受本地用户权限限制。 |
| 消息表情 | `im:message.reactions:write_only` | 还想接收点赞事件，可加 `im:message.reactions:read`，订阅 `im.message.reaction.created_v1`，读取原消息还需相应消息读取权限。 |
| 引用内容、会话补拉 | `im:message:readonly` | 只需接收新消息可先跳过。[历史消息接口](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/list) |
| 群历史、未 @ 的群消息 | 另需 `im:message.group_msg` | **敏感权限**，能扩大可读消息范围。取得群成员及组织同意后再申请。只做 @ 问答可跳过。 |

### 只读云文档

在后台按需搜索新版文档 `docx:document:readonly`、知识库 `wiki:wiki:readonly`、电子表格 `sheets:spreadsheet:readonly`、多维表格 `bitable:app:readonly`。知识库里的表格要同时具备解析节点和读取目标表格的能力。

应用权限控制可以调用哪些接口，目标资源还需要授权。在文档或表格的菜单中找到“添加文档应用”等授权入口，选择同一应用并授予阅读权限。知识库还要核对节点的可见范围。先在不含敏感内容的测试文件上操作。内置读取工具使用应用身份，收到链接不会自动获得发送者的个人阅读权限。

## 先看哪里排错

| 现象 | 处理 |
| --- | --- |
| 后台说尚未建立长连接 | 检查本机日志是否已接通，后台与本机是否为同一应用，网络能否访问飞书。密钥重置后需在本机更新并重启。 |
| 搜不到应用或没有输入框 | 检查机器人能力、发布状态和可用范围。 |
| `/状态` 没回复 | 确认 `im.message.receive_v1` 已生效、Open ID 属于当前应用、窗口正在监听。只保留一个使用此应用的桥实例，再发一条新消息。 |
| 指令正常，AI 报错 | 检查所选后端是否启用、登录和模型可用性、工作区是否存在。 |
| 单聊正常，群里无回复 | 使用飞书真正的 @ 选择机器人，核对群 ID、群 @ 权限、发送者授权。 |
| 读不到文件或引用 | 先分清是聊天附件、云文档还是历史消息，再查上表对应权限和目标资源授权。 |
| 交互卡片无法提交 | 核对回调配置和版本，确认当前轮仍在等待且使用正确的会话和账号。 |

需要别人排查时，只提供出错环节、时间、错误码和脱敏后的摘要。不要转发完整日志或带有凭据、人员 ID、文档链接的截图。

## 参数速查

文件使用 UTF-8 JSON。Windows 路径可写成 `D:/Projects/Demo`，相对路径基于安装目录。配置文件名不含 `.example`。首次安装后只调整要改的键。手改前先退出桥，保存后重新启动。示例值均为虚构或空白。

### [config.json 模板](../../config.example.json)

| 键 | 怎样填写 |
| --- | --- |
| `workspace` | 必填。选择已经存在的独立目录，不能位于桥目录内，也不能包含桥目录 |
| `extra_workspaces` | 别名到现有路径的 JSON 对象。仅这些目录和默认目录可供远程换绑。[示例](#切换工作区) |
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
| `allow_svn_commit` | 默认 `false`。打开后还需有工作区编辑和上传 SVN 的权限，提交前须获本次明确授权。命令检查仅用于防误操作，仓库权限仍由服务端管理 |
| `workspace_mcp` | 默认 `false`。只为受信工作区显式启用，见[开发说明](#二次开发) |
| `bridge_timeout_sec` | Cursor 桥通信超时秒数，初始值 90。与一次任务的总耗时不同 |
| `new_chat_command` | 保留 `/newchat`，桥内快捷指令按此写法识别 |
| `local_api_host`、`local_api_port` | 可选本机协作，只允许 `127.0.0.1`。默认端口 8765，未配置密钥时不开启 |

### [secrets.json 模板](../../secrets.example.json)

| 键 | 来源 |
| --- | --- |
| `app_id`、`app_secret` | 飞书自建应用的“凭证与基础信息”。只在本机填 |
| `cursor_api_key` | 只给 Cursor。读取顺序为环境变量 `CURSOR_API_KEY`、本机文件 `.cursor_api_key`、此字段 |
| `local_api_token` | 默认空。启用本机协作时用密码管理器生成至少 32 字符的随机密钥 |
| `local_api_edit_token` | 默认空。确实需要可修改任务时再设置独立随机密钥，至少 32 字符且与前一项不同 |

本机协作仅适用于同一台可信电脑。配置第一把密钥并启动监听后，可以在另一个本机终端运行下面的只读示例。它会调用所选模型，可能消耗额度。脚本在本机取用密钥。默认不传编辑权限，切勿把这个端口转发出去。

```powershell
.\.venv\Scripts\python.exe tools\agent_collab.py --target codex --label "示例核对" --workspace default --task "计算 12 乘 7，只返回数字"
```

如需开放单轮编辑，先检查[安全说明](../../SECURITY.md)，再配置第二把密钥。该轮明确传 `--mode editable` 和 `--workspace`。对话续接不会自动保留写权限。其他参数见 `tools\agent_collab.py --help`。

## 日常使用

在单聊发送 `/工作区` 核对当前目录。可请机器人读取一份已获授权的测试文件并总结要点，再追问细节。需要独立上下文时发送“开个话题”。`/newchat` 会归档这条对话，新任务开始前可再次核对工作区。

机器人处理任务时会尝试显示进度卡片，回复可能直接更新在卡片上，也可能另外发一条消息。内置提问和计划通常以文字清单发送。先核对具体操作，再由发起人在同一会话回复“确认”或“接受”，也可以直接写出修改意见。群里回复仍需 @ 机器人。

### 常用指令

| 指令 | 作用 |
| --- | --- |
| `/帮助`、`/状态` | 查看说明，或核对后端、模型、目录、进度和队列。群里也会显示路径，避免在不合适的场合使用。 |
| `/stop` | 中止本轮，保留对话。排队的后续留言仍会处理。 |
| `/stopall` | 中止本轮，同时取消当前对话还没开始的留言。其他对话不受影响。 |
| `/newchat` | 结束当前上下文，下一条留言从新对话开始。群内共用上下文的其他人也会受影响。 |
| `/工作区`、`/工作区 示例开发` | 查看当前目录，或将这条对话切到已经配置的目录。 |
| `/模型`、`/模型列表` | 查看当前选择或向后端查询可用模型。具体结果取决于账号和后端。 |
| `/模型 模型名`、`/模型 默认` | 用可用的实际模型名替换“模型名”。第二条清除当前对话的覆盖设置。 |
| `/用量`、`/重载` | 在当前轮结束后查询后端用量信息或请求重新加载规则。不同后端支持程度不同。修改本机 JSON 后仍需重启。 |

同一对话尚未空闲时，新任务会排队。自己的任务可以自己停止，停止他人的任务需要额外权限。中止执行不会撤销已经执行的命令、文件改动或发出的消息。

## 切换工作区

退出程序，在本机 `config.json` 的 `extra_workspaces` 中加入已有的项目目录和别名。保留其他配置。以下是示意，请替换成获准使用的实际路径。

```json
{
  "extra_workspaces": {
    "示例开发": "D:/Projects/Demo"
  }
}
```

用 `run.bat` 重新启动。等当前对话的任务和队列结束，发送 `/工作区 示例开发`，再发 `/工作区` 确认切换。发送 `/工作区 默认` 返回原目录。

只能通过远程切换指令选择管理员登记的目录，可以用别名或已登记的本地绝对路径。改绑后下一条消息会在新目录开启上下文。切目录规定了任务从哪里开始，仍要用操作系统权限限制 Agent 实际可访问的文件。

## 让团队使用

初始只允许 `owner_open_ids` 内的管理员单聊。要让同事在群里触发任务，需要分别放行**应用可见范围、具体群和发送者**。

1. **准备专用测试群。** 在开放平台将相应人员纳入可用范围，申请群 @ 和读取群信息权限，发布生效后将机器人加入群。详见 [按功能增配](#按功能增配)。
2. **只启用所选群。** 打开桥窗口“群”页刷新，在对应行找到“群 ID”。退出程序，在 `config.json` 的 `allowed_chat_ids` 数组中填入实际群 ID 字符串，每群一项。ID 以 `oc_` 开头。保留 `[]` 时不启用群。重启后由管理员在目标群用飞书的 @ 菜单选中机器人，发 `/帮助` 测试。
3. **给同事授权。** 按 [获取 Open ID](#2-获取管理员-open-id) 的方法选择目标同事并核实身份。在“用户”页点“新填一个”，填写 `ou_` 开头的 ID，选择角色，检查每一项能力，再点“保存用户”。预置“成员”允许使用、开新对话和回传文本附件。默认没有云文档读取权限。只需要文字问答时，可单独关闭不需要的附件回传和开新对话等能力。
4. **复核边界。** 让同事在已开放群里 @ 机器人发 `/帮助`。未登记者和未开放群不应触发任务。撤销时可在“用户”页单独关闭“使用机器人”并保存，或移除普通用户。固定管理员需修改 `owner_open_ids` 后重启。

**权限按人授予，会在单聊和其他已开放群中生效。** 仅将互相信任的人加入同一部署。群里其他人也可能看见答案和附件，即使他们不能发起任务。工作区内容、群消息和文件可能会被送到所选模型服务。不同信任范围的项目宜分别部署、分开账号和数据目录。

### 群、话题和记忆

- 群聊默认开话题，手工设置过的回复方式会保留。群主对话和群话题内都要单独 @ 机器人，`@所有人` 无效。续聊时回到原话题。群里直接回复和各个话题有不同的上下文。
- 在“群”页选择对应行，点“改为话题”或“改为群里回复”。只临时需要一个话题时，直接 @ 机器人说“开个话题”。
- “群”页可给单个群或单聊绑定已启用的后端和模型。换后端会开启新的上下文。模型覆盖按当前对话、会话所属群或单聊、全局设置的顺序生效。换用未安装的后端前先按 [安装说明](../../README.md) 启用并验证它。
- 群默认目录只影响之后新开的对话。已有对话要在“对话”页单独绑定，或发送工作区指令。
- 记忆适合记录“交接摘要只列未完成事项”一类长期偏好。在“群”页编辑后点“保存到选中的群”。每群或单聊最多 2000 字，新上下文第一轮会附上。清空并保存即可撤掉，以前的聊天记录不会一同删除。记忆中不要存口令、隐私或临时任务进度。

## 文件和云文档

| 任务 | 怎样提问 | 前提 |
| --- | --- | --- |
| 查看本地文件 | “读当前工作区的 board.md，告诉我谁还没接手任务。” | 已选对目录，后端可读。 |
| 分析附件 | 上传不敏感的 CSV，随后引用该消息提问“只看前十行，检查缺失列。” | 已授权附件，引用还可能需要消息读取权限。 |
| 读取在线表格 | 粘贴自己有权分享的链接，补充“只读取‘排期’页 A1 到 C10，概括冲突”。 | 有本地读文档能力，应用已获接口和文件访问权限。 |
| 回传文件 | “把上面的摘要整理成 summary.txt，作为附件发回本次对话。” | 有本地回传能力，应用具备资源权限，后端可写本轮发件箱。 |

本地可单独授予 `.txt` 回传能力。完整回传支持常见图片、视频、Office 文档、Markdown、CSV、ZIP 等。桥对单张图片限制为 10 MiB，单个视频或文档为 30 MiB，飞书也可能单独限流或限制格式。能否最终生成或读取附件也取决于后端的工具和文件访问权限。接收的附件会在 `data/inbox/` 缓存，程序运行期间定期清理超过 7 天的旧文件。需要长期保存的资料请另行归档。

## 退出、备份和排查

需要停止接收新消息时点“停止”。准备备份、迁移或改配置时先等运行中的任务结束，点“退出并断开”，确认程序已退出。缩到托盘会继续监听。

退出后把整个 `data/` 作为一个整体备份，连同本机配置分别保管在受保护的位置。聊天内容、用户权限、附件和日志可能包含隐私。恢复时使用同一版本并核对目录，模型后端自己的登录和上下文可能要在新机器上重新建立。不要把备份放进共享仓库。

出错时用“对话”或“已关闭”查看对应轮次，再到“日志”按时间定位。收发和权限问题见 [飞书排查表](#先看哪里排错)。

## 二次开发

### 工作流与工具

三个后端在新会话第一轮按 [prompts.py](../../bridge/prompts.py) 的顺序查桥和工作区两层规则。桥的 [README.md](../../AIWorkFlow/README.md) 和 [CATALOG.md](../../AIWorkFlow/CATALOG.md) 管理通用流程。项目可以按需编写自己的 `AIWorkFlow/README.md`、`AIWorkFlow/CATALOG.md` 和细则。权限以本轮的实际授权为准。

三个后端共用 [工具注册表](../../bridge/cursor/tools.py) 中的 `_interaction_tools`。增加工具时说明使用条件、校验参数和返回值，按当前发送者校验权限。参考[后端接入](Backends.md)和[协作规则](AgentCollab.md)。涉及本机桌面的 [截图工具](../../tools/capture.py) 仅在用户明确授权并确认屏幕内容可分享时手动使用，不会在安装时运行。

### 接入已有的 MCP 服务

[工作区 MCP 解析](../../bridge/codex/workspace.py) 支持在可信工作区的 `.cursor/mcp.json` 中配置本地标准输入输出服务。默认关闭。配置可以启动本机程序，启用前要核实仓库来源、启动程序和参数。能修改配置或程序的人也可能改变其行为。

确认所有可选工作区都可信后，在安装目录的 `config.json` 设 `"workspace_mcp": true`。下面是配置的结构示例，需换成自己审核过、已实现 MCP 协议的本地程序。

```json
{
  "mcpServers": {
    "calendar_demo": {
      "command": "${workspaceFolder}/tools/calendar-mcp.exe",
      "args": [],
      "env": {}
    }
  }
}
```

这里的 `${workspaceFolder}` 由桥展开。服务名只用字母、数字、连字符和下划线，保留名 `feishu_bridge` 供桥自己的工具使用。带 `url` 或标记 `disabled` 的配置会跳过。仅在普通飞书回合允许编辑且具有 `edit_other_files` 能力时加载，受限轮次不会加载工作区 MCP。不要在共享 JSON 中写凭据。重启后先在隔离的测试工作区核对只读查询和拒绝访问两种场景。

### 一条消息如何经过代码

| 阶段 | 关键文件 | 排查时先看 |
| --- | --- | --- |
| 启动 | [app.py](../../app.py)、[window.py](../../bridge/ui/window.py)、[config.py](../../bridge/config.py) | 配置校验、运行时和窗口初始化 |
| 收消息 | [bot.py](../../bridge/feishu/bot.py)、[intake.py](../../bridge/feishu/intake.py) | 事件注册、群和发送者准入、去重 |
| 分流 | [commands.py](../../bridge/feishu/commands.py)、[topics.py](../../bridge/feishu/topics.py) | 直接指令、主对话与话题路由 |
| 执行 | [turn.py](../../bridge/feishu/turn.py)、[prompts.py](../../bridge/prompts.py) | 每条对话的队列、权限、上下文、工具回调 |
| 调后端 | [router.py](../../bridge/router.py)、[Cursor](../../bridge/cursor/runtime.py)、[Codex](../../bridge/codex/runtime.py)、[Antigravity](../../bridge/antigravity/runtime.py) | 后端启用状态、会话号、调用参数与取消 |
| 返回 | [sender.py](../../bridge/feishu/sender.py)、[outbox.py](../../bridge/feishu/outbox.py) | 进度卡片、文字、文件格式和回传权限 |
| 保存 | [store.py](../../bridge/store.py)、[conversations.py](../../bridge/conversations.py) | 消息投递状态、会话归档与恢复 |

### 新增后端

1. 参考 `CodexRuntime` 实现启动、停止、就绪状态、`send`、`is_running`、`request_cancel` 以及用量、历史、重载和清理接口。保持现有 `send` 参数和结果结构，尤其要能接收本轮权限、工作区、进度和工具回调。
2. 在 `config.py` 注册后端标识、显示名和唯一会话前缀。已有会话由 `backend_of_agent` 识别所属后端。为旧记录保留兼容逻辑。
3. 在 `router.py` 和 `ui/window.py` 接入实例，核对 `ui/pages.py`、群绑定、命令、工具枚举、安装向导和示例配置。全局默认与单群选择应分别生效。未启用的后端不能启动或接管任务。
4. 在测试中用假的后端代替真实命令行，至少覆盖首次会话、续聊、切换后端、工具拒绝、用户中止、无响应、启动失败和归档后再开。再用隔离应用完成 [飞书验收](#5-验收)。

### 离线验证

在专用测试副本安装运行依赖和 pytest 后，用项目虚拟环境运行测试。

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe -m pytest -q
```

### 工程维护临时文件

维护机器人时，把中间文件放在安装目录的 `temp/`。配置、账号、会话、附件和日志只保存在本机，不要提交到代码仓库。
