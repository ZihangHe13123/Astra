# 日常使用

[首页](../../README.zh-CN.md) · [文档导航](README.md) · [English](../usage.md)

[连接模型](#model-connections) · [模型时间上下文](#model-time-context) · [推理强度](#reasoning-intensity) · [结构化澄清](#structured-clarification) · [终端主题](#tui-themes) · [持久任务](#durable-tasks)

选择模型、调整终端界面，并管理正在进行的工作。

## 保留与重置对话

在工作模式下，`/reset` 会先保存当前对话，再打开新对话。即使启动时指定了 `AGENT_SESSION`，原对话仍能从历史中打开。
极简模式会清空当前极简对话。酒吧模式和可选的本地模式会在各自的模式下新开一段对话。

回复或工具执行期间，请等当前回复结束或取消后再发 `/reset` 或 `/compress`。同一后端也会拒绝切换、重载或重命名正在回复的会话。桌面端仍可打开其他对话，也可以用 `/think on` 和 `/think off` 切换思考显示。
自动摘要失败时，如果模型窗口仍能容纳请求、工具定义和预留的回复空间，Astra 会保留历史继续请求。模型窗口未知时沿用配置的预算。

## 对话式命令

以下命令进入普通模型对话，读取的证据会留在会话里，方便继续追问、纠正或选择下一步：

| 命令 | 行为 |
| --- | --- |
| `/learn review [技能名]` | 先只读审查，再按用户选择修改与验证。 |
| `/doctor [分类或症状]` | 解释当前诊断证据，提出检查或修复方案。 |
| `/diagnostics [分类]` | 解释当前运行时快照。 |
| `/conclave <问题>` | 调用现有研究工具，随后继续讨论结果。 |
| `/skills create [名称] [描述]` | 先起草完整的用户技能，再决定保存。 |
| `/memory review [查询]` | 检查记忆原文、标识和来源，再处理选定的纠正。 |
| `/handoff [说明]` | 整理并保存脱敏交接文档，可继续要求修改。 |

审查、技能起草、记忆整理和诊断的首轮保持只读；建议输出完成后，再回复选择修改或实测范围。整理后的交接文档使用独立文件名，避免退出时的自动快照覆盖它。这些命令需要在工作会话中连接模型。

直接查看报告可用 `/doctor --raw [分类]`、`/diagnostics --raw [分类]`、`/diagnostics json`、`/handoff --raw [说明]`。`/skills create --template <名称> <描述>` 保留空模板创建。状态、配置、历史、撤销和取消命令仍直接执行。

`/diagnostics --raw startup` 对比启动时和当前磁盘上的 Python 源码，覆盖 `agent/runtime`、`agent/cli` 和 `agent/sandbox`，并单独显示沙箱源码是否变化。查看沙箱状态请用 `/doctor --raw sandbox`。

<a id="model-connections"></a>

## 编辑反馈和技能体检

在已信任的工作区，Astra 编辑 Python 或 TypeScript 文件后，会用已安装的 Pyright 或 TypeScript
语言服务器检查改动。下一步模型请求会看到新增类型错误的文件、行列和错误码。检查器使用项目配置，
在内存中比较文件版本。等待期间再次修改文件会使旧结果失效。单文件上限为 256 KiB，每次检查最多
等待 10 秒。检查器缺失或超时时，写入回执仍然有效。可用 `ASTRA_EDIT_DIAGNOSTICS=off` 关闭。

- `/skills health [技能名]` 在本地列出读取次数、最近读取时间、待修订标记和失效的相对引用。
  显式标注的工具名也会与当前工具注册表核对。旧任务记录中能对应到当前技能的成功读取会计入统计。
- `/skills flag 技能名 具体问题` 记录待修订项，`/skills resolve 技能名 问题编号` 关闭它。
- `/learn review` 优先检查有标记或引用问题的自动学习技能。同等条件下，常用的排在前面。
  每批保留审查进度，修改由你选择。低频技能会保留在目录里。

## 连接模型

输入 `/connect`，依次选择提供商、API 线路，再输入 API Key 或选择已有环境变量。Astra 会读取该端点的模型列表，然后打开可搜索的模型菜单。首次设置不需要先配置默认模型的 Key。连接成功只保存提供商；选定模型后，才会保存为下次启动的默认模型。

```text
/connect
/model
/model deepseek::deepseek-flash
/doctor
```

在 `/model` 中按 Enter 进入已连接的提供商，输入文字筛选模型。第一层还显示最近使用的模型。提供商子菜单有 **Refresh model list**（刷新）和 **Back to providers**（返回）。需要使用未列出的模型时，在 `provider::` 后输入完整 ID，选择 **Use model ID**。

只查询当前打开的提供商；缓存有效期为一小时，也可手动刷新，没有后台定时轮询。条目分别标注 `live`（实时）、`cache`（缓存）、`stale-cache`（查询失败后的旧缓存）、`preset`（预设）或手填模型。失败原因会与缓存/预设一起显示；接口成功返回空列表时不拿旧列表补充；当前选择可能以 `selected` 标记继续显示。能列出模型，不代表已验证聊天权限、套餐额度或工具能力。

向导支持 DeepSeek、Qwen / 百炼、智谱、混元、OpenRouter，以及自定义 OpenAI 兼容端点。普通 API、Coding / Token Plan、不同地域分别保存，不会把套餐 Key 自动重试到普通计费 API。百炼需要业务空间地址的线路，应粘贴控制台给出的 Base URL。本地模型（含 oMLX）沿用现有发现方式；两个内置的本地预设在 `.env` 填好 `QWEN_BASE_URL` 或 `GEMMA_BASE_URL`（你的服务地址）后才会列出，其他本地服务按自定义端点连接；非兼容协议仍需要独立适配器。

内置模型参数仍在 `config/models.yaml`，本机覆盖项仍在 `.astra/models.yaml`。已知模型保留自己的参数；新模型优先使用接口返回的元数据，缺失时按保守的 32K 上下文、4K 输出预算处理，不假定视觉或推理支持。提供商有特殊限制时，可补充本机模型覆盖项。

向导中的 Key 遮蔽显示，经专用控制消息传递，只保存到 `.astra/connections/*.json`，不进入 Git 或会话历史。POSIX 文件仅所有者可读写；Windows 使用安装目录所属用户的目录权限。环境变量方式只保存变量名。模型元数据另存于 `.astra/model-cache`，按端点及凭据隔离。这些文件都属于安装状态（或 `ASTRA_HOME`），`astra update` 会保留。它们是本机私有文件，并非加密凭据库。

旧命令仍可使用：

```text
/connect my-local http://127.0.0.1:8084/v1 LLM_API_KEY
```

第三个参数是环境变量**名称**，不要填 Key 值。纯 CLI 中，`/connect` 提供编号选择和隐藏 Key 输入；`/model <provider>::` 列出该提供商的模型。

也可以改用 `.env` 配置：编辑安装目录中的 `.env`。例如，使用内置 DeepSeek 配置时，将已有的对应条目设为以下值，并填入你自己的 API Key：

```dotenv
DEEPSEEK_API_KEY=your-api-key
LLM_MODEL=deepseek-flash
LLM_BASE_URL=https://api.deepseek.com
```

<a id="chatgpt-and-claude-subscriptions"></a>

### ChatGPT 与 Claude 订阅

**ChatGPT / Codex。** 使用 ChatGPT 账号连接账号可用的 Codex 模型，无需填写 API Key 或修改 `.env`。

1. 打开一个**新终端**（Windows CMD / PowerShell、macOS 或 Linux），运行 `astra auth login`。如果 Windows 暂时找不到 `astra` 命令，可在安装目录运行 `.\astra.bat auth login`。
2. 打开终端显示的网址，输入本次生成的一次性代码，在浏览器中批准登录。
3. 等终端显示 `Signed in.` 和可用 Codex 模型数量，再运行 `astra`。
4. 在 **Astra 内部**输入 `/model`，选择 **ChatGPT / Codex**，再选择账号可用的 GPT 模型。这会保存为下次启动的默认模型。

如果已经进入 Astra，也可以输入 `/connect`，选择 **ChatGPT / Codex → Subscription**，按界面提示登录，再通过 `/model` 选模型。

- 如果 OpenAI 提示设备代码授权未启用，请在 ChatGPT 的安全设置中开启相应选项，取消旧的登录尝试后重新发起。参见 [OpenAI 设备代码授权说明](https://learn.chatgpt.com/docs/auth#preferred-device-code-authentication-beta)。
- **每台电脑都需要单独连接账号。** `astra update` 会保留当前安装的登录状态，但不会自动登录，也不会同步另一台电脑的登录状态。完成账号连接后，`/model` 才会列出 ChatGPT / Codex 的模型。
- **更新后没有 GPT 模型？** 在终端运行 `astra auth status`：若显示 `sign-in required`，运行 `astra auth login`；若显示 `signed in`，重新启动 Astra，通过 `/connect → ChatGPT / Codex` 刷新并保存连接，再打开 `/model`。

模型返回推理摘要时，Astra 会显示摘要。更多说明见[登录、推理摘要与故障排查](../codex-oauth.md)（英文）。

**Claude / Claude Code。** 通过你自己登录的官方原版 [Claude Code](https://code.claude.com/docs/en/setup) 命令行使用 Claude 订阅。Astra 每次请求模型时启动 `claude`，不会读取、保存或转发你的 Claude 登录凭证。用量按 Claude Code / Agent SDK 的速率计入你的 Claude 套餐。

1. 在终端安装命令行并用 Claude 账号登录：

   ```text
   curl -fsSL https://claude.ai/install.sh | bash
   claude auth login
   ```
2. 在 **Astra 内部**输入 `/connect`，选择 **Claude / Claude Code → Subscription**，再在 `/model` 中选择 `fable`、`opus`、`sonnet` 或 `haiku`。

Claude 通过本地桥接原生调用 Astra 的工具，桥接从不执行工具，仍由 Astra 按原有审批执行。命令行运行时不带它自己的工具、设置文件或会话记录；Astra 环境中的 `ANTHROPIC_*` 变量不会传给它，因此模型切换工具或 API Key 都不会改变请求的去向或计费方式。若 `claude` 不在 `PATH` 中，请把 `ASTRA_CLAUDE_CODE_COMMAND` 设为它的绝对路径。

<a id="deepseek-model-migration"></a>

### DeepSeek 模型迁移

内置 DeepSeek 配置使用 `deepseek-flash`（DeepSeek V4.1 Flash），支持原生图片输入和思考控制，工作代理的 `flash` / `fast` 别名也指向它。在官方 `api.deepseek.com` 端点上，已保存的 V4 Flash、Vision Exp 和临时 V4.1 名称会解析到这个配置；退休名称不再单独显示。`deepseek-v4-pro` 仍是独立可选的纯文本配置。自定义和本地端点保留各自的模型 ID；1M 上下文与 384K 输出额度保持不变。

[9 月 10 日更新公告](https://api-docs.deepseek.com/zh-cn/updates/)停用了 V4 Flash 和 Vision Exp；原定 9 月 14 日执行的 V4 Pro 重定向后来撤回，官方继续提供 `deepseek-v4-pro`，计费不变。已有 Astra 进程需重启才能加载新版适配器。

<a id="deepseek-vision-tiling"></a>

### DeepSeek 图片切块

`deepseek-flash` 可通过原始像素切块保留大型本地图片或 base64 图片的细节。此选项默认开启，修改后立即生效，并保存到 `.astra/settings.json` 的 `vision_tiles_enabled`：

```text
/vision-tiles
/vision-tiles on
/vision-tiles off
```

启用时，Astra 生成一张概览和若干无损 768 × 768 细节块，相邻块重叠 64 px。单次请求最多 32 张图片；放不下全部切块时，模型通过当前请求的切块工具选择补充区域。缓存位于 `.astra/image-cache/tiles`，并有容量清理限制。

原始像素保证仅适用于本地路径和 base64 数据。外部图片 URL 直接发送，Astra 不主动下载；小型动态 GIF 也直接发送。需要切块的动态 GIF 会返回可恢复错误，避免悄悄改为服务端缩小后的图片。`/vision-tiles off` 恢复直接发送，此时 DeepSeek 可能缩小大图并损失细节。其他模型配置不受影响。

<a id="model-time-context"></a>

## 模型时间上下文

用户消息带有仅供模型读取的时间戳，例如 `<message_time>2026-09-14T00:30:00+08:00 周一</message_time>`。周几按同一个本地日期计算；历史回放保留原日期。`AGENT_TIMEZONE` 与系统时区不同时，每条消息还会带上该时区的日期，与消息用词无关；旧消息已保存的日期按原样回放。

界面时间栏不变，输出和历史过滤器同时识别旧版 ISO 标记和新版带周几标记。现有会话无需迁移。需要精确当前时间或其他时区时，使用 `current_time`。

<a id="reasoning-intensity"></a>

## 推理强度

`/effort` 只控制推理强度，与人格、工具和输出预算分开：

```text
/effort
/effort low
/effort high
/effort xhigh
/effort max
```

默认 `high`。`xhigh` 比 `high` 想得更深、token 花费更高，但远低于 `max`；`max` 最耗额度，也容易想过头。选定的 `reasoning_effort` 保存到 `.astra/settings.json`，从下一次模型请求起应用。DeepSeek、Codex 和 Claude 适配器会发送该参数：DeepSeek 把 `xhigh` 当 `high` 执行，不支持 `xhigh` 的 Codex 模型按它低于 `xhigh` 的最高档执行。其他适配器保留原行为，并说明该偏好未生效。输出预算仍由模型配置控制，`/think` 单独控制是否显示思考内容。

旧 `agent_mode` 的 `coding` 迁移到 `max`，`chat` 迁移到 `high`。旧 coding/chat 命令已退休。

## 工具形态（PTC）

`/ptc` 选择模型拿到的工具形态：

- `native`（默认）：只用原生工具调用。
- `code`：`run_code`，加上需要审批的工具、看图工具、少数交互工具，以及按需加载用的 `tool_search` 和 `call_tool`；其余核心工具只能在 `run_code` 的程序里调用。
- `both`：保留全部原生工具，另加 `run_code`。

设置保存为 `.astra/settings.json` 的 `ptc_mode`，只对还没发出第一次请求的对话生效。已有对话（包括恢复的）保持应用时的形态。要保留聊天记录并应用当前设置，请在对话空闲时执行 `/guidance refresh --now`。该命令也会更新项目指令和技能目录。换模型、`/reload code` 和 `/vision-tiles` 会重新应用当前对话的工具列表，那时取当下的设置。原生沙箱（macOS Seatbelt 或 Linux / WSL2 bubblewrap）和 Docker 继续使用 Python。`run_code` 不可用时，新对话按 `native` 处理，`/ptc` 会说明原因。程序拿不到图片：在程序里调用返回图片的工具会得到 `[ImageResult]` 错误。Bar、极简和本地模式使用各自固定的工具。微信和 QQ 的对话也按同一规则；受限的 QQ 回合没有 `run_code`，始终是 `native`。已经开着的其他后端在下次启动时读到新设置。状态栏的 `TOOLS NATIVE|PTC|BOTH` 显示当前对话的形态。旧的 `code_mode` 设置不再生效，`/mode` 只提示改用 `/effort` 或 `/ptc`。

使用 `/sandbox off` 和 `/ptc both` 或 `/ptc code` 后，新对话默认用受限 QuickJS。升级后用 `uv sync --locked` 安装依赖。JavaScript 在独立的一次性进程中运行，不能直接访问文件、宿主环境变量、子进程、模块或网络。工具仍按 Local 权限执行，每次调用单独经过原有审批。需要在操作系统层面隔离工具时，使用 Native 或 Docker。

```js
const files = await Promise.all(["a.txt", "b.txt"].map(path => tools.read_file({path})))
return files.map(text => text.length)
```

工具和状态调用需要逐个 `await`，独立读取可以使用 `await Promise.all(...)`。未使用的调用不会启动。若程序结束时仍有请求在执行，请先核实已发生的操作，避免重复写入。模型生成程序或等待审批期间切换沙箱会使本次待执行的调用失效。

可用 `await sleep(ms)`、`print` 和 JSON 返回值。临时状态用 `await store(key, value)`、`await load(key)`、`await keys()`、`await remove(key)`。设置 `yield_time_ms` 后只允许独立读取和查询状态，使用 `code_wait` 收取结果或 `code_cancel` 取消。JS 堆上限 32 MiB，CPU 预算 2 秒，审批等待计入程序总超时。

明确设置 `RUN_CODE_ALLOW_HOST=1` 时，Local 保留原有可继承宿主环境的 Python。使用受限 JavaScript 时请保持该变量未启用。切换沙箱后，如果当前对话的工具列表与沙箱使用的语言不同，`/ptc status` 会显示两种语言，`/guidance status` 会将 `tools` 列为待更新项。切回原沙箱或执行 `/guidance refresh --now` 后即可继续使用 `run_code`。启动失败不会自动改用其他引擎或后端。

状态栏在推理强度后显示工具形态，接着显示模型、上下文占用和最近工具结果。工具执行时仍显示模型。`Ctrl+L` 展开会话和上下文详情。窄窗口会缩短次要标签，优先保留模型、上下文和展开快捷键，极窄时优先显示 Computer Use 控制状态。

每次成功的模型请求结束后，状态栏显示该次平均输出速度 `tok/s`（紧凑布局为 `t/s`）。它等于提供方报告的 `completion_tokens` 除以请求总耗时，包含首 token 等待，不包含工具执行；DeepSeek 的计数包含思考 token。展开后的 `SPEED` 行显示计数与时长。这是最近完成请求的平均值，不是实时估计；缺少用量时不猜测速度，切换模型或会话会清除旧值。

<a id="structured-clarification"></a>

## 结构化澄清

较复杂的编码任务可能出现带选项和自定义回答的问题卡。回答后继续同一轮；需求明确且原请求已授权实施时，Astra 可填写 Working Plan、建立 Goal Mode 并开始执行。

长期目标可以绑定可执行的验收条件。例如：

~~~text
/goal gated {"objective":"生成测试报告","checks":[{"type":"command","command":"python -m pytest -q"},{"type":"artifact","path":"out/report.txt"}]}
~~~

命令在目标工作区运行，沿用 Shell 工具的权限。在 macOS 和 Linux 上，普通顺序命令会在失败时停止，例如构建失败时 `build; echo done` 不会通过。允许失败的步骤可写成 `step || true`。

在 macOS 和 Linux 上设定目标时，Astra 会拒绝以下可能掩盖失败的写法，并提示如何改写。

- `&&` 链后面还有其他步骤时，把这条链拆成一项独立检查。
- 后台任务要逐个紧接着用 `wait $!` 等待。只有一个后台任务时，也可以记下进程号，稍后用 `wait "$PID"` 等待或用 `kill "$PID"` 停止服务。只写 `wait` 无法核实执行结果。
- 命令输出可直接与非空值比较，例如 `test "$(cat VERSION)" = "1.2.3"`。判断空值、取反或把输出作为其他命令的参数时，先存到变量再用，例如 `V=$(git status --porcelain); test -z "$V"`。

已绑定的检查保持原样，验收时看实际退出码。这些规则无法识别脚本内部的所有失败。

每条目标验收命令默认最多运行 300 秒，可在 `.env` 里把 `ASTRA_GOAL_CHECK_TIMEOUT` 设为正整数秒数，重启后生效。普通 Shell 命令和 GitHub 作业查询沿用原来的沙箱时限。验收命令超时后，目标会等待复查，不会自动重跑该命令或判为通过。先核对已完成的操作，再用 `/goal check` 复查或用 `/goal replace gated` 换成更短的检查。

产物必须是非空普通文件，可用 `sha256` 指定预期校验和。
GitHub Actions 检查写作 `{"type":"github_job","repo":"owner/repo","id":12345,"sha":"完整提交 SHA"}`，其中 `id` 是具体作业的编号，验收环境中的 `gh` 需要能读取该仓库。
CI 排队或运行期间，会话打开时每分钟复查一次，不消耗目标轮次。CI 通过后会重验本地命令和文件，再交给独立验证器判断。
重新打开会话后可以用 `/goal check` 立即复查，`/goal history` 查看回执，`/goal replace gated {...}` 更换条件。

选择答案不等于工具授权。文件、Shell、MCP、工作流和主机执行仍遵循原有权限检查。消息渠道无法显示交互卡时，工具返回可恢复错误，模型可改用普通文字提问，避免等待不可见的界面。

## 其他 Astra 会话

微信和 QQ 里的聊天、收发图片和文件、查资料、定提醒和到期跟进照旧。查看或修改事项、交办和验收任务，请到桌面或手机网页的**个人对话**里说。

同一台电脑上开着的多个 Astra 会话可以互相派活。直接用自然语言说，比如"问问做幻灯片的那个会话用的是哪张图"，Astra 会先用 `peer_list` 找到对方，再用 `peer_send` 给它开一个任务。对方空闲时会自己开一轮处理，并标明这是另一个会话发来的，不是你本人说的；处理过程中用 `peer_task_update` 汇报：`working`，需要反问时用 `input-required`，最后是 `completed`、`failed` 或 `rejected`。回复会在发起方那边开一轮。对方正忙时，会在当前这一轮结束后再看信。同时收到几个任务时，一轮只做一个，按送达先后排队，每个结果只交给派它的会话。

对方正在忙时发去的补充或返工要求，会在本轮结束后按顺序送达。对方读完才能交回结果。在项目对话里直接让它继续时，它汇报进度或尝试交结果，也会收到之前暂留的补充。

在干活的会话里按停止后，它不会自己再开工，反问之后按停止也一样。还没读的要求会留着，等发起方回答或说继续时一起送达。发起方还不知道对方已经停下时发的补充不会让任务重新开工，Astra 会先告诉它停在哪里，确认要继续再重发。

只有对方报了 `completed`，发起方才能核对并标为 `accepted`。不合格时可以在同一任务里退回，达到消息上限时按下文处理。没做完就结束的活（被停掉、出错、碰到步数上限、会话被关闭）会以 `input-required` 退回并写明原因，不会报成 `completed`。

```text
/peers
/peers name <新名字>
/peers takeover [任务 ID]
```

`/peers` 列出当前开着的其他会话，以及本会话和它们之间还没结束的任务。会话默认以第一个请求的开头命名，`/peers name` 可以改名，重新打开会话后名字不变。任务发不到已经关闭的会话，Astra 会直接说明，不会留一封没人看的信；在桌面端，[个人对话](gui.md#个人对话)可以把它重新打开。

想自己接着做时，在干活的那个会话里用 `/peers takeover`。它会把别的会话交给本会话、还没结束的任务全部关闭，记为 `canceled`；给出任务 ID 就只关那一个（ID 在 `/peers` 里看）。发起方会收到通知，之后不能再往这些任务里发消息。接管或撤销后，排队的旧指令不会再启动一轮。撤销通知仍会送达。终端在回复进行中不接受 `/peers`，要等回复结束或先取消。桌面端的 **接管** 也是这样，会关闭那里所有没结束的任务；回复进行中也能点，正在进行的回复不会停。

```text
/agents
/agents cc on
/agents cc off
/agents cc model <模型名>
/agents antigravity on
/agents antigravity off
/agents antigravity model <模型名>
/agents codex on
/agents codex off
/agents codex model <模型名>
```

在桌面端，用 `/agents cc on` 启用后，个人对话还能把项目里的活派给 Claude Code。默认关闭，Windows 暂不支持。Claude Code 会把任务说明和项目代码发给 Anthropic，用的是你自己的额度；本机要装好 `claude` 命令并登录。`/agents` 显示有没有启用、用哪个模型、找没找到命令。改动对下一次派活生效，不用重启；在这个功能出现之前就开始的对话，要先用 `/guidance refresh --now` 才有这个选项。

Claude Code 在项目的一份副本里干活，副本在新分支上，从最近一次提交建出来，它不会在那里提交。Astra 关了它也会继续做，结果留在信箱里。退回修改时，接着用同一个 Claude Code 对话和同一个模型。关闭后不再派新活，也不能退回修改，正在做的不受影响。给它的说明和它的回复保存在 `.astra/external-agents/`。

活也可以同样派给 Google Antigravity。它有自己的开关 `/agents antigravity on`，默认也是关闭。它会把任务说明和项目代码发给 Google，用的是你自己的额度。使用前要自己[安装 `agy` 命令](https://antigravity.google/docs/cli)，再用 [`agy login`](https://antigravity.google/docs/cli/install) 登录。Astra 不代为安装或登录，也不读取它的登录信息。`agy` 不在 `PATH` 里，也不在 `~/.local/bin` 里时，把 `ASTRA_ANTIGRAVITY_COMMAND` 设为它的绝对路径。不指定模型时，用 Antigravity 自己设置的模型。要指定，就填 `agy models` 列出的名字，填 `default` 则恢复不指定。它以自动模式干活：命令先在[它的沙箱](https://antigravity.google/docs/sandbox)里运行，不能联网；在沙箱里跑不了的，比如要用到副本以外工具的测试，它自己审查后可能改到沙箱外运行，用的是你自己的权限。它请求权限的操作一律拒绝，并列在结果末尾。

自动审批时，审查模型默认看不到派来的任务是什么。想让它看到任务最初的要求和派活方最近一条消息，用 `/approval review status auto handoff` 预览，再用它给出的命令确认，或在桌面端的权限设置里勾选。这些内容只帮助理解任务，不算你的授权。任务被撤销或接管、这一轮结束后，等待发送的请求也不再附带背景。自动审查拒绝操作后，执行方可以换方法完成并明确报告结果。若这一轮结束时任务仍在进行、没有未读指令，Astra 会以 `input-required` 退回，附上拒绝原因和执行方最后的回答。

每个会话都用自己的工具和权限干活：开了 YOLO 的会话处理别的会话派来的活时同样免审批，和处理你本人的请求一样。别的会话的请求不会改变你交给本会话的任务。每个会话每小时最多新开 20 个任务。每个任务的消息数达到 20 条后，双方不能再发普通消息，执行方也不能再报进度，但仍可交结果、报告失败、拒绝任务或提出问题。若此时需要答复，可以撤销原任务，在同一事项下另开任务。到顶后仍能验收结果或撤销未完成的任务。已交结果但不合格时，到顶前退回修改，到顶后写明原因撤销，返工在同一事项下另开任务。已关闭的事项须先重开。在线名册、消息箱、任务表和个人对话的事项都在同一个 SQLite 文件 `.astra/peers.db` 里。这个文件记着第一次使用时的电脑名，以后网络名变了也不影响。两个会话目录（`AGENT_SESSION_DIR`）共用它时，各有各的个人对话，任务和事项互不相通。对话搬到别的会话目录后，任务仍跟着它。

### 让 Lyra 派活给 Codex

macOS 和 Linux 支持 Codex CLI，默认关闭。先安装命令行工具并用 `codex login` 登录，再到 Astra 输入 `/agents codex on`。Codex 会把任务说明和相关代码发给 OpenAI，使用你自己的额度。选择 Codex 作为对话模型不会打开这个开关。若 `/agents` 找不到命令，可用 `ASTRA_CODEX_COMMAND` 指定绝对路径。配置了 `CODEX_HOME` 时会沿用它。旧对话的工具清单没有这个选项时，等空闲后执行 `/guidance refresh --now`。

在桌面或配对手机的个人对话里告诉 Lyra 要派哪个项目、做什么，确认范围后再派。默认允许修改独立的 Git 副本，副本从最近一次提交建起，不含未提交的更改。只想让它检查时，可以说「请 Codex 只读复核这个项目，不改文件」。在「今日」和「事项」里能看到「只读复核」或「副本可写」。Lyra 通过信箱派活，无需手写终端命令。Codex 仍然使用自己的沙箱，操作被拒时会在执行记录中标出。

**两种模式都忽略用户和项目的 Codex `.rules` 文件，放行和禁止规则均不继承。** 若某条禁止规则是执行任务的必要条件，请勿用这个入口。派活和返工都不自动提权，也不加载本地 MCP 工具、插件或钩子。每轮启动前用 CLI 查询配置并逐个禁用 MCP 服务器，无法确认清单时就停下。Astra 原有的派活审批照常生效，其他 Codex 会话和本机配置不变。

可为单次派活指定模型，也可用 `/agents codex model <模型名>` 保存偏好。填 `default` 就用 Codex 命令行的设置。补充和退回会接着用原来的会话编号、副本和权限。要从只读改成可写，请另派新任务。原会话已丢失时，任务先停下，再明确要求继续才会用之前的要求新开会话。`/agents codex off` 会停止新派活和重开已关闭的执行进程，正在执行的任务会继续。

额度耗尽、模型不可用或需要重新登录时，Lyra 会收到对应提示。Astra 不转发服务端原始报错，不自动重试或更换模型。

Codex 交回最终报告后，等 Lyra 核对。Astra 在 `.astra/external-agents/` 下保存任务说明、会话编号、命令状态和最终结果，对命令行事件流先筛选再保存。Codex 自己的会话历史由它管理。以前通过终端手动派出的任务不自动转入信箱。

<a id="tui-themes"></a>

## 终端主题

`/theme` 列出 Ink TUI 主题。`/theme hermes`、`classic`、`nord`、`dracula`、`solarized` 和 `gruvbox` 会立即切换。默认 `hermes` 是参考 Hermes CLI 的暖金与奶油色主题；`classic` 保留鲜明的 ANSI 配色。选择单独保存到 `.astra/tui-settings.json`。

## 语音朗读

`/voice on` 通过已配置的语音接口把回复念出来，`/voice use <名字>` 切换音色，`/voice stop` 让当前回复安静下来。朗读不会进入对话。配置方法见[语音朗读](voice.md)。

<a id="durable-tasks"></a>

## 持久任务

每轮用户请求通过 SQLite WAL 记入 `.astra/tasks.db`。模型和工具边界保存检查点；重启后可复用已经完成的工具结果，执行状态不确定的工具不会自动重放。

```text
/tasks
/tasks <task-id>
/resume <task-id>
/cancel [task-id]
```

任务运行时终端仍接收命令。第一次 `Ctrl+C` 请求持久化取消，再按一次强制退出进程。恢复仅限原会话，以保证对应的对话检查点可用。

宿主机上的 Shell 和 Python 授权按实际执行目录生效。不同项目里的同名命令需要分别授权。升级前保存的无目录精确规则会失效，下次执行时会重新询问。

如果选择「以后都允许」后未能保存规则，这次操作仍获批准，但授权仅在本会话有效。桌面和终端会提示保存失败，聊天渠道会在本轮回复中提示。活动页会区分已保存、仅本会话有效和保存结果未知。旧记录只有当时的选择，无法据此确认规则是否保存。

「自动审批不弹确认卡」从下一次审批起生效。开启后，带风险标签的请求还需核实你的授权原话、通过本机规则和模型审查才可能放行。必须人工确认的操作仍会弹卡。

回复流或工具执行期间也可切换 YOLO：`/yolo` 切换，`/yolo on` / `off` 明确设定，`/yolo status` 查询。`Ctrl+Y` 在授权面板、问题卡和工具详情中同样有效，不会提交草稿。启用后输入栏显示 `YOLO`，支持此机制的待审批操作获得一次性放行；强制权限边界仍然有效。Native 沙箱中的 Git 写工具（`git_add`、`git_commit`、`git_push` 等）在宿主机执行，即使开启 YOLO 或 `AGENT_ALLOW_GIT_WRITE` 也要逐次由你确认。其他执行环境下，YOLO 会跳过 Git 写入提示。关闭后，后续工具边界恢复检查，包括运行中的 Team 成员；已经授权的工具不会被取消，单独授予的会话权限也不会被抹掉。Work 和 Minimal 模式均支持 YOLO，不能在回复期间执行的命令会说明原因。

`git_add` 会跳过各工作区 `.astra` 下的 `checkpoints`、`turn-changes`、`processes`、`process-output`、`handoffs` 和 `tool-results`，项目的 hooks 和 skills 仍可正常暂存。升级前已经暂存的文件会保留原状，提交前请用 `git diff --staged` 核对。

`git_log` 可以看提交范围（如 `main..HEAD`）、指定路径和完整提交信息。`git_show` 加 `patch` 可看一个提交的具体改动。`git_diff` 可以拿工作区和某个提交比较，比较两个提交（`A..B`），或只看已暂存、未暂存的改动；加 `check` 只报告多余空白和残留的冲突标记。

旧对话默认按需加载工具，让 Astra 用 `tool_search` 重新查找 Git 工具就能看到新参数。使用完整工具列表的旧对话，可以在空闲时运行 `/guidance refresh --now` 更新。

自动审批时，Git 读取结果按私有内容处理。在你下一次亲自发消息之前，联网请求若与最近 64 KiB 私有结果有连续 24 个字符相同，就不能自动放行。其余联网请求也要送审。

每次工具调用在终端历史里占一行：做了什么、对象、结果摘要、耗时、成败和编号，输出本身不显示在对话里。`/tool <id>` 打开指定结果，`Ctrl+O` 打开最近一次结果；在详情面板里 ←/→ 切换到上一条或下一条结果，↑/↓ 和 PageUp/PageDown 滚动，Escape 或 `Ctrl+O` 关闭。`TUI_MAX_TOOL_RESULTS` 控制详情保留数量。命令建议使用固定高度滚动窗口，`TUI_COMMAND_MENU_ROWS` 默认 8，方向键仍可遍历全部匹配项。

在终端里，把已有的本地图片路径单独粘贴到输入框，问题旁边会出现 `[Image #N]`。确认草稿后按 Enter 发送。也可以用 `/image "带 空格.png" 问题`。桌面端可以用文件选择器或剪贴板添加图片。

句子里提到的路径和网址按原文发送，保留空格和缩进。普通消息会保留所选图片的路径。如果附件超过上传上限，Astra 会提示并跳过这张图片，文字照常发送。使用 `/image` 时，Astra 还会把超限图片的路径和未上传的说明一起发给模型。
