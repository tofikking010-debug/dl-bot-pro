import os, gc, re, time, json, threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin
import requests
from core import (
    state, state_lock, cache_lock, inflight_lock, global_qcache, provisional_qcache, inflight_questions,
    RE_ID_PARAM, RE_SECTION_NUM, RE_SECTION_PHP, SKIP_NOTE_KEYS,
    make_soup, save_state, log, upd_acc, is_acc_alive, make_session, sleep_acc,
    q_get, q_post, moodle_login, parse_name_from_html, fetch_name_bg,
    find_my_3_courses, fetch_course_state_ajax, clean_title, norm_name, names_match,
    is_cert_url, is_cert_act, extract_sesskey, form_data, ask_ai, fetch_grades,
    mark_manual_done_cmid, do_feedback, view_note_fast, claim_cert, check_my_certs,
    is_done, locked_prereqs_of, opt_label, learn_review, learn_from_view, match_opts, get_mem
)

kstate = {"rr": 0}
active_workers, active_lock_workers = set(), set()
active_lock, manager_lock = threading.Lock(), threading.Lock()
manager_thread, manager_pid = None, None

def review_pct(html):
    sp = make_soup(html)
    tb = sp.select_one("table.quizreviewsummary")
    txt = tb.get_text(" ", strip=True) if tb else sp.get_text(" ", strip=True)[:3000]
    m = re.search(r"Grade[^%]*\((\d+(?:\.\d+)?)\s*%\)", txt, re.I)
    if m: return float(m.group(1))
    m2 = re.search(r"(?:Grade|Marks)\s+(\d+(?:\.\d+)?)\s*(?:/|out of)\s*(\d+(?:\.\d+)?)", txt, re.I)
    return (float(m2.group(1)) / float(m2.group(2))) * 100.0 if (m2 and float(m2.group(2)) > 0) else None

def quiz_status(html):
    sp = make_soup(html)
    cp = sp.select_one(".activity-information, .automatic-completion-conditions")
    ct = cp.get_text(" ", strip=True) if cp else ""
    if "No more attempts are allowed" in html: return True, "no_attempts_left", 100.0
    ga = sp.select_one("#feedback, .quizgradefeedback, .quizattemptsummary")
    m = re.search(r"(?:Highest|Final|Your final)\s+grade[^0-9]*(\d+(?:\.\d+)?)\s*(?:/|out of)\s*(\d+(?:\.\d+)?)", (ga or sp).get_text(" ", strip=True), re.I)
    if m and float(m.group(2)) > 0:
        p = (float(m.group(1)) / float(m.group(2))) * 100.0
        return (p >= 80.0), f"{p:.0f}%", p
    tb = sp.select_one("table.quizattemptsummary")
    if tb:
        hs = [th.get_text(" ", strip=True) for th in tb.select("thead th")]
        gc_, mt = next(((i, float(hm.group(1))) for i, h in enumerate(hs) for hm in [re.search(r"(?:Grade|Marks)\s*/\s*(\d+(?:\.\d+)?)", h, re.I)] if hm), (None, None))
        if gc_ is not None and mt and mt > 0:
            bp = -1.0
            for tr in tb.select("tbody tr"):
                tds = tr.find_all(["td", "th"])
                if gc_ < len(tds):
                    gm = re.search(r"(\d+(?:\.\d+)?)", tds[gc_].get_text(" ", strip=True))
                    if gm: bp = max(bp, (float(gm.group(1)) / mt) * 100.0)
            if bp >= 0: return (bp >= 80.0), f"{bp:.0f}%", bp
    if "Failed:" in ct or "Failed: Receive a passing grade" in html: return False, "failed_badge", 0.0
    if "Done: Receive a passing grade" in ct or "Done: Receive a passing grade" in html: return True, "passed_badge", 85.0
    if "To do: Receive a passing grade" in ct or "To do: Receive a grade" in ct: return False, "todo_badge", 0.0
    return None, "no_grade_yet", None

def page_bundle(sp, base):
    fm = sp.find("form", id="responseform")
    if not fm: return None
    hid, slots, mc, mat, txt = {}, [], [], [], []
    for i in fm.find_all("input"):
        n, tp = i.get("name"), (i.get("type") or "").lower()
        if n and tp == "hidden":
            v = i.get("value", "")
            if n == "slots":
                for sl in re.findall(r"\d+", v):
                    if sl not in slots: slots.append(sl)
            else: hid[n] = v
    for q in fm.select(".que"):
        qt = q.select_one(".qtext")
        if not qt: continue
        qtxt = qt.get_text(" ", strip=True)
        qk = norm_name(qtxt)[:180]
        inps = [i for i in q.select(".answer input[type='radio'], .answer input[type='checkbox']") if i.get("value") != "-1"]
        if inps:
            ro = [opt_label(x) for x in inps]
            mc.append({
                "q_key": qk, "qtext": qtxt, "is_multi": inps[0].get("type") == "checkbox",
                "raw_opts": ro, "opts": [f"{i+1}. {l}" for i, l in enumerate(ro)],
                "inp_specs": [{"name": x.get("name", ""), "value": x.get("value", "1")} for x in inps]
            })
            continue
        for sel in q.select(".answer select"):
            if not sel.get("name"): continue
            row = sel.find_parent("tr")
            rt = row.select_one(".text").get_text(" ", strip=True) if (row and row.select_one(".text")) else ""
            os_ = [(o.get("value"), o.get_text(strip=True)) for o in sel.find_all("option") if o.get("value") and o.get("value") != "0"]
            if os_: mat.append({"name": sel["name"], "qtext": qtxt, "row_txt": rt, "opts": os_})
        for ti in q.select(".answer input[type='text'], .answer textarea"):
            if ti.get("name"): txt.append({"name": ti["name"], "qtext": qtxt})
    return {"action": urljoin(base, fm.get("action") or ""), "hidden": hid, "slots": slots, "mc": mc, "match": mat, "text": txt}

def _safe_valid_indices(it, raw_nums, wrong_idx_set):
    n_opts = len(it["raw_opts"])
    if not it["is_multi"]:
        for p in raw_nums:
            if 0 <= p < n_opts and p not in wrong_idx_set:
                return [p]
        for p in range(n_opts):
            if p not in wrong_idx_set:
                return [p]
        return [0]
    vn = [p for p in dict.fromkeys(raw_nums) if 0 <= p < n_opts]
    return vn or [0]

