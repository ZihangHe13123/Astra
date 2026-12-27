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

Windows 上 `environment=auto` 把 Linux 风格的命令（`ls`、`grep`、`/tmp/...`）交给 WSL Bash，其余交给 `cmd.exe`。
没有安装 WSL 发行版的电脑上，所有命令都在 `cmd.exe` 运行，工具说明也会这样告诉模型；此时 `environment=wsl` 会被拒绝并说明原因。
Astra 启动时从当前用户的登记信息读取一次已安装的发行版，装好新的发行版后需要重启 Astra。
`AGENT_WSL_DISTRO` 里的名字只有在该发行版确实已安装时才算数，Docker Desktop 自带的发行版不算。

进程回执提供 `output_reader`，其中含 `process_read`（子代理为 `delegate_read`）及可直接调用的参数。
前台输出被截断时也保留进程读取句柄，无需为了读日志扩大文件工具的允许目录。

前台运行到达沙箱时限被停止时，会返回停止前已写出的内容并标为部分结果，同时说明如何在不受该时限约束的方式下重跑。因到达时限、`process_cancel` 或停止当前轮而被停止的运行，会连同它启动的进程一起停止（macOS 和 Linux 上是它的进程组，Windows 上是进程树）；自行转到别的会话的进程够不到，超时结果会注明是否还有这样的进程占着输出。Minimal 模式的 `bash` 命令超时时返回已打印的内容，shell 会被重置（取消 `bash` 调用时也一样），下一次结果会说明这一点。失败文本超过内联上限时（例如一次失败的测试运行）只保留开头和结尾，全文另存，路径写在结果里。

<a id="minimal-bash-environment"></a>

## Minimal 模式的 Bash 环境

Minimal Mode 的 `bash` 工具保留一个持久交互式 Shell，工作目录和导出的变量会跨调用保留。Windows 使用 WSL Bash，需要已安装的发行版；macOS/Linux 使用原生 Bash，并报告中性的 `posix` 环境。

每条命令默认超时 300 秒。跨平台配置 `ASTRA_PERSISTENT_BASH_TIMEOUT` 优先；只有未设置它时才读取旧 `ASTRA_WSL_PERSISTENT_TIMEOUT`。后者虽然名称含 WSL，仍兼容 WSL 和原生主机。

<a id="host-filesystem-access"></a>

## 主机文件访问

### Native 工作区边界

`/sandbox native` 在 macOS 使用 Seatbelt，在 Linux 和 WSL2 使用 bubblewrap。Native 会隐藏落在可写根里的同仓库其他已登记工作树。直接打开某个工作树时，该工作树可写，共用 Git 元数据只读。

macOS 上的 `/sandbox status` 会列出 Native 能找到的开发命令、只有宿主能找到的命令和未找到的命令。检查只查路径，不会启动程序。替换工具后可用 `/sandbox native` 重新验证。除原有系统路径外，Native 还会检查 `~/.local/bin`、`/usr/local/bin` 和 PATH 中选定的 nvm、fnm 或 Volta 版本目录，识别 Node、npm、npx、pnpm、uv 和 uvx。符合条件的程序及其所需的 npm 或 pnpm 包以只读方式提供。无法核验的启动脚本、其他用户可写的安装和受保护位置不会获得额外读取权限。

程序仍使用临时主目录和受限环境。命令可见时，缺少依赖或网络权限仍可能导致运行失败。

macOS 上，程序可以使用 Python 进程池。`tsx` 等工具可以在自己的临时目录里监听和连接 Unix 套接字。获得网络代理许可的命令只能连接代理套接字。安装了命令行工具的 SDK 后，Astra 会为 C、C++ 和 Swift 设置 `SDKROOT`。每次运行都从空的编译缓存开始，Swift 编译可能较慢。

