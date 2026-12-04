"""Lila › Ajustes do app: status configuráveis, horário, robô, cupons, acompanhamento."""
import copy
from datetime import datetime
from zoneinfo import ZoneInfo

import lila_ajustes as AJ


def _c(**mud):
    c = copy.deepcopy(AJ.PADRAO)
    for caminho, v in mud.items():
        a, b = caminho.split("__")
        c[a][b] = v
    return c


def test_status_desligado_cai_no_anterior():
    c = _c()
    for s in c["status"]:
        if s["chave"] in ("confeccao", "prova"):
            s["ativo"] = False
    st = AJ.status_cliente({"etapa": 2, "data_confeccao": "2020-01-01"}, c)
    assert st["chave"] == "efetuado" and st["total"] == 3 and st["trilha"][0].startswith("Pedido efetuado")
    assert AJ.status_cliente({"etapa": 3}, c)["texto"].startswith("Envio para entrega")


def test_efetuado_antes_da_confeccao():
    c = _c()
    assert AJ.status_cliente({"etapa": 1, "data_confeccao": "2999-01-01"}, c)["chave"] == "efetuado"
    assert AJ.status_cliente({"etapa": 1, "data_confeccao": "2000-01-01"}, c)["chave"] == "confeccao"


def test_horario():
    c = _c()
    sp = ZoneInfo("America/Sao_Paulo")
    assert AJ.aberto_agora(c, datetime(2026, 12, 2, 10, 0, tzinfo=sp))          # quarta 10h
    assert not AJ.aberto_agora(c, datetime(2026, 12, 2, 20, 0, tzinfo=sp))
    assert not AJ.aberto_agora(c, datetime(2026, 12, 6, 10, 0, tzinfo=sp))      # domingo
    assert "seg–sex 09:00–18:00" in AJ.texto_horario(c) and "sáb 09:00–13:00" in AJ.texto_horario(c)
    c["horario"]["ativo"] = False
    assert AJ.aberto_agora(c, datetime(2026, 12, 6, 23, 0, tzinfo=sp))


def test_faq_sem_acento():
    c = _c()
    assert "valores" in AJ.resposta_faq("Oi, qual o PRECO do vestido?", c)
    assert AJ.resposta_faq("bom dia", c) is None
    c["bot"]["faq_ativo"] = False
    assert AJ.resposta_faq("preço", c) is None


def test_cupom_validade_usos_e_soma(monkeypatch):
    c = _c()
    c["cupons"]["lista"] = [{"codigo": "NATAL15", "pct": 15, "validade": "2999-12-31", "ativo": True, "max_usos": 2, "usos": 1},
                            {"codigo": "VELHO", "pct": 50, "validade": "2000-01-01", "ativo": True, "max_usos": 0, "usos": 0}]
    assert AJ.cupom("natal15", c)["pct"] == 15 and AJ.cupom("VELHO", c) is None
    assert AJ.desconto_final(10, AJ.cupom("NATAL15", c), c) == 15
    c["cupons"]["somar_com_bio"] = True
    assert AJ.desconto_final(10, AJ.cupom("NATAL15", c), c) == 25
    c["cupons"]["lista"][0]["usos"] = 2
    assert AJ.cupom("NATAL15", c) is None


def test_robo_boas_vindas_uma_vez(monkeypatch):
    c = _c(horario__ativo=False)
    monkeypatch.setattr(AJ, "cfg", lambda: c)
    p = {"nome": "Ana Paula", "mensagens": [{"de": "cliente", "canal": "app", "texto": "oi"}]}
    r = AJ.respostas_robo(p, "oi", "app")
    assert [t for t, _ in r] == ["boas_vindas"] and "Ana" in r[0][1]
    p["mensagens"].append({"de": "lila", "canal": "app", "auto": "boas_vindas", "texto": "…"})
    assert AJ.respostas_robo(p, "quanto custa?", "app")[0][0] == "faq"


def test_token_acompanhamento():
    tk = AJ.token_acomp("enc123")
    assert AJ.ler_acomp(tk) == "enc123" and AJ.ler_acomp("enc123.xxxxxxxxxx") is None


def test_salvar_normaliza(monkeypatch):
    salvo = {}
    import atelier

    class B:
        cfg = {}

        def cfg_set(self, k, v):
            salvo[k] = v
    monkeypatch.setattr(atelier, "BASE", B())
    c = AJ.salvar({"bio": {"desconto_pct": 300}, "app": {"acesso": "hack"}, "status": [{"chave": x["chave"], "ativo": False} for x in AJ.PADRAO["status"]],
                   "horario": {"dias": {"seg": ["10:00", "09:00"], "dom": ["08:00", "12:00"]}},
                   "cupons": {"lista": [{"codigo": "a b-1", "pct": 5}, {"codigo": "AB1", "pct": 9}]}})
    assert c["bio"]["desconto_pct"] == 90 and c["app"]["acesso"] == "codigo" and c["status"][0]["ativo"]
    assert c["horario"]["dias"]["seg"] is None and c["horario"]["dias"]["dom"] == ["08:00", "12:00"]
    assert [x["codigo"] for x in c["cupons"]["lista"]] == ["AB1"] and salvo["desconto_bio_pct"] == "90"


def test_patch_so_muda_o_que_foi_mexido():
    salvo = copy.deepcopy(AJ.PADRAO)
    salvo["app"]["chat"] = False                       # desligado em outro aparelho
    out = AJ._aplicar(copy.deepcopy(salvo), {"app": {"mostrar_valores": False}, "horario": {"dias": {"dom": ["10:00", "12:00"]}}})
    assert out["app"]["chat"] is False and out["app"]["mostrar_valores"] is False
    assert out["horario"]["dias"]["dom"] == ["10:00", "12:00"] and out["horario"]["dias"]["seg"] == ["09:00", "18:00"]
