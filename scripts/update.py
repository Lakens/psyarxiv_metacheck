# The scheduled run: lists PsyArXiv preprints with PsyArXiv's own API, sends
# each one's file to the SURF server for metacheck's checks, and saves the
# results in data/. GitHub runs it every hour (.github/workflows/update.yml).
# Uses only the Python standard library.
#
#   python scripts/update.py [--minutes 50] [--max 0] [--data-dir data] [--site-dir .]
#   python scripts/update.py --redo jc6rp_v1 qgef5_v2   (check these again; their
#                     files are overwritten)
#
# Order: preprints published since the last run first, newest first. When none
# is waiting, older ones, one day at a time going back, until BACKFILL_LIMIT
# older preprints have been sent to the server. A preprint is checked in the
# version that is its newest when it is checked; the reports on its older
# versions stay.
#
# Each preprint, named by its PsyArXiv id with its version (e.g. jc6rp_v1, as
# the OSF's ids did; PsyArXiv's own API gives the id and the version apart, so
# this script joins them the same way):
#   <site-dir>/<id>/index.html  the server's checklist report, so its address
#                     ends in the id as PsyArXiv's did; the font and logo it
#                     carries are linked to the site's identical copies
#   <data-dir>/papers/<id>.json.gz  the PsyArXiv details and everything the
#                     server returned except the report page (saved above),
#                     with the paper as converted (`paper`: its full text,
#                     sections, references, tables), which metacheck can read
#                     again
#
# Other files in the data folder:
#   index.json        one line per checked preprint, for the list of reports
#   tally.json        the numbers on the landing page
#   modules/<module>.json  the findings of one check in every preprint, for
#                     the page of examples per check (modules/index.html),
#                     because the full results are not on the website
#   state.json       where the run is: the newest preprint listed, the next
#                     older day to list, the preprints waiting, and those
#                     skipped or failed

import argparse
import base64
import collections
import datetime as dt
import glob
import gzip
import http.client
from html import escape as html_escape, unescape as html_unescape
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import zlib

import bluesky_posts
import mastodon_posts
import report_card
from test_surf_jobs import post_job, SERVER

# PsyArXiv's own read-only API (no key); moved here from next.psyarxiv.org,
# which now redirects to this address, on 2026-12-04.
PSYARXIV_SITE = "https://www.psyarxiv.org"
PSYARXIV = PSYARXIV_SITE + "/api/v1"
UA = "psyarxiv_metacheck (github.com/Lakens/psyarxiv_metacheck)"
# Two sites send preprints to the SURF server (this one and medrxiv_metacheck),
# each only when the server is idle. After its own job ends, a run waits
# REST_SECONDS before it sends the next one, and a waiting run asks the server
# every POLL_SECONDS; so the other site, waiting, gets its turn, and the two
# take turns. medrxiv_metacheck's update.py has the same two numbers.
REST_SECONDS = 60
POLL_SECONDS = 15
# A job is sent while fewer than SERVER_PLACES jobs run on the server (and
# none waits). Each site has at most OWN_JOBS jobs there. The server has 4 places
# since 18 November 2026; with 3 here the sites' jobs never take the fourth,
# which stays free for other people (Daniel, 18 November 2026). medrxiv_metacheck
# has the same.
SERVER_PLACES = 3
# A site keeps up to OWN_JOBS jobs on the server at once (Daniel, 24 December
# 2026: the server should be busy all the time; before, one job per site, and
# the server often stood idle). A run sends a job and goes on; every
# POLL_SECONDS it looks at its jobs, and saves and commits each result when
# its job ends. The rule above still holds for every job: with SERVER_PLACES
# 3 and 4 places on the server, one place stays free.
OWN_JOBS = 1                    # 1 since 25 December 2026 (Daniel: pace the OSF)
# When the OSF refuses or limits a check (a repository or preregistration
# check says the OSF did not answer, or that a key reached its limit), or the
# server reports a problem with its OSF key, no new check is sent for
# OSF_BRAKE_MINUTES (Daniel, 25 December 2026; until then only older
# preprints waited).
OSF_BRAKE_MINUTES = 60
# the checks the SURF server runs for its regular report; with run_code=true the
# server adds reproducibility_check, which runs the paper's code in the sandbox.
# ethics_check comes last: it reads the results of power, stat_p_exact,
# stat_check, repo_check, data_check and prereg_check (metacheck #695, point 18)
MODULES = ("power,marginal,prereg_check,ref_pubpeer,ref_retraction,"
           "ref_replication,stat_check,stat_p_exact,stat_p_nonsig,stat_effect_size,"
           "repo_check,code_check,data_check,codebook_check,scale_check,ethics_check")
FILE_TYPES = {"pdf": "application/pdf",
              "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
MAX_BYTES = 50 * 1024 ** 2      # the server refuses larger files (api.R MAX_UPLOAD_BYTES);
                                # PsyArXiv's API does not give a file's size beforehand, so
                                # this is checked after the file is downloaded
JOB_WAIT_MINUTES = 85           # the server stops a job after 70 minutes (60, and 10 for its report)
MAX_TRIES = 2                   # a preprint whose job fails is tried this often
# The preprint site itself not answering (HTTP 500 or higher, or no answer at
# all) is not a fault of the preprint, and neither is the SURF server
# restarting during a job (it restarts to install a new metacheck). On 3
# December 2026 PsyArXiv's website answered 500 for a while: 158 preprints
# used both tries within that outage and were listed as failed for good
# (psyarxiv_metacheck#14). Now such a preprint goes to the back of the queue
# without a try counted; after SOURCE_DOWN_STOP of them in a row the run
# stops until the next one; a preprint is listed as failed only when the site
# still does not answer for it SOURCE_DOWN_HOURS after the first time, and
# after at least SOURCE_DOWN_MIN times (Daniel, 9 December 2026).
SOURCE_DOWN_STOP = 3
SOURCE_DOWN_HOURS = 24
SOURCE_DOWN_MIN = 3
# the first RESTART_FREE restarts of the server during a preprint's job do
# not count as a try; later ones do, as the job itself may be their cause
RESTART_FREE = 2
RESTARTED = "The service restarted while the job was running"
# Going back is switched off (BACKFILL_LIMIT 0; Daniel, 25 December 2026:
# the OSF blocked our requests after many downloads; 10000 before). Older
# preprints already in the queue wait there until it is raised again.
# Earlier: Daniel, 24 December 2026; 1000 before.
BACKFILL_LIMIT = 0              # older preprints sent to the server, at most
# A result is current when metacheck CURRENT_FROM or newer made it, after
# CURRENT_SINCE: the moment that version was installed on the SURF server
# (the server keeps repo_check's `ownership` and `table_not_checked` since
# 17 November 2026). Older results are checked again (`rerun`), from the paper
# as converted that they hold and with the files their check downloaded (on
# pCloud), after new preprints and before older days; the page of totals counts
# only current results. Raise these two to check every preprint again after a
# later improvement of metacheck.
CURRENT_FROM = "0.6.0.10"
CURRENT_SINCE = "2026-12-15T00:00:00+00:00"   # the rerun of 15 December 2026 (rerun.py, then the hourly run on the server)
MAX_REQUEST = 495 * 1024 ** 2   # the server takes at most 500 MB in one request (api.R)
FIRST_DAY = dt.date(2016, 9, 1)  # PsyArXiv's first preprints
# files the report page carries inside it that the site has too
SHARED_FILES = {"font/ttf": "fonts/Cabin.ttf", "image/png": "images/logo.png"}


# Keys (passwords for paid services) that authors left in their files can end
# up in metacheck's result, and GitHub refuses to store a file that contains
# one. So everything saved is searched for keys, and each key found is
# replaced by KEY_REMOVED. The rules are those of the secret scanner
# betterleaks (https://github.com/betterleaks/betterleaks, MIT licence, (c) the
# betterleaks authors, who also made gitleaks), as collected in
# key_patterns.json by make_key_patterns.py, which says which rules are taken
# and why. Each rule is tried only on text that contains one of its
# keywords, as betterleaks does. Of a match, only the key is replaced: the
# rule's group for it, else its first group that found text, else all of it.
# A find is kept out, as betterleaks does, when it is less random than the
# rule asks (its minimum entropy) or is a placeholder (such as ${API_KEY}).
KEY_REMOVED = "[key removed]"
KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "key_patterns.json")
KEY_PATTERNS = None     # read on first use
KEY_IGNORE = None


def key_patterns():
    global KEY_PATTERNS, KEY_IGNORE
    if KEY_PATTERNS is None:
        with open(KEY_FILE, encoding="utf-8") as f:
            d = json.load(f)
        KEY_PATTERNS = [{"name": p["name"], "re": re.compile(p["regex"]), "keywords": p["keywords"],
                         "group": p.get("group"), "entropy": p.get("entropy")} for p in d["patterns"]]
        KEY_IGNORE = {"patterns": [re.compile(x) for x in d["ignore"]["patterns"]],
                      "texts": d["ignore"]["texts"]}
    return KEY_PATTERNS


def not_a_key(secret, p):
    # betterleaks' filters: too little entropy for this rule, or a placeholder
    e = p["entropy"]
    if e and (entropy(secret) <= e["min"] if e["strict"] else entropy(secret) < e["min"]):
        return True
    return (any(x.search(secret) for x in KEY_IGNORE["patterns"])
            or any(t in secret for t in KEY_IGNORE["texts"]))


def entropy(s):
    # Shannon entropy in bits per character, as betterleaks computes it
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in collections.Counter(s).values()) if n else 0


KEY_WINDOW = 5000   # characters searched on either side of a keyword


def windows(low, keywords):
    # the stretches of text within KEY_WINDOW characters of a keyword, joined
    # where they overlap. TruffleHog likewise tries a detector's patterns on
    # each piece of about 10,000 characters that contains one of its
    # keywords. It also keeps a long text fast: Python's searches are much
    # slower than those of Go, the language betterleaks is written in.
    if len(low) <= 2 * KEY_WINDOW:
        return [(0, len(low))] if any(k in low for k in keywords) else []
    spans = []
    for k in keywords:
        i = low.find(k)
        while i != -1:
            spans.append((max(0, i - KEY_WINDOW), min(len(low), i + len(k) + KEY_WINDOW)))
            i = low.find(k, i + 1)
    out = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def key_spans(text, patterns):
    # (start, end, pattern name) of each key the patterns find in text
    low = text.lower()
    spans = []
    for p in patterns:
        parts = windows(low, p["keywords"]) if p["keywords"] else [(0, len(text))]
        for a, b in parts:
            for m in p["re"].finditer(text, a, b):
                g = p["group"] or next((i for i in range(1, (m.re.groups or 0) + 1) if m.group(i)), 0)
                if not_a_key(m.group(g), p):
                    continue
                if m.end(g) > m.start(g):
                    spans.append((m.start(g), m.end(g), p["name"]))
    return spans


def remove_keys(obj, found):
    # obj (a result: dictionaries, lists, text) with every key in its text
    # replaced by KEY_REMOVED, in the names of dictionary entries too;
    # `found` counts the keys removed, by pattern
    # only the patterns with a keyword somewhere in obj, tried on each text.
    # The keywords are looked for text by text, not in obj written out as one
    # JSON text: for a result with thousands of files that text, and its
    # lowercase copy, did not fit in memory (PsyArXiv a7kdx_v9, 5,077 files,
    # MemoryError on 17 December 2026)
    all_patterns = key_patterns()
    wanted = {k for p in all_patterns for k in p["keywords"]}
    present = set()
    stack = [obj]
    while stack and present != wanted:
        x = stack.pop()
        if isinstance(x, str):
            low = x.lower()
            present.update(k for k in wanted - present if k in low)
        elif isinstance(x, dict):
            stack.extend(x.keys())
            stack.extend(x.values())
        elif isinstance(x, list):
            stack.extend(x)
    patterns = [p for p in all_patterns
                if not p["keywords"] or any(k in present for k in p["keywords"])]
    if not patterns:
        return obj

    def clean(text):
        spans = sorted(key_spans(text, patterns))
        if not spans:
            return text
        out, pos = [], 0
        for start, end, name in spans:
            if start < pos:              # inside a key already replaced
                if end > pos:
                    pos = end
                continue
            found[name] = found.get(name, 0) + 1
            out += [text[pos:start], KEY_REMOVED]
            pos = end
        return "".join(out) + text[pos:]

    def walk(x):
        if isinstance(x, str):
            return clean(x)
        if isinstance(x, list):
            return [walk(v) for v in x]
        if isinstance(x, dict):
            return {walk(k): walk(v) for k, v in x.items()}
        return x
    return walk(obj)


