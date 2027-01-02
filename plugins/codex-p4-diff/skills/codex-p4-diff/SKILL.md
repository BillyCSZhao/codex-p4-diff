---
name: codex-p4-diff
description: 在 P4 工程对应的固定本地 Git 分支中记录所有 Codex 会话，并在每个有文件变化的用户回合结束时自动创建一个本地 Git commit；记录实际改动摘要、原始需求、会话、回合、文件动作、前后哈希和文本补丁。本插件自身仅执行 P4 只读查询，不限制插件之外经用户授权的 P4 操作。适用于在 Codex Review 或 GitHub Desktop 追溯不同 Codex 会话和回合的修改、诊断自动提交或路径锁、迁移旧版 P4 CL/外置历史模式，或核对插件是否完全不写入 P4。
---

# Codex P4 Diff

把 Codex 修改历史保存到本地 Git 仓库。默认使用 P4 工程根，已迁移的工程使用独立的历史目录。

- 所有 `session_id` 共用固定 `codex/local-history` 分支；不按会话切换分支。
- 每段有文件变化的回合自动创建一个本地 commit。封存后同一回合 ID 继续写入时，重新取快照并追加关联提交，保留原提交。只读操作和重复收尾不产生提交。关联子任务的写入并入该回合，保留实际 writer 身份；无变化时不创建空 commit。
- commit 标题描述实际完成的改动；正文保存实际变更、分类验证、脱敏需求及必要追溯信息，精确文件哈希和大小保存在审计 note。
- 完整审计收据保存在 `refs/notes/codex-p4-diff`，包含时间、P4 只读元数据、审计覆盖状态、恢复告警和可获取的精确文本补丁。
- 默认提交不超过 64 MiB 的 DLL 和不超过 8 MiB 的其他文件；更大的文件只记录哈希、大小和 P4 元数据。用 `CODEX_P4_DIFF_MAX_BLOB_BYTES` 调整阈值。
- 仓库不配置 remote，并用 `pre-push` 拒绝 push；不要发布到远程。
- 从工程子目录启动时向上复用最近的插件 owned history；遇到更近的外来仓库或未知 `.git` 指针时停止，不穿透该边界。已知插件旧指针把所在目录确定为工程根，并沿用既有迁移规则。

## Windows 实际写入跟踪

对已有历史的工程运行 `python -X utf8 -B "<插件目录>/skills/codex-p4-diff/scripts/codex_p4_observe.py" --workspace "<工程根>" --status`。按工程选择启用时换成 `--enable`，停用时用 `--disable`。需要 VS 2022 x64 MSBuild Tracker 和可读 NTFS 日志。默认关闭。跟踪会在不加载用户配置的子 PowerShell 运行命令，临时日志可能包含参数和工程外路径。共享编辑器、后台进程、并发写入、基线或日志超限仍可能漏记。核对实际记录和警告，不承诺全覆盖。

## P4 边界

本节只约束 codex-p4-diff 插件自身的 P4 调用，不是整个 Codex 会话的 P4 只读模式。插件之外的任务可在用户授权范围内执行 P4 操作，仍须遵守其他独立权限与审批要求；不得把任务授权扩展为允许本历史插件写入 P4。

只允许插件调用 P4 只读命令：`info`、`where`、`fstat`、`diff`、`opened`、`print`。

不要通过插件调用 `change`、`edit`、`add`、`delete`、`reconcile`、`reopen`、`revert`、`shelve` 或 `submit`。P4 checkout、变更列表归属和提交继续由用户、P4V、Unreal Source Control 或项目工具负责。

同路径冲突使用 `%LOCALAPPDATA%\CodexP4Diff\State` 中的本地记录判断，不读取或修改 P4 changelist 归属。默认租约为十分钟。Windows 忽略路径大小写，保留原始显示形式。同一会话、回合和写入者重试 `apply_patch` 时复用最早快照。即使旧调用缺少结束通知，只要凭证仍匹配且无人接管，也可以继续。其他会话或并行写入者的有效认领仍会阻止写入。登记表重建或凭证被替换时，旧回合仅保留收据。

