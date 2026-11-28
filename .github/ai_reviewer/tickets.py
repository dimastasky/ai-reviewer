"""Optional, project-scoped reads of tickets linked from a PR."""

import base64
import os
import re
from urllib.parse import urlsplit

from transport import ApiError, Incomplete, request_json


def jira_text(node):
    if not isinstance(node, dict):
        return ""
    values = [node.get("text", "")]
    for obj in [node, *node.get("marks", [])]:
        attrs = obj.get("attrs") or {}
        values.extend(attrs.get(k, "") for k in ("url", "href"))
    values.extend(jira_text(child) for child in node.get("content", []))
    return " ".join(v for v in values if v)


def read_jira(ctx, origin, key):
    headers = {"Accept": "application/json"}
    email, token = os.getenv("JIRA_EMAIL"), os.getenv("JIRA_API_TOKEN")
    if email and token:
        auth = base64.b64encode(f"{email}:{token}".encode()).decode()
        headers["Authorization"] = f"Basic {auth}"
    endpoint = f"{origin}/rest/api/3/issue/{key}"
    url = f"{origin}/browse/{key}"
    issue = request_json("Jira", endpoint + "?fields=summary,description", headers, retry=True)
    if issue["key"] != key:
        raise Incomplete(f"Jira перенаправила тикет {key} в другой проект или задачу")
    fields = issue["fields"]
    source = f"jira-{origin.split('//')[1]}-{key}"
    ctx.add(source, url, fields["summary"] + "\n" + jira_text(fields.get("description")), "ticket")
    start = 0
    for _ in range(31):
        page = request_json("Jira", endpoint + f"/comment?startAt={start}&maxResults=100",
                            headers, retry=True)
        for comment in page["comments"]:
            ctx.add(f"{source}-{comment['id']}", url + f"?focusedCommentId={comment['id']}",
                    jira_text(comment["body"]), "ticket_discussion")
        start += len(page["comments"])
        if start >= page["total"]:
            return url
        if not page["comments"]:
            break
    raise Incomplete("Недоступна часть комментариев Jira")


def read_linear(ctx, workspace, key):
    token = os.getenv("LINEAR_API_KEY")
    if not token:
        raise Incomplete("Для чтения связанного тикета отсутствует LINEAR_API_KEY")
    query = """
    query($id:String!, $cursor:String) {
      issue(id:$id) { identifier url title description comments(first:100, after:$cursor) {
        nodes { id body } pageInfo { hasNextPage endCursor }
      } }
    }"""
    cursor = None
    for _ in range(31):
        data = request_json("Linear", "https://api.linear.app/graphql", {"Authorization": token}, "POST",
                            {"query": query, "variables": {"id": key, "cursor": cursor}}, retry=True)
        issue = (data.get("data") or {}).get("issue")
        if data.get("errors") or not issue:
            raise Incomplete(f"Linear не предоставил тикет {key} и его обсуждение")
        if (issue["identifier"] != key
                or not issue["url"].lower().startswith(f"https://linear.app/{workspace}/issue/{key.lower()}/")):
            raise Incomplete("Полученный тикет Linear находится за пределами настроенного проекта")
        if cursor is None:
            ctx.add(f"linear-{key}", issue["url"], issue["title"] + "\n" + (issue["description"] or ""), "ticket")
        for comment in issue["comments"]["nodes"]:
            ctx.add(f"linear-{comment['id']}", issue["url"] + "#comment-" + comment["id"],
                    comment["body"], "ticket_discussion")
        page = issue["comments"]["pageInfo"]
        if not page["hasNextPage"]:
            return issue["url"]
        cursor = page["endCursor"]
    raise Incomplete("Недоступна часть комментариев Linear")


def read_external(ctx, url):
    scopes = {v.strip().rstrip("/").lower() for v in os.getenv("REVIEW_TICKET_SCOPES", "").split(",")}
    parts = urlsplit(url)
    origin = f"https://{parts.netloc.lower()}"
    jira = re.fullmatch(r"/browse/([A-Z][A-Z0-9_]*-\d+)/?", parts.path, re.I)
    linear = re.fullmatch(r"/([a-z0-9-]+)/issue/([a-z][a-z0-9_]*-\d+)(?:/[^/]*)?/?", parts.path, re.I)
    try:
        if parts.scheme == "https" and jira and re.fullmatch(r"[a-z0-9-]+\.atlassian\.net", parts.netloc.lower()):
            key = jira[1].upper()
            if f"{origin}/browse/{key.split('-')[0]}".lower() in scopes:
                return read_jira(ctx, origin, key)
        if parts.scheme == "https" and linear and parts.netloc.lower() == "linear.app":
            workspace, key = linear[1].lower(), linear[2].upper()
            if f"{origin}/{workspace}/issue/{key.split('-')[0]}".lower() in scopes:
                return read_linear(ctx, workspace, key)
    except ApiError as error:
        if error.status not in (400, 401, 403, 404, 410):
            raise
        raise Incomplete(f"Не удалось прочитать тикет и обсуждение ({error})") from None
    raise Incomplete("Связанный внешний тикет находится вне настроенных проектов трекера")
