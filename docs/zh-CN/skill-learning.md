# 技能学习与手动检查

[首页](../../README.zh-CN.md) · [文档导航](README.md) · [English](../skill-learning.md)

[使用技能库](#use-the-library) · [技能归属](#skill-ownership) · [分批检查](#review-a-batch) · [迁移旧技能库](#migrate-an-older-library) · [维护参考](#maintenance-references)

Astra 可在工作中直接把可复用的方法保存为技能，无需每条经验都经过候选、实验和激活流程。由模型判断是否值得保存，并不要求每轮对话都产生技能。

<a id="use-the-library"></a>

## 使用技能库

```text
/skills
/skills show <name> [file]
/skills create [name] [description]
/skills create --template <name> <description>
/skills health --preview [name ...]
/skills dormant|archive|broken|restore <name> [name ...]
/skills feedback <task-id>
```

`/skills create` 先通过对话起草完整技能，再由用户决定保存；`--template` 保留原来的空模板操作。

技能包含 `SKILL.md`，可附带 `references/`、`templates/`、`scripts/` 或 `assets/`。模型自己的总结使用 `skill_manage(origin="auto")`；用户要求加入的内容使用 `origin="user"`。提示中只注入目录，完整指令按需读取。内置规则有单独的[加载约定（英文）](../runtime/core-rules.md)。

### 手动整理

`/skills health --preview` 只读盘点当前目录，列出维护权限、目录占用、附件、依赖、问题和跳过原因。指定多个名称还能估算一起移出目录能省多少字符。未开始追踪时显示 `unknown`，已追踪且从未读取时显示 `0`。

例如，输入 `/skills dormant report-export label-printer` 查看预览。确认选择后，执行预览末尾带 `--confirm` 的完整命令。文件或选择有变化时需重新预览。可批量整理用户技能和归属不明的技能，内置技能除外。可见性按技能库、工作区和平台保存，正文、附件和归属保持原样。

| 操作 | 效果 |
| --- | --- |
| `dormant` | 休眠。退出常驻目录，模型仍可用 `skills_list(query=关键词)` 搜索。读取后本任务压缩上下文时仍可重载，下一任务不会自动激活 |
| `archive` | 归档。立即停止普通搜索、读取和重载，仍可用 `/skills show` 查看 |
| `broken` | 确认失效，立即停止普通使用。只想记录疑点时用 `/skills flag <技能名> <说明>` |
| `restore` | 检查依赖后恢复活跃状态，并清除失效标记 |

工作区专属技能只能在相应工作区和平台读取，包括附件和按名查询。已打开的会话保留原目录快照，保存或休眠的变化在新会话或空闲时执行 `/guidance refresh --now` 后显示。旧快照不能让模型继续读取已归档或确认失效的技能。

从 `/tasks` 复制任务 ID，用 `/skills feedback <任务 ID>` 核对本地记录。读取版本与工具结果分开列出。一次失败不会自动归因给同一任务里读过的技能。旧任务缺少可核对来源时，不用当前文件补推。保存后的 `SKILL.md` 超过建议的 6,000 字符时，`skill_manage` 会提醒精简，保留已经写入的全文。

<a id="skill-ownership"></a>

## 技能归属

| 来源 | 含义 | `/learn review` 是否检查 |
| --- | --- | --- |
| `auto` | 模型总结并维护的方法 | 是 |
| `user` | 用户要求加入、安装或编辑的技能 | 否 |
| `builtin` | 随 Astra 打包的核心规则 | 否 |

自动技能通常位于 `.astra/skills/learned/<name>/`；新用户技能位于 `user/`，已有分类保持原路径。`AGENT_SKILLS_PATH` 可指定其他技能库。归属以写入方的来源记录为准，不能靠正文声明或目录名称伪造。无法确认归属的内容按用户技能保护，`/skills` 显示归属和分类。

模型读取非内置技能的 `SKILL.md` 时，结果第一行写明这个技能由谁维护、模型现在能不能改。学习日志仍认得的自动技能，模型发现错漏会在任务收尾前修改；保存不了的时候（例如学习已关闭），改为给你具体的修订建议。其余技能，模型只给你修订建议，不自己改，也不另建一个技能代替它。模型保存或修改了技能，会在最终答复里说明是哪个技能、改了什么；每次自动保存都在 `/learn history` 里，可以用 `/learn undo` 撤销。

技能应说明何时使用、步骤、限制和来源。它会进入普通技能目录，相关任务通过 `skill_view` 读取。一次记录的经验不保证命令在其他机器或版本仍能运行。

<a id="review-a-batch"></a>

## 分批检查

```text
/learn
/learn review
/learn history
/learn history <run-id>
/learn undo <run-id>
/learn undo <run-id> <skill-name>
```

同批独立修订了 A 和 B，后来 B 又有改动时，可指定 A 的名称单独撤销，保留 B 的新版本。目标技能有后续修改时拒绝覆盖。同批互相引用的修订和合并操作需要整批撤销。可见性变更用 `/skills restore` 恢复。

`/learn review [技能名]` 进入普通对话，使用当前模型和思考强度。首轮读取自动技能及其来源，提出具体修改与必要的验证方案，然后等待用户选择。首轮由运行时限制为只读，不能保存修改或执行技能步骤；用户技能仍受保护。

你可以追问原因、纠正判断，或回复“只改第二条”“继续”。后续按你选定的范围修改和验证；“继续”覆盖刚才明确展示的方案，范围内不重复确认。内容审查、保存修改、实际执行和验证通过会分别说明。

每份快照最多包含 4 个技能、24,000 字符的正文和来源。命令可进行普通工具调用，不再使用原来的独立 90 秒、4,096 token 审查请求。成功应用一批决定后，共享游标才前进；超大或受保护的条目会报告未检查。指定技能名的审查不移动分批游标。

讨论期间不持有技能库锁。快照保存在当前进程内并绑定会话。重启后需要重新读取、核对先前建议。文件已变化、操作无效或遗漏批内技能时，拒绝应用。原版本与原因仍保存在 `.astra/skills-learning/`，可通过 `/learn history` 查看、`/learn undo` 撤销。撤销不会覆盖后续修改。

`Ctrl+C` 取消当前对话回合。生成期间的新消息会引导同一回合，不会解除首轮只读限制；应在建议输出完成后，用下一条消息决定执行范围。已经提交的修改仍保留在历史中。

`/learn mode off` 暂停自动保存和后台复盘。`/learn mode review` 恢复学习并沿用原来的后台选择，不补跑关闭期间的任务。手动检查始终可用。

## 空闲时发现技能疑点

后台复盘默认关闭。用 `/learn background` 查看当前范围、模型、目的地、预算和暂停原因。先确认方向和外发范围，再按需执行以下命令。

| 命令 | 作用 |
| --- | --- |
| `/learn background suggest` | 从当前任务记录末尾开始检查，只写待核实标记 |
| `/learn background model <模型键>` | 单独指定复盘模型 |
| `/learn background model default` | 恢复动态跟随记忆整理模型。两处都没选时暂停 |
| `/learn background allow <目的地 ID>` | 仅为当前范围和显示的目的地授权外发。记忆整理和 Wiki 的授权各自独立 |
| `/learn background revoke` | 撤销外发授权。已发出的请求无法收回，失去授权的结果不采用 |
| `/learn background budget 4` | 设置每日请求上限，默认 4 次。可在次数后加每日金额上限 |
| `/learn background off` | 停止请求并隐藏后台标记 |

在桌面或终端后端空闲时检查。外发范围包括技能名、版本、步骤编号、执行状态、脱敏后的必要参数、失败摘录及后续用户反馈。成功输出、写入正文和整段聊天不会发给复盘模型。Wiki 可以关闭。选择本地端点时也要留意它是否转发请求。

任务结束后最多观察 7 天，只看同一分支接下来的两条用户消息。再次读取同一技能时停止。若某条反馈让前台立即重读该技能，这条消息交给前台处理，后台不会再把它作为反馈发送。任务中途的插话只记次数，有失败或后续反馈时才附带。版本已变或来源失效时跳过。

HTTP 429 和 503 计入请求次数，费用按零记录，退避后在预算内重试。结果不明时保留请求次数，跳过这次证据并退避。设置了金额上限且费用无法核算时，暂停到预算重置。全局用量限制仍然生效。

模型下次明确读取 `SKILL.md` 时，维护方一行后最多显示两条待核实标记。原会话可见脱敏反馈。同一用户同一范围的其他会话隐藏原话，跨用户、跨工作区或无权访问来源时隐藏整条。只在用到相关步骤时做只读核实。模型维护的技能可由前台直接修正，用户维护的技能只给建议。后台不会改技能、运行技能或创建审批队列。

误报可由模型用 `skill_manage(action="resolve", name=技能名, issue_id=编号, note=核实结论)` 关闭。只允许本任务已经展示的编号。若有多条，必须指定编号。关闭误报不改技能。技能正文改版后旧标记不再展示。老会话如缺少此操作，可空闲时执行 `/guidance refresh --now`，或手动使用 `/skills resolve <技能名> <编号>`。

<a id="migrate-an-older-library"></a>

## 迁移旧技能库

```text
/learn migrate
```

迁移会备份旧 SQLite 库，使用现有文件事务和撤销机制导入符合条件的自动技能总结。记录原 ID 和目标位置，重复执行不会重复导入。名称冲突和旧补丁不能覆盖用户技能，原数据库记录继续作为历史保留。旧候选队列本身（审核器、试用和 `/learn legacy` 命令）已退役；`/learn` 会显示还有多少候选未迁移。

观察和环境笔记保留在历史库，不转成技能，可通过[本地历史检索](local-history-retrieval.md)读取。因此旧候选数量、自动技能数量和本批检查数量可能不同。

<a id="maintenance-references"></a>

## 维护参考

实现位于 `agent/runtime/skill_learning.py`、`skill_curation.py`、`skill_provenance.py`、`skill_migration.py` 和 `agent/cli/learning_commands.py`。测试覆盖归属、游标、无效输出、并发修改、迁移和撤销。可选 `scripts/skill_curation_acceptance.py` 使用历史数据副本做验收；原始记录和模型输出不要提交到 Git。
