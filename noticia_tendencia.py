# -*- coding: utf-8 -*-
"""
Noticia diaria de "tendencia a 24 h" (BTC y ETH). Una vez al día arma UN texto corto que dice si la
lectura técnica del bot es alcista, bajista o sin dirección clara, para que lo uses como noticia con
tus clientes. No opera, no usa las llaves de Bitso y no usa IA.

De dónde sale la lectura
  Es la regla del motor v2 del bot (analisis_horario, la misma función, sin copiarla): velas de 1 h,
  promedios de 12 y 48 h, movimiento de 24 h y RSI.  BUY -> "alcista", SELL -> "bajista",
  HOLD -> "sin dirección clara".

Qué NO es
  No es una predicción ni una promesa: nadie sabe qué hará el precio en las próximas 24 h, y los
  backtests del bot no muestran ventaja demostrada. Por eso cada noticia lleva:
    - la aclaración de que es una lectura de los datos de las últimas horas, no un pronóstico;
    - un REGISTRO PROPIO: cada lectura con dirección se guarda con el precio de Bitso y, pasadas 24 h,
      se anota si el precio se movió en esa dirección. La noticia cuenta cuántas coincidieron, con ⚠️
      mientras haya menos de 30 evaluadas, y la referencia de que una moneda al aire acierta ~50 %;
    - el aviso de simulador educativo / no es asesoría financiera.
  No dice "subirá", "bajará" ni da una "probabilidad".

Cómo se enciende (en Render, variables de entorno; apagado por defecto)
  NOTICIA_TENDENCIA=vista_previa   manda el texto SOLO a tu chat privado (TELEGRAM_CHAT_ID), con el
                                   encabezado "VISTA PREVIA". De ahí lo copias a tu página.
  NOTICIA_TENDENCIA=publicar       lo manda al canal indicado en NOTICIA_TENDENCIA_ID
  NOTICIA_TENDENCIA=no             apagado (por defecto)
  NOTICIA_TENDENCIA_ID=@nombre     canal público (o su id -100…). Variable propia: NO es TELEGRAM_CANAL_ID
  NOTICIA_TENDENCIA_HORA=8         hora de CDMX a partir de la cual sale (0-23)

Qué NO hace (por diseño)
  - En Firebase solo escribe en su propia ruta (noticia_tendencia): el aviso del día, la última
    noticia y el registro de lecturas. Todo lo demás es GET. No escribe en ninguna ruta abierta ni
    pública: la ruta de Firebase del bot es la secreta (FIREBASE_RUTA).
  - No cambia TP, SL, umbral, pesos, comisión ni el anti-spam, y no toca el modo real.
"""
import threading
import time
import traceback
from datetime import datetime

from resumen_publico import (AVISO, ZONA_CDMX, _canal_valido, _entero, _fecha_texto, _leer, _lista,
                             _pct, _ts)

MODOS = ("no", "vista_previa", "publicar")
RUTA_REGISTRO = "noticia_tendencia"      # única ruta de Firebase donde escribe
CADA_SEGUNDOS = 600                      # cuántas veces mira si ya toca (no envía más de una al día)
EVALUAR_CADA_SEGUNDOS = 1800             # cada cuánto revisa si hay lecturas listas para evaluar
HORAS_EVALUACION = 24                    # plazo al que se mide cada lectura
HORAS_LIMITE = 26                        # pasado este tiempo la lectura ya no se mide (queda "omitida")
MAX_LECTURAS_LEIDAS = 60                 # ~30 días de BTC y ETH
MONEDAS = (("BTC", "Bitcoin", "btc_mxn"), ("ETH", "Ethereum", "eth_mxn"))
ETIQUETAS = {"BUY": ("alcista", "🟢"), "SELL": ("bajista", "🔴"), "HOLD": ("sin dirección clara", "⚪")}


# ───────────────────────── lectura ─────────────────────────

def leer_tendencia(app, simbolo, libro):
    """Lectura del motor horario para una moneda, o None si no hay datos suficientes.
    Mismo camino de datos que registrar_senales_v2: CoinGecko + último precio de Bitso y, si falla,
    Binance. Las dos fuentes traen su propio caché y espera, así que no se saturan."""
    precio = app.obtener_precio_bitso(libro)
    velas = app.obtener_velas_horarias(simbolo)
    fuente = "CoinGecko"
    if velas and precio:
        serie = list(velas) + [precio]
    else:
        serie = app.obtener_velas_binance(simbolo)
        fuente = "Binance"
    if not serie or len(serie) < 72:
        return None
    senal, fuerza, razon = app.analisis_horario(serie)
    if razon == "Datos insuficientes":
        return None
    return {"simbolo": simbolo, "senal": senal, "fuente": fuente, "precio": precio,
            "cambio_24h": (serie[-1] / serie[-25] - 1) * 100}


