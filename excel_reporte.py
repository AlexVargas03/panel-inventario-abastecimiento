"""Reportes en Excel (.xlsx) que el asistente arma a pedido de gerencia.

El agente (agent.py, herramienta generar_excel) consulta cada hoja con SQL y llama a armar_excel().
El libro sale listo para trabajar e imprimir:
  - hoja "Resumen": portada con título, fecha formal, código, conclusiones e índice con enlaces a cada hoja;
  - una hoja por consulta: título, nota, encabezado con el color de la marca, filtros, encabezado fijo,
    formatos de soles, porcentaje y miles (negativos en rojo) y, si se pide, una fila de totales con
    SUBTOTAL (se recalcula al filtrar);
  - impresión en horizontal ajustada al ancho, con el encabezado repetido y "Página N de M".
"""
from __future__ import annotations

import io
import re
from datetime import date, datetime

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

MAX_HOJAS = 8
MAX_FILAS_HOJA = 50_000
MAX_BYTES = 5 * 1024 * 1024        # viaja al navegador dentro del chat: que no pese demasiado

ROJO = "B3151F"
GRIS = "6B6B6B"
LINEA = Side(style="thin", color="D9D9D9")

FORMATOS = {
    "money": '"S/" #,##0.00;[Red]-"S/" #,##0.00',
    "int": "#,##0;[Red]-#,##0",
    "dec1": "#,##0.0;[Red]-#,##0.0",
    "dec2": "#,##0.00;[Red]-#,##0.00",
    "pct": "0.0%;[Red]-0.0%",
    "fecha": "dd/mm/yyyy",
    "texto": "@",
}
FORMATOS_VALIDOS = set(FORMATOS) | {"pct100", "auto"}
SUMABLES = {"money", "int", "dec1", "dec2"}

# palabras que se escriben distinto en el encabezado
PALABRAS = {"pct": "%", "m3": "m³", "sku": "SKU", "id": "ID", "abc": "ABC", "xyz": "XYZ", "igv": "IGV", "um": "UM",
            "alfa": "ALFA", "toru": "TORU", "nro": "N.º", "num": "N.º", "anio": "Año", "ano": "Año", "dias": "Días",
            "codigo": "Código", "categoria": "Categoría", "pestana": "Pestaña", "porcentaje": "%"}


def encabezado(col: str) -> str:
    """'venta_total' -> 'Venta total'; 'margen_pct' -> 'Margen %'. Lo que ya viene con espacios o mayúsculas se respeta."""
    c = str(col).strip()
    if " " in c or any(ch.isupper() for ch in c):
        return c
    partes = [PALABRAS.get(p, p) for p in re.split(r"_+", c) if p]
    if not partes:
        return c
    if partes[0] == "%" and len(partes) > 1:          # pct_venta -> % venta
        texto = "% " + " ".join(partes[1:])
    else:
        texto = " ".join(partes)
    return texto[:1].upper() + texto[1:]


def nombre_hoja(nombre: str, usados: set[str]) -> str:
    """Nombre válido de hoja (máx. 31 caracteres, sin []:*?/\\) y sin repetir."""
    base = re.sub(r"[\[\]:*?/\\]", " ", str(nombre or "Datos")).strip()[:31] or "Datos"
    n, i = base, 2
    while n.lower() in usados or n.lower() == "resumen":
        sufijo = f" ({i})"
        n = base[:31 - len(sufijo)] + sufijo
        i += 1
    usados.add(n.lower())
    return n


def _valor(v):
    """Valor que openpyxl sabe escribir (sin NaN, numpy ni Timestamp)."""
    if v is None:
        return None
    if isinstance(v, float) and v != v:
        return None
    if isinstance(v, pd.Timestamp):
        return None if pd.isna(v) else v.to_pydatetime()
    if hasattr(v, "item"):
        v = v.item()
        if isinstance(v, float) and v != v:
            return None
    return v


