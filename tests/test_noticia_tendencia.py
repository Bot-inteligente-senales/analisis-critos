"""Pruebas de la noticia diaria de tendencia a 24 h (noticia_tendencia.py), sin red ni servicios reales.

Importar app.py ejecuta el panel, así que la regla real del motor v2 (analisis_horario con sus
indicadores) se extrae por AST. Firebase y Telegram son un doble en memoria.
"""

import ast
import copy
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import noticia_tendencia as nt  # noqa: E402

PALABRAS_PROHIBIDAS = ("subirá", "bajará", "probabilidad", "ganar", "seguro", "garantizado")


def cargar_motor_v2():
    """analisis_horario, calcular_ema y calcular_rsi tal como están en app.py."""
    arbol = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
    nombres = {"calcular_ema", "calcular_rsi", "analisis_horario"}
    nodos = [n for n in arbol.body if isinstance(n, ast.FunctionDef) and n.name in nombres]
    assert {n.name for n in nodos} == nombres
    umbral = None
    for n in arbol.body:
        if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "V2_MOVIMIENTO_MINIMO_PCT" for t in n.targets):
            umbral = ast.literal_eval(n.value)
    assert umbral is not None
    contexto = {"V2_MOVIMIENTO_MINIMO_PCT": umbral}
    exec(compile(ast.Module(body=nodos, type_ignores=[]), "app.py", "exec"), contexto)
    return contexto["analisis_horario"]


ANALISIS_HORARIO = cargar_motor_v2()


def serie(pasos, n=337, base=1_000_000.0):
    """Cierres horarios sintéticos (336 velas de CoinGecko + el último precio en vivo): cada hora
    cambia el % indicado en pasos (se repiten)."""
    precios = [base]
    for i in range(n - 1):
        precios.append(precios[-1] * (1 + pasos[i % len(pasos)] / 100))
    return precios


SUBE = serie([0.18, -0.10])        # EMA12>EMA48 y +0.96 % en 24 h con RSI 64: alcista
BAJA = serie([-0.18, 0.10])        # espejo: bajista
PLANO = serie([0.02, -0.02])       # lateral: sin dirección clara
SUBE_SOBRECOMPRADA = serie([0.20, -0.10])   # sube, pero con RSI > 65: la regla no opina
PRECIO_BTC = SUBE[-1]              # último cierre de la serie alcista (el precio de Bitso parte de aquí)


class Respuesta:
    def __init__(self, estado, valor=None):
        self.status_code = estado
        self._valor = valor

    def json(self):
        return copy.deepcopy(self._valor)


class RedFalsa:
    """Firebase en memoria (GET/PUT/PATCH) y Telegram (POST)."""
    BASE = "https://fb.test/"

    def __init__(self):
        self.datos = {}
        self.telegram = []
        self.telegram_estado = 200
        self.firebase_estado = 200
        self.escrituras = []

    def _ruta(self, url):
        assert url.startswith(self.BASE) and url.endswith(".json"), url
        return url[len(self.BASE):-len(".json")]

    def _padre(self, ruta):
        nodo = self.datos
        partes = ruta.split("/")
        for p in partes[:-1]:
            nodo = nodo.setdefault(p, {})
        return nodo, partes[-1]

    def get(self, url, params=None, timeout=None):
        if self.firebase_estado != 200:
            return Respuesta(self.firebase_estado)
        nodo, clave = self._padre(self._ruta(url))
        return Respuesta(200, nodo.get(clave))

    def put(self, url, json=None, timeout=None):
        ruta = self._ruta(url)
        self.escrituras.append(("PUT", ruta))
        nodo, clave = self._padre(ruta)
        nodo[clave] = copy.deepcopy(json)
        return Respuesta(200, json)

    def patch(self, url, json=None, timeout=None):
        ruta = self._ruta(url)
        self.escrituras.append(("PATCH", ruta))
        nodo, clave = self._padre(ruta)
        nodo.setdefault(clave, {}).update(copy.deepcopy(json))
        return Respuesta(200, json)

    def post(self, url, json=None, timeout=None):
        if "api.telegram.org" not in url:
            raise AssertionError(f"POST inesperado a {url}")
        if self.telegram_estado == 0:
            raise ConnectionError("sin red")
        if self.telegram_estado == 200:
            self.telegram.append((json["chat_id"], json["text"]))
        return Respuesta(self.telegram_estado)


