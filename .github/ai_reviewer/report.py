import base64
import copy
import hashlib
import html
import json
import re
import zlib

from agent import CHECKS, CODE_BLOCKERS, DEPENDENCIES, GATES, OTHER
from github import REPORT_MARK, WEB
from source import safe_url
from transport import Incomplete


STATE = re.compile(r"\n<!-- ai-pr-review-state (z1:)?([A-Za-z0-9+/=]+) -->$")
LABELS = {"checked": "Проверено", "defect": "Дефект", "unknown": "Не проверено",
          "not_applicable": "Неприменимо"}
CHECK_FOR = {
    "status_mapping": "statuses", "wrong_amount": "money", "wrong_units": "money",
    "duplicate_action": "operations", "retry_or_dedup": "operations", "cancellation": "operations",
    "wrong_record": "operations", "pii_leak": "privacy", "flag_or_config": "flags",
    "scope_expansion": "scope", "companion_contract": "companions", "deploy_order": "rollout",
    "never_in_production": "rollout", "deploy_as_switch": "rollout", "migration_order": "migrations",
    **{k: k for k in DEPENDENCIES},
}


def plain(value, limit=650):
    value = " ".join(str(value).split())
    if len(value) > limit:
        value = value[:limit - 1] + "…"
    value = html.escape(value, quote=False).replace("@", "@\u200b")
    return re.sub(r"([\\`*_\[\]()|~])", r"\\\1", value)


def link(label, url):
    return f"[{plain(label)}]({url})"


def load_state(comment):
    if not comment:
        return {}
    match = STATE.search(comment["body"])
    if not match:
        raise ValueError("Не удалось прочитать историю предыдущего отчёта")
    raw = base64.b64decode(match[2], validate=True)
    if match[1]:
        decoder = zlib.decompressobj()
        try:
            raw = decoder.decompress(raw, 1_000_000)
        except zlib.error as error:
            raise ValueError("Повреждена история отчёта") from error
        if not decoder.eof:
            raise ValueError("Неполная или слишком большая история отчёта")
    records = json.loads(raw)
    if not isinstance(records, dict):
        raise ValueError("Некорректная история предыдущего отчёта")
    return records


def blocker(record):
    return record["category"] in CODE_BLOCKERS | GATES


def existing_discussion(finding, snapshot):
    existing = snapshot.ctx.sources.get(finding["duplicate_of"], {})
    if existing.get("kind") in ("inline", "discussion", "review", "ticket_discussion", "check_run"):
        return finding["duplicate_of"]
    title = finding["title"].strip().casefold()
    for key, source in snapshot.ctx.sources.items():
        if source["kind"] not in {"inline", "discussion", "review"}:
            continue
        if source["kind"] == "inline" and source.get("path") != finding["path"]:
            continue
        if len(title) >= 12 and title in source["text"].casefold():
            return key
    return None


def finding_problem(f, snap):
    category = f["category"]
    if category not in CODE_BLOCKERS | OTHER:
        return "Категория отсутствует в списке правил."
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", f["key"]):
        return "Ключ должен соответствовать [a-z0-9][a-z0-9_-]{0,79}."
    location = f"{f['side']}:{f['path']}:{f['line']}"
    if location not in snap.changed:
        return "Координата отсутствует среди прочитанных изменённых строк. Сверь сторону и номер с патчем."
    expected, actual, proof = (f[k].strip() for k in ("expected", "actual", "proof"))
    if not all((f["title"].strip(), expected, actual, proof)) or expected.casefold() == actual.casefold():
        return "Нужны заголовок, конкретное доказательство и различающиеся ожидаемый и фактический результаты."
    kind = f["proof_kind"]
    if kind == "commit" and proof not in snap.read_commits:
        return "Для доказательства коммитом нужен полный SHA прочитанного через read_commit патча."
    if kind == "documentation":
        excerpt = " ".join(f["quote"].split())
        if (not safe_url(proof) or len(excerpt) < 8
                or not any(excerpt in " ".join(text.split()) for text in snap.excerpts.get(proof, []))):
            return "URL и дословная цитата не подтверждены чтением внешней документации."
    if kind not in {"commit", "documentation", "input"}:
        return "Неизвестный тип доказательства."
    if (category == "test_gap" and f["corroboration"] not in snap.locations
            and f["corroboration"] not in snap.inventories):
        return "Для пробела в тестах нужна прочитанная строка теста или ссылка на полный поиск файлов тестов."
    if category == "never_in_production":
        source = snap.ctx.sources.get(f["corroboration"], {})
        quote = " ".join(f["quote"].split())
        if len(quote) < 8 or quote not in " ".join(source.get("text", "").split()):
            return "Для вывода о продакшене нужна точная цитата из прочитанного свидетельства."
    if category == "pii_leak" and not (f["field"].strip() and f["destination"].strip()):
        return "Для утечки нужны название поля и путь до получателя."
    return ""


