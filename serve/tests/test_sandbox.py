"""The sandbox documents and pictures are read in: what its child can't reach, the limits that stop it, the answers the
server refuses, and that the server process itself never loads Pillow or pypdf."""
from __future__ import annotations

import base64
import io
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from serve.util import sandbox

ROOT = Path(__file__).resolve().parents[2]
LINUX = sys.platform == "linux"


def probe(**args) -> dict:
    reply, _ = sandbox._run("probe", b"", args)
    return reply


@unittest.skipUnless(LINUX, "the sandbox is Linux only")
class Jail(unittest.TestCase):
    def test_the_server_check_passes(self):
        self.assertEqual(sandbox._check(), "")

    def test_the_child_reaches_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            secret = Path(d) / "api-key"
            secret.write_text("k3y")
            beside = [str(p) for p in (ROOT / "docs", ROOT / "bin", ROOT / "data") if p.exists()]   # not serve/
            reply = probe(paths=[str(secret), d, "/etc/hostname", *beside], write_dir=d)
            self.assertIs(reply["ok"], True, reply)
            self.assertEqual({k: v for k, v in reply["value"].items() if v is not False}, {})
            self.assertEqual(os.listdir(d), ["api-key"])               # nothing written

    def test_the_server_descriptors_stay_behind(self):
        r, w = os.pipe()
        os.set_inheritable(r, True)                                     # as a socket passed by systemd is
        try:
            reply = probe()
        finally:
            os.close(r)
            os.close(w)
        self.assertIs(reply["value"]["descriptors"], False, reply)

    def test_memory_is_capped(self):
        with mock.patch.dict(sandbox.LIMITS["probe"], mem=512 << 20):
            reply = probe(alloc_mib=1024)
        self.assertEqual(reply.get("why"), "memory", reply)

    def test_wall_time_is_capped(self):
        with mock.patch.dict(sandbox.LIMITS["probe"], wall=1, cpu=30):
            with self.assertRaises(sandbox.Stopped) as e:
                probe(spin_s=20)
        self.assertEqual(e.exception.why, "time")

    def test_cpu_time_is_capped(self):
        with mock.patch.dict(sandbox.LIMITS["probe"], wall=30, cpu=1):
            with self.assertRaises(sandbox.Stopped) as e:
                probe(spin_s=20)
        self.assertEqual(e.exception.why, "time")

    def test_a_long_answer_is_cut_off(self):
        with mock.patch.dict(sandbox.LIMITS["probe"], out=16):
            with self.assertRaises(sandbox.Stopped) as e:
                probe()
        self.assertEqual(e.exception.why, "size")

    def test_a_refused_document_says_why(self):
        with self.assertRaisesRegex(ValueError, "could not be read as a PDF"):
            sandbox.read_pdf(b"%PDF-1.4\n garbage", "x.pdf", None)

    def test_an_office_file_reads_and_other_zips_do_not(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/'
                       'wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body>'
                       '</w:document>')
        self.assertEqual(sandbox.read_office(out.getvalue(), "a.docx"), ("Hello", ""))
        other = io.BytesIO()
        with zipfile.ZipFile(other, "w") as z:
            z.writestr("x.txt", "x")
        self.assertIsNone(sandbox.read_office(other.getvalue(), "a.zip"))
        self.assertIsNone(sandbox.read_office(b"not a zip", "a.docx"))


