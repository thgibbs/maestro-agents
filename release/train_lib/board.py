"""The board: the text table `train board` prints and the static HTML board."""

import html
from datetime import datetime, timezone

from .common import SERVICE_REPOS, minutes_label, parse_ts, short_sha
from .ledger import BOARD_ORDER, BOARD_WIDTH, MAX_COLUMN, MIN_NOTE, is_finished


def waits_on(record, items, aliases):
    """The record's after entries not yet deployed, or merged where nothing deploys (is_finished);
    unknown ones get a '?'. A dropped dep is still shown."""
    pending = []
    after = record.get("after") or []
    if not isinstance(after, list):
        return pending
    for dep in after:
        dep_key = aliases.get(dep, dep)
        dep_record = items.get(dep_key)
        if dep_record is None:
            pending.append(f"{dep}?")
        elif dep_record.get("state") != "deployed" and not (dep_record.get("state") == "merged"
                                                             and is_finished(dep_record, dep_key)):
            pending.append(dep)
    return pending


def board_items(items, aliases, show_all):
    """Folded records to display, sorted, each with waits_on filled in."""
    rows = []
    for record in items.values():
        if not show_all and is_finished(record, record["item"]):
            continue
        row = dict(record)
        row["waits_on"] = waits_on(record, items, aliases)
        rows.append(row)

    def rank(row):
        state = row.get("state")
        return BOARD_ORDER.index(state) if state in BOARD_ORDER else len(BOARD_ORDER)

    rows.sort(key=lambda row: (rank(row), row["last_ts"]))
    return rows


def format_age(ts, now):
    try:
        then = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return "?"
    return duration_label(max(0, int((now - then).total_seconds())))


def duration_label(seconds):
    if not isinstance(seconds, int):
        return "?"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def clip(text, width):
    text = " ".join(str(text).split())
    if len(text) <= width:
        return text
    if width <= 1:
        return text[:width]
    return text[: width - 1] + "~"


def stacked_base(row):
    """Non-main base branch of an open PR row, or None."""
    if not isinstance(row, dict) or row.get("github") != "open":
        return None
    base = row.get("base_ref")
    return base if isinstance(base, str) and base and base != "main" else None


def stacked_bases(facts):
    """Map canonical item key -> base_ref for open PRs targeting a non-main branch."""
    if not isinstance(facts, dict):
        return {}
    out = {}
    for row in facts.get("items") or []:
        base = stacked_base(row)
        if base and row.get("item"):
            out[row["item"]] = base
    return out


_UNSET = object()


def render_train_footer(facts, active_wave=_UNSET):
    """Plain-word 1-line summary of the active train or hold below `train board`, or None.

    When `active_wave` is supplied explicitly (including None), it is treated as
    authoritative over cached `facts["active_train"]` and any cached
    `train active: ...` hold_reasons so an abandoned wave never lingers.
    """
    explicit_active = active_wave is not _UNSET
    active = active_wave if explicit_active else (facts.get("active_train") if isinstance(facts, dict) else None)
    if isinstance(active, dict):
        wave = active.get("wave")
        status = active.get("status")
        if status == "failed":
            repo = active.get("failed_repo")
            where = f" in {repo}" if isinstance(repo, str) and repo else ""
            return f"train: wave {wave} failed{where} (waiting on rerun or Abandon); approved PRs wait until it clears"
        held = active.get("held")
        if isinstance(held, dict):
            parts = []
            reason = held.get("reason")
            if isinstance(reason, str) and reason.strip():
                parts.append(reason.strip())
            wait_until = held.get("wait_until")
            if isinstance(wait_until, str) and wait_until.strip():
                until_text = wait_until.strip()
                if not any(until_text in p for p in parts):
                    parts.append(f"until {until_text}")
            if active.get("clean") is False:
                parts.append("unclean pin")
            detail = "; ".join(parts) if parts else "held"
            return f"train: wave {wave} held ({detail})"
        if active.get("clean") is False:
            open_items = " ".join(str(item) for item in (active.get("open") or []) if item)
            who = f" for {open_items}" if open_items else ""
            return f"train: wave {wave} held (unclean pin{who}; fix pin or Retry pin)"
        if isinstance(status, str) and status:
            open_items = " ".join(str(item) for item in (active.get("open") or []) if item)
            detail = f" ({open_items})" if open_items else ""
            return f"train: wave {wave} {status}{detail}"
    if not isinstance(facts, dict):
        return None
    holds = [
        reason for reason in (facts.get("hold_reasons") or [])
        if isinstance(reason, str)
        and reason
        and reason != "nothing ready"
        and not (explicit_active and reason.startswith("train active:"))
    ]
    if holds:
        return "train: held (" + "; ".join(holds) + ")"
    return None


