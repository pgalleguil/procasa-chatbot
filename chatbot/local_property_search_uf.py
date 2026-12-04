"""SII official UF rate for the local property search only.

Uses the existing shared UF date validator/conversion conventions, with the
SII's published daily table as the authoritative source. A same-day cached SII
quote is the only offline fallback; yesterday's rate is never called current.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
import math
from pathlib import Path
import sqlite3
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from chatbot.uf_service import validar_uf_vigente as _shared_validate_uf
except ZoneInfoNotFoundError:
    # Some Windows Python installs omit the IANA tz database. Keep this local
    # tool usable with Windows' configured Chile timezone and same-day checks.
    _shared_validate_uf = None
SII_UF_URL = "https://www.sii.cl/valores_y_fechas/uf/uf{year}.htm"


def _chile_today() -> date:
    try:
        return datetime.now(ZoneInfo("America/Santiago")).date()
    except ZoneInfoNotFoundError:
        return datetime.now().astimezone().date()


def _quote_is_current(rate: float, rate_date: str, expected: date) -> bool:
    if not math.isfinite(rate) or rate <= 0 or rate_date != expected.isoformat():
        return False
    if _shared_validate_uf is None:
        return True
    valid, _ = _shared_validate_uf({"valor": rate, "fecha": rate_date, "fuente": "SII"}, expected)
    return valid


class _TableRows(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        if tag == "tr":
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._cell = []

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if tag in {"td", "th"} and self._row is not None and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None
            self._cell = None


def parse_sii_uf_page(html: str, on_date: date) -> dict | None:
    """Extract the UF for one exact date from SII's annual day/month table."""
    if not isinstance(html, str) or not html:
        return None
    parser = _TableRows()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return None
    wanted_column = None
    aliases = {
        "ENE": 1, "ENERO": 1, "FEB": 2, "FEBRERO": 2, "MAR": 3, "MARZO": 3,
        "ABR": 4, "ABRIL": 4, "MAY": 5, "MAYO": 5, "JUN": 6, "JUNIO": 6,
        "JUL": 7, "JULIO": 7, "AGO": 8, "AGOSTO": 8, "SEP": 9, "SEPTIEMBRE": 9,
        "OCT": 10, "OCTUBRE": 10, "NOV": 11, "NOVIEMBRE": 11,
        "DIC": 12, "DICIEMBRE": 12,
    }
    for row in parser.rows:
        names = [item.strip().upper().replace("É", "E") for item in row]
        if names and names[0] in {"DIA", "DÍA"}:
            mapping = {aliases[name]: index for index, name in enumerate(names) if name in aliases}
            if len(mapping) == 12:
                wanted_column = mapping.get(on_date.month)
                break
    if wanted_column is None:
        return None
    for row in parser.rows:
        if len(row) <= wanted_column or row[0].strip() != str(on_date.day):
            continue
        raw = row[wanted_column].strip()
        if not raw:
            continue
        normalized = raw.replace(".", "").replace(",", ".")
        try:
            rate = Decimal(normalized)
        except InvalidOperation:
            continue
        if rate.is_finite() and rate > 0:
            return {"rate": float(rate), "date": on_date.isoformat(), "source": "SII",
                    "source_url": SII_UF_URL.format(year=on_date.year)}
    return None


def fetch_sii_uf(on_date: date | None = None, *, timeout: float = 8.0) -> dict | None:
    on_date = on_date or _chile_today()
    url = SII_UF_URL.format(year=on_date.year)
    request = Request(url, headers={"User-Agent": "PROCASA-LocalPropertySearch/1.0", "Accept": "text/html"})
    try:
        with urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                return None
            html = response.read(5_000_000).decode(response.headers.get_content_charset() or "utf-8", errors="replace")
    except Exception:
        return None
    quote = parse_sii_uf_page(html, on_date)
    if not quote:
        return None
    return quote if _quote_is_current(quote["rate"], quote["date"], on_date) else None


def load_or_refresh_sii_uf(history_db: str | Path, *, on_date: date | None = None,
                           fetcher=fetch_sii_uf) -> dict | None:
    """Refresh the local dated quote once and use only a same-day cache on error."""
    on_date = on_date or _chile_today()
    path = Path(history_db)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path, timeout=20) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS local_uf_rates (
            effective_date TEXT PRIMARY KEY, rate REAL NOT NULL, source TEXT NOT NULL,
            source_url TEXT NOT NULL, fetched_at TEXT NOT NULL)""")
        quote = fetcher(on_date)
        if quote and quote.get("date") == on_date.isoformat() and quote.get("source") == "SII":
            try:
                rate = float(quote["rate"])
            except (KeyError, TypeError, ValueError):
                rate = 0
            if _quote_is_current(rate, str(quote.get("date") or ""), on_date):
                db.execute("INSERT OR REPLACE INTO local_uf_rates VALUES(?,?,?,?,?)",
                           (quote["date"], rate, "SII", quote.get("source_url", ""),
                            datetime.now(timezone.utc).isoformat()))
                db.commit()
        row = db.execute("SELECT effective_date,rate,source,source_url,fetched_at FROM local_uf_rates WHERE effective_date=?",
                         (on_date.isoformat(),)).fetchone()
    if not row:
        return None
    return {"rate": row[1], "date": row[0], "source": row[2], "source_url": row[3],
            "fetched_at": row[4]}
