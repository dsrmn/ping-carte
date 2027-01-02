# ping-carte

Bot che cerca occasioni di prezzo su carte **Yu-Gi-Oh!** su **Cardtrader**
(solo venditori **CT Zero** di USA e Canada) e le manda su Telegram.
Gira su GitHub Actions, avviato da cron-job.org ogni 15 minuti.

## Come funziona

1. **Lista carte** – ogni lunedì `update_card_list.py` legge le decklist dei
   tornei su Format Library per ogni formato in `format_library.formats`
   (Edison 200 carte, HAT 300) e mette in `config.json → cards`
   l'unione delle carte più giocate. Classifiche complete in
   `format_library_stats.json`; nei messaggi compare la posizione della carta
   in ogni formato (es. "⭐ n° 12 in Edison · n° 3 in HAT").
2. **Indice** – `build_card_index.py` trova su Cardtrader tutte le versioni
   (set/rarità, con immagine) di quelle carte (`cards_index.json`). Si rifà da
   solo se la lista cambia.
3. **Monitor** – `monitor.py` chiede le inserzioni a Cardtrader **carta per
   carta** (la richiesta per espansione arriva da una cache vecchia anche di
   ore). Cardtrader permette fino a 10 richieste al secondo: il bot ne fa
   `scan.requests_per_second` (5), con `scan.parallel_requests` richieste in
   corso insieme, così in un giro passa quasi tutte le versioni. Se
   Cardtrader risponde "troppe richieste" (429) il ritmo si dimezza da solo
   per il resto del giro. Con `scan.seconds_per_run: "auto"` ogni giro dura
   fino a poco dopo il quarto d'ora, quando è già partito il giro dopo:
   niente tempo morto. Oltre alla risposta per singola versione il bot chiede una volta per
   giro anche quella per espansione intera (`scan.expansion_snapshots`) e le
   unisce: Cardtrader le tiene in cache separate, e a volte un'inserzione
   appena caricata compare prima in una che nell'altra. Le inserzioni che
   stanno solo nella risposta per espansione si usano se sono più recenti di
   tutte quelle della risposta per versione. L'ordine parte dalle versioni controllate da più
   tempo, pesando lista desideri e carte più giocate (`scan.weights`). Poi
   calcola i prezzi di riferimento e manda prima i messaggi della lista
   desideri, poi un messaggio per carta, dagli sconti più alti (max
   `notifications.max_messages_per_run` messaggi per giro).

## Quando è un'occasione

**Prezzo di riferimento**: mediana delle inserzioni attuali (tolti gli
estremi, `trim_pct`) di tutti i venditori che rispettano i filtri, calcolata
senza l'inserzione che si sta valutando (ognuna si confronta con le altre:
con poche copie il suo prezzo abbasserebbe la mediana proprio quando è
conveniente) e separatamente per:
- **edizione** (1ª edizione / Unlimited);
- **condizione** (Near Mint, Slightly Played, Moderately Played): una MP si
  confronta con le MP. Se di una condizione ci sono meno di
  `min_listings_for_average` inserzioni, le Near Mint usano un prezzo
  "equivalente NM": ogni copia di quell'edizione viene riportata a Near Mint
  dividendo per il fattore della sua condizione (SP 0,85, MP 0,70, Played
  0,55, Poor 0,40) e si prende la mediana. Prima si usava la mediana grezza
  di tutte le condizioni, che con poche NM è fatta quasi solo di SP/MP ed è
  troppo bassa (una NM a 5,75 € contro SP a 7,11 € risultava solo −19%). Per
  SP e MP con poche copie il riferimento è quello delle Near Mint ridotto di
  una percentuale fissa (`condition_fallback_factors`: SP −15%, MP −30%).

Dopo `price_history.min_days_for_reference` giorni di storico si usa il più
basso tra la mediana di oggi e quella delle ultime settimane.

