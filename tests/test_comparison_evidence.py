import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fossil.cli import main
from fossil.compare import compare
from fossil.discovery import find_candidates
from fossil.inventory import budget, inspect

SOURCE = '''def normalize_contact_rows(source_entries, user_groups):
    collected_by_city = {}
    for entry in source_entries:
        provided_aliases = entry.get("aliases", [])
        city_label = entry.get("city", "unlisted").strip().casefold()
        clean_display_name = entry.get("display", "").strip()
        if not clean_display_name or city_label not in user_groups:
            continue
        composite_handle = (clean_display_name.casefold(), tuple(sorted(set(provided_aliases))))
        location_index = collected_by_city.setdefault(city_label, {})
        record = location_index.setdefault(composite_handle, {"count": 0, "contact_ids": []})
        record["count"] += 1
        record["contact_ids"].extend(str(x) for x in entry.get("ids", ()) if str(x).isdigit())
    return [(city, tuple(sorted(entries.items()))) for city, entries in sorted(collected_by_city.items())]
'''
COPY = SOURCE.replace("source_entries", "address_rows").replace("composite_handle", "identity_key")
COMPACT = "    return [(city, tuple(sorted(entries.items()))) for city, entries in sorted(collected_by_city.items())]"
WRAP = """    return [
        (city, tuple(sorted(entries.items())))
        for city, entries in sorted(collected_by_city.items())
    ]"""


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def put(self, path, text):
        f = self.root / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")

    def test_line_wrapping_does_not_change_token_overlap(self):
        for folder, text in (
            ("target", COPY), ("candidate", SOURCE),
            ("target-wrap", COPY.replace(COMPACT, WRAP)),
            ("candidate-wrap", SOURCE.replace(COMPACT, WRAP)),
        ):
            self.put(folder + "/export.py", text)
        def inv(folder):
            return inspect(self.root / folder)
        self.assertEqual(inv("target")["files"][0]["tokens"], inv("target-wrap")["files"][0]["tokens"])
        plain, wrapped = compare(inv("target"), inv("candidate")), compare(inv("target-wrap"), inv("candidate-wrap"))
        self.assertEqual(plain["verdict"], "code_overlap")
        self.assertEqual(plain["verdict"], wrapped["verdict"])
        self.assertEqual([m["tokens"] for m in plain["matches"]], [m["tokens"] for m in wrapped["matches"]])

    def test_separately_versioned_nested_cmake_project_is_component_not_application(self):
        self.put("app/CMakeLists.txt", "project(Editor C CXX)\nadd_subdirectory(src/graphics)\n")
        self.put("app/src/graphics/CMakeLists.txt", "project(GRAPHICS C CXX)\nset(GRAPHICS_VERSION 4.4.2)\n")
        self.put("app/src/graphics/draw.py", SOURCE)
        self.put("app/src/panel/CMakeLists.txt", "project(PANEL CXX)\n")
        self.put("app/src/panel/widget.py", "def render(): return 'panel'\n")
        self.put("candidate/draw.py", SOURCE)
        a, b = inspect(self.root / "app"), inspect(self.root / "candidate")
        contexts = {f["path"]: f["context"] for f in a["files"]}
        self.assertEqual(contexts["src/graphics/draw.py"], "nested component")
        self.assertEqual(contexts["src/panel/widget.py"], "application")
        self.assertEqual(compare(a, b)["verdict"], "component_overlap")
        self.assertEqual(compare(a, b)["application_token_coverage"], 0)

    def test_stripped_cmake_root_still_records_the_component_boundary(self):
        self.put("app/CMakeLists.txt", "cmake_minimum_required(VERSION 3.4)\nadd_subdirectory(src/graphics)\n")
        self.put("app/src/graphics/CMakeLists.txt", "project(Graphics VERSION 4.4.2)\n")
        self.put("app/src/graphics/draw.py", SOURCE)
        modern = inspect(self.root / "app")
        legacy = inspect(self.root / "app", legacy_context=True)
        self.assertEqual(modern["files"][-1]["context"], "nested component")
        self.assertEqual(legacy["files"][-1]["context"], "application")

    def test_large_application_keeps_a_bounded_component_sample(self):
        def entry(path, context, n):
            return {"path": path, "context": context, "tokens": ["token"] * n,
                    "token_lines": [1] * n, "source": True}
        files = [
            entry("app.c", "application", 200),
            entry("src/graphics/draw.c", "nested component", 200),
            entry("vendor/tool.c", "vendored/external", 200),
        ]
        with patch("fossil.inventory.MAX_TOTAL_TOKENS", 100):
            budget(files, [])
        self.assertEqual([len(f["tokens"]) for f in files], [80, 20, 0])

    def test_direct_compare_uses_no_discovery(self):
        self.put("target/export.py", SOURCE)
        self.put("candidate/export.py", SOURCE)
        case = self.root / "case"
        with contextlib.redirect_stdout(io.StringIO()), patch(
            "fossil.discovery.find_candidates", side_effect=AssertionError("unexpected search")
        ):
            status = main(["compare", str(self.root / "target"), str(self.root / "candidate"), "--case", str(case)])
        self.assertEqual(status, 0)
        saved = json.loads((case / "case.json").read_text())
        self.assertEqual(saved["discovery"], [])
        self.assertEqual(saved["comparisons"][0]["verdict"], "code_overlap")

    def test_missing_direct_candidate_fails_with_saved_case(self):
        self.put("target/export.py", SOURCE)
        case = self.root / "case"
        with contextlib.redirect_stdout(io.StringIO()):
            status = main(["compare", str(self.root / "target"), "missing/fixture",
                           "--case", str(case), "--cache", str(self.root / "cache"), "--offline"])
        self.assertEqual(status, 2)
        saved = json.loads((case / "case.json").read_text())
        self.assertEqual(saved["comparisons"], [])
        self.assertIn("Offline", saved["leads"][0]["status"])

    def test_consistent_go_package_name_seeds_one_unverified_candidate(self):
        self.put("subject/file.go", "package mapstructure\n")
        self.put("subject/file_test.go", "package mapstructure_test\n")
        self.put("subject/example/cmd.go", "package main\n")
        class Github:
            def get(self, route):
                if "q=mapstructure+in%3Aname" in route:
                    return {"items": [{"full_name":"current/mapstructure"}, {"full_name":"known/mapstructure"}, {"full_name":"later/mapstructure"}]}
                return {"items":[]}
        leads, _ = find_candidates({"input":"subject"}, inspect(self.root / "subject"), Github(), exclude={"current/mapstructure"})
        self.assertEqual(next(iter(leads), None), "known/mapstructure")
        self.assertIn("package", leads["known/mapstructure"][0].lower())
        self.assertNotIn("package", leads["later/mapstructure"][0].lower())
