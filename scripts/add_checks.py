# Adds checks to preprints that were checked before, and builds their report
# pages again, without running the other checks again: their results are taken
# from the stored result as they are, also the reproducibility check's, so no
# code of a paper is run. For example after a new check was added to metacheck.
# Runs on a computer with R and metacheck, not on the SURF server.
#
#   python scripts/add_checks.py --add scale_check
#           (every checked preprint whose result does not have the check yet)
#   python scripts/add_checks.py --add scale_check 5eu9m_v2 2zxhg_v1
#           (these preprints, also when they have the check already)
#   python scripts/add_checks.py --add scale_check --max 50
#           (at most 50 preprints; run again for the next ones)
#   python scripts/add_checks.py --add scale_check --pcloud-drive P:/Applications/metacheck
#           (reads each preprint's files.zip from pCloud's drive; without it,
#           from pCloud with PCLOUD_TOKEN and PCLOUD_HOST when they are set)
#   python scripts/add_checks.py --add scale_check --metacheck C:/.../metacheck
#           (that folder's metacheck code in place of the installed metacheck)
#
# The checks themselves and the page are made by add_checks.R (see there for
# which checks run as well because a later one needs their result). A check
# uses the files an earlier check downloaded (files.zip) and downloads from the
# repositories only what is not in it; --kept-files-only leaves out the
# preprints that have a repository but no files.zip, so no repository is asked
# for files.
#
# What changes for a preprint: in its result file the new checks' results (in
# `modules`, at their place in the page's order), `modules_run`, `errors`, and
# `added` (per added check: the metacheck version that made it and when); its
# report page and the page's picture. The line at the page's top keeps the day
# and the metacheck of the preprint's check and names each added check with
# its own (made_line()). The explanations of how each check works are those of
# the metacheck that builds the page, also for the results made earlier. `metacheck_version` and `checked` stay as
# they are: they say what made the other results, and the rule for checking a
# preprint again (update.is_current()) goes by them. A preprint whose new
# check fails keeps its old files.
#
# Nothing is committed: commit the changed files in data/ and the report pages
# afterwards (pull first; the hourly run pushes often).

import argparse
import datetime as dt
from html import escape as html_escape
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import report_card
import update
from redo import index_line
from update import load

HERE = os.path.dirname(os.path.abspath(__file__))
BATCH = 20      # preprints per R session: R and metacheck are started once for them


def files_zip(result, drive, folder):
    # the path of the preprint's files.zip (from pCloud's drive, or fetched
    # from pCloud into `folder`), or None when it has none or it cannot be read
    was = result.get("pcloud") or {}
    if not (was.get("folder") and was.get("files_zip")):
        return None
    path = f"{was['folder']}/{was['files_zip']}"
    if drive:
        local = os.path.join(drive, path.lstrip("/"))
        return local if os.path.isfile(local) else None
    if update.pcloud_on():
        data = update.pcloud_fetch(path, update.MAX_REQUEST)
        if data:
            local = os.path.join(folder, result["preprint"]["osf_id"] + ".files.zip")
            with open(local, "wb") as f:
                f.write(data)
            return local
    return None


def has_repository(result):
    # whether an earlier check found a repository with the paper
    light = ((result.get("modules") or {}).get("repo_check") or {}).get("traffic_light")
    return light not in (None, "na")


def made_line(html, result):
    # The line at the top of the page says the day the page was built and the
    # metacheck that built it. Put back to the day and the metacheck of the
    # preprint's check, which made every result but the added ones, with the
    # added checks named after it, each with its own day and metacheck.
    added = result.get("added") or {}
    parts = [f"{(result.get('modules', {}).get(m) or {}).get('title') or m} added "
             f"{a['checked'][:10]} with Metacheck {a['metacheck_version']}" for m, a in added.items()]
    line = (f"{str(result.get('checked') or '')[:10]} · Metacheck {result.get('metacheck_version')}"
            + "".join(" · " + html_escape(p) for p in parts))
    return re.sub(r'(<p class="meta">\s*)\d{4}-\d{2}-\d{2} · Metacheck [0-9.]+', lambda m: m.group(1) + line,
                  html, count=1)


def save_added(osf_id, old, out, asked, papers_dir, site_dir):
    # the stored result with the new checks' results, and the new page; the
    # reason as text when a new check failed (nothing is saved then)
    keys = {}
    new = update.remove_keys({"modules": out["modules"], "report_html": out["report_html"]}, keys)
    failed = [m for m in asked if (new["modules"].get(m) or {}).get("traffic_light") == "fail"]
    if failed:
        return "; ".join(f"{m} failed: {str(new['modules'][m].get('report'))[:300]}" for m in failed)
    if keys:
        print(f"{osf_id}: removed {sum(keys.values())} key(s) from the result: {keys}", flush=True)
    modules = {**old.get("modules", {}), **{m: new["modules"][m] for m in asked}}
    order = [m for m in out["order"] if m in modules] + [m for m in modules if m not in out["order"]]
    modules = {m: modules[m] for m in order}
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    old["modules"] = modules
    old["modules_run"] = list(modules)
    old["errors"] = [{"module": k, "report": m.get("report")}
                     for k, m in modules.items() if m.get("traffic_light") == "fail"]
    old["report_page"] = True
    for name, n in keys.items():
        old.setdefault("keys_removed", {})[name] = old.get("keys_removed", {}).get(name, 0) + n
    # which metacheck made each added check, and when; the page is built by
    # the newest of them
    added = old.setdefault("added", {})
    for m in asked:
        added[m] = {"metacheck_version": out["metacheck_version"], "checked": now}
    old["page"] = {"metacheck_version": out["metacheck_version"], "made": now}
    update.save_page(made_line(new["report_html"], old), site_dir, osf_id, old.get("paper"),
                     preprint=old.get("preprint"))
    report_card.make(site_dir, osf_id, old["preprint"]["title"])
    update.save_result_file(papers_dir, osf_id, old)
    return None


