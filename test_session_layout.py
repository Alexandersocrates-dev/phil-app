#!/usr/bin/env python3
"""Renders the session page for every course and checks its shape.

    /opt/venv/bin/python test_session_layout.py

Needs jinja2, so it runs on Railway or in a container rather than in the local
clone. It builds its own database at PHIL_DB_PATH and never touches the live
one.

What it protects, after Input and Activity were merged into one step:

  1. Every one of the 21 courses still renders, all six sessions. A template
     that works on course 1 week 2 and dies on course 17 week 5 is the whole
     risk of a change made once and applied everywhere.
  2. The merged step is numbered straight through. Left alone it reads
     1,2,3,4,1,2,3,4 and looks like the page repeated itself.
  3. Nothing written in the plan is dropped on the way. Every non-empty line
     of the old Input and Activity steps appears on the page.
  4. The pupil sessions have four steps; the staff write-up still has six and
     keeps its two separate boxes, because "what was worked on" and "what
     worked" are different answers and the support plan is built from both.
  5. The tips list carries what the three old blocks carried.
"""
import html as htmllib
import io
import os
import re
import sys
import tempfile

# FORCED, never setdefault: Railway sets PHIL_DB_PATH to the live database.
TEST_DB = os.path.join(tempfile.gettempdir(), "phil_session_layout_test.db")
os.environ["PHIL_DB_PATH"] = TEST_DB

if not TEST_DB.startswith(tempfile.gettempdir()) or "phil_session_layout_test" not in TEST_DB:
    raise SystemExit("Refusing to run: %s is not a throwaway database path." % TEST_DB)
if os.path.exists(TEST_DB):
    os.remove(TEST_DB)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db          # noqa: E402
import app         # noqa: E402
import framework   # noqa: E402
import auth as authlib  # noqa: E402
import seed        # noqa: E402

FAILURES = []

MIGRATIONS = ("migrate_enrolment_context", "migrate_followups",
              "migrate_mentoring_list", "migrate_recall", "migrate_refusal",
              "migrate_related_module", "migrate_reopen_session6",
              "migrate_resource_entries", "migrate_reviews",
              "migrate_staff_session", "migrate_terms",
              "migrate_dpa_acceptance", "migrate_breach_log")


def check(label, condition, detail=""):
    if not condition:
        print("  FAIL  %s %s" % (label, detail))
        FAILURES.append(label)
    return condition


def migrate():
    import importlib
    for name in MIGRATIONS:
        run = getattr(importlib.import_module(name), "main", None)
        if run:
            run()


def make_request(method, path, params=None, form=None):
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": "",
               "HTTP_COOKIE": ""}
    request = framework.Request(environ)
    request.params = params or {}
    if form is not None:
        request._form = form
    return request


def body(response):
    return getattr(response, "body", "") or ""


def step_numbers(html):
    """The numbers in the step badges, in the order they appear."""
    return [int(n) for n in re.findall(r'<div class="step-num">(\d+)</div>', html)]


def step_block(html, number):
    """Just one step's markup.

    The page has numbered instructions in several steps, so a check that reads
    the whole page sees the check-in's 1,2,3 running into the merged step's
    and reports a fault that is not there."""
    start = html.find('<div class="step-num">%d</div>' % number)
    if start < 0:
        return ""
    nxt = html.find('<div class="step-num">', start + 10)
    return html[start:nxt if nxt > 0 else len(html)]


def step_lines(block):
    """The numbered and plain instruction lines inside one step."""
    # Unescaped: the page carries &#39; and &amp; where the plan has ' and &.
    return [htmllib.unescape(x).strip() for x in
            re.findall(r'<p class="step-line[^"]*"[^>]*>([^<]*)</p>', block)]


