"""Muestra la página original del dashboard (panel_original/pagina.html) con el Asistente IA al lado.

panel_original/index.html se arma al iniciar con:
  - base.css: variables de color y tipografía del tema del Claude Dashboard,
  - d3.min.js: librería de gráficos que usa la página,
  - shim.js: reemplaza el entorno de claude.ai (window.dash) y carga los datos,
  - pagina.html: la página original, sin cambios,
  - ia.css / ia.js: el panel del Asistente IA (chat, tablas, gráficos y acciones sobre el dashboard).
Para actualizar el diseño basta con reemplazar pagina.html por la nueva versión del dashboard.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

import pandas as pd
import streamlit.components.v1 as components

import calc

CARPETA = Path(__file__).parent / "panel_original"

# Columnas que la página lee de cada archivo (se manda solo eso para que cargue rápido)
COLUMNAS = {
    "inventario": ["sku", "producto", "proveedor", "categoria", "grupo", "subgrupo", "stock", "valor", "estado", "clase", "masterpack", "m3_masterpack"],
    "sellout_mes": ["mes", "canal", "interco", "venta", "costo_sin_igv", "unidades", "tickets", "lineas"],
    "sellout_proveedor": ["mes", "canal", "interco", "id_proveedor", "proveedor", "venta", "costo_sin_igv", "unidades", "tickets", "skus"],
    "almacenes_real": ["id", "almacen", "capacidad", "usado_alfa", "usado_toru", "usado_total", "libre", "pct_total", "pct_alfa", "pct_toru", "vitrina", "uni_alfa", "uni_toru", "monto_alfa", "monto_toru"],
    "abc_xyz_nuevo": ["empresa", "producto_id", "producto", "categoria", "segmento", "stock", "valor", "venta_mes", "pct_venta"],
    "cc_maestro": ["empresa", "fecha", "id_proceso", "almacen", "desc_proceso", "articulo", "descripcion", "um", "stock", "conteo",
                   "reconteo1", "reconteo2", "diferencia", "costo_unitario", "total", "proveedor", "grupo", "subgrupo", "marca", "nro_ajuste"],
    "cc_causas": ["empresa", "id_proceso", "articulo", "causa", "estado", "observacion"],
    "cc_historia": ["empresa", "fecha", "id_proceso", "almacen", "desc_proceso", "articulo", "descripcion", "um", "stock", "conteo",
                    "reconteo1", "reconteo2", "diferencia", "costo_unitario", "total", "proveedor", "grupo", "subgrupo", "marca", "nro_ajuste"],
    "compras_ventas_inv": ["Empresa", "TipoInfo", "Anio", "Mes", "TotalValor"],
    "ventas_canal": ["Empresa", "Anio", "Mes", "Inmediato", "PorRecoger", "Express", "Reparto", "Web", "Otros", "VentaTotal", "CostoTotal",
                     "Margen", "MargenPct", "MetaMensual", "Diferencia", "Cumplimiento", "Estado"],
    "ventas_diaria": ["Empresa", "Fecha", "DiaSemana", "DiaSemanaNombre", "Inmediato", "PorRecoger", "Express", "Reparto", "Web",
                      "Otros", "VentaDia", "CostoDia"],
    "cc_cot": list("kdcfuxr"),
    "cc_cotd": list("kcanvxsz"),
    "cc_cotl": list("kcvralutfmqnpdx"),
}
_NUMERO = re.compile(r"^-?\d+(\.\d+)?$")


def _tipado(v):
    """Como el runtime del panel exportado: '' -> null y los textos que parecen número -> número,
    salvo los códigos con cero a la izquierda ('001', '030930730'), que siguen siendo texto."""
    if isinstance(v, str):
        if v == "":
            return None
        if _NUMERO.match(v) and not _CERO.match(v):
            return int(v) if "." not in v else float(v)
    return v


_CERO = re.compile(r"^-?0\d")
# nombre en la página -> nombre del archivo en la app
ORIGEN = {"almacenes_real": "almacenes", "abc_xyz_nuevo": "abc_xyz"}


def _sello() -> str:
    """Huella de los archivos de la página: cambia con cada versión y obliga al navegador a bajarlos de nuevo."""
    h = hashlib.sha1()
    for n in ("base.css", "ia.css", "d3.min.js", "shim.js", "ia.js", "hist.js"):
        h.update((CARPETA / n).read_bytes())
    return h.hexdigest()[:10]


# Arreglos que se aplican a pagina.html al armar el index (así la página se reemplaza tal cual sale de Claude).
# - Math.min(...arr) revienta la pila del navegador con arreglos grandes: aquí el conteo trae ~140 mil filas
#   (el acumulado de SharePoint), no solo el último proceso como en el panel de Claude.
# - render() solo dibuja el módulo de conteo en la pestaña cc; "Conteo general" (cg) es el mismo módulo con otra
#   vista, así que al entrar directo a cg quedaban vacías la estadística y las tablas.
ARREGLOS_PAGINA = {"Math.min(...fechas)": "d3.min(fechas)", "Math.max(...fechas)": "d3.max(fechas)",
                   "if(page==='cc'){try{drawCC();}": "if(page==='cc'||page==='cg'){try{drawCC();}",
                   # Tendencia diaria e Historial por SKU son de Conteo general (#cc-gen, oculto en Conteo cíclico): no se
                   # recalculan en cada cambio del calendario si no se ven; al abrir Conteo general se dibujan
                   "try{drawCCHist(db);}": "if(document.getElementById('pg-cc').classList.contains('cg'))try{drawCCHist(db);}"}


def _armar_index() -> None:
    pagina = (CARPETA / "pagina.html").read_text(encoding="utf-8")
    for viejo, nuevo in ARREGLOS_PAGINA.items():
        pagina = pagina.replace(viejo, nuevo)
    v = _sello()
    # hist.js (calendario de procesos e histórico por año) viene aparte en el zip: misma versión que lo demás
    pagina = pagina.replace('<script src="hist.js"></script>', f'<script src="hist.js?v={v}"></script>')
    html = f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tablero de control principal</title>
<link rel="stylesheet" href="base.css?v={v}">
<link rel="stylesheet" href="ia.css?v={v}">
<script src="d3.min.js?v={v}"></script>
<script src="shim.js?v={v}"></script>
</head><body>
<div id="ia-wrap">
<main id="ia-main">
<div id="dash-error" hidden></div>
{pagina}
</main>
<aside id="ia-panel" aria-label="Asistente IA"></aside>
</div>
<button id="ia-handle" type="button" title="Mostrar u ocultar el Asistente IA" aria-label="Mostrar u ocultar el Asistente IA">»</button>
<script src="ia.js?v={v}"></script>
</body></html>"""
    destino = CARPETA / "index.html"
    if not destino.exists() or destino.read_text(encoding="utf-8") != html:
        destino.write_text(html, encoding="utf-8")