def render_table(rows, now, stacked=None, facts=None, approvals=None):
    headers = ("ITEM", "STATE", "SESSION", "WAITS ON", "ETA", "AGE", "NOTE")
    stacked = stacked or {}
    fact_items = {}
    excluded = {}
    if isinstance(facts, dict):
        for entry in facts.get("items") or []:
            if isinstance(entry, dict) and entry.get("item"):
                fact_items[entry["item"]] = entry
        for entry in facts.get("excluded") or []:
            if isinstance(entry, dict) and entry.get("item") and entry.get("reason"):
                excluded[entry["item"]] = str(entry["reason"])

    def row_note(row):
        base = stacked.get(row["item"])
        note = row.get("note") or ""
        if base:
            prefix = f"base is {base}, not main"
            return f"{prefix}; {note}" if note else prefix
        return note

    def row_cues(row):
        if row.get("state") != "ready" or not isinstance(facts, dict):
            return []
        cues = []
        item = row["item"]
        live_head = (fact_items.get(item) or {}).get("head_oid")
        if isinstance(live_head, str) and live_head:
            if isinstance(approvals, dict):
                if item in approvals:
                    approved_head = approvals[item]
                    if isinstance(approved_head, str) and approved_head and approved_head != live_head:
                        cues.append(f"head moved to {short_sha(live_head)} (stays approved)")
                else:
                    recorded_head = row.get("head")
                    if isinstance(recorded_head, str) and recorded_head and recorded_head != live_head:
                        cues.append(f"head moved to {short_sha(live_head)} (not approved; waiting for Approve)")
            else:
                recorded_head = row.get("head")
                if isinstance(recorded_head, str) and recorded_head and recorded_head != live_head:
                    cues.append(f"head moved to {short_sha(live_head)} (recorded at {short_sha(recorded_head)})")
        reason = excluded.get(item)
        if reason:
            base = stacked.get(item)
            if not (base and reason == f"targets {base}, not main"):
                cues.append(f"excluded: {reason}")
        return cues

    cells = [
        [
            row["item"],
            row.get("state", ""),
            row.get("session", ""),
            ",".join(row["waits_on"]),
            row.get("eta", ""),
            format_age(row["last_ts"], now),
            row_note(row),
        ]
        for row in rows
    ]
    widths = []
    for column, header in enumerate(headers[:-1]):
        widest = max([len(header)] + [len(" ".join(str(r[column]).split())) for r in cells])
        widths.append(min(widest, MAX_COLUMN.get(header, widest)))
    used = sum(widths) + 2 * (len(widths))
    widths.append(max(MIN_NOTE, BOARD_WIDTH - used))
    lines = []
    header_parts = [clip(value, width).ljust(width) for value, width in zip(list(headers), widths)]
    lines.append("  ".join(header_parts).rstrip())
    for row, values in zip(rows, cells):
        parts = [clip(value, width).ljust(width) for value, width in zip(values, widths)]
        lines.append("  ".join(parts).rstrip())
        cues = row_cues(row)
        if cues:
            lines.append("  " + "; ".join(cues))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HTML board (`train board --html`): static, no scripts, at most 256 KiB.

