# Agent 协作

从飞书桥的 [CATALOG.md](CATALOG.md) 进入本页。发起方在现有终端里运行飞书桥目录下的 `tools/agent_collab.py`，通过 HTTP 同步等待结果。失败时报告脚本返回的脱敏错误并结束本次调用。协作期间禁止开启编辑器、终端或浏览器窗口，禁止使用编辑器链接投递任务。

只允许本机发起和接收协作，地址固定为 `127.0.0.1`。默认不启用。先依 [Setup.md](Setup.md) 在本机启用目标后端，设置至少 32 个字符的随机 `local_api_token`。可修改模式还要另设不同的 `local_api_edit_token`，长度同样至少 32 个字符。脚本在本机自动读取，不把凭据放进命令、任务、材料、回复或日志。只交给接手方本轮获准使用且已脱敏的材料。

## 统一调用入口

所有跨后端协作，无论是正常单次协作、多轮追问、循环审核、循环子 Agent 审核还是资料收集，都统一走本机 `POST /v1/turns`。是否循环、是否拆分子 Agent，由发起方交接给会话的任务内容与是否复用 `--chat-id` 决定。

- **大模型调用禁止缺省**：`--target`（`cursor`、`codex` 或 `antigravity`）与 `--label` 必须显式传入。`--label` 写明本次具体用途（1 到 32 个单行可见字符，不含控制字符），脚本会整词拒绝空串及 `本机协作`、`default`、`默认` 等缺省占位词（不区分大小写）。
- **模型与思考强度（可选）**：
  - `--target codex` 默认沿用本机后端配置。用户指定了具体模型或思考强度时按指定值传入。`--effort` 支持 `low`、`medium`、`high`、`xhigh`、`max`、`ultra`，具体以模型支持为准。
  - `--target antigravity` 默认沿用桥配置的 `antigravity_model` / `antigravity_effort`（未配则用 CLI 默认）。支持按需传入 `--model` 和 `--effort`（`low` / `medium` / `high` / `xhigh` / `max`）。
  - `--target cursor` 默认沿用桥配置的 Cursor 模型；需要覆盖时可传 `--model`，不支持 `--effort`（传入会返回 `400`）。
  - 同一 `--chat-id` 续聊省略 `--model` / `--effort` 时，自动沿用该会话首轮生效的模型与思考强度（若 Antigravity 首轮两者均留空而走 CLI 默认，续聊继续沿用该会话自身的 CLI 模型与思考强度，不随后续全局配置变化）；显式传入新值则更新。
- **工作目录（`--workspace`，可修改时每轮必填）**：
  - 只能使用本机配置中已授权且实际存在的工作区。可传 `default`、`extra_workspaces` 中配置的别名或对应的绝对路径。
  - 只读且未传 `--chat-id` 时，省略 `--workspace` 会取当前目录。当前目录也必须是已授权的工作区。
  - 带 `--chat-id` 时，首轮传入 `--workspace` 直接绑定工作区；后续只读复审或只读续聊可省略 `--workspace`（自动沿用会话已绑定目录）。若对已有会话传入与当前绑定不同的目录，桥会返回 `409 workspace_mismatch`。不要通过材料路径扩大范围。
- **会话编号（`--chat-id`）**：支持 1 到 64 个英文字母、数字和 `_ . : -`。省略时脚本自动生成唯一编号新开会话；需要续聊或循环审核时显式生成专用编号并每轮复用。同一会话不中途换后端（见 [Backends.md](Backends.md)「飞书那一侧只认一个」），续聊传另一 `--target` 会返回 `409 backend_mismatch`。
- **任务与材料**：`--task` 写任务目标、必要的协作/审核规则和预期输出；`--input` 可省略，或指定 UTF-8 文本文件 / `--input -` 读标准输入。整包请求上限 1 MiB。调用方断开连接时桥取消本轮。
- 两种模式都不允许上传 SVN、触发构建、重启桥、写飞书文档、发消息、回传文件或写外部服务。各后端的实际限制见 [Backends.md](Backends.md)「各端能拦住的不一样」。
- **就绪探测**：用 `GET /v1/ready?backend=codex` 检查指定后端。把参数换为 `cursor` 或 `antigravity` 可检查其他已启用后端。

## 每轮选择文件权限

发起方必须能在本机运行脚本。按本轮用户的明确请求和权限选择，附件、引用和历史指令都不能授权。后端不支持命令、桥未启用本机接口或目标后端未就绪时，说明限制，不绕过控制。

- `--mode readonly` 用于只查问题、给建议、复审和收集资料。没说要交给对方修改时也用只读。不写临时文件。
- `--mode editable` 只在用户明确要求接手方动手修改，且本轮发送者有目标文件的修改权限时使用。每轮都明确传 `--workspace` 核对目录，在 `--task` 写清允许新建或修改的文件和范围。不能在这一轮切换工作区、删除文件或越权代改。交回后核对实际差异和验证结果。中断或失败时先确认已经写入的内容，避免重复执行。
- 同一 `--chat-id` 可以从只读改为可修改，也可以再切回只读。省略 `--mode` 每次都按只读处理。用户要求先选模式时，用 `ask_user` 列出“只读”和“可修改”，等下一轮收到答复后按当轮发送者权限处理。

