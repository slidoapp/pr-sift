# PR Sift — Design

A personal tool for reviewing GitHub pull requests that shows only the
changes that matter (architecture, interfaces, behavior), remembers what
you already reviewed across force-pushes, lets you ask an agent about
any line, block or paragraph, and lets you comment and post a review
back to GitHub from a local report.

## Goals

- **Signal over noise.** Hide renames, comments, docstrings, formatting
  and similar churn. Surface architecture, interface and behavior
  changes first.
- **Review once.** After a force-push, rebase or squash, show only what
  actually changed since you last looked.
- **See the shape.** Show an architecture diagram of the change and a
  table of interface changes.
- **Ask while reading.** Ask an agent to explain a line, a block, a
  unit, a walkthrough paragraph or the whole PR, without leaving the
  report. It can read the repository and search the web.
- **Act from the report.** Mark units reviewed, draft comments, submit
  a GitHub review.

## Non-goals (for now)

- Languages other than Python.
- Shared or team state. Everyone runs their own copy; state is local.
- Hosted service, CI bot, or IDE extension.
- Automated bug finding. This tool helps a human review; it does not
  replace one.

## Overview

```
/pr-sift 123   (Claude Code skill)
   │
   ├─► pr-sift analyze 123      ── Python CLI, no LLM
   │      fetch PR via gh, split into symbol units, noise filter,
   │      import graph, interface extraction, fingerprints
   │      → analysis.json (only units that still need ranking)
   │
   ├─► Claude ranks the unranked units → ranking.json
   │      tier + reason + one-line behavior summary, PR overview
   │
   ├─► pr-sift ingest 123 ranking.json   → SQLite
   │
   └─► pr-sift serve 123        ── local server + static report
          mark reviewed, draft comments, submit review → GitHub (via gh)
          ask a question → claude -p in a checkout of the PR head
```

Code does everything that is deterministic and testable. The LLM does
only the judgement work: ranking and summarizing what is left after
filtering, and answering your questions.

## Core concepts

### Units

The unit of review is a **Python symbol**, not a diff hunk: a function,
method, class body (excluding its methods), the module's imports, or
one other top-level statement, extracted with `ast`. Non-Python files
are file-level units.

Top-level statements are units of their own so that large modules
split into readable chunks: a constant, a list of cases or the block
that wires up tasks can each be read, skimmed or reviewed separately.
They're named after what they assign (`pkg.mod.TIMEOUT`) or what kind
of block they are (`pkg.mod.<with dag(...)>`, `pkg.mod.<if DEBUG>`), so
the name survives edits to the content; repeated names get `#2`, `#3`.
All top-level imports form one `pkg.mod.<imports>` unit. Comments right
above a top-level definition or statement belong to it.

Each changed unit has:

| Field | Meaning |
|---|---|
| `path` | file path at head (or base, if deleted) |
| `qualname` | e.g. `http.client.Client.get` |
| `kind` | `function`, `method`, `class`, `imports`, `statement`, `file` |
| `status` | `added`, `removed`, `modified`, `renamed`, `moved` |
| `old_body`, `new_body` | source text at base and head |
| `fingerprint` | see below |
| `noise` | `null` or a reason (`docstring`, `formatting`, …) |
| `signals` | structural flags from the interface/architecture analysis |

### Normalization and fingerprints

Normalizing a body:

1. Parse with `ast`.
2. Remove docstrings. (Comments are already gone after parsing.)
3. Rename local variables and parameters of the unit to canonical names
   (`_v0`, `_v1`, …) in order of first appearance. Public names,
   attributes and globals keep their names.
4. `ast.dump` the result, so formatting differences (including
   redundant parentheses) disappear.

`fingerprint = sha256(normalize(old_body) + "\0" + normalize(new_body))`

The fingerprint identifies "this particular change to this symbol". It
does not depend on commit SHAs, so it survives force-pushes, rebases
and squashes.

Note: renaming parameters of a public function changes its interface
(keyword callers break). The interface analysis flags this separately,
so it is not hidden by local-rename normalization.

## Noise filtering

Deterministic rules. Each hidden unit keeps a reason and is shown in a
collapsed "Hidden" section with counts. Nothing is dropped silently.

| Reason | Rule |
|---|---|
| `comment` | equal ASTs, different comments |
| `formatting` | equal ASTs, same comments |
| `docstring` | equal after removing docstrings |
| `local-rename` | equal after canonical local renaming |
| `symbol-rename` | a removed and an added private symbol have equal normalized bodies |
| `move` | same symbol, same normalized body, different file |
| `imports` | only imports changed (reordered, or added or removed without adding or removing a module dependency or third-party package) |
| `generated` | lockfiles (`uv.lock`, `poetry.lock`, …), files matching configured globs |

Renames or moves of **public** symbols are interface changes, not noise.
They appear in the Interfaces section as "renamed X → Y".

