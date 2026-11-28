import re
from dataclasses import dataclass, field

from tickets import read_external
from transport import ApiError, Incomplete, request_json


REPORT_MARK = "<!-- ai-pr-review:v1 -->"
REVIEW_MARK = "<!-- ai-pr-review:decision:v1 -->"
SLUG = r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+"
SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
WEB = "https://github.com"
API = "https://api.github.com"


def repo_name(value):
    if not re.fullmatch(SLUG, value) or value.split("/")[1] in (".", ".."):
        raise ValueError("Invalid GitHub repository name")
    return value


def commit_sha(value):
    if not SHA.fullmatch(value):
        raise ValueError("Invalid GitHub commit identifier")
    return value


def owned(item, marker):
    author = item.get("user") or {}
    return (author.get("login") == "github-actions[bot]" and author.get("type") == "Bot"
            and (item.get("body") or "").startswith(marker + "\n"))


class GitHub:
    def __init__(self, token, repo, related_repos=(), related_token=None):
        self.repo = repo_name(repo)
        self.related_repos = {repo_name(r).lower() for r in related_repos}
        self.related_token = related_token
        self.headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def get(self, path, repo=None):
        repo = repo_name(repo or self.repo)
        headers = self.headers
        if self.related_token and repo.lower() != self.repo.lower() and repo.lower() in self.related_repos:
            headers = {**headers, "Authorization": f"Bearer {self.related_token}"}
        return request_json("GitHub", f"{API}/repos/{repo}/{path}", headers, retry=True)

    def pages(self, path, repo=None):
        rows = []
        for page in range(1, 32):
            batch = self.get(f"{path}?per_page=100&page={page}", repo)
            rows.extend(batch)
            if len(batch) < 100:
                return rows
        raise Incomplete("Список GitHub превышает лимит пагинации")

    def connection(self, number, name, fields):
        # Only internal constants are interpolated. Repository and cursor are variables.
        query = """
        query($owner:String!, $repo:String!, $n:Int!, $after:String) {
          repository(owner:$owner, name:$repo) { pullRequest(number:$n) {
            CONNECTION(first:100, after:$after) {
              nodes { FIELDS } pageInfo { hasNextPage endCursor }
            }
          } }
        }""".replace("CONNECTION", name).replace("FIELDS", fields)
        owner, repo = self.repo.split("/")
        cursor = None
        nodes = []
        for _ in range(31):
            data = request_json("GitHub GraphQL", f"{API}/graphql", self.headers, "POST", {
                "query": query, "variables": {"owner": owner, "repo": repo, "n": number, "after": cursor},
            }, retry=True)
            if data.get("errors") or not (data.get("data") or {}).get("repository"):
                raise Incomplete("GitHub не предоставил контекст обсуждений или связанных задач")
            result = data["data"]["repository"]["pullRequest"][name]
            nodes.extend(result["nodes"])
            if not result["pageInfo"]["hasNextPage"]:
                return nodes
            cursor = result["pageInfo"]["endCursor"]
        raise Incomplete("Контекст GraphQL превышает лимит пагинации")

    def write(self, method, path, payload):
        # A timed-out mutation may already have succeeded. A rerun reconciles by marker.
        return request_json("GitHub", f"{API}/repos/{self.repo}/{path}",
                            self.headers, method, payload)


@dataclass
class Context:
    sources: dict = field(default_factory=dict)
    tickets: list = field(default_factory=list)
    gaps: list = field(default_factory=list)
    limitations: dict = field(default_factory=dict)
    size: int = 0

    def add(self, key, url, body, kind, **meta):
        body = body or ""
        if kind in ("pr", "discussion", "inline", "review", "ticket", "ticket_discussion"):
            body = re.sub(r"<!--.*?(?:-->|$)", "", body, flags=re.S)
        self.size += len(body) + len(url) + 120
        if self.size > 145_000:
            raise Incomplete("Описание, тикеты и обсуждения превышают окно чтения")
        self.sources[key] = {"kind": kind, "url": url, "text": body, **meta}


