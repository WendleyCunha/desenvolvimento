"""Passagens + Secretário + Relatórios num banco próprio (TEOCRACIA_BANCO=novo)."""
import banco
import main


def test_desligado_usa_o_de_sempre(monkeypatch):
    monkeypatch.setattr(banco, "db", lambda: "sempre")
    monkeypatch.setattr(banco, "flag_teocracia", lambda forcar=False: {"ligado": False})
    monkeypatch.setenv("FIRESTORE_CREDS_TEOCRACIA", "{x}")
    assert not banco.teocracia_proprio()
    assert banco.db_teocracia() == "sempre"
    monkeypatch.setattr(banco, "flag_teocracia", lambda forcar=False: {"ligado": True})
    monkeypatch.delenv("FIRESTORE_CREDS_TEOCRACIA", raising=False)
    assert not banco.teocracia_proprio()          # sem chave não liga, mesmo com o botão ligado


def test_botao_liga(monkeypatch):
    monkeypatch.setenv("FIRESTORE_CREDS_TEOCRACIA", "{x}")
    monkeypatch.setattr(banco, "flag_teocracia", lambda forcar=False: {"ligado": True})
    assert banco.teocracia_proprio()


def test_guardas_de_apagar(monkeypatch):
    import pytest
    monkeypatch.setenv("FIRESTORE_CREDS_TEOCRACIA", "{x}")
    monkeypatch.setattr(banco, "flag_teocracia", lambda forcar=False: {"ligado": True})
    monkeypatch.setitem(banco._teo, "pronto", False)
    with pytest.raises(banco.SemBanco):
        banco.apagar_teocracia("antigo", "principal")     # cópia não conferida: não apaga o antigo
    with pytest.raises(banco.SemBanco):
        banco.apagar_teocracia("novo", "principal")       # o novo está em uso: não apaga
    monkeypatch.setattr(banco, "flag_teocracia", lambda forcar=False: {"ligado": False})
    with pytest.raises(banco.SemBanco):
        banco.apagar_teocracia("antigo", "principal")     # desligado: o antigo é o que está em uso


def test_base_colecao():
    assert banco._base_colecao("e_loja__membros_v2") == "membros_v2"
    assert banco._base_colecao("eventos") == "eventos"


def test_rotas_livres(monkeypatch):
    monkeypatch.setattr(banco, "lila_no_banco_novo", lambda: False)
    monkeypatch.setattr(banco, "nucleo_proprio", lambda: True)
    monkeypatch.setattr(banco, "teocracia_proprio", lambda: False)
    assert not main._livre_sem_cota("/api/secretaria/config")
    monkeypatch.setattr(banco, "teocracia_proprio", lambda: True)
    for p in ("/api/secretaria/config", "/m/secretaria", "/api/passagens/eventos", "/m/passagens",
              "/relatorios/", "/api/relatorios-publico/enviar", "/loja/relatorios/", "/loja/api/relatorios-publico/info"):
        assert main._livre_sem_cota(p), p
    for p in ("/api/tickets/x", "/m/tickets", "/api/wrouter/x"):
        assert not main._livre_sem_cota(p), p


class _Doc:
    def __init__(self, i, d): self.id, self._d = i, d
    def to_dict(self): return self._d


def test_copia_com_subcolecoes():
    # banco falso em memória: {caminho_da_colecao: {id: dados}}
    class Cli:
        def __init__(self, dados): self.dados = dados
        def batch(self):
            cli = self
            class L:
                def set(self, ref, d): cli.dados.setdefault(ref.col, {})[ref.id] = d
                def commit(self, timeout=None): pass
            return L()
        def collection(self, nome): return Col(self, nome)
        def collections(self): return [Col(self, n) for n in self.dados if "/" not in n]
    class Ref:
        def __init__(self, cli, col, i): self.cli, self.col, self.id = cli, col, i
        def collection(self, n): return Col(self.cli, f"{self.col}/{self.id}/{n}")
        def collections(self):
            pre = f"{self.col}/{self.id}/"
            return [Col(self.cli, n) for n in self.cli.dados if n.startswith(pre) and "/" not in n[len(pre):]]
    class Col:
        def __init__(self, cli, nome): self._client, self.nome, self.id = cli, nome, nome.split("/")[-1]
        def stream(self, timeout=None): return [_Doc(i, d) for i, d in self._client.dados.get(self.nome, {}).items()]
        def document(self, i): return Ref(self._client, self.nome, i)
        def list_documents(self):
            ids = set(self._client.dados.get(self.nome, {}))
            pre = self.nome + "/"
            ids |= {n[len(pre):].split("/")[0] for n in self._client.dados if n.startswith(pre)}
            return [Ref(self._client, self.nome, i) for i in sorted(ids)]
    velho = Cli({"congregacoes": {}, "congregacoes/parque_alianca/config": {"secretaria": {"a": 1}},
                 "membros_v2": {"m1": {"n": "A"}}, "e_x__eventos": {"ev": {"s": "ativo"}},
                 "e_x__eventos/ev/passageiros": {"p1": {"nome": "B"}}, "tickets": {"t": {}}})
    novo = Cli({})
    nomes = [c.id for c in velho.collections() if banco._base_colecao(c.id) in banco.COLECOES_TEOCRACIA]
    assert sorted(nomes) == ["congregacoes", "e_x__eventos", "membros_v2"]   # tickets fica
    conta = {}
    for n in nomes:
        banco._copiar_arvore(velho.collection(n), novo.collection(n), conta)
    assert novo.dados["congregacoes/parque_alianca/config"] == {"secretaria": {"a": 1}}
    assert novo.dados["e_x__eventos/ev/passageiros"] == {"p1": {"nome": "B"}}
    assert novo.dados["membros_v2"] == {"m1": {"n": "A"}}
    assert "tickets" not in novo.dados
