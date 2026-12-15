# 工具执行与文件访问

[首页](../../README.zh-CN.md) · [文档导航](README.md) · [English](../execution.md)

[Minimal 模式的 Bash 环境](#minimal-bash-environment) · [主机文件访问](#host-filesystem-access) · [工具策略与追踪](#tool-policy-and-tracing)

配置工具运行位置、文件访问范围及审批方式。

## 子代理

`delegate_task` 派出子代理，一个或一批（`tasks`）。每个子代理在对话里有名字，用 `name` 指定或自动生成（`explorer-1`、`worker-2`），
并在整段对话里一直保留：汇报后空闲等待，不占内存也不占名额；`delegate_send(to=<名字>, message=...)` 给它新任务，它从保存的对话接着做，
之前的请求原样成为下一次请求的开头。发给正在工作的子代理的消息，会在它下一步之前送到。
上一步结果未知（比如写到一半被打断）的子代理不会被消息唤起，`recover=true` 让它只读恢复。
`delegate_cancel` 停下它当前的工作，`close=true` 让它在本对话里结束；`delegate_list` 列出全部子代理，`delegate_wait` 等汇报或消息（指定 `subagents` 时只等这些子代理的汇报，任何子代理写来的消息照样送到，其他汇报留待正常送达）。后端重启后也能按名字关闭子代理，不会为此再运行它。
同一会话后面的回合可以继续使用前面回合派出的子代理。

子代理用 `delegate_send(to="parent")` 写给父 agent，消息在父 agent 的两步之间进入它的对话，正在等待的父 agent 也会被唤醒。
同一 `group` 的子代理可以按名字互发消息；没有 group 的只能写给父 agent。子代理只在工作时读消息。
`isolation=worktree` 的 worker 在多次任务之间保留自己的 worktree（`.astra/delegate-worktrees/<id>`）：
有本地文件或独有提交时保留目录。工作树干净、提交已在本地分支或标签上时可以回收。桌面子代理卡会记录目录、分支或分离 HEAD、提交，以及可用的恢复引用。要在新目录打开保存的提交，在仓库里运行 `git worktree add --detach <新目录> <恢复引用>`。未提交的文件留在保留的目录里。

子 agent 没有回合上限。模型不再调用工具而直接回答、被停止、或时间用完时，一次运行才结束（`timeout` 默认 1800 秒、最多 14400 秒，每个任务分别计，从拿到执行名额起计）。同时最多运行 16 个（`ASTRA_DELEGATE_CONCURRENCY`）。
子 agent 的历史和主 agent 一样压缩。在 Work 会话里，父 agent 一轮结束时不再等后台子代理，见[后台工作结束时](session-lifecycle.md#后台工作结束时)。

早期版本的 Agent Team（`team`、`team_spawn`、`team_send`、`team_wait`、`team_inbox`、`team_task`、`team_restart`）和 `delegate_poll` 已并入以上工具。
工具清单里已有它们的旧对话仍能调用；新对话不再提供。

成员的 `lifecycle` 记录退出原因、实际限额、最近待机起点与截止值，以及单调时钟的活跃/待机时长和实际经过的时间。
`observed_at` 标识诊断快照时间，运行和待机期间在状态切换时保存。主机睡眠可能让实际时间继续经过，而单调时钟暂停。
异常恢复后的 `recovered_at` 是发现时间，计时保留最后一次持久记录，不推测实际死亡时间。清理进程日志不会删除这些诊断。
没有保存对话的子代理从执行记录的有限检查点重新开始（`delegate_send` 加 `recover=true`）。

## Shell 结果与完整输出

主机 `execute_shell`（包括 WSL）使用开启 `pipefail` 的 Bash，`pytest | tail -n 30` 仍会保留测试失败的管道退出码。
需要末条命令决定管道状态时，可显式执行 `set +o pipefail`。不启用 `errexit`；Docker 和 Minimal 持久 Bash 的 Shell 选项保持各自配置。

进程回执提供 `output_reader`，其中含 `process_read`（子代理为 `delegate_read`）及可直接调用的参数。
前台输出被截断时也保留进程读取句柄，无需为了读日志扩大文件工具的允许目录。

前台运行到达沙箱时限被停止时，会返回停止前已写出的内容并标为部分结果，同时说明如何在不受该时限约束的方式下重跑。因到达时限、`process_cancel` 或停止当前轮而被停止的运行，会连同它启动的进程一起停止（macOS 和 Linux 上是它的进程组，Windows 上是进程树）；自行转到别的会话的进程够不到，超时结果会注明是否还有这样的进程占着输出。Minimal 模式的 `bash` 命令超时时返回已打印的内容，shell 会被重置（取消 `bash` 调用时也一样），下一次结果会说明这一点。失败文本超过内联上限时（例如一次失败的测试运行）只保留开头和结尾，全文另存，路径写在结果里。

<a id="minimal-bash-environment"></a>

## Minimal 模式的 Bash 环境

Minimal Mode 的 `bash` 工具保留一个持久交互式 Shell，工作目录和导出的变量会跨调用保留。Windows 使用 WSL Bash，macOS/Linux 使用原生 Bash，并报告中性的 `posix` 环境。

每条命令默认超时 300 秒。跨平台配置 `ASTRA_PERSISTENT_BASH_TIMEOUT` 优先；只有未设置它时才读取旧 `ASTRA_WSL_PERSISTENT_TIMEOUT`。后者虽然名称含 WSL，仍兼容 WSL 和原生主机。

<a id="host-filesystem-access"></a>

## 主机文件访问

用 `/sandbox` 查看 Python 和 Shell 在哪里运行。macOS 可用 `/sandbox native` 选择 Seatbelt，Linux 和 Windows（WSL2）可用同一命令选择 bubblewrap。`/sandbox on` 要求使用 Docker，`/sandbox off` 选择受保护的主机执行。设置立即生效并保存到 `.astra/settings.json`，启动时优先于 `SANDBOX_DOCKER`。

**macOS、Linux 和 Windows 的 Native 离线执行**

在项目目录运行 `/sandbox native`。Astra 会检查工作区，并在执行代码前验证隔离规则。切换失败时保持原选择。已保存的 Native 无法通过检查时，聊天仍可用，代码执行会报错。用 `/sandbox status` 确认状态。没有已保存的选择时也可设置 `SANDBOX_DOCKER=native`，自动模式不会主动选择 Native。

- macOS 通过 `/usr/bin/sandbox-exec` 验证 Seatbelt，并核对 launchd 任务归属。禁止直接联网，包括本机回环连接。
- Linux 需要普通用户账户、允许用户命名空间的系统、支持 pidfd 的内核、`libseccomp.so.2` 和系统管理的 `/usr/bin/bwrap`。后者需支持 `--bind-fd`、`--ro-bind-fd` 和 `--disable-userns`。Debian 对应的软件包是 `bubblewrap` 和 `libseccomp2`。每次调用都有独立的回环接口，同一次调用内的进程可以互连，无法访问宿主机监听端口或外网。验证失败时可根据报错排查或选择 Docker。
- 如果 Ubuntu 在验证时拒绝设置回环接口，可请管理员确认是否启用了发行版提供的 `bwrap-userns-restrict` AppArmor 配置，也可用 `/sandbox on` 选择 Docker。
- Windows 端请从 Windows 启动 Astra，建议选用独立的 WSL2 发行版。除了上述 Linux 条件，还需要 Bash、Git、util-linux、`/usr/bin/python3` 和 `wslpath`。默认 Linux 用户须为普通账户。在该发行版 `/etc/wsl.conf` 的 `[interop]` 节设置 `enabled=false`，保存工作后重启该发行版。这会影响其中的其他程序。Astra 会核验运行中的内核和互操作隔离情况，不会代改系统配置。
- 用 `wsl --list --verbose` 查看发行版名称和版本。在 Astra 的 `settings.json` 里用 `native_wsl_distro` 为 Native 单独指定发行版。未设置时依次使用 `AGENT_WSL_DISTRO` 和 WSL 默认发行版。可打开本地盘符目录或同一发行版下的 `\\wsl.localhost\发行版名\…` 目录。用 `/sandbox status` 查看映射后的 Linux 路径，Python 和 Bash 都使用 Linux 路径。Shell 的 `auto` 和 `wsl` 均在所选发行版内执行。拒绝 WSL1、Windows 命令和跨发行版项目路径。
- Python 和 Shell 直接使用项目目录，普通项目文件的改动立即保留。子进程使用临时主目录、缓存和受限的工具搜索路径。
- 请选择 Astra 私有数据目录之外的项目。用户主目录、系统目录和 `ASTRA_HOME` 内的个人对话工作区不能作为 Native 项目。现有的 Astra 状态、项目根目录的 `.env`、Git 元数据和指令文件受额外保护。普通项目文件仍可读取，请将无关密钥放在项目之外。
- 后台任务也受执行超时限制，输出和监督记录保存在项目外的私有目录。切换模式不改变已启动任务的执行环境，停止任务会回收它的子进程。
- 请使用 `execute_python` 或 `execute_shell`。持久 Bash、极简模式、`run_code` 和独立工作树委派需要切换执行方式。文件工具、浏览器和其他集成沿用各自的规则。

**Docker 与自动选择**

指定 Docker 后，即使 Docker 不可用，仍可正常聊天。代码执行会报错，沙箱不会改在本机运行，也不会自动重放失败的请求。Docker 恢复后可重新发起请求。

没有已保存的选择时，`SANDBOX_DOCKER=true` 指定 Docker，`false` 指定本机。默认的 `auto` 模式下，交互端在 Windows 使用本机，在 macOS 和 Linux 先探测 Docker，探测失败时可能选择本机。[API](integrations.md#optional-openai-compatible-api) 的自动模式在所有平台上均要求 Docker。主机执行仍有超时、输出限额和危险命令检查。

`read_file`、`search_files`、`write_file`、`edit_file` 使用单独的主机文件策略，可访问明确允许的 Windows 盘符和 WSL UNC 路径，无需将这些路径暴露给任意沙箱命令。

当前工作区始终可读写。将 `config/filesystem.example.json` 复制为 `.astra/filesystem.json`，把 `shared-files` 换成实际要开放的主机路径。额外根目录设为 `ro` 或 `rw`，外部目录通常保持只读。`AGENT_FILESYSTEM_CONFIG` 可指定另一份策略文件。

默认 Docker 镜像为精简的 `python:3.12-slim`。需要项目依赖或 `pytest` 的 Minimal `run_code` 检查可构建并启用开发镜像。

Windows：

```powershell
.\scripts\build-sandbox-image.ps1
$env:ASTRA_DOCKER_IMAGE = "astra-sandbox:agent-system-dev"
```

macOS/Linux：

```bash
./scripts/build-sandbox-image.sh
export ASTRA_DOCKER_IMAGE=astra-sandbox:agent-system-dev
```

开发镜像包含 `pyproject.toml` 的基础依赖、`mcp`、`server`、`tracing`、`dev` 扩展，以及 Git、ripgrep 和 curl。不提供 Docker CLI、Node.js/npm 命令、浏览器或 GUI；Pyright 单独使用 Python 包提供的私有 Node 运行时，TUI 检查仍在主机执行。包含 curl 不代表开放网络，容器默认仍使用 `--network none`。

根目录 `.dockerignore` 仅让沙箱 Dockerfile 和依赖文件进入构建上下文，配置、状态、环境和无关源码不会传给 Docker。镜像首次构建需要联网；运行容器时，除非明确配置，否则仍断网。源码挂载在 `/workspace`，检查使用当前工作树，不是烘焙进镜像的旧副本。镜像设置也可写入 `.env`。

Windows 文件根目录示例：

```json
{
  "roots": [
    {"path": "D:\\shared", "mode": "ro"},
    {"path": "\\\\wsl.localhost\\Ubuntu\\home\\user", "mode": "ro"}
  ]
}
```

macOS 示例：

```json
{
  "roots": [
    {"path": "/Users/your-name/shared-files", "mode": "ro"}
  ]
}
```

`.astra/channels.json` 的 `send_file_roots` 遵循同样原则，例如 Windows 的 `D:\\allowed\\outputs` 或 macOS 的 `/Users/your-name/allowed/outputs`。仓库示例使用可移植的相对目录 `outputs`。

配置范围之外的路径会被拒绝，文件工具不会写入或编辑只读根目录。

<a id="tool-policy-and-tracing"></a>

## 工具策略与追踪

`AGENT_TOOL_POLICY` 支持 `permissive`、`safe` 和 `locked`。在 safe/locked 模式下，可用 `/permissions allow <tool-name>` 为当前进程批准被拒绝的工具。

- `TOOL_MAX_INLINE_CHARS=12000` 是工具文字输出的内联长度。不超过它两倍、也不超过 `TOOL_MAX_FRESH_RESULT_CHARS` 的输出完整留在对话里。更长的输出完整保存到 `TOOL_RESULT_DIR`，持久历史中只留一份内联长度的首尾预览；紧接着的一次模型迭代最多能看到其中 `TOOL_MAX_FRESH_RESULT_CHARS=100000` 字符的完整内容，之后回到预览。回到预览会改写已经发出的消息，而被改写的消息之后的全部内容，服务商都要按未缓存价格重读；不到内联长度两倍的输出，预览省下的抵不上这次重读。工具自带上限时规则相同。base64/data URL 等不透明载荷不会作为大段文字内联。
- 使用中的对话里，旧工具结果保持读到时的样子：模型请求要么带完整结果，要么带历史里保留的预览。清理任何一条都会改写已经发出的消息，有提示词缓存的 provider 会把第一条被改动的消息之后的内容全部按未命中价格重读。实测到 2026-11-13 为止，DeepSeek Flash 未命中缓存的输入有 44% 来自清理，Claude Code 将近三分之一；每清掉约 2k token，就要重读约 2.1 万。长对话只靠历史压缩变短，即用摘要替换较早的部分。超过阈值而摘要又无法缩短时，才把已被取代的运行时快照和记忆快照（留着只为保持缓存前缀不变）撤掉，作为最后手段；对话本身不动。一轮的第一个请求在模型的压缩线压缩。一轮之内的请求，如果摘要能拿掉压缩线的四分之一以上（按压缩器的切分计划估算，不实际写摘要），也在压缩线压缩：拿掉的部分之后每个请求都不用再读。拿掉得更少时，要等对话超过压缩线三分之一才压缩，且不超过模型窗口在留出回答空间后能容纳的大小，这样历史已经摘要过的一轮长任务不会每碰到压缩线就改写一次；下一轮在压缩线压缩。缓存时效已知的 provider（Claude Code 是一小时）在缓存已经过期后的请求也在压缩线压缩，这时改写不再多花钱。子代理的对话为了装进更小的预算而重建时，没有缓存可保：那里先删掉已完成的读取步骤、清理旧的读取结果，从最早的开始，直到不超过 `TOOL_RESULT_PROMPT_BUDGET_CHARS=24000` 字符，保留最近的 `TOOL_RESULT_KEEP_RECENT=5` 条。
- 闲置压缩：Claude Code 对话在缓存过期前先写好摘要，缓存过期后再回来时对话就短了。后端在两轮之间检查桌面的对话和各个聊天的对话。一段对话的上一轮已经结束、且 54 分钟（`ASTRA_IDLE_COMPACT_AFTER_SECONDS=3240`）没有请求读过它的缓存时，如果压缩器的切分计划显示摘要能拿掉至少 `ASTRA_IDLE_COMPACT_MIN_GAIN=10000` 个 token（已扣除摘要本身的预算），就为它写一份检查点摘要：摘要请求要读一遍整段对话、再写出摘要，一小时内就回来的话就白写了。设置了 `ASTRA_IDLE_COMPACT_MIN_TOKENS` 时，还要求上一次请求不少于这个大小。摘要请求和历史压缩一样原样重放上一次请求，让 CLI 从缓存里读；绝不改用整段转写，那样要整段原价重读。上一次请求之后换过模型就不写。摘要放在历史旁边，历史本身不变；这次请求又让缓存多留一小时。下一轮只有在距最后一次读缓存的请求（摘要请求也算）一小时或更久之后开始、并且历史开头仍是被摘要的那部分时才用摘要：摘要替换那部分，其余逐字保留。否则丢掉摘要，对话完整继续。每次停顿只写一份。摘要连同它的请求读缓存的时间一起存进会话，重启后下一轮照同样的规则判断。打开对话时按写入时的样子还原（由几段文字组成的消息，比如文字加附图的文件名，保持原样），所以重启后历史和下一次请求与缓存所对应的完全一致。对话安静不到 54 分钟就重启的，不会写摘要：新进程没有上一次请求可以重放，重放一旦没命中缓存，花的比摘要省下的还多。写摘要期间开始的新一轮会打断它（模型客户端可能只有一个请求槽），十分钟没返回就放弃。如果 CLI 无法按轮次并带 Astra 的缓存断点接收这次请求，就根本不发送。只有模型窗口在留出回答的空间后还装得下时才发送：大小按 provider 报告的上一次请求加上新增部分计算，可以超过压缩线。因为这些原因没写成摘要时，后端日志里会有一条警告说明原因。写成的摘要在请求它的那一刻就算读过一次缓存。每份摘要的结果都记在后端日志里，以 `idle compaction: summary` 开头：没写成的是 `not written`，被取消的是带原因的 `cancelled`；写成的有一个 id（随摘要一起保存，重启后不变），先记 `ready` 和所属会话，之后在同一个 id 下记 `used`（前后的消息数和 token 数）或带原因的 `dropped`。摘要一旦留下就算写成，即使保存时这次尝试被打断也一样。因为缓存还在而丢掉的摘要会注明缓存是摘要请求续上的（上一轮在一小时或更久之前），还是上一轮留下的，这样就能拿摘要的花费和它省下的比一比。`ASTRA_IDLE_COMPACT_MIN_TOKENS=off`（或 `0`）关闭此功能，关闭前写好的摘要在那段对话的下一轮丢掉，不再使用。文本 CLI 和定时检查不参与。
- `TOOL_FAILURE_THRESHOLD=3` 在等价错误连续出现后打开单工具熔断，并禁用工具做最后一次综合回答。
- `PROMPT_CACHE_STABLE_TOOLS=1` 在工作会话中保持一份稳定的模型工具清单；预算和熔断仍在执行阶段检查，不在 ReAct 迭代间删除 schema。
- `ASTRA_TOOL_DISCLOSURE=deferred`（默认）时只发一小组常驻工具（`agent/runtime/tools/disclosure.py` 里的 `CORE_TOOLS`，个别对话类型再加几个）和 `tool_search`、`call_tool`；设为 `full` 则照旧发全部默认工具。其余工具照常注册、照常执行：`tool_search` 按功能族列出它们，并把完整定义作为结果返回；`call_tool` 再以工具本名运行它，审批、重复调用保护、事件和界面看到的都是这个工具。本对话里没拿到定义就调用的工具不会运行，结果里会把定义交给模型。一段对话的工具清单始终不变（见 specs/tool-disclosure.md）。
- 设为 `PROMPT_CACHE_STABLE_TOOLS=0` 后，可用 `TOOL_PROGRESSIVE_EXPOSURE=1` 恢复旧核心/相关工具组及 `activate_tool_group`，以缩小首次未缓存提示，但会增加前缀缓存失效。
- `AGENT_TOOL_EXPOSE` 和 `AGENT_TOOL_HIDE` 接受逗号分隔的工具名。前者把默认不开放的工具加入清单：`conclave`（不开放也能用 `/conclave` 命令）、`notebook_execute`、`skills_list`（提示中的 `<available-skills>` 已列出技能）、`project_verifier_init`、`git_pull`、`git_reset`、`git_revert`、`extract_url` 和 `browser_extract`（读网页用 `fetch_url` 和 `web_extract`，渲染页面用浏览器工具）以及 `search_status`；后者从清单中去掉默认工具。同一工具同时出现在两者中时保持隐藏。明确列出这些工具的模式和工作流仍可使用它们。
- `AGENT_MAX_REACT_ITERATIONS=50` 为整轮设置粗粒度上限；`0` 表示无固定次数上限，重复调用、熔断、提示预算和取消检查仍有效。

`AGENT_TRACE_ENABLED=1` 启用 OpenTelemetry spans。安装 SDK 和 OTLP exporter 后，`OTEL_EXPORTER_OTLP_ENDPOINT` 指向 Phoenix 或其他兼容收集器。
