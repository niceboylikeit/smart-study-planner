"""
Smart Study Planner (Streamlit + Gemini)

Run:  streamlit run app.py
Key:  set GEMINI_API_KEY env var, or paste it in the sidebar.

How it works
1. You enter subjects: previous %, target %, difficulty (1-5), exam date, optional topics.
2. A local scheduler turns that into priorities (bigger gap + harder + closer exam = more time)
   and fills your weekly availability with sessions.
3. Gemini enriches every session with a specific topic focus + gives overall strategy advice.
   (If Gemini is unavailable, the plan still works with generic focus labels.)
4. Calendar, weekly timetable, and an editable session table let you customise everything.
"""
import calendar as pycal
import hashlib
import html as htmllib
import json
import math
import os
import re
from datetime import date, datetime, timedelta

import pandas as pd
import streamlit as st

try:
    from streamlit_calendar import calendar as st_calendar
except ImportError:  # calendar widget is optional
    st_calendar = None

SAVE_FILE = "planner_data.json"
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
PALETTE = ["#4f46e5", "#059669", "#d97706", "#db2777", "#0891b2", "#7c3aed", "#65a30d", "#ea580c"]

st.set_page_config(page_title="Smart Study Planner", page_icon="📚", layout="wide")


def _wide():
    """Full-width kwargs that work on both old and new Streamlit versions."""
    try:
        major, minor = (int(p) for p in st.__version__.split(".")[:2])
    except Exception:
        return {"use_container_width": True}
    return {"width": "stretch"} if (major, minor) >= (1, 50) else {"use_container_width": True}


W = _wide()


def num(v, default=0.0):
    """Safe float: handles None / NaN / junk coming from empty table cells."""
    try:
        f = float(v)
        return default if math.isnan(f) else f
    except (TypeError, ValueError):
        return default


def txt(v):
    """Safe string: None / NaN become an empty string."""
    if v is None:
        return ""
    try:
        if isinstance(v, float) and math.isnan(v):
            return ""
    except TypeError:
        pass
    return str(v).strip()


def norm_time(v, default):
    try:
        return datetime.strptime(txt(v), "%H:%M").strftime("%H:%M")
    except ValueError:
        return default


def empty_blocked():
    return pd.DataFrame({"Blocked date": pd.Series([], dtype="datetime64[ns]")})


SESSION_COLS = ["Date", "Start", "End", "Subject", "Focus", "Done"]


# ----------------------------------------------------------------------------
# Defaults & persistence
# ----------------------------------------------------------------------------
def default_subjects():
    today = date.today()
    return pd.DataFrame(
        {
            "Subject": ["Mathematics", "Physics", "Chemistry"],
            "Previous %": [55, 68, 72],
            "Target %": [85, 85, 90],
            "Difficulty (1-5)": [5, 4, 3],
            "Exam date": [today + timedelta(days=30), today + timedelta(days=34), today + timedelta(days=38)],
            "Topics (comma separated, optional)": [
                "Calculus, Algebra, Probability, Vectors",
                "Mechanics, Optics, Electricity, Modern physics",
                "Organic, Inorganic, Physical chemistry",
            ],
        }
    )


def default_availability():
    return pd.DataFrame(
        {
            "Day": WEEKDAYS,
            "Hours": [2, 2, 2, 2, 2, 4, 4],
            "Start time": ["18:00"] * 5 + ["10:00"] * 2,
        }
    )


def set_all(subjects, avail, blocked, sessions, advice=""):
    """Reset every table. Bumping the versions gives the editors fresh keys,
    so stale edit-deltas from earlier data can never be re-applied."""
    ss = st.session_state
    ss.subjects_base, ss.avail_base, ss.blocked_base = subjects, avail, blocked
    ss.sessions_base = sessions.reset_index(drop=True)
    ss.subjects, ss.avail, ss.blocked = subjects.copy(), avail.copy(), blocked.copy()
    ss.sessions = ss.sessions_base.copy()
    ss.advice = advice
    ss.ver_inputs = ss.get("ver_inputs", 0) + 1
    ss.ver_sessions = ss.get("ver_sessions", 0) + 1


