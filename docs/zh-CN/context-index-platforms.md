# macOS 与 Windows 上的 Context Index

[首页](../../README.zh-CN.md) · [文档导航](README.md) · [English](../context-index-platforms.md)

[macOS](#macos) · [Windows](#windows) · [数据准备与启用](#data-and-enabling)

Astra 在 macOS 上默认使用 MLX，在 Windows/Linux 上使用兼容 OpenAI 接口的 llama.cpp 嵌入服务。可用 `ASTRA_EMBEDDING_BACKEND` 显式覆盖平台检测。macOS 保留 `mlx-community/Qwen3-Embedding-4B-mxfp8` 模型和旧版默认索引 `.astra/context-vectors.db`。两端均可安装 `embedding` extra；MLX 仅在 macOS 安装，numpy 在两端均可用。

<a id="macos"></a>

## macOS

Astra 自带的 `embedding_worker.py` 持有 MLX 模型。同一运行目录、同一模型标识的本地会话共享一个 worker，新增会话不会重复加载一份 4B 权重。通信使用 Astra 代码和 Python 标准库提供的带认证回环连接，不需要额外记忆服务、常驻系统守护程序或第三方包。

已有向量文件时，启动 Astra 或显式开启推荐会请求后台预热，空闲退出后也能重新唤醒 worker。显式准备索引可以在没有向量文件时启动它。客户端每 30 秒检查一次 worker，健康检查不延长驻留时间。超过 `ASTRA_EMBEDDING_IDLE_SECONDS`（默认 900 秒，最少 60 秒）没有编码请求，worker 会退出并释放模型。查询不会等待模型加载。若首问到达时 worker 尚未就绪，本轮使用文本检索，客户端按需在后台重启 worker。

私有端点和令牌文件默认位于 `~/.astra/embedding-runtime`，可用 `ASTRA_EMBEDDING_RUNTIME_DIR` 修改。使用不同目录会产生独立 worker。查看状态：

```console
python -m agent.runtime.context_index.embedding_runtime status
```

该命令显示进程 PID、就绪和忙碌状态，以及 MLX 的 active/cache/peak 内存字节数，不会启动 worker。`stop` 通过认证请求关闭对应 worker；仍活跃的客户端可能在下次心跳时重新启动它，因此主动释放模型前应先关闭或暂停客户端。命令也接受 `--directory PATH`。

模型权重本身仍占约 4 GiB，共享只消除重复副本。日常编码一次处理一条、最多 512 token 的文本，并立即释放临时缓存。MLX 的 6 GiB 内存设置是调度参考，不是操作系统的硬上限。实际测量方法见[资源探测（英文）](../native-memory-recommendation.md#model-memory-and-multiple-sessions)。更新后应重启 Astra 会话；旧后端仍持有自己加载的模型。

<a id="windows"></a>

## Windows

记录前台应用活动请看 [Windows 活动记录](windows-activity.md)，使用独立的 `.\scripts\activity-control.bat` 菜单。嵌入服务菜单只控制模型服务，不切换活动记录。

双击 `.\scripts\embedding-control.bat` 可使用 Start / Stop / Status / Exit 菜单。关闭菜单不会停止后台服务；在终端执行 `.\scripts\embedding-control.bat start`、`stop` 或 `status` 可直接完成对应操作。它是可选的 Windows 辅助入口，macOS 启动不会调用它。

默认程序和模型路径分别是 `D:\llama-cpp\llama-server.exe`、`D:\llama-cpp\models\Qwen3-Embedding-4B-Q4_K_M.gguf`。其他安装位置可通过 `scripts/start-embedding-windows.ps1` 的 `-Server`、`-Model`、`-Port` 指定；停止或检查时也使用这些参数，并加上 `-Action stop` 或 `-Action status`。停止操作核验程序、模型、嵌入参数、端口和进程创建时间，不会批量结束所有 llama.cpp 进程或任意端口占用者。

下载官方 [Qwen3-Embedding-4B GGUF](https://huggingface.co/Qwen/Qwen3-Embedding-4B-GGUF)。启动脚本默认使用 Q4_K_M，在回环地址的 8088 端口启动隐藏服务。它不是开机启动任务，Windows 重启后需要重新运行。服务必须使用 `--embedding --pooling last`，不能把地址指向仅提供聊天的 llama.cpp 服务。多个 Astra 会话共享这个服务；Windows 不会启动 macOS 的 MLX worker。

向量服务每次启动都会生成新密钥并关闭 slots 接口。在即将启动 Astra 的 PowerShell 窗口运行启动脚本打印的命令，它会从 [Windows 当前用户的加密凭据](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.utility/export-clixml?view=powershell-5.1)读取密钥并设置 `ASTRA_EMBEDDING_API_KEY`。命令中不含密钥。服务重启后请重新设置，并在这个窗口启动 Astra。请使用支持 `LLAMA_API_KEY` 和 `--no-slots` 的 [llama-server 版本](https://github.com/ggml-org/llama.cpp/tree/master/tools/server)。

在本机不纳入 Git 的 `.env` 中填写以下设置。

```dotenv
ASTRA_EMBEDDING_BACKEND=llamacpp
ASTRA_EMBEDDING_BASE_URL=http://127.0.0.1:8088/v1
ASTRA_EMBEDDING_MODEL=Qwen3-Embedding-4B-Q4_K_M
ASTRA_EMBEDDING_TIMEOUT=2
ASTRA_CONTEXT_INDEX_SESSION_MS=450
ASTRA_CONTEXT_INDEX_SOURCE_MS=700
```

HTTP 客户端复用连接、绕过继承的代理设置，并检查输入顺序和向量形状；失败时退回文本推荐。需要认证的端点可设置 `ASTRA_EMBEDDING_API_KEY`。HTTP 超时和推荐汇总器的等待预算独立；嵌入服务不可用不应阻止正常对话。

HTTP 向量服务默认只允许本机回环地址和 `localhost`。指向其他地址时，Astra 使用字词匹配，暂停向量索引，并在日志中说明原因。日志不记录查询和服务地址。

如果要让局域网或其他受信任的服务器处理这些数据，在安装目录的 `.env` 中把 `ASTRA_EMBEDDING_ALLOWED_EXTERNAL_URL` 设成与 `ASTRA_EMBEDDING_BASE_URL` 相同的完整地址，包含协议、端口和路径，末尾斜杠可省略。该服务将能收到搜索和自动推荐的查询文本，以及建索引用的记忆、Wiki 页面、旧对话和已启用的活动记录内容。更换服务时需要重新授权。删除授权值即可恢复为只允许本机。修改 `.env` 后重启后端生效。

<a id="data-and-enabling"></a>

## 数据准备与启用

`/context-index session` 启用本地记录和会话推荐。文本检索不需要嵌入模型；准备好语义索引后，可增加表达不同但含义相关的候选。`/context-index all` 还会启用活动推荐。

`/context-index status` 显示后端及活动数据库、向量文件是否存在，不是服务健康探测。`/context-index why` 显示最近实际检索结果和超时情况；运行过语义通道时也分别展示其结果。

语义诊断中，`busy` 表示查询名额、编码客户端或本机模型进程正忙，`cold` 表示尚未就绪，`timeout` 表示已超时，`error (encode_error)` 表示编码失败。同一请求最多编码一次，各来源共享结果。快照加载完成时若请求已超时，就不再启动编码。遇到忙碌时保留已完成的文字结果，不额外排队或重试。

模型可主动调用原生 `context_inspect`，读取当前轮的推荐数量、预算、各条目的检索通道和有效句柄。它不加载模型、不读取档案，也不改变或重新执行检索。上一轮摘要单独显示，只含元数据；每轮最多四条推荐并不会改变 `context_open` 最多打开三个句柄的限制。详情见[注入检查（英文）](../native-memory-recommendation.md#inspecting-an-injection)。

会话读取保持只读。局部匹配按共同的查询字符覆盖规则排序，会话和原生活动检索复用 trigram 索引，会话检索另用字符对索引查找两字中文词，并在限量前应用精确目标的边界条件。两端使用 Python 和 SQLite，无需新增服务；字符对表由 Session Recall 在首次使用时于自身的存档中建立。选择器按请求对应的配置档工作。独立语义任务超时时，已完成的文本结果仍可使用。

长短词混查时，只命中短词的记录也可能满足要求。会话和活动摘要可以用 trigram 索引跳过不可能命中的长词，命中后仍按原文核实。索引已标记失效、区分大小写、缺少必要的元数据或触发器、条数与原表不符时，都会跳过这项逐词优化。缺少元数据的旧会话库仍保留原有的整行筛选，前提是查询必须命中长词，且索引类型和条数符合要求。短标识符仍按完整的 ASCII 词边界匹配。

上面的预算参数属于本机调优，两端默认会话预算仍为 75 ms、汇总器预算为 200 ms。活动检索会在其 75 ms 读取预算内为后续独立通道预留时间，并保留中断前已完成的结果。诊断分别报告档案错误、语义错误和允许展示的阶段计时；读取超时不能直接证明嵌入后端不可用。

自动会话读取每 2,000 条 SQLite 指令检查一次截止时间。会话、记忆和活动的向量快照在内存中保存每行的 L2 范数，过滤时与矩阵同步选行，换版时一起失效。历史分页仍按需计算。磁盘格式和相似度门槛不变，无需重建索引。

活动历史是独立数据。Git 同步不会复制活动档案、模型权重、本地配置或向量索引。活动数据库不存在时，该来源报告 `absent`，不会因此启动桌面记录。启用前可导入兼容档案，或设置 `ASTRA_CONTEXT_INDEX_ACTIVITY_DB`。从活动摘要建立向量：

```console
python -m agent.runtime.context_index.vector_indexer --activity-db PATH_TO_ACTIVITY_DB
```

会话和结构化记忆向量在同一模型专用向量文件中使用自己的表，不依赖活动档案或桌面记录。后端可用时，在 Windows 已激活的 `.venv` 或 macOS 环境中运行：

```console
python -m agent.runtime.context_index.semantic_indexer
```

默认每个来源最多编码 128 条有变化的记录，从最新的开始。`pending` 非零时可继续运行，或在显式维护时把 `--max-encode` 设到最多 100,000。`--sessions-db`、`--memory-db`、`--vectors-db` 可覆盖路径；`--source session` 或 `--source memory` 可限制范围。`--rebuild --max-encode 100000` 会重新编码整个索引范围：最新的 5,000 条记忆记录，和最多 100,000 条最新的会话消息。模型标识变化时应使用独立向量文件；不同仓库或档案路径属于不同范围，单独复制向量文件不会让原证据在另一处自动可用。

启动时，后台维护线程等预热结束再跑第一轮，等待期间不占写锁，也不阻塞查询。后端就绪时，每 30 秒为每个来源维护最多 16 条变化记录。同一向量文件同时只有一个后台维护者，每编码一条就提交进度。各进程在写锁之外自行预读会话和记忆快照，每个来源每轮按 2 秒预算执行，放入缓存前再次检查版本和取消状态。缓存最多保留 4 份快照。交互式读取和推荐的等待预算仍分别为 75 毫秒和 200 毫秒。

活动、会话、记忆（含 Wiki）分别记录向量版本。更新活动向量后，可以继续使用已预读的会话和记忆快照。旧库的只读查询沿用数据库文件、WAL 和全局版本检查，写入端首次打开对应表时自动升级，无需重新编码。首次建好索引后重启 Astra。设置 `ASTRA_CONTEXT_INDEX_EMBEDDING=off` 可仅使用文本检索。

索引器加载项目 `.env`。HTTP 模型标识对应独立的默认向量文件名；即使向量维度相同，文件元数据也会拒绝模型标识不匹配。让 `ASTRA_EMBEDDING_MODEL` 与实际模型和量化版本一致，更换时使用新标识/路径。没有元数据的旧 MLX 索引仅允许由 MLX 读取，不能通过显式路径覆盖让 GGUF 后端复用它。

修改 `.env` 后重启 Astra，重新加载进程级后端和偏好。推荐管线在两个平台上均为 Astra 原生实现；查询只使用已预热实例，编码并发受限，冷启动或忙碌时使用文本路径。共享预算、反馈和回归命令见[原生记忆推荐（英文）](../native-memory-recommendation.md)。

<a id="explicit-memory-search"></a>

## 主动记忆搜索

`memory(action="search")` 默认使用混合配方 B。搜索用倒数排名融合（RRF）合并词法命中和本地向量命中，向量余弦门槛为 0.75。R1 在严格词法查不到结果时，把最低匹配词数降到一个。工具核对当前版本、作用域和有效期后，最多返回八条记忆。

| 配置 | 默认值 | 作用 |
| --- | --- | --- |
| `ASTRA_MEMORY_SEARCH_MODE` | `hybrid` | 只认小写的 `lexical` 和 `hybrid`。未设置或值不识别时使用 hybrid。 |
| `ASTRA_MEMORY_SEARCH_FUSION` | `rrf` | 选择排名融合或分数融合 `score`。 |
| `ASTRA_MEMORY_SEARCH_MIN_SIMILARITY` | 0.75 | 向量命中的最低余弦相似度。 |
| `ASTRA_MEMORY_SEARCH_FUSION_ALPHA` | 0.7 | 分数融合时余弦的权重。 |
| `ASTRA_MEMORY_SEARCH_FUSION_THRESHOLD` | 0 | 分数融合的最低得分。 |
| `ASTRA_MEMORY_SEARCH_RELAXATION` | `r1` | `r2` 仅供对照实验，在融合结果为空时放宽词法。 |

设置 `ASTRA_MEMORY_SEARCH_MODE=lexical` 可恢复 M1.3 之前的搜索结果和顺序。返回前仍会核对记录，丢弃在此期间修订或过期的条目。显式设置 `ASTRA_CONTEXT_INDEX_EMBEDDING=off` 也会进入 lexical 模式，空结果沿用词法提示。嵌入已开启、编码器或索引暂不可用时（包括超时和读错），搜索返回词法结果，并在空结果时说明本次只按字词查询。

每个进程中，主动搜索和 Context Index 共用两个查询编码名额。编码器内部使用不等待的锁，同时到达这把锁的请求中，至多一个能用上查询向量，其余请求本次只按字词查。

配方 B 的证据仅来自开发集。热态模型查询的可达 R@8 从 33.65% 升到 37.41%，提高 3.76 个百分点，成对差值的 95% 区间为 +0.77 至 +6.98 个百分点。B 通过全部 11 项护栏。分数融合配方 C 的总体召回达到 48.87%，其中 `implicit_need` 从 5.21% 降至 0%，未通过该项护栏。

在开发集合成档案热态下，用共享 MLX Qwen3-Embedding-4B-mxfp8 现场逐条编码模型查询，测得工具端到端 p95 如下，单位为毫秒。

| 记录数 | 背景 | 词法 | 混合 B | 增量 |
| --- | --- | ---: | ---: | ---: |
| 500 | ordinary | 6.43 | 67.63 | +61.20 |
| 500 | near | 6.37 | 69.29 | +62.92 |
| 2,000 | ordinary | 12.73 | 71.44 | +58.71 |
| 2,000 | near | 12.42 | 72.17 | +59.75 |

四格增量均在 100 ms 上限内。

<a id="explicit-session-search"></a>

## 主动会话搜索

`session_search` 先按字词搜索。普通查询没有命中，或子串搜索已放宽到只需命中任意一个词时，hybrid 模式可以按含义补查。显式 FTS5 语法和指定 `sort` 的查询沿用原搜索路径。

子串搜索按字面匹配 `_`、`%` 和反斜杠。hybrid 模式下放宽到任意词后，工具可以利用三元全文索引，把包含 `my_config`、`useEffect` 等完整标识符的记录排在前面。其余位置按时间从新到旧补齐，给未重复名称的后续更正留出空间。中英混写中的普通英文词和裸写的 `follow-up` 等连字符词不享受这种优先排序。索引不可用时沿用原子串搜索顺序。

放宽到任意词后，已有 3 条有效字词命中就跳过查询编码。请求少于 3 条时，以请求条数为准。只计算主结果的摘要。仅匹配英文停用词的摘要不计入，单个汉字仍算有效。

此时若继续补查，混排的字词通道也只需命中一个词，按完整词过滤英文停用词，仅查一次。`my_config`、`on-call` 等标识符保持完整，向量通道仍使用传入的查询原文。

没有通过复核的向量命中、排在最前的向量命中已在原结果或邻文中完整展示，或混排没有新增命中时，仍返回原字词结果。其余情况下，混排可能替换原来的字词命中，包括小型档案中唯一的字词命中。

采用混合排序时，返回值带有 `matching: "closest"` 和解释结果的 `matching_note`。向量覆盖不完整时，说明会给出覆盖起始日期。

hybrid 模式下，普通查询省略 `window` 时，重叠的上下文按消息 ID 去重。命中消息并入相邻窗口时会保留原时间戳。如果开头的摘录不含匹配内容，还会保留命中片段。省下的空间可用于展示其他命中和更完整的命中正文。只有一条命中且结果条数上限允许时，前后可各多读一条，从 3 条增至 4 条。长消息的近似匹配摘录可以在原有字数内移动，优先展示包含更多不同查询词的片段，覆盖相同时取靠前的片段。显式指定 `window` 时，仍按指定范围逐条返回。

`context_open` 优先展示命中消息和相关更正。同一次打开多个会话片段时，重叠的相邻消息只展示一次。每轮仍限 2 次调用，共用 2,000 token。

| 配置 | 默认值 | 作用 |
| --- | --- | --- |
| `ASTRA_SESSION_SEARCH_MODE` | `hybrid` | 只认小写的 `legacy` 和 `hybrid`。未设置或值不识别时使用 hybrid。 |
| `ASTRA_SESSION_SEARCH_MIN_SIMILARITY` | 0.60 | 向量命中的最低余弦相似度。 |
| `ASTRA_SESSION_SEARCH_FUSION` | `rrf` | 使用倒数排名融合，也可选择分数融合 `score`。 |
| `ASTRA_SESSION_SEARCH_FUSION_ALPHA` | 0.7 | 分数融合时余弦的权重。 |
| `ASTRA_SESSION_SEARCH_FUSION_THRESHOLD` | 0 | 分数融合的最低得分。 |

设置 `ASTRA_SESSION_SEARCH_MODE=legacy` 可逐字节恢复原来的输出。进程内没有就绪的编码器时，工具直接返回原字词搜索结果。这包括嵌入已关闭、Windows 没有安装向量模型、模型仍在加载三种情况。

每个进程中，会话搜索、`memory(action="search")` 和 Context Index 共用两个查询编码名额。编码器一次处理一个查询。并发的会话搜索拿不到编码时，保留原字词结果，可能为空。

会话向量最多覆盖最新的 100,000 条符合条件的消息，更早的消息仍可按字词查找。如何用 `--max-encode` 补齐覆盖，见[数据准备与启用](#data-and-enabling)。

以下开发集结果和耗时来自先前仅在字词零命中时补查的版本。热态模型查询的注入可达 R@3 从 58.33% 升至 63.27%，提高 4.94 个百分点，配对差值的 95% 区间为 +1.89 至 +8.49 个百分点。0.60 门槛通过全部九项护栏。误注入上升 3.47 个百分点，near 背景误选上升 4.78 个百分点，均在各自 5 个百分点的上限内。0.55 门槛下误注入上升 18.75 个百分点，超过上限。本轮没有使用保留集评估。

下表是热态合成档案上使用共享 MLX Qwen3-Embedding-4B-mxfp8 worker 测得的工具端到端 p95，单位为毫秒。两种模式使用同一条模型查询配对，只统计默认模式实际调用补位检索的配对。目前放宽到任意词的查询也可能产生这项开销，即使最终保留了原字词结果。

| 档案规模 | 背景 | Legacy | 默认 | 增量 |
| --- | --- | ---: | ---: | ---: |
| 500 | ordinary | 1.12 | 60.73 | +59.61 |
| 500 | near | 0.95 | 60.62 | +59.67 |
| 2,000 | ordinary | 1.46 | 64.73 | +63.27 |
| 2,000 | near | 1.41 | 63.62 | +62.21 |

模型查询和问题原文共八格，补位调用的 p95 增量均在 300 ms 上限内。

<a id="retrieval-defaults-and-rollback"></a>

## 检索默认值与回退

自动 Context Index 的两档配置适用于所有嵌入后端。规划结果的 `include_recent` 为真时使用时间档，例如只问日期、只说“继续”或询问刚才发生的事。日期之外还有话题的问题、其余请求和没有规划的调用使用默认档。

| 档名 | 会话与记忆余弦门槛 | 融合 | α | 融合阈值 |
| --- | --- | --- | --- | --- |
| `time_anchored` | 0.75 | `rrf` | 0.7 | 0 |
| `default` | 0.60 | `score` | 0.8 | 0.55 |

显式设置的环境变量逐项覆盖两档的对应值。四项为 `ASTRA_CONTEXT_INDEX_MEMORY_MIN_SIMILARITY`、`ASTRA_CONTEXT_INDEX_FUSION`、`ASTRA_CONTEXT_INDEX_FUSION_ALPHA` 和 `ASTRA_CONTEXT_INDEX_FUSION_THRESHOLD`。`/context-index why` 显示档名、生效值、覆盖项和实际融合路径。

融合公式为 `fused = α·cos + (1 − α)·词法覆盖率`。没有存储向量的候选直接按词法覆盖率计分。没有查询向量时使用 RRF 排名融合，包括冷启动、编码超时、后端尚未就绪和设置 `ASTRA_CONTEXT_INDEX_EMBEDDING=off` 的请求。

活动向量通道接纳余弦相似度达到 0.25 的摘要。请求走分数融合时，各通道的活动候选都参与评分，包括 recent 候选。选择器会丢弃低于该请求融合阈值的候选，默认档阈值为 0.55。活动来源的质量证据来自合成查询的回归检查。

默认档的四项取值在开发集选出，并在所有请求统一使用这组取值的保留集运行中得到确认。两次都用 `mlx:mlx-community/Qwen3-Embedding-4B-mxfp8`，即 `embedding_identity()` 的返回值，向量为 2,560 维。按请求分流的验证范围为开发集对照和合成活动检查。llama.cpp 的 GGUF 模型（含 Windows 默认的 `Qwen3-Embedding-4B-Q4_K_M`）和其他嵌入模型仍待验证。换模型或在 Windows 上使用前，请先跑[质量回放（英文）](../native-memory-recommendation.md#quality-replay)，或应用下面的完整 B0+ 回退配置。

### 只恢复 RRF

```dotenv
ASTRA_CONTEXT_INDEX_FUSION=rrf
```

此设置用于单独排查融合。两档都使用排名融合，默认档的会话和结构化记忆向量门槛仍为 0.60，时间档为 0.75。此前 A1-060 对所有请求统一使用 RRF 和 0.60 门槛，在开发集热态上有四项护栏未通过。

- ② 应拒答误注入从 78.12% 升至 82.29%。
- ⑤ 类别护栏中的 `scope_isolation` 误注入从 89.58% 升至 97.92%。
- ⑦ 平均注入 tokens 从 188.24 升至 239.36。
- ⑨ 规模 500 的召回为 58.63%，规模 2000 为 51.75%，按显示精度相差 6.88 个百分点。

### 完整恢复 B0+

设齐四项即可恢复 M1.2 之前的检索行为。这组配置已按回放比较规则在开发集上与 B0+ 逐行核对。

```dotenv
ASTRA_CONTEXT_INDEX_MEMORY_MIN_SIMILARITY=0.75
ASTRA_CONTEXT_INDEX_FUSION=rrf
ASTRA_CONTEXT_INDEX_FUSION_ALPHA=0.7
ASTRA_CONTEXT_INDEX_FUSION_THRESHOLD=0
```

α 和融合阈值只在分数融合时生效。这里列出全部四项，便于完整回退。

<a id="memory-change-notes"></a>

## 记忆变更注

Context Index 和 `context_open` 可以在历史用户消息旁显示后续修订。提示措辞取决于旧版本与消息的关联，
即使后来改用另一个入口修订也一样。

- 后台记忆整理用 `archive:<消息编号>` 记录提案依据。
- 前台 `memory` 保存或修订时，用 `turn-archive:<消息编号>` 记录写入所在的用户回合。
  例如，搜索历史后保存的答案会关联到当轮提问，不能据此认为用户在提问中确认了答案。
  归档库在首次初始化或升级时生成稳定标识。前台写入时，用该标识、会话、消息编号、时间和原文计算指纹，随这一版记忆保存，不另存用户原话。
  同库同会话及分支内无法唯一确认归档用户消息，或中途插话导致归属不明时，沿用原有的本地位置记录。
  读取时重新核对指纹。原库搬迁后仍能识别，换库、原消息被改写或旧记录缺少指纹时，不显示这条关联的修订提示。旧记录不回填。

读取时核对用户消息、会话和时间，沿修订链查找唯一有效且当前工作区可见的接替记录。
同一条消息上连续修改不提示。以后在另一轮修订时，同一消息指向同一接替版本只提示一次。
已置顶、冲突待定、已遗忘或已到期的接替记录不显示。变化只适用于该条记忆，从所示日期起生效，其他事实和更早的取值不受影响。

`session_search` 的命中或相邻窗口中的用户消息可带 `later_memory`，给出日期、接替记录 ID 和摘要。
只有前台写入轮次关联会附加 `"link": "saved_in_turn"`。

stale-v1 评测区分以下六种情况。S 表示会话消息，R 表示结构化记忆记录。

| 机制 | 旧消息是否有注及原因 |
| --- | --- |
| `SR>R` | 旧消息是旧记录的来源，旧记录有合格的接替记录。注指向接替记录。 |
| `S>R` | 旧值只在消息中。缺少能把旧消息连到新记录的旧记录。 |
| `S>S` | 新旧值都只在消息中，没有可追踪的记录。 |
| `SR>S` | 旧消息有对应记录，但该记录仍然有效。新值只在后来一条消息中。 |
| `R>R` | 记录已被修订，但旧值没有对应的归档消息可以加注。 |
| `expired` | 事实已经到期，没有接替值。 |

记忆变更注默认开启。只有小写的 `ASTRA_CONTEXT_INDEX_MEMORY_CHAINS=off` 才会关闭，每次调用都会读取开关。
Context Index 构建时，只有开关开启、有记忆库路径、会话来源为本地归档读取器，且选取结果中有会话消息，
才会为**解析修订链**读取记忆库。解析发生在排序之后。
构建和 `context_open` 的解析预算都是 30 ms，`session_search` 为 50 ms。超时就返回选好的证据，省去本次变更注。

每个 Context Index 块的注及说明最多额外占用 280 字符和 140 个估算 token。接替记录已经单列时，注给出日期和 handle，省去重复的摘要。
超出额度时先缩短摘要，再从排名最低的一行开始去掉注。设为 `off` 可恢复加注前的输出，来源消息索引保留。
在 stale-v1 开发集回放中，回退后的 24,696 行与加入变更注前逐行相同。

### 评测

下表列出当前值问题中、存在修订链的那一部分。数值为加注后作答正确率的配对差，单位是百分点，方括号内为 95% 置信区间。

| 合成数据集 | 原评分口径 | 只判最终答案 |
| --- | ---: | ---: |
| stale-v1 开发集 | +34.03 [20.83, 47.92] | +35.07 [22.92, 47.92] |
| stale-v1-h2 保留集 | +21.53 [11.81, 32.29] | +22.22 [12.50, 32.64] |

按原评分口径，**过去取值、未变事实、到期后正确拒答**三项在开发集上分别变化 −0.28、0.00、0.00 个百分点，
在保留集上分别变化 +0.14、−0.14、0.00 个百分点。只判最终答案时，开发集三项分别为 −0.42、0.00、0.00，
保留集分别为 +0.14、−0.14、0.00。两个口径都满足预设条件。数据全部为合成数据，作答模型只有 DeepSeek Flash。
端到端作答质量只测了 Context Index。`context_open` 和 `session_search` 的注通过回放核对。

前一轮回放中，开关两档的选取和顺序相同，去掉注和说明行后块的内容逐字节相同。
保留集规模 2,000、热态下的构建 p95 多出 2.29 ms，链解析超时 0 次。

按规定整格复跑出错行后，stale-v1 开发集默认档的 24,696 行全部与显式开启参照相同，
回退档的 24,696 行全部与关闭参照相同。r2 开发集的 37,800 行全部与显式开启参照相同。
取首跑的 2,000 规模热态格子，Context Index 构建 p95 在默认档为 30.65 ms，在回退档为 31.09 ms。
默认档 392 次构建中，链读取超时为 0 次。

合成归档包含 2,000 个会话、100,000 条消息。每个记忆库在下表的基础记录之外另加 200 条修订链。
表中为完整链读取的单线程 p95，单位为毫秒。每格预热 20 次，再测 300 次。
6 个消息 ID 使用 Context Index 的 30 ms 预算，21 个 ID 使用会话搜索的 50 ms 预算。

| 基础记录数 | 6 个 ID，有索引 | 6 个 ID，无索引 | 21 个 ID，有索引 | 21 个 ID，无索引 |
| ---: | ---: | ---: | ---: | ---: |
| 1,000 | 0.67 | 0.81 | 0.87 | 0.95 |
| 10,000 | 0.70 | 1.61 | 0.87 | 1.77 |
| 50,000 | 0.73 | 5.74 | 0.97 | 5.99 |
| 200,000 | 0.83 | 21.79 | 1.82 | 22.54 |

有索引的 8 个单线程格均满足 5 ms 的 p95 上限。四线程同时读取 20 万条基础记录时，有索引的 p95 在
6 个和 21 个 ID 下分别为 3.41 和 6.00 ms。两个线程档合计 4,800 个配对，有无索引返回的注全部相同，超时为 0 次。
