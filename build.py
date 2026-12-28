#!/usr/bin/env python3
"""Render cache/ into a static, JavaScript-free site in dist/."""
import json, re, shutil, sys
from bisect import bisect_left
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlparse

from fetch import UPDATED, cache_path, links_path, load_config, versions

ROOT = Path(__file__).parent
DIST = ROOT / "dist"
CONFIG = load_config()
KEEP = {"b", "strong", "i", "em", "big", "small", "sup", "sub", "br", "span", "u"}
dropped = Counter()
unlinked = Counter()  # cross-references to books this site does not have
VERSES = {}  # book title -> (slug, {(chapter, verse)}), filled in by share_verses()


def local_link(href):
    """Turn a Sefaria ref such as Genesis.31.28 or Genesis.45.4-5 into a link within this site."""
    ref = re.fullmatch(r"(?:https?://(?:www\.)?sefaria\.org)?/?([^./?]+)\.(\d+)(?:[.:](\d+))?(?:-[\d.:]+)?(?:\?.*)?", href)
    title = ref and unquote(ref[1]).replace("_", " ")
    slug, verses = VERSES.get(title, ("", ()))
    if not ref or (int(ref[2]), int(ref[3] or 1)) not in verses:
        unlinked[title or href or "(no target)"] += 1
        return None
    return f"../../{slug}/{ref[2]}/index.html" + (f"#v{ref[3]}" if ref[3] else "")


# A run of Hebrew words, including gershayim, maqaf and the spaces between them.
HEBREW = re.compile(r"[\u0590-\u05ff\ufb1d-\ufb4f]+(?:[\s\"'.,\-]*[\u0590-\u05ff\ufb1d-\ufb4f]+)*")


class Cleaner(HTMLParser):
    """Allowlist Sefaria's inline HTML and lift footnotes out of the text."""

    def __init__(self, lang):
        super().__init__(convert_charrefs=True)
        self.lang = lang
        self.frames = [([], [])]  # (output, open tags); a footnote pushes a frame
        self.notes = []

    def handle_starttag(self, tag, attrs):
        out, stack = self.frames[-1]
        attrs = dict(attrs)
        classes = attrs.get("class") or ""
        if tag == "i" and "footnote" in classes.split():
            stack.append("footnote")
            self.frames.append(([], []))
        elif tag == "br":
            out.append("<br>")
        elif tag == "p":
            if out:
                out.append("<br>")
        elif tag == "a":
            link = local_link(attrs.get("href") or "")
            if link:  # otherwise keep the words without a link
                out.append(f'<a href="{escape(link)}">')
                stack.append(tag)
        elif tag not in KEEP:
            dropped[tag] += 1
        else:
            attr = ""
            if classes:
                attr = f' class="{escape(classes)}"'
            out.append(f"<{tag}{attr}>")
            stack.append(tag)

    def handle_endtag(self, tag):
        out, stack = self.frames[-1]
        if tag == "i" and "i" not in stack and len(self.frames) > 1:
            self.close_frame()
        elif tag in stack:
            while True:
                top = stack.pop()
                out.append(f"</{top}>")
                if top == tag:
                    break

    def close_frame(self):
        out, stack = self.frames.pop()
        out += [f"</{t}>" for t in reversed(stack)]
        self.notes.append("".join(out))
        self.frames[-1][1].pop()  # the "footnote" placeholder

    def handle_data(self, data):
        text = escape(data, quote=False)
        if self.lang == "en":  # so a screen reader switches voice for quoted Hebrew
            text = HEBREW.sub(r'<span lang="he" dir="rtl">\g<0></span>', text)
        self.frames[-1][0].append(text)


def mend(raw):
    """Close end tags that lost their ">", as in "</b meaning", which would swallow the words after them."""
    return re.sub(r"</([a-z]+)(?=\s+[^\s>])", r"</\1>", raw)


def clean(raw, lang="he", key=None):
    """Return (html, [(marker, note html)]). With a key, link markers and notes to each other."""
    p = Cleaner(lang)
    p.feed(mend(raw))
    p.close()
    while len(p.frames) > 1:
        p.close_frame()
    out, stack = p.frames[0]
    html = "".join(out + [f"</{t}>" for t in reversed(stack)]).strip()
    marks = re.findall(r'<sup class="footnote-marker">(.*?)</sup>', html)
    if len(marks) != len(p.notes):
        return html, [("*", n) for n in p.notes]
    if key:
        word = "הערה" if lang == "he" else "Note"
        back = "חזרה לטקסט" if lang == "he" else "back to text"
        ids = iter(range(1, len(marks) + 1))

        def link(m):
            i = next(ids)
            return (f'<sup class="footnote-marker"><a id="{key}-r{i}" href="#{key}-n{i}" '
                    f'aria-label="{word} {plain(m[1])}">{m[1]}</a></sup>')
        html = re.sub(r'<sup class="footnote-marker">(.*?)</sup>', link, html)
        marks = [f'<a id="{key}-n{i}" href="#{key}-r{i}" aria-label="{word} {plain(m)}, {back}">{m}</a>'
                 for i, m in enumerate(marks, 1)]
    return html, list(zip(marks, p.notes))


