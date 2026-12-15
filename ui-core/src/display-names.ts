/** What the backend calls its tools, states and modes, as names a person reads. Both clients show
 * these; the name as the backend has it stays with whoever opens the details. */

const TOOL_NAMES: Record<string, string> = {
  read_file: "读取文件", write_file: "写入文件", write_file_chunk: "写入文件", edit_file: "编辑文件", str_replace_editor: "编辑文件",
  apply_patch: "应用补丁", begin_file_write: "开始写入文件", commit_file_write: "完成写入文件", abort_file_write: "放弃写入文件",
  stat_file: "查看文件信息", search_files: "查找文件", search_text: "搜索文本", git_diff: "查看 Git 差异",
  execute_shell: "执行 Shell 命令", bash: "执行 Shell 命令", execute_python: "执行 Python", run_code: "运行代码", notebook_execute: "运行笔记本",
  process_list: "查看后台进程", process_poll: "查看进程状态", process_read: "读取进程输出", process_cancel: "停止进程",
  search_web: "搜索网页", search_images: "搜索图片", read_search_images: "查看搜到的图片", search_status: "查看搜索状态",
  fetch_url: "读取网页", extract_url: "提取网页内容", web_extract: "提取网页内容",
  read_image: "查看图片", read_image_tiles: "分块查看图片", inspect_image_metadata: "查看图片信息",
  delegate_task: "委派子代理", delegate_send: "给子代理发消息", delegate_wait: "等待子代理", delegate_poll: "查看子代理进度",
  delegate_read: "读取子代理结果", delegate_list: "列出子代理", delegate_cancel: "停止子代理", subagents: "管理子代理",
  team: "管理小组", team_spawn: "添加小组成员", team_send: "给小组发消息", team_wait: "等待小组", team_inbox: "查看小组消息",
  team_task: "安排小组任务", team_restart: "重启小组成员", conclave: "多模型会商",
  ask_user_question: "向你提问", plan_update: "更新计划", goal: "设定目标", memory: "读写记忆", memory_forget: "忘掉一条记忆",
  memory_correct: "更正一条记忆", session_search: "搜索历史对话", activity_search: "搜索活动记录",
  hindsight_recall: "回忆", hindsight_reflect: "回顾记忆", hindsight_retain: "保存记忆",
  skill_view: "查看技能", skills_list: "列出技能", skill_manage: "管理技能", tool_search: "查找工具", call_tool: "调用工具",
  doc_create: "新建文档", doc_edit: "编辑文档", doc_write_section: "写文档章节", doc_add_section: "添加文档章节",
  doc_remove_section: "删除文档章节", doc_outline: "查看文档大纲", doc_check: "检查文档", doc_comments: "查看文档批注",
  doc_resolve_comment: "处理文档批注", doc_export: "导出文档", canvas: "编辑画布", canvas_look: "查看画布",
  context_inspect: "查看上下文", context_open: "打开上下文条目", checkpoint_list: "列出检查点", checkpoint_restore: "恢复检查点",
  current_time: "查看当前时间", calendar: "日历", mail: "邮件", jobs: "定时任务", channel_send_file: "发送文件",
  comfyui_draw: "画图", comfyui_anima_draw: "画图", comfyui_result: "取回画好的图", comfyui_status: "查看画图服务",
  comfyui_anima_status: "查看画图服务", comfyui_start: "启动画图服务", comfyui_stop: "停止画图服务",
  workflow_design_approval: "工作流设计审批", project_verifier_init: "初始化项目检查",
  browser_open: "打开网页", browser_read: "读取网页", browser_extract: "提取网页内容", browser_snapshot: "读取网页结构",
  browser_screenshot: "网页截图", browser_click: "点击网页", browser_fill: "填写网页", browser_type: "在网页输入",
  browser_select: "选择网页选项", browser_upload: "上传文件到网页", browser_wait: "等待网页", browser_tabs: "查看标签页",
  browser_close: "关闭网页", browser_connect: "连接浏览器", browser_status: "查看浏览器状态", browser_check: "检查浏览器",
  browser_handoff: "把浏览器交给你", browser_resume: "接回浏览器", browser_stop: "停止浏览器操作",
  computer_act: "操作电脑", computer_focus: "切换应用",
};
/** A tool without a name of its own is named by its family. */
const TOOL_FAMILIES: [RegExp, string][] = [
  [/^browser_/, "浏览器操作"], [/^computer_/, "电脑操作"], [/^git_/, "Git 操作"], [/^doc_/, "文档操作"], [/^canvas/, "画布操作"],
  [/^delegate_/, "子代理操作"], [/^team/, "小组操作"], [/^peer_/, "会话互通"], [/^schedule_/, "定时安排"], [/^process_/, "后台进程"],
  [/^comfyui_/, "画图服务"], [/(?:^bar_|_drink$|^set_ambiance$)/, "酒吧互动"],
];

