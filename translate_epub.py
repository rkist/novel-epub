#!/usr/bin/env python3
"""Translate an existing EPUB (a book you already have as a file) to another
language and rebuild a Kindle-friendly EPUB with a table of contents.

Reuses the translation and EPUB-building code from scrape_translate_epub.py,
so the output matches the novels produced by the scraper.

Usage:
    python translate_epub.py --input book.epub --slug my-book \
        --title "Meu Livro" [--author "Autor"] \
        [--source-lang en] [--target-lang pt] [--delay 1.0] \
        [--step extract|translate|epub|status|all]

Data lives under novels/<slug>/{chapters,translated,checkpoint.json};
safe to interrupt and re-run (chapters already translated are skipped).
"""
import argparse
import html
import json
import re
import time
from pathlib import Path

import requests
import ebooklib
from bs4 import BeautifulSoup
from deep_translator import GoogleTranslator
from ebooklib import epub

import scrape_translate_epub as core


class GtxTranslator:
    """Google Translate web endpoint (same idea as deep_translator's
    GoogleTranslator, but the translate.googleapis.com/gtx endpoint is less
    likely to answer TooManyRequests when deep_translator gets throttled)."""

    URL = "https://translate.googleapis.com/translate_a/single"

    def __init__(self, source: str, target: str, timeout: int = 30):
        self.source, self.target, self.timeout = source, target, timeout
        self.session = requests.Session()

    def translate(self, text: str) -> str:
        r = self.session.get(
            self.URL,
            params={"client": "gtx", "sl": self.source, "tl": self.target, "dt": "t", "q": text},
            timeout=self.timeout,
        )
        r.raise_for_status()
        data = r.json()
        return "".join(seg[0] for seg in data[0] if seg and seg[0])

    def __getattr__(self, name):  # parity with deep_translator interface
        raise AttributeError(name)


def extract_epub(input_path: str, slug: str) -> int:
    """Split an EPUB into chapter JSONs under novels/<slug>/chapters/."""
    book = epub.read_epub(input_path)
    core.chapters_dir(slug).mkdir(parents=True, exist_ok=True)

    # documents in spine order (fall back to all documents if spine is empty)
    ids = [item[0] for item in book.spine] if book.spine else []
    docs = []
    for idref in ids:
        item = book.get_item_with_id(idref)
        if item is not None and item.get_type() == ebooklib.ITEM_DOCUMENT:
            docs.append(item)
    if not docs:
        docs = list(book.get_items_of_type(ebooklib.ITEM_DOCUMENT))

    skipped = 0
    chapter_num = 0
    for item in docs:
        name = item.get_name().lower()
        if "nav" in name or "toc" in name or "titlepage" in name or "cover" in name:
            skipped += 1
            continue
        soup = BeautifulSoup(item.get_content(), "lxml")
        for tag in soup(["script", "style"]):
            tag.decompose()

        # chapter title = first heading, if any
        title = ""
        heading = soup.find(["h1", "h2", "h3"])
        if heading:
            title = " ".join(heading.get_text(" ", strip=True).split())
            heading.decompose()

        blocks = []
        for el in soup.find_all(["p", "div", "blockquote"]):
            txt = " ".join(el.get_text(" ", strip=True).split())
            if txt:
                blocks.append(txt)
        # drop nested duplicates (div wrapping p's) and tiny fragments
        seen = set()
        paras = []
        for b in blocks:
            if b in seen:
                continue
            seen.add(b)
            if len(b) < 2:
                continue
            paras.append(b)

        text = "\n\n".join(paras).strip()
        if len(text) < 200:  # cover page / nav / empty doc
            skipped += 1
            continue

        chapter_num += 1
        data = {"chapter_num": chapter_num, "title": title or f"Chapter {chapter_num}", "text": text}
        (core.chapters_dir(slug) / f"{chapter_num:04d}.json").write_text(
            json.dumps(data, ensure_ascii=False)
        )

    meta = {"title": book.get_metadata("DC", "title")[0][0] if book.get_metadata("DC", "title") else "",
            "author": book.get_metadata("DC", "creator")[0][0] if book.get_metadata("DC", "creator") else ""}
    print(f"extracted {chapter_num} chapters (skipped {skipped} docs)")
    print(f"book metadata: title={meta['title']!r} author={meta['author']!r}")
    return chapter_num


