import os, gc, re, time, uuid, json, difflib, threading
from urllib.parse import urljoin
import requests, urllib3
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup, NavigableString, Tag, Comment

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

login_sem = threading.Semaphore(1)
quiz_sem = threading.Semaphore(20)
note_sem = threading.Semaphore(28)

global_qcache, provisional_qcache, inflight_questions = {}, {}, {}
dead_pairs, pair_cooldown = set(), {}

PROVIDERS = {
    "cerebras": ("https://api.cerebras.ai/v1/chat/completions", ["llama-3.3-70b", "llama3.1-8b"]),
    "groq": ("https://api.groq.com/openai/v1/chat/completions", ["llama-3.3-70b-versatile", "meta-llama/llama-4-scout-17b-16e-instruct", "llama-3.1-8b-instant"]),
    "openrouter": ("https://openrouter.ai/api/v1/chat/completions", ["meta-llama/llama-3.3-70b-instruct:free", "google/gemini-2.0-flash-exp:free", "qwen/qwen3-32b:free", "openrouter/free"]),
    "gemini": ("", ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-2.0-flash", "gemini-3.5-flash-lite"]),
}

state = {
    "paused": False, "lock_paused": False, "concurrency": 5, "courses": "", "api_keys": [],
    "base_url": os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/"),
    "accounts": [], "lock_accounts": [], "certs": [],
    "logs": ["🚀 DL Bot Pro v8.1 LockGuard (24/7 ON) ዝግጁ ነው — Fixed Timeout + ዋናው ቦት + ቁልፍ መፍቻ!"]
}

RE_SPACES = re.compile(r"\s+")
RE_NON_ALNUM = re.compile(r"[^a-z0-9]+")
RE_QUIZ_END = re.compile(r"\bquiz\b$")
RE_DIGITS = re.compile(r"\d+")
RE_WORDS = re.compile(r"[a-z0-9]+")
RE_SAFE_FN = re.compile(r"[^a-zA-Z0-9_-]+")
RE_SESSKEY_1 = re.compile(r'"sesskey"\s*:\s*"([^"]+)"')
RE_SESSKEY_2 = re.compile(r"sesskey=([a-zA-Z0-9_-]+)")
RE_COURSE_VIEW = re.compile(r"/course/view\.php\?id=(\d+)")
RE_GRADE_USER = re.compile(r"/grade/report/user/index\.php\?id=(\d+)")
RE_ID_PARAM = re.compile(r"id=(\d+)")
RE_SECTION_NUM = re.compile(r"[?&]section=(\d+)")
RE_SECTION_PHP = re.compile(r"/course/section\.php\?id=(\d+)")
RE_PCT = re.compile(r"(\d+(?:\.\d+)?)\s*%")
RE_NUM = re.compile(r"(\d+(?:\.\d+)?)")
RE_COMPLETE_PHP = re.compile(r"complete\.php")
RE_CERT_WORD = re.compile(r"certificate|certification|ሰርተፍኬት", re.I)
RE_TODO_FAIL = re.compile(r"\bTo do\b|\bFailed\b", re.I)
RE_DONE = re.compile(r"\bDone\b")
RE_LOCK_PREFIX = re.compile(r"^(?:not available|restricted|available unless)", re.I)
RE_PREREQ = re.compile(r"(?:certain score in|higher than a certain score in|score in|activity|complete|achieve[^:]*in)\s+([A-Za-z0-9][^.,;\n]+)", re.I)
RE_PREREQ_TAIL = re.compile(r"\s*(?:show more|is marked complete|is completed).*$", re.I)
RE_R01 = re.compile(r"\br[01]\b")
RE_RIGHTANS = re.compile(r"^The correct answers?\s+(?:is|are)\s*:\s*", re.I)
RE_REVIEW_LINK = re.compile(r"review\.php\?attempt=")
RE_NAME_PREFIX = re.compile(r"^(?:picture|avatar|photo|profile(?:\s+picture)?)\s+of\s+", re.I)
RE_NAME_GREET_STRIP = re.compile(r"^(?:hi|hello|welcome(?:\s+back)?)\s*,?\s*", re.I)
RE_NAME_TAIL = re.compile(r"[!.,:;|–—]+$")
RE_NAME_LETTERS = re.compile(r"[A-Za-z\u1200-\u137F]{2,}")
RE_NAME_GREET = re.compile(r"^(?:welcome(?:\s+back)?|hi|hello)\s*,?\s+([A-Za-z\u1200-\u137F][A-Za-z\u1200-\u137F\s'\-\.]{1,50})", re.I)
RE_JSON_NAMES = (
    re.compile(r'"userfullname"\s*:\s*"([^"]{2,60})"', re.I),
    re.compile(r'"fullname"\s*:\s*"([A-Za-z\u1200-\u137F]+\s+[A-Za-z\u1200-\u137F][^"]{0,50})"', re.I),
    re.compile(r'data-fullname="([^"]{2,60})"', re.I),
    re.compile(r'aria-label="(?:Avatar|Picture) of ([^"]{2,60})"', re.I),
)

BAD_TITLE_CLASSES = frozenset(("accesshide", "sr-only"))
BAD_OPT_CLASSES = frozenset(("answernumber", "accesshide", "sr-only"))
BAD_OPT_TAGS = frozenset(("i", "svg"))
STOP_WORDS = frozenset(("quiz", "the", "and", "of"))
REDIRECT_CODES = frozenset((301, 302, 303, 307, 308))
CERT_URL_KEYS = ("/mod/customcert/", "/mod/certificate/", "/mod/simplecertificate/", "/mod/coursecertificate/", "/admin/tool/certificate/")
CERT_MOD_CLASSES = ("modtype_customcert", "modtype_certificate", "modtype_simplecertificate", "modtype_coursecertificate")
CERT_LINK_KEYS = ("downloadown", "downloadissue", "action=get", "pluginfile.php", "tool/certificate/view.php", "issue", "certificate", "download", ".pdf")
SKIP_NOTE_KEYS = ("/mod/label/", "/mod/quiz/", "/mod/feedback/")
BAD_NAMES = frozenset((
    "user profile", "profile", "my profile", "public profile", "view profile", "edit profile",
    "dashboard", "my courses", "home", "site home", "log in", "login", "log out", "logout",
    "menu", "user menu", "notifications", "messages", "preferences", "grades", "calendar",
    "private files", "reports", "switch role", "digital amhara", "digital literacy", "welcome",
    "user", "guest", "skip to main content", "navigation", "toggle", "close", "search",
    "my account", "account", "settings", "language", "accessibility", "digital amhara learning",
    "course overview", "recently accessed courses", "timeline", "online users"
))

def make_soup(html): return BeautifulSoup(html, BS_PARSER)

def _text_excluding(el, bad_tags=(), bad_classes=()):
    parts = []
    def _walk(node):
        if isinstance(node, NavigableString):
            if not isinstance(node, Comment):
                t = str(node)
                if t.strip(): parts.append(t)
            return
        if isinstance(node, Tag):
            if bad_tags and node.name in bad_tags: return
            if bad_classes:
                cls = node.get("class")
                if cls and any(c in bad_classes for c in cls): return
            for ch in node.children: _walk(ch)
    _walk(el)
    return RE_SPACES.sub(" ", " ".join(parts)).strip()

def load_disk():
    global global_qcache
    try:
        if os.path.exists(QCACHE_FILE):
            with open(QCACHE_FILE, "r", encoding="utf-8") as f: d = json.load(f)
            if isinstance(d, dict): global_qcache = d
    except Exception: pass
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f: s = json.load(f)
            state["certs"] = s.get("certs", [])
            state["api_keys"] = s.get("api_keys", [])
            state["concurrency"] = int(s.get("concurrency", 5))
            state["courses"] = s.get("courses", "")
            for key in ("accounts", "lock_accounts"):
                accs = s.get(key, [])
                for a in accs:
                    if a.get("status") == "running":
                        a["status"], a["step"] = "queued", "ሰርቨሩ እንደገና ሲነሳ ራሱ ይቀጥላል..."
                    a["cancel"] = False
                state[key] = accs
            if s.get("logs"): state["logs"] = s["logs"][-150:]
    except Exception: pass

def save_qcache():
    try:
        with cache_lock: snap = dict(global_qcache)
        with open(QCACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, separators=(",", ":"))
    except Exception: pass

def save_state():
    try:
        with state_lock:
            snap = {
                "concurrency": state["concurrency"], "courses": state["courses"],
                "api_keys": state["api_keys"],
                "accounts": [{k: v for k, v in a.items() if k != "cancel"} for a in state["accounts"]],
                "lock_accounts": [{k: v for k, v in a.items() if k != "cancel"} for a in state["lock_accounts"]],
                "certs": state["certs"], "logs": state["logs"][-150:]
            }
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, separators=(",", ":"))
    except Exception: pass

