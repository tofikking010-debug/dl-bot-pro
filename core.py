import os, gc, re, time, uuid, json, socket, difflib, threading
from urllib.parse import urljoin
import requests, urllib3
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup, NavigableString, Tag, Comment

try:
    import urllib3.util.connection as _u3c
    _u3c.allowed_gai_family = lambda: socket.AF_INET
except Exception:
    pass

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
try:
    import lxml  # noqa: F401
    BS_PARSER = "lxml"
except Exception:
    BS_PARSER = "html.parser"

BASE_DIR = os.environ.get("DL_BOT_DIR", "/tmp/dl_bot_pro")
CERT_DIR = os.path.join(BASE_DIR, "certs")
STATE_FILE = os.path.join(BASE_DIR, "state.json")
QCACHE_FILE = os.path.join(BASE_DIR, "qcache.json")
os.makedirs(CERT_DIR, exist_ok=True)

PROXY_URL = (os.environ.get("PROXY_URL") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or "").strip()

state_lock = threading.Lock()
cache_lock = threading.Lock()
ai_lock = threading.Lock()
inflight_lock = threading.Lock()

login_sem = threading.Semaphore(2)
quiz_sem = threading.Semaphore(12)
note_sem = threading.Semaphore(16)

global_qcache, provisional_qcache, inflight_questions = {}, {}, {}
dead_pairs, pair_cooldown = set(), {}

PROVIDERS = {
    "cerebras": ("https://api.cerebras.ai/v1/chat/completions", ["llama-3.3-70b", "llama3.1-8b"]),
    "groq": ("https://api.groq.com/openai/v1/chat/completions", ["llama-3.3-70b-versatile", "meta-llama/llama-4-scout-17b-16e-instruct", "llama-3.1-8b-instant"]),
    "openrouter": ("https://openrouter.ai/api/v1/chat/completions", ["meta-llama/llama-3.3-70b-instruct:free", "google/gemini-2.0-flash-exp:free", "qwen/qwen3-32b:free", "openrouter/free"]),
    "gemini": ("", ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-2.0-flash"]),
}

state = {
    "paused": False, "lock_paused": False, "concurrency": 3, "courses": "", "api_keys": [],
    "base_url": os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/"),
    "accounts": [], "lock_accounts": [], "certs": [],
    "logs": ["🚀 DL Bot Pro v9 Stable (24/7 ON) ዝግጁ ነው — ዋናው ቦት (3 ኮርስ) + ቁልፍ መፍቻ!"]
}

RE_SP = re.compile(r"\s+")
RE_ALNUM = re.compile(r"[^a-z0-9]+")
RE_QEND = re.compile(r"\bquiz\b$")
RE_DIG = re.compile(r"\d+")
RE_WORD = re.compile(r"[a-z0-9]+")
RE_SAFE = re.compile(r"[^a-zA-Z0-9_-]+")
RE_SK1 = re.compile(r'"sesskey"\s*:\s*"([^"]+)"')
RE_SK2 = re.compile(r"sesskey=([a-zA-Z0-9_-]+)")
RE_CVIEW = re.compile(r"/course/view\.php\?id=(\d+)")
RE_ID = re.compile(r"id=(\d+)")
RE_SECNUM = re.compile(r"[?&]section=(\d+)")
RE_SECPHP = re.compile(r"/course/section\.php\?id=(\d+)")
RE_PCT = re.compile(r"(\d+(?:\.\d+)?)\s*%")
RE_NUM = re.compile(r"(\d+(?:\.\d+)?)")
RE_COMP = re.compile(r"complete\.php")
RE_CERTW = re.compile(r"certificate|certification|ሰርተፍኬት", re.I)
RE_TODO = re.compile(r"\bTo do\b|\bFailed\b", re.I)
RE_DONE = re.compile(r"\bDone\b")
RE_LPRE = re.compile(r"^(?:not available|restricted|available unless)", re.I)
RE_PREREQ = re.compile(r"(?:certain score in|score in|activity|complete|achieve[^:]*in)\s+([A-Za-z0-9][^.,;\n]+)", re.I)
RE_PTAIL = re.compile(r"\s*(?:show more|is marked complete|is completed).*$", re.I)
RE_R01 = re.compile(r"\br[01]\b")
RE_RANS = re.compile(r"^The correct answers?\s+(?:is|are)\s*:\s*", re.I)
RE_REV = re.compile(r"review\.php\?attempt=")
RE_NPFX = re.compile(r"^(?:picture|avatar|photo|profile(?:\s+picture)?)\s+of\s+", re.I)
RE_NGST = re.compile(r"^(?:hi|hello|welcome(?:\s+back)?)\s*,?\s*", re.I)
RE_NTL = re.compile(r"[!.,:;|–—]+$")
RE_NLET = re.compile(r"[A-Za-z\u1200-\u137F]{2,}")
RE_NGREET = re.compile(r"^(?:welcome(?:\s+back)?|hi|hello)\s*,?\s+([A-Za-z\u1200-\u137F][A-Za-z\u1200-\u137F\s'\-\.]{1,50})", re.I)
RE_JNAMES = (
    re.compile(r'"userfullname"\s*:\s*"([^"]{2,60})"', re.I),
    re.compile(r'"fullname"\s*:\s*"([A-Za-z\u1200-\u137F]+\s+[A-Za-z\u1200-\u137F][^"]{0,50})"', re.I),
    re.compile(r'data-fullname="([^"]{2,60})"', re.I),
    re.compile(r'aria-label="(?:Avatar|Picture) of ([^"]{2,60})"', re.I),
)

BAD_TITLE_CLS = frozenset(("accesshide", "sr-only"))
BAD_OPT_CLS = frozenset(("answernumber", "accesshide", "sr-only"))
BAD_OPT_TAGS = frozenset(("i", "svg"))
STOP_W = frozenset(("quiz", "the", "and", "of"))
REDIR = frozenset((301, 302, 303, 307, 308))
CERT_URLS = ("/mod/customcert/", "/mod/certificate/", "/mod/simplecertificate/", "/mod/coursecertificate/", "/admin/tool/certificate/")
CERT_CLS = ("modtype_customcert", "modtype_certificate", "modtype_simplecertificate", "modtype_coursecertificate")
CERT_LINKS = ("downloadown", "downloadissue", "action=get", "pluginfile.php", "tool/certificate/view.php", "issue", "certificate", "download", ".pdf")
SKIP_NOTES = ("/mod/label/", "/mod/quiz/", "/mod/feedback/")
BAD_NAMES = frozenset((
    "user profile", "profile", "my profile", "public profile", "view profile", "edit profile",
    "dashboard", "my courses", "home", "site home", "log in", "login", "log out", "logout",
    "menu", "user menu", "notifications", "messages", "preferences", "grades", "calendar",
    "private files", "reports", "switch role", "digital amhara", "digital literacy", "welcome",
    "user", "guest", "skip to main content", "navigation", "toggle", "close", "search",
    "my account", "account", "settings", "language", "accessibility", "course overview"
))

def make_soup(html): return BeautifulSoup(html, BS_PARSER)

def _text_ex(el, bad_tags=(), bad_cls=()):
    parts = []
    def _w(n):
        if isinstance(n, NavigableString):
            if not isinstance(n, Comment):
                t = str(n)
                if t.strip(): parts.append(t)
            return
        if isinstance(n, Tag):
            if bad_tags and n.name in bad_tags: return
            if bad_cls:
                c = n.get("class")
                if c and any(x in bad_cls for x in c): return
            for ch in n.children: _w(ch)
    _w(el)
    return RE_SP.sub(" ", " ".join(parts)).strip()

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
            state["concurrency"] = int(s.get("concurrency", 3))
            state["courses"] = s.get("courses", "")
            for k in ("accounts", "lock_accounts"):
                accs = s.get(k, [])
                for a in accs:
                    if a.get("status") == "running":
                        a["status"], a["step"] = "queued", "ሰርቨሩ እንደገና ሲነሳ ራሱ ይቀጥላል..."
                    a["cancel"] = False
                state[k] = accs
            if s.get("logs"): state["logs"] = s["logs"][-120:]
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
                "certs": state["certs"], "logs": state["logs"][-120:]
            }
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, separators=(",", ":"))
    except Exception: pass

