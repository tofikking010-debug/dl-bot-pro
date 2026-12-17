import os, gc, re, time, uuid, json, difflib, threading
from urllib.parse import urljoin
import requests, urllib3
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
try:
    import lxml  # noqa: F401
    BS_PARSER = "lxml"
except Exception:
    BS_PARSER = "html.parser"

BASE_DIR = "/tmp/dl_bot_pro"
CERT_DIR = os.path.join(BASE_DIR, "certs")
STATE_FILE = os.path.join(BASE_DIR, "state.json")
QCACHE_FILE = os.path.join(BASE_DIR, "qcache.json")
os.makedirs(CERT_DIR, exist_ok=True)

state_lock = threading.Lock()
cache_lock = threading.Lock()
ai_lock = threading.Lock()
inflight_lock = threading.Lock()

quiz_sem = threading.Semaphore(10)
note_sem = threading.Semaphore(8)

global_qcache = {}
provisional_qcache = {}
inflight_questions = {}
dead_pairs = set()
pair_cooldown = {}

PROVIDERS = {
    "cerebras": ("https://api.cerebras.ai/v1/chat/completions", ["llama-3.3-70b", "llama3.1-8b"]),
    "groq": ("https://api.groq.com/openai/v1/chat/completions", ["llama-3.3-70b-versatile", "meta-llama/llama-4-scout-17b-16e-instruct", "llama-3.1-8b-instant"]),
    "openrouter": ("https://openrouter.ai/api/v1/chat/completions", ["meta-llama/llama-3.3-70b-instruct:free", "google/gemini-2.0-flash-exp:free", "qwen/qwen3-32b:free", "openrouter/free"]),
    "gemini": ("", ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-2.0-flash", "gemini-3.5-flash-lite"]),
}

state = {
    "paused": False,
    "concurrency": 3,
    "courses": "",
    "api_keys": [],
    "base_url": os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/"),
    "accounts": [],
    "certs": [],
    "logs": ["🟢 DL Bot Pro v3 (24/7 ON) ዝግጁ ነው — Anti-Timeout + Fast Login + Live Logs!"]
}

BAD_NAMES = {
    "user profile", "profile", "my profile", "public profile", "view profile", "edit profile",
    "dashboard", "my courses", "home", "site home", "log in", "login", "log out", "logout",
    "menu", "user menu", "notifications", "messages", "preferences", "grades", "calendar",
    "private files", "reports", "switch role", "digital amhara", "digital literacy", "welcome",
    "user", "guest", "skip to main content", "navigation", "toggle", "close", "search",
    "my account", "account", "settings", "language", "accessibility", "digital amhara learning",
    "course overview", "recently accessed courses", "timeline", "online users"
}

def make_soup(html):
    return BeautifulSoup(html, BS_PARSER)

def load_disk():
    global global_qcache
    try:
        if os.path.exists(QCACHE_FILE):
            with open(QCACHE_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                global_qcache = d
    except Exception:
        pass
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                s = json.load(f)
            state["certs"] = s.get("certs", [])
            state["api_keys"] = s.get("api_keys", [])
            state["concurrency"] = int(s.get("concurrency", 3))
            state["courses"] = s.get("courses", "")
            accs = s.get("accounts", [])
            for a in accs:
                if a.get("status") == "running":
                    a["status"] = "queued"
                    a["step"] = "ሰርቨሩ እንደገና ሲነሳ ራሱ ይቀጥላል..."
                a["cancel"] = False
            state["accounts"] = accs
            if s.get("logs"):
                state["logs"] = s["logs"][-150:]
    except Exception:
        pass

def save_qcache():
    try:
        with cache_lock:
            snap = dict(global_qcache)
        with open(QCACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
    except Exception:
        pass

def save_state():
    try:
        with state_lock:
            snap = {
                "concurrency": state["concurrency"],
                "courses": state["courses"],
                "api_keys": state["api_keys"],
                "accounts": [{k: v for k, v in a.items() if k != "cancel"} for a in state["accounts"]],
                "certs": state["certs"],
                "logs": state["logs"][-150:]
            }
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
    except Exception:
        pass

load_disk()

def log(msg):
    t = time.strftime("%H:%M:%S")
    with state_lock:
        state["logs"].append(f"[{t}] {msg}")
        if len(state["logs"]) > 300:
            state["logs"] = state["logs"][-300:]

def is_acc_alive(acc_id):
    with state_lock:
        if state["paused"]:
            return False
        for a in state["accounts"]:
            if a["id"] == acc_id:
                return not a.get("cancel", False)
    return False

def upd_acc(acc_id, **kw):
    inc = kw.pop("inc_cert", False)
    with state_lock:
        for a in state["accounts"]:
            if a["id"] == acc_id:
                for k, v in kw.items():
                    if v is not None:
                        a[k] = v
                if inc:
                    a["certs_count"] = sum(
                        1 for c in state["certs"]
                        if c.get("acc_id") == acc_id and c.get("is_pdf")
                    )
                break

def make_session(pool=12, verify=False):
    s = requests.Session()
    s.verify = verify
    ad = HTTPAdapter(pool_connections=pool, pool_maxsize=pool, max_retries=0)
    s.mount("https://", ad)
    s.mount("http://", ad)
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120.0.0.0 Mobile Safari/537.36",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive"
    })
    return s

def sleep_acc(acc_id, sec):
    end = time.time() + sec
    while is_acc_alive(acc_id) and time.time() < end:
        time.sleep(min(0.4, max(0.05, end - time.time())))

def _short_err(e):
    return f"{type(e).__name__}: {str(e)[:45]}"

def q_get(s, u, acc_id, to=45, user_sem=None, allow_redirects=True, tag="", retries=5):
    last_err = None
    rto = max(to, 40)
    cto = 25
    for i in range(retries):
        if not is_acc_alive(acc_id):
            raise RuntimeError("ቆሟል")
        t0 = time.time()
        try:
            if user_sem:
                with user_sem:
                    with quiz_sem:
                        return s.get(u, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects)
            with quiz_sem:
                return s.get(u, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects)
        except Exception as e:
            last_err = e
            if not is_acc_alive(acc_id):
                raise
            if i < retries - 1:
                ws = min(10.0, 2.0 * (i + 1))
                lbl = f"[{tag}] " if tag else ""
                log(f"⏳ {lbl}ኔትወርክ ዘገየ ({_short_err(e)}, {int(time.time()-t0)}s) — retry {i+2}/{retries}...")
                sleep_acc(acc_id, ws)
    raise last_err

def q_post(s, u, acc_id, data=None, jd=None, to=48, user_sem=None, allow_redirects=True, tag="", retries=5):
    last_err = None
    rto = max(to, 42)
    cto = 25
    for i in range(retries):
        if not is_acc_alive(acc_id):
            raise RuntimeError("ቆሟል")
        t0 = time.time()
        try:
            if user_sem:
                with user_sem:
                    with quiz_sem:
                        return s.post(u, json=jd, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects) if jd is not None else s.post(u, data=data, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects)
            with quiz_sem:
                return s.post(u, json=jd, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects) if jd is not None else s.post(u, data=data, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects)
        except Exception as e:
            last_err = e
            if not is_acc_alive(acc_id):
                raise
            if i < retries - 1:
                ws = min(10.0, 2.0 * (i + 1))
                lbl = f"[{tag}] " if tag else ""
                log(f"⏳ {lbl}POST ዘገየ ({_short_err(e)}, {int(time.time()-t0)}s) — retry {i+2}/{retries}...")
                sleep_acc(acc_id, ws)
    raise last_err

def _valid_person_name(txt):
    txt = re.sub(r"^(?:picture|avatar|photo|profile(?:\s+picture)?)\s+of\s+", "", (txt or ""), flags=re.I)
    txt = re.sub(r"^(?:hi|hello|welcome(?:\s+back)?)\s*,?\s*", "", txt, flags=re.I)
    txt = re.sub(r"[!.,:;|–—]+$", "", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    if len(txt) < 2 or len(txt) > 60:
        return ""
    low = txt.lower()
    if low in BAD_NAMES:
        return ""
    if any(b in low for b in ("user profile", "public profile", "edit profile", "log in", "log out", "digital amhara", "skip to", "user menu", "my course", "notification", "password", "preference", "course ", "@")):
        return ""
    if not re.search(r"[A-Za-z\u1200-\u137F]{2,}", txt):
        return ""
    if re.fullmatch(r"[A-Z]{2}", txt):
        return ""
    return txt

def parse_name_from_html(html_text):
    if not html_text:
        return ""
    sp = make_soup(html_text)
    for sel in (
        ".usermenu .usertext",
        ".userbutton .usertext",
        "span.usertext",
        "[data-region='usermenu'] .usertext",
        ".logininfo a[href*='user/profile.php']",
        ".usermenu a[href*='user/profile.php']",
    ):
        for el in sp.select(sel):
            cand = _valid_person_name(el.get_text(" ", strip=True))
            if cand:
                return cand
    for sel in (".usermenu img.userpicture", ".usermenu img[alt]", "img.userpicture[alt]", ".avatar img[alt]"):
        for el in sp.select(sel):
            for attr in ("alt", "title"):
                cand = _valid_person_name(el.get(attr, ""))
                if cand:
                    return cand
    for el in sp.select("#page-header h1, .page-header-headings h1, h1.h2, h2.h3, h2"):
        txt = el.get_text(" ", strip=True)
        m = re.match(r"^(?:welcome(?:\s+back)?|hi|hello)\s*,?\s+([A-Za-z\u1200-\u137F][A-Za-z\u1200-\u137F\s'\-\.]{1,50})", txt, re.I)
        if m:
            cand = _valid_person_name(m.group(1))
            if cand:
                return cand
    for pat in (
        r'"userfullname"\s*:\s*"([^"]{2,60})"',
        r'"fullname"\s*:\s*"([A-Za-z\u1200-\u137F]+\s+[A-Za-z\u1200-\u137F][^"]{0,50})"',
        r'data-fullname="([^"]{2,60})"',
        r'aria-label="(?:Avatar|Picture) of ([^"]{2,60})"',
    ):
        m = re.search(pat, html_text, re.I)
        if m:
            cand = _valid_person_name(m.group(1))
            if cand:
                return cand
    return ""

def fetch_name_bg(s, acc_id, user, user_sem=None):
    try:
        er = q_get(s, "https://digitalamhara.et/dl/user/edit.php", acc_id, 40, user_sem=user_sem, retries=2)
        esp = make_soup(er.text)
        fn_el = esp.find("input", {"name": "firstname"})
        ln_el = esp.find("input", {"name": "lastname"})
        fn = ((fn_el.get("value") if fn_el else "") or "").strip()
        ln = ((ln_el.get("value") if ln_el else "") or "").strip()
        full = _valid_person_name(f"{fn} {ln}".strip())
        if full:
            upd_acc(acc_id, full_name=full)
            log(f"👤 ስም ተገኘ: {full} ({user})")
            save_state()
            return full
    except Exception:
        pass
    try:
        pr = q_get(s, "https://digitalamhara.et/dl/user/profile.php", acc_id, 40, user_sem=user_sem, retries=1)
        psp = make_soup(pr.text)
        if psp.title and psp.title.string:
            cand = _valid_person_name(re.split(r"[:|–—]", psp.title.string)[0])
            if cand:
                upd_acc(acc_id, full_name=cand)
                log(f"👤 ስም ተገኘ: {cand} ({user})")
                save_state()
                return cand
    except Exception:
        pass
    return ""

def moodle_login(s, acc_id, user, pw, user_sem=None):
    lu = "https://digitalamhara.et/dl/login/index.php"
    su = user.split("@")[0]
    t0 = time.time()
    upd_acc(acc_id, step="Login 1/2: ገጽ እየከፈተ ነው...")
    log(f"🔑 [{su}] Login 1/2: ገጽ እየከፈተ ነው...")
    lr = q_get(s, lu, acc_id, to=45, user_sem=user_sem, tag=su)
    tk_el = make_soup(lr.text).find("input", {"name": "logintoken"})
    token = ((tk_el.get("value") if tk_el else "") or "")

    upd_acc(acc_id, step="Login 2/2: Email/Password እየተላከ ነው...")
    log(f"🔑 [{su}] Login 2/2: Password እየተላከ ({int(time.time()-t0)}s)...")
    pr = q_post(
        s, lu, acc_id,
        data={"anchor": "", "logintoken": token, "username": user, "password": pw},
        to=50, user_sem=user_sem, allow_redirects=False, tag=su, retries=2
    )

    dash_html = ""
    dash_url = "https://digitalamhara.et/dl/my/"

    if pr.status_code in (301, 302, 303, 307, 308):
        loc = urljoin(lu, pr.headers.get("Location") or "")
        for _ in range(4):
            if "login/index.php" in loc and "testsession=" not in loc:
                return False, "", "Email ወይም Password ተሳስቷል!"
            if "testsession=" in loc:
                try:
                    tr = q_get(s, loc, acc_id, to=45, user_sem=user_sem, allow_redirects=False, tag=su, retries=2)
                    if tr.status_code in (301, 302, 303, 307, 308):
                        loc = urljoin(loc, tr.headers.get("Location") or "")
                        continue
                    dash_html = tr.text
                    dash_url = tr.url
                    break
                except Exception:
                    return True, "", ""
            dash_url = loc or dash_url
            break
        if not dash_html and dash_url:
            try:
                dr = q_get(s, dash_url, acc_id, to=45, user_sem=user_sem, tag=su, retries=2)
                if "login/index.php" in dr.url and "testsession=" not in dr.url:
                    return False, "", "Email ወይም Password ተሳስቷል!"
                dash_html = dr.text
            except Exception as de:
                log(f"⚠️ [{su}] Dashboard ዘገየ ({_short_err(de)}) — ቀጥታ ወደ ኮርሶቹ ያልፋል!")
                dash_html = ""
        return True, dash_html, ""

    low = (pr.text or "").lower()
    if "login/index.php" in pr.url and (
        "invalid login" in low or "loginerrormessage" in low or 'name="logintoken"' in low
    ):
        return False, "", "Email ወይም Password ተሳስቷል!"
    return True, pr.text, ""

def clean_title(el):
    if not el:
        return ""
    c = make_soup(str(el))
    for h in c.select(".accesshide, .sr-only"):
        h.decompose()
    return c.get_text(" ", strip=True)

def norm_name(t):
    return re.sub(r"[^a-z0-9]+", "", re.sub(r"\bquiz\b$", "", (t or "").lower()).strip())

def names_match(q_title, pre):
    a, b = norm_name(q_title), norm_name(pre)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    na, nb = re.findall(r"\d+", a), re.findall(r"\d+", b)
    if na and nb and na != nb:
        return False
    if difflib.SequenceMatcher(None, a, b).ratio() >= 0.78:
        return True
    ta = set(re.findall(r"[a-z0-9]+", (q_title or "").lower())) - {"quiz", "the", "and", "of"}
    tb = set(re.findall(r"[a-z0-9]+", (pre or "").lower())) - {"quiz", "the", "and", "of"}
    return bool(ta and tb and (ta.issubset(tb) or tb.issubset(ta)))

def is_cert_url(u):
    u = (u or "").lower()
    return any(k in u for k in ("/mod/customcert/", "/mod/certificate/", "/mod/simplecertificate/", "/mod/coursecertificate/", "/admin/tool/certificate/"))

def is_cert_act(act, href, title, sec=""):
    if is_cert_url(href):
        return True
    cls = " ".join(act.get("class") or []).lower() if act else ""
    if any(k in cls for k in ("modtype_customcert", "modtype_certificate", "modtype_simplecertificate", "modtype_coursecertificate")):
        return True
    return bool("/mod/" in (href or "") and "/mod/quiz/" not in (href or "") and re.search(r"certificate|certification|ሰርተፍኬት", f"{title} {sec}", re.I))

def is_pdf(r):
    return bool(r and r.status_code == 200 and ("application/pdf" in (r.headers.get("Content-Type") or "").lower() or r.content[:4] == b"%PDF"))

def safe_fn(t):
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", (t or "cert")).strip("_")[:40] or "cert"

def save_pdf_cert(acc_id, user, full_name, label, data):
    with state_lock:
        if any(c.get("acc_id") == acc_id and c.get("course") == label and c.get("is_pdf") for c in state["certs"]):
            return
    cid = uuid.uuid4().hex[:10]
    owner = safe_fn(full_name or user.split("@")[0])
    fn = f"{owner}_{safe_fn(label)}.pdf"
    with open(os.path.join(CERT_DIR, f"{cid}_{fn}"), "wb") as f:
        f.write(data)
    with state_lock:
        state["certs"].append({
            "id": cid, "acc_id": acc_id, "user": user, "full_name": full_name or user,
            "course": label, "filename": fn,
            "url": f"/download_cert/{cid}", "view_url": f"/view_cert/{cid}", "is_pdf": True
        })
    upd_acc(acc_id, inc_cert=True)
    save_state()
    log(f"🎓✅ [{full_name or user.split('@')[0]}] PDF ወርዷል ({label})!")

def extract_sesskey(html):
    m = re.search(r'"sesskey"\s*:\s*"([^"]+)"', html or "") or re.search(r"sesskey=([a-zA-Z0-9_-]+)", html or "")
    return m.group(1) if m else ""

def form_data(form, inc_submit=True):
    d, sub = {}, False
    for i in form.find_all(["input", "button"]):
        n = i.get("name")
        if not n or "cancel" in n.lower() or "previous" in n.lower():
            continue
        tp = (i.get("type") or "").lower()
        if tp == "hidden":
            d[n] = i.get("value", "")
        elif tp == "checkbox":
            d[n] = i.get("value", "1")
        elif tp == "submit" and inc_submit and not sub:
            d[n] = i.get("value") or i.get_text(strip=True) or "1"
            sub = True
    return d

def prov_of(k):
    return "cerebras" if k.startswith("csk-") else "groq" if k.startswith("gsk_") else "openrouter" if k.startswith("sk-or-") else "gemini"

def ask_ai(ai_sess, acc_id, kstate, prompt, temp=0.0):
    sys_msg = "You are a highly accurate Digital Literacy, IT, Networking, Cybersecurity, and Python exam expert. Verify every answer carefully."
    for _ in range(14):
        if not is_acc_alive(acc_id):
            return None
        with state_lock:
            keys = list(state["api_keys"])
        if not keys:
            log("⚠️ API Key አልገባም — እባክህ API Key አስገብተህ Save አድርግ!")
            sleep_acc(acc_id, 5)
            continue
        with ai_lock:
            ds = set(dead_pairs)
        order = {"cerebras": 0, "groq": 0, "openrouter": 1, "gemini": 2}
        cands = sorted(
            [(order[prov_of(k)], prov_of(k), i, k, m)
             for i, k in enumerate(keys, 1) if ("KEY", k) not in ds
             for m in PROVIDERS[prov_of(k)][1] if (prov_of(k), m) not in ds],
            key=lambda x: x[0]
        )
        if not cands:
            log("❌ የገቡት API Keys አልሰሩም! አዲስ Key ጨምርበት።")
            return None
        now = time.time()
        with ai_lock:
            ready = [c for c in cands if pair_cooldown.get((c[3], c[4]), 0) <= now]
            if ready:
                off = kstate.get("rr", 0) % len(ready)
                kstate["rr"] = kstate.get("rr", 0) + 1
            else:
                earliest = min(pair_cooldown.get((c[3], c[4]), now) for c in cands)
        if not ready:
            ws = max(2.0, min(15.0, earliest - now + 0.5))
            log(f"⏳ የAPI ገደብ ሞልቷል — {int(ws)}s ጠብቆ ይቀጥላል...")
            sleep_acc(acc_id, ws)
            continue
        for _, p, idx, k, m in (ready[off:] + ready[:off]):
            if not is_acc_alive(acc_id):
                return None
            try:
                if p != "gemini":
                    hdr = {"Authorization": f"Bearer {k}", "Content-Type": "application/json"}
                    if p == "openrouter":
                        hdr.update({"HTTP-Referer": "https://digitalamhara.et", "X-Title": "DL Bot Pro"})
                    r = ai_sess.post(
                        PROVIDERS[p][0], headers=hdr,
                        json={"model": m, "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt}], "temperature": temp, "max_tokens": 450},
                        timeout=(10, 20)
                    )
                else:
                    r = ai_sess.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={k}",
                        json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": temp, "maxOutputTokens": 450}},
                        timeout=(10, 20)
                    )
                if r.status_code in (401, 403):
                    with ai_lock:
                        dead_pairs.add(("KEY", k))
                    log(f"🚫 Key #{idx} ({p}) ትክክል አይደለም ({r.status_code})")
                    continue
                if r.status_code == 404:
                    with ai_lock:
                        dead_pairs.add((p, m))
                    continue
                if r.status_code == 429:
                    ra = r.headers.get("Retry-After")
                    cool = max(6.0, min(35.0, float(ra) if ra and ra.replace(".", "", 1).isdigit() else 14.0))
                    with ai_lock:
                        pair_cooldown[(k, m)] = time.time() + cool
                    continue
                if r.status_code in (500, 502, 503):
                    with ai_lock:
                        pair_cooldown[(k, m)] = time.time() + 25.0
                    continue
                data = r.json()
                if "error" in data:
                    msg = str(data["error"].get("message", "")).lower()
                    with ai_lock:
                        if any(w in msg for w in ("not found", "decommissioned", "no endpoints")):
                            dead_pairs.add((p, m))
                        elif "api key" in msg:
                            dead_pairs.add(("KEY", k))
                        else:
                            pair_cooldown[(k, m)] = time.time() + 15.0
                    continue
                if p != "gemini":
                    ch = data.get("choices") or []
                    txt = (ch[0].get("message", {}).get("content") or "").strip() if ch else ""
                else:
                    co = data.get("candidates") or []
                    txt = (co[0]["content"]["parts"][0].get("text") or "").strip() if (co and co[0].get("content", {}).get("parts")) else ""
                if txt:
                    return txt
            except Exception:
                with ai_lock:
                    pair_cooldown[(k, m)] = time.time() + 15.0
    return None

def find_courses(s, manual, sesskey, acc_id, initial_html="", user_sem=None):
    if manual:
        return [c.strip() for c in re.split(r"[\n,\s]+", manual) if c.strip()]
    found, seen = [], set()
    if initial_html:
        for a in make_soup(initial_html).find_all("a", href=True):
            m = re.search(r"/course/view\.php\?id=(\d+)", a["href"]) or re.search(r"/grade/report/user/index\.php\?id=(\d+)", a["href"])
            if m and m.group(1) != "1" and m.group(1) not in seen:
                seen.add(m.group(1))
                found.append(f"https://digitalamhara.et/dl/course/view.php?id={m.group(1)}")
    if len(found) >= 3:
        found.sort(key=lambda u: int(re.search(r"id=(\d+)", u).group(1)))
        return found
    if sesskey:
        try:
            r = q_post(
                s, f"https://digitalamhara.et/dl/lib/ajax/service.php?sesskey={sesskey}&info=core_course_get_enrolled_courses_by_timeline_classification",
                acc_id, jd=[{"index": 0, "methodname": "core_course_get_enrolled_courses_by_timeline_classification", "args": {"offset": 0, "limit": 24, "classification": "all", "sort": "fullname"}}],
                to=35, user_sem=user_sem, retries=2
            )
            ad = r.json()
            if isinstance(ad, list) and ad and not ad[0].get("error"):
                for c in ad[0].get("data", {}).get("courses", []):
                    cid = str(c.get("id", ""))
                    if cid and cid != "1" and cid not in seen:
                        seen.add(cid)
                        found.append(f"https://digitalamhara.et/dl/course/view.php?id={cid}")
        except Exception:
            pass
    if not found:
        for pu in ("https://digitalamhara.et/dl/my/courses.php", "https://digitalamhara.et/dl/grade/report/overview/index.php"):
            try:
                for a in make_soup(q_get(s, pu, acc_id, to=38, user_sem=user_sem, retries=2).text).find_all("a", href=True):
                    m = re.search(r"/course/view\.php\?id=(\d+)", a["href"]) or re.search(r"/grade/report/user/index\.php\?id=(\d+)", a["href"])
                    if m and m.group(1) != "1" and m.group(1) not in seen:
                        seen.add(m.group(1))
                        found.append(f"https://digitalamhara.et/dl/course/view.php?id={m.group(1)}")
                if found:
                    break
            except Exception:
                pass
    found.sort(key=lambda u: int(re.search(r"id=(\d+)", u).group(1)) if re.search(r"id=(\d+)", u) else 999)
    return found

def fetch_grades(s, curl, acc_id, user_sem=None):
    gmap, gq = {}, []
    m = re.search(r"id=(\d+)", curl)
    if not m:
        return gmap, gq
    try:
        r = q_get(s, f"https://digitalamhara.et/dl/grade/report/user/index.php?id={m.group(1)}", acc_id, to=40, user_sem=user_sem, retries=3)
        seen = set()
        for tr in make_soup(r.text).select("table.user-grade tr, table tr"):
            lk = tr.select_one("a[href*='/mod/quiz/view.php']")
            if not lk:
                continue
            href, title, pct = urljoin(r.url, lk["href"]).split("#")[0], clean_title(lk)[:65], None
            pc = tr.select_one("td.column-percentage")
            if pc:
                pm = re.search(r"(\d+(?:\.\d+)?)\s*%", pc.get_text(" ", strip=True))
                if pm:
                    pct = float(pm.group(1))
            if pct is None:
                gc_, rc_ = tr.select_one("td.column-grade"), tr.select_one("td.column-range")
                if gc_ and rc_:
                    gm = re.search(r"(\d+(?:\.\d+)?)", gc_.get_text(" ", strip=True))
                    rm = re.findall(r"(\d+(?:\.\d+)?)", rc_.get_text(" ", strip=True))
                    if gm and rm and float(rm[-1]) > 0:
                        pct = (float(gm.group(1)) / float(rm[-1])) * 100.0
            if pct is not None:
                gmap[href] = pct
            if href not in seen:
                seen.add(href)
                gq.append((href, title, pct))
    except Exception:
        pass
    return gmap, gq

def mark_manual_done(s, act, sesskey, acc_id, user_sem=None):
    btn = act.select_one("button[data-action='toggle-manual-completion']")
    if not btn or not sesskey or "undo" in (btn.get("data-toggletype") or "").lower() or not btn.get("data-cmid"):
        return False
    try:
        q_post(
            s, f"https://digitalamhara.et/dl/lib/ajax/service.php?sesskey={sesskey}&info=core_completion_update_activity_completion_status_manually",
            acc_id, jd=[{"index": 0, "methodname": "core_completion_update_activity_completion_status_manually", "args": {"cmid": int(btn["data-cmid"]), "completed": True}}],
            to=35, user_sem=user_sem, retries=2
        )
        return True
    except Exception:
        return False

def do_feedback(s, url, acc_id, user_sem=None):
    try:
        r = q_get(s, url, acc_id, to=38, user_sem=user_sem, retries=3)
        lk = make_soup(r.text).find("a", href=re.compile(r"complete\.php"))
        if not lk:
            return
        fr = q_get(s, urljoin(r.url, lk["href"]), acc_id, to=38, user_sem=user_sem, retries=3)
        fm = make_soup(fr.text).find("form", action=re.compile(r"complete\.php"))
        if not fm:
            return
        d = form_data(fm, True)
        for i in fm.find_all("input"):
            n, tp = i.get("name"), (i.get("type") or "").lower()
            if n and "cancel" not in n.lower():
                if tp == "radio":
                    d[n] = i.get("value", "1")
                elif tp == "text":
                    d[n] = "Very good course"
        for ta in fm.find_all("textarea"):
            if ta.get("name"):
                d[ta["name"]] = "Very helpful course."
        for sel in fm.find_all("select"):
            if sel.get("name"):
                opts = [o.get("value") for o in sel.find_all("option") if o.get("value") and o.get("value") != "0"]
                if opts:
                    d[sel["name"]] = opts[-1]
        q_post(s, urljoin(fr.url, fm.get("action") or fr.url), acc_id, data=d, to=40, user_sem=user_sem, retries=3)
    except Exception:
        pass

def view_note_guaranteed(s, url, acc_id, user_sem=None):
    for attempt in range(3):
        if not is_acc_alive(acc_id):
            return False
        try:
            if "/mod/book/" in url:
                def _gb(u):
                    if user_sem:
                        with user_sem:
                            with note_sem:
                                return s.get(u, timeout=(20, 35), verify=False)
                    with note_sem:
                        return s.get(u, timeout=(20, 35), verify=False)
                r = _gb(url)
                if r.status_code >= 400:
                    continue
                vis = {r.url}
                for _ in range(30):
                    if not is_acc_alive(acc_id):
                        break
                    nxt = make_soup(r.text).select_one("a.booknext, a[title*='Next']")
                    if not nxt or not nxt.get("href"):
                        break
                    nu = urljoin(r.url, nxt["href"])
                    if nu in vis:
                        break
                    vis.add(nu)
                    r = _gb(nu)
                return True
            def _gn():
                with s.get(url, timeout=(20, 35), verify=False, stream=True) as r:
                    if r.status_code >= 400:
                        return False
                    for _ch in r.iter_content(chunk_size=2048):
                        break
                    return True
            if user_sem:
                with user_sem:
                    with note_sem:
                        if _gn():
                            return True
            else:
                with note_sem:
                    if _gn():
                        return True
        except Exception:
            sleep_acc(acc_id, 1.2 * (attempt + 1))
    return False

def claim_cert(s, acc_id, user, full_name, label, curl, silent=False, user_sem=None):
    if not silent:
        log(f"🎓 [{full_name or user.split('@')[0]}] ሰርተፍኬት እየወረደ ነው ({label})...")
    try:
        r = q_get(s, curl, acc_id, 42, user_sem=user_sem)
        if is_pdf(r):
            save_pdf_cert(acc_id, user, full_name, label, r.content)
            return True
        sp = make_soup(r.text)
        if "/mod/customcert/view.php" in curl:
            pr = q_get(s, f"{curl}{'&' if '?' in curl else '?'}downloadown=1", acc_id, 42, user_sem=user_sem)
            if is_pdf(pr):
                save_pdf_cert(acc_id, user, full_name, label, pr.content)
                return True
        for fm in sp.find_all("form"):
            act = urljoin(r.url, fm.get("action") or r.url)
            if any(b in act.lower() for b in ("logout", "search", "login")):
                continue
            fd = form_data(fm, True)
            if not fd:
                continue
            if (fm.get("method") or "post").lower() == "get":
                with quiz_sem:
                    pr = s.get(act, params=fd, timeout=(20, 42), verify=False)
            else:
                pr = q_post(s, act, acc_id, data=fd, to=45, user_sem=user_sem)
            if is_pdf(pr):
                save_pdf_cert(acc_id, user, full_name, label, pr.content)
                return True
        for a in sp.find_all("a", href=True):
            if any(k in a["href"].lower() for k in ("downloadown", "downloadissue", "action=get", "pluginfile.php", "tool/certificate/view.php", "issue", ".pdf")):
                pr = q_get(s, urljoin(r.url, a["href"]), acc_id, 42, user_sem=user_sem)
                if is_pdf(pr):
                    save_pdf_cert(acc_id, user, full_name, label, pr.content)
                    return True
        for tg in sp.find_all(["iframe", "object", "embed"]):
            src = tg.get("src") or tg.get("data")
            if src:
                pr = q_get(s, urljoin(r.url, src), acc_id, 42, user_sem=user_sem)
                if is_pdf(pr):
                    save_pdf_cert(acc_id, user, full_name, label, pr.content)
                    return True
    except Exception as e:
        if not silent:
            log(f"❌ [{full_name or user.split('@')[0]}] ሰርተፍኬት ስህተት: {e}")
    return False

def check_my_certs(s, acc_id, user, full_name, user_sem=None):
    try:
        r = q_get(s, "https://digitalamhara.et/dl/admin/tool/certificate/my.php", acc_id, 40, user_sem=user_sem, retries=2)
        if r.status_code != 200:
            return
        for i, a in enumerate(make_soup(r.text).find_all("a", href=True), 1):
            if any(k in a["href"].lower() for k in ("pluginfile.php", "view.php?code=", ".pdf")):
                pr = q_get(s, urljoin(r.url, a["href"]), acc_id, 42, user_sem=user_sem, retries=2)
                if is_pdf(pr):
                    save_pdf_cert(acc_id, user, full_name, f"Certificate_{i}", pr.content)
    except Exception:
        pass

def is_done(act):
    if not act:
        return False
    c = act.select_one(".activity-information, .completion-info, .automatic-completion-conditions, [data-region='completion-info']")
    if c:
        ct = c.get_text(" ", strip=True)
        if re.search(r"\bTo do\b|\bFailed\b", ct, re.I):
            return False
        if re.search(r"\bDone\b", ct):
            return True
    return bool(act.select_one("[data-toggletype='manual:undo']"))

def locked_prereqs_of(soup):
    out = []
    def pull(box):
        sts = box.find_all(["strong", "b"])
        if sts:
            for e in sts:
                t = e.get_text(" ", strip=True)
                if len(t) > 3 and not re.match(r"^(?:not available|restricted)", t, re.I):
                    out.append(t)
            return
        for it in (box.find_all("li") or [box]):
            for m in re.finditer(r"(?:score in|activity|complete)\s+([A-Za-z0-9][^.,;\n]+)", it.get_text(" ", strip=True), re.I):
                n = re.sub(r"\s*(?:show more|is marked complete).*$", "", m.group(1), flags=re.I).strip()
                if len(n) > 3:
                    out.append(n)
    acts = soup.select("li.activity, .activity-item")
    for a in acts:
        av = a.select_one(".availabilityinfo, .isrestricted")
        if not av:
            continue
        if a.select_one("a.aalink[href*='/mod/'], .activityname a[href*='/mod/']") and "dimmed" not in " ".join(a.get("class") or []).lower():
            continue
        pull(av)
    for b in soup.select(".section-availability .availabilityinfo, li.section > .content > .availabilityinfo") + ([] if acts else soup.select(".availabilityinfo, .isrestricted")):
        if "not available unless" in b.get_text(" ", strip=True).lower():
            pull(b)
    uniq, seen = [], set()
    for p in out:
        pn = norm_name(p)
        if pn and pn not in seen:
            seen.add(pn)
            uniq.append(p)
    return uniq

def opt_label(el):
    row = el.find_parent("div", class_=re.compile(r"\br[01]\b"))
    if row:
        c = make_soup(str(row))
        for x in c.select(".answernumber, .accesshide, .sr-only, i, svg"):
            x.decompose()
        return c.get_text(" ", strip=True) or row.get_text(" ", strip=True)
    if el.get("id"):
        rt = el.find_parent("div", class_="answer") or el.parent
        lb = rt.find("label", attrs={"for": el["id"]}) if rt else None
        if lb:
            return lb.get_text(" ", strip=True)
    p = el.find_parent("label") or el.find_parent("div")
    return p.get_text(" ", strip=True) if p else ""

def learn_review(html, qmem):
    if not html:
        return
    chg = False
    for q in make_soup(html).select(".que"):
        qt = q.select_one(".qtext")
        if not qt:
            continue
        qk = norm_name(qt.get_text(" ", strip=True))[:180]
        if not qk:
            continue
        cls = set(q.get("class") or [])
        ra = q.select_one(".rightanswer")
        rat = re.sub(r"^The correct answers?\s+(?:is|are)\s*:\s*", "", ra.get_text(" ", strip=True), flags=re.I).strip() if ra else ""
        chk = [x for x in (opt_label(i) for i in q.select(".answer input[type='radio'], .answer input[type='checkbox']") if i.has_attr("checked")) if x]
        with cache_lock:
            e = qmem.setdefault(qk, {"correct": [], "wrong": [], "rightanswer": ""})
            g = global_qcache.setdefault(qk, {"correct": [], "wrong": [], "rightanswer": ""})
            if rat:
                e["rightanswer"] = g["rightanswer"] = rat
                chg = True
            if "correct" in cls and "incorrect" not in cls and "partiallycorrect" not in cls and chk:
                e["correct"] = g["correct"] = chk
                chg = True
            elif "incorrect" in cls or "partiallycorrect" in cls:
                provisional_qcache.pop(qk, None)
                for lb in chk:
                    if lb not in e["wrong"]:
                        e["wrong"].append(lb)
                    if lb not in g["wrong"]:
                        g["wrong"].append(lb)
                        chg = True
    if chg:
        save_qcache()

def learn_from_view(s, html, base, qmem, acc_id, user_sem=None):
    lks = make_soup(html).find_all("a", href=re.compile(r"review\.php\?attempt="))
    if not lks:
        return
    u = urljoin(base, lks[-1]["href"])
    if "showall=" not in u:
        u += ("&showall=1" if "?" in u else "?showall=1")
    try:
        learn_review(q_get(s, u, acc_id, 40, user_sem=user_sem, retries=2).text, qmem)
    except Exception:
        pass

def match_opts(opts, saved):
    picks = []
    for sl in saved:
        sn = norm_name(sl)
        if not sn:
            continue
        bi, bs = -1, 0.0
        for i, ot in enumerate(opts):
            on = norm_name(ot)
            if not on:
                continue
            if sn == on or sn in on or on in sn:
                bi, bs = i, 1.0
                break
            sc = difflib.SequenceMatcher(None, sn, on).ratio()
            if sc > bs:
                bi, bs = i, sc
        if bi >= 0 and bs >= 0.85 and bi not in picks:
            picks.append(bi)
    return picks

def get_mem(qk, qmem):
    with cache_lock:
        g, m, pr = global_qcache.get(qk) or {}, qmem.get(qk) or {}, provisional_qcache.get(qk)
        return {
            "correct": list(m.get("correct") or g.get("correct") or []),
            "rightanswer": m.get("rightanswer") or g.get("rightanswer") or "",
            "wrong": list(dict.fromkeys((g.get("wrong") or []) + (m.get("wrong") or []))),
            "provisional": list(pr) if pr else []
        }

def get_cert(cid):
    try:
        for fn in os.listdir(CERT_DIR):
            if fn.startswith(f"{cid}_"):
                with open(os.path.join(CERT_DIR, fn), "rb") as f:
                    return {"filename": fn[len(cid)+1:], "data": f.read()}
    except Exception:
        pass
    return None
