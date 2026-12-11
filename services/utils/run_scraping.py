import asyncio

from scraping.scrapers.cursos import obtener_cursos
from scraping.scrapers.tareas import obtener_tareas_async
from scraping.scrapers.detalles import obtener_detalle_tarea_async
from scraping.scrapers.calificaciones import obtener_calificaciones_async
from scraping.scrapers.profesores import obtener_profesores_async
from scraping.scrapers.detallesprofesores import obtener_tareas_docente_async
from scraping.scrapers.participantes import obtener_participantes_async, PERPAGE_MINIMO
from scraping.scrapers.materiales import obtener_materiales_async
from scraping.scrapers import html_crudo
from scraping.scrapers import texto_entrega
from scraping.scrapers.asignartareas import  auto_asignar_tareas
from scraping.scrapers.asignartareas import  mostrar_resumen_tareas
from scraping.scrapers.asignartareas import  generar_config_final
from scraping.scrapers.carreras import extraer_categorias
from scraping.scrapers.carreras import obtener_categorias
from scraping.scrapers.carreras import  cargar_todo
from scraping.scrapers.carreras import procesar_datos


from scraping.scrapers.session import MoodleSession



from services.data_utils import cargarjson, exportarjson
from services.utils import conexiondb
from gatfh import config
from data.models import Tarea, PesosCategorias

from services.utils.timing import medir_tiempo


class ConfiguracionIncompleta(ValueError):
    pass


MENSAJE_FALTAN_FECHAS = (
    'Faltan las fechas de tus parciales. Son fechas del Centralizador, no de Moodle: '
    'indicá en Configuración cuándo empieza y termina cada parcial, así cada tarea se '
    'asigna al parcial que contiene su fecha de cierre.'
)
MENSAJE_FALTAN_PESOS = (
    'Faltan los pesos de las categorías (Mi-Tek, E-Tek, Training, Design Lab, Examen). '
    'Guardalos en Configuración: con ellos se calcula la nota de cada parcial.'
)


def tiene_fechas_parciales(config_base):
    return any(r.get('inicio') and r.get('fin') for r in config_base.get('rangos_parciales', []))


def scraping():
    moodle = MoodleSession()
    moodle.get()

    print("Scrapping OK", moodle.sesskey)

@medir_tiempo
def getsession():
    moodle = MoodleSession()
    sesskey = moodle.get_sesskey()
    print("Scrapping OK", sesskey)

@medir_tiempo
def cursos():
    moodle = MoodleSession()
    cursos=obtener_cursos(moodle)
    print("Cursos OK",cursos)
    return cursos

def tareas(ids, cookie=None, stop_event=None, profesor_id=None):
    if not ids:
        raise ValueError('Debes indicar al menos un id de curso (Materia.id) para extraer sus tareas.')

    cursos = conexiondb.cargar_cursos_por_id(ids)
    print("Cursos a extraer:", cursos)
    if not cursos:
        raise ValueError(f'No se encontró ninguna Materia con esos ids: {ids}')

    moodle = MoodleSession(cookie=cookie)

    tareas_guardadas = cargarjson.cargar_tareas()
    marcador = next((t for t in tareas_guardadas if 'profesor' in t), None)
    entradas_previas = [t for t in tareas_guardadas if 'asignatura' in t]
    if marcador is not None and marcador.get('profesor') != profesor_id:
        print(f"Tareas guardadas pertenecen a otro profesor ({marcador.get('profesor')}); se descartan.")
        entradas_previas = []

    asignaturas_seleccionadas = {c.get('asignatura') for c in cursos}
    tareas_previas = [
        t for t in entradas_previas
        if t.get('asignatura') not in asignaturas_seleccionadas
    ]

    tareas_nuevas = asyncio.run(
        obtener_tareas_async(moodle, cursos, stop_event)
    )
    detenido = stop_event is not None and stop_event.is_set()

    exportarjson.save_tareas([{'profesor': profesor_id}] + tareas_previas + tareas_nuevas)

    print("Tareas OK", tareas_nuevas)
    return tareas_nuevas, detenido

def detalle_tarea(ids, cookie=None, stop_event=None):
    _cursos_seleccionados_o_falla(ids, 'extraer el detalle de sus tareas')

    tareas_qs = (
        Tarea.objects.filter(tipo='assign', unidad__materia_id__in=ids)
        .select_related('unidad__materia')
        .order_by('unidad__materia_id', 'unidad_id')
    )
    if not tareas_qs.exists():
        raise ValueError(
            'No se encontraron tareas (tipo assign) importadas para los cursos '
            'seleccionados. Corré primero "1. Extraer, asignar e importar tareas" para '
            'esos mismos cursos.'
        )

    por_materia = {}
    for t in tareas_qs:
        materia = t.unidad.materia
        entrada = por_materia.setdefault(materia.id, {'asignatura': materia.moodle_nombre, 'tareas': {}})
        unidad_entrada = entrada['tareas'].setdefault(t.unidad_id, {'unidad': t.unidad.nombre, 'contenido': []})
        unidad_entrada['contenido'].append({'id': t.moodle_id, 'Titulo': t.titulo, 'url': t.url})

    tareas_filtradas = [
        {'asignatura': entrada['asignatura'], 'tareas': list(entrada['tareas'].values())}
        for entrada in por_materia.values()
    ]

    moodle = MoodleSession(cookie=cookie)
    detalle = asyncio.run(
        obtener_detalle_tarea_async(moodle, tareas_filtradas, stop_event)
    )
    detenido = stop_event is not None and stop_event.is_set()

    exportarjson.save_detalles(detalle)

    print("Detalles OK", detalle)
    return detalle, detenido

