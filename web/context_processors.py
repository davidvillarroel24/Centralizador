import os

from django.conf import settings

from data.models import ConfiguracionInstitucional

def static_version(request):
    carpeta = settings.BASE_DIR / 'web' / 'static' / 'web'
    try:
        mtimes = [
            os.path.getmtime(os.path.join(root, f))
            for root, _dirs, files in os.walk(carpeta)
            for f in files
        ]
        valor = str(int(max(mtimes))) if mtimes else '0'
    except OSError:
        valor = '0'
    return {'static_v': valor}


def mensajes_resultado(request):
    return {'mensajes_resultado_detallados': ConfiguracionInstitucional.actual().mensajes_resultado_detallados}