class ServerDown(Exception):
    pass


class NotStored(Exception):
    # GitHub could not be reached, or refused for another reason than a key
    pass


def get(url, raw=False, tries=4):
    url = urllib.parse.quote(url, safe=":/?&=[]%,._-~")
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=300) as r:
                data = r.read()
            return data if raw else json.loads(data)
        except urllib.error.HTTPError as e:
            if e.code == 404 or i == tries - 1:
                raise
            time.sleep(60 if e.code == 429 else 10)   # 429: asked to slow down
        except (urllib.error.URLError, TimeoutError):
            if i == tries - 1:
                raise
            time.sleep(10)


def list_all(query):
    # every preprint matching a /preprints listing query, following its pages
    out = []
    page_no = 1
    while True:
        page = get(f"{PSYARXIV}/preprints?{query}&per_page=100&page={page_no}")
        out += page["results"]
        if len(page["results"]) < 100:
            return out
        page_no += 1


def entry(p, source):
    return {"id": f'{p["id"]}_v{p["version"]}', "published": p["versionPostedAt"], "source": source}


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:   # the same on Windows
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, path)

# Each preprint's result is stored gzipped, as <papers_dir>/<id>.json.gz (since
# 18 November 2026): a result can be tens of MB as JSON (79.7 MB for the
# largest medRxiv one), close to GitHub's limit of 100 MB per file, and gzip
# makes results about 8 times smaller. Results stored before are plain
# <id>.json: convert_results() gzips them at the start of a run, and
# load_result() reads either. The gzip header holds no time or file name, so
# the same result always gives the same file.
def result_paths(papers_dir, osf_id):
    base = os.path.join(papers_dir, osf_id)
    return base + ".json.gz", base + ".json"


def load_result(papers_dir, osf_id, default=None):
    # the stored result (a dict), or `default` when there is none; when both a
    # gzipped and a plain file exist (a run of the older script wrote one after
    # the change), the one checked last
    found = []
    for path in result_paths(papers_dir, osf_id):
        try:
            opener = gzip.open if path.endswith(".gz") else open
            with opener(path, "rt", encoding="utf-8") as f:
                found.append(json.load(f))
        except FileNotFoundError:
            pass
    if not found:
        return default
    return max(found, key=lambda r: str(r.get("checked") or ""))


