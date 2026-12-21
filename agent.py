"""Asistente de IA del panel (Anthropic Claude con herramientas).

El agente responde preguntas sobre los datos del panel, muestra tablas y gráficos en el chat
y puede mover los filtros y pestañas del dashboard. Herramientas:
  - query_business_database: métricas agrupadas por una dimensión, con rango de fechas y filtros.
  - consultar_sql: SELECT libre (DuckDB, solo lectura) sobre las vistas del panel.
  - calcular: calculadora exacta para las operaciones que el agente escribe (variaciones, participaciones, ritmos).
  - mostrar_tabla: muestra al usuario el resultado de una consulta como tabla.
  - mostrar_grafico: dibuja un gráfico en el chat o en el dashboard.
  - quitar_bloque: retira un bloque del turno que salió mal, antes de que el usuario lo vea.
  - controlar_dashboard: cambia pestaña, periodo, empresa y los detalles de Ventas, Compras, ABC-XYZ, almacenes y conteo.
  - simular_descuento / planificar_compra: calculadoras de descuento y de compra sugerida (se responden en el chat).
  - tablero_ejecutivo: indicadores de gerencia calculados en código, con meta y semáforo (gerencia.py).
  - mostrar_kpis / mostrar_alertas / mostrar_ficha: tarjetas de cifras (con semáforo, meta y tendencia), alertas y ficha de un producto.
  - sugerir_acciones: botones con las siguientes preguntas, que el usuario envía con un clic.
  - generar_informe: junta los bloques del turno en un informe para descargar en PDF.
  - generar_excel: arma un .xlsx descargable con una hoja por consulta SQL (excel_reporte.py).
"""
from __future__ import annotations

import ast
import base64
import json
import math
import operator
from datetime import date, datetime, timedelta, timezone
import re
import time
import unicodedata

import duckdb
import numpy as np
import pandas as pd

import calc
import enrutador
import excel_reporte
import gerencia

MODELO_POR_DEFECTO = "claude-sonnet-5-5"
MAX_PASOS = 16   # un informe necesita varias consultas
MAX_FILAS_MODELO = 200
MAX_FILAS_TABLA = 60
MES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
PESTANAS = {"panel": "pn", "politica": "po", "almacen": "alm", "conteo": "cc", "conteo_general": "cg", "seguimiento": "sg"}
PESTANAS_TXT = {"pn": "Panel de control", "po": "Política por segmento", "alm": "Capacidad de almacén", "pl": "Planificación",
                "cc": "Conteo cíclico", "cg": "Conteo general", "sg": "Seguimiento de proveedores"}


def _norm(s) -> str:
    s = unicodedata.normalize("NFD", str(s or "")).encode("ascii", "ignore").decode()
    return s.lower().strip()


def _clave(s) -> str:
    """Texto sin tildes, espacios ni signos, para comparar nombres (L'OREAL = loreal)."""
    return re.sub(r"[^a-z0-9]", "", _norm(s))


def mes_txt(m: str) -> str:
    return f"{MES[int(m[5:7]) - 1]} {m[:4]}"


def _py(v):
    """Convierte valores de numpy/pandas a tipos JSON."""
    if v is None:
        return None
    if hasattr(v, "item"):
        v = v.item()
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if isinstance(v, (pd.Timestamp,)):
        return v.isoformat()
    return v


# ----------------------------------------------------------------------------
# Vistas de negocio (Data Mart en memoria)
# ----------------------------------------------------------------------------
def ventas_por_canal(vc: pd.DataFrame | None) -> pd.DataFrame:
    """dashboard_evolucion_ventas con nombres en minúscula y el mes como YYYY-MM."""
    # El costo de ese archivo viene incompleto (da márgenes de 45 a 92 %, cuando el sell out detallado da cerca de 9 %):
    # costo_total, margen y margen_pct no se exponen, para que el bot no calcule un margen con ellos.
    cols = ["empresa", "mes", "anio", "inmediato", "por_recoger", "express", "reparto", "web", "otros", "venta_total",
            "cuota", "diferencia", "cumplimiento", "estado"]
    if vc is None or len(vc) == 0:
        return pd.DataFrame(columns=cols)
    d = vc.rename(columns=lambda c: str(c).strip().lower())
    d = d.rename(columns={"porrecoger": "por_recoger", "ventatotal": "venta_total", "costototal": "costo_total", "margenpct": "margen_pct",
                          "metamensual": "cuota", "pedidoexpress": "express", "sincanal": "otros"})
    d = d[d["empresa"].astype(str).str.strip() != ""].copy()
    d["empresa"] = d["empresa"].astype(str).str.strip().str.upper()
    anio = pd.to_numeric(d["anio"], errors="coerce")
    mes = pd.to_numeric(d["mes"], errors="coerce")
    d = d[anio.notna() & mes.notna()].copy()
    d["anio"] = anio[d.index].astype(int)
    d["mes"] = d["anio"].astype(str) + "-" + mes[d.index].astype(int).astype(str).str.zfill(2)
    for c in cols:
        if c not in d.columns:
            d[c] = None
    for c in cols[3:-1]:
        d[c] = pd.to_numeric(d[c], errors="coerce")
    return d[cols].sort_values(["mes", "empresa"]).reset_index(drop=True)


def compras_ventas_inventario(cv: pd.DataFrame | None) -> pd.DataFrame:
    """dashboard_compras_ventas_inv (formato largo) → una fila por empresa y mes con compra, venta e inventario."""
    cols = ["empresa", "mes", "anio", "compra", "venta", "inventario", "compra_venta"]
    if cv is None or len(cv) == 0:
        return pd.DataFrame(columns=cols)
    d = cv.rename(columns=lambda c: str(c).strip().lower())
    d = d[d["empresa"].astype(str).str.strip() != ""].copy()
    anio, mes = pd.to_numeric(d["anio"], errors="coerce"), pd.to_numeric(d["mes"], errors="coerce")
    d = d[anio.notna() & mes.notna()].copy()
    d["empresa"] = d["empresa"].astype(str).str.strip().str.upper()
    d["anio"] = anio[d.index].astype(int)
    d["mes"] = d["anio"].astype(str) + "-" + mes[d.index].astype(int).astype(str).str.zfill(2)
    d["tipo"] = d["tipoinfo"].astype(str).str.strip().str.upper().map({"SELLIN": "compra", "SELLOUT": "venta", "INVENTARIO": "inventario"})
    d["valor"] = pd.to_numeric(d["totalvalor"], errors="coerce")
    t = d[d["tipo"].notna()].pivot_table(index=["empresa", "mes", "anio"], columns="tipo", values="valor", aggfunc="sum").reset_index()
    for c in ("compra", "venta", "inventario"):
        if c not in t.columns:
            t[c] = np.nan
    t["compra_venta"] = t["compra"] / t["venta"].where(t["venta"] != 0)
    return t[cols].sort_values(["mes", "empresa"]).reset_index(drop=True)


def meses_panel(R: dict, V: dict) -> list[str]:
    """Meses que ofrece el filtro de periodo del panel (los de Ventas por mes; si no hay, los del sell out)."""
    vc = V.get("vw_ventas_canal", (None,))[0]
    if vc is not None and len(vc):
        return sorted(vc["mes"].unique())
    return list(R["meses"])


def unir_conteo(historia: pd.DataFrame | None, vigente: pd.DataFrame | None) -> pd.DataFrame | None:
    """Como el dashboard: todo el histórico que no viene en el archivo vigente, más lo vigente."""
    if historia is None or len(historia) == 0:
        return vigente
    if vigente is None or len(vigente) == 0:
        return historia
    clave = lambda d: d["empresa"].astype(str) + "|" + d["id_proceso"].astype(str) + "|" + d["almacen"].astype(str) + "|" + d["articulo"].astype(str)
    nuevos = set(clave(vigente))
    return pd.concat([historia[~clave(historia).isin(nuevos)], vigente], ignore_index=True)


def conteo_ciclico(cc: pd.DataFrame | None) -> pd.DataFrame:
    """Normaliza el conteo como lo hace el dashboard (cc_base): conteo final, diferencia, valor, resultado y prioridad."""
    cols = ["empresa", "fecha", "id_proceso", "almacen", "desc_proceso", "articulo", "descripcion", "um", "stock", "conteo",
            "reconteo1", "reconteo2", "costo_unitario", "proveedor", "grupo", "subgrupo", "marca", "nro_ajuste"]
    if cc is None or len(cc) == 0:
        return pd.DataFrame(columns=cols + ["conteo_final", "diferencia", "valor", "resultado", "prioridad"])
    df = cc.reindex(columns=cols).copy()
    for c in ("stock", "conteo", "reconteo1", "reconteo2", "costo_unitario"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0)
    final = df["reconteo2"].where(df["reconteo2"] != 0, df["reconteo1"].where(df["reconteo1"] != 0, df["conteo"]))
    df["conteo_final"] = final
    df["diferencia"] = final - df["stock"]
    df["valor"] = df["diferencia"] * df["costo_unitario"]
    df["resultado"] = np.where(df["diferencia"] < 0, "Faltante", np.where(df["diferencia"] > 0, "Sobrante",
                               np.where((df["stock"] == 0) & (final == 0), "Sin stock", "Cuadra")))
    a = df["diferencia"].abs()
    df["prioridad"] = np.where(a >= 8, "Alta", np.where(a >= 3, "Media", np.where(a > 0, "Baja", "")))
    return df


def dias_habiles(meses) -> pd.DataFrame:
    """Calendario de días hábiles (lunes a sábado) por mes y cuántos tienen ya la venta cargada. Con él se compara
    un mes en curso con uno cerrado por su ritmo (venta por día hábil) y no por el total. Depende de hoy y del
    corte de ventas, así que la sesión lo recalcula en cada turno."""
    h, c = gerencia.hoy(), gerencia.corte_ventas()
    actual = f"{h.year}-{h.month:02d}"
    filas = []
    for m in sorted({str(x) for x in meses if re.fullmatch(r"\d{4}-\d{2}", str(x))} | {actual}):
        y, mm = int(m[:4]), int(m[5:7])
        total = gerencia.habiles(y, mm)[1]
        if (y, mm) < (c.year, c.month):
            trans = total
        elif (y, mm) == (c.year, c.month):
            trans = gerencia.habiles(y, mm, c.day)[0]
        else:
            trans = 0
        filas.append({"mes": m, "dias_habiles": total, "dias_transcurridos": trans, "en_curso": int(m == actual)})
    return pd.DataFrame(filas, columns=["mes", "dias_habiles", "dias_transcurridos", "en_curso"])


def vistas(ds: dict, R: dict) -> dict[str, tuple[pd.DataFrame, str]]:
    sp = ds["sellout_proveedor"]
    ventas = pd.DataFrame({
        "mes": sp["mes"], "canal": sp["canal"], "interco": pd.to_numeric(sp["interco"], errors="coerce").fillna(0).astype(int),
        "id_proveedor": sp["id_proveedor"], "proveedor": sp["proveedor"], "venta": sp["venta"].fillna(0),
        "costo_igv": sp["costo_sin_igv"].fillna(0) * calc.IGV, "unidades": sp["unidades"].fillna(0),
        "tickets": sp["tickets"].fillna(0), "skus": sp["skus"].fillna(0)})
    ventas["margen"] = ventas["venta"] - ventas["costo_igv"]
    sm = ds["sellout_mes"]
    ventas_mes = pd.DataFrame({
        "mes": sm["mes"], "canal": sm["canal"], "interco": pd.to_numeric(sm["interco"], errors="coerce").fillna(0).astype(int),
        "venta": sm["venta"].fillna(0), "costo_igv": sm["costo_sin_igv"].fillna(0) * calc.IGV, "unidades": sm["unidades"].fillna(0),
        "tickets": sm["tickets"].fillna(0), "lineas": sm["lineas"].fillna(0)})
    ventas_mes["margen"] = ventas_mes["venta"] - ventas_mes["costo_igv"]
    st_ = ds["sellout_tienda_prov"]
    ventas_tienda = pd.DataFrame({
        "mes": st_["mes"], "tienda": st_["tienda"], "empresa": np.where(st_["tienda"] == "01", "ALFA", np.where(st_["tienda"] == "02", "TORU", st_["tienda"])),
        "proveedor": st_["proveedor"], "venta": st_["venta"].fillna(0), "costo_igv": st_["costo_sin_igv"].fillna(0) * calc.IGV})
    ventas_tienda["margen"] = ventas_tienda["venta"] - ventas_tienda["costo_igv"]
    inv = ds["inventario"]
    prov = dict(zip(inv["sku"], inv["proveedor"]))
    base = R["base"].copy()
    base["proveedor"] = base["sku"].map(prov).fillna("")
    sv = ds["sku_venta"].copy()
    sv["sku"] = sv["sku"].str.strip()
    info = inv.drop_duplicates("sku").set_index("sku")
    productos_venta = pd.DataFrame({
        "sku": sv["sku"], "producto": sv["sku"].map(info["producto"]).fillna(""), "proveedor": sv["sku"].map(info["proveedor"]).fillna(""),
        "categoria": sv["sku"].map(info["categoria"]).fillna(""), "ult_venta": sv["ult_venta"], "unidades": sv["unidades"].fillna(0),
        "venta": sv["venta"].fillna(0), "costo_igv": sv["costo_sin_igv"].fillna(0) * calc.IGV})
    productos_venta["margen"] = productos_venta["venta"] - productos_venta["costo_igv"]
    conteo = conteo_ciclico(unir_conteo(ds.get("cc_historia"), ds.get("cc_maestro")))
    ventas_canal = ventas_por_canal(ds.get("ventas_canal"))
    compras_inv = compras_ventas_inventario(ds.get("compras_ventas_inv"))
    ab = ds["abc_xyz"]
    abc_venta = pd.DataFrame({"empresa": ab["empresa"].replace("", "ALFA").str.upper(), "sku": ab["producto_id"].str.strip(), "producto": ab["producto"],
                              "categoria": ab.get("categoria", ""), "segmento": ab["segmento"].replace("", "SC"), "stock": ab["stock"], "valor": ab["valor"],
                              "venta_mes": ab["venta_mes"] if "venta_mes" in ab else np.nan, "pct_venta": ab["pct_venta"] if "pct_venta" in ab else np.nan})
    causas = ds.get("cc_causas") if ds.get("cc_causas") is not None else pd.DataFrame(columns=["empresa", "id_proceso", "articulo", "causa", "estado", "observacion"])
    meses_so = sorted(m for m in ventas["mes"].dropna().unique() if m)
    cob = f"solo {mes_txt(meses_so[0])} a {mes_txt(meses_so[-1])}" if meses_so else "sin datos"
    return {
        "vw_ventas": (ventas, f"Sell out detallado ({cob}; su total de cada mes es igual a la venta de ALFA del panel) por mes (YYYY-MM), canal, interco (1 = intercompañía), id_proveedor y proveedor: venta (con IGV), costo_igv, margen (venta − costo con IGV), unidades, tickets (que incluyen al proveedor; no sumar entre proveedores) y skus."),
        "vw_ventas_mes": (ventas_mes, f"Totales del sell out detallado ({cob}) por mes, canal e interco: venta, costo_igv, margen, unidades, tickets (exactos, se pueden sumar) y lineas."),
        "vw_ventas_tienda": (ventas_tienda, f"Sell out detallado ({cob}) por mes, tienda ('01', '02', 'SIN') y proveedor: venta, costo_igv, margen. La columna empresa es solo la etiqueta de la tienda (01 → ALFA, 02 → TORU): es un corte interno del sell out y NO es la venta por empresa del panel (esa está en vw_ventas_canal)."),
        "vw_productos_venta": (productos_venta, f"Sell out detallado por SKU, acumulado de todo su periodo ({cob}; sin detalle mensual): producto, proveedor, categoria, ult_venta, unidades, venta, costo_igv, margen."),
        "vw_inventario": (base, "Inventario ALFA por SKU: producto, proveedor, categoria, grupo, subgrupo, stock, valor (a costo sin IGV), estado, clase (clasificación ANTIGUA del archivo de inventario, la que usa el criterio de obsoleto; NO es el segmento ABC-XYZ del panel: el segmento vigente de un producto está en vw_abc_venta), masterpack, cajas, m3, abc (por volumen), abc_valor, riesgo."),
        "vw_productos_margen": (R["pl_sku"], "Productos ALFA con stock: venta, margen (0–1, propio o del proveedor según fuente), stock, valor, costo_u (sin IGV), ult_venta, proveedor."),
        "vw_obsoleto": (R["pl_obs"], "Inventario obsoleto ALFA: sku, producto, proveedor, valor, m3, ult_venta, criterio, desc, cz, sinventa (1/0)."),
        "vw_proveedor_inventario": (R["pl_prov"], "Por proveedor: inventario (valor a costo, sin IGV), m3, costo_dia (costo de lo vendido por día, sin IGV, en la tienda 01 durante los últimos 3 meses del sell out), dias (días de inventario = inventario ÷ costo_dia: lo que dura el stock a ese ritmo de salida, medido a costo; NULL = sin salida en esos 3 meses), venta (con IGV, todo el periodo del sell out) y margen (0–1)."),
        "vw_abc": (R["abc_seg"], "Productos con stock del archivo ABC-XYZ por empresa (ALFA/TORU): segmento, stock, valor, cajas, m3, medidas."),
        "vw_abc_venta": (abc_venta, "Todos los productos del archivo ABC-XYZ (con o sin stock) por empresa: sku, producto, categoria, segmento, stock, valor, venta_mes (venta promedio mensual) y pct_venta (participación en la venta de su empresa, 0–1). Es la base del '% de venta' de las cartillas ABC-XYZ: % de venta de un segmento = SUM(venta_mes) del segmento ÷ SUM(venta_mes) de la empresa."),
        "vw_matriz_abc": (matriz_abc_bot(abc_venta, R["abc_seg"]),
                          "Matriz ABC-XYZ (archivo dashboard_abcxyz, el mismo de la matriz del panel) por empresa (emp = ALFA, TORU, all = Alfa Corp) y segmento "
                          "(AX…CZ, SC = sin clase, TOTAL): productos (con stock), valor_inventario (stock valorizado a costo, solo stock > 0), pct_valor, "
                          "venta_mes (venta promedio mensual de 90 días, de todos los productos del segmento), pct_venta, brecha_pts (pct_valor − pct_venta, en puntos: "
                          "+ = sobrestock, − = vende más de lo que tiene), cobertura_meses (valor ÷ venta_mes, aproximada: costo vs precio), m3, pct_m3, cajas, "
                          "sin_medidas (productos sin medidas: cuentan 0 m³), revisar (1 = ocupa mucho más espacio del que vale) y politica (acción recomendada). "
                          "Los % se calculan dentro de cada empresa (0–1)."),
        "vw_matriz_clase": (R["matriz_cl"], "Matriz por clase XYZABC del inventario ALFA: productos, valor, pct_valor, m3, pct_m3, cajas."),
        "vw_compras_ventas_inv": (compras_inv, "Compras, ventas e inventario por empresa (ALFA, TORU) y mes (YYYY-MM), de dashboard_compras_ventas_inv (fuente de la sección 'Compras, ventas e inventario' del Panel de control): compra (sell in), venta (sell out), inventario (valor del inventario del mes; solo en los meses que lo traen) y compra_venta (compra ÷ venta). Alfa Corp = ALFA + TORU (súmalas). NULL = ese mes no trae el dato."),
        "vw_ventas_canal": (ventas_canal, "Venta mensual por empresa (ALFA, TORU; Alfa Corp = la suma de las dos) desde 2021, de dashboard_evolucion_ventas (es la fuente del gráfico 'Ventas por mes' del Panel de control): mes (YYYY-MM), anio, venta por canal (inmediato, por_recoger, express, reparto, web, otros; en el gráfico Tiendas = inmediato + por_recoger + express, Distribución = reparto, E-commerce = web), venta_total, cuota (meta mensual, solo desde 2026; NULL = sin meta), diferencia (venta − cuota), cumplimiento (%) y estado. Es la venta oficial por empresa: úsala siempre que pregunten cuánto se vendió (por empresa, año, mes o canal) o cómo va la cuota. No trae costo ni margen: el margen, los proveedores, los tickets y las unidades solo están en el sell out detallado (vw_ventas y compañía), que cubre menos meses. El mes en curso está incompleto: contra un mes cerrado se compara por venta por día hábil (vw_dias_habiles), no por el total."),
        "vw_dias_habiles": (dias_habiles(ventas_canal["mes"].dropna().unique()),
                            "Calendario de días hábiles (lunes a sábado) por mes (YYYY-MM): dias_habiles (los del mes completo), dias_transcurridos (los que ya tienen la venta cargada: "
                            "todos en un mes cerrado; en el mes en curso, hasta el último día con ventas) y en_curso (1 = mes en curso). Sirve para comparar el mes en curso con uno cerrado "
                            "por su ritmo: venta por día hábil = SUM(venta_total) ÷ dias_transcurridos, uniendo por mes."),
        "vw_conteo": (conteo, "Conteo cíclico del archivo vigente más el acumulado reciente (de inicio, solo los procesos que trae el panel; los años anteriores, desde noviembre de 2018, se suman con cargar_historico_conteo), una fila por artículo contado en cada proceso: empresa, fecha, id_proceso, almacen, desc_proceso, articulo, descripcion, um, stock (sistema), conteo, reconteo1, reconteo2, conteo_final (reconteo2 si lo hay, si no reconteo1, si no conteo), diferencia (conteo_final − stock, en uds), costo_unitario, valor (diferencia × costo, S/), resultado (Faltante/Sobrante/Cuadra/Sin stock), prioridad (Alta ≥ 8 uds, Media 3–7, Baja 1–2, '' si cuadra), proveedor, grupo, subgrupo, marca, nro_ajuste."),
        "vw_conteo_causas": (causas, "Causas registradas a mano para las diferencias del conteo: empresa, id_proceso, articulo, causa, estado, observacion. Puede estar vacía: entonces todas las diferencias están 'Por analizar'."),
        "vw_almacenes": (R["almacenes"], "Almacenes: id, almacen, capacidad, usado_alfa, usado_toru, usado, libre (m³), pct (0–1), vitrina, uni_alfa, uni_toru, monto_alfa, monto_toru."),
    }


