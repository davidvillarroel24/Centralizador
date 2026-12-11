
from data.models import Materia


def cargar_cursos():
    return [
        {
            'id': materia.id,
            'asignatura': materia.moodle_nombre,
            'url': materia.moodle_url,
        }
        for materia in Materia.objects.order_by('nombre')
    ]


def cargar_cursos_por_id(ids):
    if not ids:
        return []
    return [
        {
            'id': materia.id,
            'asignatura': materia.moodle_nombre,
            'url': materia.moodle_url,
        }
        for materia in Materia.objects.filter(id__in=ids).order_by('nombre')
    ]
