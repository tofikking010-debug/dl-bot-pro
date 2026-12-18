import os, gc, re, time, uuid, json, socket, difflib, threading
from urllib.parse import urljoin, urlparse
import requests, urllib3
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup, NavigableString, Tag, Comment

# Force IPv4 so cloud containers (Render) never stall on broken IPv6 routes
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

BASE_DIR = "/tmp/dl_bot_pro"
CERT_DIR = os.path.join(BASE_DIR, "certs")
STATE_FILE = os.path.join(BASE_DIR, "state.json")
QCACHE_FILE = os.path.join(BASE_DIR, "qcache.json")
os.makedirs(CERT_DIR, exist_ok=True)

PROXY_URL = (os.environ.get("PROXY_URL") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or "").strip()

state_lock = threading.Lock()
cache_lock = threading.Lock()
ai_lock = threading.Lock()
inflight_lock = threading.Lock()

login_sem = threading.Semaphore(1)
quiz_sem = threading.Semaphore(16)
note_sem = threading.Semaphore(24)

global_qcache, provisional_qcache, inflight_questions = {}, {}, {}
dead_pairs, pair_cooldown = set(), {}

PROVIDERS = {
    "cerebras": ("https://api.cerebras.ai/v1/chat/completions", ["llama-3.3-70b", "llama3.1-8b"]),
    "groq": ("https://api.groq.com/openai/v1/chat/completions", ["llama-3.3-70b-versatile", "meta-llama/llama-4-scout-17b-16e-instruct", "llama-3.1-8b-instant"]),
    "openrouter": ("https://openrouter.ai/api/v1/chat/completions", ["meta-llama/llama-3.3-70b-instruct:free", "google/gemini-2.0-flash-exp:free", "qwen/qwen3-32b:free", "openrouter/free"]),
    "gemini": ("", ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-2.0-flash", "gemini-3.5-flash-lite"]),
}

state = {
    "paused": False, "lock_paused": False, "concurrency": 3, "courses": "", "api_keys": [],
    "base_url": os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/"),
    "accounts": [], "lock_accounts": [], "certs": [],
    "logs": ["🚀 DL Bot Pro v8.2 CloudFix (24/7 ON) ዝግጁ ነው — IPv4 + TCP Probe + Proxy Support + LockGuard!"]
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
            state["concurrency"] = int(s.get("concurrency", 3))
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

def make_session(pool=24, verify=False):
    s = requests.Session(); s.verify = verify
    ad = HTTPAdapter(pool_connections=pool, pool_maxsize=pool, max_retries=0)
    s.mount("https://", ad); s.mount("http://", ad)
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Linux; Android 13; TECNO KI5k) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Upgrade-Insecure-Requests": "1",
        "Connection": "keep-alive"
    })
    if PROXY_URL:
        s.proxies.update({"http": PROXY_URL, "https": PROXY_URL})
    return s

def sleep_acc(acc_id, sec):
    end = time.time() + sec
    while is_acc_alive(acc_id) and time.time() < end:
        time.sleep(min(0.25, max(0.05, end - time.time())))

def _short_err(e): return f"{type(e).__name__}: {str(e)[:45]}"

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

def _probe_tcp(host="digitalamhara.et", port=443, timeout=10):
    """Fast 10s IPv4 TCP check: tells instantly if Render IP is blocked/dropped before waiting 70s!"""
    if PROXY_URL:
        return True, "proxy"
    t0 = time.time()
    try:
        ip = socket.gethostbyname(host)
        sock = socket.create_connection((ip, port), timeout=timeout)
        sock.close()
        return True, f"{ip} ({round(time.time()-t0, 2)}s)"
    except Exception as e:
        return False, _short_err(e)

def _reset_session_pool(s):
    try:
        ad_https = s.get_adapter("https://")
        if hasattr(ad_https, "poolmanager") and ad_https.poolmanager:
            ad_https.poolmanager.clear()
    except Exception:
        pass

