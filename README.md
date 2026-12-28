# Torah.txt

Jewish texts, plain and simple: <https://rneiss.github.io/torahDotTxt/>

A static site of the Torah with its commentaries, in plain HTML and CSS with no JavaScript. Each verse has its commentaries nested under it in `<details>` elements.

## Building

Needs Python 3.11 or later and nothing else.

```bash
python3 fetch.py    # download the texts into cache/ (several minutes the first time)
python3 build.py    # write the site to dist/
```

`python3 fetch.py --refresh` downloads everything again. Pushing to `main` builds and publishes the site with the latest texts from the export, and so does a scheduled run on the 3rd of each month, which also commits the date to `last-updated.txt`.

## Changing things

- `config.toml`: title, tagline, allowed licenses and the list of books
- `books/*.toml`: the commentaries for each book and the exact version of each text (fields are explained in `books/genesis.toml`)
- `about.html`: the About page
- `style.css`: all styling, including the Hebrew/English switch

## Texts and licenses

The texts come from the [Sefaria export](https://github.com/Sefaria/Sefaria-Export) and are not stored in this repository. Each has its own license, listed on the site under [Versions and licenses](https://rneiss.github.io/torahDotTxt/credits.html). Some do not allow commercial use. The build stops if a text's license is not on the allowed list.
