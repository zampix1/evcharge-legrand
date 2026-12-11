# Modalità e soglie

**Raspi Auto** usa le letture del misuratore per modulare la ricarica. La potenza di rete è il saldo delle tre fasi. Il controllo verifica separatamente corrente e potenza sulla fase L1 della wallbox.

| Cursore | Effetto |
| --- | --- |
| Rete rapida | Usa il margine disponibile fino alla percentuale scelta se il dato auto è valido. A zero si disattiva |
| Accumulo di casa | Soglia per consentire il contributo dell’accumulo. Il surplus FV può essere usato anche sotto quella soglia |
| Avvio al minimo | Regola facoltativa con rete rapida disabilitata. A zero si disattiva |

Con rete rapida al 60% e auto al 45%, Auto può usare la rete fino alla soglia. Dopo il 60% la ricarica può proseguire con le risorse locali. Il limite finale si imposta sull’auto. Per modificare una soglia, premi il pulsante di conferma della sola riga interessata e controlla il valore letto dal gateway.

Se il dato auto diventa troppo vecchio il contributo rapido da rete viene sospeso. Se il misuratore non è aggiornato, il controllo può richiedere l’arresto. Al ritorno dei dati Auto rivaluta la partenza solo dopo aver verificato margine stabile e tempo di attesa.

## Comandi manuali e arresto

Sul web seleziona **Manuale** e attendi che il Raspberry abiliti **Avvia carica** e **Applica corrente senza avviare**. In Home Assistant il pulsante di avvio manuale chiede conferma e seleziona la modalità prima di inviare la corrente. Uno Stop annulla la sessione manuale su entrambe le plance. Il Raspberry rifiuta i comandi in ritardo della sessione precedente anche se nel frattempo hai selezionato di nuovo Manuale.

La plancia indica **In carica** sopra 0,5 A. Se manca la corrente può confermare la carica tramite la potenza locale sopra 150 W. La corrente rimane indicata come indisponibile. Se mancano entrambe le letture ad auto collegata, **Assorbimento non verificato** invita a controllare la wallbox.

In monitoraggio **Stop wallbox** richiede solo l’arresto. Con i comandi abilitati richiede anche il salvataggio della pausa. L’avviso **Pausa non salvata** segnala che un riavvio può ripristinare la modalità precedente. Controlla l’arresto sulla stazione e la memoria del Raspberry. Una volta risolto il problema, ripeti Stop dalla stessa plancia e verifica la conferma. In Home Assistant la conferma del salvataggio rimuove la notifica persistente creata dal comando.

**Manuale** restituisce il controllo ad Auto allo scollegamento fisico, salvo configurazione diversa. **Pausa** e **OFF** restano tali allo scollegamento. **OFF** disattiva la regolazione automatica e da solo non conferma l’arresto. **HA Primary** richiede un’automazione esterna dedicata. Per la normale plancia HA usa Raspi Auto.

[Dettaglio logico](../SMART_CONTROL.md) · [Home Assistant](../../home-assistant/README.md)