HTML_MAX_BYTES = 256 * 1024
# Tiers of (note clip, list cap, item-row cap), tried in order until the page fits.
HTML_TIERS = ((400, 200, 500), (200, 100, 300), (100, 50, 200), (40, 20, 100), (0, 10, 50))
HTML_STYLE = """
:root { color-scheme: light dark; --fg: #1f2328; --bg: #ffffff; --muted: #59636e;
  --line: #d1d9e0; --head: #f6f8fa; --bad: #cf222e; --badbg: #ffebe9; --warn: #9a6700;
  --link: #0969da; }
@media (prefers-color-scheme: dark) {
  :root { --fg: #e6edf3; --bg: #0d1117; --muted: #9198a1; --line: #3d444d; --head: #151b23;
    --bad: #ff7b72; --badbg: #3c1618; --warn: #d29922; --link: #4493f8; } }
body { font: 13px/1.4 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; color: var(--fg);
  background: var(--bg); margin: 12px; }
h1 { font-size: 16px; margin: 0 0 4px; } h2 { font-size: 14px; margin: 16px 0 6px; }
.meta, .muted { color: var(--muted); }
table { border-collapse: collapse; width: 100%; }
th, td { border-bottom: 1px solid var(--line); padding: 3px 6px; text-align: left; vertical-align: top; }
th { background: var(--head); font-weight: 600; }
td.note { word-break: break-word; }
a { color: var(--link); text-decoration: none; }
.mismatch { color: var(--bad); background: var(--badbg); font-weight: 600; }
.flag { color: var(--warn); font-weight: 600; }
.error { color: var(--bad); }
code { font: 12px ui-monospace, SFMono-Regular, Menlo, monospace; }
ul { margin: 4px 0; padding-left: 20px; }
"""


def esc(value):
    return html.escape("" if value is None else str(value), quote=True)


def clip_text(value, limit):
    text = " ".join(str(value).split()) if value is not None else ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "~" if limit > 0 else ""


def link(text, url):
    if isinstance(url, str) and url.startswith("https://github.com/"):
        return f'<a href="{esc(url)}">{esc(text)}</a>'
    return esc(text)


def capped(entries, cap):
    entries = list(entries)
    return entries[:cap], max(0, len(entries) - cap)


def more_line(hidden):
    return f'<p class="muted">{hidden} more not shown</p>' if hidden else ""


