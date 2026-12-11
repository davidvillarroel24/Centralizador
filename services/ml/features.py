from collections import defaultdict
from datetime import datetime

from data.models import Entrega

MESES = {
    'enero': 1, 'febrero': 2, 'marzo': 3, 'abril': 4, 'mayo': 5, 'junio': 6,
    'julio': 7, 'agosto': 8, 'septiembre': 9, 'octubre': 10, 'noviembre': 11, 'diciembre': 12,
}

UMBRAL_INACTIVIDAD_DIAS = 14
VENTANA_RITMO_DIAS = 30

CATEGORIAS_ONEHOT = ['designlab', 'etek', 'mitek', 'training']

COLUMNAS_ACUMULACION = [
    'dia_semana_cierre', 'hora_cierre', 'anticipacion_horas', 'n_tareas_previas',
    'pct_atrasos_previos', 'pct_sin_entrega_previos',
    'categoria_designlab', 'categoria_etek', 'categoria_mitek', 'categoria_training',
]
COLUMNAS_INACTIVIDAD = [
    'brecha_anterior_dias', 'brecha_promedio_previa_dias', 'entregas_ultimos_30d',
    'tareas_publicadas_por_profesor_30d', 'anticipacion_horas',
]


def parse_fecha_hora(texto):
    if not texto:
        return None
    try:
        partes = texto.split(',')
        fecha_texto = partes[1].strip()
        dia, _, resto = fecha_texto.partition(' de ')
        mes, _, anio = resto.partition(' de ')
        hora, minuto = 0, 0
        if len(partes) > 2 and ':' in partes[2]:
            hora, minuto = map(int, partes[2].strip().split(':'))
        return datetime(int(anio), MESES[mes.lower()], int(dia), hora, minuto)
    except Exception:
        return None


def cargar_entregas_cerradas(estudiante_id=None):
    ahora = datetime.now()
    qs = Entrega.objects.filter(tarea__tipo='assign', tarea__unidad__materia__activo=True)
    if estudiante_id is not None:
        qs = qs.filter(estudiante_id=estudiante_id)
    entregas = list(
        qs.select_related('tarea', 'tarea__unidad', 'tarea__unidad__materia', 'estudiante')
    )

    por_estudiante = defaultdict(list)
    for e in entregas:
        tarea = e.tarea
        cierre_dt = parse_fecha_hora(tarea.cierre)
        if not cierre_dt or cierre_dt >= ahora:
            continue
        apertura_dt = parse_fecha_hora(tarea.apertura)

        sin_entregar = not e.estado or 'sin entrega' in e.estado.lower()
        entrega_dt = None if sin_entregar else parse_fecha_hora(e.ultima_mod_entrega)

        atraso_horas = None
        if entrega_dt:
            atraso_horas = (entrega_dt - cierre_dt).total_seconds() / 3600

        e.cierre_dt = cierre_dt
        e.apertura_dt = apertura_dt
        e.entrega_dt = entrega_dt
        e.atraso_horas = atraso_horas
        por_estudiante[e.estudiante_id].append(e)

    for lista in por_estudiante.values():
        lista.sort(key=lambda e: e.cierre_dt)
    return por_estudiante


def entrego_tarde(entrega):
    return entrega.entrega_dt is None or (entrega.atraso_horas is not None and entrega.atraso_horas > 0)


def _categoria_onehot(categoria):
    return {f'categoria_{c}': int(categoria == c) for c in CATEGORIAS_ONEHOT}


def fila_acumulacion(entrega, n_previas, n_atrasos_previos, n_sin_entrega_previos):
    anticipacion_horas = None
    if entrega.apertura_dt:
        anticipacion_horas = (entrega.cierre_dt - entrega.apertura_dt).total_seconds() / 3600
    fila = {
        'dia_semana_cierre': entrega.cierre_dt.weekday(),
        'hora_cierre': entrega.cierre_dt.hour,
        'anticipacion_horas': round(anticipacion_horas, 1) if anticipacion_horas is not None else None,
        'n_tareas_previas': n_previas,
        'pct_atrasos_previos': round(n_atrasos_previos / n_previas, 3) if n_previas else None,
        'pct_sin_entrega_previos': round(n_sin_entrega_previos / n_previas, 3) if n_previas else None,
    }
    fila.update(_categoria_onehot(entrega.tarea.categoria or ''))
    return fila


def historial_acumulacion_hasta_ahora(entregas_cerradas_estudiante):
    n_previas = n_atrasos = n_sin_entrega = 0
    for e in entregas_cerradas_estudiante:
        if e.entrega_dt is None:
            n_sin_entrega += 1
        elif entrego_tarde(e):
            n_atrasos += 1
        n_previas += 1
    return n_previas, n_atrasos, n_sin_entrega


def eventos_de_acceso_simulado(entregas_cerradas_estudiante):
    eventos = [e for e in entregas_cerradas_estudiante if e.entrega_dt]
    eventos.sort(key=lambda e: e.entrega_dt)
    return eventos


def fila_inactividad_posicional(evento_actual, previos, eventos_totales):
    gaps_previos = [
        (previos[j + 1].entrega_dt - previos[j].entrega_dt).total_seconds() / 86400
        for j in range(len(previos) - 1)
    ]
    entregas_ultimos_30d = sum(
        1 for e in previos
        if (evento_actual.entrega_dt - e.entrega_dt).days <= VENTANA_RITMO_DIAS
    )
    tareas_publicadas_30d = sum(
        1 for e in eventos_totales
        if e.apertura_dt and 0 <= (evento_actual.entrega_dt - e.apertura_dt).days <= VENTANA_RITMO_DIAS
    )
    return {
        'brecha_anterior_dias': round(gaps_previos[-1], 1) if gaps_previos else None,
        'brecha_promedio_previa_dias': round(sum(gaps_previos) / len(gaps_previos), 1) if gaps_previos else None,
        'entregas_ultimos_30d': entregas_ultimos_30d,
        'tareas_publicadas_por_profesor_30d': tareas_publicadas_30d,
    }


def anticipacion_horas_de(evento):
    if not evento.apertura_dt:
        return None
    return (evento.cierre_dt - evento.apertura_dt).total_seconds() / 3600
