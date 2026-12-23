"""Hostile repositories, damaged cases and failed network reads must not run code, leak files or end a run."""
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch

from fossil.acquire import AcquisitionError, acquire_local, extract_zip, history
from fossil.ai import Advisor, parse_suggestions
from fossil.case import NEWLINES, investigate, replay
from fossil.cli import main
from fossil.github import GitHub
from fossil.inventory import dependencies, inspect, manifest_name, python_tokens

SOURCE = "def compute(alpha, beta):\n" + "".join(f"    value_{i} = alpha_{i} + beta_{i} * gamma_{i}\n" for i in range(60)) + "    return value_0\n"


def git(path, *args, **kw):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", "-C", str(path), *args], env=env, capture_output=True, check=True, **kw).stdout


class Body(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)

    def project(self, name, *, repo=False, files=None):
        path = self.root / name
        path.mkdir()
        for rel, text in {"core.py": SOURCE, **(files or {})}.items():
            (path / rel).write_text(text, encoding="utf-8")
        if repo:
            git(path, "init", "-q")
            git(path, "add", "-A")
            git(path, "commit", "-qm", "first")
        return path

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([str(a) for a in args])
        return code, out.getvalue(), err.getvalue()


@unittest.skipIf(os.name == "nt", "uses a POSIX shell command as the hostile filter")
class HostileRepository(Base):
    def test_content_filter_in_repository_config_never_runs(self):
        path = self.project("evil", repo=True, files={".gitattributes": "*.py filter=a=b.c\n"})
        ran = self.root / "ran"
        for key in ("clean", "process"):
            git(path, "config", f"filter.a=b.c.{key}", f"touch '{ran}'; cat")
        git(path, "config", "filter.a=b.c.required", "true")
        os.utime(path / "core.py", (1, 1))  # makes `git status` read the file again
        self.assertTrue(history(path)["available"])
        self.assertFalse(ran.exists())

    def test_signature_program_in_repository_config_never_runs(self):
        path = self.project("evil", repo=True)
        ran, program = self.root / "ran", self.root / "gpg.sh"
        program.write_text(f"#!/bin/sh\ntouch '{ran}'\n")
        program.chmod(0o755)
        head, _, message = git(path, "cat-file", "commit", "HEAD").partition(b"\n\n")
        signed = head + b"\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n x\n -----END PGP SIGNATURE-----\n\n" + message
        git(path, "update-ref", "HEAD", git(path, "hash-object", "-t", "commit", "-w", "--stdin", input=signed).decode().strip())
        git(path, "config", "log.showSignature", "true")
        git(path, "config", "gpg.program", str(program))
        self.assertEqual(len(history(path)["commits"]), 1)
        self.assertFalse(ran.exists())

    def test_dirty_state_is_still_reported(self):
        path = self.project("plain", repo=True)
        self.assertFalse(history(path)["dirty"])
        (path / "core.py").write_text(SOURCE + "# changed\n")
        self.assertTrue(history(path)["dirty"])

    def test_inherited_git_dir_does_not_redirect_history(self):
        a, b = self.project("a", repo=True), self.project("b", repo=True, files={"b.txt": "b"})
        with patch.dict(os.environ, {"GIT_DIR": str(b / ".git"), "GIT_WORK_TREE": str(b)}):
            self.assertEqual(history(a)["head"], git(a, "-c", "core.bare=false", "--git-dir", str(a / ".git"), "rev-parse", "HEAD").decode().strip())


class PrivateFiles(Base):
    def test_ignored_files_are_never_copied_when_git_fails(self):
        path = self.project("app", repo=True, files={".gitignore": "secret.txt\n", "secret.txt": "private"})
        (path / ".git" / "HEAD").write_text("")  # Git no longer recognises the repository
        with self.assertRaisesRegex(AcquisitionError, "ignored files"):
            acquire_local(str(path), self.root / "snap")
        self.assertFalse((self.root / "snap" / "secret.txt").exists())

    @unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() == 0, "needs root to change ownership")
    def test_repository_owned_by_another_user_still_leaves_ignored_files_out(self):
        path = self.project("app", repo=True, files={".gitignore": "secret.txt\n", "secret.txt": "private"})
        for p in [path, *path.rglob("*")]:
            os.chown(p, 12345, 12345)
        info = acquire_local(str(path), self.root / "snap")
        self.assertTrue(info["git"]["available"])
        self.assertTrue((self.root / "snap" / "core.py").exists())
        self.assertFalse((self.root / "snap" / "secret.txt").exists())