def render_html(facts, note_clip, list_cap, row_cap):
    now = parse_ts(facts.get("as_of")) or datetime.now(timezone.utc)
    out = ["<!doctype html><html><head><meta charset=\"utf-8\">",
           "<title>Release train</title><style>", HTML_STYLE, "</style></head><body>",
           "<h1>Release train</h1>"]
    source = "GitHub + ledger" if facts.get("source") == "github" else "ledger only (no GitHub facts)"
    out.append(f'<p class="meta">as of {esc(facts.get("as_of"))} · {esc(source)} · '
               f'GitHub calls {esc(facts.get("github_calls", 0))} · ready {esc(facts.get("ready_count", 0))}'
               "</p>")
    errors, hidden = capped(facts.get("errors") or [], list_cap)
    for error in errors:
        out.append(f'<p class="error">error: {esc(clip_text(error, max(note_clip, 120)))}</p>')
    out.append(more_line(hidden))

    out.append("<h2>Items</h2>")
    rows, hidden = capped(facts.get("items") or [], row_cap)
    if rows:
        out.append("<table><tr><th>ITEM</th><th>STATE</th><th>GITHUB</th><th>SESSION</th>"
                   "<th>WAITS ON</th><th>ETA</th><th>AGE</th><th>NOTE</th><th>NV</th></tr>")
        for row in rows:
            github = row.get("github") or ""
            github_cell = (f'<td class="mismatch" title="ledger {esc(row.get("state"))}">{esc(github)}</td>'
                           if row.get("mismatch") else f"<td>{esc(github)}</td>")
            eta = clip_text(row.get("eta"), 40)
            if eta:
                eta_age = format_age(row.get("eta_ts"), now) if row.get("eta_ts") else "?"
                eta += f" ({eta_age})"
            no_verify = '<span class="flag">no-verify</span>' if row.get("no_verify") else ""
            base = stacked_base(row)
            note_text = clip_text(row.get("note"), note_clip)
            if base:
                base_flag = f'<span class="flag">base is {esc(clip_text(base, 80))}, not main</span>'
                note_html = f"{base_flag} · {esc(note_text)}" if note_text else base_flag
            else:
                note_html = esc(note_text)
            out.append(
                "<tr>"
                f"<td>{link(row.get('item'), row.get('url'))}</td>"
                f"<td>{esc(row.get('state'))}</td>"
                f"{github_cell}"
                f"<td>{esc(clip_text(row.get('session'), 40))}</td>"
                f"<td>{esc(', '.join(row.get('waits_on') or []))}</td>"
                f"<td>{esc(eta)}</td>"
                f"<td>{esc(format_age(row.get('last_ts'), now))}</td>"
                f'<td class="note">{note_html}</td>'
                f"<td>{no_verify}</td>"
                "</tr>")
        out.append("</table>")
    else:
        out.append('<p class="muted">no items</p>')
    out.append(more_line(hidden))

    mismatches = facts.get("mismatches") or []
    if mismatches:
        out.append("<h2>Mismatches (shown, never written)</h2><ul>")
        shown, hidden = capped(mismatches, list_cap)
        for m in shown:
            out.append(f"<li>{esc(m.get('item'))}: ledger {esc(m.get('ledger'))}, "
                       f"GitHub {esc(m.get('github'))}</li>")
        out.append("</ul>" + more_line(hidden))

    production = facts.get("production") or {}
    if production:
        out.append("<h2>Production vs main</h2><table><tr><th>REPO</th><th>PROD</th><th>MAIN</th>"
                   "<th>AHEAD</th><th>MINE</th><th>RIDERS</th></tr>")
        for repo, prod in production.items():
            if prod.get("in_sync"):
                ahead = "in sync"
            elif prod.get("ahead_by") is None:
                ahead = "?"
            else:
                ahead = f"{prod['ahead_by']}{' (truncated)' if prod.get('truncated') else ''}"
            if prod.get("status") == "diverged":
                ahead += f" · diverged: production is {prod.get('behind_by')} commits off main"
            if prod.get("deploying"):
                ahead += f" · deploying {short_sha(prod.get('deploying_sha'))}"
            mine, mine_hidden = capped(prod.get("mine") or [], list_cap)
            riders, riders_hidden = capped(prod.get("riders") or [], list_cap)
            mine_cell = ", ".join(esc(m.get("item")) for m in mine)
            mine_cell += f" +{mine_hidden}" if mine_hidden else ""
            rider_cell = "<br>".join(
                f"{link(r.get('item'), r.get('url'))} {esc(r.get('author') or '?')}: "
                f"{esc(clip_text(r.get('title'), max(note_clip, 40)))}" for r in riders)
            rider_cell += f"<br>+{riders_hidden} more" if riders_hidden else ""
            loose, loose_hidden = capped(prod.get("unattributed") or [], list_cap)
            if loose:
                rider_cell += (f"{'<br>' if rider_cell else ''}"
                               f"{len(prod.get('unattributed'))} unattributed commit(s) would ship:")
                rider_cell += "".join(
                    f"<br><code>{esc(short_sha(c.get('sha')))}</code> {esc(c.get('author') or '?')}: "
                    f"{esc(clip_text(c.get('message'), max(note_clip, 40)))}" for c in loose)
                rider_cell += f"<br>+{loose_hidden} more" if loose_hidden else ""
            out.append(f"<tr><td>{esc(repo)}</td><td><code>{esc(short_sha(prod.get('prod_sha')))}</code></td>"
                       f"<td><code>{esc(short_sha(prod.get('main_sha')))}</code></td><td>{esc(ahead)}</td>"
                       f"<td>{mine_cell}</td><td>{rider_cell}</td></tr>")
        out.append("</table>")

    out.append("<h2>Wave plan</h2>")
    holds, hidden = capped(facts.get("hold_reasons") or [], list_cap)
    if facts.get("proposable"):
        out.append("<p>Proposable.</p>")
    elif holds:
        out.append('<p class="error">Hold:</p><ul>')
        for reason in holds:
            out.append(f"<li>{esc(clip_text(reason, max(note_clip, 120)))}</li>")
        out.append("</ul>" + more_line(hidden))
    checking = facts.get("checking")
    if checking:
        items = checking.get("items") or ([checking["item"]] if checking.get("item") else [])
        label = ", ".join(items)
        noun = "their merge" if len(items) > 1 else "its merge"
        out.append(f"<p>Checking {esc(label)} before {noun}, since {esc(checking.get('since'))}.</p>")
    waves = facts.get("waves") or []
    if waves:
        out.append("<ul>")
        for wave in waves[:list_cap]:
            line = f"wave {esc(wave.get('wave'))}: {esc(' '.join(wave.get('items') or []))}"
            line += f" · deploy {esc(', '.join(wave.get('repos') or []) or 'none')}"
            if wave.get("merge_only"):
                line += f" · merge-only {esc(' '.join(wave['merge_only']))}"
            also = {repo: prs for repo, prs in (wave.get("also_ships") or {}).items() if prs}
            if also:
                line += " · also ships " + esc("; ".join(f"{r}: {' '.join(p)}" for r, p in also.items()))
            out.append(f"<li>{line}</li>")
        out.append("</ul>")
    else:
        out.append('<p class="muted">no waves</p>')
    excluded, hidden = capped(facts.get("excluded") or [], list_cap)
    if excluded:
        out.append("<p>Excluded:</p><ul>")
        for entry in excluded:
            out.append(f"<li>{esc(entry.get('item'))}: {esc(entry.get('reason'))}</li>")
        out.append("</ul>" + more_line(hidden))

    untracked, hidden = capped(facts.get("untracked") or [], list_cap)
    if untracked:
        out.append("<h2>Untracked open PRs</h2><ul>")
        for entry in untracked:
            flags = " draft" if entry.get("is_draft") else ""
            flags += " no-verify" if entry.get("no_verify") else ""
            out.append(f"<li>{link(entry.get('item'), entry.get('url'))} "
                       f"{esc(clip_text(entry.get('title'), max(note_clip, 40)))}"
                       f'<span class="flag">{esc(flags)}</span></li>')
        out.append("</ul>" + more_line(hidden))

    out.extend(render_failures_html(facts.get("failures"), note_clip, list_cap))
    out.extend(render_deploy_time_html(facts.get("deploy_time"), note_clip))

    out.append("<h2>Latest proposal</h2>")
    proposal = facts.get("proposal")
    if proposal:
        out.append(f"<p>{esc(proposal.get('ts'))} ({esc(duration_label(proposal.get('age_seconds')))} ago): "
                   f"{esc(' '.join(proposal.get('items') or []) or 'no items')}</p>")
        if proposal.get("note"):
            out.append(f'<p class="note">{esc(clip_text(proposal["note"], max(note_clip, 80)))}</p>')
    else:
        out.append('<p class="muted">none</p>')
    out.append("</body></html>\n")
    return "".join(out)