def app_falsa(red, velas=None, bitso=None, binance=None, **extra):
    """velas: series COMPLETAS por moneda; la última cifra es el precio en vivo de Bitso y el resto
    son las velas de CoinGecko, igual que las junta el bot. bitso fuerza un precio (None = Bitso caído)."""
    series = {"BTC": SUBE, "ETH": PLANO} if velas is None else velas
    bitso = {} if bitso is None else bitso
    binance = {} if binance is None else binance
    secretos = extra.pop("secretos", {})
    moneda = {"btc_mxn": "BTC", "eth_mxn": "ETH"}

    def precio(libro):
        if libro in bitso:
            return bitso[libro]
        s = series.get(moneda[libro])
        return s[-1] if s else None

    def velas_horarias(simbolo):
        s = series.get(simbolo)
        return s[:-1] if s else None

    return SimpleNamespace(
        requests=red,
        _url_registro=lambda ruta: f"{RedFalsa.BASE}{ruta}.json",
        obtener_precio_bitso=precio,
        obtener_velas_horarias=velas_horarias,
        obtener_velas_binance=lambda simbolo: binance.get(simbolo),
        analisis_horario=ANALISIS_HORARIO,
        _secreto=lambda nombre, defecto=None: secretos.get(nombre, defecto),
        FIREBASE_CONFIGURADO=True, TOKEN_TELEGRAM="token-de-prueba", CHAT_ID_TELEGRAM="12345",
        MUESTRA_MINIMA_CONFIABLE=30, _velas=series, _bitso=bitso, **extra)


def ts_cdmx(dia, hora, minuto=0):
    """Marca de tiempo de una hora de CDMX (UTC-6) de diciembre de 2026."""
    return datetime(2026, 12, dia, hora, minuto, tzinfo=timezone(timedelta(hours=-6))).timestamp()


class RelojFalso:
    def __init__(self, ahora):
        self.ahora = ahora

    def __call__(self):
        return self.ahora


class MotorDeLasSeriesTests(unittest.TestCase):
    """Comprueba con la regla REAL de app.py que las series de prueba dicen lo que se espera."""

    def test_las_series_sinteticas_dan_buy_sell_y_hold(self):
        self.assertEqual(ANALISIS_HORARIO(SUBE)[0], "BUY")
        self.assertEqual(ANALISIS_HORARIO(BAJA)[0], "SELL")
        self.assertEqual(ANALISIS_HORARIO(PLANO)[0], "HOLD")
        self.assertEqual(ANALISIS_HORARIO(SUBE_SOBRECOMPRADA)[0], "HOLD")


class LecturaTests(unittest.TestCase):
    def leer(self, **kw):
        app = app_falsa(RedFalsa(), **kw)
        return nt.leer_tendencias(app)

    def test_alcista_bajista_y_sin_direccion(self):
        lecturas = {x["simbolo"]: x for x in self.leer(velas={"BTC": SUBE, "ETH": BAJA})}
        self.assertEqual(lecturas["BTC"]["senal"], "BUY")
        self.assertEqual(lecturas["ETH"]["senal"], "SELL")
        lecturas = {x["simbolo"]: x for x in self.leer(velas={"BTC": PLANO, "ETH": SUBE_SOBRECOMPRADA})}
        self.assertEqual(lecturas["BTC"]["senal"], "HOLD")
        self.assertEqual(lecturas["ETH"]["senal"], "HOLD")

    def test_agrega_el_precio_de_bitso_y_el_cambio_de_24h(self):
        l = self.leer(velas={"BTC": SUBE, "ETH": None}, bitso={"btc_mxn": SUBE[-1] * 1.01, "eth_mxn": None})[0]
        self.assertEqual(l["fuente"], "CoinGecko")
        self.assertEqual(l["precio"], SUBE[-1] * 1.01)
        self.assertAlmostEqual(l["cambio_24h"], (SUBE[-1] * 1.01 / SUBE[-25] - 1) * 100)

    def test_datos_insuficientes_no_dan_lectura(self):
        self.assertEqual(self.leer(velas={"BTC": SUBE[:60], "ETH": None}), [])
        self.assertEqual(self.leer(velas={}), [])

    def test_si_falla_coingecko_usa_binance_sin_precio_de_bitso_no_se_puede_medir(self):
        lecturas = self.leer(velas={"BTC": None, "ETH": None}, binance={"BTC": BAJA}, bitso={"btc_mxn": None, "eth_mxn": None})
        self.assertEqual(len(lecturas), 1)
        self.assertEqual((lecturas[0]["senal"], lecturas[0]["fuente"], lecturas[0]["precio"]), ("SELL", "Binance", None))

    def test_una_moneda_que_revienta_no_tumba_a_la_otra(self):
        app = app_falsa(RedFalsa())
        app.obtener_velas_horarias = Mock(side_effect=[RuntimeError("falló"), SUBE])
        lecturas = nt.leer_tendencias(app)
        self.assertEqual([x["simbolo"] for x in lecturas], ["ETH"])


