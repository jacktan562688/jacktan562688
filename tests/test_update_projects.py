import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.response import addinfourl


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "update_projects.py"
START = b"<!-- PROJECTS:START -->"
END = b"<!-- PROJECTS:END -->"


def repo(name, **fields):
    return {
        "name": name,
        "html_url": "https://github.com/jacktan562688/" + name,
        "updated_at": "2025-01-01T00:00:00Z",
        "pushed_at": "2025-02-01T00:00:00Z",
        "language": "Python",
        **fields,
    }


class UpdateProjectsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.readme = self.directory / "README.md"
        self.readme.write_bytes(START + b"\nold\n" + END)
        self.fixture = self.directory / "repos.json"
        self.config = json.loads((ROOT / "profile.config.json").read_text(encoding="utf-8"))

    def invoke(self, repos, *flags):
        (self.directory / "profile.config.json").write_text(
            json.dumps(self.config), encoding="utf-8"
        )
        self.fixture.write_text(json.dumps(repos), encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPT), "--input-json", str(self.fixture),
             "--date", "2026-12-05", *flags],
            cwd=self.directory, capture_output=True, text=True, encoding="utf-8",
            timeout=15, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )

    def render(self, repos):
        result = self.invoke(repos, "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_api_request_headers_and_pagination(self):
        base = "https://api.github.com/users/jacktan562688/repos?type=owner&sort=pushed&per_page=100"
        second_url = base + "&page=2"
        first_page = self.directory / "first.json"
        second_page = self.directory / "second.json"
        first_page.write_text(json.dumps([repo("one")]), encoding="utf-8")
        second_page.write_text(json.dumps([repo("two")]), encoding="utf-8")

        for token in ("", "test-token"):
            with self.subTest(authenticated=bool(token)):
                def respond(request, **kwargs):
                    headers = {key.lower(): value for key, value in request.header_items()}
                    self.assertEqual(headers["accept"], "application/vnd.github+json")
                    self.assertEqual(headers["user-agent"], "jacktan562688-profile-updater")
                    self.assertEqual(headers.get("authorization"), f"Bearer {token}" if token else None)
                    if request.full_url == base:
                        return addinfourl(first_page.open("rb"), {"Link": f'<{second_url}>; rel="next"'}, base)
                    self.assertEqual(request.full_url, second_url)
                    return addinfourl(second_page.open("rb"), {}, second_url)

                with patch.dict(os.environ, {"GITHUB_TOKEN": token}), \
                     patch("urllib.request.urlopen", side_effect=respond) as opener:
                    fetch = runpy.run_path(str(SCRIPT))["fetch_repos"]
                    self.assertEqual(fetch("jacktan562688"), [repo("one"), repo("two")])
                self.assertEqual([call.args[0].full_url for call in opener.call_args_list],
                                 [base, second_url])

    def test_filters_and_inclusion_flags(self):
        repos = [repo("public"), repo("MY-pictures"), repo("fork", fork=True),
                 repo("archive", archived=True), repo("hidden", private=True)]
        self.assertEqual(re.findall(r"<strong>(.*?)</strong>", self.render(repos)), ["public"])
        self.config.update(include_forks=True, include_archived=True)
        self.assertEqual(re.findall(r"<strong>(.*?)</strong>", self.render(repos)),
                         ["archive", "fork", "public"])

    def test_pin_order_then_push_or_update_then_name_before_limit(self):
        self.config.update(pinned_order=["PIN-B", "pin-a"], max_projects=5)
        repos = [
            repo("pin-a"), repo("charlie"), repo("pin-b"), repo("bravo"),
            repo("recent", pushed_at=None, updated_at="2026-03-01T00:00:00Z"),
            repo("old", pushed_at="2024-01-01T00:00:00Z", updated_at="2026-04-01T00:00:00Z"),
        ]
        self.assertEqual(re.findall(r"<strong>(.*?)</strong>", self.render(repos)),
                         ["pin-b", "pin-a", "recent", "bravo", "charlie"])

    def test_configured_overrides(self):
        block = self.render([repo("Engineering-Foundations", description="upstream summary",
                                  homepage="https://unused.example/", stargazers_count=9)])
        for expected in ["工程实践作品集：五杆写字小贱钟、ESP32 按键调速 LED 与城市天气数据分析。",
                         'href="https://jacktan562688.github.io/Engineering-Foundations/"',
                         ">3D Portfolio</a>", "Updated 2025-02", "★ 9"]:
            self.assertIn(expected, block)
        self.assertEqual(re.findall(r"<code>(.*?)</code>", block), ["Python", "ESP32", "Kinematics"])
        self.assertNotIn("upstream summary", block)
        self.assertNotIn("unused.example", block)

    def test_fallback_description_tags_demo_and_stars(self):
        block = self.render([repo("example", topics=["Python", "robot", "ignored"],
                                  homepage="https://example.org/")])
        self.assertIn("Ongoing experiment in code and hardware.", block)
        self.assertEqual(re.findall(r"<code>(.*?)</code>", block), ["Python", "robot"])
        self.assertIn('href="https://example.org/">Live</a>', block)
        self.assertNotIn("★", block)

    def test_html_escaping_and_unsafe_urls(self):
        block = self.render([repo('A<b>', html_url='https://example.org/?a=1&b=2',
                                  description='<img src=x> & "quote"', language="C&<",
                                  homepage="javascript:alert(1)"),
                             repo("bad", html_url="javascript:alert(2)")])
        for escaped in ["A&lt;b&gt;", "&lt;img src=x&gt; &amp; &quot;quote&quot;",
                        "C&amp;&lt;", 'href="https://example.org/?a=1&amp;b=2"']:
            self.assertIn(escaped, block)
        self.assertNotIn("javascript:", block.lower())
        self.assertNotIn("<img", block)

    def test_summary_truncation_and_single_project_width(self):
        block = self.render([repo("one", description="界" * 121)])
        self.assertRegex(block, r"界{1,120}…")
        self.assertNotIn("界" * 121, block)
        self.assertEqual(len(re.findall(r"<td\b", block)), 1)
        self.assertIn('width="100%"', block)
        self.assertIn('<p align="right"><sub>Auto-synced from GitHub · 2026-12-05</sub></p>', block)

    def test_odd_project_count_pads_last_row(self):
        rows = re.findall(r"<tr\b[^>]*>(.*?)</tr>", self.render([repo(c) for c in "abc"]), re.S)
        self.assertEqual(len(rows), 2)
        for row in rows:
            cells = re.findall(r"<td\b([^>]*)>(.*?)</td>", row, re.S)
            self.assertEqual(len(cells), 2)
            for attrs, content in cells:
                if "<strong>" in content:
                    self.assertIn('width="50%"', attrs)
                    self.assertIn('valign="top"', attrs)
        self.assertIn(cells[-1][1].strip(), ("", "&nbsp;", "&#160;"))

    def test_filtered_empty_state(self):
        block = self.render([repo("hidden", private=True)])
        self.assertIn('<p align="center"><sub>New projects are currently in progress.</sub></p>', block)
        self.assertNotIn("<table", block)

    def test_marker_replacement_preserves_surrounding_bytes_and_mtime(self):
        prefix = b"\xef\xbb\xbf" + "前言  \r\n\n".encode() + START
        suffix = END + "\r\n尾声 \n\r\n ".encode()
        custom = self.directory / "custom.md"
        custom.write_bytes(prefix + b"\r\nOLD\r\n" + suffix)
        flags = ("--config", "profile.config.json", "--readme", custom.name)
        result = self.invoke([repo("alpha")], *flags)
        self.assertEqual(result.returncode, 0, result.stderr)
        actual = custom.read_bytes()
        self.assertTrue(actual.startswith(prefix))
        self.assertTrue(actual.endswith(suffix))
        self.assertIn(b"<strong>alpha</strong>", actual)
        self.assertNotIn(b"OLD", actual)
        os.utime(custom, (1000000000, 1000000000))
        timestamp = custom.stat().st_mtime_ns
        self.assertEqual(self.invoke([repo("alpha")], *flags).returncode, 0)
        self.assertEqual(custom.stat().st_mtime_ns, timestamp)

    def test_invalid_markers_fail_without_writes(self):
        for original in [START, END, END + b"\n" + START]:
            with self.subTest(original=original):
                self.readme.write_bytes(original)
                result = self.invoke([])
                self.assertNotEqual(result.returncode, 0)
                self.assertRegex(result.stderr.lower(), r"marker|projects:|标记")
                self.assertEqual(self.readme.read_bytes(), original)

    def test_dry_run_and_check_do_not_write(self):
        original = self.readme.read_bytes()
        repos = [repo("alpha")]
        self.assertIn("<strong>alpha</strong>", self.render(repos))
        self.assertEqual(self.readme.read_bytes(), original)
        self.assertEqual(self.invoke(repos, "--check").returncode, 1)
        self.assertEqual(self.readme.read_bytes(), original)
        self.assertEqual(self.invoke(repos).returncode, 0)
        latest = self.readme.read_bytes()
        self.assertEqual(self.invoke(repos, "--check").returncode, 0)
        self.assertEqual(self.readme.read_bytes(), latest)

    def test_atomic_write_preserves_readme_on_failure(self):
        original = self.readme.read_bytes()
        mod = runpy.run_path(str(SCRIPT))
        atomic_write_bytes = mod["atomic_write_bytes"]

        class FailingFile:
            def __init__(self, real):
                self._real = real
                self.name = real.name

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self._real.close()
                return False

            def write(self, data):
                self._real.write(data[:10])
                raise OSError("simulated disk full")

            def flush(self):
                pass

            def fileno(self):
                return self._real.fileno()

        real_ntf = tempfile.NamedTemporaryFile

        def failing_ntf(*args, **kwargs):
            return FailingFile(real_ntf(*args, **kwargs))

        with patch("tempfile.NamedTemporaryFile", side_effect=failing_ntf):
            with self.assertRaises(OSError):
                atomic_write_bytes(self.readme, b"new content that should not corrupt original")

        self.assertEqual(self.readme.read_bytes(), original)
        self.assertEqual(list(self.directory.glob(".update_projects_*.tmp")), [])

    def test_preserves_edits_made_during_network_fetch(self):
        (self.directory / "profile.config.json").write_text(
            json.dumps(self.config), encoding="utf-8"
        )
        self.readme.write_bytes(b"Initial Header\n" + START + b"\nold\n" + END + b"\nFooter\n")
        mod = runpy.run_path(str(SCRIPT))

        def fetch_with_concurrent_edit(_username):
            self.readme.write_bytes(b"Freshly Edited Header\n" + START + b"\nold\n" + END + b"\nFooter\n")
            return [repo("alpha")]

        mod["main"].__globals__["fetch_repos"] = fetch_with_concurrent_edit
        code = mod["main"]([
            "--config", str(self.directory / "profile.config.json"),
            "--readme", str(self.readme),
            "--date", "2026-12-05",
        ])
        self.assertEqual(code, 0)
        final_text = self.readme.read_text(encoding="utf-8")
        self.assertTrue(final_text.startswith("Freshly Edited Header\n"))
        self.assertIn("<strong>alpha</strong>", final_text)


if __name__ == "__main__":
    unittest.main()
