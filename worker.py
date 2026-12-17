import os, gc, re, time, json, threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin
import requests
from core import (
    state, state_lock, cache_lock, inflight_lock, global_qcache, provisional_qcache, inflight_questions,
    make_soup, save_state, log, upd_acc, is_acc_alive, make_session, sleep_acc,
    q_get, q_post, moodle_login, parse_name_from_html, fetch_name_bg,
    clean_title, norm_name, names_match, is_cert_url, is_cert_act, extract_sesskey,
    form_data, ask_ai, find_courses, fetch_grades, mark_manual_done, do_feedback,
    view_note_guaranteed, claim_cert, check_my_certs, is_done, locked_prereqs_of,
    opt_label, learn_review, learn_from_view, match_opts, get_mem
)

kstate = {"rr": 0}
active_workers = set()
active_lock = threading.Lock()
manager_lock = threading.Lock()
manager_thread = None
manager_pid = None

def review_pct(html):
    sp = make_soup(html)
    tb = sp.select_one("table.quizreviewsummary")
    txt = tb.get_text(" ", strip=True) if tb else sp.get_text(" ", strip=True)[:3000]
    m = re.search(r"Grade[^%]*\((\d+(?:\.\d+)?)\s*%\)", txt, re.I)
    if m:
        return float(m.group(1))
    m2 = re.search(r"(?:Grade|Marks)\s+(\d+(?:\.\d+)?)\s*(?:/|out of)\s*(\d+(?:\.\d+)?)", txt, re.I)
    return (float(m2.group(1)) / float(m2.group(2))) * 100.0 if (m2 and float(m2.group(2)) > 0) else None

def quiz_status(html):
    sp = make_soup(html)
    cp = sp.select_one(".activity-information, .automatic-completion-conditions")
    ct = cp.get_text(" ", strip=True) if cp else ""
    if "No more attempts are allowed" in html:
        return True, "no_attempts_left", 100.0
    if "Failed:" in ct or "Failed: Receive a passing grade" in html:
        return False, "failed_badge", 0.0
    if "Done: Receive a passing grade" in ct or "Done: Receive a passing grade" in html:
        return True, "passed_badge", 100.0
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
                    if gm:
                        bp = max(bp, (float(gm.group(1)) / mt) * 100.0)
            if bp >= 0:
                return (bp >= 80.0), f"{bp:.0f}%", bp
    if "To do: Receive a passing grade" in ct or "To do: Receive a grade" in ct:
        return False, "todo_badge", 0.0
    return None, "no_grade_yet", None

def page_bundle(sp, base):
    fm = sp.find("form", id="responseform")
    if not fm:
        return None
    hid, slots, mc, mat, txt = {}, [], [], [], []
    for i in fm.find_all("input"):
        n, tp = i.get("name"), (i.get("type") or "").lower()
        if n and tp == "hidden":
            v = i.get("value", "")
            if n == "slots":
                for sl in re.findall(r"\d+", v):
                    if sl not in slots:
                        slots.append(sl)
            else:
                hid[n] = v
    for q in fm.select(".que"):
        qt = q.select_one(".qtext")
        if not qt:
            continue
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
            if not sel.get("name"):
                continue
            row = sel.find_parent("tr")
            rt = row.select_one(".text").get_text(" ", strip=True) if (row and row.select_one(".text")) else ""
            os_ = [(o.get("value"), o.get_text(strip=True)) for o in sel.find_all("option") if o.get("value") and o.get("value") != "0"]
            if os_:
                mat.append({"name": sel["name"], "qtext": qtxt, "row_txt": rt, "opts": os_})
        for ti in q.select(".answer input[type='text'], .answer textarea"):
            if ti.get("name"):
                txt.append({"name": ti["name"], "qtext": qtxt})
    return {"action": urljoin(base, fm.get("action") or ""), "hidden": hid, "slots": slots, "mc": mc, "match": mat, "text": txt}

