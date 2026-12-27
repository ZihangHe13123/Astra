import { PERSONAL_NAME, type CommandDescription } from "../bridge.js";
import { approvalTierChoices } from "./approval-tier.js";

export type CommandMode = { mode: string; command: string; label: string; description: string };
export type CommandSuggestion = { value: string; label: string; description: string; more: boolean; hint?: string; notice?: boolean };

export const names: Record<string, string> = {
  image:"添加图片", bar:"酒吧", minimal:"极简模式", sip:"小酌", reset:"重置对话", compress:"压缩上下文",
  undo:"撤销对话轮次", retry:"重试回复", changes:"查看改动", think:"推理显示", model:"选择模型", effort:"推理强度", connect:"连接模型",
  persona:"选择人格", ptc:"工具形态", search:"搜索来源", tool:"工具结果", gallery:"图片画廊", doc:"文档", memory:"记忆", skills:"技能", learn:"技能学习",
  tools:"可用工具", browser:"浏览器控制", computer:"电脑控制", conclave:"专家研究", appshot:"窗口捕获", tasks:"任务", budget:"时间预算",
  resume:"恢复任务", cancel:"停止任务", goal:"目标", today:"今日任务", session:"会话管理", handoff:"交接", theme:"外观", timeline:"时间线", voice:"语音朗读",
  health:"运行健康", doctor:"诊断", diagnostics:"诊断详情", maintenance:"维护", sandbox:"沙箱", "vision-tiles":"图像分块",
  "context-index":"上下文索引", mcp:"MCP 集成", approval:"审批档位", yolo:"完全访问开关", permissions:"权限设置", reload:"热重载", reconnect:"重新连接",
  restart:"受控重启", wakeup:"会话提醒", peers:"会话互通", agents:"外部 agent", help:"帮助",
  weixin:"微信", guidance:"规则更新", jobs:"定时任务", onboard:"认识一下", usage:"用量与预算",
};
const descriptions: Record<string, string> = {
  image:"选择图片附件，也可输入路径和说明", sip:"喝一口当前酒吧饮品", reset:"空闲时新开工作对话，保留原对话。极简模式会清空当前对话", compress:"用模型摘要压缩当前上下文",
  undo:"撤销最近一轮问答，可指定轮数", retry:"移除上一轮回复，重新发送上一次请求", changes:"查看最近各轮的文件改动",
  think:"显示或隐藏模型返回的推理或摘要", model:"查看可用模型并切换", effort:"调整推理强度：low / high / xhigh / max", connect:"登录 ChatGPT 或配置 API 模型",
  ptc:"选择新对话的工具形态：native / code / both",
  persona:"查看或切换当前人格", search:"选择网页搜索来源", tool:"查看最近或指定编号的工具结果", gallery:"查看最近或指定编号的图片结果", doc:"查看最近或指定编号的文档；/doc open 用系统程序打开",
  memory:"查看、讨论或更新记忆，管理 Wiki 知识库", skills:"浏览、整理或创建本地技能", learn:"讨论技能改进，保存或撤销修改", tools:"列出当前可用工具",
  browser:"查看或释放会话的浏览器控制", computer:"查看、设置或停止电脑控制", conclave:"开展专家研究并讨论结论", appshot:"查看、启用或配置窗口捕获",
  tasks:"查看任务运行记录", budget:"设置本轮时间预算，单位为秒；off 关闭", resume:"恢复指定的中断任务，需要任务 ID", cancel:"停止当前或指定任务",
  goal:"设置、查看、暂停或继续会话目标", today:"查看今天的任务记录", session:"浏览、继续或管理已保存会话", handoff:"整理并保存交接说明",
  theme:"选择界面外观", timeline:"显示或隐藏消息时间", voice:"朗读回复：开关、停止、选择音色或试听", health:"查看运行健康报告", doctor:"讨论诊断与修复；--raw 查看原始报告",
  diagnostics:"解释运行状态；--raw 查看原始快照", maintenance:"预览或执行运行数据维护", sandbox:"查看当前执行环境，或切换原生沙箱、Docker 和宿主执行",
  "vision-tiles":"查看或切换 DeepSeek 原始像素图像分块", "context-index":"设置历史上下文建议", mcp:"查看 MCP 服务器与工具状态",
  approval:"选择按需审批、自动审批或完全访问", yolo:"打开或关闭完全访问，也可指定 on / off / status", permissions:"打开工具审批与对话模式设置", reload:"重新加载代码、人格、技能或模型配置",
  reconnect:"重新连接已断开的会话后端", restart:"当前工作交付后受控重启后端", wakeup:"查看、取消或设置会话提醒", peers:`查看本机其他 Astra 会话和往来任务；name 可给本会话改名，takeover 接管 ${PERSONAL_NAME} 交来的任务`, agents:`查看或设置 ${PERSONAL_NAME} 可以派活给哪些外部编程 agent`, help:"打开全部命令与功能",
  weixin:"查看或设置微信通道：登录、开关、模型和推理强度", guidance:"查看当前对话已应用和待应用的项目规则与技能目录", jobs:"查看定时任务、提醒、执行记录和本机收件箱",
  onboard:"让 Astra 认识你：称呼、作息和偏好，只保存你确认的内容", usage:"查看今天和本会话的用量与费用，设置每日预算或模型价格",
};
const usage: Record<string, string> = {
  "/image": "/image <图片路径> [说明]", "/undo": "/undo [1–50]", "/tool": "/tool [编号]", "/gallery": "/gallery [编号]", "/doc": "/doc [编号] · /doc open [编号]",
  "/budget": "/budget <秒数|off>", "/resume": "/resume <任务 ID>", "/cancel": "/cancel [任务 ID]",
  "/effort": "/effort <low|high|xhigh|max>", "/ptc": "/ptc <native|code|both>", "/wakeup": "/wakeup status · /wakeup after <秒数> <提示词>",
  "/peers": "/peers · /peers name <新名字> · /peers takeover [任务 ID]",
  "/agents": "/agents · /agents cc on · off · /agents cc model <模型名> · /agents antigravity on · off · /agents antigravity model <模型名> · /agents codex on · off · /agents codex model <模型名>",
  "/voice": "/voice on · off · stop · list · use <音色> · test [文字]",
};

