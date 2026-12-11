# Verifica tecnica

Questa beta è per una wallbox monofase sulla L1 monitorata. Non assumere che numeri di porta, credenziali o soglie di un altro impianto siano validi.

1. Prepara un Raspberry separato seguendo [INSTALL](../INSTALL.md). Seleziona un adattatore KitCom identificato e, se presente, una porta RS485 distinta.
2. Avvia il servizio in monitoraggio. Controlla `/api/access`, `/health` e `/api/control/status/compact`. Verifica collegamento fisico, tensione, corrente, potenza di fase e totale con segno.
3. Controlla per più aggiornamenti che le misure SDM siano fresche. Un valore fotovoltaico o il SOC non sostituiscono il misuratore.
4. Prima dell’abilitazione verifica con un tecnico le soglie del sito, il cablaggio, le protezioni fisiche e la compatibilità del modello. Mantieni il controllo disattivato se manca una verifica.
5. Il passaggio al controllo richiede modifica locale del file di ambiente e riavvio controllato. I comandi autenticati restano subordinati alle verifiche elettriche.
6. Usa il [piano di collaudo](../VALIDATION.md) e conserva privatamente gli esiti. Per anomalie consulta il [playbook](../PLAYBOOK.md).

Il servizio non è un dispositivo di protezione elettrica. Se il Raspberry o il collegamento seriale smettono di funzionare, verifica lo stato reale della stazione.