当 P4 同步等操作改变了回合起点，Git 父版本与写入前快照可能不同。对归属明确、快照完整且未暂存的文件，分支记录最终内容，审计 note 的 `reviewRefs` 提供独立的前后版本。运行 `git -C "<historyRoot>" diff <beforeRef> <afterRef>` 查看实际回合差异。Stop 分别显示分支差异、仅在独立审阅中可见和仅保留收据的文件数。

## 自动生命周期

1. `SessionStart` 从当前目录向上寻找最近的 owned marker。按各级工程的外置路径配置解析历史目录，默认使用工程根。已有 `<historyRoot>/.git/codex-p4-diff/project.json` 时复用并通过只读查询验证其项目根、P4 client 和 server；nested cwd 继续使用父级 history/State，外来仓库或未知 `.git` 指针是不可穿透边界，已知插件旧指针则把所在目录确定为工程根。没有 marker 时才使用环境/P4V 发现并初始化。首次多 client 歧义或 owned identity 无法验证时显示 fail-open 审计告警，不建立错误账本，也不阻断正常工具操作。随后在 `.repo-setup.lock` 下安全迁移、初始化或验证插件拥有的 `.git`，检查固定分支、无 remote 和 push 阻断，并建立会话账本。
2. `UserPromptSubmit` 先持久化真实请求并登记新回合，保存脱敏摘要、脱敏请求正文（最多 12,000 字符，明确标记截断）和 prompt SHA-256，再补偿未完成事务。登记锁超时时保留逐请求 pending，由该回合后续 Pre/Post/Stop 恢复；旧请求不能覆盖更新回合，子任务不能消费主回合请求。旧事务恢复失败不丢失当前请求。
   如果在回合中途启用 Hooks，插件会在没有其他活动回合时，根据带明确回合 ID 的主任务写入前事件临时登记，继续维护文件归属、补写报告和中断恢复。未确认归属的子任务单独归档。仍会提示 `unregistered-writer-turn`，启用前的写入和原始请求无法追溯。
   在支持命令改写的宿主中，直接调用 Python 3.10+ 时会自动跟踪常见文件写入、改名和删除，每个进程最多 512 个目标。PowerShell 支持简单变量、字符串插值、Join-Path 和常见的 [IO.File] 写入。支持用已赋值的变量拼接路径和常见的 [IO.File]::Copy。Python 直接调用 UnrealBuildTool 的 Execute 模式时可读取工程内不超过 1 MiB 的动作清单来记录产物。复杂命令、隔离解释器、原生扩展、子进程或外部工具可能漏记。已知输出可在命令开头用 `# codex-p4-write Project/Reports/result.json` 逐行补充。仅填写工程内具体文件的相对路径，含空格时也不加引号。
3. `PreToolUse` 在 `apply_patch`、`Edit`、`Write` 或明确写入型 shell 工具执行前取得本地回合所有权，并在短共享状态锁内发布写入前清单预留项；文件内容改由“回合 + 路径”独立锁读取，再短暂合并元数据，不能让慢快照阻塞无关会话认领。shell 支持常见命名/位置参数、命令链、调用运算符、重定向、目录和通配符展开；动态、未解析或快照失败的目标写入 `partial` 覆盖告警，不猜测路径，也不阻断命令。
4. `PostToolUse` 补记执行后才暴露的路径；写入前内容不可用时只生成 partial `after-only-receipt`，不得冒充新增、删除或精确文本补丁。不同 writer 的 uncertainty 证据压缩到有界 scope 摘要；timeout `pending.json` 在压缩时原子取走并提升匿名高水位，乱序覆盖或并发 cleanup 不得漏掉外来写入。
5. `Stop` 优先恢复已有事务，否则比较前后状态，校验本回合专用变更报告，在全局固定分支串行创建一个 commit。`.project.lock` 有界等待，分阶段事务日志保证 ref、note 和 index 更新可幂等恢复；若事务创建前超时，在回合级 `.deferred-after.lock` 内只发布第一次 after 快照，再于 `.state.lock` 内验证并密封逐路径 ownership 归因。只有密封成功才释放旧回合认领；另一处理器仍在发布记录时保留认领和项目级恢复标记。冻结失败时只能生成 partial `deferred-after-unavailable-receipt-only`，不得回读后来工作树。Git 收尾完成后在短 `.state.lock` 内重新加载并合并最新 session，只清理本回合，不能覆盖并发新 prompt 或 ownership。主 index 的最终比较与原子替换持有 Git `index.lock`。目标路径原有 staged 内容保持不动并标为 `staged-receipt-only`；不相关或并发变化的 staged 内容同样保持不变。
6. `SessionEnd` 先尝试补偿尚未完成的回合，再结束本地账本并释放该会话所有权；未完成恢复标记仍可由后续其他会话接力，不执行 P4 写操作。

