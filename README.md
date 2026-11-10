# Production Management

[English](#english) | [简体中文](#简体中文)

## English

A production management system for multiple manufacturing processes, using process cards and other source data exported from Tengyi MES (腾一 MES). It includes process card parsing, production scheduling, shop-floor reporting, and progress dashboards.

| Module | Purpose | Default local port |
| --- | --- | --- |
| CardParser | Parse and register process cards, and publish tasks | 8766 |
| PlanningPanel | Manage production tasks and scheduling | 8001 |
| ReportPanel | Manage scan-based reporting, accounts, and inspection records | 8767 |
| Dashboard | Display consolidated production progress | 8000 |

### Scope of this version

This repository contains a source-sharing candidate assembled from the working directories. A separate Windows evaluation package bundles the required runtimes; see [INSTALL.md](INSTALL.md) for setup and local startup. It includes the four modules' source code, frontend static files, dependency declarations, and existing launchers. It excludes real business databases, production Excel/PDF files, account data, uploaded originals, backups, original Git history, and bundled Python runtimes. Site-specific test scripts and internal operations documentation are not included. Tests for the public setup, launch and packaging adapters are included under `tests`.

The source snapshot includes code that had not yet been committed to the original repositories. `source-manifest.json` records `sha256_lf` for the selected source and documentation files: normalize CRLF to LF before hashing, so Git/Windows line-ending conversion does not cause false mismatches. The Windows ZIP uses a separate raw-byte `package-manifest.json`.

### Runtime requirements

The current `launch.py` checks that dependencies are loaded from each module's `python/Lib/site-packages` directory and that the Python user site is disabled. Cloning this repository or installing the requirements in a conventional virtual environment alone does not satisfy these launcher requirements.

Before running the system, provide a compatible, controlled Python runtime and dependencies for each module. The Windows evaluation package adds `00-Setup.bat` and four numbered launchers. GitHub source downloads still exclude the runtimes. Do not distribute existing production data directories with the software. See each module's `requirements.txt` for its declared dependency versions.

### Configuration and startup (with complete runtimes available)

1. Create a separate development data root, such as `C:/Production-Management-Demo`, outside all module source directories.
2. Copy the four examples from `config-samples` into `C:/Production-Management-Demo/config`. If you change the data root, update every absolute path and `isolation_root` in the JSON files accordingly.
3. Assign a unique, stable `publisher_instance_id` to each new instance; the supplied identifiers are examples only. All four modules use the same `share_root`, while keeping separate data, backup, and temporary directories.
4. Open PowerShell in the module directory, specify its configuration, and run the startup check. For CardParser:

```powershell
$env:CNC_CONFIG = 'C:/Production-Management-Demo/config/CardParser.json'
.\start.bat --check-config
if ($LASTEXITCODE -ne 0) { throw 'Resolve configuration or runtime issues first' }
.\start.bat --no-browser
```

Use the corresponding configuration file for each other module. Passing the startup check does not establish that the complete business workflow works correctly. First validate import, publication, collection, and reporting with fictional data.

When creating the initial administrator, ReportPanel reads the initial password from the `CNC_BOOTSTRAP_ADMIN_PASSWORD` environment variable; see `backend/database.py` for implementation details. Set your own password and do not commit it to the repository. No preconfigured account database is supplied.

All sample configurations bind to `127.0.0.1`. Modules exchange published data through the shared directory; configure collection sources in the relevant management interfaces to match your local deployment. Publishing the source code does not deploy a public web service.

### Development notes and limitations

- Some legacy entry points still contain paths from the original development machine. Always provide explicit configuration as described above.
- This packaging work does not modify business logic. Full integration testing across the four modules and acceptance testing with real data have not been performed for this candidate.
- Project code is licensed under **AGPL-3.0-only**; see [LICENSE](LICENSE) and [NOTICE](NOTICE). Third-party components retain their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and [SOURCE_AVAILABILITY.md](SOURCE_AVAILABILITY.md). Commercial use is allowed subject to the license terms, including applicable corresponding-source obligations.

---

## 简体中文

### 生产管理系统

面向多种制造工序的生产管理系统，以原有腾一 MES（Tengyi MES）导出的工艺流程卡及其他基础数据为输入，提供流程卡解析、生产排产、扫码报工与进度看板功能。

| 模块 | 用途 | 本机默认端口 |
| --- | --- | --- |
| CardParser | 流程卡解析、登记和任务发布 | 8766 |
| PlanningPanel | 生产任务与排产管理 | 8001 |
| ReportPanel | 扫码报工、账号及检验记录管理 | 8767 |
| Dashboard | 汇总展示生产进度 | 8000 |

### 此版本的范围

本仓库是从工作目录整理的源码分享候选版。另行制作的 Windows 试用包包含所需运行时；配置和启动方式见 [INSTALL.md](INSTALL.md)。包含四模块源码、前端静态文件、依赖声明和原有启动入口；不包含真实业务数据库、生产 Excel/PDF、账号数据、上传原件、备份、原 Git 历史或捆绑 Python。现场测试脚本与内部运维文档未纳入本版；公开配置、启动及打包工具的测试位于 `tests`。

源码保留当前工作目录的内容，包括尚未提交到原仓库的代码。`source-manifest.json` 对源码及文档记录 `sha256_lf`：计算前将 CRLF 统一为 LF，避免 Git/Windows 换行转换导致误报。Windows 包另用 `package-manifest.json` 校验实际文件字节。

### 运行条件

当前 `launch.py` 会验证依赖是否来自各模块的 `python/Lib/site-packages`，并要求禁用用户 site。因此，仅克隆此仓库或在普通虚拟环境中安装 requirements，不能直接满足原有启动器条件。

运行前需要为各模块提供匹配的受控 Python 运行时与依赖。Windows 试用包增加了 `00-Setup.bat` 和四个编号启动入口；GitHub 源码下载仍不含运行时。不要把现有生产环境的数据目录一起复制给其他使用者。各模块依赖版本以本目录内 `requirements.txt` 为准。

### 配置与启动（具备完整运行时后）

1. 建立独立的开发数据根，例如 `C:/Production-Management-Demo`，不要放在任何模块源码目录内。
2. 将 `config-samples` 中四份示例复制到 `C:/Production-Management-Demo/config`。若更改数据根，需同步修改 JSON 内全部绝对路径与 `isolation_root`。
3. 为每个新实例更换唯一且稳定的 `publisher_instance_id`；本例中的标识仅用于演示。四模块使用同一 `share_root`，各自拥有独立数据、备份和临时目录。
4. 在模块目录打开 PowerShell，指定配置并检查。以 CardParser 为例：

```powershell
$env:CNC_CONFIG = 'C:/Production-Management-Demo/config/CardParser.json'
.\start.bat --check-config
if ($LASTEXITCODE -ne 0) { throw '请先解决配置或运行时问题' }
.\start.bat --no-browser
```

其他模块使用各自同名配置文件。启动检查不代表完整业务验收；先用虚构数据验证导入、发布、采集和报工流程。

ReportPanel 首次建立管理员时从环境变量 `CNC_BOOTSTRAP_ADMIN_PASSWORD` 读取初始密码，具体要求见 `backend/database.py`。请自行设置，不要将密码写入仓库。此仓库不提供现成账号数据库。

配置样例全部绑定 `127.0.0.1`。模块之间通过共享目录交换发布数据，具体采集来源需在相应管理界面按本地部署设置。不要将源码发布理解为已经部署了公网服务。

### 开发与限制

- 部分旧入口仍有原开发机路径常量；按上述流程始终提供显式配置。
- 本次整理不修改业务代码，没有执行完整四模块联调或真实数据验收。
- 项目代码采用 **AGPL-3.0-only**，详见 [LICENSE](LICENSE) 和 [NOTICE](NOTICE)。第三方组件保留各自许可，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 和 [SOURCE_AVAILABILITY.md](SOURCE_AVAILABILITY.md)。允许商用，但须遵守相应许可和提供对应源码的要求。

