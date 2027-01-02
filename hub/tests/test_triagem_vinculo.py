"""Triagem: nome com erro de digitação, sugestões e aprendizado do vínculo."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_empresas as T  # noqa: E402,F401
from test_empresas import entrar, hub  # noqa: E402,F401  (fixture)
import secretaria_regras as R  # noqa: E402

NOMES = ["Miriam de Souza Oliveira", "Wendley Leite Cunha", "Maria Almeida Nunes Couto", "Paula Souza Reis", "Mirian Costa Prado", "Josefa Santos Araujo"]


def test_erro_de_digitacao_vincula():
    assert R.achar_membro("Mirima Oliveira", NOMES) == "Miriam de Souza Oliveira"
    assert R.achar_membro("mirima olivera", NOMES) == "Miriam de Souza Oliveira"
    assert R.achar_membro("Wendlei Cunha", NOMES) == "Wendley Leite Cunha"
    assert R.achar_membro("Josefa Araújo", NOMES) == "Josefa Santos Araujo"


def test_na_duvida_fica_na_triagem():
    dois = NOMES + ["Miriam Alves Oliveira"]
    assert R.achar_por_digitacao("Mirima Oliveira", dois) is None
    assert set(R.sugestoes("Mirima Oliveira", dois)[:2]) == {"Miriam de Souza Oliveira", "Miriam Alves Oliveira"}
    assert R.achar_membro("Paulo Reis", NOMES) is None      # Paulo não é Paula
    assert R.achar_membro("Fulano de Tal", NOMES) is None
    assert R.achar_membro("Oliveira", ["Miriam de Souza Oliveira"]) != "x"
    assert R.sugestoes("", NOMES) == [] and R.sugestoes("Zzzz Qqqq", NOMES) == []


def test_aprende_ao_vincular(hub):
    import relatorios_publico
    import secretaria
    c = hub()
    entrar(c, "chefe", "senha-forte")
    secretaria.BASE.atualizar()
    for n in ("Ana Teste Alfa", "Beto Teste Gama"):
        secretaria.BASE.gravar_membro(n, {"nome_oficial": n, "categoria": "PUBLICADOR"})
    relatorios_publico._envios.clear()
    membros = [m["id"] for m in c.get("/api/secretaria/base").json()["membros"] if " Teste " in m["id"]]
    alvo = membros[0]
    envia = lambda: c.post("/api/relatorios-publico/enviar", json={"nome": "Dona Xuxuzinha Zyk", "participou": True})   # noqa: E731
    assert envia().status_code == 200
    tri = [t for t in c.get("/api/secretaria/base").json()["triagem"] if t["nome_enviado"] == "Dona Xuxuzinha Zyk"]
    assert len(tri) == 1 and "sugestoes" in tri[0]
    assert secretaria.membro_certo("Dona Xuxuzinha Zyk") is None
    r = c.put(f"/api/secretaria/relatorios/{tri[0]['id']}", json={"membro_id": alvo, "aprender": True})
    assert r.status_code == 200, r.text
    relatorios_publico._envios.clear()
    envia()
    b = c.get("/api/secretaria/base").json()
    assert not [t for t in b["triagem"] if t["nome_enviado"] == "Dona Xuxuzinha Zyk"]
    assert secretaria.membro_certo("dona xuxuzinha  zyk") == alvo
    # mudou de ideia: vincular a outra pessoa tira o nome da primeira
    if len(membros) > 1:
        secretaria.BASE.aprender_nome("Dona Xuxuzinha Zyk", membros[1])
        assert secretaria.membro_certo("Dona Xuxuzinha Zyk") == membros[1]
    # só o primeiro nome não é aprendido
    secretaria.BASE.aprender_nome("Maria", alvo)
    assert "maria" not in secretaria.BASE.apelidos()