class MensajeTests(unittest.TestCase):
    AHORA = ts_cdmx(3, 9)

    def mensaje(self, senales, registro=(0, 0, 0.0)):
        lecturas = [{"simbolo": s, "senal": v, "cambio_24h": c, "fuente": "CoinGecko", "precio": 1.0}
                    for s, v, c in senales]
        return nt.construir_mensaje(app_falsa(RedFalsa()), lecturas, registro, self.AHORA)

    def test_dice_alcista_bajista_y_sin_direccion_con_su_icono(self):
        t = self.mensaje([("BTC", "BUY", 1.84), ("ETH", "SELL", -2.31)])
        self.assertIn("🟢 Bitcoin (BTC): lectura ALCISTA (en las últimas 24 h se movió +1.8 %)", t)
        self.assertIn("🔴 Ethereum (ETH): lectura BAJISTA (en las últimas 24 h se movió -2.3 %)", t)
        t = self.mensaje([("BTC", "HOLD", 0.2)])
        self.assertIn("⚪ Bitcoin (BTC): sin dirección clara (en las últimas 24 h se movió +0.2 %)", t)
        self.assertNotIn("ALCISTA", t)
        self.assertNotIn("BAJISTA", t)

    def test_un_movimiento_casi_nulo_no_sale_como_menos_cero(self):
        t = self.mensaje([("BTC", "HOLD", -0.01), ("ETH", "HOLD", 0.04)])
        self.assertNotIn("-0.0", t)
        self.assertEqual(t.count("se movió +0.0 %"), 2)

    def test_fecha_en_hora_de_mexico(self):
        self.assertIn("3 dic 2026", self.mensaje([("BTC", "BUY", 1.0)]))
        # 23:30 del 2 dic en CDMX ya es el 3 dic en UTC: la noticia dice el día de México
        lecturas = [{"simbolo": "BTC", "senal": "BUY", "cambio_24h": 1.0}]
        t = nt.construir_mensaje(app_falsa(RedFalsa()), lecturas, (0, 0, 0.0), ts_cdmx(2, 23, 30))
        self.assertIn("2 dic 2026", t)

    def test_es_honesto_no_predice_y_lleva_el_aviso_legal(self):
        t = self.mensaje([("BTC", "BUY", 1.84), ("ETH", "SELL", -2.31)], (40, 22, ts_cdmx(1, 9)))
        self.assertIn("no una predicción", t)
        self.assertIn(nt.AVISO, t)
        self.assertIn("No es asesoría financiera", t)
        bajo = t.lower()
        for palabra in PALABRAS_PROHIBIDAS:
            self.assertNotIn(palabra, bajo, palabra)

    def test_sin_registro_dice_que_apenas_empieza(self):
        t = self.mensaje([("BTC", "BUY", 1.0)])
        self.assertIn("todavía no hay lecturas con dirección medidas", t)
        self.assertNotIn("coincidieron", t)

    def test_pocas_lecturas_llevan_advertencia(self):
        t = self.mensaje([("BTC", "BUY", 1.0)], (10, 6, ts_cdmx(1, 9)))
        self.assertIn("de 10 lecturas con dirección ya medidas a 24 h, 6 coincidieron", t)
        self.assertIn("(60.0 %). ⚠️", t)
        self.assertIn("Con menos de 30 lecturas medidas", t)
        self.assertIn("moneda al aire", t)

    def test_con_muestra_suficiente_no_hay_advertencia_pero_sigue_la_referencia(self):
        t = self.mensaje([("BTC", "BUY", 1.0)], (40, 22, ts_cdmx(1, 9)))
        self.assertIn("(55.0 %).", t)
        self.assertNotIn("⚠️", t)
        self.assertNotIn("Con menos de", t)
        self.assertIn("moneda al aire", t)

    def test_cabe_en_un_mensaje_de_telegram(self):
        t = self.mensaje([("BTC", "BUY", 1.84), ("ETH", "SELL", -2.31)], (40, 22, ts_cdmx(1, 9)))
        self.assertLess(len(t), 3000)

    def test_no_incluye_saldos_llaves_ni_operaciones(self):
        t = self.mensaje([("BTC", "BUY", 1.84)], (40, 22, ts_cdmx(1, 9))).lower()
        for palabra in ("saldo", "llave", "token", "orden de", "posición", "compra ya", "vende ya"):
            self.assertNotIn(palabra, t, palabra)