def init_state():
    if "subjects_base" not in st.session_state:
        set_all(default_subjects(), default_availability(), empty_blocked(), pd.DataFrame(columns=SESSION_COLS))


def save_all():
    def ser(df):
        return json.loads(df.to_json(orient="records", date_format="iso"))

    data = {
        "subjects": ser(st.session_state.subjects),
        "avail": ser(st.session_state.avail),
        "blocked": ser(st.session_state.blocked),
        "sessions": ser(st.session_state.sessions),
        "advice": st.session_state.advice,
    }
    with open(SAVE_FILE, "w") as f:
        json.dump(data, f, indent=2)


def load_all():
    with open(SAVE_FILE) as f:
        data = json.load(f)
    s = pd.DataFrame(data["subjects"])
    s["Exam date"] = pd.to_datetime(s["Exam date"]).dt.date
    b = pd.DataFrame(data["blocked"])
    if b.empty:
        b = empty_blocked()
    else:
        b["Blocked date"] = pd.to_datetime(b["Blocked date"])
    ses = pd.DataFrame(data["sessions"], columns=SESSION_COLS)
    if not ses.empty:
        ses["Date"] = pd.to_datetime(ses["Date"]).dt.date
    set_all(s, pd.DataFrame(data["avail"]), b, ses, data.get("advice", ""))


# ----------------------------------------------------------------------------
# Scheduling logic
# ----------------------------------------------------------------------------
def clean_subjects(df):
    rows, seen = [], set()
    for r in df.to_dict("records"):
        name = txt(r.get("Subject"))
        exam = r.get("Exam date")
        if not name or name in seen or exam is None or pd.isna(exam):
            continue
        if isinstance(exam, (pd.Timestamp, datetime)):
            exam = exam.date()
        seen.add(name)
        topics = txt(r.get("Topics (comma separated, optional)"))
        rows.append(
            {
                "name": name,
                "prev": min(max(num(r.get("Previous %")), 0), 100),
                "target": min(max(num(r.get("Target %")), 0), 100),
                "difficulty": int(min(max(num(r.get("Difficulty (1-5)"), 3), 1), 5)),
                "exam": exam,
                "topics": [t.strip() for t in topics.split(",") if t.strip()],
            }
        )
    return rows


def base_priority(s):
    """Bigger gap to target and higher difficulty => more study time."""
    gap = max(s["target"] - s["prev"], 0) + 5  # +5 so even strong subjects get some time
    return gap * (0.6 + 0.2 * s["difficulty"])


def priority_table(subjects):
    recs = clean_subjects(subjects)
    if not recs:
        return pd.DataFrame()
    total = sum(base_priority(s) for s in recs)
    today = date.today()
    return pd.DataFrame(
        {
            "Subject": [s["name"] for s in recs],
            "Gap to target": [max(s["target"] - s["prev"], 0) for s in recs],
            "Difficulty": [s["difficulty"] for s in recs],
            "Days left": [(s["exam"] - today).days for s in recs],
            "Priority score": [round(base_priority(s), 1) for s in recs],
            "Share of time": [f"{base_priority(s) / total:.0%}" for s in recs],
        }
    )


def parse_hhmm(txt, fallback="18:00"):
    try:
        return datetime.strptime(str(txt).strip(), "%H:%M")
    except ValueError:
        return datetime.strptime(fallback, "%H:%M")


