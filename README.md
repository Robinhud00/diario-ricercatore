# 🔬 Diario del Ricercatore

> I tuoi dati e le chiavi API non stanno in questo repository: vivono solo sul tuo computer in `~/DiarioRicercatore/` (vedi «Dove sono i dati»). L'app non invia nulla online, salvo i testi che scegli tu di mandare all'AI (Claude o Gemini) e, se lo attivi, la copia nella tua cartella Google Drive.

**Requisiti:** Python 3 recente (provato con la 3.13; le versioni 3.9+ dovrebbero andare bene), nessuna libreria da installare.
- **Mac:** Python 3 di solito c'è già; altrimenti https://www.python.org/downloads/macos/
- **Windows 10/11:** installa Python da https://www.python.org/downloads/windows/ e **spunta «Add python.exe to PATH»** nella prima schermata dell'installatore. Serve anche `curl`, già incluso in Windows 10/11 aggiornato.
- Linux: `python3 diario_web.py` funziona, ma ChemDraw non è supportato.

## Scaricare
```bash
git clone <URL-DI-QUESTO-REPOSITORY> diario-ricercatore
cd diario-ricercatore
python3 diario_web.py        # Mac/Linux — oppure doppio clic su "Avvia Diario.command"
py -3 diario_web.py          # Windows — oppure doppio clic su "Avvia Diario.bat"
```

*(Versione browser)*

Quaderno di laboratorio digitale per **Mac e Windows**. Si apre nel browser ma gira tutto sul tuo computer: nessuna libreria da installare, serve solo Python 3.

## Avvio (il più semplice possibile)
**Opzione A – app già pronta (consigliata per chi non è esperto).** Nella pagina *Releases* di GitHub (o dal workflow «Crea app pronte», vedi sotto) ci sono `Diario-Windows.zip` e `Diario-Mac-Apple-Silicon.zip`: scarica, estrai, doppio clic. Non serve installare Python. La prima volta Windows (SmartScreen: «Ulteriori informazioni» → «Esegui comunque») e Mac (tasto destro → «Apri») mostrano un avviso perché l'app non è firmata: è normale.

**Opzione B – con Python (tutti i computer).**
- **Windows:** doppio clic su `Avvia Diario.bat`. Se Python non c'è lo installa da solo (winget); se non può, apre la pagina di download con le istruzioni.
- **Mac:** una sola volta `chmod +x ` + trascina `Avvia Diario.command` nel Terminale + Invio; poi doppio clic. In alternativa: `python3 diario_web.py`.

In tutti i casi il Diario **parte in background**: la finestra nera si chiude da sola (o si può chiudere senza paura, non ferma niente). Fare di nuovo doppio clic non lo avvia due volte: riapre solo la scheda del browser. Per spegnerlo usa il pulsante **⏻ Chiudi il Diario** nella barra a sinistra (da terminale: `python3 diario_web.py --stop`). Se nessuno lo usa per 8 ore si spegne da solo. Eventuali errori sono nel file `~/DiarioRicercatore/diario.log`.

**Icona sul Desktop.** Al primo avvio il Diario crea da solo sulla Scrivania l'icona **«Diario del Ricercatore»** (su Mac una piccola app, su Windows un collegamento): da lì in poi basta il doppio clic sull'icona, senza Terminale. Si può ricreare con il pulsante **🖥️ Crea icona sul Desktop** (o `python3 diario_web.py --icona`). Il programma viene copiato in `~/DiarioRicercatore/app/` ed è sempre quella copia a girare (icona, aggiornamenti e avvii da qualsiasi cartella usano lo stesso file, e vince sempre la versione più recente): la cartella scaricata si può spostare o cancellare.

**Interfaccia in inglese.** Il pulsante **🌐 English** nella barra a sinistra mette tutta l'interfaccia in inglese (e **🌐 Italiano** la riporta in italiano). È indipendente dalla «Lingua della voce».

