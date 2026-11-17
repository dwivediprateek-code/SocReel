#!/usr/bin/env python3
"""Export the SQLite database as PostgreSQL COPY files.

This is the safe, non-destructive first stage of INF-001. It does not change
the live SQLite database and does not switch server.py to PostgreSQL.

Usage:
    python3 migrate_to_postgres.py --source data.sqlite --out /tmp/socreeel-pg

Then, from /tmp/socreeel-pg, apply with psql:
    psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f schema.sql
    psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f load.sql
    psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f verify.sql
"""

import argparse
import csv
import json
import shutil
import sqlite3
from collections import Counter, OrderedDict
from pathlib import Path

# Parent rows before child rows, so foreign keys validate during COPY.
TABLE_ORDER = [
    "user",
    "workspace",
    "workspace_member",
    "campaign",
    "connection",
    "pending_login",
    "post",
    "post_variant",
    "post_approval",
    "post_clip",
    "post_subtitle",
    "brand_profile",
    "delivery",
    "delivery_attempt",
    "media_file",
    "metric_snapshot",
    "metric_point",
    "post_stat",
    "app_state",
    "hashtag_set",
    "comment_reply",
    "comment_like",
    "comment_hold",
    "email_verification",
    "session",
    "password_reset",
    "account_event",
    "audit_log",
    "job",
    "schema_migrations",
]

IDENTITY_TABLES = [
    "user",
    "workspace",
    "workspace_member",
    "campaign",
    "connection",
    "post",
    "post_variant",
    "post_approval",
    "post_clip",
    "post_subtitle",
    "brand_profile",
    "delivery",
    "delivery_attempt",
    "metric_point",
    "post_stat",
    "hashtag_set",
    "comment_reply",
    "comment_like",
    "email_verification",
    "session",
    "password_reset",
    "account_event",
    "audit_log",
    "job",
]

TIMESTAMP_COLUMNS = {
    "user": {"email_verified_at", "created_at", "updated_at", "disabled_at", "deletion_requested_at"},
    "workspace": {"created_at", "updated_at"},
    "workspace_member": {"created_at", "updated_at"},
    "connection": {"user_token_expires_at", "updated_at", "next_refresh_at"},
    "pending_login": {"user_token_expires_at", "created_at"},
    "post": {"publish_at", "created_at", "updated_at", "lease_until"},
    "post_variant": {"created_at", "updated_at"},
    "post_approval": {"created_at"},
    "post_clip": {"created_at"},
    "post_subtitle": {"created_at"},
    "brand_profile": {"created_at", "updated_at"},
    "campaign": {"created_at", "updated_at"},
    "delivery": {"updated_at", "next_attempt_at"},
    "delivery_attempt": {"created_at", "updated_at"},
    "metric_snapshot": {"fetched_at"},
    "metric_point": {"fetched_at"},
    "post_stat": {"posted_at", "fetched_at"},
    "hashtag_set": {"created_at"},
    "comment_reply": {"created_at"},
    "comment_like": {"created_at"},
    "comment_hold": {"created_at"},
    "email_verification": {"expires_at", "used_at", "created_at"},
    "session": {"created_at", "expires_at", "last_seen_at", "revoked_at"},
    "password_reset": {"expires_at", "used_at", "created_at"},
    "account_event": {"created_at"},
    "audit_log": {"created_at"},
    "schema_migrations": {"applied_at"},
    "job": {"run_at", "lease_until", "created_at", "updated_at", "completed_at"},
    "media_file": {"created_at"},
}

BOOLEAN_COLUMNS = {
    "connection": {"active"},
    "post": {"ask_comment"},
}


def quote(identifier):
    return '"' + str(identifier).replace('"', '""') + '"'


def rows(path, table):
    connection = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        columns = [row["name"] for row in connection.execute(f"PRAGMA table_info({quote(table)})")]
        values = connection.execute(f"SELECT * FROM {quote(table)}").fetchall()
        return columns, values
    finally:
        connection.close()


def cell(table, column, value, compat=False):
    if value is None:
        return r"\N"
    if column in BOOLEAN_COLUMNS.get(table, set()):
        if compat:
            return 1 if int(value) else 0
        return "t" if int(value) else "f"
    if not compat and column in TIMESTAMP_COLUMNS.get(table, set()) and str(value).strip() == "":
        return r"\N"
    return value


