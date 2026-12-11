# Verifica tecnica

Questa beta è per una wallbox monofase sulla L1 monitorata. Non assumere che numeri di porta, credenziali o soglie di un altro impianto siano validi.

1. Prepara un Raspberry separato seguendo [INSTALL](../INSTALL.md). Seleziona un adattatore KitCom identificato e, se presente, una porta RS485 distinta.
2. Avvia il servizio in monitoraggio. Controlla `/api/access`, `/health` e `/api/control/status/compact`. Verifica collegamento fisico, tensione, corrente, potenza di fase e totale con segno.
3. Controlla per più aggiornamenti che le misure SDM siano fresche. Un valore fotovoltaico o il SOC non sostituiscono il misuratore.
4. Prima dell’abilitazione verifica con un tecnico le soglie del sito, il cablaggio, le protezioni fisiche e la compatibilità del modello. Mantieni il controllo disattivato se manca una verifica.
5. Il passaggio al controllo richiede modifica locale del file di ambiente e riavvio controllato. I comandi autenticati restano subordinati alle verifiche elettriche.
6. Usa il [piano di collaudo](../VALIDATION.md) e conserva privatamente gli esiti. Per anomalie consulta il [playbook](../PLAYBOOK.md).

Il servizio non è un dispositivo di protezione elettrica. Se il Raspberry o il collegamento seriale smettono di funzionare, verifica lo stato reale della stazione.

## Verifiche dalla beta.3

Aggiorna insieme il gateway e l’eventuale [package Home Assistant](../../home-assistant/README.md). Verifica su un banco separato i seguenti casi.

- **Età della lettura.** Controlla in `/api/control/status/compact` i campi `kitcom_age_s`, `kitcom_stale` e `rs485_age_s`. Dopo una variazione confronta il limite CC restituito con la misura CCI. La rilettura USB scade oltre 15 secondi. Una misura RS485 recente può confermare l’assorbimento durante un guasto USB. La soglia elettrica SDM resta indipendente.
- **Sessione manuale.** Sul web seleziona **Manuale** prima di usare **Avvia carica** o **Applica corrente senza avviare**. La risposta di `/api/control/mode` restituisce `manual_session`. I comandi manuali di corrente devono riferirsi alla sessione confermata. Uno Stop la invalida. Verifica che il gateway rifiuti una richiesta della vecchia sessione anche dopo una nuova selezione di Manuale.
- **Misure parziali.** Se manca la lettura locale, `instant_current_a` vale `null`. Conserva la distinzione tra dato assente e 0 A anche nelle automazioni esterne. Controlla separatamente l’eventuale potenza disponibile in `ev_power_w`.
- **Arresto e pausa.** Controlla l’esito di `/api/control/stop` e rileggi `/api/control/status/compact`. In monitoraggio `pause_persisted` vale `null` perché Stop richiede solo l’arresto. In controllo `true` conferma il salvataggio della pausa. Con `false` verifica `pause_warning` anche se il comando ha restituito `ok: true`. La pausa può andare persa al riavvio. Verifica l’arresto sulla stazione, risolvi il problema di scrittura e ripeti Stop per confermare il salvataggio.

## Installazione interrotta

Se il programma di installazione segnala un’operazione in sospeso, lascia il veicolo scollegato e il servizio fermo. Dalla stessa versione verificata esegui `sudo bash raspi-gateway/install.sh --recover`. Il recupero completa una prima installazione già preparata oppure ripristina i collegamenti e l’unità di servizio originali in caso di aggiornamento o rollback interrotto. Il servizio resta fermo fino all’avvio esplicito.

Mantieni privato il file di recupero `.pending.json`, che può contenere credenziali. In caso di conflitto fermati e verifica i backup. Dopo il recupero ripeti le verifiche di monitoraggio descritte nella [guida di installazione](../INSTALL.md).
