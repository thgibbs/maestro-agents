"""Shared stats report read operation for CLI and page adapters."""


def stats_report_data(
    sources,
    *,
    days=7,
    since=None,
    until=None,
    all_time=False,
    runtime_filter=None,
    role_filter=None,
    provider_filter=None,
    model_filter=None,
    memo=False,
    check_deadline=None,
):
    """Build `stats --json` report without mutating process-wide queue caches when memo=False."""
    kwargs = {
        "days": days,
        "since": since,
        "until": until,
        "all_time": all_time,
        "runtime_filter": runtime_filter,
        "role_filter": role_filter,
        "provider_filter": provider_filter,
        "model_filter": model_filter,
        "memo": memo,
    }
    if check_deadline is not None:
        kwargs["check_deadline"] = check_deadline
    return sources.stats_report(**kwargs)
