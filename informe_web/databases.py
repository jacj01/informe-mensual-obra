"""Gestión de bases de datos del aplicativo (multi-base).

Estructura:
  - BASE MAESTRA (instance/informe.db): cuentas globales (Super Usuario y
    Administradores) y la suscripción/licencia.
  - BASE POR ADMINISTRADOR (instance/datos/admin_<id>/informe.db): los datos
    de proyecto de cada Administrador (cabecera, presupuesto, gastos, almacén
    y planilla) junto con sus operadores (rol Usuario).

La base maestra también respeta INFORME_DB (usado en pruebas) y los datos de
cada administrador se guardan en INFORME_DATOS_DIR (también aislable en
pruebas).
"""
import os
import threading

from flask import current_app
from sqlalchemy import create_engine, text
import sqlalchemy as sa
from sqlalchemy.orm import scoped_session, sessionmaker

from models import db

# Base por Administrador: las columnas nuevas de las tablas de negocio se
# alinean en cada base tenant con _alinear_tabla (según el modelo SQLAlchemy).

_BASE = os.path.dirname(os.path.abspath(__file__))
_DEFECTO_MAESTRA = "sqlite:///" + os.path.join(_BASE, "instance", "informe.db")
DATOS_DIR = (os.environ.get("INFORME_DATOS_DIR")
             or os.path.join(_BASE, "instance", "datos"))

# Tablas que solo existen en la base maestra (globales).
TABLAS_MAESTRAS = {"usuario", "suscripcion", "suscripcion_historial",
                   "licencias_usadas", "licencias_emitidas"}
# Tablas de negocio: propias de cada Administrador (se descubren una sola vez).
TABLAS_NEGOCIO = []

master_engine = None
master_session = None
_tenants = {}
# Tenants cuyo esquema ya fue creado/alineado en este proceso: evita repetir
# create_all + migraciones en cada login fallido o cada peticion (CN-007).
_TENANT_LISTOS = set()
# CN-014: cada tenant se migra como máximo una vez por proceso, incluso si dos
# peticiones (hilos de Waitress) llegan simultáneamente al mismo administrador.
_TENANT_LOCKS = {}
_TENANT_LOCKS_GLOBAL = threading.Lock()


class _MotoresPorHilo(dict):
    """``db.engines`` con el motor por defecto aislado por hilo.

    Flask-SQLAlchemy resuelve ``db.session`` desde ``db.engines[None]`` en cada
    sentencia. Un diccionario global compartido permite que, con varios hilos,
    una petición del administrador A ejecute SQL con el motor del B. Esta
    subclase mantiene el valor de la clave ``None`` en almacenamiento local de
    hilo: cada petición ve siempre su propio motor sin tocar las demás.
    """

    def __init__(self, inicial=None):
        super().__init__(inicial or {})
        self._local = threading.local()

    def _motor_hilo(self):
        return getattr(self._local, "engine", None)

    def __contains__(self, clave):
        return (clave is None and self._motor_hilo() is not None) or \
            super().__contains__(clave)

    def __getitem__(self, clave):
        if clave is None:
            motor = self._motor_hilo()
            if motor is not None:
                return motor
        return super().__getitem__(clave)

    def get(self, clave, defecto=None):
        if clave in self:
            return self[clave]
        return defecto

    def __setitem__(self, clave, valor):
        if clave is None:
            self._local.engine = valor
        else:
            super().__setitem__(clave, valor)


def _lock_tenant(admin_id):
    """Devuelve el lock exclusivo de un tenant (creado bajo un lock global)."""
    with _TENANT_LOCKS_GLOBAL:
        lock = _TENANT_LOCKS.get(admin_id)
        if lock is None:
            lock = threading.Lock()
            _TENANT_LOCKS[admin_id] = lock
        return lock


def master_url():
    """URI SQLite de la base maestra (INFORME_DB permite otra, p.ej. en pruebas)."""
    return os.environ.get("INFORME_DB") or _DEFECTO_MAESTRA


def master_path():
    """Ruta del archivo de la base maestra."""
    uri = master_url()
    if uri.startswith("sqlite:///"):
        return uri[len("sqlite:///"):]
    return uri


def _descubrir_tablas():
    if not TABLAS_NEGOCIO:
        for t in db.metadata.tables:
            if t not in TABLAS_MAESTRAS:
                TABLAS_NEGOCIO.append(t)
    return TABLAS_NEGOCIO


def tablas_negocio():
    """Nombres de las tablas de negocio (las que se aíslan por Administrador)."""
    return _descubrir_tablas()


def tablas_tenant():
    """Objetos Table que debe contener la base de un Administrador."""
    _descubrir_tablas()
    return [db.metadata.tables[t] for t in TABLAS_NEGOCIO
            if t != "usuario"] + [db.metadata.tables["usuario"]]


def tablas_maestras():
    """Objetos Table que viven solo en la base maestra (cuentas y suscripción)."""
    return [db.metadata.tables[t] for t in sorted(TABLAS_MAESTRAS)
            if t in db.metadata.tables]


