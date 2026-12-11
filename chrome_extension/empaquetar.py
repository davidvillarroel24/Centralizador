
import os
import zipfile

CARPETA_ORIGEN = os.path.dirname(os.path.abspath(__file__))
DESTINO = os.path.join(CARPETA_ORIGEN, '..', 'web', 'static', 'web', 'downloads', 'centralizador-moodle-cookie.zip')
NOMBRE_BASE = 'centralizador-moodle-cookie'
EXCLUIR = {'README.md', 'empaquetar.py'}


def main():
    destino = os.path.normpath(DESTINO)
    if os.path.exists(destino):
        os.remove(destino)

    with zipfile.ZipFile(destino, 'w', zipfile.ZIP_DEFLATED) as z:
        for root, _dirs, files in os.walk(CARPETA_ORIGEN):
            for nombre in files:
                if nombre in EXCLUIR:
                    continue
                ruta_completa = os.path.join(root, nombre)
                ruta_relativa = os.path.relpath(ruta_completa, CARPETA_ORIGEN)
                arcname = os.path.join(NOMBRE_BASE, ruta_relativa)
                z.write(ruta_completa, arcname)

    print(f'Empaquetado OK: {destino}')
    with zipfile.ZipFile(destino) as z:
        for nombre in z.namelist():
            print(' -', nombre)


if __name__ == '__main__':
    main()
