"""Registro permanente dei prezzi analizzati e trend delle carte.

price_history.json tiene solo gli ultimi giorni (config: price_history.keep_days).
Qui ogni giorno resta per sempre, in file CSV che si aprono con Excel:

  prezzi-AAAA-MM.csv  una riga per versione, edizione e condizione, una colonna al giorno
  tendenze.csv        prezzo di oggi e variazione a 7, 30 e 90 giorni

I mesi chiusi non vengono più toccati, a parte i giorni ancora presenti nello
storico del bot: se qualche giro salta, il registro si completa da solo.
Il prezzo è la mediana delle inserzioni, la prima registrata nella giornata.
"""
import csv
import glob
import os
import re
import statistics
from datetime import timedelta

PERIODS = (7, 30, 90)
MAX_RATIO = 10   # oltre 10 volte in più o in meno è quasi sempre un errore, non un trend
EDITIONS = {"1st": "1ª edizione", "unl": "Unlimited"}
CLASSES = {"NM": "Near Mint", "": "tutte"}
INFO = ["id", "carta", "espansione", "codice", "rarità", "edizione", "condizione"]

# Dal 30/12/2026 Cardtrader ha dato prezzi circa 100 volte più alti per le copie
# di un venditore (vedi monitor.wrong_price). In quei giorni i valori saliti di
# oltre il 10% rispetto all'ultimo giorno buono non entrano nel registro.
DIRTY_FROM, DIRTY_TO, DIRTY_RATIO = "2026-12-30", "2027-01-02", 1.10


def split_key(key):
    """"123:1st:NM" -> ("123", "1st", "NM"); edizione o condizione assenti = ""."""
    bp, *rest = key.split(":")
    edition = rest.pop(0) if rest and rest[0] in EDITIONS else ""
    return bp, edition, rest[0] if rest else ""


def clean(series):
    good = [d for d in series if d < DIRTY_FROM]
    if not good:
        return {d: c for d, c in series.items() if not DIRTY_FROM <= d <= DIRTY_TO}
    limit = series[max(good)] * DIRTY_RATIO
    return {d: c for d, c in series.items() if not (DIRTY_FROM <= d <= DIRTY_TO and c > limit)}


def _euro(cents):
    return "" if cents is None else f"{cents / 100:.2f}".replace(".", ",")


def _write(path, header, rows):
    tmp = path + ".tmp"
    # utf-8-sig, ";" e virgola decimale: Excel in italiano lo apre senza importazione
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";", lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)
    os.replace(tmp, path)


def read_month(path):
    """{chiave: [colonne descrittive, {giorno: centesimi}]}"""
    out = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = csv.reader(f, delimiter=";")
        days = next(rows)[len(INFO):]
        for r in rows:
            vals = {d: round(float(v.replace(",", ".")) * 100) for d, v in zip(days, r[len(INFO):]) if v}
            out[r[0]] = [r[:len(INFO)], vals]
    return out


def info(key, names):
    bp, edition, cls = split_key(key)
    c = names.get(bp)
    if not c:
        return None
    return [key, c[0], c[1], c[2], c[3], EDITIONS.get(edition, "non indicata"), CLASSES[cls]]


def update(folder, history, names, today):
    """Aggiunge lo storico del bot ai file mensili e ritorna le serie degli
    ultimi mesi, {chiave: {giorno: centesimi}}, per la pagina web."""
    os.makedirs(folder, exist_ok=True)
    months = {}
    for key, series in history.items():
        # SP e MP hanno poche copie e prezzi ballerini: per i trend bastano NM e totale
        if split_key(key)[2] not in CLASSES or not isinstance(series, dict):
            continue
        for d, cents in clean(series).items():
            months.setdefault(d[:7], {}).setdefault(key, {})[d] = cents
    for month, fresh in months.items():
        path = os.path.join(folder, f"prezzi-{month}.csv")
        table = read_month(path) if os.path.exists(path) else {}
        for key, vals in fresh.items():
            row = table.setdefault(key, [None, {}])
            # una carta tolta dall'indice conserva la descrizione che aveva
            row[0] = info(key, names) or row[0] or [key] + [""] * (len(INFO) - 1)
            row[1].update(vals)
        days = sorted({d for _, vals in table.values() for d in vals})
        rows = sorted(table.values(), key=lambda r: (r[0][1:], r[0][0]))
        _write(path, INFO + days, [i + [_euro(v.get(d)) for d in days] for i, v in rows])

    first = (today - timedelta(days=max(PERIODS) + 10)).isoformat()
    series = {}
    for path in sorted(glob.glob(os.path.join(folder, "prezzi-*.csv"))):
        month = re.search(r"prezzi-(\d{4}-\d{2})\.csv$", path)
        if not month or month.group(1) < first[:7]:
            continue
        for key, (_, vals) in read_month(path).items():
            series.setdefault(key, {}).update({d: c for d, c in vals.items() if d >= first})
    return {k: s for k, s in series.items() if s}


def _around(series, today, newest, oldest):
    days = ((today - timedelta(days=i)).isoformat() for i in range(newest, oldest + 1))
    vals = [series[d] for d in days if d in series]
    return statistics.median_low(vals) if len(vals) >= 2 else None


def changes(series, today):
    """(prezzo di adesso, {periodo: prezzo di allora}). Mediane di qualche
    giorno, così un solo giorno strano non sembra un trend."""
    current = _around(series, today, 0, 3)
    then = {}
    for p in PERIODS:
        old = _around(series, today, p - 1, p + 2) if current else None
        if old and 1 / MAX_RATIO <= current / old <= MAX_RATIO:
            then[p] = old
    return current, then


def trends(series, today):
    """[[id, edizione, condizione, prezzo ora, prezzo 7 gg fa, 30, 90]], una riga
    per versione ed edizione. Near Mint se c'è: la mediana di tutte le
    condizioni si sposta anche solo perché cambiano le copie in vendita."""
    out = []
    for base in sorted({":".join(x for x in split_key(k)[:2] if x) for k in series}):
        options = []
        for cls in ("NM", ""):
            s = series.get(f"{base}:{cls}" if cls else base)
            if s:
                current, then = changes(s, today)
                if then:
                    options.append((len(then), cls, current, then))
        if options:
            _, cls, current, then = max(options, key=lambda o: o[0])  # a parità vince NM
            bp, edition, _ = split_key(base)
            out.append([bp, edition, cls, current] + [then.get(p) for p in PERIODS])
    return out


def write_trends(folder, rows, names):
    header = INFO + ["prezzo ora"]
    for p in PERIODS:
        header += [f"prezzo {p} giorni fa", f"variazione % {p} giorni"]
    out = []
    for bp, edition, cls, current, *then in rows:
        key = ":".join(x for x in (bp, edition, cls) if x)
        i = info(key, names)
        if not i:
            continue
        row = i + [_euro(current)]
        for old in then:
            row += [_euro(old), "" if old is None else str(round((current / old - 1) * 100))]
        out.append(row)
    out.sort(key=lambda r: r[1:7])
    _write(os.path.join(folder, "tendenze.csv"), header, out)