def leer_tendencias(app):
    """Lecturas de BTC y ETH. Una moneda que falla se omite sin tumbar a la otra."""
    lecturas = []
    for simbolo, _, libro in MONEDAS:
        try:
            lectura = leer_tendencia(app, simbolo, libro)
        except Exception as e:
            print(f"Noticia de tendencia: no pude leer {simbolo} ({type(e).__name__}).")
            lectura = None
        if lectura:
            lecturas.append(lectura)
    return lecturas


# ───────────────────────── registro propio ─────────────────────────

def registro_propio(lecturas_guardadas):
    """(evaluadas, coincidieron, desde_ts) con las lecturas que ya tienen resultado a 24 h.
    Las 'sin dirección clara' no cuentan: no afirman nada que comprobar."""
    evaluadas = [r for r in lecturas_guardadas if r.get("resultado24") in ("acierto", "fallo")]
    aciertos = sum(1 for r in evaluadas if r.get("resultado24") == "acierto")
    marcas = [t for t in (_ts(r) for r in evaluadas) if t > 0]
    return len(evaluadas), aciertos, (min(marcas) if marcas else 0.0)


def resultado_a_24h(lectura, precio_ahora, ahora):
    """Evalúa una lectura guardada. Devuelve None si todavía no toca (o no se puede medir), o un
    dict con lo que hay que anotar: 'acierto', 'fallo' u 'omitida' (pasó demasiado tiempo)."""
    if lectura.get("resultado24") or lectura.get("senal") not in ("BUY", "SELL"):
        return None
    try:
        precio = float(lectura.get("precio") or 0)
    except (TypeError, ValueError):
        return None
    ts = _ts(lectura)
    if precio <= 0 or ts <= 0:
        return None
    edad = ahora - ts
    if edad < HORAS_EVALUACION * 3600:
        return None
    if edad > HORAS_LIMITE * 3600:
        return {"resultado24": "omitida", "ts_eval": ahora}
    if not precio_ahora or precio_ahora <= 0:
        return None            # sin precio no se mide; se reintenta en la próxima revisión
    cambio = (precio_ahora / precio - 1) * 100
    subio = precio_ahora > precio
    bajo = precio_ahora < precio
    coincidio = subio if lectura["senal"] == "BUY" else bajo
    return {"resultado24": "acierto" if coincidio else "fallo", "precio24": precio_ahora,
            "cambio24_pct": round(cambio, 3), "ts_eval": ahora}


# ───────────────────────── mensaje ─────────────────────────

def construir_mensaje(app, lecturas, registro, ahora):
    """Texto plano de la noticia. Función pura: no toca la red.
    lecturas: salida de leer_tendencias; registro: (evaluadas, coincidieron, desde_ts)."""
    nombres = {s: n for s, n, _ in MONEDAS}
    lineas = [f"📰 Tendencia a 24 h según el bot · {_fecha_texto(ahora)}", ""]
    for lectura in lecturas:
        etiqueta, icono = ETIQUETAS.get(lectura["senal"], ETIQUETAS["HOLD"])
        nombre = nombres.get(lectura["simbolo"], lectura["simbolo"])
        cambio = 0.0 if abs(lectura["cambio_24h"]) < 0.05 else lectura["cambio_24h"]   # evita "-0.0 %"
        if lectura["senal"] == "HOLD":
            lineas.append(f"{icono} {nombre} ({lectura['simbolo']}): {etiqueta} "
                          f"(en las últimas 24 h se movió {cambio:+.1f} %)")
        else:
            lineas.append(f"{icono} {nombre} ({lectura['simbolo']}): lectura {etiqueta.upper()} "
                          f"(en las últimas 24 h se movió {cambio:+.1f} %)")
    lineas += ["", "Qué significa: es lo que marcan los indicadores con los datos de las últimas horas "
                   "(promedios de 12 y 48 h, movimiento de 24 h y RSI). Es una lectura del presente, no "
                   "una predicción: nadie puede asegurar qué hará el precio en las próximas 24 h."]

    evaluadas, aciertos, desde = registro
    minimo = getattr(app, "MUESTRA_MINIMA_CONFIABLE", 30)
    if evaluadas:
        porcentaje = aciertos / evaluadas * 100
        marca = " ⚠️" if evaluadas < minimo else ""
        lineas += ["", f"Registro propio del bot (desde el {_fecha_texto(desde)}): de {evaluadas} lecturas con "
                       f"dirección ya medidas a 24 h, {aciertos} coincidieron con el movimiento posterior "
                       f"({_pct(f'{porcentaje:.1f}%')}).{marca} Referencia: una moneda al aire acierta "
                       "cerca de 50 %."]
        if evaluadas < minimo:
            lineas.append(f"Con menos de {minimo} lecturas medidas, esa cifra todavía no permite concluir nada.")
    else:
        lineas += ["", "Registro propio del bot: todavía no hay lecturas con dirección medidas a 24 h; "
                       "esta cifra apenas empieza a construirse."]
    lineas += ["", AVISO]
    return "\n".join(lineas)


