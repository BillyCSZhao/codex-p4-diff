# Codex P4 Diff

[English](README.md) | 当前公开版本：[v1.0.1](https://github.com/BillyCSZhao/codex-p4-diff/tree/v1.0.1)

Codex P4 Diff 在 P4 工程根建立一个仅供本地审阅的 Git 历史，不修改 Perforce：

- 所有 Codex 会话共用固定的 `codex/local-history` 分支；
- 每个有文件变化的回合自动提交到本地 Git，封存后的新修改另存为关联提交；
- commit 标题说明实际行为变化，正文区分修改原因、实际实现、分类验证、已知限制与脱敏原始需求；
- `refs/notes/codex-p4-diff` 保存完整审计收据和可获取的精确文本补丁；
- P4 只允许只读查询，不创建、修改或提交 changelist。

工程历史只保存在本地，不配置 remote，并通过 `pre-push` 阻止发布。公开仓库仅分发插件源码。

## v1.0.1 更新

Codex 在提交后沿用原回合 ID 时，插件会重新记录修改前的内容，有实际变化才追加关联提交。只读查询和重复收尾不会创建提交，旧工具回调也不会认领新一段的文件。

Windows 可以按工程开启实际写入跟踪。插件按工具调用收集 PowerShell 和子进程的写入日志，用 NTFS 文件 ID 核对变化。动态生成的路径和隔离模式的 Python 脚本也能被发现。原有写前快照和归属检查继续生效。

更新后审阅并信任 8 个 Hooks。将下面的两个占位符换成插件安装目录和已有本地历史的工程目录。先检查支持情况，将 `--status` 换为 `--enable` 开启，换为 `--disable` 关闭。每个工程默认关闭。

```powershell
python -X utf8 -B "<plugin>/skills/codex-p4-diff/scripts/codex_p4_observe.py" --workspace "<project>" --status
```

需要标准目录下的 Visual Studio 2022 x64 MSBuild Tracker 和可读取的 NTFS 日志。跟踪时会启动不加载用户配置的子 PowerShell，首次基线和每次工具启动均有额外开销。临时日志的内容和保留范围见[隐私说明](PRIVACY.md)。

基线只读取 Git 已知文件和当前 P4 打开的文件，最多 1 万个、384 MiB，有时间限制。每次工具最多接纳 512 个工程路径，保留忽略规则和文件大小限制。共享编辑器、脱离跟踪的进程、并发写入、缺失原文、日志中断和不支持的命令仍可能造成遗漏。核对提交时请查看审计记录。

原文缺失时，归属和最终内容可核对且未超限、未暂存的文件会单独存入本地 Git。可从报告或审计记录中找到 `observedAfterRef`，在历史仓库用 `git cat-file blob <引用>` 取回。该路径不写入分支差异。对于超长路径，跟踪器有时只能报告访问，仍需核对 NTFS 变化。

## v0.9.2 更新

- 支持用前面已赋值的 PowerShell 变量拼接多级路径后运行 Python。识别 .NET 文件复制的目标，避免把 Python 字符串里的比较符当成重定向。
- Python 直接启动 UnrealBuildTool 的 Execute 模式时，读取工程内不超过 1 MiB 的动作清单，跟踪列出的产物、日志及常用伴生文件。其他子进程写入仍可能漏记。
- DLL 默认归档上限提高到 64 MiB。其他文件沿用 8 MiB。大小超限会单独提示，文件归属和前后哈希均已核实时可保留执行者填写的说明。
- 更新后重新审阅并信任 8 个 Hooks。请单独运行插件给出的报告命令，避免与其他命令拼接。

## v0.9.1 更新

- PowerShell 在同一条命令中先给变量赋值，再用它设置环境变量（例如 `$env:P4CLIENT=$c`）时，仍会跟踪后续 Python 脚本直接写入和复制的文件。
- 当前工程、会话和回合的标准报告命令 prepare 和 check 不再触发自身的跟踪告警。其他脚本和复合命令照常检查。
- 如果 Python 启动外部进程，收尾提示会单独说明子进程的写入无法确认。复杂表达式及带 `script:` 等作用域的变量赋值仍可能无法自动跟踪。

## v0.9.0 更新

- 直接运行 Python 3.10 及以上版本的脚本时，支持改写命令的 Codex Hooks 会为这一次调用启用写入跟踪。常见文件写入、覆盖、改名和删除可在发生前保存快照，无需预先列出文件。PowerShell 支持简单变量、字符串插值、`Join-Path` 和常见的 `[IO.File]` 写入。
- 每个 Python 进程最多跟踪 512 个工程内目标。隔离模式、复杂命令、原生扩展、子进程和外部编辑器可能漏记。遇到可检测的缺口会提示覆盖不完整。可在命令开头用 `# codex-p4-write Project/Reports/result.json` 逐行补充已知路径。插件不会把整个工程的其他改动归入当前回合。
- 修复 Windows 深层目录下请求、快照和归档的长路径问题。长路径选项仅作用于插件调用的 Git。新提交的标题和说明使用中文，原始需求与技术证据保留原文，已有历史保持原样。

## v0.8.1 更新

- 同一写入者重试失败的补丁、长时间验证后继续写入时，只要文件没有被其他写入者接管，就保留最早的快照。P4 同步导致起点变化时，可在 Git 收据的 `reviewRefs` 中查看真实前后版本。
- 在回合中途启用 Hooks 时，后续明确的写入前事件可以恢复回合登记和报告补写。插件仍会提示早期事件缺失。收尾消息分别列出分支差异、仅独立审阅和仅收据的数量。
- 脚本生成文件前，在同一条命令开头为每个预期输出各写一行 `# codex-p4-write Project/Reports/result.json`。使用工程相对路径。未声明的动态输出可能漏记。

## v0.8.0 更新

- 支持已通过 `~/.codex-p4-diff/locations/` 登记的外置历史仓库。默认仍在工程根保存历史，升级不会自动搬迁仓库。
- Doctor 会显示 `externalHistory`、实际仓库目录和索引锁位置。外置仓库缺失、工程出现冲突的 `.git` 或工作树不匹配时，该工程暂停记录。请先恢复原仓库或修正路径。
- 更新后重启 Codex，重新审阅并信任 Hooks，再新建任务。Doctor 检查仓库状态，Hooks 信任状态需要在 Codex 中单独核对。

## v0.7.0 更新

- 提交标题优先说明改动目标。报告通过校验、但部分文件只能保留审计收据时，标题以 `[Codex] 目标 ·` 开头，正文单独说明归档限制，不采纳未经确认的验证结论。
- 正常收尾最多请求两次报告补写。中断后可在后续回合恢复。原始需求、补充要求和最终报告分别保存。
- 索引同步要求 Git 目录支持硬链接。Doctor 显示索引锁和待恢复数量，保留来源不明的锁和已有暂存内容。
- 移除 Stop 钩子不支持的上下文限制。升级后请重新审阅并信任钩子，再新建任务。

## v0.6.0 更新

- **提交说明可独立理解**：执行任务的 AI 阅读最终差异，提供专用变更报告；插件校验回合、完整已捕获文件集合、前后哈希和归档归属。缺失或过期时明确降级为文件事实，不再抓取“已完成，可以手测”等收尾语。
- **意图、实现与验证分开**：保留脱敏原始请求，说明实际变化，分别记录构建、自动测试、人工交互。验证由执行者提供，插件不复跑、不额外调用模型；旧提交和已冻结旧事务保持原样。
- **汇总主任务与子任务**：子任务写入纳入所属主回合，保留实际 writer 和最早快照，等待未结束工具后再归档。精确 before/after 审阅覆盖已记录变化，但不能回填 Codex 原生“上一轮”卡。
- **谨慎恢复 index 锁**：只恢复能够证明由已结束插件 writer 创建的遗留锁，保留其他锁和 staged 数据。

详见[提交说明流程与案例](plugins/codex-p4-diff/skills/codex-p4-diff/references/commit-descriptions.md)及[更新日志](CHANGELOG.md)。v0.5.6 的 broker 校验和 `exec_command` 捕获修复继续保留。

## v0.5.6 更新

兼容旧账本把 P4 broker 入口保存在服务器地址中的情况：插件重新连接原入口，核对实时 broker 地址、client 和工程映射后复用原账本，保持身份标记与 State key 不变，并通过 `resolvedServerAddress` 单独报告实际后端。现代账本的身份冲突、未经验证的别名仍会被拒绝。

Hook 新增 `exec_command` 写入捕获，支持 `cmd`、`workdir` 和显式 Bash/sh/zsh 选择。固定历史分支与 P4 只读边界保持不变；Hook 不会自动切换分支。

## v0.5.5 引入的身份校验

已有插件本地历史会保持稳定的 P4 身份。插件优先复用并重新验证 `.git/codex-p4-diff/project.json` 中记录的 client 和 server，再考虑环境或 P4V 自动发现，因此错误的默认 `P4CLIENT` 或两个同时映射该目录的 P4V workspace 不会再把既有历史和 State 静默切到另一套身份。

从已有 owned project 的子目录启动任务时，会向上复用最近的父级历史根；如果途中遇到更近的外来仓库或未知 `.git` 指针，就停止向上查找，绝不穿透或接管。已确认由插件创建的旧式指针会把所在目录确定为工程根，并沿用既有的串行迁移规则。首次建立历史且没有 owned marker 时，如果多个 P4 client 都能映射当前目录，Hook 会显示可操作的 fail-open 告警，不再静默跳过；正常工具操作仍继续。普通未映射目录仍视为不适用。P4 运行时白名单保持不变且始终只读。

## 安装

前置条件：支持插件和 Hooks 的 Codex、Python 3.10+、Git 2.x，以及已登录并正确映射 workspace 的 `p4`。

```powershell
codex plugin marketplace add BillyCSZhao/codex-p4-diff --ref main
codex plugin add codex-p4-diff@billycszhao-plugins
codex plugin list --json
```

确认 `codex-p4-diff@billycszhao-plugins` 的版本为 `1.0.1`。如果 Windows PowerShell 执行策略阻止 `codex.ps1`，把命令中的 `codex` 改成 `codex.cmd`。

安装后重启 Codex，信任插件 Hooks，在 P4 工程目录中创建新任务。已经打开的旧任务不会热加载新版 Hook。

## 升级

先让进行中的写入任务收尾。检查市场来源。如果固定在旧标签上，单纯刷新仍可能停在旧版。确认来源并保留现有配置后，仅将这个公开市场重新登记到同一仓库的 `main` 分支。

```powershell
codex plugin marketplace upgrade billycszhao-plugins
codex plugin add codex-p4-diff@billycszhao-plugins
codex plugin list --json
```

如果 `plugin add` 提示已经安装，或者版本仍低于 `1.0.1`，只重装公开 marketplace 下的这个插件：

```powershell
codex plugin remove codex-p4-diff@billycszhao-plugins
codex plugin add codex-p4-diff@billycszhao-plugins
codex plugin list --json
```

不要误删其他 marketplace 中的本地开发版插件。升级后需要重启 Codex、重新信任 Hooks，并新建任务。

可直接发给其他 Codex 会话的更新提示词：

> 请将 codex-p4-diff@billycszhao-plugins 从 https://github.com/BillyCSZhao/codex-p4-diff 更新到最新正式版（v1.0.1 或更高）。先等正在写文件的回合结束，核对来源和版本，仅刷新该市场。若固定在旧标签，确认来源后将该市场切到同仓库 main，必要时仅重装这个公开插件。保留个人开发版、其他插件、所有本地 Git 历史、State 和外置路径配置，避免双份 Hooks 同时启用。核对更新后的实际版本。对已有 P4 工程用 initialize=False 运行 Doctor，报告历史路径和 Hooks 信任状态。提醒我重启 Codex、审阅并信任 8 个 Hooks，再新建任务。

## 自动记录规则

任务开始时，插件从当前目录向上寻找最近的 `.git/codex-p4-diff/project.json`。找到 owned marker 后，以其中的项目根、P4 client 和 server 作为既有身份，并通过只读 P4 查询重新验证；从子目录启动的任务因此继续使用父级 history 和 State。向上查找一旦遇到更近的外来仓库或未知 `.git` 指针就停止，不会穿透该边界；已确认由插件创建的旧式指针则把所在目录确定为工程根，并可按既有规则迁移。首次使用时应从预期的 P4 工程根创建任务。旧指针迁移和仓库初始化由 `.repo-setup.lock` 串行化；插件不会接管外来 Git 仓库，也不会自动切换分支。

每个有文件变化的回合会生成一条 `[Codex]` commit。不同会话按回合完成时间依次进入同一分支，无变化回合不创建空 commit。插件只处理当前回合记录到的路径，不运行 `git add -A`。目标路径原有 staged 内容会保持不动并记为 `staged-receipt-only`，其余符合条件的路径仍可进入 commit；不相关 staged 内容同样保持不变。最终比较和替换使用 Git 标准 `index.lock`：安全更新先在临时 index 中构造，再原子安装；锁前已完成的外部 stage 会被识别并跳过，比较和替换之间不能插入新的标准 Git stage。

shell 命令只有在 Hook 能静态解析真实文件目标时才参与同路径保护。解析器支持常见命名参数和位置参数、命令链、PowerShell 调用运算符、重定向、现有目录目标和通配符。目录目标会展开为其下当前存在的工程文件，不会把目录本身当作文件锁；普通消息、注释、正则和选项值不会被当作路径。动态语法、未解析变量、响应文件、链接或展开上限会产生明确的 `partial` 覆盖告警，不猜测路径，也不中断命令。

各类有界 OS 锁各自只负责短临界区：`.repo-setup.lock` 串行化旧指针迁移和仓库初始化，`.state.lock` 保护 ownership 与 session 账本，`.project.lock` 串行化 Git 收尾，“回合 + 路径”锁隔离 before 快照，`.deferred-after.lock` 固化首次 Stop-time 快照，uncertainty scope 使用独立短锁，主 index 最终替换由 Git `index.lock` 保护。当前实现不会向锁文件写入占位内容，因此并发初始化不会写到另一进程已经锁定的字节。插件在推进分支、附加 note 或同步 index 前保存分阶段事务。若 history 在事务创建前仍繁忙，Stop 会冻结当时的 after 快照、密封逐路径归因、释放旧认领并写项目级恢复标记；后续任意 prompt 或会话都能恢复，重复失败也不阻断新回合。终态会短暂重取 `.state.lock`，重新加载最新账本，只合并完成的旧回合并只释放该回合认领。

`PreToolUse` 只在短暂持有共享状态锁时发布路径所有权和轻量的写入前清单预留项，随后在“回合 + 文件”独立锁下读取文件内容，并短暂重新取得状态锁合并快照元数据。慢速或较大的快照不会再让无关会话因状态锁超时而漏掉认领。仅在 `PostToolUse` 才发现的路径或 before 快照失败会明确降级为 partial `after-only-receipt`，不会伪造新增、删除或文本补丁，也不会阻断工具。每个 uncertainty scope 最多保留两个 writer 摘要和一个常态 timeout `pending.json`；压缩时先原子取走 pending，再把匿名时间提升到压缩时刻，因此乱序 writer 和并发清理都不会隐藏证据。

commit 标题格式为 `[Codex] <实际行为变化>`。最终写入和子任务结束后，执行任务的 AI 按 Hook 提供的 `prepare` 命令读取差异上下文，填写本回合专用报告。插件校验最终捕获的路径、动作和哈希。报告有效但归属不确定时只保留标注为目标的标题。经适用的补写流程后，报告仍缺失、无效、过期或漏文件时，使用文件动作标题并写明降级原因。不从聊天猜标题，也不默认验证通过。哈希绑定只证明报告对应哪份已捕获差异，不能证明每句自然语言都正确；审计覆盖不完整仍显示 partial。

新 commit 正文包含原因、实际变更及对应文件、必要的取舍与限制、分类验证、脱敏 `Request`、报告状态与来源、差异摘要及 session/turn ID。例如标题写“修复句柄选择优先级”，验证另写“构建通过；人工交互未执行”。完整 note 保留精确文件哈希、大小、P4 只读元数据、补丁、writer 身份、`changeDescription`、`descriptionStatus` 和 `descriptionDiffDigest`。

新回合的 `requestText` 保存脱敏并归一化空白后的原始请求，最多 12,000 字符，`requestCapture` 明确标记截断，另保留原始 prompt SHA-256。兼容保留 `promptSummary`；旧 prompt 只有摘要时沿用原记录，不读取旧聊天补写。note 只保存助手回复的哈希，不复制完整回复正文。

默认把不超过 64 MiB 的 DLL 和不超过 8 MiB 的其他文件写入 Git。更大的文件仍会在 notes 中记录哈希、大小和 P4 元数据。可通过 `CODEX_P4_DIFF_MAX_BLOB_BYTES` 调整阈值。

## 查看提交记录

默认布局下，在 GitHub Desktop 选择 **File > Add Local Repository**，添加 P4 工程根，保持在 `codex/local-history` 分支，从 **History** 查看各回合 commit。不要点击 Publish。

如果 Doctor 显示 `externalHistory=true`，工程目录仍是工作树，Git 元数据保存在 `historyRoot/.git`。此时 GitHub Desktop 可能找不到原工程条目。请将下列命令的 `<historyRoot>` 替换为 Doctor 返回的实际目录，直接查看提交和审计收据。不要在工程里重新初始化 Git。

```powershell
git -C "<historyRoot>" log -20 --oneline
git -C "<historyRoot>" notes --ref=codex-p4-diff show HEAD
```

在 Codex 中使用 Git commit/branch 审阅，或通过 GitHub Desktop History 查看完整归档。Stop hook 已记录的修改不会继续出现在 `Unstaged` 中。Codex 原生 `Last turn` /“上一轮”卡由宿主单独维护，可能遗漏子任务直接写入，插件提交不能回填它。默认让子任务分析、提供补丁，由主任务最终写入；子任务直接写入时，交付前通过 Git 核对全部 writer。

查看一条 commit 的完整审计收据：

```powershell
git notes --ref=codex-p4-diff show <commit>
```

## Doctor

先运行 `codex plugin list --json`，找到 `codex-p4-diff@billycszhao-plugins`，将其 `source.path` 填入 `$PluginRoot`。然后在 P4 工程根执行：

```powershell
$ProjectRoot = (Get-Location).Path
$PluginRoot = 'C:\path\shown-by-codex-plugin-list'
$SkillRoot = Join-Path $PluginRoot 'skills\codex-p4-diff'
$Runner = Join-Path $SkillRoot 'scripts\run_codex_p4_diff.ps1'

& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $Runner `
  --workspace $ProjectRoot `
  --project-root $ProjectRoot `
  --doctor
```

Doctor 对 P4 只读，首次运行可能在本地初始化 Git。仅检查已有仓库时，可在插件脚本目录导入 `codex_p4_diff` 并调用 `doctor_report(project_path, initialize=False)`，参数 `project_path` 为工程的 `pathlib.Path` 对象。重点核对以下结果。

- `ready=true`
- `p4Mode=read-only`
- `p4Writes=false`
- 默认 `historyRoot` 等于解析后的 `projectRoot`。`externalHistory=true` 时，`historyRoot` 指向外置仓库
- `branch=codex/local-history`
- 工程 Git 没有 remote

## P4 与 Git 安全边界

插件只允许调用 `p4 info`、`where`、`fstat`、`diff`、`opened` 和 `print`。P4 checkout、changelist 归属、shelve 和 submit 继续由用户、P4V、Unreal Source Control 或项目工具负责。

两种布局都直接使用真实 P4 工作树。不要对它执行 Git checkout、switch、discard、restore、reset、clean、merge 或 rebase，这些操作可能改写工程文件。文件恢复继续使用正常 P4 流程。

不要给该 Git 仓库添加 remote，也不要绕过 `pre-push` hook。commit 和 notes 可能包含项目源码及本地元数据，只应用于本地审阅。

## 迁移与常见问题

- 0.3 可能创建过 P4 pending CL；0.5 不修改这些 CL，由用户继续在 P4V 中管理。
- 0.4 的外置历史不会被 0.5 导入或删除，可作为旧记录保留。
- 0.5.3 的第一个新任务会删除旧 shell 解析器产生的非路径所有权记录。
- 0.5.4 会把所有权状态迁移到 schema 8，只保留所属活跃回合写入前清单中的真实路径，并用可续期短租约和 epoch-scoped token 防止 registry 重建后的旧 token 复用；不再保留随历史路径增长的 generation 计数表。
- 0.5.5 会复用并验证已有 owned marker 的 P4 client/server，并让首次多 client 歧义显示为可见告警；既有 P4 changelist 和历史 commit 不会被改写。
- 回合结束没有 commit：确认该回合确实改了文件，并确认升级后已经重启 Codex、信任 Hooks、新建任务。
- 新提交标题仍是聊天文案时，请核实安装版本、重新信任 Hooks 并新建任务。若新标题只列文件名，请检查审计记录的 `descriptionStatus` 和本回合报告。旧提交保持原样。
- `Unstaged` 为空：切换到最新 Git commit/branch 审阅；原生“上一轮”卡不是完整归档的保证。
- 首次发现多个可映射 client：在预期工程根用 `--port` 和 `--client` 显式运行 Doctor，修正 P4 环境或 P4V workspace 选择后再新建任务。Hook 告警按 fail-open 处理，不阻断正常工具操作；歧义未解决时不会建立该任务的历史记录。
- 已有 owned marker 无法验证：修复 marker 所绑定 client/server 的 P4 登录或映射，不要删除 marker，也不要把既有 history 改绑到另一 client。
- Doctor 显示 `ready=false`：检查 P4 登录和映射、Git 是否可用、工程是否已有外来 `.git`、是否配置了 remote，以及当前分支是否为 `codex/local-history`。
- 同一路径被另一会话锁定：只有租约未过期且 session、活跃回合、状态、写入前清单和 claim token 均一致时才视为活跃；默认租约为十分钟并在同回合继续操作时续期。Windows 路径键忽略大小写但保留原始显示形式；接管会更换 token，使旧回合只能生成收据。
- Shell 覆盖为 `partial`：查看 Hook 反馈及 Git note 中的 `coverageWarnings`。这是未能静态确认全部写入目标的可见告警，不会阻断命令，也不会伪造精确写入前内容。
- commit 失败：插件会把冻结事务或 Stop-timeout after 快照放入项目级恢复队列，于后续 prompt、任务结束或其他会话启动后自动重试；重复失败不会阻断新回合，修复 Git 分支、remote、权限等根因后仍会再次恢复。不要删除本地 State 中的事务、恢复标记和快照。

更详细的架构与故障排查见插件内的 `skills/codex-p4-diff/references/p4-git-mapping.md`。
