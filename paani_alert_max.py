"""Paani Alert Max
pip install -r requirements.txt
Env: GEMINI_API_KEY, ADMIN_PIN. Email (optional): SMTP_HOST, SMTP_USER, SMTP_PASS, DEPT_EMAIL
DATABASE_URL (optional): Postgres link, e.g. from Neon. Without it, data stays in a local SQLite file.
Run: streamlit run paani_alert_max.py
"""
import hashlib, hmac, io, json, math, os, smtplib, sqlite3, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import folium
import pandas as pd
import streamlit as st
from folium.plugins import HeatMap
from PIL import Image, ImageOps
from streamlit_folium import st_folium
from streamlit_js_eval import get_geolocation

DB, KARACHI = "paani_max.db", (24.8607, 67.0011)
MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-latest")
# Demo routing: verify who is really responsible before real use.
DEPTS = {"Leak": "KWSC Water", "No water": "KWSC Water", "Sewage overflow": "KWSC Sewerage",
         "Flooded street": "Municipal Drainage"}
SLA = {"High": 6, "Medium": 24, "Low": 72}  # hours, demo targets
STATUSES = ["New", "Acknowledged", "In Progress", "Fixed"]
COLORS = dict(zip(STATUSES, ["red", "purple", "orange", "green"]))


# Everything except the photos, so lists do not download every image.
FIELDS = "id,kind,note,lat,lon,urgency,reason,tip,dept,status,confirms,created,address,owner"


@st.cache_resource(show_spinner=False)
def pool(url):
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool
    return ConnectionPool(url, min_size=0, max_size=5, timeout=20, open=True, check=ConnectionPool.check_connection,
                          kwargs={"row_factory": dict_row, "prepare_threshold": None, "connect_timeout": 15})