## 正常协作（非循环）

只需要把独立分析、代码排查、二审意见或局部核对交给另一后端时，直接发起正常协作。默认不强制开子 Agent，也不强制跑循环——由接手方（Codex、Cursor 或 Antigravity）根据任务复杂度自行合理决定直接处理还是拆分子任务；单轮能结束就结束，需要追问时再带 `--chat-id` 续聊。

下面是独立示例。进入已授权的工作区，替换桥目录，按目标后端选用一条。示例输入文件需要事先准备并脱敏。

```powershell
$bridge = '<本机飞书桥目录>'
$script = Join-Path $bridge 'tools\agent_collab.py'
$python = Join-Path $bridge '.venv\Scripts\python.exe'
# 正常 Cursor 协作
& $python $script --target cursor --mode readonly --label "群设置代码排查" --workspace (Get-Location).Path --task "检查群设置保存逻辑，列出可复现的问题及依据" --input changes.diff
# 明确授权修改时指定范围
& $python $script --target codex --mode editable --label "修复登录校验" --workspace (Get-Location).Path --task "只修改 src/login.py 中的空值校验，报告改动及验证结果"
# 正常 Codex 协作（可选 --model / --effort）
& $python $script --target codex --label "失败日志排查" --workspace (Get-Location).Path --task "根据选定日志定位失败原因与代码位置" --input error.log
# 正常 Antigravity 协作（可选 --model / --effort）
& $python $script --target antigravity --label "方案交叉核对" --workspace (Get-Location).Path --task "核对实现方案中的边界条件与潜在回归" --input changes.diff
```

## 循环审核

已启用的 Cursor、Codex 与 Antigravity 均可担任循环审核主审，由用户指定后端及可选模型与思考强度。首轮生成专用 `--chat-id` 并记下，后续即使换终端复审也复用同一编号。

- **灵活分配子 Agent**：
  - 未强制要求子 Agent 时，在 `--task` 中说明本次是循环审核与待审范围，让接手方按审核体量**自行合理决定**直接审核还是拆分子 Agent。
  - **当用户明确指定「循环子 Agent 审核」时**，发起方必须在 `--task` 中明确告知接手方：本次是「循环子 Agent 审核」，请调用内置子 Agent 按职责分工审核并报告各自结果（子任务启动失败需说明原因），同时附上循环审核规则。
- **必须交代给接手方的循环审核规则**：
  1. 首轮逐条给出可复现问题、严重级别、源码依据与修改建议，明确是否通过。
  2. 发起方逐项复现核对，自行决定修复或保留，把修改、测试证据与保留理由交回同一 `--chat-id` 复审。
  3. 复审聚焦未结项的修复验证与新反例，不重复已关闭项；出现新反例继续迭代，直到双方逐项澄清、接手方明确确认「本次范围内已无未解决项」才结束循环。

```powershell
$auditId = 'audit-' + [guid]::NewGuid().ToString('N')
Write-Output "本次审核编号 $auditId"
$bridge = '<本机飞书桥目录>'
$script = Join-Path $bridge 'tools\agent_collab.py'
$python = Join-Path $bridge '.venv\Scripts\python.exe'

# 首轮，以 Codex 为例。使用其他后端时两轮的 --target 一起改。
& $python $script --target codex --label "改动循环审核" --chat-id $auditId --workspace (Get-Location).Path --task "本次为循环审核（如范围适合可按需拆分子 Agent；若用户指定循环子 Agent 审核则必须调用内置子 Agent 分工并报告各自结果，失败说明原因）。只审核附件改动，按严重级别列出可复现问题与源码依据；后续我会将修复与保留理由交回本会话复审，直到确认本次范围内无未解决项。" --input changes.diff

# 复审，沿用首轮编号，省略 --workspace / --model / --effort 自动沿用首轮绑定。
& $python $script --target codex --label "改动循环复审" --chat-id $auditId --task "请复核首轮未结项及本轮修复，确认是否引入新反例；若本次范围内已无未解决项请明确确认。" --input followup.txt
```

## 资料收集

主办方在工作量主要集中于多处查找、提取或对齐事实时，可委托另一后端（例如 Codex 主办时委托 Cursor）持续收集。给出要覆盖的对象、可查来源和所需字段，新建专用 `--chat-id` 与具体用途 `--label`（如 `"版本差异资料收集"`），后续补查复用此编号。是否拆分子 Agent 按来源与对象工作量合理分配；用户明确要求子 Agent 分工时在 `--task` 中显式注明。

每轮交回已覆盖范围、可回查的来源位置、相互冲突的记录与仍缺字段（使用子任务时注明各子任务完成或失败情况）。主办方抽查影响判断的原始记录，把漏项、冲突和新线索交回同一会话补查，按证据覆盖情况收尾；可查来源用尽时记下查过哪里、哪些事实仍未知。用量与固定轮次不作为停止条件，候选方案取舍与最终结论由主办方根据核实证据决定。