def main():
    db.init_db()
    migrate()
    conn = db.get_conn()
    seed.seed_courses(conn)
    conn.commit()

    conn.execute("""INSERT INTO establishments (id,type,name,status,created_at)
                    VALUES (1,'school','Test School','active',datetime('now'))""")
    conn.execute("""INSERT INTO users (id,establishment_id,role,name,email,
                    password_hash,password_salt,status,created_at)
                    VALUES (1,1,'mentor','Mentor Ann','a@test.invalid','x','y','active',datetime('now'))""")
    conn.execute("""INSERT INTO pupils (id,establishment_id,forename,surname,
                    date_of_birth,year_group,status,created_by,created_at)
                    VALUES (1,1,'Jamie','Okafor','2012-04-05','8','active',1,datetime('now'))""")
    courses = conn.execute(
        "SELECT id, module_number, title FROM courses ORDER BY module_number").fetchall()
    courses = [dict(c) for c in courses]
    for n, course in enumerate(courses, start=1):
        conn.execute("""INSERT INTO enrolments (id,pupil_id,course_id,mentor_id,start_date,
                        status,current_week,parent_access_enabled,created_at)
                        VALUES (?,1,?,1,date('now'),'active',0,1,datetime('now'))""",
                     (n, course["id"]))
    # A school plan, or the pilot caps the school at the first session and
    # every page after session 1 answers with a redirect to billing.
    conn.execute("""INSERT INTO subscriptions (establishment_id,plan_type,included_seats,
                    pupil_cap,extra_seats,status,payment_method,created_at)
                    VALUES (1,'school',15,NULL,0,'active','invoice',datetime('now'))""")
    # sync_course_text.py is what flags session 6 as the staff write-up, and
    # it does not run here. Flag one so that branch of the template is
    # exercised: inserting a second week 6 instead would be picked up by
    # nothing, because the page fetches one row per week number.
    conn.execute("UPDATE weeks SET staff_only=1 WHERE course_id=? AND week_number=6",
                 (courses[0]["id"],))
    authlib.init_twofa_tables(conn)
    authlib.begin_twofa_setup(conn, 1)
    conn.execute("UPDATE user_twofa SET confirmed_at=? WHERE user_id=1", (db.now(),))
    conn.commit()
    conn.close()

    # The agreement gate has its own test; this one is about the page.
    docs = app._load_legal_docs()
    docs.pop("dpa", None)
    app._legal_docs_cache = docs
    app.current_user = lambda request: {
        "role": "mentor", "establishment_id": 1, "id": 1, "name": "Mentor Ann"}

    print("Rendering every session of every course")
    rendered = 0
    staff_sessions = 0
    for n, course in enumerate(courses, start=1):
        conn = db.get_conn()
        weeks = conn.execute(
            """SELECT week_number, staff_only, input_content, activity
               FROM weeks WHERE course_id=? ORDER BY week_number""",
            (course["id"],)).fetchall()
        weeks = [dict(w) for w in weeks]
        conn.close()
        for week in weeks:
            conn = db.get_conn()
            conn.execute("UPDATE enrolments SET current_week=? WHERE id=?",
                         (week["week_number"] - 1, n))
            conn.commit()
            conn.close()

            label = "course %d session %d" % (course["module_number"], week["week_number"])
            response = app.session_form(make_request(
                "GET", "/mentor/session/%d" % n, {"enrolment_id": str(n)}))
            html = body(response)
            if not check("%s renders" % label,
                         not response.status.startswith(("4", "5")) and html,
                         response.status):
                continue
            rendered += 1

            numbers = step_numbers(html)
            if week["staff_only"]:
                staff_sessions += 1
                check("%s staff write-up keeps six steps" % label,
                      numbers == [1, 2, 3, 4, 5, 6], numbers)
                check("%s staff write-up keeps both boxes" % label,
                      'name="input_note"' in html and 'name="activity_note"' in html)
                check("%s staff write-up has no pupil-leaves note" % label,
                      '<div class="steps-divider">' not in html)
                check("%s staff write-up has no not-a-script tip" % label,
                      "a guide, not a script" not in html)
                continue

            check("%s has four steps" % label, numbers == [1, 2, 3, 4], numbers)
            check("%s has one merged box" % label,
                  html.count('name="input_note"') == 1
                  and 'name="activity_note"' not in html)
            check("%s says it is a guide not a script" % label,
                  "a guide, not a script" in html)
            check("%s names the merged step" % label, "Teaching and activity" in html)
            check("%s drops the old Activity head" % label,
                  'class="step-head">Activity' not in html)

            # The note that the pupil can go, and that it sits in the gap
            # between the last step with them and the write-up about them.
            divider = html.find('<div class="steps-divider">')
            after_three = html.find('<div class="step-num">3</div>')
            before_four = html.find('<div class="step-num">4</div>')
            check("%s says step 4 is staff only" % label,
                  divider > 0 and "Step 4 is for staff only" in html)
            check("%s says the pupil need not be present" % label,
                  "do not need to be present" in html)
            check("%s puts the note between steps 3 and 4" % label,
                  after_three < divider < before_four,
                  "3 at %d, note at %d, 4 at %d" % (after_three, divider, before_four))

            # Every line of the old two steps still on the page, in order,
            # and numbered straight through the join.
            source = [ln.strip() for ln
                      in ((week["input_content"] or "") + "\n" + (week["activity"] or "")).split("\n")
                      if ln.strip()]
            shown = step_lines(step_block(html, 2))
            check("%s keeps every plan line" % label, len(shown) == len(source),
                  "%d lines shown, %d in the plan" % (len(shown), len(source)))

            missing = []
            for original, on_page in zip(source, shown):
                # Compare the words after the number: the number is what changed.
                words = original.split(".", 1)[-1].strip()[:45]
                if words and words not in on_page:
                    missing.append(original)
            check("%s keeps the wording" % label, not missing,
                  "first changed: %r" % (missing[0] if missing else ""))

            nums = [int(re.match(r"^(\d+)\.", x).group(1))
                    for x in shown if re.match(r"^\d+\.", x)]
            check("%s numbers the merged step straight through" % label,
                  nums == list(range(1, len(nums) + 1)), nums)

    print("  rendered %d pages (%d staff write-ups)" % (rendered, staff_sessions))

    print("\nThe tips list carries what the three old blocks carried")
    conn = db.get_conn()
    conn.execute("UPDATE enrolments SET current_week=1 WHERE id=1")
    conn.commit()
    conn.close()
    html = body(app.session_form(make_request(
        "GET", "/mentor/session/1", {"enrolment_id": "1"})))
    check("has the tips heading", "Tips for delivering your session today" in html)
    check("carries the not-a-script tip", "a guide, not a script" in html)
    check("points at the session goal", "session goal above" in html)
    check("carries Watch for", "Watch for." in html)
    check("carries For home", "For home." in html)
    check("reminds how to send the family link", "Get the family link" in html)
    check("links to the pupil's profile", "/mentor/pupils/1" in html)
    check("old watch panel gone", "note-panel--watch" not in html)
    check("old print block gone", "print-first-note" not in html)
    check("no For home step left in the flow",
          "For home &mdash; note for the parent" not in html
          and "For home —" not in html.replace("For home.", ""))

    print("\nThe goal and the refusal")
    check("goal still shown", "Session goal" in html)
    check("refusal control present", 'name="refused_to_engage"' in html)
    check("refusal styled red", "color:var(--red); cursor:pointer" in html)

    print()
    if FAILURES:
        print("%d FAILED" % len(FAILURES))
        for f in FAILURES[:15]:
            print("   -", f)
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