def batch_ai(ai_sess, acc_id, items, tag, qmem, retry=False):
    res, to_ask, waited, my_ev = {}, [], [], {}
    if not retry:
        for it in items:
            qk, evw = it["q_key"], None
            with inflight_lock:
                if qk in inflight_questions:
                    evw = inflight_questions[qk]
                else:
                    ev = threading.Event()
                    inflight_questions[qk] = my_ev[qk] = ev
                    to_ask.append(it)
            if evw:
                waited.append((it, evw))
    else:
        to_ask = list(items)
    try:
        tp = 0.15 if retry else 0.0
        for s0 in range(0, len(to_ask), 16):
            if not is_acc_alive(acc_id):
                return None
            bat = to_ask[s0:s0+16]
            if len(bat) >= 2:
                blks = []
                for idx, it in enumerate(bat, 1):
                    m = it.get("mem") or {}
                    hs = []
                    if m.get("rightanswer"):
                        hs.append(f"Hint: {m['rightanswer']}")
                    if m.get("wrong"):
                        hs.append(f"WRONG (DO NOT PICK): {'; '.join(m['wrong'])}")
                    hl = ("\n" + "\n".join(hs)) if hs else ""
                    blks.append(f"Q{idx} [{'MULTIPLE JSON array' if it['is_multi'] else 'SINGLE number'}]: {it['qtext']}{hl}\n" + "\n".join(it["opts"]))
                pr = "Answer EVERY question accurately. Watch for NOT/EXCEPT/FALSE/Python details. Do NOT pick WRONG options. Reply ONLY valid JSON like {\"Q1\":2,\"Q2\":[1,3]}.\n\n" + "\n\n".join(blks)
                log(f"⚡ {tag} {len(bat)} ጥያቄዎች በ1 AI ጥሪ እየተመለሱ ነው...")
                ans = ask_ai(ai_sess, acc_id, kstate, pr, tp)
                if not ans:
                    return None
                parsed = None
                try:
                    jm = re.search(r"\{[\s\S]*\}", ans)
                    if jm:
                        parsed = json.loads(jm.group(0))
                except Exception:
                    pass
                if isinstance(parsed, dict) and len(parsed) >= len(bat):
                    for idx, it in enumerate(bat, 1):
                        nums = [int(n)-1 for n in re.findall(r"\d+", str(parsed.get(f"Q{idx}", parsed.get(str(idx), 1))))] or [0]
                        if not it["is_multi"]:
                            nums = [nums[0]]
                        vn = [p for p in nums if 0 <= p < len(it["raw_opts"])] or [0]
                        ct = [it["raw_opts"][p] for p in vn]
                        res[it["q_key"]] = {"indices": vn, "texts": ct}
                        with cache_lock:
                            provisional_qcache[it["q_key"]] = ct
                    continue
            for it in bat:
                if not is_acc_alive(acc_id):
                    return None
                m = it.get("mem") or {}
                hs = []
                if m.get("rightanswer"):
                    hs.append(f"Hint: {m['rightanswer']}")
                if m.get("wrong"):
                    hs.append(f"WRONG (DO NOT PICK): {'; '.join(m['wrong'])}")
                hl = ("\n" + "\n".join(hs)) if hs else ""
                ans = ask_ai(ai_sess, acc_id, kstate, f"Pick exact correct option number{'(s)' if it['is_multi'] else ''}. Watch for NOT/EXCEPT/Python.{hl}\nReply ONLY number(s).\nQ: {it['qtext']}\n" + "\n".join(it["opts"]), tp)
                if not ans:
                    return None
                nums = [int(n)-1 for n in re.findall(r"\d+", ans)] or [0]
                if not it["is_multi"]:
                    nums = [nums[0]]
                vn = [p for p in nums if 0 <= p < len(it["raw_opts"])] or [0]
                ct = [it["raw_opts"][p] for p in vn]
                res[it["q_key"]] = {"indices": vn, "texts": ct}
                with cache_lock:
                    provisional_qcache[it["q_key"]] = ct
    finally:
        if my_ev:
            with inflight_lock:
                for qk, ev in my_ev.items():
                    ev.set()
                    if inflight_questions.get(qk) is ev:
                        del inflight_questions[qk]
    fb = []
    for it, ev in waited:
        ev.wait(18)
        m = get_mem(it["q_key"], qmem)
        sv = m["correct"] or ([m["rightanswer"]] if m["rightanswer"] else []) or m["provisional"]
        pk = match_opts(it["raw_opts"], sv) if sv else []
        if pk:
            if not it["is_multi"]:
                pk = [pk[0]]
            res[it["q_key"]] = {"indices": pk, "texts": [it["raw_opts"][p] for p in pk]}
        else:
            fb.append(it)
    if fb and is_acc_alive(acc_id):
        ex = batch_ai(ai_sess, acc_id, fb, tag, qmem, True)
        if ex is None:
            return None
        res.update(ex)
    return res

