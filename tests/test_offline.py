"""Test senza rete con Cardtrader, Telegram e Format Library finti.
Uso: python tests/test_offline.py"""
import json, os, shutil, sys, tempfile
from datetime import timedelta
from collections import Counter
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import build_card_index, monitor, telegram_bot, state  # noqa: E402

monitor.card_strip = lambda url: None   # niente scaricamenti nei test


def prod(pid, bp, eur, country="US", cond="Near Mint", rarity="Secret Rare", hub=True):
    return {"id": pid, "blueprint_id": bp, "price": {"cents": int(round(eur * 100)), "currency": "EUR"},
            "user": {"username": f"venditore{pid}", "country_code": country, "can_sell_via_hub": hub},
            "properties_hash": {"condition": cond, "yugioh_rarity": rarity, "first_edition": True}}


MARKET = {
    # vecchio set: qualsiasi rarità. Mediana 20 €; 12 € CT Zero = occasione; 8 € NON CT Zero = no
    100: {1: [prod(1, 1, 20), prod(2, 1, 21), prod(3, 1, 19), prod(4, 1, 12), prod(5, 1, 8, hub=False)]},
    # set nuovo: Common esclusa; Sangan mediana ~2,2 €: 1,40 € (−36%, risparmio 0,80) sì; 2,00 € no
    200: {2: [prod(10, 2, 2.0, rarity="Common"), prod(11, 2, 2.5, rarity="Common")],
          3: [prod(20, 3, 2.2), prod(21, 3, 2.5, cond="Played"), prod(22, 3, 2.3), prod(23, 3, 1.4), prod(24, 3, 2.0)]},
}


EVENTS = []   # ordine di richieste Cardtrader, messaggi e letture comandi


class FakeCT:
    def __init__(self, token=None, request_delay=0.0, parallel=1): pass
    def get_yugioh_game_id(self): return 4
    def get_expansions(self, gid):
        return [{"id": 100, "game_id": 4, "name": "Phantom Darkness", "code": "ptdn"},
                {"id": 200, "game_id": 4, "name": "Legendary Collection 2", "code": "lcgx"}]
    def get_blueprints_for_expansion(self, eid):
        return {100: [{"id": 1, "name": "Dark Armed Dragon", "fixed_properties": {"collector_number": "PTDN-EN019"},
                       "image": {"url": "/uploads/blueprints/image/1/dad.jpg", "show": {"url": "/uploads/blueprints/image/1/show_dad.jpg"}}}],
                200: [{"id": 2, "name": "Dark Armed Dragon"}, {"id": 3, "name": "Sangan"}]}[eid]
    def get_marketplace_products_by_expansion(self, eid, language="en"):
        return MARKET.get(eid, {})

    request_delay = 0.0

    def get_marketplace_products(self, bp, language="en"):
        EVENTS.append(("ct", bp))
        for by_bp in MARKET.values():
            if bp in by_bp:
                return by_bp[bp]
        return []


class FakeTG:
    sent = []
    def __init__(self, token, chat_id, dry_run=False):
        self.chat_id = str(chat_id)
        self.updates = []
    images = []
    buttons = []
    def send_rich(self, content, buttons=None, photo=None): return False   # tabella rifiutata: si prova il riepilogo come testo
    def send(self, text, image_url=None, buttons=None):
        EVENTS.append(("tg", text[:1]))
        FakeTG.sent.append(text)
        FakeTG.images.append(image_url)
        FakeTG.buttons.append(buttons)
        return True
    docs = []
    def send_document(self, filename, data, caption=""):
        FakeTG.docs.append((filename, data))
        return True
    def answer_button(self, cid, text):
        pass
    def get_updates(self, offset):
        EVENTS.append(("poll",))
        return [u for u in self.updates if u["update_id"] >= offset]


tmp = tempfile.mkdtemp()
shutil.copy(os.path.join(ROOT, "config.json"), tmp)
os.chdir(tmp)
cfg = json.load(open("config.json"))
cfg["cards"] = ["Dark Armed Dragon", "Sangan"]
cfg["old_expansion_codes"] = ["ptdn"]
cfg["daily_summary"]["hour"] = 0          # riepilogo subito, per il test
cfg["notifications"]["telegram_poll_seconds"] = 0  # comandi letti dopo ogni versione
json.dump(cfg, open("config.json", "w"))
build_card_index.CardTraderClient = FakeCT
build_card_index.load_set_dates = lambda: {"by_code": {"lcgx": "2008-03-18"}, "by_name": {}}
monitor.CardTraderClient = FakeCT
monitor.Telegram = FakeTG
monitor.time.sleep = lambda s: None
os.environ.update({"CARDTRADER_TOKEN": "x", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "42"})

sys.argv = ["build_card_index.py"]
build_card_index.main()

# --- 1° giro: vecchio storico in formato lista ------------------------------
json.dump(["3:22"], open("sent_alerts.json", "w"))
sys.argv = ["monitor.py"]
monitor.main()
sent = json.load(open("sent_alerts.json"))
assert set(k for k, v in sent.items() if v.get("n")) == {"1:4", "3:23"}, sent
assert "1:5" not in sent, "inserzione non CT Zero non deve essere notificata"
assert "3:24" not in sent, "2,00 € su 2,20 € non è un'occasione"
# l'occasione parte appena trovata, prima che il giro finisca di controllare le altre versioni
first_msg = next(i for i, e in enumerate(EVENTS) if e == ("tg", "🃏"))
if cfg["scan"].get("parallel_requests", 1) <= 1:
    # una richiesta alla volta: il messaggio parte prima di controllare Sangan
    assert any(e[0] == "ct" for e in EVENTS[first_msg:]), EVENTS
else:
    # richieste in parallelo: le 3 versioni partono insieme, ma il messaggio
    # parte comunque prima della fine del giro (riepiloghi)
    assert first_msg < EVENTS.index(("tg", "📊")), EVENTS
assert any(e[0] == "poll" for e in EVENTS), "i comandi Telegram vanno letti anche durante il giro"
msgs = [m for m in FakeTG.sent if m.startswith("🃏")]
assert len(msgs) == 1 and "Dark Armed Dragon" in msgs[0], msgs   # Sangan (1,40 €) va nel riepilogo economiche
digest = [m for m in FakeTG.sent if m.startswith("🪙")]
assert len(digest) == 1 and "Sangan" in digest[0] and "1,40 €" in digest[0], FakeTG.sent
assert any(m.startswith("📊") for m in FakeTG.sent), "manca il riepilogo"
assert FakeTG.images[0] == "https://www.cardtrader.com/uploads/blueprints/image/1/show_dad.jpg", FakeTG.images
assert FakeTG.buttons[0] == [("✅ Comprata", "b:1:4"), ("🔕 Silenzia 7 gg", "m:1")], FakeTG.buttons
assert sent["1:4"]["c"] == "NM" and sent["1:4"]["sl"] == "venditore4" and sent["1:4"]["fe"] is True
hist = json.load(open("price_history.json"))
assert hist["1:1st"][state.today()] == 1900
print(msgs[0], "\n")

# --- 2° giro: niente doppioni; ribasso di un'inserzione già notificata ------
FakeTG.sent = []
MARKET[100][1][3] = prod(4, 1, 10)          # da 12 € a 10 € (−17%)
monitor.main()
msgs = [m for m in FakeTG.sent if m.startswith("🃏")]
assert len(msgs) == 1 and "Ribassata: prima era 12,00 €" in msgs[0], FakeTG.sent
assert not any(m.startswith("📊") for m in FakeTG.sent), "riepilogo già inviato oggi"

# --- storico: riferimento dalle settimane precedenti ------------------------
series = {(state.now() - timedelta(days=i)).date().isoformat(): 1500 for i in range(1, 10)}
assert monitor.history_reference(series, 7) == 15.0
assert monitor.history_reference(dict(list(series.items())[:3]), 7) is None

# --- comandi Telegram -------------------------------------------------------
bs = state.load_bot_state()
sa = state.load_sent_alerts()
c = json.load(open("config.json"))
r, ch = telegram_bot.handle_command("/sconto 40", c, bs, sa); assert bs["overrides"]["discount_below_average_pct"] == 40
r, ch = telegram_bot.handle_command("/pausa", c, bs, sa); assert bs["paused"]
r, ch = telegram_bot.handle_command("/aggiungi Jinzo", c, bs, sa); assert ch and "Jinzo" in c["cards"]
r, ch = telegram_bot.handle_command("/rimuovi sangan", c, bs, sa); assert ch and "Sangan" not in c["cards"]
assert "Sangan" in c["format_library"]["excluded_cards"]
r, ch = telegram_bot.handle_command("/oggi", c, bs, sa); assert "Dark Armed Dragon" in r, r
r, ch = telegram_bot.handle_command("/stato", c, bs, sa); assert "in pausa" in r and "40%" in r
tg = FakeTG("t", "42")
tg.updates = [{"update_id": 5, "message": {"chat": {"id": 999}, "text": "/pausa"}},     # altra chat: ignorato
              {"update_id": 6, "message": {"chat": {"id": 42}, "text": "/riprendi"}}]
FakeTG.sent = []
telegram_bot.process_commands(tg, c, bs, sa)
assert bs["telegram_offset"] == 7 and not bs["paused"] and len(FakeTG.sent) == 1
print("MONITOR E COMANDI OK")

# --- ricostruzione dell'indice con Cardtrader o YGOPRODeck giù per un set:
# si tengono le versioni e le date dell'indice precedente invece di perderle
_cwd = os.getcwd()
_d = tempfile.mkdtemp()
os.chdir(_d)
json.dump({"cards": ["Dark Armed Dragon", "Sangan"]}, open("config.json", "w"))
json.dump({"version": build_card_index.INDEX_VERSION, "fingerprint": "vecchia", "expansions": {
    "100": {"name": "Phantom Darkness", "code": "ptdn", "release": "2008-02-15",
            "blueprints": {"1": {"name": "Dark Armed Dragon"}, "77": {"name": "Carta tolta"}}},
    "200": {"name": "Legendary Collection 2", "code": "lcgx", "release": "2011-04-11", "blueprints": {}}}},
    open("cards_index.json", "w"))
_orig_bp, _orig_dates = FakeCT.get_blueprints_for_expansion, build_card_index.load_set_dates
def _bp_100_down(self, eid):
    if eid == 100:
        raise RuntimeError("503 Service Unavailable")
    return _orig_bp(self, eid)
FakeCT.get_blueprints_for_expansion = _bp_100_down
build_card_index.load_set_dates = lambda: {}   # YGOPRODeck non risponde
os.environ.setdefault("CARDTRADER_TOKEN", "finto")
sys.argv = ["build_card_index.py"]
build_card_index.main()
_idx = json.load(open("cards_index.json"))
assert set(_idx["expansions"]["100"]["blueprints"]) == {"1"}, _idx["expansions"]["100"]   # solo carte in lista
assert _idx["expansions"]["100"]["release"] == "2008-02-15"
assert _idx["expansions"]["200"]["release"] == "2011-04-11"   # data presa dall'indice precedente
assert _idx["missing"] == [], _idx["missing"]
# senza indice precedente il set in errore viene saltato come prima
os.remove("cards_index.json")
build_card_index.main()
_idx = json.load(open("cards_index.json"))
assert "100" not in _idx["expansions"] and _idx["expansions"]["200"]["release"] is None
FakeCT.get_blueprints_for_expansion, build_card_index.load_set_dates = _orig_bp, _orig_dates
os.chdir(_cwd)
shutil.rmtree(_d, ignore_errors=True)
print("INDICE CON SET IN ERRORE OK")

