from datetime import date, timedelta

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import models
from django.utils import timezone

COOKIE_VENCE_DESPUES = timedelta(hours=2)


class Profesor(models.Model):
    moodle_id = models.IntegerField(unique=True)
    nombre = models.CharField(max_length=255)
    url = models.URLField()
    moodle_cookie_cifrada = models.TextField(blank=True, null=True)
    moodle_cookie_guardada_en = models.DateTimeField(blank=True, null=True)
    tour_visto_en = models.DateTimeField(blank=True, null=True)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='profesor_perfil'
    )

    creado = models.DateTimeField(auto_now_add=True)
    actualizado = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['nombre']

    def __str__(self):
        return self.nombre

    def cookie_vigente(self):
        if not self.moodle_cookie_cifrada or not self.moodle_cookie_guardada_en:
            return False
        return timezone.now() - self.moodle_cookie_guardada_en < COOKIE_VENCE_DESPUES

    def borrar_cookie(self):
        self.moodle_cookie_cifrada = None
        self.moodle_cookie_guardada_en = None
        self.save(update_fields=['moodle_cookie_cifrada', 'moodle_cookie_guardada_en'])


class RestablecimientoContrasena(models.Model):
    MAX_INTENTOS = 5
    VIGENCIA = timedelta(minutes=30)

    profesor = models.OneToOneField(Profesor, on_delete=models.CASCADE, related_name='restablecimiento')
    codigo_hash = models.CharField(max_length=128)
    creado_en = models.DateTimeField(auto_now_add=True)
    expira_en = models.DateTimeField()
    intentos_fallidos = models.PositiveSmallIntegerField(default=0)
    generado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )

    @classmethod
    def crear_para(cls, profesor, codigo_en_claro, generado_por):
        obj, _ = cls.objects.update_or_create(
            profesor=profesor,
            defaults={
                'codigo_hash': make_password(codigo_en_claro),
                'expira_en': timezone.now() + cls.VIGENCIA,
                'intentos_fallidos': 0,
                'generado_por': generado_por,
            },
        )
        return obj

    def vigente(self):
        return timezone.now() < self.expira_en and self.intentos_fallidos < self.MAX_INTENTOS

    def verificar(self, codigo_en_claro):
        if not self.vigente():
            return False
        return check_password(codigo_en_claro, self.codigo_hash)

    def registrar_intento_fallido(self):
        self.intentos_fallidos += 1
        self.save(update_fields=['intentos_fallidos'])


class FechasParciales(models.Model):

    profesor = models.OneToOneField(
        Profesor,
        on_delete=models.CASCADE,
        related_name='fechas_parciales'
    )

    p1_inicio = models.DateField(null=True, blank=True)
    p1_fin = models.DateField(null=True, blank=True)
    p2_inicio = models.DateField(null=True, blank=True)
    p2_fin = models.DateField(null=True, blank=True)
    p3_inicio = models.DateField(null=True, blank=True)
    p3_fin = models.DateField(null=True, blank=True)
    p4_inicio = models.DateField(null=True, blank=True)
    p4_fin = models.DateField(null=True, blank=True)

    actualizado = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Fechas de parciales - {self.profesor}"


class PesosCategorias(models.Model):

    profesor = models.OneToOneField(
        Profesor,
        on_delete=models.CASCADE,
        related_name='pesos_categorias'
    )

    mitek = models.PositiveSmallIntegerField(default=0)
    etek = models.PositiveSmallIntegerField(default=0)
    training = models.PositiveSmallIntegerField(default=0)
    designlab = models.PositiveSmallIntegerField(default=0)
    examen = models.PositiveSmallIntegerField(default=0)

    actualizado = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Pesos de categorias - {self.profesor}"


PESOS_DEFAULT = {'mitek': 10, 'etek': 20, 'training': 20, 'designlab': 20, 'examen': 30}
RANGOS_PARCIALES_DEFAULT_MESES = {
    1: (2, 1, 4, 30),
    2: (5, 1, 6, 30),
    3: (7, 1, 9, 30),
    4: (10, 1, 11, 30),
}


def _rango_parcial_default(numero, anio):
    mes_ini, dia_ini, mes_fin, dia_fin = RANGOS_PARCIALES_DEFAULT_MESES[numero]
    return date(anio, mes_ini, dia_ini), date(anio, mes_fin, dia_fin)