def build_post(ai_sess, acc_id, bundles, tag, qmem, retry=False):
    mc, mat, txt, hid, slots, act = [], [], [], {}, [], ""
    for b in bundles:
        if not b:
            continue
        if not act and b["action"]:
            act = b["action"]
        hid.update(b["hidden"])
        for sl in b["slots"]:
            if sl not in slots:
                slots.append(sl)
        mc.extend(b["mc"])
        mat.extend(b["match"])
        txt.extend(b["text"])
    pd, need, hits = dict(hid), [], 0
    for it in mc:
        m = get_mem(it["q_key"], qmem)
        pk = None
        if m["correct"]:
            pk = match_opts(it["raw_opts"], m["correct"]) or None
        if not pk and m["rightanswer"] and not it["is_multi"]:
            pk = match_opts(it["raw_opts"], [m["rightanswer"]]) or None
        if not pk and not retry and m["provisional"] and not m["wrong"]:
            pk = match_opts(it["raw_opts"], m["provisional"]) or None
        if pk:
            hits += 1
            for p in (pk if it["is_multi"] else [pk[0]]):
                if it["inp_specs"][p]["name"]:
                    pd[it["inp_specs"][p]["name"]] = it["inp_specs"][p]["value"]
        else:
            it["mem"] = m
            need.append(it)
    if hits and not need:
        log(f"🧠 {tag} {hits} ጥያቄዎች ከBackup በ0s ተሞሉ!")
    if need:
        uniq, sq = [], set()
        for it in need:
            if it["q_key"] not in sq:
                sq.add(it["q_key"])
                uniq.append(it)
        sv = batch_ai(ai_sess, acc_id, uniq, tag, qmem, retry)
        if sv is None:
            return None, None, None
        for it in need:
            pl = sv.get(it["q_key"], {"indices": [0], "texts": []})
            pk = match_opts(it["raw_opts"], pl.get("texts") or []) or [p for p in (pl.get("indices") or [0]) if 0 <= p < len(it["inp_specs"])] or [0]
            for p in (pk if it["is_multi"] else [pk[0]]):
                if it["inp_specs"][p]["name"]:
                    pd[it["inp_specs"][p]["name"]] = it["inp_specs"][p]["value"]
    for mt in mat:
        if not is_acc_alive(acc_id):
            return None, None, None
        ans = ask_ai(ai_sess, acc_id, kstate, f"Match correct option number ONLY.\nContext: {mt['qtext']}\nItem: {mt['row_txt']}\n" + "\n".join(f"{i+1}. {l}" for i, (_, l) in enumerate(mt["opts"])))
        if not ans:
            return None, None, None
        mm = re.search(r"\d+", ans)
        pk = int(mm.group())-1 if mm else 0
        if 0 <= pk < len(mt["opts"]):
            pd[mt["name"]] = mt["opts"][pk][0]
    for ti in txt:
        if not is_acc_alive(acc_id):
            return None, None, None
        ans = ask_ai(ai_sess, acc_id, kstate, f"Concise exact answer:\n{ti['qtext']}")
        if not ans:
            return None, None, None
        pd[ti["name"]] = ans.strip()[:300]
    return act, pd, slots

def one_post_finish(s, ai_sess, acc_id, resp, tag, qmem, retry=False, user_sem=None):
    sp = make_soup(resp.text)
    exp = len(sp.select(".qn_buttons .qnbutton"))
    seen, urls = {resp.url.split("#")[0]}, []
    for a in sp.select(".qn_buttons a.qnbutton[href*='attempt.php'], #mod_quiz_navblock a[href*='attempt.php'], .othernav a[href*='attempt.php']"):
        h = a.get("href")
        if h and "summary.php" not in h:
            fu = urljoin(resp.url, h).split("#")[0]
            if "attempt.php" in fu and fu not in seen:
                seen.add(fu)
                urls.append(fu)
    fb = page_bundle(sp, resp.url)
    del sp
    if not fb:
        return None
    bds = [fb]
    if urls:
        def _fb(u):
            if not is_acc_alive(acc_id):
                return None
            try:
                pr = q_get(s, u, acc_id, 40, user_sem=user_sem)
                return page_bundle(make_soup(pr.text), pr.url) if "attempt.php" in pr.url else None
            except Exception:
                return None
        with ThreadPoolExecutor(max_workers=2) as ex:
            bds.extend([b for b in ex.map(_fb, urls[:60]) if b])
    sls = list(dict.fromkeys(sl for b in bds for sl in b["slots"]))
    if not sls or (exp > 0 and len(sls) < exp):
        return None
    act, pd, cslots = build_post(ai_sess, acc_id, bds, tag, qmem, retry)
    if pd is None:
        return "ABORT"
    pd.update({"slots": ",".join(cslots), "thispage": "0", "nextpage": "-1", "timeup": "0", "finishattempt": "1"})
    sr = q_post(s, act, acc_id, data=pd, to=48, user_sem=user_sem)
    if sr and "summary.php" in sr.url:
        sf = make_soup(sr.text).find("form", action=re.compile(r"processattempt\.php"))
        if sf:
            sd = form_data(sf, False)
            sd["finishattempt"] = "1"
            sr = q_post(s, urljoin(sr.url, sf["action"]), acc_id, data=sd, to=45, user_sem=user_sem)
    return sr if (sr and ("review.php" in sr.url or "view.php" in sr.url)) else None

