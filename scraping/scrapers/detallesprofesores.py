import re

import aiohttp
import asyncio
from bs4 import BeautifulSoup
from urllib.parse import urlparse, parse_qs

from .participantes import ultima_pagina
from .tareas import SesionExpiradaError
from . import texto_entrega

CLIENT_TIMEOUT = aiohttp.ClientTimeout(total=30)

async def fetch(session, url, semaphore):

    async with semaphore:
        async with session.get(url) as resp:
            text = await resp.text()
            if "/login/" in str(resp.url):
                raise SesionExpiradaError("La sesión de Moodle expiró (la cookie ya no es válida).")
            return text

async def obtener_tareas_docente_async(moodle, tareas, stop_event=None):
    semaphore = asyncio.Semaphore(5)
    resultados = []
    cookies = moodle.session.cookies.get_dict()

    async with aiohttp.ClientSession(cookies=cookies, timeout=CLIENT_TIMEOUT) as session:
        tasks = []
        for t in tareas:
            if stop_event is not None and stop_event.is_set():
                break
            print("\nAsignatura:", t["asignatura"])
            for t0 in t['tareas']:
                print("Unidad:", t0["unidad"])
                for t1 in t0['contenido']:

                    if "/assign/view" in t1["url"]:
                        grading_url = t1["url"] + "&action=grading&perpage=100"
                        print(t0["unidad"],grading_url)
                        tasks.append(
                            procesar_tarea_docente(
                                session,
                                grading_url,
                                t0["unidad"],
                                t1["Titulo"],
                                semaphore,
                                stop_event
                            )
                        )

        data = await asyncio.gather(*tasks, return_exceptions=True)
        errores_sesion = [r for r in data if isinstance(r, SesionExpiradaError)]
        if errores_sesion:
            raise errores_sesion[0]
        resultados.extend(item for item in data if not isinstance(item, BaseException))

    return resultados

ORDEN_DOCENTE = [
    "seleccionar", "imagen", "nombre", "email", "estado", "calificacion", "editar",
    "ultima_mod_entrega", "archivos", "comentarios_entrega", "ultima_mod_calificacion",
    "comentarios_feedback", "calificacion_final",
]
ORDEN_DECANO = [c for c in ORDEN_DOCENTE if c not in ("seleccionar", "email", "editar")]

def _con_texto_en_linea(orden):
    pos = orden.index("ultima_mod_entrega") + 1
    return orden[:pos] + ["texto_en_linea"] + orden[pos:]


ORDEN_DOCENTE_TEXTO = _con_texto_en_linea(ORDEN_DOCENTE)
ORDEN_DECANO_TEXTO = _con_texto_en_linea(ORDEN_DECANO)

CAMPOS_CONOCIDOS = ORDEN_DOCENTE_TEXTO

_LAYOUTS = [ORDEN_DOCENTE_TEXTO, ORDEN_DOCENTE, ORDEN_DECANO_TEXTO, ORDEN_DECANO]
ORDEN_POR_CANTIDAD = {len(orden): orden for orden in _LAYOUTS}
_LAYOUTS_POR_TAMANO_DESC = sorted(_LAYOUTS, key=len, reverse=True)


def _elegir_orden(total):
    orden = ORDEN_POR_CANTIDAD.get(total)
    if orden is not None:
        return orden
    for candidato in _LAYOUTS_POR_TAMANO_DESC:
        if len(candidato) <= total:
            print(f"[entregas] fila con {total} columnas (sin layout exacto conocido) - "
                  f"usando el de {len(candidato)} columnas como aproximacion - revisar "
                  f"ORDEN_* en detallesprofesores.py")
            return candidato
    print(f"[entregas] fila con {total} columnas (menor que cualquier layout conocido) - "
          f"revisar ORDEN_* en detallesprofesores.py")
    return ORDEN_DECANO


def _columnas_de(fila):
    total = len(fila.find_all(["td", "th"], recursive=False))
    orden = _elegir_orden(total)
    return {campo: (orden.index(campo) if campo in orden else None) for campo in CAMPOS_CONOCIDOS}