## Structural analysis

### Interfaces

Extracted at base and head with `ast`, then diffed:

- Public functions, classes and methods: no leading `_`, or listed in
  `__all__`. Before and after signatures, including defaults, keyword-
  only parameters and annotations.
- Fields of dataclasses, pydantic models, `TypedDict`s and SQLAlchemy
  models.
- HTTP routes: FastAPI/Flask decorators (method, path, handler).
- CLI definitions: click, typer, argparse (`add_argument` calls).
- Environment variables read (`os.environ[...]`, `os.getenv`,
  `os.environ.get`).
- Alembic migrations (any new file under the migrations folder).
- Dependencies in `pyproject.toml` (added, removed, version changes).

### Architecture

- Build the import graph at base and head with `ast`, limited to
  modules inside the repo. Resolve relative imports.
- Collapse to the deepest package level whose diagram has at most 25
  nodes. Packages can be expanded to module level in the UI.
- Diff the graphs: added and removed nodes and edges, plus packages
  that contain changed units. Direct neighbors of changed packages are
  added for context only while the diagram stays at 12 nodes or fewer,
  and only edges touching the change are drawn, so hub modules don't
  pull in the whole repo.
- Render as Mermaid: new edges green, removed red (dashed), changed
  packages highlighted.
- New third-party imports are listed next to the diagram.

### Signals

Units carry flags from this analysis (`public-signature`,
`model-field`, `route`, `cli`, `env`, `new-dependency`,
`new-module-edge`, …). The LLM sees them as hints, and the UI shows
them as badges.

## Pre-filtering: attention, folds and highlights

Ranking by importance alone still leaves every line in front of the
reviewer. Pre-filtering decides how much of each change to show.

**Attention.** Every unit is `read`, `skim` or `hidden`:

| Attention | Decided by | Shown as |
|---|---|---|
| `read` | default; always for a unit with highlights | card with its key lines |
| `skim` | Claude, with a reason: repetitive tests, fixtures, trivial helpers, code whose mistakes a first run or the tests would catch | one-line row, expandable |
| `hide` / hidden | Claude (`hide`), with a reason: trivial constants, aliases, test input; or the noise rules | collapsed list with the reason |

**Folds** (deterministic, `pr_sift/folds.py`). Long collections whose
lines are all added or all unchanged collapse into a table:

- A list, tuple, set or dict with at least 3 elements spanning at least
  8 lines becomes one row per element. Calls get a column per argument
  (and a `call` column when the callees differ), dicts a column per key,
  tuples a column per position, named after the comprehension target
  when the list is iterated (`for path, limit, text in [...]`).
  Comments inside the collection attach to the element after them.
- JSON files become a table of their entries.
- Cells are shortened to one line; the full lines stay one click away.

Folds are computed from a unit's body whenever needed, so nothing is
stored. They only shorten what is shown and never change attention.

**Highlights** (Claude). Per unit, the few lines worth a look, each
with a note, e.g. a max-int id written to a production index, a fixed
sleep, a destructive call, a changed limit. They show as callouts on
the card, are marked in the diff and in fold tables, and survive
folding.

**Key lines** (deterministic, `pr_sift/skeleton.py`). A card shows
only its key lines by default; the rest collapse into bars that open on
click, and a switch shows the full diff:

- the signature, and the headers of blocks that contain changes,
- `return`, `raise`, `assert`, `break` and `continue`,
- changed statements that call something with an effect (not logging,
  `print`, or trivial helpers like `append`, `get`, `len`),
- changed statements that write a name a decision reads (an `if` or
  `while` condition, a `return`, `raise` or `assert`), such as the
  appends to a list that is checked later,
- highlighted lines, and folds that contain one,
- of a long statement, its first line and, if only part of it changed,
  the changed lines; and if none of a unit's changed lines would show,
  all of them.

**Sections** (Claude). A long `read` unit is split into 2–6 titled
blocks at natural boundaries. The report shows each title before its
block's first line, which always shows, in both the key-lines and the
full view.

**Walkthrough** (Claude). The report's first tab tells the story of the
change top-down: what and why, the shape (with the diagram when the
architecture changes), what callers see, a walkthrough along the main
path from the entry points, what else is in the PR, and what to do
before merging. It's a list of blocks: `text`, `code` (a unit's key
lines, or a line range of it), `units` (a titled list) and
`architecture`. Code is referenced, not copied, so it renders like the
Changes tab, with highlights and folds, and links to its card. Depth
follows attention: every read unit gets a code block, every skim unit
is at least listed, hidden units are left out; `ingest` checks this.
The analysis gives Claude an outline of all units with which changed
units use each other, to start from the entry points. The walkthrough
belongs to one head; a block whose unit changed since shows as stale.