load_disk()

def log(msg):
    t = time.strftime("%H:%M:%S")
    with state_lock:
        state["logs"].append(f"[{t}] {msg}")
        if len(state["logs"]) > 260: state["logs"] = state["logs"][-260:]

def is_acc_alive(acc_id):
    with state_lock:
        for a in state["accounts"]:
            if a["id"] == acc_id: return (not state["paused"]) and (not a.get("cancel", False))
        for a in state["lock_accounts"]:
            if a["id"] == acc_id: return (not state["lock_paused"]) and (not a.get("cancel", False))
    return False

def upd_acc(acc_id, **kw):
    inc = kw.pop("inc_cert", False)
    with state_lock:
        for a in state["accounts"]:
            if a["id"] == acc_id:
                for k, v in kw.items():
                    if v is not None: a[k] = v
                if inc: a["certs_count"] = sum(1 for c in state["certs"] if c.get("acc_id") == acc_id and c.get("is_pdf"))
                return
        for a in state["lock_accounts"]:
            if a["id"] == acc_id:
                for k, v in kw.items():
                    if v is not None: a[k] = v
                return

def make_session(pool=12, verify=False):
    s = requests.Session(); s.verify = verify
    ad = HTTPAdapter(pool_connections=pool, pool_maxsize=pool, max_retries=0)
    s.mount("https://", ad); s.mount("http://", ad)
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/124.0.0.0 Mobile Safari/537.36",
        "Accept-Encoding": "gzip, deflate", "Connection": "keep-alive"
    })
    if PROXY_URL: s.proxies.update({"http": PROXY_URL, "https": PROXY_URL})
    return s

def sleep_acc(acc_id, sec):
    end = time.time() + sec
    while is_acc_alive(acc_id) and time.time() < end:
        time.sleep(min(0.25, max(0.05, end - time.time())))

