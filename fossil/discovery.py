"""Target-derived leads, bounded searches, explicit failures, no built-in ancestors."""
from __future__ import annotations

import re
from collections import OrderedDict
from pathlib import Path
from urllib.parse import unquote, urlencode

from .acquire import AcquisitionError, repo_name
from .assessment import DERIVATION, INFLUENCE, relationship
from .inventory import SOURCE, SUPPORT_DIRS, context


MAX_LEADS = 24
DOC = re.compile(r"readme|notice|copying|licen[cs]e|authors|credits|history", re.I)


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
    parts = Path(path).parts
    return not any(p.startswith(".") for p in parts) and not re.search(r"(?:\.lock|-lock\.json|-lock\.ya?ml|^go\.sum)$", parts[-1])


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


def second_hop(candidate: dict, inventory: dict, result: dict, skip: set[str]) -> list[tuple[str, list[str]]]:
    """Repositories that a confirmed copy names, ranked by how much shared code names them.

    A copy of the target often keeps credits the target lost. A repository counts only when it is
    named inside files that overlapped the target, or by their vendored path; the copy's other links describe the copy, not the
    shared code. A relationship statement in the copy's docs strengthens such a lead but cannot make
    one: on its own it led to the upstream once in seven benchmark hops (bench/RESULTS.md).
    These are leads only: each still has to show source overlap with the target itself.
    """
    if result["verdict"] not in CONFIRMING:
        return []
    matched = {m["candidate_path"] for m in result["matches"]}
    source = (candidate.get("repository") or candidate["input"]).lower()
    found, stated = {}, {}
    classified = {f["path"]: f["context"] for f in inventory.get("files", ())}
    for ref in inventory["references"]:
        name = repo_name(ref["repository"])
        if not name or name.lower() in skip or name.lower() == source:
            continue
        if SUPPORT_DIRS & set(Path(ref["path"]).parts[:-1]):
            continue  # CI, packaging and doc tooling link to their own dependencies
        if ref["path"] in matched:
            found.setdefault(name.lower(), {"name": name, "files": set(), "example": ref})["files"].add(ref["path"])
        # As for the target's own credits: a project's lineage is stated in its docs; a comment
        # such as "based on CPython" in source credits one snippet, so it counts as a plain mention.
        if credits(ref) and DOC.search(ref["path"]) and classified.get(ref["path"], context(ref["path"], "")) == "application":
            stated.setdefault(name.lower(), ref)
    # A Go vendor tree or module cache spells out where a shared file came from:
    # vendor/github.com/satori/go.uuid/uuid.go, pkg/mod/github.com/!burnt!sushi/toml@v1.2.0/lex.go.
    for path in sorted(matched):
        m = VENDOR_PATH.search(path)
        if m:
            owner, repo = (re.sub(r"!([a-z])", lambda c: c.group(1).upper(), x) for x in (m.group(1), m.group(2).partition("@")[0]))
            name = repo_name(owner + "/" + repo)
            if name and name.lower() not in skip and name.lower() != source:
                e = found.setdefault(name.lower(), {"name": name, "files": set(), "example": None})
                e["files"].add(path)
                e.setdefault("path", path)
    for key, e in found.items():
        e["relation"] = key in stated
        if e["relation"]:
            e["example"] = stated[key]
    # One stray link in one shared file is not enough; two shared files, or one plus a statement, is.
    score = lambda e: len(e["files"]) + 2 * e["relation"]
    ranked = sorted((e for e in found.values() if score(e) >= 2), key=lambda e: (-score(e), e["name"].lower()))
    hops = []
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

    def add(name: str, reason: str, rank: int, *, query: str | None = None, position: int = 99):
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
            ranked[key] = {"name": valid, "rank": rank, "reasons": {}, "queries": set(), "position": position}
        entry = ranked[key]
        if query:
            # Independent code searches converging on one repository is stronger than any single hit.
            entry["queries"].add(query)
            rank = min(rank + 10, rank + 5 * (len(entry["queries"]) - 1))
        entry["rank"] = max(entry["rank"], rank)
        entry["position"] = min(entry["position"], position)
        entry["reasons"][reason] = max(rank, entry["reasons"].get(reason, 0))

    meta = target.get("metadata", {})
    for key in ("parent", "source"):
        if meta.get(key):
            add(meta[key]["full_name"], "GitHub fork " + key + " metadata", 100)
    links = inventory["references"] + inventory.get("page_references", [])
    classified = {f["path"]: f["context"] for f in inventory.get("files", ())}
    for ref in links:
        relation = credits(ref)
        doc = bool(DOC.search(ref["path"]))
        # A credit inside vendored, test or generated files describes that bundled code's lineage, not the
        # target's; ranking it like a project statement lets deps/*/README files crowd out code-search hits.
        bundled = classified.get(ref["path"], context(ref["path"], "")) != "application"
        # A "based on X" comment in source credits a snippet: mmap code in bbolt, a Unicode helper in
        # terser. Those took the slots the upstream needed, so they rank below code search unless the
        # comment pins the exact commit it took, which marks a deliberate record of borrowed code.
        snippet = 75 if ref.get("ref") else 40
        rank = 30 if relation and bundled else 90 if relation and doc else snippet if relation else 25 if doc else 10
        where = f"GitHub Pages link {ref['page']}, read as {ref['repository']}, at" if ref.get("page") else "Target reference at"
        add(ref["repository"] + ("@" + ref["ref"] if ref.get("ref") else ""), f"{where} {ref['path']}:{ref['line']}: {ref['text'][:220]}", rank)
    # A repository the target links on many lines runs through its history: kt-paperclip's changelog and docs
    # link thoughtbot/paperclip 25 times. Ranked as 25 separate plain mentions, it lost its place to single
    # code-search hits. Bundled files describe their own lineage and do not count, nor do lockfiles and dotfile
    # tool configs, which repeat a registry or style-guide URL on every line (Cargo.lock, .hound.yml).
    mentions = {}
    for ref in links:
        if classified.get(ref["path"], context(ref["path"], "")) == "application" and authored(ref["path"]):
            mentions.setdefault(ref["repository"].lower(), {"name": ref["repository"], "lines": set()})["lines"].add((ref["path"], ref["line"]))
    for e in mentions.values():
        if len(e["lines"]) >= 3:
            add(e["name"], f"Target links it on {len(e['lines'])} lines", 45 + 2 * min(len(e["lines"]), 10))
    trail.append({"action": "target evidence", "detail": f"Extracted {len(ranked)} non-self repository references; these are leads, not ancestry findings"})

    def search(kind, query, *, package_seed=None):
        try:
            data = client.get("/search/" + kind + "?" + urlencode({"q": query, "per_page": 10}))
            items = data.get("items", [])
            trail.append({"action": "code search" if kind == "code" else "repository search", "query": query, "status": f"{len(items)} results", "results": [x.get("html_url", x.get("full_name")) for x in items]})
            if data.get("incomplete_results"):
                trail.append({"action": "search limitation", "detail": "GitHub marked search incomplete", "query": query})
            seeded = False
            for position, item in enumerate(items):
                name = item.get("repository", {}).get("full_name") if kind == "code" else item.get("full_name")
                if name:
                    rank = (60 if own_source(item.get("path")) else 45) if kind == "code" else 35
                    if (package_seed and not seeded and repo_name(name) and name.lower() not in exclude | {own}
                            and name.rsplit("/", 1)[-1].lower() == package_seed.lower()):
                        # Give exactly one candidate a slot; a name match is a lead, never a verdict.
                        add(name, f"Exact repository name for the target's Go package: {package_seed}", 71, position=position)
                        seeded = True
                    add(name, f"GitHub {kind} search: {query}" + ("; " + item["html_url"] if item.get("html_url") else ""), rank,
                        query=query if kind == "code" else None, position=position)
            return True
        except AcquisitionError as e:
            trail.append({"action": "code search" if kind == "code" else "repository search", "query": query, "status": "failed: " + str(e)})
            return False

    # Distinctive lexical identifiers are a route beyond explicit acknowledgements.
    # Names defined in the same file are searched together: both must appear in one result file.
    groups = inventory.get("search_terms") or [[s] for s in inventory["symbols"]]
    for group in groups[:3]:
        if not search("code", " ".join('"' + s + '"' for s in group)):
            break  # repeated 401/rate-limit requests are useless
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
    if not terms and not inventory.get("package_name") and (go_name := inventory.get("go_package_name")):
        search("repositories", go_name + " in:name", package_seed=go_name)
    elif query:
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
