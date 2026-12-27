"""Seek a board response in the same order as the full queue fold."""

VERSION = 61

REQUEST = "json_extract(data, '$.request')"
PENDING = ("json_type(data, '$.answers[#-1]') = 'object' "
           "AND json_type(data, '$.answers[#-1].outcome') IS NULL")

OUTSTANDING = "(state = 'open' OR (state = 'resolved' AND accepted_at IS NULL))"

SCHEMA = (
    "CREATE INDEX IF NOT EXISTS q_board_review_wait ON q_waits (review, added_pos) "
    f"WHERE kind = 'review' AND {OUTSTANDING}",
    f"CREATE INDEX IF NOT EXISTS q_board_item_request ON q_items ({REQUEST}, opened_pos) WHERE {REQUEST} IS NOT NULL",
    f"CREATE INDEX IF NOT EXISTS q_board_item_pending ON q_items (opened_pos) WHERE {PENDING}",
    """CREATE TABLE IF NOT EXISTS q_board_responses (
           response TEXT NOT NULL,
           opened_pos INTEGER NOT NULL,
           answer_order INTEGER NOT NULL,
           item TEXT NOT NULL REFERENCES q_items(id) ON DELETE CASCADE,
           PRIMARY KEY (response, opened_pos, answer_order)
       ) WITHOUT ROWID""",
    """CREATE TRIGGER IF NOT EXISTS q_board_response_insert AFTER INSERT ON q_items
       WHEN json_array_length(NEW.data, '$.answers') > 0 BEGIN
           INSERT INTO q_board_responses
           SELECT json_extract(a.value, '$.response'), NEW.opened_pos, a.key, NEW.id
           FROM json_each(NEW.data, '$.answers') AS a;
       END""",
    # The fold only appends answers, one per event. Returning, relaying or
    # handling an answer updates its fields in place and leaves its order intact.
    """CREATE TRIGGER IF NOT EXISTS q_board_response_append AFTER UPDATE OF data ON q_items
       WHEN json_array_length(NEW.data, '$.answers') > coalesce(json_array_length(OLD.data, '$.answers'), 0) BEGIN
           INSERT INTO q_board_responses
           VALUES (json_extract(NEW.data, '$.answers[#-1].response'), NEW.opened_pos,
                   json_array_length(NEW.data, '$.answers') - 1, NEW.id);
       END""",
)


def backfill(conn):
    conn.execute(
        "INSERT OR IGNORE INTO q_board_responses "
        "SELECT json_extract(a.value, '$.response'), i.opened_pos, a.key, i.id "
        "FROM q_items AS i CROSS JOIN json_each(i.data, '$.answers') AS a"
    )


def first_matches(reader, responses):
    return {
        response: row
        for response in responses
        if (row := reader.execute(
            "SELECT item, answer_order FROM q_board_responses WHERE response = ? "
            "ORDER BY opened_pos, answer_order LIMIT 1", (response,),
        ).fetchone()) is not None
    }
