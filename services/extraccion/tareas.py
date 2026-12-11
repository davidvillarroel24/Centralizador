from services.utils import run_scraping


def extraer_tareas(ids, profesor_id=None):
    tareas_nuevas, detenido = run_scraping.tareas(ids, profesor_id=profesor_id)
    return tareas_nuevas, detenido