**Niente più `chmod` per chi scarica da GitHub.** Il workflow `.github/workflows/permessi.yml` rimette da solo il permesso di esecuzione a `Avvia Diario.command` a ogni caricamento: chi scarica lo ZIP da GitHub su Mac fa solo doppio clic (la prima volta: tasto destro → Apri).

**Aggiornamenti con un clic.** All'avvio il Diario controlla se su GitHub c'è una versione più nuova di `diario_web.py`: se c'è, compare il pulsante verde **⬆️ Nuova versione: aggiorna ora** (oppure ⚙️ Impostazioni → «⬆️ Cerca aggiornamenti»). Un clic: scarica il file, tiene una copia di quello vecchio in `~/DiarioRicercatore/versioni_precedenti/`, e si riavvia da solo. I dati non vengono toccati. Se invece sostituisci il file a mano, al prossimo avvio il Diario si accorge che la versione accesa è vecchia e la riavvia da solo. (Con l'app pronta .exe/.app l'aggiornamento si fa scaricando la nuova release.)

### Creare le app pronte (una volta, per chi distribuisce)
Su GitHub: **Actions → «Crea app pronte» → Run workflow** (oppure crea una release con un tag, es. `v1.0`). Dopo qualche minuto trovi gli zip in *Artifacts* (e nella release). Le app Mac sono per i chip Apple (M1–M4); sui Mac Intel usa l'opzione B.

## Documenti Word automatici
Ogni volta che scrivi o modifichi un esperimento il Diario crea/aggiorna da solo il suo Word nella cartella `~/DiarioRicercatore/Documenti/`, organizzata come nella barra a sinistra:

```
Documenti/
  Gruppo/
    Sottogruppo/
      Nome esperimento (n.12)/
        Nome esperimento (n.12).docx
        Allegati/   (immagini, file, .cdx…)
```
Se rinomini o sposti un gruppo o un esperimento, le cartelle si spostano di conseguenza; un esperimento eliminato finisce in `Documenti/_Eliminati` (mai cancellato). Con la cartella Google Drive impostata la stessa struttura viene copiata su Drive: **condividi con il supervisore la cartella «Diario del Ricercatore» di Drive e lui vede i Word sempre aggiornati**.
Al primo avvio dopo l'aggiornamento i vecchi Word «piatti» (`esportazioni/` e `Esperimenti/` su Drive) vengono messi in ordine e archiviati in `_gia_riordinati` / `Esperimenti_vecchi` (nulla viene cancellato). Puoi rifarlo quando vuoi con **🗂️ Riordina documenti**; **📂 Cartella documenti** apre la cartella.

## Lingua delle voci e versione inglese
In alto, accanto alla scelta Claude/Gemini, c'è **«Lingua della voce»**: *nativa* o *English*. L'AI (Stila, Correggi, Titolo) scrive nella lingua scelta e il Word ha titoli ed etichette in quella lingua. La scelta si ricorda per le nuove voci.
Il pulsante **🌍 Versione inglese (nuovo Word)** traduce titolo e sezioni e crea un secondo documento nella stessa cartella: `Nome (n.12) - English version.docx`, senza toccare il testo originale. Per aggiornarlo dopo modifiche, premilo di nuovo. (Le tabelle di dati restano come le hai scritte.)

## Documento unico di progetto
A fine progetto: menu **⋯ del gruppo → 📚 Unisci tutto in un documento…** (oppure il pulsante **📚 Documento di progetto**, che permette di scegliere anche un *progetto* invece di un gruppo). Il Diario crea un solo Word con indice e tutti gli esperimenti in ordine di data (sottogruppi compresi), ciascuno su una pagina nuova con le sue figure, tabelle e allegati. Lo trovi in `Documenti/_Riepiloghi/` (e su Drive); è un file a parte, i Word dei singoli esperimenti non cambiano. Con «in inglese» usa le versioni inglesi già create; gli esperimenti senza traduzione vengono segnalati.

