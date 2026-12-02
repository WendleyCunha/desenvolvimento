"""Lila › Financeiro: visão por período e projeção separando andamento × inadimplência."""
from datetime import date

import atelier_regras as R

HOJE = date(2026, 12, 2)
ENCS = [
    {"id": "a", "valor_total": 500, "valor_recebido": 100, "data_entrega": "2026-11-20"},   # vencido 400
    {"id": "b", "valor_total": 300, "valor_recebido": 0, "data_entrega": "2026-12-15"},     # andamento dez 300
    {"id": "c", "valor_total": 200, "valor_recebido": 0, "data_entrega": "2027-01-10"},     # andamento jan 200
    {"id": "d", "valor_total": 900, "valor_recebido": 0, "valor_abatido": 900, "data_entrega": "2026-10-01"},  # perdoado
]
FECHS = [{"mes": "2026-11", "fechado": 1, "saldo_final": 1000}]


def test_saldo_desconta_abatido():
    assert R.saldo_pendente(ENCS[3]) == 0
    assert R.saldo_pendente({"valor_total": 100, "valor_recebido": 30, "valor_abatido": 20}) == 50


def test_projecao_separa_inadimplencia_no_mes_atual():
    p = R.projecao(ENCS, [], FECHS, [], HOJE, "2026-12")
    assert p["receber_andamento"] == 300 and p["receber_inadimplencia"] == 400 and p["receber"] == 700
    assert p["saldo_fim"] == 1700 and [x["id"] for x in p["inadimplentes"]] == ["a"]


def test_projecao_mes_seguinte_carrega_inadimplencia_uma_vez():
    p = R.projecao(ENCS, [], FECHS, [], HOJE, "2027-01")
    assert p["receber_inadimplencia"] == 0 and p["receber_andamento"] == 200
    assert p["saldo_fim"] == 1000 + 300 + 400 + 200


def test_visao_por_periodo():
    receb = [{"valor": 100, "data": "2026-03-01"}, {"valor": 50, "data": "2026-08-01"}, {"valor": 70, "data": "2025-12-01"}]
    v = R.visao_geral(ENCS, receb, [], [], {}, HOJE, "ano")
    assert v["receita_total"] == 150 and v["periodo_rotulo"] == "Ano de 2026"
    assert R.visao_geral(ENCS, receb, [], [], {}, HOJE, "semestre")["receita_total"] == 50
    assert R.visao_geral(ENCS, receb, [], [], {}, HOJE, "tudo")["receita_total"] == 220
