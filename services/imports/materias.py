import json
import re
from pathlib import Path

from gatfh import config
from data.models import (
    Carrera,
    Nivel,
    Profesor,
    Materia
)


def parsear_materia(texto):


    try:

        encabezado, _sep, resto = texto.rpartition("/")

        if not resto:
            return None

        tokens = [t for t in re.split(r'[/-]', encabezado) if t]

        tokens = [t for t in tokens if not re.fullmatch(r'I{1,3}|IV', t)]

        gestion = None
        for i, t in enumerate(tokens):
            if re.fullmatch(r'\d{4}', t):
                gestion = int(t)
                del tokens[i]
                break

        if gestion is None or len(tokens) < 2:
            return None

        grupo, turno = tokens[0], tokens[1]

        match = re.match(
            r'^([A-Z]+(?:-[A-Z]+)?-\d+)-(.*)$',
            resto
        )

        if not match:
            return None

        sigla = match.group(1).strip()
        nombre = match.group(2).strip()

        return {
            "gestion": gestion,
            "grupo": grupo,
            "turno": turno,
            "sigla": sigla,
            "nombre": nombre
        }

    except Exception:

        return None


def importar_materias():

    ruta = Path(config.DATA_DIR) / "linkcarreras.json"

    with open(ruta, "r", encoding="utf-8") as f:
        datos = json.load(f)

    materias_creadas = 0
    materias_renombradas = 0

    for item in datos:

        nombre_carrera = item.get("carrera")
        nombre_nivel = item.get("nivel")

        if not nombre_carrera:
            continue

        try:
            carrera = Carrera.objects.get(
                nombre=nombre_carrera.strip()
            )

        except Carrera.DoesNotExist:
            continue

        nivel = None

        if nombre_nivel:

            nivel = Nivel.objects.filter(
                nombre=nombre_nivel.strip()
            ).first()

        materias = item.get("materias") or []

        for materia_json in materias:

            moodle_nombre = materia_json.get("materia")

            if not moodle_nombre:
                continue

            datos_parseados = parsear_materia(
                moodle_nombre
            )

            if not datos_parseados:
                continue

            url_curso = materia_json.get("url", "")

            materia = None
            if url_curso:
                materia = Materia.objects.filter(moodle_url=url_curso).order_by('-activo', 'id').first()
            if materia is None:
                materia = Materia.objects.filter(moodle_nombre=moodle_nombre).first()

            if materia is None:
                materia = Materia.objects.create(
                    moodle_nombre=moodle_nombre,
                    gestion=datos_parseados["gestion"],
                    grupo=datos_parseados["grupo"],
                    turno=datos_parseados["turno"],
                    sigla=datos_parseados["sigla"],
                    nombre=datos_parseados["nombre"],
                    moodle_url=url_curso,
                    carrera=carrera,
                    nivel=nivel,
                )
                materias_creadas += 1
            else:
                cambios = []
                for campo, valor in (
                    ("moodle_nombre", moodle_nombre),
                    ("sigla", datos_parseados["sigla"]),
                    ("nombre", datos_parseados["nombre"]),
                    ("grupo", datos_parseados["grupo"]),
                    ("turno", datos_parseados["turno"]),
                    ("gestion", datos_parseados["gestion"]),
                    ("carrera", carrera),
                    ("nivel", nivel),
                ):
                    if getattr(materia, campo) != valor:
                        setattr(materia, campo, valor)
                        cambios.append(campo)
                if url_curso and materia.moodle_url != url_curso:
                    materia.moodle_url = url_curso
                    cambios.append("moodle_url")
                if cambios:
                    materia.save(update_fields=cambios)
                    if "sigla" in cambios or "moodle_nombre" in cambios:
                        materias_renombradas += 1

            profesores = materia_json.get("profesor") or []

            for profesor_json in profesores:

                moodle_id = profesor_json.get("id")

                if not moodle_id:
                    continue

                profesor = Profesor.objects.filter(
                    moodle_id=int(moodle_id)
                ).first()

                if profesor:
                    materia.profesores.add(profesor)

    print(f"Materias creadas: {materias_creadas}, renombradas: {materias_renombradas}")

    return {"creadas": materias_creadas, "renombradas": materias_renombradas}
