"""Current filings and the index for missing engagement warnings."""

VERSION = 50

SCHEMA = (
    """CREATE TABLE q_status_current_filing (
           engagement TEXT PRIMARY KEY, filing_id INTEGER NOT NULL, slug TEXT,
           initiatives TEXT NOT NULL, missing INTEGER NOT NULL
       ) WITHOUT ROWID""",
    "CREATE INDEX q_status_initiative_filing ON q_status_current_filing (engagement) "
    "WHERE json_array_length(initiatives) > 0",
    "CREATE INDEX q_status_missing_filing ON q_status_current_filing (engagement) WHERE missing = 1",
    """CREATE TRIGGER q_status_filing_added AFTER INSERT ON filings BEGIN
           INSERT INTO q_status_current_filing
           VALUES (NEW.engagement, NEW.id, NEW.slug, NEW.initiatives,
                   NOT EXISTS (SELECT 1 FROM q_engagements WHERE id = NEW.engagement))
           ON CONFLICT (engagement) DO UPDATE
             SET filing_id = excluded.filing_id, slug = excluded.slug, initiatives = excluded.initiatives,
                 missing = excluded.missing
           WHERE excluded.filing_id > q_status_current_filing.filing_id;
       END""",
    """CREATE TRIGGER q_status_filing_engagement_added AFTER INSERT ON q_engagements BEGIN
           UPDATE q_status_current_filing SET missing = 0 WHERE engagement = NEW.id AND missing = 1;
       END""",
    """CREATE TRIGGER q_status_filing_engagement_removed AFTER DELETE ON q_engagements BEGIN
           UPDATE q_status_current_filing SET missing = 1 WHERE engagement = OLD.id;
       END""",
)


def backfill(conn):
    conn.execute(
        "INSERT INTO q_status_current_filing "
        "SELECT f.engagement, f.id, f.slug, f.initiatives, e.id IS NULL FROM filings AS f "
        "LEFT JOIN q_engagements AS e ON e.id = f.engagement "
        "WHERE f.id IN (SELECT max(id) FROM filings GROUP BY engagement)"
    )
