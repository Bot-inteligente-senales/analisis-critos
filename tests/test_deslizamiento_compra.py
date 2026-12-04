"""Guarda de deslizamiento de la compra automática.

Antes de mandar una orden de mercado, auto_comprar vuelve a leer el precio de Bitso y, si se movió
más del tope desde que se calculó la señal (o no se pudo leer), no compra. Solo puede impedir una
compra: nunca crea una, y no se aplica a las ventas para no dejar atrapada una posición.

Importar app.py ejecuta el panel, así que se extraen sus funciones mediante AST (igual que
test_firebase_protections.py).
"""

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
ARBOL = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))


def cargar_funciones(nombres, contexto):
    nodos = [n for n in ARBOL.body if isinstance(n, ast.FunctionDef) and n.name in nombres]
    assert {n.name for n in nodos} == set(nombres)
    exec(compile(ast.Module(body=nodos, type_ignores=[]), "app.py", "exec"), contexto)
    return contexto


def cargar_asignacion(nombre, contexto):
    nodos = [n for n in ARBOL.body
             if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == nombre for t in n.targets)]
    assert len(nodos) == 1, f"No encontré una sola asignación de {nombre}"
    exec(compile(ast.Module(body=nodos, type_ignores=[]), "app.py", "exec"), contexto)
    return contexto[nombre]


class Estado(dict):
    """Simula el acceso por atributo del estado de Streamlit."""

    def __getattr__(self, nombre):
        return self[nombre]

    def __setattr__(self, nombre, valor):
        self[nombre] = valor


PRECIO_SENAL = 1_000_000.0


