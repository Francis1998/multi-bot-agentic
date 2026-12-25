"""Find skills in directories the caller names, and read their files without leaving the skill's folder.

:meth:`SkillLibrary.discover` looks only where it is told to: each directory is either one skill (it holds a
``SKILL.md``) or a folder of skills (its direct subfolders hold one). It never searches the working directory,
parent directories, or the home directory. Every ``SKILL.md`` is read once, at discovery; bundled files are hashed
then and read again only when a bot asks for one, and nothing in a skill is ever executed.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Final

from multi_bot_agentic.skills.format import SkillDocument, SkillFormatError, has_control_characters, parse_skill_md

SKILL_FILE: Final[str] = "SKILL.md"
# Published skills reach 115 KB in SKILL.md and 312 files (anthropics/skills and openai/skills, 2026-12-24).
MAX_FILE_BYTES: Final[int] = 128 * 1024
MAX_FILES_PER_SKILL: Final[int] = 500
MAX_SKILLS: Final[int] = 100

TEXT: Final[str] = "text"
BINARY: Final[str] = "binary"
OVERSIZED: Final[str] = "oversized"


class SkillError(ValueError):
    """Raised when a skill, a skill directory, or a skill file cannot be used."""


class SkillPathError(SkillError):
    """Raised when a requested path is not a plain relative path inside the skill's folder."""


@dataclass(frozen=True)
class SkillFile:
    """One bundled file of a skill, as found at discovery.

    Attributes:
        path: Path relative to the skill's folder, with ``/`` separators.
        size: Size in bytes.
        kind: ``text`` (can be read by a bot), ``binary``, or ``oversized``.
        sha256: SHA-256 of the content (``None`` for an oversized file, which is never read).
    """

    path: str
    size: int
    kind: str
    sha256: str | None

    def to_dict(self) -> dict[str, Any]:
        """Return the file as recorded in the event log."""

        return {"path": self.path, "bytes": self.size, "kind": self.kind, "sha256": self.sha256}

    @classmethod
    def from_dict(cls, value: Any) -> SkillFile | None:
        """Rebuild a recorded file, or return ``None`` for a malformed record."""

        if not isinstance(value, dict):
            return None
        path, size, kind, sha256 = (value.get(name) for name in ("path", "bytes", "kind", "sha256"))
        if not isinstance(path, str) or not isinstance(size, int) or not isinstance(kind, str):
            return None
        return cls(path, size, kind, sha256 if isinstance(sha256, str) else None)


@dataclass(frozen=True)
class Skill:
    """A valid skill: its document, where it lives, and its bundled files.

    Attributes:
        document: Parsed ``SKILL.md``.
        folder: The skill's folder (symlinks resolved).
        text: The exact text of ``SKILL.md``.
        sha256: SHA-256 of the bytes of ``SKILL.md`` (what ``shasum -a 256 SKILL.md`` prints).
        files: Bundled files, sorted by path.
    """

    document: SkillDocument
    folder: Path
    text: str
    sha256: str
    files: tuple[SkillFile, ...] = ()

    @property
    def name(self) -> str:
        """Return the skill's name."""

        return self.document.name

    @property
    def files_sha256(self) -> str:
        """Return one digest over the path, size, and content digest of every bundled file."""

        return files_digest(self.files)


@dataclass(frozen=True)
class InvalidSkill:
    """A folder that holds a ``SKILL.md`` but is not a usable skill.

    Attributes:
        folder: The folder.
        reason: Why, in one line.
    """

    folder: Path
    reason: str

    def __str__(self) -> str:
        """Return the folder and the reason in one line."""

        return f"{shown_path(self.folder)}: {self.reason}"


