# Preparazione offline di richieste scritte

`written_request.build_written_request` collega il validatore puro della descrizione a un payload Responses solo `input_text`. Richiede modello e limite massimo `Usage` espliciti; non legge credenziali, non costruisce client e non invia richieste. Il limite di input approvato deve coprire metodo, contratto tecnico, registro e descrizione: il builder non stima token e non autorizza costi.

Il metodo passa per `slps_ai.load_master` invariato, con checksum e versione esistenti. Anche il registro passa per `slps_ai.load_sources` e lo schema resta quello condiviso. Il contratto tecnico scritto precisa dati non attendibili, assenza di verifica visiva e coordinate nulle; non modifica il master. Il risultato eventualmente ricevuto in una futura integrazione dovrà passare per `validate_written_analysis`, con il registro dello snapshot della richiesta.

Il payload usa `store=False` e un tetto di output positivo non superiore a `MAX_OUTPUT_TOKENS`, coperto dal limite massimo. Il binding SHA-256 include payload completo, metodo/versione/digest, contratto adapter, fonti e limiti di consumo con modalità esplicita `text`. La serializzazione interna è immutabile; gli accessor restituiscono copie. Il repr non espone contenuto. Lo snapshot contiene dati sensibili e resta solo in memoria: non va scritto nei log o nel ledger.

`probe_text_budget_support` verifica esclusivamente la validazione pura di `SubrequestPlan`, senza aprire database. Il ledger attuale rifiuta `text`: non viene sostituito con `vision`. Anche l'eventuale futura accettazione del solo nome non abilita l'invio. `WrittenRequest` va costruita tramite il builder; il probe rifiuta snapshot malformati con errore depurato `budget_configuration_invalid`. `require_text_budget_support` rifiuta direttamente ogni `WrittenRequest` con `budget_text_unsupported`, senza dipendere dal probe o dal parsing dello snapshot, prima di start_job/reserve/dispatch; tipi diversi ricevono `budget_configuration_invalid`. Nessun punto di invio è aggiunto.

Ledger, profili, fingerprint, schema SQLite, CHECK kind, riserve, ricevute e recovery restano invariati. Un futuro supporto richiede un incremento separato con migrazione dei database esistenti e test di compatibilità completi; questo codice non lo anticipa.

I test usano solo fixture di metodo e fonti. Verificano struttura, binding, isolamento delle copie e rifiuto budget; non costituiscono una prova semantica o live del metodo o del provider.
