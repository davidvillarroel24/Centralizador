from services.utils import run_scraping


def extraer_asignacion(ids=None):
    return run_scraping.asignacion_tareas(ids)
