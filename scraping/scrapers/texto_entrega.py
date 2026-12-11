import re

import aiohttp
import asyncio
from bs4 import BeautifulSoup

CLIENT_TIMEOUT = aiohttp.ClientTimeout(total=30)


def links_texto_en_linea(html_planilla):
    soup = BeautifulSoup(html_planilla, "html.parser")
    enlaces = []
    for a in soup.select('a[href*="plugin=onlinetext"][href*="action=viewpluginassignsubmission"]'):
        href = a["href"]
        m = re.search(r"[?&]gid=(\d+)", href)
        enlaces.append({"userid": m.group(1) if m else None, "url": href})
    return enlaces


async def _fetch(session, url, semaphore):
    async with semaphore:
        async with session.get(url) as resp:
            return await resp.text()


def extraer_texto_completo(html_pagina_completa):
    soup = BeautifulSoup(html_pagina_completa, "html.parser")
    contenedor = soup.select_one("div.submissionfull .no-overflow")
    if not contenedor:
        return None
    return contenedor.get_text("\n", strip=True)


async def completar_truncados(fetch_fn, entregas):

    async def _resolver(entrega):
        url = entrega.get("texto_en_linea_url")
        if not url:
            return
        texto_completo = extraer_texto_completo(await fetch_fn(url))
        if texto_completo:
            entrega["texto_en_linea"] = texto_completo

    await asyncio.gather(*(_resolver(e) for e in entregas if e.get("texto_en_linea")))


async def descargar_paginas_completas(moodle, html_planillas, stop_event=None):
    semaphore = asyncio.Semaphore(5)
    paginas = {}
    cookies = moodle.session.cookies.get_dict()
    async with aiohttp.ClientSession(cookies=cookies, timeout=CLIENT_TIMEOUT) as session:
        for nombre, html in html_planillas.items():
            if stop_event is not None and stop_event.is_set():
                break
            for enlace in links_texto_en_linea(html):
                sufijo = enlace["userid"] or "sinid"
                nuevo_nombre = nombre.replace(".html", f"__texto_{sufijo}.html")
                paginas[nuevo_nombre] = await _fetch(session, enlace["url"], semaphore)
    return paginas