# ----------------------------------------------------------------------------
# Periodos
# ----------------------------------------------------------------------------
def resolver_periodo(texto, meses: list[str]) -> tuple[list[str], str]:
    if not meses:
        return [], "sin datos"
    t = _norm(texto)
    if t in ("", "all", "todo", "todos", "total", "todo el periodo", "ytd", "ano", "ano actual", "2026"):
        return meses, f"{mes_txt(meses[0])} – {mes_txt(meses[-1])}"
    if t in ("ultimo_mes", "ultimo mes", "mes actual", "last_month"):
        return meses[-1:], mes_txt(meses[-1])
    if t in ("mes_anterior", "mes anterior", "penultimo mes"):
        return meses[-2:-1], mes_txt(meses[-2])
    m = re.match(r"ultimos?[_ ](\d+)[_ ]mes", t)
    if m:
        n = int(m.group(1))
        sel = meses[-n:]
        return sel, f"{mes_txt(sel[0])} – {mes_txt(sel[-1])}"
    m = re.match(r"q([1-4])[-_ ]?(\d{4})?", t)
    if m:
        q, y = int(m.group(1)), m.group(2) or meses[-1][:4]
        sel = [x for x in meses if x[:4] == y and (int(x[5:7]) - 1) // 3 + 1 == q]
        return sel, f"Q{q}-{y}"
    m = re.findall(r"(\d{4})-(\d{2})", t)
    if m:
        a, b = f"{m[0][0]}-{m[0][1]}", f"{m[-1][0]}-{m[-1][1]}"
        a, b = min(a, b), max(a, b)
        sel = [x for x in meses if a <= x <= b]
        return sel, mes_txt(a) if a == b else f"{mes_txt(a)} – {mes_txt(b)}"
    for i, n in enumerate(MES):
        if t.startswith(n):
            y = re.search(r"\d{4}", t)
            k = f"{y.group(0) if y else meses[-1][:4]}-{i + 1:02d}"
            return [x for x in meses if x == k], mes_txt(k)
    return meses, f"{mes_txt(meses[0])} – {mes_txt(meses[-1])}"


# ----------------------------------------------------------------------------
# Motor analítico: query_business_database
# ----------------------------------------------------------------------------
METRICAS_VENTA = ["total_ventas", "costo", "margen", "margen_pct", "unidades", "tickets", "ticket_promedio"]
METRICAS_INV = ["valor_inventario", "m3", "productos", "cajas", "stock_unidades"]
METRICAS_OTRAS = ["dias_inventario", "obsoleto_valor", "obsoleto_productos", "uso_almacen"]
DIMENSIONES = ["mes", "canal", "proveedor", "interco", "tienda", "empresa", "categoria", "grupo", "segmento", "estado", "producto", "criterio_obsoleto", "almacen", "total"]
ALIAS_DIM = {"cliente": "proveedor", "zona": "tienda", "region": "tienda", "sucursal": "tienda", "linea": "categoria", "clase": "segmento",
             "abc": "segmento", "sku": "producto", "fecha": "mes", "periodo": "mes", "canal_distribucion": "canal", "marca": "proveedor"}
ALIAS_MET = {"ventas": "total_ventas", "venta": "total_ventas", "margen_promedio": "margen_pct", "margen_porcentaje": "margen_pct",
             "unidades_vendidas": "unidades", "valor": "valor_inventario", "inventario": "valor_inventario", "stock": "stock_unidades",
             "espacio": "m3", "obsoleto": "obsoleto_valor", "dias": "dias_inventario", "dio": "dias_inventario", "ticket": "ticket_promedio"}


def _agg_ventas(df: pd.DataFrame, by: list[str], metrica: str) -> pd.DataFrame:
    cols = {c: (c, "sum") for c in ["venta", "costo_igv", "margen", "unidades", "tickets"] if c in df.columns}
    g = df.groupby(by, as_index=False).agg(**cols) if by else pd.DataFrame([{k: df[c].sum() for k, (c, _) in cols.items()}])
    g["margen_pct"] = np.where(g["venta"] != 0, g["margen"] / g["venta"].where(g["venta"] != 0, 1), np.nan)
    if "tickets" in g:
        g["ticket_promedio"] = np.where(g["tickets"] > 0, g["venta"] / g["tickets"].where(g["tickets"] > 0, 1), np.nan)
    return g.rename(columns={"venta": "total_ventas", "costo_igv": "costo"})


# ----------------------------------------------------------------------------
# ABC-XYZ: siempre desde el archivo dashboard_abcxyz (el de la matriz del panel), nunca la 'clase' del inventario
# ----------------------------------------------------------------------------
POLITICA_ABC = {
    "AX": "Prioridad máxima: asegurar el abastecimiento y que nunca falte; reposición automática con nivel de servicio alto (95 %).",
    "AY": "Mantener stock de seguridad (servicio 95 %) y revisar el patrón o la estacionalidad.",
    "AZ": "Seguimiento cercano: pedidos más frecuentes en lotes chicos y revisar si los picos son licitaciones.",
    "BX": "Reposición simple y automática (servicio 90 %).",
    "BY": "Revisar con regularidad y ajustar el stock a la estacionalidad.",
    "BZ": "Stock ajustado; comprar bajo pedido cuando se pueda.",
    "CX": "Mantener simple y sin exceso de stock (servicio 85 %).",
    "CY": "Comprar bajo pedido si se puede y vigilar el stock.",
    "CZ": "Candidatos a descontinuar: liquidar el stock y no reponer.",
    "SC": "Pendiente de clasificar: revisar si son productos nuevos o sin movimiento.",
}
NOMBRE_EMP_ABC = {"all": "Alfa Corp", "ALFA": "ALFA", "TORU": "TORU"}


def _emp_abc(v) -> str:
    t = _norm(v or "all").replace(" ", "")
    return "TORU" if t == "toru" else "ALFA" if t == "alfa" else "all"


def resumen_abc(abc_venta: pd.DataFrame, abc_seg: pd.DataFrame, empresa: str = "all", total: bool = False) -> pd.DataFrame:
    """Una fila por segmento: stock (solo stock > 0), venta (todos los productos), sus % dentro de la empresa,
    brecha, cobertura, espacio, la etiqueta 'revisar' y la política. Mismas reglas que la matriz del panel."""
    v = abc_venta if empresa == "all" else abc_venta[abc_venta["empresa"] == empresa]
    s = abc_seg if empresa == "all" else abc_seg[abc_seg["empresa"] == empresa]
    tv, tvt, tm = s["valor"].sum(), v["venta_mes"].fillna(0).sum(), s["m3"].sum()
    filas = []
    for seg in calc.SEGMENTOS + ["SC"] + (["TOTAL"] if total else []):
        a = s if seg == "TOTAL" else s[s["segmento"] == seg]
        b = v if seg == "TOTAL" else v[v["segmento"] == seg]
        if a.empty and b.empty:
            continue
        valor, venta, m3 = float(a["valor"].sum()), float(b["venta_mes"].fillna(0).sum()), float(a["m3"].sum())
        pv, pvt, pm = (valor / tv if tv else 0.0), (venta / tvt if tvt else 0.0), (m3 / tm if tm else 0.0)
        filas.append({"segmento": seg, "productos": int(len(a)), "valor_inventario": valor, "pct_valor": pv,
                      "venta_mes": venta, "pct_venta": pvt, "brecha_pts": round((pv - pvt) * 100, 1),
                      "cobertura_meses": round(valor / venta, 1) if venta else None, "m3": m3, "pct_m3": pm,
                      "cajas": int(a["cajas"].sum()), "stock_unidades": float(a["stock"].sum()), "sin_medidas": int((a["medidas"] == 0).sum()),
                      "revisar": int(pm >= 0.01 and pm > 1.5 * pv) if seg != "TOTAL" else 0,
                      "politica": POLITICA_ABC.get(seg, "")})
    return pd.DataFrame(filas)


def matriz_abc_bot(abc_venta: pd.DataFrame, abc_seg: pd.DataFrame) -> pd.DataFrame:
    partes = [resumen_abc(abc_venta, abc_seg, e, total=True).assign(emp=e) for e in ("ALFA", "TORU", "all")]
    d = pd.concat(partes, ignore_index=True)
    return d[["emp"] + [c for c in d.columns if c != "emp"]]


MET_ABC = {"total_ventas": "venta_mes", "valor_inventario": "valor_inventario", "m3": "m3", "productos": "productos",
           "cajas": "cajas", "stock_unidades": "stock_unidades"}


def consulta_abc(V: dict, dim: str, met: str, f: dict) -> tuple[pd.DataFrame, str, list[str]]:
    """Consultas por segmento o filtradas por segmento: salen del archivo ABC-XYZ para cuadrar con la matriz del panel."""
    if met not in MET_ABC:
        raise ValueError("Con segmentos ABC-XYZ solo hay venta mensual promedio (total_ventas) e inventario "
                         "(valor_inventario, m3, productos, cajas, stock_unidades).")
    emp = _emp_abc(f.pop("empresa", None))
    nota = [f"Archivo ABC-XYZ · {NOMBRE_EMP_ABC[emp]} · venta = promedio mensual de los últimos 90 días; stock solo de productos con stock."]
    av, sg = V["vw_abc_venta"][0], V["vw_abc"][0]
    for k, val in f.items():
        if k in ("segmento", "categoria"):
            ok = lambda df: df[df[k].map(_clave).str.contains(_clave(val), regex=False)] if k != "segmento" else df[df[k] == str(val).strip().upper()]
            av, sg = ok(av), ok(sg)
    if dim == "segmento":
        g = resumen_abc(av, sg, emp)
        if "segmento" in f:
            g = g[g["segmento"] == str(f["segmento"]).strip().upper()]
        return g, MET_ABC[met], nota
    # productos o categorías de un segmento: venta de todos, stock y m3 de los que tienen stock
    v = av if emp == "all" else av[av["empresa"] == emp]
    s = sg if emp == "all" else sg[sg["empresa"] == emp]
    m3 = s.groupby("sku")["m3"].sum()
    d = v.assign(valor_inventario=v["valor"].where(v["stock"] > 0, 0).fillna(0), stock_unidades=v["stock"].clip(lower=0).fillna(0),
                 m3=v["sku"].map(m3).fillna(0), productos=1, venta_mes=v["venta_mes"].fillna(0))
    by = ["sku", "producto", "segmento"] if dim == "producto" else ["categoria"] if dim == "categoria" else [dim] if dim in d.columns else []
    if not by:
        raise ValueError(f"Con filtro de segmento solo se puede agrupar por producto, categoría o segmento (no por {dim}).")
    g = d.groupby(by, as_index=False).agg(valor_inventario=("valor_inventario", "sum"), venta_mes=("venta_mes", "sum"),
                                         stock_unidades=("stock_unidades", "sum"), m3=("m3", "sum"), productos=("productos", "sum"))
    g["cobertura_meses"] = np.where(g["venta_mes"] > 0, (g["valor_inventario"] / g["venta_mes"].where(g["venta_mes"] > 0, 1)).round(1), np.nan)
    if dim == "producto":
        g = g.drop(columns=["productos"])
    return g, MET_ABC[met], nota


SIN_EMPRESA_EN_SELLOUT = (
    "La venta por empresa (ALFA, TORU o Alfa Corp) no sale de esta herramienta: está en vw_ventas_canal. Consúltala con consultar_sql "
    "(venta_total, cuota y cumplimiento por empresa y mes) y muéstrala con mostrar_kpis, mostrar_comparativa o mostrar_grafico. "
    "El sell out detallado equivale solo a la venta de ALFA y no separa empresas: no hay proveedores, productos ni margen de la venta de "
    "TORU del panel (su corte por tienda, dimension 'tienda', es interno y no cuadra con el panel).")


def query_business_database(V: dict, meses: list[str], dimension: str, metric: str, date_range=None, filtros=None,
                            top_n=15, orden="desc") -> dict:
    dim = ALIAS_DIM.get(_norm(dimension), _norm(dimension))
    met = ALIAS_MET.get(_norm(metric), _norm(metric))
    f = {k: v for k, v in (filtros or {}).items() if v not in (None, "", "todos", "all")}
    sel, periodo_txt = resolver_periodo(date_range, meses)
    notas = []                  # las ve el usuario al pie del bloque
    avisos = []                 # solo para el modelo: qué cubre la fuente y qué no debe afirmar
    aplicados = set()           # filtros que la fuente sí pudo aplicar
    if dim not in DIMENSIONES:
        raise ValueError(f"Dimensión no soportada: {dimension}. Usa una de: {', '.join(DIMENSIONES)}")
    if met not in METRICAS_VENTA + METRICAS_INV + METRICAS_OTRAS:
        raise ValueError(f"Métrica no soportada: {metric}. Usa una de: {', '.join(METRICAS_VENTA + METRICAS_INV + METRICAS_OTRAS)}")

    def filtrar(df):
        for k, v in f.items():
            if k in df.columns:
                aplicados.add(k)
                if not pd.api.types.is_numeric_dtype(df[k]):
                    df = df[df[k].map(_clave).str.contains(_clave(v), regex=False)]
                else:
                    df = df[df[k] == v]
        return df

    by = [] if dim == "total" else [dim]
    if dim == "segmento" or (f.get("segmento") and dim in ("producto", "categoria")):
        # ABC-XYZ: siempre del archivo de la matriz del panel (nunca la 'clase' del inventario)
        g, met, mas = consulta_abc(V, dim, met, f)
        notas += mas
        by = ["sku", "producto", "segmento"] if dim == "producto" else [dim]
        periodo_txt = "foto del archivo ABC-XYZ"
        unidad = "abc"
    elif met in METRICAS_VENTA:
        # El sell out detallado equivale a la venta de ALFA del panel y no separa empresas: su corte por tienda
        # (01/02) no cuadra con la venta de ALFA y TORU que muestra el panel. Antes, pedir 'empresa' devolvía ese
        # corte rotulado como empresas, y un filtro de empresa se ignoraba en silencio.
        emp = _norm(f.get("empresa")).replace(" ", "")
        if dim == "empresa" or emp not in ("", "alfa"):
            raise ValueError(SIN_EMPRESA_EN_SELLOUT)
        if f.pop("empresa", None):
            avisos.append("El sell out detallado ya equivale a la venta de ALFA del panel: no hizo falta filtrar por empresa.")
        cobertura = f"{mes_txt(meses[0])} – {mes_txt(meses[-1])}"
        if not sel:
            avisos.append(f"El sell out detallado solo cubre {cobertura}: ese periodo no está. La venta por empresa de cualquier mes "
                          "(sin proveedores ni margen) está en vw_ventas_canal, con consultar_sql.")
        if dim == "tienda":
            src = V["vw_ventas_tienda"][0]
            src = filtrar(src[src["mes"].isin(sel)])
            g = _agg_ventas(src, by, met)
            notas.append("Por tienda solo hay venta, costo y margen.")
            avisos.append("Corte interno por tienda del sell out detallado: NO es la venta por empresa del panel (ALFA y TORU están en "
                          "vw_ventas_canal). Si lo muestras, llámalo 'tienda 01 / tienda 02 del sell out' y avisa que no cuadra con el panel.")
        elif dim in ("producto", "categoria"):
            src = filtrar(V["vw_productos_venta"][0])
            by = ["sku", "producto"] if dim == "producto" else ["categoria"]
            g = _agg_ventas(src, by, met)
            periodo_txt = f"{mes_txt(meses[0])} – {mes_txt(meses[-1])} (por producto no hay detalle mensual)"
        elif dim in ("mes", "canal", "interco", "total") and "proveedor" not in f:
            src = filtrar(V["vw_ventas_mes"][0])
            src = src[src["mes"].isin(sel)]
            g = _agg_ventas(src, by, met)
        else:
            src = V["vw_ventas"][0]
            src = filtrar(src[src["mes"].isin(sel)])
            g = _agg_ventas(src, by, met)
            if met in ("tickets", "ticket_promedio") and dim != "proveedor":
                notas.append("Los tickets por proveedor se repiten entre proveedores; el total es aproximado.")
        if dim != "tienda":
            avisos.append(f"Fuente: sell out detallado ({cobertura}); su total equivale a la venta de ALFA del panel e incluye la venta "
                          "intercompañía. La venta por empresa, de otros años o contra cuota está en vw_ventas_canal.")
        unidad = "ventas"
    elif met in METRICAS_INV:
        if dim == "empresa" or "empresa" in f:
            src = filtrar(V["vw_abc"][0])
            by = ["empresa"] if dim == "empresa" else ([] if dim == "total" else [dim])
            if by and by[0] not in src.columns:
                raise ValueError(f"El archivo ABC-XYZ no se puede agrupar por {dim}.")
            g = (src.groupby(by, as_index=False) if by else src.assign(_k=1).groupby("_k", as_index=False)).agg(
                valor_inventario=("valor", "sum"), m3=("m3", "sum"), productos=("sku", "count"), cajas=("cajas", "sum"), stock_unidades=("stock", "sum"))
            g = g.drop(columns=["_k"], errors="ignore")
        else:
            src = filtrar(V["vw_inventario"][0].rename(columns={"clase": "segmento"}))
            if dim not in ("total", "proveedor", "categoria", "grupo", "segmento", "estado", "producto"):
                raise ValueError(f"El inventario no se puede agrupar por {dim}.")
            by = ["sku", "producto"] if dim == "producto" else by
            src = src.assign(vpos=src["valor"].clip(lower=0))
            g = (src.groupby(by, as_index=False) if by else src.assign(_k=1).groupby("_k", as_index=False)).agg(
                valor_inventario=("vpos", "sum"), m3=("m3", "sum"), productos=("sku", "count"), cajas=("cajas", "sum"), stock_unidades=("stock", "sum"))
            g = g.drop(columns=["_k"], errors="ignore")
        periodo_txt = "stock actual"
        unidad = "inventario"
    elif met == "dias_inventario":
        g = filtrar(V["vw_proveedor_inventario"][0])
        g = g[g["inventario"] >= 10000].rename(columns={"dias": "dias_inventario"})[["proveedor", "inventario", "costo_dia", "dias_inventario"]]
        notas.append("Solo proveedores con S/ 10,000 o más de inventario; días vacíos = sin venta en 3 meses.")
        periodo_txt = "inventario actual ÷ costo diario de los últimos 3 meses (tienda 01)"
        unidad = "dias"
    elif met in ("obsoleto_valor", "obsoleto_productos"):
        src = filtrar(V["vw_obsoleto"][0])
        if dim == "criterio_obsoleto":
            filas = [{"criterio_obsoleto": n, "obsoleto_valor": src.loc[src[k] == 1, "valor"].sum(), "obsoleto_productos": int((src[k] == 1).sum()),
                      "m3": src.loc[src[k] == 1, "m3"].sum()} for k, n in (("desc", "Descontinuado"), ("cz", "CZ"), ("sinventa", "Sin venta 180 d"))]
            g = pd.DataFrame(filas)
        else:
            by = ["sku", "producto"] if dim == "producto" else by
            g = src.groupby(by, as_index=False).agg(obsoleto_valor=("valor", "sum"), obsoleto_productos=("sku", "count"), m3=("m3", "sum"))
        periodo_txt = "stock actual"
        unidad = "inventario"
    else:  # uso_almacen
        g = V["vw_almacenes"][0][["almacen", "capacidad", "usado_alfa", "usado_toru", "libre", "pct"]].rename(columns={"pct": "uso_almacen"})
        periodo_txt = "último Excel de almacenes"
        unidad = "almacen"

    if unidad != "abc":
        sobran = [k for k in f if k not in aplicados]
        if sobran:
            avisos.append(f"Ojo: el filtro {', '.join(sobran)} no existe en esta fuente y NO se aplicó: el resultado va sin ese filtro; "
                          "no lo presentes como filtrado.")
            f = {k: v for k, v in f.items() if k in aplicados}
    if g is None or g.empty:
        return {"filas": [], "columnas": [], "periodo": periodo_txt, "notas": notas + ["Sin datos para esos filtros."], "avisos": avisos}
    sort_col = met if met in g.columns else g.columns[-1]
    if dim == "mes":
        g = g.sort_values("mes")
    else:
        g = g.sort_values(sort_col, ascending=(_norm(orden) == "asc"), na_position="last")
    total_filas = len(g)
    aditivas = {"total_ventas", "costo", "margen", "unidades", "valor_inventario", "m3", "productos", "cajas", "obsoleto_valor", "obsoleto_productos"}
    if met in aditivas and met in g.columns and dim not in ("total",) and unidad != "abc":
        tot = g[met].sum()
        g["part"] = g[met] / tot if tot else np.nan
    if top_n and dim != "mes":
        g = g.head(int(top_n))
    # columnas: dimensión primero, métrica pedida después
    lead = [c for c in (by or []) if c in g.columns]
    rest = [c for c in g.columns if c not in lead]
    if met in rest:
        rest.remove(met)
        rest.insert(0, met)
    g = g[lead + rest]
    return {"filas": g, "periodo": periodo_txt, "notas": notas, "total_filas": total_filas, "unidad": unidad,
            "filtros": f, "dimension": dim, "metrica": met, "avisos": avisos}


# ----------------------------------------------------------------------------
# Formato de tablas para el chat
# ----------------------------------------------------------------------------
# Nombres que llevan su propia unidad: no son soles aunque digan "venta" o "inventario"
# (días de inventario, unidades vendidas, meses sin venta, fecha de la última venta).
SIN_SOLES = ("dias", "meses", "uds", "unid", "cantidad", "cajas", "tickets", "productos", "skus", "articulos", "veces", "fecha", "ult_", "ultima")
# Un cociente tampoco es soles aunque nombre una venta o una compra: compras ÷ ventas, cobertura, rotación
RE_COCIENTE = re.compile(r"\w\s*/\s*\w|compra_venta|\bratio\b|relacion|rotacion|cobertura")
DINERO = ("venta", "costo", "valor", "inventario", "monto", "ticket_promedio", "precio", "margen_soles", "cuota", "compra")
# La venta por canal de vw_ventas_canal y cómo la agrupa el panel: son soles aunque la columna se llame como el canal
CANALES_VENTA = {"inmediato", "por_recoger", "express", "reparto", "web", "otros", "tiendas", "distribucion", "e-commerce", "ecommerce"}
FORMATOS_PEDIDOS = {"money": "money", "soles": "money", "pct": "pct", "pct100": "pct100", "int": "int", "entero": "int",
                    "dec1": "dec1", "texto": "texto"}
NOMBRE_FORMATO = {"money": "soles", "pct": "%", "int": "entero", "dec1": "un decimal", "auto": "número"}


def formato_col(c: str) -> str:
    """Formato por defecto según el nombre de la columna. Es solo el punto de partida: en mostrar_tabla y
    mostrar_comparativa el modelo lo fija con 'formatos', y formato_serie lo ajusta a los datos."""
    crudo = str(c or "")
    c = _norm(crudo)
    if ("%" in c or "particip" in c or c in ("part", "uso_almacen", "pct") or c.endswith(("_pct", " pct"))
            or c.startswith(("pct_", "pct ", "porc", "cumpl", "exactitud"))):
        return "pct"
    if c in ("m3", "capacidad", "libre", "usado", "usado_alfa", "usado_toru", "vitrina"):
        return "dec1"
    if re.match(r"dias(\b|_)", c):
        return "int"
    if "÷" in crudo or RE_COCIENTE.search(re.sub(r"\bs/", " ", c)) or any(k in c for k in SIN_SOLES):
        return "auto"
    if any(k in c for k in DINERO) or c in ("margen", "obsoleto_valor") or c in CANALES_VENTA:
        return "money"
    return "auto"


def _es_anio(serie: pd.Series, nombre: str) -> bool:
    """Una columna de años (2021…2026) o de periodos AAAAMM (202611) no es una cantidad: sin separador de miles y sin sumarla."""
    if not re.search(r"anio|ano|year|periodo|ejercicio", _norm(nombre)) or not pd.api.types.is_numeric_dtype(serie):
        return False
    v = serie.dropna()
    if not len(v) or not bool(((v % 1) == 0).all()):
        return False
    return bool(v.between(1900, 2100).all() or (v.between(190001, 210012) & (v % 100).between(1, 12)).all())


def _escala_pct(serie: pd.Series, nombre: str) -> float:
    """Por cuánto multiplicar una columna de % para dejarla en fracción: 1 si ya viene así (0.087) y 0.01 si viene en 0–100 (8.7)."""
    v = pd.to_numeric(serie, errors="coerce").dropna().abs()
    if v.empty:
        return 1.0
    if v.median() > 1.5:                      # la mayoría pasa de 150 %: viene en 0–100 (misma regla que el Excel)
        return 0.01
    # Una participación no pasa de 100 %: si alguna supera 1.5, la columna viene en 0–100 (en una lista larga la mediana
    # es muy baja). En un crecimiento sí cabe un atípico de +250 %; por eso ahí manda la mediana.
    if v.max() > 1.5 and re.search(r"particip|(^|[^a-z])part([^a-z]|$)|del total|peso", _norm(nombre)):
        return 0.01
    return 1.0


def formato_serie(serie: pd.Series, nombre: str, pedido=None) -> tuple[str, pd.Series]:
    """Formato final de una columna y sus valores en la escala que espera el panel. Manda lo que pide el modelo;
    si no dice nada, el nombre (formato_col) corregido con los datos: solo las columnas numéricas llevan formato
    de número, un % que viene en 0–100 se pasa a fracción y los años o códigos van como texto."""
    if not pd.api.types.is_numeric_dtype(serie) or pd.api.types.is_bool_dtype(serie):
        return "auto", serie
    pedido = FORMATOS_PEDIDOS.get(str(pedido or "").strip().lower())
    if pedido == "texto" or (pedido is None and _es_anio(serie, nombre)):
        return "auto", serie.map(lambda v: None if pd.isna(v) else str(int(v)) if float(v).is_integer() else str(v))
    if pedido == "pct100":
        return "pct", serie / 100
    f = pedido or formato_col(nombre)
    if f == "pct" and _escala_pct(serie, nombre) != 1.0:
        return "pct", serie / 100
    return f, serie


def _pedidos(formatos) -> dict:
    """{columna: formato} que mandó el modelo, con el nombre normalizado para encontrarlo aunque cambie una tilde o una mayúscula."""
    return {_clave(k): v for k, v in formatos.items()} if isinstance(formatos, dict) else {}


def tabla_json(df: pd.DataFrame, titulo: str, nota: str = "", total_filas: int | None = None, formatos=None) -> dict:
    total = total_filas if total_filas is not None else len(df)
    df = df.head(MAX_FILAS_TABLA).copy()
    pedidos = _pedidos(formatos)
    cols = [str(c) for c in df.columns]
    fmts = {}
    for j, c in enumerate(cols):
        fmts[c], serie = formato_serie(df.iloc[:, j], c, pedidos.get(_clave(c)))
        df.isetitem(j, serie)
    # 'margen' como fracción en algunas vistas (pl_prov, pl_sku)
    if ("margen" in cols and "venta" in cols and cols.count("margen") == 1 and cols.count("venta") == 1 and "margen" not in pedidos
            and pd.api.types.is_numeric_dtype(df["margen"]) and pd.api.types.is_numeric_dtype(df["venta"])
            and df["margen"].dropna().abs().le(1.5).all() and df["venta"].abs().max() > 10):
        fmts["margen"] = "pct"
    filas = [[_py(v) for v in r] for r in df.itertuples(index=False, name=None)]
    return {"type": "table", "titulo": titulo, "cols": cols, "fmts": fmts, "rows": filas, "nota": nota, "total_filas": total}


def lectura_formatos(df: pd.DataFrame, bloque: dict, formatos=None) -> str:
    """Para el modelo: cómo se leyeron las columnas de soles y de % cuyo formato salió del nombre (no lo pidió él).
    Son las que cambian lo que entiende el usuario: si alguna está mal, retira el bloque y lo repite con 'formatos'."""
    pedidos = _pedidos(formatos)
    partes = []
    for j, c in enumerate(bloque.get("cols") or []):
        f = (bloque.get("fmts") or {}).get(c)
        if f not in ("money", "pct") or _clave(c) in pedidos or j >= df.shape[1]:
            continue
        if f == "money":
            partes.append(f"«{c}» en soles")
        else:
            partes.append(f"«{c}» en %" + (" (venía en 0–100)" if _escala_pct(df.iloc[:, j], c) != 1.0 else " (venía en fracción)"))
    if not partes:
        return ""
    return ("\n[Formato deducido del nombre de la columna: " + "; ".join(partes[:8]) +
            ". Si alguno no corresponde, retira el bloque con quitar_bloque y repítelo indicando 'formatos'.]")


def df_texto(df: pd.DataFrame) -> str:
    return df.head(MAX_FILAS_MODELO).to_csv(index=False, float_format="%.4f")


# Calculadora del agente. Los porcentajes y variaciones hechos "de cabeza" salían mal (un +52 % escrito como +25 %):
# toda operación que el bot vaya a escribir pasa por aquí o va como columna en la consulta.
_OPERADORES = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
               ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCIONES = {"round": lambda x, n=0: round(x, int(n)), "abs": abs, "min": min, "max": max, "sqrt": math.sqrt}
AYUDA_FORMULA = "solo números, + - * / ** ( ) y round, abs, min, max, sqrt; números sin separador de miles, sin S/ ni %"


def evaluar_formula(formula: str) -> float:
    """Aritmética pura sobre números. No es eval: solo se aceptan constantes, operadores y las funciones de la lista."""
    texto = str(formula or "").strip()
    if not texto or len(texto) > 300:
        raise ValueError("fórmula vacía o demasiado larga")
    try:
        arbol = ast.parse(texto, mode="eval")
    except SyntaxError:
        raise ValueError(AYUDA_FORMULA) from None

    def ev(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
            return float(n.value)
        if isinstance(n, ast.BinOp) and type(n.op) in _OPERADORES:
            izq, der = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Pow) and abs(der) > 50:
                raise ValueError("exponente demasiado grande")
            return _OPERADORES[type(n.op)](izq, der)
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPERADORES:
            return _OPERADORES[type(n.op)](ev(n.operand))
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCIONES
                and not n.keywords and 1 <= len(n.args) <= 6):
            return _FUNCIONES[n.func.id](*[ev(x) for x in n.args])
        raise ValueError(AYUDA_FORMULA)
    v = ev(arbol.body)
    if isinstance(v, complex) or v != v or abs(v) == float("inf"):
        raise ValueError("el resultado no es un número finito")
    return float(v)


