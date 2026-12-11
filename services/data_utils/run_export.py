from collections import defaultdict
from io import BytesIO

import pandas as pd

from services.utils.timing import medir_tiempo
from data.models import Entrega, PesosCategorias

CATEGORIAS_PESO = ['mitek', 'etek', 'training', 'designlab', 'examen']


def calcular_nota_categoria(entregas_est, parcial_num, cat, peso):
    entregas_cat = [
        e for e in entregas_est
        if e.tarea.parcial == parcial_num and e.tarea.categoria == cat
    ]
    if not entregas_cat:
        return 0
    suma_normalizada = sum(
        float(e.nota) / float(e.nota_maxima) * peso
        for e in entregas_cat
        if e.nota is not None and e.nota_maxima
    )
    return suma_normalizada / len(entregas_cat)


def calcular_total_parcial(entregas_est, parcial_num, pesos):
    return sum(
        calcular_nota_categoria(entregas_est, parcial_num, cat, pesos.get(cat, 0))
        for cat in CATEGORIAS_PESO
    )


def _filas_de_materia(entregas_est_por_estudiante, pesos):
    filas = []
    for estudiante, entregas_est in entregas_est_por_estudiante.items():
        fila = {"nombre": estudiante.nombre}
        parciales_totales = []

        for parcial_num in range(1, 5):
            for cat in CATEGORIAS_PESO:
                valor = calcular_nota_categoria(entregas_est, parcial_num, cat, pesos.get(cat, 0))
                fila[f"P{parcial_num}_{cat}"] = round(valor, 2)

            total_parcial = calcular_total_parcial(entregas_est, parcial_num, pesos)
            fila[f"P{parcial_num}_total"] = round(total_parcial, 2)
            parciales_totales.append(total_parcial)

        fila["final"] = round(sum(parciales_totales) / len(parciales_totales), 2) if parciales_totales else 0
        filas.append(fila)

    filas.sort(key=lambda f: f['nombre'])
    return filas


@medir_tiempo
def generar_excel(ids, profesor):
    pesos_row = PesosCategorias.objects.filter(profesor=profesor).first()
    pesos = {cat: getattr(pesos_row, cat, 0) if pesos_row else 0 for cat in CATEGORIAS_PESO}

    entregas = (
        Entrega.objects.filter(tarea__tipo='assign', tarea__unidad__materia_id__in=ids)
        .select_related('tarea__unidad__materia', 'estudiante')
    )

    materias_por_id = {}
    por_materia_estudiante = defaultdict(lambda: defaultdict(list))
    for entrega in entregas:
        materia = entrega.tarea.unidad.materia
        materias_por_id[materia.id] = materia
        por_materia_estudiante[materia.id][entrega.estudiante].append(entrega)

    resultados = []
    for materia_id in ids:
        entregas_est_por_estudiante = por_materia_estudiante.get(materia_id)
        if not entregas_est_por_estudiante:
            continue
        materia = materias_por_id[materia_id]
        filas = _filas_de_materia(entregas_est_por_estudiante, pesos)

        buffer = BytesIO()
        pd.DataFrame(filas).to_excel(buffer, index=False)
        buffer.seek(0)
        resultados.append((materia, len(filas), buffer))

    total_filas = sum(cantidad for _materia, cantidad, _buffer in resultados)
    print(f"✅ Excel generado: {len(resultados)} archivo(s), {total_filas} fila(s) en total")
    return resultados