def build_sessions(subjects, avail, blocked, session_min, break_min, start_day):
    recs = clean_subjects(subjects)
    if not recs:
        return pd.DataFrame(columns=SESSION_COLS)

    blocked_set = set()
    for v in blocked["Blocked date"].dropna():
        blocked_set.add(v.date() if isinstance(v, (pd.Timestamp, datetime)) else v)

    avail_map = {r["Day"]: r for r in avail.to_dict("records")}
    last_day = max(s["exam"] for s in recs) - timedelta(days=1)
    assigned = {s["name"]: 0 for s in recs}
    out, history = [], []
    total_assigned = 0

    day = start_day
    while day <= last_day:
        a = avail_map.get(WEEKDAYS[day.weekday()])
        hours = num(a["Hours"]) if a else 0
        active = [s for s in recs if day < s["exam"]]
        if day in blocked_set or hours <= 0 or not active:
            day += timedelta(days=1)
            continue

        slot_len = session_min + break_min
        n_slots = int((hours * 60 + break_min) // slot_len)
        t = parse_hhmm(txt(a["Start time"]) or "18:00")

        for _ in range(n_slots):
            weights = {}
            for s in active:
                days_left = (s["exam"] - day).days
                boost = 1.6 if days_left <= 3 else 1.3 if days_left <= 7 else 1.0
                weights[s["name"]] = base_priority(s) * boost
            wsum = sum(weights.values())
            deficits = {
                n: (w / wsum) * (total_assigned + 1) - assigned[n] for n, w in weights.items()
            }
            ranked = sorted(deficits, key=deficits.get, reverse=True)
            pick = ranked[0]
            # avoid 3 identical sessions in a row when there are alternatives
            if len(history) >= 2 and history[-1] == history[-2] == pick and len(ranked) > 1:
                pick = ranked[1]

            end = t + timedelta(minutes=session_min)
            if end.day != t.day:  # would run past midnight: stop for today
                break
            out.append(
                {
                    "Date": day,
                    "Start": t.strftime("%H:%M"),
                    "End": end.strftime("%H:%M"),
                    "Subject": pick,
                    "Focus": "Revision & practice",
                    "Done": False,
                }
            )
            assigned[pick] += 1
            total_assigned += 1
            history.append(pick)
            t = end + timedelta(minutes=break_min)
        day += timedelta(days=1)

    return pd.DataFrame(out, columns=SESSION_COLS)


# ----------------------------------------------------------------------------
# Gemini
# ----------------------------------------------------------------------------
SDK_HELP = (
    "Gemini SDK not found in this Python. Stop the app and run:  python -m pip install -U google-genai  "
    "then start it again with:  python -m streamlit run app.py"
)


def sdk_available():
    """True if either the new (google-genai) or old (google-generativeai) SDK can be imported."""
    for mod in ("google.genai", "google.generativeai"):
        try:
            __import__(mod)
            return True
        except Exception:
            continue
    return False


def gemini_json(api_key, model, prompt):
    raw = None
    try:
        from google import genai  # new SDK: pip install google-genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.4),
        )
        raw = resp.text
    except ImportError:
        try:  # older SDK: pip install google-generativeai
            import google.generativeai as old_genai

            old_genai.configure(api_key=api_key)
            resp = old_genai.GenerativeModel(model).generate_content(
                prompt, generation_config={"response_mime_type": "application/json", "temperature": 0.4}
            )
            raw = resp.text
        except ImportError:
            raise RuntimeError(SDK_HELP) from None
    raw = (raw or "").strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()  # just in case of code fences
    return json.loads(raw)