def solve_quiz(s, ai_sess, acc_id, label_u, href, title, clbl, qmem, force_retry=False, blocking=False, user_sem=None):
    tag = f"[{label_u[:12]}|{clbl[:14]}]"
    qr = q_get(s, href, acc_id, 42, user_sem=user_sem, tag=label_u[:10])
    qsp = make_soup(qr.text)
    if "not available unless" in qr.text.lower() or "currently hidden" in qr.text.lower():
        np = locked_prereqs_of(qsp)
        log(f"🔒 {tag} '{title}' ተቆልፏል: {', '.join(np)}")
        return False, None, np
    pas, gi, pct = quiz_status(qr.text)
    if gi == "no_attempts_left":
        return True, pct or 0.0, []
    if pct is not None and pct >= 99.5:
        return True, pct, []
    if pas is True and not force_retry:
        return True, pct or 85.0, []
    if pct is not None:
        learn_from_view(s, qr.text, qr.url, qmem, acc_id, user_sem=user_sem)
    cont = qsp.find("a", href=re.compile(r"attempt\.php"))
    if cont:
        ar = q_get(s, urljoin(qr.url, cont["href"]), acc_id, 42, user_sem=user_sem)
    else:
        fm = qsp.find("form", action=re.compile(r"startattempt\.php"))
        if not fm:
            return True, pct or 0.0, locked_prereqs_of(qsp)
        ar = q_post(s, urljoin(qr.url, fm["action"]), acc_id, data=form_data(fm, True), to=45, user_sem=user_sem)
    if ar and "startattempt.php" in ar.url:
        pf = make_soup(ar.text).find("form", action=re.compile(r"startattempt\.php"))
        if pf:
            pd = form_data(pf, True)
            pd["preflightcheck"] = "1"
            ar = q_post(s, urljoin(ar.url, pf["action"]), acc_id, data=pd, to=45, user_sem=user_sem)
    if not ar or ("attempt.php" not in ar.url and "summary.php" not in ar.url):
        return False, pct or 0.0, []

    rev = None
    if "attempt.php" in ar.url and is_acc_alive(acc_id):
        tr = one_post_finish(s, ai_sess, acc_id, ar, tag, qmem, force_retry, user_sem=user_sem)
        if tr == "ABORT":
            return False, 0.0, []
        if tr is not None:
            rev = tr

    if rev is None and is_acc_alive(acc_id):
        for _ in range(100):
            if not is_acc_alive(acc_id) or not ar or "attempt.php" not in ar.url:
                break
            asp = make_soup(ar.text)
            bd = page_bundle(asp, ar.url)
            nv = "Next page"
            af = asp.find("form", id="responseform")
            if af:
                for i in af.find_all(["input", "button"]):
                    if i.get("name") == "next" and (i.get("type") or "").lower() == "submit":
                        nv = i.get("value") or i.get_text(strip=True) or "Next page"
            if not bd:
                break
            act, pd, sls = build_post(ai_sess, acc_id, [bd], tag, qmem, force_retry)
            if pd is None:
                return False, 0.0, []
            pd["slots"] = ",".join(sls)
            pd["next"] = nv
            ar = q_post(s, act, acc_id, data=pd, to=45, user_sem=user_sem)
        if ar and "summary.php" in ar.url and is_acc_alive(acc_id):
            sf = make_soup(ar.text).find("form", action=re.compile(r"processattempt\.php"))
            if sf:
                sd = form_data(sf, False)
                sd["finishattempt"] = "1"
                rev = q_post(s, urljoin(ar.url, sf["action"]), acc_id, data=sd, to=45, user_sem=user_sem)
    if not is_acc_alive(acc_id):
        return False, 0.0, []

    pa, ia, pcta = None, "", None
    if rev is not None and "review.php" in rev.url:
        learn_review(rev.text, qmem)
        pcta = review_pct(rev.text)
        if pcta is not None:
            ia, pa = f"{pcta:.0f}%", (pcta >= 80.0)
    if pa is None:
        cr = q_get(s, href, acc_id, 42, user_sem=user_sem)
        pa, ia, pcta = quiz_status(cr.text)
        if pa is not True:
            learn_from_view(s, cr.text, cr.url, qmem, acc_id, user_sem=user_sem)
    if pa is True:
        log(f"⚡✅ {tag} '{title}' አልፏል ({ia})!")
        return True, (pcta or 90.0), []
    if not blocking and ia != "failed_badge" and pcta is not None and pcta >= 70.0:
        log(f"✅ {tag} '{title}' ተጠናቋል ({ia})!")
        return True, pcta, []
    log(f"🔁 {tag} '{title}' ({ia}) — የተሳሳተውን አስተካክሎ ዳግም ይሞክራል...")
    return False, pcta or 0.0, []

