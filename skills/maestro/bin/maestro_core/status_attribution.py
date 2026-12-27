"""Status indexes for current PR filings and assignment attribution."""

import heapq
from itertools import groupby

VERSION = 49

ON = "json_extract(a.data, '$.on')"
# A log timestamp is a UTC second. A spell starts at that second and ends
# immediately after its ending second's exact instant, as pr_task does.
WINNER = f"""
UPDATE q_status_timeline SET task = (
    SELECT task FROM (
        SELECT * FROM (
            SELECT a.task, {ON} AS assigned_at, a.assigned_pos
            FROM q_task_agents AS a INDEXED BY q_status_assignment_active
            CROSS JOIN q_tasks AS t ON t.id = a.task
            WHERE a.agent_id = q_status_timeline.agent_id AND a.active = 1
              AND {ON} <= q_status_timeline.at AND t.wait_only = 0
            ORDER BY assigned_at DESC, a.assigned_pos DESC LIMIT 1
        )
        UNION ALL
        SELECT * FROM (
            SELECT a.task, {ON} AS assigned_at, a.assigned_pos
            FROM q_task_agents AS a INDEXED BY q_status_assignment_ended
            CROSS JOIN q_tasks AS t ON t.id = a.task
            WHERE a.agent_id = q_status_timeline.agent_id AND a.active = 0 AND a.ended_at >= q_status_timeline.at
              AND (a.ended_at > q_status_timeline.at OR q_status_timeline.after_second = 0)
              AND {ON} <= q_status_timeline.at AND t.wait_only = 0
            ORDER BY assigned_at DESC, a.assigned_pos DESC LIMIT 1
        )
    ) ORDER BY assigned_at DESC, assigned_pos DESC LIMIT 1
)"""

# As in pr_engagements, choose the latest timestamp and position. The first
# link in fold traversal order still determines the ref's display order.
PR_UPSERT = """
ON CONFLICT (ref) DO UPDATE SET
    (engagement, at, pos) = (
        CASE WHEN (excluded.at, excluded.pos) > (at, pos) THEN excluded.engagement ELSE engagement END,
        max(at, excluded.at),
        CASE WHEN (excluded.at, excluded.pos) > (at, pos) THEN excluded.pos ELSE pos END
    ),
    (first_engagement, first_pos) = (
        min(first_engagement, excluded.first_engagement),
        CASE WHEN (excluded.first_engagement, excluded.first_pos) < (first_engagement, first_pos)
             THEN excluded.first_pos ELSE first_pos END
    )
"""

REGULAR = "(SELECT wait_only = 0 FROM q_tasks WHERE id = NEW.task)"
START = "json_extract(NEW.data, '$.on')"
IDENTITY_ORDER = "assigned_at, engagement_order, task_order, assigned_pos"
IDENTITY_KEYS = (("agent", "agent_id", "agent_id = ?"),
                 ("process", "pid, proc_start", "pid = ? AND proc_start = ?"),
                 ("launch", "launch", "launch = ?"))