def github_refs(text, current_repo):
    refs = {}
    for repo, kind, n in re.findall(
        rf"https?://github\.com/({SLUG})/(issues|pull)/([1-9]\d*)\b", text, re.I
    ):
        refs[(repo.lower(), int(n))] = kind.lower()
    for repo, n in re.findall(rf"(?<![\w/&#])(?:({SLUG}))?#([1-9]\d*)\b", text):
        refs.setdefault(((repo or current_repo).lower(), int(n)), "reference")
    return refs


def visible_prose(text):
    return re.sub(r"<!--.*?(?:-->|$)|```.*?(?:```|$)|~~~.*?(?:~~~|$)|`[^`\n]*`",
                  " ", text, flags=re.S)


def external_tickets(text):
    urls = re.findall(r"https?://[^\s<>()\[\]\"']+", text)
    found = {u.rstrip(".,;") for u in urls if re.search(
        r"/browse/[A-Z][A-Z0-9_]*-\d+|://linear\.app/[^/]+/issue/|/-/issues/\d+|/youtrack/issue/|/issue/[A-Z][A-Z0-9_]*-\d+", u, re.I
    )}
    for u in re.findall(
        r"(?:ticket|issue|тикет|задача)(?:\s+link)?\s*[:#—-]?\s*[\[(]?(?:[^\]\n]{1,80}\]\()?(https?://[^\s<>()\]]+)",
        text, re.I,
    ):
        if not u.lower().startswith(("https://github.com/", "http://github.com/")):
            found.add(u.rstrip(".,;"))
    return sorted(found)


def collect_checks(gh, pr, ctx):
    head = commit_sha(pr["head"]["sha"])
    revisions = [head]
    merge = pr.get("merge_commit_sha")
    if merge and merge != head:
        try:
            parents = {p["sha"] for p in gh.get(f"git/commits/{commit_sha(merge)}")["parents"]}
            if {head, pr["base"]["sha"]} <= parents:
                revisions.append(merge)
        except ApiError as error:
            if error.status != 404:
                raise
    for sha in revisions:
        for page in range(1, 32):
            batch = gh.get(f"commits/{sha}/check-runs?per_page=100&page={page}")
            for check in batch["check_runs"]:
                output = check.get("output") or {}
                body = "\n".join(filter(None, [check["name"], check["status"], check.get("conclusion"),
                                               output.get("title"), output.get("summary"), output.get("text")]))
                url = check.get("html_url") or f"{pr['html_url']}/checks?check_run_id={check['id']}"
                room = max(0, min(16_000, 143_000 - ctx.size - len(url) - 120))
                if len(body) > room:
                    ctx.limitations["ci"] = "Часть вывода CI превысила окно чтения."
                    if not room:
                        return
                    body = body[:room] + "\n[…]"
                ctx.add(f"check-{check['id']}", url, body, "check_run", sha=sha)
            if len(batch["check_runs"]) < 100:
                break
        else:
            raise Incomplete("Не удалось прочитать все результаты CI")


