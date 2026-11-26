"""
MONITOREO DE PLANTAS FOTOVOLTAICAS – FusionSolar + SolisCloud
(basado en el sistema ReporteSolar de Amperlow)

MODO "prueba": entra a las dos plataformas, abre las listas de plantas y de equipos,
               y guarda las respuestas que reciben las páginas (sin contraseñas ni tokens),
               para diseñar las reglas de detección.
               NO cambia nada en ninguna plataforma.
"""
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

FS_LOGIN = "https://la5.fusionsolar.huawei.com/pvmswebsite/login/build/index.html"
SOLIS_LOGIN = "https://www.soliscloud.com/login"
SOLIS_PLANTAS = "https://www.soliscloud.com/overview/plantStation"
SOLIS_EQUIPOS = "https://www.soliscloud.com/overview/device"

OUT = Path("salida")
OUT.mkdir(exist_ok=True)
LOG = OUT / "registro.txt"
_paso = 0
_tokens = {}  # se guardan solo en memoria, nunca en archivos


def log(msg):
    linea = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(linea, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(linea + "\n")


def ocultar(texto):
    if not texto:
        return texto
    texto = re.sub(r'("[^"]*(?:token|password|passwd|pwd|secret|roarand|csrf)[^"]*"\s*:\s*)"[^"]*"',
                   r'\1"***"', texto, flags=re.I)
    texto = re.sub(r'[\w.+-]+@[\w-]+\.[\w.]+', '***@***', texto)          # correos
    texto = re.sub(r'("(?:mobile|phone|tel|telefono)[^"]*"\s*:\s*)"[^"]*"', r'\1"***"', texto, flags=re.I)
    return texto


def captura(page, nombre):
    global _paso
    _paso += 1
    try:
        page.screenshot(path=str(OUT / f"{_paso:02d}_{nombre}.png"), full_page=True)
    except Exception as e:
        log(f"No se pudo tomar captura {nombre}: {e}")
    log(f"Captura: {_paso:02d}_{nombre}  ({page.url[:120]})")


def grabar_red(page, archivo):
    """Guarda las respuestas JSON de las consultas internas de la página."""
    ruta = OUT / archivo

    def al_pedir(req):
        for k, v in req.headers.items():
            if k.lower() == "roarand" and v:
                _tokens["roarand"] = v

    def al_responder(resp):
        try:
            req = resp.request
            if req.resource_type not in ("xhr", "fetch"):
                return
            url = resp.url
            if re.search(r"login|auth|token|sign|captcha|google|analytics|i18n|firebase", url, re.I):
                return
            cuerpo = None
            if "json" in (resp.headers.get("content-type") or ""):
                cuerpo = ocultar(resp.text())[:15000]
            with ruta.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"hora": datetime.now().strftime("%H:%M:%S"), "metodo": req.method,
                                    "url": url, "envio": ocultar(req.post_data)[:2000] if req.post_data else None,
                                    "respuesta": cuerpo}, ensure_ascii=False) + "\n")
        except Exception:
            pass

    page.on("request", al_pedir)
    page.on("response", al_responder)


def esperar(page, seg=5):
    try:
        page.wait_for_load_state("networkidle", timeout=40000)
    except Exception:
        pass
    time.sleep(seg)


# ---------------------------------------------------------------- FusionSolar
def fusionsolar(ctx):
    usuario, contrasena = os.environ.get("FS_USUARIO"), os.environ.get("FS_CONTRASENA")
    if not usuario or not contrasena:
        log("FusionSolar: faltan los secretos FS_USUARIO / FS_CONTRASENA.")
        return
    page = ctx.new_page()
    grabar_red(page, "fs_red.jsonl")
    page.goto(FS_LOGIN, timeout=90000)
    esperar(page, 5)
    captura(page, "fs_login")
    try:
        page.locator("#username input").fill(usuario, timeout=20000)
        page.locator("#password input").fill(contrasena, timeout=20000)
        page.locator("#login-button").click(timeout=10000)
    except Exception as e:
        log(f"FusionSolar: no se pudo iniciar sesión ({e})")
        captura(page, "fs_error_login")
        return
    esperar(page, 10)
    captura(page, "fs_despues_login")
    if page.locator("#password input").count() and page.locator("#password input").is_visible():
        log("FusionSolar: sigue en la pantalla de inicio de sesión (¿captcha o verificación?).")
        return
    log("FusionSolar: sesión iniciada.")

    # Página de inicio (lista de plantas)
    esperar(page, 10)
    captura(page, "fs_inicio")

    # Intentar abrir la vista de lista de plantas
    for patron in [r"^lista de plantas$", r"^plantas$", r"^plant list$", r"^lista$"]:
        try:
            page.get_by_text(re.compile(patron, re.I)).locator("visible=true").first.click(timeout=4000)
            log(f"FusionSolar: clic en '{patron}'.")
            esperar(page, 8)
            captura(page, "fs_lista_plantas")
            break
        except Exception:
            continue

    log(f"FusionSolar: token de seguridad {'obtenido' if _tokens.get('roarand') else 'NO obtenido'}.")


# ---------------------------------------------------------------- SolisCloud
def solis(ctx):
    usuario, contrasena = os.environ.get("SOLIS_USUARIO"), os.environ.get("SOLIS_CONTRASENA")
    if not usuario or not contrasena:
        log("SolisCloud: faltan los secretos SOLIS_USUARIO / SOLIS_CONTRASENA.")
        return
    page = ctx.new_page()
    grabar_red(page, "solis_red.jsonl")
    page.goto(SOLIS_LOGIN, timeout=60000)
    esperar(page, 4)
    try:
        page.locator("input[type=text], input:not([type])").locator("visible=true").first.fill(usuario, timeout=15000)
        page.locator("input[type=password]").locator("visible=true").first.fill(contrasena, timeout=15000)
        page.locator(".el-checkbox").locator("visible=true").first.click(timeout=5000)
        page.get_by_role("button", name=re.compile(r"iniciar|entrar|log ?in|sign ?in", re.I)).first.click(timeout=8000)
    except Exception as e:
        log(f"SolisCloud: no se pudo iniciar sesión ({e})")
        captura(page, "solis_error_login")
        return
    esperar(page, 6)
    if page.locator("input[type=password]").locator("visible=true").count():
        log("SolisCloud: sigue en la pantalla de inicio de sesión.")
        captura(page, "solis_error_login")
        return
    log("SolisCloud: sesión iniciada.")
    page.goto(SOLIS_PLANTAS, timeout=60000)
    esperar(page, 6)
    captura(page, "solis_plantas")
    page.goto(SOLIS_EQUIPOS, timeout=60000)
    esperar(page, 6)
    captura(page, "solis_equipos")


def main():
    modo = sys.argv[1] if len(sys.argv) > 1 else "prueba"
    log(f"Inicio – modo: {modo}")
    with sync_playwright() as p:
        nav = p.chromium.launch(headless=True)
        ctx = nav.new_context(locale="es-MX", timezone_id="America/Monterrey",
                              viewport={"width": 1600, "height": 1000})
        for nombre, funcion in (("FusionSolar", fusionsolar), ("SolisCloud", solis)):
            try:
                funcion(ctx)
            except Exception as e:
                log(f"{nombre}: ERROR inesperado: {e}")
        nav.close()
    log("Prueba terminada. No se cambió nada en ninguna plataforma.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
