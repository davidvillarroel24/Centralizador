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
    materias = Materia.objects.filter(activo=True).select_related('carrera').prefetch_related('profesores').order_by('nombre')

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
            return redirect(url_guia_uso())
    context = {
        'message': message,
        'error': error,
        'nombres_profesores': json.dumps(nombres_profesores).replace('</', '<\\/'),
    }
    return render(request, 'web/register.html', context)


def login_view(request):
    if request.user.is_authenticated:
        return redirect('resumen')
    error = None
    visitante_habilitado = ConfiguracionInstitucional.actual().visitante_habilitado
    nombres_profesores = json.dumps(
        list(Profesor.objects.exclude(nombre='').order_by('nombre').values_list('nombre', flat=True))
    ).replace('</', '<\\/')
    if request.method == 'POST':
        if request.POST.get('accion') == 'visitante':
            if not visitante_habilitado:
                error = 'El acceso de Visitante no está habilitado ahora mismo.'
            else:
                login(request, get_or_crear_visitante_compartido())
                return redirect('resumen')
        else:
            username = request.POST.get('username', '').strip()
            password = request.POST.get('password', '').strip()
            user = authenticate(request, username=username, password=password)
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
    if get_rol(request.user) not in ROLES_STAFF:
        return False
    profesor = get_current_profesor(request)
    return bool(profesor) and profesor.tour_visto_en is None


def contexto_tour(iniciar):
    return {
        'iniciar': iniciar,
        'url_visto': reverse('tour_visto'),
        'url_extraccion': f"{reverse('dashboard')}?tour=extraccion",
        'url_configuracion': url_guia_uso(),
    }


@login_required
@require_http_methods(['POST'])
def tour_visto(request):
    profesor = get_current_profesor(request)
    if profesor:
        profesor.tour_visto_en = dj_timezone.now()
        profesor.save(update_fields=['tour_visto_en'])
    return JsonResponse({'ok': True})


def logout_view(request):
    profesor = get_current_profesor(request)
    if profesor and profesor.moodle_cookie_cifrada:
        profesor.borrar_cookie()
    logout(request)
    return redirect('login')


def normalize_asignatura(value):
    return str(value or '').strip().lower()


def filter_courses_by_role(request, courses, role='all'):
    current_profesor = get_current_profesor(request)

    docente_materias = {
        normalize_asignatura(m)
        for m in current_profesor.materias.values_list('moodle_nombre', flat=True)
    } if current_profesor else set()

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

    return [
        course for course in courses
        if normalize_asignatura(course.get('asignatura')) in docente_materias
        or course.get('id') in estudiante_ids
    ]


def tiene_cursos_como(request, rol_moodle):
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
    import_result = import_tareas_from_json()
    return {
        'title': 'Tareas importadas a BD',
        'detail': f'Importación a la base de datos completada: {import_result}.',
        'count': None,
    }


def run_asignacion_web(selected_ids, profesor):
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
    import_result = import_asignacion_from_json()
    return {
        'title': 'Asignación importada a BD',
        'detail': f'Importación a la base de datos completada: {import_result}.',
        'count': None,
    }


def run_reasignar_automatico_web(selected_ids, profesor):
    pasos = []
    resultado = run_asignacion_web(selected_ids, profesor)
    pasos.append(resultado['detail'])
    resultado = run_importar_asignacion_web()
    pasos.append(resultado['detail'])
    return {'title': 'Asignación recalculada', 'detail': ' | '.join(pasos), 'count': None}


def run_extraer_carreras_web(cookie, stop_event=None):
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
    import_result = import_estudiantes_from_json()
    return {
        'title': 'Estudiantes importados a BD',
        'detail': f'Importación a la base de datos completada: {import_result}.',
        'count': None,
    }


def run_participantes_web(selected_ids, cookie, stop_event=None):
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
    base = materia.sigla or materia.nombre
    return re.sub(r'[^A-Za-z0-9]+', '-', base).strip('-') or f'materia_{materia.id}'


@login_required
@requiere_rol(*ROLES_STAFF)
@csrf_protect
@require_http_methods(['POST'])
def guardar_cookie_extension(request):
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
    candado = extraction_lock.current_lock()
    return JsonResponse({
        'en_curso': bool(candado),
        'paso_actual': candado.paso_actual if candado else '',
        'usuario': candado.usuario if candado else '',
    })



def importar_carreras_az(pasos):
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
    pasos = []
    resultado = run_extraer_carreras_web(cookie, stop_event)
    pasos.append(resultado['detail'])
    importar_carreras_az(pasos)
    return {'title': 'Carreras extraídas e importadas', 'detail': ' | '.join(pasos), 'count': None}