Astra 从 `.env` 读取的密钥不会随环境变量传给沙箱监督进程和其他子进程。[MCP 服务](integrations.md#mcp)需要逐个声明所需密钥。关闭沙箱时，本地命令仍能获得完整环境，包括这些密钥。

在 macOS 上，沙箱内的程序仍能读取同一用户其他程序的启动参数和启动环境。请避免在命令行参数或 Shell 导出变量中写入密钥。升级前已启动的长期后台进程需要重启才能应用这一变化。

#### Native 中的 Git

内置的状态、日志、差异、提交详情和分支查询在 Native 内运行。Shell 对 Git 元数据也只有读取权限。内置暂存、提交等写操作每次都申请一次宿主执行，可能运行仓库钩子或联网。请核对审批卡上的仓库和命令。即使使用 Auto、YOLO 或配置了 `AGENT_ALLOW_GIT_WRITE=1`，离开 Native 仍需本人确认。后续调用继续使用 Native，拒绝或失败时不会自动切到宿主重试。

获批的命令会带上当前工作区适用的全局 Git 身份。目标仓库的身份设置仍然优先。临时配置不包含全局别名、凭据助手、钩子和签名设置。

#### 为命令授权一个目录

说明任务需要读取的输入目录或写入的输出目录。Shell 或 Python 每次申请访问工作区外的已有目录时，都要在 `directory_access` 中提供真实绝对路径，例如 `{"path":"/path/to/input data","mode":"read"}`。选 `write` 表示可读写。本次进程及其子进程可以访问这棵目录树，网络、私有路径和 Git 保护仍然生效。文件工具的目录权限单独管理。持久 Bash 和 `unsandboxed` 调用不支持此参数。

手动和 YOLO 在扩大目录范围前会询问。Auto 可以根据任务判断是否需要只读目录。申请读写权限时，仍需在最新消息中明确写出该目录的完整绝对路径。审批模型会一并审查要运行的程序，每次只能批准一次调用。已有授权可以覆盖同一目录的同等或更小权限。本人可以在普通审批卡上选择仅一次、当前任务（如有）或当前会话。要跨会话为本项目保存权限，请亲自输入相应命令。

| 命令 | 效果 |
| --- | --- |
| `/sandbox allow read "/path/to/input data"` | 保存当前项目的目录只读权限。 |
| `/sandbox allow write "/path/to/output"` | 保存当前项目的目录读写权限。 |
| `/sandbox grants` | 列出已保存的项目目录，包括失效记录。 |
| `/sandbox revoke "/path/to/output"` | 移除该目录的项目授权，同时清除当前运行实例中的任务和会话授权。 |

授权时请使用目录的真实路径。撤销时也可以用指向该目录的符号链接。若输入的路径本身有授权，即使该目录已被删除或换成链接，也优先撤销原路径的授权。链接失效时，请用 `/sandbox grants` 列出的路径撤销。

工作区或目录被替换后授权失效。撤销对后续启动的进程生效，当前实例中该路径等待审批的请求也会失效。已启动的进程需要单独停止。

#### 在 Native 内离线安装依赖

在新对话中选择 `/sandbox native`，然后可以直接说“用 native_dependencies 预览 ui-core/package-lock.json，先不要下载”。确认清单后再说“按这份锁文件安装”，或指定“只用缓存离线安装”。工具搜索中的 `dependencies` 分类提供此功能。普通 Shell 命令仍遵守原来的网络限制。

| 操作 | 行为 |
| --- | --- |
| `plan`（默认） | 校验锁文件与项目缓存，列出缺少的制品、目标目录和计划指纹。不会下载或安装。 |
| `install` | 需要下载时，先请本人确认本次清单。宿主仅获取缺少的制品，校验通过后交给 Native 离线安装。 |
| `offline` | 只用当前项目的已验证缓存。缺少或损坏时停止，不会改用网络。 |

`lockfile` 使用工作区相对路径。先检查锁文件是否可信。哈希能核对下载内容和锁文件是否相符，无法判断包的代码是否可信。

- **npm** 支持版本 2、3 的 `package-lock.json`，需要同目录的 `package.json`。项目或本地关联包缺少清单时，`dependency_manifest_missing` 会给出需要恢复的文件在工作区内的相对路径。远程包必须锁定版本、官方 npm 地址和 SHA-512。支持工作区内可核验的本地包链接。Native 用临时 npm 缓存执行 `npm ci --offline`，会重建已有的 `node_modules`。默认关闭安装脚本。确有需要可明确请求 `allow_scripts=true`，经本人确认后仅在 Native 内运行。
- **Python** 支持单项目 `uv.lock` 的默认运行时依赖及其传递依赖。根据 Native Python 的版本、平台和 ABI 选择带 SHA-256 的 PyPI wheel，在项目的 `.venv` 里用 `uv` 离线安装。需要 Native 可用的 Python 和 uv。现有虚拟环境必须与所选解释器版本匹配。WSL2 还需要发行版的系统 Python 能加载 packaging 或 pip 自带的 packaging。

下载、重建已有安装目录或启用脚本时，即使在 Auto 和 YOLO 下也需要本次确认。一张卡覆盖同一计划。缓存按工作区、项目目录身份和来源隔离。安装进程只能看到本次所需的只读副本。更换锁文件或沙箱后原审批失效。单件制品上限 128 MiB，每次最多 2,048 件、合计 512 MiB。

首版仅支持官方 HTTPS 制品地址。私有源、Git 依赖、源码构建和安装脚本的二次联网下载不在此范围。安装失败后先检查目标目录，程序不会自动重试或切换到宿主安装。

#### 本机预览和本地 API

在新对话中选择 `/sandbox native`。可以直接说“在 Native 内构建这个 Vite 项目，把 dist 预览 10 分钟，回复后保留链接”。按需加载工具时，`tool_search` 的 `local_dev` 分类提供 `native_preview` 和 `native_local_http`。

**预览构建产物。** 静态网站可以直接指定含 `index.html` 的目录。Vite、React 等项目先用自己的构建命令生成 `dist` 或 `build`。每次启动都要本人确认。Astra 把确认过的网页资源快照发布到 `127.0.0.1` 的临时端口。页面脚本会在打开链接的浏览器中执行，请只预览可信内容，勿转发含随机访问路径的链接。

| 操作 | 用法 |
| --- | --- |
| 启动 | `native_preview` 传入 `action=start` 和工作区内的相对目录 `directory`。默认有效 600 秒，最多 1,800 秒。 |
| 仅限任务 | 默认 `lifetime=task`，当前任务结束即关闭。适合助手在同一轮里检查页面。 |
| 留给本人查看 | 显式选择 `lifetime=session`，成功回复后可继续查看。到期、会话关闭或切换后端都会停用。取消任务会回收该轮的新预览。 |
| 查看和关闭 | 输入 `/sandbox previews` 查看当前对话分支的编号、链接和剩余时间，用 `/sandbox stop-preview <编号>` 立即关闭。助手也可以使用 `list` 和 `stop`。 |

只提供 HTML、CSS、JavaScript、常用图片、字体等静态资源。隐藏目录、依赖目录、链接、源码映射和普通 JSON 配置文件不发布。每份快照最多检查 4,096 项、单文件不超过 16 MiB、总计不超过 64 MiB。修改源文件后重新构建并启动新预览。此功能不提供 Vite 热更新。

**前后端联调。** 启动时可以附带一个 `api_url`，例如 `http://127.0.0.1:3000/api/items`。页面使用 `fetch('/api/items')` 即可获得该接口的 JSON。只允许指定路径的 GET，每份预览最多 120 次，不带查询参数、不转发浏览器请求头或 Cookie。服务更换或停止后需要重新确认。

**单次请求。** 告诉助手“用 native_local_http 读取 http://127.0.0.1:3000/api/items”。只支持本机 IPv4 回环上可核验的独立 HTTP 服务，地址要写明端口。可用 `localhost`，它固定指向 `127.0.0.1`。不允许通配监听、管理端口、外部域名、内网地址、认证头或重定向。响应限 1 MiB 的文本或 JSON。POST、PUT、PATCH 可以带不超过 16 KiB 的 JSON 对象。

只有用户本轮明确写出完整地址、无查询参数和请求体的 GET 或 HEAD，才可交给 Auto 单次审核。带查询参数的读取和 POST、PUT、PATCH、DELETE 需要本人确认。YOLO 不会跳过本机服务授权。这些操作不会给 Native Shell 或 Python 开放宿主网络。写请求超时或断开时，先核对服务端结果，避免重复提交。

#### 单次公网 API 请求

在新对话中选择 `/sandbox native`，可以说“用 native_public_http 读取 https://api.example.org/v1/items”。把示例地址换成你要访问的公开接口。按需加载时，该工具位于 `tool_search` 的 `public_api` 分类。宿主只代发这一次请求，Native Shell、Python 和子进程继续断网。

| 请求 | 审批方式 |
| --- | --- |
| 本轮用户消息明确写出完整地址，443 端口，GET 或 HEAD，无查询参数和请求体 | Auto 可以审核这一次读取。私有内容外发检查和安装级拒绝规则仍然生效。 |
| 8443 端口、带查询参数的读取、POST、PUT、PATCH 或 DELETE | 需要本人核对完整地址、方法及要发送的内容。 |

手动和 YOLO 模式均需本人确认。每次只能允许一次或拒绝，授权不跨请求复用。批准后才解析域名。会话结束、切换沙箱或审批模式都会使等待中的请求失效。

- 只接受 HTTPS、全小写 ASCII 公网域名、443 或 8443 端口。地址最多 512 个字符，使用普通路径和简单查询参数。拒绝 IP 字面量、百分号编码、凭据、自定义请求头和重定向。所有 DNS 结果都必须是公网地址，连接时固定所选地址并核验原域名的 TLS 证书。
- 仅 POST、PUT、PATCH 可带 JSON 对象，上限 1,024 字节。请先核对外发内容，避免在路径、查询或请求体中放入秘密。工具会拦截常见凭据格式，无法识别所有私人信息。
- 仅返回 HTTP 状态、媒体类型和最多 1 MiB 的未压缩文本或 JSON。响应按外部内容处理。写请求发出后若无法确认结果，请先核对远端状态，避免重复提交。

#### 给前台程序授权一个 HTTPS 来源

在新对话里选择 `/sandbox native`。例如，告诉助手“让 curl 在 Native 中通过读取代理访问 https://api.example.org/v1/items，仅本次允许”。请换成你信任的公开站点。Shell 和 Python 默认仍然断网。旧会话沿用原有工具定义，需要新建对话才能使用新参数。

给 `execute_shell` 或 `execute_python` 传入 `network_access: {"origin":"https://api.example.org"}`。来源只包含 HTTPS、完整小写 ASCII 域名和可选的 443 或 8443 端口。每次调用只指定一个来源，子域名和不同端口分别授权。省略 `foreground_yield_ms` 或填 0，程序运行到退出或超时。不能同时使用后台执行、额外目录授权、宿主执行、持久 Bash 或委派工作区。

**审批前请核对程序。** 程序和子进程可以通过路径和查询参数把可读的工作区数据发送给获批站点。即使只读请求也会外发数据。手动、Auto 和 YOLO 都需要本人首次授权。可以选择本次运行、当前任务（如有）或当前会话，任务和会话授权最长 30 分钟。后续调用仍须显式指定相同来源。需要独立审核的命令仍会询问。不会保存永久规则。

| 命令 | 效果 |
| --- | --- |
| `/sandbox network` | 查看当前工作区和对话分支的有效来源、范围和剩余秒数。 |
| `/sandbox revoke-network https://api.example.org` | 撤销该来源的授权及等待中的请求，运行中的程序也不能再发起新的访问。已经发出的数据无法收回。 |

**程序用法**　代理提供 `ASTRA_PROXY_URL` 作为请求基址，`ASTRA_PROXY_ORIGIN` 显示获批的上游。macOS 还需使用 `ASTRA_PROXY_SOCKET` 指向的私有 Unix 套接字。Linux 和 WSL2 使用本次运行独有的网络命名空间内的回环地址。保留基址原有路径，再拼接接口路径。以下示例在获批的程序内运行。

```sh
# macOS
curl -fsS --unix-socket "$ASTRA_PROXY_SOCKET" "$ASTRA_PROXY_URL/v1/items"
# Linux 和 WSL2
curl -fsS "$ASTRA_PROXY_URL/v1/items"
```

```python
import http.client, os, socket
from urllib.parse import urlsplit

url = urlsplit(os.environ["ASTRA_PROXY_URL"] + "/v1/items")
client = http.client.HTTPConnection(url.hostname, url.port, timeout=10)
if path := os.getenv("ASTRA_PROXY_SOCKET"):
    client.sock = socket.socket(socket.AF_UNIX)
    client.sock.settimeout(10)
    client.sock.connect(path)
client.request("GET", url.path)
print(client.getresponse().read().decode())
client.close()
```

```js
const http = require("node:http")
http.get(process.env.ASTRA_PROXY_URL + "/v1/items",
  { socketPath: process.env.ASTRA_PROXY_SOCKET }, res => res.pipe(process.stdout))
```

每次运行最多转发 32 个 GET 或 HEAD，响应限 1 MiB 的未压缩文本或 JSON。宿主固定上游来源，每次校验 DNS、TLS、权限和私有数据外发限制。不转发客户端请求头，不跟随重定向，不支持 CONNECT、凭据、通用 HTTPS_PROXY 或任意 TCP。需要写请求时，使用上一节的 `native_public_http` 单独确认。进程退出会关闭通道。不要保存或分享临时基址及套接字路径。

#### 隐藏历史目录

要隐藏历史产物，在安装级 `settings.json` 中配置 `native_sandbox.hidden_paths_by_workspace`。键是工作区的真实绝对路径，值是其下已存在目录的相对路径。

```json
{
  "native_sandbox": {
    "hidden_paths_by_workspace": {
      "/path/to/project": ["output/archive", "output/old-fixtures"]
    }
  }
}
```

子目录会话也会应用其可见范围内的归档设置。归档路径的各层必须是真实目录。额外可写根落在隐藏目录内时，Native 会拒绝启用。归档旁的输出目录仍可用于构建和测试报告。

Native 盘点可见目录里的嵌套 Git 元数据、受保护路径和硬链接。超过 50 万条目时，错误会列出截至中止时计数最多的目录。遇到无效的嵌套 Git 元数据时，会显示对应路径。

Native 在同一次调用的预检、审批和派发间复用盘点结果。派发前复核目录身份与安装级设置，准备或审批期间目录条目变化时重新盘点。`/sandbox status` 显示上次验证的时间和结果。需要立即验证时运行 `/sandbox native`。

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

同一任务内，Auto 可以复用审批模型对工作区外文件的只读授权。`read_file` 和 `stat_file` 分别按文件授权，`search_files` 和 `search_text` 分别按目录和文件筛选范围授权。换页或更换搜索词时，工具仍读取最新内容。敏感目标、带风险标签的批准和启用了 `include_ignored` 的搜索不复用。中途修改指令、更换目标或改变审批策略后需重新审批。

无卡模式下，若本地读取遇到审查超时、接口异常或无效输出，可交互的会话能转为人工单次确认。Native 只读目录申请也适用，批准前请核对整个程序。模型明确拒绝或无人可答复时，调用不会执行。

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

普通 Docker 沙箱把项目根目录已有的 `.git` 目录或工作树指针文件设为只读。子代理工作树也遵守这一规则。在容器里，即使批准了命令，也不能更新 Git 索引或引用。执行 `git reset --hard` 前，Astra 会提示这个限制。普通文件沿用工作区的读写设置，独立的 Git 工具仍按各自的规则申请审批。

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

文件工具访问配置范围外的路径或写入只读目录时，需要额外授权。手动档会弹卡询问，自动档先送审。YOLO 跳过申请授权这一步，缺少权限的操作会直接报错。受保护的路径仍有独立限制。

<a id="tool-policy-and-tracing"></a>

## 工具策略与追踪

`AGENT_TOOL_POLICY` 支持 `permissive`、`safe` 和 `locked`。在 safe/locked 模式下，可用 `/permissions allow <tool-name>` 为当前进程批准被拒绝的工具。

- `TOOL_MAX_INLINE_CHARS=12000` 是工具文字输出的内联长度。不超过它两倍、也不超过 `TOOL_MAX_FRESH_RESULT_CHARS` 的输出完整留在对话里。更长的输出完整保存到 `TOOL_RESULT_DIR`，持久历史中只留一份内联长度的首尾预览；紧接着的一次模型迭代最多能看到其中 `TOOL_MAX_FRESH_RESULT_CHARS=100000` 字符的完整内容，之后回到预览。回到预览会改写已经发出的消息，而被改写的消息之后的全部内容，服务商都要按未缓存价格重读；不到内联长度两倍的输出，预览省下的抵不上这次重读。工具自带上限时规则相同。base64/data URL 等不透明载荷不会作为大段文字内联。
- 使用中的对话里，旧工具结果保持读到时的样子：模型请求要么带完整结果，要么带历史里保留的预览。清理任何一条都会改写已经发出的消息，有提示词缓存的 provider 会把第一条被改动的消息之后的内容全部按未命中价格重读。实测到 2026-11-13 为止，DeepSeek Flash 未命中缓存的输入有 44% 来自清理，Claude Code 将近三分之一；每清掉约 2k token，就要重读约 2.1 万。长对话只靠历史压缩变短，即用摘要替换较早的部分。超过阈值而摘要又无法缩短时，才把已被取代的运行时快照和记忆快照（留着只为保持缓存前缀不变）撤掉，作为最后手段；对话本身不动。一轮的第一个请求在模型的压缩线压缩。一轮之内的请求，如果摘要能拿掉压缩线的四分之一以上（按压缩器的切分计划估算，不实际写摘要），也在压缩线压缩：拿掉的部分之后每个请求都不用再读。拿掉得更少时，要等对话超过压缩线三分之一才压缩，且不超过模型窗口在留出回答空间后能容纳的大小，这样历史已经摘要过的一轮长任务不会每碰到压缩线就改写一次；下一轮在压缩线压缩。如果压缩之后这一轮仍超过这三分之一（比如小窗口里贴了很长的请求），就等窗口快满时再压缩，不会每一步都重来；只有模型窗口确实装不下下一次请求时，这一轮才停下。缓存时效已知的 provider（Claude Code 是一小时）在缓存已经过期后的请求也在压缩线压缩，这时改写不再多花钱。摘要请求原样重复上一次请求，让模型从缓存里读完整对话；它可以超过压缩线，但要在模型窗口留出回答空间后装得下。装不下、窗口大小未知、provider 刚以过长为由拒绝，或对话超过压缩线而缓存已过期、中途换过模型时，改用最多 60,000 字符的摘录来写，长消息和工具结果会被截短，最早的内容会被略去。每次压缩都会在对话里写明摘要读的是完整对话还是摘录：读摘录时说明原因，读完整对话时说明有多少来自缓存（provider 没有上报就不写）；后端日志在 `method=summary` 之后记同样的内容。最近的消息逐字保留，按估算约 2 万 token，中文英文一样算。如果保留的部分从当前这一轮中间开始，这一轮的请求原文也保留，同一份摘要会一并写进这一轮前面做过的事；只能按摘录写时，这部分另写一份摘要。子代理的对话为了装进更小的预算而重建时，没有缓存可保：那里先删掉已完成的读取步骤、清理旧的读取结果，从最早的开始，直到不超过 `TOOL_RESULT_PROMPT_BUDGET_CHARS=24000` 字符，保留最近的 `TOOL_RESULT_KEEP_RECENT=5` 条。
- 压缩时保留最新一条真实用户消息的原文，即使只有一个字。模型总结较早的对话，根据用户的纠正、撤销和任务范围更新 `User Constraints`。旧会话的 `Protected Context` 仅作历史参考，程序不再按关键词筛选偏好。空间足够时，程序在保留的原始消息之后附上一条简短提醒（Recap），摘录当前请求和工具进展，以及摘要中的有效约束、关键决定、重要背景和剩余工作。以最新用户原文为准。下次压缩前移除旧提醒。
- 闲置压缩：Claude Code 对话在缓存过期前先写好摘要，缓存过期后再回来时对话就短了。后端在两轮之间检查桌面的对话和各个聊天的对话。一段对话的上一轮已经结束、且 54 分钟（`ASTRA_IDLE_COMPACT_AFTER_SECONDS=3240`）没有请求读过它的缓存时，如果压缩器的切分计划显示摘要能拿掉至少 `ASTRA_IDLE_COMPACT_MIN_GAIN=10000` 个 token（已扣除摘要本身的预算），就为它写一份检查点摘要：摘要请求要读一遍整段对话、再写出摘要，一小时内就回来的话就白写了。设置了 `ASTRA_IDLE_COMPACT_MIN_TOKENS` 时，还要求上一次请求不少于这个大小。摘要请求和历史压缩一样原样重放上一次请求，让 CLI 从缓存里读；绝不改用整段转写，那样要整段原价重读。上一次请求之后换过模型就不写。摘要放在历史旁边，历史本身不变；这次请求又让缓存多留一小时。下一轮只有在距最后一次读缓存的请求（摘要请求也算）一小时或更久之后开始、并且历史开头仍是被摘要的那部分时才用摘要：摘要替换那部分，其余逐字保留。否则丢掉摘要，对话完整继续。每次停顿只写一份。摘要连同它的请求读缓存的时间一起存进会话，重启后下一轮照同样的规则判断。打开对话时按写入时的样子还原（由几段文字组成的消息，比如文字加附图的文件名，保持原样），所以重启后历史和下一次请求与缓存所对应的完全一致。对话安静不到 54 分钟就重启的，不会写摘要：新进程没有上一次请求可以重放，重放一旦没命中缓存，花的比摘要省下的还多。写摘要期间开始的新一轮会打断它（模型客户端可能只有一个请求槽），十分钟没返回就放弃。如果 CLI 无法按轮次并带 Astra 的缓存断点接收这次请求，就根本不发送。只有模型窗口在留出回答的空间后还装得下时才发送：大小按 provider 报告的上一次请求加上新增部分计算，可以超过压缩线。因为这些原因没写成摘要时，后端日志里会有一条警告说明原因。写成的摘要在请求它的那一刻就算读过一次缓存。每份摘要的结果都记在后端日志里，以 `idle compaction: summary` 开头：没写成的是 `not written`，被取消的是带原因的 `cancelled`；写成的有一个 id（随摘要一起保存，重启后不变），先记 `ready` 和所属会话，之后在同一个 id 下记 `used`（前后的消息数和 token 数）或带原因的 `dropped`。摘要一旦留下就算写成，即使保存时这次尝试被打断也一样。因为缓存还在而丢掉的摘要会注明缓存是摘要请求续上的（上一轮在一小时或更久之前），还是上一轮留下的，这样就能拿摘要的花费和它省下的比一比。`ASTRA_IDLE_COMPACT_MIN_TOKENS=off`（或 `0`）关闭此功能，关闭前写好的摘要在那段对话的下一轮丢掉，不再使用。文本 CLI 和定时检查不参与。
- `TOOL_FAILURE_THRESHOLD=3` 在等价错误连续出现后打开单工具熔断，并禁用工具做最后一次综合回答。
- `PROMPT_CACHE_STABLE_TOOLS=1` 在工作会话中保持一份稳定的模型工具清单；预算和熔断仍在执行阶段检查，不在 ReAct 迭代间删除 schema。
- `ASTRA_TOOL_DISCLOSURE=deferred`（默认）时只发一小组常驻工具（`agent/runtime/tools/disclosure.py` 里的 `CORE_TOOLS`，个别对话类型再加几个）和 `tool_search`、`call_tool`；设为 `full` 则照旧发全部默认工具。其余工具照常注册、照常执行：`tool_search` 按功能族列出它们，并把完整定义作为结果返回；`call_tool` 再以工具本名运行它，审批、重复调用保护、事件和界面看到的都是这个工具。本对话里没拿到定义就调用的工具不会运行，结果里会把定义交给模型。一段对话的工具清单始终不变（见 specs/tool-disclosure.md）。
  工具搜索支持「邮件」「日历」「幻灯片」等中文关键词，精确名称优先。结果超过一页时，按提示的 `offset` 继续取定义。
  渠道会话提供文件发送，按需搜索在定时唤醒回合提供结果上报。全量模式会预留同一会话后续唤醒所需的上报工具。
  配置 Exa 后同时开放搜图和读候选图，打包安装提供随包依赖查询。
- 设为 `PROMPT_CACHE_STABLE_TOOLS=0` 后，可用 `TOOL_PROGRESSIVE_EXPOSURE=1` 恢复旧清单：每轮从核心工具开始，由模型用 `activate_tool_group` 打开其他工具组，以缩小首次未缓存提示，但会增加前缀缓存失效。
- `AGENT_TOOL_EXPOSE` 和 `AGENT_TOOL_HIDE` 接受逗号分隔的工具名。前者把默认不开放的工具加入清单，后者从清单中去掉默认工具；同一工具同时出现在两者中时保持隐藏。明确列出这些工具的模式和工作流仍可使用它们。默认不开放的工具有：
  - `conclave`（不开放也能用 `/conclave` 命令）、`notebook_execute`和 `project_verifier_init`；
  - `git_pull`、`git_reset` 和 `git_revert`；
  - `extract_url`、`browser_extract` 和 `search_status`（读网页用 `fetch_url` 和 `web_extract`，渲染页面用浏览器工具）。
- `skills_list(query=关键词)` 可搜索活跃与休眠技能。延迟披露模式下先用 `tool_search(family="skills")` 找到它。
- `AGENT_MAX_REACT_ITERATIONS=50` 为整轮设置粗粒度上限；`0` 表示无固定次数上限，重复调用、熔断、提示预算和取消检查仍有效。

`AGENT_TRACE_ENABLED=1` 启用 OpenTelemetry spans。安装 SDK 和 OTLP exporter 后，`OTEL_EXPORTER_OTLP_ENDPOINT` 指向 Phoenix 或其他兼容收集器。
