#!/usr/bin/env python3
"""Download the pinned Sefaria export files into cache/. Use --refresh to re-download.

Run it from the folder of the site to work on: this one, or one such as talmudDotTxt
that has only a config.toml and books/ and borrows the scripts from here.

The first run also streams Sefaria's links export (about 700 MB) and keeps only the rows that
attach commentaries to verses in these books, or that connect the books of the two sites.
"""
import csv, hashlib, io, json, re, sys, tomllib, urllib.error, urllib.request
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

CODE = Path(__file__).resolve().parent
SITE = Path.cwd()
CACHE = SITE / "cache"
UPDATED = SITE / "last-updated.txt"  # date of the last full download, shown in the footer
INDEX = "https://raw.githubusercontent.com/Sefaria/Sefaria-Export/master/books.json"
BUCKET = "https://storage.googleapis.com/storage/v1/b/sefaria-export/o?prefix=links/links"
LINKS = "https://storage.googleapis.com/sefaria-export/"
CONNECTIONS = CACHE / "connections.json"  # links between the books of both sites
IMAGE = re.compile(r"https://textimages\.sefaria\.org/[^\"\\\s<>]+")


def versions(text, lang):
    """A pin may be one version title or a list in order of preference."""
    pin = text.get(lang) or []
    return [pin] if isinstance(pin, str) else pin


def cache_path(title, lang, pin):
    """One file per text version, shared by every book that uses it."""
    return CACHE / "texts" / f"{title}.{lang}.{hashlib.sha1(pin.encode()).hexdigest()[:8]}.json"


def links_path(slug):
    return CACHE / "links" / f"{slug}.json"


def image_path(url):
    """Pictures that a text loads from Sefaria's server; build.py puts them inside the page."""
    return CACHE / "images" / hashlib.sha1(url.encode()).hexdigest()[:16]


def schema_path(slug):
    """Sefaria's description of a book: where a tractate's chapters begin and end, or the names of a midrash's sections."""
    return CACHE / "schemas" / f"{slug}.json"


def load_config(folder=SITE):
    """config.toml names the books in order; each has its own file in books/.
    What a site does not set itself comes from the config.toml beside this script."""
    if not (folder / "config.toml").exists():
        sys.exit(f"No config.toml in {folder}. Run this from a site's folder.")
    shared = tomllib.loads((CODE / "config.toml").read_text())
    config = {key: shared[key] for key in ("site_title", "tagline", "goatcounter", "allowed_licenses") if key in shared}
    config |= tomllib.loads((folder / "config.toml").read_text())
    config["books"] = [{"slug": slug, "numbering": config.get("numbering", "verse"), **tomllib.loads((folder / "books" / f"{slug}.toml").read_text())}
                       for slug in config["books"]]
    return config


def download(url, path, refresh):
    if path.exists() and not refresh:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=60) as r:
        data = r.read()
    json.loads(data)  # never cache a truncated or error response
    path.write_bytes(data)


def download_image(url):
    if image_path(url).exists():
        return
    try:
        with urllib.request.urlopen(url.replace(" ", "%20"), timeout=60) as r:
            data = r.read()
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        print(f"  picture is gone from Sefaria's server: {url}")  # the text is shown without it
        return
    image_path(url).parent.mkdir(parents=True, exist_ok=True)
    image_path(url).write_bytes(data)


def matches(pattern, title):
    # Only a trailing * is a wildcard; version titles contain literal [ ].
    if pattern.endswith("*"):
        return title.startswith(pattern[:-1])
    return title.strip() == pattern


def title_of(ref, titles):
    """The book a ref is in: "Midrash Tanchuma, Noach 3:1" is in Midrash Tanchuma. None if it is not one of these."""
    while ref not in titles and " " in ref:
        ref = ref.rpartition(" ")[0].rstrip(",")
    return ref if ref in titles else None