def batch_ai(ai_sess, acc_id, items, tag, qmem, retry=False):
    res, to_ask, waited, my_ev = {}, [], [], {}
    if not retry:
        for it in items:
            qk, evw = it["q_key"], None
            with inflight_lock:
                if qk in inflight_questions: evw = inflight_questions[qk]
                else:
                    ev = threading.Event()
                    inflight_questions[qk] = my_ev[qk] = ev
                    to_ask.append(it)
            if evw: waited.append((it, evw))
    else: to_ask = list(items)
    try:
        tp = 0.2 if retry else 0.0
        for s0 in range(0, len(to_ask), 18):
            if not is_acc_alive(acc_id): return None
            bat = to_ask[s0:s0+18]
            if len(bat) >= 2:
                blks = []
                for idx, it in enumerate(bat, 1):
                    m = it.get("mem") or {}
                    wset = set(match_opts(it["raw_opts"], m.get("wrong") or []))
                    it["_wset"] = wset
                    if not it["is_multi"] and wset and len(wset) < len(it["raw_opts"]):
                        shown_opts = [f"{i+1}. {l}" for i, l in enumerate(it["raw_opts"]) if i not in wset]
                    else:
                        shown_opts = it["opts"]
                    hs = []
                    if m.get("rightanswer"): hs.append(f"Hint: {m['rightanswer']}")
                    if it["is_multi"] and m.get("wrong"): hs.append(f"WRONG (DO NOT PICK): {'; '.join(m['wrong'])}")
                    hl = ("\n" + "\n".join(hs)) if hs else ""
                    blks.append(f"Q{idx} [{'MULTI arr' if it['is_multi'] else 'SINGLE num'}]: {it['qtext']}{hl}\n" + "\n".join(shown_opts))
                pr = "Answer EVERY question accurately. Use the EXACT printed option number. Watch NOT/EXCEPT/FALSE/Python. Reply ONLY valid JSON like {\"Q1\":2,\"Q2\":[1,3]}.\n\n" + "\n\n".join(blks)
                log(f"⚡ {tag} {len(bat)} ጥያቄ በ1 AI ጥሪ...")
                ans = ask_ai(ai_sess, acc_id, kstate, pr, tp)
                if not ans: return None
                parsed = None
                try:
                    jm = re.search(r"\{[\s\S]*\}", ans)
                    if jm: parsed = json.loads(jm.group(0))
                except Exception: pass
                if isinstance(parsed, dict) and len(parsed) >= len(bat):
                    for idx, it in enumerate(bat, 1):
                        raw_n = [int(n)-1 for n in re.findall(r"\d+", str(parsed.get(f"Q{idx}", parsed.get(str(idx), 1))))] or [0]
                        vn = _safe_valid_indices(it, raw_n, it.get("_wset") or set())
                        ct = [it["raw_opts"][p] for p in vn]
                        res[it["q_key"]] = {"indices": vn, "texts": ct}
                        with cache_lock: provisional_qcache[it["q_key"]] = ct
                    continue
            for it in bat:
                if not is_acc_alive(acc_id): return None
                m = it.get("mem") or {}
                wset = set(match_opts(it["raw_opts"], m.get("wrong") or []))
                if not it["is_multi"] and wset and len(wset) < len(it["raw_opts"]):
                    shown_opts = [f"{i+1}. {l}" for i, l in enumerate(it["raw_opts"]) if i not in wset]
                else:
                    shown_opts = it["opts"]
                hs = []
                if m.get("rightanswer"): hs.append(f"Hint: {m['rightanswer']}")
                if it["is_multi"] and m.get("wrong"): hs.append(f"WRONG (DO NOT PICK): {'; '.join(m['wrong'])}")
                hl = ("\n" + "\n".join(hs)) if hs else ""
                ans = ask_ai(ai_sess, acc_id, kstate, f"Pick exact printed option number{'(s)' if it['is_multi'] else ''}.{hl}\nReply ONLY number(s).\nQ: {it['qtext']}\n" + "\n".join(shown_opts), tp)
                if not ans: return None
                raw_n = [int(n)-1 for n in re.findall(r"\d+", ans)] or [0]
                vn = _safe_valid_indices(it, raw_n, wset)
                ct = [it["raw_opts"][p] for p in vn]
                res[it["q_key"]] = {"indices": vn, "texts": ct}
                with cache_lock: provisional_qcache[it["q_key"]] = ct
    finally:
        if my_ev:
            with inflight_lock:
                for qk, ev in my_ev.items():
                    ev.set()
                    if inflight_questions.get(qk) is ev: del inflight_questions[qk]
    fb = []
    for it, ev in waited:
        ev.wait(15)
        m = get_mem(it["q_key"], qmem)
        sv = m["correct"] or ([m["rightanswer"]] if m["rightanswer"] else []) or m["provisional"]
        pk = match_opts(it["raw_opts"], sv) if sv else []
        if pk:
            wset = set(match_opts(it["raw_opts"], m.get("wrong") or []))
            if not it["is_multi"]: pk = _safe_valid_indices(it, pk, wset)
            res[it["q_key"]] = {"indices": pk, "texts": [it["raw_opts"][p] for p in pk]}
        else: fb.append(it)
    if fb and is_acc_alive(acc_id):
        ex = batch_ai(ai_sess, acc_id, fb, tag, qmem, True)
        if ex is None: return None
        res.update(ex)
    return res

def build_post(ai_sess, acc_id, bundles, tag, qmem, retry=False):
    mc, mat, txt, hid, slots, act = [], [], [], {}, [], ""
    for b in bundles:
        if not b: continue
        if not act and b["action"]: act = b["action"]
        hid.update(b["hidden"])
        for sl in b["slots"]:
            if sl not in slots: slots.append(sl)
        mc.extend(b["mc"]); mat.extend(b["match"]); txt.extend(b["text"])
    pd, need, hits = dict(hid), [], 0
    for it in mc:
        m = get_mem(it["q_key"], qmem)
        wset = set(match_opts(it["raw_opts"], m.get("wrong") or []))
        pk = None
        if m["correct"]:
            pk = match_opts(it["raw_opts"], m["correct"]) or None
        if not pk and m["rightanswer"] and not it["is_multi"]:
            cand = match_opts(it["raw_opts"], [m["rightanswer"]]) or []
            pk = _safe_valid_indices(it, cand, wset) if cand else None
        if not pk and not retry and m["provisional"] and not m["wrong"]:
            pk = match_opts(it["raw_opts"], m["provisional"]) or None
        if not pk and not it["is_multi"] and wset and len(wset) == len(it["raw_opts"]) - 1:
            pk = [i for i in range(len(it["raw_opts"])) if i not in wset]
        if pk:
            hits += 1
            for p in (pk if it["is_multi"] else [pk[0]]):
                if it["inp_specs"][p]["name"]: pd[it["inp_specs"][p]["name"]] = it["inp_specs"][p]["value"]
        else:
            it["mem"] = m; need.append(it)
    if hits and not need: log(f"🧠 {tag} {hits} ጥያቄ ከCache/Elimination በ0s!")
    if need:
        uniq, sq = [], set()
        for it in need:
            if it["q_key"] not in sq: sq.add(it["q_key"]); uniq.append(it)
        sv = batch_ai(ai_sess, acc_id, uniq, tag, qmem, retry)
        if sv is None: return None, None, None
        for it in need:
            wset = set(match_opts(it["raw_opts"], (it.get("mem") or {}).get("wrong") or []))
            pl = sv.get(it["q_key"], {"indices": [0], "texts": []})
            cand = match_opts(it["raw_opts"], pl.get("texts") or []) or [p for p in (pl.get("indices") or [0]) if 0 <= p < len(it["inp_specs"])] or [0]
            pk = _safe_valid_indices(it, cand, wset)
            for p in (pk if it["is_multi"] else [pk[0]]):
                if it["inp_specs"][p]["name"]: pd[it["inp_specs"][p]["name"]] = it["inp_specs"][p]["value"]
    for mt in mat:
        if not is_acc_alive(acc_id): return None, None, None
        ans = ask_ai(ai_sess, acc_id, kstate, f"Match correct option number ONLY.\nContext: {mt['qtext']}\nItem: {mt['row_txt']}\n" + "\n".join(f"{i+1}. {l}" for i, (_, l) in enumerate(mt["opts"])))
        if not ans: return None, None, None
        mm = re.search(r"\d+", ans); pk = int(mm.group())-1 if mm else 0
        if 0 <= pk < len(mt["opts"]): pd[mt["name"]] = mt["opts"][pk][0]
    for ti in txt:
        if not is_acc_alive(acc_id): return None, None, None
        ans = ask_ai(ai_sess, acc_id, kstate, f"Concise exact answer:\n{ti['qtext']}")
        if not ans: return None, None, None
        pd[ti["name"]] = ans.strip()[:300]
    return act, pd, slots

