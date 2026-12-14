# Home Assistant · integrazione facoltativa

La plancia usa le schede native di Home Assistant. Puoi usarla senza integrazione dell’auto, inverter, tariffe, HACS o componenti personalizzati. La regolazione e le protezioni restano sul gateway. Non ci sono automazioni che inviano comandi all’avvio, né notifiche o chiamate a servizi esterni.

## 1. Connessione

Il gateway ascolta di default su `127.0.0.1:8080`. Gli URL seguenti funzionano solo quando Home Assistant e gateway condividono la stessa interfaccia di loopback. Su due macchine o container separati, crea un tunnel privato o un reverse proxy HTTPS autenticato sul Raspberry verso il gateway, limitato a Home Assistant. Il proxy deve inoltrare l’intestazione `Authorization`. Sostituisci in tutti e sei gli URL l’origine con quella raggiungibile **dal server HA**, ad esempio `https://gateway.example.org`. Mantieni la verifica del certificato. Evita l’esposizione del servizio a Internet.

In `/config/secrets.yaml` aggiungi queste chiavi, senza sovrascrivere quelle già presenti. Sostituisci il segnaposto con il valore di `EVCHARGE_API_TOKEN` del gateway e mantieni il prefisso `Bearer `. Non inserire password o token nella dashboard.

```yaml
evcharge_authorization: "Bearer <EVCHARGE_API_TOKEN>"
evcharge_access_url: "http://127.0.0.1:8080/api/access"
evcharge_status_url: "http://127.0.0.1:8080/api/control/status/compact"
evcharge_mode_url: "http://127.0.0.1:8080/api/control/mode"
evcharge_target_url: "http://127.0.0.1:8080/api/control/target-current"
evcharge_config_url: "http://127.0.0.1:8080/api/control/config"
evcharge_stop_url: "http://127.0.0.1:8080/api/control/stop"
```

## 2. Package e plancia

1. Copia `evcharge_smart_control.yaml` in `/config/packages/` e `ev3_dashboard.yaml` in `/config/dashboards/`. Il nome storico del file della plancia è mantenuto per compatibilità.
2. Integra i blocchi seguenti in `configuration.yaml`. Se usi già `homeassistant` o `lovelace`, aggiungi le voci nei blocchi esistenti senza duplicarli.
3. Controlla la configurazione da **Strumenti per sviluppatori → YAML**, quindi riavvia Home Assistant. Per una verifica senza azionamenti lascia il gateway in monitoraggio e non usare Stop.

```yaml
homeassistant:
  packages: !include_dir_named packages

lovelace:
  dashboards:
    ev-charge:
      mode: yaml
      title: EV Charge
      icon: mdi:ev-station
      show_in_sidebar: true
      require_admin: true
      filename: dashboards/ev3_dashboard.yaml
```

Il package presume gli ID standard generati su una nuova installazione. In caso di conflitti controlla le entità `sensor.evcharge_*`, `input_number.evcharge_*` e `script.evcharge_*`. Rimuovi eventuali duplicati prima della migrazione. L’accesso alla plancia è riservato agli amministratori nell’esempio. Valuta separatamente chi può eseguire le azioni e gli script di HA.

## 3. Verifica e utilizzo

- `sensor.evcharge_gateway` si aggiorna ogni 10 secondi e mostra la modalità configurata. Verifica la modalità effettiva, le misure e la motivazione nell’ultima scheda. In caso di dati mancanti controlla rete, token e registri HA.
- `sensor.evcharge_access` controlla ogni 30 secondi se il gateway accetta comandi. Con `disabled` i pulsanti di partenza e modifica sono nascosti. **Stop** resta disponibile con autenticazione anche in monitoraggio se il dispositivo è configurato. In modalità di controllo richiede anche la pausa persistente. Verifica la corrente dopo un arresto. Un errore significa che manca conferma del comando.
- Se il Raspberry conferma Stop ma non riesce a salvare la pausa, HA mostra **Pausa non salvata** nella plancia e crea una notifica persistente per il comando inviato da HA. Al riavvio può riprendere la modalità precedente. Controlla la memoria del Raspberry. Dopo aver risolto, ripeti Stop da HA con i comandi abilitati. La conferma del salvataggio rimuove la notifica.
- **Lettura KitCom** mostra la validità e l’età del campione all’ultimo aggiornamento. Oltre 15 secondi il valore scade. In caso di ripiego su RS485 la corrente e la potenza restano visibili solo se la lettura RS485 è recente. L’avvio manuale richiede una lettura USB valida. Stop resta disponibile.
- La scheda distingue il setpoint dalla corrente locale. Mostra **In carica** sopra 0,5 A. In assenza della corrente può confermare l’assorbimento tramite la potenza locale sopra 150 W. La corrente ignota rimane indisponibile. Con il cavo collegato e 0 A indica **in attesa**. Se mancano entrambe le letture indica **Assorbimento non verificato**.
- **Automatico** abilita `raspi_auto`. L’avvio in **Manuale** richiede una conferma esplicita, seleziona la modalità e usa la sessione restituita dal gateway per inviare la corrente. Uno Stop invalida la sessione, anche se la richiesta di avvio è in ritardo. Se il gateway non conferma la sessione HA annulla l’invio. Installa insieme il gateway e il package della stessa versione. Se la seconda operazione fallisce la modalità può restare manuale. Controlla lo stato e seleziona Automatico per riprendere la regolazione.
- Le soglie in modifica sono bozze locali. Ogni pulsante **Applica** invia una sola soglia. **Soglie sul gateway** mostra i valori confermati. I limiti elettrici restano nella configurazione del Raspberry.
- **Rete rapida** è una soglia di SOC dell’auto, da 0 a 100%. Con dati validi consente il prelievo regolato fino alla soglia. Con valore 0 la funzione si disattiva e può intervenire l’avvio al minimo, anch’esso disattivabile con 0. La soglia dell’accumulo domestico va da 22 a 100%. Questi valori lasciano invariato il limite finale configurato sull’auto.