def _serr(e): return f"{type(e).__name__}: {str(e)[:45]}"

def _clear_pool(s):
    try:
        ad = s.get_adapter("https://")
        if hasattr(ad, "poolmanager") and ad.poolmanager: ad.poolmanager.clear()
    except Exception: pass

def q_get(s, u, acc_id, to=38, allow_redirects=True, tag="", retries=3):
    last_err = None
    cto, rto = 15, max(to, 32)
    for i in range(retries):
        if not is_acc_alive(acc_id): raise RuntimeError("ቆሟል")
        t0 = time.time()
        hdrs = {"Connection": "close"} if i >= 1 else None
        try:
            with quiz_sem:
                return s.get(u, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects, headers=hdrs)
        except Exception as e:
            last_err = e; _clear_pool(s)
            if not is_acc_alive(acc_id): raise
            if i < retries - 1:
                ws = min(6.0, 2.0 * (i + 1))
                log(f"⏳ {f'[{tag}] ' if tag else ''}GET ዘገየ ({_serr(e)}, {int(time.time()-t0)}s) — retry {i+2}/{retries}...")
                if tag: upd_acc(acc_id, step=f"Retry {i+2}/{retries} ({int(time.time()-t0)}s)")
                sleep_acc(acc_id, ws)
    raise last_err

def q_post(s, u, acc_id, data=None, jd=None, to=42, allow_redirects=True, tag="", retries=3):
    last_err = None
    cto, rto = 15, max(to, 36)
    for i in range(retries):
        if not is_acc_alive(acc_id): raise RuntimeError("ቆሟል")
        t0 = time.time()
        hdrs = {"Connection": "close"} if i >= 1 else None
        try:
            with quiz_sem:
                return (s.post(u, json=jd, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects, headers=hdrs)
                        if jd is not None else
                        s.post(u, data=data, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects, headers=hdrs))
        except Exception as e:
            last_err = e; _clear_pool(s)
            if not is_acc_alive(acc_id): raise
            if i < retries - 1:
                ws = min(6.0, 2.0 * (i + 1))
                log(f"⏳ {f'[{tag}] ' if tag else ''}POST ዘገየ ({_serr(e)}, {int(time.time()-t0)}s) — retry {i+2}/{retries}...")
                if tag: upd_acc(acc_id, step=f"POST Retry {i+2}/{retries} ({int(time.time()-t0)}s)")
                sleep_acc(acc_id, ws)
    raise last_err

def _valid_name(txt):
    txt = RE_SP.sub(" ", RE_NTL.sub("", RE_NGST.sub("", RE_NPFX.sub("", (txt or ""))))).strip()
    if len(txt) < 2 or len(txt) > 60: return ""
    low = txt.lower()
    if low in BAD_NAMES or any(b in low for b in ("user profile", "public profile", "edit profile", "log in", "log out", "digital amhara", "skip to", "user menu", "my course", "notification", "password", "preference", "course ", "@")):
        return ""
    return "" if (not RE_NLET.search(txt) or re.fullmatch(r"[A-Z]{2}", txt)) else txt

def parse_name_from_html(html_text, soup=None):
    if not html_text: return ""
    sp = soup if soup is not None else make_soup(html_text)
    for sel in (".usermenu .usertext", ".userbutton .usertext", "span.usertext", "[data-region='usermenu'] .usertext", ".logininfo a[href*='user/profile.php']", ".usermenu a[href*='user/profile.php']"):
        for el in sp.select(sel):
            c = _valid_name(el.get_text(" ", strip=True))
            if c: return c
    for sel in (".usermenu img.userpicture", ".usermenu img[alt]", "img.userpicture[alt]", ".avatar img[alt]"):
        for el in sp.select(sel):
            for attr in ("alt", "title"):
                c = _valid_name(el.get(attr, ""))
                if c: return c
    for el in sp.select("#page-header h1, .page-header-headings h1, h1.h2, h2.h3, h1, h2"):
        m = RE_NGREET.match(el.get_text(" ", strip=True))
        if m:
            c = _valid_name(m.group(1))
            if c: return c
    for pat in RE_JNAMES:
        m = pat.search(html_text)
        if m:
            c = _valid_name(m.group(1))
            if c: return c
    return ""

def fetch_name_bg(s, acc_id, user):
    try:
        esp = make_soup(q_get(s, "https://digitalamhara.et/dl/user/edit.php", acc_id, 30, retries=1).text)
        fn_e, ln_e = esp.find("input", {"name": "firstname"}), esp.find("input", {"name": "lastname"})
        full = _valid_name(f"{((fn_e.get('value') if fn_e else '') or '').strip()} {((ln_e.get('value') if ln_e else '') or '').strip()}".strip())
        if full: upd_acc(acc_id, full_name=full); save_state(); return full
    except Exception: pass
    try:
        psp = make_soup(q_get(s, "https://digitalamhara.et/dl/user/profile.php", acc_id, 30, retries=1).text)
        if psp.title and psp.title.string:
            c = _valid_name(re.split(r"[:|–—]", psp.title.string)[0])
            if c: upd_acc(acc_id, full_name=c); save_state(); return c
    except Exception: pass
    return ""