def one_post_finish(s, ai_sess, acc_id, resp, tag, qmem, retry=False):
    sp = make_soup(resp.text)
    exp = len(sp.select(".qn_buttons .qnbutton"))
    seen, urls = {resp.url.split("#")[0]}, []
    for a in sp.select(".qn_buttons a.qnbutton[href*='attempt.php'], #mod_quiz_navblock a[href*='attempt.php'], .othernav a[href*='attempt.php']"):
        h = a.get("href")
        if h and "summary.php" not in h:
            fu = urljoin(resp.url, h).split("#")[0]
            if "attempt.php" in fu and fu not in seen: seen.add(fu); urls.append(fu)
    fb = page_bundle(sp, resp.url); del sp
    if not fb: return None
    bds = [fb]
    if urls:
        def _fb(u):
            if not is_acc_alive(acc_id): return None
            try:
                pr = q_get(s, u, acc_id, 28, retries=3)
                return page_bundle(make_soup(pr.text), pr.url) if "attempt.php" in pr.url else None
            except Exception: return None
        with ThreadPoolExecutor(max_workers=6) as ex: bds.extend([b for b in ex.map(_fb, urls[:60]) if b])
    sls = list(dict.fromkeys(sl for b in bds for sl in b["slots"]))
    if not sls or (exp > 0 and len(sls) < exp): return None
    act, pd, cslots = build_post(ai_sess, acc_id, bds, tag, qmem, retry)
    if pd is None: return "ABORT"
    pd.update({"slots": ",".join(cslots), "thispage": "0", "nextpage": "-1", "timeup": "0", "finishattempt": "1"})
    sr = q_post(s, act, acc_id, data=pd, to=42, retries=3)
    if sr and "summary.php" in sr.url:
        sf = make_soup(sr.text).find("form", action=re.compile(r"processattempt\.php"))
        if sf:
            sd = form_data(sf, False); sd["finishattempt"] = "1"
            sr = q_post(s, urljoin(sr.url, sf["action"]), acc_id, data=sd, to=38, retries=3)
    return sr if (sr and ("review.php" in sr.url or "view.php" in sr.url)) else None

def solve_quiz(s, ai_sess, acc_id, label_u, href, title, clbl, qmem, force_retry=False, blocking=False):
    tag = f"[{label_u[:10]}|{clbl[:10]}]"
    qr = q_get(s, href, acc_id, 30, tag=label_u[:8], retries=3)
    qsp = make_soup(qr.text)
    if "not available unless" in qr.text.lower() or "currently hidden" in qr.text.lower():
        np = locked_prereqs_of(qsp)
        log(f"🔒 {tag} '{title[:26]}' ተቆልፏል: {', '.join(np)}")
        return False, None, np
    pas, gi, pct = quiz_status(qr.text)
    if gi == "no_attempts_left": return True, pct or 0.0, []
    if pct is not None and pct >= 99.5: return True, pct, []
    if pas is True and not force_retry: return True, pct or 85.0, []
    if pct is not None and pct < 99.5: learn_from_view(s, qr.text, qr.url, qmem, acc_id)
    cont = qsp.find("a", href=re.compile(r"attempt\.php"))
    if cont: ar = q_get(s, urljoin(qr.url, cont["href"]), acc_id, 30, retries=3)
    else:
        fm = qsp.find("form", action=re.compile(r"startattempt\.php"))
        if not fm: return True, pct or 0.0, locked_prereqs_of(qsp)
        ar = q_post(s, urljoin(qr.url, fm["action"]), acc_id, data=form_data(fm, True), to=35, retries=3)
    if ar and "startattempt.php" in ar.url:
        pf = make_soup(ar.text).find("form", action=re.compile(r"startattempt\.php"))
        if pf:
            pd = form_data(pf, True); pd["preflightcheck"] = "1"
            ar = q_post(s, urljoin(ar.url, pf["action"]), acc_id, data=pd, to=35, retries=3)
    if not ar or ("attempt.php" not in ar.url and "summary.php" not in ar.url): return False, pct or 0.0, []

    rev = None
    if "attempt.php" in ar.url and is_acc_alive(acc_id):
        tr = one_post_finish(s, ai_sess, acc_id, ar, tag, qmem, force_retry)
        if tr == "ABORT": return False, 0.0, []
        if tr is not None: rev = tr

    if rev is None and is_acc_alive(acc_id):
        for _ in range(100):
            if not is_acc_alive(acc_id) or not ar or "attempt.php" not in ar.url: break
            asp = make_soup(ar.text); bd = page_bundle(asp, ar.url); nv = "Next page"
            af = asp.find("form", id="responseform")
            if af:
                for i in af.find_all(["input", "button"]):
                    if i.get("name") == "next" and (i.get("type") or "").lower() == "submit": nv = i.get("value") or i.get_text(strip=True) or "Next page"
            if not bd: break
            act, pd, sls = build_post(ai_sess, acc_id, [bd], tag, qmem, force_retry)
            if pd is None: return False, 0.0, []
            pd["slots"] = ",".join(sls); pd["next"] = nv
            ar = q_post(s, act, acc_id, data=pd, to=36, retries=3)
        if ar and "summary.php" in ar.url and is_acc_alive(acc_id):
            sf = make_soup(ar.text).find("form", action=re.compile(r"processattempt\.php"))
            if sf:
                sd = form_data(sf, False); sd["finishattempt"] = "1"
                rev = q_post(s, urljoin(ar.url, sf["action"]), acc_id, data=sd, to=36, retries=3)
    if not is_acc_alive(acc_id): return False, 0.0, []

    pa, ia, pcta = None, "", None
    if rev is not None and "review.php" in rev.url:
        learn_review(rev.text, qmem); pcta = review_pct(rev.text)
        if pcta is not None: ia, pa = f"{pcta:.0f}%", (pcta >= 80.0)
    if pa is None:
        cr = q_get(s, href, acc_id, 30, retries=2); pa, ia, pcta = quiz_status(cr.text)
        if pa is not True or (blocking and (pcta or 0.0) < 99.5): learn_from_view(s, cr.text, cr.url, qmem, acc_id)
    if pa is True and (not blocking or (pcta is not None and pcta >= 99.5)):
        log(f"⚡✅ {tag} '{title[:26]}' ({ia})!")
        return True, (pcta or 90.0), []
    if not blocking and ia != "failed_badge" and pcta is not None and pcta >= 70.0:
        log(f"✅ {tag} '{title[:26]}' ({ia})!")
        return True, pcta, []
    log(f"🔁 {tag} '{title[:26]}' ({ia}) — የተሳሳተውን አውጥቶ ዳግም...")
    return False, pcta or 0.0, []

