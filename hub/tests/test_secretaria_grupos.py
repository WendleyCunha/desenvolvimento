"""Grupos de campo: o código (id) tem que ser único — código repetido misturava Cohab e Rosas no filtro."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_empresas as T  # noqa: E402
from test_empresas import entrar, hub  # noqa: E402,F401  (fixture)


def test_codigo_repetido_fica_com_o_grupo_do_mesmo_nome():
    import secretaria
    g = secretaria.grupos_unicos([{"id": "rosas", "nome": "Cohab", "dirigente": "A"}, {"id": "engenho", "nome": "Engenho"},
                                  {"id": "rosas", "nome": "Rosas", "dirigente": "B"}, {"id": "marciano", "nome": "Marciano"}])
    assert [(x["id"], x["nome"]) for x in g] == [("cohab", "Cohab"), ("engenho", "Engenho"), ("rosas", "Rosas"), ("marciano", "Marciano")]
    assert len({x["id"] for x in g}) == 4


def test_codigos_existentes_nao_mudam_e_sem_codigo_ganha_um():
    import secretaria
    g = secretaria.grupos_unicos([{"id": "rosas", "nome": "Cohab"}, {"nome": "Rosas"}, {"nome": "Rosas"}])
    assert g[0]["id"] == "rosas"          # renomeado sem repetição: as fichas continuam nele
    assert [x["id"] for x in g[1:]] == ["rosas-2", "rosas-3"]   # grupo novo nunca "rouba" o código de outro


def test_salvar_ajustes_e_mover_de_grupo(hub):
    import secretaria
    chefe = entrar(hub(), "chefe", "senha-forte")
    r = chefe.put("/api/secretaria/config", json={"grupos": [{"id": "rosas", "nome": "Cohab"}, {"id": "rosas", "nome": "Rosas"}]})
    assert r.status_code == 200, r.text
    ids = [g["id"] for g in secretaria.BASE.config()["grupos"]]
    assert ids == ["cohab", "rosas"]
    for n in ("Ana Teste", "Bia Teste"):
        T.DB[(secretaria.COL_MEMBROS, n)] = {"nome_oficial": n, "categoria": "PUBLICADOR", "grupo": "rosas"}
    secretaria.BASE.membros = None
    r = chefe.post("/api/secretaria/membros-grupo", json={"ids": ["Ana Teste"], "grupo": "cohab"})
    assert r.status_code == 200 and r.json()["qtd"] == 1, r.text
    assert T.DB[(secretaria.COL_MEMBROS, "Ana Teste")]["grupo"] == "cohab"
    assert T.DB[(secretaria.COL_MEMBROS, "Bia Teste")]["grupo"] == "rosas"
    assert T.DB[(secretaria.COL_MEMBROS, "Ana Teste")]["nome_oficial"] == "Ana Teste"   # o resto da ficha fica
    assert chefe.post("/api/secretaria/membros-grupo", json={"ids": ["Ana Teste"], "grupo": "nao-existe"}).status_code == 400
