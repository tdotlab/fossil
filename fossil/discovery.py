"""Target-derived leads, bounded searches, explicit failures, no built-in ancestors."""
from __future__ import annotations

import re
from collections import OrderedDict
from pathlib import Path
from urllib.parse import unquote, urlencode

from .acquire import AcquisitionError, repo_name
from .assessment import DERIVATION, INFLUENCE, relationship
from .inventory import SOURCE, SUPPORT_DIRS, context, parts


MAX_LEADS = 24
MAX_CODE_SEARCHES = 5
DOC = re.compile(r"readme|notice|copying|licen[cs]e|authors|credits|history", re.I)
GENERIC_FILENAMES = {
    "__init__.py", "main.py", "app.py", "cli.py", "utils.py", "helpers.py", "common.py", "config.py",
    "index.js", "index.ts", "main.js", "main.ts", "main.go", "lib.rs", "mod.rs", "main.rs",
    "init.lua", "index.php", "program.cs",
}


def credits(ref: dict) -> bool:
    """Whether a reference's statement credits the linked repository as a source.

    The credited project is the object of the phrase ("a fork of X", "based on X"). In a list entry such as
    "[reef-pi](url) - a reef controller based on a Raspberry Pi" the phrase describes the linked project instead.
    """
    statement = ref.get("statement", ref["text"])
    if not relationship(statement):
        return False
    phrase = DERIVATION.search(statement) or INFLUENCE.search(statement)
    at = statement.lower().find(ref["repository"].lower())
    return at < 0 or phrase.start() < at


def own_source(path: str | None) -> bool:
    """Whether a code-search hit sits in a project's own source rather than a bundled copy or a data/doc file.

    Popular code is committed inside virtualenvs, vendor trees and generated reports far more often than
    it is maintained; those copies otherwise outnumber the project that actually develops it.
    """
    if not path:
        return True
    suffix = Path(path).suffix.lower()
    # Extensionless files may be scripts (neofetch is one); only a known non-source extension demotes.
    return (not suffix or suffix in SOURCE) and context(path, "") not in {"vendored/external", "generated"}


def authored(path: str) -> bool:
    """Whether a file is written by people rather than generated or boilerplate tool configuration."""
    parts_ = Path(path).parts
    return not any(p.startswith(".") for p in parts_) and not re.search(r"(?:\.lock|-lock\.json|-lock\.ya?ml|^go\.sum)$", parts_[-1])


VENDOR_PATH = re.compile(r"(?:^|/)github\.com/([\w.!-]+)/([\w.!@+-]+)/")
BLOB = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/blob/[^/]+/(.+)$")


def search_hits(trail: list[dict]) -> dict[str, set[str]]:
    """The file paths code search found in each repository, keyed by lowercased owner/repo."""
    hits = {}
    for event in trail:
        if event.get("action") == "code search":
            for url in event.get("results") or ():
                m = BLOB.match(url or "")
                if m:
                    hits.setdefault(m.group(1).lower(), set()).add(unquote(m.group(2)))
    return hits


CONFIRMING = {"code_overlap", "component_overlap", "corroborated_derivation", "corroborated_component", "shared_history", "declared_fork"}
PROJECT_CONFIRMING = {"code_overlap", "corroborated_derivation", "shared_history", "declared_fork"}


