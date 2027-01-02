"""Partes › vínculos, pessoa sem ficha, liberação do mês, confirmação pelo app (passe e link pessoal), marcação à mão e avisos."""
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_empresas as T  # noqa: E402
from test_empresas import entrar, hub  # noqa: E402,F401

B = "/api/secretaria/partes"
PUB = "/api/relatorios-publico/designacoes"


def _semana(seg):
    it = lambda i, s, n, t, nomes: {"id": i, "secao": s, "num": n, "titulo": t, "min": 5, "nomes": nomes}  # noqa: E731
    return {"inicio": seg.isoformat(), "periodo": "TESTE", "leitura": "EZEQUIEL 1", "canticos": ["1", "2", "3"], "itens": [
        it("presidente", "abertura", 0, "Presidente", ["Irmao A"]), it("parte-3", "tesouros", 3, "Leitura da Bíblia", ["Zeno"]),
        it("parte-4", "ministerio", 4, "Iniciando conversas", ["Irma C", "Zelia"]), it("parte-5", "ministerio", 5, "Cultivando o interesse", ["Zelia", "Irma C"])]}


def test_fluxo(hub, monkeypatch):
    import promocoes
    import relatorios_lembretes as L
    import relatorios_publico
    import secretaria
    import secretaria_partes as P
    import secretaria_regras as R
    P.esquecer(); relatorios_publico.limpar_cache(); L._esquecer()
    c, pub = entrar(hub(), "chefe", "senha-forte"), hub()
    for n, g in [(f"Irmao {x} Silva", "Masculino") for x in "ABDE"] + [(f"Irma {x} Souza", "Feminino") for x in "CK"]:
        T.DB[(secretaria.COL_MEMBROS, n)] = {"nome_oficial": n, "categoria": "PUBLICADOR", "genero": g, "status": "Ativo"}
    secretaria.BASE.membros = None
    secretaria.BASE.cfg = {**secretaria.CONFIG_PADRAO, "dia_meio": 2, "dia_fim": 6}
    hoje = datetime.now(R.FUSO).date()
    seg = hoje - timedelta(days=hoje.weekday()) + timedelta(days=7)
    data = (seg + timedelta(days=2)).isoformat(); ch = data[:7]
    a = c.post(f"{B}/apostila/aplicar", json={"semanas": [_semana(seg)], "nomes": {"irmao a": "Irmao A Silva"}, "publicar": False})
    assert a.status_code == 200, a.text

    # ── vincular
    v = {x["chave"]: x for x in c.get(f"{B}/vinculos").json()["nomes"]}
    assert v["irmao a"]["pessoa"] == "Irmao A Silva" and v["zeno"]["membro_id"] == "" and v["irma c"]["candidatos"][0]["id"] == "Irma C Souza"
    assert len(v["zelia"]["onde"]) == 2
    r = c.put(f"{B}/vinculos", json={"chave": "irma c", "membro_id": "Irma C Souza"}).json()
    assert r["partes"] == 2, "o mesmo nome é ligado em todas as partes"
    assert c.put(f"{B}/vinculos", json={"chave": "zeno", "novo": {"nome": "Zeno Teste", "genero": ""}}).status_code == 422
    c.put(f"{B}/vinculos", json={"chave": "zeno", "novo": {"nome": "Zeno Teste", "genero": "Masculino"}})
    assert c.put(f"{B}/vinculos", json={"chave": "zelia", "novo": {"nome": "zeno teste", "genero": "Feminino"}}).status_code == 409
    assert c.put(f"{B}/vinculos", json={"chave": "zelia", "membro_id": "inventado"}).status_code == 404
    zeno = P.config()["nomes_pdf"]["zeno"]
    assert zeno.startswith("av-") and zeno not in secretaria.BASE.membros and (secretaria.COL_MEMBROS, zeno) not in T.DB, "não vira publicador"
    p = c.get(f"{B}?mes={ch}").json()
    assert next(m for m in p["membros"] if m["id"] == zeno)["avulso"] and zeno not in c.get("/api/secretaria/base").text
    it = next(i for r_ in p["dados"]["reunioes"] if r_["data"] == data for i in r_["itens"] if i["id"] == "ap-parte-3")
    assert it["titular_nome"] == "Zeno Teste"

    # ── não liberado: ninguém vê
    passe_a, link = L.passe("Irmao A Silva"), c.post(f"{B}/pessoa/link", json={"id": zeno}).json()["caminho"]
    assert link.startswith("/relatorios/#d="); passe_z = link.split("#d=")[1]
    assert pub.post(PUB, json={"passes": [passe_a, passe_z]}).json()["pessoas"][0]["itens"] == []
    assert c.put(f"{B}/{ch}/liberar", json={"liberado": True}).json()["dados"]["liberado"] is True
    r = pub.post(PUB, json={"passes": [passe_a, passe_z, "lixo", passe_a[:-2] + "xx"], "abriu": True}).json()["pessoas"]
    assert [x["nome"] for x in r] == ["Irmao A Silva", "Zeno Teste"] and [len(x["itens"]) for x in r] == [1, 1]
    est = lambda: {(x["item_id"], x["papel"]): x for x in c.get(f"{B}/confirmacoes").json()["itens"]}  # noqa: E731
    assert est()[("ap-parte-3", "titular")]["estado"] == "visto" and est()[("ap-parte-4", "titular")]["estado"] == ""
    assert c.get(f"{B}/confirmacoes").json()["sem_vinculo"] == 2

    # ── confirmar: só a própria
    ida, idz = r[0]["itens"][0]["id"], r[1]["itens"][0]["id"]
    assert pub.post(PUB + "/responder", json={"passe": passe_a, "id": idz, "resposta": "sim"}).status_code == 404
    assert pub.post(PUB + "/responder", json={"passe": "x.y", "id": idz, "resposta": "sim"}).status_code == 403
    assert pub.post(PUB + "/responder", json={"passe": passe_z, "id": idz, "resposta": "sim"}).status_code == 200
    assert pub.post(PUB + "/responder", json={"passe": passe_a, "id": ida, "resposta": "nao"}).status_code == 200
    assert est()[("ap-parte-3", "titular")]["por"] == "app" and est()[("ap-presidente", "titular")]["estado"] == "nao"
    # à mão
    assert c.put(f"{B}/confirmacoes", json={"data": data, "item_id": "ap-parte-4", "papel": "titular", "pessoa": "Irma C Souza", "estado": "sim"}).status_code == 200
    assert est()[("ap-parte-4", "titular")]["estado"] == "sim" and est()[("ap-parte-4", "titular")]["por"] not in ("", "app")
    # trocou a pessoa: a resposta antiga não vale
    d = c.put(f"{B}/{ch}/designacao", json={"data": data, "item_id": "ap-presidente", "papel": "titular", "membro_id": "Irmao B Silva"}).json()["dados"]
    assert next(i for r_ in d["reunioes"] for i in r_["itens"] if i["id"] == "ap-presidente")["titular_resp"] == ""

    # ── avisos: só quem falta responder, e quem não tem app volta na lista
    T.DB[(L.COL, "aparelho-da-irma-c")] = {"sub": {"endpoint": "https://x"}, "membros": ["Irma C Souza", "Irmao A Silva"]}
    mandados = []
    monkeypatch.setattr(promocoes, "enviar_push", lambda sub, d_, **k: mandados.append(d_) or "ok")
    a = c.post(f"{B}/confirmacoes/avisar", json={}).json()
    assert a["avisados"] == ["Irma C Souza"] and a["sem_app"] == ["Irmao B Silva"] and len(mandados) == 1
    assert mandados[0]["url"].endswith("#designacoes") and est()[("ap-parte-5", "ajudante")]["avisado"]

    # ── tirar a pessoa: o link para de valer, o nome fica no que já foi montado; sem entrar, nada
    assert c.delete(f"{B}/pessoa/{zeno}").status_code == 200
    assert pub.post(PUB, json={"passes": [passe_z]}).json()["pessoas"] == []
    p = c.get(f"{B}?mes={ch}").json()
    assert zeno not in [m["id"] for m in p["membros"]] and "Zeno Teste" in str(p["dados"])
    for m, u in (("get", "vinculos"), ("get", "confirmacoes"), ("put", "vinculos"), ("post", "pessoa/link"), ("post", "confirmacoes/avisar"), ("put", f"{ch}/liberar")):
        assert getattr(pub, m)(f"{B}/{u}").status_code == 401, u
    P.esquecer(); relatorios_publico.limpar_cache(); L._esquecer()