def parse_section_html(html, base_url, sesskey_fallback=""):
    sp = make_soup(html)
    sk = extract_sesskey(html) or sesskey_fallback
    found_name = parse_name_from_html(html, soup=sp)
    lp = locked_prereqs_of(sp)
    notes, sn, fbs, qm, certs, cmids, seen_cmids = [], set(), [], {}, [], [], set()
    root = sp.select_one("#region-main") or sp
    for act in root.select("li.activity, .activity-item"):
        btn = act.select_one("button[data-action='toggle-manual-completion']")
        if btn and sk and "undo" not in (btn.get("data-toggletype") or "").lower():
            cmid = btn.get("data-cmid")
            if cmid and cmid not in seen_cmids: seen_cmids.add(cmid); cmids.append(cmid)
        lk = act.select_one("a.aalink, .activityname a, .activityinstance a, a[href*='/mod/']")
        if not lk or not lk.get("href"): continue
        h = urljoin(base_url, lk["href"]).split("#")[0]
        if "/mod/" not in h: continue
        t, df = clean_title(lk)[:65], is_done(act)
        sec = act.find_parent(["li", "div"], class_=re.compile(r"section"))
        sec_h = sec.select_one("h2, h3, .sectionname") if sec else None
        st = sec_h.get_text(" ", strip=True) if sec_h else ""
        if is_cert_act(act, h, t, st):
            if h not in certs: certs.append(h)
        elif "/mod/quiz/view.php" in h:
            if h not in qm: qm[h] = {"title": t, "done": df}
        elif "/mod/feedback/" in h and not df: fbs.append((h, t))
        elif "/mod/" in h and not df and h not in sn and not any(k in h for k in SKIP_NOTE_KEYS):
            sn.add(h); notes.append((h, t))
    for a in sp.select("a[href*='/mod/quiz/view.php'], a[href*='customcert'], a[href*='simplecertificate'], a[href*='coursecertificate'], a[href*='mod/certificate'], a[href*='tool/certificate']"):
        h = urljoin(base_url, a["href"]).split("#")[0]
        if "/mod/quiz/view.php" in h and h not in qm: qm[h] = {"title": clean_title(a)[:65], "done": False}
        elif is_cert_url(h) and h not in certs: certs.append(h)
    return {"sesskey": sk, "found_name": found_name, "lp": lp, "notes": notes, "fbs": fbs, "qm": qm, "certs": certs, "cmids": cmids}

def discover_course_sections(s, curl, acc_id):
    r = q_get(s, curl, acc_id, 35, retries=3)
    sp = make_soup(r.text)
    sk = extract_sesskey(r.text)
    h1 = sp.find("h1")
    ctitle = h1.get_text(" ", strip=True)[:34] if (h1 and h1.get_text(strip=True)) else ""
    found_name = parse_name_from_html(r.text, soup=sp)
    cm = RE_ID_PARAM.search(curl)
    cid = cm.group(1) if cm else ""
    sections, seen = [], set()
    def _add_sec(url, lbl, order):
        u = (url or "").split("#")[0]
        if not u or u in seen: return
        seen.add(u)
        sections.append({"url": u, "label": (lbl or f"Section {order}")[:36], "order": order})

    direct_certs, direct_quizzes = [], []
    if cid and sk:
        cst = fetch_course_state_ajax(s, cid, sk, acc_id)
        if isinstance(cst, dict):
            for sec in (cst.get("section") or []):
                try: snum = int(sec.get("number") or 0)
                except Exception: snum = 0
                if snum <= 0: continue
                _add_sec(urljoin(curl, sec.get("sectionurl") or f"https://digitalamhara.et/dl/course/view.php?id={cid}&section={snum}"), sec.get("title") or f"Section {snum}", snum)
            for mod in (cst.get("cm") or []):
                mu = mod.get("url")
                if not mu: continue
                mu = urljoin(curl, mu).split("#")[0]
                mtype = (mod.get("module") or "").lower()
                if mtype in ("customcert", "certificate", "simplecertificate", "coursecertificate") or is_cert_url(mu):
                    if mu not in direct_certs: direct_certs.append(mu)
                elif mtype == "quiz" and "/mod/quiz/view.php" in mu:
                    direct_quizzes.append((mu, (mod.get("name") or "Quiz")[:65]))

    for a in sp.find_all("a", href=True):
        h = urljoin(curl, a["href"]).split("#")[0]
        if h in seen: continue
        if cid and f"/course/view.php?id={cid}" in h:
            sm = RE_SECTION_NUM.search(h)
            if sm and int(sm.group(1)) > 0: _add_sec(h, clean_title(a), int(sm.group(1)))
        elif RE_SECTION_PHP.search(h):
            lbl = clean_title(a)
            if lbl and not any(x["url"] == h for x in sections): _add_sec(h, lbl, len(sections) + 1)

    for a in sp.select("a[href*='customcert'], a[href*='simplecertificate'], a[href*='coursecertificate'], a[href*='mod/certificate'], a[href*='tool/certificate']"):
        h = urljoin(curl, a["href"]).split("#")[0]
        if is_cert_url(h) and h not in direct_certs: direct_certs.append(h)

    has_cert_sec = any(re.search(r"certif|ሰርተፍኬት", x["label"], re.I) for x in sections)
    has_final_sec = any(re.search(r"final|assessment", x["label"], re.I) for x in sections)
    if cid and sections and (not has_cert_sec or not has_final_sec):
        max_num = max((x["order"] for x in sections if x["order"] < 900), default=len(sections))
        if all(f"/course/view.php?id={cid}&section=" in x["url"] for x in sections[:3]):
            probe_urls = [f"https://digitalamhara.et/dl/course/view.php?id={cid}&section={k}" for k in range(max_num + 1, max_num + 4)]
            def _probe(pu):
                try:
                    k = int(pu.split("=")[-1])
                    pr = q_get(s, pu, acc_id, 25, retries=1)
                    if pr.status_code != 200 or not re.search(rf"[?&]section={k}\b", pr.url): return None
                    psp = make_soup(pr.text); root_p = psp.select_one("#region-main") or psp
                    if not root_p.select("li.activity, .activity-item, .availabilityinfo, a[href*='/mod/quiz/'], a[href*='cert']"): return None
                    sh = root_p.select_one("h2.sectionname, h3.sectionname, .sectionname, h2, h1")
                    sl = clean_title(sh)[:36] if sh else f"Section {k}"
                    if sl and ctitle and norm_name(sl) == norm_name(ctitle): return None
                    return (pu, sl, k)
                except Exception: return None
            with ThreadPoolExecutor(max_workers=3) as pex:
                for res in pex.map(_probe, probe_urls):
                    if res: _add_sec(res[0], res[1], res[2])

    if sections:
        sections.sort(key=lambda x: x["order"])
        return {"title": ctitle, "sesskey": sk, "found_name": found_name, "overview_html": r.text, "inline_html": None, "direct_certs": direct_certs, "direct_quizzes": direct_quizzes, "sections": sections}
    return {"title": ctitle, "sesskey": sk, "found_name": found_name, "overview_html": r.text, "inline_html": r.text, "direct_certs": direct_certs, "direct_quizzes": direct_quizzes, "sections": [{"url": curl, "label": ctitle or "Course", "order": 1}]}

