#!/usr/bin/env python3
"""Collect English Wikipedia drafts (Draft: namespace) that contain the AI-use
disclosure comment:

    In preparing this draft, I disclose that AI assistance was used as follows:

and were created on/after a cutoff date (default 2026-09-29).

Uses only the public MediaWiki API (CirrusSearch `insource:` + revision history).
Results are merged into data/drafts.json and data/drafts.csv, so reruns are incremental.
"""
import argparse, csv, json, os, sys, time, urllib.error, urllib.parse, urllib.request

API = "https://en.wikipedia.org/w/api.php"
UA = "EnWikipediaDraftsCollector/0.1 (research project; contact via repo)"
PHRASE = "AI assistance was used as follows"
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


_last = [0.0]


def api(**params):
    params.update(format="json", formatversion="2", maxlag="5")
    url = API + "?" + urllib.parse.urlencode(params)
    for attempt in range(20):
        wait = 1.0 - (time.time() - _last[0])  # polite pacing: ~1 request/sec
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                d = json.load(r)
            if d.get("error", {}).get("code") == "maxlag":
                time.sleep(5)
                continue
            return d
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503) or attempt == 19:
                raise
            ra = e.headers.get("Retry-After", "")
            delay = max(int(ra) if ra.isdigit() else 0, 5) * (1 + min(attempt, 8) // 3)
            print(f"  HTTP {e.code}; waiting {delay}s", file=sys.stderr)
            time.sleep(delay)
        except Exception:
            if attempt == 19:
                raise
            time.sleep(min(2 ** attempt, 30))


TEXT_DIR = os.path.join(DATA, "text")


def text_path(title):
    import hashlib
    name = urllib.parse.quote(title.replace(" ", "_"), safe="")
    if len(name) > 150:
        name = name[:100] + "~" + hashlib.sha1(title.encode()).hexdigest()[:12]
    return os.path.join(TEXT_DIR, name + ".wikitext")


def save_text(title, text, overwrite=False):
    """Keep the draft's full wikitext (first seen version unless overwrite)."""
    if not text:
        return False
    p = text_path(title)
    if os.path.exists(p) and not overwrite:
        return False
    os.makedirs(TEXT_DIR, exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(p + ".tmp", p)
    return True


def search_drafts(phrase):
    """Yield (ns, title) for every Draft/main page whose wikitext contains the phrase."""
    cont = {}
    while True:
        d = api(action="query", list="search", srsearch=f'insource:"{phrase}"',
                srnamespace="0|118", srlimit=50, srprop="", srsort="create_timestamp_desc", **cont)
        for hit in d["query"]["search"]:
            yield hit["ns"], hit["title"]
        if "continue" not in d:
            return
        cont = d["continue"]


def first_revision(title):
    d = api(action="query", prop="revisions", titles=title, rvdir="newer",
            rvlimit=1, rvprop="timestamp|user", )
    p = d["query"]["pages"][0]
    if p.get("missing") or "revisions" not in p:
        return None
    r = p["revisions"][0]
    return r["timestamp"], r["user"]


NORM = " ".join(PHRASE.lower().split())


def snippet(text):
    """Disclosure text from wikitext: lead-in sentence through end of the comment/template."""
    flat = " ".join(text.split())
    i = flat.lower().find(NORM)
    if i < 0:
        return None
    lead = flat.lower().rfind("in preparing this draft", max(0, i - 120), i)
    start = lead if lead >= 0 else i
    end = flat.find("-->", i)
    return flat[start: end if 0 <= end - i < 2000 else i + 400]


def disclosure_text(title):
    """Return the disclosure comment text from current wikitext, verifying the match."""
    d = api(action="query", prop="revisions", titles=title, rvprop="content",
            rvslots="main")
    p = d["query"]["pages"][0]
    if "revisions" not in p:
        return None
    text = p["revisions"][0]["slots"]["main"]["content"]
    i = text.find(PHRASE)
    if i < 0:
        return None  # removed since indexing, or search false positive
    lead = text.rfind("In preparing this draft", max(0, i - 120), i)
    start = lead if lead >= 0 else i
    end = text.find("-->", i)
    snippet = text[start: end if 0 <= end - i < 2000 else i + 400]
    return " ".join(snippet.split())


AFC = __import__("re").compile(r"\{\{\s*AfC submission\s*\|([^|}]*)([^}]*)", __import__("re").I)
AFC_CODES = {"": "pending", "t": "pending (under review)", "d": "declined", "r": "rejected"}


def log_events(title, letype):
    d = api(action="query", list="logevents", letitle=title, letype=letype,
            lelimit=20, leprop="type|user|timestamp|comment|details")
    return d["query"]["logevents"]


def _st(p):
    text = ""
    if p.get("revisions"):
        text = (p["revisions"][0].get("slots", {}).get("main", {}) or {}).get("content", "")
    return {"missing": bool(p.get("missing")), "redirect": bool(p.get("redirect")),
            "ns": p.get("ns"), "text": text}


def page_state(title):
    d = api(action="query", prop="info|revisions", titles=title, rvprop="content",
            rvslots="main")
    return _st(d["query"]["pages"][0])


def page_states(titles):
    """Current state of many titles (<=50 per request). Returns {title: state}."""
    out = {}
    for i in range(0, len(titles), 50):
        chunk = titles[i:i + 50]
        d = api(action="query", prop="info|revisions", titles="|".join(chunk),
                rvprop="content", rvslots="main")
        alias = {n["from"]: n["to"] for n in d["query"].get("normalized", [])}
        by_title = {p["title"]: _st(p) for p in d["query"]["pages"]}
        for t in chunk:
            if alias.get(t, t) in by_title:
                out[t] = by_title[alias.get(t, t)]
    return out


def resolve_status(rec, st0=None):
    """Work out where a draft is now. Returns dict of status fields (follows moves).
    st0: optional pre-fetched state of the first title (saves a request)."""
    title = rec.get("current_title", rec["title"])
    for hop in range(6):
        st = st0 if (hop == 0 and st0 is not None) else page_state(title)
        if st["missing"] or st["redirect"]:
            moves = [m for m in log_events(title, "move") if (m.get("params") or {}).get("target_title")]
            if moves:
                m = moves[0]
                title = m["params"]["target_title"]
                last_move = m
                continue
            if st["missing"]:
                dels = [e for e in log_events(title, "delete") if e.get("action") == "delete"]
                e = dels[0] if dels else {}
                return {"status": "deleted", "current_title": title,
                        "status_date": e.get("timestamp", ""),
                        "detail": f'{e.get("comment", "")} (by {e.get("user", "?")})' if e else "not found; no delete log entry"}
            return {"status": "redirect", "current_title": title, "status_date": "", "detail": ""}
        if st["ns"] == 0:
            return {"status": "approved", "current_title": title,
                    "status_date": locals().get("last_move", {}).get("timestamp", ""),
                    "detail": "now in mainspace"}
        if st["ns"] == 118:
            m = AFC.search(st["text"])
            if not m:
                return {"status": "draft (not submitted)", "current_title": title, "status_date": "", "detail": ""}
            code = m.group(1).strip().lower()
            reason = __import__("re").search(r"reason=([^|}]+)", m.group(2))
            return {"status": AFC_CODES.get(code, f"AfC:{code}"), "current_title": title,
                    "status_date": "", "detail": reason.group(1).strip() if reason else ""}
        return {"status": "moved elsewhere", "current_title": title, "status_date": "",
                "detail": f"namespace {st['ns']}"}
    return {"status": "unknown (move chain too long)", "current_title": title, "status_date": "", "detail": ""}


def history_info(title, max_revs=500):
    """Walk a draft's history oldest-first (50 revisions with content per request).
    Returns creation time/creator, when the disclosure first appeared and when the draft
    was first submitted for AfC review ({{AfC submission}} in the pending state)."""
    info = {"created": "", "creator": "", "disclosed_at": "", "submitted_at": ""}
    cont, seen = {}, 0
    while True:
        d = api(action="query", prop="revisions", titles=title, rvdir="newer", rvlimit=50,
                rvprop="timestamp|user|content", rvslots="main", **cont)
        p = d["query"]["pages"][0]
        if p.get("missing") or not p.get("revisions"):
            return None if not seen else info
        for r in p["revisions"]:
            if not seen:
                info["created"], info["creator"] = r["timestamp"], r.get("user", "")
            seen += 1
            text = (r.get("slots", {}).get("main", {}) or {}).get("content", "")
            if not info["disclosed_at"] and NORM in " ".join(text.lower().split()):
                info["disclosed_at"] = r["timestamp"]
            if not info["submitted_at"]:
                m = AFC.search(text)
                if m and m.group(1).strip().lower() in ("", "t"):
                    info["submitted_at"] = r["timestamp"]
        if (info["disclosed_at"] and info["submitted_at"]) or "continue" not in d or seen >= max_revs:
            return info
        cont = d["continue"]


def save(known):
    path = os.path.join(DATA, "drafts.json")
    rows = sorted(known.values(), key=lambda r: r["created"])
    json.dump(known, open(path + ".tmp", "w"), indent=1, ensure_ascii=False)
    os.replace(path + ".tmp", path)
    with open(os.path.join(DATA, "drafts.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["created", "title", "status", "status_date", "current_title", "detail", "creator", "submitted_at", "disclosed_at", "url", "disclosure"], extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


BRANCH = os.environ.get("DRAFTS_BRANCH", "claude/awesome-rubin-dvstz2")
REPO = os.path.dirname(os.path.abspath(__file__))


def git_checkpoint(msg):
    """Commit data/ and push to BRANCH. Best effort: never raises, never force-pushes."""
    import subprocess
    def run(*cmd):
        return subprocess.run(["git", "-C", REPO, *cmd], capture_output=True, text=True, timeout=300)
    try:
        run("add", "data")
        if run("diff", "--cached", "--quiet").returncode == 0:
            return
        run("commit", "-q", "-m", msg)
        for attempt in range(4):
            if run("pull", "--rebase", "-q", "origin", BRANCH).returncode != 0:
                run("rebase", "--abort")
                print("  checkpoint: rebase conflict, will retry later", file=sys.stderr)
                return
            r = run("push", "-q", "origin", f"HEAD:{BRANCH}")
            if r.returncode == 0:
                print("  checkpoint pushed", file=sys.stderr)
                return
            time.sleep(2 ** attempt * 3)
        print("  checkpoint: push failed: " + r.stderr.strip()[-200:], file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"  checkpoint failed: {e}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-09-29", help="creation date cutoff (UTC, inclusive)")
    ap.add_argument("--lookback-days", type=int, default=14,
                    help="stop paging search results once a known draft older than this is reached "
                         "(0 = page all the way back to --since)")
    ap.add_argument("--backfill", type=int, default=40,
                    help="max older records per run to fill in submitted_at/disclosed_at")
    ap.add_argument("--max-minutes", type=float, default=0,
                    help="stop gracefully after this long (0 = no limit); progress is saved")
    ap.add_argument("--push-every-minutes", type=float, default=0,
                    help="commit and push data/ to the branch this often (0 = never)")
    a = ap.parse_args()
    os.makedirs(DATA, exist_ok=True)
    path = os.path.join(DATA, "drafts.json")
    known = json.load(open(path)) if os.path.exists(path) else {}
    stamp = lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    t0 = time.time()
    last_push = [t0]
    over = lambda: bool(a.max_minutes) and time.time() - t0 > a.max_minutes * 60

    def checkpoint(force=False):
        save(known)
        if a.push_every_minutes and (force or time.time() - last_push[0] > a.push_every_minutes * 60):
            git_checkpoint("Scheduled collection checkpoint")
            last_push[0] = time.time()

    # 1) discover new drafts first (they are the ones that may vanish): search results arrive
    #    newest-created first with content included, so one request covers 50 pages
    claimed = {r.get("current_title") for r in known.values()} | set(known)
    horizon = ""
    if a.lookback_days:
        horizon = time.strftime("%Y-%m-%d", time.gmtime(time.time() - a.lookback_days * 86400))
    cont, done, new, stale_run = {}, False, 0, 0
    while not done and not over():
        d = api(action="query", generator="search", gsrsearch=f'insource:"{PHRASE}"',
                gsrnamespace="0|118", gsrlimit=50, gsrsort="create_timestamp_desc",
                prop="info|revisions", rvprop="content", rvslots="main", **cont)
        if "error" in d or ("query" not in d and not cont):
            # a search hiccup must not look like "no new drafts": retry, then fail loudly
            for _ in range(4):
                time.sleep(20)
                d = api(action="query", generator="search", gsrsearch=f'insource:"{PHRASE}"',
                        gsrnamespace="0|118", gsrlimit=50, gsrsort="create_timestamp_desc",
                        prop="info|revisions", rvprop="content", rvslots="main", **cont)
                if "error" not in d and "query" in d:
                    break
            else:
                raise RuntimeError("search failed: %s" % json.dumps(d)[:300])
        pages = sorted(d.get("query", {}).get("pages", []), key=lambda p: p.get("index", 0))
        for p in pages:
            if over():
                break
            title = p["title"]
            if title in claimed:
                rec = known.get(title)
                # stop only after a long unbroken run of already-known drafts older than the
                # horizon; one stray old record (a recreated or moved page) must not end the scan
                if horizon and rec and rec["created"][:10] < horizon:
                    stale_run += 1
                    if stale_run >= 100:
                        done = True
                        break
                else:
                    stale_run = 0
                continue
            stale_run = 0
            st = _st(p)
            text = st["text"]
            i = " ".join(text.split()).lower().find(NORM)
            if st["missing"] or st["redirect"] or i < 0:
                continue
            save_text(title, text)
            hi = history_info(title)
            if not hi:
                continue
            if hi["created"][:10] < a.since:
                done = True  # newest-first: everything after is older
                break
            rec = {"title": title,
                   "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_")),
                   "created": hi["created"], "creator": hi["creator"], "disclosure": snippet(text),
                   "submitted_at": hi["submitted_at"], "disclosed_at": hi["disclosed_at"],
                   "history_checked": stamp(), "first_seen": stamp()}
            rec.update(resolve_status(rec, st))
            rec["status_checked"] = stamp()
            known[title] = rec
            claimed.add(title)
            new += 1
            print("+", title, rec["status"], file=sys.stderr)
            checkpoint()
        if "continue" not in d:
            break
        cont = d["continue"]
    checkpoint()
    print(f"discovery done: {new} new" + (" (time budget hit)" if over() else ""), file=sys.stderr)

    # 2) refresh status of known drafts, least recently checked first, 50 per request.
    #    A run that runs out of time resumes where it left off next time.
    live = sorted((r for r in known.values() if r.get("status") != "deleted"),
                  key=lambda r: r.get("status_checked", ""))
    refreshed = 0
    for i in range(0, len(live), 50):
        if over():
            break
        chunk = live[i:i + 50]
        states = page_states([r.get("current_title", r["title"]) for r in chunk])
        for rec in chunk:
            if over():
                break
            rec.update(resolve_status(rec, states.get(rec.get("current_title", rec["title"]))))
            rec["status_checked"] = stamp()
            refreshed += 1
        checkpoint()
    print(f"refreshed {refreshed}/{len(live)} known drafts", file=sys.stderr)

    # 3) backfill submission/disclosure times for older records, newest first, a few per run
    todo = sorted((r for r in known.values() if "history_checked" not in r),
                  key=lambda r: r["created"], reverse=True)[:a.backfill]
    filled = 0
    for rec in todo:
        if over():
            break
        t = rec.get("current_title", rec["title"])
        hi = history_info(t) or history_info(rec["title"])
        rec["history_checked"] = stamp()
        if hi:
            rec["submitted_at"], rec["disclosed_at"] = hi["submitted_at"], hi["disclosed_at"]
        filled += 1
        if filled % 10 == 0:
            checkpoint()
    left = sum("history_checked" not in r for r in known.values())
    print(f"{new} new; {len(known)} drafts total; backfilled {filled} ({left} left); "
          f"{round((time.time() - t0) / 60)} min", file=sys.stderr)
    checkpoint(force=True)


if __name__ == "__main__":
    main()
