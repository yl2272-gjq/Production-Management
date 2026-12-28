# Corresponding source / 对应源码

## English

The project application source and local setup/build tools are in this repository and are also included in the evaluation ZIP. Use the exact source revision associated with the binary release, not an unrelated newer branch.

The production-workflow source update uses the same dependency declarations. The links and binary source materials below correspond to the historical Windows evaluation package.

PyMuPDF 1.28.2 source distribution:

- Metadata: https://pypi.org/pypi/PyMuPDF/1.28.2/json
- Source archive: https://files.pythonhosted.org/packages/a3/fb/b6761fa2d5266f2cdb24c3b91f4023070ab7848381417678e7a289a1d52a/pymupdf-1.28.2.tar.gz
- SHA-256: `5e0be7908a715aa20333caddd73f1d6f01e4cd0c26e869fa2dd0b7f344da2249`
- Build instructions: the archive's README and setup.py; upstream https://github.com/pymupdf/PyMuPDF/tree/1.28.2
- Installed runtime reports both PyMuPDF and MuPDF version 1.28.2. MuPDF source and its third-party dependencies/build materials must be covered by the source distribution or supplied alongside it.

certifi 2026.7.22 source metadata: https://pypi.org/pypi/certifi/2026.7.22/json

The prepared `Production-Management-v0.1.0-rc2-ThirdParty-Sources.zip` contains the original PyMuPDF, MuPDF and certifi source archives and a provenance/hash manifest. MuPDF was obtained from the official `ArtifexSoftware/mupdf-downloads` release, and its SHA-256 was checked against the official release asset digest:

- https://github.com/ArtifexSoftware/mupdf-downloads/releases/download/1.28.2/mupdf-1.28.2-source.tar.gz
- SHA-256: `44075a84e329db55b9bef5f342a70fd26d69e48ad1d33cb89d9664581c641156`
- The MuPDF source archive includes its bundled third-party sources and Windows build project files. Follow the upstream build documentation and the pinned PyMuPDF setup.py; build tools themselves are not bundled with this evaluation package.

Before publishing the binary release, verify source-archive availability and completeness, attach the corresponding source materials alongside the Windows ZIP, and keep them available to recipients. Merely adding LICENSE is not a substitute for fulfilling corresponding-source obligations. The Windows archive is an internal release candidate until the publication checklist in RELEASE_NOTES.md is complete.

## 简体中文

生产流程源码更新沿用原依赖声明。下列第三方源码链接和二进制对应材料适用于历史 Windows 试用包。

本仓库和试用包都包含项目自身源码及配置/构建工具。运行包必须对应明确的源码版本，不能拿不相关的新版本代替。

上方列出 PyMuPDF 1.28.2 的精确源码地址与 SHA-256；运行时报告的 MuPDF 版本同为 1.28.2。需要确认源码材料覆盖 MuPDF 及其构建所需的第三方内容。certifi 的对应源码信息也列在上方。

已准备的 `Production-Management-v0.1.0-rc2-ThirdParty-Sources.zip` 包含三个原始源码包和来源/哈希清单。MuPDF 包已按官方发布附件的 SHA-256 校验，并检查包含第三方源码和 Windows 构建项目文件；具体构建方法遵循包内上游文档和指定版本的 PyMuPDF setup.py。本试用包不附编译工具链。

正式发布二进制前，需验证源码包可获取且完整，将对应源码材料与 Windows ZIP 一起作为附件提供，并持续向接收者提供访问。仅增加 LICENSE 不能替代这些义务。完成 RELEASE_NOTES.md 的清单前，此 Windows 包只作为内部候选包。
