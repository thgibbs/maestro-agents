"""Deploy time: the deploy-time events the ledger keeps. Measuring deploys is the hook's
(deploy-times): which workflows a deploy runs, and where a creep is filed."""


def recorded_deploy_times(trains):
    """Per repo, the last deploy-time event."""
    recorded = {}
    for event in trains:
        if event["event"] == "deploy-time":
            recorded[event["repo"]] = event
    return recorded