def solve_locks_in_course(s, ai_sess, acc_id, user, full_name_ref, curl, clbl, qc, tag_prefix="🔒"):
    def _su(): return full_name_ref[0] or user.split("@")[0]
    with ThreadPoolExecutor(max_workers=2) as ex:
        fg = ex.submit(fetch_grades, s, curl, acc_id)
        fo = ex.submit(discover_course_sections, s, curl, acc_id)
        ov = fo.result()
        gmap, gq = fg.result()

    if ov.get("title"): clbl = ov["title"]
    if not full_name_ref[0] and ov.get("found_name"):
        full_name_ref[0] = ov["found_name"]
        upd_acc(acc_id, full_name=full_name_ref[0])

    sections, sesskey = ov["sections"], ov["sesskey"]
    qmems, tries_m, elp = {}, {}, []
    initial_locks = None

    for round_i in range(55):
        if not is_acc_alive(acc_id): break
        all_lps, slp_seen, all_qm = [], set(), {}
        def _load_sec(sec):
            if round_i == 0 and ov.get("inline_html") and sec["url"] == curl:
                return (sec, ov["inline_html"])
            return (sec, q_get(s, sec["url"], acc_id, 30, retries=3).text)

        if len(sections) == 1:
            sec_pairs = [_load_sec(sections[0])]
        else:
            with ThreadPoolExecutor(max_workers=3) as ex:
                sec_pairs = list(ex.map(_load_sec, sections))

        for sec, shtml in sec_pairs:
            sn = parse_section_html(shtml, sec["url"], sesskey)
            if sn["sesskey"]: sesskey = sn["sesskey"]
            if not full_name_ref[0] and sn.get("found_name"):
                full_name_ref[0] = sn["found_name"]
                upd_acc(acc_id, full_name=full_name_ref[0])
            for p in sn["lp"]:
                pn = norm_name(p)
                if pn and pn not in slp_seen: slp_seen.add(pn); all_lps.append(p)
            for qh, qi in sn["qm"].items():
                if qh not in all_qm: all_qm[qh] = qi

        for gh, gt, _ in gq:
            if gh not in all_qm: all_qm[gh] = {"title": gt, "done": False}
        for u, t in (ov.get("direct_quizzes") or []):
            if u not in all_qm: all_qm[u] = {"title": t, "done": False}
        for p in elp:
            pn = norm_name(p)
            if pn and pn not in slp_seen: slp_seen.add(pn); all_lps.append(p)

        if initial_locks is None:
            initial_locks = len(all_lps)
            upd_acc(acc_id, locks=initial_locks)
            log(f"{tag_prefix} [{_su()[:10]}|{clbl[:14]}] {initial_locks} ቁልፍ ተገኘ ({len(all_qm)} Quiz)")
        else:
            upd_acc(acc_id, locks=len(all_lps))

        if not all_lps:
            log(f"✅🔓 [{_su()[:10]}|{clbl[:14]}] 0 ቁልፍ ቀረ — ሁሉም ተከፍተዋል!")
            return initial_locks, 0, []

        targets = []
        for qh, qi in all_qm.items():
            if any(names_match(qi["title"], p) for p in all_lps):
                if (gmap.get(qh) or 0.0) >= 99.5:
                    continue
                tr = tries_m.get(qh, 0)
                if tr < 8:
                    targets.append((qh, qi["title"], tr))

        if not targets:
            for qh, qi in all_qm.items():
                pp = gmap.get(qh)
                tr = tries_m.get(qh, 0)
                if tr < 5 and (pp is None or pp < 99.5):
                    targets.append((qh, qi["title"], tr))

        if not targets:
            log(f"⚠️ [{_su()[:10]}|{clbl[:14]}] ቀሪ {len(all_lps)} ቁልፍ አልተከፈተም: {', '.join(all_lps[:3])}")
            return initial_locks, len(all_lps), all_lps

        targets.sort(key=lambda x: x[2])
        progress_made = False
        for qh, qt, _ in targets:
            if not is_acc_alive(acc_id): break
            tr = tries_m.get(qh, 0)
            if tr >= 8: continue
            tries_m[qh] = tr + 1
            upd_acc(acc_id, step=f"🔓 {qt[:26]} ({tr+1}/8)")
            log(f"🔓 [{_su()[:10]}|{clbl[:10]}] '{qt[:28]}' ({tr+1}/8)")
            try:
                ok, npct, dp = solve_quiz(
                    s, ai_sess, acc_id, _su(), qh, qt, clbl[:10],
                    qmems.setdefault(qh, {}), force_retry=True, blocking=True
                )
            except Exception as qe:
                log(f"⚠️ [{_su()[:10]}] '{qt[:18]}' ስህተት: {str(qe)[:35]}")
                tries_m[qh] = tr; sleep_acc(acc_id, 2.0); continue
            if not is_acc_alive(acc_id): break
            if npct is not None: gmap[qh] = max(gmap.get(qh, 0.0), npct)
            if dp:
                for x in dp:
                    if x not in elp: elp.append(x)
                tries_m[qh] = max(0, tr)
                continue
            if ok:
                prev_ok = (npct or 0.0)
                if prev_ok >= 99.5 or gmap.get(qh, 0.0) >= 99.5:
                    progress_made = True
                qc["n"] += 1
                upd_acc(acc_id, quizzes=qc["n"])
                break
            else:
                progress_made = True

        if not progress_made and round_i >= 2:
            log(f"⚠️ [{_su()[:10]}|{clbl[:14]}] ቀሪ ቁልፍ: {', '.join(all_lps[:3])}")
            return initial_locks, len(all_lps), all_lps

    return initial_locks or 0, len(all_lps) if 'all_lps' in locals() else 0, all_lps if 'all_lps' in locals() else []

