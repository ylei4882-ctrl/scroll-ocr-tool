"""Command and digit strip tests use only generated files and images."""
from pathlib import Path
import hashlib
import shutil
import subprocess
import sys
import tempfile
import unittest

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from handoff import DETAIL, LEGACY, QUICK, CHECKS, linux_command, parse_rows, parse_simple
from stat_reader import read_report, read_simple


def rows():
    # Two lines, abc and xyz, both LF-terminated.
    digest = hashlib.md5(b"abc\nxyz\n", usedforsecurity=False).hexdigest()
    a, b, c, d = (int(digest[i:i+8], 16) for i in range(0, 32, 8))
    values = [(10, 6, 8), (0, 2, 2), (1, 6, 8), (2, 0, 0), (3, a, b), (4, c, d)]
    return [(k, x, y, (k+3*x+7*y) % 99991) for k, x, y in values]


def screenshot(records, light=False, size=20):
    font = ImageFont.truetype("consola.ttf", size)
    width = round(font.getlength("0"*47)) + 28
    img = Image.new("RGB", (width, len(records)*(size+8)+18), "white" if light else "#202534")
    draw = ImageDraw.Draw(img)
    for index, (k, x, y, check) in enumerate(records):
        line = f"0123456789  {k:04}  {x:010}  {y:010}  {check:05}"
        draw.text((12, 7+index*(size+8)), line, font=font, fill="black" if light else "#dadce3")
    return img


def shot(text, size=20, face="consola.ttf", light=False):
    font = ImageFont.truetype(face, size)
    lines = text.splitlines()
    dims = (int(max(font.getlength(s) for s in lines))+30, (size+7)*len(lines)+15)
    img = Image.new("RGB", dims, "white" if light else "black")
    draw = ImageDraw.Draw(img)
    for i, line in enumerate(lines):
        draw.text((12, 5+i*(size+7)), line, font=font, fill="black" if light else "white")
    return img