def enrich_with_gemini(api_key, model, subjects, sessions, progress=None):
    """Ask Gemini for a focus per session and overall advice.
    Returns (sessions, advice, errors). A failure in one step never loses the other."""
    recs = clean_subjects(subjects)
    today = date.today()
    errors = []
    subj_lines = "\n".join(
        f"- {s['name']}: previous {s['prev']:.0f}%, target {s['target']:.0f}%, difficulty {s['difficulty']}/5, "
        f"exam in {(s['exam'] - today).days} days ({s['exam']}), topics: {', '.join(s['topics']) or 'not given (infer a typical syllabus)'}"
        for s in recs
    )

    advice = ""
    advice_prompt = f"""You are an expert study coach. Student profile:
{subj_lines}

Return JSON: {{"advice": "<max 180 words, markdown bullets: overall strategy, how to split time between
subjects, revision/mock-test cadence, and one tip per subject based on its gap and difficulty>"}}"""
    try:
        data = gemini_json(api_key, model, advice_prompt)
        advice = data.get("advice", "") if isinstance(data, dict) else ""
    except Exception as exc:
        errors.append(f"advice: {exc}")

    sessions = sessions.copy()
    chunk = 40
    total_chunks = max(1, (len(sessions) + chunk - 1) // chunk)
    for ci, start in enumerate(range(0, len(sessions), chunk)):
        part = sessions.iloc[start : start + chunk]
        lines = "\n".join(f"{idx}|{r.Date}|{r.Subject}|{r.Start}-{r.End}" for idx, r in part.iterrows())
        prompt = f"""You are an expert study coach. Student profile:
{subj_lines}

Below are study sessions (index|date|subject|time). For EACH one, write a short specific focus
(max 9 words) naming a topic from that subject plus an activity (learn, practice problems, past papers,
revise, mock test). Cover the whole syllabus progressively, put harder/weaker topics earlier, and make the
last 3 days before each exam revision and mock-test heavy. Don't repeat the same topic back to back.

{lines}

Return JSON: {{"sessions": [{{"i": <index>, "focus": "<text>"}}]}}"""
        try:
            data = gemini_json(api_key, model, prompt)
            items = data.get("sessions", []) if isinstance(data, dict) else data
            for item in items:
                try:
                    i = int(item["i"])
                    if i in sessions.index:
                        sessions.at[i, "Focus"] = str(item["focus"])
                except (KeyError, ValueError, TypeError):
                    continue
        except Exception as exc:
            errors.append(f"session focus: {exc}")
            break  # most likely a key/quota/model problem: don't retry every chunk
        if progress:
            progress.progress((ci + 1) / total_chunks, text="Gemini is writing your session focus...")
    return sessions, advice, errors


# ----------------------------------------------------------------------------
# Calendar / export helpers
# ----------------------------------------------------------------------------
def subject_colors(subjects):
    names = [s["name"] for s in clean_subjects(subjects)]
    return {n: PALETTE[i % len(PALETTE)] for i, n in enumerate(names)}


def to_dt(d, hhmm):
    t = parse_hhmm(txt(hhmm) or "18:00")
    return datetime.combine(d, t.time())


def calendar_events(sessions, subjects):
    colors = subject_colors(subjects)
    events = []
    for r in sessions.to_dict("records"):
        if pd.isna(r["Date"]):
            continue
        done = (not pd.isna(r.get("Done"))) and bool(r.get("Done"))
        events.append(
            {
                "title": f"{'✅ ' if done else ''}{txt(r['Subject'])}: {txt(r['Focus']) or 'Study'}",
                "start": to_dt(r["Date"], r["Start"]).isoformat(),
                "end": to_dt(r["Date"], r["End"]).isoformat(),
                "color": "#9ca3af" if done else colors.get(r["Subject"], "#4f46e5"),
            }
        )
    for s in clean_subjects(subjects):
        events.append(
            {
                "title": f"📝 EXAM: {s['name']}",
                "start": s["exam"].isoformat(),
                "allDay": True,
                "color": "#dc2626",
            }
        )
    return events


CAL_CSS = (
    "<style>"
    ".sp-wrap{overflow-x:auto}"
    ".sp-cal{width:100%;min-width:720px;border-collapse:collapse;table-layout:fixed;font-size:12px}"
    ".sp-cal th{padding:6px;text-align:center;border:1px solid rgba(128,128,128,.35);background:rgba(128,128,128,.14)}"
    ".sp-cal td{vertical-align:top;height:100px;padding:4px;border:1px solid rgba(128,128,128,.35)}"
    ".sp-out{opacity:.4}"
    ".sp-today{outline:2px solid #4f46e5;outline-offset:-2px}"
    ".sp-d{font-weight:600;margin-bottom:2px}"
    ".sp-chip{display:block;color:#fff;border-radius:4px;padding:1px 5px;margin-bottom:2px;"
    "white-space:nowrap;overflow:hidden;text-overflow:ellipsis}"
    ".sp-done{opacity:.45;text-decoration:line-through}"
    ".sp-more{opacity:.7}"
    "</style>"
)


def month_grid_html(year, month, sessions, subjects):
    """Dependency-free month calendar (pure HTML/CSS) with colour-coded sessions and exam markers."""
    colors = subject_colors(subjects)
    by_day, exams = {}, {}
    for r in sessions.to_dict("records"):
        if pd.isna(r["Date"]):
            continue
        by_day.setdefault(r["Date"], []).append(r)
    for s in clean_subjects(subjects):
        exams.setdefault(s["exam"], []).append(s["name"])

    today = date.today()
    esc = htmllib.escape
    rows = ["<tr>" + "".join(f"<th>{d}</th>" for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")) + "</tr>"]
    for week in pycal.Calendar(firstweekday=0).monthdatescalendar(year, month):
        cells = []
        for d in week:
            cls = []
            if d.month != month:
                cls.append("sp-out")
            if d == today:
                cls.append("sp-today")
            parts = [f'<div class="sp-d">{d.day}</div>']
            for name in exams.get(d, []):
                parts.append(f'<span class="sp-chip" style="background:#dc2626" title="Exam">📝 {esc(name)}</span>')
            items = sorted(by_day.get(d, []), key=lambda r: txt(r["Start"]))
            for r in items[:4]:
                done = (not pd.isna(r.get("Done"))) and bool(r.get("Done"))
                tip = f"{txt(r['Start'])}-{txt(r['End'])} {txt(r['Subject'])}: {txt(r['Focus']) or 'Study'}"
                parts.append(
                    f'<span class="sp-chip{" sp-done" if done else ""}" '
                    f'style="background:{colors.get(r["Subject"], "#4f46e5")}" title="{esc(tip)}">'
                    f'{esc(txt(r["Start"]))} {esc(txt(r["Subject"]))}</span>'
                )
            if len(items) > 4:
                parts.append(f'<div class="sp-more">+{len(items) - 4} more</div>')
            cells.append(f'<td class="{" ".join(cls)}">{"".join(parts)}</td>')
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return CAL_CSS + '<div class="sp-wrap"><table class="sp-cal">' + "".join(rows) + "</table></div>"


def make_ics(sessions, subjects):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Smart Study Planner//EN"]
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    for i, r in enumerate(sessions.to_dict("records")):
        if pd.isna(r["Date"]):
            continue
        s, e = to_dt(r["Date"], r["Start"]), to_dt(r["Date"], r["End"])
        lines += [
            "BEGIN:VEVENT",
            f"UID:study-{i}-{stamp}@planner",
            f"DTSTAMP:{stamp}",
            f"DTSTART:{s.strftime('%Y%m%dT%H%M%S')}",
            f"DTEND:{e.strftime('%Y%m%dT%H%M%S')}",
            f"SUMMARY:{txt(r['Subject'])} - {txt(r['Focus']) or 'Study'}",
            "END:VEVENT",
        ]
    for i, s in enumerate(clean_subjects(subjects)):
        lines += [
            "BEGIN:VEVENT",
            f"UID:exam-{i}-{stamp}@planner",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{s['exam'].strftime('%Y%m%d')}",
            f"SUMMARY:EXAM - {s['name']}",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines)


def weekly_grid(sessions, week_start):
    days = [week_start + timedelta(days=i) for i in range(7)]
    df = sessions[sessions["Date"].isin(days)].copy()
    if df.empty:
        return pd.DataFrame()
    df["Slot"] = df["Start"] + "-" + df["End"]
    df["Cell"] = df["Subject"] + " — " + df["Focus"]
    df["Col"] = df["Date"].apply(lambda d: d.strftime("%a %d %b"))
    grid = df.pivot_table(index="Slot", columns="Col", values="Cell", aggfunc=" | ".join).fillna("")
    order = [d.strftime("%a %d %b") for d in days if d.strftime("%a %d %b") in grid.columns]
    return grid[order]


# ----------------------------------------------------------------------------
# UI
# ----------------------------------------------------------------------------
init_state()
ss = st.session_state

with st.sidebar:
    st.title("📚 Study Planner")
    api_key = st.text_input("Gemini API key", value=os.getenv("GEMINI_API_KEY", ""), type="password")
    model = st.text_input("Gemini model", value="gemini-2.5-flash", help="Any Gemini model that supports JSON output")
    if not sdk_available():
        st.warning("Gemini SDK not installed. Run: `python -m pip install -U google-genai` and restart the app.")
    st.divider()
    session_min = st.slider("Session length (min)", 25, 120, 50, step=5)
    break_min = st.slider("Break between sessions (min)", 0, 30, 10, step=5)
    start_day = st.date_input("Plan starts on", value=date.today())
    st.divider()
    c1, c2 = st.columns(2)
    if c1.button("💾 Save", **W):
        save_all()
        st.toast("Saved to planner_data.json")
    if c2.button("📂 Load", **W):
        if os.path.exists(SAVE_FILE):
            load_all()
            st.rerun()
        else:
            st.warning("No saved file yet.")

tab_setup, tab_cal, tab_tt, tab_prog = st.tabs(["1️⃣ Setup", "2️⃣ Calendar", "3️⃣ Timetable", "4️⃣ Progress"])

# NOTE: the blocks below run in this order (Setup -> Timetable -> Calendar -> Progress) so that the
# calendar and progress always see the timetable edits from the SAME run. The tab order on screen is
# fixed by the st.tabs() call above.

# ---- Setup ------------------------------------------------------------------
with tab_setup:
    st.subheader("Subjects")
    st.caption("Add or remove rows freely. Topics are optional but help Gemini plan the syllabus.")
    ss.subjects = st.data_editor(
        ss.subjects_base,
        num_rows="dynamic",
        hide_index=True,
        key=f"subjects_editor_{ss.ver_inputs}",
        column_config={
            "Previous %": st.column_config.NumberColumn(min_value=0, max_value=100, step=1),
            "Target %": st.column_config.NumberColumn(min_value=0, max_value=100, step=1),
            "Difficulty (1-5)": st.column_config.NumberColumn(min_value=1, max_value=5, step=1),
            "Exam date": st.column_config.DateColumn(format="DD MMM YYYY"),
        },
        **W,
    )

    left, right = st.columns([3, 2])
    with left:
        st.subheader("Weekly availability")
        st.caption("Hours you can study each weekday and when you start (24h HH:MM). Use 0 for a rest day.")
        ss.avail = st.data_editor(
            ss.avail_base,
            hide_index=True,
            key=f"avail_editor_{ss.ver_inputs}",
            disabled=["Day"],
            column_config={"Hours": st.column_config.NumberColumn(min_value=0, max_value=14, step=0.5)},
            **W,
        )
    with right:
        st.subheader("Blocked dates")
        st.caption("Holidays, events, travel...")
        ss.blocked = st.data_editor(
            ss.blocked_base,
            num_rows="dynamic",
            hide_index=True,
            key=f"blocked_editor_{ss.ver_inputs}",
            column_config={"Blocked date": st.column_config.DateColumn(format="DD MMM YYYY")},
            **W,
        )

    pt = priority_table(ss.subjects)
    if not pt.empty:
        st.subheader("How your time will be weighted")
        st.dataframe(pt, hide_index=True, **W)

    use_ai = st.checkbox("Use Gemini for topic focus + advice", value=True)
    if st.button("✨ Generate my study plan", type="primary"):
        if pt.empty:
            st.error("Add at least one subject with a name and an exam date.")
        else:
            sessions = build_sessions(ss.subjects, ss.avail, ss.blocked, session_min, break_min, start_day)
            if sessions.empty:
                st.error("No free slots found. Check availability, start date and exam dates.")
            else:
                advice = ""
                if use_ai and api_key:
                    bar = st.progress(0, text="Asking Gemini...")
                    sessions, advice, errors = enrich_with_gemini(api_key, model, ss.subjects, sessions, bar)
                    bar.empty()
                    if errors:
                        st.warning("Gemini had a problem, so part of the plan uses generic focus text: " + " | ".join(errors))
                elif use_ai:
                    st.info("No API key set, so I used the algorithmic plan without AI focus topics.")
                # fresh base + fresh editor key => no stale edits from the previous plan
                ss.sessions_base = sessions.reset_index(drop=True)
                ss.sessions = ss.sessions_base.copy()
                ss.advice = advice
                ss.ver_sessions += 1
                st.success(f"Created {len(sessions)} sessions. Check the Calendar and Timetable tabs.")

    if ss.advice:
        st.subheader("🧠 Coach's advice")
        st.markdown(ss.advice)

# ---- Timetable (runs before Calendar/Progress so they see fresh edits) -------
with tab_tt:
    if ss.sessions_base.empty:
        st.info("Generate a plan in the Setup tab first.")
    else:
        grid_box = st.container()  # filled below, shown above the editor

        st.subheader("Edit your timetable")
        st.caption(
            "Change times (HH:MM), swap subjects, rewrite focus, tick Done, add rows (➕) or delete them "
            "(select row, press Delete). Changes flow into the Calendar and Progress tabs."
        )
        subject_names = [s["name"] for s in clean_subjects(ss.subjects)]
        for n in ss.sessions_base["Subject"].dropna().unique():  # keep old names selectable after a rename
            if n not in subject_names:
                subject_names.append(n)
        edited = st.data_editor(
            ss.sessions_base,
            num_rows="dynamic",
            hide_index=True,
            key=f"session_editor_{ss.ver_sessions}",
            column_config={
                "Date": st.column_config.DateColumn(format="DD MMM YYYY"),
                "Subject": st.column_config.SelectboxColumn(options=subject_names),
                "Done": st.column_config.CheckboxColumn(),
            },
            **W,
        )
        edited = edited.dropna(subset=["Date", "Subject"]).copy()
        if not edited.empty:  # (all rows deleted is a valid state)
            edited["Start"] = edited["Start"].apply(lambda v: norm_time(v, "18:00"))
            edited["End"] = [
                norm_time(e, (parse_hhmm(s) + timedelta(minutes=session_min)).strftime("%H:%M"))
                for s, e in zip(edited["Start"], edited["End"])
            ]
            edited["Focus"] = edited["Focus"].apply(lambda v: txt(v) or "Study")
            edited["Done"] = edited["Done"].fillna(False).astype(bool)
            edited = edited.sort_values(["Date", "Start"])
        edited = edited.reset_index(drop=True)
        ss.sessions = edited

        bad = int((edited["End"] <= edited["Start"]).sum())
        if bad:
            st.warning(f"{bad} session(s) end at or before their start time; they count as 0 hours.")

        with grid_box:
            st.subheader("Weekly view")
            if edited.empty:
                st.caption("No sessions left.")
            else:
                first = min(edited["Date"])
                monday = first - timedelta(days=first.weekday())
                weeks = int((max(edited["Date"]) - monday).days // 7) + 1
                wk = st.selectbox(
                    "Week",
                    range(weeks),
                    format_func=lambda i: f"Week of {(monday + timedelta(weeks=i)).strftime('%d %b %Y')}",
                )
                grid = weekly_grid(edited, monday + timedelta(weeks=wk))
                if grid.empty:
                    st.caption("No sessions this week.")
                else:
                    st.dataframe(grid, **W)

        c1, c2 = st.columns(2)
        c1.download_button("⬇️ Download CSV", edited.to_csv(index=False), "timetable.csv", "text/csv", **W)
        c2.download_button("⬇️ Download .ics", make_ics(edited, ss.subjects), "study_plan.ics", "text/calendar", **W)

# ---- Calendar ---------------------------------------------------------------
with tab_cal:
    ses = ss.sessions
    if ses.empty:
        st.info("Generate a plan in the Setup tab first.")
    else:
        view = st.radio(
            "Calendar view",
            ["Month grid", "Interactive (FullCalendar)"],
            horizontal=True,
            help="Month grid always works. Interactive needs the streamlit-calendar package.",
        )
        if view == "Month grid":
            all_days = list(ses["Date"]) + [s["exam"] for s in clean_subjects(ss.subjects)]
            first_m = date(min(all_days).year, min(all_days).month, 1)
            last_m = date(max(all_days).year, max(all_days).month, 1)
            months, m = [], first_m
            while m <= last_m:
                months.append(m)
                m = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
            today_m = date.today().replace(day=1)
            default_i = months.index(today_m) if today_m in months else 0
            pick = st.selectbox(
                "Month", range(len(months)), index=default_i, format_func=lambda i: months[i].strftime("%B %Y")
            )
            chosen = months[pick]
            st.markdown(month_grid_html(chosen.year, chosen.month, ses, ss.subjects), unsafe_allow_html=True)
            st.caption("🟥 = exam day. Greyed, struck-through sessions are marked Done. Hover a session to see its focus.")
            in_month = ses[[d.year == chosen.year and d.month == chosen.month for d in ses["Date"]]]
            if not in_month.empty:
                with st.expander("Sessions this month (list)"):
                    st.dataframe(in_month[["Date", "Start", "End", "Subject", "Focus", "Done"]], hide_index=True, **W)
        else:
            events = calendar_events(ses, ss.subjects)
            if st_calendar is None:
                st.warning(
                    "The interactive calendar needs an extra package. Stop the app and run: "
                    "`python -m pip install -U streamlit-calendar`, then restart. "
                    "Until then, use the Month grid view."
                )
            else:
                # key depends on the events so the calendar always refreshes when the plan changes
                cal_key = "cal_" + hashlib.md5(json.dumps(events, sort_keys=True).encode()).hexdigest()[:10]
                st_calendar(
                    events=events,
                    options={
                        "initialView": "dayGridMonth",
                        "initialDate": min(ses["Date"]).isoformat(),
                        "headerToolbar": {
                            "left": "prev,next today",
                            "center": "title",
                            "right": "dayGridMonth,timeGridWeek,timeGridDay,listWeek",
                        },
                        "height": 700,
                        "firstDay": 1,
                    },
                    key=cal_key,
                )
        st.download_button(
            "📅 Export to Google/Apple/Outlook calendar (.ics)",
            make_ics(ses, ss.subjects),
            file_name="study_plan.ics",
            mime="text/calendar",
            key="ics_calendar_tab",
        )

# ---- Progress ---------------------------------------------------------------
with tab_prog:
    ses = ss.sessions
    if ses.empty:
        st.info("Generate a plan in the Setup tab first.")
    else:
        hours = []
        for r in ses.to_dict("records"):
            delta = (to_dt(r["Date"], r["End"]) - to_dt(r["Date"], r["Start"])).total_seconds() / 3600
            hours.append(max(delta, 0.0))
        ses = ses.assign(Hours=hours)
        done_h, total_h = ses.loc[ses["Done"], "Hours"].sum(), ses["Hours"].sum()
        frac = float(done_h / total_h) if total_h else 0.0
        m1, m2, m3 = st.columns(3)
        m1.metric("Sessions done", f"{int(ses['Done'].sum())} / {len(ses)}")
        m2.metric("Hours done", f"{done_h:.1f} / {total_h:.1f}")
        m3.metric("Completion", f"{frac:.0%}")
        st.progress(min(max(frac, 0.0), 1.0))

        by_subj = ses.pivot_table(index="Subject", columns="Done", values="Hours", aggfunc="sum").fillna(0)
        by_subj = by_subj.rename(columns={True: "Done", False: "Remaining"})
        st.bar_chart(by_subj)

        today = date.today()
        st.subheader("Countdown")
        for s in clean_subjects(ss.subjects):
            left_days = (s["exam"] - today).days
            st.write(
                f"**{s['name']}** — {s['exam']:%d %b %Y} ({max(left_days, 0)} days left) · "
                f"target {s['target']:.0f}% (was {s['prev']:.0f}%)"
            )