def tenant_path(admin_id):
    """Ruta del archivo SQLite de un Administrador."""
    return os.path.join(DATOS_DIR, f"admin_{admin_id}", "informe.db")


def init_databases():
    """Prepara el motor maestra y una sesión dedicada a cuentas/suscripción.

    Debe llamarse dentro de un contexto de aplicación tras db.init_app().
    """
    global master_engine, master_session
    if master_engine is None:
        master_engine = db.engine
        master_session = scoped_session(sessionmaker(bind=master_engine))
    # El motor por defecto debe resolverse por hilo, no de forma global.
    # ``engines`` es una propiedad de solo lectura: se sustituye la entrada del
    # mapa por aplicación, que es el diccionario que realmente consulta la
    #sesión ORM en cada sentencia.
    if not isinstance(db.engines, _MotoresPorHilo):
        db._app_engines[current_app._get_current_object()] = \
            _MotoresPorHilo(db.engines)
    return master_engine, master_session


def tenant_engine(admin_id):
    """Motor (en caché) de la base de datos de un Administrador."""
    eng = _tenants.get(admin_id)
    if eng is None:
        ruta = tenant_path(admin_id)
        os.makedirs(os.path.dirname(ruta), exist_ok=True)
        eng = create_engine("sqlite:///" + ruta)
        _tenants[admin_id] = eng
    return eng


def _migrar_esquema_usuario(eng):
    """Alinea la tabla usuario del tenant con el modelo Usuario.

    Las bases creadas antes de la licencia por Administrador carecen de estas
    columnas y las consultas ORM del modelo Usuario (p.ej. la búsqueda de
    operadores al iniciar sesión) fallarían al seleccionarlas.
    """
    _alinear_tabla(eng, "usuario")


def _migrar_esquema_trabajador(eng):
    """Alinea la tabla trabajador del tenant con el modelo Trabajador.

    Las bases creadas antes de la planilla de pagos (sueldo mensual del
    personal técnico/administrativo, D.L. 728) carecen de estas columnas y las
    consultas ORM del modelo Trabajador fallarían al seleccionarlas.
    """
    _alinear_tabla(eng, "trabajador")


def _migrar_esquema_proyecto(eng):
    """Alinea la tabla proyecto del tenant con el modelo Proyecto.

    Las bases creadas con versiones anteriores del aplicativo pueden carecer de
    columnas añadidas posteriormente (p.ej. clasificadores, personal técnico,
    fecha de resolución de aprobación). Se agregan las columnas faltantes con
    su tipo y valor por defecto según el modelo, para que las consultas ORM no
    fallen al seleccionarlas.
    """
    _alinear_tabla(eng, "proyecto")


def _alinear_tabla(eng, nombre):
    """Agrega a la tabla indicada las columnas del modelo que le falten.

    Compara el esquema real de la tabla del tenant contra el modelo SQLAlchemy
    y ejecuta ALTER TABLE ADD COLUMN por cada columna ausente, usando el tipo y
    el valor por defecto definidos en el modelo. Es idempotente.
    """
    if nombre not in db.metadata.tables:
        return
    tabla = db.metadata.tables[nombre]
    with eng.connect() as con:
        existe = con.execute(text(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=:t"
        ), {"t": nombre}).first()
        if not existe:
            return
        cols = [r[1] for r in con.execute(text(f"PRAGMA table_info({nombre})"))]
        faltan = [c for c in tabla.columns if c.name not in cols]
        if not faltan:
            return
        for col in faltan:
            tipo = _tipo_sql(col)
            dflt = col.default.arg if col.default is not None else None
            extra = ""
            if dflt is not None and isinstance(dflt, str):
                extra = f" DEFAULT '{dflt}'"
            elif dflt is not None:
                extra = f" DEFAULT {dflt}"
            con.execute(text(
                f"ALTER TABLE {nombre} ADD COLUMN {col.name} {tipo}{extra}"))
        con.commit()


def _migrar_esquema_resto(eng):
    """Alinea las demás tablas de negocio del tenant con sus modelos.

    Cubre las tablas de negocio que no tienen migración propia (gasto,
    gasto_detalle, presupuesto, almacen_movimiento, etc.) para que las bases
    restauradas de versiones anteriores queden sincronizadas con el esquema
    actual.
    """
    for nombre in db.metadata.tables:
        if nombre in TABLAS_MAESTRAS or nombre in ("usuario", "trabajador",
                                                    "proyecto"):
            continue
        _alinear_tabla(eng, nombre)


def _tipo_sql(col):
    """Tipo SQLite correspondiente a la columna del modelo SQLAlchemy."""
    t = col.type
    if isinstance(t, sa.String):
        return f"VARCHAR({t.length or 300})"
    if isinstance(t, sa.Text):
        return "TEXT"
    if isinstance(t, sa.Integer):
        return "INTEGER"
    if isinstance(t, sa.Float):
        return "REAL"
    if isinstance(t, sa.Boolean):
        return "BOOLEAN"
    if isinstance(t, sa.Date):
        return "DATE"
    return "TEXT"


