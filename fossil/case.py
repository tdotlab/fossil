"""Portable, append-by-new-case investigation records and deterministic replay."""
from __future__ import annotations

import json
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .acquire import AcquisitionError, acquire_local
from .compare import MIN_MATCH, SHINGLE, MAX_PAIRS, MAX_DIFF_WORK, compare
from .inventory import MAX_FILE_TOKENS, MAX_TOTAL_TOKENS, inspect
from .report import render


MAX_HOPS = 4
# Recorded in each case: pairs over the diff work budget are matched from shared anchors (0.6 on), not skipped.
ANCHORED = "anchored 25-token runs"
# Also recorded: how quoted lines are counted (0.7.1 on).
NEWLINES = "newline only"


def key(value: str) -> str:
    return value.removeprefix("https://github.com/").partition("@")[0].lower()


def public_inventory(inv: dict) -> dict:
    return {**inv, "files": [{k: v for k, v in f.items() if k not in {"text", "tokens", "token_lines"}} for f in inv["files"]]}


def save(case: dict, path: Path) -> None:
    # The case is saved after every candidate; replacing whole files means an interruption cannot leave a half-written ledger.
    for name, text in (("case.json", json.dumps(case, indent=2, ensure_ascii=False) + "\n"), ("report.md", render(case))):
        part = path / (name + ".part")
        part.write_text(text, encoding="utf-8")
        os.replace(part, path / name)