def course_snap(s, curl, acc_id, user_sem=None):
    r = q_get(s, curl, acc_id, 45, user_sem=user_sem)
    sp = make_soup(r.text)
    sk = extract_sesskey(r.text)
    h1 = sp.find("h1")
    ctitle = h1.get_text(" ", strip=True)[:34] if (h1 and h1.get_text(strip=True)) else ""
    found_name = parse_name_from_html(r.text)
    soups = [sp]
    cm = re.search(r"id=(\d+)", curl)
    cid = cm.group(1) if cm else ""
    if cid:
        seen, su = {curl.split("#")[0]}, []
        for a in sp.find_all("a", href=True):
            h = urljoin(curl, a["href"]).split("#")[0]
            if (re.search(rf"/course/view\.php\?id={cid}&section=\d+", h) or re.search(r"/course/section\.php\?id=\d+", h)) and h not in seen:
                seen.add(h)
                su.append(h)
        if su and len(sp.select("a[href*='/mod/quiz/view.php']")) < 3:
            def _fs(u):
                try:
                    return make_soup(q_get(s, u, acc_id, 40, user_sem=user_sem).text)
                except Exception:
                    return None
            with ThreadPoolExecutor(max_workers=2) as ex:
                soups.extend([x for x in ex.map(_fs, su[:20]) if x])
    lp, slp, notes, sn, fbs, qm, certs, md = [], set(), [], set(), [], {}, [], 0
    for x in soups:
        for p in locked_prereqs_of(x):
            pn = norm_name(p)
            if pn and pn not in slp:
                slp.add(pn)
                lp.append(p)
        for act in x.select("li.activity, .activity-item"):
            if not is_acc_alive(acc_id):
                break
            if mark_manual_done(s, act, sk, acc_id, user_sem=user_sem):
                md += 1
            lk = act.select_one("a.aalink, .activityname a, .activityinstance a, a[href*='/mod/']")
            if not lk or not lk.get("href"):
                continue
            h, t, df = urljoin(curl, lk["href"]).split("#")[0], clean_title(lk)[:65], is_done(act)
            sec = act.find_parent(["li", "div"], class_=re.compile(r"section"))
            st = sec.select_one("h2, h3, .sectionname").get_text(" ", strip=True) if (sec and sec.select_one("h2, h3, .sectionname")) else ""
            if is_cert_act(act, h, t, st):
                if h not in certs:
                    certs.append(h)
            elif "/mod/quiz/view.php" in h:
                if h not in qm:
                    qm[h] = {"title": t, "done": df}
            elif "/mod/feedback/" in h and not df:
                fbs.append((h, t))
            elif "/mod/" in h and not df and h not in sn:
                sn.add(h)
                notes.append((h, t))
        for a in x.find_all("a", href=True):
            h = urljoin(curl, a["href"]).split("#")[0]
            if "/mod/quiz/view.php" in h and h not in qm:
                qm[h] = {"title": clean_title(a)[:65], "done": False}
            elif is_cert_url(h) and h not in certs:
                certs.append(h)
    return {"title": ctitle, "found_name": found_name, "lp": lp, "notes": notes, "fbs": fbs, "qm": qm, "certs": certs, "md": md}

