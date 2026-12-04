"""Start the private, loopback-only PROCASA property search web interface."""
from __future__ import annotations

import argparse
import json
import msvcrt
import os
from pathlib import Path
import socket
import sqlite3
import sys
import threading
import time
from urllib.error import URLError
from urllib.request import urlopen
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
RESULTS = Path(r"C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126")
HF_HOME = Path(r"C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\benchmark-20261126-run03\hf-cache")
EMBEDDING_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
RERANKER_REVISION = "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e"


def app_args(catalog: Path, cache: Path, history: Path, device: str, verification: Path,
             demand: Path, yapo_certification: Path, demand_config: dict,
             uf_conversion: dict | None = None):
    return argparse.Namespace(
        catalog=catalog, cache=cache, history=history, verification=verification,
        demand_path=demand, archive_path=RESULTS / "property_catalog_archive_v2.sqlite",
        operational_search=True, minimum_alternatives=int(demand_config.get("minimum_alternatives", 5)),
        procasa_sync_on_start=bool(demand_config.get("procasa_sync_on_start", True)),
        coverage_ttl_hours=int(demand_config.get("coverage_ttl_hours", 24)),
        reverify_hours=int(demand_config.get("reverify_hours", 24)),
        yapo_enabled=bool(demand_config.get("yapo_enabled", False)),
        yapo_max_results=int(demand_config.get("yapo_max_results", 30)),
        yapo_max_pages=int(demand_config.get("yapo_max_pages", 2)),
        yapo_max_seconds=int(demand_config.get("yapo_max_seconds", 600)),
        yapo_max_attempts=int(demand_config.get("yapo_max_attempts", 2)),
        uf_conversion=uf_conversion,
        procasa_source_max_age_days=max(1, min(3650, int(demand_config.get("procasa_source_max_age_days", 180)))),
        yapo_script=ROOT / "scraper_yapo" / "scraping_yapo_proxys_yapo.py",
        yapo_certification=yapo_certification,
        model="BAAI/bge-m3", revision=EMBEDDING_REVISION,
        reranker="BAAI/bge-reranker-v2-m3", reranker_revision=RERANKER_REVISION,
        device=device, allow_model_download=False, batch_size=16,
        reranker_batch_size=4, rerank_pool=50,
    )


def existing_server(url: str) -> bool:
    try:
        with urlopen(url + "/api/status", timeout=1.5) as response:
            data = json.loads(response.read().decode("utf-8"))
            return response.status == 200 and data.get("offline_mode") is True
    except (OSError, ValueError, URLError, TimeoutError):
        return False


def wait_and_open(url: str):
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if existing_server(url):
            webbrowser.open(url, new=2, autoraise=True)
            return
        time.sleep(.35)


def acquire_instance_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return None
    return handle


def release_instance_lock(handle):
    try:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        handle.close()


