import re

import aiohttp
import asyncio

from .session import MoodleSession
from .tareas import SesionExpiradaError, detectar_num_secciones
from .participantes import PERPAGE_MINIMO
from services.utils import conexiondb
from data.models import Tarea

CLIENT_TIMEOUT = aiohttp.ClientTimeout(total=30)


async def _fetch(session, url, semaphore):
    async with semaphore:
        async with session.get(url) as resp:
            if "/login/" in str(resp.url):
                raise SesionExpiradaError("La sesión de Moodle expiró (la cookie ya no es válida).")
            tipo_contenido = resp.content_type or ''
            es_texto = tipo_contenido.startswith('text/') or 'html' in tipo_contenido or 'xml' in tipo_contenido
            if not es_texto:
                return f"<!-- No es una página HTML: content-type={tipo_contenido!r}, url={url} -->"
            try:
                return await resp.text()
            except UnicodeDecodeError:
                return await resp.text(errors='replace')


def _nombre_archivo(*partes):
    texto = "_".join(str(p) for p in partes if p)
    texto = re.sub(r"[^\w.-]+", "_", texto).strip("_")
    return f"{texto[:150]}.html"


def _tareas_filtradas_por_materia(ids, tipos=None):
    qs = Tarea.objects.filter(unidad__materia_id__in=ids)
    if tipos:
        qs = qs.filter(tipo__in=tipos)
    tareas_qs = qs.select_related('unidad__materia').order_by('unidad__materia_id', 'unidad_id')
    por_materia = {}
    for t in tareas_qs:
        materia = t.unidad.materia
        entrada = por_materia.setdefault(materia.id, {'asignatura': materia.moodle_nombre, 'tareas': {}})
        unidad_entrada = entrada['tareas'].setdefault(t.unidad_id, {'unidad': t.unidad.nombre, 'contenido': []})
        unidad_entrada['contenido'].append({'Titulo': t.titulo, 'url': t.url, 'tipo': t.tipo})
    return [
        {'asignatura': e['asignatura'], 'tareas': list(e['tareas'].values())}
        for e in por_materia.values()
    ]


async def _descargar_tareas(moodle, cursos, stop_event=None):
    semaphore = asyncio.Semaphore(5)
    paginas = {}
    cookies = moodle.session.cookies.get_dict()
    async with aiohttp.ClientSession(cookies=cookies, timeout=CLIENT_TIMEOUT) as session:
        for c in cursos:
            if stop_event is not None and stop_event.is_set():
                break
            course_url = c["url"]
            asignatura = c["asignatura"]
            paginas[_nombre_archivo(asignatura, "curso")] = await _fetch(session, course_url, semaphore)
            num_secciones = await detectar_num_secciones(session, course_url)
            for n in range(1, num_secciones + 1):
                if stop_event is not None and stop_event.is_set():
                    break
                paginas[_nombre_archivo(asignatura, "seccion", n)] = await _fetch(
                    session, f"{course_url}&section={n}", semaphore
                )
    return paginas


async def _descargar_detalle(moodle, tareas_filtradas, stop_event=None):
    semaphore = asyncio.Semaphore(5)
    paginas = {}
    cookies = moodle.session.cookies.get_dict()
    async with aiohttp.ClientSession(cookies=cookies, timeout=CLIENT_TIMEOUT) as session:
        for t in tareas_filtradas:
            if stop_event is not None and stop_event.is_set():
                break
            for t0 in t['tareas']:
                for t1 in t0['contenido']:
                    tipo = t1.get('tipo') or 'assign'
                    url = t1["url"] + "&action=editsubmission" if tipo == 'assign' else t1["url"]
                    nombre = _nombre_archivo(t["asignatura"], t0["unidad"], t1["Titulo"], tipo)
                    paginas[nombre] = await _fetch(session, url, semaphore)
    return paginas


async def _descargar_grading(moodle, tareas_filtradas, stop_event=None):
    semaphore = asyncio.Semaphore(5)
    paginas = {}
    cookies = moodle.session.cookies.get_dict()
    async with aiohttp.ClientSession(cookies=cookies, timeout=CLIENT_TIMEOUT) as session:
        for t in tareas_filtradas:
            if stop_event is not None and stop_event.is_set():
                break
            for t0 in t['tareas']:
                for t1 in t0['contenido']:
                    if "/assign/view" not in t1["url"]:
                        continue
                    url = t1["url"] + "&action=grading&perpage=100"
                    nombre = _nombre_archivo(t["asignatura"], t0["unidad"], t1["Titulo"], "planilla")
                    paginas[nombre] = await _fetch(session, url, semaphore)
    return paginas


async def _descargar_participantes(moodle, cursos, stop_event=None):
    semaphore = asyncio.Semaphore(5)
    paginas = {}
    cookies = moodle.session.cookies.get_dict()
    async with aiohttp.ClientSession(cookies=cookies, timeout=CLIENT_TIMEOUT) as session:
        for c in cursos:
            if stop_event is not None and stop_event.is_set():
                break
            m = re.search(r"[?&]id=(\d+)", c.get("url", ""))
            if not m:
                continue
            moodle_course_id = m.group(1)
            url = f"{moodle.base_url}/user/index.php?id={moodle_course_id}&perpage={PERPAGE_MINIMO}"
            nombre = _nombre_archivo(c.get("asignatura"), "participantes")
            paginas[nombre] = await _fetch(session, url, semaphore)
    return paginas


def _cursos_o_falla(ids):
    cursos = conexiondb.cargar_cursos_por_id(ids)
    if not cursos:
        raise ValueError(f'No se encontró ninguna Materia con esos ids: {ids}')
    return cursos


def _tareas_o_falla(ids, tipos=None):
    tareas_filtradas = _tareas_filtradas_por_materia(ids, tipos=tipos)
    if not tareas_filtradas:
        detalle_tipos = f' (tipo {", ".join(tipos)})' if tipos else ''
        raise ValueError(
            f'No se encontraron tareas{detalle_tipos} importadas para los cursos '
            'seleccionados. Corré primero "1. Extraer, asignar e importar tareas" para '
            'esos mismos cursos.'
        )
    return tareas_filtradas


def descargar_html_tareas(ids, cookie=None, stop_event=None):
    cursos = _cursos_o_falla(ids)
    moodle = MoodleSession(cookie=cookie)
    return asyncio.run(_descargar_tareas(moodle, cursos, stop_event))


def descargar_html_detalle(ids, cookie=None, stop_event=None):
    tareas_filtradas = _tareas_o_falla(ids)
    moodle = MoodleSession(cookie=cookie)
    return asyncio.run(_descargar_detalle(moodle, tareas_filtradas, stop_event))


def descargar_html_estudiantes(ids, cookie=None, stop_event=None):
    tareas_filtradas = _tareas_o_falla(ids, tipos=['assign'])
    moodle = MoodleSession(cookie=cookie)
    return asyncio.run(_descargar_grading(moodle, tareas_filtradas, stop_event))


def descargar_html_ultimo_acceso(ids, cookie=None, stop_event=None):
    cursos = _cursos_o_falla(ids)
    moodle = MoodleSession(cookie=cookie)
    return asyncio.run(_descargar_participantes(moodle, cursos, stop_event))