def moodle_login(s, acc_id, user, pw):
    lu = "https://digitalamhara.et/dl/login/index.php"
    su, t0 = user.split("@")[0], time.time()
    upd_acc(acc_id, step="Login 1/2 (ወረፋ)...")
    with login_sem:
        if not is_acc_alive(acc_id): return False, "", "ቆሟል"
        upd_acc(acc_id, step="Login 1/2...")
        log(f"🔑 [{su}] Login 1/2 ተጀመረ...")
        lr = q_get(s, lu, acc_id, to=38, allow_redirects=False, tag=su, retries=3)
        for _ in range(3):
            if lr.status_code not in REDIR: break
            loc1 = urljoin(lu, lr.headers.get("Location") or "")
            if not loc1: break
            lr = q_get(s, loc1, acc_id, to=38, allow_redirects=False, tag=su, retries=2)
            if "my/courses.php" in loc1 and lr.status_code == 200: return True, lr.text, ""
        lsp = make_soup(lr.text or "")
        tk_el = lsp.find("input", {"name": "logintoken"})
        token = ((tk_el.get("value") if tk_el else "") or "")
        log(f"🔑 [{su}] Login 1/2 OK (HTTP {lr.status_code}, {int(time.time()-t0)}s, tok={'yes' if token else 'no'})")
        if not token and lr.status_code >= 400: return False, "", f"Login ገጽ አልተከፈተም (HTTP {lr.status_code})"
        upd_acc(acc_id, step="Login 2/2...")
        pr = q_post(s, lu, acc_id, data={"anchor": "", "logintoken": token, "username": user, "password": pw}, to=42, allow_redirects=False, tag=su, retries=2)

    if pr.status_code in REDIR:
        loc = urljoin(lu, pr.headers.get("Location") or "")
        for _ in range(4):
            if "login/index.php" in loc and "testsession=" not in loc: return False, "", "Email ወይም Password ተሳስቷል!"
            if "testsession=" in loc:
                try:
                    tr = q_get(s, loc, acc_id, to=38, allow_redirects=False, tag=su, retries=2)
                    if tr.status_code in REDIR: loc = urljoin(loc, tr.headers.get("Location") or ""); continue
                    return True, tr.text, ""
                except Exception: return True, "", ""
            break
        try:
            dr = q_get(s, "https://digitalamhara.et/dl/my/courses.php", acc_id, to=38, tag=su, retries=2)
            if "login/index.php" in dr.url and "testsession=" not in dr.url: return False, "", "Email ወይም Password ተሳስቷል!"
            return True, dr.text, ""
        except Exception as de:
            log(f"⚠️ [{su}] My Courses ዘገየ ({_serr(de)}) — ቀጥታ ኮርስ ገባ!")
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
            r = q_post(s, f"https://digitalamhara.et/dl/lib/ajax/service.php?sesskey={sesskey}&info=core_course_get_enrolled_courses_by_timeline_classification", acc_id,
                       jd=[{"index": 0, "methodname": "core_course_get_enrolled_courses_by_timeline_classification", "args": {"offset": 0, "limit": 24, "classification": "all", "sort": "fullname"}}], to=35, retries=2)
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
        box = sp.select_one("#region-main, [data-region='courses-view'], .course-overview") or sp
        for a in box.find_all("a", href=True):
            m = RE_CVIEW.search(a["href"])
            if m and m.group(1) != "1" and m.group(1) not in seen:
                seen.add(m.group(1)); cid = m.group(1)
                found.append({"url": f"https://digitalamhara.et/dl/course/view.php?id={cid}", "name": clean_title(a)[:45], "progress": None})
    if not found:
        return [{"url": f"https://digitalamhara.et/dl/course/view.php?id={cid}", "name": f"Course {i}", "progress": None} for i, cid in enumerate((2, 3, 4), 1)]
    found.sort(key=lambda x: int(RE_ID.search(x["url"]).group(1)))
    return found[:3]

def fetch_course_state_ajax(s, cid, sesskey, acc_id):
    if not cid or not sesskey: return None
    try:
        r = q_post(s, f"https://digitalamhara.et/dl/lib/ajax/service.php?sesskey={sesskey}&info=core_courseformat_get_state", acc_id,
                   jd=[{"index": 0, "methodname": "core_courseformat_get_state", "args": {"courseid": int(cid)}}], to=35, retries=2)
        ad = r.json()
        if isinstance(ad, list) and ad and not ad[0].get("error"):
            raw = ad[0].get("data")
            return json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, dict) else None)
    except Exception: pass
    return None

def clean_title(el): return _text_ex(el, bad_cls=BAD_TITLE_CLS) if el else ""
def norm_name(t): return RE_ALNUM.sub("", RE_QEND.sub("", (t or "").lower()).strip())

