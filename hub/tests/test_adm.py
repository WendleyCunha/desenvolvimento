"""ADM: demandas a terceiros (prazo, resposta no prazo, ranking, PDF, e-mail, lembrete), serviço no ERP/WROUTER e ponte com o CX."""
import os
import sys
import time

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["ADM_SEM_VIGIA"] = "1"

import acesso  # noqa: E402
import adm as D  # noqa: E402
import banco  # noqa: E402
import erp as E  # noqa: E402
import tickets as T  # noqa: E402
import wlogistica as W  # noqa: E402
from test_cliente_app import FakeDB  # noqa: E402


class Tudo(dict):
    def get(self, k, d=None):
        return True


@pytest.fixture()
def t(monkeypatch):
    fake = FakeDB()
    monkeypatch.setenv("FIRESTORE_CREDS", "teste")
    monkeypatch.delenv("FIRESTORE_CREDS_TICKETS", raising=False)
    monkeypatch.setattr(banco, "db", lambda: fake)
    monkeypatch.setattr(banco, "thread", lambda alvo, *a, **k: alvo(*a, **k))   # tudo síncrono no teste
    E.ST.pronto = True
    E.ST.config = {**E.CONFIG_PADRAO, "seq": {"pedido": 10, "carga": 0}}
    E.ST.dados = {k: {} for k in E.COLS}
    E.ST.dados["produtos"] = {"pux": {"nome": "Kit puxadores", "sku": "PUX1"}, "p1": {"nome": "Colchão Casal", "sku": "CC1"}}
    E.ST.dados["saldos"] = {"pux": {"disponivel": 10}, "p1": {"disponivel": 5}}
    E.ST.dados["parceiros"] = {
        "c1": {"tipo": "cliente", "nome": "Maria Souza", "codigo": "M22W63", "telefone": "11 9999-0000",
               "endereco": {"logradouro": "Rua A", "numero": "10", "bairro": "Centro", "cidade": "SP", "uf": "SP"}},
        "f1": {"tipo": "fornecedor", "nome": "Fábrica Sono Bom", "email": "fabrica@sonobom.com.br", "ativo": True},
        "v1": {"tipo": "veiculo", "nome": "Motoboy Zé", "placa": "MOTO01", "ativo": True},
    }
    E.ST.dados["pedidos"] = {"ped1": {"numero": 1, "status": "entregue", "tipo": "venda", "cliente_id": "c1", "cliente_nome": "Maria Souza",
                                      "itens": [{"produto_id": "p1", "qtd": 1, "preco": 1500}], "pendentes": [], "historico": [], "tentativas": []}}
    D.ST.pronto = True
    D.ST.demandas = {}
    D.ST.config = {**D.CONFIG_PADRAO, "tipos": [dict(x) for x in D.TIPOS_PADRAO]}
    D.ST.conta = {}
    D._tokens.clear()
    T.BASE.cont = {}
    T.BASE.t_completa = T.BASE.t_inc = time.time() + 3600
    T.BASE.cfg_cache = {"motivos_central": {"ticket": T.MOTIVOS_PADRAO}, "departamentos": {"lista": T.DEPARTAMENTOS_PADRAO},
                        "tickets_hub": {}, "usuarios": {"ana": {"nome": "Ana CX", "depto": "CX"}}}
    T.BASE.t_cfg = time.time() + 3600
    monkeypatch.setattr(acesso, "exigir_usuario", lambda request: {"login": "ana", "nome": "Ana CX"})
    monkeypatch.setattr(acesso, "obter_esquema", lambda slug: {"acoes": {}, "campos": {}})
    monkeypatch.setattr(acesso, "permissoes", lambda u, slug, esq: {"acoes": Tudo(), "campos": {}})
    app = FastAPI()
    for r in (D.router, E.router, T.router, W.router):
        app.include_router(r)
    return TestClient(app)


def nova(t, **k):
    corpo = {"tipo": "laudo", "cliente_id": "c1", "pedido_id": "ped1", "terceiro_id": "f1", **k}
    r = t.post("/api/adm/demandas", json=corpo)
    assert r.status_code == 200, r.text
    return r.json()["demanda"]


def test_criar_olha_a_base_e_prazo_padrao(t):
    d = nova(t)
    assert d["codigo"] == "DEM-1" and d["status"] == "aberta" and d["terceiro_email"] == "fabrica@sonobom.com.br"
    assert d["cliente_codigo"] == "M22W63" and d["pedido_numero"] == 1 and "Colchão Casal" in d["produto"], "cliente, pedido e produto vêm do ERP"
    assert d["prazo"] == D._mais_dias(D.hoje(), 5), "prazo padrão do tipo Laudo = 5 dias"
    assert d["situacao"] == "no_prazo"
    pdf = t.get(f"/api/adm/demandas/{d['id']}/pdf")
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"
    busca = t.get("/api/adm/busca/clientes", params={"q": "m22w"}).json()["clientes"]
    assert busca and busca[0]["id"] == "c1" and busca[0]["pedidos"][0]["numero"] == 1


