#!/usr/bin/env python3
"""Render cache/ into a static, JavaScript-free site in dist/.

Run it from the folder of the site to build, as with fetch.py.
"""
import base64, json, re, shutil, sys
from bisect import bisect_left
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from functools import cache
from html import escape
from html.parser import HTMLParser
from urllib.parse import unquote, urlparse

from fetch import CODE, SITE, UPDATED, cache_path, image_path, links_path, load_config, schema_path, versions

DIST = SITE / "dist"
CONFIG = load_config()
KEEP = {"b", "strong", "i", "em", "big", "small", "sup", "sub", "br", "span", "u"}
dropped = Counter()
unlinked = Counter()  # cross-references to books this site does not have
VERSES = {}  # book title -> (slug, {(chapter, verse)}, numbering), filled in by share_verses()


# What the pages of a book and the numbered parts of a page are called, by the book's `numbering`.
CHAPTERS = {"page": "Chapter ", "he_page": "פרק ", "pages": "Chapters", "he_pages": "פרקים", "all": "כל הפרקים"}
WORDS = {"verse": {**CHAPTERS, "part": "Verse", "he_part": "פסוק"},
         "mishnah": {**CHAPTERS, "part": "Mishnah", "he_part": "משנה"},
         "daf": {"page": "", "he_page": "", "pages": "Pages", "he_pages": "דפים", "all": "כל הדפים", "part": "Passage", "he_part": "קטע"}}


def unit(n, numbering):
    """A page's number as shown and used in its address. Sefaria counts sides of a daf from 1a, so the third is 2a."""
    return f"{(n + 1) // 2}{'ba'[n % 2]}" if numbering == "daf" else str(n)


