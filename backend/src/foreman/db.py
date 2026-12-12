"""PostgreSQL schema initialization for Foreman."""

import psycopg
from psycopg import sql


# Stable advisory lock key for all Foreman schema initializers ("FOREMAN" in hex).
_SCHEMA_LOCK_KEY = 0x464F52454D414E

_CREATE_SCHEMA = sql.SQL("""
    CREATE SCHEMA IF NOT EXISTS foreman;

    CREATE TABLE IF NOT EXISTS foreman.tasks (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        prompt text NOT NULL,
        status text NOT NULL DEFAULT 'queued'
            CHECK (status IN ('queued', 'running', 'awaiting_approval', 'completed', 'failed')),
        result jsonb,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    );

    ALTER TABLE foreman.tasks ADD COLUMN IF NOT EXISTS enqueued_at timestamptz;
    ALTER TABLE foreman.tasks ADD COLUMN IF NOT EXISTS owner_id text;

    CREATE TABLE IF NOT EXISTS foreman.approvals (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        task_id uuid NOT NULL REFERENCES foreman.tasks (id) ON DELETE CASCADE,
        reason text NOT NULL,
        action jsonb,
        status text NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'approved', 'rejected')),
        created_at timestamptz NOT NULL DEFAULT now(),
        decided_at timestamptz,
        CHECK ((status = 'pending') = (decided_at IS NULL))
    );

    CREATE INDEX IF NOT EXISTS approvals_task_id_idx ON foreman.approvals (task_id);

    CREATE TABLE IF NOT EXISTS foreman.memories (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        task_id uuid REFERENCES foreman.tasks (id) ON DELETE CASCADE,
        content text NOT NULL,
        metadata jsonb NOT NULL DEFAULT '{{}}'::jsonb,
        embedding {vector_type},
        embedding_model text,
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK ((embedding IS NULL) = (embedding_model IS NULL))
    );

    CREATE INDEX IF NOT EXISTS memories_task_id_idx ON foreman.memories (task_id);
""")


def _vector_schema(connection: psycopg.Connection) -> str:
    extension = connection.execute("""
        SELECT namespace.nspname
        FROM pg_catalog.pg_extension AS extension
        JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = extension.extnamespace
        WHERE extension.extname = 'vector'
    """).fetchone()
    if extension is None:
        raise RuntimeError("The pgvector extension could not be found in the database.")
    return extension[0]


def init_db_schema(database_url: str) -> None:
    """Create the initial Foreman schema in the target database in one transaction."""
    with psycopg.connect(database_url) as connection:
        # A waiting initializer must see the schema committed by the lock holder.
        connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        connection.execute("SELECT pg_catalog.pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
        connection.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        connection.execute(
            _CREATE_SCHEMA.format(vector_type=sql.Identifier(_vector_schema(connection), "vector"))
        )
