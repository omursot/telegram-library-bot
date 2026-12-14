"""Test the library without Telegram:
  python -m app.cli ingest data/sources/book.pdf --title "نام کتاب" --author "نویسنده"
  python -m app.cli ingest-url https://example.com/article
  python -m app.cli sources
  python -m app.cli ask "سؤالت چیست؟"
"""
import argparse

from .answer import answer_question, compose_answer_text
from .ingest import ingest_file, ingest_url
from .store import list_sources, delete_source

def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ingest"); a.add_argument("path"); a.add_argument("--title", default=""); a.add_argument("--author", default="")
    b = sub.add_parser("ingest-url"); b.add_argument("url"); b.add_argument("--author", default="")
    sub.add_parser("sources")
    d = sub.add_parser("delete"); d.add_argument("source_id")
    q = sub.add_parser("ask"); q.add_argument("question")
    args = p.parse_args()
    if args.cmd == "ingest":
        sid, n = ingest_file(args.path, args.title, args.author); print(f"OK source={sid} chunks={n}")
    elif args.cmd == "ingest-url":
        sid, n = ingest_url(args.url, args.author); print(f"OK source={sid} chunks={n}")
    elif args.cmd == "sources":
        for s in list_sources():
            print(f"{s['source_id']} | {s['title']} | {s['author'] or '-'} | {s['source_type']} | chunks={s['n']}")
    elif args.cmd == "delete":
        print("deleted" if delete_source(args.source_id) else "not found")
    elif args.cmd == "ask":
        result = answer_question(args.question); print(compose_answer_text(args.question, result)); print(f"\n-- hits: {len(result['hits'])}")

if __name__ == "__main__":
    main()
