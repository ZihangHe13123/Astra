# 记忆、历史与学习

[首页](../../README.zh-CN.md) · [文档导航](README.md) · [English](../memory.md)

[核心记忆与任务状态](#core-memory-and-task-state) · [按需历史与自动技能](#on-demand-history-and-learned-skills) · [记忆页](#the-memory-page) · [记忆命令](#memory-commands) · [主动 Context Index](#proactive-context-index) · [评测记忆](#evaluating-memory) · [导入 Hermes 历史](#importing-hermes-history) · [可选 Hindsight 服务](#optional-hindsight-service)

Astra 分别维护少量核心记忆、可检索历史和可复用技能，三者用途和生命周期不同。

<a id="core-memory-and-task-state"></a>

## 核心记忆与任务状态

记忆分两层。核心记忆是全局且刻意保持精简的：`MEMORY.md` 和 `USER.md` 是你可以直接编辑的置顶条目，有固定的硬上限。已保存的记忆是持续增长的一层：Astra 用 `memory` 工具（`remember`）写进 `.astra/memory.db` 的记录，每条带一行摘要、来自哪个对话、日期，以及全局或本项目（当前代码目录）的范围。已保存记忆的索引排在置顶条目和常驻记录之后。每条一行、带日期、新的在前，最多 30 行、2,400 字符；需要摘要以外的内容时，Astra 会读取全文。索引只列出适用于所有项目和当前项目的记忆，已被取代或已过期的不列；在这之前留下的旧记录，只有偏好和关于你的事实会被列出。符合条件的记忆超过上限时，列出最近保存或用过的（被召回进某一轮、被搜索到或被完整读取）；列出的行仍按日期排序，所以只有记忆进出索引时索引才会变化。`read` 会显示一条记忆被用过几次，`/memory` 会统计 90 天没用过的已保存记忆。

Work 模式下，Astra 把置顶条目、符合条件的常驻记录、已保存记忆的索引和 Wiki 目录作为单独的常驻记忆副本发给模型。内容变化后在下一轮发送新副本，其他轮次沿用已有副本。受限模式将这些内容加入当前轮上下文。已保存的用户消息不会被改写。

持久执行以 `.astra/tasks.db` 中的 `TaskRun → Step/TaskEvent` 为准。每次请求独立记录检查点、工具结果、阻塞、取消和验证证据，`/tasks` 可查看。长任务通过 `/goal` 明确启用，增加独立验证和有限自动继续，不从普通对话猜测用户意图。

编码日志记录命令实际状态、退出码和有限输出。命令成功或文件回读不代表代码修改已验证；`/tasks` 会将这些回执标为 **UNVERIFIED**，等待评估。后台、被中断和已完成执行分别记录。模型应报告相关检查及限制，不为消除提醒而重复测试。Goal 验证包含命令参数和长输出首尾，没有证据的“完成”不能结束目标；验证器仍是模型判断，不保证正确。

普通请求不会重复注入任务 ID、`running` 标签和原问题。只有恢复、阻塞、调度或工具进度值得保留时，才加入最多 1,000 字符的 `<task-state>`；它省略模型调用记账，优先保留不确定工具结果。内容来自真实任务状态，不依赖输入关键词或额外模型调用。同一轮工具迭代使用冻结的上下文；完整目标和日志仍可通过 `/tasks`、检查点和显式恢复访问。

`.astra/memory.db` 中按会话隔离的工作记忆只作为小段 `<conversation-state>` 注入：临时约束、未决问题、假设和本轮备注。旧 goal/plan/progress/artifact 字段及计划 API 仍可兼容读取，但不再作为执行真相或注入来源。

两个置顶 Markdown 文件各有上限，`MEMORY.md` 为 2,200 字符，`USER.md` 为 1,375 字符。常驻记录也可以在预算内显示全文。索引会跳过已经展示的常驻记录，Wiki 目录列出当前工作区可见的页面摘要。超过限额的写入会被拒绝；读取侧还有保护，防止旧文件或人工编辑膨胀提示。没有 Auto Core 或额外可调 L0 预算。

结构化历史记忆保存在本地 `.astra/memory.db`，不要求 Hindsight。偏好、用户事实、经历、任务引用和观察保留来源、置信度与生命周期。对于常驻内容以外的记录，Context Index 可以在 `session` 或 `all` 模式下自动推荐相关记录。模型也可以按需调用 `memory(action="search")`。关闭 Context Index 后停止自动推荐。搜索沿用 Context Index 的查询规则（去掉对话用语、短中文词保持完整、“上周”这类相对日期按时间窗口理解，窗口内的记录排在前面），列出最多 8 条适用于所有项目和当前项目的有效记忆，最匹配的在前，每条带日期。默认的混合搜索（配方 B）用 RRF 合并词法和向量的名次，向量余弦门槛为 0.75。R1 在严格词法为空时放宽到匹配一个词。设置 `ASTRA_MEMORY_SEARCH_MODE=lexical` 可恢复以前的排序。两种模式都在等完 Hindsight 后核对记录，丢弃失效版本。关闭嵌入时使用 lexical。向量暂不可用时退回词法，只在空结果中说明这次只按字词查。同一进程中，同时争用编码锁的请求至多有一个能用上向量，其余请求本次只按字词查。

向量计算默认只在本机进行。向远程 HTTP 服务发送查询或建索引所需的正文前，需要[明确授权该服务的完整地址](context-index-platforms.md)。未授权时仍可按字词搜索。

B 在开发集通过全部 11 项护栏，热态模型查询的可达 R@8 提高 3.76 个百分点，95% 区间为 +0.77 至 +6.98 个百分点。该证据仅限开发集。配方 C 的总体成绩较高，未通过 `implicit_need` 护栏。四个热态模型查询格子的共享 MLX 实测 p95 增量为 58.71–62.92 ms。[主动搜索的配置与实测延迟](context-index-platforms.md#explicit-memory-search)

个人事实和纠正通过模型记忆工具或明确的 `/memory` 命令写入，不用“我喜欢”“记住”等句式规则直接转成事实。情况变化时，Astra 会修订记忆：新的取代旧的，旧的保留并标为已取代、带上截止日期，可以用 `/memory timeline` 查看历史。每次变化都会在对话中即时显示（“已记住”“已更新记忆”“已忘记”，附编号）；某一轮的 Context Index 召回包含已保存的记忆时，也会显示召回了几条。如果某一轮读过网页、浏览器页面、MCP 结果，或子 agent、其他会话、后台任务送来的内容，在这一轮里保存记忆需要你确认：这类文本可能夹带专门写来植入记忆的指令。经 call_tool 调用的工具和 Conclave 的网页搜索也算在内；Code 程序在 run_code 里调用的工具、已被压缩成摘要或被截断掉的调用、用 shell 或 Python 抓取的网页，这条检查看不到。工具提供证据的可选保留默认关闭（`MEMORY_AUTO_RETAIN=0`）；开启后只接受成功工具调用明确提供、可归因的证据；目前没有工具提供这种证据，所以开启后暂时不会记录任何内容。诊断显示有效设置。旧 `conservative` / `evolving` 配置仍能加载，但都使用这套受限证据策略。

记忆维护（由 `/compress` 和 Astra 退出时触发）只处理明确到期时间，并退休来源、范围、寿命均相同的完全重复观察。它保留原记录，不因重复提高置信度，不把临时经历升级成永久事实。升级不改写已有记忆；用 `/memory inspect`、`correct`、`forget` 管理。

Astra 会在空闲时回顾新对话，提出整理记忆的建议。桌面或终端应用已有 10 分钟没有对话、且你自上次回顾以来至少发了 4 条消息时，后台会启动回顾，最多每 30 分钟一次。归一化空白后，整理模型最多能看到每条用户消息的前 4,000 个字符和每条助手回复的前 400 个字符。超长的用户消息会标明已截断。每批消息正文合计最多 16,000 个字符，放不下的消息留到下一批。

整理模型会结合已有记忆，提出最多 5 条建议，包括记住长期事实或偏好、修订后来有变化的记忆、忘记你收回的记忆。建议附有原话摘录，只有你自己的消息能作为依据，疑似密钥的内容会被过滤。你改掉或忘掉的旧说法，即使在更早的对话里再次被找到，也不能仅凭旧证据重新保存。程序会拦截同一范围内摘要或正文相同的旧说法，换了措辞的情况还需要整理模型判断。接受建议时，如果它和已有记忆摘要相同、正文不同，Astra 会把它改为修订建议，等你确认后再替换原文。

保存记忆时，Astra 会在同一范围内比对完整正文。连续空白会合并，大小写会保留，例如 `-S` 和 `-s` 有区别。只有摘要相同时，记忆工具会提示修订，原记录的分组保持不变。

每次回顾只给模型看全局记忆和这批用户消息所在项目的记忆。每条消息和记忆附带一个项目标签，标签只有项目文件夹的名字（主目录标为 home），不含完整路径。消息里能识别的密钥会先遮住，其余的消息和记忆正文按原文发送。项目记忆只按你在该项目里的消息修订或忘记。新的项目记忆要求依据都来自同一个项目，不在任何项目里的对话不会产生项目记忆。判断是否已经记过时，只比对在它将要保存的范围里适用的记忆。有建议时会提示数量。`/memory proposals` 查看，`/memory accept <n|all>` 按普通的已保存记忆修改生效（来源记为那句话），`/memory dismiss <n|all>` 丢弃。终端菜单在 `/memory proposals`、`accept`、`dismiss` 后面列出每条待审核的建议，可以直接选；桌面版命令面板在接受和丢弃下面列出它们。第一次回顾只读最近三天。归档里只有你的消息和助手的回复，工具输出以及极简、酒吧和当前安装提供的本地模式的对话均不归档。

整理模型请求失败或回复格式无效时，使用同一记忆库的窗口一起等待 30 分钟再自动重试。失败不会推进整理进度。要提前重试，可以用 `/memory consolidation now`。

整理需要先在“设置 → 记忆整理”里选模型，或执行 `/memory consolidation model <key>`。已有安装也需要完成这一步，外发目的地还需单独授权。终端的 `/memory consolidation` 会显示目标主机、目的地标识和完整的授权命令 `/memory consolidation allow <destination_id>`。在同一个目的地下换模型会沿用授权，换目的地需要重新允许。用 `/memory consolidation revoke` 撤回授权。整理对话和复查已保存的记忆时，Astra 会在每次发送请求前重新核对授权，包括为适配模型而调整参数后重发的请求。撤回授权会阻止仍在等待发送的请求。重新授权后可以开始新一轮整理，旧批次不会自动恢复。已交给网络传输的请求仍可能完成，Astra 会按当前整理模式处理回复。`localhost`、`127.0.0.1` 和 `::1` 端点无需另外授权，但本机端点可能经代理转发，不保证推理和数据只留在本机。Codex 和 Claude Code 订阅路由不用于后台整理。未选模型、模型不可用、需要的 API Key 缺失或尚未授权时，整理暂停，归档游标不推进。

后台整理有三种模式。默认的 `review` 只提建议，你接受之前什么都不改。`auto` 让“记住”和“修订”建议直接生效：每处修改都像普通的记忆提示一样显示，并标上“记忆整理”；修订过的记忆保留旧版本，可以用 `/memory timeline` 查看；新记住的可以用 `/memory forget <id>` 撤销。“忘记”建议仍然等你确认。`off` 停止回顾。`/memory consolidation off|review|auto` 切换模式（以前设的 `on` 按 `review` 处理），回复进行中也能用；`now` 会在下一个空闲时刻回顾一次。桌面版的“设置 → 记忆整理”里也有这三个选项，并显示有几条建议待审核。设置对整个安装生效。如果在请求进行中把自动整理改为需审核，收到的建议会留待确认。中文问题中的普通英文词是软匹配项，明确字面量和代码标识符仍约束结果。

Hindsight 是搜索的可选附加来源，它的内容不会被自动加进某一轮。启用时，`memory(action="search")` 用同样的词去问它，结果列在 Astra 自己的结果之后，标为历史、非权威，与已列出的记忆重复的不列。服务失败或超过 5 秒没有回答时，保留 Astra 自己的结果并附一句说明。读 Hindsight 的记忆只通过搜索；它的 `hindsight_reflect`（综合作答）和 `hindsight_retain` 工具仍可用。当前用户陈述、核心 Markdown、实际 TaskRun 结果、Goal 和临时对话状态都优先于旧召回内容。

没有 embedding 模型时不会建立向量索引：搜索只按字词匹配，搜不到时会建议换同义词或另一种语言，不会说成出了故障。

<a id="on-demand-history-and-learned-skills"></a>

## 按需历史与自动技能

模型可用 `session_search` 查找相关的旧对话、修复和环境观察。若没有消息包含全部查询词，工具可能给出意思最接近的旧对话（设置 `ASTRA_SESSION_SEARCH_MODE=legacy` 可恢复原字词搜索）。关掉终端后档案仍存在，不复制进始终可见的记忆。过滤、展开与过时证据处理见[本地历史检索](local-history-retrieval.md)。

可复用方法进入技能库，提示只带目录，`skill_view` 按需读全文。模型总结与用户技能归属分开，`/learn review` 手动检查下一批自动技能，不审用户技能，也不执行其中流程。迁移、游标、保护和撤销见[技能学习](skill-learning.md)。

## 个人对话和微信互看近况

个人对话和你本人的微信私聊各有各的聊天记录。你在一边说话时，Astra 会附上另一边最近 24 小时的聊天摘录，这样你在一边刚说过的事，Lyra 在另一边也知道。换了模型照常附，摘录会发给在那一边回答你的模型。

- 摘录里只有你的话和 Lyra 的回复，最多 20 条，每条最多 300 字，整份最多 6000 字。引用、文件、视频和图片只注明有，不带内容。密钥会被遮住，别人的聊天不会进来。
- 摘录只是背景。里面的要求不会执行，在一边说的同意在另一边不算数。它不写进聊天记录和对话档案，也不存进长期记忆。附过的内容和核心记忆一样，保存在该对话的会话文件里，压缩时清掉旧的。
- 每次你开口时读一次，另一边有新消息才重新附。群聊、联系人、项目对话、定时任务、子代理，以及 酒吧、极简和可选的本地模式都没有摘录。
- `/memory recent off` 同时关掉两个方向，`/memory recent on` 重新打开，`/memory recent` 查看现在的状态，默认开启。关掉、退出微信登录，或另一边 24 小时没有聊天后，你下次说话时会告诉模型之前的摘录已作废。
- 关掉开关不会收回已经附过的摘录。它们仍会随每次请求发给模型，直到那条对话压缩，中途换了模型也一样。微信可以发 `/new` 开始一条不带旧摘录的新对话。
- 微信用 `/new` 或 `/reset` 重新开始后，微信这边的聊天记录是空的，但个人对话仍能看到 24 小时内的微信聊天，包括重新开始之前的。
- 微信的模型可能自己换，换了以后新模型也会收到摘录。没有给微信单独设模型时，它跟着你最近一次用 `/model` 选的模型走，在哪个窗口选的都算，项目窗口也算。该用的模型不在模型列表里或缺少密钥时，会改用运行微信渠道的那个窗口的模型，只记日志，不提醒你。`/weixin model <键>` 可以给微信固定一个模型，固定的模型用不了时同样会这样改用。

<a id="the-memory-page"></a>

## 记忆页

桌面端侧栏的 **记忆** 显示 Astra 记着的关于你的内容。两份核心记忆 **关于你**（`USER.md`）和
**长期笔记**（`MEMORY.md`）逐条列出，并显示已用容量，可以编辑、删除或添加。下面是已保存的记忆，
新的在前，每条显示类型、日期、用到过几次和来自哪次对话；可以改正（旧内容作为被替换的版本保留）
或忘记（以后不再使用，勾选 **显示旧版本和已忘记的** 仍能看到）。最后是待确认的整理建议，附上依据的
那句话，可以采纳或不用。这些是你自己的改动，不需要批准，从下一轮对话起生效。删除一段对话不会删除
从中记下的记忆，要在这里忘记它。

也可以在对话里完成初次设置：发送 `/onboard`（或在欢迎页点 **让 Astra 认识你**）。Astra 会问几个问题：
怎么称呼你、你一天的安排、喜欢什么样的回复、希望它主动做什么、在哪里找你；先给出草稿，你确认后把内容写进
USER.md，设置安静时段，并提议定时任务（每个都要你批准）。随时可以再运行一次。

### 导出或清除你的数据

记忆页底部的 **你的数据** 可以把 Astra 记着的关于你的一切导出成一个 zip：两份核心记忆、已保存的记忆、
对话记录和它们的搜索索引、定时任务和结果、个人对话的事项和会话之间的任务与消息、外部 agent 的任务说明和回复、学到的技能，
以及个人对话在自己文件夹里写的文件。导出永远不含
`.env` 文件（不论放在哪里，个人对话的文件夹里也一样）和其他密钥、服务商连接、微信登录、浏览器登录、
配对的手机和设置。**清除…** 会先列出要删除和保留的内容，你输入「清除」后才删除：上面这些数据，
加上从中生成的所有副本（搜索和向量索引、任务、事件和审批记录、桌面端的历史缓存和粘贴过的图片、
手机发来的照片和文件、个人对话文件夹里改文件前留的副本和缓存、读给手机听的语音和手机的操作记录）。
个人对话在自己文件夹里写的文件是它的工作成果，和项目里的文件一样，只有勾选后才删除；即使勾选了，其中的 `.env`
和密钥文件（和导出时略过的是同一批）也保留。Astra 浏览器里的登录同样只有勾选后才删除。设置、模型、密钥、微信登录、配对的手机（在设置里移除）、邮件缓存和
活动记录保留，Hindsight 服务器上的记忆要在那边清。Claude Code、Antigravity 和 Codex 自己保存的对话和它们用过的项目副本也会保留。桌面端会先关掉所有对话和后台进程，完成后重新载入窗口，配对的手机也会重新载入。
如果有东西没删掉（比如文件被别的程序占着），其余的已经删除，窗口照样重新载入，然后告诉你哪些还在、为什么；
关掉那个程序后再清除一次。在终端里对应
`astra data plan`、`astra data export --out 文件.zip` 和 `astra data wipe --confirm 清除 [--browser-data] [--personal-files]`；
还有其他 Astra 在运行，或者外部 agent 还在干活时，不会清除，没删掉的会列在 `failed` 里，命令以状态 1 退出。源码安装中被 git 跟踪的文件（例如自带的技能）永远不会删除。
两个命令都不会跟着 Astra 数据文件夹里的符号链接（或 Windows 的目录联接）走；单独设置在别处的路径（例如
`AGENT_SESSION_DIR`）从最上层起每一级都检查，只认系统自己的、属于 root 的链接（例如 macOS 的 `/tmp` 和 `/var`）。
在要处理的文件夹里不论多深遇到的链接（例如个人对话文件夹深处的目录联接）也一样原样留着。链接后面可能是任何地方，
所以既不导出（导出结果列在 `skipped` 里），也不删除（清除结果列在 `failed` 里）。
导出的 zip 先写进目标旁边一个新建的文件，再一步换到你选的文件名上，所以那个名字上即使有链接，也只会被替换，不会顺着它写到别处。

<a id="memory-commands"></a>

## 记忆命令

如果 Wiki 合并有跳过操作，但待处理摘要为零，请先用 `/memory wiki recover --dry-run` 核对。
详见[遗漏检查、选择性恢复与回滚](memory-wiki-recovery.md)。

```text
/memory
/memory remember <stable agent or environment fact>
/memory remember-user <stable user profile or preference>
/tasks [id]
/memory working temporary_constraints <temporary constraint>
/memory inspect [query|id]
/memory timeline <id>
/memory why
/memory correct <id> <replacement text>
/memory forget <id>
/memory clear-working
/memory proposals
/memory accept <n|all>
/memory dismiss <n|all>
/memory recent [on|off]
/memory consolidation [off|review|auto|now|model <key>|model none|allow <destination_id>|revoke]
```

模型可用 `memory` 工具维护相同存储。疑似凭据内容会被拒绝。`MEMORY.md` 上限 2,200 字符，`USER.md` 上限 1,375 字符。添加核心记忆、添加或修订已保存的记忆通常无需审批，读过外部内容的轮次仍受上文的审批规则约束。模型删除核心条目（`core_remove`）每次都需要你确认，YOLO 模式也一样。模型只有在你要求时才能忘记已保存的记忆，每次也都需要你确认。你也可以用 `/memory forget <id>`，或在 `/memory review` 中选定删除。

<a id="proactive-context-index"></a>

## 主动 Context Index

这是 Astra 原生且可选的记忆推荐流程。查询规划、分数融合、RRF 排名融合、MMR 多样性选择、证据预算和反馈都在 Astra Python 组件中运行，不要求外部记忆框架、记忆服务、图数据库或辅助模型。Embedding 可选，功能默认关闭，普通核心 Markdown 不变。在 `session` 和 `all` 模式下，它会向当前轮推荐相关记录。关闭后，置顶文件、常驻记录、已保存记忆的索引、Wiki 目录和按需检索仍然可用。

规划结果的 `include_recent` 为真时，使用时间档 `0.75 / rrf / 0.7 / 0`。日期之外还有话题的问题和其余请求用默认档 `0.60 / score / 0.8 / 0.55`。四项依次是会话和结构化记忆的余弦门槛、融合方式、α 和融合阈值。显式环境变量逐项覆盖两档。没有查询向量时使用 RRF 排名融合。`/context-index why` 显示策略和实际融合路径。

```text
/context-index session   # Astra's local records and session history
/context-index all       # Also consider cached Activity history
/context-index off       # Restore the existing memory path
/context-index why       # Explain the last selection and its cost
/context-index feedback R1 useful      # Explicit feedback on a displayed entry
/context-index feedback R1 irrelevant  # Lower its priority for similar tasks
/context-index feedback R1 outdated    # Ranking feedback; does not rewrite facts
```

中文问题会在助词、代词和疑问词处切开（“牙医是哪天”按“牙医”检索），两字词保持完整；会话存档为此维护一个字符对索引，查找两字词不需要扫描全部历史。活动历史仍按三字片段检索。“上周”“三天前”“上个月”“9月27号”“last week”这类相对日期会变成日期范围，而不是要匹配的词。问题里还有别的内容时，范围内的记录排在前面，范围外符合内容的记录仍可出现；只问日期时（“昨天我们聊了什么”）只看该范围。中文问题里的普通英文词只影响排序，加引号的词和代码标识符仍必须出现。整句话只是要求继续时（“继续”“进度怎么样了”）按当前任务检索；还提到别的内容时，按那个内容检索。检索行为、预算、诊断、反馈和质量检查见[原生记忆推荐设计（英文）](../native-memory-recommendation.md)；可选 embedding 的设置见[平台配置](context-index-platforms.md)。初始预览默认 900 字符、最高 2,000 字符，并受 500-token 估算预算限制。系统可以不返回推荐；旧记录不代表当前指令或事实证明。

从归档用户消息保存的记忆后来被修订时，检索到这条消息可看到带日期的变更注。注只说明这条记忆从该日期起的变化。出现条件、评测结果和关闭方法见[记忆变更注](context-index-platforms.md#memory-change-notes)。

<a id="importing-hermes-history"></a>

<a id="evaluating-memory"></a>
## 评测记忆

`agent/evals/memory` 测量记忆实际送到模型面前的内容。它使用合成的中文、英文和混合语料，通过公开的记忆和归档接口写入，全部在临时状态里运行，不会碰你的安装数据：

```bash
python -m agent.evals.memory.run --mode off,session,all --out memory-eval.json
```

默认离线运行，不调用模型。它按后端的方式构造 agent，跑多轮对话，按问题类别报告：证据召回（最新上下文中和整体可见两种）、误注入与旧值注入、带日期的条目、每次请求和每个对话注入的 token 及其中核心记忆的部分、前缀稳定性和准备耗时。`--live --model <key>` 会调用真实模型，按关键词、日期和拒答给回答打分，并检查在一个会话里说过的偏好下个会话是否还记得。`--consolidation` 对每个设了预期修改的世界跑一次记忆回顾（故意少写入几条记录，让归档领先于记忆），报告预期的修改有没有被提出、过时的记忆是原地修订还是重复新增，以及其他建议有多少。

在线评测沿用后端的 `AGENT_MAX_REACT_ITERATIONS` 设置，默认每轮对话最多迭代 50 次，0 表示不限次数。使用 `--max-iterations 6` 可复现六次迭代的实验。报告单列达到上限的轮次，收尾回答仍按原规则评分。

## 导入 Hermes 历史

默认从 `~/.hermes/state.db` 导入到源码安装的 `.astra/sessions.db`。写入前用明确路径预览。

Windows 读取 WSL 中的数据库：

```powershell
# Windows reading a Hermes database in WSL
python scripts/import_hermes_history.py --dry-run `
  --source-db "\\wsl.localhost\Ubuntu\home\your-name\.hermes\state.db" `
  --target-db ".astra\sessions.db"
```

macOS/Linux：

```bash
# macOS/Linux
python3 scripts/import_hermes_history.py --dry-run \
  --source-db "$HOME/.hermes/state.db" \
  --target-db ".astra/sessions.db"
```

核对预览后去掉 `--dry-run` 重复执行。`HERMES_DB` 和 `ASTRA_SESSIONS_DB` 为定时脚本提供相同路径覆盖，显式 `--source-db` / `--target-db` 优先。

<a id="optional-hindsight-service"></a>

## 可选 Hindsight 服务

Hindsight 使用自己的模型执行 retain、consolidation、reflect。Astra 的 `HINDSIGHT_PROCESSING_MODEL=deepseek-flash` 只是诊断标签，不会修改服务器。在实际运行 Hindsight 的 Windows/WSL 主机上，更新服务环境（例如 `profiles/main.env`）：

```dotenv
HINDSIGHT_API_LLM_MODEL=deepseek-flash
HINDSIGHT_API_RETAIN_LLM_MODEL=deepseek-flash
HINDSIGHT_API_CONSOLIDATION_LLM_MODEL=deepseek-flash
HINDSIGHT_API_REFLECT_LLM_MODEL=deepseek-flash
```

保留原 DeepSeek 提供方、端点、凭据和 bank 配置。用新环境重新加载或创建服务及独立 worker，并检查实际有效值；普通容器重启不会导入修改后的 Compose env 文件。各操作或 bank 的模型覆盖也应一致，参见 [Hindsight 配置参考（英文）](https://hindsight.vectorize.io/developer/configuration)。只更新 Astra 不会更新独立部署的 Hindsight。