def names_match(q_title, pre):
    a, b = norm_name(q_title), norm_name(pre)
    if not a or not b: return False
    if a == b or a in b or b in a: return True
    na, nb = RE_DIG.findall(a), RE_DIG.findall(b)
    if na and nb and na != nb: return False
    if difflib.SequenceMatcher(None, a, b).ratio() >= 0.78: return True
    ta = set(RE_WORD.findall((q_title or "").lower())) - STOP_W
    tb = set(RE_WORD.findall((pre or "").lower())) - STOP_W
    return bool(ta and tb and (ta.issubset(tb) or tb.issubset(ta)))

def is_cert_url(u): return any(k in (u or "").lower() for k in CERT_URLS)
def is_cert_act(act, href, title, sec=""):
    if is_cert_url(href): return True
    cls = " ".join(act.get("class") or []).lower() if act else ""
    return any(k in cls for k in CERT_CLS) or bool("/mod/" in (href or "") and "/mod/quiz/" not in (href or "") and RE_CERTW.search(f"{title} {sec}"))

def is_pdf(r): return bool(r and r.status_code == 200 and ("application/pdf" in (r.headers.get("Content-Type") or "").lower() or r.content[:4] == b"%PDF"))
def safe_fn(t): return RE_SAFE.sub("_", (t or "cert")).strip("_")[:40] or "cert"

def save_pdf_cert(acc_id, user, full_name, label, data):
    with state_lock:
        if any(c.get("acc_id") == acc_id and c.get("course") == label and c.get("is_pdf") for c in state["certs"]): return
    cid = uuid.uuid4().hex[:10]
    fn = f"{safe_fn(full_name or user.split('@')[0])}_{safe_fn(label)}.pdf"
    with open(os.path.join(CERT_DIR, f"{cid}_{fn}"), "wb") as f: f.write(data)
    with state_lock:
        state["certs"].append({"id": cid, "acc_id": acc_id, "user": user, "full_name": full_name or user, "course": label, "filename": fn, "url": f"/download_cert/{cid}", "view_url": f"/view_cert/{cid}", "is_pdf": True})
    upd_acc(acc_id, inc_cert=True); save_state()
    log(f"🎓✅ [{full_name or user.split('@')[0]}] PDF ወርዷል ({label})!")

def extract_sesskey(html):
    m = RE_SK1.search(html or "") or RE_SK2.search(html or "")
    return m.group(1) if m else ""

def form_data(form, inc_submit=True):
    d, sub = {}, False
    for i in form.find_all(["input", "button"]):
        n = i.get("name")
        if not n or "cancel" in n.lower() or "previous" in n.lower(): continue
        tp = (i.get("type") or "").lower()
        if tp == "hidden": d[n] = i.get("value", "")
        elif tp == "checkbox": d[n] = i.get("value", "1")
        elif tp == "submit" and inc_submit and not sub: d[n] = i.get("value") or i.get_text(strip=True) or "1"; sub = True
    return d

def prov_of(k):
    return "cerebras" if k.startswith("csk-") else "groq" if k.startswith("gsk_") else "openrouter" if k.startswith("sk-or-") else "gemini"

def ask_ai(ai_sess, acc_id, kstate, prompt, temp=0.0):
    sys_msg = "You are a highly accurate Digital Literacy, IT, Networking, Cybersecurity, and Python exam expert. Verify every answer carefully."
    for _ in range(14):
        if not is_acc_alive(acc_id): return None
        with state_lock: keys = list(state["api_keys"])
        if not keys: log("⚠️ API Key አልገባም — Save አድርግ!"); sleep_acc(acc_id, 5); continue
        with ai_lock: ds = set(dead_pairs)
        order = {"cerebras": 0, "groq": 0, "openrouter": 1, "gemini": 2}
        cands = sorted([(order[prov_of(k)], prov_of(k), i, k, m) for i, k in enumerate(keys, 1) if ("KEY", k) not in ds for m in PROVIDERS[prov_of(k)][1] if (prov_of(k), m) not in ds], key=lambda x: x[0])
        if not cands: log("❌ የገቡት API Keys አልሰሩም!"); return None
        now = time.time()
        with ai_lock:
            ready = [c for c in cands if pair_cooldown.get((c[3], c[4]), 0) <= now]
            if ready: off = kstate.get("rr", 0) % len(ready); kstate["rr"] = kstate.get("rr", 0) + 1
            else: earliest = min(pair_cooldown.get((c[3], c[4]), now) for c in cands)
        if not ready:
            ws = max(1.5, min(12.0, earliest - now + 0.5))
            log(f"⏳ የAPI ገደብ ሞልቷል — {int(ws)}s..."); sleep_acc(acc_id, ws); continue
        for _, p, idx, k, m in (ready[off:] + ready[:off]):
            if not is_acc_alive(acc_id): return None
            try:
                to_p = (6, 12) if p in ("groq", "cerebras") else (10, 20)
                if p != "gemini":
                    hdr = {"Authorization": f"Bearer {k}", "Content-Type": "application/json"}
                    if p == "openrouter": hdr.update({"HTTP-Referer": "https://digitalamhara.et", "X-Title": "DL Bot Pro"})
                    r = ai_sess.post(PROVIDERS[p][0], headers=hdr, json={"model": m, "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt}], "temperature": temp, "max_tokens": 550}, timeout=to_p)
                else:
                    r = ai_sess.post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={k}", json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": temp, "maxOutputTokens": 550}}, timeout=to_p)
                if r.status_code in (401, 403):
                    with ai_lock: dead_pairs.add(("KEY", k))
                    log(f"🚫 Key #{idx} ({p}) ትክክል አይደለም ({r.status_code})"); continue
                if r.status_code == 404:
                    with ai_lock: dead_pairs.add((p, m)); continue
                if r.status_code == 429:
                    ra = r.headers.get("Retry-After")
                    cool = max(5.0, min(30.0, float(ra) if ra and ra.replace(".", "", 1).isdigit() else 12.0))
                    with ai_lock: pair_cooldown[(k, m)] = time.time() + cool; continue
                if r.status_code in (500, 502, 503):
                    with ai_lock: pair_cooldown[(k, m)] = time.time() + 20.0; continue
                data = r.json()
                if "error" in data:
                    msg = str(data["error"].get("message", "")).lower()
                    with ai_lock:
                        if any(w in msg for w in ("not found", "decommissioned", "no endpoints")): dead_pairs.add((p, m))
                        elif "api key" in msg: dead_pairs.add(("KEY", k))
                        else: pair_cooldown[(k, m)] = time.time() + 12.0
                    continue
                txt = (data.get("choices", [{}])[0].get("message", {}).get("content") or "").strip() if p != "gemini" else ((data.get("candidates") or [{}])[0].get("content", {}).get("parts") or [{}])[0].get("text", "").strip()
                if txt: return txt
            except Exception:
                with ai_lock: pair_cooldown[(k, m)] = time.time() + 10.0
    return None