@dataclass(frozen=True)
class SkillLibrary:
    """The skills found in a list of directories.

    Attributes:
        directories: The directories searched, as given.
        skills: Valid skills by name, in name order.
        invalid: Folders that hold a ``SKILL.md`` but are not valid skills.
        ignored: Subfolders without a ``SKILL.md`` (not skills).
    """

    directories: tuple[Path, ...]
    skills: dict[str, Skill] = field(default_factory=dict)
    invalid: tuple[InvalidSkill, ...] = ()
    ignored: tuple[Path, ...] = ()

    @classmethod
    def discover(cls, directories: Iterable[Path | str]) -> SkillLibrary:
        """Find and validate the skills in ``directories``; nothing else is searched.

        Args:
            directories: Skill folders, or folders whose direct subfolders are skills.

        Returns:
            The library, with every invalid skill and its reason. A name found twice is invalid: a later
            directory never replaces a skill of an earlier one.

        Raises:
            SkillError: If a directory does not exist, is not a directory, cannot be listed, or holds no skill.
        """

        roots = tuple(Path(directory) for directory in directories)
        if not roots:
            raise SkillError("name at least one skills directory")
        found: dict[str, Skill] = {}
        invalid: list[InvalidSkill] = []
        ignored: list[Path] = []
        for root in roots:
            candidates, skipped = _candidates(root)
            if not candidates:
                raise SkillError(f"no skills in {root}: neither it nor a direct subfolder holds a {SKILL_FILE}")
            ignored += skipped
            for folder, boundary in candidates:
                try:
                    skill = load_skill_folder(folder, boundary=boundary)
                except (SkillError, SkillFormatError, OSError) as error:
                    invalid.append(InvalidSkill(folder, _one_line(error)))
                    continue
                earlier = found.get(skill.name)
                if earlier is not None:
                    invalid.append(InvalidSkill(folder, f"skill {skill.name!r} was already found in {earlier.folder}"))
                    continue
                found[skill.name] = skill
        if len(found) > MAX_SKILLS:
            raise SkillError(f"{len(found)} skills found (limit {MAX_SKILLS}); name fewer directories")
        return cls(roots, dict(sorted(found.items())), tuple(invalid), tuple(ignored))

    def require_valid(self) -> SkillLibrary:
        """Return this library, or raise when any skill in it is invalid.

        Raises:
            SkillError: With one line per invalid skill.
        """

        if self.invalid:
            count = len(self.invalid)
            lines = "\n".join(f"  {item}" for item in self.invalid)
            raise SkillError(f"{count} invalid skill{'' if count == 1 else 's'}:\n{lines}")
        return self


def load_skill_folder(folder: Path, *, boundary: Path | None = None) -> Skill:
    """Read and validate one skill folder.

    Args:
        folder: Folder that holds a ``SKILL.md``.
        boundary: Directory the folder must stay inside once symlinks are resolved (``None``: no limit).

    Returns:
        The skill.

    Raises:
        SkillFormatError: If ``SKILL.md`` breaks the format.
        SkillError: If a file is too large, not text, or a symlink that leaves the folder.
        OSError: If a file cannot be read.
    """

    resolved = folder.resolve(strict=True)
    if boundary is not None and not resolved.is_relative_to(boundary.resolve(strict=True)):
        raise SkillError("the skill folder is a symlink that leaves the skills directory")
    if SKILL_FILE not in os.listdir(resolved):
        raise SkillError(f"the instructions file must be named exactly {SKILL_FILE}")
    raw = read_inside(resolved, SKILL_FILE)
    text = _decode(raw, SKILL_FILE)
    # The name given by the caller, not a symlink target: that is the folder a user sees.
    document = parse_skill_md(text, resolved.name if folder.name in {"", ".."} else folder.name)
    return Skill(document, resolved, text, sha256_hex(raw), tuple(_bundled_files(resolved)))


