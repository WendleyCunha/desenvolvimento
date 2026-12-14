"""Portal dos terceiros + posicionamento de entrega pela transportadora (WROUTER → ADM → portal → histórico do cliente)."""
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["WROUTER_GEO"] = "0"
os.environ["ADM_SEM_VIGIA"] = "1"

import adm as D  # noqa: E402
import banco  # noqa: E402
import erp as E  # noqa: E402
import portal_terceiros as PT  # noqa: E402
import wrouter as R  # noqa: E402
from test_wrouter import entrar, t as _t_wrouter  # noqa: E402,F401
import test_wrouter  # noqa: E402

FOTO = test_wrouter.FOTO


@pytest.fixture()
def t(monkeypatch, _t_wrouter):
    monkeypatch.setattr(banco, "thread", lambda alvo, *a, **k: alvo(*a, **k))
    E.ST.dados["parceiros"]["tr1"] = {"tipo": "transportadora", "nome": "KYODAI", "ativo": True}
    E.ST.dados["parceiros"]["tr2"] = {"tipo": "transportadora", "nome": "ITIBAN", "ativo": True}
    E.ST.dados["parceiros"]["v1"]["transportadora_id"] = "tr1"
    E.ST.dados["parceiros"]["v9"] = {"tipo": "veiculo", "nome": "Outro", "placa": "ZZZ9Z99", "transportadora_id": "tr2", "ativo": True}
    D.ST.pronto = True
    D.ST.demandas = {}
    D.ST.config = {**D.CONFIG_PADRAO, "tipos": [dict(x) for x in D.TIPOS_PADRAO]}
    D.ST.conta = {}
    PT.USR.d = None
    PT._falhas.clear()
    _t_wrouter.include_router(D.router)
    _t_wrouter.include_router(PT.router)
    return _t_wrouter


def portal(t, login="ana.kyodai"):
    c = TestClient(t)
    r = c.post("/api/terceiros/login", json={"login": login, "senha": PT.SENHA_INICIAL})
    assert r.status_code == 200 and r.json()["trocar_senha"], r.text
    assert c.get("/api/terceiros/demandas").status_code == 403, "precisa trocar a senha inicial"
    assert c.post("/api/terceiros/senha", json={"nova": "senha-nova-1", "repetir": "senha-nova-1"}).status_code == 200
    return c