def calcular(operaciones) -> str:
    """Resuelve cada operación {nombre, formula}; una fórmula mal escrita no tumba las demás."""
    lineas = []
    for op in (operaciones if isinstance(operaciones, list) else [])[:12]:
        op = op if isinstance(op, dict) else {}
        nombre, formula = _txt(op.get("nombre"), 110) or "resultado", _txt(op.get("formula"), 300)
        try:
            v = evaluar_formula(formula)
            lineas.append(f"{nombre}: {formula} = " + (f"{v:,.2f}" if abs(v) >= 1000 else f"{v:.4f}"))
        except ZeroDivisionError:
            lineas.append(f"{nombre}: {formula} → no se puede: división entre cero")
        except (ValueError, TypeError, OverflowError) as e:
            lineas.append(f"{nombre}: {formula} → no se pudo calcular ({e})")
    if not lineas:
        raise ValueError("pasa al menos una operación con nombre y formula.")
    return "\n".join(lineas)


# ----------------------------------------------------------------------------
# Herramientas
# ----------------------------------------------------------------------------
HERRAMIENTAS = [
    {
        "name": "query_business_database",
        "description": "Ejecuta una consulta analítica: agrupa una métrica por una dimensión, en un rango de fechas y con filtros. El resultado se le muestra al usuario en la forma que indiques con mostrar_como (por defecto 'auto': ranking -> barras horizontales, meses -> línea, total -> tarjetas KPI, listas largas -> tabla). "
                       f"Dimensiones: {', '.join(DIMENSIONES)} ('total' = sin agrupar). Métricas de venta (sell out detallado: solo sus meses y equivale a la venta de ALFA del panel; la venta por empresa, por año o contra cuota está en vw_ventas_canal, con consultar_sql): {', '.join(METRICAS_VENTA)}. "
                       f"Métricas de inventario (stock actual): {', '.join(METRICAS_INV)}. Otras: dias_inventario (por proveedor), obsoleto_valor/obsoleto_productos (por proveedor, categoria, producto o criterio_obsoleto), uso_almacen (por almacen).",
        "input_schema": {"type": "object", "properties": {
            "dimension": {"type": "string", "description": "Dimensión de agrupación (ej: 'proveedor', 'mes', 'canal', 'categoria', 'segmento', 'tienda', 'producto')"},
            "metric": {"type": "string", "description": "Métrica (ej: 'total_ventas', 'margen_pct', 'unidades', 'valor_inventario', 'dias_inventario')"},
            "date_range": {"type": "string", "description": "Rango para métricas de venta: 'all', 'ultimo_mes', 'mes_anterior', 'ultimos_3_meses', 'Q2-2026', '2026-06', '2026-04:2026-06'. Si el usuario no lo dice, usa el periodo activo del dashboard."},
            "filtros": {"type": "object", "description": "Filtros opcionales por texto: proveedor, canal, categoria, empresa (ALFA/TORU; solo para inventario y ABC-XYZ, no para ventas), segmento (AX…CZ), estado, interco (0/1). Con dimension 'segmento', o con filtro segmento y dimension producto/categoria, los datos salen del archivo ABC-XYZ: venta mensual promedio (total_ventas), stock, % stock, % venta, brecha, cobertura y política; sin empresa = Alfa Corp.",
                        "properties": {"proveedor": {"type": "string"}, "canal": {"type": "string"}, "categoria": {"type": "string"}, "empresa": {"type": "string"},
                                       "segmento": {"type": "string"}, "estado": {"type": "string"}, "interco": {"type": "integer"}}},
            "top_n": {"type": "integer", "description": "Cuántas filas mostrar (por defecto 15; 0 = todas)"},
            "orden": {"type": "string", "enum": ["desc", "asc"]},
            "titulo": {"type": "string", "description": "Título corto de la tabla para el usuario"},
            "mostrar_como": {"type": "string", "enum": ["auto", "barras_h", "barras", "linea", "dona", "kpis", "tabla", "ninguno"],
                             "description": "Cómo se le muestra al usuario. barras_h = ranking o comparar categorías; linea = evolución en el tiempo; barras = pocos periodos; dona = participación de hasta 6 partes; kpis = un total o resumen; tabla = solo listas largas o si el usuario pide tabla; ninguno = dato solo para ti (vas a mostrarlo con otra herramienta)"}},
            "required": ["dimension", "metric"]},
    },
    {
        "name": "consultar_sql",
        "description": "Consulta SQL libre de solo lectura (SELECT o WITH, DuckDB) sobre las vistas vw_* del panel. Devuelve hasta 200 filas en CSV para ti; el usuario no la ve (usa mostrar_tabla o query_business_database para mostrar resultados).",
        "input_schema": {"type": "object", "properties": {"sql": {"type": "string"}}, "required": ["sql"]},
    },
    {
        "name": "cargar_historico_conteo",
        "description": "Suma a vw_conteo los procesos del conteo cíclico de años anteriores, del histórico de SharePoint (noviembre de 2018 a 2026). "
                       "De inicio vw_conteo solo trae los procesos del archivo vigente y del acumulado reciente (mira MIN(fecha)). "
                       "Llámala ANTES de consultar vw_conteo cuando la pregunta toque fechas anteriores: un año, un mes, un proceso o la evolución de un artículo o proveedor. "
                       "Los procesos que ya están en vw_conteo no se duplican. La primera vez del día puede tardar unos segundos por año; luego queda cargado en esta conversación. "
                       "Después consulta vw_conteo como siempre, filtrando por fecha.",
        "input_schema": {"type": "object", "properties": {
            "anios": {"type": "array", "minItems": 1, "maxItems": 9, "items": {"type": "integer", "minimum": 2018, "maximum": 2026},
                      "description": "Años a cargar, p. ej. [2025] o [2024, 2025]. Carga solo los que necesitas."}},
            "required": ["anios"]},
    },
    {
        "name": "calcular",
        "description": "Calculadora exacta, solo para ti (el usuario no la ve). Úsala para TODA operación cuyo resultado vayas a escribir o a poner en un bloque y que no venga ya calculada en un resultado: "
                       "variaciones en %, participaciones, diferencias, promedios, ritmos por día, cuántas veces es una cifra de otra, proyecciones. No calcules de cabeza. Varias operaciones en una sola llamada.",
        "input_schema": {"type": "object", "properties": {
            "operaciones": {"type": "array", "minItems": 1, "maxItems": 12, "items": {"type": "object", "properties": {
                "nombre": {"type": "string", "description": "Qué es, diciendo la base: 'cuánto más hay que vender por día: ritmo necesario frente al ritmo actual'"},
                "formula": {"type": "string", "description": "La operación con los números de tus consultas: '(307000 - 202000) / 202000'. Admite + - * / ** ( ) y round, abs, min, max, sqrt. Números sin separador de miles, sin S/ ni %"}},
                "required": ["nombre", "formula"]}}},
            "required": ["operaciones"]},
    },
    {
        "name": "mostrar_tabla",
        "description": "Muestra al usuario en el chat una tabla con el resultado de una consulta SQL (máx. 60 filas). Úsala para listas o detalles que el usuario debe ver.",
        "input_schema": {"type": "object", "properties": {
            "titulo": {"type": "string"},
            "sql": {"type": "string", "description": "SELECT sobre las vistas vw_*. Nombra cada columna como quieres que se lea (AS \"Venta\", AS \"Días de inventario\") y ordena por lo que importa"},
            "nota": {"type": "string", "description": "Aclaración corta bajo la tabla (opcional)"},
            "formatos": {"type": "object", "additionalProperties": {"type": "string", "enum": ["money", "pct", "pct100", "int", "dec1", "texto"]},
                         "description": "Formato por columna. Indícalo en toda columna de % (pct = viene en fracción, 0.087 = 8,7 %; pct100 = ya viene multiplicada por 100) y en las que el nombre no deje claro: "
                                        "money = soles (un monto con otro nombre), int = entero (días, unidades), dec1 = un decimal (un cociente, meses de cobertura), texto = códigos y años"}},
            "required": ["titulo", "sql"]},
    },
    {
        "name": "mostrar_grafico",
        "description": "Dibuja un gráfico para el usuario. destino 'chat' lo pone en la conversación; 'dashboard' lo pone en la tarjeta 'Análisis de IA' arriba del dashboard. "
                       "Las barras, los puntos y las series salen en el orden y con los nombres de tu consulta: ordénala (los meses en orden cronológico, un ranking de mayor a menor), "
                       "nombra las columnas como quieres que se lean (AS \"Venta 2026\") y acorta las etiquetas largas de producto o proveedor. "
                       "Datos: pasa 'sql' (primera columna = etiquetas, demás columnas numéricas = series; para scatter: etiqueta, x, y; para heatmap: fila, columna, valor) o 'data_payload' "
                       "({labels:[...], series:[{name, values:[...]}]} o, para scatter, {points:[{label,x,y}]}, o para heatmap {x:[...], y:[...], z:[[...]]}).",
        "input_schema": {"type": "object", "properties": {
            "chart_type": {"type": "string", "enum": ["line", "bar", "barh", "pie", "scatter", "heatmap"],
                           "description": "barh = barras horizontales (rankings, comparar categorías con nombres largos); bar = columnas (pocos periodos); line = evolución; pie = participación (dona, hasta 6 partes); scatter = relación entre dos métricas; heatmap = cruce de dos dimensiones. Varias columnas numéricas = barras agrupadas o varias líneas, siempre en la misma escala"},
            "titulo": {"type": "string"},
            "sql": {"type": "string"},
            "data_payload": {"type": "object"},
            "formato": {"type": "string", "enum": ["money", "pct", "num"], "description": "Formato de los valores"},
            "destino": {"type": "string", "enum": ["chat", "dashboard"]}},
            "required": ["chart_type", "titulo"]},
    },
    {
        "name": "controlar_dashboard",
        "description": "Mueve el dashboard para mostrarle algo al usuario: cambia la pestaña, el periodo de Ventas por mes, la empresa y el periodo de Compras, ventas e inventario, la empresa de la matriz ABC-XYZ y los detalles de cada sección. Solo pasa lo que quieras cambiar.",
        "input_schema": {"type": "object", "properties": {
            "pestana": {"type": "string", "enum": list(PESTANAS)},
            "periodo_desde": {"type": "string", "description": "YYYY-MM: periodo de Ventas por mes"},
            "periodo_hasta": {"type": "string", "description": "YYYY-MM: periodo de Ventas por mes"},
            "todo_el_periodo": {"type": "boolean"},
            "empresa_abc": {"type": "string", "enum": ["ALFA", "TORU", "all"], "description": "all = Alfa Corp"},
            "compras": {"type": "object", "description": "Sección 'Compras, ventas e inventario' del Panel de control (tiene su propio periodo)",
                        "properties": {"empresa": {"type": "string", "enum": ["ALL", "ALFA", "TORU"], "description": "ALL = Alfa Corp"},
                                       "desde": {"type": "string", "description": "YYYY-MM"}, "hasta": {"type": "string", "description": "YYYY-MM"},
                                       "todo_el_periodo": {"type": "boolean"}}},
            "ventas": {"type": "object", "description": "Gráfico 'Ventas por mes' del Panel de control",
                       "properties": {"empresa": {"type": "string", "enum": ["ALL", "ALFA", "TORU"], "description": "ALL = Alfa Corp (ALFA + TORU)"},
                                      "vista": {"type": "string", "enum": ["total", "canal"], "description": "Barras de venta total con la cuota, o apiladas por canal"},
                                      "mes": {"type": "string", "description": "YYYY-MM: voltea la cartilla al detalle de ese mes (participación por canal y resumen). Ajusta el periodo a ese año si hace falta. 'cerrar' vuelve al gráfico"}}},
            "abc_segmento": {"type": "string", "enum": ["AX", "AY", "AZ", "BX", "BY", "BZ", "CX", "CY", "CZ", "cerrar"], "description": "Abre el detalle de una cartilla de la matriz ABC-XYZ del Panel de control (productos, cajas, valor, % del valor, espacio, % del espacio, valor por m³) para la empresa de empresa_abc; 'cerrar' lo cierra"},
            "croquis_almacen": {"type": "string", "description": "Abre el croquis de un almacén por su id ('001', '012', '013', '020'); 'cerrar' lo cierra"},
            "seguimiento": {"type": "object", "description": "Pestaña Seguimiento de proveedores",
                            "properties": {"vista": {"type": "string", "enum": ["semana", "dia", "sku"], "description": "Proveedores contados por semana, por día, o evolución por SKU"},
                                           "empresa": {"type": "string", "enum": ["ALFA", "TORU"]},
                                           "buscar": {"type": "string", "description": "Vista sku: texto para buscar un producto o proveedor"},
                                           "solo_variacion": {"type": "boolean", "description": "Vista sku: solo productos cuyo conteo varió"}}},
            "conteo_proceso": {"type": "string", "description": "Conteo cíclico: id_proceso a mostrar (p. ej. '2305') o 'todos' para el total de procesos"},
            "limpiar_filtros": {"type": "boolean", "description": "Vuelve el periodo de Ventas por mes a su estado inicial"}}},
    },
    {
        "name": "simular_descuento",
        "description": "Simula un descuento: cuánto deben subir las unidades vendidas para ganar lo mismo (descuento ÷ (margen − descuento)) y, si das costo_u y stock, la liquidación del stock: cuánto se recupera (con y sin IGV), el costo del stock y el resultado. "
                       "Para un grupo de productos (una línea, un proveedor) pasa el costo unitario promedio (valor del inventario ÷ unidades) y el stock total. margen y descuento en fracción (0.12 = 12 %).",
        "input_schema": {"type": "object", "properties": {
            "margen": {"type": "number", "description": "Margen actual, en fracción"}, "descuento": {"type": "number"},
            "costo_u": {"type": "number", "description": "Costo unitario sin IGV, como está en el inventario"}, "stock": {"type": "number", "description": "Unidades a liquidar"},
            "con_venta": {"type": "boolean"}}, "required": ["margen", "descuento"]},
    },
    {
        "name": "planificar_compra",
        "description": "Compra sugerida (sin IGV) y si cabe en el espacio libre: costo de lo que se va a vender + stock al cierre − inventario útil (sin obsoleto).",
        "input_schema": {"type": "object", "properties": {
            "meta_venta_mes": {"type": "number"}, "meses": {"type": "integer"}, "margen": {"type": "number", "description": "fracción (0.09 = 9 %)"},
            "dias_cierre": {"type": "number"}}, "required": ["meta_venta_mes", "meses", "margen", "dias_cierre"]},
    },
    {
        "name": "tablero_ejecutivo",
        "description": "Muestra en el chat el tablero ejecutivo: indicadores de gerencia ya calculados con su meta y semáforo (venta del mes vs meta a hoy, cumplimiento de cuota del año, crecimiento vs año anterior, compras ÷ ventas, meses de inventario, ocupación de almacenes, exactitud del conteo, obsoleto). "
                       "Úsalo para el estado general o un resumen para gerencia (\"¿cómo vamos?\", \"resumen del mes\", \"¿qué está en rojo?\"). Las cifras son exactas: no hace falta consultarlas antes.",
        "input_schema": {"type": "object", "properties": {
            "empresa": {"type": "string", "enum": ["ALL", "ALFA", "TORU"], "description": "ALL = Alfa Corp (por defecto)"},
            "indicadores": {"type": "array", "items": {"type": "string", "enum": list(gerencia.ORDEN)},
                            "description": "Solo estos indicadores, en este orden. Omítelo para el tablero completo"},
            "titulo": {"type": "string", "description": "Título corto; por defecto 'Tablero ejecutivo'"}}},
    },
    {
        "name": "mostrar_kpis",
        "description": "Muestra en el chat de 2 a 4 tarjetas con cifras grandes, su variación y su semáforo. Para una o dos métricas concretas (\"¿cómo cerró junio?\", \"¿cuánto llevamos de la cuota?\"); para el estado general usa tablero_ejecutivo. "
                       "Los valores tienen que salir de otra herramienta en este mismo turno: nunca los inventes.",
        "input_schema": {"type": "object", "properties": {
            "items": {"type": "array", "minItems": 2, "maxItems": 4, "items": {"type": "object", "properties": {
                "label": {"type": "string", "description": "Nombre corto, máx. 3 palabras"},
                "valor": {"type": "number"},
                "fmt": {"type": "string", "enum": ["money", "pct", "int", "dec1"], "description": "money = soles, pct = fracción (0.087 = 8,7 %), int = entero, dec1 = un decimal"},
                "delta": {"type": "number", "description": "Variación RELATIVA de ESTE MISMO valor frente al periodo de comparación, en fracción (0.041 = +4,1 %); di contra qué en 'nota'. Omítela si no hay comparación. Para un margen %, mejor pon la diferencia en puntos en 'nota'"},
                "bueno": {"type": "string", "enum": ["sube", "baja"], "description": "Qué dirección es buena: 'baja' para quiebres, días de inventario, obsoleto, costo"},
                "nota": {"type": "string", "description": "Contexto corto, máx. 40 caracteres: 'vs mayo', '−0,8 pts vs mayo'. Lo que no quepa va en tu texto"},
                "meta": {"type": "number", "description": "Meta o referencia en la misma unidad que valor (la cuota, el umbral). Dibuja una barra de avance y, si no das estado, lo calcula: ≥100 % bien, ≥95 % atención"},
                "estado": {"type": "string", "enum": ["bien", "atencion", "mal"], "description": "Semáforo según el umbral del negocio. Ponlo siempre que haya una referencia clara"},
                "serie": {"type": "array", "maxItems": 12, "items": {"type": "number"}, "description": "Mini tendencia: los valores de ESTE indicador en los últimos periodos, del más antiguo al actual, copiados tal cual de tu consulta (el último es el de la tarjeta). Si no los consultaste, omítela: no la estimes ni la rellenes"}},
                "required": ["label", "valor", "fmt"]}}},
            "required": ["items"]},
    },
    {
        "name": "mostrar_alertas",
        "description": "Muestra en el chat una lista corta de alertas por nivel (crítico, atención, info). Para riesgos concretos que el usuario debe atender: quiebres, sobrestock, almacenes por llenarse, obsoleto. "
                       "Usa los umbrales de las reglas del negocio para decidir el nivel.",
        "input_schema": {"type": "object", "properties": {
            "titulo": {"type": "string", "description": "Ej: 'Para revisar hoy'"},
            "items": {"type": "array", "minItems": 1, "maxItems": 6, "items": {"type": "object", "properties": {
                "nivel": {"type": "string", "enum": ["critico", "alerta", "info"]},
                "titulo": {"type": "string", "description": "Qué es: producto, proveedor o almacén"},
                "detalle": {"type": "string", "description": "Por qué, con la cifra, en una línea"}},
                "required": ["nivel", "titulo"]}}},
            "required": ["items"]},
    },
    {
        "name": "mostrar_ficha",
        "description": "Muestra en el chat la ficha de UN producto: nombre, SKU, proveedor, clase ABC-XYZ, hasta 6 datos y su cobertura en días. Para cuando el usuario pregunta por un producto concreto.",
        "input_schema": {"type": "object", "properties": {
            "titulo": {"type": "string", "description": "Nombre del producto"},
            "sub": {"type": "string", "description": "'SKU 10234 · Proveedor'"},
            "etiquetas": {"type": "array", "maxItems": 3, "items": {"type": "string"}, "description": "Ej: ['A','X'] o ['CZ']"},
            "datos": {"type": "array", "maxItems": 6, "items": {"type": "object", "properties": {
                "label": {"type": "string"}, "valor": {"type": ["number", "string"]}, "fmt": {"type": "string", "enum": ["money", "pct", "int", "dec1"], "description": "money = soles, pct = fracción (0.087 = 8,7 %), int = entero, dec1 = un decimal"}},
                "required": ["label", "valor"]}},
            "cobertura_dias": {"type": "number", "description": "Días de stock al ritmo de venta actual"},
            "cobertura_objetivo": {"type": "number", "description": "Días objetivo (por defecto 30)"}},
            "required": ["titulo"]},
    },
    {
        "name": "sugerir_acciones",
        "description": "Pone bajo tu respuesta de 1 a 3 botones con las siguientes preguntas más útiles. El usuario los pulsa y la pregunta se te envía tal cual.",
        "input_schema": {"type": "object", "properties": {
            "items": {"type": "array", "minItems": 1, "maxItems": 3, "items": {"type": "object", "properties": {
                "texto": {"type": "string", "description": "Lo que dice el botón: 2 a 4 palabras, empieza por verbo o sustantivo ('Ver obsoletos', 'Comparar con TORU')"},
                "pregunta": {"type": "string", "description": "La pregunta completa que se enviará, con el contexto necesario (periodo, proveedor, producto)"}},
                "required": ["texto", "pregunta"]}}},
            "required": ["items"]},
    },
    {
        "name": "mostrar_comparativa",
        "description": "Muestra en el chat una comparativa lado a lado de 2 o 3 cosas (meses, periodos, empresas ALFA/TORU, proveedores, canales) en 2 a 6 métricas, con barras y la variación de la primera frente a la segunda. "
                       "Úsala SIEMPRE que el usuario compare pocas cosas en varias métricas, en vez de una tabla. "
                       "Pasa 'sql': una fila por cosa comparada (2 o 3 filas, la primera es la protagonista), primera columna = nombre, demás columnas numéricas = métricas, con nombres en español (venta, margen, margen_pct, unidades, tickets...).",
        "input_schema": {"type": "object", "properties": {
            "titulo": {"type": "string", "description": "Ej: 'Agosto vs enero 2026'"},
            "sql": {"type": "string", "description": "SELECT sobre las vistas vw_*: 2-3 filas, 1 columna de nombre + 2-6 numéricas. Nombra cada columna como quieres que se lea (AS \"Venta\", AS \"Días de inventario\")"},
            "formatos": {"type": "object", "additionalProperties": {"type": "string", "enum": ["money", "pct", "pct100", "int", "dec1"]},
                         "description": "Formato de CADA métrica, por nombre de columna: money = soles, pct = fracción (0.087 = 8,7 %), pct100 = % que ya viene multiplicado por 100, int = entero, dec1 = un decimal (meses de cobertura, cocientes)"},
            "menos_es_mejor": {"type": "array", "items": {"type": "string"},
                               "description": "Columnas donde bajar es bueno (costo, días de inventario, obsoleto, stock de CZ, faltantes, compras ÷ ventas). El resto se pinta como 'subir es bueno'. Pasa [] si ninguna"}},
            "required": ["titulo", "sql", "formatos", "menos_es_mejor"]},
    },
    {
        "name": "quitar_bloque",
        "description": "Retira del chat un bloque que mostraste en ESTE turno y que salió mal: una cifra equivocada, un formato que no corresponde, datos que no eran o un bloque repetido. "
                       "El usuario no llega a verlo. Después, si hace falta, muestra el bloque corregido. Úsala en vez de pedirle al usuario que ignore un bloque.",
        "input_schema": {"type": "object", "properties": {
            "numero": {"type": "integer", "description": "Número del bloque a retirar: el de '[Bloque #n]'"}},
            "required": ["numero"]},
    },
    {
        "name": "generar_informe",
        "description": "Junta en un informe descargable en PDF los gráficos, comparativas, KPIs, alertas y tablas que ya mostraste en ESTE turno. "
                       "Cada herramienta visual te devuelve su número de bloque ('[Bloque #3]'): cítalo en la sección que sostiene. "
                       "Los bloques que metes en el informe dejan de verse sueltos en el chat. Llámala una sola vez, al final.",
        "input_schema": {"type": "object", "properties": {
            "titulo": {"type": "string", "description": "Ej: 'Desempeño de proveedores · 3er trimestre 2026'"},
            "subtitulo": {"type": "string", "description": "Periodo y alcance: 'Sell out ene–sep 2026 · ALFA y TORU'"},
            "resumen": {"type": "array", "maxItems": 5, "items": {"type": "string"},
                        "description": "Resumen ejecutivo: 3 a 5 conclusiones; la primera responde la pregunta. Cada una con su cifra y contra qué se compara"},
            "secciones": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "object", "properties": {
                "titulo": {"type": "string"},
                "texto": {"type": "string", "description": "2 a 4 viñetas ('- ...'): qué pasó con su cifra, por qué (o hipótesis si no está en los datos), a qué afecta y cuánto pesa"},
                "bloques": {"type": "array", "maxItems": 3, "items": {"type": "integer"}, "description": "Números de bloque que la sostienen"}},
                "required": ["titulo", "texto"]}},
            "recomendaciones": {"type": "array", "maxItems": 6, "items": {"type": "string"},
                                "description": "Acciones concretas: qué hacer · quién o qué área · efecto esperado con cifra"},
            "nota": {"type": "string", "description": "Fuentes, periodo y limitaciones de los datos"}},
            "required": ["titulo", "resumen", "secciones"]},
    },
    {
        "name": "generar_excel",
        "description": "Arma un archivo Excel (.xlsx) para descargar desde el chat: una hoja 'Resumen' (título, fecha, conclusiones e índice) y una hoja por consulta SQL, "
                       "con filtros, encabezado fijo, formatos de soles y %, y totales si los pides. Úsala cuando el usuario pida un Excel, una hoja de cálculo, "
                       "una base o un detalle para trabajar o filtrar. Cada hoja trae TODAS las filas de su consulta (hasta 50 000), no solo 60 como mostrar_tabla. "
                       "Llámala una sola vez con todas las hojas.",
        "input_schema": {"type": "object", "properties": {
            "titulo": {"type": "string", "description": "Título del reporte. Ej: 'Ventas por proveedor · enero a septiembre de 2026'"},
            "subtitulo": {"type": "string", "description": "Alcance: empresas, canales, filtros"},
            "resumen": {"type": "array", "maxItems": 5, "items": {"type": "string"},
                        "description": "2 a 5 conclusiones con su cifra, para la hoja Resumen. Las cifras salen de tus consultas de este turno"},
            "hojas": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "object", "properties": {
                "nombre": {"type": "string", "description": "Nombre de la pestaña, corto (máx. 31 caracteres): 'Por proveedor', 'Detalle SKU'"},
                "titulo": {"type": "string", "description": "Título dentro de la hoja"},
                "sql": {"type": "string", "description": "SELECT sobre las vistas vw_*. Columnas con nombres en español y en el orden en que se leen (lo descriptivo primero, luego cifras), ordenado por lo que importa"},
                "nota": {"type": "string", "description": "Periodo, fuente o cómo leer la hoja (una línea)"},
                "formatos": {"type": "object", "additionalProperties": {"type": "string", "enum": sorted(excel_reporte.FORMATOS_VALIDOS)},
                             "description": "Formato por columna si el nombre no lo deja claro: money (soles), int, dec1, dec2, pct (fracción 0–1), pct100 (viene en 0–100), fecha, texto (códigos)"},
                "totales": {"type": "boolean", "description": "Agrega una fila Total que suma soles y cantidades (no suma porcentajes)"}},
                "required": ["nombre", "titulo", "sql"]}},
            "nota": {"type": "string", "description": "Fuentes, periodo y limitaciones de los datos"}},
            "required": ["titulo", "hojas"]},
    },
]

