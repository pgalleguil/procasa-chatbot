"""Local loopback-only web launcher for PROCASA Yapo. No third-party web dependencies."""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import socket
import hashlib
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler

from .search_config import SearchConfig, PROPERTY_CATEGORIES

ROOT = Path(__file__).resolve().parents[2]
UI = Path(__file__).with_name("web_ui")
LOCAL = Path(os.getenv("LOCALAPPDATA") or (Path.home() / ".local" / "share")) / "PROCASA" / "Yapo"
REPORTS = LOCAL / "reports" / "operational_search"
HISTORY = LOCAL / "web_history.json"
EVENT_PREFIX = "YAPO_PROGRESS "
BATCH = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
SAFE_EVENT = {"stage", "pages", "found", "total", "done", "proxy_requests",
              "classification_total", "classification_done", "classes", "storage_total",
              "writes", "inserted", "matched", "modified", "complete", "blocked",
              "block_reason", "pending", "outside", "removed", "dry_run",
              "downloaded", "classified", "mongo_connected", "mongo_saved",
              "mongo_classified_saved", "mongo_inserted", "mongo_matched",
              "mongo_modified", "sync_pending", "sync_pending_operations",
              "technical_errors", "last_persistence_error_code",
              "scope_index", "scope_count", "scope_page", "scope_total",
              "deepseek_calls", "deepseek_cache_hits", "deepseek_errors",
              "deepseek_prompt_tokens", "deepseek_completion_tokens",
              "deepseek_cached_prompt_tokens", "deepseek_cached_completion_tokens",
              "deepseek_actual_cost_usd", "deepseek_new_cost_usd", "deepseek_cached_cost_usd", "deepseek_reserved_usd",
              "deepseek_max_calls", "deepseek_max_budget_usd"}


def parse_request(body):
    if not isinstance(body, dict):
        raise ValueError("Solicitud inválida.")
    allowed = {"region", "communes", "operation", "property_type", "currency",
               "price_min", "price_max", "detail_filters", "dry_run", "resume",
               "batch_id", "authorized", "use_ai", "ai_max_calls", "ai_max_budget_usd", "workers"}
    if set(body) - allowed:
        raise ValueError("Parámetros no permitidos.")
    communes = body.get("communes")
    if not isinstance(communes, list) or not 1 <= len(communes) <= 60 or any(not isinstance(c, str) or not c.strip() or len(c) > 80 for c in communes):
        raise ValueError("Selecciona al menos una comuna válida.")
    if body.get("authorized") is not True:
        raise ValueError("Confirma acceso autorizado al portal.")
    if type(body.get("dry_run")) is not bool or type(body.get("resume", False)) is not bool:
        raise ValueError("Modo de ejecución inválido.")
    from .download_concurrency import DEFAULT_DOWNLOAD_WORKERS, normalize_download_workers
    workers = normalize_download_workers(body.get("workers", DEFAULT_DOWNLOAD_WORKERS))
    if workers != 1:
        raise ValueError("La descarga está fijada temporalmente en un trabajador.")
    use_ai = body.get("use_ai", False)
    if type(use_ai) is not bool:
        raise ValueError("Opción de IA inválida.")
    ai_max_calls = body.get("ai_max_calls", 0)
    ai_max_budget_usd = body.get("ai_max_budget_usd", 0)
    if isinstance(ai_max_budget_usd, bool):
        raise ValueError("El presupuesto IA debe ser numérico.")
    if type(ai_max_calls) is not int or not 0 <= ai_max_calls <= 187:
        raise ValueError("El límite de llamadas IA debe estar entre 0 y 187.")
    try:
        ai_max_budget_usd = float(ai_max_budget_usd)
    except (TypeError, ValueError):
        raise ValueError("El presupuesto IA debe ser numérico.") from None
    if not 0 <= ai_max_budget_usd <= 3.74:
        raise ValueError("El presupuesto IA debe estar entre USD 0 y USD 3,74.")
    if use_ai:
        raise ValueError("La IA permanece desactivada en V18.1 operativo.")
    from .detail_filters import normalize_filters
    detail_filters = normalize_filters(body.get("detail_filters", {}))
    rooms = detail_filters.get("bedrooms", [None, None])
    search = SearchConfig(region=body.get("region") or "Región Metropolitana",
                          communes=tuple(communes), operation=body.get("operation") or "",
                          property_type=body.get("property_type") or "",
                          price_currency=body.get("currency") or None,
                          price_min=body.get("price_min"),
                          price_max=body.get("price_max"),
                          bedrooms_min=rooms[0], bedrooms_max=rooms[1] if rooms[0] is not None else None,
                          detail_filters=detail_filters, live=True)
    resume = body.get("resume", False)
    batch = body.get("batch_id") if resume else datetime.now().strftime("yapo_%Y%m%d_%H%M%S") + "_" + secrets.token_hex(3)
    if not isinstance(batch, str) or not BATCH.fullmatch(batch):
        raise ValueError("ID de lote inválido.")
    return search, batch, resume, body["dry_run"], use_ai, ai_max_calls, ai_max_budget_usd, workers


