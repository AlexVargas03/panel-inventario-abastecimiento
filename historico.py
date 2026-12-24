"""Histórico del conteo cíclico (noviembre 2018 a 2026) para el calendario del panel y para AlfaCorp Bot.

Se prepara en segundo plano una vez por día de corte, el mismo de las 9:00 en que se trae SharePoint: un solo inicio de
sesión y un solo listado de la carpeta Historico; cada archivo se baja, se lee, se pasa al formato compacto de la página
(calc.compactar_*) y queda en panel_original/historico/. Un archivo que no cambió en SharePoint desde la última vez
(mismo nombre, fecha de modificación y tamaño) no se vuelve a bajar.

Así, cuando alguien elige un año en el calendario, el archivo ya está listo y la página lo lee directo. Si pide uno
antes de que el hilo llegue a él, se prepara en ese momento, sin repetir el trabajo del hilo."""
from __future__ import annotations

import threading
import time

import pandas as pd

import calc
import panel_component
import sharepoint

# Artículos primero (los necesita cualquier año) y luego del año más reciente al más antiguo, que es como se navega
NOMBRES = ["cc_art"] + [f"hy{a}" for a in sorted(calc.HISTORICO_ANIOS, reverse=True)]
VIDA_TOKEN = 45 * 60          # el token de Microsoft dura ~1 h: pasado esto se pide otro

_candado = threading.Lock()
_por_nombre = {n: threading.Lock() for n in NOMBRES}
_estado: dict = {"corte": None, "listado": None}   # listado: (corte, hora, cliente, drive, archivos)
_listos: dict[str, tuple[str, str, str]] = {}      # nombre -> (corte en que se revisó, firma en SharePoint, ruta)


def _listado(corte: str, cfg: dict):
    """Cliente y listado de Historico del día de corte (se piden una sola vez; el token se renueva si envejece)."""
    with _candado:
        l = _estado["listado"]
        if l and l[0] == corte:
            if time.time() - l[1] < VIDA_TOKEN:
                return l[2], l[3], l[4]
            cli = sharepoint.cliente_historico(cfg)
            _estado["listado"] = (corte, time.time(), cli, l[3], l[4])
            return cli, l[3], l[4]
        cli = sharepoint.cliente_historico(cfg)
        drive = cli.unidad()
        archivos = cli.listar(drive)
        _estado["listado"] = (corte, time.time(), cli, drive, archivos)
        return cli, drive, archivos


def _existe(ruta: str) -> bool:
    return (panel_component.CARPETA / ruta).exists()


def ruta(nombre: str, corte: str, cfg: dict) -> str:
    """Ruta (relativa a panel_original/) del archivo listo para la página; lo prepara si todavía no está."""
    if nombre not in _por_nombre:
        raise ValueError(f"Dato de histórico desconocido: {nombre}")
    with _por_nombre[nombre]:
        previo = _listos.get(nombre)
        if previo and previo[0] == corte and _existe(previo[2]):
            return previo[2]
        cli, drive, archivos = _listado(corte, cfg)
        partes = sharepoint.partes_historico(archivos, nombre)
        firma = "|".join(f"{p['nombre']}:{p['modificado']}:{p['bytes']}" for p in partes)
        if previo and previo[1] == firma and _existe(previo[2]):
            _listos[nombre] = (corte, firma, previo[2])          # no cambió en SharePoint: se reutiliza
            return previo[2]
        df = pd.concat([calc.leer_excel_rapido(cli.archivo(drive, p["nombre"])[0]) for p in partes], ignore_index=True)
        obj = calc.compactar_articulos(df) if nombre == "cc_art" else calc.compactar_historico(int(nombre[2:]), df)
        r = panel_component.guardar_historico(nombre, obj)
        _listos[nombre] = (corte, firma, r)
        return r


def listos(corte: str | None) -> dict[str, str]:
    """Los archivos ya revisados en este día de corte: la página los lee directo, sin pedírselos a la app."""
    if not corte:
        return {}
    return {n: v[2] for n, v in list(_listos.items()) if v[0] == corte and _existe(v[2])}


def _preparar_todo(corte: str, cfg: dict):
    t = time.time()
    for n in NOMBRES:
        if _estado["corte"] != corte:       # llegó otro corte: lo sigue el hilo nuevo
            return
        try:
            ruta(n, corte, cfg)
        except sharepoint.ErrorSharePoint as e:
            print(f"Histórico {n}:", e)
            if _estado["listado"] is None or _estado["listado"][0] != corte:
                return                      # no se pudo ni listar la carpeta: se intentará al pedirlo
        except Exception as e:
            print(f"Histórico {n}:", e)
    print(f"Histórico del conteo listo para el corte {corte} en {time.time() - t:.0f} s")


def iniciar(corte: str | None, cfg: dict):
    """Arranca, una vez por día de corte, el hilo que deja listo todo el histórico. No hace esperar a nadie."""
    if not corte or not sharepoint.configurado(cfg):
        return
    with _candado:
        if _estado["corte"] == corte:
            return
        _estado["corte"] = corte
    threading.Thread(target=_preparar_todo, args=(corte, sharepoint.a_dict(cfg)), daemon=True, name="historico-conteo").start()