_CLASIFI_DEFECTO = {
    "clasificador_personal": "2.6.2.3.99.3",
    "clasificador_bienes": "2.6.2.3.99.4",
    "clasificador_servicios": "2.6.2.3.99.5",
    "clasificador_expediente": "2.6.8.1.3.1",
    "clasificador_liquidacion": "LIQUIDACION",
}


def _reparar_clasificadores(eng):
    """Garantiza que las 5 columnas de clasificador del proyecto tengan valores
    validos y unicos (PERSONAL, BIENES, SERVICIOS, EXPEDIENTE, LIQUIDACION).

    Corrige instalaciones antiguas cuyos clasificadores quedaron vacios, NULL o
    duplicados (p.ej. SERVICIOS = BIENES), lo que hacia desaparecer la opcion
    'SERVICIOS' del combobox 'Clasificador a usar' en otras maquinas.
    """
    cols_modelo = [c for c in _CLASIFI_DEFECTO]
    with eng.connect() as con:
        existe = con.execute(text(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='proyecto'"
        )).first()
        if not existe:
            return
        reales = [r[1] for r in con.execute(text("PRAGMA table_info(proyecto)"))]
        # 1) Llenar vacios/NULL con su clasificador por defecto
        for campo, cod in _CLASIFI_DEFECTO.items():
            if campo not in reales:
                continue
            con.execute(text(
                f"UPDATE proyecto SET {campo} = :c "
                f"WHERE {campo} IS NULL OR {campo} = ''"), {"c": cod})
        # 2) Si dos clasificadores distintos comparten codigo (colision), resolver
        fila = con.execute(text(
            "SELECT clasificador_personal, clasificador_bienes, "
            "clasificador_servicios, clasificador_expediente, "
            "clasificador_liquidacion FROM proyecto LIMIT 1"
        )).first()
        if fila:
            usados = {}
            for campo, valor in zip(cols_modelo, fila):
                clave = (valor or "").strip().upper()
                if clave in usados:
                    # Duplicado: restaurar el valor por defecto propio de este campo
                    con.execute(text(
                        f"UPDATE proyecto SET {campo} = :c"), {"c": _CLASIFI_DEFECTO[campo]})
                else:
                    usados[clave] = campo
        con.commit()


def _renombrar_componente_supervision(eng):
    """Renombra el componente 'Gestion de Supervisión' a 'Gastos de Supervisión'
    en los datos existentes de la base del Administrador."""
    from sqlalchemy import text as _text
    with eng.connect() as con:
        for tabla in ("presupuesto", "gasto"):
            existe = con.execute(
                _text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:t"),
                {"t": tabla}).first()
            if not existe:
                continue
            cols = [r[1] for r in con.execute(
                _text(f"PRAGMA table_info({tabla})"))]
            if "componente" not in cols:
                continue
            con.execute(
                _text(
                    f"UPDATE {tabla} SET componente = 'Gastos de Supervisión' "
                    "WHERE componente = 'Gestion de Supervisión'"))
        con.commit()


def ensure_tenant(admin_id):
    """Crea (si no existe) la base del Administrador con sus tablas.

    Las operaciones pesadas (create_all y migraciones de esquema) se ejecutan
    una sola vez por proceso; los accesos posteriores reutilizan el motor en
    caché y solo verifican si la base sigue existiendo.
    """
    eng = tenant_engine(admin_id)
    if admin_id in _TENANT_LISTOS:
        return eng
    with _lock_tenant(admin_id):
        if admin_id in _TENANT_LISTOS:
            return eng
        db.metadata.create_all(bind=eng, tables=tablas_tenant())
        _migrar_esquema_usuario(eng)
        _migrar_esquema_trabajador(eng)
        _migrar_esquema_proyecto(eng)
        _reparar_clasificadores(eng)
        _migrar_esquema_resto(eng)
        _renombrar_componente_supervision(eng)
        _TENANT_LISTOS.add(admin_id)
    return eng


def forget_tenant(admin_id):
    """Marca un tenant como pendiente de re-migración (tras restaurar/recrear)."""
    _TENANT_LISTOS.discard(admin_id)


def tenant_session(admin_id):
    """Sesión SQLAlchemy aislada para la base de un Administrador."""
    return sessionmaker(bind=tenant_engine(admin_id))()


def dispose_tenant(admin_id):
    """Libera el motor de la base de un Administrador (p.ej. tras restaurar)."""
    eng = _tenants.pop(admin_id, None)
    _TENANT_LISTOS.discard(admin_id)
    if eng is not None:
        eng.dispose()


def bind_session(engine):
    """Apunta la sesión ORM por defecto al motor correspondiente al hilo actual.

    Se invoca al inicio de cada petición con el motor correcto según la sesión
    del navegador (base del administrador o maestra). ``db.engines`` es un
    ``_MotoresPorHilo``: asignar la clave ``None`` modifica solo el hilo que
    atiende esta petición, de modo que otra petición no puede cambiar el motor
    mientras ésta ejecuta sentencias.
    """
    if engine is None:
        return
    try:
        db.engines[None] = engine
    except (RuntimeError, TypeError):
        pass
    db.session.remove()
