# Posts each new PsyArXiv preprint on Mastodon, and answers that post with a
# link to the preprint's Metacheck report once the report page is on the
# website. Called by update.py during its runs; uses only the Python standard
# library.
#
#   python scripts/mastodon_posts.py --show [N]   print the posts for the N
#                     newest preprints on PsyArXiv (default 5), as they would
#                     be sent; sends nothing and needs no key
#
# Switched on by two environment variables (GitHub secrets in the workflow):
#   MASTODON_TOKEN    the account's access key ("Your access token" on the
#                     application's page under Preferences > Development)
#   MASTODON_SERVER   the account's server, e.g. https://mastodon.social
# Without them nothing is posted and nothing changes.
#
# What is posted (Daniel, 5 December 2026):
#   - the announcement: the title and the preprint's PsyArXiv address, public,
#     when a run first lists the preprint. Only version 1 of a preprint: a new
#     version of a preprint is not announced.
#   - the reply: a link to the report, as an answer to the announcement and
#     "unlisted" (it shows under the announcement and on the account's page,
#     not in public timelines, so followers see each preprint once). It is
#     sent at the start of a run, only when the report page answers on the
#     website: pages go on the website at the end of the run that made them.
#     When the report is on a newer version (the preprint was at version 2 by
#     the time it was checked), the reply links to that one.
# Not posted: preprints listed before this was switched on, the older preprints
# the runs work through, and checks done again.
#
# data/posted.json keeps, per preprint (its id without the version), what was
# posted, so a reply finds its announcement and nothing is posted twice:
#   "posts": {"sb2cy": {"id": "sb2cy_v1", "title", "link", "published",
#       "announcement": {"id", "url", "at"}   (null: not yet sent),
#       "reply": {"id", "url", "at", "report"} (null: not yet sent)}}
#     an announcement or reply the server refused for good (HTTP 404 or 422:
#     the announcement was deleted, or the text is not accepted) is
#     {"error", "at"} instead, and is not tried again
#   "problem": {"since", "error"} while posting fails for another reason (the
#     key is refused, the server does not answer, too many posts); the posts
#     wait and are tried again in the next run, and watch.py reports it. null
#     when the last attempt worked.
# A failure here never stops the checking of preprints.

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

SITE = "https://lakens.github.io/psyarxiv_metacheck"     # the report pages
PSYARXIV_SITE = "https://www.psyarxiv.org"
UA = "psyarxiv_metacheck (github.com/Lakens/psyarxiv_metacheck)"
# The wording is a placeholder for Daniel's. {title}, {link}: the preprint's;
# {report}: the address of its report page.
ANNOUNCEMENT = "{title}\n{link}"
REPLY = ("Metacheck report for this preprint: {report}\n"
         "Automated checks can be wrong; read each finding as a question.")
ANNOUNCE_DAYS = 3       # a preprint first posted longer ago is not announced any more
                        # (after the runs stood still for days)
REPLY_DAYS = 30         # a report that comes later than this gets no reply
PAUSE_SECONDS = 1       # between two posts
# what the server allows, when it cannot be asked (mastodon.social's values)
MAX_CHARACTERS = 500
LINK_CHARACTERS = 23    # every link counts as this many characters, whatever its length
GIVE_UP = (404, 422)    # the server's answers after which a post is not tried again


class MastodonError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def on():
    return bool(os.environ.get("MASTODON_TOKEN") and os.environ.get("MASTODON_SERVER"))


def server():
    return os.environ["MASTODON_SERVER"].rstrip("/")


def now():
    return dt.datetime.now(dt.timezone.utc)


def stamp():
    return now().isoformat(timespec="seconds")


def when(s):
    # PsyArXiv's "2026-12-05 00:00:10" (UTC) or an ISO date with a time zone
    t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def days_since(s):
    try:
        return (now() - when(s)).total_seconds() / 86400
    except ValueError:
        return float("inf")


