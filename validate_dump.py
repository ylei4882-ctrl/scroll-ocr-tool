"""Validate syntax and sequence integrity of transcribed Cadence schematic dump files."""

from __future__ import annotations

from pathlib import Path
import re
import argparse


from collections import Counter, defaultdict
import csv

CASE_NAMES = {s.lower(): s for s in ("sdAAencCT", "dumEbody", "lxIgnoredParamsForCAS")}
CASE_PATTERN = re.compile(r"\b(?:" + "|".join(CASE_NAMES) + r")\b", re.I)


def _field_checks(lines: list[str]) -> list[tuple[int, str, str]]:
    """Flag deviations from a strict majority, never guess the missing fields."""
    grouped = defaultdict(list)
    issues = []
    for i, line in enumerate(lines, 1):
        for m in CASE_PATTERN.finditer(line):
            canonical = CASE_NAMES[m[0].lower()]
            if m[0] != canonical:
                issues.append((i, "PARAM_CASE", f"{m[0]} -> {canonical}"))
        fields = next(csv.reader([line]), [])
        if not fields:
            continue
        if fields[0] == "NET":
            group = "NET"
        elif fields[0] == "SUBCIRCUIT" and len(fields) > 5:
            # The sixth field identifies the component family in this dump format.
            group = "SUBCIRCUIT " + fields[5]
        else:
            continue
        grouped[group].append((i, len(fields)))
    for group, entries in grouped.items():
        typical, count = Counter(n for _, n in entries).most_common(1)[0]
        if count * 2 <= len(entries):
            continue
        for i, n in entries:
            if n != typical:
                issues.append((i, "FIELD_COUNT_REVIEW", f"{group}: {n}, typical {typical}"))
    return issues


def validate_file(path: Path) -> list[tuple[int, str, str]]:
    return validate_lines(path.read_text(encoding="utf-8-sig").splitlines())


def validate_lines(lines: list[str]) -> list[tuple[int, str, str]]:
    if not lines:
        return [(1, "EMPTY_FILE", "No records")]
    issues: list[tuple[int, str, str]] = []

    prev_net_group: str | None = None
    prev_net_num: int | None = None

    for i, line in enumerate(lines, start=1):
        if not (line.startswith("SUBCIRCUIT,") or line.startswith("NET,")):
            issues.append((i, "BAD_PREFIX", line[:60]))
        if line.count("(") != line.count(")"):
            issues.append((i, "UNBALANCED_PARENS", f"({line.count('(')} vs ){line.count(')')}"))
        if line.count('"') % 2 != 0:
            issues.append((i, "ODD_QUOTES", line[:60]))

        for m in re.finditer(r"db:([^\s,\)]+)", line):
            val = m.group(1)
            if not re.fullmatch(r"0x[0-9a-f]{8}", val):
                issues.append((i, "BAD_DB_ID", val))

        # Check missing comma after ')'
        for m in re.finditer(r"\)[A-Za-z0-9]", line):
            ctx = line[max(0, m.start() - 12) : m.end() + 12]
            issues.append((i, "MISSING_COMMA_AFTER_PAREN", ctx))

        # Common wrap-join typos
        for pat in ("bBoxLL", "bBoxUR", "5VPMOS", "5VNMOS", "P+Poly", "nilnil"):
            if pat in line:
                issues.append((i, "JOIN_TYPO", pat))

        # Check coordinate tuples like (13.5 0.8125) for non-numeric characters
        for m in re.finditer(r"\((-?\d+\.?\d*\s+[^\(\)\",]+)\)", line):
            inner = m.group(1).strip()
            for tok in inner.split():
                if not re.fullmatch(r"-?\d+(?:\.\d+)?", tok):
                    issues.append((i, "BAD_COORD_TOKEN", f"{tok} in ({inner})"))

        # Check NET sequence numbers
        if line.startswith("NET,"):
            parts = line.split(",")
            net_group = parts[1] if len(parts) > 1 else ""
            m_num = re.search(r",(\d+)$", line)
            if not m_num:
                issues.append((i, "NET_NO_TRAILING_NUM", line[-40:]))
                prev_net_group = None
                prev_net_num = None
            else:
                num = int(m_num.group(1))
                if prev_net_group == net_group and prev_net_num is not None:
                    if num != prev_net_num + 1:
                        issues.append((i, "NET_SEQ_GAP", f"{net_group}: {prev_net_num} -> {num}"))
                elif prev_net_group != net_group and num != 1:
                    issues.append((i, "NET_SEQ_START", f"{net_group}: starts at {num}"))
                prev_net_group = net_group
                prev_net_num = num
        else:
            prev_net_group = None
            prev_net_num = None

    issues.extend(_field_checks(lines))
    return sorted(issues)


if __name__ == "__main__":

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path, help="UTF-8 dump file to validate")
    parser.add_argument("--expected-bytes", type=int, help="Compare exact file size including line endings")
    args = parser.parse_args()
    target = args.target
    try:
        raw_bytes = target.read_bytes()
        lines = raw_bytes.decode("utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        parser.error(str(exc))
    has_crlf = b"\r\n" in raw_bytes
    found = validate_lines(lines)
    if args.expected_bytes is not None and len(raw_bytes) != args.expected_bytes:
        found.append((0, "BYTE_COUNT_MISMATCH", f"expected {args.expected_bytes}, got {len(raw_bytes)}"))

    toks: Counter[str] = Counter()
    for l in lines:
        if l.startswith("SUBCIRCUIT,"):
            for w in l.split(","):
                if w and not w.startswith('"') and not w.startswith("(") and not w[0].isdigit() and w[0] != "-":
                    toks[w] += 1

    print(f"File: {target}")
    print(f"Total lines: {len(lines)}, Bytes: {len(raw_bytes)}, Has CRLF: {has_crlf}")
    print(f"Issues found: {len(found)}")
    for line_no, kind, detail in found[:50]:
        print(f"  Line {line_no} [{kind}]: {detail}")
    rare = [(k, v) for k, v in sorted(toks.items()) if v <= 2]
    print(f"Rare SUBCIRCUIT tokens (count <= 2): {len(rare)}")
    for k, v in rare[:40]:
        print(f"  {k}: {v}")
    raise SystemExit(1 if found else 0)
