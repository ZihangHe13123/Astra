import type { CommandDescription } from "../bridge.js";

export type CommandMode = { mode: string; command: string; label: string; description: string };
export type CommandSuggestion = { value: string; label: string; description: string; more: boolean; hint?: string };

export const names: Record<string, string> = {
  image:"添加图片", bar:"酒吧", minimal:"极简模式", sip:"小酌", reset:"清空对话", compress:"压缩上下文",
  undo:"撤销对话轮次", retry:"重试回复", changes:"查看改动", think:"推理显示", model:"选择模型", effort:"推理强度", connect:"连接模型",
  persona:"选择人格", ptc:"工具形态", search:"搜索来源", tool:"工具结果", gallery:"图片画廊", doc:"文档", memory:"记忆", skills:"技能", learn:"技能学习",
  tools:"可用工具", browser:"浏览器控制", computer:"电脑控制", conclave:"专家研究", appshot:"窗口捕获", tasks:"任务", budget:"时间预算",
  resume:"恢复任务", cancel:"停止任务", goal:"目标", today:"今日任务", session:"会话管理", handoff:"交接", theme:"外观", timeline:"时间线", voice:"语音朗读",
  health:"运行健康", doctor:"诊断", diagnostics:"诊断详情", maintenance:"维护", sandbox:"沙箱", "vision-tiles":"图像分块",
  "context-index":"上下文索引", mcp:"MCP 集成", approval:"审批档位", yolo:"权限模式", permissions:"工具权限", reload:"热重载", reconnect:"重新连接",
  restart:"受控重启", wakeup:"会话提醒", peers:"会话互通", help:"帮助",
};
const descriptions: Record<string, string> = {
  image:"选择图片附件，也可输入路径和说明", sip:"喝一口当前酒吧饮品", reset:"清空当前对话的上下文", compress:"用模型摘要压缩当前上下文",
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
  approval:"选择按需审批、自动审批试用档或完全访问", yolo:"切换工具审批，也可指定 on / off / status", permissions:"打开工具审批与对话模式设置", reload:"重新加载代码、人格、技能或模型配置",
  reconnect:"重新连接已断开的会话后端", restart:"当前工作交付后受控重启后端", wakeup:"查看、取消或设置会话提醒", peers:"查看本机其他 Astra 会话和往来任务；name 可给本会话改名", help:"打开全部命令与功能",
};
const usage: Record<string, string> = {
  "/image": "/image <图片路径> [说明]", "/undo": "/undo [1–50]", "/tool": "/tool [编号]", "/gallery": "/gallery [编号]", "/doc": "/doc [编号] · /doc open [编号]",
  "/budget": "/budget <秒数|off>", "/resume": "/resume <任务 ID>", "/cancel": "/cancel [任务 ID]",
  "/effort": "/effort <low|high|xhigh|max>", "/ptc": "/ptc <native|code|both>", "/wakeup": "/wakeup status · /wakeup after <秒数> <提示词>",
  "/peers": "/peers · /peers name <新名字>", "/voice": "/voice on · off · stop · list · use <音色> · test [文字]",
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
  "/approval review rules": ["查看全局硬拒绝规则", "检查规则 ID、匹配范围和适用档位"],
  "/approval review policy auto on": ["正式审查发送偏好", "查看将发送的偏好并确认目的地"],
  "/approval review policy auto off": ["关闭正式审查偏好外发", "撤销原范围的外发同意"],
  "/approval review policy shadow on": ["影子审查发送偏好", "查看将发送的偏好并确认目的地"],
  "/approval review policy shadow off": ["关闭影子审查偏好外发", "撤销原范围的外发同意"],
  "/approval review returns none": ["关闭工具返回外发", "审查请求中省略所有工具返回"],
  "/approval review returns tiered": ["仅发送已核验的本地事实", "切换后需要为各用途重新确认外发范围"],
  "/approval review model": ["选择审查模型", "输入已配置的提供商和模型键"],
  "/approval review status shadow": ["影子审查外发同意", "查看实际接收方、发送字段和确认命令"],
  "/approval review status auto": ["正式审查外发同意", "查看实际接收方、发送字段和确认命令"],
  "/approval review revoke shadow": ["撤回影子审查外发同意", "停止向该目的地发送新的影子审查请求"],
  "/approval review revoke auto": ["撤回正式审查外发同意", "停止向该目的地发送新的正式审查请求"],
  "/voice on": ["开启朗读", "回复生成时自动朗读"], "/voice off": ["关闭朗读", "不再朗读回复"],
  "/voice stop": ["停止朗读", "立刻停下正在朗读的内容"], "/voice list": ["音色与设置", "查看音色，打开语音设置"],
  "/voice test": ["试听", "用当前音色朗读一句示例"],
  "/memory proposals": ["待审核的建议", "查看后台整理提出的记忆修改"],
  "/memory accept": ["接受建议", "按编号或 all 应用修改建议"], "/memory dismiss": ["丢弃建议", "按编号或 all 丢弃修改建议"],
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
      // A standalone action may also have narrower variants, such as "wiki revoke digest".
      more: option.argsRequired ?? ((command.command === "/sandbox" && option.completion.endsWith(" "))
        || command.options.some(other => other.completion.trim().startsWith(`${value} `))),
      hint: modeHint(command.command) };
  });
  const text = draft.toLowerCase();
  const root = catalog.find(command => command.command === text.split(/\s+/)[0]);
  if (root) {
    const query = text.slice(root.command.length).trim();
    const children = options(root).filter(option => option.value.toLowerCase().startsWith(text)
      || (query && `${option.label} ${option.description}`.toLowerCase().includes(query)));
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
