"""Cross-page overlapping text line deduplication and export."""

from __future__ import annotations

from difflib import SequenceMatcher
from pathlib import Path
import re
from typing import Sequence


def _line_similarity(a: str, b: str) -> float:
    na = a.strip()
    nb = b.strip()
    if not na and not nb:
        return 1.0
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


def _numbers_conflict(a: str, b: str) -> bool:
    # Keep OCR confusions like 1/l eligible, but never collapse different serials.
    left, right = re.findall(r"\d+", a), re.findall(r"\d+", b)
    return len(left) == len(right) and left != right


def find_overlap_count(
    prev_lines: Sequence[str],
    curr_lines: Sequence[str],
    max_overlap: int = 15,
    min_similarity: float = 0.90,
) -> int:
    """Find how many leading lines of curr_lines overlap with the tail of prev_lines."""
    limit = min(len(prev_lines), len(curr_lines), max_overlap)

    # First pass: prefer exact line-by-line suffix/prefix match.
    for k in range(limit, 0, -1):
        tail = prev_lines[-k:]
        head = curr_lines[:k]
        if all(a.strip() == b.strip() for a, b in zip(tail, head)):
            return k

    # Second pass: allow minor OCR character differences on multi-line overlaps (k >= 2)
    # so single sequential lines (e.g. "...185" vs "...186") are never falsely merged.
    for k in range(limit, 1, -1):
        tail = prev_lines[-k:]
        head = curr_lines[:k]
        # Repetitive numbered records can look almost identical across unrelated pages.
        pairs = [(a.strip(), b.strip()) for a, b in zip(tail, head)]
        if not any(a and a == b for a, b in pairs):
            continue
        if any(_numbers_conflict(a, b) for a, b in pairs):
            continue
        sims = [_line_similarity(a, b) for a, b in pairs]
        avg_sim = sum(sims) / k
        min_line_sim = min(sims)
        if avg_sim >= min_similarity and min_line_sim >= 0.80:
            return k

    return 0


def merge_pages(
    pages: Sequence[Sequence[str]],
    max_overlap: int = 15,
    min_similarity: float = 0.90,
) -> list[str]:
    """Merge OCR lines from sequential pages while removing overlapping boundary lines."""
    merged: list[str] = []
    for page_lines in pages:
        if not page_lines:
            continue
        if not merged:
            merged.extend(page_lines)
            continue
        overlap = find_overlap_count(
            merged,
            page_lines,
            max_overlap=max_overlap,
            min_similarity=min_similarity,
        )
        merged.extend(page_lines[overlap:])
    return merged


def save_results(
    output_dir: Path,
    pages_lines: Sequence[Sequence[str]],
    merged_lines: Sequence[str],
) -> tuple[Path, Path]:
    """Write raw_pages.txt and result.txt into output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_path = output_dir / "raw_pages.txt"
    result_path = output_dir / "result.txt"

    raw_chunks: list[str] = []
    for idx, lines in enumerate(pages_lines, start=1):
        raw_chunks.append(f"===== Page {idx:04d} =====")
        raw_chunks.extend(lines)
        raw_chunks.append("")

    raw_path.write_text("\n".join(raw_chunks), encoding="utf-8", newline="\n")
    result_path.write_text("\n".join(merged_lines) + ("\n" if merged_lines else ""), encoding="utf-8", newline="\n")
    return raw_path, result_path
