"""Ended engagements, with the workstream each was filed under before #1621. The board reads the counts' total; the rest
stays because the database's upgrade steps and triggers made it."""


VERSION = 47

ENDED_SELECT = """
    SELECT e.id, coalesce((SELECT slug FROM filings WHERE engagement = e.id ORDER BY id DESC LIMIT 1), ''),
           e.state_at, e.num
    FROM q_engagements AS e WHERE e.state IN ('done', 'dropped')
"""

INSERT_ENDED = "INSERT INTO q_ended_placements (engagement, placement, ended_at, num) " + ENDED_SELECT

ADD_COUNT = """
    INSERT INTO q_ended_counts (placement, count) VALUES (NEW.placement, 1)
    ON CONFLICT (placement) DO UPDATE SET count = count + 1;
"""
REMOVE_COUNT = """
    UPDATE q_ended_counts SET count = count - 1 WHERE placement = OLD.placement;
    DELETE FROM q_ended_counts WHERE placement = OLD.placement AND count = 0;
"""

SCHEMA = (
    """CREATE TABLE q_ended_placements (
           engagement TEXT PRIMARY KEY REFERENCES q_engagements (id) ON DELETE CASCADE,
           placement TEXT NOT NULL, ended_at TEXT NOT NULL, num INTEGER NOT NULL
       ) WITHOUT ROWID""",
    "CREATE INDEX q_ended_by_placement ON q_ended_placements (placement, ended_at DESC, num DESC)",
    "CREATE TABLE q_ended_counts (placement TEXT PRIMARY KEY, count INTEGER NOT NULL) WITHOUT ROWID",
    "CREATE TRIGGER q_ended_count_insert AFTER INSERT ON q_ended_placements BEGIN " + ADD_COUNT + " END",
    "CREATE TRIGGER q_ended_count_delete AFTER DELETE ON q_ended_placements BEGIN " + REMOVE_COUNT + " END",
    """CREATE TRIGGER q_ended_count_refile AFTER UPDATE OF placement ON q_ended_placements
       WHEN NEW.placement != OLD.placement BEGIN """ + REMOVE_COUNT + ADD_COUNT + " END",
    """CREATE TRIGGER q_ended_engagement_insert AFTER INSERT ON q_engagements
       WHEN NEW.state IN ('done', 'dropped') BEGIN """ + INSERT_ENDED + " AND e.id = NEW.id; END",
    """CREATE TRIGGER q_ended_engagement_change AFTER UPDATE OF state, state_at ON q_engagements
       WHEN NEW.state != OLD.state OR NEW.state_at != OLD.state_at BEGIN
         DELETE FROM q_ended_placements WHERE engagement = OLD.id;
       """ + INSERT_ENDED + " AND e.id = NEW.id; END",
    """CREATE TRIGGER q_ended_filing AFTER INSERT ON filings BEGIN
         UPDATE q_ended_placements SET placement = coalesce(
           (SELECT slug FROM filings WHERE engagement = NEW.engagement ORDER BY id DESC LIMIT 1), '')
         WHERE engagement = NEW.engagement;
       END""",
)


def backfill(conn):
    conn.execute(INSERT_ENDED)
