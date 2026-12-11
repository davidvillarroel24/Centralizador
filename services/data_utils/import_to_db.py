from gatfh import config
from services.data_utils import cargarjson
from data.models import (
    Facultad, Carrera, Nivel, Materia, Unidad, Tarea, Estudiante, Entrega, Profesor, AccesoCurso,
    ArchivoTarea, NOMBRE_FACULTAD_IMPORTADAS,
)
from django.db import transaction
import re


def import_asignacion_from_json():
    config_final = cargarjson.cargar_asignaciones()
    actualizadas = 0
    no_encontradas = 0

    for parcial_num, evaluacion in enumerate(config_final.get('evaluaciones', []), start=1):
        for categoria, cat_data in evaluacion.get('categorias', {}).items():
            for moodle_id in cat_data.get('tareas', []):
                filas = Tarea.objects.filter(moodle_id=moodle_id).update(
                    categoria=categoria, parcial=parcial_num
                )
                if filas:
                    actualizadas += 1
                else:
                    no_encontradas += 1

    print(f"Asignación importada a BD: {actualizadas} tarea(s) actualizadas, {no_encontradas} no encontradas.")
    return {'actualizadas': actualizadas, 'no_encontradas': no_encontradas}


def import_tareas_from_json():
    cursos = cargarjson.cargar_tareas()
    created = {'materias': 0, 'unidades': 0, 'tareas': 0, 'skipped': 0, 'materias_url_corregida': 0}

    facultad, _ = Facultad.objects.get_or_create(nombre=NOMBRE_FACULTAD_IMPORTADAS)
    carrera, _ = Carrera.objects.get_or_create(facultad=facultad, nombre=NOMBRE_FACULTAD_IMPORTADAS)

    try:
        cursos_con_url = cargarjson.cargar_cursos()
    except Exception:
        cursos_con_url = []
    urls_por_asignatura = {
        c.get('asignatura'): c.get('url')
        for c in cursos_con_url
        if c.get('asignatura') and c.get('url')
    }

    for curso in cursos:
        asignatura = curso.get('asignatura') or curso.get('nombre')
        if not asignatura:
            created['skipped'] += 1
            continue

        moodle_nombre = asignatura
        gestion_match = re.search(r"(\d{4})", asignatura)
        gestion = int(gestion_match.group(1)) if gestion_match else 0

        url_curso = urls_por_asignatura.get(asignatura, '')

        materia, created_m = Materia.objects.get_or_create(
            moodle_nombre=moodle_nombre,
            defaults={'nombre': asignatura, 'gestion': gestion or 0, 'moodle_url': url_curso, 'carrera': carrera}
        )
        if created_m:
            created['materias'] += 1
        elif url_curso and '/course/view.php' not in materia.moodle_url:
            materia.moodle_url = url_curso
            materia.save(update_fields=['moodle_url'])
            created['materias_url_corregida'] += 1

        for unidad_obj in curso.get('tareas', []):
            unidad_nombre = unidad_obj.get('unidad') or 'Sin unidad'
            unidad, created_u = Unidad.objects.get_or_create(materia=materia, nombre=unidad_nombre)
            if created_u:
                created['unidades'] += 1

            for contenido in unidad_obj.get('contenido', []):
                moodle_id = contenido.get('id')
                titulo = contenido.get('Titulo') or contenido.get('titulo') or ''
                apertura = contenido.get('apertura')
                cierre = contenido.get('cierre')
                url = contenido.get('url') or ''

                if not moodle_id:
                    created['skipped'] += 1
                    continue

                tarea, created_t = Tarea.objects.get_or_create(
                    moodle_id=moodle_id,
                    defaults={
                        'unidad': unidad,
                        'titulo': titulo,
                        'tipo': 'assign' if '/mod/assign/' in url else 'url',
                        'apertura': apertura,
                        'cierre': cierre,
                        'url': url,
                    }
                )
                if not created_t:
                    tarea.unidad = unidad
                    tarea.titulo = titulo
                    tarea.apertura = apertura
                    tarea.cierre = cierre
                    tarea.url = url
                    tarea.save()
                else:
                    created['tareas'] += 1

    return created


def import_participantes_a_accesos():
    participantes = cargarjson.cargar_participantes()
    resultado = {'actualizados': 0, 'creados': 0, 'omitidos': 0}

    for p in participantes:
        materia_id = p.get('materia_id')
        moodle_userid = p.get('moodle_userid')
        if not materia_id or not moodle_userid:
            resultado['omitidos'] += 1
            continue

        _, creado = AccesoCurso.objects.update_or_create(
            materia_id=materia_id,
            moodle_userid=moodle_userid,
            defaults={
                'rol': ', '.join(p.get('roles') or []) or None,
                'ultimo_acceso': p.get('ultimo_acceso'),
                'fecha_inicio_matricula': p.get('fecha_inicio_matricula'),
                'fecha_matriculacion': p.get('fecha_matriculacion'),
            }
        )
        if creado:
            resultado['creados'] += 1
        else:
            resultado['actualizados'] += 1

    return resultado


def import_materiales_from_json():
    materiales = cargarjson.cargar_materiales()
    resultado = {'con_enlace': 0, 'con_archivo': 0, 'sin_nada': 0, 'no_encontradas': 0}

    for m in materiales:
        tarea = Tarea.objects.filter(moodle_id=m.get('id')).first()
        if not tarea:
            resultado['no_encontradas'] += 1
            continue

        enlace = m.get('enlace_externo')
        archivo = m.get('archivo')

        tarea.url_entrega = enlace
        tarea.save(update_fields=['url_entrega'])

        if enlace:
            resultado['con_enlace'] += 1
        elif archivo and archivo.get('url'):
            ArchivoTarea.objects.update_or_create(
                tarea=tarea,
                nombre=archivo.get('nombre') or tarea.titulo,
                defaults={'url': archivo['url']},
            )
            resultado['con_archivo'] += 1
        else:
            resultado['sin_nada'] += 1

    print(f"Materiales importados a BD: {resultado}")
    return resultado

    print(f"[participantes] Importados a AccesoCurso: {resultado}")
    return resultado
