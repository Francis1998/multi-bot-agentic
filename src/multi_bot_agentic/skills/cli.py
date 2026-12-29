"""``skills list`` and ``skills validate``, and the ``--skills`` flag of ``run``, ``resume``, and ``fork``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Final

from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.runner import skill_history
from multi_bot_agentic.skills.library import Skill, SkillError, SkillLibrary, shown_path
from multi_bot_agentic.skills.tools import SkillSession, SkillToolkit, recorded_skills

SKILLS_HELP: Final[str] = (
    "folder of Agent Skills (or one skill folder) the model can load with load_skill; repeatable, nothing is "
    "searched by default"
)
CONTINUED_SKILLS_HELP: Final[str] = (
    "skills the run recorded but has not loaded yet are read from here, if they did not change (repeatable; "
    "loaded ones come from the event log)"
)
# A directory was read, and at least one skill in it is invalid.
EXIT_INVALID_SKILLS: Final[int] = 1


def add_skills_flag(parser: argparse.ArgumentParser, text: str = SKILLS_HELP) -> None:
    """Add ``--skills DIR`` to a ``run``/``resume``/``fork`` parser."""

    parser.add_argument("--skills", type=Path, action="append", default=None, metavar="DIR", help=text)


def add_skills_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Add the ``skills`` command."""

    parser = subparsers.add_parser("skills", help="list or validate Agent Skills folders (SKILL.md)")
    commands = parser.add_subparsers(dest="skills_command", required=True)
    for name, text in (
        ("list", "show each skill's name, version, digest, files, and description"),
        ("validate", "check every skill against the specification and print one line per skill"),
    ):
        command = commands.add_parser(
            name,
            help=text,
            description=text + " (exit 0: all valid, 1: at least one invalid skill, 2: a directory cannot be used)",
        )
        command.add_argument("directories", type=Path, nargs="+", metavar="DIR", help="skills folder or skill folder")
        command.add_argument("--format", choices=("text", "json"), default="text", help="output format")


def open_skills(args: argparse.Namespace) -> SkillToolkit | None:
    """Discover the skills of ``run --skills DIR``, or return ``None`` without the flag.

    Raises:
        SkillError: If a directory cannot be used or any skill in it is invalid.
    """

    return SkillToolkit(SkillLibrary.discover(args.skills)) if args.skills else None


def continue_skills(
    args: argparse.Namespace, event_log_path: Path, run_id: str
) -> tuple[SkillToolkit | None, list[str]]:
    """Return the skills of a run that ``resume`` or ``fork`` continues: its recorded ones, else ``--skills``.

    Also returns the notes for the user (see :func:`skill_notes`). They hold skill names, so a fork, which can have
    stricter guardrails than its source, prints them only after its guardrails accepted the catalog.

    Raises:
        SkillError: If a ``--skills`` directory cannot be used, or it holds an invalid skill and the run
            recorded no skills. (A recorded run continues: only loading the invalid skill is refused.)
        SkillContinuationError: If the recorded catalog is damaged.
    """

    library = SkillLibrary.discover(args.skills) if args.skills else None
    event_log = SQLiteEventLog(event_log_path)
    try:
        events = event_log.list_events(run_id)
        toolkit = SkillToolkit.from_events(events, library)
        record = recorded_skills(events)
        if toolkit is None or record is None:
            return toolkit, []
        return toolkit, skill_notes(toolkit.continued(record, skill_history(event_log, run_id), events))
    finally:
        event_log.close()


def skills_command(args: argparse.Namespace) -> int:
    """Run a ``skills`` subcommand.

    Returns:
        0 when every skill is valid, 1 when at least one is invalid, 2 when a directory cannot be used.
    """

    try:
        library = SkillLibrary.discover(args.directories)
    except SkillError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(library_to_dict(library), indent=2, ensure_ascii=False))
    elif args.skills_command == "list":
        print("\n".join(_list_lines(library)))
        for item in library.invalid:
            print(f"invalid: {item}", file=sys.stderr)
    else:
        for skill in library.skills.values():
            print(f"ok      {skill.name}: {_quantity(len(skill.files), 'bundled file')}")
        for item in library.invalid:
            print(f"invalid {item}")
        for folder in library.ignored:
            print(f"note: {shown_path(folder)} holds no SKILL.md and was skipped", file=sys.stderr)
        print(f"{len(library.skills)} valid, {len(library.invalid)} invalid")
    return EXIT_INVALID_SKILLS if library.invalid else 0


def library_to_dict(library: SkillLibrary) -> dict[str, Any]:
    """Return a library as JSON data."""

    return {
        "skills": [_skill_to_dict(skill) for skill in library.skills.values()],
        "invalid": [{"folder": str(item.folder), "reason": item.reason} for item in library.invalid],
        "ignored": [str(folder) for folder in library.ignored],
    }


def skill_notes(session: SkillSession) -> list[str]:
    """Return what ``resume`` and ``fork`` tell the user: recorded skills that can no longer be loaded, and new ones.

    New ones are only counted: no guardrail has checked their names.
    """

    found = session.library.skills if session.library is not None else {}
    new = len(found.keys() - session.catalog.keys())
    notes = []
    if new:
        notes.append(f"{_quantity(new, 'skill')} in --skills not recorded by the run and not offered (use a new run)")
    for name in session.catalog:
        source = session.text_source(name)
        if source == "changed":
            notes.append(f"skill {name} changed on disk since the run recorded it; loading it will be refused")
        elif source == "missing":
            notes.append(
                f"skill {name} was not loaded before and is not on disk here; loading it will be refused "
                "(pass --skills DIR)"
            )
    return notes


def _skill_to_dict(skill: Skill) -> dict[str, Any]:
    document = skill.document
    return {
        "name": skill.name,
        "description": document.description,
        "version": document.version,
        "license": document.license,
        "compatibility": document.compatibility,
        "allowed_tools": list(document.allowed_tools),
        "metadata": dict(document.metadata),
        "folder": str(skill.folder),
        "sha256": skill.sha256,
        "files": [item.to_dict() for item in skill.files],
    }


def _list_lines(library: SkillLibrary) -> list[str]:
    """Return two lines per skill: identity, then description."""

    lines = []
    for skill in library.skills.values():
        document = skill.document
        version = f" {document.version}" if document.version else ""
        line = f"{skill.name}{version}  sha256={skill.sha256[:12]}  {_quantity(len(skill.files), 'bundled file')}"
        if document.allowed_tools:
            line += f"  declares tools (not granted): {' '.join(document.allowed_tools)}"
        lines += [line, f"  {' '.join(document.description.split())}"]
    return lines or ["no valid skills"]


def _quantity(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"
