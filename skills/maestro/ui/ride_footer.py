"""Fixed receipt text for one owner page send."""

import re

import photos

TITLE = "Maestro ride-along (information)"
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
REPO = re.compile(r"[A-Za-z0-9_-]{1,80}")
SHA = re.compile(r"[0-9a-f]{40}")
PIN = re.compile(r"[A-Za-z0-9_-]{1,80}")


def fact(event):
    if not isinstance(event, dict) or not STAMP.fullmatch(str(event.get("at"))):
        return None
    kind = event.get("kind")
    details = event.get("details")
    details = details if isinstance(details, dict) else {}
    if kind in ("write_approved", "write_rejected", "write_started"):
        write = event.get("write_id")
        if type(write) is not int or write < 1:
            return None
        subject = f"production write {write}"
        words = {
            "write_approved": "Owner approved it. Start not confirmed yet.",
            "write_rejected": "Owner rejected it. Nothing ran.",
            "write_started": {"succeeded": "Finished successfully after starting.",
                              "failed": "Failed after starting.", "unknown": "Started, but its outcome is unknown."
                              }.get(event.get("write_state"), "Started after owner approval."),
        }[kind]
    elif kind in ("deploy_requested", "live_update"):
        repos = details.get("repos")
        if not isinstance(repos, list) or not repos or any(not REPO.fullmatch(str(repo)) for repo in repos):
            return None
        shas = details.get("shas")
        shas = shas if isinstance(shas, dict) else {}
        subject = ", ".join(repo + (f" @{shas[repo][:8]}" if SHA.fullmatch(str(shas.get(repo))) else "") for repo in repos)
        words = "Owner requested a deploy." if kind == "deploy_requested" else "Owner requested a live-checkout update."
    elif kind in ("deploy_now", "deploy_overridden", "wave_abandoned"):
        wave, pin = details.get("wave"), details.get("pin")
        if type(wave) is not int or wave < 0 or (kind != "wave_abandoned" and not PIN.fullmatch(str(pin))):
            return None
        subject = f"wave {wave}" + (f" / pin {pin}" if kind != "wave_abandoned" else "")
        words = {"deploy_now": "Owner chose Deploy now.", "deploy_overridden": "Owner overrode the deploy hold.",
                 "wave_abandoned": "Owner abandoned the wave."}[kind]
    else:
        return None
    at = event["at"]
    return f"{at[:10]} {at[11:16]} UTC · {subject} — {words}"


def attach(text, events, used, limit):
    words, _ = photos.split(text)
    suffix = text[len(words):].lstrip("\n")
    lines, ids = [], []
    for event in events:
        line = fact(event)
        ident = event.get("id") if line else None
        if not isinstance(ident, str) or not ident or ident in used or ident in ids:
            continue
        candidate = "\n".join(filter(None, (words, TITLE, *lines, line, suffix)))
        if len(candidate) > limit:
            break
        lines.append(line)
        ids.append(ident)
    if not ids:
        return text, ()
    return "\n".join(filter(None, (words, TITLE, *lines, suffix))), tuple(ids)