def test_resposta_no_prazo_fora_do_prazo_e_ranking(t):
    a = nova(t)
    t.post(f"/api/adm/demandas/{a['id']}/marcar-enviada", json={"via": "telefone"})
    r = t.post(f"/api/adm/demandas/{a['id']}/resposta", json={"texto": "Técnico vai dia 12", "via": "telefone"}).json()["demanda"]
    assert r["status"] == "respondida" and r["no_prazo"] is True and r["situacao"] == "respondida_no_prazo"
    b = nova(t, prazo=D._mais_dias(D.hoje(), -2))   # já nasce vencida (ex.: prazo combinado antes)
    t.post(f"/api/adm/demandas/{b['id']}/marcar-enviada", json={})
    assert t.get(f"/api/adm/demandas/{b['id']}").json()["situacao"] == "vencida"
    e = t.get("/api/adm/estado").json()
    assert e["indicadores"]["vencidas"] == 1 and e["indicadores"]["respondidas"] == 1
    rk = e["ranking"][0]
    assert rk["nome"] == "Fábrica Sono Bom" and rk["enviadas"] == 2 and rk["no_prazo"] == 1 and rk["vencidas_agora"] == 1 and rk["pct_no_prazo"] == 50
    c = t.post(f"/api/adm/demandas/{b['id']}/resposta", json={"texto": "atrasei"}).json()["demanda"]
    assert c["no_prazo"] is False, "respondeu depois do prazo: conta como atrasado"
    fim = t.post(f"/api/adm/demandas/{a['id']}/concluir", json={"resultado": "sucesso", "texto": "procedente"}).json()["demanda"]
    assert fim["status"] == "concluida" and fim["resultado"] == "sucesso"
    assert t.post(f"/api/adm/demandas/{a['id']}/concluir", json={"resultado": "sucesso"}).status_code == 409


def test_servico_vira_ponto_e_baixa_atualiza_a_demanda(t):
    d = nova(t, tipo="montagem")
    r = t.post(f"/api/adm/demandas/{d['id']}/servico", json={"data": D._mais_dias(D.hoje(), 1), "janela": "Manhã"})
    assert r.status_code == 200, r.text
    pid = r.json()["pedido"]["id"]
    ped = E.ST.dados["pedidos"][pid]
    assert ped["tipo"] == "servico" and ped["servico_tipo"] == "montagem" and ped["status"] == "agendado" and not ped["itens"]
    assert ped["demanda_id"] == d["id"]
    # carga só de serviço: nada a conferir no armazém (liberada sozinha) e sai sem mexer no estoque
    cid = t.post("/api/erp/cargas", json={"pedidos": [pid], "veiculo_id": "v1", "data": D._mais_dias(D.hoje(), 1)}).json()["carga_id"]
    assert W.status_de(E.ST.dados["cargas"][cid]) == "liberada"
    assert t.post(f"/api/erp/cargas/{cid}/sair").status_code == 200
    # FALHOU (qualquer motivo) → reagendar; a demanda registra sozinha
    assert t.post(f"/api/erp/cargas/{cid}/baixa", json={"pedido_id": pid, "resultado": "recusado", "motivo": "Cliente ausente"}).status_code == 200
    assert E.ST.dados["pedidos"][pid]["status"] == "reagendar", "serviço que falhou volta para reagendar (não vira recusa)"
    hist = " ".join(h["evento"] for h in D.ST.demandas[d["id"]]["hist"])
    assert "FALHOU" in hist and "saiu para o cliente" in hist
    assert t.get(f"/api/adm/demandas/{d['id']}").json()["servico"]["situacao"] == "Falhou · reagendar"


def test_servico_com_item_baixa_o_estoque_no_sucesso(t):
    u = {"login": "ana", "nome": "Ana"}
    with E.ST.trava:
        tx = E.Tx(u)
        ped = E._novo_pedido(tx, u, {"campos": {}}, {"tipo": "servico", "servico_tipo": "brinde", "cliente_id": "c1", "confirmar": True,
                                                   "itens": [{"produto_id": "pux", "qtd": 2, "preco": 0}]})
        tx.commit()
    assert E.ST.dados["saldos"]["pux"]["reservado"] == 2
    with pytest.raises(HTTPException):
        with E.ST.trava:
            E._novo_pedido(E.Tx(u), u, {"campos": {}}, {"tipo": "venda", "cliente_id": "c1", "itens": []})   # venda sem item continua proibida
    t.post(f"/api/erp/pedidos/{ped['id']}/acao", json={"acao": "agendar", "data": D.hoje()})
    cid = t.post("/api/erp/cargas", json={"pedidos": [ped["id"]], "veiculo_id": "v1", "data": D.hoje()}).json()["carga_id"]
    E.ST.config["wlog"] = {"exigir": False}
    assert t.post(f"/api/erp/cargas/{cid}/sair").status_code == 200
    assert t.post(f"/api/erp/cargas/{cid}/baixa", json={"pedido_id": ped["id"], "resultado": "entregue", "recebedor": "Maria"}).status_code == 200
    assert E.ST.dados["saldos"]["pux"]["entregue"] == 2 and E.ST.dados["pedidos"][ped["id"]]["status"] == "entregue"
    assert "SUCESSO" in E.ST.dados["pedidos"][ped["id"]]["historico"][-1]["evento"]


