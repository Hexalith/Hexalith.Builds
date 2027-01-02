#!/usr/bin/env python3
"""Check checkout-local documentation offline."""

from __future__ import annotations

import argparse
from functools import lru_cache
import html
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys
import time
from urllib.parse import unquote, urlsplit

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import docs_markdown as md
from ci_config import BUILDS_REPOSITORY, valid_docs_suppression, _object, _constant

BADGE = re.compile(
    r"https://github\.com/([\w.-]+/[\w.-]+)/actions/workflows/([^/\s?#()<>]+)/badge\.svg\b",
    re.IGNORECASE,
)
SHIELDS = re.compile(
    r"https://img\.shields\.io/github/actions/workflow/status/([\w.-]+/[\w.-]+)/([^/\s?#()<>]+)",
    re.IGNORECASE,
)
ORIGIN = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?\Z")


PLANNING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bmad-output", re.compile(r"_bmad-output")),
    ("epic-id", re.compile(r"\bEpic\s+\d+\b")),
    ("story-id", re.compile(r"\bStory\s+\d+(?:\.\d+)*\b")),
    ("req-id", re.compile(r"\b(?:N?FR|UJ|SM)-\d+\b")),
    ("action-run", re.compile(r"actions/runs/\d+")),
    ("sha-40", re.compile(r"(?<![0-9a-fA-F])[0-9a-f]{40}(?![0-9a-fA-F])")),
)

PLANNING_HINTS: dict[str, str] = {
    "bmad-output": "Remove references to internal planning directories from reader-facing pages.",
    "epic-id": "Remove internal epic identifiers from reader-facing pages.",
    "story-id": "Remove internal story identifiers from reader-facing pages.",
    "req-id": "Remove internal requirement identifiers from reader-facing pages.",
    "action-run": "Remove transient CI run URLs from reader-facing pages.",
    "sha-40": "Remove raw commit hashes from prose or document a reviewed suppression.",
}

# Keep empty until the later release qualified by warning-mode calibration.
PROMOTED_PLANNING = frozenset()
SKIP = {".git", "references", "_bmad-output", "bin", "obj", "node_modules", ".venv"}
COMMUNITY = {"CONTRIBUTING.md", "CODE_OF_CONDUCT.md", "SECURITY.md", "SUPPORT.md",
             "GOVERNANCE.md", "PULL_REQUEST_TEMPLATE.md", "ISSUE_TEMPLATE.md"}
CI = ".github/hexalith-ci.json"
CALLER = ".github/hexalith-docs.json"
OWN_CI = {BUILDS_REPOSITORY.casefold(), "hexalith/hexalith.cicd"}
# https://learn.microsoft.com/nuget/nuget-org/package-readme-on-nuget-org#allowed-domains-for-images-and-badges
IMAGE_HOSTS = frozenset("""
api.codacy.com api.codeclimate.com api.dependabot.com api.reuse.software api.travis-ci.com
app.codacy.com app.deepsource.com avatars.githubusercontent.com badgen.net badges.gitter.im
camo.githubusercontent.com caniuse.bitsofco.de cdn.jsdelivr.net cdn.syncfusion.com ci.appveyor.com
circleci.com cloudback.it codecov.io codefactor.io coveralls.io dev.azure.com devpod.sh flat.badgen.net
gitlab.com i.imgur.com img.shields.io infragistics.com isitmaintained.com media.githubusercontent.com
opencollective.com raw.github.com raw.githubusercontent.com snyk.io sonarcloud.io travis-ci.com
travis-ci.org user-images.githubusercontent.com
""".split())


def git(root, *args):
    return subprocess.run(["git", "--no-replace-objects", "-C", str(root), *args],
                          env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
                          capture_output=True, text=True, encoding="utf-8")


