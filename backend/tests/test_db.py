import unittest
from unittest.mock import patch

import psycopg

from foreman.db import init_db_schema


class InitDbSchemaTests(unittest.TestCase):
    database_url = "postgresql://foreman@127.0.0.1:5432/foreman"

    def setUp(self):
        connect_patch = patch("foreman.db.psycopg.connect", autospec=True)
        self.connect = connect_patch.start()
        self.addCleanup(connect_patch.stop)
        self.context = self.connect.return_value
        self.connection = self.context.__enter__.return_value
        self.connection.execute.return_value.fetchone.return_value = ("vector extensions",)

    def test_locks_before_ddl_and_uses_the_installed_vector_type(self):
        self.assertIsNone(init_db_schema(self.database_url))

        self.connect.assert_called_once_with(self.database_url)
        self.assertEqual(self.connection.isolation_level, psycopg.IsolationLevel.READ_COMMITTED)
        lock, extension, lookup, schema = self.connection.execute.call_args_list
        self.assertIn("pg_advisory_xact_lock(%s)", lock.args[0])
        self.assertEqual(len(lock.args[1]), 1)
        self.assertEqual(extension.args, ("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public",))
        self.assertIn("pg_catalog.pg_extension", lookup.args[0])

        ddl = schema.args[0].as_string()
        self.assertIn("CREATE SCHEMA IF NOT EXISTS foreman", ddl)
        for table in ("tasks", "approvals", "memories", "auth_users", "auth_email_proofs", "auth_sessions"):
            with self.subTest(table=table):
                self.assertIn(f"CREATE TABLE IF NOT EXISTS foreman.{table}", ddl)
        self.assertIn('embedding "vector extensions"."vector"', ddl)
        self.context.__exit__.assert_called_once_with(None, None, None)

    def test_schema_failure_reaches_transaction_context_and_caller(self):
        lookup = self.connection.execute.return_value
        failure = psycopg.errors.InsufficientPrivilege("permission denied for schema foreman")
        self.connection.execute.side_effect = [None, None, lookup, failure]

        with self.assertRaises(psycopg.errors.InsufficientPrivilege) as raised:
            init_db_schema(self.database_url)

        self.assertIs(raised.exception, failure)
        error_type, error, traceback = self.context.__exit__.call_args.args
        self.assertIs(error_type, psycopg.errors.InsufficientPrivilege)
        self.assertIs(error, failure)
        self.assertIsNotNone(traceback)

    def test_missing_extension_stops_before_schema_changes(self):
        self.connection.execute.return_value.fetchone.return_value = None

        with self.assertRaisesRegex(RuntimeError, "pgvector extension"):
            init_db_schema(self.database_url)

        self.assertEqual(self.connection.execute.call_count, 3)
