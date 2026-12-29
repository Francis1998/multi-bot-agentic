"""Parse and validate ``SKILL.md`` files of the open Agent Skills format (https://agentskills.io/specification).

A ``SKILL.md`` starts with YAML front matter between two ``---`` lines and continues with Markdown instructions.
The runtime has no YAML dependency, so :func:`parse_skill_md` reads only the subset the format needs: ``key: value``
lines with plain, single-quoted, or double-quoted values, ``|`` and ``>`` blocks, and one level of ``metadata``
entries. Anything else (lists, ``{}``/``[]`` collections, anchors, tags, duplicate keys) is an error that names the
line, never a guess.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final

MAX_NAME_CHARS: Final[int] = 64
MAX_DESCRIPTION_CHARS: Final[int] = 1024
MAX_COMPATIBILITY_CHARS: Final[int] = 500
MAX_ALLOWED_TOOLS: Final[int] = 100
FIELDS: Final[tuple[str, ...]] = ("name", "description", "license", "compatibility", "metadata", "allowed-tools")

NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_FIELD_LINE: Final[re.Pattern[str]] = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*):(?:[ \t]+(.*))?")
_METADATA_LINE: Final[re.Pattern[str]] = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_./-]*):(?:[ \t]+(.*))?")
_DOUBLE_QUOTED: Final[re.Pattern[str]] = re.compile(r'"((?:[^"\\]|\\.)*)"(?:[ \t]+#.*)?')
_SINGLE_QUOTED: Final[re.Pattern[str]] = re.compile(r"'((?:[^']|'')*)'(?:[ \t]+#.*)?")
_BLOCK: Final[re.Pattern[str]] = re.compile(r"([|>])[+-]?(?:[ \t]+#.*)?")
_COMMENT: Final[re.Pattern[str]] = re.compile(r"(?:^|[ \t])#.*")
# Format characters (category Cf) are not displayed: they hide text or change its direction where a human reviews it.
# Only the two joiners are allowed, because emoji and several scripts need them.
_JOINERS: Final[frozenset[str]] = frozenset("\u200c\u200d")
# Tag characters and extra variation selectors: a model can read text spelled in them.
_FIRST_TAG, _LAST_TAG = "\U000e0000", "\U000e0fff"
_NULLS: Final[frozenset[str]] = frozenset({"null", "Null", "NULL", "~"})


class SkillFormatError(ValueError):
    """Raised when a ``SKILL.md`` cannot be parsed or breaks a rule of the specification."""


@dataclass(frozen=True)
class SkillDocument:
    """A parsed and validated ``SKILL.md``.

    Attributes:
        name: Skill name.
        description: What the skill does and when to use it.
        body: Markdown instructions after the front matter.
        front_matter: Raw front matter text.
        license: License name or file, if declared.
        compatibility: Environment requirements, if declared.
        metadata: Extra string entries.
        allowed_tools: Tools the author declared (space-separated in the file). Shown only: they grant nothing.
    """

    name: str
    description: str
    body: str
    front_matter: str
    license: str | None = None
    compatibility: str | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)
    allowed_tools: tuple[str, ...] = ()

    @property
    def version(self) -> str | None:
        """Return ``metadata.version``, the format's conventional place for a version."""

        return self.metadata.get("version")


def parse_skill_md(text: str, folder: str) -> SkillDocument:
    """Parse a ``SKILL.md`` and check it against the specification.

    Args:
        text: File content.
        folder: Name of the skill's folder; the specification requires ``name`` to match it.

    Returns:
        The validated document.

    Raises:
        SkillFormatError: With every broken rule in one line.
    """

    front_matter, body = _split(text)
    fields = _parse_fields(front_matter)
    problems = _problems(fields, folder)
    if not problems and has_control_characters(front_matter, allowed="\n\t"):
        problems.append("a comment in the front matter contains control characters")
    if problems:
        raise SkillFormatError("; ".join(problems))
    metadata = fields.get("metadata")
    return SkillDocument(
        name=str(fields["name"]),
        description=str(fields["description"]),
        body=body,
        front_matter=front_matter,
        license=_text(fields.get("license")),
        compatibility=_text(fields.get("compatibility")),
        metadata=metadata if isinstance(metadata, dict) else {},
        allowed_tools=tuple((_text(fields.get("allowed-tools")) or "").split()),
    )