def _enviar(app, chat_id, texto):
    """True solo si Telegram respondió 200. Nunca escribe el token ni la URL en los logs."""
    try:
        r = app.requests.post(f"https://api.telegram.org/bot{app.TOKEN_TELEGRAM}/sendMessage",
                              json={"chat_id": chat_id, "text": texto[:4000],
                                    "disable_web_page_preview": True}, timeout=8)
        if r.status_code != 200:
            print(f"Noticia de tendencia: Telegram respondió {r.status_code}; no se marcó como enviada.")
            return False
        return True
    except Exception as e:
        print(f"Noticia de tendencia: no pude enviar ({type(e).__name__}).")
        return False


# ───────────────────────── ciclo ─────────────────────────

class Noticia:
    def __init__(self, app, modo="vista_previa", canal="", hora=8, reloj=time.time):
        self.app = app
        self.modo = modo
        self.canal = canal
        self.hora = hora
        self.reloj = reloj
        self._hecho = {}            # clave -> fecha (CDMX) del último envío, en memoria
        self._ultima_evaluacion = 0.0

    def _clave(self):
        return "publicado" if self.modo == "publicar" else "vista_previa"

    def _ya_enviada(self, clave, hoy):
        datos = _leer(self.app, f"{RUTA_REGISTRO}/{clave}")
        return isinstance(datos, dict) and datos.get("fecha") == hoy

    def _anotar(self, clave, hoy, ahora, texto):
        try:
            self.app.requests.put(self.app._url_registro(f"{RUTA_REGISTRO}/{clave}"),
                                  json={"fecha": hoy, "ts": ahora, "modo": self.modo, "texto": texto}, timeout=8)
        except Exception as e:
            print(f"Noticia de tendencia: no pude anotar el envío ({type(e).__name__}).")

    def _leer_lecturas(self):
        datos = _leer(self.app, f"{RUTA_REGISTRO}/lecturas", orderBy='"$key"', limitToLast=MAX_LECTURAS_LEIDAS)
        return datos if isinstance(datos, dict) else {}

    def _guardar_lecturas(self, lecturas, hoy, ahora):
        """Guarda la lectura del día de cada moneda (clave fecha_MONEDA). Solo cuando la noticia salió."""
        for lectura in lecturas:
            registro = {"ts": ahora, "simbolo": lectura["simbolo"], "senal": lectura["senal"],
                        "cambio_24h": round(lectura["cambio_24h"], 3), "fuente": lectura["fuente"],
                        "modo": self.modo}
            if lectura.get("precio"):
                registro["precio"] = lectura["precio"]      # sin precio de Bitso no se puede medir después
            try:
                self.app.requests.put(
                    self.app._url_registro(f"{RUTA_REGISTRO}/lecturas/{hoy}_{lectura['simbolo']}"),
                    json=registro, timeout=8)
            except Exception as e:
                print(f"Noticia de tendencia: no pude guardar la lectura de {lectura['simbolo']} "
                      f"({type(e).__name__}).")

    def evaluar_pendientes(self):
        """Mide a 24 h las lecturas guardadas que ya cumplieron el plazo. Devuelve cuántas anotó."""
        ahora = self.reloj()
        if ahora - self._ultima_evaluacion < EVALUAR_CADA_SEGUNDOS:
            return 0
        self._ultima_evaluacion = ahora
        try:
            guardadas = self._leer_lecturas()
        except Exception as e:
            print(f"Noticia de tendencia: no pude leer el registro ({type(e).__name__}); lo intento después.")
            return 0
        libros = {s: libro for s, _, libro in MONEDAS}
        precios = {}
        anotadas = 0
        for clave, lectura in guardadas.items():
            if not isinstance(lectura, dict):
                continue
            simbolo = lectura.get("simbolo")
            if simbolo not in libros:
                continue
            ts = _ts(lectura)
            if (lectura.get("resultado24") or lectura.get("senal") not in ("BUY", "SELL")
                    or not lectura.get("precio") or ts <= 0 or ahora - ts < HORAS_EVALUACION * 3600):
                continue          # ya medida, sin dirección, sin precio guardado o aún no cumple 24 h: no se pide precio
            if simbolo not in precios and ahora - ts <= HORAS_LIMITE * 3600:
                precios[simbolo] = self.app.obtener_precio_bitso(libros[simbolo])   # solo si aún se puede medir
            resultado = resultado_a_24h(lectura, precios.get(simbolo), ahora)
            if not resultado:
                continue
            try:
                r = self.app.requests.patch(
                    self.app._url_registro(f"{RUTA_REGISTRO}/lecturas/{clave}"), json=resultado, timeout=8)
                if r.status_code == 200:
                    anotadas += 1
                else:
                    print(f"Noticia de tendencia: Firebase respondió {r.status_code} al anotar {clave}.")
            except Exception as e:
                print(f"Noticia de tendencia: no pude anotar el resultado de {clave} ({type(e).__name__}).")
        return anotadas

    def revisar(self):
        """Envía la noticia si ya es la hora y hoy no salió. True/False si intentó enviar; None si no tocaba."""
        try:
            self.evaluar_pendientes()
        except Exception:
            traceback.print_exc()
        ahora = self.reloj()
        d = datetime.fromtimestamp(ahora, ZONA_CDMX)
        if d.hour < self.hora:
            return None
        hoy = d.strftime("%Y-%m-%d")
        clave = self._clave()
        if self._hecho.get(clave) == hoy:
            return None
        try:
            if self._ya_enviada(clave, hoy):
                self._hecho[clave] = hoy
                return None
            guardadas = self._leer_lecturas()
        except Exception as e:
            # sin saber si ya salió hoy no se arriesga a duplicar un mensaje público
            print(f"Noticia de tendencia: no pude leer Firebase ({type(e).__name__}); lo intento después.")
            return None
        lecturas = leer_tendencias(self.app)
        if not lecturas:
            print("Noticia de tendencia: no hay datos de mercado suficientes; lo intento después.")
            return None
        texto = construir_mensaje(self.app, lecturas,
                                  registro_propio([v for v in guardadas.values() if isinstance(v, dict)]), ahora)
        if self.modo == "publicar":
            ok = _enviar(self.app, self.canal, texto)
        else:
            ok = _enviar(self.app, self.app.CHAT_ID_TELEGRAM,
                         "🔎 VISTA PREVIA (solo la ves tú; no se publicó nada)\n\n" + texto)
        if ok:
            self._hecho[clave] = hoy
            self._anotar(clave, hoy, ahora, texto)
            self._guardar_lecturas(lecturas, hoy, ahora)
            print(f"Noticia de tendencia: enviada ({self.modo}).")
        return ok


