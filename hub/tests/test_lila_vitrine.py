"""Lila › vitrine da bio (plano B) e webhook do Instagram (plano A)."""
import hashlib
import hmac
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import atelier
import banco
import lila_vitrine as V


class _Base:
    def __init__(self):
        self.d = {"prospects": {}, "catalogo": {"m1": {"id": "m1", "titulo": "Sereia", "preco": 800, "foto_id": "f1", "ativo": True}}}
        self.cfg = {"desconto_bio_pct": "15", "telefone": "(11) 94600-6761"}
        self.n = 0

    def lista(self, k):
        return [dict(v) for v in self.d.get(k, {}).values()]

    def get(self, k, i):
        v = self.d.get(k, {}).get(i)
        return dict(v) if v else None

    def add(self, k, dados):
        self.n += 1
        i = f"id{self.n:04d}xyz"
        self.d.setdefault(k, {})[i] = {**dados, "id": i}
        return i

    def upd(self, k, i, dados):
        self.d[k][i] = {**self.d[k][i], **dados}

    def carregar(self):
        pass


@pytest.fixture
def cli(monkeypatch):
    b = _Base()
    monkeypatch.setattr(atelier, "BASE", b)
    monkeypatch.setattr(banco, "configurado", lambda: True)
    monkeypatch.setattr(V, "salvar_foto", lambda tipo, mime, dados: "fotoX")
    monkeypatch.setenv("IG_VERIFY_TOKEN", "segredo-verif")
    monkeypatch.setenv("IG_APP_SECRET", "chave-app")
    monkeypatch.delenv("IG_ACCESS_TOKEN", raising=False)
    V._envios.clear()
    app = FastAPI(); app.include_router(V.router)
    return TestClient(app), b


def test_vitrine_mostra_modelo_e_desconto(cli):
    c, _ = cli
    d = c.get("/api/lila-publico/vitrine").json()
    assert d["perfil"]["desconto_pct"] == 15 and d["perfil"]["whatsapp"] == "5511946006761"
    assert d["modelos"][0]["titulo"] == "Sereia" and d["modelos"][0]["foto"] == "/api/lila-publico/foto/f1"


def test_pedido_da_bio_vira_prospect(cli):
    c, b = cli
    r = c.post("/api/lila-publico/pedido", json={"nome": "Ana Paula", "whatsapp": "(11) 98888-7777", "modelo_id": "m1", "data_evento": "2027-03-10"})
    assert r.status_code == 200 and r.json()["desconto_pct"] == 15
    p = b.lista("prospects")[0]
    assert p["origem"] == "bio" and p["etapa"] == "novo" and p["modelo_titulo"] == "Sereia" and p["telefone"] == "11988887777"


def test_pedido_sem_modelo_e_sem_foto_recusa(cli):
    c, _ = cli
    assert c.post("/api/lila-publico/pedido", json={"nome": "Ana", "whatsapp": "11988887777"}).status_code == 422


def test_pedido_com_foto(cli):
    c, b = cli
    foto = "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQ=="
    assert c.post("/api/lila-publico/pedido", json={"nome": "Bia Lima", "whatsapp": "11977776666", "foto": foto}).status_code == 200
    assert b.lista("prospects")[0]["foto_id"] == "fotoX"


def test_webhook_verificacao(cli):
    c, _ = cli
    ok = c.get("/api/lila-publico/instagram/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "segredo-verif", "hub.challenge": "123"})
    assert ok.status_code == 200 and ok.text == "123"
    assert c.get("/api/lila-publico/instagram/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "x", "hub.challenge": "1"}).status_code == 403


def _assinado(corpo: dict):
    raw = json.dumps(corpo).encode()
    return raw, {"x-hub-signature-256": "sha256=" + hmac.new(b"chave-app", raw, hashlib.sha256).hexdigest(), "content-type": "application/json"}


def _dm(sender, texto, eco=False):
    return {"object": "instagram", "entry": [{"id": "999", "time": 1, "messaging": [
        {"sender": {"id": sender}, "recipient": {"id": "999"}, "timestamp": 1764670000000,
         "message": {"mid": "m-" + texto, "text": texto, **({"is_echo": True} if eco else {})}}]}]}


def test_webhook_recusa_sem_assinatura(cli):
    c, _ = cli
    assert c.post("/api/lila-publico/instagram/webhook", json=_dm("111", "oi")).status_code == 403


def test_webhook_dm_vira_prospect_e_agrupa_conversa(cli):
    c, b = cli
    for t in ("Oi, quero um vestido", "Pra março"):
        raw, h = _assinado(_dm("17841400000001234", t))
        assert c.post("/api/lila-publico/instagram/webhook", content=raw, headers=h).status_code == 200
    raw, h = _assinado(_dm("17841400000001234", "eco da lila", eco=True))
    c.post("/api/lila-publico/instagram/webhook", content=raw, headers=h)
    ps = b.lista("prospects")
    assert len(ps) == 1
    p = ps[0]
    assert p["origem"] == "instagram" and p["ig_id"] == "17841400000001234" and p["nome"].endswith("1234")
    assert [m["texto"] for m in p["mensagens"]] == ["Oi, quero um vestido", "Pra março"] and p["etapa"] == "novo" and p["lido"] is False


def test_extrair_mensagens_com_foto():
    ev = _dm("5", "")
    ev["entry"][0]["messaging"][0]["message"]["attachments"] = [{"type": "image", "payload": {"url": "https://cdn/x.jpg"}}]
    m = V.extrair_mensagens(ev)
    assert m[0]["fotos"] == ["https://cdn/x.jpg"] and m[0]["de"] == "5"