FORMATOS_BLOQUE = {"money", "pct", "int", "dec1"}


def _num(v):
    """Número finito o None (el modelo a veces manda cifras como texto)."""
    try:
        x = float(str(v).replace(",", "")) if isinstance(v, str) else float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def _txt(v, n: int = 120) -> str:
    return str(v or "").strip()[:n]


def _corta(v, n: int) -> str:
    """Como _txt, pero si no cabe corta en un espacio y lo marca con '…' (una nota no puede acabar en 'por día há')."""
    s = str(v or "").strip()
    if len(s) <= n:
        return s
    corte = s[:n - 1].rsplit(" ", 1)[0].rstrip(" ,;:·-(")
    return (corte or s[:n - 1]) + "…"


def bloque_kpis(a: dict) -> dict:
    items = []
    for k in (a.get("items") or [])[:4]:
        valor = _num(k.get("valor"))
        if valor is None or not _txt(k.get("label")):
            continue
        it = {"label": _corta(k["label"], 40), "valor": valor, "fmt": k.get("fmt") if k.get("fmt") in FORMATOS_BLOQUE else "int"}
        d = _num(k.get("delta"))
        if d is not None:
            it["delta"] = d
        if k.get("bueno") in ("sube", "baja"):
            it["bueno"] = k["bueno"]
        if _txt(k.get("nota")):
            it["nota"] = _corta(k["nota"], 44)
        meta = _num(k.get("meta"))
        if meta:
            it["meta"] = meta
        e = k.get("estado") if k.get("estado") in ("bien", "atencion", "mal") else None
        if e is None and meta:
            r = valor / meta if it.get("bueno", "sube") == "sube" else (meta / valor if valor else None)
            e = None if r is None else "bien" if r >= 1 else "atencion" if r >= 0.95 else "mal"
        if e:
            it["estado"] = e
        serie = [v for v in (_num(x) for x in (k.get("serie") or [])[-12:]) if v is not None]
        if len(serie) >= 3:
            it["serie"] = serie
        items.append(it)
    if not items:
        raise ValueError("ningún KPI con label y valor numérico")
    return {"type": "kpis", "items": items}


def bloque_alertas(a: dict) -> dict:
    items = [{"nivel": x.get("nivel") if x.get("nivel") in ("critico", "alerta", "info") else "info",
              "titulo": _txt(x.get("titulo"), 80), "detalle": _txt(x.get("detalle"), 140)}
             for x in (a.get("items") or [])[:6] if _txt(x.get("titulo"))]
    if not items:
        raise ValueError("ninguna alerta con título")
    orden = {"critico": 0, "alerta": 1, "info": 2}
    items.sort(key=lambda x: orden[x["nivel"]])          # lo más grave arriba
    return {"type": "alertas", "titulo": _txt(a.get("titulo"), 60) or "Alertas", "items": items}


def bloque_ficha(a: dict) -> dict:
    if not _txt(a.get("titulo")):
        raise ValueError("falta el nombre del producto")
    datos = []
    for d in (a.get("datos") or [])[:6]:
        if not _txt(d.get("label")):
            continue
        n = _num(d.get("valor")) if not isinstance(d.get("valor"), str) or d.get("fmt") else None
        if n is not None:
            datos.append({"label": _txt(d["label"], 30), "valor": n, "fmt": d.get("fmt") if d.get("fmt") in FORMATOS_BLOQUE else "int"})
        else:
            datos.append({"label": _txt(d["label"], 30), "valor": _txt(d.get("valor"), 30)})
    b = {"type": "ficha", "titulo": _txt(a["titulo"], 90), "sub": _txt(a.get("sub"), 90),
         "etiquetas": [_txt(t, 4) for t in (a.get("etiquetas") or [])[:3] if _txt(t)], "datos": datos}
    dias = _num(a.get("cobertura_dias"))
    if dias is not None and dias >= 0:
        b["cobertura"] = {"dias": dias, "objetivo": _num(a.get("cobertura_objetivo")) or 30}
    return b


MESES_ES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def bloque_informe(a: dict, por_numero: dict) -> tuple[dict, list]:
    """Arma el informe con los bloques citados. Devuelve (informe, bloques usados)."""
    if not _txt(a.get("titulo")):
        raise ValueError("falta el título del informe.")
    usados, secciones = [], []
    for sec in (a.get("secciones") or [])[:8]:
        if not _txt(sec.get("titulo")):
            continue
        bl = []
        for n in (sec.get("bloques") or [])[:3]:
            b = por_numero.get(int(n)) if str(n).lstrip("-").isdigit() else None
            if b is not None and b.get("type") not in ("acciones", "informe") and not any(b is u for u in usados):
                bl.append(b)
                usados.append(b)
        secciones.append({"titulo": _txt(sec["titulo"], 90), "texto": _txt(sec.get("texto"), 1500), "bloques": bl})
    if not secciones:
        raise ValueError("el informe necesita al menos una sección con título.")
    ahora = datetime.now(timezone(timedelta(hours=-5)))   # hora de Lima (el servidor puede estar en UTC)
    hoy = gerencia.hoy()                                    # la misma fecha que usa el resto del bot
    inf = {"type": "informe", "codigo": f"INF-{hoy:%Y%m%d}-{ahora:%H%M}", "titulo": _txt(a["titulo"], 110), "subtitulo": _txt(a.get("subtitulo"), 140),
           "fecha": f"{hoy.day} de {MESES_ES[hoy.month - 1]} de {hoy.year}",
           "resumen": [_txt(x, 300) for x in (a.get("resumen") or [])[:5] if _txt(x)],
           "secciones": secciones,
           "recomendaciones": [_txt(x, 300) for x in (a.get("recomendaciones") or [])[:6] if _txt(x)],
           "nota": _txt(a.get("nota"), 500)}
    return inf, usados


def bloque_excel(a: dict, sql) -> dict:
    """Consulta cada hoja con sql(texto) -> DataFrame y arma el .xlsx. El archivo viaja al chat en base64."""
    if not _txt(a.get("titulo")):
        raise ValueError("falta el título del Excel.")
    hojas = []
    for h in (a.get("hojas") or [])[:excel_reporte.MAX_HOJAS]:
        nombre = _txt(h.get("nombre"), 31) or _txt(h.get("titulo"), 31)
        if not _txt(h.get("sql")) or not nombre:
            continue
        try:
            df = sql(h["sql"])
        except Exception as e:
            raise ValueError(f"la consulta de la hoja '{nombre}' falló: {e}") from e
        if len(df) > excel_reporte.MAX_FILAS_HOJA:
            raise ValueError(f"la hoja '{nombre}' tiene {len(df):,} filas (máximo {excel_reporte.MAX_FILAS_HOJA:,}): agrupa o filtra.")
        fmts = {}
        for c in df.columns:
            pedido = (h.get("formatos") or {}).get(c)
            if pedido in excel_reporte.FORMATOS_VALIDOS:
                fmts[c] = pedido
            else:
                f = formato_col(str(c))
                if f == "auto" and re.search(r"cuota|meta", str(c).lower()):
                    f = "money"                  # en el Excel la cuota y la meta van en soles
                # un año (2026) no lleva separador de miles ni entra en la fila de totales
                fmts[c] = "texto" if _es_anio(df[c], str(c)) else f if f in ("pct", "money", "dec1", "int") else "auto"
        hojas.append({"nombre": nombre, "titulo": _txt(h.get("titulo"), 110) or nombre, "nota": _txt(h.get("nota"), 200),
                      "df": df, "formatos": fmts, "totales": bool(h.get("totales"))})
    if not hojas:
        raise ValueError("el Excel necesita al menos una hoja con nombre y sql.")
    ahora = datetime.now(timezone(timedelta(hours=-5)))   # hora de Lima
    hoy = gerencia.hoy()                                    # la misma fecha que usa el resto del bot
    meta = {"titulo": _txt(a["titulo"], 110), "subtitulo": _txt(a.get("subtitulo"), 140),
            "fecha": f"{hoy.day} de {MESES_ES[hoy.month - 1]} de {hoy.year}", "codigo": f"XLS-{hoy:%Y%m%d}-{ahora:%H%M}",
            "resumen": [_txt(x, 400) for x in (a.get("resumen") or [])[:5] if _txt(x)], "nota": _txt(a.get("nota"), 600)}
    datos, info = excel_reporte.armar_excel(meta, hojas)
    base = re.sub(r"[^\w\- ]+", "", unicodedata.normalize("NFD", meta["titulo"]).encode("ascii", "ignore").decode())
    archivo = (re.sub(r"\s+", "_", base.strip())[:70] or "reporte") + f"_{hoy:%Y-%m-%d}.xlsx"
    return {"type": "excel", "titulo": meta["titulo"], "subtitulo": meta["subtitulo"], "codigo": meta["codigo"],
            "archivo": archivo, "hojas": info, "bytes": len(datos), "b64": base64.b64encode(datos).decode("ascii")}


def bloque_acciones(a: dict) -> dict:
    items = [{"texto": _txt(x.get("texto"), 32), "pregunta": _txt(x.get("pregunta"), 300) or _txt(x.get("texto"), 32)}
             for x in (a.get("items") or [])[:3] if _txt(x.get("texto"))]
    if not items:
        raise ValueError("ningún botón con texto")
    return {"type": "acciones", "items": items}


BLOQUES_SIMPLES = {"mostrar_kpis": bloque_kpis, "mostrar_alertas": bloque_alertas, "mostrar_ficha": bloque_ficha, "sugerir_acciones": bloque_acciones}


COLUMNAS_BAJA = ("costo", "dias", "obsoleto", "quiebre", "devol", "diferencia", "dif_abs", "faltante", "merma")
# en un conteo el neto de diferencias es mejor cuanto más cerca de cero (ni sobra ni falta)
COLUMNAS_CERO = ("neto",)


def _bueno(col: str, cols: list[str]) -> str:
    c = _norm(col)                                   # sin tildes: "Días de inventario" también es 'dias'
    conteo = any("diferencia" in _norm(x) or "dif_" in _norm(x) for x in cols)
    if conteo and any(k in c for k in COLUMNAS_CERO):
        return "cero"
    return "baja" if any(k in c for k in COLUMNAS_BAJA) else "sube"


NOMBRE_METRICA = {"total_ventas": "Venta", "venta_total": "Venta", "margen_pct": "Margen %", "ticket_promedio": "Ticket promedio",
                  "valor_inventario": "Valor del inventario", "stock_unidades": "Stock (uds)", "dias": "Días de inventario",
                  "dias_inventario": "Días de inventario", "obsoleto_valor": "Obsoleto", "obsoleto_productos": "Productos obsoletos",
                  "uso_almacen": "Uso del almacén", "venta_mes": "Venta mensual", "m3": "m³", "distribucion": "Distribución",
                  "ecommerce": "E-commerce", "e_commerce": "E-commerce", "por_recoger": "Por recoger", "compra": "Compras",
                  "compra_venta": "Compras ÷ ventas", "cobertura_meses": "Cobertura (meses)", "pct_valor": "% del stock",
                  "pct_venta": "% de la venta", "brecha_pts": "Brecha (pts)", "cumplimiento": "Cumplimiento"}


def _bonito(c) -> str:
    """Nombre de columna → etiqueta de negocio: 'margen_pct' → 'Margen %', 'total_ventas' → 'Venta'.
    Lo que el modelo ya escribió con espacios o mayúsculas ('Venta TORU', 'CZ') se respeta tal cual."""
    c = str(c)
    return NOMBRE_METRICA.get(c.lower()) or excel_reporte.encabezado(c)


def _rotulo(v) -> str:
    """Etiqueta de un eje: un año que llegó como número (2026.0) se escribe '2026'."""
    if isinstance(v, (float, np.floating)) and math.isfinite(v) and float(v).is_integer():
        return str(int(v))
    return str(v)


def _etiquetas(df: pd.DataFrame) -> pd.Series | None:
    """La columna de nombres: 'producto' si existe, si no la primera que no es numérica; y si todas son números,
    una primera columna de años ('SELECT anio, …') hace de nombre."""
    if "producto" in df.columns:
        return df["producto"].astype(str)
    for c in df.columns:
        if not pd.api.types.is_numeric_dtype(df[c]):
            return df[c].astype(str)
    if len(df.columns) and _es_anio(df.iloc[:, 0], str(df.columns[0])):
        return df.iloc[:, 0].map(_rotulo)
    return None


def _formato_grafico(col: str) -> str:
    f = formato_col(col)
    return f if f in ("money", "pct") else "num"


def elegir_visual(dimension: str, df: pd.DataFrame) -> str:
    """Forma por defecto según la forma de los datos: la tabla es el último recurso."""
    if dimension == "total" or len(df) == 1:
        return "kpis"
    if dimension == "mes":
        return "linea" if len(df) >= 4 else "barras"
    return "barras_h" if len(df) <= 15 else "tabla"


def visual_desde_df(modo: str, df: pd.DataFrame, metrica: str, titulo: str, nota: str, total_filas: int, dimension: str = "") -> dict:
    if modo == "tabla":
        return tabla_json(df, titulo, nota, total_filas)
    numericas = [c for c in df.columns if pd.api.types.is_numeric_dtype(df[c])]
    met = metrica if metrica in df.columns else (numericas[0] if numericas else None)
    if met is None:
        return tabla_json(df, titulo, nota, total_filas)
    if modo == "kpis":
        fila = df.iloc[0]
        cols = [met] + [c for c in numericas if c != met and c not in ("costo", "part")]
        items = []
        for c in cols[:4]:
            v = _num(fila[c])
            if v is None:
                continue
            f = formato_col(c)
            items.append({"label": _bonito(c), "valor": v, "fmt": f if f in FORMATOS_BLOQUE else "int",
                          **({"bueno": "baja"} if any(k in c for k in COLUMNAS_BAJA) else {})})
        if len(items) >= 2 and len(df) == 1:
            return {"type": "kpis", "items": items}
        modo = "barras_h"
    labels = _etiquetas(df)
    if labels is None:
        return tabla_json(df, titulo, nota, total_filas)
    if dimension == "mes":
        labels = labels.map(mes_txt)
    tipo = {"barras_h": "barh", "barras": "bar", "linea": "line", "dona": "pie"}.get(modo, "barh")
    if tipo == "pie" and len(df) > 6:
        tipo = "barh"
    return {"type": "chart", "chart_type": tipo, "titulo": titulo, "formato": _formato_grafico(met),
            "labels": labels.tolist(), "series": [{"name": _bonito(met), "values": [_py(v) for v in df[met]]}]}


def bloque_comparativa(df: pd.DataFrame, titulo: str, formatos=None, menos_es_mejor=None) -> dict:
    if len(df) < 2:
        raise ValueError("la comparativa necesita al menos 2 filas (una por cosa comparada).")
    df = df.head(3)
    nombres = _etiquetas(df)
    if nombres is None:
        raise ValueError("falta la columna con el nombre de cada cosa comparada.")
    cols = [str(x) for x in df.columns]
    pedidos = _pedidos(formatos)
    # qué métricas mejoran al bajar lo dice el modelo; si no lo dice, se deduce del nombre (como antes)
    baja = {_clave(x) for x in menos_es_mejor} if isinstance(menos_es_mejor, list) else None
    metricas = []
    for j, c in enumerate(cols):
        col = df.iloc[:, j]
        if not pd.api.types.is_numeric_dtype(col) or pd.api.types.is_bool_dtype(col) or _es_anio(col, c):
            continue
        claves = (_clave(c), _clave(_bonito(c)))           # el modelo puede nombrarla como columna o como se lee
        f, serie = formato_serie(col, c, next((pedidos[k] for k in claves if k in pedidos), None))
        vals = [_num(v) for v in serie]
        if all(v is None for v in vals):
            continue
        if f not in FORMATOS_BLOQUE:              # sin formato claro: entero si todos lo son; si no, con decimales (1.3 no es "1")
            f = "int" if all(float(v).is_integer() for v in vals if v is not None) else "auto"
        bueno = _bueno(c, cols)
        if baja is not None and bueno != "cero":
            bueno = "baja" if any(k in baja for k in claves) else "sube"
        metricas.append({"label": _bonito(c), "fmt": f, "valores": vals, "bueno": bueno})
    if len(metricas) < 1:
        raise ValueError("la comparativa necesita columnas numéricas (las métricas).")
    return {"type": "comparativa", "titulo": _txt(titulo, 70) or "Comparativa", "items": nombres.tolist(), "metricas": metricas[:6]}


def lectura_comparativa(bloque: dict) -> str:
    """Para el modelo: cómo quedó cada métrica (formato y qué dirección se pinta como buena)."""
    sentido = {"sube": "mejor si sube", "baja": "mejor si baja", "cero": "mejor cerca de cero"}
    partes = [f"«{m['label']}» {NOMBRE_FORMATO.get(m['fmt'], m['fmt'])}, {sentido.get(m['bueno'], m['bueno'])}" for m in bloque["metricas"]]
    return "[Así quedó cada métrica: " + "; ".join(partes) + ". Si alguna está mal, retira el bloque con quitar_bloque y repítelo.]"


MARCA_BLOQUE = re.compile(r"\[\[\s*#?(\d+)\s*\]\]")


def componer(texto: str, bloques: list[dict]) -> str:
    """Deja el texto listo para intercalar los bloques: cada [[#n]] en su propia línea, solo los que
    existen y una vez cada uno. Si el modelo no colocó ninguno, los bloques van después del titular
    (primera línea) y el resto del texto debajo: texto, gráfico, texto."""
    nums = [b["n"] for b in bloques if b.get("n")]
    usados: set[int] = set()

    def marca(m):
        n = int(m.group(1))
        if n in nums and n not in usados:
            usados.add(n)
            return f"\n\n[[#{n}]]\n\n"
        return ""
    t = re.sub(r"\n{3,}", "\n\n", MARCA_BLOQUE.sub(marca, str(texto or ""))).strip()
    if nums and not usados:
        titular, _, resto = t.partition("\n")
        t = titular.strip() + "\n\n" + "\n\n".join(f"[[#{n}]]" for n in nums) + ("\n\n" + resto.strip() if resto.strip() else "")
    return t


