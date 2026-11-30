import traceback
import os
import re
import io
import secrets
import zipfile
import json
import requests
from datetime import datetime, timezone, date
from io import BytesIO, StringIO
from django.core.management import call_command

from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import render, redirect
from django.urls import reverse
from django.utils import translation
from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_protect
from urllib.parse import urlencode

from gatfh import config
from services.utils import run_scraping
from services.data_utils.import_to_db import (
    import_tareas_from_json, import_asignacion_from_json,
    import_participantes_a_accesos, import_materiales_from_json,
)
from services.data_utils.import_estudiantes_to_db import import_estudiantes_from_json
from services.extraccion.trasformar import extraer_transformar
from services.imports.facultades import importar_facultades
from services.imports.carreras import importar_carreras
from services.imports.niveles import importar_niveles
from services.imports.profesores import importar_profesores
from services.imports.materias import importar_materias
from services.imports.detalles_tareas import importar_detalles_tareas
from services.utils import extraction_lock, reportes
from services.ml import features
from services.utils.reportes import datos_reporte_acceso, datos_reporte_contenido, generar_excel_reporte, generar_pdf_reporte

REPORTES_DISPONIBLES = ('acceso', 'tareas', 'material')
from data.models import (
    Materia, Profesor, Estudiante, Tarea, Unidad, Entrega, FechasParciales, PesosCategorias, AccesoCurso,
    ArchivoEntrega, ArchivoTarea, asegurar_config_tareas_default, ConfiguracionInstitucional,
    PrediccionRiesgo, _rango_parcial_default, RestablecimientoContrasena,
)
from data.cookie_crypto import cifrar_cookie, descifrar_cookie
from data.roles import (
    es_administrador, requiere_rol, materias_visibles, materias_visibles_decano, get_rol,
    get_or_crear_visitante_compartido,
)
from data.models import PerfilUsuario, Facultad, Carrera, NOMBRE_FACULTAD_IMPORTADAS
from django.utils import timezone as dj_timezone

from collections import Counter
from django.db.models import Count, Q
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation

ROLES_STAFF = (PerfilUsuario.ADMINISTRADOR, PerfilUsuario.DECANO, PerfilUsuario.DOCENTE)
ROLES_GESTION = (PerfilUsuario.ADMINISTRADOR, PerfilUsuario.DECANO)


def extension_version():
    """Lee la version actual de chrome_extension/manifest.json, para mostrarla en
    Configuración y - mas importante - para usarla como cache-buster (?v=X.Y.Z) en el link
    de descarga del .zip. Sin esto, el navegador puede seguir sirviendo una copia vieja del
    .zip cacheada de una descarga anterior, aunque el archivo en el servidor ya haya
    cambiado (fue justo lo que paso el 2026-10-22: el .zip del servidor ya estaba
    actualizado, pero Chrome seguia devolviendo la version cacheada de la misma URL)."""
    from django.conf import settings
    ruta = settings.BASE_DIR / 'chrome_extension' / 'manifest.json'
    try:
        with open(ruta, encoding='utf-8') as f:
            return json.load(f).get('version', '0.0.0')
    except Exception:
        return '0.0.0'

MESES = {
    'enero': 1,
    'febrero': 2,
    'marzo': 3,
    'abril': 4,
    'mayo': 5,
    'junio': 6,
    'julio': 7,
    'agosto': 8,
    'septiembre': 9,
    'octubre': 10,
    'noviembre': 11,
    'diciembre': 12,
}

def load_courses():
    """Carga los cursos (Materia) desde Postgres en vez del JSON legado.

    El resto del dashboard (selección de cursos, filtrado de tareas por
    asignatura) sigue trabajando con dicts {id, asignatura, url} para no
    tener que tocar el pipeline de scraping basado en cursos.json.
    """
    # BUG (encontrado 2026-11-07): esta funcion es la base del selector de cursos para
    # extraer (dashboard), y es anterior a Materia.activo (eliminacion logica) - nunca se le
    # agrego el filtro cuando se agrego esa funcion, asi que una materia inhabilitada seguia
    # apareciendo ahi para elegir, aunque ya no se vea en Materias/Estudiantes/Reportes.
    materias = Materia.objects.filter(activo=True).select_related('carrera').prefetch_related('profesores').order_by('nombre')

    # Estudiantes por materia (via AccesoCurso, el padron real de /user/index.php - ver
    # "3b. Extraer último acceso"), para el buscador. Son pocas filas (decenas, no miles)
    # asi que se resuelve siempre, sin volverlo condicional a si hay busqueda o no.
    estudiante_nombre_por_userid = dict(Estudiante.objects.values_list('moodle_userid', 'nombre'))
    estudiantes_por_materia = defaultdict(list)
    for materia_id, userid in AccesoCurso.objects.filter(
        rol__icontains='estudiante'
    ).values_list('materia_id', 'moodle_userid'):
        nombre = estudiante_nombre_por_userid.get(userid)
        if nombre:
            estudiantes_por_materia[materia_id].append(nombre)

    return [
        {
            'id': materia.id,
            'asignatura': materia.moodle_nombre,
            'nombre': materia.nombre,
            'url': materia.moodle_url,
            'carrera_id': materia.carrera_id,
            'carrera_nombre': materia.carrera.nombre if materia.carrera_id else '',
            'gestion': materia.gestion,
            'docentes': [p.nombre for p in materia.profesores.all()],
            'estudiantes': estudiantes_por_materia.get(materia.id, []),
        }
        for materia in materias
    ]


def get_current_profesor(request):
    if not request.user.is_authenticated:
        return None
    try:
        profesor = Profesor.objects.filter(user=request.user).first()
        if profesor:
            return profesor
    except Exception:
        return None

    # Compatibilidad con cuentas creadas antes de vincular Profesor.user:
    # se resuelve por nombre una unica vez y se deja el vinculo guardado.
    nombre_usuario = request.user.get_full_name() or request.user.username
    nombre_usuario = nombre_usuario.strip()
    if not nombre_usuario:
        return None
    try:
        profesor = Profesor.objects.filter(nombre__iexact=nombre_usuario, user__isnull=True).first()
        if not profesor:
            profesor = Profesor.objects.filter(nombre__icontains=nombre_usuario, user__isnull=True).first()
        if profesor:
            profesor.user = request.user
            profesor.save(update_fields=['user'])
            return profesor
    except Exception:
        return None

    # Un Administrador no tiene por qué ser un docente real dado de alta en Moodle, pero
    # igual necesita guardar SU cookie de Moodle para poder extraer datos (como cualquier
    # Decano/Docente) - si no hay ningún Profesor para vincularle, se le crea uno propio con
    # un moodle_id ficticio (negativo, mismo patrón que el de Visitante) solo para eso.
    if es_administrador(request.user):
        profesor, _ = Profesor.objects.get_or_create(
            user=request.user,
            defaults={
                'nombre': nombre_usuario,
                'moodle_id': -(10000 + request.user.id),
                'url': 'https://administrador.invalido/perfil-ficticio',
            },
        )
        return profesor

    return None


def register_view(request):
    message = None
    error = None
    nombres_profesores = list(
        Profesor.objects.exclude(nombre='').order_by('nombre').values_list('nombre', flat=True)
    )
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '').strip()
        password_confirmar = request.POST.get('password_confirmar', '').strip()
        if not username or not password or not password_confirmar:
            error = 'Todos los campos son obligatorios.'
        elif not Profesor.objects.filter(nombre__iexact=username).exists():
            error = 'El usuario debe coincidir con un docente registrado.'
        elif User.objects.filter(username__iexact=username).exists():
            error = 'Ya existe un usuario con ese nombre. Usa inicio de sesión.'
        elif password != password_confirmar:
            error = 'Las contraseñas no coinciden.'
        else:
            try:
                with translation.override('es'):
                    validate_password(password, user=User(username=username))
            except ValidationError as e:
                error = ' '.join(e.messages)

        if not error:
            user = User.objects.create_user(username=username)
            user.set_password(password)
            user.save()
            profesor = Profesor.objects.filter(nombre__iexact=username).first()
            if profesor:
                profesor.user = user
                profesor.save(update_fields=['user'])
            login(request, user)
            # La cookie de Moodle ya no se pide acá: se captura con la extensión
            # desde la pantalla de extracción, la primera vez que haga falta. Primero se
            # muestra la guía de uso, que empieza en Configuración.
            return redirect(url_guia_uso())
    context = {
        'message': message,
        'error': error,
        'nombres_profesores': json.dumps(nombres_profesores).replace('</', '<\\/'),
    }
    return render(request, 'web/register.html', context)


def login_view(request):
    # Sin esto, un usuario que ya tiene sesión iniciada (volvió a "/" o "/login/" sin
    # cerrar sesión) veía el formulario de login igual, con el sidebar de fondo ya
    # logueado detrás - confuso, y un submit ahí ni hacía falta.
    if request.user.is_authenticated:
        return redirect('resumen')
    error = None
    visitante_habilitado = ConfiguracionInstitucional.actual().visitante_habilitado
    nombres_profesores = json.dumps(
        list(Profesor.objects.exclude(nombre='').order_by('nombre').values_list('nombre', flat=True))
    ).replace('</', '<\\/')
    if request.method == 'POST':
        if request.POST.get('accion') == 'visitante':
            # No pide usuario/contraseña: si el admin lo habilito en Configuración, este
            # boton loguea directo a la cuenta compartida de solo lectura (ver
            # get_or_crear_visitante_compartido). Se revalida el flag aca tambien (no solo
            # ocultando el boton en el template) por si alguien arma el POST a mano.
            if not visitante_habilitado:
                error = 'El acceso de Visitante no está habilitado ahora mismo.'
            else:
                login(request, get_or_crear_visitante_compartido())
                return redirect('resumen')
        else:
            username = request.POST.get('username', '').strip()
            password = request.POST.get('password', '').strip()
            user = authenticate(request, username=username, password=password)
            # El chequeo de "coincide con un docente" es para el flujo de autoregistro
            # (ver register_view): ahí el username SE ELIGE igual al nombre del Profesor en
            # Moodle. Un Decano siempre nace de un Profesor que ya se autoregistró así
            # (gestionar_rol_docente exige profesor.user, nunca crea una cuenta nueva), asi
            # que su username siempre va a coincidir solo y no necesita esta excepcion. El
            # unico caso real que SI la necesita es el Administrador inicial, creado directo
            # (no autoregistrado) y sin ningun Profesor que pueda coincidirle.
            es_admin_sin_docente = PerfilUsuario.objects.filter(
                user=user, rol=PerfilUsuario.ADMINISTRADOR,
            ).exists() if user else False
            if user is None:
                error = 'Usuario o contraseña incorrectos.'
            elif not es_admin_sin_docente and not Profesor.objects.filter(nombre__iexact=username).exists():
                error = 'El usuario debe coincidir con un docente registrado.'
            else:
                login(request, user)
                if tour_pendiente(request):
                    return redirect(url_guia_uso())
                return redirect('resumen')
    return render(request, 'web/login.html', {
        'error': error,
        'visitante_habilitado': visitante_habilitado,
        'nombres_profesores': nombres_profesores,
    })


def url_guia_uso():
    return f"{reverse('configuracion')}?tour=1"


def tour_pendiente(request):
    """La guía de uso se muestra sola mientras el usuario no la haya terminado o cerrado.
    Solo para roles que pueden extraer (un Visitante no ve Configuración ni Extracción)."""
    if get_rol(request.user) not in ROLES_STAFF:
        return False
    profesor = get_current_profesor(request)
    return bool(profesor) and profesor.tour_visto_en is None


def contexto_tour(iniciar):
    """Datos para web/static/web/tour.js. `iniciar`: 'configuracion' (pasos 1-4),
    'extraccion' (pasos 5-10) o None (la página no arranca la guía)."""
    return {
        'iniciar': iniciar,
        'url_visto': reverse('tour_visto'),
        'url_extraccion': f"{reverse('dashboard')}?tour=extraccion",
        'url_configuracion': url_guia_uso(),
    }


@login_required
@require_http_methods(['POST'])
def tour_visto(request):
    """La guía se terminó o se cerró: no se vuelve a mostrar sola (sí desde el menú)."""
    profesor = get_current_profesor(request)
    if profesor:
        profesor.tour_visto_en = dj_timezone.now()
        profesor.save(update_fields=['tour_visto_en'])
    return JsonResponse({'ok': True})


def logout_view(request):
    # Borra la cookie de Moodle guardada en la base al cerrar sesión (la otra forma en la
    # que "vence", además de las 2 horas vía cookie_vigente()).
    profesor = get_current_profesor(request)
    if profesor and profesor.moodle_cookie_cifrada:
        profesor.borrar_cookie()
    logout(request)
    return redirect('login')


def normalize_asignatura(value):
    return str(value or '').strip().lower()


def filter_courses_by_role(request, courses, role='all'):
    current_profesor = get_current_profesor(request)

    # 'docente': Materia.profesores (M2M) ya liga de verdad al profesor logueado con sus
    # materias (via "Importar profesores"/"Importar materias"), independiente de Moodle.
    docente_materias = {
        normalize_asignatura(m)
        for m in current_profesor.materias.values_list('moodle_nombre', flat=True)
    } if current_profesor else set()

    # 'estudiante': antes era "cualquier materia sin profesor asignado en toda la BD",
    # sin ninguna relacion con el usuario logueado. Ahora usa AccesoCurso (padron real de
    # /user/index.php, ver "3b. Extraer último acceso" + "Importar último acceso"):
    # materias donde el moodle_userid de este profesor aparece con rol de estudiante.
    # Si todavia no se extrajo el "último acceso" de un curso, no va a aparecer aca hasta
    # que se corra esa extraccion - no es un bug, es que falta ese dato.
    estudiante_ids = set()
    if current_profesor and current_profesor.moodle_id:
        estudiante_ids = set(
            AccesoCurso.objects.filter(
                moodle_userid=current_profesor.moodle_id,
                rol__icontains='estudiante',
            ).values_list('materia_id', flat=True)
        )

    if role == 'docente':
        return [course for course in courses if normalize_asignatura(course.get('asignatura')) in docente_materias]
    if role == 'estudiante':
        return [course for course in courses if course.get('id') in estudiante_ids]

    # 'all': únicamente los cursos donde el usuario actual participa como
    # docente y/o como estudiante — no todas las materias de la base de datos.
    return [
        course for course in courses
        if normalize_asignatura(course.get('asignatura')) in docente_materias
        or course.get('id') in estudiante_ids
    ]


def tiene_cursos_como(request, rol_moodle):
    """Para mostrar/ocultar los pills Docente/Estudiante solo cuando aplican de verdad:
    ej. si todavía no se corrió "3. Extraer último acceso" para ningún curso propio,
    AccesoCurso no tiene filas para este profesor y el pill 'Estudiante' no debería
    aparecer (no es que el filtro esté roto, es que falta ese dato)."""
    current_profesor = get_current_profesor(request)
    if not current_profesor:
        return False
    if rol_moodle == 'docente':
        return current_profesor.materias.exists()
    if rol_moodle == 'estudiante':
        if not current_profesor.moodle_id:
            return False
        return AccesoCurso.objects.filter(
            moodle_userid=current_profesor.moodle_id,
            rol__icontains='estudiante',
        ).exists()
    return False


def parse_selected_course_ids(request):
    selected = request.POST.getlist('courses') if request.method == 'POST' else request.GET.getlist('courses')
    ids = []
    for value in selected:
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    return ids


def run_importar_tareas_web():
    """Importa tareas.json (ya extraido por 'Extraer tareas del curso') hacia Materia/
    Unidad/Tarea en la base de datos. Antes esto pasaba escondido dentro del boton
    'Normalizar' (ya eliminado, ver asignacion_tareas en run_scraping.py); ahora es su
    propio paso explicito, para poder correrlo de nuevo sin depender de normalizacion.json
    (que ademas nunca era la fuente real de esta importacion)."""
    import_result = import_tareas_from_json()
    return {
        'title': 'Tareas importadas a BD',
        'detail': f'Importación a la base de datos completada: {import_result}.',
        'count': None,
    }


def run_asignacion_web(selected_ids, profesor):
    """La asignacion en si vive en services/utils/run_scraping.py::asignacion_tareas() -
    mismo codigo que usa el comando CLI `extraer_asignacion`. La config de parciales/pesos
    es la del `profesor` logueado (Profesor.config_tareas, ver /configuracion/), no un
    archivo global compartido."""
    if profesor is None:
        raise ValueError(
            'Tu cuenta no está vinculada a ningún docente, así que no tiene fechas de '
            'parciales ni pesos propios. Iniciá sesión con un usuario que coincida con un '
            'docente registrado.'
        )
    config_base = config_tareas_de(profesor)
    asignaciones, errores, warning = run_scraping.asignacion_tareas(selected_ids, config_base=config_base)

    result = {
        'title': 'Asignación',
        'detail': f'Asignación generada: {len(asignaciones)} tareas procesadas. Errores: {len(errores)}.',
        'count': len(asignaciones),
        'errors': len(errores),
    }

    if warning:
        result['warning'] = warning

    return result


def construir_asignacion_detalle(ids):
    """Arma, por parcial, la lista de tareas (tipo=assign) de los cursos seleccionados con
    su categoria actual - llena el modal de revision manual. Lee directo de Tarea (BD), no
    de asignacion.json: asi siempre refleja lo que ya quedo en la base (el ultimo "G.
    Importar asignación" corrido) y queda scopeado al curso tildado, no a lo ultimo que
    haya en el archivo compartido. None si no hay cursos seleccionados o no tienen tareas
    importadas todavia."""
    if not ids:
        return None
    multiples_cursos = len(ids) > 1
    tareas_qs = (
        Tarea.objects.filter(tipo='assign', unidad__materia_id__in=ids)
        .select_related('unidad__materia')
        .order_by('unidad__materia__nombre', 'titulo')
    )

    por_parcial = defaultdict(list)
    for t in tareas_qs:
        titulo = f'{t.titulo} ({t.unidad.materia.nombre})' if multiples_cursos else t.titulo
        por_parcial[t.parcial or 0].append({
            'id': t.moodle_id, 'titulo': titulo, 'categoria': t.categoria, 'parcial': t.parcial,
        })

    if not por_parcial:
        return None

    parciales = []
    for numero in sorted(por_parcial.keys()):
        etiqueta = f'Parcial {numero}' if numero else 'Sin parcial asignado todavía'
        parciales.append({'numero': numero, 'etiqueta': etiqueta, 'tareas': por_parcial[numero]})
    return parciales