load_disk()

def log(msg):
    t = time.strftime("%H:%M:%S")
    with state_lock:
        state["logs"].append(f"[{t}] {msg}")
        if len(state["logs"]) > 350: state["logs"] = state["logs"][-350:]

def is_acc_alive(acc_id):
    with state_lock:
        for a in state["accounts"]:
            if a["id"] == acc_id:
                return (not state["paused"]) and (not a.get("cancel", False))
        for a in state["lock_accounts"]:
            if a["id"] == acc_id:
                return (not state["lock_paused"]) and (not a.get("cancel", False))
    return False

def upd_acc(acc_id, **kw):
    inc = kw.pop("inc_cert", False)
    with state_lock:
        for a in state["accounts"]:
            if a["id"] == acc_id:
                for k, v in kw.items():
                    if v is not None: a[k] = v
                if inc:
                    a["certs_count"] = sum(1 for c in state["certs"] if c.get("acc_id") == acc_id and c.get("is_pdf"))
                return
        for a in state["lock_accounts"]:
            if a["id"] == acc_id:
                for k, v in kw.items():
                    if v is not None: a[k] = v
                return

def make_session(pool=32, verify=False):
    s = requests.Session(); s.verify = verify
    ad = HTTPAdapter(pool_connections=pool, pool_maxsize=pool, max_retries=0)
    s.mount("https://", ad); s.mount("http://", ad)
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120.0.0.0 Mobile Safari/537.36",
        "Accept-Encoding": "gzip, deflate", "Connection": "keep-alive"
    })
    return s

