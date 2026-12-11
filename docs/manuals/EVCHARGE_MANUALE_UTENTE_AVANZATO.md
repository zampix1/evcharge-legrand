# Modalità e soglie

**Raspi Auto** usa le letture del misuratore per modulare la ricarica. La potenza di rete è il saldo delle tre fasi. Il controllo verifica separatamente corrente e potenza sulla fase L1 della wallbox.

| Cursore | Effetto |
| --- | --- |
| Rete rapida | Usa il margine disponibile fino alla percentuale scelta se il dato auto è valido. A zero si disattiva |
| Accumulo di casa | Soglia per consentire il contributo dell’accumulo. Il surplus FV può essere usato anche sotto quella soglia |
| Avvio al minimo | Regola facoltativa con rete rapida disabilitata. A zero si disattiva |

Con rete rapida al 60% e auto al 45%, Auto può usare la rete fino alla soglia. Dopo il 60% la ricarica può proseguire con le risorse locali. Il limite finale si imposta sull’auto. Per modificare una soglia, premi il pulsante di conferma della sola riga interessata e controlla il valore letto dal gateway.

Se il dato auto diventa troppo vecchio il contributo rapido da rete viene sospeso. Se il misuratore non è aggiornato, il controllo può richiedere l’arresto. Al ritorno dei dati Auto rivaluta la partenza solo dopo aver verificato margine stabile e tempo di attesa.

**Manuale** restituisce il controllo ad Auto allo scollegamento fisico, salvo configurazione diversa. **Pausa** e **OFF** restano tali allo scollegamento. **OFF** disattiva la regolazione automatica e da solo non conferma l’arresto. **HA Primary** richiede un’automazione esterna dedicata. Per la normale plancia HA usa Raspi Auto.

[Dettaglio logico](../SMART_CONTROL.md) · [Home Assistant](../../home-assistant/README.md)