def run_importar_carreras_completo_web():
    pasos = []
    importar_carreras_az(pasos)
    return {'title': 'Carreras importadas (sin re-extraer)', 'detail': ' | '.join(pasos), 'count': None}


def run_cargar_tareas_web(selected_ids, cookie, stop_event, profesor):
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
    importar_detalles_tareas()
    return {
        'title': 'Detalle de tareas importado',
        'detail': 'Importación a la base de datos completada.',
        'count': None,
    }


def run_cargar_detalle_web(selected_ids, cookie, stop_event):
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
    resultado = import_materiales_from_json()
    return {
        'title': 'Material de apoyo importado',
        'detail': f'Importación a la base de datos completada: {resultado}.',
        'count': None,
    }


def resolver_cookie_moodle(request):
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


ACCIONES_DESCARGA_HTML = {
    'descargar_html_tareas': run_scraping.descargar_html_tareas,
    'descargar_html_detalle': run_scraping.descargar_html_detalle,
    'descargar_html_estudiantes': run_scraping.descargar_html_estudiantes,
    'descargar_html_ultimo_acceso': run_scraping.descargar_html_ultimo_acceso,
}


def responder_descarga_html(request, action, selected_ids):
    try:
        if not es_administrador(request.user):
            raise ValueError('Solo una cuenta Administrador puede descargar el HTML crudo de una extracción.')
        if not selected_ids:
            raise ValueError('Debes seleccionar al menos un curso para descargar su HTML.')
        cookie = resolver_cookie_moodle(request)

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
    rol_actual = get_rol(request.user)
    todos = load_courses()

    if rol_actual == PerfilUsuario.ADMINISTRADOR:
        return todos, False

    if rol_actual == PerfilUsuario.DECANO:
        ids_decano = set(materias_visibles_decano(request.user).values_list('id', flat=True))
        profesor_actual = get_current_profesor(request)
        if profesor_actual:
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
    mostrar_pills = mostrar_pills and mostrar_pill_estudiante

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
            return responder_descarga_html(request, action, selected_ids)

        try:
            if action == 'importar_tareas':
                action_result = run_importar_tareas_web()
            elif action == 'asignacion':
                action_result = run_asignacion_web(selected_ids, get_current_profesor(request))
            elif action == 'importar_asignacion':
                action_result = run_importar_asignacion_web()
            elif action == 'ver_asignacion':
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
                if action == 'cargar_carreras' and not es_administrador(request.user):
                    raise ValueError('Solo una cuenta Administrador puede extraer e importar carreras.')
                if action == 'cargar_tareas':
                    profesor_actual = get_current_profesor(request)
                    if profesor_actual and not run_scraping.tiene_fechas_parciales(config_tareas_de(profesor_actual)):
                        raise run_scraping.ConfiguracionIncompleta(run_scraping.MENSAJE_FALTAN_FECHAS)
                cookie = resolver_cookie_moodle(request)
                if (
                    action not in ('cargar_carreras', 'extraer_carreras')
                    and len(selected_ids) != 1
                ):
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
                if not es_administrador(request.user):
                    raise ValueError('Solo una cuenta Administrador puede importar carreras.')
                action_result = run_importar_carreras_completo_web()
            elif action in IMPORTADORES_CARRERAS:
                action_result = run_importar_web(action)
            else:
                error = 'Acción desconocida.'
        except Exception as exc:
            error_str = str(exc)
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
        'grupos_carrera_abiertos': bool(carrera_dash or materia_dash or busqueda),
    }
    if request.method == 'GET' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return render(request, 'web/_dashboard_cursos_panel.html', context)
    return render(request, 'web/dashboard.html', context)


@login_required
@requiere_rol(*ROLES_STAFF)
@require_http_methods(['POST'])
def detener_extraccion(request):
    candado = extraction_lock.current_lock()
    if candado and not (request.user.is_staff or candado.usuario == request.user.username):
        return redirect(f"{reverse('dashboard')}?detenido=sin_permiso")
    detenida = extraction_lock.request_stop()
    return redirect(f"{reverse('dashboard')}?detenido={'1' if detenida else '0'}")