class Answers(unittest.TestCase):
    """What a child that was taken over could send back is checked, not trusted."""

    def answer(self, value, tail=b""):
        return mock.patch.object(sandbox, "_run", return_value=({"ok": True, "value": value, "tail": len(tail)}, tail))

    def setUp(self):
        status = mock.patch.object(sandbox, "status", return_value="")
        status.start()
        self.addCleanup(status.stop)

    def test_pdf_items_are_rebuilt_from_known_fields(self):
        url = "data:image/png;base64,AAAA"
        value = {"pages": 2, "read": None, "items": [{"type": "text", "text": "a", "x": 1},
                                                    {"type": "image_url", "image_url": url}]}
        with self.answer(value):
            self.assertEqual(sandbox.read_pdf(b"%PDF-", "a.pdf", None),
                             (2, None, ({"type": "text", "text": "a"}, {"type": "image_url", "image_url": url})))

    def test_malformed_pdf_answers_are_refused(self):
        for value in ({"pages": -1, "read": None, "items": []}, {"pages": True, "read": None, "items": []},
                      {"pages": 1, "read": '1"><x', "items": []}, {"pages": 0, "read": None, "items": [{}] * 3},
                      {"pages": 1, "read": None, "items": [{"type": "image_url", "image_url": "file:///etc/x"}]},
                      {"pages": 1, "read": None, "items": [{"type": "image_url", "image_url": "data:text/html,<x>"}]},
                      {"pages": 1, "read": None, "items": [{"type": "text", "text": 5}]}, [], None):
            with self.subTest(value=value), self.answer(value):
                with self.assertRaisesRegex(ValueError, "malformed"):
                    sandbox.read_pdf(b"%PDF-", "a.pdf", None)

    def test_office_counts_are_only_counts(self):
        sandbox._offices.clear()
        for count in ('slides="2" injected="x"', "pages=1", 3):
            with self.subTest(count=count), self.answer({"kind": "pptx", "count": count}, b"text"):
                with self.assertRaisesRegex(ValueError, "malformed"):
                    sandbox.read_office(b"PK\x03\x04" + str(count).encode(), "a.pptx")
        with self.answer({"kind": "pptx", "count": 'slides="2"'}, b"\xff"):
            with self.assertRaisesRegex(ValueError, "malformed"):
                sandbox.read_office(b"PK\x03\x04 bad utf-8", "a.pptx")

    def test_an_image_answer_must_be_a_png_or_nothing(self):
        sandbox._images.clear()
        for value, tail in (({"same": False}, b"GIF89a"), ({"same": True}, b"\x89PNG\r\n\x1a\n"), ({"same": 1}, b"")):
            with self.subTest(value=value), self.answer(value, tail):
                with self.assertRaisesRegex(ValueError, "malformed"):
                    sandbox.normalize_image(os.urandom(16))

    def test_a_child_that_fails_says_little(self):
        reply = {"ok": False, "why": "value", "error": "document 'a.pdf' \x1b[31mcould not\x07 be read"}
        with mock.patch.object(sandbox, "_run", return_value=(reply, b"")):
            with self.assertRaises(ValueError) as e:
                sandbox.read_pdf(b"%PDF-", "a.pdf", None)
        self.assertNotIn("\x1b", str(e.exception))
        self.assertNotIn("\x07", str(e.exception))

    def test_no_sandbox_no_reading(self):
        with mock.patch.object(sandbox, "status", return_value="Landlock is unavailable"), \
                mock.patch.object(sandbox, "_run", side_effect=AssertionError("ran outside the sandbox")):
            for call in (lambda: sandbox.read_pdf(b"%PDF-", "a.pdf", None),
                         lambda: sandbox.read_office(b"PK\x03\x04", "a.docx"),
                         lambda: sandbox.normalize_image(b"\xff\xd8\xff")):
                with self.assertRaisesRegex(ValueError, "only in a sandbox, and Landlock is unavailable"):
                    call()


@unittest.skipUnless(LINUX, "the sandbox is Linux only")
class NotInTheServer(unittest.TestCase):
    def test_pillow_and_pypdf_load_only_in_the_child(self):
        from PIL import Image
        from serve.tests.test_documents import make_pdf
        webp = io.BytesIO()
        try:
            Image.new("RGB", (8, 8), (200, 30, 30)).save(webp, format="WEBP")
        except (KeyError, OSError):
            self.skipTest("this Pillow has no WebP")
        jpeg = io.BytesIO()
        exif = Image.Exif()
        exif[0x0112] = 6
        Image.new("RGB", (8, 4)).save(jpeg, format="JPEG", exif=exif)
        code = textwrap.dedent("""
            import base64, sys
            sys.path.insert(0, sys.argv[1])
            from serve.api import documents
            from serve.engine.vision import Vision
            pdf, webp, jpeg = (base64.b64decode(a) for a in sys.argv[2:5])
            text = documents.expand_documents([{"type": "document", "source": {"type": "base64",
                                                "media_type": "application/pdf", "data": sys.argv[2]}}])[0]["text"]
            assert "Hello there" in text, text
            assert Vision.normalize(webp)[:4] == b"\\x89PNG"
            assert Vision.normalize(jpeg)[:4] == b"\\x89PNG"
            print(sorted(m for m in sys.modules if m.split(".")[0] in ("PIL", "pypdf")))
        """)
        args = [base64.b64encode(x).decode() for x in (make_pdf(["Hello there"]), webp.getvalue(), jpeg.getvalue())]
        run = subprocess.run([sys.executable, "-I", "-c", code, str(ROOT), *args], capture_output=True, text=True,
                             timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip().splitlines()[-1], "[]", run.stdout)


if __name__ == "__main__":
    unittest.main()
