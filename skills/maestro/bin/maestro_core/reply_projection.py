"""Assignment interval and ordered identity reads for windowed chat."""

import heapq
from itertools import groupby

ON = "json_extract(a.data, '$.on')"
IDENTITY_KEYS = (
    ("q_reply_identity_agent", "agent_id", "agent_id = ?"),
    ("q_reply_identity_process", "pid, proc_start", "pid = ? AND proc_start = ?"),
    ("q_reply_identity_launch", "launch", "launch = ?"),
)
IDENTITY_ORDER = "assigned_at, engagement_order, task_order, assigned_pos"
BOARD_TASKS = "(wait_only = 0 OR state NOT IN ('done','dropped'))"

# A log timestamp is a UTC second. A spell starts at that second and ends
# immediately after its ending second's exact instant, as pr_task does.
WINNER = f"""
UPDATE q_reply_timeline SET task = (
    SELECT task FROM (
        SELECT * FROM (
            SELECT a.task, {ON} AS assigned_at, a.assigned_pos
            FROM q_task_agents AS a INDEXED BY q_reply_assignment_active
            CROSS JOIN q_tasks AS t ON t.id = a.task
            WHERE a.agent_id = q_reply_timeline.agent_id AND a.active = 1
              AND {ON} <= q_reply_timeline.at AND t.wait_only = 0
            ORDER BY assigned_at DESC, a.assigned_pos DESC LIMIT 1
        )
        UNION ALL
        SELECT * FROM (
            SELECT a.task, {ON} AS assigned_at, a.assigned_pos
            FROM q_task_agents AS a INDEXED BY q_reply_assignment_ended
            CROSS JOIN q_tasks AS t ON t.id = a.task
            WHERE a.agent_id = q_reply_timeline.agent_id AND a.active = 0 AND a.ended_at >= q_reply_timeline.at
              AND (a.ended_at > q_reply_timeline.at OR q_reply_timeline.after_second = 0)
              AND {ON} <= q_reply_timeline.at AND t.wait_only = 0
            ORDER BY assigned_at DESC, a.assigned_pos DESC LIMIT 1
        )
    ) ORDER BY assigned_at DESC, assigned_pos DESC LIMIT 1
)"""

IDENTITIES = f"""
INSERT INTO q_reply_identities
SELECT a.assigned_pos, {ON}, e.rowid, t.rowid, a.agent_id, a.pid, a.proc_start, a.launch
FROM q_task_agents AS a
JOIN q_engagements AS e ON e.id = a.engagement
JOIN q_tasks AS t ON t.id = a.task
WHERE a.active = 1"""

BOUNDARIES = f"""
INSERT INTO q_reply_timeline (agent_id, at, after_second)
SELECT a.agent_id, {ON}, 0
FROM q_task_agents AS a JOIN q_tasks AS t ON t.id = a.task
WHERE t.wait_only = 0"""

ENDS = f"""
INSERT INTO q_reply_timeline (agent_id, at, after_second)
SELECT a.agent_id, a.ended_at, 1
FROM q_task_agents AS a JOIN q_tasks AS t ON t.id = a.task
WHERE t.wait_only = 0 AND a.ended_at >= {ON}"""

# Keep the existing writer floor. Older compatible writers maintain the same
# q_task_agents rows, so SQLite updates the two derived tables in their write.
START_SUFFIX = "WHERE agent_id = NEW.agent_id AND (at, after_second) >= (json_extract(NEW.data, '$.on'), 0)"
END_SUFFIX = ("""WHERE agent_id = NEW.agent_id
    AND (at, after_second) >= (
        CASE WHEN OLD.ended_at IS NULL AND NEW.ended_at IS NOT NULL
             THEN max(NEW.ended_at, json_extract(NEW.data, '$.on'))
             ELSE json_extract(NEW.data, '$.on') END,
        CASE WHEN OLD.ended_at IS NULL AND NEW.ended_at >= json_extract(NEW.data, '$.on') THEN 1 ELSE 0 END
    )""")
NEW_SPELL = " AND a.task = NEW.task AND a.agent_id = NEW.agent_id AND a.assigned_pos = NEW.assigned_pos"
KEEP_BOUNDARY = " ON CONFLICT (agent_id, at, after_second) DO NOTHING"

SCHEMA = (
    "CREATE TABLE q_reply_timeline (agent_id TEXT NOT NULL, at TEXT NOT NULL, after_second INTEGER NOT NULL, "
    "task TEXT, PRIMARY KEY (agent_id, at, after_second)) WITHOUT ROWID",
    "CREATE TABLE q_reply_identities (assigned_pos INTEGER PRIMARY KEY, assigned_at TEXT NOT NULL, "
    "engagement_order INTEGER NOT NULL, task_order INTEGER NOT NULL, agent_id TEXT NOT NULL, "
    "pid INTEGER, proc_start TEXT, launch TEXT)",
    "CREATE INDEX q_reply_assignment_active ON q_task_agents "
    "(agent_id, json_extract(data, '$.on'), assigned_pos) WHERE active = 1",
    "CREATE INDEX q_reply_assignment_ended ON q_task_agents (agent_id, ended_at) WHERE active = 0",
    *(f"CREATE INDEX {name} ON q_reply_identities ({columns}, {IDENTITY_ORDER})"
      for name, columns, _predicate in IDENTITY_KEYS),
    "CREATE INDEX q_reply_board_tasks ON q_tasks (engagement, num) WHERE " + BOARD_TASKS,
    f"""CREATE TRIGGER q_reply_spell_insert AFTER INSERT ON q_task_agents BEGIN
        {IDENTITIES}{NEW_SPELL};
        {BOUNDARIES}{NEW_SPELL}{KEEP_BOUNDARY};
        {ENDS}{NEW_SPELL}{KEEP_BOUNDARY};
        {WINNER} {START_SUFFIX} AND (SELECT wait_only = 0 FROM q_tasks WHERE id = NEW.task);
    END""",
    f"""CREATE TRIGGER q_reply_spell_end AFTER UPDATE OF ended_at ON q_task_agents
    WHEN OLD.ended_at IS NOT NEW.ended_at BEGIN
        DELETE FROM q_reply_identities WHERE assigned_pos = NEW.assigned_pos;
        {IDENTITIES}{NEW_SPELL};
        {ENDS}{NEW_SPELL}{KEEP_BOUNDARY};
        {WINNER} {END_SUFFIX} AND (SELECT wait_only = 0 FROM q_tasks WHERE id = NEW.task);
    END""",
)
TABLES = tuple(statement.split()[2] for statement in SCHEMA if statement.startswith("CREATE TABLE "))


def timeline_rows(conn):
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
    conn.execute(IDENTITIES)
    conn.executemany("INSERT INTO q_reply_timeline VALUES (?, ?, ?, ?)", timeline_rows(conn))
