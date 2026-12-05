"""Refresh the marked project list in a GitHub profile README."""

import argparse
from datetime import date, datetime, timezone
from html import escape
import json
import os
from pathlib import Path
import sys
import tempfile
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen


START = b"<!-- PROJECTS:START -->"
END = b"<!-- PROJECTS:END -->"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def fetch_repos(username):
    base = f"https://api.github.com/users/{quote(username, safe='')}/repos"
    base += "?type=owner&sort=pushed&per_page=100"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "jacktan562688-profile-updater",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    repos = []
    page = 1
    while True:
        url = base if page == 1 else f"{base}&page={page}"
        with urlopen(Request(url, headers=headers), timeout=30) as response:
            batch = json.load(response)
            if not isinstance(batch, list):
                raise ValueError("Expected a GitHub repositories array")
            repos.extend(batch)
            if 'rel="next"' not in response.headers.get("Link", ""):
                return repos
        page += 1


def activity(repo):
    return repo.get("pushed_at") or repo.get("updated_at") or ""


def select_projects(repos, config):
    if not isinstance(repos, list):
        raise ValueError("Expected a GitHub repositories array")
    excluded = {name.casefold() for name in config["exclude_repos"]}
    pins = {name.casefold(): i for i, name in enumerate(config["pinned_order"])}
    projects = [
        repo for repo in repos
        if not repo.get("private")
        and repo["name"].casefold() not in excluded
        and (config["include_forks"] or not repo.get("fork"))
        and (config["include_archived"] or not repo.get("archived"))
    ]
    # Stable sorts keep alphabetical ties and GitHub's ISO UTC activity order.
    projects.sort(key=lambda repo: repo["name"].casefold())
    projects.sort(key=activity, reverse=True)
    projects.sort(key=lambda repo: pins.get(repo["name"].casefold(), len(pins)))
    return projects[:config["max_projects"]]


def safe_url(value):
    if not value or "\\" in value or any(c.isspace() or ord(c) < 32 for c in value):
        return ""
    try:
        parts = urlsplit(value)
        if parts.scheme in ("http", "https") and parts.hostname:
            return escape(value)
    except ValueError:
        pass
    return ""


def short_summary(text):
    text = " ".join(text.split())
    if len(text) <= 120:
        return escape(text)
    prefix = text[:119]
    if not text[119].isspace() and " " in prefix:
        last_space = prefix.rfind(" ")
        if last_space >= 80:
            prefix = prefix[:last_space]
    return escape(prefix.rstrip() + "…")


def render_cell(repo, override, width):
    name = f"<strong>{escape(repo['name'])}</strong>"
    url = safe_url(repo.get("html_url"))
    title = f'<a href="{url}">{name}</a>' if url else name
    demo = safe_url(override.get("demo_url")) or safe_url(repo.get("homepage"))
    if demo:
        label = escape(override.get("demo_label") or "Live")
        title += f' · <a href="{demo}">{label}</a>'

    summary = override.get("summary") or repo.get("description")
    summary = short_summary(summary or "Ongoing experiment in code and hardware.")
    tags = override.get("tags")
    if tags is None:
        tags = [repo.get("language"), *(repo.get("topics") or [])[:2]]
    seen = set()
    tag_html = []
    for tag in tags:
        if tag and tag.casefold() not in seen:
            seen.add(tag.casefold())
            tag_html.append(f"<code>{escape(tag)}</code>")
            if len(tag_html) == 3:
                break
    metadata = [" ".join(tag_html)] if tag_html else []
    if activity(repo):
        metadata.append(f"Updated {escape(activity(repo)[:7])}")
    stars = repo.get("stargazers_count", 0)
    if stars > 0:
        metadata.append(f"★ {int(stars)}")
    return (
        f'<td width="{width}%" valign="top">\n'
        f"{title}<br>\n{summary}<br>\n<sub>{' · '.join(metadata)}</sub>\n</td>"
    )


def render_projects(repos, config, sync_date):
    projects = select_projects(repos, config)
    if not projects:
        return '<p align="center"><sub>New projects are currently in progress.</sub></p>'
    overrides = {name.casefold(): data for name, data in config["overrides"].items()}
    width = 100 if len(projects) == 1 else 50
    lines = ["<table>"]
    for i in range(0, len(projects), 2):
        lines.append("<tr>")
        for repo in projects[i:i + 2]:
            lines.append(render_cell(repo, overrides.get(repo["name"].casefold(), {}), width))
        if width == 50 and i + 1 == len(projects):
            lines.append('<td width="50%" valign="top"></td>')
        lines.append("</tr>")
    lines.append("</table>")
    lines.append(f'<p align="right"><sub>Auto-synced from GitHub · {sync_date}</sub></p>')
    return "\n".join(lines)


def atomic_write_bytes(path, data):
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=".update_projects_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("profile.config.json"))
    parser.add_argument("--readme", type=Path, default=Path("README.md"))
    parser.add_argument("--input-json", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--date", help="sync date in YYYY-MM-DD format (default: UTC today)")
    args = parser.parse_args(argv)
    try:
        sync_date = datetime.now(timezone.utc).date()
        if args.date is not None:
            sync_date = date.fromisoformat(args.date)
            if sync_date.isoformat() != args.date:
                raise ValueError("--date must use YYYY-MM-DD")

        config = read_json(args.config)
        if not args.dry_run:
            # Validate markers before network fetch, then re-read right before write to avoid overwriting concurrent edits.
            precheck = args.readme.read_bytes()
            _, s0, rem0 = precheck.partition(START)
            _, e0, _ = rem0.partition(END)
            if not s0 or not e0 or precheck.count(START) != 1 or precheck.count(END) != 1:
                raise ValueError(f"{args.readme}: expected one {START.decode()} followed by one {END.decode()}")

        repos = read_json(args.input_json) if args.input_json else fetch_repos(config["username"])
        block = render_projects(repos, config, sync_date)
        if args.dry_run:
            print(block)
            return 0

        st_before = args.readme.stat()
        original = args.readme.read_bytes()
        before, start, remainder = original.partition(START)
        old_block, end, after = remainder.partition(END)
        if not start or not end or original.count(START) != 1 or original.count(END) != 1:
            raise ValueError(f"{args.readme}: expected one {START.decode()} followed by one {END.decode()}")

        newline = b"\r\n" if old_block.startswith(b"\r\n") else b"\n"
        new_block = newline + block.encode("utf-8").replace(b"\n", newline) + newline
        if args.check:
            return int(new_block != old_block)
        if new_block != old_block:
            st_now = args.readme.stat()
            if (st_now.st_mtime_ns, st_now.st_size) != (st_before.st_mtime_ns, st_before.st_size):
                raise ValueError(f"{args.readme}: modified concurrently during update; aborting to preserve edits")
            atomic_write_bytes(args.readme, before + start + new_block + end + after)
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Project update failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