class OddInputs(Base):
    @unittest.skipIf(os.name == "nt" or os.uname().sysname == "Darwin", "filesystem requires Unicode names")
    def test_filename_that_is_not_utf8_is_skipped_not_fatal(self):
        path, other = self.project("latin"), self.project("other")
        with open(os.fsencode(path) + b"/caf\xe9.py", "w") as f:
            f.write("x = 1\n")
        case = investigate(str(path), [str(other)], self.root / "case")
        self.assertEqual(case["comparisons"][0]["verdict"], "code_overlap")
        self.assertTrue(any("not UTF-8" in w for w in case["target"]["warnings"]))

    def test_damaged_and_encrypted_zips_are_reported(self):
        archive = self.root / "a.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("a.py", "x" * 500)
        good = archive.read_bytes()
        damaged = bytearray(good)
        damaged[100] ^= 1
        encrypted = bytearray(good)
        encrypted[6] |= 1
        encrypted[good.index(b"PK\x01\x02") + 8] |= 1
        for data in (damaged, encrypted):
            archive.write_bytes(data)
            with self.subTest(), self.assertRaisesRegex(AcquisitionError, "ZIP cannot be read"):
                extract_zip(archive, self.root / "out")

    def test_deeply_nested_files_do_not_end_the_run(self):
        deep = "[" * 200_000
        self.assertEqual(dependencies("package.json", deep), [])
        self.assertEqual(dependencies("pyproject.toml", "a=" + deep), [])
        self.assertEqual(manifest_name("Cargo.toml", "a=" + deep), "")
        self.assertTrue(python_tokens("x = " + "-" * 200_000 + "1")[0])

    def test_form_feed_does_not_shift_quoted_lines(self):
        text = "\f\n" * 5 + SOURCE + "# Based on https://github.com/octo/origin\n"
        a, b = self.project("a", files={"core.py": text}), self.project("b", files={"core.py": text})
        case = investigate(str(a), [str(b)], self.root / "case")
        self.assertTrue(case["comparisons"][0]["matches"][0]["example"].startswith("def compute"))
        self.assertEqual(case["target"]["inventory"]["references"][0]["line"], text.count("\n"))
        replay(self.root / "case")

    def test_cases_from_before_line_rule_replay_with_the_old_lines(self):
        text = "\f\n" * 5 + SOURCE + "# Based on https://github.com/octo/origin\n"
        a, b = self.project("a", files={"core.py": text}), self.project("b", files={"core.py": text})
        path = self.root / "case"
        case = investigate(str(a), [str(b)], path)
        self.assertEqual(case["parameters"].pop("line_breaks"), NEWLINES)
        for item in (case["target"], case["comparisons"][0]["candidate"]):
            item["inventory"]["references"] = inspect(path / item["snapshot"], legacy_lines=True)["references"]
        lines = text.splitlines()
        for m in case["comparisons"][0]["matches"]:
            m["example"] = "\n".join(lines[m["target_lines"][0] - 1:min(m["target_lines"][1], m["target_lines"][0] + 10)])
        (path / "case.json").write_text(json.dumps(case), encoding="utf-8")
        replay(path)


