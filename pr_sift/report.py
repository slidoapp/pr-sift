"""Build the data the report page shows for one PR."""

import ast
import json
import re
import textwrap

from pr_sift.diffs import diff_rows
from pr_sift.folds import Fold, find_folds
from pr_sift.skeleton import skeleton_lines
from pr_sift.ranking import to_lines
from pr_sift.store import Store
from pr_sift.units import DEFS, module_name

REVIEWED, FLAGGED = "reviewed", "flagged"
# Lines shown around a highlight in the key-lines view of files without
# a skeleton, as the page shows them (KEY_CONTEXT in app.js).
KEY_CONTEXT = 2
# Runs of unchanged lines the page collapses (GAP_MIN, GAP_KEEP in app.js).
GAP_MIN, GAP_KEEP = 8, 3
# Reading speeds for the walkthrough's time estimate: prose, and lines
# of code read to understand them.
WORDS_PER_MINUTE = 200
CODE_LINES_PER_MINUTE = 20
DIAGRAM_WORDS = 50  # what reading the architecture diagram is worth
# The walkthrough opens at its longest level that fits in this.
WALKTHROUGH_MINUTES = 10
LEVELS = {1: "Short", 2: "Medium", 3: "Full"}
# The longest the short and medium walkthroughs may take to read; ingest
# holds Claude to them. The full one has no limit.
LEVEL_MINUTES = {1: 5, 2: 10}


def page_data(store: Store, pr_id: int) -> dict:
    pr = store.pr_by_id(pr_id)
    analysis = json.loads(pr["analysis"] or "{}")
    summary = store.summary(pr_id)
    units = store.units(pr_id)
    rankings = store.rankings(u["fingerprint"] for u in units)
    reviews = store.reviews(pr_id)
    reviewed = {r["qualname"]: r for r in reviews if r["status"] == REVIEWED}
    flagged = {r["qualname"] for r in reviews if r["status"] == FLAGGED}
    reviewed_fingerprints = {r["fingerprint"] for r in reviewed.values()}

    interfaces = analysis.get("interfaces", [])
    views = [unit_view(u, rankings.get(u["fingerprint"]), reviewed, reviewed_fingerprints, flagged) for u in units]
    blocks = walkthrough(summary, views) if summary else []
    owner_repo = pr["repo"].split("/", 1)[1]
    return {
        "pr": {
            "id": pr["id"],
            "repo": owner_repo,
            "number": pr["number"],
            "title": pr["title"],
            "url": pr["url"],
            "head_sha": pr["head_sha"],
            "analyzed_at": pr["analyzed_at"],
        },
        "summary": (
            {
                "overview": summary["overview"],
                "architecture_summary": summary["architecture_summary"],
                "components": json.loads(summary["components"]),
                "walkthrough": blocks,
                "levels": levels(blocks),
                "stale": summary["head_sha"] != pr["head_sha"],
            }
            if summary
            else None
        ),
        "architecture": analysis.get("architecture"),
        "interfaces": interfaces,
        "has_reviews": bool(reviewed),
        "outside_lines": analysis.get("counts", {}).get("outside_lines", 0),
        "units": views,
    }


def walkthrough(summary, views: list[dict]) -> list[dict]:
    """The walkthrough's blocks, each code block marked stale when its
    unit changed or disappeared since the walkthrough was written, and
    each with its level (1 when the walkthrough has none) and how many
    words and lines of code it shows, for the time estimate."""
    blocks = json.loads(summary["walkthrough"] or "[]") if "walkthrough" in summary.keys() else []
    by_name = {u["qualname"]: u for u in views}
    current = {u["qualname"]: u["fingerprint"] for u in views}
    for block in blocks:
        block["level"] = block.get("level", 1)
        block["words"], block["code_lines"] = 0, 0
        if block.get("type") == "text":
            block["words"] = words(block["text"])
        elif block.get("type") == "code":
            block["stale"] = current.get(block["unit"]) != block.get("fingerprint")
            if u := by_name.get(block["unit"]):
                block["words"], block["code_lines"] = code_size(u, block.get("lines"))
        elif block.get("type") == "units":
            block["stale"] = [current.get(n) != f for n, f in zip(block["units"], block.get("fingerprints", []))]
            listed = [by_name[n] for n in block["units"] if n in by_name]
            block["words"] = words(block["title"]) + sum(1 + words(u["summary"] or "") for u in listed)
        elif block.get("type") == "architecture":
            block["words"] = DIAGRAM_WORDS
    return blocks