class Checkout:
    def __init__(self, root, repository):
        self.root = root.resolve()
        self.repository = repository.casefold()
        self.gitlinks = {}
        self.actions = set()
        self.committed = False
        if (self.root / ".git").exists():
            result = git(root, "ls-tree", "-r", "-z", "HEAD")
            if result.returncode == 0:
                self.committed = True
                for entry in result.stdout.split("\0"):
                    if entry.startswith("160000 "):
                        info, path = entry.split("\t", 1)
                        self.gitlinks[path] = info.split()[-1]
                    elif entry.startswith(("100644 blob ", "100755 blob ")):
                        path = entry.partition("\t")[2]
                        if self.action_path(path):
                            self.actions.add(path)
        # Cache only within this run. A second local run must see edits.
        self.safe = lru_cache(maxsize=4096)(self.safe)
        self.read = lru_cache(maxsize=256)(self.read)
        self.scanned = lru_cache(maxsize=256)(self.scanned)
        self.anchors = lru_cache(maxsize=256)(self.anchors)

    def safe(self, name):
        path = self.root
        rel = ""
        for part in name.split("/"):
            if part in SKIP or part in ("", ".", "..") or "\\" in part or "\0" in part:
                return False
            path = path / part
            rel = part if not rel else f"{rel}/{part}"
            if path.is_symlink() or rel in self.gitlinks:
                return False
        return True

    def files(self, directory, pattern):
        if not self.safe(directory):
            return
        for base, children, files in os.walk(self.root / directory):
            relative = Path(base).relative_to(self.root)
            children[:] = [child for child in children if self.safe((relative / child).as_posix())]
            for filename in files:
                if filename.endswith(pattern):
                    yield (relative / filename).as_posix()

    def read(self, name):
        path = self.root / name
        try:
            if self.safe(name) and path.is_file():
                return path.read_text(encoding="utf-8-sig")
        except (OSError, ValueError):
            pass
        return None

    def scanned(self, name):
        text = self.read(name)
        return tuple(md.scan_markdown(text)) if text is not None else ()

    def anchors(self, name):
        return md.heading_slugs_from_items(self.scanned(name))

    def resolve(self, page, url):
        """Return a local destination, None for remote resources or raise for a broken link."""
        parsed = urlsplit(url)
        path = unquote(parsed.path)
        kind = None
        if parsed.scheme or parsed.netloc:
            parts = path.strip("/").split("/")
            if "/".join(parts[:2]).casefold() != self.repository:
                return None
            if parsed.netloc.lower() == "github.com" and len(parts) > 2 and parts[2] in ("blob", "tree", "raw"):
                kind = parts[2]
                parts = parts[3:]
            elif parsed.netloc.lower() == "raw.githubusercontent.com":
                kind = "raw"
                parts = parts[2:]
            else:
                return None
            if parts[:2] == ["refs", "heads"]:
                parts = parts[2:]
            if not parts or parts[0] != "main":
                raise ValueError("Use main or refs/heads/main for checkout links.")
            path = "/".join(parts[1:]) or "."
        elif not path:
            path = page
        elif not path.startswith("/"):
            path = posixpath.join(posixpath.dirname(page), path)
        path = posixpath.normpath(path.lstrip("/"))
        if path != "." and not self.safe(path):
            raise ValueError("Keep the link inside this checkout and outside dependency trees.")
        target = self.root / path
        if target.is_dir() and kind not in ("blob", "raw"):
            if not parsed.fragment:
                return path
            path = posixpath.normpath(posixpath.join(path, "README.md"))
        elif not target.is_file() or kind == "tree":
            raise ValueError("Point the link at an existing checkout path.")
        fragment = unquote(parsed.fragment)
        if fragment:
            lines = re.fullmatch(r"L(\d+)(?:-L(\d+))?", fragment)
            if lines and 1 <= int(lines[1]) <= int(lines[2] or lines[1]) <= len((self.read(path) or "").splitlines()):
                return path
            if fragment.lower() not in self.anchors(path):
                raise ValueError("Use an existing heading fragment or line range.")
        return path

    def pages(self, profile):
        checked = {"README.md"}
        for project in self.files("src", ".csproj"):
            candidate = posixpath.join(posixpath.dirname(project), "README.md")
            if (self.root / candidate).exists() or (self.root / candidate).is_symlink():
                checked.add(candidate)
        roots = {"README.md"}
        if profile == "hub":
            roots.add("docs/overview.md")
        if profile == "org":
            roots.add("profile/README.md")
            checked.add("profile/README.md")
            if self.read("README.md") is None:
                checked.discard("README.md")
        community = set(self.files(".github/ISSUE_TEMPLATE", (".md", ".yml", ".yaml")))
        for folder in ("", ".github", "docs"):
            for name in COMMUNITY:
                path = posixpath.join(folder, name)
                if self.read(path) is not None:
                    community.add(path)
        if profile == "org":
            checked.update(community)
        for root in roots:
            if self.read(root) is not None:
                checked.add(root)
                for _, url, image in md.extract_links_from_items(self.scanned(root)):
                    if not image:
                        try:
                            dest = self.resolve(root, url)
                        except (ValueError, OSError):
                            continue
                        if dest and dest.startswith("docs/") and dest.endswith(".md"):
                            checked.add(dest)
        return checked, (set(self.files("docs", ".md")) | community) - checked

    @staticmethod
    def action_path(path):
        return ((posixpath.dirname(path) == ".github/workflows" and path.endswith((".yaml", ".yml")))
                or (path.startswith(".github/actions/") and posixpath.basename(path) in ("action.yml", "action.yaml")))

    def pins(self):
        pins = set(self.gitlinks.values())
        for path in sorted(self.actions):
            text = git(self.root, "cat-file", "blob", f"HEAD:{path}").stdout
            # Only block-style action steps qualify. An input or environment
            # entry named "uses" and shell text in run: | cannot establish a pin.
            scalar_indent = None
            steps_indent = step_indent = None
            for line in text.splitlines():
                indent = len(line) - len(line.lstrip())
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                if scalar_indent is not None and indent > scalar_indent:
                    continue
                scalar_indent = indent if re.search(r":\s*[|>][-+0-9]*\s*(?:#.*)?$", line) else None
                if re.fullmatch(r"\s*steps:\s*(?:#.*)?", line):
                    steps_indent, step_indent = indent, None
                    continue
                if steps_indent is None:
                    continue
                if indent < steps_indent or (indent == steps_indent and not line.lstrip().startswith("- ")):
                    steps_indent = None
                    continue
                if line.lstrip().startswith("- ") and (step_indent is None or indent <= step_indent):
                    step_indent = indent
                if step_indent is None or indent != step_indent + (0 if line.lstrip().startswith("- ") else 2):
                    continue
                match = re.fullmatch(
                    r"""\s*(?:-\s*)?uses:\s*(["']?)[\w.-]+/[\w./-]+@([a-f0-9]{40})\1\s*(?:#.*)?""", line)
                if match:
                    pins.add(match[2])
        return pins