def collect_context(gh, pr, comments, reviews):
    number = pr["number"]
    ctx = Context()
    ctx.add("pr", pr["html_url"], pr["title"] + "\n" + (pr["body"] or ""), "pr")
    for row in comments:
        if not owned(row, REPORT_MARK):
            ctx.add(f"comment-{row['id']}", row["html_url"], row["body"], "discussion",
                    author=row["user"]["login"])
    for row in reviews:
        if not owned(row, REVIEW_MARK):
            ctx.add(f"review-{row['id']}", row["html_url"], row["body"], "review",
                    state=row["state"], author=row["user"]["login"])
    threads = gh.connection(number, "reviewThreads",
                            "isResolved isOutdated comments(first:1) { nodes { fullDatabaseId } }")
    roots = {}
    for thread in threads:
        for first in thread["comments"]["nodes"]:
            roots[int(first["fullDatabaseId"])] = {"resolved": thread["isResolved"], "outdated": thread["isOutdated"]}
    for row in gh.pages(f"pulls/{number}/comments"):
        root = row.get("in_reply_to_id") or row["id"]
        if root not in roots:
            raise Incomplete("Не удалось установить состояние одного из обсуждений")
        ctx.add(f"inline-{row['id']}", row["html_url"], row["body"], "inline",
                path=row["path"], line=row.get("line") or row.get("original_line"),
                side=row.get("side"), thread=root, author=row["user"]["login"], **roots[root])

    text = "\n\n".join(visible_prose(s["text"]) for s in ctx.sources.values())
    refs = github_refs(text, gh.repo)
    for issue in gh.connection(number, "closingIssuesReferences", "number repository { nameWithOwner }"):
        refs[(issue["repository"]["nameWithOwner"].lower(), issue["number"])] = "issues"
    refs.pop((gh.repo.lower(), number), None)
    external = external_tickets(text)
    if len(refs) + len(external) > 16:
        raise Incomplete("В обсуждении больше 16 связанных задач и PR")
    for url in external:
        canonical = read_external(ctx, url)
        if canonical not in ctx.tickets:
            ctx.tickets.append(canonical)

    companions = set()
    for (repo, n), kind in refs.items():
        if kind == "pull":
            companions.add((repo, n))
            continue
        try:
            issue = gh.get(f"issues/{n}", repo)
            if "pull_request" in issue:
                companions.add((repo, n))
                continue
            key = f"issue-{repo}-{n}"
            ctx.tickets.append(issue["html_url"])
            ctx.add(key, issue["html_url"], issue["title"] + "\n" + (issue["body"] or ""), "ticket")
            for row in gh.pages(f"issues/{n}/comments", repo):
                ctx.add(f"ticket-comment-{row['id']}", row["html_url"], row["body"], "ticket_discussion")
        except ApiError as error:
            if error.status not in (403, 404, 410):
                raise
            ctx.gaps.append(f"Не удалось прочитать {repo}#{n} и его обсуждение (HTTP {error.status})")

    ticket_text = "\n".join(visible_prose(s["text"]) for s in ctx.sources.values()
                            if s["kind"] in ("ticket", "ticket_discussion"))
    companions.update(k for k, v in github_refs(ticket_text, gh.repo).items() if v == "pull")
    companions.discard((gh.repo.lower(), number))
    if len(companions) > 8:
        raise Incomplete("Больше восьми связанных PR")
    for repo, n in sorted(companions):
        try:
            pair = gh.get(f"pulls/{n}", repo)
            files = gh.pages(f"pulls/{n}/files", repo)
            if len(files) != pair["changed_files"] or any("patch" not in f for f in files):
                ctx.limitations["companions"] = f"Недоступна часть изменений парного PR {repo}#{n}."
            patch = "\n".join(f["filename"] + "\n" + (f.get("patch") or "[…]") for f in files)
            if gh.get(f"pulls/{n}", repo)["head"]["sha"] != pair["head"]["sha"]:
                ctx.limitations["companions"] = f"Парный PR {repo}#{n} изменился во время чтения."
                continue
            body = pair["title"] + "\n" + (pair["body"] or "") + "\n" + patch
            room = min(32_000, 130_000 - ctx.size)
            if len(body) > room:
                ctx.limitations["companions"] = f"Изменения парного PR {repo}#{n} прочитаны частично."
                body = body[:max(0, room)] + "\n[…]"
            ctx.add(f"pair-{repo}-{n}", pair["html_url"], body, "companion",
                    head=pair["head"]["sha"], state=pair["state"])
        except ApiError as error:
            if error.status not in (403, 404, 410):
                raise
            ctx.limitations["companions"] = f"Не удалось прочитать парный PR {repo}#{n} (HTTP {error.status})"
    collect_checks(gh, pr, ctx)
    return ctx
