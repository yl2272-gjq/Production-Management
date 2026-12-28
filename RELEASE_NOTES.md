# Production workflow source update

## English

| Update | Public source changes |
| --- | --- |
| Plan publication | Preserve short-operation and work-period handling, add plan publication safeguards and align scheduling controls. |
| Ledger backup and plan management | Validate ledger backup output, improve retries and mirror rotation, and surface record and plan-management status. The mirror is optional. |
| Hours fill and reuse | Ledger insertion is off by default. When selected, it records the confirmed hours and can apply them to eligible waiting operations with the same drawing, part name and operation. Existing matches, ambiguity, revoked cards and ineligible quantities limit reuse. |
| Ledger check and search | Refine Excel import diagnostics, export an importable three-sheet workbook, download a read-only seven-sheet report for append previews, and search scheduled and card tasks together. |

The reconciliation tabs are `说明`, `系统有-CNC`, `系统有-铣床`, `系统有-钻床`, `Excel有系统没有`, `两边不同` and `红字问题`. They summarize the saved Excel preview and ledger history. Downloading the workbook leaves the ledger unchanged. Use the demo and test commands in the README to verify the fictional workflow, including same-machine conflicts, scan matching, hours reuse and a shared Dashboard view.

This entry covers the GitHub source update. The fictional integration starts with constructed card data. Site installation, shop-floor acceptance, and distribution of a rebuilt Windows ZIP are outside this update. Dependency versions and AGPL-3.0-only licensing carry forward.

## 简体中文

| 更新 | 公开源码内容 |
| --- | --- |
| 排产发布 | 保留原有短工时与跨工作时段处理，补齐计划发布保护和排产界面联动。 |
| 台账备份与计划管理 | 校验台账备份输出，改进重试和镜像轮换，展示记录及计划管理状态。镜像为可选配置。 |
| 工时补录与复用 | 默认不勾选存入台账。选中后记录本次确认的工时，并可复用到图号、零件名称和工序一致且符合条件的待补工序。已有候选、歧义、撤销和不适用数量会限制复用。 |
| 台账核对与联合搜索 | 改进 Excel 导入提示，提供三表可导回台账、追加预览七表只读核对，并让同一个搜索框筛选排产任务和流程卡任务。 |

核对报告的七张表为「说明」「系统有-CNC」「系统有-铣床」「系统有-钻床」「Excel有系统没有」「两边不同」「红字问题」。报告整理导入预览和台账历史，下载前后台账内容一致。按 README 的演示与测试命令可检查同机冲突、扫码匹配、工时复用及看板汇总。

本条记录适用于 GitHub 源码。虚构联调从构造的流程卡开始。现场安装、生产验收和重新打包 Windows 试用包未纳入本次更新。依赖版本及 AGPL-3.0-only 许可证沿用原版。

---

# v0.1.0-rc2 — Windows evaluation candidate

## English

Includes the four application modules, isolated first-run setup, numbered Windows launchers, bundled Python runtimes, AGPL-3.0 project licensing, third-party notices and dependency inventory. No production databases, account credentials or production attachments are supplied.

Verification completed on Windows:

- Setup/launcher/build regression tests: 11 passed.
- An extracted package's complete file set and SHA-256 checks were verified before initialization.
- CardParser, PlanningPanel, ReportPanel and Dashboard passed `--check-config` and served their local home pages.
- ReportPanel created an administrator from a generated test-only password; valid login succeeded and an incorrect password was rejected.
- Test processes were stopped after verification. Test databases are outside the downloadable archive.

Limitations: this is a local evaluation candidate, not a production-certified release. Full process-card import → scheduling → reporting → dashboard acceptance, real production data, a second clean Windows machine, upgrade recovery and multi-computer operation have not been validated for this candidate. No sample business dataset is included. Python 3.8.10 is retained for three legacy modules and has not been upgraded or security-certified by this packaging exercise.

Manual publication checklist:

1. Commit/push the source additions with GitHub Desktop, after reviewing the changes.
2. Associate the release with that exact commit and use tag `v0.1.0-rc2`. Mark it as a pre-release.
3. Attach the matching Windows ZIP, its SHA-256 file, and the corresponding third-party source materials described in SOURCE_AVAILABILITY.md. Do not attach `.test-runs`, a configured instance or the original project workspace.
4. Verify the downloads and the source links before directing others to them. Keep a copy of the release assets and their matching source revision.

## 简体中文

本候选版包括四模块、隔离首次配置、编号启动入口、随包 Python、AGPL-3.0 项目许可证、第三方说明及依赖清单。不附生产数据库、账号凭据或生产附件。

已验证：11 项配置/启动/打包回归测试；解压包完整文件集合及 SHA-256；四模块配置检查和首页访问；报工管理员初始化、正确密码登录和错误密码拒绝。测试进程已停止，测试数据库不在下载包中。

仍未验证：完整导入→排产→报工→看板业务验收、真实生产资料、第二台干净 Windows 电脑、升级恢复及多机访问。本版没有业务样例数据。三个旧模块沿用 Python 3.8.10，此次打包未对其进行升级或安全认证。

发布时由你通过 GitHub Desktop 提交源码变更，再在对应提交上创建 `v0.1.0-rc2` 预发布版。附件须包含 Windows ZIP、SHA-256 和对应第三方源码材料。不要上传 `.test-runs`、配置后的实例或原工作区。附件准备齐全、下载校验通过后再分享。
