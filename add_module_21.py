#!/usr/bin/env python3
"""Adds module 21, Body image and body confidence, to an existing database.

    python3 add_module_21.py --dry-run
    python3 add_module_21.py --confirm

Course text lives in the database; data/courses_data.js is only the seed file.
seed.py would do this but it deletes every course and week first, which a live
database with enrolments pointing at them cannot survive, and
sync_course_text.py only ever updates a course that already exists. This is the
gap between the two: it adds one course and its weeks, and touches nothing else.

Safe to re-run. If module 21 is already there it reports that and stops, so it
can never produce a second copy. Nothing is deleted or reordered, and
enrolments and session records are never touched.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402

MODULE = 21
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "data", "courses_data.js")


def load_module():
    text = open(DATA, encoding="utf-8").read()
    text = re.sub(r"^module\.exports\s*=\s*", "", text.strip())
    text = re.sub(r";\s*$", "", text)
    for course in json.loads(text):
        if course["num"] == MODULE:
            return course
    sys.exit(f"Module {MODULE} is not in courses_data.js. Nothing changed.")


def main():
    confirm = "--confirm" in sys.argv
    course = load_module()
    conn = db.get_conn()
    try:
        existing = conn.execute(
            "SELECT id, title FROM courses WHERE module_number=?", (MODULE,)).fetchone()
        if existing:
            weeks = conn.execute(
                "SELECT COUNT(*) c FROM weeks WHERE course_id=?",
                (existing["id"],)).fetchone()["c"]
            print(f"Module {MODULE} is already in the database: "
                  f"{existing['title']!r}, {weeks} week(s).")
            print("Nothing changed. Use sync_course_text.py to update its text.")
            return

        print(f"Module {MODULE}: {course['title']}")
        for i, w in enumerate(course["weeks"], start=1):
            kind = "staff write-up" if w.get("staff_only") else "pupil session"
            print(f"  week {i}: {w['title']} ({kind})")
        if not confirm:
            print("\nDry run. Re-run with --confirm to add it.")
            return

        cur = conn.execute(
            """INSERT INTO courses (module_number, title, focus_area, description,
               status, created_by, published_at) VALUES (?,?,?,?,?,?,?)""",
            (course["num"], course["title"],
             course.get("shortName", course["title"]),
             course.get("approachNote", ""), "published", None, db.now()))
        course_id = cur.lastrowid
        for i, w in enumerate(course["weeks"], start=1):
            conn.execute(
                """INSERT INTO weeks (course_id, week_number, title, objective,
                   checkin, input_content, activity, reflect, lookfor, resources,
                   home_activity, staff_only)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (course_id, i, w.get("title", f"Week {i}"), w.get("objective", ""),
                 w.get("checkin", ""), w.get("input", ""), w.get("activity", ""),
                 w.get("reflect", ""), w.get("lookfor", ""),
                 json.dumps(w.get("resources", [])), w.get("home", ""),
                 1 if w.get("staff_only") else 0))
        conn.commit()
        print(f"\nAdded course id {course_id} with {len(course['weeks'])} weeks.")
        print("The resource pack is read from data/resource_packs.json at run time, "
              "so nothing further is needed for the cards.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