def test_email_envio_resposta_na_conversa_e_lembrete(t, monkeypatch):
    D.ST.conta = {"email": "wendleytablet@gmail.com", "refresh": "r"}
    enviados = []

    def falso_enviar(para, assunto, texto, anexos=None, cc="", thread_id="", **k):
        enviados.append({"para": para, "assunto": assunto, "anexos": [a[0] for a in anexos or []], "thread": thread_id})
        return {"id": f"m{len(enviados)}", "threadId": thread_id or "th1"}
    monkeypatch.setattr(D, "gmail_enviar", falso_enviar)
    d = nova(t, enviar=True, prazo=D._mais_dias(D.hoje(), 1))
    assert d["status"] == "aguardando" and enviados[0]["para"] == "fabrica@sonobom.com.br"
    assert enviados[0]["assunto"].startswith("[DEM-1]") and enviados[0]["anexos"] == ["DEM-1.pdf"]
    # lembrete: vence amanhã → 1 lembrete na mesma conversa (e não repete no mesmo dia)
    assert D.lembretes() == 1 and enviados[-1]["thread"] == "th1" and "Lembrete" in enviados[-1]["assunto"]
    assert D.lembretes() == 0
    # resposta do terceiro chega na conversa do Gmail
    import base64
    corpo = base64.urlsafe_b64encode("Laudo procedente, pode trocar.\n\nEm seg, Ana escreveu:\n> pedido".encode()).decode()
    conversa = {"messages": [{"id": "m1", "labelIds": ["SENT"]},
                             {"id": "x9", "threadId": "th1", "labelIds": ["INBOX", "UNREAD"], "internalDate": "0",
                              "payload": {"headers": [{"name": "From", "value": "Fábrica <fabrica@sonobom.com.br>"}, {"name": "Subject", "value": "Re: [DEM-1] Laudo"},
                                                      {"name": "Date", "value": "Mon, 1 Dec 2025 10:00:00 -0300"}],
                                          "mimeType": "text/plain", "body": {"data": corpo}}}]}
    monkeypatch.setattr(D, "_gmail", lambda metodo, caminho, **k: conversa if caminho.startswith("/threads/") else {})
    assert D.sincronizar(forcar=True) == 1
    v = t.get(f"/api/adm/demandas/{d['id']}").json()
    assert v["status"] == "respondida" and v["respostas"][0]["texto"] == "Laudo procedente, pode trocar.", "só o texto novo (sem o e-mail citado)"
    assert D.sincronizar(forcar=True) == 0, "a mesma resposta não entra duas vezes"


def test_cx_aciona_terceiro_e_cada_passo_vai_para_o_ticket(t):
    tid = T.criar_solicitacao({"assunto": "Colchão afundou", "descricao": "afundou", "cliente_codigo": "M22W63", "cliente_nome": "Maria Souza",
                               "motivo_pai": "Pedido", "motivo_filho": "Defeito", "departamento": "CX", "erp_pedido_id": "ped1"},
                              {"nome": "Ana CX", "usuario": "ana"})
    base = t.get("/api/tickets/terceiros").json()
    assert any(x["id"] == "f1" for x in base["terceiros"]) and base["tipos"][0]["id"] == "laudo"
    r = t.post(f"/api/tickets/ticket/{tid.replace('#', '%23')}/terceiro", json={"tipo": "laudo", "terceiro_id": "f1"})
    assert r.status_code == 200, r.text
    did = r.json()["demanda"]["id"]
    dem = D.ST.demandas[did]
    assert dem["ticket_id"] == tid and dem["pedido_id"] == "ped1" and dem["cliente_id"] == "c1", "o ticket já leva cliente e pedido"
    t.post(f"/api/adm/demandas/{did}/prazo", json={"prazo": D._mais_dias(D.hoje(), 9), "motivo": "fábrica pediu"})
    cid, sid = T.decompor(tid)
    s = next(x for x in T.BASE.cont[cid]["solicitacoes"] if x["sid"] == sid)
    textos = " | ".join(c["texto"] for c in s["comentarios"])
    assert "DEM-1 aberta" in textos and "prazo do terceiro passou" in textos
    assert s["demandas_ext"][0]["numero"] == 1
    det = t.get(f"/api/tickets/cliente/{cid}").json()
    assert det["solicitacoes"][0]["demandas_ext"][0]["id"] == did
