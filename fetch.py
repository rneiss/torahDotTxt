#!/usr/bin/env python3
"""Download the pinned Sefaria export files into cache/. Use --refresh to re-download.

The first run also streams Sefaria's links export (about 700 MB) and keeps only
the rows that attach commentaries to verses in these books.
"""
import csv, hashlib, io, json, sys, tomllib, urllib.request
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent
CACHE = ROOT / "cache"
UPDATED = ROOT / "last-updated.txt"  # date of the last full download, shown in the footer
INDEX = "https://raw.githubusercontent.com/Sefaria/Sefaria-Export/master/books.json"
BUCKET = "https://storage.googleapis.com/storage/v1/b/sefaria-export/o?prefix=links/links"
LINKS = "https://storage.googleapis.com/sefaria-export/"


def versions(text, lang):
    """A pin may be one version title or a list in order of preference."""
    pin = text.get(lang) or []
    return [pin] if isinstance(pin, str) else pin


def cache_path(title, lang, pin):
    """One file per text version, shared by every book that uses it."""
    return CACHE / "texts" / f"{title}.{lang}.{hashlib.sha1(pin.encode()).hexdigest()[:8]}.json"


def links_path(slug):
    return CACHE / "links" / f"{slug}.json"


def load_config():
    """config.toml names the books in order; each has its own file in books/."""
    config = tomllib.loads((ROOT / "config.toml").read_text())
    config["books"] = [{"slug": slug, **tomllib.loads((ROOT / "books" / f"{slug}.toml").read_text())}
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


def matches(pattern, title):
    # Only a trailing * is a wildcard; version titles contain literal [ ].
    if pattern.endswith("*"):
        return title.startswith(pattern[:-1])
    return title.strip() == pattern


def link_rows(name, titles):
    """Return every (book, commentary ref, verse ref) in one links CSV."""
    found = []
    with urllib.request.urlopen(LINKS + name, timeout=60) as r:
        for row in csv.reader(io.TextIOWrapper(r, "utf-8", newline="")):
            if len(row) < 7 or row[2] not in ("commentary", "targum"):
                continue
            for verse, ref, title in ((row[0], row[1], row[3]), (row[1], row[0], row[4])):
                if title in titles:
                    found.append((title, ref, verse))
    return found


def fetch_links(books, refresh):
    need = {b["title"]: b["slug"] for b in books if refresh or not links_path(b["slug"]).exists()}
    if not need:
        return
    with urllib.request.urlopen(BUCKET, timeout=60) as r:
        names = [o["name"] for o in json.load(r)["items"] if o["name"][11:-4].isdigit()]
    print(f"Reading {len(names)} links files for {', '.join(need)}; this takes a few minutes...", flush=True)
    pairs = {title: set() for title in need}
    with ProcessPoolExecutor(6) as pool:
        for rows in pool.map(link_rows, names, [set(need)] * len(names)):
            for title, ref, verse in rows:
                pairs[title].add((ref, verse))
    for title, slug in need.items():
        links_path(slug).parent.mkdir(parents=True, exist_ok=True)
        links_path(slug).write_text(json.dumps(sorted(pairs[title]), ensure_ascii=False))


def main():
    refresh = "--refresh" in sys.argv
    full = refresh or not (CACHE / "books.json").exists()
    download(INDEX, CACHE / "books.json", refresh)
    index = {}
    for e in json.loads((CACHE / "books.json").read_text())["books"]:
        index.setdefault((e["title"], e["language"]), []).append(e)
    books = load_config()["books"]
    jobs, problems = {}, []
    for book in books:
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
    if problems:
        sys.exit("Cannot resolve versions:\n  " + "\n  ".join(problems))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda j: download(j[1], j[0], refresh), jobs.items()))
    fetch_links(books, refresh)
    if full:
        UPDATED.write_text(f"{datetime.now(timezone.utc):%Y-%m-%d}\n")
    print(f"{len(jobs)} files in {CACHE}")


if __name__ == "__main__":
    main()
