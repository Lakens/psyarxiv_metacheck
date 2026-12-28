# Checks preprints that were checked before again, in parts, on this computer
# (Daniel, 15 December 2026): only the checks asked for are run, the others are
# kept from the stored result, and from them the report page, the RO-Crate and
# the site's lists are made again. The checks run here, in R (rerun.R), from
# the paper as converted that the result holds and with the files the earlier
# check downloaded (files.zip on pCloud), so nothing is converted and little is
# downloaded again. Only the reproducibility check, which runs the paper's
# code, goes to the SURF server, and only for a paper whose code there is to
# run.
#
#   python scripts/rerun.py --checks all
#           (every check, newest preprint first; the reproducibility check on
#           the server for papers with code; page and crate made again)
#   python scripts/rerun.py --checks scale_check,stat_check
#           (only these checks; page made again; the crate only when a
#           repository check is among them)
#   python scripts/rerun.py --checks reproducibility_check
#           (only the code, on the server)
#   python scripts/rerun.py --page-only 5eu9m_v2
#           (only the report page, from the stored results)
#   python scripts/rerun.py --checks all --older-than 0.6.0.10
#           (only preprints with a check made by an older metacheck, or by
#           none: see module_runs below)
#
#   other options: --max N, --workers N (R sessions at once), --places N (jobs
#   on the server at once), --push (commit and push every few minutes),
#   --pcloud-drive (pCloud's Applications/metacheck as a folder),
#   --renviron (an .Renviron with the keys: OSF_PAT and the others)
#
# What changes for a preprint: in its result file the results of the checks
# run (in `modules`), `module_runs` (per check: the metacheck that made it,
# when, and where: "local" or "server"), `modules_run`, `errors`, `pcloud` and
# `rerun` (what this run did); its report page and card. `metacheck_version`
# and `checked` are those of this run only when every check of the result was
# made by it (update.is_current() goes by them); otherwise they stay. On
# pCloud: files.zip (new when new files were downloaded, or the server ran the
# code) and the RO-Crate (ro-crate-metadata.json, openscales/, parts.rds).
# A preprint whose new checks fail keeps its old files; it is listed in the
# progress file, and `--retry-failed` tries those again.
#
# Progress is kept in --progress (default: rerun_progress.json next to this
# worktree), so a run that is stopped goes on where it was.

import argparse
import collections
import concurrent.futures as cf
import faulthandler
import inspect
import datetime as dt
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile

import report_card
import update
from redo import index_line, read_renviron
from update import SERVER, get, load, save

HERE = os.path.dirname(os.path.abspath(__file__))
ALL = [m for m in update.MODULES.split(",")] + ["reproducibility_check"]
CHAIN = ["repo_check", "code_check", "data_check", "codebook_check", "scale_check"]
# the checks that use the language model (power) or read its result (ethics_check):
# with --llm-model they run here also when the server checks the rest
HERE_LLM = ["power", "ethics_check"]
LOCAL_BATCH = 4          # preprints per R session
PAGE_BATCH = 6
JOB_MINUTES = 85         # update.JOB_WAIT_MINUTES
FLUSH_MINUTES = 10       # commit and push at least this often (with --push)
FLUSH_COUNT = 30         # ... or after this many preprints
# (re-entrant: flush() holds it while commit() logs and saves the progress;
# with a plain lock the run of 15 December 2026 stood still there)
LOCK = threading.RLock()
LOG_LOCK = threading.Lock()
# held while files in the repository are written (a saved preprint) and while
# git commits, pulls and pushes: a file written during `pull --rebase
# --autostash` made git stop ("cannot rebase: You have unstaged changes")
GIT_LOCK = threading.Lock()


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def log(msg):
    with LOG_LOCK:
        print(f"{dt.datetime.now():%H:%M:%S} {msg}", flush=True)


def published_key(line):
    # index.json mixes "2026-12-15 05:01:08" and "2026-12-15T05:01:08.123"
    s = str(line.get("published") or "").replace("T", " ")
    return s[:19]


def module_versions(result):
    # per check, the metacheck version that made it: module_runs, else `added`,
    # else the result's own version
    runs = result.get("module_runs") or {}
    added = result.get("added") or {}
    return {m: (runs.get(m) or added.get(m) or {}).get("metacheck_version") or result.get("metacheck_version")
            for m in (result.get("modules") or {})}


# ── pCloud, as a folder on this computer ──────────────────────────────────────
def pcloud_path(drive, folder):
    return os.path.join(drive, folder.lstrip("/"))


def earlier_zip(result, drive):
    was = result.get("pcloud") or {}
    if not (drive and was.get("folder") and was.get("files_zip")):
        return None
    p = os.path.join(pcloud_path(drive, was["folder"]), was["files_zip"])
    return p if os.path.isfile(p) else None


def copy_atomic(src, dest):
    tmp = dest + ".part"
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)


