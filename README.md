# smart-study-planner
Smart Study Planner (Streamlit + Gemini)
Requirements: pip install -r requirements.txt
Run:  streamlit run app.py
Key:  paste it in the sidebar.

How it works
1. You enter subjects: previous %, target %, difficulty (1-5), exam date, optional topics.
2. A local scheduler turns that into priorities (bigger gap + harder + closer exam = more time)
   and fills your weekly availability with sessions.
3. Gemini enriches every session with a specific topic focus + gives overall strategy advice.
   (If Gemini is unavailable, the plan still works with generic focus labels.)
4. Calendar, weekly timetable, and an editable session table let you customise everything.
