from services.utils import run_scraping


def extraer_carreras(cookie=None):
    return run_scraping.obtener_carreras(cookie=cookie)