def fetch_grades(s, curl, acc_id):
    gmap, gq = {}, []
    m = RE_ID.search(curl)
    if not m: return gmap, gq
    try:
        r = q_get(s, f"https://digitalamhara.et/dl/grade/report/user/index.php?id={m.group(1)}", acc_id, to=35, retries=2)
        seen = set()
        for tr in make_soup(r.text).select("table.user-grade tr, table tr"):
            lk = tr.select_one("a[href*='/mod/quiz/view.php']")
            if not lk: continue
            href, title, pct = urljoin(r.url, lk["href"]).split("#")[0], clean_title(lk)[:65], None
            pc = tr.select_one("td.column-percentage")
            if pc:
                pm = RE_PCT.search(pc.get_text(" ", strip=True))
                if pm: pct = float(pm.group(1))
            if pct is None:
                gc_, rc_ = tr.select_one("td.column-grade"), tr.select_one("td.column-range")
                if gc_ and rc_:
                    gm, rm = RE_NUM.search(gc_.get_text(" ", strip=True)), RE_NUM.findall(rc_.get_text(" ", strip=True))
                    if gm and rm and float(rm[-1]) > 0: pct = (float(gm.group(1)) / float(rm[-1])) * 100.0
            if pct is not None: gmap[href] = pct
            if href not in seen: seen.add(href); gq.append((href, title, pct))
    except Exception: pass
    return gmap, gq

def mark_manual_done_cmid(s, cmid, sesskey, acc_id):
    if not cmid or not sesskey: return False
    try:
        with note_sem:
            s.post(f"https://digitalamhara.et/dl/lib/ajax/service.php?sesskey={sesskey}&info=core_completion_update_activity_completion_status_manually",
                   json=[{"index": 0, "methodname": "core_completion_update_activity_completion_status_manually", "args": {"cmid": int(cmid), "completed": True}}], timeout=(12, 24), verify=False)
        return True
    except Exception: return False

def do_feedback(s, url, acc_id):
    try:
        r = q_get(s, url, acc_id, to=32, retries=2)
        lk = make_soup(r.text).find("a", href=RE_COMP)
        if not lk: return
        fr = q_get(s, urljoin(r.url, lk["href"]), acc_id, to=32, retries=2)
        fm = make_soup(fr.text).find("form", action=RE_COMP)
        if not fm: return
        d = form_data(fm, True)
        for i in fm.find_all("input"):
            n, tp = i.get("name"), (i.get("type") or "").lower()
            if n and "cancel" not in n.lower():
                if tp == "radio": d[n] = i.get("value", "1")
                elif tp == "text": d[n] = "Very good course"
        for ta in fm.find_all("textarea"):
            if ta.get("name"): d[ta["name"]] = "Very helpful course."
        for sel in fm.find_all("select"):
            if sel.get("name"):
                opts = [o.get("value") for o in sel.find_all("option") if o.get("value") and o.get("value") != "0"]
                if opts: d[sel["name"]] = opts[-1]
        q_post(s, urljoin(fr.url, fm.get("action") or fr.url), acc_id, data=d, to=35, retries=2)
    except Exception: pass

