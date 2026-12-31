"""Find skills in directories the caller names, and read their files without leaving the skill's folder.

:meth:`SkillLibrary.discover` looks only where it is told to: each directory is either one skill (it holds a
``SKILL.md``) or a folder of skills (its direct subfolders hold one). It never searches the working directory,
parent directories, or the home directory. A skill is made of plain files and folders: a symlink in it, or a skill
folder that is one, makes the skill invalid. Nothing in a skill is ever executed.

Every folder and file below a named directory is opened relative to its already open parent, without following
symlinks. Replacing a folder with a link while it is read therefore cannot lead a read anywhere else. This needs
``openat`` and ``O_NOFOLLOW`` (Linux and macOS); on other systems skills cannot be read from disk.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Final

from multi_bot_agentic.skills.format import (
    NAME_PATTERN,
    SkillDocument,
    SkillFormatError,
    has_control_characters,
    parse_skill_md,
)

SKILL_FILE: Final[str] = "SKILL.md"
# Published skills reach 115 KB in SKILL.md and 312 files (anthropics/skills and openai/skills, 2026-12-24).
MAX_FILE_BYTES: Final[int] = 128 * 1024
MAX_FILES_PER_SKILL: Final[int] = 500
MAX_FOLDER_DEPTH: Final[int] = 16
MAX_SKILLS: Final[int] = 100
MAX_REASON_CHARS: Final[int] = 500

TEXT: Final[str] = "text"
BINARY: Final[str] = "binary"
OVERSIZED: Final[str] = "oversized"

CONFINED_READS: Final[bool] = (
    os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.listdir in os.supports_fd
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
)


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
        folder: The skill's folder.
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
            items = _search(root)
            if all(isinstance(item, Path) for item in items):
                raise SkillError(f"no skills in {root}: neither it nor a direct subfolder holds a {SKILL_FILE}")
            for item in items:
                if isinstance(item, Path):
                    ignored.append(item)
                elif isinstance(item, InvalidSkill):
                    invalid.append(item)
                elif item.name in found:
                    earlier = shown_path(found[item.name].folder)
                    invalid.append(InvalidSkill(item.folder, f"skill {item.name!r} was already found in {earlier}"))
                else:
                    found[item.name] = item
            if len(found) > MAX_SKILLS:
                raise SkillError(_TOO_MANY_SKILLS)
        return cls(roots, dict(sorted(found.items())), tuple(invalid), tuple(ignored))

    def reread(self, name: str) -> Iterator[Skill | InvalidSkill]:
        """Read the copies of one skill as they are on disk now, one at a time, in the order of the directories."""

        for root in self.directories:
            try:
                items = _search(root, only=name)
            except SkillError:
                continue
            yield from (item for item in items if not isinstance(item, Path))

    def read_file(self, name: str, path: str, *, sha256: str | None = None) -> bytes:
        """Read one bundled file of a skill as it is on disk now.

        Args:
            name: Skill name.
            path: Path relative to the skill's folder.
            sha256: Digest of the wanted text, for when several directories hold the skill: the first copy that
                has it is returned. Without one, or when no copy has it, the first copy is.

        Raises:
            SkillError: If the name or path is not allowed, or the file is a symlink, is reached through one, is
                hidden, is not a regular file, or is too large.
            FileNotFoundError: If no directory holds the skill or the file.
            OSError: If it cannot be read.
        """

        if NAME_PATTERN.fullmatch(name) is None:
            raise SkillPathError(f"{json.dumps(name[:200])} is not a skill name")
        path = check_relative_path(path)
        first: bytes | None = None
        problem: Exception = FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
        for root in self.directories:
            try:
                with _open_skill(root, name) as folder:
                    data = _read_beneath(folder, path)
            except FileNotFoundError:
                continue
            except (SkillError, OSError) as error:
                problem = error if isinstance(problem, FileNotFoundError) else problem
                continue
            if sha256 is None or sha256_hex(data) == sha256:
                return data
            first = data if first is None else first
        if first is None:
            raise problem
        return first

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


def check_relative_path(path: str) -> str:
    """Return a requested file path in normal form (``references/style.md``).

    Raises:
        SkillPathError: If it names no file, is absolute, uses ``..`` or backslashes, or holds control characters.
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
    if not PurePosixPath(path).parts:
        raise SkillPathError(f"{shown} names no file")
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


