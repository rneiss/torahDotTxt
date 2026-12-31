#!/usr/bin/env python3
"""Render cache/ into a static, JavaScript-free site in dist/.

Run it from the folder of the site to build, as with fetch.py.
"""
import base64, json, os, re, shutil, sys, tomllib
from bisect import bisect_left, bisect_right
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from functools import cache
from html import escape, unescape
from html.parser import HTMLParser
from urllib.parse import unquote, urlencode, urlparse

from fetch import CODE, CONNECTIONS, SITE, UPDATED, cache_path, image_path, links_path, load_config, schema_path, title_of, versions

DIST = SITE / "dist"
CONFIG = load_config()
KEEP = {"b", "strong", "i", "em", "big", "small", "sup", "sub", "br", "span", "u"}
HTML = KEEP | {"a", "p", "img", "div", "table", "tbody", "thead", "tr", "td", "th", "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "hr", "font", "s", "center", "cite", "q", "code", "pre", "del", "ins", "strike", "tt", "dir", "bdi", "bdo", "wbr"}
dropped = Counter()
unlinked = Counter()  # cross-references to books this site does not have
VERSES = {}  # book title -> (slug, {(chapter, verse)}, numbering), filled in by share_verses()


# What the pages of a book and the numbered parts of a page are called, by the book's `numbering`.
CHAPTERS = {"page": "Chapter ", "he_page": "פרק ", "pages": "Chapters", "he_pages": "פרקים", "all": "כל הפרקים"}
WORDS = {"verse": {**CHAPTERS, "part": "Verse", "he_part": "פסוק"},
         "mishnah": {**CHAPTERS, "part": "Mishnah", "he_part": "משנה"},
         "daf": {"page": "", "he_page": "", "pages": "Pages", "he_pages": "דפים", "all": "כל הדפים", "part": "Passage", "he_part": "קטע"},
         "midrash": {**CHAPTERS, "he_page": "פרשה ", "he_pages": "פרשות", "all": "כל הפרשות", "part": "Section", "he_part": "סימן"}}  # a book file may change these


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
# Verses cited in English become links: everywhere on a site with `link_citations`, to the companion's
# Tanakh; otherwise only in midrash, to the Tanakh on the same site.
CITES_COMPANION = bool(OTHER and CONFIG.get("link_citations"))
ELSEWHERE = {b["title"]: b for b in (OTHER if CITES_COMPANION else CONFIG)["books"] if b["numbering"] == "verse"}
citing = CITES_COMPANION  # build_book() turns this on for midrash
# "I Kings 7:26" also appears with a non-breaking space or as "i Kings".
CITATION = re.compile(r"\b(%s)[ \xa0](\d+):(\d+)" % "|".join(
    re.sub(r"^(I+)\\ ", lambda m: f"(?:{m[1]}|{m[1].lower()})[ \xa0]", re.escape(t)) for t in sorted(ELSEWHERE, key=len, reverse=True))) if ELSEWHERE else None


@cache
def cited_verses(title):
    book = ELSEWHERE[title]
    return set(load(book, {"title": title, "he": book["he"]}, CONFIG["allowed_licenses"])["he"])


def cite(match):
    """Link a verse cited in the English, unless the citation is a mistake."""
    title = re.sub(r"^i+(?= )", lambda m: m[0].upper(), match[1].replace("\xa0", " "))
    if (int(match[2]), int(match[3])) not in cited_verses(title):
        return match[0]
    return f'<a href="{OTHER["site_url"] if CITES_COMPANION else "../../"}{ELSEWHERE[title]["slug"]}/{match[2]}/index.html#v{match[3]}">{match[0]}</a>'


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
            if citing and CITATION and "a" not in self.frames[-1][1]:
                text = CITATION.sub(cite, text)
        self.frames[-1][0].append(text)


def mend(raw):
    """Close end tags that lost their ">", as in "</b meaning", which would swallow the words after them."""
    raw = re.sub(r"</([a-z]+)(?=\s+[^\s>])", r"</\1>", raw)
    # Some translators put words in angle brackets, as in "<the rest of> the verse"; those are text, not tags.
    return re.sub(r"<(?=([A-Za-z][^\s<>/]*))", lambda m: "<" if m[1].lower().rstrip(":") in HTML else "&lt;", raw)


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


def paths(node, path=()):
    """Like leaves(), but keeps the names of named sections in the path."""
    if isinstance(node, str):
        if node.strip():
            yield path, node
    else:
        for key, item in node.items() if isinstance(node, dict) else enumerate(node or [], 1):
            yield from paths(item, path if key == "" else (*path, key))


def slugify(name):
    """A name as it appears in addresses. The Sifra has both a "Chapter 2" and a "Chapter 2*"."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower().replace("'", "").replace("*", "b")).strip("-")


@cache
def layout(slug):
    """How a midrash, which may have named sections and any number of levels, becomes pages of numbered parts.
    A page is a chapter or a named section. In a book file, `split` names sections too long for one page, whose
    own sections become pages; `batch` puts that many short chapters on each page; and `divisions` makes
    pages of the book's divisions by parashah.
    Returns ({page number: page}, {path in the text: (page number, part number)})."""
    book = next(b for config in (CONFIG, OTHER) if config for b in config["books"] if b["slug"] == slug)
    trees = [json.loads(cache_path(book["title"], lang, pin).read_text())["text"] for lang in ("he", "en") for pin in versions(book, lang)]
    schema = json.loads(schema_path(slug).read_text())
    he_names, order = {}, {}

    def name_sections(tree, node, path=()):
        """Pair the text's named sections with the schema's, which has their Hebrew names."""
        if isinstance(tree, dict):
            if len(tree) != len(node["nodes"]):
                sys.exit(f"{book['title']}: sections differ from the schema at {path}")
            for i, (key, sub) in enumerate(zip(tree, node["nodes"])):
                he_names[(*path, key)], order[(*path, key)] = sub.get("heTitle", ""), i
                name_sections(tree[key], sub, (*path, key) if key else path)

    def in_order(path):
        # Chapters outside any named section belong where the unnamed section "" is.
        return [(order[path[:i + 1]], 0) if isinstance(x, str) else (order.get((*path[:i], ""), 0), x) for i, x in enumerate(path)]

    def words(path, start=0):
        """English and Hebrew for path[start:], such as "Chapter 2 10" or "3:1"."""
        en = he = ""
        for i in range(start, len(path)):
            x, after_number = path[i], i > start and isinstance(path[i - 1], int)
            if isinstance(x, int):
                en, he = (f"{text}{':' if after_number else ' ' if text else ''}{n}" for text, n in ((en, x), (he, numeral(x))))
            else:
                between = "" if i == start else " " if after_number else sep
                en, he = en + between + x, he + between + he_names[path[:i + 1]]
        return en, he

    name_sections(trees[0], schema["schema"])
    divisions = []
    for node in schema["alts"][book["divisions"]]["nodes"] if "divisions" in book else []:
        start = re.match(r"[ ,]+(\d+)(?::(\d+))?", node["wholeRef"][len(book["title"]):])
        divisions.append(((int(start[1]), int(start[2] or 1)), node["title"], node["heTitle"]))
    pages, spots, ids = {}, {}, {}
    split, batch, sep = set(book.get("split", ())), book.get("batch"), ", "
    last = max((p[0] for tree in trees for p, _ in paths(tree) if isinstance(p[0], int)), default=0)
    for path in sorted({p for tree in trees for p, _ in paths(tree)}, key=in_order):
        if divisions:
            _, en, he = [d for d in divisions if d[0] <= path][-1]
            depth, key, above = 0, en, ()
        elif batch and isinstance(path[0], int):
            first = (path[0] - 1) // batch * batch + 1
            end = min(first + batch - 1, last)
            en, he = f"{first}–{end}", f"{numeral(first)}–{numeral(end)}"
            depth, key, above = 0, en, ()
        else:
            depth = 1
            while len(path) > depth + 1 and ", ".join(map(str, path[:depth])) in split:
                depth += 1
            en, he = words(path[:depth])
            key, above = path[:depth], path[:depth - 1]
        n = ids.setdefault(key, len(ids) + 1)
        page = pages.setdefault(n, {"slug": slugify(en), "named": not en.isdigit(), "en": en, "he": he, "parts": {},
                                    # What the book's own page shows: a heading for the section it is in, and its name there.
                                    "above": words(above), "short": words(path[:depth], len(above)) if depth else (en, he),
                                    "whole": depth == 0, "between": ":" if depth and isinstance(path[depth - 1], int) else " "})
        v = len(page["parts"]) + 1
        spots[path] = n, v
        rest, sep = path[depth:], " "
        en_part, he_part = words(path, depth)
        sep = ", "
        page["parts"][v] = {"id": slugify("-".join(map(str, rest))), "group": rest[:-1], "en": en_part, "he": he_part}
    if len({p["slug"] for p in pages.values()}) != len(pages):
        sys.exit(f"{book['title']}: two pages have the same address")
    return pages, spots


def place_by_layout(text, spots):
    """Put a midrash, or a commentary that follows its sections, where layout() says."""
    placed = {}
    for path, raw in paths(text):
        depth = next((d for d in range(len(path), 0, -1) if path[:d] in spots), 0)
        # A comment on a section the book does not have is counted as outside it.
        placed.setdefault(spots[path[:depth]] if depth else (0, path), {})[path[depth:]] = raw
    return placed


def place_by_markers(text, book, name):
    """A commentary numbered by notes: the book's own text has a marker where each note belongs,
    counting from 1 in every section."""
    spots, notes = layout(book["slug"])[1], {}
    for pin in versions(book, "he"):
        for path, raw in paths(json.loads(cache_path(book["title"], "he", pin).read_text())["text"]):
            for tag in re.findall(r"<i [^>]*data-commentator[^>]*>", raw):
                order = re.search(r'data-order="(\d+)"', tag)
                if order and f'data-commentator="{name}"' in tag:
                    notes.setdefault((path[0], int(order[1])), spots[path])
    placed = {}
    for path, raw in paths(text):
        placed.setdefault(notes.get(path[:2], (0, path)), {})[path[1:]] = raw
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
            if text.get("placement") == "markers":
                placed = place_by_markers(data["text"], book, text["name"])
            elif book.get("numbering") == "midrash":
                placed = place_by_layout(data["text"], layout(book["slug"])[1])
            elif text.get("placement") == "links":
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
<p><a href="{root}credits.html">{label("Text versions and licenses", "מהדורות ורישיונות")}</a>. <a href="{root}translations.html">{label("Translation Coverage", "תרגומים")}</a>.</p>
<p>{last_updated()}</p>
</footer>"""


# Named first in descriptions, being the ones most people look for.
WELL_KNOWN = ["Rashi", "Tosafot", "Ramban", "Ibn Ezra", "Sforno", "Radak", "Rambam", "Bartenura", "Tosafot Yom Tov", "Steinsaltz", "Onkelos", "Malbim"]


def languages(he, en):
    """A page counts as being in English if at least half of its passages are."""
    return "in Hebrew and English" if en * 2 >= he else "in Hebrew"


def with_commentaries(names):
    """The end of a description: ", with Rashi, Ramban, Ibn Ezra and 62 other commentaries"."""
    names = sorted(names, key=lambda name: WELL_KNOWN.index(name) if name in WELL_KNOWN else len(WELL_KNOWN))
    if len(names) > 4:
        names[3:] = [f"{len(names) - 3} other commentaries"]
    return ", with " + " and ".join(filter(None, (", ".join(names[:-1]), names[-1]))) if names else ""


def opening(raw, lang):
    """The first words of a passage, without its notes."""
    text = re.sub(r'<sup class="footnote-marker">.*?</sup>', "", clean(raw, lang)[0])
    text = " ".join(unescape(re.sub(r"<[^>]*>", "", re.sub(r"<br[^>]*>", " ", text))).split())
    return text if len(text) <= 90 else text[:90].rsplit(" ", 1)[0].rstrip(" ,;:.–—-") + "…"


def preview(title, about):
    """What search engines and apps show for a link to this page."""
    tagline = escape(CONFIG["tagline"].replace("\n", " "))
    about = escape(about) or tagline
    return f"""<meta name="description" content="{about}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="{escape(CONFIG["site_title"])}">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{about}">
<meta property="og:image" content="{escape(CONFIG["site_url"])}preview.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="{escape(CONFIG["site_title"])}: {tagline}">
<meta name="twitter:card" content="summary_large_image">"""


def page(title, content, depth, site, skip="main", about=""):
    """A whole page. `about` describes it to search engines; without one, they get the site's tagline."""
    name = escape(title) + ("" if title == site else " – " + escape(site))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{name}</title>
{preview(name, about)}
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


def address_of(path):
    """A page's address on the published site."""
    return CONFIG["site_url"] + path.relative_to(DIST).as_posix().removesuffix("index.html")


def counter(path, html):
    """An invisible image that counts a visit to this page, without JavaScript. Only in the copy
    GitHub publishes, so that builds opened on a computer are not counted."""
    if "goatcounter" not in CONFIG or "GITHUB_ACTIONS" not in os.environ:
        return ""
    # The full address, since both sites share one account.
    address = address_of(path).removeprefix("https://")
    title = unescape(re.search("<title>(.*?)</title>", html)[1])
    return f'<img class="counter" src="https://{CONFIG["goatcounter"]}.goatcounter.com/count?{escape(urlencode({"p": address, "t": title}))}" alt="" width="1" height="1">\n'


def write(path, html):
    path.parent.mkdir(parents=True, exist_ok=True)
    html = html.replace("</body>", counter(path, html) + "</body>")
    # Links here end in index.html, so tell search engines that both addresses are one page.
    html = html.replace("</head>", f'<link rel="canonical" href="{address_of(path)}">\n</head>', 1)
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
            "Midrash Rabbah": "מדרש רבה", "Aggadic Midrash": "מדרשי אגדה", "Halakhic Midrash": "מדרשי הלכה",
            "Seder Zeraim": "סדר זרעים", "Seder Moed": "סדר מועד", "Seder Nashim": "סדר נשים",
            "Seder Nezikin": "סדר נזיקין", "Seder Kodashim": "סדר קדשים", "Seder Tahorot": "סדר טהרות",
            "Early Works": "ספרים מוקדמים", "Chabad": "חב״ד", "Breslov": "ברסלב", "Izhbitz": "איזביצא",
            "R' Tzadok HaKohen": "ר׳ צדוק הכהן", "Piaseczno Rebbe": "האדמו״ר מפיאסצנה", "Other Works": "ספרים נוספים"}  # headings on the home page
