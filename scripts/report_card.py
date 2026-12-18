# The preview card of a report page: a picture of the page's top (the logo,
# the title and the row of counts; Daniel, 10 December 2026), saved as
# <site_dir>/<osf_id>/card.jpg, and the lines in the page's head that make
# Mastodon, Bluesky (bluesky_posts.py) and other sites show it with the link.
# Called by update.py when it saves a report page.
#
#   python scripts/report_card.py <osf_id> ...   makes the card of these
#                     reports again (needs a browser and Pillow)
#
# The picture is taken by a browser without a window (Google Chrome on
# GitHub's machines, Microsoft Edge on Windows), from a copy of the page in
# which everything below the row of counts is hidden, then cut to the shape
# Mastodon and Bluesky show (1200 by 630) with Pillow. When either is missing
# or fails, the page has no card; the report is not held up by it.

import html as htmlmod
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

SITE = "https://lakens.github.io/psyarxiv_metacheck"
PURPOSE = "These reports are used to improve and validate Metacheck."
WIDTH, HEIGHT = 1200, 630
MARGIN = 30             # around the page's top, in the browser's pixels
QUALITY = 85            # of the JPEG
BROWSERS = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe"]
# only the page's top: no way back, nothing below the counts
ONLY_TOP = ("<style>body > :not(.masthead):not(.mc-main) { display: none !important; }"
            ".mc-main > :not(.counts) { display: none !important; }"
            ".counts { margin-bottom: 0 !important; }</style>")


def browser():
    for b in BROWSERS:
        found = shutil.which(b) or (os.path.isfile(b) and b)
        if found:
            return found
    return None



def stop_browser(profile):
    # on Windows, msedge.exe hands the work to processes that keep running after
    # the picture is made: 144 of them were left on 18 December 2026 (8 GB of
    # memory), and R crashed for lack of it. Those of this card are the ones
    # started with its own --user-data-dir; they are stopped here.
    if os.name != "nt":
        return
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
          "Where-Object { $_.CommandLine -like '*" + profile.replace("'", "''") + "*' } | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pass

def picture(page, out):
    # the picture of the page's top in `out`; raises when it cannot be made
    from PIL import Image, ImageChops
    exe = browser()
    if not exe:
        raise RuntimeError("no browser found")
    folder = os.path.dirname(os.path.abspath(page))
    with open(page, encoding="utf-8") as f:
        html = f.read()
    # the copy lies next to the page, so the page's fonts and logo (../fonts,
    # ../images) are found
    fd, source = tempfile.mkstemp(suffix=".html", prefix=".card-", dir=folder)
    shot = tempfile.mktemp(suffix=".png")
    profile = tempfile.mkdtemp(prefix="card-browser-")     # the browser's own files, removed after
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(re.sub(r"</head>", lambda m: ONLY_TOP + m.group(0), html, count=1))
        url = "file:///" + os.path.abspath(source).replace("\\", "/").lstrip("/")
        subprocess.run([exe, "--headless=new", "--disable-gpu", "--no-sandbox", "--hide-scrollbars",
                        "--allow-file-access-from-files", "--force-device-scale-factor=1",
                        "--window-size=1200,1600", "--virtual-time-budget=5000",
                        f"--user-data-dir={profile}",
                        f"--screenshot={shot}", url],
                       capture_output=True, timeout=120)
        # on Windows, msedge.exe can hand the work to another process and
        # return before the picture is written: wait for it a little
        for _ in range(60):
            if os.path.isfile(shot) and os.path.getsize(shot) > 0:
                break
            time.sleep(0.5)
        if not os.path.isfile(shot):
            raise RuntimeError("the browser made no picture")
        time.sleep(0.5)       # (the file may still be being written)
        im = Image.open(shot).convert("RGB")
    finally:
        os.remove(source)
        stop_browser(profile)
        shutil.rmtree(profile, ignore_errors=True)
    try:
        os.remove(shot)
    except OSError:
        pass
    background = im.getpixel((2, 2))
    box = ImageChops.difference(im, Image.new("RGB", im.size, background)).getbbox()
    if not box:
        raise RuntimeError("the picture is empty")
    part = im.crop(box)
    w, h = part.width + 2 * MARGIN, part.height + 2 * MARGIN
    if w / h > WIDTH / HEIGHT:
        h = round(w * HEIGHT / WIDTH)
    else:
        w = round(h * WIDTH / HEIGHT)
    card = Image.new("RGB", (w, h), background)
    card.paste(part, ((w - part.width) // 2, (h - part.height) // 2))
    card.resize((WIDTH, HEIGHT), Image.LANCZOS).save(out, "JPEG", quality=QUALITY, optimize=True,
                                                    progressive=True)


def tags(osf_id, title):
    # the lines in the page's head for its preview card
    title = htmlmod.escape(f"MetaCheck Report: {' '.join(str(title or '').split())}", quote=True)
    page = f"{SITE}/{osf_id}/"
    lines = [("og:type", "article"), ("og:site_name", "Metacheck"), ("og:title", title),
             ("og:description", htmlmod.escape(PURPOSE, quote=True)), ("og:url", page),
             ("og:image", page + "card.jpg"), ("og:image:type", "image/jpeg"),
             ("og:image:width", str(WIDTH)), ("og:image:height", str(HEIGHT)), ("og:image:alt", title)]
    return ("".join(f'<meta property="{k}" content="{v}">\n' for k, v in lines)
            + '<meta name="twitter:card" content="summary_large_image">\n')


def make(site_dir, osf_id, title):
    # the card of one report page; True when it was made. Never raises.
    folder = os.path.join(site_dir, osf_id)
    page = os.path.join(folder, "index.html")
    try:
        picture(page, os.path.join(folder, "card.jpg"))
        with open(page, encoding="utf-8", newline="") as f:
            html = f.read()
        if 'property="og:image"' not in html:
            html = re.sub(r"</head>", lambda m: tags(osf_id, title) + m.group(0), html, count=1)
            with open(page, "w", encoding="utf-8", newline="") as f:
                f.write(html)
        return True
    except Exception as e:
        print(f"{osf_id}: no preview card ({type(e).__name__}: {e})", flush=True)
        return False


def main():
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    for osf_id in sys.argv[1:]:
        page = os.path.join(root, osf_id, "index.html")
        with open(page, encoding="utf-8") as f:
            m = re.search(r'<p class="subtitle">\s*(.*?)\s*</p>', f.read(), re.S)
        title = htmlmod.unescape(re.sub(r"<[^>]+>", "", m.group(1))) if m else ""
        print(osf_id, "made" if make(root, osf_id, title) else "not made")


if __name__ == "__main__":
    sys.exit(main())