def calificacion_tarea():
    moodle = MoodleSession()
    tareas=cargarjson.cargar_tareas()

    calificacion = asyncio.run(
        obtener_calificaciones_async(moodle, tareas)
    )    
    print("Detalles OK",calificacion)
    return calificacion

@medir_tiempo
def profesores():
    moodle = MoodleSession()    
    cursos = cargarjson.cargar_cursos()
    profesores = asyncio.run(
        obtener_profesores_async(moodle,cursos)
    )    
    print("Profesores OK",profesores)
    return profesores

def _cursos_seleccionados_o_falla(ids, para_que):
    if not ids:
        raise ValueError(f'Debes indicar al menos un id de curso (Materia.id) para {para_que}.')
    cursos = conexiondb.cargar_cursos_por_id(ids)
    print("Cursos seleccionados:", cursos)
    if not cursos:
        raise ValueError(f'No se encontró ninguna Materia con esos ids: {ids}')
    return cursos


def estudiantes(ids, cookie=None, stop_event=None, profesor_id=None):
    if not PesosCategorias.objects.filter(profesor_id=profesor_id).exists():
        raise ConfiguracionIncompleta(MENSAJE_FALTAN_PESOS)

    _cursos_seleccionados_o_falla(ids, 'extraer sus estudiantes')

    tareas_por_materia = {}
    ids_tareas_seleccionadas = set()
    tareas_qs = (
        Tarea.objects.filter(tipo='assign', unidad__materia_id__in=ids)
        .select_related('unidad__materia')
        .order_by('unidad__materia_id', 'unidad_id')
    )
    for t in tareas_qs:
        materia = t.unidad.materia
        curso_entry = tareas_por_materia.setdefault(
            materia.id, {'asignatura': materia.moodle_nombre, 'tareas': {}}
        )
        unidad_entry = curso_entry['tareas'].setdefault(t.unidad_id, {'unidad': t.unidad.nombre, 'contenido': []})
        unidad_entry['contenido'].append({'url': t.url, 'Titulo': t.titulo})
        ids_tareas_seleccionadas.add(str(t.moodle_id))

    tareas_filtradas = [
        {'asignatura': entry['asignatura'], 'tareas': list(entry['tareas'].values())}
        for entry in tareas_por_materia.values()
    ]
    if not tareas_filtradas:
        raise ValueError(
            'No se encontraron tareas (tipo assign) importadas para los cursos seleccionados. '
            'Corré primero "Extraer tareas del curso" y "Importar tareas" para esos mismos ids.'
        )

    moodle = MoodleSession(cookie=cookie)
    estudiantes_resultado = []
    detenido = False

    for curso in tareas_filtradas:
        if stop_event is not None and stop_event.is_set():
            detenido = True
            break
        if stop_event is not None:
            stop_event.set_paso(f"Extrayendo estudiantes de la materia: {curso['asignatura']}")
        curso_estudiantes = asyncio.run(
            obtener_tareas_docente_async(moodle, [curso], stop_event)
        )
        estudiantes_resultado.extend(curso_estudiantes)

    estudiantes_guardados = cargarjson.cargar_estudiantes()
    marcador = next((e for e in estudiantes_guardados if 'profesor' in e), None)
    entradas_previas = [e for e in estudiantes_guardados if 'id' in e]
    if marcador is not None and marcador.get('profesor') != profesor_id:
        print(f"Estudiantes guardados pertenecen a otro profesor ({marcador.get('profesor')}); se descartan.")
        entradas_previas = []
    estudiantes_previos = [
        e for e in entradas_previas
        if str(e.get('id')) not in ids_tareas_seleccionadas
    ]

    exportarjson.save_estudiantes([{'profesor': profesor_id}] + estudiantes_previos + estudiantes_resultado)

    print("Estudiantes OK", estudiantes_resultado)
    return estudiantes_resultado, detenido


def participantes(ids, cookie=None, stop_event=None, perpage=PERPAGE_MINIMO):
    if not ids:
        raise ValueError('Debes indicar al menos un id de curso (Materia.id) para extraer sus participantes.')

    cursos = conexiondb.cargar_cursos_por_id(ids)
    print(f"[participantes] ids solicitados: {ids} -> {len(cursos)} curso(s) resueltos en BD, perpage={perpage}")
    for c in cursos:
        print(f"[participantes]   Materia.id={c.get('id')} | {c.get('asignatura')} | {c.get('url')}")
    if not cursos:
        raise ValueError(f'No se encontró ninguna Materia con esos ids: {ids}')

    moodle = MoodleSession(cookie=cookie)
    resultado = asyncio.run(
        obtener_participantes_async(moodle, cursos, stop_event, perpage)
    )
    detenido = stop_event is not None and stop_event.is_set()

    exportarjson.save_participantes(resultado)

    print(f"[participantes] OK: {len(resultado)} registro(s) guardados en {config.JSON_PARTICIPANTES}")
    return resultado, detenido