def run_guardar_asignacion_manual_web(post_data, ids):
    """Guarda las correcciones manuales de categoria y parcial directo en Tarea (BD) -
    reemplazo del viejo editar_tareas_interactivamente() por consola. El parcial lo pone
    por defecto la asignacion automatica (segun la fecha de cierre), pero ahora se puede
    corregir a mano acá para el caso puntual en que la fecha no alcance o esté mal. Al
    escribir directo en la base, ya no hace falta un paso de "Importar asignación"
    después - el cambio queda al toque."""
    if not ids:
        raise ValueError('Debes seleccionar al menos un curso para guardar su asignación.')

    PARCIALES_VALIDOS = {'1', '2', '3', '4'}

    tareas = Tarea.objects.filter(tipo='assign', unidad__materia_id__in=ids)
    cambios = 0
    for t in tareas:
        campos = []
        nueva_categoria = post_data.get(f'categoria_{t.moodle_id}')
        if nueva_categoria in CATEGORIAS_PESO and nueva_categoria != t.categoria:
            t.categoria = nueva_categoria
            campos.append('categoria')

        nuevo_parcial = post_data.get(f'parcial_{t.moodle_id}')
        if nuevo_parcial in PARCIALES_VALIDOS and int(nuevo_parcial) != t.parcial:
            t.parcial = int(nuevo_parcial)
            campos.append('parcial')

        if campos:
            t.save(update_fields=campos)
            cambios += 1

    return {
        'title': 'Asignación actualizada',
        'detail': f'{cambios} tarea(s) con categoría y/o parcial corregidos directamente en la base de datos.',
        'count': cambios,
    }


def run_importar_asignacion_web():
    """Importa asignacion.json (ya generado por 'Asignar tareas') hacia las columnas
    Tarea.categoria/Tarea.parcial. Paso separado a proposito: permite revisar el resultado
    de 'Asignar tareas' antes de confirmarlo en la base, igual que 'Importar tareas a BD'
    es un paso aparte de 'Extraer tareas del curso'."""
    import_result = import_asignacion_from_json()
    return {
        'title': 'Asignación importada a BD',
        'detail': f'Importación a la base de datos completada: {import_result}.',
        'count': None,
    }


def run_reasignar_automatico_web(selected_ids, profesor):
    """'Asignar automáticamente' del modal "Revisar asignación": recalcula categoría/
    parcial por fecha de cierre con la config de parciales ACTUAL (/configuracion/), sin
    volver a extraer de Moodle - antes, si esa config tenía una fecha mal puesta (ej. un
    año equivocado) y se corregía después, la única forma de aplicar la corrección era
    repetir "1." entero (otra vuelta completa por Moodle); esto solo relee Tarea (ya en la
    base) y reescribe categoria/parcial, igual que hace "1." en sus pasos finales pero sin
    la extracción pesada."""
    pasos = []
    resultado = run_asignacion_web(selected_ids, profesor)
    pasos.append(resultado['detail'])
    resultado = run_importar_asignacion_web()
    pasos.append(resultado['detail'])
    return {'title': 'Asignación recalculada', 'detail': ' | '.join(pasos), 'count': None}


def run_extraer_carreras_web(cookie, stop_event=None):
    """Paso 0, previo a la seleccion de cursos: recorre todas las facultades/categorias de
    Moodle y arma la jerarquia Facultad > Carrera > Nivel > Materia (+ profesor por materia)
    en linkcarreras.json. Sin esto el selector de cursos del dashboard esta vacio, porque
    `load_courses()` lee `Materia` desde Postgres, no desde JSON.

    La extraccion en si vive en services/utils/run_scraping.py::extraer_carreras_completo()
    - mismo codigo que usan los comandos CLI (extraer_carreras_completo, o los 3 pasos
    sueltos extraer_categorias/extraer_carreras/extraer_linkcarreras).

    No soporta cancelacion a mitad de camino (stop_event no se revisa dentro de
    `cargar_todo`): son ~7 facultades, bastante mas rapido que extraer tareas/estudiantes.
    """
    categorias, carreras_html, linkcarreras = run_scraping.extraer_carreras_completo(
        cookie=cookie, stop_event=stop_event
    )

    total_materias = sum(len(item.get('materias') or []) for item in linkcarreras)
    detalle = (
        f'Extracción de carreras completada: {len(categorias)} categoría(s) recorridas, '
        f'{len(linkcarreras)} carrera(s)/nivel(es) con {total_materias} materia(s) en total, '
        f'guardado en {config.JSON_LINKCARRERAS}. Todavía no se importó a la base de datos '
        f'(usar los botones de "Importar a la base de datos", en orden A → E).'
    )
    return {
        'title': 'Carreras extraídas',
        'detail': detalle,
        'count': len(linkcarreras),
    }


# Importadores de linkcarreras.json -> DB, en el orden del README (§3.1 paso 3):
# profesores va antes que materias porque materias enlaza cada Materia a su Profesor ya creado.
IMPORTADORES_CARRERAS = {
    'importar_facultades': ('facultades', importar_facultades),
    'importar_carreras': ('carreras', importar_carreras),
    'importar_niveles': ('niveles', importar_niveles),
    'importar_profesores': ('profesores', importar_profesores),
    'importar_materias': ('materias', importar_materias),
}


def run_importar_web(action):
    entidad, importador = IMPORTADORES_CARRERAS[action]
    resultado = importador()
    if isinstance(resultado, dict):
        # Por ahora solo importar_materias() devuelve esto (creadas + renombradas, ver su
        # docstring/comentarios): si una materia cambio de nombre en Moodle pero sigue
        # siendo el mismo curso (misma url), se avisa aca en vez de que quien corrio la
        # extraccion se entere despues por las dudas, viendo el nombre "cambiado solo" en
        # el listado y pensando que es un bug nuestro.
        count = resultado.get('creadas', 0)
        detail = (
            f'Importación de {entidad} desde {config.JSON_LINKCARRERAS} completada: '
            f'{count} creada(s).'
        )
        if resultado.get('renombradas'):
            detail += (
                f" {resultado['renombradas']} ya existía(n) y se actualizó su nombre/sigla "
                f"(Moodle les cambió el nombre al mismo curso, no son materias nuevas)."
            )
    else:
        count = resultado
        detail = (
            f'Importación de {entidad} desde {config.JSON_LINKCARRERAS} completada: '
            f'{count} procesadas.'
        )
    return {
        'title': f'Importación de {entidad}',
        'detail': detail,
        'count': count,
    }


def run_extraer_tareas_web(selected_ids, cookie, stop_event=None, profesor=None):
    """Primer paso real del pipeline (antes de Normalizar): entra a cada curso seleccionado
    y trae todas las tareas de todas sus secciones, sin discriminar tipo. Llama a Moodle de
    verdad, por eso pasa por el candado de extraction_lock en la vista `dashboard`, igual que
    `run_estudiantes_web`.

    La extraccion en si vive en services/utils/run_scraping.py::tareas() - es el mismo
    codigo que usa el comando CLI `extraer_tareas`, para que un print() puesto ahi se vea
    sin importar si se dispara desde el boton o desde la consola.

    `profesor`: Profesor del usuario logueado (get_current_profesor), para que tareas.json
    sepa a quien pertenecen los datos guardados - ver el docstring de run_scraping.tareas."""
    if not selected_ids:
        raise ValueError('Debes seleccionar al menos un curso para extraer sus tareas.')

    profesor_id = profesor.id if profesor is not None else None
    tareas_nuevas, detenido = run_scraping.tareas(
        selected_ids, cookie=cookie, stop_event=stop_event, profesor_id=profesor_id
    )

    detalle = (
        f'Extracción de tareas completada: {len(tareas_nuevas)} curso(s) procesados, '
        f'guardados en {config.JSON_TAREAS}.'
    )
    if detenido:
        detalle = f'Extracción detenida manualmente. Resultados parciales: {detalle}'
    return {
        'title': 'Tareas extraídas',
        'detail': detalle,
        'count': len(tareas_nuevas),
        'detenido': detenido,
    }


def run_estudiantes_web(selected_ids, cookie, stop_event=None, profesor=None):
    """Segundo paso que llama a Moodle de verdad: entra a cada tarea ya extraida por
    `run_extraer_tareas_web` y trae los datos de entrega/calificacion de los estudiantes.
    Tambien pasa por el candado de extraction_lock en la vista `dashboard`.

    La extraccion en si vive en services/utils/run_scraping.py::estudiantes() - mismo
    codigo que usa el comando CLI `extraer_estudiantes`.

    `profesor`: Profesor del usuario logueado. estudiantes() exige que tenga
    PesosCategorias guardado (candado de validacion previa, ver su docstring); si no hay
    profesor o no tiene pesos, falla ahi con un mensaje claro antes de llamar a Moodle."""
    if not selected_ids:
        raise ValueError('Debes seleccionar al menos un curso para extraer estudiantes.')

    profesor_id = profesor.id if profesor is not None else None
    estudiantes, detenido = run_scraping.estudiantes(
        selected_ids, cookie=cookie, stop_event=stop_event, profesor_id=profesor_id
    )

    detalle = (
        f'Extracción de estudiantes completada: {len(estudiantes)} registros guardados en '
        f'{config.JSON_ESTUDIANTES}. Todavía no se importó a la base de datos, para eso usá '
        f'"Importar estudiantes".'
    )
    if detenido:
        detalle = f'Extracción detenida manualmente. Resultados parciales: {detalle}'
    return {
        'title': 'Estudiantes',
        'detail': detalle,
        'count': len(estudiantes),
        'detenido': detenido,
    }


def run_importar_estudiantes_web():
    """Importa estudiantes.json (ya extraido por 'Extraer estudiantes') hacia Estudiante/
    Entrega en la base de datos, parseando nota/nota_maxima desde calificacion_final (ver
    import_estudiantes_to_db.parsear_calificacion_final). Paso separado a proposito, mismo
    criterio que 'Importar tareas'/'Importar asignación'."""
    import_result = import_estudiantes_from_json()
    return {
        'title': 'Estudiantes importados a BD',
        'detail': f'Importación a la base de datos completada: {import_result}.',
        'count': None,
    }


def run_participantes_web(selected_ids, cookie, stop_event=None):
    """Tercer llamado real a Moodle: trae el padron de inscritos (estudiantes Y profesores)
    de /user/index.php?id=<curso>, con su ultimo acceso - a diferencia de `estudiantes`, que
    solo ve a quien entrego algo, esto trae a todos los inscritos. Pasa por el mismo candado
    de extraction_lock que extraer_tareas/estudiantes en la vista `dashboard`.

    La extraccion en si vive en services/utils/run_scraping.py::participantes()."""
    if not selected_ids:
        raise ValueError('Debes seleccionar al menos un curso para extraer sus participantes.')

    resultado, detenido = run_scraping.participantes(selected_ids, cookie=cookie, stop_event=stop_event)

    detalle = (
        f'Extracción de participantes completada: {len(resultado)} registro(s) guardados en '
        f'{config.JSON_PARTICIPANTES}. Todavía no se importó a la base de datos, para eso usá '
        f'los botones de importación de participantes.'
    )
    if detenido:
        detalle = f'Extracción detenida manualmente. Resultados parciales: {detalle}'
    return {
        'title': 'Último acceso extraído',
        'detail': detalle,
        'count': len(resultado),
        'detenido': detenido,
    }


def run_importar_participantes_web():
    """Importa participantes.json (ya extraido por 'Extraer último acceso') hacia
    AccesoCurso, una fila por (materia, moodle_userid) que sirve tanto para estudiantes
    como para profesores (ver comentario en el modelo AccesoCurso)."""
    import_result = import_participantes_a_accesos()
    return {
        'title': 'Último acceso importado',
        'detail': f'Importación a la base de datos completada: {import_result}.',
        'count': None,
    }


@login_required
@requiere_rol(*ROLES_STAFF)
@require_http_methods(['POST'])
def descargar_excel(request):
    """Genera un Excel POR CADA curso seleccionado (ver generar_excel: antes era uno solo
    con todos los cursos mezclados, confuso al revisar con más de un curso tildado a la
    vez - decisión 2026-11-27) y lo devuelve directo como descarga, sin pasar por el disco
    del servidor. Un solo curso -> el .xlsx directo; más de uno -> todos juntos en un .zip
    (un archivo por materia adentro, nombrado con su sigla).

    Es un botón aparte del dispatcher de dashboard() (vía formaction en el template) porque
    una respuesta de archivo no encaja con el patrón Post-Redirect-Get del resto de
    acciones: acá, si todo sale bien, la respuesta ES el archivo, no un redirect."""
    role = request.POST.get('role', 'all')
    selected_ids = parse_selected_course_ids(request)
    try:
        if not selected_ids:
            raise ValueError('Debes seleccionar al menos un curso para generar el Excel.')
        profesor = get_current_profesor(request)
        resultados = extraer_transformar(selected_ids, profesor)
        if not resultados:
            raise ValueError(
                'No se encontraron estudiantes con entregas para los cursos seleccionados. '
                'Corré primero "Importar estudiantes" y "Importar asignación" para esos cursos.'
            )
    except Exception as exc:
        request.session['dashboard_flash'] = {'action_result': None, 'error': str(exc)}
        redirect_params = [('role', role)] + [('courses', cid) for cid in [str(c) for c in selected_ids]]
        return redirect(f"{reverse('dashboard')}?{urlencode(redirect_params)}")

    if len(resultados) == 1:
        materia, _cantidad, buffer = resultados[0]
        return FileResponse(
            buffer,
            as_attachment=True,
            filename=f'notas_{_nombre_archivo_materia(materia)}.xlsx',
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    zip_buffer = BytesIO()
    with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
        nombres_usados = set()
        for materia, _cantidad, buffer in resultados:
            nombre = f'notas_{_nombre_archivo_materia(materia)}.xlsx'
            # Dos materias pueden compartir sigla (paralelos) - si ya se usó ese nombre en
            # este zip, se desambigua con el id para no pisar un archivo con otro.
            if nombre in nombres_usados:
                nombre = f'notas_{_nombre_archivo_materia(materia)}_{materia.id}.xlsx'
            nombres_usados.add(nombre)
            zf.writestr(nombre, buffer.getvalue())
    zip_buffer.seek(0)

    return FileResponse(
        zip_buffer,
        as_attachment=True,
        filename=f'notas_{len(resultados)}_cursos.zip',
        content_type='application/zip',
    )


def _nombre_archivo_materia(materia):
    """Sigla saneada para usar en un nombre de archivo (o el nombre completo si la materia
    no tiene sigla cargada)."""
    base = materia.sigla or materia.nombre
    return re.sub(r'[^A-Za-z0-9]+', '-', base).strip('-') or f'materia_{materia.id}'


@login_required
@requiere_rol(*ROLES_STAFF)
@csrf_protect
@require_http_methods(['POST'])
def guardar_cookie_extension(request):
    """Recibe la cookie MoodleSession directo de la extensión (fetch JSON), ya
    confirmada por el usuario en el SweetAlert2 de la página - nunca pasa por un campo
    de texto visible. Se cifra (ver data/cookie_crypto.py) y se guarda asociada al
    profesor logueado, con la marca de tiempo que habilita la expiración perezosa de
    2 horas. También se deja en la sesión del navegador tal cual antes, para no tener
    que tocar ninguna de las funciones de extracción que ya leían de ahí."""
    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'ok': False, 'error': 'JSON inválido.'}, status=400)

    cookie_value = (data.get('cookie') or '').strip()
    if not cookie_value:
        return JsonResponse({'ok': False, 'error': 'La cookie recibida está vacía.'}, status=400)

    profesor = get_current_profesor(request)
    if not profesor:
        return JsonResponse(
            {'ok': False, 'error': 'No se encontró tu perfil de profesor para guardar la cookie.'},
            status=400,
        )

    profesor.moodle_cookie_cifrada = cifrar_cookie(request.user, cookie_value)
    profesor.moodle_cookie_guardada_en = dj_timezone.now()
    profesor.save(update_fields=['moodle_cookie_cifrada', 'moodle_cookie_guardada_en'])
    request.session['MoodleSession'] = cookie_value

    return JsonResponse({'ok': True})


@login_required
@requiere_rol(*ROLES_STAFF)
@require_http_methods(['GET'])
def progreso_extraccion(request):
    """Sondeado por JS cada 1-2s mientras un botón de extracción está corriendo, para
    mostrar un spinner con texto real ("Extrayendo tareas de la materia: X") sin tocar la
    arquitectura síncrona existente: la extracción sigue bloqueando al worker que la
    disparó, pero este endpoint lo atiende el OTRO worker de gunicorn libre (se corre con
    --workers 2, ver deploy/web/entrypoint.sh) - no hace falta nada async ni un job en
    segundo plano para esto."""
    candado = extraction_lock.current_lock()
    return JsonResponse({
        'en_curso': bool(candado),
        'paso_actual': candado.paso_actual if candado else '',
        'usuario': candado.usuario if candado else '',
    })


# Botones encadenados: antes había que apretar, en orden, "0. Extraer" y después A, B, C,
# D, E a mano (o "1. Extraer" -> F -> "2. Asignar" -> G, etc). Ahora cada botón hace toda
# su cadena de una sola vez - si un paso intermedio falla, se corta ahí (no sigue con datos
# a medio importar) y el mensaje dice hasta dónde llegó.

def importar_carreras_az(pasos):
    """Corre los importadores A-E en el orden del README, acumulando el detalle de cada
    paso en `pasos` (lista, mutada in-place) para que el mensaje de error diga hasta dónde
    llegó si alguno falla a mitad de camino."""
    for action in ('importar_facultades', 'importar_carreras', 'importar_niveles',
                   'importar_profesores', 'importar_materias'):
        try:
            resultado = run_importar_web(action)
            pasos.append(resultado['detail'])
        except Exception as exc:
            raise ValueError(
                f"Se detuvo en \"{action}\" después de completar: {' | '.join(pasos)}. Error: {exc}"
            ) from exc