_armar_index()
_componente = components.declare_component("panel_original", path=str(CARPETA))


def _limpio(v):
    if v is None:
        return None
    if hasattr(v, "item"):
        v = v.item()
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


def preparar_datos(ds: dict[str, pd.DataFrame]) -> tuple[str, str]:
    """Escribe los datos de la página en panel_original/datos_<versión>.json y devuelve (archivo, versión)."""
    tablas = {}
    for nombre, cols in COLUMNAS.items():
        df = ds.get(ORIGEN.get(nombre, nombre))
        if df is None:
            df = pd.DataFrame(columns=cols)
        if nombre == "cc_cotl" and "d" in df.columns and "cc_cotd" in ds and "a" in ds["cc_cotd"].columns:
            # la descripción solo viaja para los artículos que no están en cc_cotd (así pesa menos)
            con_det = set(ds["cc_cotd"]["a"].astype(str))
            df = df.assign(d=df["d"].where(~df["a"].astype(str).isin(con_det), ""))
        cols = [c for c in cols if c in df.columns]
        conv = (lambda v: _tipado(_limpio(v))) if nombre in calc.TIPADO_PANEL else _limpio
        tablas[nombre] = {"cols": cols, "rows": [[conv(v) for v in fila] for fila in df[cols].itertuples(index=False, name=None)]}
    texto = json.dumps(tablas, ensure_ascii=False, separators=(",", ":"))
    version = hashlib.md5(texto.encode()).hexdigest()[:16]
    archivo = f"datos_{version}.json"
    destino = CARPETA / archivo
    if not destino.exists():
        destino.write_text(texto, encoding="utf-8")
        # deja solo los 5 archivos de datos más recientes
        viejos = sorted(CARPETA.glob("datos_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[5:]
        for p in viejos:
            try:
                p.unlink()
            except OSError:
                pass
    return archivo, version


def guardar_historico(nombre: str, obj: dict) -> str:
    """Deja un año del histórico (hy<año>) o la tabla de artículos (cc_art) en panel_original/historico/ y devuelve
    su ruta, que la página pide solo cuando el calendario llega a ese año."""
    texto = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    carpeta = CARPETA / "historico"
    carpeta.mkdir(exist_ok=True)
    archivo = f"{nombre}_{hashlib.md5(texto.encode()).hexdigest()[:12]}.json"
    if not (carpeta / archivo).exists():
        (carpeta / archivo).write_text(texto, encoding="utf-8")
    for p in carpeta.glob(f"{nombre}_*.json"):     # deja solo la versión vigente de ese dato
        if p.name != archivo:
            try:
                p.unlink()
            except OSError:
                pass
    return f"historico/{archivo}"


def mostrar(archivo: str, version: str, key: str = "panel", **estado):
    """Dibuja el dashboard + asistente. Devuelve el último evento del panel (pregunta, insights, reiniciar) o None."""
    return _componente(data_url=archivo, version=version, key=key, default=None, **estado)