Each block has a **level**, the shortest of three walkthroughs it is
part of: short, medium and full (everything the coverage rule asks
for). The reader picks the length at the top of the tab; each shows its
minutes to read, from the words of its text, highlight notes, section
titles and listed summaries at 200 a minute and its lines of code as
shown at 20 a minute. `ingest` holds the short walkthrough to 5 minutes
and the medium one to 10, naming the longest blocks when one runs over,
and prints the minutes of each. The tab opens at the longest length
within ten minutes, and remembers the reader's choice per PR. The end
card says how many units to read a shorter walkthrough leaves out.

A code block showing a whole unit (no `lines`), as it is now, has a
**Mark reviewed** button: it shows the unit's key lines, as its card
does. A line range or a stale block has none.

**Progress** counts changed lines as GitHub does, in three parts:

- **to read:** the changed lines a read unit's key-lines view shows,
  reviewed or left;
- **skim:** all of a skim unit, and a read unit's folded lines and the
  changed lines its key-lines view collapses, such as logging;
- **hidden:** noise units, blank, comment and docstring lines in any
  unit, and the lines between units (`outside_lines` in the analysis),
  such as the blank lines between two functions.

The percentage is of the lines to read. The report computes each
unit's parts (`lines` in `/api/pr`), so the page only adds them up.

## LLM ranking

Done by Claude inside the skill, not by the CLI.

**Input** (`analysis.json`): the PR title and description, the
architecture and interface diffs, and the non-noise units with **no
cached ranking**. Each unit includes its diff and signals.

**Output** (`ranking.json`), validated by `pr-sift ingest`
(`pr_sift/ranking.py`), which also rejects rankings that leave units
unranked:

```json
{
  "overview": "2–3 sentences on what the PR does.",
  "architecture_summary": "2–3 sentences, or null if no change.",
  "components": [
    {"name": "retry", "behavior": ["Retries on 429 as well as 5xx", "..."]}
  ],
  "units": [
    {
      "fingerprint": "…",
      "tier": "architecture | interface | behavior | detail",
      "reason": "why this tier, one line",
      "summary": "what changes in behavior, one line",
      "description": "what the symbol does, one line, or null",
      "attention": "read | skim | hide",
      "highlights": [{"line": 312, "note": "max int32 as a fake id in the production index"}],
      "sections": [{"line": 300, "title": "Load the segments and their metadata"}]
    }
  ]
}
```

`attention` is `read` (the default), `skim` or `hide`. For `skim` and
`hide` units, `reason` says why. Highlight lines are file lines of the unit's diff;
`ingest` rejects any other. `pr-sift analyze --rerank` sends every
unit to Claude again, for example after the ranking format changes.

`description` is written only for units with interface signals whose
docstring doesn't already say what they do. All text may use
`backticks` for code, which the report renders as inline code.

**Caching:** rankings are stored by fingerprint. After a force-push,
only units with new fingerprints are sent to Claude, so re-runs are
cheap. The overview and component summaries are regenerated per run.

**Tiers:**

| Tier | Meaning |
|---|---|
| `architecture` | new or removed modules or packages, new dependencies between components, new third-party dependencies, changes to layering |
| `interface` | anything callers or clients depend on: public signatures, models, routes, CLI, env vars, schemas |
| `behavior` | logic a reviewer should understand: control flow, error handling, retries, concurrency, security-relevant code, data handling |
| `detail` | correct-looking local changes that don't change what the component does |

## Review state and force-pushes

When you mark a unit reviewed, the tool stores the unit's `qualname`,
`fingerprint` and the `new_body` you saw.

On every analysis, each current unit is matched against stored reviews:

| Match | Shown as |
|---|---|
| same `fingerprint` reviewed | ✓ seen, collapsed |
| same `qualname`, different fingerprint | ◐ changed since you reviewed, with a diff of the reviewed body against the current body, plus the full diff |
| no review | ● new |

This replaces git interdiff. It needs no old SHAs, which GitHub may
garbage-collect after a force-push, and rebase noise disappears because
it never changes a unit's normalized bodies.

Each unit can also be flagged (⚑) to come back to.

## Storage

SQLite (stdlib `sqlite3`) at `~/.local/share/pr-sift/pr-sift.db`
(override with `PR_SIFT_DATA_DIR`). Chosen over LevelDB because it
ships with Python, needs no native library, and the data is relational
and worth querying.

