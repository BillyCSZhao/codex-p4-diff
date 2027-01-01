# 本地 Git 历史架构及故障排查

## 存储拓扑

已迁移项目在用户主目录的 `.codex-p4-diff/locations/` 下有单独的 JSON 配置。文件名由 `history_location_file(project_root)` 计算，配置保存 `generatedBy`、`projectRoot` 和 `historyRoot`。下图的 `.git` 整体位于 `historyRoot`，本地 `core.worktree` 指向原 P4 工程。工程中不放置 Git 指针，原有 State、分支和所有权标记保持不变。路径冲突、仓库缺失或身份不符时，先恢复外部目录并验证配置，避免在工程内运行 `git init`。

未迁移项目保持以下布局。

~~~text
<P4 ProjectRoot>/
└─ .git/
   ├─ codex-p4-diff/project.json    # 插件所有权、项目、P4 identity 和初始 commit
   ├─ info/exclude                  # 默认忽略全部未追踪文件；回合路径显式加入
   ├─ hooks/pre-push                # 阻止发布本地审计历史
   └─ refs/notes/codex-p4-diff      # 每条 commit 的完整回合收据

%LOCALAPPDATA%/CodexP4Diff/State/<project-name-hash>/
├─ ownership.json                   # 跨会话、回合级同路径所有权
├─ recovery/*.json                  # 项目级跨会话恢复入口
├─ uncertainty/<scope>/
│  ├─ summary.json                  # 最多两个不同 writer 的最新证据
│  ├─ pending.json                  # scope 锁繁忙时的单文件保守 fallback
│  └─ pending-merge-*.json          # 原子取走后的短期压缩输入，成功后清理
└─ sessions/<session-id>/
   ├─ session.json
   └─ turns/<turn-id>/
      ├─ before.json                # commit 前文件清单和快照元数据
      ├─ before-locks/*.lock        # 按文件隔离的短期快照协调锁
      ├─ coverage.json              # Shell/工具覆盖告警
      ├─ .deferred-after.lock       # 固化首次 Stop-time after 快照
      ├─ deferred-after.json        # Stop 在事务前超时时冻结的 after 清单
      ├─ deferred-after/*.bin       # 对应的小文件内容快照
      └─ transaction.json           # 可幂等续跑的 Git 收尾事务
~~~

项目键由 P4 server、client 和 owned 项目绝对路径生成，只用于外置 State。从工程子目录启动时仍解析到父级 owned 根，因此不会因 cwd 深度变化产生另一套 State。0.4 的 `%LOCALAPPDATA%/CodexP4Diff/History` 不迁移、不删除，仍可作为旧记录查看。

## P4 identity 与工程根解析

已有 `.git/codex-p4-diff/project.json` 是本地历史的身份边界。marker 中的 `projectRoot`、`client` 和 canonical `serverAddress` 必须完整且与实际 owned 根一致；可选的 `p4Port` 只记录已知连接入口。插件用只读 `p4 info` 和 `p4 where` 重新验证，而不是相信当前 shell 的默认 `P4CLIENT`。显式 Doctor 参数用于诊断，但不能把既有 marker 改绑到另一 client/server。

兼容旧 marker 把 broker 入口保存在 `serverAddress` 的情况：仅在 marker 没有 `p4Port`，且重新连接 marker 中的原地址后，实时 `p4 info` 的 `brokerAddress` 与原地址完全匹配、client 和项目映射通过验证时接受该别名。保持 marker 和 State key 不变，实际后端地址单独报告为 `resolvedServerAddress`，验证来源为 `validated-legacy-broker`。现代 marker、错误 broker、未经验证的连接别名和 client 冲突仍拒绝。

从任务 cwd 开始向上查找时，最近的 owned marker 决定 `historyRoot` 和 State key。若在到达 owned 根之前遇到外来 Git 仓库或未知 `.git` 指针，查找立即停止；插件既不穿透该边界复用更外层 history，也不接管内部仓库。已确认指向插件本地数据目录的旧式 `.git` 指针会把其所在目录确定为工程根，并只按既有规则迁移，不会越过它复用更外层 history。

没有 owned marker 的首次初始化才使用环境与 P4V workspace 自动发现。若多个 client 都能映射同一目录，插件不猜测选择：Hook 返回可见的 fail-open 审计告警，正常工具操作继续，但歧义解决前不建立该任务的账本或 commit。普通未映射目录仍静默视为不适用。可在预期工程根用 `--port` 和 `--client` 运行 Doctor，确认目标后修正 P4 环境或 workspace 选择。

## Commit 拓扑

所有会话按回合完成时间推进固定分支：

~~~text
codex/local-history
  Initialize Codex local history
    └─ [Codex] 修复 NPC 资产命名规则
         └─ [Codex] 新增 Config.ini
              └─ [Codex] 更新 3 个文件：A.cpp、B.h 等
~~~

所有本地锁都使用 Windows `msvcrt` 或 POSIX `fcntl`，有界等待后 fail-open，不再按锁文件 mtime 删除或抢占。当前实现不向锁文件写入占位内容，避免并发初始化时写入另一进程已经锁定的字节。`.repo-setup.lock` 只保护旧 `.git` 指针迁移和仓库初始化；`.state.lock` 只保护 ownership/session 短更新；`.project.lock` 序列化读取 HEAD、生成 commit、更新 ref/notes/index；before 快照、deferred-after 快照与 uncertainty scope 各有独立短锁；最终主 index 替换还取得 Git `index.lock`。不存在一把覆盖所有慢操作的全局锁。

每次 Git 收尾先写 `transaction.json`，按 prepared、ref-updated、note-updated、index-synced、complete 阶段推进；进程中断或 Hook 重入时从已完成阶段继续，不重复创建同一回合 commit。prepared 后若分支被其他回合推进，不同路径会重建到新 HEAD；同路径已变化则旧回合降级为 `recovery-drifted-receipt-only`。ref-updated 后即使 HEAD 已是 candidate 的后代，也只修复 note/index，不重复推进 ref。若 `.project.lock` 在事务创建前超时，插件在回合级 `.deferred-after.lock` 内冻结并只发布第一次 Stop-time after 快照，再于 `.state.lock` 内把 manifest claim token 与当前 registry 核对后把逐路径 `exact/superseded` 归因密封进 `deferred-after.json`。只有密封成功才释放旧回合 ownership；若另一处理器仍在发布快照则保留认领和项目级 recovery marker。重复或并发处理器只复用已发布记录，不会覆盖已密封归因。密封完成后，后续任意会话可立即认领同一路径，旧回合恢复仍使用密封归因和冻结内容。若某路径的冻结内容不可用，该路径只生成 `deferred-after-unavailable-receipt-only`，after 哈希/大小保持 unknown，不产生 patch 或 tree update，也绝不读取恢复时的 live worktree。

Git 收尾期间不长期占用 `.state.lock`。写入 committed/no-change/failed 终态前会短暂取得 `.state.lock`，重新读取最新 `session.json`，只合并目标旧回合并只释放该回合 ownership。这样其他会话恢复旧回合时，同一原 session 并发创建的新 prompt、`activeTurnId`、其他回合 claim 和 `ownedFiles` 不会被旧 session 对象覆盖。

路径所有权只覆盖正在执行的回合。schema 8 记录使用默认十分钟的可续期租约，并要求 session、`activeTurnId`、回合状态、`before.json` 和 claim token 一致。registry 初始化时生成随机 epoch，每次新 claim 使用新的随机 token；`ownership.json` 损坏、删除、重建或被另一回合接管后，旧 manifest token 不可能被计数器 ABA 复用。状态只保存当前 owners，不保留随历史路径增长的 generation 表。Windows 用大小写无关 canonical key 判断同一路径，同时在记录中保留原始 casing。

`PreToolUse` 在 `.state.lock` 内原子写入 claim token 和 `before.json` 预留项后立即释放共享锁。限额内的内容读取在 `before-locks/<path-hash>.lock` 下完成，不占用共享状态锁；完成后只短暂重取 `.state.lock` 合并元数据。同路径在预留项发布后已经受保护，无认领空窗；不同路径和不同会话不会因慢快照互相阻塞。快照失败或仅由 `PostToolUse` 发现的路径保留未知 before 元数据，最终只生成 partial `after-only-receipt`，不伪造 `/dev/null` patch。

无法在 `.state.lock` 下确认归属或出现执行后冲突时会写 uncertainty 证据。每个 global/path scope 的 `summary.json` 只保留回答“某 before 时间之后是否出现 foreign writer”所需的两个最新不同 writer；scope 锁繁忙时只覆盖一个 unknown-writer `pending.json`。下一次成功读写先把它原子改名为唯一 `pending-merge-*.json`，再把匿名 marker 时间提升到本次压缩时刻并合并清理。原子取走之后写入的新 `pending.json` 不在本轮 cleanup 范围内，因此旧 writer 晚覆盖和 compactor/read-delete 竞态都不会漏掉证据；常态也不会为每次 timeout 永久累积文件。

## 精确路径与漂移

- 小文件直接以真实工程相对路径进入 commit，Codex Review 和 GitHub Desktop 显示真实文件 Diff。
- 首次接触已有 P4 文件时，Git 父提交没有该路径，因此 commit Diff 显示完整新增；note 中的 `textPatch` 保存精确写入前后差异。
- 对归属明确、快照完整、未暂存的文件，当 Git 父版本和回合起点不同时，记录 `baseline-drift` 并更新分支中的最终内容或删除该路径。父子提交间可能还包含回合前的外部变化。
- 上述回合还会在 `refs/codex-p4-diff/review/` 下保存独立的前后版本，不切换分支或改动主索引。从 note 或 `description-result.json` 读取 `reviewRefs`，用 `git diff <beforeRef> <afterRef>` 比较。首次接触即删除或改回父版本时，分支上没有该路径的差异，仍可在此查看。独立审阅创建失败会提示 `exact-review-unavailable`，保留分支提交、收据及可用的文本补丁。
- Stop-time after 冻结失败时使用 `deferred-after-unavailable-receipt-only`，只保留 unknown after 收据，不从后来工作树补内容。
- 目标路径已有 staged 内容时标记 `staged-receipt-only`，保留哈希、动作和 P4 元数据，但不把该路径的工作树内容写入回合树。
- DLL 超过 64 MiB、其他文件超过 8 MiB 时默认只记录收据。显式设置 CODEX_P4_DIFF_MAX_BLOB_BYTES 会覆盖两类阈值。超限收据单独标明原因，缺失快照或归属不确定时仍不采纳功能结论。
- Shell 或工具目标不能完整静态解析时，回合标记 `auditCoverage=partial`，`coverageWarnings` 保存缺口代码；不会用猜测路径伪造精确快照。

## Git index 边界

插件使用临时 index 构造 commit，从不运行 `git add -A`。本回合目标路径若已有 staged 变化，该路径转为 `staged-receipt-only`，staged 内容和主 index 保持不动，其余符合条件的回合路径仍可提交。不相关路径的 staged 内容也不会进入 Codex commit。commit 成功后，插件取得 Git 标准 `index.lock`，在锁内重新比较事务开始时的条目，在独立临时 index 中更新安全路径并原子替换主 index；锁前已经变化的路径会被跳过，比较和替换之间不能插入另一次标准 Git stage。跳过路径保持原状，并在 note 的 `coverageWarnings` 与 `transactionWarnings` 中记录 `index-changed-paths-left-untouched`。

## P4 只读保证

允许集合固定为 `info`、`where`、`fstat`、`diff`、`opened`、`print`。插件不创建或更新 P4 changelist，不 checkout、reconcile、reopen、revert、shelve 或 submit。旧 pending CL 由用户在 P4V 中处理。

## 查看历史

在 Codex Review 使用 Git `Commit` / `Branch` 范围查看插件历史。原生 `Last turn` 是宿主单独生成的工具差异，Hook 不能改写它，也不能用它证明并行子任务已经完整收录。默认布局下，在 GitHub Desktop 添加项目根，保持 `codex/local-history`，从 History 选择 commit。外置模式下，在 `historyRoot` 目录运行 `git log --oneline` 和下方的收据命令。工程目录没有 `.git`，部分界面可能无法自动定位仓库。标题表示实际完成的改动；原始请求查看正文 `Request`。完整收据运行：

~~~powershell
git notes --ref=codex-p4-diff show <commit>
~~~

不要 Publish。因为 `.git` 直接绑定真实 P4 工作树，Git checkout、switch、discard、restore、reset、clean、merge 和 rebase 会修改项目文件。

## 迁移

0.3 可能创建 pending CL 和指向插件本地数据的 `.git` 文件；0.5 只会移除已知插件拥有的旧指针，不修改 P4 CL。0.4 外置历史保留原样。若项目已有真实 `.git` 或外来指针，0.5 拒绝接管。0.5.3 首次启动会删除旧 shell 解析器产生的非路径记录。0.5.4 把 `ownership.json` 迁移到 schema 8：只保留当前活跃回合 `before.json` 中的真实路径，增加可续期短租约和 epoch-scoped 随机 token，并移除历史 generation 计数表。0.5.5 复用并验证既有 marker 的 P4 client/server；旧 marker 的 `serverAddress` 与 `client` 字段保持兼容，新建 marker 在连接入口已知时额外记录 `p4Port` 和 `p4User`。升级不会改写已有 commit 或 P4 changelist。

## 常见问题

### doctor 显示 `ready=false`

常见原因是 P4 登录失效、项目未映射、owned marker 绑定的 client/server 已无法验证、首次发现多个可映射 client、Git 缺失、项目已有外来仓库、配置了 remote 或当前不在 `codex/local-history`。插件不会猜测 client，也不会自动切换分支。

### 首次启动提示多个 P4 client

这是可见的 fail-open 审计告警，不会阻断正常工具操作，但歧义解决前不会建立本地历史账本。不要任意选择第一个 workspace；在预期工程根用显式 `--port`、`--client` 运行 Doctor，确认正确映射后修正环境或 P4V workspace 选择，再新建任务。

### 从子目录启动却没有复用父级 history

插件只复用向上找到的最近 owned marker。检查子目录与父级 history 之间是否存在更近的真实 Git 仓库或 `.git` 指针；该边界有意阻止穿透。不要删除外来仓库元数据来强行复用外层 history。

### 回合结束没有 commit

无文件变化不会创建空 commit。确认 Hook 在写入前识别了目标路径；升级后需重启 Codex、信任新版 Hooks并新建任务。

### commit 标题仍然是聊天回复，或只列文件名

新流程不再提取聊天首句。按 [提交描述流程](commit-descriptions.md) 生成并填写本回合的 change-description.json；检查 note 中 descriptionStatus 与 descriptionDiffDigest。文件名摘要代表缺失、过期、范围不完整或证据不足的保守降级，不等于插件已理解功能。新增提示配置需重启 Codex、重新信任 Hooks 并新建任务加载；已有 commit 和冻结事务保持不可变。

### Review 的 Unstaged 为空

Stop hook 已把本回合改动提交后，`Unstaged` 为空是正常的。切换到 Git `Commit` / `Branch`；不要假定原生 `Last turn` 与插件 commit 相同。

### 子任务修改未进入主回合

当前宿主把子任务 Hook 的 `session_id` 归到父会话，但工具 `turn_id` 仍为子回合。插件通过 `SubagentStart` 和工具事件中的 `agent_id` 固定关联用户回合，并保留实际 writer 身份；同一路径只保留该用户回合最早的 before。迟到的旧 writer 不并入新的用户回合。旧版本已留下的孤立 before 记录不能只凭时间自动归档，须核对原始归属、before 快照及 after 哈希后补充恢复记录。

### index.lock 一直超时

索引同步持有操作系统租约。插件先在 .git 下创建独立文件，写入包含 PID、随机标识、仓库路径及文件身份的 v2 归属记录，再用硬链接原子创建 `index.lock`。文件系统须支持硬链接。进程中断后，恢复时验证原进程已退出、两个文件名仍指向同一文件、设备号和文件 ID 与归属记录一致。旧版 v1 记录继续校验创建时间。活进程、无法确认的进程、身份不符和无归属的外来锁都保留。不要仅按年龄或零字节判断锁已失效。旧版遗留的无归属锁需在备份和人工核验后单独恢复。

若提交和 note 已落地但索引锁忙，Stop 返回 `index-sync-pending` 并保留事务。下一次输入按事务续跑，不重复提交。恢复在两个回合之间检查时间，单次输入约 8 秒后让出，SessionEnd 只处理本会话并在约 0.75 秒后让出。单个事务耗时可超过预算。索引条目按字面路径批量读取，使用 NUL 分隔的记录在临时索引批量更新。跨工程补丁仍检查本工程每个文件的归属，工程外路径只产生 `apply-patch-outside-project` 覆盖告警。

### shell 修改没有精确补丁

优先使用 `apply_patch`、`Edit`、`Write`，或在 shell 中使用静态可解析的命名/位置参数和明确重定向目标。解析器支持常见命令链、PowerShell 调用运算符、目录目标与通配符展开。动态变量、响应文件、链接、复杂脚本或路径展开超过上限时不会猜测或阻断，而是记录 `auditCoverage=partial` 和具体 `coverageWarnings`；执行后才发现的路径只记录收据，不能伪造写入前快照。

Shell hooks 同时匹配 `shell_command` 和 `exec_command`，读取 `command` 或 `cmd` 及 `workdir`；显式 Bash/sh/zsh 使用 POSIX 解析规则。

### 审计告警会阻断命令吗

不会。锁等待超时、状态文件损坏、Shell 覆盖不完整和普通 Git/P4 只读审计错误都通过 Hook 上下文反馈并按 fail-open 处理。只有 `PreToolUse` 确认另一个仍活跃的 session/turn 正在记录同一真实文件时，才拒绝这次写入。

### 同一路径被另一个会话锁定

先核对提示中的写入者和文件路径。若补丁校验失败后宿主没有发送 PostToolUse，同一写入者在同一回合可立即重试补丁，最初快照保持不变。迟到的旧通知不能释放新调用的占用。租约到期后其他回合仍可接管，旧回合不能重新认领已转交的修改。不要通过 P4 reopen 解决。

### commit 失败

真实 P4 文件和现有 staged 内容保持原样。插件保留 `transaction.json`，或在事务尚未创建时保留 `deferred-after.json`，并写入项目级 `recovery/*.json`。后续 prompt、`SessionEnd` 或其他会话都会尝试恢复；连续失败不会删除入口。事务会识别已经推进的 ref/note/index 阶段，避免重复 commit。不要删除 State 会话目录、恢复标记或快照。
