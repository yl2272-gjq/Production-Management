# Installation / 安装指南

## Current GitHub source · English

1. Use the pinned controlled runtimes listed in `dependency-inventory.json`. Place the corresponding `python` directory under each module to use the numbered Windows launchers. Preserve each runtime's dependency metadata and licenses. Use Python 3.14 for repository setup, packaging and test discovery.
2. From the source checkout, run `00-Setup.bat` to create an isolated loopback instance under `instance`. Alternatively, place the four JSON samples in a separate local directory and adjust their absolute paths and instance IDs. All modules can share one local exchange directory. Keep each module's data, upload, backup and temporary directories separate.
3. Run each numbered launcher with `--check-config`. Then launch the module normally and keep its terminal open. With manual JSON configuration, run the module's `start.bat --config <path> --check-config`, then remove `--check-config` to start the service. ReportPanel asks for a locally chosen initial password when run with the numbered launcher.
4. Publish confirmed tasks in CardParser. Collect the shared tasks in PlanningPanel and ReportPanel. Publish schedules and report records from those modules, then refresh sources in Dashboard.

PlanningPanel keeps local backups in `backup_dir`. Its optional `backup_mirror_dir` defaults to `null`. For local mirror testing, use a short, separate directory under the isolation root. In the work-hours page, `导出 Excel` downloads the current ledger, and `从 Excel 追加` → `下载核对结果` downloads the comparison for that preview. The apply action writes selected ledger changes. Downloads and preview cancellation leave business records intact.