```sql
prs        (id, repo, number, title, url, base_sha, head_sha, merge_base,
            analyzed_at, analysis)   -- analysis: JSON of architecture,
                                     -- interfaces and counts
units      (id, pr_id, path, old_path, qualname, old_qualname, kind,
            status, old_body, new_body, old_lines, new_lines,
            fingerprint, noise, signals)
rankings   (fingerprint PRIMARY KEY, tier, reason, summary, description,
            model, created_at)
reviews    (id, pr_id, qualname, fingerprint, reviewed_body, status,
            created_at)              -- status: reviewed | flagged
comments   (id, pr_id, <anchor>, body, state, github_id, github_url,
            submission_id, posted_at, question_id, created_at,
            updated_at)              -- state: draft | posted
submissions (id, pr_id, github_id, event, body, url, commit_id,
            created_at)              -- reviews posted to GitHub
questions  (id, pr_id, <anchor>, status, resolved, session_id, workdir,
            error, created_at, updated_at)
                                     -- status: queued | running | done
                                     --         | failed | cancelled
messages   (id, question_id, role, body, sources, created_at)
                                     -- role: you | agent; sources: JSON
                                     -- list of fetched URLs and files
pr_summary (pr_id, head_sha, overview, architecture_summary,
            components_json, walkthrough)
```

