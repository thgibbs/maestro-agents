"""Ordered claims maintained alongside the queue projections, including replay."""

VERSION = 45

# The winning spell considers every regular assignment for the uploader, even
# when the reader only wants one engagement. Eligibility is applied to the winner.
_IMPLICIT = """
    INSERT OR REPLACE INTO q_attachment_claims
    SELECT a.pos, e.id, a.id, a.pos, CASE WHEN a.under IS NULL THEN t.id ELSE a.task END, NULL
    FROM q_attachments AS a
    LEFT JOIN q_tasks AS t ON t.id = CASE WHEN a.under IS NULL THEN (
        SELECT s.task FROM q_task_agents AS s INDEXED BY q_claim_spells
        JOIN q_tasks AS regular ON regular.id = s.task
        WHERE s.agent_id = a.agent_id AND json_extract(s.data, '$.on') <= a.at
          AND (s.ended_at IS NULL OR s.ended_at >= a.at) AND regular.wait_only = 0
        ORDER BY json_extract(s.data, '$.on') DESC, s.assigned_pos DESC LIMIT 1
    ) END
    JOIN q_engagements AS e ON e.id = coalesce(a.under, t.engagement)
    WHERE a.pin_only = 0 AND e.standalone_waits = 0
"""

_EXPLICIT = """
    INSERT OR REPLACE INTO q_attachment_claims
    SELECT k.pos, k.engagement, k.attachment_id, a.pos, NULL, k.report
    FROM q_engagement_attachment_events AS k
    JOIN q_attachments AS a ON a.pos = (
        SELECT pos FROM q_attachments WHERE id = k.attachment_id ORDER BY pos LIMIT 1
    )
    WHERE k.step = 'kept'
"""


def _inside(row):
    return (f"a.agent_id = {row}.agent_id AND a.at >= json_extract({row}.data, '$.on') "
            f"AND ({row}.ended_at IS NULL OR a.at <= {row}.ended_at)")


def _update_spells(scope):
    uploads = f"a.under IS NULL AND a.pin_only = 0 AND ({scope})"
    return (
        "DELETE FROM q_attachment_claims WHERE claim_pos IN "
        f"(SELECT a.pos FROM q_attachments AS a WHERE {uploads});"
        + _IMPLICIT + f" AND {uploads};"
    )


_REGULAR_TASK = "EXISTS (SELECT 1 FROM q_tasks WHERE id = new.task AND wait_only = 0)"


def _trigger(name, timing, sql, condition=""):
    return f"CREATE TRIGGER IF NOT EXISTS {name} {timing} {condition} BEGIN {sql} END"


def _publish(row, position_source):
    # A rebuilt projection gets a new generation. Only a new queue position publishes a change.
    return ("INSERT INTO q_changes "
            f"SELECT seen.id, 'attachment_claim', {row}.engagement "
            f"FROM ({position_source}) AS seen CROSS JOIN q_projection AS p "
            "WHERE seen.id > p.last_pos AND NOT EXISTS (SELECT 1 FROM q_changes "
            f"WHERE position = seen.id AND domain = 'attachment_claim' AND entity_key = {row}.engagement);")


def publish_triggers(position_source):
    return (
        _trigger("q_claim_notify_add", "AFTER INSERT ON q_attachment_claims", _publish("new", position_source)),
        _trigger("q_claim_notify_remove", "AFTER DELETE ON q_attachment_claims", _publish("old", position_source)),
        _trigger("q_claim_notify_unkeep", "AFTER INSERT ON q_engagement_attachment_events",
                 _publish("new", position_source), "WHEN new.step = 'unkept'"),
    )


LEGACY_PUBLISH_TRIGGERS = publish_triggers("SELECT max(id) AS id FROM queue_events")
POSITION_PUBLISH_TRIGGERS = publish_triggers("SELECT value AS id FROM q_counters WHERE kind = 'position' AND scope = ''")


