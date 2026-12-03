from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from scrapers.scraper_yapo import uf_rate


def _sii_page(day: int, month: str = "enero") -> str:
    return f"""
    <table>
      <tr><th colspan="6">{month}</th></tr>
      <tr><td>{day}</td><td>$ 41.234,56</td><td>2</td><td>$ 41.250,00</td><td>3</td><td>$ 41.260,00</td></tr>
    </table>
    """


def test_fetch_official_uf_rate_uses_exact_sii_date_and_parses_chilean_amount():
    requested = uf_rate.chile_today()
    month = {
        1: "enero", 2: "febrero", 3: "marzo", 4: "abril", 5: "mayo", 6: "junio",
        7: "julio", 8: "agosto", 9: "septiembre", 10: "octubre", 11: "noviembre", 12: "diciembre",
    }[requested.month]
    calls = []

    def http_get(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=200, text=_sii_page(requested.day, month))

    result = uf_rate.fetch_official_uf_rate(requested, http_get=http_get)

    assert result.value_clp == Decimal("41234.56")
    assert result.rate_date == requested
    assert result.source_url == uf_rate.SII_UF_YEAR_URL.format(year=requested.year)
    assert len(calls) == 1
    assert calls[0][1]["timeout"] > 0


def test_future_uf_date_is_rejected_without_request():
    calls = []

    with pytest.raises(uf_rate.OfficialUFRetrievalError, match="fecha UF futura"):
        uf_rate.fetch_official_uf_rate(
            uf_rate.chile_today() + timedelta(days=1),
            http_get=lambda *args, **kwargs: calls.append((args, kwargs)),
        )

    assert calls == []


def test_missing_exact_day_in_official_table_is_rejected():
    requested = uf_rate.chile_today()
    month = {
        1: "enero", 2: "febrero", 3: "marzo", 4: "abril", 5: "mayo", 6: "junio",
        7: "julio", 8: "agosto", 9: "septiembre", 10: "octubre", 11: "noviembre", 12: "diciembre",
    }[requested.month]

    with pytest.raises(uf_rate.OfficialUFRetrievalError, match="no contiene el día"):
        uf_rate.fetch_official_uf_rate(
            requested,
            http_get=lambda *args, **kwargs: SimpleNamespace(
                status_code=200, text=f"<table><tr><th>{month}</th></tr></table>"
            ),
        )