/** Subcommands of an ordinary command, as [label, description]. */
const optionHelp: Record<string, [string, string]> = {
  "/skills list": ["技能列表", "查看当前工作区的技能及状态"],
  "/skills show": ["查看技能", "填写技能名，可附加文件路径"],
  "/skills create": ["创建技能", "先在对话中起草，再决定是否保存"],
  "/skills health": ["检查技能", "查看使用记录和疑似问题"],
  "/skills health --preview": ["只读盘点", "查看目录开销、附件和依赖"],
  "/learn undo": ["撤销技能更改", "填写变更 ID。若只撤销一项独立修订，在 ID 后加上技能名"],
  "/learn background": ["后台复盘", "查看待核实标记、自动整理、模型、外发授权和预算"],
  "/skills feedback": ["技能执行记录", "填写任务 ID 查看工具回执"],
  "/skills flag": ["报告疑似问题", "填写技能名和问题说明，保留正常使用"],
  "/skills resolve": ["解决问题", "填写技能名和问题编号"],
  "/skills dormant": ["休眠技能", "填写一个或多个技能名，预览移出常驻目录的效果，仍可按需搜索"],
  "/skills archive": ["归档技能", "填写一个或多个技能名，确认后仅在管理入口可见"],
  "/skills broken": ["标记失效", "填写一个或多个技能名，确认后停止使用"],
  "/skills restore": ["恢复技能", "填写一个或多个技能名，检查依赖后恢复至常驻目录"],
  "/effort low": ["轻度推理", "最省"],
  "/effort high": ["标准推理", "默认"],
  "/effort xhigh": ["深度推理", "比 high 更深，花费更多"],
  "/effort max": ["最深推理", "花费最多"],
  "/ptc native": ["只用原生工具", "默认，模型直接调用工具"],
  "/ptc code": ["程序优先", "run_code 加上需要审批、看图和交互的工具，其余工具在程序里调用"],
  "/ptc both": ["原生工具加 run_code", "保留全部原生工具，另加 run_code"],
  "/sandbox native": ["使用原生沙箱", "在 macOS 使用 Seatbelt，在 Linux 或 Windows 的 WSL2 中使用 bubblewrap"],
  "/sandbox on": ["使用 Docker", "在挂载工作区的 Docker 容器中运行 Shell 和 Python"],
  "/sandbox off": ["使用宿主执行", "在宿主机运行 Shell 和 Python，保留超时与危险命令检查"],
  "/sandbox status": ["查看沙箱状态", "查看当前执行后端和保存的启动选项"],
  "/sandbox previews": ["查看本机预览", "显示当前对话的预览链接、编号和剩余时间"],
  "/sandbox stop-preview": ["关闭本机预览", "填写 /sandbox previews 列出的预览编号，立即停用链接"],
  "/sandbox grants": ["查看项目目录权限", "列出当前项目已保存的 Native 目录权限和失效记录"],
  "/sandbox allow read": ["为项目授权只读目录", "填写目录绝对路径。只有明确请求此目录的 Native 命令才能读取"],
  "/sandbox allow write": ["为项目授权读写目录", "填写目录绝对路径。只有明确请求此目录的 Native 命令才能读写"],
  "/sandbox revoke": ["撤销目录权限", "填写目录绝对路径，撤销后续调用的任务、会话和项目授权"],
  "/sandbox network": ["查看联网授权", "查看当前对话的 Native HTTPS 代理授权、有效范围和剩余时间"],
  "/sandbox revoke-network": ["撤销联网授权", "填写 HTTPS 来源，例如 https://api.example.org。撤销后不能再向该来源发起请求"],
  "/sandbox strict": ["查看严格任务说明", "查看独立严格任务 CLI 的用法和当前对话的执行后端"],
  "/approval manual": ["按需审批", "按现有权限规则确认操作"],
  "/approval auto": [approvalTierChoices[1].label, approvalTierChoices[1].description],
  "/approval yolo": ["完全访问", "自动批准符合条件的操作；发送草稿和借用前台仍须单独确认"],
  "/approval status": ["查看当前档位", "显示现在用的是哪个审批档位"],
  "/approval shadow on": ["开启影子审查", "在后台记录审查模型会怎么判，不影响审批结果"],
  "/approval shadow off": ["关闭影子审查", "停止在后台记录审查模型的判断"],
  "/approval shadow status": ["影子审查状态", "查看影子审查是否开启"],
  "/approval review status auto long": ["正式审查：附长脚本", "预览附上单份长脚本后的发送范围和确认命令"],
  "/approval review status auto handoff": ["正式审查：附派活背景", "预览附上其他会话派来的任务背景后的发送范围和确认命令"],
  "/approval review status shadow long": ["影子审查：附长脚本", "预览附上单份长脚本后的发送范围和确认命令"],
  "/approval review status shadow handoff": ["影子审查：附派活背景", "预览附上其他会话派来的任务背景后的发送范围和确认命令"],
  "/approval review rules": ["查看全局硬拒绝规则", "检查规则 ID、匹配范围和适用档位"],
  "/approval review policy auto on": ["正式审查：发送偏好", "查看将发送的偏好和确认命令"],
  "/approval review policy auto off": ["正式审查：不发送偏好", "原来的发送同意随之失效，需重新确认"],
  "/approval review policy shadow on": ["影子审查：发送偏好", "查看将发送的偏好和确认命令"],
  "/approval review policy shadow off": ["影子审查：不发送偏好", "原来的发送同意随之失效，需重新确认"],
  "/approval review returns none": ["不附工具返回", "送审时省略所有工具返回"],
  "/approval review returns tiered": ["只附本机核验过的事实", "只发送核验过的操作和退出码；切换后两种审查都要重新确认"],
  "/approval review model": ["选择审查模型", "输入已配置的提供商和模型键"],
  "/approval review status shadow": ["影子审查：常规范围", "查看接收方、发送内容和确认命令"],
  "/approval review status auto": ["正式审查：常规范围", "查看接收方、发送内容和确认命令"],
  "/approval review revoke shadow": ["撤回影子审查同意", "不再向审查模型发送影子审查请求"],
  "/approval review revoke auto": ["撤回正式审查同意", "不再向审查模型发送正式审查请求"],
  "/voice on": ["开启朗读", "回复生成时自动朗读"], "/voice off": ["关闭朗读", "不再朗读回复"],
  "/voice stop": ["停止朗读", "立刻停下正在朗读的内容"], "/voice list": ["音色与设置", "查看音色，打开语音设置"],
  "/voice test": ["试听", "用当前音色朗读一句示例"],
  "/memory proposals": ["待审核的建议", "查看后台整理提出的记忆修改"],
  "/memory accept": ["接受建议", "按编号或 all 应用修改建议"], "/memory dismiss": ["丢弃建议", "按编号或 all 丢弃修改建议"],
  "/memory recent": ["近况互看", "查看个人对话和微信是否互相附上最近的聊天"],
  "/memory recent on": ["开启近况互看", "个人对话和微信互相附上最近 24 小时的聊天摘录"],
  "/memory recent off": ["关闭近况互看", "两边不再互相附上聊天摘录"],
  "/memory consolidation": ["记忆整理设置", "查看后台整理模式，打开设置"],
  "/memory consolidation off": ["关闭记忆整理", "不在后台整理记忆"],
  "/memory consolidation review": ["记忆整理：需审核", "提出修改建议，你逐条确认"],
  "/memory consolidation auto": ["记忆整理：自动同意", "记住和修订直接生效，遗忘仍等你确认"],
  "/memory consolidation now": ["马上整理一次", "在下一个空闲时刻整理新的对话"],
  "/memory wiki status": ["Wiki 状态", "查看摘要与合并模型、授权、用量和待处理会话"],
  "/memory wiki pages": ["知识库页面", "列出 Wiki 页面的编号、标题和摘要"],
  "/memory wiki show": ["查看 Wiki 页面", "填写页面编号（如 p12），查看正文和出处"],
  "/memory wiki history": ["Wiki 合并历史", "查看最近的合并，可指定条数（1–100）"],
  "/memory wiki run": ["整理一次 Wiki", "在下次空闲时生成摘要并合并知识页"],
  "/memory wiki recover --dry-run": ["预览 Wiki 遗漏", "核对缺失引用和预计合并请求，不调用模型"],
  "/memory wiki recover": ["恢复 Wiki 遗漏", "复用已有摘要，按授权调用合并模型"],
  "/memory wiki recover status": ["Wiki 恢复进度", "查看恢复编号、已恢复条数和暂停原因"],
  "/memory wiki recover resume": ["继续 Wiki 恢复", "仅重试尚未完成的部分，消耗合并额度"],
  "/memory wiki recover backup": ["备份记忆库", "在本机保存并校验完整记忆库的副本"],
  "/memory wiki recover rollback": ["回滚 Wiki 恢复", "填写 recover status 中的恢复编号"],
  "/memory wiki recover ignore": ["忽略一条待重试的引用", "填写 recover status 中的 claim ID，例如 c41"],
  "/memory wiki on": ["开启 Wiki", "允许后台整理，需配置摘要与合并模型"],
  "/memory wiki off": ["关闭 Wiki", "停止后台整理，保留已有页面"],
  "/memory wiki model digest": ["设置 Wiki 摘要模型", "填写生成会话摘要的模型键，如 provider::model"],
  "/memory wiki model merge": ["设置 Wiki 合并模型", "填写合并知识页的模型键，如 provider::model"],
  "/memory wiki allow digest": ["授权发送 Wiki 摘要请求", "填写 wiki status 中 digest 的目的地 ID"],
  "/memory wiki allow merge": ["授权发送 Wiki 合并请求", "填写 wiki status 中 merge 的目的地 ID"],
  "/memory wiki revoke": ["撤销 Wiki 全部授权", "同时撤销摘要和合并的外发授权"],
  "/memory wiki revoke digest": ["撤销 Wiki 摘要授权", "撤销生成会话摘要的外发授权"],
  "/memory wiki revoke merge": ["撤销 Wiki 合并授权", "撤销合并知识页的外发授权"],
  "/memory wiki forget": ["忘记 Wiki 页面", "填写要忘记的页面编号（如 p12）"],
  "/memory wiki undo": ["撤销 Wiki 合并", "填写 wiki history 中的合并批次编号"],
  "/memory consolidation status": ["记忆整理状态", "查看整理模式、模型和授权状态"],
  "/memory consolidation model": ["设置记忆整理模型", "填写模型键或 none 清除选择"],
  "/memory consolidation reasoning off": ["关闭整理思考", "整理记忆时关闭模型思考"],
  "/memory consolidation reasoning high": ["开启整理思考", "整理记忆时使用高强度思考"],
  "/memory consolidation allow": ["授权发送记忆整理请求", "填写记忆整理状态中的目的地 ID"],
  "/memory consolidation revoke": ["撤销记忆整理授权", "停止向当前目的地发送记忆整理请求"],
  "/memory consolidation standing-review": ["复查常驻记忆", "在下次空闲时复查常驻记忆分组"],
  "/memory core migrate": ["预览核心记忆迁移", "查看迁移计划，追加 apply 才会执行"],
  "/memory core restore": ["预览核心记忆恢复", "查看恢复计划，追加 apply 才会执行"],
  "/memory validate-core": ["校验核心记忆", "检查核心记忆文件的容量并导入外部编辑"],
  "/search auto": ["自动选择", "按内容选择来源，失败时换下一个"],
  "/search exa": ["Exa", "只用 Exa 语义搜索"],
  "/search searxng": ["SearXNG", "只用本机的 SearXNG 聚合搜索"],
  "/search deepseek": ["DeepSeek", "只用 DeepSeek 搜索接口，按次计费"],
  "/weixin status": ["微信状态", "查看微信通道"], "/weixin login": ["登录微信", "用微信扫描二维码登录"],
  "/weixin on": ["开启微信", "打开微信通道"], "/weixin off": ["关闭微信", "关掉微信通道，保留登录"],
  "/weixin logout": ["退出微信", "退出并清除登录信息"],
  "/weixin model": ["微信用的模型", "填写 /model 里的模型键，或 default 跟随默认"],
  "/weixin effort": ["微信推理强度", "填写 low / high / xhigh / max，或 default 跟随 /effort"],
  "/memory review": ["讨论记忆", "讨论记忆的依据和修改建议"],
  "/memory status": ["记忆状态", "查看当前的工作记忆和核心记忆"],
  "/memory remember": ["记住一件事", "把稳定的环境或工作信息写入 MEMORY.md"],
  "/memory remember-user": ["记住我的偏好", "把你的资料或偏好写入 USER.md"],
  "/memory working": ["更新工作记忆", "填写要更新的字段和内容"],
  "/memory inspect": ["查找记忆", "按关键词或编号查看结构化记忆"],
  "/memory timeline": ["记忆变更记录", "查看一条记忆的生效、替换和失效过程"],
  "/memory why": ["回忆说明", "查看自动回忆怎么工作，以及最近一次保留决定"],
  "/memory correct": ["更正记忆", "用新内容替换一条生效中的记忆"],
  "/memory forget": ["忘记一条记忆", "忘记一条核心或结构化记忆"],
  "/memory import-core": ["导入核心记忆", "合并在外部编辑过的核心记忆文件"],
  "/memory diagnostics": ["记忆统计", "查看记忆、Wiki、技能读取和自动审查的本机计数"],
  "/memory clear-working": ["清空工作记忆", "清空本会话的工作记忆"],
  "/learn status": ["技能学习状态", "查看技能学习的当前设置"],
  "/learn review": ["讨论技能改进", "讨论改进建议，选择要保存的修改"],
  "/learn migrate": ["导入旧总结", "导入以前自动生成的总结，保留你自己的技能"],
  "/learn history": ["技能修改记录", "查看每次修改和原因"],
  "/learn mode": ["技能学习模式", "填写 off 或 review"],
  "/browser status": ["浏览器控制状态", "只查看，不接管浏览器"],
  "/browser stop": ["释放浏览器", "交还浏览器控制，你的浏览器保持打开"],
  "/computer status": ["电脑控制状态", "查看是否可用，不打开系统设置"],
  "/computer setup": ["设置电脑控制", "只打开还缺的 macOS 隐私设置"],
  "/computer stop": ["停止电脑控制", "结束本机的电脑控制会话"],
  "/conclave config": ["专家研究设置", "查看当前配置"],
  "/conclave config chairperson": ["主持人模型", "填写主持人使用的模型"],
  "/conclave config expert_list": ["指定专家", "填写专家名，用逗号分隔"],
  "/conclave config sources": ["每位专家的来源数", "填写上限，1–20"],
  "/conclave config max_tokens": ["主持人输出上限", "填写最大 token 数，256–8192"],
  "/conclave config discussion": ["交叉讨论", "填写 on 或 off"],
  "/conclave config reset": ["恢复默认设置", "恢复专家研究的默认配置"],
  "/session delete": ["删除会话", "填写要删除的已保存会话"],
  "/session rename": ["重命名会话", "填写会话和新名字"],
  "/session export": ["导出会话", "把会话导出为 Markdown"],
  "/timeline on": ["显示消息时间", "显示时间和时间线"], "/timeline off": ["隐藏消息时间", "只隐藏显示，模型仍知道时间"],
  "/diagnostics context": ["上下文构成", "查看 token 构成和提示缓存"],
  "/diagnostics startup": ["启动耗时", "查看启动各阶段的用时"],
  "/diagnostics mcp": ["MCP 状态", "查看各 MCP 服务器是否就绪"],
  "/diagnostics tasks": ["任务与进程", "查看持久任务和保留的进程"],
  "/diagnostics json": ["完整快照", "输出机器可读的完整状态"],
  "/maintenance preview": ["预览清理", "列出可清理的内容，不改动文件"],
  "/maintenance apply": ["执行清理", "删除过期的生成文件"],
  "/maintenance checkpoint": ["整理数据库日志", "只合并本项目 SQLite 的 WAL 文件"],
  "/vision-tiles on": ["开启分块", "大图自动分块，保留细节"],
  "/vision-tiles off": ["关闭分块", "直接发送原图，DeepSeek 可能会缩小"],
  "/vision-tiles status": ["分块状态", "查看已保存的设置和当前状态"],
  "/context-index on": ["开启历史建议", "从会话历史和已缓存的活动里给建议"],
  "/context-index off": ["关闭历史建议", "不主动给出历史建议"],
  "/context-index session": ["只用会话历史", "只从会话历史里给建议"],
  "/context-index all": ["会话和活动", "从会话历史和已缓存的活动里给建议"],
  "/context-index status": ["历史建议状态", "查看已保存的设置和当前模式"],
  "/context-index why": ["最近一次建议的原因", "查看最近一次为什么给出或不给建议"],
  "/agents cc on": ["启用 Claude Code", "任务说明和项目代码会由它发给 Anthropic，用你自己的额度"],
  "/agents cc off": ["停用 Claude Code", "不再派新活，正在做的不受影响"],
  "/agents cc model": ["Claude Code 的模型", "填写它自己的模型名，例如 opus"],
  "/agents antigravity on": ["启用 Antigravity", "任务说明和项目代码会由它发给 Google，用你自己的额度"],
  "/agents antigravity off": ["停用 Antigravity", "不再派新活，正在做的不受影响"],
  "/agents antigravity model": ["Antigravity 的模型", "填写 agy models 列出的名字；填 default 就用它自己设置的模型"],
  "/agents codex on": ["启用 Codex", "任务和代码发给 OpenAI，使用你的额度。派活时忽略个人和项目 .rules 中的放行和禁止规则。"],
  "/agents codex off": ["停用 Codex", "不再派新活，正在做的不受影响"],
  "/agents codex model": ["Codex 的模型", "填写 Codex 模型名，填 default 就沿用命令行设置"],
  "/guidance status": ["规则状态", "查看当前对话已应用的规则"],
  "/guidance refresh --now": ["立即应用规则", "对话空闲时，把已保存的修改应用到当前对话"],
  "/jobs list": ["任务列表", "查看已保存的定时任务"],
  "/jobs followups status": ["主动帮助状态", "查看个人跟进和主动帮助设置"],
  "/jobs followups now": ["立即检查一次", "检查新消息和到期的主动帮助"],
  "/jobs followups assistance": ["主动程度", "填写 off / low / active / high"],
  "/jobs followups assistance-web": ["主动帮助：公开检索", "填写 on 或 off"],
  "/jobs followups assistance-projects": ["主动帮助：本机项目资料", "是否允许参考，填写 on 或 off"],
  "/jobs followups executor": ["后台执行模型", "跟进和主动帮助共用，default 跟随主模型"],
  "/jobs followups executor-allow": ["授权执行模型", "允许接收所选材料，需填写目的地 ID"],
  "/jobs followups executor-revoke": ["撤销执行模型授权", "不再向执行模型发送材料"],
  "/jobs inbox": ["本机收件箱", "查看任务结果和送达记录"],
  "/jobs history": ["执行记录", "查看执行结果和错过的时段"],
  "/jobs transcripts": ["后台任务过程", "查看占用空间，用 --delete-run 或 --delete-group 删除"],
  "/jobs continue": ["接着后台任务聊", "把一次后台任务的过程复制成新对话"],
};