class ReportTests(unittest.TestCase):
    def test_dark_and_light(self):
        for light, size in [(True, 16), (False, 22)]:
            self.assertEqual(read_report([screenshot(rows(), light, size)]), parse_rows(rows()))

    def test_overlapping_screens(self):
        data = rows()
        self.assertEqual(read_report([screenshot(data[:4]), screenshot(data[2:])]), parse_rows(data))

    def test_invalid_and_incomplete(self):
        bad = rows()
        bad[0] = (10, 0, 1, 3)
        for dataset in (bad, rows()[1:], rows()[:-1], rows() + [(10, 5, 8, 81)]):
            with self.assertRaises(ValueError):
                parse_rows(dataset)
        with self.assertRaises(ValueError):
            read_report([Image.new("L", (40, 100), 255)])

    def test_path(self):
        self.assertTrue(linux_command("two words.txt").endswith("< 'two words.txt'"))
        self.assertNotIn("\n", linux_command("example.txt"))
        for name in ("", "a\nb", "abc!"):
            with self.assertRaises(ValueError):
                linux_command(name)

    def test_brief_and_detailed_commands(self):
        git = shutil.which("git")
        bash = Path(git).parent.parent / "bin" / "bash.exe" if git else None
        if not bash or not bash.is_file():
            self.skipTest("Git Bash is not available")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"it's a $file.txt"
            for data in (b"", b"a", b"ab\r", b"\n", b"x\n"*400, b"x\n"*400+b"z",
                         b"\xef\xbb\xbf"+("中文a \t\r\n"*1602+"last").encode()):
                path.write_bytes(data)
                for check in CHECKS:
                    cmd = linux_command(path.as_posix(), DETAIL, check)
                    output = subprocess.check_output([bash, "--noprofile", "--norc", "-c", cmd], text=True)
                    digest = output.splitlines()[2].split()[0]
                    with self.subTest(check=check, size=len(data)):
                        # The summary is also the complete output of the quick command.
                        base = "\n".join(output.splitlines()[:3])
                        for font_size in (16, 20):
                            basic = parse_simple(dict(read_simple(shot(base, font_size), check)), check)
                            self.assertEqual(basic.digest, digest)
                            self.assertEqual(basic.size, len(data))
                            self.assertEqual(basic.lf, data.count(b"\n"))
                        result = parse_simple(dict(read_simple(shot(output, 22, light=True), check, True)),
                                              check, True)
                        self.assertEqual(result.digest, digest)
                        self.assertEqual(result.lines, data.count(b"\n")+int(bool(data) and not data.endswith(b"\n")))
                        self.assertEqual(result.crlf, data.count(b"\r\n"))
                        self.assertEqual(result.chars, len(data.decode("utf-8-sig").replace("\r\n", "").replace("\n", "")))
                        self.assertEqual(result.size, len(data))
                        if len(data) > 5000:
                            self.assertEqual(result.blocks[0], (2000, 4403))
                            self.assertEqual(result.blocks[-1], (14, 26))

    def test_quick_shell_to_screenshot(self):
        git = shutil.which("git")
        bash = Path(git).parent.parent / "bin" / "bash.exe" if git else None
        if not bash or not bash.is_file():
            self.skipTest("Git Bash is not available")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "my file.txt"
            path.write_bytes(b"abc")
            cmd = linux_command(path.as_posix())
            text = subprocess.check_output([bash, "--noprofile", "--norc", "-c", cmd], text=True)
            report = parse_simple(dict(read_simple(shot(text), "md5sum")), "md5sum")
            self.assertEqual((report.lf, report.size), (0, 3))
            self.assertEqual(report.digest, "900150983cd24fb0d6963f7d28e17f72")

    def test_short_command_no_functions(self):
        cmd = linux_command("schematic.txt")
        self.assertEqual(cmd, "echo 0123456789abcdef; wc -lc < schematic.txt; md5sum < schematic.txt")
        for mode in (QUICK, DETAIL):
            for check in CHECKS:
                cmd = linux_command("ab cd.txt", mode, check)
                self.assertNotIn("function", cmd)
                self.assertNotIn("perl", cmd)
                self.assertIn(f"{check} < 'ab cd.txt'", cmd)
        with self.assertRaises(ValueError):
            linux_command("example", QUICK, "fake; echo wrong")

    def test_simple_invalid_or_incomplete(self):
        for s in ("0123456789abcdef\n12 1234", "0123456789abcdef\n12 1234\nabcdef",
                  "0123456789abcdef\n12 1234\n100 1235"):
            with self.assertRaises(ValueError):
                read_simple(shot(s), "cksum" if "100" in s else "md5sum")
        with self.assertRaises(ValueError):
            parse_simple({0:(401, 802, "0"*32),401:(401,802,0,0,0)}, "md5sum", True)
        with self.assertRaises(ValueError):
            parse_simple({0:(2, 1234, "0"*32),2:(2,4,0,0,0)}, "md5sum", True)

    def test_terminal_output_to_image_to_report(self):
        git = shutil.which("git")
        bash = Path(git).parent.parent / "bin" / "bash.exe" if git else None
        if not bash or not bash.is_file():
            self.skipTest("Git Bash is not available")
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "sample file.txt"
            for data in (b"", b"\n", b"A\n"*400, b"B\n"*401, b"abc\r\ndef\n",
                         b"\xef\xbb\xbf" + ("中文a \t\r\n"*1602+"last").encode()):
                source.write_bytes(data)
                cmd = linux_command(source.as_posix(), LEGACY)
                text = subprocess.check_output([bash, "--noprofile", "--norc", "-c", cmd], text=True)
                result = read_report([screenshot([tuple(map(int, s.split()[1:])) for s in text.splitlines()])])
                self.assertEqual(result.size, len(data))
                self.assertEqual(result.md5, hashlib.md5(data, usedforsecurity=False).hexdigest())
                self.assertEqual(result.lf, data.count(b"\n"))
                self.assertEqual(result.crlf, data.count(b"\r\n"))
                self.assertEqual(result.bom, data.startswith(b"\xef\xbb\xbf"))
                self.assertEqual(result.lines, len(data.splitlines()))
                self.assertEqual(result.chars, sum(map(len, data.decode("utf-8-sig").splitlines())))
                self.assertEqual(len(result.blocks), (result.lines+399)//400)
            self.assertEqual(result.blocks[0], (2000, 4403))
            self.assertEqual(result.blocks[-1], (14, 26))


if __name__ == "__main__":
    unittest.main()
