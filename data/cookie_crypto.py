
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

POSICION_FRAGMENTO = 10
LARGO_FRAGMENTO = 4


def _derivar_clave(user):
    password_hash = user.password or ''
    fragmento = password_hash[POSICION_FRAGMENTO:POSICION_FRAGMENTO + LARGO_FRAGMENTO]
    material = (fragmento + settings.SECRET_KEY).encode('utf-8')
    digest = hashlib.sha256(material).digest()
    return base64.urlsafe_b64encode(digest)


def cifrar_cookie(user, valor):
    f = Fernet(_derivar_clave(user))
    return f.encrypt(valor.encode('utf-8')).decode('utf-8')


def descifrar_cookie(user, token):
    if not token:
        return None
    f = Fernet(_derivar_clave(user))
    try:
        return f.decrypt(token.encode('utf-8')).decode('utf-8')
    except (InvalidToken, ValueError):
        return None
