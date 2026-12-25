"""Agent Skills: the SKILL.md format, discovery, and safe file reads."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from multi_bot_agentic.skills import (
    MAX_FILE_BYTES,
    MAX_FILES_PER_SKILL,
    SkillError,
    SkillFormatError,
    SkillLibrary,
    SkillToolkit,
    parse_skill_md,
)

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "skills"


def _skill(root: Path, name: str = "notes", *, front: str | None = None, body: str = "Do the work.") -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    front = front if front is not None else f"name: {name}\ndescription: Takes notes. Use for notes."
    (folder / "SKILL.md").write_text(f"---\n{front}\n---\n\n{body}\n", encoding="utf-8")
    return folder


def _reason(root: Path) -> str:
    (item,) = SkillLibrary.discover([root]).invalid
    assert "\n" not in item.reason
    return item.reason


@pytest.mark.parametrize(
    ("front", "description"),
    [
        ("description: Plain text  # a comment", "Plain text"),
        ("description: 'It''s: quoted'", "It's: quoted"),
        ('description: "Tab\\tand \\u00e9: ok"', "Tab\tand é: ok"),
        ("description: >-\n  Folded into\n  one line.", "Folded into one line."),
        ("description: |\n  Keeps\n    its: lines", "Keeps\n  its: lines"),
        ("description:\n  Wrapped by\n  a formatter", "Wrapped by a formatter"),
    ],
)
def test_supported_front_matter_values(front: str, description: str) -> None:
    text = f"---\r\nname: notes\n# comment\n{front}\nmetadata:\n  version: 1.0\n  a.b/c: 'x'\n---\nBody\n---\nmore"
    document = parse_skill_md(text, "notes")
    assert document.description == description
    assert (document.version, document.metadata["a.b/c"]) == ("1.0", "x")
    assert document.body == "Body\n---\nmore"


@pytest.mark.parametrize(
    ("front", "reason"),
    [
        ("description: x", "name is required"),
        ("name: notes", "description is required"),
        ("name: notes\ndescription: ''", "description is required"),
        ("name: Notes\ndescription: x", "lowercase"),
        ("name: my--notes\ndescription: x", "single hyphens"),
        ("name: -notes\ndescription: x", "single hyphens"),
        ("name: other\ndescription: x", "must match its folder name 'notes'"),
        (f"name: {'n' * 65}\ndescription: x", "65 characters (limit 64)"),
        (f"name: notes\ndescription: {'d' * 1025}", "1025 characters (limit 1024)"),
        (f"name: notes\ndescription: x\ncompatibility: {'c' * 501}", "501 characters"),
        ("name: notes\ndescription: x\nmodel: big", "unknown field(s) model"),
        ("name: notes\ndescription: Use when: asked", "line 3: a value with ': ' in it must be quoted"),
        ("name: notes\nname: notes\ndescription: x", "line 3: field 'name' appears twice"),
        ("name: notes\ndescription: x\nallowed-tools:\n  - Read", "YAML lists are not supported"),
        ("name: notes\ndescription: x\nallowed-tools: [Read]", "unsupported YAML starting with '['"),
        ("name: notes\ndescription: &a x", "unsupported YAML starting with '&'"),
        ("name: notes\ndescription: x\nmetadata:\n  a:\n    b: c", "one level, same indent"),
        ('name: notes\ndescription: "\\u001b[31mred"', "description contains control characters"),
        ('name: notes\ndescription: "open', "must close on the same line"),
    ],
)
def test_front_matter_that_breaks_the_specification_is_reported(tmp_path: Path, front: str, reason: str) -> None:
    _skill(tmp_path, front=front)
    assert reason in _reason(tmp_path)


def test_a_file_without_closed_front_matter_is_rejected() -> None:
    with pytest.raises(SkillFormatError, match="must start with"):
        parse_skill_md("# Notes", "notes")
    with pytest.raises(SkillFormatError, match="not closed"):
        parse_skill_md("---\nname: notes\n", "notes")


def test_discovery_reads_only_the_given_directories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work = tmp_path / "project" / "work"
    for implicit in (tmp_path / "project" / ".agents" / "skills", work / ".agents" / "skills", work / "skills"):
        _skill(implicit, "implicit")
    given = _skill(tmp_path / "given", "alpha").parent
    _skill(given, "beta")
    (given / "drafts").mkdir()
    monkeypatch.chdir(work)
    library = SkillLibrary.discover([given])
    assert list(library.skills) == ["alpha", "beta"]
    assert library.ignored == (given / "drafts",)
    assert list(SkillLibrary.discover([given / "beta"]).skills) == ["beta"]
    with pytest.raises(SkillError, match="no skills in"):
        SkillLibrary.discover([work])
    with pytest.raises(SkillError, match="not found"):
        SkillLibrary.discover([tmp_path / "missing"])


def test_a_later_directory_never_replaces_a_skill(tmp_path: Path) -> None:
    first, second = _skill(tmp_path / "a").parent, _skill(tmp_path / "b", body="Something else.").parent
    library = SkillLibrary.discover([first, second])
    assert library.skills["notes"].document.body == "Do the work."
    assert "already found in" in library.invalid[0].reason
    with pytest.raises(SkillError, match="1 invalid skill"):
        SkillToolkit(library)


def test_a_wrongly_capitalized_file_is_reported_not_ignored(tmp_path: Path) -> None:
    folder = _skill(tmp_path)
    (folder / "SKILL.md").rename(folder / "other.md")
    (folder / "other.md").rename(folder / "skill.md")
    assert "exactly SKILL.md" in _reason(tmp_path)


@pytest.mark.parametrize("target", ["file", "folder", "SKILL.md", "skill"])
def test_symlinks_that_leave_the_skill_are_rejected(tmp_path: Path, target: str) -> None:
    outside = _skill(tmp_path / "outside", "notes")
    (outside / "secret.txt").write_text("secret")
    root = tmp_path / "skills"
    if target == "skill":
        root.mkdir()
        (root / "notes").symlink_to(outside)
    else:
        folder = _skill(root)
        if target == "SKILL.md":
            (folder / "SKILL.md").unlink()
            (folder / "SKILL.md").symlink_to(outside / "SKILL.md")
        elif target == "file":
            (folder / "link.txt").symlink_to(outside / "secret.txt")
        else:
            (folder / "link").symlink_to(outside)
    assert "symlink that leaves" in _reason(root)


def test_limits_are_enforced(tmp_path: Path) -> None:
    _skill(tmp_path / "big", body="x" * MAX_FILE_BYTES)
    assert f"larger than {MAX_FILE_BYTES} bytes" in _reason(tmp_path / "big")
    (_skill(tmp_path / "binary") / "SKILL.md").write_bytes(b"---\nname: notes\x00")
    assert "not UTF-8 text" in _reason(tmp_path / "binary")
    many = _skill(tmp_path / "many")
    for index in range(MAX_FILES_PER_SKILL + 1):
        (many / f"{index}.txt").touch()
    assert f"more than {MAX_FILES_PER_SKILL} files" in _reason(tmp_path / "many")

    (many / "0.txt").unlink()
    toolkit = SkillToolkit(SkillLibrary.discover([tmp_path / "many"]))
    listing = toolkit.call("load_skill", {"name": "notes"}).content
    assert (listing.count(".txt ("), "and 400 more" in listing) == (100, True)
    assert toolkit.call("read_skill_file", {"skill": "notes", "path": "99.txt"}).ok


def _toolkit(tmp_path: Path) -> tuple[SkillToolkit, Path]:
    folder = _skill(tmp_path / "skills", body="Read references/style.md.")
    (folder / "references").mkdir()
    (folder / "references" / "style.md").write_text("Be brief.")
    (folder / "logo.png").write_bytes(b"\x89PNG\x00")
    (folder / "big.txt").write_text("x" * (MAX_FILE_BYTES + 1))
    (folder / ".env").write_text("TOKEN=1")
    (tmp_path / "outside.txt").write_text("outside")
    return SkillToolkit(SkillLibrary.discover([folder.parent])), folder


def test_instructions_and_files_are_disclosed_step_by_step(tmp_path: Path) -> None:
    toolkit, _ = _toolkit(tmp_path)
    advertised = "\n".join(spec.description for spec in toolkit.session().specs())
    assert "notes: Takes notes. Use for notes." in advertised
    assert "style.md" not in advertised

    early = toolkit.call("read_skill_file", {"skill": "notes", "path": "references/style.md"})
    assert not early.ok
    assert "load the skill first" in early.content

    loaded = toolkit.call("load_skill", {"text": "notes"})
    assert loaded.ok
    assert loaded.content.endswith("Read references/style.md.")
    assert "references/style.md (9 bytes)" in loaded.content
    assert "Be brief." not in loaded.content
    assert ".env" not in loaded.content

    read = toolkit.call("read_skill_file", {"text": '{"skill": "notes", "path": "./references/style.md"}'})
    assert read.ok
    assert read.content.endswith("\n\nBe brief.")
    assert "no skill named" in toolkit.call("load_skill", {"text": "other"}).content


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("../../outside.txt", "leaves the skill folder"),
        ("references/../../notes/SKILL.md", "leaves the skill folder"),
        ("/etc/hosts", "not relative"),
        ("~/.ssh/id_rsa", "not relative"),
        ("C:/Windows/win.ini", "not relative"),
        ("..\\..\\outside.txt", "backslashes"),
        ("a\nb", "control characters"),
        (".env", "has no file"),
        ("references", "has no file"),
        ("logo.png", "is not UTF-8 text"),
        ("big.txt", "is larger than"),
    ],
)
def test_unsafe_file_requests_are_refused(tmp_path: Path, path: str, reason: str) -> None:
    toolkit, _ = _toolkit(tmp_path)
    toolkit.call("load_skill", {"name": "notes"})
    result = toolkit.call("read_skill_file", {"skill": "notes", "path": path})
    assert not result.ok
    assert result.metadata["skill"]["status"] == "refused"
    assert reason in result.content


def test_a_file_swapped_after_discovery_is_not_returned(tmp_path: Path) -> None:
    toolkit, folder = _toolkit(tmp_path)
    toolkit.call("load_skill", {"name": "notes"})
    style = folder / "references" / "style.md"
    style.unlink()
    style.symlink_to(tmp_path / "outside.txt")
    request = {"skill": "notes", "path": "references/style.md"}
    linked = toolkit.call("read_skill_file", request)
    assert "symlink that leaves the skill folder" in linked.content
    style.unlink()
    style.write_text("Be verbose.")
    changed = toolkit.call("read_skill_file", request)
    assert (changed.ok, changed.metadata["skill"]["status"]) == (False, "changed")
    assert "Be verbose." not in changed.content


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_named_pipe_cannot_block_discovery(tmp_path: Path) -> None:
    os.mkfifo(_skill(tmp_path) / "pipe")
    assert "not a regular file" in _reason(tmp_path)


def test_a_folder_name_cannot_forge_a_line_of_the_report(tmp_path: Path) -> None:
    _skill(tmp_path, "bad\nok      good", front="name: bad\ndescription: x")
    (item,) = SkillLibrary.discover([tmp_path]).invalid
    assert "\n" not in str(item)


def test_the_example_skill_is_valid() -> None:
    library = SkillLibrary.discover([EXAMPLES]).require_valid()
    assert list(library.skills) == ["release-notes"]
