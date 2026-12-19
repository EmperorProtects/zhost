"""Проверка каркаса проекта (T001): пакеты, .gitignore, example/."""
import importlib
import re
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SHOULD_IGNORE = [
    "var/wallet", "var/seed.txt", "w.sqlite3", "w.sqlite-wal", "id.age",
    "tls.pem", ".env.local", "service.log",
    "__pycache__/x.pyc", "zhost/__pycache__/m.cpython-311.pyc", "a.pyc",
    "coordinator.db", "data/x.sqlite", "x.db-wal", "x.db-shm", "x.db-journal",
    "agent.token", "secrets/wallet.key", "sapling.vk", ".env",
]
SHOULD_NOT_IGNORE = [
    "specs/001-private-zec-hosting/tasks.md", ".specify/config.json",
    ".claude/settings.json", ".devteam/state.json", "example/Dockerfile",
    "example/index.html", "zhost/__init__.py", "tests/__init__.py",
]


def check_ignore(path):
    r = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", "--", path],
        capture_output=True, text=True)
    if r.returncode not in (0, 1):
        raise RuntimeError("git check-ignore: %s" % r.stderr)
    return r.returncode == 0


class PackagesTest(unittest.TestCase):
    def test_init_files_exist(self):
        self.assertTrue((ROOT / "zhost" / "__init__.py").is_file())
        self.assertTrue((ROOT / "tests" / "__init__.py").is_file())

    def test_zhost_importable(self):
        self.assertEqual(importlib.import_module("zhost").__name__, "zhost")


class GitignoreTest(unittest.TestCase):
    def test_ignored(self):
        for p in SHOULD_IGNORE:
            with self.subTest(path=p):
                self.assertTrue(check_ignore(p), "должен игнорироваться: " + p)

    def test_not_ignored(self):
        for p in SHOULD_NOT_IGNORE:
            with self.subTest(path=p):
                self.assertFalse(check_ignore(p), "не должен игнорироваться: " + p)


class DockerfileTest(unittest.TestCase):
    def setUp(self):
        text = (ROOT / "example" / "Dockerfile").read_text(encoding="utf-8")
        self.lines = [l.strip() for l in text.splitlines()
                      if l.strip() and not l.strip().startswith("#")]

    def test_base_image_pinned(self):
        froms = [l.split()[1] for l in self.lines if l.upper().startswith("FROM ")]
        self.assertTrue(froms)
        for image in froms:
            with self.subTest(image=image):
                self.assertIn(":", image)
                tag = image.rsplit(":", 1)[1]
                self.assertNotEqual(tag.lower(), "latest")
                self.assertTrue(tag)

    def test_user_not_root(self):
        users = [l.split(None, 1)[1].strip() for l in self.lines
                 if l.upper().startswith("USER ")]
        self.assertTrue(users, "нет инструкции USER")
        last = users[-1].split(":")[0]
        self.assertNotIn(last, ("root", "0"))

    def test_expose_8080(self):
        ports = [l.split()[1] for l in self.lines if l.upper().startswith("EXPOSE ")]
        self.assertIn("8080", [p.split("/")[0] for p in ports])

    def test_serves_index_on_8080(self):
        cmd = [l for l in self.lines if l.upper().startswith(("CMD ", "ENTRYPOINT "))]
        self.assertTrue(cmd, "нет CMD/ENTRYPOINT")
        self.assertIn("8080", cmd[-1])
        copies = [l for l in self.lines if l.upper().startswith("COPY ")]
        self.assertTrue(any("index.html" in c for c in copies))


class _Collector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.html_lang = None
        self.stack = []
        self.text = {"title": "", "h1": ""}

    def handle_starttag(self, tag, attrs):
        if tag == "html":
            self.html_lang = dict(attrs).get("lang")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.stack:
            while self.stack.pop() != tag:
                pass

    def handle_data(self, data):
        for t in self.text:
            if t in self.stack:
                self.text[t] += data


class IndexHtmlTest(unittest.TestCase):
    def setUp(self):
        self.p = _Collector()
        self.p.feed((ROOT / "example" / "index.html").read_text(encoding="utf-8"))

    def test_lang(self):
        self.assertTrue(self.p.html_lang and re.fullmatch(r"[A-Za-z-]+", self.p.html_lang))

    def test_title_and_heading(self):
        self.assertTrue(self.p.text["title"].strip())
        self.assertTrue(self.p.text["h1"].strip())


if __name__ == "__main__":
    unittest.main()
