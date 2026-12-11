from services.utils import run_scraping


def extract_categorias(cookie=None):
    return run_scraping.run_obtener_categorias(cookie=cookie)
