# Moves an older database to the random ids: 10 digits for users, 12 for everything else
# Runs at every startup, and does nothing once the database is up to date

from sqlalchemy import BigInteger, text

from database import base
from model import ID_DIGITS, new_id


def upgrade_ids(engine):
    # One transaction: if any step fails, the database stays exactly as it was
    with engine.begin() as conn:
        # Give up with an error instead of hanging if something else is using the tables
        conn.execute(text("SET LOCAL lock_timeout = '30s'"))
        _widen_columns(conn)
        _renumber_old_ids(conn)


def _widen_columns(conn):
    # The old integer columns stop at about 2.1 billion
    old_columns = set(conn.execute(text(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND data_type = 'integer'"
    )).tuples())

    for table in base.metadata.sorted_tables:
        for column in table.columns:
            if isinstance(column.type, BigInteger) and (table.name, column.name) in old_columns:
                conn.execute(text(f"ALTER TABLE {table.name} ALTER COLUMN {column.name} TYPE BIGINT"))


def _renumber_old_ids(conn):
    changes = []
    for table, digits in ID_DIGITS.items():
        used = set(conn.execute(text(f"SELECT id FROM {table}")).scalars())
        for old_id in sorted(i for i in used if i < 10 ** (digits - 1)):
            fresh_id = new_id(digits)
            while fresh_id in used:
                fresh_id = new_id(digits)
            used.add(fresh_id)
            changes.append({"table_name": table, "old_id": old_id, "new_id": fresh_id})

    if not changes:
        return

    conn.execute(text("CREATE TEMP TABLE id_map (table_name TEXT, old_id BIGINT, new_id BIGINT) ON COMMIT DROP"))
    conn.execute(text("INSERT INTO id_map VALUES (:table_name, :old_id, :new_id)"), changes)

    # The links between tables must come off while both sides change
    links = conn.execute(text(
        "SELECT conrelid::regclass::text AS table_name, conname, pg_get_constraintdef(oid) AS definition "
        "FROM pg_constraint WHERE contype = 'f' AND connamespace = current_schema()::regnamespace"
    )).all()
    for link in links:
        conn.execute(text(f'ALTER TABLE {link.table_name} DROP CONSTRAINT "{link.conname}"'))

    for table in base.metadata.sorted_tables:
        if table.name in ID_DIGITS:
            _replace_ids(conn, table.name, "id", table.name)
        for column in table.columns:
            for foreign_key in column.foreign_keys:
                _replace_ids(conn, table.name, column.name, foreign_key.column.table.name)

    # Putting the links back makes Postgres check that every record still has its owner
    for link in links:
        conn.execute(text(f'ALTER TABLE {link.table_name} ADD CONSTRAINT "{link.conname}" {link.definition}'))

    # Keep a record of old -> new, e.g. to look up the scan id on an old pdf
    conn.execute(text(
        "CREATE TABLE IF NOT EXISTS id_changes "
        "(table_name TEXT, old_id BIGINT, new_id BIGINT, changed_at TIMESTAMPTZ DEFAULT now())"
    ))
    conn.execute(text("INSERT INTO id_changes (table_name, old_id, new_id) SELECT * FROM id_map"))
    print(f"Renumbered {len(changes)} old ids")


def _replace_ids(conn, table, column, source):
    conn.execute(text(
        f"UPDATE {table} SET {column} = id_map.new_id FROM id_map "
        f"WHERE id_map.table_name = :source AND {table}.{column} = id_map.old_id"
    ), {"source": source})