def code_finding(f, snap):
    if finding_problem(f, snap):
        return None
    category, key = f["category"], f["key"]
    location = f"{f['side']}:{f['path']}:{f['line']}"
    expected, actual, proof = (f[k].strip() for k in ("expected", "actual", "proof"))
    if f["proof_kind"] == "commit":
        evidence = link("подтверждающий коммит " + proof[:8], f"{WEB}/{snap.gh.repo}/commit/{proof}")
    elif f["proof_kind"] == "documentation":
        evidence = link("документация внешней стороны", proof)
    else:
        evidence = "Вход или шаги — " + plain(proof)
    corroboration = snap.reference(f["corroboration"])
    where = link(f"{f['path']}:{f['line']}", snap.locations[location])
    parts = [where, evidence + ".", "Ожидалось — " + plain(expected) + ".",
             "Фактически — " + plain(actual) + "."]
    if category == "pii_leak":
        parts.append("Поле и путь утечки — " + plain(f["field"]) + " → " + plain(f["destination"]) + ".")
    if corroboration:
        parts.append(link("Дополнительное основание", corroboration))
    identity = hashlib.sha256(f"{category}\0{f['path']}\0{key}".encode()).hexdigest()[:20]
    example = hashlib.sha256(f"{proof}\0{expected}\0{actual}".casefold().encode()).hexdigest()[:16]
    return {"id": identity, "key": key, "category": category, "severity": f["severity"],
            "title": f["title"].strip()[:220], "path": f["path"], "line": f["line"], "side": f["side"],
            "example": example, "detail": " ".join(parts), "status": "open", "sha": snap.head}


def close(record, status, reason, url, head):
    record.update(status=status, reason=reason[:460], resolution_url=url, resolved_sha=head)


def gate(records, name, present, title, detail, snap, source="pr"):
    previous = records.get(name)
    if present:
        url = snap.ctx.sources["pr"]["url"]
        commit = f"{WEB}/{snap.gh.repo}/commit/{snap.head}"
        records[name] = {"id": name, "key": name, "category": name, "title": title,
                         "detail": f"{plain(detail)} {link('Материалы PR', url)} · {link(snap.head[:8], commit)}",
                         "status": "open", "sha": snap.head}
    elif present is False and previous and previous["status"] == "open":
        close(previous, "fixed", detail, snap.reference(source) or snap.ctx.sources["pr"]["url"], snap.head)