def plain(html):
    return re.sub(r"<[^>]*>", "", html).replace('"', "&quot;")


def child(node, key):
    """Descend into a named section, or the unnamed main text beside an introduction."""
    return node.get(key) if isinstance(node, dict) else None


def leaves(node, path=()):
    """Yield (1-based path, text) for every non-empty segment under a node."""
    if isinstance(node, str):
        if node.strip():
            yield path, node
    elif isinstance(node, dict):
        yield from leaves(node.get("", []), path)
    else:
        for i, item in enumerate(node or [], 1):
            yield from leaves(item, (*path, i))


def place_by_number(text, nodes):
    """Texts whose own numbering is chapter:verse:comment."""
    placed = {}
    for name in nodes or [None]:
        node = child(text, name) if name else text
        for path, raw in leaves(node):
            if len(path) >= 2:
                placed.setdefault(path[:2], {})[(name or "", *path[2:])] = raw
    return placed


def find_node(text, rest):
    """Follow section names in a ref; return (node, names, numeric part)."""
    names = []
    while isinstance(text, dict):
        rest = rest.lstrip(", ")
        key = max((k for k in text if k and re.match(re.escape(k) + r"(?=[ ,]|$)", rest)), key=len, default="")
        if key not in text:
            return None, names, rest
        names.append(key)
        text, rest = text[key], rest[len(key):]
    return text, names, rest.strip()


def place_by_links(text, title, links, unresolved):
    """Texts organized by parashah: Sefaria's links say which verse each part is on."""
    placed, cache = {}, {}
    for ref, verse in links:
        if not re.match(re.escape(title) + r"(?=[ ,])", ref):
            continue
        at = re.search(r" (\d+)(?::(\d+))?", verse)
        node, names, numbers = find_node(text, ref[len(title):])
        if node is None or not at or not re.fullmatch(r"[\d:]+(-[\d:]+)?", numbers):
            unresolved.append(ref)
            continue
        start, _, end = numbers.partition("-")
        start = tuple(map(int, start.split(":")))
        end = tuple(map(int, end.split(":"))) if end else ()
        end = start[:len(start) - len(end)] + end
        if tuple(names) not in cache:
            cache[tuple(names)] = list(leaves(node))
        segments = cache[tuple(names)]
        spot = placed.setdefault((int(at[1]), int(at[2] or 1)), {})
        # Segments are in path order, so jump to the first and stop after the last.
        for i in range(bisect_left(segments, start, key=lambda s: s[0]), len(segments)):
            path, raw = segments[i]
            if path[:len(end)] > end:
                break
            spot[(*names, *path)] = raw
    return placed


def load(book, text, allowed, links=()):
    """Return {(chapter, verse): {key: segment}} per language, plus version metadata."""
    loaded = {"meta": [], "unresolved": []}
    for lang in ("he", "en"):
        merged = loaded[lang] = {}
        for pin in versions(text, lang):
            data = json.loads(cache_path(text["title"], lang, pin).read_text())
            if data.get("license") in (None, "", "unknown"):  # a book file may supply what the export lacks
                data["license"] = text.get(f"license_{lang}", data.get("license"))
            if data.get("license") not in allowed:
                sys.exit(f"{text['title']} [{lang}]: license {data.get('license')!r} not allowed")
            if text.get("placement") == "links":
                placed = place_by_links(data["text"], text["title"], links, loaded["unresolved"] if lang == "he" else [])
            else:
                placed = place_by_number(data["text"], text.get("nodes"))
            for verse, segments in placed.items():
                spot = merged.setdefault(verse, {})
                for key, raw in segments.items():
                    spot.setdefault(key, raw)  # earlier versions win
            loaded["meta"].append((lang, data))
    return loaded