def process_course(s, ai_sess, acc_id, user, full_name_ref, course_info, cnum, tot, qc):
    curl = course_info["url"]
    clbl = course_info.get("name") or f"Course {cnum}"
    def _su(): return full_name_ref[0] or user.split("@")[0]

    t_c = time.time()
    upd_acc(acc_id, step=f"C{cnum}/{tot} ({clbl[:18]}) እየተከፈተ...")
    quiz_active = threading.Event()

    with ThreadPoolExecutor(max_workers=2) as pre_ex:
        f_grades = pre_ex.submit(fetch_grades, s, curl, acc_id)
        f_ov = pre_ex.submit(discover_course_sections, s, curl, acc_id)
        ov = f_ov.result()
        gmap, gq = f_grades.result()

    if ov.get("title"): clbl = ov["title"]
    if not full_name_ref[0] and ov.get("found_name"):
        full_name_ref[0] = ov["found_name"]
        upd_acc(acc_id, full_name=full_name_ref[0])

    sections, sesskey = ov["sections"], ov["sesskey"]
    direct_certs = list(ov.get("direct_certs") or [])
    log(f"📚 [{_su()[:10]}|C{cnum}/{tot}] {clbl[:24]} ({len(sections)} ሞጁሎች • {int(time.time()-t_c)}s)")

    got_cert = False
    ov_sn = parse_section_html(ov.get("overview_html") or "", curl, sesskey) if ov.get("overview_html") else None
    has_ov_locks = bool(ov_sn and ov_sn["lp"])
    for ci, cu in enumerate(direct_certs):
        if claim_cert(s, acc_id, user, full_name_ref[0], clbl if ci == 0 else f"{clbl}_{ci+1}", cu, True):
            got_cert = True
    if got_cert and course_info.get("progress") == 100 and not has_ov_locks:
        log(f"⚡🎓 [{_su()[:10]}|C{cnum}] ቀድሞ 100% አልቋል — PDF ወርዶ አለፈ!")
        save_state(); return

    nst, nlk = {"d": 0, "t": 0}, threading.Lock()
    qnotes, vnotes, fnotes, qcmids, nths, last_ui_ts = set(), set(), [], set(), [], [0.0]

    def launch_notes(nlst, cmid_lst, sk_now, mlbl):
        if not nlst and not cmid_lst: return
        if nlst:
            with nlk: nst["t"] += len(nlst); dn, tt = nst["d"], nst["t"]
            upd_acc(acc_id, notes=f"{dn}/{tt}")
        def _bg():
            def _do_cmid(cmid):
                if is_acc_alive(acc_id):
                    while quiz_active.is_set() and is_acc_alive(acc_id): time.sleep(0.12)
                    mark_manual_done_cmid(s, cmid, sk_now, acc_id)
            def _do_note(it):
                if not is_acc_alive(acc_id): return
                ok = view_note_fast(s, it[0], acc_id, quiz_active=quiz_active)
                with nlk:
                    if ok: vnotes.add(it[0]); nst["d"] += 1
                    else: fnotes.append(it)
                    d_, t_ = nst["d"], nst["t"]
                now = time.time()
                if d_ == t_ or d_ % 5 == 0 or (now - last_ui_ts[0] >= 1.5):
                    last_ui_ts[0] = now; upd_acc(acc_id, notes=f"{d_}/{t_}")
                    if d_ == t_ or d_ % 30 == 0: log(f"📖 [{_su()[:10]}|C{cnum}] ኖት: {d_}/{t_} ✓")
            with ThreadPoolExecutor(max_workers=6) as ex:
                for f in [ex.submit(_do_cmid, c) for c in cmid_lst] + [ex.submit(_do_note, it) for it in nlst]:
                    try: f.result()
                    except Exception: pass
        th = threading.Thread(target=_bg, daemon=True); th.start(); nths.append(th)

    passed, tries_m, qmems, vfb, elp, all_locks, all_certs = set(), {}, {}, set(), [], {}, list(direct_certs)
    if ov_sn:
        for cu in ov_sn["certs"]:
            if cu not in all_certs: all_certs.append(cu)

    pref_ex, pref_futs = ThreadPoolExecutor(max_workers=1), {}
    def _fetch_sec_html(url): return q_get(s, url, acc_id, 30, retries=3).text

    for s_idx, sec in enumerate(sections):
        if not is_acc_alive(acc_id): break
        surl, slbl = sec["url"], sec["label"]
        if s_idx + 1 < len(sections):
            nxt_u = sections[s_idx + 1]["url"]
            if nxt_u not in pref_futs: pref_futs[nxt_u] = pref_ex.submit(_fetch_sec_html, nxt_u)

        max_loops = 65 if len(sections) == 1 else 22
        notes_waited_once = False
        for loop_i in range(max_loops):
            if not is_acc_alive(acc_id): break
            try:
                if loop_i == 0 and ov.get("inline_html") and surl == curl: shtml = ov["inline_html"]
                elif loop_i == 0 and surl in pref_futs: shtml = pref_futs.pop(surl).result()
                else:
                    quiz_active.set()
                    try: shtml = _fetch_sec_html(surl)
                    finally: quiz_active.clear()
            except Exception as se:
                log(f"⚠️ [{_su()[:10]}|{slbl[:12]}] ዘገየ ({str(se)[:30]}) — retry...")
                sleep_acc(acc_id, 2.0); continue

            sn = parse_section_html(shtml, surl, sesskey)
            if sn["sesskey"]: sesskey = sn["sesskey"]
            if not full_name_ref[0] and sn.get("found_name"):
                full_name_ref[0] = sn["found_name"]
                upd_acc(acc_id, full_name=full_name_ref[0])
            for cu in sn["certs"]:
                if cu not in all_certs: all_certs.append(cu)

            lps = list(sn["lp"]); slp = {norm_name(p) for p in lps}
            for p in elp:
                if norm_name(p) not in slp: slp.add(norm_name(p)); lps.append(p)
            all_locks[s_idx] = sn["lp"]
            upd_acc(acc_id, locks=sum(len(v) for v in all_locks.values()))

            nn = [(u, t) for (u, t) in sn["notes"] if u not in qnotes]
            nc = [c for c in sn["cmids"] if c not in qcmids]
            if nn or nc:
                for u, _ in nn: qnotes.add(u)
                for c in nc: qcmids.add(c)
                launch_notes(nn, nc, sesskey, slbl)

            for fu, _ in sn["fbs"]:
                if is_acc_alive(acc_id) and fu not in vfb:
                    quiz_active.set()
                    try: do_feedback(s, fu, acc_id)
                    finally: quiz_active.clear()
                    vfb.add(fu)

            qm = sn["qm"]
            if len(sections) == 1:
                for gh, gt, _ in gq:
                    if gh not in qm: qm[gh] = {"title": gt, "done": False}
            blk, nor = [], []
            for qh, qi in qm.items():
                ib = any(names_match(qi["title"], p) for p in lps)
                if ib and qh in passed and tries_m.get(qh, 0) < 8: passed.discard(qh)
                (blk if ib else nor).append((qh, qi["title"], qi["done"], ib))

            q_ran, blk_solved = False, False
            for qh, qt, qd, ib in (blk + nor):
                if not is_acc_alive(acc_id): break
                if qh in passed and not ib: continue
                pp = gmap.get(qh)
                if not ib and ((pp is not None and pp >= 80.0) or qd): passed.add(qh); continue
                if ib and pp is not None and pp >= 99.5: passed.add(qh); continue
                mt = 8 if ib else 3
                tr = tries_m.get(qh, 0)
                if tr >= mt: passed.add(qh); continue
                tries_m[qh] = tr + 1
                upd_acc(acc_id, step=f"C{cnum}/{tot} • M{s_idx+1}/{len(sections)} • {'🔓 ' if ib else ''}{qt[:18]}")
                log(f"📝 [{_su()[:10]}|C{cnum} M{s_idx+1}] {'🔓 ' if ib else ''}{qt[:26]} ({tr+1}/{mt})")
                quiz_active.set()
                try:
                    ok, npct, dp = solve_quiz(s, ai_sess, acc_id, _su(), qh, qt, f"C{cnum}M{s_idx+1}", qmems.setdefault(qh, {}), (tr > 0) or (ib and (pp is None or pp < 99.5)), ib)
                except Exception as qe:
                    log(f"⚠️ [{_su()[:10]}] '{qt[:16]}' ተቋረጠ: {str(qe)[:32]}")
                    tries_m[qh] = tr; sleep_acc(acc_id, 2.0); continue
                finally: quiz_active.clear()
                if not is_acc_alive(acc_id): break
                if npct is not None: gmap[qh] = max(gmap.get(qh, 0.0), npct)
                if dp:
                    for x in dp:
                        if x not in elp: elp.append(x)
                    tries_m[qh] = tr; continue
                q_ran = True
                if ok:
                    passed.add(qh); qc["n"] += 1; upd_acc(acc_id, quizzes=qc["n"])
                    if ib: blk_solved = True; break
                elif ib: break

            if sn["certs"] and not got_cert and not sn["lp"]:
                quiz_active.set()
                try:
                    for ci, cu in enumerate(sn["certs"]):
                        if claim_cert(s, acc_id, user, full_name_ref[0], clbl if ci == 0 else f"{clbl}_{ci+1}", cu, True): got_cert = True
                finally: quiz_active.clear()

            if blk_solved or (q_ran and sn["lp"]): continue
            if not q_ran and not nn:
                if sn["lp"] and not notes_waited_once and any(th.is_alive() for th in nths) and is_acc_alive(acc_id):
                    notes_waited_once = True; quiz_active.clear()
                    upd_acc(acc_id, step=f"C{cnum}/{tot} • M{s_idx+1} ኖቶች እስኪያልቁ...")
                    for th in nths:
                        if th.is_alive(): th.join(180)
                    continue
                break

    pref_ex.shutdown(wait=False)
    quiz_active.clear()

    if is_acc_alive(acc_id):
        for th in nths:
            if th.is_alive():
                upd_acc(acc_id, step=f"C{cnum}/{tot} • ቀሪ ኖቶች እየተጨረሱ...")
                th.join(240)
        with nlk: rb = list(fnotes); fnotes.clear()
        if rb and is_acc_alive(acc_id):
            log(f"🔁 [{_su()[:10]}|C{cnum}] {len(rb)} ቀሪ ኖት ዳግም...")
            def _rt(it):
                if is_acc_alive(acc_id) and view_note_fast(s, it[0], acc_id):
                    with nlk: vnotes.add(it[0]); nst["d"] += 1; upd_acc(acc_id, notes=f"{nst['d']}/{nst['t']}")
            with ThreadPoolExecutor(max_workers=4) as ex: list(ex.map(_rt, rb))

        if sum(len(v) for v in all_locks.values()) > 0 and is_acc_alive(acc_id):
            upd_acc(acc_id, step=f"C{cnum}/{tot} • የመጨረሻ ቁልፍ ማረጋገጫ...")
            solve_locks_in_course(s, ai_sess, acc_id, user, full_name_ref, curl, clbl, qc, tag_prefix="🔒✅")

        if not got_cert:
            try:
                upd_acc(acc_id, step=f"C{cnum}/{tot} • ሰርተፍኬት ፍተሻ...")
                fresh_ov = discover_course_sections(s, curl, acc_id)
                for cu in (fresh_ov.get("direct_certs") or []):
                    if cu not in all_certs: all_certs.append(cu)
                for ci, cu in enumerate(all_certs):
                    if claim_cert(s, acc_id, user, full_name_ref[0], clbl if ci == 0 else f"{clbl}_{ci+1}", cu, False):
                        got_cert = True; break
                if not got_cert:
                    cand_secs = [sec for sec in fresh_ov["sections"] if re.search(r"certif|ሰርተፍኬት|final|assessment", sec["label"], re.I)] or fresh_ov["sections"][-2:]
                    for csec in cand_secs:
                        csn = parse_section_html(q_get(s, csec["url"], acc_id, 30, retries=2).text, csec["url"], sesskey)
                        for qh, qi in csn["qm"].items():
                            if qh not in passed and (gmap.get(qh) is None or gmap.get(qh, 0.0) < 80.0):
                                ok, npct, _ = solve_quiz(s, ai_sess, acc_id, _su(), qh, qi["title"], f"C{cnum}End", qmems.setdefault(qh, {}), False, True)
                                if ok: passed.add(qh); qc["n"] += 1; upd_acc(acc_id, quizzes=qc["n"])
                        if csn["lp"]: log(f"🔒 [{_su()[:10]}|C{cnum}] '{csec['label'][:16]}' ቁልፍ: {', '.join(csn['lp'][:2])}")
                        for ci, cu in enumerate(csn["certs"]):
                            if claim_cert(s, acc_id, user, full_name_ref[0], clbl if ci == 0 else f"{clbl}_{ci+1}", cu, False):
                                got_cert = True; break
                        if got_cert: break
            except Exception as e:
                log(f"⚠️ [{_su()[:10]}] ሰርተፍኬት ፍተሻ: {str(e)[:40]}")

    if got_cert: log(f"✅🎓 [{_su()[:10]}|C{cnum}] {clbl[:20]} PDF ወርዷል ({int(time.time()-t_c)}s)!")
    save_state(); gc.collect()