class RegistroPropioTests(unittest.TestCase):
    T0 = ts_cdmx(1, 9)

    def lectura(self, senal="BUY", precio=1_000_000.0, **extra):
        return {"ts": self.T0, "simbolo": "BTC", "senal": senal, "precio": precio, **extra}

    def test_antes_de_24h_no_se_mide(self):
        self.assertIsNone(nt.resultado_a_24h(self.lectura(), 1_010_000.0, self.T0 + 24 * 3600 - 1))

    def test_alcista_acierta_si_el_precio_subio_y_falla_si_bajo(self):
        ahora = self.T0 + 24 * 3600
        r = nt.resultado_a_24h(self.lectura("BUY"), 1_010_000.0, ahora)
        self.assertEqual((r["resultado24"], r["cambio24_pct"]), ("acierto", 1.0))
        self.assertEqual(nt.resultado_a_24h(self.lectura("BUY"), 990_000.0, ahora)["resultado24"], "fallo")

    def test_bajista_acierta_si_el_precio_bajo_y_falla_si_subio(self):
        ahora = self.T0 + 25 * 3600
        self.assertEqual(nt.resultado_a_24h(self.lectura("SELL"), 990_000.0, ahora)["resultado24"], "acierto")
        self.assertEqual(nt.resultado_a_24h(self.lectura("SELL"), 1_010_000.0, ahora)["resultado24"], "fallo")

    def test_precio_igual_no_cuenta_como_acierto(self):
        ahora = self.T0 + 24 * 3600
        self.assertEqual(nt.resultado_a_24h(self.lectura("BUY"), 1_000_000.0, ahora)["resultado24"], "fallo")
        self.assertEqual(nt.resultado_a_24h(self.lectura("SELL"), 1_000_000.0, ahora)["resultado24"], "fallo")

    def test_pasadas_26h_queda_omitida_aunque_haya_precio(self):
        ahora = self.T0 + 26 * 3600 + 1
        self.assertEqual(nt.resultado_a_24h(self.lectura(), 1_010_000.0, ahora)["resultado24"], "omitida")
        self.assertEqual(nt.resultado_a_24h(self.lectura(), None, ahora)["resultado24"], "omitida")

    def test_sin_precio_ahora_se_reintenta_despues(self):
        self.assertIsNone(nt.resultado_a_24h(self.lectura(), None, self.T0 + 24 * 3600))
        self.assertIsNone(nt.resultado_a_24h(self.lectura(), 0, self.T0 + 24 * 3600))

    def test_lo_que_no_afirma_nada_o_ya_se_midio_no_se_mide(self):
        ahora = self.T0 + 24 * 3600
        self.assertIsNone(nt.resultado_a_24h(self.lectura("HOLD"), 1_010_000.0, ahora))
        self.assertIsNone(nt.resultado_a_24h(self.lectura(resultado24="acierto"), 1_010_000.0, ahora))
        self.assertIsNone(nt.resultado_a_24h({"ts": self.T0, "senal": "BUY"}, 1_010_000.0, ahora))   # sin precio guardado
        self.assertIsNone(nt.resultado_a_24h(self.lectura(precio="basura"), 1_010_000.0, ahora))

    def test_el_conteo_solo_usa_aciertos_y_fallos(self):
        guardadas = [self.lectura(resultado24="acierto"), self.lectura(resultado24="acierto", ts=self.T0 + 86400),
                     self.lectura(resultado24="fallo"), self.lectura(resultado24="omitida"),
                     self.lectura(), self.lectura("HOLD"), {"basura": 1}]
        evaluadas, aciertos, desde = nt.registro_propio(guardadas)
        self.assertEqual((evaluadas, aciertos, desde), (3, 2, self.T0))
        self.assertEqual(nt.registro_propio([]), (0, 0, 0.0))


