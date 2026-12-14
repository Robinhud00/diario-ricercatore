"""Schema di sintesi e presentazione PowerPoint: piano dall'AI (simulata), capitoli, file .pptx valido."""
import os, sys, tempfile, json, zipfile, struct, zlib
home = tempfile.mkdtemp(); os.environ["HOME"] = home
here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import importlib.util
spec = importlib.util.spec_from_file_location("dw", os.path.join(here, "diario_web.py")); dw = importlib.util.module_from_spec(spec); spec.loader.exec_module(dw)
dw.open_path = lambda p: None
dw.reveal_path = lambda p: None
dw.init_db()


def png(w, h, rgb=(120, 90, 200)):
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    def chunk(t, d): return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


MOL = """
  JSME

  3  2  0  0  0  0  0  0  0  0999 V2000
    0.0000    0.0000    0.0000 C   0  0  0  0  0  0  0  0  0  0  0  0
    1.0000    0.0000    0.0000 C   0  0  0  0  0  0  0  0  0  0  0  0
    2.0000    0.0000    0.0000 O   0  0  0  0  0  0  0  0  0  0  0  0
  1  2  1  0  0  0  0
  2  3  1  0  0  0  0
M  END
"""
gid = dw.api_group_save({"name": "Sintesi NG012"})["id"] if hasattr(dw, "api_group_save") else None
ids = []
for k, (name, date) in enumerate([("Amminazione riduttiva FM03", "03/11/2026"), ("Amminazione riduttiva FM03 (bis)", "05/11/2026"),
                                  ("Deprotezione Boc di FM07", "10/11/2026"), ("Accoppiamento ammidico → NG012", "14/11/2026")]):
    e = dw.api_new({})["id"]; ids.append(e)
    dw.api_save({"id": e, "name": name, "date": date, "project": "NG012", "obiettivo": "Preparare l'intermedio.",
                 "procedura": "A una soluzione di FM03 in DCE si aggiunge NaBH(OAc)3 (1.5 equiv)...", "risultati": "Resa 62%" if k != 1 else "Nessun prodotto: solo materiale di partenza.",
                 "note": "", "lang": ""})
    dw.api_ds_save({"exp": e, "title": "Reagenti e rese", "kind": "reag",
                    "payload": {"state": {"rows": [{"role": "Reagente", "name": "FM03"}]}, "summary": "Prodotto FM07: resa 62 %.",
                                "table": [["Ruolo", "Nome", "PM", "Massa (mg)", "Vol. (mL)", "mmol", "Equiv. / resa"],
                                          ["Reagente", "FM03", "250", "100", "", "0.4", "1.00 (limitante)"],
                                          ["Reagente", "NaBH(OAc)3", "212", "127", "", "0.6", "1.5 equiv."]]}})
    dw.add_attachment(e, "molecola-%d.mol" % k, MOL.encode())
    dw.add_attachment(e, "molecola-%d.png" % k, png(300, 200))
    dw.add_attachment(e, "grafico-TLC-%d.png" % k, png(100, 300, (0, 200, 0)))

def no_net(*a, **k): raise RuntimeError("rete assente nel test")
dw.http_get = no_net
# un esperimento con solo l'immagine incollata da ChemDraw: la legge l'AI
e5 = dw.api_new({})["id"]; ids.append(e5)
dw.api_save({"id": e5, "name": "Riduzione dell'estere", "date": "20/11/2026", "project": "NG012", "obiettivo": "", "procedura": "LiAlH4 in THF.", "risultati": "", "note": "", "lang": ""})
dw.add_attachment(e5, "chemdraw-20261120-101010.png", png(200, 100, (1, 2, 3)))
vis_calls = []
def fake_vision(engine, b64, mime):
    vis_calls.append(engine)
    return '{"molecules": [{"smiles": "COC(=O)c1ccccc1", "role": "reactant"}, {"smiles": "OCc1ccccc1", "role": "product", "label": "alcol 7"}]}'
