#!/usr/bin/env python3
"""Checks the data processing agreement gate against a throwaway database.

    /opt/venv/bin/python test_agreement_gate.py

Needs jinja2, so it runs on Railway rather than in the local clone. It builds
its own database at PHIL_DB_PATH and never touches /data/phil.db.

What it is protecting, in order of how much each would cost if it broke:

  1. A school with no agreement must not be able to enter pupil data once its
     window has passed. That is the whole point.
  2. A school that already accepted must never be gated. Blocking a mentor who
     has done nothing wrong is the failure that would get Phil removed from a
     school.
  3. A revised agreement must not gate a school that accepted the previous one
     without first giving it a window to read the new text.
  4. The gate must stay dormant while no agreement is published, so the code
     can ship before the document does.
"""
import datetime
import json
import os
import sys
import tempfile

# FORCED, never setdefault. Railway sets PHIL_DB_PATH to the live database on
# the mounted volume, so setdefault would have inherited it, and the line below
# deletes whatever that path points at. This file must never be able to touch
# real data, however it is invoked.
TEST_DB = os.path.join(tempfile.gettempdir(), "phil_agreement_test.db")
os.environ["PHIL_DB_PATH"] = TEST_DB

# Belt and braces: refuse to run at all if the path is not clearly throwaway.
if not TEST_DB.startswith(tempfile.gettempdir()) or "phil_agreement_test" not in TEST_DB:
    raise SystemExit("Refusing to run: %s is not a throwaway database path." % TEST_DB)
if os.path.exists(TEST_DB):
    os.remove(TEST_DB)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db          # noqa: E402
import app         # noqa: E402
import migrate_dpa_acceptance  # noqa: E402

FAILURES = []


def check(label, condition, detail=""):
    if condition:
        print("  ok    %s" % label)
    else:
        print("  FAIL  %s %s" % (label, detail))
        FAILURES.append(label)


def state(user):
    return app.agreement_state(user)


