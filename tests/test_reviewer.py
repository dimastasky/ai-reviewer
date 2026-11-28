"""Regression checks for publication and evidence on fork PRs. No network or secrets."""

import base64
import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "ai_reviewer"))
import agent
import github
import main
import report
import tickets
from source import Snapshot
from transport import ApiError, Incomplete


BASE, HEAD, BEFORE = "b" * 40, "a" * 40, "c" * 40
REPO, FORK = "shop/orders", "guest/orders"
PR = f"https://github.com/{REPO}/pull/7"
STAGE = "Стенд qa-2, заказ 101, отмена проверена, получен cancelled."
BOT = {"login": "github-actions[bot]", "type": "Bot"}
USER = {"login": "guest", "type": "User"}
PATH = "src/status.py"


def finding(**changes):
    sample = dict(key="unknown-status-pending", category="status_mapping", severity="Blocker",
                  title="Терминальный статус превращается в ожидание", path=PATH, side="head", line=2,
                  proof_kind="input", proof="status='expired' для заказа 101",
                  expected="Заказ завершён", actual="Заказ остаётся в ожидании",
                  field="", destination="", corroboration="", duplicate_of="", quote="")
    return dict(sample, **changes)


def result(findings=(), history=(), staging="present"):
    return {"findings": list(findings), "history": list(history), "dependency_only": False,
            "checks": {k: {"status": "not_applicable", "detail": "Область не затронута.", "reference": ""}
                       for k in (*agent.CHECKS, *agent.DEPENDENCIES)},
            "staging": {"status": staging, "detail": STAGE if staging == "present" else "Результат не приложен.",
                        "reference": "ticket-comment-22" if staging == "present" else "pr",
                        "quote": STAGE if staging == "present" else ""}}


