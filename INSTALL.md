# Windows evaluation package / Windows 试用包

## English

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

## 简体中文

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