def process_course(s, ai_sess, acc_id, user, full_name_ref, curl, cnum, tot, user_sem, qc):
    clbl = f"Course {cnum}"
    def _su():
        return full_name_ref[0] or user.split("@")[0]

    upd_acc(acc_id, step=f"ኮርስ {cnum}/{tot} እየከፈተ ነው...")
    with ThreadPoolExecutor(max_workers=2) as pre_ex:
        f_grades = pre_ex.submit(fetch_grades, s, curl, acc_id, user_sem)
        f_snap = pre_ex.submit(course_snap, s, curl, acc_id, user_sem)
        gmap, gq = f_grades.result()
        first_snap = None
        try:
            first_snap = f_snap.result()
        except Exception:
            first_snap = None

    passed, tries_m, qmems, qnotes, vnotes, fnotes, vfb, elp, cset, got_cert = set(), {}, {}, set(), set(), [], set(), [], False, False
    nths, nst, nlk = [], {"d": 0, "t": 0}, threading.Lock()

    def run_notes(nlst, lbl):
        if not nlst:
            return
        with nlk:
            nst["t"] += len(nlst)
            dn, tt = nst["d"], nst["t"]
        upd_acc(acc_id, notes=f"{dn}/{tt}")
        log(f"📖 [{_su()[:14]}|{lbl[:12]}] {len(nlst)} ኖቶች እየታዩ ነው...")
        def _bg():
            def _one(it):
                if not is_acc_alive(acc_id):
                    return
                ok = view_note_guaranteed(s, it[0], acc_id, user_sem=user_sem)
                with nlk:
                    if ok:
                        vnotes.add(it[0])
                        nst["d"] += 1
                    else:
                        fnotes.append(it)
                    d_, t_ = nst["d"], nst["t"]
                if d_ % 5 == 0 or d_ == t_:
                    upd_acc(acc_id, notes=f"{d_}/{t_}")
                    if d_ % 40 == 0 or d_ == t_:
                        log(f"📖 [{_su()[:14]}|{lbl[:12]}] ኖት: {d_}/{t_} ✓")
            with ThreadPoolExecutor(max_workers=2) as ex:
                list(ex.map(_one, nlst))
        th = threading.Thread(target=_bg, daemon=True)
        th.start()
        nths.append(th)

    net_errs = 0
    for it_idx in range(70):
        if not is_acc_alive(acc_id):
            break
        try:
            if it_idx == 0 and first_snap is not None:
                sn = first_snap
                first_snap = None
            else:
                sn = course_snap(s, curl, acc_id, user_sem=user_sem)
            net_errs = 0
        except Exception as e:
            net_errs += 1
            if net_errs >= 5 or not is_acc_alive(acc_id):
                raise
            log(f"⚠️ [{_su()[:14]}] ኔትወርክ ዘገየ ({str(e)[:40]}) — 4s ጠብቆ ይቀጥላል...")
            sleep_acc(acc_id, 4)
            continue

        if not full_name_ref[0] and sn.get("found_name"):
            full_name_ref[0] = sn["found_name"]
            upd_acc(acc_id, full_name=full_name_ref[0])
            log(f"👤 ስም ተገኘ: {full_name_ref[0]} ({user})")

        if not cset:
            if sn["title"]:
                clbl = sn["title"]
            cset = True
            upd_acc(acc_id, step=f"ኮርስ {cnum}/{tot}: {clbl}")

        lps = list(sn["lp"])
        slp = {norm_name(p) for p in lps}
        for p in elp:
            if norm_name(p) not in slp:
                slp.add(norm_name(p))
                lps.append(p)
        upd_acc(acc_id, locks=len(lps))

        qm = sn["qm"]
        for gh, gt, _ in gq:
            if gh not in qm:
                qm[gh] = {"title": gt, "done": False}
        did = sn["md"] > 0

        nn = [(u, t) for (u, t) in sn["notes"] if u not in qnotes]
        if nn and is_acc_alive(acc_id):
            for u, _ in nn:
                qnotes.add(u)
            run_notes(nn, clbl)
            did = True

        for fu, _ in sn["fbs"]:
            if is_acc_alive(acc_id) and fu not in vfb:
                do_feedback(s, fu, acc_id, user_sem=user_sem)
                vfb.add(fu)
                did = True

        blk, nor = [], []
        for qh, qi in qm.items():
            ib = any(names_match(qi["title"], p) for p in lps)
            if ib and qh in passed and tries_m.get(qh, 0) < 5 and gmap.get(qh, 0.0) < 99.5:
                passed.discard(qh)
            (blk if ib else nor).append((qh, qi["title"], qi["done"], ib))

        qdid = False
        for qh, qt, qd, ib in (blk + nor):
            if not is_acc_alive(acc_id):
                break
            if qh in passed:
                continue
            pp = gmap.get(qh)
            if (not ib and ((pp is not None and pp >= 80.0) or qd)) or (ib and pp is not None and pp >= 99.5):
                passed.add(qh)
                continue
            mt = 5 if ib else 3
            tr = tries_m.get(qh, 0)
            if tr >= mt:
                passed.add(qh)
                continue
            tries_m[qh] = tr + 1
            upd_acc(acc_id, step=f"ኮርስ {cnum}/{tot} • {'🔓 ' if ib else ''}{qt[:22]}")
            log(f"📝 [{_su()[:12]}|{clbl[:12]}] {'🔓 ' if ib else ''}{qt} ({tr+1}/{mt})")
            try:
                ok, npct, dp = solve_quiz(
                    s, ai_sess, acc_id, _su(), qh, qt, clbl,
                    qmems.setdefault(qh, {}), (tr > 0) or (ib and pp is not None and pp < 99.5), ib, user_sem=user_sem
                )
            except Exception as qe:
                log(f"⚠️ [{_su()[:12]}] '{qt[:18]}' ኔትወርክ ተቋረጠ — ዳግም ይሞክራል: {str(qe)[:40]}")
                tries_m[qh] = tr
                sleep_acc(acc_id, 3)
                continue
            if not is_acc_alive(acc_id):
                break
            if npct is not None:
                gmap[qh] = max(gmap.get(qh, 0.0), npct)
            if dp:
                for x in dp:
                    if x not in elp:
                        elp.append(x)
                tries_m[qh] = tr
                continue
            if ok:
                passed.add(qh)
                qc["n"] += 1
                upd_acc(acc_id, quizzes=qc["n"])
            qdid = did = True
            if ib or "final" in qt.lower():
                break

        if not is_acc_alive(acc_id):
            break
        if sn["certs"] and not got_cert:
            for ci, cu in enumerate(sn["certs"]):
                if claim_cert(s, acc_id, user, full_name_ref[0], clbl if ci == 0 else f"{clbl}_{ci+1}", cu, True, user_sem=user_sem):
                    got_cert = True

        if not did and not qdid:
            waited_notes = False
            for th in nths:
                if th.is_alive() and is_acc_alive(acc_id):
                    waited_notes = True
                    upd_acc(acc_id, step=f"ኮርስ {cnum}/{tot} • ቀሪ ኖቶች እየተጨረሱ ነው...")
                    th.join(300)
            with nlk:
                rb = list(fnotes)
                fnotes.clear()
            if rb and is_acc_alive(acc_id):
                log(f"🔁 [{_su()[:12]}|{clbl[:12]}] {len(rb)} ቀሪ ኖቶች በድጋሚ እየታዩ ነው...")
                def _rt(it):
                    if is_acc_alive(acc_id) and view_note_guaranteed(s, it[0], acc_id, user_sem=user_sem):
                        with nlk:
                            vnotes.add(it[0])
                            nst["d"] += 1
                            upd_acc(acc_id, notes=f"{nst['d']}/{nst['t']}")
                with ThreadPoolExecutor(max_workers=2) as ex:
                    list(ex.map(_rt, rb))
                continue
            if waited_notes and is_acc_alive(acc_id):
                continue
            if lps and is_acc_alive(acc_id):
                log(f"🔍 [{_su()[:12]}] {clbl} ቁልፍ ፍተሻ ({len(lps)} ቀሪ): {', '.join(lps[:2])}")
            break

    if is_acc_alive(acc_id):
        for th in nths:
            if th.is_alive():
                upd_acc(acc_id, step=f"ኮርስ {cnum}/{tot} • የመጨረሻ ኖት ፍተሻ...")
                th.join(300)
        try:
            upd_acc(acc_id, step=f"ኮርስ {cnum}/{tot} • የመጨረሻ ቁልፍና ሰርተፍኬት ፍተሻ...")
            sn = course_snap(s, curl, acc_id, user_sem=user_sem)
            upd_acc(acc_id, locks=len(sn["lp"]))
            en = [(u, t) for (u, t) in sn["notes"] if u not in vnotes]
            if en:
                log(f"📖 [{_su()[:12]}|{clbl[:12]}] የመጨረሻ {len(en)} ኖቶች እየታዩ ነው...")
                with ThreadPoolExecutor(max_workers=2) as ex:
                    list(ex.map(lambda it: view_note_guaranteed(s, it[0], acc_id, user_sem=user_sem), en))
            if not got_cert:
                for ci, cu in enumerate(sn["certs"]):
                    if claim_cert(s, acc_id, user, full_name_ref[0], clbl if ci == 0 else f"{clbl}_{ci+1}", cu, False, user_sem=user_sem):
                        got_cert = True
        except Exception as e:
            log(f"⚠️ [{_su()[:12]}] የመጨረሻ ፍተሻ: {str(e)[:50]}")

    if got_cert:
        log(f"✅ [{_su()[:14]}] {clbl} ኖት+Quiz+ቁልፍ አልቆ PDF ወርዷል!")
    save_state()
    gc.collect()

