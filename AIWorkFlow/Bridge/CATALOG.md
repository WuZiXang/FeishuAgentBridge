# 飞书桥本身

## 元数据
- ID: feishu-bridge
- 层级: module
- 状态: active

## 进入条件
- 给飞书桥发布或合并 GitHub 共享版本
- 改飞书机器人把消息交给模型的方式，包括群历史、单聊话题、引用链、待交付、已交付、`read_group_messages`
- 改权限怎么判断、哪一项由谁拦、角色和登记的规则
- 改 Cursor、Codex、Antigravity 三个后端怎么接入，群怎么绑定后端和模型
- 通过本机桥委托本机另一后端检查或修改文件、循环审核或收集资料
- 首次安装、在新电脑上配置飞书桥、改 `config.json` 里的本机目录、卡片标题 `bot_name`、默认后端和模型，或看这些参数是什么意思
- 改飞书桥 `AIWorkFlow` 里的说明、改翻法或改维护约定
- 给飞书桥补一篇新的设计目的。现有正文都不是落点时，在本目录新建一页，再按 Rules.md 挂进本页的入口和条件必读

办业务时，决定跨后端协作才从这里查协作入口。平时回答、补读群消息、登记某个人、给某个群换后端或模型，看工具说明。这一轮的发送者能做什么，看每轮提示开头的「权限」一段。查分支、拉工程用每一轮提示里已经给出的本机目录，不要为了目录打开 Setup.md。

## 子模块
- 无

## 入口
- [Remote.md](Remote.md)：发布共享版本和保留本机定制
- [History.md](History.md)：群历史和单聊话题。别的话题不自动塞进每一句，要看时读整段会话
- [Permissions.md](Permissions.md)：权限为什么按人算，每一项由谁拦，登记为什么只能往下
- [Backends.md](Backends.md)：Cursor、Codex 和 Antigravity 三个后端，绑定在哪一层，各端能拦住的东西为什么不一样
- [AgentCollab.md](AgentCollab.md)：本机协作的只读与可修改选项、循环审核和资料收集
- [Setup.md](Setup.md)：首次安装、配置本机目录、后端和卡片标题
- [Rules.md](Rules.md)：这些说明的维护约定。每层写什么、不要冗余、改了要改哪里

## 条件必读
- 发布飞书桥或同步共享版本 → [Remote.md](Remote.md)
- 改群或单聊的消息怎么交给模型 → [History.md](History.md)
- 改权限的判断、拦截、角色或登记 → [Permissions.md](Permissions.md)
- 改后端的接入、绑定，或要弄清某一项限制在哪个后端拦得住 → [Backends.md](Backends.md)
- 选择本机协作的文件权限、发起跨后端协作、循环审核或资料收集，或维护协作调用入口 → [AgentCollab.md](AgentCollab.md)
- 首次安装、换电脑配置飞书桥，或改、查 `config.json` 里的参数 → [Setup.md](Setup.md)
- 改本目录或别的章里的说明、改翻法、改进入条件，或要补一篇新的设计目的 → [Rules.md](Rules.md)

## 相关模块
- 上传 SVN、重启、回显这几件事的步骤 → [Restricted](../Restricted/CATALOG.md)