def _drain_ka(r):
    ct = (r.headers.get("Content-Type") or "").lower()
    cl_raw = r.headers.get("Content-Length") or ""
    cl = int(cl_raw) if cl_raw.isdigit() else 0
    if "text/html" in ct or "text/plain" in ct or "json" in ct or (0 < cl <= 262144): _ = r.content
    else:
        for _ch in r.iter_content(chunk_size=2048): break

def view_note_fast(s, url, acc_id, quiz_active=None):
    for attempt in range(3):
        if not is_acc_alive(acc_id): return False
        if quiz_active is not None:
            while quiz_active.is_set() and is_acc_alive(acc_id): time.sleep(0.12)
            if not is_acc_alive(acc_id): return False
        try:
            if "/mod/book/" in url:
                with note_sem: r = s.get(url, timeout=(12, 26), verify=False, allow_redirects=True)
                if "login/index.php" in r.url and "testsession=" not in r.url: return False
                if r.status_code >= 400: continue
                vis = {r.url}
                for _ in range(30):
                    if not is_acc_alive(acc_id): break
                    nxt = make_soup(r.text).select_one("a.booknext, a[title*='Next']")
                    if not nxt or not nxt.get("href"): break
                    nu = urljoin(r.url, nxt["href"])
                    if nu in vis: break
                    vis.add(nu)
                    with note_sem: r = s.get(nu, timeout=(12, 26), verify=False, allow_redirects=True)
                return True
            with note_sem:
                with s.get(url, timeout=(12, 26), verify=False, allow_redirects=False, stream=True) as r:
                    if r.status_code in REDIR:
                        loc = (r.headers.get("Location") or "").lower(); _ = r.content
                        return not ("login/index.php" in loc and "testsession=" not in loc)
                    if r.status_code >= 400:
                        cl4 = r.headers.get("Content-Length") or ""
                        if cl4.isdigit() and int(cl4) < 65536: _ = r.content
                        continue
                    _drain_ka(r); return True
        except Exception:
            sleep_acc(acc_id, 0.8 * (attempt + 1))
    return False

def claim_cert(s, acc_id, user, full_name, label, curl, silent=False):
    su = full_name or user.split("@")[0]
    if not silent: log(f"🎓 [{su[:10]}] ሰርተፍኬት እየወረደ ({label[:18]})...")
    try:
        r = q_get(s, curl, acc_id, 38, retries=3)
        if is_pdf(r): save_pdf_cert(acc_id, user, full_name, label, r.content); return True
        sp, sep = make_soup(r.text), ("&" if "?" in curl else "?")
        if "/mod/customcert/view.php" in curl:
            for qp in ("downloadown=1", "downloadissue=1"):
                pr = q_get(s, f"{curl}{sep}{qp}", acc_id, 38, retries=2)
                if is_pdf(pr): save_pdf_cert(acc_id, user, full_name, label, pr.content); return True
        if "/mod/certificate/view.php" in curl or "/mod/simplecertificate/view.php" in curl:
            pr = q_get(s, f"{curl}{sep}action=get", acc_id, 38, retries=2)
            if is_pdf(pr): save_pdf_cert(acc_id, user, full_name, label, pr.content); return True
        for fm in sp.find_all("form"):
            act = urljoin(r.url, fm.get("action") or r.url)
            if any(b in act.lower() for b in ("logout", "search", "login")): continue
            fd = form_data(fm, True) or ({"downloadown": "1"} if "/mod/customcert/" in curl else {})
            if not fd: continue
            if (fm.get("method") or "post").lower() == "get":
                with quiz_sem: pr = s.get(act, params=fd, timeout=(15, 38), verify=False)
            else: pr = q_post(s, act, acc_id, data=fd, to=40, retries=2)
            if is_pdf(pr): save_pdf_cert(acc_id, user, full_name, label, pr.content); return True
        for a in sp.find_all("a", href=True):
            hl = a["href"].lower()
            if any(k in hl for k in CERT_LINKS) and not any(b in hl for b in ("login", "logout", "my_certificates", "my.php")):
                t = urljoin(r.url, a["href"])
                if t.split("#")[0] == curl.split("#")[0]: continue
                pr = q_get(s, t, acc_id, 38, retries=2)
                if is_pdf(pr): save_pdf_cert(acc_id, user, full_name, label, pr.content); return True
        for tg in sp.find_all(["iframe", "object", "embed"]):
            src = tg.get("src") or tg.get("data")
            if src:
                pr = q_get(s, urljoin(r.url, src), acc_id, 38, retries=2)
                if is_pdf(pr): save_pdf_cert(acc_id, user, full_name, label, pr.content); return True
    except Exception as e:
        if not silent: log(f"❌ [{su[:10]}] ሰርተፍኬት ስህተት: {e}")
    return False

