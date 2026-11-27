"""
MONITOREO DE PLANTAS FOTOVOLTAICAS – FusionSolar + SolisCloud
(basado en el sistema ReporteSolar de Amperlow)

Modos:
  python monitor.py prueba         -> revisa todo y lo deja en el registro. NO manda correo.
  python monitor.py revision       -> revisa todo y manda correo SOLO si encuentra problemas.
  python monitor.py correo-prueba  -> solo manda un correo de prueba.

En ningún modo se cambia nada en las plataformas: solo se leen datos.
"""
import json
import os
import re
import smtplib
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

# ======================= CONFIGURACIÓN =======================
FS_LOGIN = "https://la5.fusionsolar.huawei.com/pvmswebsite/login/build/index.html"
FS_BASE = "https://la5.fusionsolar.huawei.com"
SOLIS_LOGIN = "https://www.soliscloud.com/login"
SOLIS_PLANTAS = "https://www.soliscloud.com/overview/plantStation"
SOLIS_EQUIPOS = "https://www.soliscloud.com/overview/device"
SOLIS_DETALLE = ("https://www.soliscloud.com/overview/device/details/inverter"
                 "?id={id}&uuid={id}_{sn}_3&stationId={station}")

EXCLUIR = {"Laboratorio CEDIAC"}            # plantas que no se revisan
CAPACIDAD_KWP = {"JOSE ANGEL FLORES": 8.0}  # corrige la capacidad si la plataforma no la tiene bien

# Entradas PV con string conectado, por número de serie del inversor (Solis).
# Si un inversor no aparece aquí, no se revisan sus strings uno por uno.
ENTRADAS_USADAS = {
    "1812051253110044": [1, 2, 3, 5, 7],   # Kyungshin Gómez Palacio
}

HORA_PRODUCCION = ("10:00", "16:30")  # horario en que se evalúa la producción
UMBRAL_BAJO_VS_GRUPO = 0.60            # menos del 60 % de la mediana de las plantas = alerta
MEDIANA_MINIMA = 0.4                   # kWh/kWp: si el grupo produce menos, es un día nublado
MINUTOS_SIN_DATOS = 60                 # sin datos nuevos en este tiempo = sin comunicación
# =============================================================

OUT = Path("salida")
OUT.mkdir(exist_ok=True)
LOG = OUT / "registro.txt"
_tokens = {}
_respuestas = {}


def ahora_local():
    return datetime.now(timezone(timedelta(hours=-6)))