def test_posicionamento_ponta_a_ponta_e_troca_de_caminhao(t):
    pq, cid = test_wrouter.montar(t)
    # sem acesso ao portal: a pendência nasce no ADM, mas avisa
    r = pq.post("/api/wrouter/posicionamento", json={"escopo": "carga", "carga_id": cid, "prazo_hora": "23:59"})
    assert r.status_code == 200 and "portal" in r.json()["aviso"], r.text
    # libera o acesso (ADM › Terceiros › Portal) — um login por pessoa
    r = pq.post("/api/adm/terceiros/tr1/portal", json={"login": "Ana.Kyodai", "nome": "Ana"})
    assert r.status_code == 200 and r.json()["usuario"]["login"] == "ana.kyodai", r.text
    assert pq.post("/api/adm/terceiros/tr1/portal", json={"login": "ana.kyodai"}).status_code == 409
    # entrega por entrega
    r = pq.post("/api/wrouter/posicionamento", json={"escopo": "entrega", "carga_id": cid, "pids": ["ped1"], "texto": "Cadê o pedido 1?"})
    assert r.status_code == 200 and not r.json()["aviso"], r.text
    pos = r.json()["posicionamento"]
    assert pos["canal"] == "portal" and pos["status"] == "aguardando" and pos["n_itens"] == 1 and pos["prazo"] == D.hoje(), "prazo do tipo = mesmo dia"
    did = pos["id"]
    assert D.ST.demandas[did]["pedido_id"] == "ped1" and D.ST.demandas[did]["terceiro_nome"] == "KYODAI"
    assert any("[ADM]" in h["evento"] and h.get("interno") for h in E.ST.dados["pedidos"]["ped1"]["historico"]), "abertura no histórico do cliente"
    # portal: só a transportadora dona vê
    c = portal(t)
    lst = c.get("/api/terceiros/demandas").json()
    assert {x["id"] for x in lst["demandas"]} >= {did} and lst["kpi"]["sem_ciente"] >= 1
    assert c.post(f"/api/terceiros/demandas/{did}/ciente").status_code == 200
    d = c.get(f"/api/terceiros/demandas/{did}").json()
    assert d["ciente_em"] and d["itens"][0]["numero"] == 1 and d["itens"][0]["placa"] == "ABC1D23"
    r = c.post(f"/api/terceiros/demandas/{did}/responder", json={"itens": [{"pid": "ped1", "texto": "Chega às 15h, motorista no trânsito"}]})
    assert r.status_code == 200, r.text
    dm = D.ST.demandas[did]
    assert dm["status"] == "respondida" and dm["no_prazo"] and dm["itens"][0]["respostas"][0]["por"] == "Ana"
    h = [x["evento"] for x in E.ST.dados["pedidos"]["ped1"]["historico"]]
    assert any("Chega às 15h" in x and "KYODAI (Ana)" in x for x in h), "a resposta é nota interna no pedido do cliente"
    assert not any("Chega às 15h" in x["evento"] for x in E.ST.dados["pedidos"]["ped2"]["historico"]), "só no pedido da parada"
    assert any("Posicionamento" in x["acao"] for x in E.ST.dados["cargas"][cid]["rota"]["hist"]), "aparece no Ao vivo da carga"
    # ADM escreve pelo portal; o terceiro vê
    assert pq.post(f"/api/adm/demandas/{did}/portal-msg", json={"texto": "Obrigado, confirme quando entregar"}).status_code == 200
    assert c.get("/api/terceiros/demandas").json()["demandas"][0]["nao_lidas"] >= 0
    assert any(m["dir"] == "out" for m in c.get(f"/api/terceiros/demandas/{did}").json()["conversa"])
    # outra transportadora não vê nada
    pq.post("/api/adm/terceiros/tr2/portal", json={"login": "joao.itiban"})
    c2 = portal(t, "joao.itiban")
    assert c2.get("/api/terceiros/demandas").json()["demandas"] == []
    assert c2.get(f"/api/terceiros/demandas/{did}").status_code == 404
    assert c2.get("/api/terceiros/cargas").json()["cargas"] == []
    # TROCA DE CAMINHÃO: o motorista entrega o ped1 com a placa antiga…
    mot = TestClient(t)
    entrar(mot)
    mot.post(f"/api/wrouter/app/cargas/{cid}/saida", json={})
    r = mot.post(f"/api/wrouter/app/cargas/{cid}/pedido/ped1", json={"desfecho": "entregue", "palavra": "SOL42", "foto": FOTO})
    assert r.status_code == 200, r.text
    assert E.ST.dados["cargas"][cid]["rota"]["pedidos"]["ped1"]["placa"] == "ABC1D23", "quem executou fica na baixa"
    # …e a transportadora troca o caminhão: placa nova assume só as pendentes
    assert c2.post(f"/api/terceiros/cargas/{cid}/veiculo", json={"placa": "NOV1A23", "nome": "Zé", "motivo": "x"}).status_code == 404, "carga de outra"
    assert c.post(f"/api/terceiros/cargas/{cid}/veiculo", json={"placa": "ZZZ9Z99", "motivo": "quebrou"}).status_code == 409, "placa de outra empresa"
    assert c.post(f"/api/terceiros/cargas/{cid}/veiculo", json={"placa": "NOV1A23", "nome": "Zé"}).status_code == 400, "motivo obrigatório"
    r = c.post(f"/api/terceiros/cargas/{cid}/veiculo", json={"placa": "nov-1a23", "nome": "Zé Caminhão", "motivo": "caminhão quebrou"})
    assert r.status_code == 200, r.text
    car = E.ST.dados["cargas"][cid]
    tr = car["trocas_veiculo"][-1]
    assert R.placa_da_carga(car) == "NOV1A23" and tr["de_placa"] == "ABC1D23" and tr["assumidas"] == ["ped2"] and tr["ja_feitas"] == ["ped1"]
    assert R.motorista_da_carga(car)["nome"] == "Zé Caminhão"
    assert mot.get("/api/wrouter/app/cargas").json()["cargas"] == [], "a placa antiga perde a visualização"
    assert any("assumida pela placa NOV1A23" in x["evento"] for x in E.ST.dados["pedidos"]["ped2"]["historico"])
    assert not any("assumida" in x["evento"] for x in E.ST.dados["pedidos"]["ped1"]["historico"]), "a já entregue continua com quem fez"
    nv = next(k for k, v in E.ST.dados["parceiros"].items() if v.get("placa") == "NOV1A23")
    assert E.ST.dados["parceiros"][nv]["transportadora_id"] == "tr1"
    # GERAL: todas as cargas da transportadora no dia; WROUTER lista tudo
    r = pq.post("/api/wrouter/posicionamento", json={"escopo": "geral", "transportadora_id": "tr1", "data": E.hoje()})
    assert r.status_code == 200 and r.json()["posicionamento"]["n_itens"] == 2, r.text
    pn = pq.get("/api/wrouter/transportadoras").json()
    assert pn["cargas"][0]["transportadora_id"] == "tr1" and len(pn["posicionamentos"]) == 3
    assert any(x["ultima"].startswith("Chega às 15h") for p in pn["posicionamentos"] for x in p["itens"])
    # ADM: ranking conta o portal; concluir encerra no portal
    assert pq.post(f"/api/adm/demandas/{did}/concluir", json={"resultado": "sucesso"}).status_code == 200
    assert c.post(f"/api/terceiros/demandas/{did}/responder", json={"texto": "oi"}).status_code == 409
    rk = next(x for x in D.ranking() if x["terceiro_id"] == "tr1")
    assert rk["no_prazo"] == 1
    # desativar o acesso derruba a sessão
    assert pq.put("/api/adm/terceiros/tr1/portal/ana.kyodai", json={"ativo": False}).status_code == 200
    assert c.get("/api/terceiros/demandas").status_code == 401


def test_prazo_com_hora_e_tipo_fixo():
    D.ST.config = {**D.CONFIG_PADRAO, "tipos": [{"id": "laudo", "nome": "Laudo", "prazo_dias": 5}]}
    assert any(x["id"] == "posicionamento" for x in D.tipos()), "o tipo do sistema não some ao editar os tipos"
    d = {"prazo": "2026-12-14", "prazo_hora": "15:00"}
    assert D.dentro_do_prazo(d, "2026-12-14T14:59:00") and not D.dentro_do_prazo(d, "2026-12-14T15:01:00")
    assert D.dentro_do_prazo(d, "2026-12-13T23:00:00") and not D.dentro_do_prazo(d, "2026-12-15T08:00:00")