**Occasione**: inserzione CT Zero (`ct_zero_only`) di un venditore in
`deal_seller_countries` che costa almeno `discount_below_average_pct`% e
almeno `min_saving_eur` in meno del riferimento. Sconti oltre l'80% sono
segnati come sospetti. Le occasioni che fanno risparmiare almeno
`deal_criteria.big_saving_eur` (10 €) sono segnate con 🔥 e arrivano per prime. Un'inserzione già segnalata torna solo se cala di
almeno `notifications.renotify_if_cheaper_pct`% (3) o se dopo
`repeat_after_days` giorni (7) è ancora in vendita: in quel caso finisce in
una tabella "🔁 Ancora in vendita", una volta al giorno dalle `repeat_hour`
(9). Quelle sotto `cheap_below_eur` si ripropongono solo con `repeat_cheap: true`.

**Prezzo salito di recente** (`rising_prices.enabled`): se un'inserzione non è
un'occasione rispetto alle ultime settimane ma lo è rispetto alla mediana di
oggi, viene segnalata con la nota 📈 e il valore delle ultime settimane. Solo
da `notifications.cheap_below_eur` in su.

## Come arrivano i messaggi

- Ogni occasione parte **appena trovata**, durante il giro, senza aspettare
  che il giro finisca.

- **Carte economiche** (prezzo sotto `notifications.cheap_below_eur`, 1,50 €):
  niente messaggio singolo, finiscono in una tabella "🪙 Carte economiche"
  al massimo ogni `cheap_digest_every_min` minuti (120).
- **Attesa per carta** (`card_cooldown_min`): spenta (0), ogni occasione parte
  subito. Con un valore in minuti, dopo un avviso su una carta le nuove
  occasioni della stessa carta aspettano e arrivano insieme (tranne 🔥 e ribassi).
- Le occasioni in attesa vendute nel frattempo, o più vecchie di
  `pending_max_hours` ore, vengono scartate.
- **Carte con poche o nessun'altra inserzione** (meno di
  `min_listings_for_average` copie, quindi nessun prezzo medio): una copia
  appena caricata arriva lo stesso, con "🆕" e, se c'è, l'ultimo prezzo noto
  dallo storico. Stessi filtri delle occasioni (CT Zero, Stati Uniti/Canada).
  Si spegne con `new_uploads.few_listings: false`; `new_uploads.min_price_eur`
  imposta un prezzo minimo.
- In cima a ogni occasione c'è la **foto piccola** della carta (`foto.py`): una
  striscia larga e bassa composta dal bot. Se l'immagine non si scarica,
  l'avviso parte lo stesso, con la foto in "Mostra la carta".