def parsear_entregas(html):
    soup = BeautifulSoup(html, "html.parser")
    tabla = soup.select_one("table.generaltable")
    if not tabla or not tabla.find("tbody"):
        return None

    data = []

    for fila in tabla.find("tbody").find_all("tr"):
        try:
            columnas = _columnas_de(fila)

            def celda_de(campo):
                indice = columnas[campo]
                return fila.select_one(f"td.cell.c{indice}") if indice is not None else None

            def texto(campo, separador=""):
                celda = celda_de(campo)
                return celda.get_text(separador, strip=True) if celda else None

            checkbox = fila.find("input", {"name": "selectedusers"})
            userid = checkbox["value"] if checkbox else None
            if not userid:
                celda_nombre = celda_de("nombre")
                link_perfil = celda_nombre.select_one('a[href*="/user/view.php"]') if celda_nombre else None
                m = re.search(r"[?&]id=(\d+)", link_perfil.get("href", "")) if link_perfil else None
                userid = m.group(1) if m else None
            nombre = texto("nombre")
            if not nombre or not userid:
                continue

            archivos = []
            archivo_urls = []
            celda_archivos = celda_de("archivos")
            if celda_archivos:
                for link in celda_archivos.find_all("a"):
                    archivos.append(link.get_text(strip=True))
                    archivo_urls.append(link.get("href"))

            texto_en_linea_url = None
            celda_texto = celda_de("texto_en_linea")
            if celda_texto:
                link_ver_completo = celda_texto.select_one(
                    'a[href*="plugin=onlinetext"][href*="action=viewpluginassignsubmission"]'
                )
                if link_ver_completo:
                    texto_en_linea_url = link_ver_completo.get("href")

            calificar_tag = fila.find("a", class_="btn")
            link_calificar = calificar_tag["href"] if calificar_tag else None

            data.append({
                "userid": userid,
                "nombre": nombre,
                "email": texto("email"),
                "estado": texto("estado", " "),
                "calificacion": texto("calificacion"),
                "ultima_mod_entrega": texto("ultima_mod_entrega"),
                "texto_en_linea": texto("texto_en_linea", "\n"),
                "texto_en_linea_url": texto_en_linea_url,
                "archivos": archivos,
                "archivosurl": archivo_urls,
                "comentarios_entrega": texto("comentarios_entrega"),
                "ultima_mod_calificacion": texto("ultima_mod_calificacion"),
                "comentarios_feedback": texto("comentarios_feedback"),
                "calificacion_final": texto("calificacion_final"),
                "link_calificar": link_calificar
            })

        except Exception as e:
            print("Error procesando fila:", e)
            continue

    return data


async def procesar_tarea_docente(session, url, unidad, titulo, semaphore, stop_event=None):

    if stop_event is not None and stop_event.is_set():
        raise asyncio.CancelledError()

    query = urlparse(url).query

    id_tarea = parse_qs(query).get("id", [None])[0]

    html = await fetch(session, url, semaphore)

    data = parsear_entregas(html)

    if data is None:
        print("No se encontró tabla, guardando HTML para debug...")
        with open("debug.html", "w", encoding="utf-8") as f:
            f.write(html)

        return {
            "id":id_tarea,
            "unidad": unidad,
            "titulo": titulo,
            "estudiantes": []
        }

    ultima = ultima_pagina(html)
    for pagina in range(1, ultima + 1):
        if stop_event is not None and stop_event.is_set():
            raise asyncio.CancelledError()
        data.extend(parsear_entregas(await fetch(session, f"{url}&page={pagina}", semaphore)) or [])

    vistos = set()
    data = [e for e in data if not (e["userid"] in vistos or vistos.add(e["userid"]))]

    await texto_entrega.completar_truncados(lambda u: fetch(session, u, semaphore), data)

    if ultima:
        print(f"[entregas] tarea {id_tarea}: {ultima + 1} pagina(s), {len(data)} estudiante(s)")

    return {
        "id":id_tarea,
        "unidad": unidad,
        "titulo": titulo,
        "estudiantes": data
    }