def iniciar(app, retraso_inicial=120):
    """Arranca la noticia en un hilo aparte. Devuelve el hilo, o None si está apagada o falta algo."""
    modo = str(app._secreto("NOTICIA_TENDENCIA", "no") or "no").strip().lower().replace("-", "_")
    if modo not in MODOS:
        print(f"Noticia de tendencia: NOTICIA_TENDENCIA='{modo}' no es válido (no / vista_previa / publicar); queda apagada.")
        return None
    if modo == "no":
        print("Noticia de tendencia: apagada (NOTICIA_TENDENCIA no vale vista_previa ni publicar).")
        return None
    faltan = [n for n, ok in (("FIREBASE_URL/FIREBASE_RUTA", app.FIREBASE_CONFIGURADO),
                              ("TELEGRAM_TOKEN", bool(app.TOKEN_TELEGRAM)),
                              ("TELEGRAM_CHAT_ID (para la vista previa)",
                               modo == "publicar" or bool(app.CHAT_ID_TELEGRAM))) if not ok]
    if faltan:
        print("Noticia de tendencia: apagada, falta configurar " + " y ".join(faltan) + ".")
        return None
    canal = str(app._secreto("NOTICIA_TENDENCIA_ID", "") or "").strip()
    if modo == "publicar" and not _canal_valido(canal):
        print("Noticia de tendencia: NOTICIA_TENDENCIA_ID debe ser @nombre_del_canal o un id que empiece con -100; "
              "no se publica nada y queda en vista_previa.")
        modo = "vista_previa"
        if not app.CHAT_ID_TELEGRAM:
            print("Noticia de tendencia: apagada, falta TELEGRAM_CHAT_ID para la vista previa.")
            return None
    noticia = Noticia(app, modo=modo, canal=canal, hora=_entero(app, "NOTICIA_TENDENCIA_HORA", 8, 0, 23))

    def bucle():
        time.sleep(retraso_inicial)
        while True:
            try:
                noticia.revisar()
            except Exception:
                traceback.print_exc()
            time.sleep(CADA_SEGUNDOS)

    hilo = threading.Thread(target=bucle, name="noticia_tendencia", daemon=True)
    hilo.start()
    destino = "tu chat privado (vista previa)" if modo == "vista_previa" else f"el canal {canal}"
    print(f"📰 Noticia de tendencia en marcha: modo {modo}, a {destino}, desde las {noticia.hora}:00 de CDMX")
    return hilo
