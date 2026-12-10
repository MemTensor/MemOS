# 测试精简映射

本次只修改测试和测试说明。以下映射以清理开始时的工作树为基线，包含当时尚未提交的测试。

## 核心取舍

- 640 项缩为约 200 项；最终数量与实测结果见 [README](README.md)。计数使用 Node 测试运行器，包含展开的子测试。
- 110 个测试文件合并为 40 个。每个主题文件只导入一次依赖，原有局部夹具保留在场景作用域中；没有添加隐藏测试加载器。
- 保留全部 24 个适配器的注册检查，以及 Hook/扩展入口与提交事件声明检查；11 个通用提交 Hook 使用一个轻量输入/输出表逐项断言。
- 完整 Skill 安装/卸载由 24 个缩为 4 个实现家族（Qwen JSON、Kimi TOML、OpenCode 扩展、千问个人目录）；Codex 授权、DSH 配置及共享文件回滚另测。
- 删除 24 个适配器各自重复的 Viewer 修复＋部署循环，以及另一套 24 个适配器连续部署循环。完整包替换、幂等文件时间、事务回滚仍由 install 中的独立测试验证。
- OpenCode v1/Kilo 的相同 Bridge 输入链路保留 v1；v2、Pi、DSH、Cline 的不同原生回调分别验证。
- 创建上下文/绑定只保留一个普通 Hook 的重型 HTTP/CLI 链路；千问的个人目录、身份及采集格式继续单测。
- 共享卸载矩阵保留 Codex＋目录别名，以及 DSH 受损接入修复/用户编辑保护；省略原来的卸载顺序和宿主排列。
- Doubao/Prime 自动建空间各保留已结束会话；不再同时跑进行中/已结束的两套完整链路。
- Codex 清单协议使用内存 stdio 夹具，验证启动参数、初始化顺序、分块输出、无法启动及不支持协议；省略真实操作系统子进程启动验证，避免 2.5 秒启动计时波动。
- 保留账号/项目/轮次隔离、未知回执禁止重传、已接受快照不可变、原文与源时间、冷热恢复、超时、迁移及事务回滚的代表边界。

## 如何读取映射

“合并”表示明确列出的契约由保留测试承担。“省略独立组合”表示该具体场景不再单测；相关基准仅标明仍保留的业务边界，**不表示逐场景等价覆盖**。矩阵模板保留原名，具体缩减范围见上面的取舍。
保留编号按原文件顶层测试/矩阵从 0 开始，仅用于对照旧工作树。所有被移除的顶层测试及矩阵均列在下面；没有把旧套件搬到其他执行目录。

## 文件与场景

### adapters/activation.test.ts

去向/相关基准：[adapters/hook-retrieval.test.ts](adapters/hook-retrieval.test.ts)、[core/turn-retrieval.test.ts](core/turn-retrieval.test.ts)。保留原编号：无。

- **省略独立组合（0）**：unbound hook returns before opening a transcript or emitting context。

### adapters/add-cli-http.test.ts

去向/相关基准：[adapters/add-cli-http.test.ts](adapters/add-cli-http.test.ts)。保留原编号：0、6、7。

- **省略独立组合（1）**：correct reuses personal add without bindings or host identity and reads JSON files。
- **省略独立组合（2）**：correct rejects malformed materials, unauthorized targets and expired host identity without uploading。
- **省略独立组合（3）**：add text submits once to every bound Space and returns the actual per-Space task IDs。
- **省略独立组合（4）**：add reads structured JSON from file or stdin and restricts explicit writes to one bound Space。
- **省略独立组合（5）**：add rejects unauthorized targets, invalid input and stale identity before submitting。

### adapters/all-agent-skill-repair.test.ts

去向/相关基准：[adapters/install.test.ts](adapters/install.test.ts)。保留原编号：无。

- **省略独立组合（0）**：${profile.id}: Viewer repair and deployment replace the complete MemOS Skill bundle。

### adapters/cli-hooks.test.ts