def run_cargar_carreras_web(cookie, stop_event):
    """'0. Extraer carreras' + importadores A-E, en el orden del README. Solo lo dispara
    quien tiene rol Administrador (chequeado en la vista, antes de llamar a esto)."""
    pasos = []
    resultado = run_extraer_carreras_web(cookie, stop_event)
    pasos.append(resultado['detail'])
    importar_carreras_az(pasos)
    return {'title': 'Carreras extraídas e importadas', 'detail': ' | '.join(pasos), 'count': None}


def run_importar_carreras_completo_web():
    """Solo los importadores A-E, sin volver a tocar Moodle - para cuando ya se extrajo
    (linkcarreras.json ya está actualizado, ej. tras arreglar un bug de parseo) y alcanza
    con re-importar sin pagar de nuevo el costo de una extracción completa."""
    pasos = []
    importar_carreras_az(pasos)
    return {'title': 'Carreras importadas (sin re-extraer)', 'detail': ' | '.join(pasos), 'count': None}


def run_cargar_tareas_web(selected_ids, cookie, stop_event, profesor):
    """'1. Extraer tareas' -> 'F. Importar tareas' -> '2. Asignar tareas' ->
    'G. Importar asignación'. Si la extracción se detuvo a mano (botón "Detener
    extracción") o cualquier paso de la cadena falla, no sigue con los siguientes -
    importar/asignar sobre datos a medio traer ensuciaría la base."""
    pasos = []
    resultado = run_extraer_tareas_web(selected_ids, cookie, stop_event, profesor=profesor)
    pasos.append(resultado['detail'])
    if resultado.get('detenido'):
        return {'title': 'Tareas extraídas (detenido)', 'detail': ' | '.join(pasos), 'count': resultado['count']}

    try:
        resultado = run_importar_tareas_web()
        pasos.append(resultado['detail'])
        resultado = run_asignacion_web(selected_ids, profesor)
        pasos.append(resultado['detail'])
        resultado = run_importar_asignacion_web()
        pasos.append(resultado['detail'])
    except Exception as exc:
        raise ValueError(f"Se detuvo después de: {' | '.join(pasos)}. Error: {exc}") from exc

    return {
        'title': 'Tareas extraídas, asignadas e importadas',
        'detail': ' | '.join(pasos),
        'count': None,
    }


def run_cargar_estudiantes_web(selected_ids, cookie, stop_event, profesor):
    """'3. Extraer estudiantes' -> 'H. Importar estudiantes'."""
    pasos = []
    resultado = run_estudiantes_web(selected_ids, cookie, stop_event, profesor=profesor)
    pasos.append(resultado['detail'])
    if resultado.get('detenido'):
        return {'title': 'Estudiantes extraídos (detenido)', 'detail': ' | '.join(pasos), 'count': resultado['count']}

    try:
        resultado = run_importar_estudiantes_web()
        pasos.append(resultado['detail'])
    except Exception as exc:
        raise ValueError(f"Se detuvo después de: {' | '.join(pasos)}. Error: {exc}") from exc

    return {'title': 'Estudiantes extraídos e importados', 'detail': ' | '.join(pasos), 'count': None}


def run_cargar_ultimo_acceso_web(selected_ids, cookie, stop_event):
    """'3b. Extraer último acceso' -> 'I. Importar último acceso'."""
    pasos = []
    resultado = run_participantes_web(selected_ids, cookie, stop_event)
    pasos.append(resultado['detail'])
    if resultado.get('detenido'):
        return {'title': 'Último acceso extraído (detenido)', 'detail': ' | '.join(pasos), 'count': resultado['count']}

    try:
        resultado = run_importar_participantes_web()
        pasos.append(resultado['detail'])
    except Exception as exc:
        raise ValueError(f"Se detuvo después de: {' | '.join(pasos)}. Error: {exc}") from exc

    return {'title': 'Último acceso extraído e importado', 'detail': ' | '.join(pasos), 'count': None}


def run_extraer_detalle_web(selected_ids, cookie, stop_event=None):
    """Descripción + archivos adjuntos por el DOCENTE en cada tarea tipo 'assign' de los
    cursos seleccionados (ArchivoTarea) - separado de "1" a propósito: es otra vuelta
    completa por Moodle, una visita por tarea, mismo costo que "2. Extraer estudiantes".
    Solo tiene sentido después de que "1" ya haya importado esas tareas a la base - ver
    run_scraping.detalle_tarea(), que revienta con un mensaje claro si no encuentra
    ninguna."""
    if not selected_ids:
        raise ValueError('Debes seleccionar al menos un curso para extraer el detalle de sus tareas.')

    resultado, detenido = run_scraping.detalle_tarea(selected_ids, cookie=cookie, stop_event=stop_event)

    detalle = (
        f'Extracción de detalle de tareas completada: {len(resultado)} tarea(s) procesada(s), '
        f'guardadas en {config.JSON_DETALLES}.'
    )
    if detenido:
        detalle = f'Extracción detenida manualmente. Resultados parciales: {detalle}'
    return {
        'title': 'Detalle de tareas extraído',
        'detail': detalle,
        'count': len(resultado),
        'detenido': detenido,
    }


def run_importar_detalle_web():
    """Importa detalle.json (ya extraido por 'Extraer detalle de tareas') hacia
    Tarea.descripcion/url_entrega y ArchivoTarea (los archivos que subió el docente en la
    descripción)."""
    importar_detalles_tareas()
    return {
        'title': 'Detalle de tareas importado',
        'detail': 'Importación a la base de datos completada.',
        'count': None,
    }


def run_cargar_detalle_web(selected_ids, cookie, stop_event):
    """'2. Extraer detalle de tareas' -> 'Importar detalle' -> 'Extraer material de apoyo'
    -> 'Importar material de apoyo'. Antes el material de apoyo era un botón aparte ("4b."),
    pero visita Moodle tarea por tarea igual que el detalle, para los mismos cursos
    seleccionados - separarlo solo obligaba a correr dos extracciones completas donde una
    alcanza, así que queda fusionado en este único paso."""
    pasos = []
    resultado = run_extraer_detalle_web(selected_ids, cookie, stop_event)
    pasos.append(resultado['detail'])
    if resultado.get('detenido'):
        return {'title': 'Detalle de tareas extraído (detenido)', 'detail': ' | '.join(pasos), 'count': resultado['count']}

    try:
        resultado = run_importar_detalle_web()
        pasos.append(resultado['detail'])
    except Exception as exc:
        raise ValueError(f"Se detuvo después de: {' | '.join(pasos)}. Error: {exc}") from exc

    try:
        resultado = run_extraer_materiales_web(selected_ids, cookie, stop_event)
    except ValueError:
        # El curso seleccionado no tiene ninguna Tarea tipo 'url' (enlace/recurso/quiz) -
        # no es un error, algunos cursos son solo 'assign'. El detalle de arriba ya quedó
        # importado igual, así que no tiene sentido abortar todo el paso por esto.
        pasos.append('Sin material de apoyo (tipo url) para este curso - nada que extraer.')
        return {'title': 'Detalle de tareas extraído e importado', 'detail': ' | '.join(pasos), 'count': None}
    pasos.append(resultado['detail'])
    if resultado.get('detenido'):
        return {'title': 'Detalle y material de apoyo extraídos (detenido)', 'detail': ' | '.join(pasos), 'count': None}

    try:
        resultado = run_importar_materiales_web()
        pasos.append(resultado['detail'])
    except Exception as exc:
        raise ValueError(f"Se detuvo después de: {' | '.join(pasos)}. Error: {exc}") from exc

    return {'title': 'Detalle de tareas y material de apoyo extraídos e importados', 'detail': ' | '.join(pasos), 'count': None}


def run_extraer_materiales_web(selected_ids, cookie, stop_event=None):
    """Material de apoyo (Tarea.tipo='url') de los cursos seleccionados: el link externo
    que puso el docente, o su archivo propio cuando no hay link - ver
    scraping/scrapers/materiales.py. Otra vuelta completa por Moodle, mismo costo que "2."/
    "3.". Solo tiene sentido despues de que "1" ya haya importado esas tareas a la base."""
    if not selected_ids:
        raise ValueError('Debes seleccionar al menos un curso para extraer su material de apoyo.')

    resultado, detenido = run_scraping.materiales(selected_ids, cookie=cookie, stop_event=stop_event)

    detalle = (
        f'Extracción de material de apoyo completada: {len(resultado)} material(es) procesado(s), '
        f'guardados en {config.JSON_MATERIALES}.'
    )
    if detenido:
        detalle = f'Extracción detenida manualmente. Resultados parciales: {detalle}'
    return {
        'title': 'Material de apoyo extraído',
        'detail': detalle,
        'count': len(resultado),
        'detenido': detenido,
    }


def run_importar_materiales_web():
    """Importa materiales.json (ya extraido por 'Extraer material de apoyo') hacia
    Tarea.url_entrega (el link externo) o ArchivoTarea (su archivo propio)."""
    resultado = import_materiales_from_json()
    return {
        'title': 'Material de apoyo importado',
        'detail': f'Importación a la base de datos completada: {resultado}.',
        'count': None,
    }


def resolver_cookie_moodle(request):
    """Cookie de Moodle a usar para una extraccion: la de esta sesion del navegador, o
    (expiracion perezosa) la guardada en la base para este profesor si todavia esta
    vigente. Revienta con un mensaje claro si no hay ninguna - antes de tocar Moodle o el
    candado global, para no ocuparlo en vano."""
    cookie = request.session.get('MoodleSession')
    if not cookie:
        profesor_actual = get_current_profesor(request)
        if profesor_actual and profesor_actual.cookie_vigente():
            cookie = descifrar_cookie(request.user, profesor_actual.moodle_cookie_cifrada)
            if cookie:
                request.session['MoodleSession'] = cookie
    if not cookie:
        raise ValueError(
            'No hay ninguna cookie de Moodle guardada, o venció (dura 2 horas). '
            'Extraela de nuevo con el botón de cookie arriba antes de iniciar una extracción.'
        )
    return cookie


# "Descargar HTML" (solo Administrador, ver dashboard.html): en vez de extraer e importar,
# baja un .zip con las paginas de Moodle crudas que esa extraccion visitaria - pensado para
# cuando el parser falla y no se sabe como esta la pagina real en una cuenta/rol que nadie
# probo todavia (ver scraping/scrapers/html_crudo.py).
ACCIONES_DESCARGA_HTML = {
    'descargar_html_tareas': run_scraping.descargar_html_tareas,
    'descargar_html_detalle': run_scraping.descargar_html_detalle,
    'descargar_html_estudiantes': run_scraping.descargar_html_estudiantes,
    'descargar_html_ultimo_acceso': run_scraping.descargar_html_ultimo_acceso,
}


def responder_descarga_html(request, action, selected_ids):
    """Maneja las acciones de ACCIONES_DESCARGA_HTML por fuera del flujo normal de
    dashboard(): se dispara por fetch() (no es un submit nativo, ver dashboard.html) para
    que el spinner/overlay de siempre se pueda mostrar mientras se espera - igual que las
    acciones "cargar_*". La respuesta de exito es el .zip en si (content-type
    application/zip, el JS lo descarga armando un link temporal); un error se devuelve
    como JSON ({'error': ...}), que el JS distingue por el content-type de la respuesta."""
    try:
        if not es_administrador(request.user):
            raise ValueError('Solo una cuenta Administrador puede descargar el HTML crudo de una extracción.')
        if not selected_ids:
            raise ValueError('Debes seleccionar al menos un curso para descargar su HTML.')
        cookie = resolver_cookie_moodle(request)

        # Esto también llama a Moodle de verdad (como "cargar_tareas"/etc) - pasa por el
        # mismo candado global para que no corra en paralelo con una extracción real, ni con
        # otra descarga (bug reportado 2026-11-20: esta acción nunca tomaba el candado, así
        # que el estado de arriba seguía en "Libre" todo el tiempo mientras descargaba).
        job_id, aviso_candado_vencido = extraction_lock.try_acquire_lock(request.user.username)
        if job_id is None:
            candado = extraction_lock.current_lock()
            raise ValueError(
                f'Ya hay una extracción en curso (iniciada por {candado.usuario}). '
                'Esperá a que termine o cancelala vos mismo si es tuya, e intentá de nuevo.'
            )
        try:
            paginas = ACCIONES_DESCARGA_HTML[action](selected_ids, cookie=cookie)
        finally:
            extraction_lock.release_lock(job_id)

        if not paginas:
            raise ValueError('No se obtuvo ninguna página (sin cursos/tareas que coincidan con la selección).')

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
            for nombre, html in paginas.items():
                zf.writestr(nombre, html)
        buffer.seek(0)

        nombre_zip = f"{action.replace('descargar_html_', '')}_html_{dj_timezone.now():%Y%m%d_%H%M}.zip"
        respuesta = HttpResponse(buffer.getvalue(), content_type='application/zip')
        respuesta['Content-Disposition'] = f'attachment; filename="{nombre_zip}"'
        return respuesta
    except Exception as exc:
        traceback.print_exc()
        return JsonResponse({'error': str(exc)}, status=400)


def cursos_base_por_rol(request, role):
    """Set de cursos de partida para el selector de extracción, según el rol de
    PerfilUsuario - antes de aplicar los filtros de Carrera/Materia/búsqueda. Administrador
    ve todo; Decano ve su alcance asignado (+ lo que enseña como Docente, si también lo es
    - no es excluyente); Docente (y cualquier caso sin perfil) sigue el comportamiento de
    siempre, con los pills Todos/Estudiante/Docente (que solo tienen sentido para "qué
    cursos son MÍOS", no para un rol de supervisión como Decano/Administrador)."""
    rol_actual = get_rol(request.user)
    todos = load_courses()

    if rol_actual == PerfilUsuario.ADMINISTRADOR:
        return todos, False

    if rol_actual == PerfilUsuario.DECANO:
        # Unión de ids, no de querysets: materias_visibles_decano() usa .distinct() y Django
        # no deja combinar con `|` una consulta distinct con otra que no lo es (TypeError).
        ids_decano = set(materias_visibles_decano(request.user).values_list('id', flat=True))
        profesor_actual = get_current_profesor(request)
        if profesor_actual:
            # Mismo bug que load_courses(): profesor.materias (M2M directo) no pasa por
            # materias_visibles() ni por el filtro de arriba, asi que sin esto una materia
            # inhabilitada volvia a colarse para un Decano que tambien es Docente de algo.
            ids_decano |= set(profesor_actual.materias.filter(activo=True).values_list('id', flat=True))
        return [c for c in todos if c['id'] in ids_decano], False

    return filter_courses_by_role(request, todos, role), True