def materiales(ids, cookie=None, stop_event=None):
    _cursos_seleccionados_o_falla(ids, 'extraer su material de apoyo')

    tareas_qs = (
        Tarea.objects.filter(tipo='url', unidad__materia_id__in=ids)
        .exclude(url='')
    )
    tareas = [{'moodle_id': t.moodle_id, 'url': t.url} for t in tareas_qs]
    if not tareas:
        raise ValueError(
            'No se encontraron materiales (tipo url) importados para los cursos '
            'seleccionados. Corré primero "1. Extraer, asignar e importar tareas" para '
            'esos mismos cursos.'
        )

    moodle = MoodleSession(cookie=cookie)
    resultado = asyncio.run(obtener_materiales_async(moodle, tareas, stop_event))
    detenido = stop_event is not None and stop_event.is_set()

    exportarjson.save_materiales(resultado)

    print(f"[materiales] OK: {len(resultado)} registro(s) guardados en {config.JSON_MATERIALES}")
    return resultado, detenido



def descargar_html_tareas(ids, cookie=None, stop_event=None):
    return html_crudo.descargar_html_tareas(ids, cookie=cookie, stop_event=stop_event)


def descargar_html_detalle(ids, cookie=None, stop_event=None):
    return html_crudo.descargar_html_detalle(ids, cookie=cookie, stop_event=stop_event)


def descargar_html_estudiantes(ids, cookie=None, stop_event=None):
    paginas = html_crudo.descargar_html_estudiantes(ids, cookie=cookie, stop_event=stop_event)
    paginas.update(
        asyncio.run(
            texto_entrega.descargar_paginas_completas(
                MoodleSession(cookie=cookie), paginas, stop_event=stop_event
            )
        )
    )
    return paginas


def descargar_html_ultimo_acceso(ids, cookie=None, stop_event=None):
    return html_crudo.descargar_html_ultimo_acceso(ids, cookie=cookie, stop_event=stop_event)


def asignacion_tareas(ids=None, config_base=None):
    if not ids:
        raise ValueError('Debes indicar al menos un id de curso (Materia.id) para asignar sus tareas.')
    if config_base is None:
        config_base = cargarjson.cargar_fechas()

    rangos_parciales = config_base.get('rangos_parciales', [])
    if not tiene_fechas_parciales(config_base):
        raise ConfiguracionIncompleta(MENSAJE_FALTAN_FECHAS)

    tareas_qs = Tarea.objects.filter(
        tipo='assign', unidad__materia_id__in=ids
    ).select_related('unidad__materia')
    warning = None

    tareas = [
        {
            'id': t.moodle_id,
            'titulo': t.titulo,
            'cierre': t.cierre,
            'curso_id': t.unidad.materia_id,
            'asignatura': t.unidad.materia.moodle_nombre,
        }
        for t in tareas_qs
    ]
    if not tareas:
        warning = 'No se encontraron tareas (tipo assign) importadas para esos cursos en la base de datos.'

    print("Tareas a asignar:", tareas)

    asignacion = auto_asignar_tareas(tareas, rangos_parciales)
    asignacion_ordenados = mostrar_resumen_tareas(asignacion)
    config_final, errores = generar_config_final(asignacion_ordenados, config_base)
    exportarjson.save_asignacion(config_final)

    print("Asignación OK", config_final)
    return asignacion, errores, warning

@medir_tiempo
def run_obtener_categorias(cookie=None):
    moodle = MoodleSession(cookie=cookie)
    pagina = obtener_categorias(moodle)
    categorias = extraer_categorias(pagina)
    exportarjson.save_categorias(categorias)
    print("Categorias OK:", categorias)
    return categorias

@medir_tiempo
def obtener_carreras(cookie=None):
    categorias = cargarjson.cargar_categorias()
    moodle = MoodleSession(cookie=cookie)
    carreras_html = cargar_todo(moodle, categorias)
    exportarjson.save_carreras(carreras_html)
    print("Carreras OK:", len(carreras_html), "categoria(s) con HTML")
    return carreras_html

@medir_tiempo
def obtener_Linkcarreras():
    carreras_html = cargarjson.cargar_carreras()
    linkcarreras = procesar_datos(carreras_html)
    exportarjson.save_Linkcarreras(linkcarreras)
    print("Linkcarreras OK:", linkcarreras)
    return linkcarreras


def extraer_carreras_completo(cookie=None, stop_event=None):
    categorias = run_obtener_categorias(cookie=cookie)
    carreras_html = obtener_carreras(cookie=cookie)
    linkcarreras = obtener_Linkcarreras()
    return categorias, carreras_html, linkcarreras


    