def has_control_characters(text: str, *, allowed: str = "") -> bool:
    """Return whether ``text`` holds control, text-direction, or invisible characters that could disguise it."""

    return any(
        char not in allowed
        and (
            (unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} and char not in _JOINERS)
            or _FIRST_TAG <= char <= _LAST_TAG
        )
        for char in text
    )


def _split(text: str) -> tuple[str, str]:
    """Return the front matter and the body."""

    # A byte order mark at the start is part of the encoding, not of the text.
    lines = text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n")
    if lines[0].rstrip() != "---":
        raise SkillFormatError("SKILL.md must start with a '---' line (YAML front matter)")
    for number, line in enumerate(lines[1:], start=1):
        if line.rstrip() == "---":
            return "\n".join(lines[1:number]), "\n".join(lines[number + 1 :]).strip()
    raise SkillFormatError("the front matter is not closed with a '---' line")


def _parse_fields(front_matter: str) -> dict[str, str | dict[str, str]]:
    """Parse the front matter into its top-level fields."""

    lines = front_matter.split("\n")
    fields: dict[str, str | dict[str, str]] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        # Line 1 of the file is the opening '---'.
        number = index + 2
        index += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        matched = _FIELD_LINE.fullmatch(line.rstrip())
        if matched is None:
            raise SkillFormatError(_unsupported(line, number))
        key, value = matched.group(1), (matched.group(2) or "").strip()
        if key in fields:
            raise SkillFormatError(f"line {number}: field {key!r} appears twice")
        start = index
        while index < len(lines) and (not lines[index].strip() or lines[index][0] in " \t"):
            index += 1
        nested = lines[start:index]
        if key == "metadata":
            if _COMMENT.sub("", value).strip():
                raise SkillFormatError(f"line {number}: metadata must be indented 'key: value' lines")
            fields[key] = _parse_metadata(nested, start + 2)
        else:
            fields[key] = _parse_value(value, nested, number)
    return fields


def _parse_metadata(lines: list[str], first: int) -> dict[str, str]:
    """Parse the indented ``key: value`` lines under ``metadata``."""

    entries: dict[str, str] = {}
    indent: str | None = None
    for number, line in enumerate(lines, start=first):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        found = line[: len(line) - len(line.lstrip())]
        if "\t" in found:
            raise SkillFormatError(f"line {number}: tabs cannot indent YAML")
        indent = found if indent is None else indent
        if found != indent:
            raise SkillFormatError(
                f"line {number}: metadata values must be single-line strings (one level, same indent)"
            )
        matched = _METADATA_LINE.fullmatch(line.strip())
        if matched is None:
            raise SkillFormatError(_unsupported(line, number))
        key = matched.group(1)
        if key in entries:
            raise SkillFormatError(f"line {number}: metadata key {key!r} appears twice")
        entries[key] = _parse_value((matched.group(2) or "").strip(), [], number)
    return entries


def _parse_value(value: str, nested: list[str], number: int) -> str:
    """Parse one string value and the indented lines that continue it."""

    block = _BLOCK.fullmatch(value)
    if block is not None:
        return _parse_block(nested, folded=block.group(1) == ">", first=number + 1)
    continued = [line for line in nested if line.strip() and not line.lstrip().startswith("#")]
    if value[:1] in {'"', "'"}:
        quoted = (_DOUBLE_QUOTED if value[0] == '"' else _SINGLE_QUOTED).fullmatch(value)
        if quoted is None or continued:
            raise SkillFormatError(f"line {number}: a quoted value must close on the same line")
        if value[0] == "'":
            return quoted.group(1).replace("''", "'")
        try:
            decoded = str(json.loads(f'"{quoted.group(1)}"', strict=False))
        except json.JSONDecodeError as error:
            raise SkillFormatError(f"line {number}: unsupported escape in a double-quoted value") from error
        return decoded
    parts: list[str] = []
    commented = interrupted = False
    for offset, line in enumerate([value, *nested]):
        part = _plain(line.strip(), number + offset)
        if part and commented:
            raise SkillFormatError(f"line {number + offset}: a comment ends the value; quote it or use '|'")
        if part and interrupted:
            raise SkillFormatError(f"line {number + offset}: a value with blank lines in it must use '|' or '>'")
        if part:
            parts.append(part)
        # Blank lines and comments count only between two lines of text.
        commented = commented or (bool(parts) and _COMMENT.search(line) is not None)
        interrupted = interrupted or (bool(parts) and not line.strip())
    plain = " ".join(parts)
    if plain in _NULLS:
        raise SkillFormatError(f"line {number}: {plain} means 'no value' in YAML; quote it if it is text")
    return plain


