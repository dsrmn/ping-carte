"""
Costruisce cards_index.json: per ogni carta della lista in config.json,
tutte le sue versioni (blueprint) su Cardtrader, raggruppate per espansione.

Il raggruppamento per espansione serve a monitor.py, che così scarica le
inserzioni di un'intera espansione con UNA richiesta invece di una per carta.

Viene lanciato:
  - a mano dal workflow "Build card index";
  - da solo ogni lunedì (per le ristampe nuove);
  - dal monitor, in automatico, quando cambi la lista carte in config.json.

Uso:
    python build_card_index.py               # ricostruisce sempre
    python build_card_index.py --if-outdated # solo se la lista carte è cambiata
"""
import hashlib
import json
import os
import sys
from datetime import datetime, timezone

from cardtrader_api import CardTraderClient

CONFIG_FILE = "config.json"
INDEX_FILE = "cards_index.json"
INDEX_VERSION = 4


def normalize(name: str) -> str:
    return " ".join(str(name).split()).lower()


def find_prop(bp, *needles):
    """Cerca nelle proprietà della blueprint una chiave che contenga una
    delle parole date (Cardtrader usa nomi come 'yugioh_rarity')."""
    for container in (bp.get("fixed_properties"), bp.get("properties_hash"), bp):
        if not isinstance(container, dict):
            continue
        for key, value in container.items():
            if any(n in key.lower() for n in needles) and value not in (None, "") \
                    and not isinstance(value, (dict, list)):
                return str(value).strip()
    return None


IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")


def find_image(bp):
    """URL dell'immagine della carta. Cardtrader la mette in campi come
    'image_url' o 'image': {'url', 'show': {'url'}, 'preview': {'url'}}:
    preferiamo la versione media ('show'), poi le altre."""
    found = {}

    def walk(obj, path):
        if isinstance(obj, dict):
            for k, v in obj.items():
                walk(v, path + [k.lower()])
        elif isinstance(obj, str) and obj.lower().split("?")[0].endswith(IMAGE_EXT):
            found[".".join(path)] = obj

    walk({k: v for k, v in bp.items() if "image" in k.lower()}, [])
    if not found:
        return None
    order = ("show", "preview", "url")
    best = sorted(found.items(), key=lambda kv: next((i for i, w in enumerate(order) if w in kv[0]), 9))[0][1]
    if best.startswith("/"):
        best = "https://www.cardtrader.com" + best
    return best


YGOPRODECK_SETS = "https://db.ygoprodeck.com/api/v7/cardsets.php"


def load_set_dates():
    """{codice set (minuscolo): data di uscita TCG 'AAAA-MM-GG'} da YGOPRODeck.
    Serve a capire quali set sono usciti fino ad Abyss Rising, dove vanno
    bene tutte le rarità. Se il sito non risponde ritorna {}."""
    import requests
    try:
        resp = requests.get(YGOPRODECK_SETS, timeout=60)
        resp.raise_for_status()
        sets = resp.json()
    except Exception as e:
        print(f"  ! Date dei set da YGOPRODeck non disponibili: {e}")
        return {}
    dates = {}
    for st in sets:
        code, date = (st.get("set_code") or "").strip().lower(), st.get("tcg_date")
        if code and date and (code not in dates or date < dates[code]):
            dates[code] = date
    by_name = {(st.get("set_name") or "").strip().lower(): st.get("tcg_date") for st in sets if st.get("tcg_date")}
    print(f"  -> date di uscita di {len(dates)} set da YGOPRODeck (Abyss Rising: {dates.get('abyr')})")
    return {"by_code": dates, "by_name": by_name}


def cards_fingerprint(config) -> str:
    names = sorted(normalize(c) for c in config["cards"])
    return hashlib.sha1(json.dumps(names).encode()).hexdigest()[:12]


def index_is_current(config) -> bool:
    try:
        with open(INDEX_FILE, encoding="utf-8") as f:
            idx = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return False
    return (isinstance(idx, dict) and idx.get("version") == INDEX_VERSION
            and idx.get("fingerprint") == cards_fingerprint(config))


def load_previous_index():
    """Espansioni dell'indice attuale ({id: dati}), per riusarle se Cardtrader
    o YGOPRODeck non rispondono durante la ricostruzione. {} se non c'è."""
    try:
        with open(INDEX_FILE, encoding="utf-8") as f:
            idx = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    exps = idx.get("expansions") if isinstance(idx, dict) else None
    return exps if isinstance(exps, dict) else {}