def sleep_acc(acc_id, sec):
    end = time.time() + sec
    while is_acc_alive(acc_id) and time.time() < end:
        time.sleep(min(0.25, max(0.05, end - time.time())))

def _short_err(e): return f"{type(e).__name__}: {str(e)[:40]}"

def _hard_req(fn, hard_to):
    box, ev = {"res": None, "err": None}, threading.Event()
    def _run():
        try: box["res"] = fn()
        except Exception as e: box["err"] = e
        finally: ev.set()
    threading.Thread(target=_run, daemon=True).start()
    if not ev.wait(hard_to):
        raise TimeoutError(f"Hard timeout ({int(hard_to)}s)")
    if box["err"] is not None: raise box["err"]
    return box["res"]

def q_get(s, u, acc_id, to=50, allow_redirects=True, tag="", retries=3):
    last_err, cto, rto = None, 20, max(to, 50)
    hard_to = cto + rto + 15
    for i in range(retries):
        if not is_acc_alive(acc_id): raise RuntimeError("ቆሟል")
        t0 = time.time()
        hdrs = {"Connection": "close"} if i >= 1 else None
        try:
            with quiz_sem:
                return _hard_req(lambda: s.get(u, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects, headers=hdrs), hard_to)
        except Exception as e:
            last_err = e
            if not is_acc_alive(acc_id): raise
            if i < retries - 1:
                ws = min(6.0, 2.0 * (i + 1))
                log(f"⏳ {f'[{tag}] ' if tag else ''}GET ዘገየ ({_short_err(e)}, {int(time.time()-t0)}s) — retry {i+2}/{retries}...")
                if tag: upd_acc(acc_id, step=f"Retry {i+2}/{retries} ({int(time.time()-t0)}s)...")
                sleep_acc(acc_id, ws)
    raise last_err