_TOO_MANY_SKILLS: Final[str] = f"more than {MAX_SKILLS} skills found; name fewer directories"


def _search(root: Path, only: str | None = None) -> list[Skill | InvalidSkill | Path]:
    """Read the skills of one named directory, or just the one called ``only``.

    Returns:
        Each skill, each invalid skill, and the path of each other subfolder, in name order.

    Raises:
        SkillError: If the directory cannot be read or holds too many skills.
    """

    if not CONFINED_READS:
        raise SkillError("skills can only be read from disk on systems with openat and O_NOFOLLOW (Linux, macOS)")
    if not root.is_dir():
        raise SkillError(f"skills directory not found: {root}")
    items: list[Skill | InvalidSkill | Path] = []
    try:
        with _open_folder(root) as top:
            names = os.listdir(top)
            if _has_instructions(names):
                name = _given_name(root)
                return [_read_skill(top, name, root)] if only in {None, name} else []
            skills = 0
            for name in sorted(names):
                if name.startswith(".") or only not in {None, name} or not _is_folder(top, name):
                    continue
                item = _read_child(top, name, root / name)
                items.append(item)
                skills += not isinstance(item, Path)
                if skills > MAX_SKILLS:
                    raise SkillError(_TOO_MANY_SKILLS)
    except OSError as error:
        raise SkillError(f"cannot list skills directory {root}: {error.strerror or error}") from error
    return items


def _read_child(top: int, name: str, path: Path) -> Skill | InvalidSkill | Path:
    """Read one subfolder of an open skills directory; one without a ``SKILL.md`` is returned as its path."""

    try:
        if stat.S_ISLNK(os.stat(name, dir_fd=top, follow_symlinks=False).st_mode):
            # Only its file names are looked at, to tell a linked skill from any other linked folder.
            with _open_folder(name, parent=top, follow=True) as linked:
                if not _has_instructions(os.listdir(linked)):
                    return path
            return InvalidSkill(path, "the skill folder is a symlink; name the folder it points to with --skills")
        with _open_folder(name, parent=top) as folder:
            return _read_skill(folder, name, path) if _has_instructions(os.listdir(folder)) else path
    except (SkillError, OSError) as error:
        return InvalidSkill(path, _one_line(error))


def _read_skill(folder: int, name: str, path: Path) -> Skill | InvalidSkill:
    """Read and validate the skill in an open folder."""

    try:
        if SKILL_FILE not in os.listdir(folder):
            raise SkillError(f"the instructions file must be named exactly {SKILL_FILE}")
        raw, _ = _read_file(folder, SKILL_FILE, SKILL_FILE)
        if len(raw) > MAX_FILE_BYTES:
            raise SkillError(f"{SKILL_FILE} is larger than {MAX_FILE_BYTES} bytes")
        text = decode_text(raw)
        if text is None:
            raise SkillError(f"{SKILL_FILE} is not UTF-8 text")
        document = parse_skill_md(text, name)
        return Skill(document, path.resolve(), text, sha256_hex(raw), _bundled_files(folder))
    except (SkillError, SkillFormatError, OSError) as error:
        return InvalidSkill(path, _one_line(error))


def _bundled_files(folder: int) -> tuple[SkillFile, ...]:
    """Return the bundled files of an open skill folder in path order; hidden files and folders are left out.

    Raises:
        SkillError: If there are too many, or one is a symlink, is not a regular file, or has a name with
            control characters or one that ``read_skill_file`` would refuse.
    """

    found: list[SkillFile] = []
    entries = 0

    def visit(current: int, base: str, depth: int) -> None:
        nonlocal entries
        for name in os.listdir(current):
            path = f"{base}{name}"
            if name.startswith(".") or path == SKILL_FILE:
                continue
            entries += 1
            if entries > MAX_FILES_PER_SKILL:
                raise SkillError(f"the skill bundles more than {MAX_FILES_PER_SKILL} files and folders")
            if has_control_characters(path):
                raise SkillError(f"the file name {json.dumps(path)[:200]} contains control characters")
            if stat.S_ISDIR(os.stat(name, dir_fd=current, follow_symlinks=False).st_mode):
                if depth == MAX_FOLDER_DEPTH:
                    raise SkillError(f"the skill's folders are nested more than {MAX_FOLDER_DEPTH} deep")
                with _open_folder(name, parent=current) as inner:
                    visit(inner, f"{path}/", depth + 1)
                continue
            try:
                check_relative_path(path)
            except SkillPathError as error:
                raise SkillError(f"a bot could not ask for this file: {error}; rename it") from error
            data, size = _read_file(current, name, path)
            if len(data) > MAX_FILE_BYTES:
                found.append(SkillFile(path, size, OVERSIZED, None))
            else:
                kind = BINARY if decode_text(data) is None else TEXT
                found.append(SkillFile(path, len(data), kind, sha256_hex(data)))

    visit(folder, "", 0)
    return tuple(sorted(found, key=lambda item: item.path))


