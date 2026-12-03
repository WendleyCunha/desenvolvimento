"""Lila › área da cliente (fase 2): código + WhatsApp, pedidos dela e conversa com o atelier."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import atelier
import banco
import lila_cliente as LC
import lila_vitrine as V
from test_lila_vitrine import _Base


@pytest.fixture
def cli(monkeypatch):
    b = _Base()
    b.d["clientes"] = {"c1": {"id": "c1", "nome": "Ana Paula", "telefone": "(11) 98888-7777"}}
    b.d["encomendas"] = {"e1": {"id": "e1", "cliente": "Ana Paula", "peca": "Vestido sereia", "etapa": 2, "valor_total": 900, "valor_recebido": 300,
                                "data_prova": "2026-12-10", "data_entrega": "2027-01-05", "custo_interno": 123, "observacoes": "interno"},
                         "e2": {"id": "e2", "cliente": "Outra Pessoa", "peca": "Saia", "valor_total": 100, "valor_recebido": 0}}
    monkeypatch.setattr(atelier, "BASE", b)
    monkeypatch.setattr(banco, "configurado", lambda: True)
    monkeypatch.setattr(V, "salvar_foto", lambda tipo, mime, dados: "fotoX")
    monkeypatch.setattr(atelier, "_ctx", lambda *a, **k: ({"login": "t"}, {"acoes": {"pedidos": True}}))
    V._envios.clear(); LC._tent.clear()
    import copy
    import lila_ajustes as AJ
    conf = copy.deepcopy(AJ.PADRAO); conf["horario"]["ativo"] = False; conf["bot"]["boas_vindas_ativo"] = False; conf["bot"]["faq_ativo"] = False
    monkeypatch.setattr(AJ, "cfg", lambda: conf)
    app = FastAPI(); app.include_router(V.router); app.include_router(LC.router)
    return TestClient(app), b


def test_pedido_da_bio_ja_entra_e_conversa(cli):
    c, b = cli
    r = c.post("/api/lila-publico/pedido", json={"nome": "Bia Souza", "whatsapp": "11977776666", "modelo_id": "m1"})
    cod = r.json()["codigo"]
    assert len(cod) == 6 and LC.COOKIE in r.cookies
    eu = c.get("/api/lila-cliente/eu").json()
    assert eu["primeiro_nome"] == "Bia" and eu["pedido_bio"]["modelo"] == "Sereia" and eu["mensagens"][0]["texto"].startswith("Quero o modelo Sereia")
    assert c.post("/api/lila-cliente/mensagem", json={"texto": "Oi! Posso mudar a cor?", "req": "a1"}).status_code == 200
    assert c.post("/api/lila-cliente/mensagem", json={"texto": "Oi! Posso mudar a cor?", "req": "a1"}).json()["repetida"]   # reenvio não duplica
    p = b.lista("prospects")[0]
    assert [m["texto"] for m in p["mensagens"]][-1] == "Oi! Posso mudar a cor?" and len(p["mensagens"]) == 2 and p["lido"] is False


def test_atelier_responde_pelo_app_e_cliente_ve(cli):
    c, b = cli
    c.post("/api/lila-publico/pedido", json={"nome": "Bia Souza", "whatsapp": "11977776666", "modelo_id": "m1"})
    pid = b.lista("prospects")[0]["id"]
    assert c.post(f"/api/atelier/prospects/{pid}/mensagem", json={"canal": "app", "texto": "Pode sim 💛"}).status_code == 200
    eu = c.get("/api/lila-cliente/eu").json()
    assert eu["mensagens"][-1] == {"de": "lila", "texto": "Pode sim 💛", "em": eu["mensagens"][-1]["em"], "fotos": []} and eu["nao_lidas"] == 1
    c.post("/api/lila-cliente/visto")
    assert c.get("/api/lila-cliente/eu").json()["nao_lidas"] == 0


def test_cliente_antiga_convidada_ve_so_os_pedidos_dela(cli):
    c, b = cli
    r = c.post("/api/atelier/prospects-convidar-cliente", json={"cliente_id": "c1"}).json()
    assert "Minha área" in r["texto"] and r["whatsapp"].startswith("https://wa.me/5511988887777")
    c.cookies.clear()
    assert c.get("/api/lila-cliente/eu").status_code == 401
    assert c.post("/api/lila-cliente/entrar", json={"whatsapp": "11988887777", "codigo": "ZZZZZZ"}).status_code == 401
    assert c.post("/api/lila-cliente/entrar", json={"whatsapp": "(11) 98888-7777", "codigo": r["codigo"].lower()}).status_code == 200
    peds = c.get("/api/lila-cliente/eu").json()["pedidos"]
    assert [x["peca"] for x in peds] == ["Vestido sereia"] and peds[0]["saldo"] == 600 and peds[0]["prova"] == "2026-12-10"
    assert peds[0]["etapa_txt"] == "Pronto para a prova 👗" and peds[0]["etapa"] == 3 and peds[0]["etapas"] == 5
    assert "custo_interno" not in peds[0] and "observacoes" not in peds[0]


def test_trocar_codigo_derruba_a_sessao(cli):
    c, b = cli
    r = c.post("/api/atelier/prospects-convidar-cliente", json={"cliente_id": "c1"}).json()
    c.post("/api/lila-cliente/entrar", json={"whatsapp": "11988887777", "codigo": r["codigo"]})
    assert c.get("/api/lila-cliente/eu").status_code == 200
    c.post(f"/api/atelier/prospects/{r['pid']}/novo-codigo")
    assert c.get("/api/lila-cliente/eu").status_code == 401


def test_instagram_nao_aparece_no_app(cli):
    c, b = cli
    pid = b.add("prospects", {"nome": "X", "telefone": "11955554444", "codigo": "ABCDEF", "ig_id": "9",
                              "mensagens": [{"de": "cliente", "canal": "instagram", "texto": "dm", "em": "2026-12-01T10:00:00+00:00"}]})
    c.post("/api/lila-cliente/entrar", json={"whatsapp": "11955554444", "codigo": "ABCDEF"})
    assert c.get("/api/lila-cliente/eu").json()["mensagens"] == []


def test_token_de_cliente_nao_vale_no_hub():
    import acesso
    tk = LC.gerar_token("p1", "ABCDEF")
    assert LC.ler_token(tk)["p"] == "p1"
    assert not acesso.ler_token(tk) if hasattr(acesso, "ler_token") else True


def test_conversa_direta_sem_codigo(cli, monkeypatch):
    import lila_ajustes as AJ
    c, b = cli
    conf = AJ.cfg(); conf["horario"]["ativo"] = True
    monkeypatch.setattr(AJ, "aberto_agora", lambda cc=None: False)
    r = c.post("/api/lila-cliente/iniciar", json={})
    assert r.status_code == 200 and r.json()["novo"] is True and LC.COOKIE in r.cookies
    eu = c.get("/api/lila-cliente/eu").json()
    assert eu["visitante"] is True and eu["mensagens"] and "fora" in [m.get("auto") for m in b.d["prospects"][next(iter(b.d["prospects"]))]["mensagens"]], \
        "abriu a conversa → já recebe o aviso de fora do horário"
    assert c.post("/api/lila-cliente/iniciar", json={}).json()["novo"] is False, "abrir de novo não cria outro contato"
    assert c.post("/api/lila-cliente/mensagem", json={"texto": "Oi, quero um vestido", "req": "v1"}).status_code == 200
    p = next(iter(b.d["prospects"].values()))
    assert p["visitante"] is False and p["lido"] is False, "escreveu → aparece nas Conversas do atelier"
