"""
Wrapper minimale per l'API pubblica di Cardtrader (v2).
Documentazione ufficiale: https://api.cardtrader.com/docs

NOTA: gli endpoint qui sotto rispecchiano la documentazione pubblica di
Cardtrader al momento della scrittura. Se l'API restituisce 404/errori
di formato, controlla la documentazione aggiornata su api.cardtrader.com/docs
e aggiusta i path in questo file: è l'unico punto dove sono definiti.
"""
import threading
import time

import requests
import requests.adapters

BASE_URL = "https://api.cardtrader.com/api/v2"

# Parole chiave per riconoscere i giochi nella risposta di /games.
GAME_KEYWORDS = {
    "yugioh": ["yu-gi-oh", "yugioh"],
    "pokemon": ["pokemon", "pokémon"],
    "onepiece": ["one piece", "onepiece", "one-piece"],
}


def retry_after_seconds(value, default=10, cap=60):
    """Secondi da aspettare dopo un 429. Retry-After può essere un numero
    intero, decimale ("1.5") o una data HTTP: prima un valore non intero
    faceva fallire la richiesta (ValueError) invece di aspettare."""
    try:
        wait = float(value)
    except (TypeError, ValueError):
        return default
    return min(max(wait, 1.0), cap)


def product_language(product) -> str | None:
    """Lingua dell'inserzione (proprietà "yugioh_language" o simili), minuscola."""
    for k, v in (product.get("properties_hash") or {}).items():
        if "language" in k.lower() and isinstance(v, str):
            return v.lower()
    return None


