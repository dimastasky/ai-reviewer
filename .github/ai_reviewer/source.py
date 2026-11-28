"""Read immutable GitHub snapshots as data. The agent never receives a shell."""

import base64
import os
import re
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

from github import WEB, commit_sha, repo_name
from transport import ApiError, Incomplete, public_document


HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
URL = re.compile(r"https://[^\s<>()\[\]\"']+")


def safe_url(value):
    try:
        parsed = urlsplit(value)
        return (parsed.scheme == "https" and bool(parsed.hostname) and not parsed.username
                and not parsed.password and not re.search(r"[\s<>()\\\x00-\x1f]", value))
    except ValueError:
        return False


@dataclass
class Patch:
    path: str
    old_path: str
    status: str
    rows: list = field(default_factory=list)
    seen: set = field(default_factory=set)
    incomplete: bool = False

    @classmethod
    def parse(cls, file):
        patch = cls(file["filename"], file.get("previous_filename") or file["filename"], file["status"])
        before = after = None
        added = removed = 0
        for line in (file.get("patch") or "").split("\n"):
            hunk = HUNK.match(line)
            if hunk:
                before, after = map(int, hunk.groups())
                continue
            if before is None or line[:1] not in ("+", "-", " "):
                continue
            sign, content = line[0], line[1:]
            left = before if sign != "+" else None
            right = after if sign != "-" else None
            patch.rows.append((sign, left, right, content))
            before += int(left is not None)
            after += int(right is not None)
            added += int(sign == "+")
            removed += int(sign == "-")
        metadata_only = patch.status == "renamed" and file["changes"] == 0
        patch.incomplete = (added != file["additions"] or removed != file["deletions"]
                            or ("patch" not in file and not metadata_only))
        return patch