For a reproducible data set and local workflow, see [Fictional workflow](README.md#fictional-workflow). The demo uses temporary exchange and data locations under the output directory, with background services left stopped.

## 当前 GitHub 源码 · 简体中文

1. 使用 `dependency-inventory.json` 列明的受控运行时。使用编号启动器时，在各模块目录下放入对应的 `python` 目录，并保留依赖元数据和许可证。仓库配置、打包和测试发现使用 Python 3.14。
2. 在源码工作副本运行 `00-Setup.bat`，在 `instance` 下建立本机隔离实例。也可将四份 JSON 样例放在单独的本地目录，调整其中的绝对路径和实例标识。四个模块可以使用同一个本地交换目录，各模块的数据、上传、备份和临时目录分别设置。
3. 给四个编号启动器添加 `--check-config` 检查配置，再正常启动模块并保留终端。手工配置时，执行模块的 `start.bat --config <路径> --check-config`，检查通过后去掉 `--check-config` 启动。编号启动器首次运行 ReportPanel 时会提示在本机设置初始密码。
4. 在 CardParser 发布已确认任务，在 PlanningPanel 和 ReportPanel 采集共享任务，分别发布排产计划与报工记录，再到 Dashboard 刷新数据源。

PlanningPanel 的本地备份存于 `backup_dir`，可选的 `backup_mirror_dir` 默认为 `null`。模拟镜像时使用隔离根内一个路径较短的独立目录。在工时台账中，「导出 Excel」下载当前台账，「从 Excel 追加」→「下载核对结果」下载本次预览的核对报告。只有应用操作才写入选定变更，下载和取消预览都保留原业务记录。

可复现的数据和操作见 [虚构数据演示](README.md#虚构数据演示)。演示只在输出目录下写入测试数据和交换文件，后台服务保持关闭。

## Historical Windows evaluation package / 历史 Windows 试用包

### English

This package is for isolated local evaluation on Windows x64. It does not contain production data. It is not a certified production deployment or a complete end-to-end manufacturing demonstration.

1. Download the Windows ZIP from the release assets. GitHub's automatic **Source code (zip)** does not include Python runtimes.
2. Extract it completely to a writable local folder. Keep that location after setup; configurations contain absolute paths. Do not put it inside an existing module's production directory.
3. Double-click `00-Setup.bat`. It creates `instance/config`, empty per-module storage and unique instance IDs. Repeating setup preserves the same configurations and data. Partial configurations and moved installations require manual recovery; they are not reset automatically.
4. Double-click `01-Start-CardParser.bat`, `02-Start-PlanningPanel.bat`, `03-Start-ReportPanel.bat`, and `04-Start-Dashboard.bat` as needed. Keep their console windows open. Ctrl+C stops a module. Closing a browser tab does not stop the service.
5. At the first ReportPanel startup, choose and confirm a password of at least eight characters. Input is hidden. The initial username is `admin`; there is no shared default password. The password is passed only to the child process via its environment and is stored by the application's password-hashing logic, not in configuration files.

| Module | Local URL |
| --- | --- |
| CardParser | http://127.0.0.1:18766 |
| PlanningPanel | http://127.0.0.1:18001 |
| ReportPanel | http://127.0.0.1:18767 |
| Dashboard | http://127.0.0.1:18000 |

All modules bind only to loopback, use development mode, and store their data under this package's `instance` folder. Test-environment labels are expected. This package does not configure access for other computers or an Internet-facing service.

The shared directory is `instance/share`. Import your own authorized, fictional test inputs into CardParser, then configure the downstream modules' collection sources to use the corresponding published paths under this shared directory. Merely starting the four modules does not populate the dashboards. No business sample data or automated full workflow is included in this release candidate.

If a port is occupied, stop the conflicting evaluation instance or edit the corresponding JSON `port` field to a free port. Never terminate an unrelated service. Use `01-Start-CardParser.bat --check-config` (and the other numbered launchers) to validate configuration and dependency availability without starting a service.

Source-only checkout: provide each module's matching embedded `python` directory first. Preserve all license files and installed package metadata. Exact runtime and dependency versions are recorded in `dependency-inventory.json`.

For upgrades, back up the entire instance and use a separately verified migration process. Do not run setup to reset an existing instance or silently replace its identities. This first evaluation package does not supply an upgrade or password-recovery wizard.

### 简体中文

此包面向 Windows x64 本机隔离试用，不含生产数据。它不是经过正式生产验收的部署包，也不是自带完整制造业务数据的演示系统。

1. 下载 Release 附件中的 Windows ZIP。GitHub 自动提供的 **Source code (zip)** 不含 Python 运行时。
2. 完整解压到有写权限的本地目录。首次配置后保持目录位置不变，因为配置使用绝对路径。不要放入已有模块的生产目录。
3. 双击 `00-Setup.bat`，创建 `instance/config`、各模块空数据目录和独立实例标识。重复配置会保留原身份和数据；配置不完整或安装目录被移动时会停止，不自动重置。
4. 按需双击四个编号的 `Start` 文件。黑色终端窗口需要保持打开；按 Ctrl+C 停止对应服务。关闭浏览器不会停止服务。
5. 首次启动 ReportPanel 时输入并确认至少 8 个字符的密码，输入不回显。初始用户名为 `admin`，没有通用默认密码。密码仅经子进程环境传入，由程序哈希保存，不写入配置文件。

本地访问地址见上表。所有模块只监听回环地址，采用开发模式，数据写在本包 `instance` 目录中；出现测试环境标识是预期行为。此包不开放局域网或互联网访问。

共享目录为 `instance/share`。先使用有权使用的虚构测试资料在 CardParser 中导入并发布，再在下游模块配置共享目录下对应的采集来源。仅启动程序不会生成看板内容。此候选版本不附业务样例数据，也未提供完整流程的一键演示。

端口被占用时，停止冲突的试用实例，或在对应 JSON 中修改 `port`，不要终止无关服务。运行编号启动文件并附加 `--check-config` 可以只检查配置和依赖，不启动服务。

仅下载源码的用户需要先准备各模块匹配的 `python` 目录，并保留依赖元数据和许可证。精确版本见 `dependency-inventory.json`。

升级前需备份整个实例，使用另行验证的迁移流程。不要通过重新配置来清空已有实例或替换身份。本版暂未提供升级向导或密码找回向导。
