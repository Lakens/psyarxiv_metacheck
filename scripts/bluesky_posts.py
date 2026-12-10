# Posts on Bluesky, from two accounts that do not answer each other:
#   - the PsyArXiv account announces each new PsyArXiv preprint;
#   - the Metacheck account posts a link to the preprint's Metacheck report
#     once the report page is on the website, as a post of its own.
# Called by update.py during its runs, after mastodon_posts.py; uses only the
# Python standard library.
#
#   python scripts/bluesky_posts.py --show [N]   print the posts for the N
#                     newest preprints on PsyArXiv (default 5), as they would
#                     be sent; sends nothing and needs no password
#
# Switched on by environment variables (GitHub secrets in the workflow), each
# account by itself:
#   BLUESKY_PSYARXIV_HANDLE, BLUESKY_PSYARXIV_PASSWORD     the announcements
#   BLUESKY_METACHECK_HANDLE, BLUESKY_METACHECK_PASSWORD   the report posts
# The handle is the account's name (psyarxivbot.bsky.social); the password is
# an "app password" (the account's Settings > Privacy and security > App
# passwords), not the account's own password. Without them nothing is posted.
#
# What is posted (Daniel, 10 December 2026):
#   - the announcement: the title and the preprint's PsyArXiv address, when a
#     run first lists the preprint. Only version 1 of a preprint.
#   - the report post: the title, a red, yellow or green circle for each
#     such result of the report (on a line of its own) and a link to the report, sent at the start
#     of a run, only when the report page answers on the website. When the
#     report is on a newer version, the post links to that one.
# Both carry a preview card under the text. Bluesky does not make the card
# itself (Mastodon does): the post has to bring the card's title, description
# and picture. The announcement's card is read from the PsyArXiv page (the
# same title, description and picture Mastodon shows); the report's card is
# read from the report page in the same way: a picture of the page's top
# (report_card.py), or the Metacheck logo (images/card.png) for a page without one.
# Not posted: preprints listed before this was switched on, the older preprints
# the runs work through, and checks done again.
#
# data/posted.json (see mastodon_posts.py) keeps what was posted, per preprint:
#   "bluesky": {"announcement": {"uri", "cid", "url", "at"}   (null: not yet sent),
#               "report": {"uri", "cid", "url", "at", "report"}}
#     a post Bluesky refused for good (the text or card is not accepted) is
#     {"error", "at"} instead, and is not tried again. A preprint without
#     "bluesky" was listed before this was switched on and is left alone.
#   "bluesky_problem": {"announcement": {"since", "error"}, "report": ...},
#     per account, while its posting fails for another reason (the password
#     is refused, the server does not answer, too many posts); the posts wait
#     and are tried again in the next run, and watch.py reports it. null when
#     the last attempt of both worked.
# Bluesky, unlike Mastodon, accepts the same post twice. So before the first
# post of a run each account's newest posts are read, and a post whose link is
# already there is noted as sent instead of sent again.
# A failure here never stops the checking of preprints.

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

import mastodon_posts as base

SITE = base.SITE
UA = base.UA
PDS = "https://bsky.social"         # the server both accounts are on
# {title}, {link}: the preprint's; {report}: the address of its report page
ANNOUNCEMENT = "{title}\n{link}"
# {results}: a circle per result and a line end, or nothing
REPORT = "Metacheck report for a PsyArXiv preprint: {title}\n{results}{report}"
REPORT_CARD_TITLE = "Metacheck report: {title}"
CARD_PICTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "images", "card.png")
ANNOUNCE_DAYS = base.ANNOUNCE_DAYS
REPORT_DAYS = base.REPORT_DAYS
PAUSE_SECONDS = 1           # between two posts
MAX_CHARACTERS = 300        # Bluesky's limit; a link counts in full
MAX_DESCRIPTION = 300       # of a card
MAX_PICTURE = 1000000       # bytes; Bluesky refuses a larger picture
RECENT = 100                # the newest posts read to see what was sent already
ACCOUNTS = {"announcement": "PSYARXIV", "report": "METACHECK"}

sessions = {}               # per account: its session, kept for the run
recent = {}                 # per account: {link: post} of its newest posts


