# Agent Skills Guide

A skill is a folder with a `SKILL.md` file: a name, a description, and Markdown instructions for one kind of task,
plus any files those instructions refer to. The folder follows the open
[Agent Skills format](https://agentskills.io/specification), so a skill written for Claude Code, Codex, Gemini CLI, or
LangChain Deep Agents can be used here, and the other way around.

`--skills DIR` offers the skills in a folder to a run. The model sees only their names and descriptions until it loads
one. The event log records the exact text of everything it loaded, so a later `resume` or `fork` works with that text
even when the files have changed.

![Agent Skills demo: a skill folder is validated, a run loads the release-notes skill and one of its files, replay shows both loads with their digests, the skill is edited, a fork still uses the recorded text, and compare shows that a new run loaded a different version](../../assets/demo/agent-skills.gif)

## Contents

- [Quickstart](#quickstart)
- [Write a skill](#write-a-skill)
- [How loading works](#how-loading-works)
- [Resume and fork](#resume-and-fork)
- [Permissions and safety](#permissions-and-safety)
- [CLI reference](#cli-reference)
- [Events, reports, and traces](#events-reports-and-traces)
- [Python API](#python-api)
- [Compared with other implementations](#compared-with-other-implementations)
- [Limits](#limits)
- [Troubleshooting](#troubleshooting)
- [How the demo was recorded](#how-the-demo-was-recorded)

## Quickstart

No API key is needed. The fake provider stands in for a model: with `MULTIBOT_FAKE_TOOL=load_skill` it loads the skill
whose description shares the most words with the goal, reads the first file the instructions name, and finishes.

```bash
multi-bot-agentic skills validate examples/skills

MULTIBOT_FAKE_TOOL=load_skill multi-bot-agentic run --provider fake --skills examples/skills \
  --goal "Write the release notes for 2.4" --run-id notes --event-log data/runs.sqlite

multi-bot-agentic replay --event-log data/runs.sqlite --run-id notes --event-type skill_load --format text
```

The last command prints what the run loaded:

```text
018 acting     skill_load op=load skill=release-notes status=ok source=disk bytes=568 sha256=75d931dff891
041 acting     skill_load op=read_file skill=release-notes path="references/style.md" status=ok source=disk bytes=280 sha256=2ddc54e62180
```

With a real provider, leave out `MULTIBOT_FAKE_TOOL`. The model decides whether a skill fits.

## Write a skill

[`examples/skills/release-notes`](../../examples/skills/release-notes/SKILL.md) is a complete example:

```text
release-notes/
├── SKILL.md              name, description, and the instructions
└── references/style.md   read only when the instructions call for it
```

```markdown
---
name: release-notes
description: Write release notes from a list of merged changes. Use when asked for release notes, a changelog entry, or a summary of what shipped.
license: MIT
metadata:
  version: "1.0"
---

# Release notes

1. Group the changes under Added, Changed, Fixed, and Security, and leave out empty groups.
```

The lines between the two `---` are YAML front matter. These are the fields of the specification:

| Field | Required | Rule |
| --- | --- | --- |
| `name` | yes | 1-64 characters: `a`-`z`, `0-9`, and single hyphens between them. It must match the folder name |
| `description` | yes | 1-1,024 characters. Say what the skill does and when to use it: this is all the model has to choose by |
| `license` | no | A license name or file |
| `compatibility` | no | 1-500 characters about the environment the skill expects |
| `metadata` | no | One level of string values. `metadata.version` is shown and recorded as the skill's version |
| `allowed-tools` | no | Up to 100 tool names separated by spaces. Shown and recorded here, but it [grants nothing](#permissions-and-safety) |

On 2026-12-29, `skills validate` accepted 18 of the 19 skills in
[anthropics/skills](https://github.com/anthropics/skills) and all 44 in the curated and system folders of
[openai/skills](https://github.com/openai/skills). The one refused, `claude-api`, has a description of 1,068 characters.

This project has no YAML dependency, so it reads a small part of YAML and refuses the rest: plain, single-quoted, and
double-quoted values, `|` and `>` blocks, comments, and one level under `metadata`. Lists, `{}` and `[]`, anchors,
tags, an unquoted `null`, duplicate keys, and unknown fields are errors that name the line or field. The most common one
is an unquoted value with a colon in it, which is invalid YAML too: write `description: "Use when: ..."`.

Control characters and characters that are not displayed (such as direction marks, soft hyphens, and Unicode tag
characters) are refused in the front matter and in file names, because they can hide text from the person who reviews the
skill. This includes comments. The two joiners that emoji and some scripts need are allowed. The body is not checked.

`skills validate` lists every problem, one line per skill, and exits with 1:

```text
$ multi-bot-agentic skills validate broken
invalid broken/Bad_Name: line 3: a value with ': ' in it must be quoted
invalid broken/no-description: description is required
0 valid, 2 invalid
```

## How loading works

| Step | What the model gets | When |
| --- | --- | --- |
| 1. Catalog | Each skill's name and description, in the description of the `load_skill` tool | Every model call |
| 2. Instructions | The body of `SKILL.md`, its digest, and a list of the bundled files with their sizes | `TOOL:load_skill:release-notes` |
| 3. One file | The text of one bundled file | `TOOL:read_skill_file:{"skill": "release-notes", "path": "references/style.md"}` |

A file can be read only after its skill was loaded, so `--require-approval load_skill` also stands in front of the files.

**Where skills are found.** Only in the directories you name. `DIR` is either one skill folder or a folder whose direct
subfolders are skills. Nothing is read from the working directory, a parent directory, or your home directory. `--skills`
can be repeated. The same skill name in two directories is an error, so one folder can never silently replace another's
skill. A run with an invalid skill does not start.

**Plain files only.** A skill with a symlink in it is invalid, whatever the link points to, and so is a skill folder that
is a symlink. The directory you name with `--skills` may be a symlink itself: if an installer linked
`~/.claude/skills/pdf` to another place, pass that path. Hidden files and folders (names that start with `.`) are left out.
A file whose name `read_skill_file` would refuse, such as `~draft.md`, `c:plan.md`, or a name with a backslash, makes the
skill invalid too.

## Resume and fork

A run records its catalog when it starts: name, description, version, declared tools, the SHA-256 of `SKILL.md`, and one
digest over the bundled files. That catalog stays in force for the life of the run and its forks.

| The run (or a run it was forked from) ... | `resume` and `fork` use |
| --- | --- |
| loaded the text before | The recorded text. The disk is not read, and `--skills` is not needed |
| did not load it, and the files are unchanged | The files in `--skills DIR` |
| did not load it, and the files changed | Nothing. The call fails with status `changed` and says what changed |
| did not load it, and the files are gone or `--skills` is missing | Nothing. The call fails with status `missing` |

A failed call is a tool result like any other: the model sees the message and can go on without the skill. `resume` and
`fork` also print a note for each affected skill; `fork` does so once its guardrails accepted the skills. A skill that is no
longer valid counts as changed: it does not stop a recorded run. Skills in `--skills DIR` that the run did not record are
not offered, and a note says how many there are.

If the paused call of a run waiting for approval is such a load, `resume` refuses before it uses up the approval:

```text
$ multi-bot-agentic resume --run-id gated --event-log gate.sqlite --provider fake --skills skills
note: skill release-notes changed on disk since the run recorded it; loading it will be refused
error: cannot run approved interrupt int-5c17066d38b7: load_skill changed: skill release-notes changed after the run recorded it (SKILL.md was 75d931dff891, now 3ef4d3a1557a); restore the recorded version, or start a new run to use the new one
```

When the check passes, the text it read is the text the approved call returns. An edit made in between changes nothing.

To try an edited skill, start a new run. `compare` then shows the first step that loaded a different version:

```text
First divergence: step 2
step  field    left                                                            right
2     outcome  load_skill ok (release-notes 75d931dff891, files 3342b73563d4)  load_skill ok (release-notes 3ef4d3a1557a, files 3342b73563d4)
```

The second digest covers the bundled files, so a run that saw another list of files also counts as different.

A run that started without skills cannot get any on `resume`. Fork it with `--skills DIR` instead.

## Permissions and safety

Treat a skill from someone else like code from someone else: read it before you use it. Its text goes into the model's
context and can try to steer the model. These rules limit what that can do:

- **Nothing in a skill is executed.** A script is a text file the model may read. There is no tool here that runs it.
- **A skill never adds a permission.** `allowed-tools` is shown to the model as "not granted by this skill" and recorded.
  The run's allowlist and the active bot's scope decide every call, before and after a skill is loaded.
- **The two tools obey the usual controls.** `--skills` allows `load_skill` and `read_skill_file` for the run. A bot scope
  that does not list them does not see the skills. `--require-approval load_skill` asks a human first.
- **Guardrails check the text.** `tool_result` guardrails see the result the model would get, the original file, and
  everything else a `skill_load` event would store, including every file name. Each of these texts is checked on its
  own, so an anchored pattern such as `^secret\.txt$` matches a file name, and a `max_chars` limit applies to each text
  and not to their sum. A custom guardrail therefore runs once per text, so once per bundled file as well. When one
  blocks a text, the event keeps only the skill's name, its status, sizes, and digests, so there is nothing else for a
  trace or diagram to show. The same guardrails check the name, description, version, and declared tools of every skill
  before a run or fork starts, and in `fork --dry-run`. A `block` stops it before anything is written. The message gives
  the skill's position in `skills list`, not its name, because the name can be what was blocked. Every other check is
  recorded as a `guardrail_result` event with a `skill` field.
- **Reads stay inside the skill's folder.** Absolute paths, `..`, backslashes, and symlinks are refused. So are files that
  are not in the list made at discovery, that changed since then, that are larger than 128 KiB, or that are not UTF-8
  text. Hidden files such as `.env` are never listed.
- **A folder swapped during a read leads nowhere.** Each folder and file is opened relative to its parent, which is
  already open, and is refused if it is a symlink (`openat` with `O_NOFOLLOW`). This needs Linux or macOS. On other
  systems, such as Windows, `--skills` and the `skills` commands stop with an error; `resume` and `fork` still work with
  recorded texts.

What this does not cover: a hard link looks like any other file, so a skill can hold one to a file its author could
already link to. Someone who can write to the skill's folder can change what a new run reads. Digests only show that a
run got the same text again.

The event log keeps the loaded text. If a skill contains something private, so does the log.

## CLI reference

| Command or flag | Meaning |
| --- | --- |
| `run --skills DIR` | Offer the skills in `DIR` to the model. Repeatable. Exit code 2, and nothing is written, when a skill is invalid |
| `resume --skills DIR`, `fork --skills DIR` | Where to read skills the run recorded but did not load. Not needed for loaded ones |
| `skills list DIR...` | Name, version, digest, files, and description of every valid skill. Invalid ones go to stderr |
| `skills validate DIR...` | One `ok` or `invalid` line per skill |
| `--format json` | For `skills list` and `skills validate`: every field, file, digest, and reason |

`skills list` and `skills validate` exit with 0 when every skill is valid, 1 when at least one is not, and 2 when a
directory does not exist or holds no skill. The digest is the plain SHA-256 of the file: `shasum -a 256 SKILL.md` prints
the same value.

## Events, reports, and traces

`run_created` (or `run_forked`) has a `skills` entry with the directories, the catalog, and one digest over the catalog.
Every call to one of the two tools adds a `skill_load` event in the same transaction as its `action_result`:

| Field | Meaning |
| --- | --- |
| `op` | `load` or `read_file` |
| `skill`, `path`, `version` | What was asked for |
| `status` | `ok`, `changed` (also: no longer valid or readable), `missing`, `refused` (path or file not allowed), `unknown` (no such skill), or `invalid` (arguments) |
| `source` | `disk` or `recorded`. A recorded text names its origin in `recorded_from` (run id and sequence number) |
| `sha256`, `bytes`, `content` | The exact text. When a guardrail blocked it, `withheld` replaces `content`, `path`, `version`, `files`, and `allowed_tools` |
| `skill_sha256`, `files_sha256`, `files` | The version of the skill the text belongs to, and its bundled files |

- `report` adds a `skills` entry with the skills on offer and every load.
- `history` and `compare` show the skill and its digests as the outcome of the step.
- `trace` adds `multi_bot_agentic.skill.*` attributes (name, version, status, source, digest). File names, and the messages
  of failed calls that quote them, are exported only with `--include-content`. Names and versions are redacted like other
  text.

## Python API

```python
from pathlib import Path

from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.runner import AgentRunner
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.skills import SkillLibrary, SkillToolkit

skills = SkillToolkit(SkillLibrary.discover([Path("examples/skills")]))
event_log = SQLiteEventLog(Path("demo-output/skills-api.sqlite"))
runner = AgentRunner(
    provider=FakeLLMAdapter("load_skill"),
    event_log=event_log,
    tools={},
    safety_policy=skills.allow(SafetyPolicy()),
    skills=skills,
)
result = runner.run("Write the release notes for 2.4")
print(result.answer)
for event in event_log.list_events(result.run_id):
    if event.event_type == "skill_load":
        print(event.payload["op"], event.payload["skill"], event.payload["sha256"][:12])
```

`SkillLibrary.discover` returns valid and invalid skills. `SkillToolkit` refuses a library with an invalid one. Every
`run` reads the directories again, so one toolkit can serve many runs. To continue a recorded run without the original
folders, pass `skills=SkillToolkit.from_events(event_log.list_events(run_id))`.
A [delegated specialist](SUBAGENT_DELEGATION_GUIDE.md) gets skills when `skills.adapters()` is in the tool registry and
its `allowed_tools` names `load_skill`. Its loads are recorded in its own run.

## Compared with other implementations

Checked on 2026-12-24.

| Project | Finds skills in | Invalid front matter | `allowed-tools` | Content after a restart |
| --- | --- | --- | --- | --- |
| [Claude Code](https://code.claude.com/docs/en/skills) | Personal, project, and plugin folders | | Can be used without asking while the skill is active | |
| [Codex](https://learn.chatgpt.com/docs/build-skills) | `.agents/skills` from the working directory up to the repository root, plus user and admin folders | | | Picks up edits automatically |
| [LangChain Deep Agents](https://github.com/langchain-ai/deepagents/blob/main/libs/deepagents/deepagents/middleware/skills.py) | Sources given in code. The last one wins when names collide | Bad names are logged and loaded; long descriptions are cut | Listed for the model | |
| [`skills-ref`](https://github.com/agentskills/agentskills/tree/main/skills-ref) (reference validator) | The folder given | Reported | | Validates only |
| This repository | Directories given with `--skills`. A name collision is an error | The run does not start | Shown, grants nothing | The recorded text; a changed file is refused |

An empty cell means the linked page does not say or that it was not checked. The specification's
[client guide](https://agentskills.io/client-implementation/adding-skills-support) suggests lenient loading. This project
is strict instead, because a run should not depend on a guess about a file.

## Limits

- Skills are read from disk on Linux and macOS only, and a skill cannot contain symlinks.
- Names are ASCII only. The reference validator also accepts lowercase letters of other scripts.
- `SKILL.md` and every file a bot reads: 128 KiB. Files and folders per skill: 500, at most 16 folders deep; `load_skill`
  names the first 100 files. Skills per run: 100. A `max_chars` [guardrail](GUARDRAILS_GUIDE.md) sets a lower limit for the text a model may load.
- Every description is part of every model call. A hundred long descriptions cost tokens each time.
- A user cannot force a skill with a command such as `/release-notes`. Name the skill in the goal, and the model decides.
- Skill text is not protected from anything that shortens the context later. The runner itself sends all observations.
- The catalog is checked once, for the bot that is active when the run or fork starts. A custom guardrail that decides by
  bot does not check it again after a handoff or on `resume`.
- `skills list` shows what a skill says, not whether its advice is good or safe.
- The files are checked against each other by digest, not by signature. Nothing here tells you who wrote a skill.

## Troubleshooting

| Message | What to do |
| --- | --- |
| `no skills in DIR: ...` | Point `--skills` at the skill folder or at its parent. Deeper folders are not searched |
| `name 'x' must match its folder name 'y'` | Rename one of them |
| `guardrail x blocks the front matter of skill 2 of 5 ...` | Run `skills list` on the same directories; the second skill holds the blocked text |
| `... is a symlink ...` | Replace the link with a copy of the file. For a linked skill folder, name it with `--skills` directly |
| `unknown field(s) model ...` | The field belongs to one product, not to the format. Move it under `metadata` or remove it |
| `skill 'x' was already found in ...` | Two directories hold a skill with this name. Pass only one |
| `requested tool is not allowlisted: load_skill` in a decision | The run has no `--skills`, or the active bot's scope does not list `load_skill` |
| `load the skill first with load_skill x` | The run, or the fork at this step, has not loaded the skill yet |
| `it started without skills, and a resume never adds any` | Fork the run with `--skills DIR` |

## How the demo was recorded

[`assets/demo/agent-skills.txt`](../../assets/demo/agent-skills.txt) is the unedited output of its `$` commands, run in an
empty directory with a copy of `examples/skills` as `skills` and with `MULTIBOT_FAKE_TOOL=load_skill` set. The GIF was
rendered from it:

```bash
python scripts/render_terminal_gif.py assets/demo/agent-skills.txt assets/demo/agent-skills.gif \
  --columns 144 --rows 32 --title "multi-bot-agentic: Agent Skills"
```

## Related

- [Checkpoint resume](CHECKPOINT_RESUME_GUIDE.md), [Run fork](RUN_FORK_GUIDE.md), and [Compare runs](COMPARE_RUNS_GUIDE.md)
- [Guardrails](GUARDRAILS_GUIDE.md) and [Human-in-the-loop interrupts](HITL_INTERRUPTS_GUIDE.md)
- [MCP tools](MCP_TOOLS_GUIDE.md): a server gives a bot new tools; a skill gives it instructions