def second_hop(candidate: dict, inventory: dict, result: dict, skip: set[str]) -> list[tuple[str, list[str]]]:
    """Repositories that a confirmed copy names, ranked by how much shared code names them.

    When a candidate confirms project-level overlap and is itself a GitHub fork, its GitHub fork source
    and parent metadata are nominated first at zero extra HTTP cost. Otherwise, a repository counts when
    it is named inside files that overlapped the target, or by their vendored/module-cache path; the
    copy's other links describe the copy, not the shared code. A relationship statement in the copy's docs
    strengthens such a lead but cannot make one: on its own it led to the upstream once in seven benchmark
    hops (bench/RESULTS.md). These are leads only: each still has to show source overlap with the target.
    """
    if result["verdict"] not in CONFIRMING:
        return []
    matched = {m["candidate_path"] for m in result["matches"]}
    source = (candidate.get("repository") or candidate["input"]).lower()
    hops = []
    seen_hops = set()
    # A project-level match against a GitHub fork points directly to its fork network root/parent.
    # Component-only matches (e.g. a vendored dependency inside a forked app) do not propagate the app's parent.
    if result["verdict"] in PROJECT_CONFIRMING:
        meta = candidate.get("metadata") or {}
        for key in ("source", "parent"):
            name = repo_name((meta.get(key) or {}).get("full_name", ""))
            if name and name.lower() not in skip and name.lower() != source and name.lower() not in seen_hops:
                seen_hops.add(name.lower())
                hops.append((name, [f"GitHub fork {key} of confirmed candidate {source}"]))
    found, stated = {}, {}
    for ref in inventory["references"]:
        name = repo_name(ref["repository"])
        if not name or name.lower() in skip or name.lower() == source or name.lower() in seen_hops:
            continue
        if SUPPORT_DIRS & set(Path(ref["path"]).parts[:-1]):
            continue  # CI, packaging and doc tooling link to their own dependencies
        if ref["path"] in matched:
            found.setdefault(name.lower(), {"name": name, "files": set(), "example": ref})["files"].add(ref["path"])
        # As for the target's own credits: a project's lineage is stated in its docs; a comment
        # such as "based on CPython" in source credits one snippet, so it counts as a plain mention.
        if credits(ref) and DOC.search(ref["path"]) and context(ref["path"], "") == "application":
            stated.setdefault(name.lower(), ref)
    # A Go vendor tree or module cache spells out where a shared file came from:
    # vendor/github.com/satori/go.uuid/uuid.go, pkg/mod/github.com/!burnt!sushi/toml@v1.2.0/lex.go.
    for path in sorted(matched):
        m = VENDOR_PATH.search(path)
        if m:
            owner, repo = (re.sub(r"!([a-z])", lambda c: c.group(1).upper(), x) for x in (m.group(1), m.group(2).partition("@")[0]))
            name = repo_name(owner + "/" + repo)
            if name and name.lower() not in skip and name.lower() != source and name.lower() not in seen_hops:
                e = found.setdefault(name.lower(), {"name": name, "files": set(), "example": None})
                e["files"].add(path)
                e["vendor_path"] = True
                e.setdefault("path", path)
    for key, e in found.items():
        e["relation"] = key in stated
        if e["relation"]:
            e["example"] = stated[key]
    # One stray link in one shared file is not enough; two shared files, one plus a statement,
    # or a structural Go vendor/module-cache path (even for a single-file library) is.
    score = lambda e: len(e["files"]) + 2 * e["relation"] + (1 if e.get("vendor_path") else 0)
    ranked = sorted((e for e in found.values() if score(e) >= 2), key=lambda e: (-score(e), e["name"].lower()))
    for e in ranked:
        basis = f"{len(e['files'])} file(s) it shares with the target" + (" and a relationship statement" if e["relation"] else "")
        ex = e["example"]
        where = f"{ex['path']}:{ex['line']}: {ex['text'][:200]}" if ex else f"the path {e['path']}"
        hops.append((e["name"], [f"Named by confirmed candidate {source} in {basis}; e.g. {where}"]))
    return hops


