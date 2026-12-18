# Ledger testuale offline: schema 2 → 3

I test richiedono esclusivamente database sintetici locali, senza credenziali, rete o provider.

La costruzione normale continua a creare schema 2. `SubrequestPlan` riconosce `text` distintamente da `vision` e `transcription`; i limiti massimi testuali non ammettono immagini/audio. Riservare text o avviare nuovi job con quota testuale su schema 2 fallisce con `budget_text_schema_required`, senza persistere il job. Il probe scritto può quindi riportare accettazione del nome, ma non autorizza alcun invio: `written_request.require_text_budget_support` resta incondizionatamente bloccato.

## Migrazione esplicita

Solo in manutenzione trusted, dopo aver arrestato **tutti** i worker, inclusi vecchi processi già avviati:

```python
ledger.migrate_text_schema(workers_quiescent=True)
```

Il flag richiede esattamente `True`: è un'attestazione operativa del chiamante, non rileva né arresta processi. `BEGIN EXCLUSIVE` serializza il DDL con altre connessioni SQLite; non costituisce fencing dei worker. Un vecchio binario che **apre** schema 3 rifiuta la versione prima delle normali operazioni sui job; un'istanza vecchia già inizializzata potrebbe non ricontrollarla. Non riavviare vecchi worker dopo migrazione. Non è previsto downgrade automatico.

Si validano rate fingerprint, integrità SQLite, FK, profili/fingerprint, contatori e limiti, costi massimi/effettivi, binding degli ID, duplicazioni delle ricevute e capability/recovery. Input corrotto viene rifiutato; non viene riparato implicitamente. Tabelle, indici, trigger o altre estensioni fuori dallo schema legacy esatto sono rifiutati senza eliminarli.

Nella stessa transazione si crea la nuova tabella subrequests con CHECK dei tre kind, si copia ogni colonna, si ricrea e copia recovery con FK alla tabella nuova, si eliminano prima recovery e poi subrequests vecchie, si rinominano le nuove, si ricrea l'indice e si aggiunge `max_text=0` ai job. Si aggiorna meta a schema 3 e si rivalidano i dati prima del commit. Non vengono disabilitate FK, usati `writable_schema`, force o `executescript`. Eccezione e arresto brusco dopo il DDL sono provati su DB sintetici: al reopen ripristinano schema, dati e recovery legacy.

Il procedimento segue [SQLite, modifica dello schema](https://www.sqlite.org/lang_altertable.html), evitando rename-old-first. [Python sqlite3, transazioni](https://docs.python.org/3/library/sqlite3.html#transaction-control) documenta il commit implicito di `executescript`, qui evitato anche nell'inizializzazione.

## Compatibilità contabile

`BudgetProfile.max_text` è opzionale e vale zero. Con zero, fingerprint e JSON persistito omettono il campo e restano identici a quelli legacy; rate fingerprint e stable ID legacy non cambiano. La migrazione aggiunge solo la colonna zero, senza riscrivere JSON, fingerprint, ceiling o limiti dei job esistenti. Un profilo diverso per un job esistente resta conflitto: per text occorre un nuovo job con profilo esplicito.

Schema 2 mantiene la forma originale di `JobSnapshot`. Schema 3 restituisce `TextJobSnapshot`, sottoclasse con contatore `text`. I tre contatori contano anche tentativi rilasciati e hanno limiti distinti; il totale e il ceiling sono condivisi nello stesso ledger. Costi e responsabilità includono text senza modificare il calcolo. Capability, recovery in quarantena, prova trusted durevole anche dopo perdita dell'outbox, unicità ledger-wide delle ricevute e replay idempotente rimangono gli stessi.

## Prove riproducibili

`tests/fixtures/legacy_budget_guard.py` è copia byte-identica del modulo legacy offline (commit `b8401ca3467ca372ffad898bb5c81d5fd714c3ee`): SHA-256 `fd4d672cd791d169fd68c6a22e9e43d68e8d787a46e55242b1383681cc320be2`. Non importato dall'app né scoperto come test, serve esclusivamente a subprocess per costruire DB schema 2 popolati e provare il rifiuto del vecchio binario. Il relativo hash viene verificato nei test. Non contiene master o dati utente.

I test standard `unittest` in `test_text_ledger_migration.py` usano due job sintetici con ricevute settled, riserve ancora pendenti, recovery quarantinata e budget residuo. Coprono migrazione/reopen/replay, preservazione esatta delle vecchie colonne, transazione interrotta per eccezione e `os._exit`, vecchio binario, concorrenza di migrazioni/riserve/ricevute, limiti per kind e totale/ceiling, overage, capability/prova/duplicazioni, schema esteso e invarianti corrotti. Nessuna prova è semantica, live o di produzione.

Eseguire dalla directory che contiene `ai_budget_guard.py`: `python -B -m unittest discover -s tests -p test_text_ledger_migration.py -v`. I 20 test di migrazione richiedono solo la libreria standard Python. Le altre suite richiedono le rispettive dipendenze SDK e pytest installate, con le fixture e i mock previsti dai test.
