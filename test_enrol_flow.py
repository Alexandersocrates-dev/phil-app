#!/usr/bin/env python3
"""Checks what a mentor sees for a pupil at their school who is not theirs.

    /opt/venv/bin/python test_enrol_flow.py

Needs jinja2, so it runs on Railway or in a container rather than in the local
clone. It builds its own database at PHIL_DB_PATH and never touches the live
one.

The bug this protects against: a mentor added a pupil a colleague had already
added, the duplicate check sent them to that pupil's profile, the profile is
closed to a mentor who is not mentoring the child, and the refusal was a bare
"Pupil not found". So a member of staff was told a child they had just typed
the details of did not exist, the duplicate warning was swallowed with the
redirect, and the next step was unreachable.

What is being protected, in order of what each would cost if it broke:

  1. A mentor must still not see the records of a child they do not mentor.
     Session notes are welfare records about a child. The fix must not widen
     access, only explain the refusal.
  2. A mentor must be able to get from "this pupil already exists" to enrolling
     them, without an admin and without a second profile being created.
  3. A pupil at another school, and a pupil id that does not exist, must still
     be a flat 404. The explanation page is for one's own school only.
"""
import io
import os
import sys
import tempfile

# FORCED, never setdefault: Railway sets PHIL_DB_PATH to the live database, and
# the line below deletes whatever that path points at.
TEST_DB = os.path.join(tempfile.gettempdir(), "phil_enrol_flow_test.db")
os.environ["PHIL_DB_PATH"] = TEST_DB

if not TEST_DB.startswith(tempfile.gettempdir()) or "phil_enrol_flow_test" not in TEST_DB:
    raise SystemExit("Refusing to run: %s is not a throwaway database path." % TEST_DB)
if os.path.exists(TEST_DB):
    os.remove(TEST_DB)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db          # noqa: E402
import app         # noqa: E402
import framework   # noqa: E402
import auth as authlib  # noqa: E402

FAILURES = []

SECRET_NOTE = "ZZTOPSECRETNOTEZZ"


def check(label, condition, detail=""):
    if condition:
        print("  ok    %s" % label)
    else:
        print("  FAIL  %s %s" % (label, detail))
        FAILURES.append(label)


def make_request(method, path, params=None, form=None):
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": "",
               "HTTP_COOKIE": ""}
    request = framework.Request(environ)
    request.params = params or {}
    if form is not None:
        request._form = form
    return request


def as_user(user):
    """Sign in, by the only door a test can use: replace the lookup."""
    app.current_user = lambda request: user


def location(response):
    for name, value in getattr(response, "headers", []):
        if name == "Location":
            return value
    return None


def body(response):
    return getattr(response, "body", "") or ""


MIGRATIONS = ("migrate_enrolment_context", "migrate_followups",
              "migrate_mentoring_list", "migrate_recall", "migrate_refusal",
              "migrate_related_module", "migrate_reopen_session6",
              "migrate_resource_entries", "migrate_reviews",
              "migrate_staff_session", "migrate_terms",
              "migrate_dpa_acceptance", "migrate_breach_log")


def migrate():
    """Bring the throwaway database up to the live schema.

    init_db() builds the original tables; everything added since lives in a
    migration. Without these the routes under test fail on a missing column,
    which reads like a bug in the code rather than a gap in the fixture."""
    import importlib
    for name in MIGRATIONS:
        run = getattr(importlib.import_module(name), "main", None)
        if run:
            run()