def q_post(s, u, acc_id, data=None, jd=None, to=55, allow_redirects=True, tag="", retries=3):
    last_err, cto, rto = None, 20, max(to, 55)
    hard_to = cto + rto + 15
    for i in range(retries):
        if not is_acc_alive(acc_id): raise RuntimeError("ቆሟል")
        t0 = time.time()
        hdrs = {"Connection": "close"} if i >= 1 else None
        try:
            with quiz_sem:
                return _hard_req(
                    lambda: (s.post(u, json=jd, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects, headers=hdrs)
                             if jd is not None else
                             s.post(u, data=data, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects, headers=hdrs)),
                    hard_to
                )
        except Exception as e:
            last_err = e
            if not is_acc_alive(acc_id): raise
            if i < retries - 1:
                ws = min(6.0, 2.0 * (i + 1))
                log(f"⏳ {f'[{tag}] ' if tag else ''}POST ዘገየ ({_short_err(e)}, {int(time.time()-t0)}s) — retry {i+2}/{retries}...")
                if tag: upd_acc(acc_id, step=f"POST Retry {i+2}/{retries} ({int(time.time()-t0)}s)...")
                sleep_acc(acc_id, ws)
    raise last_err

def _valid_person_name(txt):
    txt = RE_NAME_TAIL.sub("", RE_NAME_GREET_STRIP.sub("", RE_NAME_PREFIX.sub("", (txt or ""))))
    txt = RE_SPACES.sub(" ", txt).strip()
    if len(txt) < 2 or len(txt) > 60: return ""
    low = txt.lower()
    if low in BAD_NAMES: return ""
    if any(b in low for b in ("user profile", "public profile", "edit profile", "log in", "log out", "digital amhara", "skip to", "user menu", "my course", "notification", "password", "preference", "course ", "@")):
        return ""
    if not RE_NAME_LETTERS.search(txt) or re.fullmatch(r"[A-Z]{2}", txt): return ""
    return txt

def parse_name_from_html(html_text, soup=None):
    if not html_text: return ""
    sp = soup if soup is not None else make_soup(html_text)
    for sel in (".usermenu .usertext", ".userbutton .usertext", "span.usertext", "[data-region='usermenu'] .usertext", ".logininfo a[href*='user/profile.php']", ".usermenu a[href*='user/profile.php']"):
        for el in sp.select(sel):
            cand = _valid_person_name(el.get_text(" ", strip=True))
            if cand: return cand
    for sel in (".usermenu img.userpicture", ".usermenu img[alt]", "img.userpicture[alt]", ".avatar img[alt]"):
        for el in sp.select(sel):
            for attr in ("alt", "title"):
                cand = _valid_person_name(el.get(attr, ""))
                if cand: return cand
    for el in sp.select("#page-header h1, .page-header-headings h1, h1.h2, h2.h3, h1, h2"):
        m = RE_NAME_GREET.match(el.get_text(" ", strip=True))
        if m:
            cand = _valid_person_name(m.group(1))
            if cand: return cand
    for pat in RE_JSON_NAMES:
        m = pat.search(html_text)
        if m:
            cand = _valid_person_name(m.group(1))
            if cand: return cand
    return ""

def fetch_name_bg(s, acc_id, user):
    try:
        er = q_get(s, "https://digitalamhara.et/dl/user/edit.php", acc_id, 50, retries=1)
        esp = make_soup(er.text)
        fn_el, ln_el = esp.find("input", {"name": "firstname"}), esp.find("input", {"name": "lastname"})
        fn = ((fn_el.get("value") if fn_el else "") or "").strip()
        ln = ((ln_el.get("value") if ln_el else "") or "").strip()
        full = _valid_person_name(f"{fn} {ln}".strip())
        if full: upd_acc(acc_id, full_name=full); save_state(); return full
    except Exception: pass
    try:
        pr = q_get(s, "https://digitalamhara.et/dl/user/profile.php", acc_id, 50, retries=1)
        psp = make_soup(pr.text)
        if psp.title and psp.title.string:
            cand = _valid_person_name(re.split(r"[:|–—]", psp.title.string)[0])
            if cand: upd_acc(acc_id, full_name=cand); save_state(); return cand
    except Exception: pass
    return ""