def structure(markdown, *, items=None):
    lines = markdown.splitlines()
    scanned = md.scan_markdown(markdown) if items is None else items
    visible = [item for item in scanned if isinstance(item, md.VisibleLine)]
    headings = [item.heading for item in visible if item.heading]
    if not headings or headings[0].level != 1 or not headings[0].title:
        yield 1, "D-README", "Start the README with one level-one title."
    else:
        description = next((item for item in visible if item.line > headings[0].line and item.text.strip()), None)
        if not description or description.heading or description.text.startswith(("![", "[!")):
            yield headings[0].line, "D-IDENTITY", "Add a one-sentence description after the title."
        else:
            sentence = description.text.strip("> ")
            for line in visible:
                if line.line > description.line:
                    if line.heading or not line.text.strip() or line.text.startswith(("![", "[!")):
                        break
                    sentence += " " + line.text.strip("> ")
            if len(sentence) > 120 or len(re.findall(r"[.!?](?:\s|$)", sentence)) != 1:
                yield description.line, "D-IDENTITY", "Use one sentence of at most 120 characters."
    expected = ["what it does and who it's for", "quickstart", "packages", "documentation",
                "part of hexalith", "contributing", "license"]
    seen = set()
    for index, h in enumerate(headings):
        title = h.title.lower().replace("’", "'")
        if "license" in seen:
            yield h.line, "D-README", "Move additional sections before License."
        if h.level == 2:
            if title not in expected or title in seen or any(t in seen for t in expected[expected.index(title)+1:]):
                yield h.line, "D-README", "Use the standard section order ending at License."
            seen.add(title)
            if title in {"changelog", "release history", "releases"}:
                yield h.line, "D-LOCATION", "Move release history to GitHub Releases."
        elif h.level == 1 and index:
            yield h.line, "D-README", "Keep only one level-one title."
        if title == expected[0] or title in {"use the package", "use the tool", "run it", "start here"}:
            limit = 5 if title == expected[0] else 30
            end = next((x.line - 1 for x in headings[index+1:] if x.level <= h.level), len(lines))
            start = h.line
            while start < end and not lines[start].strip():
                start += 1
            while end > start and not lines[end-1].strip():
                end -= 1
            if end - start > limit:
                yield start + limit + 1, "D-LENGTH", f"Shorten this section to {limit} lines."
    quickstarts = {"use the package", "use the tool", "run it", "start here"}
    if "quickstart" in seen and not any(item.heading and item.heading.level == 3
                                       and "quickstart" in item.sections and item.sections[-1] in quickstarts
                                       for item in visible):
        quickstart = next(h for h in headings if h.title.lower() == "quickstart")
        yield quickstart.line, "D-QUICKSTART", "Add an action block or a Start here list under Quickstart."
    if "license" in seen:
        started = separated = False
        for item in visible:
            if "license" not in item.sections or item.heading:
                continue
            if item.text.strip():
                if separated:
                    yield item.line, "D-README", "Move additional content before the license paragraph."
                    break
                started = True
            elif started:
                separated = True
    if "packages" in seen:
        table = [item for item in visible if item.sections[-1:] == ("packages",) and "|" in item.text]
        if len(table) < 3:
            yield next(h.line for h in headings if h.title.lower() == "packages"), "D-PACKAGE", "List packages in a table with NuGet links and purposes."
        for item in table[2:]:
            cells = item.text.strip(" |").split("|")
            if len(cells) < 2 or not all(cell.strip() for cell in cells) or not re.search(
                    r"https://(?:www\.)?nuget\.org/packages/[a-zA-Z0-9._-]+", item.text, re.I):
                yield item.line, "D-PACKAGE", "Give each package a NuGet link and a one-line purpose."
    for title in expected:
        if title not in seen and title != "packages":
            yield 1, "D-README", f"Add the ‘{title}’ section."