# --- Format Library finto -----------------------------------------------
import update_card_list  # noqa: E402


class FakeResp:
    def __init__(self, data): self.data, self.status_code = data, 200
    def raise_for_status(self): pass
    def json(self): return self.data


class FakeSession:
    headers = {}
    def get(self, url, params=None, timeout=None):
        if url.endswith("/decks"):
            page = params["page"]
            assert params["filter"].endswith(",origin:eq:event")
            n = 100 if page == 1 else 30
            base = 1000 if "Goat" in params["filter"] else 0
            return FakeResp([{"id": base + (page - 1) * 100 + i + 1} for i in range(n)])
        deck_id = int(url.rsplit("/", 1)[1])
        main = [{"name": "Dark Armed Dragon"}] * 2 + [{"name": "Sangan"}]
        if deck_id > 1000:  # mazzi "Goat"
            main = [{"name": "Sangan"}, {"name": "Black Luster Soldier - Envoy of the Beginning"}]
        if deck_id % 2:
            main += [{"name": "Rara"}] * 3
        return FakeResp({"main": main, "extra": [{"name": "Stardust Dragon"}], "side": []})


update_card_list.REQUEST_DELAY = 0
update_card_list.requests.Session = FakeSession
cfg = json.load(open("config.json"))
cfg["format_library"] = {"format": "Edison", "top_n": 3, "max_decks": 400,
                         "extra_cards": ["Carta Mia"], "excluded_cards": ["Sangan"]}
json.dump(cfg, open("config.json", "w"))
update_card_list.main()
cfg = json.load(open("config.json"))
assert cfg["cards"] == ["Dark Armed Dragon", "Stardust Dragon", "Rara", "Carta Mia"], cfg["cards"]
stats = json.load(open("format_library_stats.json"))
ed = stats["formats"]["Edison"]
assert ed["decks_read"] == 130 and ed["ranking"][0] == {"name": "Dark Armed Dragon", "decks": 130, "copies": 260}
assert monitor.load_popularity()["Dark Armed Dragon"] == [("Edison", 1)]
assert not build_card_index.index_is_current(cfg)   # lista cambiata -> l'indice va rifatto
print("FORMAT LIBRARY OK")

# --- riferimento per condizione, quasi occasioni, desideri -----------------
settings = {"discount": 30, "min_saving": 0.5, "ct_zero_only": True, "min_listings": 3,
            "countries": set(), "deal_countries": {"US", "CA"}, "old_expansion_codes": {"ptdn"},
            "allowed_rarities": {"secret rare"}, "trim_pct": 0.1, "min_condition_rank": 3,
            "min_history_days": 7, "renotify_pct": 10, "near_min": 20}
exp = {"name": "Phantom Darkness", "code": "ptdn",
       "blueprints": {"1": {"name": "Dark Armed Dragon", "number": "PTDN-EN019", "rarity": "Secret Rare"}}}
products = {1: [prod(1, 1, 20), prod(2, 1, 21), prod(3, 1, 22),                       # NM ~21
                prod(4, 1, 12, cond="Moderately Played"), prod(5, 1, 13, cond="Moderately Played"),
                prod(6, 1, 12.5, cond="Moderately Played"),                          # MP ~12,5: nessuna occasione
                prod(7, 1, 15.5),                                                    # NM −26%: quasi occasione
                prod(8, 1, 9, cond="Slightly Played")]}                              # SP sola: niente riferimento
stats = {"listings": 0, "ct_zero": 0}
wl = {"dark armed dragon": {"name": "Dark Armed Dragon", "max": 13, "since": "x"}}
found = monitor.check_expansion(exp, products, settings, {}, {}, stats, wl)
assert found == {}, found                       # le MP a 12 € non sono occasioni contro le MP
assert [n["price"] for n in stats["near"]] == [15.5], stats["near"]
wish = stats["wishes"]["Dark Armed Dragon"]
assert sorted(h["price"] for h in wish) == [9, 12, 12.5, 13], wish   # tutte quelle fino a 13 €
products[1].append(prod(9, 1, 13.0))           # NM a 13 € contro mediana NM: −38%
found = monitor.check_expansion(exp, products, settings, {}, {}, {"listings": 0, "ct_zero": 0}, {})
d = found["Dark Armed Dragon"][0]
assert d["alert_key"] == "1:9" and d["ref_condition"] == "NM", d
print(monitor.format_wish_message("Dark Armed Dragon", wish).splitlines()[:2])
summary = monitor.build_daily_summary({"expansions": {}}, {}, {}, {"min_reference_eur": 2, "move_pct": 25, "max_lines": 10},
                                      stats["near"], settings)
assert "Quasi occasioni" in summary and "15,50 €" in summary, summary
# riepilogo pieno (10 salite, 10 discese, 10 quasi occasioni con nomi lunghi): sta nel limite di Telegram
_lname = "Gladiator Beast Heraklinos dal nome molto lungo"
_idx = {"expansions": {"1": {"name": "Legendary Duelists: espansione dal nome lungo", "blueprints": {
    str(i): {"name": f"{_lname} {i}", "rarity": "Ultimate Rare"} for i in range(20)}}}}
_d0, _d7 = state.today(), (state.now() - timedelta(days=7)).date().isoformat()
_hist = {f"{i}:1st": {_d7: 1000, _d0: (2000 if i < 10 else 500)} for i in range(20)}
_near = [dict(stats["near"][0], name=f"{_lname} {i}", expansion="Legendary Duelists: espansione dal nome lungo",
              url=f"https://www.cardtrader.com/en/cards/{900000 + i}") for i in range(10)]
_scfg = {"min_reference_eur": 2, "move_pct": 25, "max_lines": 10}
_full = monitor._summary_text(_idx, _hist, {}, _scfg, _near, settings)
_fit = monitor.build_daily_summary(_idx, _hist, {}, _scfg, _near, settings)
assert len(_full) > 4096 and len(_fit) <= monitor.SUMMARY_MAX_CHARS and "Quasi occasioni" in _fit, (len(_full), len(_fit))

# --- comandi lista desideri / scadenza ---------------------------------------
c = json.load(open("config.json")); bs = state.load_bot_state(); wl2 = {}
r, ch = telegram_bot.handle_command("/voglio Dark Armed Dragon 15,50", c, bs, {}, wl2)
assert wl2["dark armed dragon"]["max"] == 15.5 and not ch, r
r, ch = telegram_bot.handle_command("/voglio Nuova Carta 3", c, bs, {}, wl2)
assert ch and "Nuova Carta" in c["cards"]
r, ch = telegram_bot.handle_command("/desideri", c, bs, {}, wl2); assert "15,50 €" in r
r, ch = telegram_bot.handle_command("/nonvoglio nuova carta", c, bs, {}, wl2); assert "nuova carta" not in wl2
r, ch = telegram_bot.handle_command("/scadenza 2026-11-25", c, bs, {}, wl2); assert bs["cron_token_expires"] == "2026-11-25"

# --- salute ------------------------------------------------------------------
bs = {"last_run_at": (state.now() - timedelta(minutes=95)).isoformat(),
      "cron_token_expires": (state.now() + timedelta(days=3)).date().isoformat()}
msgs = monitor.health_messages(bs, {"max_gap_minutes": 60, "token_warning_days": 7})
assert len(msgs) == 2 and "fermo per 1 h 35 min" in msgs[0] and "tra 3 giorni" in msgs[1], msgs
bs = {"last_run_at": (state.now() - timedelta(minutes=16)).isoformat()}
assert monitor.health_messages(bs, {"max_gap_minutes": 60}) == []
print("CONDIZIONI, DESIDERI, SALUTE OK")

# --- più formati ------------------------------------------------------------
cfg = json.load(open("config.json"))
cfg["format_library"] = {"formats": [{"format": "Edison", "top_n": 2}, {"format": "Goat", "top_n": 2}],
                         "max_decks": 400, "extra_cards": [], "excluded_cards": []}
json.dump(cfg, open("config.json", "w"))
update_card_list.main()
cfg = json.load(open("config.json"))
assert cfg["cards"] == ["Dark Armed Dragon", "Sangan", "Black Luster Soldier - Envoy of the Beginning"], cfg["cards"]
pop = monitor.load_popularity()
assert pop["Sangan"] == [("Edison", 2), ("Goat", 2)], pop
msg = monitor.format_message("Sangan", [{"price": 1, "ref": 2, "discount": 50, "ref_is_history": False, "n_listings": 3,
        "expansion": "X", "number": None, "rarity": None, "condition": "Near Mint", "first_edition": None,
        "seller": "s", "country": "US", "cheaper_than": None, "url": "u"}], pop["Sangan"])
assert "⭐ n° 2 in Edison · n° 2 in Goat" in msg, msg
print("PIÙ FORMATI OK")

# --- set vecchi riconosciuti dalla data di uscita ----------------------------
st = {"old_expansion_codes": set(), "old_sets_until": "2013-02-22"}
assert monitor.is_old_expansion({"code": "srl", "release": "2002-10-20"}, st)
assert monitor.is_old_expansion({"code": "abyr", "release": "2013-02-15"}, st)
assert not monitor.is_old_expansion({"code": "cblz", "release": "2013-05-10"}, st)
assert not monitor.is_old_expansion({"code": "xxx"}, st)
print("SET VECCHI OK")

# --- riferimento stimato per SP/MP con poche copie, occasioni 🔥 -------------
settings2 = dict(settings, fallback_factors={"SP": 0.85, "MP": 0.70})
exp2 = {"name": "Phantom Darkness", "code": "ptdn",
        "blueprints": {"1": {"name": "Dark Armed Dragon", "number": "PTDN-EN019", "rarity": "Secret Rare"}}}
prods2 = {1: [prod(1, 1, 40), prod(2, 1, 41), prod(3, 1, 42),            # NM ~41
              prod(4, 1, 20, cond="Slightly Played"),                    # SP unica: rif. 41*0.85 ≈ 34,85 → −43%
              prod(5, 1, 27, cond="Moderately Played")]}                 # MP unica: rif. 41*0.70 = 28,7 → −6%: no
f2 = monitor.check_expansion(exp2, prods2, settings2, {}, {}, {"listings": 0, "ct_zero": 0}, {})
d2 = f2["Dark Armed Dragon"]
assert [x["alert_key"] for x in d2] == ["1:4"] and d2[0]["ref_condition"].startswith("stimata"), d2
msg = monitor.format_message("Dark Armed Dragon", d2, None, big_saving=10)
assert msg.startswith("🔥") and "Risparmi 14,85 €" in msg and "rif. stimata da NM −15%" in msg, msg
assert monitor.format_message("Dark Armed Dragon", d2, None, big_saving=20).startswith("🃏")
print(msg.splitlines()[0], "|", msg.splitlines()[3], "|", msg.splitlines()[4])
print("STIMA SP/MP E 🔥 OK")