def _formato_columna(serie: pd.Series, pedido: str) -> tuple[str, float]:
    """Devuelve (formato, factor). factor = 0.01 cuando un porcentaje viene en 0–100."""
    no_nulos = serie.dropna()
    if pd.api.types.is_datetime64_any_dtype(serie) or (len(no_nulos) and no_nulos.map(lambda x: isinstance(x, (date, datetime))).all()):
        return "fecha", 1.0
    # números de verdad; los códigos con ceros a la izquierda ('010020149') siguen siendo texto
    es_num = pd.api.types.is_numeric_dtype(serie) and not pd.api.types.is_bool_dtype(serie)
    if pedido == "texto" or not es_num:
        return ("texto" if pedido == "texto" else "auto"), 1.0
    num = pd.to_numeric(serie, errors="coerce")
    if pedido == "pct100":
        return "pct", 0.01
    if pedido == "pct":
        # algunas vistas guardan el % en 0–100 (margen_pct de vw_ventas_canal). Se mira la mediana, no el
        # máximo: un proveedor con un margen atípico (> 150 %) no debe dividir toda la columna entre 100.
        return "pct", 0.01 if num.abs().median(skipna=True) > 1.5 else 1.0
    if pedido in FORMATOS:
        return pedido, 1.0
    entero = bool(((num.dropna() % 1) == 0).all())
    return ("int" if entero else "dec2"), 1.0


def _ancho(textos: list[str]) -> float:
    largo = max((len(t) for t in textos if t), default=8)
    return float(min(60, max(9, largo + 2)))


def _texto_celda(v, fmt: str) -> str:
    if v is None:
        return ""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if fmt == "money":
            return f"S/ {v:,.2f}"
        if fmt == "pct":
            return f"{v * 100:.1f}%"
        if fmt == "int":
            return f"{v:,.0f}"
        return f"{v:,.2f}"
    if isinstance(v, (date, datetime)):
        return "00/00/0000"
    return str(v)


def _hoja_datos(ws, hoja: dict) -> int:
    """Escribe una hoja de datos. Devuelve las filas escritas."""
    df: pd.DataFrame = hoja["df"]
    cols = [str(c) for c in df.columns]
    pedidos = hoja.get("formatos") or {}
    fmts, factores = {}, {}
    for c, serie in zip(cols, (df.iloc[:, j] for j in range(len(cols)))):
        fmts[c], factores[c] = _formato_columna(serie, pedidos.get(c, "auto"))

    ncol = max(1, len(cols))
    ws["A1"] = hoja["titulo"]
    ws["A1"].font = Font(bold=True, size=14, color="1A1A1A")
    if hoja.get("nota"):
        ws["A2"] = hoja["nota"]
        ws["A2"].font = Font(italic=True, size=9, color=GRIS)
    fila_h = 4
    for j, c in enumerate(cols, start=1):
        cel = ws.cell(row=fila_h, column=j, value=encabezado(c))
        cel.font = Font(bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor=ROJO)
        cel.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cel.border = Border(bottom=LINEA)
    ws.row_dimensions[fila_h].height = 30

    filas = list(df.itertuples(index=False, name=None))
    estilos = {c: FORMATOS.get(fmts[c]) for c in cols}
    muestras = {c: [encabezado(c)] for c in cols}
    for i, fila in enumerate(filas, start=fila_h + 1):
        for j, (c, v) in enumerate(zip(cols, fila), start=1):
            v = _valor(v)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and factores[c] != 1.0:
                v = v * factores[c]
            cel = ws.cell(row=i, column=j, value=v)
            if estilos[c]:
                cel.number_format = estilos[c]
            if i - fila_h <= 400:                       # el ancho se estima con una muestra
                muestras[c].append(_texto_celda(v, fmts[c]))

    ultima = fila_h + len(filas)
    letra_fin = get_column_letter(ncol)
    if filas:
        ws.auto_filter.ref = f"A{fila_h}:{letra_fin}{ultima}"

    # Totales: SUBTOTAL(109) suma solo lo visible, así sigue cuadrando al filtrar
    if hoja.get("totales") and filas:
        ft = ultima + 1
        ws.cell(row=ft, column=1, value="Total").font = Font(bold=True)
        for j, c in enumerate(cols, start=1):
            if j > 1 and fmts[c] in SUMABLES:
                letra = get_column_letter(j)
                cel = ws.cell(row=ft, column=j, value=f"=SUBTOTAL(109,{letra}{fila_h + 1}:{letra}{ultima})")
                cel.number_format = estilos[c]
                cel.font = Font(bold=True)
        for j in range(1, ncol + 1):
            ws.cell(row=ft, column=j).border = Border(top=Side(style="thin", color="1A1A1A"))

    for j, c in enumerate(cols, start=1):
        ws.column_dimensions[get_column_letter(j)].width = _ancho(muestras[c])
    ws.freeze_panes = ws.cell(row=fila_h + 1, column=1)

    ws.print_title_rows = f"{fila_h}:{fila_h}"
    ws.page_setup.orientation = "landscape" if ncol > 5 else "portrait"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.oddFooter.left.text = "&A"
    ws.oddFooter.left.size = 8
    ws.oddFooter.right.text = "Página &P de &N"
    ws.oddFooter.right.size = 8
    return len(filas)