@login_required
def resumen(request):
    def parse_date_string(fecha_str):
        if not fecha_str:
            return None
        try:
            partes = fecha_str.split(',')

            fecha_texto = partes[1].strip()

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

    rol = get_rol(request.user)
    mostrar_panel_gestion = rol in ROLES_GESTION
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

        tareas_filtradas = Tarea.objects.filter(tipo='assign', unidad__materia__in=materias_qs)

        tarea_ids = list(
            tareas_filtradas.values_list('id', flat=True)
        )

        kpis['actividades'] = len(tarea_ids)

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

        if mostrar_panel_gestion:
            kpis['materias_con_retraso'] = _materias_con_retraso(materias_qs)

        if rol in ROLES_GESTION or rol == PerfilUsuario.VISITANTE:
            ultima_actualizacion = PerfilUsuario.objects.exclude(ultima_extraccion=None).aggregate(
                last=Max('ultima_extraccion')
            ).get('last')
        else:
            ultima_actualizacion = getattr(
                PerfilUsuario.objects.filter(user=request.user).first(), 'ultima_extraccion', None
            )
        if ultima_actualizacion:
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
        materia = Materia.objects.filter(pk=request.POST.get('materia_id')).first()
        if materia:
            materia.activo = not materia.activo
            materia.save(update_fields=['activo'])
        return redirect('materias')

    materias = Materia.objects.all() if es_admin else materias_visibles(request.user)
    materias = materias.select_related('carrera', 'nivel').prefetch_related('profesores')
    context = {'materias': materias, 'es_admin': es_admin}
    return render(request, 'web/materias.html', context)


@login_required
@requiere_rol(*ROLES_GESTION)
def docentes_view(request):

    docentes = Profesor.objects.all()
    if es_administrador(request.user):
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
        perfil.save()
        perfil.facultades.clear()
        perfil.carreras.clear()
        perfil.materias.clear()

    return JsonResponse({'ok': True, 'rol': nuevo_rol, 'rol_display': dict(PerfilUsuario.ROLES)[nuevo_rol]})


@login_required
@requiere_rol(PerfilUsuario.ADMINISTRADOR)
@require_http_methods(['POST'])
def restablecer_password_docente(request):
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

        estudiante.perfil_url = f"{config.BASE_URL}/user/view.php?id={estudiante.moodle_userid}"

    context = {
        'estudiantes': estudiantes
    }

    return render(
        request,
        'web/estudiantes.html',
        context
    )


PREVIEW_TAMANO_MAXIMO = 40 * 1024 * 1024

