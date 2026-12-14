#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# (la riga qui sopra serve: senza, il Python 3.9 dei Mac da' "Non-UTF-8 code" sulle righe molto lunghe)
"""
Diario del Ricercatore - versione browser (nessuna libreria da installare)
- Esperimenti con nome, data, progetto e sezioni di testo
- Allegati ChemDraw (.cdx, .cdxml, .cd) e qualsiasi altro file
- Assistente AI (Claude) per stilare / correggere / tradurre il testo
Dati in ~/DiarioRicercatore (stesso archivio della versione con finestra nativa).
Il server ascolta solo su 127.0.0.1 (il tuo computer), non e' raggiungibile da altri.
"""
import os
import sys
import json
import shutil
import sqlite3
import secrets
import tempfile
import threading
import subprocess
import datetime
import webbrowser
import re
import io
import struct
import zipfile
import urllib.parse
import urllib.request
import mimetypes
import time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"

# Su Windows il terminale puo' non supportare le emoji: non deve mai bloccare l'avvio
for _st in (sys.stdout, sys.stderr):
    try:
        _st.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

APP_DIR = os.path.expanduser("~/DiarioRicercatore")
# Versione del programma: va aumentata a ogni rilascio (la copia con il numero piu' alto vince).
APP_VERSION = "2026.12.14.6"
# Copia "installata": e' sempre questa a girare, cosi' icona, aggiornamenti e avvii da cartelle diverse usano lo stesso file.
INSTALL_PATH = os.path.join(APP_DIR, "app", "diario_web.py")
ATT_DIR = os.path.join(APP_DIR, "allegati")
DB_PATH = os.path.join(APP_DIR, "diario.db")
CFG_PATH = os.path.join(APP_DIR, "config.json")
MODEL = "claude-sonnet-5-5"
TOKEN = secrets.token_urlsafe(24)

os.makedirs(ATT_DIR, exist_ok=True)

# ---------------- AI ----------------
BASE_RULES = (
    "Sei un assistente per chimici di laboratorio che scrivono il quaderno di laboratorio. "
    "Non inventare MAI dati: conserva esattamente quantita', unita', rese, temperature, tempi, "
    "nomi di reagenti/solventi, numeri di composto e sigle (es. NG012, FM03). "
    "Se manca un'informazione importante, segnalala tra parentesi quadre come [da completare: ...]. "
    "Rispondi SOLO con il testo risultante, senza commenti, senza virgolette, senza markdown."
)
MODES = {
    "stila": (
        "Riscrivi il testo come sezione sperimentale professionale in stile articolo scientifico "
        "(ACS): forma impersonale/passato, frasi chiare, ordine cronologico, quantita' con unita' "
        "e mmol/equivalenti se presenti nel testo, work-up e purificazione ben distinti. "
        "Mantieni la lingua del testo originale."
    ),
    "correggi": (
        "Correggi solo ortografia, grammatica e punteggiatura, senza cambiare lo stile ne' il "
        "contenuto. Mantieni la lingua del testo originale."
    ),
    "inglese": "Traduci in inglese scientifico, stile sezione sperimentale (past tense, impersonal).",
    "titolo": (
        "Proponi UN titolo breve e descrittivo (max 10 parole) per questo esperimento, "
        "nella lingua del testo. Solo il titolo."
    ),
}


_cfg_lock = threading.RLock()


class _Cfg(dict):
    """Impostazioni lette da config.json; ricorda com'erano, cosi' al salvataggio scrive solo cio' che e' cambiato."""
    _orig = None


def _cfg_read_disk():
    for n in range(4):
        try:
            with open(CFG_PATH, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            time.sleep(0.05 * (n + 1))
    return {}


def load_cfg():
    with _cfg_lock:
        d = _cfg_read_disk()
    c = _Cfg(d)
    c._orig = json.loads(json.dumps(d))
    return c


def save_cfg(cfg):
    """Scrittura sicura: rilegge il file e applica solo le chiavi modificate (piu' parti del Diario salvano insieme),
    poi sostituisce il file in un colpo solo (mai un file scritto a meta')."""
    with _cfg_lock:
        orig = getattr(cfg, "_orig", None)
        if orig is None:
            new = dict(cfg)
        else:
            new = _cfg_read_disk()
            for k in set(orig) | set(cfg):
                if k not in cfg:
                    new.pop(k, None)
                elif k not in orig or orig[k] != cfg[k]:
                    new[k] = cfg[k]
        os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
        tmp = CFG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(new, f)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, CFG_PATH)
        if isinstance(cfg, _Cfg):
            cfg._orig = json.loads(json.dumps(dict(cfg)))


ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
_gemini_model_cache = {}


def get_api_key():
    return (os.environ.get("ANTHROPIC_API_KEY") or load_cfg().get("api_key", "")).strip()


def get_gemini_key():
    return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            or load_cfg().get("gemini_key", "")).strip()


def check_key_chars(key):
    if any(c in key for c in '"\\\n\r \t'):
        raise RuntimeError("La chiave API contiene caratteri non validi (spazi o a capo): reinseriscila.")


def curl_json(url, headers, body=None, timeout=150, who="il servizio AI"):
    """Chiamata HTTP con curl (gia' presente su macOS e su Windows 10/11, usa i certificati di sistema).
    La chiave e i dati non finiscono mai nella riga di comando."""
    for v in [url] + list(headers.values()):
        if any(c in v for c in '"\\\n\r'):
            raise RuntimeError("Valore non valido nella richiesta (caratteri speciali nella chiave?).")
    tmp = None
    try:
        lines = ['url = "%s"' % url] + ['header = "%s: %s"' % kv for kv in headers.items()]
        lines += ["silent", "show-error", "max-time = %d" % timeout]
        if body is not None:
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
                tf.write(json.dumps(body))
                tmp = tf.name
            lines.append('data-binary = "@%s"' % tmp.replace("\\", "/"))
        p = subprocess.run(["curl", "-K", "-"], input="\n".join(lines), capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout + 20)
    except FileNotFoundError:
        raise RuntimeError("curl non trovato sul sistema (su Windows serve Windows 10 o 11 aggiornato).")
    except subprocess.TimeoutExpired:
        raise RuntimeError("Timeout: %s non ha risposto in tempo." % who)
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)
    if p.returncode != 0:
        raise RuntimeError("Connessione a %s fallita: %s" % (who, p.stderr.strip() or "errore di rete"))
    try:
        return json.loads(p.stdout)
    except Exception:
        raise RuntimeError("Risposta non valida da %s: %s" % (who, p.stdout[:200]))


def ask_claude(system, user, max_tokens=3000):
    key = get_api_key()
    if not key:
        raise RuntimeError("NOKEY:claude")
    check_key_chars(key)
    out = curl_json(
        ANTHROPIC_URL,
        {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        {"model": MODEL, "max_tokens": max_tokens, "system": system,
         "messages": [{"role": "user", "content": user}]},
        who="Claude")
    if out.get("type") == "error":
        raise RuntimeError("Errore API Claude: " + (out.get("error") or {}).get("message", "errore API"))
    text = "".join(b.get("text", "") for b in out.get("content", []) if isinstance(b, dict)).strip()
    if not text:
        raise RuntimeError("Claude ha restituito una risposta vuota.")
    return text


def gemini_pick_model(names):
    """Sceglie il modello Gemini di testo piu' adatto fra quelli disponibili per la chiave:
    preferisce i modelli stabili, poi la famiglia 'flash' (veloce, di solito inclusa nel piano gratuito),
    poi la versione piu' recente."""
    best, best_key = None, None
    for n in names:
        m = re.match(r"^models/(gemini-(\d+(?:\.\d+)*)-(flash-lite|flash|pro)(?:-(.+))?)$", n)
        if not m:
            continue
        full, ver, kind, rest = m.group(1), m.group(2), m.group(3), m.group(4) or ""
        if re.search(r"image|tts|live|audio|embed|vision|computer|robot|native|customtools|thinking|learnlm", rest):
            continue
        stable = 0 if re.search(r"preview|exp", rest) else 1
        key = (stable, {"flash": 3, "flash-lite": 2, "pro": 1}[kind],
               tuple(int(x) for x in ver.split(".")), -len(rest))
        if best_key is None or key > best_key:
            best, best_key = full, key
    return best


def gemini_error(out, key):
    err = out.get("error") or {}
    msg = s(err.get("message")) or "errore sconosciuto"
    code, status = err.get("code"), s(err.get("status"))
    blob = json.dumps(err)
    if (code in (401, 403) or status in ("UNAUTHENTICATED", "PERMISSION_DENIED")
            or "ACCESS_TOKEN_TYPE_UNSUPPORTED" in blob or "API key not valid" in msg):
        hint = "Google ha rifiutato la chiave. "
        if key.startswith("AQ."):
            hint += ("Le chiavi che iniziano con «AQ.» (il nuovo formato di AI Studio) non sono ancora accettate "
                     "da tutte le connessioni. Prova a creare una chiave classica (inizia con «AIza») da Google Cloud "
                     "Console → API e servizi → Credenziali → Crea credenziali → Chiave API, con l'API "
                     "«Generative Language» abilitata; oppure usa Claude. ")
        else:
            hint += "Controlla di averla copiata per intero e che l'API Gemini sia abilitata per il progetto. "
        return RuntimeError(hint + "(Dettaglio Google: " + msg + ")")
    if code == 429 or status == "RESOURCE_EXHAUSTED":
        return RuntimeError("Gemini: limite di richieste o quota esaurita. Riprova fra poco. (" + msg + ")")
    return RuntimeError("Errore Gemini: " + msg)


def gemini_model(key):
    fixed = s(load_cfg().get("gemini_model")).strip()
    if fixed:
        return fixed
    if _gemini_model_cache.get("m"):
        return _gemini_model_cache["m"]
    out = curl_json(GEMINI_BASE + "/models?pageSize=200", {"x-goog-api-key": key}, who="Gemini")
    if out.get("error"):
        raise gemini_error(out, key)
    names = [m.get("name", "") for m in out.get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    pick = gemini_pick_model(names)
    if not pick:
        raise RuntimeError("Nessun modello Gemini di testo disponibile per questa chiave. "
                           "Puoi scrivere a mano il nome del modello in «Chiavi API e impostazioni».")
    _gemini_model_cache["m"] = pick
    return pick


def ask_gemini(system, user):
    key = get_gemini_key()
    if not key:
        raise RuntimeError("NOKEY:gemini")
    check_key_chars(key)
    model = gemini_model(key)
    out = curl_json(
        "%s/models/%s:generateContent" % (GEMINI_BASE, model),
        {"x-goog-api-key": key, "content-type": "application/json"},
        {"systemInstruction": {"parts": [{"text": system}]},
         "contents": [{"role": "user", "parts": [{"text": user}]}],
         "generationConfig": {"temperature": 0.3}},
        who="Gemini")
    if out.get("error"):
        if (out["error"].get("code") == 404 or out["error"].get("status") == "NOT_FOUND"):
            _gemini_model_cache.clear()   # il modello scelto automaticamente non esiste piu': si riscegliera'
        raise gemini_error(out, key)
    blocked = (out.get("promptFeedback") or {}).get("blockReason")
    if blocked:
        raise RuntimeError("Gemini ha bloccato la richiesta (%s). Riprova con un testo diverso o usa Claude." % blocked)
    cands = out.get("candidates") or []
    parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
    if not text:
        fr = cands[0].get("finishReason") if cands else ""
        raise RuntimeError("Gemini ha restituito una risposta vuota" + (" (%s)" % fr if fr else "") + ".")
    return text


# ---------------- DB ----------------
def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    con = db()
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS experiments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT, date TEXT, project TEXT,
            obiettivo TEXT DEFAULT '', procedura TEXT DEFAULT '',
            risultati TEXT DEFAULT '', note TEXT DEFAULT '',
            updated TEXT
        );
        CREATE TABLE IF NOT EXISTS attachments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            exp_id INTEGER, filename TEXT, path TEXT
        );
        CREATE TABLE IF NOT EXISTS doc_index(exp_id INTEGER PRIMARY KEY, dir TEXT);
        CREATE TABLE IF NOT EXISTS datasets(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            exp_id INTEGER, title TEXT, kind TEXT, payload TEXT, updated TEXT
        );
        CREATE TABLE IF NOT EXISTS exp_groups(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT, parent_id INTEGER, color TEXT,
            collapsed INTEGER DEFAULT 0, archived INTEGER DEFAULT 0
        );
        """
    )
    # migrazione: i database creati dalle versioni precedenti non hanno la colonna group_id
    cols = [r["name"] for r in con.execute("PRAGMA table_info(experiments)")]
    if "group_id" not in cols:
        con.execute("ALTER TABLE experiments ADD COLUMN group_id INTEGER")
    if "lang" not in cols:
        con.execute("ALTER TABLE experiments ADD COLUMN lang TEXT DEFAULT ''")
    con.execute("CREATE TABLE IF NOT EXISTS my_messages(id TEXT PRIMARY KEY, exp_id INTEGER, text TEXT, time TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS msg_seen(id TEXT PRIMARY KEY)")
    con.execute("CREATE TABLE IF NOT EXISTS translations(exp_id INTEGER PRIMARY KEY, name TEXT, obiettivo TEXT, procedura TEXT, risultati TEXT, note TEXT, updated TEXT)")
    con.commit()
    multi_migrate(con)
    con.close()


def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def s(v):
    return "" if v is None else str(v)


# ---------------- API ----------------
def api_list(d):
    q = "%" + s(d.get("q")).strip() + "%"
    con = db()
    rows = con.execute(
        "SELECT id,name,date,project,group_id FROM experiments "
        "WHERE name LIKE ? OR project LIKE ? OR obiettivo LIKE ? OR procedura LIKE ? "
        "ORDER BY updated DESC, id DESC",
        (q, q, q, q),
    ).fetchall()
    con.close()
    return {"items": [dict(r) for r in rows]}


def api_get(d):
    con = db()
    row = con.execute("SELECT * FROM experiments WHERE uid=?", (s(d["uid"]),)).fetchone() if d.get("uid") else None
    if row is None:
        row = con.execute("SELECT * FROM experiments WHERE id=?", (int(d["id"]),)).fetchone()
    if not row:
        con.close()
        raise RuntimeError("Esperimento non trovato.")
    atts = con.execute("SELECT id,filename FROM attachments WHERE exp_id=? ORDER BY id", (row["id"],)).fetchall()
    tr = con.execute("SELECT * FROM translations WHERE exp_id=?", (row["id"],)).fetchone()
    con.close()
    return {"exp": dict(row), "attachments": [dict(a) for a in atts], "translation": dict(tr) if tr else None}


def api_tr_save(d):
    """Salva le modifiche fatte a mano alla versione inglese (il Word inglese si aggiorna da solo)."""
    con = db()
    con.execute("UPDATE translations SET name=?,obiettivo=?,procedura=?,risultati=?,note=?,updated=? WHERE exp_id=?",
                (s(d.get("name")).strip(), s(d.get("obiettivo")), s(d.get("procedura")), s(d.get("risultati")), s(d.get("note")), now(), int(d["id"])))
    con.commit()
    con.close()
    return {}


def api_new(d):
    con = db()
    gid = d.get("group_id")
    if gid is not None:
        gid = int(gid)
        if not con.execute("SELECT 1 FROM exp_groups WHERE id=?", (gid,)).fetchone():
            gid = None
        else:
            con.execute("UPDATE exp_groups SET collapsed=0 WHERE id=?", (gid,))
    cur = con.execute(
        "INSERT INTO experiments(name,date,project,updated,group_id,lang) VALUES(?,?,?,?,?,?)",
        ("New experiment" if load_cfg().get("ui_lang") == "en" else "Nuovo esperimento", datetime.date.today().strftime("%d/%m/%Y"), "", now(), gid, load_cfg().get("lang_default") or ""),
    )
    new_id = cur.lastrowid
    con.execute("UPDATE experiments SET uid=?, num=?, created=?, origin=? WHERE id=?", (_uid(), new_id, msg_now(), install_id(), new_id))
    con.commit()
    con.close()
    return {"id": new_id}


def clone_exp(con, eid, suffix):
    """Copia completa di un esperimento (testo, tabelle, traduzione, allegati). Ritorna il nuovo id."""
    r = con.execute("SELECT * FROM experiments WHERE id=?", (eid,)).fetchone()
    nid = con.execute("INSERT INTO experiments(name,date,project,obiettivo,procedura,risultati,note,updated,group_id,lang,uid,created,origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (s(r["name"]) + " " + suffix, r["date"], r["project"], r["obiettivo"], r["procedura"], r["risultati"], r["note"], now(),
                       r["group_id"], r["lang"], _uid(), now(), install_id())).lastrowid
    con.execute("UPDATE experiments SET num=? WHERE id=?", (nid, nid))
    for x in con.execute("SELECT title,kind,payload FROM datasets WHERE exp_id=? ORDER BY id", (eid,)).fetchall():
        con.execute("INSERT INTO datasets(exp_id,title,kind,payload,updated) VALUES(?,?,?,?,?)", (nid, x["title"], x["kind"], x["payload"], now()))
    tr = con.execute("SELECT * FROM translations WHERE exp_id=?", (eid,)).fetchone()
    if tr:
        con.execute("INSERT INTO translations(exp_id,name,obiettivo,procedura,risultati,note,updated) VALUES(?,?,?,?,?,?,?)",
                    (nid, tr["name"], tr["obiettivo"], tr["procedura"], tr["risultati"], tr["note"], now()))
    for a in con.execute("SELECT filename, path FROM attachments WHERE exp_id=? ORDER BY id", (eid,)).fetchall():
        d = os.path.join(ATT_DIR, str(nid))
        os.makedirs(d, exist_ok=True)
        dest = os.path.join(d, a["filename"])
        try:
            shutil.copyfile(a["path"], dest)
        except OSError:
            continue
        con.execute("INSERT INTO attachments(exp_id,filename,path) VALUES(?,?,?)", (nid, a["filename"], dest))
    return nid


def api_save(d):
    con = db()
    eid = int(d["id"])
    row = None
    if d.get("uid"):     # l'esperimento puo' aver cambiato numero dopo una sincronizzazione
        row = con.execute("SELECT * FROM experiments WHERE uid=?", (s(d["uid"]),)).fetchone()
    if row is None:
        row = con.execute("SELECT * FROM experiments WHERE id=?", (eid,)).fetchone()
    if row is None:
        con.close()
        raise RuntimeError("Esperimento non trovato.")
    eid, copy_id = row["id"], None
    base = d.get("base")
    if base and s(row["updated"]) != s(base) and _pulled_ids.get(eid) == row["updated"]:
        # mentre scrivevi qui e' arrivata una versione dall'altro computer: la tengo come copia
        with _multi_lock:
            copy_id = clone_exp(con, eid, VERSION_ALTRO)
        _data_ver["n"] += 1
        _data_ver["conflicts"] += 1
    stamp = now()
    con.execute(
        "UPDATE experiments SET name=?,date=?,project=?,obiettivo=?,procedura=?,risultati=?,note=?,lang=?,updated=? WHERE id=?",
        (s(d.get("name")).strip(), s(d.get("date")).strip(), s(d.get("project")).strip(),
         s(d.get("obiettivo")), s(d.get("procedura")), s(d.get("risultati")), s(d.get("note")),
         "en" if d.get("lang") == "en" else "", stamp, eid),
    )
    con.commit()
    con.close()
    _pulled_ids.pop(eid, None)
    lg = "en" if d.get("lang") == "en" else ""
    cfg = load_cfg()
    if (cfg.get("lang_default") or "") != lg:
        cfg["lang_default"] = lg
        save_cfg(cfg)
    return {"updated": stamp, "id": eid, "conflict_copy": copy_id}


def api_delete(d):
    exp_id = int(d["id"])
    con = db()
    for tb in ("attachments", "datasets", "translations"):
        con.execute("DELETE FROM %s WHERE exp_id=?" % tb, (exp_id,))
    con.execute("DELETE FROM experiments WHERE id=?", (exp_id,))
    con.commit()
    nxt = con.execute("SELECT id FROM experiments ORDER BY updated DESC, id DESC LIMIT 1").fetchone()
    con.close()
    shutil.rmtree(os.path.join(ATT_DIR, str(exp_id)), ignore_errors=True)
    return {"next": nxt["id"] if nxt else None}


PALETTE = ["#EC4899", "#EA580C", "#B45309", "#059669", "#2563EB", "#0D9488", "#DC2626", "#64748B"]


def api_tree(d):
    q = s(d.get("q")).strip()
    con = db()
    groups = [dict(r) for r in con.execute(
        "SELECT id,name,parent_id,color,collapsed,archived FROM exp_groups ORDER BY id")]
    cols = "id,name,date,project,group_id"
    if q:
        like = "%" + q + "%"
        rows = con.execute(
            "SELECT " + cols + " FROM experiments WHERE name LIKE ? OR project LIKE ? OR obiettivo LIKE ? "
            "OR procedura LIKE ? OR risultati LIKE ? OR note LIKE ? ORDER BY id DESC", (like,) * 6).fetchall()
    else:
        rows = con.execute("SELECT " + cols + " FROM experiments ORDER BY id DESC").fetchall()
    con.close()
    return {"groups": groups, "exps": [dict(r) for r in rows]}


def group_descendants(con, gid):
    out, stack = set(), [gid]
    while stack:
        cur = stack.pop()
        for r in con.execute("SELECT id FROM exp_groups WHERE parent_id=?", (cur,)):
            if r["id"] not in out:
                out.add(r["id"])
                stack.append(r["id"])
    return out


def group_exists(con, gid):
    return con.execute("SELECT 1 FROM exp_groups WHERE id=?", (gid,)).fetchone() is not None


def api_group_new(d):
    name = s(d.get("name")).strip()[:80] or "Nuovo gruppo"
    parent = d.get("parent_id")
    con = db()
    if parent is not None:
        parent = int(parent)
        if not group_exists(con, parent):
            con.close()
            raise RuntimeError("Gruppo superiore non trovato.")
        con.execute("UPDATE exp_groups SET collapsed=0 WHERE id=?", (parent,))
    n = con.execute("SELECT COUNT(*) AS c FROM exp_groups").fetchone()["c"]
    cur = con.execute("INSERT INTO exp_groups(name,parent_id,color,collapsed,archived,uid) VALUES(?,?,?,0,0,?)",
                      (name, parent, PALETTE[n % len(PALETTE)], _uid()))
    con.commit()
    new_id = cur.lastrowid
    con.close()
    return {"id": new_id}


def api_group_update(d):
    gid = int(d["id"])
    sets, vals = [], []
    if "name" in d:
        name = s(d["name"]).strip()
        if not name:
            raise RuntimeError("Il nome del gruppo non puo' essere vuoto.")
        sets.append("name=?")
        vals.append(name[:80])
    if "color" in d:
        c = s(d["color"])
        if not re.match(r"^#[0-9A-Fa-f]{6}$", c):
            raise RuntimeError("Colore non valido.")
        sets.append("color=?")
        vals.append(c)
    if "collapsed" in d:
        sets.append("collapsed=?")
        vals.append(1 if d["collapsed"] else 0)
    if "archived" in d:
        sets.append("archived=?")
        vals.append(1 if d["archived"] else 0)
    if not sets:
        return {}
    con = db()
    con.execute("UPDATE exp_groups SET " + ",".join(sets) + " WHERE id=?", vals + [gid])
    con.commit()
    con.close()
    return {}


def api_group_move(d):
    gid = int(d["id"])
    parent = d.get("parent_id")
    con = db()
    if parent is not None:
        parent = int(parent)
        if not group_exists(con, parent):
            con.close()
            raise RuntimeError("Gruppo di destinazione non trovato.")
        if parent == gid or parent in group_descendants(con, gid):
            con.close()
            raise RuntimeError("Non puoi spostare un gruppo dentro se stesso o in un suo sottogruppo.")
    con.execute("UPDATE exp_groups SET parent_id=? WHERE id=?", (parent, gid))
    con.commit()
    con.close()
    return {}


def api_group_delete(d):
    """Elimina solo il contenitore: sottogruppi ed esperimenti passano al gruppo superiore."""
    gid = int(d["id"])
    con = db()
    row = con.execute("SELECT parent_id FROM exp_groups WHERE id=?", (gid,)).fetchone()
    if row:
        parent = row["parent_id"]
        con.execute("UPDATE exp_groups SET parent_id=? WHERE parent_id=?", (parent, gid))
        con.execute("UPDATE experiments SET group_id=? WHERE group_id=?", (parent, gid))
        con.execute("DELETE FROM exp_groups WHERE id=?", (gid,))
        con.commit()
    con.close()
    return {}


def api_exp_move(d):
    gid = d.get("group_id")
    con = db()
    if gid is not None:
        gid = int(gid)
        if not group_exists(con, gid):
            con.close()
            raise RuntimeError("Gruppo non trovato.")
    con.execute("UPDATE experiments SET group_id=? WHERE id=?", (gid, int(d["id"])))
    con.commit()
    con.close()
    return {}


def att_path(att_id):
    con = db()
    row = con.execute("SELECT path FROM attachments WHERE id=?", (int(att_id),)).fetchone()
    con.close()
    if not row:
        raise RuntimeError("Allegato non trovato.")
    real = os.path.realpath(row["path"])
    if not real.startswith(os.path.realpath(ATT_DIR) + os.sep):
        raise RuntimeError("Percorso non valido.")
    if not os.path.exists(real):
        raise RuntimeError("Il file non esiste piu' sul disco.")
    return real


def open_path(path):
    """Apre un file o un'app con il programma predefinito (macOS, Windows, Linux)."""
    if IS_WIN:
        os.startfile(path)
    elif IS_MAC:
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def reveal_path(path):
    """Mostra il file nella sua cartella (Finder / Esplora risorse)."""
    if IS_WIN:
        subprocess.Popen(["explorer", "/select," + os.path.normpath(path)])
    elif IS_MAC:
        subprocess.Popen(["open", "-R", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path)])


# ---------------- Appunti (ChemDraw -> Diario) ----------------
JXA_CLIP = r"""
ObjC.import('AppKit');
ObjC.import('Foundation');
function run(argv) {
  var dir = argv[0];
  var pb = $.NSPasteboard.generalPasteboard;
  var types = ObjC.deepUnwrap(pb.types) || [];
  var out = {types: types, png: null, cdx: null, dpi: 0, how: ""};
  function save(data, name) {
    var path = dir + "/" + name;
    data.writeToFileAtomically(path, true);
    return path;
  }
  function has(t) { return types.indexOf(t) >= 0; }
  // 1) l'originale ChemDraw (formato CDX), se presente
  for (var i = 0; i < types.length; i++) {
    var low = String(types[i]).toLowerCase();
    if (low.indexOf("cdx") >= 0 || (low.indexOf("chemdraw") >= 0 && low.indexOf("interchange") >= 0)) {
      var dd = pb.dataForType(types[i]);
      if (dd && dd.length > 0) { out.cdx = save(dd, "clip.cdx"); break; }
    }
  }
  // 2) immagine: PDF vettoriale (nitido) > PNG > TIFF
  var pdf = has("com.adobe.pdf") ? pb.dataForType("com.adobe.pdf") : null;
  if (pdf && pdf.length > 0) {
    try {
      var img = $.NSImage.alloc.initWithData(pdf);
      var sz = img.size;
      var k = 4;
      var w = Math.max(1, Math.ceil(sz.width * k)), h = Math.max(1, Math.ceil(sz.height * k));
      var rep = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
        null, w, h, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0);
      $.NSGraphicsContext.saveGraphicsState;
      $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(rep));
      $.NSColor.whiteColor.set;
      $.NSRectFill($.NSMakeRect(0, 0, w, h));
      img.drawInRectFromRectOperationFraction($.NSMakeRect(0, 0, w, h), $.NSZeroRect, 2, 1.0);
      $.NSGraphicsContext.restoreGraphicsState;
      var png = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $());
      out.png = save(png, "clip.png");
      out.dpi = 72 * k;
      out.how = "pdf";
    } catch (e) { out.how = "pdf-fallito: " + e; out.png = null; }
  }
  if (!out.png && has("public.png")) {
    var d = pb.dataForType("public.png");
    if (d && d.length > 0) { out.png = save(d, "clip.png"); out.how = "png"; }
  }
  if (!out.png && has("public.tiff")) {
    var d2 = pb.dataForType("public.tiff");
    if (d2 && d2.length > 0) {
      var rep2 = $.NSBitmapImageRep.imageRepWithData(d2);
      var p2 = rep2.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $());
      out.png = save(p2, "clip.png"); out.how = "tiff";
    }
  }
  return JSON.stringify(out);
}
"""

PS_CLIP = r"""
param([string]$out)
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$ErrorActionPreference = 'SilentlyContinue'
$do = [System.Windows.Forms.Clipboard]::GetDataObject()
$res = @{ types = @(); png = ''; cdx = ''; how = ''; dpi = 0; err = '' }
if ($do) { $res.types = @($do.GetFormats($false)) }
function Save-Bmp($bmp, $path) { $bmp.Save($path, [System.Drawing.Imaging.ImageFormat]::Png) }
function Read-Bytes($obj) {
  if ($obj -is [byte[]]) { return $obj }
  if ($obj -is [System.IO.Stream]) { $ms = New-Object System.IO.MemoryStream; $obj.CopyTo($ms); return $ms.ToArray() }
  return $null
}
if ($do) {
  # 1) struttura ChemDraw nativa (CDX)
  foreach ($f in @('ChemDraw Interchange Format','CDX','ChemDraw Drawing')) {
    if ($do.GetDataPresent($f)) {
      $b = Read-Bytes ($do.GetData($f))
      if ($b -and $b.Length -gt 8) { [System.IO.File]::WriteAllBytes($out + '.cdx', $b); $res.cdx = $out + '.cdx'; break }
    }
  }
  # 2) PNG gia' pronto negli appunti
  foreach ($f in @('PNG','image/png','Portable Network Graphics')) {
    if (-not $res.png -and $do.GetDataPresent($f)) {
      $b = Read-Bytes ($do.GetData($f))
      if ($b -and $b.Length -gt 8) { [System.IO.File]::WriteAllBytes($out, $b); $res.png = $out; $res.how = 'png' }
    }
  }
}
# 3) metafile (quello che ChemDraw mette negli appunti per Word): lo leggo direttamente da Windows,
#    perche' .NET spesso non lo restituisce, e lo disegno ad alta risoluzione su fondo bianco
function Render-Emf($mf) {
  $dx = $mf.HorizontalResolution; if ($dx -le 0) { $dx = 96 }
  $dy = $mf.VerticalResolution; if ($dy -le 0) { $dy = 96 }
  $wIn = [math]::Max(0.05, $mf.Width / $dx); $hIn = [math]::Max(0.05, $mf.Height / $dy)
  $dpi = 384
  while (($wIn * $dpi -gt 4200 -or $hIn * $dpi -gt 4200) -and $dpi -gt 96) { $dpi = $dpi / 2 }
  $pw = [int][math]::Ceiling($wIn * $dpi); $ph = [int][math]::Ceiling($hIn * $dpi)
  $bmp = New-Object System.Drawing.Bitmap $pw, $ph
  $bmp.SetResolution($dpi, $dpi)
  $g = [System.Drawing.Graphics]::FromImage($bmp)
  $g.Clear([System.Drawing.Color]::White)
  $g.SmoothingMode = 'AntiAlias'; $g.InterpolationMode = 'HighQualityBicubic'; $g.TextRenderingHint = 'AntiAlias'
  $g.DrawImage($mf, (New-Object System.Drawing.Rectangle 0, 0, $pw, $ph))
  $g.Dispose()
  Save-Bmp $bmp $out; $bmp.Dispose()
  if (Test-Path $out) { $script:res.png = $out; $script:res.how = 'emf'; $script:res.dpi = $dpi }
}
if (-not $res.png) {
  $trace = ''
  try {
    $ErrorActionPreference = 'Stop'
    Add-Type -Namespace DiarioClip -Name Native -MemberDefinition @'
[DllImport("user32.dll", SetLastError = true)] public static extern bool OpenClipboard(IntPtr hWnd);
[DllImport("user32.dll")] public static extern bool CloseClipboard();
[DllImport("user32.dll", SetLastError = true)] public static extern IntPtr GetClipboardData(uint uFormat);
[DllImport("user32.dll")] public static extern bool IsClipboardFormatAvailable(uint uFormat);
[DllImport("gdi32.dll", SetLastError = true)] public static extern IntPtr CopyEnhMetaFile(IntPtr hemf, IntPtr lpszFile);
'@
    $trace += 'tipo ok; '
    if ([DiarioClip.Native]::IsClipboardFormatAvailable(14)) {
      $trace += 'emf presente; '
      $opened = $false
      for ($n = 0; $n -lt 15 -and -not $opened; $n++) { $opened = [DiarioClip.Native]::OpenClipboard([IntPtr]::Zero); if (-not $opened) { Start-Sleep -Milliseconds 80 } }
      $trace += "aperti=$opened; "
      if ($opened) {
        try {
          $h = [DiarioClip.Native]::GetClipboardData(14)
          $trace += "handle=$($h -ne [IntPtr]::Zero); "
          if ($h -ne [IntPtr]::Zero) {
            # copia in memoria (il secondo parametro e' un puntatore nullo: niente file)
            $copy = [DiarioClip.Native]::CopyEnhMetaFile($h, [IntPtr]::Zero)
            $trace += "copia=$($copy -ne [IntPtr]::Zero); "
            if ($copy -ne [IntPtr]::Zero) { $mf = New-Object System.Drawing.Imaging.Metafile $copy, $true }
            else { $mf = New-Object System.Drawing.Imaging.Metafile $h, $false }
            $trace += "metafile $($mf.Width)x$($mf.Height); "
            Render-Emf $mf
            $mf.Dispose()
            $trace += "png=$([bool]$res.png); "
          }
        } finally { [void][DiarioClip.Native]::CloseClipboard() }
      }
    } else { $trace += 'emf assente; ' }
  } catch { $trace += "ERRORE: $($_.Exception.Message)" }
  $ErrorActionPreference = 'SilentlyContinue'
  if (-not $res.png) { $res.err = $trace }
}
if (-not $res.png -and $do -and $do.GetDataPresent('EnhancedMetafile')) {
  $mf = $do.GetData('EnhancedMetafile')
  if ($mf -is [System.Drawing.Imaging.Metafile]) { Render-Emf $mf }
}
# 4) immagine normale (DIB/bitmap)
if (-not $res.png) {
  $i = [System.Windows.Forms.Clipboard]::GetImage()
  if ($i) { Save-Bmp $i $out; $res.png = $out; $res.how = 'bitmap' }
}
$res | ConvertTo-Json -Compress
"""


def png_set_dpi(data, dpi):
    """Scrive (o sostituisce) la risoluzione di un PNG, cosi' il Word lo dimensiona bene."""
    import zlib
    if data[:8] != b"\x89PNG\r\n\x1a\n" or not dpi:
        return data
    ppm = int(round(dpi / 0.0254))
    chunk = struct.pack(">IIB", ppm, ppm, 1)
    crc = zlib.crc32(b"pHYs" + chunk) & 0xffffffff
    new = struct.pack(">I", 9) + b"pHYs" + chunk + struct.pack(">I", crc)
    out, pos, done = [data[:8]], 8, False
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        end = pos + 12 + length
        if ctype == b"pHYs":
            if not done:
                out.append(new)
                done = True
        else:
            if ctype == b"IDAT" and not done:
                out.append(new)
                done = True
            out.append(data[pos:end])
        pos = end
    return b"".join(out)


def read_system_clipboard(tmpdir):
    """Legge l'immagine dagli appunti del sistema. Ritorna dict(png=bytes|None, cdx=bytes|None, dpi, types, how)."""
    res = {"png": None, "cdx": None, "dpi": 0, "types": [], "how": ""}
    if IS_MAC:
        r = subprocess.run(["osascript", "-l", "JavaScript", "-e", JXA_CLIP, tmpdir],
                           capture_output=True, text=True, timeout=40)
        if r.returncode != 0:
            raise RuntimeError("Non riesco a leggere gli appunti: " + (r.stderr or "").strip()[:300])
        info = json.loads((r.stdout or "").strip().splitlines()[-1])
        res["types"], res["dpi"], res["how"] = info.get("types") or [], info.get("dpi") or 0, info.get("how") or ""
        for key in ("png", "cdx"):
            if info.get(key) and os.path.exists(info[key]):
                with open(info[key], "rb") as f:
                    res[key] = f.read()
    elif IS_WIN:
        out = os.path.join(tmpdir, "clip.png")
        script = os.path.join(tmpdir, "clip.ps1")
        with open(script, "w", encoding="utf-8-sig") as f:
            f.write(PS_CLIP)
        r = subprocess.run(["powershell", "-STA", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, out],
                           capture_output=True, text=True, timeout=60)
        info = {}
        for line in reversed((r.stdout or "").strip().splitlines()):
            try:
                info = json.loads(line)
                break
            except ValueError:
                continue
        if not info and r.returncode != 0:
            raise RuntimeError("Non riesco a leggere gli appunti: " + (r.stderr or "").strip()[:300])
        res["types"] = [str(x) for x in (info.get("types") or [])]
        res["err"] = str(info.get("err") or "")[:300]
        res["how"] = info.get("how") or ""
        if info.get("png") and os.path.exists(info["png"]):
            with open(info["png"], "rb") as f:
                res["png"] = f.read()
            res["dpi"] = int(info.get("dpi") or 0) or (384 if res["how"] == "emf" else 0)
        if info.get("cdx") and os.path.exists(info["cdx"]):
            with open(info["cdx"], "rb") as f:
                res["cdx"] = f.read()
    else:
        raise RuntimeError("L'incolla dagli appunti di sistema e' disponibile solo su Mac e Windows.")
    return res


def add_attachment(exp_id, name, data):
    dest_dir = os.path.join(ATT_DIR, str(exp_id))
    os.makedirs(dest_dir, exist_ok=True)
    base, ext = os.path.splitext(name)
    dest, k = os.path.join(dest_dir, name), 1
    while os.path.exists(dest):
        dest = os.path.join(dest_dir, "%s_%d%s" % (base, k, ext))
        k += 1
    with open(dest, "wb") as f:
        f.write(data)
    con = db()
    con.execute("INSERT INTO attachments(exp_id,filename,path) VALUES(?,?,?)", (exp_id, os.path.basename(dest), dest))
    con.commit()
    con.close()
    return os.path.basename(dest)


def api_clip_paste(d):
    exp_id = int(d["exp"])
    tmp = tempfile.mkdtemp(prefix="diario-clip-")
    try:
        res = read_system_clipboard(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not res["png"] and not res["cdx"]:
        t = ", ".join(res["types"][:12]) if res["types"] else "nessuno"
        raise RuntimeError("Negli appunti non c'e' nessuna immagine ChemDraw. Formati presenti: %s. "
                           "In ChemDraw seleziona la struttura e premi Cmd+C (Ctrl+C su Windows)." % t)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = "chemdraw-" + stamp
    saved = []
    if res["png"]:
        png = png_set_dpi(res["png"], res["dpi"]) if res["dpi"] else res["png"]
        saved.append(add_attachment(exp_id, stem + ".png", png))
    if res["cdx"]:
        saved.append(add_attachment(exp_id, stem + ".cdx", res["cdx"]))
    return {"saved": saved, "how": res["how"], "image": bool(res["png"]), "types": res["types"][:15], "err": res.get("err", "")}


def api_att_open(d):
    open_path(att_path(d["id"]))
    return {}


def api_att_reveal(d):
    reveal_path(att_path(d["id"]))
    return {}


def api_att_delete(d):
    con = db()
    row = con.execute("SELECT path FROM attachments WHERE id=?", (int(d["id"]),)).fetchone()
    con.execute("DELETE FROM attachments WHERE id=?", (int(d["id"]),))
    con.commit()
    con.close()
    if row:
        try:
            os.remove(row["path"])
        except OSError:
            pass
    return {}


SECTOR_AI = {
    "chimica": ("chimici di laboratorio", "Riscrivi il testo come sezione sperimentale professionale in stile articolo scientifico (ACS): forma impersonale/passato, ordine cronologico, quantita' con unita' e mmol/equivalenti se presenti nel testo, work-up e purificazione ben distinti."),
    "farmaco": ("farmacologi e biochimici", "Riscrivi il testo come sezione Materials and Methods di un articolo di farmacologia/biochimica: forma impersonale/passato, bersaglio, composti, concentrazioni, tampone, incubazione, rivelazione, controlli e analisi dei dati (fit, IC50) ben distinti."),
    "biologia": ("biologi molecolari e cellulari", "Riscrivi il testo come sezione Materials and Methods di un articolo di biologia molecolare/cellulare: forma impersonale/passato, linee cellulari (passaggio), terreni, trattamenti, anticorpi con diluizioni, kit, repliche e analisi statistica ben distinti."),
    "micro": ("microbiologi", "Riscrivi il testo come sezione Materials and Methods di un articolo di microbiologia: forma impersonale/passato, ceppi, terreni, condizioni di crescita, inoculo, metodo (CFU, MIC, curve di crescita) e standard di riferimento ben distinti."),
    "materiali": ("ricercatori di materiali, fisica e ingegneria", "Riscrivi il testo come sezione sperimentale di un articolo di materiali/fisica/ingegneria: forma impersonale/passato, materiali e lotti, parametri di processo, strumenti e modelli, condizioni di misura e calibrazione ben distinti."),
    "dati": ("ricercatori di informatica e data science", "Riscrivi il testo come sezione di metodo di un articolo di informatica/data science: forma impersonale/passato, dati, versioni, iperparametri, seed, hardware, metriche e procedura di valutazione ben distinti."),
}


def primary_sector():
    sel = load_cfg().get("sectors") or []
    return sel[0] if sel and sel[0] in SECTOR_AI else "chimica"


def base_rules():
    who = SECTOR_AI[primary_sector()][0]
    return (
        "Sei un assistente per %s che scrivono il quaderno di laboratorio. "
        "Non inventare MAI dati: conserva esattamente quantita', unita', valori, rese, temperature, tempi, "
        "nomi di reagenti, campioni, ceppi, linee cellulari, parametri e sigle (es. NG012, FM03). "
        "Se manca un'informazione importante, segnalala tra parentesi quadre come [da completare: ...]. "
        "Rispondi SOLO con il testo risultante, senza commenti, senza virgolette, senza markdown." % who)


def api_ai(d):
    mode = s(d.get("mode"))
    en = d.get("lang") == "en"
    text = s(d.get("text"))
    if not text.strip():
        raise RuntimeError("Testo vuoto.")
    if mode == "libera":
        instr = s(d.get("instr")).strip()
        if not instr:
            raise RuntimeError("Istruzione mancante.")
        system = base_rules() + " Istruzione dell'utente: " + instr
    elif mode in MODES:
        body = MODES[mode]
        if mode == "stila":
            body = SECTOR_AI[primary_sector()][1] + " Mantieni la lingua del testo originale."
        system = base_rules() + " " + body
        if en and mode in ("stila", "correggi", "titolo"):
            system += " IMPORTANT: write the result in scientific English, even if the input is in another language."
    else:
        raise RuntimeError("Modalita' sconosciuta.")
    engine = s(d.get("engine") or "claude")
    fn = {"claude": ask_claude, "gemini": ask_gemini}.get(engine)
    if not fn:
        raise RuntimeError("Motore AI sconosciuto.")
    return {"result": fn(system, text), "engine": engine}


EXPORT_DIR = os.path.join(APP_DIR, "esportazioni")
_OB = ("🎯 Obiettivo", "Qual è lo scopo dell'esperimento?")
_NO = ("📝 Note e prossimi passi", "")
SECTION_SETS = {
    "chimica": {"obiettivo": _OB, "procedura": ("🧪 Procedura sperimentale", "Scrivi qui appunti e procedura, anche in modo disordinato: l'AI li metterà in forma."),
                "risultati": ("📊 Risultati e osservazioni", "Rese, aspetto, TLC, NMR, osservazioni…"), "note": _NO},
    "farmaco": {"obiettivo": ("🎯 Obiettivo e ipotesi", "Bersaglio, composti, domanda a cui risponde il saggio."), "procedura": ("🧫 Saggio e condizioni", "Bersaglio/enzima, composti e concentrazioni, tampone, incubazione, rivelazione, controlli…"),
                "risultati": ("📊 Risultati (IC50, Ki, inibizione)", "Valori ottenuti, confronto con i riferimenti, osservazioni…"), "note": _NO},
    "biologia": {"obiettivo": ("🎯 Obiettivo e ipotesi", "Domanda biologica e ipotesi da verificare."), "procedura": ("🧬 Materiali e metodi", "Linee cellulari e passaggio, trattamenti, anticorpi (diluizioni, lotti), kit, protocollo…"),
                 "risultati": ("📊 Risultati e osservazioni", "Espressione, bande, immagini, repliche, osservazioni…"), "note": _NO},
    "micro": {"obiettivo": ("🎯 Obiettivo e ipotesi", "Ceppi, composti e domanda a cui risponde l'esperimento."), "procedura": ("🦠 Materiali e metodi", "Ceppi, terreni, condizioni di crescita, inoculo, metodo (CFU, MIC, curve), controlli…"),
              "risultati": ("📊 Risultati (conte, MIC, crescita)", "Conte, MIC, tempi di raddoppio, osservazioni…"), "note": _NO},
    "materiali": {"obiettivo": _OB, "procedura": ("🔧 Preparazione e condizioni di misura", "Materiale e lotto, processo, parametri, strumento e calibrazione, condizioni ambientali…"),
                  "risultati": ("📊 Misure e risultati", "Valori misurati, incertezze, confronto con le attese…"), "note": _NO},
    "dati": {"obiettivo": ("🎯 Obiettivo e ipotesi", "Domanda di ricerca, ipotesi, metrica di successo."), "procedura": ("💻 Metodo e configurazione", "Dati e versione, modello, iperparametri, seed, hardware, comando eseguito…"),
             "risultati": ("📊 Risultati e metriche", "Metriche, confronti con la baseline, osservazioni…"), "note": _NO},
}


SECTION_EN = {
    "chimica": ("Objective", "Experimental procedure", "Results and observations"),
    "farmaco": ("Objective and hypothesis", "Assay and conditions", "Results (IC50, Ki, inhibition)"),
    "biologia": ("Objective and hypothesis", "Materials and methods", "Results and observations"),
    "micro": ("Objective and hypothesis", "Materials and methods", "Results (counts, MIC, growth)"),
    "materiali": ("Objective", "Sample preparation and measurement conditions", "Measurements and results"),
    "dati": ("Objective and hypothesis", "Method and configuration", "Results and metrics"),
}
LABELS = {
    "it": {"untitled": "Esperimento senza nome", "date": "Data", "project": "Progetto", "fig": "Figura", "data": "Dati e grafici", "dataset": "Dati",
           "att": "Allegati", "inserted": "  (immagine inserita nel documento)", "cdx_ok": "  (originale ChemDraw, schema inserito nel documento)",
           "cdx_no": "  (originale ChemDraw: nessuna immagine associata, non visibile nel documento)", "exported": "Esportato dal Diario del Ricercatore il ", "group": "Gruppo", "schemes": "Schema di reazione e strutture", "merged": "Documento riepilogativo", "count": "%d esperimenti"},
    "en": {"untitled": "Untitled experiment", "date": "Date", "project": "Project", "fig": "Figure", "data": "Data and charts", "dataset": "Data",
           "att": "Attachments", "inserted": "  (image included in the document)", "cdx_ok": "  (original ChemDraw file, structure included in the document)",
           "cdx_no": "  (original ChemDraw file: no associated image, not visible in the document)", "exported": "Exported from the Researcher's Diary on ", "group": "Group", "schemes": "Reaction scheme and structures", "merged": "Summary document", "count": "%d experiments"},
}


def sec_titles(lang="it"):
    st = SECTION_SETS[primary_sector()]
    out = [(k, re.sub(r"^[^\w]+", "", st[k][0]).strip()) for k in ("obiettivo", "procedura", "risultati", "note")]
    if lang == "en":
        en = SECTION_EN[primary_sector()]
        out = [(k, en[i] if i < 3 else "Notes and next steps") for i, (k, _) in enumerate(out)]
    return out
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def xml_esc(t):
    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", t).replace("\t", "    ")
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def w_par(text="", style=None, italic=False, color=None, size=None, jc=None, ind=None):
    inner = ""
    if style:
        inner += '<w:pStyle w:val="%s"/>' % style
    if ind:
        inner += '<w:ind w:left="%d" w:hanging="%d"/>' % ind
    if jc:
        inner += '<w:jc w:val="%s"/>' % jc
    ppr = "<w:pPr>%s</w:pPr>" % inner if inner else ""
    rpr = ""
    if italic:
        rpr += "<w:i/>"
    if color:
        rpr += '<w:color w:val="%s"/>' % color
    if size:
        rpr += '<w:sz w:val="%d"/>' % size
    if rpr:
        rpr = "<w:rPr>%s</w:rPr>" % rpr
    if text == "":
        return "<w:p>%s</w:p>" % ppr
    return '<w:p>%s<w:r>%s<w:t xml:space="preserve">%s</w:t></w:r></w:p>' % (ppr, rpr, xml_esc(text))


IMG_EXT = {".png": ("png", "image/png"), ".jpg": ("jpeg", "image/jpeg"), ".jpeg": ("jpeg", "image/jpeg")}
CHEM_EXT = (".cdx", ".cdxml", ".cd", ".c3xml")


def is_image(name):
    return os.path.splitext(name.lower())[1] in IMG_EXT


def img_info(data):
    """Ritorna (larghezza_px, altezza_px, dpi o None) per PNG/JPEG, altrimenti None."""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", data[16:24])
            dpi, pos = None, 8
            while pos + 8 <= len(data):
                length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
                if ctype == b"pHYs":
                    ppux, _ppuy, unit = struct.unpack(">IIB", data[pos + 8:pos + 17])
                    if unit == 1 and ppux:
                        dpi = ppux * 0.0254
                    break
                if ctype in (b"IDAT", b"IEND"):
                    break
                pos += 12 + length
            return w, h, dpi
        if data[:2] == b"\xff\xd8":
            pos, dpi = 2, None
            while pos + 4 <= len(data):
                if data[pos] != 0xFF:
                    pos += 1
                    continue
                marker = data[pos + 1]
                if marker == 0xFF:
                    pos += 1
                    continue
                pos += 2
                if marker == 0xD8 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
                    continue
                seglen = struct.unpack(">H", data[pos:pos + 2])[0]
                if marker == 0xE0 and data[pos + 2:pos + 7] == b"JFIF\x00":
                    units = data[pos + 9]
                    xd = struct.unpack(">H", data[pos + 10:pos + 12])[0]
                    if units == 1 and xd:
                        dpi = float(xd)
                    elif units == 2 and xd:
                        dpi = xd * 2.54
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", data[pos + 3:pos + 7])
                    return w, h, dpi
                pos += seglen
    except Exception:
        return None
    return None


def fit_cm(w, h, dpi, max_w=16.0, max_h=9.0, min_w=3.0):
    """Dimensione in cm per il Word: grandezza naturale (se manca la risoluzione si assume uno
    schermo Retina, 144 dpi), ridotta per stare nella pagina e ingrandita se troppo piccola."""
    d = dpi if dpi and 30 <= dpi <= 1200 else 144.0
    cw, ch = w / d * 2.54, h / d * 2.54
    if cw < min_w and w >= 60:
        k = min(min_w / cw, max_h / ch)
        cw, ch = cw * k, ch * k
    k = min(1.0, max_w / cw, max_h / ch)
    return cw * k, ch * k


def w_image(rid, idx, cx, cy, descr):
    d = xml_esc(descr).replace('"', "&quot;")
    return (
        '<w:p><w:pPr><w:keepNext/><w:jc w:val="center"/></w:pPr><w:r><w:drawing>'
        '<wp:inline distT="0" distB="0" distL="0" distR="0">'
        '<wp:extent cx="%d" cy="%d"/><wp:docPr id="%d" name="Immagine %d" descr="%s"/>'
        '<wp:cNvGraphicFramePr><a:graphicFrameLocks noChangeAspect="1"/></wp:cNvGraphicFramePr>'
        '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:pic><pic:nvPicPr><pic:cNvPr id="%d" name="%s"/><pic:cNvPicPr/></pic:nvPicPr>'
        '<pic:blipFill><a:blip r:embed="%s"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="%d" cy="%d"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic>'
        "</a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>"
    ) % (cx, cy, idx, idx, d, idx, d, rid, cx, cy)


def w_table(rows):
    """Tabella Word semplice (prima riga = intestazione), colonne di larghezza uguale."""
    rows = [[s(c) for c in r] for r in rows if r]
    if not rows:
        return ""
    ncol = max(len(r) for r in rows)
    width = 9638 // ncol
    out = ['<w:tbl><w:tblPr><w:tblW w:w="5000" w:type="pct"/><w:jc w:val="center"/><w:tblBorders>'
           + "".join('<w:%s w:val="single" w:sz="4" w:space="0" w:color="C4B5FD"/>' % b
                     for b in ("top", "left", "bottom", "right", "insideH", "insideV"))
           + '</w:tblBorders><w:tblLayout w:type="fixed"/><w:tblCellMar><w:left w:w="80" w:type="dxa"/>'
           '<w:right w:w="80" w:type="dxa"/></w:tblCellMar></w:tblPr><w:tblGrid>'
           + "".join('<w:gridCol w:w="%d"/>' % width for _ in range(ncol)) + "</w:tblGrid>"]
    for ri, r in enumerate(rows):
        out.append("<w:tr>" + ("<w:trPr><w:cantSplit/><w:tblHeader/></w:trPr>" if ri == 0 else "<w:trPr><w:cantSplit/></w:trPr>"))
        for ci in range(ncol):
            txt = r[ci] if ci < len(r) else ""
            shade = '<w:shd w:val="clear" w:color="auto" w:fill="EDE9FE"/>' if ri == 0 else ""
            rpr = "<w:rPr><w:b/><w:sz w:val=\"20\"/></w:rPr>" if ri == 0 else '<w:rPr><w:sz w:val="20"/></w:rPr>'
            out.append('<w:tc><w:tcPr><w:tcW w:w="%d" w:type="dxa"/>%s</w:tcPr><w:p><w:pPr><w:spacing w:after="20"/>'
                       '<w:jc w:val="center"/></w:pPr><w:r>%s<w:t xml:space="preserve">%s</w:t></w:r></w:p></w:tc>'
                       % (width, shade, rpr, xml_esc(txt)))
        out.append("</w:tr>")
    out.append("</w:tbl>")
    return "".join(out)


def make_docx(exp, atts, datasets=None, lang="it", merged=None, merged_title=""):
    """Crea un file .docx (Word) con la sola libreria standard."""
    LB = LABELS["en" if lang == "en" else "it"]
    H1, H2 = ("Heading2", "Heading3") if merged else ("Heading1", "Heading2")
    body, media, media_rels = [], [], []

    def emit_exp(exp, atts, datasets):
        body.append(w_par(exp.get("name") or LB["untitled"], style="ExpTitle" if merged else "Title"))
        images = []
        for a in atts:
            if not (is_image(a["filename"]) and a.get("path") and os.path.exists(a["path"])):
                continue
            try:
                with open(a["path"], "rb") as f:
                    data = f.read()
            except OSError:
                continue
            info = img_info(data)
            if info:
                images.append({"att": a, "data": data, "info": info,
                               "ext": IMG_EXT[os.path.splitext(a["filename"].lower())[1]][0]})
        meta = []
        if s(exp.get("_group")).strip():
            meta.append(LB["group"] + ": " + s(exp["_group"]).strip())
        if s(exp.get("date")).strip():
            meta.append(LB["date"] + ": " + s(exp["date"]).strip())
        if s(exp.get("project")).strip():
            meta.append(LB["project"] + ": " + s(exp["project"]).strip())
        if meta:
            body.append(w_par("   ·   ".join(meta), color="6B7280"))
        chart_images = [im for im in images if im["att"]["filename"].lower().startswith("grafico-")]
        images = [im for im in images if im not in chart_images]

        def emit_images(lst):
            for im in lst:
                n = len(media) + 1
                name = "image%d.%s" % (n, im["ext"])
                media.append((name, im["data"]))
                media_rels.append(
                    '<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/%s"/>'
                    % (n + 1, name))
                fname = im["att"]["filename"]
                if fname.lower().startswith("grafico-"):
                    cw, ch = fit_cm(im["info"][0], im["info"][1], 200.0, max_h=10.5)
                else:
                    cw, ch = fit_cm(*im["info"])
                body.append(w_image("rId%d" % (n + 1), n, int(cw * 360000), int(ch * 360000), fname))
                base = os.path.splitext(fname)[0]
                base = re.sub(r"-\d{8}-\d{6}$", "", base)
                base = re.sub(r"^(grafico|molecola)-", "", base)
                auto = base.lower() in ("incollata", "chemdraw", "molecola", "grafico")
                cap = "%s %d" % (LB["fig"], n) + ("" if auto else ". " + base.replace("_", " "))
                body.append(
                    '<w:p><w:pPr><w:spacing w:after="240"/><w:jc w:val="center"/></w:pPr><w:r><w:rPr><w:i/><w:color w:val="6B7280"/>'
                    '<w:sz w:val="18"/></w:rPr><w:t xml:space="preserve">%s</w:t></w:r></w:p>' % xml_esc(cap))

        for key, title in sec_titles(lang):
            if key == "procedura" and images:
                body.append(w_par(LB["schemes"], style=H1))
                emit_images(images)
            txt = s(exp.get(key)).strip()
            if txt:
                body.append(w_par(title, style=H1))
                for line in txt.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                    line = line.rstrip()
                    if not line.strip():
                        continue
                    m = re.match(r"^\s*([-*\u2022\u2013]|\d+[.)])\s+(.*)$", line)
                    if m:
                        mark = "\u2022" if m.group(1) in "-*\u2022\u2013" else m.group(1)
                        body.append(w_par(mark + "\t" + m.group(2), jc="both", ind=(567, 283), style="ListLine"))
                    else:
                        body.append(w_par(line.strip(), jc="both"))
            if key == "risultati" and (datasets or chart_images):
                body.append(w_par(LB["data"], style=H1))
                for ds in datasets or []:
                    pl = ds.get("payload") or {}
                    body.append(w_par(s(ds.get("title")) or LB["dataset"], style=H2))
                    if s(pl.get("summary")).strip():
                        for ln in s(pl["summary"]).split("\n"):
                            if ln.strip():
                                body.append(w_par(ln.strip(), jc="both"))
                    if pl.get("table"):
                        body.append(w_table(pl["table"]))
                        body.append(w_par(""))
                emit_images(chart_images)
        if atts:
            body.append(w_par(LB["att"], style=H1))
            in_doc = set(im["att"]["filename"] for im in images)
            img_stems = set(os.path.splitext(f)[0].lower() for f in in_doc)
            for a in atts:
                fn = a["filename"]
                note = ""
                if fn in in_doc:
                    note = LB["inserted"]
                elif fn.lower().endswith(CHEM_EXT):
                    if os.path.splitext(fn)[0].lower() in img_stems:
                        note = LB["cdx_ok"]
                    else:
                        note = LB["cdx_no"]
                body.append(w_par("•  " + fn + note))
    if merged:
        body.append(w_par(merged_title or LB["merged"], style="Title"))
        body.append(w_par(LB["count"] % len(merged), color="6B7280"))
        for e in merged:
            body.append(w_par("\u2022\t" + (s(e[0].get("name")) or LB["untitled"]) + (" (" + s(e[0].get("date")) + ")" if s(e[0].get("date")).strip() else ""), style="ListLine", ind=(567, 283)))
        for e in merged:
            emit_exp(*e)
    else:
        emit_exp(exp, atts, datasets)
    body.append(w_par(""))
    body.append(w_par(LB["exported"] +
                      datetime.datetime.now().strftime("%d/%m/%Y %H:%M"),
                      italic=True, color="9CA3AF", size=18))

    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    document = (
        head + '<w:document xmlns:w="%s" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"><w:body>' % W_NS + "".join(body) +
        '<w:sectPr><w:footerReference w:type="default" r:id="rId900"/><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" '
        'w:header="708" w:footer="708" w:gutter="0"/></w:sectPr></w:body></w:document>'
    )
    styles = (
        head + '<w:styles xmlns:w="%s">' % W_NS +
        '<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:cs="Calibri"/>'
        '<w:sz w:val="22"/><w:lang w:val="it-IT"/></w:rPr></w:rPrDefault>'
        '<w:pPrDefault><w:pPr><w:spacing w:after="120" w:line="276" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/>'
        '<w:next w:val="Normal"/><w:qFormat/><w:pPr><w:spacing w:after="80"/></w:pPr>'
        '<w:rPr><w:b/><w:color w:val="5B21B6"/><w:sz w:val="44"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/>'
        '<w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/><w:spacing w:before="280" w:after="100"/>'
        '<w:outlineLvl w:val="0"/></w:pPr><w:rPr><w:b/><w:color w:val="7C3AED"/><w:sz w:val="28"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/>'
        '<w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/><w:spacing w:before="200" w:after="80"/>'
        '<w:outlineLvl w:val="1"/></w:pPr><w:rPr><w:b/><w:color w:val="5B21B6"/><w:sz w:val="24"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="ExpTitle"><w:name w:val="Experiment title"/><w:basedOn w:val="Normal"/>'
        '<w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/><w:pageBreakBefore/><w:spacing w:after="80"/><w:outlineLvl w:val="0"/></w:pPr>'
        '<w:rPr><w:b/><w:color w:val="5B21B6"/><w:sz w:val="34"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading3"><w:name w:val="heading 3"/><w:basedOn w:val="Normal"/>'
        '<w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/><w:spacing w:before="160" w:after="60"/>'
        '<w:outlineLvl w:val="2"/></w:pPr><w:rPr><w:b/><w:color w:val="6D28D9"/><w:sz w:val="22"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="ListLine"><w:name w:val="List Line"/><w:basedOn w:val="Normal"/>'
        '<w:pPr><w:tabs><w:tab w:val="left" w:pos="567"/></w:tabs><w:spacing w:after="60"/></w:pPr></w:style>'
        "</w:styles>"
    )
    if lang == "en":
        styles = styles.replace('w:val="it-IT"', 'w:val="en-GB"')
    footer = (
        head + '<w:ftr xmlns:w="%s"><w:p><w:pPr><w:jc w:val="center"/></w:pPr>'
        '<w:r><w:rPr><w:color w:val="9CA3AF"/><w:sz w:val="18"/></w:rPr><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:rPr><w:color w:val="9CA3AF"/><w:sz w:val="18"/></w:rPr><w:instrText xml:space="preserve"> PAGE </w:instrText></w:r>'
        '<w:r><w:rPr><w:color w:val="9CA3AF"/><w:sz w:val="18"/></w:rPr><w:fldChar w:fldCharType="separate"/></w:r>'
        '<w:r><w:rPr><w:color w:val="9CA3AF"/><w:sz w:val="18"/></w:rPr><w:t>1</w:t></w:r>'
        '<w:r><w:rPr><w:color w:val="9CA3AF"/><w:sz w:val="18"/></w:rPr><w:fldChar w:fldCharType="end"/></w:r>'
        "</w:p></w:ftr>" % W_NS
    )
    content_types = (
        head + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="png" ContentType="image/png"/>'
        '<Default Extension="jpeg" ContentType="image/jpeg"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        '<Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
        "</Types>"
    )
    rels = (
        head + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    doc_rels = (
        head + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '<Relationship Id="rId900" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>'
        "@@MEDIA@@</Relationships>"
    )
    doc_rels = doc_rels.replace("@@MEDIA@@", "".join(media_rels))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("word/document.xml", document)
        z.writestr("word/styles.xml", styles)
        z.writestr("word/footer1.xml", footer)
        z.writestr("word/_rels/document.xml.rels", doc_rels)
        for name, data in media:
            z.writestr("word/media/" + name, data)
    return buf.getvalue()


def safe_name(t):
    t = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", s(t)).strip().strip(".")
    return t[:80] or "esperimento"


def api_export(d):
    exp_id = int(d["id"])
    path = export_exp(exp_id, force=True)
    if not path:
        raise RuntimeError("Esperimento non trovato.")
    drive = False
    if sync_base():
        try:
            mirror_docs_to_drive(drive_root())
            drive = True
        except OSError:
            drive = False
    try:
        open_path(path)
    except OSError:
        pass
    rel = os.path.relpath(os.path.dirname(path), APP_DIR)
    return {"file": os.path.basename(path), "folder": os.path.join("~", "DiarioRicercatore", rel), "drive": drive}


def find_chemdraw():
    """Cerca ChemDraw (macOS: ChemDraw*.app; Windows: ChemDraw.exe sotto Program Files)."""
    found = []
    if IS_WIN:
        roots = [os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                 os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")]

        def scan_win(base, depth):
            try:
                entries = os.listdir(base)
            except OSError:
                return
            for name in entries:
                full, low = os.path.join(base, name), name.lower()
                if low == "chemdraw.exe":
                    found.append(full)
                elif (depth > 0 and os.path.isdir(full)
                      and re.match(r"(chemdraw|chemoffice|perkinelmer|revvity|cambridgesoft)", low)):
                    scan_win(full, depth - 1)

        for base in roots:
            if base:
                scan_win(base, 4)
    else:
        def scan(base, depth):
            try:
                entries = os.listdir(base)
            except OSError:
                return
            for name in entries:
                full, low = os.path.join(base, name), name.lower()
                if low.endswith(".app") and low.startswith("chemdraw"):
                    found.append(full)
                elif (depth > 0 and not low.endswith(".app") and os.path.isdir(full)
                      and re.match(r"(chemdraw|chemoffice|perkinelmer|revvity|cambridgesoft)", low)):
                    scan(full, depth - 1)

        for base in ("/Applications", os.path.expanduser("~/Applications")):
            scan(base, 2)
        if not found and IS_MAC:
            try:
                p = subprocess.run(["mdfind", "kMDItemKind == 'Application' && kMDItemFSName == 'ChemDraw*'"],
                                   capture_output=True, text=True, timeout=8)
                found = [ln for ln in p.stdout.splitlines() if ln.endswith(".app")]
            except (OSError, subprocess.SubprocessError):
                pass
    if not found:
        return None
    if IS_WIN:   # i nomi delle cartelle (ChemOffice2020, 23.1…) non sono confrontabili: vale l'installazione piu' recente
        found.sort(key=lambda p: (os.path.getmtime(p), p))
    else:
        found.sort(key=lambda p: ([int(x) for x in re.findall(r"\d+", p)], p))
    return found[-1]


def api_chemdraw_open(d):
    target = s(load_cfg().get("chemdraw_app")).strip() or find_chemdraw()
    if not target:
        raise RuntimeError("NOCHEMDRAW")
    try:
        if IS_WIN:
            if os.path.exists(target):
                os.startfile(target)
            else:   # solo il nome del programma
                p = subprocess.run(["cmd", "/c", "start", "", target], capture_output=True, timeout=25)
                if p.returncode != 0:
                    raise RuntimeError("NOCHEMDRAW")
        elif IS_MAC:
            cmd = ["open", target] if (os.sep in target or target.endswith(".app")) else ["open", "-a", target]
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
            if p.returncode != 0:
                raise RuntimeError("NOCHEMDRAW")
        else:
            raise RuntimeError("NOCHEMDRAW")
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("NOCHEMDRAW")
    return {"app": os.path.basename(target)}


def api_chemdraw_set(d):
    v = s(d.get("app")).strip().strip("'\"")
    if not IS_WIN:
        v = v.replace("\\ ", " ")
    cfg = load_cfg()
    if v:
        cfg["chemdraw_app"] = v
    else:
        cfg.pop("chemdraw_app", None)
    save_cfg(cfg)
    return {}


# ---------------- Cartella Google Drive (sincronizzazione e backup) ----------------
DRIVE_SUBDIR = "Diario del Ricercatore"
_sync_lock = threading.Lock()
_sync_state = {"time": "", "error": "", "last_ts": 0.0}


def drive_candidates():
    """Cartelle di Google Drive per desktop trovate sul computer (le propone, non le sceglie da sole)."""
    home = os.path.expanduser("~")
    out = []
    base = os.path.join(home, "Library", "CloudStorage")
    try:
        for name in sorted(os.listdir(base)):
            if name.startswith("GoogleDrive"):
                acc = os.path.join(base, name)
                for sub in ("Il mio Drive", "My Drive", "Mio Drive"):
                    if os.path.isdir(os.path.join(acc, sub)):
                        out.append(os.path.join(acc, sub))
    except OSError:
        pass
    for extra in ("Google Drive/Il mio Drive", "Google Drive/My Drive", "Google Drive", "My Drive"):
        full = os.path.join(home, extra)
        if os.path.isdir(full) and full not in out:
            out.append(full)
    if IS_WIN:   # Google Drive per desktop monta un'unita' (di solito G:) con «Il mio Drive» o «My Drive»
        for letter in "GHIJKLMNOPQRSTUVWXYZDEF":
            for sub in ("Il mio Drive", "My Drive", "Mio Drive"):
                full = "%s:\\%s" % (letter, sub)
                if os.path.isdir(full) and full not in out:
                    out.append(full)
    return out


def sync_base():
    v = s(load_cfg().get("sync_dir")).strip()
    if not v:
        return None
    v = os.path.expanduser(v)
    return v if os.path.isdir(v) else None


def check_sync_dir(v):
    v = s(v).strip().strip("'\"")
    if not IS_WIN:
        v = v.replace("\\ ", " ")
    v = os.path.expanduser(v)
    if not os.path.isdir(v):
        raise RuntimeError("Quella cartella non esiste. Controlla il percorso (Mac: Finder, seleziona la cartella e premi ⌥⌘C · Windows: tasto destro sulla cartella → Copia come percorso).")
    real = os.path.realpath(v)
    app_real = os.path.realpath(APP_DIR)
    if real == app_real or real.startswith(app_real + os.sep):
        raise RuntimeError("Scegli una cartella diversa da quella dei dati del Diario.")
    probe = os.path.join(v, ".diario_prova_%d" % os.getpid())
    try:
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
    except OSError:
        raise RuntimeError("Non riesco a scrivere in quella cartella: controlla i permessi.")
    return v


def api_drive_find(d):
    return {"found": drive_candidates(), "current": s(load_cfg().get("sync_dir"))}


def api_drive_set(d):
    cfg = load_cfg()
    v = s(d.get("path")).strip()
    if v:
        cfg["sync_dir"] = check_sync_dir(v)
    else:
        cfg.pop("sync_dir", None)
    save_cfg(cfg)
    return {"sync_dir": s(cfg.get("sync_dir"))}


def _copy_if_changed(src, dst):
    try:
        st = os.stat(src)
        if os.path.exists(dst):
            dt = os.stat(dst)
            if dt.st_size == st.st_size and dt.st_mtime >= st.st_mtime:
                return False
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        return True
    except OSError:
        return False


# ---------------- Documenti automatici (Gruppo / Sottogruppo / Esperimento) ----------------
DOC_DIR = os.path.join(APP_DIR, "Documenti")
_docs_lock = threading.RLock()
_docs_event = threading.Event()
_docs_state = {"last": 0.0}
RUN_FILE = os.path.join(APP_DIR, "running.json")
LOG_FILE = os.path.join(APP_DIR, "diario.log")
IDLE_HOURS = 8
_last_req = {"t": time.time()}
_server = {"srv": None}


def api_ui_lang(d):
    cfg = load_cfg()
    cfg["ui_lang"] = "en" if d.get("lang") == "en" else "it"
    save_cfg(cfg)
    return {"lang": cfg["ui_lang"]}


LOGO_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAQAAAAEACAYAAABccqhmAAA7zklEQVR42u29eZhdVZku/n5r7b3PVHOlKiMJEBIgs5AgKJDEEEAIINCnSMB2Yl"
    "Jb27H7tq12pVr9aWvrtVu0W71X5cqYktvtVZRBTIKgkDCETEAmkgAhZK7pTHut9f3+2OdUqpKQnKo6p+qcqvXy7IeHooZ99l7f9K73+xZgYWFh"
    "YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWExzEAj82MzsX33FscZwshbFsPWATCYmuKtIo44Nk0DYRWABTAA0NJCxi55i2PR3MwCAKZvBuXWzPRGcL"
    "wVhoapc6DhZPCtcYhN00AAzMmMPB5fIReOilelE0c45RPZpT9yEXaZQ34NJX2kvtBKyZNljc3zIYEgkAyXIFLWi7+5mQVWQZzohXwrztXGS0x1"
    "hTyNNWZqztRI4cw2RjGDxkohxxitrQVYQAgJzaqTgK1SOKS02uk63i6f1etgsy0aqnz5Mz+n/SdyCJsbW7m1NW7KtXwoOwfAYFo+H3L5auiead"
    "l341ynZOJiIcQFiv0LicRsQXKUJ8MQAmAGTPa7jVHQxgds8LcAAGYIkpDSCxwCBUvDMKC1htLpNiJ6VQj6MwPrXQo/8dlf0u5ewWg+O+WYGZSN"
    "BeSifctqUrmvfeeW1DQCFjPMQma+2JHhekcKaAMonYI2GWbAEINBAGc/LzGICdb6LY4aAoOZwFmjYDDABCIGCeEIR4bgCAkDIO0nEmCzjkg+Jg"
    "Qe75gceSZn+CviLFsBtLaStg6gQIY/fTOoKftAv7G0Y7TneFexUcuIxELPCTvMQEYlYYxvAJiscQuyId6iMFknE8gAzAyQICldGYEjBTIqA230"
    "einEL6Ezv/3i/VWvBEkFU1MTRKk7AioXw//OBztmgJ0PG+a/DruR0dow0qoTYFbW4C0GvWYAGTAzA9JzouRKByk/kSZyVwiiX37xHvfx3DrevB"
    "lUqo6g5Awmx+Z3G35Txwx2xOcB3BJyo17KT0KbjAYIBAhbyFuUgD8wIBhAOBGvAspoGKMeF4K/88V7Io/nMoLly0GlxhGUlPGsiLPsTvWbOma4"
    "jvg8wLd4TsxLZjoANooJ0kZ6i1L1BAw2xEQhr0oY1jBG93IEwRpHyewalIQhMZiWNwfesfn6txqjkdqvCOI7XRn2kpkOMLQmkI32FuXEG2hiUM"
    "irFMwMrdO/93Xq77+8on4jEGhRWlub9Ih3AD2j/neWJZaC6LuuEx6XM3xACIJl7C3K1xGAQWGvSiidzjCbbyb2rPl6y+qFqufaH5EOoHk+Oy2r"
    "STUv3T8uKqLfdWVkqa9T0DqtQCSDiM+lSldYWJzS/IN1y0FGACGjXhUyKvWsMpnP/OMD1c82N7NY3gIeKqkxDc1jOZryf73pyBWu8H7uuZGxic"
    "wRDWZBJKy1WwxPjoChQ27MMUYpw/rv/uGByu8fmwkPawfQ3Mwix4R+86aO5Y70mg1rKJ1WROTYRWIxIvgBkIh61ZRWiRWHk7s++a3/nnYwlxEP"
    "WweQ83LfvPlIrTDu/SE3ekUi02aCbVUSdmlYjKRsAICOeDWO0qmtCdV5S/OKhrWD7QTEYBv/P9+wbwqx82jIi17RmT7sM1iASDBsh77FiMkAss"
    "GXnK70IUXkTAmJ6KNfbzp4RctqUs3zVw5aJjwoGUDOq7Vcv2deOFzziBBOXdrvUETCpvwW1iGwMVK4wpURJDPtd3y1tf6nK+ezs3AQMgEaNONv"
    "2jMvLGoeBaHW10lNENK+eguLo16AhGRPxmTab7vjy631Px2McqCoDiCX9rdcv2deOFT7KIhrfZ3SBLLGb2FxXGlgWJBjBtMJUNGNvzvyc62vko"
    "ZICth638LinfgBFiSNJ2My6R++46utjUV1AkVxANzMglrIfC3+1hmurHoehFpfJbLGb2FhcepMQJqQUyUTmbfj/9Q67lfFcgJU+JtnAoBvfuDN"
    "OoSqHnFkaG7a79BEtua3sOgLJyCFCyKnLanbrmxpHbump4amUCh4RG6NQxCIjRN9IOxWzk1nOhRBSDBgL3vZK88LJJTOgEC1IYr95htL945uaQ"
    "E3gwtqswXdhmuez05TK6mv3bh/eTRUe1lX6qBPJFxb81tY9CM9JyEyqktFvOrGVMa/B6DF0+Ms0FqCGcCKOMuW1aRa4nsXe25FcyJzWINgjd/C"
    "YgAFNRE5Sb9NRUN1l7XcuH95Uyvp5vlcsMBdEA6gGSzQDGD73lGhTHQ9SDRqk2bAynstLAqUDmhPRkQq07m4+aGGJwrVPFQQA50eDzr7ZMq5y3"
    "MqR/sqZQASNvhbWAw4CQj+ZTSxMeQI58f/cu3+yk3TwDnCfUg5gG6N/41vNUXcmngyc0gJIifodYCtACwsCuAECCTSfpeuCI+a3GUOfKulhf5m"
    "epwlWjGgLIAGdl9BX3946+5q41e9QiQatMnY1N/ConjOQHtuTCq/49IvP9T4p4GWAgMy1NY4REsLmUwq8jXPrWr0ddowSNhdHHvZq1iXIWaGJv"
    "H9T1+5JTTQUqDfDoCbWTS1wnwlvv9s1wnfmcocMban38KiyCAh0qpTR0P159XHqpe2tJBpjfffjvvNAbRuBgFkHL33H91QxPFVUpMQVudvYVF0"
    "PgCU8TtZQn7p01dueWDTNPgMpv7MFeyXAwi0/jBfuXb/2a70bkpl2gyRsKx/MRx+9qDKspuJysHMG7ZroihpgK8SOhqqO7seeunyFrq7v4Rgvx"
    "xAd/R39v6jJ2OhhD6oiYRN/wsMIQGVATJpBuvyya0IAQ3suIAXJusIihMZyFdplpBfao7z/fEV8Jn6ngX02QE0I6j9//kDB84V0r0p6Qe1v32/"
    "hY36ANDZZlA3VuLcaR5GT3TKIwvILoS2Awa7Nvt4a4cPL0xwXIIx9t0WMgvI6C4dDdWdzemDNxON+sWKfmQBfc8A5kNgNSkj37ot4tSEEpmDCi"
    "DH1v6FM36jAa0Ziz8Uw7uvjiBWXZ7JlfKBDU+m8NgvOtF5xCAUJRht33EhoXWGDdTfAPjFpml9N8I+xZSAaAC+EX9rlDbeRoJo0OyDQGTP7Rh4"
    "5CQCtAYcD1j2pWpMnuMBQBA5y82/EpArCg+9pfHAt9qwZ7tCOOcE7Hop0Lph48koUqpzcct/jVm5osfBunmVmX35W8vnQwLEWnnvj7g1jdpkTP"
    "dBnXaDdoDtn4FRqDRjyccrMXmOB62C2lmIgA8oqyu7srQC6sZK/NUXqhGJEbSfLXHsOy/UujFShgURfbg/B472LbdcAAMwGdIfVoHiz3rgQhF+"
    "Akh1Mc55t4c5C8MwCpBO+R+HKp3ACTROlLgkHkMqYaxOtLCJo0z7HUyQ7/9SfE9DUyvpvgiDnPz/UDDmq/mGN8+RInxpWnUABGnn+RcGhgBjGP"
    "OuigSM+TAyEiGDTOa8y8J48ledUBmGEHZnoFDFljJpHQ3VN3D68BIAP18+HxKrkdf4sLyX2fL52e9leWXIqXQAtnROIYk/H6isFRg32T269z+M"
    "Ph8AxKoExkxy4afZHvReYMKF2TDDXAcAmxvzj8r57wIsgMFqJsK+RdposAHZl1jAVM4E5J8XGaYPNdsiFo4S2BzDfVgMOMnyVZIExLz/ET9U/S"
    "+t1JavMlDk9+6YWlrINF+3sxrgi33VBRBsJVfoMkAztD+MnRwDSlmrL3z8J9I6ZTwnOi5s0u8Cgka9gmUArXEItEILGb7EkdHqtN9lyJ7nV1DD"
    "EC7QcZix/w0fE8/1suelDp/PBwIyKcbbu3w4HmDYrp6CPmOCIXIEDJYAWJV36pDPN23aF9D9mvk9jggRCFbTVYQ6WSngpVWpo9tkw6i8IQJeXZ"
    "PG4X0G0rUEYBFKLDKswUwXAkC+oqD80vgFMM1oFoCcp40C2O7/FcNIIjHCc48l8eZWH0IG22dlX9aYYBcg1cV44r5OOK6t/YtUBwhfpyCIzv78"
    "kldGtbSQyWc7UJzasQT1P678dAWYZ/s6CYCFFWEU9mIDCAK0z1jxnSPoPGwgneDrRgeGxKY8HJnJXTrQN7ABfn1XG/bu8OGFjiEB7VWQixiktW"
    "8cGRpV69Seky8PcOoMoDkb7SPps1zp1Rid4UD9Z596wWe9GEYoDBzco/Cjzx7A1ufTIHFUWVcOAhoSWeVi9r737Vb4X186iHUrk4hVEYy277lo"
    "UlJi44gQNJt39SzdB0QCBq2/AOCcKYTnMFIagD3mq0jQBnBChPZDGj//6iFMnRvCOfNCaJzoQjrAaee4ELIEK7As0ffWDh9d7YzOQxrb1qWx8a"
    "kU0klGOEbQljkq+itgABp8dr4/c0oHcJQA1NMFOWAqwCxii1Om0Y5LgAu8siaNl59JASDEqgX+/hcNCMeo5HYJcvfz8E/asfmZNEKRoOknHKWg"
    "C7BcjZ8ABoPKYdUzyBgFgjg3x91h9QAdwPSsqkgANdxN/lsWZzAMCgiIQRIE5TO8SOnftxsCQlEgGiMYDrQNbMrT8MGA8AWIJZSn+tFqM9j2z8"
    "SsAejK7OlBp3zyp6wqu7cTjDmftQIMky25Bu8ymmFUdiJQGYiv2QT3mbvvsi2nNYE04dmP/gVvzXgTXqcHJu6da5caEQiQ0mkANDXtvFydz06A"
    "0wePmLLdfxYjo5ZmSF9iXdOLeOO817F3+luYXZnC5CfPQibqB5R7yZYEAsxa6VhDZsAcAIMJy8Htm3dHOE0TFPtgO/pjSAmecrnPcpX6G2kQ6g"
    "hj62WvYPuCLYi0RWCEwYtLn0f7uDbMXnEetKthHAMyVGLPnqBZsZReNJTOTADw8vJmEFre+VWcsgQgIq5qQwSECcb4ANhuAQ755JBycwPlcbE0"
    "CLeH8cbcXdhw/UsIdYRhZFBGe10edlyyDX/+xJ+gwj6clAOWpSVooIADYEe6EZI8AQA2bz55wM5rZzntMgMYxm0qFiM+wxIMJ+ng4OT9eCn+Aq"
    "Qv0d2tQMH/dxMe3p72Fp78zEocmXgIofZQ1gmU2GdhAyFEXvaav7SEYck/mwAMy+DPxBC+QCaWwXN/vQaZmA+hxHGUFwuG2+Whq6ETf7nzKbw+"
    "bze89vDRUqCUyOM85fpOf96rheUATh6Byuh+CcE4JiY8e+tf0NnYCTfhguWJ754lw0m5UCGNtR99BsnqJCY+c3rJ8AF9fe5O33+1dQFD+3qtqy"
    "ro3RLDS3hYt+wFHJiyP9juk3zKcoE0wdEuXrz5eVS8XYnGl0dDhf0ScAS5559fJ5kd6mExct2pDOr6HfO3Y8el2+F1ndr4uxMHQ/AjPqY+djYa"
    "XmmECvkltytgHYCFxTsav4HX4WHftL14qelFeIkeQp9TGY0WyFRk0Lh5NGa1zoFxdXlIhQdUAnAZZaHDOfsvNyKwFG9PMJwuD0cmHsbzH1oL6c"
    "ujfEAekT8TzaBmdy3Ov3setKNLq1eAgb6M6+nLWPDufyyGyv5L/+kHK8SAUaKHRRNAipCuSOGFDz6PdEUabtIF53G6JTHBOAahzhDedc958Do9"
    "+JEg9S+VN9NXG7UlgMXIAR2V+b7w4edwZOLhIPXP52hbDn5Wuxrn3T0XNbtrkYlmyrLutw7AYmRmUVnGf/1N67Bv2l54nV630i+f6O9Hfcx6cA"
    "4aN49BpiIDocvffKwDsBgZxi8MvC4Pr83fjh3zt8NN9IHx14RMLIMzV5+JM1dPhh/JgPTwaInpAwmYk01ZDmDISIByePbMPa6hf2QEwEiGm3Cx"
    "f8o+bLhxfVDzU/7G70d9jNrSgOm/moVMONP9LnK/v9SePzPnKwOwSsCysv8yus9SuV+T1fh3NnbiudvWgJhATHk5ADIEFVGo2FeBuf/rAjAxON"
    "sKXKqbMn2TAdkSwKLUQIX9XUIJ+LEMXvzw80HdrkR+0Z8B4wRlw7vunhvwBY4p2/1+6wCGRQ4w3I0/kNhygWZvBYy/wPqb1uPgWQfgJJ38GH8A"
    "BIJ2NWY+OBv12+qgIn7ZM/4D4wBsEWCLgGLeKwXz99KVaYTbw9kZfP03OBaMUHsIG5a+hDfnvY5wezh/xt8Q0lVpzHxgNsavHY9UVSrL+A+/Xo"
    "z8OQAuHx5qWJo/lyEHyPkZPogRagtj++Jt2HLVK5j3nxeiZmcNVFj1K+qyYHidHnYs2IEdC3fA6/L6ZPyZWAZnrDwTZ/zxzGCvX4ny6sTsw83a"
    "EsBiaOt9BmTKwZb3v4pN8Q1IV6bx3O1rkK5OQabzT9l7Gr+TdHBw6gFsvGl978EeeRi/CiuM2tKAGQ/OgnY1hvscTOsALIaGy6AgVDlpiQ3LXs"
    "LGpeshMxJuwkW6OoXnbl8LFc1AZmQPJ8An/Z0sGDIjkK5J4fmPPRcw/pry1vhrTyPUFsZ5Pzs/YPxlbiuTrQMIOgzsSB47EqgvXNGJ75/JAAw4"
    "aQfrb34Jry3YgVBbqNvonJSDw5MPYc0nn4GKZCAUgYU5ye8HQAZCBcTdc7evRbo6BeGLvGW+xjGQvsTcn85FqC0UdPiZnsZfbuvEzgOwKEX3QA"
    "yhBZxUzvhfy87W415pvNvp4tCZh7D2jrUgc+pIzgi2/DbFN+LQlIN9ZvyNYzB9xQzUba3vN/dQjsifBDQAC0sCWhLw1NH0nUhAJobMSBhXY8OH"
    "1mP3xbsQ6jixJJdlQOQdnHoQG25aj1n3zoEKqW7e4NjvDbWF8Mr1L2PXpTsRagvnPayTNCFdncY5/z0NE588HenqdLAVOULWiWNNy2JwCD+G0A"
    "Q/lsFzd67FoakH4B0T+U/oBLpc7FqwEwBh1r2zoMI9nQAFgz3aQ9h16U5svepVhDpCfTL+TFUGk548HVMenop0ZRqkc/mEzQB6oA1AJawOoBRq"
    "63LiAHp+lSG1wLqPvIgD5+xH5FAExj21obJgeO0edi7YATLArHtnIRPzAzmuMHCSDg5NOYBNTRsDlV9fGP+IQt3WekxfMR3G0dmx13QKwnF4rR"
    "PLAVgMTgIAAgvgrEfOQvRADDqU/xgtloxQRwg7F+zEzgU7EeoIdZN26eoUnr/jeRhXn3CU9zsZv3EDxv/8n5wP4UsYx2AknnttHYDFoAUm5Wo0"
    "bGzE9AdnQId0IPnNM1gxMdyEgw3LNuC1ha8hfDgMBuOFW18INAO9tgtPwVHI4MjMd/3v8xA6EobydHaqz8hD3hyAYQblWg0thoDcKY9nz+Duez"
    "32dkkDqeoUxq4dh5mR2djwwZfgpJ38Su5s3e+kJTbc8hJIETrGt+PgOQfgdXh9YvyVqzDj3lmof7UemVgmS/pxWSf+/V0nlgS0GNxSIEsETlo1"
    "CSDGxmUb4GSc/Gr3nBNIOdj4wZcAJridbt7GL3TQa3DmY5Nx+srTka5Kj5jtPlsCWJSOEzAB+376E2diyu+mIlWVyn/CTvbbRMaB8EXeZD1pQq"
    "oqhXFrxmNa6/SA8Tf2oGvrACyGzAmkq1I463dTcMYTZyLT12hMnL/x5xj/bfWYcf9MaFfDnnLfxxLAjgUvgdoa5cABIL+Vkv2fylWYcc9MMDFe"
    "v3R3kNLLwn3O3Chvt9PD7J/NgdPlDGulX+7Jq0I7ADsOoCQsq3zuM9/7JUCFFGbePQsq4uPNd7/Zp979U91LbozXeT8+H9G3Y1BRf9gM9Dzp88"
    "/TA9gSwGLIFywTQ4c0pt83E3Vb65GpKMzUXeLg/L5pK6aj/tX64W/8lgOwKEs+IJumO0kHc++ah5rtNfBjAzPW3DTf01eejkkrT+/e7rPotwOw"
    "rbi2Hbh464QMoD0FJykx9wfzUPV6FVRU9ctoSRMylRk0bGzAtPtmBFN9eKSt4QK3A1vTs+Zf7HUCTVCehtPlYubPZ8PtcgPJcB8IOzIEFVOo3l"
    "mDWT+bA+0Gh3eysetkYBmAtT7rAYruAYLorSIKVburcP6/z4OTcqC9/JxAN+Pf4WLmL2bBbXdhpDn6s3adWA7Aogw4AU3wYz5qttcETiDpBDP5"
    "zSkmggDQnsas/z0H1TuroWK+FftYDsCmAOWTAvTgBDSQqUijbkstpt87PWgeknxCgyZDIBAyFRlMv2cGGjaMQqYyneUP7DqxGYBF2YERaPdT1W"
    "mMWTsWM34xE8YxgYiHKTD67KU9DT/i48yHJ+O0VRPhZ7f7rGTl1LBnA5aRQZTbsSADvV/mLKMf9THhydNQ8WYlXm16GW1nHoF2AqGQ0ITIgSim"
    "/N+pGPfM+EBDwBR0ItLIW699fe5WCWg9QHErgAL8PuJgT7/6tWrM/e4FODL5MI6cdQTGMah8vRJ1r9TD63QD4+9ZIrBdJ4VzANYDWA+QD6g464"
    "QMoMIBqVf3Sh1GbRwVPBUZqAj9aI7wY7tOYOcBDM9XWwY+gIt4mE4uuncPBu3xdcv2F5EDaAMQtfF/SGEYcDyCcEp7oXtRAZMdr1e0tXLML7dr"
    "8vj4n283oN0FKIM3KgSQ7DK48KpqhCIEowGi0lt4AHDJDbUg4rLIVizyLQHaAES4jE6nGD4gAlIJxmlTPMy/sTZgxkvQbQsRHB4zZU4EF1xRjb"
    "88fAQVNQ6Mtutl0OtEtjqAYeUAjGZcc0cjwjEROIBSrQKyHNxVt45Cdb0Drbh079XCOoCSfzkS6OowmHZhBWZdUgGjg0hb0s7KMOrHunjf0jp0"
    "tWsIaT1A2ZYAdAJyAba0G7SqWmvADROuuWNU2ZxWRYLABrj4A7V49tE27Hs9Ay8swMa+0cFZNUUTAmV/teUABi/6t2ks/uAoTJgShjGlHf17ZQ"
    "EMRCoErr2jAT/50hsgsF02g80BKHs8eFnX/SrDqG10ceWH6sEGZVVLCwEYDcy6pBLTLqxAot1ASPteLQdgkWcaDaS6DK66tQGRShlk/+VWSmcJ"
    "wWvvbIAbFsHWpX211gFYnLx+IwGkEgZTzo/ioquryy7698oCGJgwJYz5N9Yi0alBEnasfInBngtQgtCacd3HGyEkBbV/mYZOokAbcOWH6rHmsS"
    "NIdmhIh+z5kkUNIn2zUTsSrIQuIQidbRrvvrIak2dFYQyXBfF3UgcAIFIpseTWBqS6TJDN2HdtR4JZHG8sWjGq6xwsua0xaIMdBiqaXBZw0dU1"
    "mHpeDKmEKWunNoI5AOtWi3kJCXS1KyxaVo/6sS6MGR4qulwWICThuk809pAG23deCimAnQhUIoRZMmFw2tQwLrmhNiD+BA2rz2cMY/KsKN79/h"
    "r85beHUVHjQNs+gSJwAMUaC25RVBjNuPbO0YjEynTb75SZQJAKLLmtAVX1LpTtEyizEsBmVUUi/oBEh8H0Cysx+9LKktf7D6QUCPoEPCxaVo+u"
    "Ng0hyK6BISYB7UiwoTQKBIo5zyNc9/HGrBCgTET//fm82T6BS2+oxZrfHcbbb2TghYTdFhzCIsCWAENpEJKQ6NSYH68L9P7MQVQcrp+Xgn3qSE"
    "zi2k+MhlacdXgWQwVLAg6hMWQyJtD7f6Qhq/gb/kWxEMFEo9mXVmH6RZXY8OcOxKqkHRxS4PhvR4KVQTqcSRosua0R0QoJxggixYgBBq77RCPC"
    "EWGNvxwyANsOXNgomE5oTDongvcsqR0x0b93FsA4bUoEF76/BitbD9jxYQVLAXI2atuBSzhNY2ifceOnx0BIGlnRv0cGxAZYclsjahtdqIyx24"
    "JD4YztIxjc+kxIQqJD48Kra3H23Iqs3n/krfwcIVhZ5+CaO0YjlTSBU7DLpDRLAEsCFgZaM0JRias/1jjiHyZRkAW8Z0ktVj10EHt2pOCFJdjY"
    "VTaQIFMkJaBVVwz0khLobFO44q9HoWGCN2Kj/7FZgJCE+N+OhfYZgLFrZcBX/gMY+3Y4KGwKMJBol04aTJwaxqKbGoad3r/fNaggGMM4e24FLr"
    "qqFn9++BBiVZYQHHAKkOc+oOUABo30AtJJg6s/Njo7399q4Y9duFffNhrhqNUEDKoDtgVA8S8ShK4OjZkXV+K8RTWB3t/Oyz8uC2gY7+GKDzWg"
    "o01DOGTXDoreCmB7AQYDxjC8MOHGT43tbo21IzKPzZACQnDRTaOw9vEj2Pd6Gq5n+wSKTQPaEqDIkNltv4uursWEKREYPbKJv3fmSABmRjgmcf"
    "XHRiOdNCV5BuJwgyUBi7yo/bRBbYOHa28bY4m/U0UjGfQJzF1UjVnvrcKmZzoQrbScQBETAJsBFDetBVJJg2vvHI3KOmdEKv76/tAYJAg3fHos"
    "vLDtEyiZDIBh7FjwvkQzQUgms3r/a+pGnN5/IM8t1ydw0dU1eGLFAVTZ8WF9SACKNRbcos8vwvhA/LPjIEeo3r//mVNACF5z+1jUN7rI2D6B4j"
    "lc+wgKjxzx956ra3HO3MoRr/jrswPIKgSr6hxce+dYpBPGcidD7gDs5mpeFzGglUEkInH1bWMsadpvJ5DtE7imDqefG0WqSwcnJNk1NhQHg7RZ"
    "L5DHxWAIB+g8onDFhxvROCFko/8AswApCfHPjoNRJlvb2iu/K6cFbi1MBmAfaR6KPwqIv4nnRLFoqdX7F4QQNIxz5lbioiX16GrXIGkVgn0xf8"
    "sBDOqCBTJJg6tvHRPM97d6/0Ixqlhye/BMjWarobQkYOmtUCGAznYfsy6uxtzLrN6/0FlA4/gQrvzQaHQe8SEkYMmVwsDOBCwQjGaEwwJ/9enx"
    "3YvW6v0LxAdktwUvW9aAtY8fwt7dKXi2T+Cd7ZSLoAOwddU7X0ISOtsVLlpSj9OmWr1/UQjB7j6Bsdk+AcsFDHI3oMU7Lc5MxqB+bAjX3j7uGO"
    "KPg6N/LAYS/gESR/sEFtdi9m9rsPEvbYhWONlMy6L4JYDFO9T+hFSXxvUfH4eqeueY6E+AsI+4cM4geLbX3DYGL69pt7L0wXUAdh7AcfUTEZIJ"
    "jTOmR7FoaWOP6B88I860Q23+EbKNAPaB9e3pAjoFObkJomYawAZCBM1BZ82uwCUfGIUnHnwbVbWu7RM4oZ0W2gHYduDjHwkxjAKaPnsaHDcg/g"
    "RRkPYLB2rzD5F+8sugkH1ufY/2AKcBd98zCL3/ke4HSILADFx35zisW30EXe0KjkOWmz7W/lWBHYCN/8fEJ0noalc4b2Etzp1XCWOQTf0ZIAnO"
    "HIba9COIyhggPPRlUuugWhkJwPgBcyzd7AsujXuliIB+4w/Qe5+CHHMxwBpEgRagqs7B4ltG4/5/3Y2qWte2Dfcr/tsSoL9mA60Z4ahA02fGZx"
    "9JdtuPDUAS/gvfgOl8ExSqBkymBD8EAdoH6zQoXAcSDjh5IHAITiT4HEN+jxIMwF/zD5BLngDIBcBHtwWXNuKZ3x/EG9sSCEekJQT74QJE33+5"
    "hZCERJvCVR8Zg9ETw0f1/gEJANO2FWrzf4C8GMC6RI0/AwrXIXTBFxC57N8RXvwDhC75GkT9OWCVREnM42IN8iqg9zwNteOh4J7YdPcJOC7hps"
    "9NAGtYQrD/TItFX20nkzYYPSmM9zU1grnHth8HWYBa/69gP5HdASi1hUmAUaBwPcILvw1nynWgaD3Iq4QcfxHC7/sunNHnB/dfEk7AAI4Ltf47"
    "2UwqKLMCsRVw7rwqzFlQg2SHttqLojoAe2BLYOwUbPvd8DfjEatywCar92cNCAG99ymoV38OClUARpWgBxNgPwV3+s2g6klA8kBwn6yBdDsACX"
    "f2rSAZKo0ygA3IjULvWwd/4791ZwHdGSkDTZ+ZgFBEBrsBVgVUnJmARweCjdx/hAC62n3MvrQGF1xeHxB/vfT+BLXu/wMbv0STKwKMDxGpgxz9"
    "LiDTBQg3G1WzmgWVgKieBFk3FaxTpZEFGA1yQ1Abvg9OH8o+W+6WXI+eGMb7PzIGnW1Bn4BdqQxAFzgDsAAzQzqEa24bByF6cCKsAZLQe56Afv"
    "1RkFdZmrV/LmoKJ2v4/I7kG6RXQn0fDDhhmI49UJvuymqDTTahCbYAF93UiDGTwsik7fgwywEUAVISOtsULr2+AVPmVPRQ/GXZf5OG/8wXUdrN"
    "qgwIF5w8CHN4G+CEe0uV2QT/P7Ef5vD2bBlQIk7AaFAoBv+lb8O0belNCBpGrMrBjZ+agFTCcgHWARQ+cUYmbTBqbAgf+PiEY4i/gPlXOx6C3r"
    "8O5FUMYu1MPa4+uAEi+C/fH+z/u9n7zRo/QtXwX2mFSR06eZYwRJkLZ7qgNnwv+MxZ5yRkQAhecHk95lxag652ld2VsWu3YA6AmUfsRQJIdipc"
    "fstoVNX1IP66o38mYKmlMzjGn22QCfa/VHARBan7qZwBG5ATgTn4CtJP/hNM2w5AhgA3Ak4fQWbNv0JtfxjkRkuvjDEK5MWgtt4L07YVQcF/lB"
    "AUArjmtvEQEjAmy1qN0DWb75uznSqn8pAi0PufOTOGy5Ydc7pPTvSz4d+g960DRaqLy/wHG+DgTGfwn+EakPQANuDUYbBRICcS1Pgnc0RsACcC"
    "tfc56AMbIGqngmQI5sg2mORBkBsr4XRMgjPt8J/9IkKX/7rXezKaMWVOBS69oQF/uN/2CVgHUJDEk8EaWPq5Sb31/sEkAHD6ENSG74PcUHFbf3"
    "tIdp3TLoEzcSFE7eRAtWcUTMcb0G8+DbVrFTjTeeoInt1eAxuY/RuCcwtkKEtgmhJ+IRrkVULv/A303j9Bjrmkm4TNEYLX3zkB61YdQaftE7Ac"
    "wIAejiQkOzTetbAG515Q1UPvj+4OP7XpLpiOPQGhVqyikwSg0yAnitDFLQhd3AI5cT4o2ghyY6BwDeTod8Gb+zmEL/s+ZP1UcKYjWxKcvBwAAL"
    "jRIOqTLG3j78F9MAjqxa/3cnI5QrCq3sXlHxwTjBK3hGChHMDIU1NoZRCKCtz02Yk99P45wxEwbVvgv/RtUChWxOgf7N2TW4HQJf8MOf4iIN0G"
    "ZDqzGYEOyg4/AaQOQ1ROQOjSb0COmgb2u/Lbx8+RgOXCmrEGhSqgdj0Gtf3BrOPSWV8Z9AksXjYGZ06PIdmlskItqwQaIAk4si4hgm2/qz4yrr"
    "feP/cwiKA2fA+c6Sq+5JcZ3oV/D9EwE0gdCv4eid67ACSCr/tdIDeG0Hv/CSLaGDiJ4TibkBlwnKxEWCEnEe7VJ/D5SdD6qDRmJK1fWwIMkGvL"
    "pA3GTArjsqWjj9/2ExLm4ItQW+4NGn6KRfyRAKsE5Lh3Q467EEgdzm7NnZwkg58AxcbCmfoBsF8iar6COwADcqLQ+9dBbflZL4lwrk9g2gVVOG"
    "9hXdAnYCc0WweQ90MRhGSXxl996rTeen8cLQP8Nf8I9jtPXWcPMP0nZjiTFgLG5G/IInACzviLIMI1wTbhsMwCDMgJwX9uOTh9sDsL6H5PDCz9"
    "3ER4EQGjjV3YlgM49SUEkOhUmHZBJeYtrocxDMpFj5zkd+9T0G88BgoVU/JLAPugcA1EzeSgEy5vjWuWN4g2QlRPAuv0MB1JlpUId74F9fJPsj"
    "sl+mgWwEGfwKKm0ehqV5ByJHFZheYARshlOFhHN3022PZDd+zsIfld8w9ZyW+RjYo50OQ7kX5IcgPZb/9+toxgNMiLQK3/Hkz7jl47GUTBFuC1"
    "t0/A6IlhpNMm8KvW/PuRAYyApyYFoeOwj0s/0IizZlf2nvDbU/K75+ms5HcQlHLG9J9jyO0QDGsETtIkDkC99C+5QwS6uRw2jGilxF99amLABR"
    "DZwwEtB3Bi4s/3DWoaXCz56Pgs8dfT+/WQ/DruIOyXZxt3UodhOt7IzuvjPvysA04fgel4PasWLEQWMAhZT7+cpAKFYlDb7jtOIkwyEG/NW1yP"
    "ae+uQqJTZTs5LSwHcEztn+xUuObW8WiYEMoSf72jv78xK/nNKugGwS2BWUG/8XSQzuf7N7NSX73vJZiu/QNv6unuPVBHCcWikp/9uUcJ9jvhP/"
    "vF41wWgOz4sEkQontou00BbAbQg/VPaJwxrQKLl40JiL+ep/sMpuT3OJY7Ar17FUzba9nOPX1q4ycnyFa2/BrZkzQHZPyc6Qy2Fr3K7JBTBU63"
    "H02dSqIS6C0R7m6WQo8+gdmVuPT60eg47EPabcHAMebzTW0Aov0QGZRRFQnlM67/xGlwXBE4AOppULJb8lv0hp8TpPLG70TmmW8jNP8bgWTXT2"
    "QNm3p/b8743Qgya74HfWDTANqTs1tqfgLOpAVwJl0GUXNmUFp07IF682mo7Q8D2s8ODymFbbajEmF55e+OS2KYgas/Og5rHz+IdMpAyuG3nq0Q"
    "qI8GJgSQaPcx9311OP99dcco/gZT8nuyLCAKffBlpJ/8Cjh1GAjXHU3r2WSViRLwqgDhILPme/C3/XaAjT0M6Ay88z+F0HuXQ467EBSqAbkxiF"
    "HT4J3/aYQv/UbgYHSJqA1PJhEmAhtG44Qwrrl1PJKdqsdAl2EY0SwHkN9miTEMLyKw9AuTjn9wgy35PUV6aw6+gtQTn4X/8v3gxL7ACbhRwAmB"
    "/U6onX9A6o9fgL/94YFpFEiA/STc6bfAOacJSB8B/M4sB6ABlQSSByDGnA/vgr8rLSN6B4lw8LECQnDxzWNwxrQYkomeTmBkbgSO6HZgKQnth3"
    "1cc+sEjJkYOT76D5bkN08nADcKTh5G5oX/gL/5fojqSSAnAjYK3PE6uGsfIOQApxIFux2iYgycKR8AUkd69B3gaN1PAkgehBx/IeTYC6DeeGqQ"
    "pyGdImPKSoSdc+442i6c3SF0XIEbPnka/udnXrH810j94N3z/SdGcN0dE7pHfh+bRw2O5Df/xQ3hgEJVgE7D7N8I9dYa6LdfAKfbAK9i4Kf6kA"
    "CrDOSY8wLC72Qy4qxFyfEX9eANUBLP6Z0kwrlJwue/rx5z31ePrg417PoECi8EasMw66YKWP5Ep0L80xMRrTxG7z+okt9+vN7s/eX6+INefqdH"
    "W+/A02iKjcmj94CC8iQ2GkQCJTU/8B0kwj2/ZennJ8ELC2g1/LoFVUEdwDDjAIQgJDp8TH93dXa+fw+9/1BIfvvtCEzxevkzHXn+ThF8b6nR6S"
    "eRCOf6BMZMiuCypWPQ1e5DiuHGc9kS4KSuTAjC0s+dDscVvZPXoZL8ltDTIelC730hIPtOtkSyPIne+xwYpsQc5TtLhIPqJegT+MDtp2HMxMiI"
    "PU9gxDkAKQO9//wbxmDKnKreev/u6K8GUfJbavZvgvT5yGuBAjFckx0qckxUMQrwKmDaXoN+/elgGGmpPaueEuH2bb0lwrk+gSoH8b+dhGTnyJ"
    "wZ0IduwGFwXBIBmZze/2PH6v17RP8tPwtm/Jfioh4UJ8CAdJB54Ucw+9YBkYbeHAMREK4Bp9uRefbbMH5HiR6EiuwU4U6oF/75OIos1ydwweX1"
    "mHZhNbo6VCAYGhZHgxU6AxgGZZEQQLJD4dpbJ6BxQri33j8b/Tl9EP5zy0FOaGQaf+5ZCBfsdyH15FcC3UH6SDD41I2CVRp69yqk/vgFmIOvlr"
    "ajZA0KVUJt+SX03id7SYSP9gkILPvc6UerhHIv/fvgh0eMDiA35eeM6RW4/JZxx+j9A9IIwoF6+ScwnW8NsuS3REsB6QI6g8wLP4R6+UFQzRkg"
    "kjCdb8K0vwGSWSFSyTtKAkNArfsW5JWXHrcugvMEqrDghjF47L49qK4bOecJjCgOQCvGjZ+cdJT4O0bvb9p3QK3/HsiLDL7kt1RLAZIgrxLsd0"
    "HvfR7qrWfBXfsCcrRkegDyyAK8GPTuR6F2/lcviTBwtE/gmlsnoKbBg+/ziCEER8Q2YO5Y77mL6jF3UX1vxV/3Qieol/4FJnEgWNj2YLmj7z3r"
    "IAPNQcXR1uQy66RhIqjnlwfj1XpKhHv0CVx32wQkOvwepz/bduCyNn8QoDQjWiWx7PNnHL9mc5Lftq1Q2+7LNvwoa/fv5AjK6fyAY94zeRXQB9"
    "ZD7WjtNUU4yAICJ3D5LeNw1uxKJBI6SwjakWC598/l+CSICMlOjfMW1GPs6REw8wlPi/Gf/WLpSH4tigOjA4nw2i8fJxEmCuZBOq7AoqZxyKQM"
    "qIwHCJKWXDAH4GtJYC5LwpANIxQW2PJiO9oOZroFILnaECSg9/4Jeudvsu2ztvYf1lmME4Zp23VCiTBR0B364qqDZX2mIIFgtHIK5ACY0tr4AN"
    "qo+0zs8nGFzAwvRHhzRxce+uGubgFIT4JIvfj1Epb8WhQ8C/DCUJt+CE6+nc34uFsQ9szv9+OZR/chWilhjCm70E9gMuwrhmgDgGnT4jwAB0Dc"
    "DND/e/XiDgO8KsgDc/kVgFozKus8/PFXe7BlXTuEJBilgkk/O1ZA7XoMFKqw0X+kZAEyBNPxJvznlwNEYGNAROjqUHjg+68hUuH0DhJl88mYBT"
    "mkOd3W1Z7YAgAtLRiIA+jlC8JcxoQgAdAGuO+7O6CVyQ696IBa902QG7ak/0jLAsJVUFvvhTm0AUwSJID//vFuvLU7CS8kYLhcNUAMA3hhD4Up"
    "ATbHW7PnYtBWQnbDtAw9gNGMWMzBpmcOY9X/3QMhBfS+F2COvApWqaDvXTi2DBjuIBlEfb8DnOqA2v0IBAG7Xm7Do/e8iYpKB1qV5xpnBgu4AN"
    "PrqZpYgsGnXMyn9BLT9jVkf4nZTRBggKlMw6UxjEiFxK/u2o25ixpRNe4ShG9YB7Xx+1Db7gcn20ChaKB7tynB8CwAMu0gIjgTroAz++9Aoy+B"
    "MYz7vrsLmbRGzHNgTHm+e2IwkQCz2df6zCXJ5WABkBmQA9jcuD/YTiexm1mBwFSuUZIZ8DyBg3vT+NVdO3Fr81Rw7bnwLvkxnBmfgdr4b1DbHu"
    "heJNYJDKvKH0QSzmlXwpn1Bcjxl8FkU+CnH96HF588gKpar8wlwAyCAAG7AWAzWgeeARwl0uhlBWWYylskqTSjosbFH3/1Fi65djSmzqmEMQai"
    "dlrgCGZ9Adz1ZrZ11DqAYZL3B0IgtwKiYW5gKsaAmNHVxXjgf+5AKOpAG0aZmz8Hsw95MwBMm99AWD1AB9DaGjcAwLpruxamU5CoMqy5vI+bZR"
    "jDuPe7O9B895ygZZRN0DJSPRWonmptZtimAgzAgFlASIH/+vF2vLU7geqyj/4AiIU2PtiIl3pm7wPMAIgZTAtqlx86vWPhVkGh87VRTFS+bJnR"
    "QLRCYtMzh7DyobewqGkcjAZIivKVulrkaSQSxggISdj1SicevecNVFQ5wc5QmXs2QUJok+pMZRKbguC9qRAOAFg+f5VcvbpFnTFn4Z+l453v61"
    "SufEL5OgFGpMJB6w9ew9xFo1BZG7SACqKsKMhiuGYAbILtsnv/dTsyaYNYyIEp8+jPDHZEiJRObjln01/eZDDRKQjAPnEAAMCCX+BgYgKV+3YZ"
    "M+CFAkJwxQ9ew+3Lz+5ZMVoMZwjgqd++jRdXH0RVnRts+5X/hzJCuIJ1en0LWsx0LJcAdEEcQMvqBRoA0uw/xqYrQUJEmU2Z8wCAUsFMuKcffh"
    "v730wFM+HYeoBhzwFQkP6HYxJa8/Ao+MgQM8MI/WsAaI23Aq15/Fi+v78ZLDajlSLnNfzJEdGLlE5qEIZN61yqS9vKfwQhFBaQZdzwc6xXI5LE"
    "Bm0ZpKY98OLle7JZemE4AADA/FWidXWT+mte+Zgk9yKfkzycAmW0wrGRf0RkAMjuCvLwGfnIZBwnLDPc+eID6y7f0wwWLXnU/31yALktBWbzmD"
    "LpZtDwGidWruovCwsGWJADIvFILlhjNfJyAHkbcWtrk2YwpTMHn/N1apMjPMHMhm3ibGExhOkMMwnIjEokDPghAGhZsCrv3KZvNfz8Bc6Pnlvi"
    "zxn3kagrY5crk9JEJOyLsLAYMh9gPBkTPicfv+fF993VDBarVy/M2wH0yXhznkUY/9cZlUgRZacpWFhYDJH9B6SGJHkfAKyav6pPNt1n2mtFfI"
    "Vsam3SH5z9x/tCbuWytN+hiMixr8LCYvCjv5QeKZN5TR7eOf0Xuz6Szgp08w7KfU7fW7trB/qJMQoBGdjXWaQWFhYDq/0BhmFHhAng/3P3ro+m"
    "ls9f1eeMvF8bX7lthpvn/GFlSFYs8FViWGkCLCzKwAmwIAeG+ZCWfM79zy84mDXpPjmAfhF4uSlBxLKFmcHEdgfdwmJQzR/GlTFi1nfd//zCAy"
    "viEH01/n5nADYLsLAYUutnIYLoT65/9v9Ze9kh6kf0BwZwOOjmeCuhNZsFGF7QPS3cwsKi2PavXRFzUurwXfesXXzwmjhLtFK/RloPKHXvzgJm"
    "/eHRkBO73FddGmSP1rGwKCJMtvbfR54/48y1Tx1uwXLuT/QfUAaQ9QBAC0BMf6u0vwEkBcPYfjoLi+JFf+M5MSetD//DPWsXH4wH0b/fXQ0DNt"
    "R4nGVrK+llsx9fHnFqmlN+m9UFWFgUx/q161TIjO56YspL77t8M1qpFU0DOs1mwDLe1laYOFbISmfHN9Kq/UVXhh0w6/I+Wtle9iq1of+GBTnQ"
    "Jt2hFe5sAZlpzZsGzLoVQMdPjDjwk+fv9AWbW9kYnT1AhO17s5e9CmT/AfEntU596cFNi7bH4yxbWlpMCTiAoFMwHl8hf7l+8YsZk/iiKyskcz"
    "COyG4MWFj0M+M/WvfrkFPtpFTbQ/dtuOKHzfNXOq39ZP0LzgH04gTnr3RaVi9UN8/8w688p/LGtGpTRMLyARYWAyD9HBEiw/o15q659264+kh/"
    "9/xPhIJu2a3e9QtuBsSh0aMfM0CTI8L12qQNlflhIhYWQ2X+giQRERQyV92/4aptm+PT5ebNMwo2y6jAvfzEaF6O+zYsOax1sskYfVCQC+bs8C"
    "VbD1hY5Jn3g8GkJbnkm9SdD6y/4tlgx62poGfYFyUyz5+/0lm9eqG6eebvL3NF1ePKpDRDi3KfImxhMYipvx91692EOtBy/4Yrlt9x/nPuT56f"
    "6xf67xRFtbdr192mef5K5641i7ed29i0xxWx6wwbwzBknYCFxSmtX4XdGjfpH/np/Rsv/0Lz/JXO9/7yXl2MP1VUY8yJhJbOfOR2T1T8RJmUNt"
    "CCrBOwsHinyK/CTo2TVu0/vX/j4jsCuT24UKRfkTmA3mhtJd08f6XzwIYrf5oxnXc4IiwF5HAayGxhUdC0P+weNf54fIUspvEX3QEAQMvqhaq3"
    "E4hIAUdYYtDCWvxRywdDR916N+0fNf7gZG4qqoUMWiqeIwaXzvh9k0Ph/wRErTJJqxOwGOlhXxMJKYQHY/zl9228rKXYaf+QOADgqFCoafrv5j"
    "ki8msp3LEZ1WmbhyxGqO0b5YiwAwildfKTD2y+8qdB5G8atDPqB52My2UC15/z0NiIU/1zV8auSOt2w2AQ7BkDFiOk2mfokFPlaJPa6pvkR1ds"
    "uvrpYm31lZQDAIA4VshcG+PNM/7QTMJZDjCUTttswGL4p/xCSldUQJnkioR/5JP//coNB3M7ZoN9O0O2HdeMZgEsRwvILJv++yuIQv/uyPDUtG"
    "o3AEBEojsJspuGFmVp7D3WLzMzoD0Zc4xRbRrqqw9sXPwDAMim/XoobnHITStXEsTPXFHtRuq+RkJ+GiBkjx8nAgnrByzK1u4RMPxCOI4rolAm"
    "+ahW6b998JWrtwwm2VeyDuDYkuCmcx9bJKT4hiui71YmBW3SmrOOwC4ti3Kr84VwHE/E4OvEHib+6gMbF/+sZ+Ab6rssiQGem9HKAFM8vlyuWH"
    "3W9tBp7727RlXsBDDZlbExRERslGYCrIrQosSjvyFmTcKRnqwQbPTbhtV3U1Lf9qsNlz/FYAIg7t71UV0K91tyxtQzG4hPW+FJUftBAn3OEaEZ"
    "hjV8k2Biyp5BQARLFFiUQIEPhgEAKTwpRRhKJ94GxH8y8X88sPGyt4Naf2iIvrJyALn7isdZ5B5WD0dwK4HeI8mDb5JgVjr7EQiDoGq0sOiZ4g"
    "Nkgn8Lx5VRAIAxmVcY/CBT4j8e2Hjd20fT/QV6KGv9cnMAJ3QEAHDT9EcvF3CWGdbv92R0tGEDzWlo9g0xDEAEYtt6bFEcg2dmgIhISEeEIMhF"
    "RnemBclHNfih9rT/4CPbrkqXuuGXiwPo4QhWiJ7a6A/OerpRq9TVDLOEYS6QIjRBkIRhDc0ZGNaGcv0G3ROJWPT42NZBWJzAyAEGMQUEfvDfBC"
    "EghRQeApkKw9ddHQJiDZPziBH4TeuGRa92l7Fxlq2tMKVs+OXmAHpxBIgHg0hzX/vY2U9VJmR6nkHm/UTyAmY1XYpwvSQ3+1o1GAzNGRAIhjUY"
    "xlgfYNHDEEiQQwyGIAcCEkQCgIBhH8qkEwSxiclsIri/yYj0mv/acNUbuZ9vBovNcVBrcEgHl9HnLltvTfPnr5KNq/fzsYcjxKc9UgdhZhLjXY"
    "Ll6cw800BXEokpzMwgrvZETGR5Gwtr/kHWaPRhQYKY9R4S7l6G2s0G24QIrQX8lx/cdOXrPX+qGc1i1fwFYsHqVaYFLaY8P/nwSN0oHm8V+/Y1"
    "0Mlexs0z/1TbJRSHVddYiYoxCp0Y6OloFuUOBQcVUEh0pp301piZTFM2zGxrwQmP26J4fIUAgGmtm7hcjX4YOoATOAS0in3zGwgAFqxeYFqCes"
    "xOH7DIC0FK30r79jVQY+N+Hi4GP0IcwDs7huDlLqfN8emEVgBxu9hHNHJroBVoRdz0MAsbLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLMoR"
    "/z9EwyeTeFY6QAAAAABJRU5ErkJggg=="
)


def logo_png():
    import base64
    return base64.b64decode(LOGO_PNG_B64)


def logo_icns():
    """Icona Mac (.icns) che contiene il PNG 256x256."""
    png = logo_png()
    chunk = b"ic08" + struct.pack(">I", len(png) + 8) + png
    return b"icns" + struct.pack(">I", len(chunk) + 8) + chunk


def logo_ico():
    """Icona Windows (.ico) che contiene il PNG 256x256."""
    png = logo_png()
    return struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png), 22) + png


def make_shortcut():
    """Crea sulla Scrivania l'icona del Diario (Mac: una vera .app; Windows: un collegamento). Ritorna il percorso."""
    if getattr(sys, "frozen", False):
        raise RuntimeError("Stai gia' usando l'app pronta: trascinala dove preferisci.")
    script = ensure_installed()
    name = "Diario del Ricercatore"
    if IS_MAC:
        app = os.path.join(os.path.expanduser("~/Desktop"), name + ".app")
        macos = os.path.join(app, "Contents", "MacOS")
        os.makedirs(macos, exist_ok=True)
        res = os.path.join(app, "Contents", "Resources")
        os.makedirs(res, exist_ok=True)
        with open(os.path.join(res, "diario.icns"), "wb") as f:
            f.write(logo_icns())
        with open(os.path.join(app, "Contents", "Info.plist"), "w", encoding="utf-8") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                    '<plist version="1.0"><dict><key>CFBundleName</key><string>%s</string><key>CFBundleExecutable</key><string>diario</string><key>CFBundleIconFile</key><string>diario</string>'
                    '<key>CFBundleIdentifier</key><string>com.scifail.diario</string><key>CFBundlePackageType</key><string>APPL</string>'
                    '<key>CFBundleVersion</key><string>1</string><key>LSUIElement</key><true/></dict></plist>\n' % name)
        launcher = os.path.join(macos, "diario")
        log = os.path.join(APP_DIR, "diario.log")
        with open(launcher, "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\n"
                    "# Avvia il Diario del Ricercatore (creato dal Diario stesso)\n"
                    'export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:$PATH"\n'
                    'SCRIPT="%s"\nLOG="%s"\nPY="%s"\n'
                    '[ -x "$PY" ] || PY="$(command -v python3)"\n'
                    'if [ ! -f "$SCRIPT" ] || [ -z "$PY" ]; then\n'
                    "  osascript -e 'display dialog \"Diario non trovato. Apri di nuovo Avvia Diario dalla cartella scaricata: l icona verra ricreata.\" buttons {\"OK\"} with title \"Diario del Ricercatore\"'\n"
                    "  exit 1\nfi\n"
                    'cd "$HOME"\n'
                    'if ! "$PY" "$SCRIPT" >>"$LOG" 2>&1; then\n'
                    "  osascript -e 'display dialog \"Il Diario non si e avviato. Il motivo e scritto nel file diario.log dentro la cartella DiarioRicercatore.\" buttons {\"OK\"} with title \"Diario del Ricercatore\"'\n"
                    "  exit 1\nfi\n" % (script, log, sys.executable))
        os.chmod(launcher, 0o755)
        try:  # fa rileggere l'icona al Finder
            os.utime(app, None)
            subprocess.run(["touch", app], capture_output=True)
        except OSError:
            pass
        return app
    if IS_WIN:
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        exe = pyw if os.path.exists(pyw) else sys.executable
        os.makedirs(APP_DIR, exist_ok=True)
        ico = os.path.join(APP_DIR, "diario.ico")
        with open(ico, "wb") as f:
            f.write(logo_ico())
        ps = ("$d=[Environment]::GetFolderPath('Desktop'); $p=Join-Path $d '%s.lnk'; $s=(New-Object -ComObject WScript.Shell).CreateShortcut($p); "
              "$s.TargetPath='%s'; $s.Arguments='\"%s\"'; $s.WorkingDirectory='%s'; $s.IconLocation='%s'; $s.Description='Diario del Ricercatore'; $s.Save(); Write-Output $p"
              % (name, exe.replace("'", "''"), script.replace("'", "''"), os.path.dirname(script).replace("'", "''"), ico.replace("'", "''")))
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=40)
        out = (r.stdout or "").strip().splitlines()
        if r.returncode != 0 or not out:
            raise RuntimeError("Non riesco a creare il collegamento: " + (r.stderr or "").strip()[:200])
        return out[-1]
    raise RuntimeError("L'icona si puo' creare solo su Mac e Windows.")


def api_shortcut(d):
    p = make_shortcut()
    cfg = load_cfg()
    cfg["shortcut_v3"] = True
    save_cfg(cfg)
    return {"path": p}


UPDATE_URL = "https://raw.githubusercontent.com/Robinhud00/diario-ricercatore/main/diario_web.py"


def _download_update():
    """Scarica l'ultima versione da GitHub. Ritorna (bytes, uguale_a_quella_installata)."""
    import hashlib
    if getattr(sys, "frozen", False):
        raise RuntimeError("Questa e' l'app pronta: per aggiornarla scarica la nuova versione dalla pagina Releases di GitHub.")
    tmp = tempfile.mkdtemp(prefix="diario-upd-")
    try:
        out = os.path.join(tmp, "diario_web.py")
        try:
            r = subprocess.run(["curl", "-fsSL", "--max-time", "40", "-o", out, UPDATE_URL], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("Non riesco a contattare GitHub: controlla la connessione a internet.")
        if r.returncode != 0 or not os.path.exists(out):
            raise RuntimeError("Non riesco a scaricare l'aggiornamento da GitHub: controlla la connessione a internet.")
        with open(out, "rb") as f:
            new = f.read()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    with open(os.path.abspath(__file__), "rb") as f:
        cur = f.read()
    norm = lambda b: b.replace(b"\r\n", b"\n")
    return new, hashlib.sha256(norm(new)).digest() == hashlib.sha256(norm(cur)).digest()


def api_update_check(d):
    new, same = _download_update()
    return {"available": not same}


def api_update_apply(d):
    new, same = _download_update()
    if same:
        return {"updated": False}
    try:
        src = new.decode("utf-8")
        compile(src, "diario_web.py", "exec")
    except (UnicodeDecodeError, SyntaxError, ValueError):
        raise RuntimeError("Il file scaricato non e' valido: aggiornamento annullato, il Diario resta com'e'.")
    if "def main()" not in src or "Diario del Ricercatore" not in src or len(new) < 50000:
        raise RuntimeError("Il file scaricato non sembra il Diario: aggiornamento annullato.")
    script = os.path.abspath(__file__)
    bdir = os.path.join(APP_DIR, "versioni_precedenti")
    os.makedirs(bdir, exist_ok=True)
    shutil.copy2(script, os.path.join(bdir, "diario_web-%s.py" % datetime.datetime.now().strftime("%Y%m%d-%H%M%S")))
    tmp = script + ".nuovo"
    try:
        with open(tmp, "wb") as f:
            f.write(new)
        os.replace(tmp, script)
    except OSError:
        raise RuntimeError("Non riesco a scrivere nella cartella del Diario: controlla i permessi.")

    def _restart():
        kw = {"creationflags": 0x00000008 | 0x00000200 | 0x08000000} if IS_WIN else {"start_new_session": True}
        # il nuovo programma si accorge della versione vecchia ancora accesa, la chiude e parte lui
        subprocess.Popen([sys.executable, script], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
    threading.Timer(0.5, _restart).start()
    return {"updated": True}


def api_ping(d):
    return {"app": "diario-ricercatore"}


def _finish_and_exit():
    try:
        docs_sync_all()
        if sync_base():
            sync_to_drive()
    except Exception:
        pass
    try:
        os.remove(RUN_FILE)
    except OSError:
        pass
    srv = _server["srv"]
    if srv is not None:
        srv.shutdown()
    else:
        os._exit(0)


def api_quit(d):
    threading.Timer(0.3, _finish_and_exit).start()
    return {"ok": True}


READONLY_ROUTES = {"/api/synth_save", "/api/mol_svgs", "/api/rdkit_status", "/api/rdkit_install", "/api/synth_plan", "/api/synth_pptx", "/api/synth_scheme", "/api/chem_detect", "/api/chem_identify", "/api/chem_image", "/api/multi_info", "/api/sync_ver", "/api/lab_thread", "/api/lab_send", "/api/msg_thread", "/api/msg_status", "/api/lab_get", "/api/lab_add", "/api/lab_remove", "/api/lab_exp", "/api/lab_seen", "/api/lab_open", "/api/pick_folder", "/api/update_check", "/api/update_apply", "/api/ui_lang", "/api/shortcut", "/api/projects", "/api/ping", "/api/quit", "/api/get", "/api/list", "/api/tree", "/api/key_status", "/api/ds_list", "/api/ai", "/api/clip_paste_probe"}


def docs_kick():
    _docs_event.set()


def group_parts(con, gid):
    """Nomi dei gruppi dalla radice fino a gid (gruppo, sottogruppo, ...)."""
    parts, seen = [], set()
    while gid is not None and gid not in seen:
        seen.add(gid)
        r = con.execute("SELECT name,parent_id FROM exp_groups WHERE id=?", (gid,)).fetchone()
        if not r:
            break
        parts.append(safe_name(r["name"])[:50] or "gruppo")
        gid = r["parent_id"]
    return list(reversed(parts))


def exp_folder_name(row):
    return "%s (n.%d)" % (safe_name(row["name"])[:60], row["id"])


def exp_target_dir(con, row):
    parts = group_parts(con, row["group_id"]) if row["group_id"] is not None else []
    if not parts:
        parts = ["Senza gruppo"]
    return os.path.join(DOC_DIR, *parts, exp_folder_name(row))


def _inside(path, base):
    a, b = os.path.realpath(path), os.path.realpath(base)
    return a != b and a.startswith(b + os.sep)


def _prune_empty(path):
    """Toglie le cartelle vuote risalendo fino a Documenti (esclusa)."""
    while path and _inside(path, DOC_DIR):
        try:
            os.rmdir(path)
        except OSError:
            break
        path = os.path.dirname(path)


def _doc_mtime_needed(con, row, atts, dsets):
    try:
        upd = datetime.datetime.fromisoformat(s(row["updated"])).timestamp()
    except ValueError:
        upd = time.time()
    for a in atts:
        try:
            upd = max(upd, os.path.getmtime(a["path"]))
        except OSError:
            pass
    for ds in dsets:
        try:
            upd = max(upd, datetime.datetime.fromisoformat(s(ds["updated"])).timestamp())
        except ValueError:
            pass
    return upd


def export_exp(exp_id, force=False):
    """Scrive (o aggiorna) il Word dell'esperimento e copia gli allegati nella sua cartella. Ritorna il percorso del Word."""
    with _docs_lock:
        con = db()
        try:
            row = con.execute("SELECT * FROM experiments WHERE id=?", (int(exp_id),)).fetchone()
            if not row:
                return None
            atts = [dict(a) for a in con.execute("SELECT filename,path FROM attachments WHERE exp_id=? ORDER BY id", (row["id"],)).fetchall()]
            dsets = ds_for(con, row["id"])
            target = exp_target_dir(con, row)
            old = con.execute("SELECT dir FROM doc_index WHERE exp_id=?", (row["id"],)).fetchone()
            moved = False
            if old and old["dir"] and os.path.normpath(old["dir"]) != os.path.normpath(target) and os.path.isdir(old["dir"]) and _inside(old["dir"], DOC_DIR):
                if not os.path.exists(target):
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    shutil.move(old["dir"], target)
                    moved = True
                _prune_empty(os.path.dirname(old["dir"]))
            os.makedirs(target, exist_ok=True)
            en_native = (row["lang"] or "") == "en"
            docx = os.path.join(target, exp_folder_name(row) + ".docx")
            tr = con.execute("SELECT * FROM translations WHERE exp_id=?", (row["id"],)).fetchone() if not en_native else None
            docx_en = os.path.join(target, exp_folder_name(row) + " - English version.docx") if tr else None
            keep_docs = {docx, docx_en}
            # Word con un altro nome (esperimento rinominato): via il vecchio
            for fn in os.listdir(target):
                if fn.lower().endswith(".docx") and re.search(r"\(n\.\d+\)( - English version)?\.docx$", fn) and os.path.join(target, fn) not in keep_docs:
                    try:
                        os.remove(os.path.join(target, fn))
                    except OSError:
                        pass
            need = force or moved or not os.path.exists(docx) or os.path.getmtime(docx) < _doc_mtime_needed(con, row, atts, dsets)
            if need:
                tmp = docx + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(make_docx(dict(row), atts, dsets, lang="en" if en_native else "it"))
                os.replace(tmp, docx)
            if tr:
                rtr = dict(row)
                rtr.update({k: tr[k] for k in ("name", "obiettivo", "procedura", "risultati", "note")})
                rtr["updated"] = tr["updated"]
                need_en = force or moved or not os.path.exists(docx_en) or os.path.getmtime(docx_en) < _doc_mtime_needed(con, rtr, atts, dsets)
                if need_en:
                    tmp = docx_en + ".tmp"
                    with open(tmp, "wb") as f:
                        f.write(make_docx(rtr, atts, dsets, lang="en"))
                    os.replace(tmp, docx_en)
            # allegati accanto al documento
            adir = os.path.join(target, "Allegati")
            keep = set()
            for a in atts:
                if os.path.isfile(a["path"]):
                    keep.add(a["filename"])
                    _copy_if_changed(a["path"], os.path.join(adir, a["filename"]))
            if os.path.isdir(adir):
                for fn in os.listdir(adir):
                    if fn not in keep:
                        try:
                            os.remove(os.path.join(adir, fn))
                        except OSError:
                            pass
                if not os.listdir(adir):
                    os.rmdir(adir)
            con.execute("INSERT OR REPLACE INTO doc_index(exp_id,dir) VALUES(?,?)", (row["id"], target))
            con.commit()
            return docx
        finally:
            con.close()


def api_translate(d):
    """Traduce titolo e sezioni in inglese e crea un secondo Word «… - English version.docx»."""
    exp_id = int(d["id"])
    engine = s(d.get("engine") or "claude")
    fn = {"claude": ask_claude, "gemini": ask_gemini}.get(engine)
    if not fn:
        raise RuntimeError("Motore AI sconosciuto.")
    con = db()
    row = con.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone()
    con.close()
    if not row:
        raise RuntimeError("Esperimento non trovato.")
    if (row["lang"] or "") == "en":
        raise RuntimeError("Questa voce e' gia' scritta in inglese: non serve tradurla.")
    keys = ("name", "obiettivo", "procedura", "risultati", "note")
    src = {k: s(row[k]) for k in keys if s(row[k]).strip()}
    if not src:
        raise RuntimeError("Scrivi prima qualcosa da tradurre.")
    system = (base_rules() + " Translate the values of the JSON object into scientific English "
              "(experimental-section style: past tense, impersonal). Keep the keys unchanged, keep numbers, units, "
              "chemical names, abbreviations and line breaks. Reply ONLY with a valid JSON object, no markdown.")
    raw = fn(system, json.dumps(src, ensure_ascii=False))
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        out = json.loads(m.group(0)) if m else {}
    except ValueError:
        out = {}
    if not isinstance(out, dict) or not out:
        raise RuntimeError("La traduzione non e' arrivata in un formato leggibile: riprova.")
    con = db()
    con.execute("INSERT OR REPLACE INTO translations(exp_id,name,obiettivo,procedura,risultati,note,updated) VALUES(?,?,?,?,?,?,?)",
                (exp_id, *[s(out.get(k)) if k in src else "" for k in keys], now()))
    con.commit()
    con.close()
    path = export_exp(exp_id, force=True)
    en = [f for f in os.listdir(os.path.dirname(path)) if f.endswith("English version.docx")]
    full = os.path.join(os.path.dirname(path), en[0]) if en else path
    try:
        open_path(full)
    except OSError:
        pass
    return {"file": os.path.basename(full), "folder": os.path.relpath(os.path.dirname(full), APP_DIR)}


def api_merge(d):
    """Unisce tutti gli esperimenti di un gruppo (con i sottogruppi) o di un progetto in un unico Word."""
    english = bool(d.get("english"))
    con = db()
    if d.get("group_id") is not None:
        gid = int(d["group_id"])
        g = con.execute("SELECT name FROM exp_groups WHERE id=?", (gid,)).fetchone()
        if not g:
            con.close()
            raise RuntimeError("Gruppo non trovato.")
        ids = [gid] + sorted(group_descendants(con, gid))
        rows = con.execute("SELECT * FROM experiments WHERE group_id IN (%s)" % ",".join("?" * len(ids)), ids).fetchall()
        base_depth = len(group_parts(con, gid)) - 1
        title = " / ".join(group_parts(con, gid))
        label = title
    else:
        proj = s(d.get("project")).strip()
        if not proj:
            con.close()
            raise RuntimeError("Scegli un gruppo o un progetto.")
        rows = con.execute("SELECT * FROM experiments WHERE project=?", (proj,)).fetchall()
        base_depth = 0
        title = label = proj
    if not rows:
        con.close()
        raise RuntimeError("Non ci sono esperimenti da unire.")

    def dkey(r):
        m = re.match(r"^\s*(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})", s(r["date"]))
        if m:
            y = int(m.group(3)); y += 2000 if y < 100 else 0
            return (y, int(m.group(2)), int(m.group(1)), r["id"])
        return (9999, 0, 0, r["id"])
    rows = sorted(rows, key=dkey)
    entries, missing = [], []
    for r in rows:
        exp = dict(r)
        parts = group_parts(con, r["group_id"]) if r["group_id"] is not None else []
        exp["_group"] = " / ".join(parts[base_depth:]) if d.get("group_id") is not None else " / ".join(parts)
        if english and (r["lang"] or "") != "en":
            tr = con.execute("SELECT * FROM translations WHERE exp_id=?", (r["id"],)).fetchone()
            if tr:
                exp.update({k: tr[k] for k in ("name", "obiettivo", "procedura", "risultati", "note")})
            else:
                missing.append(s(r["name"]))
        atts = [dict(a) for a in con.execute("SELECT filename,path FROM attachments WHERE exp_id=? ORDER BY id", (r["id"],)).fetchall()]
        entries.append((exp, atts, ds_for(con, r["id"])))
    con.close()
    out_dir = os.path.join(DOC_DIR, "_Riepiloghi")
    os.makedirs(out_dir, exist_ok=True)
    name = safe_name(label)[:80] + (" - complete project (English).docx" if english else " - progetto completo.docx")
    path = os.path.join(out_dir, name)
    with open(path, "wb") as f:
        f.write(make_docx({}, [], None, lang="en" if english else "it", merged=entries, merged_title=title))
    drive = False
    if sync_base():
        try:
            mirror_docs_to_drive(drive_root())
            drive = True
        except OSError:
            pass
    try:
        open_path(path)
    except OSError:
        pass
    return {"file": name, "folder": os.path.relpath(out_dir, APP_DIR), "n": len(entries), "senza_traduzione": missing, "drive": drive}


def api_projects(d):
    con = db()
    r = [x["project"] for x in con.execute("SELECT project, COUNT(*) c FROM experiments WHERE TRIM(IFNULL(project,''))<>'' GROUP BY project ORDER BY project")]
    con.close()
    return {"projects": r}


def docs_sync_all(force=False):
    """Allinea la cartella Documenti al database: crea/aggiorna/sposta i Word e gli allegati."""
    with _docs_lock:
        con = db()
        ids = [r["id"] for r in con.execute("SELECT id FROM experiments ORDER BY id").fetchall()]
        gone = [(r["exp_id"], r["dir"]) for r in con.execute("SELECT exp_id,dir FROM doc_index").fetchall() if r["exp_id"] not in set(ids)]
        con.close()
        n = 0
        for i in ids:
            try:
                before = None
                p = export_exp(i, force=force)
                n += 1 if p else 0
            except OSError:
                continue
        # esperimenti eliminati: la cartella va in «_Eliminati», non si cancella
        if gone:
            con = db()
            for eid, d in gone:
                if d and os.path.isdir(d) and _inside(d, DOC_DIR):
                    dest = os.path.join(DOC_DIR, "_Eliminati", os.path.basename(d))
                    try:
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        if os.path.exists(dest):
                            dest += "_" + str(int(time.time()))
                        shutil.move(d, dest)
                        _prune_empty(os.path.dirname(d))
                    except OSError:
                        pass
                con.execute("DELETE FROM doc_index WHERE exp_id=?", (eid,))
            con.commit()
            con.close()
        _docs_state["last"] = time.time()
        return n


def docs_loop():
    while True:
        _docs_event.wait(30)
        triggered = _docs_event.is_set()
        _docs_event.clear()
        if triggered:
            time.sleep(2)  # raggruppa piu' salvataggi ravvicinati
            _docs_event.clear()
        try:
            docs_sync_all()
        except Exception:
            pass


def docs_migrate_legacy():
    """Sposta i vecchi Word «piatti» (esportazioni/ e Drive/Esperimenti) in cartelle di archivio: non cancella nulla."""
    moved = {"locali": 0, "drive": 0}
    pat = re.compile(r"\(n\.\d+\)\.docx$", re.I)
    if os.path.isdir(EXPORT_DIR):
        dest = os.path.join(EXPORT_DIR, "_gia_riordinati")
        for fn in os.listdir(EXPORT_DIR):
            p = os.path.join(EXPORT_DIR, fn)
            if os.path.isfile(p) and pat.search(fn):
                os.makedirs(dest, exist_ok=True)
                try:
                    shutil.move(p, os.path.join(dest, fn))
                    moved["locali"] += 1
                except OSError:
                    pass
    base = sync_base()
    if base:
        myroot = drive_root()
        old = os.path.join(myroot, "Esperimenti")
        if os.path.isdir(old):
            dest = os.path.join(myroot, "Esperimenti_vecchi")
            for fn in os.listdir(old):
                p = os.path.join(old, fn)
                if os.path.isfile(p) and pat.search(fn):
                    os.makedirs(dest, exist_ok=True)
                    try:
                        shutil.move(p, os.path.join(dest, fn))
                        moved["drive"] += 1
                    except OSError:
                        pass
    return moved


def api_docs_reorganize(d):
    n = docs_sync_all(force=True)
    mv = docs_migrate_legacy()
    cfg = load_cfg()
    cfg["docs_v2"] = True
    save_cfg(cfg)
    synced = False
    if sync_base():
        try:
            sync_to_drive()
            synced = True
        except Exception:
            synced = False
    return {"esperimenti": n, "spostati_locali": mv["locali"], "spostati_drive": mv["drive"], "drive": synced, "cartella": DOC_DIR}


def api_docs_open(d):
    os.makedirs(DOC_DIR, exist_ok=True)
    docs_sync_all()
    if d.get("id"):
        p = export_exp(int(d["id"]))
        if p:
            reveal_path(p)
            return {"cartella": os.path.dirname(p)}
    open_path(DOC_DIR)
    return {"cartella": DOC_DIR}


def mirror_docs_to_drive(root):
    """Copia l'albero Documenti nella cartella Drive; toglie dal Drive solo i file che aveva copiato lui e che non esistono piu'."""
    dst_root = os.path.join(root, "Documenti")
    manifest_path = os.path.join(dst_root, ".diario_manifest.json")
    try:
        with open(manifest_path, encoding="utf-8") as f:
            old = set(json.load(f))
    except (OSError, ValueError):
        old = set()
    cur, n = set(), 0
    for r, _dirs, files in os.walk(DOC_DIR):
        for fn in files:
            if fn.endswith(".tmp"):
                continue
            sp = os.path.join(r, fn)
            rel = os.path.relpath(sp, DOC_DIR)
            cur.add(rel.replace(os.sep, "/"))
            if _copy_if_changed(sp, os.path.join(dst_root, rel)):
                n += 1
    for rel in old - cur:
        p = os.path.join(dst_root, *rel.split("/"))
        try:
            os.remove(p)
            _prune_dirs_up(os.path.dirname(p), dst_root)
        except OSError:
            pass
    os.makedirs(dst_root, exist_ok=True)
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(sorted(cur), f)
    return n


def _prune_dirs_up(path, stop):
    while path and os.path.realpath(path) != os.path.realpath(stop) and os.path.realpath(path).startswith(os.path.realpath(stop) + os.sep):
        try:
            os.rmdir(path)
        except OSError:
            break
        path = os.path.dirname(path)


# ---------------- La MIA cartella in Google Drive (una per ogni Diario, mai quella di un altro) ----------------
# Ogni Diario scrive in una cartella con il proprio nome («Diario del Ricercatore - Nome») e ci mette un file
# «proprietario»: nessun Diario scrive mai in una cartella che porta il segno di un altro. Cosi' la cartella condivisa
# di uno studente non puo' piu' essere sovrascritta dal Diario del supervisore.
OWNER_MARK = ".diario_proprietario.json"
_root_cache = {"t": 0.0, "base": None, "root": None}
_root_lock = threading.RLock()


def _mark_read(folder):
    try:
        with open(os.path.join(folder, OWNER_MARK), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}          # c'e' ma non si legge: per prudenza NON la considero mia


def _mark_write(folder):
    with open(os.path.join(folder, OWNER_MARK), "w", encoding="utf-8") as f:
        json.dump({"install_id": install_id(), "diary_id": diary_id(), "owner": owner_name(), "created": now()}, f, ensure_ascii=False)


def _is_my_root(folder):
    mk = _mark_read(folder)
    return bool(mk) and (mk.get("diary_id") or mk.get("install_id")) == diary_id()


def _is_member_root(folder):
    """True se questa cartella e' quella di uno studente che seguo nel Laboratorio."""
    try:
        rp = os.path.realpath(folder)
        for m in lab_cfg()["members"]:
            p = os.path.expanduser(s(m.get("path")).strip())
            for cand in (p, os.path.join(p, DRIVE_SUBDIR)):
                if os.path.realpath(cand) == rp:
                    return True
    except Exception:
        pass
    return False


def _legacy_is_mine(legacy):
    """La vecchia cartella «Diario del Ricercatore» (senza segno) e' stata scritta da QUESTO Diario?"""
    if _is_member_root(legacy):
        return False
    try:
        items = [x for x in os.listdir(legacy) if not x.startswith(".")]
    except OSError:
        return False
    if not items:
        return True
    con = db()
    mine = {r["id"]: safe_name(r["name"])[:60] for r in con.execute("SELECT id,name FROM experiments").fetchall()}
    con.close()
    # 1) l'elenco dei file che il Diario aveva copiato li' deve corrispondere ai miei documenti
    try:
        with open(os.path.join(legacy, "Documenti", ".diario_manifest.json"), encoding="utf-8") as f:
            man = [x for x in json.load(f) if isinstance(x, str)]
    except (OSError, ValueError):
        man = None
    if man:
        return all(os.path.exists(os.path.join(DOC_DIR, *rel.split("/"))) for rel in man)
    # 2) stato.json: stesso nome e solo esperimenti che ho anch'io
    try:
        with open(os.path.join(legacy, "stato.json"), encoding="utf-8") as f:
            st = json.load(f)
        ids = [e.get("id") for e in st.get("experiments", [])]
        return s(st.get("owner")) == owner_name() and all(i in mine for i in ids)
    except (OSError, ValueError, AttributeError):
        pass
    # 3) versioni vecchie: i Word «Nome (n.ID).docx» devono essere dei miei esperimenti
    found = False
    for sub in ("Esperimenti", "Esperimenti_vecchi"):
        d = os.path.join(legacy, sub)
        if os.path.isdir(d):
            for fn in os.listdir(d):
                m = re.search(r"^(.*) \(n\.(\d+)\)\.docx$", fn)
                if m:
                    found = True
                    if int(m.group(2)) not in mine:
                        return False
    return found


def drive_root(create=True):
    """Percorso della MIA cartella dentro Google Drive (la crea se serve). None se Drive non e' impostato."""
    base = sync_base()
    if not base:
        return None
    with _root_lock:
        c = _root_cache
        if c["base"] == base and c["root"] and time.time() - c["t"] < 20 and os.path.isdir(c["root"]):
            return c["root"]

        def done(p):
            cfg = load_cfg()
            if cfg.get("drive_folder") != os.path.basename(p):
                cfg["drive_folder"] = os.path.basename(p)
                save_cfg(cfg)
            c.update({"t": time.time(), "base": base, "root": p})
            return p
        name = s(load_cfg().get("drive_folder"))
        if name and os.path.isdir(os.path.join(base, name)) and _is_my_root(os.path.join(base, name)):
            return done(os.path.join(base, name))
        try:
            for fn in sorted(os.listdir(base)):
                p = os.path.join(base, fn)
                if fn.startswith(DRIVE_SUBDIR) and os.path.isdir(p) and _is_my_root(p):
                    return done(p)
        except OSError:
            return None
        if not create:
            return None
        wanted = "%s - %s" % (DRIVE_SUBDIR, safe_name(owner_name())[:40] or diary_id())
        legacy, target = os.path.join(base, DRIVE_SUBDIR), os.path.join(base, wanted)
        if os.path.isdir(legacy) and _mark_read(legacy) is None and _legacy_is_mine(legacy):
            # era gia' la mia (versioni precedenti): la rinomino sul posto, cosi' chi l'ha condivisa continua a vederla
            if os.path.exists(target):
                target = legacy
            else:
                try:
                    os.rename(legacy, target)
                except OSError:
                    target = legacy
        else:
            if os.path.isdir(target) and not _is_my_root(target):
                try:
                    empty = not os.listdir(target)
                except OSError:
                    empty = False
                if not (empty and _mark_read(target) is None):
                    target = "%s (%s)" % (target, install_id()[:4])
            os.makedirs(target, exist_ok=True)
        _mark_write(target)
        return done(target)


# ---------------- Laboratorio (supervisore e studenti, tramite le cartelle Drive condivise) ----------------
LAB_COLORS = ["#7C3AED", "#2563EB", "#059669", "#D97706", "#DC2626", "#DB2777", "#0891B2", "#4F46E5", "#65A30D", "#9333EA"]
_lab_notified = {}
_lab_lock = threading.Lock()


def owner_name():
    n = s(load_cfg().get("owner_name")).strip()
    if n:
        return n
    try:
        import getpass
        return getpass.getuser()
    except Exception:
        return ""


def write_lab_state(root):
    """Scrive in Drive «stato.json»: l'elenco degli esperimenti con il testo, che il Diario del supervisore legge."""
    with _docs_lock:
        con = db()
        exps = []
        for r in con.execute("SELECT * FROM experiments ORDER BY id").fetchall():
            di = con.execute("SELECT dir FROM doc_index WHERE exp_id=?", (r["id"],)).fetchone()
            docx = ""
            if di and di["dir"] and _inside(di["dir"], DOC_DIR):
                docx = os.path.join(os.path.relpath(di["dir"], DOC_DIR), exp_folder_name(r) + ".docx").replace(os.sep, "/")
            exps.append({
                "id": r["id"], "name": s(r["name"]), "date": s(r["date"]), "project": s(r["project"]), "updated": s(r["updated"]),
                "group": group_parts(con, r["group_id"]) if r["group_id"] is not None else [],
                "docx": docx, "lang": s(r["lang"]),
                "n_att": con.execute("SELECT COUNT(*) FROM attachments WHERE exp_id=?", (r["id"],)).fetchone()[0],
                "n_data": con.execute("SELECT COUNT(*) FROM datasets WHERE exp_id=?", (r["id"],)).fetchone()[0],
                "sections": {k: s(r[k]) for k in ("obiettivo", "procedura", "risultati", "note")},
            })
        con.close()
    data = {"format": 1, "owner": owner_name(), "updated": now(), "app_version": APP_VERSION, "sector": primary_sector(),
            "titles": dict(sec_titles()), "experiments": exps}
    tmp = os.path.join(root, "stato.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(root, "stato.json"))


def lab_cfg():
    lab = load_cfg().get("lab")
    if not isinstance(lab, dict):
        lab = {}
    lab.setdefault("members", [])
    lab.setdefault("seen", {})
    return lab


def lab_save(lab):
    cfg = load_cfg()
    cfg["lab"] = lab
    save_cfg(cfg)


def lab_root(path):
    """Accetta sia la cartella «Diario del Ricercatore» dello studente sia quella che la contiene."""
    p = os.path.expanduser(s(path).strip())
    if not p or not os.path.isdir(p):
        return None
    if os.path.isfile(os.path.join(p, "stato.json")):
        return None if _is_my_root(p) else p
    # la cartella che la contiene: va bene solo se dentro c'e' UNA cartella di un altro Diario
    found = []
    try:
        for fn in sorted(os.listdir(p)):
            c = os.path.join(p, fn)
            if fn.startswith(DRIVE_SUBDIR) and os.path.isdir(c) and os.path.isfile(os.path.join(c, "stato.json")) and not _is_my_root(c):
                found.append(c)
    except OSError:
        return None
    return found[0] if len(found) == 1 else None


_shared_err = {}


def read_shared_json(path, tries=4):
    """Legge un file JSON da una cartella di Google Drive. Riprova qualche volta: i file «solo online» vengono
    scaricati al momento e la prima lettura puo' fallire o arrivare vuota. In caso di errore lo ricorda in _shared_err."""
    last = ""
    for n in range(tries):
        try:
            with open(path, "rb") as f:
                raw = f.read()
            if not raw.strip():
                last = "EMPTY"
            else:
                data = json.loads(raw.decode("utf-8-sig"))
                _shared_err.pop(path, None)
                return data
        except PermissionError as ex:
            last = "PERM: %s" % ex
            break
        except OSError as ex:
            last = "OS: [%s] %s" % (getattr(ex, "errno", "?"), ex.strerror or ex)
        except ValueError as ex:
            last = "JSON: %s" % ex
        if n < tries - 1:
            if n == 0 and IS_MAC and not last.startswith("JSON"):
                try:   # chiede a macOS di scaricare il file «solo online» di Google Drive
                    subprocess.run(["fileproviderctl", "materialize", path], capture_output=True, timeout=20)
                except Exception:
                    pass
            time.sleep(0.4)
    _shared_err[path] = last
    return None


def shared_err_text(path):
    e = _shared_err.get(path, "")
    if e.startswith("PERM"):
        if IS_MAC:
            return ("Il Mac non permette al Diario di leggere la cartella di Google Drive. Apri Impostazioni di Sistema → Privacy e sicurezza → "
                    "File e cartelle (oppure «Accesso completo al disco») e attiva Google Drive per Terminale / Python; poi chiudi e riapri il Diario. [%s]" % e)
        return "Il computer non permette al Diario di leggere la cartella di Google Drive: controlla i permessi della cartella. [%s]" % e
    if e == "EMPTY" or e.startswith("OS"):
        return ("Il file dello studente non e' ancora stato scaricato da Google Drive su questo computer. Apri la cartella condivisa dal computer "
                "(Finder / Esplora file), fai tasto destro → «Disponibile offline», aspetta la spunta verde e riprova. [%s]" % e)
    if e.startswith("JSON"):
        return "Il file stato.json dello studente e' arrivato incompleto: riprova tra un minuto. [%s]" % e
    return "Il file stato.json non si legge: riprova tra poco."


def lab_read(member):
    root = lab_root(member.get("path"))
    if not root:
        return None, None
    st = read_shared_json(os.path.join(root, "stato.json"))
    return (st if isinstance(st, dict) else None), root


def lab_member_view(member, seen):
    st, root = lab_read(member)
    out = {"id": member["id"], "name": member.get("name", ""), "color": member.get("color", LAB_COLORS[0]), "path": member.get("path", ""),
           "ok": bool(st), "owner": "", "updated": "", "experiments": [], "news": 0}
    if not st:
        out["error"] = "Cartella non trovata o non ancora sincronizzata (manca stato.json)." if not root else shared_err_text(os.path.join(root, "stato.json"))
        return out
    sm = seen.get(member["id"], {})
    out["owner"], out["updated"] = s(st.get("owner")), s(st.get("updated"))
    for e in st.get("experiments", []):
        prev = sm.get(str(e.get("id")))
        state = "new" if prev is None else ("changed" if prev != e.get("updated") else "seen")
        if state != "seen":
            out["news"] += 1
        out["experiments"].append({"id": e.get("id"), "name": e.get("name"), "date": e.get("date"), "project": e.get("project"),
                                   "updated": e.get("updated"), "group": e.get("group") or [], "state": state,
                                   "n_att": e.get("n_att", 0), "n_data": e.get("n_data", 0), "has_doc": bool(e.get("docx"))})
    out["msgs"], out["msg_by_exp"], out["last_msg"] = 0, {}, ""
    try:
        msgs, _r = lab_messages(member, lab_cfg())
        for x in msgs:
            if x.get("unread"):
                out["msgs"] += 1
                k = "g" if x.get("exp") is None else str(x["exp"])
                out["msg_by_exp"][k] = out["msg_by_exp"].get(k, 0) + 1
                out["last_msg"] = x["text"][:120]
    except Exception:
        pass
    return out


def api_lab_get(d):
    lab = lab_cfg()
    mine = drive_root(create=False) if sync_base() else None
    return {"owner_name": owner_name(), "sync": bool(sync_base()), "my_folder": os.path.basename(mine) if mine else "",
            "members": [lab_member_view(m, lab["seen"]) for m in lab["members"]]}


def api_lab_name(d):
    cfg = load_cfg()
    cfg["owner_name"] = s(d.get("name")).strip()[:60]
    save_cfg(cfg)
    return {}


def api_lab_add(d):
    name, path = s(d.get("name")).strip()[:60], s(d.get("path")).strip()
    if not name:
        raise RuntimeError("Scrivi il nome dello studente.")
    if not path or not os.path.isdir(os.path.expanduser(path)):
        raise RuntimeError("La cartella indicata non esiste su questo computer.")
    pp = os.path.expanduser(path)
    mine = drive_root(create=False)
    if _is_my_root(pp) or (mine and os.path.realpath(pp) == os.path.realpath(mine)):
        raise RuntimeError("Questa e' la TUA cartella del Diario, non quella dello studente. Scegli la cartella che lo studente ha condiviso con te.")
    try:
        many = [fn for fn in os.listdir(pp) if fn.startswith(DRIVE_SUBDIR) and os.path.isfile(os.path.join(pp, fn, "stato.json")) and not _is_my_root(os.path.join(pp, fn))]
    except OSError:
        many = []
    if not os.path.isfile(os.path.join(pp, "stato.json")) and not many and mine and os.path.realpath(os.path.dirname(mine)) == os.path.realpath(pp):
        raise RuntimeError("In questa cartella c'e' solo la TUA cartella del Diario. Scegli la cartella che lo studente ha condiviso con te (in Google Drive: tasto destro sulla cartella condivisa → «Aggiungi scorciatoia a Drive»).")
    if not os.path.isfile(os.path.join(pp, "stato.json")) and len(many) > 1:
        raise RuntimeError("In questa cartella ci sono i Diari di piu' persone: apri e scegli proprio la cartella dello studente (%s)." % ", ".join(many[:4]))
    lab = lab_cfg()
    for m in lab["members"]:
        a, b2 = lab_root(m.get("path")), lab_root(path)
        if a and b2 and os.path.realpath(a) == os.path.realpath(b2):
            raise RuntimeError("Questa cartella e' gia' collegata allo studente «%s»." % m.get("name", ""))
    mid = "m%d" % (max([int(m["id"][1:]) for m in lab["members"]] + [0]) + 1)
    lab["members"].append({"id": mid, "name": name, "path": path, "color": LAB_COLORS[len(lab["members"]) % len(LAB_COLORS)],
                           "key": _student_key(path) or "", "added": now()})
    lab_save(lab)
    return {"id": mid, "found": bool(lab_root(path))}


def api_lab_remove(d):
    lab = lab_cfg()
    for m in lab["members"]:
        if m["id"] == d.get("id") and m.get("key"):
            if not isinstance(lab.get("removed"), dict):
                lab["removed"] = {}
            lab["removed"][m["key"]] = now()
    lab["members"] = [m for m in lab["members"] if m["id"] != d.get("id")]
    lab["seen"].pop(s(d.get("id")), None)
    lab_save(lab)
    return {}


def _lab_find(lab, mid):
    for m in lab["members"]:
        if m["id"] == mid:
            return m
    raise RuntimeError("Studente non trovato.")


def api_lab_exp(d):
    """Testo di un esperimento dello studente (sola lettura) e lo segna come visto."""
    lab = lab_cfg()
    m = _lab_find(lab, d.get("member"))
    st, root = lab_read(m)
    if not st:
        raise RuntimeError("Non riesco a leggere i dati dello studente.")
    for e in st.get("experiments", []):
        if str(e.get("id")) == str(d.get("exp")):
            lab["seen"].setdefault(m["id"], {})[str(e.get("id"))] = e.get("updated")
            lab_save(lab)
            return {"exp": e, "titles": st.get("titles") or dict(sec_titles())}
    raise RuntimeError("Esperimento non trovato.")


def api_lab_seen(d):
    lab = lab_cfg()
    m = _lab_find(lab, d.get("member"))
    st, root = lab_read(m)
    if st:
        lab["seen"][m["id"]] = {str(e.get("id")): e.get("updated") for e in st.get("experiments", [])}
        lab_save(lab)
    return {}


def api_lab_open(d):
    lab = lab_cfg()
    m = _lab_find(lab, d.get("member"))
    st, root = lab_read(m)
    if not st:
        raise RuntimeError("Non riesco a leggere i dati dello studente.")
    if d.get("exp") is None:
        open_path(os.path.join(root, "Documenti") if os.path.isdir(os.path.join(root, "Documenti")) else root)
        return {}
    for e in st.get("experiments", []):
        if str(e.get("id")) == str(d.get("exp")) and e.get("docx"):
            p = os.path.realpath(os.path.join(root, "Documenti", *s(e["docx"]).split("/")))
            if p.startswith(os.path.realpath(root) + os.sep) and os.path.isfile(p):
                open_path(p)
                return {}
    raise RuntimeError("Il Word di questo esperimento non e' ancora arrivato nella cartella condivisa.")


def api_pick_folder(d):
    """Finestra di sistema per scegliere una cartella."""
    try:
        if IS_MAC:
            prompt = "Scegli la cartella «Diario del Ricercatore - …» del tuo Diario" if d.get("which") == "diary" else "Scegli la cartella «Diario del Ricercatore» dello studente"
            r = subprocess.run(["osascript", "-e", 'POSIX path of (choose folder with prompt "%s")' % prompt],
                               capture_output=True, text=True, timeout=300)
            return {"path": (r.stdout or "").strip()}
        if IS_WIN:
            ps = ("Add-Type -AssemblyName System.Windows.Forms; $f = New-Object System.Windows.Forms.FolderBrowserDialog; "
                  "$f.Description = '%s'; if ($f.ShowDialog() -eq 'OK') { Write-Output $f.SelectedPath }") % ("Scegli la cartella del tuo Diario" if d.get("which") == "diary" else "Scegli la cartella Diario del Ricercatore dello studente")
            r = subprocess.run(["powershell", "-STA", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=300)
            return {"path": (r.stdout or "").strip()}
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {"path": ""}


def notify(title, text):
    """Notifica di sistema (Mac e Windows); se non riesce, pazienza."""
    try:
        if IS_MAC:
            q = lambda x: s(x).replace("\\", " ").replace('"', "'")
            subprocess.run(["osascript", "-e", 'display notification "%s" with title "%s"' % (q(text), q(title))], capture_output=True, timeout=15)
        elif IS_WIN:
            q = lambda x: s(x).replace("'", "''")
            ps = ("Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing; $n = New-Object System.Windows.Forms.NotifyIcon; "
                  "$n.Icon = [System.Drawing.SystemIcons]::Information; $n.Visible = $true; "
                  "$n.ShowBalloonTip(8000, '%s', '%s', 'Info'); Start-Sleep -Seconds 9; $n.Dispose()" % (q(title), q(text)))
            subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps], creationflags=0x08000000)
    except Exception:
        pass


def lab_scan(first=False):
    """Controlla le cartelle degli studenti: ritorna le novita' non ancora notificate."""
    lab = lab_cfg()
    news = []
    with _lab_lock:
        for m in lab["members"]:
            st, root = lab_read(m)
            if not st:
                continue
            known = _lab_notified.setdefault(m["id"], None)
            cur = {str(e.get("id")): e.get("updated") for e in st.get("experiments", [])}
            if known is not None:
                for e in st.get("experiments", []):
                    k = str(e.get("id"))
                    if known.get(k) != e.get("updated"):
                        news.append((m.get("name", ""), s(e.get("name")), k not in known))
            _lab_notified[m["id"]] = cur
    return news


def lab_loop():
    lab_scan(first=True)
    msg_scan()
    while True:
        time.sleep(60)
        try:
            news = lab_scan()
            en = load_cfg().get("ui_lang") == "en"
            for who, text in msg_scan()[:3]:
                notify(("💬 %s" % who), text[:180])
            if not news:
                continue
            if len(news) == 1:
                who, what, is_new = news[0]
                msg = ("%s added «%s»" if is_new else "%s updated «%s»") % (who, what) if en else ("%s ha aggiunto «%s»" if is_new else "%s ha aggiornato «%s»") % (who, what)
            else:
                names = ", ".join(sorted({n[0] for n in news}))
                msg = ("%d updates from %s" % (len(news), names)) if en else ("%d novità da %s" % (len(news), names))
            notify("Researcher's Diary · Lab" if en else "Diario del Ricercatore · Laboratorio", msg)
        except Exception:
            pass


# ---------------- Messaggi studente <-> supervisore (file nella cartella Drive condivisa) ----------------
# Ognuno scrive SOLO il proprio file dentro «Messaggi/», cosi' Drive non crea mai conflitti:
#   Messaggi/studente.json            scritto dal Diario dello studente
#   Messaggi/supervisore-<id>.json    scritto dal Diario di ogni supervisore
_msg_notified = {"student": None, "sup": {}}


def msg_now():
    return datetime.datetime.now().isoformat(timespec="milliseconds")


def install_id():
    cfg = load_cfg()
    if not cfg.get("install_id"):
        cfg["install_id"] = secrets.token_hex(4)
        save_cfg(cfg)
    return cfg["install_id"]


def msg_dir(root):
    return os.path.join(root, "Messaggi")


def _msg_read_file(path):
    try:
        d = read_shared_json(path, tries=2)
        if not isinstance(d, dict):
            return []
        out = []
        for m in d.get("messages", []):
            if isinstance(m, dict) and m.get("id") and s(m.get("text")).strip():
                out.append({"id": s(m["id"]), "exp": m.get("exp"), "text": s(m.get("text")), "time": s(m.get("time")),
                            "author": s(d.get("author")), "role": s(d.get("role"))})
        return out
    except (OSError, ValueError):
        return []


def _msg_write_file(path, author, role, msgs):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"format": 1, "author": author, "role": role, "messages": msgs}, f, ensure_ascii=False)
    os.replace(tmp, path)


def msg_read_all(root):
    """Tutti i messaggi presenti nella cartella condivisa, in ordine di tempo."""
    d, out = msg_dir(root), []
    if os.path.isdir(d):
        for fn in sorted(os.listdir(d)):
            if fn.endswith(".json") and (fn.startswith("studente") or fn.startswith("supervisore-")):
                for m in _msg_read_file(os.path.join(d, fn)):
                    m["file"] = fn
                    out.append(m)
    seen, uniq = set(), []
    for m in sorted(out, key=lambda m: m["time"]):
        if m["id"] not in seen:
            seen.add(m["id"])
            uniq.append(m)
    return uniq


def _same_exp(a, b):
    return (a is None and b is None) or (a is not None and b is not None and str(a) == str(b))


# ---- lato studente
def student_root():
    base = sync_base()
    return drive_root() if base else None


def student_write_msgs(root):
    con = db()
    rows = [{"id": r["id"], "exp": r["exp_id"], "text": r["text"], "time": r["time"]} for r in con.execute("SELECT * FROM my_messages ORDER BY rowid").fetchall()]
    con.close()
    p = os.path.join(msg_dir(root), "studente-%s.json" % install_id())
    if rows or os.path.exists(p):
        _msg_write_file(p, owner_name(), "student", rows)


def student_messages():
    """Messaggi miei (dal database) + quelli dei supervisori (dalla cartella Drive)."""
    con = db()
    mine = [{"id": r["id"], "exp": r["exp_id"], "text": r["text"], "time": r["time"], "author": owner_name(), "role": "student", "mine": True}
            for r in con.execute("SELECT * FROM my_messages ORDER BY rowid").fetchall()]
    seen = {r["id"] for r in con.execute("SELECT id FROM msg_seen").fetchall()}
    con.close()
    root, others = student_root(), []
    mine_ids = {m["id"] for m in mine}
    if root:
        for m in msg_read_all(root):
            if m["role"] != "student":
                m["mine"] = False
                m["unread"] = m["id"] not in seen
                others.append(m)
            elif m["id"] not in mine_ids:      # scritto da me su un altro computer
                m["mine"] = True
                others.append(m)
    allm = mine + others
    allm.sort(key=lambda m: m["time"])
    return allm


def api_msg_thread(d):
    exp = d.get("exp")
    msgs = [m for m in student_messages() if _same_exp(m.get("exp"), exp)]
    if d.get("mark", True):
        new = [m["id"] for m in msgs if m.get("unread")]
        if new:
            con = db()
            con.executemany("INSERT OR IGNORE INTO msg_seen(id) VALUES(?)", [(i,) for i in new])
            con.commit()
            con.close()
    return {"messages": msgs, "sync": bool(student_root())}


def api_msg_send(d):
    text = s(d.get("text")).strip()[:4000]
    if not text:
        raise RuntimeError("Scrivi il messaggio.")
    root = student_root()
    if not root:
        raise RuntimeError("Per mandare messaggi al supervisore imposta prima la cartella Google Drive (⚙️ Impostazioni → Chiavi API e impostazioni).")
    exp = d.get("exp")
    con = db()
    con.execute("INSERT INTO my_messages(id,exp_id,text,time) VALUES(?,?,?,?)", (secrets.token_hex(8), int(exp) if exp is not None else None, text, msg_now()))
    con.commit()
    con.close()
    try:
        os.makedirs(root, exist_ok=True)
        student_write_msgs(root)
    except OSError:
        pass   # ci riprova la prossima sincronizzazione
    return {}


def api_msg_status(d):
    """Messaggi dei supervisori non ancora letti (per i pallini)."""
    un = [m for m in student_messages() if m.get("unread")]
    con = db()
    names = {r["id"]: r["name"] for r in con.execute("SELECT id,name FROM experiments").fetchall()}
    con.close()
    by = {}
    for m in un:
        k = "g" if m.get("exp") is None else str(m["exp"])
        by[k] = by.get(k, 0) + 1
    return {"total": len(un), "by_exp": by,
            "items": [{"id": m["id"], "exp": m.get("exp"), "exp_name": names.get(m.get("exp"), "") if m.get("exp") is not None else "",
                       "text": m["text"][:200], "author": m["author"], "time": m["time"]} for m in un]}


# ---- lato supervisore
def _sup_file(root):
    return os.path.join(msg_dir(root), "supervisore-%s-%s.json" % (diary_id(), install_id()))


def lab_messages(member, lab):
    st, root = lab_read(member)
    if not root:
        return [], None
    mine_prefix = "supervisore-%s" % diary_id()
    seen = set(lab.get("msg_seen", {}).get(member["id"], []))
    out = []
    for m in msg_read_all(root):
        m["mine"] = m["file"].startswith(mine_prefix)
        m["unread"] = (m["role"] == "student") and m["id"] not in seen
        out.append(m)
    return out, root


def api_lab_thread(d):
    lab = lab_cfg()
    m = _lab_find(lab, d.get("member"))
    msgs, root = lab_messages(m, lab)
    msgs = [x for x in msgs if _same_exp(x.get("exp"), d.get("exp"))]
    new = [x["id"] for x in msgs if x.get("unread")]
    if new and d.get("mark", True):
        lab.setdefault("msg_seen", {}).setdefault(m["id"], [])
        lab["msg_seen"][m["id"]] = (lab["msg_seen"][m["id"]] + new)[-3000:]
        lab_save(lab)
    return {"messages": msgs}


def api_lab_send(d):
    text = s(d.get("text")).strip()[:4000]
    if not text:
        raise RuntimeError("Scrivi il messaggio.")
    lab = lab_cfg()
    m = _lab_find(lab, d.get("member"))
    st, root = lab_read(m)
    if not root:
        raise RuntimeError("Non trovo la cartella condivisa dello studente.")
    path = _sup_file(root)
    cur = [{"id": x["id"], "exp": x["exp"], "text": x["text"], "time": x["time"]} for x in _msg_read_file(path)]
    exp = d.get("exp")
    cur.append({"id": secrets.token_hex(8), "exp": int(exp) if exp is not None else None, "text": text, "time": msg_now()})
    try:
        _msg_write_file(path, owner_name(), "supervisor", cur)
    except OSError:
        raise RuntimeError("Non riesco a scrivere nella cartella dello studente: chiedigli di condividerla con te come «Editor» (non solo in lettura).")
    return {}


def msg_scan():
    """Messaggi nuovi non ancora notificati, per entrambi i ruoli: lista di (titolo, testo)."""
    out = []
    # studente: messaggi dei supervisori
    try:
        cur = {m["id"]: m for m in student_messages() if not m.get("mine")}
        known = _msg_notified["student"]
        if known is not None:
            for i, m in cur.items():
                if i not in known:
                    out.append((m["author"] or "Supervisore", m["text"]))
        _msg_notified["student"] = set(cur)
    except Exception:
        pass
    # supervisore: messaggi degli studenti
    try:
        lab = lab_cfg()
        for mem in lab["members"]:
            msgs, root = lab_messages(mem, lab)
            cur = {m["id"]: m for m in msgs if m["role"] == "student"}
            known = _msg_notified["sup"].get(mem["id"])
            if known is not None:
                for i, m in cur.items():
                    if i not in known:
                        out.append((mem.get("name", ""), m["text"]))
            _msg_notified["sup"][mem["id"]] = set(cur)
    except Exception:
        pass
    return out


# ---------------- Lo stesso Diario su piu' computer (ufficio, casa…) ----------------
# Nella cartella Drive del Diario, sottocartella «Dati»:
#   esperimenti/<uid>.json   un file per esperimento (testo, tabelle, elenco allegati, traduzione, gruppo)
#   gruppi/<uid>.json        un file per gruppo
#   allegati/<uid>/<sha>_<nome>   i file allegati (mai sovrascritti: il nome contiene l'impronta del contenuto)
#   dispositivi/<id>.json    i computer collegati a questo Diario
#   laboratorio.json         gli studenti seguiti (supervisore)
# Ogni computer ricorda l'ultima versione su cui era d'accordo con la cartella (tabella sync_state):
#   cambiato solo qui -> la scrive; cambiato solo di la' -> la prende; cambiato in tutti e due -> tiene la sua
#   e aggiunge l'altra come copia «(versione dall'altro computer)». Non si perde mai niente.
import hashlib as _hashlib
import platform as _platform

_multi_lock = threading.RLock()
_data_ver = {"n": 0, "changed": [], "conflicts": 0}
_pulled_ids = {}          # id locale -> valore di «updated» scritto dall'ultima importazione
DELETED = "DELETED"


def diary_id():
    cfg = load_cfg()
    if not cfg.get("diary_id"):
        cfg["diary_id"] = install_id()
        save_cfg(cfg)
    return cfg["diary_id"]


def device_name():
    n = s(load_cfg().get("device_name")).strip()
    if n:
        return n
    try:
        return _platform.node().split(".")[0] or "computer"
    except Exception:
        return "computer"


def _uid():
    return secrets.token_hex(10)


def multi_migrate(con):
    cols = [r["name"] for r in con.execute("PRAGMA table_info(experiments)")]
    for c, typ in (("uid", "TEXT"), ("created", "TEXT"), ("num", "INTEGER"), ("origin", "TEXT")):
        if c not in cols:
            con.execute("ALTER TABLE experiments ADD COLUMN %s %s" % (c, typ))
    gcols = [r["name"] for r in con.execute("PRAGMA table_info(exp_groups)")]
    if "uid" not in gcols:
        con.execute("ALTER TABLE exp_groups ADD COLUMN uid TEXT")
    con.execute("CREATE TABLE IF NOT EXISTS sync_state(kind TEXT, uid TEXT, hash TEXT, PRIMARY KEY(kind, uid))")
    con.execute("CREATE TABLE IF NOT EXISTS att_hash(path TEXT PRIMARY KEY, size INTEGER, mtime REAL, sha TEXT)")
    ensure_uids(con)


def ensure_uids(con):
    me = install_id()
    for r in con.execute("SELECT id, updated FROM experiments WHERE uid IS NULL OR uid='' OR num IS NULL OR created IS NULL OR origin IS NULL").fetchall():
        row = con.execute("SELECT uid, num, created, origin FROM experiments WHERE id=?", (r["id"],)).fetchone()
        con.execute("UPDATE experiments SET uid=?, num=?, created=?, origin=? WHERE id=?",
                    (row["uid"] or _uid(), row["num"] if row["num"] is not None else r["id"], row["created"] or r["updated"] or now(),
                     row["origin"] or me, r["id"]))
    for r in con.execute("SELECT id FROM exp_groups WHERE uid IS NULL OR uid=''").fetchall():
        con.execute("UPDATE exp_groups SET uid=? WHERE id=?", (_uid(), r["id"]))
    con.commit()


def _h(obj):
    return _hashlib.sha1(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def file_sha(con, path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    r = con.execute("SELECT size, mtime, sha FROM att_hash WHERE path=?", (path,)).fetchone()
    if r and r["size"] == st.st_size and abs(r["mtime"] - st.st_mtime) < 0.001:
        return r["sha"]
    h = _hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    sha = h.hexdigest()
    con.execute("INSERT OR REPLACE INTO att_hash(path,size,mtime,sha) VALUES(?,?,?,?)", (path, st.st_size, st.st_mtime, sha))
    return sha


def _group_uid_map(con):
    return {r["id"]: r["uid"] for r in con.execute("SELECT id, uid FROM exp_groups")}


def local_group_records(con):
    gm = _group_uid_map(con)
    out = {}
    for g in con.execute("SELECT * FROM exp_groups").fetchall():
        rec = {"uid": g["uid"], "name": s(g["name"]), "parent": gm.get(g["parent_id"]) if g["parent_id"] is not None else None,
               "color": s(g["color"]), "archived": 1 if g["archived"] else 0}
        out[g["uid"]] = rec
    return out


def local_exp_record(con, row, gm=None):
    gm = gm if gm is not None else _group_uid_map(con)
    atts = []
    for a in con.execute("SELECT filename, path FROM attachments WHERE exp_id=? ORDER BY id", (row["id"],)).fetchall():
        sha = file_sha(con, a["path"])
        if sha:
            atts.append({"name": a["filename"], "sha": sha})
    atts.sort(key=lambda a: (a["name"], a["sha"]))
    dss = [{"title": s(x["title"]), "kind": s(x["kind"]), "payload": s(x["payload"])}
           for x in con.execute("SELECT title, kind, payload FROM datasets WHERE exp_id=? ORDER BY id", (row["id"],)).fetchall()]
    tr = con.execute("SELECT name, obiettivo, procedura, risultati, note FROM translations WHERE exp_id=?", (row["id"],)).fetchone()
    return {"uid": row["uid"], "num": row["num"], "created": s(row["created"]), "origin": s(row["origin"]),
            "name": s(row["name"]), "date": s(row["date"]), "project": s(row["project"]),
            "obiettivo": s(row["obiettivo"]), "procedura": s(row["procedura"]), "risultati": s(row["risultati"]),
            "note": s(row["note"]), "lang": s(row["lang"]), "group": gm.get(row["group_id"]) if row["group_id"] is not None else None,
            "attachments": atts, "datasets": dss, "translation": dict(tr) if tr else None}


def _rec_hash(rec):
    return _h({k: v for k, v in rec.items() if k not in ("hash", "rev", "device", "written")})


def data_dir(root):
    return os.path.join(root, "Dati")


def _read_records(folder):
    out = {}
    if not os.path.isdir(folder):
        return out
    for fn in os.listdir(folder):
        if fn.endswith(".json"):
            rec = read_shared_json(os.path.join(folder, fn), tries=2)
            if isinstance(rec, dict) and rec.get("uid") == fn[:-5]:
                out[rec["uid"]] = rec
    return out


def _write_record(folder, rec):
    os.makedirs(folder, exist_ok=True)
    rec = dict(rec)
    rec["hash"] = DELETED if rec.get("deleted") else _rec_hash(rec)
    rec["device"], rec["written"] = install_id(), now()
    p = os.path.join(folder, rec["uid"] + ".json")
    tmp = p + ".%s.tmp" % install_id()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False)
    os.replace(tmp, p)
    return rec["hash"]


def _blob_name(a):
    return "%s_%s" % (a["sha"][:20], safe_name(a["name"])[:80] or "file")


def _S(con, kind, uid):
    r = con.execute("SELECT hash FROM sync_state WHERE kind=? AND uid=?", (kind, uid)).fetchone()
    return r["hash"] if r else None


def _setS(con, kind, uid, h):
    con.execute("INSERT OR REPLACE INTO sync_state(kind,uid,hash) VALUES(?,?,?)", (kind, uid, h))


def renumber_exp(con, old, new):
    if old == new:
        return
    for sql in ("UPDATE experiments SET id=? WHERE id=?", "UPDATE attachments SET exp_id=? WHERE exp_id=?",
                "UPDATE datasets SET exp_id=? WHERE exp_id=?", "UPDATE doc_index SET exp_id=? WHERE exp_id=?",
                "UPDATE translations SET exp_id=? WHERE exp_id=?", "UPDATE my_messages SET exp_id=? WHERE exp_id=?"):
        con.execute(sql, (new, old))
    if old in _pulled_ids:
        _pulled_ids[new] = _pulled_ids.pop(old)


def _apply_group(con, rec, gid_by_uid):
    if rec["uid"] in gid_by_uid:
        con.execute("UPDATE exp_groups SET name=?, color=?, archived=? WHERE id=?",
                    (rec.get("name") or "Gruppo", rec.get("color") or PALETTE[0], 1 if rec.get("archived") else 0, gid_by_uid[rec["uid"]]))
    else:
        cur = con.execute("INSERT INTO exp_groups(name,parent_id,color,collapsed,archived,uid) VALUES(?,?,?,0,?,?)",
                          (rec.get("name") or "Gruppo", None, rec.get("color") or PALETTE[0], 1 if rec.get("archived") else 0, rec["uid"]))
        gid_by_uid[rec["uid"]] = cur.lastrowid


def _delete_group_local(con, gid):
    row = con.execute("SELECT parent_id FROM exp_groups WHERE id=?", (gid,)).fetchone()
    if row:
        con.execute("UPDATE exp_groups SET parent_id=? WHERE parent_id=?", (row["parent_id"], gid))
        con.execute("UPDATE experiments SET group_id=? WHERE group_id=?", (row["parent_id"], gid))
        con.execute("DELETE FROM exp_groups WHERE id=?", (gid,))


def _delete_exp_local(con, eid):
    paths = [r["path"] for r in con.execute("SELECT path FROM attachments WHERE exp_id=?", (eid,)).fetchall()]
    for t in ("attachments", "datasets", "translations"):
        con.execute("DELETE FROM %s WHERE exp_id=?" % t, (eid,))
    con.execute("DELETE FROM experiments WHERE id=?", (eid,))
    for p in paths:
        if _inside(p, ATT_DIR) and not con.execute("SELECT 1 FROM attachments WHERE path=?", (p,)).fetchone():
            try:
                os.remove(p)
            except OSError:
                pass


def _apply_exp(con, rec, blobs_dir, gid_by_uid, as_copy=False):
    """Scrive nel database locale la versione arrivata dalla cartella. False se mancano ancora dei file allegati."""
    for a in rec.get("attachments", []):
        if not os.path.isfile(os.path.join(blobs_dir, rec["uid"], _blob_name(a))):
            return False
    if rec.get("group") and rec["group"] not in gid_by_uid:
        return False
    row = None if as_copy else con.execute("SELECT * FROM experiments WHERE uid=?", (rec["uid"],)).fetchone()
    gid = gid_by_uid.get(rec.get("group")) if rec.get("group") else None
    vals = (s(rec.get("name")), s(rec.get("date")), s(rec.get("project")), s(rec.get("obiettivo")), s(rec.get("procedura")),
            s(rec.get("risultati")), s(rec.get("note")), s(rec.get("lang")), gid)
    stamp = now()
    if row:
        eid = row["id"]
        con.execute("UPDATE experiments SET name=?,date=?,project=?,obiettivo=?,procedura=?,risultati=?,note=?,lang=?,group_id=?,updated=?,num=?,created=?,origin=? WHERE id=?",
                    vals + (stamp, rec.get("num"), rec.get("created"), rec.get("origin"), eid))
    else:
        num = rec.get("num")
        free = isinstance(num, int) and not con.execute("SELECT 1 FROM experiments WHERE id=?", (num,)).fetchone()
        uid, origin = rec["uid"], rec.get("origin")
        if as_copy:
            uid, origin, free = _uid(), install_id(), False
        cols = "name,date,project,obiettivo,procedura,risultati,note,lang,group_id,updated,uid,created,origin"
        args = vals + (stamp, uid, rec.get("created") or stamp, origin)
        if free:
            con.execute("INSERT INTO experiments(id," + cols + ",num) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (num,) + args + (num,))
            eid = num
        else:
            eid = con.execute("INSERT INTO experiments(" + cols + ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", args).lastrowid
            con.execute("UPDATE experiments SET num=? WHERE id=?", (num if (isinstance(num, int) and not as_copy) else eid, eid))
    # tabelle di dati e traduzione: si sostituiscono
    con.execute("DELETE FROM datasets WHERE exp_id=?", (eid,))
    for x in rec.get("datasets", []):
        con.execute("INSERT INTO datasets(exp_id,title,kind,payload,updated) VALUES(?,?,?,?,?)", (eid, x.get("title"), x.get("kind"), x.get("payload"), stamp))
    con.execute("DELETE FROM translations WHERE exp_id=?", (eid,))
    tr = rec.get("translation")
    if isinstance(tr, dict):
        con.execute("INSERT INTO translations(exp_id,name,obiettivo,procedura,risultati,note,updated) VALUES(?,?,?,?,?,?,?)",
                    (eid, tr.get("name"), tr.get("obiettivo"), tr.get("procedura"), tr.get("risultati"), tr.get("note"), stamp))
    # allegati: tengo quelli uguali, aggiungo i nuovi, tolgo quelli che di la' non ci sono piu'
    have = [(r["id"], r["filename"], r["path"]) for r in con.execute("SELECT id, filename, path FROM attachments WHERE exp_id=? ORDER BY id", (eid,)).fetchall()]
    keep = set()
    for a in rec.get("attachments", []):
        hit = None
        for aid, fn, p in have:
            if aid not in keep and fn == a["name"] and file_sha(con, p) == a["sha"]:
                hit = aid
                break
        if hit:
            keep.add(hit)
            continue
        d = os.path.join(ATT_DIR, str(eid))
        dest = os.path.join(d, a["name"])
        if os.path.exists(dest):
            d = os.path.join(d, a["sha"][:10])
            dest = os.path.join(d, a["name"])
        os.makedirs(d, exist_ok=True)
        shutil.copyfile(os.path.join(blobs_dir, rec["uid"], _blob_name(a)), dest)
        keep.add(con.execute("INSERT INTO attachments(exp_id,filename,path) VALUES(?,?,?)", (eid, a["name"], dest)).lastrowid)
    for aid, fn, p in have:
        if aid not in keep:
            con.execute("DELETE FROM attachments WHERE id=?", (aid,))
            if _inside(p, ATT_DIR) and not con.execute("SELECT 1 FROM attachments WHERE path=?", (p,)).fetchone():
                try:
                    os.remove(p)
                except OSError:
                    pass
    if as_copy:
        con.execute("UPDATE experiments SET name=? WHERE id=?", (s(rec.get("name")) + " " + VERSION_ALTRO, eid))
    _pulled_ids[eid] = con.execute("SELECT updated FROM experiments WHERE id=?", (eid,)).fetchone()["updated"]
    return eid


VERSION_ALTRO = "(versione dall'altro computer)"


def _push_blobs(con, rec, blobs_dir):
    paths = {(r["filename"]): r["path"] for r in con.execute("SELECT a.filename, a.path FROM attachments a JOIN experiments e ON e.id=a.exp_id WHERE e.uid=?", (rec["uid"],))}
    for a in rec.get("attachments", []):
        dst = os.path.join(blobs_dir, rec["uid"], _blob_name(a))
        if not os.path.exists(dst) and paths.get(a["name"]):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(paths[a["name"]], dst + ".tmp")
            os.replace(dst + ".tmp", dst)


def multi_sync(root):
    """Scambia esperimenti e gruppi con la cartella del Diario. Ritorna il riepilogo."""
    out = {"presi": 0, "scritti": 0, "conflitti": 0, "in_attesa": 0}
    dd = data_dir(root)
    gdir, edir, bdir = os.path.join(dd, "gruppi"), os.path.join(dd, "esperimenti"), os.path.join(dd, "allegati")
    with _multi_lock, _docs_lock:
        con = db()
        try:
            ensure_uids(con)
            changed_ids = set()
            # ---- gruppi
            remote_g = _read_records(gdir)
            local_g = local_group_records(con)
            gid_by_uid = {r["uid"]: r["id"] for r in con.execute("SELECT id, uid FROM exp_groups")}
            to_parent = []
            for uid in set(remote_g) | set(local_g) | {r["uid"] for r in con.execute("SELECT uid FROM sync_state WHERE kind='g'")}:
                L, R, S = local_g.get(uid), remote_g.get(uid), _S(con, "g", uid)
                Lh = _rec_hash(L) if L else (DELETED if S else None)
                Rh = R.get("hash") if R else None
                if Lh == Rh:
                    if Lh:
                        _setS(con, "g", uid, Lh)
                    continue
                remote_changed = Rh is not None and Rh != S
                local_changed = Lh is not None and Lh != S
                if remote_changed and not local_changed:
                    if Rh == DELETED:
                        if uid in gid_by_uid:
                            _delete_group_local(con, gid_by_uid.pop(uid))
                    else:
                        _apply_group(con, R, gid_by_uid)
                        to_parent.append(R)
                    _setS(con, "g", uid, Rh)
                    out["presi"] += 1
                elif local_changed:
                    # cambiato qui (o in tutti e due: per i gruppi vince questo computer)
                    rec = {"uid": uid, "deleted": True} if Lh == DELETED else L
                    _setS(con, "g", uid, _write_record(gdir, rec))
                    out["scritti"] += 1
            for R in to_parent:
                p = gid_by_uid.get(R.get("parent")) if R.get("parent") else None
                me = gid_by_uid.get(R["uid"])
                if me and p != me and (p is None or p not in group_descendants(con, me)):
                    con.execute("UPDATE exp_groups SET parent_id=? WHERE id=?", (p, me))
            # ---- esperimenti
            remote_e = _read_records(edir)
            gm = _group_uid_map(con)
            rows = {r["uid"]: r for r in con.execute("SELECT * FROM experiments").fetchall()}
            known = {r["uid"] for r in con.execute("SELECT uid FROM sync_state WHERE kind='e'")}
            for uid in set(remote_e) | set(rows) | known:
                row, R, S = rows.get(uid), remote_e.get(uid), _S(con, "e", uid)
                L = local_exp_record(con, row, gm) if row else None
                Lh = _rec_hash(L) if L else (DELETED if S else None)
                Rh = R.get("hash") if R else None
                if Lh == Rh:
                    if Lh:
                        _setS(con, "e", uid, Lh)
                    continue
                remote_changed = Rh is not None and Rh != S
                local_changed = Lh is not None and Lh != S
                if remote_changed and not local_changed:
                    if Rh == DELETED:
                        if row:
                            _delete_exp_local(con, row["id"])
                            changed_ids.add(row["id"])
                        _setS(con, "e", uid, Rh)
                        out["presi"] += 1
                    else:
                        eid = _apply_exp(con, R, bdir, gid_by_uid)
                        if eid is False:
                            out["in_attesa"] += 1      # i file allegati non sono ancora arrivati: riprovo dopo
                            continue
                        changed_ids.add(eid)
                        _setS(con, "e", uid, Rh)
                        out["presi"] += 1
                elif local_changed and remote_changed and Rh != DELETED and Lh != DELETED:
                    # modificato su tutti e due i computer: tengo il mio e aggiungo l'altro come copia
                    cid = _apply_exp(con, R, bdir, gid_by_uid, as_copy=True)
                    if cid is False:
                        out["in_attesa"] += 1
                        continue
                    changed_ids.add(cid)
                    crow = con.execute("SELECT * FROM experiments WHERE id=?", (cid,)).fetchone()
                    CL = local_exp_record(con, crow, _group_uid_map(con))
                    _push_blobs(con, CL, bdir)
                    _setS(con, "e", crow["uid"], _write_record(edir, CL))
                    _push_blobs(con, L, bdir)
                    _setS(con, "e", uid, _write_record(edir, L))
                    out["conflitti"] += 1
                elif local_changed and Lh == DELETED and remote_changed:
                    eid = _apply_exp(con, R, bdir, gid_by_uid)           # cancellato qui ma cambiato di la': lo riprendo
                    if eid is False:
                        out["in_attesa"] += 1
                        continue
                    changed_ids.add(eid)
                    _setS(con, "e", uid, Rh)
                    out["presi"] += 1
                elif local_changed:
                    if Lh == DELETED:
                        _setS(con, "e", uid, _write_record(edir, {"uid": uid, "deleted": True}))
                    else:
                        _push_blobs(con, L, bdir)
                        _setS(con, "e", uid, _write_record(edir, L))
                    out["scritti"] += 1
            con.commit()
            # ---- numeri: se due computer hanno dato lo stesso numero, cambia quello creato dopo (lo fa chi l'ha creato)
            remote_e = _read_records(edir)
            nums = {}
            for r2 in list(remote_e.values()) + [dict(x) for x in con.execute("SELECT uid, num, created FROM experiments")]:
                if r2.get("deleted") or r2.get("num") is None:
                    continue
                nums.setdefault(r2["num"], {})[r2["uid"]] = (s(r2.get("created")), r2["uid"])
            top = max([n for n in nums if isinstance(n, int)] + [r["id"] for r in con.execute("SELECT id FROM experiments")] + [0])
            me = install_id()
            for r in con.execute("SELECT id, uid, num, created, origin FROM experiments WHERE origin=?", (me,)).fetchall():
                rivals = nums.get(r["num"], {})
                if len(rivals) > 1 and min(rivals.values()) != (s(r["created"]), r["uid"]):
                    top += 1
                    con.execute("UPDATE experiments SET num=? WHERE id=?", (top, r["id"]))
                    nums.setdefault(top, {})[r["uid"]] = (s(r["created"]), r["uid"])
                    row = con.execute("SELECT * FROM experiments WHERE id=?", (r["id"],)).fetchone()
                    L = local_exp_record(con, row)
                    _setS(con, "e", r["uid"], _write_record(edir, L))
                    changed_ids.add(r["id"])
            # ---- ogni esperimento al suo numero, se il posto e' libero
            for r in con.execute("SELECT id, num FROM experiments WHERE num IS NOT NULL AND num<>id ORDER BY num").fetchall():
                if not con.execute("SELECT 1 FROM experiments WHERE id=?", (r["num"],)).fetchone():
                    renumber_exp(con, r["id"], r["num"])
                    changed_ids.add(r["num"])
            con.commit()
            if changed_ids:
                _data_ver["n"] += 1
                _data_ver["changed"] = sorted(changed_ids)[-200:]
                _data_ver["conflicts"] += out["conflitti"]
                docs_kick()
        finally:
            con.close()
    # questo computer e' collegato a questo Diario
    try:
        os.makedirs(os.path.join(dd, "dispositivi"), exist_ok=True)
        with open(os.path.join(dd, "dispositivi", install_id() + ".json"), "w", encoding="utf-8") as f:
            json.dump({"id": install_id(), "name": device_name(), "system": _platform.system(), "last": now(), "version": APP_VERSION}, f, ensure_ascii=False)
    except OSError:
        pass
    lab_members_sync(dd)
    return out


def remote_signature(root):
    """Impronta veloce della cartella «Dati»: cambia quando l'altro computer scrive qualcosa."""
    sig = []
    for sub in ("esperimenti", "gruppi"):
        d = os.path.join(data_dir(root), sub)
        try:
            for e in os.scandir(d):
                if e.name.endswith(".json"):
                    st = e.stat()
                    sig.append((sub, e.name, st.st_size, int(st.st_mtime)))
        except OSError:
            pass
    return _h(sorted(sig))


# ---- studenti seguiti (supervisore): gli stessi su tutti i computer
def _student_key(path):
    r = lab_root(path)
    mk = _mark_read(r) if r else None
    return (mk or {}).get("diary_id") or (mk or {}).get("install_id") if mk else None


def lab_members_sync(dd):
    base = sync_base()
    p = os.path.join(dd, "laboratorio.json")
    remote = read_shared_json(p, tries=1) if os.path.exists(p) else None
    remote = remote if isinstance(remote, dict) else {}
    lab = lab_cfg()
    removed = dict(lab.get("removed") or {}) if isinstance(lab.get("removed"), dict) else {}
    for k, ts in (remote.get("removed") or {}).items():
        if s(ts) > s(removed.get(k)):
            removed[k] = s(ts)
    changed = False
    for m in lab["members"]:
        if not m.get("key"):
            k = _student_key(m.get("path"))
            if k:
                m["key"], changed = k, True
        if not m.get("added"):
            m["added"], changed = "2000-01-01T00:00:00", True
    bykey = {m["key"]: m for m in lab["members"] if m.get("key")}
    for rm in remote.get("members", []):
        k = rm.get("key")
        if not k:
            continue
        if k in bykey:
            if s(rm.get("added")) > s(bykey[k].get("added")):
                bykey[k]["added"], changed = s(rm.get("added")), True
            continue
        path = os.path.join(base, *s(rm.get("rel")).split("/")) if (base and rm.get("rel")) else s(rm.get("path"))
        mid = "m%d" % (max([int(m["id"][1:]) for m in lab["members"] if m["id"][1:].isdigit()] + [0]) + 1)
        m = {"id": mid, "name": rm.get("name", ""), "path": path, "color": rm.get("color", LAB_COLORS[0]), "key": k, "added": s(rm.get("added"))}
        lab["members"].append(m)
        bykey[k] = m
        changed = True
    keep = [m for m in lab["members"] if not (m.get("key") and s(removed.get(m["key"])) >= s(m.get("added")) and removed.get(m["key"]))]
    if len(keep) != len(lab["members"]) or removed != (lab.get("removed") if isinstance(lab.get("removed"), dict) else {}):
        changed = True
    lab["members"], lab["removed"] = keep, removed
    if changed:
        lab_save(lab)
    out = {"members": [], "removed": removed}
    for m in lab["members"]:
        if not m.get("key"):
            continue
        rel = ""
        try:
            if base and _inside(os.path.expanduser(m["path"]), base):
                rel = os.path.relpath(os.path.expanduser(m["path"]), base).replace(os.sep, "/")
        except (OSError, ValueError):
            rel = ""
        out["members"].append({"key": m["key"], "name": m.get("name", ""), "color": m.get("color", ""), "rel": rel, "path": m.get("path", ""), "added": m.get("added", "")})
    if out != {k: remote.get(k) for k in ("members", "removed")}:
        try:
            tmp = p + ".%s.tmp" % install_id()
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False)
            os.replace(tmp, p)
        except OSError:
            pass


# ---- collegare questo computer a un Diario che esiste gia' (su un altro computer)
def _find_diary_folder(path):
    p = os.path.expanduser(s(path).strip())
    if not os.path.isdir(p):
        raise RuntimeError("La cartella indicata non esiste su questo computer.")
    if _mark_read(p):
        return p
    found = []
    try:
        for fn in sorted(os.listdir(p)):
            c = os.path.join(p, fn)
            if fn.startswith(DRIVE_SUBDIR) and os.path.isdir(c) and _mark_read(c):
                found.append(c)
    except OSError:
        pass
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        raise RuntimeError("Qui ci sono piu' Diari (%s): scegli proprio la cartella del tuo." % ", ".join(os.path.basename(x) for x in found[:4]))
    raise RuntimeError("In questa cartella non c'e' un Diario. Scegli la cartella «Diario del Ricercatore - …» che il Diario dell'altro computer ha creato in Google Drive.")


def api_multi_info(d):
    root = drive_root(create=False) if sync_base() else None
    devs = []
    if root:
        dd = os.path.join(data_dir(root), "dispositivi")
        if os.path.isdir(dd):
            for fn in sorted(os.listdir(dd)):
                x = read_shared_json(os.path.join(dd, fn), tries=1) if fn.endswith(".json") else None
                if isinstance(x, dict):
                    devs.append({"name": x.get("name", ""), "system": x.get("system", ""), "last": x.get("last", ""), "me": x.get("id") == install_id()})
    return {"device": device_name(), "folder": os.path.basename(root) if root else "", "devices": devs, "sync": bool(sync_base()),
            "time": _sync_state.get("time", ""), "error": _sync_state.get("error", "")}


def api_device_name(d):
    cfg = load_cfg()
    cfg["device_name"] = s(d.get("name")).strip()[:40]
    save_cfg(cfg)
    return {}


def _restore_from_backup(folder):
    """Diario di una versione vecchia (senza «Dati»): rimette qui il database della copia di sicurezza e gli allegati."""
    bk = os.path.join(folder, "Backup", "diario.db")
    tmp = DB_PATH + ".ripristino"
    shutil.copyfile(bk, tmp)
    src = sqlite3.connect(tmp)
    src.row_factory = sqlite3.Row
    old_paths = [(r["id"], r["path"]) for r in src.execute("SELECT id, path FROM attachments")]
    src.close()
    con = db()
    con.close()
    os.replace(tmp, DB_PATH)
    init_db()
    con = db()
    for aid, p in old_paths:
        parts = re.split(r"[\\/]+", s(p))
        rel = parts[-2:] if len(parts) >= 2 else parts
        srcf = os.path.join(folder, "Backup", "allegati", *rel)
        dest = os.path.join(ATT_DIR, *rel)
        if os.path.isfile(srcf):
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copyfile(srcf, dest)
        con.execute("UPDATE attachments SET path=? WHERE id=?", (dest, aid))
    con.commit()
    con.close()


def api_link_diary(d):
    folder = _find_diary_folder(d.get("path"))
    mk = _mark_read(folder) or {}
    did = mk.get("diary_id") or mk.get("install_id")
    if not did:
        raise RuntimeError("Il segno di questo Diario non si legge: riprova tra un minuto.")
    if did == diary_id():
        return {"already": True, "folder": os.path.basename(folder)}
    con = db()
    n_local = con.execute("SELECT COUNT(*) FROM experiments").fetchone()[0]
    con.close()
    has_data = os.path.isdir(os.path.join(folder, "Dati", "esperimenti"))
    if not has_data:
        if not os.path.isfile(os.path.join(folder, "Backup", "diario.db")):
            raise RuntimeError("In quel Diario non ci sono ancora dati da prendere: aggiorna il Diario sull'altro computer e premi «Sincronizza con Drive», poi riprova.")
        if n_local and not d.get("force"):
            raise RuntimeError("Quel Diario e' di una versione vecchia. Aggiorna il Diario sull'altro computer e premi «Sincronizza con Drive», poi riprova. (Se l'altro computer non c'e' piu', usa questa funzione su un Diario ancora vuoto.)")
    with _multi_lock:
        cfg = load_cfg()
        cfg["sync_dir"] = os.path.dirname(folder)
        cfg["diary_id"] = did
        cfg["drive_folder"] = os.path.basename(folder)
        if not s(cfg.get("owner_name")).strip() and mk.get("owner"):
            cfg["owner_name"] = mk["owner"]
        save_cfg(cfg)
        _root_cache.update({"t": 0.0, "root": None})
        con = db()
        con.execute("DELETE FROM sync_state")
        con.commit()
        con.close()
        restored = False
        if not has_data:
            _restore_from_backup(folder)
            restored = True
    res = sync_to_drive()
    return {"folder": os.path.basename(folder), "restored": restored, "added_local": n_local, "esperimenti": res.get("esperimenti")}


def api_sync_ver(d):
    return {"ver": _data_ver["n"], "changed": _data_ver["changed"], "conflicts": _data_ver["conflicts"]}


def sync_to_drive():
    """Copia nella cartella Drive: un Word per ogni esperimento + copia di sicurezza di database e allegati."""
    base = sync_base()
    if not base:
        raise RuntimeError("NODRIVE")
    if not _sync_lock.acquire(blocking=False):
        raise RuntimeError("Una sincronizzazione e' gia' in corso.")
    try:
        root = drive_root()
        if not root or not _is_my_root(root):
            raise RuntimeError("Non riesco a preparare la mia cartella dentro Google Drive.")
        try:
            multi = multi_sync(root)
        except Exception as ex:
            multi = {"errore": str(ex)}
        _sync_state["multi"] = multi
        _sync_state["remote_sig"] = remote_signature(root)
        dir_bak = os.path.join(root, "Backup")
        os.makedirs(dir_bak, exist_ok=True)
        # 1) copia coerente del database (anche mentre il Diario e' in uso)
        tmp = os.path.join(dir_bak, "diario.db.tmp")
        src = db()
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.replace(tmp, os.path.join(dir_bak, "diario.db"))
        # 2) allegati
        n_att = 0
        for r, _dirs, files in os.walk(ATT_DIR):
            for fn in files:
                sp = os.path.join(r, fn)
                if _copy_if_changed(sp, os.path.join(dir_bak, "allegati", os.path.relpath(sp, ATT_DIR))):
                    n_att += 1
        # 3) i Word e gli allegati, nella stessa struttura Gruppo / Sottogruppo / Esperimento
        docs_sync_all()
        n_doc = mirror_docs_to_drive(root)
        write_lab_state(root)
        student_write_msgs(root)
        con = db()
        rows = con.execute("SELECT id FROM experiments").fetchall()
        con.close()
        _sync_state.update({"time": now(), "error": "", "last_ts": time.time()})
        return {"documenti": n_doc, "allegati": n_att, "esperimenti": len(rows), "cartella": root, "altri_computer": multi}
    except Exception as ex:
        _sync_state["error"] = str(ex)
        raise
    finally:
        _sync_lock.release()


def api_drive_sync(d):
    try:
        return sync_to_drive()
    except RuntimeError as ex:
        raise
    except OSError as ex:
        raise RuntimeError("Sincronizzazione non riuscita: %s" % ex)


def auto_sync_loop():
    """Ogni minuto, se la cartella Drive e' impostata e ci sono modifiche, sincronizza da sola."""
    n = 0
    while True:
        time.sleep(20)
        n += 1
        try:
            if not sync_base():
                continue
            local = os.path.getmtime(DB_PATH) > _sync_state["last_ts"] and n % 3 == 0
            root = drive_root(create=False)
            remote = bool(root) and remote_signature(root) != _sync_state.get("remote_sig")
            if local or remote or n % 15 == 0:
                sync_to_drive()
        except Exception:
            pass


# ---------------- Chimica: strutture -> SMILES -> nome IUPAC, ricerca della reazione ----------------
import struct as _struct
import base64 as _b64
import xml.etree.ElementTree as _ET

ELEMENTS = ("* H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co Ni Cu Zn Ga Ge As Se Br Kr "
            "Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe Cs Ba La Ce Pr Nd Pm Sm Eu Gd Tb Dy Ho Er Tm Yb Lu "
            "Hf Ta W Re Os Ir Pt Au Hg Tl Pb Bi Po At Rn Fr Ra Ac Th Pa U").split()
EL_NUM = {e: i for i, e in enumerate(ELEMENTS)}
ORGANIC = {"B": (3,), "C": (4,), "N": (3, 5), "O": (2,), "P": (3, 5), "S": (2, 4, 6), "F": (1,), "Cl": (1,), "Br": (1,), "I": (1,)}
AROM_OK = {"B", "C", "N", "O", "P", "S"}
NODE_TYPES = {0: "Unspecified", 1: "Element", 2: "ElementList", 3: "ElementListNickname", 4: "Nickname", 5: "Fragment",
              6: "Formula", 7: "GenericNickname", 8: "AnonymousAlternativeGroup", 9: "NamedAlternativeGroup",
              10: "MultiAttachment", 11: "VariableAttachment", 12: "ExternalConnectionPoint", 13: "LinkNode"}
GENERIC_NODES = {"ElementList", "ElementListNickname", "GenericNickname", "AnonymousAlternativeGroup",
                 "NamedAlternativeGroup", "MultiAttachment", "VariableAttachment", "LinkNode"}
ROLE_IT = {"reactant": "Reagente", "product": "Prodotto", "reagent": "Catalizzatore / additivo",
           "intermediate": "Intermedio", "unknown": ""}


class _Obj(object):
    __slots__ = ("tag", "id", "a", "kids")

    def __init__(self, tag, oid=None):
        self.tag, self.id, self.a, self.kids = tag, oid, {}, []


# --- CDXML (testo XML di ChemDraw)
def _cdxml_tree(data):
    if isinstance(data, bytes):
        data = data.decode("utf-8", "replace")
    data = re.sub(r"<!DOCTYPE[^>]*>", "", data, count=1)
    root = _ET.fromstring(data)

    def conv(el):
        tag = el.tag.split("}")[-1]
        o = _Obj(tag, el.get("id"))
        at = el.attrib
        if tag == "n":
            if at.get("p"):
                try:
                    x, y = [float(v) for v in at["p"].split()[:2]]
                    o.a["p"] = (x, y)
                except Exception:
                    pass
            for k in ("Element", "NumHydrogens", "Charge", "Isotope"):
                if at.get(k) not in (None, ""):
                    try:
                        o.a[k] = int(float(at[k]))
                    except Exception:
                        pass
            o.a["NodeType"] = at.get("NodeType", "Element" if "Element" in at or not list(el) else "Unspecified")
            if at.get("NodeType") is None:
                o.a["NodeType"] = "Element"
        elif tag == "b":
            o.a["B"], o.a["E"] = at.get("B"), at.get("E")
            try:
                o.a["Order"] = float(at.get("Order", "1").split()[0])
            except Exception:
                o.a["Order"] = 1.0
        elif tag == "step":
            for k, kk in (("ReactionStepReactants", "reactants"), ("ReactionStepProducts", "products"),
                          ("ReactionStepObjectsAboveArrow", "above"), ("ReactionStepObjectsBelowArrow", "below")):
                o.a[kk] = (at.get(k) or "").split()
        elif tag in ("graphic", "arrow"):
            if at.get("BoundingBox"):
                try:
                    l, t, r, b = [float(v) for v in at["BoundingBox"].split()[:4]]
                    o.a["bbox"] = (min(l, r), min(t, b), max(l, r), max(t, b))
                except Exception:
                    pass
            if at.get("Head3D") and at.get("Tail3D"):
                try:
                    hx, hy = [float(v) for v in at["Head3D"].split()[:2]]
                    tx_, ty = [float(v) for v in at["Tail3D"].split()[:2]]
                    o.a["ht"] = ((hx, hy), (tx_, ty))
                except Exception:
                    pass
            o.a["arrow"] = tag == "arrow" or (at.get("GraphicType") == "Line" and at.get("ArrowType", "NoHead") != "NoHead")
        for ch in el:
            o.kids.append(conv(ch))
        return o
    return conv(root)


# --- CDX (formato binario di ChemDraw, anche quello copiato negli appunti)
_CDX_OBJ = {0x8000: "CDXML", 0x8001: "page", 0x8002: "group", 0x8003: "fragment", 0x8004: "n", 0x8005: "b",
            0x8006: "t", 0x8007: "graphic", 0x800D: "scheme", 0x800E: "step", 0x8021: "arrow"}


def _cdx_tree(data):
    k = data.find(b"VjCD0100", 0, 64)
    if k < 0:
        raise RuntimeError("Il file non sembra un file ChemDraw .cdx valido.")
    data = data[k:]
    pos = data.find(b"\x00\x80", 12)       # inizio del documento (oggetto 0x8000) dopo l'intestazione
    if pos < 0:
        raise RuntimeError("File ChemDraw .cdx vuoto o danneggiato.")
    root = _Obj("root")
    stack = [root]
    n = len(data)

    def i32(b):
        return _struct.unpack("<i", b[:4])[0]

    while pos + 2 <= n and stack:
        tag = _struct.unpack("<H", data[pos:pos + 2])[0]
        pos += 2
        if tag == 0:
            stack.pop()
            continue
        if tag & 0x8000:
            oid = _struct.unpack("<I", data[pos:pos + 4])[0]
            pos += 4
            o = _Obj(_CDX_OBJ.get(tag, "obj%x" % tag), str(oid))
            if o.tag == "n":
                o.a["NodeType"] = "Element"
            if o.tag == "b":
                o.a["Order"] = 1.0
            stack[-1].kids.append(o)
            stack.append(o)
            continue
        ln = _struct.unpack("<H", data[pos:pos + 2])[0]
        pos += 2
        if ln == 0xFFFF:
            ln = _struct.unpack("<I", data[pos:pos + 4])[0]
            pos += 4
        val = data[pos:pos + ln]
        pos += ln
        o = stack[-1]
        try:
            if tag == 0x0200 and ln >= 8:                       # 2DPosition: y, x
                y, x = _struct.unpack("<ii", val[:8])
                o.a["p"] = (x / 65536.0, y / 65536.0)
            elif tag == 0x0204 and ln >= 16:                    # BoundingBox: top, left, bottom, right
                t, l, b, r = _struct.unpack("<iiii", val[:16])
                o.a["bbox"] = (l / 65536.0, t / 65536.0, r / 65536.0, b / 65536.0)
            elif tag == 0x0400 and ln >= 2:
                o.a["NodeType"] = NODE_TYPES.get(_struct.unpack("<H", val[:2])[0], "Unspecified")
            elif tag == 0x0402 and ln >= 2:
                o.a["Element"] = _struct.unpack("<H", val[:2])[0]
            elif tag == 0x0420 and ln >= 2:
                o.a["Isotope"] = _struct.unpack("<h", val[:2])[0]
            elif tag == 0x0421 and ln >= 1:
                c = _struct.unpack("<b", val[:1])[0] if ln < 4 else i32(val)
                if abs(c) > 64:
                    c = int(round(c / 16777216.0))
                o.a["Charge"] = c
            elif tag == 0x042B and ln >= 2:
                o.a["NumHydrogens"] = _struct.unpack("<H", val[:2])[0]
            elif tag == 0x0600 and ln >= 2:
                v = _struct.unpack("<H", val[:2])[0]
                o.a["Order"] = {2: 2.0, 4: 3.0, 0x80: 1.5}.get(v, 1.0)
            elif tag == 0x0604 and ln >= 4:
                o.a["B"] = str(_struct.unpack("<I", val[:4])[0])
            elif tag == 0x0605 and ln >= 4:
                o.a["E"] = str(_struct.unpack("<I", val[:4])[0])
            elif tag in (0x0C01, 0x0C02, 0x0C05, 0x0C06):
                ids = [str(v) for v in _struct.unpack("<%dI" % (ln // 4), val[:ln // 4 * 4])]
                o.a[{0x0C01: "reactants", 0x0C02: "products", 0x0C05: "above", 0x0C06: "below"}[tag]] = ids
            elif tag == 0x0A20 or tag == 0x0A02:                  # tipo di freccia
                o.a["arrow"] = True
        except Exception:
            pass
    for o in _walk(root):
        if o.tag == "arrow":
            o.a["arrow"] = True
    return root


def _walk(o):
    yield o
    for k in o.kids:
        for x in _walk(k):
            yield x


def _graph_from_tree(root):
    """Atomi e legami da un albero ChemDraw. Espande le abbreviazioni (OMe, Boc…) quando ChemDraw
    salva il frammento interno. Ritorna (atoms, bonds, top_frag_of_atom, problemi)."""
    atoms, bonds, alias, owner, problems = {}, [], {}, {}, []

    def frag(fr, top):
        for ch in fr.kids:
            if ch.tag == "n":
                nt = ch.a.get("NodeType", "Element")
                inner = [k for k in ch.kids if k.tag == "fragment"]
                if inner and nt not in ("Element",) or (inner and nt == "Element" and "Element" not in ch.a):
                    frag(inner[0], top)
                    ecps = [k.id for k in _walk(inner[0]) if k.tag == "n" and k.a.get("NodeType") == "ExternalConnectionPoint"]
                    alias[ch.id] = ecps
                    continue
                if nt in GENERIC_NODES or nt in ("Nickname", "Fragment", "Formula", "Unspecified") and "Element" not in ch.a:
                    atoms[ch.id] = {"el": "*", "p": ch.a.get("p")}
                    owner[ch.id] = top
                    problems.append("gruppo generico o abbreviazione non espansa")
                    continue
                if nt == "ExternalConnectionPoint":
                    atoms[ch.id] = {"el": "ECP", "p": ch.a.get("p")}
                    owner[ch.id] = top
                    continue
                z = ch.a.get("Element", 6)
                atoms[ch.id] = {"el": ELEMENTS[z] if 0 < z < len(ELEMENTS) else "*", "chg": ch.a.get("Charge", 0),
                                "h": ch.a.get("NumHydrogens"), "iso": ch.a.get("Isotope"), "p": ch.a.get("p")}
                owner[ch.id] = top
            elif ch.tag == "b":
                if ch.a.get("B") and ch.a.get("E"):
                    bonds.append([ch.a["B"], ch.a["E"], ch.a.get("Order", 1.0)])
            elif ch.tag == "fragment":
                frag(ch, top)

    tops = []

    def find_top(o, anc):
        for k in o.kids:
            if k.tag == "fragment":
                tops.append((k, frozenset(anc + [k.id])))
            elif k.tag not in ("n", "b", "t"):
                find_top(k, anc + ([k.id] if k.id else []))
    find_top(root, [])
    for t, anc in tops:
        frag(t, anc)
    # collega le abbreviazioni espanse: legame esterno -> punto di connessione -> atomo interno
    for ab, ecps in alias.items():
        ext = [b for b in bonds if ab in (b[0], b[1])]
        for i, b in enumerate(ext):
            if i < len(ecps):
                if b[0] == ab:
                    b[0] = ecps[i]
                else:
                    b[1] = ecps[i]
    for eid in [k for k, v in atoms.items() if v["el"] == "ECP"]:
        bb = [b for b in bonds if eid in (b[0], b[1])]
        others = [(b[1] if b[0] == eid else b[0], b) for b in bb]
        for b in bb:
            bonds.remove(b)
        if len(others) == 2:
            order = max(others[0][1][2], others[1][1][2])
            bonds.append([others[0][0], others[1][0], order])
        del atoms[eid]
    bonds = [b for b in bonds if b[0] in atoms and b[1] in atoms and b[0] != b[1]]
    return atoms, bonds, owner, problems


def _components(atoms, bonds):
    adj = {a: [] for a in atoms}
    for b in bonds:
        adj[b[0]].append(b[1])
        adj[b[1]].append(b[0])
    seen, comps = set(), []
    for a in atoms:
        if a in seen:
            continue
        comp, st = [], [a]
        seen.add(a)
        while st:
            x = st.pop()
            comp.append(x)
            for y in adj[x]:
                if y not in seen:
                    seen.add(y)
                    st.append(y)
        comps.append(comp)
    return comps


def _default_h(el, chg, bsum, arom):
    if el not in ORGANIC:
        return 0
    vals = ORGANIC[el]
    if chg:
        if el in ("N", "P"):
            vals = (4,) if chg == 1 else (2,) if chg == -1 else vals
        elif el in ("O", "S"):
            vals = (3,) if chg == 1 else (1,) if chg == -1 else vals
        elif el == "C":
            vals = (3,)
        elif el == "B":
            vals = (4,) if chg == -1 else (2,)
    b = int(round(bsum + (0.5 if arom else 0)))
    for v in vals:
        if v >= b:
            return v - b
    return 0


def mol_smiles(atoms, bonds, comp):
    """SMILES (non canonico, ma valido) di una componente connessa."""
    idx = {a: i for i, a in enumerate(comp)}
    adj = {a: [] for a in comp}
    for b in bonds:
        if b[0] in idx and b[1] in idx:
            adj[b[0]].append((b[1], b[2]))
            adj[b[1]].append((b[0], b[2]))
    arom = {a: any(o == 1.5 for _, o in adj[a]) and atoms[a]["el"] in AROM_OK for a in comp}

    def bsym(o, a, b):
        if o == 2:
            return "="
        if o == 3:
            return "#"
        if o == 1.5:
            return "" if arom[a] and arom[b] else ":"
        return "-" if arom[a] and arom[b] else ""

    def asym(a):
        at = atoms[a]
        el, chg, iso = at["el"], at.get("chg") or 0, at.get("iso")
        if el == "*":
            return "*"
        bsum = sum(o for _, o in adj[a])
        hdef = _default_h(el, chg, bsum, arom[a])
        hh = at.get("h")
        sym = el.lower() if arom[a] else el
        need = el not in ORGANIC or chg or iso or (hh is not None and hh != hdef)
        if arom[a] and el in ("N", "P") and hh:
            need = True
        if not need:
            return sym
        nh = hh if hh is not None else hdef
        s_ = "[" + (str(iso) if iso else "") + sym
        if nh:
            s_ += "H" + (str(nh) if nh > 1 else "")
        if chg:
            s_ += ("+" if chg > 0 else "-") + (str(abs(chg)) if abs(chg) > 1 else "")
        return s_ + "]"

    # 1) visita in profondita': albero e chiusure d'anello
    start = min(comp, key=lambda a: (len(adj[a]) != 1, len(adj[a])))
    order, parent, children, closures = [], {start: None}, {a: [] for a in comp}, []
    seen_e = set()
    st = [(start, None)]
    visited = set()
    while st:
        a, par = st.pop()
        if a in visited:
            continue
        visited.add(a)
        parent[a] = par
        if par is not None:
            children[par].append(a)
            seen_e.add(frozenset((a, par)))
        order.append(a)
        for nb, o in reversed(adj[a]):
            if nb not in visited:
                st.append((nb, a))
    # chiusure: legami che non fanno parte dell'albero
    pos = {a: i for i, a in enumerate(order)}
    for b in bonds:
        if b[0] in idx and b[1] in idx:
            e = frozenset((b[0], b[1]))
            if e in seen_e:
                continue
            seen_e.add(e)
            u, v = sorted((b[0], b[1]), key=lambda x: pos[x])
            closures.append((u, v, b[2]))
    opens = {a: [] for a in comp}
    closes = {a: [] for a in comp}
    for k, (u, v, o) in enumerate(closures):
        opens[u].append(k)
        closes[v].append(k)
    # 2) scrittura (iterativa, rispettando l'ordine della visita)
    digit_of, free, out = {}, list(range(1, 100)), []

    def dig(n_):
        return str(n_) if n_ < 10 else "%" + str(n_)

    def emit(a):
        parts = [asym(a)]
        for k in closes[a]:
            u, v, o = closures[k]
            d = digit_of.pop(k)
            parts.append(bsym(o, u, v) + dig(d))
            free.append(d)
            free.sort()
        for k in opens[a]:
            d = free.pop(0)
            digit_of[k] = d
            u, v, o = closures[k]
            parts.append(bsym(o, u, v) + dig(d))
        return "".join(parts)

    border = {}
    for a in comp:
        for nb, o in adj[a]:
            border[(a, nb)] = o
    # rifaccio la visita in ordine: per ogni atomo i figli (tutti tranne l'ultimo fra parentesi)
    res = []
    stack = [("atom", start)]
    while stack:
        kind, x = stack.pop()
        if kind == "txt":
            res.append(x)
            continue
        res.append(emit(x))
        kids = children[x]
        items = []
        for i, c in enumerate(kids):
            bs = bsym(border[(x, c)], x, c)
            if i < len(kids) - 1:
                items.append([("txt", "(" + bs), ("atom", c), ("txt", ")")])
            else:
                items.append([("txt", bs), ("atom", c)])
        for grp in reversed(items):
            for it in reversed(grp):
                stack.append(it)
    # l'ordine della seconda visita deve coincidere con la prima per le chiusure d'anello
    return "".join(res)


def _formula(atoms, bonds, comp):
    cnt = {}
    adj = {a: [] for a in comp}
    for b in bonds:
        if b[0] in adj and b[1] in adj:
            adj[b[0]].append(b[2])
            adj[b[1]].append(b[2])
    for a in comp:
        at = atoms[a]
        el = at["el"]
        cnt[el] = cnt.get(el, 0) + 1
        arom = any(o == 1.5 for o in adj[a])
        hh = at.get("h") if at.get("h") is not None else _default_h(el, at.get("chg") or 0, sum(adj[a]), arom)
        if hh:
            cnt["H"] = cnt.get("H", 0) + hh
    keys = (["C", "H"] if "C" in cnt else []) + sorted(k for k in cnt if k not in (("C", "H") if "C" in cnt else ()))
    q = sum(atoms[a].get("chg") or 0 for a in comp)
    return "".join(k + (str(cnt[k]) if cnt[k] > 1 else "") for k in keys) + ("" if not q else (str(abs(q)) if abs(q) > 1 else "") + ("+" if q > 0 else "-"))


def _roles(root, atoms, owner, comps):
    """Ruolo di ogni molecola: dallo schema di reazione salvato da ChemDraw, altrimenti dalla posizione delle frecce."""
    roles = ["unknown"] * len(comps)
    steps = [o for o in _walk(root) if o.tag == "step"]
    if steps:
        rset, pset, aset = set(), set(), set()
        for st in steps:
            rset.update(st.a.get("reactants", []))
            pset.update(st.a.get("products", []))
            aset.update(st.a.get("above", []) + st.a.get("below", []))
        for i, c in enumerate(comps):
            fr = set()
            for a in c:
                fr |= owner.get(a) or frozenset()
            if fr & pset and fr & rset:
                roles[i] = "intermediate"
            elif fr & pset:
                roles[i] = "product"
            elif fr & rset:
                roles[i] = "reactant"
            elif fr & aset:
                roles[i] = "reagent"
        if any(r != "unknown" for r in roles):
            return roles
    arrows = []
    for o in _walk(root):
        if o.tag in ("graphic", "arrow") and o.a.get("arrow"):
            if o.a.get("ht"):
                (hx, hy), (tx_, ty) = o.a["ht"]
                arrows.append((min(hx, tx_), max(hx, tx_), (hy + ty) / 2, hx >= tx_))
            elif o.a.get("bbox"):
                l, t, r, b = o.a["bbox"]
                if (r - l) > 2 * max(b - t, 1):
                    arrows.append((l, r, (t + b) / 2, True))
    if not arrows:
        return roles
    for i, c in enumerate(comps):
        ps = [atoms[a]["p"] for a in c if atoms[a].get("p")]
        if not ps:
            continue
        cx = sum(p[0] for p in ps) / len(ps)
        cy = sum(p[1] for p in ps) / len(ps)
        left = [ar for ar in arrows if ar[1] <= cx]
        right = [ar for ar in arrows if ar[0] >= cx]
        over = [ar for ar in arrows if ar[0] < cx < ar[1]]
        if over:
            roles[i] = "reagent"
        elif right and not left:
            roles[i] = "reactant"
        elif left and not right:
            roles[i] = "product"
        elif left and right:
            roles[i] = "intermediate"
    return roles


def parse_molfile(text):
    """Molfile V2000 (anche il primo record di un SDF) -> atomi e legami."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    mols, i = [], 0
    while i + 3 < len(lines):
        cl = lines[i + 3]
        if "V3000" in cl:
            raise RuntimeError("File .mol V3000 non ancora supportato: salvalo come V2000.")
        try:
            na, nb = int(cl[0:3]), int(cl[3:6])
        except Exception:
            break
        atoms, bonds = {}, []
        for k in range(na):
            ln = lines[i + 4 + k]
            el = ln[31:34].strip() or "C"
            ccc = ln[36:39].strip()
            chg = {"1": 3, "2": 2, "3": 1, "5": -1, "6": -2, "7": -3}.get(ccc, 0)
            try:
                p = (float(ln[0:10]), -float(ln[10:20]))
            except Exception:
                p = None
            atoms[str(k + 1)] = {"el": el if el in EL_NUM else "*", "chg": chg, "h": None, "iso": None, "p": p}
        for k in range(nb):
            ln = lines[i + 4 + na + k]
            a, b, t = ln[0:3].strip(), ln[3:6].strip(), ln[6:9].strip()
            bonds.append([a, b, {"1": 1.0, "2": 2.0, "3": 3.0, "4": 1.5}.get(t, 1.0)])
        j = i + 4 + na + nb
        chg_seen = False
        while j < len(lines) and not lines[j].startswith("M  END"):
            ln = lines[j]
            if ln.startswith("M  CHG") or ln.startswith("M  ISO"):
                vals = ln[6:].split()
                if not chg_seen and ln.startswith("M  CHG"):
                    for v in atoms.values():
                        v["chg"] = 0
                    chg_seen = True
                for q in range(int(vals[0])):
                    an, val = vals[1 + 2 * q], int(vals[2 + 2 * q])
                    if an in atoms:
                        atoms[an]["chg" if ln.startswith("M  CHG") else "iso"] = val
            j += 1
        mols.append((atoms, bonds))
        while j < len(lines) and not lines[j].startswith("$$$$"):
            j += 1
        i = j + 1
        if j >= len(lines):
            break
    return mols


def _own_structures(name, data):
    """Molecole contenute in un file ChemDraw/MOL/SDF: [{smiles, formula, role, problem}]."""
    ext = os.path.splitext(name)[1].lower()
    out = []
    if ext in (".mol", ".sdf", ".sd"):
        for atoms, bonds in parse_molfile(data.decode("utf-8", "replace")):
            for comp in _components(atoms, bonds):
                if len(comp) == 1 and atoms[comp[0]]["el"] == "H":
                    continue
                out.append({"smiles": mol_smiles(atoms, bonds, comp), "formula": _formula(atoms, bonds, comp), "role": "unknown",
                            "problem": "gruppo generico" if any(atoms[a]["el"] == "*" for a in comp) else ""})
        return out
    if ext == ".cdxml" or data.lstrip()[:5] in (b"<?xml", b"<CDXM", b"<!DOC"):
        root = _cdxml_tree(data)
    elif b"VjCD0100" in data[:64]:
        root = _cdx_tree(data)
    else:
        raise RuntimeError("Formato non riconosciuto: %s" % name)
    atoms, bonds, owner, problems = _graph_from_tree(root)
    comps = [c for c in _components(atoms, bonds) if not (len(c) == 1 and atoms[c[0]]["el"] in ("H", "*"))]
    roles = _roles(root, atoms, owner, comps)
    for c, r in zip(comps, roles):
        out.append({"smiles": mol_smiles(atoms, bonds, c), "formula": _formula(atoms, bonds, c), "role": r,
                    "problem": "contiene un gruppo generico o un'abbreviazione non espansa (in ChemDraw: tasto destro → Expand Label)"
                    if any(atoms[a]["el"] == "*" for a in c) else ""})
    return out


# --- RDKit (facoltativo): se c'e' legge ChemDraw con la libreria ufficiale e disegna le molecole
_RD = {}


def rdkit_chem():
    if "Chem" not in _RD:
        try:
            import site
            up = site.getusersitepackages()
            if os.path.isdir(up) and up not in sys.path:
                site.addsitedir(up)
        except Exception:
            pass
        try:
            import importlib
            importlib.invalidate_caches()
            from rdkit import Chem, RDLogger
            RDLogger.DisableLog("rdApp.*")
            _RD["Chem"] = Chem
        except Exception:
            _RD["Chem"] = None
    return _RD["Chem"]


def _rd_formula(m):
    try:
        from rdkit.Chem import rdMolDescriptors
        return rdMolDescriptors.CalcMolFormula(m)
    except Exception:
        return ""


def _rd_structures(name, data):
    """Lettura con RDKit (ChemDraw .cdx/.cdxml, .mol): None se RDKit non c'e' o non riesce."""
    Chem = rdkit_chem()
    if not Chem:
        return None
    ext = os.path.splitext(name)[1].lower()
    out = []
    tmpd = tempfile.mkdtemp(prefix="diario-rd-")
    try:
        path = os.path.join(tmpd, "f" + ext)
        with open(path, "wb") as f:
            f.write(data)
        if ext in (".cdx", ".cdxml"):
            try:
                from rdkit.Chem import rdChemDraw
                ok = Chem.HasChemDrawCDXSupport() if hasattr(Chem, "HasChemDrawCDXSupport") else False
            except Exception:
                rdChemDraw, ok = None, False
            if ok:
                try:
                    for rx in rdChemDraw.ReactionsFromChemDrawFile(path) or []:
                        for role, mols in (("reactant", rx.GetReactants()), ("reagent", rx.GetAgents()), ("product", rx.GetProducts())):
                            for m in mols:
                                out.append({"smiles": Chem.MolToSmiles(m), "formula": _rd_formula(m), "role": role, "problem": ""})
                except Exception:
                    out = []
                if not out:
                    try:
                        for m in rdChemDraw.MolsFromChemDrawFile(path) or []:
                            if m is not None:
                                for fr in Chem.GetMolFrags(m, asMols=True):
                                    out.append({"smiles": Chem.MolToSmiles(fr), "formula": _rd_formula(fr), "role": "unknown", "problem": ""})
                    except Exception:
                        pass
            elif ext == ".cdxml" and hasattr(Chem, "MolsFromCDXMLFile"):
                try:
                    for m in Chem.MolsFromCDXMLFile(path) or []:
                        if m is not None:
                            out.append({"smiles": Chem.MolToSmiles(m), "formula": _rd_formula(m), "role": "unknown", "problem": ""})
                except Exception:
                    pass
        elif ext in (".mol", ".sdf", ".sd"):
            try:
                for m in Chem.SDMolSupplier(path):
                    if m is not None:
                        for fr in Chem.GetMolFrags(m, asMols=True):
                            out.append({"smiles": Chem.MolToSmiles(fr), "formula": _rd_formula(fr), "role": "unknown", "problem": ""})
            except Exception:
                pass
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)
    out = [o for o in out if o["smiles"] and o["smiles"] not in ("[H]", "")]
    return out or None


def structures_from_file(name, data):
    """Molecole di un file ChemDraw (.cdx, .cdxml, anche dagli appunti) o .mol/.sdf. Uso il lettore del Diario
    e, se installato, RDKit (libreria ufficiale di ChemDraw): vince la lettura piu' completa."""
    own, err = None, None
    try:
        own = _own_structures(name, data)
    except Exception as ex:
        err = ex
    rd = None
    if not own or (all(m["role"] == "unknown" for m in own) and not any(m["problem"] for m in own)):
        rd = _rd_structures(name, data)
    if rd:
        if own:      # i ruoli dalla freccia del mio lettore, se RDKit non li ha
            roles = {}
            for m in own:
                if m["role"] != "unknown":
                    roles.setdefault(m["formula"], m["role"])
            for m in rd:
                if m["role"] == "unknown" and m["formula"] in roles:
                    m["role"] = roles[m["formula"]]
        good_own = [m for m in (own or []) if not m["problem"]]
        if len(rd) >= len(good_own):
            return rd
    if own is None:
        raise err if err else RuntimeError("Formato non riconosciuto: %s" % name)
    return own


def rdkit_svg(smiles, w=300, h=220):
    Chem = rdkit_chem()
    if not Chem:
        return ""
    try:
        from rdkit.Chem.Draw import rdMolDraw2D
        from rdkit.Chem import rdDepictor
        m = Chem.MolFromSmiles(smiles)
        if m is None:
            return ""
        rdDepictor.Compute2DCoords(m)
        d = rdMolDraw2D.MolDraw2DSVG(w, h)
        o = d.drawOptions()
        o.clearBackground = False
        o.bondLineWidth = 1.6
        o.fixedBondLength = 26
        d.DrawMolecule(m)
        d.FinishDrawing()
        return re.sub(r"<\?xml[^>]*>\s*", "", d.GetDrawingText())
    except Exception:
        return ""


def api_mol_svgs(d):
    out = {}
    for x in (d.get("smiles") or [])[:120]:
        x = s(x)
        if x and x not in out:
            svg = rdkit_svg(x)
            if svg:
                out[x] = svg
    return {"svgs": out}


def api_rdkit_status(d):
    Chem = rdkit_chem()
    if not Chem:
        return {"ok": False}
    try:
        import rdkit
        ver = rdkit.__version__
    except Exception:
        ver = ""
    cdx = False
    try:
        cdx = bool(Chem.HasChemDrawCDXSupport())
    except Exception:
        pass
    return {"ok": True, "version": ver, "cdx": cdx}


def api_rdkit_install(d):
    """Installa RDKit (circa 30 MB) per l'utente, senza permessi da amministratore."""
    cmd = [sys.executable, "-m", "pip", "install", "--user", "--upgrade", "--disable-pip-version-check", "rdkit"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if p.returncode != 0 and "externally-managed" in (p.stderr + p.stdout):
            p = subprocess.run(cmd + ["--break-system-packages"], capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        raise RuntimeError("L'installazione di RDKit ci mette troppo: riprova con una connessione piu' veloce.")
    except OSError as ex:
        raise RuntimeError("Non riesco a eseguire pip: %s" % ex)
    _RD.pop("Chem", None)
    st = api_rdkit_status({})
    if not st["ok"]:
        tail = (p.stderr or p.stdout or "").strip().splitlines()[-3:]
        raise RuntimeError("RDKit non si e' installato. " + " ".join(tail))
    return st


# --- Servizi online (PubChem, PubMed): tutto passa da curl come le chiamate AI
PUG = "https://pubchem.ncbi.nlm.nih.gov/rest/pug"
PUG_PROPS = "IUPACName,MolecularFormula,MolecularWeight,InChIKey,IsomericSMILES,Title"
_net_lock = threading.Lock()
_net_last = [0.0]


def http_get(url, form=None, timeout=45, who="PubChem"):
    """GET (o POST con un form urlencoded) e ritorna (codice HTTP, testo)."""
    if any(c in url for c in '"\\\n\r'):
        raise RuntimeError("Indirizzo non valido.")
    with _net_lock:                       # PubChem chiede al massimo 5 richieste al secondo
        wait = 0.25 - (time.time() - _net_last[0])
        if wait > 0:
            time.sleep(wait)
        _net_last[0] = time.time()
    tmp = None
    try:
        lines = ['url = "%s"' % url, "silent", "show-error", "location", "max-time = %d" % timeout,
                 'write-out = "\\n%{http_code}"', 'user-agent = "DiarioDelRicercatore/%s"' % APP_VERSION]
        if form is not None:
            with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
                tf.write(urllib.parse.urlencode(form))
                tmp = tf.name
            lines.append('data-binary = "@%s"' % tmp.replace("\\", "/"))
            lines.append('header = "Content-Type: application/x-www-form-urlencoded"')
        p = subprocess.run(["curl", "-K", "-"], input="\n".join(lines), capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout + 20)
    except FileNotFoundError:
        raise RuntimeError("curl non trovato sul sistema.")
    except subprocess.TimeoutExpired:
        raise RuntimeError("%s non ha risposto in tempo." % who)
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)
    if p.returncode != 0:
        raise RuntimeError("Connessione a %s fallita (serve internet): %s" % (who, p.stderr.strip() or "errore di rete"))
    body, _, code = p.stdout.rpartition("\n")
    try:
        return int(code), body
    except ValueError:
        return 0, p.stdout


def _cache_get(key, max_age=30 * 86400):
    con = db()
    try:
        con.execute("CREATE TABLE IF NOT EXISTS chem_cache(k TEXT PRIMARY KEY, v TEXT, t REAL)")
        r = con.execute("SELECT v,t FROM chem_cache WHERE k=?", (key,)).fetchone()
        return json.loads(r["v"]) if r and time.time() - r["t"] < max_age else None
    finally:
        con.close()


def _cache_put(key, val):
    con = db()
    con.execute("CREATE TABLE IF NOT EXISTS chem_cache(k TEXT PRIMARY KEY, v TEXT, t REAL)")
    con.execute("INSERT OR REPLACE INTO chem_cache(k,v,t) VALUES(?,?,?)", (key, json.dumps(val), time.time()))
    con.commit()
    con.close()


def _pug_json(path, form=None):
    code, body = http_get(PUG + path, form)
    try:
        js = json.loads(body) if body.strip() else {}
    except Exception:
        js = {}
    if code == 503 or "ServerBusy" in body:
        time.sleep(1.5)
        code, body = http_get(PUG + path, form)
        js = json.loads(body) if body.strip().startswith("{") else {}
    return code, js


def pubchem_lookup(name=None, smiles=None):
    """Identita' di una sostanza su PubChem: nome IUPAC, formula, CID. Molecola nuova -> novel=True."""
    key = "id:" + ("n:" + name.strip().lower() if name else "s:" + smiles.strip())
    hit = _cache_get(key)
    if hit is not None:
        return hit
    if name:
        code, js = _pug_json("/compound/name/property/%s/JSON" % PUG_PROPS, {"name": name.strip()})
    else:
        code, js = _pug_json("/compound/smiles/property/%s/JSON" % PUG_PROPS, {"smiles": smiles.strip()})
    props = ((js.get("PropertyTable") or {}).get("Properties") or [])
    fault = (js.get("Fault") or {}).get("Code", "")
    if props and props[0].get("CID"):
        p = props[0]
        res = {"found": True, "cid": p.get("CID"), "iupac": p.get("IUPACName", ""), "formula": p.get("MolecularFormula", ""),
               "mw": p.get("MolecularWeight", ""), "inchikey": p.get("InChIKey", ""),
               "smiles": p.get("SMILES") or p.get("IsomericSMILES") or p.get("CanonicalSMILES") or p.get("ConnectivitySMILES") or (smiles or ""),
               "title": p.get("Title", "")}
    elif "BadRequest" in fault and smiles:
        res = {"found": False, "invalid": True, "smiles": smiles}
    elif code in (200, 404) or "NotFound" in fault or (props and not props[0].get("CID")):
        res = {"found": False, "novel": bool(smiles), "smiles": smiles or ""}
    else:
        raise RuntimeError("PubChem non risponde (codice %s). Riprova fra poco." % code)
    _cache_put(key, res)
    return res


def pubchem_similar(smiles, n=5):
    key = "sim:" + smiles
    hit = _cache_get(key)
    if hit is not None:
        return hit
    code, js = _pug_json("/compound/fastsimilarity_2d/smiles/property/%s/JSON?Threshold=90&MaxRecords=%d" % (PUG_PROPS, n),
                         {"smiles": smiles})
    props = ((js.get("PropertyTable") or {}).get("Properties") or [])
    res = [{"cid": p.get("CID"), "iupac": p.get("IUPACName", ""), "title": p.get("Title", ""), "formula": p.get("MolecularFormula", "")}
           for p in props if p.get("CID")]
    _cache_put(key, res)
    return res


def pubchem_xrefs(cid, kind):
    """PubMedID o PatentID collegati a un composto (fino a 60000)."""
    key = "x:%s:%s" % (kind, cid)
    hit = _cache_get(key, 14 * 86400)
    if hit is not None:
        return hit
    code, js = _pug_json("/compound/cid/%s/xrefs/%s/JSON" % (int(cid), kind))
    info = ((js.get("InformationList") or {}).get("Information") or [{}])[0]
    ids = [str(x) for x in (info.get(kind) or [])][:60000]
    _cache_put(key, ids)
    return ids


def pubmed_summaries(pmids):
    if not pmids:
        return {}
    code, body = http_get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=pubmed&retmode=json&id=" + ",".join(pmids[:40]),
                          who="PubMed")
    try:
        res = json.loads(body).get("result") or {}
    except Exception:
        return {}
    out = {}
    for pid in pmids:
        r = res.get(pid) or {}
        if not r:
            continue
        au = [a.get("name", "") for a in (r.get("authors") or [])[:3]]
        doi = ""
        for a in r.get("articleids") or []:
            if a.get("idtype") == "doi":
                doi = a.get("value", "")
        out[pid] = {"title": r.get("title", ""), "journal": r.get("source", ""), "year": (r.get("pubdate") or "")[:4],
                    "authors": ", ".join(au) + (" et al." if len(r.get("authors") or []) > 3 else ""), "doi": doi}
    return out


def _norm_name(t):
    return re.sub(r"[\s\-_,()\[\]{}'′]+", "", s(t).lower())


def _chem_table(con):
    con.execute("CREATE TABLE IF NOT EXISTS chem_ids(exp_id INTEGER, role TEXT, name TEXT, iupac TEXT, inchikey TEXT, smiles TEXT, cid INTEGER)")


# --- API
def api_chem_detect(d):
    """Sostanze gia' presenti nell'esperimento: tabella reagenti, file ChemDraw/MOL allegati, immagini."""
    eid = int(d["id"])
    con = db()
    items, images, notes = [], [], []
    for r in con.execute("SELECT * FROM datasets WHERE exp_id=? AND kind='reag'", (eid,)).fetchall():
        try:
            rows = (json.loads(r["payload"]).get("state") or {}).get("rows") or []
        except Exception:
            rows = []
        for row in rows:
            nm = s(row.get("name")).strip()
            if nm:
                items.append({"name": nm, "smiles": "", "role": row.get("role") or "Reagente", "src": "tabella «%s»" % r["title"]})
    atts = con.execute("SELECT id, filename, path FROM attachments WHERE exp_id=? ORDER BY id", (eid,)).fetchall()
    _chem_table(con)
    saved = [dict(x) for x in con.execute("SELECT role,name,iupac,inchikey,smiles,cid FROM chem_ids WHERE exp_id=?", (eid,)).fetchall()]
    con.close()
    # solo i file con strutture: ChemDraw e «Disegna molecola». Le immagini che hanno accanto il loro file di
    # struttura (stesso nome) sono doppioni; grafici e TLC del Diario non c'entrano.
    struct_stems = set(os.path.splitext(a["filename"])[0].lower() for a in atts
                       if os.path.splitext(a["filename"])[1].lower() in (".cdxml", ".cdx", ".mol", ".sdf"))
    for a in atts:
        stem, ext = os.path.splitext(a["filename"])
        ext = ext.lower()
        if ext in IMG_EXT:
            low = stem.lower()
            if low in struct_stems or low.startswith("grafico-"):
                continue
            images.append({"id": a["id"], "filename": a["filename"], "struct": low.startswith("chemdraw-")})
            continue
        if ext in (".cdxml", ".cdx", ".mol", ".sdf"):
            try:
                with open(a["path"], "rb") as f:
                    mols = structures_from_file(a["filename"], f.read())
                for m in mols:
                    items.append({"name": "", "smiles": m["smiles"], "formula": m["formula"], "role": ROLE_IT.get(m["role"], ""),
                                  "src": a["filename"], "problem": m["problem"]})
                if not mols:
                    notes.append("%s: nessuna struttura trovata." % a["filename"])
            except Exception as ex:
                notes.append("%s: non riesco a leggerlo (%s)." % (a["filename"], ex))
        elif ext in (".cd", ".c3xml"):
            notes.append("%s: formato ChemDraw vecchio, salvalo come .cdxml per leggerne le strutture." % a["filename"])
    # tolgo i doppioni (stesso SMILES da piu' file)
    seen, uniq = set(), []
    for it in items:
        k = (it.get("smiles") or _norm_name(it.get("name")), it.get("role"))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(it)
    for sv in saved:     # quelle riconosciute in una ricerca precedente (per esempio lette dall'AI da un'immagine)
        if not any((sv["smiles"] and sv["smiles"] == it.get("smiles")) or (sv["name"] and _norm_name(sv["name"]) == _norm_name(it.get("name")))
                   for it in uniq):
            uniq.append({"name": sv["name"] or "", "smiles": sv["smiles"] or "", "role": sv["role"] or "", "src": "ricerca precedente"})
    return {"items": uniq, "images": images, "notes": notes}


def api_chem_identify(d):
    name, smi = s(d.get("name")).strip(), s(d.get("smiles")).strip()
    if not name and not smi:
        raise RuntimeError("Scrivi un nome o uno SMILES.")
    if len(name) > 300 or len(smi) > 2000:
        raise RuntimeError("Testo troppo lungo.")
    looks_smiles = smi or (re.match(r"^[A-Za-z0-9@+\-\[\]\(\)=#$%/\\.:*]+$", name) and re.search(r"[=#()\[\]]|[a-z][0-9]|^[CNOcno]{3,}", name)
                           and " " not in name)
    if looks_smiles:
        r = pubchem_lookup(smiles=smi or name)
        if not r.get("found") and name and not smi:
            r2 = pubchem_lookup(name=name)
            if r2.get("found"):
                return r2
        return r
    r = pubchem_lookup(name=name)
    return r


VISION_PROMPT = ("Look at this image from a chemistry lab notebook. Identify every chemical structure drawn in it "
                 "(skeletal formulas, reaction schemes). Expand abbreviations (Me, Et, Ph, Bn, Boc, Ts, Ac, etc.). "
                 "Use the arrows to decide the role: molecules before the arrow are reactants, after the arrow products, "
                 "reagents/catalysts/solvents written over or under the arrow are reagents. "
                 "Answer ONLY with JSON, no prose: {\"molecules\": [{\"smiles\": \"...\", \"role\": \"reactant|product|reagent|unknown\", "
                 "\"label\": \"compound label or name written in the image, if any\"}]}. "
                 "If a structure is unreadable, skip it. Never invent structures that are not drawn.")


def ask_vision(engine, b64, mime):
    if engine == "gemini":
        key = get_gemini_key()
        if not key:
            raise RuntimeError("NOKEY:gemini")
        check_key_chars(key)
        model = gemini_model(key)
        out = curl_json("%s/models/%s:generateContent" % (GEMINI_BASE, model),
                        {"x-goog-api-key": key, "content-type": "application/json"},
                        {"contents": [{"role": "user", "parts": [{"inline_data": {"mime_type": mime, "data": b64}}, {"text": VISION_PROMPT}]}],
                         "generationConfig": {"temperature": 0.1}}, who="Gemini")
        if out.get("error"):
            raise gemini_error(out, key)
        cands = out.get("candidates") or []
        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
        return "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
    key = get_api_key()
    if not key:
        raise RuntimeError("NOKEY:claude")
    check_key_chars(key)
    out = curl_json(ANTHROPIC_URL, {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                    {"model": MODEL, "max_tokens": 2000,
                     "messages": [{"role": "user", "content": [
                         {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}},
                         {"type": "text", "text": VISION_PROMPT}]}]}, who="Claude")
    if out.get("type") == "error":
        raise RuntimeError("Errore API Claude: " + (out.get("error") or {}).get("message", "errore API"))
    return "".join(b.get("text", "") for b in out.get("content", []) if isinstance(b, dict))


def api_chem_image(d):
    """Legge le strutture da un'immagine con l'AI (Claude o Gemini) e le controlla su PubChem."""
    b64 = s(d.get("image"))
    mime = s(d.get("mime")) or "image/jpeg"
    if mime not in ("image/jpeg", "image/png") or not b64 or len(b64) > 7000000:
        raise RuntimeError("Immagine non valida o troppo grande.")
    text = ask_vision(s(d.get("engine")) or "claude", b64, mime)
    m = re.search(r"\{.*\}", text, re.S)
    try:
        mols = json.loads(m.group(0)).get("molecules") or [] if m else []
    except Exception:
        mols = []
    out = []
    for mo in mols[:20]:
        smi = s(mo.get("smiles")).strip()
        if not smi or len(smi) > 1000:
            continue
        out.append({"name": s(mo.get("label")).strip()[:80], "smiles": smi,
                    "role": ROLE_IT.get(s(mo.get("role")), ""), "src": "immagine (letta dall'AI: controlla)"})
    if not out:
        raise RuntimeError("L'AI non ha riconosciuto strutture in questa immagine.")
    return {"items": out}


def _local_matches(con, eid, subs):
    """Esperimenti del Diario con le stesse sostanze (per InChIKey, SMILES o nome)."""
    _chem_table(con)
    keys = {}
    for i, sb in enumerate(subs):
        for k in (sb.get("inchikey"), sb.get("smiles")):
            if k:
                keys.setdefault(("k", k), set()).add(i)
        for nm in (sb.get("name"), sb.get("title"), sb.get("iupac")):
            if nm and len(_norm_name(nm)) >= 4:
                keys.setdefault(("n", _norm_name(nm)), set()).add(i)
    hits = {}

    def add(xid, i):
        hits.setdefault(xid, set()).add(i)
    for r in con.execute("SELECT exp_id, inchikey, smiles, name, iupac FROM chem_ids WHERE exp_id<>?", (eid,)).fetchall():
        for k in (r["inchikey"], r["smiles"]):
            for i in keys.get(("k", k), ()) if k else ():
                add(r["exp_id"], i)
        for nm in (r["name"], r["iupac"]):
            for i in keys.get(("n", _norm_name(nm)), ()) if nm else ():
                add(r["exp_id"], i)
    for r in con.execute("SELECT exp_id, payload FROM datasets WHERE kind='reag' AND exp_id<>?", (eid,)).fetchall():
        try:
            rows = (json.loads(r["payload"]).get("state") or {}).get("rows") or []
        except Exception:
            continue
        for row in rows:
            for i in keys.get(("n", _norm_name(row.get("name"))), ()):
                add(r["exp_id"], i)
    names = [(i, sb.get("name") or sb.get("title")) for i, sb in enumerate(subs) if (sb.get("name") or sb.get("title")) and len(s(sb.get("name") or sb.get("title"))) >= 4]
    if names:
        for r in con.execute("SELECT id, name, obiettivo, procedura, risultati, note FROM experiments WHERE id<>?", (eid,)).fetchall():
            blob = " ".join(s(r[k]) for k in ("name", "obiettivo", "procedura", "risultati", "note")).lower()
            for i, nm in names:
                if re.search(r"(?<![\w])" + re.escape(nm.lower()) + r"(?![\w])", blob):
                    add(r["id"], i)
    prod = {i for i, sb in enumerate(subs) if sb.get("role") == "Prodotto"}
    reac = {i for i, sb in enumerate(subs) if sb.get("role") in ("Reagente", "Catalizzatore / additivo", "")}
    out = []
    for xid, idx in hits.items():
        row = con.execute("SELECT id, name, date, project FROM experiments WHERE id=?", (xid,)).fetchone()
        if not row:
            continue
        same = bool((prod & idx) and (reac & idx))
        out.append({"id": xid, "name": row["name"] or "(senza titolo)", "date": row["date"] or "", "project": row["project"] or "",
                    "shared": [subs[i].get("title") or subs[i].get("name") or subs[i].get("smiles") for i in sorted(idx)],
                    "same": same, "score": len(idx) + (5 if same else 0)})
    out.sort(key=lambda x: -x["score"])
    return out[:25]


def api_chem_search(d):
    eid = int(d["id"])
    subs = []
    for sb in (d.get("items") or [])[:30]:
        sb = {k: sb.get(k) for k in ("name", "smiles", "role", "cid", "iupac", "inchikey", "title", "similar")}
        if sb.get("name") or sb.get("smiles") or sb.get("cid"):
            subs.append(sb)
    if not subs:
        raise RuntimeError("Aggiungi almeno una sostanza.")
    con = db()
    _chem_table(con)
    con.execute("DELETE FROM chem_ids WHERE exp_id=?", (eid,))
    for sb in subs:
        con.execute("INSERT INTO chem_ids(exp_id,role,name,iupac,inchikey,smiles,cid) VALUES(?,?,?,?,?,?,?)",
                    (eid, s(sb.get("role")), s(sb.get("name")), s(sb.get("iupac")), s(sb.get("inchikey")), s(sb.get("smiles")),
                     int(sb["cid"]) if sb.get("cid") else None))
    con.commit()
    local = _local_matches(con, eid, subs)
    con.close()
    res = {"local": local, "articles": [], "patents": [], "notes": [], "similar_used": []}
    if d.get("local_only"):
        return res
    key_roles = ("Prodotto", "Reagente", "Catalizzatore / additivo", "Intermedio", "")
    main = [sb for sb in subs if sb.get("role") in key_roles and sb.get("role") != "Solvente"]
    prods = [sb for sb in main if sb.get("role") == "Prodotto"]
    reacs = [sb for sb in main if sb.get("role") != "Prodotto"]
    # il prodotto non e' in PubChem: uso le molecole piu' simili (reazione simile)
    for sb in prods:
        if not sb.get("cid") and sb.get("smiles"):
            try:
                sim = pubchem_similar(sb["smiles"])
            except Exception:
                sim = []
            if sim:
                sb["sim_cids"] = [x["cid"] for x in sim]
                res["similar_used"].append({"of": sb.get("name") or sb.get("smiles"), "similar": sim})
    for kind, label in (("PubMedID", "articles"), ("PatentID", "patents")):
        sets = []
        for sb in main:
            cids = [sb["cid"]] if sb.get("cid") else (sb.get("sim_cids") or [])
            ids = set()
            for c in cids[:5]:
                try:
                    ids.update(pubchem_xrefs(c, kind))
                except Exception as ex:
                    res["notes"].append(str(ex))
            sets.append((sb, ids, not sb.get("cid")))
        if not any(x[1] for x in sets):
            continue
        common = [x for x in sets if 0 < len(x[1]) <= 50000]
        too = [x[0].get("title") or x[0].get("name") for x in sets if len(x[1]) > 50000]
        if too and kind == "PubMedID":
            res["notes"].append("Sostanze troppo comuni, ignorate nel confronto: " + ", ".join(t for t in too if t) + ".")
        score = {}          # id -> (quante sostanze lo citano, 1 se passa da una molecola simile)
        pset = [x for x in common if x[0].get("role") == "Prodotto"]
        rset = [x for x in common if x[0].get("role") != "Prodotto"]
        if pset:
            for sb, ids, sim in pset:
                for i in ids:
                    n_ = sum(1 for _, rids, _ in rset if i in rids)
                    if n_ or not rset:
                        cand = (n_ + 1, 1 if sim else 0)
                        old = score.get(i)
                        if not old or (cand[0], -cand[1]) > (old[0], -old[1]):
                            score[i] = cand
        elif len(rset) >= 2:
            for sb, ids, sim in rset:
                for i in ids:
                    score[i] = (score.get(i, (0, 0))[0] + 1, 0)
            score = {i: v for i, v in score.items() if v[0] >= 2}
        best = sorted(score, key=lambda i: (-score[i][0], score[i][1], -int(re.sub(r"\D", "", i) or 0)))[:25]
        full = 1 + len(rset)
        if label == "articles":
            info = pubmed_summaries(best) if best else {}
            for i in best:
                it = info.get(i, {"title": "PubMed " + i})
                it.update({"pmid": i, "url": "https://pubmed.ncbi.nlm.nih.gov/%s/" % i, "match": score[i][0] >= full and bool(pset) and not score[i][1],
                           "similar": bool(score[i][1]), "n": score[i][0]})
                res["articles"].append(it)
        else:
            for i in best[:15]:
                res["patents"].append({"id": i, "url": "https://patents.google.com/patent/%s/" % i.replace("-", ""),
                                       "match": score[i][0] >= full and bool(pset) and not score[i][1],
                                       "similar": bool(score[i][1]), "n": score[i][0]})
    return res


# ---------------- Schema di sintesi e presentazione PowerPoint (con l'AI) ----------------
def _select_exps(con, d):
    """Esperimenti di un gruppo (con i sottogruppi) o di un progetto, in ordine di data."""
    if d.get("group_id") is not None:
        gid = int(d["group_id"])
        g = con.execute("SELECT name FROM exp_groups WHERE id=?", (gid,)).fetchone()
        if not g:
            raise RuntimeError("Gruppo non trovato.")
        ids = [gid] + sorted(group_descendants(con, gid))
        rows = con.execute("SELECT * FROM experiments WHERE group_id IN (%s)" % ",".join("?" * len(ids)), ids).fetchall()
        title = " / ".join(group_parts(con, gid))
    else:
        proj = s(d.get("project")).strip()
        if not proj:
            raise RuntimeError("Scegli un gruppo o un progetto.")
        rows = con.execute("SELECT * FROM experiments WHERE project=?", (proj,)).fetchall()
        title = proj
    if not rows:
        raise RuntimeError("Non ci sono esperimenti in questo gruppo o progetto.")

    def dkey(r):
        m = re.match(r"^\s*(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})", s(r["date"]))
        if m:
            y = int(m.group(3))
            y += 2000 if y < 100 else 0
            return (y, int(m.group(2)), int(m.group(1)), r["id"])
        return (9999, 0, 0, r["id"])
    return title, sorted(rows, key=dkey)


def _cut(t, n):
    t = re.sub(r"\s+", " ", s(t)).strip()
    return t if len(t) <= n else t[:n - 1].rstrip() + "…"


def _struct_images(atts):
    """Immagini che mostrano strutture: PNG del «Disegna molecola», di ChemDraw incollato, o con accanto un file ChemDraw."""
    stems = set(os.path.splitext(a["filename"])[0].lower() for a in atts
                if os.path.splitext(a["filename"])[1].lower() in (".cdxml", ".cdx", ".mol", ".sdf"))
    out = []
    for a in atts:
        st, ext = os.path.splitext(a["filename"])
        if ext.lower() not in IMG_EXT:
            continue
        low = st.lower()
        if low in stems or low.startswith("chemdraw-") or low.startswith("struttura") or low.startswith("schema"):
            out.append(a)
    return out


def _struct_image(atts):
    ims = _struct_images(atts)
    return ims[-1] if ims else None      # l'ultima: di solito lo schema piu' recente


def _vision_structures(path, engine):
    """Strutture lette dall'AI da un'immagine (risultato tenuto in memoria per non ripagare la richiesta)."""
    with open(path, "rb") as f:
        data = f.read()
    if len(data) > 4500000:
        return [], "immagine troppo grande per l'AI"
    key = "vis:%s:%s" % (engine, _hashlib.sha1(data).hexdigest())
    hit = _cache_get(key, 3650 * 86400)
    if hit is not None:
        return hit, ""
    mime = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
    text = ask_vision(engine, _b64.b64encode(data).decode("ascii"), mime)
    m = re.search(r"\{.*\}", text, re.S)
    try:
        mols = (json.loads(m.group(0)).get("molecules") or []) if m else []
    except Exception:
        mols = []
    out = []
    for mo in mols[:15]:
        smi = s(mo.get("smiles")).strip()
        if smi and len(smi) < 600:
            out.append({"smiles": smi, "role": s(mo.get("role")) or "unknown", "label": s(mo.get("label")).strip()[:60]})
    _cache_put(key, out)
    return out, ""


def _exp_structures(con, r, atts, engine, use_vision, diag):
    """Tutte le strutture di un esperimento: file ChemDraw/MOL, immagini lette dall'AI, sostanze gia' riconosciute,
    nomi della tabella reagenti cercati su PubChem. Ogni struttura ha il nome IUPAC quando PubChem la conosce."""
    found = []

    def add(smiles, role, src, label=""):
        smiles = s(smiles).strip()
        if not smiles:
            return
        for f in found:
            if f["smiles"] == smiles:
                if f["role"] == "unknown" and role != "unknown":
                    f["role"] = role
                if label and not f.get("label"):
                    f["label"] = label
                return
        found.append({"smiles": smiles, "role": role or "unknown", "src": src, "label": label})
    files = [a for a in atts if os.path.splitext(a["filename"])[1].lower() in (".cdxml", ".cdx", ".mol", ".sdf")]
    for a in files:
        try:
            with open(a["path"], "rb") as f:
                mols = structures_from_file(a["filename"], f.read())
            good = [m for m in mols if not m["problem"]]
            for m in good[:12]:
                add(m["smiles"], m["role"], a["filename"])
            diag.append("%s: %d strutture" % (a["filename"], len(good)) + (" (%d con gruppi non espansi)" % (len(mols) - len(good)) if len(mols) > len(good) else ""))
        except Exception as ex:
            diag.append("%s: non leggibile (%s)" % (a["filename"], ex))
    if not found and use_vision:
        for a in _struct_images(atts)[-2:]:
            try:
                mols, why = _vision_structures(a["path"], engine)
                for m in mols:
                    add(m["smiles"], {"reactant": "reactant", "product": "product", "reagent": "reagent"}.get(m["role"], "unknown"),
                        a["filename"] + " (AI)", m.get("label", ""))
                diag.append("%s: %d strutture lette dall'AI%s" % (a["filename"], len(mols), (" – " + why) if why else ""))
            except RuntimeError as ex:
                if str(ex).startswith("NOKEY"):
                    raise
                diag.append("%s: l'AI non ha potuto leggerla (%s)" % (a["filename"], ex))
    _chem_table(con)
    rmap = {"Reagente": "reactant", "Prodotto": "product", "Catalizzatore / additivo": "reagent", "Intermedio": "product"}
    for c in con.execute("SELECT role, name, iupac, smiles FROM chem_ids WHERE exp_id=?", (r["id"],)).fetchall():
        add(c["smiles"], rmap.get(c["role"], "unknown"), "ricerca reazione", c["name"] or "")
    # identita' (nome IUPAC) da PubChem, in memoria dopo la prima volta
    net_ok = True
    for f in found[:14]:
        if not net_ok:
            break
        try:
            info = pubchem_lookup(smiles=f["smiles"])
            if info.get("found"):
                f.update({"iupac": info.get("iupac", ""), "name": info.get("title", ""), "formula": info.get("formula", ""), "cid": info.get("cid")})
            elif info.get("invalid"):
                f["invalid"] = True
        except Exception:
            net_ok = False
            diag.append("PubChem non raggiungibile: nomi IUPAC mancanti")
    found = [f for f in found if not f.get("invalid")]
    return found


def _exp_digest(con, r, english=False, engine="claude", use_vision=True):
    exp = dict(r)
    if english and (r["lang"] or "") != "en":
        tr = con.execute("SELECT * FROM translations WHERE exp_id=?", (r["id"],)).fetchone()
        if tr:
            exp.update({k: tr[k] for k in ("name", "obiettivo", "procedura", "risultati", "note")})
    dig = {"id": r["id"], "title": s(exp["name"]) or "(senza titolo)", "date": s(r["date"]),
           "objective": _cut(exp["obiettivo"], 500), "procedure": _cut(exp["procedura"], 1100),
           "results": _cut(exp["risultati"], 700), "notes": _cut(exp["note"], 350), "reagents": [], "data": [], "structures": []}
    for x in ds_for(con, r["id"]):
        p = x["payload"] or {}
        summ = p.get("summary")
        summ = " ".join(summ) if isinstance(summ, list) else s(summ)
        if x["kind"] == "reag":
            tb = p.get("table") or []
            if len(tb) > 1:
                for row in tb[1:]:
                    row = list(row) + [""] * 7
                    if s(row[1]).strip():
                        dig["reagents"].append({"role": s(row[0]), "name": s(row[1]), "mass_mg": s(row[3]), "vol_mL": s(row[4]),
                                                "mmol": s(row[5]), "equiv_or_yield": s(row[6])})
            else:
                for row in ((p.get("state") or {}).get("rows") or []):
                    if s(row.get("name")).strip():
                        dig["reagents"].append({"role": s(row.get("role")), "name": s(row.get("name"))})
        if summ.strip():
            dig["data"].append(_cut("%s: %s" % (x["title"], summ), 350))
    atts = [dict(a) for a in con.execute("SELECT id, filename, path FROM attachments WHERE exp_id=? ORDER BY id", (r["id"],)).fetchall()]
    diag = []
    structs = _exp_structures(con, r, atts, engine, use_vision, diag)
    for k, f in enumerate(structs, 1):
        f["ref"] = "S%d_%d" % (r["id"], k)
        dig["structures"].append({"ref": f["ref"], "role": f["role"], "iupac": f.get("iupac", ""), "common_name": f.get("name", ""),
                                  "label_in_scheme": f.get("label", ""), "formula": f.get("formula", ""), "smiles": f["smiles"]})
    im = _struct_image(atts)
    return dig, (im["id"] if im else None), structs, diag


SYNTH_SYSTEM = (
    "You are an expert synthetic/medicinal chemist helping a researcher prepare a group-meeting presentation from "
    "the entries of their electronic lab notebook. You receive a JSON list of experiments (title, date, objective, procedure, "
    "results, notes, reagent table, data summaries, and 'structures': the molecules read from the ChemDraw files or images of "
    "that experiment, each with a 'ref' id, its role, SMILES, formula and, when PubChem knows it, the IUPAC name). "
    "Answer ONLY with one JSON object, no prose, no markdown fences, with this shape:\n"
    "{\"title\": str, \"subtitle\": str, \"has_sequence\": bool, "
    "\"routes\": [{\"name\": str, \"steps\": [{\"from\": str, \"from_ref\": str, \"from_smiles_proposed\": str, \"to\": str, \"to_ref\": str, \"to_smiles_proposed\": str, "
    "\"conditions\": str, \"yield\": str, \"exp_ids\": [int], \"failed\": bool}]}], "
    "\"chapters\": [{\"title\": str, \"intro\": str, \"experiments\": [{\"id\": int, \"title\": str, \"reaction\": str, "
    "\"reagents\": [str], \"conditions\": str, \"yield\": str, \"outcome\": \"ok|partial|failed|ongoing\", \"points\": [str]}]}], "
    "\"conclusions\": [str]}\n"
    "Rules: "
    "1) routes = the synthetic scheme. Two steps are consecutive ONLY when the product of one is clearly the starting material of the "
    "next (same compound label in the text, or the same structure/SMILES). Independent sequences become separate routes; "
    "set has_sequence false when there is no such connection (then each reaction is its own one-step route). Repeated attempts of "
    "the same transformation are ONE step listing all their exp_ids (failed=true only if no attempt worked). "
    "from_ref/to_ref: the 'ref' of the starting material and of the product among that experiment's structures (empty string if "
    "there is no matching structure). "
    "from_smiles_proposed/to_smiles_proposed: ONLY when that compound has no structure ref, but its structure follows "
    "unambiguously from the structure of the other compound of the step (or of the neighbouring steps) and the reagents written in "
    "the data (e.g. Boc/Cbz removal, N-debenzylation, SNAr, N-alkylation, amide coupling, ester hydrolysis, reduction of a nitro "
    "group), give its SMILES (valid, neutral parent compound, no salts); a compound that is the product of one step and the starting "
    "material of the next must get the same SMILES in both places. If the outcome is ambiguous (regiochemistry unclear, unknown "
    "reagent structure, several possible products) leave it empty. "
    "Compound names (from, to, reaction): use the label the researcher uses in the text (e.g. FM03, NG012, 'compound 5'); if "
    "there is none, use the common name or the IUPAC name given in the structures; NEVER invent labels, names or structures. "
    "conditions: short, scheme-style, only reagents/solvents/temperature/time written in the data (e.g. 'NaBH(OAc)3, AcOH, DCE, rt, 16 h'). "
    "2) chapters: group experiments of the same reaction type (e.g. reductive amination, Suzuki coupling, Boc deprotection) "
    "under ONE chapter; decide the reaction type from the structures (what changes between starting material and product) and "
    "the reagents; order chapters following the synthetic sequence; every experiment id appears in exactly one chapter. "
    "intro: 1-2 factual sentences on the transformation. For each experiment: reaction 'A → B' with the same names as in the "
    "scheme; reagents as short strings with equivalents only if in the data; points: 2-4 short bullets (max 140 characters) "
    "summarising what was actually done and observed, taken from procedure/results/notes. "
    "3) Never invent reagents, quantities, yields, results or causes: use only the data, leave fields empty when unknown. "
    "If something is unclear, say less rather than guess. Failed experiments are valuable negative feedback: describe them neutrally. "
    "4) conclusions: 2-5 short bullets based only on the results in the data. "
    "5) Keep every string concise, suitable for slides.")


def _ask_json(engine, system, user):
    fn = {"claude": ask_claude, "gemini": ask_gemini}.get(engine)
    if not fn:
        raise RuntimeError("Motore AI sconosciuto.")
    text = fn(system, user, max_tokens=12000) if fn is ask_claude else fn(system, user)
    text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise RuntimeError("L'AI non ha restituito uno schema leggibile. Riprova.")
    try:
        return json.loads(m.group(0))
    except ValueError:
        raise RuntimeError("La risposta dell'AI e' incompleta (forse troppi esperimenti). Riprova o scegli un sottogruppo.")


def _valid_smiles(x):
    x = s(x).strip()
    if not x or len(x) > 600 or not re.match(r"^[A-Za-z0-9@+\-\[\]\(\)=#$%/\\.:*]+$", x):
        return ""
    Chem = rdkit_chem()
    if Chem:
        m = Chem.MolFromSmiles(x)
        return Chem.MolToSmiles(m) if m is not None else ""
    # senza RDKit: controllo di forma (parentesi, anelli chiusi)
    depth = 0
    for i, c in enumerate(x):
        if c == "(":
            depth += 1
            if i == 0 or x[i + 1:i + 2] in (")", "("):
                return ""
        elif c == ")":
            depth -= 1
            if depth < 0:
                return ""
    if depth or x.count("[") != x.count("]"):
        return ""
    digits = re.sub(r"\[[^\]]*\]", "", x)
    if any(digits.count(d) % 2 for d in "123456789"):
        return ""
    return x


def _fill_iupac(plan):
    """Nome IUPAC (PubChem) anche per le strutture proposte dall'AI."""
    for rt in plan.get("routes") or []:
        for st in rt.get("steps") or []:
            for side in ("from", "to"):
                if st.get(side + "_ai") and st.get(side + "_smiles") and not st.get(side + "_iupac"):
                    try:
                        info = pubchem_lookup(smiles=st[side + "_smiles"])
                    except Exception:
                        return
                    if info.get("invalid"):
                        st[side + "_smiles"], st[side + "_ai"] = "", False
                    elif info.get("found"):
                        st[side + "_iupac"] = _cut(info.get("iupac"), 160)


def _clean_plan(plan, digests, english=False, structs=None):
    """Ripulisce la risposta dell'AI e aggiunge strutture e nomi IUPAC presi dai dati (mai dall'AI)."""
    ids = [d["id"] for d in digests]
    title_of = {d["id"]: d["title"] for d in digests}
    res_of = {d["id"]: d.get("results") or "" for d in digests}
    structs = structs or {}
    by_ref = {f["ref"]: f for lst in structs.values() for f in lst if f.get("ref")}
    plan = plan if isinstance(plan, dict) else {}
    out = {"title": _cut(plan.get("title"), 120), "subtitle": _cut(plan.get("subtitle"), 200),
           "has_sequence": bool(plan.get("has_sequence")), "routes": [], "chapters": [], "conclusions": []}

    def pick(exp_ids, role):
        for i in exp_ids:
            cands = [f for f in structs.get(i, []) if f["role"] == role]
            if role == "reactant" and cands:
                cands.sort(key=lambda f: -len(f["smiles"]))      # il substrato, non il reattivo piu' piccolo
            if cands:
                return cands[0]
        return None
    for rt in (plan.get("routes") or [])[:12]:
        steps = []
        for st in (rt.get("steps") or [])[:30] if isinstance(rt, dict) else []:
            if not isinstance(st, dict):
                continue
            eids = [int(i) for i in (st.get("exp_ids") or []) if str(i).lstrip("-").isdigit() and int(i) in ids]
            fr = by_ref.get(s(st.get("from_ref"))) or (None if st.get("from_smiles") else pick(eids, "reactant"))
            to = by_ref.get(s(st.get("to_ref"))) or (None if st.get("to_smiles") else pick(eids, "product"))
            prop = {}
            for side, f in (("from", fr), ("to", to)):
                if not f and not s(st.get(side + "_smiles")).strip():
                    ps = _valid_smiles(st.get(side + "_smiles_proposed"))
                    if ps:
                        prop[side] = ps
            step = {"from": _cut(st.get("from"), 60), "to": _cut(st.get("to"), 60),
                    "from_smiles": fr["smiles"] if fr else s(st.get("from_smiles"))[:600],
                    "to_smiles": to["smiles"] if to else s(st.get("to_smiles"))[:600],
                    "from_iupac": _cut(fr.get("iupac") if fr else st.get("from_iupac"), 160),
                    "to_iupac": _cut(to.get("iupac") if to else st.get("to_iupac"), 160),
                    "from_ai": bool(st.get("from_ai")), "to_ai": bool(st.get("to_ai")),
                    "conditions": _cut(st.get("conditions"), 120), "yield": _cut(st.get("yield"), 30),
                    "exp_ids": eids, "failed": bool(st.get("failed"))}
            for side, ps in prop.items():
                step[side + "_smiles"], step[side + "_ai"] = ps, True
            for side, f in (("from", fr), ("to", to)):
                if not step[side] and f:
                    step[side] = _cut(f.get("label") or f.get("name") or f.get("iupac") or f.get("formula"), 60)
            steps.append(step)
        # i nomi di una catena devono coincidere: il "to" di un passaggio e' il "from" del successivo
        for a, b in zip(steps, steps[1:]):
            if a["to_smiles"] and a["to_smiles"] == b["from_smiles"] and a["to"] != b["from"]:
                b["from"] = a["to"]
        if steps:
            out["routes"].append({"name": _cut(rt.get("name"), 80), "steps": steps})
    # stesso composto (stessa etichetta) in piu' punti dello schema: la struttura nota da una parte vale ovunque
    known = {}
    for rt in out["routes"]:
        for st in rt["steps"]:
            for side in ("from", "to"):
                nm = st[side].strip().lower()
                if nm and st[side + "_smiles"]:
                    k = known.get(nm)
                    if not k or (k[2] and not st[side + "_ai"]):      # meglio una struttura letta dai file che una dedotta
                        known[nm] = (st[side + "_smiles"], st[side + "_iupac"], st[side + "_ai"])
    for rt in out["routes"]:
        for st in rt["steps"]:
            for side in ("from", "to"):
                k = known.get(st[side].strip().lower())
                if k and not st[side + "_smiles"]:
                    st[side + "_smiles"], st[side + "_iupac"], st[side + "_ai"] = k
    seen = set()
    for ch in (plan.get("chapters") or [])[:30]:
        if not isinstance(ch, dict):
            continue
        exps = []
        for e in ch.get("experiments") or []:
            try:
                eid = int(e.get("id"))
            except (TypeError, ValueError):
                continue
            if eid not in ids or eid in seen:
                continue
            seen.add(eid)
            oc = s(e.get("outcome")).lower()
            exps.append({"id": eid, "title": _cut(e.get("title") or title_of[eid], 110), "reaction": _cut(e.get("reaction"), 160),
                         "reagents": [_cut(x, 90) for x in (e.get("reagents") or [])[:10] if s(x).strip()],
                         "conditions": _cut(e.get("conditions"), 160), "yield": _cut(e.get("yield"), 40),
                         "outcome": oc if oc in ("ok", "partial", "failed", "ongoing") else "",
                         "points": [_cut(x, 170) for x in (e.get("points") or [])[:5] if s(x).strip()]})
        if exps:
            out["chapters"].append({"title": _cut(ch.get("title"), 90), "intro": _cut(ch.get("intro"), 400), "experiments": exps})
    rest = [i for i in ids if i not in seen]
    if rest:
        out["chapters"].append({"title": "Other experiments" if english else "Altri esperimenti", "intro": "", "experiments": [
            {"id": i, "title": title_of[i], "reaction": "", "reagents": [], "conditions": "", "yield": "", "outcome": "",
             "points": [_cut(res_of[i], 170)] if res_of.get(i) else []}
            for i in rest]})
    out["conclusions"] = [_cut(x, 200) for x in (plan.get("conclusions") or [])[:6] if s(x).strip()]
    return out


def _synth_key(d, english):
    return "synth:%s:%s" % ("g%s" % d.get("group_id") if d.get("group_id") is not None else "p" + s(d.get("project")), "en" if english else "it")


def _synth_files(group, english):
    out_dir = os.path.join(DOC_DIR, "_Riepiloghi")
    base = safe_name(group)[:80]
    return out_dir, os.path.join(out_dir, base + (" - synthetic scheme.json" if english else " - schema di sintesi.json"))


def api_synth_plan(d):
    """Schema di sintesi + capitoli della presentazione. Resta in memoria (nel Diario e in Documenti/_Riepiloghi):
    l'AI viene richiamata solo con «Rifai»."""
    english = d.get("lang") == "en"
    engine = s(d.get("engine") or "claude")
    key = _synth_key(d, english)
    con = db()
    try:
        con.execute("CREATE TABLE IF NOT EXISTS synth_plans(k TEXT PRIMARY KEY, sig TEXT, plan TEXT, t REAL)")
        title, rows = _select_exps(con, d)
        old = con.execute("SELECT sig, plan, t FROM synth_plans WHERE k=?", (key,)).fetchone()
        quick_sig = _hashlib.sha1(json.dumps([[r["id"], r["name"], r["date"], r["procedura"], r["risultati"], r["note"]] for r in rows],
                                             ensure_ascii=False).encode("utf-8")).hexdigest()
    finally:
        con.close()
    if not old:      # schema salvato su un altro computer (cartella dei riepiloghi sincronizzata)
        try:
            with open(_synth_files(title, english)[1], encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict) and saved.get("plan"):
                old = {"sig": saved.get("sig", ""), "plan": json.dumps(saved["plan"]), "t": saved.get("t", 0)}
        except (OSError, ValueError):
            pass
    if old and not d.get("regen"):
        plan = json.loads(old["plan"])
        if plan.get("_v") == 2:
            return {"plan": plan, "group": title, "exps": plan.get("_exps", []), "cached": True, "stale": old["sig"] != quick_sig,
                    "saved": old["t"], "diag": plan.get("_diag", []), "svgs": _plan_svgs(plan)}
    if d.get("cache_only"):
        return {"plan": None, "group": title}
    con = db()
    try:
        digs, exps, structs, diags = [], [], {}, []
        for r in rows[:60]:
            dg, im, st, dg_diag = _exp_digest(con, r, english, engine, not d.get("no_vision"))
            digs.append(dg)
            structs[r["id"]] = st
            exps.append({"id": r["id"], "title": dg["title"], "date": dg["date"], "image": im,
                         "structs": [{"smiles": f["smiles"], "role": f["role"], "name": f.get("label") or f.get("name") or "",
                                      "iupac": f.get("iupac", "")} for f in st]})
            diags.append({"id": r["id"], "title": dg["title"], "lines": dg_diag, "n": len(st)})
    finally:
        con.close()
    lang_rule = ("Write every text in English." if english else
                 "Scrivi tutti i testi in italiano (nomi di reazioni e reagenti nella forma usata dai chimici).")
    user = json.dumps({"group_or_project": title, "experiments": digs}, ensure_ascii=False)
    plan = _clean_plan(_ask_json(engine, SYNTH_SYSTEM + " " + lang_rule, user), digs, english, structs)
    _fill_iupac(plan)
    if not plan["title"]:
        plan["title"] = title
    plan.update({"_v": 2, "_exps": exps, "_diag": diags})
    now = time.time()
    con = db()
    con.execute("INSERT OR REPLACE INTO synth_plans(k,sig,plan,t) VALUES(?,?,?,?)", (key, quick_sig, json.dumps(plan, ensure_ascii=False), now))
    con.commit()
    con.close()
    out_dir, jpath = _synth_files(title, english)
    try:
        os.makedirs(out_dir, exist_ok=True)
        with open(jpath, "w", encoding="utf-8") as f:
            json.dump({"plan": plan, "sig": quick_sig, "t": now}, f, ensure_ascii=False)
    except OSError:
        pass
    return {"plan": plan, "group": title, "exps": exps, "cached": False, "stale": False, "saved": now, "diag": diags,
            "svgs": _plan_svgs(plan)}


def api_synth_save(d):
    """Salva lo schema corretto a mano (strutture o nomi): l'AI non viene richiamata."""
    english = d.get("lang") == "en"
    plan = d.get("plan")
    if not isinstance(plan, dict):
        raise RuntimeError("Schema non valido.")
    key = _synth_key(d, english)
    con = db()
    try:
        con.execute("CREATE TABLE IF NOT EXISTS synth_plans(k TEXT PRIMARY KEY, sig TEXT, plan TEXT, t REAL)")
        title, rows = _select_exps(con, d)
        old = con.execute("SELECT sig, plan FROM synth_plans WHERE k=?", (key,)).fetchone()
    finally:
        con.close()
    if not old:
        raise RuntimeError("Prima crea lo schema.")
    prev = json.loads(old["plan"])
    digs = [{"id": r["id"], "title": s(r["name"]) or "(senza titolo)", "results": s(r["risultati"])} for r in rows[:60]]
    for rt in plan.get("routes") or []:
        for st in rt.get("steps") or []:
            for side in ("from", "to"):
                if st.get(side + "_edited"):
                    v = _valid_smiles(st.get(side + "_smiles"))
                    if not v:
                        raise RuntimeError("Lo SMILES di «%s» non e' valido." % s(st.get(side)))
                    st[side + "_smiles"] = v
    new = _clean_plan(plan, digs, english)
    for rt in new["routes"]:
        for st in rt["steps"]:
            for side in ("from", "to"):
                if st[side + "_smiles"] and not st[side + "_iupac"]:
                    try:
                        info = pubchem_lookup(smiles=st[side + "_smiles"])
                        if info.get("found"):
                            st[side + "_iupac"] = _cut(info.get("iupac"), 160)
                    except Exception:
                        pass
    for k in ("_v", "_exps", "_diag"):
        if k in prev:
            new[k] = prev[k]
    now = time.time()
    con = db()
    con.execute("INSERT OR REPLACE INTO synth_plans(k,sig,plan,t) VALUES(?,?,?,?)", (key, old["sig"], json.dumps(new, ensure_ascii=False), now))
    con.commit()
    con.close()
    out_dir, jpath = _synth_files(title, english)
    try:
        os.makedirs(out_dir, exist_ok=True)
        with open(jpath, "w", encoding="utf-8") as f:
            json.dump({"plan": new, "sig": old["sig"], "t": now}, f, ensure_ascii=False)
    except OSError:
        pass
    return {"plan": new, "svgs": _plan_svgs(new)}


def _plan_svgs(plan):
    """Disegni delle molecole fatti con RDKit (se installato); altrimenti la pagina usa l'editor JSME."""
    if not rdkit_chem():
        return {}
    sm = set()
    for rt in plan.get("routes") or []:
        for st in rt.get("steps") or []:
            sm.update([st.get("from_smiles"), st.get("to_smiles")])
    for e in plan.get("_exps") or []:
        for f in e.get("structs") or []:
            sm.add(f.get("smiles"))
    out = {}
    for x in list(sm)[:120]:
        if x:
            svg = rdkit_svg(x)
            if svg:
                out[x] = svg
    return out


# --- PowerPoint (.pptx) scritto a mano: nessuna libreria esterna
_EMU = 914400
_P_NS = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
         'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
         'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"')
PPT_W, PPT_H = 12192000, 6858000
C_ACC, C_INK, C_MUT, C_BG = "5B4BC4", "1F2937", "6B7280", "F5F3FF"


def _x(t):
    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s(t))
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


class _Slide(object):
    def __init__(self, bg=None):
        self.parts, self.imgs, self.nid, self.bg = [], [], 2, bg

    def _id(self):
        self.nid += 1
        return self.nid

    def rect(self, x, y, w, h, fill):
        i = self._id()
        self.parts.append('<p:sp><p:nvSpPr><p:cNvPr id="%d" name="Rect %d"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr>'
                          '<a:xfrm><a:off x="%d" y="%d"/><a:ext cx="%d" cy="%d"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
                          '<a:solidFill><a:srgbClr val="%s"/></a:solidFill><a:ln><a:noFill/></a:ln></p:spPr></p:sp>'
                          % (i, i, x, y, w, h, fill))

    def text(self, x, y, w, h, paras, anchor="t", fill=None):
        """paras: lista di dict {runs:[(testo, {sz,b,i,color})], bullet, align, space}"""
        i = self._id()
        ps = []
        for p in paras:
            ppr = ['<a:pPr', ' algn="%s"' % p.get("align", "l")]
            if p.get("bullet"):
                ppr.append(' marL="285750" indent="-285750"')
            ppr.append('>')
            if p.get("space"):
                ppr.append('<a:spcBef><a:spcPts val="%d"/></a:spcBef>' % int(p["space"] * 100))
            if p.get("bullet"):
                ppr.append('<a:buClr><a:srgbClr val="%s"/></a:buClr><a:buFont typeface="Arial"/><a:buChar char="%s"/>'
                           % (p.get("bucolor", C_ACC), _x(p.get("buchar", "•"))))
            else:
                ppr.append('<a:buNone/>')
            ppr.append('</a:pPr>')
            runs = []
            for txt, st in p["runs"]:
                runs.append('<a:r><a:rPr lang="it-IT" sz="%d"%s%s dirty="0"><a:solidFill><a:srgbClr val="%s"/></a:solidFill>'
                            '<a:latin typeface="Calibri"/><a:cs typeface="Calibri"/></a:rPr><a:t>%s</a:t></a:r>'
                            % (int(st.get("sz", 18) * 100), ' b="1"' if st.get("b") else "", ' i="1"' if st.get("i") else "",
                               st.get("color", C_INK), _x(txt)))
            ps.append("<a:p>%s%s</a:p>" % ("".join(ppr), "".join(runs) or '<a:endParaRPr lang="it-IT" dirty="0"/>'))
        fl = '<a:solidFill><a:srgbClr val="%s"/></a:solidFill>' % fill if fill else '<a:noFill/>'
        self.parts.append('<p:sp><p:nvSpPr><p:cNvPr id="%d" name="Testo %d"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr><p:spPr>'
                          '<a:xfrm><a:off x="%d" y="%d"/><a:ext cx="%d" cy="%d"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>%s</p:spPr>'
                          '<p:txBody><a:bodyPr wrap="square" lIns="91440" tIns="45720" rIns="91440" bIns="45720" anchor="%s"><a:normAutofit/></a:bodyPr>'
                          '<a:lstStyle/>%s</p:txBody></p:sp>' % (i, i, x, y, w, h, fl, anchor, "".join(ps)))

    def image(self, data, x, y, w, h):
        """Immagine contenuta nel riquadro (x,y,w,h), proporzioni rispettate, centrata."""
        info = img_info(data)
        if not info:
            return
        iw, ih = info[0], info[1]
        k = min(w / float(iw), h / float(ih))
        cw, chh = int(iw * k), int(ih * k)
        ext = "png" if data[:4] == b"\x89PNG" else "jpeg"
        self.imgs.append((data, ext))
        rid = "rId%d" % (len(self.imgs) + 1)
        i = self._id()
        self.parts.append('<p:pic><p:nvPicPr><p:cNvPr id="%d" name="Immagine %d"/><p:cNvPicPr><a:picLocks noChangeAspect="1"/></p:cNvPicPr><p:nvPr/></p:nvPicPr>'
                          '<p:blipFill><a:blip r:embed="%s"/><a:stretch><a:fillRect/></a:stretch></p:blipFill><p:spPr>'
                          '<a:xfrm><a:off x="%d" y="%d"/><a:ext cx="%d" cy="%d"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>'
                          % (i, i, rid, x + (w - cw) // 2, y + (h - chh) // 2, cw, chh))

    def xml(self):
        bg = ('<p:bg><p:bgPr><a:solidFill><a:srgbClr val="%s"/></a:solidFill><a:effectLst/></p:bgPr></p:bg>' % self.bg) if self.bg else ""
        return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<p:sld %s><p:cSld>%s<p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/>'
                '<p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/>'
                '<a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>%s</p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>'
                % (_P_NS, bg, "".join(self.parts)))


_PPT_THEME = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Diario">'
              '<a:themeElements><a:clrScheme name="Diario"><a:dk1><a:srgbClr val="1F2937"/></a:dk1><a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
              '<a:dk2><a:srgbClr val="312E81"/></a:dk2><a:lt2><a:srgbClr val="F5F3FF"/></a:lt2><a:accent1><a:srgbClr val="5B4BC4"/></a:accent1>'
              '<a:accent2><a:srgbClr val="059669"/></a:accent2><a:accent3><a:srgbClr val="D97706"/></a:accent3><a:accent4><a:srgbClr val="B91C1C"/></a:accent4>'
              '<a:accent5><a:srgbClr val="2563EB"/></a:accent5><a:accent6><a:srgbClr val="6B7280"/></a:accent6><a:hlink><a:srgbClr val="2563EB"/></a:hlink>'
              '<a:folHlink><a:srgbClr val="7C3AED"/></a:folHlink></a:clrScheme><a:fontScheme name="Diario"><a:majorFont><a:latin typeface="Calibri"/>'
              '<a:ea typeface=""/><a:cs typeface=""/></a:majorFont><a:minorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont>'
              '</a:fontScheme><a:fmtScheme name="Diario"><a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
              '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>'
              '<a:lnStyleLst><a:ln w="6350"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln><a:ln w="12700"><a:solidFill><a:schemeClr val="phClr"/>'
              '</a:solidFill></a:ln><a:ln w="19050"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst><a:effectStyleLst>'
              '<a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle>'
              '</a:effectStyleLst><a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
              '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst></a:fmtScheme></a:themeElements><a:objectDefaults/>'
              '<a:extraClrSchemeLst/></a:theme>')
_PPT_EMPTY_TREE = ('<p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/>'
                   '<a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr></p:spTree>')
_PPT_MASTER = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<p:sldMaster %s><p:cSld><p:bg><p:bgRef idx="1001"><a:schemeClr val="bg1"/></p:bgRef></p:bg>%s</p:cSld>'
               '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" '
               'accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/><p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/>'
               '</p:sldLayoutIdLst><p:txStyles><p:titleStyle><a:lvl1pPr><a:defRPr sz="3200"/></a:lvl1pPr></p:titleStyle><p:bodyStyle><a:lvl1pPr>'
               '<a:defRPr sz="1800"/></a:lvl1pPr></p:bodyStyle><p:otherStyle><a:lvl1pPr><a:defRPr sz="1800"/></a:lvl1pPr></p:otherStyle></p:txStyles>'
               '</p:sldMaster>') % (_P_NS, _PPT_EMPTY_TREE)
_PPT_LAYOUT = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<p:sldLayout %s type="blank" preserve="1"><p:cSld name="Vuota">%s</p:cSld>'
               '<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>') % (_P_NS, _PPT_EMPTY_TREE)


def write_pptx(slides, title="Presentazione", author=""):
    import zipfile
    import io as _io
    R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    buf = _io.BytesIO()
    z = zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED)
    ct = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
          '<Default Extension="png" ContentType="image/png"/><Default Extension="jpeg" ContentType="image/jpeg"/>'
          '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
          '<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>'
          '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>'
          '<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
          '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
          '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>']
    for n in range(1, len(slides) + 1):
        ct.append('<Override PartName="/ppt/slides/slide%d.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>' % n)
    ct.append("</Types>")
    z.writestr("[Content_Types].xml", "".join(ct))
    z.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
               '<Relationship Id="rId1" Type="%s/officeDocument" Target="ppt/presentation.xml"/>'
               '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
               '<Relationship Id="rId3" Type="%s/extended-properties" Target="docProps/app.xml"/></Relationships>' % (R, R))
    now = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    z.writestr("docProps/core.xml", '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
               'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
               '<dc:title>%s</dc:title><dc:creator>%s</dc:creator><dcterms:created xsi:type="dcterms:W3CDTF">%s</dcterms:created>'
               '<dcterms:modified xsi:type="dcterms:W3CDTF">%s</dcterms:modified></cp:coreProperties>' % (_x(title), _x(author), now, now))
    z.writestr("docProps/app.xml", '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
               '<Application>Diario del Ricercatore</Application><Slides>%d</Slides></Properties>' % len(slides))
    pres = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<p:presentation %s saveSubsetFonts="1"><p:sldMasterIdLst>'
            '<p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst><p:sldIdLst>' % _P_NS]
    prels = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
             '<Relationship Id="rId1" Type="%s/slideMaster" Target="slideMasters/slideMaster1.xml"/>'
             '<Relationship Id="rId2" Type="%s/theme" Target="theme/theme1.xml"/>' % (R, R)]
    for n in range(1, len(slides) + 1):
        pres.append('<p:sldId id="%d" r:id="rId%d"/>' % (255 + n, n + 2))
        prels.append('<Relationship Id="rId%d" Type="%s/slide" Target="slides/slide%d.xml"/>' % (n + 2, R, n))
    pres.append('</p:sldIdLst><p:sldSz cx="%d" cy="%d"/><p:notesSz cx="6858000" cy="9144000"/><p:defaultTextStyle><a:lvl1pPr>'
                '<a:defRPr sz="1800"/></a:lvl1pPr></p:defaultTextStyle></p:presentation>' % (PPT_W, PPT_H))
    prels.append("</Relationships>")
    z.writestr("ppt/presentation.xml", "".join(pres))
    z.writestr("ppt/_rels/presentation.xml.rels", "".join(prels))
    z.writestr("ppt/theme/theme1.xml", _PPT_THEME)
    z.writestr("ppt/slideMasters/slideMaster1.xml", _PPT_MASTER)
    z.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels", '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
               '<Relationship Id="rId1" Type="%s/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
               '<Relationship Id="rId2" Type="%s/theme" Target="../theme/theme1.xml"/></Relationships>' % (R, R))
    z.writestr("ppt/slideLayouts/slideLayout1.xml", _PPT_LAYOUT)
    z.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels", '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
               '<Relationship Id="rId1" Type="%s/slideMaster" Target="../slideMasters/slideMaster1.xml"/></Relationships>' % R)
    mcount = 0
    for n, sl in enumerate(slides, 1):
        z.writestr("ppt/slides/slide%d.xml" % n, sl.xml())
        rels = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="%s/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>' % R]
        for k, (data, ext) in enumerate(sl.imgs, 2):
            mcount += 1
            z.writestr("ppt/media/image%d.%s" % (mcount, ext), data)
            rels.append('<Relationship Id="rId%d" Type="%s/image" Target="../media/image%d.%s"/>' % (k, R, mcount, ext))
        rels.append("</Relationships>")
        z.writestr("ppt/slides/_rels/slide%d.xml.rels" % n, "".join(rels))
    z.close()
    return buf.getvalue()


def _emu(cm):
    return int(cm * 360000)


PPT_TXT = {
    "it": {"scheme": "Schema di sintesi", "scheme_ind": "Reazioni svolte (non collegate in sequenza)", "chapter": "Capitolo",
           "reagents": "Reagenti", "conditions": "Condizioni", "yield": "Resa", "concl": "Conclusioni", "exps": "esperimenti",
           "ok": "Riuscita", "partial": "Riuscita in parte", "failed": "Non riuscita: feedback negativo", "ongoing": "In corso",
           "made": "Preparata con il Diario del Ricercatore", "sum": "In questo capitolo"},
    "en": {"scheme": "Synthetic scheme", "scheme_ind": "Reactions performed (not in sequence)", "chapter": "Chapter",
           "reagents": "Reagents", "conditions": "Conditions", "yield": "Yield", "concl": "Conclusions", "exps": "experiments",
           "ok": "Successful", "partial": "Partly successful", "failed": "Not successful: negative feedback", "ongoing": "Ongoing",
           "made": "Made with the Researcher's Diary", "sum": "In this chapter"},
}
OUTCOME_COL = {"ok": "059669", "partial": "D97706", "failed": "B91C1C", "ongoing": "2563EB"}


def _footer(sl, n, label):
    sl.text(_emu(1.2), _emu(18.1), _emu(20), _emu(0.8), [{"runs": [(label, {"sz": 10, "color": "9CA3AF"})]}])
    sl.text(_emu(29.5), _emu(18.1), _emu(3), _emu(0.8), [{"runs": [(str(n), {"sz": 10, "color": "9CA3AF"})], "align": "r"}])


def _title_bar(sl, title, kicker=""):
    sl.rect(0, 0, PPT_W, _emu(0.25), C_ACC)
    if kicker:
        sl.text(_emu(1.2), _emu(0.8), _emu(31), _emu(0.9), [{"runs": [(kicker, {"sz": 13, "b": True, "color": C_ACC})]}])
    sl.text(_emu(1.2), _emu(1.5 if kicker else 1.0), _emu(31), _emu(1.9), [{"runs": [(title, {"sz": 30 if len(title) < 60 else 24, "b": True})]}], anchor="t")


def build_synth_pptx(plan, exps, scheme_pngs, lang, group, author):
    T = PPT_TXT["en" if lang == "en" else "it"]
    info = {e["id"]: e for e in exps}
    label = (plan.get("title") or group)
    slides = []
    # 1) titolo
    sl = _Slide(bg="312E81")
    sl.rect(0, _emu(12.6), PPT_W, _emu(0.12), "A5B4FC")
    sl.text(_emu(2), _emu(4.2), _emu(30), _emu(5.2), [{"runs": [(label, {"sz": 40 if len(label) < 50 else 32, "b": True, "color": "FFFFFF"})]}], anchor="b")
    sub = plan.get("subtitle") or group
    dates = [e["date"] for e in exps if e.get("date")]
    meta = "%d %s" % (len(exps), T["exps"]) + (" · %s – %s" % (dates[0], dates[-1]) if len(dates) > 1 else (" · " + dates[0] if dates else ""))
    sl.text(_emu(2), _emu(9.6), _emu(30), _emu(2.8), [{"runs": [(sub, {"sz": 20, "color": "E0E7FF"})]},
                                                       {"runs": [(meta, {"sz": 14, "color": "C7D2FE"})], "space": 8}])
    sl.text(_emu(2), _emu(13.3), _emu(30), _emu(2.4), [{"runs": [(author, {"sz": 18, "b": True, "color": "FFFFFF"})]},
                                                        {"runs": [(datetime.date.today().strftime("%d/%m/%Y"), {"sz": 14, "color": "C7D2FE"})]}])
    slides.append(sl)
    # 2) schema
    for k, png in enumerate(scheme_pngs):
        sl = _Slide()
        _title_bar(sl, T["scheme"] if plan.get("has_sequence") else T["scheme_ind"],
                   "%d/%d" % (k + 1, len(scheme_pngs)) if len(scheme_pngs) > 1 else "")
        sl.image(png, _emu(1.2), _emu(3.6), _emu(31.4), _emu(14.0))
        slides.append(sl)
    # 3) capitoli
    for ci, ch in enumerate(plan.get("chapters") or [], 1):
        sl = _Slide(bg=C_BG)
        sl.rect(0, 0, _emu(0.6), PPT_H, C_ACC)
        sl.text(_emu(2.4), _emu(3.2), _emu(29), _emu(1.2), [{"runs": [("%s %d" % (T["chapter"], ci), {"sz": 18, "b": True, "color": C_ACC})]}])
        sl.text(_emu(2.4), _emu(4.4), _emu(29), _emu(3.4), [{"runs": [(ch["title"], {"sz": 36, "b": True})]}])
        paras = []
        if ch.get("intro"):
            paras.append({"runs": [(ch["intro"], {"sz": 18, "color": "374151"})]})
        paras.append({"runs": [(T["sum"] + ":", {"sz": 14, "b": True, "color": C_MUT})], "space": 14})
        for e in ch["experiments"][:12]:
            oc = e.get("outcome")
            paras.append({"runs": [(e["title"], {"sz": 14, "color": C_INK})] + ([("  ·  " + T[oc], {"sz": 12, "color": OUTCOME_COL[oc]})] if oc else []),
                          "bullet": True})
        if len(ch["experiments"]) > 12:
            paras.append({"runs": [("… +%d" % (len(ch["experiments"]) - 12), {"sz": 13, "color": C_MUT})]})
        sl.text(_emu(2.4), _emu(8.0), _emu(29), _emu(9.6), paras)
        slides.append(sl)
        for e in ch["experiments"]:
            sl = _Slide()
            ex = info.get(e["id"], {})
            _title_bar(sl, e["title"], "%s %d · %s" % (T["chapter"], ci, ch["title"]))
            line = []
            if ex.get("date"):
                line.append((ex["date"], {"sz": 13, "color": C_MUT}))
            if e.get("outcome"):
                line.append(("   ●  " + T[e["outcome"]], {"sz": 13, "b": True, "color": OUTCOME_COL[e["outcome"]]}))
            img = ex.get("_img")
            ii = img_info(img) if img else None
            wide = bool(ii and ii[0] > 1.8 * ii[1])      # reazione disegnata (A → B): in alto, larga quanto la diapositiva
            colw = _emu(18.4) if img and not wide else _emu(31.2)
            paras = []
            if line:
                paras.append({"runs": line})
            if e.get("reaction"):
                paras.append({"runs": [(e["reaction"], {"sz": 20, "b": True, "color": "312E81"})], "space": 10})
            body = []
            if e.get("reagents"):
                body.append({"runs": [(T["reagents"] + ": ", {"b": True}), (", ".join(e["reagents"]), {})], "bullet": True})
            if e.get("conditions"):
                body.append({"runs": [(T["conditions"] + ": ", {"b": True}), (e["conditions"], {})], "bullet": True})
            if e.get("yield"):
                body.append({"runs": [(T["yield"] + ": ", {"b": True}), (e["yield"], {})], "bullet": True})
            for p in e.get("points") or []:
                body.append({"runs": [(p, {})], "bullet": True, "buchar": "–", "bucolor": C_MUT})
            total = sum(len(t) for b in body for t, _ in b["runs"])
            sz = 18 if total < 380 else 16 if total < 560 else 14 if total < 800 else 12
            for b in body:
                b["space"] = 6
                b["runs"] = [(t, dict(st, sz=sz)) for t, st in b["runs"]]
            if wide:
                sl.text(_emu(1.2), _emu(3.4), colw, _emu(2.6), paras)
                sl.image(img, _emu(1.2), _emu(6.0), _emu(31.2), _emu(5.6))
                for bb in body:
                    bb["runs"] = [(t, dict(st, sz=min(st.get("sz", 18), 16))) for t, st in bb["runs"]]
                sl.text(_emu(1.2), _emu(11.8), colw, _emu(6.0), body)
            else:
                sl.text(_emu(1.2), _emu(3.7), colw, _emu(14.0), paras + body)
            if img and not wide:
                sl.rect(_emu(20.2), _emu(3.9), _emu(12.4), _emu(13.2), "F9FAFB")
                sl.image(img, _emu(20.6), _emu(4.3), _emu(11.6), _emu(12.4))
            _footer(sl, len(slides) + 1, label)
            slides.append(sl)
    # 4) conclusioni
    if plan.get("conclusions"):
        sl = _Slide()
        _title_bar(sl, T["concl"])
        sl.text(_emu(1.2), _emu(3.8), _emu(31), _emu(13.5), [{"runs": [(c, {"sz": 22})], "bullet": True, "space": 12} for c in plan["conclusions"]])
        sl.text(_emu(1.2), _emu(17.2), _emu(31), _emu(0.9), [{"runs": [(T["made"], {"sz": 11, "color": "9CA3AF"})]}])
        _footer(sl, len(slides) + 1, label)
        slides.append(sl)
    return write_pptx(slides, label, author), len(slides)


def api_synth_pptx(d):
    plan = d.get("plan")
    if not isinstance(plan, dict) or not plan.get("chapters"):
        raise RuntimeError("Prima crea lo schema.")
    english = d.get("lang") == "en"
    con = db()
    try:
        group, rows = _select_exps(con, d)
        exps, digs = [], []
        for r in rows[:60]:
            digs.append({"id": r["id"], "title": s(r["name"]) or "(senza titolo)"})
            atts = [dict(a) for a in con.execute("SELECT id, filename, path FROM attachments WHERE exp_id=? ORDER BY id", (r["id"],)).fetchall()]
            im = _struct_image(atts)
            data = None
            if im:
                try:
                    with open(im["path"], "rb") as f:
                        data = f.read()
                except OSError:
                    data = None
            raw = None
            try:
                raw = _b64.b64decode(s((d.get("exp_imgs") or {}).get(str(r["id"]))))
            except Exception:
                raw = None
            if raw and raw[:8] == b"\x89PNG\r\n\x1a\n":
                data = raw          # la reazione disegnata dalle strutture (reagenti → prodotti)
            exps.append({"id": r["id"], "date": s(r["date"]), "_img": data})
    finally:
        con.close()
    pngs = []
    for b in (d.get("schemes") or [])[:6]:
        try:
            raw = _b64.b64decode(s(b))
        except Exception:
            continue
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            pngs.append(raw)
    plan = _clean_plan(plan, digs, english)
    data, n_slides = build_synth_pptx(plan, exps, pngs, "en" if english else "it", group, owner_name())
    out_dir = os.path.join(DOC_DIR, "_Riepiloghi")
    os.makedirs(out_dir, exist_ok=True)
    name = safe_name(group)[:80] + (" - presentation.pptx" if english else " - presentazione.pptx")
    path = os.path.join(out_dir, name)
    with open(path, "wb") as f:
        f.write(data)
    if pngs:
        with open(os.path.join(out_dir, safe_name(group)[:80] + (" - synthetic scheme.png" if english else " - schema di sintesi.png")), "wb") as f:
            f.write(pngs[0])
    drive = False
    if sync_base():
        try:
            mirror_docs_to_drive(drive_root())
            drive = True
        except OSError:
            pass
    try:
        open_path(path)
    except OSError:
        pass
    return {"file": name, "folder": os.path.relpath(out_dir, APP_DIR), "slides": n_slides, "drive": drive}


def api_synth_scheme(d):
    """Salva gli schemi scelti (PNG disegnati nella pagina) nella cartella dei riepiloghi."""
    pngs = d.get("pngs")
    if pngs is None:
        pngs = [d.get("png")]
    raws = []
    for x in (pngs or [])[:12]:
        try:
            raw = _b64.b64decode(s(x))
        except Exception:
            raw = b""
        if raw[:8] != b"\x89PNG\r\n\x1a\n" or len(raw) > 30000000:
            raise RuntimeError("Immagine dello schema non valida.")
        raws.append(raw)
    if not raws:
        raise RuntimeError("Immagine dello schema non valida.")
    nums = [int(n) for n in (d.get("nums") or []) if str(n).isdigit()]
    total = int(d.get("total") or len(raws))
    con = db()
    try:
        group, _rows = _select_exps(con, d)
    finally:
        con.close()
    out_dir = os.path.join(DOC_DIR, "_Riepiloghi")
    os.makedirs(out_dir, exist_ok=True)
    base = safe_name(group)[:80] + (" - synthetic scheme" if d.get("lang") == "en" else " - schema di sintesi")
    files, path = [], None
    comb = None
    if d.get("combined"):
        try:
            comb = _b64.b64decode(s(d.get("combined")))
        except Exception:
            comb = None
        if comb and comb[:8] == b"\x89PNG\r\n\x1a\n" and len(comb) < 60000000:
            raws.append(comb)
            nums.append(0)
    for k, raw in enumerate(raws):
        n = nums[k] if k < len(nums) else k + 1
        name = base + ((" completo.png" if d.get("lang") != "en" else " complete.png") if n == 0 else " %d.png" % n if total > 1 else ".png")
        path = os.path.join(out_dir, name)
        with open(path, "wb") as f:
            f.write(raw)
        files.append(name)
    if sync_base():
        try:
            mirror_docs_to_drive(drive_root())
        except OSError:
            pass
    try:
        reveal_path(path)
    except Exception:
        pass
    return {"file": files[0], "files": files, "folder": os.path.relpath(out_dir, APP_DIR)}


# ---------------- Editor di strutture (JSME) ----------------
JSME_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jsme")
JSME_CDN = "https://jsme-editor.github.io/dist/jsme/jsme.nocache.js"


def jsme_url():
    """Se accanto a diario_web.py c'e' la cartella «jsme» (scaricata), l'editor funziona anche senza internet."""
    if os.path.isfile(os.path.join(JSME_DIR, "jsme.nocache.js")):
        return "/jsme/jsme.nocache.js"
    return JSME_CDN


SECTORS = {
    "chimica": "Chimica (sintesi)", "farmaco": "Farmacologia / biochimica",
    "biologia": "Biologia molecolare e cellulare", "micro": "Microbiologia",
    "materiali": "Materiali / fisica / ingegneria", "dati": "Informatica e dati",
}


def api_sector_set(d):
    sel = [x for x in (d.get("sectors") or []) if x in SECTORS]
    cfg = load_cfg()
    cfg["sectors"] = sel
    save_cfg(cfg)
    return {"sectors": sel}


def ds_row(r):
    try:
        payload = json.loads(r["payload"] or "{}")
    except ValueError:
        payload = {}
    return {"id": r["id"], "exp_id": r["exp_id"], "title": r["title"], "kind": r["kind"],
            "payload": payload, "updated": r["updated"]}


def ds_for(con, exp_id):
    return [ds_row(r) for r in con.execute("SELECT * FROM datasets WHERE exp_id=? ORDER BY id", (exp_id,)).fetchall()]


def api_ds_list(d):
    con = db()
    res = ds_for(con, int(d["exp"]))
    con.close()
    return {"datasets": res}


def api_ds_save(d):
    payload = d.get("payload")
    if not isinstance(payload, dict):
        raise RuntimeError("Dati non validi.")
    blob = json.dumps(payload, ensure_ascii=False)
    if len(blob) > 2000000:
        raise RuntimeError("Tabella troppo grande.")
    title = s(d.get("title")).strip()[:120] or "Dati senza titolo"
    kind = s(d.get("kind"))[:20]
    con = db()
    if d.get("id"):
        con.execute("UPDATE datasets SET title=?,kind=?,payload=?,updated=? WHERE id=? AND exp_id=?",
                    (title, kind, blob, now(), int(d["id"]), int(d["exp"])))
        new_id = int(d["id"])
    else:
        cur = con.execute("INSERT INTO datasets(exp_id,title,kind,payload,updated) VALUES(?,?,?,?,?)",
                          (int(d["exp"]), title, kind, blob, now()))
        new_id = cur.lastrowid
    con.commit()
    con.close()
    return {"id": new_id}


def api_ds_delete(d):
    con = db()
    con.execute("DELETE FROM datasets WHERE id=?", (int(d["id"]),))
    con.commit()
    con.close()
    return {}


def api_key_status(d):
    cfg = load_cfg()
    return {"sectors": cfg.get("sectors"), "sector_names": SECTORS, "sections": SECTION_SETS[primary_sector()], "claude": bool(get_api_key()), "gemini": bool(get_gemini_key()),
            "gemini_model": s(cfg.get("gemini_model")), "chemdraw": s(cfg.get("chemdraw_app")),
            "sync_dir": s(cfg.get("sync_dir")), "sync_last": _sync_state["time"], "sync_error": _sync_state["error"]}


def api_set_keys(d):
    cfg = load_cfg()
    for field, cfg_key in (("claude", "api_key"), ("gemini", "gemini_key")):
        v = s(d.get(field)).strip()
        if v:                       # campo vuoto = non cambiare la chiave gia' salvata
            check_key_chars(v)
            cfg[cfg_key] = v
    for who in (d.get("remove") or []):
        if who == "claude":
            cfg.pop("api_key", None)
        elif who == "gemini":
            cfg.pop("gemini_key", None)
    if "gemini_model" in d:
        m = s(d["gemini_model"]).strip()
        if m.startswith("models/"):
            m = m[len("models/"):]
        if m and not re.match(r"^[A-Za-z0-9._-]+$", m):
            raise RuntimeError("Nome del modello non valido.")
        if m:
            cfg["gemini_model"] = m
        else:
            cfg.pop("gemini_model", None)
    save_cfg(cfg)
    _gemini_model_cache.clear()
    return {}


ROUTES = {
    "/api/list": api_list, "/api/get": api_get, "/api/new": api_new, "/api/save": api_save,
    "/api/delete": api_delete, "/api/att_open": api_att_open, "/api/att_reveal": api_att_reveal,
    "/api/att_delete": api_att_delete, "/api/clip_paste": api_clip_paste, "/api/docs_reorganize": api_docs_reorganize, "/api/docs_open": api_docs_open, "/api/translate": api_translate, "/api/tr_save": api_tr_save, "/api/merge": api_merge, "/api/lab_get": api_lab_get, "/api/multi_info": api_multi_info, "/api/device_name": api_device_name, "/api/link_diary": api_link_diary, "/api/sync_ver": api_sync_ver, "/api/lab_thread": api_lab_thread, "/api/lab_send": api_lab_send, "/api/msg_thread": api_msg_thread, "/api/msg_send": api_msg_send, "/api/msg_status": api_msg_status, "/api/lab_name": api_lab_name, "/api/lab_add": api_lab_add, "/api/lab_remove": api_lab_remove, "/api/lab_exp": api_lab_exp, "/api/lab_seen": api_lab_seen, "/api/lab_open": api_lab_open, "/api/pick_folder": api_pick_folder, "/api/ui_lang": api_ui_lang, "/api/update_check": api_update_check, "/api/update_apply": api_update_apply, "/api/shortcut": api_shortcut, "/api/projects": api_projects, "/api/ping": api_ping, "/api/quit": api_quit, "/api/sector_set": api_sector_set,
    "/api/chem_detect": api_chem_detect, "/api/chem_identify": api_chem_identify, "/api/chem_image": api_chem_image, "/api/chem_search": api_chem_search,
    "/api/synth_plan": api_synth_plan, "/api/synth_save": api_synth_save, "/api/rdkit_status": api_rdkit_status, "/api/mol_svgs": api_mol_svgs, "/api/rdkit_install": api_rdkit_install, "/api/synth_pptx": api_synth_pptx, "/api/synth_scheme": api_synth_scheme,
    "/api/ds_list": api_ds_list, "/api/ds_save": api_ds_save, "/api/ds_delete": api_ds_delete, "/api/ai": api_ai, "/api/key_status": api_key_status,
    "/api/set_keys": api_set_keys, "/api/export": api_export,
    "/api/chemdraw_open": api_chemdraw_open, "/api/chemdraw_set": api_chemdraw_set,
    "/api/drive_find": api_drive_find, "/api/drive_set": api_drive_set, "/api/drive_sync": api_drive_sync,
    "/api/tree": api_tree, "/api/group_new": api_group_new, "/api/group_update": api_group_update,
    "/api/group_move": api_group_move, "/api/group_delete": api_group_delete, "/api/exp_move": api_exp_move,
}


# ---------------- HTTP ----------------
class Handler(BaseHTTPRequestHandler):
    server_version = "Diario/1.0"

    def log_message(self, *a):
        pass

    def host_ok(self):
        host = self.headers.get("Host") or ""
        port = self.server.server_port
        return host in ("127.0.0.1:%d" % port, "localhost:%d" % port)

    def send_json(self, obj, code=200):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.host_ok():
            return self.send_error(403)
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        _last_req["t"] = time.time()
        if path == "/api/ping":
            return self.send_json({"app": "diario-ricercatore"})
        if path in ("/favicon.ico", "/logo.png"):
            data = logo_png()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            return self.wfile.write(data)
        if path == "/att":
            return self.serve_attachment(parsed.query)
        if path.startswith("/jsme/"):
            return self.serve_jsme(path[len("/jsme/"):])
        if path != "/":
            return self.send_error(404)
        data = PAGE.replace("__TOKEN__", TOKEN).replace("__JSME__", jsme_url()).replace("__UILANG__", "en" if load_cfg().get("ui_lang") == "en" else "it").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def serve_jsme(self, rel):
        """File dell'editor JSME scaricato in locale (solo dalla cartella «jsme»)."""
        real = os.path.realpath(os.path.join(JSME_DIR, urllib.parse.unquote(rel)))
        if not real.startswith(os.path.realpath(JSME_DIR) + os.sep) or not os.path.isfile(real):
            return self.send_error(404)
        ctype = mimetypes.guess_type(real)[0] or "application/octet-stream"
        if real.endswith(".js"):
            ctype = "application/javascript"
        with open(real, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def serve_attachment(self, query):
        """Serve un'immagine allegata (solo PNG/JPG) per le anteprime nella pagina."""
        qs = urllib.parse.parse_qs(query)
        tok = (qs.get("t") or [""])[0]
        if not secrets.compare_digest(tok.encode("utf-8"), TOKEN.encode("utf-8")):
            return self.send_error(403)
        try:
            p = att_path(int((qs.get("id") or ["0"])[0]))
        except Exception:
            return self.send_error(404)
        ext = os.path.splitext(p)[1].lower()
        if ext not in IMG_EXT:
            return self.send_error(404)
        with open(p, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", IMG_EXT[ext][1])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def handle_upload(self, query, n):
        qs = urllib.parse.parse_qs(query)
        exp_id = int(qs["exp"][0])
        name = os.path.basename(qs.get("name", ["file"])[0]).strip() or "file"
        dest_dir = os.path.join(ATT_DIR, str(exp_id))
        os.makedirs(dest_dir, exist_ok=True)
        base, ext = os.path.splitext(name)
        dest = os.path.join(dest_dir, name)
        k = 1
        while os.path.exists(dest):
            dest = os.path.join(dest_dir, "%s_%d%s" % (base, k, ext))
            k += 1
        remaining = n
        with open(dest, "wb") as f:
            while remaining > 0:
                chunk = self.rfile.read(min(1 << 20, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        con = db()
        con.execute("INSERT INTO attachments(exp_id,filename,path) VALUES(?,?,?)",
                    (exp_id, os.path.basename(dest), dest))
        con.commit()
        con.close()
        return {}

    def do_POST(self):
        if not self.host_ok() or not secrets.compare_digest(self.headers.get("X-Token") or "", TOKEN):
            return self.send_json({"error": "non autorizzato"}, 403)
        parsed = urllib.parse.urlparse(self.path)
        _last_req["t"] = time.time()
        n = int(self.headers.get("Content-Length") or 0)
        try:
            if parsed.path == "/api/upload":
                res = self.handle_upload(parsed.query, n)
            else:
                fn = ROUTES.get(parsed.path)
                raw = self.rfile.read(n) if n else b"{}"
                if not fn:
                    return self.send_json({"error": "rotta sconosciuta"}, 404)
                res = fn(json.loads(raw.decode("utf-8") or "{}"))
            if parsed.path not in READONLY_ROUTES:
                docs_kick()
            self.send_json(res)
        except RuntimeError as ex:
            self.send_json({"error": str(ex)}, 400)
        except Exception as ex:
            self.send_json({"error": "Errore interno: %s" % ex}, 500)


# ---------------- Pagina ----------------
PAGE = r"""<!doctype html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Diario del Ricercatore</title>
<link rel="icon" type="image/png" href="/logo.png">
<style>
:root{--v:#7C3AED;--vd:#5B21B6;--vl:#EDE9FE;--g:#10B981;--b:#3B82F6;--o:#F59E0B;--r:#EC4899;--bg:#F8F7FF}
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Helvetica Neue",Arial,sans-serif;background:var(--bg);color:#1F2937}
.app{display:flex;height:100vh}
aside{width:300px;flex:none;background:linear-gradient(180deg,#7C3AED,#5B21B6);color:#fff;padding:20px 16px;display:flex;flex-direction:column;gap:10px}
.logo{font-size:26px;font-weight:800;line-height:1.1;margin:4px 4px 8px}
#search{width:100%;border:0;border-radius:10px;padding:10px 12px;font:inherit;outline:none;background:#fff;color:#1F2937;-webkit-text-fill-color:#1F2937;caret-color:#5B21B6}
#search::placeholder{color:#6B7280;-webkit-text-fill-color:#6B7280;opacity:1}
#list{flex:1;overflow:auto;background:rgba(0,0,0,.18);border-radius:14px;padding:6px}
.item{display:flex;flex-direction:column;width:100%;text-align:left;background:transparent;color:#fff;border:0;border-radius:10px;padding:9px 12px;margin-bottom:3px;cursor:pointer;font:inherit}
.item:hover{background:rgba(255,255,255,.14)}
.item.sel{background:var(--vl);color:var(--vd)}
.it-name{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.it-date{font-size:12px;opacity:.75;padding-left:22px}
main{flex:1;overflow:auto;padding:22px 26px 60px}
.card{background:#fff;border-radius:16px;box-shadow:0 2px 10px rgba(91,33,182,.08);padding:16px 18px;margin-bottom:14px;border:2px solid transparent}
.card.active{border-color:#C4B5FD}
input,textarea{font:inherit;color:inherit}
input.title{width:100%;font-size:24px;font-weight:700;border:0;background:var(--vl);border-radius:12px;padding:12px 14px;outline:none}
.row{display:flex;gap:8px;margin-top:10px;align-items:center}
.row input{border:1px solid #DDD6FE;border-radius:10px;padding:9px 12px;outline:none}
#date{width:130px;flex:none}
#project{flex:1;min-width:120px}
.row{flex-wrap:wrap}
.row .btn{white-space:nowrap;flex:none}
textarea{width:100%;border:1px solid #DDD6FE;border-radius:12px;padding:11px 13px;background:#FAFAFF;resize:vertical;line-height:1.5;outline:none;min-height:70px;font-size:15px}
textarea:focus,.row input:focus{border-color:var(--v)}
.btn{border:0;border-radius:10px;padding:9px 14px;color:#fff;font:inherit;font-weight:600;cursor:pointer}
.btn:hover{filter:brightness(.92)}
.btn:disabled{opacity:.5;cursor:wait}
.violet{background:var(--v)}.green{background:var(--g)}.blue{background:var(--b)}.orange{background:var(--o)}.pink{background:var(--r)}.red{background:#EF4444}.grey{background:#9CA3AF}
.ghost{background:transparent;border:1px solid rgba(255,255,255,.75)}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.ailabel{font-weight:700;color:#6D28D9;font-size:14px}
.aicard{padding:12px 16px;display:flex;flex-direction:column;gap:10px}
.aihead{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
select.aichip{border:1px solid #E9E5FB;background:#FAF8FF;border-radius:999px;padding:5px 10px;font-size:13px;color:#4B5563;max-width:240px}
.aiacts{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.aibtn2{font:inherit;font-size:13.5px;font-weight:600;border:1px solid #DDD6FE;background:#fff;color:#5B21B6;border-radius:999px;padding:6px 13px;cursor:pointer;transition:background .12s,border-color .12s}
.aibtn2:hover{background:#F3EEFF;border-color:#A78BFA}
.aibtn2.primary{background:#7C3AED;border-color:#7C3AED;color:#fff}
.aibtn2.primary:hover{background:#6D28D9}
.aibtn2.view{border-color:#BFDBFE;color:#1D4ED8;background:#EFF6FF}
.aibtn2:disabled{opacity:.5;cursor:wait}
.aiacts #status{margin-left:auto;font-size:13px}
.keyrow{display:flex;justify-content:space-between;align-items:center;margin-top:6px}
.modal .hint{font-size:13px;color:#6B7280}
#status{color:#6B7280;margin-left:auto;font-size:14px}
.h2{font-weight:700;color:var(--vd);font-size:17px;margin:0 0 8px}
.att{display:flex;align-items:center;gap:8px;background:var(--vl);border-radius:10px;padding:7px 12px;margin-top:6px}
.att .nm{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.small{padding:5px 11px;font-size:13px}
select{font:inherit;border:1px solid #DDD6FE;border-radius:10px;padding:8px 10px;background:#fff;max-width:420px;outline:none}
.sbrow .btn{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sbrow{display:flex;gap:8px}
.sbrow .btn{padding:9px 5px;white-space:nowrap;font-size:13px;min-width:0}
.sbnote{color:rgba(255,255,255,.85);font-size:13px;padding:8px 10px}
.grp{margin-bottom:5px}
.ghead{position:relative;display:flex;align-items:center;gap:6px;border-radius:9px;padding:6px 8px;color:#fff;cursor:pointer;user-select:none;-webkit-user-select:none;text-shadow:0 1px 1px rgba(0,0,0,.25)}
.ghead.dropover{outline:3px solid #fff}
.garrow{width:14px;text-align:center;font-size:12px}
.gname{flex:1;min-width:0;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gcount{font-size:12px;background:rgba(0,0,0,.22);border-radius:10px;padding:1px 8px}
.gmore{border:0;background:rgba(255,255,255,.3);color:#fff;border-radius:6px;padding:0 8px;cursor:pointer;font-size:16px;font-weight:700;line-height:20px}
.gmore:hover{background:rgba(255,255,255,.55)}
.gmenu{position:fixed;z-index:30;background:#fff;color:#1F2937;border-radius:12px;box-shadow:0 8px 28px rgba(30,20,60,.35);padding:6px;min-width:250px;display:flex;flex-direction:column}
.gmenu button{border:0;background:transparent;text-align:left;padding:9px 12px;border-radius:8px;font:inherit;cursor:pointer}
.gmenu button:hover{background:var(--vl)}
.gmenu button.danger{color:#DC2626}
.gcolors{display:flex;gap:6px;padding:8px 12px 6px;align-items:center}
.gcolors span{font-size:13px;color:#6B7280;margin-right:4px}
.gcolors .sw{width:20px;height:20px;border-radius:50%;padding:0;border:2px solid #fff;box-shadow:0 0 0 1px #D1D5DB}
.gcolors .sw.cur{box-shadow:0 0 0 2px #1F2937}
.gbody{margin:3px 0 0 9px;padding-left:6px;border-left:3px solid}
.thumb{width:84px;height:60px;object-fit:contain;flex-shrink:0;border-radius:8px;background:#fff;border:1px solid #DDD6FE;cursor:zoom-in}
.att .nm{min-width:0;overflow-wrap:anywhere}
.labgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:12px;margin:6px 0}
.labcard{border:1.5px solid #DDD6FE;border-radius:16px;padding:14px 10px;text-align:center;cursor:pointer;background:#FAF8FF;display:flex;flex-direction:column;align-items:center;gap:5px}
.labcard:hover{border-color:#7C3AED;background:#F3EEFF}
.labcard.off{opacity:.65}
.labav{border-radius:50%;color:#fff;font-weight:800;display:flex;align-items:center;justify-content:center;position:relative;flex-shrink:0}
.labbadge{position:absolute;top:-4px;right:-6px;background:#EF4444;color:#fff;border-radius:999px;font-size:12px;font-weight:800;min-width:20px;height:20px;line-height:20px;padding:0 5px;box-sizing:border-box;text-align:center}
.labname{font-weight:700;color:#1F2937}
.labnew{background:#FEE2E2;color:#B91C1C;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:700}
.labadd{border:1.5px dashed #C4B5FD;border-radius:14px;padding:10px 12px}
.labme{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:6px}
.labsplit{display:grid;grid-template-columns:minmax(230px,330px) 1fr;gap:14px;min-height:300px}
@media(max-width:760px){.labsplit{grid-template-columns:1fr}}
.lablist{max-height:56vh;overflow:auto;border:1px solid #E5E7EB;border-radius:12px;padding:6px}
.labgroup{font-weight:700;color:#5B21B6;font-size:13px;padding:8px 6px 3px}
.labrow{padding:8px 10px;border-radius:10px;cursor:pointer;position:relative}
.labrow:hover{background:#F3EEFF}.labrow.on{background:#EDE9FE}
.labrname{font-weight:600;padding-right:74px;overflow-wrap:anywhere}
.labchip{position:absolute;right:8px;top:8px;border-radius:999px;font-size:11px;font-weight:800;padding:2px 8px;color:#fff;background:#EF4444}
.labchip.changed{background:#F59E0B}
.labread-box{border:1px solid #E5E7EB;border-radius:12px;padding:14px;max-height:56vh;overflow:auto;background:#fff}
.labtitle{font-size:19px;font-weight:800;color:#1F2937}
.labsec{font-weight:700;color:#5B21B6;margin-top:12px}
.labtext{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.5}
.labtabs{display:flex;gap:6px;margin:4px 0}
.labnew.msgs{background:#DBEAFE;color:#1D4ED8}
.labchip.msgc{background:#2563EB}
.msgbox{border:1px solid #E5E7EB;border-radius:12px;background:#FAFAFF;padding:8px;margin-top:6px}
.msglist{max-height:240px;overflow:auto;display:flex;flex-direction:column;gap:6px;padding:2px}
.msg{max-width:82%;background:#fff;border:1px solid #E5E7EB;border-radius:12px 12px 12px 4px;padding:7px 10px;align-self:flex-start}
.msg.mine{align-self:flex-end;background:#EDE9FE;border-color:#DDD6FE;border-radius:12px 12px 4px 12px}
.msg.unread{border-color:#F59E0B;box-shadow:0 0 0 2px #FDE68A}
.msgmeta{font-size:11.5px;color:#6B7280;font-weight:600;margin-bottom:2px}
.msgtext{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.4}
.msgsend{display:flex;gap:6px;align-items:flex-end;margin-top:8px}
.msgin{flex:1;min-height:0!important;height:auto;resize:vertical;border:1px solid #DDD6FE;border-radius:10px;padding:7px 9px;font:inherit;background:#fff}
.msgunread{border:1px solid #FDE68A;background:#FFFBEB;border-radius:12px;padding:4px;margin-bottom:6px}
.room{position:relative;border-radius:16px;padding:18px 12px 10px;display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:6px 4px;min-height:300px;
  background:linear-gradient(#E0E7FF 0,#E0E7FF 26px,#C7D2FE 26px,#C7D2FE 30px,#EEF2FF 30px,#EEF2FF 58%,#E7D8C9 58%,#DCC7B1 100%)}
.roomempty{grid-column:1/-1;text-align:center;color:#6B7280;padding:60px 10px}
.station{position:relative;display:flex;flex-direction:column;align-items:center;cursor:pointer;border-radius:14px;padding:2px 2px 8px;transition:background .15s}
.station:hover{background:rgba(255,255,255,.55)}
.stfig{line-height:0}.stfig svg{max-width:100%;height:auto}
.bubwrap{height:44px;display:flex;align-items:flex-end;justify-content:center;width:100%}
.bubble{background:#fff;border:1.5px solid #C4B5FD;border-radius:12px;padding:4px 10px;font-size:12.5px;font-weight:600;color:#4C1D95;max-width:190px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;box-shadow:0 2px 6px rgba(0,0,0,.08)}
.bubble.msgb{border-color:#60A5FA;color:#1D4ED8}.bubble.newb{border-color:#FCA5A5;color:#B91C1C}
.stbadge{top:46px;right:24px}
.stname{font-weight:700;color:#1F2937;margin-top:2px}
.ststate{font-size:12px;color:#6B7280;text-align:center}.ststate.work{color:#047857;font-weight:700}
.st-work .fig{animation:stbob 1.6s ease-in-out infinite}
.st-work .arm{transform-origin:128px 109px;animation:starm 1.1s ease-in-out infinite}
.st-work .bub{animation:stbub 1.8s linear infinite}.st-work .b2{animation-delay:.6s}.st-work .b3{animation-delay:1.2s}
@keyframes stbob{0%,100%{transform:translateY(0)}50%{transform:translateY(-3px)}}
@keyframes starm{0%,100%{transform:rotate(0)}50%{transform:rotate(-9deg)}}
@keyframes stbub{0%{transform:translateY(0);opacity:.9}100%{transform:translateY(-34px);opacity:0}}
@media(prefers-reduced-motion:reduce){.st-work .fig,.st-work .arm,.st-work .bub{animation:none}}
.viewer{position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(15,10,35,.88);z-index:50;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;padding:16px;box-sizing:border-box;cursor:zoom-out}
.viewer img{max-width:100%;max-height:calc(100% - 60px);object-fit:contain;background:#fff;border-radius:10px;box-shadow:0 10px 40px rgba(0,0,0,.5)}
.viewer .cap{color:#fff;font-weight:600;display:flex;gap:12px;align-items:center;flex-wrap:wrap;justify-content:center}
.warn{color:#B45309;font-size:12px;white-space:normal;margin-top:2px}
.muted{color:#9CA3AF}
.drop{border:2px dashed #C4B5FD;border-radius:12px;padding:12px;margin-top:8px}
.drop.over{background:var(--vl)}
.topline{display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;gap:8px;flex-wrap:wrap}
.secgrid{display:grid;grid-template-columns:1fr 1fr;gap:6px 14px}
.secopt{display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid #DDD6FE;border-radius:10px;cursor:pointer}
.modal.wide{width:min(1180px,96vw)}
.dsgrid{display:flex;gap:16px;flex-wrap:wrap;overflow:auto;min-height:0}
.dsleft{flex:1 1 360px;display:flex;flex-direction:column;gap:8px;min-width:300px}
.dsright{flex:1.4 1 460px;display:flex;flex-direction:column;gap:8px;min-width:320px}
.dsopt{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.dsopt input[type=text],.dsopt select{flex:1;min-width:120px}
.dsopt select,.dsleft select{border:1px solid #DDD6FE;border-radius:10px;padding:9px 10px;background:#fff;font:inherit}
.dstext{min-height:240px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13px;white-space:pre}
.dsprev{border:1px solid #E5E7EB;border-radius:12px;background:#fff;padding:4px}
.dsprev svg{width:100%;height:auto;display:block}
.dsprev svg.tlcplate{width:auto;max-width:100%;margin:0 auto}
.dssum{white-space:pre-wrap;font-size:13px;color:#374151;background:#F5F3FF;border-radius:10px;padding:8px 10px}
.dssum:empty{display:none}
table.grid{border-collapse:collapse;width:100%;font-size:13px}
table.grid th{background:#EDE9FE;color:#5B21B6;font-weight:600;padding:5px 6px;text-align:left;white-space:nowrap}
table.grid td{padding:2px;border-bottom:1px solid #F3F4F6}
table.grid input,table.grid select{width:100%;border:1px solid #E5E7EB;border-radius:6px;padding:5px 6px;font:inherit;font-size:13px;background:#fff}
table.grid .gcomp{display:block;padding:5px 6px;color:#5B21B6;font-weight:600;white-space:nowrap}
.gdel{border:0;background:transparent;color:#EF4444;cursor:pointer;font-size:14px}
.gridwrap{display:flex;flex-direction:column;gap:8px;align-items:flex-start;max-width:100%;overflow:auto}
.platebox{overflow:auto;max-width:100%}
table.plate{border-collapse:collapse;font-size:11px}
table.plate th{color:#6B7280;font-weight:600;padding:2px 4px}
table.plate td{padding:1px}
table.plate input{width:46px;border:1px solid #E5E7EB;border-radius:5px;padding:4px;font:inherit;font-size:11px;text-align:center;background:#fff}
.modal-bg{position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(30,20,60,.45);display:flex;align-items:center;justify-content:center;z-index:10;padding:12px;box-sizing:border-box;overflow:auto}
.modal{background:#fff;border-radius:18px;padding:20px;width:min(760px,92vw);max-width:100%;max-height:calc(100vh - 24px);max-height:calc(100dvh - 24px);overflow-y:auto;box-sizing:border-box;display:flex;flex-direction:column;gap:10px;margin:auto}
.modal>*{flex-shrink:0}
.modal .btns{position:sticky;bottom:-20px;background:#fff;padding:10px 0 4px;margin-bottom:-4px}
.modal textarea{min-height:300px}
.modal input{border:1px solid #DDD6FE;border-radius:10px;padding:10px 12px;outline:none}
.modal .btns{display:flex;gap:8px;justify-content:flex-end}
/* ===================== Aspetto «calmo» (ispirato a Notion, Linear, Apple Notes) ===================== */
:root{--ink:#1B1B1F;--ink2:#3F3F46;--mut:#71717A;--line:#E6E6EB;--line2:#D9D9E0;--soft:#F5F5F7;--side:#F7F7F9;
  --acc:#6D46E8;--acc2:#5B36D6;--accs:#F1ECFF;--ring:0 0 0 3px rgba(109,70,232,.16);--r:10px;
  --sh1:0 1px 2px rgba(16,16,24,.05);--sh3:0 12px 40px rgba(16,16,24,.16),0 2px 6px rgba(16,16,24,.06)}
body{background:#fff;color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI Variable","Segoe UI",Inter,"Helvetica Neue",Arial,sans-serif;font-size:15px;-webkit-font-smoothing:antialiased}
::selection{background:#E4DBFF}
*{scrollbar-width:thin;scrollbar-color:#D4D4DA transparent}
::-webkit-scrollbar{width:10px;height:10px}::-webkit-scrollbar-thumb{background:#D4D4DA;border-radius:10px;border:3px solid transparent;background-clip:content-box}

/* ---- barra laterale */
aside{background:var(--side);color:var(--ink);border-right:1px solid var(--line);padding:16px 12px 12px;gap:8px;width:282px}
.logo{font-size:15px;font-weight:700;letter-spacing:-.01em;margin:2px 6px 6px;color:var(--ink)}
aside .btn{background:transparent;color:var(--ink2);border:1px solid transparent;box-shadow:none;font-weight:550;font-size:13.5px;padding:7px 10px;border-radius:8px;text-align:left}
aside .btn:hover{background:#EDEDF1;filter:none}
aside #btnNew{background:var(--acc);color:#fff;text-align:center;box-shadow:var(--sh1)}
aside #btnNew:hover{background:var(--acc2)}
aside #btnNewGroup{text-align:center;border-color:var(--line2);background:#fff}
aside #btnLangTop{border-color:var(--line2);background:#fff;font-size:12px!important;padding:4px 8px!important;color:var(--mut)}
aside #btnUpdateNow{background:#10B981;color:#fff;text-align:center}
aside .sbrow .btn{text-align:center;font-size:13px}
aside #btnLab{text-align:left}
.sbsearch{position:relative}
#search{background:#fff;border:1px solid var(--line2);border-radius:8px;padding:8px 54px 8px 10px;font-size:14px;color:var(--ink);-webkit-text-fill-color:var(--ink)}
#search:focus{border-color:var(--acc);box-shadow:var(--ring)}
.kbd{display:inline-flex;align-items:center;gap:2px;font:600 11px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:var(--mut);background:var(--soft);border:1px solid var(--line2);border-bottom-width:2px;border-radius:5px;padding:3px 5px}
.sbsearch .kbd{position:absolute;right:8px;top:50%;transform:translateY(-50%);cursor:pointer}
#list{background:transparent;padding:2px 0 8px;border-radius:0;border-bottom:1px solid var(--line)}
.item{color:var(--ink2);border-radius:7px;padding:6px 10px;margin-bottom:1px}
.item:hover{background:#EDEDF1}
.item.sel{background:#fff;color:var(--ink);box-shadow:var(--sh1),0 0 0 1px var(--line)}
.it-name{font-weight:550;font-size:14px}
.it-date{font-size:11.5px;color:var(--mut);opacity:1}
.ghead{background:transparent!important;color:var(--ink);text-shadow:none;padding:5px 6px;border-radius:7px;font-size:13.5px}
.ghead:hover{background:#EDEDF1!important}
.ghead::before{content:"";width:8px;height:8px;border-radius:3px;background:var(--gc,#A1A1AA);flex:none;order:1}
.garrow{order:0;color:var(--mut)}.gname{order:2;font-weight:650}.gcount{order:3}
.ghead>*:last-child{order:4}
.gcount{background:transparent;color:var(--mut);font-weight:500;padding:0 4px}
.gmore{background:transparent;color:var(--mut);opacity:0;transition:opacity .12s}
.ghead:hover .gmore,.gmore:focus{opacity:1}.gmore:hover{background:#E2E2E8}
.ghead.dropover{outline:2px solid var(--acc)}
.gbody{border-left:1px solid var(--line2)!important;margin-left:12px;padding-left:4px}
.sbnote{color:var(--mut);font-size:12.5px}
.labbadge{background:#EF4444}

@media (max-width:900px){aside{width:228px;padding:12px 8px}.it-date{display:none}main{padding:18px 16px 60px}input.title{font-size:24px}}
/* ---- area principale */
main{background:#fff;padding:26px clamp(18px,4vw,56px) 80px}
main>*{max-width:940px;margin-left:auto!important;margin-right:auto!important}
.card{background:#fff;border:1px solid var(--line);border-radius:12px;box-shadow:none;padding:16px 18px}
.card.active{border-color:#CDBDFF;box-shadow:var(--ring)}
main>.card:first-child{border:0;padding:4px 0 6px;background:transparent}
input.title{background:transparent;font-size:30px;font-weight:750;letter-spacing:-.02em;padding:4px 6px;margin-left:-6px;border-radius:8px;color:var(--ink)}
input.title:hover{background:var(--soft)}input.title:focus{background:transparent;box-shadow:var(--ring)}
input.title::placeholder{color:#B4B4BC}
.row{gap:6px;margin-top:8px}
.row input,.row select{border:1px solid transparent;background:var(--soft);border-radius:8px;padding:6px 10px;font-size:14px;color:var(--ink2)}
.row input:hover,.row select:hover{border-color:var(--line2)}
.row input:focus,.row select:focus{border-color:var(--acc);background:#fff;box-shadow:var(--ring)}
#groupsel{max-width:260px}
.row .spacer{flex:1}
.h2{color:var(--ink);font-size:15px;font-weight:650;letter-spacing:-.005em}
textarea{background:#fff;border:1px solid var(--line);border-radius:10px;font-size:15px;line-height:1.6;color:var(--ink);padding:11px 13px}
textarea:hover{border-color:var(--line2)}
textarea:focus,.row input:focus{border-color:var(--acc);box-shadow:var(--ring)}
textarea::placeholder,input::placeholder{color:#A1A1AA}
.muted{color:var(--mut)}
.att{background:var(--soft);border:1px solid var(--line);border-radius:10px;padding:6px 10px}
.drop{border:1.5px dashed var(--line2);border-radius:12px}
.drop.over{background:var(--accs);border-color:var(--acc)}
select{border:1px solid var(--line2);border-radius:8px}
select:focus{border-color:var(--acc);box-shadow:var(--ring)}

/* ---- pulsanti: uno solo pieno (l'azione principale), gli altri sobri */
.btn{background:#fff;color:var(--ink2);border:1px solid var(--line2);border-radius:8px;padding:7px 12px;font-weight:550;font-size:14px;box-shadow:var(--sh1);transition:background .12s,border-color .12s,color .12s}
.btn:hover{filter:none;background:var(--soft);border-color:#C9C9D2}
.btn:focus-visible{outline:none;box-shadow:var(--ring)}
.btn.small{padding:4px 9px;font-size:13px}
.violet,.green,.blue,.orange,.pink,.grey{background:#fff;color:var(--ink2)}
.btn.red{color:#DC2626;border-color:#F3C4C4}.btn.red:hover{background:#FEF2F2;border-color:#EBA0A0}
.btn.primary,.modal .btns .btn.green,.modal .btns .btn.violet,.modal .btn.green:not(.small),#btnLinkGo{background:var(--acc);color:#fff;border-color:var(--acc)}
.btn.primary:hover,.modal .btns .btn.green:hover,.modal .btns .btn.violet:hover,.modal .btn.green:not(.small):hover{background:var(--acc2);border-color:var(--acc2)}
.modal .btns .btn.grey,.modal .btn.grey{background:#fff;color:var(--ink2)}
#dsquick .btn{border-radius:999px;font-size:13.5px;padding:6px 12px}
#btnDel{padding:7px 10px}

/* ---- barra dell'assistente */
.aicard{background:#FBFAFF;border-color:#ECE7FB}
.ailabel{color:var(--acc2);font-size:13px}
.aibtn2{border-color:#E2DAFB;color:#4C2BB8;font-size:13px;padding:5px 12px}
.aibtn2.primary{background:var(--acc);border-color:var(--acc)}
select.aichip{background:#fff;border-color:var(--line);font-size:12.5px;color:var(--mut)}

/* ---- finestre e menu */
.modal-bg{background:rgba(24,24,32,.32);-webkit-backdrop-filter:blur(3px);backdrop-filter:blur(3px)}
.modal{border-radius:14px;box-shadow:var(--sh3);padding:22px 24px;border:1px solid var(--line)}
.modal .btns{border-top:1px solid var(--line);padding-top:12px;margin-top:4px}
.modal .h2{font-size:17px}
.gmenu{border-radius:10px;border:1px solid var(--line);box-shadow:var(--sh3);padding:5px;min-width:240px}
.gmenu button{padding:8px 10px;border-radius:7px;font-size:14px;color:var(--ink2)}
.gmenu button:hover{background:var(--soft)}
#msgBanner,#enBanner{border-width:1px!important;border-radius:10px!important;font-weight:550!important}

/* ---- comandi rapidi (⌘K) */
.palette-bg{position:fixed;inset:0;background:rgba(24,24,32,.28);-webkit-backdrop-filter:blur(2px);backdrop-filter:blur(2px);z-index:60;display:flex;justify-content:center;align-items:flex-start;padding-top:12vh}
.palette{width:min(620px,92vw);background:#fff;border-radius:14px;box-shadow:var(--sh3);border:1px solid var(--line);overflow:hidden;display:flex;flex-direction:column;max-height:70vh}
.palette input{border:0;border-bottom:1px solid var(--line);padding:16px 18px;font-size:17px;outline:none;color:var(--ink)}
.palette .plist{overflow:auto;padding:6px}
.palette .psec{font-size:11.5px;font-weight:650;color:var(--mut);text-transform:uppercase;letter-spacing:.05em;padding:10px 12px 4px}
.palette .pitem{display:flex;align-items:center;gap:10px;padding:8px 12px;border-radius:8px;cursor:pointer;color:var(--ink2)}
.palette .pitem .pi{width:22px;text-align:center;flex:none}
.palette .pitem .pt{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.palette .pitem .ps{font-size:12px;color:var(--mut);flex:none;max-width:40%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.palette .pitem.on{background:var(--accs);color:var(--ink)}
.palette .pfoot{border-top:1px solid var(--line);padding:8px 14px;font-size:12px;color:var(--mut);display:flex;gap:14px}
.palette .pempty{padding:18px;color:var(--mut);text-align:center}
.rxrows{display:flex;flex-direction:column;gap:8px}
.rxrow{border:1px solid var(--line,#E5E7EB);border-radius:10px;padding:8px 10px;display:flex;flex-direction:column;gap:4px}
.rxline{display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.rxline select{flex:0 0 auto;max-width:190px}.rxline input{flex:1 1 220px;min-width:0}
.rxinfo{font-size:13px;line-height:1.4;word-break:break-word}.rxinfo a{color:var(--b,#2563EB)}
.rxok{color:#059669}.rxnew{color:#B45309}.rxwarn{color:#B91C1C;font-size:13px}
.rxims{display:flex;flex-direction:column;gap:6px}
.rxres{display:flex;flex-direction:column;gap:12px}
.rxsec{display:flex;flex-direction:column;gap:6px}.rxh{font-weight:700;font-size:14px}
.rxhit{border:1px solid var(--line,#E5E7EB);border-radius:10px;padding:8px 10px;font-size:13.5px;cursor:default;word-break:break-word}
.rxhit[onclick],.rxres .rxhit:hover{background:#FAFAFF}
.rxhit a{color:var(--b,#2563EB);font-weight:600;text-decoration:none}.rxhit a:hover{text-decoration:underline}
.rxbadge{display:inline-block;margin-left:6px;padding:1px 8px;border-radius:99px;background:#F3F4F6;color:#4B5563;font-size:11.5px;font-weight:600}
.rxbadge.ok{background:#D1FAE5;color:#065F46}
.synprev{display:flex;flex-direction:column;gap:10px;border:1px solid var(--line,#E5E7EB);border-radius:12px;padding:10px;background:#fff;overflow-x:auto}
.synprev svg{max-width:100%;height:auto;display:block;margin:0 auto}
.synout{display:flex;flex-direction:column;gap:10px}.synul{margin:6px 0 0 18px;padding:0;font-size:13px}.synul li{margin:2px 0}
.rxbadge.bad{background:#FEE2E2;color:#991B1B}
.syndiag summary{cursor:pointer;font-size:13px;font-weight:600}.syndiag{display:flex;flex-direction:column;gap:3px}
.synprev .synnode{cursor:pointer}.synprev .synnode:hover{fill-opacity:.05}
.synpick{display:flex;gap:6px;align-items:center;font-size:13px;font-weight:600;color:#5B4BC4}
</style>
</head>
<body>
<div class="app">
  <aside>
    <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:6px">
      <div class="logo">🔬 Diario del Ricercatore</div>
      <button class="btn ghost" id="btnLangTop" style="padding:6px 9px;font-size:13px;white-space:nowrap" title="Interface in English / Interfaccia in italiano">🇬🇧 English</button>
    </div>
    <button class="btn green" id="btnUpdateNow" hidden style="width:100%;margin-bottom:8px">⬆️ Nuova versione: aggiorna ora</button>
    <div class="sbrow">
      <button class="btn orange" id="btnNew" style="flex:1.25" title="Nuovo esperimento">＋ Esperimento</button>
      <button class="btn ghost" id="btnNewGroup" style="flex:1" title="Crea un gruppo per raggruppare gli esperimenti">📁＋ Gruppo</button>
    </div>
    <div class="sbsearch"><input id="search" placeholder="🔍 Cerca esperimento…"><span class="kbd" id="kbdK" title="Comandi rapidi: cerca un esperimento o un comando">⌘K</span></div>
    <div id="list"></div>
    <button class="btn ghost" id="btnLab" style="width:100%;margin-top:8px;position:relative" title="Gli studenti del tuo laboratorio e il loro lavoro">🏛️ Laboratorio <span id="labCount" class="labbadge" hidden style="position:static;display:none;margin-left:6px"></span></button>
    <div class="sbrow" style="margin-top:8px">
      <button class="btn ghost" id="btnMenuDocs" style="flex:1" title="Cartella dei documenti, documento unico di progetto, Google Drive">📂 Documenti ▾</button>
      <button class="btn ghost" id="btnMenuSet" style="flex:1" title="Settore, chiavi API, lingua, icona sul Desktop">⚙️ Impostazioni ▾</button>
    </div>
    <div class="sbrow">
      <button class="btn ghost" style="flex:1" id="btnArchive">📦 Archivio</button>
      <button class="btn ghost" id="btnQuit" style="flex:1" title="Salva e ferma il Diario">⏻ Chiudi</button>
    </div>
    <div hidden>
    <button class="btn ghost" id="btnUpdate">⬆️ Cerca aggiornamenti</button>
    <button class="btn ghost" id="btnMulti">💻 Usa su più computer</button>
    <button class="btn ghost" id="btnSector">🧭 Settore</button>
    <button class="btn ghost" id="btnSync" title="Salva Word e copia di sicurezza nella cartella di Google Drive">☁️ Sincronizza con Drive</button>
    <button class="btn ghost" id="btnMerge" title="Crea un unico Word con tutti gli esperimenti di un gruppo o di un progetto">📚 Documento di progetto</button>
    <button class="btn ghost" id="btnSynth" title="Con l'AI: schema delle reazioni svolte e presentazione PowerPoint del gruppo o del progetto">🧭 Schema e presentazione</button>
    <button class="btn ghost" id="btnDocs" title="Apre la cartella con i Word e gli allegati, ordinati per gruppo e sottogruppo">📂 Cartella documenti</button>
    <button class="btn ghost" id="btnReorg" title="Rimette in ordine tutti i documenti gia' esistenti (gruppo / sottogruppo / esperimento). Non cancella nulla.">🗂️ Riordina documenti</button>
    <button class="btn ghost" id="btnUiLang" title="Change the interface language / Cambia la lingua dell'interfaccia">🌐 English</button>
    <button class="btn ghost" id="btnShortcut" title="Crea l'icona del Diario sulla Scrivania, cosi' si apre con un doppio clic">🖥️ Crea icona sul Desktop</button>
    <button class="btn ghost" id="btnKey">🔑 Chiavi API e impostazioni</button>
    </div>
  </aside>
  <main>
    <div class="card">
      <input id="name" class="title" placeholder="Nome dell'esperimento (es. NG012 – step 3)">
      <div class="row">
        <input id="date" placeholder="Data" title="Data">
        <input id="project" placeholder="Progetto / molecola target" title="Progetto / molecola target">
        <select id="groupsel" title="Gruppo"></select>
        <span class="spacer"></span>
        <button class="btn" id="btnSave" title="Salva (⌘S / Ctrl+S). Il Diario salva comunque da solo mentre scrivi.">💾 Salva</button>
        <button class="btn primary" id="btnExport" title="Crea un documento Word di questo esperimento">📄 Esporta in Word</button>
        <button class="btn red" id="btnDel" title="Elimina esperimento">🗑</button>
      </div>
    </div>
    <div id="msgBanner" hidden style="background:#FEF3C7;border:2px solid #F59E0B;color:#92400E;border-radius:14px;padding:10px 14px;margin-bottom:12px;font-weight:600;cursor:pointer"></div>
    <div id="enBanner" hidden style="background:#DBEAFE;border:2px solid #3B82F6;color:#1E3A8A;border-radius:14px;padding:10px 14px;margin-bottom:12px;font-weight:600">🇬🇧 Stai guardando la versione inglese. Le modifiche che fai qui cambiano solo il documento «English version»; il testo originale non viene toccato.</div>
    <div class="card aicard" id="aibar">
      <div class="aihead">
        <span class="ailabel" id="ailabel"></span>
        <span style="flex:1"></span>
        <select id="lang" class="aichip" title="Lingua in cui scrivi questa voce (l'AI e il Word la useranno)">
          <option value="">🌐 Lingua della voce: nativa</option>
          <option value="en">🇬🇧 Lingua della voce: English</option>
        </select>
        <select id="engine" class="aichip" title="Quale intelligenza artificiale usare">
          <option value="claude">🟣 Claude</option>
          <option value="gemini">🔵 Gemini</option>
        </select>
      </div>
      <div class="aiacts" id="aiacts">
        <button class="aibtn2 view" id="btnView" hidden title="Passa dal testo originale alla versione inglese e viceversa">🇬🇧 Vedi versione inglese</button>
      </div>
    </div>
    <div id="sections"></div>
    <div class="card">
      <div class="topline">
        <div class="h2" style="margin:0">📈 Dati e grafici</div>
      </div>
      <div id="dsquick" class="dsopt" style="margin-top:8px"></div>
      <div id="dslist" style="margin-top:8px"></div>
    </div>
    <div class="card">
      <div class="topline">
        <div class="h2" style="margin:0">📎 Allegati</div>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <button class="btn orange" id="btnChem" title="Apre l'app ChemDraw">⚗️ Apri ChemDraw</button>
        <button class="btn orange" id="btnPasteChem" title="Incolla nell'esperimento la struttura copiata da ChemDraw (Cmd+C / Ctrl+C in ChemDraw)">📋 Incolla da ChemDraw</button>
          <button class="btn violet" id="btnDraw" title="Disegna una molecola o uno schema e allegalo all'esperimento">🧪 Disegna molecola</button>
          <button class="btn green" id="btnRxn" title="Cerca se la stessa reazione, con le stesse sostanze, è già stata fatta: nel Diario, negli articoli e nei brevetti">🔎 Reazione già fatta?</button>
          <button class="btn blue" id="btnAdd">＋ Aggiungi file</button>
        </div>
      </div>
      <input type="file" id="filepick" multiple style="display:none">
      <div class="drop" id="drop">
        <div id="attlist"></div>
        <div class="muted" style="margin-top:8px;font-size:13px">💡 <b>Per vedere gli schemi nel Word:</b> in ChemDraw seleziona la struttura, premi ⌘C e poi ⌘V su questa pagina, fuori dai campi di testo (oppure salva lo schema come PNG e trascinalo qui). Il file .cdx/.cdxml resta allegato come originale modificabile. Le immagini PNG/JPG compaiono nel documento Word.</div>
      </div>
    </div>
    <div class="card" id="msgcard" hidden>
      <div class="h2" style="margin:0 0 6px">💬 Messaggi con il supervisore</div>
      <div id="msgbody"></div>
    </div>
  </main>
</div>
<script>
const TOKEN = "__TOKEN__";
const JSME_URL = "__JSME__";
// ---------- Interfaccia in inglese ----------
const UI_LANG = "__UILANG__";
const EN_PAIRS = [
["🔬 Diario del Ricercatore", "🔬 Researcher's Diary"],
["＋ Esperimento", "＋ Experiment"],
["📁＋ Gruppo", "📁＋ Group"],
["Crea un gruppo per raggruppare gli esperimenti", "Create a group to organise experiments"],
["🔍 Cerca esperimento…", "🔍 Search experiments…"],
["🧭 Settore", "🧭 Field"],
["☁️ Sincronizza con Drive", "☁️ Sync with Drive"],
["Salva Word e copia di sicurezza nella cartella di Google Drive", "Save Word files and a backup copy to the Google Drive folder"],
["📚 Documento di progetto", "📚 Project document"],
["Crea un unico Word con tutti gli esperimenti di un gruppo o di un progetto", "Create a single Word file with all experiments of a group or project"],
["📂 Cartella documenti", "📂 Documents folder"],
["Apre la cartella con i Word e gli allegati, ordinati per gruppo e sottogruppo", "Opens the folder with Word files and attachments, organised by group and subgroup"],
["🗂️ Riordina documenti", "🗂️ Reorganise documents"],
["Rimette in ordine tutti i documenti gia' esistenti (gruppo / sottogruppo / esperimento). Non cancella nulla.", "Reorganises all existing documents (group / subgroup / experiment). Nothing is deleted."],
["⏻ Chiudi il Diario", "⏻ Close the Diary"],
["Salva e ferma il Diario", "Save and stop the Diary"],
["🔑 Chiavi API e impostazioni", "🔑 API keys and settings"],
["Nome dell'esperimento (es. NG012 – step 3)", "Experiment name (e.g. NG012 – step 3)"],
["Data", "Date"],
["Progetto / molecola target", "Project / target molecule"],
["💾 Salva", "💾 Save"],
["Apre l'app ChemDraw", "Opens the ChemDraw app"],
["📄 Esporta in Word", "📄 Export to Word"],
["Crea un documento Word di questo esperimento", "Create a Word document of this experiment"],
["Elimina esperimento", "Delete experiment"],
["📁 Gruppo:", "📁 Group:"],
["🌐 Lingua della voce: nativa", "🌐 Entry language: native"],
["🇬🇧 Lingua della voce: English", "🇬🇧 Entry language: English"],
["Lingua in cui scrivi questa voce (l'AI e il Word la useranno)", "Language you write this entry in (AI and Word will use it)"],
["Quale intelligenza artificiale usare", "Which AI to use"],
["📈 Dati e grafici", "📈 Data and charts"],
["📎 Allegati (ChemDraw e altri file)", "📎 Attachments (ChemDraw and other files)"],
["📋 Incolla da ChemDraw", "📋 Paste from ChemDraw"],
["Incolla nell'esperimento la struttura copiata da ChemDraw (Cmd+C / Ctrl+C in ChemDraw)", "Paste the structure copied from ChemDraw into the experiment (Cmd+C / Ctrl+C in ChemDraw)"],
["🧪 Disegna molecola", "🧪 Draw molecule"],
["Disegna una molecola o uno schema e allegalo all'esperimento", "Draw a molecule or scheme and attach it to the experiment"],
["＋ Aggiungi file", "＋ Add file"],
["🎯 Obiettivo", "🎯 Objective"],
["🎯 Obiettivo e ipotesi", "🎯 Objective and hypothesis"],
["Qual è lo scopo dell'esperimento?", "What is the purpose of the experiment?"],
["Domanda biologica e ipotesi da verificare.", "Biological question and hypothesis to test."],
["Bersaglio, composti, domanda a cui risponde il saggio.", "Target, compounds, question the assay answers."],
["Ceppi, composti e domanda a cui risponde l'esperimento.", "Strains, compounds and question the experiment answers."],
["Domanda di ricerca, ipotesi, metrica di successo.", "Research question, hypothesis, success metric."],
["🧪 Procedura sperimentale", "🧪 Experimental procedure"],
["Scrivi qui appunti e procedura, anche in modo disordinato: l'AI li metterà in forma.", "Write your notes and procedure here, even messily: the AI will put them in shape."],
["🧫 Saggio e condizioni", "🧫 Assay and conditions"],
["Bersaglio/enzima, composti e concentrazioni, tampone, incubazione, rivelazione, controlli…", "Target/enzyme, compounds and concentrations, buffer, incubation, detection, controls…"],
["🧬 Materiali e metodi", "🧬 Materials and methods"],
["Linee cellulari e passaggio, trattamenti, anticorpi (diluizioni, lotti), kit, protocollo…", "Cell lines and passage, treatments, antibodies (dilutions, lots), kits, protocol…"],
["🦠 Materiali e metodi", "🦠 Materials and methods"],
["Ceppi, terreni, condizioni di crescita, inoculo, metodo (CFU, MIC, curve), controlli…", "Strains, media, growth conditions, inoculum, method (CFU, MIC, curves), controls…"],
["🔧 Preparazione e condizioni di misura", "🔧 Preparation and measurement conditions"],
["Materiale e lotto, processo, parametri, strumento e calibrazione, condizioni ambientali…", "Material and lot, process, parameters, instrument and calibration, environmental conditions…"],
["💻 Metodo e configurazione", "💻 Method and configuration"],
["Dati e versione, modello, iperparametri, seed, hardware, comando eseguito…", "Data and version, model, hyperparameters, seed, hardware, command run…"],
["📊 Risultati e osservazioni", "📊 Results and observations"],
["Rese, aspetto, TLC, NMR, osservazioni…", "Yields, appearance, TLC, NMR, observations…"],
["📊 Risultati (IC50, Ki, inibizione)", "📊 Results (IC50, Ki, inhibition)"],
["Valori ottenuti, confronto con i riferimenti, osservazioni…", "Values obtained, comparison with references, observations…"],
["Espressione, bande, immagini, repliche, osservazioni…", "Expression, bands, images, replicates, observations…"],
["📊 Risultati (conte, MIC, crescita)", "📊 Results (counts, MIC, growth)"],
["Conte, MIC, tempi di raddoppio, osservazioni…", "Counts, MIC, doubling times, observations…"],
["📊 Misure e risultati", "📊 Measurements and results"],
["Valori misurati, incertezze, confronto con le attese…", "Measured values, uncertainties, comparison with expectations…"],
["📊 Risultati e metriche", "📊 Results and metrics"],
["Metriche, confronti con la baseline, osservazioni…", "Metrics, comparison with baseline, observations…"],
["📝 Note e prossimi passi", "📝 Notes and next steps"],
["✨ Stila", "✨ Draft"],
["🔤 Correggi", "🔤 Proofread"],
["🌍 Versione inglese (nuovo Word)", "🌍 English version (new Word file)"],
["💡 Suggerisci titolo", "💡 Suggest title"],
["🪄 Istruzione libera", "🪄 Free instruction"],
["Nessun allegato. Aggiungi o trascina qui i tuoi schemi ChemDraw.", "No attachments. Add or drag your ChemDraw schemes here."],
["💡 Per vedere gli schemi nel Word:", "💡 To see the schemes in Word:"],
["Per vedere gli schemi nel Word:", "To see the schemes in Word:"],
["Nessuna tabella di dati. Aggiungi misure, curve dose-risposta o confronti tra gruppi: compaiono anche nel Word.", "No data tables. Add measurements, dose-response curves or group comparisons: they also appear in the Word file."],
["＋ Scegli lo strumento", "＋ Choose a tool"],
["＋ Altri strumenti…", "＋ More tools…"],
["Apri", "Open"],
["Chiudi", "Close"],
["Annulla", "Cancel"],
["Salva", "Save"],
["💾 Salva i dati", "💾 Save data"],
["🖼️ Salva e allega il grafico", "🖼️ Save and attach chart"],
["✅ Sostituisci", "✅ Replace"],
["➕ Aggiungi sotto", "➕ Add below"],
["Nessun esperimento.", "No experiments."],
["Nessun risultato", "No results"],
["Vuoto: trascina qui degli esperimenti", "Empty: drag experiments here"],
["(senza nome)", "(untitled)"],
["Senza nome", "Untitled"],
["(archiviato)", "(archived)"],
["Azioni del gruppo", "Group actions"],
["🧪  Nuovo esperimento in questo gruppo", "🧪  New experiment in this group"],
["📁  Nuovo sottogruppo", "📁  New subgroup"],
["📚  Unisci tutto in un documento…", "📚  Merge everything into one document…"],
["✎  Rinomina", "✎  Rename"],
["📦  Archivia (scompare dall'elenco)", "📦  Archive (disappears from the list)"],
["🗑  Elimina il gruppo…", "🗑  Delete group…"],
["↩  Ripristina nell'elenco", "↩  Restore to the list"],
["📦 Archivio", "📦 Archive"],
["← Torna ai miei esperimenti", "← Back to my experiments"],
["📦 Archivio: qui ci sono i gruppi archiviati. Per rimetterne uno nell'elenco clicca ⋯ → Ripristina.", "📦 Archive: archived groups are here. To put one back in the list click ⋯ → Restore."],
["Nessun gruppo archiviato.", "No archived groups."],
["— nessun gruppo —", "— no group —"],
["Nome del gruppo:", "Group name:"],
["Nome del sottogruppo:", "Subgroup name:"],
["Nome del nuovo gruppo (es. Progetto NG012):", "New group name (e.g. Project NG012):"],
["Eliminare questo esperimento e i suoi allegati?", "Delete this experiment and its attachments?"],
["Eliminare questa tabella di dati?", "Delete this data table?"],
["Rimuovere l'allegato?", "Remove the attachment?"],
["Chiudere il Diario? I dati sono salvati. Per riaprirlo basta fare di nuovo doppio clic sull'icona.", "Close the Diary? Your data is saved. To reopen it just double-click the icon again."],
["Diario chiuso", "Diary closed"],
["Puoi chiudere questa scheda. Per riaprirlo: doppio clic su «Avvia Diario».", "You can close this tab. To reopen it: double-click \"Avvia Diario\"."],
["Sessione scaduta: chiudi questa scheda e riapri il Diario dal file «Avvia Diario.command».", "Session expired: close this tab and reopen the Diary from the \"Avvia Diario\" file."],
["✅ Salvato", "✅ Saved"],
["✅ Dati salvati", "✅ Data saved"],
["✅ Allegati caricati", "✅ Attachments uploaded"],
["✅ Esperimento spostato", "✅ Experiment moved"],
["✅ Impostazioni salvate", "✅ Settings saved"],
["✅ Chiave rimossa", "✅ Key removed"],
["✅ ChemDraw aperto", "✅ ChemDraw opened"],
["⚗️ Apro ChemDraw…", "⚗️ Opening ChemDraw…"],
["📄 Creo il documento Word…", "📄 Creating the Word document…"],
["✅ Word salvato: ", "✅ Word saved: "],
[" — cartella ", " — folder "],
[" · copiato anche su Drive", " · also copied to Drive"],
[" · Drive aggiornato", " · Drive updated"],
["✅ Struttura incollata: ", "✅ Structure pasted: "],
["📋 Leggo gli appunti…", "📋 Reading the clipboard…"],
["⬆️ Carico ", "⬆️ Uploading "],
["Errore nel caricamento di ", "Upload error: "],
["Errore ", "Error "],
["☁️ Sincronizzo con Drive…", "☁️ Syncing with Drive…"],
["✅ Drive aggiornato: ", "✅ Drive updated: "],
["Word nuovi/aggiornati, ", "Word files new/updated, "],
["allegati copiati (", "attachments copied ("],
["🗂️ Riordino i documenti…", "🗂️ Reorganising documents…"],
["✅ Riordinati ", "✅ Reorganised "],
[" esperimenti in ", " experiments in "],
[" · vecchi file archiviati (", " · old files archived ("],
["), nulla cancellato", "), nothing deleted"],
["📚 Un unico documento per il progetto", "📚 One document for the whole project"],
["Unisce in ordine di data tutti gli esperimenti del gruppo (sottogruppi compresi) o del progetto. È un file a parte: i Word dei singoli esperimenti non cambiano.", "Merges all experiments of the group (subgroups included) or project in date order. It is a separate file: the Word files of single experiments do not change."],
[" in inglese (usa le versioni inglesi già create con «Versione inglese»)", " in English (uses English versions already created with \"English version\")"],
["📚 Crea il documento", "📚 Create the document"],
["📚 Unisco gli esperimenti…", "📚 Merging experiments…"],
["Non ci sono ancora gruppi o progetti.", "There are no groups or projects yet."],
["📁 Gruppo: ", "📁 Group: "],
["🏷️ Progetto: ", "🏷️ Project: "],
["Questa voce è già scritta in inglese.", "This entry is already written in English."],
[" traduce la voce…", " is translating the entry…"],
[" sta lavorando…", " is working…"],
["Scrivi prima qualcosa nella sezione selezionata.", "First write something in the selected section."],
["Manca la chiave API di ", "Missing API key for "],
["Cosa vuoi che faccia ", "What do you want "],
["🖼️ Creo l'immagine del grafico…", "🖼️ Creating the chart image…"],
["🧭 In che settore lavori?", "🧭 What field do you work in?"],
["Puoi sceglierne più di uno. Il Diario mostra gli strumenti del tuo settore (per esempio il disegno delle molecole per chi fa chimica o farmacologia). Si può cambiare in qualsiasi momento.", "You can pick more than one. The Diary shows the tools for your field (for example molecule drawing for chemistry or pharmacology). You can change it at any time."],
["Scegli il tuo settore di ricerca", "Choose your research field"],
["Chimica (sintesi)", "Chemistry (synthesis)"],
["Farmacologia / biochimica", "Pharmacology / biochemistry"],
["Biologia molecolare e cellulare", "Molecular and cell biology"],
["Microbiologia", "Microbiology"],
["Materiali / fisica / ingegneria", "Materials / physics / engineering"],
["Informatica e dati", "Computer science and data"],
["🔑 Chiavi API e impostazioni", "🔑 API keys and settings"],
["incolla la chiave Gemini", "paste the Gemini key"],
["✅ già salvata (lascia vuoto per non cambiarla)", "✅ already saved (leave empty to keep it)"],
["Modello Gemini (facoltativo, es. gemini-2.5-flash):", "Gemini model (optional, e.g. gemini-2.5-flash):"],
["Le chiavi vengono salvate solo sul tuo computer, in ~/DiarioRicercatore/config.json.", "Keys are saved only on your computer, in ~/DiarioRicercatore/config.json."],
["☁️ Cartella di Google Drive (facoltativa)", "☁️ Google Drive folder (optional)"],
["🔎 Cerca Google Drive", "🔎 Find Google Drive"],
["Il Word di ogni esperimento e una copia di sicurezza (database e allegati) vengono salvati qui, in «Diario del Ricercatore». Serve l'app Google Drive per desktop, che poi sincronizza online da sola. Si aggiorna da sola ogni 5 minuti se hai fatto modifiche, oppure con «☁️ Sincronizza con Drive».", "The Word file of each experiment and a backup copy (database and attachments) are saved here, in \"Diario del Ricercatore\". Requires the Google Drive for desktop app, which then syncs online by itself. It updates automatically every 5 minutes if you made changes, or with \"☁️ Sync with Drive\"."],
["Scegli prima la cartella di Google Drive qui sotto.", "First choose the Google Drive folder below."],
["Non ho trovato Google Drive per desktop su questo computer: installalo da google.com/drive/download oppure scrivi tu il percorso della cartella.", "I could not find Google Drive for desktop on this computer: install it from google.com/drive/download or type the folder path yourself."],
["Ultima sincronizzazione: ", "Last sync: "],
["Ultimo errore di sincronizzazione: ", "Last sync error: "],
["Di solito si trova da sola. Se serve, scrivi il nome (es. ChemDraw 23.1) o il percorso dell'app.", "It is usually found automatically. If needed, type the name (e.g. ChemDraw 23.1) or the app path."],
["⚗️ App ChemDraw", "⚗️ ChemDraw app"],
["Disegna la struttura o lo schema. Verrà allegata come immagine (compare nel Word) insieme al file .mol modificabile, che si apre anche con ChemDraw.", "Draw the structure or scheme. It will be attached as an image (shown in Word) together with the editable .mol file, which also opens in ChemDraw."],
["Carico l'editor di strutture…", "Loading the structure editor…"],
["Disegna prima almeno una molecola.", "First draw at least one molecule."],
["Nome della molecola (es. NG012)", "Molecule name (e.g. NG012)"],
["🧪 Creo l'immagine…", "🧪 Creating the image…"],
["✅ Creato «", "✅ Created «"],
["🧪 Disegna una molecola", "🧪 Draw a molecule"],
["Scegli il tuo settore di ricerca", "Choose your research field"],
["Dose-risposta (IC50)", "Dose-response (IC50)"],
["Dose-risposta (IC50 / EC50)", "Dose-response (IC50 / EC50)"],
["Cinetica enzimatica (Km, Vmax)", "Enzyme kinetics (Km, Vmax)"],
["Scheda del saggio", "Assay sheet"],
["Piastra a 96 pozzetti", "96-well plate"],
["Campioni e reagenti", "Samples and reagents"],
["Conte CFU", "CFU counts"],
["Curva di crescita", "Growth curve"],
["Ceppo e condizioni", "Strain and conditions"],
["Misure x-y con fit", "x-y measurements with fit"],
["Tabella con grafico", "Table with chart"],
["Gruppi: media ± DS e test", "Groups: mean ± SD and test"],
["Materiale e condizioni di misura", "Material and measurement conditions"],
["Ambiente e riproducibilità", "Environment and reproducibility"],
["Reagenti e rese", "Reagents and yields"],
["Caratterizzazione", "Characterisation"],
["Lastra TLC (Rf)", "TLC plate (Rf)"],
["Grafico x-y (con fit)", "x-y chart (with fit)"],
["Barre: gruppi, media ± DS e test", "Bars: groups, mean ± SD and test"],
["Tabella libera con grafico", "Free table with chart"],
["Titolo (es. Inibizione di NLRP3 – composti A e B)", "Title (e.g. NLRP3 inhibition – compounds A and B)"],
["Incolla qui da Excel…", "Paste here from Excel…"],
["Tabella dei dati (puoi incollare da Excel)", "Data table (you can paste from Excel)"],
["Etichetta asse x", "x-axis label"],
["Etichetta asse y", "y-axis label"],
["IC50/EC50 automatico", "Automatic IC50/EC50"],
["Aggiungi all'esperimento", "Add to experiment"],
["Inserisci i dati nella tabella.", "Enter the data in the table."],
["Compila prima i dati.", "Fill in the data first."],
["Inserisci prima i dati.", "Enter the data first."],
["Scrivi la riga di intestazione e almeno una riga di dati.", "Write the header row and at least one data row."],
["Servono almeno due colonne.", "At least two columns are needed."],
["Colonna da rappresentare:", "Column to plot:"],
["La colonna scelta per il grafico non contiene numeri.", "The column chosen for the chart contains no numbers."],
["Una riga per concentrazione: concentrazione, poi le repliche della risposta. Più composti: separali con una riga «# Nome». Il fit è a 4 parametri.", "One row per concentration: concentration, then the response replicates. Several compounds: separate them with a \"# Name\" row. The fit is 4-parameter."],
["Una riga per punto: x, poi le repliche di y. Più serie: separale con una riga «# Nome».", "One row per point: x, then the y replicates. Several series: separate them with a \"# Name\" row."],
["Una riga per gruppo: nome, poi i valori delle repliche (separati da tab, «;» o spazio). Con 2 gruppi fa il test t di Welch, con 3 o più l'ANOVA.", "One row per group: name, then replicate values (separated by tab, \";\" or space). With 2 groups it runs Welch's t-test, with 3 or more ANOVA."],
["La prima riga è l'intestazione, poi una riga per prova. Se la prima colonna è numerica fa un grafico x-y (con fit a scelta), altrimenti un grafico a barre.", "The first row is the header, then one row per run. If the first column is numeric it makes an x-y chart (with a fit of your choice), otherwise a bar chart."],
["Compila i campi che servono (puoi aggiungere altre righe). I campi vuoti non compaiono nel Word.", "Fill in the fields you need (you can add more rows). Empty fields do not appear in the Word file."],
["Compila almeno un campo.", "Fill in at least one field."],
["Compila il layout (nome del gruppo in ogni pozzetto, es. Blank, Controllo, Comp-A 10 µM) e i valori letti (assorbanza, fluorescenza…). Puoi incollare un blocco 8×12 da Excel in ciascuna griglia. Pozzetti vuoti ignorati.", "Fill in the layout (group name in each well, e.g. Blank, Control, Cmpd-A 10 µM) and the readings (absorbance, fluorescence…). You can paste an 8×12 block from Excel into each grid. Empty wells are ignored."],
["Layout (nome del gruppo)", "Layout (group name)"],
["Valori letti", "Readings"],
["Nome del bianco", "Blank name"],
["Nome del controllo", "Control name"],
["Per ogni diluizione scrivi le colonie contate sulle piastre. Diluizione: -6, 10^-6, 1e-6 o 1:1000000. Contano le piastre con 30-300 colonie. Volume piastrato in mL (di solito 0.1).", "For each dilution write the colonies counted on the plates. Dilution: -6, 10^-6, 1e-6 or 1:1000000. Plates with 30-300 colonies count. Plated volume in mL (usually 0.1)."],
["Per ogni riga indica PM e una tra massa, mmol oppure volume + densità. La resa si calcola sul reagente limitante (il primo reagente, o quello segnato «limitante»). Stechiometria 1:1 col prodotto.", "For each row give the MW and one of mass, mmol or volume + density. The yield is calculated on the limiting reagent (the first reagent, or the one marked \"limiting\"). 1:1 stoichiometry with the product."],
["Una riga per ogni concentrazione provata: composto, ceppo, concentrazione e se c'è crescita. La MIC è la concentrazione più bassa senza crescita.", "One row per concentration tested: compound, strain, concentration and whether there is growth. The MIC is the lowest concentration with no growth."],
["Una riga per gruppo e gene con i Ct delle repliche. Indica il gene di riferimento e il gruppo di controllo qui sopra: il Diario calcola ΔCt, ΔΔCt e fold change (2^-ΔΔCt).", "One row per group and gene with the replicate Ct values. Give the reference gene and the control group above: the Diary calculates ΔCt, ΔΔCt and fold change (2^-ΔΔCt)."],
["Una riga per ogni corsia della lastra (es. SM, co-spot, miscela, prodotto). Scegli quante macchie ha e inserisci l'Rf di ciascuna (0–1). Se misuri in cm, scrivi la distanza percorsa e la distanza del fronte e l'Rf viene calcolato. Accanto a ogni Rf puoi scrivere un'etichetta (es. SM, prodotto, sottoprodotto). Sulla lastra puoi trascinare le macchie su e giù con il mouse; doppio clic su una macchia per darle un'etichetta, doppio clic su un punto vuoto della corsia per aggiungere una macchia. La lastra si allarga da sola in base al numero di corsie.", "One row per lane of the plate (e.g. SM, co-spot, mixture, product). Choose how many spots it has and enter the Rf of each (0–1). If you measure in cm, write the distance travelled and the solvent-front distance and the Rf is calculated. Next to each Rf you can write a label (e.g. SM, product, by-product). On the plate you can drag spots up and down with the mouse; double-click a spot to label it, double-click an empty point of a lane to add a spot. The plate widens by itself according to the number of lanes."],
["Eluente (es. AcOEt/esano 3:7)", "Eluent (e.g. EtOAc/hexane 3:7)"],
["Fase stazionaria", "Stationary phase"],
["Gel di silice 60 F254", "Silica gel 60 F254"],
["Rivelatore chimico (KMnO4, ninidrina, I2…)", "Chemical stain (KMnO4, ninhydrin, I2…)"],
["Inserisco l'Rf (0–1)", "I enter the Rf (0–1)"],
["Inserisco le distanze in cm", "I enter distances in cm"],
["Fronte (cm)", "Front (cm)"],
["macchie:", "spots:"],
["Nome", "Name"],
["+ Aggiungi corsia", "+ Add lane"],
["＋ Aggiungi riga", "＋ Add row"],
["Elimina la riga", "Delete row"],
["Aggiungi almeno una macchia.", "Add at least one spot."],
["N. macchie", "No. of spots"],
["fronte del solvente", "solvent front"],
["fronte", "front"],
["base", "origin"],
["etichetta", "label"],
["Etichetta della macchia (es. SM, prodotto). Lascia vuoto per toglierla:", "Spot label (e.g. SM, product). Leave empty to remove it:"],
["linea di base", "baseline"],
["Eluente: ", "Eluent: "],
["Fase stazionaria: ", "Stationary phase: "],
["Rivelazione: ", "Detection: "],
["Composto", "Compound"],
["Ceppo", "Strain"],
["Crescita", "Growth"],
["Campo", "Field"],
["Valore", "Value"],
["Aspetto", "Appearance"],
["Resa", "Yield"],
["Punto di fusione", "Melting point"],
["Rf (eluente)", "Rf (eluent)"],
["Massa (mg)", "Mass (mg)"],
["Equiv. / resa", "Equiv. / yield"],
["Catalizzatore / additivo", "Catalyst / additive"],
["Prodotto ", "Product "],
["Reagente limitante: ", "Limiting reagent: "],
["Concentrazione del limitante: ", "Limiting reagent concentration: "],
["Massa teorica: ", "Theoretical mass: "],
["Bersaglio / enzima", "Target / enzyme"],
["Composto (lotto)", "Compound (lot)"],
["Substrato / ligando e concentrazione", "Substrate / ligand and concentration"],
["Tampone e pH", "Buffer and pH"],
["Temperatura e tempo di incubazione", "Temperature and incubation time"],
["Metodo di rivelazione", "Detection method"],
["Controlli (positivo, negativo, veicolo)", "Controls (positive, negative, vehicle)"],
["Concentrazione di DMSO", "DMSO concentration"],
["Linea cellulare (passaggio)", "Cell line (passage)"],
["Terreno e siero", "Medium and serum"],
["Densità di semina", "Seeding density"],
["Trattamento (concentrazione, tempo)", "Treatment (concentration, time)"],
["Anticorpi primari (diluizione, lotto)", "Primary antibodies (dilution, lot)"],
["Anticorpi secondari", "Secondary antibodies"],
["Kit / reagenti (lotto)", "Kits / reagents (lot)"],
["Repliche biologiche / tecniche", "Biological / technical replicates"],
["Ceppo (codice)", "Strain (code)"],
["Terreno", "Medium"],
["Temperatura e atmosfera", "Temperature and atmosphere"],
["Inoculo (CFU/mL o OD)", "Inoculum (CFU/mL or OD)"],
["Tempo di incubazione", "Incubation time"],
["Composto / antibiotico (lotto)", "Compound / antibiotic (lot)"],
["Standard di riferimento (CLSI, EUCAST)", "Reference standard (CLSI, EUCAST)"],
["Materiale e lotto", "Material and lot"],
["Sintesi / processo (parametri)", "Synthesis / process (parameters)"],
["Strumento e modello", "Instrument and model"],
["Condizioni ambientali (T, umidità)", "Environmental conditions (T, humidity)"],
["Calibrazione", "Calibration"],
["Preparazione del campione", "Sample preparation"],
["Norma di riferimento", "Reference standard"],
["Repository e commit", "Repository and commit"],
["Versione software e librerie", "Software and library versions"],
["Seed casuale", "Random seed"],
["Dataset (versione)", "Dataset (version)"],
["Comando eseguito", "Command run"],
["Tempo di calcolo", "Computation time"],
["Gene di riferimento", "Reference gene"],
["Gruppo di controllo", "Control group"],
["Ct medio", "Mean Ct"],
["Fold change (intervallo)", "Fold change (range)"],
["Espressione relativa (2^-ΔΔCt)", "Relative expression (2^-ΔΔCt)"],
["Inserisci i valori di Ct.", "Enter the Ct values."],
["Servono almeno un gene bersaglio oltre al riferimento.", "At least one target gene besides the reference is needed."],
["Risposta (%)", "Response (%)"],
["Tempo (h)", "Time (h)"],
["Concentrazione ≤ 0 (", "Concentration ≤ 0 ("],
["Piastra 1", "Plate 1"],
["Piastra 2", "Plate 2"],
["Piastra 3", "Plate 3"],
["Serie ", "Series "],
["(unità)", "(unit)"],
["media ± DS (n)", "mean ± SD (n)"],
["Test t di Welch:", "Welch's t-test:"],
["ANOVA a una via: F(", "One-way ANOVA: F("],
["Bianco sottratto: ", "Blank subtracted: "],
["Alcuni gruppi hanno meno di 3 repliche: le statistiche sono poco affidabili.", "Some groups have fewer than 3 replicates: the statistics are not very reliable."],
["Alcuni gruppi hanno meno di 3 pozzetti.", "Some groups have fewer than 3 wells."],
["Per il test servono almeno 2 valori per gruppo.", "The test needs at least 2 values per group."],
["Per l'ANOVA servono almeno 2 valori per gruppo.", "ANOVA needs at least 2 values per group."],
["Inserisci almeno una concentrazione.", "Enter at least one concentration."],
["Inserisci layout e valori.", "Enter layout and values."],
["Errore nel calcolo: ", "Calculation error: "],
["Valore non numerico: ", "Non-numeric value: "],
["Valore non numerico in ", "Non-numeric value in "],
["Valori di x ≤ 0 non inclusi (asse logaritmico).", "x values ≤ 0 not included (log axis)."],
["Valori di y ≤ 0 non inclusi (asse y logaritmico).", "y values ≤ 0 not included (log y axis)."],
["Resa superiore al 100%: controlla PM e quantità (", "Yield above 100%: check MW and amounts ("],
["Inserisci PM e massa (o mmol) di almeno un reagente per calcolare equivalenti e resa.", "Enter MW and mass (or mmol) of at least one reagent to calculate equivalents and yield."],
["Aggiungi almeno una macchia.", "Add at least one spot."],
["Non riesco a caricare l'editor di strutture. Serve la connessione a internet (oppure scarica JSME e mettilo nella cartella «jsme» accanto a diario_web.py).", "I cannot load the structure editor. An internet connection is needed (or download JSME and put it in the \"jsme\" folder next to diario_web.py)."],
["L'editor di strutture non risponde.", "The structure editor is not responding."],
["Non riesco a convertire il disegno in immagine.", "I cannot convert the drawing to an image."],
["Immagine non creata.", "Image not created."],
["Negli appunti non c'e' nessuna struttura (usa il pulsante 📋 Incolla da ChemDraw per i dettagli)", "There is no structure on the clipboard (use the 📋 Paste from ChemDraw button for details)"],
["Non ho trovato ChemDraw tra le applicazioni.\nScrivi il nome dell'app (es. ChemDraw 23.1) oppure incolla il suo percorso completo (Mac: Finder, seleziona l'app e premi ⌥⌘C · Windows: il percorso di ChemDraw.exe).", "I could not find ChemDraw among the applications.\nType the app name (e.g. ChemDraw 23.1) or paste its full path (Mac: Finder, select the app and press ⌥⌘C · Windows: the path of ChemDraw.exe)."],
["🔬 Diario del", "🔬 Researcher's"],
["Ricercatore", "Diary"],
["🖥️ Crea icona sul Desktop", "🖥️ Create Desktop icon"],
["Crea l'icona del Diario sulla Scrivania, cosi' si apre con un doppio clic", "Create the Diary icon on the Desktop, so it opens with a double-click"],
["✅ Icona creata: ", "✅ Icon created: "],
["🧭 Settore: ", "🧭 Field: "],
[" settori", " fields"],
["✨ AI su: ", "✨ AI on: "],
["Creala su ", "Create it at "],
["Creala su", "Create it at"],
["Procedura sperimentale", "Experimental procedure"],
["Obiettivo e ipotesi", "Objective and hypothesis"],
["Obiettivo", "Objective"],
["Saggio e condizioni", "Assay and conditions"],
["Materiali e metodi", "Materials and methods"],
["Preparazione e condizioni di misura", "Preparation and measurement conditions"],
["Metodo e configurazione", "Method and configuration"],
["Risultati e osservazioni", "Results and observations"],
["Risultati (IC50, Ki, inibizione)", "Results (IC50, Ki, inhibition)"],
["Risultati (conte, MIC, crescita)", "Results (counts, MIC, growth)"],
["Misure e risultati", "Measurements and results"],
["Risultati e metriche", "Results and metrics"],
["Note e prossimi passi", "Notes and next steps"],
[" in ChemDraw seleziona la struttura, premi ⌘C e poi ⌘V su questa pagina, fuori dai campi di testo (oppure salva lo schema come PNG e trascinalo qui). Il file .cdx/.cdxml resta allegato come originale modificabile. Le immagini PNG/JPG compaiono nel documento Word.", " in ChemDraw select the structure, press ⌘C and then ⌘V on this page, outside the text fields (or save the scheme as PNG and drag it here). The .cdx/.cdxml file stays attached as the editable original. PNG/JPG images appear in the Word document."],
["in ChemDraw seleziona la struttura, premi ⌘C e poi ⌘V su questa pagina, fuori dai campi di testo (oppure salva lo schema come PNG e trascinalo qui). Il file .cdx/.cdxml resta allegato come originale modificabile. Le immagini PNG/JPG compaiono nel documento Word.", "in ChemDraw select the structure, press ⌘C and then ⌘V on this page, outside the text fields (or save the scheme as PNG and drag it here). The .cdx/.cdxml file stays attached as the editable original. PNG/JPG images appear in the Word document."],
["⚠️ Nessuna immagine associata: nel Word comparirà solo il nome. Incolla lo schema da ChemDraw (⌘C → ⌘V qui) o aggiungi un PNG con lo stesso nome.", "⚠️ No associated image: only the name will appear in Word. Paste the scheme from ChemDraw (⌘C → ⌘V here) or add a PNG with the same name."],
[" — controlla e modifica prima di applicare", " — check and edit before applying"],
["✨ Proposta di ", "✨ Suggestion from "],
["Trovata: ", "Found: "],
[" (clicca per usarla)", " (click to use it)"],
["Eliminare il gruppo «", "Delete the group «"],
["»?\n\nGli esperimenti NON vengono cancellati: passano al gruppo superiore (o all'elenco principale).", "»?\n\nExperiments are NOT deleted: they move to the parent group (or to the main list)."],
["» archiviato: lo trovi in 📦 Archivio", "» archived: you can find it in 📦 Archive"],
["» ripristinato", "» restored"],
["Non riesco ad aprire «", "I cannot open «"],
["». Controlla il nome o il percorso e riprova.", "». Check the name or path and try again."],
["Esperimento non trovato.", "Experiment not found."],
["Gruppo non trovato.", "Group not found."],
["Non ci sono esperimenti da unire.", "There are no experiments to merge."],
["Scegli un gruppo o un progetto.", "Choose a group or a project."],
["Scrivi prima qualcosa da tradurre.", "First write something to translate."],
["Questa voce e' gia' scritta in inglese: non serve tradurla.", "This entry is already written in English: no need to translate it."],
["La traduzione non e' arrivata in un formato leggibile: riprova.", "The translation did not arrive in a readable format: try again."],
["Una sincronizzazione e' gia' in corso.", "A sync is already in progress."],
["Il nome del gruppo non puo' essere vuoto.", "The group name cannot be empty."],
["Testo vuoto.", "Empty text."],
[" · senza traduzione: ", " · without translation: "],
[" esperimenti uniti in «", " experiments merged into «"],
["Conferma", "Confirm"],
["Titolo", "Title"],
["Ruolo", "Role"],
["Limitante", "Limiting"],
["limitante", "limiting"],
["Reagente", "Reagent"],
["Solvente", "Solvent"],
["Prodotto", "Product"],
["Esempio", "Example"],
["estremi fissi (top 100, bottom 0)", "fixed limits (top 100, bottom 0)"],
[" estremi fissi (top 100, bottom 0)", " fixed limits (top 100, bottom 0)"],
["x logaritmico", "log x"],
[" x logaritmico", " log x"],
["y logaritmico", "log y"],
[" y logaritmico", " log y"],
["nessun fit", "no fit"],
["retta (regressione lineare)", "line (linear regression)"],
["polinomio di 2° grado", "2nd-degree polynomial"],
["esponenziale (k, raddoppio / emivita)", "exponential (k, doubling / half-life)"],
["legge di potenza", "power law"],
["sottrai il bianco", "subtract blank"],
[" sottrai il bianco", " subtract blank"],
["normalizza sul controllo (= 100 %)", "normalise to control (= 100 %)"],
[" normalizza sul controllo (= 100 %)", " normalise to control (= 100 %)"],
["Gruppo", "Group"],
["Campione", "Sample"],
["Diluizione", "Dilution"],
["crescita", "growth"],
["no crescita", "no growth"],
["Nessun pozzetto «", "No well «"],
["»: il bianco non è stato sottratto.", "»: the blank was not subtracted."],
["»: nessuna normalizzazione.", "»: no normalisation."],
[", rivelazione ", ", detection "],
[", eluente ", ", eluent "],
["Il gene di riferimento «", "The reference gene «"],
["Il gruppo di controllo «", "The control group «"],
["» non compare nella tabella.", "» does not appear in the table."],
[": servono almeno 3 punti per la retta.", ": at least 3 points are needed for the line."],
[": servono almeno 4 punti per il polinomio di 2° grado.", ": at least 4 points are needed for the 2nd-degree polynomial."],
[": servono almeno 3 punti con y > 0 per l'esponenziale.", ": at least 3 points with y > 0 are needed for the exponential."],
[": servono almeno 3 punti con x > 0 e y > 0 per la legge di potenza.", ": at least 3 points with x > 0 and y > 0 are needed for the power law."],
[": servono almeno 4 punti su 3 valori di x diversi per Michaelis-Menten.", ": at least 4 points at 3 different x values are needed for Michaelis-Menten."],
[": servono almeno 5 punti su 4 concentrazioni diverse per il fit (3 con estremi fissi).", ": at least 5 points at 4 different concentrations are needed for the fit (3 with fixed limits)."],
[": alcuni punti hanno una sola replica (niente barre di errore).", ": some points have a single replicate (no error bars)."],
[": intervallo di confidenza non calcolabile (pochi punti).", ": confidence interval cannot be calculated (too few points)."],
[") non inclusa nel grafico e nel fit.", ") not included in the chart and fit."],
[" fuori dall'intervallo di concentrazioni misurato, il valore è un'estrapolazione.", " outside the measured concentration range, the value is an extrapolation."],
["): controlla i dati o prova gli estremi fissi.", "): check the data or try fixed limits."],
["): segnale molto debole.", "): very weak signal."],
["): alcune piastre fuori dall'intervallo 30-300 sono state escluse.", "): some plates outside the 30-300 range were excluded."],
["): nessuna piastra tra 30 e 300 colonie, riga esclusa.", "): no plate between 30 and 300 colonies, row excluded."],
[": risultati non monotoni (crescita a concentrazioni più alte di una senza crescita): controlla.", ": non-monotonic results (growth at concentrations higher than one without growth): check."],
["»: manca il PM (o la densità per un volume).", "»: MW missing (or density for a volume)."],
["Rf fuori da 0–1 nella corsia «", "Rf outside 0–1 in lane «"],
["Inserisci la distanza percorsa dal fronte (cm) per calcolare gli Rf.", "Enter the distance travelled by the front (cm) to calculate the Rf values."],
["fuori 30-300", "outside 30-300"],
["CFU/mL (media)", "CFU/mL (mean)"],
["📂 Documenti ▾", "📂 Documents ▾"],
["⚙️ Impostazioni ▾", "⚙️ Settings ▾"],
["⏻ Chiudi", "⏻ Close"],
["⚗️ Apri ChemDraw", "⚗️ Open ChemDraw"],
["Cartella dei documenti, documento unico di progetto, Google Drive", "Documents folder, single project document, Google Drive"],
["Settore, chiavi API, lingua, icona sul Desktop", "Field, API keys, language, Desktop icon"],
["🇬🇧 Vedi versione inglese", "🇬🇧 View English version"],
["↩ Torna al testo originale", "↩ Back to the original text"],
["🇬🇧 Stai guardando la versione inglese. Le modifiche che fai qui cambiano solo il documento «English version»; il testo originale non viene toccato.", "🇬🇧 You are viewing the English version. Edits made here only change the \"English version\" document; the original text is not touched."],
["Passa dal testo originale alla versione inglese e viceversa", "Switch between the original text and the English version"],
["✅ Tradotto. Creato «", "✅ Translated. Created «"],
["⬆️ Nuova versione: aggiorna ora", "⬆️ New version: update now"],
["⬆️ Cerca aggiornamenti", "⬆️ Check for updates"],
["Aggiorno il Diario all'ultima versione? I tuoi esperimenti non vengono toccati. Il Diario si riavvia da solo.", "Update the Diary to the latest version? Your experiments are not touched. The Diary restarts by itself."],
["⬆️ Scarico l'aggiornamento…", "⬆️ Downloading the update…"],
["✅ Hai già l'ultima versione", "✅ You already have the latest version"],
["⬆️ Cerco aggiornamenti…", "⬆️ Checking for updates…"],
["Diario aggiornato", "Diary updated"],
["Si sta riavviando: tra pochi secondi si apre una nuova scheda. Questa puoi chiuderla.", "It is restarting: a new tab will open in a few seconds. You can close this one."],
["← Esperimenti", "← Experiments"],
["⬆️ È uscita una nuova versione del Diario", "⬆️ A new version of the Diary is out"],
["Questa versione non è più aggiornata. Premi «Aggiorna ora»: il Diario scarica la versione nuova e si riapre da solo in pochi secondi. I tuoi esperimenti, allegati e documenti non vengono toccati.", "This version is out of date. Press \"Update now\": the Diary downloads the new version and reopens by itself in a few seconds. Your experiments, attachments and documents are not touched."],
["⬆️ Aggiorna ora", "⬆️ Update now"],
["Più tardi", "Later"],
["🔍 Vedi", "🔍 View"],
["Clicca per ingrandire", "Click to enlarge"],
["Cartella", "Folder"],
["Concentrazione", "Concentration"],
["Concentrazione (", "Concentration ("],
[" (% del controllo)", " (% of control)"],
["Valore (", "Value ("],
[" (IC 95%: ", " (95% CI: "],
[", gdl = ", ", df = "],
["; pendenza (Hill) = ", "; slope (Hill) = "],
["; pendenza ± ES = ", "; slope ± SE = "],
["emivita = ", "half-life = "],
["tempo di raddoppio = ", "doubling time = "],
["Media", "Mean"],
["(gdl ", "(df "],
["Controllo", "Control"],
["Trattato", "Treated"],
["Trattato 1", "Treated 1"],
["Trattato 2", "Treated 2"],
["TLC su ", "TLC on "],
["Colonna «", "Column «"],
[", media = ", ", mean = "],
[", DS = ", ", SD = "],
["Gruppi archiviati", "Archived groups"],
["Torna ai miei esperimenti", "Back to my experiments"],
["(senza titolo)", "(untitled)"],
["Nuovo esperimento", "New experiment"],
["HPLC (purezza, tR)", "HPLC (purity, tR)"],
["🏛️ Laboratorio ", "🏛️ Lab "],
["🏛️ Laboratorio", "🏛️ Lab"],
["Gli studenti del tuo laboratorio e il loro lavoro", "Your lab's students and their work"],
["🏛️ Il mio laboratorio", "🏛️ My lab"],
["Qui vedi il lavoro degli studenti che hanno condiviso con te la loro cartella. Gli aggiornamenti arrivano da soli (circa un minuto dopo che lo studente ha scritto, più il tempo di Google Drive) e ricevi una notifica.", "Here you see the work of the students who shared their folder with you. Updates arrive by themselves (about a minute after the student writes, plus Google Drive's time) and you get a notification."],
["Nessuno studente ancora. Aggiungine uno qui sotto.", "No students yet. Add one below."],
["＋ Aggiungi uno studente", "＋ Add a student"],
["Nome dello studente", "Student name"],
["Cartella «Diario del Ricercatore» condivisa dallo studente", "\"Diario del Ricercatore\" folder shared by the student"],
["📂 Sfoglia…", "📂 Browse…"],
["＋ Aggiungi", "＋ Add"],
["Studente aggiunto, ma in quella cartella non c'è ancora il file «stato.json»: comparirà appena lo studente aggiorna il Diario e sincronizza con Drive.", "Student added, but that folder does not contain the \"stato.json\" file yet: it will appear as soon as the student updates the Diary and syncs with Drive."],
["Il tuo nome", "Your name"],
["Il tuo nome (come ti vede il tuo supervisore):", "Your name (as your supervisor sees you):"],
["· Per farti seguire imposta la cartella Google Drive nelle impostazioni.", "· To be followed, set the Google Drive folder in the settings."],
["Scegli un esperimento a sinistra per leggerlo.", "Choose an experiment on the left to read it."],
["← Laboratorio", "← Lab"],
["📂 Cartella", "📂 Folder"],
["✓ Segna tutto come visto", "✓ Mark all as seen"],
["Togli", "Remove"],
["Togliere questo studente dal laboratorio? I suoi file non vengono toccati.", "Remove this student from the lab? Their files are not touched."],
["📄 Apri il Word", "📄 Open Word file"],
["adesso", "just now"],
["min fa", "min ago"],
["ore fa", "h ago"],
["giorni fa", "days ago"],
["esperimenti", "experiments"],
["in attesa della prima sincronizzazione", "waiting for the first sync"],
["novità", "new"],
["Senza gruppo", "No group"],
["modificato", "edited"],
["nuovo", "new"],
["allegati", "attachments"],
["tabelle di dati", "data tables"],
["ultimo aggiornamento", "last update"],
["Scrivi il nome dello studente.", "Enter the student's name."],
["La cartella indicata non esiste su questo computer.", "That folder does not exist on this computer."],
["Il Word di questo esperimento non e' ancora arrivato nella cartella condivisa.", "The Word file of this experiment has not arrived in the shared folder yet."],
["Cartella non trovata o non ancora sincronizzata (manca stato.json).", "Folder not found or not synced yet (stato.json is missing)."],
["esperimento", "experiment"],
["Scrivi un messaggio…", "Write a message…"],
["Nessun messaggio.", "No messages."],
["Tu", "You"],
["Studente", "Student"],
["Supervisore", "Supervisor"],
["Invia", "Send"],
["Nessun messaggio su questo esperimento. Qui puoi scrivere al tuo supervisore: gli arriva una notifica.", "No messages on this experiment. You can write to your supervisor here: they get a notification."],
["nuovo messaggio del supervisore su questo esperimento", "new message from your supervisor on this experiment"],
["nuovi messaggi del supervisore su questo esperimento", "new messages from your supervisor on this experiment"],
["💬 Messaggi con il supervisore", "💬 Messages with your supervisor"],
["▦ Bacheca", "▦ Board"],
["🧪 Stanza", "🧪 Room"],
["Il laboratorio è vuoto. Aggiungi uno studente dalla bacheca.", "The lab is empty. Add a student from the board."],
["sta lavorando", "working now"],
["in pausa", "on a break"],
["non in laboratorio", "not in the lab"],
["💬 I miei messaggi con il supervisore", "💬 My messages with my supervisor"],
["Nessun messaggio generale. I messaggi su un esperimento li trovi dentro l'esperimento.", "No general messages. Messages about an experiment are inside the experiment."],
["Messaggi generali", "General messages"],
["Messaggi su questo esperimento", "Messages on this experiment"],
["Nessun messaggio. Scrivi qui un commento: lo studente lo trova dentro questo esperimento nel suo Diario.", "No messages. Write a comment here: the student finds it inside this experiment in their Diary."],
["Scrivi il messaggio.", "Write the message."],
["Per mandare messaggi al supervisore imposta prima la cartella Google Drive (⚙️ Impostazioni → Chiavi API e impostazioni).", "To send messages to your supervisor, first set the Google Drive folder (⚙️ Settings → API keys and settings)."],
["Non riesco a scrivere nella cartella dello studente: chiedigli di condividerla con te come «Editor» (non solo in lettura).", "I cannot write to the student's folder: ask them to share it with you as \"Editor\" (not read-only)."],
["Non trovo la cartella condivisa dello studente.", "I cannot find the student's shared folder."],
["Ho salvato il file ChemDraw, ma negli appunti non ho trovato l'immagine della struttura, quindi nel Word comparirà solo il nome.\n\nFormati trovati negli appunti: ", "I saved the ChemDraw file, but I did not find the structure image on the clipboard, so only the name will appear in Word.\n\nFormats found on the clipboard: "],
["\n\nManda questo messaggio a chi ti ha dato il Diario. Intanto puoi salvare lo schema da ChemDraw come PNG e trascinarlo qui.", "\n\nSend this message to whoever gave you the Diary. Meanwhile you can save the scheme from ChemDraw as PNG and drag it here."],
["⚠️ non riesco a leggere la cartella (clicca per i dettagli)", "⚠️ I cannot read the folder (click for details)"],
["Come si collega uno studente: 1) lo studente imposta la cartella Google Drive nel suo Diario (⚙️ Impostazioni → Chiavi API e impostazioni): il Diario crea lì una cartella con il suo nome, «Diario del Ricercatore - Nome»; 2) da Google Drive lo studente la condivide con te come «Editor» (serve per i messaggi); 3) tu, in Google Drive, fai tasto destro sulla cartella condivisa → «Aggiungi scorciatoia a Drive», così compare sul tuo computer; 4) la scegli qui con «Sfoglia». Uno studente può avere più supervisori e tu puoi seguire più studenti: ogni Diario scrive solo nella propria cartella.", "How to connect a student: 1) the student sets the Google Drive folder in their Diary (⚙️ Settings → API keys and settings): the Diary creates a folder there with their name, \"Diario del Ricercatore - Name\"; 2) from Google Drive the student shares it with you as \"Editor\" (needed for messages); 3) in Google Drive you right-click the shared folder → \"Add shortcut to Drive\", so it appears on your computer; 4) you choose it here with \"Browse\". A student can have several supervisors and you can follow several students: each Diary writes only to its own folder."],
["Cartella condivisa dallo studente («Diario del Ricercatore - …»)", "Folder shared by the student (\"Diario del Ricercatore - …\")"],
["La tua cartella in Google Drive, da condividere con chi ti segue:", "Your folder in Google Drive, to share with whoever follows you:"],
["Questa e' la TUA cartella del Diario, non quella dello studente. Scegli la cartella che lo studente ha condiviso con te.", "This is YOUR Diary folder, not the student's. Choose the folder the student shared with you."],
["Questa cartella e' gia' collegata allo studente «", "This folder is already connected to the student «"],
["In questa cartella ci sono i Diari di piu' persone: apri e scegli proprio la cartella dello studente (", "This folder contains the Diaries of several people: open it and choose the student's own folder ("],
["Non riesco a preparare la mia cartella dentro Google Drive.", "I cannot prepare my folder inside Google Drive."],
["💻 Usa su più computer", "💻 Use on several computers"],
["💻 Il Diario su più computer", "💻 The Diary on several computers"],
["Puoi usare lo stesso Diario su più computer (per esempio in ufficio e a casa). Gli esperimenti, i gruppi, le tabelle e gli allegati passano da un computer all'altro attraverso la tua cartella in Google Drive, circa un minuto dopo ogni modifica.", "You can use the same Diary on several computers (for example at the office and at home). Experiments, groups, tables and attachments move from one computer to the other through your Google Drive folder, about a minute after each change."],
["Questo computer", "This computer"],
["es. Ufficio, Casa", "e.g. Office, Home"],
["La tua cartella in Google Drive:", "Your folder in Google Drive:"],
["Questo computer non è ancora collegato a Google Drive. Per usare un Diario che hai già su un altro computer, scegli qui sotto la sua cartella.", "This computer is not connected to Google Drive yet. To use a Diary you already have on another computer, choose its folder below."],
["Computer che usano questo Diario", "Computers using this Diary"],
["(questo)", "(this one)"],
["🔗 Usare qui un Diario che hai su un altro computer", "🔗 Use here a Diary you have on another computer"],
["1) Sull'altro computer aggiorna il Diario e premi «☁️ Sincronizza con Drive». 2) Su questo computer installa Google Drive per desktop con lo stesso account. 3) Qui scegli la cartella «Diario del Ricercatore - …» dell'altro computer (in «Il mio Drive») e premi «Collega».", "1) On the other computer update the Diary and press \"☁️ Sync with Drive\". 2) On this computer install Google Drive for desktop with the same account. 3) Here choose the other computer's \"Diario del Ricercatore - …\" folder (in \"My Drive\") and press \"Connect\"."],
["Cartella «Diario del Ricercatore - …» in Google Drive", "\"Diario del Ricercatore - …\" folder in Google Drive"],
["🔗 Collega", "🔗 Connect"],
["Se modifichi lo stesso esperimento su due computer prima che si siano sincronizzati, il Diario tiene tutte e due le versioni: una si chiamerà «… (versione dall'altro computer)». Controllala e cancella quella che non ti serve.", "If you edit the same experiment on two computers before they have synced, the Diary keeps both versions: one will be called \"… (versione dall'altro computer)\". Check it and delete the one you don't need."],
["Scegli prima la cartella del Diario con «Sfoglia».", "First choose the Diary folder with \"Browse\"."],
["Collego questo computer a quel Diario? Gli esperimenti già presenti su questo computer verranno aggiunti a quel Diario (non si perde niente).", "Connect this computer to that Diary? The experiments already on this computer will be added to that Diary (nothing is lost)."],
["🔗 Collego e scarico gli esperimenti…", "🔗 Connecting and downloading experiments…"],
["✅ Questo computer è già collegato a quel Diario.", "✅ This computer is already connected to that Diary."],
["Collegato a", "Connected to"],
["Un esperimento è stato modificato su due computer: trovi l'altra versione nell'elenco come «(versione dall'altro computer)».", "An experiment was edited on two computers: you will find the other version in the list as \"(versione dall'altro computer)\"."],
["Mentre scrivevi è arrivata una versione di questo esperimento dall'altro computer: l'ho tenuta come copia «(versione dall'altro computer)».", "While you were writing, a version of this experiment arrived from the other computer: I kept it as a copy \"(versione dall'altro computer)\"."],
["In questa cartella non c'e' un Diario. Scegli la cartella «Diario del Ricercatore - …» che il Diario dell'altro computer ha creato in Google Drive.", "There is no Diary in this folder. Choose the \"Diario del Ricercatore - …\" folder that the Diary on the other computer created in Google Drive."],
["In quel Diario non ci sono ancora dati da prendere: aggiorna il Diario sull'altro computer e premi «Sincronizza con Drive», poi riprova.", "That Diary has no data to fetch yet: update the Diary on the other computer and press \"Sync with Drive\", then try again."],
["Cerca un esperimento o un comando…", "Search an experiment or a command…"],
["per scegliere", "to choose"],
["per aprire", "to open"],
["per chiudere", "to close"],
["Esperimenti", "Experiments"],
["Comandi", "Commands"],
["Nuovo gruppo", "New group"],
["Esporta in Word", "Export to Word"],
["Incolla da ChemDraw", "Paste from ChemDraw"],
["Disegna molecola", "Draw molecule"],
["Aggiungi file", "Add file"],
["Laboratorio", "Lab"],
["Documento di progetto", "Project document"],
["Cartella documenti", "Documents folder"],
["Sincronizza con Drive", "Sync with Drive"],
["Riordina documenti", "Reorganise documents"],
["Chiavi API e impostazioni", "API keys and settings"],
["Settore di ricerca", "Research field"],
["Usa su più computer", "Use on several computers"],
["Interfaccia in italiano", "Italian interface"],
["Interfaccia in inglese", "English interface"],
["Crea icona sul Desktop", "Create Desktop icon"],
["Cerca aggiornamenti", "Check for updates"],
["Archivio", "Archive"],
["Chiudi il Diario", "Close the Diary"],
["esperimento aperto", "open experiment"],
["documenti", "documents"],
["impostazioni", "settings"],
["dati e grafici", "data and charts"],
["assistente", "assistant"],
["Comandi rapidi: cerca un esperimento o un comando", "Quick commands: search an experiment or a command"],
["Salva (⌘S / Ctrl+S). Il Diario salva comunque da solo mentre scrivi.", "Save (⌘S / Ctrl+S). The Diary also saves by itself while you write."],
["📎 Allegati", "📎 Attachments"],
["☑️ Spunta gli schemi da salvare e da mettere nella presentazione.", "☑️ Tick the schemes to save and to put in the presentation."],
["Spunta almeno uno schema.", "Tick at least one scheme."],
["Schemi salvati: ", "Schemes saved: "],
["Schema salvato: ", "Scheme saved: "],
["💾 Salva gli schemi scelti (PNG)", "💾 Save the chosen schemes (PNG)"],
["Schema", "Scheme"],
["Clic per correggere la struttura", "Click to correct the structure"],
["✏️ Clic su una molecola dello schema per correggerne la struttura o il nome.", "✏️ Click a molecule in the scheme to correct its structure or name."],
["✅ Struttura corretta e schema salvato", "✅ Structure corrected and scheme saved"],
["Nome / etichetta (es. FM25)", "Name / label (e.g. FM25)"],
["✏️ Correggi la struttura", "✏️ Correct the structure"],
["Disegna o correggi la molecola: la struttura nuova sostituisce quella dedotta dall'AI in tutto lo schema e nella presentazione. Puoi anche incollare o scrivere lo SMILES qui sotto.", "Draw or correct the molecule: the new structure replaces the one deduced by the AI in the whole scheme and in the presentation. You can also paste or type the SMILES below."],
["✅ Usa questa struttura", "✅ Use this structure"],
["Disegna la molecola o scrivi lo SMILES.", "Draw the molecule or type the SMILES."],
["L'editor non si carica (serve internet): puoi correggere scrivendo lo SMILES.", "The editor does not load (internet needed): you can correct by typing the SMILES."],
["Schema non valido.", "Invalid scheme."],
["(struttura dedotta dall'AI: controlla)", "(structure deduced by the AI: check it)"],
["Schema salvato: nessuna nuova richiesta all'AI. Per rifarlo premi «↻ Rifai con l'AI».", "Saved scheme: no new request to the AI. To redo it press «↻ Redo with AI»."],
["🔍 Strutture trovate negli esperimenti", "🔍 Structures found in the experiments"],
["nessun file ChemDraw o immagine di struttura", "no ChemDraw file or structure image"],
["Lettura ChemDraw con RDKit attiva", "ChemDraw reading with RDKit active"],
["🧪 Installa RDKit", "🧪 Install RDKit"],
["⏳ Installo RDKit… (qualche minuto)", "⏳ Installing RDKit… (a few minutes)"],
["Per leggere meglio i file ChemDraw (.cdx, .cdxml) e disegnare le molecole anche senza internet puoi installare RDKit, la libreria chimica gratuita (circa 30 MB, una volta sola).", "To read ChemDraw files (.cdx, .cdxml) better and draw molecules even offline you can install RDKit, the free chemistry library (about 30 MB, only once)."],
[": non leggibile (", ": not readable ("],
[" strutture lette dall'AI", " structures read by the AI"],
[" strutture", " structures"],
["PubChem non raggiungibile: nomi IUPAC mancanti", "PubChem not reachable: IUPAC names missing"],
["L'installazione di RDKit ci mette troppo: riprova con una connessione piu' veloce.", "RDKit installation is taking too long: try again with a faster connection."],
["RDKit non si e' installato. ", "RDKit was not installed. "],
["🧭 Schema e presentazione", "🧭 Scheme and presentation"],
["Schema e presentazione", "Scheme and presentation"],
["🧭  Schema e presentazione…", "🧭  Scheme and presentation…"],
["Con l'AI: schema delle reazioni svolte e presentazione PowerPoint del gruppo o del progetto", "With AI: scheme of the reactions performed and a PowerPoint presentation of the group or project"],
["🧭 Schema di sintesi e presentazione", "🧭 Synthetic scheme and presentation"],
["L'AI legge gli esperimenti del gruppo o del progetto e ricostruisce la sequenza delle reazioni (se c'è) in uno schema. Su richiesta crea una presentazione PowerPoint: le reazioni dello stesso tipo finiscono in un unico capitolo, con reagenti, condizioni, resa ed esito di ogni esperimento (anche quelli non riusciti). Usa solo i dati scritti nel Diario: controlla sempre il risultato.", "The AI reads the experiments of the group or project and rebuilds the sequence of reactions (if there is one) as a scheme. On request it creates a PowerPoint presentation: reactions of the same type go into one chapter, with reagents, conditions, yield and outcome of each experiment (failed ones included). It only uses data written in the Diary: always check the result."],
["🧭 Crea lo schema", "🧭 Create the scheme"],
["⏳ L'AI legge gli esperimenti e prepara schema e capitoli… (può richiedere fino a un minuto)", "⏳ The AI is reading the experiments and preparing scheme and chapters… (it may take up to a minute)"],
["⏳ Disegno lo schema…", "⏳ Drawing the scheme…"],
["⚠️ Alcuni esperimenti sono cambiati dopo l'ultima volta: premi «↻ Rifai con l'AI» per aggiornare.", "⚠️ Some experiments changed since last time: press «↻ Redo with AI» to update."],
["Schema già preparato in precedenza (nessuna nuova richiesta all'AI).", "Scheme prepared earlier (no new request to the AI)."],
["🧭 Schema di sintesi", "🧭 Synthetic scheme"],
["🧭 Reazioni svolte (non collegate in sequenza)", "🧭 Reactions performed (not in sequence)"],
["📑 Capitoli della presentazione", "📑 Chapters of the presentation"],
["riuscita", "successful"],
["riuscita in parte", "partly successful"],
["non riuscita", "not successful"],
["in corso", "ongoing"],
["⏳ Creo la presentazione…", "⏳ Creating the presentation…"],
["✅ Presentazione creata", "✅ Presentation created"],
["📊 Crea la presentazione PowerPoint", "📊 Create the PowerPoint presentation"],
["💾 Salva lo schema (PNG)", "💾 Save the scheme (PNG)"],
["↻ Rifai con l'AI", "↻ Redo with AI"],
["Per preparare schema e presentazione serve la chiave API di ", "Preparing scheme and presentation needs the API key of "],
["L'AI non ha restituito uno schema leggibile. Riprova.", "The AI did not return a readable scheme. Try again."],
["La risposta dell'AI e' incompleta (forse troppi esperimenti). Riprova o scegli un sottogruppo.", "The AI answer is incomplete (maybe too many experiments). Try again or choose a subgroup."],
["Non ci sono esperimenti in questo gruppo o progetto.", "There are no experiments in this group or project."],
["Prima crea lo schema.", "Create the scheme first."],
["Immagine dello schema non valida.", "Invalid scheme image."],
["🔎 Reazione già fatta?", "🔎 Reaction already done?"],
["Reazione già fatta?", "Reaction already done?"],
["chimica", "chemistry"],
["Cerca se la stessa reazione, con le stesse sostanze, è già stata fatta: nel Diario, negli articoli e nei brevetti", "Check whether the same reaction, with the same substances, has already been done: in the Diary, in papers and in patents"],
["Intermedio", "Intermediate"],
["— ruolo —", "— role —"],
["Nome (es. benzoic acid, acido benzoico) o SMILES", "Name (e.g. benzoic acid) or SMILES"],
["Togli", "Remove"],
["fonte:", "source:"],
["⏳ Cerco su PubChem…", "⏳ Searching PubChem…"],
["⚠️ Struttura non valida: controlla lo SMILES o il disegno.", "⚠️ Invalid structure: check the SMILES or the drawing."],
["🆕 Non presente in PubChem: forse è una molecola nuova. La cerco fra le molecole simili.", "🆕 Not in PubChem: it may be a new molecule. I will look for similar molecules."],
["❓ Nome non trovato: prova il nome inglese, il nome IUPAC o lo SMILES.", "❓ Name not found: try the English name, the IUPAC name or the SMILES."],
["⏳ L'AI legge l'immagine…", "⏳ The AI is reading the image…"],
["✅ Strutture lette:", "✅ Structures read:"],
["Per leggere le strutture dalle immagini serve la chiave API di ", "Reading structures from images needs the API key of "],
["📒 Nel tuo Diario", "📒 In your Diary"],
["stessa reazione", "same reaction"],
["sostanze in comune", "substances in common"],
["Nessun altro esperimento del Diario usa queste sostanze.", "No other experiment in the Diary uses these substances."],
["≈ Molecole simili usate per la ricerca", "≈ Similar molecules used for the search"],
["📄 Articoli che citano queste sostanze insieme (PubMed)", "📄 Papers that mention these substances together (PubMed)"],
["prodotto + reagenti: probabilmente la stessa reazione", "product + reactants: probably the same reaction"],
["con una molecola simile", "with a similar molecule"],
["Nessun articolo in PubMed cita insieme queste sostanze (PubMed copre soprattutto chimica farmaceutica e biologica: controlla anche Reaxys o SciFinder).", "No PubMed paper mentions these substances together (PubMed mainly covers medicinal and biological chemistry: check Reaxys or SciFinder too)."],
["📜 Brevetti", "📜 Patents"],
["prodotto + reagenti", "product + reactants"],
["🌐 Cerca anche su", "🌐 Search also on"],
["📋 Copia SMILES della reazione", "📋 Copy reaction SMILES"],
["📋 SMILES della reazione copiato: incollalo nell'editor di Reaxys o SciFinder", "📋 Reaction SMILES copied: paste it into the Reaxys or SciFinder editor"],
["Copia lo SMILES della reazione:", "Copy the reaction SMILES:"],
["💡 Presto la ricerca includerà anche gli esperimenti fallimentari condivisi su Sci-Fail: sapere che una reazione non funziona è un feedback negativo prezioso.", "💡 Soon the search will also include the failed experiments shared on Sci-Fail: knowing that a reaction does not work is valuable negative feedback."],
["Aggiungi almeno una sostanza.", "Add at least one substance."],
["Indica il ruolo (reagente, prodotto…) di almeno una sostanza.", "Set the role (reactant, product…) of at least one substance."],
["⏳ Cerco nel Diario…", "⏳ Searching the Diary…"],
["⏳ Cerco nel Diario, in PubMed e nei brevetti… (può richiedere qualche secondo)", "⏳ Searching the Diary, PubMed and patents… (it may take a few seconds)"],
["Nessuna sostanza riconosciuta da aggiungere.", "No recognised substance to add."],
["Sostanze (nomi IUPAC da PubChem):", "Substances (IUPAC names from PubChem):"],
["📝 Nomi IUPAC aggiunti alle Note", "📝 IUPAC names added to the Notes"],
["🔎 Questa reazione è già stata fatta?", "🔎 Has this reaction already been done?"],
["Il Diario prende le sostanze dalla tabella «Reagenti e rese» e dai file ChemDraw (.cdx, .cdxml) o .mol allegati, le trasforma nel nome IUPAC con PubChem e cerca la stessa reazione (o una simile) nel tuo Diario, negli articoli di PubMed e nei brevetti. Puoi correggere i nomi, cambiare i ruoli e aggiungere sostanze.", "The Diary takes the substances from the «Reagents and yields» table and from the attached ChemDraw (.cdx, .cdxml) or .mol files, turns them into IUPAC names with PubChem and looks for the same (or a similar) reaction in your Diary, in PubMed papers and in patents. You can correct names, change roles and add substances."],
["+ Aggiungi sostanza", "+ Add substance"],
["🔎 Cerca la reazione", "🔎 Search the reaction"],
["📒 Solo nel Diario", "📒 Diary only"],
["📝 Aggiungi i nomi IUPAC alle Note", "📝 Add IUPAC names to the Notes"],
["⏳ Leggo le sostanze dell'esperimento…", "⏳ Reading the experiment's substances…"],
["🖼️ Strutture ChemDraw incollate solo come immagine: l'AI può leggerle (controlla sempre il risultato).", "🖼️ ChemDraw structures pasted only as an image: the AI can read them (always check the result)."],
["Usale solo se contengono strutture disegnate (es. uno schema preso da un articolo).", "Use them only if they contain drawn structures (e.g. a scheme taken from a paper)."],
["🖼️ Altre immagini allegate", "🖼️ Other attached images"],
["🤖 Leggi le strutture", "🤖 Read the structures"],
["tabella «", "table «"],
["ricerca precedente", "previous search"],
["immagine (letta dall'AI: controlla)", "image (read by the AI: check it)"],
[": nessuna struttura trovata.", ": no structure found."],
[": formato ChemDraw vecchio, salvalo come .cdxml per leggerne le strutture.", ": old ChemDraw format, save it as .cdxml to read its structures."],
[": non riesco a leggerlo (", ": I cannot read it ("],
["contiene un gruppo generico o un'abbreviazione non espansa (in ChemDraw: tasto destro → Expand Label)", "contains a generic group or an unexpanded abbreviation (in ChemDraw: right click → Expand Label)"],
["Sostanze troppo comuni, ignorate nel confronto: ", "Substances too common, ignored in the comparison: "],
["Scrivi un nome o uno SMILES.", "Write a name or a SMILES."],
["L'AI non ha riconosciuto strutture in questa immagine.", "The AI did not recognise any structure in this image."]
];
const EN_MAP = new Map(EN_PAIRS);
const EN_FRAG = EN_PAIRS.filter(p => p[0].length >= 11 || /[:«»(=]\s?$|^\s|\s$|^[;,(]/.test(p[0])).sort((a, b) => b[0].length - a[0].length);
function tx(s) {
  if (UI_LANG !== "en" || typeof s !== "string") return s;
  const t = s.trim(); if (!t) return s;
  let r = EN_MAP.get(s); if (r === undefined) r = EN_MAP.get(t);
  if (r !== undefined) return r;
  const m = t.match(/^(\S{1,6}\s+)(.+)$/u);
  if (m && !/[A-Za-z0-9]/.test(m[1])) { r = EN_MAP.get(m[2]); if (r !== undefined) return m[1] + r; }
  return s;
}
function txf(s) {
  if (UI_LANG !== "en" || typeof s !== "string" || !s) return s;
  const e = tx(s); if (e !== s) return e;
  let o = s;
  for (const p of EN_FRAG) if (o.indexOf(p[0]) >= 0) o = o.split(p[0]).join(p[1]);
  return o;
}
// risultati dei calcoli (riassunto, avvisi, intestazioni, etichette) nella lingua dell'interfaccia: finiscono anche nel Word
function trRes(r) {
  if (UI_LANG !== "en" || !r) return r;
  if (r.summary) r.summary = String(r.summary).split("\n").map(txf).join("\n");
  if (r.warns) r.warns = r.warns.map(txf);
  if (r.table && r.table.length) r.table = r.table.map((row, i) => row.map(c => typeof c === "string" ? (i === 0 ? txf(c) : tx(c)) : c));
  if (r.chart) { ["xlabel", "ylabel", "note"].forEach(k => { if (typeof r.chart[k] === "string") r.chart[k] = txf(r.chart[k]); }); }
  return r;
}
function txDeep(o) {
  if (UI_LANG !== "en") return o;
  if (typeof o === "string") return tx(o);
  if (Array.isArray(o)) return o.map(txDeep);
  if (o && typeof o === "object") { Object.keys(o).forEach(k => { o[k] = txDeep(o[k]); }); }
  return o;
}
function txExample(s) {
  if (UI_LANG !== "en") return s;
  return s.replace(/Composto/g, "Compound").replace(/Controllo/g, "Control").replace(/Trattato/g, "Treated").replace(/Prova/g, "Run").replace(/Epoche/g, "Epochs").replace(/Accuratezza/g, "Accuracy");
}
if (UI_LANG === "en") {
  const FRAG_SEL = "#status, .warn, .dssum, .hint, .muted, #btnSector, #ailabel, .modal .h2";
  const doNode = n => {
    if (n.nodeType === 3) {
      const par = n.parentElement; if (!par || /^(TEXTAREA|SCRIPT|STYLE)$/.test(par.tagName) || par.closest(".notr")) return;
      const v = n.nodeValue, r = (par.closest(FRAG_SEL) || par.closest("svg")) ? txf(v) : tx(v);
      if (r !== v) n.nodeValue = r;
    } else if (n.nodeType === 1) {
      ["placeholder", "title"].forEach(a => { const v = n.getAttribute(a); if (v) { const r = tx(v); if (r !== v) n.setAttribute(a, r); } });
      n.childNodes.forEach(doNode);
    }
  };
  const start = () => {
    document.documentElement.lang = "en";
    doNode(document.body);
    new MutationObserver(ms => ms.forEach(m => {
      if (m.type === "characterData") doNode(m.target);
      else if (m.type === "attributes") doNode(m.target);
      else m.addedNodes.forEach(doNode);
    })).observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ["placeholder", "title"] });
  };
  if (document.body) start(); else document.addEventListener("DOMContentLoaded", start);
  const _al = window.alert.bind(window), _cf = window.confirm.bind(window), _pr = window.prompt.bind(window);
  window.alert = s => _al(txf(String(s)));
  window.confirm = s => _cf(txf(String(s)));
  window.prompt = (s, d) => _pr(txf(String(s)), d);
}

let SECTIONS = [
  ["obiettivo", "🎯 Obiettivo", "Qual è lo scopo dell'esperimento?", 3],
  ["procedura", "🧪 Procedura sperimentale", "Scrivi qui appunti e procedura, anche in modo disordinato: l'AI li metterà in forma.", 10],
  ["risultati", "📊 Risultati e osservazioni", "Rese, aspetto, TLC, NMR, osservazioni…", 5],
  ["note", "📝 Note e prossimi passi", "", 4]
];
const AIBTNS = [
  ["✨ Stila", "violet", "stila"],
  ["🔤 Correggi", "green", "correggi"],
  ["🌍 Versione inglese (nuovo Word)", "blue", "translate"],
  ["💡 Suggerisci titolo", "orange", "titolo"],
  ["🪄 Istruzione libera", "pink", "libera"]
];
let curId = null, active = "procedura", saveTimer = null, dirty = false, searchTimer = null;
let TREE = { groups: [], exps: [] }, archiveMode = false, curGroup = null;
const PALETTE = ["#EC4899", "#EA580C", "#B45309", "#059669", "#2563EB", "#0D9488", "#DC2626", "#64748B"];
const $ = id => document.getElementById(id);

function h(tag, props, ...kids) {
  const e = document.createElement(tag);
  for (const k in (props || {})) {
    if (k === "class") e.className = props[k];
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), props[k]);
    else e.setAttribute(k, props[k]);
  }
  for (const c of kids.flat()) {
    if (c == null) continue;
    e.append(c);
  }
  return e;
}

async function api(route, body) {
  const r = await fetch("/api/" + route, {
    method: "POST",
    headers: { "X-Token": TOKEN, "Content-Type": "application/json" },
    body: JSON.stringify(body || {})
  });
  let data = {};
  try { data = await r.json(); } catch (e) {}
  if (r.status === 403) throw new Error("Sessione scaduta: chiudi questa scheda e riapri il Diario dal file «Avvia Diario.command».");
  if (!r.ok || data.error) throw new Error(data.error || ("Errore " + r.status));
  return data;
}

let statusTimer = null;
function status(msg, ms) {
  $("status") && ($("status").textContent = msg);
  clearTimeout(statusTimer);
  if (ms) statusTimer = setTimeout(() => { $("status").textContent = ""; }, ms);
}
function fail(e) { status(""); alert(e.message || String(e)); }

function autosize(t) {
  t.style.height = "auto";
  t.style.height = Math.max(t.scrollHeight + 2, 70) + "px";
}

function collect() {
  const o = { id: curId, name: $("name").value, date: $("date").value, project: $("project").value, lang: $("lang").value };
  if (curExp && !viewEN) { o.uid = curExp.uid; o.base = curExp.updated; }
  SECTIONS.forEach(s => { o[s[0]] = $("sec_" + s[0]).value; });
  return o;
}

let viewEN = false, curExp = null, curTr = null;
function showView() {
  const src = viewEN && curTr ? curTr : curExp; if (!src) return;
  $("name").value = src.name || "";
  SECTIONS.forEach(s => { const t = $("sec_" + s[0]); t.value = src[s[0]] || ""; autosize(t); });
  $("enBanner").hidden = !viewEN;
  const can = !!curTr && $("lang").value !== "en";
  $("btnView").hidden = !can;
  $("btnView").textContent = viewEN ? "↩ Torna al testo originale" : "🇬🇧 Vedi versione inglese";
  ["date", "project", "lang", "groupsel"].forEach(id => { $(id).disabled = viewEN; });
}
async function setView(en) {
  if (curId == null) return;
  if (dirty) await saveNow();
  const d = await api("get", { id: curId });
  curExp = d.exp; curTr = d.translation; viewEN = !!en && !!curTr;
  showView(); dirty = false;
}
async function saveNow() {
  clearTimeout(saveTimer);
  if (curId == null) return;
  const r = await api(viewEN ? "tr_save" : "save", collect());
  dirty = false;
  if (!viewEN && r && curExp) {
    if (r.updated) curExp.updated = r.updated;
    if (r.id && r.id !== curId) curId = r.id;
    if (r.conflict_copy) status("⚠️ " + tx("Mentre scrivevi è arrivata una versione di questo esperimento dall'altro computer: l'ho tenuta come copia «(versione dall'altro computer)»."), 15000);
  }
  status("✅ Salvato", 2000);
  await loadList();
}

function scheduleSave() {
  dirty = true;
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => saveNow().catch(() => {}), 1500);
}

// ---------- gruppi (stile tracce di gruppo di Ableton) ----------
const gById = id => TREE.groups.find(g => g.id === id);
function inArchive(gid) {            // vero se il gruppo o un suo antenato è archiviato
  let g = gid == null ? null : gById(gid), n = 0;
  while (g && n++ < 100) { if (g.archived) return true; g = g.parent_id == null ? null : gById(g.parent_id); }
  return false;
}
function isUnder(gid, ancestorId) {  // vero se gid è dentro ancestorId (a qualsiasi livello)
  let g = gid == null ? null : gById(gid), n = 0;
  while (g && n++ < 100) { if (g.id === ancestorId) return true; g = g.parent_id == null ? null : gById(g.parent_id); }
  return false;
}
function groupPath(gid) {
  const p = []; let g = gid == null ? null : gById(gid), n = 0;
  while (g && n++ < 100) { p.unshift(g.name); g = g.parent_id == null ? null : gById(g.parent_id); }
  return p.join(" › ");
}
function countExps(gid) {
  let n = TREE.exps.filter(e => e.group_id === gid).length;
  TREE.groups.filter(g => g.parent_id === gid).forEach(g => { n += countExps(g.id); });
  return n;
}
const isArchiveRoot = g => g.archived && (g.parent_id == null || !inArchive(g.parent_id));
function orderedGroups(parent, depth, out) {
  TREE.groups.filter(g => g.parent_id === parent).forEach(g => { out.push([g, depth]); orderedGroups(g.id, depth + 1, out); });
  return out;
}

async function loadList() {
  const d = await api("tree", { q: $("search").value.trim() });
  TREE = { groups: d.groups, exps: d.exps };
  const ids = new Set(TREE.groups.map(g => g.id));
  TREE.groups.forEach(g => { if (g.parent_id != null && !ids.has(g.parent_id)) g.parent_id = null; });
  TREE.exps.forEach(e => { if (e.group_id != null && !ids.has(e.group_id)) e.group_id = null; });
  renderList();
  fillGroupSelect();
}

function fillGroupSelect() {
  const sel = $("groupsel");
  sel.innerHTML = "";
  sel.append(h("option", { value: "" }, "— nessun gruppo —"));
  orderedGroups(null, 0, []).forEach(([g, depth]) => {
    if (inArchive(g.id) && g.id !== curGroup) return;
    sel.append(h("option", { value: String(g.id) },
      "  ".repeat(depth) + "📁 " + g.name + (inArchive(g.id) ? " (archiviato)" : "")));
  });
  sel.value = curGroup == null ? "" : String(curGroup);
}

function renderExp(e, showPath, draggable) {
  const full = (e.name || "Senza nome") + (e.date ? "  ·  " + e.date : "") +
    (e.group_id != null ? "\n📁 " + groupPath(e.group_id) : "");
  const el = h("div", { class: "item" + (e.id === curId ? " sel" : ""), title: full, onclick: () => switchTo(e.id).catch(fail) },
    h("span", { class: "it-name" }, "🧪 " + (e.name || "Senza nome")),
    h("span", { class: "it-date" }, (showPath && e.group_id != null ? groupPath(e.group_id) + " · " : "") + (e.date || "")));
  if (draggable) {
    el.setAttribute("draggable", "true");
    el.addEventListener("dragstart", ev => {
      ev.stopPropagation();
      ev.dataTransfer.setData("text/plain", "exp:" + e.id);
      ev.dataTransfer.effectAllowed = "move";
    });
  }
  return el;
}

function renderGroup(g, arch) {
  const wrap = h("div", { class: "grp" });
  const ctl = h("span", { class: "gctl" });
  let items = null;
  if (!arch) {
    items = [
      ["🧪  Nuovo esperimento in questo gruppo", () => newExp(g.id)],
      ["📁  Nuovo sottogruppo", () => newGroup(g.id)],
      ["📚  Unisci tutto in un documento…", () => openMerge(g.id)],
      ["🧭  Schema e presentazione…", () => openSynth(g.id).catch(fail)],
      ["✎  Rinomina", () => renameGroup(g)],
      ["📦  Archivia (scompare dall'elenco)", () => archiveGroup(g)],
      ["🗑  Elimina il gruppo…", () => deleteGroup(g), true]];
  } else if (isArchiveRoot(g)) {
    items = [
      ["↩  Ripristina nell'elenco", () => restoreGroup(g)],
      ["🗑  Elimina il gruppo…", () => deleteGroup(g), true]];
  }
  if (items) ctl.append(h("button", { class: "gmore", title: "Azioni del gruppo", onclick: ev => openGroupMenu(ev, items, arch ? null : g) }, "⋯"));
  const head = h("div", { class: "ghead", title: groupPath(g.id), style: "background:" + g.color + ";--gc:" + g.color, onclick: () => toggleGroup(g) },
    h("span", { class: "garrow" }, g.collapsed ? "▸" : "▾"),
    h("span", { class: "gname", title: g.name }, g.name),
    h("span", { class: "gcount" }, String(countExps(g.id))),
    ctl);
  wrap.append(head);
  if (!g.collapsed) {
    const body = h("div", { class: "gbody", style: "border-left-color:" + g.color });
    TREE.groups.filter(x => x.parent_id === g.id && (arch || !x.archived)).forEach(x => body.append(renderGroup(x, arch)));
    TREE.exps.filter(e => e.group_id === g.id).forEach(e => body.append(renderExp(e, false, !arch)));
    if (!body.childNodes.length) body.append(h("div", { class: "sbnote" }, "Vuoto: trascina qui degli esperimenti"));
    wrap.append(body);
  }
  if (!arch) {
    head.setAttribute("draggable", "true");
    head.addEventListener("dragstart", ev => {
      ev.stopPropagation();
      ev.dataTransfer.setData("text/plain", "grp:" + g.id);
      ev.dataTransfer.effectAllowed = "move";
    });
    wrap.addEventListener("dragover", ev => { ev.preventDefault(); ev.stopPropagation(); head.classList.add("dropover"); });
    wrap.addEventListener("dragleave", ev => { if (!wrap.contains(ev.relatedTarget)) head.classList.remove("dropover"); });
    wrap.addEventListener("drop", ev => {
      ev.preventDefault(); ev.stopPropagation(); head.classList.remove("dropover");
      handleDrop(ev.dataTransfer.getData("text/plain"), g.id);
    });
  }
  return wrap;
}

function renderList() {
  const box = $("list");
  box.innerHTML = "";
  const q = $("search").value.trim();
  const roots = TREE.groups.filter(isArchiveRoot);
  $("btnArchive").textContent = archiveMode ? "← Esperimenti" : "📦 Archivio" + (roots.length ? " (" + roots.length + ")" : "");
  $("btnArchive").title = archiveMode ? "Torna ai miei esperimenti" : "Gruppi archiviati";
  if (archiveMode) box.append(h("div", { class: "sbnote" }, "📦 Archivio: qui ci sono i gruppi archiviati. Per rimetterne uno nell'elenco clicca ⋯ → Ripristina."));
  if (q) {
    const found = TREE.exps.filter(e => archiveMode ? (e.group_id != null && inArchive(e.group_id)) : !inArchive(e.group_id));
    if (!found.length) box.append(h("div", { class: "sbnote" }, "Nessun risultato"));
    found.forEach(e => box.append(renderExp(e, true, false)));
    return;
  }
  if (archiveMode) {
    if (!roots.length) box.append(h("div", { class: "sbnote" }, "Nessun gruppo archiviato."));
    roots.forEach(g => box.append(renderGroup(g, true)));
    return;
  }
  TREE.groups.filter(g => g.parent_id == null && !g.archived).forEach(g => box.append(renderGroup(g, false)));
  TREE.exps.filter(e => e.group_id == null).forEach(e => box.append(renderExp(e, false, true)));
  if (!box.childNodes.length) box.append(h("div", { class: "sbnote" }, "Nessun esperimento."));
}

async function handleDrop(payload, gid) {
  const m = /^(exp|grp):(\d+)$/.exec(payload || "");
  if (!m) return;
  const id = Number(m[2]);
  try {
    if (m[1] === "exp") {
      await api("exp_move", { id, group_id: gid });
      if (id === curId) curGroup = gid;
    } else {
      if (gid === id || isUnder(gid, id)) return;      // non si può spostare un gruppo dentro se stesso
      await api("group_move", { id, parent_id: gid });
    }
    if (gid != null) { const t = gById(gid); if (t && t.collapsed) await api("group_update", { id: gid, collapsed: 0 }); }
    await loadList();
  } catch (e) { fail(e); }
}

function closeMenu() { document.querySelectorAll(".gmenu").forEach(m => m.remove()); }
function openGroupMenu(ev, items, colorGroup) {
  ev.stopPropagation();
  closeMenu();
  const r = ev.currentTarget.getBoundingClientRect();
  const m = h("div", { class: "gmenu" });
  if (colorGroup) {
    const row = h("div", { class: "gcolors" }, h("span", null, "Colore"));
    PALETTE.forEach(c => row.append(h("button", {
      class: "sw" + (c === colorGroup.color ? " cur" : ""), style: "background:" + c, title: c,
      onclick: e => { e.stopPropagation(); closeMenu(); setColor(colorGroup, c).catch(fail); }
    })));
    m.append(row);
  }
  items.forEach(([label, fn, danger]) => m.append(h("button", {
    class: danger ? "danger" : "",
    onclick: e => { e.stopPropagation(); closeMenu(); Promise.resolve(fn()).catch(fail); }
  }, label)));
  document.body.append(m);
  const mw = m.offsetWidth, mh = m.offsetHeight;
  m.style.left = Math.max(8, Math.min(r.right - mw, window.innerWidth - mw - 8)) + "px";
  m.style.top = (r.bottom + mh + 8 > window.innerHeight ? Math.max(8, r.top - mh - 4) : r.bottom + 4) + "px";
}

function toggleGroup(g) {
  g.collapsed = g.collapsed ? 0 : 1;
  renderList();
  api("group_update", { id: g.id, collapsed: g.collapsed }).catch(() => {});
}
async function newGroup(parentId) {
  const name = prompt(parentId == null ? "Nome del nuovo gruppo (es. Progetto NG012):" : "Nome del sottogruppo:");
  if (name === null) return;
  await api("group_new", { name: name.trim(), parent_id: parentId });
  await loadList();
}
async function renameGroup(g) {
  const n = prompt("Nome del gruppo:", g.name);
  if (n === null || !n.trim()) return;
  await api("group_update", { id: g.id, name: n.trim() });
  await loadList();
}
async function setColor(g, c) {
  await api("group_update", { id: g.id, color: c });
  await loadList();
}
async function archiveGroup(g) {
  await api("group_update", { id: g.id, archived: 1 });
  await loadList();
  status("📦 «" + g.name + "» archiviato: lo trovi in 📦 Archivio", 7000);
}
async function restoreGroup(g) {
  await api("group_update", { id: g.id, archived: 0 });
  await loadList();
  status("✅ «" + g.name + "» ripristinato", 4000);
}
async function deleteGroup(g) {
  if (!confirm("Eliminare il gruppo «" + g.name + "»?\n\nGli esperimenti NON vengono cancellati: passano al gruppo superiore (o all'elenco principale).")) return;
  await api("group_delete", { id: g.id });
  await loadList();
}

async function switchTo(id) {
  if (id === curId) return;
  await saveNow();
  await openExp(id);
}

async function openExp(id) {
  const d = await api("get", { id });
  curId = id;
  const e = d.exp;
  curGroup = e.group_id == null ? null : e.group_id;
  $("name").value = e.name || "";
  $("date").value = e.date || "";
  $("project").value = e.project || "";
  $("lang").value = e.lang === "en" ? "en" : "";
  curExp = e; curTr = d.translation; viewEN = false;
  showView();
  renderAtt(d.attachments);
  refreshDs().catch(() => {});
  renderExpMessages().catch(() => {});
  dirty = false;
  await loadList();
}

async function newExp(gid) {
  await saveNow();
  const d = await api("new", { group_id: gid == null ? null : gid });
  await openExp(d.id);
  $("name").focus();
  $("name").select();
}

async function deleteExp() {
  if (curId == null) return;
  if (!confirm("Eliminare questo esperimento e i suoi allegati?")) return;
  clearTimeout(saveTimer);
  const d = await api("delete", { id: curId });
  curId = null;
  dirty = false;
  if (d.next) await openExp(d.next); else await newExp();
}

function setActive(k) {
  active = k;
  SECTIONS.forEach(s => $("card_" + s[0]).classList.toggle("active", s[0] === k));
  const sec = SECTIONS.find(s => s[0] === k);
  $("ailabel").textContent = "✨ AI su: " + sec[1].split(" ").slice(1).join(" ");
}

// ---------- allegati ----------
function viewImage(src, name) {
  const close = () => { v.remove(); window.removeEventListener("keydown", onKey); };
  const onKey = e => { if (e.key === "Escape") close(); };
  const v = h("div", { class: "viewer", onclick: close },
    h("img", { src, alt: name }),
    h("div", { class: "cap" }, h("span", null, name), h("button", { class: "btn grey small", onclick: close }, "Chiudi")));
  window.addEventListener("keydown", onKey);
  document.body.append(v);
}
function renderAtt(list) {
  const box = $("attlist");
  box.innerHTML = "";
  if (!list.length) {
    box.append(h("div", { class: "muted" }, "Nessun allegato. Aggiungi o trascina qui i tuoi schemi ChemDraw."));
    return;
  }
  const imgStems = new Set(list.filter(x => /\.(png|jpe?g)$/i.test(x.filename))
    .map(x => x.filename.replace(/\.[^.]*$/, "").toLowerCase()));
  list.forEach(a => {
    const chem = /\.(cdx|cdxml|cd|c3xml)$/i.test(a.filename);
    const isImg = /\.(png|jpe?g)$/i.test(a.filename);
    const stem = a.filename.replace(/\.[^.]*$/, "").toLowerCase();
    const noImg = chem && !imgStems.has(stem);
    box.append(h("div", { class: "att" },
      isImg ? h("img", { class: "thumb", src: "/att?id=" + a.id + "&t=" + TOKEN, alt: a.filename, title: "Clicca per ingrandire", onclick: () => viewImage("/att?id=" + a.id + "&t=" + TOKEN, a.filename) })
            : h("span", null, chem ? "⚗️" : "📄"),
      h("span", { class: "nm" }, a.filename,
        noImg ? h("div", { class: "warn" }, "⚠️ Nessuna immagine associata: nel Word comparirà solo il nome. Incolla lo schema da ChemDraw (⌘C → ⌘V qui) o aggiungi un PNG con lo stesso nome.") : null),
      isImg ? h("button", { class: "btn green small", onclick: () => viewImage("/att?id=" + a.id + "&t=" + TOKEN, a.filename) }, "🔍 Vedi") : null,
      h("button", { class: "btn violet small", onclick: () => api("att_open", { id: a.id }).catch(fail) }, "Apri"),
      h("button", { class: "btn blue small", onclick: () => api("att_reveal", { id: a.id }).catch(fail) }, "Cartella"),
      h("button", { class: "btn red small", onclick: () => delAtt(a.id) }, "✕")));
  });
}

async function delAtt(id) {
  if (!confirm("Rimuovere l'allegato?")) return;
  await api("att_delete", { id });
  const d = await api("get", { id: curId });
  renderAtt(d.attachments);
}

// ---------- Laboratorio: bacheca degli studenti (supervisore) ----------
function agoText(iso) {
  if (!iso) return "";
  const t = new Date(iso).getTime(); if (!isFinite(t)) return "";
  const m = Math.max(0, Math.round((Date.now() - t) / 60000));
  if (m < 1) return tx("adesso");
  if (m < 60) return m + " " + tx("min fa");
  if (m < 60 * 24) return Math.round(m / 60) + " " + tx("ore fa");
  return Math.round(m / 1440) + " " + tx("giorni fa");
}
function initials(n) { return String(n || "?").trim().split(/\s+/).slice(0, 2).map(w => w[0] || "").join("").toUpperCase() || "?"; }
function avatar(m, size) {
  const sz = size || 64;
  return h("div", { class: "labav", style: "width:" + sz + "px;height:" + sz + "px;font-size:" + Math.round(sz * 0.36) + "px;background:" + m.color }, initials(m.name),
    m.news ? h("span", { class: "labbadge" }, String(m.news)) : null);
}
// ---------- Messaggi (studente <-> supervisore) ----------
function threadBox(load, send, opts) {
  const o = opts || {}, list = h("div", { class: "msglist" }), ta = h("textarea", { class: "msgin", rows: "2", placeholder: o.placeholder || "Scrivi un messaggio…" });
  let lastKey = null;
  const draw = msgs => {
    const key = msgs.map(m => m.id).join(",");
    if (key === lastKey) return;          // niente di nuovo: non tocco la lista (cosi' non salta mentre leggi)
    lastKey = key;
    list.innerHTML = "";
    if (!msgs.length) list.append(h("div", { class: "muted", style: "padding:6px 2px" }, o.empty || "Nessun messaggio."));
    msgs.forEach(m => list.append(h("div", { class: "msg" + (m.mine ? " mine" : "") + (m.unread ? " unread" : "") },
      h("div", { class: "msgmeta" }, (m.mine ? tx("Tu") : (m.author || tx(m.role === "student" ? "Studente" : "Supervisore"))) + " · " + agoText(m.time)),
      h("div", { class: "msgtext" }, m.text))));
    list.scrollTop = list.scrollHeight;
  };
  const refresh = async () => { const d = await load(); draw(d.messages || []); return d; };
  const btn = h("button", { class: "btn violet small", onclick: async () => {
    const v = ta.value.trim(); if (!v) return;
    btn.disabled = true;
    try { await send(v); ta.value = ""; await refresh(); if (o.after) o.after(); } catch (e) { fail(e); } finally { btn.disabled = false; }
  } }, "Invia");
  ta.addEventListener("keydown", e => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); btn.click(); } });
  const el = h("div", { class: "msgbox" }, list, h("div", { class: "msgsend" }, ta, btn));
  refresh().catch(() => {});
  // i messaggi nuovi compaiono da soli: ricontrollo ogni 10 secondi finche' la finestra e' aperta
  let seenInDom = false;
  const poll = setInterval(() => {
    if (!document.body.contains(el)) { if (seenInDom) clearInterval(poll); return; }
    seenInDom = true;
    refresh().catch(() => {});
  }, 10000);
  return { el, refresh };
}
// scheda «Messaggi» dentro l'esperimento (lato studente)
async function renderExpMessages() {
  const card = $("msgcard"), banner = $("msgBanner"); if (!card) return;
  card.hidden = true; banner.hidden = true; $("msgbody").innerHTML = "";
  if (curId == null) return;
  const id = curId;
  let first;
  try { first = await api("msg_thread", { exp: id, mark: false }); } catch (e) { return; }
  if (id !== curId) return;
  if (!first.sync && !first.messages.length) return;
  const unread = first.messages.filter(m => m.unread).length;
  let marked = false;
  const tb = threadBox(async () => { const d = await api("msg_thread", { exp: id, mark: marked }); marked = true; return d; },
    text => api("msg_send", { exp: id, text }), { empty: "Nessun messaggio su questo esperimento. Qui puoi scrivere al tuo supervisore: gli arriva una notifica.", after: labBadge });
  $("msgbody").append(tb.el); card.hidden = false;
  if (unread) {
    banner.textContent = "💬 " + unread + " " + tx(unread === 1 ? "nuovo messaggio del supervisore su questo esperimento" : "nuovi messaggi del supervisore su questo esperimento") + " ↓";
    banner.hidden = false;
    banner.onclick = () => { card.scrollIntoView({ behavior: "smooth", block: "center" }); banner.hidden = true; };
  }
  setTimeout(labBadge, 800);
}

// ---------- Stanza: il laboratorio virtuale ----------
function labState(m) {
  if (!m.ok) return "wait";
  const t = new Date(m.updated).getTime(), min = isFinite(t) ? (Date.now() - t) / 60000 : 1e9;
  return min <= 15 ? "work" : (min <= 8 * 60 ? "idle" : "away");
}
function stationSVG(m, state) {
  const X = s => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const c = m.color, here = state === "work" || state === "idle";
  let s = '<svg viewBox="0 0 220 200" width="220" height="200" xmlns="http://www.w3.org/2000/svg" class="st-' + state + '">';
  // sgabello
  s += '<rect x="96" y="150" width="28" height="6" rx="3" fill="#6B7280"/><rect x="108" y="156" width="4" height="30" fill="#9CA3AF"/><rect x="96" y="184" width="28" height="4" rx="2" fill="#9CA3AF"/>';
  if (here) {
    const dy = state === "idle" ? 6 : 0;
    s += '<g class="fig" transform="translate(0 ' + dy + ')">';
    s += '<rect x="86" y="92" width="48" height="62" rx="14" fill="#fff" stroke="#D1D5DB"/>';                 // camice
    s += '<path d="M110 94 L102 112 L110 122 L118 112 Z" fill="' + c + '" opacity=".85"/>';                 // colletto
    s += '<circle cx="110" cy="70" r="24" fill="' + c + '"/><text x="110" y="77" text-anchor="middle" font-size="17" font-weight="800" fill="#fff" font-family="Helvetica,Arial,sans-serif">' + X(initials(m.name)) + "</text>";
    if (state === "work") {
      s += '<g class="arm"><rect x="128" y="104" width="44" height="11" rx="5.5" fill="#fff" stroke="#D1D5DB"/><circle cx="172" cy="109" r="6" fill="#FBD5B5"/></g>';
      s += '<rect x="48" y="104" width="42" height="11" rx="5.5" fill="#fff" stroke="#D1D5DB"/><circle cx="48" cy="109" r="6" fill="#FBD5B5"/>';
    } else {
      s += '<rect x="76" y="118" width="68" height="11" rx="5.5" fill="#fff" stroke="#D1D5DB"/>';
    }
    s += "</g>";
  }
  // bancone davanti
  s += '<rect x="6" y="128" width="208" height="12" rx="4" fill="#B08968"/><rect x="12" y="140" width="196" height="50" fill="#DDB892"/><rect x="12" y="140" width="196" height="5" fill="#9C6644" opacity=".35"/>';
  s += '<rect x="26" y="152" width="74" height="30" rx="3" fill="#E6CCB2" stroke="#B08968"/><rect x="120" y="152" width="74" height="30" rx="3" fill="#E6CCB2" stroke="#B08968"/><circle cx="63" cy="167" r="2.5" fill="#7F5539"/><circle cx="157" cy="167" r="2.5" fill="#7F5539"/>';
  // vetreria: beuta + provette
  s += '<path d="M176 92 L176 106 L160 128 L200 128 L184 106 L184 92 Z" fill="#EEF2FF" stroke="#94A3B8" stroke-width="1.5"/><path d="M168 118 L192 118 L199 127 L161 127 Z" fill="' + c + '" opacity="' + (state === "work" ? ".85" : ".35") + '"/><rect x="173" y="88" width="14" height="5" rx="2" fill="#94A3B8"/>';
  if (state === "work") s += '<circle class="bub b1" cx="176" cy="114" r="3" fill="' + c + '"/><circle class="bub b2" cx="184" cy="114" r="2.2" fill="' + c + '"/><circle class="bub b3" cx="180" cy="114" r="2.6" fill="' + c + '"/>';
  s += '<rect x="22" y="112" width="40" height="5" rx="2" fill="#9CA3AF"/>';
  [28, 40, 52].forEach((x, i) => { s += '<rect x="' + x + '" y="98" width="7" height="30" rx="3.5" fill="#F8FAFC" stroke="#94A3B8"/><rect x="' + (x + 1) + '" y="' + (112 + i * 3) + '" width="5" height="' + (15 - i * 3) + '" rx="2.5" fill="' + ["#34D399", "#FBBF24", "#60A5FA"][i] + '" opacity="' + (here ? ".9" : ".4") + '"/>'; });
  if (state === "away") s += '<text x="110" y="100" text-anchor="middle" font-size="26" opacity=".55">💤</text>';
  if (state === "wait") s += '<text x="110" y="100" text-anchor="middle" font-size="26" opacity=".55">⏳</text>';
  return s + "</svg>";
}
function roomView(data, onPick) {
  const room = h("div", { class: "room" });
  if (!data.members.length) { room.append(h("div", { class: "roomempty" }, "Il laboratorio è vuoto. Aggiungi uno studente dalla bacheca.")); return room; }
  data.members.forEach(m => {
    const state = labState(m), last = m.experiments.slice().sort((a, b) => String(b.updated).localeCompare(String(a.updated)))[0];
    let bubble = null;
    if (m.msgs) bubble = h("div", { class: "bubble msgb" }, "💬 " + (m.last_msg || ""));
    else if (state === "work" && last) bubble = h("div", { class: "bubble" }, "🧪 " + (last.name || ""));
    else if (m.news) bubble = h("div", { class: "bubble newb" }, m.news + " " + tx("novità"));
    const st = h("div", { class: "station", title: m.name, onclick: () => onPick(m.id) });
    const fig = h("div", { class: "stfig" }); fig.innerHTML = stationSVG(m, state);
    const total = (m.news || 0) + (m.msgs || 0);
    st.append(h("div", { class: "bubwrap" }, bubble), fig);
    if (total) st.append(h("span", { class: "labbadge stbadge" }, String(total)));
    st.append(h("div", { class: "stname" }, m.name),
      h("div", { class: "ststate " + state }, tx({ work: "sta lavorando", idle: "in pausa", away: "non in laboratorio", wait: "in attesa della prima sincronizzazione" }[state]) + (m.ok ? " · " + agoText(m.updated) : "")));
    room.append(st);
  });
  return room;
}

async function labBadge() {
  try {
    const d = await api("lab_get", {});
    let n = d.members.reduce((a, m) => a + (m.news || 0) + (m.msgs || 0), 0);
    try { n += (await api("msg_status", {})).total; } catch (e) {}
    const b = $("labCount"); b.textContent = n ? String(n) : ""; b.hidden = !n; b.style.display = n ? "inline-block" : "none";
    return d;
  } catch (e) { return null; }
}
async function openLab(selId) {
  let data = await api("lab_get", {}), sel = selId || null, view = "board";
  try { if (localStorage.getItem("labView") === "room") view = "room"; } catch (e) {}
  const saveView = () => { try { localStorage.setItem("labView", view); } catch (e) {} };
  const body = h("div"), bg = modal([body]);
  bg.querySelector(".modal").style.width = "min(1040px, 96vw)";
  const close = () => { clearInterval(timer); bg.remove(); labBadge(); };
  const reload = async () => { data = await api("lab_get", {}); draw(); labBadge(); };
  const busyTyping = () => { const ae = document.activeElement; return (ae && body.contains(ae) && /^(INPUT|TEXTAREA|SELECT)$/.test(ae.tagName)) || [...body.querySelectorAll(".msgin")].some(x => x.value.trim()); };
  const timer = setInterval(() => { if (!document.body.contains(bg)) { clearInterval(timer); return; } if (!body.querySelector(".labread") && !busyTyping() && document.querySelectorAll(".modal-bg").length === 1) reload().catch(() => {}); }, 30000);

  const openAdd = () => {
    const name = h("input", { type: "text", placeholder: "Nome dello studente" });
    const path = h("input", { type: "text", placeholder: "Cartella condivisa dallo studente («Diario del Ricercatore - …»)", style: "flex:1" });
    const pick = h("button", { class: "btn grey", onclick: async () => { try { const r = await api("pick_folder", {}); if (r.path) path.value = r.path; } catch (e) { fail(e); } } }, "📂 Sfoglia…");
    const add = h("button", { class: "btn green", onclick: async () => {
      try {
        const r = await api("lab_add", { name: name.value, path: path.value });
        abg.remove();
        if (!r.found) alert("Studente aggiunto, ma in quella cartella non c'è ancora il file «stato.json»: comparirà appena lo studente aggiorna il Diario e sincronizza con Drive.");
        await reload();
      } catch (e) { fail(e); }
    } }, "＋ Aggiungi");
    const abg = modal([
      h("div", { class: "h2", style: "margin:0" }, "＋ Aggiungi uno studente"),
      name, h("div", { class: "dsopt" }, path, pick),
      h("div", { class: "hint" }, "Come si collega uno studente: 1) lo studente imposta la cartella Google Drive nel suo Diario (⚙️ Impostazioni → Chiavi API e impostazioni): il Diario crea lì una cartella con il suo nome, «Diario del Ricercatore - Nome»; 2) da Google Drive lo studente la condivide con te come «Editor» (serve per i messaggi); 3) tu, in Google Drive, fai tasto destro sulla cartella condivisa → «Aggiungi scorciatoia a Drive», così compare sul tuo computer; 4) la scegli qui con «Sfoglia». Uno studente può avere più supervisori e tu puoi seguire più studenti: ogni Diario scrive solo nella propria cartella."),
      h("div", { class: "btns" }, add, h("button", { class: "btn grey", onclick: () => abg.remove() }, "Annulla"))
    ]);
    abg.style.zIndex = "12";
    name.focus();
  };

  const drawBoard = () => {
    const me = h("input", { type: "text", placeholder: "Il tuo nome", style: "max-width:260px" }); me.value = data.owner_name || "";
    const myMsgs = h("div");
    me.addEventListener("change", () => api("lab_name", { name: me.value }).catch(fail));
    body.append(
      h("div", { class: "h2", style: "margin:0" }, "🏛️ Il mio laboratorio"),
      h("div", { class: "hint" }, "Qui vedi il lavoro degli studenti che hanno condiviso con te la loro cartella. Gli aggiornamenti arrivano da soli (circa un minuto dopo che lo studente ha scritto, più il tempo di Google Drive) e ricevi una notifica."),
      h("div", { class: "labtabs" },
        h("button", { class: "aibtn2" + (view === "board" ? " primary" : ""), onclick: () => { view = "board"; saveView(); draw(); } }, "▦ Bacheca"),
        h("button", { class: "aibtn2" + (view === "room" ? " primary" : ""), onclick: () => { view = "room"; saveView(); draw(); } }, "🧪 Stanza")),
      view === "room" ? roomView(data, id => { sel = id; draw(); }) :
      h("div", { class: "labgrid" }, data.members.length ? data.members.map(m =>
        h("div", { class: "labcard" + (m.ok ? "" : " off"), onclick: () => { sel = m.id; draw(); } },
          avatar(m),
          h("div", { class: "labname" }, m.name),
          h("div", { class: "muted" }, m.ok ? (m.experiments.length + " " + tx(m.experiments.length === 1 ? "esperimento" : "esperimenti") + " · " + agoText(m.updated)) : (m.error && m.error.indexOf("manca stato.json") < 0 ? tx("⚠️ non riesco a leggere la cartella (clicca per i dettagli)") : tx("in attesa della prima sincronizzazione"))),
          m.news ? h("div", { class: "labnew" }, m.news + " " + tx("novità")) : null,
          m.msgs ? h("div", { class: "labnew msgs" }, "💬 " + m.msgs) : null))
        : h("div", { class: "muted" }, "Nessuno studente ancora. Aggiungine uno qui sotto.")),
      h("div", null, h("button", { class: "btn violet", onclick: openAdd }, "＋ Aggiungi uno studente")),
      data.my_folder ? h("div", { class: "hint" }, tx("La tua cartella in Google Drive, da condividere con chi ti segue:") + " ", h("span", { class: "notr" }, "«" + data.my_folder + "»")) : null,
      h("div", { class: "labme" }, h("span", { class: "muted" }, "Il tuo nome (come ti vede il tuo supervisore):"), me,
        data.sync ? null : h("span", { class: "muted" }, "· Per farti seguire imposta la cartella Google Drive nelle impostazioni.")),
      myMsgs,
      h("div", { class: "btns" }, h("button", { class: "btn grey", onclick: close }, "Chiudi")));
    // lato studente: messaggi dal supervisore
    api("msg_status", {}).then(ms => {
      if (!data.sync && !ms.total) return;
      myMsgs.append(h("div", { class: "h2", style: "margin:14px 0 4px;font-size:16px" }, "💬 I miei messaggi con il supervisore"));
      if (ms.items.filter(x => x.exp != null).length) myMsgs.append(h("div", { class: "msgunread" }, ms.items.filter(x => x.exp != null).map(x =>
        h("div", { class: "labrow", onclick: async () => { close(); try { await openExp(x.exp); } catch (e) { fail(e); } } },
          h("div", { class: "labrname" }, "🧪 " + (x.exp_name || tx("(senza nome)"))), h("span", { class: "labchip" }, tx("nuovo")),
          h("div", { class: "muted" }, x.author + ": " + x.text)))));
      myMsgs.append(threadBox(() => api("msg_thread", { exp: null }), text => api("msg_send", { exp: null, text }),
        { empty: "Nessun messaggio generale. I messaggi su un esperimento li trovi dentro l'esperimento.", after: labBadge }).el);
    }).catch(() => {});
  };

  const drawMember = m => {
    const list = h("div", { class: "lablist" }), read = h("div", { class: "labread-box" }, h("div", { class: "muted" }, "Scegli un esperimento a sinistra per leggerlo."));
    const groups = {};
    m.experiments.slice().sort((a, b) => String(b.updated).localeCompare(String(a.updated))).forEach(e => { const k = (e.group || []).join(" / ") || tx("Senza gruppo"); (groups[k] = groups[k] || []).push(e); });
    const gUn = (m.msg_by_exp || {}).g || 0;
    const gRow = h("div", { class: "labrow", onclick: () => {
      list.querySelectorAll(".labrow").forEach(x => x.classList.remove("on")); gRow.classList.add("on");
      const chip = gRow.querySelector(".labchip"); if (chip) chip.remove();
      read.innerHTML = "";
      read.append(h("div", { class: "labread" }, h("div", { class: "labtitle" }, "💬 " + tx("Messaggi generali")),
        threadBox(() => api("lab_thread", { member: m.id, exp: null }), text => api("lab_send", { member: m.id, exp: null, text }), { after: labBadge }).el));
      setTimeout(labBadge, 600);
    } }, h("div", { class: "labrname" }, "💬 " + tx("Messaggi generali")), gUn ? h("span", { class: "labchip msgc" }, "💬 " + gUn) : null);
    list.append(gRow);
    Object.keys(groups).forEach(k => {
      list.append(h("div", { class: "labgroup" }, "📁 " + k));
      groups[k].forEach(e => {
        const row = h("div", { class: "labrow", onclick: async () => {
          try {
            const d = await api("lab_exp", { member: m.id, exp: e.id });
            list.querySelectorAll(".labrow").forEach(x => x.classList.remove("on")); row.classList.add("on");
            e.state = "seen"; if (m.msg_by_exp) delete m.msg_by_exp[String(e.id)];
            const x = d.exp, T = d.titles || {};
            read.innerHTML = "";
            read.append(h("div", { class: "labread" },
              h("div", { class: "labtitle" }, x.name || tx("(senza nome)")),
              h("div", { class: "muted" }, [x.date, x.project, (x.group || []).join(" / ")].filter(Boolean).join(" · ") + " · " + tx("modificato") + " " + agoText(x.updated)),
              ["obiettivo", "procedura", "risultati", "note"].filter(k2 => (x.sections[k2] || "").trim()).map(k2 =>
                h("div", null, h("div", { class: "labsec" }, tx(T[k2] || k2)), h("div", { class: "labtext" }, x.sections[k2]))),
              h("div", { class: "muted", style: "margin-top:8px" }, "📎 " + (x.n_att || 0) + " " + tx("allegati") + " · 📈 " + (x.n_data || 0) + " " + tx("tabelle di dati")),
              h("div", { class: "btns", style: "position:static;padding:10px 0 0" },
                h("button", { class: "btn blue", onclick: () => api("lab_open", { member: m.id, exp: x.id }).catch(fail) }, "📄 Apri il Word")),
              h("div", { class: "labsec" }, "💬 " + tx("Messaggi su questo esperimento")),
              threadBox(() => api("lab_thread", { member: m.id, exp: x.id }), text => api("lab_send", { member: m.id, exp: x.id, text }),
                { empty: "Nessun messaggio. Scrivi qui un commento: lo studente lo trova dentro questo esperimento nel suo Diario.", after: labBadge }).el));
            row.querySelectorAll(".labchip").forEach(c => c.remove());
            labBadge();
          } catch (er) { fail(er); }
        } },
          h("div", { class: "labrname" }, e.name || tx("(senza nome)")),
          (m.msg_by_exp || {})[String(e.id)] ? h("span", { class: "labchip msgc" }, "💬 " + m.msg_by_exp[String(e.id)]) :
          (e.state === "seen" ? null : h("span", { class: "labchip " + e.state }, tx(e.state === "new" ? "nuovo" : "modificato"))),
          h("div", { class: "muted" }, (e.date || "") + " · " + agoText(e.updated)));
        list.append(row);
      });
    });
    body.append(
      h("div", { style: "display:flex;align-items:center;gap:12px;flex-wrap:wrap" },
        h("button", { class: "btn grey small", onclick: () => { sel = null; reload().catch(fail); } }, "← Laboratorio"),
        avatar(m, 44), h("div", null, h("div", { class: "labname", style: "font-size:18px" }, m.name), h("div", { class: "muted" }, m.ok ? tx("ultimo aggiornamento") + " " + agoText(m.updated) : (m.error || ""))),
        h("span", { style: "flex:1" }),
        h("button", { class: "btn grey small", onclick: () => api("lab_open", { member: m.id }).catch(fail) }, "📂 Cartella"),
        h("button", { class: "btn grey small", onclick: async () => { await api("lab_seen", { member: m.id }); await reload(); } }, "✓ Segna tutto come visto"),
        h("button", { class: "btn red small", onclick: async () => { if (confirm("Togliere questo studente dal laboratorio? I suoi file non vengono toccati.")) { await api("lab_remove", { id: m.id }); sel = null; await reload(); } } }, "Togli")),
      m.ok ? h("div", { class: "labsplit" }, list, read) : h("div", { class: "warn" }, m.error || ""),
      h("div", { class: "btns" }, h("button", { class: "btn grey", onclick: close }, "Chiudi")));
  };

  const draw = () => {
    body.innerHTML = "";
    const m = sel && data.members.find(x => x.id === sel);
    if (m) drawMember(m); else { sel = null; drawBoard(); }
  };
  draw();
}

// ---------- Il Diario su piu' computer ----------
async function openMulti() {
  let info = {};
  try { info = await api("multi_info", {}); } catch (e) { return fail(e); }
  const dev = h("input", { type: "text", placeholder: "es. Ufficio, Casa", style: "max-width:240px" }); dev.value = info.device || "";
  const path = h("input", { type: "text", placeholder: "Cartella «Diario del Ricercatore - …» in Google Drive", style: "flex:1" });
  const pick = h("button", { class: "btn grey", onclick: async () => { try { const r = await api("pick_folder", { which: "diary" }); if (r.path) path.value = r.path; } catch (e) { fail(e); } } }, "📂 Sfoglia…");
  const link = h("button", { class: "btn violet", onclick: async () => {
    if (!path.value.trim()) { alert(tx("Scegli prima la cartella del Diario con «Sfoglia».")); return; }
    if (!confirm(tx("Collego questo computer a quel Diario? Gli esperimenti già presenti su questo computer verranno aggiunti a quel Diario (non si perde niente)."))) return;
    link.disabled = true;
    try {
      if (dirty) await saveNow();
      status(tx("🔗 Collego e scarico gli esperimenti…"));
      const r = await api("link_diary", { path: path.value });
      bg.remove();
      await loadList();
      status(r.already ? tx("✅ Questo computer è già collegato a quel Diario.") : "✅ " + tx("Collegato a") + " «" + r.folder + "» · " + (r.esperimenti || 0) + " " + tx("esperimenti"), 9000);
    } catch (e) { status(""); fail(e); } finally { link.disabled = false; }
  } }, "🔗 Collega");
  const ago = t => t ? agoText(t) : "–";
  const bg = modal([
    h("div", { class: "h2", style: "margin:0" }, "💻 Il Diario su più computer"),
    h("div", { class: "hint" }, "Puoi usare lo stesso Diario su più computer (per esempio in ufficio e a casa). Gli esperimenti, i gruppi, le tabelle e gli allegati passano da un computer all'altro attraverso la tua cartella in Google Drive, circa un minuto dopo ogni modifica."),
    h("div", { class: "keyrow" }, h("b", null, "Questo computer")),
    h("div", { class: "dsopt" }, dev, h("button", { class: "btn grey small", onclick: async () => { try { await api("device_name", { name: dev.value }); status("✅ " + tx("Salvato"), 2000); } catch (e) { fail(e); } } }, "Salva")),
    info.folder ? h("div", { class: "hint" }, tx("La tua cartella in Google Drive:") + " ", h("span", { class: "notr" }, "«" + info.folder + "»")) : h("div", { class: "warn", style: "font-size:13px" }, "Questo computer non è ancora collegato a Google Drive. Per usare un Diario che hai già su un altro computer, scegli qui sotto la sua cartella."),
    info.devices && info.devices.length ? h("div", null, h("div", { class: "keyrow" }, h("b", null, "Computer che usano questo Diario")),
      info.devices.map(x => h("div", { class: "muted" }, h("span", { class: "notr" }, "💻 " + (x.name || "?") + (x.system ? " · " + x.system : "")), " · " + tx("ultima sincronizzazione") + " " + ago(x.last) + (x.me ? " · " + tx("(questo)") : "")))) : null,
    h("div", { class: "keyrow" }, h("b", null, "🔗 Usare qui un Diario che hai su un altro computer")),
    h("div", { class: "hint" }, "1) Sull'altro computer aggiorna il Diario e premi «☁️ Sincronizza con Drive». 2) Su questo computer installa Google Drive per desktop con lo stesso account. 3) Qui scegli la cartella «Diario del Ricercatore - …» dell'altro computer (in «Il mio Drive») e premi «Collega»."),
    h("div", { class: "dsopt" }, path, pick, link),
    h("div", { class: "hint" }, "Se modifichi lo stesso esperimento su due computer prima che si siano sincronizzati, il Diario tiene tutte e due le versioni: una si chiamerà «… (versione dall'altro computer)». Controllala e cancella quella che non ti serve."),
    info.error ? h("div", { class: "warn", style: "font-size:13px" }, tx("Ultimo errore di sincronizzazione: ") + info.error) : null,
    h("div", { class: "btns" }, h("button", { class: "btn grey", onclick: () => bg.remove() }, "Chiudi"))
  ]);
}
// arrivano modifiche dall'altro computer: aggiorno elenco ed esperimento aperto
let syncVer = null, syncConf = 0;
async function syncPoll() {
  let v;
  try { v = await api("sync_ver", {}); } catch (e) { return; }
  if (syncVer === null) { syncVer = v.ver; syncConf = v.conflicts; return; }
  if (v.ver === syncVer) return;
  syncVer = v.ver;
  await loadList().catch(() => {});
  if (v.conflicts > syncConf) {
    syncConf = v.conflicts;
    status("⚠️ " + tx("Un esperimento è stato modificato su due computer: trovi l'altra versione nell'elenco come «(versione dall'altro computer)»."), 15000);
  }
  if (curId == null || dirty || !curExp) return;
  try {
    const d = await api("get", { id: curId, uid: curExp.uid });
    if (d.exp.updated !== curExp.updated || d.exp.id !== curId) await openExp(d.exp.id);
  } catch (e) { await loadList().catch(() => {}); }
}

// ---------- Comandi rapidi: ⌘K / Ctrl+K (come in Notion, Linear, VS Code) ----------
function openPalette() {
  if (document.querySelector(".palette-bg")) return;
  const btn = id => () => { const b = $(id); if (b) b.click(); };
  const cmds = [
    ["🧪", "Nuovo esperimento", () => newExp(), ""],
    ["📁", "Nuovo gruppo", btn("btnNewGroup"), ""],
    ["📄", "Esporta in Word", btn("btnExport"), "esperimento aperto"],
    ["📋", "Incolla da ChemDraw", btn("btnPasteChem"), "allegati"],
    ["⚗️", "Disegna molecola", btn("btnDraw"), "allegati"],
    ["🔎", "Reazione già fatta?", btn("btnRxn"), "chimica"],
    ["＋", "Aggiungi file", btn("btnAdd"), "allegati"],
    ["🏛️", "Laboratorio", btn("btnLab"), ""],
    ["📚", "Documento di progetto", btn("btnMerge"), "documenti"],
    ["🧭", "Schema e presentazione", btn("btnSynth"), "documenti"],
    ["📂", "Cartella documenti", btn("btnDocs"), "documenti"],
    ["☁️", "Sincronizza con Drive", btn("btnSync"), "documenti"],
    ["🗂️", "Riordina documenti", btn("btnReorg"), "documenti"],
    ["🔑", "Chiavi API e impostazioni", btn("btnKey"), "impostazioni"],
    ["🧭", "Settore di ricerca", btn("btnSector"), "impostazioni"],
    ["💻", "Usa su più computer", btn("btnMulti"), "impostazioni"],
    ["🌐", UI_LANG === "en" ? "Interfaccia in italiano" : "Interfaccia in inglese", btn("btnUiLang"), "impostazioni"],
    ["🖥️", "Crea icona sul Desktop", btn("btnShortcut"), "impostazioni"],
    ["⬆️", "Cerca aggiornamenti", btn("btnUpdate"), "impostazioni"],
    ["📦", "Archivio", btn("btnArchive"), ""],
    ["⏻", "Chiudi il Diario", btn("btnQuit"), ""]
  ];
  document.querySelectorAll("#dsquick .btn").forEach(b => { const t = b.textContent.trim(); if (t) cmds.splice(3, 0, ["📈", t.replace(/^\S+\s+/, ""), () => b.click(), "dati e grafici"]); });
  (AIBTNS || []).forEach(([label, color, mode]) => cmds.push(["✨", label.replace(/^\S+\s+/, ""), () => runAI(mode), "assistente"]));
  const input = h("input", { placeholder: tx("Cerca un esperimento o un comando…") });
  const list = h("div", { class: "plist" });
  const bg = h("div", { class: "palette-bg", onclick: e => { if (e.target === bg) close(); } },
    h("div", { class: "palette" }, input, list,
      h("div", { class: "pfoot" }, h("span", null, "↑↓ " + tx("per scegliere")), h("span", null, "↵ " + tx("per aprire")), h("span", null, "esc " + tx("per chiudere")))));
  let rows = [], cur = 0, exps = [];
  const close = () => { bg.remove(); document.removeEventListener("keydown", onKey, true); };
  const norm = s => String(s || "").toLowerCase().normalize("NFD").replace(/[̀-ͯ]/g, "");
  const score = (q, s) => { const a = norm(s); if (!q) return 1; if (a.startsWith(q)) return 3; if (a.includes(" " + q)) return 2; if (a.includes(q)) return 1;
    if (q.length < 4) return 0;
    let i = 0; for (const ch of a) { if (ch === q[i]) i++; if (i === q.length) return .5; } return 0; };
  const draw = () => {
    const q = norm(input.value.trim());
    const E = exps.map(e => ({ icon: "🧪", t: e.name || tx("(senza nome)"), s: [e.date, groupPath ? (e.group_id != null ? groupPath(e.group_id) : "") : ""].filter(Boolean).join(" · "), run: () => openExp(e.id), sc: Math.max(score(q, e.name), score(q, e.project) * .8) }))
      .filter(x => x.sc > 0).sort((a, b) => b.sc - a.sc).slice(0, q ? 8 : 5);
    const C = cmds.map(c => ({ icon: c[0], t: tx(c[1]), s: tx(c[3]), run: c[2], sc: score(q, tx(c[1])) || score(q, c[1]) })).filter(x => x.sc > 0).sort((a, b) => b.sc - a.sc).slice(0, q ? 10 : 12);
    list.innerHTML = ""; rows = [];
    const sec = (title, arr) => { if (!arr.length) return; list.append(h("div", { class: "psec" }, title)); arr.forEach(x => {
      const i = rows.length;
      const el = h("div", { class: "pitem", onmousemove: () => { if (cur !== i) { cur = i; mark(); } }, onclick: () => { close(); x.run(); } },
        h("span", { class: "pi" }, x.icon), h("span", { class: "pt" }, x.t), x.s ? h("span", { class: "ps" }, x.s) : null);
      rows.push({ el, run: x.run }); list.append(el); }); };
    sec(tx("Esperimenti"), E); sec(tx("Comandi"), C);
    if (!rows.length) list.append(h("div", { class: "pempty" }, tx("Nessun risultato")));
    cur = Math.min(cur, Math.max(0, rows.length - 1)); mark();
  };
  const mark = () => rows.forEach((r, i) => { r.el.classList.toggle("on", i === cur); if (i === cur) r.el.scrollIntoView({ block: "nearest" }); });
  const onKey = e => {
    if (e.key === "Escape") { e.preventDefault(); close(); }
    else if (e.key === "ArrowDown") { e.preventDefault(); cur = Math.min(rows.length - 1, cur + 1); mark(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); cur = Math.max(0, cur - 1); mark(); }
    else if (e.key === "Enter") { e.preventDefault(); const r = rows[cur]; if (r) { close(); r.run(); } }
  };
  document.addEventListener("keydown", onKey, true);
  input.addEventListener("input", () => { cur = 0; draw(); });
  document.body.append(bg); input.focus();
  api("list", { q: "" }).then(d => { exps = d.items || []; draw(); }).catch(() => draw());
  draw();
}

async function openMerge(gid) {
  const pr = (await api("projects", {})).projects;
  const opts = [];
  TREE.groups.filter(g => !g.archived).forEach(g => opts.push(h("option", { value: "g" + g.id }, "📁 Gruppo: " + groupPath(g.id))));
  pr.forEach(p => opts.push(h("option", { value: "p" + p }, "🏷️ Progetto: " + p)));
  if (!opts.length) { alert("Non ci sono ancora gruppi o progetti."); return; }
  const sel = h("select", null, opts); if (gid != null) sel.value = "g" + gid;
  const en = h("input", { type: "checkbox" });
  const go = h("button", { class: "btn green", onclick: async () => {
    try {
      if (dirty) await saveNow();
      status("📚 Unisco gli esperimenti…"); bg.remove();
      const v = sel.value, body = { english: en.checked };
      if (v[0] === "g") body.group_id = parseInt(v.slice(1), 10); else body.project = v.slice(1);
      const d = await api("merge", body);
      status("✅ " + d.n + " esperimenti uniti in «" + d.file + "» (" + d.folder + ")" + (d.senza_traduzione.length ? " · senza traduzione: " + d.senza_traduzione.join(", ") : ""), 12000);
    } catch (e) { status(""); fail(e); }
  } }, "📚 Crea il documento");
  const bg = modal([
    h("div", { class: "h2", style: "margin:0" }, "📚 Un unico documento per il progetto"),
    h("div", { class: "hint" }, "Unisce in ordine di data tutti gli esperimenti del gruppo (sottogruppi compresi) o del progetto. È un file a parte: i Word dei singoli esperimenti non cambiano."),
    sel,
    h("label", null, en, " in inglese (usa le versioni inglesi già create con «Versione inglese»)"),
    h("div", { class: "btns" }, go, h("button", { class: "btn grey", onclick: () => bg.remove() }, "Annulla"))
  ]);
}

async function pasteChem(silent) {
  if (curId == null) return;
  status("📋 Leggo gli appunti…");
  try {
    if (dirty) await saveNow();
    const r = await api("clip_paste", { exp: curId });
    if (r.image === false) alert("Ho salvato il file ChemDraw, ma negli appunti non ho trovato l'immagine della struttura, quindi nel Word comparirà solo il nome.\n\nFormati trovati negli appunti: " + ((r.types || []).join(", ") || "nessuno") + (r.err ? "\nErrore: " + r.err : "") + "\n\nManda questo messaggio a chi ti ha dato il Diario. Intanto puoi salvare lo schema da ChemDraw come PNG e trascinarlo qui.");
    status("✅ Struttura incollata: " + r.saved.join(", "), 3000);
    const d = await api("get", { id: curId });
    renderAtt(d.attachments);
  } catch (ex) {
    status("");
    if (!silent) throw ex;
    status("Negli appunti non c'e' nessuna struttura (usa il pulsante 📋 Incolla da ChemDraw per i dettagli)", 4000);
  }
}

async function uploadFiles(files) {
  if (curId == null) return;
  for (const f of files) {
    status("⬆️ Carico " + f.name + "…");
    const r = await fetch("/api/upload?exp=" + curId + "&name=" + encodeURIComponent(f.name),
      { method: "POST", headers: { "X-Token": TOKEN }, body: f });
    if (!r.ok) {
      let m = "";
      try { m = (await r.json()).error; } catch (e) {}
      alert("Errore nel caricamento di " + f.name + ": " + m);
    }
  }
  status("✅ Allegati caricati", 2000);
  const d = await api("get", { id: curId });
  renderAtt(d.attachments);
}

// ---------- AI ----------
const engineName = () => ($("engine").value === "gemini" ? "Gemini" : "Claude");
function setBusy(b) {
  document.querySelectorAll(".aibtn").forEach(x => { x.disabled = b; });
  status(b ? "✨ " + engineName() + " sta lavorando…" : "");
}

async function runAI(mode) {
  let text, target, instr = "";
  if (mode === "translate") {
    if ($("lang").value === "en") { alert("Questa voce è già scritta in inglese."); return; }
    const engine = $("engine").value, name = engineName();
    setBusy(true);
    try {
      await saveNow();
      status("🌍 " + name + " traduce la voce…");
      if (viewEN) { viewEN = false; }
      const d = await api("translate", { id: curId, engine });
      await setView(true);
      status("✅ Tradotto. Creato «" + d.file + "» in " + d.folder, 10000);
    } catch (e) {
      if ((e.message || "").startsWith("NOKEY")) openKey("Manca la chiave API di " + name + ": incollala qui sotto.");
      else alert(e.message);
    } finally { setBusy(false); }
    return;
  }
  if (mode === "titolo") {
    text = SECTIONS.map(s => s[1] + ":\n" + $("sec_" + s[0]).value).join("\n\n");
    target = "name";
  } else {
    text = $("sec_" + active).value;
    target = active;
  }
  if (!text.replace(/[^\p{L}\p{N}]/gu, "")) { alert("Scrivi prima qualcosa nella sezione selezionata."); return; }
  if (mode === "libera") {
    instr = prompt("Cosa vuoi che faccia " + engineName() + " con questo testo?\n(es. riassumi in 3 righe, aggiungi una tabella delle rese)");
    if (!instr) return;
  }
  const engine = $("engine").value, name = engineName();
  setBusy(true);
  try {
    const d = await api("ai", { mode, text, instr, engine, lang: $("lang").value });
    showPreview(d.result, target, name);
  } catch (e) {
    if ((e.message || "").startsWith("NOKEY")) openKey("Manca la chiave API di " + name + ": incollala qui sotto.");
    else alert(e.message);
  } finally {
    setBusy(false);
  }
}

function modal(children) {
  const bg = h("div", { class: "modal-bg" }, h("div", { class: "modal" }, children));
  document.body.append(bg);
  return bg;
}

function showPreview(result, target, who) {
  const ta = h("textarea", null);
  ta.value = result;
  const close = () => bg.remove();
  const apply = append => {
    const v = ta.value;
    if (target === "name") {
      $("name").value = v.trim();
    } else {
      const box = $("sec_" + target);
      box.value = append ? (box.value + "\n\n" + v) : v;
      autosize(box);
    }
    close();
    saveNow().catch(fail);
  };
  const btns = [h("button", { class: "btn green", onclick: () => apply(false) }, "✅ Sostituisci")];
  if (target !== "name") btns.push(h("button", { class: "btn blue", onclick: () => apply(true) }, "➕ Aggiungi sotto"));
  btns.push(h("button", { class: "btn grey", onclick: () => close() }, "Annulla"));
  const bg = modal([
    h("div", { class: "h2", style: "margin:0" }, "✨ Proposta di " + (who || "Claude") + " — controlla e modifica prima di applicare"),
    ta,
    h("div", { class: "btns" }, btns)
  ]);
}

async function openKey(hint) {
  let st = { claude: false, gemini: false, gemini_model: "", chemdraw: "", sync_dir: "" };
  try { st = await api("key_status"); } catch (e) {}
  const done = "✅ già salvata (lascia vuoto per non cambiarla)";
  const cin = h("input", { type: "password", autocomplete: "off", placeholder: st.claude ? done : "sk-ant-…" });
  const gin = h("input", { type: "password", autocomplete: "off", placeholder: st.gemini ? done : "incolla la chiave Gemini" });
  const gm = h("input", { type: "text", autocomplete: "off", placeholder: "lascia vuoto: scelta automatica" });
  gm.value = st.gemini_model || "";
  const chem = h("input", { type: "text", autocomplete: "off", placeholder: "lascia vuoto: ricerca automatica" });
  chem.value = st.chemdraw || "";
  const drv = h("input", { type: "text", autocomplete: "off", placeholder: "es. ~/Library/CloudStorage/GoogleDrive-…/Il mio Drive  oppure  G:\\Il mio Drive" });
  drv.value = st.sync_dir || "";
  const drvFound = h("div", { class: "hint" }, "");
  const findDrive = async () => {
    try {
      const r = await api("drive_find");
      drvFound.innerHTML = "";
      if (!r.found.length) { drvFound.textContent = "Non ho trovato Google Drive per desktop su questo computer: installalo da google.com/drive/download oppure scrivi tu il percorso della cartella."; return; }
      drvFound.append("Trovata: ");
      r.found.forEach(p => drvFound.append(h("a", { href: "#", onclick: ev => { ev.preventDefault(); drv.value = p; } }, p), " "));
      drvFound.append(" (clicca per usarla)");
    } catch (e) { fail(e); }
  };
  const close = () => bg.remove();
  const rm = who => h("button", { class: "btn grey small", onclick: async () => {
    try { await api("set_keys", { remove: [who] }); close(); status("✅ Chiave rimossa", 2500); } catch (e) { fail(e); }
  } }, "Rimuovi");
  const bg = modal([
    h("div", { class: "h2", style: "margin:0" }, "🔑 Chiavi API e impostazioni"),
    hint ? h("div", { class: "warn", style: "font-size:14px" }, hint) : null,
    h("div", { class: "keyrow" }, h("b", null, "🟣 Claude (Anthropic)"), st.claude ? rm("claude") : null),
    h("div", { class: "hint" }, "Creala su ",
      h("a", { href: "https://console.anthropic.com", target: "_blank" }, "console.anthropic.com"), " → API keys."),
    cin,
    h("div", { class: "keyrow" }, h("b", null, "🔵 Gemini (Google)"), st.gemini ? rm("gemini") : null),
    h("div", { class: "hint" }, "Creala su ",
      h("a", { href: "https://aistudio.google.com/apikey", target: "_blank" }, "aistudio.google.com/apikey"), "."),
    gin,
    h("div", { class: "hint" }, "Modello Gemini (facoltativo, es. gemini-2.5-flash):"),
    gm,
    h("div", { class: "keyrow" }, h("b", null, "⚗️ App ChemDraw")),
    h("div", { class: "hint" }, "Di solito si trova da sola. Se serve, scrivi il nome (es. ChemDraw 23.1) o il percorso dell'app."),
    chem,
    h("div", { class: "keyrow" }, h("b", null, "☁️ Cartella di Google Drive (facoltativa)")),
    h("div", { class: "hint" }, "Il Word di ogni esperimento e una copia di sicurezza (database e allegati) vengono salvati qui, in «Diario del Ricercatore». Serve l'app Google Drive per desktop, che poi sincronizza online da sola. Si aggiorna da sola ogni 5 minuti se hai fatto modifiche, oppure con «☁️ Sincronizza con Drive»."),
    drv,
    h("div", { class: "row" }, h("button", { class: "btn blue small", onclick: () => findDrive() }, "🔎 Cerca Google Drive"),
      st.sync_last ? h("span", { class: "hint" }, "Ultima sincronizzazione: " + st.sync_last.replace("T", " ")) : null),
    drvFound,
    st.sync_error ? h("div", { class: "warn", style: "font-size:13px" }, "Ultimo errore di sincronizzazione: " + st.sync_error) : null,
    h("div", { class: "hint" }, "Le chiavi vengono salvate solo sul tuo computer, in ~/DiarioRicercatore/config.json."),
    h("div", { class: "btns" },
      h("button", { class: "btn green", onclick: async () => {
        try {
          await api("set_keys", { claude: cin.value, gemini: gin.value, gemini_model: gm.value });
          if (chem.value.trim() !== (st.chemdraw || "")) await api("chemdraw_set", { app: chem.value });
          if (drv.value.trim() !== (st.sync_dir || "")) await api("drive_set", { path: drv.value });
          close(); status("✅ Impostazioni salvate", 2500);
        } catch (e) { fail(e); }
      } }, "Salva"),
      h("button", { class: "btn grey", onclick: () => close() }, "Annulla"))
  ]);
  (hint ? (/Gemini/.test(hint) ? gin : cin) : cin).focus();
}

async function openChemDraw() {
  try {
    status("⚗️ Apro ChemDraw…");
    await api("chemdraw_open");
    status("✅ ChemDraw aperto", 3000);
  } catch (e) {
    status("");
    if (e.message !== "NOCHEMDRAW") return fail(e);
    const v = prompt("Non ho trovato ChemDraw tra le applicazioni.\nScrivi il nome dell'app (es. ChemDraw 23.1) oppure incolla il suo percorso completo (Mac: Finder, seleziona l'app e premi ⌥⌘C · Windows: il percorso di ChemDraw.exe).");
    if (!v || !v.trim()) return;
    await api("chemdraw_set", { app: v });
    try {
      await api("chemdraw_open");
      status("✅ ChemDraw aperto", 3000);
    } catch (e2) {
      await api("chemdraw_set", { app: "" });
      alert("Non riesco ad aprire «" + v.trim() + "». Controlla il nome o il percorso e riprova.");
    }
  }
}

// ---------- Disegno di molecole (JSME) ----------
let jsmeLoading = null;
function loadJsme() {
  if (window.JSApplet && window.JSApplet.JSME) return Promise.resolve();
  if (!jsmeLoading) {
    jsmeLoading = new Promise((res, rej) => {
      const sc = document.createElement("script");
      sc.src = JSME_URL; sc.async = true;
      const fail2 = m => { jsmeLoading = null; rej(new Error(m)); };
      sc.onerror = () => fail2("Non riesco a caricare l'editor di strutture. Serve la connessione a internet (oppure scarica JSME e mettilo nella cartella «jsme» accanto a diario_web.py).");
      document.head.append(sc);
      const t0 = Date.now();
      const iv = setInterval(() => {
        if (window.JSApplet && window.JSApplet.JSME) { clearInterval(iv); res(); }
        else if (Date.now() - t0 > 20000) { clearInterval(iv); fail2("L'editor di strutture non risponde."); }
      }, 200);
    });
  }
  return jsmeLoading;
}

function svgToPng(svg) {
  return new Promise((resolve, reject) => {
    let w = 0, h0 = 0;
    if (UI_LANG === "en") svg = svg.replace(/>([^<>]+)</g, (m, x) => ">" + txf(x) + "<");
    const vb = svg.match(/viewBox\s*=\s*"([\d.\-eE+ ,]+)"/i);
    if (vb) { const p = vb[1].trim().split(/[\s,]+/).map(Number); w = p[2]; h0 = p[3]; }
    const mw = svg.match(/<svg[^>]*\swidth\s*=\s*"([\d.]+)/i), mh = svg.match(/<svg[^>]*\sheight\s*=\s*"([\d.]+)/i);
    if (mw && mh) { w = parseFloat(mw[1]); h0 = parseFloat(mh[1]); }
    if (!(w > 0 && h0 > 0)) { w = 700; h0 = 400; }
    if (!/<svg[^>]*\sxmlns=/i.test(svg)) svg = svg.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"');
    if (!/<svg[^>]*\swidth=/i.test(svg)) svg = svg.replace("<svg", '<svg width="' + w + '" height="' + h0 + '"');
    const scale = Math.min(3, 1600 / w);
    const img = new Image();
    img.onload = () => {
      const cv = document.createElement("canvas");
      cv.width = Math.round(w * scale); cv.height = Math.round(h0 * scale);
      const cx = cv.getContext("2d");
      cx.fillStyle = "#fff"; cx.fillRect(0, 0, cv.width, cv.height);
      cx.drawImage(img, 0, 0, cv.width, cv.height);
      cv.toBlob(b => b ? resolve(b) : reject(new Error("Immagine non creata.")), "image/png");
    };
    img.onerror = () => reject(new Error("Non riesco a convertire il disegno in immagine."));
    img.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
  });
}

async function molImage(applet, box) {
  let svg = null;
  try { if (applet.getMolecularAreaGraphicsString) svg = applet.getMolecularAreaGraphicsString(); } catch (e) {}
  if (svg && /<svg/i.test(svg)) return svgToPng(svg);
  const cv = box.querySelector("canvas");
  if (cv) {
    return new Promise((res, rej) => {
      const out = document.createElement("canvas");
      out.width = cv.width; out.height = cv.height;
      const cx = out.getContext("2d");
      cx.fillStyle = "#fff"; cx.fillRect(0, 0, out.width, out.height);
      cx.drawImage(cv, 0, 0);
      out.toBlob(b => b ? res(b) : rej(new Error("Immagine non creata.")), "image/png");
    });
  }
  throw new Error("Questa versione dell'editor non permette di ottenere l'immagine del disegno. Disegna in ChemDraw e incolla lo schema (⌘C → ⌘V).");
}

async function openMolEditor() {
  if (curId == null) return;
  await saveNow();
  const holder = h("div", { id: "jsmebox", style: "min-height:380px;overflow:auto" }, h("div", { class: "muted" }, "Carico l'editor di strutture…"));
  const nm = h("input", { type: "text", placeholder: "Nome della molecola (es. NG012)", maxlength: "60" });
  const smi = h("div", { class: "hint" }, "");
  let applet = null;
  const close = () => bg.remove();
  const add = h("button", { class: "btn green", onclick: async () => {
    try {
      if (!applet) return;
      if (!(applet.smiles() || "").trim()) { alert("Disegna prima almeno una molecola."); return; }
      status("🧪 Creo l'immagine…");
      const png = await molImage(applet, holder);
      const mol = applet.molFile();
      const pad = n => String(n).padStart(2, "0");
      const dt = new Date();
      const stamp = dt.getFullYear() + pad(dt.getMonth() + 1) + pad(dt.getDate()) + "-" + pad(dt.getHours()) + pad(dt.getMinutes()) + pad(dt.getSeconds());
      const base = (nm.value.trim().replace(/[^\w.\- ]+/g, "").replace(/\s+/g, "_") || "molecola") + "-" + stamp;
      const files = [new File([png], base + ".png", { type: "image/png" })];
      if (mol && mol.trim()) files.push(new File([mol], base + ".mol", { type: "chemical/x-mdl-molfile" }));
      close();
      await uploadFiles(files);
    } catch (e) { fail(e); }
  } }, "Aggiungi all'esperimento");
  const bg = modal([
    h("div", { class: "h2", style: "margin:0" }, "🧪 Disegna una molecola"),
    h("div", { class: "hint" }, "Disegna la struttura o lo schema. Verrà allegata come immagine (compare nel Word) insieme al file .mol modificabile, che si apre anche con ChemDraw."),
    holder, nm, smi,
    h("div", { class: "btns" }, add, h("button", { class: "btn grey", onclick: () => close() }, "Annulla"))
  ]);
  try {
    await loadJsme();
    holder.innerHTML = "";
    const w = Math.max(320, Math.min(700, Math.floor(window.innerWidth * 0.8)));
    applet = new window.JSApplet.JSME("jsmebox", w + "px", "380px");
    applet.setCallBack("AfterStructureModified", ev => { try { smi.textContent = "SMILES: " + (ev.src.smiles() || ""); } catch (e) {} });
  } catch (e) { holder.textContent = e.message; }
}

// ---------- Reazione già fatta? (strutture -> nome IUPAC -> Diario, articoli, brevetti) ----------
const CHEM_ROLES = ["Reagente", "Prodotto", "Catalizzatore / additivo", "Solvente", "Intermedio"];
function imgToB64(url, maxSide) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => {
      const k = Math.min(1, maxSide / Math.max(img.naturalWidth, img.naturalHeight));
      const cv = document.createElement("canvas");
      cv.width = Math.max(1, Math.round(img.naturalWidth * k)); cv.height = Math.max(1, Math.round(img.naturalHeight * k));
      const cx = cv.getContext("2d"); cx.fillStyle = "#fff"; cx.fillRect(0, 0, cv.width, cv.height); cx.drawImage(img, 0, 0, cv.width, cv.height);
      resolve(cv.toDataURL("image/jpeg", 0.9).split(",")[1]);
    };
    img.onerror = () => reject(new Error("Non riesco a leggere l'immagine."));
    img.src = url;
  });
}
async function openRxnSearch() {
  if (curId == null) return;
  await saveNow();
  const expId = curId;
  const rowsBox = h("div", { class: "rxrows" }), imgBox = h("div", { class: "rxims" }), notesBox = h("div", { class: "muted", style: "font-size:12.5px" });
  const resBox = h("div", { class: "rxres" });
  const rows = [];
  let queue = Promise.resolve();
  const close = () => bg.remove();
  const isSmiles = r => r.smiles && r.input.value.trim() === r.smiles;
  const showInfo = r => {
    const i = r.info, box = r.infoEl; box.innerHTML = "";
    if (r.problem) box.append(h("div", { class: "rxwarn" }, "⚠️ " + r.problem));
    if (!i) return;
    if (i.busy) { box.append(h("span", { class: "muted" }, "⏳ Cerco su PubChem…")); return; }
    if (i.error) { box.append(h("span", { class: "rxwarn" }, "⚠️ " + i.error)); return; }
    if (i.found) {
      box.append(h("span", { class: "rxok" }, "✅ "), h("b", { class: "notr" }, i.iupac || i.title || ""),
        h("span", { class: "muted notr" }, " · " + (i.formula || "") + (i.mw ? " · " + i.mw + " g/mol" : "") + " · "),
        h("a", { href: "https://pubchem.ncbi.nlm.nih.gov/compound/" + i.cid, target: "_blank", rel: "noopener" }, "PubChem " + i.cid));
      if (i.title && i.iupac && i.title.toLowerCase() !== i.iupac.toLowerCase()) box.append(h("span", { class: "muted notr" }, " (" + i.title + ")"));
    } else if (i.invalid) box.append(h("span", { class: "rxwarn" }, "⚠️ Struttura non valida: controlla lo SMILES o il disegno."));
    else if (i.novel) box.append(h("span", { class: "rxnew" }, "🆕 Non presente in PubChem: forse è una molecola nuova. La cerco fra le molecole simili."));
    else box.append(h("span", { class: "rxwarn" }, "❓ Nome non trovato: prova il nome inglese, il nome IUPAC o lo SMILES."));
  };
  const identify = r => {
    const q = r.input.value.trim();
    if (!q) { r.info = null; showInfo(r); return queue; }
    r.info = { busy: true }; showInfo(r);
    queue = queue.then(async () => {
      try { r.info = await api("chem_identify", isSmiles(r) ? { smiles: q } : { name: q }); }
      catch (e) { r.info = { error: e.message }; }
      if (r.info && r.info.smiles && !r.smiles) r.smiles = r.info.smiles;
      showInfo(r);
      // la stessa sostanza trovata due volte (tabella e schema ChemDraw): ne tengo una sola
      const o = r.info && r.info.found && rows.find(x => x !== r && x.info && x.info.found && x.info.cid === r.info.cid);
      if (o && rows.indexOf(r) >= 0) {
        const keep = rows.indexOf(o) < rows.indexOf(r) ? o : r, drop = keep === o ? r : o;
        if (!keep.role.value) keep.role.value = drop.role.value;
        if (keep.srcEl && drop.src) keep.srcEl.append(" + " + drop.src);
        drop.el.remove(); rows.splice(rows.indexOf(drop), 1);
      }
    });
    return queue;
  };
  const addRow = (it, go) => {
    const r = { smiles: it.smiles || "", problem: it.problem || "", info: null, src: it.src || "" };
    const role = h("select", null, [h("option", { value: "" }, "— ruolo —")].concat(CHEM_ROLES.map(x => h("option", { value: x }, x))));
    role.value = CHEM_ROLES.indexOf(it.role) >= 0 ? it.role : "";
    r.input = h("input", { type: "text", class: "notr", placeholder: "Nome (es. benzoic acid, acido benzoico) o SMILES" });
    r.input.value = it.name || it.smiles || "";
    r.input.addEventListener("change", () => { if (r.input.value.trim() !== r.smiles) r.smiles = ""; r.problem = ""; identify(r); });
    r.role = role;
    r.infoEl = h("div", { class: "rxinfo" });
    const del = h("button", { class: "btn grey small", title: "Togli", onclick: () => { rows.splice(rows.indexOf(r), 1); r.el.remove(); } }, "✕");
    r.el = h("div", { class: "rxrow" }, h("div", { class: "rxline" }, role, r.input, del),
      r.srcEl = it.src ? h("div", { class: "muted", style: "font-size:11.5px" }, h("span", null, "fonte:"), " " + it.src + (it.formula ? " · " + it.formula : "")) : null, r.infoEl);
    rows.push(r); rowsBox.append(r.el);
    if (go) identify(r); else showInfo(r);
    return r;
  };
  const readImage = async (im, btn) => {
    btn.disabled = true; const old = btn.textContent; btn.textContent = "⏳ L'AI legge l'immagine…";
    try {
      const b64 = await imgToB64("/att?id=" + im.id + "&t=" + TOKEN, 1500);
      const d = await api("chem_image", { image: b64, mime: "image/jpeg", engine: $("engine").value });
      d.items.forEach(it => addRow(it, true));
      btn.textContent = tx("✅ Strutture lette:") + " " + d.items.length;
    } catch (e) {
      btn.disabled = false; btn.textContent = old;
      if ((e.message || "").startsWith("NOKEY")) openKey("Per leggere le strutture dalle immagini serve la chiave API di " + engineName() + ": incollala qui sotto.");
      else alert(e.message);
    }
  };
  const items = () => rows.map(r => {
    const i = r.info || {}, q = r.input.value.trim();
    return { name: isSmiles(r) ? (i.title || "") : q, smiles: i.smiles || r.smiles || "", role: r.role.value, cid: i.found ? i.cid : null,
      iupac: i.iupac || "", inchikey: i.inchikey || "", title: i.title || "" };
  }).filter(x => x.name || x.smiles);
  const link = (href, label) => h("a", { class: "btn grey small", href, target: "_blank", rel: "noopener" }, label);
  const render = (d, it) => {
    resBox.innerHTML = "";
    const sec = (t, kids) => resBox.append(h("div", { class: "rxsec" }, h("div", { class: "rxh" }, t), kids));
    sec("📒 Nel tuo Diario", d.local.length ? d.local.map(x => h("div", { class: "rxhit", onclick: () => { close(); openExp(x.id); } },
      h("b", { class: "notr" }, x.name), h("span", { class: "muted notr" }, " " + [x.date, x.project].filter(Boolean).join(" · ")),
      x.same ? h("span", { class: "rxbadge ok" }, "stessa reazione") : h("span", { class: "rxbadge" }, "sostanze in comune"),
      h("div", { class: "muted notr", style: "font-size:12px" }, x.shared.join(", "))))
      : h("div", { class: "muted" }, "Nessun altro esperimento del Diario usa queste sostanze."));
    if (d.similar_used && d.similar_used.length) sec("≈ Molecole simili usate per la ricerca", d.similar_used.map(x => h("div", { class: "muted notr", style: "font-size:12.5px" },
      (x.of || "") + " → " + x.similar.map(y => y.title || y.iupac).join(", "))));
    if (!d.local_only) {
      sec("📄 Articoli che citano queste sostanze insieme (PubMed)", d.articles.length ? d.articles.map(a => h("div", { class: "rxhit" },
        h("a", { class: "notr", href: a.doi ? "https://doi.org/" + a.doi : a.url, target: "_blank", rel: "noopener" }, a.title || ("PubMed " + a.pmid)),
        h("div", { class: "muted notr", style: "font-size:12px" }, [a.authors, a.journal, a.year].filter(Boolean).join(" · ") + " · PMID " + a.pmid),
        a.match ? h("span", { class: "rxbadge ok" }, "prodotto + reagenti: probabilmente la stessa reazione") : a.similar ? h("span", { class: "rxbadge" }, "con una molecola simile") : h("span", { class: "rxbadge" }, a.n + " ", "sostanze in comune")))
        : h("div", { class: "muted" }, "Nessun articolo in PubMed cita insieme queste sostanze (PubMed copre soprattutto chimica farmaceutica e biologica: controlla anche Reaxys o SciFinder)."));
      if (d.patents.length) sec("📜 Brevetti", d.patents.map(p => h("div", { class: "rxhit" }, h("a", { class: "notr", href: p.url, target: "_blank", rel: "noopener" }, p.id),
        p.match ? h("span", { class: "rxbadge ok" }, "prodotto + reagenti") : p.similar ? h("span", { class: "rxbadge" }, "con una molecola simile") : h("span", { class: "rxbadge" }, p.n + " ", "sostanze in comune"))));
    }
    if (d.notes && d.notes.length) resBox.append(h("div", { class: "muted", style: "font-size:12px" }, Array.from(new Set(d.notes)).join(" ")));
    const names = it.filter(x => x.role !== "Solvente").map(x => x.title || x.name || x.iupac).filter(Boolean).slice(0, 4);
    const q = names.map(n => '"' + n + '"').join(" ");
    const sm = r => it.filter(x => r.indexOf(x.role) >= 0 && x.smiles).map(x => x.smiles).join(".");
    const rxn = sm(["Reagente", ""]) + ">" + sm(["Catalizzatore / additivo"]) + ">" + sm(["Prodotto"]);
    const copy = h("button", { class: "btn grey small", onclick: async () => {
      try { await navigator.clipboard.writeText(rxn); status("📋 SMILES della reazione copiato: incollalo nell'editor di Reaxys o SciFinder", 7000); } catch (e) { prompt("Copia lo SMILES della reazione:", rxn); }
    } }, "📋 Copia SMILES della reazione");
    sec("🌐 Cerca anche su", h("div", { class: "dsopt" },
      names.length ? link("https://scholar.google.com/scholar?q=" + encodeURIComponent(q), "Google Scholar") : null,
      names.length ? link("https://patents.google.com/?q=" + encodeURIComponent(names.map(n => "(" + n + ")").join(" ")), "Google Patents") : null,
      link("https://www.reaxys.com/", "Reaxys"), link("https://scifinder-n.cas.org/", "SciFinder"),
      rxn.replace(/>/g, "") ? copy : null));
    resBox.append(h("div", { class: "muted", style: "font-size:12px" }, "💡 Presto la ricerca includerà anche gli esperimenti fallimentari condivisi su Sci-Fail: sapere che una reazione non funziona è un feedback negativo prezioso."));
  };
  const search = async (localOnly) => {
    await queue;
    const it = items();
    if (!it.length) { alert("Aggiungi almeno una sostanza."); return; }
    if (!it.some(x => x.role)) { alert("Indica il ruolo (reagente, prodotto…) di almeno una sostanza."); return; }
    resBox.innerHTML = ""; resBox.append(h("div", { class: "muted" }, localOnly ? "⏳ Cerco nel Diario…" : "⏳ Cerco nel Diario, in PubMed e nei brevetti… (può richiedere qualche secondo)"));
    try { const d = await api("chem_search", { id: expId, items: it, local_only: !!localOnly }); d.local_only = !!localOnly; render(d, it); resBox.scrollIntoView({ behavior: "smooth", block: "start" }); }
    catch (e) { resBox.innerHTML = ""; resBox.append(h("div", { class: "rxwarn" }, "⚠️ " + e.message)); }
  };
  const toNotes = async () => {
    await queue;
    const lines = rows.filter(r => r.info && r.info.found).map(r => "• " + (r.role.value ? r.role.value + ": " : "") + (r.info.title ? r.info.title + " — " : "") + r.info.iupac + " (" + r.info.formula + ", PubChem CID " + r.info.cid + ")");
    if (!lines.length) { alert("Nessuna sostanza riconosciuta da aggiungere."); return; }
    const box = $("sec_note");
    box.value = (box.value.trim() ? box.value.replace(/\s+$/, "") + "\n\n" : "") + tx("Sostanze (nomi IUPAC da PubChem):") + "\n" + lines.join("\n");
    box.dispatchEvent(new Event("input", { bubbles: true })); autosize(box);
    status("📝 Nomi IUPAC aggiunti alle Note", 5000);
  };
  const bg = modal([
    h("div", { class: "h2", style: "margin:0" }, "🔎 Questa reazione è già stata fatta?"),
    h("div", { class: "hint" }, "Il Diario prende le sostanze dalla tabella «Reagenti e rese» e dai file ChemDraw (.cdx, .cdxml) o .mol allegati, le trasforma nel nome IUPAC con PubChem e cerca la stessa reazione (o una simile) nel tuo Diario, negli articoli di PubMed e nei brevetti. Puoi correggere i nomi, cambiare i ruoli e aggiungere sostanze."),
    rowsBox,
    h("div", { class: "dsopt" }, h("button", { class: "btn grey small", onclick: () => addRow({ role: "Reagente" }, false).input.focus() }, "+ Aggiungi sostanza")),
    imgBox, notesBox,
    h("div", { class: "btns" },
      h("button", { class: "btn green", onclick: () => search(false) }, "🔎 Cerca la reazione"),
      h("button", { class: "btn grey", onclick: () => search(true) }, "📒 Solo nel Diario"),
      h("button", { class: "btn grey", onclick: toNotes }, "📝 Aggiungi i nomi IUPAC alle Note"),
      h("button", { class: "btn grey", onclick: close }, "Chiudi")),
    resBox
  ]);
  rowsBox.append(h("div", { class: "muted" }, "⏳ Leggo le sostanze dell'esperimento…"));
  try {
    const d = await api("chem_detect", { id: expId });
    rowsBox.innerHTML = "";
    d.items.forEach(it => addRow(it, false));
    if (!d.items.length) { addRow({ role: "Reagente" }, false); addRow({ role: "Prodotto" }, false); }
    if (d.images.length) {
      const imRow = im => { const b = h("button", { class: "btn violet small" }, "🤖 Leggi le strutture"); b.onclick = () => readImage(im, b); return h("div", { class: "rxline" }, h("span", { class: "notr", style: "flex:1;font-size:13px" }, im.filename), b); };
      const st = d.images.filter(im => im.struct), other = d.images.filter(im => !im.struct);
      if (st.length) {
        imgBox.append(h("div", { class: "muted", style: "font-size:12.5px" }, "🖼️ Strutture ChemDraw incollate solo come immagine: l'AI può leggerle (controlla sempre il risultato)."));
        st.forEach(im => imgBox.append(imRow(im)));
      }
      if (other.length) {
        const more = h("div", { class: "rxims", style: "display:none" }, h("div", { class: "muted", style: "font-size:12.5px" }, "Usale solo se contengono strutture disegnate (es. uno schema preso da un articolo)."), other.map(imRow));
        const tog = h("button", { class: "btn grey small" }, "🖼️ Altre immagini allegate");
        tog.onclick = () => { more.style.display = more.style.display === "none" ? "" : "none"; };
        imgBox.append(h("div", { class: "dsopt" }, tog), more);
      }
    }
    if (d.notes.length) notesBox.textContent = d.notes.join(" ");
    rows.forEach(r => { if (r.input.value.trim()) identify(r); });
  } catch (e) { rowsBox.innerHTML = ""; rowsBox.append(h("div", { class: "rxwarn" }, "⚠️ " + e.message)); addRow({ role: "Reagente" }, false); }
}

// ---------- Schema di sintesi e presentazione PowerPoint ----------
async function depictSmiles(list) {
  const out = {}, todo = Array.from(new Set(list.filter(Boolean)));
  if (!todo.length) return out;
  try { await loadJsme(); } catch (e) { return out; }
  const id = "jsmedepict" + Date.now();
  const box = h("div", { id, style: "position:fixed;left:-10000px;top:0;width:280px;height:210px" });
  document.body.append(box);
  try {
    const ap = new JSApplet.JSME(id, "280px", "210px", { options: "depict,noxbutton,nostar,nozoom" });
    await new Promise(r => setTimeout(r, 250));
    for (const sm of todo) {
      try {
        ap.readGenericMolecularInput(sm);
        await new Promise(r => setTimeout(r, 40));
        const svg = ap.getMolecularAreaGraphicsString ? ap.getMolecularAreaGraphicsString() : "";
        if (svg && /<svg/i.test(svg)) out[sm] = svg;
      } catch (e) {}
    }
  } catch (e) {}
  box.remove();
  return out;
}
function nestSvg(svg, x, y, w, hh) {
  try {
    const doc = new DOMParser().parseFromString(svg.replace(/^<\?xml[^>]*>\s*/, ""), "image/svg+xml");
    const r = doc.documentElement;
    if (!r || r.nodeName.toLowerCase() !== "svg") return "";
    if (!r.getAttribute("viewBox")) {
      const W = parseFloat(r.getAttribute("width")) || 280, H = parseFloat(r.getAttribute("height")) || 210;
      r.setAttribute("viewBox", "0 0 " + W + " " + H);
    }
    // via la maniglia blu di JSME e il riquadro attorno: tengo solo la molecola, ritagliata stretta
    r.querySelectorAll('polygon[fill="blue"]').forEach(e => e.remove());
    const g = r.querySelector("g"), m = g && /scale\(([\d.eE+-]+)/.exec(g.getAttribute("transform") || "");
    const sc = m ? parseFloat(m[1]) : 1, xs = [], ys = [];
    const pts = str => { const n = (str || "").match(/-?[\d.]+(?:e-?\d+)?/gi) || []; for (let i = 0; i + 1 < n.length; i += 2) { xs.push(+n[i]); ys.push(+n[i + 1]); } };
    r.querySelectorAll("line").forEach(l => { xs.push(+l.getAttribute("x1"), +l.getAttribute("x2")); ys.push(+l.getAttribute("y1"), +l.getAttribute("y2")); });
    r.querySelectorAll("text").forEach(t => { const x = +t.getAttribute("x"), y = +t.getAttribute("y"), fs = parseFloat(t.getAttribute("font-size")) || 300; xs.push(x, x + fs * 0.62 * t.textContent.length); ys.push(y - fs, y + fs * 0.25); });
    r.querySelectorAll("polygon,polyline").forEach(e => pts(e.getAttribute("points")));
    r.querySelectorAll("path").forEach(e => pts(e.getAttribute("d")));
    const ok = v => v.filter(n => isFinite(n));
    const X1 = ok(xs), Y1 = ok(ys);
    if (X1.length && Y1.length) {
      const bx0 = Math.min.apply(null, X1), by0 = Math.min.apply(null, Y1), bx9 = Math.max.apply(null, X1), by9 = Math.max.apply(null, Y1);
      const pad = Math.max(bx9 - bx0, by9 - by0) * 0.06 + 1, x0 = bx0 - pad, y0 = by0 - pad, x9 = bx9 + pad, y9 = by9 + pad;
      r.setAttribute("viewBox", [x0 * sc, y0 * sc, (x9 - x0) * sc, (y9 - y0) * sc].map(v => v.toFixed(2)).join(" "));
    }
    r.setAttribute("x", x); r.setAttribute("y", y); r.setAttribute("width", w); r.setAttribute("height", hh);
    r.setAttribute("preserveAspectRatio", "xMidYMid meet");
    return new XMLSerializer().serializeToString(r);
  } catch (e) { return ""; }
}
function wrapTxt(t, n, max) {
  const words = String(t || "").split(/\s+/).filter(Boolean), lines = [];
  let cur = "";
  words.forEach(w => { if ((cur + " " + w).trim().length > n && cur) { lines.push(cur); cur = w; } else cur = (cur + " " + w).trim(); });
  if (cur) lines.push(cur);
  if (lines.length > max) { lines.length = max; lines[max - 1] = lines[max - 1].replace(/.{0,2}$/, "") + "…"; }
  return lines;
}
// Disegna lo schema: ogni via e' una catena composto → freccia (condizioni sopra, resa sotto) → composto, a righe di 3.
function schemeSVGs(plan, pics) {
  const X = t => String(t).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const NW = 210, AW = 185, PER = 3, PAD = 26, PIC_H = 150;
  const blocks = [];   // un blocco = titolo della via + righe
  (plan.routes || []).forEach(rt => {
    const chains = []; let ch = null;
    (rt.steps || []).forEach(st => {
      const last = ch && ch.nodes[ch.nodes.length - 1];
      if (!last || (last.name !== st.from && !(last.smiles && last.smiles === st.from_smiles))) { ch = { nodes: [{ name: st.from, smiles: st.from_smiles, iupac: st.from_iupac, ai: st.from_ai }], arrows: [] }; chains.push(ch); }
      ch.arrows.push(st); ch.nodes.push({ name: st.to, smiles: st.to_smiles, iupac: st.to_iupac, ai: st.to_ai });
    });
    const rows = [];
    chains.forEach(c => {
      for (let i = 0; i < c.nodes.length - 1; i += PER - 1) {
        rows.push({ nodes: c.nodes.slice(i, i + PER), arrows: c.arrows.slice(i, i + PER - 1) });
      }
      if (c.nodes.length === 1) rows.push({ nodes: c.nodes, arrows: [] });
    });
    blocks.push({ name: rt.name, rows });
  });
  const many = blocks.length > 1;
  const iu = n => ((n.iupac && String(n.iupac).toLowerCase() !== String(n.name || "").toLowerCase()) ? wrapTxt(n.iupac, 34, 3) : []).concat(n.ai && pics[n.smiles] ? [tx("(struttura dedotta dall'AI: controlla)")] : []);
  const rowH = r => (r.nodes.some(n => pics[n.smiles]) ? PIC_H + 44 : 62) + 54 + Math.max.apply(null, r.nodes.map(n => iu(n).length * 13));
  const pages = []; let page = [], hsum = 0;
  blocks.forEach(b => b.rows.forEach((r, i) => {
    const hh = rowH(r) + (i === 0 && (many || b.name) ? 28 : 0);
    if (page.length && (hsum + hh > 640 || page.length >= 3)) { pages.push(page); page = []; hsum = 0; }
    page.push({ r, title: i === 0 && (many || b.name) ? b.name : "", hh }); hsum += hh;
  }));
  if (page.length) pages.push(page);
  return pages.map(pg => {
    const W = PAD * 2 + Math.max.apply(null, pg.map(p => p.r.nodes.length * NW + (p.r.nodes.length - 1) * AW));
    const H = PAD * 2 + pg.reduce((a, p) => a + p.hh, 0);
    let s = '<svg xmlns="http://www.w3.org/2000/svg" width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '" font-family="Helvetica,Arial,sans-serif"><rect width="100%" height="100%" fill="#fff"/>';
    let y = PAD;
    pg.forEach(p => {
      if (p.title) { s += '<text x="' + PAD + '" y="' + (y + 16) + '" font-size="14" font-weight="700" fill="#5B4BC4">' + X(p.title) + "</text>"; y += 28; }
      const r = p.r, tall = r.nodes.some(n => pics[n.smiles]);
      const boxH = tall ? PIC_H + 44 : 62, top = y + 44, mid = top + (tall ? PIC_H / 2 : boxH / 2);
      r.nodes.forEach((n, i) => {
        const x = PAD + i * (NW + AW);
        const pic = pics[n.smiles];
        s += '<rect class="synnode" data-nm="' + X(n.name || "") + '" x="' + x + '" y="' + (top - 6) + '" width="' + NW + '" height="' + (boxH + 12 + iu(n).length * 13) + '" rx="10" fill="#000" fill-opacity="0"><title>' + X(tx("Clic per correggere la struttura")) + "</title></rect>";
        if (pic) {
          s += nestSvg(pic, x, top, NW, PIC_H);
          const nl = wrapTxt(n.name, 26, 2);
          nl.forEach((l, k) => { s += '<text x="' + (x + NW / 2) + '" y="' + (top + PIC_H + 18 + k * 15) + '" text-anchor="middle" font-size="13" font-weight="700" fill="#1F2937">' + X(l) + "</text>"; });
          iu(n).forEach((l, k) => { s += '<text x="' + (x + NW / 2) + '" y="' + (top + PIC_H + 20 + nl.length * 15 + k * 13) + '" text-anchor="middle" font-size="10.5" fill="#6B7280">' + X(l) + "</text>"; });
        } else {
          const by = tall ? mid - 31 : top;
          s += '<rect x="' + x + '" y="' + by + '" width="' + NW + '" height="62" rx="10" fill="#F5F3FF" stroke="#C4B5FD"/>';
          const ls = wrapTxt(n.name, 22, 2);
          ls.forEach((l, k) => { s += '<text x="' + (x + NW / 2) + '" y="' + (by + 31 + 5 + (k - (ls.length - 1) / 2) * 17) + '" text-anchor="middle" font-size="15" font-weight="700" fill="#1F2937">' + X(l) + "</text>"; });
          iu(n).forEach((l, k) => { s += '<text x="' + (x + NW / 2) + '" y="' + (by + 62 + 15 + k * 13) + '" text-anchor="middle" font-size="10.5" fill="#6B7280">' + X(l) + "</text>"; });
        }
        if (i < r.arrows.length) {
          const a = r.arrows[i], x1 = x + NW + 10, x2 = x + NW + AW - 10, col = a.failed ? "#B91C1C" : "#374151";
          s += '<line x1="' + x1 + '" y1="' + mid + '" x2="' + (x2 - 8) + '" y2="' + mid + '" stroke="' + col + '" stroke-width="2"' + (a.failed ? ' stroke-dasharray="6 4"' : "") + "/>";
          s += '<polygon points="' + x2 + "," + mid + " " + (x2 - 12) + "," + (mid - 6) + " " + (x2 - 12) + "," + (mid + 6) + '" fill="' + col + '"/>';
          const cl = wrapTxt(a.conditions, 26, 4);
          cl.forEach((l, k) => { s += '<text x="' + ((x1 + x2) / 2) + '" y="' + (mid - 10 - (cl.length - 1 - k) * 16) + '" text-anchor="middle" font-size="13" fill="#374151">' + X(l) + "</text>"; });
          const below = (a.failed ? "✗ " : "") + (a.yield || "");
          if (below.trim()) s += '<text x="' + ((x1 + x2) / 2) + '" y="' + (mid + 22) + '" text-anchor="middle" font-size="14" font-weight="700" fill="' + (a.failed ? "#B91C1C" : "#059669") + '">' + X(below) + "</text>";
        }
      });
      y += p.hh;
    });
    return s + "</svg>";
  });
}
function reactionSVG(structs, pics) {
  const X = t => String(t).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  let R = structs.filter(f => f.role === "reactant" && pics[f.smiles]).slice(0, 2), P = structs.filter(f => f.role === "product" && pics[f.smiles]).slice(0, 2);
  const A = structs.filter(f => f.role === "reagent").map(f => f.name || "").filter(Boolean).slice(0, 2);
  if (!R.length || !P.length) {
    // ruoli mancanti: l'ultima molecola e' il prodotto; con una sola molecola la disegno senza freccia (niente ricorsione)
    const any = structs.filter(f => pics[f.smiles]).slice(0, 3);
    if (!any.length) return "";
    R = any.length > 1 ? any.slice(0, -1) : any;
    P = any.length > 1 ? any.slice(-1) : [];
  }
  const W1 = 230, H1 = 190, AW = 120, items = [];
  R.forEach((f, i) => { if (i) items.push({ plus: true }); items.push(f); });
  if (P.length) items.push({ arrow: true });
  P.forEach((f, i) => { if (i) items.push({ plus: true }); items.push(f); });
  let x = 10, s = "";
  items.forEach(it => {
    if (it.plus) { s += '<text x="' + (x + 15) + '" y="' + (H1 / 2 + 8) + '" text-anchor="middle" font-size="26" fill="#374151">+</text>'; x += 30; return; }
    if (it.arrow) {
      s += '<line x1="' + (x + 8) + '" y1="' + H1 / 2 + '" x2="' + (x + AW - 16) + '" y2="' + H1 / 2 + '" stroke="#374151" stroke-width="2"/><polygon points="' + (x + AW - 8) + "," + H1 / 2 + " " + (x + AW - 20) + "," + (H1 / 2 - 6) + " " + (x + AW - 20) + "," + (H1 / 2 + 6) + '" fill="#374151"/>';
      A.forEach((t, k) => { s += '<text x="' + (x + AW / 2) + '" y="' + (H1 / 2 - 10 - (A.length - 1 - k) * 14) + '" text-anchor="middle" font-size="11" fill="#374151">' + X(t.slice(0, 22)) + "</text>"; });
      x += AW; return;
    }
    s += nestSvg(pics[it.smiles], x, 0, W1, H1 - 30);
    const lab = it.name || it.iupac || "";
    wrapTxt(lab, 34, 2).forEach((l, k) => { s += '<text x="' + (x + W1 / 2) + '" y="' + (H1 - 16 + k * 13) + '" text-anchor="middle" font-size="11" fill="#374151">' + X(l) + "</text>"; });
    x += W1;
  });
  const W = x + 10, H = H1 + 14;
  return '<svg xmlns="http://www.w3.org/2000/svg" width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '" font-family="Helvetica,Arial,sans-serif"><rect width="100%" height="100%" fill="#fff"/>' + s + "</svg>";
}
function editStructure(name, smiles) {
  return new Promise(resolve => {
    const nm = h("input", { type: "text", class: "notr", placeholder: "Nome / etichetta (es. FM25)" }); nm.value = name || "";
    const sm = h("input", { type: "text", class: "notr", placeholder: "SMILES" }); sm.value = smiles || "";
    const holder = h("div", { id: "jsmeSyn" + Date.now(), style: "min-height:360px;overflow:auto" }, h("div", { class: "muted" }, "Carico l'editor di strutture…"));
    let applet = null, done = false, typed = false;
    sm.addEventListener("input", () => { typed = true; });
    sm.addEventListener("change", () => { if (applet && sm.value.trim()) { try { applet.readGenericMolecularInput(sm.value.trim()); } catch (e) {} } });
    const finish = v => { if (done) return; done = true; bg.remove(); resolve(v); };
    const bg = modal([
      h("div", { class: "h2", style: "margin:0" }, "✏️ Correggi la struttura"),
      h("div", { class: "hint" }, "Disegna o correggi la molecola: la struttura nuova sostituisce quella dedotta dall'AI in tutto lo schema e nella presentazione. Puoi anche incollare o scrivere lo SMILES qui sotto."),
      nm, holder, sm,
      h("div", { class: "btns" },
        h("button", { class: "btn green", onclick: () => {
          let v = sm.value.trim();
          if (applet && !typed) { try { const a = (applet.smiles() || "").trim(); if (a) v = a; } catch (e) {} }
          if (!v) { alert("Disegna la molecola o scrivi lo SMILES."); return; }
          finish({ smiles: v, name: nm.value.trim() });
        } }, "✅ Usa questa struttura"),
        h("button", { class: "btn grey", onclick: () => finish(null) }, "Annulla"))
    ]);
    bg.querySelector(".modal").classList.add("wide");
    loadJsme().then(() => {
      holder.innerHTML = "";
      const w = Math.max(320, Math.min(900, holder.clientWidth || 700));
      applet = new window.JSApplet.JSME(holder.id, w + "px", "360px");
      if (smiles) { try { applet.readGenericMolecularInput(smiles); } catch (e) {} }
      try { applet.setCallBack("AfterStructureModified", ev => { try { if (document.activeElement !== sm) { sm.value = ev.src.smiles() || sm.value; typed = false; } } catch (e) {} }); } catch (e) {}
    }).catch(e => { holder.innerHTML = ""; holder.append(h("div", { class: "muted" }, "L'editor non si carica (serve internet): puoi correggere scrivendo lo SMILES.")); holder.style.minHeight = "0"; });
  });
}
function stackSvgs(list) {
  // tutte le parti dello schema una sotto l'altra, in un'unica immagine
  const dims = list.map(sv => { const m = /width="([\d.]+)"[^>]*height="([\d.]+)"/.exec(sv); return m ? [parseFloat(m[1]), parseFloat(m[2])] : [800, 400]; });
  const W = Math.max.apply(null, dims.map(d => d[0])), H = dims.reduce((a, d) => a + d[1], 0);
  let y = 0, inner = "";
  list.forEach((sv, i) => { inner += sv.replace("<svg ", '<svg x="' + (W - dims[i][0]) / 2 + '" y="' + y + '" '); y += dims[i][1]; });
  return '<svg xmlns="http://www.w3.org/2000/svg" width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '"><rect width="100%" height="100%" fill="#fff"/>' + inner + "</svg>";
}
const blobToB64 = b => new Promise((res, rej) => { const fr = new FileReader(); fr.onload = () => res(String(fr.result).split(",")[1]); fr.onerror = () => rej(new Error("Lettura non riuscita.")); fr.readAsDataURL(b); });
async function openSynth(gid) {
  const pr = (await api("projects", {})).projects;
  const opts = [];
  TREE.groups.filter(g => !g.archived).forEach(g => opts.push(h("option", { value: "g" + g.id }, "📁 Gruppo: " + groupPath(g.id))));
  pr.forEach(p => opts.push(h("option", { value: "p" + p }, "🏷️ Progetto: " + p)));
  if (!opts.length) { alert("Non ci sono ancora gruppi o progetti."); return; }
  const sel = h("select", null, opts); if (gid != null) sel.value = "g" + gid;
  const lang = h("select", null, h("option", { value: "it" }, "Italiano"), h("option", { value: "en" }, "English"));
  lang.value = UI_LANG === "en" ? "en" : "it";
  const out = h("div", { class: "synout" }), rdBox = h("div", { class: "muted", style: "font-size:12.5px" });
  const goBtn = h("button", { class: "btn violet", onclick: () => run(!!cur) }, "🧭 Crea lo schema");
  let cur = null, svgs = [], pics = {}, rdkitOk = false, picks = [];
  const chosen = () => svgs.filter((x, i) => picks[i] !== false);
  const body = extra => { const v = sel.value, b = Object.assign({ lang: lang.value, engine: $("engine").value }, extra || {}); if (v[0] === "g") b.group_id = parseInt(v.slice(1), 10); else b.project = v.slice(1); return b; };
  const pngsB64 = async list => { const r = []; for (const sv of list) r.push(await blobToB64(await svgToPng(sv))); return r; };
  const expImgs = async () => {
    const r = {};
    for (const e of (cur && cur.exps) || []) {
      const st = [].concat(e.structs || []);
      ((cur.plan && cur.plan.routes) || []).forEach(rt => rt.steps.forEach(x => {
        if ((x.exp_ids || []).indexOf(e.id) < 0) return;
        if (x.from_smiles && !st.some(f => f.role === "reactant")) st.push({ smiles: x.from_smiles, role: "reactant", name: x.from });
        if (x.to_smiles && !st.some(f => f.role === "product")) st.push({ smiles: x.to_smiles, role: "product", name: x.to });
      }));
      const sv = reactionSVG(st, pics);
      if (sv) { try { r[e.id] = (await pngsB64([sv]))[0]; } catch (x) {} }
    }
    return r;
  };
  const show = async d => {
    cur = d; out.innerHTML = "";
    if (!d || !d.plan) { goBtn.textContent = tx("🧭 Crea lo schema"); return; }
    goBtn.textContent = tx("↻ Rifai con l'AI");
    const p = d.plan;
    out.append(h("div", { class: "muted" }, "⏳ Disegno lo schema…"));
    pics = Object.assign({}, d.svgs || {});
    const sm = []; (p.routes || []).forEach(r => r.steps.forEach(st => sm.push(st.from_smiles, st.to_smiles)));
    (d.exps || []).forEach(e => (e.structs || []).forEach(f => sm.push(f.smiles)));
    if (rdkitOk && sm.some(x => x && !pics[x])) { try { Object.assign(pics, (await api("mol_svgs", { smiles: sm.filter(x => x && !pics[x]) })).svgs || {}); } catch (e) {} }
    Object.assign(pics, await depictSmiles(sm.filter(x => x && !pics[x])));
    svgs = schemeSVGs(p, pics);
    out.innerHTML = "";
    if (d.cached) out.append(h("div", { class: "muted", style: "font-size:12.5px" }, d.stale ? "⚠️ Alcuni esperimenti sono cambiati dopo l'ultima volta: premi «↻ Rifai con l'AI» per aggiornare." : "Schema salvato: nessuna nuova richiesta all'AI. Per rifarlo premi «↻ Rifai con l'AI»."));
    out.append(h("div", { class: "rxh" }, p.has_sequence ? "🧭 Schema di sintesi" : "🧭 Reazioni svolte (non collegate in sequenza)"));
    const prev = h("div", { class: "synprev" });
    picks = svgs.map(() => true);
    svgs.forEach((sv, i) => {
      const dv = h("div"); dv.innerHTML = sv;
      if (svgs.length > 1) {
        const cb = h("input", { type: "checkbox" }); cb.checked = true;
        cb.addEventListener("change", () => { picks[i] = cb.checked; });
        prev.append(h("label", { class: "synpick" }, cb, h("span", null, "Schema"), " " + (i + 1) + "/" + svgs.length));
      }
      prev.append(dv);
    });
    out.append(prev);
    if (svgs.length > 1) out.append(h("div", { class: "muted", style: "font-size:12px" }, "☑️ Spunta gli schemi da salvare e da mettere nella presentazione."));
    out.append(h("div", { class: "muted", style: "font-size:12px" }, "✏️ Clic su una molecola dello schema per correggerne la struttura o il nome."));
    prev.querySelectorAll(".synnode").forEach(el => el.addEventListener("click", () => editNode(el.getAttribute("data-nm"))));
    const dg = d.diag || [];
    if (dg.length) {
      const none = dg.filter(x => !x.n).length;
      const det = h("details", { class: "syndiag" }, h("summary", null, h("span", null, "🔍 Strutture trovate negli esperimenti"), " (" + (dg.length - none) + "/" + dg.length + ")"),
        dg.map(x => h("div", { class: "muted notr", style: "font-size:12.5px" }, (x.n ? "✅ " : "⚪ ") + x.title + ": " + (x.lines.length ? x.lines.join(" · ") : tx("nessun file ChemDraw o immagine di struttura")))));
      out.append(det);
    }
    out.append(h("div", { class: "rxh" }, "📑 Capitoli della presentazione"));
    const ocTxt = { ok: "riuscita", partial: "riuscita in parte", failed: "non riuscita", ongoing: "in corso" };
    (p.chapters || []).forEach((c, i) => out.append(h("div", { class: "rxhit" },
      h("b", { class: "notr" }, (i + 1) + ". " + c.title),
      c.intro ? h("div", { class: "muted notr", style: "font-size:12.5px" }, c.intro) : null,
      h("ul", { class: "synul" }, c.experiments.map(e => h("li", null, h("span", { class: "notr" }, e.title + (e.reaction ? " — " + e.reaction : "")),
        e.outcome ? h("span", { class: "rxbadge" + (e.outcome === "ok" ? " ok" : e.outcome === "failed" ? " bad" : "") }, ocTxt[e.outcome]) : null))))));
    out.append(h("div", { class: "btns" },
      h("button", { class: "btn green", onclick: async ev => {
        const b = ev.currentTarget; b.disabled = true; const o = b.textContent; b.textContent = tx("⏳ Creo la presentazione…");
        try { const r = await api("synth_pptx", body({ plan: p, schemes: await pngsB64(chosen()), exp_imgs: await expImgs() })); status("✅ Presentazione «" + r.file + "» creata (" + r.slides + " diapositive) in " + r.folder, 12000); b.textContent = tx("✅ Presentazione creata"); }
        catch (e) { b.textContent = o; fail(e); } finally { b.disabled = false; }
      } }, "📊 Crea la presentazione PowerPoint"),
      h("button", { class: "btn grey", onclick: async () => {
        try {
          const list = chosen(); if (!list.length) { alert("Spunta almeno uno schema."); return; }
          const extra = list.length > 1 ? { combined: (await pngsB64([stackSvgs(list)]))[0] } : {};
          const r = await api("synth_scheme", body(Object.assign({ pngs: await pngsB64(list), nums: svgs.map((x, i) => i + 1).filter(i => picks[i - 1] !== false), total: svgs.length }, extra)));
          status("✅ " + (r.files.length > 1 ? "Schemi salvati: " : "Schema salvato: ") + r.files.join(", ") + " (" + r.folder + ")", 9000);
        } catch (e) { fail(e); }
      } }, svgs.length > 1 ? "💾 Salva gli schemi scelti (PNG)" : "💾 Salva lo schema (PNG)")));
  };
  const editNode = async name => {
    const p = cur && cur.plan; if (!p) return;
    let smiles = "", iupac = "";
    (p.routes || []).forEach(rt => rt.steps.forEach(st => ["from", "to"].forEach(sd => { if (st[sd] === name && st[sd + "_smiles"] && !smiles) { smiles = st[sd + "_smiles"]; iupac = st[sd + "_iupac"] || ""; } })));
    const res = await editStructure(name, smiles);
    if (!res) return;
    (p.routes || []).forEach(rt => rt.steps.forEach(st => ["from", "to"].forEach(sd => {
      if (st[sd] !== name) return;
      if (res.smiles !== st[sd + "_smiles"]) { st[sd + "_smiles"] = res.smiles; st[sd + "_iupac"] = ""; st[sd + "_edited"] = true; }
      st[sd + "_ai"] = false; st[sd] = res.name || name;
    })));
    (p.chapters || []).forEach(c => c.experiments.forEach(e => { if (res.name && res.name !== name && e.reaction) e.reaction = e.reaction.split(name).join(res.name); }));
    try { const d = await api("synth_save", body({ plan: p })); await show(Object.assign({}, cur, { plan: d.plan, svgs: Object.assign({}, cur.svgs || {}, d.svgs || {}), stale: false })); status("✅ Struttura corretta e schema salvato", 5000); }
    catch (e) { fail(e); }
  };
  const run = async regen => {
    out.innerHTML = ""; out.append(h("div", { class: "muted" }, "⏳ L'AI legge gli esperimenti e prepara schema e capitoli… (può richiedere fino a un minuto)"));
    goBtn.disabled = true;
    try { if (dirty) await saveNow(); await show(await api("synth_plan", body({ regen: !!regen }))); }
    catch (e) {
      out.innerHTML = "";
      if ((e.message || "").startsWith("NOKEY")) openKey("Per preparare schema e presentazione serve la chiave API di " + engineName() + ": incollala qui sotto.");
      else out.append(h("div", { class: "rxwarn" }, "⚠️ " + e.message));
    } finally { goBtn.disabled = false; }
  };
  const loadSaved = async () => { try { await show(await api("synth_plan", body({ cache_only: true }))); } catch (e) { out.innerHTML = ""; } };
  sel.addEventListener("change", loadSaved); lang.addEventListener("change", loadSaved);
  const rdStatus = async () => {
    rdBox.innerHTML = "";
    try {
      const st = await api("rdkit_status", {});
      if (st.ok) { rdkitOk = true; rdBox.append("🧪 ", h("span", null, "Lettura ChemDraw con RDKit attiva"), " (" + st.version + (st.cdx ? ", .cdx/.cdxml" : "") + ")"); return; }
      const b = h("button", { class: "btn grey small" }, "🧪 Installa RDKit");
      b.onclick = async () => { b.disabled = true; b.textContent = tx("⏳ Installo RDKit… (qualche minuto)"); try { await api("rdkit_install", {}); await rdStatus(); } catch (e) { b.disabled = false; b.textContent = tx("🧪 Installa RDKit"); alert(e.message); } };
      rdBox.append(h("span", null, "Per leggere meglio i file ChemDraw (.cdx, .cdxml) e disegnare le molecole anche senza internet puoi installare RDKit, la libreria chimica gratuita (circa 30 MB, una volta sola)."), " ", b);
    } catch (e) {}
  };
  const bg = modal([
    h("div", { class: "h2", style: "margin:0" }, "🧭 Schema di sintesi e presentazione"),
    h("div", { class: "hint" }, "L'AI legge gli esperimenti del gruppo o del progetto e ricostruisce la sequenza delle reazioni (se c'è) in uno schema. Su richiesta crea una presentazione PowerPoint: le reazioni dello stesso tipo finiscono in un unico capitolo, con reagenti, condizioni, resa ed esito di ogni esperimento (anche quelli non riusciti). Usa solo i dati scritti nel Diario: controlla sempre il risultato."),
    h("div", { class: "rxline" }, sel, lang),
    rdBox,
    h("div", { class: "btns" }, goBtn, h("button", { class: "btn grey", onclick: () => bg.remove() }, "Chiudi")),
    out
  ]);
  bg.querySelector(".modal") && bg.querySelector(".modal").classList.add("wide");
  rdStatus(); loadSaved();
}

// ---------- Cartella Google Drive ----------
async function syncDrive(silent) {
  let st = {};
  try { st = await api("key_status"); } catch (e) {}
  if (!st.sync_dir) { if (!silent) openKey("Scegli prima la cartella di Google Drive qui sotto."); return; }
  try {
    status("☁️ Sincronizzo con Drive…");
    const r = await api("drive_sync");
    status("✅ Drive aggiornato: " + r.documenti + " Word nuovi/aggiornati, " + r.allegati + " allegati copiati (" + r.esperimenti + " esperimenti)", 9000);
  } catch (e) { fail(e); }
}

// ---------- Settori di ricerca ----------
let SECTORS_SEL = null, SECTOR_NAMES = {};
const CHEM_SECTORS = ["chimica", "farmaco"];
function sectorHas(k) { return !SECTORS_SEL || !SECTORS_SEL.length || SECTORS_SEL.indexOf(k) >= 0; }
function applySections(map) {
  if (!map) return;
  SECTIONS.forEach(s => {
    const m = map[s[0]]; if (!m) return;
    s[1] = m[0]; if (m[1] !== undefined) s[2] = m[1];
    const card = $("card_" + s[0]); if (!card) return;
    card.querySelector(".h2").textContent = s[1];
    $("sec_" + s[0]).placeholder = s[2];
  });
  if (typeof active === "string" && $("ailabel")) setActive(active);
}
function applySectors() {
  const chem = !SECTORS_SEL || !SECTORS_SEL.length || SECTORS_SEL.some(s => CHEM_SECTORS.indexOf(s) >= 0);
  ["btnChem", "btnPasteChem", "btnDraw", "btnRxn"].forEach(id => { const b = $(id); if (b) b.style.display = chem ? "" : "none"; });
  const names = (SECTORS_SEL || []).map(k => SECTOR_NAMES[k]).filter(Boolean);
  $("btnSector").textContent = "🧭 Settore: " + (names.length ? (names.length > 1 ? names.length + " settori" : names[0]) : "tutti");
  $("btnSector").title = names.length ? names.join(", ") : "Scegli il tuo settore di ricerca";
  renderQuick();
}
async function loadSectors() {
  const st = await api("key_status");
  SECTOR_NAMES = st.sector_names || {};
  SECTORS_SEL = st.sectors == null ? null : st.sectors;
  applySectors();
  applySections(st.sections);
  return st.sectors == null;
}
function openSectors(first) {
  const boxes = {};
  const rows = Object.keys(SECTOR_NAMES).map(k => {
    const cb = h("input", { type: "checkbox" });
    cb.checked = (SECTORS_SEL || []).indexOf(k) >= 0;
    boxes[k] = cb;
    return h("label", { class: "secopt" }, cb, " " + SECTOR_NAMES[k]);
  });
  const close = () => bg.remove();
  const save = async () => {
    const sel = Object.keys(boxes).filter(k => boxes[k].checked);
    try { await api("sector_set", { sectors: sel }); } catch (e) { fail(e); return; }
    SECTORS_SEL = sel; applySectors(); close();
    try { applySections((await api("key_status")).sections); } catch (e) {}
  };
  const bg = modal([
    h("div", { class: "h2", style: "margin:0" }, "🧭 In che settore lavori?"),
    h("div", { class: "hint" }, "Puoi sceglierne più di uno. Il Diario mostra gli strumenti del tuo settore (per esempio il disegno delle molecole per chi fa chimica o farmacologia). Si può cambiare in qualsiasi momento."),
    h("div", { class: "secgrid" }, rows),
    h("div", { class: "btns" }, h("button", { class: "btn green", onclick: save }, "Conferma"),
      first ? null : h("button", { class: "btn grey", onclick: close }, "Annulla"))
  ]);
}

// ---------- Matematica e statistica ----------
const mean = a => a.reduce((s, x) => s + x, 0) / a.length;
const sdev = a => { if (a.length < 2) return NaN; const m = mean(a); return Math.sqrt(a.reduce((s, x) => s + (x - m) * (x - m), 0) / (a.length - 1)); };
function fmt(v, sig) {
  sig = sig || 3;
  if (v == null || !isFinite(v)) return "–";
  if (v === 0) return "0";
  const a = Math.abs(v);
  if (a >= 1e5 || a < 1e-3) return v.toExponential(sig - 1).replace("e+", "e");
  return String(parseFloat(v.toPrecision(sig)));
}
function lgam(x) {
  const c = [76.18009172947146, -86.50532032941677, 24.01409824083091, -1.231739572450155, 0.1208650973866179e-2, -0.5395239384953e-5];
  let y = x, t = x + 5.5; t -= (x + 0.5) * Math.log(t);
  let s = 1.000000000190015; for (const cc of c) { y += 1; s += cc / y; }
  return -t + Math.log(2.5066282746310005 * s / x);
}
function betacf(a, b, x) {
  const FP = 1e-300; const qab = a + b, qap = a + 1, qam = a - 1;
  let c = 1, d = 1 - qab * x / qap; if (Math.abs(d) < FP) d = FP; d = 1 / d; let hh = d;
  for (let m = 1; m <= 300; m++) {
    const m2 = 2 * m; let aa = m * (b - m) * x / ((qam + m2) * (a + m2));
    d = 1 + aa * d; if (Math.abs(d) < FP) d = FP; c = 1 + aa / c; if (Math.abs(c) < FP) c = FP; d = 1 / d; hh *= d * c;
    aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2));
    d = 1 + aa * d; if (Math.abs(d) < FP) d = FP; c = 1 + aa / c; if (Math.abs(c) < FP) c = FP; d = 1 / d;
    const del = d * c; hh *= del; if (Math.abs(del - 1) < 3e-12) break;
  }
  return hh;
}
function incbeta(x, a, b) {
  if (x <= 0) return 0; if (x >= 1) return 1;
  const bt = Math.exp(lgam(a + b) - lgam(a) - lgam(b) + a * Math.log(x) + b * Math.log(1 - x));
  return x < (a + 1) / (a + b + 2) ? bt * betacf(a, b, x) / a : 1 - bt * betacf(b, a, 1 - x) / b;
}
const T975 = [0, 12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228, 2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086, 2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042];
function tcrit(df) { if (df < 1) return NaN; if (df <= 30) return T975[Math.round(df)]; if (df <= 60) return 2.0 - (df - 30) * 0.00133; if (df <= 120) return 2.0 - 0.04 - (df - 60) * 0.0003; return 1.96; }
function pStars(p) { return p < 0.001 ? "***" : p < 0.01 ? "**" : p < 0.05 ? "*" : "ns"; }
function fmtP(p) { return p < 0.0001 ? "p < 0.0001" : "p = " + p.toFixed(4).replace(/0+$/, "").replace(/\.$/, ""); }
function welch(a, b) {
  const n1 = a.length, n2 = b.length; if (n1 < 2 || n2 < 2) return null;
  const v1 = sdev(a) ** 2 / n1, v2 = sdev(b) ** 2 / n2; if (v1 + v2 === 0) return null;
  const t = (mean(a) - mean(b)) / Math.sqrt(v1 + v2);
  const df = (v1 + v2) ** 2 / (v1 * v1 / (n1 - 1) + v2 * v2 / (n2 - 1));
  return { t, df, p: incbeta(df / (df + t * t), df / 2, 0.5) };
}
function anova1(groups) {
  const k = groups.length, all = [].concat(...groups), N = all.length; if (k < 2 || N - k < 1) return null;
  const gm = mean(all); let ssb = 0, ssw = 0;
  groups.forEach(g => { const m = mean(g); ssb += g.length * (m - gm) ** 2; g.forEach(v => { ssw += (v - m) ** 2; }); });
  if (ssw === 0) return null;
  const d1 = k - 1, d2 = N - k, F = (ssb / d1) / (ssw / d2);
  return { F, d1, d2, p: incbeta(d2 / (d2 + d1 * F), d2 / 2, d1 / 2) };
}
function solveLin(A, b) {
  const n = b.length, M = A.map((r, i) => r.concat([b[i]]));
  for (let i = 0; i < n; i++) {
    let p = i; for (let r = i + 1; r < n; r++) if (Math.abs(M[r][i]) > Math.abs(M[p][i])) p = r;
    if (Math.abs(M[p][i]) < 1e-300) return null;
    const tmp = M[i]; M[i] = M[p]; M[p] = tmp;
    for (let r = 0; r < n; r++) { if (r === i) continue; const f = M[r][i] / M[i][i]; for (let c = i; c <= n; c++) M[r][c] -= f * M[i][c]; }
  }
  return M.map((r, i) => r[n] / r[i]);
}
function invMat(A) {
  const n = A.length, cols = [];
  for (let j = 0; j < n; j++) { const e = Array(n).fill(0); e[j] = 1; const s = solveLin(A, e); if (!s) return null; cols.push(s); }
  return A.map((_, i) => cols.map(c => c[i]));
}
// minimi quadrati non lineari (Levenberg-Marquardt) su model(x, p); free = indici dei parametri liberi
function lsq(model, xs, ys, p0, free) {
  let p = p0.slice(), lam = 1e-2;
  const sse = pp => { let s = 0; for (let i = 0; i < xs.length; i++) { const r = ys[i] - model(xs[i], pp); s += r * r; } return s; };
  const jac = pp => xs.map(x => free.map(k => {
    const hh = 1e-6 * Math.max(Math.abs(pp[k]), 1e-3), q = pp.slice(), q2 = pp.slice(); q[k] += hh; q2[k] -= hh;
    return (model(x, q) - model(x, q2)) / (2 * hh);
  }));
  const normal = pp => {
    const J = jac(pp), k = free.length, A = Array.from({ length: k }, () => Array(k).fill(0)), g = Array(k).fill(0);
    for (let i = 0; i < xs.length; i++) { const r = ys[i] - model(xs[i], pp); for (let a = 0; a < k; a++) { g[a] += J[i][a] * r; for (let b = 0; b < k; b++) A[a][b] += J[i][a] * J[i][b]; } }
    return { A, g };
  };
  let cost = sse(p);
  if (!isFinite(cost)) return null;
  for (let it = 0; it < 300; it++) {
    const { A, g } = normal(p); let improved = false, tiny = false;
    for (let tr = 0; tr < 14; tr++) {
      const B = A.map((row, a) => row.map((v, b) => a === b ? v * (1 + lam) + 1e-12 : v));
      const d = solveLin(B, g); if (!d) { lam *= 10; continue; }
      const q = p.slice(); free.forEach((kk, a) => { q[kk] += d[a]; });
      const c = sse(q);
      if (isFinite(c) && c < cost) { tiny = (cost - c) / (cost + 1e-30) < 1e-13; p = q; cost = c; lam = Math.max(lam / 5, 1e-9); improved = true; break; }
      lam *= 5;
    }
    if (!improved || tiny) break;
  }
  const { A } = normal(p), inv = invMat(A), df = xs.length - free.length;
  const se = Array(p.length).fill(NaN);
  if (inv && df > 0) { const s2 = cost / df; free.forEach((k, a) => { se[k] = Math.sqrt(Math.max(0, s2 * inv[a][a])); }); }
  return { p, sse: cost, df, se };
}
function r2of(ys, sse) { const m = mean(ys); const sst = ys.reduce((s, y) => s + (y - m) ** 2, 0); return sst > 0 ? 1 - sse / sst : NaN; }

// curva dose-risposta a 4 parametri: y = bottom + (top-bottom) / (1 + 10^((logEC50 - logx) * hill))
const model4 = (x, p) => p[0] + (p[1] - p[0]) / (1 + Math.pow(10, Math.max(-300, Math.min(300, (p[2] - x) * p[3]))));
function fit4PL(pts, fix) {
  const lx = pts.map(q => Math.log10(q.x)), ys = pts.map(q => q.y);
  const ux = Array.from(new Set(lx)).sort((a, b) => a - b);
  if (ux.length < (fix ? 3 : 4) || pts.length < (fix ? 3 : 5)) return null;
  const mu = ux.map(u => mean(ys.filter((_, i) => lx[i] === u)));
  const lo = Math.min.apply(null, mu), hi = Math.max.apply(null, mu), dec = mu[0] > mu[mu.length - 1];
  const mid = (lo + hi) / 2; let c0 = ux[Math.floor(ux.length / 2)];
  for (let i = 0; i < ux.length - 1; i++) if ((mu[i] - mid) * (mu[i + 1] - mid) <= 0) { c0 = (ux[i] + ux[i + 1]) / 2; break; }
  const free = fix ? [2, 3] : [0, 1, 2, 3]; let best = null;
  for (const hh of [1, 0.6, 2]) for (const dc of [0, -0.5, 0.5, 1, -1]) {
    const r = lsq(model4, lx, ys, [fix ? fix[0] : lo, fix ? fix[1] : hi, c0 + dc, dec ? -hh : hh], free);
    if (r && (!best || r.sse < best.sse)) best = r;
  }
  if (!best) return null;
  const p = best.p, t = tcrit(best.df), c = p[2], se = best.se[2];
  const out = { bottom: p[0], top: p[1], logc: c, hill: p[3], ec50: Math.pow(10, c), sse: best.sse, df: best.df, r2: r2of(ys, best.sse), n: pts.length, se: best.se, dec };
  if (isFinite(se) && isFinite(t)) out.ci = [Math.pow(10, c - t * se), Math.pow(10, c + t * se)];
  out.curve = [];
  const a = ux[0] - 0.4, b = ux[ux.length - 1] + 0.4;
  for (let i = 0; i <= 120; i++) { const x = a + (b - a) * i / 120; out.curve.push([Math.pow(10, x), model4(x, p)]); }
  return out;
}
function fitLinear(pts) {
  const n = pts.length; if (n < 3) return null;
  const mx = mean(pts.map(q => q.x)), my = mean(pts.map(q => q.y));
  let sxx = 0, sxy = 0; pts.forEach(q => { sxx += (q.x - mx) ** 2; sxy += (q.x - mx) * (q.y - my); });
  if (sxx === 0) return null;
  const m = sxy / sxx, q0 = my - m * mx; let sse = 0; pts.forEach(q => { sse += (q.y - (q0 + m * q.x)) ** 2; });
  const s2 = sse / (n - 2), sem = Math.sqrt(s2 / sxx), seq = Math.sqrt(s2 * (1 / n + mx * mx / sxx));
  const xs = pts.map(q => q.x), a = Math.min.apply(null, xs), b = Math.max.apply(null, xs);
  return { slope: m, intercept: q0, se_slope: sem, se_int: seq, r2: r2of(pts.map(q => q.y), sse), n, curve: [[a, q0 + m * a], [b, q0 + m * b]] };
}
function fitMM(pts) {
  const xs = pts.map(q => q.x), ys = pts.map(q => q.y); if (new Set(xs).size < 3 || pts.length < 4) return null;
  const model = (x, p) => p[0] * x / (p[1] + x), vmax = Math.max.apply(null, ys), sx = xs.slice().sort((a, b) => a - b);
  let best = null;
  for (const f of [1, 0.3, 3]) { const r = lsq(model, xs, ys, [vmax * 1.1, Math.max(1e-12, sx[Math.floor(sx.length / 2)]) * f], [0, 1]); if (r && (!best || r.sse < best.sse)) best = r; }
  if (!best) return null;
  const hi = sx[sx.length - 1], curve = [];
  for (let i = 0; i <= 100; i++) { const x = hi * 1.05 * i / 100; curve.push([x, model(x, best.p)]); }
  return { vmax: best.p[0], km: best.p[1], se: best.se, r2: r2of(ys, best.sse), n: pts.length, curve };
}

function fitPoly2(pts) {
  const n = pts.length; if (n < 4) return null;
  const S = k => pts.reduce((s, q) => s + Math.pow(q.x, k), 0), T = k => pts.reduce((s, q) => s + q.y * Math.pow(q.x, k), 0);
  const c = solveLin([[n, S(1), S(2)], [S(1), S(2), S(3)], [S(2), S(3), S(4)]], [T(0), T(1), T(2)]); if (!c) return null;
  let sse = 0; pts.forEach(q => { sse += (q.y - (c[0] + c[1] * q.x + c[2] * q.x * q.x)) ** 2; });
  const xs = pts.map(q => q.x), a = Math.min.apply(null, xs), b = Math.max.apply(null, xs), curve = [];
  for (let i = 0; i <= 100; i++) { const x = a + (b - a) * i / 100; curve.push([x, c[0] + c[1] * x + c[2] * x * x]); }
  return { c, r2: r2of(pts.map(q => q.y), sse), n, curve };
}
function fitExp(pts) {
  const p = pts.filter(q => q.y > 0); if (p.length < 3) return null;
  const lin = fitLinear(p.map(q => ({ x: q.x, y: Math.log(q.y) }))); if (!lin) return null;
  const model = (x, q) => q[0] * Math.exp(Math.max(-700, Math.min(700, q[1] * x)));
  const r = lsq(model, p.map(q => q.x), p.map(q => q.y), [Math.exp(lin.intercept), lin.slope], [0, 1]); if (!r) return null;
  const xs = p.map(q => q.x), a = Math.min.apply(null, xs), b = Math.max.apply(null, xs), curve = [];
  for (let i = 0; i <= 100; i++) { const x = a + (b - a) * i / 100; curve.push([x, model(x, r.p)]); }
  return { a: r.p[0], k: r.p[1], se: r.se, r2: r2of(p.map(q => q.y), r.sse), n: p.length, curve };
}
function fitPower(pts) {
  const p = pts.filter(q => q.y > 0 && q.x > 0); if (p.length < 3) return null;
  const lin = fitLinear(p.map(q => ({ x: Math.log(q.x), y: Math.log(q.y) }))); if (!lin) return null;
  const model = (x, q) => q[0] * Math.pow(x, q[1]);
  const r = lsq(model, p.map(q => q.x), p.map(q => q.y), [Math.exp(lin.intercept), lin.slope], [0, 1]); if (!r) return null;
  const xs = p.map(q => q.x), a = Math.min.apply(null, xs), b = Math.max.apply(null, xs), curve = [];
  for (let i = 0; i <= 100; i++) { const x = a + (b - a) * i / 100; curve.push([x, model(x, r.p)]); }
  return { a: r.p[0], b: r.p[1], se: r.se, r2: r2of(p.map(q => q.y), r.sse), n: p.length, curve };
}

// ---------- Lettura della tabella incollata ----------
function splitLine(l) { if (l.indexOf("\t") >= 0) return l.split("\t"); if (l.indexOf(";") >= 0) return l.split(";"); return l.trim().split(/\s+/); }
function num(c) {
  if (c == null) return NaN; c = String(c).trim().replace(",", ".");
  return /^[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?$/.test(c) ? parseFloat(c) : NaN;
}
function parseSeries(text, kind) {
  const series = []; let cur = null;
  for (const raw of String(text).replace(/\r/g, "").split("\n")) {
    const line = raw.trim(); if (!line) continue;
    if (line[0] === "#") { cur = { name: line.slice(1).trim() || ("Serie " + (series.length + 1)), rows: [] }; series.push(cur); continue; }
    if (!cur) { cur = { name: "", rows: [] }; series.push(cur); }
    const cells = splitLine(line).map(c => c.trim());
    if (kind === "bars") {
      const ys = cells.slice(1).map(num).filter(isFinite);
      if (cells[0] && ys.length) cur.rows.push({ label: cells[0], ys });
    } else {
      const x = num(cells[0]); if (!isFinite(x)) continue;
      const ys = cells.slice(1).map(num).filter(isFinite);
      if (ys.length) cur.rows.push({ x, ys });
    }
  }
  return series.filter(s => s.rows.length);
}

// ---------- Analisi: ritorna grafico, riassunto e tabella ----------
const TEXT_KINDS = { dr: "Dose-risposta (IC50 / EC50)", xy: "Grafico x-y (con fit)", bars: "Barre: gruppi, media ± DS e test", table: "Tabella libera con grafico" };
const DS_KINDS = Object.assign({}, TEXT_KINDS);
const DS_EXAMPLES = {
  dr: "# Composto A\n0.001\t98\t101\t97\n0.01\t95\t93\t96\n0.1\t80\t84\t78\n1\t48\t52\t50\n10\t15\t18\t12\n100\t4\t6\t3\n# Composto B\n0.001\t100\t99\t102\n0.01\t99\t97\t100\n0.1\t92\t90\t94\n1\t75\t72\t78\n10\t40\t38\t45\n100\t12\t10\t14",
  xy: "0\t0.1\t0.2\t0.1\n10\t0.9\t1.0\t0.8\n20\t1.8\t1.7\t1.9\n30\t2.6\t2.7\t2.5\n40\t3.6\t3.5\t3.7\n50\t4.4\t4.5\t4.3",
  bars: "Controllo\t100\t96\t104\t99\nTrattato 1\t72\t68\t75\t70\nTrattato 2\t45\t50\t41\t47",
  table: "Prova\tLearning rate\tEpoche\tAccuratezza\nrun1\t0.01\t20\t0.81\nrun2\t0.001\t20\t0.86\nrun3\t0.001\t50\t0.89\nrun4\t0.0001\t50\t0.84"
};
function analyzeTable(spec) {
  const o = spec.opts || {}, warns = [];
  const rows = String(spec.text).replace(/\r/g, "").split("\n").filter(l => l.trim()).map(l => splitLine(l).map(c => c.trim()));
  const chart = { kind: "bars", title: spec.title || "", xlabel: spec.xlabel || "", ylabel: spec.ylabel || "", series: [], bars: [] };
  if (rows.length < 2) return { chart, summary: "", table: [], warns: ["Scrivi la riga di intestazione e almeno una riga di dati."] };
  const head = rows[0], body = rows.slice(1).map(r => head.map((_, i) => r[i] || ""));
  const table = [head].concat(body);
  const ci = Math.min(Math.max(parseInt(o.col, 10) || (head.length - 1), 1), head.length - 1);
  const vals = body.map(r => num(r[ci])), ok = vals.filter(isFinite);
  let summary = "";
  if (head.length < 2) { warns.push("Servono almeno due colonne."); return { chart, summary, table, warns }; }
  if (ok.length) summary = "Colonna «" + head[ci] + "»: n = " + ok.length + ", media = " + fmt(mean(ok), 4) + (ok.length > 1 ? ", DS = " + fmt(sdev(ok), 3) : "") + ", min = " + fmt(Math.min.apply(null, ok), 4) + ", max = " + fmt(Math.max.apply(null, ok), 4) + ".";
  else warns.push("La colonna scelta per il grafico non contiene numeri.");
  const xs = body.map(r => num(r[0]));
  if (ok.length && xs.every(isFinite) && body.length >= 2) {
    const sub = analyze({ kind: "xy", title: spec.title, unit: spec.unit, xlabel: spec.xlabel || head[0], ylabel: spec.ylabel || head[ci], opts: o,
      text: body.map((r, i) => isFinite(vals[i]) ? xs[i] + "\t" + vals[i] : "").filter(Boolean).join("\n") });
    return { chart: sub.chart, summary: [summary, sub.summary].filter(Boolean).join("\n"), table, warns: warns.concat(sub.warns) };
  }
  chart.bars = body.map((r, i) => isFinite(vals[i]) ? { label: r[0] || ("riga " + (i + 1)), ys: [vals[i]], mean: vals[i], sd: NaN, n: 1 } : null).filter(Boolean);
  chart.xlabel = spec.xlabel || ""; chart.ylabel = spec.ylabel || head[ci];
  return { chart, summary, table, warns };
}
function analyze(spec) {
  if (spec.kind === "table") return analyzeTable(spec);
  const kind = spec.kind, o = spec.opts || {}, unit = spec.unit || "";
  const raw = parseSeries(spec.text, kind), lines = [], warns = [];
  const chart = { kind, title: spec.title || "", xlabel: spec.xlabel || "", ylabel: spec.ylabel || "", logx: kind === "dr" || !!o.logx, logy: kind === "xy" && !!o.logy, series: [], bars: [] };
  let table = [];
  if (!raw.length) return { chart, summary: "", table, warns: ["Inserisci i dati nella tabella."] };
  if (kind === "bars") {
    const rows = [].concat(...raw.map(s => s.rows));
    chart.bars = rows.map(r => ({ label: r.label, ys: r.ys, mean: mean(r.ys), sd: sdev(r.ys), n: r.ys.length }));
    table = [["Gruppo", "Media", "DS", "SEM", "n"]].concat(chart.bars.map(b => [b.label, fmt(b.mean, 4), fmt(b.sd, 3), fmt(b.sd / Math.sqrt(b.n), 3), String(b.n)]));
    const groups = rows.map(r => r.ys);
    if (groups.length === 2) {
      const w = welch(groups[0], groups[1]);
      if (w) { lines.push("Test t di Welch (" + rows[0].label + " vs " + rows[1].label + "): t = " + fmt(w.t, 3) + ", gdl = " + fmt(w.df, 3) + ", " + fmtP(w.p) + " (" + pStars(w.p) + ")."); chart.note = fmtP(w.p) + " (" + pStars(w.p) + ", Welch)"; }
      else warns.push("Per il test servono almeno 2 valori per gruppo.");
    } else if (groups.length > 2) {
      const a = anova1(groups);
      if (a) { lines.push("ANOVA a una via: F(" + a.d1 + ", " + a.d2 + ") = " + fmt(a.F, 3) + ", " + fmtP(a.p) + " (" + pStars(a.p) + ")."); chart.note = "ANOVA " + fmtP(a.p) + " (" + pStars(a.p) + ")"; }
      else warns.push("Per l'ANOVA servono almeno 2 valori per gruppo.");
    }
    if (groups.some(g => g.length < 3)) warns.push("Alcuni gruppi hanno meno di 3 repliche: le statistiche sono poco affidabili.");
    return { chart, summary: lines.join("\n"), table, warns };
  }
  const lab = n => (o.label && o.label !== "auto") ? o.label : (n ? "IC50" : "EC50");
  raw.forEach((s, si) => {
    const name = s.name || spec.title || "Dati";
    const color = CHART_COLORS[si % CHART_COLORS.length], pts = [], flat = [];
    s.rows.forEach(r => {
      if (kind === "dr" && r.x <= 0) { warns.push("Concentrazione ≤ 0 (" + r.x + ") non inclusa nel grafico e nel fit."); return; }
      if (kind === "xy" && o.logx && r.x <= 0) { warns.push("Valori di x ≤ 0 non inclusi (asse logaritmico)."); return; }
      if (kind === "xy" && o.logy && r.ys.some(v => v <= 0)) { warns.push("Valori di y ≤ 0 non inclusi (asse y logaritmico)."); r = { x: r.x, ys: r.ys.filter(v => v > 0) }; if (!r.ys.length) return; }
      pts.push({ x: r.x, ys: r.ys, mean: mean(r.ys), sd: sdev(r.ys), n: r.ys.length });
      r.ys.forEach(y => flat.push({ x: r.x, y }));
    });
    const ser = { name, color, pts, curve: null };
    if (kind === "dr") {
      const f = fit4PL(flat, o.fixTB ? [0, 100] : null);
      if (!f) { warns.push(name + ": servono almeno 5 punti su 4 concentrazioni diverse per il fit (3 con estremi fissi)."); }
      else {
        ser.curve = f.curve; ser.fit = f;
        const L = lab(f.dec), u = unit ? " " + unit : "";
        let s1 = name + ": " + L + " = " + fmt(f.ec50, 3) + u;
        if (f.ci) s1 += " (IC 95%: " + fmt(f.ci[0], 3) + " – " + fmt(f.ci[1], 3) + ")"; else warns.push(name + ": intervallo di confidenza non calcolabile (pochi punti).");
        s1 += "; pendenza (Hill) = " + fmt(f.hill, 3) + "; top = " + fmt(f.top, 3) + "; bottom = " + fmt(f.bottom, 3) + "; R² = " + fmt(f.r2, 4) + "; n = " + f.n + " (gdl " + f.df + ").";
        lines.push(s1);
        ser.legend = name + "  " + L + " " + fmt(f.ec50, 3) + u;
        if (f.r2 < 0.9) warns.push(name + ": R² basso (" + fmt(f.r2, 3) + "): controlla i dati o prova gli estremi fissi.");
        if (f.ec50 < Math.min.apply(null, flat.map(q => q.x)) || f.ec50 > Math.max.apply(null, flat.map(q => q.x))) warns.push(name + ": " + L + " fuori dall'intervallo di concentrazioni misurato, il valore è un'estrapolazione.");
      }
    } else if (o.fit === "lineare") {
      const f = fitLinear(flat);
      if (f) { ser.curve = f.curve; lines.push(name + ": y = " + fmt(f.slope, 4) + " · x " + (f.intercept < 0 ? "− " : "+ ") + fmt(Math.abs(f.intercept), 4) + "; pendenza ± ES = " + fmt(f.slope, 4) + " ± " + fmt(f.se_slope, 2) + "; R² = " + fmt(f.r2, 4) + "; n = " + f.n + "."); ser.legend = name + "  R² " + fmt(f.r2, 3); }
      else warns.push(name + ": servono almeno 3 punti per la retta.");
    } else if (o.fit === "poly2") {
      const f = fitPoly2(flat);
      if (f) { ser.curve = f.curve; lines.push(name + ": y = " + fmt(f.c[2], 4) + " · x² " + (f.c[1] < 0 ? "− " : "+ ") + fmt(Math.abs(f.c[1]), 4) + " · x " + (f.c[0] < 0 ? "− " : "+ ") + fmt(Math.abs(f.c[0]), 4) + "; R² = " + fmt(f.r2, 4) + "; n = " + f.n + "."); ser.legend = name + "  R² " + fmt(f.r2, 3); }
      else warns.push(name + ": servono almeno 4 punti per il polinomio di 2° grado.");
    } else if (o.fit === "exp") {
      const f = fitExp(flat);
      if (f) {
        ser.curve = f.curve;
        const t2 = f.k > 0 ? "tempo di raddoppio = " + fmt(Math.LN2 / f.k, 3) : "emivita = " + fmt(Math.LN2 / Math.abs(f.k), 3);
        lines.push(name + ": y = " + fmt(f.a, 4) + " · exp(" + fmt(f.k, 4) + " · x); k = " + fmt(f.k, 4) + " ± " + fmt(f.se[1], 2) + "; " + t2 + (unit ? " " + unit : "") + "; R² = " + fmt(f.r2, 4) + "; n = " + f.n + ".");
        ser.legend = name + "  k " + fmt(f.k, 3);
      } else warns.push(name + ": servono almeno 3 punti con y > 0 per l'esponenziale.");
    } else if (o.fit === "power") {
      const f = fitPower(flat);
      if (f) { ser.curve = f.curve; lines.push(name + ": y = " + fmt(f.a, 4) + " · x^" + fmt(f.b, 4) + "; esponente = " + fmt(f.b, 4) + " ± " + fmt(f.se[1], 2) + "; R² = " + fmt(f.r2, 4) + "; n = " + f.n + "."); ser.legend = name + "  esp. " + fmt(f.b, 3); }
      else warns.push(name + ": servono almeno 3 punti con x > 0 e y > 0 per la legge di potenza.");
    } else if (o.fit === "mm") {
      const f = fitMM(flat);
      if (f) { ser.curve = f.curve; lines.push(name + ": Vmax = " + fmt(f.vmax, 3) + " ± " + fmt(f.se[0], 2) + "; Km = " + fmt(f.km, 3) + " ± " + fmt(f.se[1], 2) + (unit ? " " + unit : "") + "; R² = " + fmt(f.r2, 4) + "; n = " + f.n + "."); ser.legend = name + "  Km " + fmt(f.km, 3); }
      else warns.push(name + ": servono almeno 4 punti su 3 valori di x diversi per Michaelis-Menten.");
    }
    if (pts.some(q => q.n < 2)) warns.push(name + ": alcuni punti hanno una sola replica (niente barre di errore).");
    chart.series.push(ser);
  });
  // tabella: x e, per ogni serie, media ± DS (n)
  const xs = Array.from(new Set([].concat(...chart.series.map(s => s.pts.map(q => q.x))))).sort((a, b) => a - b);
  table = [[(spec.xlabel || "x") + (unit && kind === "dr" ? " (" + unit + ")" : "")].concat(chart.series.map(s => (chart.series.length > 1 ? s.name + ": " : "") + "media ± DS (n)"))];
  xs.forEach(x => table.push([fmt(x, 4)].concat(chart.series.map(s => { const q = s.pts.find(p => p.x === x); return q ? fmt(q.mean, 4) + (isFinite(q.sd) ? " ± " + fmt(q.sd, 2) : "") + " (" + q.n + ")" : "–"; }))));
  return { chart, summary: lines.join("\n"), table, warns: Array.from(new Set(warns)) };
}

// ---------- Disegno del grafico (SVG) ----------
const CHART_COLORS = ["#2563EB", "#DC2626", "#059669", "#D97706", "#7C3AED", "#DB2777", "#0891B2", "#65A30D"];
const xesc = t => String(t).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
function niceTicks(lo, hi, n) {
  n = n || 6; if (!(hi > lo)) { lo -= 1; hi += 1; }
  const raw = (hi - lo) / n, mag = Math.pow(10, Math.floor(Math.log10(raw))), f = raw / mag;
  const step = (f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10) * mag, s = Math.floor(lo / step + 1e-9) * step, e = Math.ceil(hi / step - 1e-9) * step, t = [];
  for (let v = s; v <= e + step * 1e-6; v += step) t.push(parseFloat(v.toPrecision(12)));
  return t;
}
function chartSVG(c) {
  if (c.kind === "tlc") return tlcSVG(c);
  const W = 680, H = 440, many = c.kind !== "bars" && c.series.length > 1;
  const L = 74, R = many ? 20 : 24, T = c.title ? 44 : 22, B = 64, pw = W - L - R, ph = H - T - B;
  let xmin, xmax, ymin = Infinity, ymax = -Infinity, cats = [];
  const ylog = !!c.logy && c.kind !== "bars";
  const upd = v => { if (isFinite(v) && (!ylog || v > 0)) { ymin = Math.min(ymin, v); ymax = Math.max(ymax, v); } };
  if (c.kind === "bars") {
    cats = c.bars; c.bars.forEach(b => { upd(b.mean + (isFinite(b.sd) ? b.sd : 0)); upd(b.mean - (isFinite(b.sd) ? b.sd : 0)); b.ys.forEach(upd); });
    ymin = Math.min(0, ymin);
  } else {
    xmin = Infinity; xmax = -Infinity;
    c.series.forEach(s => {
      s.pts.forEach(q => { xmin = Math.min(xmin, q.x); xmax = Math.max(xmax, q.x); q.ys.forEach(upd); upd(q.mean - (isFinite(q.sd) ? q.sd : 0)); upd(q.mean + (isFinite(q.sd) ? q.sd : 0)); });
      if (s.curve) s.curve.forEach(pt => { xmin = Math.min(xmin, pt[0]); xmax = Math.max(xmax, pt[0]); upd(pt[1]); });
    });
    if (!isFinite(xmin)) return '<svg xmlns="http://www.w3.org/2000/svg" width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '"><rect width="100%" height="100%" fill="#fff"/></svg>';
  }
  if (!isFinite(ymin)) { ymin = 0; ymax = 1; }
  let yt, y0, y1, sy;
  if (ylog) {
    const a = Math.floor(Math.log10(ymin) - 1e-9), b0 = Math.ceil(Math.log10(ymax) + 1e-9), b = b0 === a ? b0 + 1 : b0;
    yt = []; for (let e = a; e <= b; e++) yt.push(Math.pow(10, e));
    y0 = Math.pow(10, a); y1 = Math.pow(10, b);
    sy = v => T + ph - (Math.log10(Math.max(v, y0)) - a) / (b - a) * ph;
  } else {
    yt = niceTicks(ymin - (c.kind === "bars" ? 0 : (ymax - ymin) * 0.04), ymax + (ymax - ymin) * 0.06, 6); y0 = yt[0]; y1 = yt[yt.length - 1];
    sy = v => T + ph - (v - y0) / (y1 - y0) * ph;
  }
  let sx, xticks = [], out = [];
  if (c.kind === "bars") { sx = i => L + pw * (i + 0.5) / cats.length; }
  else if (c.logx) {
    const a = Math.floor(Math.log10(xmin) - 1e-9), b = Math.ceil(Math.log10(xmax) + 1e-9), bb = b === a ? b + 1 : b;
    sx = v => L + (Math.log10(v) - a) / (bb - a) * pw;
    for (let e = a; e <= bb; e++) xticks.push([e, "10"]);
  } else {
    const xt = niceTicks(xmin, xmax, 6), a = xt[0], b = xt[xt.length - 1];
    sx = v => L + (v - a) / (b - a) * pw; xt.forEach(v => xticks.push([v, null]));
  }
  out.push('<svg xmlns="http://www.w3.org/2000/svg" width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '" font-family="Arial, Helvetica, sans-serif">');
  out.push('<rect width="100%" height="100%" fill="#ffffff"/>');
  if (c.title) out.push('<text x="' + W / 2 + '" y="26" text-anchor="middle" font-size="16" font-weight="bold" fill="#111827">' + xesc(c.title) + "</text>");
  yt.forEach(v => {
    out.push('<line x1="' + L + '" x2="' + (L + pw) + '" y1="' + sy(v) + '" y2="' + sy(v) + '" stroke="#E5E7EB" stroke-width="1"/>');
    out.push(ylog ? '<text x="' + (L - 8) + '" y="' + (sy(v) + 4) + '" text-anchor="end" font-size="12" fill="#374151">10<tspan dy="-5" font-size="9">' + Math.round(Math.log10(v)) + "</tspan></text>"
      : '<text x="' + (L - 8) + '" y="' + (sy(v) + 4) + '" text-anchor="end" font-size="12" fill="#374151">' + fmt(v, 4) + "</text>");
  });
  if (c.kind !== "bars") xticks.forEach(([v, tag]) => {
    const x = tag ? sx(Math.pow(10, v)) : sx(v);
    out.push('<line x1="' + x + '" x2="' + x + '" y1="' + (T + ph) + '" y2="' + (T + ph + 5) + '" stroke="#374151"/>');
    out.push(tag ? '<text x="' + x + '" y="' + (T + ph + 20) + '" text-anchor="middle" font-size="12" fill="#374151">10<tspan dy="-5" font-size="9">' + v + "</tspan></text>"
      : '<text x="' + x + '" y="' + (T + ph + 20) + '" text-anchor="middle" font-size="12" fill="#374151">' + fmt(v, 4) + "</text>");
  });
  out.push('<line x1="' + L + '" x2="' + L + '" y1="' + T + '" y2="' + (T + ph) + '" stroke="#374151" stroke-width="1.4"/>');
  out.push('<line x1="' + L + '" x2="' + (L + pw) + '" y1="' + (T + ph) + '" y2="' + (T + ph) + '" stroke="#374151" stroke-width="1.4"/>');
  if (c.kind === "bars") {
    const bw = Math.min(90, pw / cats.length * 0.6);
    cats.forEach((b, i) => {
      const x = sx(i), col = CHART_COLORS[i % CHART_COLORS.length], top = sy(Math.max(b.mean, 0)), base = sy(0);
      out.push('<rect x="' + (x - bw / 2) + '" y="' + Math.min(top, base) + '" width="' + bw + '" height="' + Math.abs(base - top) + '" fill="' + col + '" fill-opacity="0.75" stroke="' + col + '"/>');
      if (isFinite(b.sd)) {
        const a = sy(b.mean - b.sd), z = sy(b.mean + b.sd);
        out.push('<path d="M' + x + " " + a + "V" + z + "M" + (x - 8) + " " + a + "H" + (x + 8) + "M" + (x - 8) + " " + z + "H" + (x + 8) + '" stroke="#111827" stroke-width="1.6" fill="none"/>');
      }
      b.ys.forEach((v, j) => { const jx = x + (b.ys.length > 1 ? (j / (b.ys.length - 1) - 0.5) * bw * 0.5 : 0); out.push('<circle cx="' + jx + '" cy="' + sy(v) + '" r="3.2" fill="#fff" stroke="#111827" stroke-width="1"/>'); });
      out.push('<text x="' + x + '" y="' + (T + ph + 20) + '" text-anchor="middle" font-size="12" fill="#374151">' + xesc(b.label.length > 18 ? b.label.slice(0, 17) + "…" : b.label) + "</text>");
    });
    if (c.note) out.push('<text x="' + (L + pw) + '" y="' + (T + 14) + '" text-anchor="end" font-size="12" fill="#374151">' + xesc(c.note) + "</text>");
  } else {
    c.series.forEach(s => {
      if (s.curve) out.push('<polyline fill="none" stroke="' + s.color + '" stroke-width="2.2" points="' + s.curve.filter(p => (!c.logx || p[0] > 0) && (!ylog || p[1] > 0)).map(p => sx(p[0]).toFixed(1) + "," + sy(p[1]).toFixed(1)).join(" ") + '"/>');
      s.pts.forEach(q => {
        const x = sx(q.x);
        if (ylog && !(q.mean > 0)) return;
        if (isFinite(q.sd) && q.n > 1) { const a = sy(q.mean - q.sd), z = sy(q.mean + q.sd); out.push('<path d="M' + x + " " + a + "V" + z + "M" + (x - 4) + " " + a + "H" + (x + 4) + "M" + (x - 4) + " " + z + "H" + (x + 4) + '" stroke="' + s.color + '" stroke-width="1.4" fill="none"/>'); }
        out.push('<circle cx="' + x + '" cy="' + sy(q.mean) + '" r="4.6" fill="' + s.color + '" stroke="#fff" stroke-width="1"/>');
      });
    });
    const leg = c.series.map(s => s.legend || s.name).filter(Boolean);
    if (leg.length && (many || c.series.some(s => s.legend))) {
      const lw = Math.min(330, Math.max.apply(null, leg.map(t => t.length)) * 6.6 + 34), lx = L + pw - lw - 6, ly = T + 8;
      out.push('<rect x="' + lx + '" y="' + ly + '" width="' + lw + '" height="' + (leg.length * 18 + 8) + '" fill="#fff" fill-opacity="0.9" stroke="#D1D5DB"/>');
      c.series.forEach((s, i) => {
        const yy = ly + 8 + i * 18 + 8;
        out.push('<line x1="' + (lx + 8) + '" x2="' + (lx + 24) + '" y1="' + yy + '" y2="' + yy + '" stroke="' + s.color + '" stroke-width="2.4"/><circle cx="' + (lx + 16) + '" cy="' + yy + '" r="3.6" fill="' + s.color + '"/>');
        out.push('<text x="' + (lx + 30) + '" y="' + (yy + 4) + '" font-size="12" fill="#111827">' + xesc(s.legend || s.name) + "</text>");
      });
    }
  }
  if (c.xlabel) out.push('<text x="' + (L + pw / 2) + '" y="' + (H - 14) + '" text-anchor="middle" font-size="13" fill="#111827">' + xesc(c.xlabel) + "</text>");
  if (c.ylabel) out.push('<text transform="translate(18 ' + (T + ph / 2) + ') rotate(-90)" text-anchor="middle" font-size="13" fill="#111827">' + xesc(c.ylabel) + "</text>");
  out.push("</svg>");
  return out.join("");
}

// ---------- Finestra "Dati e grafici" ----------
function defaultKind() {
  const s = SECTORS_SEL || [];
  if (!s.length || s.indexOf("farmaco") >= 0) return "dr";
  if (s.indexOf("biologia") >= 0) return "bars";
  return "xy";
}
function openAny(d) { if (STRUCT_KINDS[d.kind]) openStructured(d, d.kind); else openDataset(d); }
function openDataset(ds, preset) {
  if (curId == null) return;
  const tool = preset && preset.tool ? TOOLS[preset.tool] : null;
  const pl = ds ? ds.payload : {};
  const kindSel = h("select", null, Object.keys(TEXT_KINDS).map(k => h("option", { value: k }, TEXT_KINDS[k])));
  kindSel.value = (ds && ds.kind) || (tool && tool.text) || defaultKind();
  const title = h("input", { type: "text", placeholder: "Titolo (es. Inibizione di NLRP3 – composti A e B)", maxlength: "120" }); title.value = ds ? ds.title : (tool ? tx(tool.label) : "");
  const unitSel = h("select", null, ["", "M", "mM", "µM", "nM", "pM", "µg/mL", "mg/mL", "mg/kg", "s", "min", "h", "°C", "V", "mV", "nm", "mm"].map(u => h("option", { value: u }, u || "(unità)")));
  unitSel.value = pl.unit != null ? pl.unit : (tool && tool.unit ? tool.unit : "µM");
  const xl = h("input", { type: "text", placeholder: "Etichetta asse x" }), yl = h("input", { type: "text", placeholder: "Etichetta asse y" });
  xl.value = pl.xlabel || (tool && tx(tool.xl)) || ""; yl.value = pl.ylabel || (tool && tx(tool.yl)) || "";
  const o0 = pl.opts || (tool && tool.opts) || {};
  const fixTB = h("input", { type: "checkbox" }); fixTB.checked = !!o0.fixTB;
  const logx = h("input", { type: "checkbox" }); logx.checked = !!o0.logx;
  const logy = h("input", { type: "checkbox" }); logy.checked = !!o0.logy;
  const labSel = h("select", null, [["auto", "IC50/EC50 automatico"], ["IC50", "IC50"], ["EC50", "EC50"]].map(a => h("option", { value: a[0] }, a[1])));
  labSel.value = o0.label || "auto";
  const fitSel = h("select", null, [["none", "nessun fit"], ["lineare", "retta (regressione lineare)"], ["poly2", "polinomio di 2° grado"], ["exp", "esponenziale (k, raddoppio / emivita)"], ["power", "legge di potenza"], ["mm", "Michaelis-Menten (Vmax, Km)"]].map(a => h("option", { value: a[0] }, a[1])));
  fitSel.value = o0.fit || "none";
  const colSel = h("select", null);
  const ta = h("textarea", { class: "dstext", spellcheck: "false", placeholder: "Incolla qui da Excel…" });
  ta.value = pl.text || "";
  const hint = h("div", { class: "hint" }), preview = h("div", { class: "dsprev" }), summ = h("div", { class: "dssum" }), warnBox = h("div", { class: "warn", style: "font-size:13px" });
  const optDr = h("div", { class: "dsopt" }, h("label", null, fixTB, " estremi fissi (top 100, bottom 0)"), labSel);
  const optXy = h("div", { class: "dsopt" }, h("label", null, logx, " x logaritmico"), h("label", null, logy, " y logaritmico"), fitSel);
  const optTb = h("div", { class: "dsopt" }, h("span", { class: "muted" }, "Colonna da rappresentare:"), colSel);
  let timer = null, last = null, lastHead = "";
  const fillCols = () => {
    const first = ta.value.replace(/\r/g, "").split("\n").find(l => l.trim()) || "";
    if (first === lastHead) return; lastHead = first;
    const cur = colSel.value, head = first ? splitLine(first).map(c => c.trim()) : [];
    colSel.innerHTML = "";
    head.forEach((c, i) => { if (i > 0) colSel.append(h("option", { value: String(i) }, c || ("colonna " + (i + 1)))); });
    colSel.value = (o0.col && !cur) ? String(o0.col) : (cur || String(Math.max(head.length - 1, 1)));
    if (!colSel.value && colSel.options.length) colSel.selectedIndex = colSel.options.length - 1;
  };
  const spec = () => {
    const k = kindSel.value;
    return { kind: k, title: title.value.trim(), unit: k === "bars" || k === "table" && !fitSel.value ? "" : unitSel.value,
      xlabel: xl.value.trim() || (k === "dr" ? "Concentrazione" + (unitSel.value ? " (" + unitSel.value + ")" : "") : ""),
      ylabel: yl.value.trim() || (k === "dr" ? "Risposta (%)" : ""), text: ta.value,
      opts: { fixTB: fixTB.checked, logx: logx.checked, logy: logy.checked, label: labSel.value, fit: (k === "xy" || k === "table") ? fitSel.value : "none", col: colSel.value } };
  };
  const refresh = () => {
    const k = kindSel.value;
    hint.textContent = k === "bars"
      ? "Una riga per gruppo: nome, poi i valori delle repliche (separati da tab, «;» o spazio). Con 2 gruppi fa il test t di Welch, con 3 o più l'ANOVA."
      : k === "dr" ? "Una riga per concentrazione: concentrazione, poi le repliche della risposta. Più composti: separali con una riga «# Nome». Il fit è a 4 parametri."
        : k === "table" ? "La prima riga è l'intestazione, poi una riga per prova. Se la prima colonna è numerica fa un grafico x-y (con fit a scelta), altrimenti un grafico a barre."
          : "Una riga per punto: x, poi le repliche di y. Più serie: separale con una riga «# Nome».";
    optDr.style.display = k === "dr" ? "" : "none"; optXy.style.display = (k === "xy" || k === "table") ? "" : "none"; optTb.style.display = k === "table" ? "" : "none";
    unitSel.style.display = (k === "bars") ? "none" : "";
    if (k === "table") fillCols();
    try {
      last = trRes(analyze(spec()));
      preview.innerHTML = chartSVG(last.chart);
      summ.textContent = last.summary;
      warnBox.textContent = last.warns.length ? "⚠️ " + last.warns.join(" · ") : "";
    } catch (e) { preview.textContent = "Errore nel calcolo: " + e.message; }
  };
  const sched = () => { clearTimeout(timer); timer = setTimeout(refresh, 250); };
  [kindSel, unitSel, fixTB, logx, logy, labSel, fitSel, colSel].forEach(el => el.addEventListener("change", refresh));
  [title, xl, yl, ta].forEach(el => el.addEventListener("input", sched));
  const close = () => bg.remove();
  const persist = async () => {
    if (!ta.value.trim()) { alert("Inserisci prima i dati."); return null; }
    const sp = spec(), a = trRes(analyze(sp));
    const pl2 = { kind: sp.kind, title: sp.title, text: sp.text, unit: sp.unit, xlabel: xl.value.trim(), ylabel: yl.value.trim(), opts: sp.opts, summary: a.summary, table: a.table };
    const r = await api("ds_save", { id: ds ? ds.id : null, exp: curId, title: title.value.trim() || DS_KINDS[kindSel.value], kind: kindSel.value, payload: pl2 });
    if (ds) ds.id = r.id; else ds = { id: r.id };
    return r.id;
  };
  const save = h("button", { class: "btn green", onclick: async () => { try { if (await persist() == null) return; close(); await refreshDs(); status("✅ Dati salvati", 2500); } catch (e) { fail(e); } } }, "💾 Salva i dati");
  const attach = h("button", { class: "btn violet", onclick: async () => {
    try {
      if (await persist() == null) return;
      status("🖼️ Creo l'immagine del grafico…");
      const png = await svgToPng(chartSVG(trRes(analyze(spec())).chart));
      const pad = n => String(n).padStart(2, "0"), dt = new Date();
      const stamp = dt.getFullYear() + pad(dt.getMonth() + 1) + pad(dt.getDate()) + "-" + pad(dt.getHours()) + pad(dt.getMinutes()) + pad(dt.getSeconds());
      const nm = (title.value.trim().replace(/[^\w.\- ]+/g, "").replace(/\s+/g, "_").slice(0, 50) || "grafico");
      close();
      await uploadFiles([new File([png], "grafico-" + (nm === "grafico" ? "" : nm + "-") + stamp + ".png", { type: "image/png" })]);
      await refreshDs();
    } catch (e) { fail(e); }
  } }, "🖼️ Salva e allega il grafico");
  const example = h("button", { class: "btn grey small", onclick: () => { ta.value = txExample(DS_EXAMPLES[kindSel.value] || ""); if (!title.value) title.value = tx("Esempio"); lastHead = "\u0000"; refresh(); } }, "Esempio");
  const bg = modal([
    h("div", { class: "h2", style: "margin:0" }, "📈 Dati e grafici"),
    h("div", { class: "dsgrid" },
      h("div", { class: "dsleft" }, title, h("div", { class: "dsopt" }, kindSel, unitSel), hint,
        h("div", { class: "keyrow" }, h("span", { class: "muted" }, "Tabella dei dati (puoi incollare da Excel)"), example), ta, optDr, optXy, optTb,
        h("div", { class: "dsopt" }, xl, yl)),
      h("div", { class: "dsright" }, preview, warnBox, summ)),
    h("div", { class: "btns" }, save, attach, h("button", { class: "btn grey", onclick: close }, "Chiudi"))
  ]);
  bg.querySelector(".modal").classList.add("wide");
  refresh();
}

// ---------- Strumenti per settore ----------
// preset = tipo di tabella di testo con le opzioni gia' pronte; kind = finestra strutturata
const TOOLS = {
  reag:      { label: "Reagenti e rese", icon: "⚗️", sectors: ["chimica"], kind: "reag" },
  tlc:       { label: "Lastra TLC (Rf)", icon: "🧫", sectors: ["chimica"], kind: "tlc" },
  char:      { label: "Caratterizzazione", icon: "🔬", sectors: ["chimica"], kind: "char" },
  dr:        { label: "Dose-risposta (IC50)", icon: "📈", sectors: ["farmaco"], text: "dr" },
  mm:        { label: "Cinetica enzimatica (Km, Vmax)", icon: "🧪", sectors: ["farmaco"], text: "xy", opts: { fit: "mm" }, unit: "µM" },
  assay:     { label: "Scheda del saggio", icon: "🧫", sectors: ["farmaco"], kind: "assay" },
  plate:     { label: "Piastra a 96 pozzetti", icon: "🔳", sectors: ["biologia"], kind: "plate" },
  qpcr:      { label: "qPCR (ΔΔCt)", icon: "🧬", sectors: ["biologia"], kind: "qpcr" },
  samples:   { label: "Campioni e reagenti", icon: "🧫", sectors: ["biologia"], kind: "samples" },
  cfu:       { label: "Conte CFU", icon: "🦠", sectors: ["micro"], kind: "cfu" },
  mic:       { label: "MIC", icon: "💊", sectors: ["micro"], kind: "mic" },
  growth:    { label: "Curva di crescita", icon: "📈", sectors: ["micro"], text: "xy", opts: { fit: "exp", logy: true }, unit: "h", xl: "Tempo (h)", yl: "OD600 / CFU" },
  strain:    { label: "Ceppo e condizioni", icon: "🧫", sectors: ["micro"], kind: "strain" },
  xy:        { label: "Misure x-y con fit", icon: "📉", sectors: ["materiali", "dati", "farmaco", "biologia", "micro", "chimica"], text: "xy" },
  table:     { label: "Tabella con grafico", icon: "📋", sectors: ["materiali", "dati"], text: "table" },
  bars:      { label: "Gruppi: media ± DS e test", icon: "📊", sectors: ["biologia", "farmaco", "micro", "materiali", "dati", "chimica"], text: "bars" },
  materials: { label: "Materiale e condizioni di misura", icon: "🔧", sectors: ["materiali"], kind: "materials" },
  env:       { label: "Ambiente e riproducibilità", icon: "💻", sectors: ["dati"], kind: "env" },
};
const SECTOR_TOOLS = {
  chimica: ["reag", "tlc", "char", "bars", "xy"],
  farmaco: ["dr", "mm", "assay", "bars"],
  biologia: ["plate", "qpcr", "samples", "bars"],
  micro: ["cfu", "mic", "growth", "strain"],
  materiali: ["xy", "table", "materials", "bars"],
  dati: ["table", "bars", "xy", "env"]
};
const CARD_TEMPLATES = {
  char: ["Aspetto", "Resa", "Punto di fusione", "Rf (eluente)", "1H NMR", "13C NMR", "MS (ESI / HRMS)", "HPLC (purezza, tR)", "IR", "[α]D"],
  assay: ["Bersaglio / enzima", "Composto (lotto)", "Substrato / ligando e concentrazione", "Tampone e pH", "Temperatura e tempo di incubazione", "Metodo di rivelazione", "Controlli (positivo, negativo, veicolo)", "Concentrazione di DMSO"],
  samples: ["Linea cellulare (passaggio)", "Terreno e siero", "Densità di semina", "Trattamento (concentrazione, tempo)", "Anticorpi primari (diluizione, lotto)", "Anticorpi secondari", "Kit / reagenti (lotto)", "Repliche biologiche / tecniche"],
  strain: ["Ceppo (codice)", "Terreno", "Temperatura e atmosfera", "Inoculo (CFU/mL o OD)", "Tempo di incubazione", "Composto / antibiotico (lotto)", "Standard di riferimento (CLSI, EUCAST)"],
  materials: ["Materiale e lotto", "Sintesi / processo (parametri)", "Strumento e modello", "Condizioni ambientali (T, umidità)", "Calibrazione", "Preparazione del campione", "Norma di riferimento"],
  env: ["Repository e commit", "Versione software e librerie", "Seed casuale", "Hardware", "Dataset (versione)", "Comando eseguito", "Tempo di calcolo"]
};
const STRUCT_KINDS = { reag: "Reagenti e rese", char: "Caratterizzazione", tlc: "Lastra TLC (Rf)", assay: "Scheda del saggio", plate: "Piastra a 96 pozzetti", qpcr: "qPCR (ΔΔCt)", samples: "Campioni e reagenti", cfu: "Conte CFU", mic: "MIC", strain: "Ceppo e condizioni", materials: "Materiale e condizioni di misura", env: "Ambiente e riproducibilità" };
Object.assign(DS_KINDS, STRUCT_KINDS);

function toolsForSectors() {
  const sel = (SECTORS_SEL && SECTORS_SEL.length) ? SECTORS_SEL : ["chimica"];
  const out = [];
  sel.forEach(s => (SECTOR_TOOLS[s] || []).forEach(k => { if (out.indexOf(k) < 0) out.push(k); }));
  return out;
}
function startTool(k) {
  const t = TOOLS[k];
  if (t.kind) openStructured(null, t.kind); else openDataset(null, { tool: k });
}
function renderQuick() {
  const box = $("dsquick"); if (!box) return;
  box.innerHTML = "";
  toolsForSectors().forEach(k => box.append(h("button", { class: "btn blue small", title: TOOLS[k].label, onclick: () => startTool(k) }, TOOLS[k].icon + " " + TOOLS[k].label)));
  box.append(h("button", { class: "btn grey small", onclick: openToolChooser }, "＋ Altri strumenti…"));
}
function openToolChooser() {
  const close = () => bg.remove(), parts = [];
  Object.keys(SECTOR_NAMES).forEach(s => {
    parts.push(h("div", { class: "h2", style: "margin:8px 0 2px" }, SECTOR_NAMES[s]));
    parts.push(h("div", { class: "dsopt" }, (SECTOR_TOOLS[s] || []).map(k => h("button", { class: "btn violet small", onclick: () => { close(); startTool(k); } }, TOOLS[k].icon + " " + TOOLS[k].label))));
  });
  const bg = modal([h("div", { class: "h2", style: "margin:0" }, "＋ Scegli lo strumento")].concat(parts, [h("div", { class: "btns" }, h("button", { class: "btn grey", onclick: close }, "Chiudi"))]));
}

// ---------- Editor a griglia ----------
function gridEditor(cols, rows, onChange) {
  const table = h("table", { class: "grid" }), tbody = h("tbody");
  table.append(h("thead", null, h("tr", null, cols.map(c => h("th", { style: c.w ? "min-width:" + c.w + "px" : "" }, c.label)).concat([h("th", null, "")]))), tbody);
  let data = rows.map(r => Object.assign({}, r));
  const cellEls = [];
  const readonlyCols = cols.filter(c => c.computed);
  const fire = () => onChange && onChange(data);
  function build() {
    tbody.innerHTML = ""; cellEls.length = 0;
    data.forEach((row, ri) => {
      const tr = h("tr"), els = {};
      cols.forEach((c, ci) => {
        let el;
        if (c.computed) { el = h("span", { class: "gcomp" }, ""); }
        else if (c.type === "select") {
          el = h("select", null, (c.opts || []).map(o => h("option", { value: o }, o || "–")));
          el.value = row[c.key] != null ? row[c.key] : (c.opts || [""])[0];
          row[c.key] = el.value;
          el.addEventListener("change", () => { row[c.key] = el.value; fire(); });
        } else {
          el = h("input", { type: "text", autocomplete: "off", placeholder: c.ph || "" });
          el.value = row[c.key] != null ? row[c.key] : "";
          el.addEventListener("input", () => { row[c.key] = el.value; fire(); });
          el.addEventListener("paste", ev => {
            const txt = (ev.clipboardData || window.clipboardData).getData("text");
            if (txt.indexOf("\t") < 0 && txt.indexOf("\n") < 0) return;
            ev.preventDefault();
            const lines = txt.replace(/\r/g, "").split("\n").filter((l, i, a) => l !== "" || i < a.length - 1);
            const editable = cols.filter(x => !x.computed && x.type !== "select");
            const start = editable.indexOf(c);
            lines.forEach((ln, li) => {
              const rr = ri + li; while (data.length <= rr) data.push({});
              ln.split("\t").forEach((v, k) => { const cc = editable[start + k]; if (cc) data[rr][cc.key] = v.trim(); });
            });
            build(); fire();
          });
        }
        els[c.key] = el; tr.append(h("td", null, el));
      });
      tr.append(h("td", null, h("button", { class: "gdel", title: "Elimina la riga", onclick: () => { data.splice(ri, 1); if (!data.length) data.push({}); build(); fire(); } }, "✕")));
      cellEls.push(els); tbody.append(tr);
    });
  }
  build();
  const add = h("button", { class: "btn grey small", onclick: () => { data.push({}); build(); fire(); } }, "＋ Aggiungi riga");
  return {
    el: h("div", { class: "gridwrap" }, table, add),
    rows: () => data,
    setComputed: (key, arr) => { cellEls.forEach((els, i) => { if (els[key]) els[key].textContent = arr[i] == null ? "" : arr[i]; }); }
  };
}
const nz = v => { const x = num(v); return isFinite(x) ? x : NaN; };

// ---------- Definizione dei tipi strutturati ----------
function cardKind(id) {
  return {
    hint: "Compila i campi che servono (puoi aggiungere altre righe). I campi vuoti non compaiono nel Word.",
    init: () => ({ rows: CARD_TEMPLATES[id].map(k => ({ k, v: "" })) }),
    build: (st, on) => {
      const g = gridEditor([{ key: "k", label: "Campo", w: 200 }, { key: "v", label: "Valore", w: 320 }], st.rows, rows => { st.rows = rows; on(); });
      return { el: g.el, sync: () => { st.rows = g.rows(); } };
    },
    analyze: st => {
      const rows = st.rows.filter(r => (r.v || "").trim());
      return { chart: null, summary: "", table: rows.length ? [["Campo", "Valore"]].concat(rows.map(r => [r.k || "", r.v])) : [], warns: rows.length ? [] : ["Compila almeno un campo."] };
    }
  };
}
const KIND_DEFS = {};
["char", "assay", "samples", "strain", "materials", "env"].forEach(k => { KIND_DEFS[k] = cardKind(k); });

// --- Reagenti e rese
KIND_DEFS.reag = {
  hint: "Per ogni riga indica PM e una tra massa, mmol oppure volume + densità. La resa si calcola sul reagente limitante (il primo reagente, o quello segnato «limitante»). Stechiometria 1:1 col prodotto.",
  init: () => ({ rows: [{ role: "Reagente" }, { role: "Reagente" }, { role: "Solvente" }, { role: "Prodotto" }] }),
  build: (st, on) => {
    const cols = [{ key: "role", label: "Ruolo", type: "select", opts: ["Reagente", "Catalizzatore / additivo", "Solvente", "Prodotto"] }, { key: "name", label: "Nome", w: 150 },
      { key: "mw", label: "PM", w: 60 }, { key: "mass", label: "Massa (mg)", w: 70 }, { key: "vol", label: "Vol. (mL)", w: 60 }, { key: "dens", label: "Dens.", w: 55 }, { key: "mmol", label: "mmol", w: 60 },
      { key: "lim", label: "Limitante", type: "select", opts: ["", "limitante"] }, { key: "c_mmol", label: "mmol", computed: true }, { key: "c_eq", label: "Equiv. / resa", computed: true }];
    const g = gridEditor(cols, st.rows, rows => { st.rows = rows; on(); });
    return { el: g.el, sync: () => { st.rows = g.rows(); }, after: () => { const a = reagCalc(st.rows); g.setComputed("c_mmol", a.rows.map(r => r.mmol == null ? "" : fmt(r.mmol, 4))); g.setComputed("c_eq", a.rows.map(r => r.txt)); } };
  },
  analyze: st => {
    const a = reagCalc(st.rows), warns = a.warns;
    const table = [["Ruolo", "Nome", "PM", "Massa (mg)", "Vol. (mL)", "mmol", "Equiv. / resa"]].concat(a.rows.filter(r => r.src.name || r.mmol != null || r.vol).map(r => [r.src.role || "", r.src.name || "", r.src.mw || "", r.src.mass || "", r.src.vol || "", r.mmol == null ? "" : fmt(r.mmol, 4), r.txt]));
    return { chart: null, summary: a.summary, table: table.length > 1 ? table : [], warns };
  }
};
function reagCalc(rows) {
  const warns = [], out = rows.map(src => {
    const mw = nz(src.mw), mass = nz(src.mass), vol = nz(src.vol), dens = nz(src.dens), mm = nz(src.mmol);
    let mmol = null;
    if (isFinite(mm)) mmol = mm; else if (isFinite(mass) && mw > 0) mmol = mass / mw; else if (isFinite(vol) && isFinite(dens) && mw > 0 && src.role !== "Solvente") mmol = vol * dens * 1000 / mw;
    return { src, mmol, mw, txt: "" };
  });
  let lim = out.find(r => r.src.lim === "limitante" && r.mmol != null) || out.find(r => r.src.role === "Reagente" && r.mmol != null);
  const sum = [];
  if (lim) {
    sum.push("Reagente limitante: " + (lim.src.name || "(senza nome)") + ", " + fmt(lim.mmol, 4) + " mmol.");
    out.forEach(r => {
      if (r.mmol == null) return;
      if (r.src.role === "Prodotto") {
        const y = r.mmol / lim.mmol * 100; r.txt = "resa " + fmt(y, 3) + " %";
        sum.push("Prodotto " + (r.src.name || "") + ": " + (isFinite(nz(r.src.mass)) ? fmt(nz(r.src.mass), 4) + " mg, " : "") + fmt(r.mmol, 4) + " mmol, resa " + fmt(y, 3) + " %." + (isFinite(r.mw) ? " Massa teorica: " + fmt(lim.mmol * r.mw, 4) + " mg." : ""));
        if (y > 105) warns.push("Resa superiore al 100%: controlla PM e quantità (" + (r.src.name || "prodotto") + ").");
      } else r.txt = r === lim ? "1.00 (limitante)" : fmt(r.mmol / lim.mmol, 3) + " equiv.";
    });
    const vs = out.filter(r => r.src.role === "Solvente").reduce((s, r) => s + (isFinite(nz(r.src.vol)) ? nz(r.src.vol) : 0), 0);
    if (vs > 0) sum.push("Concentrazione del limitante: " + fmt(lim.mmol / vs, 3) + " M (" + fmt(vs, 3) + " mL di solvente).");
  } else if (rows.some(r => r.name || r.mass || r.mmol)) warns.push("Inserisci PM e massa (o mmol) di almeno un reagente per calcolare equivalenti e resa.");
  out.forEach(r => { if (r.src.role !== "Solvente" && r.src.name && r.mmol == null && (r.src.mass || r.src.vol)) warns.push("«" + r.src.name + "»: manca il PM (o la densità per un volume)."); });
  return { rows: out, summary: sum.join("\n"), warns: Array.from(new Set(warns)) };
}

// --- Conte CFU
function parseDil(v) {
  v = String(v == null ? "" : v).trim().replace(",", "."); if (!v) return NaN;
  let m;
  if ((m = v.match(/^10\^?\s*\(?(-?\d+)\)?$/))) return Math.pow(10, +m[1]);
  if ((m = v.match(/^1\s*[:/]\s*(\d+(\.\d+)?)$/))) return 1 / +m[1];
  if (/^-\d+$/.test(v)) return Math.pow(10, +v);
  const x = Number(v); return isFinite(x) && x > 0 ? x : NaN;
}
KIND_DEFS.cfu = {
  hint: "Per ogni diluizione scrivi le colonie contate sulle piastre. Diluizione: -6, 10^-6, 1e-6 o 1:1000000. Contano le piastre con 30-300 colonie. Volume piastrato in mL (di solito 0.1).",
  init: () => ({ rows: [{ vol: "0.1" }, { vol: "0.1" }, { vol: "0.1" }] }),
  build: (st, on) => {
    const g = gridEditor([{ key: "s", label: "Campione", w: 130 }, { key: "d", label: "Diluizione", w: 80 }, { key: "c1", label: "Piastra 1", w: 60 }, { key: "c2", label: "Piastra 2", w: 60 }, { key: "c3", label: "Piastra 3", w: 60 }, { key: "vol", label: "Vol. (mL)", w: 60 }, { key: "cc", label: "CFU/mL", computed: true }], st.rows, rows => { st.rows = rows; on(); });
    return { el: g.el, sync: () => { st.rows = g.rows(); }, after: () => { g.setComputed("cc", cfuCalc(st.rows).rowTxt); } };
  },
  analyze: st => {
    const a = cfuCalc(st.rows);
    return { chart: a.chart, summary: a.summary, table: a.table, warns: a.warns };
  }
};
function cfuCalc(rows) {
  const warns = [], per = {}, rowTxt = [];
  rows.forEach(r => {
    const dil = parseDil(r.d), vol = isFinite(nz(r.vol)) ? nz(r.vol) : 0.1, cs = [r.c1, r.c2, r.c3].map(nz).filter(isFinite);
    if (!(r.s || "").trim() || !isFinite(dil) || !cs.length) { rowTxt.push(""); return; }
    const valid = cs.filter(c => c >= 30 && c <= 300);
    if (!valid.length) { rowTxt.push("fuori 30-300"); warns.push((r.s) + " (diluizione " + r.d + "): nessuna piastra tra 30 e 300 colonie, riga esclusa."); return; }
    if (valid.length < cs.length) warns.push(r.s + " (diluizione " + r.d + "): alcune piastre fuori dall'intervallo 30-300 sono state escluse.");
    const cfu = mean(valid) / (dil * vol); rowTxt.push(fmt(cfu, 3));
    (per[r.s.trim()] = per[r.s.trim()] || []).push(cfu);
  });
  const names = Object.keys(per), chart = { kind: "bars", title: "", xlabel: "", ylabel: "log10 CFU/mL", series: [], bars: [] };
  const table = names.length ? [["Campione", "CFU/mL (media)", "log10 CFU/mL", "n diluizioni"]] : [];
  names.forEach(n => {
    const v = per[n], m = mean(v), lg = v.map(x => Math.log10(x));
    chart.bars.push({ label: n, ys: lg, mean: mean(lg), sd: sdev(lg), n: v.length });
    table.push([n, m.toExponential(2).replace("e+", "e"), fmt(Math.log10(m), 4), String(v.length)]);
  });
  const summary = names.map(n => n + ": " + mean(per[n]).toExponential(2).replace("e+", "e") + " CFU/mL (log10 = " + fmt(Math.log10(mean(per[n])), 4) + ").").join("\n");
  return { rowTxt, chart: names.length ? chart : null, summary, table, warns: Array.from(new Set(warns)) };
}

// --- MIC
KIND_DEFS.mic = {
  hint: "Una riga per ogni concentrazione provata: composto, ceppo, concentrazione e se c'è crescita. La MIC è la concentrazione più bassa senza crescita.",
  init: () => ({ rows: [2, 4, 8, 16, 32, 64].map(c => ({ conc: String(c), g: "crescita" })) }),
  build: (st, on) => {
    const g = gridEditor([{ key: "s", label: "Composto", w: 130 }, { key: "strain", label: "Ceppo", w: 130 }, { key: "conc", label: "Conc. (µg/mL)", w: 90 }, { key: "g", label: "Crescita", type: "select", opts: ["crescita", "no crescita"] }], st.rows, rows => { st.rows = rows; on(); });
    return { el: g.el, sync: () => { st.rows = g.rows(); } };
  },
  analyze: st => {
    const groups = {}, warns = [];
    st.rows.forEach(r => { const c = nz(r.conc); if (!isFinite(c)) return; const key = (r.s || "").trim() + "\u0001" + (r.strain || "").trim(); (groups[key] = groups[key] || []).push({ c, no: r.g === "no crescita" }); });
    const keys = Object.keys(groups), table = keys.length ? [["Composto", "Ceppo", "MIC (µg/mL)"]] : [], chart = { kind: "bars", title: "", xlabel: "", ylabel: "MIC (µg/mL)", series: [], bars: [] }, lines = [];
    keys.forEach(k => {
      const [s, strain] = k.split("\u0001"), list = groups[k].sort((a, b) => a.c - b.c);
      let mic = null;
      for (let i = 0; i < list.length; i++) if (list[i].no && list.slice(i).every(x => x.no)) { mic = list[i].c; break; }
      if (mic == null && list.some(x => x.no)) warns.push((s || "composto") + " / " + (strain || "ceppo") + ": risultati non monotoni (crescita a concentrazioni più alte di una senza crescita): controlla.");
      const txt = mic != null ? String(mic) : "> " + list[list.length - 1].c;
      table.push([s, strain, txt]); lines.push((s || "–") + (UI_LANG === "en" ? " on " : " su ") + (strain || "–") + ": MIC = " + txt + " µg/mL.");
      if (mic != null) chart.bars.push({ label: ((s || "") + " " + (strain || "")).trim(), ys: [mic], mean: mic, sd: NaN, n: 1 });
    });
    if (!keys.length) warns.push("Inserisci almeno una concentrazione.");
    return { chart: chart.bars.length ? chart : null, summary: lines.join("\n"), table, warns };
  }
};

// --- qPCR
KIND_DEFS.qpcr = {
  hint: "Una riga per gruppo e gene con i Ct delle repliche. Indica il gene di riferimento e il gruppo di controllo qui sopra: il Diario calcola ΔCt, ΔΔCt e fold change (2^-ΔΔCt).",
  init: () => ({ ref: "GAPDH", ctrl: "Controllo", rows: [{ g: "Controllo", gene: "GAPDH" }, { g: "Controllo", gene: "Gene X" }, { g: "Trattato", gene: "GAPDH" }, { g: "Trattato", gene: "Gene X" }] }),
  build: (st, on) => {
    const ref = h("input", { type: "text", placeholder: "Gene di riferimento" }), ctrl = h("input", { type: "text", placeholder: "Gruppo di controllo" });
    ref.value = st.ref || ""; ctrl.value = st.ctrl || "";
    ref.addEventListener("input", () => { st.ref = ref.value; on(); }); ctrl.addEventListener("input", () => { st.ctrl = ctrl.value; on(); });
    const g = gridEditor([{ key: "g", label: "Gruppo", w: 120 }, { key: "gene", label: "Gene", w: 110 }, { key: "c1", label: "Ct 1", w: 60 }, { key: "c2", label: "Ct 2", w: 60 }, { key: "c3", label: "Ct 3", w: 60 }], st.rows, rows => { st.rows = rows; on(); });
    return { el: h("div", null, h("div", { class: "dsopt" }, ref, ctrl), g.el), sync: () => { st.rows = g.rows(); } };
  },
  analyze: st => {
    const warns = [], cell = {};
    st.rows.forEach(r => { const cs = [r.c1, r.c2, r.c3].map(nz).filter(isFinite); if (!(r.g || "").trim() || !(r.gene || "").trim() || !cs.length) return; (cell[r.g.trim() + "\u0001" + r.gene.trim()] = cell[r.g.trim() + "\u0001" + r.gene.trim()] || []).push(...cs); if (cs.some(c => c > 35)) warns.push("Ct > 35 (" + r.g + ", " + r.gene + "): segnale molto debole."); });
    const groups = Array.from(new Set(Object.keys(cell).map(k => k.split("\u0001")[0]))), genes = Array.from(new Set(Object.keys(cell).map(k => k.split("\u0001")[1])));
    const ref = (st.ref || "").trim(), ctrl = (st.ctrl || "").trim(), chart = { kind: "bars", title: "", xlabel: "", ylabel: "Espressione relativa (2^-ΔΔCt)", series: [], bars: [] }, table = [], lines = [];
    if (!groups.length) return { chart: null, summary: "", table, warns: ["Inserisci i valori di Ct."] };
    if (genes.indexOf(ref) < 0) return { chart: null, summary: "", table, warns: ["Il gene di riferimento «" + ref + "» non compare nella tabella."] };
    if (groups.indexOf(ctrl) < 0) return { chart: null, summary: "", table, warns: ["Il gruppo di controllo «" + ctrl + "» non compare nella tabella."] };
    table.push(["Gene", "Gruppo", "Ct medio", "ΔCt", "ΔΔCt", "Fold change (intervallo)"]);
    genes.filter(x => x !== ref).forEach(gene => {
      const dct = {};
      groups.forEach(G => {
        const t = cell[G + "\u0001" + gene], r = cell[G + "\u0001" + ref];
        if (!t || !r) { warns.push(gene + " / " + G + ": manca il gene o il riferimento."); return; }
        dct[G] = { d: mean(t) - mean(r), sd: Math.sqrt((isFinite(sdev(t)) ? sdev(t) ** 2 : 0) + (isFinite(sdev(r)) ? sdev(r) ** 2 : 0)), ct: mean(t) };
      });
      if (!dct[ctrl]) return;
      groups.forEach(G => {
        if (!dct[G]) return;
        const dd = dct[G].d - dct[ctrl].d, fold = Math.pow(2, -dd), lo = Math.pow(2, -(dd + dct[G].sd)), hi = Math.pow(2, -(dd - dct[G].sd));
        table.push([gene, G, fmt(dct[G].ct, 4), fmt(dct[G].d, 4), fmt(dd, 4), fmt(fold, 3) + " (" + fmt(lo, 3) + " – " + fmt(hi, 3) + ")"]);
        lines.push(gene + " – " + G + ": fold change = " + fmt(fold, 3) + " (" + fmt(lo, 3) + " – " + fmt(hi, 3) + ").");
        chart.bars.push({ label: gene + " " + G, ys: [fold], mean: fold, sd: (hi - lo) / 2, n: 2 });
      });
    });
    if (!chart.bars.length) warns.push("Servono almeno un gene bersaglio oltre al riferimento.");
    return { chart: chart.bars.length ? chart : null, summary: lines.join("\n"), table: chart.bars.length ? table : [], warns: Array.from(new Set(warns)) };
  }
};

// --- Piastra a 96 pozzetti
const PLATE_ROWS = "ABCDEFGH".split("");
KIND_DEFS.plate = {
  hint: "Compila il layout (nome del gruppo in ogni pozzetto, es. Blank, Controllo, Comp-A 10 µM) e i valori letti (assorbanza, fluorescenza…). Puoi incollare un blocco 8×12 da Excel in ciascuna griglia. Pozzetti vuoti ignorati.",
  init: () => ({ layout: PLATE_ROWS.map(() => Array(12).fill("")), vals: PLATE_ROWS.map(() => Array(12).fill("")), blank: "Blank", ctrl: "Controllo", subBlank: true, norm: true }),
  build: (st, on) => {
    const mk = (key, title) => {
      const tbl = h("table", { class: "plate" }), body = h("tbody");
      tbl.append(h("thead", null, h("tr", null, [h("th", null, "")].concat(Array.from({ length: 12 }, (_, i) => h("th", null, String(i + 1)))))), body);
      PLATE_ROWS.forEach((L, r) => {
        const tr = h("tr", null, h("th", null, L));
        for (let c = 0; c < 12; c++) {
          const inp = h("input", { type: "text", autocomplete: "off" }); inp.value = st[key][r][c] || "";
          inp.addEventListener("input", () => { st[key][r][c] = inp.value; on(); });
          inp.addEventListener("paste", ev => {
            const txt = (ev.clipboardData || window.clipboardData).getData("text");
            if (txt.indexOf("\t") < 0 && txt.indexOf("\n") < 0) return;
            ev.preventDefault();
            txt.replace(/\r/g, "").split("\n").forEach((ln, li) => { if (!ln && li > 0) return; ln.split("\t").forEach((v, k) => { if (r + li < 8 && c + k < 12) st[key][r + li][c + k] = v.trim(); }); });
            const holder = tbl.parentNode; holder.replaceWith(mk(key, title)); on();
          });
          tr.append(h("td", null, inp));
        }
        body.append(tr);
      });
      return h("div", { class: "platebox" }, h("div", { class: "keyrow" }, h("b", null, title)), tbl);
    };
    const blank = h("input", { type: "text", placeholder: "Nome del bianco" }), ctrl = h("input", { type: "text", placeholder: "Nome del controllo" });
    blank.value = st.blank || ""; ctrl.value = st.ctrl || "";
    blank.addEventListener("input", () => { st.blank = blank.value; on(); }); ctrl.addEventListener("input", () => { st.ctrl = ctrl.value; on(); });
    const sb = h("input", { type: "checkbox" }), nm = h("input", { type: "checkbox" }); sb.checked = !!st.subBlank; nm.checked = !!st.norm;
    sb.addEventListener("change", () => { st.subBlank = sb.checked; on(); }); nm.addEventListener("change", () => { st.norm = nm.checked; on(); });
    return { el: h("div", null, h("div", { class: "dsopt" }, blank, ctrl), h("div", { class: "dsopt" }, h("label", null, sb, " sottrai il bianco"), h("label", null, nm, " normalizza sul controllo (= 100 %)")), mk("layout", "Layout (nome del gruppo)"), mk("vals", "Valori letti")), sync: () => {} };
  },
  analyze: st => {
    const warns = [], wells = [];
    for (let r = 0; r < 8; r++) for (let c = 0; c < 12; c++) {
      const lab = (st.layout[r][c] || "").trim(), v = nz(st.vals[r][c]);
      if (lab && isFinite(v)) wells.push({ lab, v });
      else if (lab && (st.vals[r][c] || "").trim()) warns.push("Valore non numerico in " + PLATE_ROWS[r] + (c + 1) + ".");
      else if (isFinite(v) && !lab) warns.push("Pozzetto " + PLATE_ROWS[r] + (c + 1) + " con valore ma senza nome nel layout: ignorato.");
    }
    const isB = l => l.toLowerCase() === (st.blank || "").trim().toLowerCase(), isC = l => l.toLowerCase() === (st.ctrl || "").trim().toLowerCase();
    let bl = 0;
    if (st.subBlank) { const b = wells.filter(w => isB(w.lab)).map(w => w.v); if (b.length) bl = mean(b); else warns.push("Nessun pozzetto «" + st.blank + "»: il bianco non è stato sottratto."); }
    let data = wells.filter(w => !(st.subBlank && isB(w.lab))).map(w => ({ lab: w.lab, v: w.v - bl }));
    let scale = 1, unit = "";
    if (st.norm) { const c = data.filter(w => isC(w.lab)).map(w => w.v); if (c.length && mean(c) !== 0) { scale = 100 / mean(c); unit = " (% del controllo)"; } else warns.push("Nessun pozzetto «" + st.ctrl + "»: nessuna normalizzazione."); }
    data = data.map(w => ({ lab: w.lab, v: w.v * scale }));
    const labs = Array.from(new Set(data.map(w => w.lab))), chart = { kind: "bars", title: "", xlabel: "", ylabel: "Valore" + unit, series: [], bars: [] };
    labs.forEach(l => { const ys = data.filter(w => w.lab === l).map(w => w.v); chart.bars.push({ label: l, ys, mean: mean(ys), sd: sdev(ys), n: ys.length }); });
    if (!labs.length) return { chart: null, summary: "", table: [], warns: warns.concat(["Inserisci layout e valori."]) };
    const table = [["Gruppo", "n", "Media" + unit, "DS"]].concat(chart.bars.map(b => [b.label, String(b.n), fmt(b.mean, 4), fmt(b.sd, 3)]));
    const lines = [];
    if (bl) lines.push("Bianco sottratto: " + fmt(bl, 4) + ".");
    const groups = chart.bars.filter(b => !isC(b.label) || chart.bars.length <= 2).map(b => b.ys);
    if (chart.bars.length === 2) { const w = welch(chart.bars[0].ys, chart.bars[1].ys); if (w) { lines.push("Test t di Welch: " + fmtP(w.p) + " (" + pStars(w.p) + ")."); chart.note = fmtP(w.p) + " (" + pStars(w.p) + ")"; } }
    else if (chart.bars.length > 2) { const a = anova1(chart.bars.map(b => b.ys)); if (a) { lines.push("ANOVA a una via: F(" + a.d1 + ", " + a.d2 + ") = " + fmt(a.F, 3) + ", " + fmtP(a.p) + " (" + pStars(a.p) + ")."); chart.note = "ANOVA " + fmtP(a.p) + " (" + pStars(a.p) + ")"; } }
    if (chart.bars.some(b => b.n < 3)) warns.push("Alcuni gruppi hanno meno di 3 pozzetti.");
    return { chart, summary: lines.join("\n"), table, warns: Array.from(new Set(warns)) };
  }
};

// --- TLC (lastra per cromatografia su strato sottile)
function tlcSVG(c) {
  const X = s => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  // la lastra e' larga quanto serve: piccola con una corsia, piu' larga con piu' corsie (e con etichette lunghe)
  const lanes = c.lanes, n = Math.max(lanes.length, 1);
  const labTxt = r => r.rf.toFixed(2) + (r.lab ? " " + r.lab : "");
  let maxLab = 4;
  lanes.forEach(ln => ln.rfs.forEach(r => { maxLab = Math.max(maxLab, labTxt(r).length); }));
  maxLab = Math.min(maxLab, 28);
  const labW = 16 + maxLab * 5.2, pitch = Math.max(46, 26 + labW), nameW = Math.max.apply(null, lanes.map(l => (l.name || "").length * 6.5).concat([0]));
  const plateW = Math.round(34 + (n - 1) * Math.max(pitch, nameW + 8) + labW), sideW = 40;
  const step = n > 1 ? (plateW - 34 - labW) / (n - 1) : 0;
  const info = [c.eluent ? "Eluente: " + c.eluent : "", c.phase ? "Fase stazionaria: " + c.phase : "", c.visLabel ? "Rivelazione: " + c.visLabel : ""].filter(Boolean);
  const infoW = Math.max.apply(null, info.map(t => t.length * 6.1).concat([0]));
  const titleW = c.title ? c.title.length * 8.5 : 0;
  const W = Math.round(Math.max(plateW + sideW + 28, infoW + 24, titleW + 24, 150));
  const ox = Math.round((W - plateW - sideW) / 2);
  const top = c.title ? 44 : 20, ph = n === 1 ? 260 : 300, H = top + ph + 30 + info.length * 15 + 12;
  const fl = c.vis === "uv366" ? "#16162b" : c.vis === "uv254" ? "#d6f5c9" : "#f6efe0";
  const spotCol = c.vis === "uv366" ? "#7dd3fc" : c.vis === "uv254" ? "#3a4a3a" : "#7a4a1d";
  const labCol = c.vis === "uv366" ? "#e5e7eb" : "#374151";
  const base = top + ph - 34, front = top + 26, rfY = rf => base - rf * (base - front);
  let s = '<svg class="tlcplate" xmlns="http://www.w3.org/2000/svg" width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '" font-family="Helvetica,Arial,sans-serif" data-base="' + base + '" data-front="' + front + '">';
  s += '<rect width="100%" height="100%" fill="#fff"/>';
  if (c.title) s += '<text x="' + W / 2 + '" y="26" text-anchor="middle" font-size="15" font-weight="700" fill="#111">' + X(c.title) + "</text>";
  s += '<rect x="' + ox + '" y="' + top + '" width="' + plateW + '" height="' + ph + '" rx="3" fill="' + fl + '" stroke="#9CA3AF"/>';
  s += '<line x1="' + (ox + 6) + '" x2="' + (ox + plateW + 4) + '" y1="' + base + '" y2="' + base + '" stroke="#6B7280" stroke-width="1" stroke-dasharray="4 3"/>';
  s += '<line x1="' + (ox + 6) + '" x2="' + (ox + plateW + 4) + '" y1="' + front + '" y2="' + front + '" stroke="#6B7280" stroke-width="1" stroke-dasharray="4 3"/>';
  s += '<text x="' + (ox + plateW + 6) + '" y="' + (front + 3) + '" font-size="9" fill="#4B5563">fronte</text>';
  s += '<text x="' + (ox + plateW + 6) + '" y="' + (base + 3) + '" font-size="9" fill="#4B5563">base</text>';
  lanes.forEach((ln, i) => {
    const x = ox + 22 + i * step;
    s += '<circle cx="' + x.toFixed(1) + '" cy="' + base + '" r="2" fill="#6B7280" data-lane="' + (ln.li == null ? i : ln.li) + '"/>';
    ln.rfs.forEach(r => {
      const y = rfY(r.rf), rx = 11 * (r.size || 1), ry = 7 * (r.size || 1);
      s += '<ellipse cx="' + x.toFixed(1) + '" cy="' + y.toFixed(1) + '" rx="' + rx.toFixed(1) + '" ry="' + ry.toFixed(1) + '" fill="' + spotCol + '" fill-opacity="' + (r.faint ? 0.45 : 0.85) + '" data-li="' + (ln.li == null ? i : ln.li) + '" data-si="' + (r.si == null ? 0 : r.si) + '" style="cursor:ns-resize;touch-action:none"><title>' + X(r.lab || "") + '</title></ellipse>';
      s += '<text class="notr" x="' + (x + rx + 3).toFixed(1) + '" y="' + (y + 3).toFixed(1) + '" font-size="9" fill="' + labCol + '" data-lab="' + X(r.lab || "") + '">' + X(labTxt(r)) + "</text>";
    });
    s += '<text class="notr" x="' + x.toFixed(1) + '" y="' + (top + ph + 16) + '" text-anchor="middle" font-size="11" font-weight="600" fill="#111">' + X(ln.name || String(i + 1)) + "</text>";
  });
  info.forEach((t, k) => { s += '<text x="' + W / 2 + '" y="' + (top + ph + 36 + k * 15) + '" text-anchor="middle" font-size="11" fill="#374151">' + X(t) + "</text>"; });
  return s + "</svg>";
}

KIND_DEFS.tlc = {
  hint: "Una riga per ogni corsia della lastra (es. SM, co-spot, miscela, prodotto). Scegli quante macchie ha e inserisci l'Rf di ciascuna (0–1). Se misuri in cm, scrivi la distanza percorsa e la distanza del fronte e l'Rf viene calcolato. Accanto a ogni Rf puoi scrivere un'etichetta (es. SM, prodotto, sottoprodotto). Sulla lastra puoi trascinare le macchie su e giù con il mouse; doppio clic su una macchia per darle un'etichetta, doppio clic su un punto vuoto della corsia per aggiungere una macchia. La lastra si allarga da sola in base al numero di corsie.",
  init: () => ({ eluent: "", phase: "Gel di silice 60 F254", vis: "uv254", mode: "rf", front: "", lanes: [{ name: "SM", spots: [{ rf: "0.55" }] }, { name: "Co", spots: [{ rf: "0.55" }, { rf: "0.30" }] }, { name: "Mix", spots: [{ rf: "0.55" }, { rf: "0.30" }] }] }),
  build: (st, on) => {
    const el = h("div"), eluent = h("input", { type: "text", placeholder: "Eluente (es. AcOEt/esano 3:7)" }), phase = h("input", { type: "text", placeholder: "Fase stazionaria" });
    eluent.value = st.eluent || ""; phase.value = st.phase || "";
    eluent.addEventListener("input", () => { st.eluent = eluent.value; on(); }); phase.addEventListener("input", () => { st.phase = phase.value; on(); });
    const vis = h("select", null, [["uv254", "UV 254 nm"], ["uv366", "UV 366 nm"], ["stain", "Rivelatore chimico (KMnO4, ninidrina, I2…)"]].map(o => h("option", { value: o[0] }, o[1]))); vis.value = st.vis || "uv254";
    vis.addEventListener("change", () => { st.vis = vis.value; on(); });
    const mode = h("select", null, [["rf", "Inserisco l'Rf (0–1)"], ["cm", "Inserisco le distanze in cm"]].map(o => h("option", { value: o[0] }, o[1]))); mode.value = st.mode || "rf";
    const front = h("input", { type: "text", placeholder: "Fronte (cm)", style: "width:110px" }); front.value = st.front || "";
    front.addEventListener("input", () => { st.front = front.value; on(); });
    const lanesBox = h("div");
    const unit = () => st.mode === "cm" ? "cm" : "Rf";
    const draw = () => {
      lanesBox.innerHTML = ""; front.style.display = st.mode === "cm" ? "" : "none";
      st.lanes.forEach((ln, li) => {
        const name = h("input", { type: "text", placeholder: "Nome", style: "width:90px" }); name.value = ln.name || "";
        name.addEventListener("input", () => { ln.name = name.value; on(); });
        const cnt = h("input", { type: "number", min: "0", max: "12", step: "1", style: "width:60px" }); cnt.value = String(ln.spots.length);
        cnt.addEventListener("change", () => {
          const k = Math.max(0, Math.min(12, parseInt(cnt.value, 10) || 0));
          while (ln.spots.length < k) ln.spots.push({ rf: "" });
          ln.spots.length = k; draw(); on();
        });
        const spots = h("span", { style: "display:inline-flex;gap:4px;flex-wrap:wrap;align-items:center" }, ln.spots.map((sp, si) => {
          const i = h("input", { type: "text", placeholder: unit() + " " + (si + 1), style: "width:64px" }); i.value = sp.rf || "";
          i.addEventListener("input", () => { sp.rf = i.value; on(); });
          const lb = h("input", { type: "text", placeholder: "etichetta", maxlength: "24", style: "width:82px", "data-lab": li + "-" + si }); lb.value = sp.lab || "";
          lb.addEventListener("input", () => { sp.lab = lb.value; on(); });
          return h("span", { class: "tlcspot", style: "display:inline-flex;gap:2px" }, i, lb);
        }));
        const del = h("button", { class: "btn red small", onclick: () => { st.lanes.splice(li, 1); draw(); on(); } }, "✕");
        lanesBox.append(h("div", { class: "dsopt", style: "align-items:center" }, h("b", null, (li + 1) + "."), name, h("span", { class: "muted" }, "macchie:"), cnt, spots, del));
      });
    };
    mode.addEventListener("change", () => { st.mode = mode.value; draw(); on(); });
    const add = h("button", { class: "btn grey small", onclick: () => { st.lanes.push({ name: "", spots: [{ rf: "" }] }); draw(); on(); } }, "+ Aggiungi corsia");
    draw();
    el.append(h("div", { class: "dsopt" }, eluent, phase), h("div", { class: "dsopt" }, vis, mode, front), lanesBox, add);
    return { el, sync: () => {}, redraw: draw };
  },
  // trascina una macchia su/giu' per cambiare l'Rf; doppio clic sulla lastra per aggiungere una macchia alla corsia piu' vicina
  interact: (prev, st, redraw) => {
    let drag = null;
    const geo = () => {
      const svg = prev.querySelector("svg"); if (!svg || !svg.dataset.base) return null;
      const r = svg.getBoundingClientRect(), vb = svg.viewBox.baseVal;
      return { svg, k: vb.height / r.height, kx: vb.width / r.width, top: r.top, left: r.left, base: +svg.dataset.base, front: +svg.dataset.front };
    };
    const rfAt = (g, cy) => Math.max(0, Math.min(1, (g.base - (cy - g.top) * g.k) / (g.base - g.front)));
    const setRf = (li, si, rf) => {
      const fr = nz(st.front), sp = st.lanes[li] && st.lanes[li].spots[si]; if (!sp) return;
      if (st.mode === "cm") { if (fr > 0) sp.rf = (rf * fr).toFixed(2); } else sp.rf = rf.toFixed(2);
    };
    prev.addEventListener("pointerdown", e => {
      const el = e.target; if (!el || el.tagName !== "ellipse" || el.dataset.li == null) return;
      const g = geo(); if (!g) return;
      e.preventDefault(); drag = { el, li: +el.dataset.li, si: +el.dataset.si, g, rf: null };
      try { el.setPointerCapture(e.pointerId); } catch (x) {}
    });
    prev.addEventListener("pointermove", e => {
      if (!drag) return;
      const rf = rfAt(drag.g, e.clientY), y = drag.g.base - rf * (drag.g.base - drag.g.front); drag.rf = rf;
      drag.el.setAttribute("cy", y.toFixed(1));
      const lab = drag.el.nextElementSibling;
      if (lab && lab.tagName === "text") { lab.setAttribute("y", (y + 3).toFixed(1)); lab.textContent = rf.toFixed(2) + (lab.dataset.lab ? " " + lab.dataset.lab : ""); }
    });
    const end = () => { if (!drag) return; const d = drag; drag = null; if (d.rf == null) return; setRf(d.li, d.si, d.rf); redraw(); };
    prev.addEventListener("pointerup", end); prev.addEventListener("pointercancel", end);
    prev.addEventListener("dblclick", e => {
      const g = geo(); if (!g) return;
      const t = e.target;
      if (t && t.tagName === "ellipse" && t.dataset.li != null) {
        const sp = st.lanes[+t.dataset.li] && st.lanes[+t.dataset.li].spots[+t.dataset.si]; if (!sp) return;
        const v = prompt("Etichetta della macchia (es. SM, prodotto). Lascia vuoto per toglierla:", sp.lab || "");
        if (v === null) return;
        sp.lab = v.trim().slice(0, 24); redraw(); return;
      }
      const x = (e.clientX - g.left) * g.kx; let best = null, bd = 1e9;
      g.svg.querySelectorAll("circle[data-lane]").forEach(c => { const d = Math.abs(+c.getAttribute("cx") - x); if (d < bd) { bd = d; best = +c.dataset.lane; } });
      if (best == null || bd > 90 || !st.lanes[best]) return;
      // prima riempio una casella ancora vuota della corsia, solo se sono tutte piene aggiungo una macchia
      const sps = st.lanes[best].spots;
      let si = sps.findIndex(sp => !String(sp.rf == null ? "" : sp.rf).trim());
      if (si < 0) { if (sps.length >= 12) return; sps.push({ rf: "" }); si = sps.length - 1; }
      setRf(best, si, rfAt(g, e.clientY)); redraw();
    });
  },
  analyze: st => {
    const warns = [], lanes = [], fr = nz(st.front);
    if (st.mode === "cm" && !(fr > 0)) warns.push("Inserisci la distanza percorsa dal fronte (cm) per calcolare gli Rf.");
    st.lanes.forEach((ln, i) => {
      const rfs = [];
      ln.spots.forEach(sp => {
        const v = nz(sp.rf); if (!isFinite(v)) { if ((sp.rf || "").trim()) warns.push("Valore non numerico: «" + sp.rf + "»."); return; }
        const rf = st.mode === "cm" ? (fr > 0 ? v / fr : NaN) : v;
        if (!isFinite(rf)) return;
        if (rf < 0 || rf > 1) { warns.push("Rf fuori da 0–1 nella corsia «" + (ln.name || i + 1) + "»."); return; }
        rfs.push({ rf, si: ln.spots.indexOf(sp), lab: String(sp.lab || "").trim() });
      });
      rfs.sort((a, b) => b.rf - a.rf);
      lanes.push({ name: (ln.name || "").trim(), rfs, li: i });
    });
    const withSp = lanes.filter(l => l.rfs.length || l.name);
    if (!lanes.length || !lanes.some(l => l.rfs.length)) return { chart: null, summary: "", table: [], warns: warns.concat(["Aggiungi almeno una macchia."]) };
    const visLabel = { uv254: "UV 254 nm", uv366: "UV 366 nm", stain: "rivelatore chimico" }[st.vis] || "";
    const chart = { kind: "tlc", title: "", lanes: withSp, eluent: (st.eluent || "").trim(), phase: (st.phase || "").trim(), vis: st.vis, visLabel };
    const table = [["Corsia", "N. macchie", "Rf"]].concat(withSp.map(l => [l.name || "–", String(l.rfs.length), l.rfs.map(r => r.rf.toFixed(2) + (r.lab ? " (" + r.lab + ")" : "")).join(", ") || "–"]));
    const head = ["TLC" + (chart.phase ? " su " + chart.phase : "") + (chart.eluent ? ", eluente " + chart.eluent : "") + (visLabel ? ", rivelazione " + visLabel : "") + "."];
    return { chart, summary: head.concat(withSp.filter(l => l.rfs.length).map(l => (l.name || "Corsia") + ": Rf " + l.rfs.map(r => r.rf.toFixed(2) + (r.lab ? " (" + r.lab + ")" : "")).join(", ") + ".")).join("\n"), table, warns: Array.from(new Set(warns)) };
  }
};

// ---------- Finestra per i tipi strutturati ----------
function openStructured(ds, kindId) {
  if (curId == null) return;
  const def = KIND_DEFS[kindId], pl = ds ? ds.payload : {};
  const st = (pl && pl.state) ? JSON.parse(JSON.stringify(pl.state)) : txDeep(def.init());
  const title = h("input", { type: "text", placeholder: "Titolo", maxlength: "120" }); title.value = ds ? ds.title : tx(STRUCT_KINDS[kindId]);
  const prev = h("div", { class: "dsprev" }), summ = h("div", { class: "dssum" }), warnBox = h("div", { class: "warn", style: "font-size:13px" });
  let ed = null, last = null, timer = null;
  const refresh = () => {
    try {
      if (ed && ed.sync) ed.sync();
      last = trRes(def.analyze(st));
      if (ed && ed.after) ed.after();
      prev.innerHTML = last.chart ? chartSVG(last.chart) : ""; prev.style.display = last.chart ? "" : "none";
      summ.textContent = last.summary || ""; warnBox.textContent = last.warns.length ? "⚠️ " + last.warns.join(" · ") : "";
    } catch (e) { warnBox.textContent = "Errore nel calcolo: " + e.message; }
  };
  const on = () => { clearTimeout(timer); timer = setTimeout(refresh, 200); };
  ed = def.build(st, on);
  if (def.interact) def.interact(prev, st, () => { if (ed.redraw) ed.redraw(); refresh(); });
  const close = () => bg.remove();
  const persist = async () => {
    refresh();
    if (!last.table.length && !last.summary) { alert("Compila prima i dati."); return null; }
    const r = await api("ds_save", { id: ds ? ds.id : null, exp: curId, title: title.value.trim() || STRUCT_KINDS[kindId], kind: kindId, payload: { state: st, summary: last.summary, table: last.table } });
    if (ds) ds.id = r.id; else ds = { id: r.id };
    return r.id;
  };
  const save = h("button", { class: "btn green", onclick: async () => { try { if (await persist() == null) return; close(); await refreshDs(); status("✅ Dati salvati", 2500); } catch (e) { fail(e); } } }, "💾 Salva i dati");
  const attach = h("button", { class: "btn violet", onclick: async () => {
    try {
      if (await persist() == null) return;
      if (!last.chart) { close(); await refreshDs(); return; }
      status("🖼️ Creo l'immagine del grafico…");
      const png = await svgToPng(chartSVG(Object.assign({}, last.chart, { title: title.value.trim() })));
      const pad = n => String(n).padStart(2, "0"), dt = new Date();
      const stamp = dt.getFullYear() + pad(dt.getMonth() + 1) + pad(dt.getDate()) + "-" + pad(dt.getHours()) + pad(dt.getMinutes()) + pad(dt.getSeconds());
      const nm = (title.value.trim().replace(/[^\w.\- ]+/g, "").replace(/\s+/g, "_").slice(0, 50) || "grafico");
      close();
      await uploadFiles([new File([png], "grafico-" + nm + "-" + stamp + ".png", { type: "image/png" })]);
      await refreshDs();
    } catch (e) { fail(e); }
  } }, "🖼️ Salva e allega il grafico");
  const hasChart = ["plate", "qpcr", "cfu", "mic", "tlc"].indexOf(kindId) >= 0;
  const bg = modal([
    h("div", { class: "h2", style: "margin:0" }, TOOLS[kindId] ? TOOLS[kindId].icon + " " + TOOLS[kindId].label : STRUCT_KINDS[kindId]),
    h("div", { class: "dsgrid" }, h("div", { class: "dsleft" + (hasChart ? "" : " full"), style: hasChart ? "" : "flex-basis:100%" }, title, h("div", { class: "hint" }, def.hint), ed.el), hasChart ? h("div", { class: "dsright" }, prev, warnBox, summ) : h("div", { class: "dsright", style: "flex-basis:100%" }, warnBox, summ)),
    h("div", { class: "btns" }, save, hasChart ? attach : null, h("button", { class: "btn grey", onclick: close }, "Chiudi"))
  ]);
  bg.querySelector(".modal").classList.add("wide");
  refresh();
}

async function refreshDs() {
  if (curId == null) return;
  const r = await api("ds_list", { exp: curId });
  renderDs(r.datasets);
}
function renderDs(list) {
  const box = $("dslist"); box.innerHTML = "";
  if (!list.length) { box.append(h("div", { class: "muted" }, "Nessuna tabella di dati. Aggiungi misure, curve dose-risposta o confronti tra gruppi: compaiono anche nel Word.")); return; }
  list.forEach(d => {
    const sum = (d.payload && d.payload.summary) ? d.payload.summary.split("\n")[0] : "";
    box.append(h("div", { class: "att" }, h("span", null, "📈"),
      h("span", { class: "nm" }, d.title, h("div", { class: "muted", style: "font-size:12px" }, (DS_KINDS[d.kind] || "") + (sum ? " · " + sum : ""))),
      h("button", { class: "btn violet small", onclick: () => openAny(d) }, "Apri"),
      h("button", { class: "btn red small", onclick: async () => { if (!confirm("Eliminare questa tabella di dati?")) return; try { await api("ds_delete", { id: d.id }); await refreshDs(); } catch (e) { fail(e); } } }, "✕")));
  });
}


// ---------- avvio ----------
function build() {
  const box = $("sections");
  SECTIONS.forEach(([k, title, ph, rows]) => {
    const t = h("textarea", { id: "sec_" + k, rows: String(rows), placeholder: ph });
    t.addEventListener("focus", () => setActive(k));
    t.addEventListener("input", () => { autosize(t); scheduleSave(); });
    box.append(h("div", { class: "card", id: "card_" + k }, h("div", { class: "h2" }, title), t));
  });
  const bar = $("aiacts"), viewBtn = $("btnView");
  AIBTNS.forEach(([label, color, mode], i) => {
    bar.insertBefore(h("button", { class: "aibtn aibtn2" + (i === 0 ? " primary" : ""), onclick: () => runAI(mode) }, label), viewBtn);
  });
  bar.append(h("span", { id: "status" }));
  setActive("procedura");

  ["name", "date", "project"].forEach(id => $(id).addEventListener("input", scheduleSave));
  $("btnNew").onclick = () => newExp().catch(fail);
  $("btnSave").onclick = () => saveNow().catch(fail);
  $("btnDel").onclick = () => deleteExp().catch(fail);
  $("btnExport").onclick = async () => {
    try {
      await saveNow();
      status("📄 Creo il documento Word…");
      const d = await api("export", { id: curId });
      status("✅ Word salvato: " + d.file + " — cartella " + d.folder + (d.drive ? " · copiato anche su Drive" : ""), 9000);
    } catch (e) { fail(e); }
  };
  $("btnKey").onclick = () => openKey();
  $("btnDraw").onclick = () => openMolEditor().catch(fail);
  $("btnRxn").onclick = () => openRxnSearch().catch(fail);
  $("btnSync").onclick = () => syncDrive(false).catch(fail);
  $("lang").addEventListener("change", scheduleSave);
  $("btnQuit").onclick = async () => {
    if (!confirm("Chiudere il Diario? I dati sono salvati. Per riaprirlo basta fare di nuovo doppio clic sull'icona.")) return;
    try {
      await saveNow();
      await api("quit", {});
    } catch (e) {}
    document.body.innerHTML = '<div style="font-family:system-ui,sans-serif;text-align:center;padding:90px 20px"><div style="font-size:60px">✅</div><h2>Diario chiuso</h2><p>Puoi chiudere questa scheda. Per riaprirlo: doppio clic su «Avvia Diario».</p></div>';
  };
  setInterval(() => { fetch("/api/ping").catch(() => {}); }, 60000);
  $("btnMerge").onclick = () => openMerge(null);
  $("btnSynth").onclick = () => openSynth(null).catch(fail);
  $("btnMulti").onclick = () => openMulti().catch(fail);
  if (!/Mac|iPhone|iPad/.test(navigator.platform || "")) $("kbdK").textContent = "Ctrl K";
  $("kbdK").onclick = () => openPalette();
  setInterval(syncPoll, 15000); syncPoll();
  $("btnView").onclick = () => setView(!viewEN).catch(fail);
  $("btnLab").onclick = () => openLab(null).catch(fail);
  labBadge(); setInterval(labBadge, 60000);
  const applyUpdate = async sure => {
    if (sure !== true && !confirm("Aggiorno il Diario all'ultima versione? I tuoi esperimenti non vengono toccati. Il Diario si riavvia da solo.")) return;
    try {
      if (dirty) await saveNow();
      status("⬆️ Scarico l'aggiornamento…");
      const d = await api("update_apply", {});
      if (!d.updated) { status("✅ Hai già l'ultima versione", 5000); $("btnUpdateNow").hidden = true; return; }
      document.body.innerHTML = '<div style="font-family:system-ui,sans-serif;text-align:center;padding:90px 20px"><div style="font-size:60px">⬆️</div><h2>Diario aggiornato</h2><p>Si sta riavviando: tra pochi secondi si apre una nuova scheda. Questa puoi chiuderla.</p></div>';
    } catch (e) { status(""); fail(e); }
  };
  $("btnUpdateNow").onclick = () => applyUpdate(false);
  const askUpdate = () => {
    $("btnUpdateNow").hidden = false;
    if (document.querySelector(".modal-bg")) return;   // c'e' gia' una finestra aperta: resta il pulsante verde
    const bg = modal([
      h("div", { class: "h2", style: "margin:0" }, "⬆️ È uscita una nuova versione del Diario"),
      h("div", null, "Questa versione non è più aggiornata. Premi «Aggiorna ora»: il Diario scarica la versione nuova e si riapre da solo in pochi secondi. I tuoi esperimenti, allegati e documenti non vengono toccati."),
      h("div", { class: "btns" },
        h("button", { class: "btn green", onclick: () => { bg.remove(); applyUpdate(true); } }, "⬆️ Aggiorna ora"),
        h("button", { class: "btn grey", onclick: () => bg.remove() }, "Più tardi"))
    ]);
  };
  $("btnUpdate").onclick = async () => {
    try {
      status("⬆️ Cerco aggiornamenti…");
      const d = await api("update_check", {});
      if (d.available) { status(""); $("btnUpdateNow").hidden = false; await applyUpdate(true); } else status("✅ Hai già l'ultima versione", 5000);
    } catch (e) { status(""); fail(e); }
  };
  setTimeout(() => { api("update_check", {}).then(d => { if (d.available) askUpdate(); }).catch(() => {}); }, 2500);
  const viaBtn = id => [$(id).textContent, () => $(id).click()];
  $("btnMenuDocs").onclick = ev => openGroupMenu(ev, ["btnDocs", "btnMerge", "btnSynth", "btnSync", "btnReorg"].map(viaBtn), null);
  $("btnMenuSet").onclick = ev => openGroupMenu(ev, ["btnSector", "btnKey", "btnMulti", "btnUiLang", "btnShortcut", "btnUpdate"].map(viaBtn), null);
  $("btnUiLang").textContent = UI_LANG === "en" ? "🌐 Italiano" : "🌐 English";
  $("btnLangTop").textContent = UI_LANG === "en" ? "🇮🇹 Italiano" : "🇬🇧 English";
  $("btnLangTop").onclick = () => $("btnUiLang").click();
  $("btnUiLang").onclick = async () => { try { if (dirty) await saveNow(); await api("ui_lang", { lang: UI_LANG === "en" ? "it" : "en" }); location.reload(); } catch (e) { fail(e); } };
  $("btnShortcut").onclick = async () => { try { const d = await api("shortcut", {}); status("✅ Icona creata: " + d.path, 9000); } catch (e) { fail(e); } };
  $("btnDocs").onclick = async () => { try { const d = await api("docs_open", {}); status("📂 " + d.cartella, 6000); } catch (e) { fail(e); } };
  $("btnReorg").onclick = async () => {
    try {
      status("🗂️ Riordino i documenti…");
      const d = await api("docs_reorganize", {});
      status("✅ Riordinati " + d.esperimenti + " esperimenti in " + d.cartella + (d.spostati_locali + d.spostati_drive ? " · vecchi file archiviati (" + (d.spostati_locali + d.spostati_drive) + "), nulla cancellato" : "") + (d.drive ? " · Drive aggiornato" : ""), 12000);
    } catch (e) { fail(e); }
  };
  $("btnChem").onclick = () => openChemDraw().catch(fail);
  $("btnPasteChem").onclick = () => pasteChem(false).catch(fail);
  $("btnSector").onclick = () => openSectors(false);

  try { const e = localStorage.getItem("diario_engine"); if (e === "claude" || e === "gemini") $("engine").value = e; } catch (e) {}
  $("engine").addEventListener("change", () => { try { localStorage.setItem("diario_engine", $("engine").value); } catch (e) {} });
  $("btnNewGroup").onclick = () => newGroup(null).catch(fail);
  document.addEventListener("click", closeMenu);
  $("list").addEventListener("scroll", closeMenu);
  window.addEventListener("keydown", ev => { if (ev.key === "Escape") closeMenu(); });
  $("btnArchive").onclick = () => { archiveMode = !archiveMode; renderList(); };
  $("groupsel").addEventListener("change", async () => {
    if (curId == null) return;
    const v = $("groupsel").value === "" ? null : Number($("groupsel").value);
    try {
      await api("exp_move", { id: curId, group_id: v });
      curGroup = v;
      await loadList();
      status("✅ Esperimento spostato", 2500);
    } catch (e) { fail(e); }
  });
  const lst = $("list");   // lasciare un elemento sullo sfondo dell'elenco lo toglie dal gruppo
  lst.addEventListener("dragover", ev => ev.preventDefault());
  lst.addEventListener("drop", ev => { ev.preventDefault(); handleDrop(ev.dataTransfer.getData("text/plain"), null); });
  $("search").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadList().catch(() => {}), 250);
  });
  $("btnAdd").onclick = () => $("filepick").click();
  $("filepick").onchange = e => { uploadFiles(Array.from(e.target.files)).catch(fail); e.target.value = ""; };
  const drop = $("drop");
  ["dragenter", "dragover"].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add("over"); }));
  ["dragleave", "drop"].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove("over"); }));
  drop.addEventListener("drop", e => uploadFiles(Array.from(e.dataTransfer.files)).catch(fail));
  // evita che un file trascinato fuori dalla zona venga aperto dal browser
  window.addEventListener("dragover", e => e.preventDefault());
  window.addEventListener("drop", e => e.preventDefault());
  // incolla un'immagine (es. uno schema copiato da ChemDraw con ⌘C) come allegato
  window.addEventListener("paste", e => {
    // Incollare in un campo di testo (o dentro una finestra aperta: strumenti, impostazioni, messaggi…) incolla SOLO il testo:
    // gli allegati si creano con ⌘V / Ctrl+V solo quando non stai scrivendo in un campo, oppure con «📋 Incolla da ChemDraw».
    const ae = document.activeElement;
    const inField = ae && (/^(INPUT|TEXTAREA|SELECT)$/.test(ae.tagName) || ae.isContentEditable);
    if (inField || document.querySelector(".modal-bg, .viewer")) return;
    const items = Array.from((e.clipboardData && e.clipboardData.items) || []);
    const it = items.find(x => x.kind === "file" && /^image\/(png|jpeg)$/.test(x.type));
    if (!it) {
      // ChemDraw (soprattutto su Mac) non mette un'immagine "normale" negli appunti del browser:
      // la legge il programma direttamente dagli appunti di sistema.
      if (curId != null) { e.preventDefault(); pasteChem(true).catch(() => {}); }
      return;
    }
    const f = it.getAsFile();
    if (!f) return;
    e.preventDefault();
    const pad = n => String(n).padStart(2, "0");
    const dt = new Date();
    const stamp = dt.getFullYear() + pad(dt.getMonth() + 1) + pad(dt.getDate()) + "-" +
      pad(dt.getHours()) + pad(dt.getMinutes()) + pad(dt.getSeconds());
    const name = "incollata-" + stamp + (f.type === "image/jpeg" ? ".jpg" : ".png");
    uploadFiles([new File([f], name, { type: f.type })]).catch(fail);
  });
  window.addEventListener("keydown", e => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") { e.preventDefault(); saveNow().catch(fail); }
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openPalette(); }
  });
  window.addEventListener("pagehide", () => {
    if (dirty && curId != null) {
      fetch(viewEN ? "/api/tr_save" : "/api/save", { method: "POST", keepalive: true,
        headers: { "X-Token": TOKEN, "Content-Type": "application/json" }, body: JSON.stringify(collect()) });
    }
  });
}

(async () => {
  build();
  let firstRun = false;
  try { firstRun = await loadSectors(); } catch (e) {}
  const d = await api("list", { q: "" });
  if (d.items.length) await openExp(d.items[0].id); else await newExp();
  if (firstRun) openSectors(true);
})().catch(fail);
</script>
</body>
</html>
"""


def file_version(path):
    """Numero di versione scritto dentro un diario_web.py (tupla di interi), () se non c'e'."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(6000)
        m = re.search(r'^APP_VERSION = "([0-9.]+)"', head, re.M)
        return tuple(int(x) for x in m.group(1).split(".")) if m else ()
    except (OSError, ValueError):
        return ()


def ensure_installed():
    """Copia questo file in ~/DiarioRicercatore/app se li' manca o e' piu' vecchio. Ritorna il file da far girare."""
    me = os.path.abspath(__file__)
    if getattr(sys, "frozen", False) or os.path.realpath(me) == os.path.realpath(INSTALL_PATH):
        return me
    try:
        mine, inst = file_version(me), file_version(INSTALL_PATH)
        newer = (not os.path.exists(INSTALL_PATH)) or mine > inst or (mine == inst and os.path.getmtime(me) > os.path.getmtime(INSTALL_PATH) + 1)
        if newer:
            os.makedirs(os.path.dirname(INSTALL_PATH), exist_ok=True)
            tmp = INSTALL_PATH + ".tmp"
            shutil.copyfile(me, tmp)
            os.replace(tmp, INSTALL_PATH)
            jsme = os.path.join(os.path.dirname(me), "jsme")
            if os.path.isdir(jsme):
                shutil.copytree(jsme, os.path.join(os.path.dirname(INSTALL_PATH), "jsme"), dirs_exist_ok=True)
        return INSTALL_PATH
    except OSError:
        return me


def code_version():
    """Impronta del file del programma: cambia quando il Diario viene aggiornato."""
    import hashlib
    try:
        with open(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__), "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:16]
    except OSError:
        return ""


def running_is_old():
    """True se c'e' un Diario attivo partito da una versione diversa del programma (va riavviato)."""
    try:
        with open(RUN_FILE, encoding="utf-8") as f:
            info = json.load(f)
        return info.get("version", "") != code_version() or os.path.abspath(info.get("script", "")) != os.path.abspath(__file__)
    except (OSError, ValueError):
        return False


def running_url():
    """URL di un Diario gia' attivo (dalla stessa cartella dati), oppure None."""
    try:
        with open(RUN_FILE, encoding="utf-8") as f:
            info = json.load(f)
        r = urllib.request.urlopen(info["url"] + "api/ping", timeout=2)
        if json.loads(r.read().decode("utf-8")).get("app") == "diario-ricercatore":
            return info["url"]
    except Exception:
        pass
    return None


def stop_running():
    try:
        with open(RUN_FILE, encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError):
        print("Il Diario non e' in esecuzione.")
        return
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(info["pid"]), "/F"], capture_output=True)
        else:
            os.kill(int(info["pid"]), 15)
        print("Diario fermato.")
    except OSError:
        print("Il Diario non era piu' in esecuzione.")
    try:
        os.remove(RUN_FILE)
    except OSError:
        pass


def start_detached():
    """Rilancia il Diario in background (senza finestra), cosi' chiudere il Terminale non lo ferma."""
    os.makedirs(APP_DIR, exist_ok=True)
    exe = sys.executable
    kw = {}
    if IS_WIN:
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.exists(pyw):
            exe = pyw
        kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED | NEW_GROUP | NO_WINDOW
    else:
        kw["start_new_session"] = True
    log = open(LOG_FILE, "ab")
    try:
        os.remove(RUN_FILE)
    except OSError:
        pass
    subprocess.Popen([exe, os.path.abspath(__file__), "--foreground"], stdin=subprocess.DEVNULL, stdout=log, stderr=log, **kw)
    for _ in range(60):
        time.sleep(0.5)
        if running_url():
            return True
    return False


def main():
    args = sys.argv[1:]
    init_db()
    if "--stop" in args:
        return stop_running()
    foreground = "--foreground" in args or getattr(sys, "frozen", False)
    target = ensure_installed()
    if not foreground and os.path.realpath(target) != os.path.realpath(os.path.abspath(__file__)):
        # da qualsiasi cartella lo si avvii, a girare e' sempre la copia installata (la piu' recente)
        sys.exit(subprocess.call([sys.executable, target] + args))
    if "--icona" in args:
        print("Icona creata:", make_shortcut())
        return
    if not getattr(sys, "frozen", False) and (IS_MAC or IS_WIN) and not load_cfg().get("shortcut_v3"):
        try:
            print("Ho creato l'icona «Diario del Ricercatore» sulla Scrivania:", make_shortcut())
            cfg = load_cfg()
            cfg["shortcut_v3"] = True
            save_cfg(cfg)
        except Exception:
            pass
    url = running_url()
    if url and running_is_old():
        print("Il Diario e' stato aggiornato: chiudo la versione vecchia e avvio quella nuova…")
        stop_running()
        time.sleep(1.5)
        url = None
    if url:
        print("Il Diario e' gia' aperto: lo riporto in primo piano nel browser.")
        webbrowser.open(url)
        return
    if not foreground:
        print("Avvio il Diario…")
        if start_detached():
            print("✅ Il Diario e' aperto nel browser. Puoi chiudere questa finestra: il Diario resta attivo.")
            print("   Per chiuderlo davvero usa il pulsante «Chiudi il Diario» nella barra a sinistra.")
            return
        print("⚠️  Il Diario non e' partito. Ultime righe del registro (%s):" % LOG_FILE)
        try:
            with open(LOG_FILE, encoding="utf-8", errors="replace") as f:
                print("".join(f.readlines()[-15:]))
        except OSError:
            pass
        sys.exit(1)
    srv = None
    for port in range(8765, 8785):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if srv is None:
        print("Nessuna porta libera tra 8765 e 8784.")
        sys.exit(1)
    _server["srv"] = srv
    url = "http://127.0.0.1:%d/" % srv.server_port
    os.makedirs(APP_DIR, exist_ok=True)
    with open(RUN_FILE, "w", encoding="utf-8") as f:
        json.dump({"pid": os.getpid(), "url": url, "started": now(), "version": code_version(), "script": os.path.abspath(__file__)}, f)
    print("🔬 Diario del Ricercatore attivo su", url)
    sys.stdout.flush()
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    def _first_docs():
        try:
            if not load_cfg().get("docs_v2"):
                api_docs_reorganize({})
            else:
                docs_sync_all()
        except Exception:
            pass

    def _idle():
        while True:
            time.sleep(300)
            if time.time() - _last_req["t"] > IDLE_HOURS * 3600:
                _finish_and_exit()
                return
    threading.Thread(target=_first_docs, daemon=True).start()
    threading.Thread(target=docs_loop, daemon=True).start()
    threading.Thread(target=auto_sync_loop, daemon=True).start()
    threading.Thread(target=lab_loop, daemon=True).start()
    threading.Thread(target=_idle, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        try:
            os.remove(RUN_FILE)
        except OSError:
            pass


if __name__ == "__main__":
    main()
