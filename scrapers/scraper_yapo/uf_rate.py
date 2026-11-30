"""Official, date-validated daily UF lookup from Chile's Servicio de Impuestos Internos."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

try:
    import requests  # type: ignore
except Exception:  # pragma: no cover - exercised when runtime dependencies are absent
    requests = None  # type: ignore


SII_UF_YEAR_URL = "https://www.sii.cl/valores_y_fechas/uf/uf{year}.htm"
SII_UF_SOURCE_NAME = "Servicio de Impuestos Internos (SII)"
_MONTHS = {
    1: "enero", 2: "febrero", 3: "marzo", 4: "abril", 5: "mayo", 6: "junio",
    7: "julio", 8: "agosto", 9: "septiembre", 10: "octubre", 11: "noviembre", 12: "diciembre",
}


class OfficialUFRetrievalError(RuntimeError):
    """Raised when the official source cannot prove a value for the requested date."""


@dataclass(frozen=True, slots=True)
class OfficialUFRate:
    value_clp: Decimal
    rate_date: date
    source_url: str
    source_name: str = SII_UF_SOURCE_NAME
    retrieved_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "uf_value_clp": str(self.value_clp),
            "uf_date": self.rate_date.isoformat(),
            "uf_source": self.source_url,
            "uf_source_name": self.source_name,
            "uf_retrieved_at": self.retrieved_at,
        }


def chile_today() -> date:
    return datetime.now(ZoneInfo("America/Santiago")).date()


def _parse_sii_amount(value: str) -> Decimal:
    raw = str(value or "").replace("\xa0", " ").strip().replace("$", "").replace(" ", "")
    if not raw:
        raise ValueError("empty")
    # SII tables use Chilean grouping (41.439,89).
    normalized = raw.replace(".", "").replace(",", ".")
    amount = Decimal(normalized)
    if not amount.is_finite() or amount <= 0 or amount > Decimal("10000000"):
        raise ValueError("out_of_range")
    return amount.quantize(Decimal("0.01"))


def _value_from_sii_table(html: str, requested_date: date) -> Decimal:
    soup = BeautifulSoup(html, "html.parser")
    wanted_month = _MONTHS[requested_date.month]
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows:
            continue
        month_label = " ".join(rows[0].stripped_strings).casefold()
        if wanted_month not in month_label:
            continue
        for row in rows[1:]:
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"])]
            for index in (0, 2, 4):
                if index + 1 >= len(cells):
                    continue
                try:
                    day_number = int(cells[index])
                except (TypeError, ValueError):
                    continue
                if day_number == requested_date.day:
                    try:
                        return _parse_sii_amount(cells[index + 1])
                    except (InvalidOperation, ValueError) as exc:
                        raise OfficialUFRetrievalError(
                            f"SII no publicó un valor UF válido para {requested_date.isoformat()}."
                        ) from exc
    raise OfficialUFRetrievalError(
        f"La tabla oficial del SII no contiene el día {requested_date.isoformat()}."
    )


def fetch_official_uf_rate(
    target_date: date | None = None,
    *,
    timeout_seconds: int = 15,
    http_get: Any = None,
) -> OfficialUFRate:
    """Fetch the exact daily UF row from SII; never silently reuse a stale rate."""
    requested = target_date or chile_today()
    if requested > chile_today():
        raise OfficialUFRetrievalError("No se acepta una fecha UF futura respecto de America/Santiago.")
    getter = http_get or (requests.get if requests is not None else None)
    if getter is None:
        raise OfficialUFRetrievalError("requests no está instalado para consultar el SII.")
    source_url = SII_UF_YEAR_URL.format(year=requested.year)
    try:
        response = getter(
            source_url,
            timeout=timeout_seconds,
            headers={"User-Agent": "PROCASA Yapo scraper UF lookup/1.0", "Accept": "text/html"},
        )
    except Exception as exc:
        raise OfficialUFRetrievalError(f"No se pudo consultar la tabla UF del SII ({type(exc).__name__}).") from None
    status = int(getattr(response, "status_code", 0) or 0)
    if status != 200:
        raise OfficialUFRetrievalError(f"La tabla UF del SII respondió HTTP {status}.")
    value = _value_from_sii_table(str(getattr(response, "text", "") or ""), requested)
    return OfficialUFRate(
        value_clp=value,
        rate_date=requested,
        source_url=source_url,
        retrieved_at=datetime.now(timezone.utc).isoformat(),
    )


def refresh_config_uf(config: Any, target_date: date | None = None) -> OfficialUFRate:
    """Update in-memory scraper config after a valid exact-date SII lookup."""
    rate = fetch_official_uf_rate(target_date)
    config.uf_valor_clp = float(rate.value_clp)
    config.uf_fecha = rate.rate_date.isoformat()
    config.uf_source = rate.source_url
    config.uf_retrieved_at = rate.retrieved_at
    config.uf_refresh_attempt_date = (target_date or chile_today()).isoformat()
    config.uf_refresh_status = "SII_OFFICIAL"
    config.uf_refresh_error = ""
    return rate