# --- caso D.D. Crow STON: 1ª ed. con poche copie per condizione e niente NM ---
exp3 = {"name": "Strike of Neos", "code": "ston", "release": "2007-02-24",
        "blueprints": {"82048": {"name": "D.D. Crow", "number": "024", "rarity": "Rare"}}}
prods3 = {82048: [prod(1, 82048, 4.90, cond="Moderately Played"),       # MillhavenTCG
                  prod(2, 82048, 8.15, cond="Moderately Played"),
                  prod(3, 82048, 25.40, cond="Slightly Played"),
                  prod(4, 82048, 5.21, cond="Poor")]}
f3 = monitor.check_expansion(exp3, prods3, dict(settings2, discount=20), {}, {}, {"listings": 0, "ct_zero": 0}, {})
d3 = f3["D.D. Crow"]
assert [x["alert_key"] for x in d3] == ["82048:1"], d3      # 4,90 vs rif. MP 8,15 → −40%
assert round(d3[0]["ref"], 2) == 8.15 and d3[0]["ref_condition"].startswith("stimata da tutte"), d3
print(monitor.format_message("D.D. Crow", d3, None).splitlines()[3])
print("D.D. CROW OK")

# --- caso Miracle Fusion CRV: MP a 1,25 €, una NM e due Poor ------------------
exp4 = {"name": "Cybernetic Revolution", "code": "crv", "release": "2005-08-11",
        "blueprints": {"80102": {"name": "Miracle Fusion", "number": "039", "rarity": "Rare"}}}
prods4 = {80102: [prod(1, 80102, 1.25, cond="Moderately Played"),          # MillhavenTCG
                  prod(2, 80102, 1.39, cond="Poor"), prod(3, 80102, 3.71, cond="Poor"),
                  dict(prod(4, 80102, 5.60, country="IT", hub=False))]}
s4 = dict(settings2, discount=20, ref_only_factors={"PL": 0.55, "PO": 0.40})
f4 = monitor.check_expansion(exp4, prods4, s4, {}, {}, {"listings": 0, "ct_zero": 0}, {})
d4 = f4["Miracle Fusion"]
assert [x["alert_key"] for x in d4] == ["80102:1"], d4
print(monitor.format_message("Miracle Fusion", d4, None).splitlines()[3])
# senza le Poor come riferimento non c'era nessun riferimento
assert monitor.check_expansion(exp4, prods4, dict(s4, ref_only_factors={}), {}, {}, {"listings": 0, "ct_zero": 0}, {}) == {}
print("MIRACLE FUSION OK")

# --- caso Malicious Edge DP06: unica copia in 1ª edizione, SP a 4,62 € --------
def prod_ed(pid, bp, eur, first, **kw):
    p = prod(pid, bp, eur, **kw)
    p["properties_hash"]["first_edition"] = first
    return p
exp5 = {"name": "Duelist Pack: Jaden Yuki 3", "code": "dp06", "release": "2007-06-20",
        "blueprints": {"500": {"name": "Evil HERO Malicious Edge", "number": "006", "rarity": "Super Rare"}}}
prods5 = {500: [prod_ed(1, 500, 4.62, True, cond="Slightly Played"),         # Alphastrikegames
                prod_ed(2, 500, 5.16, False), prod_ed(3, 500, 12.2, False, country="IT"),
                prod_ed(4, 500, 7.13, False, cond="Moderately Played", country="IT"),
                prod_ed(5, 500, 7.45, False, cond="Moderately Played", country="BE"),
                prod_ed(6, 500, 9.14, False, cond="Slightly Played", country="IT"),
                prod_ed(7, 500, 3.37, False, cond="Slightly Played", country="IS", hub=False)]}
f5 = monitor.check_expansion(exp5, prods5, s4, {}, {}, {"listings": 0, "ct_zero": 0}, {})
d5 = [x for x in f5.get("Evil HERO Malicious Edge", []) if x["alert_key"] == "500:1"]
assert d5 and d5[0]["ref_condition"].startswith("stimata dalle Unlimited"), f5
print(monitor.format_message("Evil HERO Malicious Edge", d5, None).splitlines()[3])
print("MALICIOUS EDGE OK")

# --- NM con poche copie: riferimento "equivalente NM", non la mediana grezza --
# Caso reale 28/12: Moray of Greed SOVR Unlimited, Anonymous Bards (US, CT Zero)
# NM a 5,75 €; le altre copie in inglese sono SP (7,11, 7,11, 10,05). Prima il
# riferimento della NM era la mediana grezza 7,11 € (quasi tutta SP): −19%,
# sotto la soglia del 20%, nessun avviso.
exp_m = {"name": "Stardust Overdrive", "code": "sovr", "release": "2009-11-01",
         "blueprints": {"75114": {"name": "Moray of Greed", "number": "058", "rarity": "Common"}}}
prods_m = {75114: [prod_ed(1, 75114, 5.75, False, rarity="Common"),
                   prod_ed(2, 75114, 7.11, False, cond="Slightly Played", country="DE", rarity="Common"),
                   prod_ed(3, 75114, 7.11, False, cond="Slightly Played", country="DE", rarity="Common"),
                   prod_ed(4, 75114, 10.05, False, cond="Slightly Played", country="IT", rarity="Common")]}
s_m = dict(s4, discount=20, min_saving=0.10)
hist_m = {"75114:unl": {(monitor.now() - monitor.timedelta(days=i)).date().isoformat(): 711 for i in range(1, 10)}}
f_m = monitor.check_expansion(exp_m, prods_m, s_m, {}, hist_m, {"listings": 0, "ct_zero": 0}, {})
d_m = f_m.get("Moray of Greed", [])
assert [x["alert_key"] for x in d_m] == ["75114:1"], f_m
assert d_m[0]["ref"] > 8 and d_m[0]["discount"] >= 30 and "tutte le condizioni" in d_m[0]["ref_condition"], d_m
# NM con almeno 3 copie NM: mediana delle ALTRE NM (8,0 8,2 8,4 -> 8,2)
prods_m2 = {75114: [prod_ed(i, 75114, p, False, rarity="Common") for i, p in enumerate([8.0, 8.2, 8.4, 6.0], 1)]}
f_m2 = monitor.check_expansion(exp_m, prods_m2, s_m, {}, {}, {"listings": 0, "ct_zero": 0}, {})
assert f_m2["Moray of Greed"][0]["ref_condition"] == "NM" and f_m2["Moray of Greed"][0]["ref"] == 8.2, f_m2
print("RIFERIMENTO NM CON POCHE COPIE OK")

# --- confronto con le ALTRE copie: il prezzo dell'inserzione non abbassa il suo riferimento
# Caso reale 30/12: Cyber Dragon Collector's Tins 2006 Secret Rare Unlimited SP,
# GameNation (CA) a 16,09 €. Altre SP in inglese: 19,67, 25,45, 40,49 €; storico SP 25,40 €.
# Con la sua copia nella mediana il riferimento era 19,67 € (−18%, niente avviso);
# confrontata con le altre è 25,40 € (−37%).
exp_c = {"name": "Collector's Tins 2006", "code": "ct03", "release": "2006-08-01",
         "blueprints": {"66155": {"name": "Cyber Dragon", "number": "002", "rarity": "Secret Rare"}}}
prods_c = {66155: [prod_ed(1, 66155, 16.09, False, cond="Slightly Played", country="CA"),
                   prod_ed(2, 66155, 19.67, False, cond="Slightly Played"),
                   prod_ed(3, 66155, 25.45, False, cond="Slightly Played"),
                   prod_ed(4, 66155, 40.49, False, cond="Slightly Played", country="IT")]}
hist_c = {"66155:unl:SP": {(monitor.now() - monitor.timedelta(days=i)).date().isoformat(): 2540 for i in range(1, 10)}}
f_c = monitor.check_expansion(exp_c, prods_c, s_m, {}, hist_c, {"listings": 0, "ct_zero": 0}, {})
d_c = {x["alert_key"]: x for x in f_c.get("Cyber Dragon", [])}
assert "66155:1" in d_c and d_c["66155:1"]["ref"] == 25.4 and d_c["66155:1"]["discount"] == 37, f_c
# 19,67 contro le altre (16,09 25,45 40,49 -> 25,45; storico 25,40): −23%, era un'occasione anche prima
assert d_c["66155:2"]["discount"] == 23, d_c
print("CONFRONTO CON LE ALTRE COPIE OK")

# --- lingua filtrata dal bot, non da Cardtrader (la risposta filtrata è più vecchia)
import cardtrader_api
class _R:
    status_code = 200
    headers = {}
    def __init__(self, data): self._d = data
    def raise_for_status(self): pass
    def json(self): return self._d
class _S:
    def __init__(self): self.params = None
    def get(self, url, params=None, timeout=None):
        self.params = params
        mk = lambda i, lang: {"id": i, "blueprint_id": 9, "properties_hash": ({"yugioh_language": lang} if lang else {})}
        return _R({"9": [mk(1, "en"), mk(2, "it"), mk(3, "EN"), mk(4, None)]})
    def mount(self, *a): pass
# (una prova precedente sostituisce requests.Session: qui serve quella vera)
_sess = cardtrader_api.requests.Session
cardtrader_api.requests.Session = cardtrader_api.requests.sessions.Session
try:
    cl = cardtrader_api.CardTraderClient("t", request_delay=0)
finally:
    cardtrader_api.requests.Session = _sess
cl.session = _S()
got = cl.get_marketplace_products(9, language="en")
assert "language" not in cl.session.params and [p["id"] for p in got] == [1, 3], (cl.session.params, got)
assert len(cl.get_marketplace_products(9, language=None)) == 4
print("LINGUA FILTRATA DAL BOT OK")

# --- ordine dei controlli carta per carta -----------------------------------
import time as _t
idx_q = {"expansions": {"1": {"name": "A", "blueprints": {
    "10": {"name": "Carta Popolare"}, "11": {"name": "Carta Qualsiasi"},
    "12": {"name": "Carta Desiderata"}, "13": {"name": "Carta Vuota"}, "14": {"name": "Mai Vista"}}}}}
now_t = _t.time()
st_q = {"last": {"10": now_t - 600, "11": now_t - 1200, "12": now_t - 600, "13": now_t - 3000},
        "count": {"10": 5, "11": 5, "12": 5, "13": 0}}
pop_q = {"Carta Popolare": [("Edison", 10)]}
wl_q = {"carta desiderata": {"name": "Carta Desiderata", "max": 1}}
order = [b for _, b in monitor.scan_queue(idx_q, st_q, pop_q, wl_q, {})]
# mai vista prima; poi desiderata (600 s × 4), popolare e qualsiasi a pari (600×3 = 1800 contro 1200×1)...
assert order[0] == "14" and order[1] == "12" and order[2] == "10", order
assert order.index("13") > order.index("11"), order   # vuota: 3000 × 0,4 = 1200, pari con l'altra ma dopo
print("CODA CONTROLLI OK")

