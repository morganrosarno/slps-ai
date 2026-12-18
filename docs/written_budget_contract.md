# Contratto offline per la prenotazione testuale

`written_budget_contract.py` aggiunge un piano immutabile per collegare una
`WrittenRequest` al registro budget. È un incremento preparatorio: non esegue
analisi né invia richieste.

`WrittenReservationPlan` copia e ricontrolla il contenuto testuale, l'uso massimo,
il profilo e il tariffario. Il digest include il binding della richiesta,
l'impronta del profilo, l'impronta del tariffario e l'ordinale. Un cambiamento
successivo degli oggetti originali non modifica il piano; una manomissione del
piano con binding obsoleto viene rifiutata prima di accedere al registro.
Queste verifiche sono controlli di coerenza in codice locale fidato, non firme
crittografiche contro codice ostile eseguito nello stesso processo.

`reserve_written_plan` richiede un profilo esplicito solo testo:
`max_text == max_subrequests`, `max_vision == max_transcription == 0`.
Profilo e tariffario del guard devono coincidere con quelli del piano.
Il registro deve essere già migrato allo schema 3 con la procedura esplicita
esistente. L'adapter non migra il database. Lo schema 2 fallisce prima della
creazione del lavoro. Una prenotazione che supera il tetto lascia eventualmente
un lavoro vuoto, senza aggiungere passività o sotto-richieste.

Il risultato è una `Reservation` privata. Non costituisce autorizzazione a
chiamare un provider. Il modulo non espone callback di trasporto, dispatcher,
lettura di credenziali o integrazione con route applicative. L'opzione
`persist_recovery` mantiene il comportamento esistente del registro: recupero
locale per riconciliazione, con verifica della ricevuta dopo il recupero.
Duplicati, tetto, quote, ricevute, incertezza e recupero restano responsabilità
della macchina a stati del guard. Una prenotazione duplicata non viene ritentata.

I test usano soltanto metodo e casi sintetici. Un falso invio definito nel test
verifica l'ordine prenotazione → transizione persistita a `dispatched` → falso
invio. Questo non aggiunge un percorso di invio al prodotto. I test coprono anche
identità stabile, copie indipendenti, manomissioni, duplicati, quota e tetto,
riuso della ricevuta, timeout e recupero dopo riapertura del registro.

Restano esclusi: stima affidabile dei token, approvazione del prezzo o del
modello, autenticazione del metodo, parsing delle ricevute di un provider,
trasporto reale, validazione semantica di una risposta generata e attivazione
del canale scritto. `require_text_budget_support` continua a bloccare sempre
l'invio. La preparazione del piano non consulta nuovamente metodo o fonti.