def run_account(acc_id, delay=0.0):
    if delay > 0:
        sleep_acc(acc_id, delay)
    with state_lock:
        acc = next((dict(a) for a in state["accounts"] if a["id"] == acc_id), None)
        manual_courses = state["courses"]
    if not acc or not is_acc_alive(acc_id):
        with active_lock:
            active_workers.discard(acc_id)
        return
    user, pw = acc["email"], acc["password"]
    su = user.split("@")[0]
    t_start = time.time()
    upd_acc(acc_id, status="running", step="Login እየተደረገ ነው...", error="", notes="0/0", quizzes=0, locks=0)
    user_sem = threading.Semaphore(2)
    full_name_ref = [""]
    try:
        s, ai_s = make_session(12, False), make_session(6, True)
        ok, dash_html, err = moodle_login(s, acc_id, user, pw, user_sem=user_sem)
        if not ok:
            upd_acc(acc_id, status="error", step="", error=err or "Login አልተሳካም!")
            log(f"❌ [{user}] {err or 'Login አልተሳካም!'}")
            return

        fn_now = parse_name_from_html(dash_html)
        full_name_ref[0] = fn_now
        shown = fn_now or su
        upd_acc(acc_id, full_name=shown, step="ኮርሶችን እየከፈተ ነው...")
        log(f"✅ ገባ ({int(time.time()-t_start)}s): 👤 {shown} ({user})")

        if not fn_now:
            def _bg_name():
                res_n = fetch_name_bg(s, acc_id, user, user_sem=user_sem)
                if res_n and not full_name_ref[0]:
                    full_name_ref[0] = res_n
            threading.Thread(target=_bg_name, daemon=True).start()

        cs = find_courses(s, manual_courses, extract_sesskey(dash_html), acc_id, initial_html=dash_html, user_sem=user_sem) or [
            f"https://digitalamhara.et/dl/course/view.php?id={i}" for i in (2, 3, 4)
        ]
        qc = {"n": 0}
        for i, cu in enumerate(cs, 1):
            if not is_acc_alive(acc_id):
                break
            process_course(s, ai_s, acc_id, user, full_name_ref, cu, i, len(cs), user_sem, qc)

        if is_acc_alive(acc_id):
            check_my_certs(s, acc_id, user, full_name_ref[0], user_sem=user_sem)
            upd_acc(acc_id, status="done", step=f"✅ ተጠናቋል! ({int(time.time()-t_start)}s • ማጥፋት ትችላለህ)", inc_cert=True)
            log(f"🎉🏆 [{full_name_ref[0] or su}] ሁሉም ኮርሶች አለቁ! ({int(time.time()-t_start)}s)")
        else:
            with state_lock:
                still_there = any(a["id"] == acc_id for a in state["accounts"])
            if still_there:
                upd_acc(acc_id, status="paused" if state["paused"] else "error", step="ቆሟል")
    except Exception as e:
        if is_acc_alive(acc_id):
            log(f"❌ [{full_name_ref[0] or su}] ስህተት: {e}")
            upd_acc(acc_id, status="error", error=str(e)[:85])
    finally:
        with active_lock:
            active_workers.discard(acc_id)
        save_state()
        kick_queue()