def reuse_previous(prev_exp, wanted_names):
    """Le versioni di un'espansione prese dall'indice precedente, solo per le
    carte ancora nella lista. None se non ne resta nessuna."""
    if not isinstance(prev_exp, dict) or not isinstance(prev_exp.get("blueprints"), dict):
        return None
    kept = {bp_id: bp for bp_id, bp in prev_exp["blueprints"].items()
            if isinstance(bp, dict) and normalize(bp.get("name", "")) in wanted_names}
    return (prev_exp | {"blueprints": kept}) if kept else None


def release_date(exp, exp_name, set_dates, prev_exp):
    """Data di uscita da YGOPRODeck; se lì non c'è (sito giù o set non
    trovato) quella già salvata nell'indice precedente."""
    code = (exp.get("code") or "").lower()
    found = (set_dates.get("by_code", {}).get(code)
             or set_dates.get("by_name", {}).get(exp_name.strip().lower()))
    if not found and isinstance(prev_exp, dict):
        found = prev_exp.get("release")
    return found


def main():
    with open(CONFIG_FILE, encoding="utf-8") as f:
        config = json.load(f)

    if "--if-outdated" in sys.argv and index_is_current(config):
        print("Indice carte già aggiornato, niente da fare.")
        return

    token = os.environ.get("CARDTRADER_TOKEN")
    if not token:
        sys.exit("Errore: variabile d'ambiente CARDTRADER_TOKEN non impostata.")

    client = CardTraderClient(token, request_delay=0.6)  # export blueprint: limite generale 20/s
    wanted_names = {normalize(c) for c in config["cards"]}
    found_names = set()

    print("Recupero l'ID del gioco Yu-Gi-Oh!...")
    game_id = client.get_yugioh_game_id()
    print(f"  -> game_id = {game_id}")

    print("Recupero la lista delle espansioni Yu-Gi-Oh!...")
    expansions = client.get_expansions(game_id)
    print(f"  -> {len(expansions)} espansioni trovate")

    set_dates = load_set_dates()
    previous = load_previous_index()
    out = {}
    total = 0
    failed = reused = 0
    for i, exp in enumerate(expansions, 1):
        exp_id = exp["id"]
        exp_name = exp.get("name", str(exp_id))
        if i % 50 == 0 or i == len(expansions):
            print(f"[{i}/{len(expansions)}] ...")
        prev_exp = previous.get(str(exp_id))
        try:
            blueprints = client.get_blueprints_for_expansion(exp_id)
        except Exception as e:
            failed += 1
            old = reuse_previous(prev_exp, wanted_names)
            if old is None:
                print(f"  ! Errore sul set '{exp_name}', salto: {e}")
                continue
            # Cardtrader non risponde per questo set: teniamo le versioni
            # dell'indice precedente invece di perderle fino al prossimo lunedì
            print(f"  ! Errore sul set '{exp_name}', tengo le {len(old['blueprints'])} versioni "
                  f"dell'indice precedente: {e}")
            reused += 1
            out[str(exp_id)] = old
            total += len(old["blueprints"])
            found_names.update(normalize(bp.get("name", "")) for bp in old["blueprints"].values())
            continue

        kept = {}
        for bp in blueprints:
            if not isinstance(bp, dict) or "id" not in bp:
                continue
            name_norm = normalize(bp.get("name", ""))
            if name_norm not in wanted_names:
                continue
            found_names.add(name_norm)
            kept[str(bp["id"])] = {
                "name": bp.get("name"),
                "number": find_prop(bp, "collector_number", "card_number"),
                "rarity": find_prop(bp, "rarity"),
                "image": find_image(bp),
            }
        if kept:
            out[str(exp_id)] = {
                "name": exp_name,
                "code": (exp.get("code") or "").lower(),
                "release": release_date(exp, exp_name, set_dates, prev_exp),
                "blueprints": kept,
            }
            total += len(kept)

    missing = sorted(wanted_names - found_names)
    print("\n=== RISULTATO ===")
    print(f"Carte trovate: {len(wanted_names) - len(missing)}/{len(wanted_names)}")
    print(f"Versioni (blueprint): {total} in {len(out)} espansioni")
    if failed:
        print(f"Espansioni con errore Cardtrader: {failed} (riprese dall'indice precedente: {reused})")
    print(f"Espansioni con data di uscita: {sum(1 for e in out.values() if e.get('release'))}/{len(out)}")
    with_img = sum(1 for e in out.values() for b in e["blueprints"].values() if b.get("image"))
    print(f"Versioni con immagine: {with_img}/{total}")
    if missing:
        print("Carte NON trovate (controlla il nome esatto in inglese):")
        for m in missing:
            print(f"  - {m}")

    with open(INDEX_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "version": INDEX_VERSION,
            "fingerprint": cards_fingerprint(config),
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "missing": missing,
            "expansions": out,
        }, f, indent=1, ensure_ascii=False)
    print(f"\nSalvato in {INDEX_FILE}")


if __name__ == "__main__":
    main()
