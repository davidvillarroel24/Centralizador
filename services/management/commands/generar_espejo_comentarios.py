"""Genera, en /espejo_comentarios/ (ignorado por git), una copia de la estructura del
repo donde cada archivo .py/.js/.html/.css se reemplaza por un esqueleto de solo lectura:
nombre de cada funcion/clase (o de cada bloque comentado, en js/html/css) junto con su
comentario - sin el codigo real. Pensado como paso previo a una limpieza manual de
comentarios: permite revisar todo lo que hay escrito antes de borrarlo del codigo real.

Uso:
    python manage.py generar_espejo_comentarios
"""
import ast
import io
import re
import subprocess
import tokenize
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

CARPETA_DESTINO = 'espejo_comentarios'
EXTENSIONES = {'.py', '.js', '.html', '.css'}
EXCLUIR_RUTA = ('/migrations/',)


def listar_archivos_del_repo(base_dir):
    """Usa 'git ls-files' para no incluir venv/, __pycache__/, node_modules/, etc. - ya
    excluidos por .gitignore - sin tener que repetir esa lista de exclusiones aca."""
    salida = subprocess.run(
        ['git', 'ls-files'], cwd=base_dir, capture_output=True, text=True, check=True,
    ).stdout
    archivos = []
    for linea in salida.splitlines():
        ruta = Path(linea)
        if ruta.suffix not in EXTENSIONES:
            continue
        ruta_norm = '/' + linea.replace('\\', '/')
        if any(excl in ruta_norm for excl in EXCLUIR_RUTA):
            continue
        archivos.append(linea)
    return archivos


# --------------------------------------------------------------------------------------
# Python: usa el AST + tokenize para ubicar, por cada funcion/clase (a cualquier nivel de
# anidamiento), su docstring, el comentario inmediatamente anterior a su firma y los
# comentarios sueltos dentro de su propio cuerpo (sin contar los que ya pertenecen a una
# funcion/clase anidada dentro de ella, que se listan en su propia entrada).
# --------------------------------------------------------------------------------------

NODOS_RELEVANTES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _comentarios_por_linea(texto):
    comentarios = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(texto).readline):
            if tok.type == tokenize.COMMENT:
                comentarios.setdefault(tok.start[0], tok.string)
    except Exception:
        pass
    return comentarios


def _recolectar(nodo_raiz):
    """Devuelve (lista_de_todos_los_nodos_relevantes, hijos_directos, nivel) donde
    hijos_directos[id(nodo)] son los FunctionDef/AsyncFunctionDef/ClassDef que cuelgan
    directamente de 'nodo' (atravesando if/for/try/etc. de por medio si hace falta, para
    no perder una funcion anidada en una rama condicional)."""
    todos = []
    hijos_directos = {}
    nivel = {}

    def visitar(nodo, nivel_actual):
        propios = []
        for hijo in ast.iter_child_nodes(nodo):
            if isinstance(hijo, NODOS_RELEVANTES):
                todos.append(hijo)
                nivel[id(hijo)] = nivel_actual + 1
                visitar(hijo, nivel_actual + 1)
                propios.append(hijo)
            else:
                # 'hijo' no es una funcion/clase (ej. un if/for/try) pero puede tener una
                # anidada adentro - se mantiene el mismo nivel_actual al bajar por el,
                # porque no representa un nivel de anidamiento propio.
                propios.extend(visitar(hijo, nivel_actual))
        hijos_directos[id(nodo)] = propios
        return propios

    visitar(nodo_raiz, -1)  # -1 para que los hijos directos del modulo queden en nivel 0
    return todos, hijos_directos, nivel


def _firma(nodo, lineas):
    texto = lineas[nodo.lineno - 1].strip()
    if not texto.endswith(':'):
        texto += ' ...:'
    return texto


def _comentario_previo(nodo, comentarios, consumidas):
    inicio = nodo.decorator_list[0].lineno if getattr(nodo, 'decorator_list', None) else nodo.lineno
    previas = []
    i = inicio - 1
    while i >= 1 and i in comentarios and i not in consumidas:
        previas.append(comentarios[i])
        consumidas.add(i)
        i -= 1
    previas.reverse()
    return previas


