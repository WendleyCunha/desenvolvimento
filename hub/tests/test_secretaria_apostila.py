"""Apostila: nome curto → ficha, importação, sorteio só do apoio, Anúncios e permissões. (A leitura do PDF real é testada à parte:
a apostila tem direitos autorais e nomes de pessoas, por isso não fica no repositório.)"""
import base64
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_empresas as T  # noqa: E402
from test_empresas import entrar, hub  # noqa: E402,F401
import secretaria_apostila as AP  # noqa: E402


def test_nome_curto():
    m = {n: {"nome_oficial": n} for n in ("Ana Souza Prado", "Ana Nunes", "José Carlos Lima", "José Pereira Alves", "Bruno Oliveira", "Messias Rocha")}
    assert AP.candidatos("Ana P.", m) == ["Ana Souza Prado"] and AP.candidatos("Ana N.", m) == ["Ana Nunes"]
    assert AP.candidatos("Jose C", m) == ["José Carlos Lima"] and AP.candidatos("Jose Carlos", m) == ["José Carlos Lima"]
    assert AP.candidatos("Jose", m) == ["José Carlos Lima", "José Pereira Alves"], "na dúvida, a pessoa escolhe"
    assert AP.candidatos("Mesias", m) == ["Messias Rocha"] and AP.candidatos("Zeno", m) == [] and AP.candidatos(" . ", m) == []


def test_periodo():
    assert AP._inicio_semana("4-10 DE JANEIRO", 2027, 1) == date(2027, 1, 4)
    assert AP._inicio_semana("29 DE DEZEMBRO–4 DE JANEIRO", 2027, 11) == date(2027, 12, 27)
    assert AP._inicio_semana("28 DE DEZEMBRO-3 DE JANEIRO", 2027, 1) == date(2026, 12, 28)


def _semana(seg, extra=()):
    it = lambda i, s, n, t, nomes, m=5: {"id": i, "secao": s, "num": n, "titulo": t, "min": m, "nomes": list(nomes)}  # noqa: E731
    return {"inicio": seg.isoformat(), "periodo": "SEMANA DE TESTE", "leitura": "EZEQUIEL 1", "canticos": ["1", "2", "3"], "itens": [
        it("presidente", "abertura", 0, "Presidente", ["Irmao A"], 0), it("parte-3", "tesouros", 3, "Leitura da Bíblia", ["Irmao B"]),
        it("parte-4", "ministerio", 4, "Iniciando conversas", ["Irma C.", "Visitante"]), it("parte-8", "vida", 8, "Estudo bíblico de congregação", [])]}