/** Sets of related actions offered as one row, listed once the draft reaches into them. */
const optionGroups: Record<string, [string, string]> = {
  "/approval review": ["审查设置", "审查模型、发送给它的内容和全局硬拒绝"],
  "/approval review status": ["发送内容与同意", "查看会发送什么，取得确认命令"],
  "/approval review policy": ["是否发送审查偏好", "两种审查分别设置"],
  "/approval review returns": ["是否附上工具返回", "两种审查共用"],
  "/approval review revoke": ["撤回发送同意", "两种审查分别撤回"],
  "/approval shadow": ["影子审查", "只在后台记录审查模型的判断，不影响审批"],
};

export function commandNames(modes: CommandMode[]): Record<string, string> {
  return { ...names, ...Object.fromEntries(modes.map(mode => [mode.command.slice(1), `${mode.label}模式`])) };
}
function modeActionHelp(action: string, mode: CommandMode): [string, string] | undefined {
  const actions: Record<string, [string, string]> = {
    enter: [`进入${mode.label}`, `继续最近的${mode.label}会话；没有历史时新建`],
    new: [`新建${mode.label}会话`, "另开一段独立对话，已有会话仍然保留"],
    leave: ["返回通用", "离开当前模式，恢复先前的通用工作上下文"],
    status: ["查看模式状态", "显示当前模式与会话信息"],
    sessions: ["历史会话", `浏览并继续已保存的${mode.label}会话`],
    list: ["历史会话", `浏览并继续已保存的${mode.label}会话`],
    sip: ["小酌一口", "喝一口当前饮品，更新酒杯状态"],
    undo: ["撤销对话轮次", "默认撤销最近一轮问答，可指定 1–50 轮"],
    retry: ["重试回复", "移除上一轮回复，重新发送上一次请求"],
    output: ["回复呈现方式", "选择整段呈现或边生成边显示"],
    "output atomic": ["整段呈现", "回复验证后，文字和酒杯状态一起更新"],
    "output stream": ["流式呈现", "文字立即显示，场景工具完成后更新状态"],
    "output status": ["查看呈现方式", "显示当前保存的酒吧输出设置"],
  };
  return actions[action];
}