def reconcile(analysis, snap, previous):
    records = copy.deepcopy(previous)
    rejected = 0
    fresh = set()
    for index, f in enumerate(analysis["findings"]):
        discussion = existing_discussion(f, snap)
        source = snap.ctx.sources.get(discussion, {})
        if discussion and (source.get("resolved") or f["category"] not in CODE_BLOCKERS):
            continue
        record = None if index in analysis.get("unconfirmed_findings", {}) else code_finding(f, snap)
        if record is None:
            rejected += 1
            continue
        ident = record["id"]
        prior = records.get(ident)
        if prior is None:
            prior = next((r for r in records.values() if r["category"] == record["category"]
                          and r.get("path") == record["path"] and r.get("line") == record["line"]
                          and (r["title"] == record["title"] or r.get("example") == record["example"])), None)
        if prior:
            if prior["status"] != "open" and not (f["proof_kind"] == "commit" and
                    snap.regression(f["proof"], prior.get("resolved_sha"), record["path"])):
                continue
            ident = record["id"] = prior["id"]
            record["key"] = prior["key"]
        if discussion:
            record["discussion"] = discussion
            where = link(f"{record['path']}:{record['line']}",
                         snap.reference(f"{record['side']}:{record['path']}:{record['line']}"))
            record["detail"] = where + " · " + link("Доказательства в открытом обсуждении", source["url"])
        records[ident] = record
        fresh.add(ident)
    for update in analysis["history"]:
        ident = update["id"]
        if ident in fresh or ident in GATES or ident not in previous:
            continue
        ref = snap.reference(update["reference"])
        can_close = records[ident]["status"] == "open" and update["status"] in ("fixed", "withdrawn")
        can_correct = records[ident]["status"] in ("fixed", "resolved") and update["status"] == "withdrawn"
        if (can_close or can_correct) and update["reason"].strip() and ref:
            close(records[ident], update["status"], update["reason"], ref, snap.head)
    for record in records.values():
        thread = snap.ctx.sources.get(record.get("discussion"), {})
        if record["status"] == "open" and thread.get("resolved"):
            close(record, "resolved", "Участники закрыли обсуждение.", thread["url"], snap.head)

    ctx = snap.ctx
    ticket_source = next((k for k, s in ctx.sources.items() if s["kind"] == "ticket"), "pr")
    gate(records, "missing_ticket", not ctx.tickets, "У PR отсутствует ссылка на тикет",
         "В описании, обсуждении и связях GitHub нет ссылки на задачу."
         if not ctx.tickets else "К PR привязана задача.", snap, ticket_source)
    stage = analysis["staging"]
    stage_source = ctx.sources.get(stage["reference"], {})
    stage_status = stage["status"]
    if stage_status == "present":
        quote = " ".join(stage["quote"].split())
        if (stage_source.get("kind") not in ("pr", "discussion", "inline", "review", "ticket",
                                             "ticket_discussion", "check_run") or not quote
                or quote not in " ".join(stage_source["text"].split())):
            stage_status = "unknown"
    if stage_status == "absent" and ctx.limitations:
        stage_status = "unknown"
    missing = {"absent": True, "present": False, "unknown": None}[stage_status]
    gate(records, "missing_staging_evidence", missing, "Нет доказательства проверки на тестовой среде",
         stage["detail"] or "В материалах PR и задачи отсутствует результат стендового прогона.",
         snap, stage["reference"])
    for update in analysis["history"]:
        ident = update["id"]
        if (ident in GATES and ident in previous and previous[ident]["status"] == "open"
                and records[ident]["status"] == "fixed" and update["status"] == "withdrawn"
                and update["reason"].strip() and snap.reference(update["reference"])):
            close(records[ident], "withdrawn", update["reason"], snap.reference(update["reference"]), snap.head)

    partial = list(ctx.limitations.values())
    uncovered = snap.uncovered()
    if uncovered:
        partial.append(f"Неполный diff ({len(uncovered)}) — " + ", ".join(uncovered[:8]))
    if rejected:
        partial.append(f"Не удалось подтвердить координаты или доказательства для {rejected} выводов.")
    rows = []
    checks = {**CHECKS, **(DEPENDENCIES if analysis["dependency_only"] else {})}
    confirmed = {CHECK_FOR[r["category"]]: r for r in records.values()
                 if r["status"] == "open" and r["sha"] == snap.head and r["category"] in CHECK_FOR}
    for key, label in checks.items():
        check = analysis["checks"][key]
        status, reference = check["status"], snap.reference(check["reference"])
        if key in confirmed:
            r = confirmed[key]
            ref = snap.reference(f"{r['side']}:{r['path']}:{r['line']}")
            rows.append((label, LABELS["defect"], link(f"{r['path']}:{r['line']}", ref) if ref else "См. замечание выше."))
            continue
        if status == "defect" or (status == "checked" and (not reference or not check["detail"].strip())):
            status = "unknown"
        if (uncovered or key in ctx.limitations) and status == "checked":
            status = "unknown"
        if key in ctx.limitations and status == "not_applicable":
            status = "unknown"
        detail = plain(check["detail"]) if status == check["status"] else "Недостаточно проверенных данных."
        if reference and status != "not_applicable":
            detail += " " + link("Основание", reference)
        rows.append((label, LABELS[status], detail))
    rows.append(("Тикет", "Есть ссылка" if ctx.tickets else "Отсутствует",
                 ", ".join(link(f"Задача {i}", u) for i, u in enumerate(ctx.tickets, 1))))
    stage_detail = plain(stage["detail"]) if stage_status == stage["status"] else "Источник не подтверждён."
    if stage_status == "present":
        stage_detail += " " + link("Результат", stage_source["url"])
    rows.append(("Тестовая среда", {"present": "Подтверждено", "absent": "Отсутствует",
                                    "unknown": "Не проверено"}[stage_status], stage_detail))
    if any(row[1] == LABELS["unknown"] for row in rows) and not partial:
        partial.append("Для части требований недостаточно доказательств. Они отмечены в таблице.")
    return records, rows, partial


