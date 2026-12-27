"""Bounded status uploads and their counts by the recorded uploader identity."""

VERSION = 48

def upload_key(prefix=""):
    return (f"{prefix}agent_id", f"coalesce({prefix}pid, -1)", f"coalesce({prefix}proc_start, '')",
            f"coalesce(json_extract({prefix}data, '$.agent.launch'), '')")


KEY = upload_key()
NEW_KEY = ", ".join(upload_key("NEW."))
OLD_KEY = ", ".join(upload_key("OLD."))

SCHEMA = (
    """CREATE TABLE q_status_upload_counts (
           agent_id TEXT NOT NULL, pid INTEGER NOT NULL, proc_start TEXT NOT NULL, launch TEXT NOT NULL,
           count INTEGER NOT NULL, PRIMARY KEY (agent_id, pid, proc_start, launch)
       ) WITHOUT ROWID""",
    "CREATE INDEX q_status_upload_process ON q_status_upload_counts (pid, proc_start) WHERE pid != -1",
    "CREATE INDEX q_status_upload_launch ON q_status_upload_counts (launch) WHERE launch != ''",
    f"CREATE INDEX q_status_upload_identity ON q_attachments ({', '.join(KEY)}, pos DESC)",
    f"""CREATE TRIGGER q_status_upload_added AFTER INSERT ON q_attachments BEGIN
           INSERT INTO q_status_upload_counts VALUES ({NEW_KEY}, 1)
           ON CONFLICT (agent_id, pid, proc_start, launch) DO UPDATE SET count = count + 1;
       END""",
    f"""CREATE TRIGGER q_status_upload_removed AFTER DELETE ON q_attachments BEGIN
           UPDATE q_status_upload_counts SET count = count - 1
            WHERE (agent_id, pid, proc_start, launch) = ({OLD_KEY});
           DELETE FROM q_status_upload_counts WHERE count = 0
             AND (agent_id, pid, proc_start, launch) = ({OLD_KEY});
       END""",
)


def backfill(conn):
    key = ", ".join(KEY)
    conn.execute(f"INSERT INTO q_status_upload_counts SELECT {key}, count(*) FROM q_attachments GROUP BY {key}")


def groups(conn, ids, processes, launches):
    found = {}
    for predicate, keys in (
        ("agent_id = ?", ((sid,) for sid in ids)),
        ("pid = ? AND proc_start = ? AND pid != -1", processes),
        ("launch = ? AND launch != ''", ((launch,) for launch in launches)),
    ):
        for key in keys:
            for agent_id, pid, start, launch, count in conn.execute(
                f"SELECT agent_id, pid, proc_start, launch, count FROM q_status_upload_counts WHERE {predicate}", key,
            ):
                found[agent_id, pid, start, launch] = count
    return found


def latest(conn, key, limit):
    predicate = " AND ".join(expr + " = ?" for expr in KEY)
    return conn.execute(
        f"SELECT pos, data FROM q_attachments INDEXED BY q_status_upload_identity WHERE {predicate} "
        "ORDER BY pos DESC LIMIT ?", (*key, limit),
    )
