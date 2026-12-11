import re

import aiohttp
import asyncio
from bs4 import BeautifulSoup
from urllib.parse import urlparse

from .tareas import SesionExpiradaError

CLIENT_TIMEOUT = aiohttp.ClientTimeout(total=30)

DOMINIOS_PLACEHOLDER = {"enlacedrive.com", "enlacedrieve.com"}


def _enlace_valido(href):
    if not href:
        return False
    try:
        partes = urlparse(href)
    except ValueError:
        return False
    if partes.scheme not in ("http", "https"):
        return False
    dominio = partes.netloc.lower()
    if dominio.startswith("www."):
        dominio = dominio[4:]
    return dominio not in DOMINIOS_PLACEHOLDER


def _primer_enlace_externo(soup):
    for selector in ("div.urlworkaround", "div.activity-description"):
        contenedor = soup.select_one(selector)
        if not contenedor:
            continue
        a = contenedor.find("a", href=True)
        if a and _enlace_valido(a["href"]):
            return a["href"]
    return None


def _archivo_embebido(soup):
    main = soup.find(attrs={"role": "main"})
    if not main:
        return None
    img = main.select_one(".resourcecontent img[src]")
    if img:
        return {"nombre": img.get("title") or img["src"].rsplit("/", 1)[-1], "url": img["src"]}
    link = main.select_one(".resourcecontent a[href]")
    if link:
        return {"nombre": link.get_text(strip=True) or link["href"].rsplit("/", 1)[-1], "url": link["href"]}
    return None


def _nombre_desde_content_disposition(resp, url):
    disposicion = resp.headers.get("Content-Disposition", "")
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', disposicion)
    if m:
        return m.group(1)
    return url.rsplit("/", 1)[-1] or "archivo"


async def _fetch_material(session, url, semaphore):
    async with semaphore:
        async with session.get(url, allow_redirects=True) as resp:
            if "/login/" in str(resp.url):
                raise SesionExpiradaError("La sesión de Moodle expiró (la cookie ya no es válida).")
            content_type = resp.content_type or ""
            es_html = content_type.startswith("text/") or "html" in content_type
            if not es_html:
                return {
                    "enlace_externo": None,
                    "archivo": {
                        "nombre": _nombre_desde_content_disposition(resp, str(resp.url)),
                        "url": str(resp.url),
                    },
                }
            html = await resp.text()

    soup = BeautifulSoup(html, "html.parser")
    enlace = _primer_enlace_externo(soup)
    archivo = None if enlace else _archivo_embebido(soup)
    return {"enlace_externo": enlace, "archivo": archivo}


async def _procesar_una(session, tarea, semaphore):
    try:
        resultado = await _fetch_material(session, tarea["url"], semaphore)
    except SesionExpiradaError:
        raise
    except Exception as exc:
        resultado = {"enlace_externo": None, "archivo": None, "error": f"{type(exc).__name__}: {exc}"}
    resultado["id"] = tarea["moodle_id"]
    return resultado


async def obtener_materiales_async(moodle, tareas, stop_event=None):
    semaphore = asyncio.Semaphore(5)
    cookies = moodle.session.cookies.get_dict()
    resultados = []
    async with aiohttp.ClientSession(cookies=cookies, timeout=CLIENT_TIMEOUT) as session:
        tasks = []
        for t in tareas:
            if stop_event is not None and stop_event.is_set():
                break
            tasks.append(_procesar_una(session, t, semaphore))

        data = await asyncio.gather(*tasks, return_exceptions=True)
        errores_sesion = [r for r in data if isinstance(r, SesionExpiradaError)]
        if errores_sesion:
            raise errores_sesion[0]
        resultados.extend(item for item in data if not isinstance(item, BaseException))

    return resultados
