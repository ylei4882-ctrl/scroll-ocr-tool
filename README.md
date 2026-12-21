# 滚动截图与 AI 转录助手

Windows 上的远程桌面滚动截图工具。保存正文图片，读取一张或多张 Linux 统计结果截图，自动填好给 AI 的转录与复核提示词。

[中文使用说明](docs/使用说明.md)

## 快速使用

1. **免安装绿色版（推荐）**：直接从 GitHub Releases 下载 `scroll-ocr-tool-v2.0.0-win64.exe` 双击运行，无需安装 Python，默认输出目录位于程序同级 `output/`。
2. **源码运行**：安装带 Tcl/Tk 的 64 位 Python 3.12，解压仓库，双击 `run.bat`。第一次启动会使用 `setup.bat` 安装依赖。
3. 打开远端 Vim，显示行号，回到首行。框选正文后开始滚动截图。已有长图或逐屏截图也可直接选择。
4. 切到「生成 AI 提示词」，填写原件名。默认简短命令可在 Bash、csh、tcsh 终端输入，无需 Perl 或预设函数。示例为 `echo 0123456789abcdef; wc -lc < schematic.txt; md5sum < schematic.txt`。
5. 截取包含字模、换行数和字节数、校验值的三行。缺少 md5sum 时，可改选 sha256sum 或 cksum。需要逻辑行数、字符数及每 400 行统计时，先选「完整」模式再执行命令。
6. 复制完整提示词，将它和正文截图交给 AI。提示词要求 AI 在交付前重新读取成品，报告实测值和任何未解决的差异。

本机不转录正文，不比对本地 TXT，不需要 RapidOCR 或 ONNX Runtime。统计读取需要保留工具命令生成的等宽字模。图像与提示词由用户自行决定是否分享。

## 截图连续性

开始时不最小化，自动激活目标窗口并避开正文，全程不点击。默认使用滚轮 -3，逐屏等待画面稳定并保留原始分屏。请在 Vim 显示绝对行号、展开折叠并开启换行。优先识别左侧行号并核对重叠正文，首尾行号紧接时也能自动衔接。遇到问题时原位重截、减速并尝试回滚，无法确认接缝时保留现场。任务中的 long_images 供转录，screenshots 供复核，capture.json 帮助定位，review 仅供排查异常。详见[使用说明](docs/使用说明.md)。

## 开发与测试

```powershell
.\setup.bat
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\build.bat   # 可选：使用 PyInstaller 打包单文件 dist\scroll-ocr-tool.exe
```

测试使用合成文件和图片。端到端命令测试使用 Git Bash 的 wc、校验工具、awk 和 Perl。默认输出目录为 `output/`，不会纳入版本控制。
