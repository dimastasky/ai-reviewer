import json
import os
import sys
from pathlib import Path

from agent import analyze
from github import GitHub, REPORT_MARK, REVIEW_MARK, collect_context, commit_sha, owned
from report import blocker, finding_problem, link, load_state, reconcile, render
from source import Snapshot
from transport import ApiError, Incomplete


DEFAULT_MODEL = "gpt-6.1-terra"


class Superseded(Exception):
    pass


class BaseMoved(Exception):
    pass


def current(gh, number, head, branch, base=None):
    pr = gh.get(f"pulls/{number}")
    if pr["state"] != "open" or pr["head"]["sha"] != head or pr["base"]["ref"] != branch:
        raise Superseded()
    if base and pr["base"]["sha"] != base:
        raise BaseMoved()
    return pr


def publish(gh, pr, existing, reviews, records, body, decide):
    n, head, base = pr["number"], pr["head"]["sha"], pr["base"]

    def write(method, path, payload):
        current(gh, n, head, base["ref"], base["sha"])
        return gh.write(method, path, payload)

    if existing is None:
        existing = write("POST", f"issues/{n}/comments", {"body": body})
    elif existing["body"] != body:
        existing = write("PATCH", f"issues/comments/{existing['id']}", {"body": body})
    if not decide:
        return

    def submit(method, path, payload):
        try:
            write(method, path, payload)
        except ApiError as error:
            message = f"Не удалось подтвердить решение {payload['event']} в GitHub ({error})."
            notice = body.replace("## AI-ревью\n", "## AI-ревью\n\n**" + message + "**\n", 1)
            write("PATCH", f"issues/comments/{existing['id']}", {"body": notice})
            raise Incomplete(message) from None

    our_reviews = [r for r in reviews if owned(r, REVIEW_MARK)]
    active = [r for r in our_reviews if r["state"] == "CHANGES_REQUESTED"]
    blocking = [r for r in records.values() if r["status"] == "open" and blocker(r)]
    if blocking:
        signature = ",".join(sorted(r["id"] for r in blocking))
        key = f"<!-- blockers {signature} -->"
        dismissed = any(r["state"] == "DISMISSED" and r["commit_id"] == head
                        and key in r["body"] for r in our_reviews)
        if not active and not dismissed and any(r["sha"] == head for r in blocking):
            summary = link("Замечания и доказательства", existing["html_url"])
            submit("POST", f"pulls/{n}/reviews", {
                "event": "REQUEST_CHANGES", "commit_id": head,
                "body": f"{REVIEW_MARK}\nBlocker · блокирует merge. {summary}\n\n{key}",
            })
    else:
        for r in active:
            submit("PUT", f"pulls/{n}/reviews/{r['id']}/dismissals", {
                "event": "DISMISS", "message": "Основания запроса изменений сняты. " + existing["html_url"],
            })


def review(gh, pr, api_key, model):
    n, head, base = pr["number"], pr["head"]["sha"], pr["base"]["sha"]
    comments = gh.pages(f"issues/{n}/comments")
    existing = next((c for c in comments if owned(c, REPORT_MARK)), None)
    previous = load_state(existing)
    reviews = gh.pages(f"pulls/{n}/reviews")
    try:
        if not api_key:
            raise Incomplete("В Actions secrets отсутствует OPENAI_API_KEY")
        ctx = collect_context(gh, pr, comments, reviews)
        if ctx.gaps:
            raise Incomplete(" · ".join(ctx.gaps))
        snapshot = Snapshot(gh, pr, ctx)
        analysis = analyze(api_key, model, snapshot, previous, finding_problem)
        records, rows, gaps = reconcile(analysis, snapshot, previous)
        body = render(head, records, rows, gaps, base, analysis["response_model"])
    except (Incomplete, ApiError) as problem:
        body = render(head, previous, [], [str(problem)], base)
        publish(gh, pr, existing, reviews, previous, body, False)
        return 1
    publish(gh, pr, existing, reviews, records, body, True)
    return 0


def run(gh, event, api_key, model):
    requested = event["pull_request"]
    n = int(event["number"])
    branch = requested["base"]["ref"]
    if (event["action"] not in {"opened", "synchronize", "reopened"}
            or branch not in {"main", "master", "develop"}
            or requested["base"]["repo"]["full_name"].lower() != gh.repo.lower() or n < 1):
        return 0
    head = commit_sha(requested["head"]["sha"])
    for _ in range(2):
        pr = current(gh, n, head, branch)
        try:
            return review(gh, pr, api_key, model)
        except BaseMoved:
            continue
    raise Incomplete("Целевая ветка изменилась во время обеих попыток ревью. Повторите запуск.")


def main():
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request_target":
        raise ValueError("Запуск ожидает событие pull_request_target")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    related = [r.strip() for r in os.getenv("REVIEW_RELATED_REPOS", "").split(",") if r.strip()]
    gh = GitHub(os.environ["GITHUB_TOKEN"], os.environ["GITHUB_REPOSITORY"],
                related, os.getenv("REVIEW_RELATED_TOKEN"))
    return run(gh, event, os.environ.get("OPENAI_API_KEY"), os.environ.get("OPENAI_MODEL") or DEFAULT_MODEL)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Superseded:
        print("PR закрыт или его версия изменилась. Публикация остановлена.")
    except (ApiError, Incomplete) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
    except (ValueError, KeyError, TypeError):
        print("Некорректные настройки, данные API или история отчёта.", file=sys.stderr)
        sys.exit(1)