# --- stato dei controlli: valore e inserzioni nuove --------------------------
sst = {"last": {}, "count": {}}
t0 = 1_000_000
monitor.update_scan_state(sst, "7", [prod(100, 7, 1.0), prod(101, 7, 1.2), prod(102, 7, 1.5), prod(103, 7, 9.0)], t0)
assert sst["val"]["7"] == 9.0 and sst["maxid"]["7"] == 103 and "7" not in sst.get("act", {})
monitor.update_scan_state(sst, "7", [prod(100, 7, 1.0), prod(104, 7, 1.1), prod(105, 7, 1.3)], t0 + 3600)
assert sst["act"]["7"] == 0.6 and sst["maxid"]["7"] == 105 and sst["val"]["7"] == 1.3, sst   # 2 nuove in 1 h
# valore basso: controllata molto meno, salvo lista desideri; attività: controllata di più
idx_v = {"expansions": {"1": {"name": "A", "blueprints": {"20": {"name": "Economica"}, "21": {"name": "Normale"},
                                                           "22": {"name": "Vivace"}}}}}
st_v = {"last": {"20": now_t - 3600, "21": now_t - 1200, "22": now_t - 600}, "count": {"20": 5, "21": 5, "22": 5},
        "val": {"20": 1.0, "21": 8.0, "22": 8.0}, "act": {"22": 1.0}}
order = [b for _, b in monitor.scan_queue(idx_v, st_v, {}, {}, {}, low_value_eur=2.0)]
assert order == ["22", "21", "20"], order        # 600×3=1800 > 1200 > 3600×0,15=540
order = [b for _, b in monitor.scan_queue(idx_v, st_v, {}, {"economica": {}}, {}, low_value_eur=2.0)]
assert order[0] == "20", order                  # in lista desideri: 3600×4
print("PRIORITÀ PER VALORE E ATTIVITÀ OK")

d_new = dict(d2[0], new=True)
assert "🆕 Appena messa in vendita" in monitor.format_message("Dark Armed Dragon", [d_new], None)
assert "🆕" not in monitor.format_message("Dark Armed Dragon", [dict(d2[0], new=False)], None)
r, _ = telegram_bot.handle_command("/stato", json.load(open("config.json")), state.load_bot_state(), {}, {})
assert "Versioni controllate nell'ultima ora" in r, r
print("🆕 E /stato OK")

# --- desideri e copie nuove (sconto 0) non contano come occasioni del giorno
_d = state.today()
_sa = {"1:10": {"p": 500, "d": _d, "n": "Jinzo", "s": 40},
       "w:2:20": {"p": 300, "d": _d, "n": "Sangan", "s": 0},
       "n:3:30": {"p": 900, "d": _d, "n": "Goyo Guardian", "s": 0},
       "4:40": {"p": None, "d": _d}}  # vecchio formato: non conta
_deals, _others = state.alerts_of_day(_sa, _d)
assert len(_deals) == 1 and len(_others) == 2
r, _ = telegram_bot.handle_command("/oggi", json.load(open("config.json")), state.load_bot_state(), _sa, {})
assert "(1 in totale)" in r and "Sangan" not in r and "Goyo" not in r, r
r, _ = telegram_bot.handle_command("/stato", json.load(open("config.json")), state.load_bot_state(), _sa, {})
assert "Occasioni notificate oggi: 1 (più 2 desideri e copie nuove)" in r, r
_sum = monitor.build_daily_summary({"expansions": {}}, {}, _sa, json.load(open("config.json"))["daily_summary"])
assert "Occasioni notificate oggi: 1 (dettagli con /oggi) · desideri e copie nuove: 2" in _sum, _sum
print("OCCASIONI DEL GIORNO SENZA DESIDERI E COPIE NUOVE OK")

# --- riepilogo economiche, attesa tra messaggi della stessa carta, silenziate --
def deal(key, price, ref, card="X", **kw):
    return dict({"alert_key": key, "price": price, "ref": ref, "discount": round((1 - price / ref) * 100),
                 "expansion": "Set", "condition": "Near Mint", "url": "u", "card": card}, **kw)
pend = {"cheap": {}, "held": {}}
bs_n = {"card_last_msg": {"Dark Hole": 1000}, "silenced": {"rescue cat": "2999-01-01"}}
notif = {"cheap_below_eur": 1.5, "card_cooldown_min": 180}
deals_n = {"Dark Hole": [deal("9:1", 3.0, 5.0), deal("9:2", 0.5, 1.0), deal("9:3", 20.0, 40.0)],
           "Mirror Force": [deal("8:1", 4.0, 6.0)], "Rescue Cat": [deal("7:1", 4.0, 6.0)]}
plan = monitor.plan_notifications(deals_n, pend, bs_n, notif, 10, 1000 + 600)
assert sorted(plan) == ["Dark Hole", "Mirror Force"], plan
# durante l'attesa parte solo per la 🔥, e nello stesso messaggio va anche la trattenuta
assert [x["alert_key"] for x in plan["Dark Hole"]] == ["9:3", "9:1"], plan
assert list(pend["cheap"]) == ["9:2"] and list(pend["held"]["Dark Hole"]) == ["9:1"], pend
# senza 🔥 la trattenuta aspetta la fine dell'attesa, poi parte da sola
assert monitor.plan_notifications({"Dark Hole": [deal("9:5", 3.0, 5.0)]}, pend, bs_n, notif, 10, 1700) == {}
plan2 = monitor.plan_notifications({}, pend, bs_n, notif, 10, 1000 + 180 * 60 + 1)
assert sorted(x["alert_key"] for x in plan2["Dark Hole"]) == ["9:1", "9:5"], plan2
# venduta nel frattempo (versione ricontrollata e inserzione sparita): tolta
monitor.clean_pending(pend, {"9": {"1"}}, 2000, 24)
assert pend["cheap"] == {} and "9:1" in pend["held"]["Dark Hole"], pend
# limite di messaggi raggiunto o Telegram che rifiuta: le occasioni non mandate
# restano in attesa e partono al prossimo invio (prima si perdevano)
class TgFinto:
    def __init__(self, ok=True, rich=False): self.ok, self.rich, self.sent = ok, rich, []
    def send_rich(self, content, buttons=None, photo=None):
        if self.rich: self.sent.append(content)
        return self.rich
    def send(self, text, image_url=None, buttons=None):
        if self.ok: self.sent.append(text)
        return self.ok
def dl(key, price, ref):
    return deal(key, price, ref, number=None, rarity=None, ref_is_history=False, n_listings=5,
                cheaper_than=None, first_edition=True, seller="s", country="US", image=None)
cfg_l = {"notifications": {"max_messages_per_run": 1, "card_cooldown_min": 180, "cheap_below_eur": 1.5},
         "deal_criteria": {"big_saving_eur": 10}}
pend_l, sa_l, bs_l = {"cheap": {}, "held": {}}, {}, {"paused": False}
tg_l = TgFinto()
nt = monitor.Notifier(tg_l, cfg_l, bs_l, sa_l, pend_l, {}, True)
nt.flush({"Dark Hole": [dl("9:1", 3.0, 6.0)], "Mirror Force": [dl("8:1", 4.0, 6.0)]}, {}, {})
assert len(tg_l.sent) == 1 and "9:1" in sa_l, (tg_l.sent, sa_l)
assert "8:1" in pend_l["held"]["Mirror Force"] and "8:1" not in sa_l, pend_l
nt2 = monitor.Notifier(tg_l, cfg_l, bs_l, sa_l, pend_l, {}, True)   # giro dopo
nt2.flush({}, {}, {})
assert len(tg_l.sent) == 2 and "8:1" in sa_l and "Mirror Force" not in pend_l["held"], (pend_l, sa_l)
# Telegram rifiuta: niente segnato come mandato, tutto in attesa (anche la 🔥)
pend_f, sa_f = {"cheap": {}, "held": {}}, {}
bs_f = {"paused": False, "card_last_msg": {"Dark Hole": int(__import__("time").time())}}
monitor.Notifier(TgFinto(ok=False), cfg_l, bs_f, sa_f, pend_f, {}, True).flush(
    {"Dark Hole": [dl("9:3", 20.0, 40.0)]}, {}, {})
assert sa_f == {} and "9:3" in pend_f["held"]["Dark Hole"], pend_f
# la 🔥 trattenuta parte subito anche se la carta è in attesa
tg_ok = TgFinto()
monitor.Notifier(tg_ok, cfg_l, bs_f, sa_f, pend_f, {}, True).flush({}, {}, {})
assert len(tg_ok.sent) == 1 and "9:3" in sa_f, (tg_ok.sent, pend_f)
print("OCCASIONI NON MANDATE: RESTANO IN ATTESA OK")
# più di 5 occasioni sulla stessa carta: partono subito in più messaggi; se il
# limite del giro ferma il secondo, si segnano come mandate solo le 5 mostrate
# e le altre restano in attesa
cfg_7 = {"notifications": {"max_messages_per_run": 5, "card_cooldown_min": 180, "cheap_below_eur": 1.5},
         "deal_criteria": {"big_saving_eur": 100}}
sa_7, tg_7 = {}, TgFinto()
seven = [dl(f"7:{i}", 5.0 + i * 0.1, 10.0) for i in range(7)]
monitor.Notifier(tg_7, cfg_7, {"paused": False}, sa_7, {"cheap": {}, "held": {}}, {}, True).flush(
    {"Jinzo": seven}, {}, {})
assert len(tg_7.sent) == 2 and "5 occasioni" in tg_7.sent[0] and "2 occasioni" in tg_7.sent[1], tg_7.sent   # subito, in due messaggi
assert sorted(sa_7) == [f"7:{i}" for i in range(7)], sorted(sa_7)
sa_7, tg_7, pend_7 = {}, TgFinto(), {"cheap": {}, "held": {}}
monitor.Notifier(tg_7, {**cfg_7, "notifications": dict(cfg_7["notifications"], max_messages_per_run=1)},
                 {"paused": False}, sa_7, pend_7, {}, True).flush({"Jinzo": seven}, {}, {})
assert len(tg_7.sent) == 1 and sorted(sa_7) == [f"7:{i}" for i in range(5)], sorted(sa_7)
assert sorted(pend_7["held"]["Jinzo"]) == ["7:5", "7:6"], pend_7
print("OLTRE LE 5 MOSTRATE: NON SEGNATE OK")
# --- riepilogo economiche: niente carte silenziate e rispetto del limite di messaggi
cfg_d = {"notifications": {"max_messages_per_run": 1, "cheap_digest_every_min": 0},
         "deal_criteria": {"big_saving_eur": 10}}
pend_d = {"cheap": {"6:1": dl("6:1", 0.5, 1.0) | {"card": "Rescue Cat"},
                    "6:2": dl("6:2", 0.6, 1.2) | {"card": "Sangan"}}, "held": {}}
sa_d, tg_d = {}, TgFinto()
nd = monitor.Notifier(tg_d, cfg_d, {"paused": False, "silenced": {"rescue cat": "2999-01-01"}},
                      sa_d, pend_d, {}, True)