class BlueskyError(Exception):
    def __init__(self, message, code=None, name=None):
        super().__init__(message)
        self.code = code
        self.name = name

    @property
    def final(self):
        # Bluesky does not accept this post, however often it is sent
        return self.code == 400 and self.name not in ("ExpiredToken", "InvalidToken")


def on(what):
    name = ACCOUNTS[what]
    return bool(os.environ.get(f"BLUESKY_{name}_HANDLE") and os.environ.get(f"BLUESKY_{name}_PASSWORD"))


def call(method, body=None, token=None, content_type="application/json", query=""):
    # one request to Bluesky's server; returns its answer
    data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode("utf-8")
    headers = {"User-Agent": UA}
    if data is not None:
        headers["Content-Type"] = content_type
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(f"{PDS}/xrpc/{method}{query}", data=data, headers=headers,
                                 method="GET" if data is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        said = e.read()[:300].decode("utf-8", "replace")
        try:
            name = json.loads(said).get("error")
        except ValueError:
            name = None
        raise BlueskyError(f"HTTP {e.code}: {said}", e.code, name)
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise BlueskyError(f"{type(e).__name__}: {e}")


def session(what):
    # logs the account in, once per run (Bluesky allows few logins per day)
    if what not in sessions:
        name = ACCOUNTS[what]
        sessions[what] = call("com.atproto.server.createSession",
                              {"identifier": os.environ[f"BLUESKY_{name}_HANDLE"],
                               "password": os.environ[f"BLUESKY_{name}_PASSWORD"]})
    return sessions[what]


def address(handle, uri):
    # the post's page on bsky.app, from its name on the network
    return f'https://bsky.app/profile/{handle}/post/{uri.rsplit("/", 1)[1]}'


def sent_already(what):
    # {link: post} of the account's newest posts with a card
    if what not in recent:
        s = session(what)
        res = call("com.atproto.repo.listRecords", token=s["accessJwt"],
                   query=f'?repo={s["did"]}&collection=app.bsky.feed.post&limit={RECENT}')
        found = {}
        for rec in res.get("records", []):
            link = ((rec.get("value", {}).get("embed") or {}).get("external") or {}).get("uri")
            if link:
                found.setdefault(link, {"uri": rec["uri"], "cid": rec["cid"],
                                        "url": address(s["handle"], rec["uri"]),
                                        "at": rec["value"].get("createdAt") or base.stamp()})
        recent[what] = found
    return recent[what]


def shorten(text, room):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= room else text[:max(room - 1, 0)].rstrip() + "…"


def post_text(pattern, title, **links):
    # the title is shortened, ending in "…", when the post would be longer
    # than Bluesky allows; the link always stays whole. The length is counted
    # in characters (code points), which is never less than Bluesky counts.
    room = MAX_CHARACTERS - len(pattern.format(title="", **links))
    return pattern.format(title=shorten(base.clean(title).replace("\u200b", ""), room), **links)


def picture(what, data, kind):
    # stores a card's picture with the account; None when it cannot be used
    if not data or len(data) > MAX_PICTURE or kind not in ("image/png", "image/jpeg", "image/webp"):
        return None
    try:
        return call("com.atproto.repo.uploadBlob", data, session(what)["accessJwt"], kind)["blob"]
    except BlueskyError as e:
        if e.code in (401, 429) or not e.final:
            raise
        return None


def fetch(url):
    # (the bytes, the kind of content) of a page or picture; (None, None) when it does not answer
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read(5000000), r.headers.get_content_type()
    except Exception:
        return None, None


def page_card(link):
    # the title, description and picture a page gives for its preview card
    # (its "og:" lines), as Mastodon reads them
    page, _ = fetch(link)
    found = {}
    for tag in re.findall(r"<meta\b[^>]*>", (page or b"").decode("utf-8", "replace"), flags=re.I):
        name = re.search(r'\bproperty\s*=\s*"og:(title|description|image)"', tag, flags=re.I)
        content = re.search(r'\bcontent\s*=\s*"([^"]*)"', tag, flags=re.I)
        if name and content:
            found.setdefault(name.group(1).lower(), html.unescape(content.group(1)))
    return found


def announcement_card(post):
    found = page_card(post["link"])
    data, kind = fetch(found["image"]) if found.get("image") else (None, None)
    return {"title": found.get("title") or post["title"], "description": found.get("description") or "",
            "picture": (data, kind)}


def report_card(post, link):
    # read from the report page, as Mastodon does: its picture is the page's
    # top (report_card.py). A page without one gets the Metacheck logo.
    found = page_card(link) if link else {}
    data, kind = fetch(found["image"]) if found.get("image") else (None, None)
    if not data:
        try:
            with open(CARD_PICTURE, "rb") as f:
                data, kind = f.read(), "image/png"
        except OSError:
            data = None
    return {"title": found.get("title") or REPORT_CARD_TITLE.format(title=base.clean(post["title"]).replace("\u200b", "")),
            "description": found.get("description") or base.PURPOSE, "picture": (data, kind)}


def record(text, link, card, language, blob=None):
    # the post as Bluesky stores it. The link in the text only works as a link
    # when the post says where it stands, counted in bytes.
    start = len(text[:text.index(link)].encode("utf-8"))
    external = {"uri": link, "title": shorten(card["title"], 300),
                "description": shorten(card["description"], MAX_DESCRIPTION)}
    if blob:
        external["thumb"] = blob
    return {"$type": "app.bsky.feed.post", "text": text, "createdAt": base.stamp().replace("+00:00", "Z"),
            "langs": [language],
            "facets": [{"index": {"byteStart": start, "byteEnd": start + len(link.encode("utf-8"))},
                        "features": [{"$type": "app.bsky.richtext.facet#link", "uri": link}]}],
            "embed": {"$type": "app.bsky.embed.external", "external": external}}


def send(what, text, link, card, language="en"):
    # one post; returns its name on the network and its address. A post with
    # this link among the account's newest posts is returned instead.
    before = sent_already(what)
    if link in before:
        return dict(before[link])
    s = session(what)
    blob = picture(what, *card["picture"])
    res = call("com.atproto.repo.createRecord", token=s["accessJwt"],
               body={"repo": s["did"], "collection": "app.bsky.feed.post",
                     "record": record(text, link, card, language, blob)})
    made = {"uri": res["uri"], "cid": res["cid"], "url": address(s["handle"], res["uri"]), "at": base.stamp()}
    before[link] = made
    return made


def note_new(posted, new):
    # the preprints PsyArXiv's list just gave that are to be posted here:
    # version 1 (noted by mastodon_posts.note_new()). Returns how many.
    base.note_new(posted, new)
    n = 0
    for p in new:
        post = posted["posts"].get(p["id"])
        if p.get("version") != 1 or not post or "bluesky" in post:
            continue
        post["bluesky"] = {"announcement": None, "report": None}
        n += 1
    return n


def failed(posted, post, what, e):
    # True when this post is given up (the others go on); False when posting
    # stops for this run and is tried again in the next
    print(f'Bluesky: the {what} for {post["id"]} failed: {e}', flush=True)
    if e.final:
        post["bluesky"][what] = {"error": str(e), "at": base.stamp()}
        return True
    sessions.pop(what, None)
    problems = posted["bluesky_problem"] or {}
    problems[what] = {"since": problems.get(what, {}).get("since") or base.stamp(), "error": str(e)}
    posted["bluesky_problem"] = problems
    return False


def worked(posted, what):
    # the account's problem, if there was one, is over
    problems = posted["bluesky_problem"] or {}
    problems.pop(what, None)
    posted["bluesky_problem"] = problems or None


def language_of(post):
    return post.get("language") if re.fullmatch(r"[a-z]{2}", str(post.get("language"))) else "en"


def announce(posted, data_dir):
    # sends the announcements not yet sent, the oldest preprint first; returns
    # how many posts were sent or given up
    todo = [p for p in posted["posts"].values()
            if "bluesky" in p and p["bluesky"]["announcement"] is None
            and base.days_since(p["published"]) <= ANNOUNCE_DAYS]
    todo.sort(key=lambda p: str(p["published"]))
    n = 0
    for post in todo:
        try:
            post["bluesky"]["announcement"] = send(
                "announcement", post_text(ANNOUNCEMENT, post["title"], link=post["link"]),
                post["link"], announcement_card(post), language_of(post))
            worked(posted, "announcement")
        except BlueskyError as e:
            if not failed(posted, post, "announcement", e):
                base.save(data_dir, posted)
                break
        n += 1
        base.save(data_dir, posted)     # after each post, so a run that stops here does not post it again
        time.sleep(PAUSE_SECONDS)
    return n


def report(posted, index, data_dir):
    # posts the report of each preprint noted here whose report page is on
    # the website; returns how many posts were sent or given up
    reports = base.reports_of(index)
    n = 0
    for key, post in posted["posts"].items():
        if "bluesky" not in post or post["bluesky"]["report"] is not None or key not in reports:
            continue
        if base.days_since(post["published"]) > REPORT_DAYS:
            continue
        link = f"{SITE}/{reports[key]}/"
        if not base.page_answers(link):
            continue
        try:
            line = index.get(reports[key], {})
            results = base.count_of(line) + "\n" if base.count_of(line) else ""
            post["bluesky"]["report"] = dict(
                send("report", post_text(REPORT, post["title"], report=link, results=results), link,
                     report_card(post, link)),
                report=reports[key])
            worked(posted, "report")
        except BlueskyError as e:
            if not failed(posted, post, "report", e):
                base.save(data_dir, posted)
                break
        n += 1
        base.save(data_dir, posted)
        time.sleep(PAUSE_SECONDS)
    return n


def run(data_dir, index, new=(), reports=False):
    # Called by update.py: `new`, the records PsyArXiv's list just gave, are
    # announced; with `reports`, the reports that are on the website are
    # posted. Returns True when data/posted.json changed.
    # Never raises: a failure here must not stop the checking of preprints.
    if not (on("announcement") or on("report")):
        return False
    try:
        posted = base.load(data_dir)
        posted.setdefault("bluesky_problem", None)
        before = json.dumps(posted, sort_keys=True)
        note_new(posted, new)
        if on("announcement"):
            announce(posted, data_dir)
        if reports and on("report"):
            report(posted, index, data_dir)
        if json.dumps(posted, sort_keys=True) == before:
            return False
        base.save(data_dir, posted)
        return True
    except Exception as e:
        print(f"Bluesky: posting went wrong ({type(e).__name__}: {e}); the checks go on.", flush=True)
        return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--show", nargs="?", type=int, const=5, default=5, metavar="N",
                        help="print the posts for the N newest preprints; sends nothing")
    args = parser.parse_args()
    url = f"{base.PSYARXIV_SITE}/api/v1/preprints?per_page={args.show}&sort=newest"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=60) as r:
        new = json.load(r)["results"]
    posted = {"posts": {}, "problem": None}
    note_new(posted, new)
    for post in posted["posts"].values():
        card = announcement_card(post)
        data, kind = card["picture"]
        text = post_text(ANNOUNCEMENT, post["title"], link=post["link"])
        print(f'--- announcement for {post["id"]} (PsyArXiv account)\n{text}\n'
              f'    card: {shorten(card["title"], 300)}\n'
              f'          {shorten(card["description"], MAX_DESCRIPTION)}\n'
              f'          picture: {len(data or b"")} bytes, {kind}\n')
        link = f'{SITE}/{post["id"]}/'
        example = {"lights": {"a": "red", "b": "yellow", "c": "yellow", "d": "green"}}
        card = report_card(post, None)
        results = base.count_of(example) + "\n"
        print(f'--- report post (Metacheck account; the counts are an example)\n'
              f'{post_text(REPORT, post["title"], report=link, results=results)}\n'
              f'    card: {shorten(card["title"], 300)}\n'
              f'          {card["description"]}\n'
              f'          picture: {len(card["picture"][0] or b"")} bytes\n')
        # the record is built too, so a mistake in it shows here
        record(text, post["link"], card, language_of(post))
    skipped = [f'{p["id"]}_v{p["version"]}' for p in new if p.get("version") != 1]
    if skipped:
        print("Not announced (a new version):", ", ".join(skipped))


if __name__ == "__main__":
    sys.exit(main())