def words(text: str) -> int:
    """Words of walkthrough text as the page shows it, without its Markdown."""
    text = re.sub(r"\]\([^)]*\)", "]", text)  # a link's URL isn't read
    return len(re.findall(r"\w[\w'’-]*", text))


def code_size(u: dict, lines: list[int] | None) -> tuple[int, int]:
    """The words of highlight notes and section titles a code block of
    unit u shows, and its lines of code: the key lines, or those in the
    line range lines, minus runs of unchanged lines the page collapses."""
    diff = u["diff"]
    if lines is None:
        rows = sorted(key_view_rows(diff, u["key_lines"], u["highlights"], u["sections"], u["folds"]))
        count = len(rows)
    else:
        first, last = lines
        rows = [i for i, row in enumerate(diff) if first <= (row[1] if row[0] == "-" else row[2] or 0) <= last]
        count = run = 0
        for i in rows:
            if diff[i][0] == " ":
                run += 1
            else:
                count += _uncollapsed(run) + 1
                run = 0
        count += _uncollapsed(run)
    shown = {(row[0] == "-", row[1] if row[0] == "-" else row[2]) for row in (diff[i] for i in rows)}
    notes = [h["note"] for h in u["highlights"] if (h.get("side") == "old", h["line"]) in shown]
    titles = [s["title"] for s in u["sections"] if (False, s["line"]) in shown or (True, s["line"]) in shown]
    return sum(words(t) for t in notes + titles), count


def minutes(block: dict) -> float:
    """How long a sized walkthrough block takes to read."""
    return block["words"] / WORDS_PER_MINUTE + block["code_lines"] / CODE_LINES_PER_MINUTE


def level_errors(store: Store, pr_id: int, blocks: list[dict]) -> list[str]:
    """What makes the short or medium walkthrough of blocks take longer
    to read than LEVEL_MINUTES, estimated as the report does, naming the
    longest blocks in it."""
    units = store.units(pr_id)
    rankings = store.rankings(u["fingerprint"] for u in units)
    views = [unit_view(u, rankings.get(u["fingerprint"]), {}, set(), set()) for u in units]
    sized = walkthrough({"walkthrough": json.dumps(blocks)}, views)
    errors = []
    for lv in levels(sized):
        limit = LEVEL_MINUTES.get(lv["level"])
        if limit is None or lv["minutes"] <= limit:
            continue
        longest = sorted(((minutes(b), i) for i, b in enumerate(sized) if b["level"] <= lv["level"]), reverse=True)[:5]
        errors.append(
            f"the {lv['name'].lower()} walkthrough (levels up to {lv['level']}) takes about {lv['minutes']} min to read, "
            f"more than {limit}: move blocks to a longer level or shorten them; the longest are "
            + ", ".join(f"walkthrough[{i}] (~{m:.1f} min)" for m, i in longest)
        )
    return errors


def _uncollapsed(run: int) -> int:
    """How many of a run of unchanged lines the page shows."""
    return min(run, 2 * GAP_KEEP) if run >= GAP_MIN else run


def levels(blocks: list[dict]) -> list[dict]:
    """For each level the walkthrough has, its name and minutes to read,
    counting the blocks of that level and those below; the one to open
    is the longest that fits in WALKTHROUGH_MINUTES, or else the shortest."""
    result = []
    for level in sorted({b["level"] for b in blocks}):
        total = sum(minutes(b) for b in blocks if b["level"] <= level)
        result.append({"level": level, "name": LEVELS.get(level, str(level)), "minutes": max(1, round(total))})
    fitting = [r for r in result if r["minutes"] <= WALKTHROUGH_MINUTES]
    for r in result:
        r["default"] = r is (fitting[-1] if fitting else result[0])
    return result