def _plain(value: str, number: int) -> str:
    """Return an unquoted value, refusing everything YAML would read as something other than this text."""

    if value[:1] in set("[]{},&*!|>%@`\"'") or value in {"-", "?"} or value.startswith(("- ", "? ")):
        raise SkillFormatError(_unsupported(value, number))
    text = _COMMENT.sub("", value).rstrip()
    if ": " in text or ":\t" in text or text.endswith(":"):
        raise SkillFormatError(f"line {number}: a value with ': ' in it must be quoted")
    return text


def _parse_block(lines: list[str], *, folded: bool, first: int) -> str:
    """Parse a ``|`` (keep line breaks) or ``>`` (fold them into spaces) block."""

    indent: int | None = None
    content: list[str] = []
    for number, line in enumerate(lines, start=first):
        if not line.strip():
            content.append("")
            continue
        found = len(line) - len(line.lstrip(" "))
        if line[found] == "\t":
            raise SkillFormatError(f"line {number}: tabs cannot indent YAML")
        indent = found if indent is None else indent
        if found < indent:
            raise SkillFormatError(f"line {number}: this line is indented less than the block it belongs to")
        if folded and found > indent:
            raise SkillFormatError(f"line {number}: deeper indentation inside a '>' block is not supported; use '|'")
        content.append(line[indent:].rstrip())
    if not folded:
        return "\n".join(content).strip()
    paragraphs = re.split(r"\n{2,}", "\n".join(content).strip())
    return "\n".join(paragraph.replace("\n", " ") for paragraph in paragraphs)


def _unsupported(line: str, number: int) -> str:
    """Explain why a line is not in the supported YAML subset."""

    text = line.strip()
    if text == "-" or text.startswith("- "):
        return f"line {number}: YAML lists are not supported (write allowed-tools as one space-separated string)"
    if line[:1] in {" ", "\t"}:
        return f"line {number}: expected an indented 'key: value' line"
    if text[:1] in set("[]{},&*!|>%@`\"'?"):
        return f"line {number}: unsupported YAML starting with {text[0]!r}; quote the value if it is text"
    return f"line {number}: expected a 'key: value' line"


def _problems(fields: Mapping[str, str | dict[str, str]], folder: str) -> list[str]:
    """Return every rule of the specification the fields break."""

    problems = []
    unknown = sorted(set(fields) - set(FIELDS))
    if unknown:
        problems.append(f"unknown field(s) {', '.join(unknown)} (put extra data under metadata)")
    name = fields.get("name")
    if not name:
        problems.append("name is required")
    elif not isinstance(name, str) or NAME_PATTERN.fullmatch(name) is None:
        problems.append(
            f"name {json.dumps(name, ensure_ascii=True)[:80]} may only use lowercase letters a-z, digits, "
            "and single hyphens between them"
        )
    elif len(name) > MAX_NAME_CHARS:
        problems.append(f"name has {len(name)} characters (limit {MAX_NAME_CHARS})")
    elif name != folder:
        problems.append(f"name {name!r} must match its folder name {folder!r}")
    description = fields.get("description")
    if not isinstance(description, str) or not description.strip():
        problems.append("description is required")
    elif len(description) > MAX_DESCRIPTION_CHARS:
        problems.append(f"description has {len(description)} characters (limit {MAX_DESCRIPTION_CHARS})")
    if "compatibility" in fields and not 1 <= len(fields["compatibility"]) <= MAX_COMPATIBILITY_CHARS:
        problems.append(
            f"compatibility has {len(fields['compatibility'])} characters (allowed 1-{MAX_COMPATIBILITY_CHARS})"
        )
    declared = len((_text(fields.get("allowed-tools")) or "").split())
    if declared > MAX_ALLOWED_TOOLS:
        problems.append(f"allowed-tools names {declared} tools (limit {MAX_ALLOWED_TOOLS})")
    for key, value in fields.items():
        texts = value.values() if isinstance(value, dict) else (value,)
        # A metadata value such as the version is printed inside a line, so it may not hold line breaks.
        if any(has_control_characters(text, allowed="" if key == "metadata" else "\n\t") for text in texts):
            problems.append(f"{key} contains control characters")
    return problems


def _text(value: str | dict[str, str] | None) -> str | None:
    """Return a non-empty string field, or ``None``."""

    return value if isinstance(value, str) and value else None