def would_html(text, limit):
    """A planned action, with its leading 'would' in bold: not carried out yet."""
    text = clip_text(text, limit)
    if text.startswith("would "):
        return f"<strong>would</strong> {esc(text[len('would '):])}"
    return esc(text)


def render_failures_html(failures, note_clip, list_cap):
    if not isinstance(failures, dict):
        return []
    out = ["<h2>Failures</h2>"]
    if failures.get("skipped"):
        return out + [f'<p class="muted">skipped: {esc(failures["skipped"])}</p>']
    counts = failures.get("counts") or {}
    out.append(f'<p class="meta">{esc(failures.get("runs_considered", 0))} runs considered since '
               f'{esc(failures.get("window_start"))} · flaky {esc(counts.get("flaky", 0))} · legit '
               f'{esc(counts.get("legit", 0))} · unclassified {esc(counts.get("unclassified", 0))}</p>')
    runs, hidden = capped(failures.get("runs") or [], list_cap)
    if not runs:
        return out + ['<p class="muted">no red runs</p>']
    limit = max(note_clip, 160)
    out.append("<table><tr><th>RUN</th><th>CLASS</th><th>TEST</th><th>PLANNED</th></tr>")
    for run in runs:
        label = f"{run.get('repo')} {run.get('workflow')} {run.get('run_id')}"
        if (run.get("attempt") or 1) > 1 or "/attempts/" in str(run.get("url")):
            label += f" attempt {run.get('attempt')}"
        tests = run.get("tests") or []
        if tests:
            test = esc(clip_text(tests[0].get("test"), max(note_clip, 80)))
            more = (run.get("tests_total") or len(tests)) - 1
            test += f' <span class="muted">+{more} more</span>' if more > 0 else ""
        else:
            test = f'<span class="muted">{esc(clip_text((run.get("errors") or ["no test found"])[0], 120))}</span>'
        cls = esc(run.get("classification"))
        cls += ' <span class="flag">new</span>' if run.get("new") else ""
        cls += f'<br><span class="muted">{esc(clip_text(run.get("reason"), 120))}</span>'
        plans = "<br>".join(would_html(p.get("text") or "", limit) for p in run.get("planned") or [])
        out.append(f"<tr><td>{link(label, run.get('url'))}<br><code>{esc(short_sha(run.get('sha')))}</code></td>"
                   f"<td>{cls}</td><td>{test}</td><td class=\"note\">{plans}</td></tr>")
    out.append("</table>")
    out.append(more_line(hidden))
    return out


