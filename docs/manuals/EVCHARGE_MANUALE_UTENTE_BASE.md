# Uso quotidiano

Apri la dashboard attraverso il collegamento privato predisposto durante l’installazione. Accedi con l’utente `evcharge` e la password del browser. Verifica prima la scritta in alto.

- **Sola lettura** mostra lo stato. Il gateway non regola la potenza e non interviene automaticamente. Puoi chiedere lo Stop anche se il misuratore manca.
- **Comandi abilitati** indica che è stato abilitato il controllo. Ogni avvio richiede anche dati elettrici aggiornati e margine sufficiente.
- **Richiesta** indica il limite impostato. **Corrente** e **Potenza** mostrano l’assorbimento misurato. Se leggi 12 A richiesti e 0 A reali, l’auto può essere ancora in attesa.

Per la gestione automatica seleziona **Raspi Auto**. Per scegliere la corrente seleziona **Manuale** e regola il cursore. **Applica corrente senza avviare** cambia il limite. **Avvia carica** richiede anche la partenza.

**Stop wallbox** invia la richiesta di arresto. In modalità di controllo lascia in pausa la ripartenza automatica. Verifica sempre l’esito e il calo della corrente sulla stazione. Se manca la connessione, intervieni dai comandi fisici previsti dal costruttore. Un LED di guasto richiede una verifica prima di tentare un altro avvio.

[Modalità e soglie](EVCHARGE_MANUALE_UTENTE_AVANZATO.md) · [Guida tecnica](EVCHARGE_MANUALE_TECNICO.md)
