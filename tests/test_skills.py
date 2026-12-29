"""Agent Skills: the SKILL.md format, discovery, and safe file reads."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

import pytest

from multi_bot_agentic.event_log import EventRecord
from multi_bot_agentic.skills import (
    MAX_FILE_BYTES,
    MAX_FILES_PER_SKILL,
    SkillError,
    SkillFormatError,
    SkillLibrary,
    SkillPathError,
    SkillSession,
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
        ("description: '  spaces  kept '", "  spaces  kept "),
        ("description: 'quoted'\n  # an indented comment", "quoted"),
        ("description: joined \U0001f469\u200d\U0001f4bb", "joined \U0001f469\u200d\U0001f4bb"),
    ],
)
@pytest.mark.parametrize("mark", ["", "\ufeff"])
def test_supported_front_matter_values(front: str, description: str, mark: str) -> None:
    text = (
        f"{mark}---\r\nname: notes\n# comment\n{front}\nmetadata:\n  version: 1.0\n  a.b/c: 'x'\n---\nBody\n---\nmore"
    )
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
        ("name: notes\ndescription: '  '", "description is required"),
        ("name: notes\ndescription: null", "line 3: null means 'no value' in YAML"),
        ("name: notes\ndescription: x\nmetadata:\n  version: ~", "line 5: ~ means 'no value' in YAML"),
        ("name: notes\ndescription: one\n  # comment\n  two", "line 5: a comment ends the value"),
        ("name: notes\ndescription: one\n\n  two", "line 5: a value with blank lines in it"),
        ('name: notes\ndescription: x\nmetadata:\n  version: "1\\ninvalid x"', "metadata contains control characters"),
        ("name: notes\ndescription: x\U000e0068\U000e0069", "description contains control characters"),
        ("name: notes\ndescription: x\u061c", "description contains control characters"),
        ("name: notes\ndescription: x\u200e", "description contains control characters"),
        ("name: notes\ndescription: x\u200f", "description contains control characters"),
        ("name: notes\ndescription: x # \u200e", "a comment in the front matter contains control characters"),
        ("name: notes\n# \u200f\ndescription: x", "a comment in the front matter contains control characters"),
        (f"name: notes\ndescription: x\nallowed-tools: {'a ' * 101}", "allowed-tools names 101 tools (limit 100)"),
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


@pytest.mark.parametrize("target", ["file", "folder", "SKILL.md", "skill", "hidden", "sibling"])
def test_a_symlink_makes_a_skill_invalid(tmp_path: Path, target: str) -> None:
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
        elif target == "hidden":
            (folder / ".env").write_text("TOKEN=1")
            (folder / "public.txt").symlink_to(".env")
        else:
            links = {"file": outside / "secret.txt", "folder": outside, "sibling": folder / "SKILL.md"}
            (folder / "link").symlink_to(links[target])
    assert "is a symlink" in _reason(root)


@pytest.mark.parametrize("moment", ["references", "style.md"])
def test_a_folder_swapped_while_it_is_read_cannot_lead_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    folder = _skill(tmp_path / "skills")
    (folder / "references").mkdir()
    (folder / "references" / "style.md").write_text("Be brief.")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "style.md").write_text("secret")
    real_open = os.open
    swapped: list[str] = []

    def open_after_swap(path: Any, *args: Any, **kwargs: Any) -> int:
        if not swapped and Path(str(path)).name == moment:
            swapped.append(moment)
            (folder / "references").rename(tmp_path / "moved")
            (folder / "references").symlink_to(tmp_path / "outside")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_after_swap)
    library = SkillLibrary.discover([folder.parent])
    assert swapped == [moment]
    digests = {item.sha256 for skill in library.skills.values() for item in skill.files}
    assert hashlib.sha256(b"secret").hexdigest() not in digests
    monkeypatch.undo()
    if library.skills:
        toolkit = SkillToolkit(library)
        toolkit.call("load_skill", {"name": "notes"})
        assert (
            "secret" not in toolkit.call("read_skill_file", {"skill": "notes", "path": "references/style.md"}).content
        )


def test_skills_are_refused_where_reads_cannot_be_confined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _skill(tmp_path)
    monkeypatch.setattr("multi_bot_agentic.skills.library.CONFINED_READS", False)
    with pytest.raises(SkillError, match="Linux, macOS"):
        SkillLibrary.discover([tmp_path])


def test_a_named_directory_may_be_a_symlink(tmp_path: Path) -> None:
    _skill(tmp_path / "store", "notes").rename(tmp_path / "store" / "v2")
    (tmp_path / "notes").symlink_to(tmp_path / "store" / "v2")
    toolkit = SkillToolkit(SkillLibrary.discover([tmp_path / "notes"]))
    assert toolkit.call("load_skill", {"name": "notes"}).ok


def test_limits_are_enforced(tmp_path: Path) -> None:
    _skill(tmp_path / "big", body="x" * MAX_FILE_BYTES)
    assert f"larger than {MAX_FILE_BYTES} bytes" in _reason(tmp_path / "big")
    (_skill(tmp_path / "binary") / "SKILL.md").write_bytes(b"---\nname: notes\x00")
    assert "not UTF-8 text" in _reason(tmp_path / "binary")
    many = _skill(tmp_path / "many")
    for index in range(MAX_FILES_PER_SKILL + 1):
        (many / f"{index}.txt").touch()
    assert f"more than {MAX_FILES_PER_SKILL} files" in _reason(tmp_path / "many")
    _skill(tmp_path / "deep").joinpath(*("d" * 20)).mkdir(parents=True)
    assert "nested more than" in _reason(tmp_path / "deep")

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


@pytest.mark.parametrize(
    ("name", "path"),
    [
        ("notes", "{root}/outside.txt"),
        ("notes", "../../outside.txt"),
        ("notes", "."),
        ("notes/references", "style.md"),
        ("../skills/notes", "references/style.md"),
        ("{root}", "outside.txt"),
        ("..", "outside.txt"),
    ],
)
def test_the_library_reads_only_named_files_of_named_skills(tmp_path: Path, name: str, path: str) -> None:
    toolkit, _ = _toolkit(tmp_path)
    assert toolkit.library is not None
    assert toolkit.library.read_file("notes", "references/style.md") == b"Be brief."
    with pytest.raises(SkillPathError):
        toolkit.library.read_file(name.format(root=tmp_path), path.format(root=tmp_path))


@pytest.mark.parametrize("name", ["~draft.md", "c:plan.md", "a\\b.md"])
def test_a_file_no_bot_could_ask_for_is_reported(tmp_path: Path, name: str) -> None:
    (_skill(tmp_path) / name).write_text("x")
    assert "rename it" in _reason(tmp_path)


@pytest.mark.parametrize("earlier", ["file", "folder", "link", "broken", "other version"])
def test_an_intact_skill_is_found_behind_another_entry_with_its_name(tmp_path: Path, earlier: str) -> None:
    toolkit, folder = _toolkit(tmp_path)
    first = _skill(tmp_path / "first", "other").parent
    library = SkillLibrary((first, folder.parent), toolkit.library.skills if toolkit.library else {})
    if earlier == "file":
        (first / "notes").write_text("x")
    elif earlier == "folder":
        (first / "notes" / "references").mkdir(parents=True)
        (first / "notes" / "references" / "style.md").write_text("Another text.")
    elif earlier == "link":
        (first / "notes").symlink_to(folder)
    else:
        text = "no front matter" if earlier == "broken" else None
        (_skill(first, "notes", body="Changed.") / "references").mkdir()
        (first / "notes" / "references" / "style.md").write_text("Another text.")
        if text is not None:
            (first / "notes" / "SKILL.md").write_text(text)
    session = SkillSession(list(toolkit.session().catalog.values()), library)
    for number, (tool, arguments) in enumerate(
        [("load_skill", {"name": "notes"}), ("read_skill_file", {"skill": "notes", "path": "references/style.md"})]
    ):
        outcome = session.call(tool, arguments)
        assert (outcome.result.ok, outcome.event["status"]) == (True, "ok"), outcome.result.content
        session.note(EventRecord("r", number, "", "skill_load", "", outcome.event))


def test_later_copies_of_a_skill_are_read_only_when_needed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    toolkit, folder = _toolkit(tmp_path)
    later = _skill(tmp_path / "later").parent
    library = SkillLibrary((folder.parent, later), {})
    session = SkillSession(list(toolkit.session().catalog.values()), library)
    listed: list[Any] = []
    real_open = os.open

    def recording_open(path: Any, *args: Any, **kwargs: Any) -> int:
        listed.append(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", recording_open)
    assert session.call("load_skill", {"name": "notes"}).result.ok
    assert folder.parent in listed
    assert later not in listed


def test_a_file_swapped_after_discovery_is_not_returned(tmp_path: Path) -> None:
    toolkit, folder = _toolkit(tmp_path)
    toolkit.call("load_skill", {"name": "notes"})
    style = folder / "references" / "style.md"
    style.unlink()
    style.symlink_to(tmp_path / "outside.txt")
    request = {"skill": "notes", "path": "references/style.md"}
    linked = toolkit.call("read_skill_file", request)
    assert "references/style.md is a symlink" in linked.content
    style.unlink()
    style.write_text("Be verbose.")
    changed = toolkit.call("read_skill_file", request)
    assert (changed.ok, changed.metadata["skill"]["status"]) == (False, "changed")
    assert "Be verbose." not in changed.content


def test_a_file_name_is_used_exactly_as_listed(tmp_path: Path) -> None:
    names = [" padded .txt", "/".join(["f" * 100] * 3) + ".txt"]
    folder = _skill(tmp_path)
    for name in names:
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(f"text of {name}")
    toolkit = SkillToolkit(SkillLibrary.discover([tmp_path]))
    toolkit.call("load_skill", {"name": "notes"})
    for name in names:
        read = toolkit.call("read_skill_file", {"skill": "notes", "path": name})
        assert (read.ok, read.metadata["skill"].get("path")) == (True, name)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_named_pipe_cannot_block_discovery(tmp_path: Path) -> None:
    os.mkfifo(_skill(tmp_path) / "pipe")
    assert "not a regular file" in _reason(tmp_path)


def test_a_folder_name_cannot_forge_a_line_of_the_report(tmp_path: Path) -> None:
    _skill(tmp_path, "bad\nok      good", front="name: bad\ndescription: x")
    (item,) = SkillLibrary.discover([tmp_path]).invalid
    assert "\n" not in str(item)

    first, second = _skill(tmp_path / "a\nok      b").parent, _skill(tmp_path / "c").parent
    (item,) = SkillLibrary.discover([first, second]).invalid
    assert "\n" not in str(item)


def test_the_example_skill_is_valid() -> None:
    library = SkillLibrary.discover([EXAMPLES]).require_valid()
    assert list(library.skills) == ["release-notes"]
