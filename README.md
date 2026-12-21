# Scroll OCR Tool

Windows 滚动截图、本地 OCR 和 Linux 原稿校验工具。适合在远程桌面中处理长文本，尤其是无法直接复制文件的场景。

[中文使用说明](docs/使用说明.md) · [校验脚本](validate_dump.py) · [回归测试](tests/)

## 快速启动

1. 在 Windows 上安装带 Tcl/Tk 的 64 位 Python 3.12。下载并解压整个仓库。
2. 双击 `run.bat`。首次启动会通过 `setup.bat` 创建项目内的 `.venv` 并安装依赖，需要联网。已经有环境时直接启动。
3. 打开「截图与 OCR」框选正文。默认只保存长图。取消勾选「仅自动截图」可生成 `result.txt`。按 Esc 停止。
4. 在「Linux 校验」选择本地 TXT，填写远端原文件名。执行界面提示的 Linux 命令，框选返回的统计结果。无需让应用直接读取 Linux 原文件。

完整操作步骤也可在窗口的「使用说明」页签查阅。

## 校验顺序

| 检查 | 如何使用 |
| --- | --- |
| 整文件 | 对照 `wc -lc` 和 `md5sum`，先排除 BOM 和换行格式差异 |
| 400 行、50 行 | 用 GNU awk 批量统计或用 sed 单独取段，双击异常区间细分 |
| 逐行 | 比较字符数和 UTF-8 字节数，保留空格，排除换行 |
| 等长差异 | 使用远端 Perl 的 `Compress::Zlib` 生成逐行 CRC32，回看截图确认 |
| 格式检查 | 可选，用于 Cadence dump 的语法、序号、字段数和大小写检查 |

校验码只辅助定位。OCR 可能读错数字、缩进和视觉折行。请以原始画面和核实过的远端统计为准。Linux 命令由使用者在远程终端执行，程序不会主动连接服务器。

## 数据与运行环境

默认任务目录为 `output/<时间>/`。截图、识别文本和校验表不随仓库分发。程序在本机运行 RapidOCR，可生成用于人工复核的提示词，不会自动发送内容。成功重跑 OCR 会更新同一任务的结果，请先另存手工修改稿。

本机开发验证环境为 Windows、Python 3.12 和 Tk，使用项目内虚拟环境。仅安装 Python 依赖，鼠标和键盘操作依赖 Windows 交互式桌面。

## 开发与测试

```powershell
.\setup.bat
.\.venv\Scripts\python.exe app.py
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe validate_dump.py "example.txt" --expected-bytes 12345
```

校验脚本返回码 0 表示未发现规则异常，1 表示发现异常，2 表示参数或读取错误。涉及 Linux 命令的测试使用本机 Git Bash，缺少相关环境时会跳过。界面测试使用模拟数据，不会向其他软件发送键鼠事件。