def run_batch(ids, asked, args, papers_dir):
    # the checks of `ids` in one R session; returns the preprints done and
    # those that failed (with the reason)
    done, failed = [], {}
    work = tempfile.mkdtemp(prefix="add_checks_")
    try:
        jobs, results = [], {}
        for osf_id in ids:
            result = update.load_result(papers_dir, osf_id)
            if not result or not isinstance(result.get("paper"), dict):
                failed[osf_id] = "its result does not hold the paper as converted"
                continue
            zip_path = files_zip(result, args.pcloud_drive, work)
            if args.kept_files_only and not zip_path and has_repository(result):
                failed[osf_id] = "left out: it has a repository but no files.zip (--kept-files-only)"
                continue
            # the result as update.load_result() chose it, for R to read
            src = os.path.join(work, osf_id + ".json")
            with open(src, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False)
            results[osf_id] = result
            jobs.append({"result": src, "checks": asked, "zip": zip_path,
                         "out": os.path.join(work, osf_id + ".out.json")})
        if not jobs:
            return done, failed
        jobs_path = os.path.join(work, "jobs.json")
        with open(jobs_path, "w", encoding="utf-8") as f:
            json.dump(jobs, f)
        cmd = [args.rscript, os.path.join(HERE, "add_checks.R"), "--batch", jobs_path]
        if args.metacheck:
            cmd.append(args.metacheck)
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        for job in jobs:
            osf_id = os.path.basename(job["out"])[:-len(".out.json")]
            if os.path.exists(job["out"] + ".error"):
                with open(job["out"] + ".error", encoding="utf-8", errors="replace") as f:
                    failed[osf_id] = f.read().strip()[:500]
                continue
            if not os.path.exists(job["out"]):
                failed[osf_id] = "R stopped before it was done: " + (r.stderr or "").strip()[-500:]
                continue
            with open(job["out"], encoding="utf-8") as f:
                out = json.load(f)
            reason = save_added(osf_id, results[osf_id], out, asked, papers_dir, args.site_dir)
            if reason:
                failed[osf_id] = reason
            else:
                done.append(osf_id)
                print(f"{osf_id}: added {', '.join(asked)} "
                      f"({', '.join(m + ' ' + str(out['modules'][m].get('traffic_light')) for m in asked)}; "
                      f"{out.get('files_used', 0)} kept files used)", flush=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return done, failed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("ids", nargs="*", metavar="ID",
                        help="preprint versions, such as 5snc8_v4 (none: every one without the checks)")
    parser.add_argument("--add", required=True, metavar="CHECKS",
                        help="the checks to add, separated by commas (scale_check)")
    parser.add_argument("--max", type=int, default=0, help="at most this many preprints (0: no limit)")
    parser.add_argument("--pcloud-drive", metavar="FOLDER",
                        help="pCloud's Applications/metacheck as a folder on this computer")
    parser.add_argument("--kept-files-only", action="store_true",
                        help="leave out preprints with a repository but no files.zip")
    parser.add_argument("--metacheck", metavar="FOLDER",
                        help="a folder with metacheck's code, used in place of the installed metacheck")
    parser.add_argument("--rscript", default="Rscript")
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--site-dir", default=".")
    args = parser.parse_args()
    asked = [m.strip() for m in args.add.split(",") if m.strip()]
    papers_dir = os.path.join(args.data_dir, "papers")
    index = {p["id"]: p for p in load(os.path.join(args.data_dir, "index.json"), {"papers": []})["papers"]}

    if args.ids:
        ids = [i for i in args.ids if i in index]
        for i in args.ids:
            if i not in index:
                print(f"{i}: not in index.json; left out")
    else:
        ids = [i for i, line in index.items() if any(m not in (line.get("lights") or {}) for m in asked)]
    if args.max:
        ids = ids[:args.max]
    print(f"{len(ids)} preprints get {', '.join(asked)}.", flush=True)

    done, failed = [], {}
    for at in range(0, len(ids), BATCH):
        d, f = run_batch(ids[at:at + BATCH], asked, args, papers_dir)
        done += d
        failed.update(f)
        for osf_id, reason in f.items():
            print(f"{osf_id}: not changed: {reason}", flush=True)
        if d:
            # index.json as it is now (it may have been pulled since this
            # started), with the lines of the preprints changed, after each
            # batch, so a run that is stopped loses nothing
            index = {p["id"]: p for p in load(os.path.join(args.data_dir, "index.json"), {"papers": []})["papers"]}
            for osf_id in d:
                index[osf_id] = index_line(update.load_result(papers_dir, osf_id))
            update.write_index_and_tally(args.data_dir, index, d)
    print(f"Added to {len(done)} preprints; {len(failed)} not changed.")


if __name__ == "__main__":
    sys.exit(main())
