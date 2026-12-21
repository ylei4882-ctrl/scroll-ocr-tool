"""Offline verification workflow. No user files or live screens required."""
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import line_compare as lc
import verify_flow as flow
from validate_dump import validate_lines


class VerifyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p = Path(tmp.name) / "a file.txt"
        self.p.write_bytes(b"\xef\xbb\xbf" + " abc \r\n\n中文\t😀\nlast ".encode())

    def test_utf8(self):
        info = flow.inspect_file(self.p)
        self.assertEqual((info.newlines, len(info.lengths)), (3, 4))
        self.assertEqual(info.size, info.block(1, 4))
        self.assertEqual(info.block(4, 6), 5)
        self.assertEqual(info.md5, hashlib.md5(self.p.read_bytes(), usedforsecurity=False).hexdigest())
        ref = lc.from_file(self.p)
        self.assertEqual(ref.rows[1], lc.Counts(5, 5))
        self.assertEqual(ref.rows[2], lc.Counts(0, 0))
        self.assertEqual(ref.rows[3], lc.Counts(4, 11))

    def test_basic(self):
        digest = "a17c" * 8
        self.assertEqual(flow.parse_basic(f"file.txt: text\n  100  2345 file.txt\n{digest}  file.txt"),
                         (100, 2345, digest))
        with self.assertRaises(ValueError):
            flow.parse_basic("1 2\n2 3")
        self.assertEqual(flow.parse_basic("bad input"), (None, None, None))

    def test_blocks(self):
        self.assertEqual(flow.parse_blocks("1-400: 555\n401-403：66", 1, 400),
                         [(1, 400, 555), (401, 403, 66)])
        self.assertEqual(flow.parse_blocks("42", 201, 250), [(201, 250, 42)])
        with self.assertRaises(ValueError):
            flow.parse_blocks("1-20: 15\n1-20: 16", 1, 20)

    def test_row_checks(self):
        good = "0001    0005    0005    121\n0002    0000    0000    102\n"
        ref = lc.parse_stats(good + good + "0000 0002 0002 100")
        self.assertTrue(ref.complete)
        bad = lc.parse_stats(good + "0003 1 1 999\n0000 0003 0003 100")
        self.assertNotIn(3, bad.rows)
        self.assertEqual(len(bad.warnings), 2)
        self.assertFalse(lc.parse_stats(good).complete)
        conflict = lc.parse_stats(good + "1 1 1 105\n0 2 2 100")
        self.assertNotIn(1, conflict.rows)
        self.assertTrue(conflict.warnings)

    def test_partial_range(self):
        ref = lc.parse_stats("3 4 11 140\n0 4 4 100", 3, 3)
        self.assertFalse(ref.complete)
        self.assertFalse(ref.warnings)
        self.assertFalse(lc.compare(ref, lc.from_file(self.p)))

    def test_missing_extra_and_change(self):
        a = lc.from_file(self.p)
        self.p.write_text(" abc \n中文\t😀\nlast ", encoding="utf8")
        b = lc.from_file(self.p)
        self.assertEqual([d.kind for d in lc.compare(a, b)], ["疑似漏行"])
        self.assertEqual([d.kind for d in lc.compare(b, a)], ["疑似多行"])
        self.p.write_text(" abb \n\n中文\t😀\nlast", encoding="utf8")
        diff = lc.compare(a, lc.from_file(self.p))
        self.assertEqual([d.kind for d in diff], ["等长异文", "长度不同"])
        self.assertEqual(diff[0].column, 4)
        old = self.p.read_bytes()
        with self.assertRaises(FileExistsError):
            lc.export_csv(self.p, diff)
        self.assertEqual(old, self.p.read_bytes())

    def test_dump_review(self):
        issues = validate_lines(["NET,n,sdAAencCT,1", "NET,n,sdAaencCT,2", "NET,n,3"])
        self.assertIn((2, "PARAM_CASE"), [(n, key) for n, key, _ in issues])
        self.assertIn((3, "FIELD_COUNT_REVIEW"), [(n, key) for n, key, _ in issues])

    def test_command_quoting_and_prompt(self):
        self.assertIn("'a b;cd'", flow.basic_command("a b;cd"))
        with self.assertRaises(ValueError):
            flow.basic_command("bad\nname")
        text = flow.template("screenshots", "source.txt", (0, 0, None), "1-400: 5")
        for word in ("screenshots", "source.txt", "待提供", "1-400: 5", "validate_dump.py"):
            self.assertIn(word, text)

    def test_crc_remote_only(self):
        # Row 1 is "abc" in the remote stats and "abd" locally.
        import zlib
        value = zlib.crc32(b"abc")
        crc_row = f"0001 0003 0003 {value} {100 + (1+3+9+value)%97}"
        ref = lc.parse_stats(crc_row + "\n0000 0001 0001 0000000000 100")
        self.assertTrue(ref.complete)
        self.assertIsNone(ref.text)
        self.p.write_bytes(b"abd\n")
        local = lc.from_file(self.p)
        self.assertEqual(lc.compare(ref, local)[0].kind, "等长码不同")
        self.assertEqual(lc.compare(lc.parse_stats("1 3 3 113\n0 1 1 100"), local), [])
        self.assertTrue(lc.parse_stats(crc_row.replace(str(value), str(value+1))).warnings)
        self.assertTrue(lc.parse_stats(crc_row + "\n1 3 3 0 113\n0 1 1 100").warnings)

    def test_perl_terminal(self):
        git = shutil.which("git")
        shell = Path(git).parent.parent / "bin" / "bash.exe" if git else None
        if not shell or not shell.is_file():
            self.skipTest("Git Bash not installed")
        def run(command):
            return subprocess.check_output([shell, "--noprofile", "--norc", "-c", command], text=True)
        try:
            run("perl -MCompress::Zlib=crc32 -e 1")
        except subprocess.CalledProcessError:
            self.skipTest("Perl Compress::Zlib not installed")
        local = lc.from_file(self.p)
        for a, b in [(1, None), (2, 3)]:
            cmd = lc.checksum_command(self.p.as_posix(), a, b).split(" | less")[0]
            ref = lc.parse_stats(run(cmd), a, b)
            self.assertEqual(ref.total, 4)
            self.assertEqual(len(ref.checks), 2 if b else 4)
            self.assertFalse(ref.warnings)
            self.assertFalse(lc.compare(ref, local))

    def test_awk_commands(self):
        git = shutil.which("git")
        shell = Path(git).parent.parent / "bin" / "bash.exe" if git else None
        if not shell or not shell.is_file():
            self.skipTest("Git Bash not installed")
        def run(cmd):
            return subprocess.check_output([shell, "--noprofile", "--norc", "-c", cmd], text=True)
        for count in [4, 400, 403]:
            if count > 4:
                self.p.write_bytes(("中文 \n" * (count-1) + "Z").encode())
            name = self.p.as_posix()
            info = flow.inspect_file(self.p)
            self.assertEqual(flow.parse_basic(run(flow.basic_command(name))), (info.newlines, info.size, info.md5))
            blocks = flow.parse_blocks(run(flow.block_command(name)), 1, 400)
            self.assertEqual(blocks[-1][1], count)
            self.assertEqual(sum(b for _, _, b in blocks), info.size)
            if count > 4:
                parts = flow.parse_blocks(run(flow.block_command(name, 50, 201, 399)), 201, 399)
                self.assertEqual(parts[-1][:2], (351, 399))
                self.assertEqual(sum(b for _, _, b in parts), info.block(201, 399))
            stats = run(lc.command(name).split(" | less")[0])
            self.assertTrue(lc.parse_stats(stats).complete)
            self.assertEqual(lc.parse_stats(stats).rows, lc.from_file(self.p).rows)


if __name__ == "__main__":
    unittest.main()