def extraer_python(texto):
    lineas = texto.splitlines()
    try:
        arbol = ast.parse(texto)
    except SyntaxError as e:
        return f"# (no se pudo analizar este archivo: {e})\n"

    comentarios = _comentarios_por_linea(texto)
    todos, hijos_directos, nivel = _recolectar(arbol)
    consumidas = set()

    # comentario-cabecera del modulo (antes de la primera linea real) + comentario previo
    # de cada nodo, calculado para TODOS antes de armar el cuerpo de nadie (para que
    # 'consumidas' ya refleje que lineas quedaron "tomadas" como cabecera de alguien).
    primera_linea_real = todos[0].lineno if todos else (len(lineas) + 1)
    cabecera_modulo = []
    i = primera_linea_real - 1
    while i >= 1 and i in comentarios:
        cabecera_modulo.append(comentarios[i])
        consumidas.add(i)
        i -= 1
    cabecera_modulo.reverse()

    comentario_previo_de = {id(n): _comentario_previo(n, comentarios, consumidas) for n in todos}

    def lineas_excluidas(nodo):
        excluidas = set()
        for hijo in hijos_directos.get(id(nodo), []):
            excluidas.update(range(hijo.lineno, hijo.end_lineno + 1))
            inicio_h = hijo.decorator_list[0].lineno if getattr(hijo, 'decorator_list', None) else hijo.lineno
            excluidas.update(range(inicio_h - len(comentario_previo_de[id(hijo)]), inicio_h))
        return excluidas

    def cuerpo_suelto(nodo):
        excluidas = lineas_excluidas(nodo)
        return [
            comentarios[ln] for ln in range(nodo.lineno, nodo.end_lineno + 1)
            if ln in comentarios and ln not in excluidas
        ]

    def renderizar(nodo, out):
        sangria = '    ' * nivel[id(nodo)]
        if getattr(nodo, 'decorator_list', None):
            out.append(f"{sangria}@...")
        out.append(f"{sangria}{_firma(nodo, lineas)}")
        docstring = ast.get_docstring(nodo, clean=True)
        if docstring:
            lineas_doc = docstring.splitlines()
            out.append(f'{sangria}    """ {lineas_doc[0]}'.rstrip())
            for linea_doc in lineas_doc[1:]:
                out.append(f"{sangria}    {linea_doc}")
            out.append(f'{sangria}    """')
        for c in comentario_previo_de[id(nodo)]:
            out.append(f"{sangria}    {c}  (previo a la firma)")
        for c in cuerpo_suelto(nodo):
            out.append(f"{sangria}    {c}")
        if not docstring and not comentario_previo_de[id(nodo)] and not cuerpo_suelto(nodo):
            out.append(f"{sangria}    # (sin comentarios)")
        out.append('')
        for hijo in hijos_directos.get(id(nodo), []):
            renderizar(hijo, out)

    out = []
    if cabecera_modulo:
        out.append('# --- comentario de cabecera del archivo ---')
        out.extend(cabecera_modulo)
        out.append('')

    # 'arbol' (Module) no tiene .lineno/.end_lineno propios, asi que para los sueltos de
    # nivel de modulo se recorre el archivo entero en vez de llamar a cuerpo_suelto().
    excluidas_modulo = lineas_excluidas(arbol)
    sueltos_modulo = [
        comentarios[ln] for ln in range(1, len(lineas) + 1)
        if ln in comentarios and ln not in excluidas_modulo and ln not in consumidas
    ]
    if sueltos_modulo:
        out.append('# --- comentarios sueltos a nivel de modulo ---')
        out.extend(sueltos_modulo)
        out.append('')

    for hijo in hijos_directos.get(id(arbol), []):
        renderizar(hijo, out)

    return '\n'.join(out) if out else None


# --------------------------------------------------------------------------------------
# JS / HTML / CSS: sin parser real, se listan los comentarios encontrados en orden, con
# el numero de linea y la linea de codigo mas cercana de contexto (la primera linea no
# vacia que sigue), a falta de un concepto de "funcion" tan claro como en python.
# --------------------------------------------------------------------------------------