def run_account(acc_id, delay=0.0):
    if delay > 0: sleep_acc(acc_id, delay)
    with state_lock:
        acc = next((dict(a) for a in state["accounts"] if a["id"] == acc_id), None)
        manual_courses = state["courses"]
    if not acc or not is_acc_alive(acc_id):
        with active_lock: active_workers.discard(acc_id)
        return
    user, pw = acc["email"], acc["password"]
    su, t_start = user.split("@")[0], time.time()
    upd_acc(acc_id, status="running", step="Login...", error="", notes="0/0", quizzes=0, locks=0)
    full_name_ref = [acc.get("full_name") or ""]
    try:
        s, ai_s = make_session(32, False), make_session(8, True)
        ok, dash_html, err = moodle_login(s, acc_id, user, pw)
        if not ok:
            upd_acc(acc_id, status="error", step="", error=err or "Login አልተሳካም!")
            log(f"❌ [{user}] {err or 'Login አልተሳካም!'}"); return
        dsp = make_soup(dash_html) if dash_html else None
        fn_now = parse_name_from_html(dash_html, soup=dsp) if dash_html else ""
        if fn_now: full_name_ref[0] = fn_now
        shown = full_name_ref[0] or su
        upd_acc(acc_id, full_name=shown, step="My Courses (3ቱ)...")
        log(f"⚡ ገባ ({int(time.time()-t_start)}s): 👤 {shown} ({user})")
        cs = find_my_3_courses(s, manual_courses, extract_sesskey(dash_html), acc_id, initial_html=dash_html, soup=dsp)
        qc = {"n": 0}
        for i, cinfo in enumerate(cs, 1):
            if not is_acc_alive(acc_id): break
            process_course(s, ai_s, acc_id, user, full_name_ref, cinfo, i, len(cs), qc)
        if is_acc_alive(acc_id):
            if not full_name_ref[0]:
                res_n = fetch_name_bg(s, acc_id, user)
                if res_n: full_name_ref[0] = res_n
            check_my_certs(s, acc_id, user, full_name_ref[0])
            upd_acc(acc_id, status="done", step=f"✅ 3ቱ ኮርሶች አለቁ! ({int(time.time()-t_start)}s)", inc_cert=True)
            log(f"🎉🏆 [{full_name_ref[0] or su}] 3ቱ My Courses አለቁ! ({int(time.time()-t_start)}s)")
        else:
            with state_lock: still_there = any(a["id"] == acc_id for a in state["accounts"])
            if still_there: upd_acc(acc_id, status="paused" if state["paused"] else "error", step="ቆሟል")
    except Exception as e:
        if is_acc_alive(acc_id):
            log(f"❌ [{full_name_ref[0] or su}] ስህተት: {e}")
            upd_acc(acc_id, status="error", error=str(e)[:85])
    finally:
        with active_lock: active_workers.discard(acc_id)
        save_state(); kick_queue()