class SavedCases(Base):
    def test_one_damaged_case_does_not_hide_the_others(self):
        cases = self.root / "cases"
        for name, text in (("a", "{"), ("b", "[]"), ("c", json.dumps({"id": "fine", "created_at": "now", "target": {"input": "x"}}))):
            (cases / name).mkdir(parents=True)
            (cases / name / "case.json").write_text(text)
        code, out, err = self.run_cli("history", "--cases", cases)
        self.assertEqual((code, out.split()[1]), (0, "fine"))
        self.assertEqual(err.count("skipped"), 2)

    def test_replay_of_an_incomplete_ledger_is_an_error_message(self):
        a, b = self.project("a"), self.project("b")
        case = investigate(str(a), [str(b)], self.root / "case")
        for broken in ({}, {k: v for k, v in case.items() if k != "version"}, {**case, "target": {"input": "x"}}, {**case, "comparisons": [{}]}):
            (self.root / "case" / "case.json").write_text(json.dumps(broken))
            with self.subTest():
                code, _, err = self.run_cli("replay", self.root / "case")
                self.assertEqual(code, 2)
                self.assertIn("Fossil:", err)

    def test_interrupted_save_keeps_the_previous_ledger(self):
        a, b, c = self.project("a"), self.project("b"), self.project("c")
        path = self.root / "case"
        real, calls = Path.write_text, []

        def cut_short(self_, text, *args, **kwargs):
            if "case.json" in self_.name:
                calls.append(self_)
                if len(calls) == 2:
                    real(self_, text[: len(text) // 2], *args, **kwargs)
                    raise KeyboardInterrupt
            return real(self_, text, *args, **kwargs)

        with patch.object(Path, "write_text", cut_short), self.assertRaises(KeyboardInterrupt):
            investigate(str(a), [str(b), str(c)], path)
        self.assertEqual(len(json.loads((path / "case.json").read_text(encoding="utf-8"))["comparisons"]), 1)

    def test_follow_up_without_discovery_revisits_github_candidates(self):
        a, b = self.project("a"), self.project("b")
        case = investigate(str(a), [str(b)], self.root / "first")
        case["comparisons"][0]["candidate"]["input"] = "https://github.com/octo/origin"
        (self.root / "first" / "case.json").write_text(json.dumps(case))
        asked = []

        def acquire(client, value, destination):
            asked.append(value)
            return acquire_local(str(b), destination)

        with patch.object(GitHub, "acquire", acquire), patch.object(GitHub, "canonical", lambda *_: None), patch.object(GitHub, "era_ref", lambda *_: None):
            code, out, _ = self.run_cli("investigate", a, "--follow-up", self.root / "first", "--no-discovery", "--case", self.root / "second", "--cache", self.root / "cache")
        self.assertEqual((code, asked), (0, ["https://github.com/octo/origin"]))
        self.assertIn("code_overlap", out)

    def test_named_candidate_that_could_not_be_compared_fails_the_command(self):
        a, b = self.project("a"), self.project("b")
        code, _, err = self.run_cli("investigate", a, "--candidate", b, "--candidate", "octo/missing", "--no-discovery", "--offline",
                                    "--case", self.root / "case", "--cache", self.root / "cache")
        self.assertEqual(code, 2)
        self.assertIn("octo/missing was not compared", err)
        self.assertEqual(len(json.loads((self.root / "case" / "case.json").read_text())["comparisons"]), 1)


class Network(Base):
    def test_broken_responses_are_failed_requests_not_crashes(self):
        class Cut(Body):
            def read(self, *_):
                raise IncompleteRead(b"")
        client = GitHub(self.root / "cache")
        for body in (Cut(), Body(b"<html>busy</html>")):
            with self.subTest(), patch("fossil.github.urlopen", return_value=body), self.assertRaises(AcquisitionError):
                client.get("/repos/octo/origin")
        self.assertFalse(list((self.root / "cache").rglob("*.json")))

    def test_fetched_tag_is_reused_offline(self):
        upstream = self.project("upstream", repo=True)
        cache = self.root / "cache"
        client = GitHub(cache, offline=True)
        repo = cache / "git" / "octo--origin"
        repo.parent.mkdir(parents=True)
        shutil.copytree(upstream, repo)
        head = git(repo, "rev-parse", "HEAD").decode().strip()
        import fossil.github as module
        real = module.git

        def fetched(path, *args, **kw):
            if args[0] == "fetch":
                (path / ".git" / "FETCH_HEAD").write_text(head + "\t\ttag 'v1'\n")
                return ""
            return real(path, *args, **kw)

        client.offline = False
        with patch.object(module, "git", fetched), patch.object(GitHub, "get", side_effect=AcquisitionError("no network")):
            self.assertEqual(client.acquire("octo/origin@v1", self.root / "one")["git"]["head"], head)
        again = GitHub(cache, offline=True)
        self.assertEqual(again.acquire("octo/origin@v1", self.root / "two")["git"]["head"], head)

    def test_advisor_tolerates_fences_and_odd_replies(self):
        self.assertEqual(parse_suggestions('Sure:\n```json\n{"candidates": ["octo/origin"]}\n```'), ["octo/origin"])
        self.assertEqual(parse_suggestions("[1]"), [])
        with patch.dict(os.environ, {"FOSSIL_AI_KEY": "k", "FOSSIL_AI_MODEL": "m"}):
            advisor = Advisor()
        for body in (b"[]", b'{"choices": [null]}'):
            with self.subTest(), patch("fossil.ai.urlopen", return_value=Body(body)), self.assertRaises(AcquisitionError):
                advisor.ask({})

    def test_advisor_key_is_not_forwarded_on_redirect(self):
        with patch.dict(os.environ, {"FOSSIL_AI_KEY": "k", "FOSSIL_AI_MODEL": "m"}):
            advisor = Advisor()
        with patch("fossil.ai.urlopen", return_value=Body(b'{"choices":[{"message":{"content":"hi"}}]}')) as opened:
            advisor.ask({})
        request = opened.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer k")
        self.assertNotIn("Authorization", request.headers)


if __name__ == "__main__":
    unittest.main()
