import threading
import time
import uuid
from datetime import timedelta

from django.db import connections, transaction
from django.utils import timezone

from data.models import TrabajoExtraccion

LOCK_TIMEOUT_SECONDS = 120


class DbStopEvent:

    _CACHE_SECONDS = 1.0

    def __init__(self, job_id):
        self.job_id = job_id
        self._cached = False
        self._cached_at = 0.0

    def is_set(self):
        ahora = time.monotonic()
        if ahora - self._cached_at < self._CACHE_SECONDS:
            return self._cached
        self._cached = self._consultar_en_hilo_aparte()
        self._cached_at = ahora
        return self._cached

    def _consultar_en_hilo_aparte(self):
        resultado = {}

        def consulta():
            try:
                resultado['valor'] = TrabajoExtraccion.objects.filter(
                    pk=1, job_id=self.job_id, detener=True
                ).exists()
            finally:
                connections.close_all()

        hilo = threading.Thread(target=consulta)
        hilo.start()
        hilo.join()
        return resultado.get('valor', False)

    def set_paso(self, texto):
        def escribir():
            try:
                TrabajoExtraccion.objects.filter(pk=1, job_id=self.job_id).update(paso_actual=texto)
            finally:
                connections.close_all()

        threading.Thread(target=escribir, daemon=True).start()


def try_acquire_lock(usuario):
    with transaction.atomic():
        candado, _ = TrabajoExtraccion.objects.select_for_update().get_or_create(pk=1)

        aviso = None
        if candado.en_curso:
            vencido = (
                candado.iniciado is not None
                and timezone.now() - candado.iniciado > timedelta(seconds=LOCK_TIMEOUT_SECONDS)
            )
            if not vencido:
                return None, None
            segundos = int((timezone.now() - candado.iniciado).total_seconds())
            aviso = (
                f'Se liberó automáticamente un candado vencido: lo tenía "{candado.usuario}" '
                f'hace {segundos}s sin liberarlo (probablemente un worker murió a mitad de la '
                f'extracción anterior).'
            )
            print(f"[extraction_lock] {aviso}")

        job_id = uuid.uuid4().hex
        candado.job_id = job_id
        candado.usuario = usuario
        candado.en_curso = True
        candado.iniciado = timezone.now()
        candado.detener = False
        candado.save()

    return job_id, aviso


def release_lock(job_id):
    TrabajoExtraccion.objects.filter(pk=1, job_id=job_id).update(
        en_curso=False, detener=False, paso_actual=''
    )


def current_lock():
    return TrabajoExtraccion.objects.filter(pk=1, en_curso=True).first()


def request_stop():
    candado = current_lock()
    if not candado:
        return False
    filas = TrabajoExtraccion.objects.filter(pk=1, job_id=candado.job_id).update(detener=True)
    return filas > 0


def get_stop_event(job_id):
    return DbStopEvent(job_id)