@contextmanager
def _open_skill(root: Path, name: str) -> Iterator[int]:
    """Open the folder of one skill in a named directory (or that directory itself, when it is the skill).

    Raises:
        SkillPathError: If the entry with the skill's name is a symlink: the skill is still there, but replaced.
        FileNotFoundError: If the directory holds no such skill. Like discovery, this skips an entry with the
            skill's name that is not a folder with a ``SKILL.md``.
    """

    missing = FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)
    with _open_folder(root) as top:
        if _has_instructions(os.listdir(top)):
            if _given_name(root) != name:
                raise missing
            yield top
            return
        mode = os.stat(name, dir_fd=top, follow_symlinks=False).st_mode
        if not stat.S_ISDIR(mode) and not stat.S_ISLNK(mode):
            raise missing
        with _open_folder(name, parent=top) as folder:
            if not _has_instructions(os.listdir(folder)):
                raise missing
            yield folder


@contextmanager
def _open_folder(path: Path | str, *, parent: int | None = None, follow: bool = False) -> Iterator[int]:
    """Open a folder; one below an open ``parent`` is refused when it is a symlink (unless ``follow``)."""

    linked = parent is None or follow
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | (0 if linked else os.O_NOFOLLOW), dir_fd=parent)
    except OSError as error:
        if not linked and error.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise SkillPathError(f"{path} is a symlink or not a folder") from error
        raise
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _read_beneath(folder: int, path: str) -> bytes:
    """Read a file below an open folder, opening one part of its path at a time."""

    *folders, name = PurePosixPath(path).parts
    if any(part.startswith(".") for part in (*folders, name)):
        raise SkillPathError(f"{path} is hidden or leaves the skill folder")
    with ExitStack() as opened:
        for part in folders:
            folder = opened.enter_context(_open_folder(part, parent=folder))
        data, _ = _read_file(folder, name, path)
    if len(data) > MAX_FILE_BYTES:
        raise SkillError(f"{path} is larger than {MAX_FILE_BYTES} bytes")
    return data


def _read_file(folder: int, name: str, path: str) -> tuple[bytes, int]:
    """Read a regular file directly in an open folder: at most one byte more than the limit, and its size.

    Args:
        folder: Descriptor of the open folder.
        name: File name in it.
        path: Path to show in an error.
    """

    mode = os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode
    if stat.S_ISLNK(mode):
        raise SkillPathError(f"{path} is a symlink; a skill may only hold plain files and folders")
    if not stat.S_ISREG(mode):
        raise SkillError(f"{path} is not a regular file")
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise SkillPathError(f"{path} is a symlink; a skill may only hold plain files and folders") from error
        raise
    with os.fdopen(descriptor, "rb") as stream:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            raise SkillError(f"{path} is not a regular file")
        return stream.read(MAX_FILE_BYTES + 1), status.st_size


def _is_folder(parent: int, name: str) -> bool:
    """Return whether an entry of an open folder is a folder or a symlink to one."""

    try:
        return stat.S_ISDIR(os.stat(name, dir_fd=parent).st_mode)
    except OSError:
        return False


def _has_instructions(names: Iterable[str]) -> bool:
    """Return whether a folder holds a ``SKILL.md`` in any capitalization (a wrong one is reported, not ignored)."""

    return any(name.lower() == SKILL_FILE.lower() for name in names)


def _given_name(root: Path) -> str:
    """Return a named directory's own name: the one the user sees, even when it is a symlink."""

    return root.resolve().name if root.name in {"", ".."} else root.name


def _one_line(error: Exception) -> str:
    """Return an error as one line."""

    if isinstance(error, OSError):
        name = Path(error.filename).name if isinstance(error.filename, str) else "the skill folder"
        return f"cannot read {shown_path(Path(name))}: {error.strerror or error}"
    return " ".join(str(error).split())[:MAX_REASON_CHARS]
