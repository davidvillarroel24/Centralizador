
from functools import wraps

from django.db.models import Q
from django.shortcuts import redirect

from .models import Materia, PerfilUsuario, Profesor


def get_rol(user):
    if not user or not user.is_authenticated:
        return None
    perfil = getattr(user, 'perfil', None)
    return perfil.rol if perfil else PerfilUsuario.DOCENTE


def es_administrador(user):
    return get_rol(user) == PerfilUsuario.ADMINISTRADOR


VISITANTE_USERNAME = 'visitante'
VISITANTE_MOODLE_ID = -1


def get_or_crear_visitante_compartido():
    from django.contrib.auth.models import User

    user, creado = User.objects.get_or_create(
        username=VISITANTE_USERNAME,
        defaults={'first_name': 'Visitante'},
    )
    if creado:
        user.set_unusable_password()
        user.save()

    profesor, _ = Profesor.objects.get_or_create(
        moodle_id=VISITANTE_MOODLE_ID,
        defaults={
            'nombre': VISITANTE_USERNAME,
            'url': 'https://visitante.invalido/perfil-ficticio',
            'user': user,
        },
    )
    if profesor.user_id != user.id:
        profesor.user = user
        profesor.save(update_fields=['user'])

    PerfilUsuario.objects.get_or_create(user=user, defaults={'rol': PerfilUsuario.VISITANTE})
    return user


def materias_visibles_decano(user):
    perfil = getattr(user, 'perfil', None)
    if not perfil or perfil.rol != PerfilUsuario.DECANO:
        return Materia.objects.none()

    return Materia.objects.filter(
        Q(carrera__facultad__in=perfil.facultades.all())
        | Q(carrera__in=perfil.carreras.all())
        | Q(pk__in=perfil.materias.values_list('pk', flat=True))
    ).distinct()


def materias_visibles(user, facultad_id=None, carrera_id=None):
    rol = get_rol(user)

    if rol == PerfilUsuario.ADMINISTRADOR:
        qs = Materia.objects.all()
    elif rol == PerfilUsuario.DECANO:
        qs = materias_visibles_decano(user)
    elif rol == PerfilUsuario.DOCENTE:
        profesor = Profesor.objects.filter(user=user).first()
        qs = profesor.materias.all() if profesor else Materia.objects.none()
        return qs.filter(activo=True)
    elif rol == PerfilUsuario.VISITANTE:
        qs = Materia.objects.all()
    else:
        qs = Materia.objects.none()

    if facultad_id:
        qs = qs.filter(carrera__facultad_id=facultad_id)
    elif carrera_id:
        qs = qs.filter(carrera_id=carrera_id)

    return qs.filter(activo=True)


def requiere_rol(*roles_permitidos):
    def decorador(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            if get_rol(request.user) not in roles_permitidos:
                return redirect('resumen')
            return view_func(request, *args, **kwargs)
        return wrapper
    return decorador


def rol_usuario(request):
    user = request.user
    rol = get_rol(user)
    nombre_mostrado = ''
    if user.is_authenticated:
        nombre_mostrado = user.get_full_name() or user.username
    return {
        'rol_usuario': rol,
        'rol_usuario_display': dict(PerfilUsuario.ROLES).get(rol, ''),
        'nombre_usuario_actual': nombre_mostrado,
        'ROL_ADMINISTRADOR': PerfilUsuario.ADMINISTRADOR,
        'ROL_DECANO': PerfilUsuario.DECANO,
        'ROL_DOCENTE': PerfilUsuario.DOCENTE,
        'ROL_VISITANTE': PerfilUsuario.VISITANTE,
    }
