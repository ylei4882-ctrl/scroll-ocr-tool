"""Read-only line-length comparison for local UTF-8 files and remote terminal statistics."""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
import zlib
from difflib import SequenceMatcher
from pathlib import Path
import re
from verify_flow import quote


def command(filename: str, first: int = 1, last: int | None = None) -> str:
    """Count non-continuation bytes under C locale for valid UTF-8 input."""
    if first < 1 or (last is not None and last < first):
        raise ValueError("请检查起止行号")
    scope = f"NR>={first}&&NR<={last}" if last is not None else f"NR>={first}"
    return (
        r"""env LC_ALL=C awk 'NR==1{sub(/^\357\273\277/,"")}""" + scope + r"""{sub(/\r$/,"");b=length;"""
        r"""c=gsub(/[^\200-\277]/,"&");printf "%04d    %04d    %04d    %d\n",NR,c,b,100+(NR+c+3*b)%97}"""
        r"""END{printf "0000    %04d    %04d    100\n",NR,NR}' < """
        + quote(filename) + " | less -S"
    )


def checksum_command(filename: str, first: int = 1, last: int | None = None) -> str:
    """Only numeric metadata crosses the terminal boundary. Perl reads raw UTF-8."""
    if first < 1 or (last is not None and last < first):
        raise ValueError("请检查起止行号")
    skip = (f"next if $.<{first};" if first > 1 else "") + (f"next if $.>{last};" if last else "")
    return (
        r"""perl -MCompress::Zlib=crc32 -ne 'BEGIN{binmode STDIN}$t=$.;""" + skip +
        r"""s/^\xEF\xBB\xBF// if $.==1;s/\r?\n$//;$b=length;$c=$b-tr/\x80-\xbf//;$h=crc32($_);"""
        r"""printf "%04d    %04d    %04d    %010u    %d\n",$.,$c,$b,$h,100+($.+$c+3*$b+$h)%97;"""
        r"""END{printf "0000    %04d    %04d    0000000000    100\n",$t,$t}' < """
        + quote(filename) + " | less -S"
    )


@dataclass(frozen=True)
class Counts:
    chars: int
    size: int


@dataclass(frozen=True)
class Reference:
    rows: dict[int, Counts]
    total: int | None
    warnings: tuple[str, ...] = ()
    text: list[str] | None = None
    checks: dict[int, int] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return self.total is not None and not self.warnings and len(self.rows) == self.total


def from_file(path: Path) -> Reference:
    with path.open(encoding="utf-8-sig", newline=None) as stream:
        lines = [s.removesuffix("\n") for s in stream]
    return Reference({n: Counts(len(s), len(s.encode("utf8"))) for n, s in enumerate(lines, 1)},
                     len(lines), text=lines)


def parse_stats(data: str, first: int = 1, last: int | None = None) -> Reference:
    rows: dict[int, Counts] = {}
    checks: dict[int, int] = {}
    totals: set[int] = set()
    bad: set[int] = set()
    warnings = []
    for pos, raw in enumerate(data.splitlines(), 1):
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        # Allow spaces and tabs reconstructed by OCR and pasted TSV.
        if not re.fullmatch(r"[0-9]{1,10}(?:[ \t]+[0-9]{1,10}){3,4}", line):
            warnings.append(f"统计第 {pos} 行格式有误，需四列或五列数字")
            continue
        n, c, b, *optional, check = map(int, line.split())
        crc = optional[0] if optional else None
        if n == 0:
            if c == b and check == 100 and crc in (None, 0):
                totals.add(c)
            else:
                warnings.append(f"统计第 {pos} 行结束标记有误")
            continue
        if (not c <= b <= 4*c or (crc or 0) > 0xffffffff
                or 100 + (n + c + 3*b + (crc or 0)) % 97 != check):
            warnings.append(f"统计第 {pos} 行校验失败（读到行号 {n}）")
            continue
        item = Counts(c, b)
        if n in rows and rows[n] != item:
            bad.add(n)
        if crc is not None:
            if n in checks and checks[n] != crc:
                bad.add(n)
            checks[n] = crc
        rows[n] = item
    for n in sorted(bad):
        rows.pop(n)
        checks.pop(n, None)
        warnings.append(f"行号 {n} 有冲突，已跳过")
    total = next(iter(totals)) if len(totals) == 1 else None
    if total is None:
        warnings.append("缺少末尾 0 行，无法确认总行数" if not totals else "总行数冲突")
    if total is not None and any(n > total for n in rows):
        warnings.append("存在超出总行数的记录，请复核末尾 0 行")
        total = None
    prev = first - 1
    bound = total if last is None else min(total, last) if total is not None else last
    for n in sorted(i for i in rows if first <= i and (bound is None or i <= bound)) + ([bound + 1] if bound is not None else []):
        if n > prev + 1:
            warnings.append(f"缺少远端行号 {prev+1}" + (f" 至 {n-1}" if n > prev+2 else ""))
        prev = n
    return Reference(rows, total, tuple(warnings), checks=checks)


