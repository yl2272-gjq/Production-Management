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

This source release includes all four modules and adds PlanningPanel updates for scheduling and publication, ledger validation and backup, optional hours reuse, and Excel reconciliation. See [RELEASE_NOTES.md](RELEASE_NOTES.md) for details and [INSTALL.md](INSTALL.md) for runtime setup. The historical Windows evaluation ZIP corresponds to its own tagged source revision. The GitHub checkout includes source, frontend assets, dependency declarations, launchers, and fictional tests. Production records and runtimes are distributed separately from the source checkout.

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

All sample configurations bind to `127.0.0.1`. CardParser publishes the confirmed card catalog and unit task packages to the shared directory. PlanningPanel collects the machining tasks and publishes plans. ReportPanel collects the unit tasks, matches a scanned order and operation code to a card operation, and publishes reporting records. Dashboard collects the card, plan and report publications and joins them by the stable card operation ID. Configure the collection roots in each module's settings if they differ from the common local share.

### Fictional workflow

From the checkout root, use Python 3.14 and the four controlled Windows runtimes:

```powershell
python tools/demo_workflows.py --output C:/Production-Management-Example
```

Choose a new local output directory outside the checkout. If the runtimes are installed in a separate directory, pass it with `--runtime-root`. Enter a local demo password when prompted. The example publishes three fictional cards, detects overlapping assignments on one machine, reuses matching hours, records two pieces from a matched QR payload, and collects the results in Dashboard. It also produces a three-sheet ledger export and a seven-sheet read-only comparison. Run `python -m unittest discover -s tests -v` for regressions. Set `CNC_PLANNING_PYTHON` to the PlanningPanel interpreter if the test runner uses a different Python installation.

### Development notes and limitations

- Use explicit configuration when launching the modules. The current CardParser and ReportPanel defaults use module-local directories.
- The demonstration starts from constructed, confirmed card data and covers the local publication interfaces. PDF extraction, production deployment, and shop-floor acceptance are outside this validation. The ledger report describes differences in stored records and workbook values. It supplies no machine measurements.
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

本源码版提供四个模块，并更新排产发布、台账校验与备份、可选工时复用和 Excel 核对。功能详见 [RELEASE_NOTES.md](RELEASE_NOTES.md)，运行方式见 [INSTALL.md](INSTALL.md)。历史 Windows 试用包对应其标签上的源码版本。GitHub 工作副本包含源码、前端资源、依赖声明、启动入口和虚构数据测试。现场业务数据及运行时独立于源码工作副本。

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

配置样例全部绑定 `127.0.0.1`。CardParser 向共享目录发布已确认的流程卡目录和各单位任务包。PlanningPanel 采集机加任务并发布排产计划。ReportPanel 采集对应单位任务，用扫码的工单和工序代码匹配卡工序，发布报工记录。Dashboard 采集流程卡、排产和报工的发布结果，按稳定的卡工序标识汇总。使用不同采集目录时，在对应模块中配置本地路径。

### 虚构数据演示

在源码目录用 Python 3.14 执行上面的 `python tools/demo_workflows.py --output C:/Production-Management-Example`。目标应为源码工作副本外尚未创建的本地目录。四模块运行时在别处时传入 `--runtime-root`，按提示设置本地演示密码。脚本发布三份虚构流程卡，检查同机排产冲突、工时匹配复用、扫码匹配和待人工核对、报工及看板采集，并生成三表台账导出和七表只读核对。运行 `python -m unittest discover -s tests -v` 可复验回归。测试解释器与排产解释器分开时，把 `CNC_PLANNING_PYTHON` 指向后者。

### 开发与限制

- 按上述流程使用显式配置启动。当前 CardParser 和 ReportPanel 的默认目录位于各自模块内。
- 演示从构造的已确认流程卡开始，覆盖本机发布与采集接口。PDF 提取、现场部署和生产验收未纳入本次验证。台账核对反映记录和表格数值的差异，未使用机器实测时间。
- 项目代码采用 **AGPL-3.0-only**，详见 [LICENSE](LICENSE) 和 [NOTICE](NOTICE)。第三方组件保留各自许可，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 和 [SOURCE_AVAILABILITY.md](SOURCE_AVAILABILITY.md)。允许商用，但须遵守相应许可和提供对应源码的要求。

