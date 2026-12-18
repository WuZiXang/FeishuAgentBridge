# AIWorkFlow（飞书）

## 元数据
- ID: feishu-aiworkflow
- 层级: root
- 状态: active

## 进入条件
- 飞书这条对话上的回复口径、收发文件、关卡数值验证、要权限的操作、分支、提炼方案或提炼知识，以及飞书桥本身的设计、本机配置、本机跨后端协作和这些说明的维护

## 怎么用
- 先读本页，再按下面的进入条件打开子目录的 `CATALOG.md`，然后只读命中的那一页正文。
- 任务怎么查、怎么对比，优先查当前工作区自己的 `AIWorkFlow/CATALOG.md`。工作区没有这套目录时，按工作区已有说明和本轮要求处理。
- 两边都写到时，本目录只约束飞书通道。不要向用户复述这些规则。

## 子模块
- [Reply](Reply/CATALOG.md)：发回飞书的回复口径
- [Balance](Balance/CATALOG.md)：验证关卡通关、卡点、装备门槛、稳定性、上线难度和未来英雄空间
- [Files](Files/CATALOG.md)：查看消息里的附件和飞书文档链接，把文件发回当前对话
- [Restricted](Restricted/CATALOG.md)：SVN 上传、手动重启飞书桥和回显限制
- [Distill](Distill/CATALOG.md)：用户要求提炼方案或提炼知识时，决定写不写、写到哪
- [Branch](Branch/CATALOG.md)：按版本查分支、拉到本地
- [Bridge](Bridge/CATALOG.md)：飞书桥本身的设计、本机配置、Agent 协作入口和说明维护约定

## 条件必读

- 验证指定条件下关卡能否通关、失败卡点、装备门槛、通关稳定性，或问上线难度是否合适、给未来英雄留了几个位置 → [Balance/CATALOG.md](Balance/CATALOG.md)
- 需要以只读或可修改方式委托本机另一位 Agent 检查、分析或修改文件 → [Bridge/CATALOG.md](Bridge/CATALOG.md)
- 发回飞书的回复 → [Reply/CATALOG.md](Reply/CATALOG.md)
- 要把截图、录像或文档发回当前对话 → [Files/CATALOG.md](Files/CATALOG.md)
- 查客诉、要先看消息里的录像、截图、文件或外链，或问机器人能否读取某个飞书知识库或电子表格链接 → [Files/CATALOG.md](Files/CATALOG.md)。只是顺带提到录像或链接、并没有要查这个问题时，不要打开
- 要上传 SVN、要重启飞书桥或 `app.py`、被要求回显 → [Restricted/CATALOG.md](Restricted/CATALOG.md)。这一轮的发送者能做什么看每轮提示开头的「权限」一段，其余操作看实际提供的工具说明。
- 这一轮明确要求提炼方案或提炼知识 → [Distill/CATALOG.md](Distill/CATALOG.md)。只是顺带提到方案、知识或提炼，并没有要提炼时，不要打开
- 点名版本或分支，要在那个分支上查问题、看代码、看资源，或把分支拉到本地 → [Branch/CATALOG.md](Branch/CATALOG.md)。句子里只是顺带出现版本号、并没有要查那个分支时，不要打开。
- 改飞书桥本身、配置新电脑、维护飞书桥 `AIWorkFlow` 或同步公开版本 → [Bridge/CATALOG.md](Bridge/CATALOG.md)。只在飞书里改群设置看对应工具说明。

## 相关模块
- 无
