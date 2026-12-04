"""Synchronize official PROCASA inventory to the local SQLite operational catalog.

Online mode reads MongoDB using only MONGODB_READONLY_URI and verifies the
authenticated role before selecting the allowlisted Prop360 fields. Offline
mode accepts a safe, projected JSON snapshot exported for controlled tests.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chatbot.local_procasa_catalog import sync_documents, sync_from_mongo


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, required=True,
                        help="Archivo local catalogo_operativo.db")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--mongo", action="store_true",
                        help="Lee URLS.universo_cartera_prop360 con MONGODB_READONLY_URI")
    source.add_argument("--input", type=Path,
                        help="Snapshot JSON local ya proyectado y sin datos comerciales")
    parser.add_argument("--expected-count", type=int,
                        help="Requerido para declarar una carga JSON completa y reconciliar ausencias")
    parser.add_argument("--uf-rate", type=float)
    parser.add_argument("--uf-date", help="Fecha ISO-8601 de la tasa")
    parser.add_argument("--uf-source", help="Fuente explícita de la tasa (por ejemplo SII)")
    args = parser.parse_args()

    conversion_fields = (args.uf_rate, args.uf_date, args.uf_source)
    if any(value is not None for value in conversion_fields) and not all(value is not None for value in conversion_fields):
        parser.error("La conversión UF requiere tasa, fecha y fuente explícitas.")
    conversion = None
    if all(value is not None for value in conversion_fields):
        conversion = {"rate": args.uf_rate, "date": args.uf_date, "source": args.uf_source}

    try:
        if args.mongo:
            if args.expected_count is not None:
                parser.error("--expected-count solo aplica a snapshots JSON.")
            report = sync_from_mongo(args.catalog, uf_conversion=conversion)
        else:
            if args.expected_count is not None and args.expected_count < 0:
                parser.error("--expected-count no puede ser negativo.")
            payload = json.loads(args.input.read_text(encoding="utf-8-sig"))
            if isinstance(payload, dict):
                payload = payload.get("documents")
            if not isinstance(payload, list):
                parser.error("El snapshot debe ser una lista JSON o un objeto con documents.")
            report = sync_documents(args.catalog, payload, expected_count=args.expected_count,
                                    uf_conversion=conversion)
    except (OSError, ValueError, RuntimeError, PermissionError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, **report}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