class CompraConGuardaTests(unittest.TestCase):
    def armar(self, precio_bitso, tope=0.5, precio_fill=None):
        """Contexto mínimo para ejecutar auto_comprar hasta la orden, con todo lo externo simulado."""
        precio_fill = precio_fill if precio_fill is not None else (precio_bitso or PRECIO_SENAL)
        self.ss = Estado(
            posiciones={"BTC": 0.0, "ETH": 0.0}, precio_entrada={"BTC": 0.0, "ETH": 0.0},
            precio_maximo={"BTC": 0.0, "ETH": 0.0}, ops_del_dia=0, monto_del_dia=0.0, operaciones=[],
        )
        self.est = {"pausado": False, "motivo": "", "perdidas_seguidas": 0,
                    "costo": {"BTC": 0.0, "ETH": 0.0}}

        def fills(oid, simbolo):
            cantidad = 49.0 / precio_fill
            return {"mayor": cantidad, "menor": 49.0, "com_mxn": 0.0, "com_mayor": 0.0, "precio": precio_fill}

        self.ctx = cargar_funciones({"auto_comprar"}, {
            "st": SimpleNamespace(session_state=self.ss),
            "_auto_puede_operar": lambda: (True, ""),
            "_auto_estado": lambda: self.est,
            "avisar": Mock(),
            "_auto_aviso": Mock(),
            "MONTO_AUTOMATICO": 50.0,
            "MONTO_MAXIMO_DIARIO": 100.0,
            "COMISION": 0.006,
            "AUTO_LIBROS": {"BTC": "btc_mxn", "ETH": "eth_mxn"},
            "AUTO_TP_PCT": 5.0,
            "AUTO_SL_PCT": 1.0,
            "DESLIZAMIENTO_MAXIMO_PCT": tope,
            "obtener_saldo_bitso": Mock(return_value={"mxn": {"available": 1000.0}}),
            "obtener_precio_bitso": Mock(return_value=precio_bitso),
            "_auto_redondear": lambda c: int(max(0.0, c) * 1e8) / 1e8,
            "colocar_orden_bitso": Mock(return_value={"oid": "abc"}),
            "_auto_fills": fills,
            "_auto_guardar": Mock(return_value=True),
            "guardar_datos": lambda: (True, ""),
            "coincidencia_ias": lambda *args: "SI",
            "datetime": SimpleNamespace(now=lambda: "ahora"),
        })
        return self.ctx

    def comprar(self, ctx):
        ctx["auto_comprar"]("BTC", PRECIO_SENAL, 80.0, True, None)

    def test_compra_normal_si_el_precio_casi_no_se_movio(self):
        ctx = self.armar(PRECIO_SENAL * 1.002)
        self.comprar(ctx)
        ctx["obtener_precio_bitso"].assert_called_once_with("btc_mxn")
        ctx["colocar_orden_bitso"].assert_called_once()
        self.assertEqual(ctx["colocar_orden_bitso"].call_args.args[:2], ("btc_mxn", "buy"))
        self.assertEqual(self.ss["ops_del_dia"], 1)

    def test_no_compra_si_el_precio_subio_mas_del_tope(self):
        ctx = self.armar(PRECIO_SENAL * 1.008)
        self.comprar(ctx)
        ctx["colocar_orden_bitso"].assert_not_called()

    def test_no_compra_si_el_precio_bajo_mas_del_tope(self):
        """Una caída fuerte tras la señal también la deja vieja: no se compra."""
        ctx = self.armar(PRECIO_SENAL * 0.992)
        self.comprar(ctx)
        ctx["colocar_orden_bitso"].assert_not_called()

    def test_justo_dentro_del_tope_si_compra_y_justo_fuera_no(self):
        for factor, debe_comprar in ((1.0049, True), (1.0051, False), (0.9954, True), (0.9946, False)):
            with self.subTest(factor=factor):
                ctx = self.armar(PRECIO_SENAL * factor)
                self.comprar(ctx)
                self.assertEqual(ctx["colocar_orden_bitso"].called, debe_comprar)

    def test_no_compra_si_no_se_pudo_leer_el_precio(self):
        for lectura in (None, 0, -5.0):
            with self.subTest(lectura=lectura):
                ctx = self.armar(lectura)
                self.comprar(ctx)
                ctx["colocar_orden_bitso"].assert_not_called()
                self.assertIn("precio", ctx["_auto_aviso"].call_args.args[0])

    def test_omitir_avisa_el_motivo_y_el_porcentaje(self):
        ctx = self.armar(PRECIO_SENAL * 1.008)
        self.comprar(ctx)
        texto = ctx["_auto_aviso"].call_args.args[0]
        self.assertIn("omitida", texto)
        self.assertIn("BTC", texto)
        self.assertIn("+0.80%", texto)

    def test_omitir_no_toca_el_estado_ni_lo_guarda(self):
        ctx = self.armar(PRECIO_SENAL * 1.02)
        self.comprar(ctx)
        ctx["_auto_guardar"].assert_not_called()
        self.assertEqual(self.ss["ops_del_dia"], 0)
        self.assertEqual(self.ss["monto_del_dia"], 0.0)
        self.assertEqual(self.ss["posiciones"]["BTC"], 0.0)
        self.assertEqual(self.est["costo"]["BTC"], 0.0)
        self.assertEqual(self.ss["operaciones"], [])

    def test_con_tope_amplio_el_costo_sigue_sin_pasar_del_monto(self):
        """La cantidad se calcula con el precio de ahora, no con el de la señal."""
        ctx = self.armar(PRECIO_SENAL * 1.03, tope=5.0)
        self.comprar(ctx)
        cantidad = float(ctx["colocar_orden_bitso"].call_args.args[2])
        self.assertLessEqual(cantidad * PRECIO_SENAL * 1.03, 50.0)

    def test_el_aviso_de_compra_dice_el_deslizamiento_contra_la_senal(self):
        ctx = self.armar(PRECIO_SENAL * 1.002, precio_fill=PRECIO_SENAL * 1.003)
        self.comprar(ctx)
        texto = ctx["_auto_aviso"].call_args.args[0]
        self.assertIn("COMPRA AUTOMÁTICA", texto)
        self.assertIn("Deslizamiento", texto)
        self.assertIn("+0.30%", texto)


class TopeConfigurableTests(unittest.TestCase):
    def valor(self, secreto):
        contexto = cargar_funciones({"_a_decimal"}, {"_secreto": lambda nombre, defecto: secreto})
        return cargar_asignacion("DESLIZAMIENTO_MAXIMO_PCT", contexto)

    def test_por_defecto_es_medio_por_ciento(self):
        self.assertEqual(self.valor(0.5), 0.5)

    def test_texto_invalido_cae_al_valor_por_defecto(self):
        self.assertEqual(self.valor("abc"), 0.5)
        self.assertEqual(self.valor(None), 0.5)

    def test_se_puede_configurar_dentro_de_los_limites(self):
        self.assertEqual(self.valor("0.3"), 0.3)
        self.assertEqual(self.valor("2"), 2.0)

    def test_los_extremos_se_acotan(self):
        self.assertEqual(self.valor("0"), 0.05)
        self.assertEqual(self.valor("-1"), 0.05)
        self.assertEqual(self.valor("99"), 5.0)


if __name__ == "__main__":
    unittest.main()