def store_crate(drive, folder, crate_dir):
    # the crate's files into the preprint's folder; its earlier openscales/
    # removed first (Daniel, 13 December 2026: only the newest crate)
    target = pcloud_path(drive, folder)
    os.makedirs(target, exist_ok=True)
    shutil.rmtree(os.path.join(target, "openscales"), ignore_errors=True)
    stored = []
    for root, _, files in os.walk(crate_dir):
        for f in files:
            src = os.path.join(root, f)
            rel = os.path.relpath(src, crate_dir).replace(os.sep, "/")
            dest = os.path.join(target, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            copy_atomic(src, dest)
            stored.append(rel)
    return sorted(stored)


def store_crate_zip(drive, folder, crate_zip):
    stage = tempfile.mkdtemp(prefix="crate_")
    try:
        with zipfile.ZipFile(crate_zip) as z:
            for info in z.infolist():
                parts = [p for p in info.filename.split("/") if p not in ("", ".")]
                if info.is_dir() or not parts or ".." in parts or len(parts) > 4:
                    continue
                dest = os.path.join(stage, *parts)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "wb") as f:
                    f.write(z.read(info))
        return store_crate(drive, folder, stage)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def zip_downloads(keep_dir, dest):
    # a files.zip as the server makes it: downloaded/<repository>/<path>
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _, files in os.walk(keep_dir):
            for f in files:
                src = os.path.join(root, f)
                z.write(src, "downloaded/" + os.path.relpath(src, keep_dir).replace(os.sep, "/"))