def read_inside(folder: Path, path: str) -> bytes:
    """Read a regular file of at most :data:`MAX_FILE_BYTES` that lies inside ``folder``.

    The path is resolved first, so a symlink (or a parent that is one) cannot lead outside, and the resolved
    file is opened without following a link put there in between.

    Raises:
        SkillPathError: If the file lies outside the folder.
        SkillError: If it is not a regular file or is too large.
        OSError: If it does not exist or cannot be read.
    """

    root = folder.resolve(strict=True)
    target = (root / path).resolve(strict=True)
    if not target.is_relative_to(root):
        raise SkillPathError(f"{path} is a symlink that leaves the skill folder")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(target, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise SkillError(f"{path} is not a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(data) > MAX_FILE_BYTES:
        raise SkillError(f"{path} is larger than {MAX_FILE_BYTES} bytes")
    return data


def check_relative_path(path: str) -> str:
    """Return a requested file path in normal form (``references/style.md``).

    Raises:
        SkillPathError: If it is empty, absolute, uses ``..`` or backslashes, or holds control characters.
    """

    if not path.strip():
        raise SkillPathError("the path is empty")
    shown = json.dumps(path[:200])
    if has_control_characters(path):
        raise SkillPathError(f"{shown} contains control characters")
    if path.startswith(("/", "~")) or PureWindowsPath(path).drive or PureWindowsPath(path).root:
        raise SkillPathError(f"{shown} is not relative to the skill folder")
    if "\\" in path:
        raise SkillPathError(f"{shown} uses backslashes; separate folders with '/'")
    if ".." in PurePosixPath(path).parts:
        raise SkillPathError(f"{shown} leaves the skill folder")
    return PurePosixPath(path).as_posix()


def shown_path(path: Path) -> str:
    """Return a path for a message, quoted when its name could break or disguise the line it is printed on."""

    text = str(path)
    return json.dumps(text) if has_control_characters(text) else text


def sha256_hex(data: bytes) -> str:
    """Return the SHA-256 of ``data`` as hexadecimal text."""

    return hashlib.sha256(data).hexdigest()


def files_digest(files: Sequence[SkillFile]) -> str:
    """Return one digest over a skill's bundled files."""

    canonical = json.dumps([item.to_dict() for item in files], sort_keys=True, separators=(",", ":"))
    return sha256_hex(canonical.encode("utf-8"))


def decode_text(data: bytes) -> str | None:
    """Return ``data`` as text, or ``None`` when it is binary (a NUL byte or invalid UTF-8)."""

    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _decode(data: bytes, path: str) -> str:
    """Return ``data`` as text or refuse it."""

    text = decode_text(data)
    if text is None:
        raise SkillError(f"{path} is not UTF-8 text")
    return text


def _candidates(root: Path) -> tuple[list[tuple[Path, Path | None]], list[Path]]:
    """Return the skill folders of one given directory (with the directory they must stay in) and other subfolders."""

    if not root.is_dir():
        raise SkillError(f"skills directory not found: {root}")
    try:
        if _instructions_file(root):
            return [(root, None)], []
        children = sorted(child for child in root.iterdir() if child.is_dir() and not child.name.startswith("."))
        found = [child for child in children if _instructions_file(child)]
    except OSError as error:
        raise SkillError(f"cannot list skills directory {root}: {error.strerror or error}") from error
    return [(child, root) for child in found], [child for child in children if child not in found]


def _instructions_file(folder: Path) -> bool:
    """Return whether ``folder`` holds a ``SKILL.md`` in any capitalization (a wrong one is reported, not ignored)."""

    return any(name.lower() == SKILL_FILE.lower() for name in os.listdir(folder))


def _bundled_files(folder: Path) -> Iterator[SkillFile]:
    """Yield the bundled files in path order; hidden files and folders are left out.

    Raises:
        SkillError: If there are too many files, or one is a symlink that leaves the folder, is not a regular
            file, or has a name with control characters.
    """

    paths: list[str] = []
    for current, folders, names in os.walk(folder, onerror=_raise):
        folders[:] = sorted(name for name in folders if not name.startswith("."))
        base = Path(current)
        for name in [*(item for item in folders if (base / item).is_symlink()), *names]:
            path = (base / name).relative_to(folder).as_posix()
            if name.startswith(".") or path == SKILL_FILE:
                continue
            if has_control_characters(path):
                raise SkillError(f"the file name {json.dumps(path)[:200]} contains control characters")
            target = (base / name).resolve()
            if not target.is_relative_to(folder):
                raise SkillError(f"{path} is a symlink that leaves the skill folder")
            if not target.is_dir():
                paths.append(path)
        if len(paths) > MAX_FILES_PER_SKILL:
            raise SkillError(f"the skill bundles more than {MAX_FILES_PER_SKILL} files")
    for path in sorted(paths):
        size = (folder / path).stat().st_size
        if size > MAX_FILE_BYTES:
            yield SkillFile(path, size, OVERSIZED, None)
            continue
        data = read_inside(folder, path)
        yield SkillFile(path, len(data), BINARY if decode_text(data) is None else TEXT, sha256_hex(data))


def _raise(error: OSError) -> None:
    raise error


def _one_line(error: Exception) -> str:
    """Return an error as one line."""

    if isinstance(error, OSError):
        name = Path(str(error.filename)).name if error.filename else "the skill folder"
        return f"cannot read {name}: {error.strerror or error}"
    return " ".join(str(error).split())
