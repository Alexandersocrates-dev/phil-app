#!/usr/bin/env python3
"""Adds the personal data breach log.

    python3 migrate_breach_log.py

Safe to run repeatedly: the table and index are created only if missing.

WHY THIS EXISTS
Section 11 of the data processing agreement promises every school that Phil
will tell them about a breach affecting their data within 24 hours. A promise
with nothing behind it is a promise that gets missed at eleven at night, which
is when these things actually surface.

Article 33(5) also requires every breach to be documented: the facts, its
effects, and the remedial action taken. Every breach, including the ones
assessed as not needing to be reported, because the assessment itself is what
has to be evidenced later. A log with nothing in it is a good sign; a missing
log, after something has happened, is indefensible.

The establishment is nullable on purpose. Not every incident maps to one
school, and an incident whose scope is not yet known should still be opened at
once rather than held back until someone can fill in that field.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402


def main():
    conn = db.get_conn()
    try:
        tables = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "breach_log" in tables:
            print("  already present: breach_log")
        else:
            conn.execute("""
                CREATE TABLE breach_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reference TEXT NOT NULL UNIQUE,
                    discovered_at TEXT NOT NULL,
                    establishment_id INTEGER REFERENCES establishments(id),
                    summary TEXT NOT NULL,
                    categories TEXT,
                    approx_records TEXT,
                    effects TEXT,
                    remedial TEXT,
                    controller_notified_at TEXT,
                    decision TEXT,
                    recorded_by INTEGER REFERENCES users(id),
                    created_at TEXT NOT NULL
                )""")
            print("  created: breach_log")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_breach_log_estab
                        ON breach_log(establishment_id, discovered_at)""")
        conn.commit()
        count = conn.execute("SELECT COUNT(*) AS c FROM breach_log").fetchone()["c"]
        print()
        print("  entries on record: %d" % count)
        if count == 0:
            print("  An empty log is the right state. It stops being evidence")
            print("  of anything the moment something happens and is not entered.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
