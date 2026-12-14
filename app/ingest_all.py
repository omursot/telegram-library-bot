"""Batch-ingest every source dropped into data/sources/incoming/ and report.

Usage:
  python -m app.ingest_all              # ingest all files in incoming/
  python -m app.ingest_all --report     # only print the library report

Optional per-file metadata: put a file `sources.json` in incoming/ like:
  {"book.pdf": {"title": "نام کتاب", "author": "نویسنده", "page_offset": 0}}
page_offset is stored in the manifest for reference (printed page = PDF page + offset).
"""
import argparse
import json
import os
import sys

from .ingest import ingest_file
from .store import list_sources, all_chunks

INCOMING = os.path.join(os.path.dirname(__file__), "..", "data", "sources", "incoming")
SUPPORTED = (".pdf", ".docx", ".txt", ".md", ".markdown")

def load_manifest() -> dict:
    path = os.path.join(INCOMING, "sources.json")
    if os.path.exists(path):
        try:
            return json.load(open(path, encoding="utf-8"))
        except Exception as e:
            print(f"WARN: sources.json خوانده نشد: {e}")
    return {}

def ingest_all() -> list[dict]:
    os.makedirs(INCOMING, exist_ok=True)
    manifest = load_manifest()
    results = []
    files = sorted(f for f in os.listdir(INCOMING) if f.lower().endswith(SUPPORTED))
    if not files:
        print("هیچ فایلی در data/sources/incoming نیست.")
        return results
    for name in files:
        meta = manifest.get(name, {})
        path = os.path.join(INCOMING, name)
        try:
            sid, n = ingest_file(path, title=meta.get("title", ""), author=meta.get("author", ""))
            print(f"OK   {name} -> source={sid} chunks={n}")
            results.append({"file": name, "ok": True, "source_id": sid, "chunks": n})
        except Exception as e:
            print(f"FAIL {name}: {e}")
            results.append({"file": name, "ok": False, "error": str(e)})
    return results

def report():
    rows = list_sources()
    chunks = all_chunks()
    print(f"\n=== گزارش کتابخانه: {len(rows)} منبع، {len(chunks)} بخش ===")
    for r in rows:
        print(f"- {r['title']}" + (f" — {r['author']}" if r['author'] else "") +
              f" | {r['source_type']} | بخش‌ها: {r['n']} | id={r['source_id']}")
    if chunks:
        pages = [c.page for c in chunks if c.page]
        print(f"بخش‌های دارای شماره صفحه: {len(pages)}/{len(chunks)}")
        avg = sum(len(c.text) for c in chunks) / len(chunks)
        print(f"میانگین طول هر بخش: {avg:.0f} نویسه")

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--report", action="store_true")
    args = p.parse_args()
    if not args.report:
        results = ingest_all()
        failed = [r for r in results if not r["ok"]]
        if failed:
            print(f"\n{len(failed)} فایل ناموفق بود؛ برای PDF اسکن‌شده به OCR نیاز است.")
    report()

if __name__ == "__main__":
    main()