def build_command(search, batch, resume, dry, stop_path, *, use_ai=False, ai_max_calls=0,
                  ai_max_budget_usd=0, workers=1):
    if not BATCH.fullmatch(batch):
        raise ValueError("ID inválido.")
    from .download_concurrency import normalize_download_workers
    workers = normalize_download_workers(workers)
    if workers != 1:
        raise ValueError("La descarga está fijada temporalmente en un trabajador.")
    cmd = [sys.executable, "-u", "-m", "scrapers.scraper_yapo.run_operational_search",
           "--region", search.region, "--operacion", search.operation, "--tipo", search.property_type,
           "--batch-id", batch, "--output-dir", str(REPORTS), "--progress-json", "--workers", str(workers),
           "--stop-file", str(stop_path), "--detail-filters-json", json.dumps(search.detail_filters, ensure_ascii=False)]
    for commune in search.communes:
        cmd += ["--comuna", commune]
    if search.price_currency:
        cmd += ["--moneda", search.price_currency]
    if search.price_min is not None:
        cmd += ["--precio-min", str(search.price_min)]
    if search.price_max is not None:
        cmd += ["--precio-max", str(search.price_max)]
    if search.bedrooms_min is not None:
        cmd += ["--dormitorios-min", str(search.bedrooms_min)]
    if search.bedrooms_max is not None:
        cmd += ["--dormitorios-max", str(search.bedrooms_max)]
    if dry:
        cmd.append("--dry-run")
    if resume:
        cmd.append("--resume")
    if use_ai:
        cmd += ["--use-ai", "--ai-max-calls", str(ai_max_calls),
                "--ai-max-budget-usd", str(ai_max_budget_usd)]
    return cmd

def validate_resume_snapshot(search, batch):
    """Read only; reject incomplete discovery before creating a subprocess."""
    from .local_recovery import load_discovery_snapshot, scope_key
    prefix = REPORTS / ("yapo_operational_" + batch)
    try:
        manifest = json.loads(Path(str(prefix) + "_manifest.json").read_text(encoding="utf-8"))
        if manifest.get("batch_id") != batch or manifest.get("scope") != scope_key(search):
            raise ValueError("El manifiesto no coincide con el lote o sus filtros.")
        snapshot = load_discovery_snapshot(
            REPORTS / ("yapo_search_" + batch + "_records.json"),
            Path(str(prefix) + "_summary.json"),
            Path(str(prefix) + "_checkpoint.jsonl"),
            expected_scope=scope_key(search),
        )
        if snapshot.get("batch_id") != batch:
            raise ValueError("recovery_batch_mismatch")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise ValueError("El descubrimiento quedó incompleto o no coincide con el checkpoint; este lote no se puede reanudar.") from exc
    return snapshot


def preview_request(body):
    search, batch, resume, dry, *_ = parse_request(body)
    if resume:
        validate_resume_snapshot(search, batch)
    return {
        "label": " · ".join((search.region_slug, ", ".join(search.communes),
                            search.operation, search.property_type,
                            search.price_currency or "sin moneda",
                            str(search.price_min if search.price_min is not None else "—"),
                            str(search.price_max if search.price_max is not None else "—"),
                            "validación" if dry else "persistencia")),
        "scope": search.to_dict(),
        "urls": [url for url, _ in search.start_urls()],
    }