def check_my_certs(s, acc_id, user, full_name):
    for ep in ("https://digitalamhara.et/dl/admin/tool/certificate/my.php", "https://digitalamhara.et/dl/mod/customcert/my_certificates.php"):
        try:
            r = q_get(s, ep, acc_id, 32, retries=2)
            if r.status_code != 200 or ("login/index.php" in r.url and "testsession=" not in r.url): continue
            for i, a in enumerate(make_soup(r.text).find_all("a", href=True), 1):
                hl = a["href"].lower()
                if any(k in hl for k in ("pluginfile.php", "view.php?code=", "downloadcert", "downloadown", ".pdf")):
                    pr = q_get(s, urljoin(r.url, a["href"]), acc_id, 35, retries=2)
                    if is_pdf(pr):
                        lbl = clean_title(a)[:28] or f"Certificate_{i}"
                        if lbl.lower() in ("download", "view", "view certificate", "get certificate"): lbl = f"Certificate_{i}"
                        save_pdf_cert(acc_id, user, full_name, lbl, pr.content)
        except Exception: pass

def is_done(act):
    if not act: return False
    c = act.select_one(".activity-information, .completion-info, .automatic-completion-conditions, [data-region='completion-info']")
    if c:
        ct = c.get_text(" ", strip=True)
        if RE_TODO.search(ct): return False
        if RE_DONE.search(ct): return True
    return bool(act.select_one("[data-toggletype='manual:undo']"))

def locked_prereqs_of(soup):
    out = []
    for box in soup.select(".availabilityinfo, .isrestricted"):
        bt = box.get_text(" ", strip=True)
        if not bt or not any(k in bt.lower() for k in ("not available unless", "restricted", "achieve")): continue
        sts = box.find_all(["strong", "b"])
        got = False
        for e in sts:
            t = e.get_text(" ", strip=True)
            if len(t) > 3 and not RE_LPRE.match(t): out.append(t); got = True
        if not got:
            for it in (box.find_all("li") or [box]):
                for m in RE_PREREQ.finditer(it.get_text(" ", strip=True)):
                    n = RE_PTAIL.sub("", m.group(1)).strip()
                    if len(n) > 3: out.append(n)
    uniq, seen = [], set()
    for p in out:
        pn = norm_name(p)
        if pn and pn not in seen: seen.add(pn); uniq.append(p)
    return uniq

def opt_label(el):
    row = el.find_parent("div", class_=RE_R01)
    if row: return _text_ex(row, bad_tags=BAD_OPT_TAGS, bad_cls=BAD_OPT_CLS) or row.get_text(" ", strip=True)
    if el.get("id"):
        rt = el.find_parent("div", class_="answer") or el.parent
        lb = rt.find("label", attrs={"for": el["id"]}) if rt else None
        if lb: return lb.get_text(" ", strip=True)
    p = el.find_parent("label") or el.find_parent("div")
    return p.get_text(" ", strip=True) if p else ""

def learn_review(html, qmem):
    if not html: return
    chg = False
    for q in make_soup(html).select(".que"):
        qt = q.select_one(".qtext")
        if not qt: continue
        qk = norm_name(qt.get_text(" ", strip=True))[:180]
        if not qk: continue
        cls = set(q.get("class") or [])
        ra = q.select_one(".rightanswer")
        rat = RE_RANS.sub("", ra.get_text(" ", strip=True)).strip() if ra else ""
        chk = [x for x in (opt_label(i) for i in q.select(".answer input[type='radio'], .answer input[type='checkbox']") if i.has_attr("checked")) if x]
        with cache_lock:
            e = qmem.setdefault(qk, {"correct": [], "wrong": [], "rightanswer": ""})
            g = global_qcache.setdefault(qk, {"correct": [], "wrong": [], "rightanswer": ""})
            if rat: e["rightanswer"] = g["rightanswer"] = rat; chg = True
            if "correct" in cls and "incorrect" not in cls and "partiallycorrect" not in cls and chk:
                e["correct"] = g["correct"] = chk; chg = True
            elif "incorrect" in cls or "partiallycorrect" in cls:
                provisional_qcache.pop(qk, None)
                for lb in chk:
                    if lb not in e["wrong"]: e["wrong"].append(lb)
                    if lb not in g["wrong"]: g["wrong"].append(lb); chg = True
    if chg: save_qcache()

def learn_from_view(s, html, base, qmem, acc_id):
    lks = make_soup(html).find_all("a", href=RE_REV)
    if not lks: return
    u = urljoin(base, lks[-1]["href"])
    if "showall=" not in u: u += ("&showall=1" if "?" in u else "?showall=1")
    try: learn_review(q_get(s, u, acc_id, 30, retries=2).text, qmem)
    except Exception: pass

def match_opts(opts, saved):
    picks = []
    for sl in saved:
        sn = norm_name(sl)
        if not sn: continue
        bi, bs = -1, 0.0
        for i, ot in enumerate(opts):
            on = norm_name(ot)
            if not on: continue
            if sn == on or sn in on or on in sn: bi, bs = i, 1.0; break
            sc = difflib.SequenceMatcher(None, sn, on).ratio()
            if sc > bs: bi, bs = i, sc
        if bi >= 0 and bs >= 0.85 and bi not in picks: picks.append(bi)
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
    except Exception: pass
    return None