def kick_queue():
    try:
        if state.get("paused"):
            return 0
        to_launch = []
        with state_lock:
            conc = max(1, min(5, int(state.get("concurrency") or 3)))
            with active_lock:
                slots_free = conc - len(active_workers)
                if slots_free > 0:
                    for a in state["accounts"]:
                        if slots_free <= 0:
                            break
                        if a["status"] == "queued" and not a.get("cancel") and a["id"] not in active_workers:
                            a["status"] = "running"
                            a["step"] = "እየተጀመረ ነው..."
                            active_workers.add(a["id"])
                            to_launch.append(a["id"])
                            slots_free -= 1
        for idx, aid in enumerate(to_launch):
            threading.Thread(target=run_account, args=(aid, idx * 1.5), daemon=True).start()
        return len(to_launch)
    except Exception as e:
        log(f"⚠️ Queue ስህተት: {e}")
        return 0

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
                    try:
                        requests.get(f"{b}/ping", timeout=8, verify=False)
                    except Exception:
                        pass
        except Exception as e:
            log(f"⚠️ Manager: {e}")
        time.sleep(1.5)

def ensure_manager_running():
    global manager_thread, manager_pid
    pid = os.getpid()
    with manager_lock:
        if manager_pid != pid or manager_thread is None or not manager_thread.is_alive():
            manager_pid = pid
            manager_thread = threading.Thread(target=queue_manager_loop, daemon=True)
            manager_thread.start()