def passage(he, en, key, tongue="he", where=""):
    """One Hebrew/English pair plus its collapsed footnotes. `key` makes ids unique;
    `tongue` is the language code of the original, such as arc for Aramaic."""
    pair, notes = [], []
    for lang, raw in (("he", he), ("en", en)):
        html, found = clean(raw, lang, f"{key}-{lang}")
        notes += [(lang, *n) for n in found]
        if html:
            attrs = f'lang="{tongue}" dir="rtl"' if lang == "he" else 'lang="en"'
            pair.append(f'<p class="{lang}" {attrs}>{html}</p>')
    out = [f'<div class="pair{" both" if len(pair) == 2 else ""}">' + "\n".join(pair) + "</div>"]
    # Separate blocks per language so the language toggle can hide each one.
    for lang, title in (("he", label("Hebrew notes", "הערות")), ("en", "Notes")):
        items = [f'<li lang="{l}"{" dir=rtl" if l == "he" else ""}><sup>{m}</sup> {n}</li>'
                 for l, m, n in notes if l == lang]
        if items:
            out.append(f'<details class="notes notes-{lang}"><summary>{title} ({len(items)}){where}</summary><ul role="list">{"".join(items)}</ul></details>')
    return "\n".join(out)


# Pure HTML + CSS: style.css hides a language based on which radio is checked.
TOGGLE = """<fieldset class="toggle">
<legend>Show</legend>
<label><input type="radio" name="show" id="show-both" checked> Both</label>
<label><input type="radio" name="show" id="show-he"> Hebrew</label>
<label><input type="radio" name="show" id="show-en"> English</label>
</fieldset>"""


def hidden(html):
    """Text for screen readers only."""
    return f'<span class="vh">{html}</span>'


HE_MONTHS = "ינואר פברואר מרץ אפריל מאי יוני יולי אוגוסט ספטמבר אוקטובר נובמבר דצמבר".split()


def last_updated():
    day = date.fromisoformat(UPDATED.read_text().strip())
    return f'<time datetime="{day}">' + label(f"Last updated {day:%B} {day.day}, {day.year}",
                                              f"עודכן לאחרונה ב־{day.day} ב{HE_MONTHS[day.month - 1]} {day.year}") + "</time>"


def footer(root):
    """The footer on every page. `root` is the relative path to the home page's folder."""
    return f"""<footer>
<p><a href="{root}about.html">{label("About", "אודות")}</a></p>
<p>{label("Texts from", "הטקסטים מאתר")} <a href="https://www.sefaria.org/">{label("Sefaria", "ספריא")}</a>.
<a href="{root}credits.html">{label("Versions and licenses", "מהדורות ורישיונות")}</a>.</p>
<p>{last_updated()}</p>
</footer>"""


def preview(title):
    """What apps show when someone shares a link, and the browser tab's icon."""
    tagline = escape(CONFIG["tagline"])
    return f"""<meta name="description" content="{tagline}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="{escape(CONFIG["site_title"])}">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{tagline}">
<meta property="og:image" content="{escape(CONFIG["site_url"])}preview.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="{escape(CONFIG["site_title"])}: {tagline}">
<meta name="twitter:card" content="summary_large_image">"""


def page(title, content, depth, site, skip="main"):
    name = escape(title) + ("" if title == site else " – " + escape(site))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{name}</title>
{preview(name)}
<link rel="icon" type="image/png" href="{'../' * depth}icon.png">
<link rel="apple-touch-icon" href="{'../' * depth}icon.png">
<link rel="stylesheet" href="{'../' * depth}style.css">
</head>
<body>
<a class="skip" href="#{skip}">{label("Skip to the text", "דילוג לטקסט")}</a>
<header><a href="{'../' * depth}index.html">{escape(site)}</a></header>
<main id="main">
{content}
</main>
{footer('../' * depth)}
</body>
</html>
"""


def write(path, html):
    path.parent.mkdir(parents=True, exist_ok=True)
    html = html.replace(' class=""', "").replace('class="comment "', 'class="comment"').replace('class="commentary "', 'class="commentary"')
    path.write_text(html, encoding="utf-8")


def credits(texts):
    rows = []
    for name, t in texts:
        for lang, m in t["meta"]:
            version = escape(m["versionTitle"].strip())
            src = m.get("versionSource") or ""
            if urlparse(src).scheme in ("http", "https"):
                version = f'<a href="{escape(src)}">{version}</a>'
            kind = "English" if lang == "en" else "original"
            rows.append(f"<li>{escape(name)}, {kind}: {version} ({escape(m['license'])})</li>")
    return rows


SECTIONS = {"Torah": "תורה", "Prophets": "נביאים", "Writings": "כתובים"}  # headings on the home page
GROUPS = {"Targum": "תרגום", "Rishonim": "ראשונים", "Acharonim": "אחרונים", "Modern": "מודרניים"}


def label(en, he):
    """Interface text in both languages; style.css shows one of them."""
    return f'<span class="t-en">{en}</span><span class="t-he" lang="he" dir="rtl"> {he}</span>'


def numeral(n):
    """Hebrew numeral for a chapter number: 15 is טו, 119 is קיט."""
    out = "ק" * (n // 100)
    n %= 100
    if n in (15, 16):
        return out + "ט" + "וז"[n - 15]
    return out + " יכלמנסעפצ"[n // 10].strip() + " אבגדהוזחט"[n % 10].strip()


def hebrew_name(text, loaded, book):
    """The export's Hebrew title without its "on Genesis" / "on the Torah" ending."""
    title = text.get("he_name") or next(m["heTitle"] for _, m in loaded["meta"])
    return re.sub(rf" על (ה?תורה|{re.escape(book['he_title'])})$", "", title)