def find_candidates(target: dict, inventory: dict, client, *, ai=None, exclude: set[str] = frozenset()) -> tuple[dict, list]:
    ranked = {}
    trail = []
    own = target.get("repository", "").lower()
    excluded = {}
    core_basenames = {
        Path(f["path"]).name.lower()
        for f in inventory.get("files", [])
        if f.get("source") and f.get("context") == "application"
        and Path(f["path"]).name.lower() not in GENERIC_FILENAMES
    }

    def add(name: str, reason: str, rank: int, *, query: str | None = None, position: int = 99, channel: str | None = None):
        base, sep, ref = name.partition("@")
        valid = repo_name(base)
        if valid and sep:
            valid += "@" + ref
        if not valid or valid.lower() == own:
            return
        if base.lower() in exclude:
            excluded[base.lower()] = excluded.get(base.lower(), 0) + 1
            return
        key = valid.lower()
        if key not in ranked:
            ranked[key] = {"name": valid, "base_rank": rank, "rank": rank, "reasons": {}, "queries": set(), "channels": set(), "position": position}
        entry = ranked[key]
        if query:
            # Independent code searches converging on one repository is stronger than any single hit.
            entry["queries"].add(query)
            rank = min(rank + 10, rank + 5 * (len(entry["queries"]) - 1))
        if channel:
            entry["channels"].add(channel)
        entry["base_rank"] = max(entry["base_rank"], rank)
        n_channels = len(entry["channels"])
        convergence = 10 if n_channels >= 3 else 6 if n_channels == 2 else 0
        entry["rank"] = entry["base_rank"] + convergence
        entry["position"] = min(entry["position"], position)
        entry["reasons"][reason] = max(rank, entry["reasons"].get(reason, 0))

    meta = target.get("metadata", {})
    for key in ("parent", "source"):
        if meta.get(key):
            add(meta[key]["full_name"], "GitHub fork " + key + " metadata", 100, channel="fork_meta")
    links = inventory["references"] + inventory.get("page_references", [])
    for ref in links:
        relation = credits(ref)
        doc = bool(DOC.search(ref["path"]))
        # A credit inside vendored, test or generated files describes that bundled code's lineage, not the
        # target's; ranking it like a project statement lets deps/*/README files crowd out code-search hits.
        bundled = context(ref["path"], "") != "application"
        # A "based on X" comment in source credits a snippet: mmap code in bbolt, a Unicode helper in
        # terser. Those took the slots the upstream needed, so they rank below code search unless the
        # comment pins the exact commit it took, which marks a deliberate record of borrowed code.
        snippet = 75 if ref.get("ref") else 40
        rank = 30 if relation and bundled else 90 if relation and doc else snippet if relation else 25 if doc else 10
        where = f"GitHub Pages link {ref['page']}, read as {ref['repository']}, at" if ref.get("page") else "Target reference at"
        add(ref["repository"] + ("@" + ref["ref"] if ref.get("ref") else ""), f"{where} {ref['path']}:{ref['line']}: {ref['text'][:220]}", rank,
            channel=None if bundled else "target_ref")
    # A repository the target links on many lines runs through its history: kt-paperclip's changelog and docs
    # link thoughtbot/paperclip 25 times. Ranked as 25 separate plain mentions, it lost its place to single
    # code-search hits. Bundled files describe their own lineage and do not count, nor do lockfiles and dotfile
    # tool configs, which repeat a registry or style-guide URL on every line (Cargo.lock, .hound.yml).
    mentions = {}
    for ref in links:
        if context(ref["path"], "") == "application" and authored(ref["path"]):
            mentions.setdefault(ref["repository"].lower(), {"name": ref["repository"], "lines": set()})["lines"].add((ref["path"], ref["line"]))
    for e in mentions.values():
        if len(e["lines"]) >= 3:
            add(e["name"], f"Target links it on {len(e['lines'])} lines", 45 + 2 * min(len(e["lines"]), 10), channel="target_ref")
    trail.append({"action": "target evidence", "detail": f"Extracted {len(ranked)} non-self repository references; these are leads, not ancestry findings"})

    def search(kind, query) -> int | None:
        try:
            data = client.get("/search/" + kind + "?" + urlencode({"q": query, "per_page": 10}))
            items = data.get("items", [])
            trail.append({"action": "code search" if kind == "code" else "repository search", "query": query, "status": f"{len(items)} results", "results": [x.get("html_url", x.get("full_name")) for x in items]})
            if data.get("incomplete_results"):
                trail.append({"action": "search limitation", "detail": "GitHub marked search incomplete", "query": query})
            for position, item in enumerate(items):
                if kind == "code":
                    repo_info = item.get("repository") or {}
                    name = repo_info.get("full_name")
                    if name:
                        is_fork = bool(repo_info.get("fork"))
                        hit_path = item.get("path")
                        is_own = own_source(hit_path)
                        rank = (60 if is_own else 45) - (8 if is_fork else 0)
                        if is_own and hit_path and Path(hit_path).name.lower() in core_basenames:
                            rank += 2
                        add(name, f"GitHub code search: {query}" + ("; " + item["html_url"] if item.get("html_url") else ""), rank,
                            query=query, position=position, channel="code_search" if is_own and not is_fork else None)
                else:
                    name = item.get("full_name")
                    if name:
                        is_fork = bool(item.get("fork"))
                        rank = 28 if is_fork else 35
                        add(name, f"GitHub repositories search: {query}" + ("; " + item["html_url"] if item.get("html_url") else ""), rank,
                            position=position, channel=None if is_fork else "repo_search")
            return len(items)
        except AcquisitionError as e:
            trail.append({"action": "code search" if kind == "code" else "repository search", "query": query, "status": "failed: " + str(e)})
            return None

    # Distinctive lexical identifiers are a route beyond explicit acknowledgements.
    # Names defined in the same file are searched together: both must appear in one result file.
    # Zero-hit paired queries move on to the next directory-diverse group (capped at 3 productive / 5 total);
    # if every paired query returns nothing, fall back to individual distinctive symbols within the same cap.
    groups = inventory.get("search_terms") or [[s] for s in inventory["symbols"]]
    productive = code_calls = 0
    errored = False
    for group in groups:
        if productive >= 3 or code_calls >= MAX_CODE_SEARCHES:
            break
        code_calls += 1
        count = search("code", " ".join('"' + s + '"' for s in group))
        if count is None:
            errored = True
            break  # repeated 401/rate-limit requests are useless
        if count > 0:
            productive += 1
    if not errored and productive == 0 and code_calls < MAX_CODE_SEARCHES:
        tried = {group[0] for group in groups if len(group) == 1}
        singles = sorted(
            (s for group in groups if len(group) > 1 for s in group if s not in tried),
            key=lambda s: (-parts(s), -len(s), s),
        )
        for sym in singles:
            if productive >= 2 or code_calls >= MAX_CODE_SEARCHES:
                break
            if sym in tried:
                continue
            tried.add(sym)
            code_calls += 1
            count = search("code", '"' + sym + '"')
            if count is None:
                break
            if count > 0:
                productive += 1
    # Query names actually present in target acknowledgements, never a built-in mapping.
    relation_names = []
    for ref in links:
        if credits(ref):
            n = ref["repository"].split("/")[-1]
            if n not in relation_names:
                relation_names.append(n)
    for name in relation_names[:2]:
        search("repositories", name + " in:name")
    # README title gives a fallback even for local folders/archives without remotes. Without one, the name the
    # manifest declares beats the folder name, which for a download or checkout is often arbitrary ("subject").
    title = next((line.lstrip("# ").strip() for f in inventory["files"] if re.search(r"(^|/)readme", f["path"], re.I)
                  for line in f["text"].splitlines()[:15] if line.startswith("# ")), "")
    terms = re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", title)
    query = (" ".join(terms[:3]) or inventory.get("package_name") or target.get("repository", "").split("/")[-1]
             or Path(target["input"]).stem)
    if query:
        search("repositories", query + " in:name,description,readme")
    if ai:
        try:
            for name in ai.suggest(target, inventory):
                add(name, "Unverified optional AI suggestion derived from target; requires deterministic evaluation", 40)
            trail.append({"action": "AI lead suggestion", "detail": "Candidate names proposed; none accepted as ancestry without independent evidence"})
        except (AcquisitionError, ValueError, OSError) as e:
            trail.append({"action": "AI lead suggestion", "status": "failed: " + str(e)})
    if exclude:
        trail.append({"action": "operator exclusion", "detail": f"Excluded {', '.join(sorted(exclude))}; dropped {sum(excluded.values())} matching leads"})
    ordered = sorted(ranked.values(), key=lambda x: (-x["rank"], x["position"], x["name"].lower()))[:MAX_LEADS]
    return OrderedDict((r["name"], sorted(r["reasons"], key=lambda reason: (-r["reasons"][reason], reason))[:8]) for r in ordered), trail
