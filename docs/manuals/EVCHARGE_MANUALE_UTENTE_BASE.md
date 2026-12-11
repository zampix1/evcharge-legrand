# Uso quotidiano

Apri la dashboard attraverso il collegamento privato predisposto durante l’installazione. Accedi con l’utente `evcharge` e la password del browser. Verifica prima la scritta in alto.

- **Sola lettura** mostra lo stato. Il gateway non regola la potenza e non interviene automaticamente. In monitoraggio **Stop wallbox** richiede solo l’arresto, anche se il misuratore manca.
- **Comandi abilitati** indica che è stato abilitato il controllo. Ogni avvio richiede anche dati elettrici aggiornati e margine sufficiente.
- **Lettura KitCom** mostra l’età del dato USB. Se è scaduta, attendi la nuova lettura prima di impostare la corrente. Stop resta disponibile.
- **Richiesta** indica il limite impostato. Se leggi 12 A richiesti e 0 A reali, l’auto può essere ancora in attesa. I trattini indicano una misura mancante. Se mancano sia **Corrente** sia **Potenza**, verifica l’assorbimento sulla wallbox.

Per la gestione automatica seleziona **Raspi Auto**. Per scegliere la corrente dalla dashboard web segui questi passaggi.

1. Seleziona **Manuale** e attendi la conferma del Raspberry.
2. Regola il cursore. **Applica corrente senza avviare** cambia il limite. **Avvia carica** richiede anche la partenza.
3. Controlla la corrente reale. Dopo uno Stop devi selezionare di nuovo **Manuale** per usare questi pulsanti.

Con i comandi abilitati **Stop wallbox** richiede l’arresto e il salvataggio della pausa. Se compare **Pausa non salvata**, al riavvio il Raspberry potrebbe riprendere la modalità precedente. Controlla la memoria del Raspberry e, risolto il problema, ripeti Stop per confermare la pausa.

Verifica sempre l’esito e il calo della corrente sulla stazione. Se manca la connessione, intervieni dai comandi fisici previsti dal costruttore. Un LED di guasto richiede una verifica prima di tentare un altro avvio.

[Modalità e soglie](EVCHARGE_MANUALE_UTENTE_AVANZATO.md) · [Guida tecnica](EVCHARGE_MANUALE_TECNICO.md)