def only(he, en):
    """CSS class for something that exists in just one language."""
    return "" if he and en else "he-only" if he else "en-only"


def count(total, he, en):
    """A count that follows the language toggle."""
    if total == he == en:
        return f"({total})"
    return "".join(f'<span class="n-{k}">({n})</span>' for k, n in (("all", total), ("he", he), ("en", en)))


def commentator(name, he_name, he, en, verse, tongue):
    """One commentator's collapsed block on one verse, and whether it has Hebrew and English."""
    keys = sorted({*he, *en}, key=lambda k: [(isinstance(x, str), x) for x in k])
    if not keys:
        return "", False, False
    slug = re.sub(r"[^a-z]+", "-", name.lower()).strip("-")
    inner = "\n".join(f'<div class="comment {only(k in he, k in en)}">{passage(he.get(k, ""), en.get(k, ""), f"v{verse}-{slug}-{i}", tongue)}</div>'
                      for i, k in enumerate(keys, 1))
    note = f" {count(len(keys), len(he), len(en))}" if len(keys) > 1 else ""
    if not (he and en):
        note += f' <small>{"Hebrew" if he else "English"} only</small>'
    return (f'<details id="v{verse}-{slug}" class="{only(he, en)}"><summary>{label(escape(name), escape(he_name, quote=False))}{note}</summary>\n'
            f'{inner}\n</details>'), bool(he), bool(en)


def build_book(book, site, allowed):
    links = json.loads(links_path(book["slug"]).read_text()) if links_path(book["slug"]).exists() else []
    base = load(book, book, allowed)
    texts = [(c, load(book, c, allowed, links)) for c in book["commentaries"]]
    if base["he"].keys() != base["en"].keys():
        sys.exit(f"{book['title']}: Hebrew and English verses differ")
    he_names = {c["name"]: hebrew_name(c, t, book) for c, t in texts}
    verses = {}
    for c, v in sorted(base["he"]):
        verses.setdefault(c, []).append(v)
    for c, t in texts:
        stray = [v for v in {*t["he"], *t["en"]} if v not in base["he"]]
        if stray or t["unresolved"]:
            print(f"  {c['name']}: {len(stray)} places outside the book, {len(t['unresolved'])} unresolved refs {t['unresolved'][:3]}")
    total, sizes = len(verses), []
    for c in range(total):
        nav = [f'<a href="../{c}/index.html" rel="prev">{label(f"← Chapter {c}", f"→ פרק {numeral(c)}")}</a>' if c else "<span></span>",
               '<a href="../index.html">' + label("All chapters", "כל הפרקים") + "</a>",
               f'<a href="../{c + 2}/index.html" rel="next">{label(f"Chapter {c + 2} →", f"פרק {numeral(c + 2)} ←")}</a>' if c + 1 < total else "<span></span>"]
        top, bottom = (f'<nav aria-labelledby="nav-{i}"><span class="vh" id="nav-{i}">{label(e, h)}</span>' + " ".join(nav) + "</nav>"
                       for i, e, h in ((1, "Chapters", "פרקים"), (2, "Chapters, end of page", "פרקים, סוף העמוד")))
        out = ["<h1>" + label(f'{book["title"]} {c + 1} <span lang="he" dir="rtl">{book["he_title"]}</span>', f'{book["he_title"]} {numeral(c + 1)}') + "</h1>", top, TOGGLE, '<ol class="verses" id="verses" role="list" tabindex="-1">']
        if verses[c + 1] != list(range(1, len(verses[c + 1]) + 1)):
            sys.exit(f"{book['title']} {c + 1}: verses are not numbered 1, 2, 3...")  # CSS counts them
        for v in verses[c + 1]:
            at, groups, shown, hebrew, english = (c + 1, v), {}, 0, 0, 0
            for text, t in texts:
                html, has_he, has_en = commentator(text["name"], he_names[text["name"]], t["he"].get(at, {}), t["en"].get(at, {}), v, text.get("lang", "he"))
                if not html:
                    continue
                groups.setdefault(text["group"], []).append((html, has_he, has_en))
                shown += 1
                hebrew += has_he
                english += has_en
            blocks = []
            for group, items in groups.items():
                cls = only(any(i[1] for i in items), any(i[2] for i in items))
                blocks += [f'<h3 class="{cls}">{label(group, GROUPS[group])}</h3>', *(i[0] for i in items)]
            (he,), (en,) = base["he"][at].values(), base["en"][at].values()
            where = hidden(label(f", verse {v}", f", פסוק {numeral(v)}"))
            out.append(f'<li id="v{v}">\n<h2><a href="#v{v}">{hidden(label(f"Verse {v}", f"פסוק {numeral(v)}"))}</a></h2>\n' + passage(he, en, f"v{v}", where=where))
            if blocks:
                out.append(f'<details class="commentary {only(hebrew, english)}"><summary>{label("Commentary", "מפרשים")} {count(shown, hebrew, english)}{where}</summary>\n'
                           + "\n".join(blocks) + "\n</details>")
            out.append("</li>")
        out += ["</ol>", bottom]
        path = DIST / book["slug"] / str(c + 1) / "index.html"
        # Within a chapter, use a bare #v3 so the page (and the language toggle) is not reloaded.
        html = "\n".join(out).replace(f'href="../../{book["slug"]}/{c + 1}/index.html#', 'href="#')
        write(path, page(f"{book['title']} {c + 1}", html, 2, site, "verses"))
        sizes.append((path.stat().st_size, c + 1))
    links = "".join(f'<li><a href="{c + 1}/index.html">{c + 1}</a></li>' for c in range(total))
    write(DIST / book["slug"] / "index.html",
          page(book["title"], f'<h1>{book["title"]} <span lang="he" dir="rtl">{book["he_title"]}</span></h1>\n<ol class="chapters" role="list">{links}</ol>', 1, site))
    big, chapter = max(sizes)
    print(f"{book['title']}: {total} chapters, {sum(s for s, _ in sizes) / 1e6:.1f} MB, largest is chapter {chapter} at {big / 1e6:.2f} MB")
    return credits([(book["title"], base), *((c["name"], t) for c, t in texts)])