@login_required
@requiere_rol(*ROLES_STAFF)
@require_http_methods(['GET', 'POST'])
def dashboard(request):
    role = request.GET.get('role', request.POST.get('role', 'all'))
    carrera_dash = request.GET.get('carrera_dash', request.POST.get('carrera_dash', ''))
    materia_dash = request.GET.get('materia_dash', request.POST.get('materia_dash', ''))
    busqueda = (request.GET.get('q', request.POST.get('q', '')) or '').strip()

    courses, mostrar_pills = cursos_base_por_rol(request, role)
    mostrar_pill_docente = mostrar_pills and tiene_cursos_como(request, 'docente')
    mostrar_pill_estudiante = mostrar_pills and tiene_cursos_como(request, 'estudiante')
    # El pill "Estudiante" solo sirve si de verdad hay cursos propios como estudiante para
    # separar de los de docente - si no hay ninguno, todo el grupo de pills sobra (ya se ve
    # todo bajo "Todos" sin elegir nada).
    mostrar_pills = mostrar_pills and mostrar_pill_estudiante

    # Para los 2 dropdowns ("Carreras"/"Materias") se arman ANTES de aplicar sus propios
    # filtros, para que siempre muestren todas las opciones del alcance del usuario, no
    # solo la ya elegida.
    carreras_disponibles = sorted(
        {(c['carrera_id'], c['carrera_nombre']) for c in courses if c['carrera_id']},
        key=lambda par: par[1]
    )
    materias_disponibles = sorted(courses, key=lambda c: c['nombre'])

    if carrera_dash:
        courses = [c for c in courses if str(c['carrera_id']) == carrera_dash]
    if materia_dash:
        courses = [c for c in courses if str(c['id']) == materia_dash]
    if busqueda:
        q = busqueda.lower()
        courses = [
            c for c in courses
            if q in c['nombre'].lower()
            or q in c['carrera_nombre'].lower()
            or any(q in d.lower() for d in c['docentes'])
            or any(q in e.lower() for e in c['estudiantes'])
        ]

    # Ordenado por carrera para que el template pueda agruparlas con {% regroup %} (una
    # cuenta Administrador, o un Decano con una facultad entera asignada, puede tener
    # cientos de materias - como una sola grilla plana, antes había que scrollear sin fin
    # para encontrar una). {% regroup %} necesita la lista ya ordenada por esa clave.
    courses.sort(key=lambda c: (c['carrera_nombre'] or '', c['nombre']))

    selected_ids = parse_selected_course_ids(request)
    selected_ids_str = [str(cid) for cid in selected_ids]
    selected_count = len(selected_ids)
    action_result = None
    error = None
    error_link = None
    abrir_modal_asignacion = False

    if request.method == 'POST':
        action = request.POST.get('action')

        if action in ACCIONES_DESCARGA_HTML:
            # Submit nativo (no fetch/AJAX, ver dashboard.html): la respuesta de exito ES
            # el archivo, asi que se devuelve de una sin pasar por el resto de la vista.
            return responder_descarga_html(request, action, selected_ids)

        try:
            if action == 'importar_tareas':
                action_result = run_importar_tareas_web()
            elif action == 'asignacion':
                action_result = run_asignacion_web(selected_ids, get_current_profesor(request))
            elif action == 'importar_asignacion':
                action_result = run_importar_asignacion_web()
            elif action == 'ver_asignacion':
                # No corre nada: solo valida la seleccion y marca para reabrir el modal
                # despues del redirect - el contenido en si se arma mas abajo, en cada GET,
                # a partir de selected_ids (que el redirect conserva en la URL).
                if not selected_ids:
                    error = 'Debes seleccionar al menos un curso para revisar su asignación.'
                else:
                    abrir_modal_asignacion = True
            elif action == 'guardar_asignacion_manual':
                action_result = run_guardar_asignacion_manual_web(request.POST, selected_ids)
                abrir_modal_asignacion = True
            elif action == 'reasignar_automatico':
                if not selected_ids:
                    error = 'Debes seleccionar al menos un curso para reasignar.'
                else:
                    action_result = run_reasignar_automatico_web(selected_ids, get_current_profesor(request))
                    abrir_modal_asignacion = True
            elif action == 'importar_estudiantes':
                action_result = run_importar_estudiantes_web()
            elif action == 'importar_participantes':
                action_result = run_importar_participantes_web()
            elif action in ('cargar_carreras', 'cargar_tareas', 'cargar_detalle', 'cargar_estudiantes',
                             'cargar_ultimo_acceso', 'extraer_carreras', 'extraer_tareas',
                             'estudiantes', 'extraer_participantes'):
                # Unicas acciones que llaman a Moodle de verdad: pasan por el candado global
                # para que no arranquen dos extracciones de usuarios distintos en paralelo.
                # "cargar_carreras" ademas es la unica que solo puede disparar un Administrador
                # (toca Facultad/Carrera/Nivel/Profesor para TODO el sistema, no solo lo propio).
                if action == 'cargar_carreras' and not es_administrador(request.user):
                    raise ValueError('Solo una cuenta Administrador puede extraer e importar carreras.')
                if action == 'cargar_tareas':
                    # "1." asigna cada tarea a un parcial al final de la cadena: sin fechas
                    # de parciales fallaria recien despues de extraer todo el curso de
                    # Moodle (lo mas lento). Se valida antes de tocar Moodle o el candado.
                    profesor_actual = get_current_profesor(request)
                    if profesor_actual and not run_scraping.tiene_fechas_parciales(config_tareas_de(profesor_actual)):
                        raise run_scraping.ConfiguracionIncompleta(run_scraping.MENSAJE_FALTAN_FECHAS)
                cookie = resolver_cookie_moodle(request)
                if (
                    action not in ('cargar_carreras', 'extraer_carreras')
                    and len(selected_ids) != 1
                ):
                    # C11 (README): estas acciones llaman a Moodle de verdad, de forma
                    # sincrona dentro del request. Sin este limite, una seleccion grande
                    # encadenaba muchos requests secuenciales en un solo POST, con riesgo
                    # de WORKER TIMEOUT y, si se cortaba a la mitad, mezclando cursos de
                    # distintas corridas. La grilla de cursos sigue siendo multi-select
                    # (la necesitan "Generar Excel"/"Revisar asignación", que no llaman a
                    # Moodle); dashboard.html ya avisa antes de enviar si hay mas de uno
                    # tildado para estas acciones - esta es la validacion real del lado
                    # del servidor, por si llega un POST armado a mano con varios.
                    raise ValueError(
                        'Elegí un solo curso para esta acción (no se puede extraer de '
                        'Moodle más de uno a la vez).'
                    )
                job_id, aviso_candado_vencido = extraction_lock.try_acquire_lock(request.user.username)
                if job_id is None:
                    candado = extraction_lock.current_lock()
                    error = (
                        f'Ya hay una extracción en curso (iniciada por {candado.usuario}). '
                        'Esperá a que termine o cancelala vos mismo si es tuya, e intentá de nuevo.'
                    )
                else:
                    stop_event = extraction_lock.get_stop_event(job_id)
                    # Se guarda al hacer click, no recien al terminar: el usuario quiere ver
                    # cuándo arrancó su propia extracción, sea cual sea el resultado.
                    PerfilUsuario.objects.filter(user=request.user).update(ultima_extraccion=dj_timezone.now())
                    try:
                        profesor_actual = get_current_profesor(request)
                        if action in ('extraer_carreras', 'cargar_carreras'):
                            action_result = (
                                run_cargar_carreras_web(cookie, stop_event) if action == 'cargar_carreras'
                                else run_extraer_carreras_web(cookie, stop_event)
                            )
                        elif action in ('extraer_tareas', 'cargar_tareas'):
                            action_result = (
                                run_cargar_tareas_web(selected_ids, cookie, stop_event, profesor_actual)
                                if action == 'cargar_tareas'
                                else run_extraer_tareas_web(selected_ids, cookie, stop_event, profesor=profesor_actual)
                            )
                        elif action in ('extraer_participantes', 'cargar_ultimo_acceso'):
                            action_result = (
                                run_cargar_ultimo_acceso_web(selected_ids, cookie, stop_event)
                                if action == 'cargar_ultimo_acceso'
                                else run_participantes_web(selected_ids, cookie, stop_event)
                            )
                        elif action == 'cargar_detalle':
                            action_result = run_cargar_detalle_web(selected_ids, cookie, stop_event)
                        else:
                            action_result = (
                                run_cargar_estudiantes_web(selected_ids, cookie, stop_event, profesor_actual)
                                if action == 'cargar_estudiantes'
                                else run_estudiantes_web(selected_ids, cookie, stop_event, profesor=profesor_actual)
                            )
                        if aviso_candado_vencido:
                            action_result['warning'] = aviso_candado_vencido
                    finally:
                        extraction_lock.release_lock(job_id)
            elif action == 'importar_carreras_completo':
                # "Solo importar" del cuadro de confirmación de "0.": no toca Moodle, no
                # necesita cookie ni el candado - mismo gate de Administrador que
                # "cargar_carreras" porque también escribe Facultad/Carrera/Nivel/Profesor/
                # Materia para todo el sistema.
                if not es_administrador(request.user):
                    raise ValueError('Solo una cuenta Administrador puede importar carreras.')
                action_result = run_importar_carreras_completo_web()
            elif action in IMPORTADORES_CARRERAS:
                action_result = run_importar_web(action)
            else:
                error = 'Acción desconocida.'
        except Exception as exc:
            error_str = str(exc)
            # Antes, un error de cookie/sesión redirigía a una pantalla aparte para
            # "recuperar" pegando una cookie nueva y reintentar. Ya no: cualquier error
            # durante una extracción la detiene del todo (el candado ya se libera en el
            # finally de arriba) y se muestra acá mismo, como cualquier otro error - nada
            # de intentar seguir a mitad de camino.
            # Puede llegar envuelta por run_cargar_*_web ("Se detuvo después de: ...");
            # se muestra el mensaje original, que es el que explica qué falta.
            falta_config = next(
                (e for e in (exc, exc.__cause__) if isinstance(e, run_scraping.ConfiguracionIncompleta)),
                None,
            )
            if falta_config:
                error_str = str(falta_config)
                error_link = {'url': reverse('configuracion'), 'texto': 'Ir a Configuración'}
            elif any(word in error_str.lower() for word in ['cookie', 'sesión', 'session', 'autenticación', 'moodlesession']):
                error_str = f"Sesión expirada: {error_str}"
            error = error_str
            traceback.print_exc()

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            # Pedido por fetch() desde JS (los botones "cargar_*" de extracción, y también
            # "ver_asignacion"/"guardar_asignacion_manual", ver dashboard.html): nada de
            # Post-Redirect-Get ni de mover al usuario de donde está - se devuelve el
            # resultado tal cual y la página lo muestra en el lugar (SweetAlert2 + el
            # contenido del modal de asignación armado en JS), sin recargar ni perder la
            # selección de cursos, el scroll, ni los listeners ya enganchados a la página
            # (una recarga completa los perdía - bug encontrado 2026-10-29).
            respuesta = {
                'action_result': action_result,
                'error': error,
                'error_link': error_link,
                'abrir_modal_asignacion': bool(abrir_modal_asignacion and not error),
            }
            if abrir_modal_asignacion and not error:
                respuesta['asignacion_detalle'] = construir_asignacion_detalle(selected_ids)
                respuesta['categorias_peso'] = [
                    {'key': cat, 'label': CATEGORIA_LABELS[cat]} for cat in CATEGORIAS_PESO
                ]
            return JsonResponse(respuesta)

        # Post-Redirect-Get: sin esto, la ultima peticion del navegador queda como el POST
        # de la accion. Si el usuario recarga (F5) y confirma "reenviar formulario", el
        # navegador repite ese POST tal cual - re-disparando la misma accion, scraping real
        # incluido (extraction_lock no protege esto: ya se libero para cuando se llega a
        # refrescar). El resultado/error se guarda un instante en sesion ("flash") y se
        # consume en el GET de abajo, para poder mostrarlo despues del redirect.
        request.session['dashboard_flash'] = {'action_result': action_result, 'error': error, 'error_link': error_link}
        redirect_params = [('role', role)] + [('courses', cid) for cid in selected_ids_str]
        if carrera_dash:
            redirect_params.append(('carrera_dash', carrera_dash))
        if materia_dash:
            redirect_params.append(('materia_dash', materia_dash))
        if busqueda:
            redirect_params.append(('q', busqueda))
        if abrir_modal_asignacion and not error:
            redirect_params.append(('modal', 'asignacion'))
        return redirect(f"{reverse('dashboard')}?{urlencode(redirect_params)}")

    flash = request.session.pop('dashboard_flash', None) or {}
    action_result = flash.get('action_result')
    error = flash.get('error')
    error_link = flash.get('error_link')

    candado_actual = extraction_lock.current_lock()
    profesor_actual = get_current_profesor(request)
    cookie_guardada = bool(request.session.get('MoodleSession')) or bool(
        profesor_actual and profesor_actual.cookie_vigente()
    )
    # Lista "Antes de extraer": lo que hace falta para que los botones 1/3 no fallen.
    config_actual = config_tareas_de(profesor_actual) if profesor_actual else None
    total_pesos = sum(config_actual['pesos_default'].values()) if config_actual else 0
    preparacion = {
        'fechas_ok': bool(config_actual) and run_scraping.tiene_fechas_parciales(config_actual),
        'pesos_ok': bool(profesor_actual) and PesosCategorias.objects.filter(profesor=profesor_actual).exists(),
        'pesos_total': total_pesos,
        'cookie_ok': cookie_guardada,
    }
    preparacion['todo_ok'] = preparacion['fechas_ok'] and preparacion['pesos_ok'] and cookie_guardada
    context = {
        'courses': courses,
        'course_count': len(courses),
        'selected_ids': selected_ids_str,
        'selected_count': selected_count,
        'role': role,
        'action_result': action_result,
        'error': error,
        'error_link': error_link,
        'extraccion_en_curso': candado_actual,
        'cookie_guardada': cookie_guardada,
        'preparacion': preparacion,
        # Pasos 5-10 de la guía: llega desde el paso 4 (Configuración) con ?tour=extraccion.
        'tour': contexto_tour('extraccion' if request.GET.get('tour') == 'extraccion' else None),
        'asignacion_detalle': construir_asignacion_detalle(selected_ids),
        'abrir_modal_asignacion': request.GET.get('modal') == 'asignacion',
        'categorias_peso': [{'key': cat, 'label': CATEGORIA_LABELS[cat]} for cat in CATEGORIAS_PESO],
        'es_administrador': es_administrador(request.user),
        'mostrar_pills_rol': mostrar_pills,
        'mostrar_pill_docente': mostrar_pill_docente,
        'mostrar_pill_estudiante': mostrar_pill_estudiante,
        'carreras_disponibles': carreras_disponibles,
        'materias_disponibles': materias_disponibles,
        'carrera_dash': carrera_dash,
        'materia_dash': materia_dash,
        'busqueda': busqueda,
        # Con algun filtro ya puesto el resultado es chico y conviene ver los grupos de
        # carrera abiertos de entrada, en vez de obligar a desplegarlos para ver lo que ya
        # se filtro a proposito.
        'grupos_carrera_abiertos': bool(carrera_dash or materia_dash or busqueda),
    }
    # El filtro de cursos (#formFiltrosCursos) manda este mismo GET por fetch() para no
    # recargar la página entera - acá se le responde solo la grilla de cursos en vez del
    # dashboard completo (ver dashboard.html).
    if request.method == 'GET' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return render(request, 'web/_dashboard_cursos_panel.html', context)
    return render(request, 'web/dashboard.html', context)


@login_required
@requiere_rol(*ROLES_STAFF)
@require_http_methods(['POST'])
def detener_extraccion(request):
    """Boton de emergencia: marca la extraccion en curso para que se corte apenas termine
    la seccion que este en vuelo, en vez de esperar a que acabe sola o vencer el timeout.

    Solo puede detenerla quien la inicio, o un admin (request.user.is_staff) - antes
    cualquier usuario logueado podia cortar la extraccion de cualquier otro sin ninguna
    verificacion. El template ya deshabilita el boton para quien no cumple esto, pero el
    chequeo real tiene que estar aca: un POST directo a esta URL se saltaria el HTML."""
    candado = extraction_lock.current_lock()
    if candado and not (request.user.is_staff or candado.usuario == request.user.username):
        return redirect(f"{reverse('dashboard')}?detenido=sin_permiso")
    detenida = extraction_lock.request_stop()
    return redirect(f"{reverse('dashboard')}?detenido={'1' if detenida else '0'}")

@login_required
def resumen(request):
    def parse_date_string(fecha_str):
        if not fecha_str:
            # Tarea.apertura/cierre vacio (nunca se configuro en Moodle) - esperable para
            # muchas tareas tipo 'url'/'resource', no es un error real: no hay nada que
            # parsear ni que loguear.
            return None
        try:
            partes = fecha_str.split(',')

            # "7 de julio de 2025"
            fecha_texto = partes[1].strip()

            # "20:30"
            hora_texto = partes[2].strip()

            dia, _, resto = fecha_texto.partition(' de ')
            mes, _, anio = resto.partition(' de ')

            hora, minuto = map(int, hora_texto.split(':'))

            return datetime(
                int(anio),
                MESES[mes.lower()],
                int(dia),
                hora,
                minuto
            )

        except Exception as e:
            print("Error fecha:", fecha_str, e)
            return None
        
    kpis = {
        'materias': 0,
        'docentes': 0,
        'docentes_con_cuenta': 0,
        'estudiantes_activos': 0,
        'estudiantes_posible_abandono': 0,
        'actividades': 0,
        'actividades_no_entregadas': 0,
        'materias_con_retraso': 0,
        'ultima_sincronizacion': None,
    }

    # Alcance por rol: Administrador ve todo; Decano/Docente, solo lo suyo; Visitante, todo
    # de solo lectura - los tres salvo Docente se pueden acotar además por facultad_id/
    # carrera_id (ver materias_visibles). Solo materias activas en todos los casos - una
    # inhabilitada (ver materias_view) no debería inflar ningún conteo del Resumen.
    rol = get_rol(request.user)
    # KPIs/gráficas de alcance institucional (cuántos docentes tienen cuenta, materias con
    # retraso, comparación entre materias) no tienen sentido para un Docente mirando sus
    # propias materias - decisión 2026-11-27. Para Decano y Administrador siguen iguales.
    mostrar_panel_gestion = rol in ROLES_GESTION
    # Filtro de facultad/carrera: antes solo lo tenía el Visitante - Administrador y Decano
    # lo pidieron también (Docente no, "ya es lo suyo") - decisión 2026-11-27.
    mostrar_filtro_facultad_carrera = rol in ROLES_GESTION or rol == PerfilUsuario.VISITANTE
    facultad_id = request.GET.get('facultad') or None
    carrera_id = request.GET.get('carrera') or None
    anio = request.GET.get('anio') or ''
    materias_qs = materias_visibles(request.user, facultad_id=facultad_id, carrera_id=carrera_id)
    if anio:
        materias_qs = materias_qs.filter(gestion=anio)

    try:
        from django.db.models import Count, Q, Max

        kpis['materias'] = materias_qs.count()

        docentes_qs = Profesor.objects.filter(materias__in=materias_qs).distinct()
        kpis['docentes'] = docentes_qs.count()
        kpis['docentes_con_cuenta'] = docentes_qs.filter(user__isnull=False).count()

        # Estudiantes: activos vs. posible abandono (mismo criterio "estático" que Alertas
        # - 30+ días sin acceder a NINGUNA materia, acceso real de AccesoCurso, no el proxy
        # del modelo de inactividad).
        estudiantes_qs = Estudiante.objects.filter(
            entregas__tarea__unidad__materia__in=materias_qs
        ).distinct()
        estudiantes_ids = set(estudiantes_qs.values_list('id', flat=True))
        dias_inactivo_por_estudiante = {
            f['estudiante_id']: f['dias_inactivo'] for f in reportes.estudiantes_inactivos_general(materias_qs)
        }
        posible_abandono_ids = set(dias_inactivo_por_estudiante) & estudiantes_ids
        kpis['estudiantes_posible_abandono'] = len(posible_abandono_ids)
        kpis['estudiantes_activos'] = len(estudiantes_ids) - len(posible_abandono_ids)

        # "Actividades" = tareas con entrega (tipo='assign') - antes se filtraba por título
        # ("Examen"/"tek"), un proxy poco confiable; tipo='assign' es el mismo criterio que
        # ya usan sobrecarga (_estudiantes_sobrecarga) y "materias con menos tareas"
        # (_materias_con_menos_tareas), para que los tres cuenten lo mismo (decisión
        # 2026-11-27). Lo que no es 'assign' (material de apoyo, recursos, exámenes tipo
        # 'url'/'resource'/'quiz') no es algo que un estudiante "entregue", así que no cuenta
        # como actividad pendiente de cumplimiento.
        tareas_filtradas = Tarea.objects.filter(tipo='assign', unidad__materia__in=materias_qs)

        tarea_ids = list(
            tareas_filtradas.values_list('id', flat=True)
        )

        kpis['actividades'] = len(tarea_ids)

        # Actividades NO entregadas: tareas con al menos un estudiante ACTIVO (no en
        # "posible abandono") que todavía no la entregó - si solo la deben estudiantes ya
        # inactivos, no suma acá (eso ya lo refleja el conteo de abandono).
        pendientes = Entrega.objects.filter(
            tarea_id__in=tarea_ids
        ).filter(
            Q(estado__icontains='sin entrega')
        ).exclude(estudiante_id__in=posible_abandono_ids)

        kpis['actividades_no_entregadas'] = (
            pendientes
            .values('tarea_id')
            .distinct()
            .count()
        )

        # Materias con retraso: redefinido (ver _materias_con_retraso) - unidades con
        # título placeholder ("UT 6: XXXX") que ya deberían tener contenido real según la
        # fecha de hoy y los parciales configurados, no "alguna tarea vencida sin entregar"
        # (eso ya lo cubre "Actividades no entregadas"/Alertas). Panel de gestión únicamente.
        if mostrar_panel_gestion:
            kpis['materias_con_retraso'] = _materias_con_retraso(materias_qs)

        # ultima_extraccion se pisa a mano en dashboard() en el momento del click sobre
        # cualquier extractor real de Moodle (no auto_now: Materia/Profesor.actualizado solo
        # se tocan si esa extracción además crea o corrige una fila, así que no servían para
        # esto - ver PerfilUsuario.ultima_extraccion). Administrador/Decano/Visitante ven la
        # más reciente de cualquier cuenta (Visitante nunca extrae nada, así que lo suyo
        # siempre estaría vacío); Docente ve únicamente la suya.
        if rol in ROLES_GESTION or rol == PerfilUsuario.VISITANTE:
            ultima_actualizacion = PerfilUsuario.objects.exclude(ultima_extraccion=None).aggregate(
                last=Max('ultima_extraccion')
            ).get('last')
        else:
            ultima_actualizacion = getattr(
                PerfilUsuario.objects.filter(user=request.user).first(), 'ultima_extraccion', None
            )
        if ultima_actualizacion:
            # ultima_actualizacion esta en UTC (asi lo guarda dj_timezone.now()); sin
            # localtime() el strftime imprime la hora UTC cruda, 4 horas adelantada de
            # America/La_Paz (TIME_ZONE) - mismo desfase que ya se corrigio una vez para
            # TIME_ZONE en settings.py, pero ese cambio no alcanza a un strftime manual.
            kpis['ultima_sincronizacion'] = dj_timezone.localtime(ultima_actualizacion).strftime('%d-%m-%Y %H:%M:%S')
    except Exception:
        pass

    context = {
        'kpis': kpis,
        'gestiones_filtro': Materia.objects.order_by('-gestion').values_list('gestion', flat=True).distinct(),
        'anio_seleccionado': anio,
        'mostrar_panel_gestion': mostrar_panel_gestion,
    }

    try:
        # Donut: % de cumplimiento de tareas (antes mostraba conteos crudos de "no
        # entregadas"/"entregadas" - ahora el porcentaje sobre el total, que es lo que
        # realmente se quería leer de un vistazo).
        total_actividades = kpis['actividades']
        if total_actividades:
            pct_entregadas = round((total_actividades - kpis['actividades_no_entregadas']) / total_actividades * 100, 1)
            pct_no_entregadas = round(100 - pct_entregadas, 1)
        else:
            pct_entregadas = pct_no_entregadas = 0
        chart_kpis = {
            'labels': ['% Cumplimiento', '% Sin cumplir'],
            'data': [pct_entregadas, pct_no_entregadas],
        }

        chart_materias = _materias_con_menos_tareas(materias_qs) if mostrar_panel_gestion else {'materias': []}

        # "Activos" y "Posible abandono" son dos poblaciones DISTINTAS, no un mismo listado
        # filtrado por una bandera (bug reportado 2026-11-27: el KPI marcaba 11 posibles
        # abandonos pero el toggle de la gráfica no mostraba ninguno) - antes "Posible
        # abandono" solo mostraba la intersección con "sobrecargados" (normalmente vacía,
        # un estudiante inactivo rara vez también acumula tareas pendientes activamente).
        # Ahora "Activos" sigue siendo sobrecargados-y-no-abandono, pero "Posible abandono"
        # es TODO estudiante marcado como tal más arriba (mismo universo que ese KPI), con
        # sus días sin ingresar - mutuamente excluyentes entre sí, igual que el KPI.
        sobrecarga_calculada, filas_sobrecarga = _estudiantes_sobrecarga(materias_qs)
        filas_activos = [
            {
                'estudiante_id': f['estudiante_id'],
                'nombre': f['estudiante__nombre'],
                'pendientes': f['pendientes'],
                'posible_abandono': False,
                'dias_inactivo': None,
            }
            for f in filas_sobrecarga if f['estudiante_id'] not in posible_abandono_ids
        ]
        nombres_por_id_abandono = dict(
            Estudiante.objects.filter(id__in=posible_abandono_ids).values_list('id', 'nombre')
        )
        filas_abandono = sorted(
            (
                {
                    'estudiante_id': est_id,
                    'nombre': nombres_por_id_abandono[est_id],
                    'pendientes': None,
                    'posible_abandono': True,
                    'dias_inactivo': dias_inactivo_por_estudiante.get(est_id),
                }
                for est_id in posible_abandono_ids
            ),
            key=lambda f: -(f['dias_inactivo'] or 0),
        )
        chart_sobrecarga = {
            'calculada': sobrecarga_calculada,
            'filas': filas_activos + filas_abandono,
        }

        context['chart_kpis_json'] = json.dumps(chart_kpis)
        context['chart_materias_json'] = json.dumps(chart_materias)
        context['chart_sobrecarga_json'] = json.dumps(chart_sobrecarga)
    except Exception:
        context['chart_kpis_json'] = json.dumps({'labels': [], 'data': []})
        context['chart_materias_json'] = json.dumps({'materias': []})
        context['chart_sobrecarga_json'] = json.dumps({'calculada': False, 'filas': []})

    context['mostrar_filtro_facultad_carrera'] = mostrar_filtro_facultad_carrera
    if mostrar_filtro_facultad_carrera:
        context['facultades_filtro'] = Facultad.objects.exclude(nombre=NOMBRE_FACULTAD_IMPORTADAS).order_by('nombre')
        context['carreras_filtro'] = (
            Carrera.objects.exclude(facultad__nombre=NOMBRE_FACULTAD_IMPORTADAS)
            .select_related('facultad').order_by('facultad__nombre', 'nombre')
        )
        context['facultad_seleccionada'] = facultad_id
        context['carrera_seleccionada'] = carrera_id

    return render(request, 'web/resumen.html', context)