class CardTraderClient:
    def __init__(self, token: str, request_delay: float = 1.05, parallel: int = 1):
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        })
        # abbastanza connessioni per le richieste in parallelo
        adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=max(parallel, 1) + 2)
        self.session.mount("https://", adapter)
        # Intervallo minimo tra l'inizio di due richieste, anche quando ne
        # partono più insieme (parallel > 1). Cardtrader: /marketplace/products
        # al massimo 10 richieste al secondo, tutte le API 200 ogni 10 secondi.
        self.request_delay = request_delay
        self._lock = threading.Lock()
        self._next_start = 0.0
        # contatori del giro (per i log e per la prova di velocità)
        self.stats = {"requests": 0, "rate_limited": 0, "server_errors": 0, "slowdowns": 0,
                      "latency": []}

    def _wait_turn(self):
        """Aspetta il proprio turno: le partenze restano distanziate di almeno
        request_delay, qualunque sia il numero di richieste in parallelo."""
        with self._lock:
            nowm = time.monotonic()
            t = max(nowm, self._next_start)
            self._next_start = t + self.request_delay
        if t > nowm:
            time.sleep(t - nowm)

    def slow_down(self, max_delay: float = 2.0):
        """Freno automatico dopo un 429: richieste due volte più distanziate
        per il resto del giro."""
        with self._lock:
            old = self.request_delay
            self.request_delay = min(old * 2, max_delay)
            self.stats["slowdowns"] += 1
        if self.request_delay != old:
            print(f"  Cardtrader chiede di rallentare: ora {1 / self.request_delay:.1f} richieste al secondo")

    def _request(self, url, params, timeout):
        self._wait_turn()
        t0 = time.monotonic()
        resp = self.session.get(url, params=params, timeout=timeout)
        with self._lock:
            self.stats["requests"] += 1
            self.stats["latency"].append(time.monotonic() - t0)
            if resp.status_code == 429:
                self.stats["rate_limited"] += 1
            elif resp.status_code >= 500:
                self.stats["server_errors"] += 1
        return resp

    def _get(self, path: str, params: dict | None = None):
        url = f"{BASE_URL}{path}"
        try:
            resp = self._request(url, params, (10, 45))
        except requests.RequestException as e:
            # connessione caduta o troppo lenta: un secondo tentativo
            print(f"  Richiesta non riuscita ({type(e).__name__}), riprovo...")
            resp = None
        if resp is None or resp.status_code >= 500:
            # errore momentaneo del server (502/503/504): riprova una volta
            time.sleep(2)
            resp = self._request(url, params, (10, 45))
        if resp.status_code == 429:
            # Troppe richieste: rallenta, aspetta e riprova una volta
            self.slow_down()
            wait = retry_after_seconds(resp.headers.get("Retry-After"))
            print(f"  Rate limit raggiunto, attendo {wait}s...")
            time.sleep(wait)
            resp = self._request(url, params, 60)
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _as_list(data):
        """Normalizza una risposta che può essere lista o dict a lista di dict."""
        if isinstance(data, dict):
            for key in ("array", "expansions", "blueprints", "games", "data"):
                if key in data and isinstance(data[key], list):
                    return data[key]
            return list(data.values())
        return data

    def get_games(self):
        """Ritorna la lista dei giochi supportati (Yu-Gi-Oh!, Magic, Pokemon, ecc.)"""
        return self._as_list(self._get("/games"))

    def get_game_id(self, game_key: str):
        """game_key: 'yugioh', 'pokemon' o 'onepiece'."""
        keywords = GAME_KEYWORDS[game_key]
        for g in self.get_games():
            if not isinstance(g, dict):
                continue
            text = f"{g.get('name', '')} {g.get('display_name', '')}".lower()
            if any(k in text for k in keywords):
                return g["id"]
        raise RuntimeError(
            f"Non trovo il gioco '{game_key}' nella risposta di /games. "
            "Controlla manualmente la risposta API per il nome esatto."
        )

    def get_yugioh_game_id(self):
        return self.get_game_id("yugioh")

    def get_expansions(self, game_id: int):
        """Ritorna tutte le espansioni/set per un gioco.
        Alcune versioni dell'API ignorano il filtro game_id: filtriamo anche qui."""
        exps = self._as_list(self._get("/expansions", params={"game_id": game_id}))
        return [e for e in exps if isinstance(e, dict) and e.get("game_id", game_id) == game_id]

    def get_blueprints_for_expansion(self, expansion_id: int):
        """Ritorna tutte le 'blueprint' (= versioni astratte di carta) di un set"""
        return self._as_list(self._get("/blueprints/export", params={"expansion_id": expansion_id}))

    @staticmethod
    def _flatten_products(data):
        """L'API restituisce un dict {blueprint_id: [inserzioni]} oppure una
        lista piatta: normalizziamo sempre a dict {blueprint_id(int): [..]}."""
        grouped = {}
        if isinstance(data, dict):
            for k, v in data.items():
                if not isinstance(v, list):
                    continue
                try:
                    key = int(k)
                except (TypeError, ValueError):
                    key = None
                for p in v:
                    bp = p.get("blueprint_id", key) if isinstance(p, dict) else key
                    grouped.setdefault(bp, []).append(p)
        elif isinstance(data, list):
            for p in data:
                if isinstance(p, dict):
                    grouped.setdefault(p.get("blueprint_id"), []).append(p)
        return grouped

    # La lingua si filtra qui e non con il parametro "language" di Cardtrader:
    # la risposta filtrata ha una sua cache, più vecchia di quella completa.
    # Misura del 30/12 su 150 versioni: la completa aveva 37 inserzioni inglesi
    # appena caricate che la filtrata non aveva ancora (al contrario solo 5).
    client_side_language = True

    def get_marketplace_products(self, blueprint_id: int, language: str | None = "en", foil: bool | None = None):
        """Inserzioni attive per UNA blueprint (lista)."""
        params = {"blueprint_id": blueprint_id}
        if language and not self.client_side_language:
            params["language"] = language
        if foil is not None:
            params["foil"] = "true" if foil else "false"
        grouped = self._flatten_products(self._get("/marketplace/products", params=params))
        products = [p for lst in grouped.values() for p in lst]
        if language and self.client_side_language:
            products = [p for p in products if product_language(p) == language.lower()]
        return products

    def get_marketplace_products_by_expansion(self, expansion_id: int, language: str | None = "en"):
        """Inserzioni attive di TUTTE le carte di un'espansione, con una sola
        richiesta. Ritorna dict {blueprint_id: [inserzioni]}.
        Molto più veloce che chiedere una blueprint alla volta."""
        params = {"expansion_id": expansion_id}
        if language and not self.client_side_language:
            params["language"] = language
        grouped = self._flatten_products(self._get("/marketplace/products", params=params))
        if language and self.client_side_language:
            grouped = {bp: [p for p in lst if product_language(p) == language.lower()]
                       for bp, lst in grouped.items()}
        return grouped
