# Third-party components / 第三方组件

## English

Production Management project code is licensed under **AGPL-3.0-only**. Third-party components keep their own licenses; applying the project license does not relicense them.

`dependency-inventory.json` records each module's actual installed package versions, declared licenses, upstream links, and license-file paths relative to `python/Lib/site-packages`. Packages duplicated across modules may have different versions. The complete runtime directories retain these files, including licenses of vendored dependencies. Python's own notices are in each module's `python/LICENSE.txt`.

The inventory contains 88 module/package entries. The runtime families are Python 3.14.7 (CardParser) and Python 3.8.10 (the other modules). This matches the existing controlled launchers; it is not a claim that these are the latest supported or security-reviewed versions.

Notable components:

- PyMuPDF 1.28.2 and MuPDF 1.28.2: the AGPL route is used, not an Artifex commercial license. Preserve the upstream notices and provide corresponding source and build materials when distributing binaries. PyMuPDF's installed COPYING file is only a short license identifier; the complete AGPL text is supplied in the project LICENSE.
- NumPy and its bundled numerical libraries, Pillow and its bundled image libraries: preserve their complete shipped notices, including notices for components inside binary wheels.
- FastAPI, Pydantic, Starlette, Uvicorn, APScheduler, OpenPyXL, xlrd, olefile, zxing-cpp, and supporting packages retain their listed MIT/BSD/Apache/other licenses.
- certifi (ReportPanel tooling dependency) declares MPL-2.0; retain its license and source availability information if this bundled copy is redistributed.

See `SOURCE_AVAILABILITY.md` for pinned source locations and release-publication requirements. A package inventory is an engineering record, not an independent legal certification. Newly added or upgraded dependencies need a new review.

## 简体中文

项目代码采用 **AGPL-3.0-only**，第三方组件保留其原许可证，不因项目许可证而被重新授权。

`dependency-inventory.json` 记录各模块实际安装的版本、许可声明、上游链接和许可证文件位置。路径相对于各自的 `python/Lib/site-packages`。同一依赖在不同模块可能版本不同；运行时包保留这些许可文件和内嵌依赖声明，Python 本身的许可位于 `python/LICENSE.txt`。

清单包含 88 条模块/依赖记录。CardParser 使用 Python 3.14.7，其余模块使用 Python 3.8.10，沿用当前受控启动环境；这不表示版本最新或已完成安全评估。

PyMuPDF/MuPDF 使用 AGPL 路线，分发二进制时需同时落实对应源码和构建材料的提供要求。NumPy、Pillow 等 wheel 内还可能包含其他库，必须保留其完整许可。ReportPanel 的 certifi 声明 MPL-2.0，也需保留许可及源码获取信息。详细源码映射及发布要求见 `SOURCE_AVAILABILITY.md`。

清单是工程核查记录，不等同于独立法律认证；新增或升级依赖后需要重新核对。