@login_required
@requiere_rol(*ROLES_STAFF)
def materias_view(request):
    es_admin = es_administrador(request.user)

    if es_admin and request.method == 'POST' and request.POST.get('accion') == 'toggle_activo':
        # Eliminacion logica, SOLO Administrador: materias_visibles() ya filtra
        # activo=True para todos (incluido Administrador en el resto del sitio), asi que
        # esto busca directo en Materia, no por esa funcion - si no, nunca encontraria una
        # ya inhabilitada para poder reactivarla.
        materia = Materia.objects.filter(pk=request.POST.get('materia_id')).first()
        if materia:
            materia.activo = not materia.activo
            materia.save(update_fields=['activo'])
        return redirect('materias')

    # Administrador ve TODAS (incluidas las inhabilitadas, para poder reactivarlas) - el
    # resto de los roles solo ve lo que materias_visibles() ya deja pasar (activas).
    materias = Materia.objects.all() if es_admin else materias_visibles(request.user)
    materias = materias.select_related('carrera', 'nivel').prefetch_related('profesores')
    context = {'materias': materias, 'es_admin': es_admin}
    return render(request, 'web/materias.html', context)


@login_required
@requiere_rol(*ROLES_GESTION)
def docentes_view(request):

    docentes = Profesor.objects.all()
    if es_administrador(request.user):
        # Administrador ve TODOS los docentes, incluso sin ninguna materia todavia
        # (recien importado, por ejemplo) - el scope de materias_visibles() solo tiene
        # sentido para acotar a un Decano a lo suyo.
        pass
    else:
        docentes = docentes.filter(materias__in=materias_visibles(request.user)).distinct()

    docentes = docentes.select_related('user', 'user__perfil').annotate(
    total_materias=Count(
        'materias',
        distinct=True
        ),
    total_assigns=Count(
        'materias__unidades__tareas',
        filter=Q(materias__unidades__tareas__tipo='assign'),
        distinct=True
        )
    ).prefetch_related(
        'materias', 'user__perfil__facultades', 'user__perfil__carreras', 'user__perfil__materias'
    ).order_by(
        'nombre'
    )

    es_admin = es_administrador(request.user)

    for docente in docentes:

        contador = Counter()

        for materia in docente.materias.all():
            contador[materia.gestion] += 1

        docente.gestiones = dict(
            sorted(contador.items())
        )

        # Datos para el modal de "Gestionar rol" (solo Administrador la usa, pero se
        # calculan solo si hace falta para no pagar el costo en el resto de los roles).
        if es_admin:
            perfil = getattr(docente.user, 'perfil', None) if docente.user else None
            docente.rol_actual = perfil.rol if perfil else None
            docente.perfil_facultades_ids = [f.id for f in perfil.facultades.all()] if perfil else []
            docente.perfil_carreras_ids = [c.id for c in perfil.carreras.all()] if perfil else []
            docente.perfil_materias_ids = [m.id for m in perfil.materias.all()] if perfil else []

    context = {
        'docentes': docentes,
    }
    if es_admin:
        context['roles_choices'] = PerfilUsuario.ROLES
        context['facultades_todas'] = Facultad.objects.exclude(nombre=NOMBRE_FACULTAD_IMPORTADAS).order_by('nombre')
        context['carreras_todas'] = (
            Carrera.objects.exclude(facultad__nombre=NOMBRE_FACULTAD_IMPORTADAS)
            .select_related('facultad').order_by('facultad__nombre', 'nombre')
        )
        context['materias_todas'] = Materia.objects.select_related('carrera').order_by('carrera__nombre', 'nombre')

    return render(
        request,
        'web/docentes.html',
        context
    )


@login_required
@requiere_rol(PerfilUsuario.ADMINISTRADOR)
@require_http_methods(['POST'])
def gestionar_rol_docente(request):
    """Cambia el rol (y, si es Decano, el alcance de facultades/carreras/materias) del
    usuario vinculado a un Profesor. Visible solo en la tabla de Docentes para una cuenta
    Administrador (ver docentes.html) - un Decano puede VER esta tabla pero no gestionar
    roles desde ella."""
    profesor_id = request.POST.get('profesor_id')
    nuevo_rol = request.POST.get('rol')

    profesor = Profesor.objects.filter(pk=profesor_id).first()
    if not profesor:
        return JsonResponse({'ok': False, 'error': 'No se encontró ese docente.'}, status=404)
    if not profesor.user:
        return JsonResponse(
            {'ok': False, 'error': f'{profesor.nombre} todavía no tiene una cuenta registrada en Centralizador; no se le puede asignar un rol hasta que se registre.'},
            status=400,
        )
    if nuevo_rol not in dict(PerfilUsuario.ROLES):
        return JsonResponse({'ok': False, 'error': 'Rol inválido.'}, status=400)

    perfil, _ = PerfilUsuario.objects.get_or_create(user=profesor.user)
    perfil.rol = nuevo_rol

    if nuevo_rol == PerfilUsuario.DECANO:
        facultades_ids = request.POST.getlist('facultades')
        carreras_ids = request.POST.getlist('carreras')
        materias_ids = request.POST.getlist('materias')
        perfil.save()
        perfil.facultades.set(Facultad.objects.filter(pk__in=facultades_ids))
        perfil.carreras.set(Carrera.objects.filter(pk__in=carreras_ids))
        perfil.materias.set(Materia.objects.filter(pk__in=materias_ids))
    else:
        # Al salir de Decano, se limpia el alcance que tuviera guardado - no tiene sentido
        # dejarlo colgado si despues vuelve a ser Decano se vuelve a elegir de cero.
        perfil.save()
        perfil.facultades.clear()
        perfil.carreras.clear()
        perfil.materias.clear()

    return JsonResponse({'ok': True, 'rol': nuevo_rol, 'rol_display': dict(PerfilUsuario.ROLES)[nuevo_rol]})