def save_result_file(papers_dir, osf_id, obj):
    # writes the result gzipped and removes a plain file of the same preprint
    gz, plain = result_paths(papers_dir, osf_id)
    data = (json.dumps(obj, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    tmp = gz + ".tmp"
    with open(tmp, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as f:
        f.write(data)
    os.replace(tmp, gz)
    if os.path.exists(plain):
        os.remove(plain)


def convert_results(papers_dir):
    # gzips every result still stored as plain JSON; returns how many
    n = 0
    for plain in sorted(glob.glob(os.path.join(papers_dir, "*.json"))):
        osf_id = os.path.basename(plain)[:-len(".json")]
        save_result_file(papers_dir, osf_id, load_result(papers_dir, osf_id))
        n += 1
    return n


def split_id(osf_id):
    base, _, v = osf_id.partition("_v")
    return base, int(v) if v.isdigit() else 1


def reported(index, osf_id):
    # this version, or a newer version of the same preprint, has a report
    base, version = split_id(osf_id)
    return any(p["base_id"] == base and p["version"] >= version for p in index.values())


def version_key(v):
    # "0.4.4.5" as (0, 4, 4, 5), to compare versions; () when there is none
    return tuple(int(x) for x in re.findall(r"\d+", str(v or "")))


def is_current(result):
    # made by metacheck CURRENT_FROM or newer, on the server as it is since
    # CURRENT_SINCE (see there)
    checked = dt.datetime.fromisoformat(result.get("checked") or "2000-01-01T00:00:00+00:00")
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=dt.timezone.utc)
    return (version_key(result.get("metacheck_version")) >= version_key(CURRENT_FROM)
            and checked >= dt.datetime.fromisoformat(CURRENT_SINCE))


def queue_reruns(state, index, papers_dir):
    # every checked preprint whose result is not current, newest first, after
    # the new preprints (and --redo) at the front of the queue and before the
    # older ones; not those already waiting, nor those whose new check failed
    # (`rerun_failed`). Returns how many were added.
    waiting = {q["id"] for q in state["queue"]}
    todo = []
    for osf_id, line in index.items():
        if osf_id in waiting or osf_id in state["rerun_failed"]:
            continue
        result = load_result(papers_dir, osf_id)
        if result and not is_current(result):
            todo.append({"id": osf_id, "published": line.get("published"), "source": "rerun"})
    todo.sort(key=lambda q: q["published"] or "", reverse=True)
    front = 0
    while front < len(state["queue"]) and state["queue"][front]["source"] in ("new", "redo"):
        front += 1
    state["queue"][front:front] = todo
    return len(todo)


# A repository's platform sometimes does not answer while a paper is checked
# (the OSF gave "HTTP 500" for both repositories of y56mv_v1 on 4 December
# 2026, and answered normally the next day; 8 of the first 1,994 results).
# Metacheck then says so in the report ("the OSF API did not answer"), and
# the report describes none of that repository's files. Such a preprint is
# checked again by itself, as with --redo: at the start of a run, when its
# check is at least AGAIN_HOURS old, and at most AGAIN_TRIES times. It is
# recognised by NO_ANSWER in the summary of the repository or preregistration
# check; other reasons a repository could not be read (private, not found)
# are not passing ones and are left as they are. A key that reached its
# request limit counts as no answer ("API rate limit exhausted"; Daniel,
# 6 December 2026): the SURF server's OSF key reached the OSF's limit that
# day while seven sites sent checks. AGAIN_SEARCH is raised when NO_ANSWER
# gets new wording: the stored results are then searched again once.
# state.json keeps them under `again`: {id: {"tries", "checked", "why"}}; an
# entry goes when a later check has no such line, and stays, with all its
# tries used, when the platform never answered (watch.py reports those).
NO_ANSWER = ("did not answer", "API rate limit exhausted")
AGAIN_HOURS = 6
AGAIN_TRIES = 2
AGAIN_SEARCH = 2                # 1: "did not answer" only (5 December 2026)


def unanswered(modules):
    # the lines of the repository and preregistration checks' summaries that
    # say a platform did not answer, or a key reached its request limit
    out = []
    for name in ("repo_check", "prereg_check"):
        text = str((modules.get(name) or {}).get("summary_text") or "")
        out += [line.strip(" -")[:300] for line in text.splitlines()
                if any(words in line for words in NO_ANSWER)]
    return out


def plan_again(state, osf_id, modules, checked=None):
    # after a check: notes the preprint for another check when a platform did
    # not answer, and drops the note when all answered
    again = state.setdefault("again", {})
    found = unanswered(modules)
    osf = [line for line in found if "osf" in line.lower()]
    if osf:
        osf_brake(state, osf[0])
    if not found:
        again.pop(osf_id, None)
        return
    note = again.setdefault(osf_id, {"tries": 0})
    note["checked"] = checked or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    note["why"] = found[0]
    print(f"{osf_id}: a platform did not answer; "
          + (f"checked again in {AGAIN_HOURS} hours or later" if note["tries"] < AGAIN_TRIES
             else "not checked again (all tries used)"), flush=True)


def queue_again(state, index, papers_dir):
    # puts the preprints noted by plan_again() at the front of the queue, as
    # --redo does. The first time (no `again` in the state yet), and when
    # AGAIN_SEARCH was raised, the results stored before are searched for
    # them. Returns how many were added.
    if state.get("again_search", 1 if "again" in state else 0) < AGAIN_SEARCH:
        state.setdefault("again", {})
        state["again_search"] = AGAIN_SEARCH
        for osf_id in index:
            if osf_id in state["again"]:
                continue
            result = load_result(papers_dir, osf_id) or {}
            if unanswered(result.get("modules") or {}):
                state["again"][osf_id] = {"tries": 0, "checked": result.get("checked"),
                                          "why": unanswered(result["modules"])[0]}
    waiting = {q["id"] for q in state["queue"]}
    now = dt.datetime.now(dt.timezone.utc)
    n = 0
    for osf_id, note in state["again"].items():
        if note["tries"] >= AGAIN_TRIES or osf_id in waiting or osf_id not in index:
            continue
        checked = dt.datetime.fromisoformat(note.get("checked") or "2000-01-01T00:00:00+00:00")
        if checked.tzinfo is None:
            checked = checked.replace(tzinfo=dt.timezone.utc)
        if now - checked < dt.timedelta(hours=AGAIN_HOURS):
            continue
        note["tries"] += 1
        state["queue"].insert(0, {"id": osf_id, "published": None, "source": "redo"})
        n += 1
    return n


def known(state, index, osf_id):
    # waiting, skipped, failed, or reported
    if osf_id in state["skipped"] or osf_id in state["failed"]:
        return True
    if any(q["id"] == osf_id for q in state["queue"]):
        return True
    return reported(index, osf_id)


def list_new(state, index):
    # preprints posted since the newest one listed, newest first, before the
    # preprints already waiting. PsyArXiv's date filter takes whole days, not
    # a moment, so this asks for every preprint from the day of the newest
    # one listed onwards and drops those already known (also catches a
    # preprint whose version went up since, which keeps the same date).
    # Returns PsyArXiv's records of the preprints posted since, for the
    # announcements on Mastodon (mastodon_posts.py).
    if state["newest"] is None:
        page = get(f"{PSYARXIV}/preprints?per_page=1&sort=newest")
        state["newest"] = page["results"][0]["versionPostedAt"]
        state["backfill_day"] = state["newest"][:10]
        return []
    new = list_all(f"from={state['newest'][:10]}&sort=newest")
    new = [p for p in new if p["versionPostedAt"] > state["newest"]]
    if not new:
        return []
    posted_since = new
    state["newest"] = max(p["versionPostedAt"] for p in new)
    new = [p for p in new if not known(state, index, f'{p["id"]}_v{p["version"]}')]
    new.sort(key=lambda p: p["versionPostedAt"], reverse=True)
    state["queue"] = [entry(p, "new") for p in new] + state["queue"]
    return posted_since


def list_older_day(state, index):
    # all preprints posted on the next older day, newest first, after the
    # preprints already waiting; False when there is no older day left
    day = dt.date.fromisoformat(state["backfill_day"])
    if day < FIRST_DAY:
        return False
    found = list_all(f"from={day}&to={day}&sort=newest")
    found = [p for p in found if not known(state, index, f'{p["id"]}_v{p["version"]}')]
    found.sort(key=lambda p: p["versionPostedAt"], reverse=True)
    state["queue"] += [entry(p, "older") for p in found]
    state["backfill_day"] = str(day - dt.timedelta(days=1))
    return True


def send_job(name, data, ctype, downloaded=None, crate_name=None):
    # a check returns the JSON result; report=true adds the report page
    # (report_html), paper=true the paper as converted (`paper`: its full text,
    # sections, references, tables, ..., as metacheck reads it). With pCloud
    # (pcloud_on()), keep_files=true: the server also keeps what the checks
    # downloaded and the folders the code ran in, as a .zip, fetched by
    # job_outcome(). downloaded: the .zip an earlier check kept (bytes), whose
    # files the server uses instead of fetching them again. With pCloud also
    # rocrate=true: the server describes the files of the preprint's
    # repositories in an RO-Crate (with the scales in the data), named
    # crate_name (fetch_crate()). A server that does not know `rocrate`
    # returns none. Returns the job's id and None, or None and the reason the
    # server refused the file; raises ServerDown when it cannot be reached.
    fields = {"kind": "check", "report": "true", "paper": "true", "report_type": "checklist",
              "modules": MODULES, "run_code": "true", "crossref": "true",
              # these checks may use the server's language model too, besides
              # power (only gpt-oss:120b; otherwise they work by rules). A
              # server that does not know this field ignores it
              "llm_checks": "stat_p_nonsig,ethics_check"}
    if pcloud_on():
        fields["keep_files"] = "true"
        fields["rocrate"] = "true"
        if crate_name:
            fields["rocrate_name"] = crate_name
    # the sites' own OSF key (OSF_PAT, a GitHub secret; Daniel, 7 December
    # 2026): the OSF requests of the check count against its account, not
    # against the server's key, which stays for the website's visitors (the
    # server's key reached the OSF's limit on 6 and 7 December). The server
    # keeps it in memory for this job only (surf-research-cloud, api.R)
    if os.environ.get("OSF_PAT"):
        fields["key_osf"] = os.environ["OSF_PAT"]
    try:
        job = post_job(fields, file=(name, data, ctype), downloaded=downloaded)
    except urllib.error.HTTPError as e:
        if e.code >= 500:
            raise ServerDown(f"the server answered {e.code}")
        return None, f"the server refused the file ({e.code}): {e.read().decode(errors='replace')[:300]}"
    except (urllib.error.URLError, TimeoutError) as e:
        raise ServerDown(str(e))
    remember_job(job["id"], crate_name)
    return job["id"], None


def job_outcome(job_id, sent):
    # None while the job runs; once it has ended, its result, an error, and
    # what the server said about the kept files (its `files`, with `zip`:
    # where the .zip was saved, or `error`, and the crate, fetch_crate()).
    # sent: when it was sent (time.time()). Raises ServerDown when the server
    # cannot be reached, and JobStuck (a ServerDown) when the job still runs
    # JOB_WAIT_MINUTES after it was sent.
    try:
        status = get(f"{SERVER}/jobs/{job_id}")
    except (urllib.error.URLError, TimeoutError) as e:
        raise ServerDown(str(e))
    if status.get("status") == "done":
        result = get(f"{SERVER}/jobs/{job_id}/result")
        kept = fetch_crate(job_id, status, fetch_kept_files(job_id, status)) if pcloud_on() else None
        forget_job(job_id)
        return result, None, kept
    if status.get("status") == "failed":
        forget_job(job_id)
        return None, status.get("error") or "the job failed", None
    if time.time() - sent > JOB_WAIT_MINUTES * 60:
        raise JobStuck(f"job {job_id} still running after {JOB_WAIT_MINUTES} minutes")
    return None


class JobStuck(ServerDown):
    # a job still running JOB_WAIT_MINUTES after it was sent; the main loop
    # sets it aside (it stays in CURRENT_JOB, so its preprint is not sent
    # again beside it, and counts as one of this site's jobs until it ends)
    pass


def run_job(name, data, ctype, downloaded=None, crate_name=None):
    # send_job() and then wait for its outcome (job_outcome()): one job, from
    # start to end
    job_id, error = send_job(name, data, ctype, downloaded, crate_name)
    if error:
        return None, error, None
    sent = time.time()
    while True:
        time.sleep(POLL_SECONDS)
        out = job_outcome(job_id, sent)
        if out is not None:
            return out


def fetch_kept_files(job_id, status):
    # the .zip of a job with keep_files, saved in a temporary file (deleted
    # once it is on pCloud, store_on_pcloud()); the server keeps it one hour
    kept = dict(status.get("files") or {"status": "not given"})
    if not status.get("files_url"):
        return kept
    fd, path = tempfile.mkstemp(suffix=".zip")
    try:
        req = urllib.request.Request(f"{SERVER}/jobs/{job_id}/files", headers={"User-Agent": UA})
        with os.fdopen(fd, "wb") as f, urllib.request.urlopen(req, timeout=900) as r:
            shutil.copyfileobj(r, f, 1 << 20)
        kept["zip"] = path
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
        # (HTTPException: a download cut off part-way, IncompleteRead, is no OSError)
        os.remove(path)
        kept["error"] = f"could not fetch the .zip from the server: {e}"
    return kept


def fetch_crate(job_id, status, kept):
    # the .zip of the RO-Crate of a job with rocrate (ro-crate-metadata.json,
    # each scale as openscales/<code>/<code>.osd, and parts.rds, from which
    # metacheck writes the crate again without the files), saved in a temporary
    # file (deleted once it is on pCloud, store_on_pcloud()). Added to `kept`:
    # `rocrate`, what the server said about it (its status, size and numbers of
    # files and scales, or `error`), and `crate_zip`, where the .zip was saved.
    kept["rocrate"] = dict(status.get("rocrate") or {"status": "not given"})
    if not status.get("rocrate_url"):
        return kept
    fd, path = tempfile.mkstemp(suffix=".zip")
    try:
        req = urllib.request.Request(f"{SERVER}/jobs/{job_id}/rocrate", headers={"User-Agent": UA})
        with os.fdopen(fd, "wb") as f, urllib.request.urlopen(req, timeout=300) as r:
            shutil.copyfileobj(r, f, 1 << 20)
        kept["crate_zip"] = path
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
        # (HTTPException: a download cut off part-way, IncompleteRead, is no OSError)
        os.remove(path)
        kept["rocrate"]["error"] = f"could not fetch the .zip from the server: {e}"
    return kept


# ── Storing the files on pCloud ───────────────────────────────────────────────
# With the secrets PCLOUD_TOKEN and PCLOUD_HOST (set by scripts/pcloud_login.py
# in medrxiv_metacheck, run once by hand), each checked preprint's file, and
# the .zip of what the checks downloaded from its repositories and the folders
# its code ran in (keep_files), are put in PCLOUD_FOLDER/<id>/ on Daniel's
# pCloud (P:\metacheck_downloads), and next to them the files of the RO-Crate
# the server wrote (rocrate): ro-crate-metadata.json, openscales/ and
# parts.rds. Without the secrets nothing is stored there.
# A file pCloud already has is replaced (pCloud keeps the old one as a
# revision). A failed upload does not stop the report; the preprint is listed
# in state.json under `not_stored`.
PCLOUD_FOLDER = "/metacheck_downloads/psyarxiv"


class PcloudError(Exception):
    pass


def pcloud_on():
    return bool(os.environ.get("PCLOUD_TOKEN") and os.environ.get("PCLOUD_HOST"))


def pcloud_call(method, params, body=None, headers=None, timeout=120):
    # the key goes in the address, which is never printed
    url = (f"https://{os.environ['PCLOUD_HOST']}/{method}?"
           + urllib.parse.urlencode(dict(params, access_token=os.environ["PCLOUD_TOKEN"])))
    req = urllib.request.Request(url, data=body, headers=dict(headers or {}, **{"User-Agent": UA}),
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        res = json.load(r)
    if res.get("result") != 0:
        raise PcloudError(f"{method}: pCloud answered {res.get('result')} {res.get('error')}")
    return res


def pcloud_upload(folder, name, data=None, path=None):
    # one file, sent in parts (a .zip can be 1 GB) as the form pCloud's
    # uploadfile reads; nopartial: a file that did not arrive whole is not kept
    boundary = uuid.uuid4().hex
    safe = re.sub(r'["\r\n\\]', "_", name)
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n").encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    size = len(data) if data is not None else os.path.getsize(path)

    def body():
        yield head
        if data is not None:
            yield data
        else:
            with open(path, "rb") as f:
                while chunk := f.read(1 << 20):
                    yield chunk
        yield tail

    pcloud_call("uploadfile", {"path": folder, "nopartial": 1}, body(),
                {"Content-Type": f"multipart/form-data; boundary={boundary}",
                 "Content-Length": str(len(head) + size + len(tail))}, timeout=1800)


def pcloud_fetch(path, limit):
    # the bytes of a file on pCloud; None (with the reason printed) when it is
    # larger than `limit` bytes or cannot be fetched
    try:
        size = pcloud_call("stat", {"path": path})["metadata"]["size"]
        if size > limit:
            print(f"{path}: {size // 1024 ** 2} MB, too large to send with the check; "
                  "its files are downloaded again", flush=True)
            return None
        link = pcloud_call("getfilelink", {"path": path})
        req = urllib.request.Request(f"https://{link['hosts'][0]}{link['path']}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=1800) as r:
            return r.read()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, PcloudError) as e:
        print(f"{path}: could not be fetched from pCloud ({e}); its files are downloaded again", flush=True)
        return None


def pcloud_store_crate(folder, crate_path):
    # every file in the .zip of an RO-Crate (fetch_crate()), put in `folder`
    # under its own path; the folders in it (openscales/<code>/) are made
    # first. The openscales folder of an earlier crate is removed before that
    # (Daniel, 13 December 2026: only the newest crate is needed), so that a
    # scale that is no longer found leaves no file behind; pCloud's answer
    # 2005 means there was none. Every file is unpacked before anything is
    # removed: a .zip that is damaged (zipfile.BadZipFile, or zlib.error for a
    # file inside it) leaves the earlier crate as it is. Returns the paths
    # stored.
    files = []
    with zipfile.ZipFile(crate_path) as z:
        for info in z.infolist():
            parts = [p for p in info.filename.split("/") if p not in ("", ".")]
            if info.is_dir() or not parts or ".." in parts or len(parts) > 4:
                continue
            files.append((parts, z.read(info)))
    try:
        pcloud_call("deletefolderrecursive", {"path": f"{folder}/openscales"})
    except PcloudError as e:
        if " 2005 " not in str(e):
            raise
    stored, made = [], set()
    for parts, content in files:
        sub = folder
        for p in parts[:-1]:
            sub = f"{sub}/{p}"
            if sub not in made:
                pcloud_call("createfolderifnotexists", {"path": sub})
                made.add(sub)
        pcloud_upload(sub, parts[-1], data=content)
        stored.append("/".join(parts))
    return stored


def store_on_pcloud(osf_id, name, data, kept):
    # the preprint's file (data: None when it is already there, as for a
    # rerun), the kept .zip and the files of the RO-Crate in
    # PCLOUD_FOLDER/<osf_id>/; returns what is stored there (for the result
    # file), or raises PcloudError when the preprint's file or the .zip could
    # not be stored. The crate is stored after them, with tries of its own: a
    # crate that cannot be stored neither sends the .zip again nor makes the
    # preprint count as not stored; what is returned then has `rocrate_error`.
    # The temporary files of the two .zips are deleted either way.
    folder = f"{PCLOUD_FOLDER}/{osf_id}"
    kept = dict(kept or {})
    zip_path = kept.pop("zip", None)
    crate_path = kept.pop("crate_zip", None)
    crate_files = crate_error = None
    failures = (urllib.error.URLError, TimeoutError, OSError, ValueError, PcloudError)
    try:
        for attempt in range(3):
            try:
                pcloud_call("createfolderifnotexists", {"path": folder})
                if data is not None:
                    pcloud_upload(folder, name, data=data)
                if zip_path:
                    pcloud_upload(folder, "files.zip", path=zip_path)
                break
            except failures as e:
                if attempt == 2:
                    raise PcloudError(str(e)) from None
                time.sleep(30)
        for attempt in range(3 if crate_path else 0):
            try:
                crate_files = pcloud_store_crate(folder, crate_path)
                crate_error = None
                break
            except (zipfile.BadZipFile, zlib.error) as e:
                crate_error = f"the server's .zip of the crate cannot be read: {e}"
                break
            except failures as e:
                crate_error = str(e)[:300]
                if attempt < 2:
                    time.sleep(30)
        if crate_error:
            print(f"{osf_id}: its RO-Crate is not stored on pCloud: {crate_error}", flush=True)
    finally:
        if zip_path:
            os.remove(zip_path)
        if crate_path:
            os.remove(crate_path)
    stored = {"folder": folder, "preprint_file": name,
              "files_zip": "files.zip" if zip_path else None, "kept_files": kept,
              "rocrate_files": crate_files}
    if crate_error:
        stored["rocrate_error"] = crate_error
    return stored


# Up to OWN_JOBS jobs of this site on the server (see SERVER_PLACES): the
# jobs this script has there are kept in <data-dir>/current_job.json (committed
# with the data, so the next run sees them, even when GitHub stopped this one),
# as {"jobs": {job id: {"id": preprint, "sent": time}}}. A job of an earlier
# run that is still there counts as one of this site's jobs until it ends.
CURRENT_JOB = os.path.join("data", "current_job.json")   # set in main()


LAST_JOB_END = 0.0      # when this run's last job ended (time.time()); see REST_SECONDS
OUR_JOBS = set()        # the ids of this run's jobs on the server


def recorded_jobs():
    # the jobs in CURRENT_JOB; a file written before 24 December 2026 holds
    # one job as {"id": ..., "sent": ...}
    rec = load(CURRENT_JOB, {})
    if "jobs" in rec:
        return dict(rec["jobs"])
    return {rec["id"]: {"id": None, "sent": rec.get("sent")}} if rec.get("id") else {}


def remember_job(job_id, osf_id=None):
    OUR_JOBS.add(job_id)
    jobs = recorded_jobs()
    jobs[job_id] = {"id": osf_id, "sent": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    save(CURRENT_JOB, {"jobs": jobs})


def forget_job(job_id):
    global LAST_JOB_END
    LAST_JOB_END = time.time()
    OUR_JOBS.discard(job_id)
    jobs = recorded_jobs()
    jobs.pop(job_id, None)
    save(CURRENT_JOB, {"jobs": jobs} if jobs else {})


def server_idle():
    # True when the server answers, runs fewer than SERVER_PLACES jobs and
    # has none waiting, and this site has fewer than OWN_JOBS jobs there (this
    # run's, and those left by an earlier run that are still there; their
    # record is cleared once they have finished); False otherwise, also when
    # it cannot be reached. False too in the REST_SECONDS after one of this
    # run's jobs ended, so that the other sites' runs get their turn. A
    # problem with the server's OSF key starts the OSF brake (osf_brake()), and
    # gives False.
    if time.time() - LAST_JOB_END < REST_SECONDS:
        return False
    try:
        if len(OUR_JOBS) + previous_jobs_running() >= OWN_JOBS:
            return False
        health = get(f"{SERVER}/health", tries=1)
    except (urllib.error.URLError, TimeoutError, ValueError):
        return False
    osf = [p for p in health.get("key_problems") or [] if isinstance(p, dict) and p.get("service") == "osf"]
    if osf:
        # no new check while the OSF brake is on (Daniel, 25 December 2026)
        osf_brake(STATE, f"the server's OSF key: {osf[0].get('problem') or osf[0].get('message')}")
        return False
    return (health.get("status") == "ok" and (health.get("jobs_running") or 0) < SERVER_PLACES
            and not health.get("jobs_waiting"))


STATE = {}      # the run's state (main()), for osf_brake() from server_idle()


def osf_brake(state, why):
    # older preprints wait OSF_BRAKE_MINUTES from now (state["osf_brake"])
    if state is None:
        return
    until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=OSF_BRAKE_MINUTES)
    if not state.get("osf_brake") or state["osf_brake"]["until"] < until.isoformat(timespec="seconds"):
        if not osf_brake_left(state):
            print(f"The OSF refused or limited a request ({why[:200]}); older preprints wait "
                  f"{OSF_BRAKE_MINUTES} minutes.", flush=True)
        state["osf_brake"] = {"until": until.isoformat(timespec="seconds"), "why": why[:300]}


def osf_brake_left(state):
    # seconds older preprints still wait for the OSF (0: none)
    brake = (state or {}).get("osf_brake")
    if not brake:
        return 0
    left = (dt.datetime.fromisoformat(brake["until"]) - dt.datetime.now(dt.timezone.utc)).total_seconds()
    return max(0, int(left))


def pause(stop_at, seconds):
    # waits `seconds`, but not past stop_at; False when the run's time is up
    left = stop_at - time.time()
    if left <= 0:
        return False
    time.sleep(min(seconds, left))
    return time.time() < stop_at


def previous_jobs_running():
    # how many jobs of an earlier run are still on the server; the record of
    # those that ended is cleared
    jobs = recorded_jobs()
    left = 0
    for job_id in [j for j in jobs if j not in OUR_JOBS]:
        try:
            status = get(f"{SERVER}/jobs/{job_id}")
        except urllib.error.HTTPError as e:
            if e.code != 404:                # 404: finished over an hour ago: gone
                raise
            status = {"status": "done"}
        if status.get("status") in ("done", "failed"):
            jobs = recorded_jobs()
            jobs.pop(job_id, None)
            save(CURRENT_JOB, {"jobs": jobs} if jobs else {})
        else:
            left += 1
    return left


def drop_converter_note(html):
    # the line the server puts at the top of a report saying what converted
    # the file (worker.R, .add_converter_note()); the converter is kept in the
    # result file (`converter`)
    return re.sub(r'<div class="metacheck-converter"[^>]*>.*?</div>', "", html, count=1, flags=re.S)


def full_text_html(paper):
    # the paper's text as metacheck read it (the converted paper's `text`, one
    # row per sentence), as a folded block like the report's own: each
    # section's heading, then its paragraphs. Headings of sections without
    # text of their own (such as "Methods" above "Data") are kept, in order.
    rows = (paper or {}).get("text") or []
    if not rows:
        return ""
    headers = {}
    for s in (paper.get("section") or []):
        try:
            headers[int(s["section_id"])] = s.get("header") or ""
        except (KeyError, TypeError, ValueError):
            pass
    out, para, last_sec, last_par = [], [], None, None

    def end_paragraph():
        if para:
            out.append("<p>" + html_escape(" ".join(para)) + "</p>")
            para.clear()

    for r in rows:
        try:
            sec = int(r.get("section_id"))
        except (TypeError, ValueError):
            sec = last_sec
        if sec != last_sec and sec is not None:
            end_paragraph()
            # going forward: also the headings of the sections in between
            first = last_sec + 1 if last_sec is not None and sec > last_sec else sec
            for s in range(first, sec + 1):
                if headers.get(s):
                    out.append("<h3>" + html_escape(headers[s]) + "</h3>")
            last_sec, last_par = sec, None
        if r.get("paragraph_id") != last_par:
            end_paragraph()
            last_par = r.get("paragraph_id")
        if r.get("text"):
            para.append(str(r["text"]))
    end_paragraph()
    return ('<details id="full-text">\n<summary>\nFull text\n</summary>\n<div class="fold">\n'
            + "\n".join(out) + "\n</div>\n</details>\n")


def add_full_text(html, paper):
    # the full text as the last folded block of the report's "More detail"
    # section (before the two closing </div>s ahead of the footer); before the
    # footer when the page is laid out differently. Once only.
    block = full_text_html(paper)
    if not block or 'id="full-text"' in html:
        return html
    new, n = re.subn(r"(</div>\s*</div>\s*<footer>)", lambda m: block + m.group(1), html, count=1)
    if n == 0:
        new, n = re.subn(r"(<footer>|</body>)", lambda m: block + m.group(1), html, count=1)
    return new


BACK_STYLE = ('<style>.back-to-main{display:inline-block;padding:4px 12px;border:1px solid var(--green,#2F6F1C);'
              'border-radius:3px;background:#fff;color:var(--green,#2F6F1C);font-size:0.9rem;font-weight:600;'
              'text-decoration:none}.back-to-main:hover{background:var(--green,#2F6F1C);color:#fff}'
              '.back-bar{max-width:900px;margin:14px auto 0;padding:0 16px}'
              '@media print{.back-bar{display:none}}</style>')
BACK_BAR = ('<p class="back-bar"><a class="back-to-main" id="back-to-main" href="../">'
            '← Back to the main page</a></p>')


def add_way_back(html):
    # a link to the site's main page above the report's title, and the
    # Metacheck logo (the first logo in the header) as a link there too. Once only.
    if 'id="back-to-main"' not in html:
        html = re.sub(r"</head>", lambda m: BACK_STYLE + m.group(0), html, count=1)
        html = re.sub(r"<body[^>]*>", lambda m: m.group(0) + BACK_BAR, html, count=1)
    if 'class="logo-home"' not in html:
        html = re.sub(r'(<div class="logos">\s*)(<img[^>]*>)',
                      lambda m: m.group(1) + '<a class="logo-home" href="../" aria-label="Back to the main page">'
                      + m.group(2) + "</a>", html, count=1)
    return html


# The checklist report called a yellow result "To improve"; "To check" says
# better that it may well be fine (Daniel, 8 November 2026; metacheck says so
# itself from version 0.4.3.20, scienceverse/metacheck#618). Only the label's
# three places in the markup: the heading, each check's tag, and the count at
# the top, so text quoted from a paper or its data is left as it is.
OLD_LABEL = [
    (re.compile(r'(<h[1-6] id="improve">)To improve'), r"\1To check"),
    (re.compile(r'(<span class="tag improve">)To improve(</span>)'), r"\1To check\2"),
    (re.compile(r'(<span class="count improve[^"]*"><b>\d+</b><span>)to improve(</span>)'), r"\1to check\2"),
]


def relabel(html):
    for pattern, new in OLD_LABEL:
        html = pattern.sub(new, html)
    return html


def has_old_label(html):
    return any(pattern.search(html) for pattern, _ in OLD_LABEL)


# A check shown as one line (for information, fine, not applicable) said only
# what was found ("We found 1 preregistration."), while its details, such as
# the preregistration's link, are folded under "More detail" by the same title
# (Daniel, 5 December 2026). The line's title becomes a link to them, as
# metacheck does itself once scienceverse/metacheck#762 is in its version.
# Matched by title, as written in the page: a check whose folded details have
# a title of their own keeps its line as it is.
ROW_TITLE = re.compile(r'(<div class="t">\s*<p>)(.*?)(</p>)', re.S)
FOLD_TITLE = re.compile(r"<details>(\s*<summary>\s*)(.*?)(\s*</summary>)", re.S)


def same_title(s):
    return " ".join(s.split())


def link_details(html):
    more = html.find('<div class="more">')
    if more < 0 or 'href="#detail-' in html:
        return html
    folds, k = {}, 0
    for m in FOLD_TITLE.finditer(html, more):
        k += 1
        while f'id="detail-{k}"' in html:
            k += 1
        folds.setdefault(same_title(m.group(2)), []).append((m, f"detail-{k}"))
    used = []

    def link(m):
        waiting = folds.get(same_title(m.group(2)))
        if not waiting:
            return m.group(0)
        fold, id_ = waiting.pop(0)
        used.append((fold, id_))
        return f'{m.group(1)}<a href="#{id_}">{m.group(2)}</a>{m.group(3)}'

    top = ROW_TITLE.sub(link, html[:more])
    rest = html[more:]
    for fold, id_ in sorted(used, key=lambda u: u[0].start(), reverse=True):
        at = fold.start() - more
        rest = rest[:at] + f'<details id="{id_}">' + rest[at + len("<details>"):]
    return top + rest


def needs_detail_links(html):
    return link_details(html) != html


SITE_NAME = "PsyArXiv"


def add_source_link(html, preprint):
    # a link to the preprint at the end of the line below the report's title
    # (Daniel, 28 December 2026). Once only.
    if not preprint or 'id="preprint-link"' in html:
        return html
    # built from the id and version, as PsyArXiv's DOIs do: the stored address
    # is the OSF's, which PsyArXiv does not give for its newest preprints and
    # which names the wrong version for two others (q2jt7_v2, zk5ps_v2)
    base, version = split_id(preprint["osf_id"])
    url = f"{PSYARXIV_SITE}/preprint/{base}/v{version}"
    link = f' · <a id="preprint-link" href="{html_escape(url)}">Read the preprint on {SITE_NAME}</a>'
    return re.sub(r'(<p class="meta">.*?)(\s*</p>)', lambda m: m.group(1) + link + m.group(2),
                  html, count=1, flags=re.S)


def decorate_page(html, paper, preprint=None):
    # this site's changes to the server's report page
    return add_source_link(link_details(relabel(add_way_back(add_full_text(drop_converter_note(html), paper)))), preprint)


def refresh_pages(site_dir, data_dir):
    # gives every report page this site's changes it does not have yet (such
    # as pages made before a change to this script); returns how many changed
    changed = 0
    for path in glob.glob(os.path.join(site_dir, "*_v*", "index.html")):
        with open(path, encoding="utf-8", newline="") as f:
            html = f.read()
        if ('id="back-to-main"' in html and 'class="logo-home"' in html and 'id="full-text"' in html
                and not has_old_label(html) and not needs_detail_links(html)):
            continue
        osf_id = os.path.basename(os.path.dirname(path))
        record = load_result(os.path.join(data_dir, "papers"), osf_id, {})
        new = decorate_page(html, record.get("paper"), record.get("preprint"))
        if new != html:
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(new)
            changed += 1
    return changed


def save_page(html, site_dir, osf_id, paper=None, preprint=None):
    # the report page in <site_dir>/<osf_id>/index.html; a font or image it
    # carries inside it is linked to the site's copy when the two are the same
    # file, byte for byte, and kept inside the page otherwise
    def link(m):
        rel = SHARED_FILES.get(m.group(1))
        if rel:
            with open(os.path.join(site_dir, rel), "rb") as f:
                if base64.b64decode(m.group(2)) == f.read():
                    return "../" + rel
        return m.group(0)
    html = re.sub(r"data:(font/ttf|image/png);base64,([A-Za-z0-9+/=]+)", link, html)
    html = decorate_page(html, paper, preprint)
    folder = os.path.join(site_dir, osf_id)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "index.html"), "w", encoding="utf-8", newline="\n") as f:
        f.write(html)


def fail(state, osf_id, error, rerun=False):
    # one more failed try; after MAX_TRIES the preprint is listed as failed,
    # or, for a check again (rerun) that keeps the earlier result, under
    # rerun_failed
    restarts = state.setdefault("restarts", {})
    if str(error).startswith(RESTARTED) and restarts.get(osf_id, 0) < RESTART_FREE:
        restarts[osf_id] = restarts.get(osf_id, 0) + 1
        state["tries"].setdefault(osf_id, 0)     # so it stays in the queue
        print(f"{osf_id}: the server restarted during its job ({restarts[osf_id]} of "
              f"{RESTART_FREE} times that do not count as a try)", flush=True)
        return "failed"
    state["tries"][osf_id] = state["tries"].get(osf_id, 0) + 1
    print(f"{osf_id}: failed (try {state['tries'][osf_id]}): {error}", flush=True)
    if state["tries"][osf_id] >= MAX_TRIES:
        state["rerun_failed" if rerun else "failed"][osf_id] = error
        del state["tries"][osf_id]
    return "failed"


def is_source_down(e):
    # the preprint site (or the server, fetching a result) gave HTTP 500 or
    # higher, or no answer at all: an outage, not a fault of the preprint
    if isinstance(e, urllib.error.HTTPError):
        return e.code >= 500
    return isinstance(e, (urllib.error.URLError, TimeoutError))


def source_down(state, item, e):
    # The site did not answer for the item at the front of the queue. Returns
    # "later" (no try counted; the run loop moves it to the back) or "failed"
    # (listed as failed: see SOURCE_DOWN_HOURS; the run loop takes it off).
    now = dt.datetime.now(dt.timezone.utc)
    note = state.setdefault("source_down", {}).setdefault(
        item["id"], {"n": 0, "first": now.isoformat(timespec="seconds")})
    note["n"] += 1
    hours = (now - dt.datetime.fromisoformat(note["first"])).total_seconds() / 3600
    why = f"{type(e).__name__}: {e}"
    if note["n"] >= SOURCE_DOWN_MIN and hours >= SOURCE_DOWN_HOURS:
        del state["source_down"][item["id"]]
        rerun = item["source"] == "rerun"
        if item.get("doi") and not rerun:
            state.setdefault("failed_doi", {})[item["id"]] = item["doi"]
        state["rerun_failed" if rerun else "failed"][item["id"]] = (
            f"The preprint site did not answer for this preprint {note['n']} times "
            f"over {int(hours)} hours ({why})")
        state["tries"].pop(item["id"], None)
        print(f"{item['id']}: failed: the site did not answer {note['n']} times over "
              f"{int(hours)} hours: {why}", flush=True)
        return "failed"
    print(f"{item['id']}: the preprint site did not answer ({why}); no try counted, "
          "tried again later", flush=True)
    return "later"


def record_of(base, version=None):
    # the full PsyArXiv record of a preprint: its current version, or (when
    # given) a specific older one, found in its list of versions. None when
    # that version does not exist.
    rec = get(f"{PSYARXIV}/preprints/{base}")
    # a preprint whose source is the OSF (not PsyArXiv itself) leaves fileName
    # and contentType out of the top level; its own entry in "versions" has
    # them, so they are taken from there
    if "fileName" not in rec:
        cur = next((v for v in rec.get("versions") or [] if v["version"] == rec["version"]), {})
        rec = {**rec, "fileName": cur.get("fileName"), "contentType": cur.get("contentType")}
    if version is None or rec["version"] == version:
        return rec
    versions = get(f"{PSYARXIV}/preprints/{base}/versions")["versions"]
    for v in versions:
        if v["version"] == version:
            # a past version's own record, shaped like the current one's; a
            # version entry calls its date postedAt, not versionPostedAt, and
            # has no osfUrl of its own (only osfFileUrl, for its file)
            return {**rec, **v, **v["metadata"], "versionPostedAt": v["postedAt"], "osfUrl": None}
    return None


def preprint_of(rec, osf_id, name):
    # the preprint dict save_result() and the index need, from a PsyArXiv record
    a = [{"name": au["name"],
          "orcid": f'https://orcid.org/{au["orcid"]}' if au.get("orcid") else None,
          "orcid_verified": au.get("orcidVerified"),
          "affiliation": au.get("affiliation"), "affiliation_ror": au.get("affiliationRor")}
         for au in rec.get("authors") or []]
    doi = rec.get("doi")
    return {
        "id": rec["id"], "version": rec["version"], "osf_id": osf_id,
        "url": rec.get("osfUrl") or f"https://osf.io/preprints/psyarxiv/{osf_id}/",
        "doi": f"https://doi.org/{doi}" if doi else None,
        "article_doi": rec.get("publicationDoi"), "base_doi": rec.get("baseDoi"),
        "title": rec.get("title"), "authors": [au["name"] for au in a], "author_details": a,
        "published": rec.get("versionPostedAt"), "file": name,
        "data_status": rec.get("dataStatus"), "data_links": rec.get("dataLinks"),
        "prereg_status": rec.get("preregStatus"), "prereg_links": rec.get("preregLinks"),
        "materials_status": rec.get("materialsStatus"), "materials_links": rec.get("materialsLinks"),
        "has_coi": rec.get("hasCoi"), "coi_statement": rec.get("coiStatement"),
        "subjects": [s["name"] for s in rec.get("subjects") or []], "tags": rec.get("tags"),
    }


class Pending:
    # a preprint whose job is on the server: finish(result, error, kept) does
    # the rest once it has ended (job_outcome()) and returns the outcome
    def __init__(self, item, job_id, finish):
        self.item, self.job_id, self.finish, self.sent = item, job_id, finish, time.time()


def check_one(item, state, index, papers_dir, site_dir):
    # start_check(), and when it sent a job, wait for it and finish it: one
    # preprint from start to end (redo.py)
    out = start_check(item, state, index, papers_dir, site_dir)
    while isinstance(out, Pending):
        time.sleep(POLL_SECONDS)
        result = job_outcome(out.job_id, out.sent)
        if result is not None:
            return out.finish(*result)
    return out


def start_check(item, state, index, papers_dir, site_dir):
    # returns "skipped", "failed", "busy" (the server became busy during the
    # download; nothing changed), or a Pending: the job sent, whose finish()
    # gives "done" or "failed" once it has ended
    if item["source"] == "rerun":
        return start_recheck(item, state, index, papers_dir, site_dir)
    osf_id = item["id"]
    base, version = split_id(osf_id)
    redo = item["source"] == "redo"         # --redo: this version, whatever else is there
    try:
        rec = record_of(base, version if redo else None)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            state["skipped"][osf_id] = "not on PsyArXiv"
            return "skipped"
        raise
    if rec is None:
        state["skipped"][osf_id] = "not on PsyArXiv"
        return "skipped"
    if rec["state"] == "withdrawn":
        state["skipped"][osf_id] = "withdrawn"
        return "skipped"
    if not redo and rec["version"] != version:
        state["skipped"][osf_id] = "not the newest version"
        return "skipped"
    if reported(index, osf_id) and not redo:
        return "skipped"

    file_url = rec.get("fileUrl")
    name = rec.get("fileName") or ""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if not file_url or ext not in FILE_TYPES:
        state["skipped"][osf_id] = f"file type .{ext}" if ext else "file without a type"
        return "skipped"
    data = get(PSYARXIV_SITE + file_url, raw=True)
    if len(data) > MAX_BYTES:
        state["skipped"][osf_id] = "file larger than 50 MB"
        return "skipped"

    # asked again just before sending, so the other site cannot have sent a job
    # during the download; when it did, this preprint stays first in the queue
    if not server_idle():
        return "busy"
    print(f"{osf_id}: sending {name} ({len(data) // 1024} KB)", flush=True)
    job_id, error = send_job(name, data, FILE_TYPES[ext], crate_name=osf_id)

    def finish(result, error, kept):
        if item["source"] == "older" and osf_id not in state["tries"]:
            state["backfill_sent"] += 1
        if error:
            return fail(state, osf_id, error)
        stored = None
        if pcloud_on():
            try:
                stored = store_on_pcloud(osf_id, name, data, kept)
                state.setdefault("not_stored", {}).pop(osf_id, None)
                print(f"{osf_id}: stored on pCloud (files kept by the server: "
                      f"{(kept or {}).get('status')})", flush=True)
            except PcloudError as e:
                state.setdefault("not_stored", {})[osf_id] = str(e)[:300]
                print(f"{osf_id}: not stored on pCloud: {e}", flush=True)
        state["tries"].pop(osf_id, None)
        # a new check that failed earlier (the earlier report stayed) and now
        # succeeded is no longer listed as failed
        state.get("rerun_failed", {}).pop(osf_id, None)
        preprint = preprint_of(rec, osf_id, name)
        save_result(osf_id, result, preprint, stored, index, papers_dir, site_dir)
        plan_again(state, osf_id, result.get("modules") or {})
        return "done"

    if error:
        return finish(None, error, None)
    return Pending(item, job_id, finish)


def save_result(osf_id, result, preprint, stored, index, papers_dir, site_dir, extra=None):
    # the server's result as <papers_dir>/<osf_id>.json.gz and the report page,
    # with every key in them removed; the preprint's line in the index.
    # extra: fields that go in the result file before the server's own
    keys = {}
    result = remove_keys(result, keys)
    if keys:
        print(f"{osf_id}: removed {sum(keys.values())} key(s) from the result: {keys}", flush=True)

    # the report page goes in its own file; the server renders it as the
    # metacheck site does, and leaves it empty when it could not render it
    html = result.pop("report_html", "") or ""
    if html:
        save_page(html, site_dir, osf_id, result.get("paper"), preprint=preprint)
        # the picture of the page's top for its preview card (report_card.py)
        report_card.make(site_dir, osf_id, preprint["title"])
    modules = result.get("modules", {})
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    paper = {
        "preprint": preprint,
        "checked": now,
        "metacheck_version": result.get("metacheck_version"),
        "converter": result.get("converter"),
        "run_code": True,
        "modules_run": list(modules),
        "errors": [{"module": k, "report": m.get("report")}
                   for k, m in modules.items() if m.get("traffic_light") == "fail"],
        "report_page": bool(html),
        "keys_removed": keys,      # keys found in the result and replaced, by type
        # where the preprint's file and the kept files are on pCloud (None: not stored)
        "pcloud": stored,
        "paper_info": result.get("paper_info"),
        "modules": modules,
    }
    paper.update(extra or {})
    # anything else the server returned is kept as well
    paper.update({k: v for k, v in result.items() if k not in paper})
    save_result_file(papers_dir, osf_id, paper)
    index[osf_id] = {"id": osf_id, "base_id": preprint["id"], "version": preprint["version"],
                     "title": preprint["title"], "authors": preprint["authors"],
                     "published": preprint["published"], "url": preprint["url"],
                     "checked": now, "report_page": bool(html),
                     "lights": {k: m.get("traffic_light") for k, m in modules.items()}}
    print(f"{osf_id}: saved", flush=True)


def start_recheck(item, state, index, papers_dir, site_dir):
    # a preprint checked before, checked again with the current metacheck
    # (queue_reruns()): from the paper as converted that its result holds,
    # so the file is neither downloaded nor converted again, and with the
    # files its check downloaded (files.zip on pCloud), so the repositories
    # are not asked for them again; files not in it are downloaded as usual.
    # Nothing is asked of the OSF: the preprint's details are those saved. A
    # check that fails leaves the saved result as it is. Returns "done",
    # "skipped", "failed", "busy" or a Pending, as start_check().
    osf_id = item["id"]
    old = load_result(papers_dir, osf_id)
    if not old or osf_id not in index or is_current(old):
        return "skipped"
    if not isinstance(old.get("paper"), dict):
        state["rerun_failed"][osf_id] = "its result does not hold the paper as converted"
        return "skipped"
    data = json.dumps(old["paper"], ensure_ascii=False).encode("utf-8")
    if len(data) > MAX_BYTES:
        state["rerun_failed"][osf_id] = "the paper as converted is larger than 50 MB"
        return "skipped"
    was = old.get("pcloud") or {}
    downloaded = None
    if pcloud_on() and was.get("folder") and was.get("files_zip"):
        downloaded = pcloud_fetch(f"{was['folder']}/{was['files_zip']}", MAX_REQUEST - len(data))
    # asked again just before sending, as in check_one()
    if not server_idle():
        return "busy"
    print(f"{osf_id}: checking again (made with metacheck {old.get('metacheck_version')}), from the "
          f"converted paper ({len(data) // 1024} KB)" + (f" and its earlier downloads "
          f"({len(downloaded) // 1024} KB)" if downloaded else ""), flush=True)
    job_id, error = send_job(osf_id + ".json", data, "application/json", downloaded, crate_name=osf_id)

    def finish(result, error, kept):
        if error:
            return fail(state, osf_id, error, rerun=True)
        stored = was or None
        if pcloud_on():
            try:
                # the preprint's file is on pCloud already when `was` names it;
                # the new files.zip replaces the old one (pCloud keeps that as a
                # revision), and when there is no new one the old one stays
                stored = store_on_pcloud(osf_id, was.get("preprint_file"), None, kept)
                if not stored["files_zip"] and was.get("files_zip"):
                    stored["files_zip"] = was["files_zip"]
                state.setdefault("not_stored", {}).pop(osf_id, None)
            except PcloudError as e:
                state.setdefault("not_stored", {})[osf_id] = str(e)[:300]
                print(f"{osf_id}: not stored on pCloud: {e}", flush=True)
        state["tries"].pop(osf_id, None)
        # the server says "converter": null for a paper sent as converted
        if not result.get("converter"):
            result["converter"] = old.get("converter")
        save_result(osf_id, result, old["preprint"], stored, index, papers_dir, site_dir,
                    extra={"rerun_of": {"metacheck_version": old.get("metacheck_version"),
                                        "checked": old.get("checked")}})
        plan_again(state, osf_id, result.get("modules") or {})
        return "done"

    if error:
        return finish(None, error, None)
    return Pending(item, job_id, finish)


# ── The page of examples per check (modules/index.html) ──────────────────────
# The website does not have the full results (data/papers/, see pages.yml), so
# for each check a small file in data/modules/ holds its findings in every
# preprint. After a preprint is checked only its entry is renewed; the file is
# made again from all results when it is missing or MODULE_FORMAT changed.
MODULE_FORMAT = 2
MAX_SENTENCE = 400      # characters; a longer sentence is shortened around the test

# a sentence ends at . ! or ? followed by a capital, with or without a space
# (the converter sometimes joins two paragraphs: "participants.In Experiment"),
# but not after a single capital, as in "J. Smith"
SENTENCE_END = re.compile(r"(?<![A-Z])(?<=[.!?])\s*(?=[A-Z])")


def sentence_around(text, part):
    # the sentence of text that holds part (the reported test)
    text = re.sub(r"\s+", " ", text or "").strip()
    i = text.find(part)
    if i < 0:
        return text[:MAX_SENTENCE]
    start = 0
    for m in SENTENCE_END.finditer(text, 0, i):
        start = m.end()
    m = SENTENCE_END.search(text, i + len(part))
    s = text[start:m.start() if m else len(text)].strip()
    if len(s) > MAX_SENTENCE:
        j = s.find(part)
        a = max(0, j - (MAX_SENTENCE - len(part)) // 2)
        b = min(len(s), a + MAX_SENTENCE)
        s = ("…" if a else "") + s[a:b].strip() + ("…" if b < len(s) else "")
    return s


# Each check's function returns what the page shows of one preprint (at least
# "findings"), or None when there is nothing to show.

def stat_check_findings(result):
    # the p-values that differ from the p-value computed from the test
    # statistic and its degrees of freedom; decision_error: the difference
    # changes whether the result is significant
    out = []
    for r in (result.get("modules", {}).get("stat_check", {}).get("table") or []):
        if not r.get("error") or not r.get("raw"):
            continue
        out.append({"test": r["raw"],
                    "sentence": sentence_around(r.get("text"), r["raw"]),
                    "reported_p": r.get("reported_p"), "p_comp": r.get("p_comp"),
                    "computed_p": r.get("computed_p"),
                    "decision_error": bool(r.get("decision_error")),
                    "one_tailed_in_text": bool(r.get("one_tailed_in_txt")),
                    "section": r.get("header")})
    return {"findings": out} if out else None


# The reproducibility check: the outcomes of a script that ran through, or that
# another script ran (metacheck's .repro_error_message()); any other outcome is
# a script that did not run through.
RAN_THROUGH = {"ran_ok", "run_by_source", "run_by_import", "jags_model", "not_r_content",
               "defines_functions", "not_analysis"}
# the reason for an outcome, for results made before metacheck gave `reason`
# for every outcome (metacheck's .repro_failure_reason())
OUTCOME_REASON = {"timed_out": "time", "skipped_time_limit": "time", "needs_internet": "internet",
                  "dependency_unavailable": "package", "not_parsed": "syntax", "python2": "syntax",
                  "needs_a_person": "interactive", "out_of_memory": "environment",
                  "docker_failed": "environment", "download_too_large": "download",
                  "not_downloaded": "download", "skipped_missing_inputs": "file"}
MAX_MESSAGE = 300       # characters, as metacheck's error_message
OUTPUT_BLOCK = re.compile(r'::: \{\.callout-tip title="Output — (.*) \(([a-z_0-9]+)\)"')
STDERR = re.compile(r"\*\*Messages / errors \(stderr\):\*\*\s*````\n(.*?)\n````", re.S)


def shorten(s, n=MAX_MESSAGE):
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[:n - 1] + "…"


def error_line(stderr, python=False):
    # the error line of a script's output, as metacheck's .repro_error_line():
    # R: from the first line starting with "Error" to before "Calls:" and the
    # like; Python: the last line naming an Error or Exception
    lines = [l.strip() for l in (stderr or "").splitlines() if l.strip()]
    if python:
        hit = [l for l in lines if re.match(r"[A-Za-z_.]*(Error|Exception)\b", l)]
        return shorten(hit[-1]) if hit else ""
    start = next((i for i, l in enumerate(lines) if re.match(r"Error\b", l)), None)
    if start is None:
        return ""
    end = next((i for i in range(start + 1, len(lines)) if re.match(
        r"(Calls:|Backtrace:|In addition:|Execution halted|Run `rlang::last_trace|Warning message)",
        lines[i])), min(len(lines), start + 6))
    return shorten(" ".join(lines[start:end]))


def report_messages(report):
    # file name -> the error message of each script in the report text, for
    # results made before metacheck kept it in its table (version 0.4.3.19)
    out = {}
    for block in report or []:
        m = OUTPUT_BLOCK.search(block) if isinstance(block, str) else None
        if not m or m.group(1) in out:
            continue
        err = STDERR.search(block)
        err = err.group(1) if err else ""
        line = error_line(err) or error_line(err, python=True)
        if not line:
            rest = [l.strip() for l in err.splitlines() if l.strip()
                    and not re.match(r"(Execution halted|Calls:|Backtrace:)", l.strip())]
            line = shorten(rest[-1]) if rest else ""
        out[m.group(1)] = line or None
    return out


def reproducibility_findings(result):
    # the scripts that did not run through, each with why
    m = result.get("modules", {}).get("reproducibility_check", {})
    rows = [r for r in (m.get("table") or []) if r.get("outcome")]
    failed = [r for r in rows if r["outcome"] not in RAN_THROUGH]
    if not failed:
        return None
    old = None
    out = []
    for r in failed:
        reason = r.get("reason") or OUTCOME_REASON.get(r["outcome"], "other")
        if "error_message" in r:
            msg = r["error_message"]
        elif reason == "time":
            # metacheck gives the time limit here; the output of a script that
            # was stopped ends anywhere ("Start sampling"), so nothing
            msg = None
        else:
            if old is None:
                old = report_messages(m.get("report"))
            msg = old.get(r.get("file_name"))
        out.append({"file": r.get("file_name"), "outcome": r["outcome"], "reason": reason,
                    "message": msg or None,
                    "missing_files": r.get("unresolved_inputs") or None})
    return {"findings": out, "scripts": len(rows)}


# The other checks: every preprint where the check gave red, yellow or "info",
# with the check's own summary; for checks that flag sentences or cited
# references, also those (each check's function below gives them).
SHOWN_LIGHTS = ("red", "yellow", "info")
POWER_PARTS = {"statistical_test": "the statistical test", "sample_size": "the sample size",
               "alpha_level": "the alpha level", "power": "the power",
               "effect_size": "the effect size", "effect_size_metric": "the effect size metric",
               "software": "the software"}


def true(x):
    return x is True or str(x).lower() == "true"


def table_of(result, module):
    t = result.get("modules", {}).get(module, {}).get("table")
    return t if isinstance(t, list) else []


def p_exact_rows(result):
    # p-values reported imprecisely ("p < .05") or as zero ("p = .000")
    return [{"sentence": r.get("expanded") or r.get("text"), "mark": r.get("text"),
             "note": "reported as zero" if true(r.get("zero")) else "imprecise"}
            for r in table_of(result, "stat_p_exact") if true(r.get("imprecise")) or true(r.get("zero"))]


def marginal_rows(result):
    return [{"sentence": r.get("text")} for r in table_of(result, "marginal") if r.get("text")]


def power_rows(result):
    # power analyses that miss parts, with the parts missing
    out = []
    for r in table_of(result, "power"):
        if true(r.get("complete")):
            continue
        missing = [name for k, name in POWER_PARTS.items() if r.get(k) in (None, "", "NA")]
        out.append({"sentence": shorten(r.get("text") or "", 600) or None,
                    "note": "Not found: " + ", ".join(missing) + "." if missing else None})
    return out


def effect_size_rows(result):
    # tests without an effect size, or with one that does not fit the test
    out = []
    for r in table_of(result, "stat_effect_size"):
        if r.get("es") in (None, ""):
            note = "No effect size reported with this test."
        elif "no_match" in (r.get("d_coherence"), r.get("eta_coherence")):
            note = (f"The effect size {r['es']} does not fit the test. "
                    + (r.get("d_coherence_note") or r.get("eta_coherence_note") or ""))
        else:
            continue
        out.append({"sentence": r.get("text"), "mark": r.get("test_text"), "note": note.strip()})
    return out


def pubpeer_rows(result):
    out = []
    for r in table_of(result, "ref_pubpeer"):
        n = r.get("total_comments")
        out.append({"reference": r.get("text"), "link": r.get("url"),
                    "note": f"{n} comment{'' if str(n) == '1' else 's'} on PubPeer"
                            + (f" (by {r['users']})" if r.get("users") else "")})
    return out


def retraction_rows(result):
    return [{"reference": r.get("text"), "note": f"In the RetractionWatch database: {r.get('retractionwatch')}"}
            for r in table_of(result, "ref_retraction")]


def replication_rows(result):
    out = []
    for r in table_of(result, "ref_replication"):
        doi = r.get("replication_doi")
        out.append({"reference": r.get("text"),
                    "link": f"https://doi.org/{doi}" if doi else r.get("replication_url"),
                    "note": f"{(r.get('replication_type') or 'replication').capitalize()}, "
                            f"outcome: {r.get('replication_outcome') or 'not given'}. "
                            f"{r.get('replication_ref') or ''}".strip()})
    return out


# The data check's problems per file and column: from its `findings` (one row
# per problem; kept in the result since the SURF server's change of November
# 2026), else from the "Issues Identified" table in its report text, which
# holds the same as R code: structure(list(File = c(...), Column = c(...),
# Issues = c(...)), ...), each issue "<span title='detail'>icon label — detail</span>".
R_TOKEN = re.compile(r'\s*(?:"((?:[^"\\]|\\.)*)"|`([^`]*)`|([A-Za-z_.][A-Za-z0-9_.]*)|'
                     r'(-?[0-9.]+L?)|([(),=]))', re.S)
R_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "'": "'", "\\": "\\"}


def r_string(s):
    # an R string literal's content, as deparse() writes it
    return re.sub(r"\\(u\{?([0-9A-Fa-f]{1,8})\}?|.)",
                  lambda m: chr(int(m.group(2), 16)) if m.group(2) else R_ESCAPES.get(m.group(1), m.group(1)), s)


def r_table(code):
    # the columns of the data frame that deparse() wrote in code, as
    # {name: [values]}; None when there is none
    i = code.find("structure(list(")
    if i < 0:
        return None
    toks, pos = [], i + len("structure(list(")
    depth = 1
    while depth and pos < len(code):
        m = R_TOKEN.match(code, pos)
        if not m:
            return None
        pos = m.end()
        s, bq, name, num, p = m.groups()
        if p == "(":
            depth += 1
        elif p == ")":
            depth -= 1
        toks.append(("s", r_string(s)) if s is not None else ("n", bq or name) if (bq or name)
                    else ("v", num) if num else ("p", p))
    cols, k = {}, 0
    while k < len(toks) - 2:
        if toks[k][0] in ("n", "s") and toks[k + 1] == ("p", "="):
            name, k = toks[k][1], k + 2
            if toks[k] == ("n", "c") and toks[k + 1] == ("p", "("):
                vals, k = [], k + 2
                while toks[k] != ("p", ")"):
                    if toks[k][0] != "p":
                        vals.append(None if toks[k] == ("n", "NA") else toks[k][1])
                    k += 1
            else:
                vals = [None if toks[k] == ("n", "NA") else toks[k][1]]
            cols[name] = vals
        k += 1
    return cols


ISSUE_SPAN = re.compile(r"<span title='([^']*)'>(.*?)</span>", re.S)


def report_data_issues(report):
    out = []
    blocks = [b for b in (report or []) if isinstance(b, str)]
    for i, b in enumerate(blocks):
        if not b.strip().startswith("#### Issues Identified"):
            continue
        code = next((x for x in blocks[i + 1:i + 4] if "structure(list(" in x), None)
        cols = r_table(code) if code else None
        if not cols or "Issues" not in cols:
            continue
        n = len(cols["Issues"])
        files, columns = cols.get("File", [None] * n), cols.get("Column", [None] * n)
        for f, c, cell in zip(files, columns, cols["Issues"]):
            for detail, shown in ISSUE_SPAN.findall(cell or ""):
                shown = html_unescape(re.sub(r"<[^>]+>", "", shown)).strip()
                label = re.sub(r"^[^A-Za-z]+", "", shown.split(" — ")[0]).strip()
                out.append({"file": f, "column": c, "label": label,
                            "detail": html_unescape(detail).strip()})
        break
    return out


def data_rows(result):
    # each detail at most MAX_MESSAGE characters: some quote long text values
    # from the data (one preprint's took 1 KB per problem)
    m = result.get("modules", {}).get("data_check", {})
    rows = m.get("findings")
    if isinstance(rows, list):
        rows = [{"file": r.get("source_file"), "column": r.get("column"),
                 "label": r.get("label") or r.get("check"), "detail": r.get("detail") or ""} for r in rows]
    else:
        rows = report_data_issues(m.get("report"))
    for r in rows:
        r["detail"] = shorten(r["detail"])
    return rows


def summary_findings(module, rows=None):
    # the function for one check: its traffic light and summary, and the rows
    # rows() gives, for a preprint where the check gave red, yellow or "info"
    def findings(result):
        m = result.get("modules", {}).get(module, {})
        if m.get("traffic_light") not in SHOWN_LIGHTS:
            return None
        return {"light": m.get("traffic_light"), "summary": (m.get("summary_text") or "").strip(),
                "findings": rows(result) if rows else []}
    return findings


# every check, in the order of the report
MODULE_FINDINGS = {
    "ethics_check": summary_findings("ethics_check"),
    "power": summary_findings("power", power_rows),
    "prereg_check": summary_findings("prereg_check"),
    "marginal": summary_findings("marginal", marginal_rows),
    "stat_check": stat_check_findings,
    "stat_p_exact": summary_findings("stat_p_exact", p_exact_rows),
    "stat_p_nonsig": summary_findings("stat_p_nonsig"),
    "stat_effect_size": summary_findings("stat_effect_size", effect_size_rows),
    "codebook_check": summary_findings("codebook_check"),
    "scale_check": summary_findings("scale_check"),
    "repo_check": summary_findings("repo_check"),
    "code_check": summary_findings("code_check"),
    "data_check": summary_findings("data_check", data_rows),
    "reproducibility_check": reproducibility_findings,
    "ref_pubpeer": summary_findings("ref_pubpeer", pubpeer_rows),
    "ref_retraction": summary_findings("ref_retraction", retraction_rows),
    "ref_replication": summary_findings("ref_replication", replication_rows),
}


def update_module_lists(data_dir, index, osf_ids=()):
    # renews the entries of osf_ids in data/modules/<module>.json, and adds the
    # preprints of the index the file has not looked at yet (such as those an
    # older version of this script checked); makes the whole file again from
    # all results when it is missing or out of date. "looked_at": every
    # preprint looked at, also those without findings.
    os.makedirs(os.path.join(data_dir, "modules"), exist_ok=True)
    for module, findings in MODULE_FINDINGS.items():
        path = os.path.join(data_dir, "modules", module + ".json")
        old = load(path, None)
        if old is None or old.get("format") != MODULE_FORMAT:
            papers, todo = {}, list(index)
        else:
            seen = set(old.get("looked_at", []))
            papers = {p["id"]: p for p in old["papers"]}
            todo = list(dict.fromkeys(list(osf_ids) + [i for i in index if i not in seen]))
        for osf_id in todo:
            result = load_result(os.path.join(data_dir, "papers"), osf_id, None)
            found = findings(result) if result and osf_id in index else None
            if not found:
                papers.pop(osf_id, None)
                continue
            line = index[osf_id]
            papers[osf_id] = {"id": osf_id, "title": line["title"], "url": line["url"],
                              "published": line["published"], "report_page": line["report_page"],
                              **found}
        papers = [p for p in papers.values() if p["id"] in index]
        papers.sort(key=lambda p: p["published"] or "", reverse=True)
        looked_at = sorted(index)
        if (old is None or old.get("format") != MODULE_FORMAT or papers != old["papers"]
                or looked_at != old.get("looked_at")):
            save(path, {"format": MODULE_FORMAT, "module": module, "looked_at": looked_at,
                        "papers": papers})


def write_index_and_tally(data_dir, index, checked=()):
    papers = sorted(index.values(), key=lambda p: p["published"] or "", reverse=True)
    save(os.path.join(data_dir, "index.json"), {"papers": papers})
    update_module_lists(data_dir, index, checked)
    # PsyArXiv's own listing has one row per preprint (its current version),
    # unlike the OSF's, which had one per version
    total = get(f"{PSYARXIV}/preprints?per_page=1&state=all")["total"]
    save(os.path.join(data_dir, "tally.json"), {
        "preprints": total,       # every preprint counts once, any version
        "reports": len(index),    # every version checked counts once
        "updated": dt.date.today().isoformat(),
    })


# --push (the workflow): each preprint's files are committed and pushed to
# GitHub as soon as it is checked, so a preprint whose files GitHub refuses
# costs only itself, and the reports already made are kept when a run fails.
# Runs in the repository's top folder.
def git(*args, check=True):
    r = subprocess.run(["git", *args], capture_output=True, text=True)
    if check and r.returncode:
        raise NotStored(f"git {args[0]}: {(r.stderr or r.stdout).strip()[-500:]}")
    return r


def stage():
    # True when there is something to commit
    git("add", "-A", "data")
    git("add", "-A", "--", "*_v*/index.html", "*_v*/card.jpg")
    return git("diff", "--cached", "--quiet", check=False).returncode != 0


def push():
    # None when the commit is on GitHub; GitHub's message when it refused the
    # files themselves: a key in them (push protection, GH009 or GH013) or a
    # file over 100 MB (GH001). Raises NotStored otherwise.
    msg = ""
    for attempt in range(3):
        r = git("pull", "--rebase", "--autostash", "origin", "main", check=False)
        if r.returncode:
            git("rebase", "--abort", check=False)
            msg = (r.stderr or r.stdout).strip()
        else:
            r = git("push", "origin", "HEAD:main", check=False)
            if r.returncode == 0:
                return None
            msg = r.stderr.strip()
            if "GH001" in msg or ("secret" in msg.lower() and ("GH009" in msg or "GH013" in msg)):
                return msg
        time.sleep(30)
    raise NotStored(msg[-500:])


def store(osf_id, state, index, state_path, index_path):
    # commits and pushes what the check of osf_id changed. When GitHub refuses
    # the files, that commit is dropped (the files go back to how they were
    # before this preprint, so state and index are read again) and the
    # preprint is listed as failed, so it is not sent again.
    if not stage():
        return
    git("commit", "-q", "-m", f"Add the report on {osf_id}")
    refused = push()
    if refused is None:
        return
    reason = ("a file over 100 MB" if "GH001" in refused
              else "a key GitHub recognises (its push protection)")
    print(f"{osf_id}: GitHub refused to store the result ({reason}); left out:\n{refused[-1500:]}", flush=True)
    git("reset", "-q", "--hard", "HEAD~1")
    state.clear()
    state.update(load(state_path, {}))
    index.clear()
    index.update({p["id"]: p for p in load(index_path, {"papers": []})["papers"]})
    state["queue"] = [q for q in state["queue"] if q["id"] != osf_id]
    state["tries"].pop(osf_id, None)
    state["failed"][osf_id] = f"GitHub refused to store the result: {reason}"
    save(state_path, state)
    if stage():
        git("commit", "-q", "-m", f"{osf_id}: GitHub refused to store its result")
        if push() is not None:
            raise NotStored("GitHub refused the commit that lists the refused preprint")


def post_news(args, index, state_path, state, new=(), replies=False):
    # Mastodon (mastodon_posts.py): the preprints PsyArXiv's list just gave
    # (`new`) are announced by the PsyArXiv account; with `replies`, the
    # reports whose page is on the website are posted by the Metacheck
    # account, as posts of their own. Bluesky (bluesky_posts.py) after it,
    # the same. What was posted
    # (data/posted.json) is committed and pushed right away, so a run that is stopped later
    # cannot post it a second time. The state goes with it, so the preprints
    # just listed are not lost. When GitHub cannot be reached, it goes with
    # the next commit.
    changed = mastodon_posts.run(args.data_dir, index, new=new, reports=replies)
    changed = bluesky_posts.run(args.data_dir, index, new=new, reports=replies) or changed
    if not (changed and args.push):
        return
    save(state_path, state)
    try:
        if stage():
            git("commit", "-q", "-m", "Record the posts on Mastodon and Bluesky")
            push()
    except NotStored as e:
        print("The posts on Mastodon and Bluesky could not be stored yet; they go with the next commit:", e, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--minutes", type=float, default=50,
                        help="start no new preprint after this many minutes")
    parser.add_argument("--max", type=int, default=0, help="send at most this many (0: no limit)")
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--site-dir", default=".", help="where the report pages go (with fonts/ and images/)")
    parser.add_argument("--redo", nargs="+", default=[], metavar="ID",
                        help="check these preprint versions again, first, overwriting their files")
    parser.add_argument("--push", action="store_true",
                        help="commit and push each preprint's files as soon as it is checked "
                             "(the workflow; run from the repository's top folder)")
    args = parser.parse_args()

    papers_dir = os.path.join(args.data_dir, "papers")
    os.makedirs(papers_dir, exist_ok=True)
    # results stored as plain JSON before 18 November 2026 (or by a run of the
    # older script) are gzipped first, in a commit of their own
    n = convert_results(papers_dir)
    if n:
        print(f"Gzipped {n} results that were stored as plain JSON.", flush=True)
        if args.push and stage():
            git("commit", "-q", "-m", f"Store {n} results gzipped (data/papers/<id>.json.gz)")
            try:
                if push() is not None:
                    print("GitHub refused the gzipped results; they go with the next commit.", flush=True)
            except NotStored as e:
                print("The gzipped results could not be stored yet; they go with the next commit:", e, flush=True)
    state_path = os.path.join(args.data_dir, "state.json")
    state = load(state_path, {"newest": None, "backfill_day": None, "backfill_sent": 0,
                              "queue": [], "tries": {}, "skipped": {}, "failed": {}})
    index = {p["id"]: p for p in load(os.path.join(args.data_dir, "index.json"), {"papers": []})["papers"]}
    # the announcements whose report page is on the website by now (the
    # previous run's pages were published when it ended) get their report post
    post_news(args, index, state_path, state, replies=True)

    stop_at = time.time() + args.minutes * 60
    n = refresh_pages(args.site_dir, args.data_dir)
    if n:
        print(f"Brought {n} report pages up to date with this script's changes.")
    global CURRENT_JOB, STATE
    CURRENT_JOB = os.path.join(args.data_dir, "current_job.json")
    STATE = state
    sent = 0
    listed_at = 0.0      # when PsyArXiv's list was last read
    changed = False
    said = None          # the last waiting message printed, so it is printed once
    down_in_a_row = 0    # preprints in a row the preprint site did not answer for
    # data/redo.txt: preprints to check again first, one identifier per line
    # (lines starting with # are left out), as with --redo; for example the
    # ones listed as failed, after a fix in metacheck. A run reads it once and
    # removes it, and the removal is committed with the run's data/ (stage()).
    # A run started by hand cannot carry them: the next run of the series,
    # waiting in the same concurrency group, would take its place.
    redo_file = os.path.join(args.data_dir, "redo.txt")
    if os.path.exists(redo_file):
        with open(redo_file, encoding="utf-8") as f:
            extra = [l.strip() for l in f if l.strip() and not l.lstrip().startswith("#")]
        args.redo = list(dict.fromkeys(list(args.redo) + extra))
        os.remove(redo_file)
        print(f"{len(extra)} preprints from data/redo.txt are checked again first.", flush=True)
    # --redo: these go first; their index lines are set aside so they count as
    # not yet checked, and come back if their new check does not succeed
    held = {}
    for osf_id in reversed(args.redo):
        if osf_id in index:
            held[osf_id] = index.pop(osf_id)
        state["skipped"].pop(osf_id, None)
        state["failed"].pop(osf_id, None)
        state["queue"] = [q for q in state["queue"] if q["id"] != osf_id]
        state["queue"].insert(0, {"id": osf_id, "published": None, "source": "redo"})
    # the preprints whose result is not current, checked again (CURRENT_FROM)
    state.setdefault("rerun_failed", {})
    n = queue_reruns(state, {**held, **index}, papers_dir)
    if n:
        print(f"{n} preprints with an older result are waiting to be checked again.", flush=True)
    # the preprints checked while a repository's platform did not answer
    n = queue_again(state, {**held, **index}, papers_dir)
    if n:
        print(f"{n} preprints are checked again first: a repository's platform did not answer "
              "when they were checked.", flush=True)
    running = {}         # this run's jobs on the server: job id -> Pending
    list_pause = 0.0     # the preprint site is not asked before this time (it did not answer)
    polled_at = 0.0      # when this run's jobs were last looked at
    stop_sending = None  # why no new preprint is sent any more; the jobs running are still finished

    def settle(item, outcome):
        # what a preprint's outcome changes in the queue, the index and the
        # state, and the commit of its files; "stop" when the preprint site
        # stopped answering
        nonlocal sent, changed, down_in_a_row
        if outcome == "busy":       # the server became busy during the download
            return None
        at = next((i for i, q in enumerate(state["queue"]) if q["id"] == item["id"]), None)
        if outcome == "later":      # the preprint site did not answer
            if at is not None:
                state["queue"].append(state["queue"].pop(at))
            save(state_path, state)
            down_in_a_row += 1
            if down_in_a_row >= SOURCE_DOWN_STOP:
                print(f"The preprint site did not answer for {down_in_a_row} preprints in a row; "
                      "stopping until the next run.", flush=True)
                return "stop"
            return None
        down_in_a_row = 0
        state.get("source_down", {}).pop(item["id"], None)
        if at is not None:
            state["queue"].pop(at)
        if outcome == "failed" and item["id"] in state["tries"]:
            state["queue"].append(item)        # try again after the others
        if outcome != "skipped":
            sent += 1
        if outcome == "done":
            changed = True
            # with the --redo lines not yet checked again, so none is lost
            write_index_and_tally(args.data_dir, {**held, **index}, [item["id"]])
        save(state_path, state)
        if args.push and outcome != "skipped":
            store(item["id"], state, index, state_path, os.path.join(args.data_dir, "index.json"))
        return None

    def guarded(item, step):
        # step() (start_check(), or a job's finish()), with what PsyArXiv answered
        # that could not be read made a failure or a preprint for later
        try:
            return step()
        except ServerDown:
            raise
        except (urllib.error.URLError, TimeoutError, KeyError, TypeError, ValueError) as e:
            if is_source_down(e):
                return source_down(state, item, e)
            # an answer that could not be read: tried again later
            return fail(state, item["id"], f"{type(e).__name__}: {e}", rerun=item["source"] == "rerun")

    def nap(seconds):
        # waits `seconds`, but POLL_SECONDS at most while jobs run (they are
        # looked at that often), and not past stop_at when none runs
        if running:
            time.sleep(min(seconds, POLL_SECONDS))
        else:
            pause(stop_at, seconds)

    try:
        while True:
            # this run's jobs that ended (looked at every POLL_SECONDS): each
            # result saved and committed
            if running and time.time() >= polled_at + POLL_SECONDS:
                polled_at = time.time()
                for job_id in list(running):
                    pending = running[job_id]
                    try:
                        out = job_outcome(job_id, pending.sent)
                    except JobStuck as e:
                        # left on the server and in CURRENT_JOB; counted there
                        # (previous_jobs_running()) until it ends
                        print(f"{pending.item['id']}: {e}; set aside", flush=True)
                        del running[job_id]
                        OUR_JOBS.discard(job_id)
                        continue
                    if out is None:
                        continue
                    del running[job_id]
                    if settle(pending.item, guarded(pending.item, lambda: pending.finish(*out))) == "stop":
                        stop_sending = stop_sending or "the preprint site does not answer"
            if stop_sending is None and time.time() >= stop_at:
                stop_sending = "time"
            if stop_sending is None and args.max and sent + len(running) >= args.max:
                stop_sending = "max"
            if stop_sending:
                if not running:
                    break
                time.sleep(POLL_SECONDS)
                continue
            # the preprints waiting that have no job on the server yet (this
            # run's, or one an earlier run left there)
            busy_ids = ({p.item["id"] for p in running.values()}
                        | {j.get("id") for j in recorded_jobs().values()})
            waiting = [q for q in state["queue"] if q["id"] not in busy_ids]
            older = False
            if time.time() >= list_pause:
                try:
                    # PsyArXiv's list at most every 2 minutes (the server is asked
                    # every POLL_SECONDS while it is busy); every 10 minutes
                    # when nothing waits and no job runs (nap(600) below)
                    if time.time() >= listed_at + 120:
                        posted_since = list_new(state, index)
                        listed_at = time.time()
                        # each new preprint is announced when it is listed
                        post_news(args, index, state_path, state, new=posted_since)
                    older = (not waiting and state["backfill_sent"] < BACKFILL_LIMIT
                             and list_older_day(state, index))
                except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as e:
                    # PsyArXiv did not answer as expected: try again in 5 minutes
                    print("PsyArXiv could not be read; trying again in 5 minutes:", e, flush=True)
                    list_pause = time.time() + 300
                    nap(300)
                    continue
            if older:
                save(state_path, state)
                continue
            waiting = [q for q in state["queue"] if q["id"] not in busy_ids]
            if not waiting:
                if not running:
                    # nothing waiting: look for new preprints again in 10 minutes
                    # (a test run with --max stops here)
                    if args.max:
                        print("Nothing waiting.")
                        break
                    if said != "nothing":
                        print("Nothing waiting; looking for new preprints every 10 minutes.", flush=True)
                        said = "nothing"
                    nap(600)
                    listed_at = 0.0
                else:
                    nap(POLL_SECONDS)
                continue
            # while the OSF brake is on, no new check is sent (the jobs running
            # are still collected)
            brake = osf_brake_left(state)
            if brake > 0:
                if said != "brake":
                    print(f"The OSF refused or limited a request; no new check for about {brake // 60 + 1} min.", flush=True)
                    said = "brake"
                nap(min(brake, 120))
                continue
            # older preprints wait while going back is switched off (BACKFILL_LIMIT
            # reached) and, where OLDER_GAP_MINUTES is set, until it has passed since
            # the last; a preprint of another kind goes first
            item = waiting[0]
            older_off = state["backfill_sent"] >= BACKFILL_LIMIT
            if item["source"] == "older" and older_off:
                item = next((q for q in waiting if q["source"] != "older"), None)
                if item is None:
                    if said != "older":
                        print("Older preprints wait: going back is switched off (BACKFILL_LIMIT).", flush=True)
                        said = "older"
                    nap(600)
                    continue
            # a job only when the server has a place free (SERVER_PLACES),
            # nothing waiting, and this site has fewer than OWN_JOBS there
            if not server_idle():
                if said != "busy":
                    print("The server is busy, cannot be reached, or has our jobs; waiting.", flush=True)
                    said = "busy"
                nap(POLL_SECONDS)
                continue
            said = None
            outcome = guarded(item, lambda: start_check(item, state, index, papers_dir, args.site_dir))
            if isinstance(outcome, Pending):
                running[outcome.job_id] = outcome
                continue
            if settle(item, outcome) == "stop":
                stop_sending = "the preprint site does not answer"
    except ServerDown as e:
        print("The server could not be reached; stopping until the next run:", e)
    except NotStored as e:
        print("The results could not be stored on GitHub; stopping:", e)
    for osf_id, line in held.items():       # --redo checks that did not succeed
        index.setdefault(osf_id, line)
    if held:
        write_index_and_tally(args.data_dir, index)
    save(state_path, state)
    if not changed and not os.path.exists(os.path.join(args.data_dir, "tally.json")):
        write_index_and_tally(args.data_dir, index)
    print(f"Sent {sent}; {len(index)} reports; {len(state['queue'])} waiting.")


if __name__ == "__main__":
    sys.exit(main())