## Lo stesso Diario su più computer (ufficio e casa)
⚙️ Impostazioni → **💻 Usa su più computer**. Sul primo computer basta aver impostato Google Drive e sincronizzato. Sul secondo: installa Google Drive per desktop con lo stesso account, apri il Diario, «💻 Usa su più computer» → scegli la cartella «Diario del Ricercatore - Nome» → **Collega**. Gli esperimenti del secondo computer, se ce n'erano, vengono aggiunti al Diario.

Da quel momento esperimenti, gruppi, tabelle, traduzioni e allegati passano da un computer all'altro attraverso la sottocartella `Dati` (un file per esperimento, gli allegati con l'impronta del contenuto nel nome), circa un minuto dopo ogni modifica; l'esperimento aperto si aggiorna da solo. Se lo stesso esperimento viene modificato su due computer prima che si siano sincronizzati, nessuna versione si perde: una compare come «… (versione dall'altro computer)». Anche gli studenti seguiti nel Laboratorio sono gli stessi sui due computer.

**Recupero.** Se l'unico computer si è rotto, su quello nuovo «Collega» alla cartella del Diario in Drive: se c'è solo la copia di sicurezza di una versione vecchia, il Diario la ripristina (database e allegati).

## Laboratorio (per chi segue degli studenti)
Il pulsante **🏛️ Laboratorio** apre la bacheca del supervisore: ogni studente è una scheda con il suo avatar, quando ha aggiornato l'ultima volta e quante novità ci sono. Cliccando si vedono i suoi esperimenti (per gruppo, con «nuovo» / «modificato»), si leggono dentro il Diario e si apre il Word. Quando uno studente aggiunge o modifica qualcosa arriva una notifica di sistema.

Come funziona: non c'è un server, tutto passa dalla cartella Google Drive. Il Diario dello studente, a ogni sincronizzazione (automatica, circa un minuto dopo una modifica), scrive in Drive anche un file `stato.json` con l'elenco e il testo degli esperimenti; il Diario del supervisore legge quel file dalla cartella condivisa.
1. Lo studente imposta la cartella Google Drive nel suo Diario: il Diario crea lì la **sua** cartella, «Diario del Ricercatore - Nome», e la condivide con il supervisore (come Editor).
2. Il supervisore, in Google Drive, fa tasto destro sulla cartella condivisa → «Aggiungi scorciatoia a Drive» (così arriva sul suo computer con Google Drive per desktop).
3. In 🏛️ Laboratorio → «Aggiungi uno studente» sceglie quella cartella.

**Messaggi.** Supervisore e studente possono scriversi: sotto ogni esperimento (il messaggio resta attaccato a quell'esperimento, e lo studente lo trova nella scheda «💬 Messaggi con il supervisore» dentro l'esperimento) oppure nei «Messaggi generali». Arriva una notifica e un pallino sul pulsante Laboratorio. Per i messaggi la cartella va condivisa con il supervisore come **Editor**: ognuno scrive solo il proprio file dentro `Messaggi/`, così Drive non crea conflitti.