def moodle_login(s, acc_id, user, pw):
    lu = "https://digitalamhara.et/dl/login/index.php"
    su = user.split("@")[0]
    t0 = time.time()
    upd_acc(acc_id, step="Login 1/2 (ወረፋ)...")
    with login_sem:
        if not is_acc_alive(acc_id): return False, "", "ቆሟል"
        upd_acc(acc_id, step="Login 1/2...")
        log(f"🔑 [{su}] Login 1/2 ተጀመረ...")
        lr = q_get(s, lu, acc_id, to=50, allow_redirects=False, tag=su, retries=3)
        for _ in range(3):
            if lr.status_code not in REDIRECT_CODES: break
            loc1 = urljoin(lu, lr.headers.get("Location") or "")
            if not loc1: break
            lr = q_get(s, loc1, acc_id, to=50, allow_redirects=False, tag=su, retries=2)
            if "my/courses.php" in loc1 and lr.status_code == 200:
                return True, lr.text, ""
        lsp = make_soup(lr.text or "")
        tk_el = lsp.find("input", {"name": "logintoken"})
        token = ((tk_el.get("value") if tk_el else "") or "")
        log(f"🔑 [{su}] Login 1/2 OK (HTTP {lr.status_code}, {int(time.time()-t0)}s, tok={'yes' if token else 'no'})")
        if not token and lr.status_code >= 400:
            return False, "", f"Login ገጽ አልተከፈተም (HTTP {lr.status_code})"
        upd_acc(acc_id, step="Login 2/2...")
        pr = q_post(
            s, lu, acc_id,
            data={"anchor": "", "logintoken": token, "username": user, "password": pw},
            to=55, allow_redirects=False, tag=su, retries=2
        )

    if pr.status_code in REDIRECT_CODES:
        loc = urljoin(lu, pr.headers.get("Location") or "")
        for _ in range(4):
            if "login/index.php" in loc and "testsession=" not in loc:
                return False, "", "Email ወይም Password ተሳስቷል!"
            if "testsession=" in loc:
                try:
                    tr = q_get(s, loc, acc_id, to=50, allow_redirects=False, tag=su, retries=2)
                    if tr.status_code in REDIRECT_CODES:
                        loc = urljoin(loc, tr.headers.get("Location") or "")
                        continue
                    return True, tr.text, ""
                except Exception: return True, "", ""
            break
        try:
            dr = q_get(s, "https://digitalamhara.et/dl/my/courses.php", acc_id, to=50, tag=su, retries=2)
            if "login/index.php" in dr.url and "testsession=" not in dr.url:
                return False, "", "Email ወይም Password ተሳስቷል!"
            return True, dr.text, ""
        except Exception as de:
            log(f"⚠️ [{su}] My Courses ዘገየ ({_short_err(de)}) — ቀጥታ ኮርስ ገባ!")
            return True, "", ""

    low = (pr.text or "").lower()
    if "login/index.php" in pr.url and ("invalid login" in low or "loginerrormessage" in low or 'name="logintoken"' in low):
        return False, "", "Email ወይም Password ተሳስቷል!"
    return True, pr.text, ""

def find_my_3_courses(s, manual, sesskey, acc_id, initial_html="", soup=None):
    if manual:
        return [{"url": c.strip(), "name": f"Course {i}", "progress": None} for i, c in enumerate(re.split(r"[\n,\s]+", manual), 1) if c.strip()]
    if sesskey:
        try:
            r = q_post(
                s, f"https://digitalamhara.et/dl/lib/ajax/service.php?sesskey={sesskey}&info=core_course_get_enrolled_courses_by_timeline_classification",
                acc_id, jd=[{"index": 0, "methodname": "core_course_get_enrolled_courses_by_timeline_classification", "args": {"offset": 0, "limit": 24, "classification": "all", "sort": "fullname"}}],
                to=55, retries=2
            )
            ad = r.json()
            if isinstance(ad, list) and ad and not ad[0].get("error"):
                items = []
                for c in ad[0].get("data", {}).get("courses", []):
                    cid = str(c.get("id", ""))
                    if not cid or cid == "1": continue
                    fn = (c.get("fullname") or c.get("shortname") or "").strip()
                    items.append((int(cid) if cid.isdigit() else 999, fn, f"https://digitalamhara.et/dl/course/view.php?id={cid}", c.get("progress")))
                if items:
                    dl = [x for x in items if "digital literacy" in x[1].lower() or re.search(r"\bcourse\s*[123]\b", x[1], re.I)]
                    chosen = sorted(dl if dl else items, key=lambda x: (x[1].lower() if "course " in x[1].lower() else str(x[0])))
                    return [{"url": x[2], "name": x[1], "progress": x[3]} for x in chosen[:3]]
        except Exception: pass
    sp = soup if soup is not None else (make_soup(initial_html) if initial_html else None)
    found, seen = [], set()
    if sp is not None:
        container = sp.select_one("#region-main, [data-region='courses-view'], .course-overview") or sp
 