class Jobs:
    def __init__(self):
        self.lock = threading.RLock()
        self.state = {"status": "idle"}
        self.process = None
        self.stop_path = None
        self.history = []
        try:
            rows = json.loads(HISTORY.read_text(encoding="utf-8"))
            if isinstance(rows, list):
                self.history = rows[-100:]
        except (OSError, ValueError):
            pass

    def snapshot(self):
        with self.lock:
            state = dict(self.state)
            now = time.time()
            if state.get("started"):
                state["elapsed"] = max(0, (state.get("ended") or now) - state["started"])
            if state.get("stage_started"):
                state["stage_elapsed"] = max(0, (state.get("ended") or now) - state["stage_started"])
            return state

    def start(self, body):
        search, batch, resume, dry, use_ai, ai_max_calls, ai_max_budget_usd, workers = parse_request(body)
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                raise ValueError("Ya existe una ejecución activa.")
            if resume:
                previous = next((item for item in reversed(self.history) if item.get("batch_id") == batch), None)
                if not previous or previous.get("status") not in {"incomplete", "stopped", "failed"}:
                    raise ValueError("Selecciona un lote incompleto del historial.")
                if previous.get("blocked") and body.get("authorized") is not True:
                    raise ValueError("El acceso debe estar restablecido antes de reanudar.")
                if previous.get("dry_run") != dry:
                    raise ValueError("No se puede cambiar el modo de ejecución de un lote al reanudar.")
                validate_resume_snapshot(search, batch)
            REPORTS.mkdir(parents=True, exist_ok=True)
            self.stop_path = REPORTS / ("yapo_operational_" + batch + ".stop")
            self.stop_path.unlink(missing_ok=True)
            cmd = build_command(search, batch, resume, dry, self.stop_path,
                                use_ai=use_ai, ai_max_calls=ai_max_calls,
                                ai_max_budget_usd=ai_max_budget_usd, workers=workers)
            self.state = {"status": "running", "stage": "starting", "batch_id": batch,
                          "dry_run": dry, "started": time.time(), "stage_started": time.time(),
                          "filters": {**{k: v for k, v in body.items() if k not in {"authorized", "resume", "batch_id"}},
                                      "workers": workers},
                          "effective_scope": search.to_dict(),
                          "effective_urls": [url for url, _ in search.start_urls()],
                          "pages": 0, "found": 0, "done": 0, "writes": 0, "classes": {},
                          "downloaded": 0, "classification_done": 0, "sync_pending": 0,
                          "removed": 0, "technical_errors": 0, "mongo_connected": None,
                          "last_event": time.time(), "stop_requested": False}
            try:
                self.process = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE,
                                                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                                errors="replace", env={**os.environ, "PYTHONUTF8": "1"})
            except OSError:
                self.state.update(status="failed", ended=time.time(), error="No se pudo iniciar Python.")
                raise ValueError("No se pudo iniciar el motor.") from None
            process = self.process
            threading.Thread(target=self._read, args=(process,), daemon=True).start()
            return self.snapshot()

    def _read(self, process):
        try:
            for line in process.stdout:
                if not line.startswith(EVENT_PREFIX):
                    # Raw logs may contain credentials or property details.
                    continue
                try:
                    event = json.loads(line[len(EVENT_PREFIX):])
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                with self.lock:
                    if process is not self.process:
                        return
                    update = {k: v for k, v in event.items() if k in SAFE_EVENT}
                    if update.get("stage") != self.state.get("stage"):
                        self.state["stage_started"] = time.time()
                    self.state.update(update, last_event=time.time())
            code = process.wait()
        finally:
            with self.lock:
                if process is not self.process:
                    return
                code = process.poll()
                if code == 0 and self.state.get("complete"):
                    status = "complete"
                elif code == 130 or self.state.get("stage") == "stopped":
                    status = "stopped"
                elif code == 2:
                    status = "incomplete"
                else:
                    status = "failed"
                self.state.update(status=status, return_code=code, ended=time.time())
                self.history.append(dict(self.state))
                self.history = self.history[-100:]
                try:
                    LOCAL.mkdir(parents=True, exist_ok=True)
                    tmp = HISTORY.with_suffix(".tmp")
                    tmp.write_text(json.dumps(self.history, ensure_ascii=False, default=str), encoding="utf-8")
                    tmp.replace(HISTORY)
                except OSError:
                    self.state["history_error"] = "No se pudo guardar historial local."

    def history_with_resume(self):
        with self.lock:
            rows = list(reversed(self.history))
        result = []
        for row in rows:
            item = dict(row)
            item["resume_allowed"] = False
            if row.get("status") in {"incomplete", "stopped", "failed"}:
                try:
                    body = {**(row.get("filters") or {}), "authorized": True,
                            "resume": True, "batch_id": row.get("batch_id")}
                    preview_request(body)
                    item["resume_allowed"] = True
                except (ValueError, TypeError, KeyError) as exc:
                    item["resume_reason"] = str(exc)
            result.append(item)
        return result

    def stop(self):
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                return self.snapshot()
            self.stop_path.touch()
            self.state["stop_requested"] = True
            return self.snapshot()