class FlujoTests(unittest.TestCase):
    def preparar(self, modo="vista_previa", canal="@mi_canal", hora=8, ahora=None, **kw):
        self.red = RedFalsa()
        self.app = app_falsa(self.red, **kw)
        self.reloj = RelojFalso(ts_cdmx(3, 9) if ahora is None else ahora)
        self.noticia = nt.Noticia(self.app, modo=modo, canal=canal, hora=hora, reloj=self.reloj)
        return self.noticia

    def test_antes_de_la_hora_no_envia_ni_lee_mercado(self):
        n = self.preparar(ahora=ts_cdmx(3, 7, 59))
        n.app.obtener_velas_horarias = Mock()
        self.assertIsNone(n.revisar())
        self.assertEqual(self.red.telegram, [])
        n.app.obtener_velas_horarias.assert_not_called()

    def test_vista_previa_va_solo_al_chat_privado_y_con_encabezado(self):
        n = self.preparar("vista_previa")
        self.assertTrue(n.revisar())
        self.assertEqual(len(self.red.telegram), 1)
        chat, texto = self.red.telegram[0]
        self.assertEqual(chat, "12345")
        self.assertTrue(texto.startswith("🔎 VISTA PREVIA"))
        self.assertIn("lectura ALCISTA", texto)
        self.assertIn("⚪ Ethereum (ETH): sin dirección clara", texto)

    def test_publicar_va_al_canal_sin_encabezado_de_vista_previa(self):
        n = self.preparar("publicar")
        self.assertTrue(n.revisar())
        chat, texto = self.red.telegram[0]
        self.assertEqual(chat, "@mi_canal")
        self.assertNotIn("VISTA PREVIA", texto)
        self.assertTrue(texto.startswith("📰 Tendencia a 24 h según el bot"))

    def test_una_sola_vez_al_dia_y_otra_al_dia_siguiente(self):
        n = self.preparar()
        self.assertTrue(n.revisar())
        self.reloj.ahora += 3600
        self.assertIsNone(n.revisar())
        self.assertEqual(len(self.red.telegram), 1)
        self.reloj.ahora = ts_cdmx(4, 9)
        self.assertTrue(n.revisar())
        self.assertEqual(len(self.red.telegram), 2)

    def test_un_reinicio_no_repite_la_noticia_del_dia(self):
        self.preparar()
        self.assertTrue(self.noticia.revisar())
        otra = nt.Noticia(self.app, modo="vista_previa", canal="", hora=8, reloj=self.reloj)   # proceso nuevo, memoria vacía
        self.assertIsNone(otra.revisar())
        self.assertEqual(len(self.red.telegram), 1)

    def test_vista_previa_y_publicado_llevan_su_propio_aviso_del_dia(self):
        self.preparar("vista_previa")
        self.assertTrue(self.noticia.revisar())
        publicar = nt.Noticia(self.app, modo="publicar", canal="@mi_canal", hora=8, reloj=self.reloj)
        self.assertTrue(publicar.revisar())     # que haya salido la vista previa no cuenta como publicada
        self.assertEqual([c for c, _ in self.red.telegram], ["12345", "@mi_canal"])

    def test_si_telegram_falla_no_se_marca_como_enviada_y_reintenta(self):
        n = self.preparar()
        self.red.telegram_estado = 400
        self.assertFalse(n.revisar())
        self.assertNotIn("vista_previa", self.red.datos.get("noticia_tendencia", {}))
        self.assertNotIn("lecturas", self.red.datos.get("noticia_tendencia", {}))
        self.red.telegram_estado = 200
        self.reloj.ahora += 600
        self.assertTrue(n.revisar())
        self.assertEqual(len(self.red.telegram), 1)

    def test_si_telegram_no_responde_no_revienta(self):
        n = self.preparar()
        self.red.telegram_estado = 0
        self.assertFalse(n.revisar())

    def test_si_firebase_no_responde_no_arriesga_un_duplicado(self):
        n = self.preparar()
        self.red.firebase_estado = 500
        self.assertIsNone(n.revisar())
        self.assertEqual(self.red.telegram, [])

    def test_sin_datos_de_mercado_no_envia_y_lo_intenta_despues(self):
        n = self.preparar(velas={})
        self.assertIsNone(n.revisar())
        self.assertEqual(self.red.telegram, [])
        self.app._velas.update({"BTC": BAJA})
        self.reloj.ahora += 600
        self.assertTrue(n.revisar())
        self.assertIn("lectura BAJISTA", self.red.telegram[0][1])

    def test_guarda_la_noticia_y_las_lecturas_solo_en_su_ruta(self):
        n = self.preparar()
        n.revisar()
        raiz = self.red.datos
        self.assertEqual(set(raiz), {"noticia_tendencia"})
        guardado = raiz["noticia_tendencia"]
        self.assertEqual(guardado["vista_previa"]["fecha"], "2026-12-03")
        self.assertIn("lectura ALCISTA", guardado["vista_previa"]["texto"])
        btc = guardado["lecturas"]["2026-12-03_BTC"]
        self.assertEqual((btc["senal"], btc["simbolo"], btc["precio"]), ("BUY", "BTC", PRECIO_BTC))
        self.assertEqual(guardado["lecturas"]["2026-12-03_ETH"]["senal"], "HOLD")
        self.assertTrue(all(r[1].startswith("noticia_tendencia/") for r in self.red.escrituras))

    def test_mide_a_24h_las_lecturas_guardadas_y_la_noticia_siguiente_las_cuenta(self):
        n = self.preparar()
        n.revisar()                                   # día 3, 9:00: BUY de BTC al precio de Bitso de ese momento
        self.reloj.ahora = ts_cdmx(4, 9, 30)          # 24.5 h después
        self.app._bitso["btc_mxn"] = PRECIO_BTC * 1.02
        self.assertEqual(n.evaluar_pendientes(), 1)
        btc = self.red.datos["noticia_tendencia"]["lecturas"]["2026-12-03_BTC"]
        self.assertEqual((btc["resultado24"], btc["cambio24_pct"]), ("acierto", 2.0))   # +2 % desde la lectura
        self.assertNotIn("resultado24", self.red.datos["noticia_tendencia"]["lecturas"]["2026-12-03_ETH"])   # HOLD
        self.assertTrue(n.revisar())                  # día 4: ya sale con el registro propio
        texto = self.red.telegram[-1][1]
        self.assertIn("de 1 lecturas con dirección ya medidas a 24 h, 1 coincidieron", texto)
        self.assertIn("⚠️", texto)

    def test_no_pide_precio_ni_anota_dos_veces_y_respeta_el_intervalo(self):
        n = self.preparar()
        n.revisar()
        self.reloj.ahora = ts_cdmx(4, 9, 30)
        self.assertEqual(n.evaluar_pendientes(), 1)
        self.reloj.ahora += 60                         # dentro de los 30 min: ni lee
        self.assertEqual(n.evaluar_pendientes(), 0)
        self.reloj.ahora += nt.EVALUAR_CADA_SEGUNDOS   # ya toca, pero ya está medida
        self.app.obtener_precio_bitso = Mock()
        self.assertEqual(n.evaluar_pendientes(), 0)
        self.app.obtener_precio_bitso.assert_not_called()

    def test_antes_de_24h_no_pide_precio(self):
        n = self.preparar()
        n.revisar()
        self.reloj.ahora = ts_cdmx(4, 8, 0)           # 23 h después
        self.app.obtener_precio_bitso = Mock()
        self.assertEqual(n.evaluar_pendientes(), 0)
        self.app.obtener_precio_bitso.assert_not_called()

    def test_si_el_bot_estuvo_apagado_mas_de_26h_queda_omitida(self):
        n = self.preparar()
        n.revisar()
        self.reloj.ahora = ts_cdmx(5, 12)             # 51 h después
        self.app.obtener_precio_bitso = Mock()
        self.assertEqual(n.evaluar_pendientes(), 1)
        self.assertEqual(self.red.datos["noticia_tendencia"]["lecturas"]["2026-12-03_BTC"]["resultado24"], "omitida")
        self.app.obtener_precio_bitso.assert_not_called()   # ya no se puede medir: no gasta una llamada
        self.assertEqual(nt.registro_propio(self.red.datos["noticia_tendencia"]["lecturas"].values())[0], 0)

    def test_sin_precio_de_bitso_reintenta_en_la_proxima_revision(self):
        n = self.preparar()
        n.revisar()
        self.reloj.ahora = ts_cdmx(4, 9, 30)
        self.app._bitso["btc_mxn"] = None
        self.assertEqual(n.evaluar_pendientes(), 0)
        self.assertNotIn("resultado24", self.red.datos["noticia_tendencia"]["lecturas"]["2026-12-03_BTC"])
        self.reloj.ahora += nt.EVALUAR_CADA_SEGUNDOS
        self.app._bitso["btc_mxn"] = PRECIO_BTC * 0.99
        self.assertEqual(n.evaluar_pendientes(), 1)
        self.assertEqual(self.red.datos["noticia_tendencia"]["lecturas"]["2026-12-03_BTC"]["resultado24"], "fallo")

    def test_una_lectura_sin_precio_guardado_no_se_puede_medir_y_no_estorba(self):
        n = self.preparar(bitso={"btc_mxn": None, "eth_mxn": None}, velas={"BTC": None, "ETH": None},
                          binance={"BTC": SUBE})
        self.assertTrue(n.revisar())
        self.assertNotIn("precio", self.red.datos["noticia_tendencia"]["lecturas"]["2026-12-03_BTC"])
        self.reloj.ahora = ts_cdmx(4, 9, 30)
        self.app._bitso["btc_mxn"] = PRECIO_BTC
        self.assertEqual(n.evaluar_pendientes(), 0)

    def test_un_fallo_al_leer_el_registro_no_impide_la_noticia(self):
        n = self.preparar()
        n._ultima_evaluacion = 0.0
        with patch.object(n, "_leer_lecturas", side_effect=[RuntimeError("x"), {}]):
            # evaluar_pendientes lo absorbe; revisar vuelve a leer y envía
            self.assertTrue(n.revisar())