nd.digest()
assert len(tg_d.sent) == 1 and "Sangan" in tg_d.sent[0] and "Rescue Cat" not in tg_d.sent[0], tg_d.sent
assert "6:2" in sa_d and "6:1" not in sa_d and pend_d["cheap"] == {}, (sa_d, pend_d)
# limite di messaggi già raggiunto: il riepilogo aspetta il giro dopo
pend_d["cheap"]["6:3"] = dl("6:3", 0.6, 1.2) | {"card": "Sangan"}
nd.digest()
assert len(tg_d.sent) == 1 and "6:3" in pend_d["cheap"], pend_d
print("RIEPILOGO ECONOMICHE: SILENZIATE E LIMITE OK")

# limite raggiunto dai desideri: restano in attesa le occasioni normali, i desideri e le copie nuove
wish = dl("w:7:1", 5.0, 6.0) | {"target": 6.0}
wish2 = dl("w:7:9", 5.0, 6.0) | {"target": 6.0}
nuova = dl("n:6:1", 2.0, 6.0) | {"known_ref": None}
pend_w, sa_w, tg_w = {"cheap": {}, "held": {}}, {}, TgFinto()
bs_w = {"paused": False}
monitor.Notifier(tg_w, cfg_l, bs_w, sa_w, pend_w, {}, True).flush(
    {"Dark Hole": [dl("9:7", 3.0, 6.0)]}, {"Raigeki": [wish], "Sangan": [wish2]}, {"Fissure": [nuova]})
assert len(tg_w.sent) == 1 and list(sa_w) == ["w:7:1"], sa_w
assert "9:7" in pend_w["held"]["Dark Hole"] and "w:7:9" in pend_w["wishes"]["Sangan"], pend_w
assert "n:6:1" in pend_w["scarce"]["Fissure"], pend_w
pend_w = json.loads(json.dumps(pend_w))          # passa dal file tra un giro e l'altro
for _ in range(3):
    monitor.Notifier(tg_w, cfg_l, bs_w, sa_w, pend_w, {}, True).flush({}, {}, {})
assert set(sa_w) == {"w:7:1", "w:7:9", "n:6:1", "9:7"} and len(tg_w.sent) == 4, (sa_w, pend_w)
# vendute nel frattempo: tolte anche da desideri e copie nuove
pend_v = {"cheap": {}, "held": {}, "wishes": {"A": {"w:7:9": wish2}}, "scarce": {"B": {"n:6:1": nuova}}}
monitor.clean_pending(pend_v, {"7": set(), "6": {"1"}}, nuova["_t"], 24)
assert pend_v["wishes"] == {} and "B" in pend_v["scarce"], pend_v
# un solo messaggio rifiutato non ferma gli altri
class TgSchizzinoso(TgFinto):
    def send(self, text, image_url=None, buttons=None):
        return False if "Dark Hole" in text else super().send(text)
cfg_m = {"notifications": dict(cfg_l["notifications"], max_messages_per_run=30), "deal_criteria": {"big_saving_eur": 10}}
pend_s, sa_s, tg_s = {"cheap": {}, "held": {}}, {}, TgSchizzinoso()
monitor.Notifier(tg_s, cfg_m, {"paused": False}, sa_s, pend_s, {}, True).flush(
    {"Dark Hole": [dl("9:8", 2.0, 6.0)], "Mirror Force": [dl("8:8", 4.0, 6.0)]}, {}, {})
assert list(sa_s) == ["8:8"] and list(pend_s["held"]) == ["Dark Hole"], (sa_s, pend_s)
print("DESIDERI E COPIE NUOVE IN ATTESA OK")
txt, dkeys = monitor.format_cheap_digest({"9:2": deal("9:2", 0.5, 1.0, card="Dark Hole"),
                                   "9:4": deal("9:4", 0.6, 1.0, card="Dark Hole"),
                                   "6:1": deal("6:1", 0.2, 0.5, card="Fissure")})
assert txt.startswith("🪙") and "Fissure" in txt and "(+1)" in txt, txt
assert sorted(dkeys) == ["6:1", "9:2", "9:4"], dkeys
# riepilogo troppo lungo: le carte che non ci stanno restano per il messaggio dopo
big = {f"{i}:1": deal(f"{i}:1", 0.5, 1.0, card=f"Carta numero {i} dal nome piuttosto lungo") for i in range(200)}
txt, dkeys = monitor.format_cheap_digest(big)
assert len(txt) <= 4096 and 0 < len(dkeys) < 200 and "prossimo messaggio" in txt, (len(txt), len(dkeys))

# --- pulsanti: comprata e silenzia; file acquisti ----------------------------
bs_b, purch = {}, []
sa_b = {"1:4": {"p": 1200, "d": "x", "n": "Dark Armed Dragon", "c": "NM", "fe": True, "sl": "venditore4"}}
short, conf = telegram_bot.handle_button("b:1:4", bs_b, sa_b, purch)
assert purch[0]["card"] == "Dark Armed Dragon" and purch[0]["price_cents"] == 1200 and purch[0]["set"] == "Phantom Darkness", purch
assert telegram_bot.handle_button("b:1:4", bs_b, sa_b, purch)[0] == "Già segnata" and len(purch) == 1
short, conf = telegram_bot.handle_button("m:1", bs_b, sa_b, purch)
assert "dark armed dragon" in bs_b["silenced"] and "silenziata" in conf
csv_txt = telegram_bot.purchases_csv(purch).decode("utf-8-sig")
assert csv_txt.splitlines()[0].startswith("Game,Set Name,Item Name") and "Dark Armed Dragon" in csv_txt and ",1200," in csv_txt, csv_txt
tg_b = FakeTG("t", "42")
tg_b.updates = [{"update_id": 50, "callback_query": {"id": "c1", "data": "b:1:4", "message": {"chat": {"id": 42}}}},
                {"update_id": 51, "message": {"chat": {"id": 42}, "text": "/acquisti"}}]
purch2 = []
FakeTG.docs = []
telegram_bot.process_commands(tg_b, json.load(open("config.json")), {"telegram_offset": 0, "overrides": {}, "paused": False},
                              sa_b, {}, purch2)
assert len(purch2) == 1 and FakeTG.docs and FakeTG.docs[0][0].endswith(".csv"), (purch2, FakeTG.docs)
# file degli acquisti non partito: arriva comunque una risposta
_orig_doc = FakeTG.send_document
FakeTG.send_document = lambda self, filename, data, caption="": False
tg_b.updates = [{"update_id": 52, "message": {"chat": {"id": 42}, "text": "/acquisti"}}]
FakeTG.sent = []
telegram_bot.process_commands(tg_b, json.load(open("config.json")), {"telegram_offset": 52, "overrides": {}, "paused": False},
                              sa_b, {}, purch2)
FakeTG.send_document = _orig_doc
assert any("Non sono riuscito a mandare il file" in m for m in FakeTG.sent), FakeTG.sent
# /voglio con prezzo 0: rifiutato (l'avviso non arriverebbe mai)
_wl0 = {}
r, ch = telegram_bot.handle_command("/voglio Dark Armed Dragon 0", {"cards": [], "format_library": {}}, {}, {}, _wl0)
assert not _wl0 and not ch and "più di 0" in r, (r, _wl0)
r, _ = telegram_bot.handle_command("/silenziate", {"cards": [], "format_library": {}}, bs_b, {}, {})
assert "dark armed dragon" in r
r, _ = telegram_bot.handle_command("/riattiva Dark Armed Dragon", {"cards": [], "format_library": {}}, bs_b, {}, {})
assert bs_b["silenced"] == {}
print("RIEPILOGO, ATTESA, PULSANTI E ACQUISTI OK")

# --- pagina web ---------------------------------------------------------------
import dashboard
dd = dashboard.build()
assert dd["history"] and dd["alerts"] and "1" in dd["cards"], list(dd)
k = next(iter(dd["history"]))
assert k.count(":") == 1 and isinstance(dd["history"][k][0], int)
assert isinstance(dd["trends"], list) and dd["files"] == []
assert all(len(a) == 9 and not a[0].startswith(("n", "w")) for a in dd["alerts"]), dd["alerts"]
print("PAGINA WEB OK")

# --- registro permanente dei prezzi e trend -------------------------------------
import tempfile
import registro
from datetime import date
def rdays(today, n, cents): return {(today - timedelta(days=i)).isoformat(): cents(i) for i in range(n)}
rnames = {"1": ["Dark Armed Dragon", "Phantom Darkness", "PTDN", "Secret Rare", ""]}
with tempfile.TemporaryDirectory() as rd:
    t1 = date(2027, 3, 1)
    h1 = {"1:1st": rdays(t1, 40, lambda i: 5000), "1:1st:NM": rdays(t1, 40, lambda i: 2050 if i < 5 else 1000),
          "1:1st:SP": rdays(t1, 40, lambda i: 800)}
    s1 = registro.update(rd, h1, rnames, t1)
    assert s1 == {k: h1[k] for k in ("1:1st", "1:1st:NM")}, s1                     # SP fuori, centesimi intatti
    assert sorted(os.listdir(rd)) == ["prezzi-2027-01.csv", "prezzi-2027-02.csv", "prezzi-2027-03.csv"]
    assert registro.trends(s1, t1) == [["1", "1st", "NM", 2050, 1000, 1000, None]]  # NM preferita
    # due mesi dopo il bot ha dimenticato i giorni vecchi e la carta non è più
    # nell'indice: il registro tiene prezzi e descrizione
    t2 = date(2027, 5, 1)
    s2 = registro.update(rd, {"1:1st:NM": rdays(t2, 64, lambda i: 3000)}, {}, t2)
    feb = registro.read_month(os.path.join(rd, "prezzi-2027-02.csv"))["1:1st:NM"]
    assert feb[0][1] == "Dark Armed Dragon" and feb[1]["2027-02-10"] == 1000 and len(feb[1]) == 28, feb
    assert registro.changes(s2["1:1st:NM"], t2) == (3000, {7: 3000, 30: 3000, 90: 1000})
    registro.write_trends(rd, registro.trends(s2, t2), rnames)
    with open(os.path.join(rd, "tendenze.csv"), encoding="utf-8-sig") as f:
        assert "30,00;30,00;0;30,00;0;10,00;200" in f.read()
# giorni con i prezzi sbagliati di un venditore: fuori solo i valori gonfiati
assert registro.clean({"2026-12-29": 2349, "2026-12-30": 196901, "2026-12-31": 2400, "2027-01-03": 9000}) == {
    "2026-12-29": 2349, "2026-12-31": 2400, "2027-01-03": 9000}
# un salto di oltre 10 volte è un errore, non un trend; un solo giorno non basta
assert registro.changes(rdays(t1, 20, lambda i: 100 if i < 5 else 20000), t1) == (100, {})
assert registro.changes(rdays(t1, 1, lambda i: 100), t1) == (None, {})
assert registro.split_key("5") == ("5", "", "") and registro.split_key("5:NM") == ("5", "", "NM")
print("REGISTRO PREZZI E TREND OK")

# --- nuovi caricamenti con poche/nessun'altra inserzione ----------------------
exp_s = {"name": "Phantom Darkness", "code": "ptdn",
         "blueprints": {"5": {"name": "Gorz the Emissary of Darkness", "number": "X", "rarity": "Secret Rare"}}}