def write_csv(path, table, columns, values, compat=False):
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(columns)
        for row in values:
            writer.writerow([cell(table, column, row[column], compat) for column in columns])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", default="data.sqlite")
    parser.add_argument("--out", default="/tmp/socreeel-postgres")
    parser.add_argument("--schema", default=str(Path(__file__).with_name("postgres_schema.sql")))
    parser.add_argument(
        "--compat", action="store_true",
        help="Use the SQLite-compatible TEXT/INTEGER schema for a staging runtime.",
    )
    args = parser.parse_args()

    source = Path(args.source)
    out = Path(args.out)
    if not source.is_file():
        raise SystemExit(f"Source database not found: {source}")
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    schema_path = Path(args.schema)
    if args.compat and schema_path.name == "postgres_schema.sql":
        schema_path = schema_path.with_name("postgres_schema_compat.sql")
    shutil.copy2(schema_path, out / "schema.sql")

    source_connection = sqlite3.connect(f"file:{source.resolve()}?mode=ro", uri=True)
    try:
        present_tables = {
            row[0] for row in source_connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        source_connection.close()

    counts = {}
    columns_by_table = {}
    workspace_counts = {}
    delivery_counts = {}
    schema_versions = []

    for table in TABLE_ORDER:
        if table not in present_tables:
            counts[table] = 0
            continue
        columns, values = rows(source, table)
        columns_by_table[table] = columns
        counts[table] = len(values)
        write_csv(out / f"{table}.csv", table, columns, values, compat=args.compat)
        if table == "post":
            counter = Counter(int(row["workspace_id"] or 1) for row in values)
            workspace_counts = dict(sorted(counter.items()))
        if table == "delivery":
            counter = Counter((row["network"], row["status"]) for row in values)
            delivery_counts = {f"{network}:{status}": count for (network, status), count in sorted(counter.items())}
        if table == "schema_migrations":
            schema_versions = sorted(int(row["version"]) for row in values)

    load = [
        r"\set ON_ERROR_STOP on",
        "BEGIN;",
    ]
    for table in TABLE_ORDER:
        if table not in columns_by_table:
            continue
        columns = columns_by_table[table]
        load.append(
            f"\\copy {quote(table)} ({', '.join(quote(column) for column in columns)}) "
            f"FROM '{table}.csv' WITH (FORMAT csv, HEADER true, NULL '\\N')"
        )
    load.append("COMMIT;")
    for table in IDENTITY_TABLES:
        load.append(
            f"SELECT setval(pg_get_serial_sequence('{quote(table)}', 'id'), "
            f"COALESCE((SELECT MAX(id) FROM {quote(table)}), 1), "
            f"(SELECT COUNT(*) > 0 FROM {quote(table)}));"
        )
    (out / "load.sql").write_text("\n".join(load) + "\n", encoding="utf-8")

    checks = [
        r"\set ON_ERROR_STOP on",
        r"\echo Verifying SocReel PostgreSQL migration...",
        "DO $$",
        "DECLARE n bigint;",
        "BEGIN",
    ]
    for table in TABLE_ORDER:
        checks.append(
            f"  SELECT COUNT(*) INTO n FROM {quote(table)}; "
            f"IF n <> {counts[table]} THEN RAISE EXCEPTION 'count mismatch {table}: % (expected {counts[table]})', n; END IF;"
        )
    for table, column, parent in [
        ("post", "account_id", "connection"),
        ("delivery", "post_id", "post"),
        ("media_file", "account_id", "connection"),
        ("metric_snapshot", "id", "connection"),
        ("metric_point", "account_id", "connection"),
        ("post_stat", "account_id", "connection"),
        ("hashtag_set", "account_id", "connection"),
        ("comment_hold", "account_id", "connection"),
        ("workspace_member", "workspace_id", "workspace"),
        ("workspace_member", "user_id", '"user"'),
        ("session", "user_id", '"user"'),
    ]:
        checks.append(
            f"  IF EXISTS (SELECT 1 FROM {quote(table)} x LEFT JOIN {parent} p ON p.id = x.{quote(column)} WHERE p.id IS NULL) "
            f"THEN RAISE EXCEPTION 'orphan {table}.{column}'; END IF;"
        )
    checks.append(
        "  IF EXISTS (SELECT 1 FROM post p JOIN connection c ON c.id = p.account_id WHERE p.workspace_id <> c.workspace_id) "
        "THEN RAISE EXCEPTION 'post/connection workspace mismatch'; END IF;"
    )
    checks.append(
        "  IF EXISTS (SELECT 1 FROM delivery d JOIN post p ON p.id = d.post_id WHERE d.workspace_id <> p.workspace_id) "
        "THEN RAISE EXCEPTION 'delivery/post workspace mismatch'; END IF;"
    )
    checks.append(
        "  IF EXISTS (SELECT 1 FROM media_file m JOIN connection c ON c.id = m.account_id WHERE m.workspace_id <> c.workspace_id) "
        "THEN RAISE EXCEPTION 'media/connection workspace mismatch'; END IF;"
    )
    for workspace_id, expected in workspace_counts.items():
        checks.append(
            f"  SELECT COUNT(*) INTO n FROM post WHERE workspace_id = {int(workspace_id)}; "
            f"IF n <> {int(expected)} THEN RAISE EXCEPTION 'post count mismatch workspace {workspace_id}: %', n; END IF;"
        )
    for key, expected in delivery_counts.items():
        network, status = key.split(":", 1)
        checks.append(
            f"  SELECT COUNT(*) INTO n FROM delivery WHERE network = '{network.replace(chr(39), chr(39)*2)}' "
            f"AND status = '{status.replace(chr(39), chr(39)*2)}'; "
            f"IF n <> {int(expected)} THEN RAISE EXCEPTION 'delivery count mismatch {key}: %', n; END IF;"
        )
    checks.append(
        "  SELECT COUNT(*) INTO n FROM schema_migrations; "
        f"IF n <> {len(schema_versions)} THEN RAISE EXCEPTION 'schema_migrations count mismatch: %', n; END IF;"
    )
    checks.append("  RAISE NOTICE 'All count and relationship checks passed.';")
    checks.append("END;")
    checks.append("$$;")
    (out / "verify.sql").write_text("\n".join(checks) + "\n", encoding="utf-8")

    manifest = OrderedDict(
        source=str(source.resolve()),
        output=str(out.resolve()),
        counts=counts,
        workspace_post_counts=workspace_counts,
        delivery_counts=delivery_counts,
        schema_versions=schema_versions,
        compat=bool(args.compat),
        schema=str(schema_path),
    )
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(manifest, indent=2))
    print(f"\nArtifacts: {out}")
    print("Next:")
    print(f"  cd {out}")
    print('  psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f schema.sql')
    print('  psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f load.sql')
    print('  psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f verify.sql')


if __name__ == "__main__":
    main()