def handler(jobs, token, port):
    origin = "http://127.0.0.1:" + str(port)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def response(self, status, body, mime="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(data)

        def valid_host(self):
            return self.headers.get("Host") == "127.0.0.1:" + str(port)

        def authorized(self):
            return self.valid_host() and secrets.compare_digest(self.headers.get("X-Local-Token", ""), token)

        def do_GET(self):
            if not self.valid_host():
                return self.response(403, {"error": "Host no autorizado."})
            path = urlsplit(self.path).path
            if path == "/api/instance":
                return self.response(200, {"service": "procasa-yapo-local-v1", "installation": installation_id()})
            if path == "/":
                data = (UI / "index.html").read_text(encoding="utf-8").replace("__LOCAL_TOKEN__", token)
                return self.response(200, data.encode("utf-8"), "text/html; charset=utf-8")
            if path in {"/app.css", "/app.js"}:
                mime = "text/css" if path.endswith(".css") else "application/javascript"
                return self.response(200, (UI / path[1:]).read_bytes(), mime + "; charset=utf-8")
            if not self.authorized():
                return self.response(403, {"error": "Sesión local inválida."})
            if path == "/api/status":
                return self.response(200, jobs.snapshot())
            if path == "/api/history":
                return self.response(200, jobs.history_with_resume())
            if path == "/api/options":
                from .config import AppConfig
                cfg = AppConfig()
                return self.response(200, {
                    "property_types": PROPERTY_CATEGORIES, "local_path": str(LOCAL),
                    "deepseek_configured": False,
                    "ai_max_calls": 187, "ai_max_budget_usd": 3.74,
                })
            return self.response(404, {"error": "Ruta desconocida."})

        def do_POST(self):
            if not self.authorized() or self.headers.get("Origin") != origin:
                return self.response(403, {"error": "Origen no autorizado."})
            path = urlsplit(self.path).path
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 <= size <= 32768:
                    raise ValueError("Solicitud demasiado grande.")
                body = json.loads(self.rfile.read(size) or b"{}")
                if path == "/api/preview":
                    return self.response(200, preview_request(body))
                if path == "/api/start":
                    return self.response(200, jobs.start(body))
                if path == "/api/stop":
                    return self.response(200, jobs.stop())
                return self.response(404, {"error": "Ruta desconocida."})
            except (ValueError, TypeError, KeyError) as exc:
                return self.response(400, {"error": str(exc)})
            except OSError:
                return self.response(500, {"error": "Error de almacenamiento local."})
    return Handler


def installation_id():
    return hashlib.sha256(os.path.normcase(str(ROOT.resolve())).encode("utf-8")).hexdigest()


class ExclusiveLocalServer(ThreadingHTTPServer):
    allow_reuse_address = False
    allow_reuse_port = False

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def existing_instance_matches(url):
    """Only reuse the same installation, never a different process or redirect."""
    try:
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open(url + "/api/instance", timeout=1) as response:
            payload = json.loads(response.read(4096))
        return payload == {"service": "procasa-yapo-local-v1", "installation": installation_id()}
    except (OSError, ValueError, TypeError):
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("Puerto inválido.")
    jobs = Jobs()
    url = "http://127.0.0.1:" + str(args.port)
    try:
        server = ExclusiveLocalServer(("127.0.0.1", args.port), handler(jobs, secrets.token_urlsafe(32), args.port))
    except OSError as exc:
        # Do not stop or replace a running process; the other instance may
        # be starting, so allow a short bounded readiness check.
        for _ in range(10):
            if existing_instance_matches(url):
                if not args.no_browser:
                    webbrowser.open(url)
                return 0
            time.sleep(0.2)
        print("Puerto local ocupado; no se inició otro servidor. Verifica la instancia existente.", file=sys.stderr)
        return 1
    with server:
        print("PROCASA | Scraper local: " + url, flush=True)
        if not args.no_browser:
            threading.Timer(0.5, lambda: webbrowser.open(url)).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            jobs.stop()
            if jobs.process and jobs.process.poll() is None:
                jobs.process.wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