def q_get(s, u, acc_id, to=45, allow_redirects=True, tag="", retries=3):
    last_err, cto, rto = None, 15, max(to, 40)
    hard_to = cto + rto + 10
    for i in range(retries):
        if not is_acc_alive(acc_id): raise RuntimeError("ቆሟል")
        t0 = time.time()
        hdrs = {"Connection": "close"} if i >= 1 else None
        try:
            with quiz_sem:
                return _hard_req(lambda: s.get(u, timeout=(cto, rto), verify=False, allow_redirects=allow_redirects, headers=hdrs), hard_to)
        except Exception as e:
            last_err = e
            _reset_session_pool(s)
            if not is_acc_alive(acc_id): raise
            if i < retries - 1:
                ws = min(6.0, 2.0 * (i + 1))
                log(f"⏳ {f'[{tag}] ' if tag else ''}GET ዘገየ ({_short_err(e)}, {int(time.time()-t0)}s) — retry {i+2}/{retries}...")
                if tag: upd_acc(acc_id, step=f"Retry {i+2}/{retries} ({_short_err(e)[:22]})")
                sleep_acc(acc_id, ws)
    raise last_err

def q_post(s, u, acc_id, data=None, jd=None, to=50, allow_redirects=True, tag="", retries=3):
    last_err, cto, rto = None, 15, max(to, 45)
    hard_to = cto + rto + 10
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
            _reset_session_pool(s)
            if not is_acc_alive(acc_id): raise
            if i < retries - 1:
                ws = min(6.0, 2.0 * (i + 1))
                log(f"⏳ {f'[{tag}] ' if tag else ''}POST ዘገየ ({_short_err(e)}, {int(time.time()-t0)}s) — retry {i+2}/{retries}...")
                if tag: upd_acc(acc_id, step=f"POST Retry {i+2}/{retries} ({_short_err(e)[:22]})")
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
        er = q_get(s, "https://digitalamhara.et/dl/user/edit.php", acc_id, 45, retries=1)
        esp = make_soup(er.text)
        fn_el, ln_el = esp.find("input", {"name": "firstname"}), esp.find("input", {"name": "lastname"})
        fn = ((fn_el.get("value") if fn_el else "") or "").strip()
        ln = ((ln_el.get("value") if ln_el else "") or "").strip()
        full = _valid_person_name(f"{fn} {ln}".strip())
        if full: upd_acc(acc_id, full_name=full); save_state(); return full
    except Exception: pass
    try:
        pr = q_get(s, "https://digitalamhara.et/dl/user/profile.php", acc_id, 45, retries=1)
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
        tcp_ok, tcp_info = _probe_tcp("digitalamhara.et", 443, timeout=10)
        if not tcp_ok:
            log(f"🚫 [{su}] TCP 443 አልተገናኘም: {tcp_info} — ይህ ሰርቨር IP ከdigitalamhara.et ተዘግቷል/ዘግይቷል!")
            return False, "", f"Render IP አልተገናኘም ({tcp_info}) — PROXY_URL ወይም ሌላ Region/Termux"
        log(f"🌐 [{su}] TCP 443 OK: {tcp_info}")
        upd_acc(acc_id, step="Login 1/2...")
        lr = q_get(s, lu, acc_id, to=45, allow_redirects=False, tag=su, retries=3)
        for _ in range(3):
            if lr.status_code not in REDIRECT_CODES: break
            loc1 = urljoin(lu, lr.headers.get("Location") or "")
            if not loc1: break
            lr = q_get(s, loc1, acc_id, to=45, allow_redirects=False, tag=su, retries=2)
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
            to=50, allow_redirects=False, tag=su, retries=2
        )

    if pr.status_code in REDIRECT_CODES:
        loc = urljoin(lu, pr.headers.get("Location") or "")
        for _ in range(4):
            if "login/index.php" in loc and "testsession=" not in loc:
                return False, "", "Email ወይም Password ተሳስቷል!"
            if "testsession=" in loc:
                try:
                    tr = q_get(s, loc, acc_id, to=45, allow_redirects=False, tag=su, retries=2)
                    if tr.status_code in REDIRECT_CODES:
                        loc = urljoin(loc, tr.headers.get("Location") or "")
                        continue
                    return True, tr.text, ""
                except Exception: return True, "", ""
            break
        try:
            dr = q_get(s, "https://digitalamhara.et/dl/my/courses.php", acc_id, to=45, tag=su, retries=2)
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
                to=50, retries=2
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
        for a in container.find_all("a", href=True):
            m = RE_COURSE_VIEW.search(a["href"])
            if m and m.group(1) != "1" and m.group(1) not in seen:
                seen.add(m.group(1)); cid = m.group(1)
                found.append({"url": f"https://digitalamhara.et/dl/course/view.php?id={cid}", "name": clean_title(a)[:45], "progress": None})
    if not found:
        return [{"url": f"https://digitalamhara.et/dl/course/view.php?id={cid}", "name": f"Course {i}", "progress": None} for i, cid in enumerate((2, 3, 4), 1)]
    found.sort(key=lambda x: int(RE_ID_PARAM.search(x["url"]).group(1)))
    return found[:3]