def unit_view(unit, ranking, reviewed, reviewed_fingerprints, flagged) -> dict:
    """One unit with its ranking, review state and diff rows."""
    qualname = unit["qualname"]
    old_lines, new_lines = json.loads(unit["old_lines"]), json.loads(unit["new_lines"])
    diff = diff_rows(unit["old_body"], unit["new_body"], old_lines, new_lines)
    highlights = to_lines(json.loads(ranking["highlights"] or "[]"), old_lines, new_lines) if ranking else []
    sections = to_lines(json.loads(ranking["sections"] or "[]"), old_lines, new_lines) if ranking else []
    review = reviewed.get(qualname) or reviewed.get(unit["old_qualname"])
    folds = shown_folds(find_folds(unit["new_body"], new_lines, unit["path"]), diff)
    keys = key_lines(unit, old_lines, new_lines, diff)
    attention_ = attention(unit, ranking, highlights)
    if unit["fingerprint"] in reviewed_fingerprints:
        state = "seen"
    elif review:
        state = "changed"
    else:
        state = "new"
    return {
        "qualname": qualname,
        "module": module_name(unit["path"]) if unit["kind"] != "file" else None,
        "old_qualname": unit["old_qualname"],
        "path": unit["path"],
        "old_path": unit["old_path"],
        "kind": unit["kind"],
        "status": unit["status"],
        "fingerprint": unit["fingerprint"],
        "noise": unit["noise"],
        "signals": json.loads(unit["signals"]),
        "tier": ranking["tier"] if ranking else None,
        "reason": ranking["reason"] if ranking else None,
        "summary": ranking["summary"] if ranking else None,
        "description": ranking["description"] if ranking else None,
        "attention": attention_,
        "highlights": highlights,
        "sections": sorted(sections, key=lambda s: s["line"]),
        "folds": folds,
        "key_lines": keys,
        "docstring": doc_line(unit["new_body"] or unit["old_body"]) if unit["kind"] != "file" else None,
        "state": state,
        "flagged": qualname in flagged,
        "language": "python" if unit["path"].endswith(".py") else None,
        "changed_lines": sum(1 for row in diff if row[0] != " "),
        "lines": line_counts(unit, attention_, diff, old_lines, new_lines, keys, highlights, sections, folds),
        "diff": diff,
        "since_review": (
            diff_rows(review["reviewed_body"], unit["new_body"], [], new_lines) if state == "changed" else None
        ),
    }


def attention(unit, ranking, highlights) -> str:
    """hidden for noise; read for anything with a highlight, since a line
    worth a look must not be skimmed past; else what Claude decided."""
    if unit["noise"]:
        return "hidden"
    if highlights:
        return "read"
    return ranking["attention"] if ranking and ranking["attention"] else "read"


def line_counts(unit, attention_, diff, old_lines, new_lines, keys, highlights, sections, folds) -> dict[str, int]:
    """A unit's changed lines by what the reviewer does with them: read
    (the key lines of a read unit), skim (folded or collapsed lines, and
    all of a skim unit) or hidden (noise, and blank, comment and
    docstring lines anywhere)."""
    counts = {"read": 0, "skim": 0, "hidden": 0}
    changed = [i for i, row in enumerate(diff) if row[0] != " "]
    if attention_ in ("hidden", "hide"):
        counts["hidden"] = len(changed)
        return counts
    python = unit["path"].endswith(".py")
    quiet = {
        "-": quiet_lines(unit["old_body"], old_lines, python),
        "+": quiet_lines(unit["new_body"], new_lines, python),
    }
    shown = key_view_rows(diff, keys, highlights, sections, folds) if attention_ == "read" else set()
    folded = {line for f in folds for line in range(f["start"], f["end"] + 1)}
    for i in changed:
        kind, old_line, new_line, _ = diff[i]
        line = old_line if kind == "-" else new_line
        if line in quiet[kind]:
            counts["hidden"] += 1
        elif i in shown and not (kind == "+" and line in folded):
            counts["read"] += 1
        else:
            counts["skim"] += 1
    return counts