- Sotto ogni messaggio: **✅ Comprata** (segna l'acquisto) e **🔕 Silenzia 7 gg**
  (niente avvisi su quella carta per 7 giorni).

## Pagina web

A ogni giro il bot rifà una pagina: occasioni al giorno, andamento del
prezzo di una carta, registro dei prezzi con rialzi e ribassi, ultime occasioni.
Si apre su https://raw.githack.com/dsrmn/ping-carte/stato/pagina/index.html
(i file stanno nel ramo `stato`, cartella `pagina/`; non serve attivare
nulla). La pagina è pubblica come il repository; gli acquisti non ci sono.

## Registro dei prezzi

`registro.py` conserva per sempre i prezzi analizzati (lo storico del bot,
`price_history.json`, tiene solo `price_history.keep_days` giorni). I file
stanno nel ramo `stato`, cartella `pagina/registro/`, e si scaricano dalla
pagina web:
- `prezzi-AAAA-MM.csv`: un file al mese, una riga per versione, edizione e
  condizione (Near Mint oppure tutte), una colonna al giorno;
- `tendenze.csv`: prezzo di adesso e variazione a 7, 30 e 90 giorni.

Il trend confronta la mediana degli ultimi giorni con quella di pochi giorni
intorno alla data di confronto, così un solo giorno strano non conta. Le
variazioni di oltre 10 volte si scartano come errori. Sono prezzi chiesti dai
venditori, non vendite concluse.

## Lista desideri

`/voglio Nome carta 15` → avviso appena una qualsiasi versione della carta è
in vendita a 15 € o meno (CT Zero, stessi Paesi). Se la carta non era
monitorata viene aggiunta. `/desideri` mostra la lista, `/nonvoglio Nome`
toglie una carta.

## Riepilogo serale

Dopo le `daily_summary.hour` (20:00): occasioni del giorno, carte salite o
scese di almeno `move_pct`% rispetto a 7 giorni prima, e **quasi occasioni**
(sconto tra `near_deal_min_pct`% e lo sconto minimo) ancora in vendita.

## Salute del bot

- Se un giro fallisce arriva un messaggio con il link al log (al massimo uno
  ogni 2 ore).
- Se tra due giri passano più di `health.max_gap_minutes` minuti, al giro
  successivo arriva un avviso.
- Con `/scadenza AAAA-MM-GG` il bot avvisa `health.token_warning_days` giorni
  prima che scada il token di cron-job.org.

## Verifica quotidiana

Il workflow **Verifica quotidiana** fotografa il mercato (circa 5 minuti) nel
ramo `verifica-dati`. `verifica.py rapporto` confronta la foto con gli avvisi
mandati ed elenca le occasioni che il bot non ha segnalato. Non manda messaggi
e non tocca gli stati del bot.

## Comandi Telegram

Il bot li legge all'inizio di ogni giro e poi ogni 30 secondi mentre
controlla le carte (`notifications.telegram_poll_seconds`), quindi comandi e
pulsanti rispondono in meno di un minuto.

| Comando | Cosa fa |
|---|---|
| `/stato` | impostazioni e situazione |
| `/pausa` · `/riprendi` | ferma / riattiva le notifiche |
| `/sconto 35` | sconto minimo in % (`/sconto` da solo = valore di config) |
| `/aggiungi Nome carta` · `/rimuovi Nome carta` | carte monitorate |
| `/voglio Nome carta 15` · `/nonvoglio Nome` · `/desideri` | lista desideri |
| `/oggi` | migliori occasioni notificate oggi |
| `/acquisti` | file CSV degli acquisti segnati con ✅ (colonne come l'archivio carte) |
| `/silenziate` · `/riattiva Nome` | carte silenziate con 🔕 |
| `/scadenza 2027-11-20` | scadenza del token di cron-job.org |
| `/aiuto` | elenco comandi |

Accetta comandi solo dalla chat `TELEGRAM_CHAT_ID`.

## Dove stanno i dati

Gli stati che cambiano a ogni giro (`sent_alerts.json`, `price_history.json`,
`bot_state.json`, `wishlist.json`, `pending.json`, `purchases.json`) stanno nel ramo **`stato`**, che viene
sostituito a ogni giro da un solo commit: la storia del repository non cresce.
Il ramo principale contiene solo codice, configurazione e indice carte.

## Workflow (scheda Actions)

- **Monitor Cardtrader prices** – avviato da cron-job.org. Con "Run workflow"
  e `dry_run` attivo stampa i messaggi nel log senza mandarli né salvare nulla.
- **Build card index** – automatico il lunedì; a mano per aggiornare subito.

Secrets necessari: `CARDTRADER_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.

Prova di velocità (workflow "Diagnosi", carta `velocita`): 2, 4, 6 e 8
richieste al secondo, con quante vengono rifiutate e i tempi di risposta.
Carta `freschezza`: le stesse 100 versioni ogni 2 minuti per mezz'ora, per
vedere ogni quanto Cardtrader aggiorna i dati (gira insieme al monitor).

Test senza rete: `python tests/test_offline.py` (partono da soli su GitHub a ogni
modifica del codice, workflow "Test").

Se Cardtrader risponde solo errori (15 di fila, per esempio token scaduto) il
giro si ferma come fallito e arriva l'avviso su Telegram. Se un giro si
interrompe a metà, gli stati vengono salvati comunque.
