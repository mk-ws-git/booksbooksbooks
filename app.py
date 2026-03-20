from __future__ import annotations

import os
import re
import time
import requests

from datetime import datetime
from dataclasses import dataclass
from typing import Optional, List, Dict, Any

from flask import Flask, render_template, request, redirect, url_for, abort, flash
from sqlalchemy.exc import IntegrityError

from data_models import db, Author, Book

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "book-alchemy-dev-key")

# ----------------------------
# Configuration
# ----------------------------
basedir = os.path.abspath(os.path.dirname(__file__))
app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{os.path.join(basedir, 'data/library.sqlite')}"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

USER_AGENT = "Book App/0.1 (contact: maryksprague@gmail.com)"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT})

# Open Library endpoints
SEARCH_URL = "https://openlibrary.org/search.json"
COVER_BY_ISBN = "https://covers.openlibrary.org/b/isbn/{isbn}-{size}.jpg?default=false"
COVER_BY_COVERID = "https://covers.openlibrary.org/b/id/{cover_id}-{size}.jpg?default=false"
REQUEST_DELAY_S = 0.12

# Connect Flask and SQLAlchemy
db.init_app(app)

# ----------------------------
# Cache
# ----------------------------
OL_CACHE: Dict[str, dict] = {}
OL_CACHE_TTL_S = 60 * 60  # 1 hour
OL_CACHE_TIME: Dict[str, float] = {}

DESC_CACHE: Dict[str, str] = {}
DESC_CACHE_TTL_S = 60 * 60  # 1 hour
DESC_CACHE_TIME: Dict[str, float] = {}


# ----------------------------
# Data model for Open Library enrichment
# ----------------------------
@dataclass
class BookCard:
    title: str
    author: str
    first_publish_year: Optional[int]
    publishers: List[str]
    isbn13: Optional[str]
    openlibrary_url: Optional[str]
    cover_url: Optional[str]


# ----------------------------
# Helpers
# ----------------------------
def get_cached(key: str) -> Optional[dict]:
    t = OL_CACHE_TIME.get(key)
    if t and (time.time() - t) < OL_CACHE_TTL_S:
        return OL_CACHE.get(key)
    return None


def set_cached(key: str, value: dict) -> None:
    OL_CACHE[key] = value
    OL_CACHE_TIME[key] = time.time()


def parse_date(date_str: str):
    if not date_str:
        return None
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return None


def dashed_isbn13(isbn13: str) -> str:
    digits = "".join(ch for ch in isbn13 if ch.isdigit())
    if len(digits) != 13:
        return isbn13
    return f"{digits[0:3]}-{digits[3]}-{digits[4:7]}-{digits[7:12]}-{digits[12]}"


def polite_get(url: str, params: Optional[dict] = None, timeout: int = 15) -> requests.Response:
    time.sleep(REQUEST_DELAY_S)
    return SESSION.get(url, params=params, timeout=timeout)


def pick_best_doc(docs: List[Dict[str, Any]], author_hint: Optional[str]) -> Optional[Dict[str, Any]]:
    if not docs:
        return None
    if not author_hint:
        return docs[0]

    hint = author_hint.lower().strip()
    for doc in docs:
        authors = " ".join(doc.get("author_name", [])).lower()
        if hint and hint in authors:
            return doc

    return docs[0]


def build_cover_url(doc: Dict[str, Any], size: str = "M") -> Optional[str]:
    cover_id = doc.get("cover_i")
    if cover_id:
        return COVER_BY_COVERID.format(cover_id=cover_id, size=size)

    isbns = doc.get("isbn", []) or []
    isbn13 = next((i for i in isbns if len("".join(ch for ch in i if ch.isdigit())) == 13), None)
    if isbn13:
        return COVER_BY_ISBN.format(isbn=isbn13, size=size)

    return None


