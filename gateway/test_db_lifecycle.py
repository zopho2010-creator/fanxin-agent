import sqlite3
import unittest

import test_env  # noqa: F401  (a temporary FANXIN_BASE before app is imported)
import app


class DatabaseLifecycleTests(unittest.TestCase):
    def test_production_connection_is_closed_even_if_referenced_after_context(self):
        connections=[]
        for _ in range(200):
            conn=sqlite3.connect(':memory:',factory=app.DatabaseConnection)
            with conn:
                conn.execute('SELECT 1').fetchone()
            connections.append(conn)
        for conn in connections:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute('SELECT 1')

    def test_transaction_rolls_back_and_closes_on_failure(self):
        conn=sqlite3.connect(':memory:',factory=app.DatabaseConnection)
        with self.assertRaises(ValueError):
            with conn:
                conn.execute('CREATE TABLE sample(value)')
                conn.execute('INSERT INTO sample VALUES (1)')
                raise ValueError('failed transaction')
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute('SELECT 1')
