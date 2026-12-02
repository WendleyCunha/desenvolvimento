"""Lila › ligar entrada já lançada a um pedido (Quitar/Parcial com conferência)."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import atelier


class _Base:
    def __init__(self):
        self.d = {"encomendas": {"p1": {"id": "p1", "valor_total": 540, "valor_recebido": 0},
                                 "p2": {"id": "p2", "valor_total": 100, "valor_recebido": 0}},
                  "recebimentos": {"r1": {"id": "r1", "valor": 270, "data": "2026-10-05", "encomenda_id": None, "categoria": "Outro"},
                                   "r2": {"id": "r2", "valor": 200, "data": "2026-11-05", "encomenda_id": None}}}

    def get(self, col, i):
        return self.d[col].get(i)

    def upd(self, col, i, mud):
        self.d[col][i].update(mud)


@pytest.fixture
def cli(monkeypatch):
    b = _Base()
    monkeypatch.setattr(atelier, "BASE", b)
    monkeypatch.setattr(atelier, "_ctx", lambda *a, **k: ({"login": "t"}, {}))
    monkeypatch.setattr(atelier, "_mes_fechado", lambda m: m == "2026-10")   # outubro fechado
    app = FastAPI(); app.include_router(atelier.router)
    return TestClient(app), b


def test_liga_mesmo_com_mes_fechado_e_soma_no_pedido(cli):
    c, b = cli
    r = c.put("/api/atelier/recebimentos/r1", json={"encomenda_id": "p1"})
    assert r.status_code == 200
    assert b.d["encomendas"]["p1"]["valor_recebido"] == 270
    assert b.d["recebimentos"]["r1"]["categoria"] == "Venda de peça"


def test_mudar_valor_em_mes_fechado_continua_bloqueado(cli):
    c, _ = cli
    assert c.put("/api/atelier/recebimentos/r1", json={"valor": 1}).status_code == 409


def test_nao_liga_acima_do_saldo(cli):
    c, b = cli
    assert c.put("/api/atelier/recebimentos/r2", json={"encomenda_id": "p2"}).status_code == 400
    assert b.d["encomendas"]["p2"]["valor_recebido"] == 0


def test_trocar_de_pedido_tira_do_antigo(cli):
    c, b = cli
    c.put("/api/atelier/recebimentos/r2", json={"encomenda_id": "p1"})
    assert b.d["encomendas"]["p1"]["valor_recebido"] == 200
    b.d["encomendas"]["p2"]["valor_total"] = 300
    c.put("/api/atelier/recebimentos/r2", json={"encomenda_id": "p2"})
    assert b.d["encomendas"]["p1"]["valor_recebido"] == 0 and b.d["encomendas"]["p2"]["valor_recebido"] == 200
    c.put("/api/atelier/recebimentos/r2", json={"encomenda_id": None})
    assert b.d["encomendas"]["p2"]["valor_recebido"] == 0


# ══ Inadimplência ══
def test_ja_lancado_soma_no_recebido_e_desfaz(cli):
    c, b = cli
    assert c.post("/api/atelier/inadimplencia/p1/baixa", json={"tipo": "ja_lancado"}).json()["valor"] == 540
    e = b.d["encomendas"]["p1"]
    assert e["valor_recebido"] == 540 and e["baixas_manuais"][0]["tipo"] == "ja_lancado"
    c.post("/api/atelier/inadimplencia/p1/desfazer")
    assert b.d["encomendas"]["p1"]["valor_recebido"] == 0 and b.d["encomendas"]["p1"]["baixas_manuais"] == []


def test_perdoar_so_entregue_ou_forcado(cli):
    c, b = cli
    b.d["encomendas"]["p1"]["etapa"] = 2
    assert c.post("/api/atelier/inadimplencia/p1/baixa", json={"tipo": "perdoada"}).status_code == 409
    b.d["encomendas"]["p1"]["etapa"] = 4
    assert c.post("/api/atelier/inadimplencia/p1/baixa", json={"tipo": "perdoada"}).status_code == 200
    e = b.d["encomendas"]["p1"]
    assert e["valor_abatido"] == 540 and e["valor_recebido"] == 0
    assert atelier.R.saldo_pendente(e) == 0
    assert c.post("/api/atelier/inadimplencia/p1/baixa", json={"tipo": "perdoada"}).status_code == 409   # nada mais a perdoar


def test_bloqueia_saldo_mes_anterior_como_entrada(cli):
    c, _ = cli
    r = c.post("/api/atelier/recebimentos", json={"valor": 375.91, "descricao": "Saldo mês anterior", "data": "2026-12-01"})
    assert r.status_code == 400 and "fechamento" in r.json()["detail"]