def wait_for_existing_instance(url: str, *, open_browser: bool):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if existing_server(url):
            if open_browser:
                webbrowser.open(url, new=2, autoraise=True)
            print(f"Ya hay un buscador local iniciado o iniciando: {url}", flush=True)
            return
        time.sleep(.35)
    print("Otra instancia conserva el bloqueo de inicio. No se abrió un segundo servidor.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    default_catalog = RESULTS / "catalog_operativo.db"
    parser.add_argument("--catalog", type=Path, default=default_catalog)
    parser.add_argument("--cache", type=Path, default=RESULTS / "benchmark-20261126-variants" / "bge_m3_reranker" / "cache" / "bge_m3_reranker-cuda.sqlite")
    parser.add_argument("--history", type=Path, default=RESULTS / "search_history.sqlite")
    parser.add_argument("--verification", type=Path, default=RESULTS / "announcement_verifications.sqlite")
    parser.add_argument("--demand", type=Path, default=RESULTS / "demand.sqlite")
    parser.add_argument("--demand-config", type=Path, default=RESULTS / "demand_config.json")
    parser.add_argument("--yapo-certification", type=Path, default=RESULTS / "yapo_scraper_certification.json")
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    parser.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    demand_config = {"minimum_alternatives": 5, "procasa_sync_on_start": True,
        "coverage_ttl_hours": 24, "reverify_hours": 24,
        "procasa_source_max_age_days": 180,
        "yapo_enabled": False, "yapo_max_results": 30, "yapo_max_pages": 2,
        "yapo_max_seconds": 600, "yapo_max_attempts": 2}
    if args.demand_config.is_file():
        try:
            loaded = json.loads(args.demand_config.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict): raise ValueError("Debe ser un objeto JSON")
            demand_config.update(loaded)
        except (OSError, ValueError) as exc:
            parser.error(f"Configuración local de demanda inválida: {exc}")
    if not (1 <= args.port <= 65535) or not args.catalog.is_file() or not args.cache.is_file():
        parser.error("Puerto o rutas locales inválidas; comprueba el catálogo y la caché existentes.")
    try:
        with args.catalog.open("rb") as stream:
            if stream.read(16) != b"SQLite format 3\0":
                parser.error(f"{args.catalog} no es SQLite. Se rechaza el JSON antiguo: sincroniza o restaura catalog_operativo.db.")
        catalog_uri = f"file:{args.catalog.resolve().as_posix()}?mode=ro"
        with sqlite3.connect(catalog_uri, uri=True, timeout=5) as db:
            integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
            has_catalog = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='procasa_properties'").fetchone()
            if integrity != "ok" or not has_catalog:
                parser.error(f"SQLite operativo no íntegro o sin tablas PROCASA (integrity_check={integrity}). No se cargará otro catálogo.")
    except sqlite3.Error as exc:
        parser.error(f"No se pudo abrir el catálogo SQLite indicado; no se usará JSON: {exc}")
    paths = [args.catalog.resolve(), args.cache.resolve(), args.history.resolve(), args.verification.resolve(), args.demand.resolve()]
    if len(set(paths)) != 5:
        parser.error("Catálogo, caché, historial, verificación y demanda deben ser rutas distintas.")
    sys.path.insert(0, str(ROOT))
    from chatbot.local_property_search_uf import load_or_refresh_sii_uf
    uf_conversion = load_or_refresh_sii_uf(args.history)
    if uf_conversion:
        print(f"UF vigente SII: {uf_conversion['rate']:,.2f} CLP al {uf_conversion['date']} · {uf_conversion['source_url']}", flush=True)
    else:
        print("UF SII no disponible para la fecha local de hoy; las conversiones UF/CLP quedarán pendientes.", flush=True)
    os.environ.setdefault("HF_HOME", str(HF_HOME))
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    os.environ["DO_NOT_TRACK"] = "1"
    url = f"http://127.0.0.1:{args.port}"
    lock_handle = acquire_instance_lock(RESULTS / "local_property_search_web.lock")
    if lock_handle is None:
        wait_for_existing_instance(url, open_browser=not args.no_browser)
        return
    try:
        # Acquire the singleton lock before loading torch. A second shortcut
        # invocation should not initialize CUDA or allocate a duplicate model.
        if args.device == "cuda":
            import torch
            if not torch.cuda.is_available():
                parser.error("CUDA no está disponible en este equipo; no se iniciará el buscador en CPU.")
            print(f"CUDA: {torch.cuda.get_device_name(0)}", flush=True)
        with socket.socket() as sock:
            sock.settimeout(.25)
            port_in_use = sock.connect_ex(("127.0.0.1", args.port)) == 0
        if port_in_use:
            if existing_server(url):
                if not args.no_browser:
                    webbrowser.open(url, new=2, autoraise=True)
                print(f"El buscador local ya estaba iniciado: {url}", flush=True)
                return
            parser.error(f"El puerto {args.port} ya está ocupado por otro proceso.")
        if not args.no_browser:
            threading.Thread(target=wait_and_open, args=(url,), name="open-local-browser", daemon=True).start()
        sys.path.insert(0, str(ROOT))
        from chatbot.local_property_search_web import create_default_app
        import uvicorn
        app = create_default_app(app_args(args.catalog, args.cache, args.history, args.device, args.verification,
                                          args.demand, args.yapo_certification, demand_config, uf_conversion))
        config = uvicorn.Config(app, host="127.0.0.1", port=args.port, reload=False,
                                access_log=False, log_level="info", server_header=False)
        server = uvicorn.Server(config)
        app.state.uvicorn_server = server
        print("Buscador inmobiliario local PROCASA", flush=True)
        print(f"Interfaz: {url}", flush=True)
        print("Catálogo, historial y caché permanecen en este equipo. Cierra con Ctrl+C o desde la interfaz.", flush=True)
        server.run()
    finally:
        release_instance_lock(lock_handle)


if __name__ == "__main__":
    main()
