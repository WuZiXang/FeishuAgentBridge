# 给自己的项目增加能力

如果只想调整机器人回答问题的步骤，从第一节的工作流开始。需要稳定计算结果时再添加工具。修改前在独立副本中使用虚构资料，测试无需连接生产应用。

## 1. 用工作区定义业务规则

桥向新对话提供工作区路径，并在 [提示构造](../bridge/prompts.py) 中提示模型检查可选的 `AIWorkFlow` 目录。没有这个目录也可以正常提问。

先把 [阅读角示例](../examples/team) 作为工作区。执行 `/工作区` 确认已切换，发送“按工作流生成值班交接”。三个文件各有一个作用。

| 文件 | 要改的内容 |
| --- | --- |
| [README.md](../examples/team/AIWorkFlow/README.md) | 说明当前项目的资料范围与工作方式。 |
| [CATALOG.md](../examples/team/AIWorkFlow/CATALOG.md) | 写清哪类问题要读哪份说明。 |
| [Handoff.md](../examples/team/AIWorkFlow/Handoff.md) | 指定输入、处理顺序、缺项处理和输出格式。 |

试着新增一个“统计进度”的任务。在自己项目的 `AIWorkFlow/CATALOG.md` 加一行，保留其他分流条件。

```md
- 询问完成率或任务总量时，读同目录的 Progress.md。
```

在同目录创建 `Progress.md`。

```md
读取 ../board.md 的任务表，只计有编号的数据行。
已完成数只计状态完全等于“已完成”的行，完成率按完成数除以总数计算。
若表格为空，回复“没有任务”。状态不明时列出编号并说明需要核实。
最后按“完成数 / 总数（完成率）”回复，并标注来源。
```

发送 `/newchat` 后再核实或重新选择工作区，问“阅读角目前的完成率是多少？”示例任务板有四条记录，应回答 **1 / 4（25%）**。这类文字规则能引导模型，但不能授予权限或可靠地强制程序行为。重要计算可改用下一节的确定性工具。

## 2. 增加一个无副作用的工具

三个后端共用 [工具注册表](../bridge/cursor/tools.py) 中的 `_interaction_tools`。以下示例只处理请求中给出的非负整数，不访问文件和网络。在该函数内部、`tools = {` 之前加入这个局部函数，缩进与相邻工具函数相同。

```python
    def task_progress(args, _context):
        done, total = args.get("done"), args.get("total")
        if type(done) is not int or type(total) is not int or not 0 <= done <= total <= 1000000:
            return "请提供有效的整数，满足 0 ≤ 完成数 ≤ 总数 ≤ 1000000。"
        if total == 0:
            return "没有任务"
        return f"{done} / {total}（{done / total:.0%}）"
```

再把下面一项放进同一函数中的 `tools` 字典。这里的 `CustomTool` 已由函数导入。

```python
        "task_progress": CustomTool(
            description="根据已核实的完成数和总数计算完成百分比，取整到个位。",
            input_schema={
                "type": "object",
                "properties": {
                    "done": {"type": "integer", "minimum": 0, "maximum": 1000000},
                    "total": {"type": "integer", "minimum": 0, "maximum": 1000000},
                },
                "required": ["done", "total"],
                "additionalProperties": False,
            },
            execute=task_progress,
        ),
```

在仓库根目录运行以下 PowerShell 片段，检查正常值、空表和错误值。此测试不启动桥。

```powershell
@"
from bridge.cursor.tools import _interaction_tools
tool = _interaction_tools({}, {"task_progress"})["task_progress"]
call = lambda done, total: tool.execute({"done": done, "total": total}, None)
assert call(1, 4).startswith("1 / 4") and "25%" in call(1, 4)
assert call(0, 0) == "\u6ca1\u6709\u4efb\u52a1"
assert call(5, 4).startswith("\u8bf7\u63d0\u4f9b")
assert call(True, 4).startswith("\u8bf7\u63d0\u4f9b")
print("OK")
"@ | .\.venv\Scripts\python.exe -
```