def fetch_course_state_ajax(s, cid, sesskey, acc_id):
    if not cid or not sesskey: return None
    try:
        r = q_post(
            s, f"https://digitalamhara.et/dl/lib/ajax/service.php?sesskey={sesskey}&info=core_courseformat_get_state",
            acc_id, jd=[{"index": 0, "methodname": "core_courseformat_get_state", "args": {"courseid": int(cid)}}],
            to=50, retries=2
        )
        ad = r.json()
        if isinstance(ad, list) and ad and not ad[0].get("error"):
            raw = ad[0].get("data")
            return json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, dict) else None)
    except Exception: pass
    return None

def clean_title(el): return _text_excluding(el, bad_classes=BAD_TITLE_CLASSES) if el else ""
def norm_name(t): return RE_NON_ALNUM.sub("", RE_QUIZ_END.sub("", (t or "").lower()).strip())

def names_match(q_title, pre):
    a, b = norm_name(q_title), norm_name(pre)
    if not a or not b: return False
    if a == b or a in b or b in a: return True
    na, nb = RE_DIGITS.findall(a), RE_DIGITS.findall(b)
    if na and nb and na != nb: return False
    if difflib.SequenceMatcher(None, a, b).ratio() >= 0.78: return True
    ta = set(RE_WORDS.findall((q_title or "").lower())) - STOP_WORDS
    tb = set(RE_WORDS.findall((pre or "").lower())) - STOP_WORDS
    return bool(ta and tb and (ta.issubset(tb) or tb.issubset(ta)))

def is_cert_url(u): return any(k in (u or "").lower() for k in CERT_URL_KEYS)

def is_cert_act(act, href, title, sec=""):
    if is_cert_url(href): return True
    cls = " ".join(act.get("class") or []).lower() if act else ""
    if any(k in cls for k in CERT_MOD_CLASSES): return True
    return bool("/mod/" in (href or "") and "/mod/quiz/" not in (href or "") and RE_CERT_WORD.search(f"{title} {sec}"))

def is_pdf(r):
    return bool(r and r.status_code == 200 and ("application/pdf" in (r.headers.get("Content-Type") or "").lower() or r.content[:4] == b"%PDF"))

def safe_fn(t): return RE_SAFE_FN.sub("_", (t or "cert")).strip("_")[:40] or "cert"

def save_pdf_cert(acc_id, user, full_name, label, data):
    with state_lock:
        if any(c.get("acc_id") == acc_id and c.get("course") == label and c.get("is_pdf") for c in state["certs"]): return
    cid = uuid.uuid4().hex[:10]
    fn = f"{safe_fn(full_name or user.split('@')[0])}_{safe_fn(label)}.pdf"
    with open(os.path.join(CERT_DIR, f"{cid}_{fn}"), "wb") as f: f.write(data)
    with state_lock:
        state["certs"].append({
            "id": cid, "acc_id": acc_id, "user": user, "full_name": full_name or user,
            "course": label, "filename": fn, "url": f"/download_cert/{cid}", "view_url": f"/view_cert/{cid}", "is_pdf": True
        })
    upd_acc(acc_id, inc_cert=True); save_state()
    log(f"🎓✅ [{full_name or user.split('@')[0]}] PDF ወርዷል ({label})!")