def test_importa_publica_e_troca(hub):
    import relatorios_publico
    import secretaria
    import secretaria_partes as P
    P.esquecer(); relatorios_publico.limpar_cache()
    c = entrar(hub(), "chefe", "senha-forte")
    for g, n in [("Masculino", f"Irmao {x} Silva") for x in "ABDEFGHIJ"] + [("Feminino", f"Irma {x} Souza") for x in "CKLM"]:
        T.DB[(secretaria.COL_MEMBROS, n)] = {"nome_oficial": n, "categoria": "PUBLICADOR", "genero": g, "status": "Ativo"}
    secretaria.BASE.membros = None
    secretaria.BASE.cfg = {**secretaria.CONFIG_PADRAO, "dia_meio": 2, "dia_fim": 6}
    r = c.get("/api/secretaria/partes").json()
    c.put("/api/secretaria/partes/config", json={"membros": {m["id"]: {"faz": True} for m in r["membros"]}})
    hoje = date.fromisoformat(r["atual"] + "-01")
    import datetime as D
    import secretaria_regras as R
    agora = D.datetime.now(R.FUSO).date()
    seg = agora - timedelta(days=agora.weekday()) + timedelta(days=7)
    data = (seg + timedelta(days=2)).isoformat(); ch = data[:7]
    c.post(f"/api/secretaria/partes/{ch}/gerar")
    antes = c.get(f"/api/secretaria/partes?mes={ch}").json()["dados"]
    nomes = {"irmao a": "Irmao A Silva", "irmao b": "Irmao B Silva", "irma c": "Irma C Souza", "x": "não existe"}
    a = c.post("/api/secretaria/partes/apostila/aplicar", json={"semanas": [_semana(seg)], "nomes": nomes, "publicar": True})
    assert a.status_code == 200 and a.json()["publicado"], a.text
    p = c.get(f"/api/secretaria/partes?mes={ch}").json(); reu = {x["data"]: x for x in p["dados"]["reunioes"]}
    ap = [i for i in reu[data]["itens"] if i.get("origem") == "apostila"]; apoio = [i for i in reu[data]["itens"] if i["grupo"] == "apoio"]
    assert [i["titular_nome"] for i in ap] == ["Irmao A Silva", "Irmao B Silva", "Irma C Souza", ""] and ap[2]["ajudante_nome"] == "Visitante"
    assert ap[1]["parte_id"] == "leitura" and not [i for i in reu[data]["itens"] if i["grupo"] == "reuniao" and i.get("origem") != "apostila"]
    velho = {x["data"]: x for x in antes["reunioes"]}
    assert apoio == [i for i in velho[data]["itens"] if i["grupo"] == "apoio"], "o apoio já montado não muda"
    assert all(reu[d] == velho[d] for d in velho if d != data), "as outras reuniões não mudam"
    # público: nomes curtos, sem id nem nome completo
    pub = hub().get("/api/relatorios-publico/anuncios"); pg = pub.json()["anuncios"][0]
    assert pg["tipo"] == "programa" and pg["semanas"][0]["itens"][2]["nomes"] == ["Irma C.", "Visitante"] and "Silva" not in pub.text and "titular" not in pub.text
    # troca na tela aparece no app
    c.put(f"/api/secretaria/partes/{ch}/designacao", json={"data": data, "item_id": "ap-parte-3", "papel": "titular", "membro_id": "Irmao D Silva"})
    assert hub().get("/api/relatorios-publico/anuncios").json()["anuncios"][0]["semanas"][0]["itens"][1]["nomes"] == ["Irmao S."]
    # gerar de novo: a apostila fica, e o apoio não pega quem tem parte
    g = c.post(f"/api/secretaria/partes/{ch}/gerar").json()["dados"]; x = next(r for r in g["reunioes"] if r["data"] == data)
    com = {i.get(k) for i in x["itens"] if i.get("origem") for k in ("titular", "ajudante")} - {None, ""}
    assert len([i for i in x["itens"] if i.get("origem")]) == 4 and not com & {i["titular"] for i in x["itens"] if i["grupo"] == "apoio"} and x["programa"]["leitura"] == "EZEQUIEL 1"
    # importar de novo não duplica; tirar dos Anúncios não apaga
    c.post("/api/secretaria/partes/apostila/aplicar", json={"semanas": [_semana(seg)], "nomes": nomes, "publicar": False})
    d = c.get(f"/api/secretaria/partes?mes={ch}").json()["dados"]
    assert len([i for r_ in d["reunioes"] for i in r_["itens"] if i.get("origem")]) == 4 and P.config()["nomes_pdf"] == {k: v for k, v in nomes.items() if k != "x"}
    assert c.put("/api/secretaria/partes/apostila/publicar", json={"publicado": False}).status_code == 200
    assert hub().get("/api/relatorios-publico/anuncios").json()["anuncios"] == []
    # semana que já passou sai sozinha
    assert P._semanas_publicaveis(seg + timedelta(days=6)) and not P._semanas_publicaveis(seg + timedelta(days=7))
    # sem entrar não lê nem grava; arquivo errado é recusado
    assert hub().post("/api/secretaria/partes/apostila/aplicar", json={}).status_code == 401
    assert c.post("/api/secretaria/partes/apostila/ler", json={"base64": base64.b64encode(b"oi").decode()}).status_code == 422
    assert c.post("/api/secretaria/partes/apostila/ler", json={"base64": base64.b64encode(b"%PDF-1.4 lixo").decode()}).status_code == 422
    P.esquecer(); relatorios_publico.limpar_cache()
