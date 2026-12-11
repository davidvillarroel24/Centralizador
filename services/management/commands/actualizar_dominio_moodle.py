from django.core.management.base import BaseCommand
from django.db.models import Value
from django.db.models.functions import Replace

from data.models import ArchivoEntrega, ArchivoTarea, Entrega, Materia, Profesor, Tarea

DOMINIO_ANTIGUO_DEFAULT = 'https://moodle-108854-0.cloudclusters.net'
DOMINIO_NUEVO_DEFAULT = 'https://tecbamoodle.com'

# (modelo, [campos]) - todos los campos que pueden traer el dominio de Moodle incrustado:
# las URLField de siempre, mas las TextField con contenido HTML/texto libre que Moodle
# entrega con links o imagenes absolutas apuntando al dominio viejo (descripcion de tarea,
# comentarios y texto en linea de una entrega).
MODELOS_Y_CAMPOS = [
    (Profesor, ['url']),
    (Materia, ['moodle_url']),
    (Tarea, ['url', 'url_entrega', 'descripcion']),
    (Entrega, ['link_calificar', 'comentarios_entrega', 'texto_en_linea', 'comentarios_feedback']),
    (ArchivoTarea, ['url']),
    (ArchivoEntrega, ['url']),
]


class Command(BaseCommand):
    help = (
        'Reemplaza el dominio de Moodle guardado en la base de datos (URLs y texto libre '
        'que puedan traerlo incrustado) por el dominio nuevo. Idempotente: correrlo de '
        'nuevo cuando ya no quedan filas con el dominio viejo no cambia nada. Usar '
        '--dry-run primero para ver cuantas filas se verian afectadas sin tocar nada.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--antiguo', default=DOMINIO_ANTIGUO_DEFAULT,
                             help=f'Dominio a reemplazar (default: {DOMINIO_ANTIGUO_DEFAULT})')
        parser.add_argument('--nuevo', default=DOMINIO_NUEVO_DEFAULT,
                             help=f'Dominio nuevo (default: {DOMINIO_NUEVO_DEFAULT})')
        parser.add_argument('--dry-run', action='store_true',
                             help='Solo cuenta las filas afectadas, no modifica nada.')

    def handle(self, *args, **options):
        antiguo = options['antiguo'].rstrip('/')
        nuevo = options['nuevo'].rstrip('/')
        dry_run = options['dry_run']

        if antiguo == nuevo:
            self.stdout.write(self.style.ERROR('El dominio antiguo y el nuevo son iguales, no hay nada que hacer.'))
            return

        self.stdout.write(f"Reemplazando {antiguo!r} -> {nuevo!r}{' (dry-run, no se escribe nada)' if dry_run else ''}\n")

        total_filas = 0
        for modelo, campos in MODELOS_Y_CAMPOS:
            for campo in campos:
                filtro = {f'{campo}__icontains': antiguo}
                qs = modelo.objects.filter(**filtro)
                cantidad = qs.count()
                if cantidad == 0:
                    continue
                total_filas += cantidad
                etiqueta = f'{modelo.__name__}.{campo}'
                if dry_run:
                    self.stdout.write(f'  {etiqueta}: {cantidad} fila(s) con el dominio viejo')
                else:
                    actualizadas = qs.update(**{
                        campo: Replace(campo, Value(antiguo), Value(nuevo))
                    })
                    self.stdout.write(self.style.SUCCESS(f'  {etiqueta}: {actualizadas} fila(s) actualizadas'))

        if total_filas == 0:
            self.stdout.write(self.style.SUCCESS('No se encontro ninguna fila con el dominio viejo.'))
        elif dry_run:
            self.stdout.write(f'\nTotal: {total_filas} fila(s) se actualizarian. Correr sin --dry-run para aplicar.')
        else:
            self.stdout.write(self.style.SUCCESS(f'\nListo. {total_filas} fila(s) actualizadas en total.'))