def extract_sesskey(html):
    m = RE_SESSKEY_1.search(html or "") or RE_SESSKEY_2.search(html or "")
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
        if not keys:
            log("⚠️ API Key አልገባም — እባክህ API Key አስገብተህ Save አድርግ!"); sleep_acc(acc_id, 5); continue
        with ai_lock: ds = set(dead_pairs)
        order = {"cerebras": 0, "groq": 0, "openrouter": 1, "gemini": 2}
        cands = sorted(
            [(order[prov_of(k)], prov_of(k), i, k, m)
             for i, k in enumerate(keys, 1) if ("KEY", k) not in ds
             for m in PROVIDERS[prov_of(k)][1] if (prov_of(k), m) not in ds],
            key=lambda x: x[0]
        )
        if not cands: log("❌ የገቡት API Keys አልሰሩም! አዲስ Key ጨምርበት።"); return None
        now = time.time()
        with ai_lock:
            ready = [c for c in cands if pair_cooldown.get((c[3], c[4]), 0) <= now]
            if ready: off = kstate.get("rr", 0) % len(ready); kstate["rr"] = kstate.get("rr", 0) + 1
            else: earliest = min(pair_cooldown.get((c[3], c[4]), now) for c in cands)
        if not ready:
            ws = max(1.5, min(12.0, earliest - now + 0.5))
            log(f"⏳ የAPI ገደብ ሞልቷል — {int(ws)}s ጠብቆ ይቀጥላል..."); sleep_acc(acc_id, ws); continue
        for _, p, idx, k, m in (ready[off:] + ready[:off]):
            if not is_acc_alive(acc_id): return None
            try:
                to_pair = (6, 12) if p in ("groq", "cerebras") else (10, 20)
                hard_ai = to_pair[0] + to_pair[1] + 6
                if p != "gemini":
                    hdr = {"Authorization": f"Bearer {k}", "Content-Type": "application/json"}
                    if p == "openrouter": hdr.update({"HTTP-Referer": "https://digitalamhara.et", "X-Title": "DL Bot Pro"})
                    r = _hard_req(lambda: ai_sess.post(PROVIDERS[p][0], headers=hdr, json={"model": m, "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt}], "temperature": temp, "max_tokens": 550}, timeout=to_pair), hard_ai)
                else:
                    r = _hard_req(lambda: ai_sess.post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={k}", json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": temp, "maxOutputTokens": 550}}, timeout=to_pair), hard_ai)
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
    m = RE_ID_PARAM.search(curl)
    if not m: return gmap, gq
    try:
        r = q_get(s, f"https://digitalamhara.et/dl/grade/report/user/index.php?id={m.group(1)}", acc_id, to=45, retries=2)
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
            _hard_req(lambda: s.post(
                f"https://digitalamhara.et/dl/lib/ajax/service.php?sesskey={sesskey}&info=core_completion_update_activity_completion_status_manually",
                json=[{"index": 0, "methodname": "core_completion_update_activity_completion_status_manually", "args": {"cmid": int(cmid), "completed": True}}],
                timeout=(15, 30), verify=False
            ), 55)
        return True
    except Exception: return False

def do_feedback(s, url, acc_id):
    try:
        r = q_get(s, url, acc_id, to=45, retries=2)
        lk = make_soup(r.text).find("a", href=RE_COMPLETE_PHP)
        if not lk: return
        fr = q_get(s, urljoin(r.url, lk["href"]), acc_id, to=45, retries=2)
        fm = make_soup(fr.text).find("form", action=RE_COMPLETE_PHP)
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
        q_post(s, urljoin(fr.url, fm.get("action") or fr.url), acc_id, data=d, to=50, retries=2)
    except Exception: pass

