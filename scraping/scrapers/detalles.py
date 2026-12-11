import aiohttp
import asyncio
from bs4 import BeautifulSoup
import random


from urllib.parse import urlparse, parse_qs

from .tareas import SesionExpiradaError


async def fetch(session, url, semaphore):
    async with semaphore:
        await asyncio.sleep(random.uniform(0.5, 1.2))
        async with session.get(url) as resp:
            text = await resp.text()
            if "/login/" in str(resp.url):
                raise SesionExpiradaError("La sesión de Moodle expiró (la cookie ya no es válida).")
            return text

async def obtener_detalle_tarea_async(moodle, tareas, stop_event=None):
    detalles = []

    semaphore = asyncio.Semaphore(5)

    cookies = moodle.session.cookies.get_dict()

    async with aiohttp.ClientSession(cookies=cookies) as session:
        tasks = []

        for t in tareas:
            if stop_event is not None and stop_event.is_set():
                break
            print("\nExtrayendo la asignatura:", t["asignatura"])
            if stop_event is not None:
                stop_event.set_paso(f"Extrayendo detalle de tareas de la materia: {t['asignatura']}")
            for t0 in t['tareas']:
                print("Extrayendo la unidad:", t0["unidad"])
                for t1 in t0['contenido']:
                    titulotarea = t1["Titulo"]
                    tarea_url = t1["url"]
                    tasks.append(procesar_tarea(session, tarea_url, t0["unidad"], titulotarea, t1["url"], semaphore))

        resultados = await asyncio.gather(*tasks, return_exceptions=True)
        errores_sesion = [r for r in resultados if isinstance(r, SesionExpiradaError)]
        if errores_sesion:
            raise errores_sesion[0]
        detalles.extend(item for item in resultados if not isinstance(item, BaseException))

    return detalles


async def procesar_tarea(session, tarea_url, unidad, titulotarea, fallback_url, semaphore):
    try:
        html = await fetch(session, tarea_url, semaphore)
        soup = BeautifulSoup(html, "html.parser")

        parsed = urlparse(fallback_url)
        detalle_id = int(parse_qs(parsed.query)['id'][0])
    except SesionExpiradaError:
        raise
    except Exception as exc:
        return {
            "id": None,
            "unidad": unidad,
            "titulo": titulotarea,
            "descripcion": None,
            "error": f"{type(exc).__name__}: {exc}",
        }

    descripcion_dict = {
        "Detalle": None,
        "url": None,
        "Archivos": [],
    }

    desc_div = soup.find("div", class_="activity-description")


    if desc_div:
        textos = []
        for box in desc_div.find_all("div", class_="no-overflow"):
            textos.append(box.get_text(" ", strip=True))
        if textos:
            descripcion_dict["Detalle"] = "\n".join(textos)

        for file_div in desc_div.find_all("div", class_="fileuploadsubmission"):
            link = file_div.find("a", href=True)
            fecha = file_div.find_next("div", class_="fileuploadsubmissiontime")

            if link:
                descripcion_dict["Archivos"].append({
                    "archivo": link.get("title") or link.get_text(strip=True),
                    "url": link["href"],                    
                    "fecha": fecha.get_text(strip=True) if fecha else None
                })

        descripcion_dict["url"] = tarea_url

    return {
        "id":detalle_id,
        "unidad": unidad,
        "titulo": titulotarea,
        "descripcion": descripcion_dict
    }