def _contexto_siguiente(lineas, idx_0based):
    for siguiente in lineas[idx_0based + 1:]:
        limpia = siguiente.strip()
        if limpia:
            return limpia[:80]
    return '(fin de archivo)'


_RE_STRING_DQ = re.compile(r'"(?:[^"\\\n]|\\.)*"')
_RE_STRING_SQ = re.compile(r"'(?:[^'\\\n]|\\.)*'")


def _enmascarar_strings(texto):
    """Reemplaza el contenido de strings '...'/"..." por 'x' (preservando largo y
    comillas) linea por linea, para que un '//' o '/*' dentro de un string (ej. una URL
    "https://...") no se confunda con el inicio de un comentario real. Solo se usa para
    ENCONTRAR los comentarios (offsets); el texto real se extrae siempre del original."""
    def reemplazo(m):
        return m.group(0)[0] + 'x' * (len(m.group(0)) - 2) + m.group(0)[-1]

    return '\n'.join(
        _RE_STRING_SQ.sub(reemplazo, _RE_STRING_DQ.sub(reemplazo, linea))
        for linea in texto.split('\n')
    )


def extraer_js(texto):
    return _extraer_comentarios_genericos(
        texto,
        patrones=[re.compile(r'//.*'), re.compile(r'/\*.*?\*/', re.DOTALL)],
        enmascarar=True,
    )


def extraer_css(texto):
    return _extraer_comentarios_genericos(
        texto, patrones=[re.compile(r'/\*.*?\*/', re.DOTALL)], enmascarar=True,
    )


def extraer_html(texto):
    return _extraer_comentarios_genericos(texto, patrones=[re.compile(r'<!--.*?-->', re.DOTALL)])


def _extraer_comentarios_genericos(texto, patrones, enmascarar=False):
    lineas = texto.splitlines()
    texto_busqueda = _enmascarar_strings(texto) if enmascarar else texto
    encontrados = []  # (linea_1based, texto_comentario)
    for patron in patrones:
        for m in patron.finditer(texto_busqueda):
            linea_1based = texto.count('\n', 0, m.start()) + 1
            # el contenido real sale del texto ORIGINAL (mismo span, texto sin enmascarar)
            encontrados.append((linea_1based, texto[m.start():m.end()].strip()))
    if not encontrados:
        return None
    encontrados.sort(key=lambda t: t[0])
    out = []
    for linea_1based, comentario in encontrados:
        contexto = _contexto_siguiente(lineas, linea_1based - 1)
        out.append(f"L{linea_1based}: {comentario}")
        out.append(f"      (antes de: {contexto})")
        out.append('')
    return '\n'.join(out)


EXTRACTORES = {
    '.py': extraer_python,
    '.js': extraer_js,
    '.css': extraer_css,
    '.html': extraer_html,
}


class Command(BaseCommand):
    help = (
        'Genera en /espejo_comentarios/ (ignorado por git) una copia de la estructura '
        'del repo con solo los nombres de funcion/clase y sus comentarios, para revisar '
        'antes de limpiar los comentarios del codigo real.'
    )

    def handle(self, *args, **options):
        base_dir = Path(settings.BASE_DIR)
        destino_base = base_dir / CARPETA_DESTINO

        archivos = listar_archivos_del_repo(base_dir)
        escritos = 0
        vacios = 0
        errores = 0

        for rel in archivos:
            ruta = base_dir / rel
            extractor = EXTRACTORES[ruta.suffix]
            try:
                texto = ruta.read_text(encoding='utf-8')
            except Exception as e:
                self.stderr.write(f'No se pudo leer {rel}: {e}')
                errores += 1
                continue

            try:
                resultado = extractor(texto)
            except Exception as e:
                self.stderr.write(f'Error analizando {rel}: {e}')
                errores += 1
                continue

            if not resultado:
                vacios += 1
                continue

            destino = destino_base / rel
            destino.parent.mkdir(parents=True, exist_ok=True)
            destino.write_text(resultado, encoding='utf-8')
            escritos += 1

        self.stdout.write(self.style.SUCCESS(
            f'Listo: {escritos} archivo(s) con comentarios escritos en {destino_base}'
        ))
        self.stdout.write(f'{vacios} archivo(s) sin comentarios (omitidos), {errores} con error.')