def _hoja_resumen(ws, meta: dict, hojas: list[dict]) -> None:
    ws.sheet_view.showGridLines = False
    ws.column_dimensions["A"].width = 24
    ws.column_dimensions["B"].width = 95
    ws["A1"] = "ALFA / TORU · Reporte de gestión"
    ws["A1"].font = Font(bold=True, size=9, color=ROJO)
    ws["A2"] = meta["titulo"]
    ws["A2"].font = Font(bold=True, size=16, color="1A1A1A")
    f = 3
    if meta.get("subtitulo"):
        ws.cell(row=f, column=1, value=meta["subtitulo"]).font = Font(size=10, color=GRIS)
        f += 1
    f += 1
    for etiqueta, valor in (("Fecha de emisión", meta["fecha"]), ("N.º de reporte", meta["codigo"]),
                            ("Elaborado por", "AlfaCorp Bot · Análisis de datos"), ("Clasificación", "Uso interno")):
        ws.cell(row=f, column=1, value=etiqueta).font = Font(bold=True, size=10, color=GRIS)
        ws.cell(row=f, column=2, value=valor).font = Font(size=10)
        f += 1

    def titulo_seccion(texto: str) -> None:
        nonlocal f
        f += 1
        for col in (1, 2):
            ws.cell(row=f, column=col).border = Border(bottom=Side(style="thin", color=ROJO))
        ws.cell(row=f, column=1, value=texto).font = Font(bold=True, size=11, color=ROJO)
        f += 1

    if meta.get("resumen"):
        titulo_seccion("Conclusiones")
        for k, texto in enumerate(meta["resumen"], start=1):
            ws.cell(row=f, column=1, value=f"{k}.").alignment = Alignment(horizontal="right", vertical="top")
            cel = ws.cell(row=f, column=2, value=texto)
            cel.alignment = Alignment(wrap_text=True, vertical="top")
            ws.row_dimensions[f].height = 15 * max(1, -(-len(texto) // 105))
            f += 1

    titulo_seccion("Contenido")
    for h in hojas:
        cel = ws.cell(row=f, column=1, value=h["nombre"])
        cel.hyperlink = f"#'{h['nombre']}'!A1"
        cel.font = Font(color="0563C1", underline="single")
        filas = h["filas"]
        ws.cell(row=f, column=2, value=f"{h['titulo']} · {filas:,} fila{'s' if filas != 1 else ''}".replace(",", " "))
        f += 1

    if meta.get("nota"):
        titulo_seccion("Fuentes y alcance")
        cel = ws.cell(row=f, column=1, value=meta["nota"])
        ws.merge_cells(start_row=f, start_column=1, end_row=f, end_column=2)
        cel.alignment = Alignment(wrap_text=True, vertical="top")
        cel.font = Font(size=9, color=GRIS)
        ws.row_dimensions[f].height = 15 * max(1, -(-len(meta["nota"]) // 130))

    ws.page_setup.orientation = "portrait"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True


def armar_excel(meta: dict, hojas: list[dict]) -> tuple[bytes, list[dict]]:
    """meta: titulo, subtitulo, fecha (formal), codigo, resumen [str], nota.
    hojas: [{nombre, titulo, nota, df, formatos {col: fmt}, totales}].
    Devuelve (bytes del .xlsx, [{nombre, titulo, filas, columnas}])."""
    if not hojas:
        raise ValueError("el Excel necesita al menos una hoja.")
    wb = Workbook()
    resumen = wb.active
    resumen.title = "Resumen"
    usados: set[str] = set()
    info = []
    for h in hojas[:MAX_HOJAS]:
        nombre = nombre_hoja(h.get("nombre") or h.get("titulo"), usados)
        ws = wb.create_sheet(nombre)
        filas = _hoja_datos(ws, h)
        info.append({"nombre": nombre, "titulo": h["titulo"], "filas": filas, "columnas": len(h["df"].columns)})
    _hoja_resumen(resumen, meta, info)
    wb.properties.title = meta["titulo"]
    wb.properties.subject = meta.get("subtitulo") or ""
    wb.properties.creator = "AlfaCorp Bot"
    buf = io.BytesIO()
    wb.save(buf)
    datos = buf.getvalue()
    if len(datos) > MAX_BYTES:
        raise ValueError(f"el Excel pesa {len(datos) / 1048576:.1f} MB (máximo {MAX_BYTES // 1048576} MB): "
                         "agrupa más, filtra o quita columnas.")
    return datos, info