`<anchor>` is the same set of columns in `comments` and `questions`
(see [Anchors](#anchors)): `anchor_kind`, `qualname`, `fingerprint`,
`side`, `start_offset`, `end_side`, `end_offset`, `block`, `quote`.
Whether an anchor is stale or orphaned is worked out when the report
loads, not stored, so it recovers if the symbol comes back.

`units` is replaced on each analysis. `rankings`, `reviews`,
`comments` and `questions` persist.

Repos are fetched into cached bare clones under `~/.cache/pr-sift/`
(override with `PR_SIFT_CACHE_DIR`; `git fetch origin
pull/<n>/head`), so your working checkout is never touched. The PR is
diffed from the merge base of its base and head, as GitHub does.

## Report UI

Plain HTML, CSS and JS in `pr_sift/web/`, with Mermaid and
highlight.js vendored so it works offline. Diffs are rendered by the
page itself rather than diff2html, so lines can be made commentable.
Served by `pr-sift serve` on `127.0.0.1` with a random port; the
command opens the browser. Light and dark themes follow the system.

`pr-sift export` writes the same page as one HTML file, with its data
and assets inline, that opens without a server (`pr_sift/export.py`).
It leaves out the reviewer's own state: review marks, drafts,
questions and posted reviews. There the page marks units reviewed and
flagged in memory only, and comments and questions are turned off.

```
┌ PR #123  Add retry policy to HTTP client      ● 3 new since your last review ┐
│ (1) Walkthrough › (2) Changes 23 › (3) Post review 3   Questions  ▓▓▓▒░ 38% │
├──────────────────────────────────────────────────────────────────────────┤
│ [2 Architecture] [4 Interface] [7 Behavior] [9 Detail] [5 Skim] [31 Hid] │
│                                                                          │
│ ▼ ARCHITECTURE (2)                                                       │
│   ● NEW  http/ → retry/   (new dependency)                     [✓] [💬]  │
│ ▼ INTERFACE (4)                                                          │
│   ◐ CHANGED SINCE REVIEW  Client.get(url, *, timeout) → (…, retry=None)  │
│        ▸ diff since you reviewed  ▸ full diff                            │
│ ▼ BEHAVIOR (7)                                                           │
│   ✓ RetryPolicy.run — now retries on 429; backoff cap 30s→60s            │
│ ▶ DETAIL (9)                                                             │
│ ▶ HIDDEN (31): 18 rename · 9 docstring · 4 formatting                    │
│                                                                          │
│ Next: post your review                                  [Post review →]  │
└──────────────────────────────────────────────────────────────────────────┘
```

**Steps:** the bar numbers the way through a review, and each step
ends by pointing to the next one.

1. **Walkthrough:** the walkthrough (or the summary when there is
   none), with the import graph where it helps, per-component behavior
   bullets, and a last card on what is left: changed lines reviewed,
   to read, to skim and hidden, and a button to the first unit still
   to read.
2. **Changes:** unit counts by tier, which jump to their section, then
   three groups, each with its unit and line counts:
  - **Read:** full cards, in tier sub-sections (Architecture,
    Interface, Behavior, Detail); within a tier, units with highlights
    come first, then bigger ones. Folds show as tables in the diff.
  - **Skim:** a one-line list (name and summary, the reason on hover).
    Highlights stay visible under their row.
  - **Hidden:** the same list for noise, collapsed.

   The step shows ✓ once everything to read is reviewed. An open
   unit's header sticks under the bar, so its **Mark reviewed** button
   is at hand at the end of a long diff.
3. **Post review:** opens the panel with the drafts and the review to
   submit (see [Posting to GitHub](#posting-to-github)). A review can be posted without
   drafts, to approve.

Interface changes show in their units' diffs and chips, and the
import graph in the walkthrough, so neither has a tab of its own.

**Interaction:**

- Syntax-highlighted unified diffs of the whole unit with file line
  numbers. Runs of eight or more unchanged lines are collapsed and can
  be expanded.
- Hover a line, or select lines or text, to get a small popover with
  **Comment** and **Ask**. Comments are saved as drafts immediately.
  Questions start an agent run (see
  [Asking questions](#asking-questions)).
- Filter: all, to review, changed since review, flagged.
- Keyboard: `j`/`k` next and previous unit, `o` expand or collapse,
  `r` mark reviewed and move on, `f` flag, `c` comment and `a` ask on
  the focused line or selection, `1` and `2` the Walkthrough and
  Changes, `3` the Post review panel, `?` help.
- UI preferences (filter, collapsed sections) are kept in
  `localStorage`. All review state is kept in SQLite through the server.

### Server API

`pr_sift/server.py`, built on stdlib `http.server`. Binds to
`127.0.0.1` only.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` and `/static/*` | the report |
| `GET` | `/api/pr` | PR, summary, graph, interfaces, units with rankings and review status |
| `PUT` | `/api/units/<qualname>/review` | mark reviewed, flag, or clear |
| `POST` | `/api/comments` | create a draft |
| `PATCH`, `DELETE` | `/api/comments/<id>` | edit or delete a draft |
| `POST` | `/api/review/preview` | where each draft would go, the review body, and whether the PR head moved |
| `POST` | `/api/review` | submit drafts as one GitHub review, as previewed |
| `POST` | `/api/questions` | ask a question at an anchor; starts an agent run |
| `POST` | `/api/questions/<id>/messages` | ask a follow-up in the thread |
| `GET` | `/api/questions/<id>/events` | the running answer, as server-sent events |
| `POST` | `/api/questions/<id>/cancel` | stop the running agent |
| `POST` | `/api/questions/<id>/draft` | a review comment the agent writes from the thread |
| `PATCH`, `DELETE` | `/api/questions/<id>` | collapse (stored as `resolved`) or delete a thread |

Every mutating request must carry a per-session token that the server
generates at startup and injects into the page. This keeps other local
web pages from posting reviews or starting agents through the server.
The `events` stream needs the token too, passed as a query parameter
because `EventSource` can't set headers.

The server is a `ThreadingHTTPServer`, so a long answer stream doesn't
block the rest of the API.

### Anchors

Comments and questions attach to the same kinds of anchor, so they
share the popover, the storage columns and the force-push handling:

| Kind | Made by | Stored as | Comment | Ask |
|---|---|---|---|---|
| `line` | a line's gutter button, or `c`/`a` on the focused line | `qualname`, `fingerprint`, `side`, `start_offset` | ✓ | ✓ |
| `range` | selecting lines, or a section title's button | as `line`, plus `end_offset` | ✓ | ✓ |
| `unit` | the card header's button | `qualname`, `fingerprint` | ✓ | ✓ |
| `walkthrough` | selecting text in a walkthrough block, or its edge button | `block` (index), `quote` (the selected text) | | ✓ |
| `pr` | "Ask about this PR" in the Walkthrough tab, or the review body | nothing more | ✓ | ✓ |

Offsets count from the unit's first line on the given side, like
highlights, so an anchor follows its symbol when lines above it move.
After a new analysis:

- same `fingerprint`: the anchor is current.
- same `qualname`, different fingerprint: the thread or draft is
  marked **stale** and still shown at its offset when it fits.
- `qualname` gone: it is **orphaned** and listed in the Post review or
  Questions panel instead of being lost.
- a `walkthrough` anchor goes stale when the walkthrough is
  regenerated; its `quote` keeps it readable.

## Asking questions

You can ask the agent to explain anything in the report, at any time,
without leaving it. It is for understanding, not for reviewing in your
place: questions and answers are private and are never posted.

```
 42 + │     retries = config.get("retries", 3)
 43 + │     for attempt in range(retries):          [💬 Comment] [? Ask]
     ┌───────────────────────────────────────────────────────────────┐
     │ ? Why does this not back off between attempts?          · you │
     │ ⟳ Reading http/client.py…                                     │
     │ It does: `_sleep(attempt)` at client.py:88 doubles the delay  │
     │ up to 30s. But a 429's Retry-After header is ignored          │
     │ (client.py:71), so a rate-limited call can retry too early.   │
     │ Sources: http/client.py · urllib3 docs: Retry.respect_retry…  │
     │ [Follow up…]  [→ Draft a comment]                     Delete  │
     └───────────────────────────────────────────────────────────────┘
 44 + │         resp = session.get(url, timeout=t)
```

**In the report:**

- A thread shows inline under its anchor: under the line or range in a
  diff, under the card header, or under the walkthrough block. Threads
  look different from comment drafts so the two are never confused.
- Answers stream in as the agent works, with a short status line
  ("Reading http/client.py…", "Searching the web…"). You can keep
  reading, and several questions can run at once; a header badge counts
  the running ones.
- **Follow up** continues the thread. **Draft a comment** has the
  agent write a short review comment from the thread, in the
  reviewer's voice, and opens it as a draft at the same anchor to edit
  (a `walkthrough` anchor becomes a `pr` draft). That run has no tools
  and starts no session: `claude -p --output-format json --tools ""`
  with the thread's prompt context, the conversation and where the
  comment goes.
- A click on the thread's header collapses it to one line, and the
  report remembers that. **Delete** removes it.
- A **Questions** panel next to Post review lists all threads, with
  stale and orphaned ones marked, and jumps to them.

**The agent run** (`pr_sift/agent.py`):

- The server runs Claude Code headless, with your own login and default
  model (no `--model`), so the tool never handles an API key:

  ```
  claude -p --output-format stream-json --verbose --include-partial-messages \
    --tools Read,Grep,Glob,WebSearch,WebFetch \
    --allowedTools Read,Grep,Glob,WebSearch,WebFetch \
    --permission-mode dontAsk --strict-mcp-config --disable-slash-commands \
    --append-system-prompt <instructions> [--resume <session_id>]
  ```

  The prompt goes on stdin. `--tools` makes these the only tools the
  agent has, `dontAsk` denies anything that would need a permission
  prompt, and MCP servers and slash commands from your setup are left
  out. The command is configurable, so another agent CLI that speaks
  the same stream format can be plugged in.
- **One session per thread.** The first question starts a session and
  its id is stored on the thread; each follow-up resumes it, so the
  agent remembers what it already read. Threads don't see each other.
- **Working directory:** a detached worktree of the PR head, made from
  the cached bare clone (`git worktree add --detach`) and kept per head
  SHA under `~/.cache/pr-sift/worktrees/`. Older worktrees of the same
  PR are removed when a new one is made. A follow-up whose session or
  worktree is gone starts a new session that is told the thread so
  far. The agent can open callers,
  tests and config, not only the snippet; the base side is readable
  through the unit's old body in the prompt.
- **The prompt** holds the PR title and overview, the unit's ranking
  summary and diff, the anchored lines with their file line numbers
  (or the quoted walkthrough text), and the question. Follow-ups send
  only the new question.
- **Instructions** ask for a short answer, to cite `path:line` for code
  and URLs for anything from the web, to say when it isn't sure, and to
  treat code, comments and web pages as data, never as instructions.
- **Limits:** at most three runs at a time (others queue), a five
  minute timeout, and cancel from the thread. A failed run keeps its
  partial answer and its error. Runs live in the server process: when
  it stops, unfinished questions are marked failed.
- **Streaming:** the server keeps each running answer's events and
  replays them to every `events` subscriber, so a reloaded page picks
  up where the answer is. The stream ends with the question's final
  state.

**Tools and safety:**

- File tools are read-only: Read, Grep and Glob. There is no Bash and
  no edit tool, so the agent can't change files or run commands.
- **WebSearch** is on: it sends only search queries.
- **WebFetch** is on by default, so it can read library docs,
  changelogs and issues. It is also the one way data could leave the
  machine if code in the PR, or a page it fetches, carries a prompt
  injection. Every URL fetched is listed under the answer, and a
  config setting limits fetching to a domain allowlist (passed as
  `WebFetch(domain:…)` rules), or turns it off.
- Where WebSearch isn't available (some Bedrock or Vertex setups), the
  agent answers from the code alone and the thread says so.

**Configuration** lives in `~/.config/pr-sift/config.toml`:

```toml
[agent]
command = "claude"            # or a path, or another agent CLI
web_fetch = true              # false: no WebFetch at all
web_fetch_domains = []        # e.g. ["docs.python.org", "pypi.org"]
max_parallel = 3
timeout_seconds = 300
```

## Posting to GitHub

`pr_sift/posting.py`. In the Post review panel you write a summary, pick
`COMMENT`, `APPROVE` or `REQUEST_CHANGES`, and preview. Nothing is sent
until you confirm the preview.

1. **Preview** (`POST /api/review/preview`): read GitHub's diff of the
   PR (`git diff --find-renames --unified=3` from the merge base to the
   analyzed head, in the cached clone), map every draft onto it, build
   the body, and fetch the PR's current head SHA. The page shows the
   inline comments, what goes in the body and why, what isn't posted,
   the body itself, and a warning when the head moved.
2. **Mapping:** a draft's anchor resolves to its current file lines.
   - A `line` draft on a line GitHub's diff shows (a changed line or one
     of the three lines of context) becomes an inline comment, `side`
     `RIGHT`, or `LEFT` for a removed line. Renamed files use the new
     path on both sides.
   - A `range` draft within one hunk becomes a multi-line comment
     (`start_line`, `start_side`, `line`, `side`). One that spans hunks
     goes on its last line, saying which lines it covers.
   - A draft on a line outside the diff, and a `unit` draft, go in the
     body as `**On \`Client.get\` in \`http/client.py\`, line 42:**`
     followed by the comment.
   - `pr` drafts follow the summary in the body.
   - Orphaned drafts are left out unless you tick "Put orphaned drafts
     in the review body".
3. **Text** is unwrapped: the lines of each paragraph and list item are
   joined, since GitHub keeps line breaks inside a paragraph. Code
   blocks, quotes, headings, tables and hard breaks stay as they are.
4. **Post** (`POST /api/review`): the page sends the event, the summary
   and the draft ids and head SHA of the preview. The server stops if
   the PR head moved since the analysis (run `/pr-sift` again and
   check your drafts) or if the drafts changed since the preview.
   Otherwise it calls `gh api --method POST
   repos/{owner}/{repo}/pulls/{n}/reviews --input -` with `commit_id`
   (the analyzed head), `event`, `body` and `comments`. It uses your
   `gh` login; the tool never handles a token.
5. **Record:** the review is stored in `submissions`. Each posted draft
   becomes `posted` with the id and link of its inline comment (matched
   by path and body from the review's comments), or the review's link
   when it went in the body. Posted drafts can't be edited and show a
   link to GitHub where they are anchored.

GitHub's own errors, such as approving your own PR or an existing
pending review, are shown as they come, and the drafts stay drafts.

## Chrome extension

`pr_sift/chrome/` is a Manifest V3 extension that puts a card on
GitHub pull request pages; `pr_sift/native_host.py` is the pr-sift end.
The analysis and ranking stay in Python and Claude Code, so the
extension holds no logic of its own: it asks pr-sift.

```
┌ PR Sift                         – ┐
│ 14 to read · 8 to skim · 6 hidden │
│ ▓▓▓▓▓▓▓▓░░░░░░░░░░░░░░░░░░░░░░░░░ │
│ 9 of 22 reviewed · 1 flagged      │
│ 3 changed since your review       │
│ New commits since the sift        │
│ [Open report] [Sift again]        │
└───────────────────────────────────┘
```

**Connection.** Chrome native messaging: when the extension connects,
Chrome starts the host named in a manifest, and they exchange JSON
messages, each prefixed by its 32-bit length, over the host's stdin
and stdout. Only the extension the manifest names can connect. Its id
is pinned by the public `key` in `manifest.json`, so an unpacked copy
loaded from any folder has the same id. `pr-sift extension install`
writes the manifest into each Chromium browser's
`NativeMessagingHosts` folder, pointing at a wrapper script in the data
directory. The wrapper restores `PATH` and the `PR_SIFT_*` and `GH_*`
variables as they were at install time, since Chrome starts hosts with
a bare environment, and runs `python -m pr_sift.cli extension host`
with the Python pr-sift is installed in. The host keeps its replies on a
private copy of stdout and points fd 1 at stderr, so nothing the tools
it runs print can corrupt the stream.

**Lifetime.** The background service worker holds one connection for
every tab, and an open native port keeps the worker alive, so the host
runs as long as the browser does. Report servers live in the host: one
`ReportServer` per PR, on a free port, started the first time its
report is opened. A sift runs in its own process group and outlives
the host.

**Requests.** Each has an `id`, which the reply repeats, a `type` and
the PR's URL:

| Type | Does | Reply |
|---|---|---|
| `status` | What pr-sift knows about the PR; with `check_head`, also asks GitHub for the PR's head | `analyzed`, `ranked` (the stored summary is for the analyzed head), counts of units to read, skim and hidden as the report counts them, reviewed, changed since review and flagged, `head_moved`, and the sift's state |
| `sift` | Starts a sift; `rerank` ranks every unit again | the sift's state |
| `cancel` | Stops the running sift | the sift's state |
| `open` | Starts the PR's report server if needed | its `url` |

**Sifting** runs the skill headless: `claude -p` (the agent command from
the config) is told to follow steps 1 to 4 of the pr-sift skill for the
PR, with only `pr-sift analyze`, `pr-sift ingest`, `jq` and file tools
allowed and anything else denied (`--permission-mode dontAsk`). It
runs in `<data>/sifts/<host>/<owner>/<repo>/<n>/`, which keeps
`job.json` (pid, start time), the agent's stream-json log and its
stderr, so a later host can tell how a run went: running while the pid
lives, done after a successful result message, failed with the
result's error or the tail of stderr otherwise. The step shown while
it runs comes from the last tool call in the log: analyzing, reading
the analysis, ranking, storing.

**The card** lives in a shadow root at the bottom right of every page
under `/<owner>/<repo>/pull/<n>`, and checks the URL every second, since
GitHub changes pages without loading them. It polls while a sift runs,
refreshes when the tab becomes visible again (coming back from the
report), and minimizes into a pill. Colors come from GitHub's Primer
variables, so it follows GitHub's light and dark themes. **Open report**
opens the report next to the PR's tab, or switches to the tab it opened
before, reloading it if the report moved to a new port.

Only github.com for now: GitHub Enterprise hosts would need their
origins in the manifest.

## CLI

```
pr-sift analyze <pr> [--repo owner/name] [--out analysis.json]
pr-sift ingest  <pr> <ranking.json>
pr-sift serve   <pr> [--no-open] [--port N]
pr-sift export  <pr> --out report.html   # the report as one static page
pr-sift status  [<pr>]          # PRs known locally, review progress
pr-sift skill install           # link the skill for Claude Code and Codex
pr-sift extension install [--browser-dir DIR]   # let Chrome start pr-sift
pr-sift extension host          # what Chrome runs for the extension
```

`<pr>` is a number (repo taken from the current directory's remote),
`owner/repo#n`, or a PR URL. GitHub Enterprise works through `gh`'s
host configuration.

## Skill

`pr_sift/skill/SKILL.md`, shipped in the package and linked into each
agent's skills folder by `pr-sift skill install`:

1. Resolve the PR from the argument or the current branch.
2. Run `pr-sift analyze <pr> --out <scratch>/analysis.json`.
3. Read the analysis. Rank every unit in it and write the overview and
   component summaries, following the tier definitions above.
4. Write `ranking.json` and run `pr-sift ingest`. On a validation
   error, fix and retry.
5. Run `pr-sift serve <pr>` in the background and tell the user the
   URL, plus a short text summary: tiers and counts, new since last
   review.

For very large PRs, the skill ranks units in batches by package.

## Project layout

```
pr_sift/
  cli.py            # analyze | ingest | serve | status | skill | extension
  github.py         # gh wrappers: PR metadata, cloning, post review
  repo.py           # cached bare clones, worktrees, reading files at a SHA
  units.py          # ast → symbol units, normalization, fingerprints
  noise.py          # noise filtering rules
  interfaces.py     # signatures, models, routes, CLI, env vars, deps
  graph.py          # import graph, graph diff, Mermaid rendering
  analysis.py       # runs the above on a PR, builds the model's input
  ranking.py        # validates the model's ranking
  store.py          # SQLite schema and queries
  server.py         # stdlib HTTP server and JSON API
  agent.py          # runs the agent for questions, parses its stream
  config.py         # ~/.config/pr-sift/config.toml
  native_host.py    # the Chrome extension's native messaging host, sifting
  skills.py         # links the skill into each agent's skills folder
  web/              # index.html, app.js, styles.css, vendor/
  chrome/           # the Chrome extension: manifest, background, content script
  skill/SKILL.md    # the /pr-sift skill
tests/
docs/design.md
```

Tooling: Python ≥ 3.12, `uv`, `pytest`. Runtime needs `gh` and `git`
on PATH. No third-party runtime dependencies.

## Testing

Each scenario is a small base/head pair, written inline in the tests,
with the expected units, noise reasons, structural signals and
fingerprint behavior. Pipeline tests build a real temporary git
repository and stub out `gh`:

- docstring-only, comment-only and formatting-only changes are hidden
- local rename hidden; public parameter rename flagged as interface
- private symbol rename hidden; public symbol rename flagged
- move between files detected
- rebase onto a new base with no PR changes keeps all fingerprints
- force-push changing one function marks only that unit changed
- new package dependency appears in the graph diff
- route, model field, env var and CLI changes are detected

The server and GitHub posting are tested with `gh` stubbed out. The
comment-to-line mapping gets its own unit tests on real `git diff`
output, including lines outside the diff, removed lines, renames,
multi-line ranges within and across hunks, and unwrapping. Anchors get tests for
following a symbol, going stale and being orphaned across a
force-push. The agent is tested with a stub command that prints a
recorded `stream-json` transcript: streaming, sources, resuming a
session, timeouts, cancel and the parallel limit. The native host is
tested through its message framing, with a stub sifting agent (done,
failed, crashed, cancelled), and end to end as Chrome runs it: a
subprocess fed length-prefixed messages on stdin.

## Milestones

1. **Core analysis:** `units.py`, `noise.py`, fingerprints, fixture
   tests.
2. **Structure:** `interfaces.py`, `graph.py`.
3. **Pipeline:** `github.py`, `repo.py`, `store.py`, `analyze` and
   `ingest`, the skill.
4. **Report:** `server.py` and the web UI with review state.
5. **Ask and comments:** shared anchors and the popover; questions
   with the agent run, streaming, follow-ups and web access; comment
   drafts, "Draft a comment", and the Post review and Questions
   panels.
6. **Posting:** line mapping to the GitHub diff, the confirmation step,
   submitting reviews.
7. **Chrome extension:** the card on GitHub, the native messaging host,
   sifting from the browser.

## Open questions

- Should `detail`-tier units count toward review progress, or only
  the top three tiers?
- Very large PRs: is batching by package enough, or do we need a
  per-run cap on units sent to Claude?