class IniciarTests(unittest.TestCase):
    def iniciar(self, **secretos):
        app = app_falsa(RedFalsa(), secretos=secretos)
        for nombre in ("FIREBASE_CONFIGURADO", "TOKEN_TELEGRAM", "CHAT_ID_TELEGRAM"):
            if nombre in secretos:
                setattr(app, nombre, secretos.pop(nombre))
        with patch.object(nt.threading, "Thread") as hilo:
            resultado = nt.iniciar(app)
        return resultado, hilo

    def test_apagada_por_defecto_o_con_un_modo_invalido(self):
        self.assertIsNone(self.iniciar()[0])
        self.assertIsNone(self.iniciar(NOTICIA_TENDENCIA="no")[0])
        resultado, hilo = self.iniciar(NOTICIA_TENDENCIA="siempre")
        self.assertIsNone(resultado)
        hilo.assert_not_called()

    def test_vista_previa_arranca_el_hilo(self):
        resultado, hilo = self.iniciar(NOTICIA_TENDENCIA="vista_previa")
        self.assertIsNotNone(resultado)
        hilo.assert_called_once()
        self.assertTrue(hilo.call_args.kwargs["daemon"])

    def test_guion_y_mayusculas_se_aceptan(self):
        self.assertIsNotNone(self.iniciar(NOTICIA_TENDENCIA="Vista-Previa")[0])

    def test_publicar_con_canal_invalido_se_queda_en_vista_previa(self):
        app = app_falsa(RedFalsa(), secretos={"NOTICIA_TENDENCIA": "publicar", "NOTICIA_TENDENCIA_ID": "mi canal"})
        with patch.object(nt.threading, "Thread"), patch.object(nt, "Noticia", wraps=nt.Noticia) as clase:
            self.assertIsNotNone(nt.iniciar(app))
        self.assertEqual(clase.call_args.kwargs["modo"], "vista_previa")

    def test_publicar_con_canal_valido_publica_y_lee_la_hora(self):
        app = app_falsa(RedFalsa(), secretos={"NOTICIA_TENDENCIA": "publicar", "NOTICIA_TENDENCIA_ID": "@mi_canal",
                                              "NOTICIA_TENDENCIA_HORA": "7"})
        with patch.object(nt.threading, "Thread"), patch.object(nt, "Noticia", wraps=nt.Noticia) as clase:
            nt.iniciar(app)
        self.assertEqual((clase.call_args.kwargs["modo"], clase.call_args.kwargs["canal"], clase.call_args.kwargs["hora"]),
                         ("publicar", "@mi_canal", 7))

    def test_hora_invalida_o_fuera_de_rango_usa_un_valor_seguro(self):
        for valor, esperado in (("abc", 8), ("99", 23), ("-3", 0)):
            app = app_falsa(RedFalsa(), secretos={"NOTICIA_TENDENCIA": "vista_previa", "NOTICIA_TENDENCIA_HORA": valor})
            with patch.object(nt.threading, "Thread"), patch.object(nt, "Noticia", wraps=nt.Noticia) as clase:
                nt.iniciar(app)
            self.assertEqual(clase.call_args.kwargs["hora"], esperado, valor)

    def test_sin_firebase_o_sin_telegram_queda_apagada(self):
        self.assertIsNone(self.iniciar(NOTICIA_TENDENCIA="vista_previa", FIREBASE_CONFIGURADO=False)[0])
        self.assertIsNone(self.iniciar(NOTICIA_TENDENCIA="vista_previa", TOKEN_TELEGRAM="")[0])
        self.assertIsNone(self.iniciar(NOTICIA_TENDENCIA="vista_previa", CHAT_ID_TELEGRAM="")[0])

    def test_publicar_no_necesita_chat_privado(self):
        resultado, _ = self.iniciar(NOTICIA_TENDENCIA="publicar", NOTICIA_TENDENCIA_ID="@mi_canal", CHAT_ID_TELEGRAM="")
        self.assertIsNotNone(resultado)