def count_chapters(slug: str) -> int:
    files = sorted(core.chapters_dir(slug).glob("*.json"))
    return int(files[-1].stem) if files else 0


def _translate_with_retry(translator, text: str) -> str:
    for attempt in range(4):
        try:
            out = translator.translate(text)
            if out:
                return out
        except Exception as e:
            print(f" [translate retry {attempt + 1}: {e}]", flush=True)
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"translation failed for {len(text)} chars")


MAX_CHUNK_CHARS = 4000


def translate_text_batched(text: str, translator) -> str:
    """Batch paragraphs (joined by blank lines) into ~4k-char requests instead of
    one request per paragraph; falls back to per-paragraph when the blank-line
    count of the result doesn't match the input."""
    paras = text.split("\n\n")
    out = []
    buf, buf_len = [], 0

    def flush():
        nonlocal buf, buf_len
        if not buf:
            return
        res = _translate_with_retry(translator, "\n\n".join(buf))
        parts = res.split("\n\n")
        if len(parts) == len(buf):
            out.extend(p.strip() for p in parts)
        else:
            for p in buf:
                out.append(_translate_with_retry(translator, p).strip())
        buf, buf_len = [], 0

    for p in paras:
        if len(p) > MAX_CHUNK_CHARS:
            flush()
            out.append(core.translate_text(p, translator).strip())
            continue
        if buf_len + len(p) + 2 > MAX_CHUNK_CHARS:
            flush()
        buf.append(p)
        buf_len += len(p) + 2
    flush()
    return "\n\n".join(out)


def translate_all_chapters(slug: str, source_lang: str, target_lang: str, delay: float):
    total = count_chapters(slug)
    core.translated_dir(slug).mkdir(parents=True, exist_ok=True)
    translator = GtxTranslator(source=source_lang, target=target_lang)
    done = 0
    start_time = time.time()
    for ch in range(1, total + 1):
        src = core.chapters_dir(slug) / f"{ch:04d}.json"
        dst = core.translated_dir(slug) / f"{ch:04d}.json"
        if not src.exists():
            continue
        if dst.exists():
            done += 1
            continue
        data = json.loads(src.read_text())
        title = core.translate_title(data["title"], translator)
        text = translate_text_batched(data["text"], translator)
        # escape XML-sensitive chars so build_epub can wrap paragraphs in <p>
        text = "\n\n".join(html.escape(p, quote=False) for p in text.split("\n\n"))
        out = {"chapter_num": ch, "title_original": data["title"], "title": title, "text": text}
        dst.write_text(json.dumps(out, ensure_ascii=False))
        done += 1
        print(core.progress_line(ch, total, start_time, "translate"), flush=True)
        if delay:
            time.sleep(delay)
    print(f"translated {done}/{total} chapters")


def status(slug: str):
    total = count_chapters(slug)
    translated = len(list(core.translated_dir(slug).glob("*.json"))) if core.translated_dir(slug).exists() else 0
    print(f"chapters: {total}  translated: {translated}  missing: {total - translated}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--input", help="path to the EPUB file to translate")
    p.add_argument("--slug", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--author", default="Unknown")
    p.add_argument("--source-lang", default="en")
    p.add_argument("--target-lang", default="pt")
    p.add_argument("--delay", type=float, default=1.0)
    p.add_argument("--step", choices=["extract", "translate", "epub", "status", "all"], default="all")
    a = p.parse_args()

    if a.step in ("extract", "all"):
        if not a.input:
            p.error("--input EPUB is required for extract/all")
        extract_epub(a.input, a.slug)
    if a.step in ("translate", "all"):
        translate_all_chapters(a.slug, a.source_lang, a.target_lang, a.delay)
    if a.step in ("epub", "all"):
        core.build_epub(a.slug, 1, count_chapters(a.slug), a.title, a.author, a.target_lang)
    if a.step == "status":
        status(a.slug)


if __name__ == "__main__":
    main()
