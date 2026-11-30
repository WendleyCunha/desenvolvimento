"""
Monta o ZIP do Secretário local a partir do código do hub (sempre a versão atual da tela e das regras).
    python hub/local/montar_zip.py [saida.zip] [--dados dados-gerais.json]
"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

LOCAL = Path(__file__).resolve().parent
HUB = LOCAL.parent
RAIZ = "SecretarioLocal"

APP = {
    "servidor.py": LOCAL / "servidor.py",
    "banco.py": LOCAL / "banco_local.py",
    "acesso.py": LOCAL / "acesso_local.py",
    "relatorios_lembretes.py": LOCAL / "relatorios_lembretes_local.py",
    "requirements.txt": LOCAL / "requirements.txt",
    "governanca.py": HUB / "governanca.py",
    "secretaria.py": HUB / "secretaria.py",
    "secretaria_regras.py": HUB / "secretaria_regras.py",
    "secretaria_pdf.py": HUB / "secretaria_pdf.py",
    "relatorios_publico.py": HUB / "relatorios_publico.py",
    "recursos/s21_modelo.pdf": HUB / "recursos" / "s21_modelo.pdf",
    "modulos/secretaria.html": HUB / "modulos" / "secretaria.html",
    **{f"static/{n}": HUB / "static" / n for n in ("aurora.css", "aurora.js", "claro.css", "eduking.css", "retro.css")},
}


def montar(saida: Path, dados: Path | None = None) -> Path:
    with zipfile.ZipFile(saida, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(LOCAL / "Iniciar.bat", f"{RAIZ}/Iniciar.bat")
        z.write(LOCAL / "LEIA-ME.txt", f"{RAIZ}/LEIA-ME.txt")
        for destino, origem in APP.items():
            z.write(origem, f"{RAIZ}/app/{destino}")
        if dados:
            z.write(dados, f"{RAIZ}/dados/para-carregar/{dados.name}")
        else:
            z.writestr(f"{RAIZ}/dados/LEIA.txt", "Aqui ficam os dados do Secretário (secretario.db). Faça backup desta pasta.\r\n")
    return saida


if __name__ == "__main__":
    args = [a for a in sys.argv[1:]]
    dados = None
    if "--dados" in args:
        i = args.index("--dados")
        dados = Path(args[i + 1])
        del args[i:i + 2]
    print(montar(Path(args[0] if args else "SecretarioLocal.zip"), dados))