**Stanza.** Nella bacheca, «🧪 Stanza» mostra il laboratorio virtuale: ogni studente al suo bancone. Chi ha scritto negli ultimi 15 minuti «sta lavorando» (con il titolo dell'esperimento nel fumetto), chi nelle ultime 8 ore è «in pausa», gli altri non sono in laboratorio. I messaggi non letti compaiono come fumetto.

**Una cartella per ogni Diario.** Ogni Diario scrive solo nella propria cartella «Diario del Ricercatore - Nome», che contiene un file `.diario_proprietario.json` con l'identificativo di quel Diario. Nessun Diario scrive mai in una cartella che porta il segno di un altro: così il Diario del supervisore non può sovrascrivere la cartella dello studente, anche se nel suo Drive c'è la scorciatoia. Chi aveva la vecchia cartella «Diario del Ricercatore» la vede rinominata automaticamente (la condivisione resta). Uno studente può avere più supervisori e un supervisore più studenti.

Le novità si vedono dopo che Drive ha sincronizzato (di solito 1–2 minuti): non è tempo reale. Chi ha accesso alla cartella condivisa vede tutti gli esperimenti dello studente (c'è anche la copia di sicurezza del database).

## Uso
- **＋ Nuovo esperimento**: nome, data, progetto/molecola target.
- Sezioni: Obiettivo, Procedura, Risultati, Note. Salvataggio automatico dopo ogni modifica (⌘S per forzarlo).
- **📁 Gruppi e sottogruppi** (come le tracce di gruppo di Ableton): "📁＋ Gruppo" in alto a sinistra crea un gruppo. Ogni gruppo ha un colore, si apre/chiude con un clic e mostra il numero di esperimenti che contiene. Con il pulsante **⋯** del gruppo: nuovo esperimento dentro il gruppo, nuovo sottogruppo (anche a più livelli), rinomina, colore, archivia, elimina.
  - Per spostare: trascina un esperimento (o un intero gruppo) sopra un gruppo; trascinandolo sullo sfondo dell'elenco torna fuori dai gruppi. In alternativa usa il menu "📁 Gruppo" sotto il nome dell'esperimento.
  - **📦 Archivia**: il gruppo (con tutti i suoi sottogruppi ed esperimenti) scompare dall'elenco laterale. Non viene cancellato nulla: lo ritrovi con il pulsante "📦 Archivio" in basso a sinistra, dove ⋯ → Ripristina lo rimette nell'elenco. La ricerca cerca solo fra gli esperimenti visibili, oppure solo nell'archivio se la vista Archivio è aperta.
  - "Elimina il gruppo" toglie solo il contenitore: gli esperimenti non vengono cancellati e passano al gruppo superiore.
- **📎 Allegati**: "Aggiungi file" oppure trascina i file ChemDraw (.cdx, .cdxml, .cd) o altri file. "Apri" li apre con ChemDraw, "Finder" li mostra nella cartella.
- **Schemi ChemDraw nel Word**: Word non legge i file ChemDraw, quindi serve anche l'immagine dello schema, che compare nel documento Word (sezione "Schema di reazione e strutture", centrata e ridimensionata alla pagina). Due modi:
  1. In ChemDraw seleziona la struttura/lo schema, ⌘C (Ctrl+C su Windows), poi nel Diario premi **📋 Incolla da ChemDraw** (oppure ⌘V / Ctrl+V sulla pagina). Il Diario legge direttamente gli appunti del sistema: allega un PNG nitido (da PDF vettoriale a 288 dpi) e, se ChemDraw lo mette negli appunti, anche l'originale .cdx modificabile.
  2. Oppure in ChemDraw "Salva con nome" PNG (meglio ad alta risoluzione) e trascina il PNG nella pagina. Se ha lo stesso nome del file .cdx/.cdxml vengono abbinati.
  Se un file ChemDraw non ha un'immagine associata, il Diario te lo segnala con un avviso arancione. Sono accettati PNG e JPG.
- **📄 Esporta in Word**: crea un documento .docx dell'esperimento (titolo, data, progetto, sezioni compilate, elenco allegati), lo salva in `~/DiarioRicercatore/esportazioni/` e lo apre. Da Word puoi poi usare File → Esporta/Salva come per ottenere il PDF o un vecchio .doc. Il testo è giustificato, gli elenchi (`-`, `1)`) diventano elenchi, le immagini sono centrate, dimensionate al massimo 16×9 cm con didascalia «Figura n» e le pagine sono numerate.
  *Windows vs Mac:* su Windows ChemDraw può inserire in Word un oggetto OLE modificabile; su Mac non esiste. Il Diario usa quindi lo stesso metodo su entrambi: immagine nitida nel Word + file .cdx originale tra gli allegati (per modificare la struttura si riapre il .cdx con ChemDraw).
- **✨ AI** (agisce sulla sezione dove hai il cursore): Stila, Correggi, In inglese, Suggerisci titolo, Istruzione libera. La proposta compare in una finestra che puoi modificare prima di applicarla.

## 🧪 Disegnare le molecole
Nella card **Allegati**, il pulsante **🧪 Disegna molecola** apre un editor di strutture ([JSME](https://jsme-editor.github.io/), gratuito). Disegni la molecola o lo schema, dai un nome e premi «Aggiungi all'esperimento»: vengono allegati
- un'**immagine PNG** (compare nel documento Word e nell'anteprima) e
- un file **.mol** modificabile (si apre anche con ChemDraw), con lo SMILES mostrato sotto il disegno.

L'editor si carica da internet (jsme-editor.github.io). **Per usarlo anche offline:** scarica JSME dal suo sito, decomprimilo e metti la cartella `jsme` (quella che contiene `jsme.nocache.js`) accanto a `diario_web.py`: viene usata in automatico. La cartella `jsme/` è esclusa da git.

## 🔎 Questa reazione è già stata fatta?
Nella card **Allegati**, il pulsante **🔎 Reazione già fatta?** raccoglie le sostanze dell'esperimento:
- dalla tabella **Reagenti e rese** (nomi e ruoli);
- dai file **ChemDraw** allegati (`.cdxml`, `.cdx`, anche quelli incollati con ⌘V/Ctrl+V) e dai `.mol`/`.sdf` del «Disegna molecola»: le strutture vengono lette dal Diario, trasformate in SMILES e il ruolo (reagente, prodotto, reagente sopra la freccia) viene preso dallo schema di reazione o dalla posizione delle frecce. Le abbreviazioni (OMe, Boc…) vengono espanse se ChemDraw le ha salvate; altrimenti in ChemDraw usa tasto destro → *Expand Label*;
- dalle **immagini** allegate, solo se vuoi: l'AI scelta (Claude o Gemini) legge le strutture disegnate. Va sempre controllato il risultato.

Ogni sostanza viene riconosciuta su **PubChem** (nome IUPAC, formula, CID). Poi il Diario cerca:
- **nel tuo Diario** gli esperimenti con le stesse sostanze («stessa reazione» se ci sono prodotto e reagenti);
- in **PubMed** gli articoli che citano insieme prodotto e reagenti, e nei **brevetti**; se il prodotto è nuovo (non in PubChem) usa le molecole più simili, per trovare reazioni simili;
- con un clic su Google Scholar, Google Patents, Reaxys e SciFinder (il pulsante copia lo SMILES della reazione da incollare nei loro editor).

Con «📝 Aggiungi i nomi IUPAC alle Note» i nomi finiscono nell'esperimento (e nel Word). Serve la connessione a internet; le risposte di PubChem restano in memoria per non ripetere le richieste.

## 🧭 Schema di sintesi e presentazione PowerPoint
Dal menu **📂 Documenti ▾** (o dal menu di un gruppo) → **🧭 Schema e presentazione**. Scegli gruppo o progetto e la lingua:
- l'**AI** (Claude o Gemini) legge gli esperimenti (procedura, risultati, tabella reagenti, strutture ChemDraw/MOL) e, se le reazioni sono collegate (il prodotto di una è il reagente della successiva), ricostruisce lo **schema di sintesi**: strutture disegnate quando ci sono (con l'editor JSME), condizioni sopra la freccia, resa sotto, passaggi non riusciti tratteggiati in rosso;
- con **📊 Crea la presentazione PowerPoint** nasce un `.pptx` in `Documenti/_Riepiloghi`: titolo, schema, un **capitolo per ogni tipo di reazione** (le reazioni dello stesso tipo finiscono insieme), una diapositiva per esperimento con reagenti, condizioni, resa, esito e la struttura, e le conclusioni. Anche gli esperimenti non riusciti sono inclusi, come feedback negativo.

Le strutture vengono prese dai file ChemDraw (.cdx, .cdxml, anche incollati) e .mol di ogni esperimento; se un esperimento ha solo l'immagine della struttura, la legge l'AI (una volta sola). Ogni molecola riceve il nome IUPAC da PubChem e compare nello schema sotto l'etichetta usata nel quaderno (FM03…). Il pannello «🔍 Strutture trovate negli esperimenti» dice cosa è stato letto e da quale file.

Quando un composto non ha un file ChemDraw ma la struttura si deduce senza ambiguità (rimozione del Boc, SNAr, ammide…), l'AI la propone: nello schema è segnata «struttura dedotta dall'AI». **Clic su una molecola dello schema** per correggerla nell'editor (o scrivendo lo SMILES) e cambiarne il nome: la correzione vale in tutto lo schema e nella presentazione, e resta salvata.

**RDKit (facoltativo):** con il pulsante «🧪 Installa RDKit» nella finestra dello schema il Diario installa la libreria chimica gratuita RDKit (circa 30 MB): legge i file ChemDraw con il lettore ufficiale e disegna le molecole anche senza internet.

L'AI usa solo i dati scritti nel Diario: va sempre controllato. Lo schema resta in memoria (anche in `Documenti/_Riepiloghi`, quindi su Drive): riaprendo la finestra ricompare subito e l'AI viene richiamata solo con «↻ Rifai con l'AI».

## ☁️ Google Drive (sincronizzazione e backup)
Serve l'app **Google Drive per desktop**: crea una cartella sincronizzata (Mac: di solito `~/Library/CloudStorage/GoogleDrive-…/Il mio Drive`; Windows: un'unità tipo `G:\Il mio Drive`). In «🔑 Chiavi API e impostazioni» → **Cartella di Google Drive** premi «🔎 Cerca Google Drive» (o scrivi il percorso) e salva.

Nella cartella scelta l'app crea **Diario del Ricercatore/** con:
- `Esperimenti/` — un documento **Word** per ogni esperimento (aggiornato quando lo modifichi);
- `Backup/` — copia del database e degli allegati.

Si aggiorna da solo ogni 5 minuti se hai fatto modifiche, a ogni «📄 Esporta in Word» e con il pulsante **☁️ Sincronizza con Drive**. Il database di lavoro resta sempre in `~/DiarioRicercatore/` (non in Drive: una cartella sincronizzata può rovinare un database aperto). È una copia a senso unico: le modifiche fatte su Drive non tornano nel Diario.

## 🧭 Settori e strumenti
Al primo avvio scegli il tuo settore (anche più di uno); il pulsante **🧭 Settore** lo cambia. Il primo settore scelto decide i titoli delle sezioni (per esempio «Materiali e metodi» per biologia e microbiologia), i titoli nel Word e lo stile dell'AI. Nella scheda **📈 Dati e grafici** di ogni esperimento compaiono gli strumenti del tuo settore; «Altri strumenti…» apre tutti gli altri. Ogni strumento si salva nell'esperimento e finisce nel Word (riassunto, tabella e, se vuoi, il grafico).

| Settore | Strumenti |
|---|---|
| **Chimica (sintesi)** | Reagenti e rese (mmol, equivalenti, concentrazione, resa dal reagente limitante), scheda di caratterizzazione (aspetto, p.f., Rf, NMR, MS, HPLC, IR, [α]D), **lastra TLC** (numero di macchie, Rf ed etichetta di ognuna, macchie trascinabili; la lastra si allarga in base al numero di corsie; disegnata e allegabile al Word), disegno molecole e ChemDraw |
| **Farmacologia / biochimica** | Dose-risposta con IC50/EC50 e intervallo di confidenza al 95% (fit a 4 parametri), cinetica enzimatica (Km, Vmax), scheda del saggio, confronto tra gruppi |
| **Biologia molecolare e cellulare** | Piastra a 96 pozzetti (layout e valori, sottrazione del bianco, normalizzazione, test), qPCR (ΔCt, ΔΔCt, fold change), scheda campioni e reagenti (linea cellulare, anticorpi e lotti) |
| **Microbiologia** | Conte CFU (30-300 colonie, diluizioni), MIC, curva di crescita (tempo di raddoppio), scheda ceppo e condizioni |
| **Materiali / fisica / ingegneria** | Misure x-y con fit (retta, polinomio, esponenziale, legge di potenza), tabella libera con grafico, scheda materiale e condizioni di misura |
| **Informatica e dati** | Tabella parametri/metriche con grafico, confronto tra gruppi, scheda ambiente e riproducibilità (commit, versioni, seed, hardware) |

**Grafici di testo** (dose-risposta, x-y, barre, tabella libera): incolla i dati da Excel (tab o «;»), il grafico si aggiorna mentre scrivi. Asse x e y anche logaritmici. Barre con media ± DS e singoli punti, test t di Welch o ANOVA. I calcoli (fit, intervalli di confidenza, p) sono stati confrontati con SciPy.

## ⚗️ ChemDraw
Il pulsante **⚗️ ChemDraw** in alto apre l'app ChemDraw. La cerca da sola in Applicazioni (Mac) o in Programmi (Windows, `ChemDraw.exe`); se non la trova ti chiede il nome (es. `ChemDraw 23.1`) o il percorso e se lo ricorda. Puoi cambiarlo in "🔑 Chiavi API e impostazioni".

## Scegliere l'AI: Claude o Gemini
Nella barra ✨ sopra le sezioni c'è il menu **🟣 Claude / 🔵 Gemini**: tutte le funzioni (Stila, Correggi, In inglese, Titolo, Istruzione libera) usano il motore scelto, che l'app ricorda. La proposta è sempre da controllare prima di applicarla.

## Chiavi API (per le funzioni AI)
Clic su "🔑 Chiavi API e impostazioni" in basso a sinistra.
- **Claude**: chiave Anthropic da console.anthropic.com → API keys → Create Key. L'uso dell'API è a consumo, separato dall'abbonamento Claude.
- **Gemini**: chiave da aistudio.google.com/apikey. Il modello viene scelto in automatico fra quelli disponibili per la tua chiave (di preferenza un "flash" stabile); se vuoi puoi scriverlo a mano (es. `gemini-2.5-flash`).
- Le chiavi sono salvate solo sul tuo Mac in `~/DiarioRicercatore/config.json`; l'app non le mostra più dopo il salvataggio ("già salvata"), puoi sostituirle o rimuoverle.
- **Chiavi Gemini che iniziano con `AQ.`**: è il nuovo formato di AI Studio e Google segnala che alcune non sono ancora accettate dalle chiamate normali (errore 401 «ACCESS_TOKEN_TYPE_UNSUPPORTED»). Se succede, l'app te lo dice: crea allora una chiave classica (inizia con `AIza`) da Google Cloud Console → API e servizi → Credenziali → Crea credenziali → Chiave API, con l'API «Generative Language» abilitata.

## Dove sono i dati
`~/DiarioRicercatore/` — su Windows `C:\Users\IL_TUO_NOME\DiarioRicercatore\` (database `diario.db`, cartella `allegati/`, `config.json` con la chiave). Per il backup copia quella cartella.

## Sicurezza
Il server ascolta solo su 127.0.0.1 (il tuo Mac) e ogni richiesta richiede un codice casuale generato a ogni avvio.

## Nota sull'AI
L'AI è istruita a non inventare dati e a segnalare con [da completare: …] ciò che manca. Controlla sempre quantità, rese e nomi prima di applicare il testo.

## File del repository
- `diario_web.py` — l'applicazione (server locale + pagina nel browser), un solo file.
- `Avvia Diario.command` — avvio con doppio clic su Mac.
- `.github/workflows/build.yml` — crea le app pronte per Windows e Mac.
- `Avvia Diario.bat` — avvio con doppio clic su Windows.
- `legacy/diario_finestra_nativa.py` — vecchia versione con finestra nativa (richiede `customtkinter`); non più mantenuta.

## Prove automatiche
`python3 tests/test_sync.py` prova la sincronizzazione con una cartella Drive finta; `python3 tests/test_windows.py` prova le parti che cambiano tra Mac e Windows (simulate). `python3 tests/test_presentazione.py` prova schema e PowerPoint (AI simulata). `python3 tests/test_chimica.py` prova la lettura delle strutture ChemDraw/MOL e la ricerca delle reazioni (PubChem simulato). Lavorano in cartelle temporanee e non toccano i tuoi dati.

## Licenza
MIT — vedi il file `LICENSE`.
