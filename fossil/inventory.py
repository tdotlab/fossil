"""Language-agnostic fingerprints with inspectable, original line numbers."""
from __future__ import annotations

import hashlib
import ast
import io
import os
import tokenize as py_tokenize
import json
import re
import warnings
from pathlib import Path

from .acquire import MAX_FILE, MAX_FILES, MAX_TOTAL, SKIP

MAX_FILE_TOKENS = 30_000
MAX_TOTAL_TOKENS = 200_000

SOURCE = {".py", ".js", ".ts", ".tsx", ".jsx", ".c", ".h", ".cpp", ".hpp", ".cc", ".cs", ".go", ".rs", ".java", ".rb", ".php", ".swift", ".kt", ".scala", ".lua", ".sh", ".ex", ".exs", ".m", ".vue", ".svelte"}
TOKEN = re.compile(r'(?P<comment>/\*[\s\S]*?\*/|//[^\n]*|\#[^\n]*)|(?P<string>"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')|(?P<token>[A-Za-z_$][\w$]*|\d+(?:\.\d+)?|[^\s])')
URL = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")
# A project site at owner.github.io/repo is usually built from owner/repo. That is a guess, so these links
# are kept apart from references: they steer discovery but never count as documentary evidence.
PAGES = re.compile(r"https?://([A-Za-z0-9-]+)\.github\.io/([A-Za-z0-9_.-]*)")
LINK = re.compile(URL.pattern + "|" + PAGES.pattern)
WEB_FILE = re.compile(r"\.(?:html?|php|xml|json|css|js|png|jpe?g|gif|svg|pdf|txt|md)$", re.I)


def tokenize(text: str, *, python: bool = False) -> tuple[list[str], list[int]]:
    if python:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)  # old escape sequences in investigated code
            return python_tokens(text)
    return generic_tokens(text)


def python_tokens(text: str) -> tuple[list[str], list[int]]:
    try:
        tree = ast.parse(text)
        spans = set()
        for node in ast.walk(tree):
            body = getattr(node, "body", None)
            if isinstance(body, list) and body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
                spans.add((body[0].lineno, body[0].col_offset))
        tokens, lines = [], []
        ignored = {py_tokenize.COMMENT, py_tokenize.NL, py_tokenize.NEWLINE, py_tokenize.INDENT, py_tokenize.DEDENT, py_tokenize.ENDMARKER, py_tokenize.ENCODING}
        for t in py_tokenize.generate_tokens(io.StringIO(text).readline):
            if t.type in ignored or t.start in spans:
                continue
            value = t.string
            if t.type == py_tokenize.STRING:
                try:
                    value = repr(ast.literal_eval(value))
                except (ValueError, SyntaxError):
                    pass
            tokens.append(value)
            lines.append(t.start[0])
        return tokens, lines
    except (SyntaxError, ValueError, py_tokenize.TokenError, RecursionError):
        return generic_tokens(text)  # Python 2/incomplete files retain the generic lexical fallback.


def generic_tokens(text: str) -> tuple[list[str], list[int]]:
    tokens, lines = [], []
    line, pos = 1, 0
    for m in TOKEN.finditer(text):
        line += text[pos:m.start()].count("\n")
        if not m.group("comment"):
            tokens.append(m.group())
            lines.append(line)
        line += m.group().count("\n")
        pos = m.end()
    return tokens, lines


BUNDLED_DIRS = {"vendor", "vendored", "_vendor", "third_party", "third-party", "external", "deps",
                "site-packages", "dist-packages", "node_modules", "bower_components", "Pods", "Carthage"}
# A directory named for a released version (codemirror-5.17.0, lua-5.3.5) holds someone else's code.
VERSIONED_DIR = re.compile(r"^[A-Za-z][\w.+]*-v?\d+(?:\.\d+)+$")
TEST_NAME = re.compile(r"^test_|_test\.go$|\.(?:test|spec)\.[jt]sx?$")


