"""Prepara la pagina web del bot (andamento prezzi e occasioni trovate).

Gli acquisti non vanno nella pagina, che è pubblica: si scaricano con /acquisti.

Legge gli stati (stato/) e l'indice carte e scrive in una cartella (default
"sito/") la pagina web/index.html, il file dati dashboard.json e il registro
permanente dei prezzi (registro/, vedi registro.py). Il workflow salva quella
cartella nel ramo "stato" a ogni giro.

    python dashboard.py [--out sito]
"""
import argparse
import json
import os
import shutil
import time
from datetime import date, timedelta

import registro
from state import (HISTORY_FILE, SENT_ALERTS_FILE, SCAN_STATE_FILE,
                   load_json, now)

ROOT = os.path.dirname(os.path.abspath(__file__))
INDEX_FILE = "cards_index.json"
HISTORY_DAYS = 90      # giorni di storico prezzi nella pagina
ALERT_DAYS = 30        # giorni di occasioni nella pagina


def card_names(index):
    """{bp_id: [nome, espansione, codice, rarità, immagine]}"""
    out = {}
    for exp in index.get("expansions", {}).values():
        for bp_id, bp in exp.get("blueprints", {}).items():
            out[bp_id] = [bp.get("name", "?"), exp.get("name", ""), (exp.get("code") or "").upper(),
                          bp.get("rarity") or "", bp.get("image") or ""]
    return out


def build(today=None, history=None, files=()):
    today = today or now().date()
    names = card_names(load_json(INDEX_FILE, {}))
    if history is None:
        history = load_json(HISTORY_FILE, {})
    trends = registro.trends(history, today)
    sent = load_json(SENT_ALERTS_FILE, {})
    scan = load_json(SCAN_STATE_FILE, {})

    # Storico: solo il riferimento per edizione (chiave "bp:edizione"), come
    # [primo giorno dall'inizio, valori in centesimi...] con null nei buchi.
    start = today - timedelta(days=HISTORY_DAYS - 1)
    series = {}
    for key, days in history.items():
        if key.count(":") != 1 or key.endswith(":NM") or not isinstance(days, dict):
            continue
        vals = []
        for d_str, cents in days.items():
            try:
                d = date.fromisoformat(d_str)
            except ValueError:
                continue
            if d >= start:
                vals.append(((d - start).days, cents))
        if not vals:
            continue
        vals.sort()
        first = vals[0][0]
        arr = [None] * (vals[-1][0] - first + 1)
        for i, c in vals:
            arr[i - first] = c
        series[key] = [first] + arr

    # Avvisi degli ultimi ALERT_DAYS giorni: occasioni (sconto > 0), copie
    # nuove di carte con poche inserzioni ("n") e lista desideri ("w")
    since = (today - timedelta(days=ALERT_DAYS - 1)).isoformat()
    alerts = []
    for key, a in sent.items():
        if not isinstance(a, dict) or (a.get("d") or "") < since or not a.get("n"):
            continue
        parts = key.split(":")
        kind = parts[0] if len(parts) == 3 else ""  # "n" = nuovo caricamento, "w" = desiderio
        bp_id, pid = parts[-2], parts[-1]
        alerts.append([bp_id, pid, a["n"], a.get("p"), a.get("s") or 0, a["d"],
                       a.get("c") or "", a.get("sl") or "", kind])
    alerts.sort(key=lambda x: (x[5], x[1]), reverse=True)

    used = {k.split(":")[0] for k in series} | {a[0] for a in alerts} | {t[0] for t in trends}
    cards = {bp: names[bp] for bp in used if bp in names}

    checked_24h = sum(1 for t in scan.get("last", {}).values() if time.time() - t < 86400)
    return {
        "generated_at": now().isoformat(timespec="minutes"),
        "start": start.isoformat(),
        "cards": cards,
        "history": series,
        "trends": trends,
        "files": list(files),
        "alerts": alerts,
        "coverage": {"versions": len(scan.get("last", {})), "checked_24h": checked_24h},
    }


def save_registry(folder, history):
    today = now().date()
    names = card_names(load_json(INDEX_FILE, {}))
    series = registro.update(folder, history, names, today)
    registro.write_trends(folder, registro.trends(series, today), names)
    return series, sorted((f for f in os.listdir(folder) if f.startswith("prezzi-") and f.endswith(".csv")),
                          reverse=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="sito")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    history, files = load_json(HISTORY_FILE, {}), []
    try:
        history, files = save_registry(os.path.join(args.out, "registro"), history)
    except Exception as e:
        # la pagina esce lo stesso; i giorni mancanti si aggiungono al prossimo giro
        print(f"::warning::Registro prezzi non aggiornato: {e!r}")
    data = build(history=history, files=files)
    with open(os.path.join(args.out, "dashboard.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    shutil.copy(os.path.join(ROOT, "web", "index.html"), os.path.join(args.out, "index.html"))
    open(os.path.join(args.out, ".nojekyll"), "w").close()
    print(f"Pagina pronta in {args.out}/: {len(data['history'])} serie di prezzi, "
          f"{len(data['alerts'])} occasioni")


if __name__ == "__main__":
    main()