IDENTITIES = f"""
INSERT INTO q_status_active_identities
SELECT a.assigned_pos, {ON}, e.rowid, t.rowid, a.agent_id, a.pid, a.proc_start, a.launch
FROM q_task_agents AS a JOIN q_tasks AS t ON t.id = a.task JOIN q_engagements AS e ON e.id = a.engagement
WHERE a.active = 1
"""
NEW_IDENTITY = " AND a.task = NEW.task AND a.agent_id = NEW.agent_id AND a.assigned_pos = NEW.assigned_pos"
SCHEMA = (
    """CREATE TABLE q_status_pr_filings (
        ref TEXT PRIMARY KEY, engagement TEXT NOT NULL, at TEXT NOT NULL, pos INTEGER NOT NULL,
        first_engagement INTEGER NOT NULL, first_pos INTEGER NOT NULL
    ) WITHOUT ROWID""",
    f"""CREATE TRIGGER q_status_pr_file AFTER INSERT ON q_engagement_links
        WHEN NEW.link_kind = 'pr' AND NEW.task IS NULL BEGIN
        INSERT INTO q_status_pr_filings
        SELECT NEW.ref_id, NEW.engagement, json_extract(NEW.data, '$.ts'), NEW.pos, e.rowid, NEW.pos
        FROM q_engagements AS e WHERE e.id = NEW.engagement
        {PR_UPSERT};
    END""",
    """CREATE TABLE q_status_launch_agents (launch TEXT NOT NULL, agent_id TEXT NOT NULL,
        PRIMARY KEY (launch, agent_id)) WITHOUT ROWID""",
    """CREATE TRIGGER q_status_launch_agent AFTER INSERT ON q_task_agents WHEN NEW.launch IS NOT NULL BEGIN
        INSERT INTO q_status_launch_agents VALUES (NEW.launch, NEW.agent_id) ON CONFLICT DO NOTHING;
    END""",
    """CREATE TABLE q_status_active_identities (
        assigned_pos INTEGER PRIMARY KEY, assigned_at TEXT NOT NULL, engagement_order INTEGER NOT NULL,
        task_order INTEGER NOT NULL, agent_id TEXT NOT NULL, pid INTEGER, proc_start TEXT, launch TEXT
    )""",
    *(f"CREATE INDEX q_status_identity_{key} ON q_status_active_identities ({columns}, {IDENTITY_ORDER})"
      for key, columns, _where in IDENTITY_KEYS),
    f"""CREATE TRIGGER q_status_identity_start AFTER INSERT ON q_task_agents WHEN NEW.active = 1 BEGIN
        {IDENTITIES}{NEW_IDENTITY};
    END""",
    f"""CREATE TRIGGER q_status_identity_update AFTER UPDATE OF active, pid, proc_start, launch ON q_task_agents
        WHEN OLD.active IS NOT NEW.active OR OLD.pid IS NOT NEW.pid OR OLD.proc_start IS NOT NEW.proc_start
            OR OLD.launch IS NOT NEW.launch BEGIN
        DELETE FROM q_status_active_identities WHERE assigned_pos = NEW.assigned_pos;
        {IDENTITIES}{NEW_IDENTITY};
    END""",
    """CREATE TABLE q_status_timeline (
        agent_id TEXT NOT NULL, at TEXT NOT NULL, after_second INTEGER NOT NULL, task TEXT,
        PRIMARY KEY (agent_id, at, after_second)
    ) WITHOUT ROWID""",
    "CREATE INDEX q_status_assignment_active ON q_task_agents "
    "(agent_id, json_extract(data, '$.on'), assigned_pos) WHERE active = 1",
    "CREATE INDEX q_status_assignment_ended ON q_task_agents (agent_id, ended_at) WHERE active = 0",
    f"""CREATE TRIGGER q_status_spell_start AFTER INSERT ON q_task_agents WHEN {REGULAR} BEGIN
        INSERT INTO q_status_timeline (agent_id, at, after_second)
        VALUES (NEW.agent_id, {START}, 0) ON CONFLICT DO NOTHING;
        INSERT INTO q_status_timeline (agent_id, at, after_second)
        SELECT NEW.agent_id, NEW.ended_at, 1 WHERE NEW.ended_at >= {START} ON CONFLICT DO NOTHING;
        {WINNER} WHERE agent_id = NEW.agent_id AND (at, after_second) >= ({START}, 0)
            AND (NEW.ended_at IS NULL OR (at, after_second) <= (max(NEW.ended_at, {START}), 1));
    END""",
    f"""CREATE TRIGGER q_status_spell_end AFTER UPDATE OF ended_at ON q_task_agents
        WHEN OLD.ended_at IS NOT NEW.ended_at AND {REGULAR} BEGIN
        INSERT INTO q_status_timeline (agent_id, at, after_second)
        SELECT NEW.agent_id, NEW.ended_at, 1 WHERE NEW.ended_at >= {START} ON CONFLICT DO NOTHING;
        {WINNER} WHERE agent_id = NEW.agent_id AND (at, after_second) >= (
            CASE WHEN OLD.ended_at IS NULL AND NEW.ended_at IS NOT NULL
                 THEN max(NEW.ended_at, {START}) ELSE {START} END,
            CASE WHEN OLD.ended_at IS NULL AND NEW.ended_at >= {START} THEN 1 ELSE 0 END
        );
    END""",
)


TABLES = tuple(statement.split()[2] for statement in SCHEMA if statement.startswith("CREATE TABLE "))


def _timeline_rows(conn):
    """Sweep the boundaries once. A later start wins, then the later log position at the same start."""
    events = conn.execute(f"""
        SELECT a.agent_id, {ON} AS at, 0 AS after_second, a.assigned_pos,
               CASE WHEN a.active = 1 OR a.ended_at >= {ON} THEN a.task END AS task,
               a.active
        FROM q_task_agents AS a JOIN q_tasks AS t ON t.id = a.task
        WHERE t.wait_only = 0
        UNION ALL
        SELECT a.agent_id, a.ended_at, 1, a.assigned_pos, NULL, a.active
        FROM q_task_agents AS a JOIN q_tasks AS t ON t.id = a.task
        WHERE t.wait_only = 0 AND a.ended_at >= {ON}
        ORDER BY agent_id, at, after_second, assigned_pos
    """)
    for agent_id, agent_events in groupby(events, key=lambda row: row[0]):
        latest, active, order = [], set(), 0
        for (at, after_second), boundary in groupby(agent_events, key=lambda row: (row[1], row[2])):
            for _agent, _at, _after, pos, task, still_active in boundary:
                if task is not None:
                    order += 1
                    active.add(pos)
                    heapq.heappush(latest, (-order, pos, task))
                elif after_second and not still_active:
                    active.discard(pos)
            while latest and latest[0][1] not in active:
                heapq.heappop(latest)
            yield agent_id, at, after_second, latest[0][2] if latest else None


def backfill(conn):
    conn.execute(f"""
        INSERT INTO q_status_pr_filings
        SELECT l.ref_id, l.engagement, json_extract(l.data, '$.ts'), l.pos, e.rowid, l.pos
        FROM q_engagement_links AS l JOIN q_engagements AS e ON e.id = l.engagement
        WHERE l.link_kind = 'pr' AND l.task IS NULL
        {PR_UPSERT}
    """)
    conn.execute("INSERT OR IGNORE INTO q_status_launch_agents SELECT launch, agent_id FROM q_task_agents "
                 "WHERE launch IS NOT NULL")
    conn.execute(IDENTITIES)
    conn.executemany("INSERT INTO q_status_timeline VALUES (?, ?, ?, ?)", _timeline_rows(conn))


def filed_prs(reader):
    return dict(reader.execute("SELECT ref, engagement FROM q_status_pr_filings ORDER BY first_engagement, first_pos"))


def assignment_at(reader, agent_id, timestamp, after_second):
    row = reader.execute(
        "SELECT task FROM q_status_timeline WHERE agent_id = ? AND (at, after_second) <= (?, ?) "
        "ORDER BY at DESC, after_second DESC LIMIT 1", (agent_id, timestamp, after_second),
    ).fetchone()
    return row[0] if row else None