def fetch_book_card(title: str, author: Optional[str] = None, size: str = "M") -> Optional[BookCard]:
    q = title if not author else f'title:"{title}" author:"{author}"'
    resp = polite_get(SEARCH_URL, params={"q": q, "limit": 10})
    resp.raise_for_status()
    data = resp.json()

    doc = pick_best_doc(data.get("docs", []), author_hint=author)
    if not doc:
        return None

    found_title = doc.get("title") or title
    found_author = ", ".join(doc.get("author_name", [])) or (author or "Unknown")
    first_year = doc.get("first_publish_year")
    publishers = (doc.get("publisher") or [])[:3]

    isbns = doc.get("isbn", []) or []
    isbn13 = next((i for i in isbns if len("".join(ch for ch in i if ch.isdigit())) == 13), None)

    work_key = doc.get("key")
    ol_url = None
    if isinstance(work_key, str) and work_key.startswith("/works/"):
        ol_url = f"https://openlibrary.org{work_key}"
    elif isbn13:
        ol_url = f"https://openlibrary.org/isbn/{isbn13}"

    cover_url = build_cover_url(doc, size=size)

    return BookCard(
        title=found_title,
        author=found_author,
        first_publish_year=first_year,
        publishers=publishers,
        isbn13=isbn13,
        openlibrary_url=ol_url,
        cover_url=cover_url,
    )


def _trim_75_words(text: str, max_words: int = 75) -> str:
    if not text:
        return ""
    words = re.findall(r"\S+", text.strip())
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words]) + "…"


def fetch_openlibrary_description(ol_url: Optional[str]) -> str:
    if not ol_url:
        return ""

    key = ol_url.strip()
    t = DESC_CACHE_TIME.get(key)
    if t and (time.time() - t) < DESC_CACHE_TTL_S:
        return DESC_CACHE.get(key, "")

    desc = ""
    try:
        url = key + ".json" if not key.endswith(".json") else key
        r = SESSION.get(url, timeout=15)
        r.raise_for_status()
        data = r.json()
        d = data.get("description")

        if isinstance(d, str):
            desc = d
        elif isinstance(d, dict):
            desc = d.get("value", "") or ""
    except Exception:
        desc = ""

    desc = _trim_75_words(desc, 75)
    DESC_CACHE[key] = desc
    DESC_CACHE_TIME[key] = time.time()
    return desc


# ----------------------------
# Routes
# ----------------------------
@app.route("/add_author", methods=["GET", "POST"])
def add_author():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        birth_date = parse_date(request.form.get("birth_date", "").strip())
        date_of_death = parse_date(request.form.get("date_of_death", "").strip())

        if not name:
            flash("Author name is required.", "error")
        elif Author.query.filter(db.func.lower(Author.name) == name.lower()).first():
            flash(f"An author named '{name}' already exists.", "error")
        else:
            author = Author(name=name, birth_date=birth_date, date_of_death=date_of_death)
            db.session.add(author)
            db.session.commit()
            flash(f"Author '{name}' added successfully.", "success")

    return render_template("add_author.html")


@app.route("/add_book", methods=["GET", "POST"])
def add_book():
    authors = Author.query.order_by(Author.name.asc()).all()

    if request.method == "POST":
        isbn = request.form.get("isbn", "").strip()
        isbn = "".join(ch for ch in isbn if ch.isdigit() or ch.upper() == "X")

        title = request.form.get("title", "").strip()
        publication_year_raw = request.form.get("publication_year", "").strip()
        author_id_raw = request.form.get("author_id", "").strip()

        publication_year = None
        year_error = False
        if publication_year_raw:
            if publication_year_raw.isdigit():
                publication_year = int(publication_year_raw)
            else:
                flash("Publication year must be a number.", "error")
                year_error = True

        if not year_error:
            if not isbn or not title or not author_id_raw:
                flash("ISBN, title, and author are required.", "error")
            else:
                existing = Book.query.filter_by(isbn=isbn).first()
                if existing:
                    flash(f"A book with ISBN {isbn} already exists.", "error")
                else:
                    book = Book(
                        isbn=isbn,
                        title=title,
                        publication_year=publication_year,
                        author_id=int(author_id_raw),
                    )
                    db.session.add(book)

                    try:
                        db.session.commit()
                        flash(f"Book '{title}' added successfully.", "success")
                    except IntegrityError:
                        db.session.rollback()
                        flash(f"A book with ISBN {isbn} already exists.", "error")

        authors = Author.query.order_by(Author.name.asc()).all()

    return render_template("add_book.html", authors=authors)


