"""Index a current filing by each of its initiative slugs."""

VERSION = 51

ADD_MEMBERS = """
    INSERT OR IGNORE INTO q_initiative_members (slug, engagement)
    SELECT member.value, NEW.engagement FROM json_each(NEW.initiatives) AS member;
"""

SCHEMA = (
    """CREATE TABLE q_initiative_members (
           slug TEXT NOT NULL, engagement TEXT NOT NULL,
           PRIMARY KEY (slug, engagement)
       ) WITHOUT ROWID""",
    "CREATE INDEX q_initiative_member_engagement ON q_initiative_members (engagement)",
    "CREATE INDEX q_initiative_regular_task ON q_tasks (engagement) WHERE wait_only = 0",
    "CREATE TRIGGER q_initiative_filing_added AFTER INSERT ON q_status_current_filing BEGIN " + ADD_MEMBERS + " END",
    """CREATE TRIGGER q_initiative_filing_changed AFTER UPDATE OF initiatives ON q_status_current_filing
       WHEN OLD.initiatives != NEW.initiatives BEGIN
           DELETE FROM q_initiative_members WHERE engagement = OLD.engagement;
    """ + ADD_MEMBERS + " END",
)


def backfill(conn):
    conn.execute(
        "INSERT OR IGNORE INTO q_initiative_members "
        "SELECT member.value, f.engagement FROM q_status_current_filing AS f "
        "CROSS JOIN json_each(f.initiatives) AS member WHERE json_array_length(f.initiatives) > 0"
    )