def asegurar_config_tareas_default(profesor, forzar=False):
    anio = date.today().year

    fechas, _ = FechasParciales.objects.get_or_create(profesor=profesor)
    cambios = False
    for i in range(1, 5):
        inicio_default, fin_default = _rango_parcial_default(i, anio)
        campo_inicio, campo_fin = f'p{i}_inicio', f'p{i}_fin'
        if forzar or not getattr(fechas, campo_inicio):
            setattr(fechas, campo_inicio, inicio_default)
            cambios = True
        if forzar or not getattr(fechas, campo_fin):
            setattr(fechas, campo_fin, fin_default)
            cambios = True
    if cambios:
        fechas.save()

    pesos, _ = PesosCategorias.objects.get_or_create(profesor=profesor)
    cambios = False
    for cat, valor in PESOS_DEFAULT.items():
        if forzar or not getattr(pesos, cat):
            setattr(pesos, cat, valor)
            cambios = True
    if cambios:
        pesos.save()

    return fechas, pesos


from django.db import models


NOMBRE_FACULTAD_IMPORTADAS = 'Importadas'


class Facultad(models.Model):
    nombre = models.CharField(max_length=255, unique=True)

    creado = models.DateTimeField(auto_now_add=True)
    actualizado = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['nombre']

    def __str__(self):
        return self.nombre

class Carrera(models.Model):

    facultad = models.ForeignKey(
        Facultad,
        on_delete=models.CASCADE,
        related_name='carreras'
    )

    nombre = models.CharField(max_length=255)

    creado = models.DateTimeField(auto_now_add=True)
    actualizado = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['nombre']
        unique_together = ['facultad', 'nombre']

    def __str__(self):
        return self.nombre
    
class Nivel(models.Model):

    nombre = models.CharField(
        max_length=100,
        unique=True
    )

    creado = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['nombre']

    def __str__(self):
        return self.nombre
    
class Materia(models.Model):

    gestion = models.IntegerField()

    grupo = models.CharField(
        max_length=20,
        blank=True,
        null=True
    )

    turno = models.CharField(
        max_length=20,
        blank=True,
        null=True
    )

    sigla = models.CharField(
        max_length=100,
        blank=True,
        null=True
    )

    nombre = models.CharField(
        max_length=255
    )

    moodle_nombre = models.CharField(
        max_length=500,
        unique=True
    )

    moodle_url = models.URLField()

    carrera = models.ForeignKey(
        Carrera,
        on_delete=models.CASCADE,
        related_name='materias'
    )

    nivel = models.ForeignKey(
        Nivel,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='materias'
    )

    profesores = models.ManyToManyField(
        Profesor,
        related_name='materias',
        blank=True
    )

    activo = models.BooleanField(default=True)

    creado = models.DateTimeField(auto_now_add=True)
    actualizado = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['gestion', 'nombre']

    def __str__(self):
        return f"{self.gestion} - {self.nombre}"
    
from django.db import models


class Unidad(models.Model):

    materia = models.ForeignKey(
        "Materia",
        on_delete=models.CASCADE,
        related_name="unidades"
    )

    nombre = models.CharField(max_length=255)

    def __str__(self):

        return self.nombre


class Tarea(models.Model):

    unidad = models.ForeignKey(
        Unidad,
        on_delete=models.CASCADE,
        related_name="tareas"
    )

    moodle_id = models.IntegerField(
        unique=True
    )

    titulo = models.CharField(
        max_length=500
    )

    tipo = models.CharField(
        max_length=100
    )

    apertura = models.CharField(
        max_length=255,
        null=True,
        blank=True
    )

    cierre = models.CharField(
        max_length=255,
        null=True,
        blank=True
    )

    url = models.URLField(
        max_length=1000
    )

    descripcion = models.TextField(
        null=True,
        blank=True
    )

    url_entrega = models.URLField(
        max_length=1000,
        null=True,
        blank=True
    )

    CATEGORIAS = [
        ('mitek', 'Mi-Tek'),
        ('etek', 'E-Tek'),
        ('training', 'Training'),
        ('designlab', 'Design Lab'),
        ('examen', 'Examen'),
    ]

    categoria = models.CharField(
        max_length=20,
        choices=CATEGORIAS,
        null=True,
        blank=True
    )

    parcial = models.PositiveSmallIntegerField(
        null=True,
        blank=True
    )

    def __str__(self):

        return self.titulo