def he_unit(n, numbering):
    if numbering != "daf":
        return numeral(n)
    daf = numeral((n + 1) // 2)
    return (daf + "׳" if len(daf) == 1 else f"{daf[:-1]}״{daf[-1]}") + (" א" if n % 2 else " ב")


def unit_index(text, numbering):
    """The reverse of unit(); 0 if the text is not such a page."""
    match = re.fullmatch(r"(\d+)([ab])" if numbering == "daf" else r"(\d+)", text)
    return 0 if not match else int(match[1]) * 2 - (match[2] == "a") if numbering == "daf" else int(match[1])


def companion():
    """The other site's config, read from its folder beside this one. With --local, links to
    it open the copy built on this computer instead of the published one."""
    if "companion" not in CONFIG:
        return None
    folder = (SITE / CONFIG["companion"]).resolve()
    config = load_config(folder)
    if "--local" in sys.argv:
        config["site_url"] = (folder / "dist").as_uri() + "/"
    return config


OTHER = companion()
# Verses cited in the English of this site link to the companion.
ELSEWHERE = {b["title"]: b for b in OTHER["books"]} if OTHER and CONFIG.get("link_citations") else {}
# "I Kings 7:26" also appears with a non-breaking space or as "i Kings".
CITATION = re.compile(r"\b(%s)[ \xa0](\d+):(\d+)" % "|".join(
    re.sub(r"^(I+)\\ ", lambda m: f"(?:{m[1]}|{m[1].lower()})[ \xa0]", re.escape(t)) for t in sorted(ELSEWHERE, key=len, reverse=True))) if ELSEWHERE else None


@cache
def cited_verses(title):
    book = ELSEWHERE[title]
    return set(load(book, {"title": title, "he": book["he"]}, CONFIG["allowed_licenses"])["he"])


def cite(match):
    """Link a verse cited in the English to the companion site, unless the citation is a mistake."""
    title = re.sub(r"^i+(?= )", lambda m: m[0].upper(), match[1].replace("\xa0", " "))
    if (int(match[2]), int(match[3])) not in cited_verses(title):
        return match[0]
    return f'<a href="{OTHER["site_url"]}{ELSEWHERE[title]["slug"]}/{match[2]}/index.html#v{match[3]}">{match[0]}</a>'


def local_link(href):
    """Turn a Sefaria ref such as Genesis.31.28 or Genesis.45.4-5 into a link within this site."""
    ref = re.fullmatch(r"(?:https?://(?:www\.)?sefaria\.org)?/?([^./?]+)\.(\d+[ab]?)(?:[.:](\d+))?(?:-[\d.:]+)?(?:\?.*)?", href)
    title = ref and unquote(ref[1]).replace("_", " ")
    slug, verses, numbering = VERSES.get(title, ("", (), ""))
    if not ref or (unit_index(ref[2], numbering), int(ref[3] or 1)) not in verses:
        unlinked[title or href or "(no target)"] += 1
        return None
    return f"../../{slug}/{ref[2]}/index.html" + (f"#v{ref[3]}" if ref[3] else "")


def picture(src):
    """A diagram as data inside the page, so that nothing is loaded from another site."""
    if re.fullmatch(r"data:image/(png|jpeg|gif);base64,[A-Za-z0-9+/=\s]+", src):
        return src
    if src.startswith("https://") and image_path(src).exists():
        data = image_path(src).read_bytes()
        for start, kind in ((b"\x89PNG", "png"), (b"\xff\xd8", "jpeg"), (b"GIF8", "gif")):
            if data.startswith(start):
                return f"data:image/{kind};base64,{base64.b64encode(data).decode()}"
    return None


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
        elif tag == "img" and picture(attrs.get("src") or ""):
            out.append(f'<img src="{picture(attrs["src"])}" alt="{"diagram" if self.lang == "en" else "תרשים"}">')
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
            if CITATION and "a" not in self.frames[-1][1]:
                text = CITATION.sub(cite, text)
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
            if data.get("license") == "PD":
                data["license"] = "Public Domain"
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


SECTIONS = {"Torah": "תורה", "Prophets": "נביאים", "Writings": "כתובים",
            "Seder Zeraim": "סדר זרעים", "Seder Moed": "סדר מועד", "Seder Nashim": "סדר נשים",
            "Seder Nezikin": "סדר נזיקין", "Seder Kodashim": "סדר קדשים", "Seder Tahorot": "סדר טהרות"}  # headings on the home page
# The home page's main headings, in order. A book belongs to its site's, unless its file has a `collection`.
COLLECTIONS = {"Tanakh": "תנ״ך", "Mishnah": "משנה", "Talmud": "תלמוד"}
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
    numbering, words = book["numbering"], WORDS[book["numbering"]]
    links = json.loads(links_path(book["slug"]).read_text()) if links_path(book["slug"]).exists() else []
    base = load(book, book, allowed)
    texts = [(c, load(book, c, allowed, links)) for c in book["commentaries"]]
    # The Talmud's chapter endings (hadran) have no English; anything else must match.
    if base["he"].keys() != base["en"].keys() and not (numbering == "daf" and base["en"].keys() < base["he"].keys()):
        sys.exit(f"{book['title']}: Hebrew and English verses differ")
    he_names = {c["name"]: hebrew_name(c, t, book) for c, t in texts}
    verses = {}
    for c, v in sorted(base["he"]):
        verses.setdefault(c, []).append(v)
    for c, t in texts:
        stray = [v for v in {*t["he"], *t["en"]} if v not in base["he"]]
        if stray or t["unresolved"]:
            print(f"  {c['name']}: {len(stray)} places outside the book, {len(t['unresolved'])} unresolved refs {t['unresolved'][:3]}")
    pages, sizes = sorted(verses), []
    for at_page, n in enumerate(pages):
        before, after = pages[at_page - 1] if at_page else 0, pages[at_page + 1] if at_page + 1 < len(pages) else 0
        nav = [f'<a href="../{unit(before, numbering)}/index.html" rel="prev">{label(f"← {words['page']}{unit(before, numbering)}", f"→ {words['he_page']}{he_unit(before, numbering)}")}</a>' if before else "<span></span>",
               '<a href="../index.html">' + label(f"All {words['pages'].lower()}", words["all"]) + "</a>",
               f'<a href="../{unit(after, numbering)}/index.html" rel="next">{label(f"{words['page']}{unit(after, numbering)} →", f"{words['he_page']}{he_unit(after, numbering)} ←")}</a>' if after else "<span></span>"]
        top, bottom = (f'<nav aria-labelledby="nav-{i}"><span class="vh" id="nav-{i}">{label(e, h)}</span>' + " ".join(nav) + "</nav>"
                       for i, e, h in ((1, words["pages"], words["he_pages"]), (2, f"{words['pages']}, end of page", f"{words['he_pages']}, סוף העמוד")))
        out = ["<h1>" + label(f'{book["title"]} {unit(n, numbering)} <span lang="he" dir="rtl">{book["he_title"]}</span>', f'{book["he_title"]} {he_unit(n, numbering)}') + "</h1>", top, TOGGLE, '<ol class="verses" id="verses" role="list" tabindex="-1">']
        if verses[n] != list(range(1, len(verses[n]) + 1)):
            sys.exit(f"{book['title']} {unit(n, numbering)}: verses are not numbered 1, 2, 3...")  # CSS counts them
        for v in verses[n]:
            at, groups, shown, hebrew, english = (n, v), {}, 0, 0, 0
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
            (he,), (en,) = base["he"][at].values(), base["en"].get(at, {"": ""}).values()
            where = hidden(label(f", {words['part'].lower()} {v}", f", {words['he_part']} {numeral(v)}"))
            out.append(f'<li id="v{v}">\n<h2><a href="#v{v}">{hidden(label(f"{words['part']} {v}", f"{words['he_part']} {numeral(v)}"))}</a></h2>\n' + passage(he, en, f"v{v}", where=where) + ("" if en else '\n<p class="n-en">(Not translated)</p>'))
            if blocks:
                out.append(f'<details class="commentary {only(hebrew, english)}"><summary>{label("Commentary", "מפרשים")} {count(shown, hebrew, english)}{where}</summary>\n'
                           + "\n".join(blocks) + "\n</details>")
            out.append("</li>")
        out += ["</ol>", bottom]
        path = DIST / book["slug"] / unit(n, numbering) / "index.html"
        # Within a chapter, use a bare #v3 so the page (and the language toggle) is not reloaded.
        html = "\n".join(out).replace(f'href="../../{book["slug"]}/{unit(n, numbering)}/index.html#', 'href="#')
        write(path, page(f"{book['title']} {unit(n, numbering)}", html, 2, site, "verses"))
        sizes.append((path.stat().st_size, n))
    write(DIST / book["slug"] / "index.html",
          page(book["title"], f'<h1>{book["title"]} <span lang="he" dir="rtl">{book["he_title"]}</span></h1>\n{page_list(book, pages, verses)}', 1, site))
    big, chapter = max(sizes)
    print(f"{book['title']}: {len(pages)} {words['pages'].lower()}, {sum(s for s, _ in sizes) / 1e6:.1f} MB, largest is {words['page'].lower()}{unit(chapter, numbering)} at {big / 1e6:.2f} MB")
    return credits([(book["title"], base), *((c["name"], t) for c, t in texts)])


def page_list(book, pages, verses):
    """Links to every page. A tractate's are grouped by chapter, and a page where one chapter
    ends and the next begins is listed under both, the second time at the new chapter's first passage."""
    numbering = book["numbering"]

    def links(some, first=1):
        return '<ol class="chapters" role="list">' + "".join(
            f'<li><a href="{unit(n, numbering)}/index.html{f"#v{first}" if first > 1 and n == some[0] else ""}">{unit(n, numbering)}</a></li>' for n in some) + "</ol>"
    if numbering != "daf":
        return links(pages)
    out, covered = [], set()
    for node in json.loads(schema_path(book["slug"]).read_text()).get("alts", {}).get("Chapters", {}).get("nodes", []):
        ref = re.fullmatch(r"(\d+[ab])(?::(\d+))?(?:-(?:(\d+[ab])(?::)?)?(\d+)?)?", node["wholeRef"][len(book["title"]) + 1:])
        if not ref:
            sys.exit(f"{book['title']}: cannot read chapter {node['wholeRef']!r}")
        start, end = unit_index(ref[1], numbering), unit_index(ref[3] or ref[1], numbering)
        some = [n for n in pages if start <= n <= end]
        covered |= {(n, v) for n in some for v in verses[n] if (n, v) >= (start, int(ref[2] or 1)) and (n, v) <= (end, int(ref[4] or 10 ** 6))}
        name = node["title"].replace("; ", ": ", 1)
        out.append(f'<h2>{escape(name, quote=False)} <span lang="he" dir="rtl">{escape(node["heTitle"], quote=False)}</span></h2>\n{links(some, int(ref[2] or 1))}')
    missing = [(n, v) for n in pages for v in verses[n] if (n, v) not in covered]
    if missing:
        print(f"  {book['title']}: {len(missing)} passages in no chapter, from {unit(missing[0][0], numbering)}:{missing[0][1]}")
    return "\n".join(out) if {n for n, _ in covered} == set(pages) else links(pages)


def contents():
    """The home page's table of contents. It covers both sites and is the same on each."""
    out = []
    sites = [("" if config is CONFIG else config["site_url"], config) for config in (CONFIG, OTHER) if config]
    for collection, he_collection in COLLECTIONS.items():
        books = [(base, b) for base, config in sites for b in config["books"] if b.get("collection", config["name"]) == collection]
        if books:
            out.append(f'<h2 class="site">{collection} <span lang="he" dir="rtl">{he_collection}</span></h2>')
        for section, he_section in SECTIONS.items():
            # Under the heading Mishnah, "Mishnah Berakhot" is just "Berakhot".
            rows = "".join(f'<li><a href="{base}{b["slug"]}/index.html">{b["title"].removeprefix(collection + " ")} '
                           f'<span lang="he" dir="rtl">{b["he_title"].removeprefix(he_collection + " ")}</span></a></li>'
                           for base, b in books if b["section"] == section)
            if rows:
                out.append(f'<details class="section"><summary><h3>{section} <span lang="he" dir="rtl">{he_section}</span></h3></summary>\n<ul>{rows}</ul>\n</details>')
    return "\n".join(out)


def all_credits(used):
    """The credits page, covering both sites. Each build records its own list in credits.json, kept
    in its repo, because the other site is built without this one's texts."""
    used = {collection: list(dict.fromkeys(rows)) for collection, rows in used.items()}
    (SITE / "credits.json").write_text(json.dumps(used, ensure_ascii=False, indent=1) + "\n")
    if OTHER:
        file = SITE / CONFIG["companion"] / "credits.json"
        if file.exists():
            used |= json.loads(file.read_text())
        else:
            print(f"  {file} is missing, so the credits cover only this site. Build the other one first.")
    lists = "\n".join(f'<h2>{name} <span lang="he" dir="rtl">{he_name}</span></h2>\n<ul>' + "\n".join(used[name]) + "</ul>"
                      for name, he_name in COLLECTIONS.items() if name in used)
    return ("<h1>Versions and licenses</h1>\n<p>All texts come from the Sefaria export. Footnotes were moved below each passage, "
            "and some commentaries combine more than one translation. Texts marked CC-BY-NC may not be used commercially.</p>\n" + lists)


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
    used = {}
    for book in config["books"]:
        VERSES[book["title"]] = book["slug"], set(load(book, book, config["allowed_licenses"])["he"]), book["numbering"]
    with ProcessPoolExecutor(5, initializer=share_verses, initargs=(VERSES,)) as pool:
        jobs = [pool.submit(run_book, book, site, config["allowed_licenses"]) for book in config["books"]]
        for book, job in zip(config["books"], jobs):
            rows, plain, tags = job.result()
            used.setdefault(book.get("collection", config["name"]), []).extend(rows)
            unlinked.update(plain)
            dropped.update(tags)
    write(DIST / "index.html", page(site, f'<h1>{escape(site)}</h1>\n<p class="tagline">{escape(config["tagline"])}</p>\n{contents()}', 0, site))
    write(DIST / "about.html", page("About", (CODE / "about.html").read_text(), 0, site))
    write(DIST / "credits.html", page("Versions and licenses", all_credits(used), 0, site))
    for name in ("style.css", "preview.png", "icon.png"):
        shutil.copy(CODE / name, DIST)
    (DIST / ".nojekyll").touch()
    if unlinked:
        print("  references left as plain text:", dict(unlinked))
    if dropped:
        print("  tags dropped:", dict(dropped))


if __name__ == "__main__":
    main()
