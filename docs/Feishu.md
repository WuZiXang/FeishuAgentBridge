# 配好飞书，收到第一条回复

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

按 [安装说明](../README.md) 准备 Windows、Python 3.14 和一个后端。双击 `setup.bat` 准备本机配置，对照下表填写并点“保存并检查”。首次体验保留初始的空群列表 `allowed_chat_ids`。

| 向导字段 | 初次配置 |
| --- | --- |
| 默认后端 | 选这台电脑已经准备好的一个后端。 |
| 回复卡片标题 | 可以保留默认。飞书中 @ 使用的名称由应用后台决定。 |
| 工作区 | 保留 [examples/personal](../examples/personal) 或在“浏览”中选择这个子目录。 |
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
| 请读 notes.md，按负责人列出未完成事项。 | 林夏 2 项，周舟 1 项。此步验证后端和工作区访问。 |
| 这三项中，哪两件事有先后关系？ | 先确定书目，再打印提纲。此步验证续聊。 |

**验收通过后**，按 [日常使用](Usage.md) 切到自己的工作区。部署 Agent 可以做本地检查并列出仍需真人操作的几步。没有看到真实应答时应记录为“待联调”。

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
| 指令正常，AI 报错 | 检查所选后端是否启用、登录和模型可用性、示例目录是否存在。 |
| 单聊正常，群里无回复 | 使用飞书真正的 @ 选择机器人，核对群 ID、群 @ 权限、发送者授权。 |
| 读不到文件或引用 | 先分清是聊天附件、云文档还是历史消息，再查上表对应权限和目标资源授权。 |
| 交互卡片无法提交 | 核对回调配置和版本，确认当前轮仍在等待且使用正确的会话和账号。 |

需要别人排查时，只提供出错环节、时间、错误码和脱敏后的摘要。不要转发完整日志或带有凭据、人员 ID、文档链接的截图。