def link_rows(name, titles, books):
    """From one links CSV, return every (book, commentary ref, verse ref) for the books in `titles`,
    and every pair of refs that are both in `books`."""
    found, pairs = [], []
    with urllib.request.urlopen(LINKS + name, timeout=60) as r:
        for row in csv.reader(io.TextIOWrapper(r, "utf-8", newline="")):
            if len(row) < 7:
                continue
            # Sefaria's "related" means only a general thematic connection, so those are left out.
            if row[2].strip().lower() != "related" and title_of(row[0], books) and title_of(row[1], books):
                pairs.append(row[:2])
            if row[2] not in ("commentary", "targum"):
                continue
            for verse, ref, title in ((row[0], row[1], row[3]), (row[1], row[0], row[4])):
                if title in titles:
                    found.append((title, ref, verse))
    return found, pairs


def fetch_links(books, connected, refresh):
    """`books` have commentaries placed by links; `connected` are the titles on both sites."""
    need = {b["title"]: b["slug"] for b in books if refresh or not links_path(b["slug"]).exists()}
    connected = sorted(connected)
    old = json.loads(CONNECTIONS.read_text()) if CONNECTIONS.exists() and not refresh else {}
    if not need and old.get("titles") == connected:
        return
    with urllib.request.urlopen(BUCKET, timeout=60) as r:
        names = [o["name"] for o in json.load(r)["items"] if o["name"][11:-4].isdigit()]
    print(f"Reading {len(names)} links files; this takes a few minutes...", flush=True)
    pairs, connections = {title: set() for title in need}, set()
    with ProcessPoolExecutor(6) as pool:
        for rows, both in pool.map(link_rows, names, [set(need)] * len(names), [set(connected)] * len(names)):
            connections.update(map(tuple, both))
            for title, ref, verse in rows:
                pairs[title].add((ref, verse))
    for title, slug in need.items():
        links_path(slug).parent.mkdir(parents=True, exist_ok=True)
        links_path(slug).write_text(json.dumps(sorted(pairs[title]), ensure_ascii=False))
    CONNECTIONS.write_text(json.dumps({"titles": connected, "links": sorted(connections)}, ensure_ascii=False))


def main():
    refresh = "--refresh" in sys.argv
    full = refresh or not (CACHE / "books.json").exists()
    download(INDEX, CACHE / "books.json", refresh)
    index = {}
    for e in json.loads((CACHE / "books.json").read_text())["books"]:
        index.setdefault((e["title"], e["language"]), []).append(e)
    config = load_config()
    books = config["books"]
    others = []
    if "companion" in config:  # its texts without commentaries, to tell which of the places linked to exist
        others = [{**b, "en": b.get("en", []) if b["numbering"] == "midrash" else [], "commentaries": []} for b in load_config((SITE / config["companion"]).resolve())["books"]]
    jobs, problems, own = {}, [], set()
    for book in books + others:
        for text in [book, *book["commentaries"]]:
            for lang, language in (("en", "English"), ("he", "Hebrew")):
                for pin in versions(text, lang):
                    found = [e for e in index.get((text["title"], language), []) if e.get("json_url") and matches(pin, e["versionTitle"])]
                    # Two titles can differ only by a trailing space; the exact one wins.
                    urls = [e["json_url"] for e in found if len(found) == 1 or e["versionTitle"] == pin]
                    if len(urls) != 1:
                        problems.append(f"{text['title']} [{lang}] {pin!r}: {len(urls)} matches")
                    else:
                        jobs[cache_path(text["title"], lang, pin)] = urls[0]
                        if book in books:
                            own.add(cache_path(text["title"], lang, pin))
    if problems:
        sys.exit("Cannot resolve versions:\n  " + "\n  ".join(problems))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda j: download(j[1], j[0], refresh), jobs.items()))
        list(pool.map(lambda b: download(LINKS + "schemas/" + b["title"].replace(" ", "_") + ".json", schema_path(b["slug"]), refresh),
                      [b for b in books if b["numbering"] == "daf" or b["section"] == "Torah"] + [b for b in books + others if b["numbering"] == "midrash"]))
        list(pool.map(download_image, {url for path in own for url in IMAGE.findall(path.read_text())}))
    linked = [b for b in books if any(c.get("placement") == "links" for c in b["commentaries"])]
    fetch_links(linked, {b["title"] for b in books + others}, refresh)
    if full:
        UPDATED.write_text(f"{datetime.now(timezone.utc):%Y-%m-%d}\n")
    print(f"{len(jobs)} files in {CACHE}")


if __name__ == "__main__":
    main()
