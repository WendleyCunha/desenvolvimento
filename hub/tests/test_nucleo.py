"""Núcleo (login, usuários, empresas) fora do banco de sempre: a tela inicial e a Lila continuam quando a cota acaba."""
import main
import banco


def test_rotas_livres(monkeypatch):
    monkeypatch.setattr(banco, "lila_no_banco_novo", lambda: True)
    monkeypatch.setattr(banco, "nucleo_proprio", lambda: False)
    assert main._livre_sem_cota("/api/lila-publico/vitrine")
    assert not main._livre_sem_cota("/api/atelier/estado")      # painel precisa de login (núcleo ainda no banco de sempre)
    assert not main._livre_sem_cota("/")
    monkeypatch.setattr(banco, "nucleo_proprio", lambda: True)
    for p in ("/", "/login", "/api/auth/entrar", "/api/modulos", "/api/atelier/estado", "/m/lila-closet"):
        assert main._livre_sem_cota(p), p
    for p in ("/api/secretaria/config", "/m/secretaria", "/api/tickets/x"):
        assert not main._livre_sem_cota(p), p


def test_modo(monkeypatch):
    monkeypatch.delenv("NUCLEO_BANCO", raising=False)
    assert banco.nucleo_modo() == ""
    monkeypatch.setenv("NUCLEO_BANCO", "lila")
    monkeypatch.setenv("FIRESTORE_CREDS_LILA", "{x}")
    assert banco.nucleo_modo() == "lila"
    monkeypatch.setenv("NUCLEO_BANCO", "novo")
    monkeypatch.delenv("FIRESTORE_CREDS_NUCLEO", raising=False)
    assert banco.nucleo_modo() == ""