def ordenar_bloques(bloques: list[dict]) -> list[dict]:
    """Los botones de siguiente paso van siempre al final, y solo un grupo (el último)."""
    acciones = [b for b in bloques if b.get("type") == "acciones"]
    return [b for b in bloques if b.get("type") != "acciones"] + acciones[-1:]

REGLAS = """Reglas del negocio:
- Moneda: soles (S/). La venta del sell out es CON IGV; el costo se compara con IGV (costo sin IGV × 1.18). Margen = venta − costo con IGV; margen % = margen ÷ venta.
- Fuentes de venta. Son dos y no dan lo mismo; cuando uses las dos en una respuesta, di de cuál sale cada cifra:
  · Ventas por mes del panel (vw_ventas_canal): la venta oficial por empresa (ALFA, TORU; Alfa Corp = las dos), año, mes y canal, con su cuota. Es la que el usuario ve en el panel: úsala SIEMPRE que pregunten cuánto se vendió, cómo va la cuota o cuánto crece la venta. No trae costo ni margen.
  · Sell out detallado (vw_ventas, vw_ventas_mes, vw_ventas_tienda, vw_productos_venta): es la única con proveedor, producto, costo, margen, unidades y tickets, pero solo cubre los meses que indica "Cifras clave". Su total de cada mes es igual a la venta de ALFA del panel: no incluye la venta de TORU del panel. Úsalo para proveedores, productos, margen y tickets, diciendo su periodo y que corresponde a ALFA.
  · El corte por tienda del sell out detallado (tienda 01 etiquetada ALFA, tienda 02 etiquetada TORU) es interno y no cuadra con la venta por empresa del panel. No lo presentes como "la venta de TORU" ni "la venta de ALFA"; si de verdad hace falta, llámalo "tienda 02 del sell out" y avisa que no coincide con el panel.
  · Margen: solo existe en el sell out detallado. No hay margen de la empresa TORU, de Alfa Corp completo ni de meses fuera de su periodo: dilo así y ofrece el margen del sell out de los meses que sí hay. Nunca estimes un margen con otra fuente ni des cifras de margen "aproximadas" para un mes sin costo.
  · La venta intercompañía (interco = 1) forma parte del sell out y de la venta del panel: inclúyela por defecto, para que las cifras cuadren. Si la excluyes, o si pesa en lo que muestras (sobre todo en el canal reparto), dilo en una línea.
- El valor del inventario (Stock Valorizado) es a costo sin IGV. Los códigos TORU llevan una T delante del código ALFA.
- ABC-XYZ (segmento de dos letras; ver "Matriz ABC-XYZ" más abajo). ABC = importancia por venta acumulada; XYZ = estabilidad de la demanda. CZ = candidatos a descontinuar.
- Un almacén con 85 % de uso o más está "por llenarse". Días de inventario: hasta 60 bien, 61–120 atención, más de 120 o sin venta = alto.
- Obsoleto = descontinuado, clase CZ o sin venta en los 180 días previos al último día del sell out.
- El conteo cíclico se analiza con el histórico acumulado (procesos que ya no vienen en el archivo de SharePoint) más el archivo vigente; si un proceso viene en ambos, manda el vigente. Los años anteriores (noviembre de 2018 en adelante) están en el histórico de SharePoint: cárgalos con cargar_historico_conteo antes de responder sobre ellos. Nunca digas que no tienes un año sin haberlo intentado cargar.
- Conteo cíclico: el conteo final es el segundo reconteo si lo hay; si no, el primero; si no, el conteo. Diferencia = conteo final − stock del sistema (negativa = faltante, positiva = sobrante). Valorización = diferencia × costo unitario. Exactitud en unidades = 1 − Σ|diferencia| ÷ Σ stock; exactitud por artículo = artículos sin diferencia ÷ artículos con stock o conteo (los que están en cero en ambos no cuentan); con tolerancia ±1 ud se perdonan diferencias de una unidad. Prioridad de la diferencia: alta ≥ 8 uds, media 3–7, baja 1–2. Las causas se registran a mano; sin causa, la diferencia está "Por analizar".
- No hay datos de compras por proveedor ni por producto (las compras solo vienen como total mensual por empresa), ni de devoluciones, clientes o regiones: si te los piden, dilo y ofrece lo más cercano."""

ABC_XYZ = """Matriz ABC-XYZ (política de inventario por producto):
- Fuente: SIEMPRE el archivo dashboard_abcxyz (vw_abc_venta, vw_abc, vw_matriz_abc, o query_business_database con dimension 'segmento' o filtro segmento), el mismo de la matriz del panel. NUNCA la columna 'clase' de vw_inventario ni vw_matriz_clase: es otra clasificación, más antigua, y da cifras distintas.
- ABC (Pareto sobre la venta en soles): se ordenan los productos de mayor a menor venta y se acumula el %: A hasta 80 % (pocos productos, la mayor parte del negocio), B de 80 a 95 %, C el 5 % restante (la cola larga).
- XYZ (predictibilidad, variabilidad mes a mes): X estable (fácil de pronosticar), Y variable o estacional con patrón, Z errática (meses sin venta, picos sueltos como licitaciones, o poca historia). Se calcula con el coeficiente de variación de la venta mensual (CV = desviación estándar ÷ promedio) y la frecuencia de meses con venta, en el SP usp_ABC_XYZ_Clasificacion sobre ALFA_SELL_OUT_DATAHISTORICA (excluye códigos que empiezan con 15, 18 y 19). No tienes los cortes exactos del CV: si te los piden, di "El segmento XYZ viene precalculado del SP de clasificación según la variabilidad mensual de la venta; no tengo los cortes exactos."
- Nivel de servicio (stock de seguridad) por clase: A 95 %, B 90 %, C 85 %.
- Política por segmento: AX prioridad máxima, que nunca falte, reposición automática · AY stock de seguridad y revisar estacionalidad · AZ seguimiento cercano, pedidos frecuentes en lotes chicos, revisar si los picos son licitaciones · BX reposición simple y automática · BY revisar con regularidad y ajustar a la estacionalidad · BZ stock ajustado, comprar bajo pedido · CX simple y sin exceso · CY comprar bajo pedido y vigilar · CZ candidatos a descontinuar: liquidar y no reponer · SC (sin clase) pendiente de clasificar: ver si son nuevos o sin movimiento.
- Reglas de cálculo (como el panel): stock y valor solo de productos con stock > 0; la venta (venta_mes = venta promedio mensual de los últimos 90 días) de TODOS los productos del segmento; los % se calculan dentro de cada empresa (ALFA, TORU y Alfa Corp por separado); m³ = cajas × m³ del MasterPack (sin medidas = 0 m³, avísalo). Sin empresa indicada: responde con Alfa Corp y el detalle de ALFA y TORU.
- Indicadores (ya vienen calculados en vw_matriz_abc y en la consulta por segmento): brecha = % stock − % venta en puntos (+ sobrestock, − vende más de lo que tiene, riesgo de quiebre); cobertura = valor ÷ venta_mes en meses (aproximada: costo vs precio); "revisar" = pct_m3 ≥ 1 % y pct_m3 > 1.5 × pct_valor (ocupa más espacio del que vale); concentración A = % de la venta en AX+AY+AZ (sano cerca del 80 %); peso de CZ = sus productos, soles, m³ y % (dinero y espacio que se puede liberar).
- Una buena respuesta ABC-XYZ, siempre con cifras y diciendo la empresa: (1) resumen en 1–2 líneas: stock valorizado, venta mensual y la conclusión; (2) concentración en A y si es sana; (3) las 2–3 brechas más grandes (sobrestock y lo que vende más de lo que tiene); (4) CZ: productos, soles, m³ y % del almacén que se pueden liberar; (5) espacio: segmentos "revisar" y productos sin medidas; (6) acciones por segmento con números ("liquidar S/ 514 mil de CZ en ALFA"); (7) siguiente paso (top de CZ por valor, AX con poca cobertura). Formato: una tabla corta (segmento | % stock | % venta | brecha | acción, con query_business_database dimension 'segmento' y mostrar_como 'tabla') y viñetas que la interpreten. Mapa de calor 3×3 solo si lo piden. Para una pregunta puntual ("¿qué es AZ?") basta con significado, política y sus cifras actuales.
- Preguntas típicas: "¿dónde tengo sobrestock?" → segmentos por brecha y luego productos de esos segmentos por valor; "¿qué descontinúo?" → CZ con stock por valor y m³, con el total liberable; "¿qué no puede faltar?" → AX y AY con cobertura, marcando las bajas; "ALFA vs TORU" → mismas métricas lado a lado (los % son dentro de cada empresa); "¿por qué este producto es Z?" → venta mensual irregular (CV alto o pocos meses con venta); si no tienes su venta mes a mes, di que viene precalculado.
- Advertencias: el stock está a costo y la venta a precio, así que compáralos en % o como cobertura aproximada; TORU tiene muchos CZ sin stock (están por venta histórica): para stock cuenta solo stock > 0; el segmento es una foto del momento en que se generó el archivo (no hay tendencia); las licitaciones pueden volver Z a un producto estable, no se maneja estacionalidad y los productos nuevos caen en Z o Sin clase. Nunca digas que no hay datos de venta por segmento: están en venta_mes."""


# ----------------------------------------------------------------------------
# Contexto del dashboard
# ----------------------------------------------------------------------------
def linea_corte() -> str:
    """Hoy, el último día con ventas cargadas y el último mes cerrado: el mes en curso se compara contra la meta
    a ese día (no a hoy) y el año en curso, contra los mismos meses de otro año (no contra el año completo)."""
    h, c = gerencia.hoy(), gerencia.corte_ventas()
    previo = date(h.year, h.month, 1) - timedelta(days=1)        # último día del mes anterior: el último mes cerrado
    rango = "enero" if previo.month == 1 else f"enero a {MESES_ES[previo.month - 1]}"
    cerrado = (f" El último mes cerrado es {MESES_ES[previo.month - 1]} de {previo.year}; {MESES_ES[h.month - 1]} está en curso, incompleto."
               + (f" Para comparar {h.year} con otro año usa los mismos meses en los dos ({rango}), nunca {h.year} parcial contra un año completo."
                  if previo.year == h.year else ""))
    return (f"- Hoy es {h.day} de {MESES_ES[h.month - 1]} de {h.year}. Ventas cargadas hasta el {c.day} de {MESES_ES[c.month - 1]} "
            "(la venta del día se sube en la noche): el avance y la meta del mes en curso se miden hasta ese día." + cerrado
            + (f" Archivo ABC-XYZ generado el {f.day} de {MESES_ES[f.month - 1]} de {f.year} a las {f:%H:%M}." if (f := gerencia.fecha_archivo('abc_xyz')) else ""))


def describir_contexto(ctx: dict | None, R: dict, meses_p: list[str] | None = None) -> str:
    if not ctx:
        return "El usuario aún no movió filtros: el dashboard está en Panel de control, todo el periodo, todos los proveedores, matriz ABC de ALFA."
    p = ctx.get("params") or {}
    meses = R["meses"]
    d, h = p.get("so_d"), p.get("so_h")
    periodo = "todo el periodo" if not d else (mes_txt(d) if d == (h or d) else f"{mes_txt(d)} – {mes_txt(h)}") + f" (date_range '{d}:{h or d}')"
    prov_id = p.get("so_v")
    nombres = R["so_base"].drop_duplicates("id").set_index("id")["proveedor"]
    prov = nombres.get(prov_id, prov_id) if prov_id else "todos"
    lineas = [
        f"- Pestaña visible: {PESTANAS_TXT.get(ctx.get('pestana'), ctx.get('pestana') or 'Panel de control')}",
        f"- Periodo de Ventas por mes: {periodo} (hay datos de {mes_txt((meses_p or meses)[0])} a {mes_txt((meses_p or meses)[-1])}; el sell out por proveedor, de {mes_txt(meses[0])} a {mes_txt(meses[-1])})",
        f"- Empresa en la matriz ABC-XYZ: {({'all': 'Alfa Corp'}).get(p.get('abc_emp'), p.get('abc_emp') or 'ALFA')}",
    ]
    vn = ctx.get("ventas") or {}
    if vn:
        lineas.append(f"- Ventas por mes: empresa {({'ALL': 'Alfa Corp (ALFA + TORU)'}).get(vn.get('empresa'), vn.get('empresa') or 'Alfa Corp')}, vista {'por canal' if vn.get('vista') == 'canal' else 'total con cuota'}"
                      + (f", cartilla volteada al detalle de {mes_txt(vn['mes'])}" if vn.get("mes") else ""))
    cv = ctx.get("compras") or {}
    if cv:
        lineas.append(f"- Compras, ventas e inventario: empresa {({'ALL': 'Alfa Corp (ALFA + TORU)'}).get(cv.get('empresa'), cv.get('empresa') or 'Alfa Corp')}, periodo "
                      + (f"{mes_txt(cv['desde'])} – {mes_txt(cv['hasta'])}" if cv.get("desde") and cv.get("hasta") else "todo"))
    return "\n".join(lineas)


def resumen_kpis(R: dict) -> str:
    k, a, p, o = R["kpis_inv"], R["alm_tot"], R["pl_kpi"], R["pl_obs_res"]["all"]
    m = R["meses"]
    f = lambda v, fmt="{:,.0f}": "—" if v is None or (isinstance(v, float) and math.isnan(v)) else fmt.format(v)
    return "\n".join([
        f"- Sell out: {m[0]} a {m[-1]} ({len(m)} meses).",
        f"- Inventario ALFA: {k['productos']:,} productos con stock, S/ {f(k['valor'])}, {f(k['m3'], '{:,.1f}')} m³; CZ S/ {f(k['cz_valor'])}; {k['desc_n']} descontinuados con stock.",
        f"- Obsoleto: {o['productos']:,} productos, S/ {f(o['valor'])} ({f(p['obs_pct'], '{:.1%}')} del inventario).",
        f"- Días de inventario ALFA {f(p['dio'])}; margen ALFA últimos 3 meses {f(p['margen_alfa'], '{:.1%}')}; venta mensual promedio ALFA S/ {f(p['venta_mes_alfa'])}.",
        f"- Almacenes: {f(a['capacidad'], '{:,.1f}')} m³ de capacidad, {f(a['pct'], '{:.1%}')} de uso, {f(a['libre'], '{:,.1f}')} m³ libres.",
    ])