## Sensori facoltativi per il gateway

Per fornire al gateway il SOC dell’auto o dati FV configura **sul Raspberry** `HA_URL`, un token di Home Assistant `HA_TOKEN` distinto dalla credenziale del gateway, e `EVCHARGE_HA_ENTITIES` con il percorso di un file JSON esterno al repository. Esempio di sole misure aggiuntive, con le letture elettriche già fornite dal misuratore locale.

```json
{
  "sensors": {
    "ev_soc_pct": "sensor.vehicle_soc",
    "ev_soc_updated_at": "sensor.vehicle_last_update",
    "ev_plugged": "binary_sensor.vehicle_plugged",
    "ev_charging": "binary_sensor.vehicle_charging",
    "pv_battery_soc_pct": "sensor.home_battery_soc",
    "pv_battery_power_w": "sensor.home_battery_power",
    "pv_inverter_connected": "binary_sensor.inverter_online",
    "pv_power_w": "sensor.pv_generation"
  }
}
```

Per `pv_battery_power_w` usa watt positivi in scarica. Se hai dati separati per i singoli pacchi, puoi [mappare gli avvisi di un massimo di quattro pacchi](../docs/SMART_CONTROL.md#optional-battery-pack-signals). Prima di attivare il controllo verifica che le soglie fisse del 35% per l’accumulo e di 3,00 V per la cella siano adatte al tuo sistema. La stima del contributo dell’inverter presuppone che sia ripartito in modo uniforme sulle tre fasi.

Adatta gli ID e ometti le voci non disponibili. Usa percentuali 0–100, potenze in W e un timestamp ISO 8601 con fuso orario per l’aggiornamento dell’auto. Per abilitare l’automatico segui la [guida al controllo](../docs/SMART_CONTROL.md). Evita di rimappare come ingressi i sensori `evcharge_*` generati dal package, per non riciclare misure vecchie.

## Bilancio facoltativo

La plancia di base funziona anche senza questo passaggio. Per visualizzare lo storico copia `www/ev3-storico-card.js` in `/config/www/`, aggiungi `/local/ev3-storico-card.js` come risorsa di tipo **Modulo JavaScript** nelle risorse delle dashboard e aggiungi manualmente una scheda con il seguente YAML.

```yaml
type: custom:ev3-storico-card
meter: sensor.wallbox_energy
price: sensor.import_unit_price
grid_estimate: sensor.wallbox_grid_energy
```

- `meter` è obbligatorio. Usa un contatore cumulativo dedicato alla wallbox in kWh con statistiche Recorder `state` e `change`.
- `price` è facoltativo. Richiede un sensore in EUR/kWh con statistiche orarie `mean`. L’algoritmo considera validi i prezzi positivi.
- `grid_estimate` è facoltativo e richiede `price`. Usa i kWh cumulativi da rete attribuiti alla sola wallbox. Il prelievo totale della casa falserebbe il risultato.
- Per visualizzare solo l’energia elimina le ultime due righe. Le stime non disponibili compaiono come `n.d.`. Le anomalie invalidano i periodi interessati senza modificare Recorder.

La scheda è destinata a impianti con fuso `Europe/Rome` e valuta EUR. Legge l’anno corrente ogni cinque minuti. Scarta come anomali incrementi oltre 12 kWh in un’ora e oltre 300 kWh al giorno. È un filtro di visualizzazione per questa classe di wallbox. La scheda non comanda la carica.