def _drain_keepalive(r):
    ctype = (r.headers.get("Content-Type") or "").lower()
    cl_raw = r.headers.get("Content-Length")
    cl = int(cl_raw) if (cl_raw and cl_raw.isdigit()) else 0
    if "text/html" in ctype or "text/plain" in ctype or "json" in ctype or (0 < cl <= 262144): _ = r.content
    else:
        for _ch in r.iter_content(chunk_size=2048): break

def _fetch_one_note(s, url):
    with s.get(url, timeout=(15, 35), verify=False, allow_redirects=False, stream=True) as r:
        if r.status_code in REDIRECT_CODES:
            loc = (r.headers.get("Location") or "").lower()
            _ = r.content
            return not ("login/index.php" in loc and "testsession=" not in loc)
        if r.status_code >= 400:
            cl4 = r.headers.get("Content-Length") or ""
            if cl4.isdigit() and int(cl4) < 65536: _ = r.content
            return False
        _drain_keepalive(r)
        return True

def view_note_fast(s, url, acc_id, quiz_active=None):
    for attempt in range(3):
        if not is_acc_alive(acc_id): return False
        if quiz_active is not None:
            while quiz_active.is_set() and is_acc_alive(acc_id): time.sleep(0.12)
            if not is_acc_alive(acc_id): return False
        try:
            if "/mod/book/" in url:
                with note_sem: r = _hard_req(lambda: s.get(url, timeout=(15, 35), verify=False, allow_redirects=True), 60)
                if "login/index.php" in r.url and "testsession=" not in r.url: return False
                if r.status_code >= 400: continue
                vis = {r.url}
                for _ in range(30):
                    if not is_acc_alive(acc_id): break
                    if quiz_active is not None and quiz_active.is_set(): time.sleep(0.15)
                    nxt = make_soup(r.text).select_one("a.booknext, a[title*='Next']")
                    if not nxt or not nxt.get("href"): break
                    nu = urljoin(r.url, nxt["href"])
                    if nu in vis: break
                    vis.add(nu)
                    with note_sem: r = _hard_req(lambda: s.get(nu, timeout=(15, 35), verify=False, allow_redirects=True), 60)
                return True
            with note_sem:
                if _hard_req(lambda: _fetch_one_note(s, url), 60): return True
        except Exception:
            sleep_acc(acc_id, 0.8 * (attempt + 1))
    return False

def claim_cert(s, acc_id, user, full_name, label, curl, silent=False):
    su = full_name or user.split("@")[0]
    if not silent: log(f"🎓 [{su[:10]}] ሰርተፍኬት እየወረደ ({label[:18]})...")
    try:
        r = q_get(s, curl, acc_id, 45, retries=3)
        if is_pdf(r): save_pdf_cert(acc_id, user, full_name, label, r.content); return True
        if "not available unless" in (r.text or "").lower() and not silent:
            log(f"🔒 [{su[:10]}] '{label[:16]}' ሰርተፍኬት ተቆልፏል!")
        sp, sep = make_soup(r.text), ("&" if "?" in curl else "?")
        if "/mod/customcert/view.php" in curl:
            for qp in ("downloadown=1", "downloadissue=1"):
                pr = q_get(s, f"{curl}{sep}{qp}", acc_id, 45, retries=2)
                if is_pdf(pr): save_pdf_cert(acc_id, user, full_name, label, pr.content); return True
        if "/mod/certificate/view.php" in curl or "/mod/simplecertificate/view.php" in curl:
            pr = q_get(s, f"{curl}{sep}action=get", acc_id, 45, retries=2)
            if is_pdf(pr): save_pdf_cert(acc_id, user, full_name, label, pr.content); return True
        for fm in sp.find_all("form"):
            act = urljoin(r.url, fm.get("action") or r.url)
            if any(b in act.lower() for b in ("logout", "search", "login")): continue
            fd = form_data(fm, True)
            if not fd:
                if "/mod/customcert/" in curl: fd = {"downloadown": "1"}
                else: continue
            if (fm.get("method") or "post").lower() == "get":
                with quiz_sem: pr = _hard_req(lambda: s.get(act, params=fd, timeout=(15, 45), verify=False), 70)
            else:
                pr = q_post(s, act, acc_id, data=fd, to=50, retries=2)
            if is_pdf(pr): save_pdf_cert(acc_id, user, full_name, label, pr.content); return True
        for a in sp.find_all("a", href=True):
            hl = a["href"].lower()
            if any(k in hl for k in CERT_LINK_KEYS):
                if any(b in hl for b in ("login", "logout", "my_certificates", "my.php")): continue
                target = urljoin(r.url, a["href"])
                if target.split("#")[0] == curl.split("#")[0]: continue
                pr = q_get(s, target, acc_id, 45, retries=2)
                if is_pdf(pr): save_pdf_cert(acc_id, user, full_name, label, pr.content); return True
        for tg in sp.find_all(["iframe", "object", "embed"]):
            src = tg.get("src") or tg.get("data")
            if src:
                pr = q_get(s, urljoin(r.url, src), acc_id, 45, retries=2)
                if is_pdf(pr): save_pdf_cert(acc_id, user, full_name, label, pr.content); return True
        if not silent: log(f"⚠️ [{su[:10]}] '{label[:16]}' PDF አልተመለሰም (status={r.status_code})")
    except Exception as e:
        if not silent: log(f"❌ [{su[:10]}] ሰርተፍኬት ስህተት: {e}")
    return False

