"""Small Windows-friendly local launcher for the operational CLI (no AI calls)."""
from __future__ import annotations

import subprocess
import sys
import threading
import queue
import tkinter as tk
from tkinter import ttk, messagebox
from pathlib import Path
from datetime import datetime

from .search_config import SearchConfig


def main():
    root = tk.Tk()
    root.title("PROCASA | Scraper Yapo")
    root.geometry("780x660")
    root.minsize(660, 520)
    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)
    fields = {}
    values = [
        ("region", "Región", "Región Metropolitana"),
        ("comuna", "Comuna", "Maipu"),
        ("operacion", "Operación", "venta"),
        ("tipo", "Tipo de propiedad", "casa"),
        ("moneda", "Moneda", "UF"),
        ("precio-min", "Precio mínimo", "3000"),
        ("precio-max", "Precio máximo", "6000"),
        ("batch-id", "ID del lote", ""),
        ("output-dir", "Directorio de informes (opcional)", ""),
    ]
    ttk.Label(frame, text="Búsqueda exhaustiva de propiedades", font=("Segoe UI", 14, "bold")).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))
    for i, (key, label, default) in enumerate(values, 1):
        ttk.Label(frame, text=label).grid(row=i, column=0, sticky="w", pady=3)
        var = tk.StringVar(value=default)
        fields[key] = var
        options = {"operacion": ("venta", "arriendo"), "tipo": ("casa", "departamento", "terreno", "parcela", "oficina", "local_comercial"), "moneda": ("UF", "CLP")}
        widget = ttk.Combobox(frame, textvariable=var, values=options[key], state="readonly") if key in options else ttk.Entry(frame, textvariable=var)
        widget.grid(row=i, column=1, sticky="ew", padx=(12, 0))
    dry = tk.BooleanVar(value=True)
    ttk.Checkbutton(frame, text="Validación sin escrituras en MongoDB", variable=dry).grid(row=10, column=0, columnspan=2, sticky="w")
    ttk.Label(frame, text="Todas las páginas · FlashProxy autorizado · HTML local · sin teléfonos").grid(row=11, column=0, columnspan=2, sticky="w", pady=6)
    controls = ttk.Frame(frame)
    controls.grid(row=12, column=0, columnspan=2, sticky="ew", pady=6)
    log = tk.Text(frame, wrap="word", height=12, state="disabled")
    log.grid(row=13, column=0, columnspan=2, sticky="nsew")
    frame.columnconfigure(1, weight=1)
    frame.rowconfigure(13, weight=1)
    events = queue.Queue()
    process = None

    def start(resume=False):
        nonlocal process
        if process is not None and process.poll() is None:
            return
        v = {key: var.get().strip() for key, var in fields.items()}
        try:
            SearchConfig(region=v["region"], communes=(v["comuna"],),
                         operation=v["operacion"], property_type=v["tipo"],
                         price_currency=v["moneda"], price_min=v["precio-min"], price_max=v["precio-max"],
                         live=True)
        except Exception as exc:
            messagebox.showerror("Filtros inválidos", str(exc))
            return
        if resume and not v["batch-id"]:
            messagebox.showerror("Reanudar", "Indica el ID del lote anterior.")
            return
        if resume and not messagebox.askyesno("Acceso autorizado", "¿Está restablecido el acceso autorizado al portal? No se debe reanudar ante un bloqueo vigente."):
            return
        if not dry.get() and not messagebox.askyesno("Guardar fichas verificadas", "Se escribirán fichas verificadas en MongoDB, bajo retención de revisión. ¿Continuar?"):
            return
        if not v["batch-id"]:
            v["batch-id"] = datetime.now().strftime("yapo_%Y%m%d_%H%M%S")
            fields["batch-id"].set(v["batch-id"])
        cmd = [sys.executable, "-u", "-m", "scrapers.scraper_yapo.run_operational_search"]
        for key, value in v.items():
            if value:
                cmd.extend(["--" + key, value])
        if dry.get():
            cmd.append("--dry-run")
        if resume:
            cmd.append("--resume")
        try:
            process = subprocess.Popen(cmd, cwd=Path(__file__).resolve().parents[2],
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, encoding="utf-8", errors="replace")
        except OSError as exc:
            messagebox.showerror("Inicio", str(exc))
            return
        active = process
        def read():
            for line in active.stdout:
                events.put(line)
            events.put("Proceso terminado. Código: " + str(active.wait()) + "\n")
        threading.Thread(target=read, daemon=True).start()

    def stop():
        if process is not None and process.poll() is None and messagebox.askyesno("Detener", "Se conservarán los checkpoints ya escritos. ¿Detener?"):
            process.terminate()

    def refresh():
        while True:
            try:
                line = events.get_nowait()
            except queue.Empty:
                break
            log.configure(state="normal")
            log.insert("end", line)
            log.see("end")
            log.configure(state="disabled")
        root.after(150, refresh)

    def close():
        if process is not None and process.poll() is None:
            if not messagebox.askyesno("Salir", "¿Detener la ejecución y cerrar?"):
                return
            process.terminate()
        root.destroy()

    ttk.Button(controls, text="Iniciar", command=lambda: start()).pack(side="left", padx=4)
    ttk.Button(controls, text="Reanudar", command=lambda: start(True)).pack(side="left", padx=4)
    ttk.Button(controls, text="Detener", command=stop).pack(side="left", padx=4)
    root.protocol("WM_DELETE_WINDOW", close)
    root.after(150, refresh)
    root.mainloop()


if __name__ == "__main__":
    main()