def run(sql, args=()):
    url = os.getenv("DATABASE_URL")
    if url:
        with pool(url).connection() as con:
            cur = con.execute(sql.replace("?", "%s"), args)
            return cur.fetchall() if cur.description else []
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    try:
        with con:
            return [dict(x) for x in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def get_report(rid):
    return run("SELECT * FROM reports WHERE id=?", (rid,))[0]


def karachi_time():
    """Pakistan time (UTC+5, no daylight saving), whatever clock the server uses."""
    return datetime.now(timezone(timedelta(hours=5))).replace(tzinfo=None)


def now():
    return karachi_time().isoformat(timespec="minutes")


@st.cache_resource(show_spinner=False)
def init_postgres(url):
    run("""CREATE TABLE IF NOT EXISTS reports(id SERIAL PRIMARY KEY, kind TEXT, note TEXT, lat DOUBLE PRECISION,
        lon DOUBLE PRECISION, photo BYTEA, after BYTEA, urgency TEXT, reason TEXT, tip TEXT, dept TEXT,
        status TEXT DEFAULT 'New', confirms INTEGER DEFAULT 1, created TEXT, address TEXT, owner TEXT)""")
    run("CREATE TABLE IF NOT EXISTS history(id SERIAL PRIMARY KEY, rid INTEGER, at TEXT, text TEXT)")
    run("""CREATE TABLE IF NOT EXISTS tankers(id SERIAL PRIMARY KEY, name TEXT, area TEXT, size TEXT,
        done INTEGER DEFAULT 0, owner TEXT)""")
    run("CREATE TABLE IF NOT EXISTS users(name TEXT PRIMARY KEY, salt TEXT, hash TEXT, role TEXT)")
    run("CREATE TABLE IF NOT EXISTS votes(rid INTEGER, name TEXT, UNIQUE(rid, name))")


def init_db():
    url = os.getenv("DATABASE_URL")
    if url:
        return init_postgres(url)
    run("""CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY, kind TEXT, note TEXT, lat REAL,
        lon REAL, photo BLOB, after BLOB, urgency TEXT, reason TEXT, tip TEXT, dept TEXT,
        status TEXT DEFAULT 'New', confirms INTEGER DEFAULT 1, created TEXT, address TEXT)""")
    if "address" not in [c["name"] for c in run("PRAGMA table_info(reports)")]:
        run("ALTER TABLE reports ADD COLUMN address TEXT")
    run("CREATE TABLE IF NOT EXISTS history(rid INTEGER, at TEXT, text TEXT)")
    run("CREATE TABLE IF NOT EXISTS tankers(id INTEGER PRIMARY KEY, name TEXT, area TEXT, size TEXT, done INTEGER DEFAULT 0)")
    run("CREATE TABLE IF NOT EXISTS users(name TEXT PRIMARY KEY, salt TEXT, hash TEXT, role TEXT)")
    run("CREATE TABLE IF NOT EXISTS votes(rid INTEGER, name TEXT, UNIQUE(rid, name))")
    for table in ("reports", "tankers"):
        if "owner" not in [c["name"] for c in run(f"PRAGMA table_info({table})")]:
            run(f"ALTER TABLE {table} ADD COLUMN owner TEXT")


def hashed(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()


def register(name, password, code=""):
    name = name.strip().lower()
    if len(name) < 3 or len(password) < 8:
        return "Username 3+ aur password 8+ characters ka ho."
    if run("SELECT 1 FROM users WHERE name=?", (name,)):
        return "Ye username pehle se hai."
    staff = os.getenv("ADMIN_PIN")
    if code and code != staff:
        return "Staff code ghalat hai."
    salt = os.urandom(16).hex()
    run("INSERT INTO users(name,salt,hash,role) VALUES(?,?,?,?)",
        (name, salt, hashed(password, salt), "staff" if code else "citizen"))


def login(name, password):
    u = run("SELECT * FROM users WHERE name=?", (name.strip().lower(),))
    if u and hmac.compare_digest(u[0]["hash"], hashed(password, u[0]["salt"])):
        return {"name": u[0]["name"], "role": u[0]["role"]}


def me():
    return st.session_state.user["name"]


def can_view(r):
    """Full report details are only for the person who filed it and for staff."""
    return st.session_state.user["role"] == "staff" or r["owner"] == me()


STYLE = """<style>
.hero{padding:28px;border-radius:20px;color:#fff;margin-bottom:18px;position:relative;overflow:hidden;
 background:linear-gradient(120deg,#023e8a,#0096c7,#48cae4,#023e8a);background-size:300% 300%;animation:flow 9s ease infinite}
.hero h1{color:#fff;margin:0;padding:0}
.drop{position:absolute;top:-20px;width:8px;height:14px;border-radius:50%;background:#ffffff88;animation:fall 2.4s linear infinite}
[data-testid="stMetric"]{border:1px solid #0096c7;border-radius:14px;padding:12px;animation:up .6s ease both;transition:transform .2s}
[data-testid="stMetric"]:hover{transform:translateY(-4px)}
.stButton button{border-radius:12px;transition:transform .15s}
.stButton button:hover{transform:scale(1.04)}
@keyframes flow{0%,100%{background-position:0 50%}50%{background-position:100% 50%}}
@keyframes fall{to{transform:translateY(170px);opacity:0}}
@keyframes up{from{opacity:0;transform:translateY(16px)}}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style>"""


def hero():
    drops = "".join(f'<span class="drop" style="left:{i*11+5}%;animation-delay:{i%4*.5}s"></span>' for i in range(9))
    st.markdown(STYLE + f'<div class="hero">{drops}<h1>💧 Paani Alert</h1>Report karein, mohalle ko bachayein</div>',
                unsafe_allow_html=True)


def auth():
    a, b = st.tabs(["Login", "Naya account"])
    with a, st.form("in"):
        n, p = st.text_input("Username"), st.text_input("Password", type="password")
        if st.form_submit_button("Login"):
            user = login(n, p)
            if user:
                st.session_state.user = user
                st.rerun()
            st.error("Username ya password ghalat hai.")
    with b, st.form("up"):
        n = st.text_input("Naya username")
        p = st.text_input("Naya password", type="password")
        code = st.text_input("Staff code (sirf department staff)", type="password")
        if st.form_submit_button("Account banayein"):
            problem = register(n, p, code)
            if problem:
                st.error(problem)
            else:
                st.success("Account ban gaya. Ab Login karein.")


def profile():
    mine = run("SELECT status FROM reports WHERE owner=?", (me(),))
    fixed = sum(r["status"] == "Fixed" for r in mine)
    points = len(mine) * 10 + fixed * 20
    a, b, c = st.columns(3)
    a.metric("Meri reports", len(mine))
    b.metric("Fixed", fixed)
    c.metric("Points", points)
    st.progress(min(points / 200, 1.0), text="Mohalla Hero badge (200 points)")
    st.subheader("Taaza updates")
    for h in run(f"""SELECT h.* FROM history h JOIN reports r ON r.id=h.rid WHERE r.owner=?
                 ORDER BY h.at DESC, h.{row_order()} DESC LIMIT 15""", (me(),)):
        st.info(f"PA-{h['rid']:04d} | {h['at']} | {h['text']}")
    st.subheader("Leaderboard")
    top = run("SELECT owner, COUNT(*) AS n FROM reports GROUP BY owner ORDER BY n DESC LIMIT 5")
    for i, t in enumerate(top, 1):
        st.write(f"{i}. {t['owner']}: {t['n']} reports")


def row_order():
    """Column that keeps history entries from the same minute in order."""
    return "id" if os.getenv("DATABASE_URL") else "rowid"


def log(rid, text):
    run("INSERT INTO history(rid,at,text) VALUES(?,?,?)", (rid, now(), text))


def add_report(kind, note, lat, lon, photo, urgency, reason, tip, address=""):
    rid = run("""INSERT INTO reports(kind,note,lat,lon,photo,urgency,reason,tip,dept,created,address)
        VALUES(?,?,?,?,?,?,?,?,?,?,?) RETURNING id""",
              (kind, note, lat, lon, photo, urgency, reason, tip, DEPTS[kind], now(), address))[0]["id"]
    log(rid, f"Report darj, {DEPTS[kind]} ko assign")
    return rid


def overdue(r):
    return r["status"] != "Fixed" and karachi_time() > datetime.fromisoformat(r["created"]) + timedelta(hours=SLA[r["urgency"]])


def metres(a, b, c, d):
    x = math.radians(d - b) * math.cos(math.radians((a + c) / 2))
    return math.hypot(x, math.radians(c - a)) * 6371000


def compress(file):
    img = ImageOps.exif_transpose(Image.open(file)).convert("RGB")
    img.thumbnail((800, 800))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=75)
    return out.getvalue()


def analyse(photo, kind, note, voice):
    try:
        from google import genai
        from google.genai import types
        parts = [types.Part.from_bytes(data=photo, mime_type="image/jpeg")]
        if voice:
            parts.append(types.Part.from_bytes(data=voice.getvalue(), mime_type="audio/wav"))
        parts.append(f"Karachi water complaint. Type: {kind}. Note: {note}. Use the photo and any voice note. "
                     'Return JSON: "urgency" (Low, Medium, High), "reason" and "tip" (safety tip), each one line '
                     'of Roman Urdu, and "summary" (what the voice note says, or empty).')
        res = genai.Client().models.generate_content(
            model=MODEL, contents=parts,
            config=types.GenerateContentConfig(response_mime_type="application/json"))
        d = json.loads(res.text)
        if d["urgency"] not in SLA:
            raise ValueError("bad urgency")
        return d["urgency"], d["reason"], d["tip"], d.get("summary", "")
    except Exception as e:
        print("AI error:", e)
        return "Medium", "AI check pending", "Khare paani aur taaron se door rahein", ""


def letter(r):
    return (f"Complaint PA-{r['id']:04d}\nTo: {r['dept']}\nMasla: {r['kind']} ({r['urgency']} urgency)\n"
            f"Detail: {r['reason']} {r['note']}\nTasdeeq: {r['confirms']}\nTime: {r['created']}\n"
            f"Address: {r['address'] or '-'}\n"
            f"Location: https://maps.google.com/?q={r['lat']},{r['lon']}\nBarah-e-karam is par karwai karein.")


def send_email(r):
    msg = EmailMessage()
    msg["Subject"] = f"Paani Alert PA-{r['id']:04d}: {r['kind']}"
    msg["From"], msg["To"] = os.environ["SMTP_USER"], os.environ["DEPT_EMAIL"]
    msg.set_content(letter(r))
    if r["photo"]:
        msg.add_attachment(r["photo"], maintype="image", subtype="jpeg", filename="photo.jpg")
    with smtplib.SMTP_SSL(os.environ["SMTP_HOST"], 465, timeout=20) as s:
        s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        s.send_message(msg)


@st.cache_data(ttl=3600)
def rain_mm():
    url = (f"https://api.open-meteo.com/v1/forecast?latitude={KARACHI[0]}&longitude={KARACHI[1]}"
           "&daily=precipitation_sum&timezone=auto&forecast_days=2")
    try:
        with urllib.request.urlopen(url, timeout=8) as f:
            return sum(x or 0 for x in json.load(f)["daily"]["precipitation_sum"])
    except Exception:
        return None


def my_location(key):
    if st.checkbox("Meri location use karein", key=key):
        g = get_geolocation(component_key=key + "geo")
        if g and "coords" in g:
            return g["coords"]["latitude"], g["coords"]["longitude"]


def home():
    rows = run(f"SELECT {FIELDS} FROM reports ORDER BY id")
    a, b, c = st.columns(3)
    a.metric("Khule masle", sum(r["status"] != "Fixed" for r in rows))
    b.metric("Fixed", sum(r["status"] == "Fixed" for r in rows))
    c.metric("Deadline guzri", sum(map(overdue, rows)))
    mm = rain_mm()
    if mm is not None and mm > 2:
        st.warning(f"Agle 2 din mein {mm:.0f} mm baarish ka andaza. Purane flood points se bachein.")
    here = my_location("home")
    if here:
        near = [r for r in rows if r["status"] != "Fixed" and r["urgency"] == "High"
                and metres(*here, r["lat"], r["lon"]) < 1000]
        for r in near:
            st.error(f"1 km ke andar: {r['kind']}. {r['tip']}")
        if not near:
            st.success("1 km ke andar koi High urgency report nahi.")
    st.caption("Jaan ka khatra ho to app ka intezaar na karein, emergency service ko call karein.")


def report():
    kind = st.selectbox("Masla", list(DEPTS))
    file = st.camera_input("Photo lein") if st.toggle("Camera") else st.file_uploader("Photo", ["jpg", "jpeg", "png"])
    voice = st.audio_input("Voice note (optional)")
    note = st.text_input("Note (optional)", max_chars=200)
    address = st.text_input("Address (gali, block, area, qareebi nishani)", max_chars=200)
    pin = my_location("rep") or st.session_state.get("pin")
    m = folium.Map(location=pin or KARACHI, zoom_start=15 if pin else 11)
    if pin:
        folium.Marker(pin, icon=folium.Icon(color="blue")).add_to(m)
    click = st_folium(m, height=300, use_container_width=True, key="pick").get("last_clicked")
    if click and click != st.session_state.get("click"):
        st.session_state.click, st.session_state.pin = click, (click["lat"], click["lng"])
        st.rerun()
    if not pin:
        return st.info("Map par jagah tap karein ya location on karein.")
    near = [r for r in run(f"SELECT {FIELDS} FROM reports WHERE kind=? AND status!='Fixed' ORDER BY id", (kind,))
            if metres(*pin, r["lat"], r["lon"]) <= 100]
    if near:
        rid = near[0]["id"]
        st.warning(f"Pehle se report PA-{rid:04d} mojood hai.")
        voted = bool(run("SELECT 1 FROM votes WHERE rid=? AND name=?", (rid, me())))
        if st.button("Main ne bhi dekha", disabled=voted or near[0]["owner"] == me()):
            run("UPDATE reports SET confirms=confirms+1 WHERE id=?", (rid,))
            run("INSERT INTO votes VALUES(?,?)", (rid, me()))
            log(rid, "Aik aur shehri ne tasdeeq ki")
            st.rerun()
    elif st.button("Report bhejein", type="primary"):
        if not file:
            return st.error("Photo lagayein.")
        if not address.strip():
            return st.error("Address likhein.")
        with st.spinner("AI check kar raha hai..."):
            photo = compress(file)
            urgency, reason, tip, summary = analyse(photo, kind, note, voice)
        rid = add_report(kind, f"{note} {summary}".strip(), *pin, photo, urgency, reason, tip, address.strip())
        run("UPDATE reports SET owner=? WHERE id=?", (me(), rid))
        st.balloons()
        st.success(f"Ticket PA-{rid:04d} | {urgency} | {DEPTS[kind]}. {tip}")
        try:
            send_email(get_report(rid))
            log(rid, "Department ko email bheji gayi")
            st.success("Complaint department email par bhej di gayi.")
        except Exception as e:
            print("Email error:", e)
            st.warning("Report save ho gayi, lekin email nahi gayi. Track page se share karein.")


def track():
    rows = run(f"SELECT {FIELDS} FROM reports ORDER BY id DESC")
    if not rows:
        return st.info("Abhi koi report nahi.")
    name = me()
    rows.sort(key=lambda x: x["owner"] != name)  # own tickets first
    r = st.selectbox("Ticket", rows, format_func=lambda x: f"PA-{x['id']:04d} {x['kind']} ({x['status']})"
                     + (" - meri" if x["owner"] == name else ""))
    if not can_view(r):
        st.text(f"Ticket PA-{r['id']:04d}\nMasla: {r['kind']} ({r['urgency']} urgency)\nStatus: {r['status']}\n"
                f"Department: {r['dept']}\nTasdeeq: {r['confirms']}\nTime: {r['created']}")
        return st.info("Address, location aur photo sirf report karne wale aur department staff ko dikhte hain.")
    r = get_report(r["id"])
    st.text(letter(r))
    if overdue(r):
        st.error("Deadline guzar chuki hai. Dobara bhejein.")
    for img, cap in ((r["photo"], "Pehle"), (r["after"], "Baad mein")):
        if img:
            st.image(img, caption=cap)
    st.link_button("WhatsApp par share", "https://wa.me/?text=" + urllib.parse.quote(letter(r)))
    st.link_button("KWSC helpline 1334", "tel:1334")
    st.download_button("Complaint download", letter(r), f"PA-{r['id']:04d}.txt")
    if r["status"] == "Fixed" and r["owner"] == me() and st.button("Masla abhi bhi hai, dobara kholein"):
        run("UPDATE reports SET status='New', after=NULL, created=? WHERE id=?", (now(), r["id"]))
        log(r["id"], "Shehri ne dobara khola")
        st.rerun()
    for h in run(f"SELECT * FROM history WHERE rid=? ORDER BY at, {row_order()}", (r["id"],)):
        st.write(f"{h['at']}: {h['text']}")


def live_map():
    rows = run(f"SELECT {FIELDS} FROM reports ORDER BY id")
    kinds = st.multiselect("Type", list(DEPTS), list(DEPTS))
    stats = st.multiselect("Status", STATUSES, STATUSES)
    m = folium.Map(location=KARACHI, zoom_start=11)
    if st.toggle("Hotspot heatmap (purani reports)") and rows:
        HeatMap([(r["lat"], r["lon"]) for r in rows]).add_to(m)
    for r in rows:
        if r["kind"] in kinds and r["status"] in stats:
            spot = (r["lat"], r["lon"])
            folium.Marker(spot, tooltip=f"PA-{r['id']:04d} {r['kind']} ({r['urgency']})",
                          icon=folium.Icon(color=COLORS[r["status"]])).add_to(m)
            if r["urgency"] == "High" and r["status"] != "Fixed":
                folium.Circle(spot, 200, color="red", fill=True, tooltip="Is sarak se bachein").add_to(m)
    st_folium(m, height=450, use_container_width=True, returned_objects=[], key="live")


def add_tanker(name, area, size):
    return run("INSERT INTO tankers(name,area,size,owner) VALUES(?,?,?,?) RETURNING id",
               (name, area, size, me()))[0]["id"]


def tanker():
    with st.form("t", clear_on_submit=True):
        name, area = st.text_input("Naam"), st.text_input("Area")
        size = st.selectbox("Gallons", ["1000", "2000", "3000"])
        if st.form_submit_button("Request") and name.strip() and area.strip():
            st.success(f"Token {add_tanker(name, area, size)}")
    for i, t in enumerate(run("SELECT * FROM tankers WHERE done=0 ORDER BY id"), 1):
        st.write(f"{i}. Token {t['id']}, andazan {i * 45} minute (demo)" + (" ⬅ aap" if t["owner"] == me() else ""))


def department():
    dept = st.selectbox("Department", sorted(set(DEPTS.values())))
    rows = run(f"SELECT {FIELDS} FROM reports WHERE dept=? ORDER BY id", (dept,))
    queue = sorted((r for r in rows if r["status"] != "Fixed"),
                   key=lambda r: (not overdue(r), SLA[r["urgency"]], -r["confirms"]))
    if queue:
        r = st.selectbox("Priority queue", queue,
                         format_func=lambda x: f"PA-{x['id']:04d} {x['urgency']} {x['kind']}" + (" OVERDUE" if overdue(x) else ""))
        r = get_report(r["id"])
        st.text(letter(r))
        if r["photo"]:
            st.image(r["photo"])
        status = st.selectbox("Status", STATUSES, index=STATUSES.index(r["status"]))
        remark = st.text_input("Remark")
        after = st.file_uploader("After photo", ["jpg", "jpeg", "png"])
        if st.button("Update"):
            if status == "Fixed" and not after:
                st.error("After photo zaroori hai.")
            else:
                run("UPDATE reports SET status=?, after=? WHERE id=?",
                    (status, compress(after) if after else None, r["id"]))
                log(r["id"], f"{dept}: {status}. {remark}")
                st.rerun()
        if st.button("Email bhejein"):
            try:
                send_email(r)
                log(r["id"], "Email bheji gayi")
                st.success("Email chali gayi.")
            except Exception as e:
                st.error(f"Email nahi gayi, SMTP settings check karein: {e}")
    if rows:
        df = pd.DataFrame(rows)
        st.bar_chart(df["status"].value_counts())
        st.download_button("CSV report", df.to_csv(index=False), "reports.csv")
    if st.button("Agla tanker deliver ho gaya"):
        run("UPDATE tankers SET done=1 WHERE id=(SELECT MIN(id) FROM tankers WHERE done=0)")
        st.success("Queue update ho gayi.")


st.set_page_config(page_title="Paani Alert", page_icon="💧", layout="wide")
hero()
try:
    init_db()
except Exception as e:
    print("Database error:", type(e).__name__)
    st.error("Database se rabta nahi ho saka. Thori der baad dobara koshish karein.")
    st.stop()
if "user" not in st.session_state:
    auth()
    st.stop()
user = st.session_state.user
st.sidebar.write(f"👤 {user['name']} ({user['role']})")
pages = {"🏠 Home": home, "📸 Report": report, "🔎 Track": track, "🗺️ Map": live_map,
         "🚚 Tanker": tanker, "⭐ Meri profile": profile}
if user["role"] == "staff":
    pages["🏛️ Department"] = department
choice = st.sidebar.radio("Menu", list(pages))
if st.sidebar.button("Logout"):
    st.session_state.clear()
    st.rerun()
pages[choice]()