def check_my_certs(s, acc_id, user, full_name):
    for ep in ("https://digitalamhara.et/dl/admin/tool/certificate/my.php", "https://digitalamhara.et/dl/mod/customcert/my_certificates.php"):
        try:
            r = q_get(s, ep, acc_id, 45, retries=2)
            if r.status_code != 200 or ("login/index.php" in r.url and "testsession=" not in r.url): continue
            for i, a in enumerate(make_soup(r.text).find_all("a", href=True), 1):
                hl = a["href"].lower()
                if any(k in hl for k in ("pluginfile.php", "view.php?code=", "downloadcert", "downloadown", ".pdf")):
                    pr = q_get(s, urljoin(r.url, a["href"]), acc_id, 45, retries=2)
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
        if RE_TODO_FAIL.search(ct): return False
        if RE_DONE.search(ct): return True
    return bool(act.select_one("[data-toggletype='manual:undo']"))

def locked_prereqs_of(soup):
    out = []
    def pull(box):
        bt = box.get_text(" ", strip=True)
        if not bt or ("not available unless" not in bt.lower() and "restricted" not in bt.lower() and "achieve" not in bt.lower()):
            return
        sts = box.find_all(["strong", "b"])
        if sts:
            got = False
            for e in sts:
                t = e.get_text(" ", strip=True)
                if len(t) > 3 and not RE_LOCK_PREFIX.match(t):
                    out.append(t); got = True
            if got: return
        for it in (box.find_all("li") or [box]):
            for m in RE_PREREQ.finditer(it.get_text(" ", strip=True)):
                n = RE_PREREQ_TAIL.sub("", m.group(1)).strip()
                if len(n) > 3: out.append(n)
    boxes = soup.select(".availabilityinfo, .isrestricted")
    for b in boxes:
        pull(b)
    uniq, seen = [], set()
    for p in out:
        pn = norm_name(p)
        if pn and pn not in seen: seen.add(pn); uniq.append(p)
    return uniq

def opt_label(el):
    row = el.find_parent("div", class_=RE_R01)
    if row: return _text_excluding(row, bad_tags=BAD_OPT_TAGS, bad_classes=BAD_OPT_CLASSES) or row.get_text(" ", strip=True)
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
        rat = RE_RIGHTANS.sub("", ra.get_text(" ", strip=True)).strip() if ra else ""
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
    lks = make_soup(html).find_all("a", href=RE_REVIEW_LINK)
    if not lks: return
    u = urljoin(base, lks[-1]["href"])
    if "showall=" not in u: u += ("&showall=1" if "?" in u else "?showall=1")
    try: learn_review(q_get(s, u, acc_id, 45, retries=2).text, qmem)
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