def load_case(path: Path, *fields: str) -> dict:
    """The ledger of a saved case, checked for the fields its reader relies on."""
    try:
        case = json.loads((path / "case.json").read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as e:
        raise AcquisitionError(f"{path / 'case.json'} is not a readable case: {e}") from e
    if not (isinstance(case, dict) and {"id", "created_at", "target", *fields} <= case.keys()
            and isinstance(case["target"], dict) and "input" in case["target"]):
        raise AcquisitionError(f"{path / 'case.json'} is not a Fossil case")
    return case


def _only_python_token_count_diff(new_pub: dict, old_pub: dict) -> bool:
    """Detect the Python 3.11 vs 3.12+ PEP 701 f-string tokenization boundary on .py files."""
    if any(new_pub.get(k) != old_pub.get(k) for k in set(new_pub) | set(old_pub) if k != "files"):
        return False
    nf, of = new_pub.get("files", []), old_pub.get("files", [])
    if len(nf) != len(of):
        return False
    saw_py_diff = False
    for a, b in zip(nf, of):
        if a == b:
            continue
        if not str(a.get("path", "")).endswith(".py"):
            return False
        if {k: v for k, v in a.items() if k != "original_tokens"} != {k: v for k, v in b.items() if k != "original_tokens"}:
            return False
        saw_py_diff = True
    return saw_py_diff


def investigate(target: str, candidates: list[str], path: Path, *, discover: bool = False, client=None, max_candidates: int = 4, ai=None, follow_up: Path | None = None, exclude: list[str] = ()) -> dict:
    if path.exists() and any(path.iterdir()):
        raise AcquisitionError("Case directory is not empty; choose a new case directory to preserve prior evidence")
    path.mkdir(parents=True, exist_ok=True)
    case = {"id": uuid.uuid4().hex[:12], "version": __version__, "created_at": datetime.now(timezone.utc).isoformat(),
            "parameters": {"shingle_tokens": SHINGLE, "min_match_tokens": MIN_MATCH, "max_pairs": MAX_PAIRS, "max_diff_work": MAX_DIFF_WORK, "max_file_tokens": MAX_FILE_TOKENS, "max_total_tokens": MAX_TOTAL_TOKENS, "max_candidates": max_candidates, "diff_fallback": ANCHORED, "line_breaks": NEWLINES},
            "comparisons": [], "discovery": [], "leads": [], "limitations": [
                "Analysis is bounded: 1 MB per file, 50 MB per snapshot, 10,000 files; ignored build/dependency directories and non-UTF-8/binary files are not analyzed.",
                "Only supported source extensions are compared. Python uses native tokenization, normalizes quote style and removes docstrings; other languages/Python syntax failures use a heuristic lexer.",
                "Source token limits: 30,000 per file and 200,000 per snapshot. Coverage is measured only within eligible analyzed application files, not the whole repository.",
                "At most 60 candidate file pairs per repository are selected; pairs exceeding 500,000 estimated token-equality operations are matched from shared 25-token anchors instead of a full diff, and recorded; heavy rewrites, short code, and cross-language ports may be missed.",
                "Confidence is a transparent rule-based label, not a statistically calibrated probability.",
                "Local Git-ignored files and obvious credential filenames are excluded. This is not a comprehensive secret scanner; snapshots may contain private source.",
                "License files are reported as evidence; no legal conclusion about license compatibility or compliance is made."]}
    inventories = {}

    def acquire(value: str, label: str, priority: set[str] = frozenset()) -> dict:
        snapshot = path / "snapshots" / label
        if client is not None and not Path(value).expanduser().exists():
            info = client.acquire(value, snapshot)
        else:
            info = acquire_local(value, snapshot)
        inv = inspect(snapshot, priority)
        if priority:
            info["priority_paths"] = sorted(priority)
        info.update(snapshot=snapshot.relative_to(path).as_posix(), inventory=public_inventory(inv))
        inventories[label] = inv
        return info

    case["target"] = acquire(target, "target")
    target_commits = case["target"].get("git", {}).get("commits") or []
    target_newest = max((c["committed"] for c in target_commits if c.get("committed")), default=None) or case["target"].get("metadata", {}).get("pushed_at")
    leads = {}
    for c in candidates:
        leads[c] = ["Explicit candidate supplied by operator"]
    if follow_up:
        previous = load_case(follow_up, "comparisons")
        case["previous_case"] = {"id": previous["id"], "path": str(follow_up.resolve()), "target_digest": previous["target"]["inventory"]["digest"]}
        for c in previous["comparisons"]:
            leads.setdefault(c["candidate"]["input"], []).append("Revisited from prior case " + previous["id"])
    if discover:
        if client is None:
            raise AcquisitionError("Discovery requires a GitHub client")
        from .discovery import find_candidates
        found, trail = find_candidates(case["target"], inventories["target"], client, ai=ai, exclude={x.lower() for x in exclude})
        case["discovery"] = trail
        for name, reasons in found.items():
            leads.setdefault(name, []).extend(reasons)
    else:
        case["limitations"].append("Independent discovery was disabled by the operator.")
    from .assessment import assess
    from .discovery import search_hits, second_hop
    queue = list(leads.items())
    # A failed acquisition does not use up an evaluation, but attempts are still bounded.
    evaluated = attempts = hops = 0
    skip = {x.lower() for x in exclude} | {case["target"].get("repository", "").lower()}
    # Links can use a repository's old name; GitHub redirects them, so compare what each name resolves to.
    resolve = getattr(client, "canonical", None)
    if resolve:
        skip |= {r.lower() for r in map(resolve, exclude) if r}
    skip.discard("")
    resolved = {}
    position = 0
    while position < len(queue):
        value, reasons = queue[position]
        position += 1
        lead = {"repository": value, "provenance": reasons, "status": "not examined: candidate budget"}
        case["leads"].append(lead)
        if evaluated >= max_candidates or attempts >= 2 * max_candidates:
            continue
        name = resolve(value) if resolve and not Path(value).expanduser().exists() else None
        if name:
            if name.lower() != key(value):
                lead["resolves_to"] = name
            if name.lower() in skip:
                lead["status"] = "skipped: " + ("the target itself" if name.lower() == case["target"].get("repository", "").lower() else "excluded") + (f" (as {name})" if name.lower() != key(value) else "")
                continue
            ident = name.lower() + ("@" + value.partition("@")[2] if "@" in value else "")
            if ident in resolved:
                lead["status"] = "skipped: same repository as " + resolved[ident]
                continue
            resolved[ident] = value
        attempts += 1
        label = "candidate-" + str(attempts)
        try:
            hits = search_hits(case["discovery"])
            priority = hits.get((name or key(value)).lower(), set())
            acquire_target = value
            era_fn = getattr(client, "era_ref", None)
            if era_fn and target_newest and "@" not in value and not Path(value).expanduser().exists():
                pinned = era_fn(name or value, target_newest)
                if pinned:
                    acquire_target = (name or value) + "@" + pinned
                    case["discovery"].append({"action": "era alignment", "detail": f"{acquire_target} selected near target date {target_newest}"})
            try:
                candidate = acquire(acquire_target, label, priority)
            except AcquisitionError:
                if acquire_target == value:
                    raise
                shutil.rmtree(path / "snapshots" / label, ignore_errors=True)
                case["discovery"].append({"action": "era alignment fallback", "detail": f"Could not acquire {acquire_target}; falling back to default revision of {value}"})
                candidate = acquire(value, label, priority)
            result = compare(inventories["target"], inventories[label])
            result = assess(result, case["target"], candidate)
            result.update(candidate=candidate, provenance=reasons)
            case["comparisons"].append(result)
            lead["status"] = result["verdict"]
            evaluated += 1
        except (AcquisitionError, OSError, ValueError) as e:
            lead["status"] = "failed: " + str(e)
            save(case, path)
            continue
        if discover and hops < MAX_HOPS:
            # Copies of the target often keep the credits the target lost; evaluate what they name next.
            done = {key(x["repository"]) for x in case["leads"]} | skip
            for offset, (name, why) in enumerate(second_hop(candidate, inventories[label], result, done)[:min(2, MAX_HOPS - hops)]):
                hops += 1
                waiting = next((i for i in range(position, len(queue)) if key(queue[i][0]) == name.lower()), None)
                if waiting is not None:
                    name, earlier = queue.pop(waiting)
                    why = why + earlier
                queue.insert(position + offset, (name, why))
                case["discovery"].append({"action": "second-hop lead", "detail": f"{name}: {why[0]}"})
        save(case, path)
    if ai:
        case["ai"] = ai.interpret(case)
        case["ai_audit"] = ai.calls
    if follow_up:
        prior = {c["candidate"]["input"]: c["verdict"] for c in previous["comparisons"]}
        case["changes"] = {"target_changed": previous["target"]["inventory"]["digest"] != case["target"]["inventory"]["digest"],
                           "verdict_changes": [{"candidate": c["candidate"]["input"], "before": prior[c["candidate"]["input"]], "after": c["verdict"]} for c in case["comparisons"] if c["candidate"]["input"] in prior and prior[c["candidate"]["input"]] != c["verdict"]]}
    if client:
        case["requests"] = client.trail
    save(case, path)
    return case


def replay(path: Path) -> dict:
    try:
        return _replay(path)
    except (KeyError, TypeError, AttributeError, IndexError) as e:
        raise AcquisitionError(f"Case ledger is incomplete or altered ({type(e).__name__}: {e})") from e


def _replay(path: Path) -> dict:
    case = load_case(path, "version", "comparisons")
    legacy = case.get("parameters", {}).get("line_breaks") != NEWLINES
    # Everything below is recomputed and compared, so a newer version may verify an older case;
    # any divergence still fails, and the message names both versions.
    note = "" if case["version"] == __version__ else f" (case created by Fossil {case['version']}, replayed with {__version__})"
    expected = {"shingle_tokens": SHINGLE, "min_match_tokens": MIN_MATCH, "max_pairs": MAX_PAIRS, "max_diff_work": MAX_DIFF_WORK, "max_file_tokens": MAX_FILE_TOKENS, "max_total_tokens": MAX_TOTAL_TOKENS}
    if any(case.get("parameters", {}).get(k) != v for k, v in expected.items()):
        raise AcquisitionError("Replay method parameters do not match this Fossil version" + note)
    # Never follow snapshot paths from an untrusted ledger outside the case.
    def load(item):
        root = (path / item["snapshot"]).resolve()
        if not root.is_relative_to(path.resolve()) or root == path.resolve():
            raise AcquisitionError("Unsafe snapshot path in case")
        inv = inspect(root, frozenset(item.get("priority_paths", ())), legacy_lines=legacy)
        if inv["digest"] != item["inventory"]["digest"]:
            raise AcquisitionError("Snapshot integrity check failed: " + item["input"])
        # Search hints steer discovery, not verdicts; they may improve between versions.
        hints = {"symbols", "search_terms", "package_name", "page_references"}
        new_pub = {k: v for k, v in public_inventory(inv).items() if k not in hints}
        old_pub = {k: v for k, v in item["inventory"].items() if k not in hints}
        if new_pub != old_pub:
            pep701 = "; only Python token counts differ (Python 3.12+ PEP 701 changed f-string tokenization; replay on the matching Python 3.11 vs 3.12+ version)" if _only_python_token_count_diff(new_pub, old_pub) else ""
            raise AcquisitionError("Snapshot-derived inventory does not match case ledger: " + item["input"] + note + pep701)
        return inv
    target = load(case["target"])
    from .assessment import assess
    for old in case["comparisons"]:
        candidate = load(old["candidate"])
        new = assess(compare(target, candidate, anchored=case["parameters"].get("diff_fallback") == ANCHORED, legacy_lines=legacy), {**case["target"], "inventory": public_inventory(target)}, {**old["candidate"], "inventory": public_inventory(candidate)})
        for key in ("verdict", "direction", "matches", "application_token_coverage", "confidence", "documentary", "scope", "skipped_pairs"):
            if new[key] != old[key]:
                raise AcquisitionError("Replay mismatch: " + key + note)
    case["replay_note"] = note.strip(" ()")
    return case