def share_verses(verses):
    VERSES.update(verses)


def run_book(book, site, allowed):
    """Build one book in a worker process and hand back its tallies."""
    unlinked.clear()  # a worker may build more than one book
    dropped.clear()
    return build_book(book, site, allowed), unlinked, dropped


def main():
    config = CONFIG
    site = config["site_title"]
    shutil.rmtree(DIST, ignore_errors=True)
    used = []
    for book in config["books"]:
        VERSES[book["title"]] = book["slug"], set(load(book, book, config["allowed_licenses"])["he"])
    with ProcessPoolExecutor(5, initializer=share_verses, initargs=(VERSES,)) as pool:
        jobs = [pool.submit(run_book, book, site, config["allowed_licenses"]) for book in config["books"]]
        for job in jobs:
            rows, plain, tags = job.result()
            used += rows
            unlinked.update(plain)
            dropped.update(tags)
    items = ""
    for section, he_section in SECTIONS.items():
        rows = "".join(f'<li><a href="{b["slug"]}/index.html">{b["title"]} <span lang="he" dir="rtl">{b["he_title"]}</span></a></li>'
                       for b in config["books"] if b["section"] == section)
        items += (f'<details class="section"><summary><h2>{section} <span lang="he" dir="rtl">{he_section}</span></h2></summary>\n'
                  f'<ul>{rows}</ul>\n</details>\n')
    write(DIST / "index.html", page(site, f'<h1>{escape(site)}</h1>\n<p class="tagline">{escape(config["tagline"])}</p>\n{items}', 0, site))
    write(DIST / "about.html", page("About", (ROOT / "about.html").read_text(), 0, site))
    write(DIST / "credits.html", page("Versions and licenses",
          "<h1>Versions and licenses</h1>\n<p>All texts come from the Sefaria export. Footnotes were moved below each passage, "
          "and some commentaries combine more than one translation. Texts marked CC-BY-NC may not be used commercially.</p>\n<ul>" + "\n".join(dict.fromkeys(used)) + "</ul>", 0, site))
    for name in ("style.css", "preview.png", "icon.png"):
        shutil.copy(ROOT / name, DIST)
    (DIST / ".nojekyll").touch()
    if unlinked:
        print("  references left as plain text:", dict(unlinked))
    if dropped:
        print("  tags dropped:", dict(dropped))


if __name__ == "__main__":
    main()