去向/相关基准：[adapters/hook-retrieval.test.ts](adapters/hook-retrieval.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### adapters/cline-user-turn.test.ts

去向/相关基准：[adapters/native-retrieval.test.ts](adapters/native-retrieval.test.ts)。保留原编号：0、1、2、3、4、5、6。

原有场景保留；只调整归档位置或代表参数。

### adapters/codex-authorization.test.ts

去向/相关基准：[adapters/codex-authorization.test.ts](adapters/codex-authorization.test.ts)。保留原编号：0、2。

- **省略独立组合（1）**：Viewer install, repair and recheck report pending authorization until native trust is confirmed。

### adapters/create-context-http.test.ts

去向/相关基准：[adapters/hook-retrieval.test.ts](adapters/hook-retrieval.test.ts)、[core/space.test.ts](core/space.test.ts)。保留原编号：无。

- **省略独立组合（0）**：${agent}: real Hook subprocess creates context while unbound and only the following user turn reaches add/message。

### adapters/deploy.test.ts

去向/相关基准：[adapters/install.test.ts](adapters/install.test.ts)。保留原编号：0、4、9、15。

- **省略独立组合（1）**：deployment replaces the legacy Skill set in its recorded directory including customized old references。
- **省略独立组合（2）**：deployment upgrades Skills, repairs missing files and removes all obsolete files in the bundle。
- **省略独立组合（3）**：deployment replaces edited MemOS Skills while retaining the host configuration。
- **省略独立组合（5）**：invalid configuration is reported before skill writes while unrelated adapters still update。
- **省略独立组合（6）**：shared Codex and dcode skills update both ownership records and remain recognized as installed。
- **省略独立组合（7）**：a failing shared adapter prevents partially updating its shared skills or ownership records。
- **省略独立组合（8）**：deployment follows recorded custom skill and configuration locations。
- **省略独立组合（10）**：native adapters with missing files remain deployment targets even when installation health checks fail。
- **省略独立组合（11）**：deployment groups shared skills through symlink directory aliases and preserves the aliases。
- **省略独立组合（12）**：an active installation lock rejects deployment before writing any adapter file。
- **省略独立组合（13）**：deployment CLI reports no installations, successful updates and invalid configuration failures with correct exit codes。
- **省略独立组合（14）**：deployment rejects non-object JSON configuration and hook containers without changing files。

### adapters/doubao-capture.test.ts

去向/相关基准：[adapters/doubao-capture.test.ts](adapters/doubao-capture.test.ts)。保留原编号：1、3。

- **省略独立组合（0）**：late completion seals its own turn once and preserves third-party Skill records。
- **省略独立组合（2）**：project selection requires an exact bound root and remains valid through the final commit。
- **省略独立组合（4）**：conflicting native and cache finals remain pending even with a successful end signal。
- **省略独立组合（5）**：MemOS Skill calls and results stay complete in Doubao storage and upload。

### adapters/doubao-host.test.ts

去向/相关基准：[adapters/doubao-host.test.ts](adapters/doubao-host.test.ts)。保留原编号：1、2。

- **省略独立组合（0）**：two concurrent conversations resolve their explicitly selected workspace and exact active answer。
- **省略独立组合（3）**：an unordered receiving start blocks the preceding invocation until native order is known。
- **省略独立组合（4）**：a successful terminal event is immutable and has the timestamp of the first successful receipt。
- **省略独立组合（5）**：watch arms on directory creation and can be closed and restarted。

### adapters/doubao-projects.test.ts

去向/相关基准：[adapters/doubao-projects.test.ts](adapters/doubao-projects.test.ts)。保留原编号：0。

- **省略独立组合（1）**：maps only a matching project reference and a workspace identifying one native project。
- **省略独立组合（2）**：rejects a torn journal or multiple live stores instead of refreshing from a stale list。

### adapters/doubao-work/skill.test.ts

去向/相关基准：[core/doubao-work.test.ts](core/doubao-work.test.ts)、[adapters/install.test.ts](adapters/install.test.ts)。保留原编号：无。

- **省略独立组合（0）**：Doubao repairs the bundled Skill suite and preserves subsequent user edits on uninstall。
- **省略独立组合（1）**：installed Doubao CLI resolves native identity before submitting the literal question to shared search。

### adapters/hook-deadline.test.ts

去向/相关基准：[adapters/hook-retrieval.test.ts](adapters/hook-retrieval.test.ts)。保留原编号：0、4。

- **省略独立组合（1）**：an already exhausted deadline never starts identity preparation or retrieval。
- **省略独立组合（2）**：local requests propagate the absolute budget to the service。
- **省略独立组合（3）**：cloud search respects remaining deadline instead of resetting its 15-second timeout。

### adapters/hook-initialization-deadline.test.ts

去向/相关基准：[adapters/hook-retrieval.test.ts](adapters/hook-retrieval.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### adapters/hook-retrieval.test.ts

去向/相关基准：[adapters/hook-retrieval.test.ts](adapters/hook-retrieval.test.ts)。保留原编号：0、1、2、5、6、7、8、9。

- **省略独立组合（3）**：session opening does not emit the cached overview。
- **省略独立组合（4）**：same-turn session restoration injects the verified retrieval instead of an overview。
- **省略独立组合（10）**：user text helper excludes ignored and synthetic text even with user source metadata。

### adapters/install-transaction.test.ts

去向/相关基准：[adapters/install.test.ts](adapters/install.test.ts)。保留原编号：0、1。

- **省略独立组合（2）**：aliases of one shared file receive the same conflicting-content protection。
- **省略独立组合（3）**：a staging cleanup failure after rename still rolls back the file that was replaced。

### adapters/memos-owned-skill-filter.test.ts

去向/相关基准：[core/upload-content.test.ts](core/upload-content.test.ts)。保留原编号：无。

- **合并（0）**：${agent} uploads ${tool} Skill arguments and complete results。 归一化后的完整 Skill 参数与输出统一由 upload-content 的混合 Skill 投影测试验证；不再按 Agent 标签重复建库。

### adapters/native-retrieval-edge.test.ts

去向/相关基准：[adapters/native-retrieval.test.ts](adapters/native-retrieval.test.ts)。保留原编号：0、4、5。

- **省略独立组合（1）**：Bridge clears same-turn retrieval when the service explicitly invalidates it。
- **省略独立组合（2）**：DSH retrieves the same user turn after memory is enabled again。
- **省略独立组合（3）**：DSH refreshes same-turn context after the service invalidates the prior binding。

### adapters/native-retrieval.test.ts

去向/相关基准：[adapters/native-retrieval.test.ts](adapters/native-retrieval.test.ts)。保留原编号：0、1、2、4。

- **合并（3）**：Cline: beforeRun searches only the current user message and beforeModel remains observational。 当前用户输入、个人/项目结果及 beforeModel 仅观察的断言并入同文件 Cline continuation 测试。

### adapters/native-upgrade.test.ts

去向/相关基准：[adapters/install.test.ts](adapters/install.test.ts)。保留原编号：2、5、6。

- **省略独立组合（0）**：native preparation leaves the filesystem untouched and uses the same Skill suite for Doubao。
- **省略独立组合（1）**：Doubao upgrades an owned single-Skill manifest in its recorded directory。
- **省略独立组合（3）**：Prime upgrade retires its helpers and installs unified commands in the recorded skill directory。
- **省略独立组合（4）**：DSH upgrade retains its recorded configuration location despite a new environment default。
- **省略独立组合（7）**：every adapter remains unchanged on consecutive deployments。

### adapters/opencode-capture.test.ts

去向/相关基准：[adapters/source-time.test.ts](adapters/source-time.test.ts)。保留原编号：1。

- **省略独立组合（0）**：${agent} preserves all Skill arguments and results in storage and upload。

### adapters/prime-agent/capture.test.ts

去向/相关基准：[adapters/prime-agent/capture.test.ts](adapters/prime-agent/capture.test.ts)。保留原编号：0、1。

原有场景保留；只调整归档位置或代表参数。

### adapters/project-space-http.test.ts

去向/相关基准：[adapters/project-space-http.test.ts](adapters/project-space-http.test.ts)。保留原编号：0。

- **省略独立组合（1）**：native session search resolves the active turn and refuses its expired context。

### adapters/qwenwork.test.ts

去向/相关基准：[adapters/qwenwork.test.ts](adapters/qwenwork.test.ts)。保留原编号：2、4。

- **省略独立组合（0）**：QwenWork first installation creates an absent personal root through the Viewer HTTP route and retains it on redeploy。
- **省略独立组合（1）**：QwenWork submission uses source identity while unbound and rejects mismatched or incomplete transcripts。
- **省略独立组合（3）**：shared identity reader preserves Antigravity identities and ignores tool-result user envelopes。

### adapters/skill-install.test.ts

去向/相关基准：[adapters/install.test.ts](adapters/install.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### adapters/skill-replacement.test.ts

去向/相关基准：[adapters/install.test.ts](adapters/install.test.ts)。保留原编号：0、2。

- **省略独立组合（1）**：repair removes stale Codex discovery copies without following Skill symlinks。

### adapters/trace-time.test.ts

去向/相关基准：[adapters/source-time.test.ts](adapters/source-time.test.ts)。保留原编号：0、1。

- **省略独立组合（2）**：Cursor uses the generation receipt for admission and the per-message clock for chat time。
- **省略独立组合（3）**：Cursor split tool calls inherit their native message clock without a wrapper timestamp。
- **省略独立组合（4）**：a native message time remains verifiable when its stored turn is selected for history。
- **省略独立组合（5）**：all 24 registered adapters preserve the host clock through capture and queue projection。

### adapters/uninstall-shared.test.ts

去向/相关基准：[adapters/install.test.ts](adapters/install.test.ts)。保留原编号：0、4。

- **省略独立组合（1）**：a historical unregistered manifest still protects its shared file。
- **省略独立组合（2）**：an explicitly uninstalled peer does not keep an owned file alive。
- **省略独立组合（3）**：uninstalling an absent adapter is a no-op even if another manifest needs repair。
- **省略独立组合（5）**：DSH remains manageable after its configuration block is removed。
- **省略独立组合（6）**：a damaged Doubao installation does not open the native host when resolving a turn。

### core/acceptance-only.test.ts

去向/相关基准：[core/turn-upload.test.ts](core/turn-upload.test.ts)。保留原编号：0、2。

- **省略独立组合（1）**：a legacy ${status} row with a confirmed receipt is not uploaded again。

### core/agent-disconnect.test.ts

去向/相关基准：[core/connection.test.ts](core/connection.test.ts)。保留原编号：2。

- **省略独立组合（0）**：removing Agent configuration stops native collection and queued uploads while retaining the Space binding after restart。
- **省略独立组合（1）**：uninstall through server disables the retained project binding and closes capture admission。

### core/auto-history-batches.test.ts

去向/相关基准：[core/history.test.ts](core/history.test.ts)。保留原编号：0、6。

- **省略独立组合（1）**：due live deliveries preempt an earlier history batch and a delayed live retry does not stall history。
- **省略独立组合（2）**：resuming a partial automatic upload keeps the original order and skips only covered messages。
- **省略独立组合（3）**：automatic generator skips newly covered work while its previous batch was in flight。
- **省略独立组合（4）**：an unsent automatic batch invalidated by a lower token limit leaves repacking to its manifest。
- **省略独立组合（5）**：next-turn binding admits earlier completed history and excludes the active and creation turns across rebind。
- **省略独立组合（7）**：upgrading preserves old uncertain terminal attempts while a definitive retry can continue。
- **省略独立组合（8）**：a lazy catalog for a missing owner distinguishes empty selections from unmatched records。

### core/auto-history-selection.test.ts

去向/相关基准：[core/history.test.ts](core/history.test.ts)。保留原编号：0、1、2、3、6。

- **省略独立组合（4）**：expiry between selecting a local turn and reading it preserves and verifies the remaining messages。
- **省略独立组合（5）**：OpenCode native history rereads only surviving parts of an assistant message。

### core/auto-history-service.test.ts

去向/相关基准：[core/history.test.ts](core/history.test.ts)。保留原编号：2、5、7。

- **省略独立组合（0）**：new binding durably schedules once, resumes after restart, and uploads whole sessions in original order with original chat_time。
- **省略独立组合（1）**：history retry holds the next session across restart while new live uploads take precedence。
- **省略独立组合（3）**：background processing admits a live turn while a session is being prepared and cancels the unbound target。
- **省略独立组合（4）**：a new binding freezes the project-wide turn cap, and one large session spans multiple reader groups。
- **省略独立组合（6）**：a definitive rejection after the delivery was '+terminal+' clears only its uncertain outcome。
- **省略独立组合（8）**：alternating receipts from two spaces keep both session iterators and preserve per-space order。

### core/automatic-native-space.test.ts

去向/相关基准：[core/space.test.ts](core/space.test.ts)。保留原编号：0、1。

原有场景保留；只调整归档位置或代表参数。

### core/automatic-space.test.ts

去向/相关基准：[core/space.test.ts](core/space.test.ts)。保留原编号：1、2、3。

- **省略独立组合（0）**：resuming an unbound Codex session creates once, imports eligible project history and uploads the triggering round exactly once。
- **省略独立组合（4）**：new session startup initializes only installed, configured and unpaused Agents。
- **省略独立组合（5）**：a triggering round completing while create is in flight is covered once across live and history。
- **省略独立组合（6）**：an ordinary Hook turn initializes without a Skill call and preserves the source user time。
- **省略独立组合（7）**：the shared extension Bridge passes the native message timestamp into automatic initialization。
- **省略独立组合（8）**：a Codex user message flushed before its native turn boundary is not lost during initialization。
- **省略独立组合（9）**：an unbound session moved between native source paths can still initialize when resumed。

### core/bind-records.test.ts

去向/相关基准：[core/upload-content.test.ts](core/upload-content.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### core/build.test.ts

去向/相关基准：[core/runtime.test.ts](core/runtime.test.ts)。保留原编号：0、1。

原有场景保留；只调整归档位置或代表参数。

### core/capture-capacity.test.ts

去向/相关基准：[core/upload-capacity.test.ts](core/upload-capacity.test.ts)。保留原编号：2。

- **省略独立组合（0）**：database and WAL share the warning and stop thresholds; space is rechecked after recovery。
- **省略独立组合（1）**：low free space stops a small database and freeing space reopens capture。

### core/cl100k-tokenizer.test.ts

去向/相关基准：[core/upload-capacity.test.ts](core/upload-capacity.test.ts)。保留原编号：0、4。

- **省略独立组合（1）**：long unbroken English and numeric text is packed by BPE tokens instead of word count。
- **省略独立组合（2）**：token-limited Unicode fragments preserve original code points and source metadata。
- **省略独立组合（3）**：a code point that alone exceeds a tiny token budget reports an unsplittable message。

### core/claude-capture.test.ts

去向/相关基准：[core/claude-capture.test.ts](core/claude-capture.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### core/cli-commands.test.ts

去向/相关基准：[core/personal.test.ts](core/personal.test.ts)。保留原编号：无。

- **省略独立组合（0）**：both search argument forms preserve the literal query and current turn。
- **省略独立组合（1）**：invalid or retired commands never contact the local service。
- **省略独立组合（2）**：search accepts identity from environment without requiring the Skill to pass routing flags。

### core/cloud-capacity.test.ts

去向/相关基准：[core/upload-capacity.test.ts](core/upload-capacity.test.ts)。保留原编号：2。

- **省略独立组合（0）**：direct probe and response body share the four cloud slots until completion。
- **省略独立组合（1）**：opening a 20-Space project consumes no overview cloud slots。

### core/cloud-connection-storage.test.ts

去向/相关基准：[core/connection.test.ts](core/connection.test.ts)。保留原编号：0、1、3。

- **省略独立组合（2）**：three-part connection identities are backed up and retained without adopting current credentials。
- **省略独立组合（4）**：retiring saved algorithm settings does not acquire their bindings as engineering bindings。

### core/cloud-message-ids.test.ts

去向/相关基准：[core/cloud.test.ts](core/cloud.test.ts)。保留原编号：0、4。

- **省略独立组合（1）**：short existing IDs and missing IDs retain their established wire identity。
- **省略独立组合（2）**：hashing includes the whole original ID and distinct split identities。
- **省略独立组合（3）**：accepted long-ID snapshots stay unchanged and still cover their historical sources。

### core/cloud-protocol.test.ts

去向/相关基准：[core/cloud.test.ts](core/cloud.test.ts)。保留原编号：1、2。

- **省略独立组合（0）**：engineering protocol keeps POST, zero success code, Token and canonical fields。
- **省略独立组合（3）**：engineering create sends only space_name, and overview keeps the topic list contract。

### core/cloud-retry.test.ts

去向/相关基准：[core/cloud.test.ts](core/cloud.test.ts)。保留原编号：0。

- **省略独立组合（1）**：non-rate-limit failures retain uncertainty and do not expose retry delays。
- **省略独立组合（2）**：closing cloud client aborts active requests and rejects subsequent requests。

### core/cloud-service.test.ts

去向/相关基准：[core/turn-upload.test.ts](core/turn-upload.test.ts)、[core/connection.test.ts](core/connection.test.ts)。保留原编号：无。

- **合并（0）**：a valid acceptance receipt is sufficient even when downstream reports ${status}。 接收回执即完成、不得查询下游处理状态，统一由 turn-upload 的 acceptance-only 测试验证。
- **省略独立组合（1）**：switching away closes capture and switching back starts a new window without admitting the gap。

### core/cloud-space-list.test.ts

去向/相关基准：[core/space-scope.test.ts](core/space-scope.test.ts)、[adapters/project-space-http.test.ts](adapters/project-space-http.test.ts)。保留原编号：无。

- **省略独立组合（0）**：space list uses the engineering cloud route and current Key through local server, independently of project bindings。

### core/codex-capture.test.ts

去向/相关基准：[core/codex-capture.test.ts](core/codex-capture.test.ts)。保留原编号：0、1、5、9。

- **省略独立组合（2）**：expiry removes only bound live events and their reader copies across replay and history imports。
- **省略独立组合（3）**：Codex preserves history and unclassified events when a bound reader later sees the same source。
- **省略独立组合（4）**：an outdated reader checkpoint is rebuilt from the host file and discarded if the source is absent。
- **省略独立组合（6）**：unparsed trailing bytes prevent retirement even when a replacement has all parsed records。
- **省略独立组合（7）**：a receipt can resolve against an unchanged source without writing its checkpoint。
- **省略独立组合（8）**：closing after the last rollout is read preserves its traces even if the file disappears before restart。
- **省略独立组合（10）**：a source unbound by another connection during recovery is quarantined before its next read。
- **省略独立组合（11）**：closing while the last ${validHeader ? 'valid' : 'malformed'} Codex header is read preserves the pending receipt。
- **省略独立组合（12）**：Codex activation stops if the service closes during header discovery。

### core/codex-submit-identity.test.ts

去向/相关基准：[core/codex-submit-identity.test.ts](core/codex-submit-identity.test.ts)。保留原编号：0、1。

- **省略独立组合（2）**：Codex submit with the readable current ID returns its exact mapping, but an old ID cannot attach to the current turn。
- **省略独立组合（3）**：Codex ${expireDuringFlush ? 'late reader completion' : 'expired submit'} cannot return context or reserve a new turn。

### core/config.test.ts

去向/相关基准：[core/configuration.test.ts](core/configuration.test.ts)。保留原编号：3。

- **省略独立组合（0）**：engineering connections reject retired protocol settings and keep the shared address。
- **省略独立组合（1）**：loading saved protocol settings removes them without changing current engineering connection identity。
- **省略独立组合（2）**：new and legacy configs persist bounded automatic history settings independently of manual confirmation。
- **省略独立组合（4）**：connection identity isolates effective credentials and stays stable across restarts。
- **省略独立组合（5）**：legacy configs initialize their installation identity once before deriving credential identity。

### core/connection-service.test.ts

去向/相关基准：[core/connection.test.ts](core/connection.test.ts)。保留原编号：3。

- **省略独立组合（0）**：credential changes invalidate capture, overview and host delivery markers。
- **省略独立组合（1）**：search discards an old response after credentials change away and back in the same millisecond。
- **省略独立组合（2）**：overview refresh discards an old response after credentials change away and back。

### core/copilot-capture.test.ts

去向/相关基准：[core/copilot-capture.test.ts](core/copilot-capture.test.ts)。保留原编号：0、3。

- **省略独立组合（1）**：a delayed Copilot stop reads only its own submitted turn and ignores later malformed lines。
- **省略独立组合（2）**：Copilot waits for the matching stop acknowledgement and all tool results。

### core/create-context-service.test.ts

去向/相关基准：[core/space.test.ts](core/space.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### core/cursor-capture.test.ts

去向/相关基准：[core/cursor-capture.test.ts](core/cursor-capture.test.ts)。保留原编号：0、2、3、4、8。

- **省略独立组合（1）**：Cursor splits an identified native answer and multiple tool results without reusing its message id。
- **省略独立组合（5）**：Cursor joins Glob reported as Grep and three separate Grep calls by native ID。
- **省略独立组合（6）**：Cursor uploads ambiguous calls without borrowing tool IDs from another call or turn。
- **省略独立组合（7）**：Cursor checkpoints a recovered native boundary while waiting for the end and reuses it after restart。
- **省略独立组合（9）**：Cursor persists the ${scenario} transcript lookup error before a queued shutdown。

### core/deliveries.test.ts

去向/相关基准：[core/turn-upload.test.ts](core/turn-upload.test.ts)。保留原编号：0、1。

原有场景保留；只调整归档位置或代表参数。

### core/delivery-schedule.test.ts

去向/相关基准：[core/turn-upload.test.ts](core/turn-upload.test.ts)。保留原编号：1、8。

- **省略独立组合（0）**：retry eligibility uses persisted due time without attempt limit or duplicate enqueue reset。
- **省略独立组合（2）**：historical source time does not age a newly requested upload; explicit retry can replace expired history。
- **省略独立组合（3）**：expiry runs while paused and preserves the successful destination receipt。
- **省略独立组合（4）**：status polls respect due times independently from upload eligibility。
- **省略独立组合（5）**：legacy rows receive a one-time migration enqueue time, without reviving failed requests。
- **省略独立组合（6）**：stale destinations cannot occupy the bounded dispatch head or keep the scheduler immediately due。
- **省略独立组合（7）**：automatic history repacking retains the original expiry instead of extending retention。
- **省略独立组合（9）**：an in-flight task that expires cannot be restored to pending by failure handling。
- **省略独立组合（10）**：malformed accepted receipts cannot spin polling or leave history running after restart。

### core/dialog-bind.test.ts

去向/相关基准：[core/space-scope.test.ts](core/space-scope.test.ts)。保留原编号：4。

- **省略独立组合（0）**：binding, viewing local bindings, and unbinding operate offline without cloud metadata。
- **省略独立组合（1）**：dialog binding enforces the twenty-space limit before another cloud request。
- **省略独立组合（2）**：dialog space operations agree on the project for ${target.cwd} without a business session。
- **省略独立组合（3）**：dialog space operations retain the business session project when a nested project is registered later。

### core/dialog-unbind.test.ts

去向/相关基准：[core/space-scope.test.ts](core/space-scope.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### core/doubao-history.test.ts

去向/相关基准：[core/doubao-history.test.ts](core/doubao-history.test.ts)。保留原编号：1。

- **省略独立组合（0）**：explicit history import requires the installed adapter, exact project and a verified terminal signal。
- **省略独立组合（2）**：a known session assigned to another project cannot be materialized into it。
- **省略独立组合（3）**：existing records with the same native ID and different content abort the full import。

### core/doubao-projects.test.ts

去向/相关基准：[core/doubao-projects.test.ts](core/doubao-projects.test.ts)。保留原编号：0。

- **省略独立组合（1）**：refresh persists only Doubao names and drops archived candidates without touching bindings。

### core/doubao-work.test.ts

去向/相关基准：[core/doubao-work.test.ts](core/doubao-work.test.ts)。保留原编号：1。

- **省略独立组合（0）**：uninstalled Doubao adapter cannot resolve a native turn。
- **省略独立组合（2）**：Doubao starts space management before the first binding, writes to the exact project and can bind again after the last removal。
- **省略独立组合（3）**：Doubao creates a Space during an active turn and only archives the following turn。

### core/dsh-tool-calls.test.ts

去向/相关基准：[core/dsh-tool-calls.test.ts](core/dsh-tool-calls.test.ts)。保留原编号：0、3。

- **省略独立组合（1）**：standalone tool/call and assistant-only calls both remain uploadable。
- **省略独立组合（2）**：identical call IDs in different sessions or turns are independent。
- **省略独立组合（4）**：live DSH capture coalesces paired events, supports fallback and resets per turn (${reverse})。

### core/engineering-service.test.ts

去向/相关基准：[core/cloud.test.ts](core/cloud.test.ts)、[core/turn-retrieval.test.ts](core/turn-retrieval.test.ts)。保留原编号：无。

- **省略独立组合（0）**：project search and upload acceptance use engineering fields and keep local turn validation。

### core/engineering-tool-content.test.ts

去向/相关基准：[core/cloud.test.ts](core/cloud.test.ts)。保留原编号：3。

- **省略独立组合（0）**：failed batch gets array content for the single tool call while all source evidence stays intact。
- **省略独立组合（1）**：tool-call prose is wrapped losslessly and existing content arrays and other messages stay intact。
- **省略独立组合（2）**：tool-call-only inputs without content also use the engineering content array。
- **合并（4）**：empty native tool returns use a temporary placeholder only in the upload body。 空工具结果占位、原始消息不变已由保留的 project/personal HTTP 上传测试同时断言。

### core/history-batching-http.test.ts

去向/相关基准：[core/history.test.ts](core/history.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### core/history-retry.test.ts

去向/相关基准：[core/history.test.ts](core/history.test.ts)、[core/turn-upload.test.ts](core/turn-upload.test.ts)、[core/upload-capacity.test.ts](core/upload-capacity.test.ts)。保留原编号：无。

- **省略独立组合（0）**：legacy unsent capacity failure can be explicitly retried and oversized messages split without losing content。
- **省略独立组合（1）**：manual retry spans multiple batches despite old failures and preserves successful destinations and receipts。

### core/http-capacity.test.ts

去向/相关基准：[core/http.test.ts](core/http.test.ts)。保留原编号：0、2。

- **省略独立组合（1）**：an early 413 reaches a sender that continues writing a declared oversized request。
- **省略独立组合（3）**：aborting a partially read body releases its slot and leaves diagnostics unchanged。
- **省略独立组合（4）**：capture paused by storage pressure returns 507 without writing a diagnostic。

### core/http.test.ts

去向/相关基准：[core/http.test.ts](core/http.test.ts)。保留原编号：0、1。

- **省略独立组合（2）**：session reads refresh titles before validation and paginate visible sessions in stable order。
- **省略独立组合（3）**：only the project creation response includes the Space ID on a partial failure。
- **省略独立组合（4）**：the retired overview-delivery endpoint no longer changes session or host markers。

### core/internal-ids.test.ts

去向/相关基准：[core/identity.test.ts](core/identity.test.ts)。保留原编号：2、3。

- **省略独立组合（0）**：bounded keys retain exact short identities and distinguish long identities and namespaces。
- **省略独立组合（1）**：long internal keys stay under 60 characters through capture, lookup and restart。

### core/memory-browser.test.ts

去向/相关基准：[core/http.test.ts](core/http.test.ts)。保留原编号：0、1。

原有场景保留；只调整归档位置或代表参数。

### core/memos-owned-skill-cases.test.ts

去向/相关基准：[core/claude-capture.test.ts](core/claude-capture.test.ts)、[core/upload-content.test.ts](core/upload-content.test.ts)。保留原编号：无。

- **合并（0）**：the five recorded Skill outputs retain their original byte lengths and hashes。 删除仅校验静态夹具自身字节数/哈希的断言，并移除无引用的 JSON 夹具；原文保真仍由原生采集和 upload-content 验证。
- **省略独立组合（1）**：${sample.id}: retain and upload the complete Skill read with its original mixed output。
- **省略独立组合（2）**：a complete installed Skill call and delayed result survive restart and upload。

### core/message-identity-receipts.test.ts

去向/相关基准：[core/identity.test.ts](core/identity.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### core/message-identity.test.ts

去向/相关基准：[core/identity.test.ts](core/identity.test.ts)。保留原编号：3、4。

- **省略独立组合（0）**：Codex completed execution becomes two stable messages with one shared call identity。
- **省略独立组合（1）**：message metadata never promotes a role-bearing execution event id to a message id。
- **省略独立组合（2）**：${agent} text parts and tool events retain unique stable message ids。

### core/overview-http.test.ts

去向/相关基准：[core/http.test.ts](core/http.test.ts)。保留原编号：2。

- **省略独立组合（0）**：HTTP session opening never fetches or exposes an expired overview。
- **省略独立组合（1）**：HTTP dialog binding and session opening do not fetch an automatic overview。
- **省略独立组合（3）**：search CLI returns and stores the same compact text from the cloud once, including empty results。

### core/overview-service.test.ts

去向/相关基准：[core/overview.test.ts](core/overview.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### core/overview-store.test.ts

去向/相关基准：[core/overview.test.ts](core/overview.test.ts)。保留原编号：0、1。

原有场景保留；只调整归档位置或代表参数。

### core/persistence.test.ts

去向/相关基准：[core/turn-upload.test.ts](core/turn-upload.test.ts)。保留原编号：无。

- **合并（0）**：uncertain uploads stop across restart while valid acceptance receipts finish without processing checks。 未知结果重启后禁止重传及已接收回执完成，分别由 turn-upload 的 interrupted sends 和 acceptance-only 测试验证。

### core/personal-cli.test.ts

去向/相关基准：[core/personal.test.ts](core/personal.test.ts)。保留原编号：5、10、12。

- **省略独立组合（0）**：standalone personal commands and old aliases use only the local server。
- **省略独立组合（1）**：personal add accepts a supplied conversation and structured messages without host identity。
- **省略独立组合（2）**：knowledge-base CLI options map to their actual cloud field names through local HTTP。
- **省略独立组合（3）**：install/config commands preserve cloud CLI keys but call local management only。
- **省略独立组合（4）**：delete requires an explicit memory ID or explicit all flag。
- **省略独立组合（6）**：personal list refuses a page larger than the engineering API limit before local HTTP。
- **省略独立组合（7）**：existing host search routing and malformed host identities cannot fall back to personal memory。
- **省略独立组合（8）**：command help and output format are handled without contacting any service。
- **省略独立组合（9）**：rerank model stays fixed and chat rejects search-only filter options before HTTP。
- **省略独立组合（11）**：host chat/extract/feedback carry verified context while messages preserve explicit conversation IDs。

### core/personal-cloud.test.ts

去向/相关基准：[core/personal.test.ts](core/personal.test.ts)。保留原编号：5、7、9、12、13、15。

- **省略独立组合（0）**：personal search and pagination accept personal envelopes and never project fields。
- **省略独立组合（1）**：engineering search and add accept omitted conversation IDs while messages still requires one。
- **省略独立组合（2）**：personal add projects long message IDs without changing source messages or retry identity。
- **省略独立组合（3）**：engineering personal list enforces the fifty-item page limit before making a cloud request。
- **省略独立组合（4）**：personal cloud accepts only the engineering numeric zero success envelope。
- **省略独立组合（6）**：origin encodes opaque IDs once without duplicate version segments。
- **省略独立组合（8）**：authentication fallback is bounded and prefixed keys are preserved。
- **省略独立组合（10）**：probe follows ping fallbacks and requires an explicit successful API envelope。
- **省略独立组合（11）**：failed task queries preserve their original cloud status and failure details。
- **省略独立组合（14）**：each probe step has a five-second deadline。

### core/personal-config.test.ts

去向/相关基准：[core/configuration.test.ts](core/configuration.test.ts)。保留原编号：2、4、5。

- **省略独立组合（0）**：the shared address combines environment base and prefix without saving overrides。
- **省略独立组合（1）**：retired personal and project address environment variables cannot split cloud access。
- **省略独立组合（3）**：personal defaults merge with cloud CLI environment defaults without writing overrides。

### core/personal-server.test.ts

去向/相关基准：[core/personal.test.ts](core/personal.test.ts)。保留原编号：0、3、4、6、10。

- **省略独立组合（1）**：search never infers cloud Agent or conversation fields from host or configured defaults。
- **省略独立组合（2）**：standalone add does not fabricate a default conversation while host add retains provenance。
- **省略独立组合（5）**：admin exposes cloud CLI keys without credentials and changing the shared URL deactivates old-connection bindings。
- **省略独立组合（7）**：personal search retains body and only memory ID across supported response envelopes。
- **省略独立组合（8）**：terminal personal search projects body and memory ID while list and show retain their response。
- **省略独立组合（9）**：personal search skips entries without body text and preserves failed results。

### core/processing-retry.test.ts

去向/相关基准：[core/turn-upload.test.ts](core/turn-upload.test.ts)。保留原编号：6。

- **合并（0）**：accepted history drains all sessions without querying downstream failure or resending earlier batches。 确认接收后释放历史队列且继续实时上传，统一由 turn-upload 的 acceptance-only 测试验证。
- **省略独立组合（1）**：an accepted live receipt and frozen body survive restart and time passing without processing retries。
- **省略独立组合（2）**：legacy processing failure resumes the original history selection from its accepted receipt。
- **合并（3）**：unavailable status queries do not hold accepted history or introduce retries。 不轮询下游状态、不得因状态接口不可用阻塞队列，统一由 turn-upload 的 acceptance-only 测试验证。
- **省略独立组合（4）**：unbinding an accepted destination never restores its previous content to pending。
- **省略独立组合（5）**：each Space retains its acceptance receipt without downstream polling or duplicate submissions。

### core/queue-capacity.test.ts

去向/相关基准：[core/upload-capacity.test.ts](core/upload-capacity.test.ts)。保留原编号：0。

- **省略独立组合（1）**：shared snapshots consume bytes once; history waits at the prospective UTF-8 size and resumes with the same binding。
- **省略独立组合（2）**：a saturated explicit history job stays dormant across sync passes and resumes after capacity returns。
- **省略独立组合（3）**：more than 10,000 legacy unclaimed snapshots can start draining without existing receipts。

### core/recall-format.test.ts

去向/相关基准：[core/upload-content.test.ts](core/upload-content.test.ts)。保留原编号：1。

- **省略独立组合（0）**：topic content preserves returned order and text and uses only summary and description。
- **省略独立组合（2）**：partial project hits retain valid content and fields while empty or malformed fields are omitted。

### core/repair-message-ids.test.ts

去向/相关基准：[core/identity.test.ts](core/identity.test.ts)。保留原编号：0、3。

- **省略独立组合（1）**：409 repair leaves ${protectedCase} untouched。
- **省略独立组合（2）**：409 repair reprojects legacy ${agent} split messages and keeps source bodies intact。
- **省略独立组合（4）**：maintenance CLI previews an explicit batch and rejects unknown options。

### core/runtime.test.ts

去向/相关基准：[core/runtime.test.ts](core/runtime.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### core/skill-capture-upgrade.test.ts

去向/相关基准：[core/upload-content.test.ts](core/upload-content.test.ts)。保留原编号：1。

- **省略独立组合（0）**：history projects full context before selecting a result-only source。
- **省略独立组合（2）**：native replay restores partial owned controls before legacy metadata is discarded。

### core/skill-read-batches.test.ts

去向/相关基准：[core/upload-content.test.ts](core/upload-content.test.ts)。保留原编号：1。

- **省略独立组合（0）**：Codex uploads complete Skill ${sample.name} with call identity and exit status。

### core/space-create-defaults.test.ts

去向/相关基准：[core/space.test.ts](core/space.test.ts)。保留原编号：3。

- **省略独立组合（0）**：engineering create with ${label} uses the project root and sends only space_name。
- **省略独立组合（1）**：Viewer create accepts empty name and domain and persists the project path。
- **省略独立组合（2）**：optional create fields still reject malformed input and require current host identity。

### core/space-list-scope.test.ts

去向/相关基准：[core/space-scope.test.ts](core/space-scope.test.ts)。保留原编号：1、3、5。

- **省略独立组合（0）**：scope routes account and project lists, with host metadata outside business input。
- **省略独立组合（2）**：project selection follows host root across tool directories and concurrent sessions。
- **省略独立组合（4）**：normal CLI sends only scope and automatically routes native host identity even from another cwd。
- **省略独立组合（6）**：DSH CLI resolves the native session automatically for project scope。

### core/task-boundary.test.ts

去向/相关基准：[core/claude-capture.test.ts](core/claude-capture.test.ts)、[core/upload-content.test.ts](core/upload-content.test.ts)。保留原编号：无。

- **省略独立组合（0）**：historical materialization preserves third-party Skill reads locally and in uploads。

### core/tool-records.test.ts

去向/相关基准：[core/upload-content.test.ts](core/upload-content.test.ts)。保留原编号：4。

- **省略独立组合（0）**：bind calls and results remain body-free controls while sibling task content survives。
- **省略独立组合（1）**：persisted bind controls pair late results only inside the same session and turn。
- **省略独立组合（2）**：legacy Skill metadata never makes a complete Skill call or result a bind exclusion。
- **省略独立组合（3）**：conflicting bind and unrelated invocations remain intact。

### core/trace-retention-deliveries.test.ts

去向/相关基准：[core/retention.test.ts](core/retention.test.ts)。保留原编号：0、1、2。

- **省略独立组合（3）**：history waiting for space drops a selected row if retention deletes it before enqueue。
- **省略独立组合（4）**：redacting a partial historical receipt preserves only the split projections actually sent。
- **省略独立组合（5）**：retention keeps the frozen body for an identified surviving source whose evidence was corrected。

### core/trace-retention.test.ts

去向/相关基准：[core/retention.test.ts](core/retention.test.ts)。保留原编号：0、3。

- **省略独立组合（1）**：a populated clock-format database upgrades without attributing old traces to live capture。
- **省略独立组合（2）**：startup and the existing maintenance timer clean offline while uploads are paused。
- **省略独立组合（4）**：WorkBuddy retention matches the other final-answer representation without hiding an independent native message。

### core/trace-time-upgrade.test.ts

去向/相关基准：[core/retention.test.ts](core/retention.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### core/turn-retrieval.test.ts

去向/相关基准：[core/turn-retrieval.test.ts](core/turn-retrieval.test.ts)。保留原编号：0、1、2、3、4、17、18、19。

- **省略独立组合（5）**：a completed retrieval is invalidated when its space binding changes。
- **省略独立组合（6）**：a thrown search error leaves identity usable and does not poison the next turn。
- **省略独立组合（7）**：session start never injects an overview or searches without a submitted input。
- **省略独立组合（8）**：late replay of a previous submission cannot search its input under the new turn identity。
- **省略独立组合（9）**：search input is stripped before events reach capture and receipt persistence。
- **省略独立组合（10）**：upload-only configuration ${JSON.stringify(setting)} preserves completed current-turn retrieval。
- **省略独立组合（11）**：upload-only configuration does not invalidate a real search that is in flight。
- **省略独立组合（12）**：${source} session opening preserves a valid current-turn retrieval without overview reads。
- **省略独立组合（13）**：ordinary capture callbacks do not load or expose overview state。
- **省略独立组合（14）**：an expired automatic retrieval budget does not begin another search。
- **省略独立组合（15）**：an automatic search that exceeds its budget cannot cache or inject a late response。
- **省略独立组合（16）**：creation identity persistence excludes transient deadline and cancellation budget。

### core/unified-cloud-config.test.ts

去向/相关基准：[core/configuration.test.ts](core/configuration.test.ts)。保留原编号：1、3。

- **省略独立组合（0）**：one environment base and prefix serve every cloud operation without persisting overrides。
- **省略独立组合（2）**：prefix joining avoids duplication and rejects URL escapes before saving。

### core/upload-scheduler.test.ts

去向/相关基准：[core/turn-upload.test.ts](core/turn-upload.test.ts)。保留原编号：0、3。

- **省略独立组合（1）**：expired tasks are cleaned while paused and do not upload on resume。
- **省略独立组合（2）**：background wake uploads new tasks without polling accepted receipts or overlapping uploads。
- **省略独立组合（4）**：shutdown persists an uncertain upload and restart never resends it。
- **省略独立组合（5）**：shutdown keeps SQLite open until active HTTP handlers drain。
- **省略独立组合（6）**：a malformed acceptance response is blocked rather than replayed or polled forever。

### core/upload-skill-projection.test.ts

去向/相关基准：[core/upload-content.test.ts](core/upload-content.test.ts)。保留原编号：0、2、5、8。

- **省略独立组合（1）**：the whole mixed shell pair uploads its original Skill and search output。
- **省略独立组合（3）**：third-party Skill records remain intact in upload and local storage。
- **省略独立组合（4）**：native execution evidence deduplicates wrappers while preserving both Skill and business results。
- **省略独立组合（6）**：unknown wrapper output or an unpaired aliased search prevents removing the wrapper pair。
- **省略独立组合（7）**：a turn containing only a Skill read still uploads the complete call and result。

### core/upload-tokens.test.ts

去向/相关基准：[core/upload-capacity.test.ts](core/upload-capacity.test.ts)。保留原编号：1、2、3、8、9、12、15。

- **省略独立组合（0）**：upload prose and tool arguments use cl100k_base counts, including mixed Unicode。
- **省略独立组合（4）**：legacy byte settings are removed rather than reinterpreted as tokens。
- **省略独立组合（5）**：a Chinese round below 19000 tokens uploads despite exceeding 39000 UTF-8 bytes。
- **省略独立组合（6）**：${history ? 'history' : 'live'} splits a long tool result without losing reasoning or tool evidence。
- **省略独立组合（7）**：a partial live upload resumes after restart without resending accepted fragments or changing raw timestamps。
- **省略独立组合（10）**：never-attempted legacy byte blocks recover but uncertain sends remain blocked。
- **省略独立组合（11）**：an explicit project add bypasses the automatic token budget and is not split。
- **省略独立组合（13）**：a server-rejected unbroken word can shrink without cutting Unicode or losing its original source。
- **省略独立组合（14）**：ordinary cloud rate limiting keeps the frozen request and uses backoff rather than creating smaller uploads。

### core/upload-without-validation.test.ts

去向/相关基准：[core/turn-upload.test.ts](core/turn-upload.test.ts)。保留原编号：无。

- **省略独立组合（0）**：upload sends ${name} without local format rejection。

### core/workbuddy-titles.test.ts

去向/相关基准：[core/workbuddy-titles.test.ts](core/workbuddy-titles.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### viewer-cloud-config.test.ts

去向/相关基准：[viewer-settings.test.ts](viewer-settings.test.ts)。保留原编号：2、3、5。

- **省略独立组合（0）**：settings mask the saved Key and submit only an explicit replacement or clear。
- **省略独立组合（1）**：settings reveal the saved Key only on demand and never submit viewing as a replacement。
- **省略独立组合（4）**：a failed reveal keeps the Key hidden and allows another attempt。

### viewer-history.test.ts

去向/相关基准：[viewer-settings.test.ts](viewer-settings.test.ts)。保留原编号：0、1。

- **省略独立组合（2）**：project and Space list hides disconnected Agents while preserving their stored binding。

### viewer-hook-authorization.test.ts

去向/相关基准：[viewer-settings.test.ts](viewer-settings.test.ts)。保留原编号：0。

原有场景保留；只调整归档位置或代表参数。

### viewer-memories.test.ts

去向/相关基准：[viewer.test.ts](viewer.test.ts)。保留原编号：1、4、5。

- **省略独立组合（0）**：all topics appear in one three-column table; only opening a topic loads entries and reveals the dialog。
- **省略独立组合（2）**：topic pagination fetches the server page and refresh clamps a removed last page。
- **省略独立组合（3）**：a pending entry request cannot update the viewer after navigation; an empty account stays empty。
- **省略独立组合（6）**：experience cards and source fields retain nested values, zero, false and legacy scalar records; timeline shows members。

### viewer-navigation.test.ts

去向/相关基准：[viewer.test.ts](viewer.test.ts)。保留原编号：0、1。

原有场景保留；只调整归档位置或代表参数。

### viewer-space-create.test.ts

去向/相关基准：[viewer-settings.test.ts](viewer-settings.test.ts)。保留原编号：2。

- **省略独立组合（0）**：Viewer creates with optional name=${JSON.stringify(name)} and domain=${JSON.stringify(domain)}。
- **省略独立组合（1）**：binding an existing Space still requires its ID。
- **省略独立组合（3）**：refresh displays the current Doubao name and keeps the selected directory with an older binding label。

### viewer.test.ts

去向/相关基准：[viewer.test.ts](viewer.test.ts)。保留原编号：0、3。

- **省略独立组合（1）**：the binding table displays the persisted project directory。
- **省略独立组合（2）**：the Agent project picker shows the scoped name while the shared group keeps its name。

## 清理后的附属文件

删除 `tests/fixtures/memos-skill-command-cases.json`：旧的固定输出/哈希矩阵移除后已无引用。四个仍有引用的 helpers 保留；没有新增测试依赖。
