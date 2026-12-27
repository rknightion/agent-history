#!/usr/bin/env python3
"""Tests for bin/leak-scan and bin/leak-terms-hash. Stdlib unittest only.

Run from the repository root: `python3 -m unittest discover -s bin -p 'test_leak_scan.py'`.
Every term here is synthetic. Shapes the public patterns refuse (private addresses) are built at
run time so this file never carries one in clear.
"""
from __future__ import annotations

import base64
import importlib.machinery
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

BIN = Path(__file__).resolve().parent
SCAN = BIN / "leak-scan"
HASH = BIN / "leak-terms-hash"


def load(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


TERMS = "\n".join([
    "# synthetic private list",
    "customer#1\tlit:Zebracorp Holdings",
    "host#1\tlit:vault-7.quillorchard.example",
    "email#1\tlit:marlow.fenwick@quillorchard.example",
    "id#1\tlit:4471902",
    "task#1\tre:\\bQRX-\\d{4}\\b",
]) + "\n"

PUBLIC = "\n".join([
    "# generic shapes",
    "rfc1918\tre:\\b10\\.\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}\\b",
]) + "\n"


def private_ip() -> str:
    return ".".join(["10", "20", "30", "40"])


class Repo:
    """A throwaway repository root carrying the scanner's committed config files."""

    def __init__(self, tmp: Path, terms: str | None = TERMS):
        self.root = tmp / "repo"
        self.root.mkdir()
        (self.root / "bin").mkdir()
        shutil.copy2(SCAN, self.root / "bin/leak-scan")
        (self.root / "leak-patterns.public.txt").write_text(PUBLIC)
        (self.root / "leak-scan.repo").write_text("demo\n")
        (self.root / "leak-scan.binary-allow").write_text("# globs\nassets/*.png\n")
        self.config = tmp / "xdg"
        (self.config / "leak-scan").mkdir(parents=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("LEAK_") and k != "CI"}
        self.env["XDG_CONFIG_HOME"] = str(self.config)
        self.env["HOME"] = str(tmp / "home")
        self.env["GIT_CONFIG_GLOBAL"] = str(tmp / "gitconfig")
        self.env["GIT_CONFIG_NOSYSTEM"] = "1"
        if terms is not None:
            (self.config / "leak-scan/demo.txt").write_text(terms)

    def write(self, rel: str, data) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            path.write_bytes(data)
        else:
            path.write_text(data)
        return path

    def scan(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / "bin/leak-scan"), *args], cwd=self.root,
                              env={**self.env, **(env or {})}, capture_output=True, text=True, timeout=120)

    def git(self, *args: str, env: dict | None = None) -> str:
        base = {**self.env, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}
        return subprocess.run(["git", "-C", str(self.root), *args], env={**base, **(env or {})}, check=True,
                              capture_output=True, text=True).stdout

    def init(self) -> None:
        self.git("init", "-q", "-b", "main")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "tag.gpgsign", "false")


class LeakScanTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="leak-scan-test-")
        self.tmp = Path(self._tmp.name)
        self.repo = Repo(self.tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def assertClean(self, proc: subprocess.CompletedProcess) -> None:
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def assertHit(self, proc: subprocess.CompletedProcess, *fragments: str) -> None:
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        for fragment in fragments:
            self.assertIn(fragment, proc.stdout)


class FailClosed(LeakScanTestCase):
    def test_no_term_source_exits_2(self):
        (self.repo.config / "leak-scan/demo.txt").unlink()
        self.repo.write("a.txt", "hello\n")
        proc = self.repo.scan("--path", ".")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("no private term source", proc.stderr)

    def test_empty_list_exits_2(self):
        self.repo.write("a.txt", "hello\n")
        proc = self.repo.scan("--path", ".", env={"LEAK_TERMS": "# only a comment\n\n"})
        self.assertEqual(proc.returncode, 2)

    def test_regex_compile_error_and_posix_class_exit_2(self):
        self.repo.write("a.txt", "hello\n")
        for bad in ("x\tre:(unclosed", "x\tre:[[:alpha:]]"):
            proc = self.repo.scan("--path", ".", env={"LEAK_TERMS": bad + "\n"})
            self.assertEqual(proc.returncode, 2, bad)
            self.assertNotIn("unclosed", proc.stdout + proc.stderr)

    def test_malformed_line_exits_2_without_echoing_it(self):
        self.repo.write("a.txt", "hello\n")
        proc = self.repo.scan("--path", ".", env={"LEAK_TERMS": "Zebracorp without a tab\n"})
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("Zebracorp", proc.stdout + proc.stderr)

    def test_zero_files_exits_2(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        proc = self.repo.scan("--path", str(empty))
        self.assertEqual(proc.returncode, 2)

    def test_missing_public_patterns_exit_2(self):
        (self.repo.root / "leak-patterns.public.txt").unlink()
        self.repo.write("a.txt", "hello\n")
        self.assertEqual(self.repo.scan("--path", ".").returncode, 2)

    def test_unexpected_exception_is_generic(self):
        module = load("leak_scan_exc", SCAN)

        def boom(*_args, **_kwargs):
            raise RuntimeError("Zebracorp Holdings secret detail")

        module.load_terms = boom
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(["--path", str(self.repo.root), "--root", str(self.repo.root)])
        self.assertEqual(code, 2)
        self.assertNotIn("Zebracorp", out.getvalue() + err.getvalue())
        self.assertIn("internal error", err.getvalue())

    def test_shallow_repository_history_exits_2(self):
        self.repo.init()
        self.repo.write("a.txt", "one\n")
        self.repo.git("add", "a.txt")
        self.repo.git("commit", "-q", "-m", "one")
        self.repo.write("a.txt", "two\n")
        self.repo.git("commit", "-q", "-am", "two")
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{self.repo.root}", str(clone)], check=True,
                       env=self.repo.env, capture_output=True)
        proc = subprocess.run([sys.executable, str(self.repo.root / "bin/leak-scan"), "--history",
                               "--root", str(self.repo.root)], cwd=clone, env=self.repo.env, capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("shallow", proc.stderr)


class Matching(LeakScanTestCase):
    def test_hit_prints_path_line_label_only(self):
        self.repo.write("docs/notes.md", "intro\nwe met Zebracorp Holdings today\n")
        proc = self.repo.scan("--path", ".")
        self.assertHit(proc, "docs/notes.md:2: customer#1")
        self.assertNotIn("Zebracorp", proc.stdout + proc.stderr)
        self.assertNotIn("we met", proc.stdout + proc.stderr)

    def test_every_occurrence_is_reported(self):
        self.repo.write("a.txt", "Zebracorp Holdings\nclean\nzebracorp holdings again\n")
        self.assertHit(self.repo.scan("--path", "."), "a.txt:1: customer#1", "a.txt:3: customer#1")

    def test_clean_tree_reports_file_count(self):
        self.repo.write("a.txt", "nothing to see\n")
        proc = self.repo.scan("--path", ".")
        self.assertClean(proc)
        self.assertRegex(proc.stdout, r"clean \(\d+ files\)")

    def test_literal_with_punctuation_matches_on_normalised_tokens(self):
        self.repo.write("a.cfg", "url = https://Vault-7.QuillOrchard.example/v1\n")
        self.repo.write("b.cfg", "contact: Marlow.Fenwick@QuillOrchard.example\n")
        self.repo.write("c.cfg", "tenant4471902\n")
        proc = self.repo.scan("--path", ".")
        self.assertHit(proc, "a.cfg:1: host#1", "b.cfg:1: email#1", "c.cfg:1: id#1")

    def test_literal_does_not_match_inside_a_longer_number(self):
        self.repo.write("a.txt", "build 144719023 ok\n")
        self.assertClean(self.repo.scan("--path", "."))

    def test_regex_terms_are_case_insensitive(self):
        self.repo.write("a.txt", "see qrx-1234\n")
        self.assertHit(self.repo.scan("--path", "."), "a.txt:1: task#1")

    def test_normalised_pass_defeats_zero_width_fullwidth_and_line_splits(self):
        self.repo.write("zw.txt", "Zebra\u200bcorp Holdings\n")
        self.repo.write("fw.txt", "\uff3aebracorp holdings\n")
        self.repo.write("split.txt", "first Zebracorp\nHoldings second\n")
        self.repo.write("glued.txt", "ZEBRACORP-holdings\n")
        proc = self.repo.scan("--path", ".")
        self.assertHit(proc, "zw.txt:1: customer#1", "fw.txt:1: customer#1", "split.txt:1: customer#1",
                       "glued.txt:1: customer#1")

    def test_regexes_also_run_on_the_zero_width_stripped_line(self):
        self.repo.write("a.txt", "see QRX-12\u200b34\n")
        self.assertHit(self.repo.scan("--path", "."), "a.txt:1: task#1")

    def test_base64_encoded_term_is_found(self):
        encoded = base64.b64encode(b"note: Zebracorp Holdings owns this").decode()
        self.repo.write("blob.txt", f"data = {encoded}\n")
        self.assertHit(self.repo.scan("--path", "."), "blob.txt:1: customer#1 (base64)")

    def test_file_names_and_dotfiles_are_scanned_and_vendored_dirs_skipped(self):
        self.repo.write("reports/zebracorp-holdings.md", "clean\n")
        self.repo.write(".env.example", "HOST=vault-7.quillorchard.example\n")
        self.repo.write("node_modules/pkg/index.js", "Zebracorp Holdings\n")
        self.repo.write(".git-not-a-repo/x", "clean\n")
        proc = self.repo.scan("--path", ".")
        self.assertHit(proc, "reports/zebracorp-holdings.md:name: customer#1", ".env.example:1: host#1")
        self.assertNotIn("node_modules", proc.stdout)

    def test_public_patterns_always_apply(self):
        self.repo.write("net.txt", f"gateway {private_ip()}\n")
        self.assertHit(self.repo.scan("--path", "."), "net.txt:1: rfc1918")

    def test_binary_file_refused_unless_allowlisted(self):
        self.repo.write("assets/logo.png", b"\x89PNG\x00\x01binary")
        self.assertClean(self.repo.scan("--path", "."))
        self.repo.write("dist/blob.bin", b"\x00\x01\x02")
        self.assertHit(self.repo.scan("--path", "."), "dist/blob.bin:0: binary-not-allowed")


class Sources(LeakScanTestCase):
    def test_env_terms_win_over_file_and_default(self):
        self.repo.write("a.txt", "Zebracorp Holdings\nonly-in-env-term\n")
        proc = self.repo.scan("--path", ".", env={"LEAK_TERMS": "envterm\tlit:only-in-env-term\n"})
        self.assertHit(proc, "a.txt:2: envterm")
        self.assertNotIn("customer#1", proc.stdout)

    def test_terms_file_wins_over_default(self):
        terms = self.tmp / "t.txt"
        terms.write_text("filterm\tlit:only-in-env-term\n")
        self.repo.write("a.txt", "Zebracorp Holdings\nonly-in-env-term\n")
        proc = self.repo.scan("--path", ".", env={"LEAK_TERMS_FILE": str(terms)})
        self.assertHit(proc, "a.txt:2: filterm")
        self.assertNotIn("customer#1", proc.stdout)

    def test_public_only_warns_and_skips_private_terms(self):
        (self.repo.config / "leak-scan/demo.txt").unlink()
        self.repo.write("a.txt", "Zebracorp Holdings\n")
        proc = self.repo.scan("--path", ".", "--public-only")
        self.assertClean(proc)
        self.assertIn("PUBLIC PATTERNS ONLY", proc.stderr)

    def test_hashed_terms_match_like_their_literals(self):
        hashed = subprocess.run([sys.executable, str(HASH), "--salt", "s4lt"], input=TERMS, capture_output=True,
                                text=True, check=True).stdout
        self.assertNotIn("Zebracorp", hashed)
        self.assertNotIn("quillorchard", hashed.lower())
        self.assertIn("re:\\bQRX-\\d{4}\\b", hashed)
        self.assertIn("customer#1\th:s4lt:", hashed)
        self.repo.write("a.txt", "Zebracorp  Holdings\nvault-7.quillorchard.example\nqrx-0001\n")
        self.repo.write("b.txt", "MARLOW.FENWICK@quillorchard.example\nid 4471902\n")
        proc = self.repo.scan("--path", ".", env={"LEAK_TERMS": hashed})
        self.assertHit(proc, "a.txt:1: customer#1", "a.txt:2: host#1", "a.txt:3: task#1", "b.txt:1: email#1",
                       "b.txt:2: id#1")

    def test_hash_helper_refuses_a_literal_it_cannot_find(self):
        proc = subprocess.run([sys.executable, str(HASH)], input="x\tlit:one two three four five six\n",
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("three", proc.stdout + proc.stderr)
        proc = subprocess.run([sys.executable, str(HASH)], input="x\tlit:   \n", capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)


class GitModes(LeakScanTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo.init()
        self.repo.write("a.txt", "clean\n")
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", "init")

    def test_path_skips_ignored_files_until_force_added(self):
        self.repo.write(".gitignore", "scratch/\n*.tmp\nnode_modules/\n")
        self.repo.write("scratch/private.txt", "Zebracorp Holdings\n")
        self.repo.write("scratch/other.txt", "QRX-1234\n")
        self.repo.write("notes.tmp", "QRX-1234\n")
        self.assertClean(self.repo.scan("--path", "."))
        self.assertHit(self.repo.scan("--path", "scratch"), "private.txt:1: customer#1")
        self.repo.git("add", "-f", "scratch/private.txt")
        proc = self.repo.scan("--path", ".")
        self.assertHit(proc, "scratch/private.txt:1: customer#1")
        self.assertNotIn("task#1", proc.stdout)

    def test_path_scans_tracked_files_even_in_ignored_dependency_dirs(self):
        self.repo.write(".gitignore", "node_modules/\n")
        self.repo.write("node_modules/pkg/index.js", "QRX-1234\n")
        self.repo.git("add", "-f", "node_modules/pkg/index.js")
        self.assertHit(self.repo.scan("--path", "."), "node_modules/pkg/index.js:1: task#1")

    def test_path_fails_closed_on_unreadable_index(self):
        self.repo.write(".git/index", b"broken")
        self.assertEqual(self.repo.scan("--path", ".").returncode, 2)

    def linked_worktree(self):
        worktree = self.tmp / "Zebracorp Holdings"
        self.repo.git("worktree", "add", "-q", "--detach", str(worktree))
        return worktree

    def test_linked_worktree_metadata_is_not_source(self):
        worktree = self.linked_worktree()
        self.assertIn("Zebracorp-Holdings", (worktree / ".git").read_text())
        self.assertClean(self.repo.scan("--path", str(worktree)))

    def test_linked_worktree_path_alias_is_not_source(self):
        alias = self.tmp / "alias"
        alias.symlink_to(self.tmp, target_is_directory=True)
        worktree = alias / "Zebracorp Holdings"
        self.repo.git("worktree", "add", "-q", "--detach", str(worktree))
        admin = Path((worktree / ".git").read_text().removeprefix("gitdir: ").strip())
        (admin / "gitdir").write_text(str(worktree / ".git") + "\n")
        self.assertClean(self.repo.scan("--path", str(worktree)))

    def test_verified_relative_linked_worktree_pointer_is_not_source(self):
        worktree = self.linked_worktree()
        control = worktree / ".git"
        admin = Path(control.read_text().removeprefix("gitdir: ").strip())
        before = self.repo.git("-C", str(worktree), "rev-parse", "HEAD")
        control.write_text("gitdir: " + os.path.relpath(admin, worktree.resolve()) + "\n")
        self.assertEqual(self.repo.git("-C", str(worktree), "rev-parse", "HEAD"), before)
        self.assertClean(self.repo.scan("--path", str(worktree)))

    def test_linked_worktree_tracked_and_untracked_source_still_fail(self):
        worktree = self.linked_worktree()
        pointer = (worktree / ".git").read_text()
        for name, tracked in (("tracked.txt", True), ("untracked.txt", False)):
            with self.subTest(tracked=tracked):
                path = worktree / name
                path.write_text(pointer)
                if tracked:
                    self.repo.git("-C", str(worktree), "add", name)
                self.assertHit(self.repo.scan("--path", str(worktree)), f"{name}:1: customer#1")
                path.unlink()

    def test_linked_worktree_tracked_and_untracked_secrets_still_fail(self):
        worktree = self.linked_worktree()
        for name, tracked in (("tracked.cfg", True), ("untracked.cfg", False)):
            with self.subTest(tracked=tracked):
                path = worktree / name
                path.write_text(f"gateway {private_ip()}\n")
                if tracked:
                    self.repo.git("-C", str(worktree), "add", name)
                self.assertHit(self.repo.scan("--path", str(worktree)), f"{name}:1: rfc1918")
                path.unlink()

    def test_linked_worktree_source_names_still_fail(self):
        worktree = self.linked_worktree()
        for name, tracked in (("Zebracorp-Holdings-tracked", True),
                              ("Zebracorp-Holdings-untracked", False)):
            with self.subTest(tracked=tracked):
                path = worktree / name
                path.write_text("clean\n")
                if tracked:
                    self.repo.git("-C", str(worktree), "add", name)
                self.assertHit(self.repo.scan("--path", str(worktree)), f"{name}:name: customer#1")
                path.unlink()

    def test_git_control_files_fail_closed_unless_registered(self):
        worktree = self.linked_worktree()
        control = worktree / ".git"
        original = control.read_text()
        admin = Path(original.removeprefix("gitdir: ").strip())
        backlink = admin / "gitdir"
        cases = ("Zebracorp Holdings\n", original + "Zebracorp Holdings\n",
                 "gitdir: " + str(self.tmp) + "\n", original.rstrip("\n"),
                 "gitdir: ../repo/.git/worktrees/unregistered\n",
                 original.replace("gitdir: ", "gitdir:\t"), original + "\n")
        for content in cases:
            with self.subTest(content=content):
                control.write_text(content)
                proc = self.repo.scan("--path", str(worktree))
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertNotIn("Zebracorp", proc.stdout + proc.stderr)
        control.write_text(original)
        backlink.write_text(str(self.tmp / "other" / ".git") + "\n")
        self.assertEqual(self.repo.scan("--path", str(worktree)).returncode, 2)

    def test_linked_worktree_admin_controls_fail_closed(self):
        worktree = self.linked_worktree()
        admin = Path((worktree / ".git").read_text().removeprefix("gitdir: ").strip())
        common = admin / "commondir"
        original = common.read_bytes()
        common.write_bytes(b"../..\nextra\n")
        self.assertEqual(self.repo.scan("--path", str(worktree)).returncode, 2)
        common.write_bytes(original)
        for name in ("commondir", "gitdir", "HEAD"):
            with self.subTest(name=name):
                control = admin / name
                saved = self.tmp / name
                saved.write_bytes(control.read_bytes())
                control.unlink()
                control.symlink_to(saved)
                self.assertEqual(self.repo.scan("--path", str(worktree)).returncode, 2)
                control.unlink()
                control.write_bytes(saved.read_bytes())

    def test_symlink_git_directory_is_not_exempt(self):
        nested = self.repo.root / "nested"
        nested.mkdir()
        (nested / ".git").symlink_to(self.repo.root / ".git", target_is_directory=True)
        self.assertEqual(self.repo.scan("--path", ".").returncode, 2)

    def test_symlink_git_control_file_is_not_exempt(self):
        worktree = self.linked_worktree()
        control = worktree / ".git"
        saved = self.tmp / "control"
        saved.write_bytes(control.read_bytes())
        control.unlink()
        control.symlink_to(saved)
        self.assertEqual(self.repo.scan("--path", str(worktree)).returncode, 2)

    def test_nested_git_file_is_not_blanket_exempt(self):
        self.repo.write("nested/.git", "Zebracorp Holdings\n")
        self.assertEqual(self.repo.scan("--path", ".").returncode, 2)

    def test_history_finds_content_removed_later(self):
        self.repo.write("old.txt", "Zebracorp Holdings\n")
        self.repo.git("add", "old.txt")
        self.repo.git("commit", "-q", "-m", "add")
        self.repo.git("rm", "-q", "old.txt")
        self.repo.git("commit", "-q", "-m", "remove")
        proc = self.repo.scan("--history")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertRegex(proc.stdout, r"old\.txt@[0-9a-f]{12}:1: customer#1")
        self.assertNotIn("Zebracorp", proc.stdout + proc.stderr)

    def test_history_checks_author_committer_and_message(self):
        self.repo.write("b.txt", "b\n")
        self.repo.git("add", "b.txt")
        self.repo.git("commit", "-q", "-m", "b", env={"GIT_COMMITTER_EMAIL": "marlow.fenwick@quillorchard.example"})
        proc = self.repo.scan("--history")
        self.assertHit(proc, "commit metadata: email#1")
        self.repo.git("commit", "-q", "--allow-empty", "-m", "fix QRX-1234")
        self.assertHit(self.repo.scan("--history"), "commit metadata: task#1")

    def test_history_checks_path_names_and_tags(self):
        self.repo.git("tag", "-a", "v1", "-m", "release for Zebracorp Holdings")
        self.assertHit(self.repo.scan("--history"), "tag v1: customer#1")
        self.repo.git("tag", "-d", "v1")
        self.repo.write("zebracorp-holdings/readme", "x\n")
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", "dir")
        self.repo.git("rm", "-rq", "zebracorp-holdings")
        self.repo.git("commit", "-q", "-m", "rm")
        self.assertHit(self.repo.scan("--history"), "zebracorp-holdings/readme:name: customer#1")

    def test_history_excludes_local_archive_and_orca_refs_but_scans_branches_and_tags(self):
        git = self.repo.git
        self.repo.write("zebracorp-holdings/secret.txt", "Zebracorp Holdings\n")
        git("add", "zebracorp-holdings/secret.txt")
        oid = git("commit-tree", git("write-tree").strip(), "-p", "HEAD", "-m", "fix QRX-1234").strip()
        git("reset", "--hard", "-q", "main")
        for prefix in ("refs/archive", "refs/orca"):
            with self.subTest(prefix=prefix):
                ref = f"{prefix}/Zebracorp-Holdings/QRX-1234"
                git("update-ref", ref, oid)
                git("tag", "-a", "local-only", "-m", "Zebracorp Holdings", oid)
                tag_ref = f"{prefix}/tags/local-only"
                git("update-ref", tag_ref, "refs/tags/local-only")
                git("tag", "-d", "local-only")
                self.assertClean(self.repo.scan("--history"))
                git("branch", "leaky", oid)
                self.assertHit(
                    self.repo.scan("--history"),
                    "zebracorp-holdings/secret.txt@",
                    "zebracorp-holdings/secret.txt:name: customer#1",
                    "commit metadata: task#1",
                )
                git("branch", "-D", "leaky")
                self.assertClean(self.repo.scan("--history"))
                git("tag", "leaky-tag", oid)
                self.assertHit(
                    self.repo.scan("--history"),
                    "zebracorp-holdings/secret.txt@",
                    "commit metadata: task#1",
                )
                git("tag", "-d", "leaky-tag")
                self.assertClean(self.repo.scan("--history"))
                git("update-ref", "-d", ref)
                git("update-ref", "-d", tag_ref)

    def test_pre_push_keeps_local_refs_out_of_push_history(self):
        remote = str(self.tmp / "remote.git")
        git = self.repo.git
        git("init", "--bare", remote)
        hook_dst = self.repo.root / ".git/hooks/pre-push"
        shutil.copy2(BIN.parent / "hooks/pre-push", hook_dst)
        hook_dst.chmod(0o755)
        for prefix in ("refs/archive", "refs/orca"):
            with self.subTest(prefix=prefix):
                ref = f"{prefix}/checkpoints/QRX-1234"
                self.repo.write("local", "Zebracorp Holdings\n")
                git("add", "local")
                oid = git("commit-tree", git("write-tree").strip(), "-m", "QRX-1234").strip()
                git("reset", "--hard", "-q", "main")
                git("update-ref", ref, oid)
                try:
                    git("push", remote, "main")
                except subprocess.CalledProcessError as error:
                    self.fail(error.stdout + error.stderr)
                for source, dest in ((ref, "refs/heads/out"), ("main", ref), (oid, "refs/heads/out")):
                    with self.subTest(source=source, dest=dest), self.assertRaises(
                        subprocess.CalledProcessError
                    ) as error:
                        git("push", remote, f"{source}:{dest}")
                    self.assertIn("leak-scan:", error.exception.stdout + error.exception.stderr)
                git("branch", "publish", oid)
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    git("push", remote, "publish")
                self.assertIn("commit metadata: task#1", error.exception.stdout + error.exception.stderr)
                self.assertIn("customer#1", error.exception.stdout + error.exception.stderr)
                git("branch", "-D", "publish")
                git("update-ref", "-d", ref)
        self.assertEqual(
            git("ls-remote", "--refs", remote).split(),
            [git("rev-parse", "main").strip(), "refs/heads/main"],
        )

    def test_history_checks_indirect_tag_even_when_its_only_ref_is_local(self):
        git = self.repo.git
        for prefix in ("refs/archive", "refs/orca"):
            with self.subTest(prefix=prefix):
                git("tag", "-a", "inner", "-m", "Zebracorp Holdings")
                local_ref = f"{prefix}/checkpoints/annotation"
                git("update-ref", local_ref, "refs/tags/inner")
                git("tag", "-d", "inner")
                self.assertClean(self.repo.scan("--history"))
                git("tag", "-a", "outer", "-m", "release", local_ref)
                self.assertHit(self.repo.scan("--history"), "customer#1")
                git("tag", "-d", "outer")
                git("update-ref", "-d", local_ref)

    def test_history_clean_reports_counts(self):
        proc = self.repo.scan("--history")
        self.assertClean(proc)
        self.assertRegex(proc.stdout, r"clean \(1 commits, \d+ blobs\)")

    def test_staged_scans_the_index_not_the_worktree(self):
        self.repo.write("c.txt", "Zebracorp Holdings\n")
        self.repo.git("add", "c.txt")
        self.repo.write("c.txt", "clean now but not staged\n")
        self.assertHit(self.repo.scan("--staged"), "c.txt:1: customer#1")

    def test_staged_with_nothing_staged_is_clean(self):
        proc = self.repo.scan("--staged")
        self.assertClean(proc)
        self.assertIn("nothing staged", proc.stdout)

    def test_message_mode(self):
        msg = self.tmp / "MSG"
        msg.write_text("subject\n\nfor Zebracorp Holdings\n")
        self.assertHit(self.repo.scan("--message", str(msg)), "commit message:3: customer#1")
        msg.write_text("subject only\n")
        self.assertClean(self.repo.scan("--message", str(msg)))


class SharedTerms(LeakScanTestCase):
    """The optional machine-wide shared.txt next to the per-repository list."""

    SHARED = "shared#1\tlit:Wombat Cooperative\n"

    def write_shared(self, text: str | bytes) -> Path:
        path = self.repo.config / "leak-scan/shared.txt"
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text)
        return path

    def test_shared_terms_are_added_to_the_repository_list(self):
        self.write_shared(self.SHARED)
        self.repo.write("a.txt", "Wombat Cooperative\nZebracorp Holdings\n")
        proc = self.repo.scan("--path", ".")
        self.assertHit(proc, "a.txt:1: shared#1", "a.txt:2: customer#1")
        self.assertNotIn("Wombat", proc.stdout + proc.stderr)

    def test_shared_terms_apply_beside_every_repository_source(self):
        self.write_shared(self.SHARED)
        self.repo.write("a.txt", "Wombat Cooperative\nonly-in-env-term\n")
        terms = self.tmp / "t.txt"
        terms.write_text("filterm\tlit:only-in-env-term\n")
        for env, label in (
            ({"LEAK_TERMS": "envterm\tlit:only-in-env-term\n"}, "a.txt:2: envterm"),
            ({"LEAK_TERMS_FILE": str(terms)}, "a.txt:2: filterm"),
        ):
            with self.subTest(env=sorted(env)):
                self.assertHit(self.repo.scan("--path", ".", env=env), "a.txt:1: shared#1", label)

    def test_a_missing_shared_file_is_fine(self):
        self.assertFalse((self.repo.config / "leak-scan/shared.txt").exists())
        self.repo.write("a.txt", "Wombat Cooperative\n")
        self.assertClean(self.repo.scan("--path", "."))

    def test_shared_terms_never_replace_the_repository_list(self):
        self.write_shared(self.SHARED)
        (self.repo.config / "leak-scan/demo.txt").unlink()
        self.repo.write("a.txt", "hello\n")
        proc = self.repo.scan("--path", ".")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("no private term source", proc.stderr)

    def test_an_empty_shared_file_exits_2(self):
        self.repo.write("a.txt", "hello\n")
        for text in ("", "# only a comment\n\n"):
            with self.subTest(text=text):
                self.write_shared(text)
                proc = self.repo.scan("--path", ".")
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("shared term list is empty", proc.stderr)

    def test_an_unreadable_shared_file_exits_2(self):
        self.repo.write("a.txt", "hello\n")
        path = self.write_shared(b"\xff\xfe not utf-8\n")
        proc = self.repo.scan("--path", ".")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("shared term list cannot be read", proc.stderr)
        path.unlink()
        path.mkdir()
        self.assertEqual(self.repo.scan("--path", ".").returncode, 2)

    def test_a_malformed_shared_line_exits_2_without_echoing_it(self):
        self.write_shared("Wombat Cooperative without a tab\n")
        self.repo.write("a.txt", "hello\n")
        proc = self.repo.scan("--path", ".")
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("Wombat", proc.stdout + proc.stderr)

    def test_public_only_skips_the_shared_file_too(self):
        self.write_shared("")
        self.repo.write("a.txt", "Wombat Cooperative\n")
        proc = self.repo.scan("--path", ".", "--public-only")
        self.assertClean(proc)
        self.assertIn("PUBLIC PATTERNS ONLY", proc.stderr)

    def test_shared_terms_apply_to_staged_and_history_scans(self):
        self.write_shared(self.SHARED)
        self.repo.init()
        self.repo.write("a.txt", "Wombat Cooperative\n")
        self.repo.git("add", "a.txt")
        self.assertHit(self.repo.scan("--staged"), "a.txt:1: shared#1")
        self.repo.git("commit", "-q", "-m", "init")
        self.assertHit(self.repo.scan("--history"), "a.txt@", ":1: shared#1")


class HistoryAllow(LeakScanTestCase):
    """leak-scan.history-allow accepts findings in published history, in --history only."""

    def setUp(self) -> None:
        super().setUp()
        self.repo.init()
        self.repo.write("a.txt", "clean\n")
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", "init")
        # A term that was committed and later removed, as in published history.
        self.repo.write("old.txt", "intro\nZebracorp Holdings\n")
        self.repo.git("add", "old.txt")
        self.repo.git("commit", "-q", "-m", "add")
        self.blob = self.repo.git("rev-parse", "HEAD:old.txt").strip()[:12]
        self.repo.git("rm", "-q", "old.txt")
        self.repo.git("commit", "-q", "-m", "remove")

    def allow(self, *lines: str) -> None:
        self.repo.write("leak-scan.history-allow", "\n".join(lines) + "\n")

    def entry(self, label: str = "customer#1", where: str = "old.txt:2") -> str:
        return f"{self.blob} {where} {label}"

    def test_the_finding_fails_until_it_is_listed(self):
        self.assertHit(self.repo.scan("--history"), f"old.txt@{self.blob}:2: customer#1")

    def test_a_listed_finding_is_accepted_and_counted(self):
        self.allow(self.entry())
        proc = self.repo.scan("--history")
        self.assertClean(proc)
        self.assertRegex(proc.stdout, r"clean \(\d+ commits, \d+ blobs, 1 accepted by")
        self.assertNotIn("matched nothing", proc.stderr)
        self.assertNotIn("Zebracorp", proc.stdout + proc.stderr)

    def test_an_unlisted_finding_still_fails(self):
        self.allow(self.entry())
        self.repo.write("later.txt", "Zebracorp Holdings\n")
        self.repo.git("add", "later.txt")
        self.repo.git("commit", "-q", "-m", "again")
        proc = self.repo.scan("--history")
        self.assertHit(proc, "later.txt@")
        self.assertNotIn("old.txt", proc.stdout)

    def test_an_entry_accepts_only_its_exact_sha_path_line_and_label(self):
        other = "0" * 12
        for wrong in (
            f"{other} old.txt:2 customer#1",
            f"{self.blob} elsewhere.txt:2 customer#1",
            f"{self.blob} old.txt:3 customer#1",
            f"{self.blob} old.txt:2 customer#2",
        ):
            with self.subTest(entry=wrong):
                self.allow(wrong)
                proc = self.repo.scan("--history")
                self.assertHit(proc, f"old.txt@{self.blob}:2: customer#1")
                self.assertIn("1 of 1", proc.stderr)

    def test_comments_and_blank_lines_are_ignored_and_a_trailing_comment_is_part_of_the_label(self):
        self.allow("# accepted after review", "", "   ", self.entry())
        self.assertClean(self.repo.scan("--history"))
        self.allow(self.entry() + "  # same finding")
        self.assertHit(self.repo.scan("--history"), f"old.txt@{self.blob}:2: customer#1")

    def test_labels_with_spaces_and_base64_findings_are_accepted(self):
        encoded = base64.b64encode(b"note: Zebracorp Holdings owns this").decode()
        self.repo.write("enc.txt", f"data = {encoded}\n")
        self.repo.git("add", "enc.txt")
        self.repo.git("commit", "-q", "-m", "enc")
        blob = self.repo.git("rev-parse", "HEAD:enc.txt").strip()[:12]
        self.allow(self.entry(), f"{blob} enc.txt:1 customer#1 (base64)")
        self.assertClean(self.repo.scan("--history"))

    def test_commit_metadata_and_binary_findings_can_be_accepted(self):
        self.repo.git("commit", "-q", "--allow-empty", "-m", "fix QRX-1234")
        commit = self.repo.git("rev-parse", "HEAD").strip()[:12]
        self.repo.write("dist/blob.bin", b"\x00\x01\x02")
        self.repo.git("add", "dist/blob.bin")
        self.repo.git("commit", "-q", "-m", "binary")
        binary = self.repo.git("rev-parse", "HEAD:dist/blob.bin").strip()[:12]
        self.assertHit(self.repo.scan("--history"), "commit metadata: task#1", "dist/blob.bin@")
        self.allow(
            self.entry(),
            f"{commit} commit-metadata:0 task#1",
            f"{binary} dist/blob.bin:0 binary-not-allowed",
        )
        self.assertClean(self.repo.scan("--history"))

    def test_a_stale_entry_is_counted_on_stderr_and_never_fails(self):
        self.allow(self.entry(), f"{'0' * 12} gone.txt:1 customer#1")
        proc = self.repo.scan("--history")
        self.assertClean(proc)
        self.assertIn("1 of 2 leak-scan.history-allow entries matched nothing", proc.stderr)

    def test_a_malformed_entry_exits_2_without_echoing_it(self):
        for bad in (
            "Zebracorp Holdings",
            f"{self.blob} old.txt customer#1",
            f"{self.blob[:8]} old.txt:2 customer#1",
            f"{self.blob} old.txt:2",
            "zzzzzzzzzzzz old.txt:2 customer#1",
        ):
            with self.subTest(entry=bad):
                self.allow(bad)
                proc = self.repo.scan("--history")
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("history-allow:1: malformed entry", proc.stderr)
                self.assertNotIn("Zebracorp", proc.stdout + proc.stderr)

    def test_only_history_consults_the_allow_file(self):
        self.repo.write("a.txt", "Zebracorp Holdings\n")
        self.allow(f"{self.blob} a.txt:1 customer#1")
        self.assertHit(self.repo.scan("--path", "."), "a.txt:1: customer#1")
        self.repo.git("add", "a.txt")
        self.assertHit(self.repo.scan("--staged"), "a.txt:1: customer#1")
        msg = self.tmp / "MSG"
        msg.write_text("for Zebracorp Holdings\n")
        self.assertHit(self.repo.scan("--message", str(msg)), "commit message:1: customer#1")
        # A malformed file is not read outside --history.
        self.allow("not an entry")
        self.assertHit(self.repo.scan("--path", "."), "a.txt:1: customer#1")

    def test_public_only_history_still_honours_the_allow_file(self):
        self.repo.write("net.txt", f"gateway {private_ip()}\n")
        self.repo.git("add", "net.txt")
        self.repo.git("commit", "-q", "-m", "net")
        blob = self.repo.git("rev-parse", "HEAD:net.txt").strip()[:12]
        self.assertHit(self.repo.scan("--history", "--public-only"), f"net.txt@{blob}:1: rfc1918")
        self.allow(f"{blob} net.txt:1 rfc1918")
        proc = self.repo.scan("--history", "--public-only")
        self.assertClean(proc)
        self.assertIn("1 accepted by", proc.stdout)


class CleanCache(LeakScanTestCase):
    """--history remembers clean blobs; anything that could change a verdict must mean a full scan."""

    def setUp(self) -> None:
        super().setUp()
        self.repo.init()
        self.repo.write("a.txt", "Wombat Cooperative\n")
        self.commit("init")
        self.folder = self.repo.root / ".git/leak-scan"

    def commit(self, message: str) -> None:
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", message)

    def remembered(self, proc: subprocess.CompletedProcess) -> int:
        """How many blobs the scan skipped, from its own account of the run."""
        for line in proc.stderr.splitlines():
            if line.endswith("blobs were already scanned clean"):
                return int(line.split()[1])
        return 0

    def warm(self) -> Path:
        """Fill the cache, prove the next scan uses it, and return its file."""
        self.assertClean(self.repo.scan("--history"))
        proc = self.repo.scan("--history")
        self.assertClean(proc)
        self.assertGreater(self.remembered(proc), 0)
        (path,) = self.folder.iterdir()
        return path

    def assertFullScan(self, proc: subprocess.CompletedProcess) -> None:
        self.assertEqual(self.remembered(proc), 0, proc.stderr)

    def test_a_new_blob_is_scanned_on_a_warm_cache(self):
        self.warm()
        self.repo.write("b.txt", "Zebracorp Holdings\n")
        self.commit("more")
        proc = self.repo.scan("--history")
        self.assertHit(proc, "b.txt@", ":1: customer#1")
        self.assertGreater(self.remembered(proc), 0)

    def test_names_metadata_and_tags_are_scanned_on_a_warm_cache(self):
        self.warm()
        self.repo.git("mv", "a.txt", "zebracorp-holdings")
        self.commit("fix QRX-1234")
        self.repo.git("tag", "-a", "v1", "-m", "id 4471902")
        self.assertHit(self.repo.scan("--history"), "zebracorp-holdings:name: customer#1",
                       "commit metadata: task#1", "tag v1: id#1")

    def test_findings_accepted_findings_and_binaries_are_never_remembered(self):
        self.repo.write("bad.txt", "Zebracorp Holdings\n")
        self.repo.write("bad.bin", b"\x00\x01")
        self.commit("bad")
        ids = {name: self.repo.git("rev-parse", f"HEAD:{name}").strip() for name in ("a.txt", "bad.txt", "bad.bin")}
        first = self.repo.scan("--history")
        self.assertHit(first, "bad.txt@", "bad.bin@")
        second = self.repo.scan("--history")
        self.assertEqual(second.stdout, first.stdout)
        self.repo.write("leak-scan.history-allow", f"{ids['bad.txt'][:12]} bad.txt:1 customer#1\n"
                                                   f"{ids['bad.bin'][:12]} bad.bin:0 binary-not-allowed\n")
        self.assertClean(self.repo.scan("--history"))
        (path,) = self.folder.iterdir()
        text = path.read_text()
        self.assertIn(ids["a.txt"], text)
        self.assertNotIn(ids["bad.txt"], text)
        self.assertNotIn(ids["bad.bin"], text)
        self.assertRegex(text, r"\A([0-9a-f]{40,64}\n)+[0-9a-f]{64}\Z")
        (self.repo.root / "leak-scan.history-allow").unlink()
        self.assertEqual(self.repo.scan("--history").stdout, first.stdout)

    def test_a_changed_term_list_scans_everything_again(self):
        term = "late#1\tlit:Wombat Cooperative\n"
        lists = {
            "private": self.repo.config / "leak-scan/demo.txt",
            "shared": self.repo.config / "leak-scan/shared.txt",
            "public": self.repo.root / "leak-patterns.public.txt",
        }
        for name, path in lists.items():
            with self.subTest(list=name):
                before = path.read_text() if path.exists() else None
                self.assertClean(self.repo.scan("--history"))
                self.assertGreater(self.remembered(self.repo.scan("--history")), 0)
                path.write_text((before or "") + term)
                proc = self.repo.scan("--history")
                self.assertHit(proc, "a.txt@", ":1: late#1")
                self.assertFullScan(proc)
                if before is None:
                    path.unlink()
                else:
                    path.write_text(before)
        proc = self.repo.scan("--history", env={"LEAK_TERMS": term})
        self.assertHit(proc, "a.txt@", ":1: late#1")
        self.assertFullScan(proc)

    def test_a_changed_scanner_scans_everything_again(self):
        self.warm()
        with (self.repo.root / "bin/leak-scan").open("a") as handle:
            handle.write("# changed\n")
        proc = self.repo.scan("--history")
        self.assertClean(proc)
        self.assertFullScan(proc)

    def test_a_damaged_cache_means_a_full_scan(self):
        self.repo.write("bad.txt", "Zebracorp Holdings\n")
        self.commit("bad")
        bad = self.repo.git("rev-parse", "HEAD:bad.txt").strip().encode()
        expected = self.repo.scan("--history").stdout
        (path,) = self.folder.iterdir()
        good = path.read_bytes()
        first = good.split(b"\n")[0]
        for name, data in {
            "an id swapped for a dirty blob": good.replace(first, bad),
            "a dirty blob added": bad + b"\n" + good,
            "truncated": good[:-1],
            "checksum lost": good.rpartition(b"\n")[0],
            "empty": b"",
            "not text": b"\xff\x00\xfe",
        }.items():
            with self.subTest(damage=name):
                path.write_bytes(data)
                proc = self.repo.scan("--history")
                self.assertEqual(proc.stdout, expected)
                self.assertFullScan(proc)
                self.assertEqual(path.read_bytes(), good)

    def test_an_unwritable_cache_only_costs_time(self):
        self.folder.write_text("in the way\n")
        proc = self.repo.scan("--history")
        self.assertClean(proc)
        self.assertIn("could not remember", proc.stderr)
        self.repo.write("bad.txt", "Zebracorp Holdings\n")
        self.commit("bad")
        self.assertHit(self.repo.scan("--history"), "bad.txt@")

    def test_ci_and_no_cache_neither_read_nor_write_it(self):
        self.assertClean(self.repo.scan("--history", env={"CI": "true"}))
        self.assertClean(self.repo.scan("--history", "--no-cache"))
        self.assertFalse(self.folder.exists())
        self.warm()
        self.assertFullScan(self.repo.scan("--history", env={"CI": "true"}))
        self.assertFullScan(self.repo.scan("--history", "--no-cache"))

    def test_content_seen_through_a_replace_ref_is_not_remembered(self):
        self.repo.write("bad.txt", "Zebracorp Holdings\n")
        self.commit("bad")
        bad, good = (self.repo.git("rev-parse", f"HEAD:{name}").strip() for name in ("bad.txt", "a.txt"))
        self.repo.git("replace", bad, good)
        self.assertClean(self.repo.scan("--history"))
        self.repo.git("replace", "-d", bad)
        self.assertHit(self.repo.scan("--history"), "bad.txt@")

    def test_linked_worktrees_share_it_and_scans_can_overlap(self):
        worktree = self.tmp / "linked"
        self.repo.git("worktree", "add", "-q", "--detach", str(worktree))
        command = [sys.executable, str(self.repo.root / "bin/leak-scan"), "--history"]
        running = [subprocess.Popen(command, cwd=cwd, env=self.repo.env, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
                   for cwd in (self.repo.root, worktree) * 3]
        for proc in running:
            stdout, stderr = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, stdout + stderr)
        self.assertEqual(len(list(self.folder.iterdir())), 1)
        self.assertGreater(self.remembered(self.repo.scan("--history")), 0)


if __name__ == "__main__":
    unittest.main()