def git(*args, check=True, timeout=600):
    # as update.git(), but git can never wait for an answer (on Windows it
    # asks "Unlink of file ... failed. Should I try again? (y/n)" when a file
    # is in use; a run on 15 December 2026 hung there), and with a time limit
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASK_YESNO="false")
    try:
        r = subprocess.run(["git", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise update.NotStored(f"git {args[0]}: no answer within {timeout} s")
    if check and r.returncode:
        raise update.NotStored(f"git {args[0]}: {(r.stderr or r.stdout).strip()[-500:]}")
    return r


def kill_tree(proc):
    # on Windows Rscript.exe starts R in a process of its own, which kill()
    # would leave running
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()
    try:
        proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        pass


# ── the work ──────────────────────────────────────────────────────────────────
class Rerun:
    def __init__(self, args):
        self.args = args
        self.data_dir = args.data_dir
        self.papers_dir = os.path.join(args.data_dir, "papers")
        self.work = tempfile.mkdtemp(prefix="rerun_")
        self.progress = load(args.progress, {"done": {}, "failed": {}, "started": now()})
        self.saved = []              # ids saved since the last flush
        self.last_flush = time.time()
        self.server_q = queue.Queue()
        self.server_jobs = 0
        self.env = dict(os.environ)
        if args.renviron:
            self.env["R_ENVIRON_USER"] = args.renviron
            self.keys = read_renviron(args.renviron)
        else:
            self.keys = {}
        if args.pandoc and not self.env.get("RSTUDIO_PANDOC"):
            # rmarkdown's pandoc (outside RStudio it finds none by itself)
            self.env["RSTUDIO_PANDOC"] = args.pandoc
        if args.llm_model:
            # the power check's language model (rerun.R); e.g. the SURF GPU
            # workspace's gpt-oss:120b through an SSH tunnel
            self.env["RERUN_LLM_MODEL"] = args.llm_model
            self.env["OLLAMA_BASE_URL"] = args.llm_url
            args.server_power = False
        if args.cache_dir:
            # metacheck's lasting caches, above all the repositories' listings
            # (rerun.R), kept for later reruns
            os.makedirs(args.cache_dir, exist_ok=True)
            self.env["RERUN_CACHE_DIR"] = os.path.abspath(args.cache_dir)
        if args.rlib:
            self.env["R_LIBS"] = args.rlib + os.pathsep + self.env.get("R_LIBS", "")
        self.stop = False

    # which checks run here, and whether the server may be needed
    def plan(self):
        a = self.args
        asked = ALL if a.checks == "all" else [m.strip() for m in (a.checks or "").split(",") if m.strip()]
        self.repro = "reproducibility_check" in asked
        self.local = [m for m in asked if m != "reproducibility_check"]
        # reproducibility_check alone: the chain runs here first, to learn
        # whether there is code to run (and with it the crate)
        if self.repro and not self.local:
            self.local = list(CHAIN)
        self.crate = "repo_check" in self.local

    def select(self):
        a = self.args
        index = {p["id"]: p for p in load(os.path.join(self.data_dir, "index.json"), {"papers": []})["papers"]}
        # newest first; --oldest-first the other way round, to meet the sites'
        # hourly run in the middle when it checks preprints again on the
        # server (update.py queue_reruns(), newest first)
        ids = a.ids or [p["id"] for p in sorted(index.values(), key=published_key, reverse=not a.oldest_first)]
        out = []
        for i in ids:
            if i not in index:
                log(f"{i}: not in index.json; left out")
                continue
            if i in self.progress["done"] and not a.ids:
                continue
            if i in self.progress["failed"] and not (a.retry_failed or a.ids):
                continue
            out.append(i)
        if a.older_than:
            keep = []
            limit = update.version_key(a.older_than)
            wanted = ALL if a.checks == "all" else self.local + (["reproducibility_check"] if self.repro else [])
            for i in out:
                r = update.load_result(self.papers_dir, i, {})
                v = module_versions(r)
                # a check the result lacks counts as old
                if any(update.version_key(v.get(m)) < limit for m in wanted):
                    keep.append(i)
            out = keep
        if a.max:
            out = out[:a.max]
        return out

    # one R session for a batch of jobs (`timeout`: seconds one job may take);
    # `each(id, out, error)` is called for
    # every job as soon as R has written its result, so a slow preprint does
    # not hold back the others of its batch. Returns {id: (out, error)}.
    def run_r(self, jobs, timeout, each=None):
        path = os.path.join(self.work, f"jobs_{threading.get_ident()}_{time.time_ns()}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(jobs, f)
        cmd = [self.args.rscript, os.path.join(HERE, "rerun.R"), path]
        if self.args.metacheck:
            cmd.append(self.args.metacheck)
        errlog = path + ".log"
        outs = {}

        def collect(final=False, err=""):
            for j in jobs:
                if j["id"] in outs:
                    continue
                res = None
                if os.path.exists(j["out"] + ".error"):
                    with open(j["out"] + ".error", encoding="utf-8", errors="replace") as f:
                        res = (None, f.read().strip()[:800])
                elif os.path.exists(j["out"] + ".done"):
                    with open(j["out"], encoding="utf-8") as f:
                        res = (json.load(f), None)
                elif final:
                    res = (None, "R stopped before it was done: " + err)
                if res:
                    outs[j["id"]] = res
                    if each:
                        try:
                            each(j["id"], *res)
                        except Exception as e:
                            self.fail(j["id"], f"{type(e).__name__}: {e}\n{traceback.format_exc()[-600:]}")

        stalled = None
        with open(errlog, "w", encoding="utf-8") as lf:
            proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, env=self.env)
            last, n_done = time.time(), 0
            while proc.poll() is None:
                collect()
                if len(outs) > n_done:
                    last, n_done = time.time(), len(outs)
                if time.time() - last > timeout:
                    # one preprint took too long (a download that hangs, as on
                    # 15 December 2026): R is stopped; that preprint fails and
                    # the others of the batch go on in a new R session
                    kill_tree(proc)
                    stalled = next((j for j in jobs if j["id"] not in outs), None)
                    break
                time.sleep(3)
        try:
            with open(errlog, encoding="utf-8", errors="replace") as f:
                err = f.read().strip()[-800:]
        except OSError:
            err = ""
        if stalled:
            collect()
            if stalled["id"] not in outs:
                outs[stalled["id"]] = (None, f"stopped after {timeout // 60} minutes without a result")
                if each:
                    each(stalled["id"], *outs[stalled["id"]])
            rest = [j for j in jobs if j["id"] not in outs]
            if rest:
                outs.update(self.run_r(rest, timeout, each))
            return outs
        collect(final=True, err=err)
        return outs

    # the next preprints to check (newest first), shared by the R sessions here
    # and the server (--server-whole)
    def take(self, n):
        with LOCK:
            out = []
            while self.todo and len(out) < n:
                out.append(self.todo.popleft())
            return out

    # the job for one preprint, or None when it cannot be checked
    def prepare(self, i):
        result = update.load_result(self.papers_dir, i)
        if not result or not isinstance(result.get("paper"), dict):
            self.fail(i, "its result does not hold the paper as converted")
            return None
        d = os.path.join(self.work, i)
        os.makedirs(d, exist_ok=True)
        if result["paper"].get("text_withheld"):
            # (medRxiv: a licence that does not allow sharing the text; the
            # stored paper has none) converted again from the file on
            # pCloud, used here only, and withheld again when saved
            try:
                result["paper"] = self.convert_again(result)
            except Exception as e:
                self.fail(i, f"its text is withheld and converting it again failed: {type(e).__name__}: {e}")
                return None
        src = os.path.join(d, "result.json")
        with open(src, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False)
        zip_path = earlier_zip(result, self.args.pcloud_drive)
        job = {"id": i, "result": src, "checks": self.local, "zip": zip_path,
               "out": os.path.join(d, "local.json"), "name": i,
               "probe": self.repro, "page": "unless_code" if self.repro else True}
        if self.crate:
            job["crate"] = os.path.join(d, "crate")
        if self.crate and self.args.pcloud_drive:
            job["keep"] = os.path.join(d, "keep")
        return job

    # files in the repositories of the stored result (repo_check's table)
    def repo_files(self, job):
        try:
            with open(job["result"], encoding="utf-8") as f:
                t = ((json.load(f).get("modules") or {}).get("repo_check") or {}).get("table")
            return len(t) if isinstance(t, list) else 0
        except (OSError, ValueError):
            return 0

    def local_batch(self, ids):
        jobs = [j for j in (self.prepare(i) for i in ids) if j]
        if self.whole_ok() and self.args.big_repo:
            # a repository of hundreds of files takes this computer longer than
            # the stall limit (15 December 2026: 219 to 6,512 files, every one
            # stopped after 30 minutes): the server checks those as a whole
            for j in [j for j in jobs if self.repo_files(j) > self.args.big_repo]:
                jobs.remove(j)
                j["server_why"] = f"{self.repo_files(j)} files in its repositories"
                self.server_q.put((j, {"modules": {}, "metacheck_version": None}))
                log(f"{j['id']}: queued for the server as a whole ({j['server_why']})")
        if not jobs:
            return
        by_id = {j["id"]: j for j in jobs}

        def each(i, out, err):
            if err and self.whole_ok():
                # every check asked for: the server can do the whole check
                # instead (as the hourly run does; for example a repository of
                # hundreds of OSF files whose listing takes longer here)
                job = by_id[i]
                job["server_why"] = f"the checks here failed: {err[:200]}"
                self.server_q.put((job, {"modules": {}, "metacheck_version": None}))
                log(f"{i}: local checks failed ({err[:120]}); queued for the server instead")
            elif err:
                self.fail(i, f"local checks: {err}")
            else:
                self.after_local(by_id[i], out)
        self.run_r(jobs, timeout=self.args.stall_minutes * 60, each=each)

    def after_local(self, job, out):
        i = job["id"]
        probe = out.get("repro_probe")
        code = self.repro and probe and probe.get("traffic_light") != "na"
        # the power check uses the server's language model (qwen, through
        # Ollama; surf-research-cloud app/llm_modules.R) for the paragraphs it
        # finds, and ethics_check reads power's result: when power found
        # something, the server's result is the one to keep
        power = (out["modules"].get("power") or {}).get("traffic_light") not in (None, "na")
        if code or (power and self.args.server_power):
            job["server_why"] = "code to run" if code else "power analysis (language model)"
            self.server_q.put((job, out))
            log(f"{i}: local checks done; queued for the server ({job['server_why']})")
            return
        if self.repro and probe:
            # nothing to run: the check's result is the one without running code
            # (rerun.R put it in `modules` and built the page)
            out["modules"]["reproducibility_check"] = probe["result"]
        if not out.get("report_html"):
            # (with repro the page waits until the results are complete)
            out = self.build_page(job, out)
            if out is None:
                return
        self.save(job, out, server=None)

    def convert_again(self, result):
        # the paper as converted, from the preprint's file on pCloud, by the
        # server (kind=convert: bibr, or GROBID when bibr fails)
        was = result.get("pcloud") or {}
        if not (self.args.pcloud_drive and was.get("folder") and was.get("preprint_file")):
            raise RuntimeError("its file is not on pCloud")
        path = os.path.join(pcloud_path(self.args.pcloud_drive, was["folder"]), was["preprint_file"])
        with open(path, "rb") as f:
            data = f.read()
        name = was["preprint_file"]
        ctype = "application/xml" if name.lower().endswith(".xml") else "application/pdf"
        while not self.server_free():
            time.sleep(30)
        j = update.post_job({"kind": "convert", "crossref": "true"}, file=(name, data, ctype))
        end = time.time() + 30 * 60
        while time.time() < end:
            time.sleep(10)
            st = get(f"{SERVER}/jobs/{j['id']}")
            if st.get("status") == "done":
                return get(f"{SERVER}/jobs/{j['id']}/result")
            if st.get("status") == "failed":
                raise RuntimeError(st.get("error") or "the conversion failed")
        raise RuntimeError("the conversion took longer than 30 minutes")

    def build_page(self, job, out, server_modules=None):
        # the page from the stored results with the new ones in their place
        # (the result as given to R: with the full text also when it is withheld)
        i = job["id"]
        with open(job["result"], encoding="utf-8") as f:
            result = json.load(f)
        result["modules"] = {**(result.get("modules") or {}), **out["modules"], **(server_modules or {})}
        src = os.path.join(self.work, i, "merged.json")
        with open(src, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False)
        pj = {"id": i, "result": src, "checks": [], "zip": None, "page": True,
              "out": os.path.join(self.work, i, "page.json")}
        res, err = self.run_r([pj], timeout=20 * 60)[i]
        if err:
            self.fail(i, f"report page: {err}")
            return None
        out["report_html"] = res["report_html"]
        out["order"] = res.get("order")
        return out

    # after a whole check on the server: the checks left to this computer (power
    # and ethics_check, with the model here), and the page from all results
    def finish_here(self, job, out, server_modules, checks):
        i = job["id"]
        with open(job["result"], encoding="utf-8") as f:
            result = json.load(f)
        result["modules"] = {**(result.get("modules") or {}), **server_modules}
        src = os.path.join(self.work, i, "merged.json")
        with open(src, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False)
        pj = {"id": i, "result": src, "checks": checks, "zip": None, "page": True,
              "out": os.path.join(self.work, i, "here.json")}
        res, err = self.run_r([pj], timeout=self.args.stall_minutes * 60)[i]
        if err:
            self.fail(i, f"{', '.join(checks)} here: {err}")
            return None
        out["modules"].update(res["modules"])
        out["metacheck_version"] = res.get("metacheck_version")
        out["report_html"] = res["report_html"]
        out["order"] = res.get("order")
        return out

    # ── the server, for the reproducibility check ──
    def server_free(self):
        try:
            h = get(f"{SERVER}/health", tries=1)
        except (urllib.error.URLError, TimeoutError, ValueError):
            return False
        busy = (h.get("jobs_running") or 0) + (h.get("jobs_waiting") or 0)
        return h.get("status") == "ok" and not h.get("draining") and busy < self.args.server_busy

    # every check asked for, so the server can check a preprint as a whole
    def whole_ok(self):
        return self.repro and self.local == [m for m in ALL if m != "reproducibility_check"]

    def server_loop(self, pool):
        running = set()
        while True:
            running = {f for f in running if not f.done()}
            if self.stop and self.server_q.empty() and not running:
                return
            # (a place is free once the server is done with its job: the page
            # and saving here do not hold it)
            if self.server_jobs >= self.args.places or not self.server_free():
                time.sleep(20)
                continue
            if not self.server_q.empty():
                job, out = self.server_q.get()
            else:
                # a free place and nothing waiting for it: the server checks the
                # next preprint as a whole (--server-whole), next to the R
                # sessions here, so its places do not stand empty
                ids = self.take(1) if self.args.server_whole and self.whole_ok() else []
                job = self.prepare(ids[0]) if ids else None
                if not job:
                    time.sleep(20)
                    continue
                job["server_why"] = "a free place"
                out = {"modules": {}, "metacheck_version": None}
            with LOCK:
                self.server_jobs += 1
            running.add(pool.submit(self.server_one, job, out))
            time.sleep(20)       # the server counts the new job before the next is sent

    def server_one(self, job, out):
        released = [False]

        def release():
            # the job's place on the server is free again (once)
            if not released[0]:
                released[0] = True
                with LOCK:
                    self.server_jobs -= 1
        try:
            self.server_job(job, out, release)
        finally:
            release()

    def server_job(self, job, out, release):
        i = job["id"]
        try:
            with open(job["result"], encoding="utf-8") as f:
                result = json.load(f)
            data = json.dumps(result["paper"], ensure_ascii=False).encode("utf-8")
            downloaded = None
            z = earlier_zip(result, self.args.pcloud_drive)
            if z and os.path.getsize(z) <= update.MAX_REQUEST - len(data):
                with open(z, "rb") as f:
                    downloaded = f.read()
            # whole (no checks made here: they failed, or the server had a free
            # place): every check, as the hourly run asks for them
            # (update.run_job()); with a model here (--llm-model) power and
            # ethics_check, which reads power's result, are left to this
            # computer, so that they use that model (finish_here()).
            # Otherwise only what the server is needed for, of the checks asked:
            # the code (with codebook_check and scale_check, which the run of
            # the code reads), and power with the server's model
            # (--no-server-power to keep the one made here)
            whole = not out["modules"]
            here = HERE_LLM if (whole and self.args.llm_model) else []
            code = whole or job.get("server_why") in ("code to run",)
            if whole:
                mods = [m for m in update.MODULES.split(",") if m not in here]
            else:
                mods = ["codebook_check", "scale_check"] if code else []
                if self.args.server_power and "power" in self.local:
                    mods += [m for m in HERE_LLM if m in self.local]
            fields = {"kind": "check", "report": "false", "paper": "false",
                      "modules": ",".join(mods),
                      "run_code": "true" if code else "false", "crossref": "true",
                      "keep_files": "true", "rocrate": "true", "rocrate_name": i}
            if self.keys.get("OSF_PAT"):
                fields["key_osf"] = self.keys["OSF_PAT"]
            for attempt in range(3):
                try:
                    j = update.post_job(fields, file=(i + ".json", data, "application/json"), downloaded=downloaded)
                    break
                except (urllib.error.URLError, TimeoutError) as e:
                    if attempt == 2:
                        raise
                    time.sleep(120)
            downloaded = None
            log(f"{i}: sent to the server (job {j['id']})")
            end = time.time() + JOB_MINUTES * 60
            status = {}
            while time.time() < end:
                time.sleep(20)
                try:
                    status = get(f"{SERVER}/jobs/{j['id']}")
                except (urllib.error.URLError, TimeoutError):
                    continue
                if status.get("status") in ("done", "failed"):
                    break
            release()
            if status.get("status") != "done":
                msg = status.get("error") or f"still running after {JOB_MINUTES} minutes"
                if update.RESTARTED in msg and job.get("restarts", 0) < 2:
                    job["restarts"] = job.get("restarts", 0) + 1
                    log(f"{i}: the server restarted during the job; queued again")
                    self.server_q.put((job, out))
                    return
                self.fail(i, f"server: {msg}")
                return
            res = get(f"{SERVER}/jobs/{j['id']}/result")
            kept = update.fetch_crate(j["id"], status, update.fetch_kept_files(j["id"], status))
            server_modules = res.get("modules") or {}
            need = [m for m in ALL if m not in here] if whole else \
                mods + (["reproducibility_check"] if code and self.repro else [])
            missing = [m for m in need if m not in server_modules]
            if missing:
                self.fail(i, f"server: no result for {', '.join(missing)}")
                return
            for m in server_modules:
                out.setdefault("where", {})[m] = "server"
            out["server_version"] = res.get("metacheck_version")
            out["server_downloaded"] = res.get("downloaded")
            if here:
                out = self.finish_here(job, out, server_modules, here)
            else:
                out = self.build_page(job, out, server_modules)
            if out is None:
                for k in ("zip", "crate_zip"):
                    if kept.get(k) and os.path.exists(kept[k]):
                        os.remove(kept[k])
                return
            out["modules"].update(server_modules)
            self.save(job, out, server=kept)
        except Exception as e:
            self.fail(i, f"server step: {type(e).__name__}: {e}\n{traceback.format_exc()[-600:]}")

    # ── saving ──
    def fail(self, i, reason):
        log(f"{i}: FAILED: {reason[:400]}")
        with LOCK:
            self.progress["failed"][i] = {"reason": reason[:2000], "when": now()}
            save(self.args.progress, self.progress)

    def save(self, job, out, server=None):
        i = job["id"]
        drive = self.args.pcloud_drive
        with LOCK:
            old = update.load_result(self.papers_dir, i)
            if str(old.get("checked") or "") > self.progress["started"] and not self.args.ids:
                # checked by the hourly run after this run started: newer than ours
                log(f"{i}: checked by the hourly run meanwhile; left as it is")
                self.progress["done"][i] = {"when": now(), "skipped": "newer result"}
                save(self.args.progress, self.progress)
                return
        keys = {}
        new = update.remove_keys({"modules": out["modules"], "report_html": out["report_html"]}, keys)
        failed = [m for m, r in new["modules"].items() if (r or {}).get("traffic_light") == "fail"]
        if failed and not self.args.keep_failing:
            self.fail(i, "; ".join(f"{m} failed: {str(new['modules'][m].get('report'))[:300]}" for m in failed))
            for k in ("zip", "crate_zip"):
                if server and server.get(k) and os.path.exists(server[k]):
                    os.remove(server[k])
            return
        when = now()
        local_v = out.get("metacheck_version") or out.get("server_version")
        # pCloud: the crate and files.zip
        was = dict(old.get("pcloud") or {})
        folder = was.get("folder") or f"{update.PCLOUD_FOLDER}/{i}"
        pc = dict(was, folder=folder)
        if drive:
            try:
                os.makedirs(pcloud_path(drive, folder), exist_ok=True)
                if server:
                    if server.get("zip"):
                        copy_atomic(server["zip"], os.path.join(pcloud_path(drive, folder), "files.zip"))
                        pc["files_zip"] = "files.zip"
                    if server.get("crate_zip"):
                        pc["rocrate_files"] = store_crate_zip(drive, folder, server["crate_zip"])
                        pc.pop("rocrate_error", None)
                    pc["kept_files"] = {k: v for k, v in server.items() if k not in ("zip", "crate_zip")}
                else:
                    keep = os.path.join(self.work, i, "keep")
                    if os.path.isdir(keep) and os.listdir(keep):
                        tmpzip = os.path.join(self.work, i, "files.zip")
                        zip_downloads(keep, tmpzip)
                        copy_atomic(tmpzip, os.path.join(pcloud_path(drive, folder), "files.zip"))
                        pc["files_zip"] = "files.zip"
                        pc["kept_files"] = {"status": "kept", "size": os.path.getsize(tmpzip), "made": "local"}
                    crate = os.path.join(self.work, i, "crate")
                    if self.crate and os.path.isdir(crate) and os.listdir(crate):
                        pc["rocrate_files"] = store_crate(drive, folder, crate)
                        pc.pop("rocrate_error", None)
                if self.crate:
                    pc["rocrate"] = (server or {}).get("rocrate") or out.get("crate")
            except OSError as e:
                pc["rocrate_error"] = f"not stored on pCloud: {e}"[:300]
                log(f"{i}: pCloud: {e}")
            finally:
                for k in ("zip", "crate_zip"):
                    if server and server.get(k) and os.path.exists(server[k]):
                        os.remove(server[k])
        modules = {**(old.get("modules") or {}), **new["modules"]}
        order = [m for m in (out.get("order") or []) if m in modules] + \
                [m for m in modules if m not in (out.get("order") or [])]
        modules = {m: modules[m] for m in order}
        runs = dict(old.get("module_runs") or {})
        for m in new["modules"]:
            where = (out.get("where") or {}).get(m, "local")
            runs[m] = {"metacheck_version": out.get("server_version") if where == "server" else local_v,
                       "checked": when, "where": where}
        # checks never rerun keep what made them
        for m in modules:
            if m not in runs:
                a = (old.get("added") or {}).get(m)
                runs[m] = {"metacheck_version": (a or {}).get("metacheck_version") or old.get("metacheck_version"),
                           "checked": (a or {}).get("checked") or old.get("checked"), "where": "server"}
        whole = all(runs[m]["checked"] == when for m in modules)
        result = dict(old)
        result["rerun"] = {"checked": when, "checks": sorted(new["modules"]), "metacheck_version": local_v,
                           "server_metacheck_version": out.get("server_version"),
                           "files_used": out.get("files_used"), "server_downloaded": out.get("server_downloaded"),
                           "before": {"metacheck_version": old.get("metacheck_version"),
                                      "checked": old.get("checked")}}
        if whole:
            result["metacheck_version"] = local_v
            result["checked"] = when
            result.pop("added", None)
        result["modules"] = modules
        result["module_runs"] = {m: runs[m] for m in modules}
        result["modules_run"] = list(modules)
        result["errors"] = [{"module": k, "report": m.get("report")}
                            for k, m in modules.items() if m.get("traffic_light") == "fail"]
        result["report_page"] = True
        result["page"] = {"metacheck_version": local_v, "made": when}
        if drive:
            result["pcloud"] = pc
        for name, n in keys.items():
            result.setdefault("keys_removed", {})[name] = (result.get("keys_removed") or {}).get(name, 0) + n
        # (each preprint is saved by one thread only; the files are committed
        # once its id is in self.saved)
        # medRxiv: a licence that does not allow sharing the paper keeps its
        # text out of the stored paper (kept as it was) and of the page
        licence = (result.get("preprint") or {}).get("licence") or ""
        page_paper = result.get("paper")
        if hasattr(update, "OPEN_LICENCES") and licence not in update.OPEN_LICENCES:
            page_paper = None
            if isinstance(result.get("paper"), dict) and not result["paper"].get("text_withheld"):
                result["paper"] = update.withhold_text(result["paper"])
        with GIT_LOCK:
            if "licence" in inspect.signature(update.save_page).parameters:
                update.save_page(new["report_html"], self.args.site_dir, i, page_paper, licence,
                                 preprint=result["preprint"])
            else:
                update.save_page(new["report_html"], self.args.site_dir, i, page_paper,
                                 preprint=result["preprint"])
            report_card.make(self.args.site_dir, i, result["preprint"]["title"])
            update.save_result_file(self.papers_dir, i, result)
        with LOCK:
            self.progress["done"][i] = {"when": when, "server": bool(server),
                                        "lights": {m: (r or {}).get("traffic_light") for m, r in new["modules"].items()}}
            self.progress["failed"].pop(i, None)
            save(self.args.progress, self.progress)
            self.saved.append(i)
        shutil.rmtree(os.path.join(self.work, i), ignore_errors=True)
        lights = ", ".join(f"{m.replace('_check', '')} {(r or {}).get('traffic_light')}"
                           for m, r in new["modules"].items() if m in CHAIN + ["reproducibility_check"])
        log(f"{i}: saved ({'server' if server else 'local'}; {lights})")

    # ── git ──
    def flush(self, force=False):
        with LOCK:
            due = self.saved and (force or len(self.saved) >= FLUSH_COUNT
                                  or time.time() - self.last_flush > FLUSH_MINUTES * 60)
            if not due:
                return
            ids = list(self.saved)
            self.saved = []
            self.last_flush = time.time()
            try:
                with GIT_LOCK:
                    self.commit(ids)
            except Exception as e:
                log(f"commit/push failed, tried again at the next flush: {type(e).__name__}: {e}")
                self.saved = ids + self.saved

    def commit(self, ids):
        g = git
        paths = []
        for i in ids:
            paths += [os.path.join("data", "papers", i + ".json.gz"), os.path.join(i, "index.html")]
            if os.path.exists(os.path.join(i, "card.jpg")):
                paths.append(os.path.join(i, "card.jpg"))
        g("add", "--", *paths)
        if g("diff", "--cached", "--quiet", check=False).returncode:
            g("commit", "-q", "-m", f"Check {len(ids)} preprints again (rerun.py)")
        if not self.args.push:
            self.write_lists(ids)
            return
        for attempt in range(5):
            r = g("pull", "--rebase", "--autostash", "origin", "main", check=False)
            if r.returncode:
                g("rebase", "--abort", check=False)
                raise update.NotStored("pull --rebase: " + (r.stderr or r.stdout)[-400:])
            self.write_lists(ids)
            g("add", "data/index.json", "data/tally.json", "data/modules")
            if g("diff", "--cached", "--quiet", check=False).returncode:
                g("commit", "-q", "-m", f"Lists after checking {len(ids)} preprints again")
            r = g("push", "origin", "HEAD:main", check=False)
            if r.returncode == 0:
                log(f"pushed {len(ids)} preprints")
                return
            # someone pushed in between: the lists are made again after the pull
            if g("log", "-1", "--format=%s").stdout.startswith("Lists after"):
                # (--keep: the files of preprints being saved now stay)
                g("reset", "-q", "--keep", "HEAD~1", check=False)
            time.sleep(20)
        raise update.NotStored("push refused five times")

    def write_lists(self, ids):
        index = {p["id"]: p for p in load(os.path.join(self.data_dir, "index.json"), {"papers": []})["papers"]}
        for i in ids:
            r = update.load_result(self.papers_dir, i)
            if r and i in index:
                index[i] = index_line(r)
        update.write_index_and_tally(self.data_dir, index, ids)

    # ── the whole run ──
    def pending(self):
        # results saved by an earlier run that was stopped before it committed them
        r = git("status", "--porcelain", "--", "data/papers", check=False)
        ids = []
        for line in r.stdout.splitlines():
            name = os.path.basename(line[3:].strip().strip('"'))
            if name.endswith(".json.gz"):
                ids.append(name[:-len(".json.gz")])
        return ids

    def run(self):
        self.plan()
        self.saved = self.pending()
        if self.saved:
            log(f"{len(self.saved)} results of an earlier run are not committed yet; they go with the first commit")
        ids = self.select()
        log(f"{len(ids)} preprints; checks here: {', '.join(self.local) or 'none'}; "
            f"code on the server: {'yes' if self.repro else 'no'}; crate: {'yes' if self.crate else 'no'}")
        if self.args.page_only:
            self.local, self.repro, self.crate = [], False, False
        self.todo = collections.deque(ids)
        # more threads than places: a thread goes on with the page and saving
        # after its job has left the server
        server_pool = cf.ThreadPoolExecutor(self.args.places * 4)
        server_thread = threading.Thread(target=self.server_loop, args=(server_pool,), daemon=True)
        server_thread.start()

        def flusher():
            while not self.finished:
                time.sleep(60)
                self.flush()
        self.finished = False
        threading.Thread(target=flusher, daemon=True).start()
        def worker():
            # the next preprints, newest first, until none are left (the
            # server takes some too, with --server-whole)
            while not self.finished:
                b = self.take(LOCAL_BATCH)
                if not b:
                    return
                try:
                    self.local_batch(b)
                except Exception as e:
                    log(f"batch {b}: {type(e).__name__}: {e}")
                self.flush()
        try:
            with cf.ThreadPoolExecutor(self.args.workers) as pool:
                for f in [pool.submit(worker) for _ in range(self.args.workers)]:
                    f.result()
            # the server's queue: wait for it, still flushing
            self.stop = True
            while server_thread.is_alive():
                server_thread.join(60)
                self.flush()
        finally:
            self.stop = True
            self.finished = True
            server_pool.shutdown(wait=True)
            self.flush(force=True)
            shutil.rmtree(self.work, ignore_errors=True)
        log(f"done: {len(self.progress['done'])} done in all, {len(self.progress['failed'])} failed in all")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("ids", nargs="*", metavar="ID")
    p.add_argument("--checks", default="all", help="'all' or checks separated by commas")
    p.add_argument("--page-only", action="store_true", help="only the report pages, from the stored results")
    p.add_argument("--older-than", metavar="VERSION",
                   help="only preprints with an asked check made by an older metacheck")
    p.add_argument("--max", type=int, default=0)
    p.add_argument("--workers", type=int, default=3, help="R sessions at once")
    p.add_argument("--places", type=int, default=3, help="jobs of this run on the server at once")
    p.add_argument("--server-busy", type=int, default=3,
                   help="send a job only while the server has fewer jobs than this")
    p.add_argument("--no-server-power", dest="server_power", action="store_false",
                   help="keep the power check made here (without a language model)")
    p.add_argument("--server-whole", action="store_true",
                   help="when the server has a free place and no job waits for it, it checks the "
                        "next preprint as a whole (with --llm-model: all but power and ethics_check, "
                        "which then run here)")
    p.add_argument("--oldest-first", action="store_true",
                   help="the oldest preprints first (the hourly run checks again from the newest)")
    p.add_argument("--big-repo", type=int, default=200,
                   help="with every check asked for: a preprint whose stored repositories hold more "
                        "files than this goes to the server as a whole (0: never)")
    p.add_argument("--stall-minutes", type=int, default=15,
                   help="stop a preprint's local checks after this many minutes")
    p.add_argument("--stack-seconds", type=int, default=900)
    p.add_argument("--llm-model", help="the power check's language model here, e.g. ollama/gpt-oss:120b-capped")
    p.add_argument("--llm-url", default="http://localhost:11435", help="its Ollama (OLLAMA_BASE_URL)")
    p.add_argument("--cache-dir", default=os.path.join(os.path.expanduser("~"), "metacheck_cache"),
                   help="metacheck's lasting caches (the repositories' listings), kept for later "
                        "reruns; '' for none")
    p.add_argument("--retry-failed", action="store_true")
    p.add_argument("--keep-failing", action="store_true", help="save a preprint also when a check failed")
    p.add_argument("--push", action="store_true")
    p.add_argument("--pcloud-drive", metavar="FOLDER", help="pCloud's Applications/metacheck")
    p.add_argument("--renviron")
    p.add_argument("--rlib", help="an R library put first (metacheck)")
    p.add_argument("--metacheck", metavar="FOLDER", help="metacheck's code, loaded in place of the installed one")
    p.add_argument("--rscript", default="Rscript")
    p.add_argument("--pandoc", default=next((d for d in (r"C:\Program Files\RStudio\resources\app\bin\quarto\bin\tools",)
                                             if os.path.isfile(os.path.join(d, "pandoc.exe"))), None),
                   help="the folder with pandoc, for the report pages")
    p.add_argument("--progress", default=os.path.join(HERE, "..", "..", "rerun_progress.json"))
    p.add_argument("--data-dir", default="data")
    p.add_argument("--site-dir", default=".")
    args = p.parse_args()
    if args.page_only:
        args.checks = ""
    # every thread's stack, written now and then: when a run stands still,
    # this shows where (rerun_progress.json.stacks)
    stacks = open(args.progress + ".stacks", "w")
    faulthandler.dump_traceback_later(args.stack_seconds, repeat=True, file=stacks)
    r = Rerun(args)
    r.run()
    faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":
    sys.exit(main())