def prerequisites(tree):
    config = tree.read("global.json")
    if not config:
        return
    try:
        version = json.loads(config)["sdk"]["version"]
        if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        yield "global.json", 1, "D-PREREQUISITES", "Pin the SDK version in global.json."
        return
    for path in (".devcontainer/devcontainer.json", ".devcontainer.json", ".devcontainer/Dockerfile"):
        for number, line in enumerate((tree.read(path) or "").splitlines(), 1):
            image = re.search(r'mcr\.microsoft\.com/devcontainers/dotnet:([^"\s]+)', line)
            if image:
                tag = re.fullmatch(r"\d+\.\d+\.\d+-(\d+)\.\d+(?:-[a-zA-Z0-9.-]+)?", image[1])
                if not tag or tag[1] != version.split(".")[0]:
                    yield path, number, "D-PREREQUISITES", "Pin a dev container tag matching the global.json SDK major."
            sdk = re.search(r'(?:dotnet/sdk:|DOTNET_(?:SDK_)?VERSION["\s:=]+)(\d+(?:\.\d+){0,2})', line, re.I)
            if sdk and sdk[1].split(".")[0] != version.split(".")[0]:
                yield path, number, "D-PREREQUISITES", "Match the dev container SDK major to global.json."
            if re.search(r'(?:aspire|dapr)(?:[_-](?:cli|runtime))?[_-]version["\s:=]+\d', line, re.I):
                yield path, number, "D-PREREQUISITES", "Use the pinned platform tooling for Aspire and Dapr versions."


def check_links(tree, page, markdown, readme, *, items=None):
    links = md.extract_links(markdown) if items is None else md.extract_links_from_items(items)
    for line, url, image in links:
        try:
            parts = urlsplit(url)
            if readme and (image or not url.startswith("#")):
                if parts.scheme != "https" or not parts.netloc:
                    yield line, "D-RENDER", "Use an absolute HTTPS URL in the README."
                elif image and parts.netloc.lower() not in IMAGE_HOSTS and not BADGE.fullmatch(url.split("?")[0]):
                    yield line, "D-RENDER", "Use an image host trusted by NuGet."
            tree.resolve(page, url)
        except (ValueError, OSError) as exc:
            hint = str(exc) if str(exc).startswith(("Keep ", "Use ", "Point ")) else "Correct the malformed link."
            yield line, "D-LINK", hint