class GitHubFixture:
    def __init__(self):
        self.repo = REPO
        self.pr = {"number": 7, "state": "open", "title": "Обработка статусов", "body": "Closes #42",
                   "html_url": PR, "changed_files": 1, "base": {"ref": "main", "sha": BASE,
                   "repo": {"full_name": REPO}}, "head": {"sha": HEAD, "repo": {"full_name": FORK}}}
        self.files = [{"filename": PATH, "status": "modified", "changes": 2, "additions": 1,
                       "deletions": 1, "patch": "@@ -1,2 +1,2 @@\n def parse(s):\n-    return mapping[s]\n+    return mapping.get(s, 'pending')"}]
        self.comments, self.reviews, self.inline, self.threads, self.linked, self.checks = [], [], [], [], [], []
        self.reads, self.writes = [], []
        self.issue_body = "Просроченный заказ завершён."
        self.ticket_comments = [{"id": 22, "body": STAGE, "html_url": f"https://github.com/{REPO}/issues/42#issuecomment-22"}]

    def comment(self, body):
        item = {"id": 20 + len(self.comments), "user": USER, "body": body, "html_url": PR + "#issuecomment-20"}
        self.comments.append(item)
        return item

    def api(self, service, url, headers, method="GET", data=None, retry=False):
        parts = urlsplit(url)
        assert parts.netloc == "api.github.com"
        if parts.path == "/graphql":
            variables = data["variables"]
            assert variables["n"] == 7 and variables["owner"] == "shop"
            name = "reviewThreads" if "reviewThreads" in data["query"] else "closingIssuesReferences"
            self.reads.append((REPO, name))
            nodes = self.threads if name == "reviewThreads" else self.linked
            return {"data": {"repository": {"pullRequest": {name: {"nodes": nodes,
                    "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}
        _, _, owner, repo, route = parts.path.split("/", 4)
        repo = f"{owner}/{repo}"
        if method != "GET":
            assert repo == REPO
            self.writes.append((method, route, data))
            if route == "issues/7/comments":
                item = {"id": 101, "body": data["body"], "user": BOT, "html_url": PR + "#issuecomment-101"}
                self.comments.append(item)
                return item
            if route == "issues/comments/101":
                item = next(c for c in self.comments if c["id"] == 101)
                item.update(data)
                return item
            if route == "pulls/7/reviews":
                assert data["event"] == "REQUEST_CHANGES"
                item = dict(data, id=201, state="CHANGES_REQUESTED", user=BOT, html_url=PR + "#pullrequestreview-201")
                self.reviews.append(item)
                return item
            if route == "pulls/7/reviews/201/dismissals":
                next(r for r in self.reviews if r["id"] == 201)["state"] = "DISMISSED"
                return {}
            raise AssertionError((method, route))
        self.reads.append((repo, route))
        if route == "pulls/7":
            return copy.deepcopy(self.pr)
        if route == "issues/7/comments":
            return copy.deepcopy(self.comments)
        if route == "pulls/7/reviews":
            return copy.deepcopy(self.reviews)
        if route == "pulls/7/comments":
            return self.inline
        if route == "issues/42":
            return {"title": "Терминальные статусы", "body": self.issue_body,
                    "html_url": f"https://github.com/{repo}/issues/42"}
        if route == "issues/42/comments":
            return self.ticket_comments
        if route == "pulls/7/files":
            return self.files
        if route == "pulls/7/commits":
            return [{"sha": self.pr["head"]["sha"], "commit": {"message": "Map state"}}]
        if route.startswith("compare/"):
            return {"merge_base_commit": {"sha": BEFORE}}
        if route.endswith("/check-runs"):
            return {"check_runs": self.checks}
        if route == f"contents/{PATH}":
            assert parse_qs(parts.query)["ref"][0] in (HEAD, BASE, BEFORE)
            content = base64.b64encode(b"def parse(s):\n    return mapping.get(s, 'pending')\n").decode()
            return {"type": "file", "encoding": "base64", "content": content}
        if route == f"commits/{HEAD}":
            return {"commit": {"message": "Map state"}, "files": self.files}
        if route == f"git/commits/{HEAD}":
            return {"tree": {"sha": "f" * 40}}
        if route == "git/trees/" + "f" * 40:
            return {"tree": [{"path": PATH, "type": "blob"}], "truncated": False}
        if route == "pulls/9":
            return dict(self.pr, number=9, html_url=f"https://github.com/{repo}/pull/9")
        if route == "pulls/9/files":
            return self.files
        raise AssertionError((repo, route))


class ReviewerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = GitHubFixture()
        self.gh = github.GitHub("fixture-only", REPO)
        self.enter(patch("github.request_json", side_effect=self.fixture.api))
        self.enter(patch.dict(os.environ, {"REVIEW_DOC_HOSTS": "", "REVIEW_TICKET_SCOPES": ""}))

    def enter(self, manager):
        val = manager.start()
        self.addCleanup(manager.stop)
        return val

    def ctx(self):
        return github.collect_context(self.gh, self.fixture.pr, self.fixture.comments, self.fixture.reviews)

    def snap(self):
        snap = Snapshot(self.gh, self.fixture.pr, self.ctx())
        snap.initial()
        return snap

    def execute(self, output, tools=(), before_answer=None, corrections=(), repair_tools=()):
        requests = []

        def model(service, url, headers, method, data, retry):
            self.assertEqual(url, "https://api.openai.com/v1/responses")
            self.assertFalse(data["store"])
            self.assertTrue(data["text"]["format"]["strict"])
            requests.append(copy.deepcopy(data))
            repair = data["text"]["format"]["name"] == "evidence_corrections"
            reads = (tools if len(requests) == 1 else
                     repair_tools if repair and data["tool_choice"] == "auto" else ())
            if reads:
                items = [{"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "fixture"}]
                items += [{"type": "function_call", "name": name, "call_id": f"call{i}",
                           "arguments": json.dumps(args)} for i, (name, args) in enumerate(reads)]
                return {"status": "completed", "output": items}
            if before_answer:
                before_answer()
            value = {"corrections": list(corrections)} if repair else output
            return {"status": "completed", "output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps(value)}]}]}

        event = {"action": "synchronize", "number": 7, "pull_request": copy.deepcopy(self.fixture.pr)}
        with patch("agent.request_json", side_effect=model):
            code = main.run(self.gh, event, "fixture-only", main.DEFAULT_MODEL)
        return code, requests

    def sticky(self):
        return next(c for c in self.fixture.comments if github.owned(c, github.REPORT_MARK))

    def test_fork_review_tools_evidence_and_idempotent_rerun(self):
        answer = result([finding()])
        answer["checks"]["statuses"] = {"status": "defect", "detail": "expired превращается в pending.",
                                         "reference": "head:src/status.py:2"}
        code, requests = self.execute(answer, [("read_file", {"side": "head", "path": PATH, "start_line": 1})])
        self.assertEqual(code, 0)
        self.assertIn((FORK, "contents/" + PATH), self.fixture.reads)
        self.assertIn((REPO, "issues/42/comments"), self.fixture.reads)
        self.assertIn((REPO, "reviewThreads"), self.fixture.reads)
        self.assertIn("pending", requests[1]["input"][-1]["output"])
        self.assertIn(f"/{FORK}/blob/{HEAD}/{PATH}#L2", self.sticky()["body"])
        self.assertIn("status='expired'", self.sticky()["body"])
        self.assertIn("Blocker · блокирует merge", self.sticky()["body"])
        self.assertIn("Проверенные требования", self.sticky()["body"])
        self.assertEqual(self.fixture.reviews[0]["commit_id"], HEAD)
        self.assertEqual(self.execute(answer)[0], 0)
        self.assertEqual([m for m, _, _ in self.fixture.writes], ["POST", "POST"])

    def test_withdrawal_dismisses_only_own_review(self):
        self.execute(result([finding()]))
        prior = next(iter(report.load_state(self.sticky())))
        self.fixture.pr["head"]["sha"] = "d" * 40
        ref = self.fixture.comment("Приложен ответ провайдера. expired действительно не терминален.")
        self.fixture.reviews.append({"id": 999, "state": "CHANGES_REQUESTED", "user": USER,
                                     "body": "Открытый вопрос", "html_url": PR})
        self.execute(result(history=[{"id": prior, "status": "withdrawn", "reason": "Контракт допускает ожидание.",
                                      "reference": f"comment-{ref['id']}"}]))
        self.assertIn("Отозвано как ошибочное", self.sticky()["body"])
        self.assertIn(ref["html_url"], self.sticky()["body"])
        self.assertEqual([r["state"] for r in self.fixture.reviews], ["DISMISSED", "CHANGES_REQUESTED"])
        self.execute(result([finding()]))
        self.assertEqual(len(self.fixture.reviews), 2)

    def test_absence_of_ticket_and_staging_and_later_evidence(self):
        self.fixture.pr["body"] = "<!-- Example: Closes #42 -->"
        self.execute(result(staging="absent"))
        self.assertEqual(set(report.load_state(self.sticky())), agent.GATES)
        self.fixture.linked = [{"repository": {"nameWithOwner": REPO}, "number": 42}]
        self.execute(result())
        self.assertEqual({r["status"] for r in report.load_state(self.sticky()).values()}, {"fixed"})
        self.assertEqual(self.fixture.reviews[0]["state"], "DISMISSED")

    def test_inaccessible_ticket_and_model_failure_preserve_previous_block(self):
        self.execute(result([finding()]))
        previous = report.load_state(self.sticky())
        self.fixture.pr["body"] = "Ticket: https://linear.app/shop/issue/OPS-2/a-ticket"
        code, requests = self.execute(result())
        self.assertEqual((code, len(requests)), (1, 0))
        self.assertEqual(report.load_state(self.sticky()), previous)
        self.assertIn("частично", self.sticky()["body"])
        self.assertEqual(self.fixture.reviews[0]["state"], "CHANGES_REQUESTED")
        self.fixture.pr["body"] = "Closes #42"
        with patch("main.analyze", side_effect=ApiError("OpenAI", 429)):
            self.assertEqual(self.execute(result())[0], 1)
        self.assertEqual(report.load_state(self.sticky()), previous)

    def test_spoofed_marker_resolved_inline_and_companion(self):
        self.fixture.comment(github.REPORT_MARK + "\nforged state")
        self.fixture.issue_body += " См. https://github.com/shop/companion/pull/9."
        self.fixture.threads = [{"isResolved": True, "isOutdated": True,
                                 "comments": {"nodes": [{"fullDatabaseId": "33"}]}}]
        self.fixture.inline = [{"id": 33, "body": "Уже обсуждали потерю статуса.", "html_url": PR,
                                "user": USER, "line": None, "original_line": 2, "path": PATH, "side": "RIGHT"},
                               {"id": 34, "in_reply_to_id": 33, "body": "Проверено.", "html_url": PR,
                                "user": USER, "line": 2, "path": PATH, "side": "RIGHT"}]
        _, requests = self.execute(result([finding(duplicate_of="inline-33")]))
        context = json.loads(requests[0]["input"][0]["content"])["sources"]
        self.assertTrue(context["inline-34"]["resolved"])
        self.assertIn("pair-shop/companion-9", context)
        self.assertEqual(len(self.fixture.comments), 2)
        self.assertFalse(self.fixture.reviews)

    def test_stale_head_cannot_publish(self):
        with self.assertRaises(main.Superseded):
            self.execute(result([finding()]), before_answer=lambda: self.fixture.pr["head"].update(sha="d" * 40))
        self.assertFalse(self.fixture.writes)

    def test_new_base_is_reviewed_before_publication(self):
        def advance_base_once():
            self.fixture.pr["base"]["sha"] = "e" * 40
        code, requests = self.execute(result(), before_answer=advance_base_once)
        self.assertEqual((code, len(requests)), (0, 2))
        self.assertIn("e" * 12, self.sticky()["body"])
        self.assertEqual(len(self.fixture.writes), 1)

    def test_partial_publication_recovers_without_duplicate_request(self):
        send = self.gh.write
        def lose_response(method, path, payload):
            receipt = send(method, path, payload)
            if path == "pulls/7/reviews":
                raise ApiError("GitHub", 0)
            return receipt
        with patch.object(self.gh, "write", side_effect=lose_response):
            with self.assertRaises(Incomplete):
                self.execute(result([finding()]))
        self.assertIn("Не удалось подтвердить решение", self.sticky()["body"])
        self.execute(result([finding()]))
        self.assertEqual(len(self.fixture.comments), 1)
        self.assertEqual(len(self.fixture.reviews), 1)
        self.assertNotIn("Не удалось подтвердить решение", self.sticky()["body"])

    def test_open_human_blocker_links_existing_discussion_until_resolved(self):
        self.fixture.threads = [{"isResolved": False, "isOutdated": False,
                                 "comments": {"nodes": [{"fullDatabaseId": "33"}]}}]
        self.fixture.inline = [{"id": 33, "body": "Поведение для expired подтверждено.", "html_url": PR + "#discussion_r33",
                                "user": USER, "line": 2, "path": PATH, "side": "RIGHT"}]
        self.execute(result([finding(duplicate_of="inline-33")]))
        body = self.sticky()["body"]
        self.assertIn("Доказательства в открытом обсуждении", body)
        self.assertNotIn("status='expired'", body)
        self.assertEqual(len(self.fixture.reviews), 1)
        self.fixture.threads[0]["isResolved"] = True
        self.execute(result())
        self.assertIn("Обсуждение закрыто", self.sticky()["body"])
        self.assertEqual(self.fixture.reviews[0]["state"], "DISMISSED")

    def test_pii_requires_field_and_destination_and_production_requires_attestation(self):
        data = [finding(key="passport-log", category="pii_leak", title="В журнал попадает документ",
                        field="passport_number", destination="payload → logger.info → collector"),
                finding(key="prod-route", category="never_in_production", title="Маршрут не получал трафика",
                        corroboration="ticket-comment-22", quote="invented metric")]
        self.execute(result(data))
        self.assertIn("passport\\_number", self.sticky()["body"])
        self.assertIn("logger.info → collector", self.sticky()["body"])
        self.assertEqual([r["category"] for r in report.load_state(self.sticky()).values()], ["pii_leak"])

    def test_normal_entrypoint_and_event_filter(self):
        event = {"action": "opened", "number": 7, "pull_request": self.fixture.pr}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as f:
            json.dump(event, f)
            f.flush()
            env = {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_REPOSITORY": REPO,
                   "GITHUB_EVENT_PATH": f.name, "GITHUB_TOKEN": "fixture", "OPENAI_API_KEY": "fixture"}
            reply = {"status": "completed", "model": "resolved-terra-snapshot", "output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps(result())}]}]}
            with patch.dict(os.environ, {**env, "OPENAI_MODEL": ""}), patch("agent.request_json", return_value=reply) as api:
                self.assertEqual(main.main(), 0)
                self.assertEqual(api.call_args.args[4]["model"], "gpt-6.1-terra")
                self.assertIn("resolved-terra-snapshot", self.sticky()["body"])
        count = len(self.fixture.reads)
        for action, branch in (("edited", "main"), ("opened", "topic")):
            event["action"] = action
            event["pull_request"]["base"]["ref"] = branch
            self.assertEqual(main.run(self.gh, event, "", ""), 0)
        self.assertEqual(len(self.fixture.reads), count)

    def test_nonblocking_category_cannot_escalate(self):
        self.execute(result([finding(category="retry_or_dedup", severity="Blocker")]))
        self.assertIn("Minor · не блокирует merge", self.sticky()["body"])
        self.assertFalse(self.fixture.reviews)

    def test_invented_anchor_or_evidence_cannot_block(self):
        data = [finding(line=50), finding(proof_kind="commit", proof=HEAD),
                finding(proof_kind="documentation", proof="https://made-up.invalid/contract"),
                finding(category="pii_leak", field="passport_number"), finding(category="never_in_production")]
        self.execute(result(data))
        self.assertFalse(report.load_state(self.sticky()))
        self.assertFalse(self.fixture.reviews)
        self.assertIn("частично", self.sticky()["body"])

    def test_review_recovers_a_reproducible_finding_after_evidence_rejection(self):
        candidate = finding(proof_kind="documentation", proof="docs/status.md", quote="expired is terminal")
        code, requests = self.execute(result([candidate]), corrections=[{"index": 0, "finding": finding()}])
        self.assertEqual(code, 0)
        self.assertEqual(len(requests), 2)
        repair = requests[-1]
        self.assertEqual(repair["tool_choice"], "auto")
        feedback = json.loads(repair["input"][-1]["content"])["rejected"]
        self.assertIn("документации", feedback[0]["reason"])
        self.assertIn("status='expired'", self.sticky()["body"])
        self.assertEqual(self.fixture.reviews[0]["state"], "CHANGES_REQUESTED")

    def test_repair_can_read_a_missing_commit_and_must_resubmit_the_finding(self):
        candidate = finding(proof_kind="commit", proof=HEAD)
        args = {"sha": HEAD, "path": PATH}
        self.execute(result([candidate]), repair_tools=[("read_commit", args)])
        self.assertFalse(self.fixture.reviews)
        _, turns = self.execute(result([candidate]), repair_tools=[("read_commit", args)],
                                corrections=[{"index": 0, "finding": candidate}])
        self.assertEqual(len(turns), 3)
        self.assertEqual(turns[-1]["tool_choice"], "none")
        self.assertEqual(json.loads(turns[-1]["input"][-1]["output"])["sha"], HEAD)
        self.assertEqual(self.fixture.reviews[0]["state"], "CHANGES_REQUESTED")

    def test_invalid_correction_preserves_verified_findings_and_reports_partial_review(self):
        good = finding(category="cancellation", key="cancel-expired")
        wrong = finding(line=50)
        attempts = [{"index": 0, "finding": finding()}, {"index": 1, "finding": finding(line=51)}]
        self.execute(result([good, wrong]), corrections=attempts)
        self.assertFalse(self.fixture.reviews)
        self.assertIn("частично", self.sticky()["body"])
        self.assertEqual([r["category"] for r in report.load_state(self.sticky()).values()], ["cancellation"])

    def test_deletion_uses_merge_base_and_old_renamed_path(self):
        self.fixture.files[0].update(previous_filename="old/state.py", status="renamed")
        self.execute(result([finding(side="before", path="old/state.py")]))
        self.assertIn(f"/{REPO}/blob/{BEFORE}/old/state.py#L2", self.sticky()["body"])

    def test_read_commit_and_documentation_proofs(self):
        url = "https://docs.vendor.test/status"
        self.fixture.issue_body += " Документация " + url
        with patch.dict(os.environ, {"REVIEW_DOC_HOSTS": "docs.vendor.test"}):
            snap = self.snap()
        snap.tool("read_commit", {"sha": HEAD, "path": PATH})
        self.assertIsNotNone(report.code_finding(finding(proof_kind="commit", proof=HEAD), snap))
        with patch("source.public_document", return_value="expired means the payment is final") as fetch:
            snap.tool("read_documentation", {"url": "https://unlisted.test/x", "contains": ""})
            fetch.assert_not_called()
            snap.tool("read_documentation", {"url": url, "contains": "expired"})
            fetch.assert_called_once_with(url)
        f = finding(proof_kind="documentation", proof=url, quote="payment is final")
        self.assertIsNotNone(report.code_finding(f, snap))
        self.assertIsNone(report.code_finding(dict(f, quote="invented text"), snap))

    def test_incomplete_diff_and_unverified_check(self):
        self.fixture.files[0].update(deletions=2)
        answer = result()
        answer["checks"]["money"] = {"status": "checked", "detail": "Проверено.", "reference": "head:src/status.py:2"}
        self.execute(answer)
        self.assertIn("| Суммы и единицы | Не проверено", self.sticky()["body"])
        self.assertIn("Неполный diff", self.sticky()["body"])

    def test_test_gap_requires_observed_test_or_inventory(self):
        snap = self.snap()
        f = finding(category="test_gap", severity="Minor")
        self.assertIsNone(report.code_finding(f, snap))
        matches = snap.tool("list_paths", {"side": "head", "contains": "test", "offset": 0})
        self.assertEqual(matches["matches"], 0)
        self.assertIsNotNone(report.code_finding(dict(f, corroboration=matches["reference"]), snap))

    def test_sha256_fork_revision(self):
        self.fixture.pr["head"]["sha"] = "d" * 64
        self.execute(result([finding()]))
        self.assertEqual(self.fixture.reviews[0]["commit_id"], "d" * 64)
        self.assertIn("/blob/" + "d" * 64 + "/", self.sticky()["body"])

    def test_dependency_only_checks_and_ci_evidence(self):
        self.fixture.checks = [{"id": 62, "name": "staging / payment retry", "status": "completed",
                                "conclusion": "success", "output": {"summary": STAGE}, "html_url": PR + "/checks"}]
        ans = result()
        ans["dependency_only"] = True
        ans["staging"]["reference"] = "check-62"
        self.execute(ans)
        for label in agent.DEPENDENCIES.values():
            self.assertIn(label, self.sticky()["body"])
        self.assertIn("Подтверждено", self.sticky()["body"])
        ans["staging"]["quote"] = "Вымышленный результат"
        self.execute(ans)
        self.assertIn("| Тестовая среда | Не проверено", self.sticky()["body"])
        self.assertFalse(self.fixture.reviews)

    def test_get_pagination_and_tool_loop_failure(self):
        with patch.object(self.gh, "get", side_effect=[list(range(100)), [100]]) as get:
            self.assertEqual(self.gh.pages("issues/42/comments"), list(range(101)))
            self.assertIn("page=2", get.call_args.args[0])
        with patch("agent.request_json", return_value={"status": "incomplete"}):
            with self.assertRaises(Incomplete):
                agent.analyze("fixture", "model", self.snap(), {}, report.finding_problem)

    def test_related_token_only_for_reads_of_selected_repositories(self):
        gh = github.GitHub("base", REPO, ["shop/companion"], "related")
        with patch("github.request_json", return_value={}) as call:
            gh.get("pulls/4", "shop/companion")
            self.assertEqual(call.call_args.args[2]["Authorization"], "Bearer related")
            gh.get("issues/5", "unrelated/project")
            self.assertEqual(call.call_args.args[2]["Authorization"], "Bearer base")
            gh.write("POST", "issues/7/comments", {"body": "fixture"})
            self.assertEqual(call.call_args.args[2]["Authorization"], "Bearer base")


class TicketTests(unittest.TestCase):
    def test_jira_reads_description_and_every_page_only_in_scope(self):
        ctx = github.Context()
        def adf(s):
            return {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": s}]}]}
        data = [{"key": "PAY-7", "fields": {"summary": "Refund", "description": adf("contract")}},
                {"total": 2, "comments": [{"id": "8", "body": adf("first")}]},
                {"total": 2, "comments": [{"id": "9", "body": adf("last")}] }]
        scope = "https://shop.atlassian.net/browse/PAY"
        with patch.dict(os.environ, {"REVIEW_TICKET_SCOPES": scope}), patch("tickets.request_json", side_effect=data) as read:
            with self.assertRaises(Incomplete):
                tickets.read_external(ctx, "https://foreign.atlassian.net/browse/PAY-7")
            with self.assertRaises(Incomplete):
                tickets.read_external(ctx, "https://shop.atlassian.net/browse/HR-7")
            read.assert_not_called()
            tickets.read_external(ctx, scope + "-7")
            self.assertIn("startAt=1", read.call_args.args[1])
        self.assertEqual([s["text"] for s in ctx.sources.values()], ["Refund\ncontract", "first", "last"])

    def test_linear_reads_only_configured_workspace_and_team(self):
        ctx = github.Context()
        url = "https://linear.app/shop/issue/PAY-17/refund"
        response = {"data": {"issue": {"url": url, "identifier": "PAY-17", "title": "Refund",
                    "description": "Test the retry.", "comments": {"nodes": [{"id": "abc", "body": STAGE}],
                    "pageInfo": {"hasNextPage": False}}}}}
        with patch.dict(os.environ, {"REVIEW_TICKET_SCOPES": "https://linear.app/shop/issue/PAY",
                                    "LINEAR_API_KEY": "fixture"}), patch("tickets.request_json", return_value=response) as read:
            tickets.read_external(ctx, url)
            args = read.call_args.args
            self.assertEqual(args[1], "https://api.linear.app/graphql")
            self.assertNotIn("mutation", args[4]["query"])
            self.assertEqual(args[4]["variables"]["id"], "PAY-17")
        self.assertIn(STAGE, ctx.sources["linear-abc"]["text"])


if __name__ == "__main__":
    unittest.main()