修改 Python 后完整重启桥，新开对话。把统计规则改成“先核实编号和状态，再将完成数和总数传给 task_progress”，核对相同输入下的结果。这个例子只验证算术，源数据筛选仍需单独核实。

### 涉及读写权限时

- 在 [permissions.py](../bridge/permissions.py) 定义能力并检查预置角色的权限。对受限工具，在真正执行前检查当前轮的权限和停止状态。没有有效的权限检查入口时拒绝执行。
- 参考 `get_chat_memory`、`set_chat_memory` 的调用路径。由 [turn.py](../bridge/feishu/turn.py) 取得本轮真实会话和发送者，把受限操作封装为回调，经各后端 `send` 注册进 `slot`。执行时从当前 `slot` 取回调，避免长期缓存上一次发言人的授权。
- 用本机配置确定允许访问的资源。拒绝由模型传入任意命令、身份、凭据或目标路径。对网络和文件操作限制大小与超时，处理重试、撤权、取消和重复提交。测试成功与拒绝两条路径。
- 单独检查工具在哪些通道可见。[本机协作通道](../bridge/external/turn.py) 通过 `tool_names` 限定工具集。只给飞书使用的工具不要加到外部通道。

## 3. 需要接入已有的 MCP 服务时

[工作区 MCP 解析](../bridge/codex/workspace.py) 支持在可信工作区的 `.cursor/mcp.json` 中配置本地标准输入输出服务。默认关闭。配置可以启动本机程序，启用前要核实仓库来源、启动程序和参数。能修改配置或程序的人也可能改变其行为。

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

## 4. 一条消息如何经过代码

| 阶段 | 关键文件 | 排查时先看 |
| --- | --- | --- |
| 启动 | [app.py](../app.py)、[window.py](../bridge/ui/window.py)、[config.py](../bridge/config.py) | 配置校验、运行时和窗口初始化 |
| 收消息 | [bot.py](../bridge/feishu/bot.py)、[intake.py](../bridge/feishu/intake.py) | 事件注册、群和发送者准入、去重 |
| 分流 | [commands.py](../bridge/feishu/commands.py)、[topics.py](../bridge/feishu/topics.py) | 直接指令、主对话与话题路由 |
| 执行 | [turn.py](../bridge/feishu/turn.py)、[prompts.py](../bridge/prompts.py) | 每条对话的队列、权限、上下文、工具回调 |
| 调后端 | [router.py](../bridge/router.py)、[Cursor](../bridge/cursor/runtime.py)、[Codex](../bridge/codex/runtime.py)、[Antigravity](../bridge/antigravity/runtime.py) | 后端启用状态、会话号、调用参数与取消 |
| 返回 | [sender.py](../bridge/feishu/sender.py)、[outbox.py](../bridge/feishu/outbox.py) | 进度卡片、文字、文件格式和回传权限 |
| 保存 | [store.py](../bridge/store.py)、[conversations.py](../bridge/conversations.py) | 消息投递状态、会话归档与恢复 |

### 新增后端

1. 参考 `CodexRuntime` 实现启动、停止、就绪状态、`send`、`is_running`、`request_cancel` 以及用量、历史、重载和清理接口。保持现有 `send` 参数和结果结构，尤其要能接收本轮权限、工作区、进度和工具回调。
2. 在 `config.py` 注册后端标识、显示名和唯一会话前缀。已有会话由 `backend_of_agent` 识别所属后端。为旧记录保留兼容逻辑。
3. 在 `router.py` 和 `ui/window.py` 接入实例，核对 `ui/pages.py`、群绑定、命令、工具枚举、安装向导和示例配置。全局默认与单群选择应分别生效。未启用的后端不能启动或接管任务。
4. 在测试中用假的后端代替真实命令行，至少覆盖首次会话、续聊、切换后端、工具拒绝、用户中止、无响应、启动失败和归档后再开。再用隔离应用完成 [飞书验收](Feishu.md#5-验收)。

### 离线验证

在安装目录用项目虚拟环境运行以下命令。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe examples\dev\schedule.py
```

提交前核对变更文件。只提交通用代码、规则和脱敏的测试数据。配置、密钥、对话数据库、附件和运行日志应留在本机。