def main():
    db.init_db()
    migrate()
    conn = db.get_conn()
    conn.execute("""INSERT INTO establishments (id,type,name,status,created_at)
                    VALUES (1,'school','School A','active',datetime('now'))""")
    conn.execute("""INSERT INTO establishments (id,type,name,status,created_at)
                    VALUES (2,'school','School B','active',datetime('now'))""")
    for uid, estab, role, name in ((1, 1, "admin", "Head of A"),
                                   (2, 1, "mentor", "Mentor Ann"),
                                   (3, 1, "mentor", "Mentor Ben"),
                                   (4, 2, "mentor", "Mentor Cass")):
        conn.execute("""INSERT INTO users (id,establishment_id,role,name,email,
                        password_hash,password_salt,status,created_at)
                        VALUES (?,?,?,?,?,'x','y','active',datetime('now'))""",
                     (uid, estab, role, name, "u%d@test.invalid" % uid))
    # One course with one week, so the offered next step has something to offer.
    conn.execute("""INSERT INTO courses (id,module_number,title,status)
                    VALUES (1,1,'Test course','published')""")
    conn.execute("""INSERT INTO weeks (id,course_id,week_number,title,staff_only)
                    VALUES (1,1,1,'Week one',0)""")
    # Ben's pupil at School A, and an unrelated child at School B.
    conn.execute("""INSERT INTO pupils (id,establishment_id,forename,surname,
                    date_of_birth,year_group,status,created_by,created_at)
                    VALUES (1,1,'Jamie','Okafor','2012-04-05','8','active',3,datetime('now'))""")
    conn.execute("""INSERT INTO pupils (id,establishment_id,forename,surname,
                    date_of_birth,year_group,status,created_by,created_at)
                    VALUES (2,2,'Other','Child','2012-04-05','8','active',4,datetime('now'))""")
    conn.execute("""INSERT INTO enrolments (id,pupil_id,course_id,mentor_id,start_date,
                    status,current_week,parent_access_enabled,created_at)
                    VALUES (1,1,1,3,date('now'),'active',1,1,datetime('now'))""")
    conn.commit()
    # Two-factor is enforced inside require(), so every one of these accounts
    # needs it confirmed or the routes under test are never reached. Set up
    # through auth itself rather than by writing the table by hand, so a change
    # to how it is stored breaks this loudly instead of silently skipping it.
    authlib.init_twofa_tables(conn)
    for uid in (1, 2, 3, 4):
        authlib.begin_twofa_setup(conn, uid)
        conn.execute("UPDATE user_twofa SET confirmed_at=? WHERE user_id=?",
                     (db.now(), uid))
    conn.commit()
    conn.close()

    # A session note belonging to Ben, used to prove Ann never sees one.
    conn = db.get_conn()
    # The goal is the field the profile actually prints, so the secret goes
    # there as well as in the notes. Put only in a field the page never shows
    # and the privacy check below would pass without proving anything.
    conn.execute("""INSERT INTO session_records (enrolment_id,week_id,date,
                    safeguarding_flag,safeguarding_note,what_happened,mentor_notes,
                    reflection_goal,recorded_by,created_at)
                    VALUES (1,1,date('now'),0,'',?,?,?,3,datetime('now'))""",
                 (SECRET_NOTE, SECRET_NOTE, SECRET_NOTE))
    conn.commit()
    conn.close()

    # The data processing agreement gate stands in front of every route that
    # enters pupil information, and this fixture's school has never accepted
    # one. Make the gate dormant rather than forging an acceptance: it has its
    # own test in test_agreement_gate.py, and this file is about where the
    # duplicate check sends people.
    docs = app._load_legal_docs()
    docs.pop("dpa", None)
    app._legal_docs_cache = docs

    ann = {"role": "mentor", "establishment_id": 1, "id": 2, "name": "Mentor Ann"}
    ben = {"role": "mentor", "establishment_id": 1, "id": 3, "name": "Mentor Ben"}
    head = {"role": "admin", "establishment_id": 1, "id": 1, "name": "Head of A"}
    cass = {"role": "mentor", "establishment_id": 2, "id": 4, "name": "Mentor Cass"}

    print("A mentor opens a pupil at their school who is not on their list")
    as_user(ann)
    r = app.pupil_profile(make_request("GET", "/mentor/pupils/1", {"pupil_id": "1"}))
    check("not a 404", not r.status.startswith("404"), r.status)
    check("says the pupil is already on Phil", "already on Phil" in body(r))
    check("names the pupil", "Jamie" in body(r) and "Okafor" in body(r))
    check("offers the enrol step", "/mentor/enrol/1" in body(r))

    print("\nand still sees none of the child's record")
    check("no session note", SECRET_NOTE.lower() not in body(r).lower())
    check("no other mentor's name", "Mentor Ben" not in body(r))
    check("no course title", "Test course" not in body(r))

    print("\nThe mentor who does mentor them is unaffected")
    as_user(ben)
    r = app.pupil_profile(make_request("GET", "/mentor/pupils/1", {"pupil_id": "1"}))
    check("gets the real profile", "Test course" in body(r), r.status)
    check("sees their own note", SECRET_NOTE.lower() in body(r).lower())

    print("\nAn admin is unaffected")
    as_user(head)
    r = app.pupil_profile(make_request("GET", "/mentor/pupils/1", {"pupil_id": "1"}))
    check("gets the real profile", "Test course" in body(r), r.status)

    print("\nAnother school, and a pupil who does not exist, stay a flat 404")
    as_user(cass)
    r = app.pupil_profile(make_request("GET", "/mentor/pupils/1", {"pupil_id": "1"}))
    check("other school is 404", r.status.startswith("404"), r.status)
    check("other school leaks no name", "Jamie" not in body(r))
    as_user(ann)
    r = app.pupil_profile(make_request("GET", "/mentor/pupils/2", {"pupil_id": "2"}))
    check("pupil at another school is 404", r.status.startswith("404"), r.status)
    r = app.pupil_profile(make_request("GET", "/mentor/pupils/9999", {"pupil_id": "9999"}))
    check("missing pupil is 404", r.status.startswith("404"), r.status)

    print("\nAdding a pupil who already exists, as a mentor who does not mentor them")
    as_user(ann)
    form = {"forename": "jamie", "surname": "  OKAFOR ", "date_of_birth": "2012-04-05",
            "year_group": "8"}
    r = app.new_pupil_submit(make_request("POST", "/mentor/pupils/new", {}, form))
    check("redirects to the pupil", location(r) == "/mentor/pupils/1", location(r))
    conn = db.get_conn()
    count = conn.execute("SELECT count(*) FROM pupils WHERE establishment_id=1").fetchone()[0]
    conn.close()
    check("no duplicate profile created", count == 1, count)
    r = app.pupil_profile(make_request("GET", "/mentor/pupils/1", {"pupil_id": "1"}))
    check("and that page explains itself", "already on Phil" in body(r))

    print("\nThe enrol step the page offers actually works for her")
    r = app.enrol_form(make_request("GET", "/mentor/enrol/1", {"pupil_id": "1"}))
    check("enrol page opens", not r.status.startswith("404"), r.status)
    check("enrol page offers the course", "Test course" in body(r))
    r = app.enrol_submit(make_request("POST", "/mentor/enrol/1", {"pupil_id": "1"},
                                      {"course_id": "1"}))
    check("enrolment is accepted", location(r) is not None, r.status)
    conn = db.get_conn()
    mine = conn.execute(
        "SELECT count(*) FROM enrolments WHERE pupil_id=1 AND mentor_id=2").fetchone()[0]
    conn.close()
    check("she is now the mentor on her own enrolment", mine == 1, mine)
    r = app.pupil_profile(make_request("GET", "/mentor/pupils/1", {"pupil_id": "1"}))
    check("and the profile opens to her now", "already on Phil" not in body(r))

    print("\nAdding a pupil who already exists, as the mentor who does mentor them")
    as_user(ben)
    r = app.new_pupil_submit(make_request("POST", "/mentor/pupils/new", {}, form))
    check("redirects to the pupil", (location(r) or "").startswith("/mentor/pupils/1"),
          location(r))
    check("and keeps the warning", "flash=" in (location(r) or ""), location(r))

    print("\nAn archived pupil offers restoring, not enrolling")
    conn = db.get_conn()
    conn.execute("UPDATE pupils SET status='archived' WHERE id=1")
    conn.execute("DELETE FROM enrolments WHERE mentor_id=2")
    conn.commit()
    conn.close()
    as_user(ann)
    r = app.pupil_profile(make_request("GET", "/mentor/pupils/1", {"pupil_id": "1"}))
    check("says it is archived", "archived" in body(r).lower(), r.status)
    check("offers to restore", "/mentor/pupils/1/reactivate" in body(r))
    check("does not offer to enrol", "/mentor/enrol/1" not in body(r))

    print()
    if FAILURES:
        print("%d FAILED: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