class Estudiante(models.Model):

    moodle_userid = models.IntegerField(
        unique=True
    )

    nombre = models.CharField(
        max_length=255
    )

    email = models.EmailField(
        unique=True,
        null=True,
        blank=True,
    )

    def __str__(self):

        return self.nombre


class Entrega(models.Model):

    tarea = models.ForeignKey(
        Tarea,
        on_delete=models.CASCADE,
        related_name="entregas"
    )

    estudiante = models.ForeignKey(
        Estudiante,
        on_delete=models.CASCADE,
        related_name="entregas"
    )

    estado = models.CharField(
        max_length=255,
        null=True,
        blank=True
    )

    calificacion = models.CharField(
        max_length=100,
        null=True,
        blank=True
    )

    nota = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True
    )

    nota_maxima = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True
    )

    ultima_mod_entrega = models.CharField(
        max_length=255,
        null=True,
        blank=True
    )

    ultima_mod_calificacion = models.CharField(
        max_length=255,
        null=True,
        blank=True
    )

    comentarios_entrega = models.TextField(
        null=True,
        blank=True
    )

    texto_en_linea = models.TextField(
        null=True,
        blank=True
    )

    comentarios_feedback = models.TextField(
        null=True,
        blank=True
    )

    calificacion_final = models.CharField(
        max_length=100,
        null=True,
        blank=True
    )

    link_calificar = models.URLField(
        max_length=1000,
        null=True,
        blank=True
    )

    class Meta:

        unique_together = ("tarea", "estudiante")

    def __str__(self):

        return f"{self.estudiante} - {self.tarea}"


class AccesoCurso(models.Model):

    materia = models.ForeignKey(
        Materia,
        on_delete=models.CASCADE,
        related_name='accesos'
    )

    moodle_userid = models.IntegerField()

    rol = models.CharField(max_length=255, null=True, blank=True)

    ultimo_acceso = models.CharField(max_length=255, null=True, blank=True)
    fecha_inicio_matricula = models.CharField(max_length=255, null=True, blank=True)
    fecha_matriculacion = models.CharField(max_length=255, null=True, blank=True)

    actualizado = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('materia', 'moodle_userid')

    def __str__(self):
        return f"acceso {self.moodle_userid} - {self.materia}"


