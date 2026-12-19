# Moves an older database from number ids to random text ids
# Runs at every startup, and does nothing once the database is up to date

from sqlalchemy import text

from database import base
from model import ID_LENGTHS, new_id


def upgrade_ids(engine):
    # One transaction: if any step fails, the database stays exactly as it was
    with engine.begin() as conn:
        number_columns = set(conn.execute(text(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND data_type IN ('integer', 'bigint')"
        )).tuples())
        old_tables = [table for table in ID_LENGTHS if (table, "id") in number_columns]
        if not old_tables:
            return

        # Give up with an error instead of hanging if something else is using the tables
        conn.execute(text("SET LOCAL lock_timeout = '30s'"))
        _make_new_ids(conn, old_tables)

        # The links between tables must come off while both sides change
        links = conn.execute(text(
            "SELECT conrelid::regclass::text AS table_name, conname, pg_get_constraintdef(oid) AS definition "
            "FROM pg_constraint WHERE contype = 'f' AND connamespace = current_schema()::regnamespace"
        )).all()
        for link in links:
            conn.execute(text(f'ALTER TABLE {link.table_name} DROP CONSTRAINT "{link.conname}"'))

        for table in base.metadata.sorted_tables:
            if table.name in old_tables:
                # The old 1, 2, 3... counter is no longer used
                conn.execute(text(f"ALTER TABLE {table.name} ALTER COLUMN id DROP DEFAULT"))
                conn.execute(text(f"DROP SEQUENCE IF EXISTS {table.name}_id_seq"))
                _replace_ids(conn, table.c.id, table.name)
            for column in table.columns:
                for foreign_key in column.foreign_keys:
                    if (table.name, column.name) in number_columns:
                        _replace_ids(conn, column, foreign_key.column.table.name)

        # Putting the links back makes Postgres check that every record still has its owner
        for link in links:
            conn.execute(text(f'ALTER TABLE {link.table_name} ADD CONSTRAINT "{link.conname}" {link.definition}'))

        _save_changes(conn)


def _make_new_ids(conn, tables):
    conn.execute(text("CREATE TEMP TABLE id_map (table_name TEXT, old_id TEXT, new_id TEXT) ON COMMIT DROP"))
    for table in tables:
        used = set()
        changes = []
        for old_id in conn.execute(text(f"SELECT id FROM {table}")).scalars():
            fresh_id = new_id(table)
            while fresh_id in used:
                fresh_id = new_id(table)
            used.add(fresh_id)
            changes.append({"table_name": table, "old_id": str(old_id), "new_id": fresh_id})
        if changes:
            conn.execute(text("INSERT INTO id_map VALUES (:table_name, :old_id, :new_id)"), changes)


def _replace_ids(conn, column, source):
    table = column.table.name
    conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {column.name} TYPE TEXT"))
    conn.execute(text(
        f"UPDATE {table} SET {column.name} = id_map.new_id FROM id_map "
        f"WHERE id_map.table_name = :source AND {table}.{column.name} = id_map.old_id"
    ), {"source": source})
    conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {column.name} TYPE VARCHAR({column.type.length})"))


def _save_changes(conn):
    # Keep a record of old -> new, e.g. to look up the scan id on an old pdf
    conn.execute(text(
        "CREATE TABLE IF NOT EXISTS id_changes "
        "(table_name TEXT, old_id TEXT, new_id TEXT, changed_at TIMESTAMPTZ DEFAULT now())"
    ))
    # An earlier version of this upgrade stored them as numbers
    conn.execute(text("ALTER TABLE id_changes ALTER COLUMN old_id TYPE TEXT, ALTER COLUMN new_id TYPE TEXT"))
    count = conn.execute(text("INSERT INTO id_changes (table_name, old_id, new_id) SELECT * FROM id_map")).rowcount
    print(f"Replaced {count} old ids")