@app.route("/book/<int:book_id>/delete", methods=["POST"])
def delete_book(book_id):
    book = db.session.get(Book, book_id)
    if not book:
        return redirect(url_for("home"))

    title = book.title
    db.session.delete(book)
    db.session.commit()
    flash(f"“{title}” has been deleted from your library.", "success")

    return redirect(url_for("home"))


@app.route("/")
def home():
    sort = request.args.get("sort", "title")
    q = request.args.get("q", "").strip()

    query = Book.query
    if q:
        like = f"%{q}%"
        query = query.join(Author).filter(
            db.or_(
                Book.title.ilike(like),
                Book.isbn.ilike(like),
                Author.name.ilike(like),
            )
        )

    if sort == "author":
        books = query.join(Author).order_by(Author.name.asc(), Book.title.asc()).all()
    else:
        books = query.order_by(Book.title.asc()).all()

    no_results = bool(q) and len(books) == 0

    # Counts for CRUD-updating line (true DB totals)
    book_count = Book.query.count()
    author_count = Author.query.count()

    enriched = []
    for b in books:
        author_name = b.author.name if b.author else None

        cache_key = f"{b.title}|{author_name or ''}"
        cached = get_cached(cache_key)

        if cached is None:
            try:
                card = fetch_book_card(title=b.title, author=author_name, size="M")
            except Exception:
                card = None

            cached = {
                "cover_url": card.cover_url if card else None,
                "ol_url": card.openlibrary_url if card else None,
                "publishers": card.publishers if card else [],
                "first_publish_year": card.first_publish_year if card else None,
                "isbn13": dashed_isbn13(card.isbn13) if (card and card.isbn13) else None,
            }
            set_cached(cache_key, cached)

        enriched.append(
            {
                "id": b.id,
                "author_id": b.author.id if b.author else None,
                "isbn": b.isbn,
                "title": b.title,
                "publication_year": b.publication_year,
                "author_name": author_name,
                "cover_url": cached.get("cover_url"),
                "ol_url": cached.get("ol_url"),
                "publishers": cached.get("publishers", []),
                "first_publish_year": cached.get("first_publish_year"),
                "isbn13": cached.get("isbn13"),
            }
        )

    return render_template(
        "home.html",
        books=enriched,
        sort=sort,
        q=q,
        no_results=no_results,
        book_count=book_count,
        author_count=author_count,
    )


@app.route("/book/<int:book_id>/lightbox")
def book_lightbox(book_id):
    book = db.session.get(Book, book_id)
    if not book:
        abort(404)

    author_name = book.author.name if book.author else None

    try:
        card = fetch_book_card(title=book.title, author=author_name, size="M")
    except Exception:
        card = None

    summary = fetch_openlibrary_description(card.openlibrary_url) if card and card.openlibrary_url else ""

    b = {
        "title": book.title,
        "isbn": book.isbn,
        "isbn13": dashed_isbn13(card.isbn13) if card and card.isbn13 else None,
        "publication_year": book.publication_year,
        "first_publish_year": card.first_publish_year if card else None,
        "publishers": card.publishers if card else [],
        "author_name": author_name or "Unknown",
        "cover_url": card.cover_url if card else None,
        "ol_url": card.openlibrary_url if card else None,
        "summary": summary,
    }

    return render_template("book_lightbox.html", b=b)


if __name__ == "__main__":
    with app.app_context():
        db.create_all()
        print("Tables created.")

    app.run(host="0.0.0.0", port=5002, debug=True)