/** Keep registered commands authoritative; remove TUI-only back-navigation rows. */
export function describeCommands(catalog: CommandDescription[], modes: CommandMode[]): CommandDescription[] {
  return catalog.map(command => {
    const mode = modes.find(mode => mode.command === command.command);
    return { ...command, description: mode?.description || descriptions[command.command.slice(1)] || command.description,
      options: command.options.filter(option => option.completion.trim() !== command.command).map(option => {
        const action = option.completion.trim().slice(command.command.length + 1);
        const translated = mode && modeActionHelp(action, mode) || optionHelp[option.completion.trim()];
        return translated ? { ...option, description: translated[1] } : option;
      }) };
  });
}

/** Mode history is GUI navigation, including /bar sessions (a TUI submenu). */
export function modeSessionTarget(value: string, modes: CommandMode[]): string | undefined {
  return modes.find(mode => value.trim() === `${mode.command} sessions` || value.trim() === `${mode.command} list`)?.mode;
}

export function commandUsage(value: string, modes: CommandMode[]): string | undefined {
  const root = value.trim().split(/\s+/)[0];
  const mode = modes.find(mode => mode.command === root);
  if (mode) return `${root} new · ${root} leave · ${root} <会话名>`;
  return usage[root];
}

export function suggestCommands(catalog: CommandDescription[], draft: string, modes: CommandMode[], currentMode: string): CommandSuggestion[] {
  if (!draft.startsWith("/") || /[\r\n]/.test(draft)) return [];
  if (/^\/mode(?:\s|$)/i.test(draft)) return [];
  const labels = commandNames(modes);
  const activeMode = modes.find(mode => mode.mode === currentMode);
  const modeHint = (root: string) => activeMode && modes.some(mode => mode.command === root && mode !== activeMode)
    ? `先执行 ${activeMode.command} leave 返回通用模式` : undefined;
  const roots = catalog.map(command => ({ value: command.command, label: labels[command.command.slice(1)] || command.command,
    description: command.description, more: command.options.length > 0, hint: modeHint(command.command) }));
  const options = (command: CommandDescription): CommandSuggestion[] => command.options.map(option => {
    const value = option.completion.trim();
    const mode = modes.find(mode => mode.command === command.command);
    const action = value.slice(command.command.length + 1);
    const translated = mode && modeActionHelp(action, mode) || optionHelp[value];
    return { value, label: translated?.[0] || option.command, description: option.description,
      ...(value === "/agents codex on" ? { notice: true } : {}),
      // A standalone action may also have narrower variants, such as "wiki revoke digest".
      more: option.argsRequired ?? ((command.command === "/sandbox" && option.completion.endsWith(" "))
        || command.options.some(other => other.completion.trim().startsWith(`${value} `))),
      hint: modeHint(command.command) };
  });
  const text = draft.toLowerCase();
  const root = catalog.find(command => command.command === text.split(/\s+/)[0]);
  if (root) {
    const query = text.slice(root.command.length).trim();
    const matches = (item: CommandSuggestion) => !!query && `${item.label} ${item.description}`.toLowerCase().includes(query);
    const rows = new Map<string, CommandSuggestion>();
    for (const option of options(root)) {
      const closed = Object.keys(optionGroups).filter(path => option.value.startsWith(`${path} `) && !text.startsWith(`${path} `));
      const groups = closed.map(value => ({ value, label: optionGroups[value][0], description: optionGroups[value][1], more: true }));
      const typed = option.value.toLowerCase().startsWith(text);
      const offered = typed ? groups[0] ?? option : groups.find(matches) ?? (matches(option) ? option : undefined);
      if (offered) rows.set(offered.value, offered);
    }
    const children = [...rows.values()];
    return draft === root.command ? [roots.find(item => item.value === root.command)!, ...children] : children;
  }
  const query = text.slice(1).trim();
  if (query) return roots.filter(item => `${item.value.slice(1)} ${item.label} ${item.description}`.toLowerCase().includes(query));
  const current = catalog.find(command => command.command === activeMode?.command);
  const priority = ["leave", "new", "sessions", "list", "sip", "undo", "retry", "status"];
  const currentOptions = current ? options(current).sort((a, b) => {
    const rank = (item: CommandSuggestion) => { const n = priority.indexOf(item.value.slice(current.command.length + 1)); return n < 0 ? priority.length : n; };
    return rank(a) - rank(b);
  }) : [];
  const common = ["/model", "/permissions", "/session", ...modes.map(mode => mode.command), "/changes", "/compress", "/theme", "/help"];
  return [...currentOptions, ...roots.sort((a, b) => {
    const rank = (item: CommandSuggestion) => { const n = common.indexOf(item.value); return n < 0 ? common.length : n; };
    return rank(a) - rank(b);
  })];
}
