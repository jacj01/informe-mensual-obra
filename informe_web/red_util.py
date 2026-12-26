# Utilidades para el modo red del aplicativo (Administrador / Cliente).

# El aplicativo puede instalarse en dos modos:
#   - "administrador": equipo principal que aloja la base de datos y el
#     servidor web. Todos los demas equipos (clientes) se conectan a este.
#   - "cliente": equipo terminal que solo abre el navegador apuntando al
#     servidor del Administrador (en la misma red local o por Tailscale);
#     en modo cliente NO se crea base de datos ni se inicia un servidor local.

# La configuracion se lee de "config_red.py", que es generado por el
# instalador (Inno Setup) segun el tipo de instalacion elegida. Si el archivo
# no existe o esta mal formado, se asume modo administrador (comportamiento
# historico del aplicativo).
import ast
import logging
from pathlib import Path

_BASE = Path(__file__).resolve().parent
_CONFIG = _BASE / "config_red.py"

_DEFECTO = {
    "MODO": "administrador",
    "SERVIDOR_URL": "http://127.0.0.1:5000",
}


def config_red():
    """Devuelve el dict {MODO, SERVIDOR_URL} vigente (con valores seguros).

    El archivo se analiza como literales Python: nunca se ejecuta código.
    Solo se aceptan asignaciones simples a las claves conocidas; cualquier
    problema se registra en el log en lugar de pasar inadvertido.
    """
    cfg = dict(_DEFECTO)
    if _CONFIG.exists():
        valores = {}
        try:
            arbol = ast.parse(_CONFIG.read_text(encoding="utf-8-sig"),
                              filename=str(_CONFIG))
            for nodo in arbol.body:
                if not isinstance(nodo, ast.Assign) or len(nodo.targets) != 1:
                    continue
                dest = nodo.targets[0]
                if not isinstance(dest, ast.Name) or dest.id not in _DEFECTO:
                    continue
                valor = ast.literal_eval(nodo.value)
                if isinstance(valor, (str, int, float, bool)):
                    valores[dest.id] = valor
        except Exception as exc:
            logging.getLogger("config_red").warning(
                "No se pudo leer %s; se aplica la configuración por defecto: %s",
                _CONFIG, exc)
        modo = str(valores.get("MODO", "")).strip().lower()
        if modo in ("administrador", "cliente"):
            cfg["MODO"] = modo
        elif modo:
            logging.getLogger("config_red").warning(
                "Modo desconocido %r en %s; se usa %r.",
                modo, _CONFIG, _DEFECTO["MODO"])
        url = str(valores.get("SERVIDOR_URL", "")).strip().rstrip("/")
        if url:
            cfg["SERVIDOR_URL"] = url
    return cfg


def es_cliente():
    """True si esta instalacion esta configurada como equipo cliente."""
    return config_red()["MODO"] == "cliente"


def servidor_url():
    """URL a la que debe conectarse este equipo (modo cliente)."""
    return config_red()["SERVIDOR_URL"]


if __name__ == "__main__":
    # Salida para los lanzadores .bat: "modo|url" (sin comillas anidadas).
    cfg = config_red()
    print(f"{cfg['MODO']}|{cfg['SERVIDOR_URL']}")