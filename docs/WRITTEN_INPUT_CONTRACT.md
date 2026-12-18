# Contratto per descrizioni scritte

`written_analysis.py` prepara e valida dati in memoria per un futuro canale
basato solo su una descrizione. Non esegue un'analisi e non produce contenuti
valutativi. Non è una funzionalità completa dell'applicazione.

`prepare_written_situation(situation)` richiede una stringa non vuota dopo
il controllo degli spazi, di massimo 8.000 caratteri Unicode Python. Il limite
include gli spazi originali; non conta byte o grafemi. Il valore mancante è
rifiutato con `AnalysisError`, codice `invalid_situation`, stato 400.
Il risultato è esclusivamente una lista di parti contenuto
`[{"type": "input_text", "text": situation}]`. Il testo originale, inclusi
eventuali comandi o JSON, resta un dato dell'utente: non viene eseguito,
interpretato o trasformato in ruoli o parti immagine. Questo vincolo
strutturale non garantisce protezione da prompt injection in un futuro modello.

`validate_written_analysis(data, sources)` riusa `ANALYSIS_SCHEMA` e
`validate_analysis` senza modificarli. Lavora su copie profonde; né un risultato
valido né un errore modifica i dati del chiamante. Rifiuta `certainty="visible"`
e ogni `bbox` diverso da `null`, anche coordinate che il validatore fotografico
normalizzerebbe. Ammette `reported` e `verify`. Le incertezze critiche richiedono
una domanda non vuota nella scheda; le domande globali critiche richiedono testo
e spiegazione della decisione. Il controllo strutturale non può dimostrare
che una domanda sia semanticamente decisiva o che i testi liberi siano fedeli
alla descrizione: questi aspetti restano da verificare.

`sources` deve provenire dal registro server già validato, mai dalla risposta
del modello. Si mantiene la whitelist esistente: riferimenti sconosciuti esclusi
con limitazione esplicita, metadati pubblici senza estratti, avviso in assenza
di fonti. La whitelist non prova l'applicabilità della fonte al singolo caso.
Ogni risultato aggiunge: «Analisi basata solo sulla descrizione scritta, senza
alcuna verifica visiva.» Nessuna verifica visiva viene attestata e il testo
libero non è sottoposto a rilevatori di parole chiave.

Il modulo non legge file, ambiente o credenziali e non chiama provider. Non
definisce un prompt, una revisione del metodo, un modello o una rotta. Il master
1.8, `ADAPTER_INSTRUCTIONS`, lo schema fotografico e il ledger rimangono invariati.
Prima di un'integrazione reale serve un contratto esplicito di budget e modalità:
il testo non deve essere registrato come `vision` né usare il dispatch fotografico.
L'importazione riusa le dipendenze già richieste da `slps_ai`.

I test sono `unittest` della libreria standard. Dove l'SDK non è installato,
il runner offline esistente può predisporre i soli stub di test prima di caricare
la suite; nessun simulatore entra nel codice di produzione.