def quiet_lines(body: str, lines: list[int], python: bool) -> set[int]:
    """File lines of body that say nothing to review: blank lines and, in
    Python, comment-only and docstring lines."""
    text = body.splitlines()
    quiet = {i for i, line in enumerate(text) if not line.strip() or python and line.strip().startswith("#")}
    if python:
        try:
            tree = ast.parse(textwrap.dedent(body))
        except SyntaxError:
            tree = None
        for node in ast.walk(tree) if tree else ():
            if isinstance(node, (ast.Module, *DEFS)) and ast.get_docstring(node, clean=False) is not None:
                doc = node.body[0]
                quiet.update(range(doc.lineno - 1, doc.end_lineno))
    return {lines[i] for i in quiet if i < len(lines)}


def key_view_rows(diff, keys, highlights, sections, folds) -> set[int]:
    """Indices of the diff rows the key-lines view shows, as the page
    picks them: key lines, section starts, highlighted lines (with a
    little context in files without a skeleton) and folds holding a
    highlight."""
    key_new, key_old = set(keys["new"]), set(keys["old"])
    titles = {s["line"] for s in sections}
    notes = {(h.get("side") or "new", h["line"]) for h in highlights}
    shown = set()
    for i, (kind, old_line, new_line, _) in enumerate(diff):
        line = old_line if kind == "-" else new_line
        if (kind == "-" and old_line in key_old) or (kind != "-" and new_line in key_new) or line in titles:
            shown.add(i)
    context = 0 if key_new or key_old else KEY_CONTEXT
    for i, (kind, old_line, new_line, _) in enumerate(diff):
        if (("old", old_line) if kind == "-" else ("new", new_line)) in notes:
            shown.update(k for k in range(i - context, i + context + 1) if 0 <= k < len(diff))
    for fold in folds:
        if any(fold["start"] <= h["line"] <= fold["end"] for h in highlights):
            shown.update(i for i, row in enumerate(diff) if row[2] is not None and fold["start"] <= row[2] <= fold["end"])
    return shown


def shown_folds(folds: list[Fold], diff: list[list]) -> list[dict]:
    """The folds that can replace lines of this diff: those whose lines
    are all added or all unchanged, with no removed lines between them.
    Each gets the number of changed lines it hides."""
    shown = []
    for fold in folds:
        rows = [i for i, row in enumerate(diff) if row[2] is not None and fold.start <= row[2] <= fold.end]
        if not rows:
            continue
        span = diff[rows[0] : rows[-1] + 1]
        if {row[0] for row in span} in ({"+"}, {" "}):
            shown.append(fold.to_dict() | {"changed_lines": sum(row[0] == "+" for row in span)})
    return shown


def key_lines(unit, old_lines: list[int], new_lines: list[int], diff: list[list]) -> dict[str, list[int]]:
    """The skeleton of a Python unit on both sides of its diff: new file
    lines for added and unchanged rows, old file lines for removed ones."""
    if not unit["path"].endswith(".py"):
        return {"new": [], "old": []}
    top_level = unit["kind"] in ("statement", "imports")
    added = {row[2] for row in diff if row[0] == "+"}
    removed = {row[1] for row in diff if row[0] == "-"}
    new = skeleton_lines(unit["new_body"], new_lines, added, top_level) if unit["new_body"] else set()
    old = skeleton_lines(unit["old_body"], old_lines, removed, top_level) & removed if unit["old_body"] else set()
    # Never hide every change: then the changes themselves are the key lines.
    if (added or removed) and not (new & added or old):
        new |= added
        old = removed
    return {"new": sorted(new), "old": sorted(old)}


def doc_line(body: str) -> str | None:
    """The first line of the docstring of a unit's body, if it has one."""
    try:
        tree = ast.parse(textwrap.dedent(body))
    except SyntaxError:
        return None
    node = tree.body[0] if len(tree.body) == 1 and isinstance(tree.body[0], DEFS) else tree
    doc = ast.get_docstring(node)
    return doc.strip().splitlines()[0] if doc and doc.strip() else None