class LimitesDelModuloTests(unittest.TestCase):
    """Lo que el módulo promete no hacer, comprobado en su código."""

    @classmethod
    def setUpClass(cls):
        cls.fuente = (ROOT / "noticia_tendencia.py").read_text(encoding="utf-8")
        cls.codigo = re.sub(r'""".*?"""', "", cls.fuente, flags=re.S)    # sin la documentación

    def test_no_importa_la_app_ni_streamlit(self):
        self.assertNotRegex(self.codigo, r"(?m)^\s*(import|from)\s+(app|streamlit)\b")

    def test_solo_escribe_en_su_ruta_de_firebase(self):
        rutas = re.findall(r"_url_registro\(([^)]*)\)", self.codigo)
        self.assertTrue(rutas)
        for ruta in rutas:
            self.assertIn("RUTA_REGISTRO", ruta, ruta)
        self.assertNotIn("requests.delete", self.codigo)
        self.assertNotIn("URL_FIREBASE", self.codigo)

    def test_no_toca_bitso_con_llaves_ni_ordenes_ni_ias(self):
        for nombre in ("colocar_orden", "cancelar_orden", "auto_comprar", "_crear_cabecera_autenticacion",
                       "LLAVE_API_BITSO", "MODO_REAL", "consultar_gemini", "obtener_segunda_opinion"):
            self.assertNotIn(nombre, self.codigo, nombre)

    def test_usa_la_regla_del_bot_en_lugar_de_copiarla(self):
        self.assertIn("app.analisis_horario(serie)", self.codigo)
        self.assertNotIn("calcular_ema", self.codigo)
        self.assertNotIn("calcular_rsi", self.codigo)

    def test_el_worker_la_arranca_dentro_de_un_try(self):
        worker = (ROOT / "worker.py").read_text(encoding="utf-8")
        self.assertRegex(worker, r"try:[^\n]*\n\s+import noticia_tendencia\n\s+noticia_tendencia\.iniciar\(modulo\)\n\s+except Exception:\n\s+traceback\.print_exc\(\)")

    def test_variables_propias_distintas_de_las_del_resumen_y_las_senales(self):
        for nombre in ("NOTICIA_TENDENCIA", "NOTICIA_TENDENCIA_ID", "NOTICIA_TENDENCIA_HORA"):
            self.assertIn(f'"{nombre}"', self.codigo)
        self.assertNotIn("TELEGRAM_CANAL_ID", self.codigo)
        self.assertNotIn("CANAL_RESUMEN", self.codigo)


if __name__ == "__main__":
    unittest.main()