SCHEMA = (
    "CREATE TABLE IF NOT EXISTS q_attachment_claims (claim_pos INTEGER PRIMARY KEY, engagement TEXT NOT NULL, "
    "attachment_id TEXT NOT NULL, upload_pos INTEGER NOT NULL REFERENCES q_attachments(pos) ON DELETE CASCADE, "
    "task TEXT, report TEXT)",
    "CREATE INDEX IF NOT EXISTS q_attachment_claims_engagement ON q_attachment_claims (engagement, claim_pos)",
    "CREATE INDEX IF NOT EXISTS q_attachment_claims_id ON q_attachment_claims (attachment_id, engagement, claim_pos)",
    "CREATE INDEX IF NOT EXISTS q_attachment_claims_upload ON q_attachment_claims (upload_pos)",
    "CREATE INDEX IF NOT EXISTS q_claim_spells ON q_task_agents (agent_id, json_extract(data, '$.on') DESC, assigned_pos DESC)",
    "CREATE INDEX IF NOT EXISTS q_claim_uploads ON q_attachments (agent_id, at) WHERE under IS NULL AND pin_only = 0",
    _trigger("q_claim_new_upload", "AFTER INSERT ON q_attachments", _IMPLICIT + " AND a.pos = new.pos;"
             + _EXPLICIT + " AND k.attachment_id = new.id "
             "AND NOT EXISTS (SELECT 1 FROM q_attachments WHERE id = new.id AND pos < new.pos);"),
    _trigger("q_claim_remove_upload", "AFTER DELETE ON q_attachments",
             "DELETE FROM q_attachment_claims WHERE upload_pos = old.pos;"
             + _EXPLICIT + " AND k.attachment_id = old.id AND a.pos > old.pos;"),
    _trigger("q_claim_new_engagement", "AFTER INSERT ON q_engagements", _IMPLICIT + " AND a.under = new.id;"),
    _trigger("q_claim_engagement_removed", "AFTER DELETE ON q_engagements",
             "DELETE FROM q_attachment_claims WHERE claim_pos = upload_pos AND engagement = old.id;"),
    _trigger("q_claim_new_keep", "AFTER INSERT ON q_engagement_attachment_events",
             _EXPLICIT + " AND k.pos = new.pos;", "WHEN new.step = 'kept'"),
    _trigger("q_claim_remove_keep", "AFTER DELETE ON q_engagement_attachment_events",
             "DELETE FROM q_attachment_claims WHERE claim_pos = old.pos;", "WHEN old.step = 'kept'"),
    _trigger("q_claim_new_spell", "AFTER INSERT ON q_task_agents", _update_spells(_inside("new")), f"WHEN {_REGULAR_TASK}"),
    _trigger("q_claim_changed_spell", "AFTER UPDATE OF ended_at, data ON q_task_agents",
             _update_spells("a.agent_id = new.agent_id "
                            "AND a.at >= min(json_extract(old.data, '$.on'), json_extract(new.data, '$.on')) "
                            "AND (old.ended_at IS NULL OR new.ended_at IS NULL "
                            "OR a.at <= max(old.ended_at, new.ended_at))"),
             f"WHEN {_REGULAR_TASK} AND (new.ended_at IS NOT old.ended_at "
             "OR json_extract(new.data, '$.on') IS NOT json_extract(old.data, '$.on'))"),
    _trigger("q_claim_remove_spell", "AFTER DELETE ON q_task_agents", _update_spells(_inside("old"))),
    *LEGACY_PUBLISH_TRIGGERS,
)


def backfill(conn):
    conn.execute("DELETE FROM q_attachment_claims")
    conn.execute(_IMPLICIT)
    conn.execute(_EXPLICIT)


_NOT_UNKEPT = """NOT EXISTS (
    SELECT 1 FROM q_engagement_attachment_events AS e
    WHERE e.engagement = c.engagement AND e.attachment_id = c.attachment_id
      AND e.pos > c.claim_pos AND e.step = 'unkept'
)"""

READ = f"""
    SELECT a.data, c.task, c.report
    FROM q_attachment_claims AS c CROSS JOIN q_attachments AS a ON a.pos = c.upload_pos
    WHERE c.engagement = ? AND {_NOT_UNKEPT}
    ORDER BY c.claim_pos
"""

READ_MANY = f"""
    SELECT c.engagement, a.data, c.task, c.report
    FROM json_each(?) AS wanted CROSS JOIN q_attachment_claims AS c ON c.engagement = wanted.value
    CROSS JOIN q_attachments AS a ON a.pos = c.upload_pos WHERE {_NOT_UNKEPT}
    ORDER BY wanted.key, c.claim_pos
"""


READ_ENGAGEMENTS = f"""
    SELECT DISTINCT c.engagement FROM q_attachment_claims AS c
    WHERE c.attachment_id = ? AND {_NOT_UNKEPT}
"""