def main():
    db.init_db()
    conn = db.get_conn()
    conn.execute("""INSERT INTO establishments (type,name,status,created_at)
                    VALUES ('school','Test School A','active',datetime('now'))""")
    conn.execute("""INSERT INTO establishments (type,name,status,created_at)
                    VALUES ('school','Test School B','active',datetime('now'))""")
    for uid, role in ((1, "admin"), (2, "mentor"), (3, "phil_staff")):
        conn.execute("""INSERT INTO users (id,establishment_id,role,name,email,
                        password_hash,password_salt,status,created_at)
                        VALUES (?,?,?,?,?,'x','y','active',datetime('now'))""",
                     (uid, None if role == "phil_staff" else 1, role,
                      "Test %s" % role, "u%d@test.invalid" % uid))
    conn.commit()
    conn.close()
    migrate_dpa_acceptance.main()
    print()

    admin = {"role": "admin", "establishment_id": 1, "id": 1, "name": "Test admin"}
    mentor = {"role": "mentor", "establishment_id": 1, "id": 2, "name": "Test mentor"}
    staff = {"role": "phil_staff", "establishment_id": None, "id": 3, "name": "Phil"}
    parent = {"role": "parent_carer", "establishment_id": 1, "id": 9, "name": "Parent"}

    # Start from "nothing published", whatever the repo actually ships. Once a
    # real agreement exists this check would otherwise stop running, and the
    # property it protects still matters: if the document is ever missing or
    # unreadable, no school should be locked out of its own pupils by it.
    docs = app._load_legal_docs()
    docs.pop("dpa", None)
    app._legal_docs_cache = docs

    print("No agreement published")
    check("gate dormant", state(admin)["active"] is False)
    check("admin not blocked", app.require_agreement(admin) is None)
    check("mentor not blocked", app.require_agreement(mentor) is None)
    check("no banner", app.agreement_banner(admin) is None)

    print("\nAgreement published, school inside its window")
    docs["dpa"] = [["p", "PHIL"], ["p", "Data processing agreement"],
                   ["p", "Draft v1, last reviewed 2026-01-01"],
                   ["h1", "1. Scope"], ["p", "Test text."]]
    app._legal_docs_cache = docs
    s = state(admin)
    check("gate active", s["active"] is True)
    check("not yet accepted", s["accepted"] is False)
    check("not blocked during the window", s["blocked"] is False)
    check("window is %d days" % migrate_dpa_acceptance.GRACE_DAYS,
          s["days_left"] == migrate_dpa_acceptance.GRACE_DAYS, s["days_left"])
    check("admin sees the banner", app.agreement_banner(admin) is not None)
    check("mentors see no banner", app.agreement_banner(mentor) is None)
    check("phil staff see no banner", app.agreement_banner(staff) is None)
    check("parents see no banner", app.agreement_banner(parent) is None)

    print("\nWindow has passed")
    conn = db.get_conn()
    conn.execute("UPDATE establishments SET agreement_grace_until=? WHERE id=1",
                 ((datetime.date.today() - datetime.timedelta(days=1)).isoformat(),))
    conn.commit()
    conn.close()
    check("school is gated", state(admin)["blocked"] is True)
    check("admin redirected", app.require_agreement(admin) is not None)
    check("mentor redirected", app.require_agreement(mentor) is not None)

    print("\nA school that signed up after the gate existed")
    conn = db.get_conn()
    conn.execute("""INSERT INTO establishments (type,name,status,created_at)
                    VALUES ('school','Test School C','active',datetime('now'))""")
    conn.execute("""INSERT INTO users (id,establishment_id,role,name,email,
                    password_hash,password_salt,status,created_at)
                    VALUES (4,3,'admin','New admin','u4@test.invalid','x','y','active',datetime('now'))""")
    conn.commit()
    conn.close()
    new_admin = {"role": "admin", "establishment_id": 3, "id": 4, "name": "New admin"}
    check("gated from the start, no window", state(new_admin)["blocked"] is True)

    print("\nSchool accepts")
    conn = db.get_conn()
    conn.execute("""INSERT INTO establishment_agreements
                    (establishment_id, document_key, document_version, accepted_by,
                     accepted_name, accepted_role, method, ip, accepted_at)
                    VALUES (1,'dpa',?,1,'Test admin','Headteacher','in_app','127.0.0.1',?)""",
                 (app._legal_doc_version("dpa"), db.now()))
    conn.execute("UPDATE establishments SET agreement_grace_until=NULL WHERE id=1")
    conn.commit()
    conn.close()
    s = state(admin)
    check("recorded as accepted", s["accepted"] is True)
    check("not blocked", s["blocked"] is False)
    check("mentor works again", app.require_agreement(mentor) is None)
    check("banner gone", app.agreement_banner(admin) is None)

    print("\nA revised edition is published")
    docs["dpa"][2] = ["p", "Draft v2, last reviewed 2026-02-01"]
    app._legal_docs_cache = docs
    s = state(admin)
    check("old acceptance no longer counts", s["accepted"] is False)
    check("school gets a window, not an instant gate", s["blocked"] is False)
    check("window is %d days" % app.REACCEPT_GRACE_DAYS,
          s["days_left"] == app.REACCEPT_GRACE_DAYS, s["days_left"])
    check("the earlier version is still on record",
          s["accepted_version"] == "Draft v1, last reviewed 2026-01-01")
    check("a school that never accepted gets no window",
          state(new_admin)["blocked"] is True)

    print("\nThe re-accept window runs from publication, not from today")
    conn = db.get_conn()
    conn.execute("UPDATE agreement_versions SET first_seen_at=? WHERE document_key='dpa'",
                 ((datetime.date.today()
                   - datetime.timedelta(days=app.REACCEPT_GRACE_DAYS + 6)).isoformat(),))
    conn.commit()
    conn.close()
    app._version_seen_cache.clear()
    check("an expired window gates", state(admin)["blocked"] is True)

    print("\nA document with no version line")
    docs["dpa"] = [["p", "Phil"], ["h1", "Agreement"], ["p", "No version line."]]
    app._legal_docs_cache = docs
    first = app._legal_doc_version("dpa")
    docs["dpa"][2] = ["p", "No version line, but edited."]
    app._legal_docs_cache = docs
    second = app._legal_doc_version("dpa")
    check("still versions, by digest", first.startswith("content "))
    check("editing it changes the version", first != second)

    print("\nThe sign-in prompt")
    conn = db.get_conn()
    try:
        # school 3 has never accepted and has no window
        new_admin2 = {"role": "admin", "establishment_id": 3, "id": 4, "name": "New admin"}
        new_mentor = {"role": "mentor", "establishment_id": 3, "id": 2, "name": "A mentor"}
        check("an admin with nothing accepted is prompted",
              app._agreement_prompt_due(conn, new_admin2) is True)
        check("a mentor is never prompted",
              app._agreement_prompt_due(conn, new_mentor) is False)
        check("phil staff are never prompted",
              app._agreement_prompt_due(conn, staff) is False)
        snooze = (datetime.datetime.utcnow()
                  + datetime.timedelta(days=app.AGREEMENT_SNOOZE_DAYS)).isoformat()
        conn.execute("UPDATE establishments SET agreement_prompt_snoozed_until=? WHERE id=3",
                     (snooze,))
        conn.commit()
        check("deferring lets the admin past", app._agreement_prompt_due(conn, new_admin2) is False)
        check("but the banner stays up", app.agreement_banner(new_admin2) is not None)
        check("and pupil entry is still gated", app.require_agreement(new_admin2) is not None)
        conn.execute("UPDATE establishments SET agreement_prompt_snoozed_until=? WHERE id=3",
                     ((datetime.datetime.utcnow() - datetime.timedelta(days=1)).isoformat(),))
        conn.commit()
        check("an expired deferral asks again", app._agreement_prompt_due(conn, new_admin2) is True)
    finally:
        conn.close()

    print("\nThe agreement and the assurance dates agree")
    # Section 7 of the agreement quotes these dates and the DPIA pack is built
    # from them. Re-running a test and updating only one of the two would leave
    # a school holding a document that disagrees with itself.
    app._legal_docs_cache = None
    agreement_text = json.dumps(app._load_legal_docs().get("dpa") or [])
    for name in ("tenant_isolation", "parent_disclosure", "backup_restore"):
        date = app.ASSURANCE[name]
        check("%s (%s) appears in the agreement" % (name, date),
              date in agreement_text)
    pack = json.dumps(app._dpia_pack_blocks("Test School"))
    for name in ("tenant_isolation", "parent_disclosure", "backup_restore"):
        check("%s reaches the DPIA pack" % name, app.ASSURANCE[name] in pack)

    print()
    if FAILURES:
        print("FAILURES: %d" % len(FAILURES))
        for f in FAILURES:
            print("  - %s" % f)
        sys.exit(1)
    print("All checks passed.")


if __name__ == "__main__":
    main()