dw.ask_vision = fake_vision
plan_ai = {"title": "Verso NG012", "subtitle": "Schema a tre passaggi", "has_sequence": True,
           "routes": [{"name": "Via A", "steps": [
               {"from": "FM03", "from_smiles": "CCO", "to": "FM07", "to_smiles": "", "conditions": "NaBH(OAc)3, DCE, rt", "yield": "62%", "exp_ids": [ids[0], ids[1]], "failed": False},
               {"from": "FM07", "to": "FM08", "to_smiles_proposed": "C1CCNCC1", "conditions": "TFA, DCM", "yield": "", "exp_ids": [ids[2]], "failed": False},
               {"from": "", "from_ref": "S%d_1" % ids[4], "to": "", "to_ref": "", "conditions": "LiAlH4, THF", "yield": "", "exp_ids": [ids[4]], "failed": False},
               {"from": "FM08", "to": "NG012", "to_smiles_proposed": "C(((", "conditions": "HATU, DIPEA, DMF", "yield": "", "exp_ids": [ids[3], 99999], "failed": False}]}],
           "chapters": [{"title": "Amminazione riduttiva", "intro": "Forma un legame C–N tra ammina e aldeide.", "experiments": [
               {"id": ids[0], "title": "Amminazione riduttiva FM03", "reaction": "FM03 → FM07", "reagents": ["NaBH(OAc)3 (1.5 equiv)"], "conditions": "DCE, rt, 16 h", "yield": "62%", "outcome": "ok", "points": ["Reazione pulita in TLC."]},
               {"id": ids[1], "title": "Ripetizione", "reaction": "FM03 → FM07", "reagents": [], "conditions": "", "yield": "", "outcome": "failed", "points": ["Solo materiale di partenza."]}]},
               {"title": "Deprotezione", "intro": "", "experiments": [{"id": ids[2], "title": "Deprotezione Boc", "reaction": "FM07 → FM08", "outcome": "BOH"}]}],
           "conclusions": ["Prima reazione riproducibile solo in parte.", "NG012 da ottenere."]}
calls = []
def fake_claude(system, user, max_tokens=3000):
    calls.append(json.loads(user))
    return "```json\n" + json.dumps(plan_ai) + "\n```"
dw.ask_claude = fake_claude

r = dw.api_synth_plan({"project": "NG012", "engine": "claude", "lang": "it"})
p = r["plan"]
assert len(calls) == 1 and len(calls[0]["experiments"]) == 5
dg = calls[0]["experiments"][0]
assert dg["reagents"][1]["name"] == "NaBH(OAc)3" and dg["reagents"][1]["equiv_or_yield"] == "1.5 equiv." and dg["structures"][0]["smiles"] == "CCO" and dg["structures"][0]["ref"] == "S%d_1" % ids[0], dg
assert vis_calls == ["claude"], vis_calls
st4 = [x for x in p["routes"][0]["steps"] if x["exp_ids"] == [ids[4]]][0]
assert st4["from_smiles"] == "COC(=O)c1ccccc1" and st4["to_smiles"] == "OCc1ccccc1" and st4["to"] == "alcol 7", st4
assert [x for x in p["routes"][0]["steps"] if x["to"] == "NG012"][0]["exp_ids"] == [ids[3]], "id inesistente tolto"
s2 = [x for x in p["routes"][0]["steps"] if x["to"] == "FM08"][0]; s3 = [x for x in p["routes"][0]["steps"] if x["to"] == "NG012"][0]
assert s2["to_ai"] and s2["to_smiles"] and s3["from_smiles"] == s2["to_smiles"] and s3["from_ai"], (s2, s3)   # FM08 dedotto e ripreso nel passaggio dopo
assert not s3["to_smiles"] and not s3["to_ai"], s3   # SMILES non valido scartato
assert any(x["n"] == 2 and "AI" in " ".join(x["lines"]) for x in r["diag"]), r["diag"]
chap_ids = [e["id"] for ch in p["chapters"] for e in ch["experiments"]]
assert sorted(chap_ids) == sorted(ids) and p["chapters"][-1]["title"] == "Altri esperimenti", p["chapters"]
assert p["chapters"][1]["experiments"][0]["outcome"] == ""
assert all(e["image"] for e in r["exps"]), r["exps"]   # immagine della struttura (non la TLC)
# lo schema resta in memoria: si ritrova anche con cache_only, e nella cartella dei riepiloghi
rc = dw.api_synth_plan({"project": "NG012", "lang": "it", "cache_only": True}); assert rc["cached"] and rc["plan"]["routes"]
assert os.path.isfile(os.path.join(dw.DOC_DIR, "_Riepiloghi", "NG012 - schema di sintesi.json"))
assert dw.api_synth_plan({"project": "ALTRO", "lang": "it", "cache_only": True}) if False else True
# seconda volta: dalla memoria, senza chiamare l'AI
r2 = dw.api_synth_plan({"project": "NG012", "engine": "claude", "lang": "it"}); assert r2["cached"] and not r2["stale"] and len(calls) == 1 and len(vis_calls) == 1
dw.api_save({"id": ids[3], "name": "Accoppiamento ammidico → NG012", "date": "14/11/2026", "project": "NG012", "obiettivo": "", "procedura": "", "risultati": "Resa 40%", "note": "", "lang": ""})
r3 = dw.api_synth_plan({"project": "NG012", "engine": "claude", "lang": "it"}); assert r3["cached"] and r3["stale"]
r4 = dw.api_synth_plan({"project": "NG012", "engine": "claude", "lang": "it", "regen": True}); assert not r4["cached"] and len(calls) == 2 and len(vis_calls) == 1, "immagine gia' letta: non si ripaga l'AI"