class Snapshot:
    def __init__(self, gh, pr, ctx):
        self.gh, self.ctx = gh, ctx
        self.head = commit_sha(pr["head"]["sha"])
        self.base = commit_sha(pr["base"]["sha"])
        head_repo = repo_name((pr["head"].get("repo") or {}).get("full_name", gh.repo))
        compare = gh.get(f"compare/{self.base}...{self.head}?per_page=1")
        before = commit_sha(compare["merge_base_commit"]["sha"])
        self.refs = {"before": (gh.repo, before), "base": (gh.repo, self.base),
                     "head": (head_repo, self.head)}
        self.commits = {self.head, self.base, before}
        self.commit_titles = {commit_sha(c["sha"]): c["commit"]["message"].split("\n")[0][:160]
                              for c in gh.pages(f"pulls/{pr['number']}/commits")}
        self.commits.update(self.commit_titles)
        self.read_commits = {}
        files = gh.pages(f"pulls/{pr['number']}/files")
        self.missing_files = max(0, pr["changed_files"] - len(files))
        self.patches = {f["filename"]: Patch.parse(f) for f in files}
        self.locations = {}
        self.changed = set()
        self.inventories = {}
        self.doc_urls = set()
        self.doc_hosts = {v.strip().lower() for v in os.getenv("REVIEW_DOC_HOSTS", "").split(",") if v.strip()}
        self.documents = {}
        self.excerpts = {}
        self.trees = {}
        self.contents = {}
        for source in ctx.sources.values():
            self.observe(source["text"])

    def observe(self, text):
        self.doc_urls.update(u.rstrip(".,;:") for u in URL.findall(text))

    def locate(self, side, path, line):
        repo, sha = self.refs[side]
        key = f"{side}:{path}:{line}"
        self.locations[key] = f"{WEB}/{repo}/blob/{sha}/{quote(path, safe='/')}#L{line}"
        return key

    def reference(self, key):
        if key in self.ctx.sources:
            return self.ctx.sources[key]["url"]
        if key.startswith("commit:") and key[7:] in self.read_commits:
            return f"{WEB}/{self.gh.repo}/commit/{key[7:]}"
        return self.locations.get(key) or self.inventories.get(key)

    def snapshot_get(self, side, path):
        repo, _ = self.refs[side]
        try:
            return self.gh.get(path, repo)
        except ApiError as error:
            if repo == self.gh.repo or error.status not in (403, 404):
                raise
            # A token scoped to the base may only see the fork's objects through the PR.
            return self.gh.get(path)

    def diff(self, path, offset, budget=9500):
        patch = self.patches[path]
        if offset < 0:
            raise ValueError("negative offset")
        result = []
        size = 0
        for index in range(offset, len(patch.rows)):
            sign, left, right, content = patch.rows[index]
            shown = content[:1500]
            row = f"{sign} {left or '-'} {right or '-'} | {shown}"
            if size + len(row) + 1 > budget:
                break
            if len(shown) != len(content):
                patch.incomplete = True
                row += " […]"
            for side, name, num in (("before", patch.old_path, left), ("head", patch.path, right)):
                if num is not None:
                    location = self.locate(side, name, num)
                    if sign != " ":
                        self.changed.add(location)
            self.observe(shown)
            patch.seen.add(index)
            result.append(row)
            size += len(row) + 1
        next_offset = offset + len(result)
        return {"path": path, "old_path": patch.old_path, "lines": "\n".join(result),
                "next_offset": next_offset if next_offset < len(patch.rows) else None}

    def initial(self):
        manifest, diffs = [], []
        budget = 68_000
        # Give source files a chance before large generated lockfiles.
        for path, patch in sorted(self.patches.items(), key=lambda item: (len(item[1].rows), item[0])):
            manifest.append([path, patch.status, len(patch.rows), patch.incomplete])
            if budget >= 2000:
                part = self.diff(path, 0, min(budget, 13_000))
                diffs.append(part)
                budget -= len(part["lines"]) + len(path) + 150
        if sum(len(m[0]) + 60 for m in manifest) > 130_000:
            raise Incomplete("Список изменённых файлов превышает окно чтения")
        commits = {sha: self.commit_titles.get(sha, "") for sha in sorted(self.commits)}
        return {"files": manifest, "diffs": diffs, "commits": commits,
                "documentation_hosts": sorted(self.doc_hosts)}

    def uncovered(self):
        result = [path for path, p in self.patches.items()
                  if p.incomplete or len(p.seen) < len(p.rows)]
        if self.missing_files:
            result.append(f"ещё {self.missing_files} файлов за лимитом GitHub")
        return result

    def paths(self, side, contains, offset):
        repo, sha = self.refs[side]
        if side not in self.trees:
            tree_sha = commit_sha(self.snapshot_get(side, f"git/commits/{sha}")["tree"]["sha"])
            tree = self.snapshot_get(side, f"git/trees/{tree_sha}?recursive=1")
            self.trees[side] = ([e["path"] for e in tree["tree"] if e["type"] == "blob"], tree["truncated"])
        paths, truncated = self.trees[side]
        matches = [p for p in paths if contains.casefold() in p.casefold()]
        result = {"paths": matches[offset:offset + 75], "matches": len(matches), "tree_truncated": truncated}
        if contains and not truncated and offset == 0 and len(matches) <= 75:
            ref = f"paths:{side}:{contains}"
            self.inventories[ref] = f"{WEB}/{repo}/tree/{sha}"
            result["reference"] = ref
        return result

    def read(self, side, path, start):
        if start < 1 or not path or any(p in ("", ".", "..") for p in path.split("/")):
            raise ValueError("invalid path or line")
        _, sha = self.refs[side]
        key = side, path
        if key not in self.contents:
            data = self.snapshot_get(side, f"contents/{quote(path, safe='/')}?ref={sha}")
            if not isinstance(data, dict) or data.get("type") != "file" or data.get("encoding") != "base64":
                return {"unavailable": "Это каталог, двоичный или слишком большой файл"}
            raw = base64.b64decode(data["content"])
            if b"\x00" in raw or len(raw) > 1_000_000:
                return {"unavailable": "Двоичный или слишком большой файл"}
            self.contents[key] = raw.decode("utf-8").split("\n")
        lines = self.contents[key]
        result = []
        size = 0
        for n in range(start, min(start + 100, len(lines) + 1)):
            line = lines[n - 1]
            shown = line[:1800] + (" […]" if len(line) > 1800 else "")
            if size + len(shown) > 9000:
                break
            self.locate(side, path, n)
            self.observe(shown)
            result.append(f"{n} | {shown}")
            size += len(shown) + 10
        return {"lines": "\n".join(result), "total_lines": len(lines)}

    def read_commit(self, sha, path):
        if sha not in self.commits:
            raise ValueError("commit outside PR")
        for page in range(1, 5):
            commit = self.gh.get(f"commits/{sha}?per_page=100&page={page}")
            files = commit.get("files", [])
            for f in files:
                if path in (f["filename"], f.get("previous_filename")) and f.get("patch"):
                    self.read_commits.setdefault(sha, set()).add(path)
                    return {"sha": sha, "message": commit["commit"]["message"][:1500], "path": path,
                            "patch": f["patch"][:9000], "truncated": len(f["patch"]) > 9000}
            if len(files) < 100:
                break
        return {"unavailable": "Патч указанного файла в этом коммите недоступен"}

    def regression(self, commit, since, path):
        history = list(self.commit_titles)
        return (path in self.read_commits.get(commit, ()) and since in history and commit in history
                and history.index(commit) > history.index(since))

    def document(self, url, contains):
        if (url not in self.doc_urls or not safe_url(url)
                or urlsplit(url).netloc.lower() not in self.doc_hosts):
            return {"unavailable": "Ссылка отсутствует в материалах или хост не настроен"}
        if url not in self.documents:
            self.documents[url] = public_document(url)
        body = self.documents[url]
        pos = body.casefold().find(contains.casefold())
        if not body or pos < 0:
            return {"unavailable": "Текст или искомый фрагмент недоступен"}
        excerpt = body[max(0, pos - 1000):pos + 6500]
        self.excerpts.setdefault(url, []).append(excerpt)
        return {"url": url, "text": excerpt}

    def tool(self, name, args):
        try:
            if name == "read_diff":
                return self.diff(args["path"], args["offset"])
            if name == "list_paths" and args["offset"] >= 0:
                return self.paths(args["side"], args["contains"], args["offset"])
            if name == "read_file":
                return self.read(args["side"], args["path"], args["start_line"])
            if name == "read_commit":
                return self.read_commit(args["sha"], args["path"])
            if name == "read_documentation":
                return self.document(args["url"], args["contains"])
        except ApiError as error:
            if error.status not in (403, 404, 409, 422):
                raise
            return {"unavailable": str(error)}
        except (KeyError, TypeError, ValueError, UnicodeError):
            pass
        return {"unavailable": "Недоступный путь, диапазон или снимок"}