@dataclass(frozen=True)
class Difference:
    kind: str
    remote: int | None
    local: int | None
    expected: Counts | None
    actual: Counts | None
    column: int | None = None

    def values(self) -> tuple:
        a, b = self.expected, self.actual
        return (self.kind, self.remote or "", self.local or "", a.chars if a else "",
                b.chars if b else "", b.chars-a.chars if a and b else "",
                a.size if a else "", b.size if b else "",
                b.size-a.size if a and b else "", self.column or "")


HEADERS = ("差异类型", "参照行", "本地行", "参照字符", "本地字符", "字符差",
           "参照字节", "本地字节", "字节差", "首差列")


def _pairs(ref: Reference, local: Reference):
    if not ref.complete or ref.total == local.total:
        for i in sorted(ref.rows):
            yield i, i if i in local.rows else None
        return
    # Only attempt alignment when the entire remote index is known.
    if ref.text is not None:
        a, b = ref.text, local.text
    elif ref.checks and len(ref.checks) == len(ref.rows) and local.text is not None:
        a = [ref.checks[n] for n in sorted(ref.rows)]
        b = [zlib.crc32(s.encode("utf-8")) for s in local.text]
    else:
        a = [ref.rows[n] for n in sorted(ref.rows)]
        b = list(local.rows.values())
    matcher = SequenceMatcher(None, a, b, autojunk=max(len(a), len(b)) > 6000)
    for tag, i, j, k, m in matcher.get_opcodes():
        if tag == "equal":
            continue
        for d in range(max(j-i, m-k)):
            yield (i+d+1 if i+d < j else None), (k+d+1 if k+d < m else None)


def compare(ref: Reference, local: Reference) -> list[Difference]:
    results = []
    for i, j in _pairs(ref, local):
        a, b = ref.rows.get(i), local.rows.get(j)
        column = None
        if not a:
            kind = "疑似多行"
        elif not b:
            kind = "疑似漏行" if ref.complete else "本地无此行号"
        else:
            if ref.text is not None and local.text is not None:
                x, y = ref.text[i-1], local.text[j-1]
                if x == y:
                    continue
                column = next((pos for pos, (s, t) in enumerate(zip(x, y), 1) if s != t),
                              min(len(x), len(y)) + 1)
            if a != b:
                kind = "长度不同"
            elif column:
                kind = "等长异文"
            elif (i in ref.checks and local.text is not None
                  and ref.checks[i] != zlib.crc32(local.text[j-1].encode("utf-8"))):
                kind = "等长码不同"
            else:
                continue
        results.append(Difference(kind, i, j, a, b, column))
    return results


def export_csv(path: Path, rows: list[Difference]) -> None:
    # Never truncate an existing report or input file.
    with path.open("x", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        cols = len(HEADERS) if any(row.column for row in rows) else len(HEADERS)-1
        writer.writerow(HEADERS[:cols])
        writer.writerows(row.values()[:cols] for row in rows)


def candidates(root: Path) -> list[Path]:
    files = [p for pattern in ("*.txt", "*/*.txt") for p in root.glob(pattern)
             if p.is_file() and p.name.lower() != "raw_pages.txt"]
    return sorted(files, key=lambda p: p.stat().st_mtime_ns, reverse=True)
