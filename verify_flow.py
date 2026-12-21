"""Linux command generation and read-only checks for the verification wizard."""
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import shlex


def quote(name: str) -> str:
    if not name or any(c in name for c in "\r\n\0!"):
        raise ValueError("请填写单行 Linux 路径，避免 tcsh 的感叹号历史展开。")
    return shlex.quote("./" + name if name.startswith("-") else name)


def basic_command(name: str) -> str:
    f = quote(name)
    return f"file {f}; wc -lc {f}; md5sum {f}"


def block_command(name: str, width: int = 400, first: int = 1, last: int | None = None) -> str:
    if width < 1 or first < 1 or (last is not None and last < first):
        raise ValueError("请检查起止行号")
    scope = f"NR>={first}&&NR<={last}" if last is not None else f"NR>={first}"
    # GNU awk RT is the actual separator (empty on an unterminated final line).
    return ("env LC_ALL=C gawk -v BINMODE=3 '" + scope +
            "{if(k==0)s=NR;b+=length($0 RT);e=NR;if(++k==" + str(width) +
            r"""){print s"-"e":",b;b=k=0}}END{if(k)print s"-"e":",b}' < """ + quote(name))


def sed_command(name: str, first: int, last: int) -> str:
    return f"sed -n '{first},{last}p' {quote(name)} | wc -c"


@dataclass(frozen=True)
class FileInfo:
    newlines: int
    size: int
    md5: str
    lengths: list[int]
    eol: str

    def block(self, start, end):
        return sum(self.lengths[start-1:end])


def inspect_file(path: Path) -> FileInfo:
    raw = path.read_bytes()
    lines = raw.split(b"\n")
    lengths = [len(line)+1 for line in lines[:-1]]
    if lines[-1]:
        lengths.append(len(lines[-1]))
    lf = len(lines)-1
    crlf = raw.count(b"\r\n")
    eol = "混合换行" if 0 < crlf < lf else ("CRLF" if crlf else "LF")
    if lines[-1]:
        eol += "，末行无换行"
    if raw.startswith(b"\xef\xbb\xbf"):
        eol += "，含 BOM"
    return FileInfo(lf, len(raw), hashlib.md5(raw, usedforsecurity=False).hexdigest(), lengths, eol)


def parse_basic(data: str):
    wc, digests = set(), set()
    for line in data.splitlines():
        if m := re.match(r"^\s*(\d{1,14})\s+(\d{1,18})(?:\s|$)", line):
            wc.add(tuple(map(int, m.groups())))
        if m := re.match(r"^\s*([a-fA-F0-9]{32})(?:\s|$)", line):
            digests.add(m[1].lower())
    if len(wc) > 1 or len(digests) > 1:
        raise ValueError("检测到多组不同的 wc 或 MD5，请只保留同一个文件的数据。")
    return (*next(iter(wc), (None, None)), next(iter(digests), None))


def parse_blocks(data: str, first: int, last: int):
    blocks = {}
    for index, line in enumerate(data.splitlines(), 1):
        if not line.strip():
            continue
        m = re.fullmatch(r"\s*(\d{1,10})\s*[-–—~]\s*(\d{1,10})\s*[:：]\s*(\d{1,16})\s*", line)
        if m:
            start, end, size = map(int, m.groups())
        elif re.fullmatch(r"\s*\d{1,16}\s*", line) and len(data.strip().splitlines()) == 1:
            start, end, size = first, last, int(line)
        else:
            raise ValueError(f"第 {index} 条无法识别。格式示例 1-400: 12345，或只填一个 sed 数值。")
        if not 1 <= start <= end or blocks.get((start, end), size) != size:
            raise ValueError(f"第 {index} 条区间无效或数值冲突。")
        blocks[start, end] = size
    return sorted((a, b, v) for (a, b), v in blocks.items())


def template(folder, filename, basic, block_data):
    n, size, digest = basic
    def show(value):
        return "待提供" if value is None else value
    return f"""请将滚动截图转录为 Linux 纯文本，并逐项核对。保留原始截图与已有文件，修正稿另存。
截图目录  {folder or '待选择'}
目标文件  {filename}
Linux 原文件校验信息
wc -l 换行数  {show(n)}
总字节数  {show(size)}
MD5  {show(digest)}
分段字节数（包含原始换行）
{block_data.strip() or '待提供，可附终端截图'}

1. 可并行分段转录，按截图顺序合并。检查 vim 行号从 1 到末行连续，区分留空的续行与真正的空行。移除行号，恢复视觉折行，保留原有缩进、空格和大小写。以原文件为准，默认 UTF-8 无 BOM、LF，核对末行有无换行。
2. 对 Cadence dump 运行 validate_dump.py。复核括号、引号、同类记录字段数、NET 序号以及 sdAAencCT、dumEbody、lxIgnoredParamsForCAS 等参数的大小写。
3. 依次对照 400 行、50 行及逐行统计。根据截图核实并修正差异，重新计算 wc -lc 和 MD5。只有校验值齐全且均一致，才能报告校验通过。若仍有差异，请列出具体行号、证据与待补截图，禁止猜填字符或靠补空格凑字节数。"""