# una sola copia, id 900, versione già controllata senza inserzioni (new_after=0)
st_s = {"listings": 0, "ct_zero": 0}
monitor.check_expansion(exp_s, {5: [prod(900, 5, 30)]}, settings, {}, {}, st_s, {}, 0)
sc = st_s["scarce"]["Gorz the Emissary of Darkness"]
assert len(sc) == 1 and sc[0]["alert_key"] == "n:5:900" and sc[0]["n_listings"] == 1, sc
# due copie, una vecchia (id 800) e una nuova (id 950): solo la nuova; con storico
hist_s = {"5:1st": {(monitor.now() - monitor.timedelta(days=3)).date().isoformat(): 4000}}
st_s = {"listings": 0, "ct_zero": 0}
monitor.check_expansion(exp_s, {5: [prod(800, 5, 30), prod(950, 5, 25)]}, settings, {}, hist_s, st_s, {}, 900)
sc = st_s["scarce"]["Gorz the Emissary of Darkness"]
assert [x["alert_key"] for x in sc] == ["n:5:950"] and sc[0]["known_ref"] == 40.0, sc
msg = monitor.format_scarce_message("Gorz the Emissary of Darkness", sc)
assert msg.startswith("🆕") and "solo 1 altra copia" in msg and "ultimo prezzo noto 40,00 €" in msg and "(−38%)" in msg, msg
# niente avviso: prima volta che la versione viene controllata, già segnalata, non CT Zero, Paese escluso
for kw in ({"new_after": None}, {"sent": {"n:5:950": {}}}, {"hub": False}, {"country": "DE"}):
    st_s = {"listings": 0, "ct_zero": 0}
    p_ = prod(950, 5, 25, hub=kw.get("hub", True), country=kw.get("country", "US"))
    monitor.check_expansion(exp_s, {5: [p_]}, settings, kw.get("sent", {}), {}, st_s, {}, kw.get("new_after", 900))
    assert not st_s["scarce"], (kw, st_s["scarce"])
# con 3+ copie si torna al confronto normale col prezzo medio: nessun avviso "nuovo caricamento"
st_s = {"listings": 0, "ct_zero": 0}
monitor.check_expansion(exp_s, {5: [prod(901, 5, 30), prod(902, 5, 31), prod(903, 5, 29)]}, settings, {}, {}, st_s, {}, 900)
assert not st_s["scarce"], st_s["scarce"]
r = telegram_bot.handle_button("b:5:950", {}, {"n:5:950": {"p": 2500, "n": "Gorz the Emissary of Darkness"}}, [])
assert "25,00" in (r[1] or ""), r
print("NUOVI CARICAMENTI CON POCHE INSERZIONI OK")

# copia già avvisata come "nuovo caricamento" che poi diventa un'occasione: niente doppione
st_d = {"listings": 0, "ct_zero": 0}
found = monitor.check_expansion(exp_s, {5: [prod(960, 5, 20), prod(961, 5, 40), prod(962, 5, 41), prod(963, 5, 42)]},
                                settings, {"n:5:960": {"p": 2000}}, {}, st_d, {}, 999)
assert not found, found
found = monitor.check_expansion(exp_s, {5: [prod(960, 5, 20), prod(961, 5, 40), prod(962, 5, 41), prod(963, 5, 42)]},
                                settings, {}, {}, st_d, {}, 999)
assert found and found["Gorz the Emissary of Darkness"][0]["alert_key"] == "5:960", found
print("NIENTE DOPPIONI TRA NUOVI CARICAMENTI E OCCASIONI OK")

# --- giro interrotto a metà: i messaggi già mandati restano segnati ----------
MARKET[100][1].append(prod(70, 1, 5))
orig_get = FakeCT.get_marketplace_products
calls = {"n": 0}
def boom(self, bp, language="en"):
    calls["n"] += 1
    if calls["n"] > 2:   # dopo le due versioni di Dark Armed Dragon, su Sangan
        raise KeyboardInterrupt("giro interrotto")
    return orig_get(self, bp, language)
FakeCT.get_marketplace_products = boom
ss = json.load(open("scan_state.json")); ss["last"] = {}; json.dump(ss, open("scan_state.json", "w"))
try:
    monitor.main()
    raise AssertionError("doveva interrompersi")
except KeyboardInterrupt:
    pass
FakeCT.get_marketplace_products = orig_get
sa_after = json.load(open("sent_alerts.json"))
ss_after = json.load(open("scan_state.json"))
pend_after = json.load(open("pending.json"))
# la versione controllata prima dell'interruzione risulta salvata, e la nuova
# occasione (Dark Armed Dragon è in attesa dopo l'avviso di poco fa) pure
if json.load(open("config.json"))["scan"].get("parallel_requests", 1) <= 1:
    assert sorted(ss_after["last"]) == ["1", "2"], ss_after["last"]
    assert "1:70" in pend_after["held"].get("Dark Armed Dragon", {}) or "1:70" in sa_after, (pend_after, sorted(sa_after))
else:
    # in parallelo l'interruzione può arrivare su una versione qualsiasi delle
    # tre: conta che quanto controllato prima sia stato salvato
    assert ss_after["last"] and set(ss_after["last"]) <= {"1", "2", "3"}, ss_after["last"]
print("GIRO INTERROTTO: STATI SALVATI OK")

# --- coda: versioni della stessa carta vicine (solo nella parte di questo giro)
exps_g = {"A": {"blueprints": {"1": {"name": "X"}, "2": {"name": "Y"}, "3": {"name": "X"}, "4": {"name": "Y"}}}}
q = [("A", "1"), ("A", "2"), ("A", "3"), ("A", "4")]
assert monitor.group_by_card(q, exps_g, 4) == [("A", "1"), ("A", "3"), ("A", "2"), ("A", "4")]
assert monitor.group_by_card(q, exps_g, 2) == q       # la parte oltre il giro non si tocca
print("CODA RAGGRUPPATA PER CARTA OK")

# --- Cardtrader che risponde solo errori: il giro fallisce (e parte l'avviso)
def always_401(self, bp, language="en"):
    raise RuntimeError("401 Unauthorized")
FakeCT.get_marketplace_products = always_401
ss = json.load(open("scan_state.json")); ss["last"] = {}; json.dump(ss, open("scan_state.json", "w"))
big_idx = json.load(open("cards_index.json"))
big_idx["expansions"]["100"]["blueprints"].update({str(900 + i): {"name": f"Carta {i}"} for i in range(20)})
json.dump(big_idx, open("cards_index.json", "w"))
try:
    monitor.main()
    raise AssertionError("doveva fallire")
except SystemExit as e:
    assert "errori di fila" in str(e), e
FakeCT.get_marketplace_products = orig_get
print("CARDTRADER IN ERRORE: GIRO FALLITO OK")

# --- inserzioni a 0 € o senza prezzo: scartate, il giro continua
def all_zero(self, bp, language="en"):
    bad = prod(9011, bp, 5); bad["price"]["cents"] = None
    return [prod(9000 + i, bp, 0) for i in range(4)] + [prod(9010, bp, 5), bad]
FakeCT.get_marketplace_products = all_zero
ss = json.load(open("scan_state.json")); ss["last"] = {}; json.dump(ss, open("scan_state.json", "w"))
monitor.main()
FakeCT.get_marketplace_products = orig_get
print("PREZZO ZERO OK")

# --- Retry-After di Cardtrader: numeri decimali o date non fanno fallire la richiesta
import cardtrader_api  # noqa: E402
assert cardtrader_api.retry_after_seconds("7") == 7
assert cardtrader_api.retry_after_seconds("1.5") == 1.5
assert cardtrader_api.retry_after_seconds("Wed, 21 Oct 2026 07:28:00 GMT") == 10
assert cardtrader_api.retry_after_seconds(None) == 10
assert cardtrader_api.retry_after_seconds("3600") == 60
print("RETRY-AFTER OK")

# --- velocità: ritmo, durata del giro, richieste in parallelo in ordine ------
assert abs(monitor.request_interval({"requests_per_second": 4}) - 0.25) < 1e-9
assert abs(monitor.request_interval({"requests_per_second": 50}) - 1 / 9.5) < 1e-9   # mai oltre 10/s
assert monitor.request_interval({"request_interval_s": 1.05}) == 1.05
assert monitor.scan_budget({"seconds_per_run": 810}, 0) == 810
# giro partito alle 10:01:05 -> finisce alle 10:16:10 (70 s dopo il quarto d'ora)
t0 = 1798020000 + 65   # 1798020000 è un quarto d'ora esatto
assert 1798020000 % 900 == 0
assert monitor.scan_budget({"seconds_per_run": "auto"}, t0) == 900 + 70 - 65
# giro partito tardi (10:14:30): almeno 4 minuti
assert monitor.scan_budget({"seconds_per_run": "auto"}, 1798020000 + 870) == 240
import threading as _th, random as _rnd, time
_lock = _th.Lock()
class SlowCT:
    def __init__(self): self.calls = []
    def get_marketplace_products(self, bp, language="en"):
        time.sleep(_rnd.random() * 0.02)
        with _lock: self.calls.append(bp)
        if bp == 5: raise RuntimeError("503")
        return [{"id": bp}]
qq = [("E", str(i)) for i in range(1, 21)]
for w in (1, 4):
    out = list(monitor.fetch_in_order(SlowCT(), qq, w, lambda: False))
    assert [b for _, b, _, _ in out] == [str(i) for i in range(1, 21)], out      # stesso ordine della coda
    assert out[4][3] is not None and out[4][2] is None and out[5][2] == [{"id": 6}]
# tempo finito: nessuna richiesta nuova
ct_t = SlowCT()
assert list(monitor.fetch_in_order(ct_t, qq, 4, lambda: True)) == [] and ct_t.calls == []
print("VELOCITÀ: RITMO, DURATA E PARALLELO OK")

# --- risposta per versione + risposta per espansione ---------------------------
# Caso reale 01/01/2027: Brain Control TLM Super Rare, Oneuptcg (US) SP a 9,25 €,
# id 484326994: c'era solo nella risposta per espansione; quella per versione
# conosceva al massimo l'id 479721086.
def L(i, cents): return {"id": i, "price": {"cents": cents, "currency": "EUR"}}
V = [L(211599390, 903), L(479721086, 1114), L(475840188, 1123)]
E = [L(211599390, 903), L(484326994, 925), L(479721086, 1078), L(471091594, 1411)]
m = {p["id"]: p["price"]["cents"] for p in monitor.merge_listings(V, E)}
assert 484326994 in m, m                          # nuova, solo per espansione: tenuta
assert 471091594 not in m, m                      # vecchia, solo per espansione: probabilmente venduta
assert 475840188 in m, m                          # solo per versione: sempre tenuta
assert m[479721086] == 1114, m                    # prezzo diverso: resta quello della risposta per versione
assert monitor.merge_listings(V, []) == V and monitor.merge_listings(V, None) == V
m2 = {p["id"]: p["price"]["cents"] for p in monitor.merge_listings([L(10, 100), L(20, 200)], [L(10, 90)])}
assert m2 == {10: 100, 20: 200}, m2
# Caso reale 30/12/2026: le copie di un venditore circa 100 volte più care nella
# risposta per versione. Scartate, così non falsano mediana e storico.
m3 = {p["id"]: p["price"]["cents"] for p in monitor.merge_listings(
    [L(10, 963348), L(20, 200), L(30, 300)], [L(10, 9708), L(20, 190), L(30, 200)])}