class ConfiguracionInstitucional(models.Model):

    nota_aprobacion = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=61,
        help_text='Nota minima sobre 100 para considerar un parcial aprobado.',
    )

    visitante_habilitado = models.BooleanField(
        default=False,
        help_text='Si esta activo, el login muestra un boton "Visitante" que loguea sin '
                   'cuenta a una sesion de solo lectura (Resumen, Estudiantes, Reportes).',
    )

    banda_riesgo_medio_desde = models.DecimalField(
        max_digits=3, decimal_places=2, default=0.30,
        help_text='Probabilidad (0-1) desde la cual una prediccion pasa de banda "bajo" a "medio".',
    )
    banda_riesgo_alto_desde = models.DecimalField(
        max_digits=3, decimal_places=2, default=0.60,
        help_text='Probabilidad (0-1) desde la cual una prediccion pasa de banda "medio" a "alto".',
    )
    sobrecarga_tareas_minimas = models.PositiveSmallIntegerField(
        default=4,
        help_text='Cantidad minima de tareas pendientes (vencidas o no) para considerar sobrecarga, '
                   'junto con riesgo alto del modelo de acumulacion.',
    )

    unidades_por_parcial = models.PositiveSmallIntegerField(
        default=2,
        help_text='Cantidad de Unidades (UT) que cada parcial abarca, para saber si una '
                   'Unidad sin titulo real ya deberia estar cargada segun la fecha de hoy.',
    )

    mensajes_resultado_detallados = models.BooleanField(
        default=False,
        help_text='Mostrar el mensaje completo de cada acción en el popup, en vez del resumen '
                   '(cantidades) que se muestra por defecto. El mensaje completo siempre queda '
                   'disponible en la consola del navegador (F12) aunque esto esté desactivado.',
    )

    actualizado = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Nota de aprobación: {self.nota_aprobacion}/100"

    @classmethod
    def actual(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def banda_de(self, probabilidad):
        if probabilidad >= float(self.banda_riesgo_alto_desde):
            return PrediccionRiesgo.ALTO
        if probabilidad >= float(self.banda_riesgo_medio_desde):
            return PrediccionRiesgo.MEDIO
        return PrediccionRiesgo.BAJO


class TrabajoExtraccion(models.Model):

    job_id = models.CharField(max_length=64, blank=True, default='')
    usuario = models.CharField(max_length=255, blank=True, default='')
    en_curso = models.BooleanField(default=False)
    iniciado = models.DateTimeField(null=True, blank=True)
    detener = models.BooleanField(default=False)
    paso_actual = models.CharField(max_length=255, blank=True, default='')

    def __str__(self):
        if self.en_curso:
            return f"candado ocupado por {self.usuario} (job {self.job_id})"
        return "candado libre"


class ArchivoTarea(models.Model):

    tarea = models.ForeignKey(
        Tarea,
        on_delete=models.CASCADE,
        related_name="archivos_tarea"
    )

    nombre = models.CharField(
        max_length=500
    )

    url = models.URLField(
        max_length=1500
    )

    fecha = models.CharField(
        max_length=255,
        null=True,
        blank=True
    )

    def __str__(self):

        return self.nombre


class ArchivoEntrega(models.Model):

    entrega = models.ForeignKey(
        Entrega,
        on_delete=models.CASCADE,
        related_name="archivos_entrega"
    )

    nombre = models.CharField(
        max_length=500
    )

    url = models.URLField(
        max_length=1500
    )

    fecha = models.CharField(
        max_length=255,
        null=True,
        blank=True
    )

    def __str__(self):

        return self.nombre


class PerfilUsuario(models.Model):

    ADMINISTRADOR = 'administrador'
    DECANO = 'decano'
    DOCENTE = 'docente'
    VISITANTE = 'visitante'
    ROLES = [
        (ADMINISTRADOR, 'Administrador'),
        (DECANO, 'Decano'),
        (DOCENTE, 'Docente'),
        (VISITANTE, 'Visitante'),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='perfil'
    )

    rol = models.CharField(max_length=20, choices=ROLES, default=DOCENTE)

    facultades = models.ManyToManyField(
        Facultad,
        blank=True,
        related_name='decanos',
        help_text='Solo para rol Decano: ve todas las carreras/materias de estas facultades.',
    )
    carreras = models.ManyToManyField(
        Carrera,
        blank=True,
        related_name='decanos',
        help_text='Solo para rol Decano: ve todas las materias de estas carreras.',
    )
    materias = models.ManyToManyField(
        Materia,
        blank=True,
        related_name='decanos',
        help_text='Solo para rol Decano: ve estas materias sueltas, sin asignar toda la carrera.',
    )

    actualizado = models.DateTimeField(auto_now=True)

    ultima_extraccion = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.user.username} ({self.get_rol_display()})"


class PrediccionRiesgo(models.Model):

    ACUMULACION = 'acumulacion'
    INACTIVIDAD = 'inactividad'
    TIPOS = [
        (ACUMULACION, 'Riesgo de acumulación'),
        (INACTIVIDAD, 'Riesgo de inactividad'),
    ]

    BAJO = 'bajo'
    MEDIO = 'medio'
    ALTO = 'alto'
    BANDAS = [
        (BAJO, 'Bajo'),
        (MEDIO, 'Medio'),
        (ALTO, 'Alto'),
    ]

    estudiante = models.ForeignKey(
        Estudiante, on_delete=models.CASCADE, related_name='predicciones_riesgo',
    )
    tarea = models.ForeignKey(
        Tarea, on_delete=models.CASCADE, null=True, blank=True, related_name='predicciones_riesgo',
    )
    tipo_modelo = models.CharField(max_length=20, choices=TIPOS)
    probabilidad = models.FloatField()
    banda = models.CharField(max_length=10, choices=BANDAS)
    calculado_en = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['tipo_modelo', 'banda'])]

    def __str__(self):
        return f"{self.estudiante} - {self.get_tipo_modelo_display()} ({self.banda})"
