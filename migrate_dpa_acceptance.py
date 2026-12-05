#!/usr/bin/env python3
"""Records a school's acceptance of Phil's data processing agreement.

    python3 migrate_dpa_acceptance.py

Safe to run repeatedly: the table, the index and the column are each created
only if missing, and the grace window is only ever set on an establishment that
has none.

WHY A GRACE WINDOW FOR SCHOOLS ALREADY HERE
Article 28 wants the contract in place before processing starts, and for a new
school this makes that automatic: no agreement, no pupil data. But the schools
already using Phil have pupils mid-course, and locking a mentor out of a session
they are about to record would do more harm than the gap it closes. So every
establishment that exists when this runs gets a window, is emailed, and sees a
banner until it accepts. It is blocked only once the window has passed.
Establishments created afterwards get no window, because there is nothing to
disrupt.

The window is deliberately a date on the establishment rather than a flag:
"blocked after this date" is a question anyone can answer by looking, and Phil
staff can extend it for a school that is genuinely working through its own
legal process rather than ignoring us.
"""
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402

# Long enough that the window cannot expire into a school holiday. Run in early
# December, 14 days would have landed on the Saturday schools break up: nobody
# reads the chasing emails, and mentors return in January to a paused system.
# That is the opposite of what this is for. The number is generous because the
# window costs nothing: the real protection is that a NEW school cannot enter
# any pupil data at all until it has accepted, and this only ever applies to
# schools that were already here when the gate was introduced.
GRACE_DAYS = 35


def main():
    conn = db.get_conn()
    try:
        tables = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}

        if "establishment_agreements" in tables:
            print("  already present: establishment_agreements")
        else:
            conn.execute("""
                CREATE TABLE establishment_agreements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    establishment_id INTEGER NOT NULL REFERENCES establishments(id),
                    document_key TEXT NOT NULL,
                    document_version TEXT NOT NULL,
                    accepted_by INTEGER REFERENCES users(id),
                    accepted_name TEXT NOT NULL,
                    accepted_role TEXT NOT NULL,
                    method TEXT NOT NULL DEFAULT 'in_app'
                        CHECK(method IN ('in_app','offline')),
                    offline_note TEXT,
                    recorded_by INTEGER REFERENCES users(id),
                    ip TEXT,
                    accepted_at TEXT NOT NULL
                )""")
            print("  created: establishment_agreements")

        conn.execute("""CREATE INDEX IF NOT EXISTS idx_estab_agreements
                        ON establishment_agreements(establishment_id, document_key)""")

        # When Phil first saw each edition of a document. Without this, revising
        # the agreement would gate every school the instant the text changed:
        # there would be no date to measure a fresh window from. Written lazily
        # the first time an edition is seen, so publishing a revision needs no
        # second step that someone has to remember.
        if "agreement_versions" in tables:
            print("  already present: agreement_versions")
        else:
            conn.execute("""
                CREATE TABLE agreement_versions (
                    document_key TEXT NOT NULL,
                    version TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    PRIMARY KEY (document_key, version)
                )""")
            print("  created: agreement_versions")

        cols = {r["name"] for r in conn.execute("PRAGMA table_info(establishments)")}
        if "agreement_grace_until" in cols:
            print("  already present: establishments.agreement_grace_until")
            first_run = False
        else:
            conn.execute("ALTER TABLE establishments ADD COLUMN agreement_grace_until TEXT")
            print("  added: establishments.agreement_grace_until")
            first_run = True

        # The backfill belongs to the run that introduces the gate, not to every
        # run of this file. A school that signs up after today starts with no
        # window on purpose: it has no pupils yet, so there is nothing to
        # disrupt, and it should accept before it enters its first one. Running
        # this migration again months later must not quietly hand those schools
        # a fortnight of ungated processing.
        existing = []
        # Set when an admin says they need to check with someone before
        # accepting. Without it the sign-in prompt is a trap: a head who wants
        # their data protection officer to read the agreement first would be
        # shut out of their own school's records for days, including records
        # that have nothing to do with the agreement.
        if "agreement_prompt_snoozed_until" in cols:
            print("  already present: establishments.agreement_prompt_snoozed_until")
        else:
            conn.execute("ALTER TABLE establishments "
                         "ADD COLUMN agreement_prompt_snoozed_until TEXT")
            print("  added: establishments.agreement_prompt_snoozed_until")

        until = (datetime.date.today() + datetime.timedelta(days=GRACE_DAYS)).isoformat()
        if first_run:
            existing = conn.execute(
                """SELECT id, name FROM establishments
                   WHERE agreement_grace_until IS NULL
                     AND id NOT IN (SELECT establishment_id FROM establishment_agreements
                                    WHERE document_key='dpa')
                   ORDER BY id""").fetchall()
            for row in existing:
                conn.execute("UPDATE establishments SET agreement_grace_until=? WHERE id=?",
                             (until, row["id"]))

        conn.commit()

        print()
        if existing:
            print(f"  grace window set to {until} for {len(existing)} establishment(s):")
            for row in existing:
                pupils = conn.execute(
                    "SELECT COUNT(*) AS c FROM pupils WHERE establishment_id=?",
                    (row["id"],)).fetchone()["c"]
                print(f"      {row['id']:>3}  {row['name']}  ({pupils} pupil(s))")
            print()
            print("  Each of these must accept the DPA before that date or pupil")
            print("  data entry stops. Nobody is locked out today.")
        elif first_run:
            print("  no establishments needed a grace window")
        else:
            print("  grace windows already handled on the first run, none granted")

        accepted = conn.execute(
            """SELECT COUNT(*) AS c FROM establishment_agreements
               WHERE document_key='dpa'""").fetchone()["c"]
        print(f"  DPA acceptances on record: {accepted}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