assert m3 == {20: 200, 30: 300}, m3
class SnapCT:
    def __init__(self): self.exp_calls = 0
    def get_marketplace_products(self, bp, language="en"):
        return [L(100 + bp, 500)]
    def get_marketplace_products_by_expansion(self, exp_id, language="en"):
        self.exp_calls += 1
        return {bp: [L(100 + bp, 500), L(900 + bp, 300)] for bp in range(1, 6)}
sct = SnapCT()
snaps = monitor.ExpansionSnapshots(sct)
qs = [("7", str(i)) for i in range(1, 6)]
out = list(monitor.fetch_in_order(sct, qs, 1, lambda: False, snaps))
assert sct.exp_calls == 1, sct.exp_calls          # una sola richiesta per espansione nel giro
assert all(len(o[2]) == 2 for o in out) and snaps.extra == 5, (out, snaps.extra)
class BrokenExp(SnapCT):
    def get_marketplace_products_by_expansion(self, exp_id, language="en"):
        raise RuntimeError("503")
out = list(monitor.fetch_in_order(BrokenExp(), qs, 3, lambda: False, monitor.ExpansionSnapshots(BrokenExp())))
assert all(o[3] is None and len(o[2]) == 1 for o in out), out   # espansione non disponibile: solo per versione
print("RISPOSTE PER VERSIONE E PER ESPANSIONE UNITE OK")

# --- Avvisi della prima versione del bot, salvati senza prezzo: non più muti ---
mute_cfg = {"discount": 20, "min_saving": 0.1, "ct_zero_only": True, "min_listings": 3, "countries": set(),
            "deal_countries": {"US"}, "old_expansion_codes": {"ptdn"}, "allowed_rarities": set(), "trim_pct": 0.1,
            "min_condition_rank": 3, "min_history_days": 7, "renotify_pct": 10, "near_min": 15, "cheap_below": 1.5}
mute_exp = {"name": "Phantom Darkness", "code": "ptdn", "blueprints": {"1": {"name": "Dark Armed Dragon"}}}
def mute_run(sent, *prices):
    prods = {1: [prod(i, 1, x) for i, x in enumerate(prices, 1)]}
    got = monitor.check_expansion(mute_exp, prods, mute_cfg, sent, {}, {"listings": 0, "ct_zero": 0})
    return [x["alert_key"] for x in got.get("Dark Armed Dragon", [])]
sent = {"1:1": {"p": None, "d": "2026-11-20"}}
assert mute_run(sent, 12, 20, 21, 19) == ["1:1"]                 # da 1,50 € in su: torna a essere segnalata
sent["1:1"] = {"p": 1200, "d": "2027-01-01", "n": "Dark Armed Dragon", "s": 40}
assert mute_run(sent, 12, 20, 21, 19) == []                      # una volta sola
sent = {"1:1": {"p": None, "d": "2026-11-20"}}
assert mute_run(sent, 1.0, 2.0, 2.1, 1.9) == [] and sent["1:1"]["p"] == 100   # economica: si registra il prezzo
assert mute_run(sent, 0.95, 2.0, 2.1, 1.9) == []                 # ribasso piccolo: niente
assert mute_run(sent, 0.8, 2.0, 2.1, 1.9) == ["1:1"]             # ribasso vero: avviso
print("AVVISI VECCHI SENZA PREZZO OK")

# --- Prezzo salito di recente: occasione solo rispetto a oggi, con nota ------
rise_hist = {"1:1st:NM": {(state.now() - timedelta(days=i)).date().isoformat(): 1300 for i in range(1, 12)}}
def rise_run(enabled, *prices, hist=rise_hist):
    cfg_r = dict(mute_cfg, rising_enabled=enabled)
    got = monitor.check_expansion(mute_exp, {1: [prod(i, 1, x) for i, x in enumerate(prices, 1)]}, cfg_r, {},
                                  json.loads(json.dumps(hist)), {"listings": 0, "ct_zero": 0})
    return got.get("Dark Armed Dragon", [])
assert rise_run(False, 12, 20, 21, 19) == []                     # spento: come prima
up = rise_run(True, 12, 20, 21, 19)                              # 12 € contro 20 € oggi, ma 13 € nelle settimane scorse
assert [x["alert_key"] for x in up] == ["1:1"] and up[0]["ref"] == 20 and up[0]["usual_ref"] == 13, up
msg = monitor.format_message("Dark Armed Dragon", up, None)
assert "📈 Prezzo salito di recente" in msg and "13,00 €" in msg and "mediana NM" in msg, msg
low = rise_run(True, 8, 20, 21, 19)                              # occasione anche per lo storico: messaggio normale
assert len(low) == 1 and low[0]["ref"] == 13 and low[0]["usual_ref"] is None, low
cheap_hist = {"1:1st:NM": {d: 110 for d in rise_hist["1:1st:NM"]}}
assert rise_run(True, 1.0, 2.0, 2.1, 1.9, hist=cheap_hist) == []  # economiche: escluse
print("PREZZO SALITO DI RECENTE OK")

# --- Verifica quotidiana: trova le occasioni che il bot non ha segnalato -----
import verifica  # noqa: E402
v_index = {"expansions": {"100": dict(mute_exp, blueprints={"1": {"name": "Dark Armed Dragon"}})}}
v_cfg = {"deal_criteria": {"discount_below_average_pct": 20, "min_saving_eur": 0.1}, "deal_seller_countries": ["US"],
         "old_expansion_codes": ["ptdn"]}
v_rows = [verifica.pack(prod(i, 1, x)) for i, x in enumerate((12, 20, 21, 19), 1)]
v_photo = {"start": state.now().timestamp(), "expansion": {"100": {"1": v_rows}}, "version": {},
           "expansions_total": 1, "versions_wanted": 0, "rate_limited": 0}
def v_state(sent=None, maxid=4):
    return {"renotify_pct": 3, "cooldown": 10800, "cheap_below": 1.5, "sent": sent or {}, "history": {}, "bot": {"overrides": {}}, "pending": {},
            "scan": {"maxid": {"1": maxid}, "last": {"1": state.now().timestamp()}}}
def v_missed(before, after=None, photo=v_photo):
    return [x["alert_key"] for x in verifica.build_report(photo, v_index, v_cfg, before, after or before)[1]]
done = {"1:1": {"p": 1200, "d": "2027-01-01", "n": "Dark Armed Dragon", "s": 40}}
assert v_missed(v_state()) == ["1:1"]                            # vista dal bot e mai segnalata
assert v_missed(v_state(done)) == []                             # già segnalata
assert v_missed(v_state(), v_state(done)) == []                  # segnalata dopo la foto
assert v_missed(v_state(maxid=0)) == []                          # caricata dopo l'ultimo controllo del bot
assert v_missed(v_state({"1:1": {"p": None, "d": "x"}})) == ["1:1"]
assert v_missed(v_state({"1:1": {"p": 1500, "d": "x"}})) == ["1:1"]   # ribasso del 20% non segnalato
v_high = dict(v_photo, version={"1": [verifica.pack(prod(1, 1, 1200))] + v_rows[1:]})
assert v_missed(v_state(), photo=v_high) == []                   # per versione costa 100 volte tanto: non è un'occasione
v_wait = v_state()
v_wait["bot"]["card_last_msg"] = {"Dark Armed Dragon": state.now().timestamp()}
assert v_missed(v_wait) == []                                    # stessa carta avvisata da poco: aspetta, non è persa
print("VERIFICA QUOTIDIANA OK")

# --- Attesa per carta spenta (card_cooldown_min 0): parte subito -------------
plan_0 = monitor.plan_notifications({"Jinzo": [dl("8:1", 5.0, 10.0)]}, {"cheap": {}, "held": {}},
                                    {"card_last_msg": {"Jinzo": 1000}}, {"card_cooldown_min": 0}, 10, 1001)
assert [x["alert_key"] for x in plan_0["Jinzo"]] == ["8:1"], plan_0
print("ATTESA PER CARTA SPENTA OK")

# --- Riepilogo economiche: tabella vera di Telegram, testo se la rifiuta ------
eco = {"9:2": dl("9:2", 0.5, 1.0) | {"card": "Dark Hole", "number": "LCYW-EN270", "url": "https://x/9"},
       "9:4": dl("9:4", 0.6, 1.0) | {"card": "Dark Hole", "number": "012"},
       "6:1": dl("6:1", 0.2, 0.5) | {"card": "Koa'ki & <Co>"}}
table, tkeys = monitor.format_cheap_table(eco)
import xml.etree.ElementTree as ET  # noqa: E402
tree = ET.fromstring(f"<x>{table}</x>".replace(" bordered striped compact", ""))                          # HTML ben formato, nomi compresi
rows_t = [["".join(c.itertext()).replace("\u00a0", " ").replace("\u2011", "-") for c in r] for r in tree.iter("tr")]
assert rows_t[0] == ["Carta", "Versione", "Prezzo", "Valore", "Sconto"], rows_t
assert rows_t[1] == ["Koa'ki & <Co>", "Set NM 1ª ed.", "0,20 €", "0,50 €", "−60%"] and tkeys == ["6:1", "9:2", "9:4"], rows_t
assert rows_t[2][1] == "LCYW-EN270 NM 1ª ed." and rows_t[3][1] == "Set NM 1ª ed.", rows_t
table, tkeys = monitor.format_cheap_table({f"{i}:1": dl(f"{i}:1", 0.5, 1.0) | {"card": "N" * 60, "url": "u" * 60} for i in range(300)})
assert len(table) <= 32768 and len(tkeys) <= 120 and f"altre {300 - len(tkeys)}" in table, (len(table), len(tkeys))
# stessa versione e stato da due venditori: una riga sola con entrambi i prezzi e i link
same = {"7:2": dl("7:2", 0.46, 0.6) | {"card": "Compulsory", "url": "https://x/b"},
        "7:1": dl("7:1", 0.35, 0.6) | {"card": "Compulsory", "url": "https://x/a"}}
table, tkeys = monitor.format_cheap_table(same)
tree = ET.fromstring(f"<x>{table}</x>".replace(" bordered striped compact", ""))
rows_t = [["".join(c.itertext()).replace("\u00a0", " ") for c in r] for r in tree.iter("tr")][1:]
assert len(rows_t) == 1 and rows_t[0][0] == "Compulsory (2 copie)" and rows_t[0][2] == "0,35 € · 0,46 €", rows_t
assert [a.get("href") for a in tree.iter("a")] == ["https://x/a", "https://x/b"] and tkeys == ["7:1", "7:2"] and "2 occasioni" in table
# stesso numero ma rarità diverse: due righe, distinte dalla rarità
table, _ = monitor.format_cheap_table({k: dl(k, 0.4, 0.6) | {"card": "Y", "rarity": r} for k, r in (("7:1", "Common"), ("8:1", "Rare"))})
assert table.count("<tr>") == 3 and "1ª ed. Common<" in table and "1ª ed. Rare<" in table, table
# versioni diverse della stessa carta vicine, anche con un'altra carta a sconto intermedio
table, tkeys = monitor.format_cheap_table({"1:1": dl("1:1", 0.2, 1.0) | {"card": "A"}, "2:1": dl("2:1", 0.5, 1.0) | {"card": "B"},
                                           "3:1": dl("3:1", 0.7, 1.0) | {"card": "A", "number": "012"}})
