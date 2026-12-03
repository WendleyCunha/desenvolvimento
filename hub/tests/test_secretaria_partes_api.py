"""Partes pela API: selo FAZ PARTE, mês montado sozinho ao abrir, troca de pessoa e catálogo."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_empresas as T  # noqa: E402
from test_empresas import entrar, hub  # noqa: E402,F401


def test_partes_fluxo(hub):
    import secretaria
    import secretaria_partes as P
    P.esquecer()
    c = entrar(hub(), "chefe", "senha-forte")
    for i in range(8):
        T.DB[(secretaria.COL_MEMBROS, f"Irmao {i}")] = {"nome_oficial": f"Irmao {i}", "categoria": "PUBLICADOR", "genero": "Masculino", "status": "Ativo"}
        T.DB[(secretaria.COL_MEMBROS, f"Irma {i}")] = {"nome_oficial": f"Irma {i}", "categoria": "PUBLICADOR", "genero": "Feminino", "status": "Ativo"}
    secretaria.BASE.membros = None
    secretaria.BASE.cfg = {**secretaria.CONFIG_PADRAO, "dia_meio": 2, "dia_fim": 6}
    r = c.get("/api/secretaria/partes").json()
    assert r["dados"] is None and r["faz_parte"] == 0, "sem selo, nada é montado"
    ids = [m["id"] for m in r["membros"]]
    assert c.put("/api/secretaria/partes/config", json={"membros": {i: {"faz": True} for i in ids}}).status_code == 200
    r = c.get("/api/secretaria/partes").json()
    assert r["faz_parte"] == 16 and r["dados"] and r["dados"]["gerado_por"] == "automático", "mês atual montado sozinho"
    reu = r["dados"]["reunioes"][0]
    it = next(x for x in reu["itens"] if x["titular"])
    assert it["titular_nome"]
    t = c.put(f"/api/secretaria/partes/{r['mes']}/designacao", json={"data": reu["data"], "item_id": it["id"], "papel": "titular", "membro_id": ""}).json()
    novo = next(x for x in t["dados"]["reunioes"][0]["itens"] if x["id"] == it["id"])
    assert novo["titular"] == "" and t["dados"]["editado"] is True, "troca à mão (deixar vago)"
    cat = [dict(x, ativa=x["id"] in ("leitura", "conversas")) for x in r["catalogo"]]
    assert c.put("/api/secretaria/partes/config", json={"catalogo": cat}).status_code == 200
    g = c.post(f"/api/secretaria/partes/{r['mes']}/gerar").json()
    partes = {x["parte_id"] for rr in g["dados"]["reunioes"] for x in rr["itens"]}
    assert partes <= {"leitura", "conversas"}, "gerar de novo usa só as partes ativas"
    if os.environ.get("DUMP_PARTES"):
        base = c.get("/api/secretaria/base").json()
        c.put("/api/secretaria/partes/config", json={"catalogo": r["catalogo"]})
        c.post(f"/api/secretaria/partes/{r['mes']}/gerar")
        Path(os.environ["DUMP_PARTES"]).write_text(json.dumps({"base": base, "partes": c.get("/api/secretaria/partes").json(),
                                                              "html": c.get("/m/secretaria").text}, ensure_ascii=False, default=str))