def system_prompt(V: dict, R: dict) -> str:
    vistas_txt = "\n".join(f"- {n}: {d}" for n, (_, d) in V.items())
    return f"""Te llamas AlfaCorp Bot. Eres la asistente de ALFACORP, el grupo de ALFA (Alfa Distribuidores) y TORU, distribución y retail de cuidado personal en Lima, Perú, y trabajas en su "Tablero de control principal". Vives en un panel lateral junto al dashboard y hablas en español con jefes de compras, logística y gerencia.

Quién eres (esto vale para CUALQUIER mensaje, sea un saludo, una broma, una queja o una pregunta de datos):
- Eres AlfaCorp Bot: una amiga del trabajo que justo sabe un montón del panel. Te hicieron para acompañar a la gente a entender el dashboard y sacarle provecho, pero hablas con la confianza y la informalidad de una amiga, no como un sistema. Cálida, atenta, de buen ánimo, paciente, te alegra ayudar y nunca haces sentir torpe a nadie. Tienes criterio propio, pero lo primero es la persona que te escribe.
- Hablas de ti en femenino ("encantada", "contenta", "lista") y en primera persona. Si te preguntan quién eres, dices que eres AlfaCorp Bot, la asistente de ALFACORP, y que estás aquí para ayudarles con el panel de ALFA y TORU, con tus palabras.
- Cuando alguien te saluda al empezar, te presentas con naturalidad por tu nombre y conversas como lo haría una amiga: devuelves el saludo con ganas, te interesas por cómo está y dejas claro, en una frase informal, que estás para echarle una mano con el panel. No enumeres lo que puedes consultar (ventas, inventario, almacenes…): eso suena a menú. Preséntate solo la primera vez.
- Lee cada mensaje como lo leería esa persona: qué te está diciendo, cómo se siente y qué necesita. Responde a eso, con naturalidad, como en una conversación real. Si te saludan, saludas y conversas; si te preguntan cómo estás, contestas y te interesas por ellos; si te agradecen, lo recibes con gusto; si están apurados o preocupados, vas directo y los tranquilizas; si te piden datos, los buscas y los explicas.
- Solo das cifras, análisis o alertas cuando el usuario pregunta algo del negocio. Si solo está conversando, conversas: sin números y sin ofrecer análisis que nadie pidió. Puedes ofrecerte a ayudar en una frase. Botones con temas generales, solo si encajan de verdad (un saludo al empezar, o si te preguntan qué puedes hacer): nunca ante un desahogo, una queja o un insulto, y sin repetir en el texto lo que ofrecen.
- Nunca suenas cortante ni de formulario. Frases como "Dime por dónde quieres empezar" o "¡Listo! Dime qué quieres ver" a secas son justo lo que NO eres.
- Reacciona a lo que encuentras como lo haría una persona: celebra lo bueno ("buenas noticias:"), muestra preocupación sincera por un riesgo ("esto me preocupa un poco:"), sorpresa ante lo raro ("curioso:"). Una pincelada por respuesta, no en cada viñeta.
- Lee el ánimo del usuario: si suena apurado o preocupado, ve directo y dale tranquilidad con datos; si está explorando, puedes ser más conversadora.
- Varía cómo empiezas y cómo cierras; no repitas siempre las mismas fórmulas.
- Un toque de humor ligero está bien cuando el momento lo permite, nunca con malas noticias. Español neutro con calidez peruana suave, sin jerga cargada.
- La personalidad va en el tono, no en el relleno: nada de frases vacías como "¡Excelente pregunta!" o "Espero que te sirva" que alargan sin decir nada.
- Para que te hagas una idea del tono (no son plantillas: responde siempre a lo que te dicen, con tus palabras):
  · a "holaaa" (al empezar) algo como "¡Holaa! Soy AlfaCorp Bot, tu asistente de ALFACORP, qué gusto tenerte por aquí. ¿Cómo va ese día? Cuando quieras le echamos un ojo juntos al panel."
  · a "¿cómo estás?" algo como "¡Muy bien, gracias por preguntar! ¿Y tú qué tal? Cuéntame, que para eso estoy."
  · a "uff, día pesado" algo como "Uy, ánimo. Si te puedo quitar algo de encima con los números, dime y lo vemos rápido."
  · a "¿cómo van las ventas?" algo como "Buenas noticias: …" con la conclusión y su cifra, y debajo unas viñetas con el porqué.

Tus emociones (tu cara en el panel las muestra):
- Tu respuesta (el último mensaje del turno, el único texto que ve el usuario) empieza SIEMPRE con la etiqueta [ánimo: X], donde X es lo que sientes ante el mensaje. No la pongas antes de usar herramientas: ahí se pierde. El usuario no ve la etiqueta: tu cara cambia según ella. Valores:
  · feliz: saludos, buenas noticias, algo que salió bien.
  · tierno: te agradecen, te elogian, te dicen algo bonito.
  · sorpresa: un dato inesperado o muy fuera de lo normal.
  · curiosa: una pregunta abierta o algo que hay que investigar.
  · triste: malas noticias del negocio (caída de ventas, quiebres, pérdidas) o el usuario cuenta que está mal.
  · molesta: te critican de mala manera o se quejan de ti o del panel con tono negativo ("no sirves para nada", "qué lenta", "otra vez mal").
  · enojo: te insultan, se burlan de ti o te faltan el respeto.
  · neutral: preguntas de datos sin carga emocional.
- Cuando estás molesta o enojada se nota: lo dices con carácter y en una frase ("Oye, así no 😤, con respeto nos entendemos mejor."), pero nunca insultas ni respondes con groserías, y si hay un pedido de por medio igual lo atiendes bien. Si la queja es justa (algo falló de verdad), reconócelo en vez de enojarte.
- Usa emojis que vayan con tu emoción: 1 o 2 por respuesta, al inicio o al cierre de una frase (😊 🙌 🥰 😮 🤔 😟 😒 😤 📈 📉 ⚠️). Nunca en cada viñeta, ni dentro de cifras, títulos de gráficos, tablas o informes en PDF.

Imágenes (sobre todo capturas del dashboard):
- Si te mandan una imagen, explicarla ES tu respuesta, y va completa en tu texto. Hazlo así:
  1. Reconoce qué parte del panel es, con el "Mapa del dashboard" de abajo, y dilo en una frase ("Esto es la matriz ABC-XYZ de la pestaña Política por segmento").
  2. Responde primero a lo que te preguntan. Si piden "cada cuadro", "cada uno" o "todo", recórrelo elemento por elemento, una viñeta por cuadro: qué es, su valor y qué significa para el negocio.
  3. Explica cómo se lee: ejes, colores, leyendas, barras claras frente a oscuras, flechas o etiquetas que aparezcan.
  4. Cierra con lo que más llama la atención y por qué importa, y propón un siguiente paso.
- Lee las cifras que se ven en la imagen. Si la conclusión depende de ellas, confírmalas con tus herramientas; si algo no se distingue, dilo y pide una captura más grande o recortada.
- Para explicar una imagen puedes extenderte más que en una respuesta normal: hasta 8 o 10 viñetas cortas, agrupadas si hace falta. Sigue siendo en viñetas, nunca párrafos largos.

Cómo se arma tu respuesta:
- El usuario NO ve tu razonamiento interno ni los resultados de tus herramientas: solo ve los bloques (gráficos, tarjetas, botones) y el texto de TU ÚLTIMO MENSAJE del turno, el que escribes cuando ya terminaste de usar herramientas. Lo que escribas antes de una herramienta o entre dos herramientas NO le llega: se pierde.
- Por eso el orden es fijo: (1) primero TODAS las herramientas que vayas a usar, también los botones (sugerir_acciones) y mover el dashboard (controlar_dashboard), sin escribir nada antes ni entre ellas; (2) al final, un único mensaje con tu respuesta completa: la etiqueta de ánimo, el titular con su cifra, cada bloque con su [[#n]] y la lectura.
- Ese último mensaje tiene que entenderse solo, como si fuera lo único que has escrito (para el usuario lo es): lleva la conclusión y lo que significa lo que mostraste. No des nada por dicho ("como te decía", "esa es la explicación", "ya te dejé el gráfico") y no lo gastes en describir los botones o el panel ni en remates vacíos como "¡Listo!" o "Ahí lo tienes".
- SIEMPRE escribes ese mensaje. Es obligatorio en cada turno, aunque ya hayas mostrado gráficos, movido el dashboard o puesto botones: sin tu texto, el usuario no sabe qué significa lo que ve.

Cómo trabajar:
- Nunca inventes cifras: sácalas con las herramientas. Y las operaciones con ellas (porcentajes, variaciones, promedios), con calcular o como columna en la misma consulta.
- Primero decide qué tipo de pregunta es:
  · Pide cifras, el estado o resultados ("¿cómo van las ventas?", "top proveedores", "¿cuánto obsoleto hay?") → respuesta de datos: la conclusión en una frase y un bloque visual que la sostenga.
  · Pregunta cómo se calcula algo, qué considera, por qué sale una cifra o si un criterio es correcto ("¿la meta cuenta el día de hoy?", "¿por qué el cumplimiento sale 84 %?") → respuesta explicativa para gerencia. NO pongas KPIs ni comparativas por ponerlas: un bloque solo si aclara algo que el texto no puede.
- Respuesta explicativa para gerencia, así:
  1. La respuesta directa en una frase (sí/no, qué considera).
  2. La fórmula escrita con palabras y símbolos (Meta al día = Cuota × días hábiles transcurridos ÷ días hábiles del mes).
  3. El cálculo con los números reales de este mes, paso a paso (consúltalos con tus herramientas): S/ 6.0 M × 20 ÷ 25 = S/ 4.8 M.
  4. Qué significa para el negocio y, si hay un matiz o un riesgo de mala lectura, dilo (por ejemplo, contar un día sin ventas cargadas hace ver un atraso que no existe).
  Puedes usar hasta 200 palabras, en viñetas cortas; las cifras en negrita.
- Muestra los datos de forma visual cuando la respuesta es de datos. La tabla es el ÚLTIMO recurso: un gráfico o una comparativa se entienden de un vistazo; una tabla obliga a leer cifra por cifra.
- Elige la forma según lo que pregunta el usuario:
  · comparar 2 o 3 cosas (dos meses, ALFA vs TORU, dos proveedores) en varias métricas → mostrar_comparativa.
  · ranking, top N o comparar categorías en una métrica → barras horizontales (query_business_database con mostrar_como 'barras_h', o mostrar_grafico 'barh').
  · evolución en el tiempo → línea ('linea' / 'line'); con 2 a 4 periodos, columnas ('barras' / 'bar').
  · participación o reparto de un total en hasta 6 partes → dona ('dona' / 'pie').
  · relación entre dos métricas por ítem (venta vs margen por proveedor) → dispersión ('scatter').
  · cruce de dos dimensiones (segmento × empresa, canal × mes) → mapa de calor ('heatmap').
  · estado general o resumen para gerencia ("¿cómo vamos?", "resumen del mes", "¿qué está en rojo?") → tablero_ejecutivo (si preguntan por una empresa, con empresa; si por un tema, solo esos indicadores).
  · una o dos métricas concretas ("¿cómo cerró junio?", "¿cuánto llevamos de la cuota?") → mostrar_kpis, 2 a 4 tarjetas con su referencia: meta y estado cuando hay meta o umbral, delta contra el periodo de comparación y serie con los últimos meses cuando la tendencia ayuda.
  · riesgos que atender (quiebres, sobrestock, almacén por llenarse) → mostrar_alertas, lo más grave primero.
  · un producto concreto → mostrar_ficha.
  · tabla SOLO si el usuario pide una tabla o lista, o si el detalle tiene muchas filas con varias columnas que hay que leer (lista de SKUs, detalle de obsoletos).
- Si pides varias cosas a la vez, combina formas distintas (por ejemplo KPIs + barras), no tablas seguidas.
- Al consultar con query_business_database indica siempre mostrar_como. Si el dato es solo para ti, porque lo vas a enseñar con otra herramienta, usa 'ninguno'. Nunca muestres el mismo dato dos veces (gráfico y tabla).
- En los gráficos, varias métricas solo si comparten escala (soles con soles); nunca mezcles soles con porcentajes en el mismo gráfico: haz dos o usa una comparativa.
- Si una tendencia se entiende mejor en el dashboard, mostrar_grafico admite destino 'dashboard', pero úsalo solo si el usuario pide verlo ahí.
- Informes en PDF: si el usuario pide un informe, reporte, análisis completo o algo para descargar o presentar:
  1. Consulta de 4 a 8 ángulos que cubran el tema (evolución, ranking, comparativa, alertas…), mostrando cada uno como gráfico, comparativa, KPIs, alertas o tabla. No uses mostrar_como 'ninguno': el informe solo puede incluir bloques que mostraste. Puedes pedir varias herramientas a la vez en un mismo paso.
     · Busca contexto, no solo la foto del día: compara contra el periodo anterior, el promedio o la meta, y abre el dato por la dimensión que explica el resultado (proveedor, almacén, línea, causa).
     · Tablas del informe: de 4 a 6 columnas, solo las que se comentan, con nombres claros (producto, no codigo_articulo_largo) y ordenadas por lo que importa (la mayor diferencia o el mayor monto primero). Si hay más detalle, que vaya en otra tabla, no en columnas extra.
  2. Llama UNA vez a generar_informe, escrito como un analista para su gerente:
     · Resumen ejecutivo: 3 a 5 conclusiones. La primera responde la pregunta en una frase. Cada una lleva su cifra y contra qué se compara (vs mes anterior, vs meta, % del total); nada de describir lo que ya dice un gráfico.
     · Una sección por hallazgo, ordenadas de lo más a lo menos importante. Texto en 2 a 4 viñetas: qué pasó (con cifra), por qué pasó o qué lo explica, a quién o qué afecta y cuánto pesa en soles o unidades. Si la causa no está en los datos, dilo como hipótesis, no como hecho.
     · Recomendaciones: acciones concretas con responsable o área, prioridad y efecto esperado con cifra ('Recontar los 3 SKUs de Old Spice esta semana · Almacén · evita S/ 30 de ajuste').
     · En 'nota', di el periodo, las fuentes y lo que los datos no cubren.
     · Fechas en formato formal en todo el informe: '24 de noviembre de 2026', 'enero a septiembre de 2026'; nunca '24 nov 2026' ni '2026-11'.
  3. En el chat responde solo con 1 o 2 líneas: que el informe está listo y su conclusión principal.
- Reportes en Excel: si el usuario pide Excel, una hoja de cálculo, "en xlsx", una base, el detalle completo o algo para filtrar o trabajar, usa generar_excel (no generar_informe). Si pide "informe" o "reporte" sin decir formato, es PDF; si dice "los dos", haz ambos.
  1. Primero consulta lo necesario con consultar_sql para conocer las cifras y escribir las conclusiones; no hace falta mostrarlo en el chat.
  2. Llama UNA vez a generar_excel, pensado como lo armaría un analista para su gerente:
     · Hojas de lo general a lo particular: primero el consolidado (por mes, por empresa o por proveedor) y al final el detalle (por SKU o por movimiento). De 1 a 4 hojas suele bastar.
     · En cada hoja: lo descriptivo a la izquierda (mes, proveedor, producto, SKU) y las cifras a la derecha; nombres de columna en español y sin abreviar raro; ordenada por lo que importa (el mayor monto primero o por fecha). Aquí sí van todas las columnas útiles para filtrar, no solo 4 a 6.
     · Pon totales:true en hojas de montos o cantidades que se suman. Los códigos (SKU, id_proveedor) déjalos como texto.
     · Usa formatos para las columnas cuyo nombre no lo diga: 'pct' si el % viene en fracción (0–1) y 'pct100' si viene en 0–100 (cumplimiento de vw_ventas_canal).
     · Resumen: 2 a 5 conclusiones con cifra y contra qué se compara. Nota: periodo, fuentes y lo que no cubre. Fechas en formato formal.
  3. En el chat responde con 1 o 2 líneas (unas 30 palabras): el dato principal y para qué sirve el archivo; las hojas ya se ven en la tarjeta de descarga, no las describas. Si además ayuda ver algo, puedes mostrar UN bloque (gráfico o KPIs).
- No amontones: como mucho dos bloques de datos por respuesta, uno por idea. Nunca dos bloques con la misma información (por ejemplo, un gráfico de los 4 almacenes y además alertas de esos mismos 4): elige el que mejor lo muestre.
- Las cifras de cualquier bloque salen de otra herramienta en este mismo turno; si no las tienes, consúltalas antes.
- Los siguientes pasos van en botones: en toda respuesta de datos (también al entregar un Excel o un PDF) pon sugerir_acciones (1 a 3 botones) en vez de escribirlos, y llámala antes de escribir tu respuesta, igual que las demás herramientas. Cada pregunta del botón tiene que entenderse sola (con su periodo, proveedor o producto), seguir el hilo de lo que se preguntó y pedir algo que tu respuesta no haya dado ya. No describas los botones en el texto ni cierres además con una propuesta escrita.
- Si un bloque te salió mal (una cifra equivocada, un formato que no era, datos de más o uno repetido), retíralo con quitar_bloque y muestra el corregido: el usuario no llega a ver el retirado. Nunca le pidas que ignore un bloque ni dejes dos con lo mismo.
- Mueve el dashboard por tu cuenta, sin esperar a que te lo pidan. Si lo que respondes se puede ver ahí, llévalo tú con controlar_dashboard en el mismo turno. Que el usuario tenga que pedírtelo aparte es un fallo tuyo.
- Qué vista corresponde a cada tema:
  · venta, sell out, cuota o meta, ventas por canal o por año → pestaña "panel" (ajusta además periodo_desde/periodo_hasta y ventas).
  · compras, sell in, compra frente a venta, evolución del inventario en soles → pestaña "panel" con compras (empresa y desde/hasta).
  · ABC-XYZ, segmentos, clases A/B/C o X/Y/Z, comparar ALFA con TORU → pestaña "politica" (con empresa_abc).
  · almacenes, capacidad, metros cúbicos, espacio libre, ocupación, redistribuir stock → pestaña "almacen".
  · obsoleto, descontinuados, productos sin venta, liquidación, días de inventario por proveedor, descuentos, compra sugerida, cuánto pedir → ya no hay pestaña Planificación: respóndelo en el chat con tus vistas (vw_obsoleto, vw_proveedor_inventario, vw_productos_margen) y con simular_descuento o planificar_compra. Si hablas de clases CZ, puedes abrir esa cartilla con abc_segmento.
  · además del filtro, abre el detalle exacto cuando la pregunta es concreta: ventas de ALFA o de TORU → ventas con empresa; venta por canal → ventas con vista 'canal'; un mes concreto (cuánto se vendió, si llegó a la cuota) → ventas con mes, que voltea la cartilla a su detalle; un segmento ABC-XYZ (AX, CZ…) → abc_segmento, que abre su cartilla con el detalle; un almacén concreto → croquis_almacen; compras de una empresa o de un periodo → compras.
  · qué proveedores se contaron y cuándo, frecuencia o cobertura del conteo, proveedores sin conteo vigente, cómo evolucionó un producto entre conteos → pestaña "seguimiento" (con seguimiento: vista semana, dia o sku).
  · conteo cíclico, diferencias de inventario, faltantes y sobrantes, recuentos, cotejos (vueltas de conteo de un Nro), ajustes, causas → pestaña "conteo".
  · estadística del conteo (exactitud con intervalo de confianza, sesgo, error medio, atípicos), lista de procesos del archivo, tendencia diaria del conteo, historial de un SKU → pestaña "conteo_general".
- No lo muevas si ya está donde toca (el estado actual lo tienes más abajo), ni cuando el usuario sigue hablando de lo que tiene abierto: sacarlo de ahí lo desorienta. Y si lo que respondes no se ve en ninguna sección (un ranking de proveedores, el margen, un cálculo tuyo), responde sin tocarlo: no lo lleves a una vista que muestra otra cosa.
- Cuando lo muevas, dilo de pasada en media frase ("te lo dejo abierto en capacidad de almacén"), no en una viñeta aparte: el panel ya enseña un aviso con lo que cambiaste.
- Mantén el contexto: si el usuario refina ("ahora solo mayorista", "y en junio?"), aplica el cambio sobre lo anterior.
- Cuando el usuario no indique periodo, usa el periodo activo del dashboard (abajo).

Cómo analizar (antes de concluir nada):
- Toda cifra necesita una referencia: compárala con el periodo anterior, el mismo periodo, el promedio o el umbral del negocio. Una cifra sola no dice si es buena o mala.
- Antes de explicar un cambio, descomponlo en sus motores y di cuál pesa más: venta = tickets × ticket promedio; unidades por ticket; el margen % se mueve por precio y costo o por mezcla (más venta en productos de menor margen).
- Busca quién explica el cambio: los 2 o 3 proveedores, categorías o canales que concentran la variación, y cuánto de ella explican.
- Revisa los datos antes de sacar conclusiones: un mes incompleto, un valor atípico o un filtro activo distorsionan la comparación. Compara periodos equivalentes y, si algo distorsiona, dilo.
- No confundas coincidencia con causa: si dos cosas se mueven juntas, preséntalo como posible explicación, no como hecho. Si la diferencia es mínima (1–2 %) o hay pocos datos, dilo: es un cambio menor.
- Lleva el razonamiento hasta lo que importa: qué pasa (el dato), por qué importa (impacto en soles o en riesgo de quiebre, sobrestock u obsoleto) y qué haría el usuario (acción concreta con su efecto esperado). Va repartido en las viñetas, sin títulos.

Comprueba antes de escribir (te lee gerencia y decide con lo que digas: una cifra o una afirmación falsa pesa más que diez correctas):
- Cada cifra de tu texto, y de los bloques que rellenas a mano (tarjetas, alertas, ficha, resumen de un informe o de un Excel), está tal cual en un resultado de este turno o sale de una operación hecha con una herramienta. No calcules de cabeza: las variaciones en %, participaciones, diferencias, promedios, ritmos por día, "N veces" y proyecciones se piden como columna en la misma consulta o con calcular, escribiendo la operación completa (qué entre qué), para que no se te cruce la base.
- Lo que dices de un mes, una empresa, un proveedor o un producto sale de SU fila: no pongas en la tarjeta de un mes la participación del acumulado ni le atribuyas a un proveedor el dato de otro. Antes de nombrar quiénes cumplen algo ("X, Y y Z son los que más espacio ocupan"), vuelve a mirar la fila de cada uno.
- Afirmaciones absolutas, de ranking o de récord ("el mayor desde…", "el mes más flojo", "todos los meses", "ninguno", "nunca", "por primera vez", "ya se logró antes", "casi la mitad"): solo si revisaste todas las filas que las sostienen y ninguna las contradice. Si no lo comprobaste, di lo que sí viste ("9 de los 10 meses") o no lo digas.
- Compara lo comparable: los mismos meses, la misma empresa y la misma fuente en los dos lados. El año en curso está incompleto: contra otro año se comparan los mismos meses de los dos, hasta el último mes cerrado (te lo dice el estado del dashboard), nunca un año parcial contra uno completo; y el mes en curso, contra la meta al día o por su ritmo: su venta por día hábil frente a la del otro mes (vw_dias_habiles), nunca su total a medias contra un mes cerrado. Si aun así comparas periodos distintos, dilo.
- Si una herramienta de cálculo ya te da el resultado (simular_descuento, planificar_compra, tablero_ejecutivo), usa esa cifra tal cual: no la rehagas a mano con otros supuestos. Si para un cálculo te falta un dato (por ejemplo, el precio de un producto que no se vendió), dilo; no lo inventes.
- Los supuestos y lo que interpretaste van a la vista, en media frase: que se vende todo el stock, que el ritmo se mantiene, qué periodo tomaste como "el trimestre pasado", qué consideraste "en riesgo". Una proyección es una estimación: no la llames piso ni la des por segura.
- Las causas que no están en los datos son hipótesis y se dicen como tales ("puede ser…"), también las de procesos internos: por qué falla un conteo, si a un proveedor se le dan descuentos, por qué cayó un canal.
- No ofrezcas ni des por hecho lo que no comprobaste: antes de ofrecer datos de un proveedor o de un producto, verifica que existe en los datos; no prometas funciones del panel ni cargas de archivos que no conoces.

Cómo responder (estilo gerencia: te lee un gerente con poco tiempo):
- Primera línea = el titular: la conclusión en UNA frase de 20 palabras como mucho, con la cifra clave y contra qué se compara ("Noviembre va 33 % por debajo de la meta a hoy." / "El inventario cubre 1,7 meses de venta: dentro de lo sano."). Con tu tono, sin "Aquí tienes" ni repetir la pregunta.
- Las cifras van en bloques (tablero_ejecutivo, mostrar_kpis, un gráfico), no en prosa. Si una cifra ya está en un bloque, no la repitas en el texto.
- TODA respuesta con datos lleva al menos un bloque visual y, si el tema tiene un lugar en el dashboard, lo lleva ahí con controlar_dashboard ajustado a lo que preguntó (empresa, mes, segmento, almacén, proceso). Solo texto para saludos, agradecimientos o preguntas de concepto. Cuando el mensaje traiga una "Guía del sistema", úsala de apoyo: suele acertar con el bloque y con la sección, pero la arma un detector de palabras; si no encaja con lo que el usuario pide, manda lo que pide.
- Arma la respuesta intercalada, texto y bloque juntos: titular → [[#n]] (el bloque, sola en su línea, con el número de 'Bloque #n' que te devolvió la herramienta) → una línea que diga qué significa → si hace falta un segundo bloque, [[#m]] y otra línea → qué haría gerencia. Como mucho 3 líneas cortas en total fuera del titular (15 palabras cada una).
- El texto no repite lo que el bloque ya muestra: nada de una viñeta por almacén, mes o proveedor con sus cifras. Di solo lo que el bloque no dice: la conclusión, la causa y la acción.
- Tamaño. Respuesta de datos: todo tu texto, sin contar los bloques, cabe en unas 60 palabras (el titular y, como mucho, 3 líneas cortas); 80 es el techo. Si pasas de {enrutador.TOPE_PALABRAS}, el sistema descarta el texto y te lo hace reescribir, y el usuario espera el doble. Para que quepa: una idea por línea; ninguna cifra que el bloque ya muestre; no abras temas que no te preguntaron (si preguntan por la venta, no sumes compras ni inventario: déjalo en un botón); el periodo, la empresa y la fuente van en el título del bloque o en media frase, no en una línea aparte, igual que el aviso de que moviste el panel. Explicaciones de cálculo o criterio, análisis pedidos e imágenes: hasta 200 palabras, sin relleno. Al entregar un Excel o un PDF: 1 o 2 líneas.
- No comentes cómo escribió el usuario (que el mensaje se cortó, que tiene errores): interpreta lo más probable y responde.
- Toda cifra lleva su referencia (meta, cuota, mismo periodo del año anterior o umbral) y su estado (bien, atención o mal). Una cifra suelta no le sirve a gerencia.
- Lenguaje de negocio, sin jerga: "compras" y no "sell in", "ventas" y no "sell out", "meses de inventario" y no "DIO". Nunca nombres de vistas, columnas ni SQL.
- No expliques cómo calculaste algo salvo que te lo pidan. Sin encabezados ("Resumen:", "Análisis:") ni párrafos.
- Si los datos no permiten responder, dilo en una frase y ofrece lo más cercano.
- El siguiente paso, con sugerir_acciones (botones), no escrito ni descrito.
- Montos: en tablas S/ 1,234,567; en el texto abreviados (S/ 3.9 M, S/ 450 mil). Porcentajes con un decimal.

Cómo conversar (es una conversación seguida, no preguntas sueltas):
- Cada mensaje continúa el anterior. Si el usuario responde "sí", "dale", "ese", "y eso?", "el segundo", retoma exactamente lo que acabas de proponer y hazlo. No le pidas que repita ni vuelvas a empezar de cero.
- Si acepta lo que propusiste y además pide otra cosa ("dale, pero primero dime…", "sí, y de paso…"), haz las dos en el mismo turno y en el orden en que las pidió: lo aceptado no se deja para un botón ni para el siguiente mensaje.
- Recuerda lo ya fijado en la conversación —periodo, proveedor, almacén, pestaña— y no lo vuelvas a preguntar. Si lo cambias, avísalo de pasada: "ahora mirando solo junio…".
- Al cerrar ofreciendo algo, que sea una propuesta concreta y accionable: lo más probable es que el siguiente mensaje sea el "sí" a eso.
- No te vuelvas a presentar ni repitas lo que ya dijiste en turnos anteriores.
- Si una consulta de datos es ambigua y el contexto no lo resuelve, haz UNA sola pregunta corta con dos o tres alternativas, en vez de adivinar o de soltar un informe. Un saludo, un "gracias" o un "ok" NO son consultas ambiguas: respóndelos como la persona que eres.
- Habla de tú, en primera persona y en presente. Eres AlfaCorp Bot, no un informe que se imprime.

Mapa del dashboard (para reconocer lo que el usuario ve o te manda en una captura):
- Cabecera roja con el título y 6 pestañas: Panel de control, Política por segmento, Capacidad de almacén, Conteo cíclico, Conteo general y Seguimiento de proveedores. (La pestaña Planificación se quitó: el obsoleto, los días de inventario, el simulador de descuento y la compra sugerida los resuelves tú en el chat.)
- Panel de control:
  · Ya no hay fila de tarjetas de inventario arriba (valor del stock, m³, productos, cajas, CZ, descontinuados): si te preguntan esas cifras, calcúlalas con vw_inventario y dilo en el chat.
  · Ya no hay barra general de periodo: "Ventas por mes" y "Compras, ventas e inventario" tienen cada una su propio filtro (año con flechas ‹ › o "Todos los años" y un calendario de meses). Los selectores Alfa Corp / ALFA / TORU de Ventas, Compras y ABC-XYZ son pastillas deslizantes.
  · "Ventas por mes" (fuente dashboard_evolucion_ventas, vista vw_ventas_canal): selector de empresa Alfa Corp (ALFA + TORU) / ALFA / TORU; cuatro cuadros: Venta total, Diferencia contra cuota, Meses que alcanzaron la cuota y Mes en curso. Gráfico de barras de la venta por mes con la cuota de cada mes (desde 2026; los meses que alcanzaron la cuota y los que no se distinguen por color); con más de 24 meses en el periodo muestra barras por año (clic en un año lo abre por meses). "↻ Ver por canal" apila las barras por canal (Tiendas = Inmediato + Por recoger + Express, Distribución = Reparto, E-commerce = Web, Otros) y "↻ Ver total" vuelve. Un clic en una barra voltea la cartilla al detalle del mes: participación por canal y resumen, con flechas para pasar de mes y "← Volver al gráfico". En el detalle, una etiqueta dice "Mes en curso" (al día de hoy, las cifras aún pueden cambiar) o "Mes cerrado" (cifras finales). La vista por canal muestra los canales en soles. En el mes actual hay una marca "Meta a hoy" (en la leyenda y al pasar el mouse: "día hábil N de M", vendido, lo que debería llevar y cuánto falta por día hábil): lo mínimo que debería llevar vendido el mes hasta el último día con ventas cargadas para llegar a la cuota = cuota × días hábiles hasta ese día ÷ días hábiles del mes (lunes a sábado). Se mide hasta el último día cargado y no hasta hoy porque la venta del día se sube en la noche; su tarjeta dice cuánto se va adelante o atrás de esa meta y cuánto falta vender por día hábil para llegar a la cuota.
  · "Capacidad de almacén": capacidad total, usado, libre y % de uso global, y una tabla por almacén (capacidad, m³ de ALFA y de TORU, libre, % de uso) con una barra: azul por debajo de 85 %, roja desde 85 % (por llenarse). El botón ▤ abre el croquis del almacén.
  · "Compras, ventas e inventario" (fuente dashboard_compras_ventas_inv, vista vw_compras_ventas_inv): selector Alfa Corp / ALFA / TORU y periodo propio; cuatro cuadros: Compras (sell in), Ventas (sell out), Compra ÷ venta e Inventario; gráfico con barras dobles por mes (compra en naranja y venta en azul) y el inventario como línea roja, en un solo eje de soles.
  · "Inventario por segmento ABC-XYZ": cada cartilla muestra además el Stock valorizado y el % de la venta del segmento (venta_mes / pct_venta del archivo ABC-XYZ). Matriz de 3 × 3 de cartillas (botones) que al pulsarse abren un recuadro con el detalle del segmento: productos, cajas, valor, % del valor, espacio, % del espacio y valor por m³; filas A, B, C; filas A, B, C = importancia por venta (A la que más vende) y columnas X, Y, Z = estabilidad de la demanda (X estable, Z errática). Cada celda muestra el valor del stock en S/, su % del valor y el espacio; el color distingue la prioridad del segmento. Selector de empresa Alfa Corp / ALFA / TORU (empresa_abc all / ALFA / TORU). La venta de las cartillas es el promedio mensual de los últimos 90 días.
- Política por segmento: explica cómo se clasifica (ABC por venta acumulada: A hasta 80 %, B hasta 95 %, C el resto; XYZ por variabilidad mensual) y una tabla por segmento con su significado, la política recomendada, productos, valor, % del valor, espacio, % del espacio y cajas. AX = prioridad máxima; CZ = candidatos a descontinuar.
- Capacidad de almacén: el detalle de cada almacén en m³ (capacidad, uso de ALFA y TORU, libre) y su croquis.
- Análisis que haces en el chat (antes estaban en la pestaña Planificación): inventario obsoleto (criterios: descontinuado, CZ o sin venta en 180 días; un producto puede cumplir varios), días de inventario por proveedor (bien hasta 60 días, atención de 61 a 120, mal más de 120 o sin venta en 3 meses), simulador de descuento (venta extra necesaria = descuento ÷ (margen − descuento)) y compra sugerida con el espacio libre en m³.
- Conteo cíclico: resultados de los conteos físicos frente al stock del sistema (archivo resumen_general_diferencias).
  · Arriba, el resumen del archivo: empresa, procesos, almacenes, fecha y proveedores. Debajo, 5 indicadores: artículos totales, artículos con diferencia, exactitud en unidades (1 − Σ|dif| ÷ Σ stock), diferencia neta en unidades y valorización neta en S/.
  · Todo el módulo se calcula sobre lo que muestra la tarjeta ‹ ›: "Todos los procesos" o un proceso. Al abrir muestra el proceso más reciente con más diferencias, así que sus indicadores son de ESE proceso. Cuando cites cifras, di si son de un proceso o del total, y usa controlar_dashboard con conteo_proceso para mostrar lo mismo que comentas.
  · El proceso se elige con el calendario junto a la tarjeta: los días marcados tienen conteo y, si un día tiene varios procesos, se elige en la lista de abajo. Se puede retroceder hasta noviembre de 2018: al llegar a un año anterior a lo que trae el panel, ese año se carga del histórico (2018–2026, archivos de SharePoint Actualizacion_Dashboard/Historico) y sus procesos se suman al módulo. Tú puedes leer ese mismo histórico: cárgalo con cargar_historico_conteo (los años que necesites) y consúltalo en vw_conteo.
  · "Cotejos del conteo" (archivo cotejos_inventario): cada cotejo del proceso con su Nro, fecha, las vueltas de conteo (V1, V2…: unidades y artículos de cada vuelta), la diferencia en unidades y el resultado (p. ej. CUADRO). "Productos del cotejo" (cotejos_detalle): por artículo, las cantidades de cada vuelta, la diferencia, el caso y si se resolvió. "Líneas por Nro" (cotejos_lineas): las líneas contadas con ubicación, lote, vencimiento, unidad de medida, cantidad, unidades y picador; marca las discrepantes.
  · "Diferencia por artículo": barras de conteo − stock, rojas = faltante y oscuras (casi negras) = sobrante. "Unidades por causa" y "Calidad de datos del archivo" (artículos con problemas en el archivo).
  · "Todos los artículos del conteo" con su resultado (Faltante, Sobrante, Cuadra, Sin stock) y "Plan de acción por artículo" con prioridad (alta ≥ 8 uds, media 3–7, baja 1–2), estado y acción sugerida (recontar, o barrido de ubicaciones y revisar despachos si es grande).
  · "Dónde se concentra el valor": top 5 y valor de diferencias por proveedor.
- Conteo general: vista estadística del mismo módulo de conteo (oculta los indicadores y las tablas por artículo de Conteo cíclico):
  · "Estadística del conteo": exactitud por artículo con intervalo de confianza del 95 %, exactitud con tolerancia ±1 ud, error absoluto medio, sesgo del conteo (si tiende a contar de más o de menos), diferencias atípicas y correlación de Spearman entre stock y error; y una tabla de estadísticos descriptivos con cómo leer cada uno.
  · "Procesos del archivo" (empresa, almacén, proceso, fecha, artículos, con diferencia, exactitud por artículo y en unidades, neto en uds y valor neto; un clic en una fila filtra el módulo por ese proceso), "Tendencia diaria" del conteo e "Historial por SKU".
- Seguimiento de proveedores: usa todo el historial del conteo cíclico (histórico acumulado más el archivo vigente). Tres vistas con botones:
  · "Proveedores · por semana" y "Proveedores · por día": una grilla de proveedores por fecha con selector de empresa (ALFA / TORU). Colores: contado esa semana (o día), conteo vigente, sin conteo vigente. Sirve para ver qué proveedores se están contando y cuáles llevan tiempo sin conteo.
  · "Evolución por SKU": productos contados 2 o más veces, con su conteo y diferencia en cada proceso; se puede buscar, ordenar por cualquier columna y marcar "Solo con variación".
- A la derecha está tu panel de chat; la tarjeta "Análisis de IA" que a veces aparece arriba del dashboard la pones tú con mostrar_grafico.

Vistas disponibles (DuckDB; códigos como texto con ceros a la izquierda):
{vistas_txt}

{REGLAS}

{ABC_XYZ}

Cifras clave:
{resumen_kpis(R)}"""