# The home page's main headings, in order. A book belongs to its site's, unless its file has a `collection`.
COLLECTIONS = {"Tanakh": "תנ״ך", "Midrash": "מדרש", "Mishnah": "משנה", "Talmud": "תלמוד", "Chasidus": "חסידות"}
GROUPS = {"Targum": "תרגום", "Rishonim": "ראשונים", "Acharonim": "אחרונים", "Modern": "מודרניים"}


def label(en, he):
    """Interface text in both languages; style.css shows one of them."""
    return f'<span class="t-en">{en}</span><span class="t-he" lang="he" dir="rtl"> {he}</span>'


def numeral(n):
    """Hebrew numeral for a chapter number: 15 is טו, 119 is קיט."""
    out = "ת" * (n // 400) + ("", "ק", "ר", "ש")[n % 400 // 100]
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


class Places:
    """Finds the parts of one book that a Sefaria ref means, and names and addresses them."""

    def __init__(self, book, base, verses):
        self.book, self.base = book, base
        self.midrash = layout(book["slug"])[0] if book["numbering"] == "midrash" else None
        self.sections = {}  # names of sections -> [(numbers, (page, part))], in order
        for path, at in (layout(book["slug"])[1] if self.midrash else {v: v for v in verses}).items():
            names = ", ".join(x for x in path if isinstance(x, str))
            self.sections.setdefault(names, []).append((tuple(x for x in path if isinstance(x, int)), at))
        for section in self.sections.values():
            section.sort()

    def find(self, rest):
        """The parts meant by what follows the title in a ref. Empty if it names a whole chapter
        or page, more than LONGEST parts, or a place that does not exist."""
        match = re.fullmatch(r"(?:, (.+?))? (\d+[ab]?(?::\d+)*)(?:-(\d+[ab]?(?::\d+)*))?", rest)
        section = self.sections.get(match[1] or "") if match else None
        if not section:
            return []
        start, end = ([unit_index(x, "daf") if x[-1] in "ab" else int(x) for x in part.split(":")] for part in (match[2], match[3] or match[2]))
        if len(start) < min(2, len(section[0][0])) or (self.book["numbering"] == "daf") != (match[2].split(":")[0][-1] in "ab"):
            return []
        end = tuple(start[:len(start) - len(end)] + end)
        first = bisect_left(section, tuple(start), key=lambda s: s[0])
        last = bisect_right(section, end, key=lambda s: s[0][:len(end)])
        return [at for _, at in section[first:last]] if last - first <= LONGEST else []

    def number(self, at):
        """English and Hebrew: "3:1", "83b:7" or "Noach 3:1"."""
        n, v = at
        if not self.midrash:
            return f"{unit(n, self.book['numbering'])}:{v}", f"{he_unit(n, self.book['numbering'])}:{numeral(v)}"
        page, part = self.midrash[n], self.midrash[n]["parts"][v]
        if page["whole"]:  # the parts' own numbers are complete
            return part["en"], part["he"]
        between = page["between"] if part["en"][0].isdigit() else ", "
        return page["en"] + between + part["en"], page["he"] + between + part["he"]

    def link(self, first, last, title):
        """A link to the first part of a passage. `title` adds the book's name."""
        n, v = first
        en, he = self.number(first)
        if last != first:
            for i, text in enumerate(self.number(last)):
                old = (en, he)[i]
                same = old.rpartition(":")[0] == text.rpartition(":")[0]
                text = f"{old}–{text.rpartition(':')[2] if same else text}"
                en, he = (text, he) if i == 0 else (en, text)
        if title:
            collection = self.book["collection"]
            comma = "," if self.midrash and self.midrash[n]["named"] and not self.midrash[n]["whole"] else ""
            en = f'{self.book["title"].removeprefix(collection + " ")}{comma} {en}'
            he = f'{self.book["he_title"].removeprefix(COLLECTIONS[collection] + " ")}{comma} {he}'
        wrap = ' class="long"' if max(len(en), len(he)) > 32 else ""  # too long to keep on one line of a phone
        page, part = (self.midrash[n]["slug"], self.midrash[n]["parts"][v]["id"]) if self.midrash else (unit(n, self.book["numbering"]), v)
        return f'<a href="{self.base}{self.book["slug"]}/{page}/index.html#v{part}"{wrap}>{label(escape(en, quote=False), escape(he, quote=False))}</a>'


LONGEST = 10  # connections to longer passages are left out, as too broad to be useful


def connections():
    """Sefaria's links between books of the two sites: {title: {(page, part): (how many, html)}} for this site's books."""
    places, own = {}, {b["title"] for b in CONFIG["books"]}
    for collection in COLLECTIONS:  # so that connections are listed in the home page's order
        for config in filter(None, (CONFIG, OTHER)):
            for b in config["books"]:
                if b.get("collection", config["name"]) == collection:
                    verses = VERSES[b["title"]][1] if config is CONFIG else () if b["numbering"] == "midrash" else set(
                        load(b, {**b, "en": []}, CONFIG["allowed_licenses"])["he"])
                    places[b["title"]] = Places({**b, "collection": collection}, "../../" if config is CONFIG else config["site_url"], verses)
    rank = {title: i for i, title in enumerate(places)}
    found, used = {}, 0
    links = json.loads(CONNECTIONS.read_text())["links"]
    for pair in links:
        ends = []
        for ref in pair:
            title = title_of(ref, places)
            ends.append((title, places[title].find(ref[len(title):]) if title else []))
        if not (ends[0][1] and ends[1][1]):
            continue
        used += 1
        for (title, parts), (other, there) in (ends, ends[::-1]):
            for at in parts if title in own else ():
                if title != other or at not in there:
                    found.setdefault(title, {}).setdefault(at, set()).add((rank[other], there[0], there[-1]))
    print(f"Connections: {used} of {len(links)} links used; the rest are broad or lead nowhere")
    titles, link = list(places), cache(lambda i, first, last, named: places[titles[i]].link(first, last, named))
    pages = {}
    for title, spots in found.items():
        for at, refs in spots.items():
            groups, before = {}, None
            for i, first, last in sorted(refs):
                books = groups.setdefault(places[titles[i]].book["collection"], [])
                if i != before:
                    books.append([])
                books[-1].append(link(i, first, last, i != before))
                before = i
            pages.setdefault(title, {})[at] = len(refs), "\n".join(connection_group(name, books) for name, books in groups.items())
    return pages


def connection_group(name, books):
    """The links to one collection, with a line for each book."""
    rows = "".join(f"<li>{', '.join(b)}</li>" for b in books)
    return f'<h3>{label(name, COLLECTIONS[name])} ({sum(map(len, books))})</h3><ul role="list">{rows}</ul>'


ALIYOT = (("First", "ראשון"), ("Second", "שני"), ("Third", "שלישי"), ("Fourth", "רביעי"), ("Fifth", "חמישי"), ("Sixth", "שישי"), ("Seventh", "שביעי"))
CUSTOMS = {"ashkenazi": ("Ashkenazi", "לאשכנזים"), "sephardi": ("Sephardi", "לספרדים")}


def parshiot(book):
    """The parshiot of a book of the Torah: [(name, Hebrew name, last verse, [where each aliyah starts])]."""
    if book["section"] != "Torah":
        return []
    found = []
    for node in json.loads(schema_path(book["slug"]).read_text())["alts"]["Parasha"]["nodes"]:
        starts = [tuple(map(int, re.search(r"(\d+):(\d+)", ref).groups())) for ref in node["refs"]]
        chapter, verse = re.search(r"(?:(\d+):)?(\d+)$", node["wholeRef"]).groups()  # "6:9-11:32", or "31:1-30" within a chapter
        last = int(chapter or starts[0][0]), int(verse)
        if len(starts) != len(ALIYOT) or sorted(starts) != starts or last < starts[-1]:
            sys.exit(f"{book['title']}: unexpected aliyot in {node['title']}")
        found.append((node["title"], node["heTitle"], last, starts))
    return found


@cache
def haftarot():
    """The haftarah of every parashah: {name: {custom: [(book, first verse, last verse)]}}."""
    found = {}
    for name, customs in tomllib.loads((CODE / "haftarot.toml").read_text()).items():
        for custom, refs in customs.items():
            for ref in refs:
                title, *numbers = re.fullmatch(r"(.+) (\d+):(\d+)-(\d+):(\d+)", ref).groups()
                a, b, c, d = map(int, numbers)
                if not {(a, b), (c, d)} <= VERSES[title][1]:
                    sys.exit(f"haftarot.toml: {ref} does not exist")
                found.setdefault(name, {}).setdefault(custom, []).append((title, (a, b), (c, d)))
    return found


def span(first, last, number=str):
    """A range of verses, such as 54:1–55:5, 54:1–10 or 3:4."""
    start, end = (":".join(map(number, at)) for at in (first, last))
    return start if first == last else f"{start}–{number(last[1]) if first[0] == last[0] else end}"


def readings_in(book):
    """The parshiot, aliyot and haftarot that start in this book: {verse: [(English, Hebrew)]}."""
    found = {}
    for name, he_name, _, starts in parshiot(book):
        for i, start in enumerate(starts):
            en, he = ALIYOT[i][0] + " aliyah", ALIYOT[i][1]
            if i == 0:
                en, he = f"Parashat {escape(name, quote=False)} · {en}", f"פרשת {he_name} · {he}"
            found.setdefault(start, []).append((en, he))
    if book["section"] != "Prophets":
        return found
    he_names = {name: he_name for b in CONFIG["books"] for name, he_name, *_ in parshiot(b)}
    for name, customs in haftarot().items():
        for custom, parts in customs.items():
            for i, (title, first, _) in enumerate(parts):
                if title != book["title"]:
                    continue
                en, he = f"Haftarah of {escape(name, quote=False)}", f"הפטרת {he_names[name]}"
                if len(customs) > 1:
                    en, he = f"{en}, {CUSTOMS[custom][0]}", f"{he}, {CUSTOMS[custom][1]}"
                if i:
                    en, he = f"{en}, continued", f"{he}, המשך"
                shown = parts[i:i + 1] if i else parts  # the first part's marker gives the whole reading
                en, he = (text + " · " + ", ".join(span(a, b, number) for _, a, b in shown) for text, number in ((en, str), (he, numeral)))
                found.setdefault(first, []).append((en, he))
    return found


def parshiot_page():
    """A page of links to every parashah, aliyah and haftarah."""
    def haftarah(name):
        customs, out = haftarot()[name], []
        for custom, parts in customs.items():
            links = ", ".join(f'<a href="{VERSES[title][0]}/{first[0]}/index.html#v{first[1]}">{"" if i else title + " "}{span(first, last)}</a>'
                              for i, (title, first, last) in enumerate(parts))
            out.append((f"{CUSTOMS[custom][0]} " if len(customs) > 1 else "") + links)
        return " · ".join(out)

    out = ["<h1>Parshiot and haftarot</h1>\n<p>The weekly Torah portions, with links to the start of each of the seven aliyot and to the haftarah. "
           "Holidays, special Shabbatot and combined parshiot can have other readings.</p>"]
    for book in CONFIG["books"]:
        rows = []
        for name, he_name, last, starts in parshiot(book):
            to = [f'{book["slug"]}/{chapter}/index.html#v{verse}' for chapter, verse in starts]
            links = " ".join(f'<li><a href="{url}" aria-label="{i}, {ordinal} aliyah of {escape(name)}">{i}</a></li>'
                             for i, (url, (ordinal, _)) in enumerate(zip(to, ALIYOT), 1))
            rows.append(f'<li><h3><a href="{to[0]}">{escape(name, quote=False)} <span lang="he" dir="rtl">{he_name}</span></a> '
                        f'<span class="range">{starts[0][0]}:{starts[0][1]}–{last[0]}:{last[1]}</span></h3>\n<dl><dt>Aliyot</dt><dd><ol class="chapters" role="list">{links}</ol></dd>\n<dt>Haftarah</dt><dd>{haftarah(name)}</dd></dl></li>')
        if rows:
            out.append(f'<h2>{book["title"]} <span lang="he" dir="rtl">{book["he_title"]}</span></h2>\n<ul class="parshiot" role="list">\n' + "\n".join(rows) + "\n</ul>")
    return "\n".join(out)


def build_book(book, site, allowed, connected):
    global citing
    numbering, words = book["numbering"], {key: book.get(key, word) for key, word in WORDS[book["numbering"]].items()}
    midrash = layout(book["slug"])[0] if numbering == "midrash" else None
    citing = CITES_COMPANION or bool(midrash)

    def address(n):
        return midrash[n]["slug"] if midrash else unit(n, numbering)

    def called(n):
        """A page's name in English and Hebrew, as in the links between pages."""
        if midrash and midrash[n]["named"]:
            return midrash[n]["en"], midrash[n]["he"]
        return (words["page"] + midrash[n]["en"], words["he_page"] + midrash[n]["he"]) if midrash else (words["page"] + unit(n, numbering), words["he_page"] + he_unit(n, numbering))

    def heading(n):
        """The same after the book's title: "Genesis 3", but "Midrash Tanchuma, Noach"."""
        if midrash:
            comma = "," if midrash[n]["named"] else ""
            return f'{book["title"]}{comma} {midrash[n]["en"]}', f'{book["he_title"]}{comma} {midrash[n]["he"]}'
        return f'{book["title"]} {unit(n, numbering)}', f'{book["he_title"]} {he_unit(n, numbering)}'

    def part(n, v):
        """The id, English number and Hebrew number of one part of a page."""
        return tuple(midrash[n]["parts"][v][k] for k in ("id", "en", "he")) if midrash else (str(v), str(v), numeral(v))

    links = json.loads(links_path(book["slug"]).read_text()) if links_path(book["slug"]).exists() else []
    base = load(book, book, allowed)
    texts = [(c, load(book, c, allowed, links)) for c in book["commentaries"]]
    # The Talmud's chapter endings (hadran) and a few parts of midrash have no English; anything else must match.
    if base["he"].keys() != base["en"].keys() and not midrash and not (numbering == "daf" and base["en"].keys() < base["he"].keys()):
        sys.exit(f"{book['title']}: Hebrew and English verses differ")
    he_names = {c["name"]: hebrew_name(c, t, book) for c, t in texts}
    verses = {}
    for c, v in sorted({*base["he"], *base["en"]}):
        verses.setdefault(c, []).append(v)
    for c, t in texts:
        stray = [v for v in {*t["he"], *t["en"]} if v not in base["he"] and v not in base["en"]]
        if stray or t["unresolved"]:
            print(f"  {c['name']}: {len(stray)} places outside the book, {len(t['unresolved'])} unresolved refs {t['unresolved'][:3]}")
    readings = readings_in(book)
    if not all(v in verses.get(n, ()) for n, v in readings):
        sys.exit(f"{book['title']}: a reading starts at a verse that does not exist")
    pages, sizes = sorted(verses), []
    for at_page, n in enumerate(pages):
        before, after = pages[at_page - 1] if at_page else 0, pages[at_page + 1] if at_page + 1 < len(pages) else 0
        nav = [f'<a href="../{address(before)}/index.html" rel="prev">{label(f"← {called(before)[0]}", f"→ {called(before)[1]}")}</a>' if before else "<span></span>",
               '<a href="../index.html">' + label(f"All {words['pages'].lower()}", words["all"]) + "</a>",
               f'<a href="../{address(after)}/index.html" rel="next">{label(f"{called(after)[0]} →", f"{called(after)[1]} ←")}</a>' if after else "<span></span>"]
        top, bottom = (f'<nav aria-labelledby="nav-{i}"><span class="vh" id="nav-{i}">{label(e, h)}</span>' + " ".join(nav) + "</nav>"
                       for i, e, h in ((1, words["pages"], words["he_pages"]), (2, f"{words['pages']}, end of page", f"{words['he_pages']}, סוף העמוד")))
        out = ["<h1>" + label(f'{heading(n)[0]} <span lang="he" dir="rtl">{heading(n)[1] if midrash and midrash[n]["named"] else book["he_title"]}</span>', heading(n)[1]) + "</h1>", top, TOGGLE, '<ol class="verses" id="verses" role="list" tabindex="-1">']
        if verses[n] != list(range(1, len(verses[n]) + 1)):
            sys.exit(f"{book['title']} {unit(n, numbering)}: verses are not numbered 1, 2, 3...")  # CSS counts them
        for v in verses[n]:
            at, groups, shown, hebrew, english = (n, v), {}, 0, 0, 0
            key, number, he_number = part(n, v)
            for text, t in texts:
                html, has_he, has_en = commentator(text["name"], he_names[text["name"]], t["he"].get(at, {}), t["en"].get(at, {}), key, text.get("lang", "he"))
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
            (he,), (en,) = base["he"].get(at, {"": ""}).values(), base["en"].get(at, {"": ""}).values()
            where = hidden(label(f", {words['part'].lower()} {number}", f", {words['he_part']} {he_number}"))
            # style.css counts the parts of a page, unless they have numbers of their own such as 1:3.
            shows = "" if number == str(v) else f' data-n="{number}" data-he="{he_number}"'
            reading = "".join(f'<h2 class="reading">{label(*names)}</h2>\n' for names in readings.get(at, ()))
            out.append(f'<li id="v{key}">\n{reading}<h2><a href="#v{key}"{shows}>{hidden(label(f"{words['part']} {number}", f"{words['he_part']} {he_number}"))}</a></h2>\n' + passage(he, en, f"v{key}", where=where) + ("" if en else '\n<p class="n-en">(Not translated)</p>'))
            if blocks:
                out.append(f'<details class="commentary {only(hebrew, english)}"><summary>{label("Commentary", "מפרשים")} {count(shown, hebrew, english)}{where}</summary>\n'
                           + "\n".join(blocks) + "\n</details>")
            if at in connected:
                total, html = connected[at]
                out.append(f'<details class="connections"><summary>{label("Connections", "קישורים")} ({total}){where}</summary>\n{html}\n</details>')
            out.append("</li>")
        out += ["</ol>", bottom]
        path = DIST / book["slug"] / address(n) / "index.html"
        # Within a chapter, use a bare #v3 so the page (and the language toggle) is not reloaded.
        html = "\n".join(out).replace(f'href="../../{book["slug"]}/{address(n)}/index.html#', 'href="#')
        title = f"{heading(n)[0]} ({heading(n)[1]}) " + languages(*(sum((n, v) in base[lang] for v in verses[n]) for lang in ("he", "en")))
        here = [c["name"] for c, t in texts if any((n, v) in t[lang] for lang in ("he", "en") for v in verses[n])]
        first = (n, verses[n][0])
        lang = "en" if any(base["en"].get(first, {}).values()) else "he"
        starts = opening(next(iter(base[lang].get(first, {"": ""}).values())), lang)
        write(path, page(title, html, 2, site, "verses", f"{title}{with_commentaries(here)}." + (f" Begins: “{starts}”" if starts else "")))
        sizes.append((path.stat().st_size, n))
    title = f'{book["title"]} ({book["he_title"]}) {languages(len(base["he"]), len(base["en"]))}'
    write(DIST / book["slug"] / "index.html",
          page(title, f'<h1>{book["title"]} <span lang="he" dir="rtl">{book["he_title"]}</span></h1>\n{page_list(book, pages, verses)}', 1, site,
               about=f"{title}{with_commentaries([c['name'] for c, _ in texts])}. {len(pages)} {words['pages'].lower() if len(pages) > 1 else 'chapter'}."))
    big, chapter = max(sizes)
    print(f"{book['title']}: {len(pages)} {words['pages'].lower()}, {sum(s for s, _ in sizes) / 1e6:.1f} MB, largest is {called(chapter)[0]} at {big / 1e6:.2f} MB")
    counts = {}  # {commentary: (Hebrew name, group, comments, how many have English)}
    for c, t in texts:
        he, en = ({(at, key) for at, some in t[lang].items() if at in base["he"] or at in base["en"] for key in some} for lang in ("he", "en"))
        counts[c["name"]] = he_names[c["name"]], c["group"], len(he | en), len(en)
    return credits([(book["title"], base), *((c["name"], t) for c, t in texts)]), counts


def page_list(book, pages, verses):
    """Links to every page. A tractate's are grouped by chapter, and a page where one chapter
    ends and the next begins is listed under both, the second time at the new chapter's first passage."""
    numbering = book["numbering"]
    if numbering == "midrash":
        return midrash_list(book, layout(book["slug"])[0])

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


def midrash_list(book, pages):
    """Links to every page, and with `sections` to the chapters or sections within each."""
    def link(page, group=None, words=None):
        first = next((p for p in page["parts"].values() if group in (None, p["group"])))
        return f'<a href="{page["slug"]}/index.html{f"#v{first["id"]}" if group else ""}">{words or page["en"]}</a>'

    def both(page):
        en, he = page["short"]
        return link(page, words=en if en == he or en[0].isdigit() else f'{en} <span lang="he" dir="rtl">{he}</span>')

    if not book.get("sections"):
        out, runs = [], []
        for page in pages.values():  # runs of pages in the same section, and of the same kind
            kind = page["above"], page["short"][0][0].isdigit()
            if not runs or runs[-1][0] != kind:
                runs.append((kind, []))
            runs[-1][1].append(page)
        for i, (((en, he), numbered), some) in enumerate(runs):
            if en and (i == 0 or runs[i - 1][0][0] != (en, he)):
                out.append(f'<h2>{en} <span lang="he" dir="rtl">{he}</span></h2>')
            out.append(f'<ol class="chapters{"" if numbered else " named"}" role="list">' + "".join(f"<li>{both(p)}</li>" for p in some) + "</ol>")
        return "\n".join(out)
    out = []
    for page in pages.values():
        groups = [g for g in dict.fromkeys(p["group"] for p in page["parts"].values()) if g]
        rows = "".join(f'<li>{link(page, g, " ".join(map(str, g)))}</li>' for g in groups)
        out.append(f"<h2>{both(page)}</h2>" + (f'\n<ol class="chapters" role="list">{rows}</ol>' if rows else ""))
    return "\n".join(out)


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
                more = "" if section != "Torah" else (f'\n<ul><li><a href="{books[0][0]}parshiot.html">Parshiot and haftarot '
                                                      '<span lang="he" dir="rtl">פרשיות והפטרות</span></a></li></ul>')
                out.append(f'<details class="section"><summary><h3>{section} <span lang="he" dir="rtl">{he_section}</span></h3></summary>\n<ul>{rows}</ul>{more}\n</details>')
    return "\n".join(out)


def all_credits(used, translated, commentaries):
    """The credits page and the counts of translated passages, covering both sites. Each build records its own
    in credits.json, kept in its repo, because the other site is built without this one's texts."""
    used = {collection: list(dict.fromkeys(rows)) for collection, rows in used.items()} | {"translated": translated, "commentaries": commentaries}
    (SITE / "credits.json").write_text(json.dumps(used, ensure_ascii=False, indent=1) + "\n")
    if OTHER:
        file = SITE / CONFIG["companion"] / "credits.json"
        if file.exists():
            theirs = json.loads(file.read_text())
            translated = translated | theirs.pop("translated", {})
            commentaries = commentaries | theirs.pop("commentaries", {})
            used |= theirs
        else:
            print(f"  {file} is missing, so the credits cover only this site. Build the other one first.")
    lists = "\n".join(f'<h2>{name} <span lang="he" dir="rtl">{he_name}</span></h2>\n<ul>' + "\n".join(used[name]) + "</ul>"
                      for name, he_name in COLLECTIONS.items() if name in used)
    return ("<h1>Versions and licenses</h1>\n<p>All texts come from the Sefaria export. Footnotes were moved below each passage, "
            "and some commentaries combine more than one translation. Texts marked CC-BY-NC may not be used commercially.</p>\n"
            '<p>The Hebrew font is Taamey Frank CLM by Yoram Gnat (<a href="fonts/LICENSE.txt">GPL with font exception</a>). '
            'The list of haftarot is from <a href="https://github.com/hebcal/hebcal-leyning">Hebcal</a> (<a href="https://github.com/hebcal/hebcal-leyning/blob/main/LICENSE">BSD 2-Clause</a>).</p>\n' + lists), translated, commentaries


def translations(translated, commentaries):
    """A page showing how much of every book and commentary is in English."""
    def table(kind, unit, rows):
        out = [f'<table>\n<thead><tr><th scope="col">{kind}</th><th scope="col">{unit}</th><th scope="col">Translated</th><th scope="col">Share</th></tr></thead>\n<tbody>']
        for name, total, done in rows:
            share = "100%" if done == total else "under 1%" if 0 < done * 100 < total else f"{done * 100 // total}%"
            out.append(f'<tr><th scope="row">{name}</th><td>{total:,}</td><td>{done:,}</td><td>{share}</td></tr>')
        return "\n".join(out) + "\n</tbody>\n</table>"

    out = ["<h1>Translations</h1>\n<p>How much of each book and commentary has an English translation here. A passage is a verse, a mishnah or a paragraph, "
           "and counts as translated if it has any English. In the Talmud, only the closing lines of chapters are untranslated. "
           "Each commentary is counted over all the books of its collection.</p>"]
    for collection, he_collection in COLLECTIONS.items():
        rows = []
        for config, base in ((CONFIG, ""), (OTHER, OTHER and OTHER["site_url"])):
            for b in config["books"] if config else ():
                if b.get("collection", config["name"]) == collection and b["title"] in translated:
                    rows.append((f'<a href="{base}{b["slug"]}/index.html">{b["title"].removeprefix(collection + " ")} '
                                 f'<span lang="he" dir="rtl">{b["he_title"].removeprefix(he_collection + " ")}</span></a>', *translated[b["title"]]))
        if rows:
            out.append(f'<h2>{collection} <span lang="he" dir="rtl">{he_collection}</span></h2>\n' + table("Book", "Passages", rows))
        notes = sorted(((name, *row) for name, row in commentaries.get(collection, {}).items() if row[2]), key=lambda c: list(GROUPS).index(c[2]))
        if notes:
            out.append(f'<details class="section"><summary><h3>Commentaries on {collection} ({len(notes)})</h3></summary>\n' + table("Commentary", "Comments", [
                (f'{escape(name)} <span lang="he" dir="rtl">{escape(he_name, quote=False)}</span>', total, done) for name, he_name, _, total, done in notes]) + "\n</details>")
    return "\n".join(out)


def share_verses(verses):
    VERSES.update(verses)


def run_book(book, site, allowed, connected):
    """Build one book in a worker process and hand back its tallies."""
    unlinked.clear()  # a worker may build more than one book
    dropped.clear()
    return build_book(book, site, allowed, connected), unlinked, dropped


def main():
    config = CONFIG
    site = config["site_title"]
    shutil.rmtree(DIST, ignore_errors=True)
    used, translated, commentaries = {}, {}, {}
    for book in config["books"]:
        base = load(book, book, config["allowed_licenses"])
        VERSES[book["title"]] = book["slug"], set(base["he"]), book["numbering"]
        translated[book["title"]] = len(base["he"].keys() | base["en"].keys()), len(base["en"])
    connected = connections()
    with ProcessPoolExecutor(5, initializer=share_verses, initargs=(VERSES,)) as pool:
        jobs = [pool.submit(run_book, book, site, config["allowed_licenses"], connected.get(book["title"], {})) for book in config["books"]]
        for book, job in zip(config["books"], jobs):
            (rows, counts), plain, tags = job.result()
            collection = book.get("collection", config["name"])
            used.setdefault(collection, []).extend(rows)
            for name, (he_name, group, total, done) in counts.items():
                before = commentaries.setdefault(collection, {}).get(name, (he_name, group, 0, 0))
                commentaries[collection][name] = *before[:2], before[2] + total, before[3] + done
            unlinked.update(plain)
            dropped.update(tags)
    write(DIST / "index.html", page(site, f'<h1>{escape(site)}</h1>\n<p class="tagline">{escape(config["tagline"]).replace(chr(10), "<br><br>")}</p>\n{contents()}', 0, site))
    if any(book["section"] == "Torah" for book in config["books"]):
        write(DIST / "parshiot.html", page("Parshiot and haftarot", parshiot_page(), 0, site,
                                             about="The weekly Torah portions, with links to each aliyah and haftarah."))
    write(DIST / "about.html", page("About", (CODE / "about.html").read_text(), 0, site, about="About " + site + ": " + config["tagline"].replace("\n", " ")))
    credits_page, translated, commentaries = all_credits(used, translated, commentaries)
    write(DIST / "credits.html", page("Versions and licenses", credits_page, 0, site,
                                       about=f"The edition, translation and license of every text on {site}."))
    write(DIST / "translations.html", page("Translations", translations(translated, commentaries), 0, site,
                                            about="How much of each book and commentary has an English translation here."))
    # Browsers wait for the stylesheet before drawing a page, so a font inside it cannot arrive late.
    style = re.sub(r"fonts/(TaameyFrankCLM-(?:Medium|Bold)\.woff2)", lambda m: "data:font/woff2;base64," + base64.b64encode(
        (CODE / m[0]).read_bytes()).decode(), (CODE / "style.css").read_text())
    (DIST / "style.css").write_text(style)
    for name in ("preview.png", "icon.png"):
        shutil.copy(CODE / name, DIST)
    shutil.copytree(CODE / "fonts", DIST / "fonts")
    (DIST / ".nojekyll").touch()
    # For search engines: every page's address, one to a line.
    (DIST / "sitemap.txt").write_text("".join(address_of(path) + "\n" for path in sorted(DIST.rglob("*.html"))))
    if unlinked:
        print("  references left as plain text:", dict(unlinked))
    if dropped:
        print("  tags dropped:", dict(dropped))


if __name__ == "__main__":
    main()