def render_deploy_time_html(section, note_clip):
    if not isinstance(section, dict):
        return []
    out = ["<h2>Deploy time</h2>"]
    if section.get("skipped"):
        return out + [f'<p class="muted">skipped: {esc(section["skipped"])}</p>']
    out.append("<table><tr><th>REPO</th><th>LAST 5</th><th>PRIOR 20</th><th>DEPLOYS</th><th>TARGET</th>"
               "<th>STATE</th><th>PLANNED</th></tr>")
    for repo in SERVICE_REPOS:
        entry = section.get(repo)
        if not isinstance(entry, dict):
            continue
        target = entry.get("target_minutes")
        state = esc(entry.get("state"))
        state += ' <span class="flag">new</span>' if entry.get("new") else ""
        plans = "<br>".join(would_html(p.get("text") or "", max(note_clip, 160))
                            for p in entry.get("planned") or [])
        out.append(f"<tr><td>{esc(repo)}</td><td>{esc(minutes_label(entry.get('last5_median')))}</td>"
                   f"<td>{esc(minutes_label(entry.get('prior20_median')))}</td><td>{esc(entry.get('count'))}</td>"
                   f"<td>{esc(f'{target} min' if target else 'none')}</td><td>{state}</td>"
                   f"<td class=\"note\">{plans}</td></tr>")
    out.append("</table>")
    return out


def render_board_html(facts):
    """The first tier that fits in HTML_MAX_BYTES of UTF-8. Never byte-slices."""
    for note_clip, list_cap, row_cap in HTML_TIERS:
        page = render_html(facts, note_clip, list_cap, row_cap)
        if len(page.encode("utf-8")) <= HTML_MAX_BYTES:
            return page
    note_clip, list_cap, row_cap = HTML_TIERS[-1]
    while row_cap > 0:
        row_cap //= 2
        page = render_html(facts, note_clip, list_cap, row_cap)
        if len(page.encode("utf-8")) <= HTML_MAX_BYTES:
            return page
    return ("<!doctype html><html><head><meta charset=\"utf-8\"><title>Release train</title></head>"
            "<body><p>The board is too large to render; use train board.</p></body></html>\n")
