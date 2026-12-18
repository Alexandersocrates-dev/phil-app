"""
Phil - main application.

Real, running web app covering the Phase 1 MVP from Phil_Technical_Build_Spec.docx
section 10: auth and roles, establishment/subscription setup with seat limits,
the course catalogue, pupil enrolment, session recording with the mandatory
safeguarding step and PDF export, progress tracking, automatic certificates,
and the parent/carer view.

Run with: python3 run.py, then open http://localhost:8000
"""

import datetime
import json
import os
import re
import secrets
import sys
import time

import db
import body_map
import thermometer
import auth as authlib
import billing
from framework import Router, Request, Response, render, redirect, pdf_response, make_wsgi_app
from framework import jinja_env as framework_jinja
from pdf import generate as pdfgen

router = Router()
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


def _static_version():
    """A cache-busting stamp derived from the stylesheet's own timestamp.

    Browsers cache /static/style.css hard, so a colour change can sit invisible
    for days on a returning mentor's machine while looking fine to whoever
    deployed it. Deriving the stamp from the file's modification time means it
    changes exactly when the CSS does, with nobody having to remember to bump a
    number. Falls back to a fixed value if the file can't be read, which only
    costs the cache-busting, never the page."""
    try:
        return str(int(os.path.getmtime(os.path.join(STATIC_DIR, "style.css"))))
    except OSError:
        return "1"


# Exposed to every template, so the link tag in base.html needs no per-render
# plumbing and no route has to remember to pass it.
# Five sessions with the pupil, then a sixth the mentor writes alone. Named
# rather than repeated as a literal: it appeared in six places and they would
# have drifted apart.
SESSIONS_PER_COURSE = 6
PUPIL_SESSIONS = 5

framework_jinja.globals["static_v"] = _static_version()
# A bare 1-5 meant whatever the mentor decided it meant that week, so the
# figures were not comparable between mentors or across a course. The stored
# value stays numeric — the impact report measures change as last minus first —
# but nobody picks or reads a number now.
MOOD_LABELS = {
    1: "Very low",
    2: "Low",
    3: "Mixed",
    4: "Settled",
    5: "Bright",
}
# What came back from the session before. Observable in the room, which mood
# also was — but mood moved with whatever lesson the pupil had just left, so it
# described the day rather than the course. This describes the course.
#
# MOOD_LABELS stays below it: sessions recorded before this change hold a mood
# rating, and they are still shown as they were written.
RECALL_LABELS = {
    1: "Nothing came back",
    2: "Needed reminding",
    3: "Recalled it when asked",
    4: "Recalled it unprompted",
    5: "Used it without being asked",
}
ENGAGEMENT_LABELS = {
    1: "Wouldn't take part",
    2: "Took part reluctantly",
    3: "Took part when prompted",
    4: "Took part willingly",
    5: "Led it themselves",
}


def mood_label(value):
    try:
        return MOOD_LABELS.get(int(value), "")
    except (TypeError, ValueError):
        return ""


def recall_label(value):
    try:
        return RECALL_LABELS.get(int(value), "")
    except (TypeError, ValueError):
        return ""


def engagement_label(value):
    try:
        return ENGAGEMENT_LABELS.get(int(value), "")
    except (TypeError, ValueError):
        return ""


# Why a course stopped before its last session. Kept as keys so the impact
# report can count them without depending on the wording shown to a mentor.
END_EARLY_REASONS = {
    "refused": "The pupil persistently refused to engage",
    "left": "The pupil left the school",
    "moved": "Moved to a different form of support",
    "other": "Another reason",
}


framework_jinja.globals["END_EARLY_REASONS"] = END_EARLY_REASONS
framework_jinja.globals["MOOD_LABELS"] = MOOD_LABELS
framework_jinja.globals["ENGAGEMENT_LABELS"] = ENGAGEMENT_LABELS
framework_jinja.globals["RECALL_LABELS"] = RECALL_LABELS
framework_jinja.filters["recall_label"] = recall_label
framework_jinja.filters["mood_label"] = mood_label
framework_jinja.filters["engagement_label"] = engagement_label
framework_jinja.globals["sessions_total"] = SESSIONS_PER_COURSE


# How long a counted catalogue size is reused before being looked up again.
# Courses are added once or twice a year, so this is about not running a query
# on every marketing page view rather than about freshness.
_COURSE_COUNT_TTL = 300
_course_count = {"n": None, "at": 0.0}


def courses_total():
    """How many courses a school can enrol a pupil onto.

    Counted rather than written into the templates. "Twenty courses" was in six
    of them, so the catalogue growing to twenty-one made every one of them wrong
    at once, including the session page, which read "Course 21 of 20".
    """
    now = time.monotonic()
    if _course_count["n"] is None or now - _course_count["at"] > _COURSE_COUNT_TTL:
        conn = db.get_conn()
        try:
            _course_count["n"] = conn.execute(
                "SELECT COUNT(*) FROM courses WHERE status='published'").fetchone()[0]
        finally:
            conn.close()
        _course_count["at"] = now
    return _course_count["n"]


framework_jinja.globals["courses_total"] = courses_total


def uk_date(value):
    """2026-09-07 as 07/09/2026. Anything unparseable is returned untouched."""
    if not value:
        return ""
    try:
        return datetime.date.fromisoformat(str(value)[:10]).strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        return value


def uk_date_long(value):
    """2026-09-07 as 7 September 2026, for headings and certificates."""
    if not value:
        return ""
    try:
        d = datetime.date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return value
    return "%d %s %d" % (d.day, d.strftime("%B"), d.year)


URN_HELP = ("Either the six-digit URN or the seven-digit DfE number "
            "(local authority code and establishment number, e.g. 302/5407). "
            "Both are on your school's GOV.UK Get Information About Schools page.")


def clean_urn(value):
    """Normalises a school's DfE identifier, or returns None if it is not one.

    Schools are identified two ways and know them to different degrees:

      URN      six digits, unique nationally
      LAESTAB  seven digits, a three-digit local authority code and a
               four-digit establishment number, usually written 302/5407

    Both are accepted, because a school office is as likely to have one as the
    other and refusing the one they have in front of them helps nobody. They
    cannot be confused with each other: the lengths differ, so a stored value
    is unambiguous.

    Punctuation and spaces are stripped first, so "302/5407", "302 5407" and
    "URN 137285" all work.
    """
    if not value:
        return None
    digits = re.sub(r"\D", "", str(value))
    return digits if len(digits) in (6, 7) else None


def urn_label(value):
    """Says which kind of identifier a stored value is, for display."""
    if not value:
        return ""
    return "URN" if len(str(value)) == 6 else "DfE number"


def person_name(value):
    """Capitalises a name however it was typed, without flattening real ones.

    Schools type names in a hurry: "sharon mcgovern", "JIMMY BULLARD". Plain
    title case gets the common cases right and the rest wrong — Mcgovern,
    O'brien, Anne-marie — and those are people's names, so the ones it breaks
    are the ones that matter.

    A name already containing an interior capital is left exactly as written:
    if someone typed "McGovern" or "van der Berg", they know better than this
    function does.
    """
    if not value:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    # Someone has already cased this deliberately.
    if any(ch.isupper() for ch in text[1:]) and not text.isupper():
        return text

    def cap(word):
        if not word:
            return word
        low = word.lower()
        # Particles stay lower case inside a name: van der Berg, de Souza.
        if low in ("van", "der", "den", "de", "du", "da", "di", "del", "della",
                   "la", "le", "bin", "ibn", "of", "the"):
            return low
        for prefix in ("mac", "mc", "o'", "d'"):
            if low.startswith(prefix) and len(low) > len(prefix):
                rest = low[len(prefix):]
                return prefix[:-1].capitalize() + prefix[-1] + rest.capitalize() \
                    if prefix.endswith("'") else prefix.capitalize() + rest.capitalize()
        return low[0].upper() + low[1:]

    # Split on spaces and hyphens, keeping the hyphens: Anne-Marie, Smith-Jones.
    out = []
    for chunk in text.split(" "):
        out.append("-".join(cap(p) for p in chunk.split("-")))
    name = " ".join(w for w in out if w)
    # A particle is only lower case inside a name, never at the start.
    return name[0].upper() + name[1:] if name else name


def year_group(value):
    """"9" as "Year 9", but "Reception" left alone.

    Schools type all sorts into this field — 9, Year 9, Reception, Nursery,
    Sixth form — so the word is added only when the value is a bare number.
    Anything a human has already written stays exactly as they wrote it.
    """
    if value is None:
        return ""
    text = str(value).strip()
    return f"Year {text}" if text.isdigit() else text


def sentence(value):
    """Capitalise the first letter and leave the rest alone.

    Jinja's own capitalize lowercases everything after the first character,
    which would turn a mentor's note about "PE on Tuesday" into "Pe on
    tuesday". This only touches the first letter, so names, acronyms and
    subjects survive.
    """
    text = (value or "").strip()
    if not text:
        return text
    # Leave a lower-then-upper opening alone: iPad, eSafety, iMessage. Rare in
    # a mentor's note, but "IPad taken off him" would be worse than not trying.
    if len(text) > 1 and text[0].islower() and text[1].isupper():
        return text
    return text[:1].upper() + text[1:]


framework_jinja.filters["sentence"] = sentence
framework_jinja.filters["year_group"] = year_group
framework_jinja.filters["person_name"] = person_name
framework_jinja.filters["urn_kind"] = urn_label
framework_jinja.filters["uk_date"] = uk_date
framework_jinja.filters["uk_date_long"] = uk_date_long
framework_jinja.globals["pupil_sessions"] = PUPIL_SESSIONS
RESOURCE_PACKS_PATH = os.path.join(os.path.dirname(__file__), "data", "resource_packs.json")
_resource_packs_cache = None
_courses_data_cache = None
COURSES_DATA_PATH = os.path.join(os.path.dirname(__file__), "data", "courses_data.js")


SESSION_STEPS = ("checkin", "input", "activity", "reflect", "home")
_STEP_TEXT_FIELD = {"checkin": "checkin", "input": "input_content",
                    "activity": "activity", "reflect": "reflect", "home": "home_activity"}
_RESOURCE_STOPWORDS = {"template", "card", "cards", "sheet", "handout", "set", "options",
                       "note", "notes", "plan", "chart", "log", "the", "and", "for", "my"}


def _stem(word):
    """Crude suffix stripping, enough to match a resource name against the prose
    that introduces it. "Calm-down strategy cards" has to match "practical
    calming strategies", which exact-word matching misses entirely."""
    for suffix in ("ing", "ies", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            base = word[: -len(suffix)]
            return base + "y" if suffix == "ies" else base
    return word


def _resource_keywords(name):
    return {_stem(w) for w in re.findall(r"[a-z]+", (name or "").lower())
            if w not in _RESOURCE_STOPWORDS and len(w) > 2}


_PRODUCE = re.compile(
    r"\b(show|get out|lay out|open|deal|hand (them|him|her)|bring out|read out)\b[^.]{0,40}",
    re.I)


def _explicitly_produced_at(keywords, texts):
    """The earliest step whose text tells the mentor to produce this resource.

    Only counts when the instruction and the resource's own words are in the
    same sentence, so "show the anger thermometer" pins it but a later passing
    mention of "thermometer" does not.
    """
    if not keywords:
        return None
    for step in SESSION_STEPS:
        if step == "home":
            continue
        for line in (texts[step] or "").split("\n"):
            for match in _PRODUCE.finditer(line):
                tail = line[match.start():match.start() + 90]
                if len(keywords & _resource_keywords(tail)) >= min(2, len(keywords)):
                    return step
    return None


def assign_resources_to_steps(week, items):
    """Works out which step of the session each resource belongs to, so it can be
    shown at the point of use rather than in a list at the top.

    Nothing in the data records this, but the step text names its own resources:
    'agree to track one trigger using a simple tally on a card' is what places
    the tally card at Reflect. Matching on the distinctive words in the resource
    name recovers that. Anything with no clear match goes to Activity, which is
    where most resources are used and where a mentor would look first."""
    texts = {step: (week.get(_STEP_TEXT_FIELD[step]) or "") for step in SESSION_STEPS}
    by_step = {step: [] for step in SESSION_STEPS}
    for item in items:
        keywords = _resource_keywords(item.get("name"))
        # An instruction to produce the sheet beats any amount of scoring. A step
        # that says "show the anger thermometer" needs the thermometer there;
        # scoring sent it to whichever step happened to mention it most, so the
        # mentor was told to show something that appeared two steps later.
        # Only for reference material. A sheet the pupil writes on still goes
        # where it is filled: "show the tally card" in the input would otherwise
        # put it above the instruction that fills it, and the mentor scrolls back.
        fill_in = bool(item.get("table") or item.get("form") or item.get("checklist"))
        explicit = None if fill_in else _explicitly_produced_at(keywords, texts)
        if explicit:
            by_step[explicit].append(item)
            continue
        scores = {step: len(keywords & _resource_keywords(texts[step])) for step in SESSION_STEPS}
        matched = [step for step in SESSION_STEPS if scores[step]]
        if not matched:
            by_step["activity"].append(item)
            continue
        # A sheet the pupil writes on goes to the LAST step that mentions it —
        # the one where it gets filled in. Placing it at the best-scoring step
        # put it above the instruction that used it, so a mentor reading the
        # activity had to scroll back up to the input step to tick a box.
        # Reference material a mentor only shows stays at its strongest match,
        # which is where it's introduced.
        # Strongest match wins, and a tie goes to the later step — the one where
        # it's actually handled rather than merely introduced. Taking the last
        # match outright was too crude: "what's the earliest sign your body
        # gives you?" matched one word of "Body map handout" and dragged the
        # sheet into Reflect.
        #
        # The take-home step never owns a resource, whatever kind it is. That
        # happens after the session, so a sheet landing there disappears from
        # the part of the page the mentor works through.
        # If the take-home line is the only mention, the resource still belongs
        # in the session — at the end of the activity, where a mentor will see
        # it — rather than below the whole page.
        in_session = [s for s in matched if s != "home"] or ["activity"]
        by_step[max(in_session, key=lambda s: (scores[s], SESSION_STEPS.index(s)))].append(item)
    return by_step


_PHYSICAL = re.compile(
    r"\b(sorts?|sorting|sorted|lay (out|it out|them out)|deals?|dealt|piles?|shuffle|"
    r"cut out|spread|places? (each|them|it|their picks)|"
    r"puts? (them|their picks|the picks) in order|matche?s? (each|the|them))\b", re.I)


def mark_what_needs_printing(week, items):
    """Flag the cards a mentor has to print and cut before the session.

    Sorting into piles, dealing, laying out and matching cannot be done on a
    screen. These were labelled "use on screen", so a mentor would arrive
    without the one thing the activity needs.
    """
    lines = []
    for field in ("input_content", "activity"):
        lines += [ln for ln in (week.get(field) or "").split("\n") if ln.strip()]
    for item in items:
        if not item.get("cards"):
            continue
        keywords = _resource_keywords(item.get("name"))
        if not keywords:
            continue
        for line in lines:
            if not _PHYSICAL.search(line):
                continue
            # the verb and the resource have to be in the same instruction
            # One word is enough here: the instruction has already been narrowed
            # to a physical one, and "sort the cards" plainly means these cards.
            if keywords & _resource_keywords(line):
                item["print_first"] = True
                break
    return items


def attach_figures(items):
    """Give a body-map or thermometer resource the geometry both renderers draw from."""
    for item in items:
        if body_map.is_body_map(item):
            rows = (item.get("checklist") or {}).get("items") or []
            item["figure_points"] = body_map.points_for(rows)
            item["figure_parts"] = body_map.PARTS
            item["figure_view"] = (body_map.VIEW_W, body_map.VIEW_H)
        # The thermometer needs nothing from the item - the tube is the same
        # picture every time - so it gets the finished SVG plus the bands for
        # the level names beside it. The uid keeps two figures on one page from
        # sharing a clipPath id.
        if thermometer.is_thermometer(item):
            item["therm_svg"] = thermometer.svg(uid="therm-%s" % item.get("slug", ""))
            item["therm_bands"] = thermometer.bands()
    return items


def assign_resources_to_lines(week, items):
    """Which numbered instruction each resource belongs under.

    assign_resources_to_steps gets a resource to the right step; this gets it to
    the right line within it. A session that says "1. Show the anger cycle
    diagram ... 4. Use the body map handout" should show each sheet under the
    instruction that calls for it, in that order — otherwise both land in a heap
    at the foot of the step and a mentor reads step 1 while looking at step 4's
    handout.

    Returns, per step: the numbered lines, each with the resources that belong
    to it, and any leftovers that matched the step but no particular line.
    """
    out = {}
    for step in SESSION_STEPS:
        text = (week.get(_STEP_TEXT_FIELD[step]) or "")
        lines = [ln for ln in text.split("\n") if ln.strip()]
        step_items = [i for i in items if i.get("_step") == step]
        placed = {}
        leftover = []
        for item in step_items:
            keywords = _resource_keywords(item.get("name"))
            best, best_score = None, 0
            for n, line in enumerate(lines):
                score = len(keywords & _resource_keywords(line))
                if score > best_score:
                    best, best_score = n, score
            if best is None:
                leftover.append(item)
            else:
                placed.setdefault(best, []).append(item)
        # Keyed "resources", never "items": in a template dict.items is the
        # built-in method, so ln.items hands Jinja a method rather than a list
        # and the page dies with "object is not iterable".
        out[step] = {
            "lines": [{"text": ln, "resources": placed.get(n, [])}
                      for n, ln in enumerate(lines)],
            "leftover": leftover,
        }
    return out


TEACH_STEP = "teach"


def merge_teaching_step(groups):
    """Fold Input and Activity into one step, numbered straight through.

    They were a teaching half and a doing half, and mentors crossed between
    them constantly: explaining runs into the sheet and the sheet prompts more
    explaining. The two note boxes were getting the same answer written twice,
    which is a sign the split was in the plan and not in the room.

    Numbering is redone across the join, because left alone the merged step
    reads 1,2,3,4,1,2,3,4 and looks like the page has repeated itself.

    The original "input" and "activity" groups stay where they are. The staff
    write-up in the final session still shows them separately, and so do the
    records saved before this change."""
    merged = {"lines": [], "leftover": []}
    number = 0
    for step in ("input", "activity"):
        group = groups.get(step) or {"lines": [], "leftover": []}
        for line in group["lines"]:
            text = line["text"]
            body = text.lstrip()
            head = body.split(".", 1)
            # Only a line that already carries its own number is renumbered.
            # A plain sentence ("Explain that triggers are personal.") splits
            # on its full stop too, so the digit test is what tells them apart.
            if len(head) == 2 and head[0].isdigit():
                number += 1
                indent = text[:len(text) - len(body)]
                text = "%s%d.%s" % (indent, number, head[1])
            merged["lines"].append({"text": text, "resources": line["resources"]})
        merged["leftover"].extend(group["leftover"])
    groups[TEACH_STEP] = merged
    return groups


def resource_slug(name):
    """A stable key for a resource, so entries survive a rename of the display
    text. Deliberately not the display name."""
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:60]


def resource_work_for(conn, enrolment_id, week_id):
    """The pupil's written work, grouped by resource and formatted for the PDF.

    Shape matters here. A tally printed as a flat list of cells is unreadable —
    it has to come out as rows. A ticked checklist has to print what was ticked,
    not the word "yes"."""
    rows = conn.execute(
        """SELECT resource_slug, field_key, value FROM resource_entries
           WHERE enrolment_id=? AND week_id=? ORDER BY resource_slug, field_key""",
        (enrolment_id, week_id)).fetchall()
    if not rows:
        return []

    items = {}
    for pack in _load_resource_packs().values():
        for item in pack.get("items", []):
            items[resource_slug(item.get("name"))] = item

    by_slug = {}
    for row in rows:
        by_slug.setdefault(row["resource_slug"], {})[row["field_key"]] = row["value"]

    out = []
    for slug, fields in by_slug.items():
        item = items.get(slug, {})
        name = item.get("name") or slug.replace("-", " ").capitalize()
        lines = []

        # Table cells come back as t<row>_<col>; rebuild the rows so a tally
        # reads across rather than down.
        table_rows = {}
        for key, value in fields.items():
            if key.startswith("t"):
                try:
                    r, c = key[1:].split("_")
                    table_rows.setdefault(int(r), {})[int(c)] = value
                except ValueError:
                    continue
        table = item.get("table") or {}
        headers = table.get("headers") or []
        for r in sorted(table_rows):
            cells = table_rows[r]
            # Include the printed cells around what was written, so a row that
            # was partly pre-filled still makes sense.
            source = (table.get("rows") or [])
            width = len(source[r]) if r < len(source) else (max(cells) + 1)
            parts = []
            for c in range(width):
                value = cells.get(c) or (source[r][c] if r < len(source) and c < len(source[r]) else "")
                if value:
                    label = headers[c] if c < len(headers) else ""
                    parts.append(f"{label}: {value}" if label and len(headers) > 2 else value)
            if parts:
                lines.append("  \u00b7  ".join(parts))

        # Plan fields: print the question with the answer.
        form_fields = (item.get("form") or {}).get("fields") or []
        for key in sorted(k for k in fields if k.startswith("f")):
            try:
                i = int(key[1:])
            except ValueError:
                continue
            label = form_fields[i] if i < len(form_fields) else "Answer"
            lines.append(f"{label}: {fields[key]}")

        # Checklists and pickable scale cards: print what was chosen, not the
        # word "yes". Both store the same c<n> keys, so a scale card that isn't
        # resolved here drops out of the report entirely.
        check_items = (item.get("checklist") or {}).get("items") or []
        card_titles = [c.get("title") or "" for c in (item.get("cards") or [])]
        labels = check_items or card_titles
        ticked = []
        for key in sorted(k for k in fields if k.startswith("c")):
            try:
                i = int(key[1:])
            except ValueError:
                continue
            if i < len(labels) and str(fields[key]).strip():
                ticked.append(labels[i])
        if ticked:
            lines.append(("Chose: " if card_titles and not check_items else "Ticked: ")
                         + ", ".join(ticked))

        # Editable cards: the pupil's own words, against the card they wrote on.
        for key in sorted(k for k in fields if k.startswith("e") and k[1:].isdigit()):
            i = int(key[1:])
            if i < len(card_titles) and str(fields[key]).strip():
                lines.append(f"{card_titles[i]}: {fields[key].strip()}")

        if lines:
            out.append((name, lines))
    return sorted(out)


def resource_entries_for(conn, enrolment_id, week_id):
    """Everything written on this week's resources, as {slug: {field: value}}."""
    rows = conn.execute(
        """SELECT resource_slug, field_key, value FROM resource_entries
           WHERE enrolment_id=? AND week_id=?""",
        (enrolment_id, week_id)).fetchall()
    out = {}
    for row in rows:
        out.setdefault(row["resource_slug"], {})[row["field_key"]] = row["value"]
    return out


def earlier_entries_for(conn, enrolment_id, week_id, slugs):
    """What was written on the same sheet in an earlier session.

    Entries are stored per week, so a sheet that reappears — the mood scale in
    weeks one and five, the worry thermometer throughout — came up blank the
    second time. The instruction says "put both numbers side by side", which a
    mentor can't do without the first one in front of them.
    """
    if not slugs:
        return {}
    marks = ",".join("?" for _ in slugs)
    rows = conn.execute(
        f"""SELECT re.resource_slug, re.field_key, re.value, w.week_number
            FROM resource_entries re
            JOIN weeks w ON w.id = re.week_id
            WHERE re.enrolment_id = ?
              AND re.resource_slug IN ({marks})
              AND w.week_number < (SELECT week_number FROM weeks WHERE id = ?)
            ORDER BY w.week_number""",
        (enrolment_id, *slugs, week_id)).fetchall()
    out = {}
    for r in rows:
        if not (r["value"] or "").strip():
            continue
        out.setdefault(r["resource_slug"], {}).setdefault(r["week_number"], {})[
            r["field_key"]] = r["value"]
    return out


def attach_earlier_entries(conn, enrolment_id, week_id, items):
    """Give each resource the record of what was written on it before."""
    found = earlier_entries_for(conn, enrolment_id, week_id,
                                [i.get("slug") for i in items if i.get("slug")])
    for item in items:
        prior = found.get(item.get("slug"))
        if not prior:
            continue
        # Most recent earlier session only: two columns is a comparison, five is
        # a table nobody reads mid-session.
        wk = max(prior)
        item["earlier_week"] = wk
        item["earlier_values"] = _readable_entries(item, prior[wk])
        # The raw field keys as well, so a table can show each earlier answer in
        # the cell it was written in. A flat strip under the sheet asks a mentor
        # to match five readings to five rows by eye; the grid already has a
        # column for it.
        item["earlier_fields"] = dict(prior[wk])
        if item.get("table") and all(k.startswith("t") for k in prior[wk]):
            # Every earlier answer has a cell to sit in, so the strip would
            # repeat what the table already shows.
            item["earlier_in_table"] = True
    return items


def _readable_entries(item, values):
    """Turn stored field keys back into something a mentor can read.

    A tick list stores {"c2": "yes"}, so printing the values gives "yes". What
    the mentor needs is which row was ticked.
    """
    rows = (item.get("checklist") or {}).get("items") or []
    # A card set stores the same c<n> keys, so resolve those to the card's title
    # rather than printing the stored "yes".
    cards = [c.get("title") or "" for c in (item.get("cards") or [])]
    labels = rows or cards
    out = []
    for key, value in sorted(values.items()):
        if key.startswith("e") and key[1:].isdigit() and cards:
            # An editable card: show what they wrote, not the card's own title.
            index = int(key[1:])
            if str(value).strip():
                label = cards[index] if index < len(cards) else ""
                out.append(f"{label}: {value.strip()}" if label else value.strip())
        elif key.startswith("c") and key[1:].isdigit() and labels:
            index = int(key[1:])
            if index < len(labels) and str(value).lower() in ("yes", "on", "true", "1"):
                out.append(labels[index])
        elif str(value).strip():
            out.append(str(value).strip())
    return out


# Two sessions are written from everything that came before: the last one with
# the pupil, where the plan is filled in, and the staff write-up, where it is
# turned into something another teacher can use. The write-up asks the mentor
# for the pupil's triggers, what worked and their own words — all of which live
# on sheets from earlier sessions.
#
# Keying this off wording was brittle: trimming the word "recap" out of the
# session text silently switched the panel off.
def _asks_for_a_recap(week, week_number, sessions_total):
    """The last session with the pupil, and the staff write-up after it."""
    total = sessions_total or 6
    return bool(week_number) and week_number >= total - 1


def work_so_far(conn, enrolment_id, module_number, before_week_number):
    """Everything the pupil has written on their sheets in earlier sessions.

    The final session opens by recapping the whole course, and several modules
    ask the mentor to remind the pupil what they chose in week three. Without
    this the mentor is recapping from memory, or the pupil is asked to remember
    a decision they made a month ago.

    Returns [{"week": 3, "summary": "Check-in: ...", "sheets": [{"name": ...,
    "answers": [...]}]}] in session order. The key is "answers", not "values":
    dict.values is a builtin, so a template reading row.values gets the method,
    not the data.

    Sheets alone left the panel saying "nothing recorded" for every session of a
    course where the work happened in conversation, which is most of them. The
    mentor's own summary of each session is the record in that case, so it goes
    in the row too.
    """
    rows = conn.execute(
        """SELECT re.resource_slug, re.field_key, re.value, w.week_number
           FROM resource_entries re
           JOIN weeks w ON w.id = re.week_id
           WHERE re.enrolment_id = ? AND w.week_number < ?
           ORDER BY w.week_number""",
        (enrolment_id, before_week_number)).fetchall()
    # Which sessions have actually been run. A session with nothing recorded was
    # simply skipped in this list, so a mentor could not tell "nothing was
    # written on the sheets" from "this panel is broken" — and the write-up asks
    # where the pupil was at the start, which is session one.
    done = [r["week_number"] for r in conn.execute(
        """SELECT w.week_number FROM session_records r
           JOIN weeks w ON w.id = r.week_id
           WHERE r.enrolment_id = ? AND w.week_number < ?
           ORDER BY w.week_number""",
        (enrolment_id, before_week_number)).fetchall()]

    # slug -> the pack item, so a stored slug can be shown with its real name
    # and its tick labels resolved.
    packs = _load_resource_packs()
    entry = packs.get(str(module_number).zfill(2)) or {}
    items = entry["items"] if isinstance(entry, dict) and "items" in entry else entry
    by_slug = {resource_slug(i["name"]): i for i in (items or [])}
    for i in (items or []):
        for alias in (i.get("aliases") or []):
            by_slug.setdefault(resource_slug(alias), i)

    grouped = {}
    for r in rows:
        if not (r["value"] or "").strip():
            continue
        grouped.setdefault((r["week_number"], r["resource_slug"]), {})[
            r["field_key"]] = r["value"]

    # What the mentor wrote up for each earlier session.
    summaries = {r["week_number"]: (r["what_happened"] or "").strip()
                 for r in conn.execute(
        """SELECT w.week_number, r.what_happened
           FROM session_records r
           JOIN weeks w ON w.id = r.week_id
           WHERE r.enrolment_id = ? AND w.week_number < ?
           ORDER BY w.week_number""",
        (enrolment_id, before_week_number)).fetchall()}

    sheets = {}
    for (week_number, slug), values in sorted(grouped.items()):
        item = by_slug.get(slug)
        readable = _readable_entries(item or {}, values)
        if not readable:
            continue
        sheets.setdefault(week_number, []).append(
            {"name": (item or {}).get("name") or slug.replace("-", " "),
             "answers": readable})

    out = []
    for week_number in sorted(set(done) | set(sheets) | set(summaries)):
        rows = sheets.get(week_number) or []
        summary = summaries.get(week_number) or ""
        out.append({"week": week_number,
                    "summary": summary,
                    "sheets": rows,
                    # A session that was run but produced neither still says so,
                    # rather than vanishing from the list.
                    "nothing_recorded": not summary and not rows})
    return out


_COMPARE_LINE = re.compile(
    r"\b(is that different|what's different|compare|beside|next to this week|"
    r"has it changed|what has changed)\b", re.I)


def move_earlier_to_comparison(week):
    """Show the earlier answer at the line that asks for the comparison.

    On the card it sits beside the blank sheet, which is where the pupil is
    answering now. The mentor needs it one line later, when they ask whether
    anything has changed.
    """
    for step, group in (week.get("resource_lines") or {}).items():
        carried = [it for it in (group.get("lines") and
                                 [r for ln in group["lines"] for r in ln["resources"]] or [])
                   if it.get("earlier_values")]
        carried += [it for it in (group.get("leftover") or []) if it.get("earlier_values")]
        if not carried:
            continue
        target = next((ln for ln in group["lines"]
                       if _COMPARE_LINE.search(ln.get("text") or "")), None)
        if target is None:
            continue
        target["earlier"] = [{"week": it["earlier_week"], "name": it["name"],
                              "answers": it["earlier_values"]} for it in carried]
        for it in carried:
            it.pop("earlier_values", None)
    return week


def save_resource_entries(conn, enrolment_id, week_id, request, user_id):
    """Stores what was typed into a resource this session.

    Fields arrive named res__<slug>__<field>. An empty value deletes the row
    rather than storing a blank, so a cleared cell doesn't linger as data and
    the table only holds what a pupil actually wrote."""
    saved = 0
    for name, values in request.form.items():
        if not name.startswith("res__"):
            continue
        parts = name.split("__", 2)
        if len(parts) != 3:
            continue
        _, slug, field_key = parts
        value = (values[0] if isinstance(values, list) else values or "").strip()
        if value:
            conn.execute(
                """INSERT INTO resource_entries
                   (enrolment_id, week_id, resource_slug, field_key, value, updated_by, updated_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(enrolment_id, week_id, resource_slug, field_key)
                   DO UPDATE SET value=excluded.value, updated_by=excluded.updated_by,
                                 updated_at=excluded.updated_at""",
                (enrolment_id, week_id, slug, field_key, value, user_id, db.now()))
            saved += 1
        else:
            conn.execute(
                """DELETE FROM resource_entries
                   WHERE enrolment_id=? AND week_id=? AND resource_slug=? AND field_key=?""",
                (enrolment_id, week_id, slug, field_key))
    return saved


def resource_items_for(module_number, resource_names):
    """Returns the full pack entries for a list of resource names, in the order
    the week lists them. Names are matched loosely because a week's list and the
    pack are maintained separately; an exact-match requirement would fail
    silently on a stray capital and show the mentor nothing."""
    packs = _load_resource_packs()
    entry = packs.get(str(module_number).zfill(2)) or {}
    # A week and a pack are edited separately, so the same sheet ends up with two
    # names: "Trigger list" in the pack, "Trigger list template" in the week. An
    # item's aliases carry those alternatives, so a rewording never silently
    # leaves a mentor with a resource that has no content behind it.
    by_name = {}
    for item in entry.get("items", []):
        by_name[_norm_resource(item.get("name"))] = item
        for alias in item.get("aliases", []):
            by_name.setdefault(_norm_resource(alias), item)
    out = []
    for name in resource_names or []:
        item = by_name.get(_norm_resource(name))
        if item:
            # The slug keys anything a pupil writes on this resource, so it comes
            # from the pack's own name rather than the week's wording — the two
            # differ, and entries must not move when a week is reworded.
            # A pack item may pin its own slug. Renaming a resource would
            # otherwise change the slug and orphan everything a pupil had
            # already written on it.
            out.append(dict(item, slug=item.get("slug")
                            or resource_slug(item.get("name"))))
    return out


def _load_courses_data():
    """The course source file, for the parts of a course shown publicly.

    The database holds the session text a mentor delivers; this file also holds
    the signs, aims and approach note, which the sync script does not copy
    across because nothing in the app needed them until now. Read from the file
    and cached, as the resource packs are.
    """
    global _courses_data_cache
    if _courses_data_cache is None:
        try:
            with open(COURSES_DATA_PATH, "r", encoding="utf-8") as fh:
                text = fh.read()
            match = re.search(r"=\s*(\[.*\])\s*;?\s*$", text, re.S)
            _courses_data_cache = json.loads(match.group(1) if match else text)
        except (OSError, ValueError, AttributeError):
            # A public page missing its detail is worth far less than a crash,
            # so a malformed file degrades to an empty list.
            _courses_data_cache = []
    return _courses_data_cache


def _load_resource_packs():
    global _resource_packs_cache
    if _resource_packs_cache is None:
        with open(RESOURCE_PACKS_PATH, "r", encoding="utf-8") as f:
            _resource_packs_cache = json.load(f)
    return _resource_packs_cache


LEGAL_DOCS_PATH = os.path.join(os.path.dirname(__file__), "data", "legal_docs.json")
_legal_docs_cache = None


def _load_legal_docs():
    global _legal_docs_cache
    if _legal_docs_cache is None:
        with open(LEGAL_DOCS_PATH, "r", encoding="utf-8") as f:
            _legal_docs_cache = json.load(f)
    return _legal_docs_cache



# How long a pupil with nothing running stays on their mentor's home page.
# Long enough to finish the write-up, issue the certificate and hold the
# follow-up chat; short enough that the page stays a list of current work
# rather than a record of everyone ever mentored. They remain findable in
# the mentor's pupil list afterwards, and reappear here if enrolled again.
INACTIVE_LIST_DAYS = 21

PILOT_DAYS = 21


# ---------------------------------------------------------------- helpers --

def current_user(request):
    conn = db.get_conn()
    try:
        token = request.cookie(authlib.SESSION_COOKIE)
        return authlib.user_from_token(conn, token)
    finally:
        conn.close()


def home_for(user):
    """Where this user's home page is.

    The same map was written out by hand in four places. A page that needs to
    send someone home should not have to know the role table.

    Takes a dict or a sqlite3.Row. Row supports ["role"] but not .get(), and
    the sign-in routes hand this a Row straight from authenticate().
    """
    role = None
    if user is not None:
        try:
            role = user["role"]
        except (KeyError, IndexError):
            role = None
    return {"admin": "/admin", "mentor": "/mentor",
            "parent_carer": "/parent", "phil_staff": "/staff"}.get(role, "/")


def unread_notification_count(conn, user):
    if user["role"] == "phil_staff":
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM notifications WHERE recipient='phil_staff' AND status='unread'"
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM notifications WHERE recipient=? AND establishment_id=? AND status='unread'",
            (user["role"], user["establishment_id"]),
        ).fetchone()
    return row["c"] if row else 0


# Two-factor is required for anyone who can see a pupil's record: mentors,
# admins and Phil staff. Parents and carers are outside it deliberately — they
# see only their own child, and requiring an authenticator app of every family
# would put a wall in front of the people least able to get past it. If that
# should change, add "parent_carer" here and nothing else needs touching.
TWOFA_REQUIRED_ROLES = {"admin", "mentor", "phil_staff"}

def twofa_outstanding(conn, user):
    """True if this user must set two-factor up before going any further."""
    return (user["role"] in TWOFA_REQUIRED_ROLES
            and not authlib.twofa_enabled(conn, user["id"]))


def require(request, roles=None, setting_up_twofa=False, accepting_agreement=False):
    """Returns the user row (as a dict, with unread_notifications attached), or a redirect Response if not authorised.

    setting_up_twofa exempts the two-factor pages themselves from the two-factor
    requirement, which would otherwise redirect them to themselves for ever. It
    is a flag on the handler rather than a list of URL paths, so a route that
    moves cannot quietly fall out of the exemption or into it.
    """
    user = current_user(request)
    if not user:
        return None, redirect("/login")
    if roles and user["role"] not in roles:
        # A signed-in person who lands somewhere their role can't go is almost
        # always looking at a stale page, or has switched accounts in another
        # tab. Sending them to their own home explains itself; a bare 403 with
        # no navigation looks like the app has broken.
        home = {"admin": "/admin", "mentor": "/mentor",
                "parent_carer": "/parent", "phil_staff": "/staff"}.get(user["role"])
        if home:
            return None, with_flash(
                home, "That area isn't available to your account. "
                      "If you've just switched accounts, this is the right place for "
                      f"{user['name']}.", "error")
        return None, Response("Not authorised for this area.", status="403 Forbidden")
    user = dict(user)
    conn = db.get_conn()
    try:
        if user["role"] != "phil_staff" and user["establishment_id"]:
            estab = conn.execute("SELECT status FROM establishments WHERE id=?",
                                  (user["establishment_id"],)).fetchone()
            if estab and estab["status"] == "suspended":
                return None, Response(
                    "This establishment's access has been suspended. Contact Phil support to resolve this.",
                    status="403 Forbidden")
        user["unread_notifications"] = unread_notification_count(conn, user)
        # Enforced here rather than at sign-in, because sessions last a
        # fortnight: without this, everyone already signed in would carry on
        # without a second factor until their cookie ran out.
        if not setting_up_twofa and twofa_outstanding(conn, user):
            return None, with_flash(
                "/account/two-factor",
                "Phil now needs two-factor authentication on every staff account. "
                "It takes a minute to set up, and then you're back to normal.", "error")
        # The data processing agreement, put in front of an admin the next time
        # they sign in rather than left to a banner they may scroll past. Only
        # admins, because they are the only people who can accept it.
        #
        # accepting_agreement exempts the agreement pages themselves, exactly as
        # setting_up_twofa exempts the two-factor pages: a flag on the handler
        # rather than a list of URLs, so a route that moves cannot quietly fall
        # out of the exemption or into it.
        if (not accepting_agreement and user["role"] == "admin"
                and _agreement_prompt_due(conn, user)):
            return None, redirect("/admin/data-agreement")
    finally:
        conn.close()
    return user, None


def stripe_field(obj, key, default=None):
    """Reads one field from a Stripe API object.

    Stripe's objects are not dicts and, in this version of the library, expose
    no .get() at all: attribute lookup falls through to __getattr__, which
    raises AttributeError(key), and item access raises KeyError for a missing
    key. So neither obj.get(key) nor a bare obj[key] is safe. This tries item
    access, then attribute access, and returns the default rather than raising,
    which is what a webhook handler wants: a missing optional field should
    never turn a real payment into a 500."""
    try:
        value = obj[key]
    except (KeyError, TypeError, AttributeError):
        value = getattr(obj, key, None)
    return default if value is None else value


# How much of a course each kind of visitor may see. A five-session course is
# the deliverable, so it is released in step with what someone has committed to.
WEEKS_VISITOR = 1   # not signed in: enough to judge quality
WEEKS_PILOT = 3     # a 21-day pilot, so three sessions: one per week of trial
WEEKS_FULL = 99     # a paid plan: everything


def weeks_allowed(user):
    """Returns how many weeks of any course this user may see in full.

    Reads the live subscription every time rather than caching anything, so a
    pilot that converts to paid unlocks the rest immediately, with no extra
    step for anyone to remember."""
    if not user:
        return WEEKS_VISITOR
    # current_user() returns a sqlite3.Row and require() returns a dict. Both
    # support ["key"]; only the dict supports .get(), so index, never .get().
    if user["role"] == "phil_staff":
        return WEEKS_FULL
    if not user["establishment_id"]:
        return WEEKS_VISITOR
    conn = db.get_conn()
    try:
        sub = conn.execute(
            """SELECT plan_type, status FROM subscriptions
               WHERE establishment_id=? ORDER BY id DESC LIMIT 1""",
            (user["establishment_id"],),
        ).fetchone()
    finally:
        conn.close()
    if not sub:
        return WEEKS_VISITOR
    if sub["plan_type"] == "pilot":
        return WEEKS_PILOT
    return WEEKS_FULL if sub["status"] == "active" else WEEKS_PILOT


def weeks_for_pack(conn, course_id, limit):
    """Returns the set of resource names a user at this limit may download.

    Pack items carry no session tag of their own, but every week lists the
    resources it uses, so the week's own list is what assigns an item to a
    session. An item no week claims is treated as beyond the limit: withholding
    one sheet is a smaller error than handing over a paid resource."""
    if limit >= WEEKS_FULL:
        return None  # None means "no filtering"
    rows = conn.execute(
        "SELECT week_number, resources FROM weeks WHERE course_id=? ORDER BY week_number",
        (course_id,),
    ).fetchall()
    allowed = set()
    for r in rows:
        if r["week_number"] <= limit:
            for name in json.loads(r["resources"] or "[]"):
                allowed.add(_norm_resource(name))
    return allowed


def _norm_resource(name):
    return "".join(ch for ch in (name or "").lower() if ch.isalnum())


def require_active_subscription(user):
    """Returns None when this user's establishment may use the product, or a
    redirect to the billing page when it may not.

    Individuals are blocked until they subscribe: they self-serve by card, so
    an unpaid individual is simply someone who hasn't paid yet.

    Schools are deliberately NOT blocked here. A school on the invoice path or
    a pilot is legitimately unpaid as far as Stripe is concerned, and locking a
    mentor out mid-session because a finance office is slow would cost more
    goodwill than the revenue it protects. Establishment access is handled by
    Phil staff suspending the establishment instead."""
    conn = db.get_conn()
    try:
        row = conn.execute(
            """SELECT s.status AS sub_status, e.type AS estab_type
               FROM subscriptions s
               JOIN establishments e ON e.id = s.establishment_id
               WHERE s.establishment_id = ?
               ORDER BY s.id DESC LIMIT 1""",
            (user["establishment_id"],),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    # Anything other than 'active' means unpaid. New individual signups start
    # as 'expired' rather than a clearer word like 'pending' because the
    # subscriptions table has a CHECK constraint allowing only
    # active/expired/cancelled, and altering a CHECK in SQLite means rebuilding
    # the table. Not worth a migration against live data for a label.
    if row["estab_type"] == "individual" and row["sub_status"] != "active":
        return redirect("/account/billing")
    return None


# ------------------------------------------------ data processing agreement --

# UK GDPR Article 28 wants the processor contract in place before processing
# starts. So the gate sits on the acts that create or change pupil data, never
# on signing in or reading a course: a mentor keeps full sight of the pupils
# they already have, and a school that has stalled on paperwork does not lose
# access to its own records.
#
# The gate is DORMANT until a 'dpa' document exists in data/legal_docs.json.
# That is deliberate and load-bearing: this code can ship before the agreement
# text does without locking a single school out. Publish the document and the
# gate starts working on the next request, with no deploy and no migration.

DPA_DOC_KEY = "dpa"


def _legal_doc_version(key):
    """A stable version string for one legal document, or None if it has none.

    Prefers the document's own version line, because that is the words a school
    sees and the words we want on the record. Falls back to a digest of the
    text, so that a document without a version line still versions, and so that
    editing a document can never leave an old acceptance looking current.
    """
    blocks = _load_legal_docs().get(key) or []
    for block in blocks[:8]:
        if isinstance(block, list) and len(block) > 1 and isinstance(block[1], str):
            text = block[1].strip()
            low = text.lower()
            if "last reviewed" in low or low.startswith("draft v") or low.startswith("version "):
                return text
    if not blocks:
        return None
    import hashlib
    payload = json.dumps(blocks, ensure_ascii=False).encode("utf-8")
    return "content " + hashlib.sha256(payload).hexdigest()[:12]


# A revised agreement gives a school that already accepted the previous edition
# a window to read the new one. A school that has never accepted anything gets
# no window: it has no pupils in Phil yet, so nothing is disrupted by asking
# first.
REACCEPT_GRACE_DAYS = 14
_version_seen_cache = {}


def _version_first_seen(conn, key, version):
    """The date Phil first saw this edition, recording it if this is the first.

    Lazily written rather than set when publishing, because anything that has
    to be remembered after publishing will eventually be forgotten, and the
    cost of forgetting here is every mentor locked out of their own pupils.
    """
    cached = _version_seen_cache.get((key, version))
    if cached:
        return cached
    today = datetime.date.today().isoformat()
    try:
        conn.execute(
            """INSERT OR IGNORE INTO agreement_versions
               (document_key, version, first_seen_at) VALUES (?,?,?)""",
            (key, version, today))
        conn.commit()
        row = conn.execute(
            """SELECT first_seen_at FROM agreement_versions
               WHERE document_key=? AND version=?""", (key, version)).fetchone()
        seen = row["first_seen_at"] if row else today
    except Exception as exc:  # noqa: BLE001  table missing until the migration runs
        print("[agreement] version not recorded: %s" % exc)
        seen = today
    _version_seen_cache[(key, version)] = seen
    return seen


def agreement_state(user):
    """Where this user's establishment stands on the data processing agreement.

    Always returns the same shape, so a template can read it without guarding
    every key. 'active' is False when no agreement has been published yet.
    """
    state = {"active": False, "accepted": False, "outstanding": False,
             "blocked": False, "current_version": None, "accepted_version": None,
             "accepted_at": None, "grace_until": None, "days_left": None}
    current = _legal_doc_version(DPA_DOC_KEY)
    if not current:
        return state
    state["active"] = True
    state["current_version"] = current
    if not user or user["role"] == "phil_staff" or not user["establishment_id"]:
        return state
    conn = db.get_conn()
    try:
        row = conn.execute(
            """SELECT document_version, accepted_at FROM establishment_agreements
               WHERE establishment_id=? AND document_key=?
               ORDER BY id DESC LIMIT 1""",
            (user["establishment_id"], DPA_DOC_KEY)).fetchone()
        estab = conn.execute(
            "SELECT agreement_grace_until FROM establishments WHERE id=?",
            (user["establishment_id"],)).fetchone()
    except Exception as exc:  # noqa: BLE001
        # The table or column is missing, which means the code deployed before
        # migrate_dpa_acceptance.py was run. This function is called from
        # base.html on EVERY page an admin loads, so letting it raise would turn
        # a forgotten migration into a site-wide outage. Fail open and dormant:
        # a gate that is briefly not enforcing is a known gap someone is already
        # fixing, while a school locked out of its own pupils by a 500 is an
        # emergency. The warning in the log says which it is.
        print("[agreement] gate dormant, migration not run yet: %s" % exc)
        return state
    finally:
        conn.close()
    if row:
        state["accepted_version"] = row["document_version"]
        state["accepted_at"] = row["accepted_at"]
        if row["document_version"] == current:
            state["accepted"] = True
            return state
    state["outstanding"] = True
    grace = estab["agreement_grace_until"] if estab else None
    if not grace and row:
        # This school accepted an earlier edition, so the agreement has been
        # revised under it. Give it a window from when the new edition appeared
        # rather than gating it mid-course over wording it has not yet seen.
        conn = db.get_conn()
        try:
            first_seen = _version_first_seen(conn, DPA_DOC_KEY, current)
        finally:
            conn.close()
        grace = (datetime.date.fromisoformat(first_seen)
                 + datetime.timedelta(days=REACCEPT_GRACE_DAYS)).isoformat()
    state["grace_until"] = grace
    if grace and datetime.date.today().isoformat() <= grace:
        state["days_left"] = (datetime.date.fromisoformat(grace)
                              - datetime.date.today()).days
    else:
        state["blocked"] = True
    return state


def _agreement_prompt_due(conn, user):
    """Whether this admin should be taken to the agreement before anything else.

    False while a snooze is running, so an admin who wants their data protection
    officer to read it first is not shut out of their own school's records in
    the meantime, including records that have nothing to do with the agreement.
    The banner stays up throughout, and the gate on entering pupil data still
    bites at the end of the window whatever anyone has snoozed.
    """
    # The role check is repeated here as well as in require(). Only an admin can
    # accept, so only an admin should ever be stopped by this; a mentor trapped
    # on a form they have no authority to complete would have no way out at all.
    if not user or user["role"] != "admin" or not user["establishment_id"]:
        return False
    state = agreement_state(user)
    if not state["active"] or state["accepted"] or not state["outstanding"]:
        return False
    try:
        row = conn.execute(
            "SELECT agreement_prompt_snoozed_until FROM establishments WHERE id=?",
            (user["establishment_id"],)).fetchone()
    except Exception:  # noqa: BLE001  column missing until the migration runs
        return False
    snoozed = row["agreement_prompt_snoozed_until"] if row else None
    return not (snoozed and db.now() < snoozed)


def agreement_banner(user):
    """The agreement state when it is worth putting in front of this person,
    otherwise None.

    Admins only. They are the only people who can accept it, so they are the
    only people for whom the banner is an action rather than an anxiety. A
    mentor who is actually stopped by the gate still gets told why, and who to
    ask, by require_agreement at the moment it bites.
    """
    if not user or user["role"] != "admin":
        return None
    state = agreement_state(user)
    if not state["active"] or state["accepted"]:
        return None
    return state


def require_agreement(user):
    """None when this establishment may process pupil data, or a redirect when
    the agreement is outstanding and the window has passed.

    A mentor is sent to their own home, not to the acceptance screen. Only an
    admin can accept on the school's behalf, so pointing a mentor at a form they
    have no authority to complete would be a dead end dressed up as an action.
    """
    state = agreement_state(user)
    if not state["blocked"]:
        return None
    if user["role"] == "admin":
        return with_flash(
            "/admin/data-agreement",
            "Your school's data processing agreement needs accepting before any "
            "more pupil information is entered. It takes a minute.", "error")
    return with_flash(
        "/mentor",
        "Entering pupil information is paused until an admin at your school "
        "accepts Phil's data processing agreement. Everything already recorded "
        "is still here.", "error")


framework_jinja.globals["agreement_banner"] = agreement_banner


def flash_from_query(request):
    kind = request.query.get("flash_kind", [None])[0]
    message = request.query.get("flash", [None])[0]
    if message:
        return {"kind": kind or "ok", "message": message}
    return None


def with_flash_url(location, message, kind="ok"):
    """The URL with_flash would redirect to, for a caller that needs to set a
    cookie on the response as well."""
    from urllib.parse import quote
    sep = "&" if "?" in location else "?"
    return f"{location}{sep}flash={quote(message)}&flash_kind={kind}"


def with_flash(location, message, kind="ok"):
    return redirect(with_flash_url(location, message, kind))


def seats_used(conn, establishment_id):
    return conn.execute(
        "SELECT count(*) FROM users WHERE establishment_id=? AND role IN ('admin','mentor') AND status='active'",
        (establishment_id,),
    ).fetchone()[0]


def seat_limit(sub):
    return sub["included_seats"] + sub["extra_seats"]


def days_ago_label(iso_ts):
    """Human 'suspended X days ago' style label from an ISO timestamp, or None."""
    if not iso_ts:
        return None
    try:
        dt = datetime.datetime.fromisoformat(iso_ts)
    except ValueError:
        return None
    days = (datetime.datetime.utcnow() - dt).days
    if days <= 0:
        return "today"
    if days == 1:
        return "1 day ago"
    return f"{days} days ago"


# -------------------------------------------------------------------- home --

def render_done(user, title, message, back_url, back_label="Back", accent="teal"):
    """Render a dedicated confirmation screen after a completed multi-step action."""
    return render("action_done.html", user=user, title=title, message=message,
                   back_url=back_url, back_label=back_label, accent=accent)


@router.get("/")
def home(request):
    user = current_user(request)
    if user:
        dest = {"admin": "/admin", "mentor": "/mentor", "parent_carer": "/parent",
                "phil_staff": "/staff"}.get(user["role"], "/courses")
        return redirect(dest)
    return render("home.html", user=None, flash=flash_from_query(request),
                  enquiry_roles=ENQUIRY_ROLES, enquiry_sizes=ENQUIRY_SIZES)


@router.get("/home")
def marketing_home(request):
    """The public homepage, always, even when signed in.

    "/" redirects a signed-in user to their dashboard, which is right for
    someone typing the address but wrong for the logo in the app shell: that
    should take you to the public site, not bounce you back where you came
    from. This route is what the logo points at."""
    return render("home.html", user=None, flash=flash_from_query(request),
                  enquiry_roles=ENQUIRY_ROLES, enquiry_sizes=ENQUIRY_SIZES)


# ---------------------------------------------------------------- enquiries --

ENQUIRY_ROLES = ["Headteacher or senior leader", "Pastoral or behaviour lead",
                 "Mentor or teacher", "School business manager", "Trust leader", "Other"]
ENQUIRY_SIZES = ["1 to 3 mentors", "4 to 15 mentors", "More than 15 mentors", "Not sure yet"]
_ENQUIRY_LOG = {}  # client address -> recent submission times, held in memory only
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ENQUIRY_THANKS = "Thanks, we've got your enquiry and will reply within two working days."


def _client_address(request):
    """The visitor's address as Railway's proxy reports it. Used only to slow
    down repeated submissions; never stored on disk or emailed."""
    forwarded = request.environ.get("HTTP_X_FORWARDED_FOR", "")
    first = forwarded.split(",")[0].strip() if forwarded else ""
    return first or request.environ.get("REMOTE_ADDR", "")


def _enquiry_allowed(address, now=None):
    """At most five enquiries an hour from one address, and sixty an hour in
    total. A real school sends one; anything faster is a script, and an open
    form that emails Phil is exactly what a script would hammer."""
    import time
    now = now or time.time()
    hour_ago = now - 3600
    for key in list(_ENQUIRY_LOG):
        _ENQUIRY_LOG[key] = [t for t in _ENQUIRY_LOG[key] if t > hour_ago]
        if not _ENQUIRY_LOG[key]:
            del _ENQUIRY_LOG[key]
    if len(_ENQUIRY_LOG.get(address, [])) >= 5:
        return False
    if sum(len(v) for v in _ENQUIRY_LOG.values()) >= 60:
        return False
    _ENQUIRY_LOG.setdefault(address, []).append(now)
    return True


def _one_line(value, limit):
    """Form text for a subject or a labelled line: no line breaks, trimmed."""
    return " ".join((value or "").split())[:limit]


def _enquiry_back(message, kind="ok"):
    return redirect(with_flash_url("/home", message, kind) + "#mkt-enquire")


@router.post("/enquire")
def enquiry_submit(request):
    """The pricing enquiry form on the homepage.

    Replaces a mailto: link, which on a shared school computer often opens
    nothing at all, so the most commercial click on the page could end in a
    dead end. The enquiry is emailed to Phil with the sender as the reply-to,
    so answering it is a plain Reply. Nothing is stored. No email goes to the
    address typed into the form: an open form that sends mail to any address
    it is given would be a spam relay.
    """
    # A field people never see. A person leaves it empty; a form-filling bot
    # does not. Answer as if it worked, so the bot learns nothing.
    if (request.field("website", "") or "").strip():
        return _enquiry_back(ENQUIRY_THANKS)

    name = _one_line(request.field("name", ""), 120)
    email = _one_line(request.field("email", ""), 200).lower()
    school = _one_line(request.field("school", ""), 200)
    role = request.field("role", "")
    size = request.field("size", "")
    message = (request.field("message", "") or "").strip()[:2000]

    if not (name and school and _EMAIL_RE.match(email)):
        return _enquiry_back("Please add your name, a work email address and your school or trust.", "error")
    role = role if role in ENQUIRY_ROLES else "Not given"
    size = size if size in ENQUIRY_SIZES else "Not given"

    if not _enquiry_allowed(_client_address(request)):
        return _enquiry_back("We've had several enquiries from here in the last hour. "
                             "Please email hello@phileducation.co.uk instead.", "error")

    to_email = os.environ.get("ENQUIRY_NOTIFY_EMAIL",
                              os.environ.get("SIGNUP_NOTIFY_EMAIL", "hello@phileducation.co.uk"))
    lines = ["A pricing enquiry has come in from the homepage.", "",
             "Name: %s" % name,
             "Email: %s" % email,
             "School or trust: %s" % school,
             "Role: %s" % role,
             "Mentors: %s" % size, ""]
    if message:
        lines += ["Message:", message, ""]
    lines.append("Reply to this email to answer them directly.")
    if not _send_email(to_email, "Pricing enquiry: %s" % school, "\n".join(lines), reply_to=email):
        print("[enquiry] not delivered: %s <%s>, %s" % (name, email, school))
        return _enquiry_back("Sorry, that didn't send. Please email hello@phileducation.co.uk "
                             "and we'll reply within two working days.", "error")
    return _enquiry_back(ENQUIRY_THANKS)


# --------------------------------------------------------------- auth/signup --

@router.get("/signup")
def signup_form(request):
    return render("signup.html", user=None, hide_nav_links=True, flash=flash_from_query(request))


@router.post("/signup")
def signup_submit(request):
    signup_type = request.field("signup_type", "pilot")
    # The individual plan was withdrawn. The form no longer offers it, but a
    # form can be posted directly, so the handler refuses it too rather than
    # creating an account nothing else in the app now supports.
    if signup_type == "individual":
        return with_flash("/signup", "Phil is sold to schools and settings. Start a "
                          "free pilot for your school, or email hello@phileducation.co.uk.",
                          "error")
    establishment_name = request.field("establishment_name", "").strip()
    dfe_urn_raw = request.field("dfe_urn", "").strip()
    pilot_ends = None
    name = request.field("name", "").strip()
    email = request.field("email", "").strip().lower()
    password = request.field("password", "")

    if not name or not email or len(password) < 8:
        return with_flash("/signup", "Please fill in every field. Password needs at least 8 characters.", "error")
    # Checked on the server, not only in the browser. The box used to be
    # pre-ticked and carried no name attribute, so it was never submitted and
    # nothing was ever recorded: a reassuring sentence rather than an agreement.
    if not request.field("agree", ""):
        return with_flash("/signup",
                          "Please confirm you accept the terms of service and privacy policy.",
                          "error")

    conn = db.get_conn()
    try:
        existing = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
        if existing:
            return with_flash("/signup", "An account already exists with that email. Try signing in instead.", "error")

        now = db.now()

        if not establishment_name:
            return with_flash("/signup", "Establishment name is required.", "error")
        # Two schools can share a name — there are several St Mary's in one
        # borough — so the URN is what tells them apart, in Phil and in any
        # conversation about which school a record belongs to.
        urn = clean_urn(dfe_urn_raw)
        if not urn:
            return with_flash("/signup",
                "Please enter your school's DfE identifier. " + URN_HELP, "error")
        clash = conn.execute(
            "SELECT name FROM establishments WHERE dfe_urn=? AND status='active'",
            (urn,)).fetchone()
        if clash:
            # Almost always a colleague who signed up first, so point them
            # at the person rather than at a form they cannot get past.
            return with_flash("/signup",
                "%s is already registered with that URN. Ask whoever set it up to add "
                "you as a mentor, or email hello@phileducation.co.uk." % clash["name"],
                "error")
        cur = conn.execute(
            """INSERT INTO establishments (type, name, dfe_urn, status, created_at)
               VALUES (?,?,?,?,?)""",
            ("school", establishment_name, urn, "active", now),
        )
        establishment_id = cur.lastrowid
        if signup_type == "pilot":
            pilot_ends = (datetime.datetime.utcnow() + datetime.timedelta(days=PILOT_DAYS)).isoformat()
            conn.execute(
                """INSERT INTO subscriptions (establishment_id, plan_type, included_seats,
                   pupil_cap, status, payment_method, pilot_ends_at, created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (establishment_id, "pilot", 3, 10, "active", "none", pilot_ends, now),
            )
        else:
            conn.execute(
                """INSERT INTO subscriptions (establishment_id, plan_type, included_seats,
                   pupil_cap, status, payment_method, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (establishment_id, "school", 15, None, "active", "invoice", now),
            )
        role = "admin"

        user_id = authlib.create_user(conn, establishment_id, role, name, email, password)
        token = authlib.create_session(conn, user_id)

        # What was accepted, by whom, and which edition of it. Broad except on
        # purpose: if this table is missing because the migration has not run
        # yet, a missing audit row is bad but a school unable to create its
        # account is worse. The staff console shows which schools have no
        # record, so a silent skip cannot stay invisible.
        try:
            for doc_key in ("terms_of_service", "privacy_policy"):
                doc_version = _legal_doc_version(doc_key)
                if not doc_version:
                    continue
                conn.execute(
                    """INSERT INTO establishment_agreements
                         (establishment_id, document_key, document_version, accepted_by,
                          accepted_name, accepted_role, method, ip, accepted_at)
                       VALUES (?,?,?,?,?,?,'in_app',?,?)""",
                    (establishment_id, doc_key, doc_version, user_id, name,
                     "Created the account", _client_address(request), now))
        except Exception as exc:  # noqa: BLE001
            print("[signup] acceptance not recorded for establishment %s: %s"
                  % (establishment_id, exc))

        conn.commit()
    finally:
        conn.close()

    # Sent after the transaction has committed, so a mail failure cannot roll
    # back an account that has already been created. A missing welcome email is
    # a nuisance; a half-created account is not.
    welcome_sent = False
    try:
        welcome_sent = send_welcome_email(name, email, establishment_name if signup_type != "individual" else None,
                           signup_type, pilot_ends)
    except Exception as exc:  # noqa: BLE001 - never block a signup on email
        print("[mail] welcome email failed for %s: %s" % (email, exc))
    # Phil hears about every new account, and whether the welcome email went.
    # Separate from the welcome email so one failing can't stop the other.
    try:
        send_signup_notice(name, email,
                           establishment_name if signup_type != "individual" else None,
                           signup_type, pilot_ends, welcome_sent)
    except Exception as exc:  # noqa: BLE001 - never block a signup on email
        print("[mail] sign-up notice failed for %s: %s" % (email, exc))

    dest = "/mentor" if role == "mentor" else "/admin"
    response = with_flash(dest, "Welcome to Phil. Your account is ready.", "ok")
    response.set_cookie(authlib.SESSION_COOKIE, token, max_age=60 * 60 * 24 * authlib.SESSION_LIFETIME_DAYS)
    return response


@router.get("/login")
def login_form(request):
    return render("login.html", user=None, hide_nav_links=True, flash=flash_from_query(request))


@router.post("/login")
def login_submit(request):
    email = request.field("email", "").strip()
    password = request.field("password", "")
    conn = db.get_conn()
    try:
        user = authlib.authenticate(conn, email, password)
        if not user:
            return with_flash("/login", "Email or password not recognised.", "error")
        # With two-factor on, the password alone buys nothing: no session is
        # created until the code is given. The half-way state is a row, not a
        # cookie, and it dies in ten minutes.
        if authlib.twofa_enabled(conn, user["id"]):
            pending = authlib.create_pending(conn, user["id"])
            conn.commit()
            response = redirect("/login/code")
            response.set_cookie(TWOFA_PENDING_COOKIE, pending, max_age=60 * 10)
            return response
        token = authlib.create_session(conn, user["id"])
        conn.commit()
    finally:
        conn.close()

    response = redirect(home_for(user))
    response.set_cookie(authlib.SESSION_COOKIE, token, max_age=60 * 60 * 24 * authlib.SESSION_LIFETIME_DAYS)
    return response


TWOFA_PENDING_COOKIE = "phil_2fa"

# How long before the same person can ask again for their two-factor to be
# reset. Long enough that a leaked password can't be used to pester an admin
# into resetting an account, short enough to retry after a genuine mistake.
TWOFA_HELP_INTERVAL_HOURS = 1


def _twofa_help_asked_recently(conn, user_id):
    row = conn.execute(
        """SELECT created_at FROM audit_log
           WHERE actor_user_id=? AND action='twofa_help_requested'
           ORDER BY id DESC LIMIT 1""", (user_id,)).fetchone()
    if not row:
        return False
    cutoff = (datetime.datetime.utcnow()
              - datetime.timedelta(hours=TWOFA_HELP_INTERVAL_HOURS)).isoformat()
    return row["created_at"] > cutoff


def _twofa_unlockers(conn, user):
    """The admins at this person's school who can turn their two-factor off.

    Themselves excluded: an admin locked out of their own account cannot reset
    it, which is the case that has to fall through to Phil."""
    return conn.execute(
        """SELECT name, email FROM users
           WHERE establishment_id=? AND role='admin' AND status='active' AND id != ?
           ORDER BY name""", (user["establishment_id"], user["id"])).fetchall()


@router.get("/login/code")
def login_code_form(request):
    conn = db.get_conn()
    try:
        user = authlib.user_for_pending(conn, request.cookie(TWOFA_PENDING_COOKIE))
    finally:
        conn.close()
    if not user:
        return with_flash("/login", "That sign-in timed out. Start again.", "error")
    return render("login_code.html", user=None, flash=flash_from_query(request))


@router.get("/login/no-code")
def login_no_code(request):
    """What to do when the authenticator app has gone.

    Only reachable with a sign-in already part-way through, so the password has
    been accepted: naming the admins who can help is telling someone who their
    own colleagues are, not handing a stranger a staff list."""
    conn = db.get_conn()
    try:
        user = authlib.user_for_pending(conn, request.cookie(TWOFA_PENDING_COOKIE))
        if not user:
            return with_flash("/login", "That sign-in timed out. Start again.", "error")
        codes_left = authlib.unused_recovery_code_count(conn, user["id"])
        admins = _twofa_unlockers(conn, user)
        asked = _twofa_help_asked_recently(conn, user["id"])
    finally:
        conn.close()
    return render("login_no_code.html", user=None, hide_nav_links=True,
                  name=user["name"], codes_left=codes_left, admins=admins,
                  already_asked=asked, flash=flash_from_query(request))


@router.post("/login/no-code")
def login_no_code_request(request):
    """Tells the people who can unlock this account that it needs unlocking.

    It unlocks nothing itself. A request arriving by email is not evidence of
    who sent it, so the mail says plainly that the admin must speak to the
    person first — without that line this becomes the easy half of taking over
    an account whose password has already leaked."""
    conn = db.get_conn()
    recipients = []
    try:
        user = authlib.user_for_pending(conn, request.cookie(TWOFA_PENDING_COOKIE))
        if not user:
            return with_flash("/login", "That sign-in timed out. Start again.", "error")
        if _twofa_help_asked_recently(conn, user["id"]):
            return with_flash("/login/no-code",
                              "A request has already gone out in the last hour. Give them "
                              "a moment, or speak to them directly.", "error")
        recipients = [(a["name"], a["email"]) for a in _twofa_unlockers(conn, user)]
        if recipients:
            conn.execute(
                """INSERT INTO notifications (type, recipient, establishment_id, payload,
                   status, sent_at) VALUES (?,?,?,?,?,?)""",
                ("twofa_locked_out", "admin", user["establishment_id"],
                 f"{user['name']} could not produce a two-factor code when signing in, and "
                 "has asked for it to be reset. Speak to them first, then reset it from "
                 "your staff list.", "unread", db.now()))
        else:
            # Nobody at the school can do it — a sole admin locked out of their
            # own account. This is the case that would otherwise be a phone call
            # to one person, so it goes to Phil.
            conn.execute(
                """INSERT INTO notifications (type, recipient, establishment_id, payload,
                   status, sent_at) VALUES (?,?,?,?,?,?)""",
                ("twofa_locked_out", "phil_staff", user["establishment_id"],
                 f"{user['name']} ({user['email']}) is locked out of two-factor and is the "
                 "only admin at their school, so nobody there can reset it.",
                 "unread", db.now()))
        db.log_action(conn, user["id"], "twofa_help_requested", "user", user["id"],
                      detail=f"{len(recipients)} admin(s) at the school notified")
        conn.commit()
        name, email = user["name"], user["email"]
    finally:
        conn.close()
    for who, address in recipients:
        _send_twofa_help_email(address, who, name)
    if not recipients:
        _send_twofa_help_email(
            os.environ.get("SIGNUP_NOTIFY_EMAIL", "hello@phileducation.co.uk"),
            "Phil", f"{name} ({email}), the only admin at their school")
    return with_flash("/login/no-code",
                      "Sent. They will need to speak to you before they reset it, so "
                      "expect them to get in touch." if recipients else
                      "Sent to Phil. Nobody at your school can reset it, so this one "
                      "comes to us.", "ok")


@router.post("/login/code")
def login_code_submit(request):
    token_pending = request.cookie(TWOFA_PENDING_COOKIE)
    code = request.field("code", "").strip()
    conn = db.get_conn()
    try:
        user = authlib.user_for_pending(conn, token_pending)
        if not user:
            return with_flash("/login", "That sign-in timed out. Start again.", "error")
        record = authlib.twofa_record(conn, user["id"])
        ok = authlib.verify_totp(record["secret"], code) if record else False
        used_recovery = False
        if not ok:
            # A recovery code is spent whether or not it was the right one to
            # use, so a stolen list cannot be tried repeatedly.
            ok = used_recovery = authlib.consume_recovery_code(conn, user["id"], code)
        if not ok:
            conn.commit()
            return with_flash("/login/code", "That code wasn't right. Try the next one.", "error")
        authlib.consume_pending(conn, token_pending)
        token = authlib.create_session(conn, user["id"])
        left = authlib.unused_recovery_code_count(conn, user["id"])
        db.log_action(conn, user["id"], "twofa_signin",
                      detail="recovery code" if used_recovery else "authenticator")
        conn.commit()
    finally:
        conn.close()
    dest = home_for(user)
    if used_recovery:
        dest = with_flash_url(dest,
            f"Signed in with a recovery code. {left} left \u2014 generate a new set "
            "from your account if you are running low.", "ok")
    response = redirect(dest)
    response.set_cookie(authlib.SESSION_COOKIE, token, max_age=60 * 60 * 24 * authlib.SESSION_LIFETIME_DAYS)
    response.delete_cookie(TWOFA_PENDING_COOKIE)
    return response


@router.get("/logout")
def logout(request):
    conn = db.get_conn()
    try:
        token = request.cookie(authlib.SESSION_COOKIE)
        if token:
            authlib.destroy_session(conn, token)
            conn.commit()
    finally:
        conn.close()
    response = redirect("/")
    response.delete_cookie(authlib.SESSION_COOKIE)
    return response


@router.get("/account/two-factor")
def twofa_page(request):
    user, err = require(request, setting_up_twofa=True)
    if err:
        return err
    conn = db.get_conn()
    try:
        enabled = authlib.twofa_enabled(conn, user["id"])
        left = authlib.unused_recovery_code_count(conn, user["id"]) if enabled else 0
        secret = uri = None
        if not enabled:
            # A fresh secret each time the setup page is opened, so an abandoned
            # attempt can't be resumed by someone else at the same desk.
            secret = authlib.begin_twofa_setup(conn, user["id"])
            uri = authlib.otpauth_uri(secret, user["email"])
            conn.commit()
    finally:
        conn.close()
    # Drawn on the server: the URL carries the shared secret, so it must not go
    # to a QR web service. None if reportlab is unavailable, and the template
    # falls back to the typed key.
    return render("two_factor.html", user=user, enabled=enabled, secret=secret,
                  otpauth_uri=uri, qr_svg=totp_qr_svg(uri) if uri else None,
                  codes=None, recovery_left=left,
                  flash=flash_from_query(request))


@router.post("/account/two-factor")
def twofa_enable(request):
    user, err = require(request, setting_up_twofa=True)
    if err:
        return err
    conn = db.get_conn()
    try:
        if authlib.twofa_enabled(conn, user["id"]):
            return with_flash("/account/two-factor", "Two-factor is already on.", "error")
        if not authlib.confirm_twofa(conn, user["id"], request.field("code", "")):
            return with_flash("/account/two-factor",
                              "That code wasn't right. Check the app and try the current code.", "error")
        codes = authlib.issue_recovery_codes(conn, user["id"])
        authlib.destroy_other_sessions(conn, user["id"], request.cookie(authlib.SESSION_COOKIE))
        db.log_action(conn, user["id"], "twofa_enabled", "user", user["id"])
        conn.commit()
        left = len(codes)
    finally:
        conn.close()
    # Shown once. They are not stored in the clear, so this page is the only
    # time anyone can read them.
    return render("two_factor.html", user=user, enabled=True, secret=None,
                  otpauth_uri=None, codes=codes, recovery_left=left, flash=None)


@router.post("/account/two-factor/codes")
def twofa_new_codes(request):
    user, err = require(request, setting_up_twofa=True)
    if err:
        return err
    conn = db.get_conn()
    try:
        if not authlib.twofa_enabled(conn, user["id"]):
            return with_flash("/account/two-factor", "Two-factor isn't on yet.", "error")
        # Password, not a code: someone at an unlocked screen shouldn't be able
        # to mint themselves a way back in later.
        if not authlib.authenticate(conn, user["email"], request.field("password", "")):
            return with_flash("/account/two-factor", "That password wasn't right.", "error")
        codes = authlib.issue_recovery_codes(conn, user["id"])
        db.log_action(conn, user["id"], "twofa_codes_reissued", "user", user["id"])
        conn.commit()
    finally:
        conn.close()
    return render("two_factor.html", user=user, enabled=True, secret=None,
                  otpauth_uri=None, codes=codes, recovery_left=len(codes), flash=None)


@router.post("/account/two-factor/disable")
def twofa_disable(request):
    user, err = require(request)
    if err:
        return err
    conn = db.get_conn()
    try:
        # Staff can't switch off something the app requires of them. Only an
        # account outside TWOFA_REQUIRED_ROLES can, and only with its password.
        if user["role"] in TWOFA_REQUIRED_ROLES:
            return with_flash("/account/two-factor",
                              "Two-factor is required on staff accounts and can't be turned off. "
                              "If you've changed phone, generate new recovery codes first, then "
                              "set it up again on the new one.", "error")
        if not authlib.authenticate(conn, user["email"], request.field("password", "")):
            return with_flash("/account/two-factor",
                              "That password wasn't right, so nothing was changed.", "error")
        authlib.disable_twofa(conn, user["id"])
        db.log_action(conn, user["id"], "twofa_disabled", "user", user["id"])
        conn.commit()
    finally:
        conn.close()
    return with_flash("/account/two-factor", "Two-factor is off for your account.", "ok")


@router.get("/account/password")
def account_password_form(request):
    user, err = require(request)
    if err:
        return err
    return render("account_password.html", user=user, flash=flash_from_query(request))


@router.post("/account/password")
def account_password_submit(request):
    user, err = require(request)
    if err:
        return err

    current_password = request.field("current_password", "")
    new_password = request.field("new_password", "")
    confirm_password = request.field("confirm_password", "")

    if len(new_password) < 8:
        return with_flash("/account/password", "New password needs at least 8 characters.", "error")
    if new_password != confirm_password:
        return with_flash("/account/password", "The two new passwords do not match.", "error")
    if new_password == current_password:
        return with_flash("/account/password",
                          "That is the password you already have. Choose a different one.", "error")

    conn = db.get_conn()
    try:
        # Re-authenticate rather than trusting the session alone: without this,
        # anyone holding a live session token could lock the real owner out of
        # their own account.
        if not authlib.authenticate(conn, user["email"], current_password):
            return with_flash("/account/password", "Current password is not correct.", "error")
        authlib.set_password(conn, user["id"], new_password)
        authlib.destroy_other_sessions(conn, user["id"], request.cookie(authlib.SESSION_COOKIE))
        conn.commit()
    finally:
        conn.close()

    home = {"admin": "/admin", "mentor": "/mentor",
            "parent_carer": "/parent", "phil_staff": "/staff"}.get(user["role"], "/")
    return with_flash(home, "Password changed. Any other device signed in as you has been signed out.", "ok")


# ------------------------------------------------------------------ courses --

def course_slug(title):
    """A stable, readable URL for a course.

    Built from the title, so /courses/anxiety-and-avoidance rather than
    /courses/6. A number tells a search engine nothing, and a school searching
    for the problem is typing the words, not the module number.
    """
    return re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")


def _course_public_detail(num):
    """The parts of a course that may be shown publicly.

    Signs, aims and the approach note describe who a course is for and what it
    achieves. The session content — check-in, input, activity, the mentor
    guidance — is the product and is never rendered here. Week titles and
    objectives are included because a school needs to see there is a structure;
    they are not enough to deliver it.
    """
    for course in _load_courses_data():
        if course.get("num") == num:
            weeks = [{"title": w.get("title"), "objective": w.get("objective")}
                     for w in course.get("weeks", []) if not w.get("staff_only")]
            return {
                "num": num,
                "title": course.get("title"),
                "signs": course.get("signs") or [],
                "aims": course.get("aims") or [],
                "approach": course.get("approachNote"),
                "weeks": weeks,
            }
    return None


@router.get("/mentoring/<slug>")
def course_public_page(request):
    """A public page per course, at /mentoring/<slug>.

    Twenty pages a school might actually search for — "anxiety and avoidance
    mentoring", "support for a pupil refusing school" — against one library
    page that ranks for none of them.

    Deliberately not under /courses/: that path already carries
    /courses/<course_id> for the signed-in detail view, and the router matches
    in registration order, so a second /courses/<x> route would have shadowed
    it for every mentor.
    """
    slug = request.params["slug"]
    conn = db.get_conn()
    try:
        courses = conn.execute(
            "SELECT * FROM courses WHERE status='published' ORDER BY module_number"
        ).fetchall()
    finally:
        conn.close()
    match = next((c for c in courses if course_slug(c["title"]) == slug), None)
    if not match:
        return Response("Course not found", status="404 Not Found")
    detail = _course_public_detail(match["module_number"])
    if not detail:
        return Response("Course not found", status="404 Not Found")
    others = [{"title": c["title"], "slug": course_slug(c["title"])}
              for c in courses if c["id"] != match["id"]]
    description = ("A five-session mentoring course for %s, grounded in DfE, Ofsted "
                   "and EEF evidence. Structured sessions, printable resources and a "
                   "record of what each pupil received." % detail["title"].lower())
    return render("course_public.html", user=None, course=detail, others=others,
                  slug=slug, doc_title=detail["title"], doc_description=description,
                  base_url=os.environ.get("APP_BASE_URL", "").rstrip("/"),
                  flash=None)


@router.get("/courses")
def course_library(request):
    user = current_user(request)
    conn = db.get_conn()
    try:
        courses = conn.execute(
            "SELECT * FROM courses WHERE status='published' ORDER BY module_number"
        ).fetchall()
    finally:
        conn.close()
    # A slug per course, so the library links to the public pages. Without an
    # internal link a crawler has only the sitemap to go on, and pages with
    # nothing pointing at them rank accordingly.
    listed = [dict(c, slug=course_slug(c["title"])) for c in courses]
    return render("courses.html", user=user, courses=listed, flash=flash_from_query(request))


@router.get("/courses/module/<module_number>")
def course_by_module(request):
    """Finds a course by its module number rather than its database id.

    The marketing homepage lists courses by module number, which is the stable,
    human-facing identifier. Database ids happen to match today but nothing
    guarantees that after a reseed, and a homepage full of links to the wrong
    courses would be a quiet, embarrassing failure."""
    try:
        num = int(request.params["module_number"])
    except (KeyError, ValueError):
        return redirect("/courses")
    conn = db.get_conn()
    try:
        row = conn.execute(
            "SELECT id FROM courses WHERE module_number=? AND status='published'", (num,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return redirect("/courses")
    return redirect(f"/courses/{row['id']}")


def related_courses(conn, course):
    """The other courses this one points at, as records rather than text.

    The stored line is free text naming module numbers ("Anger management
    (Module 11) or Emotional regulation (Module 3)"). Only the numbers are
    read: the titles come from the database, so renaming a course can't leave
    a stale copy of its old name sitting in another course's page. A number
    with no published course behind it is dropped rather than shown as a dead
    link.
    """
    text = (course["related_module"] if "related_module" in course.keys() else "") or ""
    out, seen = [], set()
    for num in re.findall(r"Module (\d+)", text):
        num = int(num)
        if num in seen or num == course["module_number"]:
            continue
        seen.add(num)
        row = conn.execute(
            """SELECT id, module_number, title FROM courses
               WHERE module_number=? AND status='published'""", (num,)).fetchone()
        if row:
            out.append(row)
    return out


@router.get("/courses/<course_id>")
def course_detail(request):
    user = current_user(request)
    conn = db.get_conn()
    try:
        course = conn.execute("SELECT * FROM courses WHERE id=?", (request.params["course_id"],)).fetchone()
        weeks = conn.execute(
            "SELECT * FROM weeks WHERE course_id=? ORDER BY week_number", (request.params["course_id"],)
        ).fetchall()
        related = related_courses(conn, course) if course else []
    finally:
        conn.close()
    # A signed-out visitor reaches this page by guessing an id as easily as by
    # following a link, so an unpublished course must not answer them: its
    # week 1 would be public before anyone decided it was ready. Signed-in
    # users keep access, so a mentor mid-course is not cut off if a course is
    # withdrawn for editing.
    if not course or (not user and course["status"] != "published"):
        return Response("Course not found", status="404 Not Found")
    weeks = [dict(w, resources=json.loads(w["resources"] or "[]")) for w in weeks]

    # The course content is the product. A signed-out visitor sees week 1 in
    # full, which is enough for a school to judge quality, and the rest is
    # held back. Anyone signed in has paid or is on a pilot, which is the
    # right bar: evaluating properly is the whole point of a pilot.
    limit = weeks_allowed(user)
    outline_weeks = []
    locked_weeks = 0
    if limit < len(weeks):
        rest = weeks[limit:]
        weeks = weeks[:limit]
        if user:
            # A pilot sees where the course goes, in title and objective only.
            # Hiding the ending entirely reads as an incomplete product rather
            # than a gated one, and a school is judging the whole arc.
            # staff_only travels with the outline too, or the staff write-up
            # gets counted as another session with the pupil.
            outline_weeks = [{"week_number": w["week_number"], "title": w["title"],
                              "objective": w["objective"],
                              "staff_only": w["staff_only"] if "staff_only" in w.keys() else 0}
                             for w in rest]
        else:
            locked_weeks = len(rest)
    return render("course_detail.html", user=user, course=course, weeks=weeks,
                  outline_weeks=outline_weeks, locked_weeks=locked_weeks,
                  related=related,
                  weeks_limit=limit, flash=flash_from_query(request))

@router.get("/courses/<course_id>/resources/pdf")
def course_resources_pdf(request):
    # The resource packs are the deliverable a school actually pays for, so
    # they are never public. A pilot is fine — evaluating properly is the point
    # of a pilot — but a parent has no reason to hold twenty packs of mentoring
    # material, so this is limited to the roles that deliver sessions.
    user, err = require(request, roles=["mentor", "admin", "phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        course = conn.execute("SELECT * FROM courses WHERE id=?", (request.params["course_id"],)).fetchone()
    finally:
        conn.close()
    if not course:
        return Response("Course not found", status="404 Not Found")
    packs = _load_resource_packs()
    # Keyed by module number first. Matching on the title alone meant renaming a
    # course silently took its whole resource pack away — module 20 was
    # "Moving up: primary-to-secondary and other school transitions" against a
    # pack still called "Moving up: transition support", and the pack 404ed.
    # The title is kept as a fallback for a course whose module number has no
    # pack of its own.
    entry = None
    course_num = None
    num = course["module_number"] if "module_number" in course.keys() else None
    if num is not None:
        key = "%02d" % int(num)
        if key in packs:
            entry, course_num = packs[key], key
    if not entry:
        for k, v in packs.items():
            if v.get("title") == course["title"]:
                entry = v
                course_num = k
                break
    if not entry:
        return Response("Resource pack not available for this course yet", status="404 Not Found")

    items = entry.get("items", [])

    # ?week=N narrows the pack to that session's own resources. A mentor mid
    # session wants the two sheets for today, not all eleven for the course.
    week_param = (request.query.get("week") or [None])[0]
    if week_param and week_param.isdigit():
        wk = conn0 = db.get_conn()
        try:
            row = conn0.execute(
                "SELECT resources FROM weeks WHERE course_id=? AND week_number=?",
                (course["id"], int(week_param)),
            ).fetchone()
        finally:
            conn0.close()
        if row:
            wanted = {_norm_resource(n) for n in json.loads(row["resources"] or "[]")}
            # Match on aliases too, exactly as the session page does.
            scoped = []
            for it in items:
                names = {_norm_resource(it.get("name"))}
                names |= {_norm_resource(a) for a in it.get("aliases", [])}
                if names & wanted:
                    scoped.append(it)
            if scoped:
                items = scoped

    limit = weeks_allowed(user)
    conn = db.get_conn()
    try:
        allowed = weeks_for_pack(conn, course["id"], limit)
    finally:
        conn.close()
    if allowed is not None:
        items = [it for it in items if _norm_resource(it.get("name")) in allowed]
        if not items:
            return with_flash("/courses/" + str(course["id"]),
                              "The resource pack for these sessions unlocks on a paid plan.", "error")
    path = pdfgen.resource_pack_pdf(course_num, course["title"], items)
    return pdf_response(path, f"resource-pack-{course_num}.pdf")


# ------------------------------------------------------------------- mentor --

def schedule_for(conn, user, today=None):
    """The mentor's week: who has been seen, who is waiting, what is overdue.

    Mentoring runs to a weekly rhythm, so the question this page answers is not
    "what did I put in the diary" — most courses never get planned dates — but
    "who have I seen this week, and who have I not". Every active course is
    therefore treated as due a session each week unless the mentor has
    deliberately planned it for later.

    Returns (summary, buckets). Buckets are attention / this_week / seen /
    coming, and each holds display-ready rows.
    """
    today = today or datetime.date.today()
    today_iso = today.isoformat()
    monday = today - datetime.timedelta(days=today.weekday())
    monday_iso = monday.isoformat()
    end_of_week = (monday + datetime.timedelta(days=6)).isoformat()

    def name_of(row):
        return ((row["forename"] or "") + " " + (row["surname"] or "")).strip()

    def days_between(iso):
        try:
            return (today - datetime.date.fromisoformat(iso)).days
        except (TypeError, ValueError):
            return None

    def ahead(iso):
        d = days_between(iso)
        if d is None:
            return ""
        d = -d
        if d <= 0:
            return "today"
        if d == 1:
            return "tomorrow"
        if d < 14:
            return "in %d days" % d
        return "in %d weeks" % (d // 7)

    def ago(iso):
        d = days_between(iso)
        if d is None:
            return ""
        if d == 0:
            return "today"
        if d == 1:
            return "yesterday"
        if d < 14:
            return "%d days ago" % d
        return "%d weeks ago" % (d // 7)

    attention, this_week, seen, coming = [], [], [], []

    courses = conn.execute(
        """SELECT e.id AS enrolment_id, e.pupil_id, e.current_week,
                  p.forename, p.surname, c.title AS course_title,
                  (SELECT max(r.date) FROM session_records r
                    WHERE r.enrolment_id = e.id) AS last_session,
                  (SELECT min(s.planned_date) FROM session_schedule s
                    WHERE s.enrolment_id = e.id AND s.week_number > e.current_week
                      AND s.planned_date IS NOT NULL) AS next_planned
           FROM enrolments e
           JOIN pupils p ON p.id = e.pupil_id
           JOIN courses c ON c.id = e.course_id
           WHERE e.mentor_id = ? AND e.status = 'active' AND p.status = 'active'
           ORDER BY p.surname, p.forename, c.title""",
        (user["id"],)).fetchall()

    total_courses = len(courses)
    for row in courses:
        last = row["last_session"]
        planned = row["next_planned"]
        gap = days_between(last) if last else None
        item = {
            "kind": "session",
            "pupil_id": row["pupil_id"],
            "pupil_name": name_of(row),
            "course_title": row["course_title"],
            "last_session": last,
            "last_label": ("last seen %s" % ago(last)) if last else "not started",
            "action_url": "/mentor/session/%s" % row["enrolment_id"],
            "plan_url": "/mentor/schedule/%s" % row["enrolment_id"],
            "planned": planned,
        }

        # The staff-only write-up is the one piece of work with no pupil in it,
        # so nothing in the week prompts it. It is named rather than counted as
        # just another session.
        if row["current_week"] >= SESSIONS_PER_COURSE - 1:
            item.update({
                "kind": "summary",
                "title": "Course summary and next steps",
                "subtitle": "The staff write-up that closes the course.",
                "action_label": "Write summary",
                "chip": "",
                "light": "amber",
            })
            if gap is not None and gap >= 7:
                item["chip"] = "waiting %s" % ago(last).replace(" ago", "")
                item["chip_kind"] = "late"
                item["light"] = "red"
                attention.append(item)
            else:
                this_week.append(item)
            continue

        item["title"] = "Session %d of %d" % (row["current_week"] + 1, SESSIONS_PER_COURSE)
        item["action_label"] = "Record session"

        # A chip is only worth showing when it tells the mentor something they
        # can't see from the row itself. "No date set" on every row is noise, so
        # no date means no chip.
        if last and last >= monday_iso:
            # The row's title is normally the session coming next. On a done row
            # that's the wrong one: name the session that was actually run.
            item["title"] = "Session %d of %d" % (row["current_week"], SESSIONS_PER_COURSE)
            item["chip"] = "done " + ago(last)
            item["chip_kind"] = "done"
            item["light"] = "green"
            item["action_label"] = "Open record"
            item["action_url"] = "/mentor/pupils/%s" % row["pupil_id"]
            seen.append(item)
            continue

        if planned and planned < today_iso:
            item["chip"] = "missed " + pretty_date(planned)
            item["chip_kind"] = "late"
            item["light"] = "red"
            attention.append(item)
        elif gap is not None and gap >= 14:
            item["chip"] = "not seen for %s" % ago(last).replace(" ago", "")
            item["chip_kind"] = "late"
            item["light"] = "red"
            attention.append(item)
        elif planned and planned <= end_of_week:
            item["chip"] = pretty_date(planned)
            item["chip_kind"] = "due"
            item["light"] = "amber"
            this_week.append(item)
        elif planned:
            item["chip"] = pretty_date(planned)
            item["chip_kind"] = "due"
            item["ahead"] = ahead(planned)
            item["light"] = "grey"
            coming.append(item)
        else:
            item["light"] = "amber"
            this_week.append(item)

    # Reviews follow the pupil, not the enrolment — the same rule as
    # may_handle_review — so a reassigned pupil's review appears for whoever
    # mentors them now.
    reviews = conn.execute(
        """SELECT e.id, e.review_date, e.review_note, e.pupil_id,
                  p.forename, p.surname, c.title AS course_title
           FROM enrolments e
           JOIN pupils p ON p.id = e.pupil_id
           JOIN courses c ON c.id = e.course_id
           WHERE e.review_date IS NOT NULL
             AND e.review_done = 0 AND p.status = 'active'
             AND (EXISTS (SELECT 1 FROM enrolments a
                          WHERE a.pupil_id = e.pupil_id AND a.status = 'active'
                            AND a.mentor_id = ?)
                  OR (NOT EXISTS (SELECT 1 FROM enrolments a
                                  WHERE a.pupil_id = e.pupil_id
                                    AND a.status = 'active')
                      AND (e.mentor_id = ?
                           -- Or the mentor who ran it has left: the chat falls
                           -- to whoever is still here rather than to nobody.
                           OR EXISTS (SELECT 1 FROM users u
                                      WHERE u.id = e.mentor_id
                                        AND u.status != 'active'))))
           ORDER BY e.review_date""",
        (user["id"], user["id"])).fetchall()
    for row in reviews:
        overdue_after = review_overdue_from(row["review_date"])
        week_of = review_week_of(row["review_date"])
        item = {
            "kind": "review",
            "pupil_id": row["pupil_id"],
            "pupil_name": name_of(row),
            "course_title": row["course_title"],
            "title": "Follow-up chat",
            "subtitle": "Sit down with them: has the course helped, and is the behaviour still showing?",
            "last_label": row["review_note"] or "",
            "action_label": "Record chat",
            "action_url": "/mentor/enrolment/%s/follow-up" % row["id"],
        }
        # Missed once the week it was due in has passed.
        if overdue_after and today_iso > overdue_after:
            item["chip"] = "missed " + pretty_week(week_of)
            item["chip_kind"] = "late"
            item["light"] = "red"
            attention.append(item)
        elif row["review_date"] <= end_of_week:
            item["chip"] = pretty_week(week_of)
            item["chip_kind"] = "due"
            item["light"] = "amber"
            this_week.append(item)
        else:
            item["chip"] = pretty_week(week_of)
            item["chip_kind"] = "due"
            item["ahead"] = ahead(row["review_date"])
            item["light"] = "grey"
            coming.append(item)

    for group in (attention, this_week, coming, seen):
        for item in group:
            # The chip and the last-seen line often say the same thing ("not seen
            # for 2 weeks" beside "last seen 2 weeks ago"). Keep the chip.
            chip = (item.get("chip") or "").replace("not seen for ", "").replace("done ", "")
            last = (item.get("last_label") or "").replace("last seen ", "").replace(" ago", "")
            chip = chip.replace(" ago", "")
            if chip and last and chip.strip() == last.strip():
                item["last_label"] = ""

    coming.sort(key=lambda i: i.get("planned") or "9999")

    # Every session date set for a future week, whatever state the course is in.
    # Dates inside this week are deliberately left out: they are already sitting
    # in "This week" or "Behind", and listing them twice makes the page lie about
    # how much there is to do.
    booked_sessions = []
    for row in conn.execute(
        """SELECT s.planned_date, s.week_number, e.id AS enrolment_id, e.pupil_id,
                  p.forename, p.surname, c.title AS course_title
           FROM session_schedule s
           JOIN enrolments e ON e.id = s.enrolment_id
           JOIN pupils p ON p.id = e.pupil_id
           JOIN courses c ON c.id = e.course_id
           WHERE e.mentor_id = ? AND e.status = 'active' AND p.status = 'active'
             AND s.planned_date IS NOT NULL AND s.planned_date > ?
             AND s.week_number > e.current_week
           ORDER BY s.planned_date, p.surname""",
        (user["id"], end_of_week)).fetchall():
        booked_sessions.append({
            "kind": "session",
            "light": "grey",
            "pupil_id": row["pupil_id"],
            "pupil_name": name_of(row),
            "course_title": row["course_title"],
            "title": "Session %d of %d" % (row["week_number"], SESSIONS_PER_COURSE),
            "chip": pretty_date(row["planned_date"]),
            "chip_kind": "due",
            "ahead": ahead(row["planned_date"]),
            "last_label": "",
            "planned": row["planned_date"],
            "enrolment_id": row["enrolment_id"],
            "week_number": row["week_number"],
            "action_label": "Open record",
            "action_url": "/mentor/pupils/%s" % row["pupil_id"],
            "plan_url": "/mentor/schedule/%s" % row["enrolment_id"],
        })

    # A mentor counts in pupils, not enrolments: one child on five courses is
    # one person to find time for, so "0 of 5" read as five children.
    pupils = {}
    for row in courses:
        p = pupils.setdefault(row["pupil_id"], {
            "pupil_id": row["pupil_id"],
            "name": name_of(row),
            "courses": 0,
            "seen_courses": 0,
            "last_session": None,
        })
        p["courses"] += 1
        last = row["last_session"]
        if last and (p["last_session"] is None or last > p["last_session"]):
            p["last_session"] = last
        if last and last >= monday_iso:
            p["seen_courses"] += 1
    pupil_rows = sorted(pupils.values(), key=lambda p: (p["seen_courses"] > 0, p["name"]))
    for p in pupil_rows:
        p["seen"] = p["seen_courses"] > 0
        gap = days_between(p["last_session"]) if p["last_session"] else None
        # Three states, not two. "Not this week" and "not since June" are very
        # different problems, and a single amber made them look identical. The
        # 14-day threshold is the one the course groups already use, so the whole
        # page means the same thing by "slipping".
        if p["seen"]:
            p["light"] = "green"
            p["status"] = "seen " + ago(p["last_session"])
        elif gap is not None and gap >= 14:
            p["light"] = "red"
            p["status"] = "last seen " + ago(p["last_session"])
        elif p["last_session"]:
            p["light"] = "amber"
            p["status"] = "last seen " + ago(p["last_session"])
        else:
            p["light"] = "red"
            p["status"] = "no sessions yet"

    summary = {
        "total_courses": total_courses,
        "pupils": len(pupil_rows),
        "pupils_seen": sum(1 for p in pupil_rows if p["seen"]),
        # Both counts, side by side. One pupil on four courses is one person to
        # find time for and four sessions to run, and the page was only ever
        # showing one of those two numbers at a time.
        "pupils_not_seen": sum(1 for p in pupil_rows if not p["seen"]),
        "courses_seen": sum(1 for i in seen if i["kind"] == "session"),
        "seen": len(seen),
        "attention": len(attention),
        "this_week": len(this_week),
        # This week only. Anything behind is already counted in "attention", and
        # listing it twice made the breakdown add up to more than the work.
        "sessions_due": sum(1 for i in this_week if i["kind"] == "session"),
        "writeups_due": sum(1 for i in this_week if i["kind"] == "summary"),
        "reviews_due": sum(1 for i in this_week if i["kind"] == "review"),
    }
    # "rows", not "items": in a template dict.items is the built-in method, so a
    # bucket keyed that way is always truthy and every group renders as full.
    buckets = [
        {"key": "attention", "title": "Behind", "rows": attention,
         "blurb": "Do these first."},
        {"key": "this_week", "title": "This week", "rows": this_week,
         "blurb": "Not seen yet this week."},
        # Booked work, a group each. These answer "what's in the diary", not
        # "what's outstanding", so they are built from the dates themselves
        # rather than from what's left over above — a course seen this week
        # still has next week's session booked, and a mentor wants to see it.
        {"key": "coming_sessions", "title": "Scheduled mentoring sessions",
         "rows": booked_sessions,
         "blurb": "Sessions you've set a date for, beyond this week.",
         # Shown even when empty: a mentor who has never opened the planner has
         # no other way to learn it exists, and an empty diary is itself worth
         # seeing.
         "always": True,
         "empty": "No sessions booked yet. Open a pupil's course and use "
                  "\u201cSet session dates\u201d to plan ahead."},
        {"key": "coming_reviews", "title": "Follow-up chats",
         "rows": [r for r in coming if r["kind"] == "review"],
         "blurb": "Booked when a course finished.",
         "always": True,
         "empty": "No follow-ups booked. One is agreed each time a course is "
                  "closed."},
        {"key": "seen", "title": "Done this week", "rows": seen,
         "blurb": ""},
    ]

    # Within a group, split by kind. Three different jobs were sitting in one
    # run of rows — a session with a pupil, a write-up for staff, and a chat
    # weeks after the course — and they read as interchangeable.
    kind_labels = [
        ("session", "Mentoring session", "Mentoring sessions"),
        ("summary", "Course summary", "Course summaries"),
        ("review", "Follow-up chat", "Follow-up chats"),
    ]
    for bucket in buckets:
        sections = []
        for kind, one, many in kind_labels:
            rows = [r for r in bucket["rows"] if r["kind"] == kind]
            if rows:
                sections.append({
                    "kind": kind,
                    "label": one if len(rows) == 1 else many,
                    "count": len(rows),
                    "rows": rows,
                })
        # A label above a single kind is just the group heading again, so it
        # only earns its place when there is more than one kind to tell apart.
        bucket["sections"] = sections
        bucket["show_labels"] = len(sections) > 1
    return summary, buckets, pupil_rows


@router.get("/mentor/schedule")
def mentor_schedule(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn = db.get_conn()
    try:
        summary, buckets, pupil_rows = schedule_for(conn, user)
    finally:
        conn.close()
    return render("schedule.html", user=user, summary=summary, buckets=buckets,
                  pupils=pupil_rows, flash=flash_from_query(request))


@router.get("/mentor")
def mentor_home(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn = db.get_conn()
    try:
        pupils = conn.execute(
            """SELECT pupils.*,
                      (SELECT count(*) FROM enrolments WHERE enrolments.pupil_id = pupils.id AND enrolments.mentor_id = ? AND enrolments.status='active') as active_enrolments
               FROM pupils
               WHERE establishment_id=? AND status='active'
               AND id IN (SELECT pupil_id FROM enrolments WHERE mentor_id=?)
               ORDER BY surname""",
            (user["id"], user["establishment_id"], user["id"]),
        ).fetchall()
        enrolments = conn.execute(
            """SELECT enrolments.*, pupils.forename, pupils.surname, courses.title as course_title,
                      COALESCE((SELECT MAX(date) FROM session_records
                                WHERE session_records.enrolment_id = enrolments.id),
                               enrolments.start_date) AS last_activity
               FROM enrolments
               JOIN pupils ON pupils.id = enrolments.pupil_id
               JOIN courses ON courses.id = enrolments.course_id
               WHERE enrolments.mentor_id=? ORDER BY enrolments.status, pupils.surname""",
            (user["id"],),
        ).fetchall()
        # Counts the same items the Schedule page puts under "This week", so the
        # number and the page can never disagree. It used to count active courses
        # with no session recorded in seven days, which is a different thing
        # entirely: a course planned for next Tuesday looked identical to one
        # nobody had touched since September.
        sched_summary, _, _ = schedule_for(conn, user)
        due_this_week = sched_summary["this_week"] + sched_summary["attention"]
        removed_pupils = {r["pupil_id"] for r in conn.execute(
            "SELECT pupil_id FROM mentoring_list_removals WHERE mentor_id=?",
            (user["id"],)).fetchall()}
        # A link just generated, shown against its own course. Checked against
        # this mentor's own enrolments, so a token from elsewhere shows nothing.
        share_token = (request.query.get("share", [""])[0] or "").strip() or None
        share_enrolment_id = None
        if share_token:
            init_share_links(conn)
            found = conn.execute(
                """SELECT enrolment_id FROM enrolment_share_links
                   JOIN enrolments ON enrolments.id = enrolment_share_links.enrolment_id
                   WHERE token=? AND enrolments.mentor_id=?""",
                (share_token, user["id"])).fetchone()
            share_enrolment_id = found["enrolment_id"] if found else None
            if not found:
                share_token = None
    finally:
        conn.close()
    # The list is about pupils, not enrolments. A pupil on three courses was
    # appearing as three rows with the same name, which reads as three children.
    by_pupil = {}
    for e in enrolments:
        entry = by_pupil.setdefault(e["pupil_id"], {
            "pupil_id": e["pupil_id"],
            "forename": e["forename"],
            "surname": e["surname"],
            "courses": [],
        })
        entry["courses"].append(e)
    mentoring_list = sorted(by_pupil.values(), key=lambda p: (p["surname"], p["forename"]))
    for entry in mentoring_list:
        entry["active"] = sum(1 for c in entry["courses"] if c["status"] == "active")
        entry["completed"] = sum(1 for c in entry["courses"] if c["status"] == "completed")
    # A pupil used to drop off the moment their last course finished, so someone
    # the mentor was still keeping an eye on disappeared without anyone deciding
    # it. They now move to a second list instead, and stay there for three weeks
    # — long enough to write up, issue a certificate, hold the follow-up chat, or
    # start another course, and short enough that the page doesn't become an
    # archive of everyone ever mentored.
    #
    # Removal only hides a pupil with nothing active: enrolled on a new course
    # later, they come back on their own rather than needing to be un-removed.
    cutoff = (datetime.date.today() - datetime.timedelta(days=INACTIVE_LIST_DAYS)).isoformat()
    for entry in mentoring_list:
        entry["can_remove"] = entry["active"] == 0
        # When the work actually stopped, taken from the last session recorded
        # rather than a status flag, because nothing records a completion date.
        entry["last_activity"] = max((c["last_activity"] for c in entry["courses"]
                                      if c["last_activity"]), default=None)
    inactive_list = [e for e in mentoring_list
                     if e["active"] == 0
                     and e["pupil_id"] not in removed_pupils
                     and (e["last_activity"] or "") >= cutoff]
    mentoring_list = [entry for entry in mentoring_list if entry["active"] > 0]

    # Reviews the mentor agreed at the end of a course. Only ones that have come
    # round: a review three weeks away isn't work yet, and listing it would
    # teach them to ignore the list.
    today = datetime.date.today().isoformat()
    conn = db.get_conn()
    try:
        rows = conn.execute(
            """SELECT e.id, e.review_date, e.review_note, e.pupil_id,
                      p.forename, p.surname, c.title AS course_title
               FROM enrolments e
               JOIN pupils p ON p.id = e.pupil_id
               JOIN courses c ON c.id = e.course_id
               WHERE e.review_date IS NOT NULL
                 AND e.review_done = 0 AND p.status = 'active'
                 AND (EXISTS (SELECT 1 FROM enrolments a
                              WHERE a.pupil_id = e.pupil_id AND a.status = 'active'
                                AND a.mentor_id = ?)
                      OR (e.mentor_id = ?
                          AND NOT EXISTS (SELECT 1 FROM enrolments a
                                          WHERE a.pupil_id = e.pupil_id
                                            AND a.status = 'active')))
               ORDER BY e.review_date""",
            (user["id"], user["id"])).fetchall()
    finally:
        conn.close()
    reviews_due = []
    for row in rows:
        if row["review_date"] > today:
            continue
        overdue_after = review_overdue_from(row["review_date"])
        reviews_due.append(dict(row,
                                week_of=review_week_of(row["review_date"]),
                                overdue=bool(overdue_after and today > overdue_after)))

    return render("mentor_home.html", user=user, pupils=pupils, enrolments=enrolments,
                  mentoring_list=mentoring_list, inactive_list=inactive_list,
                  inactive_days=INACTIVE_LIST_DAYS,
                  share_token=share_token, share_enrolment_id=share_enrolment_id,
                  base_url=os.environ.get("APP_BASE_URL", "").rstrip("/"),
                  due_this_week=due_this_week, reviews_due=reviews_due,
                  flash=flash_from_query(request))


@router.get("/mentor/pupils/new")
def new_pupil_form(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    gate = require_agreement(user)
    if gate:
        return gate
    return render("pupil_new.html", user=user, flash=flash_from_query(request))


@router.post("/mentor/pupils/new")
def new_pupil_submit(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    gate = require_agreement(user)
    if gate:
        return gate
    # Cased on the way in rather than on display: a certificate, a PDF and a
    # report all render this name, and only one of them would remember a filter.
    forename = person_name(request.field("forename", ""))
    surname = person_name(request.field("surname", ""))
    dob = request.field("date_of_birth", "").strip()
    year_group = request.field("year_group", "").strip()
    form_class = request.field("form_class", "").strip() or None

    if not (forename and surname and dob and year_group):
        return with_flash("/mentor/pupils/new", "Forename, surname, date of birth and year group are all required.", "error")

    conn = db.get_conn()
    try:
        # Matched on name and date of birth, case- and space-insensitively: two
        # staff adding the same child a fortnight apart is the way a duplicate
        # profile gets made, and the second one silently splits the history.
        existing = conn.execute(
            """SELECT id, forename, surname, status FROM pupils
               WHERE establishment_id=?
                 AND lower(trim(forename))=lower(trim(?))
                 AND lower(trim(surname))=lower(trim(?))
                 AND date_of_birth=?""",
            (user["establishment_id"], forename, surname, dob)).fetchone()
        if existing:
            name = f"{existing['forename']} {existing['surname']}"
            # A mentor who already works with this child wants the profile: it
            # lists the courses they are on. A mentor who does not cannot open
            # that page, so they go to the one that explains why and offers to
            # enrol. It carries its own wording, so no flash is attached.
            if not may_access_pupil(conn, existing["id"], user):
                return redirect(f"/mentor/pupils/{existing['id']}")
            if existing["status"] != "active":
                message = (f"{name} is already on Phil, but their profile is archived. "
                           f"Restore it rather than adding them again.")
            else:
                message = f"{name} is already on Phil. Open their profile to enrol them on a course."
            return with_flash(f"/mentor/pupils/{existing['id']}", message, "error")

        cur = conn.execute(
            """INSERT INTO pupils (establishment_id, forename, surname, date_of_birth,
               year_group, form_class, status, created_by, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (user["establishment_id"], forename, surname, dob, year_group, form_class,
             "active", user["id"], db.now()),
        )
        pupil_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    return with_flash(f"/mentor/enrol/{pupil_id}", f"{forename} {surname} added. Now enrol them on a course.", "ok")


@router.get("/mentor/pupils/<pupil_id>")
def pupil_profile(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn = db.get_conn()
    try:
        if not may_access_pupil(conn, request.params["pupil_id"], user):
            outside = pupil_outside_list_response(conn, request.params["pupil_id"], user)
            if outside:
                return outside
            return Response("Pupil not found", status="404 Not Found")
        pupil = conn.execute("SELECT * FROM pupils WHERE id=?",
                              (request.params["pupil_id"],)).fetchone()
        enrolments = conn.execute(
            """SELECT enrolments.*, courses.id as course_id, courses.title as course_title, courses.id as course_id,
                      users.name as mentor_name
               FROM enrolments
               JOIN courses ON courses.id = enrolments.course_id
               JOIN users ON users.id = enrolments.mentor_id
               WHERE pupil_id=? ORDER BY enrolments.created_at DESC""",
            (pupil["id"],),
        ).fetchall()
        enrolment_data = []
        for e in enrolments:
            records = conn.execute(
                """SELECT session_records.*, weeks.title as week_title, weeks.week_number
                   FROM session_records JOIN weeks ON weeks.id = session_records.week_id
                   WHERE enrolment_id=? ORDER BY weeks.week_number""",
                (e["id"],),
            ).fetchall()
            cert = conn.execute("SELECT * FROM certificates WHERE enrolment_id=?", (e["id"],)).fetchone()
            reflection = conn.execute("SELECT * FROM completion_reflections WHERE enrolment_id=?", (e["id"],)).fetchone()
            next_planned = conn.execute(
                "SELECT planned_date FROM session_schedule WHERE enrolment_id=? AND week_number=?",
                (e["id"], e["current_week"] + 1),
            ).fetchone()
            follow_up = follow_up_for(conn, e["id"])
            enrolment_data.append({"enrolment": e, "records": records, "certificate": cert,
                                    "reflection": reflection,
                                    "follow_up": follow_up,
                                    "follow_up_earliest": follow_up_earliest(conn, e["id"]),
                                    "next_planned": next_planned["planned_date"] if next_planned else None})
    finally:
        conn.close()
    # today is used to mark a review overdue; the default is the same three-week
    # gap the completion screen suggests, so both routes agree.
    # Shown only just after it was made or regenerated, from the query string.
    # The link is not put on the page every time: a page that always displays
    # it invites it being read over a shoulder, and the mentor only needs it at
    # the moment they are sending it.
    share_token = (request.query.get("share", [""])[0] or "").strip() or None
    share_enrolment_id = None
    if share_token:
        conn2 = db.get_conn()
        try:
            init_share_links(conn2)
            row = conn2.execute(
                """SELECT enrolment_share_links.enrolment_id FROM enrolment_share_links
                   JOIN enrolments ON enrolments.id = enrolment_share_links.enrolment_id
                   WHERE enrolment_share_links.token=? AND enrolments.pupil_id=?""",
                (share_token, pupil["id"])).fetchone()
        finally:
            conn2.close()
        # A token that isn't this pupil's is ignored rather than displayed.
        share_enrolment_id = row["enrolment_id"] if row else None
        if not row:
            share_token = None

    return render("pupil_profile.html", user=user, pupil=pupil, enrolment_data=enrolment_data,
                  share_token=share_token, share_enrolment_id=share_enrolment_id,
                  base_url=os.environ.get("APP_BASE_URL", "").rstrip("/"),
                  helped_labels=HELPED_LABELS, behaviour_labels=BEHAVIOUR_LABELS,
                  next_step_labels=NEXT_STEP_LABELS,
                  today=datetime.date.today().isoformat(),
                  review_week_of=review_week_of,
                  review_overdue_from=review_overdue_from,
                  default_review_date=(datetime.date.today() + datetime.timedelta(days=21)).isoformat(),
                  flash=flash_from_query(request))


@router.post("/mentor/pupils/<pupil_id>/remove-from-list")
def remove_from_mentoring_list(request):
    """Take a pupil off this mentor's list once their courses have finished.

    This is a view, not a deletion: the pupil, their records and their finished
    courses are untouched, and another mentor's list is unaffected. If they are
    enrolled on a new course later they come back on their own.
    """
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    pupil_id = request.params["pupil_id"]
    conn = db.get_conn()
    try:
        # The pupil has to be one of theirs, in their establishment, with nothing
        # still running. Removing a pupil mid-course would hide live work.
        row = conn.execute(
            """SELECT p.id,
                      (SELECT count(*) FROM enrolments e
                        WHERE e.pupil_id = p.id AND e.mentor_id = ? AND e.status = 'active') AS active
               FROM pupils p
               WHERE p.id = ? AND p.establishment_id = ?
                 AND p.id IN (SELECT pupil_id FROM enrolments WHERE mentor_id = ?)""",
            (user["id"], pupil_id, user["establishment_id"], user["id"])).fetchone()
        if row is None:
            return render_done(user, "Not found",
                               "That pupil isn't on your list.", "/mentor")
        if row["active"]:
            return render_done(user, "Still on a course",
                               "This pupil has a course in progress, so they stay on your list "
                               "until it finishes.", "/mentor")
        conn.execute(
            """INSERT OR IGNORE INTO mentoring_list_removals (mentor_id, pupil_id, removed_at)
               VALUES (?, ?, ?)""",
            (user["id"], pupil_id, datetime.date.today().isoformat()))
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Removed from your list",
                       "Their records and finished courses are kept, and they'll reappear if "
                       "you enrol them on something new.", "/mentor")


@router.post("/mentor/pupils/<pupil_id>/archive")
def archive_pupil(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn = db.get_conn()
    try:
        conn.execute("UPDATE pupils SET status='archived' WHERE id=? AND establishment_id=?",
                      (request.params["pupil_id"], user["establishment_id"]))
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Pupil archived", "Their records are kept and they can be reactivated at any time.", "/mentor")


@router.post("/mentor/pupils/<pupil_id>/reactivate")
def reactivate_pupil(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn = db.get_conn()
    try:
        conn.execute("UPDATE pupils SET status='active' WHERE id=? AND establishment_id=?",
                      (request.params["pupil_id"], user["establishment_id"]))
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Pupil reactivated", "They're active again and back on their mentor's list.", f"/mentor/pupils/{request.params['pupil_id']}", back_label="View pupil")


@router.get("/mentor/pupils")
def mentor_pupils(request):
    """A mentor's own pupils. Same page as the admin list, scoped to them."""
    return _pupils_list(request, roles=["mentor", "admin"], own_only=True)


@router.get("/admin/pupils")
def admin_pupils(request):
    return _pupils_list(request, roles=["admin"], own_only=False)


def _pupils_list(request, roles, own_only):
    user, err = require(request, roles=roles)
    if err:
        return err
    status_filter = request.query.get("status", ["active"])[0]
    conn = db.get_conn()
    try:
        if own_only:
            # Anyone this mentor has worked with, not only those mid-course.
            # It used to require an active enrolment, on the stated grounds of
            # matching the mentoring list — but that list keeps a pupil after
            # their course finishes. So a finished pupil was on the home page
            # and missing here, and a mentor who removed them from the home
            # page could no longer reach them at all, which made enrolling them
            # on a second course impossible without an admin.
            if status_filter == "active":
                pupils = conn.execute(
                    """SELECT * FROM pupils WHERE establishment_id=? AND status=?
                         AND id IN (SELECT pupil_id FROM enrolments
                                    WHERE mentor_id=? AND status IN ('active','completed'))
                       ORDER BY surname, forename""",
                    (user["establishment_id"], status_filter, user["id"]),
                ).fetchall()
            else:
                pupils = conn.execute(
                    """SELECT * FROM pupils WHERE establishment_id=? AND status=?
                         AND id IN (SELECT pupil_id FROM enrolments WHERE mentor_id=?)
                       ORDER BY surname, forename""",
                    (user["establishment_id"], status_filter, user["id"]),
                ).fetchall()
        else:
            pupils = conn.execute(
                "SELECT * FROM pupils WHERE establishment_id=? AND status=? ORDER BY surname, forename",
                (user["establishment_id"], status_filter),
            ).fetchall()
        pupil_data = []
        for p in pupils:
            enrolments = conn.execute(
                """SELECT enrolments.status, courses.title as course_title, users.name as mentor_name
                   FROM enrolments
                   JOIN courses ON courses.id = enrolments.course_id
                   JOIN users ON users.id = enrolments.mentor_id
                   WHERE pupil_id=? ORDER BY enrolments.created_at DESC""",
                (p["id"],),
            ).fetchall()
            pupil_data.append({"pupil": p, "enrolments": enrolments})
    finally:
        conn.close()
    return render("admin_pupils.html", user=user, pupil_data=pupil_data,
                  status_filter=status_filter, own_only=own_only,
                  base_path="/mentor/pupils" if own_only else "/admin/pupils",
                  flash=flash_from_query(request))


@router.get("/admin/reassign-mentor")
def admin_reassign_mentor_list(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        rows = conn.execute(
            """SELECT enrolments.id as enrolment_id, pupils.id as pupil_id, pupils.forename, pupils.surname,
                      courses.title as course_title, users.name as mentor_name
               FROM enrolments
               JOIN pupils ON pupils.id = enrolments.pupil_id
               JOIN courses ON courses.id = enrolments.course_id
               JOIN users ON users.id = enrolments.mentor_id
               WHERE pupils.establishment_id=? AND pupils.status='active' AND enrolments.status='active'
               ORDER BY pupils.surname, pupils.forename, pupils.id, courses.title""",
            (user["establishment_id"],),
        ).fetchall()
    finally:
        conn.close()

    pupils = []
    by_pupil = {}
    for row in rows:
        group = by_pupil.get(row["pupil_id"])
        if group is None:
            name = ((row["forename"] or "") + " " + (row["surname"] or "")).strip()
            group = {
                "pupil_id": row["pupil_id"],
                "name": name,
                "courses": [],
                "mentors": [],
            }
            by_pupil[row["pupil_id"]] = group
            pupils.append(group)
        group["courses"].append({
            "enrolment_id": row["enrolment_id"],
            "course_title": row["course_title"],
            "mentor_name": row["mentor_name"],
        })
        # Reassigning moves every active course a pupil holds with that mentor,
        # so the pupil-level button only needs one enrolment to act on.
        if not group.get("reassign_enrolment_id"):
            group["reassign_enrolment_id"] = row["enrolment_id"]
        if row["mentor_name"] not in group["mentors"]:
            group["mentors"].append(row["mentor_name"])

    for group in pupils:
        count = len(group["courses"])
        group["course_label"] = "1 course" if count == 1 else "%d courses" % count
        if len(group["mentors"]) == 1:
            group["mentor_label"] = group["mentors"][0]
        else:
            group["mentor_label"] = "%d mentors" % len(group["mentors"])

    return render("reassign_mentor_list.html", user=user, pupils=pupils, flash=flash_from_query(request))


@router.get("/admin/enrolments/<enrolment_id>/reassign")
def admin_reassign_form(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT enrolments.*, pupils.forename, pupils.surname, pupils.establishment_id,
                      courses.title as course_title, users.name as mentor_name
               FROM enrolments
               JOIN pupils ON pupils.id = enrolments.pupil_id
               JOIN courses ON courses.id = enrolments.course_id
               JOIN users ON users.id = enrolments.mentor_id
               WHERE enrolments.id=?""",
            (request.params["enrolment_id"],),
        ).fetchone()
        if not enrolment or enrolment["establishment_id"] != user["establishment_id"]:
            return Response("Not found", status="404 Not Found")
        mentors = conn.execute(
            """SELECT id, name FROM users WHERE establishment_id=? AND role IN ('admin','mentor')
               AND status='active' AND id != ? ORDER BY name""",
            (user["establishment_id"], enrolment["mentor_id"]),
        ).fetchall()
        # How many other active courses this pupil has with the same mentor, so
        # the form can offer to move them together rather than leaving an admin
        # to repeat the job once per course.
        other_active = conn.execute(
            """SELECT COUNT(*) AS n FROM enrolments
               WHERE pupil_id=? AND mentor_id=? AND status='active' AND id != ?""",
            (enrolment["pupil_id"], enrolment["mentor_id"], enrolment["id"])).fetchone()["n"]
    finally:
        conn.close()
    return render("enrolment_reassign.html", user=user, enrolment=enrolment, mentors=mentors,
                  other_active=other_active, flash=flash_from_query(request))


@router.post("/admin/enrolments/<enrolment_id>/reassign")
def admin_reassign_submit(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    new_mentor_id = request.field("mentor_id")
    if not new_mentor_id:
        return with_flash(f"/admin/enrolments/{request.params['enrolment_id']}/reassign",
                           "Choose a mentor to reassign to.", "error")
    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT enrolments.*, pupils.forename, pupils.surname, pupils.establishment_id,
                      courses.title AS course_title
               FROM enrolments
               JOIN pupils ON pupils.id = enrolments.pupil_id
               JOIN courses ON courses.id = enrolments.course_id
               WHERE enrolments.id=?""",
            (request.params["enrolment_id"],),
        ).fetchone()
        if not enrolment or enrolment["establishment_id"] != user["establishment_id"]:
            return Response("Not found", status="404 Not Found")
        new_mentor = conn.execute(
            "SELECT * FROM users WHERE id=? AND establishment_id=? AND role IN ('admin','mentor') AND status='active'",
            (new_mentor_id, user["establishment_id"]),
        ).fetchone()
        if not new_mentor:
            return with_flash(f"/admin/enrolments/{enrolment['id']}/reassign",
                               "That mentor could not be found.", "error")

        # Reassigning a pupil moves all of their active mentoring. Splitting a
        # pupil between two mentors is not something a school asks for, and a
        # part-moved pupil is worse than either: the new mentor sees an
        # incomplete picture and nobody notices the gap.
        #
        # Completed and withdrawn courses stay with the original mentor, because
        # they are a record of who actually did that work.
        moved = conn.execute(
            """SELECT id FROM enrolments
               WHERE pupil_id=? AND mentor_id=? AND status='active'""",
            (enrolment["pupil_id"], enrolment["mentor_id"])).fetchall()
        ids = [r["id"] for r in moved] or [enrolment["id"]]
        conn.executemany("UPDATE enrolments SET mentor_id=? WHERE id=?",
                         [(new_mentor_id, i) for i in ids])
        db.log_action(conn, user["id"], "enrolment_reassigned", "enrolment", enrolment["id"],
                      f"{enrolment['forename']} {enrolment['surname']}: {len(ids)} active course(s) "
                      f"moved to {new_mentor['name']}")
        conn.commit()
    finally:
        conn.close()
    name = f"{enrolment['forename']} {enrolment['surname']}"
    if len(ids) == 1:
        detail = f"{name}'s course is now with {new_mentor['name']}."
    else:
        detail = (f"All {len(ids)} of {name}'s active courses are now with "
                  f"{new_mentor['name']}.")
    return render_done(user, "Pupil reassigned", detail,
                        f"/mentor/pupils/{enrolment['pupil_id']}", back_label="View pupil")


@router.get("/admin/pupils/<pupil_id>/delete")
def admin_pupil_delete_form(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        pupil = conn.execute("SELECT * FROM pupils WHERE id=? AND establishment_id=?",
                              (request.params["pupil_id"], user["establishment_id"])).fetchone()
        if not pupil:
            return Response("Not found", status="404 Not Found")
    finally:
        conn.close()
    return render("pupil_delete_confirm.html", user=user, pupil=pupil, flash=flash_from_query(request))


@router.post("/admin/pupils/<pupil_id>/delete")
def admin_pupil_delete_submit(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        pupil = conn.execute("SELECT * FROM pupils WHERE id=? AND establishment_id=?",
                              (request.params["pupil_id"], user["establishment_id"])).fetchone()
        if not pupil:
            return Response("Not found", status="404 Not Found")
        expected = f"{pupil['forename']} {pupil['surname']}"
        typed = request.field("confirm_name", "").strip()
        if typed != expected:
            return with_flash(f"/admin/pupils/{pupil['id']}/delete",
                               "The typed name did not match. Nothing was deleted.", "error")
        enrolment_ids = [r["id"] for r in conn.execute(
            "SELECT id FROM enrolments WHERE pupil_id=?", (pupil["id"],)).fetchall()]
        for eid in enrolment_ids:
            conn.execute("DELETE FROM session_records WHERE enrolment_id=?", (eid,))
            conn.execute("DELETE FROM session_schedule WHERE enrolment_id=?", (eid,))
            conn.execute("DELETE FROM certificates WHERE enrolment_id=?", (eid,))
            conn.execute("DELETE FROM completion_reflections WHERE enrolment_id=?", (eid,))
        conn.execute("DELETE FROM enrolments WHERE pupil_id=?", (pupil["id"],))
        conn.execute("DELETE FROM pupil_parent_links WHERE pupil_id=?", (pupil["id"],))
        conn.execute("DELETE FROM pupils WHERE id=?", (pupil["id"],))
        db.log_action(conn, user["id"], "pupil_permanently_deleted", "pupil", pupil["id"], expected)
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Record deleted", f"{expected}'s record has been permanently deleted.", "/admin/pupils", back_label="Back to pupils")


@router.get("/admin/mentors/<mentor_id>/remove")
def admin_mentor_remove_form(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        mentor = conn.execute(
            "SELECT * FROM users WHERE id=? AND establishment_id=? AND role='mentor' AND status='active'",
            (request.params["mentor_id"], user["establishment_id"]),
        ).fetchone()
        if not mentor:
            return Response("Not found", status="404 Not Found")
        active_count = conn.execute(
            "SELECT count(*) c FROM enrolments WHERE mentor_id=? AND status='active'", (mentor["id"],)
        ).fetchone()["c"]
        other_mentors = conn.execute(
            """SELECT id, name FROM users WHERE establishment_id=? AND role IN ('admin','mentor')
               AND status='active' AND id != ? ORDER BY name""",
            (user["establishment_id"], mentor["id"]),
        ).fetchall()
    finally:
        conn.close()
    return render("mentor_remove_confirm.html", user=user, mentor=mentor, active_count=active_count,
                  other_mentors=other_mentors, flash=flash_from_query(request))


@router.post("/admin/mentors/<mentor_id>/remove")
def admin_mentor_remove_submit(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        mentor = conn.execute(
            "SELECT * FROM users WHERE id=? AND establishment_id=? AND role='mentor' AND status='active'",
            (request.params["mentor_id"], user["establishment_id"]),
        ).fetchone()
        if not mentor:
            return Response("Not found", status="404 Not Found")
        active_count = conn.execute(
            "SELECT count(*) c FROM enrolments WHERE mentor_id=? AND status='active'", (mentor["id"],)
        ).fetchone()["c"]
        reassign_to = request.field("reassign_to")
        new_mentor = None
        if active_count > 0:
            if not reassign_to:
                return with_flash(f"/admin/mentors/{mentor['id']}/remove",
                                   "Choose who should take over their active mentoring list.", "error")
            new_mentor = conn.execute(
                "SELECT * FROM users WHERE id=? AND establishment_id=? AND status='active'",
                (reassign_to, user["establishment_id"]),
            ).fetchone()
            if not new_mentor:
                return with_flash(f"/admin/mentors/{mentor['id']}/remove",
                                   "That mentor could not be found.", "error")
        typed = request.field("confirm_name", "").strip()
        if typed != mentor["name"]:
            return with_flash(f"/admin/mentors/{mentor['id']}/remove",
                               "The typed name did not match. Nothing was changed.", "error")
        if active_count > 0:
            conn.execute("UPDATE enrolments SET mentor_id=? WHERE mentor_id=? AND status='active'",
                         (reassign_to, mentor["id"]))
        conn.execute("UPDATE users SET status='removed' WHERE id=?", (mentor["id"],))
        conn.execute("DELETE FROM sessions WHERE user_id=?", (mentor["id"],))
        db.log_action(conn, user["id"], "mentor_removed", "user", mentor["id"],
                      f"{mentor['name']} removed" + (f", mentoring list moved to {new_mentor['name']}" if active_count > 0 else ""))
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Mentor removed", f"{mentor['name']} has lost access immediately. Every pupil record and past session they wrote stays exactly as it is.", "/admin", back_label="Continue")


@router.get("/mentor/pupils/<pupil_id>/link-parent")
def link_parent_form(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    gate = require_agreement(user)
    if gate:
        return gate
    conn = db.get_conn()
    try:
        pupil = conn.execute("SELECT * FROM pupils WHERE id=? AND establishment_id=?",
                              (request.params["pupil_id"], user["establishment_id"])).fetchone()
        if not pupil:
            return Response("Pupil not found", status="404 Not Found")
        links = conn.execute(
            """SELECT users.name, users.email, pupil_parent_links.relationship
               FROM pupil_parent_links JOIN users ON users.id = pupil_parent_links.parent_user_id
               WHERE pupil_id=?""",
            (pupil["id"],),
        ).fetchall()
        pending_requests = conn.execute(
            """SELECT parent_access_requests.*, users.name as requested_by_name
               FROM parent_access_requests JOIN users ON users.id = parent_access_requests.requested_by
               WHERE parent_access_requests.pupil_id=? AND parent_access_requests.status='pending'
               ORDER BY parent_access_requests.created_at DESC""",
            (pupil["id"],),
        ).fetchall()
    finally:
        conn.close()
    return render("link_parent.html", user=user, pupil=pupil, links=links,
                  pending_requests=pending_requests, flash=flash_from_query(request))


@router.post("/mentor/pupils/<pupil_id>/link-parent")
def link_parent_submit(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    gate = require_agreement(user)
    if gate:
        return gate
    pupil_id = request.params["pupil_id"]
    name = request.field("name", "").strip()
    email = request.field("email", "").strip().lower()
    relationship = request.field("relationship", "").strip() or None

    conn = db.get_conn()
    try:
        pupil = conn.execute("SELECT * FROM pupils WHERE id=? AND establishment_id=?",
                              (pupil_id, user["establishment_id"])).fetchone()
        if not pupil:
            return Response("Pupil not found", status="404 Not Found")

        if user["role"] == "mentor":
            # Mentors can only flag that a parent/carer should get access. An
            # admin has to review and grant it, see the approve/decline routes
            # below, this never creates an account or a link by itself.
            note = request.field("note", "").strip() or None
            if not name or not email:
                return with_flash(f"/mentor/pupils/{pupil_id}/link-parent",
                                   "Fill in the parent/carer's name and email.", "error")
            conn.execute(
                """INSERT INTO parent_access_requests
                   (pupil_id, establishment_id, requested_by, parent_name, parent_email,
                    relationship, note, status, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (pupil_id, user["establishment_id"], user["id"], name, email,
                 relationship, note, "pending", db.now()),
            )
            conn.execute(
                """INSERT INTO notifications (type, recipient, establishment_id, payload, status, sent_at)
                   VALUES (?,?,?,?,?,?)""",
                ("parent_access_requested", "admin", user["establishment_id"],
                 f"{user['name']} requested parent/carer access for {pupil['forename']} {pupil['surname']} "
                 f"(parent/carer: {name}). Review it from the pupil's page.",
                 "unread", db.now()),
            )
            conn.commit()
            return with_flash(f"/mentor/pupils/{pupil_id}",
                               "Request sent. An admin needs to review and approve it before "
                               f"{name} can sign in.", "ok")

        # Admin: grants access directly, same as before.
        password = request.field("password", "")
        if not name or not email or len(password) < 8:
            return with_flash(f"/mentor/pupils/{pupil_id}/link-parent",
                               "Fill in every field. Password needs at least 8 characters.", "error")

        existing = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
        if existing:
            parent_user_id = existing["id"]
            already_linked = conn.execute(
                "SELECT id FROM pupil_parent_links WHERE pupil_id=? AND parent_user_id=?",
                (pupil_id, parent_user_id),
            ).fetchone()
            if already_linked:
                return with_flash(f"/mentor/pupils/{pupil_id}/link-parent",
                                   "That parent/carer is already linked to this pupil.", "error")
        else:
            parent_user_id = authlib.create_user(conn, None, "parent_carer", name, email, password)

        conn.execute(
            """INSERT INTO pupil_parent_links (pupil_id, parent_user_id, relationship, verified_by, created_at)
               VALUES (?,?,?,?,?)""",
            (pupil_id, parent_user_id, relationship, user["id"], db.now()),
        )
        conn.commit()
    finally:
        conn.close()
    return with_flash(f"/mentor/pupils/{pupil_id}", f"{name} linked as a parent/carer.", "ok")


@router.post("/admin/parent-requests/<request_id>/approve")
def parent_request_approve(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    request_id = request.params["request_id"]
    password = request.field("password", "")

    conn = db.get_conn()
    try:
        req = conn.execute(
            "SELECT * FROM parent_access_requests WHERE id=? AND establishment_id=? AND status='pending'",
            (request_id, user["establishment_id"]),
        ).fetchone()
        if not req:
            return Response("Request not found", status="404 Not Found")

        pupil = conn.execute("SELECT * FROM pupils WHERE id=?", (req["pupil_id"],)).fetchone()

        existing = conn.execute("SELECT id FROM users WHERE email=?", (req["parent_email"],)).fetchone()
        if existing:
            parent_user_id = existing["id"]
        else:
            if len(password) < 8:
                return with_flash(f"/mentor/pupils/{req['pupil_id']}/link-parent",
                                   "Set a temporary password of at least 8 characters to approve this request.",
                                   "error")
            parent_user_id = authlib.create_user(conn, None, "parent_carer",
                                                  req["parent_name"], req["parent_email"], password)

        already_linked = conn.execute(
            "SELECT id FROM pupil_parent_links WHERE pupil_id=? AND parent_user_id=?",
            (req["pupil_id"], parent_user_id),
        ).fetchone()
        if not already_linked:
            conn.execute(
                """INSERT INTO pupil_parent_links (pupil_id, parent_user_id, relationship, verified_by, created_at)
                   VALUES (?,?,?,?,?)""",
                (req["pupil_id"], parent_user_id, req["relationship"], user["id"], db.now()),
            )

        conn.execute(
            "UPDATE parent_access_requests SET status='approved', resolved_by=?, resolved_at=? WHERE id=?",
            (user["id"], db.now(), request_id),
        )
        db.log_action(conn, user["id"], "parent_access_approved", "pupil", req["pupil_id"],
                      f"{req['parent_name']} granted parent/carer access to {pupil['forename']} {pupil['surname']}")
        conn.commit()
    finally:
        conn.close()
    return with_flash(f"/mentor/pupils/{req['pupil_id']}",
                       f"{req['parent_name']} has been granted parent/carer access.", "ok")


@router.post("/admin/parent-requests/<request_id>/decline")
def parent_request_decline(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    request_id = request.params["request_id"]

    conn = db.get_conn()
    try:
        req = conn.execute(
            "SELECT * FROM parent_access_requests WHERE id=? AND establishment_id=? AND status='pending'",
            (request_id, user["establishment_id"]),
        ).fetchone()
        if not req:
            return Response("Request not found", status="404 Not Found")

        conn.execute(
            "UPDATE parent_access_requests SET status='declined', resolved_by=?, resolved_at=? WHERE id=?",
            (user["id"], db.now(), request_id),
        )
        db.log_action(conn, user["id"], "parent_access_declined", "pupil", req["pupil_id"],
                      f"Declined parent/carer access request for {req['parent_name']}")
        conn.commit()
        pupil_id = req["pupil_id"]
    finally:
        conn.close()
    return with_flash(f"/mentor/pupils/{pupil_id}", "Request declined.", "ok")


@router.get("/admin/parent-requests")
def admin_parent_requests(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        pending_requests = conn.execute(
            """SELECT parent_access_requests.*, users.name as requested_by_name,
                      pupils.forename, pupils.surname
               FROM parent_access_requests
               JOIN users ON users.id = parent_access_requests.requested_by
               JOIN pupils ON pupils.id = parent_access_requests.pupil_id
               WHERE parent_access_requests.establishment_id=? AND parent_access_requests.status='pending'
               ORDER BY parent_access_requests.created_at""",
            (user["establishment_id"],),
        ).fetchall()
    finally:
        conn.close()
    return render("parent_requests.html", user=user, pending_requests=pending_requests,
                  flash=flash_from_query(request))


@router.get("/admin/reassign-admin")
def admin_reassign_admin_form(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        mentors = conn.execute(
            "SELECT id, name, email FROM users WHERE establishment_id=? AND role='mentor' AND status='active' ORDER BY name",
            (user["establishment_id"],),
        ).fetchall()
    finally:
        conn.close()
    return render("reassign_admin.html", user=user, mentors=mentors, flash=flash_from_query(request))


@router.post("/admin/reassign-admin")
def admin_reassign_admin_submit(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    new_admin_id = request.field("mentor_id")
    if not new_admin_id:
        return with_flash("/admin/reassign-admin", "Choose a mentor to become the new admin.", "error")
    conn = db.get_conn()
    try:
        new_admin = conn.execute(
            "SELECT * FROM users WHERE id=? AND establishment_id=? AND role='mentor' AND status='active'",
            (new_admin_id, user["establishment_id"]),
        ).fetchone()
        if not new_admin:
            return with_flash("/admin/reassign-admin", "That mentor could not be found.", "error")
        conn.execute("UPDATE users SET role='mentor' WHERE id=?", (user["id"],))
        conn.execute("UPDATE users SET role='admin' WHERE id=?", (new_admin["id"],))
        db.log_action(conn, user["id"], "admin_role_reassigned", "user", new_admin["id"],
                      f"{user['name']} handed the admin role to {new_admin['name']}")
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Admin role reassigned",
                        f"{new_admin['name']} is now the admin for your establishment. You're now a mentor.",
                        "/mentor", back_label="Go to Mentor home")


def enrolment_context_value(raw):
    """'yes', 'no', or None for anything else.

    Anything unrecognised becomes None rather than a default, so a posted form
    with a missing or odd value records nothing instead of a wrong answer.
    """
    value = (raw or "").strip().lower()
    return value if value in ("yes", "no") else None


@router.get("/mentor/enrol/<pupil_id>")
def enrol_form(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    gate = require_agreement(user)
    if gate:
        return gate
    conn = db.get_conn()
    try:
        pupil = conn.execute("SELECT * FROM pupils WHERE id=? AND establishment_id=?",
                              (request.params["pupil_id"], user["establishment_id"])).fetchone()
        courses = conn.execute("SELECT * FROM courses WHERE status='published' ORDER BY module_number").fetchall()
        # Only an admin chooses who mentors a pupil. A mentor adding someone is
        # adding them to their own list, so there is nothing to choose.
        mentors = []
        if user["role"] in ("admin", "phil_staff"):
            mentors = conn.execute(
                """SELECT id, name FROM users
                   WHERE establishment_id=? AND role IN ('admin','mentor') AND status='active'
                   ORDER BY name""",
                (user["establishment_id"],)).fetchall()
    finally:
        conn.close()
    if not pupil:
        return Response("Pupil not found", status="404 Not Found")
    return render("enrol.html", user=user, pupil=pupil, courses=courses, mentors=mentors,
                  flash=flash_from_query(request))


@router.post("/mentor/enrol/<pupil_id>")
def enrol_submit(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    gate = require_agreement(user)
    if gate:
        return gate
    pupil_id = request.params["pupil_id"]
    course_id = request.field("course_id")

    conn = db.get_conn()
    try:
        sub = conn.execute(
            """SELECT subscriptions.* FROM subscriptions WHERE establishment_id=?""",
            (user["establishment_id"],),
        ).fetchone()
        if sub and sub["pupil_cap"]:
            enrolled_pupils = conn.execute(
                "SELECT count(DISTINCT pupil_id) FROM enrolments JOIN pupils ON pupils.id=enrolments.pupil_id WHERE pupils.establishment_id=?",
                (user["establishment_id"],),
            ).fetchone()[0]
            already_this_pupil = conn.execute(
                "SELECT count(*) FROM enrolments WHERE pupil_id=?", (pupil_id,)
            ).fetchone()[0]
            if enrolled_pupils >= sub["pupil_cap"] and already_this_pupil == 0:
                return with_flash(f"/mentor/pupils/{pupil_id}",
                                   f"Pilot pupil limit reached ({sub['pupil_cap']}). Convert to a paid plan to enrol more pupils.",
                                   "error")

        # A mentor always enrols onto their own list; the field is ignored for
        # them rather than trusted, so a hand-made request can't reassign.
        mentor_id = user["id"]
        if user["role"] in ("admin", "phil_staff"):
            chosen = (request.field("mentor_id", "") or "").strip()
            if chosen:
                valid = conn.execute(
                    """SELECT id FROM users WHERE id=? AND establishment_id=?
                       AND role IN ('admin','mentor') AND status='active'""",
                    (chosen, user["establishment_id"])).fetchone()
                if not valid:
                    return with_flash(f"/mentor/enrol/{pupil_id}",
                                       "Choose a mentor from the list.", "error")
                mentor_id = valid["id"]

        # Why this course was started. Three states, not two: a mentor who
        # skipped the question leaves NULL, so a report can say how many were
        # not recorded rather than counting silence as a no. Stored on the
        # enrolment because a pupil's circumstances change between courses.
        after_suspension = enrolment_context_value(request.field("after_suspension", ""))
        alternative_provision = enrolment_context_value(
            request.field("alternative_provision", ""))

        cur = conn.execute(
            """INSERT INTO enrolments (pupil_id, course_id, mentor_id, start_date, status,
               current_week, parent_access_enabled, after_suspension,
               alternative_provision, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (pupil_id, course_id, mentor_id, datetime.date.today().isoformat(), "active",
             0, 1, after_suspension, alternative_provision, db.now()),
        )
        # Taking a pupil on again clears any earlier removal from this mentor's
        # list. Without this they would reappear for the length of the course and
        # then silently vanish again on a decision made months ago.
        conn.execute(
            "DELETE FROM mentoring_list_removals WHERE mentor_id=? AND pupil_id=?",
            (mentor_id, pupil_id))
        conn.commit()
    finally:
        conn.close()
    return with_flash(f"/mentor/pupils/{pupil_id}", "Enrolled. The first session can be recorded whenever it happens.", "ok")


@router.get("/mentor/session/<enrolment_id>")
def session_form(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn_chk = db.get_conn()
    try:
        # A mentor at another school could otherwise open, autosave into and
        # submit sessions for this pupil just by changing the id in the URL.
        if not may_access_enrolment(conn_chk, request.params["enrolment_id"], user):
            return Response("Not authorised for this area.", status="403 Forbidden")
    finally:
        conn_chk.close()
    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT enrolments.*, pupils.forename, pupils.surname, pupils.id as pupil_id,
            courses.title as course_title, courses.module_number as course_module_number
            FROM enrolments
            JOIN pupils ON pupils.id = enrolments.pupil_id
            JOIN courses ON courses.id = enrolments.course_id
            WHERE enrolments.id=?""",
            (request.params["enrolment_id"],),
        ).fetchone()
        if not enrolment:
            return Response("Enrolment not found", status="404 Not Found")
        next_week_number = enrolment["current_week"] + 1
        # A pilot sees three sessions in the course library, so it should see
        # three here too. Without this a pilot mentor could enrol a pupil and
        # read every session plan by working through the course — the paid
        # content, reached by a different door.
        if next_week_number > weeks_allowed(user):
            return with_flash(f"/mentor/pupils/{enrolment['pupil_id']}",
                              f"Session {next_week_number} is included on a paid plan. "
                              "Your pilot covers the first "
                              f"{weeks_allowed(user)} sessions.", "error")
        all_weeks = conn.execute(
            "SELECT * FROM weeks WHERE course_id=? ORDER BY week_number",
            (enrolment["course_id"],),
        ).fetchall()
        week = next((w for w in all_weeks if w["week_number"] == next_week_number), None)
        completed_records = conn.execute(
            """SELECT session_records.*, weeks.week_number as wn, weeks.title as week_title,
            users.name as recorder_name
            FROM session_records
            JOIN weeks ON weeks.id = session_records.week_id
            JOIN users ON users.id = session_records.recorded_by
            WHERE session_records.enrolment_id=? ORDER BY weeks.week_number""",
            (enrolment["id"],),
        ).fetchall()
        draft = conn.execute(
            "SELECT * FROM session_drafts WHERE enrolment_id=? AND week_number=?",
            (enrolment["id"], next_week_number),
        ).fetchone()
    finally:
        conn.close()
    if week:
        week = dict(week, resources=json.loads(week["resources"] or "[]"))
        # Attach the actual content of this week's resources. Until now the
        # session screen showed only their names, so a mentor had to print the
        # pack to use anything. The pack is still there for what the pupil
        # writes on; this makes the mentor-facing material usable in the room.
        week["resource_items"] = resource_items_for(
            enrolment["course_module_number"], week["resources"])
        attach_figures(week["resource_items"])
        mark_what_needs_printing(week, week["resource_items"])
        # The connection above is already closed by this point, so open one.
        conn2 = db.get_conn()
        try:
            attach_earlier_entries(conn2, enrolment["id"], week["id"],
                                   week["resource_items"])
            # Only where a step actually asks for a recap. On every other page
            # it would be a wall of old answers nobody asked for.
            if _asks_for_a_recap(week, next_week_number, SESSIONS_PER_COURSE):
                week["work_so_far"] = work_so_far(
                    conn2, enrolment["id"], enrolment["course_module_number"],
                    next_week_number)
        finally:
            conn2.close()
        week["resource_steps"] = assign_resources_to_steps(week, week["resource_items"])
        for step, group in week["resource_steps"].items():
            for item in group:
                item["_step"] = step
        week["resource_lines"] = assign_resources_to_lines(week, week["resource_items"])
        merge_teaching_step(week["resource_lines"])
        move_earlier_to_comparison(week)
    prev_record = completed_records[-1] if completed_records else None
    # Last week's sheets were shown in full above this session's first step,
    # which pushed the instructions off the screen and replayed work already
    # done. The summary of what happened is enough; the filled-in sheets live on
    # the pupil's record.
    prev_week_items = []
    # range(1, 6) stopped at session 5, so the staff-only session never appeared
    # on the rail. Labels come from here too, rather than being derived in the
    # template, so a done session reads "S3 done" instead of a bare number.
    progress = [
        {
            "number": n,
            "label": f"S{n}" if n < SESSIONS_PER_COURSE else "Plan",
            "status": ("done" if n < next_week_number
                       else "current" if n == next_week_number else "locked"),
        }
        for n in range(1, SESSIONS_PER_COURSE + 1)
    ]
    upcoming_weeks = [w for w in all_weeks if w["week_number"] > next_week_number]
    # No-store, so the browser's own Back button re-fetches instead of showing a
    # cached copy of a form that has already been submitted. Combined with the
    # for_week check on POST, a stale form can neither be shown nor accepted.
    conn2 = db.get_conn()
    try:
        entries = resource_entries_for(conn2, enrolment["id"], week["id"])
    finally:
        conn2.close()

    response = render("session_form.html", user=user, enrolment=enrolment, week=week,
                  entries=entries,
                  next_week_number=next_week_number, completed_records=completed_records,
                  prev_record=prev_record, prev_week_items=prev_week_items,
                  draft=draft, progress=progress,
                  upcoming_weeks=upcoming_weeks, flash=flash_from_query(request))
    response.headers.append(("Cache-Control", "no-store, must-revalidate"))
    return response

@router.post("/mentor/session/<enrolment_id>/autosave")
def session_autosave(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    gate = require_agreement(user)
    if gate:
        return gate
    conn_chk = db.get_conn()
    try:
        # A mentor at another school could otherwise open, autosave into and
        # submit sessions for this pupil just by changing the id in the URL.
        if not may_access_enrolment(conn_chk, request.params["enrolment_id"], user):
            return Response("Not authorised for this area.", status="403 Forbidden")
    finally:
        conn_chk.close()
    enrolment_id = request.params["enrolment_id"]
    field_name = request.field("field", "")
    value = request.field("value", "")
    allowed = {"checkin_note", "input_note", "activity_note", "reflect_note", "next_session_note"}
    if field_name not in allowed:
        return Response(json.dumps({"ok": False, "error": "bad field"}), status="400 Bad Request", content_type="application/json")
    conn = db.get_conn()
    try:
        enrolment = conn.execute("SELECT current_week FROM enrolments WHERE id=?", (enrolment_id,)).fetchone()
        if not enrolment:
            return Response(json.dumps({"ok": False}), status="404 Not Found", content_type="application/json")
        week_number = enrolment["current_week"] + 1
        existing = conn.execute(
            "SELECT id FROM session_drafts WHERE enrolment_id=? AND week_number=?",
            (enrolment_id, week_number),
        ).fetchone()
        if existing:
            conn.execute(f"UPDATE session_drafts SET {field_name}=?, updated_at=? WHERE id=?",
                         (value, db.now(), existing["id"]))
        else:
            conn.execute(
                f"INSERT INTO session_drafts (enrolment_id, week_number, {field_name}, updated_at) VALUES (?,?,?,?)",
                (enrolment_id, week_number, value, db.now()),
            )
        conn.commit()
    finally:
        conn.close()
    return Response(json.dumps({"ok": True}), content_type="application/json")

@router.post("/mentor/session/<enrolment_id>")
def session_submit(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    gate = require_agreement(user)
    if gate:
        return gate
    conn_chk = db.get_conn()
    try:
        # A mentor at another school could otherwise open, autosave into and
        # submit sessions for this pupil just by changing the id in the URL.
        if not may_access_enrolment(conn_chk, request.params["enrolment_id"], user):
            return Response("Not authorised for this area.", status="403 Forbidden")
    finally:
        conn_chk.close()
    enrolment_id = request.params["enrolment_id"]
    safeguarding_flag = 1 if request.field("safeguarding_flag") == "yes" else 0
    safeguarding_note = request.field("safeguarding_note", "").strip()

    if not safeguarding_note:
        return with_flash(f"/mentor/session/{enrolment_id}",
            "The safeguarding note is mandatory, even to record 'no concerns this session'.", "error")

    checkin_note = request.field("checkin_note", "").strip()
    input_note = request.field("input_note", "").strip()
    activity_note = request.field("activity_note", "").strip()
    reflect_note = request.field("reflect_note", "").strip()
    next_session_note = request.field("next_session_note", "").strip()

    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT enrolments.*, pupils.forename, pupils.surname, courses.title as course_title
            FROM enrolments JOIN pupils ON pupils.id=enrolments.pupil_id
            JOIN courses ON courses.id=enrolments.course_id WHERE enrolments.id=?""",
            (enrolment_id,),
        ).fetchone()
        if enrolment is None:
            return with_flash("/mentor", "That enrolment no longer exists.", "error")
        next_week_number = enrolment["current_week"] + 1
        week = conn.execute("SELECT * FROM weeks WHERE course_id=? AND week_number=?",
                             (enrolment["course_id"], next_week_number)).fetchone()
        submitted_for = request.field("for_week", "").strip()
        if submitted_for.isdigit() and int(submitted_for) != next_week_number:
            return with_flash(
                f"/mentor/pupils/{enrolment['pupil_id']}",
                f"Session {submitted_for} is already recorded. Nothing was saved twice.",
                "error")

        if week is None:
            # Every session is already recorded. Reached by a double submit, a
            # refreshed form, or a second tab, so say so plainly rather than
            # crashing on week["id"].
            return with_flash(f"/mentor/pupils/{enrolment['pupil_id']}",
                              "All five sessions are already recorded for this course.", "ok")

        # On the staff session the boxes aren't notes about a session — they are
        # the sections of the support plan. Labelling them as such means the plan
        # reaches the reports already structured, instead of as one long block
        # the next teacher has to unpick.
        staff_session = bool(week["staff_only"]) if "staff_only" in week.keys() else False

        # Both ratings feed the impact report's change-over-time figure, which is
        # last session minus first. A skipped rating doesn't lower the number, it
        # takes the pupil out of it — so a report to governors quietly rests on
        # whoever remembered. Required on the pupil sessions; the staff write-up
        # has no pupil in the room to rate.
        # A pupil who was in the room and would not take part. Recorded as its
        # own fact rather than left to be read off a low rating: a rating is a
        # judgement on a scale, a refusal is an event, and ending a course early
        # has to rest on a countable pattern of them rather than on the mentor's
        # recollection. Meaningless on the staff write-up, where no pupil is
        # present, so it is forced off there.
        refused = 0 if staff_session else (
            1 if request.field("refused_to_engage") == "yes" else 0)
        refusal_note = request.field("refusal_note", "").strip() if refused else ""
        if refused and not refusal_note:
            return with_flash(
                f"/mentor/session/{enrolment_id}",
                "Say briefly what was offered and how the refusal showed. It is what "
                "a decision to end the course early would rest on.", "error")

        # ENGAGEMENT_LABELS[1] is already "Wouldn't take part", so without this a
        # record could say the pupil refused and led the session themselves. The
        # flag sets the rating, which keeps the written record and the impact
        # figures from contradicting each other.
        engagement = ("1" if refused
                      else (request.field("engagement_rating", "") or "").strip())

        # Session one has nothing to look back on, and a pupil who would not take
        # part has not shown what they remember either way. In both cases the
        # rating is left unset rather than guessed at, and the impact report
        # already skips an enrolment that was not rated twice.
        recall = ("" if (refused or next_week_number <= 1)
                  else (request.field("recall_rating", "") or "").strip())

        if not staff_session:
            needed = []
            if not refused:
                needed.append((engagement, "how well they took part"))
                if next_week_number > 1:
                    needed.append((recall, "what they remembered from last session"))
            missing = [label for value, label in needed
                       if value not in {"1", "2", "3", "4", "5"}]
            if missing:
                return with_flash(
                    f"/mentor/session/{enrolment_id}",
                    "Before saving, rate " + " and ".join(missing) +
                    ". They go into the impact report.", "error")

        if staff_session:
            # Three things a reader wants, in order: why this pupil, what was
            # done, what happens now. The five boxes group into those, so the
            # labels say which part of the answer each one is.
            sections = [
                ("Starting point and reason for referral", checkin_note),
                ("What was worked on", input_note),
                ("What worked", activity_note),
                ("If it happens again", reflect_note),
                ("Summary and next steps", next_session_note),
            ]
        else:
            # One box since Input and Activity became one step. activity_note
            # is still read and still appended when something sends it, so a
            # tab left open on the old form cannot lose what the mentor typed.
            sections = [
                ("Check-in", checkin_note),
                ("Teaching and activity",
                 "\n\n".join(p for p in (input_note, activity_note) if p)),
            ]
        what_happened = "\n\n".join(f"{label}: {text}" for label, text in sections if text)

        cur = conn.execute(
            """INSERT INTO session_records (enrolment_id, week_id, date, recall_rating,
            engagement_rating, safeguarding_flag, safeguarding_note, what_happened,
            reflection_goal, mentor_notes, resources_used, refused_to_engage,
            refusal_note, recorded_by, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (enrolment_id, week["id"], datetime.date.today().isoformat(),
             recall or None, engagement or None,
             safeguarding_flag, safeguarding_note, what_happened,
             reflect_note, next_session_note,
             request.field("resources_used", ""), refused, refusal_note or None,
             user["id"], db.now()),
        )
        record_id = cur.lastrowid

        pupil_name = f"{enrolment['forename']} {enrolment['surname']}"
        mentor_name = user["name"]
        record = conn.execute("SELECT * FROM session_records WHERE id=?", (record_id,)).fetchone()
        resource_work = resource_work_for(conn, enrolment_id, week["id"])
        pdf_path = pdfgen.session_record_pdf(record, enrolment, pupil_name, enrolment["course_title"],
                                              week["title"], mentor_name,
                                              resource_work=resource_work, staff_only=staff_session)
        conn.execute("UPDATE session_records SET pdf_path=? WHERE id=?", (pdf_path, record_id))

        new_current_week = next_week_number
        new_status = "completed" if new_current_week >= SESSIONS_PER_COURSE else "active"
        conn.execute("UPDATE enrolments SET current_week=?, status=? WHERE id=?",
            (new_current_week, new_status, enrolment_id))

        if safeguarding_flag:
            # enrolment is a sqlite3.Row, which has no .get(), and the query
            # selects enrolments.* — establishment_id lives on pupils, so this
            # could never have read from the row. The mentor's own establishment
            # is the right value: they can only record sessions for their school.
            notify_safeguarding(conn, user["establishment_id"],
                                pupil_name, mentor_name,
                                f"session {next_week_number} of {enrolment['course_title']}",
                                safeguarding_note)

        conn.execute("DELETE FROM session_drafts WHERE enrolment_id=? AND week_number=?",
                     (enrolment_id, next_week_number))

        save_resource_entries(conn, enrolment_id, week["id"], request, user["id"])
        message = f"Week {next_week_number} session recorded."
        completed_now = new_status == "completed"
        if completed_now:
            # The certificate is issued by the wrap-up, not by the fifth session:
            # booking the follow-up chat is part of finishing a course, not an
            # optional extra. It takes a moment, so the pupil isn't waiting on
            # anything.
            message = "Course complete."

        conn.commit()
    finally:
        conn.close()

    # Finishing a five-week course with a pupil is worth marking properly. The
    # other four sessions keep the quiet flash message: a celebration every week
    # would be noise by week three.
    if completed_now:
        # Three weeks is the default because it's long enough for a strategy to
        # be tested in real life and short enough that the pupil still connects
        # it to the course.
        suggested = (datetime.date.today() + datetime.timedelta(days=21)).isoformat()
        return render("course_complete.html", user=user,
                      pupil_name=pupil_name, course_title=enrolment["course_title"],
                      enrolment_id=enrolment_id, pupil_id=enrolment["pupil_id"],
                      suggested_review_date=suggested, reflection=None, flash=None)
    return with_flash(f"/mentor/pupils/{enrolment['pupil_id']}", message, "ok")

@router.get("/mentor/schedule/<enrolment_id>")
def schedule_form(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn_chk = db.get_conn()
    try:
        # A mentor at another school could otherwise open, autosave into and
        # submit sessions for this pupil just by changing the id in the URL.
        if not may_access_enrolment(conn_chk, request.params["enrolment_id"], user):
            return Response("Not authorised for this area.", status="403 Forbidden")
    finally:
        conn_chk.close()
    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT enrolments.*, pupils.forename, pupils.surname, courses.title as course_title
               FROM enrolments JOIN pupils ON pupils.id=enrolments.pupil_id
               JOIN courses ON courses.id=enrolments.course_id WHERE enrolments.id=?""",
            (request.params["enrolment_id"],),
        ).fetchone()
        if not enrolment:
            return Response("Enrolment not found", status="404 Not Found")
        rows = conn.execute("SELECT week_number, planned_date FROM session_schedule WHERE enrolment_id=?",
                             (enrolment["id"],)).fetchall()
        planned = {r["week_number"]: r["planned_date"] for r in rows}
        if not planned:
            start = datetime.date.fromisoformat(enrolment["start_date"])
            for i in range(1, 6):
                planned[i] = (start + datetime.timedelta(days=7 * (i - 1))).isoformat()
    finally:
        conn.close()
    return render("schedule_form.html", user=user, enrolment=enrolment, planned=planned,
                  flash=flash_from_query(request))


SESSION_GAP_DAYS = 7
SESSION_GAP_TOLERANCE = 3


def _spacing_warning(conn, enrolment_id, week_number, new_date):
    """A note when a moved session sits oddly against the ones around it.

    Courses are designed to run weekly: close enough together that the pupil
    remembers the last one, far enough apart to try something in between. A
    mentor still knows their own timetable better than Phil does, so this
    warns and never refuses — half terms, absence and exam weeks are all good
    reasons to break the pattern.
    """
    try:
        moved = datetime.date.fromisoformat(new_date)
    except (TypeError, ValueError):
        return None
    rows = conn.execute(
        """SELECT week_number, planned_date FROM session_schedule
           WHERE enrolment_id=? AND planned_date IS NOT NULL AND week_number != ?""",
        (enrolment_id, week_number)).fetchall()
    before = [r for r in rows if r["week_number"] < week_number]
    after = [r for r in rows if r["week_number"] > week_number]
    notes = []
    if before:
        prev = max(before, key=lambda r: r["week_number"])
        gap = (moved - datetime.date.fromisoformat(prev["planned_date"])).days
        if gap < 0:
            notes.append("it now falls before session %d" % prev["week_number"])
        elif abs(gap - SESSION_GAP_DAYS) > SESSION_GAP_TOLERANCE:
            notes.append("%d days after session %d" % (gap, prev["week_number"]))
    if after:
        nxt = min(after, key=lambda r: r["week_number"])
        gap = (datetime.date.fromisoformat(nxt["planned_date"]) - moved).days
        if gap < 0:
            notes.append("it now falls after session %d" % nxt["week_number"])
        elif abs(gap - SESSION_GAP_DAYS) > SESSION_GAP_TOLERANCE:
            notes.append("%d days before session %d" % (gap, nxt["week_number"]))
    if not notes:
        return None
    return ("Saved, but check the spacing: " + ", and ".join(notes) +
            ". Courses are designed to run about a week apart.")


@router.post("/mentor/schedule/<enrolment_id>/week/<week_number>")
def reschedule_one_session(request):
    """Moves a single planned session, from wherever it is listed.

    The existing form on the pupil's record rewrites all five dates at once,
    which is right when planning a course and wrong when a mentor just needs to
    push Thursday to Friday.
    """
    user, err = require(request, roles=["mentor", "admin", "phil_staff"])
    if err:
        return err
    enrolment_id = request.params["enrolment_id"]
    conn = db.get_conn()
    try:
        if not may_access_enrolment(conn, enrolment_id, user):
            return Response("Not authorised for this area.", status="403 Forbidden")
        try:
            week = int(request.params["week_number"])
        except (TypeError, ValueError):
            return with_flash("/mentor/schedule", "That session number is not valid.", "error")
        new_date = (request.field("planned_date", "") or "").strip()
        back = request.field("back", "/mentor/schedule")
        if not new_date:
            conn.execute("DELETE FROM session_schedule WHERE enrolment_id=? AND week_number=?",
                         (enrolment_id, week))
            conn.commit()
            return with_flash(back, "Date cleared.", "ok")
        try:
            datetime.date.fromisoformat(new_date)
        except ValueError:
            return with_flash(back, "That date isn't valid.", "error")
        warning = _spacing_warning(conn, enrolment_id, week, new_date)
        # session_schedule has no unique constraint on (enrolment_id, week_number),
        # so ON CONFLICT would never fire and every save would add a duplicate
        # row. Delete then insert does what upsert cannot here.
        conn.execute("DELETE FROM session_schedule WHERE enrolment_id=? AND week_number=?",
                     (enrolment_id, week))
        conn.execute(
            "INSERT INTO session_schedule (enrolment_id, week_number, planned_date) VALUES (?,?,?)",
            (enrolment_id, week, new_date))
        db.log_action(conn, user["id"], "session_rescheduled", "enrolment", enrolment_id,
                      detail="session %d to %s" % (week, new_date))
        conn.commit()
    finally:
        conn.close()
    if warning:
        return with_flash(back, warning, "error")
    return with_flash(back, "Date saved.", "ok")


@router.post("/mentor/schedule/<enrolment_id>")
def schedule_submit(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn_chk = db.get_conn()
    try:
        # A mentor at another school could otherwise open, autosave into and
        # submit sessions for this pupil just by changing the id in the URL.
        if not may_access_enrolment(conn_chk, request.params["enrolment_id"], user):
            return Response("Not authorised for this area.", status="403 Forbidden")
    finally:
        conn_chk.close()
    enrolment_id = request.params["enrolment_id"]
    conn = db.get_conn()
    try:
        enrolment = conn.execute("SELECT pupil_id FROM enrolments WHERE id=?", (enrolment_id,)).fetchone()
        conn.execute("DELETE FROM session_schedule WHERE enrolment_id=?", (enrolment_id,))
        for i in range(1, 6):
            date_val = request.field(f"week{i}_date", "").strip()
            if date_val:
                conn.execute(
                    "INSERT INTO session_schedule (enrolment_id, week_number, planned_date) VALUES (?,?,?)",
                    (enrolment_id, i, date_val),
                )
        conn.commit()
    finally:
        conn.close()
    return with_flash(f"/mentor/pupils/{enrolment['pupil_id']}", "Planned dates saved.", "ok")


# The completion reflection is gone. Session 6's course summary and next steps
# asks the same questions of the same person at the same moment, so the two
# forms collected the same answer twice or left one of them blank. The
# completion_reflections table is left in place: what mentors wrote before the
# change is still there, it is simply no longer written to or displayed.


@router.get("/admin")
def admin_home(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        establishment = conn.execute("SELECT * FROM establishments WHERE id=?", (user["establishment_id"],)).fetchone()
        sub = conn.execute("SELECT * FROM subscriptions WHERE establishment_id=? ORDER BY id DESC LIMIT 1",
                            (user["establishment_id"],)).fetchone()
        mentors = conn.execute(
            "SELECT * FROM users WHERE establishment_id=? AND role IN ('admin','mentor') AND status='active' ORDER BY role, name",
            (user["establishment_id"],),
        ).fetchall()
        # Whether each has two-factor set up, so the staff list can show who is
        # still to do it and offer the reset for anyone who has lost their phone.
        authlib.init_twofa_tables(conn)
        with_twofa = {r["user_id"] for r in conn.execute(
            "SELECT user_id FROM user_twofa WHERE confirmed_at IS NOT NULL").fetchall()}
        mentors = [dict(m, twofa=m["id"] in with_twofa) for m in mentors]
        pupils = conn.execute(
            "SELECT * FROM pupils WHERE establishment_id=? AND status='active' ORDER BY surname",
            (user["establishment_id"],),
        ).fetchall()
        used = seats_used(conn, user["establishment_id"])

        if sub and sub["plan_type"] == "pilot" and sub["pilot_ends_at"]:
            days_left = (datetime.date.fromisoformat(sub["pilot_ends_at"][:10]) - datetime.date.today()).days
            if days_left <= 5:
                existing_note = conn.execute(
                    "SELECT id FROM notifications WHERE type='pilot_ending' AND establishment_id=? AND status='unread'",
                    (user["establishment_id"],),
                ).fetchone()
                if not existing_note:
                    conn.execute(
                        """INSERT INTO notifications (type, recipient, establishment_id, payload, status, sent_at)
                           VALUES (?,?,?,?,?,?)""",
                        ("pilot_ending", "admin", user["establishment_id"],
                         f"Your free pilot ends in {max(days_left, 0)} day(s). Convert to a paid plan any time, nothing recorded is lost.",
                         "unread", db.now()),
                    )
                    conn.commit()

        admin_notes = conn.execute(
            "SELECT * FROM notifications WHERE recipient='admin' AND establishment_id=? AND status='unread' ORDER BY sent_at DESC",
            (user["establishment_id"],),
        ).fetchall()

        sessions = conn.execute(
            """SELECT session_records.*, pupils.forename, pupils.surname, courses.title as course_title,
                      weeks.week_number, users.name as mentor_name
               FROM session_records
               JOIN enrolments ON enrolments.id = session_records.enrolment_id
               JOIN pupils ON pupils.id = enrolments.pupil_id
               JOIN courses ON courses.id = enrolments.course_id
               JOIN weeks ON weeks.id = session_records.week_id
               JOIN users ON users.id = session_records.recorded_by
               WHERE pupils.establishment_id=?
               ORDER BY session_records.created_at DESC LIMIT 20""",
            (user["establishment_id"],),
        ).fetchall()
    finally:
        conn.close()
    return render("admin_home.html", user=user, establishment=establishment, sub=sub, mentors=mentors,
                  pupils=pupils, used=used, limit=seat_limit(sub) if sub else 0, sessions=sessions,
                  admin_notes=admin_notes,
                  stripe_configured=billing.is_configured(), flash=flash_from_query(request))


@router.get("/admin/mentors")
def admin_mentors_redirect(request):
    """There is no separate mentors page — the staff list lives on the admin
    home. Templates link here anyway ("Back to mentors"), and a link that 404s
    is worse than one that lands somewhere sensible."""
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    return redirect("/staff" if user["role"] == "phil_staff" else "/admin")


@router.get("/admin/mentors/new")
def new_mentor_form(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    return render("mentor_new.html", user=user, flash=flash_from_query(request))


def looks_like_email(value):
    """Enough of a check to stop an account nobody can sign in to.

    Deliberately loose — real addresses are stranger than most patterns allow —
    but it does require an @ with something either side and a dot in the domain."""
    value = (value or "").strip()
    if value.count("@") != 1:
        return False
    local, _, domain = value.partition("@")
    return bool(local) and "." in domain and not domain.startswith(".") \
        and not domain.endswith(".") and " " not in value


@router.get("/admin/mentors/<mentor_id>/reset-two-factor")
def admin_reset_twofa_form(request):
    """The confirmation screen for turning off a colleague's two-factor.

    A GET page rather than a button in a table row, because the password field
    belongs somewhere the consequences can be spelled out next to it."""
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    back = request.field("return_to", "").strip()
    if not back.startswith("/") or back.startswith("//"):
        back = "/admin/mentors"
    conn = db.get_conn()
    try:
        if user["role"] == "phil_staff":
            target = conn.execute(
                "SELECT * FROM users WHERE id=? AND role IN ('admin','mentor')",
                (request.params["mentor_id"],)).fetchone()
        else:
            target = conn.execute(
                """SELECT * FROM users WHERE id=? AND establishment_id=?
                   AND role IN ('admin','mentor')""",
                (request.params["mentor_id"], user["establishment_id"])).fetchone()
        if not target:
            return with_flash(back, "That member of staff isn't at your school.", "error")
        has_twofa = authlib.twofa_enabled(conn, target["id"])
        codes_left = authlib.unused_recovery_code_count(conn, target["id"])
    finally:
        conn.close()
    return render("twofa_reset_confirm.html", user=user, target=target,
                  has_twofa=has_twofa, codes_left=codes_left, return_to=back,
                  flash=flash_from_query(request))


@router.post("/admin/mentors/<mentor_id>/reset-two-factor")
def admin_reset_twofa(request):
    """Turns off a colleague's two-factor when they have lost the phone and the
    recovery codes.

    An admin can do this, because the alternative is every lost phone in every
    school becoming a support ticket to one person. The cost is that an admin
    could use it to take over a colleague's account, so it is not quiet: the
    person is emailed, every other session of theirs is ended, and it is written
    to the audit log with who did it.
    """
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    # Back to wherever this was started from: an admin's own staff list, or the
    # Phil staff page for that school. Checked rather than trusted — a redirect
    # target read straight from a form field is a way to bounce someone onto
    # another host.
    back = request.field("return_to", "").strip()
    if not back.startswith("/") or back.startswith("//"):
        back = "/admin/mentors"
    conn = db.get_conn()
    try:
        # The actor's own password, because this is the one action that turns off
        # somebody else's second factor. An unattended laptop in a staff room is
        # the realistic way it gets misused, and a password is the thing an
        # unattended session does not carry.
        if not authlib.authenticate(conn, user["email"], request.field("password", "")):
            return with_flash(back, "That password wasn't right, so nothing was changed.",
                              "error")
        if user["role"] == "phil_staff":
            # A school's only admin has nobody above them locally, so somebody
            # has to be able to let them back in.
            target = conn.execute(
                "SELECT * FROM users WHERE id = ? AND role IN ('admin','mentor')",
                (request.params["mentor_id"],)).fetchone()
        else:
            target = conn.execute(
                """SELECT * FROM users WHERE id = ? AND establishment_id = ?
                   AND role IN ('admin','mentor')""",
                (request.params["mentor_id"], user["establishment_id"]),
            ).fetchone()
        if not target:
            return with_flash(back, "That member of staff isn't at your school.", "error")
        if not authlib.twofa_enabled(conn, target["id"]):
            return with_flash(back,
                              f"{target['name']} doesn't have two-factor on.", "error")
        authlib.disable_twofa(conn, target["id"])
        authlib.destroy_other_sessions(conn, target["id"])
        db.log_action(conn, user["id"], "twofa_reset_by_admin", "user", target["id"],
                      detail=f"reset by {user['name']}")
        conn.commit()
    finally:
        conn.close()
    _send_twofa_reset_email(target["email"], target["name"], user["name"])
    return with_flash(back,
                      f"Two-factor is off for {target['name']}, and they have been emailed. "
                      "They will be asked to set it up again next time they sign in.", "ok")


@router.post("/admin/mentors/new")
def new_mentor_submit(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    # Collected as two fields, to match how pupils are added — a single "Name"
    # box invites someone to put a surname in the next field along. Stored joined,
    # because user.name is the display name in 79 places and splitting the column
    # would be a migration for no gain.
    forename = request.field("forename", "").strip()
    surname = request.field("surname", "").strip()
    name = " ".join(part for part in (forename, surname) if part) or request.field("name", "").strip()
    email = request.field("email", "").strip().lower()
    # No typed password: the mentor sets their own from the invitation.
    password = unknowable_password()

    if not name or not email:
        return with_flash("/admin/mentors/new",
                          "A name and an email address are both needed.", "error")

    if not looks_like_email(email):
        return with_flash("/admin/mentors/new",
                          f"\u201c{email}\u201d isn't an email address. The mentor signs in with their "
                          "email, so it has to be one they can receive at.", "error")

    conn = db.get_conn()
    try:
        existing = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
        if existing:
            return with_flash("/admin/mentors/new", "That email is already registered.", "error")

        sub = conn.execute("SELECT * FROM subscriptions WHERE establishment_id=? ORDER BY id DESC LIMIT 1",
                            (user["establishment_id"],)).fetchone()
        used = seats_used(conn, user["establishment_id"])
        if sub and used >= seat_limit(sub):
            estab = conn.execute("SELECT name FROM establishments WHERE id=?", (user["establishment_id"],)).fetchone()
            conn.execute(
                """INSERT INTO seat_alerts (establishment_id, requested_by, requested_extra_seats,
                   status, created_at) VALUES (?,?,?,?,?)""",
                (user["establishment_id"], user["id"], 1, "pending", db.now()),
            )
            conn.execute(
                """INSERT INTO notifications (type, recipient, establishment_id, payload, status, sent_at)
                   VALUES (?,?,?,?,?,?)""",
                ("seat_alert", "phil_staff", user["establishment_id"],
                 f"{estab['name']} has reached its seat limit and requested an extra seat.", "unread", db.now()),
            )
            conn.commit()
            return with_flash("/admin", "Seat limit reached. We've logged a request for an extra seat, "
                                          "someone from Phil will be in touch.", "error")

        mentor_id = authlib.create_user(conn, user["establishment_id"], "mentor",
                                        name, email, password)
        # Same reasoning as an admin invitation: the person who typed this
        # password should not be one of two people who know it.
        estab = conn.execute("SELECT name FROM establishments WHERE id=?",
                             (user["establishment_id"],)).fetchone()
        invite_sent = invite_new_user(conn, mentor_id, name, email,
                                      estab["name"] if estab else None, role="mentor")
        conn.commit()
    finally:
        conn.close()
    detail = (f"{name} has been sent a link to set their own password and can sign in "
              "once they have." if invite_sent else
              f"{name} was added, but the invitation email could not be sent to {email}. "
              "Ask them to use 'Forgotten your password' on the sign-in page.")
    return render_done(user, "Mentor added", detail, "/admin", back_label="Continue")


@router.get("/admin/session/<record_id>")
def admin_view_session(request):
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        record = conn.execute(
            """SELECT session_records.*, pupils.forename, pupils.surname, courses.id as course_id, courses.title as course_title,
                      weeks.title as week_title, weeks.week_number, users.name as mentor_name,
                      pupils.establishment_id as pupil_establishment_id
               FROM session_records
               JOIN enrolments ON enrolments.id = session_records.enrolment_id
               JOIN pupils ON pupils.id = enrolments.pupil_id
               JOIN courses ON courses.id = enrolments.course_id
               JOIN weeks ON weeks.id = session_records.week_id
               JOIN users ON users.id = session_records.recorded_by
               WHERE session_records.id=?""",
            (request.params["record_id"],),
        ).fetchone()
    finally:
        conn.close()
    if not record or record["pupil_establishment_id"] != user["establishment_id"]:
        return Response("Not found", status="404 Not Found")
    return render("session_view.html", user=user, record=record, flash=flash_from_query(request))


@router.get("/admin/courses")
def admin_courses(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        courses = conn.execute("SELECT * FROM courses ORDER BY module_number").fetchall()
    finally:
        conn.close()
    return render("admin_courses.html", user=user, courses=courses, flash=flash_from_query(request))


def _week_field(request, i, name):
    return request.field(f"week{i}_{name}", "")


def _save_weeks(conn, course_id, request):
    """Saves the five pupil sessions the builder edits.

    Only those five are deleted and rewritten. The staff-only session 6 is not
    on this form, and a blanket DELETE would have wiped it every time a course
    was saved — silently, since nothing on the page mentions it."""
    conn.execute("DELETE FROM weeks WHERE course_id=? AND week_number <= ?",
                 (course_id, PUPIL_SESSIONS))
    for i in range(1, PUPIL_SESSIONS + 1):
        resources_raw = _week_field(request, i, "resources")
        resources = [r.strip() for r in resources_raw.split(",") if r.strip()]
        conn.execute(
            """INSERT INTO weeks (course_id, week_number, title, objective, checkin,
               input_content, activity, reflect, lookfor, resources, home_activity)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (course_id, i, _week_field(request, i, "title") or f"Week {i}",
             _week_field(request, i, "objective"), _week_field(request, i, "checkin"),
             _week_field(request, i, "input"), _week_field(request, i, "activity"),
             _week_field(request, i, "reflect"), _week_field(request, i, "lookfor"),
             json.dumps(resources), _week_field(request, i, "home")),
        )


@router.get("/admin/courses/new")
def new_course_form(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    return render("course_builder.html", user=user, course=None, weeks=None, flash=flash_from_query(request))


@router.post("/admin/courses/new")
def new_course_submit(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    title = request.field("title", "").strip()
    if not title:
        return with_flash("/admin/courses/new", "Title is required.", "error")

    conn = db.get_conn()
    try:
        next_module = (conn.execute("SELECT max(module_number) FROM courses").fetchone()[0] or 0) + 1
        cur = conn.execute(
            """INSERT INTO courses (module_number, title, focus_area, description, status, created_by)
               VALUES (?,?,?,?,?,?)""",
            (next_module, title, request.field("focus_area", ""), request.field("description", ""),
             "draft", user["id"]),
        )
        course_id = cur.lastrowid
        _save_weeks(conn, course_id, request)
        conn.commit()
    finally:
        conn.close()
    return with_flash("/admin/courses", f"{title} created as a draft. Publish it when it's ready.", "ok")


@router.get("/admin/courses/<course_id>/edit")
def edit_course_form(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        course = conn.execute("SELECT * FROM courses WHERE id=?", (request.params["course_id"],)).fetchone()
        # Only the pupil sessions are editable here; session 6 is fixed content.
        weeks = conn.execute(
            "SELECT * FROM weeks WHERE course_id=? AND week_number <= ? ORDER BY week_number",
            (request.params["course_id"], PUPIL_SESSIONS)).fetchall()
    finally:
        conn.close()
    if not course:
        return Response("Course not found", status="404 Not Found")
    weeks = [dict(w, resources=json.loads(w["resources"] or "[]")) for w in weeks]
    return render("course_builder.html", user=user, course=course, weeks=weeks, flash=flash_from_query(request))


@router.post("/admin/courses/<course_id>/edit")
def edit_course_submit(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    course_id = request.params["course_id"]
    title = request.field("title", "").strip()
    if not title:
        return with_flash(f"/admin/courses/{course_id}/edit", "Title is required.", "error")

    conn = db.get_conn()
    try:
        conn.execute("UPDATE courses SET title=?, focus_area=?, description=? WHERE id=?",
                      (title, request.field("focus_area", ""), request.field("description", ""), course_id))
        _save_weeks(conn, course_id, request)
        conn.commit()
    finally:
        conn.close()
    return with_flash("/admin/courses", f"{title} updated.", "ok")


@router.post("/admin/courses/<course_id>/publish")
def publish_course(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        conn.execute("UPDATE courses SET status='published', published_at=? WHERE id=?",
                      (db.now(), request.params["course_id"]))
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Course published", "It's now visible to every mentor.", "/admin/courses", back_label="Back to courses")


@router.post("/admin/courses/<course_id>/unpublish")
def unpublish_course(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        conn.execute("UPDATE courses SET status='draft' WHERE id=?", (request.params["course_id"],))
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Course unpublished", "Existing enrolments are unaffected.", "/admin/courses", back_label="Back to courses")


# ------------------------------------------------------------------- parent --

# ------------------------------------------------------- home activity link --
# A family only ever needs one thing from Phil: the activity to do at home this
# week. That was a login, a password, a reset flow and a parent account holding
# a child's record — a lot of machinery, and a lot of personal data, for one
# paragraph a week.
#
# Instead: one unguessable link per course, which the mentor sends however they
# already talk to that family. No account, no password to forget, nothing for a
# parent to be locked out of, and no parent personal data in Phil at all. It is
# revoked by regenerating it.
#
# The trade is that anyone holding the link can open it. That is acceptable for
# a home activity and would not be for anything else, so the page shows the
# child's first name, the course, and the activity. Nothing more is fetched, so
# nothing more can leak.


def _latest_home_week(conn, course_id, current_week):
    """The most recent session that has a home activity.

    Not the current week exactly: a week with none set would otherwise throw
    away an activity the family may not have finished.
    """
    return conn.execute(
        """SELECT week_number, title, home_activity FROM weeks
           WHERE course_id=? AND staff_only=0 AND week_number <= ?
             AND home_activity IS NOT NULL AND trim(home_activity) != ''
           ORDER BY week_number DESC LIMIT 1""",
        (course_id, min(current_week, PUPIL_SESSIONS))).fetchone()


def init_share_links(conn):
    """Created on demand, as the reset and two-factor tables are."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS enrolment_share_links (
               enrolment_id INTEGER PRIMARY KEY,
               token TEXT NOT NULL UNIQUE,
               created_by INTEGER,
               created_at TEXT NOT NULL
           )"""
    )


def share_token_for(conn, enrolment_id, user_id, regenerate=False):
    """The link for this course, making one if there isn't one.

    Regenerating replaces the token, which is how access is withdrawn: the old
    link stops resolving the moment the new one is made.
    """
    init_share_links(conn)
    if not regenerate:
        row = conn.execute("SELECT token FROM enrolment_share_links WHERE enrolment_id=?",
                            (enrolment_id,)).fetchone()
        if row:
            return row["token"]
    token = secrets.token_urlsafe(24)
    conn.execute(
        """INSERT INTO enrolment_share_links (enrolment_id, token, created_by, created_at)
           VALUES (?,?,?,?)
           ON CONFLICT(enrolment_id) DO UPDATE SET token=excluded.token,
               created_by=excluded.created_by, created_at=excluded.created_at""",
        (enrolment_id, token, user_id, db.now()))
    return token


@router.get("/robots.txt")
def robots(request):
    """Let the public pages be found; keep everything else out.

    This used to disallow the whole site, which also blocked the marketing
    pages — the only ones anyone is meant to find. The pages worth indexing are
    the homepage, the course library and the legal documents. Everything behind
    a sign-in is disallowed, and so is /home-activity/, because a family's link
    is reachable without one and a link forwarded into a public group should
    not become searchable.

    It is not a security control. Scanners request /.env and /backup.zip and
    get a 404 because no such route exists and the static handler serves only
    what is inside its own directory — that is what protects them, not this
    file. A crawler that ignores robots.txt is unaffected either way, which is
    why the home activity page sends a noindex header as well.
    """
    lines = [
        "User-agent: *",
        "Disallow: /home-activity/",
        "Disallow: /mentor/",
        "Disallow: /admin/",
        "Disallow: /staff/",
        "Disallow: /parent/",
        "Disallow: /account/",
        "Disallow: /login",
        "Disallow: /signup",
        "Disallow: /report/",
        "Disallow: /session/",
        "Disallow: /certificate/",
        "Allow: /",
        "",
        "Sitemap: %s/sitemap.xml" % os.environ.get("APP_BASE_URL", "").rstrip("/"),
        "",
    ]
    return Response("\n".join(lines), content_type="text/plain; charset=utf-8")


@router.get("/sitemap.xml")
def sitemap(request):
    """The handful of pages worth indexing, named explicitly.

    Small enough to list by hand, and a hand-written list can't accidentally
    expose a route that shouldn't be public — which a crawler of the routing
    table could.
    """
    base = os.environ.get("APP_BASE_URL", "").rstrip("/")
    # "/" rather than "/home": both serve the homepage to a signed-out visitor,
    # and Google had already chosen "/" as the canonical, ignoring the page's
    # own tag for /home. Listing and declaring the address Google prefers ends
    # the disagreement instead of leaving the homepage marked as a duplicate.
    paths = ["/", "/courses", "/legal/white-paper", "/legal/privacy-policy",
             "/legal/terms-of-service", "/legal/safeguarding-policy"]
    # Generated from the same slug function the routes use, so a renamed course
    # cannot leave a dead URL in the sitemap.
    conn = db.get_conn()
    try:
        for row in conn.execute(
                "SELECT title FROM courses WHERE status='published' ORDER BY module_number"):
            paths.append("/mentoring/%s" % course_slug(row["title"]))
    finally:
        conn.close()
    urls = "".join("<url><loc>%s%s</loc></url>" % (base, p) for p in paths)
    body = ('<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">%s</urlset>' % urls)
    return Response(body, content_type="application/xml; charset=utf-8")


@router.get("/home-activity/<token>")
def home_activity_page(request):
    """What a family sees. No sign-in: the link is the credential."""
    conn = db.get_conn()
    try:
        init_share_links(conn)
        row = conn.execute(
            """SELECT enrolments.id, enrolments.current_week, enrolments.status,
                      pupils.forename, courses.id AS course_id, courses.module_number,
                      courses.title AS course_title
               FROM enrolment_share_links
               JOIN enrolments ON enrolments.id = enrolment_share_links.enrolment_id
               JOIN pupils ON pupils.id = enrolments.pupil_id
               JOIN courses ON courses.id = enrolments.course_id
               WHERE enrolment_share_links.token = ?""",
            (request.params["token"],)).fetchone()
        if not row:
            # The same answer whether the link never existed or was regenerated,
            # so a wrong link tells you nothing either way.
            return Response("This link isn't active.", status="404 Not Found")
        # The latest activity there is, not the current week's exactly. Asking
        # for one specific week meant the page said "nothing yet" whenever that
        # week happened to have no home activity, or once the course reached the
        # staff write-up — throwing away an activity the family had not finished
        # with. It now holds the last one set until a newer one exists.
        #
        # Only the fields a family needs are selected: the week row also carries
        # mentor guidance and the session plan, and a template cannot leak what
        # was never fetched.
        week = _latest_home_week(conn, row["course_id"], row["current_week"])
        sheets = _shareable_for_week(conn, row["course_id"], "%02d" % row["module_number"],
                                     week["week_number"],
                                     activity=week["home_activity"]) if week else []
    finally:
        conn.close()
    # No sign-in links, no course library: this page is opened by a family, and
    # the only thing on it should be the activity. Same switch the sign-in and
    # sign-up pages already use.
    response = render("home_activity.html", user=None, hide_nav_links=True,
                      pupil_forename=row["forename"],
                      course_title=row["course_title"], week=week, sheets=sheets,
                      token=request.params["token"],
                      finished=row["status"] == "completed",
                      total=PUPIL_SESSIONS, flash=None)
    # Not indexed, and not passed on in a referrer if the family follows a link
    # away from the page.
    response.headers.append(("X-Robots-Tag", "noindex, nofollow"))
    response.headers.append(("Referrer-Policy", "no-referrer"))
    return response


_RESOURCE_GENERIC = {"card", "cards", "sheet", "template", "list", "plan", "set", "note",
                     "notes", "options", "ideas", "my", "the", "and", "for", "how", "it",
                     "in", "of", "a", "one", "page", "at", "school", "me", "week", "own",
                     "your", "their", "information", "info", "now", "am", "i"}
# The everyday word a family uses for a thing: "read through the plan", "the chart".
_RESOURCE_HEADS = ("plan", "chart", "card", "cards", "toolkit", "scale", "timeline",
                   "ladder", "thermometer", "script", "map", "worksheet", "handout",
                   "tally", "profile", "agreement", "ideas")


def _distinctive_words(name):
    """The words that identify a resource, minus the ones every resource has."""
    return {w for w in re.findall(r"[a-z]+", (name or "").lower())
            if w not in _RESOURCE_GENERIC and len(w) > 3}


def _resources_the_activity_needs(activity, shareable):
    """Only the sheets this week's home activity actually refers to.

    A week can carry four or five shareable resources, and by week five the
    list has accumulated everything from the weeks before it. Sending all of
    them buries the one the family was asked to use, so the activity text
    decides.

    Three ways of referring to something, in order of confidence:

      1. By name        "look at the avoidance ladder"
      2. By its kind    "read through the plan", where only one is a plan
      3. By one word    "read the agreement", where only one matches

    Nothing matched means nothing is sent. Most activities are things to do
    rather than sheets to use, and offering a printout for "notice one moment
    this week" is noise.
    """
    words = set(re.findall(r"[a-z]+", (activity or "").lower()))
    exact = [i for i in shareable
             if _distinctive_words(i["name"]) and _distinctive_words(i["name"]) <= words]
    if exact:
        return exact
    for head in _RESOURCE_HEADS:
        if head in words:
            same_kind = [i for i in shareable
                         if head in re.findall(r"[a-z]+", i["name"].lower())]
            # Only when there is no ambiguity: "the card" must not guess
            # between three different cards.
            if len(same_kind) == 1:
                return same_kind
    # 3. Scored: the item sharing the most words with the activity, when one is
    #    clearly ahead. "the support services information" shares two words
    #    with the services card and one with the support plan, so it is not
    #    ambiguous even though both match something.
    scored = sorted(((len(_distinctive_words(i["name"]) & words), i) for i in shareable),
                    key=lambda pair: -pair[0])
    if scored and scored[0][0] > 0:
        if len(scored) == 1 or scored[0][0] > scored[1][0]:
            return [scored[0][1]]
    return []


def unknowable_password():
    """A password for an account somebody else will claim by email.

    Not shown, not stored anywhere readable, and never sent. The user sets
    their own through the invitation link; until they do, the account cannot be
    signed into by anyone, including whoever created it.
    """
    return secrets.token_urlsafe(32)


def xlsx_response(path, filename):
    """Serves a spreadsheet as a download.

    Always an attachment: a browser cannot display an xlsx, so inline would
    simply produce a file with an unhelpful name.
    """
    with open(path, "rb") as fh:
        data = fh.read()
    return Response(
        data,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=[("Content-Disposition", 'attachment; filename="%s"' % filename)],
    )


def _download_name(*parts):
    """A filename a school can tell apart in a Downloads folder.

    Every pupil report was called pupil-report.pdf, so downloading three left
    someone with pupil-report(1) and pupil-report(2) and no way to know which
    child was which without opening them.
    """
    slug = "-".join(re.sub(r"[^A-Za-z0-9]+", "-", str(p)).strip("-").lower()
                    for p in parts if p)
    return re.sub(r"-{2,}", "-", slug)[:80] + ".pdf"


def _shareable_for_week(conn, course_id, course_num, week_number, activity=None):
    """The sheets a family may print for one session.

    Opt-in, by a share flag on the pack item, so nothing reaches a family by
    accident. Anything written for staff — a briefing note, a copy for the
    pastoral file — has no flag and cannot appear here however the week is set
    up.

    Narrowed further by what the activity refers to: the flag says a resource
    may be shared, the activity says whether this week needs it.
    """
    row = conn.execute(
        "SELECT resources FROM weeks WHERE course_id=? AND week_number=? AND staff_only=0",
        (course_id, week_number)).fetchone()
    if not row:
        return []
    wanted = {_norm_resource(n) for n in json.loads(row["resources"] or "[]")}
    items = []
    for it in (_load_resource_packs().get(course_num, {}) or {}).get("items", []):
        if not it.get("share"):
            continue
        names = {_norm_resource(it.get("name"))}
        names |= {_norm_resource(a) for a in it.get("aliases", [])}
        if names & wanted:
            items.append(it)
    if activity is None:
        return items
    return _resources_the_activity_needs(activity, items)


@router.get("/home-activity/<token>/sheet.pdf")
def home_activity_sheet(request):
    """The blank sheets for this week's activity, printable at home.

    Some activities cannot be done without one — a script to use, a scale to
    point at — and a family has no other way to reach them. Reuses the same
    pack renderer the school prints from, so the sheet at home matches the
    sheet in the session.
    """
    conn = db.get_conn()
    try:
        init_share_links(conn)
        row = conn.execute(
            """SELECT enrolments.current_week,
                      courses.id AS course_id, courses.module_number, courses.title
               FROM enrolment_share_links
               JOIN enrolments ON enrolments.id = enrolment_share_links.enrolment_id
               JOIN courses ON courses.id = enrolments.course_id
               WHERE enrolment_share_links.token = ?""",
            (request.params["token"],)).fetchone()
        if not row:
            return Response("This link isn't active.", status="404 Not Found")
        week = _latest_home_week(conn, row["course_id"], row["current_week"])
        items = _shareable_for_week(conn, row["course_id"], "%02d" % row["module_number"],
                                    week["week_number"],
                                    activity=week["home_activity"]) if week else []
    finally:
        conn.close()
    if not items:
        return Response("There's no sheet for this week.", status="404 Not Found")
    path = pdfgen.resource_pack_pdf("%02d" % row["module_number"], row["title"], items)
    return pdf_response(path, "activity-sheet.pdf")


@router.post("/mentor/enrolment/<enrolment_id>/share-link")
def make_share_link(request):
    """Creates or regenerates the family link for one course."""
    user, err = require(request, roles=["mentor", "admin", "phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT enrolments.id FROM enrolments
               JOIN pupils ON pupils.id = enrolments.pupil_id
               WHERE enrolments.id=? AND pupils.establishment_id=?""",
            (request.params["enrolment_id"], user["establishment_id"])).fetchone()
        if not enrolment:
            return with_flash("/mentor", "That course isn't at your school.", "error")
        regenerate = request.field("regenerate", "") == "1"
        token = share_token_for(conn, enrolment["id"], user["id"], regenerate)
        db.log_action(conn, user["id"],
                      "share_link_regenerated" if regenerate else "share_link_created",
                      "enrolment", enrolment["id"])
        conn.commit()
    finally:
        conn.close()
    message = ("New link made. The old one has stopped working."
               if regenerate else "Link ready to send.")
    # Back where the button was pressed, with the link, rather than to a second
    # page carrying a second button. The mentor home is the common case.
    if request.field("back", "") == "pupil":
        dest = "/mentor/pupils/%s?share=%s" % (request.field("pupil_id", ""), token)
    else:
        dest = "/mentor?share=%s" % token
    return with_flash(dest, message, "ok")


@router.get("/parent")
def parent_home(request):
    user, err = require(request, roles=["parent_carer"])
    if err:
        return err
    conn = db.get_conn()
    try:
        links = conn.execute(
            "SELECT * FROM pupil_parent_links WHERE parent_user_id=?", (user["id"],)
        ).fetchall()
        pupil_ids = [l["pupil_id"] for l in links]
        enrolments = []
        for pid in pupil_ids:
            rows = conn.execute(
                """SELECT enrolments.*, pupils.forename, pupils.surname, courses.title as course_title,
                          courses.id as course_id
                   FROM enrolments JOIN pupils ON pupils.id=enrolments.pupil_id
                   JOIN courses ON courses.id=enrolments.course_id
                   WHERE pupil_id=? AND parent_access_enabled=1""",
                (pid,),
            ).fetchall()
            for e in rows:
                # A parent sees their child, the course, and what to do at home.
                # Nothing else. The week row carries mentor-facing guidance
                # ("Watch for") and the full session plan, so only the two
                # fields a family needs are selected — a template can't leak
                # what was never fetched. staff_only is excluded explicitly
                # rather than relying on a week-number cut-off.
                week = None
                next_number = e["current_week"] + 1
                if 1 <= next_number <= PUPIL_SESSIONS:
                    week = conn.execute(
                        """SELECT week_number, title, home_activity
                           FROM weeks
                           WHERE course_id=? AND week_number=? AND staff_only=0""",
                        (e["course_id"], next_number)).fetchone()
                cert = conn.execute("SELECT * FROM certificates WHERE enrolment_id=?", (e["id"],)).fetchone()
                next_planned = conn.execute(
                    "SELECT planned_date FROM session_schedule WHERE enrolment_id=? AND week_number=?",
                    (e["id"], e["current_week"] + 1),
                ).fetchone()
                enrolments.append({"enrolment": e, "week": week, "certificate": cert,
                                    "next_planned": next_planned["planned_date"] if next_planned else None})
    finally:
        conn.close()
    return render("parent_home.html", user=user, enrolments=enrolments, flash=flash_from_query(request))


# ---------------------------------------------------------------- reports --

_ICON_CHART = ('<svg viewBox="0 0 24 24" fill="none" width="20" height="20" '
               'style="stroke:currentColor" stroke-width="2" stroke-linecap="round" '
               'stroke-linejoin="round"><path d="M3 3v18h18"/><path d="M7 15l4-5 3 3 5-7"/></svg>')
_ICON_LIST = '<svg viewBox="0 0 24 24" fill="none" width="20" height="20" style="stroke:currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M8 6h13M8 12h13M8 18h13"/><path d="M3 6h.01M3 12h.01M3 18h.01"/></svg>'
_ICON_DOC = '<svg viewBox="0 0 24 24" fill="none" width="20" height="20" style="stroke:currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 3v4a1 1 0 0 0 1 1h4"/><path d="M17 21H7a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h7l5 5v11a2 2 0 0 1-2 2z"/></svg>'
_ICON_USERS = '<svg viewBox="0 0 24 24" fill="none" width="20" height="20" style="stroke:currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>'


def academic_year_bounds(today=None):
    """The English academic year containing a date, as (start, end).

    Runs 1 September to 31 August, which is what a school means by "this year"
    and what a pupil premium statement covers."""
    today = today or datetime.date.today()
    start_year = today.year if today.month >= 9 else today.year - 1
    return (datetime.date(start_year, 9, 1).isoformat(),
            datetime.date(start_year + 1, 8, 31).isoformat())


def recorded_academic_years(conn, establishment_id):
    """Academic years in which this school actually recorded a session.

    Derived from the data rather than counted back from today, so the list never
    offers a year with nothing in it, and never runs out for a school that has
    been going a decade. Newest first, because that is what gets asked for."""
    rows = conn.execute(
        """SELECT MIN(r.date) AS first, MAX(r.date) AS last
           FROM session_records r
           JOIN enrolments e ON e.id = r.enrolment_id
           JOIN pupils p ON p.id = e.pupil_id
           WHERE p.establishment_id = ? AND r.date IS NOT NULL AND r.date != ''""",
        (establishment_id,)).fetchone()
    if not row_has_dates(rows):
        return []
    first = datetime.date.fromisoformat(rows["first"][:10])
    last = datetime.date.fromisoformat(rows["last"][:10])
    start = first.year if first.month >= 9 else first.year - 1
    end = last.year if last.month >= 9 else last.year - 1
    years = []
    for y in range(end, start - 1, -1):
        years.append((f"{y}/{str(y + 1)[-2:]}",
                      datetime.date(y, 9, 1).isoformat(),
                      datetime.date(y + 1, 8, 31).isoformat()))
    return years


def row_has_dates(row):
    return bool(row and row["first"] and row["last"])


def school_terms(conn, establishment_id, limit=None):
    """A school's own term dates, most recent first."""
    sql = """SELECT * FROM terms WHERE establishment_id=?
             ORDER BY date_from DESC"""
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql, (establishment_id,)).fetchall()


def term_containing(conn, establishment_id, today=None):
    """The school's own term covering a date, if they have entered one."""
    today = (today or datetime.date.today()).isoformat()
    return conn.execute(
        """SELECT * FROM terms WHERE establishment_id=?
             AND date_from <= ? AND date_to >= ?
           ORDER BY date_from DESC LIMIT 1""",
        (establishment_id, today, today)).fetchone()


@router.get("/admin/terms")
def admin_terms(request):
    """Where a school tells Phil when its terms actually run."""
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        terms = school_terms(conn, user["establishment_id"])
        guess_from, guess_to = current_term_bounds()
    finally:
        conn.close()
    today = datetime.date.today()
    return render("terms.html", user=user, terms=terms,
                  guess_from=guess_from, guess_to=guess_to,
                  suggested_year=f"{today.year}/{str(today.year + 1)[2:]}"
                                 if today.month >= 9 else
                                 f"{today.year - 1}/{str(today.year)[2:]}",
                  flash=flash_from_query(request))


@router.post("/admin/terms")
def admin_terms_add(request):
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    name = request.field("name", "").strip()
    date_from = request.field("date_from", "").strip()
    date_to = request.field("date_to", "").strip()
    back = "/admin/terms"

    if not (name and date_from and date_to):
        return with_flash(back, "A term needs a name and both dates.", "error")
    try:
        d_from = datetime.date.fromisoformat(date_from)
        d_to = datetime.date.fromisoformat(date_to)
    except ValueError:
        return with_flash(back, "Those dates couldn't be read.", "error")
    # The two mistakes a school will actually make: dates the wrong way round,
    # and a term that runs into one already entered.
    if d_to < d_from:
        return with_flash(back, "The end date is before the start date.", "error")
    if (d_to - d_from).days > 200:
        return with_flash(back, "That's longer than a school year — check the dates.", "error")

    conn = db.get_conn()
    try:
        clash = conn.execute(
            """SELECT name, date_from, date_to FROM terms
               WHERE establishment_id=? AND date_from <= ? AND date_to >= ?
               LIMIT 1""",
            (user["establishment_id"], date_to, date_from)).fetchone()
        if clash:
            return with_flash(back,
                f"Those dates overlap {clash['name']} "
                f"({uk_date(clash['date_from'])} to {uk_date(clash['date_to'])}).", "error")
        conn.execute(
            """INSERT INTO terms (establishment_id, name, date_from, date_to,
                                  created_by, created_at)
               VALUES (?,?,?,?,?,?)""",
            (user["establishment_id"], name, date_from, date_to, user["id"], db.now()))
        db.log_action(conn, user["id"], "term_added", "establishment",
                      user["establishment_id"], f"{name} {date_from} to {date_to}")
        conn.commit()
    finally:
        conn.close()
    return with_flash(back, f"{name} saved.", "success")


@router.post("/admin/terms/<term_id>/delete")
def admin_terms_delete(request):
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        term = conn.execute("SELECT * FROM terms WHERE id=?",
                            (request.params["term_id"],)).fetchone()
        if not term or term["establishment_id"] != user["establishment_id"]:
            return Response("Not authorised for this area.", status="403 Forbidden")
        conn.execute("DELETE FROM terms WHERE id=?", (term["id"],))
        db.log_action(conn, user["id"], "term_removed", "establishment",
                      user["establishment_id"], term["name"])
        conn.commit()
        name = term["name"]
    finally:
        conn.close()
    # Nothing else references a term: reports read the dates at the moment they
    # run, so removing one only changes which buttons are offered from now on.
    return with_flash("/admin/terms", f"{name} removed.", "success")


def current_term_bounds(today=None):
    """Rough bounds for the English school term containing a date.

    Term dates vary by school and are set locally, so these are deliberately
    generous: better to include a session at the edge of a term than to cut a
    term short and under-report. A school wanting exact dates can pass explicit
    from and to values."""
    today = today or datetime.date.today()
    y = today.year
    if today.month >= 9:                      # autumn
        return (datetime.date(y, 9, 1).isoformat(),
                datetime.date(y, 12, 31).isoformat())
    if today.month <= 3 or (today.month == 4 and today.day < 7):   # spring
        return (datetime.date(y, 1, 1).isoformat(),
                datetime.date(y, 4, 6).isoformat())
    return (datetime.date(y, 4, 7).isoformat(),   # summer
            datetime.date(y, 8, 31).isoformat())


# What a session is scheduled for, used to turn a session count into hours.
SESSION_MINUTES = 30


def impact_figures(conn, establishment_id, date_from=None, date_to=None):
    """The numbers a school weighs at renewal, over a chosen period.

    Deliberately conservative: change is measured only where the same pupil was
    rated at the start and again later, so a course with one rating contributes
    nothing rather than a flattering guess. A number a head of pastoral can't
    trust is worse than no number.

    The period matters as much as the numbers. Schools report by term and by
    academic year, so an all-time total that only ever grows answers none of the
    questions actually asked in a governors' meeting. Counting is by session
    date, not enrolment date: a course that started in July and ran through
    September belongs to the term its sessions happened in."""
    figures = {"date_from": date_from, "date_to": date_to}

    # Applied to session_records.date. Kept as fragments so each query can drop
    # them in without repeating the logic.
    period_sql = ""
    period_args = []
    if date_from:
        period_sql += " AND r.date >= ?"
        period_args.append(date_from)
    if date_to:
        period_sql += " AND r.date <= ?"
        period_args.append(date_to)

    # Enrolments counted as those with at least one session in the period, so
    # the figures describe activity rather than paperwork.
    enrol_filter = ""
    enrol_args = []
    if date_from or date_to:
        enrol_filter = (" AND e.id IN (SELECT r.enrolment_id FROM session_records r"
                        " WHERE 1=1" + period_sql + ")")
        enrol_args = list(period_args)

    row = conn.execute(
        """SELECT COUNT(*) AS enrolments,
                  SUM(CASE WHEN e.status='completed' THEN 1 ELSE 0 END) AS completed,
                  SUM(CASE WHEN e.status='active' THEN 1 ELSE 0 END) AS active,
                  SUM(CASE WHEN e.status='withdrawn' THEN 1 ELSE 0 END) AS withdrawn,
                  -- Why the course was started. Counted here rather than in a
                  -- query of their own because they share this one's period
                  -- filter, so the totals can't drift apart. Unrecorded is
                  -- counted too: a question a mentor skipped is not a no, and a
                  -- report that treats it as one understates both figures.
                  SUM(CASE WHEN e.after_suspension='yes' THEN 1 ELSE 0 END)
                    AS after_suspension,
                  SUM(CASE WHEN COALESCE(e.after_suspension,'')='' THEN 1 ELSE 0 END)
                    AS after_suspension_unrecorded,
                  SUM(CASE WHEN e.alternative_provision='yes' THEN 1 ELSE 0 END)
                    AS alternative_provision,
                  SUM(CASE WHEN COALESCE(e.alternative_provision,'')='' THEN 1 ELSE 0 END)
                    AS alternative_provision_unrecorded,
                  COUNT(DISTINCT e.pupil_id) AS pupils
           FROM enrolments e JOIN pupils p ON p.id = e.pupil_id
           WHERE p.establishment_id = ?""" + enrol_filter,
        tuple([establishment_id] + enrol_args)).fetchone()
    figures.update(dict(row))
    figures["sessions"] = conn.execute(
        """SELECT COUNT(*) FROM session_records r
           JOIN enrolments e ON e.id = r.enrolment_id
           JOIN pupils p ON p.id = e.pupil_id WHERE p.establishment_id = ?"""
        + period_sql, tuple([establishment_id] + period_args)).fetchone()[0]
    # Sessions as time, because that is how a school weighs what it bought. A
    # session is scheduled at half an hour; this is a floor, not a claim about
    # any particular session.
    figures["support_hours"] = round((figures["sessions"] or 0) * SESSION_MINUTES / 60)

    figures["safeguarding"] = conn.execute(
        """SELECT COUNT(*) FROM session_records r
           JOIN enrolments e ON e.id = r.enrolment_id
           JOIN pupils p ON p.id = e.pupil_id
           WHERE p.establishment_id = ? AND r.safeguarding_flag = 1"""
        + period_sql, tuple([establishment_id] + period_args)).fetchone()[0]

    # First rating to last, on COMPLETED courses only. A course rated at session
    # one and again at session two carries no signal about whether anything
    # changed, and mixing those in with finished courses buries the ones that
    # do. The spread is kept as well as the mean: a governor reading "+0.3"
    # cannot tell whether that is everyone edging up or two pupils moving a lot.
    changes = {"recall": [], "engagement": []}
    rows = conn.execute(
        """SELECT r.enrolment_id, w.week_number, r.recall_rating, r.engagement_rating
           FROM session_records r
           JOIN weeks w ON w.id = r.week_id
           JOIN enrolments e ON e.id = r.enrolment_id
           JOIN pupils p ON p.id = e.pupil_id
           WHERE p.establishment_id = ? AND w.staff_only = 0
             AND e.status = 'completed'""" + period_sql + """
           ORDER BY r.enrolment_id, w.week_number""",
        tuple([establishment_id] + period_args)).fetchall()
    per = {}
    for r in rows:
        per.setdefault(r["enrolment_id"], []).append(r)
    for records in per.values():
        for key, field in (("recall", "recall_rating"),
                           ("engagement", "engagement_rating")):
            rated = [x[field] for x in records if x[field]]
            if len(rated) >= 2:
                changes[key].append(rated[-1] - rated[0])
    for key in ("recall", "engagement"):
        vals = changes[key]
        figures[f"{key}_n"] = len(vals)
        figures[f"{key}_change"] = (sum(vals) / len(vals)) if vals else None
        figures[f"{key}_improved"] = sum(1 for v in vals if v > 0)
        figures[f"{key}_unchanged"] = sum(1 for v in vals if v == 0)
        figures[f"{key}_declined"] = sum(1 for v in vals if v < 0)

    figures["courses"] = conn.execute(
        """SELECT c.title, COUNT(*) AS n,
                  SUM(CASE WHEN e.status='completed' THEN 1 ELSE 0 END) AS completed
           FROM enrolments e
           JOIN courses c ON c.id = e.course_id
           JOIN pupils p ON p.id = e.pupil_id
           WHERE p.establishment_id = ?""" + enrol_filter + """
           GROUP BY c.id ORDER BY n DESC, c.title""",
        tuple([establishment_id] + enrol_args)).fetchall()

    # Deliberately not filtered by period: this is a "right now" figure. A
    # review that was overdue last term and has since been done is not an
    # outstanding problem today.
    figures["reviews_overdue"] = conn.execute(
        """SELECT COUNT(*) FROM enrolments e JOIN pupils p ON p.id = e.pupil_id
           WHERE p.establishment_id = ? AND e.review_date IS NOT NULL
             AND e.review_done = 0 AND e.review_date < ?""",
        (establishment_id, datetime.date.today().isoformat())).fetchone()[0]

    # What the follow-up chats found. Counted over completed courses in the
    # period, so the denominator is visible and the reader can see how much the
    # proportion rests on.
    figures["followups_due"] = conn.execute(
        """SELECT COUNT(*) FROM enrolments e JOIN pupils p ON p.id = e.pupil_id
           WHERE p.establishment_id = ? AND e.review_date IS NOT NULL""" + enrol_filter,
        tuple([establishment_id] + enrol_args)).fetchone()[0]
    figures["followups_done"] = conn.execute(
        """SELECT COUNT(*) FROM follow_ups fu
           JOIN enrolments e ON e.id = fu.enrolment_id
           JOIN pupils p ON p.id = e.pupil_id
           WHERE p.establishment_id = ?""" + enrol_filter,
        tuple([establishment_id] + enrol_args)).fetchone()[0]
    figures["followups_helped"] = conn.execute(
        """SELECT COUNT(*) FROM follow_ups fu
           JOIN enrolments e ON e.id = fu.enrolment_id
           JOIN pupils p ON p.id = e.pupil_id
           WHERE p.establishment_id = ? AND fu.helped IN ('better','some')""" + enrol_filter,
        tuple([establishment_id] + enrol_args)).fetchone()[0]
    figures["followups_sustained"] = conn.execute(
        """SELECT COUNT(*) FROM follow_ups fu
           JOIN enrolments e ON e.id = fu.enrolment_id
           JOIN pupils p ON p.id = e.pupil_id
           WHERE p.establishment_id = ? AND fu.behaviour = 'no'""" + enrol_filter,
        tuple([establishment_id] + enrol_args)).fetchone()[0]

    figures["plans_written"] = conn.execute(
        """SELECT COUNT(DISTINCT r.enrolment_id) FROM session_records r
           JOIN weeks w ON w.id = r.week_id
           JOIN enrolments e ON e.id = r.enrolment_id
           JOIN pupils p ON p.id = e.pupil_id
           WHERE p.establishment_id = ? AND w.staff_only = 1
             AND r.what_happened IS NOT NULL AND r.what_happened != ''""" + period_sql,
        tuple([establishment_id] + period_args)).fetchone()[0]
    return figures


@router.post("/internal/cron/retention")
def cron_retention_check(request):
    """Runs the daily checks on a schedule, called by the cron service.

    Railway volumes cannot be shared between services, so a separate cron
    service has no way to reach the database directly. It calls this instead and
    the app, which does hold the volume, does the work.

    Guarded by a shared secret rather than a login, because no person is
    involved. The secret is compared in constant time, and the response says
    only how many notices were raised — never anything about a school."""
    import hmac
    secret = os.environ.get("CRON_SECRET", "")
    supplied = request.header("X-Cron-Secret") or request.field("secret", "")
    if not secret:
        return Response("Cron secret not configured on this deployment.",
                        status="503 Service Unavailable")
    if not hmac.compare_digest(secret, supplied):
        return Response("Not authorised.", status="403 Forbidden")

    conn = db.get_conn()
    try:
        results = run_daily_checks(conn)
    finally:
        conn.close()
    summary = ", ".join(f"{k}: {v}" for k, v in results.items())
    return Response(f"daily checks ok \u2014 {summary}\n", content_type="text/plain")


@router.post("/internal/cron/backup")
def cron_offsite_backup(request):
    """Uploads a database snapshot offsite, called by the cron service.

    Same shape as the retention check above, and for the same reason: Railway
    volumes cannot be shared between services, so the cron service has no way
    to read the database. It calls this, and the app — which holds the volume
    and the B2 credentials — does the work.

    Railway's own backups sit on the volume they protect, so wiping the volume
    takes them with it. This is the copy that survives that.
    """
    import hmac
    secret = os.environ.get("CRON_SECRET", "")
    supplied = request.header("X-Cron-Secret") or request.field("secret", "")
    if not secret:
        return Response("Cron secret not configured on this deployment.",
                        status="503 Service Unavailable")
    if not hmac.compare_digest(secret, supplied):
        return Response("Not authorised.", status="403 Forbidden")

    import subprocess
    script = os.path.join(os.path.dirname(__file__), "backup_offsite.py")
    if not os.path.exists(script):
        return Response("backup_offsite.py not deployed.\n",
                        status="503 Service Unavailable", content_type="text/plain")
    try:
        # Run as a subprocess rather than importing it: the script is written to
        # be run from a shell too, and a failure there must not be able to take
        # a web worker down with it.
        done = subprocess.run([sys.executable, script], capture_output=True,
                              text=True, timeout=300)
    except subprocess.TimeoutExpired:
        return Response("backup timed out after 5 minutes\n",
                        status="500 Internal Server Error", content_type="text/plain")
    output = (done.stdout or "") + (done.stderr or "")
    if done.returncode != 0:
        # Loud and non-200, so a failure shows in the cron service's run history
        # rather than passing quietly as a success.
        print("[backup] FAILED: %s" % output.strip())
        return Response("backup failed\n%s" % output, status="500 Internal Server Error",
                        content_type="text/plain")
    print("[backup] %s" % output.strip())
    return Response(output or "backup ok\n", content_type="text/plain")


@router.get("/admin/reports/impact")
def impact_report_form(request):
    """Lets a school choose the period before downloading.

    Two controls, the same two on every downloadable report: an academic year,
    including all time, or your own dates. The quick-option buttons that used
    to sit above these were removed — they duplicated what the year dropdown
    and the date fields already do, and a button had to be pressed before you
    could see the window it covered.
    """
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked

    today = datetime.date.today()
    year_from, year_to = academic_year_bounds(today)

    conn = db.get_conn()
    try:
        years = recorded_academic_years(conn, user["establishment_id"])
        # Terms are no longer read here: the shortcuts they fed were removed
        # once the date pickers landed.
        terms, any_terms = [], False
    finally:
        conn.close()

    return render("impact_form.html", user=user, years=years, terms=terms,
                  has_terms=any_terms, current_year_from=year_from,
                  default_from=year_from, default_to=year_to,
                  flash=flash_from_query(request))


@router.get("/admin/reports/impact/pdf")
def impact_report_download(request):
    """The report a school shows its governors, and weighs at renewal."""
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    # ?period=year (default) covers the current academic year, ?period=all the
    # whole history, and explicit from/to dates cover a term. Defaulting to the
    # academic year rather than all-time is deliberate: it matches how a school
    # reports, and an all-time total that only grows answers no real question.
    period = request.query.get("period", ["year"])[0]
    date_from = request.query.get("from", [None])[0]
    date_to = request.query.get("to", [None])[0]

    # The year dropdown sends one value so a select can carry both dates, and
    # "all" for no bounds at all. Without the second branch, choosing All time
    # fell through to the default period and quietly returned this year.
    chosen = request.query.get("range", [None])[0]
    if chosen == "all":
        period = "all"
    elif chosen and "|" in chosen:
        date_from, date_to = chosen.split("|", 1)

    # Dates arrive from a form and a URL, so validate rather than trust. A bad
    # date is a mistake, not an attack, so say so and let them try again.
    for value in (date_from, date_to):
        if value:
            try:
                datetime.date.fromisoformat(value)
            except ValueError:
                return with_flash("/admin/reports/impact",
                                  "Those dates weren't recognised. Please pick them again.",
                                  "error")
    if date_from and date_to and date_from > date_to:
        return with_flash("/admin/reports/impact",
                          "The start date is after the end date.", "error")

    if not (date_from or date_to):
        if period == "year":
            date_from, date_to = academic_year_bounds()
        elif period == "term":
            date_from, date_to = current_term_bounds()
        elif period == "all":
            date_from = date_to = None

    conn = db.get_conn()
    try:
        estab = conn.execute("SELECT name FROM establishments WHERE id=?",
                             (user["establishment_id"],)).fetchone()
        figures = impact_figures(conn, user["establishment_id"], date_from, date_to)
    finally:
        conn.close()
    name = estab["name"] if estab else "Establishment"
    if request.query.get("format", [""])[0] == "xlsx":
        path = pdfgen.impact_report_xlsx(user["establishment_id"], name, figures)
        return xlsx_response(path, _download_name(
            "phil-impact-report", datetime.date.today().isoformat())[:-4] + ".xlsx")
    path = pdfgen.impact_report_pdf(user["establishment_id"], name, figures)
    return pdf_response(path, _download_name("phil-impact-report",
                                             datetime.date.today().isoformat()), download=True)


@router.get("/admin/reports")
def admin_reports_chooser(request):
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    cards = [
        {"title": "Impact report", "desc": "How mentoring is going across the school: pupils supported, completion, change in engagement, and follow-ups outstanding. For governors and SLT. Choose any period.",
         "href": "/admin/reports/impact", "icon": _ICON_CHART,
         "bg": "var(--amber-light)"},
        {"title": "Establishment mentoring list", "desc": "Who each mentor is working with: pupil, course, "
                                                          "which session they are on, and whether a certificate is out. "
                                                          "Filter by academic year, term or mentor. PDF or spreadsheet.",
         "href": "/admin/reports/caseload", "icon": _ICON_USERS, "bg": "var(--teal-light)"},
        {"title": "Pupil report", "desc": "Everything on one pupil: every course, the sessions and dates, "
                                          "and the course summaries.",
         "href": "/admin/reports/pupils", "icon": _ICON_DOC, "bg": "var(--coral-light)"},
    ]
    return render("reports_chooser.html", user=user, cards=cards, intro=None, note=None,
                  flash=flash_from_query(request))


@router.get("/mentor/reports")
def mentor_reports_chooser(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    cards = [
        {"title": "Your mentoring list", "desc": "Every pupil you mentor and where each course is up to. "
                                                "Progress only, no session notes.",
         "href": "/mentor/reports/caseload", "icon": _ICON_USERS, "bg": "var(--teal-light)"},
        {"title": "Pupil report", "desc": "Everything on one pupil: every course, the sessions and dates, "
                                          "and the course summaries.",
         "href": "/mentor/reports/pupils", "icon": _ICON_DOC, "bg": "var(--coral-light)"},
    ]
    return render("reports_chooser.html", user=user, cards=cards,
                  intro="Download your mentoring list, or a full report for one of your pupils.",
                  note="Limited to pupils you mentor. For anyone else, ask an admin.",
                  flash=flash_from_query(request))


def _pupil_report_list(conn, mentor_id=None, establishment_id=None,
                       date_from=None, date_to=None):
    """Pupils, with enough about each to choose whose report you want.

    Its own page rather than a button on the mentoring list: that page answers
    "where is everyone up to", this one answers "give me everything on one
    child". Two questions, two pages.

    The period filters on sessions actually delivered in it, the same test the
    other reports use, so a course spanning two terms appears in both. A pupil
    with nothing recorded in the period drops off the list entirely — the point
    of choosing a term is to see who was worked with in it.
    """
    query = """
        SELECT pupils.id, pupils.forename, pupils.surname, pupils.year_group,
               pupils.form_class, pupils.status
        FROM pupils WHERE 1=1
    """
    params = []
    if establishment_id:
        query += " AND pupils.establishment_id=?"
        params.append(establishment_id)
    if mentor_id:
        query += " AND pupils.id IN (SELECT pupil_id FROM enrolments WHERE mentor_id=?)"
        params.append(mentor_id)
    query += " ORDER BY pupils.status, pupils.surname, pupils.forename"

    out = []
    for p in conn.execute(query, params).fetchall():
        # Every course, whoever mentored it. mentor_id decides which pupils a
        # mentor sees, not which of that pupil's courses are counted: the report
        # itself has always covered the lot, so counting only your own here made
        # the page say "2 courses" and the PDF hand over five.
        course_sql = """SELECT e.status, c.title, u.name AS mentor_name,
                      (SELECT max(r.date) FROM session_records r WHERE r.enrolment_id = e.id) AS last_session
               FROM enrolments e
               JOIN courses c ON c.id = e.course_id
               LEFT JOIN users u ON u.id = e.mentor_id
               WHERE e.pupil_id=?"""
        course_args = [p["id"]]
        # _year_filter names the table "enrolments"; this query aliases it "e",
        # so the same condition is written out rather than reused wrongly.
        if date_from and date_to:
            course_sql += (""" AND EXISTS (SELECT 1 FROM session_records sr
                                           WHERE sr.enrolment_id = e.id
                                             AND sr.date BETWEEN ? AND ?)""")
            course_args += [date_from, date_to]
        courses = conn.execute(course_sql, course_args).fetchall()
        if not courses:
            continue
        session_sql = """SELECT count(*) FROM session_records r
               JOIN enrolments e ON e.id = r.enrolment_id
               WHERE e.pupil_id=?"""
        session_args = [p["id"]]
        if date_from:
            session_sql += " AND r.date >= ?"
            session_args.append(date_from)
        if date_to:
            session_sql += " AND r.date <= ?"
            session_args.append(date_to)
        sessions = conn.execute(session_sql, session_args).fetchone()[0]
        dates = [c["last_session"] for c in courses if c["last_session"]]
        out.append({
            "id": p["id"],
            "name": f"{p['forename']} {p['surname']}",
            "year_group": p["year_group"],
            "form_class": p["form_class"],
            "archived": p["status"] != "active",
            "total": len(courses),
            "active": sum(1 for c in courses if c["status"] == "active"),
            "completed": sum(1 for c in courses if c["status"] == "completed"),
            "sessions": sessions,
            "last_session": uk_date(max(dates)) if dates else None,
            "titles": [c["title"] for c in courses],
            # Named when more than one person has worked with this child, so it
            # is clear the report reaches beyond whoever is looking at it.
            "mentors": sorted({c["mentor_name"] for c in courses if c["mentor_name"]}),
        })
    return out


@router.get("/mentor/reports/pupils")
def mentor_pupil_reports(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn = db.get_conn()
    try:
        year, y_from, y_to, years = chosen_year(request, conn, user["establishment_id"])
        d_from, d_to, range_label, terms = chosen_range(request, conn, user["establishment_id"])
        pupils = _pupil_report_list(conn, mentor_id=user["id"],
                                     date_from=d_from or y_from, date_to=d_to or y_to)
    finally:
        conn.close()
    return render("pupil_reports.html", user=user, pupils=pupils,
                  years=years, selected_year=year, year_action="/mentor/reports/pupils",
                  terms=terms, date_from=d_from, date_to=d_to,
                  period=period_label(year, range_label),
                  title="Pupil reports",
                  intro="Everything on one pupil in a single file: every course they have "
                        "done at this school, whoever mentored it, the sessions they sat "
                        "with the dates, and the course summary written for staff.",
                  scope="Pupils you mentor, including courses run by other mentors.",
                  flash=flash_from_query(request))


@router.get("/admin/reports/pupils")
def admin_pupil_reports(request):
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn = db.get_conn()
    try:
        year, y_from, y_to, years = chosen_year(request, conn, user["establishment_id"])
        d_from, d_to, range_label, terms = chosen_range(request, conn, user["establishment_id"])
        # Own dates win over the year dropdown, as on the other reports.
        pupils = _pupil_report_list(conn, establishment_id=user["establishment_id"],
                                     date_from=d_from or y_from, date_to=d_to or y_to)
    finally:
        conn.close()
    return render("pupil_reports.html", user=user, pupils=pupils,
                  years=years, selected_year=year, year_action="/admin/reports/pupils",
                  terms=terms, date_from=d_from, date_to=d_to,
                  period=period_label(year, range_label),
                  title="Pupil reports",
                  intro="Everything on one pupil in a single file: every course they have "
                        "done at this school, whoever mentored it, the sessions they sat "
                        "with the dates, and the course summary written for staff.",
                  scope="Every pupil at your establishment, whoever mentors them.",
                  flash=flash_from_query(request))


def _mentee_report_context(conn, enrolment_id, user):
    """Returns (enrolment, weeks_covered, reflection_or_None) or (None, None, None) if not authorised."""
    enrolment = conn.execute(
        """SELECT enrolments.*, pupils.forename, pupils.surname, pupils.establishment_id,
                  courses.title as course_title, users.name as mentor_name
           FROM enrolments
           JOIN pupils ON pupils.id = enrolments.pupil_id
           JOIN courses ON courses.id = enrolments.course_id
           JOIN users ON users.id = enrolments.mentor_id
           WHERE enrolments.id=?""",
        (enrolment_id,),
    ).fetchone()
    if not enrolment:
        return None, None, None

    authorised = False
    include_reflection = False
    if user["role"] in ("admin", "phil_staff") and enrolment["establishment_id"] == user["establishment_id"]:
        authorised = True
        include_reflection = True
    elif user["role"] == "mentor" and enrolment["mentor_id"] == user["id"]:
        authorised = True
        include_reflection = True
    elif user["role"] == "parent_carer" and enrolment["parent_access_enabled"]:
        link = conn.execute(
            "SELECT id FROM pupil_parent_links WHERE pupil_id=? AND parent_user_id=?",
            (enrolment["pupil_id"], user["id"]),
        ).fetchone()
        authorised = bool(link)
        include_reflection = False

    if not authorised:
        return None, None, None

    weeks = conn.execute(
        """SELECT weeks.id AS week_id, weeks.week_number, weeks.title, weeks.objective,
                  session_records.date
           FROM session_records JOIN weeks ON weeks.id = session_records.week_id
           WHERE session_records.enrolment_id=? ORDER BY weeks.week_number""",
        (enrolment_id,),
    ).fetchall()

    reflection = None
    if include_reflection and enrolment["status"] == "completed":
        reflection = conn.execute("SELECT * FROM completion_reflections WHERE enrolment_id=?",
                                   (enrolment_id,)).fetchone()

    return enrolment, weeks, reflection


@router.get("/report/mentee/<enrolment_id>")
def mentee_report_view(request):
    user = current_user(request)
    if not user:
        return redirect("/login")
    conn = db.get_conn()
    try:
        enrolment, weeks, reflection = _mentee_report_context(conn, request.params["enrolment_id"], user)
    finally:
        conn.close()
    if not enrolment:
        return Response("Not found or not authorised", status="404 Not Found")
    return render("report_mentee.html", user=user, enrolment=enrolment, weeks=weeks, reflection=reflection,
                  flash=flash_from_query(request))


@router.get("/report/mentee/<enrolment_id>/pdf")
def mentee_report_pdf_download(request):
    user = current_user(request)
    if not user:
        return redirect("/login")
    conn = db.get_conn()
    try:
        enrolment, weeks, reflection = _mentee_report_context(conn, request.params["enrolment_id"], user)
    finally:
        conn.close()
    if not enrolment:
        return Response("Not found or not authorised", status="404 Not Found")
    weeks_list = [dict(w) for w in weeks]
    # What the pupil actually ticked and wrote on the sheets. It was only ever
    # in the single-session download, so a body map filled in during session 1
    # never reached the report anyone reads afterwards. Withheld from a parent's
    # copy on the same basis as the course summary: it is the pupil's working,
    # discussed in a mentoring session, not a family-facing document.
    if user["role"] != "parent_carer":
        conn3 = db.get_conn()
        try:
            for w in weeks_list:
                w["resource_work"] = resource_work_for(conn3, enrolment["id"], w["week_id"])
        finally:
            conn3.close()
    reflection_dict = dict(reflection) if reflection else None
    conn2 = db.get_conn()
    try:
        # The support plan is written by the mentor for other staff. It names
        # triggers and strategies in professional terms and is not written to be
        # read by a family, so it stays out of a parent's copy of this report.
        plan = None
        if user["role"] != "parent_carer":
            plan = support_plan_for(conn2, enrolment["id"])
    finally:
        conn2.close()
    path = pdfgen.mentee_report_pdf(
        enrolment["id"], f"{enrolment['forename']} {enrolment['surname']}", enrolment["course_title"],
        enrolment["mentor_name"], enrolment["start_date"], enrolment["current_week"], enrolment["status"],
        weeks_list, reflection_dict, support_plan=plan,
    )
    return pdf_response(path, "course-report.pdf", download=True)


def period_label(year, range_label=None):
    """What a report says it covers. Printed in the header, so a PDF found in a
    drawer in three years still says which period it is about."""
    base = "All time" if year == "all" else f"Academic year {year}"
    return f"{base} \u2014 {range_label}" if range_label else base


def chosen_range(request, conn, establishment_id):
    """The period a report covers: an academic year, all time, or own dates.

    The same two controls on every downloadable report. Returns
    (from, to, label, terms), with terms kept as an empty list: the term
    shortcuts were removed once the date pickers landed, and querying the
    table on every report page load bought nothing. The signature is unchanged
    so the three report routes did not all need editing for it.
    """
    terms = []
    d_from = (request.query.get("from", [""])[0] or "").strip() or None
    d_to = (request.query.get("to", [""])[0] or "").strip() or None
    for value in (d_from, d_to):
        if value:
            try:
                datetime.date.fromisoformat(value)
            except ValueError:
                d_from = d_to = None
                break
    if d_from or d_to:
        return d_from, d_to, "%s to %s" % (d_from or "the start", d_to or "today"), terms

    chosen = request.query.get("range", [""])[0]
    if chosen == "all":
        return None, None, "All time", terms
    if "|" in chosen:
        a, b = chosen.split("|", 1)
        try:
            datetime.date.fromisoformat(a), datetime.date.fromisoformat(b)
            return a, b, None, terms
        except ValueError:
            pass
    return None, None, None, terms


def _year_filter(year_from, year_to):
    """SQL restricting to courses whose sessions ran inside an academic year.

    A course belongs to the year it was delivered in, not the year it was
    created or the year the pupil happens to be in now. That's what a school
    means by "we ran twelve courses last year", and it's the only definition
    that reads the same on all three reports.
    """
    if not (year_from and year_to):
        return "", []
    return (""" AND EXISTS (SELECT 1 FROM session_records sr
                            WHERE sr.enrolment_id = enrolments.id
                              AND sr.date BETWEEN ? AND ?)""",
            [year_from, year_to])


def _caseload_period_filter(date_from, date_to):
    """_year_filter, plus courses that haven't had a session yet.

    _year_filter puts a course in the year its sessions ran. That is right for
    the impact figures, but wrong for a list of who a mentor is working with:
    a pupil enrolled and not yet seen has no sessions, so they matched no year
    or term and vanished from the list. Until their first session they count
    from the day they were enrolled.
    """
    if not (date_from and date_to):
        return "", []
    return (""" AND (EXISTS (SELECT 1 FROM session_records sr
                             WHERE sr.enrolment_id = enrolments.id
                               AND sr.date BETWEEN ? AND ?)
                 OR (NOT EXISTS (SELECT 1 FROM session_records sr
                                 WHERE sr.enrolment_id = enrolments.id)
                     AND enrolments.status = 'active'
                     AND enrolments.start_date <= ?))""",
            [date_from, date_to, date_to])


def _caseload_rows(conn, mentor_id=None, establishment_id=None, show_mentor=False,
                   year_from=None, year_to=None, term_from=None, term_to=None):
    query = """
        SELECT enrolments.id, enrolments.start_date, enrolments.current_week, enrolments.status,
               enrolments.review_date, enrolments.review_done,
               pupils.id as pupil_id, pupils.forename, pupils.surname,
               courses.title as course_title, users.name as mentor_name,
               enrolments.id as enrolment_id
        FROM enrolments
        JOIN pupils ON pupils.id = enrolments.pupil_id
        JOIN courses ON courses.id = enrolments.course_id
        JOIN users ON users.id = enrolments.mentor_id
        WHERE 1=1
    """
    params = []
    if mentor_id:
        query += " AND enrolments.mentor_id=?"
        params.append(mentor_id)
    if establishment_id:
        query += " AND pupils.establishment_id=?"
        params.append(establishment_id)
    year_sql, year_args = _caseload_period_filter(year_from, year_to)
    query += year_sql
    params += year_args
    term_sql, term_args = _caseload_period_filter(term_from, term_to)
    query += term_sql
    params += term_args
    query += " ORDER BY enrolments.status, pupils.surname"
    rows = conn.execute(query, params).fetchall()

    result = []
    for r in rows:
        start = datetime.date.fromisoformat(r["start_date"])
        scheduled_end = (start + datetime.timedelta(days=35)).isoformat()
        cert = conn.execute("SELECT id FROM certificates WHERE enrolment_id=?", (r["id"],)).fetchone()
        progress = ("Completed" if r["status"] == "completed"
                    else "Not started" if not r["current_week"]
                    else f"Week {r['current_week']} of {SESSIONS_PER_COURSE}")
        # The reflection column asked for something retired, so it read "Needed"
        # for ever on every finished course. Replaced with the follow-up, which
        # is the thing that actually is outstanding after a course ends.
        if r["status"] != "completed":
            follow_up = "-"
        elif r["review_done"]:
            follow_up = "Done"
        elif not r["review_date"]:
            follow_up = "Not booked"
        else:
            overdue_after = review_overdue_from(r["review_date"])
            today_iso = datetime.date.today().isoformat()
            follow_up = ("Overdue" if overdue_after and today_iso > overdue_after
                         else "Due " + uk_date(r["review_date"]))
        row = {
            "pupil": f"{r['forename']} {r['surname']}",
            "course": r["course_title"],
            "started": uk_date(r["start_date"]),
            "scheduled_end": uk_date(scheduled_end),
            "progress": progress,
            "certificate": "Issued" if cert else "Not yet",
            "follow_up": follow_up,
            "enrolment_id": r["enrolment_id"],
            "pupil_id": r["pupil_id"],
            "status": r["status"],
        }
        if show_mentor:
            row["mentor"] = r["mentor_name"]
        result.append(row)
    return result


def _caseload_by_mentor(rows):
    """The same rows, grouped under the mentor who runs them.

    An admin opens this to ask "who is each of my staff mentoring?" A list led
    by pupil names answers a different question, and leaves the mentor's name
    repeated down a column instead of at the head of their own group.
    """
    mentors, by_name = [], {}
    for row in rows:
        name = row.get("mentor") or "Unassigned"
        group = by_name.get(name)
        if group is None:
            group = {"mentor": name, "rows": []}
            by_name[name] = group
            mentors.append(group)
        group["rows"].append(row)
    for group in mentors:
        # A mentor's own pupils are still grouped, so someone on three courses
        # is one person with three courses rather than three children.
        group["pupils"] = _caseload_grouped(group["rows"])
        group["total"] = len(group["pupils"])
        group["active"] = sum(1 for r in group["rows"] if r["status"] == "active")
        group["completed"] = sum(1 for r in group["rows"] if r["status"] == "completed")
    return sorted(mentors, key=lambda g: g["mentor"].lower())


def chosen_year(request, conn, establishment_id):
    """(label, from, to, years) for a report's academic-year picker.

    Years come from the data, so the list never offers one with nothing in it
    and never runs out. "All time" is the default and is always offered.
    """
    years = recorded_academic_years(conn, establishment_id)
    choice = request.query.get("year", ["all"])[0]
    for label, y_from, y_to in years:
        if choice == label:
            return label, y_from, y_to, years
    return "all", None, None, years


def _caseload_grouped(rows):
    """The same rows, one entry per pupil.

    A pupil on five courses filled five lines with the same name, which reads as
    five children — the same thing that was wrong with the reassign page and the
    mentoring list. The flat rows still go to the PDF and the spreadsheet, where
    a row per course is what you want for sorting and filtering.
    """
    pupils, by_id = [], {}
    for row in rows:
        group = by_id.get(row["pupil_id"])
        if group is None:
            group = {"pupil": row["pupil"], "pupil_id": row["pupil_id"], "courses": []}
            by_id[row["pupil_id"]] = group
            pupils.append(group)
        group["courses"].append(row)
    for group in pupils:
        group["total"] = len(group["courses"])
        group["active"] = sum(1 for c in group["courses"] if c["status"] == "active")
        group["completed"] = sum(1 for c in group["courses"] if c["status"] == "completed")
        group["needs_attention"] = sum(
            1 for c in group["courses"]
            if c["follow_up"] in ("Overdue", "Not booked"))
    return pupils


@router.get("/mentor/reports/caseload")
def mentor_caseload(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn = db.get_conn()
    try:
        year, y_from, y_to, years = chosen_year(request, conn, user["establishment_id"])
        rows = _caseload_rows(conn, mentor_id=user["id"], year_from=y_from, year_to=y_to)
    finally:
        conn.close()
    suffix = f"?year={year}"
    return render("report_caseload.html", user=user, rows=rows,
                  pupils=_caseload_grouped(rows), show_mentor=False,
                  title="Your mentoring list", pdf_url="/mentor/reports/caseload/pdf" + suffix,
                  xlsx_url="/mentor/reports/caseload/xlsx" + suffix,
                  years=years, selected_year=year, year_action="/mentor/reports/caseload",
                  filter_form=None, flash=flash_from_query(request))


@router.get("/mentor/reports/caseload/pdf")
def mentor_caseload_pdf(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn = db.get_conn()
    try:
        year, y_from, y_to, _ = chosen_year(request, conn, user["establishment_id"])
        rows = _caseload_rows(conn, mentor_id=user["id"], year_from=y_from, year_to=y_to)
    finally:
        conn.close()
    path = pdfgen.caseload_report_pdf("Mentoring list", rows, False, f"caseload_{user['id']}",
                                      period=period_label(year))
    return pdf_response(path, _download_name("phil-mentoring-list",
                                             datetime.date.today().isoformat()), download=True)


@router.get("/admin/reports/caseload")
def admin_caseload(request):
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    mentor_filter = request.query.get("mentor_id", ["all"])[0]
    conn = db.get_conn()
    try:
        mentors = conn.execute(
            "SELECT id, name FROM users WHERE establishment_id=? AND role IN ('admin','mentor') ORDER BY name",
            (user["establishment_id"],),
        ).fetchall()
        mid = int(mentor_filter) if mentor_filter != "all" else None
        year, y_from, y_to, years = chosen_year(request, conn, user["establishment_id"])
        t_from, t_to, range_label, terms = chosen_range(request, conn, user["establishment_id"])
        # show_mentor is always on here: the page groups by mentor, and the
        # spreadsheet wants the column whether or not one mentor is selected.
        rows = _caseload_rows(conn, mentor_id=mid, establishment_id=user["establishment_id"],
                               show_mentor=True, year_from=y_from, year_to=y_to,
                               term_from=t_from, term_to=t_to)
    finally:
        conn.close()
    suffix = ("?mentor_id=%s&year=%s%s" % (mentor_filter, year,
              ("&from=%s&to=%s" % (t_from, t_to)) if t_from or t_to else ""))
    return render("report_caseload.html", user=user, rows=rows,
                  pupils=_caseload_grouped(rows), by_mentor=_caseload_by_mentor(rows),
                  show_mentor=True,
                  title="Establishment mentoring list",
                  pdf_url="/admin/reports/caseload/pdf" + suffix,
                  xlsx_url="/admin/reports/caseload/xlsx" + suffix, mentors=mentors,
                  years=years, selected_year=year, year_action="/admin/reports/caseload",
                  terms=terms, date_from=t_from, date_to=t_to,
                  period=period_label(year, range_label),
                  selected_mentor=mentor_filter, flash=flash_from_query(request))


@router.get("/admin/reports/caseload/pdf")
def admin_caseload_pdf(request):
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    mentor_filter = request.query.get("mentor_id", ["all"])[0]
    conn = db.get_conn()
    try:
        mid = int(mentor_filter) if mentor_filter != "all" else None
        year, y_from, y_to, _ = chosen_year(request, conn, user["establishment_id"])
        t_from, t_to, range_label, _terms = chosen_range(request, conn, user["establishment_id"])
        rows = _caseload_rows(conn, mentor_id=mid, establishment_id=user["establishment_id"],
                               show_mentor=True, year_from=y_from, year_to=y_to,
                               term_from=t_from, term_to=t_to)
    finally:
        conn.close()
    path = pdfgen.caseload_report_pdf("Establishment mentoring list", rows, True,
                                       f"caseload_admin_{user['establishment_id']}",
                                       period=period_label(year, range_label))
    return pdf_response(path, _download_name("phil-mentoring-list",
                                             datetime.date.today().isoformat()), download=True)


@router.get("/mentor/reports/caseload/xlsx")
def mentor_caseload_xlsx(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    blocked = require_active_subscription(user)
    if blocked:
        return blocked
    conn = db.get_conn()
    try:
        year, y_from, y_to, _ = chosen_year(request, conn, user["establishment_id"])
        rows = _caseload_rows(conn, mentor_id=user["id"], year_from=y_from, year_to=y_to)
    finally:
        conn.close()
    path = pdfgen.caseload_report_xlsx(rows, False, f"caseload_{user['id']}",
                                       period=period_label(year))
    with open(path, "rb") as f:
        data = f.read()
    return Response(
        data,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=[("Content-Disposition", 'attachment; filename="mentoring-list.xlsx"')],
    )


@router.get("/admin/reports/caseload/xlsx")
def admin_caseload_xlsx(request):
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    mentor_filter = request.query.get("mentor_id", ["all"])[0]
    conn = db.get_conn()
    try:
        mid = int(mentor_filter) if mentor_filter != "all" else None
        year, y_from, y_to, _ = chosen_year(request, conn, user["establishment_id"])
        t_from, t_to, range_label, _terms = chosen_range(request, conn, user["establishment_id"])
        rows = _caseload_rows(conn, mentor_id=mid, establishment_id=user["establishment_id"],
                               show_mentor=True, year_from=y_from, year_to=y_to,
                               term_from=t_from, term_to=t_to)
    finally:
        conn.close()
    path = pdfgen.caseload_report_xlsx(rows, True,
                                       f"caseload_admin_{user['establishment_id']}",
                                       period=period_label(year, range_label))
    with open(path, "rb") as f:
        data = f.read()
    return Response(
        data,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=[("Content-Disposition", 'attachment; filename="mentoring-list.xlsx"')],
    )


# The whole-establishment report is retired. Its rows were the mentoring list
# with a session-by-session breakdown nobody asked for, and its pupil dropdown
# was the pupil report under another name. Both survive; this did not. Kept as a
# redirect so a bookmark or an emailed link still lands somewhere useful.

@router.get("/admin/reports/full")
def admin_full_report_form(request):
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    pupil_filter = request.query.get("pupil_id", ["all"])[0]
    if pupil_filter != "all":
        return redirect(f"/admin/reports/pupils?pupil_id={pupil_filter}")
    return redirect("/admin/reports/caseload")


@router.get("/admin/reports/full/pdf")
def admin_full_report_pdf(request):
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    return redirect("/admin/reports/caseload")


# --------------------------------------------------------------- phil staff --

@router.get("/staff")
def staff_home(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        active_estabs = conn.execute("SELECT count(*) FROM establishments WHERE type='school' AND status='active'").fetchone()[0]
        individual_mentors = conn.execute("SELECT count(*) FROM establishments WHERE type='individual' AND status='active'").fetchone()[0]
        open_support = conn.execute("SELECT count(*) FROM support_requests WHERE status='open'").fetchone()[0]
        pending_requests = conn.execute("SELECT count(*) FROM course_requests WHERE status='open'").fetchone()[0]
        notes = conn.execute(
            "SELECT * FROM notifications WHERE recipient='phil_staff' AND status='unread' ORDER BY sent_at DESC LIMIT 10"
        ).fetchall()
        suspended_count = conn.execute("SELECT count(*) FROM establishments WHERE status='suspended'").fetchone()[0]
    finally:
        conn.close()
    return render("staff_home.html", user=user, active_estabs=active_estabs,
                  individual_mentors=individual_mentors, open_support=open_support,
                  pending_requests=pending_requests, notes=notes, suspended_count=suspended_count,
                  flash=flash_from_query(request))


@router.get("/staff/establishments")
def staff_establishments(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        # There is no scheduler on this host, so the retention check runs when
        # staff open the console. A cron job would be better; this at least means
        # nobody has to remember to look.
        check_retention_due(conn)
        # The latest subscription per school, for the plan and its dates. Same
        # choice the billing page makes: renewal_date first, pilot_ends_at for
        # a pilot.
        rows = conn.execute(
            """SELECT e.*, s.plan_type, s.renewal_date, s.pilot_ends_at
               FROM establishments e
               LEFT JOIN subscriptions s ON s.id = (
                   SELECT id FROM subscriptions WHERE establishment_id = e.id
                   ORDER BY id DESC LIMIT 1)
               WHERE e.type='school' ORDER BY e.name""").fetchall()
        due = {e["id"]: e for e in establishments_due_deletion(conn)}
        today = datetime.date.today()
        listed = []
        for r in rows:
            row = dict(r)
            derived = False
            if row.get("plan_type") == "pilot" and row.get("pilot_ends_at"):
                renewal = row["pilot_ends_at"][:10]
            elif row.get("renewal_date"):
                renewal = row["renewal_date"][:10]
            else:
                # A school created through signup has no renewal date recorded,
                # so the anniversary is the best available answer. Marked as an
                # estimate in the table rather than shown as though it were set.
                try:
                    start = datetime.date.fromisoformat((row.get("created_at") or "")[:10])
                except ValueError:
                    start = None
                if start is None:
                    renewal = None
                else:
                    try:
                        renewal = start.replace(year=start.year + 1).isoformat()
                    except ValueError:
                        # 29 February has no anniversary in a common year.
                        renewal = (start + datetime.timedelta(days=365)).isoformat()
                    derived = True
            row["renewal"] = renewal
            row["renewal_derived"] = derived
            row["renewal_days"] = ((datetime.date.fromisoformat(renewal) - today).days
                                   if renewal else None)
            listed.append(row)
        rows = listed
    finally:
        conn.close()
    return render("staff_establishments.html", user=user, establishments=rows,
                  due_deletion=due, retention_days=RETENTION_DAYS,
                  flash=flash_from_query(request))


@router.get("/staff/establishments/new")
def staff_new_establishment_form(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    return render("staff_establishment_new.html", user=user, flash=flash_from_query(request))


@router.post("/staff/establishments/new")
def staff_new_establishment_submit(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    name = request.field("establishment_name", "").strip()
    urn = clean_urn(request.field("dfe_urn", ""))
    plan_type = request.field("plan_type", "pilot")
    admin_name = request.field("admin_name", "").strip()
    admin_email = request.field("admin_email", "").strip().lower()
    admin_password = unknowable_password()

    if not (name and admin_name and admin_email):
        return with_flash("/staff/establishments/new",
                           "An establishment name, and a name and email for the first "
                           "admin, are all needed.", "error")

    conn = db.get_conn()
    try:
        if conn.execute("SELECT id FROM users WHERE email=?", (admin_email,)).fetchone():
            return with_flash("/staff/establishments/new", "That admin email is already registered.", "error")
        now = db.now()
        cur = conn.execute("INSERT INTO establishments (type, name, dfe_urn, status, created_at) VALUES (?,?,?,?,?)",
                            ("school", name, urn, "active", now))
        establishment_id = cur.lastrowid
        if plan_type == "pilot":
            pilot_ends = (datetime.datetime.utcnow() + datetime.timedelta(days=PILOT_DAYS)).isoformat()
            conn.execute(
                """INSERT INTO subscriptions (establishment_id, plan_type, included_seats, pupil_cap,
                   status, payment_method, pilot_ends_at, created_at) VALUES (?,?,?,?,?,?,?,?)""",
                (establishment_id, "pilot", 3, 10, "active", "none", pilot_ends, now))
        else:
            conn.execute(
                """INSERT INTO subscriptions (establishment_id, plan_type, included_seats, pupil_cap,
                   status, payment_method, created_at) VALUES (?,?,?,?,?,?,?)""",
                (establishment_id, "school", 15, None, "active", request.field("payment_method", "invoice"), now))
        new_admin_id = authlib.create_user(conn, establishment_id, "admin", admin_name,
                                           admin_email, admin_password)
        # An invitation rather than the password we just typed: an emailed
        # password is permanent, forwardable, and known to whoever typed it.
        invite_sent = invite_new_user(conn, new_admin_id, admin_name, admin_email,
                                      name, role="admin")
        db.log_action(conn, user["id"], "establishment_created", "establishment", establishment_id,
                       f"Created {name} on behalf of the school ({plan_type})")
        conn.commit()
    finally:
        conn.close()
    detail = (f"{name} has been created and {admin_email} has been sent a link to set "
              "their password." if invite_sent else
              f"{name} has been created, but the invitation email could not be sent to "
              f"{admin_email}. Ask them to use 'Forgotten your password' on the sign-in page.")
    return render_done(user, "Establishment added", detail, "/staff/establishments", back_label="Back to establishments")


@router.get("/staff/establishments/<establishment_id>")
def staff_establishment_detail(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        estab = conn.execute("SELECT * FROM establishments WHERE id=?", (request.params["establishment_id"],)).fetchone()
        sub = conn.execute("SELECT * FROM subscriptions WHERE establishment_id=? ORDER BY id DESC LIMIT 1",
                            (request.params["establishment_id"],)).fetchone()
        admin = conn.execute("SELECT * FROM users WHERE establishment_id=? AND role='admin' LIMIT 1",
                              (request.params["establishment_id"],)).fetchone()
        used = seats_used(conn, request.params["establishment_id"])
        # Everyone at the school who can sign in, with whether two-factor is on.
        # Phil staff need this to let a sole admin back in after a lost phone:
        # there is nobody above them at their own school to do it.
        authlib.init_twofa_tables(conn)
        with_twofa = {r["user_id"] for r in conn.execute(
            "SELECT user_id FROM user_twofa WHERE confirmed_at IS NOT NULL").fetchall()}
        staff_rows = [dict(r, twofa=r["id"] in with_twofa) for r in conn.execute(
            """SELECT id, name, email, role FROM users
               WHERE establishment_id=? AND role IN ('admin','mentor') AND status='active'
               ORDER BY role, name""", (request.params["establishment_id"],)).fetchall()]
        pupil_count = conn.execute("SELECT count(*) FROM pupils WHERE establishment_id=? AND status='active'",
                                    (request.params["establishment_id"],)).fetchone()[0]
    finally:
        conn.close()
    if not estab:
        return Response("Not found", status="404 Not Found")
    conn2 = db.get_conn()
    try:
        due = {e["id"]: e for e in establishments_due_deletion(conn2)}
    finally:
        conn2.close()
    return render("staff_establishment_detail.html", user=user, estab=estab, sub=sub, admin=admin, used=used,
                  staff=staff_rows,
                  limit=seat_limit(sub) if sub else 0, pupil_count=pupil_count,
                  due_deletion=due.get(estab["id"]), retention_days=RETENTION_DAYS,
                  flash=flash_from_query(request))


RETENTION_DAYS = 90


def establishments_due_deletion(conn):
    """Schools whose data is past the retention period promised in the DPA.

    Counted from the day the subscription ended or was cancelled. Returns the
    rows plus how many days overdue, so the notice can say how late it is rather
    than just that it is due."""
    cutoff = (datetime.date.today() - datetime.timedelta(days=RETENTION_DAYS)).isoformat()
    rows = conn.execute(
        """SELECT e.id, e.name, e.status, s.status AS sub_status,
                  s.renewal_date, s.pilot_ends_at,
                  (SELECT COUNT(*) FROM pupils WHERE establishment_id = e.id) AS pupils
           FROM establishments e
           LEFT JOIN subscriptions s ON s.id =
                (SELECT id FROM subscriptions WHERE establishment_id = e.id
                 ORDER BY id DESC LIMIT 1)
           WHERE e.status != 'deleted'""").fetchall()
    due = []
    for r in rows:
        # A live subscription is never due. Only expired or cancelled ones.
        if r["sub_status"] not in ("expired", "cancelled") and r["status"] != "closed":
            continue
        ended = r["renewal_date"] or r["pilot_ends_at"]
        if not ended or ended > cutoff:
            continue
        days = (datetime.date.today() - datetime.date.fromisoformat(ended)).days
        due.append(dict(r, ended=ended, days_since=days,
                        overdue_by=days - RETENTION_DAYS))
    return due


def _raise_once(conn, kind, estab_id, key, body):
    """Raises a notice unless an identical unread one already exists.

    Keyed on the notice type plus the thing it is about, so a daily check does
    not produce a daily copy of the same warning. Phil staff reading the same
    sentence seven mornings running stop reading it."""
    already = conn.execute(
        """SELECT 1 FROM notifications
           WHERE type=? AND status='unread' AND payload LIKE ?""",
        (kind, f"%[{key}]%")).fetchone()
    if already:
        return 0
    conn.execute(
        """INSERT INTO notifications (type, recipient, establishment_id, payload, status, sent_at)
           VALUES (?,?,?,?,?,?)""",
        (kind, "phil_staff", estab_id, f"[{key}] {body}", "unread", db.now()))
    return 1


def notify_safeguarding(conn, establishment_id, pupil_name, mentor_name, where, note):
    """Tell the establishment's admins that a safeguarding concern was recorded.

    The flag was being saved on the record and nowhere else, so unless an admin
    happened to open that session nobody was told. This puts it on the
    notifications page, where a DSL is looking.

    The note itself is not copied into the payload: notifications are a
    signpost, and the detail stays on the record behind the school's own access
    controls.
    """
    if not establishment_id:
        return 0
    detail = "A note was recorded." if note else "No note was added."
    conn.execute(
        """INSERT INTO notifications (type, recipient, establishment_id, payload, status, sent_at)
           VALUES (?,?,?,?,?,?)""",
        ("safeguarding", "admin", establishment_id,
         f"Safeguarding concern flagged for {pupil_name} by {mentor_name}, in {where}. "
         f"{detail} Open the record for the detail.",
         "unread", db.now()))
    return 1


def check_pilots_ending(conn, days=3):
    """Pilots about to expire.

    A pilot quietly running out is the moment a school either buys or drifts
    away, and it is the one date in the system nobody is watching."""
    today = datetime.date.today()
    horizon = (today + datetime.timedelta(days=days)).isoformat()
    rows = conn.execute(
        """SELECT e.id, e.name, s.pilot_ends_at,
                  (SELECT COUNT(*) FROM pupils WHERE establishment_id=e.id) AS pupils,
                  (SELECT COUNT(*) FROM users WHERE establishment_id=e.id AND role='mentor') AS mentors
           FROM establishments e
           JOIN subscriptions s ON s.id =
                (SELECT id FROM subscriptions WHERE establishment_id=e.id ORDER BY id DESC LIMIT 1)
           WHERE s.plan_type='pilot' AND s.status='active'
             AND s.pilot_ends_at IS NOT NULL
             AND s.pilot_ends_at <= ? AND s.pilot_ends_at >= ?""",
        (horizon, today.isoformat())).fetchall()
    raised = 0
    for r in rows:
        left = (datetime.date.fromisoformat(r["pilot_ends_at"][:10]) - today).days
        when = "today" if left == 0 else f"in {left} day{'' if left == 1 else 's'}"
        raised += _raise_once(
            conn, "pilot_ending", r["id"], f"pilot-{r['id']}-{r['pilot_ends_at'][:10]}",
            f"{r['name']}'s pilot ends {when} ({r['pilot_ends_at'][:10]}). "
            f"{r['mentors']} mentor(s), {r['pupils']} pupil(s) enrolled. "
            "Worth a conversation before it lapses.")
    return raised


def check_overdue_invoices(conn):
    """Invoices past their due date and not paid."""
    today = datetime.date.today().isoformat()
    rows = conn.execute(
        """SELECT i.id, i.amount, i.due_date, i.purchase_order_ref, e.id AS estab_id, e.name
           FROM invoices i
           JOIN subscriptions s ON s.id = i.subscription_id
           JOIN establishments e ON e.id = s.establishment_id
           WHERE i.status IN ('sent','overdue') AND i.due_date IS NOT NULL
             AND i.due_date < ?""", (today,)).fetchall()
    raised = 0
    for r in rows:
        days = (datetime.date.today() - datetime.date.fromisoformat(r["due_date"][:10])).days
        po = f" PO {r['purchase_order_ref']}." if r["purchase_order_ref"] else ""
        raised += _raise_once(
            conn, "invoice_overdue", r["estab_id"], f"invoice-{r['id']}",
            f"{r['name']}: invoice for \u00a3{r['amount']:.2f} was due {r['due_date'][:10]}, "
            f"{days} day(s) ago.{po}")
    return raised


def check_stale_support(conn, days=2):
    """Support requests nobody has answered.

    A school waiting on a reply is forming a view of whether Phil is worth
    renewing, and the clock starts the moment they write."""
    cutoff = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    rows = conn.execute(
        """SELECT r.id, r.subject, r.created_at, e.id AS estab_id, e.name
           FROM support_requests r
           LEFT JOIN establishments e ON e.id = r.establishment_id
           WHERE r.status='open' AND r.created_at < ?""", (cutoff,)).fetchall()
    raised = 0
    for r in rows:
        waited = (datetime.date.today()
                  - datetime.date.fromisoformat(r["created_at"][:10])).days
        raised += _raise_once(
            conn, "support_stale", r["estab_id"], f"support-{r['id']}",
            f"Support request from {r['name'] or 'an individual account'} has been open "
            f"{waited} day(s): \u201c{(r['subject'] or '')[:60]}\u201d")
    return raised


def check_pending_parent_access(conn, days=3):
    """Parent access requests left unresolved.

    The school approves these, not Phil, so this is a nudge to nudge them: a
    parent is waiting and has no way to chase it themselves."""
    cutoff = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    rows = conn.execute(
        """SELECT r.id, r.created_at, e.id AS estab_id, e.name
           FROM parent_access_requests r
           JOIN establishments e ON e.id = r.establishment_id
           WHERE r.status='pending' AND r.created_at < ?""", (cutoff,)).fetchall()
    raised = 0
    for r in rows:
        waited = (datetime.date.today()
                  - datetime.date.fromisoformat(r["created_at"][:10])).days
        raised += _raise_once(
            conn, "parent_access_pending", r["estab_id"], f"paccess-{r['id']}",
            f"{r['name']}: a parent access request has been pending {waited} day(s). "
            "The school approves these, so they may need reminding.")
    return raised


def check_stalled_courses(conn, days=30):
    """Courses that started and then stopped.

    This one is not really about churn. A pupil who began a bereavement or
    exploitation course and stopped halfway is worth someone asking about, and
    nobody currently would."""
    cutoff = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    rows = conn.execute(
        """SELECT en.id, en.current_week, p.forename, p.surname, c.title,
                  e.id AS estab_id, e.name AS estab, u.name AS mentor,
                  COALESCE(MAX(r.date), en.start_date) AS last_activity
           FROM enrolments en
           JOIN pupils p ON p.id = en.pupil_id
           JOIN establishments e ON e.id = p.establishment_id
           JOIN courses c ON c.id = en.course_id
           JOIN users u ON u.id = en.mentor_id
           LEFT JOIN session_records r ON r.enrolment_id = en.id
           WHERE en.status='active'
           GROUP BY en.id
           HAVING last_activity < ?""", (cutoff,)).fetchall()
    raised = 0
    for r in rows:
        since = (datetime.date.today()
                 - datetime.date.fromisoformat(r["last_activity"][:10])).days
        raised += _raise_once(
            conn, "course_stalled", r["estab_id"], f"stalled-{r['id']}-{r['last_activity'][:10]}",
            f"{r['estab']}: {r['forename']} {r['surname']} is {r['current_week']} session(s) into "
            f"{r['title']} with {r['mentor']}, and nothing has been recorded for {since} days.")
    return raised


def run_daily_checks(conn):
    """Every scheduled check, run in one pass.

    Each is wrapped so that one failing query cannot stop the others: a broken
    invoice check should not silence a stalled safeguarding course."""
    results = {}
    for name, fn in (("retention", check_retention_due),
                     ("pilots ending", check_pilots_ending),
                     ("overdue invoices", check_overdue_invoices),
                     ("stale support", check_stale_support),
                     ("parent access", check_pending_parent_access),
                     ("stalled courses", check_stalled_courses)):
        try:
            results[name] = fn(conn)
        except Exception as e:  # noqa: BLE001
            results[name] = f"failed: {type(e).__name__}"
    conn.commit()
    return results


def check_retention_due(conn):
    """Raises one notice per school whose data is due for deletion.

    Deliberately a notice and not an automatic deletion: a subscription can lapse
    over a summer holiday because an invoice sat unpaid, and pupil records should
    not be destroyed by a billing hiccup with nobody looking. The notice removes
    the excuse of forgetting; a person still decides."""
    raised = 0
    for e in establishments_due_deletion(conn):
        already = conn.execute(
            """SELECT 1 FROM notifications
               WHERE type='retention_due' AND establishment_id=? AND status='unread'""",
            (e["id"],)).fetchone()
        if already:
            continue
        conn.execute(
            """INSERT INTO notifications (type, recipient, establishment_id, payload, status, sent_at)
               VALUES (?,?,?,?,?,?)""",
            ("retention_due", "phil_staff", e["id"],
             f"{e['name']} ended {e['ended']} — {e['days_since']} days ago. "
             f"Its data is {e['overdue_by']} day(s) past the {RETENTION_DAYS}-day "
             f"retention period and should be deleted. {e['pupils']} pupil record(s) held.",
             "unread", db.now()))
        raised += 1
    if raised:
        conn.commit()
    return raised


@router.get("/staff/establishments/<establishment_id>/staff/new")
def staff_new_user_form(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        estab = conn.execute("SELECT * FROM establishments WHERE id=?",
                             (request.params["establishment_id"],)).fetchone()
        if not estab:
            return Response("Not found", status="404 Not Found")
        sub = conn.execute(
            "SELECT * FROM subscriptions WHERE establishment_id=? ORDER BY id DESC LIMIT 1",
            (estab["id"],)).fetchone()
        used = seats_used(conn, estab["id"])
    finally:
        conn.close()
    return render("staff_user_new.html", user=user, estab=estab, used=used,
                  limit=seat_limit(sub) if sub else 0,
                  flash=flash_from_query(request))


@router.post("/staff/establishments/<establishment_id>/staff/new")
def staff_new_user_submit(request):
    """Adds a mentor or admin to a school, the way the school's own admin would.

    Deliberately the same creation and invitation as /admin/mentors/new: the
    person sets their own password from the emailed link, so nobody at Phil
    ever knows it. Two differences. The role is chosen rather than fixed by the
    route, because staff use this for both. And the seat limit warns instead of
    blocking: the admin flow stops and raises a seat request to Phil, which is
    circular when it is Phil doing the adding.
    """
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    eid = request.params["establishment_id"]
    back = "/staff/establishments/%s/staff/new" % eid
    # Two name fields, as on the admin's own form and the pupil form.
    forename = request.field("forename", "").strip()
    surname = request.field("surname", "").strip()
    name = " ".join(part for part in (forename, surname) if part) or request.field("name", "").strip()
    email = request.field("email", "").strip().lower()
    role = request.field("role", "mentor").strip()
    if role not in ("mentor", "admin"):
        role = "mentor"
    # No typed password: they set their own from the invitation.
    password = unknowable_password()

    if not name or not email:
        return with_flash(back, "A name and an email address are both needed.", "error")
    if not looks_like_email(email):
        return with_flash(back, f"\u201c{email}\u201d isn't an email address. They sign in with "
                                "their email, so it has to be one they can receive at.", "error")

    conn = db.get_conn()
    try:
        estab = conn.execute("SELECT * FROM establishments WHERE id=?", (eid,)).fetchone()
        if not estab:
            return Response("Not found", status="404 Not Found")
        existing = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
        if existing:
            return with_flash(back, "That email is already registered.", "error")

        sub = conn.execute(
            "SELECT * FROM subscriptions WHERE establishment_id=? ORDER BY id DESC LIMIT 1",
            (estab["id"],)).fetchone()
        used = seats_used(conn, estab["id"])
        limit = seat_limit(sub) if sub else 0

        new_user_id = authlib.create_user(conn, estab["id"], role, name, email, password)
        invite_sent = invite_new_user(conn, new_user_id, name, email, estab["name"], role=role)
        db.log_action(conn, user["id"], "user_added_by_staff", "user", new_user_id,
                      f"{name} added to {estab['name']} as {role} by Phil staff")
        conn.commit()
        estab_name = estab["name"]
    finally:
        conn.close()

    article = "an" if role == "admin" else "a"
    detail = (f"{name} has been added to {estab_name} as {article} {role}, and sent a link "
              "to set their own password."
              if invite_sent else
              f"{name} was added to {estab_name}, but the invitation email could not be sent "
              f"to {email}. Ask them to use \u2018Forgotten your password\u2019 on the sign-in page.")
    if limit and used + 1 > limit:
        detail += (f" This takes {estab_name} to {used + 1} of {limit} seats, which is over "
                   "their limit \u2014 worth a conversation about extra seats.")
    return render_done(user, "Staff member added", detail,
                       "/staff/establishments/%s" % eid,
                       back_label="Back to the establishment")


@router.post("/staff/establishments/<establishment_id>/delete")
def staff_delete_establishment(request):
    """Deletes every record belonging to one establishment.

    Phil staff only, and the school's name must be typed to confirm — this
    removes pupil records permanently and there is no undo. Invoices are kept:
    HMRC requires six years and they hold billing details, not pupil data."""
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    eid = request.params["establishment_id"]
    conn = db.get_conn()
    try:
        estab = conn.execute("SELECT * FROM establishments WHERE id=?", (eid,)).fetchone()
        if not estab:
            return Response("Not found", status="404 Not Found")
        typed = request.field("confirm_name", "").strip()
        if typed != estab["name"]:
            return with_flash(f"/staff/establishments/{eid}",
                              "The name didn't match, so nothing was deleted.", "error")

        counts = delete_establishment_data(conn, eid)
        db.log_action(conn, user["id"], "establishment_deleted", "establishment", eid,
                      f"{estab['name']}: {counts} records")
        conn.commit()
    finally:
        conn.close()
    return with_flash("/staff/establishments",
                      f"{estab['name']} deleted. {counts} record(s) removed. "
                      "Confirm to the school in writing.", "ok")


def delete_establishment_data(conn, eid):
    """Removes an establishment and everything belonging to it.

    Children before parents. Mirrors delete_establishment.py in the repo root,
    which does the same job from the command line."""
    ENROL = """SELECT e.id FROM enrolments e JOIN pupils p ON p.id = e.pupil_id
               WHERE p.establishment_id = ?"""
    total = 0

    def run(sql, params=(eid,)):
        nonlocal total
        cur = conn.execute(sql, params)
        total += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    for table in ("session_records", "resource_entries", "completion_reflections",
                  "certificates", "session_schedule", "session_drafts"):
        run(f"DELETE FROM {table} WHERE enrolment_id IN ({ENROL})")
    run(f"DELETE FROM enrolments WHERE id IN ({ENROL})")
    run("""DELETE FROM pupil_parent_links WHERE pupil_id IN
           (SELECT id FROM pupils WHERE establishment_id = ?)""")
    run("DELETE FROM parent_access_requests WHERE establishment_id = ?")
    run("DELETE FROM pupils WHERE establishment_id = ?")
    run("DELETE FROM support_requests WHERE establishment_id = ?")
    run("DELETE FROM course_requests WHERE establishment_id = ?")
    run("DELETE FROM notifications WHERE establishment_id = ?")
    run("DELETE FROM seat_alerts WHERE establishment_id = ?")
    run("""DELETE FROM sessions WHERE user_id IN
           (SELECT id FROM users WHERE establishment_id = ?)""")
    # audit_log.actor_user_id points at users, so the log blocks the delete.
    # The column is nullable and the entries are the school's own history, so
    # they are detached rather than destroyed: who is cleared, what and when
    # stay. Outside run(), because nothing here is removed.
    conn.execute(
        """UPDATE audit_log
              SET actor_user_id = NULL,
                  detail = COALESCE(detail || ' | ', '')
                           || 'actor removed with establishment ' || ?
            WHERE actor_user_id IN (SELECT id FROM users WHERE establishment_id = ?)""",
        (eid, eid))
    run("DELETE FROM users WHERE establishment_id = ?")
    run("DELETE FROM subscriptions WHERE establishment_id = ?")
    run("DELETE FROM establishments WHERE id = ?")
    return total


@router.post("/admin/establishment/urn")
def update_establishment_urn(request):
    """Lets an admin correct their own school's URN.

    Without this a typed digit is a support request, and the URN is the thing
    telling two same-named schools apart — so a wrong one is worse than none.
    """
    user, err = require(request, roles=["admin", "phil_staff"])
    if err:
        return err
    urn = clean_urn(request.field("dfe_urn", ""))
    if not urn:
        return with_flash("/admin", "That is not a valid DfE identifier. " + URN_HELP, "error")
    conn = db.get_conn()
    try:
        clash = conn.execute(
            """SELECT name FROM establishments
               WHERE dfe_urn=? AND id!=? AND status='active'""",
            (urn, user["establishment_id"])).fetchone()
        if clash:
            return with_flash("/admin",
                "%s is already registered with that URN. Email hello@phileducation.co.uk "
                "if that is not right." % clash["name"], "error")
        conn.execute("UPDATE establishments SET dfe_urn=? WHERE id=?",
                     (urn, user["establishment_id"]))
        db.log_action(conn, user["id"], "urn_updated", "establishment",
                      user["establishment_id"], detail=urn)
        conn.commit()
    finally:
        conn.close()
    return with_flash("/admin", "DfE URN saved.", "ok")


@router.post("/staff/establishments/<establishment_id>/suspend")
def staff_suspend_establishment(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    eid = request.params["establishment_id"]
    conn = db.get_conn()
    try:
        estab = conn.execute("SELECT name FROM establishments WHERE id=?", (eid,)).fetchone()
        conn.execute("UPDATE establishments SET status='suspended' WHERE id=?", (eid,))
        db.log_action(conn, user["id"], "establishment_suspended", "establishment", eid,
                       request.field("reason", "") or "No reason given")
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Establishment suspended", f"{estab['name']} has lost access immediately.", f"/staff/establishments/{eid}", back_label="Back to establishment")


@router.post("/staff/establishments/<establishment_id>/reactivate")
def staff_reactivate_establishment(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    eid = request.params["establishment_id"]
    conn = db.get_conn()
    try:
        estab = conn.execute("SELECT name FROM establishments WHERE id=?", (eid,)).fetchone()
        conn.execute("UPDATE establishments SET status='active' WHERE id=?", (eid,))
        db.log_action(conn, user["id"], "establishment_reactivated", "establishment", eid, None)
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Establishment reactivated", f"{estab['name']} is active again.", f"/staff/establishments/{eid}", back_label="Back to establishment")


@router.get("/staff/mentors")
def staff_individual_mentors(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        rows = conn.execute(
            """SELECT establishments.*, users.name as mentor_name, users.email as mentor_email, users.id as user_id
               FROM establishments JOIN users ON users.establishment_id = establishments.id AND users.role='mentor'
               WHERE establishments.type='individual' ORDER BY users.name"""
        ).fetchall()
    finally:
        conn.close()
    return render("staff_mentors.html", user=user, mentors=rows, flash=flash_from_query(request))


@router.post("/staff/mentors/<establishment_id>/suspend")
def staff_suspend_mentor(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    eid = request.params["establishment_id"]
    conn = db.get_conn()
    try:
        conn.execute("UPDATE establishments SET status='suspended' WHERE id=?", (eid,))
        db.log_action(conn, user["id"], "individual_mentor_suspended", "establishment", eid, None)
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Mentor suspended", "This individual mentor account has lost access.", "/staff/mentors", back_label="Back to mentors")


@router.post("/staff/mentors/<establishment_id>/reactivate")
def staff_reactivate_mentor(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    eid = request.params["establishment_id"]
    conn = db.get_conn()
    try:
        conn.execute("UPDATE establishments SET status='active' WHERE id=?", (eid,))
        db.log_action(conn, user["id"], "individual_mentor_reactivated", "establishment", eid, None)
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Mentor reactivated", "This individual mentor account is active again.", "/staff/mentors", back_label="Back to mentors")


@router.get("/staff/suspended")
def staff_suspended_accounts(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        suspended_estabs = conn.execute(
            "SELECT * FROM establishments WHERE type='school' AND status='suspended' ORDER BY name"
        ).fetchall()
        suspended_mentors = conn.execute(
            """SELECT establishments.*, users.name as mentor_name, users.email as mentor_email
               FROM establishments JOIN users ON users.establishment_id = establishments.id AND users.role='mentor'
               WHERE establishments.type='individual' AND establishments.status='suspended' ORDER BY users.name"""
        ).fetchall()
        suspend_times = {}
        for row in conn.execute(
            """SELECT target_id, MAX(created_at) as at FROM audit_log
               WHERE action IN ('establishment_suspended','individual_mentor_suspended')
               GROUP BY target_id"""
        ).fetchall():
            suspend_times[row["target_id"]] = row["at"]
    finally:
        conn.close()
    suspend_labels = {tid: days_ago_label(ts) for tid, ts in suspend_times.items()}
    return render("staff_suspended.html", user=user, suspended_estabs=suspended_estabs,
                  suspended_mentors=suspended_mentors, suspend_labels=suspend_labels,
                  flash=flash_from_query(request))


@router.get("/staff/help")
def staff_help(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    return render("staff_help.html", user=user, flash=flash_from_query(request))


@router.get("/staff/course-requests")
def staff_course_requests(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        rows = conn.execute(
            """SELECT course_requests.*, establishments.name as establishment_name, users.name as requester_name
               FROM course_requests
               JOIN establishments ON establishments.id = course_requests.establishment_id
               JOIN users ON users.id = course_requests.requested_by
               ORDER BY (course_requests.status='open') DESC, course_requests.created_at DESC"""
        ).fetchall()
    finally:
        conn.close()
    return render("staff_course_requests.html", user=user, requests=rows, flash=flash_from_query(request))


@router.post("/staff/course-requests/<request_id>/status")
def staff_course_request_status(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    rid = request.params["request_id"]
    new_status = request.field("status", "in_progress")
    conn = db.get_conn()
    try:
        conn.execute("UPDATE course_requests SET status=?, updated_at=? WHERE id=?", (new_status, db.now(), rid))
        db.log_action(conn, user["id"], "course_request_updated", "course_request", rid, f"status -> {new_status}")
        conn.commit()
    finally:
        conn.close()
    return with_flash("/staff/course-requests", "Updated.", "ok")


@router.get("/admin/course-requests/new")
def new_course_request_form(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    return render("course_request_new.html", user=user, flash=flash_from_query(request))


@router.post("/admin/course-requests/new")
def new_course_request_submit(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    topic = request.field("topic", "").strip()
    if not topic:
        return with_flash("/admin/course-requests/new", "Please describe the course topic.", "error")
    conn = db.get_conn()
    try:
        conn.execute(
            """INSERT INTO course_requests (establishment_id, requested_by, topic, note, status, created_at)
               VALUES (?,?,?,?,?,?)""",
            (user["establishment_id"], user["id"], topic, request.field("note", ""), "open", db.now()),
        )
        conn.commit()
    finally:
        conn.close()
    return render_done(user, "Request sent", "The Phil team will review your course request.", "/admin", back_label="Continue")


@router.get("/support/new")
def new_support_request_form(request):
    user, err = require(request, roles=["admin", "mentor", "parent_carer"])
    if err:
        return err
    return render("support_new.html", user=user, flash=flash_from_query(request))


@router.post("/support/new")
def new_support_request_submit(request):
    user, err = require(request, roles=["admin", "mentor", "parent_carer"])
    if err:
        return err
    subject = request.field("subject", "").strip()
    message = request.field("message", "").strip()
    if not subject or not message:
        return with_flash("/support/new", "Subject and message are both required.", "error")
    conn = db.get_conn()
    try:
        conn.execute(
            """INSERT INTO support_requests (establishment_id, requester_user_id, subject, message,
               status, created_at) VALUES (?,?,?,?,?,?)""",
            (user["establishment_id"], user["id"], subject, message, "open", db.now()),
        )
        conn.commit()
    finally:
        conn.close()
    dest = {"admin": "/admin", "mentor": "/mentor", "parent_carer": "/parent"}.get(user["role"], "/mentor")
    return with_flash(dest, "Support request sent. The Phil team will follow up.", "ok")


@router.get("/staff/support")
def staff_support_inbox(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        rows = conn.execute(
            """SELECT support_requests.*, establishments.name as establishment_name, users.name as requester_name
               FROM support_requests
               LEFT JOIN establishments ON establishments.id = support_requests.establishment_id
               JOIN users ON users.id = support_requests.requester_user_id
               ORDER BY (support_requests.status='open') DESC, support_requests.created_at DESC"""
        ).fetchall()
    finally:
        conn.close()
    return render("staff_support.html", user=user, requests=rows, flash=flash_from_query(request))


@router.get("/staff/support/<request_id>")
def staff_support_detail(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        ticket = conn.execute(
            """SELECT support_requests.*, establishments.name as establishment_name, users.name as requester_name
               FROM support_requests
               LEFT JOIN establishments ON establishments.id = support_requests.establishment_id
               JOIN users ON users.id = support_requests.requester_user_id
               WHERE support_requests.id=?""",
            (request.params["request_id"],),
        ).fetchone()
        pupil = None
        if ticket and ticket["pupil_id"]:
            pupil = conn.execute("SELECT * FROM pupils WHERE id=?", (ticket["pupil_id"],)).fetchone()
            db.log_action(conn, user["id"], "safeguarding_scoped_access", "pupil", ticket["pupil_id"],
                           f"Viewed via support ticket #{ticket['id']}")
            conn.commit()
    finally:
        conn.close()
    if not ticket:
        return Response("Not found", status="404 Not Found")
    return render("staff_support_detail.html", user=user, ticket=ticket, pupil=pupil, flash=flash_from_query(request))


@router.post("/staff/support/<request_id>/resolve")
def staff_support_resolve(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    rid = request.params["request_id"]
    conn = db.get_conn()
    try:
        conn.execute("UPDATE support_requests SET status='resolved', response=?, resolved_at=? WHERE id=?",
                      (request.field("response", ""), db.now(), rid))
        db.log_action(conn, user["id"], "support_resolved", "support_request", rid, None)
        conn.commit()
    finally:
        conn.close()
    return with_flash("/staff/support", "Ticket resolved.", "ok")


@router.get("/staff/billing")
def staff_billing(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        subs = conn.execute(
            """SELECT subscriptions.*, establishments.name as establishment_name, establishments.type as establishment_type
               FROM subscriptions JOIN establishments ON establishments.id = subscriptions.establishment_id
               WHERE subscriptions.id IN (SELECT max(id) FROM subscriptions GROUP BY establishment_id)
               ORDER BY subscriptions.plan_type, establishments.name"""
        ).fetchall()
        annual_school_prices = {"school": 750}
        mrr = 0
        active_paid = 0
        pilots = []
        for s in subs:
            if s["plan_type"] == "school" and s["status"] == "active":
                mrr += 750 / 12
                active_paid += 1
            elif s["plan_type"] == "individual" and s["status"] == "active":
                mrr += 22
                active_paid += 1
            if s["plan_type"] == "pilot" and s["status"] == "active":
                pilots.append(s)
        invoices = conn.execute(
            """SELECT invoices.*, establishments.name as establishment_name
               FROM invoices JOIN subscriptions ON subscriptions.id = invoices.subscription_id
               JOIN establishments ON establishments.id = subscriptions.establishment_id
               ORDER BY invoices.created_at DESC"""
        ).fetchall()
    finally:
        conn.close()
    return render("staff_billing.html", user=user, subs=subs, mrr=round(mrr, 2), active_paid=active_paid,
                  pilots=pilots, invoices=invoices, flash=flash_from_query(request))


@router.get("/staff/team")
def staff_team(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        rows = conn.execute("SELECT * FROM users WHERE role='phil_staff' ORDER BY name").fetchall()
    finally:
        conn.close()
    return render("staff_team.html", user=user, team=rows, flash=flash_from_query(request))


@router.post("/staff/team/<member_id>/status")
def staff_team_set_status(request):
    """Suspends or reactivates a Phil staff account.

    Deliberately a status change rather than a delete: these accounts author
    courses, audit entries and seeded data, so removing the row would orphan
    records. Suspended accounts can't sign in, which is the security outcome
    that matters, and the change is reversible.

    You can't suspend yourself. Phil staff is the top of the tree, with no one
    above to undo it, so a misclick would otherwise mean database surgery to
    get back in."""
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    try:
        member_id = int(request.params.get("member_id"))
    except (TypeError, ValueError):
        return with_flash("/staff/team", "Unknown team member.", "error")
    if member_id == user["id"]:
        return with_flash("/staff/team", "You can't suspend your own account.", "error")

    conn = db.get_conn()
    try:
        member = conn.execute(
            "SELECT * FROM users WHERE id=? AND role='phil_staff'", (member_id,)
        ).fetchone()
        if not member:
            return with_flash("/staff/team", "Unknown team member.", "error")
        new_status = "active" if member["status"] != "active" else "suspended"
        if new_status == "suspended":
            others = conn.execute(
                """SELECT COUNT(*) AS n FROM users
                   WHERE role='phil_staff' AND status='active' AND id != ?""",
                (member_id,),
            ).fetchone()["n"]
            if others == 0:
                return with_flash("/staff/team",
                                  "That's the last active Phil staff account, so it can't be suspended.",
                                  "error")
        conn.execute("UPDATE users SET status=? WHERE id=?", (new_status, member_id))
        if new_status == "suspended":
            # End any sessions they already have, or suspending only stops the
            # next sign-in and leaves an open browser working.
            conn.execute("DELETE FROM sessions WHERE user_id=?", (member_id,))
        db.log_action(conn, user["id"], f"phil_staff_{new_status}", "user", member_id, member["email"])
        conn.commit()
    finally:
        conn.close()
    word = "reactivated" if new_status == "active" else "suspended"
    return with_flash("/staff/team", f"{member['name']} {word}.", "ok")


@router.get("/staff/team/new")
def staff_team_new_form(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    return render("staff_team_new.html", user=user, flash=flash_from_query(request))


@router.post("/staff/team/new")
def staff_team_new_submit(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    name = request.field("name", "").strip()
    email = request.field("email", "").strip().lower()
    password = unknowable_password()
    if not name or not email:
        return with_flash("/staff/team/new", "A name and an email address are both needed.", "error")
    conn = db.get_conn()
    try:
        if conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone():
            return with_flash("/staff/team/new", "That email is already registered.", "error")
        staff_id = authlib.create_user(conn, None, "phil_staff", name, email, password)
        # The screen already called this an invite; now it is one. A Phil staff
        # account can reach every establishment, so it is the last account whose
        # password should travel by email.
        invite_sent = invite_new_user(conn, staff_id, name, email, None, role="phil_staff")
        db.log_action(conn, user["id"], "phil_staff_invited", "user", None, email)
        conn.commit()
    finally:
        conn.close()
    detail = (f"{name} has been sent a link to set their own password."
              if invite_sent else
              f"{name} was added, but the invitation could not be sent to {email}. "
              "Ask them to use 'Forgotten your password' on the sign-in page.")
    return render_done(user, "Invite sent", detail, "/staff/team", back_label="Back to team")


@router.get("/staff/audit-log")
def staff_audit_log(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        rows = conn.execute(
            """SELECT audit_log.*, users.name as actor_name
               FROM audit_log LEFT JOIN users ON users.id = audit_log.actor_user_id
               ORDER BY audit_log.created_at DESC LIMIT 200"""
        ).fetchall()
    finally:
        conn.close()
    return render("staff_audit_log.html", user=user, rows=rows, flash=flash_from_query(request))


@router.post("/staff/notifications/<notification_id>/read")
def mark_notification_read(request):
    user, err = require(request, roles=["phil_staff", "admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        conn.execute("UPDATE notifications SET status='read' WHERE id=?", (request.params["notification_id"],))
        conn.commit()
    finally:
        conn.close()
    default_dest = "/staff" if user["role"] == "phil_staff" else "/admin"
    dest = request.field("next", "") or default_dest
    return redirect(dest)


@router.get("/notifications")
def notifications_page(request):
    user, err = require(request)
    if err:
        return err
    conn = db.get_conn()
    try:
        establishment = None
        if user["establishment_id"]:
            establishment = conn.execute(
                "SELECT * FROM establishments WHERE id=?", (user["establishment_id"],)
            ).fetchone()
        if user["role"] == "phil_staff":
            unread = conn.execute(
                "SELECT * FROM notifications WHERE recipient='phil_staff' AND status='unread' ORDER BY sent_at DESC"
            ).fetchall()
            read = conn.execute(
                "SELECT * FROM notifications WHERE recipient='phil_staff' AND status='read' ORDER BY sent_at DESC LIMIT 20"
            ).fetchall()
        else:
            unread = conn.execute(
                "SELECT * FROM notifications WHERE recipient=? AND establishment_id=? AND status='unread' ORDER BY sent_at DESC",
                (user["role"], user["establishment_id"]),
            ).fetchall()
            read = conn.execute(
                "SELECT * FROM notifications WHERE recipient=? AND establishment_id=? AND status='read' ORDER BY sent_at DESC LIMIT 20",
                (user["role"], user["establishment_id"]),
            ).fetchall()
    finally:
        conn.close()
    # No-store, as on the session form: after marking one read the browser was
    # serving the pre-POST copy from its back-forward cache, so pressing Back
    # showed the notification unread again and a mentor could not tell whether
    # it had saved.
    response = render("notifications.html", user=user, establishment=establishment,
                      unread=unread, read=read, home_url=home_for(user))
    response.headers.append(("Cache-Control", "no-store, must-revalidate"))
    return response


@router.post("/notifications/<notification_id>/read")
def mark_notification_read_own(request):
    user, err = require(request)
    if err:
        return err
    conn = db.get_conn()
    try:
        # Scoped by establishment as well as role: recipient alone would let an
        # admin clear another school's notification.
        conn.execute(
            """UPDATE notifications SET status='read'
               WHERE id=? AND recipient=? AND (establishment_id IS ? OR establishment_id=?)""",
            (request.params["notification_id"], user["role"],
             user["establishment_id"], user["establishment_id"]),
        )
        conn.commit()
    finally:
        conn.close()
    return redirect("/notifications")


@router.post("/notifications/read-all")
def mark_all_notifications_read(request):
    user, err = require(request)
    if err:
        return err
    conn = db.get_conn()
    try:
        if user["role"] == "phil_staff":
            conn.execute("UPDATE notifications SET status='read' WHERE recipient='phil_staff' AND status='unread'")
        else:
            conn.execute(
                "UPDATE notifications SET status='read' WHERE recipient=? AND establishment_id=? AND status='unread'",
                (user["role"], user["establishment_id"]),
            )
        conn.commit()
    finally:
        conn.close()
    return redirect("/notifications")


@router.post("/admin/convert-pilot")
def convert_pilot(request):
    user, err = require(request, roles=["admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        sub = conn.execute("SELECT * FROM subscriptions WHERE establishment_id=? ORDER BY id DESC LIMIT 1",
                            (user["establishment_id"],)).fetchone()
        if not sub or sub["plan_type"] != "pilot":
            return with_flash("/admin", "No active pilot to convert.", "error")
        conn.execute(
            """UPDATE subscriptions SET plan_type='school', included_seats=15, pupil_cap=NULL,
               payment_method='invoice', pilot_ends_at=NULL WHERE id=?""",
            (sub["id"],),
        )
        db.log_action(conn, user["id"], "pilot_converted", "subscription", sub["id"], None)
        conn.commit()
    finally:
        conn.close()
    return with_flash("/admin", "Converted to a paid plan. Every pupil, mentor and session record carries over unchanged.", "ok")


# -------------------------------------------------------------- card billing --

@router.get("/admin/billing/checkout")
def billing_checkout(request):
    """Starts a Stripe Checkout session for the establishment's plan and
    redirects the admin's browser to Stripe's hosted payment page. This is
    the card-payment alternative to the manual/invoice path above; both can
    coexist, an establishment isn't forced onto one or the other."""
    user, err = require(request, roles=["admin"])
    if err:
        return err
    if not billing.is_configured():
        return with_flash(
            "/admin",
            "Card payments aren't set up on this deployment yet. Pay by invoice below, "
            "or contact Phil support once Stripe is configured.",
            "error",
        )
    conn = db.get_conn()
    try:
        estab = conn.execute("SELECT * FROM establishments WHERE id=?", (user["establishment_id"],)).fetchone()
    finally:
        conn.close()
    if not estab:
        return with_flash("/admin", "Establishment not found.", "error")
    try:
        checkout_url = billing.create_checkout_session(estab["id"], estab["name"], user["email"], estab["type"])
    except RuntimeError as exc:
        return with_flash("/admin", str(exc), "error")
    return redirect(checkout_url)


@router.get("/account/billing")
def account_billing(request):
    """Billing home for an independent mentor: what they're on, what state it
    is in, and the one button that changes it.

    Establishment mentors are sent to their own home instead. Their school
    pays, so there is nothing here for them to act on and showing a price
    would only confuse."""
    user, err = require(request, roles=["mentor"])
    if err:
        return err
    conn = db.get_conn()
    try:
        estab = conn.execute(
            "SELECT * FROM establishments WHERE id=?", (user["establishment_id"],)
        ).fetchone()
        sub = conn.execute(
            """SELECT * FROM subscriptions WHERE establishment_id=?
               ORDER BY id DESC LIMIT 1""",
            (user["establishment_id"],),
        ).fetchone()
    finally:
        conn.close()
    if not estab or estab["type"] != "individual":
        return with_flash("/mentor", "Your establishment handles billing.", "ok")
    return render(
        "account_billing.html",
        user=user,
        subscription=sub,
        card_ready=billing.is_configured(),
        flash=flash_from_query(request),
    )


@router.get("/account/billing/checkout")
def individual_billing_checkout(request):
    """Starts Stripe Checkout for an independent mentor's own seat.

    Separate from /admin/billing/checkout because that one is admin-only and
    buys a school's plan. Both land in the same webhook, which resolves
    client_reference_id to an establishment either way, so an individual is
    simply an establishment of one."""
    user, err = require(request, roles=["mentor"])
    if err:
        return err
    conn = db.get_conn()
    try:
        estab = conn.execute(
            "SELECT * FROM establishments WHERE id=?", (user["establishment_id"],)
        ).fetchone()
    finally:
        conn.close()
    if not estab or estab["type"] != "individual":
        return with_flash("/mentor", "Your establishment handles billing.", "error")
    if not billing.is_configured():
        return with_flash("/account/billing",
                          "Card payments aren't set up yet. Please try again shortly.", "error")
    # Monthly unless the annual button was used. Anything unrecognised falls
    # back to monthly rather than erroring: a mangled link should not stop
    # someone paying, and monthly is the cheaper commitment of the two.
    plan = "individual_annual" if request.field("plan", "") == "annual" else "individual"
    try:
        checkout_url = billing.create_checkout_session(
            estab["id"], estab["name"], user["email"], plan)
    except RuntimeError as exc:
        return with_flash("/account/billing", str(exc), "error")
    return redirect(checkout_url)


@router.get("/account/billing/portal")
def individual_billing_portal(request):
    """Sends an independent mentor to Stripe's hosted billing portal, where
    they can cancel, change card and download invoices.

    Deliberately not rebuilt inside Phil: cancellation alone means handling
    proration and end-of-period access, and card updates mean handling failed
    payments and retries. Stripe already does all of it."""
    user, err = require(request, roles=["mentor"])
    if err:
        return err
    conn = db.get_conn()
    try:
        estab = conn.execute(
            "SELECT * FROM establishments WHERE id=?", (user["establishment_id"],)
        ).fetchone()
        sub = conn.execute(
            """SELECT * FROM subscriptions WHERE establishment_id=?
               ORDER BY id DESC LIMIT 1""",
            (user["establishment_id"],),
        ).fetchone()
    finally:
        conn.close()
    if not estab or estab["type"] != "individual":
        return with_flash("/mentor", "Your establishment handles billing.", "error")
    if not sub or not sub["stripe_customer_id"]:
        return with_flash("/account/billing",
                          "There's no card subscription on this account yet.", "error")
    try:
        portal_url = billing.create_portal_session(sub["stripe_customer_id"])
    except RuntimeError as exc:
        return with_flash("/account/billing", str(exc), "error")
    return redirect(portal_url)


@router.get("/admin/billing/portal")
def admin_billing_portal(request):
    """Sends an establishment admin to Stripe's hosted billing portal to cancel,
    change card or download invoices. Same reasoning as the individual portal:
    cancellation, proration and dunning are Stripe's job, not Phil's.

    Only useful for a card-paying establishment. Invoice-billed schools have no
    Stripe customer, so they are told to email instead of hitting an error."""
    user, err = require(request, roles=["admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        sub = conn.execute(
            """SELECT * FROM subscriptions WHERE establishment_id=?
               ORDER BY id DESC LIMIT 1""",
            (user["establishment_id"],),
        ).fetchone()
    finally:
        conn.close()
    if not sub or not sub["stripe_customer_id"]:
        return with_flash("/admin",
                          "This establishment is billed by invoice. Email hello@phileducation.co.uk to change or cancel.",
                          "error")
    try:
        portal_url = billing.create_portal_session(sub["stripe_customer_id"])
    except RuntimeError as exc:
        return with_flash("/admin", str(exc), "error")
    return redirect(portal_url)


@router.get("/billing/success")
def billing_success(request):
    user = current_user(request)
    return render("billing_result.html", user=user, outcome="success", flash=flash_from_query(request))


@router.get("/billing/cancel")
def billing_cancel(request):
    user = current_user(request)
    return render("billing_result.html", user=user, outcome="cancel", flash=flash_from_query(request))


@router.post("/webhooks/stripe")
def stripe_webhook(request):
    """Stripe calls this directly, no session cookie, no CSRF token, its
    identity comes entirely from the signature header verified below. Per
    Stripe's own guidance this always acknowledges with 200 once the
    signature checks out, even for event types Phil doesn't act on,
    otherwise Stripe interprets a non-200 as 'try again later' and retries
    for up to three days."""
    if not billing.is_configured():
        return Response("Stripe not configured", status="503 Service Unavailable")
    sig_header = request.header("Stripe-Signature")
    try:
        event = billing.verify_webhook(request.raw_body, sig_header)
    except Exception:
        return Response("Invalid signature", status="400 Bad Request")

    conn = db.get_conn()
    try:
        if billing.already_processed(conn, event["id"]):
            return Response("", status="200 OK")

        if event["type"] == "checkout.session.completed":
            session_obj = event["data"]["object"]
            metadata = stripe_field(session_obj, "metadata", {})
            estab_id = (stripe_field(session_obj, "client_reference_id")
                        or stripe_field(metadata, "establishment_id"))
            if estab_id:
                estab = conn.execute("SELECT * FROM establishments WHERE id=?", (estab_id,)).fetchone()
                sub = conn.execute(
                    "SELECT * FROM subscriptions WHERE establishment_id=? ORDER BY id DESC LIMIT 1", (estab_id,)
                ).fetchone()
                if estab and sub:
                    if estab["type"] == "school":
                        plan_type, included_seats, pupil_cap = "school", 15, None
                    else:
                        plan_type, included_seats, pupil_cap = "individual", 1, None
                    conn.execute(
                        """UPDATE subscriptions SET plan_type=?, included_seats=?, pupil_cap=?,
                           payment_method='card', stripe_customer_id=?, stripe_subscription_id=?,
                           status='active', pilot_ends_at=NULL WHERE id=?""",
                        (plan_type, included_seats, pupil_cap,
                         stripe_field(session_obj, "customer"),
                         stripe_field(session_obj, "subscription"), sub["id"]),
                    )
                    db.log_action(conn, None, "card_payment_completed", "subscription", sub["id"],
                                  f"Stripe checkout completed for {estab['name']}")

        elif event["type"] in ("customer.subscription.deleted", "customer.subscription.paused"):
            stripe_sub_id = stripe_field(event["data"]["object"], "id")
            sub = conn.execute(
                "SELECT * FROM subscriptions WHERE stripe_subscription_id=?", (stripe_sub_id,)
            ).fetchone()
            if sub:
                conn.execute("UPDATE subscriptions SET status='cancelled' WHERE id=?", (sub["id"],))
                db.log_action(conn, None, "card_subscription_cancelled", "subscription", sub["id"], None)

        billing.mark_processed(conn, event["id"], event["type"], db.now())
        conn.commit()
    finally:
        conn.close()
    return Response("", status="200 OK")


# --------------------------------------------------------------- downloads --

@router.get("/certificate/<enrolment_id>/pdf")
def certificate_download(request):
    user = current_user(request)
    if not user:
        return redirect("/login")
    conn = db.get_conn()
    try:
        # Signed in is not the same as entitled: without this, an enrolment id in
        # the URL is all it takes to read another school's certificate.
        if not may_access_enrolment(conn, request.params["enrolment_id"], user):
            return Response("Not authorised for this area.", status="403 Forbidden")
        cert = conn.execute("SELECT * FROM certificates WHERE enrolment_id=?",
                             (request.params["enrolment_id"],)).fetchone()
    finally:
        conn.close()
    if not cert:
        # Not an error: the course simply hasn't been closed yet. Say which step
        # is outstanding rather than showing a dead end.
        conn2 = db.get_conn()
        try:
            row = conn2.execute("SELECT pupil_id, status FROM enrolments WHERE id=?",
                                (request.params["enrolment_id"],)).fetchone()
        finally:
            conn2.close()
        if row and row["status"] == "withdrawn":
            return with_flash(f"/mentor/pupils/{row['pupil_id']}",
                              "This course was ended early, so no certificate was issued.",
                              "error")
        if row and row["status"] == "completed":
            return with_flash(f"/mentor/enrolment/{request.params['enrolment_id']}/wrap-up",
                              "The certificate is issued once the course is closed.", "error")
        return Response("Certificate not found", status="404 Not Found")
    # Always rebuilt, never served from disk. A stored PDF freezes whatever was
    # true the day it was made: the mentor's name, the school's name, the date
    # format. Reassign a pupil or change the wording and the file quietly
    # disagrees with the record it came from. Everything needed is in the
    # database, and a certificate is one page, so regenerating each time is
    # cheaper than a class of bug that only shows up on paper.
    conn = db.get_conn()
    try:
        row = conn.execute(
            """SELECT p.forename, p.surname, c.title AS course_title,
                      c.module_number AS module_number,
                      est.name AS establishment_name,
                      u.name AS mentor_name
               FROM enrolments e JOIN pupils p ON p.id=e.pupil_id
               JOIN courses c ON c.id=e.course_id
               LEFT JOIN establishments est ON est.id = p.establishment_id
               LEFT JOIN users u ON u.id = e.mentor_id
               WHERE e.id=?""",
            (request.params["enrolment_id"],),
        ).fetchone()
        if not row:
            return Response("Certificate not found", status="404 Not Found")
        path = pdfgen.certificate_pdf(
            f"{row['forename']} {row['surname']}", row["course_title"],
            cert["issued_date"], request.params["enrolment_id"],
            establishment_name=row["establishment_name"],
            mentor_name=row["mentor_name"],
            module_number=row["module_number"])
        conn.execute("UPDATE certificates SET pdf_path=? WHERE enrolment_id=?",
                     (path, request.params["enrolment_id"]))
        conn.commit()
    finally:
        conn.close()
    return pdf_response(path, _download_name(
        "phil-certificate", row["forename"], row["surname"], row["course_title"]),
        download=True)


@router.get("/mentor/session/record/<record_id>/edit")
def session_record_edit(request):
    """Reopens a recorded session as the full session page, notes in place.

    The mentor sees exactly what they saw when recording it — the course text,
    the steps, the resource cards — rather than a stripped-down form. Editing
    does not move the course: current_week and status are untouched."""
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        record = conn.execute("SELECT * FROM session_records WHERE id=?",
                              (request.params["record_id"],)).fetchone()
        if not record:
            return Response("Session record not found", status="404 Not Found")
        enrolment = conn.execute(
            """SELECT e.*, p.forename, p.surname, p.establishment_id,
                      c.title AS course_title, c.module_number AS course_module_number
               FROM enrolments e JOIN pupils p ON p.id=e.pupil_id
               JOIN courses c ON c.id=e.course_id WHERE e.id=?""",
            (record["enrolment_id"],)).fetchone()
        if not enrolment or enrolment["establishment_id"] != user["establishment_id"]:
            return Response("Not authorised for this area.", status="403 Forbidden")

        week = conn.execute("SELECT * FROM weeks WHERE id=?", (record["week_id"],)).fetchone()
        completed_records = conn.execute(
            """SELECT r.*, w.week_number AS wn, w.title AS week_title
               FROM session_records r JOIN weeks w ON w.id=r.week_id
               WHERE r.enrolment_id=? ORDER BY w.week_number""",
            (record["enrolment_id"],)).fetchall()
    finally:
        conn.close()

    week = dict(week, resources=json.loads(week["resources"] or "[]"))
    week["resource_items"] = resource_items_for(
        enrolment["course_module_number"], week["resources"])
    attach_figures(week["resource_items"])
    mark_what_needs_printing(week, week["resource_items"])
    conn4 = db.get_conn()
    try:
        attach_earlier_entries(conn4, record["enrolment_id"], record["week_id"],
                               week["resource_items"])
    finally:
        conn4.close()
    week["resource_steps"] = assign_resources_to_steps(week, week["resource_items"])
    for step, group in week["resource_steps"].items():
        for item in group:
            item["_step"] = step
    week["resource_lines"] = assign_resources_to_lines(week, week["resource_items"])
    merge_teaching_step(week["resource_lines"])

    # what_happened was written as "Check-in: ... / Input: ... / Activity: ...",
    # a format this app controls, so it can be split back into the three fields
    # the mentor originally typed into.
    draft = _split_what_happened(record["what_happened"])
    draft["reflect_note"] = record["reflection_goal"] or draft.get("reflect_note", "")
    draft["next_session_note"] = record["mentor_notes"] or draft.get("next_session_note", "")
    # A pupil session written before Input and Activity merged has both. Join
    # them rather than drop one: the mentor sees everything they wrote, and
    # saving puts it back under the single label. The staff write-up keeps its
    # five separate boxes and is left exactly as it was.
    if not week.get("staff_only") and draft.get("activity_note"):
        draft["input_note"] = "\n\n".join(
            p for p in (draft.get("input_note"), draft["activity_note"]) if p)
        draft["activity_note"] = ""

    conn3 = db.get_conn()
    try:
        entries = resource_entries_for(conn3, record["enrolment_id"], record["week_id"])
    finally:
        conn3.close()

    response = render("session_form.html", user=user, enrolment=enrolment, week=week,
                      entries=entries,
                      next_week_number=week["week_number"], completed_records=completed_records,
                      prev_record=None, prev_week_items=[], draft=draft, progress=[],
                      upcoming_weeks=[], editing_record=record,
                      flash=flash_from_query(request))
    response.headers.append(("Cache-Control", "no-store, must-revalidate"))
    return response


def _split_what_happened(text):
    """Turns the stored summary back into the note fields it came from.

    Two label sets, because the staff session stores the same five boxes under
    the support-plan headings. Knowing only the ordinary three meant a course
    summary matched nothing and fell through to the catch-all below, which put
    the whole write-up in the first box.
    """
    out = {"checkin_note": "", "input_note": "", "activity_note": "",
           "reflect_note": "", "next_session_note": ""}
    labels = [("Check-in:", "checkin_note"), ("Input:", "input_note"),
              ("Activity:", "activity_note"),
              ("Teaching and activity:", "input_note"),
              ("Starting point and reason for referral:", "checkin_note"),
              ("What was worked on:", "input_note"),
              ("What worked:", "activity_note"),
              ("If it happens again:", "reflect_note"),
              ("Summary and next steps:", "next_session_note")]
    if not text:
        return out
    positions = []
    taken = []
    for label, key in sorted(labels, key=lambda pair: -len(pair[0])):
        idx = text.find(label)
        # A shorter label can sit inside one already matched ("What worked:" in
        # "What was worked on:" is not a match, but the reverse order would be).
        while idx >= 0 and any(start <= idx < end for start, end in taken):
            idx = text.find(label, idx + 1)
        if idx >= 0:
            positions.append((idx, len(label), key))
            taken.append((idx, idx + len(label)))
    positions.sort()
    for i, (idx, label_len, key) in enumerate(positions):
        end = positions[i + 1][0] if i + 1 < len(positions) else len(text)
        out[key] = text[idx + label_len:end].strip()
    if not positions:
        # Written before this format, or edited by hand: keep it rather than lose it.
        out["checkin_note"] = text.strip()
    return out


@router.post("/mentor/session/record/<record_id>/edit")
def session_record_edit_submit(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    gate = require_agreement(user)
    if gate:
        return gate
    safeguarding_note = request.field("safeguarding_note", "").strip()
    if not safeguarding_note:
        return with_flash(f"/mentor/session/record/{request.params['record_id']}/edit",
                          "The safeguarding note is mandatory, even to record 'no concerns'.",
                          "error")
    conn = db.get_conn()
    try:
        record = conn.execute("SELECT * FROM session_records WHERE id=?",
                              (request.params["record_id"],)).fetchone()
        if not record:
            return Response("Session record not found", status="404 Not Found")
        estab = conn.execute(
            "SELECT establishment_id FROM pupils WHERE id=(SELECT pupil_id FROM enrolments WHERE id=?)",
            (record["enrolment_id"],)).fetchone()
        if not estab or estab["establishment_id"] != user["establishment_id"]:
            return Response("Not authorised for this area.", status="403 Forbidden")

        # The edit form is the full session page, so it posts the same five note
        # fields as recording does. Rebuild what_happened the same way, or the
        # two paths would store the record in different shapes.
        # The final session stores its boxes under the support-plan labels,
        # as recording does (the staff_session branch). Using the ordinary
        # labels here meant editing a course summary quietly relabelled it.
        staff_week = conn.execute("SELECT staff_only, week_number FROM weeks WHERE id=?",
                                  (record["week_id"],)).fetchone()
        if staff_week and staff_week["staff_only"]:
            note_fields = (("Starting point and reason for referral", ("checkin_note",)),
                           ("What was worked on", ("input_note",)),
                           ("What worked", ("activity_note",)),
                           ("If it happens again", ("reflect_note",)),
                           ("Summary and next steps", ("next_session_note",)))
        else:
            # One label over both boxes: the pupil session merged them, and an
            # older record being edited still arrives carrying the two.
            note_fields = (("Check-in", ("checkin_note",)),
                           ("Teaching and activity", ("input_note", "activity_note")))
        parts = []
        for label, fields in note_fields:
            value = "\n\n".join(
                v for v in (request.field(f, "").strip() for f in fields) if v)
            if value:
                parts.append(f"{label}: {value}")
        save_resource_entries(conn, record["enrolment_id"], record["week_id"],
                              request, user["id"])
        # The same rule as recording: the refusal flag decides the engagement
        # rating, so an edit cannot leave the two disagreeing either.
        staff_only_week = bool(staff_week and staff_week["staff_only"])
        refused = 0 if staff_only_week else (
            1 if request.field("refused_to_engage") == "yes" else 0)
        refusal_note = request.field("refusal_note", "").strip() if refused else ""
        engagement = "1" if refused else (request.field("engagement_rating") or None)
        # Same rule as recording: nothing to recall in session one, and nothing
        # shown by a pupil who would not take part.
        week_no = staff_week["week_number"] if staff_week else 1
        recall = (None if (refused or week_no <= 1)
                  else (request.field("recall_rating") or None))

        conn.execute(
            """UPDATE session_records
               SET what_happened=?, reflection_goal=?, mentor_notes=?,
                   recall_rating=?, engagement_rating=?,
                   safeguarding_flag=?, safeguarding_note=?,
                   refused_to_engage=?, refusal_note=?, pdf_path=NULL
               WHERE id=?""",
            ("\n\n".join(parts),
             request.field("reflect_note", "").strip(),
             request.field("next_session_note", "").strip(),
             recall,
             engagement,
             1 if request.field("safeguarding_flag") == "yes" else 0,
             safeguarding_note,
             refused, refusal_note or None,
             request.params["record_id"]))
        # An edit can raise a concern that wasn't there when the session was
        # first written up. Only notify when it's newly raised — re-saving a
        # record that was already flagged shouldn't tell the DSL twice.
        if request.field("safeguarding_flag") == "yes" and not record["safeguarding_flag"]:
            who = conn.execute(
                """SELECT p.forename, p.surname, p.establishment_id, w.week_number, c.title
                   FROM enrolments e
                   JOIN pupils p ON p.id = e.pupil_id
                   JOIN courses c ON c.id = e.course_id
                   JOIN weeks w ON w.id = ?
                   WHERE e.id = ?""",
                (record["week_id"], record["enrolment_id"])).fetchone()
            if who:
                notify_safeguarding(conn, who["establishment_id"],
                                    f"{who['forename']} {who['surname']}", user["name"],
                                    f"session {who['week_number']} of {who['title']} (added when the "
                                    f"record was edited)", safeguarding_note)
        # pdf_path is cleared rather than regenerated here: the download route
        # rebuilds it on demand, so the PDF can never disagree with the record.
        db.log_action(conn, user["id"], "session_record_edited", "session_record",
                      record["id"], f"week {record['week_id']}")
        conn.commit()
        enrolment_id = record["enrolment_id"]
        pupil_id = conn.execute("SELECT pupil_id FROM enrolments WHERE id=?",
                                (enrolment_id,)).fetchone()["pupil_id"]
    finally:
        conn.close()
    return with_flash(f"/mentor/pupils/{pupil_id}", "Session record updated.", "ok")


# A follow-up is agreed as a week, not a day, so it isn't late until that week
# is out. It then turns red rather than waiting: with the push-back button gone
# there is nothing to defer to, and a soft amber on work already a fortnight old
# reads as "no rush" on the one thing that shows whether a course held.


def pretty_date(iso):
    """A date a mentor can read at a glance: "Tue 8 Sep", not "2026-09-08"."""
    try:
        d = datetime.date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    return "%s %d %s" % (d.strftime("%a"), d.day, d.strftime("%b"))


def pretty_week(iso):
    """A week as "w/c 27 Jul". No day name: a week commencing is always a Monday."""
    try:
        d = datetime.date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    return "w/c %d %s" % (d.day, d.strftime("%b"))


def uk_date_short(iso):
    """Kept for anywhere a bare numeric date is wanted: 07/09/2026."""
    return uk_date(iso)


def review_week_of(date_string):
    """The Monday of the week a review falls in. Schools plan in weeks, not days."""
    try:
        d = datetime.date.fromisoformat(date_string)
    except (TypeError, ValueError):
        return None
    return (d - datetime.timedelta(days=d.weekday())).isoformat()


def review_overdue_from(date_string):
    """The date after which a follow-up counts as missed.

    The end of the week it was due in. A follow-up is agreed as a week rather
    than a day, so it isn't late until that week is out — but once it is, it is
    late, and the page says so. There used to be a fortnight's grace on top of
    this, from when a mentor could push the date back; with that gone the grace
    only delayed the prompt on work nobody was going to do sooner.
    """
    try:
        d = datetime.date.fromisoformat(date_string)
    except (TypeError, ValueError):
        return None
    # From the Monday of that week to the Sunday at its end.
    monday = d - datetime.timedelta(days=d.weekday())
    return (monday + datetime.timedelta(days=6)).isoformat()


@router.post("/mentor/enrolment/<enrolment_id>/wrap-up")
def course_wrap_up(request):
    """Closes a course: the review date, then the certificate.

    Gating the certificate on this is deliberate. Left optional, the follow-up is
    the thing that never gets done — and it is part of what a school is buying.
    It is asked for while the mentor is still on the completion screen, so
    nothing is delayed for the pupil."""
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    enrolment_id = request.params["enrolment_id"]

    # How the course went is captured in session 6's support plan now, so the
    # wrap-up asks only for the follow-up. Asking twice got the same answer twice,
    # or an empty one.
    review_date = request.field("review_date", "").strip()
    review_note = request.field("review_note", "").strip()

    if not review_date:
        return with_flash(f"/mentor/enrolment/{enrolment_id}/wrap-up",
                          "A date for the follow-up chat is needed before the course "
                          "can be closed.", "error")

    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT e.*, p.forename, p.surname, p.establishment_id,
                      c.title AS course_title, c.module_number
               FROM enrolments e JOIN pupils p ON p.id = e.pupil_id
               JOIN courses c ON c.id = e.course_id WHERE e.id=?""",
            (enrolment_id,)).fetchone()
        if not enrolment or enrolment["establishment_id"] != user["establishment_id"]:
            return Response("Not authorised for this area.", status="403 Forbidden")

        # This route is what issues a certificate, so it is where a course that
        # ended early has to be stopped. Without the guard the wrap-up URL on its
        # own is enough to mint a certificate for a pupil who never finished.
        if enrolment["status"] == "withdrawn":
            return with_flash(f"/mentor/pupils/{enrolment['pupil_id']}",
                              "This course was ended early, so there is no certificate "
                              "to issue.", "error")

        conn.execute("UPDATE enrolments SET review_date=?, review_note=?, review_done=0 WHERE id=?",
                     (review_date, review_note or None, enrolment_id))

        # Issue the certificate now the review point is set.
        pupil_name = f"{enrolment['forename']} {enrolment['surname']}"
        already = conn.execute("SELECT id FROM certificates WHERE enrolment_id=?",
                               (enrolment_id,)).fetchone()
        if not already:
            issued = datetime.date.today().isoformat()
            estab = conn.execute("SELECT name FROM establishments WHERE id=?",
                                 (enrolment["establishment_id"],)).fetchone()
            cert_path = pdfgen.certificate_pdf(
                pupil_name, enrolment["course_title"], issued, enrolment_id,
                establishment_name=estab["name"] if estab else None,
                mentor_name=user["name"],
                module_number=enrolment["module_number"])
            conn.execute(
                "INSERT INTO certificates (enrolment_id, issued_date, pdf_path) VALUES (?,?,?)",
                (enrolment_id, issued, cert_path))
        db.log_action(conn, user["id"], "course_wrapped_up", "enrolment", enrolment_id, review_date)
        conn.commit()
        pupil_id = enrolment["pupil_id"]
    finally:
        conn.close()
    return with_flash(f"/mentor/pupils/{pupil_id}",
                      f"Course closed and {pupil_name}'s certificate issued.", "ok")


@router.post("/mentor/enrolment/<enrolment_id>/context")
def update_enrolment_context(request):
    """Corrects why a course was started.

    A mentor often learns the reason after the fact: a referral written up as
    "behaviour" turns out to have followed a suspension, or the pupil moves into
    alternative provision mid-course. Asked once at enrolment and never
    editable, a wrong answer would stay wrong for the life of the course and
    feed the impact report that way."""
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    enrolment_id = request.params["enrolment_id"]
    conn = db.get_conn()
    try:
        if not may_access_enrolment(conn, enrolment_id, user):
            return Response("Not authorised for this area.", status="403 Forbidden")
        row = conn.execute("SELECT pupil_id FROM enrolments WHERE id=?",
                           (enrolment_id,)).fetchone()
        if not row:
            return Response("Not found", status="404 Not Found")
        after = enrolment_context_value(request.field("after_suspension", ""))
        alternative = enrolment_context_value(
            request.field("alternative_provision", ""))
        conn.execute(
            """UPDATE enrolments SET after_suspension=?, alternative_provision=?
               WHERE id=?""", (after, alternative, enrolment_id))
        db.log_action(conn, user["id"], "enrolment_context_updated", "enrolment",
                      enrolment_id, f"suspension={after}, ap={alternative}")
        conn.commit()
        pupil_id = row["pupil_id"]
    finally:
        conn.close()
    return with_flash(f"/mentor/pupils/{pupil_id}",
                      "Updated why this course was started.", "ok")


@router.get("/mentor/enrolment/<enrolment_id>/end-early")
def end_course_early_form(request):
    """The screen for closing a course that is not going to be finished."""
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        if not may_access_enrolment(conn, request.params["enrolment_id"], user):
            return Response("Not authorised for this area.", status="403 Forbidden")
        enrolment = conn.execute(
            """SELECT e.*, p.forename, p.surname, p.id AS pupil_id,
                      c.title AS course_title
               FROM enrolments e JOIN pupils p ON p.id = e.pupil_id
               JOIN courses c ON c.id = e.course_id WHERE e.id=?""",
            (request.params["enrolment_id"],)).fetchone()
        if not enrolment:
            return Response("Not found", status="404 Not Found")
        # Shown on the form because a decision this final should be made against
        # the record rather than against the mentor's memory of it.
        refused_count = conn.execute(
            """SELECT COUNT(*) AS c FROM session_records
               WHERE enrolment_id=? AND refused_to_engage=1""",
            (enrolment["id"],)).fetchone()["c"]
    finally:
        conn.close()
    if enrolment["status"] != "active":
        return with_flash(f"/mentor/pupils/{enrolment['pupil_id']}",
                          "That course is not running, so it cannot be ended.", "error")
    return render("end_course_early.html", user=user,
                  pupil_name=f"{enrolment['forename']} {enrolment['surname']}",
                  course_title=enrolment["course_title"],
                  enrolment_id=enrolment["id"], pupil_id=enrolment["pupil_id"],
                  sessions_recorded=enrolment["current_week"],
                  refused_count=refused_count, flash=flash_from_query(request))


@router.post("/mentor/enrolment/<enrolment_id>/end-early")
def end_course_early(request):
    """Closes a course that will not be finished. No certificate is issued.

    A course a pupil would not take part in is not a completed course. Recording
    it as one would put it in the completion count and in the impact report's
    change figure, so a course that never really ran would improve the numbers.
    It closes as withdrawn instead, with the reason kept: the sessions that did
    happen stay on the pupil's record, and the decision is answerable later."""
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    enrolment_id = request.params["enrolment_id"]
    reason = request.field("end_reason", "").strip()
    note = request.field("end_note", "").strip()
    if reason not in END_EARLY_REASONS:
        return with_flash(f"/mentor/enrolment/{enrolment_id}/end-early",
                          "Choose a reason for ending the course.", "error")
    if not note:
        return with_flash(f"/mentor/enrolment/{enrolment_id}/end-early",
                          "Add a short note saying what happened. A course that ended "
                          "early is the one a SENCO asks about.", "error")
    conn = db.get_conn()
    try:
        if not may_access_enrolment(conn, enrolment_id, user):
            return Response("Not authorised for this area.", status="403 Forbidden")
        enrolment = conn.execute(
            """SELECT e.status, e.pupil_id, p.forename, p.surname
               FROM enrolments e JOIN pupils p ON p.id = e.pupil_id
               WHERE e.id=?""", (enrolment_id,)).fetchone()
        if not enrolment:
            return Response("Not found", status="404 Not Found")
        if enrolment["status"] != "active":
            return with_flash(f"/mentor/pupils/{enrolment['pupil_id']}",
                              "That course is not running, so it cannot be ended.", "error")
        conn.execute(
            """UPDATE enrolments SET status='withdrawn', end_reason=?, end_note=?,
               ended_at=? WHERE id=?""",
            (reason, note, datetime.date.today().isoformat(), enrolment_id))
        db.log_action(conn, user["id"], "course_ended_early", "enrolment",
                      enrolment_id, reason)
        conn.commit()
        pupil_id = enrolment["pupil_id"]
        pupil_name = f"{enrolment['forename']} {enrolment['surname']}"
    finally:
        conn.close()
    return with_flash(f"/mentor/pupils/{pupil_id}",
                      f"{pupil_name}'s course was ended early. No certificate is issued.",
                      "ok")


@router.get("/mentor/enrolment/<enrolment_id>/wrap-up")
def course_wrap_up_form(request):
    """The wrap-up screen, reachable again if it wasn't finished first time."""
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT e.*, p.forename, p.surname, p.establishment_id, p.id AS pupil_id,
                      c.title AS course_title
               FROM enrolments e JOIN pupils p ON p.id = e.pupil_id
               JOIN courses c ON c.id = e.course_id WHERE e.id=?""",
            (request.params["enrolment_id"],)).fetchone()
        if not enrolment or enrolment["establishment_id"] != user["establishment_id"]:
            return Response("Not authorised for this area.", status="403 Forbidden")
        if enrolment["status"] == "withdrawn":
            return with_flash(f"/mentor/pupils/{enrolment['pupil_id']}",
                              "This course was ended early. There is no course to close "
                              "and no certificate to issue.", "error")
        reflection = conn.execute("SELECT * FROM completion_reflections WHERE enrolment_id=?",
                                  (request.params["enrolment_id"],)).fetchone()
    finally:
        conn.close()
    suggested = enrolment["review_date"] or (
        datetime.date.today() + datetime.timedelta(days=21)).isoformat()
    # The follow-up can't be recorded until a fortnight after the last session,
    # so the wrap-up mustn't let a mentor book one before then — otherwise the
    # date arrives and the form refuses it.
    conn2 = db.get_conn()
    try:
        earliest = follow_up_earliest(conn2, enrolment["id"])
    finally:
        conn2.close()
    if earliest and suggested < earliest:
        suggested = earliest
    return render("course_complete.html", user=user, earliest_review=earliest,
                  pupil_name=f"{enrolment['forename']} {enrolment['surname']}",
                  course_title=enrolment["course_title"],
                  enrolment_id=enrolment["id"], pupil_id=enrolment["pupil_id"],
                  suggested_review_date=suggested, reflection=reflection,
                  flash=flash_from_query(request))


@router.post("/mentor/enrolment/<enrolment_id>/review")
def set_review_point(request):
    """Agrees a date to check back in after a course ends.

    Support stopping dead at session five is the thing schools notice. A date
    and a note is the smallest thing that fixes it: the mentor sees it coming,
    and the pupil is told it's coming."""
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    review_date = request.field("review_date", "").strip()
    review_note = request.field("review_note", "").strip()
    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT e.*, p.establishment_id FROM enrolments e
               JOIN pupils p ON p.id = e.pupil_id WHERE e.id=?""",
            (request.params["enrolment_id"],)).fetchone()
        if not enrolment or enrolment["establishment_id"] != user["establishment_id"]:
            return Response("Not authorised for this area.", status="403 Forbidden")
        if not may_handle_review(conn, enrolment, user):
            return Response("Not authorised for this area.", status="403 Forbidden")
        conn.execute(
            "UPDATE enrolments SET review_date=?, review_note=?, review_done=0 WHERE id=?",
            (review_date or None, review_note or None, request.params["enrolment_id"]))
        db.log_action(conn, user["id"], "review_point_set", "enrolment",
                      enrolment["id"], review_date)
        conn.commit()
        pupil_id = enrolment["pupil_id"]
    finally:
        conn.close()
    message = (f"Follow-up chat booked for {uk_date(review_date)}." if review_date
               else "Follow-up chat date cleared.")
    return with_flash(f"/mentor/pupils/{pupil_id}", message, "ok")


# The push-back route is gone with the button. Moving the date only deferred
# the problem, and an overdue chat can still be recorded whenever it actually
# happens, so nothing is lost by letting it run late and show as late.

FOLLOW_UP_MIN_DAYS = 14

HELPED_LABELS = {
    "better": "Clearly better",
    "some": "Some change",
    "none": "No change",
    "worse": "Worse",
}
BEHAVIOUR_LABELS = {
    "no": "Not showing",
    "sometimes": "Sometimes",
    "yes": "Still showing",
}
NEXT_STEP_LABELS = {
    "none": "Nothing further needed",
    "monitor": "Keep an eye on it",
    "another_course": "Recommend another course",
    "refer": "Refer on to someone else",
}


def follow_up_for(conn, enrolment_id):
    """The follow-up chat recorded against a course, if one has been."""
    return conn.execute("SELECT * FROM follow_ups WHERE enrolment_id=?",
                        (enrolment_id,)).fetchone()


def follow_up_earliest(conn, enrolment_id):
    """The date from which a follow-up starts to mean something.

    A fortnight after the last session. A chat three days after a course ends
    can't tell anyone whether change held. This is shown as advice rather than
    enforced: a pupil moving school on Friday is exactly the case where an early
    chat beats no chat, and the mentor is the one who can see that.
    """
    last = conn.execute(
        "SELECT max(date) FROM session_records WHERE enrolment_id=?",
        (enrolment_id,)).fetchone()[0]
    if not last:
        return None
    try:
        return (datetime.date.fromisoformat(last)
                + datetime.timedelta(days=FOLLOW_UP_MIN_DAYS)).isoformat()
    except (TypeError, ValueError):
        return None


@router.get("/mentor/enrolment/<enrolment_id>/follow-up")
def follow_up_form(request):
    """The follow-up chat: what the pupil said a few weeks on."""
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT e.*, p.forename, p.surname, p.establishment_id, p.id AS pupil_id,
                      c.title AS course_title
               FROM enrolments e JOIN pupils p ON p.id = e.pupil_id
               JOIN courses c ON c.id = e.course_id WHERE e.id=?""",
            (request.params["enrolment_id"],)).fetchone()
        if not enrolment or enrolment["establishment_id"] != user["establishment_id"]:
            return Response("Not authorised for this area.", status="403 Forbidden")
        if not may_handle_review(conn, enrolment, user):
            return Response("Not authorised for this area.", status="403 Forbidden")
        existing = follow_up_for(conn, enrolment["id"])
        earliest = follow_up_earliest(conn, enrolment["id"])
    finally:
        conn.close()

    if existing:
        return with_flash(f"/mentor/pupils/{enrolment['pupil_id']}",
                          "That follow-up is already recorded.", "error")

    today = datetime.date.today().isoformat()
    return render("follow_up.html", user=user, enrolment=enrolment,
                  pupil_name=f"{enrolment['forename']} {enrolment['surname']}",
                  forename=enrolment["forename"],
                  course_title=enrolment["course_title"],
                  earliest=earliest, today=today,
                  min_days=FOLLOW_UP_MIN_DAYS,
                  flash=flash_from_query(request))


@router.post("/mentor/enrolment/<enrolment_id>/follow-up")
def follow_up_save(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    enrolment_id = request.params["enrolment_id"]
    back = f"/mentor/enrolment/{enrolment_id}/follow-up"

    date = request.field("date", "").strip()
    helped = request.field("helped", "").strip()
    behaviour = request.field("behaviour", "").strip()
    pupil_voice = request.field("pupil_voice", "").strip()
    next_step = request.field("next_step", "").strip()
    next_step_note = request.field("next_step_note", "").strip()
    safeguarding_flag = 1 if request.field("safeguarding_flag") == "yes" else 0
    safeguarding_note = request.field("safeguarding_note", "").strip()

    if helped not in HELPED_LABELS or behaviour not in BEHAVIOUR_LABELS \
            or next_step not in NEXT_STEP_LABELS:
        return with_flash(back, "Answer all three questions before saving.", "error")
    # Mandatory even to record "no concerns", exactly as on a session record: a
    # blank box can mean "nothing to report" or "never asked", and the two are
    # not the same thing to a designated safeguarding lead.
    if not safeguarding_note:
        return with_flash(back,
            "The safeguarding note is mandatory, even to record 'no concerns'.", "error")

    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT e.*, p.forename, p.surname, p.establishment_id, p.id AS pupil_id,
                      c.title AS course_title
               FROM enrolments e JOIN pupils p ON p.id = e.pupil_id
               JOIN courses c ON c.id = e.course_id WHERE e.id=?""",
            (enrolment_id,)).fetchone()
        if not enrolment or enrolment["establishment_id"] != user["establishment_id"]:
            return Response("Not authorised for this area.", status="403 Forbidden")
        if not may_handle_review(conn, enrolment, user):
            return Response("Not authorised for this area.", status="403 Forbidden")
        if follow_up_for(conn, enrolment_id):
            return with_flash(f"/mentor/pupils/{enrolment['pupil_id']}",
                              "That follow-up is already recorded.", "error")

        if not date:
            date = datetime.date.today().isoformat()
        if date > datetime.date.today().isoformat():
            return with_flash(back, "A follow-up can't be dated in the future.", "error")

        conn.execute(
            """INSERT INTO follow_ups (enrolment_id, date, helped, behaviour, pupil_voice,
                                       next_step, next_step_note, safeguarding_flag,
                                       safeguarding_note, recorded_by, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (enrolment_id, date, helped, behaviour, pupil_voice or None,
             next_step, next_step_note or None, safeguarding_flag,
             safeguarding_note, user["id"], db.now()))
        # The follow-up being recorded is what closes it, so the mentor never
        # has to mark it done separately and the two can't disagree.
        conn.execute("UPDATE enrolments SET review_done=1 WHERE id=?", (enrolment_id,))
        db.log_action(conn, user["id"], "follow_up_recorded", "enrolment", enrolment_id,
                      "%s / %s" % (helped, behaviour))
        if safeguarding_flag:
            notify_safeguarding(conn, enrolment["establishment_id"],
                                f"{enrolment['forename']} {enrolment['surname']}",
                                user["name"], "a follow-up chat", safeguarding_note)
        conn.commit()
        pupil_id = enrolment["pupil_id"]
        forename = enrolment["forename"]
    finally:
        conn.close()

    message = f"Follow-up recorded for {forename}."
    if next_step == "another_course":
        message += " You noted another course would help — enrol from here."
    return with_flash(f"/mentor/pupils/{pupil_id}", message, "success")


@router.post("/mentor/enrolment/<enrolment_id>/review/done")
def complete_review_point(request):
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT e.*, p.establishment_id FROM enrolments e
               JOIN pupils p ON p.id = e.pupil_id WHERE e.id=?""",
            (request.params["enrolment_id"],)).fetchone()
        if not enrolment or enrolment["establishment_id"] != user["establishment_id"]:
            return Response("Not authorised for this area.", status="403 Forbidden")
        if not may_handle_review(conn, enrolment, user):
            return Response("Not authorised for this area.", status="403 Forbidden")
        conn.execute("UPDATE enrolments SET review_done=1 WHERE id=?",
                     (request.params["enrolment_id"],))
        db.log_action(conn, user["id"], "review_point_completed", "enrolment", enrolment["id"])
        conn.commit()
        pupil_id = enrolment["pupil_id"]
    finally:
        conn.close()
    return with_flash(f"/mentor/pupils/{pupil_id}", "Review marked as done.", "ok")


def may_access_pupil(conn, pupil_id, user):
    """Whether this user may see a pupil's record.

    Access follows involvement, not job title. A mentor sees the pupils they
    mentor; an admin sees the whole school. Mentoring notes are welfare records
    about a child, and a colleague who has nothing to do with that child has no
    reason to read them. Where cover is needed, an admin reassigns the pupil,
    which is one click and leaves a trail."""
    row = conn.execute("SELECT establishment_id FROM pupils WHERE id=?", (pupil_id,)).fetchone()
    if not row:
        return False
    if user["role"] == "phil_staff":
        return True
    # Parents are checked first: they belong to no establishment, so an
    # establishment comparison would reject them before their link is considered.
    if user["role"] == "parent_carer":
        link = conn.execute(
            "SELECT 1 FROM pupil_parent_links WHERE parent_user_id=? AND pupil_id=?",
            (user["id"], pupil_id)).fetchone()
        return bool(link)
    if row["establishment_id"] != user["establishment_id"]:
        return False
    if user["role"] == "admin":
        return True
    if user["role"] == "mentor":
        own = conn.execute(
            "SELECT 1 FROM enrolments WHERE pupil_id=? AND mentor_id=? LIMIT 1",
            (pupil_id, user["id"])).fetchone()
        return bool(own)
    return False


def pupil_outside_list_response(conn, pupil_id, user):
    """The page a mentor sees for a pupil at their school who is not theirs.

    Access follows involvement, so a mentor cannot open the record of a child
    they do not mentor, and that stays true here: this page carries the name
    and nothing else. No session notes, no courses, no colleague's name.

    What changes is the refusal. "Pupil not found" is untrue about a child who
    is plainly on the roll, and it was what a member of staff got for trying
    to add a pupil a colleague had already added: the duplicate check sent
    them to a profile that was closed to them, so the warning was swallowed
    and the obvious next step was unreachable. This says what is true and
    offers the one action that is open to them.

    Returns a Response for that case, or None when the caller should carry on
    as before: the pupil is genuinely absent, belongs to another school, or
    this user may see them anyway."""
    if user["role"] != "mentor":
        return None
    pupil = conn.execute(
        """SELECT id, forename, surname, status FROM pupils
           WHERE id=? AND establishment_id=?""",
        (pupil_id, user["establishment_id"])).fetchone()
    if not pupil:
        return None
    return render("pupil_not_on_list.html", user=user, pupil=pupil)


def may_access_enrolment(conn, enrolment_id, user):
    """Whether this user may see anything belonging to this enrolment.

    Being signed in is not enough. Without this an enrolment id in a URL is the
    only thing standing between any account and another school's pupil records,
    and ids are sequential."""
    row = conn.execute(
        """SELECT e.mentor_id, e.pupil_id, p.establishment_id
           FROM enrolments e JOIN pupils p ON p.id = e.pupil_id
           WHERE e.id = ?""", (enrolment_id,)).fetchone()
    if not row:
        return False
    role = user["role"]
    if role == "phil_staff":
        return True
    if role in ("admin", "mentor") and row["establishment_id"] == user["establishment_id"]:
        # A mentor sees their own pupils; an admin sees the whole establishment.
        if role == "admin" or row["mentor_id"] == user["id"]:
            return True
        # Also the pupil's current mentor, even on a course someone else ran.
        # Reassignment moves the active courses and leaves the finished ones
        # attributed to whoever delivered them, so without this the new mentor
        # sees a certificate button on the pupil's record and is refused when
        # they press it — may_access_pupil grants on any involvement while this
        # demanded ownership of the enrolment itself.
        return bool(conn.execute(
            """SELECT 1 FROM enrolments WHERE pupil_id=? AND mentor_id=?
                 AND status='active' LIMIT 1""",
            (row["pupil_id"], user["id"])).fetchone())
    if role == "parent_carer":
        link = conn.execute(
            "SELECT 1 FROM pupil_parent_links WHERE parent_user_id = ? AND pupil_id = ?",
            (user["id"], row["pupil_id"])).fetchone()
        return bool(link)
    return False


def may_handle_review(conn, enrolment, user):
    """Whether this user may set or clear this enrolment's follow-up chat.

    A follow-up outlives the course it belongs to: the enrolment is already
    completed by the time a date is agreed. Ownership therefore follows the
    pupil rather than the enrolment. When a pupil is reassigned their active
    courses move but the completed one does not, so a review left keyed to the
    enrolment would sit with a mentor who no longer works with that child, and
    a mentor who has left the school cannot clear it at all.

    Where a pupil has no active mentoring left, the review stays with whoever
    ran the course. The caller checks the establishment first.
    """
    role = user["role"]
    if role in ("phil_staff", "admin"):
        return True
    if role != "mentor":
        return False
    mine = conn.execute(
        "SELECT 1 FROM enrolments WHERE pupil_id=? AND mentor_id=? AND status='active' LIMIT 1",
        (enrolment["pupil_id"], user["id"])).fetchone()
    if mine:
        return True
    held_by_someone = conn.execute(
        "SELECT 1 FROM enrolments WHERE pupil_id=? AND status='active' LIMIT 1",
        (enrolment["pupil_id"],)).fetchone()
    if held_by_someone:
        return False
    if enrolment["mentor_id"] == user["id"]:
        return True
    # Nobody currently mentors this pupil and the mentor who ran the course has
    # left, so the follow-up would sit with an account that cannot sign in. It
    # falls to an active mentor at the school rather than to nobody; admins are
    # already covered above.
    owner = conn.execute("SELECT status FROM users WHERE id=?",
                         (enrolment["mentor_id"],)).fetchone()
    return bool(owner and owner["status"] != "active")


def support_plan_for(conn, enrolment_id):
    """The mentor's support plan: what they wrote in the staff-only session.

    Stored as an ordinary session record, so it needs no separate table — but it
    is the one piece of a course that other staff actually read, so it is pulled
    out by name wherever it is needed."""
    row = conn.execute(
        """SELECT r.what_happened FROM session_records r
           JOIN weeks w ON w.id = r.week_id
           WHERE r.enrolment_id = ? AND w.staff_only = 1
           ORDER BY w.week_number DESC LIMIT 1""",
        (enrolment_id,)).fetchone()
    if not row or not row["what_happened"]:
        return None
    # The section labels are kept: on a staff session they are the plan's
    # structure, not form scaffolding.
    return "\n".join(line.strip() for line in row["what_happened"].splitlines() if line.strip())


@router.get("/report/pupil/<pupil_id>/pdf")
def pupil_report_download(request):
    """Every course a pupil has done, with each course summary.

    The per-course report answers "how did that course go". This answers "what
    do I need to know about this child", which is what a new form tutor asks."""
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        pupil = conn.execute(
            """SELECT p.*, e.name AS establishment_name
               FROM pupils p LEFT JOIN establishments e ON e.id = p.establishment_id
               WHERE p.id=?""", (request.params["pupil_id"],)).fetchone()
        if not pupil or not may_access_pupil(conn, request.params["pupil_id"], user):
            return Response("Not authorised for this area.", status="403 Forbidden")
        # Whole history by default — a child's record is cumulative and that is
        # usually what's wanted. A year can be asked for when the question is
        # "what did we do with her in Year 8".
        year, y_from, y_to, _ = chosen_year(request, conn, pupil["establishment_id"])
        rows = conn.execute(
            """SELECT en.id, en.start_date, en.status, en.current_week,
                      en.after_suspension, en.alternative_provision,
                      en.end_reason, en.end_note,
                      c.title, u.name AS mentor_name,
                      (SELECT COUNT(*) FROM session_records WHERE enrolment_id = en.id)
                        AS sessions_recorded,
                      (SELECT COUNT(*) FROM session_records
                        WHERE enrolment_id = en.id AND safeguarding_flag = 1)
                        AS safeguarding_count
               FROM enrolments en
               JOIN courses c ON c.id = en.course_id
               LEFT JOIN users u ON u.id = en.mentor_id
               WHERE en.pupil_id = ?"""
            + ("""  AND EXISTS (SELECT 1 FROM session_records sr
                                WHERE sr.enrolment_id = en.id
                                  AND sr.date BETWEEN ? AND ?)""" if y_from else "")
            + " ORDER BY en.start_date, en.id",
            ([request.params["pupil_id"]] + ([y_from, y_to] if y_from else []))).fetchall()
        courses = []
        for r in rows:
            fu = follow_up_for(conn, r["id"])
            fu_dict = None
            if fu:
                fu_dict = dict(fu)
                fu_dict["helped_label"] = HELPED_LABELS.get(fu["helped"], fu["helped"])
                fu_dict["behaviour_label"] = BEHAVIOUR_LABELS.get(fu["behaviour"], fu["behaviour"])
                fu_dict["next_step_label"] = NEXT_STEP_LABELS.get(fu["next_step"], fu["next_step"])
            # The page promises "each session: what happened, the goal the pupil
            # set, the safeguarding note", but the report only ever carried
            # course-level detail. This is that promise.
            sessions = [dict(s, resource_work=resource_work_for(conn, r["id"], s["week_id"]))
                        for s in conn.execute(
                """SELECT sr.week_id, sr.date, sr.what_happened, sr.reflection_goal,
                          sr.safeguarding_flag, sr.safeguarding_note,
                          w.week_number, w.title, w.staff_only
                   FROM session_records sr JOIN weeks w ON w.id = sr.week_id
                   WHERE sr.enrolment_id=? ORDER BY w.week_number""",
                (r["id"],)).fetchall()]
            courses.append(dict(r, mentor_name=r["mentor_name"] or "Mentor",
                                support_plan=support_plan_for(conn, r["id"]),
                                sessions=sessions,
                                follow_up=fu_dict))
    finally:
        conn.close()
    stem = _download_name("phil-pupil-report", pupil["forename"], pupil["surname"],
                          datetime.date.today().isoformat())[:-4]
    if request.query.get("format", [""])[0] == "xlsx":
        path = pdfgen.pupil_report_xlsx(
            pupil["id"], f"{pupil['forename']} {pupil['surname']}",
            pupil["establishment_name"], courses, period=period_label(year))
        return xlsx_response(path, stem + ".xlsx")
    path = pdfgen.pupil_report_pdf(
        pupil["id"], f"{pupil['forename']} {pupil['surname']}",
        pupil["establishment_name"], courses, period=period_label(year))
    return pdf_response(path, _download_name(
        "phil-pupil-report", pupil["forename"], pupil["surname"],
        datetime.date.today().isoformat()), download=True)


@router.get("/mentor/enrolment/<enrolment_id>/summaries/pdf")
def session_summaries_download(request):
    """The five session summaries on one sheet, for writing the support plan."""
    user, err = require(request, roles=["mentor", "admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        enrolment = conn.execute(
            """SELECT e.id, p.forename, p.surname, p.establishment_id,
                      c.title AS course_title, u.name AS mentor_name
               FROM enrolments e
               JOIN pupils p ON p.id = e.pupil_id
               JOIN courses c ON c.id = e.course_id
               LEFT JOIN users u ON u.id = e.mentor_id
               WHERE e.id=?""",
            (request.params["enrolment_id"],)).fetchone()
        if not enrolment or not may_access_enrolment(
                conn, request.params["enrolment_id"], user):
            return Response("Not authorised for this area.", status="403 Forbidden")
        rows = conn.execute(
            """SELECT r.date, r.mentor_notes, r.reflection_goal, r.mood_rating,
                      r.recall_rating,
                      r.engagement_rating, r.safeguarding_flag, r.safeguarding_note,
                      r.what_happened, r.week_id,
                      w.week_number, w.title AS week_title
               FROM session_records r JOIN weeks w ON w.id = r.week_id
               WHERE r.enrolment_id=? AND w.week_number <= ?
               ORDER BY w.week_number""",
            (request.params["enrolment_id"], PUPIL_SESSIONS)).fetchall()
        # The panel calls this sheet a replacement for opening each session
        # record, so it has to carry what the record carries: what happened in
        # the room, what the safeguarding flag was about, and what the pupil
        # actually wrote on their sheets.
        rows = [dict(r) for r in rows]
        for r in rows:
            r["resource_work"] = resource_work_for(
                conn, request.params["enrolment_id"], r["week_id"])
    finally:
        conn.close()
    path = pdfgen.session_summaries_pdf(
        enrolment["id"], f"{enrolment['forename']} {enrolment['surname']}",
        enrolment["course_title"], enrolment["mentor_name"] or "Mentor", rows)
    return pdf_response(path, _download_name("phil-session-summaries",
                                             datetime.date.today().isoformat()), download=True)


@router.get("/session/<record_id>/pdf")
def session_pdf_download(request):
    user = current_user(request)
    if not user:
        return redirect("/login")
    conn = db.get_conn()
    try:
        record = conn.execute("SELECT * FROM session_records WHERE id=?",
                               (request.params["record_id"],)).fetchone()
        # This document carries the mentor's notes and the safeguarding note, so
        # entitlement matters more here than anywhere else in the app.
        #
        # A linked parent passes may_access_enrolment — correct for a certificate,
        # wrong for this. A parent is entitled to know their child is being
        # mentored and what to do at home; the mentor's professional record of
        # each session is not written for them, and a school decides what to
        # share from it and when.
        if record and (user["role"] == "parent_carer"
                       or not may_access_enrolment(conn, record["enrolment_id"], user)):
            return Response("Not authorised for this area.", status="403 Forbidden")
    finally:
        conn.close()
    if not record:
        return Response("Session record not found", status="404 Not Found")
    # Rebuilt on every download, like the certificate. A stored file freezes
    # the week title, the mentor's name and the pupil's own work as they were
    # the day it was written — a session PDF made before the session 6 rename
    # still calls it a support plan. Editing a record already clears the path;
    # this covers everything that changes around the record instead.
    conn = db.get_conn()
    try:
        ctx = conn.execute(
            """SELECT e.id AS enrolment_id, p.forename, p.surname,
                      c.title AS course_title, w.title AS week_title,
                      u.name AS mentor_name
               FROM session_records r
               JOIN enrolments e ON e.id=r.enrolment_id
               JOIN pupils p ON p.id=e.pupil_id
               JOIN courses c ON c.id=e.course_id
               JOIN weeks w ON w.id=r.week_id
               LEFT JOIN users u ON u.id=r.recorded_by
               WHERE r.id=?""",
            (request.params["record_id"],),
        ).fetchone()
        if not ctx:
            return Response("Session record not found", status="404 Not Found")
        enrolment = conn.execute("SELECT * FROM enrolments WHERE id=?",
                                  (ctx["enrolment_id"],)).fetchone()
        resource_work = resource_work_for(conn, ctx["enrolment_id"], record["week_id"])
        staff_week = conn.execute("SELECT staff_only FROM weeks WHERE id=?", (record["week_id"],)).fetchone()
        path = pdfgen.session_record_pdf(
            record, enrolment, f"{ctx['forename']} {ctx['surname']}",
            ctx["course_title"], ctx["week_title"], ctx["mentor_name"] or "Mentor",
            resource_work=resource_work, staff_only=bool(staff_week and staff_week["staff_only"]))
        conn.execute("UPDATE session_records SET pdf_path=? WHERE id=?",
                     (path, request.params["record_id"]))
        conn.commit()
    finally:
        conn.close()
    return pdf_response(path, "session-record.pdf")


_LEGAL_DOC_ROUTES = {
    "white-paper": ("white_paper", "phil-white-paper.pdf"),
    "privacy-policy": ("privacy_policy", "phil-privacy-policy.pdf"),
    "terms-of-service": ("terms_of_service", "phil-terms-of-service.pdf"),
    "safeguarding-policy": ("safeguarding_policy", "phil-safeguarding-policy-template.pdf"),
    # Public so a school's data protection officer can read and circulate it
    # before anyone is asked to accept it. The acceptance screen shows the same
    # text, but nobody should have to sign in to a product to read the contract
    # that governs whether they may use it.
    "data-processing-agreement": ("dpa", "phil-data-processing-agreement.pdf"),
    "retention-policy": ("retention_policy", "phil-data-retention-policy.pdf"),
    # Public and linkable so a school can point its own privacy information at
    # it rather than copying chunks of it into their own and letting the two
    # drift apart.
    "information-for-parents": ("parent_privacy_notice", "phil-information-for-parents.pdf"),
}


_LEGAL_DOC_META = {
    "white-paper": (
        "The missing standard: structuring pastoral mentoring in English schools",
        "Why pastoral mentoring in English schools has grown without structured "
        "courses or a training standard, what Ofsted, the DfE and the EEF say "
        "about it, and the evidence behind Phil's courses."),
    "privacy-policy": (
        "Privacy policy",
        "How Phil handles personal data for schools, mentors, pupils and families."),
    "terms-of-service": (
        "Terms of service",
        "The terms on which schools and independent mentors use Phil."),
    "retention-policy": (
        "Data retention policy",
        "How long Phil keeps each kind of information, who decides, how deletion "
        "works, and why it is not automatic."),
    "information-for-parents": (
        "Information for parents and carers",
        "What Phil holds about a pupil, what a parent can and cannot see and why, "
        "and who to ask about it."),
    "data-processing-agreement": (
        "Data processing agreement",
        "The contract between Phil and a school covering how pupil data is "
        "processed, secured, shared and deleted, as UK GDPR Article 28 requires."),
    "safeguarding-policy": (
        "Safeguarding policy template",
        "A template a school can adapt, covering how mentoring records and "
        "safeguarding concerns are handled."),
}


@router.get("/legal/<doc_slug>")
def legal_doc_page(request):
    """The document as a web page.

    These were download-only. A PDF is the right thing to hand a governor, but
    it is a poor thing to be found by: the white paper is the most substantial
    writing Phil has, and as a file it was invisible to anyone searching for
    the problem it describes. The page is the document; the PDF is still one
    click away for anyone who wants to print or circulate it.
    """
    slug = request.params["doc_slug"]
    entry = _LEGAL_DOC_ROUTES.get(slug)
    if not entry:
        return Response("Document not found", status="404 Not Found")
    key, _filename = entry
    paras = _load_legal_docs().get(key)
    if not paras:
        return Response("Document not found", status="404 Not Found")
    title, description = _LEGAL_DOC_META.get(slug, (slug.replace("-", " ").capitalize(), ""))
    return render("legal_doc.html", user=None, hide_nav_links=False,
                  blocks=paras, doc_title=title, doc_description=description,
                  doc_slug=slug,
                  base_url=os.environ.get("APP_BASE_URL", "").rstrip("/"),
                  flash=None)


@router.get("/legal/<doc_slug>/pdf")
def legal_doc_pdf(request):
    slug = request.params["doc_slug"]
    entry = _LEGAL_DOC_ROUTES.get(slug)
    if not entry:
        return Response("Document not found", status="404 Not Found")
    key, filename = entry
    docs = _load_legal_docs()
    paras = docs.get(key)
    if not paras:
        return Response("Document not found", status="404 Not Found")
    path = pdfgen.legal_doc_pdf(key, paras)
    return pdf_response(path, filename, download=True)


# -------------------------------------------- accepting the data agreement --


@router.get("/admin/data-agreement")
def data_agreement_page(request):
    """The agreement, its acceptance form, and the record of who accepted what.

    Always reachable by an admin, not only when the gate has closed: a school
    that wants to get this done on day one should not have to wait to be
    blocked before it can.
    """
    user, err = require(request, roles=["admin"], accepting_agreement=True)
    if err:
        return err
    state = agreement_state(user)
    blocks = _load_legal_docs().get(DPA_DOC_KEY) or []
    conn = db.get_conn()
    try:
        history = conn.execute(
            """SELECT * FROM establishment_agreements
               WHERE establishment_id=? AND document_key=?
               ORDER BY id DESC""",
            (user["establishment_id"], DPA_DOC_KEY)).fetchall()
        estab = conn.execute("SELECT name FROM establishments WHERE id=?",
                             (user["establishment_id"],)).fetchone()
    finally:
        conn.close()
    return render("data_agreement.html", user=user, state=state, blocks=blocks,
                  history=history,
                  establishment_name=estab["name"] if estab else "",
                  flash=flash_from_query(request))


@router.post("/admin/data-agreement")
def data_agreement_accept(request):
    """Records one acceptance.

    Never an update: each acceptance is a new row, so the history of who agreed
    to which version, and when, is append-only. A school asking in two years
    what it signed up to gets a straight answer.
    """
    user, err = require(request, roles=["admin"], accepting_agreement=True)
    if err:
        return err
    state = agreement_state(user)
    if not state["active"]:
        return with_flash("/admin", "There is no agreement to accept yet.", "error")
    if state["accepted"]:
        return with_flash("/admin/data-agreement",
                          "This version is already accepted, nothing to do.", "ok")
    name = request.field("accepted_name", "").strip()
    role_title = request.field("accepted_role", "").strip()
    if not name or not role_title:
        return with_flash("/admin/data-agreement",
                          "Please give your full name and your role at the school.", "error")
    if not request.field("read", "") or not request.field("authorised", ""):
        return with_flash("/admin/data-agreement",
                          "Please confirm you have read the agreement and are "
                          "authorised to accept it for your school.", "error")
    conn = db.get_conn()
    try:
        conn.execute(
            """INSERT INTO establishment_agreements
                 (establishment_id, document_key, document_version, accepted_by,
                  accepted_name, accepted_role, method, ip, accepted_at)
               VALUES (?,?,?,?,?,?,'in_app',?,?)""",
            (user["establishment_id"], DPA_DOC_KEY, state["current_version"],
             user["id"], name, role_title, _client_address(request), db.now()))
        # Clearing the window matters: if this version is ever superseded, the
        # school gets a fresh window rather than the remains of this one.
        conn.execute("UPDATE establishments SET agreement_grace_until=NULL WHERE id=?",
                     (user["establishment_id"],))
        db.log_action(conn, user["id"], "accepted_data_agreement", "establishment",
                      user["establishment_id"], state["current_version"])
        conn.commit()
    finally:
        conn.close()
    return with_flash("/admin/data-agreement",
                      "Accepted and recorded. You can download a copy below at any time.", "ok")


# ---------------------------------------------------- the DPIA support pack --

# The dates on which each control was last proved. Section 7 of the data
# processing agreement quotes these, and the DPIA pack below is generated from
# them, so there is one place to update when a test is re-run. test_agreement
# _gate.py checks that every date here still appears in the agreement text, so
# the two cannot drift apart silently.
ASSURANCE = {
    "tenant_isolation": "20 August 2026",
    "parent_disclosure": "20 August 2026",
    "backup_restore": "23 August 2026",
    "eu_migration": "20 August 2026",
    "ico_registered": "20 August 2026",
}
ICO_REFERENCE = "ZC228156"
PHIL_REGISTERED_OFFICE = "66 Paul Street, London, England, United Kingdom, EC2A 4NA"
PHIL_COMPANY_NUMBER = "17397188"


def _dpia_pack_blocks(school_name):
    """The processor's half of a school's data protection impact assessment.

    Section 12 of the agreement promises this, so it is generated rather than
    written once and left to rot: the assurance dates come from ASSURANCE and
    the retention period from the same constant the deletion check uses.

    It deliberately includes the risks rather than only the controls. A DPIA
    that lists no risks is not a DPIA, and a school's data protection officer
    will trust a supplier that names them more than one that implies there are
    none.
    """
    return [
        ["p", "PHIL \u00b7 BEHAVIOUR MENTORING"],
        ["p", "Information for your data protection impact assessment"],
        ["p", "Prepared for %s, %s" % (school_name, datetime.date.today().strftime("%d %B %Y"))],
        ["b", ""],

        ["h1", "How to use this"],
        ["p", "A data protection impact assessment belongs to the school, because "
              "the school is the controller. This document is the processor's half: "
              "everything about Phil that your assessment needs, so you only have to "
              "complete the sections that are yours to decide. Section 11 lists those."],
        ["b", ""],

        ["h1", "1. The supplier"],
        ["li", "Phil Education Ltd, company number %s, registered office %s."
               % (PHIL_COMPANY_NUMBER, PHIL_REGISTERED_OFFICE)],
        ["li", "Registered with the Information Commissioner's Office, reference %s, since %s."
               % (ICO_REFERENCE, ASSURANCE["ico_registered"])],
        ["li", "Data protection contact: Alexander Socrates, hello@phileducation.co.uk. "
               "Phil has named a contact rather than appointing a formal Data Protection Officer."],
        ["b", ""],

        ["h1", "2. What the processing is"],
        ["li", "Purpose: delivering structured mentoring courses to pupils and recording each session, "
               "so that support is consistent between mentors and the school can account for it."],
        ["li", "Nature: storing, organising, retrieving and presenting records that your staff create; "
               "generating reports, summaries and certificates from them; sending service emails to your staff."],
        ["li", "Scope: pupils your staff enrol, the staff who use Phil, and any parents or carers you link to a pupil."],
        ["li", "Duration: for as long as your subscription is active, plus the deletion period in section 6."],
        ["li", "No automated decision-making and no profiling. Phil draws no conclusions about a pupil. "
               "Every rating, note and judgement in it was typed by a member of your staff."],
        ["li", "No marketing to pupils or families, ever. No advertising. No use of your data to train any model."],
        ["b", ""],

        ["h1", "3. The data"],
        ["li", "About pupils: forename, surname, date of birth, year group, form class, enrolment and course "
               "history, session dates, engagement and recall ratings, mentor session notes and goals, anything "
               "the pupil writes into a resource, safeguarding flags and notes, the reason a course was started, "
               "and certificates issued."],
        ["li", "About adults: name, email address, role, login activity, and for linked parents and carers their "
               "relationship to a pupil."],
        ["li", "Technical: login timestamps, device and browser information, and a log of who viewed or exported a "
               "safeguarding-flagged record."],
        ["li", "Special category data: session notes touching on a pupil's emotional or mental wellbeing may "
               "amount to special category data. Confirming an Article 9 condition for that is the school's "
               "decision as controller, and is in section 11."],
        ["li", "Pupils hold no account and never sign in. Everything about a pupil is entered by your own staff."],
        ["b", ""],

        ["h1", "4. Who can see what"],
        ["p", "Access follows involvement, not job title."],
        ["li", "A mentor sees only the pupils they mentor."],
        ["li", "An admin can look up any pupil across their own school. This is a fixed property of the role, not "
               "granted case by case, and it is passive: Phil does not push or route a flagged record to anyone."],
        ["li", "A parent or carer sees only the child they are linked to, and only progress, next session title, "
               "home task, certificate, and a course report showing week titles. They cannot reach session "
               "records, pupil reports, summaries sheets, the pupil record or the course summary."],
        ["li", "Nothing crosses between schools."],
        ["li", "Phil staff can reach a school's records only in response to a specific support request from that "
               "school, and every such access is logged."],
        ["b", ""],

        ["h1", "5. Where the data is held"],
        ["li", "Production data rests in EU West, Amsterdam, Netherlands. It was moved there from the United "
               "States on %s specifically so that UK pupil data would not be stored in the US." % ASSURANCE["eu_migration"]],
        ["li", "Sub-processors: Railway (hosting and database), Stripe (card payments and invoicing), Resend "
               "(service email), Backblaze B2 (encrypted offsite backup, Amsterdam). Each is bound by a data "
               "processing agreement or equivalent terms."],
        ["li", "Stated plainly: Railway's own primary processing operations take place in the United States even "
               "though the data rests in Amsterdam. Railway's agreement with Phil provides the EU Standard "
               "Contractual Clauses with the UK International Data Transfer Addendum, encryption at rest, and "
               "encrypted transport."],
        ["li", "Phil gives at least 30 days' notice before adding or replacing a sub-processor, and the school may "
               "object and terminate without penalty."],
        ["b", ""],

        ["h1", "6. How long it is kept"],
        ["li", "Pupil data is kept in line with your instructions, normally your own retention schedule for "
               "pastoral records."],
        ["li", "When a subscription ends, Phil deletes the school's pupil data within 90 days, having first "
               "offered an export."],
        ["li", "Deletion is deliberately not automatic. A subscription can lapse over a holiday because an invoice "
               "went unpaid, and pupil records should not be destroyed by a billing error nobody saw. Phil flags a "
               "school that has passed the period and deletes on confirmation."],
        ["li", "You can ask for deletion sooner, for everything or for a named pupil, at any time."],
        ["b", ""],

        ["h1", "7. Security, and when each control was last proved"],
        ["li", "Personal data is encrypted in transit and at rest."],
        ["li", "Two-factor authentication is required on every account that can see a pupil record."],
        ["li", "Access to safeguarding-flagged records is logged and auditable by the school."],
        ["li", "Backups run daily and weekly, with an encrypted offsite copy held separately from the primary database."],
        ["b", ""],
        ["p", "These are tested rather than asserted. As at the date of this document:"],
        ["li", "Separation between schools, last proved %s: two schools, every role, across fourteen routes. "
               "No data crossed between schools and no legitimate access was broken." % ASSURANCE["tenant_isolation"]],
        ["li", "What a parent account can reach, last proved %s: every staff-written field was marked and then "
               "checked across nine routes, including inside generated PDFs. No staff-written content reached a "
               "parent account." % ASSURANCE["parent_disclosure"]],
        ["li", "Backup restore, last proved %s: a backup was restored and row counts across every table matched "
               "the state before the restore exactly." % ASSURANCE["backup_restore"]],
        ["p", "The first two are re-run after any change to a part of the service that reads pupil data. Ask for "
              "the current dates at any time."],
        ["b", ""],

        ["h1", "8. Risks, and what reduces them"],
        ["p", "Listed rather than left out. An assessment that finds no risks has not looked."],
        ["li", "Sensitive content in free-text notes. A mentor may record something about a pupil's wellbeing that "
               "is special category data. Reduced by: access limited to the mentor and the school's own admins, "
               "logging on safeguarding-flagged records, and no routine access by Phil staff. The school confirms "
               "its Article 9 condition."],
        ["li", "Broad admin visibility. An admin can read any pupil's records across the school. Reduced by: it "
               "being passive look-up rather than alerting, and by the school choosing carefully who holds the "
               "admin account and reviewing that choice."],
        ["li", "Legitimate users copying what they can see. Anyone can screenshot or re-type what they are entitled "
               "to view. This is a contractual and training matter rather than a technical one; Phil logs exports "
               "of safeguarding-flagged records."],
        ["li", "A sub-processor operating from outside the UK. Reduced by: data at rest in the EU, and Standard "
               "Contractual Clauses with the UK Addendum in place."],
        ["li", "Data outliving its purpose. Reduced by: a 90-day deletion period, a daily check that flags any "
               "school past it, and deletion on request at any time."],
        ["li", "Loss of data. Reduced by: daily and weekly backups, an encrypted offsite copy, and a restore "
               "proved on %s rather than assumed." % ASSURANCE["backup_restore"]],
        ["li", "A pupil or parent asking what is held. Pupils do not deal with Phil directly, so requests come to "
               "you. Phil helps you answer them, including by exporting or correcting records, at no charge."],
        ["b", ""],

        ["h1", "9. Children's data"],
        ["li", "Everyone whose data is processed as a pupil is a child."],
        ["li", "Pupils do not create accounts, do not sign in, and do not interact with Phil directly."],
        ["li", "There is no profiling, no automated decision-making, no advertising and no marketing to children."],
        ["li", "Responsibility for telling parents and carers about this processing, and for obtaining consent "
               "where your lawful basis requires it, sits with the school as controller."],
        ["b", ""],

        ["h1", "10. If something goes wrong"],
        ["li", "Phil notifies the school of any personal data breach affecting its data without undue delay, and in "
               "any event within 24 hours of becoming aware."],
        ["li", "The notice describes what happened, the categories and rough number of records, the likely "
               "consequences, and what Phil has done and is doing."],
        ["li", "Whether to notify the Information Commissioner's Office or the people affected is the school's "
               "decision as controller. Phil will not make that notification on your behalf unless you ask in writing."],
        ["b", ""],

        ["h1", "11. What the school still has to decide"],
        ["p", "These are the controller's and cannot be answered by Phil:"],
        ["li", "Your lawful basis under Article 6, and your condition under Article 9 for any special category data "
               "in session notes."],
        ["li", "What you tell pupils, parents and carers about this processing, and where you tell them."],
        ["li", "Your retention schedule for pastoral records, which is the instruction Phil follows."],
        ["li", "Who holds the Phil admin account, and how often that is reviewed."],
        ["li", "Whether parents and carers are given access, and on what basis you decide a given parent is entitled to it."],
        ["li", "Whether this processing is necessary and proportionate to what you are trying to achieve, which is "
               "the question a DPIA exists to answer."],
        ["b", ""],
        ["p", "Questions about anything here: Alexander Socrates, hello@phileducation.co.uk."],
    ]


def _ropa_blocks(conn):
    """Phil's record of processing under Article 30(2).

    Generated from the live list of schools rather than maintained by hand. A
    record that has to be remembered after every new customer is a record that
    is wrong within a term, and the one time it matters is when the ICO asks
    for it, which is exactly when nobody has time to reconstruct it.

    Article 30(5) exempts small organisations, but only where the processing is
    occasional, carries no risk to rights and freedoms, and involves no special
    category data. Phil's is continuous, concerns children, and can include
    wellbeing notes. The exemption does not apply, so this is required.
    """
    schools = conn.execute(
        """SELECT e.id, e.name, e.status, e.created_at,
                  (SELECT COUNT(*) FROM pupils p WHERE p.establishment_id = e.id) AS pupils
           FROM establishments e WHERE e.type='school' ORDER BY e.name""").fetchall()
    blocks = [
        ["p", "PHIL \u00b7 BEHAVIOUR MENTORING"],
        ["p", "Record of processing activities"],
        ["p", "Processor's record under UK GDPR Article 30(2), %s"
              % datetime.date.today().strftime("%d %B %Y")],
        ["b", ""],
        ["h1", "1. The processor"],
        ["li", "Phil Education Ltd, company number %s, registered office %s."
               % (PHIL_COMPANY_NUMBER, PHIL_REGISTERED_OFFICE)],
        ["li", "ICO registration %s, registered %s." % (ICO_REFERENCE, ASSURANCE["ico_registered"])],
        ["li", "Data protection contact: Alexander Socrates, hello@phileducation.co.uk. "
               "No formal Data Protection Officer is appointed; the assessment and its "
               "reasoning are recorded in the retention policy and reviewed as Phil grows."],
        ["li", "No representative is appointed under Article 27: Phil Education Ltd is "
               "established in the United Kingdom."],
        ["b", ""],
        ["h1", "2. The controllers Phil processes for"],
    ]
    if not schools:
        blocks.append(["p", "No establishments on record."])
    for row in schools:
        agreed = conn.execute(
            """SELECT accepted_at, document_version, accepted_name FROM establishment_agreements
               WHERE establishment_id=? AND document_key=? ORDER BY id DESC LIMIT 1""",
            (row["id"], DPA_DOC_KEY)).fetchone()
        admin = conn.execute(
            """SELECT name, email FROM users WHERE establishment_id=? AND role='admin'
               AND status='active' ORDER BY id LIMIT 1""", (row["id"],)).fetchone()
        contact = ("%s, %s" % (admin["name"], admin["email"])) if admin else "no active admin on record"
        if agreed:
            terms = "Article 28 contract accepted %s (%s), by %s" % (
                agreed["accepted_at"][:10], agreed["document_version"], agreed["accepted_name"])
        else:
            terms = "NO ARTICLE 28 CONTRACT ON RECORD"
        blocks.append(["li", "%s. Status %s, on Phil since %s, %d pupil record(s). "
                             "Contact: %s. %s."
                             % (row["name"], row["status"], row["created_at"][:10],
                                row["pupils"], contact, terms)])
    blocks += [
        ["b", ""],
        ["h1", "3. Categories of processing carried out for each controller"],
        ["p", "The same categories apply to every controller; Phil runs one service and "
              "does not vary the processing between schools."],
        ["li", "Creating and maintaining pupil records: name, date of birth, year and form group."],
        ["li", "Recording mentoring sessions: dates, engagement and recall ratings, mentor "
               "notes and goals, pupil written work, safeguarding flags and notes, and the "
               "reason a course was started."],
        ["li", "Generating reports, course summaries and certificates from those records."],
        ["li", "Holding account data for the controller's staff, and for parents and carers "
               "the controller has linked to a pupil."],
        ["li", "Sending service email to the controller's staff: invitations, password "
               "resets, notifications."],
        ["li", "Retaining and then deleting records in line with the controller's "
               "instructions and the 90-day period in the agreement."],
        ["li", "No profiling, no automated decision-making, no marketing to pupils or "
               "families, and no use of any controller's data to train any model."],
        ["b", ""],
        ["h1", "4. Transfers to third countries, and the safeguards"],
        ["li", "Production data rests in EU West, Amsterdam, Netherlands, moved there from "
               "the United States on %s." % ASSURANCE["eu_migration"]],
        ["li", "Railway (hosting): Railway's primary processing operations take place in the "
               "United States. Safeguard: EU Standard Contractual Clauses with the UK "
               "International Data Transfer Addendum, executed, plus encryption at rest and "
               "encrypted transport."],
        ["li", "Stripe (payments and invoicing): transfers under the provider's own "
               "UK GDPR-recognised safeguards. No pupil data."],
        ["li", "Resend (service email): transfers under the provider's own UK GDPR-recognised "
               "safeguards. Staff names and email addresses only, no pupil data."],
        ["li", "Backblaze B2 (encrypted offsite backup): bucket held in Amsterdam."],
        ["b", ""],
        ["h1", "5. Security measures"],
        ["li", "Encryption of personal data in transit and at rest."],
        ["li", "Role-based access that follows involvement rather than job title: a mentor "
               "sees only the pupils they mentor, an admin only their own school, a parent "
               "only their linked child, and nothing crosses between schools."],
        ["li", "Two-factor authentication required on every account that can reach a pupil record."],
        ["li", "Logging of access to, and export of, safeguarding-flagged records."],
        ["li", "Phil staff access only in response to a specific, logged support request."],
        ["li", "Daily and weekly backups plus an encrypted offsite copy held separately from "
               "the primary database."],
        ["li", "Restoration tested rather than assumed: last proved %s." % ASSURANCE["backup_restore"]],
        ["li", "Separation between schools last proved %s; the boundary around parent "
               "accounts last proved %s. Both are re-run after any change to a part of the "
               "service that reads pupil data."
               % (ASSURANCE["tenant_isolation"], ASSURANCE["parent_disclosure"])],
        ["li", "A contract meeting Article 28(3) is required before any pupil data can be "
               "entered for a school, enforced by the product rather than by procedure."],
        ["b", ""],
        ["p", "Maintained by Phil Education Ltd. Generated from live records, so it is "
              "current as at the date above."],
    ]
    return blocks


@router.get("/staff/ropa")
def staff_ropa(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        blocks = _ropa_blocks(conn)
        missing = conn.execute(
            """SELECT COUNT(*) AS c FROM establishments e
               WHERE e.type='school' AND e.status='active'
                 AND NOT EXISTS (SELECT 1 FROM establishment_agreements a
                                 WHERE a.establishment_id=e.id AND a.document_key=?)""",
            (DPA_DOC_KEY,)).fetchone()["c"]
    finally:
        conn.close()
    return render("staff_ropa.html", user=user, blocks=blocks, missing=missing,
                  flash=flash_from_query(request))


@router.get("/staff/ropa/pdf")
def staff_ropa_pdf(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        blocks = _ropa_blocks(conn)
    finally:
        conn.close()
    path = pdfgen.legal_doc_pdf("ropa", blocks)
    return pdf_response(path, "phil-record-of-processing.pdf", download=True)


# ------------------------------------------------------ breaches, if any --

# The order these are worked through, written down before anything happens
# rather than improvised at eleven at night when something has.
BREACH_STEPS = [
    ("Contain it", "Stop it getting worse before working out how bad it is. "
                   "Suspend the account, revoke the key, take the route offline."),
    ("Open a log entry now", "Below, with whatever is known. An entry opened at the "
                             "time and corrected later is evidence; one written up "
                             "afterwards from memory is not."),
    ("Work out whose data and how much", "Which schools, which categories, roughly how "
                                         "many records. Approximate is fine and expected."),
    ("Tell each affected school within 24 hours", "The agreement promises this. Say what "
                                                  "happened, the categories and rough "
                                                  "numbers, the likely consequences, and "
                                                  "what has been done. Record the time it "
                                                  "was sent."),
    ("Leave the ICO decision to the school", "They are the controller. Phil does not "
                                             "notify the ICO or the people affected on "
                                             "their behalf unless they ask in writing."),
    ("Record the outcome", "Including a decision that it was not notifiable, and why. "
                           "That reasoning is the part that has to be evidenced later."),
]


@router.get("/staff/breaches")
def staff_breaches(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        entries = conn.execute(
            """SELECT b.*, e.name AS school FROM breach_log b
               LEFT JOIN establishments e ON e.id = b.establishment_id
               ORDER BY b.discovered_at DESC, b.id DESC""").fetchall()
        schools = conn.execute(
            "SELECT id, name FROM establishments WHERE type='school' ORDER BY name").fetchall()
    finally:
        conn.close()
    return render("staff_breaches.html", user=user, entries=entries, schools=schools,
                  steps=BREACH_STEPS, flash=flash_from_query(request))


@router.post("/staff/breaches")
def staff_breach_record(request):
    """Opens a log entry. Deliberately forgiving about what is known yet.

    Only the discovery time and a summary are required. Everything else can be
    filled in as the picture clears, because the alternative is someone
    deciding to come back to it later and never doing so.
    """
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    summary = request.field("summary", "").strip()
    discovered = request.field("discovered_at", "").strip()
    if not summary:
        return with_flash("/staff/breaches", "Say what happened, even roughly.", "error")
    if not discovered:
        discovered = db.now()
    estab_id = request.field("establishment_id", "").strip() or None
    conn = db.get_conn()
    try:
        seq = conn.execute("SELECT COUNT(*) AS c FROM breach_log").fetchone()["c"] + 1
        reference = "PHL-BR-%04d" % seq
        conn.execute(
            """INSERT INTO breach_log
                 (reference, discovered_at, establishment_id, summary, categories,
                  approx_records, effects, remedial, decision, recorded_by, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (reference, discovered, estab_id, summary,
             request.field("categories", "").strip(),
             request.field("approx_records", "").strip(),
             request.field("effects", "").strip(),
             request.field("remedial", "").strip(),
             request.field("decision", "").strip(),
             user["id"], db.now()))
        db.log_action(conn, user["id"], "recorded_data_breach", "breach_log", None, reference)
        conn.commit()
    finally:
        conn.close()
    return with_flash("/staff/breaches",
                      "Logged as %s. Tell every affected school within 24 hours, then "
                      "come back and record when you did." % reference)


@router.post("/staff/breaches/<entry_id>/notified")
def staff_breach_notified(request):
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    when = request.field("notified_at", "").strip() or db.now()
    conn = db.get_conn()
    try:
        entry = conn.execute("SELECT reference FROM breach_log WHERE id=?",
                             (request.params["entry_id"],)).fetchone()
        if not entry:
            return Response("Entry not found", status="404 Not Found")
        conn.execute("UPDATE breach_log SET controller_notified_at=? WHERE id=?",
                     (when, request.params["entry_id"]))
        db.log_action(conn, user["id"], "breach_controller_notified", "breach_log",
                      request.params["entry_id"], entry["reference"])
        conn.commit()
    finally:
        conn.close()
    return with_flash("/staff/breaches", "Recorded that the school was told.")


@router.get("/admin/dpia-pack")
def dpia_pack_pdf(request):
    """The processor-side pack section 12 of the agreement promises.

    Written to a path of its own per establishment: it carries the school's name,
    so a shared path would let two schools downloading at once receive each
    other's copy.
    """
    user, err = require(request, roles=["admin", "phil_staff"], accepting_agreement=True)
    if err:
        return err
    conn = db.get_conn()
    try:
        estab = conn.execute("SELECT id, name FROM establishments WHERE id=?",
                             (user["establishment_id"],)).fetchone() if user["establishment_id"] else None
    finally:
        conn.close()
    name = estab["name"] if estab else "your school"
    key = "dpia_%s" % (estab["id"] if estab else "phil")
    path = pdfgen.legal_doc_pdf(key, _dpia_pack_blocks(name))
    return pdf_response(path, "phil-dpia-information.pdf", download=True)


@router.get("/staff/agreements")
def staff_agreements(request):
    """Which schools have accepted what, and which have not.

    The one page that answers "can we evidence a processor contract for every
    school holding pupil data in Phil". A school with no record is the thing
    this page exists to make impossible to overlook.
    """
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    current = _legal_doc_version(DPA_DOC_KEY)
    today = datetime.date.today().isoformat()
    conn = db.get_conn()
    try:
        rows = conn.execute(
            """SELECT e.id, e.name, e.status, e.agreement_grace_until,
                      (SELECT COUNT(*) FROM pupils p WHERE p.establishment_id = e.id) AS pupils
               FROM establishments e
               WHERE e.type='school' ORDER BY e.name""").fetchall()
        listed = []
        for r in rows:
            row = dict(r)
            acc = conn.execute(
                """SELECT * FROM establishment_agreements
                   WHERE establishment_id=? AND document_key=?
                   ORDER BY id DESC LIMIT 1""", (r["id"], DPA_DOC_KEY)).fetchone()
            row["acceptance"] = dict(acc) if acc else None
            grace = r["agreement_grace_until"]
            if not current:
                row["state"] = "dormant"
            elif acc and acc["document_version"] == current:
                row["state"] = "accepted"
            elif grace and today <= grace:
                row["state"] = "due"
            else:
                row["state"] = "blocked"
            row["last_reminder"] = conn.execute(
                """SELECT sent_at FROM notifications
                   WHERE type='agreement_reminder' AND establishment_id=?
                   ORDER BY id DESC LIMIT 1""", (r["id"],)).fetchone()
            listed.append(row)
    finally:
        conn.close()
    order = {"blocked": 0, "due": 1, "dormant": 2, "accepted": 3}
    listed.sort(key=lambda r: (order.get(r["state"], 9), r["name"]))
    outstanding = sum(1 for r in listed if r["state"] in ("due", "blocked"))
    return render("staff_agreements.html", user=user, establishments=listed,
                  current_version=current, outstanding=outstanding,
                  rechase_days=RECHASE_DAYS, flash=flash_from_query(request))


# Long enough that a school is not chased twice over one weekend, short enough
# that a fortnight's window still gets more than one nudge.
RECHASE_DAYS = 3


def _agreement_reminder_body(admin_name, school_name, link):
    return "\n".join([
        "Hello %s," % admin_name.split(" ")[0],
        "",
        "Before Phil handles any more pupil information on behalf of %s," % school_name,
        "we need your school to accept our data processing agreement. This is the",
        "contract UK GDPR asks for between a school and a supplier that processes",
        "pupil data on its behalf.",
        "",
        "You can read it and accept it here, which takes a minute:",
        link,
        "",
        "If your school or trust would rather we signed your own version instead,",
        "reply to this email and we will arrange that.",
        "",
        "Phil Education Ltd",
        "hello@phileducation.co.uk",
    ])


def _send_agreement_reminder(conn, estab):
    """Emails every active admin at one school and raises an in-app notice.

    Returns (sent, total_admins). Writes the notification whatever the email
    does: if delivery fails the admin should still see it next time they sign
    in, because the banner alone does not say we have asked.
    """
    admins = conn.execute(
        """SELECT name, email FROM users
           WHERE establishment_id=? AND role='admin' AND status='active'""",
        (estab["id"],)).fetchall()
    if not admins:
        return 0, 0
    base = os.environ.get("APP_BASE_URL", "").rstrip("/")
    link = "%s/admin/data-agreement" % base if base else "/admin/data-agreement"
    sent = 0
    for admin in admins:
        if _send_email(admin["email"],
                       "Action needed: data processing agreement for %s" % estab["name"],
                       _agreement_reminder_body(admin["name"], estab["name"], link)):
            sent += 1
    conn.execute(
        """INSERT INTO notifications (type, recipient, establishment_id, payload,
           status, sent_at) VALUES (?,?,?,?,?,?)""",
        ("agreement_reminder", "admin", estab["id"],
         "Your school's data processing agreement has not been accepted yet. "
         "Open it from the link in your email, or go to Data agreement in your "
         "admin area.", "unread", db.now()))
    return sent, len(admins)


@router.post("/staff/agreements/remind-all")
def staff_agreement_remind_all(request):
    """Chases every school that has not accepted, in one action.

    Skips any school chased in the last few days, so pressing this twice in a
    morning does not send the same head of school three emails.
    """
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    current = _legal_doc_version(DPA_DOC_KEY)
    if not current:
        return with_flash("/staff/agreements",
                          "There is no agreement published yet, so there is nothing "
                          "to chase.", "error")
    cutoff = (datetime.datetime.utcnow()
              - datetime.timedelta(days=RECHASE_DAYS)).isoformat()
    chased, skipped, no_admin, total_sent = [], [], [], 0
    conn = db.get_conn()
    try:
        rows = conn.execute(
            """SELECT e.id, e.name FROM establishments e
               WHERE e.type='school' AND e.status='active'
                 AND NOT EXISTS (SELECT 1 FROM establishment_agreements a
                                 WHERE a.establishment_id = e.id
                                   AND a.document_key = ?
                                   AND a.document_version = ?)
               ORDER BY e.name""", (DPA_DOC_KEY, current)).fetchall()
        for estab in rows:
            recent = conn.execute(
                """SELECT sent_at FROM notifications
                   WHERE type='agreement_reminder' AND establishment_id=?
                     AND sent_at > ? ORDER BY id DESC LIMIT 1""",
                (estab["id"], cutoff)).fetchone()
            if recent:
                skipped.append(estab["name"])
                continue
            sent, admins = _send_agreement_reminder(conn, estab)
            if not admins:
                no_admin.append(estab["name"])
            else:
                chased.append(estab["name"])
                total_sent += sent
        db.log_action(conn, user["id"], "sent_agreement_reminders", None, None,
                      "%d school(s), %d email(s)" % (len(chased), total_sent))
        conn.commit()
    finally:
        conn.close()

    if not rows:
        return with_flash("/staff/agreements", "Every school has accepted. Nothing to send.")
    parts = []
    if chased:
        parts.append("Chased %d school(s), %d email(s) sent." % (len(chased), total_sent))
    if skipped:
        parts.append("Skipped %d chased in the last %d days."
                     % (len(skipped), RECHASE_DAYS))
    if no_admin:
        parts.append("No active admin at: %s." % ", ".join(no_admin))
    kind = "error" if (no_admin and not chased) else "ok"
    return with_flash("/staff/agreements", " ".join(parts) or "Nothing to send.", kind)


@router.post("/staff/agreements/<establishment_id>/remind")
def staff_agreement_remind(request):
    """Chases one school. Same path as remind-all, so the two cannot drift."""
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    conn = db.get_conn()
    try:
        estab = conn.execute("SELECT id, name FROM establishments WHERE id=?",
                             (request.params["establishment_id"],)).fetchone()
        if not estab:
            return Response("Establishment not found", status="404 Not Found")
        sent, admins = _send_agreement_reminder(conn, estab)
        db.log_action(conn, user["id"], "sent_agreement_reminder", "establishment",
                      estab["id"], "%d of %d admin(s)" % (sent, admins))
        conn.commit()
    finally:
        conn.close()
    if not admins:
        return with_flash("/staff/agreements",
                          "%s has no active admin to email." % estab["name"], "error")
    if not sent:
        return with_flash("/staff/agreements",
                          "Couldn't email %s. The in-app notice was still raised."
                          % estab["name"], "error")
    return with_flash("/staff/agreements",
                      "Reminder sent to %d admin(s) at %s." % (sent, estab["name"]))


@router.post("/staff/agreements/<establishment_id>/extend")
def staff_agreement_extend(request):
    """Pushes one school's window back.

    The window is a date on the establishment precisely so it can be moved for a
    school genuinely working through its own legal process, rather than one
    ignoring us. Without this, moving it meant editing the database by hand,
    which is not a thing to be doing to a live school at eight on a Friday.
    """
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    raw = request.field("new_until", "").strip()
    if not raw:
        return with_flash("/staff/agreements", "Pick a date to extend to.", "error")
    try:
        new_until = datetime.date.fromisoformat(raw)
    except ValueError:
        return with_flash("/staff/agreements",
                          "That date isn't valid. Use YYYY-MM-DD.", "error")
    today = datetime.date.today()
    if new_until <= today:
        return with_flash("/staff/agreements",
                          "An extension has to be in the future.", "error")
    if new_until > today + datetime.timedelta(days=180):
        return with_flash("/staff/agreements",
                          "Six months is the most this will extend by. A school that "
                          "needs longer than that needs a conversation, not a longer "
                          "window.", "error")
    reason = request.field("reason", "").strip()
    if not reason:
        return with_flash("/staff/agreements",
                          "Say why, so the audit log explains itself later.", "error")
    conn = db.get_conn()
    try:
        estab = conn.execute("SELECT id, name, agreement_grace_until FROM establishments WHERE id=?",
                             (request.params["establishment_id"],)).fetchone()
        if not estab:
            return Response("Establishment not found", status="404 Not Found")
        conn.execute("UPDATE establishments SET agreement_grace_until=? WHERE id=?",
                     (new_until.isoformat(), estab["id"]))
        db.log_action(conn, user["id"], "extended_agreement_window", "establishment",
                      estab["id"], "%s -> %s: %s" % (estab["agreement_grace_until"] or "none",
                                                     new_until.isoformat(), reason))
        conn.commit()
    finally:
        conn.close()
    return with_flash("/staff/agreements",
                      "%s now has until %s." % (estab["name"], new_until.isoformat()))


@router.post("/staff/agreements/<establishment_id>/offline")
def staff_agreement_offline(request):
    """Records a school that signed its own paper agreement.

    Without this, a trust insisting on its own template would be stuck behind a
    gate it has every right to be past. Recorded as a separate method so the
    two are never confused on the record.
    """
    user, err = require(request, roles=["phil_staff"])
    if err:
        return err
    estab_id = request.params["establishment_id"]
    name = request.field("accepted_name", "").strip()
    role_title = request.field("accepted_role", "").strip()
    note = request.field("offline_note", "").strip()
    signed_on = request.field("signed_on", "").strip()
    if not name or not role_title or not note:
        return with_flash("/staff/agreements",
                          "Need the signatory's name, their role, and a note saying "
                          "what was signed and where it is held.", "error")
    try:
        accepted_at = (datetime.date.fromisoformat(signed_on).isoformat()
                       if signed_on else db.now())
    except ValueError:
        return with_flash("/staff/agreements",
                          "Date signed must be a real date, as YYYY-MM-DD.", "error")
    conn = db.get_conn()
    try:
        estab = conn.execute("SELECT id, name FROM establishments WHERE id=?",
                             (estab_id,)).fetchone()
        if not estab:
            return Response("Establishment not found", status="404 Not Found")
        conn.execute(
            """INSERT INTO establishment_agreements
                 (establishment_id, document_key, document_version, accepted_by,
                  accepted_name, accepted_role, method, offline_note, recorded_by,
                  accepted_at)
               VALUES (?,?,?,NULL,?,?,'offline',?,?,?)""",
            (estab["id"], DPA_DOC_KEY, _legal_doc_version(DPA_DOC_KEY) or "signed separately",
             name, role_title, note, user["id"], accepted_at))
        conn.execute("UPDATE establishments SET agreement_grace_until=NULL WHERE id=?",
                     (estab["id"],))
        db.log_action(conn, user["id"], "recorded_offline_agreement", "establishment",
                      estab["id"], note)
        conn.commit()
    finally:
        conn.close()
    return with_flash("/staff/agreements",
                      "Recorded a signed agreement for %s." % estab["name"])


# How long "I need to check this first" holds the sign-in prompt off. Long
# enough to hear back from a data protection officer, short enough that it
# cannot be used to ignore this indefinitely.
AGREEMENT_SNOOZE_DAYS = 3


@router.post("/admin/data-agreement/later")
def data_agreement_later(request):
    """Lets an admin past the prompt without accepting.

    Being shown a contract and having to sign it on the spot or lose access to
    your own school's records is not a fair position to put a head in. They can
    take it away, read it, ask their data protection officer, and come back. The
    banner stays up, the deadline does not move, and the fact they deferred is
    in the audit log, so this is a delay rather than a way out.
    """
    user, err = require(request, roles=["admin"], accepting_agreement=True)
    if err:
        return err
    until = (datetime.datetime.utcnow()
             + datetime.timedelta(days=AGREEMENT_SNOOZE_DAYS)).isoformat()
    conn = db.get_conn()
    try:
        conn.execute("UPDATE establishments SET agreement_prompt_snoozed_until=? WHERE id=?",
                     (until, user["establishment_id"]))
        db.log_action(conn, user["id"], "deferred_data_agreement", "establishment",
                      user["establishment_id"], "until %s" % until[:10])
        conn.commit()
    except Exception as exc:  # noqa: BLE001  column missing until the migration runs
        print("[agreement] could not record deferral: %s" % exc)
    finally:
        conn.close()
    return with_flash("/admin", "No problem. We'll ask again in a few days, and the "
                                "reminder stays at the top of the page meanwhile.")


@router.get("/admin/data-agreement/pdf")
def data_agreement_pdf(request):
    """A copy of the agreement with this school's acceptance on the end, so the
    school holds its own record rather than having to ask us for one."""
    user, err = require(request, roles=["admin"], accepting_agreement=True)
    if err:
        return err
    conn = db.get_conn()
    try:
        row = conn.execute(
            """SELECT * FROM establishment_agreements
               WHERE establishment_id=? AND document_key=?
               ORDER BY id DESC LIMIT 1""",
            (user["establishment_id"], DPA_DOC_KEY)).fetchone()
        estab = conn.execute("SELECT name FROM establishments WHERE id=?",
                             (user["establishment_id"],)).fetchone()
    finally:
        conn.close()
    if not row:
        return with_flash("/admin/data-agreement",
                          "Nothing has been accepted yet, so there is no copy to download.",
                          "error")
    blocks = _load_legal_docs().get(DPA_DOC_KEY) or []
    if not blocks:
        return with_flash("/admin/data-agreement",
                          "The agreement text is unavailable right now.", "error")
    path = pdfgen.agreement_pdf(user["establishment_id"],
                                estab["name"] if estab else "",
                                blocks, row,
                                current_version=_legal_doc_version(DPA_DOC_KEY))
    return pdf_response(path, "phil-data-processing-agreement.pdf", download=True)


# --------------------------------------------------------------------- wsgi --

wsgi_app = make_wsgi_app(router, static_dir=STATIC_DIR)


# ---------------------------------------------------------- password reset --
# Routes register on import, so their position in this file does not matter.
# Everything below is self-contained: no new imports at the top of the file,
# no new modules.


def _send_reset_email(to_email, link):
    """Emails one reset link."""
    return _send_email(
        to_email, "Reset your Phil password",
        "Someone asked to reset the password on your Phil account.\n\n"
        f"Set a new one here, within the next hour:\n{link}\n\n"
        "If this wasn't you, ignore this email. Your password has not changed.")


def _send_twofa_reset_email(to_email, name, actor_name):
    """Tells someone their second factor was switched off by an admin.

    The whole point of letting an admin do it is that a lost phone shouldn't
    become a support ticket. The whole point of this email is that it can't be
    done quietly."""
    return _send_email(
        to_email, "Two-factor was turned off on your Phil account",
        f"Hello {name},\n\n"
        f"{actor_name} turned off two-factor authentication on your Phil account, "
        "and signed you out everywhere.\n\n"
        "If that was at your request, sign in and set it up again from your account "
        "page.\n\n"
        "If it was not, change your password now and speak to them, because someone "
        "with admin access to your school's Phil account did this.")


def _send_twofa_help_email(to_email, name, locked_out_name):
    """Asks an admin to let a colleague back in, without asserting who asked.

    The warning is the substance of this mail, not politeness around it. An
    email saying "reset my two-factor" is exactly what someone holding a stolen
    password would send, and the only check left at that point is a human one."""
    return _send_email(
        to_email, "A colleague cannot sign in to Phil",
        f"Hello {name},\n\n"
        f"{locked_out_name} signed in with the right password but could not produce a "
        "two-factor code, and asked for it to be reset.\n\n"
        "Speak to them first, in person or on a number you already have for them. "
        "This email is not evidence that they sent it: anyone who had their password "
        "could have asked for this.\n\n"
        "Once you are satisfied it is them, open your staff list in Phil and choose "
        "Reset two-factor next to their name. They will be signed out everywhere and "
        "asked to set it up again on their new phone the next time they sign in.")


def _email_html(subject, body):
    """A plain HTML version of the same text.

    Text-only mail with one bare link is, structurally, what a phishing email
    looks like, and filters score it accordingly. Sending both parts is what
    ordinary transactional mail does, and its absence stood out.

    Deliberately plain: no images, no tracking pixel, no button graphics. A
    marketing-shaped email would score worse than the text one did, and this
    has to reach someone locked out of their account.
    """
    import html as _html

    def line(text):
        text = _html.escape(text)
        # Bare URLs become real links; a filter reads a naked https:// in a
        # body as a stronger phishing signal than an anchor.
        text = re.sub(r"(https?://\S+)",
                      r'<a href="\1" style="color:#0F6E56;">\1</a>', text)
        # Single newlines become line breaks, so a link on its own line stays on
        # its own line rather than running into the sentence above it.
        return text.replace("\n", "<br>")

    paragraphs = "".join(
        '<p style="margin:0 0 14px;">%s</p>' % line(p.strip())
        for p in (body or "").split("\n\n") if p.strip())
    return (
        '<!doctype html><html><body style="margin:0;padding:24px;'
        'background:#FBF8F2;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;">'
        '<div style="max-width:520px;margin:0 auto;background:#fff;border-radius:12px;'
        'padding:28px 26px;color:#2B2A26;font-size:15px;line-height:1.6;">'
        '<p style="margin:0 0 18px;font-weight:700;color:#0F6E56;letter-spacing:.06em;'
        'font-size:13px;">PHIL</p>'
        '%s'
        '<p style="margin:22px 0 0;font-size:12.5px;color:#5F5E5A;">'
        'Phil Education Ltd &middot; structured support, real growth</p>'
        '</div></body></html>' % paragraphs)


def totp_qr_svg(otpauth_url, module_px=6):
    """An inline SVG QR code for an otpauth:// URL.

    Drawn on the server with reportlab, which is already a dependency, rather
    than sent to a QR web service: that URL contains the shared secret, and
    handing it to a third party would defeat the point of the second factor.

    Returned as inline SVG rather than an image file so there is nothing to
    store, nothing to serve, and no URL anyone could stumble across.
    """
    try:
        from reportlab.graphics.barcode import qr
    except ImportError:
        return None
    try:
        code = qr.QrCodeWidget(otpauth_url)
        # The module grid is not built until the widget is measured, so this
        # call is required rather than incidental.
        code.getBounds()
        modules = code.qr.modules
    except Exception:  # noqa: BLE001 - a missing QR must not break setup
        return None
    if not modules:
        return None
    n = len(modules)
    quiet = 2  # the spec asks for 4; 2 is enough on a light card and keeps it small
    size = (n + quiet * 2) * module_px
    # One path for every dark module beats 1,369 rects: smaller markup, and it
    # scales without seams between neighbouring squares.
    parts = []
    for row_i, row in enumerate(modules):
        for col_i, dark in enumerate(row):
            if dark:
                parts.append("M%d %dh%dv%dh-%dz" % (
                    (col_i + quiet) * module_px, (row_i + quiet) * module_px,
                    module_px, module_px, module_px))
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
            'viewBox="0 0 %d %d" role="img" aria-label="Two-factor setup QR code">'
            '<rect width="%d" height="%d" fill="#fff"/>'
            '<path d="%s" fill="#12263A"/></svg>'
            % (size, size, size, size, size, size, "".join(parts)))


def _sign_in_url():
    base = os.environ.get("APP_BASE_URL", "").rstrip("/")
    return "%s/login" % base if base else "the Phil website"


def send_welcome_email(name, email, establishment_name, plan_type, pilot_ends=None):
    """Confirms a new account to the address that registered it.

    Two jobs. It proves the address works — nothing else in signup does, so a
    typo would only surface when a password reset went nowhere and the account
    was already unreachable. And it leaves the school something in writing:
    which plan, when a pilot ends, who the admin is. A business manager
    otherwise has no record of any of it.
    """
    where = establishment_name or "your account"
    lines = ["Hello %s," % (name.split()[0] if name else "there"), "",
             "Your Phil account is ready.", ""]
    if establishment_name:
        lines.append("Establishment: %s" % establishment_name)
    lines.append("Signed in as: %s" % email)
    if plan_type == "pilot":
        lines.append("Plan: free three-week pilot"
                     + (", ending %s" % uk_date(pilot_ends) if pilot_ends else ""))
        lines += ["", "Nothing recorded during the pilot is lost if you carry on "
                      "afterwards, and no card is needed."]
    elif plan_type == "individual":
        lines.append("Plan: individual mentor")
    else:
        lines.append("Plan: school")
    lines += ["", "Sign in here: %s" % _sign_in_url(), "",
              "If you are an admin or a mentor, Phil will ask you to set up "
              "two-factor authentication the first time you sign in. It takes "
              "a minute and uses any authenticator app.", "",
              "If you did not sign up for this, reply to this email and we will "
              "remove the account.", "", "Phil Education Ltd"]
    return _send_email(email, "Your Phil account is ready — %s" % where,
                       "\n".join(lines))


def send_invite_email(name, email, establishment_name, set_password_url, role="admin"):
    """Invites someone whose account was created for them by another person.

    Used for mentors added by a school admin, admins created by Phil staff, and
    Phil staff accounts. All three share the same problem: somebody typed a
    password for somebody else.

    Deliberately does not carry the password. A password sent by email is
    permanent, forwardable and often stored unencrypted, and whoever typed it
    knows it too. A one-time link lets them set their own, which nobody else
    ever sees.
    """
    first = name.split()[0] if name else "there"
    ROLE_LINE = {
        "admin": "A Phil account has been set up for %s, with you as the administrator.",
        "mentor": "You have been added as a mentor on Phil at %s.",
        "phil_staff": "A Phil staff account has been set up for you.",
    }
    opening = ROLE_LINE.get(role, ROLE_LINE["admin"])
    if "%s" in opening:
        opening = opening % (establishment_name or "your establishment")
    body = "\n".join([
        "Hello %s," % first, "", opening, "",
        "Set your password here:", set_password_url, "",
        "The link works once and lasts a week. If it expires, use "
        "'Forgotten your password' on the sign-in page and a new one will be sent.",
        "", "Your sign-in address is %s." % email, "",
        "Phil will ask you to set up two-factor authentication the first time "
        "you sign in. It takes a minute and uses any authenticator app.", "",
        "Any questions, just reply to this email.", "", "Phil Education Ltd",
    ])
    return _send_email(email, "Set up your Phil account — %s"
                       % (establishment_name or "Phil"), body)


def invite_new_user(conn, user_id, name, email, establishment_name, role="admin"):
    """Issues a one-week token and emails the link. Returns True if it sent.

    Never raises: an account that exists is worth more than an email that did
    not, and every caller reports the failure so nobody is told it worked when
    it did not.
    """
    try:
        token = authlib.create_reset_token(
            conn, user_id, lifetime_minutes=authlib.INVITE_TOKEN_LIFETIME_MINUTES)
        base = os.environ.get("APP_BASE_URL", "").rstrip("/")
        return bool(send_invite_email(name, email, establishment_name,
                                      "%s/reset-password/%s" % (base, token), role))
    except Exception as exc:  # noqa: BLE001
        print("[mail] invite failed for %s: %s" % (email, exc))
        return False


def send_signup_notice(name, email, establishment_name, plan_type,
                       pilot_ends=None, welcome_sent=False):
    """Tells Phil that someone has just signed up.

    Without it the only way to learn about a new school was to go looking. Goes
    to hello@ unless SIGNUP_NOTIFY_EMAIL says otherwise, so the address can move
    without a code change. Holds only what the sign-up form asked for: nothing
    about pupils exists yet at this point.
    """
    to_email = os.environ.get("SIGNUP_NOTIFY_EMAIL", "hello@phileducation.co.uk")
    try:
        from zoneinfo import ZoneInfo
        when = datetime.datetime.now(ZoneInfo("Europe/London")).strftime("%d %B %Y, %H:%M")
    except Exception:  # noqa: BLE001 - no tz data: fall back to UTC, say so
        when = datetime.datetime.utcnow().strftime("%d %B %Y, %H:%M") + " UTC"
    if plan_type == "pilot":
        plan = "Free three-week pilot" + (", ending %s" % uk_date(pilot_ends) if pilot_ends else "")
    elif plan_type == "individual":
        plan = "Individual mentor"
    else:
        plan = "School"
    who = establishment_name or name or email
    lines = ["A new account has just been created on Phil.", ""]
    if establishment_name:
        lines.append("Establishment: %s" % establishment_name)
    lines += ["Plan: %s" % plan,
              "Signed up by: %s (%s)" % (name or "no name given", email),
              "When: %s" % when, ""]
    if welcome_sent:
        lines.append("Their welcome email was accepted for delivery.")
    else:
        lines.append("Their welcome email was NOT accepted for delivery. Check "
                     "Resend, and consider contacting them directly.")
    return _send_email(to_email, "New Phil sign-up: %s (%s)" % (who, plan.split(",")[0]),
                       "\n".join(lines))


def _send_email(to_email, subject, body, reply_to=None):
    """Sends one email. Returns True only if a provider accepted it.

    Phil has no email delivery anywhere else: invites create accounts directly
    and alerts are in-app. Set RESEND_API_KEY or POSTMARK_SERVER_TOKEN, plus
    MAIL_FROM, to turn real sending on. With neither set the link is written to
    the server log instead, so the flow still completes and can be tested
    before an email provider exists.

    Never raises: a provider outage must not take down the page that triggered
    it, and the caller shows the same message either way so a wrong email
    address cannot be told apart from a right one."""
    import urllib.request

    resend_key = os.environ.get("RESEND_API_KEY")
    postmark_token = os.environ.get("POSTMARK_SERVER_TOKEN")
    # A repliable address, not no-reply@. Authentication was never the problem —
    # SPF, DKIM and DMARC all pass — but Outlook scored a reset mail at SCL 5 and
    # binned it. A from-address nobody can reply to is one of the signals that
    # feeds that score, and it is the wrong message anyway: a mentor who cannot
    # get in should be able to answer the email that failed to let them.
    mail_from = os.environ.get("MAIL_FROM", "Phil <hello@send.phileducation.co.uk>")
    reply_to = reply_to or os.environ.get("MAIL_REPLY_TO", "hello@phileducation.co.uk")

    if not (resend_key or postmark_token):
        print(f"[mail] No email provider configured. To {to_email}: {subject}\n{body}")
        return False

    try:
        if resend_key:
            url = "https://api.resend.com/emails"
            payload = {"from": mail_from, "to": [to_email], "subject": subject,
                       "text": body, "html": _email_html(subject, body),
                       "reply_to": reply_to}
            headers = {"Authorization": f"Bearer {resend_key}",
                       "Content-Type": "application/json",
                       "User-Agent": "Phil/1.0"}
        else:
            url = "https://api.postmarkapp.com/email"
            payload = {"From": mail_from, "To": to_email, "Subject": subject,
                       "TextBody": body, "HtmlBody": _email_html(subject, body),
                       "ReplyTo": reply_to}
            headers = {"X-Postmark-Server-Token": postmark_token,
                       "Content-Type": "application/json",
                       "Accept": "application/json",
                       "User-Agent": "Phil/1.0"}
        request_obj = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(request_obj, timeout=10) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        print(f"[mail] Send to {to_email} failed: {exc}")
        return False


@router.get("/forgot-password")
def forgot_password_form(request):
    return render("forgot_password.html", user=None, flash=flash_from_query(request))


@router.post("/forgot-password")
def forgot_password_submit(request):
    email = request.field("email", "").strip().lower()
    conn = db.get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM users WHERE email = ? AND status = 'active'", (email,)
        ).fetchone()
        if row:
            token = authlib.create_reset_token(conn, row["id"])
            conn.commit()
            base = os.environ.get("APP_BASE_URL", "http://localhost:8000").rstrip("/")
            _send_reset_email(row["email"], f"{base}/reset-password/{token}")
    finally:
        conn.close()
    # The same answer either way. Anything else turns this form into a way of
    # testing which staff emails are registered with which school.
    return with_flash("/login", "If that email has a Phil account, a reset link is on its way.", "ok")


@router.get("/reset-password/<token>")
def reset_password_form(request):
    token = request.params["token"]
    conn = db.get_conn()
    try:
        row = authlib.user_for_reset_token(conn, token)
    finally:
        conn.close()
    if not row:
        return with_flash("/forgot-password",
                          "That link has expired or has already been used. Request a new one.", "error")
    return render("reset_password.html", user=None, email=row["email"], token=token,
                  flash=flash_from_query(request))


@router.post("/reset-password/<token>")
def reset_password_submit(request):
    token = request.params["token"]
    new_password = request.field("new_password", "")
    confirm_password = request.field("confirm_password", "")
    conn = db.get_conn()
    try:
        row = authlib.user_for_reset_token(conn, token)
        if not row:
            return with_flash("/forgot-password",
                              "That link has expired or has already been used. Request a new one.", "error")
        if len(new_password) < 8:
            return with_flash(f"/reset-password/{token}",
                              "New password needs at least 8 characters.", "error")
        if new_password != confirm_password:
            return with_flash(f"/reset-password/{token}",
                              "The two passwords do not match.", "error")
        authlib.set_password(conn, row["id"], new_password)
        authlib.consume_reset_token(conn, token)
        authlib.destroy_other_sessions(conn, row["id"])
        conn.commit()
    finally:
        conn.close()
    return with_flash("/login", "Password updated. Sign in with your new password.", "ok")


@router.post("/admin/mentors/<mentor_id>/reset-password")
def admin_mentor_reset_password(request):
    """Issues a new temporary password for one of this establishment's own
    mentors, shown once for the admin to pass on in person.

    Email is the wrong channel in a school: staff inboxes are filtered, shared,
    or only checked on site, and a mentor locked out ten minutes before a
    session cannot wait for one. Scoped hard to the admin's own establishment
    and to role='mentor', so this can never become a way to take over the
    account that could remove you."""
    user, err = require(request, roles=["admin"])
    if err:
        return err
    conn = db.get_conn()
    try:
        mentor = conn.execute(
            "SELECT * FROM users WHERE id=? AND establishment_id=? AND role='mentor' AND status='active'",
            (request.params["mentor_id"], user["establishment_id"]),
        ).fetchone()
        if not mentor:
            return Response("Not found", status="404 Not Found")
        temporary = authlib.generate_temporary_password()
        authlib.set_password(conn, mentor["id"], temporary)
        authlib.destroy_other_sessions(conn, mentor["id"])
        db.log_action(conn, user["id"], "password_reset_by_admin", "user", mentor["id"],
                      f"Temporary password issued for {mentor['name']}")
        conn.commit()
    finally:
        conn.close()
    return render_done(
        user,
        "Temporary password issued",
        f"{mentor['name']}'s password is now {temporary}. Write it down before you leave this "
        f"page, it is not shown again and nobody, including you, can look it up later. Give it to "
        f"them directly and ask them to set their own from Change password once they are in. Any "
        f"device they were signed in on has been signed out.",
        "/admin",
        back_label="Back to admin home",
    )