/** A tool's name as an action, or undefined when it has none (a new tool; an MCP tool is named by its server). */
export function toolDisplayName(name: string): string | undefined {
  if (Object.hasOwn(TOOL_NAMES, name)) return TOOL_NAMES[name];
  if (name.startsWith("mcp__")) {
    const parts = name.split("__").slice(1).filter(Boolean);
    return parts.length ? `MCP · ${parts.join(" · ")}` : undefined;
  }
  return TOOL_FAMILIES.find(([pattern]) => pattern.test(name))?.[1];
}

/** The same, and the name as it came for a tool nobody has named yet. */
export function toolLabel(name: string): string {
  return toolDisplayName(name) ?? name;
}

const STOCK_APPROVAL_REASON = /^(?:Tool ')?([\w.:-]+)'?(?: \(\w+\))? requires approval(?: under \w+ policy)?$/;

/** The policy's stock sentence for "this tool needs approval". It names only the tool, its risk and the mode,
 * which an approval card already shows; a reason that says more, or is about something other than `tool`, is not one. */
export function isStockApprovalReason(reason: unknown, tool?: string): boolean {
  const named = typeof reason === "string" ? STOCK_APPROVAL_REASON.exec(reason.trim())?.[1] : undefined;
  return named !== undefined && (tool === undefined || named === tool);
}

const STATUS_NAMES: Record<string, string> = {
  running: "运行中", active: "进行中", scheduled: "已安排", completed: "已完成", idle: "待命", pending: "等待中",
  in_progress: "进行中", done: "已完成", cancelled: "已取消", canceled: "已取消", cancelling: "正在取消", failed: "失败",
  error: "出错", interrupted: "已中断", paused: "已暂停", ready: "就绪", starting: "启动中", waiting: "等待中", stopped: "已停止",
  queued: "排队中", partial: "部分完成", timed_out: "已超时", timeout: "已超时", skipped: "已跳过", denied: "已拒绝",
  expired: "已过期", closed: "已结束", connecting: "连接中", disconnected: "已断开", loading: "加载中", unknown: "未知",
  backend_stream_failed: "请求中断", backend_stream_closed: "连接已关闭",
};

/** A status word as people read it; one nobody has named is shown as it came. */
export function statusLabel(status?: string): string {
  const word = status || "";
  return Object.hasOwn(STATUS_NAMES, word) ? STATUS_NAMES[word] : word;
}

const MODE_NAMES: Record<string, string> = { work: "通用", local: "本地模式", minimal: "极简", bar: "酒吧" };

/** A conversation mode's name; a mode added later is shown by its own name. */
export function modeLabel(mode?: string): string {
  const name = mode || "";
  return Object.hasOwn(MODE_NAMES, name) ? MODE_NAMES[name] : name;
}

const SNAPSHOT_STATES: Record<string, string> = { captured: "有快照", absent: "当时不存在", uncaptured: "未取得快照" };

/** What a change snapshot holds of one side of a file. */
export function snapshotStateLabel(state?: string): string {
  const name = state || "";
  return Object.hasOwn(SNAPSHOT_STATES, name) ? SNAPSHOT_STATES[name] : name;
}

const CHANGE_STATES: Record<string, string> = { modified: "已修改", added: "新增", deleted: "已删除", unchanged: "无变化", unknown: "未确认" };

/** What a turn did to one file, where no line counts can say it. */
export function changeStateLabel(state?: string): string {
  const name = state || "";
  return Object.hasOwn(CHANGE_STATES, name) ? CHANGE_STATES[name] : name;
}

/** A line of a tool's own text with the workspace's paths made relative: it then says where in the project. */
export function relativeToWorkspace(text: string, workspace = ""): string {
  const root = workspace.length > 1 ? workspace.replace(/[\\/]+$/, "") : "";
  return root ? text.split(root + "/").join("").split(root + "\\").join("") : text;
}

/**
 * A path as a row shows it: relative to the workspace when it lies inside, with the home folder as
 * `~` otherwise, and its middle left out when it is still longer than `limit`. The whole path
 * belongs in the row's tooltip.
 */
export function shortPath(path: string, workspace = "", limit = 64): string {
  if (!path) return "";
  const slash = path.includes("\\") && !path.includes("/") ? "\\" : "/";
  const trim = (value: string) => value.length > 1 ? value.replace(/[\\/]+$/, "") : value;
  const root = trim(workspace), whole = trim(path);
  let shown = path;
  if (root && (whole === root || whole.startsWith(root + slash))) shown = whole === root ? "." : whole.slice(root.length + 1);
  else {
    const home = /^(\/Users\/[^/]+|\/home\/[^/]+|[A-Za-z]:\\Users\\[^\\]+)(?=$|[\\/])/.exec(path)?.[1];
    if (home) shown = "~" + path.slice(home.length);
  }
  if (shown.length <= limit) return shown;
  const parts = shown.split(/[\\/]/);
  const last = parts.at(-1) || "";
  if (parts.length < 3 || last.length + 4 >= limit) return "…" + shown.slice(-(limit - 1));
  let head = "";
  for (const part of parts.slice(0, -1)) {
    if ((head + part + slash).length + last.length + 2 > limit) break;
    head += part + slash;
  }
  return `${head}…${slash}${last}`;
}
