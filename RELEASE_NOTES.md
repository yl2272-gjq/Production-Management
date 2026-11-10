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
