# Torah.txt

Jewish texts, plain and simple: <https://torahdottxt.org/>

A static site of the Tanakh and classic midrash with commentaries, in plain HTML and CSS with no JavaScript. Each verse or section has its commentaries nested under it in `<details>` elements, and a list of connections: Sefaria's links between the books of both sites, except those of type "related", which are only loosely thematic.

The Mishnah, Talmud and Chasidus are a second site, [talmudDotTxt](https://github.com/rneiss/talmudDotTxt), to leave room for both to grow under GitHub Pages' size limit. It has only its own settings and books, and uses the scripts and styles here.

## Building

Needs Python 3.12 or later and nothing else. Clone both repositories side by side, since each home page lists the other's books.

```bash
python3 fetch.py    # download the texts into cache/ (several minutes the first time)
python3 build.py    # write the site to dist/
```

To make links between the two sites open your own copies, use `python3 build.py --local`.

`python3 fetch.py --refresh` downloads everything again. Pushing to `main` builds and publishes the site with the latest texts from the export, and so does a scheduled run on the 3rd of each month, which also commits the date to `last-updated.txt`. Each build also records the versions and licenses it used in `credits.json`, which the other site reads for its credits page. It also lists every page in `sitemap.txt` for search engines.

## Changing things

- `config.toml`: title, tagline, allowed licenses and the list of books
- `books/*.toml`: the commentaries for each book and the exact version of each text (fields are explained in `books/genesis.toml`)
  - A book of midrash or Chasidus has `numbering = "midrash"` and gets a page for each chapter or named section. `divisions = "Parasha"` makes a page for each parashah instead, `split` names sections whose own sections should be pages, `batch` puts several short chapters on a page, `sections = true` lists the parts of each page on the book's own page, and `page`, `pages`, `he_pages` and so on change what pages are called.
- `about.html`: the About page
- `haftarot.toml`: the haftarah of each parashah, from [Hebcal](https://github.com/hebcal/hebcal-leyning). The parshiot and aliyot come from Sefaria's data on the books of the Torah.
- `style.css`: all styling, including the Hebrew/English switch
- `fonts/`: the Hebrew font, Taamey Frank CLM, with its license

## Texts and licenses

The texts come from the [Sefaria export](https://github.com/Sefaria/Sefaria-Export) and are not stored in this repository. Each has its own license, listed on the site under [Versions and licenses](https://torahdottxt.org/credits.html). Some do not allow commercial use. The build stops if a text's license is not on the allowed list.

## License

The code in this repository is under the [MIT License](LICENSE), copyright (c) 2026 Russel Neiss. That license does not cover:

- the texts, as explained above
- `fonts/`: Taamey Frank CLM, by Yoram Gnat, under the [GNU GPL version 2 with a font exception](fonts/LICENSE.txt)
- `haftarot.toml`: from Hebcal, under the BSD 2-Clause license at the top of the file
- `about.html`: all rights reserved