def inspect_page(tree, page, content, checked, *, items=None):
    readme = page.endswith("README.md")
    pilot = page == "README.md" or page.startswith("src/libraries/")
    if readme and len(content.splitlines()) > 150:
        yield 151, "D-LENGTH", "Move detail into linked pages to stay within 150 lines.", pilot, ""
    scanned = tuple(md.scan_markdown(content)) if items is None else items
    for item in scanned:
        if isinstance(item, md.FencedBlock):
            if not item.closed:
                yield item.line, "D-RENDER", "Close the code fence.", False, ""
            if md.is_prompt(item) and (item.language != "text" or item.first_nonempty != md.PROMPT_PREFIX
                                      or len(item.content.splitlines()) > 10):
                yield item.line, "D-PROMPT", f"Use a text prompt of up to ten lines starting with “{md.PROMPT_PREFIX}”", False, ""
            continue
        line = md.strip_inline_code(item.text)
        if readme and (item.raw_pre or re.search(r"</?[a-zA-Z][\w-]*(?:\s[^>]*)?/?>", line)):
            yield item.line, "D-RENDER", "Replace raw HTML with Markdown.", False, ""
        if readme and re.search(r"\[\s*\]\(", md.INLINE_CODE_RE.sub("code", item.text)):
            yield item.line, "D-RENDER", "Supply descriptive link text or image alt text.", False, ""
        for pattern in (BADGE, SHIELDS):
            for match in pattern.finditer(line):
                if match[1].casefold() != tree.repository:
                    continue
                workflow = unquote(match[2]).removesuffix(".svg") if pattern is SHIELDS else unquote(match[2])
                if (not workflow.endswith((".yml", ".yaml")) or "/" in workflow
                        or tree.read(".github/workflows/" + workflow) is None):
                    yield (item.line, "D-BADGE", "Point the badge at a current file in .github/workflows/.",
                           pilot and pattern is BADGE, "")
        for key, pattern in PLANNING_PATTERNS:
            for match in pattern.finditer(item.text):
                yield item.line, "D-PLANNING", PLANNING_HINTS[key], checked and key in PROMOTED_PLANNING, match[0]
    for line, rule, hint in check_links(tree, page, content, readme, items=scanned):
        yield line, rule, hint, False, ""


def inspect(tree, profile="module"):
    checked, other = tree.pages(profile)
    for page in sorted(checked) + sorted(other):
        content = tree.read(page)
        if content is None:
            pilot = page == "README.md" or page.startswith("src/libraries/")
            yield page, 1, "D-README", "Supply a regular, readable UTF-8 page.", pilot, ""
            continue
        items = tree.scanned(page)
        for finding in inspect_page(tree, page, content, page in checked, items=items):
            yield page, *finding
        if page == "README.md" and profile != "org":
            for finding in structure(content, items=items):
                yield page, *finding, False, ""
    if profile != "org":
        if tree.read(".github/README.md") is not None:
            yield ".github/README.md", 1, "D-README", "Remove the replacement README under .github.", False, ""
        for path in ("CONTRIBUTING.md", ".github/CONTRIBUTING.md", "docs/CONTRIBUTING.md"):
            if tree.read(path) is not None:
                yield path, 1, "D-COMMUNITY", "Use the organization guide and move local notes to docs/development.md.", False, ""
        if not any(re.search(r"(?im)^#*\s*MIT License\s*$|Permission is hereby granted, free of charge", tree.read(path) or "")
                   for path in ("LICENSE", "LICENSE.md", "LICENSE.txt")):
            yield "LICENSE", 1, "D-COMMUNITY", "Supply a local MIT license after confirming rights.", False, ""
        for finding in prerequisites(tree):
            yield *finding, False, ""


def append_summary(path, headline, records):
    limit = 256 * 1024
    existing = path.stat().st_size if path.exists() else 0
    output = bytearray(f"### {headline}\n\n".encode())
    preview = [html.escape(record).encode() + b"\n" for record in records]
    if preview:
        output.extend(b"<pre>")
        closing = b"</pre>\n"
        notice = b"Preview truncated. See stdout for the full findings.\n"
        if existing + len(output) + sum(map(len, preview)) + len(closing) >= limit:
            closing += notice
        for line in preview:
            if existing + len(output) + len(line) + len(closing) >= limit:
                break
            output.extend(line)
        output.extend(closing)
    if existing + len(output) < limit:
        with path.open("ab") as stream:
            stream.write(output)