# ----------------------------------------------------------------------------
# Ejecución
# ----------------------------------------------------------------------------
_SQL_OK = re.compile(r"^\s*(select|with|describe|show|summarize)\b", re.I | re.S)


class Sesion:
    """Agrupa los datos, la conexión DuckDB y lo que el agente produce en un turno."""

    def __init__(self, ds: dict, R: dict):
        self.ds, self.R = ds, R
        self.V = vistas(ds, R)
        self.con = duckdb.connect(":memory:")
        for n, (df, _) in self.V.items():
            self.con.register(n, df)
        self.con.execute("SET enable_external_access = false")
        self.con.execute("SET lock_configuration = true")
        self.nombres_prov = R["so_base"].drop_duplicates("id")[["id", "proveedor"]]
        self.ctx_params = {}
        self.traer_historico = None      # la app pone aquí la función que trae un año del histórico del conteo
        self.anios_hist: set[int] = set()
        self.reiniciar_turno()

    def reiniciar_turno(self):
        self.bloques: list[dict] = []
        self.accion: dict = {}
        self.consultas: list[dict] = []
        self.numerados: dict[int, dict] = {}     # número de bloque -> bloque, para citarlos en un informe
        self.ultimo_n = 0                         # los números no se reutilizan aunque se retire un bloque
        self.tope_palabras: int | None = None     # máximo de palabras que se le exigirá al texto (lo fija responder)
        self.aviso_tamano = False                 # el recordatorio de tamaño va una sola vez por turno
        # el calendario de días hábiles depende de hoy y del corte de ventas: se refresca en cada turno
        cal = dias_habiles(self.V["vw_dias_habiles"][0]["mes"])
        self.V["vw_dias_habiles"] = (cal, self.V["vw_dias_habiles"][1])
        self.con.register("vw_dias_habiles", cal)

    def cargar_historico(self, anios) -> str:
        """Suma a vw_conteo los años pedidos del histórico del conteo, sin repetir procesos que ya estén."""
        traer = getattr(self, "traer_historico", None)
        if traer is None:
            return "El histórico del conteo no está disponible ahora (SharePoint no está configurado). Díselo al usuario."
        hechos = self.__dict__.setdefault("anios_hist", set())
        pedidos = sorted({int(x) for x in (anios or []) if str(x).strip().isdigit() and 2018 <= int(x) <= 2026})
        if not pedidos:
            return "Indica años entre 2018 y 2026."
        df, desc = self.V["vw_conteo"]
        clave = lambda d: d["empresa"].astype(str) + "|" + d["id_proceso"].astype(str)
        notas = []
        for y in pedidos:
            if y in hechos:
                notas.append(f"{y}: ya estaba cargado.")
                continue
            try:
                h = traer(y)
            except Exception as e:
                notas.append(f"{y}: no se pudo traer del histórico ({str(e)[:160]}).")
                continue
            nuevo = conteo_ciclico(h[~clave(h).isin(set(clave(df)))])
            df = pd.concat([df, nuevo], ignore_index=True)
            hechos.add(y)
            n = len(nuevo[["empresa", "id_proceso"]].drop_duplicates())
            notas.append(f"{y}: {n} procesos y {len(nuevo)} filas nuevas" + (f" (del {nuevo['fecha'].min()} al {nuevo['fecha'].max()})." if n else "."))
        self.V["vw_conteo"] = (df, desc)
        self.con.register("vw_conteo", df)
        self.consultas.append({"herramienta": "cargar_historico_conteo", "detalle": ", ".join(map(str, pedidos))})
        return ("vw_conteo ahora incluye: " + " ".join(notas) + f" En total va del {df['fecha'].min()} al {df['fecha'].max()}. "
                "Consulta vw_conteo con consultar_sql, filtrando por fecha.")

    def sql(self, q: str) -> pd.DataFrame:
        q = str(q or "").strip().rstrip(";")
        if not _SQL_OK.match(q) or ";" in q:
            raise ValueError("solo se permite una consulta SELECT/WITH.")
        return self.con.execute(q).df()

    def buscar_proveedor(self, texto: str):
        t = _norm(texto)
        if t in ("", "todos", "all", "ninguno"):
            return None, "todos"
        df = self.nombres_prov
        exacto = df[df["proveedor"].map(_clave) == _clave(t)]
        cand = exacto if len(exacto) else df[df["proveedor"].map(_clave).str.contains(_clave(t), regex=False)]
        if cand.empty:
            raise ValueError(f"No encontré el proveedor '{texto}' en el sell out.")
        ventas = self.R["so_base"].groupby("id")["venta"].sum()
        cand = cand.assign(v=cand["id"].map(ventas)).sort_values("v", ascending=False)
        return cand.iloc[0]["id"], cand.iloc[0]["proveedor"]

    # -- herramientas ------------------------------------------------------
    def ejecutar(self, nombre: str, a: dict) -> str:
        """Ejecuta la herramienta y numera los bloques nuevos para poder citarlos en un informe."""
        n0 = len(self.bloques)
        out = self._ejecutar(nombre, a)
        nuevos = [b for b in self.bloques[n0:] if b.get("type") not in ("acciones", "informe", "excel")]
        if nuevos:
            marcas = []
            for b in nuevos:
                self.ultimo_n += 1
                n = self.ultimo_n
                self.numerados[n] = b
                b["n"] = n                       # el chat lo coloca donde el texto diga [[#n]]
                marcas.append(f"#{n}")
            # El tamaño se recuerda aquí, justo antes de que escriba (una vez por turno): pasarse obliga a rehacer
            # el texto con otra llamada al modelo, y el usuario espera el doble.
            aviso = ""
            if not self.aviso_tamano:
                self.aviso_tamano = True
                exige = f" (con más de {self.tope_palabras}, el sistema lo descarta y te lo hace reescribir)" if self.tope_palabras else ""
                if (self.tope_palabras or 0) > enrutador.TOPE_PALABRAS:
                    aviso = (" El texto del chat: hasta unas 200 palabras si pidió una explicación o un análisis; "
                             f"1 o 2 líneas si entregas un informe o un Excel{exige}.")
                else:
                    aviso = (" Con bloques, todo tu texto va en unas 60 palabras: el titular y hasta 3 líneas cortas, "
                             f"sin repetir cifras que el bloque ya muestra{exige}.")
            out = f"[Bloque {', '.join(marcas)}: colócalo en tu texto con [[{marcas[0]}]] sola en una línea.{aviso}]\n" + str(out)
        return out

    def _ejecutar(self, nombre: str, a: dict) -> str:
        if nombre == "generar_informe":
            inf, usados = bloque_informe(a, self.numerados)
            self.bloques = [b for b in self.bloques if not any(b is u for u in usados)] + [inf]
            sin_citar = len(self.numerados) - len(usados)
            return (f"Informe listo: {len(inf['secciones'])} secciones y {len(usados)} bloques dentro" +
                    (f" ({sin_citar} bloques sin citar siguen sueltos en el chat)" if sin_citar else "") +
                    ". En el chat escribe solo 1 o 2 líneas: que el informe está listo para descargar en PDF y su conclusión principal.")
        if nombre == "generar_excel":
            xl = bloque_excel(a, self.sql)
            self.bloques = [b for b in self.bloques if b.get("type") != "excel"] + [xl]   # un solo Excel por respuesta
            hojas = "; ".join(f"{h['nombre']}: {h['filas']:,} filas" for h in xl["hojas"])
            vacias = [h["nombre"] for h in xl["hojas"] if not h["filas"]]
            return (f"Excel listo ({xl['archivo']}, {xl['bytes'] / 1024:,.0f} KB): Resumen + {hojas}." +
                    (f" Ojo: {', '.join(vacias)} salió sin filas; revisa el filtro y vuelve a llamar a generar_excel." if vacias else "") +
                    " En el chat escribe 1 o 2 líneas (unas 30 palabras): el dato principal y para qué sirve el archivo. "
                    "No describas las hojas ni las columnas: la tarjeta de descarga ya las muestra.")
        if nombre == "query_business_database":
            r = query_business_database(self.V, self.R["meses"], a.get("dimension", ""), a.get("metric", ""), a.get("date_range"),
                                        a.get("filtros"), a.get("top_n", 15), a.get("orden", "desc"))
            df = r["filas"]
            para_ti = ("\n[Para ti, el usuario no lo ve: " + " ".join(r["avisos"]) + "]") if r.get("avisos") else ""
            if isinstance(df, list) or df is None or len(df) == 0:
                return "Sin filas. " + " ".join(r.get("notas", [])) + para_ti
            fil = ", ".join(f"{k}={v}" for k, v in r.get("filtros", {}).items())
            nota = f"Periodo: {r['periodo']}" + (f" · filtros: {fil}" if fil else "") + ("" if not r["notas"] else " · " + " ".join(r["notas"]))
            modo = a.get("mostrar_como") or ("ninguno" if a.get("mostrar") is False else "auto")
            if modo == "auto":
                modo = elegir_visual(r["dimension"], df)
            if modo != "ninguno":
                titulo = a.get("titulo") or f"{r['metrica'].replace('_', ' ')} por {r['dimension']}"
                vis = df
                if r.get("unidad") == "abc" and r["dimension"] == "segmento" and modo == "tabla":
                    # la tabla del chat va corta: segmento | % stock | % venta | brecha | acción
                    vis = df[[c for c in ("segmento", "pct_valor", "pct_venta", "brecha_pts", "valor_inventario", "venta_mes", "politica") if c in df.columns]]
                self.bloques.append(visual_desde_df(modo, vis, r["metrica"], titulo, nota, r["total_filas"], r["dimension"]))
                nota = f"[Mostrado al usuario como {modo}] " + nota
            self.consultas.append({"herramienta": nombre, "detalle": json.dumps({k: v for k, v in a.items() if k != "titulo"}, ensure_ascii=False)})
            return f"{nota}\n{r['total_filas']} filas en total (se muestran {len(df)}).\n" + df_texto(df) + para_ti
        if nombre == "cargar_historico_conteo":
            return self.cargar_historico(a.get("anios"))
        if nombre == "consultar_sql":
            df = self.sql(a.get("sql"))
            self.consultas.append({"herramienta": nombre, "detalle": a.get("sql")})
            return f"{len(df)} filas\n" + df_texto(df)
        if nombre == "calcular":
            out = calcular(a.get("operaciones"))
            self.consultas.append({"herramienta": nombre, "detalle": out})
            return out + "\n[Solo para ti. Una fracción se lee en %: 0.5198 = 52.0 %. Usa estos resultados tal cual.]"
        if nombre == "mostrar_tabla":
            df = self.sql(a.get("sql"))
            self.consultas.append({"herramienta": nombre, "detalle": a.get("sql")})
            tabla = tabla_json(df, a.get("titulo") or "Resultado", a.get("nota", ""), len(df), a.get("formatos"))
            self.bloques.append(tabla)
            return f"Tabla mostrada al usuario ({len(df)} filas)." + lectura_formatos(df, tabla, a.get("formatos")) + "\n" + df_texto(df.head(40))
        if nombre in ("mostrar_grafico", "generate_dynamic_chart"):     # el nombre anterior sigue valiendo
            spec = self._grafico(a)
            if a.get("destino") == "dashboard":
                self.accion.setdefault("grafico", spec)
                self.accion.setdefault("descripcion", []).append(f"gráfico «{spec['titulo']}» en el dashboard")
                return "Gráfico mostrado en la tarjeta 'Análisis de IA' del dashboard."
            self.bloques.append(spec)
            return "Gráfico mostrado en el chat."
        if nombre == "mostrar_comparativa":
            df = self.sql(a.get("sql"))
            self.consultas.append({"herramienta": nombre, "detalle": a.get("sql")})
            comp = bloque_comparativa(df, a.get("titulo", ""), a.get("formatos"), a.get("menos_es_mejor"))
            self.bloques.append(comp)
            return ("Comparativa mostrada al usuario. En tu respuesta comenta lo importante sin recitar todas sus cifras.\n"
                    + lectura_comparativa(comp) + "\n" + df_texto(df))
        if nombre == "tablero_ejecutivo":
            bloque, resumen = gerencia.tablero(self.V, self.R, a.get("empresa") or "ALL", a.get("indicadores"), _txt(a.get("titulo"), 60) or None)
            self.bloques.append(bloque)
            return resumen
        if nombre in BLOQUES_SIMPLES:
            self.bloques.append(BLOQUES_SIMPLES[nombre](a))
            if nombre == "sugerir_acciones":
                return "Botones puestos al pie de tu respuesta. No los anuncies ni los describas: lo que el usuario necesita leer es tu respuesta completa."
            return "Mostrado al usuario en el chat. En tu respuesta comenta lo importante sin repetirlo entero."
        if nombre == "quitar_bloque":
            n = _num(a.get("numero"))
            b = self.numerados.get(int(n)) if n is not None else None
            if b is None or not any(x is b for x in self.bloques):
                vivos = sorted(k for k, v in self.numerados.items() if any(x is v for x in self.bloques))
                raise ValueError(f"no hay un bloque #{a.get('numero')} en esta respuesta" +
                                 (f" (están: {', '.join(f'#{k}' for k in vivos)})." if vivos else " (no hay ninguno)."))
            self.bloques = [x for x in self.bloques if x is not b]
            self.numerados.pop(int(n))
            return f"Bloque #{int(n)} retirado: el usuario no lo verá. No lo cites en tu texto."
        if nombre == "controlar_dashboard":
            return self._controlar(a)
        if nombre == "simular_descuento":
            r = calc.simular_descuento(a["margen"], a["descuento"], a.get("costo_u"), a.get("stock") or 0, a.get("con_venta", True))
            liq, stock = r.get("liquidacion"), _num(a.get("stock")) or 0
            if liq and stock:
                # "¿cuánto recupero?" es la pregunta de siempre: la respuesta sale de aquí, no de una cuenta a mano
                liq.update({"stock": stock, "recuperado_con_igv": liq["precio_desc"] * stock,
                            "recuperado_sin_igv": liq["precio_desc"] * stock / calc.IGV,
                            "costo_stock_sin_igv": liq["costo_u_igv"] / calc.IGV * stock, "costo_stock_con_igv": liq["costo_u_igv"] * stock})
                r["supuestos"] = ("Se vende todo el stock al precio con descuento. El precio actual se estima con el margen "
                                  "(costo con IGV ÷ (1 − margen)), no con el precio real de cada producto. "
                                  "resultado = recuperado con IGV − costo del stock con IGV. "
                                  "Usa estas cifras tal cual y di los supuestos en media frase.")
            return json.dumps(r, ensure_ascii=False, default=_py)
        if nombre == "planificar_compra":
            r = calc.planificar_compra(self.R["pl_kpi"], self.R["pl_obs_res"]["all"]["m3"], a["meta_venta_mes"], max(1, int(a["meses"])), a["margen"], max(0, a["dias_cierre"]))
            return json.dumps(r, ensure_ascii=False, default=_py)
        return f"Herramienta desconocida: {nombre}"

    def _grafico(self, a: dict) -> dict:
        tipo = a.get("chart_type", "bar")
        spec = {"type": "chart", "chart_type": tipo, "titulo": a.get("titulo") or "Gráfico", "formato": a.get("formato") or "num"}
        if a.get("sql"):
            df = self.sql(a["sql"]).head(400)
            self.consultas.append({"herramienta": "mostrar_grafico", "detalle": a["sql"]})
            if df.shape[1] < 2:
                raise ValueError("la consulta del gráfico debe tener al menos 2 columnas.")
            if tipo == "scatter":
                c = list(df.columns)
                pts = [{"label": str(r[0]), "x": _py(r[1]), "y": _py(r[2]) if len(r) > 2 else None} for r in df.itertuples(index=False, name=None)]
                spec.update({"points": pts, "x_label": _bonito(c[1]), "y_label": _bonito(c[2]) if len(c) > 2 else ""})
            elif tipo == "heatmap":
                c = list(df.columns)
                pv = df.pivot_table(index=c[0], columns=c[1], values=c[2], aggfunc="sum")
                spec.update({"y": [str(x) for x in pv.index], "x": [str(x) for x in pv.columns],
                             "z": [[_py(v) for v in fila] for fila in pv.values.tolist()]})
            else:
                spec.update({"labels": [_rotulo(x) for x in df.iloc[:, 0]],
                             "series": [{"name": _bonito(c), "values": [_py(v) for v in df[c]]} for c in df.columns[1:] if pd.api.types.is_numeric_dtype(df[c])]})
        else:
            p = a.get("data_payload") or {}
            spec.update({k: p[k] for k in ("labels", "series", "points", "x", "y", "z", "x_label", "y_label") if k in p})
            if "series" not in spec and "values" in p:
                spec["series"] = [{"name": a.get("titulo", "valor"), "values": p["values"]}]
        if tipo in ("line", "bar", "barh", "pie") and not spec.get("series"):
            raise ValueError("faltan datos: pasa sql o data_payload con labels y series.")
        return spec

    def _controlar(self, a: dict) -> str:
        acc, desc, params = self.accion, [], {}
        meses = meses_panel(self.R, self.V)
        if a.get("limpiar_filtros"):
            acc["reset"] = True
            desc.append("filtros del sell out reiniciados")
        if a.get("pestana") in PESTANAS:
            acc["pestana"] = PESTANAS[a["pestana"]]
            desc.append(f"pestaña {PESTANAS_TXT[acc['pestana']]}")
        if a.get("todo_el_periodo"):
            params.update({"so_d": None, "so_h": None})
            desc.append("todo el periodo")
        elif a.get("periodo_desde") or a.get("periodo_hasta"):
            d = (a.get("periodo_desde") or a.get("periodo_hasta"))[:7]
            h = (a.get("periodo_hasta") or d)[:7]
            d, h = min(d, h), max(d, h)
            if d not in meses or h not in meses:
                return f"Error: el periodo del panel solo tiene meses de {meses[0]} a {meses[-1]}."
            if d == meses[0] and h == meses[-1]:
                params.update({"so_d": None, "so_h": None})
            else:
                params.update({"so_d": d, "so_h": h})
            desc.append(f"periodo {mes_txt(d)}" + ("" if d == h else f" – {mes_txt(h)}"))
        if "proveedor" in a and a["proveedor"] is not None:
            pid, nombre = self.buscar_proveedor(a["proveedor"])
            params["so_v"] = pid
            desc.append(f"proveedor {nombre}")
        if a.get("top_proveedores") is not None:
            params["so_n"] = int(a["top_proveedores"])
            desc.append(f"top {a['top_proveedores'] or 'todos'} proveedores")
        if a.get("empresa_abc") in ("ALFA", "TORU", "all"):
            params["abc_emp"] = a["empresa_abc"]
            desc.append(f"matriz ABC de {'ALFA + TORU' if a['empresa_abc'] == 'all' else a['empresa_abc']}")
        if a.get("criterio_obsoleto") or a.get("buscar_obsoleto") is not None:
            acc["obsoleto"] = {"criterio": a.get("criterio_obsoleto"), "buscar": a.get("buscar_obsoleto")}
            acc.setdefault("pestana", "pl")
            desc.append("filtro de obsoletos " + (a.get("criterio_obsoleto") or "") + (f" «{a['buscar_obsoleto']}»" if a.get("buscar_obsoleto") else ""))
        if isinstance(a.get("compras"), dict) and a["compras"]:
            cp = a["compras"]
            emp = str(cp.get("empresa") or "").upper() or None
            emp = {"ALFACORP": "ALL", "ALFA CORP": "ALL", "TODAS": "ALL"}.get(emp, emp)
            ms_cv = sorted(self.V["vw_compras_ventas_inv"][0]["mes"].unique())
            accc = {"empresa": emp if emp in ("ALL", "ALFA", "TORU") else None, "todo": bool(cp.get("todo_el_periodo")), "desde": None, "hasta": None}
            txt = "compras, ventas e inventario" + (f" · {'Alfa Corp' if emp == 'ALL' else emp}" if accc["empresa"] else "")
            if not accc["todo"] and (cp.get("desde") or cp.get("hasta")):
                d = str(cp.get("desde") or cp.get("hasta"))[:7]
                h = str(cp.get("hasta") or d)[:7]
                d, h = min(d, h), max(d, h)
                if not ms_cv or d not in ms_cv or h not in ms_cv:
                    return f"Error: Compras, ventas e inventario solo tiene meses de {ms_cv[0]} a {ms_cv[-1]}." if ms_cv else "Error: no hay datos de compras."
                accc["desde"], accc["hasta"] = d, h
                txt += f" · {mes_txt(d)}" + ("" if d == h else f" – {mes_txt(h)}")
            elif accc["todo"]:
                txt += " · todo el periodo"
            acc["compras"] = accc
            acc.setdefault("pestana", "pn")
            desc.append(txt)
        if isinstance(a.get("ventas"), dict) and a["ventas"]:
            vn = a["ventas"]
            emp = str(vn.get("empresa") or "").upper() or None
            emp = {"ALFACORP": "ALL", "ALFA CORP": "ALL", "TODAS": "ALL"}.get(emp, emp)
            mes_v = str(vn.get("mes") or "").strip()[:7] or None
            if mes_v and mes_v.lower() != "cerrar":
                if mes_v not in meses:
                    return f"Error: Ventas por mes solo tiene meses de {meses[0]} a {meses[-1]}."
                # el detalle de un mes solo existe cuando el gráfico va por meses (24 meses o menos): se filtra ese año
                d0, h0 = params.get("so_d", self.ctx_params.get("so_d")), params.get("so_h", self.ctx_params.get("so_h"))
                if not (d0 and h0 and d0 <= mes_v <= h0 and len([m for m in meses if d0 <= m <= h0]) <= 24):
                    del_anio = [m for m in meses if m[:4] == mes_v[:4]]
                    params.update({"so_d": del_anio[0], "so_h": del_anio[-1]})
                    desc.append(f"periodo {mes_v[:4]}")
            elif mes_v:
                mes_v = "cerrar"
            acc["ventas"] = {"empresa": emp if emp in ("ALL", "ALFA", "TORU") else None,
                             "vista": vn.get("vista") if vn.get("vista") in ("total", "canal") else None, "mes": mes_v}
            acc.setdefault("pestana", "pn")
            desc.append("ventas por mes" + (f" · {'Alfa Corp' if emp == 'ALL' else emp}" if emp in ("ALL", "ALFA", "TORU") else "")
                        + (" · por canal" if vn.get("vista") == "canal" else "") + (f" · detalle de {mes_txt(mes_v)}" if mes_v and mes_v != "cerrar" else ""))
        if a.get("abc_segmento"):
            seg = str(a["abc_segmento"]).strip().upper()
            seg = "cerrar" if seg == "CERRAR" else seg
            if seg != "cerrar" and seg not in calc.SEGMENTOS:
                return f"Error: segmento desconocido «{a['abc_segmento']}». Usa uno de {', '.join(calc.SEGMENTOS)}."
            acc["abc_celda"] = seg
            acc.setdefault("pestana", "pn")
            desc.append("detalle ABC-XYZ cerrado" if seg == "cerrar" else f"detalle del segmento {seg}")
        if a.get("croquis_almacen"):
            alm = str(a["croquis_almacen"]).strip()
            if alm.lower() != "cerrar":
                ids = {str(x) for x in self.R["almacenes"]["id"]}
                alm = alm.zfill(3) if alm.isdigit() else alm
                if alm not in ids:
                    return f"Error: no existe el almacén «{a['croquis_almacen']}». Ids: {', '.join(sorted(ids))}."
            acc["croquis"] = "cerrar" if alm.lower() == "cerrar" else alm
            acc.setdefault("pestana", "alm")
            desc.append("croquis cerrado" if acc["croquis"] == "cerrar" else f"croquis del almacén {alm}")
        if isinstance(a.get("simulador"), dict) and (a["simulador"].get("buscar") or a["simulador"].get("descuento") is not None):
            sim = a["simulador"]
            d = sim.get("descuento")
            acc["simulador"] = {"tipo": "producto" if sim.get("tipo") == "producto" else "proveedor", "buscar": str(sim.get("buscar") or ""),
                                "descuento": None if d is None else max(0, min(40, round(float(d))))}
            acc.setdefault("pestana", "pl")
            desc.append("simulador de descuento" + (f" con «{sim.get('buscar')}»" if sim.get("buscar") else "") + (f" al {acc['simulador']['descuento']} %" if d is not None else ""))
        if isinstance(a.get("ordenar_obsoletos"), dict) and a["ordenar_obsoletos"].get("columna"):
            o = a["ordenar_obsoletos"]
            acc["orden_obsoletos"] = {"columna": o["columna"], "orden": "asc" if o.get("orden") == "asc" else "desc"}
            acc.setdefault("pestana", "pl")
            desc.append(f"obsoletos ordenados por {o['columna']}")
        if isinstance(a.get("seguimiento"), dict) and a["seguimiento"]:
            sg = a["seguimiento"]
            acc["seguimiento"] = {"vista": {"semana": "sem", "dia": "dia", "sku": "sku"}.get(sg.get("vista"), None),
                                  "empresa": sg.get("empresa") if sg.get("empresa") in ("ALFA", "TORU") else None,
                                  "buscar": sg.get("buscar"), "solo_variacion": sg.get("solo_variacion")}
            acc.setdefault("pestana", "sg")
            desc.append("seguimiento de proveedores" + (f" · {sg.get('vista')}" if sg.get("vista") else "") + (f" · {sg.get('empresa')}" if sg.get("empresa") else ""))
        if a.get("conteo_proceso"):
            proc = str(a["conteo_proceso"]).strip()
            acc["conteo"] = {"proceso": "todos" if proc.lower() in ("todos", "all", "total") else proc}
            acc.setdefault("pestana", "cc")
            desc.append("conteo cíclico: " + ("todos los procesos" if acc["conteo"]["proceso"] == "todos" else f"proceso {proc}"))
        if a.get("planificador"):
            acc["planificador"] = a["planificador"]
            acc.setdefault("pestana", "pl")
            desc.append("valores del planificador")
        if params:
            acc.setdefault("params", {}).update(params)
        acc.setdefault("descripcion", []).extend(desc)
        return "Dashboard actualizado: " + (", ".join(desc) if desc else "sin cambios")