PREVIEW_CONTENT_TYPES = {
    'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
    'gif': 'image/gif', 'webp': 'image/webp',
    'pdf': 'application/pdf',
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
    candidatas = [request.session.get('MoodleSession')]

    propio = get_current_profesor(request)
    if propio and propio.cookie_vigente():
        candidatas.append(descifrar_cookie(request.user, propio.moodle_cookie_cifrada))

    vistas = set()
    return [c for c in candidatas if c and not (c in vistas or vistas.add(c))]


@login_required
@requiere_rol(*ROLES_STAFF, PerfilUsuario.VISITANTE)
def previsualizar_archivo(request, tipo, archivo_id):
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

    contenido = None
    hubo_error_de_red = False
    for cookie in cookies:
        try:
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

    salida = HttpResponse(bytes(contenido), content_type=content_type)
    salida['Content-Disposition'] = 'inline; filename="%s"' % archivo.nombre.replace('"', "'")
    return salida


def _rango_fechas_de(request):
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
    if not inicio and not fin:
        return True
    return any(_una_fecha_en_rango(texto, inicio, fin) for texto in textos)


@login_required
@requiere_rol(*ROLES_STAFF, PerfilUsuario.VISITANTE)
def estudiante_avances(request, estudiante_id):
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

    materias_filtro = sorted(
        (
            {
                'id': mid,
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
            'subtipo': _subtipo_de_tarea(t),
            'url': t.url,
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
    filtro = Q(estado__isnull=True) | Q(estado__exact='') | Q(estado__icontains='sin entrega')
    qs = Entrega.objects.filter(
        filtro, tarea__tipo='assign', tarea__unidad__materia__in=materias_qs,
    ).select_related('tarea__unidad__materia')
    if estudiante is not None:
        qs = qs.filter(estudiante=estudiante)
    return qs


def _clasificar_por_cierre(cierre_texto, ahora):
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
    inicios = []
    for i in range(1, 5):
        inicio = getattr(fechas, f'p{i}_inicio', None) if fechas else None
        if not inicio:
            inicio, _fin = _rango_parcial_default(i, anio)
        inicios.append(inicio)
    return inicios


def _materias_con_retraso(materias_qs):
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

        inicios = _inicios_parciales_de(fechas, hoy.year)
        parcial_actual = sum(1 for inicio in inicios if inicio and inicio <= hoy)
        if parcial_actual == 0:
            continue

        max_ut_esperada = parcial_actual * unidades_por_parcial
        if numero_ut <= max_ut_esperada:
            materias_con_retraso.add(unidad.materia_id)

    return len(materias_con_retraso)


def _rangos_parciales_de(fechas, anio):
    rangos = []
    for i in range(1, 5):
        inicio = getattr(fechas, f'p{i}_inicio', None) if fechas else None
        fin = getattr(fechas, f'p{i}_fin', None) if fechas else None
        inicio_default, fin_default = _rango_parcial_default(i, anio)
        rangos.append((inicio or inicio_default, fin or fin_default))
    return rangos


def _materias_con_menos_tareas(materias_qs):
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
    if not PrediccionRiesgo.objects.filter(tipo_modelo=PrediccionRiesgo.ACUMULACION).exists():
        return False, []

    if anio:
        materias_qs = materias_qs.filter(gestion=anio)

    config_inst = ConfiguracionInstitucional.actual()
    ahora = datetime.now()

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
    detalles = {}
    anio = request.GET.get('anio') or ''
    try:
        materias_qs = materias_visibles(request.user)
        if anio:
            materias_qs = materias_qs.filter(gestion=anio)

        detalles['sobrecarga_calculada'], detalles['estudiantes_sobrecarga'] = _estudiantes_sobrecarga(materias_qs)

        detalles['inactivos_general'] = reportes.estudiantes_inactivos_general(materias_qs)
        detalles['inactivos_por_materia'] = reportes.estudiantes_inactivos_por_materia(materias_qs)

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
            filas = max(sum(1 for _ in archivo) - 1, 0)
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

    rol = get_rol(request.user)
    es_docente = rol == PerfilUsuario.DOCENTE
    ver_secciones_docente = not es_docente
    mostrar_material = ver_secciones_docente and rol != PerfilUsuario.VISITANTE
    mostrar_descargas = rol != PerfilUsuario.VISITANTE

    rol_acceso = 'estudiante' if es_docente else request.GET.get('rol_acceso', 'todos')
    materia_acceso = request.GET.get('materia_acceso', '')
    docente_tareas = request.GET.get('docente_tareas', '') if ver_secciones_docente else ''
    docente_material = request.GET.get('docente_material', '') if mostrar_material else ''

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

    rol = get_rol(request.user)
    es_docente = rol == PerfilUsuario.DOCENTE
    if es_docente and tipo in ('tareas', 'material'):
        return JsonResponse({'error': 'No tenés acceso a ese reporte.'}, status=403)
    if rol == PerfilUsuario.VISITANTE:
        return JsonResponse({'error': 'El acceso de Visitante es de solo lectura, no permite descargar reportes.'}, status=403)

    materias_qs = _materias_qs_reportes(request)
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
    error = None
    saved = False
    tour = contexto_tour(
        'configuracion' if request.GET.get('tour') == '1' or tour_pendiente(request) else None
    )

    es_admin = es_administrador(request.user)
    if es_admin and request.method == 'POST' and request.POST.get('accion') == 'toggle_visitante':
        config_inst = ConfiguracionInstitucional.actual()
        config_inst.visitante_habilitado = not config_inst.visitante_habilitado
        config_inst.save(update_fields=['visitante_habilitado'])
        return redirect('configuracion')
    if es_admin and request.method == 'POST' and request.POST.get('accion') == 'toggle_mensajes_detallados':
        config_inst = ConfiguracionInstitucional.actual()
        config_inst.mensajes_resultado_detallados = not config_inst.mensajes_resultado_detallados
        config_inst.save(update_fields=['mensajes_resultado_detallados'])
        return redirect('configuracion')
    if es_admin and request.method == 'POST' and request.POST.get('accion') == 'guardar_unidades_por_parcial':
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
    buffer = StringIO()
    call_command('dumpdata', 'data', indent=2, stdout=buffer)
    nombre = f"centralizador_datos_{dj_timezone.now():%Y%m%d_%H%M}.json"
    return FileResponse(
        BytesIO(buffer.getvalue().encode('utf-8')),
        as_attachment=True, filename=nombre, content_type='application/json',
    )


def extension_privacidad_view(request):
    return render(request, 'web/extension_privacidad.html')


def parse_date_string(fecha_str):
    if not fecha_str:
        return None
    try:
        partes = fecha_str.split(',')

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