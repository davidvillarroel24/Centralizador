from services.utils import run_scraping


def extraer_estudiantes(ids, profesor_id=None):
    return run_scraping.estudiantes(ids, profesor_id=profesor_id)
