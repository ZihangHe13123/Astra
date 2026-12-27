# 可选集成

[首页](../../README.zh-CN.md) · [文档导航](README.md) · [English](../integrations.md)

[OpenAI 兼容 API](#optional-openai-compatible-api) · [原生消息渠道](#native-messaging-channels) · [MCP](#mcp) · [网页搜索](#web-search) · [Conclave 多专家研究](#conclave-multi-expert-research) · [图片工具](#image-tools) · [163 邮件只读集成](#read-only-163-mail) · [日历和提醒事项（macOS）](#calendar-and-reminders-macos)

按需启用服务。Shell 示例从安装目录执行，提供方凭据放在本地 `.env`。

<a id="optional-openai-compatible-api"></a>

## OpenAI 兼容 API

API 与 TUI 分开运行，需要 `server` 扩展：

```text
uv run --locked --extra server python -m agent.cli.api_server
```

默认监听 `127.0.0.1:8900`，通过 `ASTRA_API_HOST` / `ASTRA_API_PORT` 覆盖。环境或安装目录 `.env` 中的 `ASTRA_API_KEY` 为所有端点（含 `/health`、`/v1/models`）启用 `Authorization: Bearer <key>`，与上游模型 Key 分开。

绑定非回环地址必须设置此 Key，否则启动被拒绝。携带浏览器 `Origin` 的请求即使访问回环地址，也要求配置 bearer 认证。

API 启动时读取与交互端相同的[执行设置](execution.md#host-filesystem-access)。对外开放前请检查已保存的选择。即使设置了 `SANDBOX_DOCKER=true`，已保存的 `/sandbox off` 仍允许在主机执行。已保存的 `/sandbox native` 需要通过 macOS Seatbelt 或 Linux、Windows（WSL2）的 bubblewrap 的隔离验证，验证失败时不会回退到普通主机执行。API 没有交互式审批提示，因此自动模式在所有平台上均要求 Docker。Docker 不可用时，聊天仍然可用，Python 和 Shell 调用会报错。修改执行设置后需重启 API。

`POST /v1/chat/completions` 支持流式和非流式响应。已消费字段格式错误（包括缺少 `messages`）时，在创建会话或执行 Agent 前返回 HTTP 400 和 OpenAI 格式的 `error` 对象。Astra 无法为模型准备的图片（如无效的内联数据）同样属于无效输入：返回 HTTP 400，`code` 为 `vision_preprocess_failed`。未产生回答就结束的回合不会作为助手文本返回：非流式请求在模型服务或本回合超时时返回 HTTP 504，其他情况返回 502，均附 `error` 对象（`code` 说明原因，如 `idle_timeout`、`upstream_error`、`no_answer`）。流式响应已发出 HTTP 200，因此以 `data: {"error": ...}` 帧、`finish_reason` 为 `"error"` 的最后一个分块和 `[DONE]` 结束。Agent 之后继续完成回答的提示（如工具预算停止后的总结）仍保留在回答文本中。该桥接把 Astra 本地工具开放给认证调用方，远程访问应使用可信网络或 TLS 反向代理。原生消息渠道是另一项独立集成。

<a id="native-messaging-channels"></a>

## 原生消息渠道

Ink 后端在同进程中管理可选消息适配器。消息直接进入现有 ReAct Agent，不经过 AstrBot 或实验性 API 桥接。每个私聊和群聊在 `.sessions/channel_*` 中有独立持久会话；渠道与 TUI 共享生命周期锁，避免有状态 Agent 同时使用两个上下文。

QQ 目前采用原生 OneBot v11 反向 WebSocket。NapCat 仍负责 QQ 协议并直接连接 Astra。启用前复制示例：

Windows：

```powershell
# Windows
New-Item -ItemType Directory -Force .astra | Out-Null
Copy-Item config/channels.example.json .astra/channels.json
```

macOS/Linux：

```bash
# macOS/Linux
mkdir -p .astra
cp config/channels.example.json .astra/channels.json
```

安装包把 `channels.json` 放在用户数据目录里。

设置 `qq.enabled=true`，默认监听 `127.0.0.1:2280`，NapCat 反向 WebSocket 地址为 `ws://127.0.0.1:2280`。在 NapCat 里设置 access token，并把相同的值放入 `ASTRA_QQ_ACCESS_TOKEN`，不写入 JSON。没有 token 时 Astra 分不清 NapCat 和这台电脑上的其他程序：仍回复已准入的联系人，但 `owner_users` 只按普通联系人对待，并在日志里警告。带 `Origin` 头的握手一律拒绝，网页打不开这个连接（NapCat 不发这个头）。`host` 不是回环地址时也会警告，因为其他电脑能连上这个端口。默认接收私聊，群消息需 @提及或配置的唤醒前缀（默认 `/`）。

`qq.allow_users` 列出允许聊天的 QQ 号，列表为空时谁都不接收。这些联系人只能用公开的网页和聊天工具，用不到本地文件、历史、记忆、项目说明和委派。要私聊远程控制，在 `qq.owner_users` 里明确列出可信的主人 QQ 号并配好 access token；主人不必同时列在 allow_users 里。群消息一律只有聊天能力，主人发的也一样。撤销主人权限后会开始一段单独的受限对话；旧的主人历史留在磁盘上，不会载入这段聊天。消息按 NapCat 送达的顺序逐条回答；一轮回答进行时，每条 NapCat 连接最多再排 32 条消息，之后的丢弃并记入日志。Astra 不会回答的帧（心跳、通知、未准入的发送者、没有 @ 的群聊）收到即丢弃。

2280 端口只能有一个服务占用，启用前先停用或改配 AstrBot。QQ 端口被占用时，日志会写明启动失败的原因，微信仍会启动或待命。端口释放后，重启需要运行 QQ 的后端即可重试，Astra 不会自动接管端口。微信启动失败也不影响已运行的 QQ。后端退出时会关闭它启动的渠道。

QQ 对话里需要批准的操作不在聊天里问：请求进入 Astra 的审批收件箱，并显示在运行这个渠道的后端打开的窗口里，在那里可以批准；那里允许的只对这个 QQ 聊天有效。五分钟没回复按拒绝处理，所以没人看到的请求不会一直卡住渠道；审批收件箱不可用时直接拒绝。

QQ 图片经公开 URL 检查与大小限制后下载，再作为原生多模态内容传给视觉模型。发本地文件需启用 `send_files_enabled`、用 `file_allow_users`（或 `allow_users`）列出可信 QQ ID，并把 `send_file_roots` 限定为可分享的输出目录。`channel_send_file` 拒绝越界路径、隐藏文件和目录、应用数据和常见凭据文件。文件从请求来的那条 NapCat 连接发回，只有带着这次上传 echo 的回执才算数，不带 echo 的回执一律忽略。30 秒内没等到这样的回执，或者中途连接断开，上传都会告诉模型“未确认”（可能到了，也可能没到），不会自动重发。NapCat 断开时，正在回答它的那一轮会被取消。

### 微信

微信走腾讯官方的 iLink Bot API：用微信扫一次二维码登录，之后通过 HTTPS 长轮询收消息。不操作微信桌面客户端，也不需要屏幕，所以息屏、锁屏时照样回复，只要电脑不睡眠。

运行 `/weixin login`（或桌面端 设置 → 微信 → 扫码登录），用微信扫码。终端按深色背景画出二维码，桌面端显示为图片。显示二维码需要 `segno`（`pip install 'segno>=1.6,<2'`，或安装 `weixin` 可选依赖，它同时带上读取图片要用的 `cryptography`）。登录成功会在 `.astra/channels.json` 里设置 `weixin.enabled`，之后用 `/weixin status`、`/weixin off`、`/weixin on`、`/weixin logout`、`/weixin model`、`/weixin effort` 管理。

- **回复谁**。扫码登录的本人始终能用全部功能。`weixin.allow_users` 里的其他人只能聊天和查公开网页。群消息忽略。
- **只有一个在收，桌面端优先**：每个 Astra 后端都可以运行这个渠道，但同一时间只有一个在长轮询，其他的待命，它退出后自动接手。桌面端开着时，它的渠道后台优先：正在收的后端（比如一个开了很久的终端会话）会先把已经收到的消息回完，几秒内把微信交给桌面端，然后一直待命到桌面端关闭。它放弃的那次长轮询不会推进游标，所以不会丢消息。
- **睡眠**：正在收消息的后端会阻止电脑空闲睡眠：macOS 用 `caffeinate -i`（后端退出即释放），Windows 设置执行状态，Linux 用 `systemd-inhibit`。显示器照常关闭。MacBook 合盖仍会睡眠，除非接着电源和外接显示器。不想管睡眠就把 `weixin.keep_awake` 设为 `false`。
- **能收到什么**：文字、引用、微信对语音的转写，以及最多 `max_images` 张图片（从微信 CDN 下载后解密）。直接发来或引用的文件和视频会下载、解密，按天存进 `~/Downloads/Astra/微信` 下的文件夹（`weixin.receive_files_dir` 可以换一个目录，相对路径从用户主目录算起）。只保存完整收到的文件：密钥能解开，并且和微信给出的信息一致（文件的大小，视频加密后的大小和 MD5）。标明加密却没给密钥、或者大小和校验值格式不对的，一律不收。这些检查能发现下载被截断或内容损坏，但不能证明是谁发的。模型会看到每个文件的名字、大小和保存路径；这些、引用的消息和 `[图片]` 这类占位说明都和你自己写的话分开传递，各有各的长度上限，不算你的原话：同一条消息里定的提醒只记录你打的字或说的话。64 KB 以内的文本文件（Markdown、纯文本、代码、CSV、JSON 等）按原样附上全文；其他文件由模型用文件工具去读，这个目录在工作区外时，读取会在微信里请你批准。超过 `max_receive_file_bytes`（50 MB）的文件不下载；设为 `0` 则所有文件都留在微信那边，只收到文件名。下载或保存失败的文件会照实说明，同一条消息里的其他内容照常送到。数字设置填了但不是整数（比如 `"50 MB"` 或空字符串）不会让 Astra 退出：`/weixin status` 和日志会指出是哪一项、暂时按什么处理；`max_receive_file_bytes` 写错时先不下载任何文件，改对后生效。运行中的渠道跟着 `channels.json` 走，不管微信由哪个 Astra 后台在收：改动从下一条消息起生效；写成 `"enabled": false`（或在任意窗口运行 `/weixin off`）后，正在收的后台会先回复完已经收下的消息，几秒内停止收取。文件存在但为空或不是合法的 JSON（写错了，或者编辑器正在保存）时，什么都不会变：正在运行的渠道沿用原来的设置（包括微信用的模型），`/weixin status` 会提示文件读不出来，改好之前 Astra 也不会在它上面保存任何设置。
- **任务中断**　Astra 会先在本机记下这条消息即将开始处理。写入失败时会暂停处理并重试，进度可在 `/weixin status` 查看。渠道停止后，下一个接管微信的后端会接着处理已保存但尚未开始的消息。已经开始的任务可能产生了实际效果，Astra 会提示中断，由对方决定是否重新发起。
- **回复未送达**　微信拒收进度消息时，任务会继续运行并保存工具结果。Astra 会在收尾时补发未送达的文字。若微信仍拒收，这些文字会保存在本机，等同一账号下仍获准联系的原发送者下次来信时再补发。已送达的部分会跳过，无法确认送达的部分只提示、不重发。补发文字不会重新执行工具。
- **怎么回**：微信会话会被告知按聊天的方式说话：简短、口语、不用 Markdown、一条说一件事。回复像人发微信那样拆成几条短消息依次发出（最多 `max_bubbles` 条；`chat_bubbles: false` 则整段发送，只在超过 `max_output_chars` 时分段），每条之间稍作停顿；从收到消息到最后一条回复发出，微信里一直显示"对方正在输入"。人格可以有一个微信版，专门为聊天写（靠语气，不描写动作）；有的话，微信对话就用这个版本代替人格本身，它不会作为单独的人格出现在选择里。之前用别的人格的微信对话，下次打开时切换过来，系统提示词只重建这一次。
- **开新对话**：每个聊天对象一段对话，重启后接着聊。单独发一条 `/new`（或 `/reset`）就开始新对话：下一条消息从空白历史开始，旧对话照常保存，长期记忆和会话召回仍然用得到。这条命令不会发给模型。QQ 上也一样。
- **用哪个模型**：微信默认跟随默认模型，也就是任意窗口里最近一次用 `/model` 选的那个，每条消息都重新读取。`/weixin model <键>`（`/model` 里的键，比如 `deepseek::deepseek-flash`；或桌面端 设置 → 微信 → 回复用的模型）给微信单独指定模型，不影响任何窗口；`/weixin model default` 改回跟随默认，`/weixin model` 查看当前设置。配置项是 `weixin.model`，下一条消息起生效；指定的模型已不在模型列表里或缺少密钥时，先用窗口正在用的模型回复，推理强度仍按微信的设置。
- **推理强度**：微信默认跟随 `/effort`，也就是任意窗口里最近一次选的推理强度，每条消息都重新读取，所以桌面端在后台接微信的那个进程也会跟上之后的 `/effort`。`/weixin effort <low|high|xhigh|max>`（或桌面端 设置 → 微信 → 推理强度）给微信单独设一个强度，不影响任何窗口；`/weixin effort default` 改回跟随 `/effort`，`/weixin effort` 查看当前设置。配置项是 `weixin.reasoning_effort`，下一条消息起生效；写成别的值时 `/weixin status` 会指出来，并暂按跟随 `/effort` 处理。不调推理强度的模型会忽略这个设置。
- **批准**：需要批准的操作（在这台电脑上运行命令、写工作区外的文件等）会发到微信，写明要做什么（密钥会遮住），等你回复：“同意”执行一次，“本任务”这件事里都允许，“本会话”这个对话里都允许，“拒绝”不执行（提示里只列这条请求允许的答法；要发出文字时会显示要发的内容，回复“发送”或“丢弃”）。微信对话的授权是独立的，桌面上允许过的不算数。只有发起这轮对话的人能回复，只在有请求等待时才算数，而且整条消息只能是这样一个简短答复（如“同意”“可以”“好”，“拒绝”“不行”“取消”），其他内容照常当聊天。五分钟没回复按“拒绝”处理，并告诉你这一步没有执行。开着的桌面窗口里也会显示这条请求，那边先批也行。其他渠道同样有五分钟时限，只是不在聊天里提示，所以没人看得到的请求不会一直卡住渠道。
- **审批预览**：方向控制符、不可见字符和异常长的连续空格会显示为可见标记。可能随命令外发凭证时，微信另行提示核对接收方。授权对应原始操作。
- **发文件**：你要的时候，Astra 用 `channel_send_file` 发本地文件：图片和视频按图片、视频发，其他按文件发。只发给扫码的人（或 `weixin.file_allow_users` 列出的人），只从 `weixin.send_file_roots`（默认是用户主目录）里取，不超过 `max_send_file_bytes`；隐藏文件和目录（包括 Astra 自己的 `.astra`）、应用数据（`Library`、`AppData`）和凭据文件一律拒绝。`send_files_enabled: false` 可以关掉。
- **语音**：你让 Astra 说话时，它用 `channel_send_file` 的 `speak` 代替 `path`：用朗读功能配置的声音（见[语音](voice.md)）念出来，作为音频文件发送，手机上点一下就能听（macOS 上是 M4A，其他平台是 WAV），可以再配几句短文字。iLink 收下 bot 的原生语音消息却不会投递，所以微信里显示的是文件，不是语音条。
- **隐私**：bot token 存在状态目录的 `channels/weixin/account.json`，只有本人可读，不出现在事件和日志里。另一个程序（比如 Hermes）若用同一个登录长轮询，会抢消息，请分开登录。

协议细节参考 Hermes Agent 的适配器（MIT 许可，Nous Research）。

<a id="mcp"></a>

## MCP

MCP 操作只有在本地 `risk: "read"` 或 `tool_risks` 明确配置为只读时才免审批；
默认 network 分类、工具名字、服务提供的 readOnlyHint 都不代表授权。
没有审批处理器时，未获授权的操作会在派发前拒绝。发送、删除等后果操作仍保留专门审批。

安装 `mcp` 扩展，并创建 `.astra/mcp.json`：

```json
{
  "servers": {
    "filesystem": {
      "transport": "stdio",
      "command": "python",
      "args": ["path/to/server.py"]
    }
  }
}
```

工具名为 `mcp__<server>__<tool>`；超过 64 个字符或会与别的工具重名时，改为以一段短哈希结尾。名字为空或参数 schema 不是对象的工具会被单独略过，服务器的其余工具照常可用。`/mcp` 查看服务并列出每个被改名或略过的工具及原因，`/doctor` 排查连接错误。支持 stdio 和 streamable HTTP，可分别停用服务；`${ENV_NAME}` 从环境解析凭据，避免将密钥存入 JSON。服务会继承普通环境变量，但不会继承 `.env` 里的密钥。需要哪个，就在该服务的 `env` 里声明，例如 `"env": {"DEEPSEEK_API_KEY": "${DEEPSEEK_API_KEY}"}`。见[完整配置示例](../../config/mcp.example.json)。

<a id="web-search"></a>


MCP 派发后的失败会区分读取与动作：可能有副作用的调用在超时或应答丢失时返回 `mcp_unknown_outcome`，不得自动重放。重连后先观察目标、取得新引用，再决定下一步。只有本地配置 `tool_risks` / `risk` 为 `read` 才提供读取恢复提示；服务端的 `readOnlyHint` 不能证明授权或重放安全。这些提示不会降低原有审批要求，旧连接的工具定义不能在替换后的连接上派发。

## 网页搜索

`search_web` 支持 `provider=auto|exa|searxng|deepseek`。`/search` 查看默认值，`/search auto|exa|searxng|deepseek` 持久切换。auto 时 `category=news` 或 `category=science` 的调用优先 Exa，其余先用 SearXNG，查询里的词不影响选择；翻页（page 大于 1）、指定 `engine`、science/news 以外的类别只有 SearXNG 支持，auto 会把这类调用交给 SearXNG，由 Exa 返回的结果会注明未生效的参数。SearXNG 每个站点最多列 2 条，查询含 `site:` 时不限。结果为空或失败时，同一次工具调用内相互回退。不设固定每轮搜索次数，但重复调用和 ReAct 上限仍防止无限循环。不使用 DuckDuckGo。

直接配置 `EXA_API_KEY`，或用 `EXA_ENV_FILE` 指向另一份包含该 Key 的 dotenv，以复用凭据而不复制。`/doctor` 只报告是否配置和来源，不打印密钥。

DeepSeek Search 与 Fetch API 是可选项，不会被自动选择：`auto` 既不用 DeepSeek 搜索也不用它提取。用 `provider=deepseek`、`/search deepseek` 或 `WEB_SEARCH_PROVIDER=deepseek` 选择它搜索；它从环境变量或 `.env` 读取 `DEEPSEEK_API_KEY`（只粘贴在 `/connect` 里的 Key 不会被使用），只发送查询和结果数（`max_results`，1–50）。查询最长 128 个字符，支持 DeepSeek 的运算符：`site:`（多个用 `OR` 连接）、`-site:`、`-词`、`"精确短语"`、`-"短语"`、`lang:zh,en`，以及带年份或日期的 `after:`/`before:`。翻页、引擎、类别、语言和内联正文在这条路线上不生效，结果会注明。每条结果给出 DeepSeek 面向模型阅读的 summary（没有时用简短 snippet），有日期和站点名时一并列出。Astra 不发送可选的 `ori_question`（用户原问题）和 `localization`（IP 地址），查询以外的文本不会到达该服务；以后可作为显式选项再加。请求发往 `DEEPSEEK_TOOLS_URL`（默认 `https://api.deepseek.com/v1/tools`；搜索超时 `DEEPSEEK_SEARCH_TIMEOUT`，15 秒），不跟随重定向；HTTP 408、429、5xx 稍等后重试一次，超时只报告不重发。Key 被拒（401）、余额不足（402）和限流（429；每账号每秒 5 次，Fetch 还按目标域名限制）会在失败信息中写明。DeepSeek 自 2026-11-01（北京时间）起对两个 API 各按每 1,000 次成功请求 5 元计费。`/doctor` 和 `search_status` 只报告是否配置了 Key，不调用该服务。

`web_extract` 有独立回退顺序。`WEB_EXTRACT_PROVIDER=auto` 依次尝试已配置的 `Tavily -> Exa -> Parallel`，再到本地/云 Firecrawl，最后 HTTP 与正文 HTML-to-Markdown 提取。逐 URL 回退，成功页面不重复获取。单次工具 `provider` 或 `WEB_EXTRACT_PROVIDER=tavily|exa|parallel|firecrawl|http` 可明确首选。DeepSeek Fetch 只在同样明确指定（`provider=deepseek` 或 `WEB_EXTRACT_PROVIDER=deepseek`）时使用：先试它，读不到的页面再按常规顺序回退。它返回 Markdown 但不报告最终 URL，结果保留请求的 URL。超过 15,000 字符时返回 75/25 首尾窗口，完整 Markdown 保存到 `.astra/cache/web`。

浏览器提取器优先使用 `BROWSER_EXTRACT_ARGV` JSON 数组，将可执行文件和固定参数分开，例如 `["C:\\Program Files\\Browser Extract\\extract.exe","--render"]`。兼容 Shell 字符串时 `BROWSER_EXTRACT_CMD` 优先于 `WSL_EXTRACT_CMD`，旧变量在所有平台仍作为回退。

Windows 通过 `cmd.exe`，POSIX 通过 Bash 执行旧字符串。Windows 给每个子进程独立 URL 环境值，使用带引号的 `%ASTRA_BROWSER_EXTRACT_URL%` 且关闭延迟展开；POSIX 将 URL 作为独立位置参数。Windows 旧模式拒绝 URL 中原始双引号、CR、LF、NUL，应百分号编码或使用 argv。`$HOME` 等 Shell 展开仍可用，但不把 URL 文字拼进 Shell 程序。

`BROWSER_EXTRACT_STATUS_CMD` 可配置独立就绪检查；未设时只查可执行文件或包装器，不伪造 URL 或 status 参数。没有自定义设置时，仅 Windows Python（`sys.platform=win32`）走内置 WSL 提取，没有安装 WSL 发行版时报告为未设置；macOS 和所有 Linux Python（含 WSL 中 Python）走原生 Bash。macOS 能发现标准 Chrome、Edge 和 Chromium 安装位置。

把 Windows 源码拷到 macOS/Linux 后，应取消 `WSL_EXTRACT_CMD`，或改成原生有效的 argv/命令。旧变量在每个平台都会读取，残留以 `wsl` 开头的值会被错误尝试。

Astra 默认直连。要用代理，请在 `.env` 里同时设置代理地址（`HTTP_PROXY`、`HTTPS_PROXY` 或 `ALL_PROXY`）和 `ASTRA_PROXY_MODE`。选 `auto` 时每次请求前检查代理是否可达，选 `always` 时跳过检查。启动前环境里设置的模式优先于 `.env`，空值按 `off` 处理。私有/本地 URL 及 `NO_PROXY` 主机始终直连，可同时使用本地 SearXNG/Firecrawl 与需代理的 API。

<a id="conclave-multi-expert-research"></a>

## Conclave 多专家研究

Conclave 编排 12 类领域专家的并行 SearXNG 搜索，再综合结构化报告。没有配置名单时，由主席模型按问题挑选 3 到 5 位专家。可直接提问：

```text
/conclave Compare current options for running LLMs locally
```

配置命令支持终端补全：

```text
/conclave config
/conclave config chairperson <profile>
/conclave config expert_list
/conclave config sources 5
```

`chairperson` 选择综合模型，`active` 使用当前模型；`sources` 限制每位专家的来源数量。专家菜单支持多选：Tab 追加，Enter 确认，使用菜单提供的名称。配置自动保存到 `~/.config/hermes/conclave.json`。

<a id="image-tools"></a>

## 图片工具

公开版提供 `read_image`、`read_image_tiles` 和 `inspect_image_metadata`。
读图、查看局部图块和读取 PNG 生成元数据都不依赖生图服务。

公开版已移除内置 ComfyUI 生图工具及其生命周期管理；原有生图环境配置不会再注册工具或启动服务。
如需生图，可通过 [MCP](#mcp) 配置外部服务，个人工作流和模型配置应保存在仓库之外。
Windows 图片路径和 Shell 命令统一使用 `AGENT_WSL_DISTRO` 选择 WSL 发行版。

<a id="read-only-163-mail"></a>

## 163 邮件只读集成

IMAP 连接或单次网络读写等待 30 秒无响应就会超时。桌面后台和 `astra jobs serve` 单独检查事件触发器，收信卡住时到期提醒仍可执行。

Astra 自己用只读的 `mail` 工具读取已配置的邮箱：最近的邮件（或只看未读）、搜索、读一封邮件的正文，
配置邮箱后在桌面工作对话里即可使用，定时检查加上 `--mail` 也可以。列出的每封邮件带一个 ref（所在文件夹、文件夹的代号和编号；
编号在不同文件夹里会重复），按 ref 读到的就是那一封，找不到时如实报告，不会读成别的邮件。邮件和网页一样被当作外部文本：读过邮件的那一轮里
保存记忆需要你批准。不只 163，任何 IMAP 邮箱都可以：用 `ASTRA_MAIL_ADDRESS` 和 `ASTRA_MAIL_PASSWORD`
（应用专用密码或授权码）代替下面的 163 变量名。Gmail、QQ、iCloud、163/126/yeah 会根据地址自动识别；
其他服务商还要设置 `ASTRA_MAIL_IMAP_HOST`（端口或已发送文件夹不同时再设 `ASTRA_MAIL_IMAP_PORT`、
`ASTRA_MAIL_SENT_FOLDER`）。每个文件夹第一次同步只缓存最新的 100 封（`ASTRA_MAIL_SYNC_LIMIT`），之后只取
新到的邮件，不回补第一次同步时略过的历史。新邮件超过一批时，手动查询优先取最新邮件，通知检查则先补最早仍未同步的邮件。

多个邮箱：上面这个邮箱叫 `main`，`ASTRA_MAIL_ACCOUNTS` 列出其他邮箱的名字（字母和数字，逗号分隔），
每个邮箱用自己名字下的同一组设置：

```dotenv
ASTRA_MAIL_ACCOUNTS=work,qq
ASTRA_MAIL_WORK_ADDRESS=you@work.example
ASTRA_MAIL_WORK_PASSWORD=app-password
ASTRA_MAIL_WORK_IMAP_HOST=imap.work.example
ASTRA_MAIL_QQ_ADDRESS=12345@qq.com
ASTRA_MAIL_QQ_PASSWORD=authorization-code
```

`ASTRA_MAIL_<名字>_IMAP_PORT`、`ASTRA_MAIL_<名字>_SENT_FOLDER` 同理。这样 `mail` 工具的最近邮件和搜索会同时看
所有邮箱，按时间从新到旧排列。读取时使用结果中的完整 ref：它记录文件夹、UIDVALIDITY、UID、邮箱名和 IMAP 服务器及登录账号的标识。
同一邮箱名改绑后，旧 ref 不会打开新账号的邮件。升级前没有账号标识的 ref 仅在原缓存可唯一确认账号时读取，否则须重新搜索。用 `account`（名字或地址）只看其中一个；其他邮箱配置不完整不影响该查询。
某个邮箱读不到时会单独说明，其他邮箱照常返回。每个命名的邮箱有自己的缓存和附件目录
`.astra/mail/accounts/<名字>/`，`main` 沿用原来的文件。`checkmail --account 名字` 操作其中一个邮箱，默认第一个。
如果默认邮箱配置有误，命令会报告它的错误；要读取其他邮箱，请明确指定。

可选邮件集成增量缓存邮件，用于本地检索。在安装目录 `.env` 填写账号和客户端授权码（不是网页登录密码）：

```dotenv
ASTRA_163_EMAIL=your-account@163.com
ASTRA_163_AUTH_CODE=your-client-authorization-code
# ASTRA_163_MAX_BODY_BYTES=5242880
```

不带子命令时，`checkmail` 刷新默认 `INBOX` 和 `已发送`，然后显示收件箱最近 30 封。还支持明确同步、缓存搜索、稳定 UID 读取、文件夹列表和状态。对 `recent`、`search`、`read`、`folders` 加 `--offline` 可只读已有缓存（离线时也按地址找到各邮箱的缓存）；刷新失败且缓存存在时返回明确标注的缓存结果，离线访问缺失缓存会失败且不新建数据库。

如果升级前缓存的邮件仍显示乱码，可按原结果中的邮箱、文件夹、UID 和 UIDVALIDITY，使用 `read --refetch` 联网重新获取这一封邮件。它保留已读状态和已下载的附件。获取失败或邮箱的 UID 世代已变化时，原缓存保持不变。

Windows：

```powershell
.\scripts\checkmail.bat
.\scripts\checkmail.bat sync --json
.\scripts\checkmail.bat search "invoice" --from billing@example.com --window 200 --json
.\scripts\checkmail.bat read 352 --folder INBOX --json
.\scripts\checkmail.bat --account main read 352 --folder INBOX --uidvalidity 77 --refetch --json
.\scripts\checkmail.bat recent --offline --recent 10 --json
```

安全的本地附件写入目前只支持 POSIX；Windows 明确下载附件会在联系服务器获取附件前返回 `unsupported_platform` 和退出码 `2`。同步、搜索、读取、文件夹、状态和离线缓存功能仍可用。

macOS/Linux：

```bash
./scripts/checkmail.sh
./scripts/checkmail.sh sync --json
./scripts/checkmail.sh search "invoice" --from billing@example.com --window 200 --json
./scripts/checkmail.sh read 352 --folder INBOX --json
./scripts/checkmail.sh --account main read 352 --folder INBOX --uidvalidity 77 --refetch --json
./scripts/checkmail.sh recent --offline --recent 10 --json
./scripts/checkmail.sh attachment --folder INBOX --uidvalidity 77 --uid 352 --part 2 --json
```

同步把头部和解码文字存入 `.astra/mail/163.sqlite3`，不下载附件载荷；只有明确的 `attachment` 命令把选定附件写入 `.astra/mail/attachments/`。邮箱以只读方式选择，不标记已读，不移动、删除、回复或发送邮件。

源码安装附有[163 邮件技能](../../.astra/skills/operations/163-email-sync/SKILL.md)，通过项目信任检查发现，Setup 不负责安装或更新该技能。凭据、缓存和其他私有 `.astra` 状态保持本地且被 Git 忽略。

<a id="calendar-and-reminders-macos"></a>

## 日历和提醒事项（macOS）

在 macOS 上，`calendar` 工具通过电脑助手的 EventKit 模式读取「日历」和「提醒事项」App（先用
`scripts/build_macos_computer_helper.sh` 构建助手）：某段时间里的日程、未完成的提醒事项、日历和列表的名字。
添加日程或提醒事项、把提醒事项标成完成，每次都会弹出审批卡；不会删除任何内容。带时间的提醒事项会附带闹钟，
所以其他设备上的「提醒事项」也会准时提醒。希望由 Astra 自己到点推送时，用 `jobs` 工具。

助手以自己的进程回答日历请求，所以第一次使用时 macOS 会询问是否允许 **AstraMacComputerHelper** 访问日历或
提醒事项，开关在「系统设置 > 隐私与安全性」里。助手是临时签名的，重新构建后可能会再问一次。带
`--read-calendar`（`jobs` 工具里是 `read_calendar`）的定时检查可以读日历，但不会添加、修改或完成任何内容，
也不会触发系统询问。邀请和共享列表里可能有别人写的文字，所以和邮件一样，读过日历的那一轮里保存记忆需要你批准。
Windows 和 Linux 没有日历工具。

### 输入与渠道范围补充

- API 的 `astra` 是实际配置模型的别名，未知模型返回 400。无 session_id 时使用客户端完整的
  system/developer、user/assistant 文本历史和用户 image_url，支持纯图片消息。外部工具执行历史、
  未支持的内容类型明确返回 400；带 session_id 时只接收一条新用户消息，避免重复导入历史。
  响应回报实际模型和可得的 provider 用量；未知用量为 null。流式可用 stream_options.include_usage。
- QQ 必须在 allow_users 中列出允许聊天的联系人；空名单不再接纳所有人。普通联系人只可聊天及
  读取公共网页，不可读写本地文件、历史、记忆，也不可委派。owner_users 显式授予私聊本机能力，
  owner 不必重复列入 allow_users；群消息始终采用普通聊天能力。撤销 owner 后使用新的受限会话，
  不载入旧 owner 历史。WeChat 默认扫码用户的现有接纳规则不变。
- 网页抓取在每一跳请求前校验并固定目标地址，限制传输和解压体积；fetch_url 访问本机或内网时
  请求明确的 origin 审批，不能沿重定向扩展授权。受信任的本地模型、搜索服务、MCP 配置仍用各自
  的连接规则；缺少必需的 httpx 时，网页读取安全拒绝，不退回未校验的抓取器。
