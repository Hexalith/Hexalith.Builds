"""Line-preserving Markdown scanning for the offline documentation checks."""
from collections.abc import Iterator
from dataclasses import dataclass
import html
import re
import sys

sys.dont_write_bytecode = True

HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?)(?:[ \t]+#+[ \t]*)?)?$")
INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
HTML_OPEN_RE = re.compile(INLINE_CODE_RE.pattern + r"|<!--|<pre(?=\s|>|$)", re.I)
# A backtick fence cannot contain backticks in its info string (including a
# closing delimiter on the same line). Tilde fences allow backticks.
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}(?!`)(?=[^`]*$)|~{3,})(.*)$")
PROMPT_PREFIX = "You are running a Hexalith quickstart."
PROMPT_LABEL_RE = re.compile(r"\b(?<!command )(?<!hidden )prompts?\b", re.IGNORECASE)


@dataclass(frozen=True)
class Heading:
    line: int
    level: int
    title: str


@dataclass(frozen=True)
class VisibleLine:
    line: int
    text: str
    sections: tuple[str, ...]
    heading: Heading | None = None
    raw_pre: bool = False


@dataclass(frozen=True)
class FencedBlock:
    line: int
    end_line: int
    raw_info: str
    content: str
    closed: bool
    sections: tuple[str, ...]
    previous_prose: str
    previous_language: str

    @property
    def language(self) -> str:
        return self.raw_info.split()[0].casefold() if self.raw_info else ""

    @property
    def first_nonempty(self) -> str:
        return next((line.strip() for line in self.content.splitlines() if line.strip()), "")


def is_prompt(block: FencedBlock) -> bool:
    """Recognize candidate prompts independently of language and opening validity."""
    if block.language == "prompt" or block.first_nonempty.startswith(PROMPT_PREFIX):
        return True
    in_quickstart = "quickstart" in block.sections
    if in_quickstart and (PROMPT_PREFIX in block.content or block.first_nonempty.startswith("You are running ")):
        return True
    # Prose about the following prompt can intervene before expected output.
    if block.language == "text" and block.previous_language == "csharp":
        return False
    if block.sections and PROMPT_LABEL_RE.search(block.sections[-1]):
        return True
    if re.search(r"\b(?:paste|copy) (?:this |the |the following )?prompt\b", block.previous_prose, re.I):
        return True
    return in_quickstart and (
        "stop at the first failed step" in block.content.casefold()
        or (block.language != "csharp" and bool(PROMPT_LABEL_RE.search(block.previous_prose)))
    )


def scan_markdown(markdown: str) -> Iterator[VisibleLine | FencedBlock]:
    """Yield visible prose and whole fences with one-based source locations."""
    lines = enumerate(markdown.splitlines(), 1)
    headings: list[Heading] = []
    sections: tuple[str, ...] = ()
    previous_prose = previous_language = ""
    closing = None
    for lineno, line in lines:
        opening = FENCE_OPEN_RE.match(line) if not closing else None
        if opening:
            marker, info = opening.groups()
            end_pattern = re.compile(rf" {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*")
            content = []
            end = lineno
            closed = False
            for end, body in lines:
                if end_pattern.fullmatch(body):
                    closed = True
                    break
                content.append(body)
            block = FencedBlock(lineno, end, info.strip(), "\n".join(content), closed,
                                sections, previous_prose, previous_language)
            yield block
            previous_language = block.language
            previous_prose = ""
            continue

        visible = ""
        raw_pre = False
        while line:
            marker = re.search(closing, line, re.I) if closing else HTML_OPEN_RE.search(line)
            if not marker:
                if not closing:
                    visible += line
                break
            if closing:
                closing = None
            elif marker[0].startswith("`"):
                visible += line[:marker.end()]
            else:
                visible += line[:marker.start()] + " "
                raw_pre |= marker[0] != "<!--"
                closing = r"--!?>" if marker[0] == "<!--" else r"</pre\s*>"
            line = line[marker.end():]

        heading = None
        if match := HEADING_RE.match(visible):
            heading = Heading(lineno, len(match[1]), (match[2] or "").strip())
            while headings and headings[-1].level >= heading.level:
                headings.pop()
            headings.append(heading)
            sections = tuple(" ".join(h.title.casefold().split()) for h in headings)
            previous_prose = previous_language = ""
        elif visible.strip():
            previous_prose = " ".join(visible.split())
        yield VisibleLine(lineno, visible, sections, heading, raw_pre)


def visible_lines_from_items(items) -> Iterator[str]:
    """Keep original line numbers while hiding comments, pre blocks and fences."""
    for item in items:
        if isinstance(item, FencedBlock):
            for _ in range(item.line, item.end_line + 1):
                yield ""
        else:
            yield item.text


def visible_lines(markdown: str) -> Iterator[str]:
    """Keep original line numbers while hiding comments, pre blocks and fences."""
    yield from visible_lines_from_items(scan_markdown(markdown))


