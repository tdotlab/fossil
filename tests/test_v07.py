"""Regression and feature tests for Fossil 0.7.0 structural improvements."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fossil import __version__
from fossil.acquire import AcquisitionError, acquire_local, history
from fossil.case import investigate, replay
from fossil.discovery import find_candidates, second_hop
from fossil.github import GitHub
from fossil.inventory import inspect
from test_core import CODE


class FakeClient:
    def __init__(self, repos=None, code_items=None, repo_items=None, metadata=None, era_refs=None):
        self.repos = repos or {}
        self.code_items = code_items if code_items is not None else []
        self.repo_items = repo_items if repo_items is not None else []
        self.metadata = metadata or {}
        self.era_refs = era_refs or {}
        self.queries = []
        self.acquired = []
        self.trail = []

    def get(self, route):
        self.queries.append(route)
        if route.startswith("/search/code"):
            if callable(self.code_items):
                return {"items": self.code_items(route)}
            return {"items": list(self.code_items)}
        if route.startswith("/search/repositories"):
            if callable(self.repo_items):
                return {"items": self.repo_items(route)}
            return {"items": list(self.repo_items)}
        return {"items": []}

    def era_ref(self, value, until):
        base = value.partition("@")[0]
        return self.era_refs.get(base)

    def acquire(self, value, destination):
        self.acquired.append(value)
        base = value.partition("@")[0]
        info = acquire_local(str(self.repos[base]), destination)
        meta = dict(self.metadata.get(base, {}))
        info.update(input="https://github.com/" + value, repository=base, kind="github", metadata=meta)
        return info


class V07Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def repo(self, name, files):
        p = self.root / "repos" / name.replace("/", "--")
        p.mkdir(parents=True, exist_ok=True)
        for rel, text in files.items():
            (p / rel).parent.mkdir(parents=True, exist_ok=True)
            (p / rel).write_text(text, encoding="utf-8")
        return p

    # --- Task 1: User-Agent & PEP 701 replay diagnostics ---

    def test_github_user_agent_matches_package_version(self):
        client = GitHub(self.root / "cache")
        seen_headers = {}

        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, *args): return json.dumps({"full_name": "a/b"}).encode()

        def fake_urlopen(req, timeout=25):
            seen_headers.update(req.header_items())
            return Response()

        with patch("fossil.github.urlopen", side_effect=fake_urlopen):
            client.get("/repos/a/b")
        ua = {k.lower(): v for k, v in seen_headers.items()}.get("user-agent")
        self.assertEqual(ua, f"fossil-investigator/{__version__}")

    def test_replay_explains_python_fstring_tokenization_mismatch(self):
        a = self.repo("t/py", {"mod.py": 'def format_strata_label(name):\n    return f"Strata {name}"\n' + CODE})
        case_dir = self.root / "case-pep701"
        investigate(str(a), [], case_dir)
        ledger = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
        # Simulate Python 3.11 vs 3.12+ PEP 701 difference: only original_tokens differs on a .py file.
        ledger["target"]["inventory"]["files"][0]["original_tokens"] += 6
        (case_dir / "case.json").write_text(json.dumps(ledger), encoding="utf-8")
        with self.assertRaisesRegex(AcquisitionError, r"PEP 701|f-string"):
            replay(case_dir)
        # Non-token mismatch should not falsely blame PEP 701.
        ledger["target"]["inventory"]["files"][0]["context"] = "generated"
        (case_dir / "case.json").write_text(json.dumps(ledger), encoding="utf-8")
        with self.assertRaises(AcquisitionError) as ctx:
            replay(case_dir)
        self.assertNotIn("PEP 701", str(ctx.exception))

    # --- Task 2: Second-hop fork graph & single-file vendor provenance ---

    def test_second_hop_follows_fork_source_and_parent_on_project_overlap(self):
        target = self.repo("t/target", {"engine.py": CODE})
        fork = self.repo("crowd/fork1", {"engine.py": CODE})
        orig = self.repo("root/original", {"engine.py": CODE})
        other_fork = self.repo("crowd/fork2", {"engine.py": CODE})
        client = FakeClient(
            repos={"crowd/fork1": fork, "root/original": orig, "crowd/fork2": other_fork},
            code_items=[
                {"repository": {"full_name": "crowd/fork1", "fork": True}, "path": "engine.py"},
                {"repository": {"full_name": "crowd/fork2", "fork": True}, "path": "engine.py"},
            ],
            metadata={
                "crowd/fork1": {
                    "fork": True,
                    "parent": {"full_name": "mid/fork"},
                    "source": {"full_name": "root/original"},
                }
            },
        )
        # Unit check on second_hop ordering: source before parent
        hops = second_hop(
            {"repository": "crowd/fork1", "metadata": client.metadata["crowd/fork1"]},
            inspect(fork),
            {"verdict": "code_overlap", "matches": [{"candidate_path": "engine.py"}]},
            set(),
        )
        self.assertEqual([n for n, _ in hops[:2]], ["root/original", "mid/fork"])
        self.assertIn("GitHub fork source", hops[0][1][0])

        # End-to-end investigate follows root/original before evaluating crowd/fork2
        client.metadata["crowd/fork1"].pop("parent")
        case = investigate(str(target), [], self.root / "case-fork-hop", discover=True, client=client, max_candidates=2)
        self.assertEqual([c["candidate"]["repository"] for c in case["comparisons"]], ["crowd/fork1", "root/original"])

    def test_second_hop_does_not_follow_fork_parent_on_component_only_overlap(self):
        copy = self.repo("big/app-fork", {"vendor/github.com/mitchellh/mapstructure/mapstructure.go": CODE})
        result = {"verdict": "component_overlap", "matches": [{"candidate_path": "vendor/github.com/mitchellh/mapstructure/mapstructure.go"}]}
        cand = {"repository": "big/app-fork", "metadata": {"fork": True, "source": {"full_name": "big/app-original"}}}
        hops = second_hop(cand, inspect(copy), result, set())
        names = [n for n, _ in hops]
        self.assertIn("mitchellh/mapstructure", names)
        self.assertNotIn("big/app-original", names)

    def test_second_hop_follows_single_file_go_vendor_or_module_cache_path(self):
        result = {
            "verdict": "component_overlap",
            "matches": [{"candidate_path": "pkg/mod/github.com/mitchellh/mapstructure@v1.1.2/mapstructure.go"}],
        }
        hops = second_hop({"repository": "user/cache"}, {"references": []}, result, set())
        self.assertEqual([n for n, _ in hops], ["mitchellh/mapstructure"])
        self.assertIn("pkg/mod/github.com/mitchellh/mapstructure@v1.1.2/mapstructure.go", hops[0][1][0])

    # --- Task 3: Fork demotion, filename tie-breaker, convergence, zero-hit fallback ---

    def test_code_search_demotes_forks_and_prefers_matching_non_generic_filename(self):
        target = self.repo("t/target", {"strata_decoder.py": CODE})
        inv = inspect(target)
        client = FakeClient(
            code_items=[
                {"repository": {"full_name": "aaa/fork-first", "fork": True}, "path": "strata_decoder.py"},
                {"repository": {"full_name": "bbb/other-name", "fork": False}, "path": "misc.py"},
                {"repository": {"full_name": "zzz/same-name", "fork": False}, "path": "pkg/strata_decoder.py"},
            ]
        )
        leads, _ = find_candidates({"input": "target", "metadata": {}}, inv, client)
        order = list(leads)
        self.assertEqual(order[:3], ["zzz/same-name", "bbb/other-name", "aaa/fork-first"])

    def test_generic_filename_gets_no_boost_in_code_search(self):
        target = self.repo("t/target-main", {"main.py": CODE})
        inv = inspect(target)
        client = FakeClient(
            code_items=[
                {"repository": {"full_name": "aaa/first-hit", "fork": False}, "path": "other.py"},
                {"repository": {"full_name": "zzz/generic-main", "fork": False}, "path": "src/main.py"},
            ]
        )
        leads, _ = find_candidates({"input": "target", "metadata": {}}, inv, client)
        self.assertEqual(list(leads)[:2], ["aaa/first-hit", "zzz/generic-main"])

    def test_cross_channel_convergence_promotes_multi_channel_leads_without_ai_inflation(self):
        target = self.repo("t/target", {"strata_decoder.py": CODE, "README.md": "# Strata Decoder\n"})
        inv = inspect(target)
        client = FakeClient(
            code_items=[
                {"repository": {"full_name": "aaa/code-only", "fork": False}, "path": "misc.py"},
                {"repository": {"full_name": "bbb/code-and-ai", "fork": False}, "path": "misc.py"},
                {"repository": {"full_name": "zzz/converged", "fork": False}, "path": "misc.py"},
            ],
            repo_items=[
                {"full_name": "zzz/converged", "fork": False},
            ],
        )

        class FakeAI:
            def suggest(self, t, i):
                return ["bbb/code-and-ai"]

        leads, _ = find_candidates({"input": "target", "metadata": {}}, inv, client, ai=FakeAI())
        order = list(leads)
        self.assertEqual(order[0], "zzz/converged")
        # AI must not promote bbb/code-and-ai ahead of aaa/code-only
        self.assertLess(order.index("aaa/code-only"), order.index("bbb/code-and-ai"))

    def test_zero_hit_paired_queries_continue_and_fallback_to_single_symbol(self):
        # 4 distinct subdirectories so search_terms produces 4 paired groups.
        target = self.repo(
            "t/target",
            {
                "mod_a/a.py": "def alpha_fork_only_one(): pass\ndef alpha_fork_only_two(): pass\n" + "x = 1\n" * 40,
                "mod_b/b.py": "def beta_fork_only_one(): pass\ndef beta_fork_only_two(): pass\n" + "x = 1\n" * 35,
                "mod_c/c.py": "def gamma_fork_only_one(): pass\ndef gamma_fork_only_two(): pass\n" + "x = 1\n" * 30,
                "mod_d/d.py": "def delta_shared_legacy(): pass\ndef delta_shared_helper(): pass\n" + "x = 1\n" * 25,
            },
        )
        inv = inspect(target)

        # Case A: first 3 paired groups return 0 hits, 4th returns the real upstream.
        def code_by_group(route):
            if "delta_shared_legacy" in route:
                return [{"repository": {"full_name": "origin/legacy", "fork": False}, "path": "mod_d/d.py"}]
            return []

        client = FakeClient(code_items=code_by_group)
        leads, _ = find_candidates({"input": "target", "metadata": {}}, inv, client)
        self.assertIn("origin/legacy", leads)
        code_queries = [q for q in client.queries if q.startswith("/search/code")]
        self.assertLessEqual(len(code_queries), 5)

        # Case B: all paired queries return 0 hits -> single-symbol fallback recovers upstream.
        target2 = self.repo(
            "t/target2",
            {
                "engine.py": "def unique_upstream_algorithm(): pass\ndef brand_new_fork_wrapper(): pass\n",
            },
        )
        inv2 = inspect(target2)

        def single_only(route):
            if "unique_upstream_algorithm" in route and "brand_new_fork_wrapper" not in route:
                return [{"repository": {"full_name": "origin/algo", "fork": False}, "path": "engine.py"}]
            return []

        client2 = FakeClient(code_items=single_only)
        leads2, _ = find_candidates({"input": "target2", "metadata": {}}, inv2, client2)
        self.assertIn("origin/algo", leads2)

    def test_code_search_http_error_short_circuits_without_fallback(self):
        target = self.repo(
            "t/target-err",
            {"engine.py": "def unique_upstream_algorithm(): pass\ndef brand_new_fork_wrapper(): pass\n"},
        )
        inv = inspect(target)

        class RateLimited:
            def __init__(self): self.code_calls = 0
            def get(self, route):
                if route.startswith("/search/code"):
                    self.code_calls += 1
                    raise AcquisitionError("HTTP 403: rate limit")
                return {"items": []}

        client = RateLimited()
        find_candidates({"input": "target", "metadata": {}}, inv, client)
        self.assertEqual(client.code_calls, 1)

    # --- Task 4: Directory-diverse search terms & C#/Java method extraction ---

    def test_search_terms_diversify_across_directories_round_robin(self):
        target = self.repo(
            "t/multi",
            {
                "src/allegro/big1.c": "static int allegroRenderBitmapOne(int x) {\n return x;\n}\n" + "int pad1 = 0;\n" * 80,
                "src/allegro/big2.c": "static int allegroRenderBitmapTwo(int x) {\n return x;\n}\n" + "int pad2 = 0;\n" * 70,
                "src/allegro/big3.c": "static int allegroRenderBitmapThree(int x) {\n return x;\n}\n" + "int pad3 = 0;\n" * 60,
                "src/app/editor.c": "static int spriteEditorCommitLayer(int x) {\n return x;\n}\n" + "int pad4 = 0;\n" * 20,
                "src/render/cel.c": "static int documentCelResizeFrame(int x) {\n return x;\n}\n" + "int pad5 = 0;\n" * 15,
            },
        )
        terms = inspect(target)["search_terms"]
        first_three = [g[0] for g in terms[:3]]
        self.assertEqual(first_three, ["allegroRenderBitmapOne", "spriteEditorCommitLayer", "documentCelResizeFrame"])

    def test_csharp_and_java_method_definitions_are_extracted_for_search(self):
        target = self.repo(
            "t/csharp",
            {
                "Parser.cs": (
                    "namespace MediaApp {\n"
                    "  public class Parser {\n"
                    "    public static ParsedInfo ParseReleaseTitle(string title) { return null; }\n"
                    "    private async Task<bool> ExtractSeriesMetadata(string path) { return true; }\n"
                    "  }\n"
                    "}\n"
                )
            },
        )
        terms = inspect(target)["search_terms"]
        self.assertEqual(terms, [["ParseReleaseTitle", "ExtractSeriesMetadata"]])

    # --- Task 5: Era alignment & deep shared-history root commits ---

    def test_era_ref_aligns_old_target_against_newer_candidate_and_falls_back(self):
        gh = GitHub(self.root / "cache-era")
        old_sha = "b" * 40
        routes = []

        def fake_get(route):
            routes.append(route)
            if route == "/repos/Sonarr/Sonarr":
                return {"full_name": "Sonarr/Sonarr", "pushed_at": "2026-01-15T00:00:00Z"}
            if route.startswith("/repos/Sonarr/Sonarr/commits?"):
                return [{"sha": old_sha}]
            if route == "/repos/Recent/Repo":
                return {"full_name": "Recent/Repo", "pushed_at": "2017-10-01T00:00:00Z"}
            if route == "/repos/Newer/Fork":
                return {"full_name": "Newer/Fork", "pushed_at": "2026-01-15T00:00:00Z"}
            if route.startswith("/repos/Newer/Fork/commits?"):
                return []
            raise AcquisitionError("unexpected route: " + route)

        with patch.object(gh, "get", side_effect=fake_get):
            self.assertEqual(gh.era_ref("Sonarr/Sonarr", "2017-06-01T00:00:00Z"), old_sha)
            self.assertIsNone(gh.era_ref("Recent/Repo", "2017-06-01T00:00:00Z"))
            self.assertIsNone(gh.era_ref("Newer/Fork", "2017-06-01T00:00:00Z"))
        self.assertFalse(any(r.startswith("/repos/Recent/Repo/commits") for r in routes))

        # Integration inside investigate(): acquires @old_sha and logs era alignment
        target = self.repo("t/old", {"engine.py": CODE})
        subprocess.run(["git", "init", "-q", str(target)], check=True)
        subprocess.run(["git", "-C", str(target), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(target), "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-qm", "old"],
            env={**os.environ, "GIT_AUTHOR_DATE": "2017-06-01T00:00:00Z", "GIT_COMMITTER_DATE": "2017-06-01T00:00:00Z"},
            check=True,
        )
        upstream = self.repo("Sonarr/Sonarr", {"engine.py": CODE})
        client = FakeClient(
            repos={"Sonarr/Sonarr": upstream},
            code_items=[{"repository": {"full_name": "Sonarr/Sonarr", "fork": False}, "path": "engine.py"}],
            era_refs={"Sonarr/Sonarr": old_sha},
        )
        case = investigate(str(target), [], self.root / "case-era", discover=True, client=client, max_candidates=1)
        self.assertEqual(client.acquired, [f"Sonarr/Sonarr@{old_sha}"])
        self.assertTrue(any(e["action"] == "era alignment" for e in case["discovery"]))

    def test_root_commits_detect_shared_history_beyond_log_limit_and_replay_cleanly(self):
        a = self.root / "git_a"
        a.mkdir()

        def run(cwd, *args):
            return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()

        run(a, "init", "-q")
        (a / "engine.py").write_text(CODE, encoding="utf-8")
        run(a, "add", ".")
        run(a, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-qm", "root")
        root_sha = run(a, "rev-parse", "HEAD")

        # Fork B from A at the root commit
        b = self.root / "git_b"
        subprocess.run(["git", "clone", "-q", str(a), str(b)], check=True)

        # Diverge both A and B by 6 commits each so a 3-commit log window has zero overlap
        for idx in range(6):
            (a / "a.txt").write_text(f"a-{idx}\n", encoding="utf-8")
            run(a, "add", ".")
            run(a, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-qm", f"a-{idx}")
            (b / "b.txt").write_text(f"b-{idx}\n", encoding="utf-8")
            run(b, "add", ".")
            run(b, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-qm", f"b-{idx}")

        with patch("fossil.acquire.LOG_LIMIT", 3):
            ha, hb = history(a), history(b)
            self.assertEqual(len(ha["commits"]), 3)
            self.assertEqual(ha.get("root_commits"), [root_sha])
            self.assertEqual(hb.get("root_commits"), [root_sha])
            case_dir = self.root / "case-roots"
            case = investigate(str(a), [str(b)], case_dir)
            self.assertEqual(case["comparisons"][0]["verdict"], "shared_history")
            self.assertIn(root_sha, case["comparisons"][0]["shared_commits"])
            replay(case_dir)


    def test_era_alignment_falls_back_to_default_head_when_pinned_acquire_fails(self):
        old_sha = "c" * 40
        target = self.repo("t/old-fallback", {"engine.py": CODE})
        subprocess.run(["git", "init", "-q", str(target)], check=True)
        subprocess.run(["git", "-C", str(target), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(target), "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-qm", "old"],
            env={**os.environ, "GIT_AUTHOR_DATE": "2017-06-01T00:00:00Z", "GIT_COMMITTER_DATE": "2017-06-01T00:00:00Z"},
            check=True,
        )
        upstream = self.repo("Sonarr/Sonarr", {"engine.py": CODE})

        class OfflinePinMiss(FakeClient):
            def acquire(self, value, destination):
                if "@" in value:
                    raise AcquisitionError("Requested revision unavailable in Git cache")
                return super().acquire(value, destination)

        client = OfflinePinMiss(
            repos={"Sonarr/Sonarr": upstream},
            code_items=[{"repository": {"full_name": "Sonarr/Sonarr", "fork": False}, "path": "engine.py"}],
            era_refs={"Sonarr/Sonarr": old_sha},
        )
        case = investigate(str(target), [], self.root / "case-era-fallback", discover=True, client=client, max_candidates=1)
        self.assertEqual(client.acquired, ["Sonarr/Sonarr"])
        self.assertEqual(case["comparisons"][0]["verdict"], "code_overlap")
        self.assertTrue(any(e["action"] == "era alignment fallback" for e in case["discovery"]))

if __name__ == "__main__":
    unittest.main()