def run_lock_check_account(acc_id, delay=0.0):
    if delay > 0: sleep_acc(acc_id, delay)
    with state_lock:
        acc = next((dict(a) for a in state["lock_accounts"] if a["id"] == acc_id), None)
    if not acc or not is_acc_alive(acc_id):
        with active_lock: active_lock_workers.discard(acc_id)
        return
    user, pw = acc["email"], acc["password"]
    target = acc.get("target") or "c2"
    su, t_start = user.split("@")[0], time.time()
    upd_acc(acc_id, status="running", step="🔒 Login...", error="", quizzes=0, locks=0, init_locks=None)
    full_name_ref = [acc.get("full_name") or ""]
    try:
        s, ai_s = make_session(24, False), make_session(8, True)
        ok, dash_html, err = moodle_login(s, acc_id, user, pw)
        if not ok:
            upd_acc(acc_id, status="error", step="", error=err or "Login አልተሳካም!")
            log(f"❌ [LockCheck|{user}] {err or 'Login አልተሳካም!'}"); return
        dsp = make_soup(dash_html) if dash_html else None
        fn_now = parse_name_from_html(dash_html, soup=dsp) if dash_html else ""
        if fn_now: full_name_ref[0] = fn_now
        shown = full_name_ref[0] or su
        upd_acc(acc_id, full_name=shown, step="🔒 ቁልፍ እየተፈተሸ...")
        log(f"🔒⚡ ገባ: 👤 {shown} ({user}) — Target: {target.upper()}")

        id_map = {"c1": [2], "c2": [3], "c3": [4], "all": [2, 3, 4]}
        cids = id_map.get(target, [3])
        qc, tot_init, tot_rem, rem_names = {"n": 0}, 0, 0, []
        for idx, cid in enumerate(cids, 1):
            if not is_acc_alive(acc_id): break
            curl = f"https://digitalamhara.et/dl/course/view.php?id={cid}"
            clbl = {2: "Course 1", 3: "Course 2", 4: "Course 3"}.get(cid, f"Course {cid}")
            upd_acc(acc_id, step=f"🔒 {clbl} እየተፈተሸ ({idx}/{len(cids)})...")
            il, rl, rnames = solve_locks_in_course(s, ai_s, acc_id, user, full_name_ref, curl, clbl, qc, tag_prefix="🔒")
            tot_init += il; tot_rem += rl; rem_names.extend(rnames[:3])

        if is_acc_alive(acc_id):
            if not full_name_ref[0]:
                res_n = fetch_name_bg(s, acc_id, user)
                if res_n: full_name_ref[0] = res_n
            if tot_rem == 0:
                msg = f"✅ 0 ቁልፍ ቀረ! (ቀድሞ {tot_init} → አሁን 0 • {int(time.time()-t_start)}s)"
                upd_acc(acc_id, status="done", step=msg, init_locks=tot_init, locks=0)
                log(f"🎉🔓 [{full_name_ref[0] or su}] {msg}")
            else:
                msg = f"⚠️ ቀድሞ {tot_init} → አሁን {tot_rem} ቀሪ ({', '.join(rem_names[:2])})"
                upd_acc(acc_id, status="done", step=msg, init_locks=tot_init, locks=tot_rem)
                log(f"⚠️🔓 [{full_name_ref[0] or su}] {msg}")
        else:
            with state_lock: still_there = any(a["id"] == acc_id for a in state["lock_accounts"])
            if still_there: upd_acc(acc_id, status="paused" if state["lock_paused"] else "error", step="ቆሟል")
    except Exception as e:
        if is_acc_alive(acc_id):
            log(f"❌ [LockCheck|{full_name_ref[0] or su}] ስህተት: {e}")
            upd_acc(acc_id, status="error", error=str(e)[:85])
    finally:
        with active_lock: active_lock_workers.discard(acc_id)
        save_state(); kick_queue()

def kick_queue():
    launched = 0
    try:
        to_main, to_lock = [], []
        with state_lock:
            conc = max(1, min(10, int(state.get("concurrency") or 5)))
            with active_lock:
                if not state.get("paused"):
                    free = conc - len(active_workers)
                    if free > 0:
                        for a in state["accounts"]:
                            if free <= 0: break
                            if a["status"] == "queued" and not a.get("cancel") and a["id"] not in active_workers:
                                a["status"], a["step"] = "running", "እየተጀመረ..."
                                active_workers.add(a["id"]); to_main.append(a["id"]); free -= 1
                if not state.get("lock_paused"):
                    free_l = max(1, min(5, conc)) - len(active_lock_workers)
                    if free_l > 0:
                        for a in state["lock_accounts"]:
                            if free_l <= 0: break
                            if a["status"] == "queued" and not a.get("cancel") and a["id"] not in active_lock_workers:
                                a["status"], a["step"] = "running", "🔒 እየተጀመረ..."
                                active_lock_workers.add(a["id"]); to_lock.append(a["id"]); free_l -= 1
        for idx, aid in enumerate(to_main):
            threading.Thread(target=run_account, args=(aid, idx * 0.4), daemon=True).start(); launched += 1
        for idx, aid in enumerate(to_lock):
            threading.Thread(target=run_lock_check_account, args=(aid, idx * 0.5), daemon=True).start(); launched += 1
    except Exception as e:
        log(f"⚠️ Queue ስህተት: {e}")
    return launched

def queue_manager_loop():
    last_ping = 0
    while True:
        try:
            kick_queue()
            now = time.time()
            if now - last_ping > 180:
                last_ping = now
                b = state.get("base_url") or os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
                if b and b.startswith("http"):
                    try: requests.get(f"{b}/ping", timeout=8, verify=False)
                    except Exception: pass
        except Exception as e: log(f"⚠️ Manager: {e}")
        time.sleep(1.0)

def ensure_manager_running():
    global manager_thread, manager_pid
    pid = os.getpid()
    with manager_lock:
        if manager_pid != pid or manager_thread is None or not manager_thread.is_alive():
            manager_pid = pid
            manager_thread = threading.Thread(target=queue_manager_loop, daemon=True)
            manager_thread.start()