@login_required
@requiere_rol(PerfilUsuario.ADMINISTRADOR)
@require_http_methods(['POST'])
def restablecer_password_docente(request):
    """Botón "Restablecer contraseña" en Docentes (solo Administrador), fase sin envío de
    correo (ver README - "observado en la defensa" 2026-11-27): invalida la contraseña
    actual del docente al instante (set_unusable_password, no puede volver a entrar con la
    vieja) y genera un código de 6 dígitos de un solo uso, válido 30 minutos, que se le
    muestra al Administrador para que se lo pase al docente por el medio que sea. El
    docente lo usa en /recuperar/ para elegir una contraseña nueva."""
    profesor_id = request.POST.get('profesor_id')
    profesor = Profesor.objects.filter(pk=profesor_id).first()
    if not profesor:
        return JsonResponse({'ok': False, 'error': 'No se encontró ese docente.'}, status=404)
    if not profesor.user:
        return JsonResponse(
            {'ok': False, 'error': f'{profesor.nombre} todavía no tiene una cuenta registrada en Centralizador.'},
            status=400,
        )

    codigo = f'{secrets.randbelow(1_000_000):06d}'
    profesor.user.set_unusable_password()
    profesor.user.save(update_fields=['password'])
    RestablecimientoContrasena.crear_para(profesor, codigo, generado_por=request.user)

    return JsonResponse({
        'ok': True,
        'usuario': profesor.user.username,
        'codigo': codigo,
        'vigencia_minutos': int(RestablecimientoContrasena.VIGENCIA.total_seconds() // 60),
    })


def recuperar_password_view(request):
    """Pantalla pública (sin login - el docente no tiene con qué entrar) donde usa el
    código de 6 dígitos que le pasó el Administrador para elegir una contraseña nueva. Ver
    restablecer_password_docente. El mensaje de error es el mismo para "usuario
    inexistente" y "código incorrecto" a propósito, para no revelar qué usuarios existen."""
    if request.user.is_authenticated:
        return redirect('resumen')

    error = None
    mensaje = None
    nombres_profesores = json.dumps(
        list(Profesor.objects.exclude(nombre='').order_by('nombre').values_list('nombre', flat=True))
    ).replace('</', '<\\/')
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        codigo = request.POST.get('codigo', '').strip()
        nueva = request.POST.get('password', '').strip()
        confirmar = request.POST.get('password_confirmar', '').strip()

        user = User.objects.filter(username__iexact=username).first()
        restablecimiento = getattr(getattr(user, 'profesor_perfil', None), 'restablecimiento', None)

        if not user or not restablecimiento or not restablecimiento.vigente():
            if restablecimiento and not restablecimiento.vigente():
                error = 'El código venció o se bloqueó por demasiados intentos. Pedile al administrador uno nuevo.'
            else:
                error = 'Usuario o código incorrectos.'
        elif not restablecimiento.verificar(codigo):
            restablecimiento.registrar_intento_fallido()
            error = 'Usuario o código incorrectos.'
        elif nueva != confirmar:
            error = 'Las contraseñas no coinciden.'
        else:
            try:
                with translation.override('es'):
                    validate_password(nueva, user=user)
            except ValidationError as e:
                error = ' '.join(e.messages)
            else:
                user.set_password(nueva)
                user.save(update_fields=['password'])
                restablecimiento.delete()
                mensaje = 'Contraseña actualizada. Ya podés iniciar sesión.'

    return render(request, 'web/recuperar.html', {
        'error': error,
        'mensaje': mensaje,
        'nombres_profesores': nombres_profesores,
    })


@login_required
@requiere_rol(*ROLES_STAFF, PerfilUsuario.VISITANTE)
def estudiantes_view(request):

    estudiantes = Estudiante.objects.all()
    if not es_administrador(request.user):
        estudiantes = estudiantes.filter(
            entregas__tarea__unidad__materia__in=materias_visibles(request.user)
        ).distinct()

    estudiantes = estudiantes.annotate(
        total_materias=Count(
            'entregas__tarea__unidad__materia',
            distinct=True
        ),
        total_entregas=Count(
            'entregas',
            distinct=True
        )
    ).prefetch_related(
        'entregas__tarea__unidad__materia'
    )


    for estudiante in estudiantes:

        contador = Counter()

        materias = {
            entrega.tarea.unidad.materia
            for entrega in estudiante.entregas.all()
                if entrega.tarea and entrega.tarea.unidad
        }

        for materia in materias:
            contador[materia.gestion] += 1

        estudiante.gestiones = dict(
            sorted(contador.items())
        )

        # Moodle no tiene un "perfil general" sin curso - /user/view.php?id=X alcanza para
        # llegar al perfil igual, aunque algunos campos del tab "Detalles del curso" no se
        # vean sin el parametro course=.
        estudiante.perfil_url = f"{config.BASE_URL}/user/view.php?id={estudiante.moodle_userid}"

    context = {
        'estudiantes': estudiantes
    }

    return render(
        request,
        'web/estudiantes.html',
        context
    )


# Tope de tamaño para la vista previa (ver previsualizar_archivo): el archivo se arma
# entero en RAM antes de mandarlo al navegador, asi que esto evita que uno muy pesado
# agote la memoria del contenedor (768MB compartidos, ver deploy/docker-compose.yml). Por
# encima de esto se corta y se avisa que descargue directo - 40MB es bastante generoso para
# un docx/pptx/pdf/imagen de una entrega real.
PREVIEW_TAMANO_MAXIMO = 40 * 1024 * 1024

# Formatos con vista previa soportada (ver previsualizar_archivo): el resto (rar, zip,
# etc.) se queda con el link de descarga directa a Moodle de siempre, sin pasar por acá.
PREVIEW_CONTENT_TYPES = {
    'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
    'gif': 'image/gif', 'webp': 'image/webp',
    'pdf': 'application/pdf',
    # .doc (binario viejo de Word, pre-2007) no entra acá: docx-preview solo sabe leer el
    # formato OOXML (zip) de .docx, con .doc tira error - mejor que se quede sin boton de
    # previsualizar (como rar/zip) y vaya directo a la descarga de Moodle, en vez de abrir
    # el modal para mostrarle un error.
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'ppt': 'application/vnd.ms-powerpoint',
    'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'xls': 'application/vnd.ms-excel',
    'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'txt': 'text/plain; charset=utf-8',
    'py': 'text/x-python; charset=utf-8',
    'ipynb': 'application/x-ipynb+json; charset=utf-8',
    'html': 'text/html; charset=utf-8',
    'htm': 'text/html; charset=utf-8',
    'css': 'text/css; charset=utf-8',
    'js': 'application/javascript; charset=utf-8',
}


def _extension_de(nombre):
    return nombre.rsplit('.', 1)[-1].lower() if '.' in nombre else ''


def _archivos_lista(qs, tipo):
    return [{
        'id': a.id,
        'tipo': tipo,
        'nombre': a.nombre,
        'url': a.url,
        'previsualizable': _extension_de(a.nombre) in PREVIEW_CONTENT_TYPES,
    } for a in qs]


def _cookies_para_preview(request):
    """Cookies de Moodle de quien está mirando la preview, sin repetidas: la de su sesión y
    la guardada (cifrada) en su Profesor. Nunca la de otro usuario - aunque sea docente de
    esa materia, su sesión de Moodle no le corresponde a quien está mirando."""
    candidatas = [request.session.get('MoodleSession')]

    propio = get_current_profesor(request)
    if propio and propio.cookie_vigente():
        candidatas.append(descifrar_cookie(request.user, propio.moodle_cookie_cifrada))

    vistas = set()
    return [c for c in candidatas if c and not (c in vistas or vistas.add(c))]


@login_required
@requiere_rol(*ROLES_STAFF, PerfilUsuario.VISITANTE)
def previsualizar_archivo(request, tipo, archivo_id):
    """Relay autenticado para la vista previa (modal) de un ArchivoEntrega/ArchivoTarea:
    trae el archivo de Moodle con la cookie de quien esta mirando (ver
    _cookies_para_preview) y lo devuelve tal cual al navegador. No se guarda nada en
    disco: docx-preview/pptxjs convierten en el propio navegador a partir de estos mismos
    bytes, e imagen/PDF el navegador ya los muestra nativo - el archivo solo pasa por
    memoria durante este request, nunca se escribe a disco."""
    if tipo == 'entrega':
        archivo = ArchivoEntrega.objects.select_related(
            'entrega__tarea__unidad__materia'
        ).filter(pk=archivo_id).first()
        materia = archivo.entrega.tarea.unidad.materia if archivo else None
    elif tipo == 'tarea':
        archivo = ArchivoTarea.objects.select_related(
            'tarea__unidad__materia'
        ).filter(pk=archivo_id).first()
        materia = archivo.tarea.unidad.materia if archivo else None
    else:
        return JsonResponse({'error': 'Tipo de archivo inválido.'}, status=404)

    if not archivo:
        return JsonResponse({'error': 'No se encontró ese archivo.'}, status=404)

    if not es_administrador(request.user) and materia.id not in materias_visibles(request.user).values_list('id', flat=True):
        return JsonResponse({'error': 'No tenés acceso a esa materia.'}, status=403)

    content_type = PREVIEW_CONTENT_TYPES.get(_extension_de(archivo.nombre))
    if not content_type:
        return JsonResponse({'error': 'Este tipo de archivo no tiene vista previa, descargalo directo.'}, status=400)

    cookies = _cookies_para_preview(request)
    if not cookies:
        return JsonResponse({
            'error': 'No tenés una cookie de Moodle vigente (dura 2 horas). Capturala con el '
                     'botón de cookie e intentá de nuevo.',
        }, status=409)

    # Se prueban en orden hasta que una devuelva el archivo: la de la sesión puede estar
    # muerta en Moodle (cerró sesión allá) aunque la guardada siga sirviendo, o la cuenta
    # puede no tener acceso a ese curso - en ambos casos Moodle no da error, redirige a su
    # página de login/matriculación, por eso se descarta cualquier HTML.
    contenido = None
    hubo_error_de_red = False
    for cookie in cookies:
        try:
            # stream=True + tope manual de tamaño: sin esto, un archivo grande (ej. un pptx
            # con video embebido) se carga entero a RAM del contenedor sin limite - en el VPS
            # compartido (768MB para este contenedor, ver docker-compose.yml) un par de
            # previews pesados en simultaneo podrian tirar el proceso por falta de memoria.
            respuesta_moodle = requests.get(
                archivo.url, cookies={'MoodleSession': cookie}, timeout=20, stream=True,
            )
            if not respuesta_moodle.ok or 'text/html' in respuesta_moodle.headers.get('Content-Type', ''):
                respuesta_moodle.close()
                continue
            contenido = bytearray()
            for chunk in respuesta_moodle.iter_content(chunk_size=262144):
                contenido += chunk
                if len(contenido) > PREVIEW_TAMANO_MAXIMO:
                    respuesta_moodle.close()
                    return JsonResponse({
                        'error': 'El archivo pesa demasiado para la vista previa, descargalo directo.',
                    }, status=413)
            break
        except requests.RequestException:
            hubo_error_de_red = True
            contenido = None

    if contenido is None:
        if hubo_error_de_red:
            return JsonResponse({'error': 'No se pudo descargar el archivo desde Moodle.'}, status=502)
        return JsonResponse({
            'error': 'Moodle rechazó tu cookie (venció allá o tu cuenta no tiene acceso a este '
                     'curso). Recapturala e intentá de nuevo.',
        }, status=409)

    # Siempre "inline": esto es solo para la vista previa en el modal. El botón "Descargar"
    # del modal apunta directo a archivo.url (el link real de Moodle), no a este endpoint.
    salida = HttpResponse(bytes(contenido), content_type=content_type)
    salida['Content-Disposition'] = 'inline; filename="%s"' % archivo.nombre.replace('"', "'")
    return salida


def _rango_fechas_de(request):
    """Lee fecha_inicio/fecha_fin (?fecha_inicio=YYYY-MM-DD, de un <input type="date">) y
    los devuelve como date, o None si no vinieron/no son validos."""
    def parsear(nombre):
        valor = request.GET.get(nombre)
        if not valor:
            return None
        try:
            return date.fromisoformat(valor)
        except ValueError:
            return None
    return parsear('fecha_inicio'), parsear('fecha_fin')


def _una_fecha_en_rango(texto, inicio, fin):
    fecha = parse_date_string(texto) if texto else None
    if fecha is None:
        return False
    if inicio and fecha < inicio:
        return False
    if fin and fecha > fin:
        return False
    return True


def _fecha_texto_en_rango(*textos, inicio, fin):
    """Cada texto es una fecha cruda de Moodle (ej. "sábado, 17 de mayo de 2025, 00:00",
    de Tarea.apertura/cierre o Entrega.ultima_mod_entrega) - no hay filtro de rango sin
    parsearla primero (parse_date_string, la misma que usa el export del dataset de ML).
    Sin rango pedido, todo pasa. Con rango pedido, alcanza con que UNA de las fechas caiga
    adentro (ej. para una tarea: apertura o cierre, lo que el usuario haya querido decir al
    elegir ese rango) - una fila sin ninguna fecha interpretable queda afuera en vez de
    mostrarse como si estuviera dentro (no hay forma de confirmarlo)."""
    if not inicio and not fin:
        return True
    return any(_una_fecha_en_rango(texto, inicio, fin) for texto in textos)


@login_required
@requiere_rol(*ROLES_STAFF, PerfilUsuario.VISITANTE)
def estudiante_avances(request, estudiante_id):
    """JSON para el modal "Ver avances" de estudiantes.html: todas las entregas de este
    estudiante (opcionalmente filtradas por materia), con el archivo que el estudiante
    adjuntó (ArchivoEntrega) y el detalle/archivos de la tarea en sí (ArchivoTarea) uno al
    lado del otro, para comparar "qué entregó" contra "qué pedía la tarea"."""
    estudiante = Estudiante.objects.filter(pk=estudiante_id).first()
    if not estudiante:
        return JsonResponse({'error': 'No se encontró ese estudiante.'}, status=404)

    materias_qs = materias_visibles(request.user)
    entregas = (
        Entrega.objects.filter(estudiante=estudiante, tarea__unidad__materia__in=materias_qs)
        .select_related('tarea__unidad__materia')
        .prefetch_related('archivos_entrega', 'tarea__archivos_tarea')
        .order_by('tarea__unidad__materia__nombre', 'tarea__titulo')
    )

    # Para el dropdown del modal: todas las materias donde este estudiante tiene al menos
    # una entrega, sin aplicar el filtro de materia_id (si no, la opcion elegida seria la
    # unica que queda en la lista una vez filtrado).
    materias_filtro = sorted(
        (
            {
                'id': mid,
                # grupo/turno siempre al final: dos materias con el mismo nombre y gestión
                # pero distinto paralelo/turno antes se veían idénticas en el dropdown, sin
                # forma de saber cuál era cuál (reportado 2026-11-30).
                'nombre': f'{nombre} ({gestion}) - {grupo}/{turno}' + ('' if activo else ' - inhabilitada'),
            }
            for mid, nombre, gestion, grupo, turno, activo in Materia.objects.filter(
                unidades__tareas__entregas__estudiante=estudiante, pk__in=materias_qs
            ).distinct().values_list('id', 'nombre', 'gestion', 'grupo', 'turno', 'activo')
        ),
        key=lambda m: m['nombre'],
    )

    materia_id = request.GET.get('materia_id')
    if materia_id:
        entregas = entregas.filter(tarea__unidad__materia_id=materia_id)

    fecha_inicio, fecha_fin = _rango_fechas_de(request)

    filas = [{
        'materia': f'{e.tarea.unidad.materia.nombre} ({e.tarea.unidad.materia.gestion})',
        'tarea': e.tarea.titulo,
        'tarea_url': e.tarea.url,
        'estado': e.estado or '—',
        'nota': f'{e.nota}/{e.nota_maxima}' if e.nota is not None else '—',
        'fecha_entrega': e.ultima_mod_entrega or '—',
        'archivos_entrega': _archivos_lista(e.archivos_entrega.all(), 'entrega'),
        'tarea_descripcion': e.tarea.descripcion,
        'archivos_tarea': _archivos_lista(e.tarea.archivos_tarea.all(), 'tarea'),
    } for e in entregas if _fecha_texto_en_rango(e.ultima_mod_entrega, inicio=fecha_inicio, fin=fecha_fin)]

    return JsonResponse({
        'estudiante': estudiante.nombre,
        'materias_filtro': materias_filtro,
        'entregas': filas,
    })


@login_required
@requiere_rol(*ROLES_GESTION)
def docente_avances(request, profesor_id):
    """JSON para el modal "Ver avances" de docentes.html: las tareas tipo 'assign' que este
    docente asignó (opcionalmente filtradas por materia), con la descripción y los archivos
    que subió en cada una (ArchivoTarea)."""
    docente = Profesor.objects.filter(pk=profesor_id).first()
    if not docente:
        return JsonResponse({'error': 'No se encontró ese docente.'}, status=404)

    materias_qs = materias_visibles(request.user)
    materias_docente = docente.materias.filter(pk__in=materias_qs).order_by('nombre', '-gestion')

    materia_id = request.GET.get('materia_id')
    if materia_id:
        materias_docente = materias_docente.filter(pk=materia_id)

    tareas = (
        Tarea.objects.filter(tipo='assign', unidad__materia__in=materias_docente)
        .select_related('unidad__materia')
        .prefetch_related('archivos_tarea')
        .order_by('unidad__materia__nombre', 'unidad__nombre', 'titulo')
    )

    fecha_inicio, fecha_fin = _rango_fechas_de(request)
    # Qué fecha de la tarea usa el filtro de rango - elegible por el usuario en vez de
    # chequear siempre las dos: 'apertura' o 'cierre' miran solo ese campo, 'ambos' (default)
    # pasa si cualquiera de las dos cae adentro.
    campo_fecha = request.GET.get('campo_fecha', 'ambos')
    if campo_fecha == 'apertura':
        campos_a_chequear = lambda t: (t.apertura,)
    elif campo_fecha == 'cierre':
        campos_a_chequear = lambda t: (t.cierre,)
    else:
        campos_a_chequear = lambda t: (t.apertura, t.cierre)

    filas = [{
        'materia': f'{t.unidad.materia.nombre} ({t.unidad.materia.gestion})',
        'unidad': t.unidad.nombre,
        'tarea': t.titulo,
        'tarea_url': t.url,
        'apertura': t.apertura or '—',
        'cierre': t.cierre or '—',
        'descripcion': t.descripcion,
        'archivos_tarea': _archivos_lista(t.archivos_tarea.all(), 'tarea'),
    } for t in tareas if _fecha_texto_en_rango(*campos_a_chequear(t), inicio=fecha_inicio, fin=fecha_fin)]

    # Nombre + gestión + grupo/turno en el label para distinguir materias con el mismo
    # nombre en distintas gestiones o distinto paralelo/turno, y "(inhabilitada)" para las
    # que ya no están activas - antes el dropdown las mostraba todas iguales, sin forma de
    # saber cuál era cuál (2026-11-24, ampliado a grupo/turno 2026-11-30).
    materias_filtro = [
        {
            'id': m.id,
            'nombre': f'{m.nombre} ({m.gestion}) - {m.grupo}/{m.turno}' + ('' if m.activo else ' - inhabilitada'),
        }
        for m in docente.materias.filter(pk__in=materias_qs).order_by('nombre', '-gestion')
    ]

    return JsonResponse({
        'docente': docente.nombre,
        'materias_filtro': materias_filtro,
        'tareas': filas,
    })


def _subtipo_de_tarea(tarea):
    """Desambigua Tarea.tipo='url' (catch-all en la BD) a partir de la URL real de Moodle,
    para el filtro de "Ver avances" (ver materia_avances) - no se guarda en la BD, se
    calcula al vuelo porque es solo para mostrar/filtrar, igual criterio que
    scraping/scrapers/materiales.py usa para decidir dónde buscar el material."""
    if tarea.tipo == 'assign':
        return 'assign'
    if '/mod/url/' in tarea.url:
        return 'url'
    if '/mod/resource/' in tarea.url:
        return 'resource'
    if '/mod/quiz/' in tarea.url:
        return 'quiz'
    return 'otro'


@login_required
@requiere_rol(*ROLES_STAFF)


def materia_avances(request, materia_id):
    """JSON para el modal "Ver avances" de materias.html: a diferencia de docente_avances/
    estudiante_avances (una sola lista plana), acá el docente necesita revisar entregas
    TAREA POR TAREA (quién entregó esta actividad puntual), así que se manda la lista de
    actividades con sus entregas ya anidadas en un único request - el detalle de cada
    actividad lo arma el propio JavaScript con lo que ya tiene, sin volver a pedirle nada
    al servidor (ver materias.html).

    Se incluyen TODOS los tipos de tarea (no solo 'assign'): el filtro por tipo y el
    buscador de texto libre quedan del lado del cliente, para que el docente tenga
    libertad de ver también las 'url' (sin entregas, Moodle no las genera para actividades
    no calificables) si las está buscando puntualmente."""
    materia = Materia.objects.filter(pk=materia_id).first()
    if not materia:
        return JsonResponse({'error': 'No se encontró esa materia.'}, status=404)

    materias_qs = materias_visibles(request.user)
    if materia.id not in materias_qs.values_list('id', flat=True):
        return JsonResponse({'error': 'No tenés acceso a esa materia.'}, status=403)

    tareas = (
        Tarea.objects.filter(unidad__materia=materia)
        .select_related('unidad')
        .prefetch_related('entregas__estudiante', 'entregas__archivos_entrega', 'archivos_tarea')
        .order_by('unidad__nombre', 'titulo')
    )

    actividades = []
    for t in tareas:
        entregas = list(t.entregas.all())
        actividades.append({
            'id': t.id,
            'unidad': t.unidad.nombre,
            'titulo': t.titulo,
            'tipo': t.tipo,
            # Tarea.tipo es un catch-all en la BD: todo lo que no es 'assign' queda como
            # 'url', aunque en Moodle sean 3 cosas distintas (enlace externo de verdad,
            # archivo subido, cuestionario - ver scraping/scrapers/materiales.py). Acá se
            # desambigua de nuevo por la URL real, solo para que el filtro del modal
            # pueda distinguirlos sin tocar esa clasificación ya existente en la BD.
            'subtipo': _subtipo_de_tarea(t),
            'url': t.url,
            # Material de apoyo (tipo='url'): el link externo que puso el docente y/o su
            # archivo propio (ver scraping/scrapers/materiales.py) - vacíos para 'assign'
            # y para quizzes, que no tienen ninguno de los dos.
            'url_entrega': t.url_entrega or None,
            'archivos_tarea': _archivos_lista(t.archivos_tarea.all(), 'tarea'),
            'apertura': t.apertura or '—',
            'cierre': t.cierre or '—',
            'total_estudiantes': len(entregas),
            'entregados': sum(1 for e in entregas if e.estado and 'sin entrega' not in e.estado.lower()),
            'entregas': [{
                'estudiante': e.estudiante.nombre,
                'estado': e.estado or '—',
                'nota': f'{e.nota}/{e.nota_maxima}' if e.nota is not None else '—',
                'fecha_entrega': e.ultima_mod_entrega or '—',
                'archivos_entrega': _archivos_lista(e.archivos_entrega.all(), 'entrega'),
                'texto_en_linea': e.texto_en_linea or None,
            } for e in sorted(entregas, key=lambda e: e.estudiante.nombre)],
        })

    return JsonResponse({
        'materia': materia.nombre,
        'actividades': actividades,
    })


def _entregas_pendientes_qs(materias_qs, estudiante=None):
    """Entregas de tareas tipo 'assign' sin entregar (vencidas o abiertas, da igual - ver
    README §11, C14), del universo que conoce el modelo de acumulación. Si ya se entregó,
    no entra acá bajo ningún caso."""
    filtro = Q(estado__isnull=True) | Q(estado__exact='') | Q(estado__icontains='sin entrega')
    qs = Entrega.objects.filter(
        filtro, tarea__tipo='assign', tarea__unidad__materia__in=materias_qs,
    ).select_related('tarea__unidad__materia')
    if estudiante is not None:
        qs = qs.filter(estudiante=estudiante)
    return qs


def _clasificar_por_cierre(cierre_texto, ahora):
    """dias relativos al cierre (negativo = ya venció hace esos días, positivo = vence en
    esos días) y el grupo al que corresponde, para el modal de detalle de sobrecarga."""
    cierre_dt = features.parse_fecha_hora(cierre_texto)
    if cierre_dt is None:
        return None, None
    dias = (cierre_dt - ahora).days
    if dias < -30:
        grupo = 'vencidas_hace_mucho'
    elif dias < 0:
        grupo = 'vencidas_recientes'
    elif dias <= 7:
        grupo = 'por_vencer_pronto'
    else:
        grupo = 'por_vencer_lejos'
    return dias, grupo


def _inicios_parciales_de(fechas, anio):
    """[p1_inicio, p2_inicio, p3_inicio, p4_inicio], usando el default institucional (ver
    asegurar_config_tareas_default) para cualquier parcial que `fechas` no tenga
    configurado - una materia cuyo profesor nunca entró a Configuración no debería
    quedar afuera de "materias con retraso" para siempre, decisión 2026-11-24."""
    inicios = []
    for i in range(1, 5):
        inicio = getattr(fechas, f'p{i}_inicio', None) if fechas else None
        if not inicio:
            inicio, _fin = _rango_parcial_default(i, anio)
        inicios.append(inicio)
    return inicios


def _materias_con_retraso(materias_qs):
    """Materia con alguna Unidad que todavía tiene el título placeholder que deja Moodle
    sin editar ("UT 6: XXXX") Y cuyo número de UT ya debería tener contenido real según la
    fecha de hoy. Usa las fechas de parciales del profesor de esa materia (o el default
    institucional si no las configuró) y `unidades_por_parcial` (ver
    ConfiguracionInstitucional) para saber hasta qué UT debería llegar cada parcial, y así
    no alertar por una unidad de un parcial que todavía ni empezó."""
    patron_placeholder = re.compile(r'^UT\s*(\d+)\s*:\s*X+\s*$', re.IGNORECASE)
    hoy = datetime.now().date()
    unidades_por_parcial = ConfiguracionInstitucional.actual().unidades_por_parcial or 1

    materias_con_retraso = set()
    unidades = Unidad.objects.filter(materia__in=materias_qs).select_related('materia').prefetch_related(
        'materia__profesores__fechas_parciales'
    )
    for unidad in unidades:
        coincide = patron_placeholder.match(unidad.nombre or '')
        if not coincide:
            continue
        numero_ut = int(coincide.group(1))

        fechas = None
        for profesor in unidad.materia.profesores.all():
            if hasattr(profesor, 'fechas_parciales'):
                fechas = profesor.fechas_parciales
                break
        # Sin ningún profesor con FechasParciales: igual se evalúa con el default
        # institucional del año en curso (fechas=None -> _inicios_parciales_de lo resuelve).

        inicios = _inicios_parciales_de(fechas, hoy.year)
        parcial_actual = sum(1 for inicio in inicios if inicio and inicio <= hoy)
        if parcial_actual == 0:
            continue  # todavía no empezó ni el primer parcial

        max_ut_esperada = parcial_actual * unidades_por_parcial
        if numero_ut <= max_ut_esperada:
            materias_con_retraso.add(unidad.materia_id)

    return len(materias_con_retraso)


def _rangos_parciales_de(fechas, anio):
    """[(p1_inicio, p1_fin), ..., (p4_inicio, p4_fin)], con el default institucional (ver
    _inicios_parciales_de) para cualquier campo que `fechas` no tenga configurado."""
    rangos = []
    for i in range(1, 5):
        inicio = getattr(fechas, f'p{i}_inicio', None) if fechas else None
        fin = getattr(fechas, f'p{i}_fin', None) if fechas else None
        inicio_default, fin_default = _rango_parcial_default(i, anio)
        rangos.append((inicio or inicio_default, fin or fin_default))
    return rangos


def _materias_con_menos_tareas(materias_qs):
    """Datos crudos para el gráfico de "materias con menos tareas asignadas" de Resumen:
    UNA fila por materia con al menos una tarea con apertura o cierre dentro del plazo de
    algún parcial (con el default institucional si el profesor no configuró fechas) - así
    una tarea vieja fuera de cualquier parcial no infla ni desinfla el conteo de nadie.

    Devuelve la lista CRUDA (sin promediar ni recortar a un top-N): el promedio varía
    mucho de una carrera a otra, así que calcularlo acá mezclando todas las carreras
    distorsionaba el resultado (decisión 2026-11-25) - el promedio, el filtro por carrera y
    el recorte a "las N más bajas" se hacen en el frontend (resumen.html), sobre esta misma
    lista, para que cambiar de carrera no implique otra consulta al servidor. Solo se
    excluyen las materias en 0 (sin tareas cargadas todavía - no son "las que menos tienen",
    son las que no se extrajeron, y mezclarlas hundía cualquier promedio cerca de cero).

    Restringido a la gestión del año EN CURSO (decisión 2026-11-25): FechasParciales
    guarda una sola fila por profesor, no una por gestión/año - sus fechas reflejan "ahora",
    así que comparar una materia de una gestión vieja contra esas fechas subcontaría sus
    tareas (quedarían fuera de rango aunque se hayan entregado a tiempo en su propia
    gestión). Evaluar solo la gestión actual evita ese desfasaje sin tocar el modelo de
    datos. Los paralelos (misma sigla, distinto grupo/turno, ej. 4 materias "SIS-EDD-203")
    quedan separados a propósito, sin promediarlos entre sí - grupo y turno van en la
    etiqueta para distinguirlos."""
    hoy_anio = datetime.now().year
    materias_qs = materias_qs.filter(gestion=hoy_anio)
    materias = list(materias_qs.select_related('carrera').prefetch_related('profesores__fechas_parciales'))
    conteos = {m.id: 0 for m in materias}

    rangos_por_materia = {}
    for m in materias:
        fechas = None
        for profesor in m.profesores.all():
            if hasattr(profesor, 'fechas_parciales'):
                fechas = profesor.fechas_parciales
                break
        rangos_por_materia[m.id] = _rangos_parciales_de(fechas, hoy_anio)

    # Solo 'assign' (tareas con entrega) - mismo criterio que la sobrecarga y que el KPI
    # "Actividades" de Resumen (decisión 2026-11-27), para no comparar cargas de trabajo
    # mezclando material de apoyo o recursos que un estudiante no entrega.
    tareas = Tarea.objects.filter(tipo='assign', unidad__materia__in=materias_qs).select_related('unidad__materia')
    for t in tareas:
        materia_id = t.unidad.materia_id
        if materia_id not in conteos:
            continue
        fechas_tarea = [f for f in (parse_date_string(t.apertura), parse_date_string(t.cierre)) if f]
        if not fechas_tarea:
            continue
        rangos = rangos_por_materia.get(materia_id, [])
        if any(inicio <= f <= fin for f in fechas_tarea for inicio, fin in rangos):
            conteos[materia_id] += 1

    filas = []
    for m in materias:
        count = conteos[m.id]
        if count <= 0:
            continue
        filas.append({
            'etiqueta': ' '.join(filter(None, [m.sigla or m.nombre, m.grupo, m.turno])),
            'nombre_completo': m.nombre,
            'tareas': count,
            'carrera_id': m.carrera_id,
            'carrera_nombre': m.carrera.nombre if m.carrera else 'Sin carrera',
        })
    filas.sort(key=lambda f: (f['tareas'], f['etiqueta']))
    return {'materias': filas}


def _estudiantes_sobrecarga(materias_qs, anio=None):
    """UNA sola fuente de verdad para "sobrecarga" (ver README §11, C14): estudiante con
    `sobrecarga_tareas_minimas` tareas pendientes de entregar (vencidas + abiertas) o
    más, Y en banda de riesgo alto según el modelo de acumulación. Usado tanto por
    Resumen (KPI) como por Alertas (detalle), para que nunca muestren números distintos.
    `anio` filtra por Materia.gestion (una materia de 2025 no debería inflar el conteo de
    la gestión actual). Devuelve (calculada, filas): calculada=False si todavía no se
    corrió el modelo (no mostrar nada de sobrecarga en ese caso, ni en Resumen ni en
    Alertas)."""
    if not PrediccionRiesgo.objects.filter(tipo_modelo=PrediccionRiesgo.ACUMULACION).exists():
        return False, []

    if anio:
        materias_qs = materias_qs.filter(gestion=anio)

    config_inst = ConfiguracionInstitucional.actual()
    ahora = datetime.now()

    # Separado en dos contadores (más comprensible que un solo "pendientes" mezclado):
    # cuántas de sus tareas sin entregar ya vencieron vs. cuántas todavía están abiertas.
    abiertas_por_estudiante = defaultdict(int)
    vencidas_por_estudiante = defaultdict(int)
    for e in _entregas_pendientes_qs(materias_qs).values_list('estudiante_id', 'tarea__cierre'):
        estudiante_id, cierre_texto = e
        dias, _grupo = _clasificar_por_cierre(cierre_texto, ahora)
        if dias is None:
            continue
        if dias >= 0:
            abiertas_por_estudiante[estudiante_id] += 1
        else:
            vencidas_por_estudiante[estudiante_id] += 1

    estudiantes_riesgo_alto = set(
        PrediccionRiesgo.objects.filter(
            tipo_modelo=PrediccionRiesgo.ACUMULACION, banda=PrediccionRiesgo.ALTO,
            tarea__unidad__materia__in=materias_qs,
        ).values_list('estudiante_id', flat=True).distinct()
    )

    # Dato cualitativo (como ya tiene "Inactividad según el modelo"): probabilidad
    # PROMEDIO entre todas sus tareas abiertas evaluadas, y la banda de esa probabilidad -
    # no necesariamente "alto" siempre, aunque para entrar a esta lista alcance con que
    # UNA sola tarea puntual esté en banda alta.
    probabilidades_por_estudiante = defaultdict(list)
    for est_id, prob in PrediccionRiesgo.objects.filter(
        tipo_modelo=PrediccionRiesgo.ACUMULACION, tarea__unidad__materia__in=materias_qs,
    ).values_list('estudiante_id', 'probabilidad'):
        probabilidades_por_estudiante[est_id].append(prob)

    nombres_por_id = dict(Estudiante.objects.values_list('id', 'nombre'))
    todos_los_ids = set(abiertas_por_estudiante) | set(vencidas_por_estudiante)
    filas = []
    for est_id in todos_los_ids:
        abiertas = abiertas_por_estudiante.get(est_id, 0)
        vencidas = vencidas_por_estudiante.get(est_id, 0)
        total = abiertas + vencidas
        if total < config_inst.sobrecarga_tareas_minimas or est_id not in estudiantes_riesgo_alto:
            continue
        probs = probabilidades_por_estudiante.get(est_id) or [0.0]
        probabilidad_promedio = sum(probs) / len(probs)
        filas.append({
            'estudiante_id': est_id,
            'estudiante__nombre': nombres_por_id.get(est_id, '—'),
            'pendientes': total,
            'abiertas': abiertas,
            'vencidas': vencidas,
            'probabilidad': round(probabilidad_promedio, 2),
            'banda': config_inst.banda_de(probabilidad_promedio),
        })
    filas.sort(key=lambda f: -f['pendientes'])
    return True, filas


@login_required
@requiere_rol(*ROLES_STAFF)
def alertas_view(request):
    # Alertas detalladas: sobrecarga (modelo de acumulación), inactividad real (estática)
    # e inactividad según el modelo. `anio` (Materia.gestion) filtra toda la pantalla -
    # una materia de una gestión vieja no debería inflar las alertas de la actual.
    detalles = {}
    anio = request.GET.get('anio') or ''
    try:
        materias_qs = materias_visibles(request.user)
        if anio:
            materias_qs = materias_qs.filter(gestion=anio)

        detalles['sobrecarga_calculada'], detalles['estudiantes_sobrecarga'] = _estudiantes_sobrecarga(materias_qs)

        # Inactividad estática (acceso real a Moodle, AccesoCurso) - no depende de ningún
        # modelo, disponible apenas se corrió "4. Extraer último acceso".
        detalles['inactivos_general'] = reportes.estudiantes_inactivos_general(materias_qs)
        detalles['inactivos_por_materia'] = reportes.estudiantes_inactivos_por_materia(materias_qs)

        # Inactividad según el modelo (referencial, se muestra tal cual si ya se corrió).
        estudiantes_visibles_ids = Estudiante.objects.filter(
            entregas__tarea__unidad__materia__in=materias_qs
        ).values_list('id', flat=True).distinct()
        detalles['inactividad_modelo'] = list(
            PrediccionRiesgo.objects.filter(
                tipo_modelo=PrediccionRiesgo.INACTIVIDAD, estudiante_id__in=estudiantes_visibles_ids,
            )
            .select_related('estudiante')
            .order_by('-probabilidad')
            .values('estudiante__nombre', 'probabilidad', 'banda')[:200]
        )

    except Exception:
        traceback.print_exc()
        detalles = {}

    context = {
        'alertas_detalle': detalles,
        'gestiones_filtro': Materia.objects.order_by('-gestion').values_list('gestion', flat=True).distinct(),
        'anio_seleccionado': anio,
    }
    return render(request, 'web/alertas.html', context)


@login_required
@requiere_rol(*ROLES_STAFF)
@require_http_methods(['GET'])
def sobrecarga_detalle_estudiante(request, estudiante_id):
    """JSON para el modal "Ver tareas" de la fila de un estudiante en "Estudiantes con
    sobrecarga": sus tareas sin entregar (vencidas + abiertas), agrupadas por cercanía de
    fecha de cierre - pensado para poder mostrar, con datos reales, que el cálculo no
    depende de fechas ni muy lejanas ni muy próximas."""
    estudiante = Estudiante.objects.filter(pk=estudiante_id).first()
    if not estudiante:
        return JsonResponse({'error': 'No se encontró ese estudiante.'}, status=404)

    materias_qs = materias_visibles(request.user)
    anio = request.GET.get('anio') or ''
    if anio:
        materias_qs = materias_qs.filter(gestion=anio)

    probabilidades_por_tarea = dict(
        PrediccionRiesgo.objects.filter(
            tipo_modelo=PrediccionRiesgo.ACUMULACION, estudiante=estudiante,
        ).values_list('tarea_id', 'probabilidad')
    )

    ahora = datetime.now()
    grupos = {'vencidas_hace_mucho': [], 'vencidas_recientes': [], 'por_vencer_pronto': [], 'por_vencer_lejos': []}
    for e in _entregas_pendientes_qs(materias_qs, estudiante=estudiante):
        dias, grupo = _clasificar_por_cierre(e.tarea.cierre, ahora)
        if grupo is None:
            continue
        grupos[grupo].append({
            'materia': e.tarea.unidad.materia.nombre,
            'titulo': e.tarea.titulo,
            'url': e.tarea.url,
            'apertura': e.tarea.apertura or '—',
            'cierre': e.tarea.cierre or '—',
            'dias': dias,
            'probabilidad': probabilidades_por_tarea.get(e.tarea_id),
        })

    for lista in grupos.values():
        lista.sort(key=lambda f: f['dias'])

    return JsonResponse({'estudiante': estudiante.nombre, 'grupos': grupos})




@login_required
@requiere_rol(*ROLES_GESTION)
@require_http_methods(['GET', 'POST'])
def predicciones_view(request):
    error = None

    if request.method == 'POST':
        if not es_administrador(request.user):
            error = 'Solo una cuenta Administrador puede generar el dataset.'
        else:
            try:
                from django.core.management import call_command
                salida = StringIO()
                call_command('exportar_dataset_ml', stdout=salida)
                request.session['predicciones_flash'] = {'detalle': salida.getvalue()}
            except Exception as exc:
                error = str(exc)
                traceback.print_exc()
        if error:
            request.session['predicciones_flash'] = {'error': error}
        return redirect('predicciones')

    flash = request.session.pop('predicciones_flash', None) or {}

    def _info_dataset(ruta):
        if not os.path.exists(ruta):
            return False, None, None
        with open(ruta, encoding='utf-8') as archivo:
            filas = max(sum(1 for _ in archivo) - 1, 0)  # -1 por el encabezado
        generado_en = dj_timezone.make_aware(
            datetime.fromtimestamp(os.path.getmtime(ruta))
        )
        return True, filas, generado_en

    acum_existe, acum_filas, acum_generado_en = _info_dataset(config.CSV_DATASET_ACUMULACION)
    inact_existe, inact_filas, inact_generado_en = _info_dataset(config.CSV_DATASET_INACTIVIDAD)

    config_inst = ConfiguracionInstitucional.actual()
    ultima_prediccion = PrediccionRiesgo.objects.order_by('-calculado_en').values_list('calculado_en', flat=True).first()

    context = {
        'es_administrador': es_administrador(request.user),
        'puede_gestionar': get_rol(request.user) in ROLES_GESTION,
        'acum_existe': acum_existe,
        'acum_filas': acum_filas,
        'acum_generado_en': acum_generado_en,
        'inact_existe': inact_existe,
        'inact_filas': inact_filas,
        'inact_generado_en': inact_generado_en,
        'flash_detalle': flash.get('detalle'),
        'flash_error': flash.get('error'),
        'config_inst': config_inst,
        'ultima_prediccion': ultima_prediccion,
        'total_predicciones_acumulacion': PrediccionRiesgo.objects.filter(tipo_modelo=PrediccionRiesgo.ACUMULACION).count(),
        'total_predicciones_inactividad': PrediccionRiesgo.objects.filter(tipo_modelo=PrediccionRiesgo.INACTIVIDAD).count(),
    }
    return render(request, 'web/predicciones.html', context)


@login_required
@requiere_rol(PerfilUsuario.ADMINISTRADOR)
@require_http_methods(['GET'])
def predicciones_descargar_csv(request, dataset):
    rutas = {
        'acumulacion': (config.CSV_DATASET_ACUMULACION, 'dataset_riesgo_acumulacion.csv'),
        'inactividad': (config.CSV_DATASET_INACTIVIDAD, 'dataset_riesgo_inactividad.csv'),
    }
    if dataset not in rutas:
        return redirect('predicciones')
    ruta, nombre_archivo = rutas[dataset]
    if not os.path.exists(ruta):
        request.session['predicciones_flash'] = {
            'error': 'Todavía no se generó el dataset. Usá "Generar dataset" primero.'
        }
        return redirect('predicciones')
    return FileResponse(
        open(ruta, 'rb'),
        as_attachment=True,
        filename=nombre_archivo,
        content_type='text/csv',
    )


@login_required
@requiere_rol(*ROLES_GESTION)
@require_http_methods(['POST'])
def recalcular_predicciones(request):
    """Botón 'Recalcular predicciones' (/predicciones/): corre los 2 modelos ya
    entrenados (services/ml/predictor.py) sobre el estado actual de la base y pisa por
    completo las PrediccionRiesgo de cada tipo - nunca se recalculan en cada vista.
    Disponible para Administrador y Decano, no para Docente (mismo criterio que el resto
    de las pantallas de gestión). No usa el candado de extracción: no toca Moodle, solo
    lee la base y escribe en ella."""
    try:
        from services.ml import predictor
        config_inst = ConfiguracionInstitucional.actual()

        acumulacion = predictor.predicciones_acumulacion()
        PrediccionRiesgo.objects.filter(tipo_modelo=PrediccionRiesgo.ACUMULACION).delete()
        PrediccionRiesgo.objects.bulk_create([
            PrediccionRiesgo(
                estudiante_id=estudiante_id, tarea_id=tarea_id,
                tipo_modelo=PrediccionRiesgo.ACUMULACION,
                probabilidad=probabilidad, banda=config_inst.banda_de(probabilidad),
            )
            for estudiante_id, tarea_id, probabilidad in acumulacion
        ])

        inactividad = predictor.predicciones_inactividad()
        PrediccionRiesgo.objects.filter(tipo_modelo=PrediccionRiesgo.INACTIVIDAD).delete()
        PrediccionRiesgo.objects.bulk_create([
            PrediccionRiesgo(
                estudiante_id=estudiante_id, tipo_modelo=PrediccionRiesgo.INACTIVIDAD,
                probabilidad=probabilidad, banda=config_inst.banda_de(probabilidad),
            )
            for estudiante_id, probabilidad in inactividad
        ])

        return JsonResponse({
            'action_result': {
                'title': 'Predicciones recalculadas',
                'detail': (
                    f'{len(acumulacion)} tarea(s) abierta(s) evaluadas con el modelo de '
                    f'acumulación, {len(inactividad)} estudiante(s) evaluados con el '
                    f'modelo de inactividad.'
                ),
            },
        })
    except Exception as exc:
        traceback.print_exc()
        return JsonResponse({'error': str(exc)}, status=400)


@login_required
@requiere_rol(*ROLES_GESTION)
@require_http_methods(['POST'])
def guardar_configuracion_predicciones(request):
    """Config de bandas de riesgo (bajo/medio/alto) y del mínimo de tareas pendientes
    para "sobrecarga" (ver ConfiguracionInstitucional) - no reentrena ni recalcula nada,
    solo cambia cómo se traduce la probabilidad ya guardada en PrediccionRiesgo. Hay que
    apretar "Recalcular predicciones" aparte para que el cambio de banda se note en las
    predicciones ya guardadas."""
    config_inst = ConfiguracionInstitucional.actual()
    try:
        medio = Decimal(request.POST.get('banda_riesgo_medio_desde', config_inst.banda_riesgo_medio_desde))
        alto = Decimal(request.POST.get('banda_riesgo_alto_desde', config_inst.banda_riesgo_alto_desde))
        minimas = int(request.POST.get('sobrecarga_tareas_minimas', config_inst.sobrecarga_tareas_minimas))
    except (InvalidOperation, ValueError, TypeError):
        return JsonResponse({'error': 'Valores inválidos.'}, status=400)

    if not (0 <= medio <= 1 and 0 <= alto <= 1):
        return JsonResponse({'error': 'Las bandas deben estar entre 0 y 1.'}, status=400)
    if medio >= alto:
        return JsonResponse({'error': 'La banda "medio" debe ser menor que la banda "alto".'}, status=400)
    if minimas < 1:
        return JsonResponse({'error': 'El mínimo de tareas para sobrecarga debe ser al menos 1.'}, status=400)

    config_inst.banda_riesgo_medio_desde = medio
    config_inst.banda_riesgo_alto_desde = alto
    config_inst.sobrecarga_tareas_minimas = minimas
    config_inst.save(update_fields=[
        'banda_riesgo_medio_desde', 'banda_riesgo_alto_desde', 'sobrecarga_tareas_minimas',
    ])
    return JsonResponse({'ok': True})


def _materias_qs_reportes(request):
    return Materia.objects.all() if es_administrador(request.user) else materias_visibles(request.user)


@login_required
@requiere_rol(*ROLES_STAFF, PerfilUsuario.VISITANTE)
def reportes_view(request):
    materias_qs = _materias_qs_reportes(request)

    # Un Docente ve reportes de SUS estudiantes, no de otros docentes (seria mirar el
    # trabajo de un colega) - Decano/Administrador/Visitante siguen viendo las 3 secciones
    # completas. "Tareas asignadas"/"Material de apoyo" son reportes sobre OTROS docentes
    # por definicion, asi que se ocultan enteras en vez de filtrarlas.
    rol = get_rol(request.user)
    es_docente = rol == PerfilUsuario.DOCENTE
    ver_secciones_docente = not es_docente
    # Visitante es de solo lectura: ve "Tareas asignadas" (igual que Decano/Admin), pero no
    # "Material de apoyo" (archivos/enlaces de docentes, pensado para gestión interna, no
    # para mostrar a alguien externo) - decisión 2026-11-28.
    mostrar_material = ver_secciones_docente and rol != PerfilUsuario.VISITANTE
    mostrar_descargas = rol != PerfilUsuario.VISITANTE

    rol_acceso = 'estudiante' if es_docente else request.GET.get('rol_acceso', 'todos')
    materia_acceso = request.GET.get('materia_acceso', '')
    docente_tareas = request.GET.get('docente_tareas', '') if ver_secciones_docente else ''
    docente_material = request.GET.get('docente_material', '') if mostrar_material else ''

    # Pestañas en vez de las 3 secciones renderizadas siempre juntas (encontrado 2026-11-24:
    # /reportes/ pesaba 1.23MB y tardaba varios segundos, con las ~2300 filas de las 3
    # secciones ya en el HTML apenas se entraba a la página). Ahora solo se calculan/
    # renderizan los datos de la pestaña activa - "Tareas"/"Material" ni se consultan hasta
    # que el usuario hace click en esa pestaña (recarga la página con ?tab=). Sin ajax: la
    # descarga en Excel/PDF (reportes_descargar) es una vista aparte que ya recalculaba sus
    # propios datos on-demand, así que no la toca este cambio.
    tab = request.GET.get('tab', 'acceso')
    tabs_permitidas = ('acceso', 'tareas', 'material') if mostrar_material else ('acceso', 'tareas')
    if not ver_secciones_docente or tab not in tabs_permitidas:
        tab = 'acceso'

    filas_acceso = datos_reporte_acceso(materias_qs, rol_acceso, materia_acceso) if tab == 'acceso' else None
    filas_tareas = datos_reporte_contenido(materias_qs, 'assign', docente_tareas) if tab == 'tareas' else None
    filas_material = datos_reporte_contenido(materias_qs, 'url', docente_material) if tab == 'material' else None

    context = {
        'materias_disponibles': materias_qs.order_by('nombre'),
        'docentes_disponibles': Profesor.objects.filter(materias__in=materias_qs).distinct().order_by('nombre'),
        'rol_acceso': rol_acceso,
        'materia_acceso': materia_acceso,
        'docente_tareas': docente_tareas,
        'docente_material': docente_material,
        'ver_secciones_docente': ver_secciones_docente,
        'mostrar_material': mostrar_material,
        'mostrar_descargas': mostrar_descargas,
        'tab': tab,
        'filas_acceso': filas_acceso,
        'filas_tareas': filas_tareas,
        'filas_material': filas_material,
    }
    return render(request, 'web/reportes.html', context)


@login_required
@requiere_rol(*ROLES_STAFF, PerfilUsuario.VISITANTE)
def reportes_descargar(request, tipo, formato):
    if tipo not in REPORTES_DISPONIBLES:
        return JsonResponse({'error': 'Reporte desconocido.'}, status=404)
    if formato not in ('excel', 'pdf'):
        return JsonResponse({'error': 'Formato desconocido.'}, status=404)

    # Mismo criterio que reportes_view: un Docente no baja reportes sobre otros docentes, y
    # Visitante (solo lectura) no descarga nada - esto se revalida aca por si alguien arma
    # la URL de descarga a mano, sin pasar por el template (que ya oculta esos botones).
    rol = get_rol(request.user)
    es_docente = rol == PerfilUsuario.DOCENTE
    if es_docente and tipo in ('tareas', 'material'):
        return JsonResponse({'error': 'No tenés acceso a ese reporte.'}, status=403)
    if rol == PerfilUsuario.VISITANTE:
        return JsonResponse({'error': 'El acceso de Visitante es de solo lectura, no permite descargar reportes.'}, status=403)

    materias_qs = _materias_qs_reportes(request)
    # `q`: lo que haya escrito en el cuadro de búsqueda de DataTables en ese momento (ver
    # reportes.html) - la descarga baja lo filtrado/buscado en pantalla, no el reporte
    # entero sin filtrar (decisión 2026-11-28). Vacío si no buscó nada.
    q = request.GET.get('q', '')
    if tipo == 'acceso':
        rol_acceso = 'estudiante' if es_docente else request.GET.get('rol_acceso', 'todos')
        filas = datos_reporte_acceso(materias_qs, rol_acceso, request.GET.get('materia_acceso', ''), q)
    else:
        filas = datos_reporte_contenido(
            materias_qs,
            'assign' if tipo == 'tareas' else 'url',
            request.GET.get('docente_tareas' if tipo == 'tareas' else 'docente_material', ''),
            q,
        )

    if formato == 'excel':
        buffer = generar_excel_reporte(tipo, filas)
        return FileResponse(
            buffer, as_attachment=True, filename=f'reporte_{tipo}.xlsx',
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
    buffer = generar_pdf_reporte(tipo, filas)
    return FileResponse(buffer, as_attachment=True, filename=f'reporte_{tipo}.pdf', content_type='application/pdf')


CATEGORIAS_PESO = ['mitek', 'etek', 'training', 'designlab', 'examen']
CATEGORIA_LABELS = {
    'mitek': 'Mi-Tek',
    'etek': 'E-Tek',
    'training': 'Training',
    'designlab': 'Design Lab',
    'examen': 'Examen',
}


def config_tareas_de(profesor):
    """Config de parciales/pesos del `profesor` dado, leida de las tablas normalizadas
    FechasParciales y PesosCategorias (data/models.py) - una fila por profesor en cada
    una, columnas fijas en vez de un blob JSON. Devuelve el mismo shape de dict que
    `run_scraping.asignacion_tareas()` ya esperaba ({'rangos_parciales': [...],
    'pesos_default': {...}}), asi esa funcion no tuvo que cambiar."""
    fechas, pesos_row = asegurar_config_tareas_default(profesor)
    rangos = [
        {
            'parcial': i,
            'inicio': getattr(fechas, f'p{i}_inicio', None).isoformat() if fechas and getattr(fechas, f'p{i}_inicio', None) else None,
            'fin': getattr(fechas, f'p{i}_fin', None).isoformat() if fechas and getattr(fechas, f'p{i}_fin', None) else None,
        }
        for i in range(1, 5)
    ]

    pesos = {cat: getattr(pesos_row, cat, 0) if pesos_row else 0 for cat in CATEGORIAS_PESO}

    return {'rangos_parciales': rangos, 'pesos_default': pesos}


@login_required
@requiere_rol(*ROLES_STAFF)
def configuracion_view(request):
    """Reemplaza al config_tareas.json que antes solo se editaba a mano y era compartido
    por todos (ver Versioines Demo/moodle_app_async/core/config_tareas.json) - ahora cada
    profesor tiene su propia config en Profesor.config_tareas. Los rangos de fecha de cada
    parcial y los pesos por categoria de tarea (Mi-Tek/E-Tek/Training/Design Lab/Examen)
    son lo que "3. Asignar tareas" (run_asignacion_web -> run_scraping.asignacion_tareas())
    usa para construir asignacion.json."""
    error = None
    saved = False
    # La guía arranca sola mientras esté pendiente, o a pedido desde "Guía de uso" (?tour=1).
    tour = contexto_tour(
        'configuracion' if request.GET.get('tour') == '1' or tour_pendiente(request) else None
    )

    es_admin = es_administrador(request.user)
    if es_admin and request.method == 'POST' and request.POST.get('accion') == 'toggle_visitante':
        # Seccion aparte (ver configuracion.html), solo para Administrador: prende/apaga el
        # boton "Visitante" del login (ConfiguracionInstitucional, fila unica). No toca
        # nada de FechasParciales/PesosCategorias del profesor actual, asi que se maneja
        # con su propio redirect en vez de mezclarse con el resto del POST de abajo.
        config_inst = ConfiguracionInstitucional.actual()
        config_inst.visitante_habilitado = not config_inst.visitante_habilitado
        config_inst.save(update_fields=['visitante_habilitado'])
        return redirect('configuracion')
    if es_admin and request.method == 'POST' and request.POST.get('accion') == 'toggle_mensajes_detallados':
        # Popups de resultado (SweetAlert) de extracción/importación: mensaje completo vs.
        # resumen corto por defecto - ver mostrarResultado en base.html. Mismo patrón que
        # toggle_visitante.
        config_inst = ConfiguracionInstitucional.actual()
        config_inst.mensajes_resultado_detallados = not config_inst.mensajes_resultado_detallados
        config_inst.save(update_fields=['mensajes_resultado_detallados'])
        return redirect('configuracion')
    if es_admin and request.method == 'POST' and request.POST.get('accion') == 'guardar_unidades_por_parcial':
        # "Materias con retraso" (Resumen): cuantas Unidades (UT) cubre cada parcial - ver
        # _materias_con_retraso en web/views.py. Institucional, igual que visitante_habilitado.
        config_inst = ConfiguracionInstitucional.actual()
        try:
            valor = int(request.POST.get('unidades_por_parcial', '').strip())
            if valor < 1:
                raise ValueError
            config_inst.unidades_por_parcial = valor
            config_inst.save(update_fields=['unidades_por_parcial'])
        except (ValueError, TypeError):
            pass
        return redirect('configuracion')
    visitante_habilitado = ConfiguracionInstitucional.actual().visitante_habilitado
    unidades_por_parcial = ConfiguracionInstitucional.actual().unidades_por_parcial

    profesor = get_current_profesor(request)
    if profesor is None:
        context = {
            'error': (
                'Tu cuenta no está vinculada a ningún Profesor todavía, así que no hay '
                'dónde guardar esta configuración. Iniciá sesión con un usuario que '
                'coincida con un docente registrado.'
            ),
            'rangos_parciales': [],
            'pesos_rows': [],
            'total_pesos': 0,
            'saved': False,
            'extension_version': extension_version(),
            'tour': tour,
            'es_admin': es_admin,
            'visitante_habilitado': visitante_habilitado,
            'unidades_por_parcial': unidades_por_parcial,
        }
        return render(request, 'web/configuracion.html', context)

    config_actual = config_tareas_de(profesor)

    if request.method == 'POST' and request.POST.get('accion') == 'restablecer':
        # "Restablecer y guardar": pisa lo que haya con el default institucional del año en
        # curso (ver asegurar_config_tareas_default) - a diferencia del guardado normal de
        # abajo, acá no se leen los inputs del form, se ignora lo que el docente haya
        # tocado sin enviar.
        asegurar_config_tareas_default(profesor, forzar=True)
        config_actual = config_tareas_de(profesor)
        saved = True
    elif request.method == 'POST':
        try:
            rangos = []
            for i in range(1, 5):
                inicio = request.POST.get(f'parcial_{i}_inicio', '').strip() or None
                fin = request.POST.get(f'parcial_{i}_fin', '').strip() or None
                if inicio and fin and inicio > fin:
                    raise ValueError(f'El Parcial {i} tiene la fecha de inicio después de la de fin.')
                rangos.append({'parcial': i, 'inicio': inicio, 'fin': fin})

            pesos = {}
            for cat in CATEGORIAS_PESO:
                valor = request.POST.get(f'peso_{cat}', '0').strip()
                peso = int(valor) if valor else 0
                if peso < 0:
                    raise ValueError('Los pesos no pueden ser negativos.')
                pesos[cat] = peso

            fechas_kwargs = {}
            for r in rangos:
                i = r['parcial']
                fechas_kwargs[f'p{i}_inicio'] = r['inicio']
                fechas_kwargs[f'p{i}_fin'] = r['fin']
            FechasParciales.objects.update_or_create(profesor=profesor, defaults=fechas_kwargs)
            PesosCategorias.objects.update_or_create(profesor=profesor, defaults=pesos)

            config_actual = {'rangos_parciales': rangos, 'pesos_default': pesos}
            saved = True
        except ValueError as exc:
            error = str(exc) if str(exc) else 'Los pesos deben ser números enteros.'

    pesos_rows = [
        {'cat': cat, 'label': CATEGORIA_LABELS[cat], 'peso': config_actual['pesos_default'][cat]}
        for cat in CATEGORIAS_PESO
    ]

    context = {
        'rangos_parciales': config_actual['rangos_parciales'],
        'pesos_rows': pesos_rows,
        'total_pesos': sum(config_actual['pesos_default'].values()),
        'saved': saved,
        'error': error,
        'extension_version': extension_version(),
        'tour': tour,
        'es_admin': es_admin,
        'visitante_habilitado': visitante_habilitado,
        'unidades_por_parcial': unidades_por_parcial,
    }
    return render(request, 'web/configuracion.html', context)


@login_required
@requiere_rol(PerfilUsuario.ADMINISTRADOR)
def exportar_base_datos(request):
    """Descarga un volcado JSON de las tablas academicas ("data", ver data/models.py) para
    diagnosticar casos como materias que parecen duplicadas entre el local y el servidor -
    es el formato que mas facil se puede leer y cruzar para revisar algo asi. A proposito
    SOLO el app "data": deja afuera auth/sessions/admin, asi nunca viaja un hash de
    contraseña ni nada de sesiones - PerfilUsuario sigue señalando a su User por id, sin
    exponer la cuenta en si."""
    buffer = StringIO()
    call_command('dumpdata', 'data', indent=2, stdout=buffer)
    nombre = f"centralizador_datos_{dj_timezone.now():%Y%m%d_%H%M}.json"
    return FileResponse(
        BytesIO(buffer.getvalue().encode('utf-8')),
        as_attachment=True, filename=nombre, content_type='application/json',
    )


def extension_privacidad_view(request):
    """Politica de privacidad de la extension de Chrome "Captura cookie Moodle" (ver
    chrome_extension/) - pagina publica a proposito (sin @login_required): la Chrome Web
    Store la exige como requisito de publicacion y el revisor de Google no esta logueado
    en Centralizador."""
    return render(request, 'web/extension_privacidad.html')


def parse_date_string(fecha_str):
    if not fecha_str:
        return None
    try:
        partes = fecha_str.split(',')

        # "7 de julio de 2025"
        fecha_texto = partes[1].strip()

        dia, _, resto = fecha_texto.partition(' de ')
        mes, _, anio = resto.partition(' de ')

        return datetime(
            int(anio),
            MESES[mes.lower()],
            int(dia)
        ).date()

    except Exception as e:
        print("Error fecha:", fecha_str, e)
        return None