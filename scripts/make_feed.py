# Writes the site's RSS feed (feed.xml): the newest reports, one item each,
# for people who follow the site in a feed reader. Run by pages.yml when it
# collects the site's files, from the list of reports that update.py writes;
# uses only the Python standard library.
#
#   python scripts/make_feed.py data/index.json index.html _site/feed.xml
#
# The feed's name and description are the landing page's (its <title> and
# <meta name="description">), and the site's address comes from the
# repository's name (GITHUB_REPOSITORY, set on GitHub: Lakens/psyarxiv_metacheck
# -> https://lakens.github.io/psyarxiv_metacheck/), so the same file serves
# every site.
#
# Items: only preprints with a report page (the landing page links the same
# ones), newest check first. The item's date is the moment of the check, so a
# feed reader shows a report when it appears; its id is the report page's
# address, so a report checked again is not shown twice.

import datetime as dt
import email.utils
import html
import json
import os
import re
import sys
from xml.sax.saxutils import escape

ITEMS = 100
LIGHTS = [("red", "red"), ("yellow", "yellow"), ("green", "green"), ("info", "for information")]


def site_address():
    repo = os.environ.get("GITHUB_REPOSITORY", "Lakens/psyarxiv_metacheck")
    owner, name = repo.split("/")
    return f"https://{owner.lower()}.github.io/{name}/"


def page_text(index_html):
    s = open(index_html, encoding="utf-8").read()
    title = re.search(r"<title>(.*?)</title>", s, re.S).group(1).strip()
    m = re.search(r'<meta name="description" content="(.*?)">', s, re.S)
    return html.unescape(title), html.unescape(m.group(1).strip()) if m else title


def when(s):
    t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def summary(p):
    # what the check found, in the words of the landing page and the report
    # pages: the counts of each traffic light, then the authors and the
    # preprint's own page. Feed readers show it as a web page, so it is HTML
    # (escaped once more by item()).
    lights = list((p.get("lights") or {}).values())
    counts = [f"{lights.count(k)} {word}" for k, word in LIGHTS if lights.count(k)]
    authors = p.get("authors") or []
    url = html.escape(p["url"])
    lines = [html.escape(", ".join(authors[:3]) + (" et al." if len(authors) > 3 else "")),
             "Checks: " + (", ".join(counts) if counts else "none applied") + ".",
             f'Preprint: <a href="{url}">{url}</a>']
    return "<br>".join(line for line in lines if line)


def item(p, site):
    link = f"{site}{p['id']}/"
    title = re.sub(r"\s+", " ", p["title"] or p["id"]).strip()
    return ("    <item>\n"
            f"      <title>{escape(title)}</title>\n"
            f"      <link>{escape(link)}</link>\n"
            f"      <guid isPermaLink=\"true\">{escape(link)}</guid>\n"
            f"      <pubDate>{email.utils.format_datetime(when(p['checked']))}</pubDate>\n"
            f"      <description>{escape(summary(p))}</description>\n"
            "    </item>\n")


def main():
    index_json, index_html, out = sys.argv[1:4]
    papers = json.load(open(index_json, encoding="utf-8"))["papers"]
    shown = [p for p in papers if p.get("report_page") and p.get("checked")]
    shown.sort(key=lambda p: when(p["checked"]), reverse=True)
    shown = shown[:ITEMS]
    site = site_address()
    title, description = page_text(index_html)
    newest = when(shown[0]["checked"]) if shown else dt.datetime.now(dt.timezone.utc)
    feed = ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n'
            "  <channel>\n"
            f"    <title>{escape(title)}</title>\n"
            f"    <link>{escape(site)}</link>\n"
            f"    <description>{escape(description)}</description>\n"
            "    <language>en</language>\n"
            f"    <lastBuildDate>{email.utils.format_datetime(newest)}</lastBuildDate>\n"
            f"    <atom:link href=\"{escape(site)}feed.xml\" rel=\"self\" type=\"application/rss+xml\"/>\n"
            + "".join(item(p, site) for p in shown) +
            "  </channel>\n"
            "</rss>\n")
    open(out, "w", encoding="utf-8", newline="\n").write(feed)
    print(f"{out}: {len(shown)} reports")


if __name__ == "__main__":
    main()
