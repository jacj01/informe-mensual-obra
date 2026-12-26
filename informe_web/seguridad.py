"""Hashing de claves con Argon2id y pepper privado.

La clave inicial del Super Usuario NO se escribe en el código fuente: solo se
guarda su hash Argon2id (parámetros de ``Argon2PasswordHasher`` de Django)
calculado sobre ``clave + pepper``.

El pepper es una cadena aleatoria de 512 caracteres. Se guarda en
``instance/clave_pepper.txt`` (excluido del control de versiones) **cifrado con
DPAPI de Windows**, de modo que el archivo no contenga el secreto en claro y
solo pueda descifrarlo el usuario de Windows que ejecuta la aplicación. Sin el
pepper, un atacante que obtenga el hash no puede verificar siquiera una
contraseña candidata.

Los hashes antiguos de Werkzeug siguen siendo válidos para no dejar sin acceso
a las cuentas ya creadas; se migran solos cuando el usuario cambia su clave.
"""
import base64
import os
import secrets
from functools import lru_cache

from argon2 import PasswordHasher, Type
from argon2.exceptions import Argon2Error
from werkzeug.security import check_password_hash

try:
    import ctypes
    from ctypes import wintypes
except ImportError:  # pragma: no cover - solo fuera de Windows
    ctypes = None

_BASE = os.path.dirname(os.path.abspath(__file__))
_INSTANCE = os.path.join(_BASE, "instance")
PEPPER_FILE = os.path.join(_INSTANCE, "clave_pepper.txt")
HASH_FILE = os.path.join(_INSTANCE, "super_hash.txt")
PEPPER_CARACTERES = 512
_MARCA_DPAPI = "DPAPI:"

# Django Argon2PasswordHasher: memory_cost=102400 KiB (100 MiB),
# time_cost=2, parallelism=8, Type.ID.
_HASHER = PasswordHasher(
    time_cost=2,
    memory_cost=102400,
    parallelism=8,
    hash_len=32,
    type=Type.ID,
)


def _permisos_privados(ruta):
    try:
        os.chmod(ruta, 0o600)
    except OSError:
        pass


class _BLOB(ctypes.Structure if ctypes else object):
    _fields_ = (("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_byte))) if ctypes else ()


def _dpapi(datos, proteger):
    """Cifra o descifra con DPAPI del usuario de Windows (sin dependencias)."""
    if os.name != "nt" or ctypes is None:
        return None
    try:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        tam = len(datos)
        buffer = ctypes.create_string_buffer(datos, tam)
        entrada = _BLOB(tam, ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
        salida = _BLOB()
        fn = crypt32.CryptProtectData if proteger else crypt32.CryptUnprotectData
        fn.argtypes = [ctypes.POINTER(_BLOB), wintypes.LPCWSTR,
                       ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                       wintypes.DWORD, ctypes.POINTER(_BLOB)]
        fn.restype = wintypes.BOOL
        descripcion = "Pepper privado de Informe Mensual de Obra" if proteger else None
        if not fn(ctypes.byref(entrada), descripcion, None, None, None, 0,
                  ctypes.byref(salida)):
            return None
        resultado = ctypes.string_at(salida.pbData, salida.cbData)
        kernel32.LocalFree(salida.pbData)
        return resultado
    except Exception:
        return None


def proteger_texto(texto):
    """Devuelve el texto cifrado con DPAPI (o el original si no hay DPAPI)."""
    cifrado = _dpapi(texto.encode("utf-8"), True)
    if cifrado is None:
        return texto
    return _MARCA_DPAPI + base64.b64encode(cifrado).decode("ascii")


def desproteger_texto(valor):
    """Descifra un valor marcado como DPAPI; el resto se devuelve intacto."""
    if not valor.startswith(_MARCA_DPAPI):
        return valor
    cifrado = base64.b64decode(valor[len(_MARCA_DPAPI):])
    claro = _dpapi(cifrado, False)
    if claro is None:
        raise RuntimeError(
            "No se pudo descifrar el pepper privado. Debe ejecutar la "
            "aplicación con el mismo usuario de Windows que lo creó.")
    return claro.decode("utf-8")


def _escribir_pepper(valor):
    os.makedirs(_INSTANCE, exist_ok=True)
    with open(PEPPER_FILE, "w", encoding="utf-8") as fh:
        fh.write(proteger_texto(valor))
    _permisos_privados(PEPPER_FILE)


def _crear_pepper():
    """Genera un pepper aleatorio de exactamente 512 caracteres."""
    # 384 bytes -> 512 caracteres en base64url, sin relleno.
    valor = secrets.token_urlsafe(PEPPER_CARACTERES * 3 // 4)
    _escribir_pepper(valor)
    return valor


@lru_cache(maxsize=1)
def pepper():
    """Devuelve el pepper privado; lo crea o migró a DPAPI si hace falta."""
    try:
        with open(PEPPER_FILE, "r", encoding="utf-8") as fh:
            texto = fh.read().strip()
    except OSError:
        return _crear_pepper()
    valor = desproteger_texto(texto)
    if len(valor) != PEPPER_CARACTERES:
        raise RuntimeError(
            "El pepper privado debe tener %d caracteres; no se modifique "
            "instance/clave_pepper.txt." % PEPPER_CARACTERES)
    if not texto.startswith(_MARCA_DPAPI):
        _escribir_pepper(valor)  # migra el archivo antiguo a DPAPI
    return valor


def hash_clave(clave):
    """Devuelve el hash Argon2id de ``clave`` usando el pepper privado."""
    if not clave:
        raise ValueError("La clave no puede estar vacía")
    return _HASHER.hash(clave + pepper())


def verificar_clave(almacenada, propuesta):
    """Verifica una clave contra un hash Argon2id o Werkzeug (legacy)."""
    if not almacenada or propuesta is None:
        return False
    if str(almacenada).startswith("$argon2id$"):
        try:
            return _HASHER.verify(almacenada, propuesta + pepper())
        except Argon2Error:
            return False
    try:
        return check_password_hash(almacenada, propuesta)
    except (ValueError, TypeError):
        return False


def hash_super_privado():
    """Lee el hash inicial del Super Usuario desde ``instance/``."""
    try:
        with open(HASH_FILE, "r", encoding="utf-8") as fh:
            valor = fh.read().strip()
    except OSError:
        return None
    return valor or None


def instalar_clave_super(clave):
    """Escribe el pepper (si falta) y el hash privado del Super Usuario.

    Se usa en la puesta en marcha: la contraseña se pasa como argumento, de
    modo que el texto claro nunca queda grabado en el repositorio.
    """
    if not clave:
        raise ValueError("La clave no puede estar vacía")
    pepper()
    os.makedirs(_INSTANCE, exist_ok=True)
    with open(HASH_FILE, "w", encoding="utf-8") as fh:
        fh.write(hash_clave(clave))
    _permisos_privados(HASH_FILE)
    return HASH_FILE