def render(head, records, rows, gaps, base, model=None):
    opened = sorted((r for r in records.values() if r["status"] == "open"),
                    key=lambda r: (not blocker(r), r["title"]))
    blocked = sum(blocker(r) for r in opened)
    lines = [REPORT_MARK, "## AI-ревью", "", f"Коммит `{head[:12]}` · целевая ветка на `{base[:12]}`."]
    if model:
        lines.append("Модель OpenAI — " + plain(model, 120) + ".")
    if gaps:
        lines.extend(["", "**Проверка выполнена частично.**", "", *["- " + plain(g) for g in gaps[:12]]])
    if blocked:
        lines.append(f"\nОткрытых блокеров — **{blocked}**.")
    elif rows and not gaps:
        lines.append("\nПо доступным доказательствам оснований запрашивать изменения нет.")
    if opened:
        lines.extend(["", "### Замечания", ""])
        for r in opened:
            severity = "Blocker" if blocker(r) else ("Nit" if r.get("severity") == "Nit" else "Minor")
            decision = "блокирует merge" if blocker(r) else "не блокирует merge"
            lines.append(f"- **{severity} · {decision}.** {plain(r['title'])}. {r['detail']}")
            if r["sha"] != head:
                lines.append(f"  Последнее подтверждение в `{r['sha'][:12]}`. На текущем коммите не перепроверено.")
    if rows:
        lines.extend(["", "### Проверенные требования", "", "| Требование | Результат | Основание |",
                      "| --- | --- | --- |"])
        for label, status, detail in rows:
            if status != LABELS["not_applicable"]:
                lines.append(f"| {label} | {status} | {detail or '—'} |")
        skipped = [(label, detail) for label, status, detail in rows if status == LABELS["not_applicable"]]
        if skipped:
            lines.extend(["", f"<details><summary>Неприменимые проверки ({len(skipped)})</summary>", ""])
            lines.extend(f"- {label}. {detail}" for label, detail in skipped)
            lines.extend(["", "</details>"])
    resolved = [r for r in records.values() if r["status"] in ("fixed", "withdrawn", "resolved")]
    if resolved:
        lines.extend(["", "### Исправления и отзывы", ""])
        for r in resolved:
            status = {"withdrawn": "Отозвано как ошибочное", "fixed": "Исправлено",
                      "resolved": "Обсуждение закрыто"}[r["status"]]
            lines.append(f"- **{status}.** {plain(r['title'])}. {plain(r['reason'])} "
                         + link("Основание", r["resolution_url"]))
    data = json.dumps(records, ensure_ascii=False, separators=(",", ":")).encode()
    lines.extend(["", "<!-- ai-pr-review-state z1:" + base64.b64encode(zlib.compress(data)).decode() + " -->"])
    body = "\n".join(lines)
    if len(body) > 65_000:
        raise Incomplete("Отчёт превышает ограничение размера комментария GitHub")
    return body