assert tkeys == ["1:1", "3:1", "2:1"], tkeys
for rich, fmt in ((True, "tabella"), (False, "testo")):
    pend_t, sa_t, tg_t = {"cheap": dict(eco), "held": {}}, {}, TgFinto(rich=rich)
    monitor.Notifier(tg_t, cfg_m | {"notifications": {"cheap_digest_every_min": 0}}, {"paused": False}, sa_t, pend_t, {}, True).digest()
    assert len(tg_t.sent) == 1 and ("<table" in tg_t.sent[0]) == rich and pend_t["last_digest_format"] == fmt, tg_t.sent
    assert sorted(sa_t) == sorted(eco) and not pend_t["cheap"], sa_t
print("RIEPILOGO IN TABELLA OK")

# --- Avvisi normali: scheda per una occasione, tabella per più occasioni ------
d1 = dl("1:1", 9.25, 24.67) | {"expansion": "The Lost Millennium", "set_code": "tlm", "number": "038", "rarity": "Super Rare",
                              "url": "https://x/1?a=1&b=2", "image": "https://x/i.jpg", "new": True}
d2 = dl("1:2", 20.0, 30.0) | {"set_code": "tlm", "number": "TLM-EN038", "usual_ref": 21.0, "seller": "A & B 1-Day Ready"}
def rich_tree(deals):
    out_r = monitor.format_deals_rich("Koa'ki <x>", deals, [("Edison", 3)], 10)
    return ET.fromstring(f"<x>{out_r}</x>".replace(" bordered striped compact", "").replace(" bordered striped", ""))
text_of = lambda el: "".join(el.itertext()).replace("\u00a0", " ").replace("\u2011", "-")
r1 = rich_tree([d1])
sheet = {text_of(r[0]): text_of(r[1]) for r in r1.iter("tr")}
assert text_of(r1.find("h3")) == "🔥 Koa'ki <x>" and sheet["Prezzo"] == "9,25 € (−63%)" and sheet["Risparmi"] == "15,42 €", sheet
assert sheet["Versione"] == "038 · Super Rare" and sheet["Stato"] == "Near Mint · 1ª ed." and "🆕" in text_of(r1), sheet
assert [a.get("href") for a in r1.iter("a")] == ["https://x/1?a=1&b=2"] and r1.find("details/img").get("src") == "https://x/i.jpg"
r2 = [[text_of(c) for c in r] for r in rich_tree([d2, d1]).iter("tr")]
assert r2[1] == ["TLM-038 NM 1ª ed. 🔥🆕", "9,25 € −63%", "24,67 €", "🇺🇸 s"], r2
assert r2[2] == ["TLM-EN038 NM 1ª ed. 🔥📈", "20,00 € −33%", "30,00 €", "🇺🇸 A & B"], r2
for rich in (True, False):
    sa_r, pend_r, tg_r = {}, {"cheap": {}, "held": {}}, TgFinto(rich=rich)
    monitor.Notifier(tg_r, cfg_m, {"paused": False}, sa_r, pend_r, {}, True).flush({"X": [dict(d1)]}, {}, {})
    assert len(tg_r.sent) == 1 and ("<table" in tg_r.sent[0]) == rich and list(sa_r) == ["1:1"], tg_r.sent
print("AVVISI STRUTTURATI OK")

# --- Inserzione già segnalata: torna solo se cala o dopo 7 giorni interi ------
day = lambda n: (state.now() - timedelta(days=n)).date().isoformat()
rp_cfg = dict(mute_cfg, renotify_pct=3, repeat_days=7, repeat_cheap=False)
reason = lambda p, n, price, **kw: monitor.repeat_reason({"p": p, "d": day(n)}, price, dict(rp_cfg, **kw))
assert reason(1200, 0, 12.0) is None and reason(1200, 7, 12.0) is None       # meno di 7 giorni interi
assert reason(1200, 8, 12.0) == "ancora" and reason(1200, 8, 11.0) == "ribasso"
assert reason(1200, 1, 11.0) == "ribasso" and reason(1200, 1, 11.9) is None  # sotto il 3%: cambio del dollaro
assert reason(30, 1, 0.29) is None and reason(30, 1, 0.27) == "ribasso"      # 1 centesimo non conta
assert reason(100, 30, 1.0) is None and reason(100, 30, 1.0, repeat_cheap=True) == "ancora"
def rp_run(n, price=12):
    prods = {1: [prod(i, 1, x) for i, x in enumerate((price, 20, 21, 19), 1)]}
    sent_n = {"1:1": {"p": 1200, "d": day(n), "n": "Dark Armed Dragon", "s": 40}}
    return monitor.check_expansion(mute_exp, prods, rp_cfg, sent_n, {}, {"listings": 0, "ct_zero": 0}), sent_n
assert rp_run(3)[0].get("Dark Armed Dragon", []) == []
found_r, sent_r = rp_run(8)
pend_r, tg_r = {"cheap": {}, "held": {}}, TgFinto(rich=True)
cfg_r = {"notifications": {"cheap_below_eur": 1.5, "card_cooldown_min": 0, "repeat_hour": 0}, "deal_criteria": {"big_saving_eur": 10}}
def notif_r(tg): return monitor.Notifier(tg, cfg_r, {"paused": False}, sent_r, pend_r, {}, True)
notif_r(tg_r).flush(found_r, {}, {})
assert tg_r.sent == [] and list(pend_r["repeat"]) == ["1:1"]                 # aspetta la tabella del giorno
notif_r(tg_r).digest()
assert len(tg_r.sent) == 1 and "Ancora in vendita dopo 7 giorni" in tg_r.sent[0] and sent_r["1:1"]["d"] == day(0)
assert pend_r["repeat"] == {} and pend_r["last_repeat"] == day(0) and not pend_r.get("last_digest")
pend_r["repeat"] = {"1:1": found_r["Dark Armed Dragon"][0]}
notif_r(tg_r).digest()
assert len(tg_r.sent) == 1                                                   # una tabella al giorno
found_r = rp_run(8, 11)[0]
notif_r(tg_r).flush(found_r, {}, {})
assert len(tg_r.sent) == 2 and "Prima costava" in tg_r.sent[1] and pend_r["repeat"] == {}   # ribasso: subito
print("INSERZIONI GIÀ SEGNALATE OK")

# --- Foto piccola in cima agli avvisi; se manca o è rifiutata, senza foto -----
import io  # noqa: E402
import foto  # noqa: E402
import requests  # noqa: E402
from PIL import Image  # noqa: E402
buf_f = io.BytesIO()
Image.new("RGBA", (357, 520), "red").save(buf_f, "PNG")
strip = Image.open(io.BytesIO(foto.compose_strip(buf_f.getvalue())))
assert strip.size == (900, 300) and strip.format == "JPEG"
assert foto.card_strip(None) is None
def no_net(*a, **k): raise requests.ConnectionError("giù")
old_get, foto.requests.get = foto.requests.get, no_net
assert foto.card_strip("https://x/i.jpg") is None
foto.requests.get = old_get
class TgFoto(TgFinto):
    def __init__(self, photo_ok): super().__init__(rich=True); self.photo_ok, self.photos = photo_ok, []
    def send_rich(self, content, buttons=None, photo=None):
        self.photos.append(photo)
        return super().send_rich(content) if photo is None or self.photo_ok else False
old_strip, old_sleep = monitor.card_strip, monitor.time.sleep
monitor.time.sleep = lambda s: None
for got, photo_ok, kind in ((b"jpg", True, "con foto"), (b"jpg", False, "strutturati"), (None, True, "strutturati")):
    monitor.card_strip = lambda url: got
    sa_p, pend_p, tg_p = {}, {"cheap": {}, "held": {}}, TgFoto(photo_ok)
    monitor.Notifier(tg_p, cfg_m, {"paused": False}, sa_p, pend_p, {}, False).flush({"X": [dict(d1)]}, {}, {})
    top = tg_p.sent[0].startswith(monitor.PHOTO_TAG)
    assert len(tg_p.sent) == 1 and top == (kind == "con foto") and ("<details>" in tg_p.sent[0]) != top, tg_p.sent
    assert list(pend_p["last_formats"]) == [kind] and list(sa_p) == ["1:1"], pend_p
monitor.card_strip, monitor.time.sleep = old_strip, old_sleep
# richiesta vera a Telegram: foto caricata insieme al messaggio, pulsanti compresi
posts = []
class RespOk: status_code = 200
old_post, telegram_bot.requests.post = telegram_bot.requests.post, lambda url, **k: posts.append((url, k)) or RespOk()
assert telegram_bot.Telegram("T", 5).send_rich(monitor.PHOTO_TAG, [("a", "b")], b"jpg")
telegram_bot.requests.post = old_post
sent_rich = json.loads(posts[0][1]["data"]["rich_message"])
assert sent_rich["media"][0]["id"] == "carta" and posts[0][1]["files"]["foto"][1] == b"jpg" and "inline_keyboard" in posts[0][1]["data"]["reply_markup"]
print("FOTO IN CIMA OK")

# --- Log del giro: dove finiscono le occasioni trovate ----------------------
# (il log diceva "mandate subito" anche quando nessuna partiva: erano già
# segnalate e aspettavano la tabella del mattino)
routes_t = Counter()
pend_t = {"cheap": {}, "held": {}}
bs_t = {"card_last_msg": {"Dark Hole": 1000}, "silenced": {"rescue cat": "2999-01-01"}}
deals_t = {"Dark Hole": [deal("9:1", 3.0, 5.0), deal("9:2", 0.5, 1.0), deal("9:3", 20.0, 40.0),
                         deal("9:4", 3.0, 6.0, repeat=True)],
           "Mirror Force": [deal("8:1", 4.0, 6.0)], "Rescue Cat": [deal("7:1", 4.0, 6.0)]}
monitor.plan_notifications(deals_t, pend_t, bs_t, notif, 10, 1000 + 600, routes_t)
assert routes_t == {"subito": 2, "economiche": 1, "ancora": 1, "trattenute": 1, "silenziate": 1}, routes_t
assert sum(routes_t.values()) == sum(len(v) for v in deals_t.values())
note_t = monitor.routes_note(routes_t, 7)
assert note_t.startswith(" · di cui: 2 da mandare subito, 1 nel riepilogo") and "più di 7 giorni" in note_t, note_t
assert monitor.routes_note(Counter()) == ""
# senza contatore funziona come prima
assert sorted(monitor.plan_notifications({"Mirror Force": [deal("8:2", 4.0, 6.0)]}, {"cheap": {}, "held": {}},
                                         {}, notif, 10, 5000)) == ["Mirror Force"]
print("LOG DEL GIRO OK")
