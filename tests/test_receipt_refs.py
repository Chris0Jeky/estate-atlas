"""Receipt source references remain tied to the run's historical Git revision."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from estate_atlas import check, explain, model, overlay, render
from tests.test_check import CheckFixture, HOST, git, minimal
from tests.test_proof import head, receipt, SHOP, ROOT


def source(path="tool.py", **extra):
    return {"repo": "alpha", "path": path, **extra}


class ReceiptRefModelTests(unittest.TestCase):
    def doc(self, refs, revisions=None):
        doc = minimal()
        entry = receipt("source", "a" * 40)
        if revisions is not None:
            entry["revisions"] = revisions
        entry["refs"] = refs
        doc["components"][0]["proof"] = {"claim": "source", "receipts": [entry]}
        return doc

    def test_optional_refs_use_shared_grammar_and_unambiguous_pin(self):
        doc = self.doc([source(anchor="def run", note="Recorded check")])
        model.validate(doc)
        self.assertEqual(render.parse_atlas(doc)["components"][0]["proof"],
                         doc["components"][0]["proof"])

    def test_invalid_ref_lists_and_pins(self):
        for refs in (None, {}, [], [source()] * 17, [source("../tool.py")],
                     [source("https://example.invalid/run")], [source("missing\x00.txt")],
                     [source("bad\ud800")], [source(anchor="")], [source(note={})],
                     [source(note="bad\ud800")],
                     [{"repo": "unknown", "path": "tool.py"}],
                     [{"repo": "extra", "path": "docs/SINK.md"}],
                     [source(url="https://github.com/Owner/alpha/blob/main/tool.py")]):
            with self.subTest(refs=refs):
                doc = self.doc(refs)
                with self.assertRaises(model.AtlasError):
                    model.validate(doc)
        doc = self.doc([source()], revisions=[
            {"repo": "alpha", "commit": "a" * 40}, {"repo": "alpha", "commit": "b" * 40}])
        with self.assertRaisesRegex(model.AtlasError, "exactly one pinned revision"):
            model.validate(doc)
        with self.assertRaises(render.AtlasError):
            render.parse_atlas(doc)
        # The previous schema allowed multiple revisions of the same repo. Keep this valid for no-ref receipts.
        del doc["components"][0]["proof"]["receipts"][0]["refs"]
        model.validate(doc)

    def test_public_projection_drops_refs_even_in_report(self):
        atlas = model.load(SHOP / "atlas.json")
        entry = next(r for _, block in model.proof_entries(atlas) for r in block["receipts"]
                     if len(r["revisions"]) == 1)
        repo = entry["revisions"][0]["repo"]
        labels = {"path": "private-fixture-artifact.txt", "anchor": "fictional-run-anchor",
                  "note": "fictional-run-note"}
        entry["refs"] = [{"repo": repo, **labels}]
        parsed = render.parse_atlas(atlas)
        parsed["check"] = {"proof": [{"refs": [{"path": labels["path"]}]}]}
        spec = overlay.load_overlay(ROOT / "tests" / "fixtures" / "shop-overlay.json")
        overlay.validate_overlay(spec, parsed)
        public = overlay.apply_overlay(parsed, spec)
        public_md = explain.render_tour_md(public)
        for label in labels.values():
            self.assertNotIn(label, json.dumps(public))
            self.assertNotIn(label, public_md)


class ReceiptRefCheckTests(CheckFixture):
    def setUp(self):
        super().setUp()
        self.path = self.alpha / "result #%.txt"
        self.first = self.commit("first check")
        self.second = self.commit("second check")
        self.path.write_text("only in worktree", encoding="utf-8")

    def commit(self, content):
        self.path.write_text(content, encoding="utf-8")
        git(self.alpha, "add", "--", self.path.name)
        git(self.alpha, "commit", "-qm", content)
        git(self.alpha, "update-ref", "refs/remotes/origin/main", "HEAD")
        return head(self.alpha)

    def entry(self, level, sha, anchor=None, **extra):
        ref = source(self.path.name, **extra)
        if anchor is not None:
            ref["anchor"] = anchor
        return dict(receipt(level, sha), refs=[ref])

    def proof_doc(self, entries, claim="unit"):
        doc = copy.deepcopy(self.doc)
        doc["components"][0]["proof"] = {"claim": claim, "receipts": entries}
        return doc

    def report(self, doc, *, worktree=False):
        model.validate(doc)
        return check.check(doc, check.repositories(doc, {}, HOST, worktree=worktree), HOST)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "estate_atlas", *map(str, args)],
                              cwd=ROOT, capture_output=True)

    def test_each_ref_is_resolved_at_its_own_commit_even_in_worktree(self):
        for worktree in (False, True):
            doc = self.proof_doc([self.entry("source", self.first, "first check"),
                                  self.entry("unit", self.second, "second check")])
            no_refs = copy.deepcopy(doc)
            for r in no_refs["components"][0]["proof"]["receipts"]:
                del r["refs"]
            old = self.report(no_refs, worktree=worktree)
            report = self.report(doc, worktree=worktree)
            result = report["proof"][0]
            self.assertEqual((result["proven"], result["status"]), ("unit", "ok"))
            self.assertNotIn("refs", old["proof"][0])
            self.assertEqual([r["status"] for r in result["refs"]], ["ok", "ok"])
            self.assertEqual((report["checked"], report["ok"]), (old["checked"], old["ok"]))
            doc["components"][0]["proof"]["receipts"][0]["refs"][0]["anchor"] = "second check"
            result = self.report(doc, worktree=worktree)["proof"][0]
            self.assertEqual((result["proven"], result["status"]), (None, "unverified"))
            self.assertEqual([r["status"] for r in result["refs"]], ["missing", "ok"])
            self.assertIn("anchor", result["refs"][0]["why"])
            doc["components"][0]["proof"]["receipts"][0]["refs"][0]["anchor"] = "only in worktree"
            self.assertEqual(self.report(doc, worktree=worktree)["proof"][0]["status"], "unverified")

    def test_missing_blob_and_missing_checkout_are_distinct(self):
        entry = dict(self.entry("source", self.first), refs=[source("absent.txt")])
        doc = self.proof_doc([entry], claim="source")
        first = self.report(doc)
        self.assertEqual(first["status"], "drift")
        self.assertEqual(first["missing"], [])
        self.assertEqual(first["proof"][0]["refs"][0]["status"], "missing")
        doc["repos"]["alpha"]["paths"] = {}
        second = self.report(doc)
        self.assertEqual(second["status"], "partial")
        self.assertEqual(second["proof"][0]["refs"][0]["status"], "unresolved")
        self.assertIn("no checkout", second["proof"][0]["refs"][0]["why"])

    def test_unavailable_revision_does_not_read_receipt_blob(self):
        doc = self.proof_doc([self.entry("source", self.first)], claim="source")
        real = check._blobs
        def safe_read(path, commit, rels):
            self.assertNotIn(self.path.name, rels)
            return real(path, commit, rels)
        git(self.alpha, "config", "remote.origin.promisor", "true")
        with patch.object(check, "_blobs", side_effect=safe_read):
            result = self.report(doc, worktree=True)["proof"][0]
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("partial clone", result["refs"][0]["why"])
        self.assertEqual(result["refs"][0]["status"], "unresolved")

    def test_failed_outcomes_cannot_be_promoted_by_valid_ref(self):
        for outcome in ("partial", "failed"):
            entry = self.entry("source", self.first, "first check")
            entry["outcome"] = outcome
            r = self.report(self.proof_doc([entry], claim="source"))["proof"][0]
            self.assertEqual((r["status"], r["proven"]), ("over-claim", None))
            self.assertEqual(r["refs"][0]["status"], "ok")

    def test_nonregular_git_entry_and_large_blob_refuse(self):
        oid = subprocess.run(["git", "-C", str(self.alpha), "hash-object", "-w", "--stdin"],
                             input=b"tool.py", capture_output=True, check=True).stdout.decode().strip()
        git(self.alpha, "update-index", "--add", "--cacheinfo", f"120000,{oid},link")
        (self.alpha / "large.txt").write_text("x" * 65, encoding="utf-8")
        git(self.alpha, "add", "--", "large.txt")
        git(self.alpha, "commit", "-qm", "synthetic fixtures")
        git(self.alpha, "update-ref", "refs/remotes/origin/main", "HEAD")
        doc = self.proof_doc([dict(receipt("source", head(self.alpha)),
                                   refs=[source("link"), source("large.txt")])], claim="source")
        for worktree in (False, True):
            with patch.object(check, "MAX_EVIDENCE_BYTES", 64):
                result = self.report(doc, worktree=worktree)["proof"][0]
            self.assertEqual(result["status"], "unverified")
            reasons = {x["path"]: x["why"] for x in result["refs"]}
            self.assertIn("larger than", reasons["large.txt"])
            self.assertIn("not a file", reasons["link"])

    def test_pinned_blob_read_failure_stays_unverified(self):
        doc = self.proof_doc([self.entry("source", self.first)], claim="source")
        real = check._blobs
        def failed(path, commit, rels):
            if commit == self.first and self.path.name in rels:
                return {rel: (None, "git cat-file failed") for rel in rels}
            return real(path, commit, rels)
        with patch.object(check, "_blobs", side_effect=failed):
            r = self.report(doc)["proof"][0]
        self.assertEqual(r["status"], "unverified")
        self.assertIn("git cat-file failed", r["refs"][0]["why"])

    def test_one_unresolved_ref_holds_back_its_receipt_and_the_levels_above(self):
        # The bad reference comes first, so a later good one must not repair the receipt.
        first = dict(self.entry("source", self.first), refs=[source("absent.txt"), source(self.path.name)])
        result = self.report(self.proof_doc([first, self.entry("unit", self.second, "second check")]))["proof"][0]
        self.assertEqual((result["status"], result["proven"]), ("unverified", None))
        self.assertEqual([level["state"] for level in result["levels"]], ["unverified", "proven"])
        self.assertEqual([(r["path"], r["status"]) for r in result["refs"]],
                         [("absent.txt", "missing"), (self.path.name, "ok"), (self.path.name, "ok")])

    def test_refs_are_reported_in_a_fixed_order(self):
        refs = [source(self.path.name, anchor="first"), source("tool.py"), source(self.path.name)]
        reports = [self.report(self.proof_doc([dict(self.entry("source", self.first), refs=order)], claim="source"))
                   for order in (refs, refs[::-1])]
        self.assertEqual(reports[0]["proof"], reports[1]["proof"])

    def test_paths_pinned_to_one_commit_are_read_in_one_batch(self):
        names = [f"log-{i}.txt" for i in range(12)]
        for name in names:
            (self.alpha / name).write_text("run " + name, encoding="utf-8")
        git(self.alpha, "add", "--", *names)
        git(self.alpha, "commit", "-qm", "logs")
        git(self.alpha, "update-ref", "refs/remotes/origin/main", "HEAD")
        sha = head(self.alpha)
        entries = [dict(receipt("source", sha), id=f"run-{i}",
                        refs=[source(name, anchor="run " + name) for name in names]) for i in range(5)]
        doc = self.proof_doc(entries, claim="source")
        with patch.object(check, "_blobs", side_effect=check._blobs) as blobs:
            result = self.report(doc)["proof"][0]
        self.assertEqual((result["status"], len(result["refs"])), ("ok", 60))
        self.assertEqual(sum(1 for call in blobs.call_args_list if names[0] in call.args[2]), 1)
        # An unreadable object fails its batch, and must not take the readable files with it.
        real = check._blobs
        def one_corrupt(path, commit, rels):
            return {rel: (None, "git cat-file failed") for rel in rels} if names[3] in rels else real(path, commit, rels)
        with patch.object(check, "_blobs", side_effect=one_corrupt):
            result = self.report(doc)["proof"][0]
        self.assertEqual({r["path"] for r in result["refs"] if r["status"] != "ok"}, {names[3]})
        self.assertEqual(result["status"], "unverified")

    def test_a_worktree_inside_a_larger_repository_leaves_refs_unresolved(self):
        inner = self.alpha / "inner"
        inner.mkdir()
        (inner / "tool.py").write_text("def run(): pass\n", encoding="utf-8")
        git(self.alpha, "add", "--", "inner")
        git(self.alpha, "commit", "-qm", "inner project")
        # tool.py at the top of the repository is another file with the same name; it must not stand in.
        doc = self.proof_doc([dict(receipt("source", head(self.alpha)), refs=[source()])], claim="source")
        model.validate(doc)
        repos = check.repositories(doc, {"alpha": str(inner)}, HOST, worktree=True)
        report = check.check(doc, repos, HOST)
        self.assertEqual((report["proof"][0]["status"], report["proof"][0]["proven"]), ("unresolved", None))
        self.assertEqual(report["proof"][0]["refs"][0]["status"], "unresolved")
        self.assertIn("subdirectory", report["proof"][0]["refs"][0]["why"])

    def test_an_old_report_keeps_the_failure_it_found_and_hostile_reasons_are_text(self):
        doc = self.proof_doc([self.entry("source", self.first, "absent anchor")], claim="source")
        report = self.report(doc)
        report["proof"][0]["refs"][0]["why"] = "<img src=x>"
        page = render.render_html(render.parse_atlas(doc), render.parse_check(report))
        self.assertIn("&lt;img src=x&gt;", page)
        self.assertNotIn("<img src=x>", page)
        del report["proof"][0]["refs"]
        page = render.render_html(render.parse_atlas(doc), render.parse_check(report))
        self.assertIn("unverified</span> (source refs not checked)", page)
        report["proof"][0]["refs"] = [{"status": "ok"}]
        with self.assertRaises(render.AtlasError):
            render.parse_check(report)

    def test_actual_cli_validation_export_and_html_keep_historical_links(self):
        doc = self.proof_doc([self.entry("source", self.first, "first check", note="<fictional & review>")],
                             claim="source")
        p = self.root / "atlas.json"
        p.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(self.cli("validate", p).returncode, 0)
        output = self.cli("export", p, "--host", HOST, "--check")
        self.assertEqual(output.returncode, 0, output.stderr)
        exported = json.loads(output.stdout)
        ref = exported["components"][0]["proof"]["receipts"][0]["refs"][0]
        expected_url = f"https://github.com/Owner/alpha/blob/{self.first}/result%20%23%25.txt"
        self.assertEqual(ref["url"], expected_url)
        parsed = render.parse_atlas(dict(exported, schema=model.SCHEMA))
        page = render.render_html(parsed)
        self.assertIn(f'href="{expected_url}"', page)
        self.assertIn("&lt;fictional &amp; review&gt;", page)
        self.assertNotIn("<fictional & review>", page)
        self.assertIn("source ref resolved at pinned revision", page)
        self.assertEqual(page, render.render_html(parsed))
        stale = copy.deepcopy(parsed)
        stale["check"]["proof"][0].pop("refs")
        stale_page = render.render_html(stale)
        self.assertIn("source refs not checked", stale_page)
        self.assertIn("evidence levels proven: 0/1", stale_page)
        self.assertNotIn("source ref resolved at pinned revision", stale_page)
        # Export URLs cannot silently drift away from the immutable pin.
        wrong = copy.deepcopy(exported)
        wrong["components"][0]["proof"]["receipts"][0]["refs"][0]["url"] = expected_url.replace(self.first, self.second)
        with self.assertRaises(render.AtlasError):
            render.parse_atlas(dict(wrong, schema=model.SCHEMA))
        raw = self.cli("render", "html", p)
        self.assertEqual(raw.returncode, 0, raw.stderr)
        self.assertIn(expected_url.encode(), raw.stdout)
        self.assertIn(b"source ref not checked", raw.stdout)
        # Missing source refs must be conspicuous in CLI JSON, text and checked HTML.
        doc["components"][0]["proof"]["receipts"][0]["refs"][0]["anchor"] = "missing marker"
        p.write_text(json.dumps(doc), encoding="utf-8")
        output = self.cli("check", p, "--host", HOST, "--json")
        self.assertEqual(output.returncode, 1)
        report = json.loads(output.stdout)
        self.assertEqual(report["proof"][0]["refs"][0]["status"], "missing")
        text = self.cli("check", p, "--host", HOST)
        self.assertEqual(text.returncode, 1)
        self.assertIn(b"missing marker", text.stdout)
        page = render.render_html(render.parse_atlas(doc), render.parse_check(report))
        self.assertIn("source ref missing", page)
