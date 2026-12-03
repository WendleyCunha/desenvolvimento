"""Notificação "relatório recebido": texto e tempo editáveis em Ajustes, com {primeiro_nome}/{mes}/{protocolo}."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_empresas as T  # noqa: E402,F401
from test_empresas import entrar, hub  # noqa: E402,F401  (fixture)


def test_aviso_padrao_e_editado(hub):
    import relatorios_publico
    import secretaria
    c = hub()
    relatorios_publico._envios.clear()
    secretaria.BASE.cfg = {**secretaria.CONFIG_PADRAO}
    r = c.post("/api/relatorios-publico/enviar", json={"nome": "Carla Souza Lima", "participou": True}).json()
    a = r["aviso"]
    assert a["ligado"] is True and a["segundos"] == 3
    assert "Carla" in a["texto"] and r["mes"] in a["texto"]
    assert c.get("/api/relatorios-publico/info").json()["aviso_recebido"] is True

    secretaria.BASE.cfg["aviso_recebido"] = {"ligado": True, "titulo": "Chegou!", "texto": "{nome} · {protocolo}", "segundos": 7}
    relatorios_publico._envios.clear()
    r = c.post("/api/relatorios-publico/enviar", json={"nome": "Joao Souza Lima", "participou": True}).json()
    assert r["aviso"] == {"ligado": True, "titulo": "Chegou!", "texto": f"Joao Souza Lima · {r['protocolo']}", "segundos": 7}

    secretaria.BASE.cfg["aviso_recebido"] = {"ligado": False}
    assert c.get("/api/relatorios-publico/info").json()["aviso_recebido"] is False