MARKDOWN_LINK_RE = re.compile(r"(?<![\\])(!?)\[([^\[\]\n]*(?:\[[^\[\]\n]*\][^\[\]\n]*)*)\]\(([^)\n]+)\)")
NESTED_IMAGE_RE = re.compile(r"(?<![\\])!\[[^\[\]\n]*\]\(([^)\n]+)\)")
REF_DEF_RE = re.compile(r"^ {0,3}\[([^\]]+)\]:[ \t]*<?([^\s>]+)>?")
AUTOLINK_RE = re.compile(r"<(https?://[^>\s]+)>")
ENTITY_RE = re.compile(r"&(?:#[xX][0-9a-fA-F]+|#\d+|[A-Za-z][A-Za-z0-9]+);")
HTML_ATTRIBUTES = r"""(?:[^>"']|"[^"]*"|'[^']*')*"""
HTML_TAG_RE = re.compile(rf"<(a|img)\b({HTML_ATTRIBUTES})>", re.I)
HTML_ATTRIBUTE_RE = re.compile(r"""\s+([^\s=/>]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")


def strip_inline_code(line: str) -> str:
    return INLINE_CODE_RE.sub(" ", line)


def decode_entities(text: str) -> str:
    """Only decode complete references, keeping bare ampersands in filenames."""
    def decode(match: re.Match[str]) -> str:
        value = match[0]
        if value.startswith("&#"):
            return html.unescape(value)
        return html.entities.html5.get(value[1:], value)

    return ENTITY_RE.sub(decode, text)


def html_tags(line: str):
    """Consume each quoted value in full, including attribute-like title text."""
    for tag in HTML_TAG_RE.finditer(line):
        attrs = {}
        for match in HTML_ATTRIBUTE_RE.finditer(tag[2]):
            value = next(value for value in match.groups()[1:] if value is not None)
            attrs.setdefault(match[1].lower(), decode_entities(value.strip()))
        yield tag, tag[1].lower(), attrs


def clean_link_destination(raw: str) -> str:
    target = raw.strip()
    if target.startswith("<") and ">" in target:
        return decode_entities(target[1:target.index(">")].strip())
    parts = target.split(None, 1)
    return decode_entities(parts[0]) if parts else ""


def extract_links_from_items(items):
    """Yield (line_no, raw_url, is_image) from pre-scanned Markdown items."""
    lines = list(visible_lines_from_items(items))
    image_refs = {(match[2] or match[1]).casefold() for text in lines
                  for match in re.finditer(r"(?<![\\])!\[([^\]]*)\]\[([^\]]*)\]", strip_inline_code(text))}
    for lineno, line in enumerate(lines, 1):
        if not line or line.startswith(("    ", "\t")):
            continue
        cleaned = strip_inline_code(line)
        ref_match = REF_DEF_RE.match(cleaned)
        if ref_match:
            dest = clean_link_destination(ref_match.group(2))
            if dest:
                yield lineno, dest, ref_match[1].casefold() in image_refs
            continue
        link_spans: list[tuple[int, int]] = []
        for match in MARKDOWN_LINK_RE.finditer(cleaned):
            link_spans.append((match.start(), match.end()))
            is_image = bool(match.group(1))
            if not is_image:
                for nested in NESTED_IMAGE_RE.finditer(match.group(2)):
                    nested_dest = clean_link_destination(nested.group(1))
                    if nested_dest:
                        yield lineno, nested_dest, True
            dest = clean_link_destination(match.group(3))
            if dest:
                yield lineno, dest, is_image
        for match in AUTOLINK_RE.finditer(cleaned):
            if any(match.start() < end and match.end() > start for start, end in link_spans):
                continue
            yield lineno, decode_entities(match.group(1)), False
        for _, name, attrs in html_tags(cleaned):
            target = attrs.get("src" if name == "img" else "href")
            if target:
                yield lineno, target, name == "img"


def extract_links(markdown: str):
    """Yield (line_no, raw_url, is_image) from visible Markdown outside code blocks."""
    yield from extract_links_from_items(scan_markdown(markdown))


def slugify_heading(text: str) -> str:
    """Compute a GitHub-compatible heading slug."""
    cleaned = re.sub(r"<[^>]+>", "", text)
    cleaned = decode_entities(cleaned)
    cleaned = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\[[^\]]*\]", r"\1", cleaned)
    cleaned = re.sub(r"`([^`]*)`", r"\1", cleaned)
    cleaned = re.sub(r"(\*\*|\*|~~)", "", cleaned)
    cleaned = re.sub(r"(?<!\w)_|_(?!\w)", "", cleaned)
    cleaned = cleaned.strip().lower()
    cleaned = re.sub(r"[^\w -]", "", cleaned)
    return cleaned.replace(" ", "-")


def heading_slugs_from_items(items) -> set[str]:
    """Return all GitHub heading slugs and explicit HTML anchors from scanned items."""
    slugs: set[str] = set()
    counts: dict[str, int] = {}
    for item in items:
        if isinstance(item, FencedBlock):
            continue
        for _, name, attrs in html_tags(item.text):
            if name == "a":
                slugs.update(attrs[key].lower() for key in ("id", "name") if attrs.get(key))
        if not item.heading:
            continue
        base = slugify_heading(item.heading.title)
        if not base:
            continue
        if base not in counts and base not in slugs:
            counts[base] = 0
            slugs.add(base)
        else:
            index = counts.get(base, 0) + 1
            candidate = f"{base}-{index}"
            while candidate in slugs:
                index += 1
                candidate = f"{base}-{index}"
            counts[base] = index
            slugs.add(candidate)
    return slugs


def heading_slugs(markdown: str) -> set[str]:
    """Return all GitHub heading slugs and explicit HTML anchors in Markdown."""
    return heading_slugs_from_items(scan_markdown(markdown))