Hooks 只覆盖经过通用 Tool Hooks 的写入。复杂 shell 或专用工具无法静态识别全部目标路径时，以不中断正常命令为优先，不得猜测路径；必须把 `auditCoverage=partial` 和 `coverageWarnings` 写入本地状态/收据并反馈给任务，不得声称记录了精确写入前内容。普通未映射目录仍静默视为不适用；首次多 client 歧义、owned identity 无法验证及其他可操作审计错误必须向任务显示 fail-open 告警。只有确认仍活跃的同路径所有权冲突可以拒绝 `PreToolUse`。

## 诊断

从当前 `SKILL.md` 所在目录解析 `SkillRoot`。Windows 运行：

~~~powershell
$Runner = Join-Path $SkillRoot 'scripts\run_codex_p4_diff.ps1'
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $Runner `
  --workspace $ProjectRoot `
  --project-root $ProjectRoot `
  --doctor
~~~

macOS/Linux 运行：

~~~bash
sh "$SkillRoot/scripts/run_codex_p4_diff.sh" \
  --workspace "$ProjectRoot" \
  --project-root "$ProjectRoot" \
  --doctor
~~~

检查 `ready`、`p4Mode`、`p4Writes`、`historyRoot`、`branch` 和 `legacyGitPointer`。默认 `historyRoot` 等于项目根。`externalHistory=true` 时，`historyRoot` 指向外部仓库，`projectRoot` 仍是 P4 工程根。`branch` 应为 `codex/local-history`。真实/外来 Git 仓库、未知 `.git` 指针、remote 或错误分支都会停止自动提交，插件不会擅自接管、穿透或切换。首次多 client 歧义可用 `--port` 和 `--client` 显式诊断；已有 marker 的身份冲突必须修复 P4 登录/映射，不能借此改绑历史。

`doctor` 还检查 `indexLock` 和 `pendingRecoveryCount`；索引锁存在或有积压事务时 `ready=false`。事务的 `note-updated` 表示 commit 和审计 note 已写入，索引同步尚未完成，不等于文件历史丢失。遇到仍被占用的索引锁，恢复批次只反馈一次阻塞，不逐回合重复等待；未知来源的锁不会自动删除。仅收据事务没有索引更新时不获取索引锁。

独立运行日志保存在 `%LOCALAPPDATA%\CodexP4Diff\Logs\hooks.jsonl`（其他系统使用用户状态目录下的 `CodexP4Diff/Logs`）。每次 Hook 记录关联 ID、事件、会话/回合、开始/结束、耗时、状态及异常调用位置；不记录原始需求、工具参数或源码行。日志在 2 MiB 时轮转，保留两个备份；写日志失败或日志锁繁忙不会阻断正常操作。只有 start 没有 finish 可能表示宿主超时或强制结束；Python 启动之前的错误仍需查宿主日志。日志不是完整文件审计，具体归档内容仍以 State 和 Git note 为准。

需求及错误文本会遮盖常见英文凭据字段、中文密码/口令/密钥和 JSON 中的相应值。此规则不追溯改写旧 commit；已有凭据泄露需要单独处理，不能把新规则当作旧历史已清理。

用 `--history-path` 找到仓库目录。默认布局下，可把项目根添加到 GitHub Desktop，在 `codex/local-history` 分支查看 History。外置模式下用 `git -C "<historyRoot>" log --oneline` 查看历史，或用 `git -C "<historyRoot>" notes --ref=codex-p4-diff show <commit>` 查看回执。工程目录不包含 `.git`，Codex 在工程内的 Git 分支和提交视图可能不可用。

### 原生审阅卡与插件历史

Codex 原生 `Last turn` / “上一轮”卡由宿主的工具差异事件生成，插件的 Git commit 和 Hook `systemMessage` 不能回填这张卡。不要把插件 commit 成功等同于原生卡已经完整。

默认让子任务负责分析、检查和提出补丁，由主会话执行最终文件写入，使主会话“上一轮”能够展示本轮修改。若授权子任务直接写入，必须汇总并检查本轮所有 writer 的记录，交付前打开覆盖所有 writer 的完整 Git 审阅，并说明原生卡的限制，不能只引用主会话卡的文件数。

排查漏记时，分别核对原生卡、用户回合 `before.json`、子 writer 归属和 Git note；保留旧历史，不通过反复写回相同源码或编辑 Codex 私有数据库伪造差异。

新提交的标题和说明使用中文。每个有实际改动的回合，在最终写入及子任务结束后、最终回复前，按 [提交描述流程](references/commit-descriptions.md) 单独运行 UserPromptSubmit 给出的 prepare 命令，不与其他命令拼接，阅读生成的差异上下文并填写 reportPath，再以相同参数运行 check 确认 reportReady=true。重新 prepare 后使用本次 context.template 的身份和 digest，不能保留过期值。报告覆盖全部已捕获改动，写清实际行为、原因、取舍、分类验证及限制。正文中分别保留原始需求和补充需求。技术证据和脱敏需求可保留原文。

插件校验 session/turn、完整文件集合、前后内容摘要和归档归属。正常未冻结回合缺报告、报告无效或过期时，Stop 要求 AI 补齐后再结束，最多两次；精确匹配补写指令的宿主续跑继续归入原回合，不另建任务、不询问用户批准。每个新归档事务落地 `description-result.json`，回执显示状态及路径。报告已校验但归属不足时，标题只保留带“目标”标记的意图，事实报告不采纳实现或验证结论。恢复时缺少有效报告或补写耗尽时只记录文件事实，明确功能说明未完成。

中断不会自动重启 AI 或保证立即生成报告。未完成回合由同会话的下次 prompt 或成功的 SessionEnd 恢复；已有项目级恢复标记的回合也可由其他会话接力。SessionEnd 的宿主时限为 3 秒，超时或强制结束时可能仍待恢复，不能宣称报告已生成。

插件不另行调用模型，不把执行者填写的验证当成复跑。归档动作降级不再误判为内容变化，归属限制仍单独校验。旧 commit 不重写，已有事务继续使用冻结时的描述；磁盘或身份错误仍须恢复，不能把失败说成已生成报告。

查看完整审计详情：

~~~powershell
git notes --ref=codex-p4-diff show <commit>
~~~

遇到存储布局、首触文件 Diff、大文件、GitHub Desktop 或迁移问题时，读取 [本地 Git 历史架构及故障排查](references/p4-git-mapping.md)。

## 安全规则

- 本地历史仓库（含外置模式）使用真实 P4 工作树。不要用 Git checkout、switch、discard、restore、reset、clean、merge 或 rebase 操作项目文件；通过正常 P4 流程恢复。
- 不要给仓库添加 remote。发现 remote 时停止自动提交并报告。
- 不要恢复旧版 `pre-commit` 阻断；本地回合 commit 是核心行为。
- 不要删除或修改旧版 P4 pending CL；升级只停止插件干预 P4。
- 不要删除 0.4 外置历史仓库；0.5 不自动导入或清理旧历史。
- 不要删除 owned marker 来绕过 P4 identity 校验，也不要把既有 history 改绑到另一 client/server。
- 不要为修正标题而改写已有 commit；新标题规则只应用于升级后新任务创建的 commit。
- 插件更新后重启 Codex、重新信任 Hooks，并新建任务；旧任务不会热加载新版 Hook。