def committed_settings(tree, path):
    if tree.committed:
        entry = git(tree.root, "ls-tree", "HEAD", "--", path)
        if not entry.stdout and not entry.returncode:
            return None
        if not entry.stdout.startswith(("100644 blob ", "100755 blob ")):
            raise ValueError(f"Expected a regular committed {path}")
        content = git(tree.root, "cat-file", "blob", f"HEAD:{path}").stdout
    else:
        content = tree.read(path)
        if content is None:
            return None
    data = json.loads(content.removeprefix("\ufeff"), object_pairs_hook=_object, parse_constant=_constant)
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return data


def check(root, repository, mode=None, *, summary=None, managed=None):
    """Use only the authorized settings, retaining explicit CLI mode for legacy standalone use."""
    started = time.monotonic()
    tree = Checkout(root, repository)
    if managed is None and tree.repository not in OWN_CI:
        managed = committed_settings(tree, CI)
    if managed is not None:
        path, profile = CI, "module"
        mode = managed.get("docs", "off")
        entries = managed.get("docsSuppressions", [])
    else:
        path = CALLER
        settings = committed_settings(tree, path) or {}
        profile = settings.get("profile", "module")
        mode = settings.get("mode", mode or "off")
        entries = settings.get("suppressions", [])
        if settings.keys() - {"mode", "profile", "suppressions"}:
            raise ValueError(f"Unknown settings in {path}")
    if mode not in ("warn", "fail", "off") or profile not in ("module", "hub", "org"):
        raise ValueError(f"Invalid documentation mode or profile in {path}")
    if mode == "off":
        return True

    records = []
    failures = 0

    def emit(file, line, rule, level, hint):
        nonlocal failures
        failures += level == "fail"
        record = json.dumps(dict(file=file, line=line, rule=rule, level=level, hint=hint))
        print(record)
        records.append(record)

    pins = tree.pins() if entries else set()
    allowed = set()
    if not isinstance(entries, list):
        emit(path, 1, "D-ENFORCEMENT", "fail", "Use an array of suppression entries.")
        entries = []
    for entry in entries:
        if valid_docs_suppression(entry) and entry["match"] in pins and tree.safe(entry["file"]):
            allowed.add((entry["file"], entry["match"]))
        else:
            emit(path, 1, "D-ENFORCEMENT", "fail", "Limit exceptions to reasoned D-PLANNING matches for exact action or gitlink pins.")
    suppressed = 0
    used = set()
    for file, line, rule, hint, blocking, match in inspect(tree, profile):
        if rule == "D-PLANNING" and (file, match) in allowed:
            suppressed += 1
            used.add((file, match))
        else:
            emit(file, line, rule, "fail" if blocking else "report", hint)
    for _ in sorted(allowed - used):
        emit(path, 1, "D-ENFORCEMENT", "fail", "Remove unmatched file and SHA exceptions.")
    headline = (f"README check ({mode}, {profile}): {len(records)} finding(s), "
                f"{failures} fail, {len(records)-failures} report, {suppressed} suppressed")
    print(f"{headline}, {time.monotonic()-started:.3f}s", file=sys.stderr)
    if summary:
        append_summary(summary, headline, records)
    return mode == "warn" or not failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--mode", choices=("off", "warn", "fail"))
    parser.add_argument("--summary", type=Path, default=os.environ.get("GITHUB_STEP_SUMMARY"))
    parser.add_argument("--repository", help="GitHub owner/name when origin does not identify the repository")
    args = parser.parse_args()
    if not args.root.is_dir():
        parser.error("--root must be an existing directory")
    repository = args.repository
    if not repository:
        origin = subprocess.run(["git", "-C", str(args.root), "config", "--local", "--get", "remote.origin.url"],
                                text=True, capture_output=True)
        match = ORIGIN.fullmatch(origin.stdout.strip())
        if not match:
            parser.error("provide --repository owner/name for this checkout")
        repository = match[1]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        parser.error("--repository must be a GitHub owner/name")
    try:
        return 0 if check(args.root, repository, args.mode, summary=args.summary) else 1
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
