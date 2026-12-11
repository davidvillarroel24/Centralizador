from datetime import datetime

import joblib
import pandas as pd

from data.models import Entrega
from gatfh import config
from services.ml import features

_modelo_acumulacion = None
_modelo_inactividad = None


def _cargar_modelos():
    global _modelo_acumulacion, _modelo_inactividad
    if _modelo_acumulacion is None:
        _modelo_acumulacion = joblib.load(config.MODELO_ACUMULACION)
    if _modelo_inactividad is None:
        _modelo_inactividad = joblib.load(config.MODELO_INACTIVIDAD)


def _tareas_abiertas():
    ahora = datetime.now()
    entregas = list(
        Entrega.objects.filter(tarea__tipo='assign', tarea__unidad__materia__activo=True)
        .select_related('tarea', 'tarea__unidad', 'tarea__unidad__materia', 'estudiante')
    )
    abiertas = []
    for e in entregas:
        cierre_dt = features.parse_fecha_hora(e.tarea.cierre)
        if not cierre_dt or cierre_dt <= ahora:
            continue
        e.cierre_dt = cierre_dt
        e.apertura_dt = features.parse_fecha_hora(e.tarea.apertura)
        abiertas.append(e)
    return abiertas


def predicciones_acumulacion():
    _cargar_modelos()
    historiales = features.cargar_entregas_cerradas()
    abiertas = _tareas_abiertas()
    if not abiertas:
        return []

    filas, claves = [], []
    for e in abiertas:
        n_previas, n_atrasos, n_sin_entrega = features.historial_acumulacion_hasta_ahora(
            historiales.get(e.estudiante_id, [])
        )
        filas.append(features.fila_acumulacion(e, n_previas, n_atrasos, n_sin_entrega))
        claves.append((e.estudiante_id, e.tarea_id))

    df = pd.DataFrame(filas, columns=features.COLUMNAS_ACUMULACION)
    probabilidades = _modelo_acumulacion.predict_proba(df)[:, 1]
    return [(est_id, tarea_id, float(p)) for (est_id, tarea_id), p in zip(claves, probabilidades)]


def predicciones_inactividad():
    _cargar_modelos()
    historiales = features.cargar_entregas_cerradas()

    filas, claves = [], []
    for estudiante_id, entregas in historiales.items():
        eventos = features.eventos_de_acceso_simulado(entregas)
        if not eventos:
            continue
        actual, previos = eventos[-1], eventos[:-1]
        fila = features.fila_inactividad_posicional(actual, previos, entregas)

        anticipaciones = [
            h for h in (features.anticipacion_horas_de(e) for e in eventos) if h is not None
        ]
        fila['anticipacion_horas'] = (
            round(sum(anticipaciones) / len(anticipaciones), 1) if anticipaciones else None
        )

        filas.append(fila)
        claves.append(estudiante_id)

    if not filas:
        return []

    df = pd.DataFrame(filas, columns=features.COLUMNAS_INACTIVIDAD)
    probabilidades = _modelo_inactividad.predict_proba(df)[:, 1]
    return [(est_id, float(p)) for est_id, p in zip(claves, probabilidades)]