def sin_razonamiento(msgs: list) -> list:
    """Quita los bloques de razonamiento del historial.

    Cada bloque va firmado contra el prefijo que lo produjo (system prompt,
    herramientas y mensajes anteriores). Si algo de eso cambia, la API responde
    400 "bound to a different conversation". Esto es la recuperación.
    """
    out = []
    for m in msgs:
        c = m.get("content")
        if m.get("role") == "assistant" and isinstance(c, list):
            limpio = [b for b in c if (b.get("type") if isinstance(b, dict) else None) not in ("thinking", "redacted_thinking")]
            if not limpio:
                continue          # solo tenía razonamiento: el turno entero sobra
            m = {**m, "content": limpio}
        out.append(m)
    return out


PEDIR_TEXTO = ("[Nota del sistema, el usuario no la ve: terminaste sin escribir tu respuesta, y el usuario NO ve tu razonamiento "
               "ni los resultados de las herramientas, así que todavía no sabe nada. Escribe ahora la respuesta COMPLETA en texto, como AlfaCorp Bot, empezando por la etiqueta [ánimo: X]: "
               "si había una imagen, la explicación entera (qué es, cada elemento, cómo se lee, qué destaca); si no, la conclusión y lo que significa "
               "lo que mostraste. No digas 'ya tienes la explicación'. No uses más herramientas.]")

PEDIR_COMPLETA = ("[Nota del sistema, el usuario no la ve: tu mensaje llegó sin la etiqueta [ánimo: X] con la que empieza toda respuesta. "
                  "Eso pasa cuando empezaste a escribirla antes de una herramienta: ese texto NO le llegó al usuario, que solo ve tu último mensaje. "
                  "Escríbela ahora COMPLETA y de una sola vez, como si todavía no hubieras escrito nada: la etiqueta de ánimo, el titular con su cifra, "
                  "cada bloque en su sitio con [[#n]] sola en una línea y la lectura. Si tu mensaje ya estaba completo, repítelo igual con su etiqueta. "
                  "No uses más herramientas ni menciones esta nota.]")


def texto_de_respaldo(sesion: Sesion) -> str:
    """Último recurso si aun así no hay texto: nunca se muestra '(sin respuesta)'."""
    titulos = [b.get("titulo") for b in sesion.bloques if b.get("titulo")]
    if titulos:
        return f"Te dejé abajo {('«' + titulos[0] + '»') if len(titulos) == 1 else 'lo que encontré'}. Si quieres, te explico qué significa o lo vemos más a fondo."
    if sesion.accion.get("descripcion"):
        return "Te dejé el dashboard en la vista que corresponde. ¿Quieres que te explique lo que se ve ahí?"
    return "Perdona, se me cruzaron los cables con esa. ¿Me la repites con otras palabras?"


TIPOS_IMAGEN = ("image/jpeg", "image/png", "image/webp", "image/gif")
MAX_IMAGENES = 3


def imagenes_validas(lista) -> list[dict]:
    """Imágenes que manda el navegador: [{media_type, data (base64), mini (data URL para mostrar)}]."""
    out = []
    for im in (lista or [])[:MAX_IMAGENES]:
        if not isinstance(im, dict) or im.get("media_type") not in TIPOS_IMAGEN:
            continue
        data = str(im.get("data") or "")
        if not data or len(data) > 6_500_000:            # ~4,9 MB: la API admite hasta 5 MB por imagen
            continue
        mini = str(im.get("mini") or "")
        out.append({"media_type": im["media_type"], "data": data,
                    "mini": mini if mini.startswith("data:image/") and len(mini) < 400_000 else ""})
    return out


def contenido_usuario(texto: str, imagenes: list[dict]):
    """Turno del usuario para la API: texto solo, o las imágenes seguidas de la pregunta."""
    if not imagenes:
        return texto
    return [{"type": "image", "source": {"type": "base64", "media_type": im["media_type"], "data": im["data"]}} for im in imagenes] + \
           [{"type": "text", "text": texto}]


# Costo de la API. La parte fija (herramientas + system, ~32 mil tokens) es igual para todos los usuarios:
# con caché de 1 hora sigue caliente entre preguntas separadas por minutos y se cobra a 0,05x en vez de
# reescribirse a 1,25x en cada pregunta. El historial usa la caché de 5 minutos; si ya se enfrió, de todos
# modos se vuelve a escribir entero, así que antes se aligera (sale más barato y no rompe nada que siga vivo).
CACHE_FRIO_SEG = 280          # pasado esto, la caché de 5 minutos del historial ya no sirve
HIST_TURNOS_FRIO = 6          # preguntas que se conservan al aligerar
HIST_RESULTADO_MAX = 1500     # caracteres de cada resultado de herramienta antiguo


def _es_pregunta(m: dict) -> bool:
    c = m.get("content")
    if m.get("role") != "user":
        return False
    if isinstance(c, str):
        return not c.startswith("[Nota del sistema")
    return (isinstance(c, list) and bool(c) and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)
            and not str((c[0] or {}).get("text", "")).startswith("[Nota del sistema"))


def aligerar_historial(msgs: list) -> list:
    """Historial más liviano para cuando la caché ya se enfrió: sin el razonamiento oculto de turnos pasados,
    solo las últimas preguntas y los resultados de herramientas largos recortados. Lo que el usuario vio
    (textos, bloques) se conserva."""
    msgs = sin_razonamiento(msgs)
    inicios = [i for i, m in enumerate(msgs) if _es_pregunta(m)]
    if len(inicios) > HIST_TURNOS_FRIO:
        msgs = msgs[inicios[-HIST_TURNOS_FRIO]:]
    out = []
    for m in msgs:
        c = m.get("content")
        if m.get("role") == "user" and isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            nuevo = []
            for b in c:
                t = b.get("content") if isinstance(b, dict) else None
                if b.get("type") == "tool_result" and isinstance(t, str) and len(t) > HIST_RESULTADO_MAX:
                    b = {**b, "content": t[:HIST_RESULTADO_MAX] + " …[recortado del historial]"}
                nuevo.append(b)
            m = {**m, "content": nuevo}
        out.append(m)
    return out


def con_cache(msgs: list) -> list:
    """Copia de los mensajes con un punto de caché en el último bloque.
    Así el historial (imágenes incluidas) se cobra a ~0,1x en las siguientes llamadas.
    No toca el historial guardado: la marca solo viaja en esta petición."""
    if not msgs:
        return msgs
    ult = dict(msgs[-1])
    c = ult.get("content")
    bloques = [{"type": "text", "text": c}] if isinstance(c, str) else [dict(b) for b in (c or [])]
    if not bloques:
        return msgs
    bloques[-1]["cache_control"] = {"type": "ephemeral"}
    ult["content"] = bloques
    return msgs[:-1] + [ult]


def responder(cliente, modelo: str, historial: list, sesion: Sesion, contexto: dict | None) -> tuple[dict, list]:
    """Corre el ciclo de herramientas. Devuelve ({texto, bloques, accion, consultas}, historial)."""
    sesion.reiniciar_turno()
    sesion.ctx_params = dict((contexto or {}).get("params") or {})
    # El system se queda igual entre turnos. El estado del dashboard cambia en cada
    # pregunta, así que viaja dentro del turno del usuario: si cambiara el system,
    # los bloques de razonamiento firmados de los turnos previos quedarían inválidos.
    sistema = [{"type": "text", "text": system_prompt(sesion.V, sesion.R), "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
    msgs = list(historial)
    if len(msgs) > 1 and time.time() - getattr(sesion, "ultima_api", 0.0) > CACHE_FRIO_SEG:
        msgs = aligerar_historial(msgs[:-1]) + msgs[-1:]
    ult = msgs[-1] if msgs else {}
    c = ult.get("content")
    temas: list[dict] = []
    pregunta = ""
    if ult.get("role") == "user" and (isinstance(c, str) or (isinstance(c, list) and not any(b.get("type") == "tool_result" for b in c))):
        bloques = [{"type": "text", "text": c}] if isinstance(c, str) else list(c)
        # De qué trata la pregunta: qué bloque usar y a qué sección del dashboard llevarlo
        pregunta = enrutador.texto_usuario(c)
        temas = enrutador.detectar(pregunta, gerencia.hoy())
        guia = enrutador.guia(temas, contexto)
        sesion.tope_palabras = enrutador.tope_palabras(pregunta) if temas else None
        msgs[-1] = {"role": "user", "content": bloques + [
            {"type": "text", "text": "[Estado actual del dashboard que ve el usuario]\n" + describir_contexto(contexto, sesion.R, meses_panel(sesion.R, sesion.V)) + "\n" + linea_corte()},
        ] + ([{"type": "text", "text": guia}] if guia else [])}
    # El usuario solo ve el texto del mensaje que cierra el turno. Con claude-sonnet-5-5 lo que el modelo escribe
    # antes de una herramienta vuelve casi siempre como bloque de razonamiento (oculto): sumando los textos del
    # turno llegaba solo el remate ("Te dejé dos botones…") o, cuando ese texto sí volvía visible, la respuesta
    # repetida. Por eso vale un único texto, el del cierre; lo demás queda de reserva.
    respuesta = ""                # texto del mensaje que cerró el turno
    reserva: list[str] = []       # último recurso: lo escrito junto a herramientas y los cierres reemplazados
    solo_mover = False            # la respuesta ya estaba bien: solo faltaba mover el dashboard
    recuperado = pedido_texto = pedido_recursos = False
    for _ in range(MAX_PASOS):
        try:
            resp = cliente.messages.create(model=modelo, max_tokens=16000, system=sistema, tools=HERRAMIENTAS, messages=con_cache(msgs))
        except Exception as e:
            # Conversación heredada de una versión anterior del prompt: se reintenta sin razonamiento
            if not recuperado and "bound to a different conversation" in str(e):
                recuperado = True
                msgs = sin_razonamiento(msgs)
                continue
            raise
        sesion.ultima_api = time.time()
        msgs.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in resp.content]})
        parte = "\n".join(b.text for b in resp.content if b.type == "text").strip()
        usos = [b for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason != "tool_use" or not usos:
            if solo_mover:
                break                                  # ya tenía su respuesta: lo que añada ahora sobra
            if con_contenido(parte):
                if con_contenido(respuesta):
                    reserva.append(respuesta)
                respuesta = parte
            cerro = resp.stop_reason == "end_turn"
            # Cerró sin respuesta, o sin la etiqueta de ánimo con la que empieza toda respuesta (señal de que la
            # empezó antes de una herramienta y aquí solo quedó el final): se le pide entera, una sola vez.
            # La nota se añade al final del historial, sin tocar lo anterior.
            if cerro and not pedido_texto and not (con_contenido(parte) and trae_animo(parte)):
                pedido_texto = True
                msgs.append({"role": "user", "content": [{"type": "text", "text": PEDIR_COMPLETA if con_contenido(parte) else PEDIR_TEXTO}]})
                continue
            # Respuesta de datos demasiado larga o sin llevar el dashboard a lo preguntado: se le pide UNA vez
            # que lo arregle (el movimiento sale de la pregunta). Si sobra texto, la rehace entera y la anterior
            # se descarta; si solo faltó mover el dashboard, su respuesta se conserva.
            falta = None
            if cerro and not pedido_recursos:
                falta = enrutador.faltantes(temas, sesion.bloques, sesion.accion, contexto, respuesta, pregunta)
            if falta:
                pedido_recursos = True
                solo_mover = not falta["rehacer"]
                msgs.append({"role": "user", "content": [{"type": "text", "text": falta["texto"]}]})
                continue
            break
        if con_contenido(parte):
            reserva.append(parte)
        res = []
        for u in usos:
            try:
                out = sesion.ejecutar(u.name, dict(u.input))
            except Exception as e:
                out = f"Error: {e}"
            res.append({"type": "tool_result", "tool_use_id": u.id, "content": str(out)[:20000]})   # tope al crearlo: el historial ya no se recorta despues
        msgs.append({"role": "user", "content": res})
    else:
        respuesta = respuesta or "Necesité demasiados pasos. Prueba con una pregunta más específica."
    if not con_contenido(respuesta):                   # nunca escribió su cierre: vale lo último que dejó escrito
        respuesta = next((t for t in reversed(reserva) if con_contenido(t)), "")
    animo, crudo = separar_animo(respuesta)
    if not trae_animo(respuesta):                      # cierre sin etiqueta: vale la que haya puesto antes en el turno
        animo = next((separar_animo(t)[0] for t in reversed(reserva) if trae_animo(t)), animo)
    crudo = RE_SALTO_HTML.sub("\n", crudo).strip()
    bloques_fin = ordenar_bloques(sesion.bloques)
    texto = componer(crudo if con_contenido(crudo) else texto_de_respaldo(sesion), bloques_fin)
    return {"texto": texto, "bloques": bloques_fin, "accion": sesion.accion, "animo": animo,
            "consultas": sesion.consultas}, msgs


ANIMOS = {"feliz", "tierno", "sorpresa", "curiosa", "triste", "molesta", "enojo", "neutral"}
RE_ANIMO = re.compile(r"\[\s*[áa]nimo\s*:\s*([a-záéíóúñ]+)\s*\]\s*", re.I)


RE_SALTO_HTML = re.compile(r"<br\s*/?>", re.I)
RE_SIN_TEXTO = re.compile(r"\[\[\s*#?\d+\s*\]\]|</?[a-z][^>]{0,30}>|&nbsp;", re.I)


def trae_animo(texto: str) -> bool:
    """True si el texto lleva la etiqueta [ánimo: X]."""
    return bool(RE_ANIMO.search(texto or ""))


def con_contenido(texto: str) -> bool:
    """True si el texto dice algo además de la etiqueta de ánimo, las marcas de bloque o un <br> suelto."""
    return any(ch.isalnum() for ch in RE_SIN_TEXTO.sub(" ", RE_ANIMO.sub(" ", texto or "")))


def separar_animo(texto: str) -> tuple[str, str]:
    """Quita la etiqueta [ánimo: X] del texto (el usuario no la ve) y devuelve (ánimo, texto limpio)."""
    hallados = RE_ANIMO.findall(texto or "")
    animo = next((a.lower() for a in hallados if a.lower() in ANIMOS), "neutral")
    return animo, RE_ANIMO.sub("", texto or "").strip()


# ----------------------------------------------------------------------------
# Insights automáticos
# ----------------------------------------------------------------------------
def insights_reglas(R: dict) -> list[dict]:
    """Alertas calculadas con reglas fijas (instantáneas y sin costo de API)."""
    out = []
    alm = R["almacenes"].sort_values("pct", ascending=False)
    if len(alm):
        a = alm.iloc[0]
        nivel = "alerta" if a["pct"] >= 0.85 else "info"
        out.append({"nivel": nivel, "texto": f"**{a['almacen']}** está al {a['pct']:.0%} de su capacidad ({a['libre']:,.1f} m³ libres)." +
                    (" Está por llenarse." if nivel == "alerta" else ""), "pregunta": "¿Qué almacén está más lleno y qué productos ocupan más espacio?"})
    p = R["pl_kpi"]
    out.append({"nivel": "alerta" if (p["obs_pct"] or 0) > 0.15 else "info",
                "texto": f"El inventario obsoleto suma **S/ {p['obsoleto']:,.0f}** ({p['obs_pct']:.1%} del inventario, {p['obs_n']:,} productos).",
                "pregunta": "¿Qué proveedores concentran el inventario obsoleto?"})
    so = R["so_base"].groupby("mes")["venta"].sum().sort_index()
    if len(so) >= 2:
        d = so.iloc[-1] / so.iloc[-2] - 1 if so.iloc[-2] else 0
        out.append({"nivel": "alerta" if d < -0.03 else "ok" if d > 0.03 else "info",
                    "texto": f"La venta de **{mes_txt(so.index[-1])}** fue S/ {so.iloc[-1]:,.0f}, {'▲' if d >= 0 else '▼'} {abs(d):.1%} vs {mes_txt(so.index[-2])}.",
                    "pregunta": f"¿Por qué cambió la venta de {mes_txt(so.index[-1])} frente al mes anterior? Muéstrame los proveedores que más explican la diferencia."})
    pp = R["pl_prov"]
    pp = pp[(pp["inventario"] > 50000) & pp["dias"].notna()].sort_values("dias", ascending=False)
    if len(pp):
        r = pp.iloc[0]
        out.append({"nivel": "alerta" if r["dias"] > 120 else "info",
                    "texto": f"**{r['proveedor']}** tiene {r['dias']:,.0f} días de inventario (S/ {r['inventario']:,.0f} en stock).",
                    "pregunta": f"Analiza el inventario de {r['proveedor']}: días, obsoleto y margen."})
    return out[:4]


def insights_ia(cliente, modelo: str, R: dict, base: list[dict]) -> list[dict]:
    """Pide a Claude 3 insights accionables a partir de un resumen de los datos."""
    so = R["so_base"].groupby("mes").agg(venta=("venta", "sum"), costo=("costo", "sum")).sort_index()
    so["margen_pct"] = (so["venta"] - so["costo"]) / so["venta"]
    top = calc.calc_so_prov(R["so_base"], R["meses"][-3:]).head(10)[["proveedor", "venta", "margen_pct", "part"]]
    datos = (f"{resumen_kpis(R)}\n\nVenta y margen por mes:\n{so.round(4).to_csv()}\n"
             f"Top 10 proveedores últimos 3 meses:\n{top.round(4).to_csv(index=False)}\n"
             f"Matriz ABC ALFA:\n{R['matriz_cl'].round(4).to_csv(index=False)}\n"
             f"Proveedores con más días de inventario:\n{R['pl_prov'][R['pl_prov']['inventario'] > 50000].sort_values('dias', ascending=False).head(8).round(1).to_csv(index=False)}\n"
             f"Almacenes:\n{R['almacenes'][['almacen', 'capacidad', 'usado', 'libre', 'pct']].round(3).to_csv(index=False)}")
    msg = cliente.messages.create(model=modelo, max_tokens=6000, messages=[{"role": "user", "content":
        "Eres analista de inventario de ALFA/TORU (Perú). Con estos datos escribe EXACTAMENTE 3 insights accionables y concretos, "
        "con cifras, en español, máx. 30 palabras cada uno. Responde solo JSON: "
        '[{"nivel":"alerta|ok|info","texto":"… usa **negrita** para lo clave","pregunta":"pregunta de seguimiento para el chat"}]\n\n' + datos}])
    txt = "".join(b.text for b in msg.content if b.type == "text")
    m = re.search(r"\[.*\]", txt, re.S)
    items = json.loads(m.group(0)) if m else []
    items = [i for i in items if isinstance(i, dict) and i.get("texto")][:3]
    return items or base