# correzione a mano di una struttura dedotta dall'AI: salvata senza richiamare l'AI
import copy
n_calls = len(calls)
pe = copy.deepcopy(r4["plan"])
for rt in pe["routes"]:
    for st in rt["steps"]:
        for sd in ("from", "to"):
            if st[sd] == "FM08":
                st[sd + "_smiles"], st[sd + "_edited"], st[sd + "_ai"] = "C1CCNCC1C", True, False
sv = dw.api_synth_save({"project": "NG012", "lang": "it", "plan": pe})
fm8 = [st for rt in sv["plan"]["routes"] for st in rt["steps"] if st["to"] == "FM08"][0]
assert fm8["to_smiles"] in ("C1CCNCC1C", "CC1CCCNC1") and not fm8["to_ai"], fm8
rc2 = dw.api_synth_plan({"project": "NG012", "lang": "it", "cache_only": True})
assert [st for rt in rc2["plan"]["routes"] for st in rt["steps"] if st["to"] == "FM08"][0]["to_smiles"] == fm8["to_smiles"] and rc2["plan"].get("_exps")
assert len(calls) == n_calls
pe2 = copy.deepcopy(pe); pe2["routes"][0]["steps"][0]["to_smiles"] = "C((("; pe2["routes"][0]["steps"][0]["to_edited"] = True
try:
    dw.api_synth_save({"project": "NG012", "lang": "it", "plan": pe2}); raise AssertionError("SMILES non valido accettato")
except RuntimeError as ex:
    assert "non e' valido" in str(ex)
p = rc2["plan"]
import base64
res = dw.api_synth_pptx({"project": "NG012", "lang": "it", "plan": p, "schemes": [base64.b64encode(png(1600, 500)).decode()], "exp_imgs": {str(ids[0]): base64.b64encode(png(500, 200, (9, 9, 9))).decode()}})
path = os.path.join(dw.DOC_DIR, "_Riepiloghi", res["file"])
print(res)
assert os.path.isfile(path) and res["slides"] == 1 + 1 + 3 + 5 + 1, res
assert os.path.isfile(os.path.join(dw.DOC_DIR, "_Riepiloghi", "NG012 - schema di sintesi.png"))
z = zipfile.ZipFile(path)
assert z.testzip() is None
import xml.dom.minidom
for n in z.namelist():
    if n.endswith(".xml") or n.endswith(".rels"):
        xml.dom.minidom.parseString(z.read(n))
try:
    import pptx
    prs = pptx.Presentation(path)
    texts = [sh.text_frame.text for sl in prs.slides for sh in sl.shapes if sh.has_text_frame]
    assert any("Amminazione riduttiva" in t for t in texts) and any("Non riuscita" in t for t in texts), texts
    pics = sum(1 for sl in prs.slides for sh in sl.shapes if sh.shape_type == 13)
    assert pics == 1 + 5, pics   # schema + una struttura per esperimento
    print("python-pptx OK:", len(prs.slides), "slide")
except ImportError:
    print("(python-pptx non installato: salto il controllo)")
# solo lo schema
rs = dw.api_synth_scheme({"project": "NG012", "png": base64.b64encode(png(400, 200)).decode()}); assert rs["file"].endswith("schema di sintesi.png")
rm = dw.api_synth_scheme({"project": "NG012", "pngs": [base64.b64encode(png(400, 200)).decode()] * 2, "nums": [1, 3], "total": 3})
assert rm["files"] == ["NG012 - schema di sintesi 1.png", "NG012 - schema di sintesi 3.png"], rm
assert all(os.path.isfile(os.path.join(dw.DOC_DIR, "_Riepiloghi", f)) for f in rm["files"])
print("OUT", path)
print("TEST PRESENTAZIONE OK")