def context(path: str, text: str) -> str:
    parts = set(Path(path).parts)
    testing = parts & {"test", "tests", "fixtures", "examples", "example"}
    # A versioned name inside a test tree is usually a fixture package, not a bundled release.
    if parts & BUNDLED_DIRS or (not testing and any(VERSIONED_DIR.match(d) for d in Path(path).parts[:-1])):
        return "vendored/external"
    if testing or TEST_NAME.search(Path(path).name):
        return "test/example"
    if ".min." in path or re.search(r"(?:auto.?generated|do not edit)", text[:1000], re.I):
        return "generated"
    return "application"


def dependencies(path: str, text: str) -> list[str]:
    try:
        if Path(path).name == "package.json":
            data = json.loads(text)
            return sorted(set(data.get("dependencies", {})) | set(data.get("devDependencies", {})))
        if Path(path).name in {"pyproject.toml", "Cargo.toml"}:
            import tomllib
            data = tomllib.loads(text)
            deps = data.get("project", {}).get("dependencies", []) if path.endswith("pyproject.toml") else data.get("dependencies", {})
            return sorted(re.split(r"[<>=!~\[ ;]", x)[0].lower() for x in deps)
        if Path(path).name.startswith("requirements") and path.endswith(".txt"):
            return [m.group(1).lower() for line in text.splitlines() if (m := re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)(?=\s*(?:[<>=!~;\[#]|$))", line))]
        if Path(path).name == "go.mod":
            return re.findall(r"^\s*([\w.-]+/[\w./-]+)\s+v\d", text, re.M)
    except (ValueError, TypeError, AttributeError):
        pass
    return []


MANIFESTS = ("pyproject.toml", "setup.cfg", "setup.py", "Cargo.toml", "package.json", "composer.json", ".gemspec", "go.mod")


def manifest_name(name: str, text: str) -> str:
    """The package name a manifest declares, or "" when it declares none."""
    try:
        if name in {"pyproject.toml", "Cargo.toml"}:
            import tomllib
            data = tomllib.loads(text)
            found = data.get("project", {}).get("name") or data.get("tool", {}).get("poetry", {}).get("name") or data.get("package", {}).get("name")
        elif name in {"package.json", "composer.json"}:
            try:
                found = json.loads(text).get("name")
            except ValueError:  # hand-edited or partly blanked manifests: the first name key still names the package
                m = re.search(r'"name"\s*:\s*"([^"]+)"', text)
                found = m and m.group(1)
        elif name == "go.mod":
            m = re.search(r"^module\s+(\S+)", text, re.M)
            # The module path ends in the package; a /vN suffix is only a major version.
            found = m and [p for p in m.group(1).split("/") if not re.fullmatch(r"v\d+", p)][-1]
        else:
            pattern = {"setup.cfg": r"(?ms)^\[metadata\].*?^name\s*=\s*([\w.-]+)", "setup.py": r"\bname\s*=\s*['\"]([\w.-]+)['\"]"}.get(name, r"\.name\s*=\s*['\"]([\w.-]+)['\"]")
            m = re.search(pattern, text)
            found = m and m.group(1)
    except (ValueError, TypeError, AttributeError, IndexError):
        return ""
    # Scoped npm and Composer names are vendor/package; the vendor is not the project's name.
    return found.rsplit("/", 1)[-1] if isinstance(found, str) else ""


def package_name(files: list[dict]) -> str:
    """The name a root manifest declares: a search hint that survives a missing README.

    Only the root counts. Manifests in subfolders name docs sites, examples and sub-packages
    (opentofu's website/package.json), not the project.
    """
    root = {(".gemspec" if f["path"].endswith(".gemspec") else f["path"]): f["text"] for f in files if "/" not in f["path"]}
    # Language manifests first: a Python or Rust project's package.json usually only drives tooling.
    return next((found for kind in MANIFESTS if kind in root and (found := manifest_name(kind, root[kind]))), "")


def statement(text_lines: list[str], number: int, m: re.Match, previous_link_end: int) -> str:
    """The sentence around a link, or the attribution text standing just above a link on its own line."""
    line = text_lines[number - 1]
    start = max(line.rfind(". ", 0, m.start()) + 2, line.rfind("; ", 0, m.start()) + 2, previous_link_end)
    if start == 1:
        start = 0
    end = line.find(". ", m.end())
    found = line[start:end if end >= 0 else len(line)]
    if not re.search(r"\b(?:derived|fork|based|inspired|original)\b", found, re.I) and line[:m.start()].strip() == "":
        before = " ".join(text_lines[max(0, number-3):number-1])
        # Only contiguous attribution text immediately above a standalone link.
        if before.strip() and re.search(r"(?:derived from|fork of|based on|inspired by)\s*$", before, re.I):
            found = before + " " + found
    return found[:700]


CMAKE_PROJECT = re.compile(r'(?im)^\s*project\s*\(\s*"?([a-z][\w-]*)"?\b([^)]*)\)')
GO_PACKAGE = re.compile(r"(?m)^\s*package\s+([a-zA-Z][a-zA-Z0-9_]*)\b")


def nested_cmake_components(files: list[dict]) -> set[tuple[str, ...]]:
    """A separate, explicitly versioned CMake project is a component, not proof of third-party ownership."""
    configs = {}
    for f in files:
        path = Path(f["path"])
        if path.name != "CMakeLists.txt" or f["context"] != "application":
            continue
        text = re.sub(r"#\[(=*)\[.*?\]\1\]", "", f["text"], flags=re.S)
        if declaration := CMAKE_PROJECT.search(text):
            name, args = declaration.groups()
            var = re.escape(name.replace("-", "_"))
            versioned = bool(re.search(r"(?i)\bVERSION\s+\d", args) or
                re.search(rf"(?im)^\s*set\s*\(\s*{var}_VERSION\s+\"?\d+\.\d+", text))
            configs[path.parent.parts] = name.lower(), versioned
        elif not path.parent.parts and re.search(r"(?im)^\s*cmake_minimum_required\s*\(", text):
            # A stripped snapshot may remove the root project name, but not its build boundary.
            configs[()] = "", False
    if () not in configs:
        return set()
    root_project = configs[()][0]
    return {parts for parts, (name, versioned) in configs.items()
            if parts and versioned and name != root_project and name == parts[-1].lower()}


def root_go_package(files: list[dict]) -> str:
    """Use a consistent package declaration only when the stronger root manifest is missing."""
    names = {m.group(1) for f in files
             if "/" not in f["path"] and f["path"].endswith(".go") and f["context"] == "application"
             and (m := GO_PACKAGE.search(re.sub(r"/\*.*?\*/", "", f["text"], flags=re.S)))}
    return next(iter(names)) if len(names) == 1 and not names & {"main"} else ""


def inspect(root: Path, priority: frozenset[str] | set[str] = frozenset(), *, legacy_context: bool = False) -> dict:
    files, refs, pages, deps, licenses, warnings = [], [], [], set(), [], []
    total = 0
    paths = []
    for base, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP and not (Path(base) / d).is_symlink())
        paths.extend(Path(base) / name for name in names)
    # Case-sensitive, component-wise order keeps digests identical across operating systems.
    for p in sorted(paths, key=lambda q: q.relative_to(root).parts):
        rel = p.relative_to(root).as_posix()
        if any(part in SKIP for part in p.relative_to(root).parts) or p.is_symlink() or not p.is_file():
            continue
        size = p.stat().st_size
        if size > MAX_FILE or total + size > MAX_TOTAL or len(files) >= MAX_FILES:
            warnings.append("Inventory limit: " + rel)
            continue
        raw = p.read_bytes()
        total += len(raw)
        try:
            text = raw.decode("utf-8")
            if "\x00" in text:
                continue
        except UnicodeDecodeError:
            continue
        suffix = p.suffix.lower()
        # Extensionless scripts (bin/tool, neofetch) are source when they carry a shebang.
        shebang = text[:120].split("\n", 1)[0] if suffix == "" and text.startswith("#!") else ""
        tokens, lines = tokenize(text, python=suffix == ".py" or "python" in shebang) if suffix in SOURCE or shebang else ([], [])
        files.append({"path": rel, "original_tokens": len(tokens), "sha256": hashlib.sha256(raw).hexdigest(), "bytes": size,
                      "text": text, "tokens": tokens, "token_lines": lines, "context": context(rel, text), "source": bool(tokens)})
        deps.update(dependencies(rel, text))
        if re.match(r"(?i)^(licen[cs]e|copying|notice)", p.name):
            licenses.append({"path": rel, "sha256": hashlib.sha256(raw).hexdigest(), "excerpt": text[:700]})
        text_lines = text.splitlines()
        for number, line in enumerate(text_lines, 1):
            for m in URL.finditer(line):
                name = m.group(1).rstrip(".,;)").removesuffix(".git")
                previous_link_end = max((x.end() for x in URL.finditer(line[:m.start()])), default=0)
                commit_match = re.match(r"/commit/([0-9a-fA-F]{40})", line[m.end():])
                refs.append({"repository": name, "path": rel, "line": number, "text": line[:700], "statement": statement(text_lines, number, m, previous_link_end),
                             "ref": commit_match.group(1) if commit_match else None})
            for m in PAGES.finditer(line):
                owner, site = m.group(1), m.group(2).rstrip(".,;)")
                if site and not WEB_FILE.search(site):
                    previous_link_end = max((x.end() for x in LINK.finditer(line[:m.start()])), default=0)
                    pages.append({"repository": owner + "/" + site, "path": rel, "line": number, "text": line[:700],
                                  "statement": statement(text_lines, number, m, previous_link_end), "ref": None, "page": m.group(0)})
    if not legacy_context:
        components = nested_cmake_components(files)
        if components:
            for f in files:
                parts = Path(f["path"]).parts
                if f["context"] == "application" and any(parts[:i] in components for i in range(1, len(parts))):
                    f["context"] = "nested component"
    budget(files, warnings, priority)
    manifest = "\n".join(f["path"] + ":" + f["sha256"] for f in files)
    groups = search_terms(files)
    return {"digest": hashlib.sha256(manifest.encode()).hexdigest(), "files": files, "references": refs,
            "dependencies": sorted(deps), "licenses": licenses, "warnings": warnings,
            "symbols": [s for group in groups for s in group][:12], "search_terms": groups, "package_name": package_name(files),
            "go_package_name": root_go_package(files),
            "page_references": pages,
            "source_files": sum(f["source"] for f in files)}


def budget(files: list[dict], warnings: list[str], priority: frozenset[str] | set[str] = frozenset()) -> None:
    # Application code gets the snapshot token budget first, so vendored trees
    # that sort early (deps/, _vendor/) cannot starve the project's own source.
    # Files a code search found go before both: a large repository's sample otherwise
    # ends before the vendored copy the search pointed at (gofrs/uuid in bench/RESULTS.md).
    remaining = MAX_TOTAL_TOKENS
    limits = {}

    def allocate(group, reserve=0):
        nonlocal remaining
        for f in group:
            n = min(MAX_FILE_TOKENS, max(0, remaining - reserve), len(f["tokens"]))
            limits[f["path"]] = n
            remaining -= n

    hit_files = sorted((f for f in files if f["path"] in priority), key=lambda f: f["context"] != "application")
    rest = [f for f in files if f["path"] not in priority]
    application = [f for f in rest if f["context"] == "application"]
    nested = [f for f in rest if f["context"] == "nested component"]
    other = [f for f in rest if f["context"] not in {"application", "nested component"}]
    allocate(hit_files)
    # Preserve application priority but keep bounded evidence when a recognized component
    # would otherwise vanish from a large direct comparison.
    reserve = min(remaining, MAX_TOTAL_TOKENS // 5, sum(min(MAX_FILE_TOKENS, len(f["tokens"])) for f in nested))
    allocate(application, reserve)
    allocate(nested)
    allocate(other)
    for f in files:
        if len(f["tokens"]) > limits[f["path"]]:
            n = limits[f["path"]]
            warnings.append("Source token limit: " + f["path"] + f" ({n}/{len(f['tokens'])} tokens analyzed)")
            f["tokens"], f["token_lines"], f["source"] = f["tokens"][:n], f["token_lines"][:n], n > 0


SUPPORT_DIRS = {"scripts", "devscripts", "tools", "docs", "doc", "build", "ci", "benchmarks", "bench", ".github"}
SUPPORT_FILES = {"setup.py", "noxfile.py", "conftest.py", "fabfile.py", "build.js", "build.py", "gulpfile.js", "gruntfile.js", "webpack.config.js"}
# PHP's `use function name;` imports a function; it does not define one.
DEFINITION = re.compile(r"\b(?<!\buse\s)(?:def|function|class|func|fn|struct|interface|enum|trait)\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w{11,})")
# C-family top-level functions: a declaration at column 0 whose name is followed by "(".
C_DEFINITION = re.compile(r"^(?!(?:return|else|if|while|for|switch|case|typedef|extern)\b)[A-Za-z_][\w \t\*&:<>,]*?[\s\*&]([A-Za-z_]\w{11,})\s*\([^;]*$", re.M)
C_FAMILY = {".c", ".h", ".cpp", ".hpp", ".cc", ".m"}
SHELL_DEFINITION = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][\w]{11,})\s*\(\)", re.M)
# JavaScript also defines by assignment: `name = function (`, `name: function (`, `const name = (a) =>`.
JS_DEFINITION = re.compile(DEFINITION.pattern + r"|(?:^|[\s.,{])([A-Za-z_$][\w$]{11,})\s*[:=]\s*(?:async\s+)?function\b"
                           r"|\b(?:const|let|var)\s+([A-Za-z_$][\w$]{11,})\s*=\s*(?:async\s*)?(?:\([^()]*\)|[A-Za-z_$][\w$]*)\s*=>")
JS_FAMILY = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"}


def parts(name: str) -> int:
    return len([p for p in re.split(r"_|(?<=[a-z0-9])(?=[A-Z])", name) if p])


def search_terms(files: list[dict]) -> list[list[str]]:
    """Up to two distinctive defined names per core file, largest files first.

    Names defined in the same file let discovery ask for both at once; copied
    code keeps a file's definitions together, generic vocabulary rarely does.
    """
    core = [f for f in files if f["source"] and f["context"] == "application"
            and not SUPPORT_DIRS & set(Path(f["path"]).parts[:-1]) and Path(f["path"]).name.lower() not in SUPPORT_FILES]
    seen, groups = set(), []
    for f in sorted(core, key=lambda f: (-f["original_tokens"], f["path"])):
        group = []
        suffix = Path(f["path"]).suffix.lower()
        shell = suffix == ".sh" or (suffix == "" and re.match(r"#!.*\b(?:ba|z|k|da)?sh\b", f["text"]))
        pattern = C_DEFINITION if suffix in C_FAMILY else SHELL_DEFINITION if shell else JS_DEFINITION if suffix in JS_FAMILY else DEFINITION
        for m in pattern.finditer(f["text"]):
            name = next(g for g in m.groups() if g)
            if name not in seen and parts(name) >= 2 and not name.lower().startswith("test"):
                seen.add(name)
                group.append(name)
                if len(group) == 2:
                    break
        if group:
            groups.append(group)
        if len(groups) == 6:
            break
    return groups