def limits():
    # (the most characters in a post, the characters a link counts as), as the
    # account's server gives them
    try:
        req = urllib.request.Request(f"{server()}/api/v2/instance", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            conf = json.load(r)["configuration"]["statuses"]
        return int(conf["max_characters"]), int(conf["characters_reserved_per_url"])
    except Exception:
        return MAX_CHARACTERS, LINK_CHARACTERS


def clean(title):
    # the title on one line. An "@" directly followed by a letter would make
    # Mastodon notify the account of that name, so an invisible character
    # (a zero-width space) is put between them.
    title = re.sub(r"\s+", " ", unicodedata.normalize("NFC", str(title or ""))).strip()
    return re.sub(r"@(?=\w)", "@​", title)


def announcement_text(title, link, max_characters=MAX_CHARACTERS, link_characters=LINK_CHARACTERS):
    # the title is shortened, ending in "…", when the post would be longer
    # than the server allows; the link always stays whole. The length is
    # counted in characters (code points), which is never less than Mastodon
    # counts.
    title = clean(title)
    room = max_characters - (len(ANNOUNCEMENT.format(title="", link="")) + link_characters)
    if len(title) > room:
        title = title[:room - 1].rstrip() + "…"
    return ANNOUNCEMENT.format(title=title, link=link)


def reply_text(report):
    return REPLY.format(report=report)


def send(text, visibility, key, reply_to=None, language="en"):
    # one post; returns its id and address. `key`: the server answers a second
    # request with the same key (within an hour) with the post the first one
    # made, instead of posting again.
    form = {"status": text, "visibility": visibility, "language": language}
    if reply_to:
        form["in_reply_to_id"] = reply_to
    req = urllib.request.Request(
        f"{server()}/api/v1/statuses", data=urllib.parse.urlencode(form).encode("utf-8"), method="POST",
        headers={"Authorization": "Bearer " + os.environ["MASTODON_TOKEN"],
                 "Idempotency-Key": key, "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        said = e.read()[:300].decode("utf-8", "replace")
        raise MastodonError(f"HTTP {e.code}: {said}", e.code)
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise MastodonError(f"{type(e).__name__}: {e}")
    return {"id": str(res["id"]), "url": res.get("url"), "at": stamp()}


def page_answers(url):
    # the report page is on the website
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status == 200
    except Exception:
        return False


def load(data_dir):
    try:
        with open(os.path.join(data_dir, "posted.json"), encoding="utf-8") as f:
            posted = json.load(f)
    except FileNotFoundError:
        posted = {}
    posted.setdefault("posts", {})
    posted.setdefault("problem", None)
    return posted


def save(data_dir, posted):
    path = os.path.join(data_dir, "posted.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(posted, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, path)


def note_new(posted, new):
    # the preprints PsyArXiv's list just gave (its records) that are to be
    # announced: version 1, and not noted before. Returns how many.
    n = 0
    for p in new:
        if p.get("version") != 1 or p["id"] in posted["posts"]:
            continue
        posted["posts"][p["id"]] = {
            "id": f'{p["id"]}_v{p["version"]}', "title": p.get("title"),
            "link": PSYARXIV_SITE + (p.get("url") or f'/preprint/{p["id"]}'),
            "published": p.get("firstPostedAt") or p.get("versionPostedAt"),
            "language": p.get("language"), "announcement": None, "reply": None}
        n += 1
    return n


def failed(posted, post, what, e):
    # True when this post is given up (the others go on); False when posting
    # stops for this run and is tried again in the next
    print(f'Mastodon: the {what} for {post["id"]} failed: {e}', flush=True)
    if e.code in GIVE_UP:
        post[what] = {"error": str(e), "at": stamp()}
        return True
    posted["problem"] = {"since": (posted["problem"] or {}).get("since") or stamp(), "error": str(e)}
    return False


def announce(posted, data_dir):
    # sends the announcements not yet sent, the oldest preprint first; returns
    # how many posts were sent or given up
    todo = [p for p in posted["posts"].values()
            if p["announcement"] is None and days_since(p["published"]) <= ANNOUNCE_DAYS]
    if not todo:
        return 0
    todo.sort(key=lambda p: str(p["published"]))
    max_characters, link_characters = limits()
    n = 0
    for post in todo:
        language = post.get("language") if re.fullmatch(r"[a-z]{2}", str(post.get("language"))) else "en"
        try:
            post["announcement"] = send(
                announcement_text(post["title"], post["link"], max_characters, link_characters),
                "public", f'psyarxiv_metacheck announcement {post["id"]}', language=language)
            posted["problem"] = None
        except MastodonError as e:
            if not failed(posted, post, "announcement", e):
                save(data_dir, posted)
                break
        n += 1
        save(data_dir, posted)      # after each post, so a run that stops here does not post it again
        time.sleep(PAUSE_SECONDS)
    return n


def reports_of(index):
    # {preprint id without version: the id of its report, the newest version that has one}
    best = {}
    for line in index.values():
        if line.get("report_page") and line["version"] >= best.get(line["base_id"], (0, None))[0]:
            best[line["base_id"]] = (line["version"], line["id"])
    return {base: osf_id for base, (_, osf_id) in best.items()}


def reply(posted, index, data_dir):
    # answers each announcement whose preprint has a report page on the
    # website; returns how many replies were sent or given up
    reports = reports_of(index)
    n = 0
    for base, post in posted["posts"].items():
        a = post["announcement"]
        if not a or "id" not in a or post["reply"] is not None or base not in reports:
            continue
        if days_since(post["published"]) > REPLY_DAYS:
            continue
        report = f"{SITE}/{reports[base]}/"
        if not page_answers(report):
            continue
        try:
            post["reply"] = dict(send(reply_text(report), "unlisted",
                                      f'psyarxiv_metacheck reply {post["id"]}', reply_to=a["id"]),
                                 report=reports[base])
            posted["problem"] = None
        except MastodonError as e:
            if not failed(posted, post, "reply", e):
                save(data_dir, posted)
                break
        n += 1
        save(data_dir, posted)
        time.sleep(PAUSE_SECONDS)
    return n


def run(data_dir, index, new=(), replies=False):
    # Called by update.py: `new`, the records PsyArXiv's list just gave, are
    # announced; with `replies`, the announcements whose report is on the
    # website are answered. Returns True when data/posted.json changed.
    # Never raises: a failure here must not stop the checking of preprints.
    if not on():
        return False
    try:
        posted = load(data_dir)
        before = json.dumps(posted, sort_keys=True)
        note_new(posted, new)
        announce(posted, data_dir)
        if replies:
            reply(posted, index, data_dir)
        if json.dumps(posted, sort_keys=True) == before:
            return False
        save(data_dir, posted)
        return True
    except Exception as e:
        print(f"Mastodon: posting went wrong ({type(e).__name__}: {e}); the checks go on.", flush=True)
        return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--show", nargs="?", type=int, const=5, default=5, metavar="N",
                        help="print the posts for the N newest preprints; sends nothing")
    args = parser.parse_args()
    url = f"{PSYARXIV_SITE}/api/v1/preprints?per_page={args.show}&sort=newest"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=60) as r:
        new = json.load(r)["results"]
    posted = {"posts": {}, "problem": None}
    note_new(posted, new)
    skipped = [f'{p["id"]}_v{p["version"]}' for p in new if p.get("version") != 1]
    for post in posted["posts"].values():
        text = announcement_text(post["title"], post["link"])
        print(f'--- announcement for {post["id"]} (public)\n{text}\n')
        report = SITE + "/" + post["id"] + "/"
        print(f"--- reply (unlisted)\n{reply_text(report)}\n")
    if skipped:
        print("Not announced (a new version):", ", ".join(skipped))


if __name__ == "__main__":
    sys.exit(main())