def log(msg):
    linea = f"[{ahora_local():%H:%M:%S}] {msg}"
    print(linea, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(linea + "\n")


def num(x, defecto=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return defecto


def esperar(page, seg=5):
    try:
        page.wait_for_load_state("networkidle", timeout=40000)
    except Exception:
        pass
    time.sleep(seg)


def escuchar(page):
    """Guarda en memoria las respuestas JSON que recibe la página y el token de FusionSolar."""
    def al_pedir(req):
        for k, v in req.headers.items():
            if k.lower() == "roarand" and v:
                _tokens["roarand"] = v

    def al_responder(resp):
        try:
            if resp.request.resource_type not in ("xhr", "fetch"):
                return
            if "json" not in (resp.headers.get("content-type") or ""):
                return
            clave = resp.url.split("?")[0]
            for patron in ("station/list", "inverter/listV2", "inverter/detail", "station-list"):
                if clave.endswith(patron):
                    _respuestas.setdefault(patron, []).append(resp.json())
        except Exception:
            pass

    page.on("request", al_pedir)
    page.on("response", al_responder)


# ============================================================ FUSIONSOLAR
def fs_fetch(page, metodo, ruta, cuerpo=None):
    return page.evaluate("""async ([metodo, url, cuerpo, token]) => {
        const h = {'Accept': 'application/json', 'Content-Type': 'application/json'};
        if (token) h['roarand'] = token;
        const r = await fetch(url, {method: metodo, credentials: 'include', headers: h,
                                    body: cuerpo ? JSON.stringify(cuerpo) : undefined});
        return await r.text();
    }""", [metodo, FS_BASE + ruta, cuerpo, _tokens.get("roarand")])


def leer_fusionsolar(ctx):
    plantas = []
    usuario, contrasena = os.environ.get("FS_USUARIO"), os.environ.get("FS_CONTRASENA")
    if not usuario or not contrasena:
        log("FusionSolar: faltan los secretos.")
        return plantas, "Faltan los secretos de FusionSolar"
    page = ctx.new_page()
    escuchar(page)
    page.goto(FS_LOGIN, timeout=90000)
    esperar(page, 5)
    try:
        page.locator("#username input").fill(usuario, timeout=20000)
        page.locator("#password input").fill(contrasena, timeout=20000)
        page.locator("#login-button").click(timeout=10000)
    except Exception as e:
        page.screenshot(path=str(OUT / "fs_error_login.png"))
        return plantas, f"No se pudo iniciar sesión en FusionSolar ({type(e).__name__})"
    esperar(page, 15)
    if page.locator("#password input").count() and page.locator("#password input").is_visible():
        page.screenshot(path=str(OUT / "fs_error_login.png"))
        return plantas, "FusionSolar no aceptó el inicio de sesión (¿captcha o contraseña?)"
    log("FusionSolar: sesión iniciada.")

    # Lista completa de plantas
    medianoche = int(ahora_local().replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    lista = []
    try:
        txt = fs_fetch(page, "POST", "/rest/pvms/web/station/v1/station/station-list",
                       {"curPage": 1, "pageSize": 50, "gridConnectedTime": "", "queryTime": medianoche,
                        "timeZone": -6, "sortId": "createTime", "sortDir": "DESC", "locale": "es_ES"})
        lista = json.loads(txt)["data"]["list"]
    except Exception as e:
        log(f"FusionSolar: consulta directa falló ({e}); uso la lista que cargó la página.")
        for r in _respuestas.get("station-list", []):
            lista.extend(r.get("data", {}).get("list", []))
    vistos = set()
    fin = int(time.time() * 1000)
    for s in lista:
        nombre = s.get("name", "?")
        if nombre in vistos or nombre in EXCLUIR:
            continue
        vistos.add(nombre)
        ne = re.sub(r"\D", "", s.get("dn", ""))
        planta = {
            "plataforma": "FusionSolar", "nombre": nombre,
            "estado": {"connected": "en línea", "disconnected": "sin conexión",
                       "trouble": "con falla"}.get(s.get("plantStatus"), s.get("plantStatus")),
            "energia_hoy": num(s.get("dailyEnergy")),
            "potencia": num(s.get("currentPower")),
            "capacidad": CAPACIDAD_KWP.get(nombre) or num(s.get("installedCapacity")) or num(s.get("onlyInverterPower")),
            "alarmas": [], "strings": None, "datos_atrasados": False,
        }
                # Alarmas ACTIVAS (misma consulta que hace la página de FusionSolar)
        try:
            txt = fs_fetch(page, "POST", "/rest/pvms/fm/v1/query", {
                "dataType": "CURRENT", "domainType": "OC_SOLAR", "nativeMeDn": f"NE={ne}",
                "pageNo": 1, "pageSize": 50})
            datos = json.loads(txt)
            if datos.get("data") is None:
                log(f"FusionSolar: respuesta de alarmas sin datos para {nombre}: {txt[:200]}")
            for hit in (datos.get("data") or {}).get("hits", []):
                sev = {1: "Crítica", 2: "Grave", 3: "Menor", 4: "Aviso"}.get(hit.get("severity"), "?")
                planta["alarmas"].append(f"{hit.get('alarmName', '')} ({sev}) – {hit.get('devNameStr', '')}, "
                                         f"desde {hit.get('occurTimeStr', '?')}")
        except Exception as e:
            log(f"FusionSolar: no se pudieron leer alarmas de {nombre} ({e})")


# ============================================================ SOLISCLOUD
def leer_solis(ctx):
    plantas = []
    usuario, contrasena = os.environ.get("SOLIS_USUARIO"), os.environ.get("SOLIS_CONTRASENA")
    if not usuario or not contrasena:
        return plantas, "Faltan los secretos de SolisCloud"
    page = ctx.new_page()
    escuchar(page)
    page.goto(SOLIS_LOGIN, timeout=60000)
    esperar(page, 4)
    try:
        page.locator("input[type=text], input:not([type])").locator("visible=true").first.fill(usuario, timeout=15000)
        page.locator("input[type=password]").locator("visible=true").first.fill(contrasena, timeout=15000)
        page.locator(".el-checkbox").locator("visible=true").first.click(timeout=5000)
        page.get_by_role("button", name=re.compile(r"iniciar|entrar|log ?in|sign ?in", re.I)).first.click(timeout=8000)
    except Exception as e:
        page.screenshot(path=str(OUT / "solis_error_login.png"))
        return plantas, f"No se pudo iniciar sesión en SolisCloud ({type(e).__name__})"
    esperar(page, 6)
    if page.locator("input[type=password]").locator("visible=true").count():
        page.screenshot(path=str(OUT / "solis_error_login.png"))
        return plantas, "SolisCloud no aceptó el inicio de sesión"
    log("SolisCloud: sesión iniciada.")

    page.goto(SOLIS_PLANTAS, timeout=60000)
    esperar(page, 6)
    page.goto(SOLIS_EQUIPOS, timeout=60000)
    esperar(page, 6)

    estaciones = {}
    for r in _respuestas.get("station/list", []):
        for s in (r.get("data") or {}).get("page", {}).get("records", []):
            estaciones[s["id"]] = s
    inversores = {}
    for r in _respuestas.get("inverter/listV2", []):
        for inv in (r.get("data") or {}).get("page", {}).get("records", []):
            inversores[inv["id"]] = inv

    ahora_ms = time.time() * 1000
    for sid, s in estaciones.items():
        nombre = s.get("stationName", "?")
        if nombre in EXCLUIR:
            continue
        ts = num(s.get("dataTimestamp"))
        planta = {
            "plataforma": "SolisCloud", "nombre": nombre,
            "estado": {1: "en línea", 2: "sin conexión", 3: "con falla"}.get(s.get("state"), str(s.get("state"))),
            "energia_hoy": num(s.get("dayEnergy")),
            "potencia": num(s.get("power")),
            "capacidad": CAPACIDAD_KWP.get(nombre) or num(s.get("capacity")),
            "alarmas": [], "strings": [], "datos_atrasados": bool(ts) and (ahora_ms - ts) > MINUTOS_SIN_DATOS * 60000,
        }
        if str(s.get("alarmLevel")) not in ("0", "null", "None", "") or s.get("state") == 3:
            msg = s.get("alarmMsg") or s.get("alarmLongStr") or "Alarma activa"
            if msg and msg != "--":
                planta["alarmas"].append(msg)
        # Detalle de cada inversor de la planta (voltaje y corriente por entrada)
        for iid, inv in inversores.items():
            if inv.get("stationId") != sid or inv.get("state") != 1:
                continue
            antes = len(_respuestas.get("inverter/detail", []))
            try:
                page.goto(SOLIS_DETALLE.format(id=iid, sn=inv["sn"], station=sid), timeout=60000)
                esperar(page, 6)
            except Exception:
                continue
            nuevos = _respuestas.get("inverter/detail", [])[antes:]
            if not nuevos:
                continue
            d = nuevos[-1].get("data") or {}
            entradas = []
            for n in range(1, 33):
                if f"uPv{n}" in d:
                    entradas.append((n, num(d.get(f"uPv{n}")), num(d.get(f"iPv{n}"))))
            planta["strings"].append({"sn": inv["sn"], "entradas": entradas})
            if str(d.get("alarmLevel")) not in ("0", "null", "None", ""):
                planta["alarmas"].append(f"Inversor {inv['sn']}: alarma nivel {d.get('alarmLevel')}")
        plantas.append(planta)
    log(f"SolisCloud: {len(plantas)} plantas leídas.")
    page.close()
    return plantas, None


# ============================================================ DIAGNÓSTICO
def revisar_strings(planta):
    """Busca MPPT con voltaje bajo y strings sin corriente (solo Solis, entradas conocidas)."""
    hallazgos = []
    for inv in planta.get("strings") or []:
                usadas = ENTRADAS_USADAS.get(inv["sn"])
        configurado = bool(usadas)
        if not usadas:
            # Sin configuración: se toman las entradas con voltaje y solo se revisa el voltaje bajo
            usadas = [n for n, v, i in inv["entradas"] if v > 50]
            if len(usadas) < 2:
                continue
        datos = {n: (v, i) for n, v, i in inv["entradas"] if n in usadas}
        if not datos:
            continue
        v_max = max(v for v, _ in datos.values())
        i_max = max(i for _, i in datos.values())
        if v_max < 250 or i_max < 2:
            continue  # poca luz: no se evalúa
        for n, (v, i) in sorted(datos.items()):
            if v < 200 and i > 1:
                hallazgos.append(
                    f"Inversor {inv['sn']}, PV{n}: {v:.0f} V con {i:.1f} A (los demás llegan a {v_max:.0f} V). "
                    "Probable protección de aislamiento / falla a tierra activa (como el caso Kyungshin). "
                    "Acción: Mantenimiento → Borrar PV ISO-PRO y Clear PVGndRun, luego reiniciar.")
                       elif configurado and i < 0.3 * i_max and v > 150:
                hallazgos.append(
                    f"Inversor {inv['sn']}, PV{n}: {i:.1f} A contra {i_max:.1f} A de los demás strings. "
                    "Probable fusible abierto, conector dañado o string desconectado / sombreado.")
    return hallazgos


def diagnosticar(plantas):
    """Regresa una lista de (planta, [problemas]) solo con las que tienen problemas."""
    hora = ahora_local().strftime("%H:%M")
    en_horario = HORA_PRODUCCION[0] <= hora <= HORA_PRODUCCION[1]
    rendimientos = [p["energia_hoy"] / p["capacidad"] for p in plantas
                    if p["estado"] == "en línea" and p["capacidad"] > 0 and not p["datos_atrasados"]]
    mediana = statistics.median(rendimientos) if len(rendimientos) >= 3 else None
    pot_rel = [p["potencia"] / p["capacidad"] for p in plantas
               if p["estado"] == "en línea" and p["capacidad"] > 0]
    mediana_pot = statistics.median(pot_rel) if len(pot_rel) >= 3 else None
    log(f"Mediana del grupo: {mediana and round(mediana, 2)} kWh/kWp, potencia relativa {mediana_pot and round(mediana_pot, 2)}")

    resultado = []
    for p in plantas:
        problemas = []
        cap = p["capacidad"] or 0
        rend = p["energia_hoy"] / cap if cap else None
        p["rendimiento"] = rend
        if p["estado"] == "sin conexión":
            problemas.append("Sin conexión con la plataforma. Probable falla de internet o del registrador "
                             "de datos, o inversor apagado / interruptor abierto.")
        elif p["datos_atrasados"]:
            problemas.append(f"No envía datos desde hace más de {MINUTOS_SIN_DATOS} min. "
                             "Probable falla de comunicación (internet / registrador de datos).")
        if p["estado"] == "con falla" and not p["alarmas"]:
            problemas.append("La plataforma marca la planta con falla.")
        for a in p["alarmas"]:
            problemas.append(f"Alarma activa: {a}")
        if en_horario and p["estado"] == "en línea" and not p["datos_atrasados"]:
            if mediana_pot and mediana_pot > 0.15 and cap and p["potencia"] / cap < 0.02:
                problemas.append(f"Potencia en cero ({p['potencia']:.2f} kW) mientras las demás plantas producen. "
                                 "Probable inversor apagado, disparo de protección o interruptor de CA abierto.")
            elif mediana and mediana >= MEDIANA_MINIMA and rend is not None and rend < UMBRAL_BAJO_VS_GRUPO * mediana:
                menos = (1 - rend / mediana) * 100
                problemas.append(f"Produce {menos:.0f} % menos que las demás plantas hoy "
                                 f"({rend:.2f} contra {mediana:.2f} kWh/kWp). Puede ser un string o MPPT fuera, "
                                 "un inversor limitado, suciedad o sombra.")
        problemas.extend(revisar_strings(p))
        if problemas:
            resultado.append((p, problemas))
    return resultado, mediana


# ============================================================ CORREO
def mandar_correo(asunto, html):
    remitente = os.environ.get("GMAIL_REMITENTE")
    clave = os.environ.get("GMAIL_APP_PASSWORD")
    destinos = [d.strip() for d in (os.environ.get("DESTINATARIOS") or remitente or "").split(",") if d.strip()]
    if not remitente or not clave or not destinos:
        log("Correo: faltan los secretos GMAIL_REMITENTE / GMAIL_APP_PASSWORD / DESTINATARIOS.")
        return False
    msg = EmailMessage()
    msg["Subject"] = asunto
    msg["From"] = remitente
    msg["To"] = ", ".join(destinos)
    msg.set_content("Este correo requiere un lector con formato HTML.")
    msg.add_alternative(html, subtype="html")
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(remitente, clave)
            s.send_message(msg)
        log(f"Correo enviado a {len(destinos)} destinatario(s).")
        return True
    except Exception as e:
        log(f"Correo: no se pudo enviar ({e})")
        return False


def armar_html(problemas, plantas, mediana, errores):
    filas_prob = ""
    for p, lista in problemas:
        items = "".join(f"<li>{x}</li>" for x in lista)
        filas_prob += (f"<h3 style='margin:14px 0 4px;color:#b00020'>⚠️ {p['nombre']} "
                       f"<span style='font-weight:normal;color:#555'>({p['plataforma']})</span></h3><ul>{items}</ul>")
    filas = ""
    con_prob = {p["nombre"] for p, _ in problemas}
    for p in sorted(plantas, key=lambda x: (x["nombre"] not in con_prob, x["nombre"])):
        rend = f"{p['rendimiento']:.2f}" if p.get("rendimiento") is not None else "–"
        marca = "⚠️" if p["nombre"] in con_prob else "✅"
        filas += (f"<tr><td>{marca}</td><td>{p['nombre']}</td><td>{p['plataforma']}</td><td>{p['estado']}</td>"
                  f"<td align=right>{p['energia_hoy']:.1f}</td><td align=right>{rend}</td>"
                  f"<td align=right>{p['potencia']:.2f}</td><td align=right>{p['capacidad']:.1f}</td></tr>")
    err = "".join(f"<p style='color:#b00020'>❗ {e}</p>" for e in errores)
    med = f"{mediana:.2f} kWh/kWp" if mediana else "sin dato"
    return f"""<div style="font-family:Arial,sans-serif;font-size:14px">
<p>Revisión automática de {ahora_local():%d/%m/%Y %H:%M}. Rendimiento típico del grupo hoy: <b>{med}</b>.</p>
{err}{filas_prob}
<h3 style="margin-top:20px">Todas las plantas</h3>
<table border=1 cellpadding=5 cellspacing=0 style="border-collapse:collapse;font-size:13px">
<tr style="background:#1F3864;color:#fff"><th></th><th>Planta</th><th>Plataforma</th><th>Estado</th>
<th>Energía hoy (kWh)</th><th>kWh/kWp</th><th>Potencia (kW)</th><th>Capacidad (kWp)</th></tr>
{filas}</table>
<p style="color:#777;font-size:12px">Mensaje automático del sistema de monitoreo Amperlow. Solo lectura: no se modificó nada en las plataformas.</p>
</div>"""


# ============================================================ PRINCIPAL
def main():
    modo = sys.argv[1] if len(sys.argv) > 1 else "prueba"
    log(f"Inicio – modo: {modo}")
    if modo == "correo-prueba":
        ok = mandar_correo("✅ Prueba – Monitoreo de plantas Amperlow",
                           "<p>Correo de prueba del sistema de monitoreo. Si lo recibes, las alertas funcionarán.</p>")
        return 0 if ok else 1

    from playwright.sync_api import sync_playwright
    plantas, errores = [], []
    with sync_playwright() as p:
        nav = p.chromium.launch(headless=True)
        ctx = nav.new_context(locale="es-MX", timezone_id="America/Monterrey",
                              viewport={"width": 1600, "height": 1000})
        for nombre, funcion in (("FusionSolar", leer_fusionsolar), ("SolisCloud", leer_solis)):
            try:
                lista, error = funcion(ctx)
                plantas.extend(lista)
                if error:
                    errores.append(error)
                    log(error)
            except Exception as e:
                errores.append(f"{nombre}: error inesperado ({e})")
                log(errores[-1])
        nav.close()

    problemas, mediana = diagnosticar(plantas)

    log("------ RESUMEN ------")
    for pl in plantas:
        r = f"{pl['rendimiento']:.2f}" if pl.get("rendimiento") is not None else "-"
        log(f"{pl['nombre']} [{pl['plataforma']}] {pl['estado']} | hoy {pl['energia_hoy']:.1f} kWh | "
            f"{r} kWh/kWp | {pl['potencia']:.2f} kW | {pl['capacidad']:.1f} kWp")
        for inv in pl.get("strings") or []:
            log("    " + inv["sn"] + ": " + ", ".join(f"PV{n} {v:.0f}V/{i:.1f}A" for n, v, i in inv["entradas"]))
    log("------ PROBLEMAS ------")
    for pl, lista in problemas:
        for x in lista:
            log(f"⚠️ {pl['nombre']}: {x}")
    if not problemas and not errores:
        log("Sin problemas.")

    html = armar_html(problemas, plantas, mediana, errores)
    (OUT / "alerta.html").write_text(html, encoding="utf-8")

    if modo == "revision" and (problemas or errores):
        nombres = ", ".join(p["nombre"] for p, _ in problemas) or "error de lectura"
        mandar_correo(f"⚠️ Monitoreo solar: {len(problemas)} planta(s) con problemas – {nombres}", html)
    elif modo == "revision":
        log("Todo en orden: no se manda correo.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
