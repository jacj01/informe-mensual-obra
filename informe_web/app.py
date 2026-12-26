"""Aplicativo web: Informe Financiero Mensual - Administracion Directa."""
import base64
import gzip
import hashlib
import hmac
import json
import logging
import shutil
import socket
import smtplib
import struct
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr
from functools import wraps

from flask import (Flask, render_template, request, redirect, url_for,
                   flash, jsonify, session, abort, Response, send_file, g)
import io
from sqlalchemy import and_, event, or_, text
from sqlalchemy.engine import Engine


@event.listens_for(Engine, "connect")
def _activar_foreign_keys(dbapi_conn, _record):
    """SQLite no activa las claves foráneas por conexión: hay que hacerlo
    explícitamente para que el borrado en cascada respete la integridad."""
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()
import seguridad

from models import (db, Proyecto, Presupuesto, Gasto, GastoDetalle,
                    CajaChicaRendicion,
                    AlmacenMovimiento, ActividadEjecutada, Trabajador, Usuario,
                    CLASIFICADORES, COMPONENTES, Suscripcion,
                    SuscripcionHistorial, LicenciaUtilizada, LicenciaEmitida,
                    PLANES_SUSCRIPCION, sumar_meses, Anexo)
import version as _app_version
import temas as _temas
from exportadores_excel import afinar_hoja, build_xl_header
from helpers import (MESES, COMPONENTES_FE06, get_proyecto, get_suscripcion,
                     suscripcion_vigente, suscripcion_usuario, gastos_mes,
                     total_gastos_mes, kpis,
                     ejecucion_por_mes, ejecucion_por_componente, fe06_rows,
                     fe06_resumen, fe06_sintesis, f05_datos, almacen_items, almacen_diario,
                     saldo_insumo, ultima_salida_insumo, almacen_valorizado, oc_para_material,
                     materiales_sobrantes_acta, almacen_consolidado,
                     caja_chica_filas,
                     meses_con_ejecucion, meses_visibles, ampliacion_presupuestal,
                     mes_inicio_manifiesto, clasificadores_proyecto,
                     calendario_mes, resumen_tareo, panel_cuadro1, panel_datos,
                     actividades_mes,
                     presupuesto_filas, PRESUPUESTO_DETALLE, detalle_clasificador,
                     get_liquidacion, get_informe_final, liquidacion_resumen,
                     liquidacion_pendientes, formato_consolidado, monto_letras,
                     DOCUMENTOS_INFORME_FINAL, obtener_indices_documentos,
                     obtener_documentos_seleccionados)
from planilla import (tabla_civil, calcular_obrero, calcular_tecnico,
                      TABLA_CIVIL_POR_ANIO)
from seed import seed
import databases as _bd
from databases import (tenant_path, tenant_engine, ensure_tenant,
                       tenant_session, dispose_tenant, init_databases, bind_session,
                       master_url, master_path, tablas_negocio, tablas_tenant,
                       tablas_maestras)

CARGOS_OBRERO = ["OPERARIO", "OFICIAL", "PEON", "GUARDIAN"]
CARGOS_TECNICO = ["RESIDENTE", "SUPERVISOR", "ADMINISTRADOR",
                  "ASISTENTE TECNICO", "ALMACENERO"]


def migrar_schema():
    """Agrega columnas nuevas a tablas existentes y migra los detalles de gasto."""
    with db.engine.connect() as conn:
        # Modo WAL: permite lecturas concurrentes con escritura (mejor para red local).
        conn.execute(text("PRAGMA journal_mode=WAL"))
        # CN-002: columna para forzar el cambio de contrasena y marcado de las
        # cuentas que aun usan las credenciales por defecto conocidas.
        ucols = [r[1] for r in conn.execute(text("PRAGMA table_info(usuario)"))]
        if "debe_cambiar_clave" not in ucols:
            conn.execute(text(
                "ALTER TABLE usuario ADD COLUMN debe_cambiar_clave BOOLEAN DEFAULT 0"))
            conn.commit()
        cuentas = conn.execute(text(
            "SELECT id, clave, rol, usuario FROM usuario "
            "WHERE COALESCE(debe_cambiar_clave,0) = 0")).fetchall()
        for fid, fclave, frol, fusr in cuentas:
            if not fclave or frol == "Super Usuario" or fusr == "super":
                continue
            # Solo la clave histórica de 'admin' exige cambio en bases
            # migradas. La del Super Usuario se entrega ya protegida con
            # Argon2id + pepper y no fuerza cambio: se modifica desde el
            # aplicativo una vez ingresado.
            try:
                if seguridad.verificar_clave(fclave, "admin"):
                    conn.execute(text(
                        "UPDATE usuario SET debe_cambiar_clave = 1 WHERE id = :i"),
                        {"i": fid})
            except Exception:
                pass
        conn.commit()
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(proyecto)"))]
        if not cols:
            # Maestra nueva o base sin tablas de negocio: no hay nada que migrar.
            return
        if "incluir_anios_anteriores" not in cols:
            conn.execute(text(
                "ALTER TABLE proyecto ADD COLUMN incluir_anios_anteriores BOOLEAN DEFAULT 1"))
            conn.commit()
        conn.execute(text(
            "UPDATE proyecto SET incluir_anios_anteriores = 1 "
            "WHERE incluir_anios_anteriores IS NULL"))
        conn.commit()

        for col in ["almacenero", "responsable_almacen", "administrador_obra"]:
            if col not in cols:
                conn.execute(text(
                    f"ALTER TABLE proyecto ADD COLUMN {col} VARCHAR(300) DEFAULT ''"))

        nuevos = {
            "fecha_inicio": "DATE",
            "fecha_fin": "DATE",
            "nuevo_final_obra": "DATE",
            "fecha_aprobacion": "DATE",
            "dias_ejecucion": "INTEGER DEFAULT 0",
            "dias_ampliacion": "INTEGER DEFAULT 0",
            "n_resolucion_adicional": "VARCHAR(200) DEFAULT ''",
            "monto_ampliacion": "FLOAT DEFAULT 0",
            "adicional_obra": "BOOLEAN DEFAULT 0",
            "adicionales": "TEXT DEFAULT ''",
            "ampliacion_presupuestal": "BOOLEAN DEFAULT 0",
        }
        for col, tipo in nuevos.items():
            if col not in cols:
                conn.execute(text(
                    f"ALTER TABLE proyecto ADD COLUMN {col} {tipo}"))
        conn.commit()

        for col in ["clasificador_personal", "clasificador_bienes",
                    "clasificador_servicios", "clasificador_expediente",
                    "clasificador_liquidacion"]:
            if col not in cols:
                conn.execute(text(
                    f"ALTER TABLE proyecto ADD COLUMN {col} VARCHAR(20) DEFAULT ''"))
        if "logo_path" not in cols:
            conn.execute(text(
                "ALTER TABLE proyecto ADD COLUMN logo_path VARCHAR(500) DEFAULT ''"))
        if "tema" not in cols:
            conn.execute(text(
                "ALTER TABLE proyecto ADD COLUMN tema VARCHAR(30) DEFAULT ''"))
        for cip_col in ["cip_supervisor", "cip_residente"]:
            if cip_col not in cols:
                conn.execute(text(
                    f"ALTER TABLE proyecto ADD COLUMN {cip_col} VARCHAR(50) DEFAULT ''"))
        for nuevo_col, tipo in {
            "colegiatura_admin": "VARCHAR(50) DEFAULT ''",
            "dni_responsable_almacen": "VARCHAR(50) DEFAULT ''",
            "asistente_tecnico": "VARCHAR(300) DEFAULT ''",
            "dni_cip_asistente": "VARCHAR(50) DEFAULT ''",
            "localidad": "VARCHAR(200) DEFAULT ''",
            "viabilidad": "VARCHAR(300) DEFAULT ''",
            "horizonte": "VARCHAR(100) DEFAULT ''",
            "sector": "VARCHAR(300) DEFAULT ''",
            "pliego": "VARCHAR(300) DEFAULT ''",
            "categoria_presupuestal": "VARCHAR(300) DEFAULT ''",
            "programa_presupuestal": "VARCHAR(300) DEFAULT ''",
            "categoria_gasto": "VARCHAR(200) DEFAULT ''",
            "grupo_generico": "VARCHAR(200) DEFAULT ''",
        }.items():
            if nuevo_col not in cols:
                conn.execute(text(
                    f"ALTER TABLE proyecto ADD COLUMN {nuevo_col} {tipo}"))
        conn.execute(text(
            "UPDATE proyecto SET clasificador_personal = '2.6.2.3.99.3' "
            "WHERE clasificador_personal IS NULL OR clasificador_personal = ''"))
        conn.execute(text(
            "UPDATE proyecto SET clasificador_bienes = '2.6.2.3.99.4' "
            "WHERE clasificador_bienes IS NULL OR clasificador_bienes = ''"))
        conn.execute(text(
            "UPDATE proyecto SET clasificador_servicios = '2.6.2.3.99.5' "
            "WHERE clasificador_servicios IS NULL OR clasificador_servicios = ''"))
        conn.execute(text(
            "UPDATE proyecto SET clasificador_expediente = '2.6.8.1.3.1' "
            "WHERE clasificador_expediente IS NULL OR clasificador_expediente = ''"))
        conn.execute(text(
            "UPDATE proyecto SET clasificador_liquidacion = 'LIQUIDACION' "
            "WHERE clasificador_liquidacion IS NULL OR clasificador_liquidacion = ''"))
        conn.commit()

        # Migracion: num_anios_anteriores y metas por año
        if "num_anios_anteriores" not in cols:
            conn.execute(text(
                "ALTER TABLE proyecto ADD COLUMN num_anios_anteriores INTEGER DEFAULT 3"))
        if "meta_ejec2023" not in cols:
            conn.execute(text(
                "ALTER TABLE proyecto ADD COLUMN meta_ejec2023 FLOAT DEFAULT 0"))
        if "meta_ejec2024" not in cols:
            conn.execute(text(
                "ALTER TABLE proyecto ADD COLUMN meta_ejec2024 FLOAT DEFAULT 0"))
        if "meta_ejec2025" not in cols:
            conn.execute(text(
                "ALTER TABLE proyecto ADD COLUMN meta_ejec2025 FLOAT DEFAULT 0"))
        conn.commit()

        # Migración de datos: renombra componente anterior
        conn.execute(text(
            "UPDATE presupuesto SET componente = 'Gastos de Supervisión' "
            "WHERE componente = 'Gestion de Supervisión'"))
        conn.execute(text(
            "UPDATE gasto SET componente = 'Gastos de Supervisión' "
            "WHERE componente = 'Gestion de Supervisión'"))
        conn.commit()

        # Migracion: devengado en gastos. Los registros existentes se consideran
        # ya devengados para no perder el contenido del informe actual.
        gcols = [r[1] for r in conn.execute(text("PRAGMA table_info(gasto)"))]
        if "devengado" not in gcols:
            conn.execute(text(
                "ALTER TABLE gasto ADD COLUMN devengado BOOLEAN DEFAULT 0"))
            conn.execute(text("UPDATE gasto SET devengado = 1"))
            conn.commit()
        if "nota_pago" not in gcols:
            conn.execute(text(
                "ALTER TABLE gasto ADD COLUMN nota_pago VARCHAR(100) DEFAULT ''"))
            conn.commit()
        if "fecha_devengado" not in gcols:
            conn.execute(text(
                "ALTER TABLE gasto ADD COLUMN fecha_devengado DATE"))
            conn.commit()

        # Migracion: devengado por trabajador. El estado de devengado de la
        # planilla lo marca el gasto PLLA del panel (ver mas abajo).
        tcols = [r[1] for r in conn.execute(text("PRAGMA table_info(trabajador)"))]
        if "devengado" not in tcols:
            conn.execute(text(
                "ALTER TABLE trabajador ADD COLUMN devengado BOOLEAN DEFAULT 0"))
            conn.commit()
        # Campo "Sueldo mensual" se reincorpora para la planilla de pagos del
        # personal tecnico/administrativo (D.L. 728).
        if "sueldo_mensual" not in tcols:
            conn.execute(text(
                "ALTER TABLE trabajador ADD COLUMN sueldo_mensual REAL DEFAULT 0.0"))
            conn.commit()
            tcols = [r[1] for r in conn.execute(text("PRAGMA table_info(trabajador)"))]
        if "aporte" not in tcols:
            conn.execute(text(
                "ALTER TABLE trabajador ADD COLUMN aporte VARCHAR(10) DEFAULT 'AFP'"))
            conn.execute(text("UPDATE trabajador SET aporte = 'AFP' WHERE aporte IS NULL"))
            conn.commit()
        # El estado de devengado de la planilla lo marca el gasto PLLA del panel:
        # se limpian los flags heredados del flujo anterior (casilla DEVENGADO).
        if "devengado" in tcols:
            conn.execute(text("UPDATE trabajador SET devengado = 0"))
            conn.commit()
        conn.execute(text(
            "UPDATE proyecto SET almacenero = asistente "
            "WHERE (almacenero IS NULL OR almacenero = '') AND asistente IS NOT NULL"))
        conn.execute(text(
            "UPDATE proyecto SET responsable_almacen = asistente "
            "WHERE (responsable_almacen IS NULL OR responsable_almacen = '') "
            "AND asistente IS NOT NULL"))
        conn.execute(text(
            "UPDATE proyecto SET administrador_obra = asistente "
            "WHERE (administrador_obra IS NULL OR administrador_obra = '') "
            "AND asistente IS NOT NULL"))
        conn.commit()

        # Migracion: cada gasto antiguo (con detalle en la misma fila) pasa a
        # tener un GastoDetalle para no perder la informacion registrada.
        gcols = [r[1] for r in conn.execute(text("PRAGMA table_info(gasto)"))]
        if "detalle" in gcols:
            filas = conn.execute(text(
                "SELECT id, detalle, und, cantidad, precio_unitario FROM gasto "
                "WHERE detalle IS NOT NULL AND detalle != ''")).fetchall()
            for gid, detalle, und, cantidad, pu in filas:
                ex = conn.execute(text(
                    "SELECT COUNT(*) FROM gasto_detalle WHERE gasto_id = :i"),
                    {"i": gid}).scalar()
                if ex == 0:
                    conn.execute(text(
                        "INSERT INTO gasto_detalle "
                        "(gasto_id, detalle, und, cantidad, precio_unitario, orden) "
                        "VALUES (:i, :d, :u, :c, :p, 1)"),
                        {"i": gid, "d": detalle or "", "u": und or "UND",
                         "c": cantidad or 1, "p": pu or 0})
                conn.commit()

        # Tabla de usuarios del aplicativo + usuario administrador inicial.
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS usuario ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "usuario VARCHAR(80) NOT NULL UNIQUE,"
            "clave VARCHAR(255) NOT NULL,"
            "nombres VARCHAR(200) DEFAULT '',"
            "rol VARCHAR(30) DEFAULT 'Usuario',"
            "activo BOOLEAN DEFAULT 1)"))
        conn.commit()
        count = conn.execute(text(
            "SELECT COUNT(*) FROM usuario")).scalar()
        if count == 0:
            conn.execute(text(
                "INSERT INTO usuario (usuario, clave, nombres, rol, activo, "
                "debe_cambiar_clave) "
                "VALUES ('admin', :clave, 'Administrador', 'Administrador', 1, 1)"),
                {"clave": seguridad.hash_clave("admin")})
            conn.commit()

        # Permisos por usuario (claves de secciones autorizadas, formato JSON).
        ucols = [r[1] for r in conn.execute(text("PRAGMA table_info(usuario)"))]
        if "permisos" not in ucols:
            conn.execute(text(
                "ALTER TABLE usuario ADD COLUMN permisos VARCHAR(500) DEFAULT '[]'"))
            conn.commit()

        # Tabla de tareo o planilla (personal obrero y tecnico).
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS trabajador ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "tipo VARCHAR(10) DEFAULT 'OBRERO',"
            "nombre VARCHAR(300) DEFAULT '',"
            "dni VARCHAR(8) DEFAULT '',"
            "fecha_nacimiento DATE,"
            "cargo VARCHAR(200) DEFAULT '',"
            "sexo VARCHAR(1) DEFAULT 'M',"
            "fecha_inicio DATE,"
            "dias VARCHAR(100) DEFAULT '',"
            "mes INTEGER DEFAULT 6,"
            "anio INTEGER DEFAULT 2026)"))
        conn.commit()
        tcols = [r[1] for r in conn.execute(text("PRAGMA table_info(trabajador)"))]
        if "dias" not in tcols:
            conn.execute(text(
                "ALTER TABLE trabajador ADD COLUMN dias VARCHAR(100) DEFAULT ''"))
            conn.commit()
        # Migracion: dias trabajados numericos -> dias CSV. Se asume que el
        # registro fue de un mes en curso y los dias se marcan por secuencia.
        if "dias_trabajados" in tcols and "dias" in tcols:
            filas = conn.execute(text(
                "SELECT id, dias_trabajados FROM trabajador "
                "WHERE dias_trabajados > 0 AND (dias IS NULL OR dias = '')")).fetchall()
            for tid, n in filas:
                if n and n > 0:
                    conn.execute(text(
                        "UPDATE trabajador SET dias = :dias WHERE id = :id"),
                        {"dias": ",".join(str(d) for d in range(1, int(n) + 1)),
                         "id": tid})
            conn.commit()

        # Numero de pecosa o guia de remision en los movimientos de almacen.
        acols = [r[1] for r in conn.execute(text("PRAGMA table_info(almacen_movimiento)"))]
        if "pecosa_guia" not in acols:
            conn.execute(text(
                "ALTER TABLE almacen_movimiento ADD COLUMN pecosa_guia VARCHAR(50) DEFAULT ''"))
            conn.commit()
        if "numero_siaf" not in acols:
            conn.execute(text(
                "ALTER TABLE almacen_movimiento ADD COLUMN numero_siaf VARCHAR(50) DEFAULT ''"))
            conn.commit()

        # Configuracion presupuestal: filas PERSONAL para Gastos Generales y
        # Gastos de Supervisión (se agregan si aun no existen).
        pcols = [r[1] for r in conn.execute(text("PRAGMA table_info(presupuesto)"))]
        if pcols:
            personal = conn.execute(text(
                "SELECT clasificador_personal FROM proyecto LIMIT 1")).scalar()
            cod_personal = personal or "2.6.2.3.99.3"
            for comp in ["Gastos Generales", "Gastos de Supervisión"]:
                ex = conn.execute(text(
                    "SELECT COUNT(*) FROM presupuesto "
                    "WHERE componente = :c AND detalle = 'PERSONAL'"),
                    {"c": comp}).scalar()
                if ex == 0:
                    conn.execute(text(
                        "INSERT INTO presupuesto "
                        "(componente, clasificador, detalle, et, ejec2023, "
                        "ejec2024, ejec2025, pim2026) "
                        "VALUES (:c, :cl, 'PERSONAL', 0, 0, 0, 0, 0)"),
                        {"c": comp, "cl": cod_personal})
            conn.commit()


def migrar_suscripcion():
    """Crea las tablas de suscripción y la cuenta inicial del Super Usuario."""
    with db.engine.connect() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS suscripcion ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "plan VARCHAR(20) DEFAULT 'Mensual',"
            "fecha_inicio DATE,"
            "fecha_fin DATE,"
            "activa BOOLEAN DEFAULT 1)"))
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS suscripcion_historial ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "plan VARCHAR(20) DEFAULT '',"
            "fecha_inicio DATE,"
            "fecha_fin DATE,"
            "usuario VARCHAR(120) DEFAULT '',"
            "nota VARCHAR(500) DEFAULT '',"
            "accion VARCHAR(30) DEFAULT 'Renovación',"
            "fecha_registro DATETIME)"))
        conn.commit()
        # Suscripción inicial activa (1 mes) para que el aplicativo siga
        # funcionando desde el primer arranque.
        n = conn.execute(text("SELECT COUNT(*) FROM suscripcion")).scalar()
        if n == 0:
            hoy = date.today()
            conn.execute(text(
                "INSERT INTO suscripcion (plan, fecha_inicio, fecha_fin, activa) "
                "VALUES ('Mensual', :i, :f, 1)"),
                {"i": hoy, "f": sumar_meses(hoy, 1)})
            conn.commit()
        # Cuenta inicial del Super Usuario (controla la suscripción).
        scount = conn.execute(text(
            "SELECT COUNT(*) FROM usuario WHERE rol = 'Super Usuario'")).scalar()
        existe_nombre = conn.execute(text(
            "SELECT COUNT(*) FROM usuario WHERE usuario = 'super'")).scalar()
        if scount == 0 and existe_nombre == 0:
            # El texto claro de la clave inicial NO está en el código: solo su
            # hash Argon2id con pepper privado de 512 caracteres, entregado en
            # instance/super_hash.txt. Si no existe ese archivo (instalación
            # nueva sin secretos privados), se mantiene el respaldo de clave
            # aleatoria con SUPER_CLAVE.
            hash_inicial = seguridad.hash_super_privado()
            aviso_clave = None
            if hash_inicial:
                clave_hash = hash_inicial
            else:
                aviso_clave = (os.environ.get("SUPER_CLAVE") or "").strip() or \
                    secrets.token_urlsafe(18)
                clave_hash = seguridad.hash_clave(aviso_clave)
            conn.execute(text(
                "INSERT INTO usuario (usuario, clave, nombres, rol, activo, "
                "permisos, debe_cambiar_clave) "
                "VALUES ('super', :clave, 'Super Usuario', 'Super Usuario', 1, "
                ":permisos, 0)"),
                {"clave": clave_hash,
                 "permisos": json.dumps([c for c, _ in PERMISOS_SECCIONES])})
            conn.commit()
            if aviso_clave:
                ruta_clave = os.path.join(
                    os.path.dirname(os.path.abspath(__file__)), "instance",
                    "super_clave_inicial.txt")
                try:
                    os.makedirs(os.path.dirname(ruta_clave), exist_ok=True)
                    with open(ruta_clave, "w", encoding="utf-8") as fh:
                        fh.write("Usuario: super\nClave inicial: %s\n\n"
                                 "Cámbiela desde el aplicativo.\n" % aviso_clave)
                    os.chmod(ruta_clave, 0o600)
                except Exception:
                    pass
                logging.getLogger("app").warning(
                    "Cuenta 'super' creada con clave aleatoria. "
                    "Consúltela en %s.", ruta_clave)
        # Licencia propia por Administrador: si susc_activa es NULL el
        # Administrador hereda la licencia global; False = sin licencia.
        ucols = [r[1] for r in conn.execute(text("PRAGMA table_info(usuario)"))]
        if "susc_activa" not in ucols:
            conn.execute(text("ALTER TABLE usuario ADD COLUMN susc_plan VARCHAR(20)"))
            conn.execute(text("ALTER TABLE usuario ADD COLUMN susc_inicio DATE"))
            conn.execute(text("ALTER TABLE usuario ADD COLUMN susc_fin DATE"))
            conn.execute(text("ALTER TABLE usuario ADD COLUMN susc_activa BOOLEAN"))
            conn.commit()
        if "uuid_equipo" not in ucols:
            conn.execute(text("ALTER TABLE usuario ADD COLUMN uuid_equipo VARCHAR(40) DEFAULT ''"))
            conn.commit()
        # Tabla de códigos de licencia emitidos (Super Usuario -> cliente).
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS licencias_emitidas ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "serie VARCHAR(50) UNIQUE NOT NULL,"
            "plan VARCHAR(20) DEFAULT 'Mensual',"
            "usuario VARCHAR(80) DEFAULT '',"
            "emitida DATE,"
            "usada BOOLEAN DEFAULT 0,"
            "usada_por VARCHAR(80) DEFAULT '',"
            "maquina VARCHAR(80) DEFAULT '',"
            "fecha_uso DATETIME)"))
        conn.commit()
        # Columna de equipo (huella) en licencias_usadas (códigos utilizados).
        lcols = [r[1] for r in conn.execute(
            text("PRAGMA table_info(licencias_usadas)"))]
        if "maquina" not in lcols:
            conn.execute(text(
                "ALTER TABLE licencias_usadas ADD COLUMN maquina VARCHAR(80)"))
            conn.commit()
        # Licencias atadas al UUID del computador: columna nueva en ambas
        # tablas. Idempotente, igual que el resto de migraciones.
        for tabla in ("licencias_emitidas", "licencias_usadas"):
            cols = [r[1] for r in conn.execute(
                text(f"PRAGMA table_info({tabla})"))]
            if cols and "uuid_equipo" not in cols:
                conn.execute(text(
                    f'ALTER TABLE {tabla} ADD COLUMN uuid_equipo '
                    'VARCHAR(40) DEFAULT ""'))
                conn.commit()


def _migrar_a_multidb():
    """Convierte una base única antigua al nuevo esquema (una sola vez).

    Si la base maestra todavía contiene datos de negocio (proyecto), los
    traslada a la base del primer Administrador y mueve allí los operadores,
    dejando la maestra solo con cuentas y suscripción. Es idempotente: al no
    quedar datos de negocio en la maestra no vuelve a ejecutarse.
    """
    origen = master_path()
    if not os.path.exists(origen):
        return
    src = sqlite3.connect(origen)
    try:
        try:
            n = src.execute("SELECT COUNT(*) FROM proyecto").fetchone()[0]
        except sqlite3.OperationalError:
            return
        if not n:
            return
        fila = src.execute(
            "SELECT id FROM usuario WHERE rol = 'Administrador' "
            "ORDER BY id LIMIT 1").fetchone()
        if not fila:
            return
        admin_id = fila[0]
        destino = tenant_path(admin_id)
        ensure_tenant(admin_id)
        existentes = {r[0] for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        src.execute("ATTACH DATABASE ? AS tenant", (destino,))
        for tabla in tablas_negocio():
            if tabla not in existentes:
                continue
            # Si el tenant ya tiene datos (migración previa), no duplicar.
            if src.execute(
                    f"SELECT COUNT(*) FROM tenant.{tabla}").fetchone()[0]:
                continue
            cols = ", ".join(c.name for c in db.metadata.tables[tabla].columns)
            src.execute(
                f"INSERT INTO tenant.{tabla} ({cols}) SELECT {cols} "
                f"FROM main.{tabla}")
        ucols = ", ".join(c.name for c in db.metadata.tables["usuario"].columns)
        src.execute(
            f"INSERT INTO tenant.usuario ({ucols}) SELECT {ucols} "
            f"FROM main.usuario WHERE rol = 'Usuario' "
            f"AND usuario NOT IN (SELECT usuario FROM tenant.usuario)")
        src.execute("DELETE FROM main.usuario WHERE rol = 'Usuario'")
        for tabla in tablas_negocio():
            src.execute(f"DROP TABLE IF EXISTS main.{tabla}")
        src.commit()
    finally:
        src.close()


def _asegurar_tenants():
    """Crea las bases (vacías) de todos los Administradores que falten."""
    for adm in _bd.master_session.query(Usuario).filter(
            Usuario.rol == "Administrador").all():
        ensure_tenant(adm.id)


def _seed_inicial():
    """Semilla de datos de ejemplo (deshabilitada para instaladores).

    La función original creaba datos de demostración (Proyecto, Presupuesto,
    Gastos, Almacén) para el primer Administrador.  Se desactiva para que
    las instalaciones nuevas arranquen con la BD vacía y solo el Super
    Usuario; el usuario crea sus datos desde la interfaz.
    """
    return


def create_app():
    base = os.path.abspath(os.path.dirname(__file__))
    instance = os.path.join(base, "instance")
    os.makedirs(instance, exist_ok=True)

    app = Flask(__name__)
    # CN-003: la SECRET_KEY no puede ser una constante conocida del repo. Se usa
    # la variable de entorno si existe; si no, un secreto aleatorio persistido
    # por instalación (instance/secreto_clave.key), nunca una clave publica.
    secret_env = os.environ.get("SECRET_KEY")
    if secret_env:
        app.config["SECRET_KEY"] = secret_env
    else:
        try:
            app.config["SECRET_KEY"] = _secreto_instancia().hex()
        except Exception:
            logging.getLogger("app").warning(
                "SECRET_KEY aleatoria efimera (no se pudo persistir el secreto).",
                exc_info=True)
            app.config["SECRET_KEY"] = secrets.token_hex(32)
    # CN-009: tope global de tamaño de petición (50 MB, para importaciones de BD).
    app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024
    # Ruta de la base de datos (INFORME_DB permite usar otra DB, p.ej. en pruebas).
    app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get(
        "INFORME_DB") or "sqlite:///" + os.path.join(instance, "informe.db")
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    # Mitigacion CSRF a nivel de cookie: las peticiones cross-site no incluyen la cookie.
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    # Flask 3.1 usa por defecto SEND_FILE_MAX_AGE_DEFAULT=None, lo que sirve los
    # estaticos con "Cache-Control: no-cache" y fuerza re-descarga en cada pagina.
    # Cache de 30 dias: css/js usan versionado (?v=N) y el logo tambien, asi que
    # el navegador solo vuelve a bajar lo que realmente cambia.
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 2592000
    # Recargar las plantillas automaticamente al editarlas, sin reiniciar el
    # servidor. En esta app de escritorio el costo de comprobar el mtime es
    # despreciable y evita servir HTML en cache despues de un cambio.
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.jinja_env.auto_reload = True
    app.jinja_env.finalize = lambda v: "" if v is None else v

    # Version del aplicativo (para el check de actualizaciones).
    app.config["INFORME_VERSION"] = os.environ.get(
        "INFORME_VERSION") or _app_version.__version__
    # Repositorio GitHub para el chequeo de actualizaciones.
    app.config["INFORME_REPO"] = "jacj01/informe-mensual-obra"
    # Token GitHub (PAT con permisos minimos de lectura de releases).
    # Se usa solo como fallback si gh CLI no esta autenticado.
    # Se puede overridear con la variable de entorno INFORME_GH_TOKEN.
    app.config["INFORME_GH_TOKEN"] = os.environ.get("INFORME_GH_TOKEN", "")

    @app.context_processor
    def _csrf_contexto():
        """Genera y expone el token CSRF por sesión (defensa en profundidad)."""
        token = session.get("_csrf")
        if not token:
            token = secrets.token_hex(16)
            session["_csrf"] = token
        return {"csrf_token": token,
                "version_actual": app.config.get("INFORME_VERSION", "1.0.0"),
                "es_admin_actual": es_admin_actual,
                "es_super_usuario": es_super_usuario}

    @app.after_request
    def cabeceras_seguridad(resp):
        """Headers de seguridad en todas las respuestas."""
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        # Aplicación privada (requiere sesión): no exponer ninguna ruta a los
        # buscadores. Cabecera fiable incluso para respuestas no HTML.
        resp.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
        resp.headers.setdefault("Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "img-src 'self' data:; "
            "font-src 'self' data: https://fonts.gstatic.com; connect-src 'self'")
        # Revalidacion de paginas HTML: garantiza que el navegador vuelva a
        # descargar la plantilla actualizada (con las referencias ?v= vigentes)
        # y no sirva una version en cache. Los estaticos mantienen su cache
        # larga gracias al versionado (?v=N).
        if resp.mimetype == "text/html":
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"
        return resp

    _GZIP_TIPOS = {"text/html", "text/css", "text/plain", "application/javascript",
                   "text/javascript", "application/json", "application/xml",
                   "application/x-javascript", "image/svg+xml"}

    @app.after_request
    def _comprimir_respuesta(resp):
        """Comprime con gzip las respuestas de texto cuando el navegador lo
        acepta, para reducir los bytes transferidos en cada navegación.
        Los binarios (png, woff2...) no se tocan."""
        if resp.status_code in (204, 304):
            return resp
        if resp.mimetype not in _GZIP_TIPOS:
            return resp
        if "gzip" not in request.headers.get("Accept-Encoding", ""):
            return resp
        try:
            if request.path.startswith("/static/"):
                base = os.path.realpath(app.static_folder)
                ruta = os.path.realpath(
                    os.path.join(base, request.path[len("/static/"):].lstrip("/")))
                if not ruta.startswith(base) or not os.path.isfile(ruta):
                    return resp
                with open(ruta, "rb") as fh:
                    data = fh.read()
            else:
                data = resp.get_data()
        except Exception:
            return resp
        if not data or len(data) < 600:
            return resp
        try:
            comp = gzip.compress(data, 6)
        except Exception:
            return resp
        if len(comp) >= len(data):
            return resp
        resp.set_data(comp)
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
        resp.headers["Content-Length"] = str(len(comp))
        return resp

    @app.before_request
    def validar_origen():
        """Defensa adicional contra CSRF: rechaza POST de origen externo
        cuando el navegador envía Origin/Referer que no coincide con el host."""
        if request.method == "POST":
            host = request.host
            origen = request.headers.get("Origin") or request.headers.get("Referer")
            if origen:
                from urllib.parse import urlsplit
                try:
                    ohost = urlsplit(origen).netloc
                except ValueError:
                    ohost = ""
                if ohost and ohost != host:
                    return ("Origen no autorizado.", 403)

    @app.before_request
    def validar_csrf():
        """Valida el token CSRF por sesión en toda petición POST."""
        if request.method != "POST":
            return
        token = session.get("_csrf")
        if not token:
            return ("Token CSRF no generado. Recargue la página.", 403)
        enviado = request.form.get("_csrf", "") or \
            request.headers.get("X-CSRF-Token", "")
        if not enviado or not secrets.compare_digest(enviado, token):
            return ("Token CSRF no válido. Recargue la página e intente de nuevo.", 403)

    db.init_app(app)
    with app.app_context():
        init_databases()
        # La maestra solo guarda cuentas y suscripción; las tablas de negocio
        # viven en la base de cada Administrador (se crean vía ensure_tenant).
        db.metadata.create_all(bind=db.engine, tables=tablas_maestras())
        migrar_schema()
        migrar_suscripcion()
        _migrar_a_multidb()
        _asegurar_tenants()
        _seed_inicial()
        bind_session(_bd.master_engine)
        # El respaldo diario corre en un hilo de fondo: si las bases son grandes
        # o el disco es lento (p.ej. carpetas sincronizadas), copiarlas en el
        # arranque retrasa la primera carga. El servidor queda listo de inmediato.
        threading.Thread(target=_respaldo_diario_automatico,
                         daemon=True, name="respaldo-diario").start()

    @app.before_request
    def _enlazar_base_por_peticion():
        """Apunta la sesión ORM a la base del administrador de la sesión
        (o a la base maestra cuando no hay base asignada).

        Los archivos estáticos no necesitan base de datos: se saltean para que
        Flask no acceda a la cookie de sesión (evita Vary: Cookie y permite que
        el navegador los cachee por 30 días)."""
        if request.endpoint == "static":
            return None
        tid = session.get("tenant")
        bind_session(tenant_engine(tid) if tid else _bd.master_engine)

    @app.teardown_request
    def _rollback_al_fallar(exc=None):
        """CN-013: revierte transacciones rotas para no dejar sesiones sucias."""
        if exc is not None:
            try:
                db.session.rollback()
            except Exception:
                pass

    @app.before_request
    def _exigir_cambio_clave():
        """CN-002: bloquea la navegacion hasta cambiar una contrasena por defecto."""
        if not session.get("debe_cambiar_clave"):
            return None
        if request.endpoint in ("forzar_clave", "logout", "static", "robots"):
            return None
        if request.method == "POST":
            return ("Debe cambiar su contraseña antes de continuar.", 403)
        return redirect(url_for("forzar_clave"))

    registrar_rutas(app)
    return app


def parse_fecha(val):
    if not val:
        return None
    try:
        return datetime.strptime(val, "%Y-%m-%d").date()
    except ValueError:
        return None


def monto_form(val, por_defecto=None):
    """Convierte un monto de formulario a float tolerando separadores de miles.

    Acepta "1,122,926.52", "1122926.52", "1122926.52 " y "" (0.0). Devuelve
    `por_defecto` (None) cuando el valor no es numerico, de modo que un dato mal
    formado no sobrescriba con 0 un monto ya guardado.
    """
    if val is None:
        return por_defecto
    txt = str(val).strip().replace(",", "").replace(" ", "")
    if txt == "":
        return 0.0 if por_defecto is None else por_defecto
    try:
        return float(txt)
    except ValueError:
        return por_defecto


def fecha_defecto(p):
    """Fecha por defecto segun el mes/anio configurado en Datos del Proyecto."""
    try:
        return date(p.anio, p.mes_actual, 1)
    except (TypeError, ValueError):
        return date.today()


def default_n_acta(anio):
    """Numero correlativo sugerido para el Acta de Entrega (AE-001-AAAA)."""
    try:
        anio_i = int(anio)
    except (TypeError, ValueError):
        anio_i = date.today().year
    return f"AE-001-{anio_i}"


def param_int(name, default, lo=None, hi=None):
    """Lee un parametro de la query string como entero con fallback seguro."""
    raw = request.args.get(name)
    if raw in (None, ""):
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    if lo is not None and val < lo:
        return default
    if hi is not None and val > hi:
        return default
    return val


def usuario_actual():
    """Devuelve el Usuario de la sesión activa o None.

    La cuenta de un Administrador vive en la base maestra, mientras que la de
    un operador vive en la base de su Administrador (la que está enlazada en
    esta petición).
    """
    uid = session.get("usuario_id")
    if not uid:
        return None
    if session.get("usuario_rol") == "Administrador":
        return _bd.master_session.get(Usuario, uid)
    return db.session.get(Usuario, uid)


def _dueno_suscripcion(u):
    """Cuenta cuya licencia rige al usuario actual.

    Un operador (rol Usuario) hereda la licencia de su Administrador; el
    Administrador y la cuenta principal usan la suya.
    """
    if u is None or getattr(u, "rol", None) != "Usuario":
        return u
    tid = session.get("tenant")
    if tid:
        return _bd.master_session.get(Usuario, tid)
    return u


def _buscar_operador(admin_id, nombre):
    """Busca un operador (rol Usuario) en la base del Administrador indicado."""
    ensure_tenant(admin_id)
    S = tenant_session(admin_id)
    try:
        return S.query(Usuario).filter(Usuario.usuario == nombre).first()
    finally:
        S.close()


def _es_cuenta_propia(u):
    """True si u es la cuenta con la que el usuario ingresó.

    Compara id y rol porque las bases de los administradores y la maestra
    pueden coincidir en números de id (cada base tiene su propio contador).
    """
    return bool(u and u.id == session.get("usuario_id")
                and u.rol == session.get("usuario_rol"))


def _resolver_usuario(uid):
    """Devuelve (usuario, sesion) del registro con id 'uid' resolviendo la
    base correcta.

    La maestra aloja las cuentas de Administrador y Super Usuario; la base de
    cada Administrador aloja a sus operadores (rol Usuario).

    - El Super Usuario opera siempre sobre la maestra.
    - Un Administrador opera sobre su propia cuenta (que vive en la maestra)
      o sobre sus operadores (que viven en su base, enlazada en esta petición).
      Se verifica primero la maestra: si el registro es la cuenta propia del
      actor se opera sobre ella; en caso contrario se busca el operador en la
      base del Administrador."""
    actor = usuario_actual()
    if actor and actor.rol == ROL_SUPER:
        return _bd.master_session.get(Usuario, uid), _bd.master_session
    propia = _bd.master_session.get(Usuario, uid)
    if propia is not None and _es_cuenta_propia(propia):
        return propia, _bd.master_session
    op = db.session.get(Usuario, uid)
    return (op, db.session) if op is not None else (None, db.session)


# ----------------------------------------------------------------------------
# Envio de reportes de errores (Bugs) por correo
# ----------------------------------------------------------------------------
# Los datos SMTP se leen de informe_web/config_correo.py (privado, en
# .gitignore). Se permiten sobrescrituras por variables de entorno.
def _config_correo():
    conf = {}
    try:
        import config_correo as _cc
        conf = {
            "host": getattr(_cc, "SMTP_HOST", "smtp.gmail.com"),
            "port": int(getattr(_cc, "SMTP_PORT", 587) or 587),
            "usuario": (getattr(_cc, "SMTP_USUARIO", "") or "").strip(),
            "clave": (getattr(_cc, "SMTP_CLAVE", "") or "").strip(),
            "destino": (getattr(_cc, "CORREO_DESTINO", "ingcpa.sac@gmail.com")
                        or "ingcpa.sac@gmail.com").strip(),
        }
    except Exception:
        conf = {"host": "smtp.gmail.com", "port": 587,
                "usuario": "", "clave": "", "destino": "ingcpa.sac@gmail.com"}
    conf["host"] = os.environ.get("INFORME_SMTP_HOST", conf["host"])
    conf["port"] = int(os.environ.get("INFORME_SMTP_PORT", conf["port"]))
    conf["usuario"] = os.environ.get("INFORME_SMTP_USUARIO", conf["usuario"])
    conf["clave"] = os.environ.get("INFORME_SMTP_CLAVE", conf["clave"])
    conf["destino"] = os.environ.get("INFORME_CORREO_DESTINO", conf["destino"])
    return conf


def _enviar_reporte_bug(datos, imagenes):
    """Envía por SMTP el reporte de errores con sus capturas (hasta 5).

    'datos' es un dict con los campos del reporte; 'imagenes' una lista de
    (nombre, contenido_bytes, mimetype). Devuelve (ok, mensaje). Levanta la
    excepción si no hay SMTP configurado."""
    conf = _config_correo()
    if not conf["usuario"] or not conf["clave"]:
        raise RuntimeError(
            "Falta configurar SMTP. Complete sus credenciales en "
            "informe_web/config_correo.py y reinicie el servidor.")
    destino = conf["destino"] or conf["usuario"]
    remitente = conf["usuario"]

    asunto = "[Informe Mensual] Informe de error: %s" % (
        datos.get("asunto") or "Sin asunto")

    cuerpo = []
    cuerpo.append("Se ha reportado un error en el aplicativo Informe Mensual "
                  "de Obra.\n")
    cuerpo.append("NOMBRE COMPLETO: %s" % (datos.get("nombre") or "-"))
    cuerpo.append("CORREO ELECTRÓNICO: %s" % (datos.get("correo") or "-"))
    cuerpo.append("USUARIO: %s" % (datos.get("usuario") or "-"))
    cuerpo.append("ENTIDAD EJECUTORA: %s" % (datos.get("entidad") or "-"))
    cuerpo.append("META: %s" % (datos.get("meta") or "-"))
    cuerpo.append("ASUNTO: %s" % (datos.get("asunto") or "-"))
    cuerpo.append("DETALLE DEL ERROR:")
    cuerpo.append(datos.get("detalle") or "-")
    cuerpo.append("")
    cuerpo.append("Adjuntos: %d imagen(es)" % len(imagenes))

    msg = EmailMessage()
    msg["Subject"] = asunto
    msg["From"] = formataddr(("Informe Mensual de Obra", remitente))
    msg["To"] = destino
    msg.set_content("\n".join(cuerpo))

    for i, (nombre, contenido, mimetype) in enumerate(imagenes, start=1):
        tipo = (mimetype or "image/png").split("/", 1)[0]
        sub = None
        if len(imagenes) == 1:
            sub = "captura.png"
        else:
            ext = "png"
            if mimetype and "/" in mimetype:
                ext = mimetype.split("/", 1)[1].split(";")[0]
            sub = "captura_%d.%s" % (i, ext or "png")
        msg.add_attachment(contenido, maintype=tipo,
                           subtype=mimetype.split("/", 1)[1].split(";")[0]
                           if mimetype and "/" in mimetype else "png",
                           filename=sub)

    with smtplib.SMTP(conf["host"], conf["port"], timeout=30) as servidor:
        servidor.ehlo()
        if conf["port"] == 587:
            servidor.starttls()
            servidor.ehlo()
        servidor.login(conf["usuario"], conf["clave"])
        servidor.send_message(msg)
    return True, "Informe enviado correctamente a %s" % destino


PERMISOS_SECCIONES = [
    ("cabecera", "Cabecera del Proyecto"),
    ("ordenes", "Ingreso de O/C o O/S"),
    ("gastos", "Manifiesto de Gastos"),
    ("formatos", "Formatos Financiero"),
    ("almacen", "Almacén de Obra"),
    ("caja_chica", "Caja Chica (Rendiciones de Fondos)"),
    ("tareo", "Tareo y Planilla"),
    ("liquidacion", "Liquidación Financiera de Obra"),
    ("informe_final", "Informe Financiero Final de Obra"),
    ("configuracion", "Configuración Presupuestal"),
    ("respaldo", "Respaldo de Datos"),
]

# Rol de máxima prioridad: controla la suscripción y puede modificar todo,
# incluidos los administradores, sin las restricciones habituales.
ROL_SUPER = "Super Usuario"
ROLES_TOTALES = ("Administrador", ROL_SUPER)


def es_super_actual():
    """True si el usuario de la sesión activa es el Super Usuario."""
    u = usuario_actual()
    return bool(u and u.rol == ROL_SUPER)


def es_admin_actual():
    """True si el usuario activo puede administrar (Administrador o Super)."""
    u = usuario_actual()
    if not u:
        return False
    return u.rol in ROLES_TOTALES


def es_super_usuario():
    """True SOLO para el Super Usuario (rol exclusivo). Usado para operaciones
    de publicacion/release, que requieren el maximo de privilegios."""
    u = usuario_actual()
    if not u:
        return False
    return u.rol == ROL_SUPER


# ----------------------------------------------------------------------------
# Licencia de suscripción: archivo cifrado (SHA-256) que el Super Usuario
# genera y entrega al cliente. El cliente lo sube para renovar automáticamente.
# El contenido no es legible en un editor de texto y cualquier modificación
# invalida la integridad (HMAC-SHA256), por lo que la licencia no puede
# alterarse sin conocer la clave del emisor.
# ----------------------------------------------------------------------------
def _secreto_portable(nombre_archivo, variable_entorno):
    """Secreto para archivos cifrados que viajan entre equipos.

    Se toma de la variable de entorno (mismo valor en la central y en los
    clientes) o de un archivo persistido en ``instance/``. No existe valor por
    defecto conocido: si no se puede obtener, el aplicativo no arranca. Así una
    persona con el código fuente no puede emitir licencias válidas.
    """
    valor = (os.environ.get(variable_entorno) or "").strip()
    if valor:
        return valor
    ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "instance", nombre_archivo)
    try:
        os.makedirs(os.path.dirname(ruta), exist_ok=True)
        if not os.path.exists(ruta):
            with open(ruta, "x", encoding="utf-8") as fh:
                fh.write(secrets.token_hex(32))
        with open(ruta, "r", encoding="utf-8") as fh:
            valor = fh.read().strip()
        if len(valor) >= 32:
            try:
                os.chmod(ruta, 0o600)
            except Exception:
                pass
            return valor
    except FileExistsError:
        with open(ruta, "r", encoding="utf-8") as fh:
            valor = fh.read().strip()
        if valor:
            return valor
    except Exception:
        pass
    raise RuntimeError(
        "No se pudo obtener %s. Defina esa variable de entorno con el mismo "
        "valor en la central y en los clientes, o permita crear instance/%s."
        % (variable_entorno, nombre_archivo))


LICENCIA_SECRETO = _secreto_portable("licencia_secreto.key", "LICENCIA_SECRETO")
USUARIOS_SECRETO = _secreto_portable("usuarios_secreto.key", "USUARIOS_SECRETO")
LICENCIA_EMISOR = "Informe Mensual de Obra"
_MAGICO_LICENCIA = b"IML1:"


def _clave_licencia():
    """Clave de cifrado derivada de la semilla mediante SHA-256 (32 bytes)."""
    return hashlib.sha256(LICENCIA_SECRETO.encode("utf-8")).digest()


def _clave_usuarios():
    """Clave independiente para el respaldo portable de usuarios."""
    return hashlib.sha256(USUARIOS_SECRETO.encode("utf-8")).digest()


def _keystream(clave, nonce, largo):
    """Keystream pseudoaleatorio SHA-256 en modo CTR (bloques de 32 bytes)."""
    out = bytearray()
    contador = 0
    while len(out) < largo:
        out.extend(hashlib.sha256(
            clave + nonce + struct.pack(">I", contador)).digest())
        contador += 1
    return bytes(out[:largo])


def _cifrar_con_clave(contenido, clave):
    """Cifra bytes con XOR(keystream SHA-256) y sella con HMAC-SHA256."""
    nonce = secrets.token_bytes(16)
    ks = _keystream(clave, nonce, len(contenido))
    cifrado = bytes(a ^ b for a, b in zip(contenido, ks))
    tag = hmac.new(clave, nonce + cifrado, hashlib.sha256).digest()
    return _MAGICO_LICENCIA + base64.urlsafe_b64encode(nonce + cifrado + tag)


def _descifrar_con_clave(blob, clave):
    """Devuelve el dict firmado o None si el archivo está alterado/incompleto."""
    try:
        if not isinstance(blob, (bytes, bytearray)) or not blob.startswith(_MAGICO_LICENCIA):
            return None
        datos = base64.urlsafe_b64decode(blob[len(_MAGICO_LICENCIA):])
        nonce = datos[:16]
        tag = datos[-32:]
        cifrado = datos[16:-32]
        esperado = hmac.new(clave, nonce + cifrado, hashlib.sha256).digest()
        if not hmac.compare_digest(esperado, tag):
            return None
        ks = _keystream(clave, nonce, len(cifrado))
        plano = bytes(a ^ b for a, b in zip(cifrado, ks))
        d = json.loads(plano.decode("utf-8"))
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def cifrar_licencia(contenido):
    """Devuelve la licencia cifrada con la clave privada del emisor."""
    return _cifrar_con_clave(contenido, _clave_licencia())


def descifrar_licencia(blob):
    """Devuelve el dict de la licencia o None si el archivo es inválido,
    está alterado o no fue generado por el emisor (integridad HMAC)."""
    return _descifrar_con_clave(blob, _clave_licencia())


# ----------------------------------------------------------------------------
# Usuarios portables (respaldo cifrado de cuentas para gestión centralizada)
# ----------------------------------------------------------------------------
# Se usa el mismo esquema de cifrado que las licencias, pero con una clave
# independiente (USUARIOS_SECRETO), portable entre máquinas a diferencia de
# _cifrar_datos (XOR por hostname). La copia local vive en instance/, nunca en
# la raíz del repositorio, para que no pueda subirse a control de versiones.
_ARCHIVO_USUARIOS = "usuarios_cifrados.lic"


def _leer_bd_tenant_b64(admin_id):
    """Lee de forma segura una copia consistente de la BD del administrador en base64."""
    ruta = tenant_path(admin_id)
    if not ruta or not os.path.exists(ruta):
        return ""
    tmp_path = ruta + ".exp_tmp"
    try:
        src = sqlite3.connect(ruta)
        dst = sqlite3.connect(tmp_path)
        try:
            with dst:
                src.backup(dst)
        finally:
            dst.close()
            src.close()
        with open(tmp_path, "rb") as fh:
            raw = fh.read()
        return base64.b64encode(raw).decode("ascii")
    except Exception:
        logging.getLogger("respaldo").warning(
            "No se pudo exportar copia de BD del administrador %s", admin_id, exc_info=True)
        return ""
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def _guardar_respaldo_soporte(nombre_usuario, raw_db):
    """Guarda una copia independiente de la BD importada para soporte/recuperación."""
    if not raw_db or not raw_db.startswith(b"SQLite format 3\x00"):
        return None
    carpeta = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "instance", "respaldos_soporte")
    os.makedirs(carpeta, exist_ok=True)
    seguro = "".join(c if (c.isalnum() or c in "-_") else "_" for c in (nombre_usuario or "user"))
    dest = os.path.join(
        carpeta, f"admin_{seguro}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db")
    with open(dest, "wb") as fh:
        fh.write(raw_db)
    return dest


def _datos_usuarios(admins=None):
    """Devuelve la lista de dicts con los datos, credenciales, UUID, licencia
    y respaldo de BD de los Administradores, lista para cifrar."""
    ms = _bd.master_session
    lista = admins
    if lista is None:
        lista = (ms.query(Usuario)
                 .filter(Usuario.rol != ROL_SUPER)
                 .order_by(Usuario.usuario).all())
    uuid_actual = obtener_uuid_equipo()
    datos = []
    for a in lista:
        def _f(dt):
            return dt.strftime("%Y-%m-%d") if dt else None
        u_uuid = normalizar_uuid(getattr(a, "uuid_equipo", "") or "") or (getattr(a, "uuid_equipo", "") or "").strip()
        if not u_uuid and admins is not None:
            u_uuid = uuid_actual
        datos.append({
            "usuario": (a.usuario or "").strip(),
            "nombres": (a.nombres or "").strip(),
            "clave": a.clave or "",
            "debe_cambiar_clave": bool(getattr(a, "debe_cambiar_clave", False)),
            "permisos": a.permisos or json.dumps([c for c, _ in PERMISOS_SECCIONES]),
            "rol": a.rol,
            "activo": bool(a.activo),
            "uuid_equipo": u_uuid,
            "susc_plan": a.susc_plan or "",
            "susc_inicio": _f(a.susc_inicio),
            "susc_fin": _f(a.susc_fin),
            "susc_activa": a.susc_activa,
            "bd_b64": _leer_bd_tenant_b64(a.id),
        })
    return datos


def cifrar_usuarios(admins=None):
    """Cifra el listado de usuarios/administradores y devuelve bytes portables
    (prefijo 'IML1:'). Viajan por git/GitHub sin exponer nada legible."""
    payload = {
        "tipo": "usuarios",
        "version": 1,
        "generado": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "usuarios": _datos_usuarios(admins),
    }
    return _cifrar_con_clave(json.dumps(payload).encode("utf-8"),
                             _clave_usuarios())


def descifrar_usuarios(blob):
    """Descifra un archivo de usuarios portable y devuelve su dict, o None si
    es inválido, está alterado o no fue generado por el emisor."""
    try:
        d = _descifrar_con_clave(blob, _clave_usuarios())
        if not d:
            d = descifrar_licencia(blob)
        if not d or d.get("tipo") != "usuarios":
            return None
        datos = d.get("usuarios")
        if not isinstance(datos, list):
            return None
        return d
    except Exception:
        return None


def _aplicar_usuarios_importados(datos):
    """Aplica el archivo de usuarios (Administradores) importado a la base
    maestra: crea como Administradores nuevos los que aún no existen (conservando
    su contraseña, UUID y una BD independiente), y para los ya existentes
    actualiza su UUID si viene en el archivo y guarda un respaldo independiente
    en instance/respaldos_soporte/ sin alterar ninguna BD existente."""
    ms = _bd.master_session
    aplicados = 0
    actualizados = 0
    ya_existian = 0
    respaldos_bd = 0

    def _p(v):
        try:
            return date.fromisoformat(v) if v else None
        except (TypeError, ValueError):
            return None

    for item in datos:
        if not isinstance(item, dict):
            continue
        nombre = (item.get("usuario") or "").strip()
        if not nombre:
            continue
        u_uuid = normalizar_uuid(item.get("uuid_equipo") or "") or (item.get("uuid_equipo") or "").strip()
        raw_bd = b""
        if item.get("bd_b64"):
            try:
                raw_bd = base64.b64decode(item["bd_b64"].encode("ascii"))
            except Exception:
                raw_bd = b""
        if raw_bd and _guardar_respaldo_soporte(nombre, raw_bd):
            respaldos_bd += 1

        u = ms.query(Usuario).filter(
            Usuario.usuario == nombre).first()
        if u is not None:
            if u.rol != ROL_SUPER:
                cambio = False
                if u_uuid and (getattr(u, "uuid_equipo", "") or "") != u_uuid:
                    u.uuid_equipo = u_uuid
                    cambio = True
                if cambio:
                    actualizados += 1
                else:
                    ya_existian += 1
            continue
        clave_imp = (item.get("clave") or "").strip()
        rol_imp = item.get("rol") if item.get("rol") in ("Administrador", "Usuario") else "Administrador"
        nu = Usuario(
            usuario=nombre,
            clave=clave_imp if clave_imp else seguridad.hash_clave("admin"),
            debe_cambiar_clave=bool(item.get("debe_cambiar_clave", False)) if clave_imp else True,
            nombres=(item.get("nombres") or "").strip(),
            rol=rol_imp,
            activo=bool(item.get("activo", True)),
            permisos=item.get("permisos") or json.dumps([c for c, _ in PERMISOS_SECCIONES]),
            uuid_equipo=u_uuid,
            susc_plan=(item.get("susc_plan") or "").strip() or None,
            susc_inicio=_p(item.get("susc_inicio")),
            susc_fin=_p(item.get("susc_fin")),
            susc_activa=item.get("susc_activa"),
        )
        ms.add(nu)
        ms.flush()
        # Movimiento en el historial (misma transacción que el alta).
        ms.add(SuscripcionHistorial(
            plan=nu.susc_plan or "",
            fecha_inicio=nu.susc_inicio,
            fecha_fin=nu.susc_fin,
            usuario=nombre,
            nota=("Administrador importado (con credenciales"
                  + (f", UUID {u_uuid}" if u_uuid else "")
                  + (", BD independiente" if raw_bd else "") + ")."),
            accion="Importación"))
        # Base de proyecto independiente para este usuario.
        try:
            dest_tenant = tenant_path(nu.id)
            if raw_bd and raw_bd.startswith(b"SQLite format 3\x00"):
                os.makedirs(os.path.dirname(dest_tenant), exist_ok=True)
                with open(dest_tenant, "wb") as fh:
                    fh.write(raw_bd)
            ensure_tenant(nu.id)
        except Exception:
            logging.getLogger("respaldo").warning(
                "No se pudo crear la base del administrador importado '%s'",
                nombre, exc_info=True)
        aplicados += 1
    ms.commit()
    return {"aplicados": aplicados, "actualizados": actualizados,
            "ya_existian": ya_existian, "respaldos_bd": respaldos_bd}


def _ruta_archivo_usuarios():
    """Ruta absoluta del archivo cifrado de usuarios, dentro de instance/."""
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "instance",
        _ARCHIVO_USUARIOS)


def _licencia_valida(d):
    """True si el dict descifrado tiene datos de plan/meses correctos."""
    if not isinstance(d, dict):
        return False
    plan = d.get("plan")
    if plan not in PLANES_SUSCRIPCION:
        return False
    # Toda licencia debe indicar a qué usuario está vinculada y su serie.
    if not d.get("usuario") or not d.get("serie"):
        return False
    try:
        meses = int(d.get("meses", PLANES_SUSCRIPCION[plan]))
    except (TypeError, ValueError):
        return False
    return 1 <= meses <= 60


def generar_licencia(plan, usuario="", usuario_id=None, nombres=""):
    """Devuelve el contenido cifrado (str) de un archivo de licencia.

    La licencia queda vinculada al usuario indicado: solo la cuenta de ese
    usuario podrá activarla y solo una vez.
    """
    if plan not in PLANES_SUSCRIPCION:
        plan = "Mensual"
    d = {
        "version": 1,
        "emisor": LICENCIA_EMISOR,
        "plan": plan,
        "meses": PLANES_SUSCRIPCION[plan],
        "emitida": date.today().isoformat(),
        "serie": secrets.token_hex(4).upper(),
        "usuario_id": int(usuario_id) if usuario_id else None,
        "usuario": (usuario or "").strip(),
        "nombres": (nombres or "").strip(),
    }
    return cifrar_licencia(
        json.dumps(d, ensure_ascii=False).encode("utf-8")).decode("ascii")


def aplicar_licencia(d):
    """Aplica una licencia validada a la suscripción del Administrador titular.

    La licencia activa la suscripción propia del Administrador que la aplica
    (encadenando su vigencia); la cuenta principal renovaría la suscripción
    global. Devuelve un dict con plan/fechas o None si los datos son inválidos,
    si la licencia ya fue utilizada o si la aplica un usuario distinto al
    titular.
    """
    if not _licencia_valida(d):
        return None
    plan = d.get("plan", "Mensual")
    if plan not in PLANES_SUSCRIPCION:
        return None
    meses = int(d.get("meses", PLANES_SUSCRIPCION[plan]))
    serie = (d.get("serie") or "").strip()
    actor = usuario_actual()
    # La licencia solo puede activarla la cuenta del usuario titular.
    if (not actor or not actor.usuario
            or actor.usuario.strip() != (d.get("usuario") or "").strip()):
        return None
    ms = _bd.master_session
    # Uso único: la serie de la licencia no puede haberse activado antes.
    if serie and ms.query(LicenciaUtilizada).filter_by(serie=serie).first():
        return None
    hoy = date.today()
    es_admin = actor.rol == "Administrador"
    # Si la vigencia actual sigue activa se encadena desde su fin; si venció o
    # no hay licencia, se inicia desde hoy.
    if es_admin:
        base = actor.susc_fin if (actor.susc_activa and actor.susc_fin
                                  and actor.susc_fin >= hoy) else hoy
    else:
        s = get_suscripcion()
        base = s.fecha_fin if (s and s.fecha_fin and s.fecha_fin >= hoy) else hoy
    fin = sumar_meses(base, meses)
    if es_admin:
        actor.susc_plan = plan
        actor.susc_inicio = base
        actor.susc_fin = fin
        actor.susc_activa = True
    else:
        s = get_suscripcion()
        if s is None:
            s = Suscripcion(plan="Mensual")
            ms.add(s)
        s.plan = plan
        s.fecha_inicio = base
        s.fecha_fin = fin
        s.activa = True
    ms.add(SuscripcionHistorial(
        plan=plan, fecha_inicio=base, fecha_fin=fin,
        usuario=(actor.nombres or actor.usuario) if actor else "",
        nota=f"Renovación por licencia (serie {serie})",
        accion="Renovación"))
    ms.add(LicenciaUtilizada(
        serie=serie or "SIN-SERIE",
        usuario=(actor.usuario or "").strip(),
        plan=plan))
    ms.commit()
    return {"plan": plan, "fecha_inicio": base, "fecha_fin": fin}


# ----------------------------------------------------------------------------
# Licencia alfanumérica XXXXX-XXXXX-XXXXX-XXXXX-XXXXX (5 grupos de 5 caracteres)
# ----------------------------------------------------------------------------
# Alfabeto sin caracteres ambiguos (sin 0/O/1/I/L). Solo admite caracteres que
# el cliente pueda teclear sin equivocarse.
_ALFABETO_LIC = "BCDFGHJKMPQRTVWXY2346789"
# Mapa de plan -> indice dentro del alfabeto (para un caracter en el codigo).
_PLANES_INDICE = {nombre: i for i, nombre in enumerate(PLANES_SUSCRIPCION)}
_INDICE_PLANES = {i: nombre for nombre, i in _PLANES_INDICE.items()}
# Prefijo de serie en la base: 'L' + decimal (serie del registro emitido).
_PREFIJO_SERIE = "L"
# Semilla de firma para los codigos (igual que la de archivos .lic, pero la
# version cambia para que los codigos viejos de archivo no sean validos).
CODIGO_LICENCIA_SECRETO = LICENCIA_SECRETO + "::codigo::2026"


def _huella_maquina():
    """Huella (identificador) estable del equipo actual.

    Combina el identificador de interfaz de red (MAC), el nombre de la maquina
    y el usuario de Windows en un hash corto. Sirve para atar una licencia al
    primer equipo que la activa.
    """
    try:
        nodo = uuid.getnode()
    except Exception:
        nodo = 0
    base = "%s|%s|%s" % (nodo, socket.gethostname(), os.environ.get("USERNAME", ""))
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:16]


# UUID del equipo (identificador SMBIOS de la placa base). Se lee una sola vez
# por proceso: consultar WMI/ioreg en cada petición sería costoso.
_UUID_EQUIPO_CACHE = None
_RE_UUID = re.compile(
    r"^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$")


def normalizar_uuid(valor):
    """Canonicaliza un UUID a mayúsculas con guiones, o devuelve None."""
    if not isinstance(valor, str):
        return None
    limpio = valor.strip().upper()
    if _RE_UUID.match(limpio):
        return limpio
    compacto = limpio.replace("-", "")
    if re.fullmatch(r"[0-9A-F]{32}", compacto):
        return "-".join((compacto[0:8], compacto[8:12], compacto[12:16],
                         compacto[16:20], compacto[20:32]))
    return None


def obtener_uuid_equipo():
    """UUID único del computador donde está instalado el aplicativo.

    Windows: Win32_ComputerSystemProduct.UUID (SMBIOS). Linux: product_uuid.
    macOS: IOPlatformUUID. Si no se puede leer, se deriva un UUID estable de
    la huella de la máquina para no dejar la licencia sin identificar.
    """
    global _UUID_EQUIPO_CACHE
    if _UUID_EQUIPO_CACHE is not None:
        return _UUID_EQUIPO_CACHE

    encontrado = ""
    if os.name == "nt":
        try:
            resultado = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command",
                 "(Get-CimInstance -ClassName Win32_ComputerSystemProduct).UUID"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for linea in (resultado.stdout or "").splitlines():
                candidato = normalizar_uuid(linea)
                if candidato:
                    encontrado = candidato
                    break
        except Exception:
            encontrado = ""
    elif os.name == "posix":
        try:
            with open("/sys/class/dmi/id/product_uuid", "r",
                      encoding="utf-8", errors="ignore") as fh:
                encontrado = normalizar_uuid(fh.read()) or ""
        except Exception:
            encontrado = ""
        if not encontrado and sys.platform == "darwin":
            try:
                salida = subprocess.run(
                    ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, timeout=8).stdout or ""
                for linea in salida.splitlines():
                    if "IOPlatformUUID" in linea:
                        encontrado = normalizar_uuid(
                            linea.split("=", 1)[-1].strip().strip('"')) or ""
                        if encontrado:
                            break
            except Exception:
                encontrado = ""

    if not encontrado:
        semilla = hashlib.sha256(
            ("InformeMensual|" + _huella_maquina()).encode("utf-8")).digest()
        encontrado = normalizar_uuid(str(uuid.UUID(bytes=semilla[:16]))) or ""

    _UUID_EQUIPO_CACHE = encontrado
    return encontrado


def _int_a_base32(valor, largo):
    """Codifica un entero a 'largo' caracteres del alfabeto (base 24)."""
    out = []
    for _ in range(largo):
        out.append(_ALFABETO_LIC[valor % len(_ALFABETO_LIC)])
        valor //= len(_ALFABETO_LIC)
    return "".join(reversed(out))


def _base32_a_int(cadena, largo):
    """Decodifica 'largo' caracteres del alfabeto a un entero (o None)."""
    if len(cadena) != largo:
        return None
    valor = 0
    for ch in cadena:
        if ch not in _ALFABETO_LIC:
            return None
        valor = valor * len(_ALFABETO_LIC) + _ALFABETO_LIC.index(ch)
    return valor


def _firmar_codigo(serie_numero, plan, usuario):
    """Firma (HMAC) de un codigo: ata serie+plan+usuario para que solo valga un
    codigo realmente emitido por el aplicativo (no se puede teclear al azar)."""
    msg = "%s|%s|%s|%s" % (serie_numero, plan, usuario, _PREFIJO_SERIE)
    return hmac.new(
        hashlib.sha256(CODIGO_LICENCIA_SECRETO.encode("utf-8")).digest(),
        msg.encode("utf-8"), hashlib.sha256).digest()


def _formatear_codigo(cadena):
    """Divide los 25 caracteres en 5 grupos de 5 separados por guiones."""
    return "-".join(cadena[i:i + 5] for i in range(0, 25, 5))


def generar_codigo_licencia(plan, usuario, uuid_equipo=None):
    """Genera un codigo alfanumerico XXXXX-XXXXX-XXXXX-XXXXX-XXXXX para el plan,
    el usuario (Administrador) y el UUID del computador indicado.

    Crea el registro de emision (serie unica) y devuelve el codigo formateado.
    El codigo solo puede activarlo el usuario titular, en el equipo con ese
    UUID y una sola vez: reintroducirlo siempre queda rechazado.
    """
    if plan not in PLANES_SUSCRIPCION:
        plan = "Mensual"
    uuid_equipo = normalizar_uuid(uuid_equipo) or ""
    ms = _bd.master_session
    # Serie unica = id del registro de emision. Prefijo provisional para no
    # violar NOT NULL durante el flush (se sobreescribe con el id real).
    emision = LicenciaEmitida(
        plan=plan,
        usuario=(usuario or "").strip(),
        emitida=date.today(),
        usada=False,
        uuid_equipo=uuid_equipo,
        serie=_PREFIJO_SERIE + "0")
    ms.add(emision)
    ms.flush()
    serie_numero = emision.id
    emision.serie = _PREFIJO_SERIE + str(serie_numero)
    ms.commit()
    # Firmar: serie(4 chars) + plan(1 char) + firma(20 chars) = 25 chars.
    plan_char = _ALFABETO_LIC[_PLANES_INDICE[plan]]
    serie_cod = _int_a_base32(serie_numero, 4)
    firma_bits = _base32_bits(_firmar_codigo(serie_numero, plan, emision.usuario),
                              20)
    crudo = serie_cod + plan_char + firma_bits
    return _formatear_codigo(crudo)


def _base32_bits(digest_bytes, largo):
    """Toma los primeros bytes del digest y los vuelca a 'largo' caracteres."""
    num = int.from_bytes(digest_bytes[:16], "big")
    return _int_a_base32(num % (len(_ALFABETO_LIC) ** largo), largo)


def _validar_codigo(codigo, usuario_actual_):
    """Valida y aplica un codigo alfanumerico a la suscripcion del actor.

    Reglas:
      - Firma HMAC correcta y existencia en licencias_emitidas.
      - Solo lo activa el Administrador titular.
      - Solo en el computador cuyo UUID se indicó al emitirlo.
      - Uso unico estricto: una vez activado queda agotado para siempre.
    Devuelve {plan, fecha_inicio, fecha_fin} si aplica, o {"error": motivo}.
    """
    def rechazo(motivo):
        return {"error": motivo}

    if not isinstance(codigo, str):
        return rechazo("Ingrese un código de licencia válido.")
    crudo = codigo.replace(" ", "").replace("-", "").upper()
    if len(crudo) != 25 or any(c not in _ALFABETO_LIC for c in crudo):
        return rechazo("El formato del código no es válido (deben ser 25 caracteres).")
    serie_cod = crudo[0:4]
    plan_char = crudo[4]
    firma = crudo[5:25]
    serie_numero = _base32_a_int(serie_cod, 4)
    if serie_numero is None:
        return rechazo("El formato del código no es válido.")
    plan = _INDICE_PLANES.get(_ALFABETO_LIC.index(plan_char))
    if plan is None or plan not in PLANES_SUSCRIPCION:
        return rechazo("El plan de este código no es válido.")
    ms = _bd.master_session
    emision = ms.query(LicenciaEmitida).filter_by(
        serie=_PREFIJO_SERIE + str(serie_numero)).first()
    if emision is None:
        return rechazo("El código no corresponde a una licencia emitida.")
    # Verificar firma con el usuario TITULAR registrado en la emision.
    esperado = _base32_bits(
        _firmar_codigo(serie_numero, emision.plan, emision.usuario), 20)
    if firma != esperado:
        return rechazo("El código de licencia no es válido.")
    # Solo el Administrador titular puede activar el codigo.
    actor = usuario_actual_ if usuario_actual_ is not None else usuario_actual()
    if (not actor or actor.rol != "Administrador"
            or (actor.usuario or "").strip() != emision.usuario):
        return rechazo("El código pertenece a otro usuario Administrador.")
    # Uso único estricto: un código emitido solo se activa UNA vez en total.
    if emision.usada:
        return rechazo("Este código ya fue utilizado; cada licencia es de un solo uso. Solicite uno nuevo.")
    # La licencia solo sirve en el equipo para el que fue emitida.
    uuid_actual = obtener_uuid_equipo()
    uuid_emision = (emision.uuid_equipo or "").strip().upper()
    if uuid_emision and uuid_emision != uuid_actual:
        return rechazo(
            "Este código está emitido para otro computador (UUID distinto). "
            "Solicite una licencia vinculada al UUID de este equipo.")

    hoy = date.today()
    base = actor.susc_fin if (actor.susc_activa and actor.susc_fin
                               and actor.susc_fin >= hoy) else hoy
    fin = sumar_meses(base, PLANES_SUSCRIPCION[emision.plan])
    actor.susc_plan = emision.plan
    actor.susc_inicio = base
    actor.susc_fin = fin
    actor.susc_activa = True
    # Códigos antiguos sin UUID se fijan al primer equipo que los activa
    # (comportamiento heredado); los nuevos ya llegan con UUID de destino.
    emision.uuid_equipo = uuid_emision or uuid_actual
    emision.usada = True
    emision.usada_por = actor.usuario
    emision.maquina = uuid_actual
    emision.fecha_uso = datetime.utcnow()
    usados = ms.query(LicenciaUtilizada).filter_by(
        serie=emision.serie).first()
    if usados is None:
        ms.add(LicenciaUtilizada(
            serie=emision.serie,
            usuario=actor.usuario,
            plan=emision.plan,
            maquina=uuid_actual,
            uuid_equipo=uuid_actual))
    else:
        usados.maquina = uuid_actual
        usados.uuid_equipo = uuid_actual
    ms.add(SuscripcionHistorial(
        plan=emision.plan, fecha_inicio=base, fecha_fin=fin,
        usuario=(actor.nombres or actor.usuario) if actor else "",
        nota="Renovación por código %s · UUID %s" % (
            _formatear_codigo(crudo), uuid_actual),
        accion="Renovación"))
    ms.commit()
    return {"plan": emision.plan, "fecha_inicio": base, "fecha_fin": fin}

# Endpoints a los que solo accede el Administrador.
_ENDPOINTS_ADMIN = ("usuarios", "usuario_nuevo", "usuario_editar",
                    "usuario_eliminar", "usuario_cambiar_clave")

# Endpoints de control de la suscripción: solo el Super Usuario.
_ENDPOINTS_SUPER = ("suscripcion", "suscripcion_renovar", "suscripcion_pausar",
                    "suscripcion_licencia_eliminar",
                    "suscripcion_exportar_usuarios",
                    "suscripcion_importar_usuarios")


def permiso_requerido(ep):
    """Clave de permiso necesaria para un endpoint (None = acceso libre)."""
    if ep in ("dashboard", "api_resumen", "login", "logout", "static",
              "suscripcion_vencida", "licencia_subir", "licencia_form"):
        return None
    if ep in _ENDPOINTS_SUPER:
        return "__super__"
    if ep in _ENDPOINTS_ADMIN:
        return "__admin__"
    if ep.startswith("orden"):
        return "ordenes"
    if ep.startswith("gasto"):
        return "gastos"
    if ep.startswith("almacen"):
        return "almacen"
    if ep.startswith("caja_chica"):
        return "caja_chica"
    if ep.startswith("tareo"):
        return "tareo"
    if ep in ("planilla_opciones", "planilla_imprimir"):
        return "tareo"
    if ep in ("liquidacion", "liquidacion_imprimir"):
        return "liquidacion"
    if ep in ("informe_final", "informe_final_imprimir"):
        return "informe_final"
    if ep == "cabecera":
        return "cabecera"
    if ep == "formatos":
        return "formatos"
    if ep in ("imprimir_manifiesto", "manifiesto_excel"):
        return "formatos"
    if ep in ("imprimir_fe05", "imprimir_fe06", "imprimir_panel"):
        return "formatos"
    if ep in ("imprimir_fe07", "imprimir_fe08"):
        return "almacen"
    if ep == "configuracion":
        return "configuracion"
    if ep == "respaldo":
        return "respaldo"
    return None


def home_usuario(u):
    """Página inicial tras ingresar: admin -> Dashboard, super -> usuarios,
    usuario -> su primera sección autorizada.

    Una cuenta sin base de Administrador enlazada no puede abrir secciones de
    negocio: la maestra no contiene la tabla 'proyecto'. Se la envía a la
    página de suscripción en vez de dejar que la petición termine en 500.
    """
    if not u:
        return url_for("dashboard")
    if u.rol == ROL_SUPER:
        return url_for("usuarios")
    if u.rol == "Administrador":
        return url_for("dashboard")
    if not session.get("tenant"):
        return url_for("suscripcion_vencida")
    for clave, _ in PERMISOS_SECCIONES:
        if clave in u.permiso_lista:
            return url_for(clave)
    return url_for("dashboard")


def _permisos_guardados(rol, form):
    """Claves de permiso a guardar: el Administrador y el Super Usuario siempre tienen todas."""
    validas = {clave for clave, _ in PERMISOS_SECCIONES}
    if rol in ROLES_TOTALES:
        return list(validas)
    return [c for c in form.getlist("permisos") if c in validas]


def leer_lista(archivo):
    """Lee un archivo de texto y devuelve sus líneas no vacías."""
    if not os.path.exists(archivo):
        return []
    with open(archivo, encoding="utf-8") as f:
        return [linea.strip() for linea in f if linea.strip()]


# ----------------------------------------------------------------------------
# Respaldo y recuperacion de la base de datos
# ----------------------------------------------------------------------------
BASE_PROYECTO = os.path.dirname(os.path.abspath(__file__))
# INFORME_RESPALDO_DIR permite aislar los respaldos (p.ej. en pruebas).
RESPALDO_DIR = (os.environ.get("INFORME_RESPALDO_DIR")
                or os.path.join(BASE_PROYECTO, "Respaldo BD"))


def ruta_db():
    """Ruta SQLite en uso durante esta petición.

    Si el usuario autenticado tiene base propia (Administrador u operador)
    devuelve la ruta de esa base; en caso contrario la base maestra. Fuera de
    una petición devuelve siempre la base maestra.
    """
    try:
        tid = session.get("tenant")
    except (RuntimeError, AttributeError):
        tid = None
    if tid:
        return tenant_path(tid)
    uri = os.environ.get("INFORME_DB")
    if uri and uri.startswith("sqlite:///"):
        return uri[len("sqlite:///"):]
    return os.path.join(BASE_PROYECTO, "instance", "informe.db")


# ------------------- CIFRADO DE RESPALDOS -------------------
_MAGIC = b"INFRES"  # cabecera mágica para identificar archivos cifrados
_SALT = b"InformeMensual2026!@#"
_CABECERA_SQLITE = b"SQLite format 3\x00"
_SECRETO_INSTANCIA = None


def _secreto_instancia():
    """Secreto persistente (32 bytes) por instalación.

    Se guarda en instance/secreto_clave.key, que el actualizador preserva
    (instancia la conserva). Reemplaza la derivacion por hostname (CN-005).
    """
    global _SECRETO_INSTANCIA
    if _SECRETO_INSTANCIA:
        return _SECRETO_INSTANCIA
    ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "instance", "secreto_clave.key")
    try:
        os.makedirs(os.path.dirname(ruta), exist_ok=True)
        if os.path.exists(ruta):
            with open(ruta, "rb") as fh:
                v = fh.read().strip()
            if len(v) >= 16:
                _SECRETO_INSTANCIA = v
                return v
        v = secrets.token_bytes(32)
        with open(ruta, "wb") as fh:
            fh.write(v)
        _SECRETO_INSTANCIA = v
        return v
    except Exception:
        log = logging.getLogger("respaldo")
        log.warning("No se pudo persistir el secreto de instancia; usando efimero.",
                    exc_info=True)
        v = secrets.token_bytes(32)
        _SECRETO_INSTANCIA = v
        return v


def _derivar_clave():
    """Clave de 32 bytes derivada del secreto persistente de la instalación."""
    return hashlib.sha256(_SALT + _secreto_instancia()).digest()


def _derivar_clave_legacy():
    """Clave usada por respaldos antiguos (derivada del hostname), solo lectura."""
    return hashlib.sha256(_SALT + socket.gethostname().encode("utf-8")).digest()


def _xor_con_clave(payload, clave):
    out = bytearray(len(payload))
    for i in range(len(payload)):
        out[i] = payload[i] ^ clave[i % len(clave)]
    return bytes(out)


def _cifrar_datos(data):
    """Cifra datos con XOR usando la clave derivada del secreto de instancia."""
    clave = _derivar_clave()
    out = _xor_con_clave(data, clave)
    return _MAGIC + out


def _descifrar_datos(data):
    """Descifra respaldos cifrados con la clave de la instalación.

    Compatibilidad hacia atras: si la clave actual no produce una base SQLite
    valida, prueba con la clave legacy (hostname) antes de devolver tal cual
    (respaldos antiguos sin cifrar).
    """
    if data[:len(_MAGIC)] != _MAGIC:
        return data  # respaldo antiguo sin cifrar
    payload = data[len(_MAGIC):]
    candidatas = (_derivar_clave(), _derivar_clave_legacy())
    for clave in candidatas:
        plano = _xor_con_clave(payload, clave)
        if plano.startswith(_CABECERA_SQLITE) or _CABECERA_SQLITE in plano[:32]:
            return plano
    return data


def _es_cifrado(path):
    """True si el archivo tiene cabecera mágica de cifrado."""
    try:
        with open(path, "rb") as f:
            return f.read(len(_MAGIC)) == _MAGIC
    except Exception:
        return False


def crear_respaldo(nombre=None, db_path=None):
    """Copia la base indicada (o la base en uso) a la carpeta de respaldos y la cifra.

    db_path permite respaldar explícitamente la base de un Administrador
    (p.ej. al restablecer o eliminar su proyecto).
    """
    os.makedirs(RESPALDO_DIR, exist_ok=True)
    if nombre is None:
        nombre = f"informe_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
    dest = os.path.join(RESPALDO_DIR, nombre)
    if os.path.exists(dest):
        try:
            os.remove(dest)
        except Exception:
            pass
    src = sqlite3.connect(db_path or ruta_db())
    dst = sqlite3.connect(dest)
    try:
        with dst:
            src.backup(dst)
    finally:
        dst.close()
        src.close()
    # Cifrar el archivo de respaldo
    try:
        with open(dest, "rb") as f:
            raw = f.read()
        with open(dest, "wb") as f:
            f.write(_cifrar_datos(raw))
    except Exception as e:
        logging.getLogger("respaldo").warning("No se pudo cifrar respaldo: %s", e)
    problemas = verificar_integridad(dest)
    if problemas:
        logging.getLogger("respaldo").warning(
            "Respaldo con problemas de integridad (%s): %s", dest, problemas)
    else:
        logging.getLogger("respaldo").info("Respaldo verificado e íntegro: %s", dest)
    return dest


def verificar_integridad(db_path):
    """Ejecuta PRAGMA integrity_check sobre una base SQLite (cifrada o no)."""
    try:
        with open(db_path, "rb") as f:
            raw = f.read()
        data = _descifrar_datos(raw)
        import tempfile
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.write(data)
        tmp.close()
        try:
            con = sqlite3.connect(tmp.name)
            try:
                filas = con.execute("PRAGMA integrity_check").fetchall()
                return [f[0] for f in filas if f[0] != "ok"]
            finally:
                con.close()
        finally:
            try:
                os.remove(tmp.name)
            except Exception:
                pass
    except sqlite3.Error as e:
        return [str(e)]


def _respaldo_diario_automatico():
    """Crea (una vez al día) un respaldo automático de la base maestra y de
    cada base de Administrador, verificando la integridad de cada copia.

    Se ejecuta al arrancar el servidor; si ya existe el respaldo del día se
    omite para no duplicar archivos en cada reinicio.
    """
    os.makedirs(RESPALDO_DIR, exist_ok=True)
    hoy = datetime.now().strftime("%Y%m%d")
    bases = [("maestra", master_path())]
    try:
        admins = _bd.master_session.query(Usuario).filter(
            Usuario.rol == "Administrador",
            Usuario.activo == True).all()
    except Exception:
        admins = []
    for adm in admins:
        ruta = tenant_path(adm.id)
        if os.path.exists(ruta):
            bases.append((f"admin_{adm.id}", ruta))
    log = logging.getLogger("respaldo")
    for etiqueta, ruta in bases:
        nombre = f"auto_{hoy}_{etiqueta}.db"
        if os.path.exists(os.path.join(RESPALDO_DIR, nombre)):
            continue
        try:
            crear_respaldo(nombre, db_path=ruta)
            log.info("Respaldo automático diario creado: %s", nombre)
        except Exception as e:
            log.exception("Respaldo automático fallido (%s): %s", etiqueta, e)


def _hay_datos_proyecto(admin_id=None):
    """True si existe cualquier dato del proyecto (en la base en uso o en la
    base del Administrador indicado)."""
    modelos = (Proyecto, Presupuesto, Gasto, GastoDetalle,
               AlmacenMovimiento, Trabajador)
    if admin_id:
        S = tenant_session(admin_id)
        try:
            return any(S.query(m).first() for m in modelos)
        finally:
            S.close()
    return any(m.query.first() for m in modelos)


def _limpiar_datos_proyecto(admin_id=None):
    """Limpia todos los datos del proyecto para iniciar uno nuevo en cero.

    Si admin_id está presente, limpia la base de ese Administrador (lo usa el
    Super Usuario al restablecer el proyecto de un administrador); si no,
    limpia la base en uso durante la petición.

    Antes de borrar crea un respaldo automatico de la base afectada. Devuelve
    la ruta del respaldo generado. No toca usuarios, ni la suscripcion/licencia.
    """
    respaldo = crear_respaldo(
        f"inicio_nuevo_proyecto_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db",
        db_path=tenant_path(admin_id) if admin_id else None)
    if admin_id:
        S = tenant_session(admin_id)
        try:
            S.query(GastoDetalle).delete(synchronize_session=False)
            S.query(Gasto).delete(synchronize_session=False)
            S.query(Presupuesto).delete(synchronize_session=False)
            S.query(AlmacenMovimiento).delete(synchronize_session=False)
            S.query(Trabajador).delete(synchronize_session=False)
            p = S.query(Proyecto).first()
            if p is None:
                p = Proyecto()
                S.add(p)
            _reiniciar_proyecto(p)
            S.commit()
        finally:
            S.close()
    else:
        GastoDetalle.query.delete(synchronize_session=False)
        Gasto.query.delete(synchronize_session=False)
        Presupuesto.query.delete(synchronize_session=False)
        AlmacenMovimiento.query.delete(synchronize_session=False)
        Trabajador.query.delete(synchronize_session=False)
        p = Proyecto.query.first()
        if p is None:
            p = Proyecto()
            db.session.add(p)
        _reiniciar_proyecto(p)
        db.session.commit()
    return respaldo


def _reiniciar_proyecto(p):
    """Deja el registro Proyecto en su estado por defecto (datos en cero)."""
    for col in Proyecto.__table__.columns:
        if col.name == "id":
            continue
        default = getattr(col.default, "arg", None) if col.default is not None else None
        if callable(default):
            default = None
        setattr(p, col.name, default)
    p.anio = date.today().year
    p.mes_actual = date.today().month


def listar_respaldos():
    """Devuelve la lista de archivos de respaldo ordenados del mas reciente al mas antiguo."""
    os.makedirs(RESPALDO_DIR, exist_ok=True)
    out = []
    for f in sorted(os.listdir(RESPALDO_DIR), reverse=True):
        ruta = os.path.join(RESPALDO_DIR, f)
        if os.path.isfile(ruta):
            out.append({"nombre": f, "ruta": ruta,
                        "tamano": os.path.getsize(ruta),
                        "mod": datetime.fromtimestamp(os.path.getmtime(ruta))})
    return out


def restaurar_respaldo(nombre):
    """Reemplaza la base de datos en uso (maestra o del administrador) por el
    contenido de un respaldo. Antes de restaurar se genera automaticamente una
    copia de seguridad del estado actual para no perder datos."""
    os.makedirs(RESPALDO_DIR, exist_ok=True)
    if not nombre or nombre != os.path.basename(nombre):
        raise ValueError("Nombre de respaldo no válido.")
    src = os.path.join(RESPALDO_DIR, nombre)
    if not os.path.isfile(src):
        raise FileNotFoundError("El respaldo no existe.")
    # Descifrar si es necesario
    try:
        with open(src, "rb") as f:
            raw = f.read()
        decrypted = _descifrar_datos(raw)
        import tempfile
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.write(decrypted)
        tmp.close()
        restore_src = tmp.name
    except Exception:
        restore_src = src
    con = sqlite3.connect(restore_src)
    try:
        con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    finally:
        con.close()
    tid = session.get("tenant")
    target = ruta_db()
    pre = crear_respaldo(
        f"pre_restauracion_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db")
    db.session.remove()
    if tid:
        dispose_tenant(tid)
    else:
        db.engine.dispose()
    src_con = sqlite3.connect(restore_src)
    dst_con = sqlite3.connect(target)
    try:
        with dst_con:
            src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()
    # Limpiar archivo temporal si se creó
    if restore_src != src:
        try:
            os.remove(restore_src)
        except Exception:
            pass
    if tid:
        eng = tenant_engine(tid)
        db.metadata.create_all(bind=eng, tables=tablas_tenant())
        bind_session(eng)
    else:
        db.metadata.create_all(bind=db.engine, tables=tablas_maestras())
        migrar_schema()
        migrar_suscripcion()
        _migrar_a_multidb()
        # Limpiar estado de actualizacion previa si existe (no es un progreso activo)
        _estado = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "actualizar.estado")
        if os.path.exists(_estado):
            try:
                os.remove(_estado)
            except Exception:
                pass
        bind_session(_bd.master_engine)
    return pre


def _publicar_thread(root, ver, msj, estado):
    """Hilo de fondo que ejecuta bump + commit + push + workflow_dispatch de una
    nueva version, reportando el avance al archivo publicar.estado."""
    import re
    import subprocess

    def prog(fase, pct, mensaje):
        try:
            with open(estado, "w", encoding="utf-8") as fh:
                json.dump({"fase": fase, "porcentaje": pct, "mensaje": mensaje,
                           "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}, fh)
        except Exception:
            pass

    try:
        prog("publicando", 10, "Iniciando publicación de v%s..." % ver)
        # 1) bump version.py (si la version ya es la actual, se republica sin reescribir)
        vpath = os.path.join(root, "informe_web", "version.py")
        txt = open(vpath, encoding="utf-8").read()
        m = re.search(r'__version__\s*=\s*"[^"]*"', txt)
        if not m:
            raise RuntimeError("no se encontró __version__ en version.py")
        if m.group(0) == '__version__  = "%s"' % ver:
            prog("publicando", 25, "La versión v%s ya es la actual; republicando..." % ver)
        else:
            txt2 = re.sub(r'__version__\s*=\s*"[^"]*"', '__version__  = "%s"' % ver, txt)
            if txt2 == txt:
                raise RuntimeError("no se encontró __version__ en version.py")
            prog("publicando", 25, "Actualizando versión a v%s..." % ver)
            open(vpath, "w", encoding="utf-8").write(txt2)
        # 2) commit + push
        msg = ("Release v%s" % ver) if not msj else \
            ("Release v%s (%s)" % (ver, msj.replace("\n", " ")[:140]))
        env = dict(os.environ)
        prog("publicando", 40, "Preparando commit...")
        subprocess.run(["git", "-C", root, "add", "-A"], env=env,
                       check=True, capture_output=True, text=True,
                       creationflags=0x08000000)
        subprocess.run(["git", "-C", root, "commit", "-m", msg], env=env,
                       check=True, capture_output=True, text=True,
                       creationflags=0x08000000)
        prog("publicando", 60, "Subiendo a GitHub (push)...")
        push = subprocess.run(["git", "-C", root, "push", "origin", "master"],
                              env=env, capture_output=True, text=True,
                              creationflags=0x08000000)
        if push.returncode != 0:
            raise RuntimeError("git push falló: %s" %
                               (push.stderr or push.stdout or "").strip()[:200])
        # 3) disparar workflow_dispatch (la release se construye en GitHub Actions)
        prog("publicando", 80, "Disparando build de release...")
        run = subprocess.run(["gh", "workflow", "run", "Build & Release"],
                             cwd=root, env=env, capture_output=True, text=True,
                             creationflags=0x08000000)
        if run.returncode != 0:
            raise RuntimeError("workflow no disparado: %s" %
                               (run.stderr or "").strip()[:200])
        prog("listo", 100, "Nueva versión v%s publicada." % ver)
    except Exception as e:
        prog("error", 100, str(e))


def _contexto_tls():
    """Contexto TLS estricto. Nunca se desactiva la validacion de certificados
    (CN-004): si no hay certificados raiz (Python embebido), se intenta certifi;
    si tampoco, se propaga el error y la descarga falla de forma segura."""
    import ssl
    try:
        return ssl.create_default_context()
    except Exception:
        pass
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _descargar_asset_sha256(repo, tag):
    """Descarga el asset '<>.sha256' de la release indicada (verificacion de
    integridad del paquete). Devuelve '' si no existe o falla."""
    try:
        import urllib.request
        import json
        api = "https://api.github.com/repos/%s/releases/tags/%s" % (repo, tag)
        req = urllib.request.Request(api)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("User-Agent", "InformeObra/1.0")
        token = app.config.get("INFORME_GH_TOKEN", "") if app else ""
        if token:
            req.add_header("Authorization", "Bearer " + token)
        ctx = _contexto_tls()
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            rel = json.loads(resp.read().decode("utf-8"))
        asset = next((a for a in rel.get("assets", [])
                      if a.get("name", "").lower().endswith(".sha256")), None)
        if not asset:
            return ""
        dl_url = asset.get("browser_download_url")
        if not dl_url:
            return ""
        req2 = urllib.request.Request(dl_url)
        req2.add_header("User-Agent", "InformeObra/1.0")
        with urllib.request.urlopen(req2, timeout=20, context=ctx) as resp2:
            return resp2.read().decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def _verificar_paquete_update(zip_path, tag, repo):
    """CN-001: valida estructura e integridad del ZIP y su checksum SHA-256
    publicado como asset de la misma release. Devuelve (ok, mensaje)."""
    try:
        import zipfile
        with zipfile.ZipFile(zip_path) as z:
            malo = z.testzip()
            if malo is not None:
                return False, "El paquete esta corrupto (%s)." % malo
            nombres = z.namelist()
            if "informe_web/app.py" not in nombres:
                return False, "El paquete no tiene estructura valida."
    except Exception as e:
        return False, "No se pudo leer el paquete: %s" % e

    esperado = _descargar_asset_sha256(repo, tag)
    if not esperado:
        return False, ("No se pudo verificar la integridad del paquete: falta "
                       "el asset .sha256 en la release. Se anula la actualización.")
    try:
        with open(zip_path, "rb") as fh:
            calc = hashlib.sha256(fh.read()).hexdigest()
    except Exception as e:
        return False, "No se pudo calcular el checksum: %s" % e
    # El archivo puede traer "HASH  nombre.zip"; se toma la 1ra columna.
    esperado = esperado.split()[0].lower()
    if calc != esperado:
        return False, "El checksum del paquete no coincide con la release."
    return True, ""


def registrar_rutas(app):
    # CN-007: control de intentos de login y de reportes de bugs (en memoria).
    _intentos_login = {}
    _LOGIN_MAX = 6
    _LOGIN_VENTANA = 600  # segundos (10 min)
    _reportes_bug = {}
    _BUG_MAX = 3
    _BUG_VENTANA = 600  # segundos (10 min)
    """Registra todas las rutas del aplicativo."""
    @app.route("/robots.txt")
    def robots():
        base = request.url_root.rstrip("/")
        # Backoffice privado: se bloquea toda indexación. No se anuncia
        # sitemap.xml porque las URLs internas no son públicas.
        txt = ("User-agent: *\n"
               "Allow: /static/\n"
               "Disallow: /\n")
        return txt, 200, {"Content-Type": "text/plain; charset=utf-8"}

    @app.route("/api/version")
    def api_version():
        """Version y commit del aplicativo, para el check de actualizaciones."""
        return jsonify({
            "version": app.config.get("INFORME_VERSION", "1.0.0"),
            "commit": os.environ.get("INFORME_COMMIT", ""),
        })

    @app.route("/api/actualizacion")
    def api_actualizacion():
        """Consulta la release mas reciente publicada en GitHub y decide si hay
        una version NUEVA disponible (remota > local).
        Solo Administradores y el Super Usuario pueden consultar.

        Estrategia: intenta gh CLI primero; si falla (no instalado / sin auth),
        usa la REST API de GitHub con un PAT embebido como fallback."""
        if not es_admin_actual():
            return jsonify({"error": "No autorizado"}), 403
        repo = app.config.get("INFORME_REPO", "jacj01/informe-mensual-obra")
        local_v = app.config.get("INFORME_VERSION", "1.0.0")

        def _vt(s):
            import re
            m = re.search(r"v?(\d+\.\d+\.\d+)", s or "")
            return tuple(int(x) for x in m.group(1).split(".")) if m else (0, 0, 0)

        data = None
        tag = ""

        # --- Estrategia 1: gh CLI ---
        try:
            import subprocess, re
            cmd = ["gh", "-R", repo, "release", "view", "--json",
                   "tagName,name,publishedAt,assets"]
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=15,
                                 creationflags=0x08000000)
            if out.returncode == 0 and out.stdout.strip():
                raw = json.loads(out.stdout)
                tag = raw.get("tagName", "")
                asset = next((a for a in raw.get("assets", [])
                              if a.get("name", "").endswith(".zip")), None)
                data = {
                    "tag": tag,
                    "nombre": raw.get("name", ""),
                    "publicada": raw.get("publicatedAt", ""),
                    "asset": asset.get("name") if asset else None,
                    "url": asset.get("url") if asset else None,
                }
        except Exception:
            data = None  # fallback a REST API

        # --- Estrategia 2: REST API de GitHub (repos publicos, TLS estricto) ---
        if data is None:
            try:
                import urllib.request, urllib.error
                api_url = f"https://api.github.com/repos/{repo}/releases/latest"
                req = urllib.request.Request(api_url)
                req.add_header("Accept", "application/vnd.github+json")
                req.add_header("User-Agent", "InformeObra/1.0")
                with urllib.request.urlopen(req, timeout=15,
                                            context=_contexto_tls()) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                tag = raw.get("tag_name", "")
                asset = next((a for a in raw.get("assets", [])
                              if a.get("name", "").endswith(".zip")), None)
                data = {
                    "tag": tag,
                    "nombre": raw.get("name", ""),
                    "publicada": raw.get("published_at", ""),
                    "asset": asset.get("name") if asset else None,
                    "url": asset.get("browser_download_url") if asset else None,
                }
            except Exception as e:
                logging.getLogger("update").exception("REST API de actualizaciones fallo")
                return jsonify({"disponible": None,
                                "error": "No se pudo consultar las actualizaciones.",
                                "version_actual": local_v}), 502

        hay_nueva = _vt(tag) > _vt(local_v)
        return jsonify({
            "disponible": bool(hay_nueva), "tag": tag,
            "nombre": data.get("nombre", ""),
            "publicada": data.get("publicada", ""),
            "asset": data.get("asset"),
            "url": data.get("url"),
            "version_actual": local_v,
        })

    @app.route("/actualizar", methods=["POST"])
    def aplicar_actualizacion():
        """Dispara la actualizacion en el propio equipo.
        Descarga el ZIP via gh release download (si gh esta disponible) o
        via REST API directa (repo publico). Lanza actualizar.ps1.
        Solo Admin / Super."""
        if not es_admin_actual():
            return jsonify({"error": "No autorizado"}), 403
        try:
            import subprocess, tempfile, urllib.request, ssl
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            ps1 = os.path.join(root, "actualizar.ps1")
            repo = app.config.get("INFORME_REPO", "jacj01/informe-mensual-obra")
            local_v = app.config.get("INFORME_VERSION", "1.0.0")

            def _vt(s):
                import re
                m = re.search(r"v?(\d+\.\d+\.\d+)", s or "")
                return tuple(int(x) for x in m.group(1).split(".")) if m else (0, 0, 0)

            # Obtener tag de la release remota
            tag = ""
            # Estrategia 1: gh CLI
            try:
                cmd = ["gh", "-R", repo, "release", "view", "--json", "tagName"]
                out = subprocess.run(cmd, capture_output=True, text=True, timeout=15,
                                     creationflags=0x08000000)
                if out.returncode == 0:
                    tag = json.loads(out.stdout).get("tagName", "")
            except Exception:
                pass
            # Estrategia 2: REST API publica (TLS estricto, CN-004)
            if not tag:
                try:
                    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
                    req = urllib.request.Request(api_url)
                    req.add_header("Accept", "application/vnd.github+json")
                    req.add_header("User-Agent", "InformeObra/1.0")
                    with urllib.request.urlopen(req, timeout=15,
                                                context=_contexto_tls()) as resp:
                        tag = json.loads(resp.read().decode()).get("tag_name", "")
                except Exception:
                    tag = ""

            if not tag:
                return jsonify({"ok": False,
                                "error": "No se pudo obtener la versión remota. "
                                         "Verifique su conexión a internet."}), 400

            # CN-008: no instalar versiones iguales o inferiores a la local.
            if _vt(tag) <= _vt(local_v):
                return jsonify({"ok": False,
                                "error": "No hay una versión más reciente disponible."}), 400

            # Descargar ZIP: intentar gh primero, luego REST API directa
            tmp_dir = tempfile.mkdtemp(prefix="informe_upd_")
            zip_path = None
            # Intento 1: gh release download
            try:
                r = subprocess.run(["gh", "-R", repo, "release", "download", tag,
                                    "--pattern", "*.zip", "--dir", tmp_dir],
                                   capture_output=True, text=True, timeout=120,
                                   creationflags=0x08000000)
                if r.returncode == 0:
                    zips = [f for f in os.listdir(tmp_dir) if f.endswith(".zip")]
                    if zips:
                        zip_path = os.path.join(tmp_dir, zips[0])
            except Exception:
                zip_path = None
            # Intento 2: REST API directa (TLS estricto, CN-004)
            if not zip_path:
                try:
                    api_dl = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
                    req2 = urllib.request.Request(api_dl)
                    req2.add_header("Accept", "application/vnd.github+json")
                    req2.add_header("User-Agent", "InformeObra/1.0")
                    ctx2 = _contexto_tls()
                    with urllib.request.urlopen(req2, timeout=15, context=ctx2) as resp2:
                        rel = json.loads(resp2.read().decode())
                    zip_asset = next((a for a in rel.get("assets", [])
                                      if a.get("name", "").endswith(".zip")), None)
                    if zip_asset:
                        dl_url = zip_asset.get("browser_download_url")
                        req3 = urllib.request.Request(dl_url)
                        req3.add_header("User-Agent", "InformeObra/1.0")
                        with urllib.request.urlopen(req3, timeout=120, context=ctx2) as dl_resp:
                            zip_path = os.path.join(tmp_dir, zip_asset["name"])
                            with open(zip_path, "wb") as f:
                                while True:
                                    chunk = dl_resp.read(65536)
                                    if not chunk:
                                        break
                                    f.write(chunk)
                except Exception:
                    zip_path = None

            if not zip_path:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return jsonify({"ok": False,
                                "error": "No se pudo descargar el paquete. "
                                         "Ejecute 'gh auth login' para autenticar."}), 400

            # CN-001: verificar estructura, integridad y checksum SHA-256 del paquete.
            ok_paquete, mensaje_paquete = _verificar_paquete_update(zip_path, tag, repo)
            if not ok_paquete:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                logging.getLogger("update").warning("Paquete rechazado: %s", mensaje_paquete)
                return jsonify({"ok": False, "error": mensaje_paquete}), 400

            # Lanzar el updater con -ZipFile
            ps_args = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                       "-File", ps1, "-Instalar",
                       "-VersionLocal", local_v, "-ZipFile", zip_path]

            _si = subprocess.STARTUPINFO()
            _si.dwFlags = subprocess.STARTF_USESHOWWINDOW
            _si.wShowWindow = 0  # SW_HIDE
            subprocess.Popen(ps_args, cwd=root,
                             startupinfo=_si,
                             creationflags=subprocess.CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            return jsonify({"ok": True, "msg": "Actualización iniciada; el servidor se reiniciará en breve."})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

    @app.route("/api/reportar-bug", methods=["POST"])
    def reportar_bug():
        """Recibe un reporte de error (Bug) con hasta 5 imagenes y lo envia
        por correo. Accesible para cualquier usuario autenticado."""
        u = usuario_actual()
        if not u:
            return jsonify({"ok": False, "error": "No autorizado"}), 401

        # CN-009: limite de reportes por usuario (3 cada 10 min).
        k_bug = ("bug", u.id)
        ahora = time.time()
        _reportes_bug.setdefault(k_bug, []).append(ahora)
        _reportes_bug[k_bug] = [t for t in _reportes_bug[k_bug]
                                if ahora - t < _BUG_VENTANA]
        if len(_reportes_bug[k_bug]) > _BUG_MAX:
            return jsonify({"ok": False, "error": "Demasiados informes. "
                             "Espere unos minutos e intente de nuevo."}), 429

        nombre = request.form.get("nombre", "").strip()
        correo = request.form.get("correo", "").strip()
        usuario = request.form.get("usuario", "").strip()
        entidad = request.form.get("entidad", "").strip()
        meta = request.form.get("meta", "").strip()
        asunto = request.form.get("asunto", "").strip()
        detalle = request.form.get("detalle", "").strip()

        if not correo:
            return jsonify({"ok": False, "error": "El correo electrónico es obligatorio."}), 400
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", correo):
            return jsonify({"ok": False, "error": "Ingrese un correo electrónico válido."}), 400
        if not asunto:
            return jsonify({"ok": False, "error": "El asunto es obligatorio."}), 400
        if not detalle:
            return jsonify({"ok": False, "error": "El detalle del error es obligatorio."}), 400
        if len(correo) > 150:
            return jsonify({"ok": False,
                            "error": "El correo no puede exceder 150 caracteres."}), 400
        if len(nombre) > 120 or len(usuario) > 120 or len(entidad) > 120:
            return jsonify({"ok": False,
                            "error": "Los campos no pueden exceder 120 caracteres."}), 400
        if len(asunto) > 200:
            return jsonify({"ok": False, "error": "El asunto no puede exceder 200 caracteres."}), 400
        if len(detalle) > 5000:
            return jsonify({"ok": False, "error": "El detalle no puede exceder 5000 caracteres."}), 400

        archivos = request.files.getlist("imagenes")
        archivos = [a for a in archivos if a and a.filename]
        if len(archivos) > 5:
            return jsonify({"ok": False,
                            "error": "Solo se permiten hasta 5 imágenes."}), 400

        permitidos = {"image/png", "image/jpeg", "image/webp", "image/gif",
                      "image/bmp", "image/tiff"}
        imagenes = []
        for a in archivos:
            if a.mimetype not in permitidos:
                return jsonify({"ok": False,
                                "error": "El archivo '%s' no es una imagen válida."
                                          % a.filename}), 400
            contenido = a.read()
            if len(contenido) > 8 * 1024 * 1024:
                return jsonify({"ok": False,
                                "error": "Cada imagen no puede superar los 8 MB."}), 400
            imagenes.append((a.filename, contenido, a.mimetype))

        datos = {
            "nombre": nombre,
            "correo": correo,
            "usuario": usuario,
            "entidad": entidad,
            "meta": meta,
            "asunto": asunto,
            "detalle": detalle,
        }
        try:
            ok, msg = _enviar_reporte_bug(datos, imagenes)
        except smtplib.SMTPAuthenticationError:
            logging.getLogger("app").exception("Bug report: SMTP rechazo la autenticacion")
            return jsonify({"ok": False,
                            "error": "SMTP rechazó la autenticación. Revise el "
                                     "usuario y la contraseña de aplicación en "
                                     "informe_web/config_correo.py."}), 500
        except smtplib.SMTPException:
            logging.getLogger("app").exception("Bug report: fallo SMTP")
            return jsonify({"ok": False,
                            "error": "No se pudo enviar el correo. "
                                     "Inténtelo más tarde."}), 500
        except RuntimeError as e:
            logging.getLogger("app").exception("Bug report: error de runtime")
            return jsonify({"ok": False,
                            "error": "No se pudo enviar el informe. "
                                     "Inténtelo más tarde."}), 500
        except Exception:
            logging.getLogger("app").exception("Bug report: error inesperado")
            return jsonify({"ok": False,
                            "error": "Error al enviar el informe. "
                                     "Inténtelo más tarde."}), 500
        return jsonify({"ok": True, "msg": msg})

    @app.route("/api/actualizacion/progreso")
    def progreso_actualizacion():
        """Lee el archivo de progreso escrito por actualizar.ps1.
        Solo Administradores y el Super Usuario."""
        if not es_admin_actual():
            return jsonify({"error": "No autorizado"}), 403
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        pf = os.path.join(root, "actualizar.estado")
        if not os.path.exists(pf):
            return jsonify({"fase": "inactivo", "porcentaje": 0, "mensaje": ""})
        try:
            # actualizar.ps1 escribe con PowerShell 5.1 (BOM UTF-8): usar utf-8-sig
            with open(pf, encoding="utf-8-sig") as fh:
                data = json.load(fh)
            return jsonify(data)
        except Exception:
            return jsonify({"fase": "inactivo", "porcentaje": 0, "mensaje": ""})

    @app.route("/api/actualizar-publicar", methods=["POST"])
    def publicar_nueva_version():
        """Dispara la publicacion de una nueva release en GitHub: bump de
        version.py, commit, push y workflow_dispatch del release.
        Corre en un hilo de fondo que reporta avance a /api/actualizar-publicar/progreso.
        SOLO el Super Usuario."""
        if not es_super_usuario():
            return jsonify({"error": "No autorizado: se requiere cuenta de gestión"}), 403
        import re
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        payload = request.get_json(silent=True) or {}
        ver = (payload.get("version") or "").strip()
        if not re.match(r"^\d+\.\d+\.\d+$", ver):
            return jsonify({"ok": False, "error": "versión inválida; use el formato X.Y.Z"}), 400
        estado = os.path.join(root, "publicar.estado")
        # Si ya hay una publicacion en curso (no antigua), no duplicar.
        if os.path.exists(estado):
            try:
                with open(estado, encoding="utf-8-sig") as fh:
                    prev = json.load(fh)
                if prev.get("fase") == "publicando":
                    try:
                        ts = datetime.strptime(prev.get("ts", ""), "%Y-%m-%d %H:%M:%S")
                        fresco = (datetime.now() - ts).total_seconds() < 600
                    except Exception:
                        fresco = True
                    if fresco:
                        return jsonify({"ok": False,
                                        "error": "Ya hay una publicación en curso. Espere a que termine."}), 409
            except Exception:
                pass
        msj = (payload.get("mensaje") or "").strip()
        threading.Thread(target=_publicar_thread, args=(root, ver, msj, estado),
                         daemon=True).start()
        return jsonify({"ok": True, "msg": "Publicación iniciada; avance en la barra de progreso."})

    @app.route("/api/actualizar-publicar/progreso")
    def progreso_publicacion():
        """Lee el archivo de progreso escrito por el hilo de publicacion.
        SOLO el Super Usuario."""
        if not es_super_usuario():
            return jsonify({"error": "No autorizado"}), 403
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        pf = os.path.join(root, "publicar.estado")
        if not os.path.exists(pf):
            return jsonify({"fase": "inactivo", "porcentaje": 0, "mensaje": ""})
        try:
            with open(pf, encoding="utf-8-sig") as fh:
                return jsonify(json.load(fh))
        except Exception:
            return jsonify({"fase": "inactivo", "porcentaje": 0, "mensaje": ""})


    @app.route("/sitemap.xml")
    def sitemap():
        # Backoffice privado (todas las vistas tienen noindex, nofollow):
        # no se incluyen URLs no indexables para evitar contradicciones SEO.
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
               '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
               '</urlset>\n')
        return Response(xml, mimetype="application/xml")

    @app.context_processor
    def inyectar_activo():
        ep = request.endpoint or ""
        if ep == "dashboard":
            active = "dashboard"
        elif ep == "cabecera":
            active = "cabecera"
        elif ep in ("ordenes", "orden_nuevo", "orden_editar", "orden_devengar",
                    "orden_material_nuevo", "orden_material_editar",
                    "orden_material_eliminar", "orden_eliminar",
                    "ordenes_imprimir"):
            active = "ordenes"
        elif ep in ("gastos", "gasto_nuevo", "gasto_editar",
                    "gasto_detalle_nuevo", "gasto_detalle_editar",
                    "gasto_detalle_eliminar", "gasto_eliminar"):
            active = "gastos"
        elif ep in ("formatos", "formatos_actividades", "imprimir_panel",
                    "panel_excel", "imprimir_fe05", "fe05_excel",
                    "imprimir_fe06", "fe06_excel", "imprimir_manifiesto",
                    "manifiesto_excel"):
            active = "formatos"
        elif ep in ("almacen", "almacen_nuevo", "almacen_editar",
                    "almacen_eliminar", "almacen_oc", "almacen_agregar_oc",
                    "kardex", "imprimir_kardex", "inventario",
                    "imprimir_inventario", "imprimir_fe07", "imprimir_fe08",
                    "acta_entrega", "acta_entrega_form", "acta_entrega_imprimir"):
            active = "almacen"
        elif ep in ("caja_chica", "caja_chica_nuevo", "caja_chica_editar",
                    "caja_chica_eliminar", "caja_chica_fondo"):
            active = "caja_chica"
        elif ep in ("tareo", "tareo_guardar", "tareo_imprimir", "tareo_copiar",
                    "tareo_devengar", "tareo_desdevengar", "planilla_opciones",
                    "planilla_imprimir", "trabajador_nuevo",
                    "trabajador_editar", "trabajador_eliminar"):
            active = "tareo"
        elif ep in ("liquidacion", "liquidacion_imprimir"):
            active = "liquidacion"
        elif ep in ("informe_final", "informe_final_imprimir",
                    "informe_final_guardar_documentos"):
            active = "informe_final"
        elif ep in ("anexos", "imprimir_anexo", "anexo_editar"):
            active = "anexos"
        elif ep in ("cabecera", "subir_logo", "guardar_tema"):
            active = "cabecera"
        elif ep == "configuracion":
            active = "configuracion"
        elif ep in ("usuarios", "usuario_nuevo", "usuario_editar",
                    "usuario_eliminar", "usuario_cambiar_clave"):
            active = "usuarios"
        elif ep in ("suscripcion", "suscripcion_renovar", "suscripcion_pausar",
                    "suscripcion_licencia_eliminar", "suscripcion_vencida",
                    "suscripcion_exportar_usuarios",
                    "suscripcion_importar_usuarios", "suscripcion_exportar_mis_datos"):
            active = "suscripcion"
        elif ep == "respaldo":
            active = "respaldo"
        else:
            active = ""
        u = usuario_actual()
        if not u:
            pset = set()
        elif u.rol == ROL_SUPER:
            # El Super Usuario solo ve gestión de usuarios, suscripción y respaldo.
            pset = {"respaldo"}
        elif u.rol in ROLES_TOTALES:
            pset = {clave for clave, _ in PERMISOS_SECCIONES}
        else:
            pset = set(u.permiso_lista)
        # Estado de la suscripción para el banner de aviso / vencimiento.
        susc = suscripcion_usuario(_dueno_suscripcion(u)) if u else None
        return {"active": active, "usuario": u, "permisos_usuario": pset,
                "susc": susc}

    @app.context_processor
    def inyectar_tema():
        """Expone el tema de color elegido y el <style> con sus variables,
        para que se aplique tanto en la interfaz como en las hojas de impresion."""
        try:
            p = getattr(g, "_proyecto", None)
            if p is None:
                p = Proyecto.query.first()
        except Exception:
            p = None
        clave = getattr(p, "tema", "") or ""
        if clave not in _temas.TEMAS:
            clave = ""
        return {"tema_actual": clave,
                "tema_color": _temas.variables(clave)["--azul"],
                "temas_disponibles": _temas.ui(),
                "temas_json": _temas.datos_js(),
                "tema_css": _temas.css(clave)}

    @app.template_filter("moneda")
    def moneda(n):
        return f"S/ {n:,.2f}"

    @app.template_filter("fecha_larga")
    def fecha_larga(d):
        if not d:
            return ""
        meses = ["enero", "febrero", "marzo", "abril", "mayo", "junio",
                 "julio", "agosto", "septiembre", "octubre", "noviembre",
                 "diciembre"]
        try:
            return f"{d.day} de {meses[d.month - 1]} del {d.year}"
        except (AttributeError, IndexError, TypeError):
            return ""

    @app.template_filter("cant")
    def cant(n):
        if n is None:
            return ""
        n = float(n)
        if n == int(n):
            return f"{int(n):,}"
        return f"{n:,.2f}"

    @app.template_filter("pu")
    def format_pu(n):
        """Formatea precios unitarios permitiendo hasta 6 decimales sin ceros superfluos."""
        if n is None or n == "":
            return "0.00"
        try:
            val = float(n)
        except (ValueError, TypeError):
            return str(n)
        val_red = round(val, 6)
        if round(val_red, 2) != val_red:
            return f"{val_red:,.6f}".rstrip("0").rstrip(".")
        return f"{val:,.2f}"

    app.jinja_env.globals["pu"] = format_pu
    app.jinja_env.globals["format_pu"] = format_pu

    # Exponer utilidades en plantillas (liquidación e informe final).
    app.jinja_env.globals["monto_letras"] = monto_letras

    def lista_clasificadores(p):
        """Opciones (codigo, nombre) para el select de clasificador."""
        return list(clasificadores_proyecto().items())

    def clasificadores_oc(p):
        """Opciones para O/C y O/S: Bienes, Servicios, Expediente Tecnico, Liquidacion y extras."""
        base = clasificadores_proyecto()
        codigos = [p.clasificador_bienes or "2.6.2.3.99.4",
                   p.clasificador_servicios or "2.6.2.3.99.5",
                   p.clasificador_expediente or "2.6.8.1.3.1",
                   p.clasificador_liquidacion or "LIQUIDACION"]
        excluidos = {p.clasificador_personal or "2.6.2.3.99.3"}
        codigos_set = set(codigos) | excluidos
        result = [(c, base.get(c, c)) for c in codigos]
        for c, n in base.items():
            if c not in codigos_set:
                result.append((c, n))
        return result

    def cls_nombre(p, code):
        """Nombre legible de un clasificador (usa los configurados en la cabecera)."""
        if not code:
            return ""
        base = clasificadores_proyecto()
        if code in base:
            return base[code]
        return CLASIFICADORES.get(code, code)

    @app.before_request
    def verificar_login():
        ep = request.endpoint or ""
        if ep in ("login", "logout", "static", "robots", "sitemap",
                  "api_version", "api_actualizacion"):
            return None
        # Cierre de sesión por inactividad (respaldo al temporizador del navegador).
        ahora = time.time()
        ultimo = session.get("_ultimo_acceso")
        if session.get("usuario_id"):
            if ultimo is not None and ahora - ultimo > 15 * 60:
                session.clear()
                flash("Su sesión se cerró por inactividad (15 minutos).", "info")
                if request.headers.get("X-Modal"):
                    return ("Debe iniciar sesión.<script>setTimeout(function(){location.reload()},800)</script>",
                            401)
                return redirect(url_for("login"))
            session["_ultimo_acceso"] = ahora
        if not session.get("usuario_id"):
            if request.headers.get("X-Modal"):
                return ("Debe iniciar sesión.<script>setTimeout(function(){location.reload()},800)</script>",
                        401)
            return redirect(url_for("login", next=request.path))
        u = usuario_actual()
        if not u:
            session.clear()
            if request.headers.get("X-Modal"):
                return ("Debe iniciar sesión.<script>setTimeout(function(){location.reload()},800)</script>",
                        401)
            return redirect(url_for("login", next=request.path))
        es_super = u.rol == ROL_SUPER
        if ep in ("suscripcion_vencida", "licencia_subir", "licencia_form",
                  "licencia_generar", "suscripcion_licencia_eliminar"):
            return None
        # Bloqueo por suscripción vencida o pausada: todos excepto el Super Usuario.
        if not es_super and not suscripcion_vigente(_dueno_suscripcion(u)):
            if request.headers.get("X-Modal"):
                return ("Suscripción vencida.<script>setTimeout(function(){location.href='" +
                        url_for("suscripcion_vencida") + "'},800)</script>", 401)
            return redirect(url_for("suscripcion_vencida"))
        # El Super Usuario gestiona cuentas y licencia; no tiene datos de
        # proyecto propios (esos viven en la base de cada Administrador).
        if es_super:
            if ep == "dashboard":
                return redirect(url_for("usuarios"))
            if ep not in ("usuarios", "usuario_nuevo", "usuario_editar",
                          "usuario_eliminar", "usuario_cambiar_clave",
                          "forzar_clave", "respaldo", "suscripcion",
                          "suscripcion_renovar", "suscripcion_pausar",
                          "suscripcion_licencia_eliminar",
                          "suscripcion_exportar_usuarios",
                          "suscripcion_importar_usuarios",
                          "aplicar_actualizacion", "api_actualizacion", "publicar_nueva_version",
                          "progreso_publicacion", "progreso_actualizacion", "reportar_bug"):
                flash("La cuenta principal gestiona cuentas y licencia; "
                      "esta sección corresponde a los datos de un proyecto.",
                      "error")
                return redirect(url_for("usuarios"))
            return None
        req = permiso_requerido(ep)
        if req is None:
            return None
        if u.rol == "Administrador":
            if req == "__super__":
                flash("No tiene permisos para gestionar la suscripción.", "error")
                return redirect(home_usuario(u))
            return None
        if req in ("__admin__", "__super__"):
            flash("No tiene permisos para acceder a esta sección.", "error")
            return redirect(home_usuario(u))
        if req not in u.permiso_lista:
            if request.headers.get("X-Modal"):
                return ("No tiene acceso a esta sección.<script>setTimeout(function(){location.reload()},800)</script>",
                        401)
            flash("No tiene acceso autorizado a esta sección.", "error")
            return redirect(home_usuario(u))
        return None

    def admin_requerido(f):
        @wraps(f)
        def envuelto(*args, **kwargs):
            if not session.get("usuario_id"):
                return redirect(url_for("login", next=request.path))
            u = usuario_actual()
            if not u or u.rol not in ROLES_TOTALES:
                flash("No tiene permisos para acceder a la gestión de usuarios.", "error")
                return redirect(url_for("dashboard"))
            return f(*args, **kwargs)
        return envuelto

    def super_requerido(f):
        @wraps(f)
        def envuelto(*args, **kwargs):
            if not session.get("usuario_id"):
                return redirect(url_for("login", next=request.path))
            u = usuario_actual()
            if not u or u.rol != ROL_SUPER:
                flash("No tiene permisos para acceder a esta opción.", "error")
                return redirect(url_for("dashboard"))
            return f(*args, **kwargs)
        return envuelto

    # ------------------------- ACCESO (LOGIN) --------------------------
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if session.get("usuario_id"):
            return redirect(home_usuario(usuario_actual()))
        error = None
        if request.method == "POST":
            nombre = request.form.get("usuario", "").strip()
            clave = request.form.get("clave", "")
            # CN-007: limite de intentos por IP + usuario.
            ip = request.remote_addr or ""
            k = (ip, nombre.lower())
            ahora = time.time()
            _intentos_login.setdefault(k, []).append(ahora)
            _intentos_login[k] = [t for t in _intentos_login[k]
                                  if ahora - t < _LOGIN_VENTANA]
            if len(_intentos_login[k]) > _LOGIN_MAX:
                error = ("Demasiados intentos de ingreso. Espere unos minutos "
                         "e intente de nuevo.")
            else:
                usr = None
                tid = None
                # Las cuentas de Super Usuario y Administrador viven en la maestra.
                maestro = (_bd.master_session.query(Usuario)
                           .filter(Usuario.usuario == nombre).first())
                coincide = bool(maestro and maestro.activo
                                and seguridad.verificar_clave(maestro.clave, clave))
                if coincide and maestro.rol != "Usuario":
                    usr = maestro
                    # El Administrador entra con su propia base de proyecto.
                    if usr.rol == "Administrador":
                        tid = usr.id
                else:
                    # Los operadores (rol Usuario) viven en la base de su
                    # Administrador: se busca en cada una de ellas aunque exista
                    # una copia antigua/huérfana en la maestra.
                    en_tenant = False
                    for adm in (_bd.master_session.query(Usuario)
                                .filter(Usuario.rol == "Administrador").all()):
                        op = _buscar_operador(adm.id, nombre)
                        if not op:
                            continue
                        en_tenant = True
                        if op.activo and seguridad.verificar_clave(op.clave, clave):
                            usr, tid = op, adm.id
                            break
                    # Operador huérfano en la maestra: se mantiene la sesión sin
                    # tenant para que no consulte tablas inexistentes; la página
                    # de suscripción informa la situación sin 500.
                    if usr is None and coincide and not en_tenant:
                        usr = maestro
                if usr:
                    _intentos_login.pop(k, None)
                    if tid:
                        ensure_tenant(tid)
                        session["tenant"] = tid
                    session["usuario_id"] = usr.id
                    session["usuario_nombre"] = usr.nombres or usr.usuario
                    session["usuario_rol"] = usr.rol
                    if not tid and usr.rol != ROL_SUPER and not (getattr(usr, "uuid_equipo", "") or "").strip():
                        uuid_pc = obtener_uuid_equipo()
                        if uuid_pc:
                            ms_u = _bd.master_session.get(Usuario, usr.id)
                            if ms_u:
                                ms_u.uuid_equipo = uuid_pc
                                _bd.master_session.commit()
                    # CN-002: obligar al cambio de la contraseña por defecto
                    # también en el Super Usuario si todavía la conserva.
                    if getattr(usr, "debe_cambiar_clave", False):
                        session["debe_cambiar_clave"] = True
                        return redirect(url_for("forzar_clave"))
                    session.pop("debe_cambiar_clave", None)
                    return redirect(home_usuario(usr))
                error = "Usuario o contraseña incorrectos."
        return render_template("login.html", error=error)

    @app.route("/logout")
    def logout():
        session.clear()
        flash("Sesión cerrada correctamente.", "success")
        return redirect(url_for("login"))

    # ------------------------- GESTION DE USUARIOS ----------------------
    @app.route("/usuarios")
    @admin_requerido
    def usuarios():
        orden = {ROL_SUPER: 0, "Administrador": 1}
        actor = usuario_actual()
        es_super = bool(actor and actor.rol == ROL_SUPER)
        if es_super:
            # El Super usa la base maestra (no tiene tenant): ve todas las
            # cuentas de Administrador y la cuenta principal.
            lista = sorted(Usuario.query.all(),
                           key=lambda u: (orden.get(u.rol, 2), u.usuario.lower()))
        else:
            # Un Administrador gestiona su propia cuenta (vive en la maestra)
            # y a sus operadores (rol Usuario, que viven en su propia base).
            operadores = sorted(
                (u for u in Usuario.query.all() if u.rol == "Usuario"),
                key=lambda u: u.usuario.lower())
            lista = operadores
            propio = _bd.master_session.get(Usuario, actor.id) if actor else None
            if propio is not None:
                lista.append(propio)
            lista.sort(key=lambda u: (u.rol != "Administrador", u.usuario.lower()))
        return render_template("usuarios.html", usuarios=lista,
                               labels=dict(PERMISOS_SECCIONES),
                               total=len(lista),
                               admins=sum(1 for u in lista if u.rol == "Administrador"),
                               activos=sum(1 for u in lista if u.activo),
                               es_super=es_super)

    @app.route("/usuarios/nuevo", methods=["GET", "POST"])
    @admin_requerido
    def usuario_nuevo():
        es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
        actor = usuario_actual()
        es_super = bool(actor and actor.rol == ROL_SUPER)
        error = None
        if request.method == "POST":
            nombre = request.form.get("usuario", "").strip()
            clave = request.form.get("clave", "")
            rol = request.form.get("rol", "Usuario")
            if not nombre:
                error = "Debe indicar el nombre de usuario."
            elif not clave:
                error = "Debe indicar una contraseña."
            elif len(clave) < 8:
                error = "La contraseña debe tener al menos 8 caracteres."
            elif rol == ROL_SUPER and not es_super:
                error = "No tiene permisos para crear cuentas con ese rol."
            elif rol == "Administrador" and not es_super:
                error = "No tiene permisos para crear usuarios Administradores."
            elif rol == "Usuario" and es_super:
                # Los operadores viven en la base de su Administrador. Crearlos
                # desde la maestra deja una cuenta sin base de proyecto y al
                # ingresar se produce un error al consultar 'proyecto'.
                error = ("Los operadores (rol Usuario) se crean desde la cuenta "
                         "del Administrador. Seleccione 'Administrador' para "
                         "una nueva obra o ingrese con esa cuenta.")
            elif Usuario.query.filter(Usuario.usuario == nombre).first():
                error = f"El usuario '{nombre}' ya existe."
            else:
                opt_licencia = request.form.get("licencia", "nueva")
                nu = Usuario(
                    usuario=nombre,
                    clave=seguridad.hash_clave(clave),
                    nombres=request.form.get("nombres", "").strip(),
                    rol=rol,
                    activo=bool(request.form.get("activo")),
                    permisos=json.dumps(_permisos_guardados(rol, request.form)))
                # Un Administrador nuevo inicia sin licencia (debe comprarla),
                # salvo que el super elija mantener la licencia actual.
                if es_super and rol == "Administrador" and opt_licencia != "mantener":
                    nu.susc_activa = False
                db.session.add(nu)
                db.session.flush()
                nuevo_id = nu.id
                db.session.commit()
                try:
                    crear_respaldo(
                        f".usuario_nuevo_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db")
                except Exception:
                    logging.getLogger("respaldo").warning(
                        "No se pudo crear respaldo al crear usuario", exc_info=True)
                if es_super and rol == "Administrador":
                    # Cada Administrador tiene su propia base, que nace vacía.
                    ensure_tenant(nuevo_id)
                    # Respaldo cifrado portable de usuarios en instance/
                    # (excluido del control de versiones). Ya no se publica en
                    # GitHub: se entrega al cliente desde Suscripción.
                    try:
                        blob = cifrar_usuarios()
                        with open(_ruta_archivo_usuarios(), "wb") as fh:
                            fh.write(blob)
                    except Exception:
                        logging.getLogger("respaldo").warning(
                            "No se pudo respaldar los usuarios cifrados",
                            exc_info=True)
                    if opt_licencia == "mantener":
                        flash(f"Usuario '{nombre}' creado como Administrador. "
                              f"Mantiene la licencia actual y su proyecto "
                              f"comienza en cero.", "success")
                    else:
                        flash(f"Usuario '{nombre}' creado como Administrador. "
                              f"Su proyecto comienza en cero y no afecta a los "
                              f"demás administradores. Debe adquirir su "
                              f"licencia para ingresar.", "success")
                else:
                    flash(f"Usuario '{nombre}' creado.", "success")
                return redirect(url_for("usuarios"))
        u = Usuario()
        # El Super Usuario crea obras (Administradores); los operadores se
        # gestionan dentro de la cuenta de cada Administrador.
        if es_super:
            u.rol = "Administrador"
        status = 400 if (es_modal and error) else 200
        return render_template("_usuario_form.html", u=u, es_edicion=False,
                               permisos_opciones=PERMISOS_SECCIONES, error=error,
                               es_super=es_super), status

    @app.route("/usuarios/editar/<int:uid>", methods=["GET", "POST"])
    @admin_requerido
    def usuario_editar(uid):
        es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
        actor = usuario_actual()
        es_super = bool(actor and actor.rol == ROL_SUPER)
        u, S = _resolver_usuario(uid)
        if not u:
            abort(404)
        # La cuenta principal solo la administra su propio responsable.
        if u.rol == ROL_SUPER and not es_super:
            flash("No tiene permisos para modificar esa cuenta.", "error")
            return redirect(url_for("usuarios"))
        # El Administrador no modifica cuentas de otro Administrador (excepto la
        # propia cuenta: el administrador puede corregir sus datos/contraseña).
        if u.rol == "Administrador" and not es_super \
                and not _es_cuenta_propia(u):
            flash("No tiene permisos para modificar cuentas de Administrador.",
                  "error")
            return redirect(url_for("usuarios"))
        error = None
        if request.method == "POST":
            nombre = request.form.get("usuario", "").strip()
            nuevo_rol = request.form.get("rol", "Usuario")
            # La cuenta principal conserva siempre su rol (no se ofrece en el
            # formulario de rol).
            if u.rol == ROL_SUPER and _es_cuenta_propia(u):
                nuevo_rol = ROL_SUPER
            if not nombre:
                error = "Debe indicar el nombre de usuario."
            elif nuevo_rol == ROL_SUPER and not es_super:
                error = "No tiene permisos para asignar ese rol."
            elif (nuevo_rol == "Administrador" and not es_super
                    and u.rol != "Administrador"):
                error = "No tiene permisos para asignar ese rol."
            elif (_es_cuenta_propia(u) and u.rol == "Administrador"
                    and nuevo_rol != "Administrador" and not es_super):
                error = "No puede quitarse el rol de Administrador a sí mismo."
            else:
                otro = S.query(Usuario).filter(Usuario.usuario == nombre,
                                               Usuario.id != uid).first()
                if otro:
                    error = f"El usuario '{nombre}' ya existe."
                elif (_es_cuenta_propia(u)
                        and not bool(request.form.get("activo"))):
                    error = "No puede desactivar su propio usuario."
                elif (request.form.get("clave", "")
                        and len(request.form.get("clave", "")) < 6):
                    error = "La contraseña debe tener al menos 6 caracteres."
                elif (_es_cuenta_propia(u) and u.rol == ROL_SUPER
                        and nuevo_rol != ROL_SUPER):
                    error = "No puede quitarse su propio rol."
                else:
                    u.usuario = nombre
                    u.nombres = request.form.get("nombres", "").strip()
                    u.rol = nuevo_rol
                    u.activo = bool(request.form.get("activo"))
                    u.permisos = json.dumps(
                        _permisos_guardados(u.rol, request.form))
                    clave = request.form.get("clave", "")
                    if clave:
                        u.clave = seguridad.hash_clave(clave)
                        if getattr(u, "debe_cambiar_clave", False):
                            u.debe_cambiar_clave = False
                    S.commit()
                    try:
                        crear_respaldo(
                            f".usuario_editar_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db")
                    except Exception:
                        logging.getLogger("respaldo").warning(
                            "No se pudo crear respaldo al editar usuario", exc_info=True)
                    if es_super and nuevo_rol == "Administrador":
                        ensure_tenant(u.id)
                    if _es_cuenta_propia(u):
                        session["usuario_nombre"] = u.nombres or u.usuario
                        session["usuario_rol"] = u.rol
                    if (es_super and u.rol == "Administrador"
                            and request.form.get("limpiar_datos") == "1"):
                        try:
                            respaldo = _limpiar_datos_proyecto(u.id)
                            flash(f"Usuario actualizado. Proyecto del administrador "
                                  f"reiniciado en cero. Respaldo automático en "
                                  f"'Respaldo BD/{os.path.basename(respaldo)}'.",
                                  "success")
                        except Exception as e:
                            flash(f"Usuario actualizado, pero no se pudo reiniciar "
                                  f"el proyecto: {e}", "error")
                    else:
                        flash("Usuario actualizado.", "success")
                    return redirect(url_for("usuarios"))
        status = 400 if (es_modal and error) else 200
        return render_template("_usuario_form.html", u=u, es_edicion=True,
                               permisos_opciones=PERMISOS_SECCIONES, error=error,
                               es_super=es_super, es_cuenta_propia=_es_cuenta_propia(u),
                               hay_datos=bool(es_super and u.rol == "Administrador"
                                              and _hay_datos_proyecto(uid))), status

    @app.route("/usuarios/cambiar-clave/<int:uid>", methods=["GET", "POST"])
    @admin_requerido
    def usuario_cambiar_clave(uid):
        es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
        actor = usuario_actual()
        es_super = bool(actor and actor.rol == ROL_SUPER)
        # La cuenta de un Administrador (y la principal) vive en la base
        # maestra; la de un operador (rol Usuario) vive en la base del
        # Administrador que lo gestiona. El Super y un Administrator sobre su
        # propia cuenta trabajan sobre la maestra; el resto sobre el tenant.
        es_propia = bool(session.get("usuario_id") == uid
                         and session.get("usuario_rol") == "Administrador")
        S = _bd.master_session if (es_super or es_propia) else db.session
        u = S.get(Usuario, uid)
        if not u:
            abort(404)
        # Permisos: el Super cambia la clave de los Administradores y de la
        # cuenta principal; el Administrador solo de su propia cuenta o de los
        # operadores (rol Usuario) de su propia base.
        if not es_super and not _es_cuenta_propia(u) \
                and u.rol in ("Administrador", ROL_SUPER):
            flash("No tiene permisos para cambiar la contraseña de esa cuenta.",
                  "error")
            return redirect(url_for("usuarios"))
        error = None
        if request.method == "POST":
            clave = request.form.get("clave", "")
            clave2 = request.form.get("clave2", "")
            if not clave:
                error = "Debe indicar la nueva contraseña."
            elif len(clave) < 8:
                error = "La contraseña debe tener al menos 8 caracteres."
            elif clave != clave2:
                error = "Las contraseñas no coinciden."
            else:
                u.clave = seguridad.hash_clave(clave)
                # CN-002: al cambiar la clave se desactiva el cambio forzado.
                if getattr(u, "debe_cambiar_clave", False):
                    u.debe_cambiar_clave = False
                S.commit()
                if session.get("usuario_id") == u.id:
                    session.pop("debe_cambiar_clave", None)
                try:
                    crear_respaldo(
                        f".cambiar_clave_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db")
                except Exception:
                    logging.getLogger("respaldo").warning(
                        "No se pudo crear respaldo al cambiar contraseña",
                        exc_info=True)
                flash(f"Contraseña de '{u.usuario}' actualizada.", "success")
                return redirect(url_for("usuarios"))
        status = 400 if (es_modal and error) else 200
        return render_template("_cambiar_clave.html", u=u, error=error), status

    @app.route("/forzar-clave", methods=["GET", "POST"])
    def forzar_clave():
        """CN-002: pagina obligatoria para reemplazar una contrasena por
        defecto. El resto de rutas queda bloqueado por before_request
        (_exigir_cambio_clave) mientras la sesión tenga esta bandera."""
        u = usuario_actual()
        if not u:
            return redirect(url_for("login"))
        if not session.get("debe_cambiar_clave"):
            return redirect(home_usuario(u))
        error = None
        if request.method == "POST":
            clave = request.form.get("clave", "")
            clave2 = request.form.get("clave2", "")
            if not clave:
                error = "Debe indicar la nueva contraseña."
            elif len(clave) < 8:
                error = "La contraseña debe tener al menos 8 caracteres."
            elif clave != clave2:
                error = "Las contraseñas no coinciden."
            else:
                S = (_bd.master_session if u.rol in ("Administrador", ROL_SUPER)
                     else db.session)
                usr = S.get(Usuario, u.id)
                usr.clave = seguridad.hash_clave(clave)
                if getattr(usr, "debe_cambiar_clave", False):
                    usr.debe_cambiar_clave = False
                S.commit()
                session.pop("debe_cambiar_clave", None)
                flash("Contraseña actualizada correctamente.", "success")
                return redirect(home_usuario(usr))
        return render_template("_forzar_clave.html", error=error), \
            (400 if error else 200)

    @app.route("/usuarios/eliminar/<int:uid>", methods=["POST"])
    @admin_requerido
    def usuario_eliminar(uid):
        actor = usuario_actual()
        es_super = bool(actor and actor.rol == ROL_SUPER)
        u, S = _resolver_usuario(uid)
        if not u:
            flash("Usuario no encontrado.", "error")
        elif _es_cuenta_propia(u):
            flash("No puede eliminar su propio usuario.", "error")
        elif u.rol == ROL_SUPER and not es_super:
            flash("No tiene permisos para eliminar esa cuenta.", "error")
        elif u.rol == "Administrador" and not es_super:
            flash("No tiene permisos para eliminar esa cuenta.", "error")
        else:
            admins = Usuario.query.filter(Usuario.rol == "Administrador",
                                          Usuario.activo == True).count()
            # La protección del "último administrador" aplica solo al Administrador:
            # la cuenta principal puede eliminar administradores sin restricciones.
            if (not es_super and u.rol == "Administrador" and u.activo
                    and admins <= 1):
                flash("No puede eliminar el último administrador activo.", "error")
            else:
                borrado_bd = False
                nombre_usuario = u.usuario
                if es_super and u.rol == "Administrador":
                    # Libera el motor y elimina la base propia del Administrador
                    # (con respaldo previo) para no dejar datos huerfanos.
                    dispose_tenant(u.id)
                    ruta_ten = tenant_path(u.id)
                    if os.path.exists(ruta_ten):
                        crear_respaldo(
                            f"admin_{u.usuario}_"
                            f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.db",
                            db_path=ruta_ten)
                        borrado_bd = True
                    shutil.rmtree(os.path.dirname(ruta_ten), ignore_errors=True)
                # 'u' proviene de _resolver_usuario y ya está adjunto a S;
                # borrarlo desde db.session provoca InvalidRequestError.
                S.delete(u)
                S.commit()
                flash(f"Usuario '{nombre_usuario}' eliminado."
                      + (" Su base de datos fue respaldada y eliminada."
                         if borrado_bd else ""), "success")
        return redirect(url_for("usuarios"))

    # ------------------------- SUSCRIPCION -----------------------------
    @app.route("/suscripcion")
    @super_requerido
    def suscripcion():
        s = get_suscripcion()
        historial = (SuscripcionHistorial.query
                     .order_by(SuscripcionHistorial.fecha_registro.desc())
                     .limit(50).all())
        admins = (_bd.master_session.query(Usuario)
                  .filter(Usuario.rol != ROL_SUPER)
                  .order_by(Usuario.usuario).all())
        # Días restantes de licencia por usuario: usa la
        # licencia propia del usuario; si no la tiene, deriva de la global.
        hoy = date.today()
        dias_por_admin = []
        todos = admins
        for a in todos:
            if a.susc_activa is not None and a.susc_fin:
                rest = (a.susc_fin - hoy).days
                propia = True
            else:
                base = s
                rest = (base.fecha_fin - hoy).days if (base and base.fecha_fin) else 0
                propia = False
            dias_por_admin.append({
                "usuario": a.usuario,
                "nombres": a.nombres or "",
                "activo": bool(a.activo),
                "plan": a.susc_plan or "",
                "dias": rest,
                "propia": propia,
            })
        return render_template("suscripcion.html", s=s, historial=historial,
                               PLANES=PLANES_SUSCRIPCION, admins=admins,
                               dias_por_admin=dias_por_admin,
                               uuid_local=obtener_uuid_equipo())

    @app.route("/suscripcion/renovar", methods=["POST"])
    @super_requerido
    def suscripcion_renovar():
        s = get_suscripcion()
        if not s:
            s = Suscripcion(plan="Mensual")
            db.session.add(s)
        plan = request.form.get("plan", "Mensual")
        if plan not in PLANES_SUSCRIPCION:
            plan = "Mensual"
        nota = request.form.get("nota", "").strip()
        hoy = date.today()
        # Si la suscripción sigue vigente, la renovación se encadena desde su
        # fecha de fin actual; si venció, se inicia desde hoy.
        base = s.fecha_fin if (s.fecha_fin and s.fecha_fin >= hoy) else hoy
        fin = sumar_meses(base, PLANES_SUSCRIPCION[plan])
        s.plan = plan
        s.fecha_inicio = base
        s.fecha_fin = fin
        s.activa = True
        actor = usuario_actual()
        db.session.add(SuscripcionHistorial(
            plan=plan, fecha_inicio=base, fecha_fin=fin,
            usuario=(actor.nombres or actor.usuario) if actor else "",
            nota=nota, accion="Renovación"))
        db.session.commit()
        flash(f"Suscripción {plan} vigente hasta el {fin.strftime('%d/%m/%Y')}.",
              "success")
        return redirect(url_for("suscripcion"))

    @app.route("/suscripcion/pausar", methods=["POST"])
    @super_requerido
    def suscripcion_pausar():
        s = get_suscripcion()
        if s:
            s.activa = not s.activa
            actor = usuario_actual()
            db.session.add(SuscripcionHistorial(
                plan=s.plan, fecha_inicio=s.fecha_inicio, fecha_fin=s.fecha_fin,
                usuario=(actor.nombres or actor.usuario) if actor else "",
                nota="", accion="Pausada" if not s.activa else "Reactivada"))
            db.session.commit()
            flash("Suscripción pausada: el aplicativo quedó bloqueado." if not s.activa
                  else "Suscripción reactivada.", "success")
        return redirect(url_for("suscripcion"))

    @app.route("/suscripcion/licencia/eliminar", methods=["POST"])
    @super_requerido
    def suscripcion_licencia_eliminar():
        """Quita la licencia propia del Administrador seleccionado.

        No toca la suscripción global ni al usuario: deja sus campos de
        licencia en NULL para que pase a heredar la licencia global y pueda
        recibir una licencia nueva. El código usado anteriormente conserva su
        registro de uso único estricto.
        """
        uid = request.form.get("usuario_id", type=int)
        ms = _bd.master_session
        admin = ms.get(Usuario, uid) if uid else None
        if not admin or admin.rol == ROL_SUPER:
            flash("Seleccione un usuario válido.", "error")
            return redirect(url_for("suscripcion"))

        plan_anterior = admin.susc_plan or ""
        inicio_anterior = admin.susc_inicio
        fin_anterior = admin.susc_fin
        tenia_propia = admin.susc_activa is not None
        admin.susc_plan = None
        admin.susc_inicio = None
        admin.susc_fin = None
        admin.susc_activa = None

        actor = usuario_actual()
        ms.add(SuscripcionHistorial(
            plan=plan_anterior,
            fecha_inicio=inicio_anterior,
            fecha_fin=fin_anterior,
            usuario=(actor.nombres or actor.usuario) if actor else "",
            nota=(f"Licencia propia eliminada para {admin.usuario}. "
                  "El usuario pasa a heredar la licencia global."),
            accion="Licencia eliminada"))
        ms.commit()
        if tenia_propia:
            flash(f"Licencia propia de {admin.usuario} eliminada. Ahora puede "
                  "generar y aplicar una licencia nueva para ese usuario.",
                  "success")
        else:
            flash(f"{admin.usuario} no tenía licencia propia: usaba la licencia "
                  "global. No hubo cambios.", "success")
        return redirect(url_for("suscripcion"))

    @app.route("/suscripcion/exportar-usuarios", methods=["POST"])
    @super_requerido
    def suscripcion_exportar_usuarios():
        """Exporta un archivo cifrado (portable) con los datos y la licencia de
        todos los Administradores. El Super lo envía al cliente (WhatsApp/email)
        y, al importarlo, actualiza la licencia de cada usuario."""
        blob = cifrar_usuarios()
        # Deja también la copia cifrada en instance/ (excluida de Git), nunca
        # en la raíz del repositorio.
        try:
            with open(_ruta_archivo_usuarios(), "wb") as fh:
                fh.write(blob)
        except Exception:
            logging.getLogger("respaldo").warning(
                "No se pudo guardar la copia local de usuarios cifrados",
                exc_info=True)
        buf = io.BytesIO(blob)
        buf.seek(0)
        nombre = "usuarios_cifrados_%s.lic" % datetime.now().strftime("%Y%m%d_%H%M%S")
        return send_file(buf, as_attachment=True, download_name=nombre,
                         mimetype="application/octet-stream")

    @app.route("/suscripcion/importar-usuarios", methods=["POST"])
    @super_requerido
    def suscripcion_importar_usuarios():
        """Importa un archivo cifrado de usuarios (generado con 'Exportar
        usuarios' o enviado por el cliente) y actualiza la licencia/datos de
        cada Administrador en la base maestra."""
        arch = request.files.get("archivo")
        if not arch or not arch.filename:
            flash("Seleccione el archivo cifrado de usuarios.", "error")
            return redirect(url_for("suscripcion"))
        blob = arch.read()
        d = descifrar_usuarios(blob)
        if d is None:
            flash("El archivo no es válido, está alterado o no fue generado "
                  "por el aplicativo.", "error")
            return redirect(url_for("suscripcion"))
        datos = d.get("usuarios") or []
        resumen = _aplicar_usuarios_importados(datos)
        # Refresca la copia local del archivo con la versión importada.
        try:
            with open(_ruta_archivo_usuarios(), "wb") as fh:
                fh.write(blob)
        except Exception:
            pass
        creados = resumen.get("aplicados", 0)
        actualizados = resumen.get("actualizados", 0)
        existian = resumen.get("ya_existian", 0)
        respaldos_bd = resumen.get("respaldos_bd", 0)
        partes = []
        if creados:
            partes.append(("%d administrador importado" if creados == 1
                           else "%d administradores importados") % creados)
        if actualizados:
            partes.append(("%d actualizado (UUID)" if actualizados == 1
                           else "%d actualizados (UUID)") % actualizados)
        if existian:
            partes.append(f"{existian} ya existía(n)")
        if respaldos_bd:
            partes.append(f"{respaldos_bd} respaldo(s) de BD guardado(s) en respaldos_soporte")
        if partes:
            flash("Importación completada: " + ", ".join(partes) + ".", "success")
        else:
            flash("No se encontraron administradores en el archivo importado.", "warning")
        return redirect(url_for("suscripcion"))

    @app.route("/suscripcion/exportar-mis-datos", methods=["POST"])
    @admin_requerido
    def suscripcion_exportar_mis_datos():
        """El Administrador (cliente) exporta sus propios datos y licencia en un
        archivo cifrado para enviarlo al soporte (WhatsApp/email). La central lo
        importa con 'Importar usuarios'."""
        actor = usuario_actual()
        if not actor or actor.rol != "Administrador":
            flash("Esta opción corresponde al Administrador del proyecto.",
                  "error")
            return redirect(url_for("dashboard"))
        ms_actor = _bd.master_session.get(Usuario, actor.id) or actor
        uuid_pc = obtener_uuid_equipo()
        if uuid_pc and (getattr(ms_actor, "uuid_equipo", "") or "") != uuid_pc:
            ms_actor.uuid_equipo = uuid_pc
            _bd.master_session.commit()
        blob = cifrar_usuarios([ms_actor])
        buf = io.BytesIO(blob)
        buf.seek(0)
        nombre = ("usuarios_cifrados_%s_%s.lic"
                  % (actor.usuario, datetime.now().strftime("%Y%m%d_%H%M%S")))
        return send_file(buf, as_attachment=True, download_name=nombre,
                         mimetype="application/octet-stream")

    @app.route("/suscripcion/vencida")
    def suscripcion_vencida():
        u = usuario_actual()
        dueno = _dueno_suscripcion(u)
        s = suscripcion_usuario(dueno)
        return render_template("suscripcion_vencida.html", s=s,
                               es_super=bool(u and u.rol == ROL_SUPER),
                               admin_usuario=(dueno.usuario if dueno else ""),
                               admin_nombres=(dueno.nombres if dueno else ""),
                               uuid_equipo=obtener_uuid_equipo())

    @app.route("/licencia/generar", methods=["POST"])
    @super_requerido
    def licencia_generar():
        """Genera un codigo alfanumerico XXXXX-XXXXX-XXXXX-XXXXX-XXXXX para el
        plan, el usuario (Administrador) y el UUID del computador indicado.

        El codigo queda vinculado al usuario titular y a ESE equipo: solo se
        activa una vez y solo si el UUID coincide. Las peticiones AJAX (la
        pantalla de suscripcion) reciben JSON para mostrar el codigo inline;
        el render independiente se conserva solo como respaldo sin JS.
        """
        es_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

        def rechazar(mensaje):
            if es_ajax:
                return jsonify(ok=False, error=mensaje), 400
            flash(mensaje, "error")
            return redirect(url_for("suscripcion"))

        plan = request.form.get("plan", "Mensual")
        if plan not in PLANES_SUSCRIPCION:
            plan = "Mensual"
        uid = request.form.get("usuario_id", type=int)
        titular = (_bd.master_session.get(Usuario, uid)
                   if uid else None)
        if not titular or titular.rol == ROL_SUPER:
            return rechazar("Seleccione el usuario para la licencia.")
        uuid_equipo = normalizar_uuid(request.form.get("uuid_equipo", ""))
        if not uuid_equipo:
            return rechazar("Ingrese el UUID del computador destino "
                            "(XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX).")
        codigo = generar_codigo_licencia(plan, titular.usuario, uuid_equipo)
        if es_ajax:
            return jsonify(ok=True, codigo=codigo, plan=plan,
                           titular=titular.usuario,
                           nombres=titular.nombres or "",
                           uuid_equipo=uuid_equipo)
        return render_template(
            "licencia_generada.html", codigo=codigo, plan=plan,
            titular=titular, uuid_equipo=uuid_equipo)

    @app.route("/licencia/subir", methods=["POST"])
    def licencia_subir():
        """El cliente ingresa el codigo alfanumerico para renovar la suscripción."""
        codigo = request.form.get("licencia", "").strip()
        if not codigo:
            flash("Ingrese el código de licencia que le fue entregado.", "error")
            return redirect(url_for("suscripcion_vencida"))
        s = _validar_codigo(codigo, usuario_actual())
        if s is None or s.get("error"):
            flash((s or {}).get("error") or "El código de licencia no es válido.",
                  "error")
            return redirect(url_for("suscripcion_vencida"))
        plan = s["plan"]
        hoy = date.today()
        if s["fecha_inicio"] and s["fecha_inicio"] > hoy:
            dias_rest = (s["fecha_inicio"] - hoy).days
            flash(f"Suscripción ampliada por licencia ({plan}): se sumaron "
                  f"{dias_rest} días restantes más el período de la licencia. "
                  f"Nueva vigencia hasta el {s['fecha_fin'].strftime('%d/%m/%Y')}.",
                  "success")
        else:
            flash(f"Suscripción renovada por licencia ({plan}): nueva vigencia "
                  f"hasta el {s['fecha_fin'].strftime('%d/%m/%Y')}.", "success")
        return redirect(url_for("dashboard"))

    @app.route("/licencia/form")
    def licencia_form():
        """Formulario de ingreso de codigo (usado en el modal 'Ampliar licencia')."""
        return render_template("_licencia_form.html")

    @app.route("/")
    def dashboard():
        u = usuario_actual()
        if u and u.rol == ROL_SUPER:
            return redirect(url_for("usuarios"))
        p = get_proyecto()
        k = kpis()
        num_anios = p.num_anios_anteriores if p.num_anios_anteriores is not None else 3
        por_mes = ejecucion_por_mes(p.anio)
        por_comp = ejecucion_por_componente(p.anio)
        recientes = (Gasto.query.order_by(Gasto.id.desc()).limit(8).all())
        return render_template(
            "dashboard.html", p=p, k=k, MESES=MESES, por_mes=por_mes,
            por_comp=por_comp, recientes=recientes, num_anios=num_anios,
            fe06_resumen=fe06_resumen(fe06_rows()))

    # ------------------------- CABECERA -------------------------------
    @app.route("/cabecera", methods=["GET", "POST"])
    def cabecera():
        p = get_proyecto()
        if request.method == "POST":
            for campo in ["nombre", "cui", "meta", "distrito", "provincia", "departamento",
                          "entidad", "unidad_ejecutora", "aprobacion", "rubro", "fuente",
                          "residente", "supervisor", "asistente",
                           "responsable_almacen",
                           "n_resolucion_adicional", "cip_supervisor", "cip_residente",
                           "colegiatura_admin", "dni_responsable_almacen",
                           "asistente_tecnico", "dni_cip_asistente",
                           "localidad", "viabilidad", "horizonte", "sector", "pliego",
                           "categoria_presupuestal", "programa_presupuestal",
                           "categoria_gasto", "grupo_generico"]:
                setattr(p, campo, request.form.get(campo, "").strip().upper())
            mont_amp = monto_form(request.form.get("monto_ampliacion"))
            if mont_amp is not None:
                p.monto_ampliacion = mont_amp
            # Guardar presupuesto desglosado (et y pim) por componente/detalle.
            # Solo se tocan las filas presentes en el formulario y se toleran
            # separadores de miles, para no poner en cero el presupuesto cuando
            # el formulario se envía sin re-normalizar los montos (p. ej. sin JS).
            for i, (comp, det) in enumerate(PRESUPUESTO_DETALLE):
                et_key = 'pres_et_%d' % i
                pim_key = 'pres_pim_%d' % i
                if et_key not in request.form and pim_key not in request.form:
                    continue
                et_val = monto_form(request.form.get(et_key))
                pim_val = monto_form(request.form.get(pim_key))
                cfg = Presupuesto.query.filter_by(componente=comp, detalle=det).first()
                if cfg:
                    if et_val is not None:
                        cfg.et = et_val
                    if pim_val is not None:
                        cfg.pim2026 = pim_val
                else:
                    clasif = detalle_clasificador(det)
                    db.session.add(Presupuesto(componente=comp, clasificador=clasif,
                                               detalle=det,
                                               et=et_val if et_val is not None else 0.0,
                                               pim2026=pim_val if pim_val is not None else 0.0))
            db.session.flush()
            # Parsear clasificadores extras desde el formulario primero
            extras = []
            i = 0
            while True:
                cod = request.form.get(f"extra_codigo_{i}", "").strip().upper()
                nom = request.form.get(f"extra_nombre_{i}", "").strip().upper()
                comp = request.form.get(f"extra_componente_{i}", "Costo Directo").strip()
                if cod and nom:
                    extras.append({"codigo": cod, "nombre": nom, "componente": comp})
                elif not cod and not nom:
                    break
                i += 1
            p.clasificadores_extra = json.dumps(extras) if extras else ""
            # Guardar presupuesto de clasificadores extras (usa lista nueva del formulario)
            extras_list = extras
            for i, ex in enumerate(extras_list):
                nombre = (ex.get("nombre") or "").strip().upper()
                componente = (ex.get("componente") or "Costo Directo").strip()
                codigo = (ex.get("codigo") or "").strip().upper()
                if not nombre:
                    continue
                if not nombre:
                    continue
                et_key = 'pres_et_extra_%d' % i
                pim_key = 'pres_pim_extra_%d' % i
                et_val = monto_form(request.form.get(et_key))
                pim_val = monto_form(request.form.get(pim_key))
                cfg = Presupuesto.query.filter_by(componente=componente, detalle=nombre).first()
                if cfg:
                    if et_val is not None:
                        cfg.et = et_val
                    if pim_val is not None:
                        cfg.pim2026 = pim_val
                    cfg.clasificador = codigo or cfg.clasificador
                else:
                    db.session.add(Presupuesto(componente=componente, clasificador=codigo,
                                               detalle=nombre,
                                               et=et_val if et_val is not None else 0.0,
                                               pim2026=pim_val if pim_val is not None else 0.0))
            db.session.flush()
            # Eliminar Presupuesto rows de clasificadores extra que ya no existen
            base_dets = {det for _, det in PRESUPUESTO_DETALLE}
            extra_dets = set()
            for ex in extras_list:
                nombre = (ex.get("nombre") or "").strip().upper()
                if nombre:
                    extra_dets.add(nombre)
            for cfg in Presupuesto.query.all():
                if cfg.detalle not in base_dets and cfg.detalle not in extra_dets:
                    db.session.delete(cfg)
            db.session.flush()
            # Recalcular totales del proyecto desde Presupuesto
            from collections import defaultdict
            et_comp = defaultdict(float)
            for cfg in Presupuesto.query.filter(
                    Presupuesto.componente.in_(COMPONENTES_FE06)).all():
                et_comp[cfg.componente] = round(et_comp[cfg.componente] + (cfg.et or 0), 2)
            p.costo_directo = round(et_comp.get("Costo Directo", 0), 2)
            p.gastos_generales = round(et_comp.get("Gastos Generales", 0), 2)
            p.gastos_supervision = round(et_comp.get("Gastos de Supervisión", 0), 2)
            p.elaboracion_expediente = round(et_comp.get("Elaboración de Expediente Técnico", 0), 2)
            p.liquidacion_obra = round(et_comp.get("Liquidación de Obra", 0), 2)
            p.presupuesto_total = round(sum(et_comp.values()), 2)
            for campo in ["fecha_inicio", "fecha_fin", "nuevo_final_obra",
                          "fecha_aprobacion"]:
                setattr(p, campo, parse_fecha(request.form.get(campo)))
            clas_prev = {
                "PERSONAL": p.clasificador_personal,
                "BIENES": p.clasificador_bienes,
                "SERVICIOS": p.clasificador_servicios,
                "ELABORACION DE EXPEDIENTE TECNICO": p.clasificador_expediente,
                "COSTO DE LIQUIDACION": p.clasificador_liquidacion,
            }
            for campo in ["clasificador_personal", "clasificador_bienes",
                          "clasificador_servicios", "clasificador_expediente",
                          "clasificador_liquidacion"]:
                setattr(p, campo, request.form.get(campo, "").strip().upper())
            p.clasificador_personal = p.clasificador_personal or "2.6.2.3.99.3"
            p.clasificador_bienes = p.clasificador_bienes or "2.6.2.3.99.4"
            p.clasificador_servicios = p.clasificador_servicios or "2.6.2.3.99.5"
            p.clasificador_expediente = p.clasificador_expediente or "2.6.8.1.3.1"
            p.clasificador_liquidacion = p.clasificador_liquidacion or "LIQUIDACION"
            clas_nuevo = {
                "PERSONAL": p.clasificador_personal,
                "BIENES": p.clasificador_bienes,
                "SERVICIOS": p.clasificador_servicios,
                "ELABORACION DE EXPEDIENTE TECNICO": p.clasificador_expediente,
                "COSTO DE LIQUIDACION": p.clasificador_liquidacion,
            }
            for detalle, nuevo in clas_nuevo.items():
                previo = clas_prev.get(detalle)
                if previo and nuevo and previo != nuevo:
                    for cfg in Presupuesto.query.filter_by(detalle=detalle).all():
                        cfg.clasificador = nuevo
                    for g in Gasto.query.filter(Gasto.clasificador == previo).all():
                        g.clasificador = nuevo
            for campo in ["dias_ejecucion", "dias_ampliacion"]:
                try:
                    setattr(p, campo, int(request.form.get(campo, 0) or 0))
                except ValueError:
                    pass
            raw_ad = request.form.get("adicionales_json", "") or ""
            p.adicionales = raw_ad
            adicionales_list = []
            if raw_ad:
                try:
                    adicionales_list = json.loads(raw_ad)
                except (json.JSONDecodeError, TypeError):
                    adicionales_list = []
            p.adicional_obra = len(adicionales_list) > 0
            if adicionales_list:
                ultimo = adicionales_list[-1]
                nf_str = ultimo.get("nuevo_final_obra", "")
                if nf_str:
                    try:
                        p.fecha_fin = datetime.strptime(nf_str, "%Y-%m-%d").date()
                    except (ValueError, TypeError):
                        pass
                p.n_resolucion_adicional = ultimo.get("n_resolucion_adicional", "")
                total_dias = 0
                total_monto_amp = 0
                any_amp = False
                for ad in adicionales_list:
                    try:
                        total_dias += int(ad.get("dias_ampliacion", 0) or 0)
                    except (ValueError, TypeError):
                        pass
                    if ad.get("ampliacion_presupuestal", False):
                        any_amp = True
                        try:
                            total_monto_amp += float(ad.get("monto_ampliacion", 0) or 0)
                        except (ValueError, TypeError):
                            pass
                p.dias_ampliacion = total_dias
                p.ampliacion_presupuestal = any_amp
                p.monto_ampliacion = total_monto_amp
            else:
                p.dias_ampliacion = 0
                p.nuevo_final_obra = None
                p.n_resolucion_adicional = ""
                p.ampliacion_presupuestal = False
                p.monto_ampliacion = 0
            anio_prev, mes_prev = p.anio, p.mes_actual
            try:
                p.anio = int(request.form.get("anio", p.anio))
            except ValueError:
                pass
            try:
                p.mes_actual = int(request.form.get("mes_actual", p.mes_actual))
            except ValueError:
                pass
            if p.fecha_inicio:
                if p.fecha_fin:
                    p.dias_ejecucion = max(0, (p.fecha_fin - p.fecha_inicio).days)
                elif p.dias_ejecucion:
                    p.fecha_fin = p.fecha_inicio + timedelta(days=p.dias_ejecucion)
            db.session.commit()
            # Al cambiar el mes de trabajo, las órdenes NO devengadas pasan al
            # nuevo mes para seguir trabajándose con normalidad; las que ya tienen
            # el check de devengado quedan cerradas en el mes anterior.
            if (p.anio, p.mes_actual) != (anio_prev, mes_prev):
                movidas = (Gasto.query
                           .filter(Gasto.devengado.isnot(True))
                           .filter(db.or_(Gasto.anio != p.anio,
                                          Gasto.mes != p.mes_actual))
                           .all())
                for g in movidas:
                    g.mes, g.anio = p.mes_actual, p.anio
                if movidas:
                    db.session.commit()
                    n = len(movidas)
                    cuenta = ("orden pendiente" if n == 1
                              else "órdenes pendientes")
                    verbo = "se trasladó" if n == 1 else "se trasladaron"
                    flash(f"{n} {cuenta} {verbo} a "
                          f"{MESES[p.mes_actual - 1]} {p.anio} para continuar "
                          f"su registro.", "success")
            flash("Datos de cabecera guardados correctamente.", "success")
            return redirect(url_for("cabecera"))
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        rubros = leer_lista(os.path.join(base, "Rubro.txt"))
        fuentes = leer_lista(os.path.join(base, "Recursos.txt"))
        extras = []
        raw_ex = getattr(p, "clasificadores_extra", "") or ""
        if raw_ex:
            try:
                extras = json.loads(raw_ex)
            except (json.JSONDecodeError, TypeError):
                extras = []
        return render_template("cabecera.html", p=p, MESES=MESES,
                               rubros=rubros, fuentes=fuentes,
                               presupuesto=presupuesto_filas(),
                               clasificadores_extra=extras,
                               COMPONENTES=COMPONENTES)

    @app.route("/cabecera/subir-logo", methods=["POST"])
    def subir_logo():
        p = get_proyecto()
        archivo = request.files.get("logo")
        if archivo and archivo.filename:
            ext = os.path.splitext(archivo.filename)[1].lower()
            # CN-004: nunca SVG (ejecuta scripts si se sirve desde el mismo
            # origen) y tope propio, además del límite global de 50 MB.
            permitidas = (".png", ".jpg", ".jpeg", ".gif", ".webp")
            maximo = 5 * 1024 * 1024
            datos = archivo.read(maximo + 1) if ext in permitidas else b""
            if ext == ".png":
                valido = datos.startswith(b"\x89PNG\r\n\x1a\n")
            elif ext in (".jpg", ".jpeg"):
                valido = datos.startswith(b"\xff\xd8\xff")
            elif ext == ".gif":
                valido = datos.startswith((b"GIF87a", b"GIF89a"))
            elif ext == ".webp":
                valido = len(datos) >= 12 and datos[:4] == b"RIFF" and datos[8:12] == b"WEBP"
            else:
                valido = False
            if valido and len(datos) <= maximo:
                carpeta = os.path.join(app.static_folder, "uploads")
                os.makedirs(carpeta, exist_ok=True)
                destino = os.path.join(carpeta, f"logo{ext}")
                with open(destino, "wb") as fh:
                    fh.write(datos)
                # Retira formatos anteriores para no servir una copia vieja.
                for antiguo in permitidas:
                    if antiguo != ext:
                        viejo = os.path.join(carpeta, f"logo{antiguo}")
                        if os.path.isfile(viejo):
                            try:
                                os.remove(viejo)
                            except OSError:
                                pass
                p.logo_path = f"uploads/logo{ext}"
                db.session.commit()
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return jsonify({"ok": True, "logo_url": url_for("static", filename=p.logo_path)})
                flash("Logo actualizado correctamente.", "success")
            else:
                mensaje = ("El archivo supera el tamaño máximo de 5 MB."
                           if len(datos) > maximo else
                           "Formato de imagen no permitido. Use PNG, JPG, GIF o WebP.")
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return jsonify({"ok": False, "error": mensaje}), 400
                flash(mensaje, "error")
        else:
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return jsonify({"ok": False, "error": "Seleccione un archivo"}), 400
            flash("Seleccione un archivo de imagen.", "error")
        return redirect(url_for("cabecera"))

    @app.route("/cabecera/tema", methods=["POST"])
    def guardar_tema():
        """Guarda la paleta de color elegida por el usuario del proyecto."""
        clave = (request.form.get("tema") or "").strip()
        if clave not in _temas.TEMAS:
            return jsonify({"ok": False, "error": "Tema no valido"}), 400
        p = get_proyecto()
        p.tema = clave
        db.session.commit()
        return jsonify({"ok": True, "tema": clave})

    # ------------------------- GASTOS --------------------------------
    @app.route("/gastos")
    def gastos():
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        lista = gastos_mes(mes, anio, devengado=True)
        grupos = {}
        for g in lista:
            key = (g.componente, g.clasificador)
            grupos.setdefault(key, {"componente": g.componente, "clasificador": g.clasificador,
                                    "detalle": cls_nombre(p, g.clasificador),
                                    "gastos": [], "total": 0.0})
            grupos[key]["gastos"].append(g)
            grupos[key]["total"] += g.importe
        for key in grupos:
            grupos[key]["total"] = round(grupos[key]["total"], 2)
        total = total_gastos_mes(mes, anio, devengado=True)
        return render_template("gastos.html", p=p, lista=lista, grupos=grupos,
                               total=total, mes=mes, anio=anio, MESES=MESES,
                               CLASIFICADORES=CLASIFICADORES)

    @app.route("/gastos/nuevo", methods=["GET", "POST"])
    def gasto_nuevo():
        return gasto_form(None)

    @app.route("/gastos/editar/<int:gasto_id>", methods=["GET", "POST"])
    def gasto_editar(gasto_id):
        return gasto_form(gasto_id)

    @app.route("/gastos/eliminar/<int:gasto_id>", methods=["POST"])
    def gasto_eliminar(gasto_id):
        g = db.session.get(Gasto, gasto_id)
        if g:
            mes, anio = g.mes, g.anio
            db.session.delete(g)
            db.session.commit()
            flash("Gasto eliminado.", "info")
            return redirect(url_for("gastos", mes=mes, anio=anio))
        return redirect(url_for("gastos"))

    def gasto_form(gasto_id):
        p = get_proyecto()
        g = db.session.get(Gasto, gasto_id) if gasto_id else Gasto(
            fecha=fecha_defecto(p),
            mes=p.mes_actual, anio=p.anio,
            componente="Costo Directo", clasificador="2.6.2.3.99.4")
        if gasto_id and g is None:
            abort(404)
        es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
        error = None
        if request.method == "POST":
            g.fecha = parse_fecha(request.form.get("fecha")) or g.fecha
            try:
                g.siaf = int(request.form.get("siaf", 0) or 0)
            except ValueError:
                pass
            g.tipo_doc = request.form.get("tipo_doc", "O/C").upper()
            try:
                g.num_doc = int(request.form.get("num_doc", 0) or 0)
            except ValueError:
                pass
            g.proveedor = request.form.get("proveedor", "").upper()
            g.clasificador = request.form.get("clasificador", "2.6.2.3.99.4")
            g.componente = request.form.get("componente", "Costo Directo")
            g.pecosa = request.form.get("pecosa", "").upper()
            g.mes = p.mes_actual
            g.anio = p.anio
            try:
                g.orden = int(request.form.get("orden", 1))
            except ValueError:
                pass
            if not gasto_id:
                duplicada = (Gasto.query
                             .filter(Gasto.tipo_doc == g.tipo_doc,
                                     Gasto.num_doc == g.num_doc,
                                     Gasto.siaf == g.siaf,
                                     Gasto.anio == g.anio)
                             .order_by(Gasto.id)
                             .first())
                if duplicada:
                    error = (f"La orden ya existe: {g.tipo_doc} N° {g.num_doc} con "
                             f"SIAF {g.siaf} ya está registrada para "
                             f"{MESES[duplicada.mes - 1]} {duplicada.anio}. "
                             f"Elimine o edite esa orden si desea modificarla; "
                             f"no puede volver a registrarse en otro mes.")
            if error is None:
                db.session.add(g)
                db.session.commit()
                flash("Gasto guardado correctamente.", "success")
                if gasto_id or request.form.get("modal"):
                    return redirect(url_for("gastos", mes=g.mes, anio=g.anio))
                return redirect(url_for("gasto_detalle_nuevo", gasto_id=g.id))
        tmpl = "_gasto_form.html" if es_modal else "gasto_form.html"
        return render_template(tmpl, g=g, p=p, MESES=MESES, error=error,
                               CLASIFICADORES=CLASIFICADORES, COMPONENTES=COMPONENTES,
                               clasificadores=lista_clasificadores(p))

    # ------------------------- DETALLES DE GASTO ----------------------
    def gasto_detalle_form(gasto_id, detalle_id):
        p = get_proyecto()
        g = db.session.get(Gasto, gasto_id)
        if g is None:
            return redirect(url_for("gastos"))
        d = (db.session.get(GastoDetalle, detalle_id) if detalle_id
             else GastoDetalle(und="UND", cantidad=1))
        es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
        if request.method == "POST":
            d.gasto_id = g.id
            d.detalle = request.form.get("detalle", "").upper()
            d.und = request.form.get("und", "UND").upper()
            try:
                raw_cant = str(request.form.get("cantidad", 1) or 1).replace(",", "").strip()
                raw_pu = str(request.form.get("precio_unitario", 0) or 0).replace(",", "").strip()
                d.cantidad = float(raw_cant or 1)
                d.precio_unitario = round(float(raw_pu or 0), 6)
            except ValueError:
                pass
            if not detalle_id:
                d.orden = len(g.detalles) + 1
                g.detalles.append(d)
            db.session.commit()
            flash("Material/servicio agregado correctamente.", "success")
            return redirect(url_for("gastos", mes=g.mes, anio=g.anio))
        tmpl = "_gasto_detalle_form.html" if es_modal else "gasto_detalle_form.html"
        return render_template(tmpl, g=g, d=d, p=p, MESES=MESES)

    @app.route("/gastos/<int:gasto_id>/detalle/nuevo", methods=["GET", "POST"])
    def gasto_detalle_nuevo(gasto_id):
        return gasto_detalle_form(gasto_id, None)

    @app.route("/gastos/detalle/editar/<int:detalle_id>", methods=["GET", "POST"])
    def gasto_detalle_editar(detalle_id):
        d = db.session.get(GastoDetalle, detalle_id)
        if d is None:
            return redirect(url_for("gastos"))
        return gasto_detalle_form(d.gasto_id, detalle_id)

    @app.route("/gastos/detalle/eliminar/<int:detalle_id>", methods=["POST"])
    def gasto_detalle_eliminar(detalle_id):
        d = db.session.get(GastoDetalle, detalle_id)
        if d:
            g = d.gasto
            db.session.delete(d)
            db.session.commit()
            flash("Detalle eliminado.", "info")
            return redirect(url_for("gastos", mes=g.mes, anio=g.anio))
        return redirect(url_for("gastos"))

    # ------------------------- INGRESO DE O/C Y O/S -------------------
    @app.route("/ordenes")
    def ordenes():
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        lista = gastos_mes(mes, anio)
        total = round(sum(g.importe for g in lista), 2)
        orden_asc = lambda g: (g.fecha is None, g.fecha or date.min)
        compras = sorted((g for g in lista if g.tipo_doc == "O/C"), key=orden_asc)
        servicios = sorted((g for g in lista if g.tipo_doc == "O/S"), key=orden_asc)
        otros_gastos = sorted((g for g in lista if g.tipo_doc not in ("O/C", "O/S")), key=orden_asc)
        total_compras = round(sum(g.importe for g in compras), 2)
        total_servicios = round(sum(g.importe for g in servicios), 2)
        total_otros = round(sum(g.importe for g in otros_gastos), 2)
        cls_nombres = dict(clasificadores_proyecto())
        cls_nombres.update(CLASIFICADORES)
        bloqueos_orden = {}
        bloqueos_material = {}
        es_super = es_super_actual()
        for g in lista:
            if _orden_bloqueada(g, p):
                bloqueos_orden[g.id] = ("Esta orden pertenece a un mes cerrado (distinto al "
                                        "mes de trabajo del proyecto). No se puede eliminar.")
                for d in g.detalles:
                    bloqueos_material[d.id] = ("No se puede eliminar: la orden pertenece a un "
                                               "mes cerrado (distinto al mes de trabajo del "
                                               "proyecto).")
                continue
            if g.devengado and not es_super:
                bloqueos_orden[g.id] = ("Esta orden ya está devengada. "
                                        "No se puede eliminar.")
                for d in g.detalles:
                    bloqueos_material[d.id] = ("La orden ya está devengada. "
                                               "No se puede eliminar el material.")
                continue
            movs = _movs_ingreso_orden(g)
            if movs:
                bloqueos_orden[g.id] = ("Esta orden tiene materiales con ingresos en almacén. "
                                        "Elimine primero los movimientos de entrada del almacén.")
                descs_mov = {m.descripcion for m in movs}
                for d in g.detalles:
                    if (d.detalle or "").strip().upper() in descs_mov:
                        bloqueos_material[d.id] = ("Este material tiene ingresos en almacén. "
                                                   "Elimine primero los movimientos de entrada del almacén.")
        return render_template("ordenes.html", p=p, lista=lista, total=total,
                               compras=compras, servicios=servicios, otros_gastos=otros_gastos,
                               total_compras=total_compras, total_servicios=total_servicios,
                               total_otros=total_otros,
                               mes=mes, anio=anio, MESES=MESES,
                               clasificadores=clasificadores_oc(p),
                               cls_nombres=cls_nombres,
                               bloqueos_orden=bloqueos_orden,
                               bloqueos_material=bloqueos_material,
                               COMPONENTES=COMPONENTES)

    @app.route("/ordenes/imprimir")
    def ordenes_imprimir():
        """Vista imprimible: Reporte General de Órdenes de Compra y Servicio.

        Muestra TODAS las órdenes registradas sin excepción (todos los
        periodos), agrupadas por periodo, con el detalle de sus materiales,
        subtotales por periodo y totales generales."""
        p = get_proyecto()
        cls_nombres = dict(clasificadores_proyecto())
        cls_nombres.update(CLASIFICADORES)
        lista = (Gasto.query
                 .order_by(Gasto.anio, Gasto.mes, Gasto.orden, Gasto.id)
                 .all())
        periodos = []
        total_general = 0.0
        total_devengado = 0.0
        total_oc = 0
        total_os = 0
        total_plla = 0
        for g in lista:
            subtotal = g.importe
            total_general += subtotal
            if g.devengado:
                total_devengado += subtotal
            if g.tipo_doc == "O/S":
                total_os += 1
            elif g.tipo_doc == "PLLA":
                total_plla += 1
            else:
                total_oc += 1
            if not periodos or periodos[-1]["clave"] != (g.anio, g.mes):
                periodos.append({
                    "clave": (g.anio, g.mes),
                    "nombre": f"{MESES[g.mes - 1]} {g.anio}",
                    "oc_ordenes": [], "os_ordenes": [], "plla_ordenes": [],
                    "cant": 0, "subtotal": 0.0,
                    "cant_oc": 0, "cant_os": 0, "cant_plla": 0,
                    "subtotal_oc": 0.0, "subtotal_os": 0.0, "subtotal_plla": 0.0,
                })
            item = {
                "g": g,
                "detalles": g.detalles,
                "clasificador": cls_nombres.get(g.clasificador, g.clasificador),
                "importe": round(g.importe, 2),
            }
            if g.tipo_doc == "O/S":
                periodos[-1]["os_ordenes"].append(item)
                periodos[-1]["cant_os"] += 1
                periodos[-1]["subtotal_os"] += round(g.importe, 2)
            elif g.tipo_doc == "PLLA":
                periodos[-1]["plla_ordenes"].append(item)
                periodos[-1]["cant_plla"] += 1
                periodos[-1]["subtotal_plla"] += round(g.importe, 2)
            else:
                periodos[-1]["oc_ordenes"].append(item)
                periodos[-1]["cant_oc"] += 1
                periodos[-1]["subtotal_oc"] += round(g.importe, 2)
            periodos[-1]["cant"] += 1
            periodos[-1]["subtotal"] += round(g.importe, 2)
        periodos.reverse()
        resumen = {
            "total_ordenes": len(lista),
            "total_oc": total_oc,
            "total_os": total_os,
            "total_plla": total_plla,
            "total_general": round(total_general, 2),
            "total_devengado": round(total_devengado, 2),
            "total_pendiente": round(total_general - total_devengado, 2),
        }
        return render_template("ordenes_imprimir.html", p=p, MESES=MESES,
                               periodos=periodos, resumen=resumen)

    @app.route("/ordenes/nuevo", methods=["POST"])
    def orden_nuevo():
        return orden_form(None)

    @app.route("/ordenes/editar/<int:orden_id>", methods=["GET", "POST"])
    def orden_editar(orden_id):
        return orden_form(orden_id)

    def orden_form(orden_id):
        p = get_proyecto()
        g = db.session.get(Gasto, orden_id) if orden_id else Gasto(
            fecha=fecha_defecto(p),
            mes=p.mes_actual, anio=p.anio, componente="Costo Directo",
            clasificador=(p.clasificador_bienes or "2.6.2.3.99.4"))
        if orden_id and g is None:
            abort(404)
        if g.id and _orden_bloqueada(g, p):
            flash("Esta orden pertenece a un mes cerrado. No se pueden modificar sus datos.", "error")
            return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
        if g.id and g.devengado and not es_super_actual():
            flash("Esta orden ya está devengada. No se pueden modificar sus datos.", "error")
            return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
        es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
        error = None
        if request.method == "POST":
            g.fecha = parse_fecha(request.form.get("fecha")) or g.fecha
            try:
                g.siaf = int(request.form.get("siaf", 0) or 0)
            except ValueError:
                pass
            g.tipo_doc = request.form.get("tipo_doc", "O/C").upper()
            try:
                g.num_doc = int(request.form.get("num_doc", 0) or 0)
            except ValueError:
                pass
            g.proveedor = request.form.get("proveedor", "").upper()
            g.clasificador = request.form.get("clasificador", g.clasificador)
            g.componente = request.form.get("componente", "Costo Directo")
            g.pecosa = request.form.get("pecosa", "").upper()
            try:
                if request.form.get("mes"):
                    g.mes = int(request.form.get("mes"))
                if request.form.get("anio"):
                    g.anio = int(request.form.get("anio"))
            except ValueError:
                pass
            if not orden_id and not es_super_actual() and (g.anio, g.mes) != (p.anio, p.mes_actual):
                error = (f"No se puede registrar una orden en un mes cerrado. "
                         f"El mes de trabajo actual es {MESES[p.mes_actual - 1]} {p.anio}.")
            if not orden_id:
                duplicada = (Gasto.query
                             .filter(Gasto.tipo_doc == g.tipo_doc,
                                     Gasto.num_doc == g.num_doc,
                                     Gasto.siaf == g.siaf,
                                     Gasto.anio == g.anio)
                             .order_by(Gasto.id)
                             .first())
                if duplicada:
                    error = (f"La orden ya existe: {g.tipo_doc} N° {g.num_doc} con "
                             f"SIAF {g.siaf} ya está registrada para "
                             f"{MESES[duplicada.mes - 1]} {duplicada.anio}. "
                             f"Elimine o edite esa orden si desea modificarla; "
                             f"no puede volver a registrarse en otro mes.")
            if error is None:
                db.session.add(g)
                db.session.commit()
                flash("Orden registrada correctamente.", "success")
                return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
        tmpl = "_orden_form.html" if es_modal else "orden_form.html"
        clf = clasificadores_oc(p)
        if g.id and g.clasificador and g.clasificador not in [c for c, _ in clf]:
            clf = [(g.clasificador, g.clasificador)] + clf
        return render_template(tmpl, g=g, p=p, MESES=MESES, error=error,
                               clasificadores=clf,
                               COMPONENTES=COMPONENTES)

    @app.route("/ordenes/devengar/<int:orden_id>", methods=["POST"])
    def orden_devengar(orden_id):
        g = db.session.get(Gasto, orden_id)
        if g:
            p = get_proyecto()
            if es_super_actual() or (g.mes, g.anio) == (p.mes_actual, p.anio):
                if "devengado" in request.form:
                    g.devengado = True
                    g.nota_pago = request.form.get("nota_pago", "").strip()
                    fdep = request.form.get("fecha_devengado", "")
                    if fdep:
                        try:
                            from datetime import datetime as _dt
                            g.fecha_devengado = _dt.strptime(fdep, "%Y-%m-%d").date()
                        except ValueError:
                            pass
                else:
                    g.devengado = False
                    g.nota_pago = ""
                    g.fecha_devengado = None
                db.session.commit()
            return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
        return redirect(url_for("ordenes"))

    def _movs_ingreso_orden(g):
        """Movimientos de entrada (E) en almacén vinculados a una orden por
        N° de documento y descripción de sus materiales."""
        if not g or g.num_doc is None:
            return []
        descs = [d.detalle.strip().upper() for d in g.detalles
                 if (d.detalle or "").strip()]
        if not descs:
            return []
        return (AlmacenMovimiento.query
                .filter(AlmacenMovimiento.tipo == "E",
                        AlmacenMovimiento.numero_doc == str(g.num_doc),
                        AlmacenMovimiento.descripcion.in_(descs))
                .all())

    def _orden_bloqueada(g, p):
        """True si la orden pertenece a un mes distinto al mes de trabajo actual
        (mes pasado o posterior, es decir un mes cerrado). En ese estado no se
        permite modificar la orden ni ingresar/editar/eliminar materiales.
        El Super Usuario queda exento."""
        if es_super_actual():
            return False
        return (g.anio, g.mes) != (p.anio, p.mes_actual)

    @app.route("/ordenes/eliminar/<int:orden_id>", methods=["POST"])
    def orden_eliminar(orden_id):
        g = db.session.get(Gasto, orden_id)
        if g:
            p = get_proyecto()
            if _orden_bloqueada(g, p):
                flash("Esta orden pertenece a un mes cerrado (distinto al mes de trabajo del "
                      "proyecto). No se puede eliminar.", "error")
                return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
            if g.devengado and not es_super_actual():
                flash("Esta orden ya está devengada. No se puede eliminar.", "error")
                return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
            if _movs_ingreso_orden(g):
                flash("La orden tiene materiales con ingresos en almacén. "
                      "Elimine primero los movimientos de entrada del almacén.", "error")
                return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
            mes, anio = g.mes, g.anio
            db.session.delete(g)
            db.session.commit()
            flash("Orden eliminada.", "info")
            return redirect(url_for("ordenes", mes=mes, anio=anio))
        return redirect(url_for("ordenes"))

    @app.route("/ordenes/<int:orden_id>/materiales/nuevo", methods=["GET", "POST"])
    def orden_material_nuevo(orden_id):
        return orden_material_form(orden_id, None)

    @app.route("/ordenes/materiales/editar/<int:detalle_id>", methods=["GET", "POST"])
    def orden_material_editar(detalle_id):
        d = db.session.get(GastoDetalle, detalle_id)
        if d is None:
            return redirect(url_for("ordenes"))
        return orden_material_form(d.gasto_id, detalle_id)

    @app.route("/ordenes/materiales/eliminar/<int:detalle_id>", methods=["POST"])
    def orden_material_eliminar(detalle_id):
        d = db.session.get(GastoDetalle, detalle_id)
        if d:
            g = d.gasto
            p = get_proyecto()
            if _orden_bloqueada(g, p):
                flash("No se puede eliminar: la orden pertenece a un mes cerrado (distinto al "
                      "mes de trabajo del proyecto).", "error")
                return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
            if g.devengado and not es_super_actual():
                flash("La orden ya está devengada. No se puede eliminar el material.", "error")
                return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
            movs = _movs_ingreso_orden(g)
            if movs and (d.detalle or "").strip().upper() in {m.descripcion for m in movs}:
                flash("Este material tiene ingresos en almacén. "
                      "Elimine primero los movimientos de entrada del almacén.", "error")
                return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
            db.session.delete(d)
            db.session.commit()
            flash("Material eliminado.", "info")
            return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
        return redirect(url_for("ordenes"))

    def orden_material_form(orden_id, detalle_id):
        p = get_proyecto()
        g = db.session.get(Gasto, orden_id)
        if g is None:
            return redirect(url_for("ordenes"))
        if _orden_bloqueada(g, p):
            flash("Esta orden pertenece a un mes cerrado. No se puede ingresar ni modificar materiales.", "error")
            return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
        if g.devengado and not es_super_actual():
            flash("Esta orden ya está devengada. No se puede ingresar ni modificar materiales.", "error")
            return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
        d = (db.session.get(GastoDetalle, detalle_id) if detalle_id
             else GastoDetalle(und="UND", cantidad=1))
        es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
        if request.method == "POST":
            d.gasto_id = g.id
            d.detalle = request.form.get("detalle", "").upper()
            d.und = request.form.get("und", "UND").upper()
            try:
                raw_cant = str(request.form.get("cantidad", 1) or 1).replace(",", "").strip()
                raw_pu = str(request.form.get("precio_unitario", 0) or 0).replace(",", "").strip()
                d.cantidad = float(raw_cant or 1)
                d.precio_unitario = round(float(raw_pu or 0), 6)
            except ValueError:
                pass
            if not detalle_id:
                d.orden = len(g.detalles) + 1
                g.detalles.append(d)
            db.session.commit()
            flash("Material agregado correctamente.", "success")
            return redirect(url_for("ordenes", mes=g.mes, anio=g.anio))
        tmpl = "_orden_material_form.html" if es_modal else "orden_material_form.html"
        return render_template(tmpl, g=g, d=d, p=p, MESES=MESES)

    # ------------------------- ALMACEN --------------------------------
    @app.route("/almacen")
    def almacen():
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        movs = (AlmacenMovimiento.query
                .filter(AlmacenMovimiento.mes == mes, AlmacenMovimiento.anio == anio)
                .order_by(AlmacenMovimiento.fecha, AlmacenMovimiento.id).all())
        diario = almacen_diario(mes, anio)
        valorizado = almacen_valorizado(mes, anio)
        valor_total = {
            "cant_in": round(sum(x["cant_in"] for x in valorizado), 2),
            "valor_in": round(sum(x["valor_in"] for x in valorizado), 2),
            "cant_out": round(sum(x["cant_out"] for x in valorizado), 2),
            "valor_out": round(sum(x["valor_out"] for x in valorizado), 2),
            "saldo": round(sum(x["saldo"] for x in valorizado), 2),
            "valor_saldo": round(sum(x["valor_saldo"] for x in valorizado), 2),
        }
        return render_template("almacen.html", p=p, movs=movs, mes=mes, anio=anio,
                               MESES=MESES, almacen=almacen_items(mes, anio),
                               diario=diario, valorizado=valorizado,
                               valor_total=valor_total)

    @app.route("/almacen/nuevo", methods=["GET", "POST"])
    def almacen_nuevo():
        return almacen_form(None)

    @app.route("/almacen/editar/<int:mov_id>", methods=["GET", "POST"])
    def almacen_editar(mov_id):
        return almacen_form(mov_id)

    @app.route("/almacen/eliminar/<int:mov_id>", methods=["POST"])
    def almacen_eliminar(mov_id):
        m = db.session.get(AlmacenMovimiento, mov_id)
        if m:
            mes, anio = m.mes, m.anio
            db.session.delete(m)
            db.session.commit()
            flash("Movimiento eliminado.", "info")
            return redirect(url_for("almacen", mes=mes, anio=anio))
        return redirect(url_for("almacen"))

    def almacen_form(mov_id):
        p = get_proyecto()
        m = db.session.get(AlmacenMovimiento, mov_id) if mov_id else AlmacenMovimiento(
            fecha=date.today(), tipo="E",
            mes=p.mes_actual, anio=p.anio)
        if mov_id and m is None:
            abort(404)
        es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
        if not mov_id and not request.method == "POST":
            m.descripcion = request.args.get("descripcion", "").upper()
            m.und = (request.args.get("und", "") or "UND").upper()
            m.tipo = request.args.get("tipo", "E")
            if m.tipo == "E":
                m.responsable = p.responsable_almacen or ""
            elif not request.args.get("responsable"):
                m.responsable = ""
            if request.args.get("mes"):
                try:
                    m.mes = int(request.args.get("mes"))
                except ValueError:
                    pass
            if request.args.get("anio"):
                try:
                    m.anio = int(request.args.get("anio"))
                except ValueError:
                    pass
        error = None
        alerta = None
        bloquear_descripcion = (bool(mov_id) or request.form.get("desc_bloqueada") == "1"
                                or bool(request.args.get("descripcion")))
        if request.method == "POST":
            m.descripcion = request.form.get("descripcion", "").upper()
            m.und = request.form.get("und", "UND").upper()
            m.fecha = parse_fecha(request.form.get("fecha")) or m.fecha
            m.tipo = request.form.get("tipo", "E")
            try:
                raw_cant = str(request.form.get("cantidad", 1) or 1).replace(",", "").strip()
                raw_pu = str(request.form.get("precio_unitario", 0) or 0).replace(",", "").strip()
                m.cantidad = float(raw_cant or 1)
                m.precio_unitario = round(float(raw_pu or 0), 6)
            except ValueError:
                pass
            m.numero_doc = request.form.get("numero_doc", "").upper()
            m.numero_siaf = request.form.get("numero_siaf", "").upper()
            m.pecosa_guia = request.form.get("pecosa_guia", "").upper()
            m.proveedor = request.form.get("proveedor", "").upper()
            m.responsable = request.form.get("responsable", "").upper()
            m.actividad = request.form.get("actividad", "").upper()
            try:
                m.mes = int(request.form.get("mes", p.mes_actual))
                m.anio = int(request.form.get("anio", p.anio))
            except ValueError:
                pass
            excluir = m.id if mov_id else None
            ult_salida = ultima_salida_insumo(m.descripcion, excluir_id=excluir)
            if ult_salida and m.fecha and m.fecha < ult_salida:
                accion_txt = "la salida" if m.tipo == "S" else "el ingreso"
                error = ("No se puede registrar {} con fecha {} porque es menor "
                         "a la última salida registrada ({}) del material \"{}\".").format(
                             accion_txt, m.fecha.strftime("%d/%m/%Y"),
                             ult_salida.strftime("%d/%m/%Y"), m.descripcion)
            if m.tipo == "S" and error is None:
                try:
                    cantidad_salida = float(request.form.get("cantidad", 1) or 1)
                except ValueError:
                    cantidad_salida = 1
                stock = saldo_insumo(m.descripcion, excluir_id=excluir)
                stock_fecha = saldo_insumo(m.descripcion, excluir_id=excluir,
                                           hasta_fecha=m.fecha)
                if stock < -1e-9:
                    alerta = ("ALERTA: el material \"{}\" tiene saldo NEGATIVO "
                              "({:,.2f} {}). No se puede registrar la salida. "
                              "Revise los movimientos de entrada de este material.".format(
                                  m.descripcion, stock, m.und or "UND"))
                elif stock == 0:
                    error = ("No cuenta con saldo en almacén para el material "
                             "\"{}\". Saldo disponible: 0.00 {}.".format(
                                 m.descripcion, m.und or "UND"))
                elif stock < cantidad_salida:
                    error = ("La cantidad de salida ({:,.2f} {}) supera el saldo "
                             "disponible ({:,.2f} {}) del material \"{}\".".format(
                                 cantidad_salida, m.und or "UND",
                                 stock, m.und or "UND", m.descripcion))
                elif stock_fecha + 1e-9 < cantidad_salida:
                    error = ("En la fecha {} aún no hay saldo suficiente ({:,.2f} {}) "
                             "para la salida de {:,.2f} {} del material \"{}\". "
                             "Seleccione una fecha igual o posterior a la entrada.".format(
                                 m.fecha.strftime("%d/%m/%Y") if m.fecha else "",
                                 max(0.0, stock_fecha), m.und or "UND",
                                 cantidad_salida, m.und or "UND", m.descripcion))
            if (m.tipo == "E" and m.descripcion and m.numero_doc
                    and error is None and alerta is None):
                # Bloqueo servidor: no registrar dos veces el mismo material con la
                # misma O/C (aplica en todo el proyecto, igual que el autocomplete).
                dup = (db.session.query(AlmacenMovimiento)
                       .filter(AlmacenMovimiento.tipo == "E",
                               db.func.upper(AlmacenMovimiento.descripcion) == m.descripcion,
                               AlmacenMovimiento.numero_doc == m.numero_doc))
                if mov_id and m.id:
                    dup = dup.filter(AlmacenMovimiento.id != m.id)
                dup = dup.first()
                if dup:
                    error = ("No se permite registrar dos veces el mismo material con la misma O/C. "
                             "El material \"{}\" ya fue ingresado con la O/C N° {} en {} {} de este "
                             "proyecto; use otro número de orden o corrija el movimiento existente.").format(
                                 m.descripcion, m.numero_doc,
                                 MESES[dup.mes - 1], dup.anio)
            if error is None and alerta is None:
                if not mov_id:
                    db.session.add(m)
                db.session.commit()
                flash("Movimiento de almacén guardado.", "success")
                return redirect(url_for("almacen", mes=m.mes, anio=m.anio))
        insumos = [(d, u) for d, u in
                   db.session.query(AlmacenMovimiento.descripcion, AlmacenMovimiento.und)
                   .distinct().order_by(AlmacenMovimiento.descripcion).all()]
        det_mats = [(d, u) for d, u in
                    db.session.query(GastoDetalle.detalle, GastoDetalle.und)
                    .filter(GastoDetalle.detalle.isnot(None),
                            GastoDetalle.detalle != "")
                    .distinct().order_by(GastoDetalle.detalle).all()]
        vistos = set()
        insumos = [par for par in insumos + det_mats
                   if not (par[0] or "") in vistos and not vistos.add(par[0] or "")]
        precios = {}
        for desc, pu in db.session.query(AlmacenMovimiento.descripcion,
                                         AlmacenMovimiento.precio_unitario).distinct().all():
            precios.setdefault((desc or "").upper(), set()).add(float(pu or 0))
        for det, pu in db.session.query(GastoDetalle.detalle,
                                        GastoDetalle.precio_unitario).all():
            if det:
                precios.setdefault(det.upper(), set()).add(float(pu or 0))
        precios = {d: sorted(s) for d, s in precios.items()}
        # Pares (descripcion, numero_doc) ya ingresados en almacén (entradas E).
        # Sirve para que el autocomplete de "Nuevo material" no repita el mismo
        # material con la misma orden de compra (O/C).
        usados = {}
        for desc, num in (db.session.query(AlmacenMovimiento.descripcion,
                                          AlmacenMovimiento.numero_doc)
                          .filter(AlmacenMovimiento.tipo == "E")
                          .filter(AlmacenMovimiento.descripcion.isnot(None),
                                  AlmacenMovimiento.numero_doc.isnot(None),
                                  AlmacenMovimiento.descripcion != "",
                                  AlmacenMovimiento.numero_doc != "")
                          .distinct().all()):
            d = (desc or "").upper()
            n = (num or "").strip().upper()
            if d and n:
                usados.setdefault(d, set()).add(n)
        usados = {d: sorted(v) for d, v in usados.items()}
        ultimas_salidas = {}
        for mv in AlmacenMovimiento.query.filter(AlmacenMovimiento.tipo == "S").all():
            if mov_id and mv.id == mov_id:
                continue
            if mv.fecha and mv.descripcion:
                k_mat = " ".join(mv.descripcion.split()).upper()
                f_iso = mv.fecha.strftime("%Y-%m-%d")
                if k_mat not in ultimas_salidas or f_iso > ultimas_salidas[k_mat]:
                    ultimas_salidas[k_mat] = f_iso
        tipo_fijo = None if mov_id else (request.args.get("tipo") or "E")
        oc_list = []
        saldo_material = 0.0
        if tipo_fijo == "E" and m.descripcion:
            oc_list = oc_para_material(m.descripcion)
            saldo_material = saldo_insumo(m.descripcion)
        tmpl = "_almacen_form.html" if es_modal else "almacen_form.html"
        status = 400 if (es_modal and (error or alerta)) else 200
        return render_template(tmpl, m=m, p=p, MESES=MESES,
                               insumos=insumos, precios=precios, usados=usados,
                               ultimas_salidas=ultimas_salidas,
                               tipo_fijo=tipo_fijo, oc_list=oc_list,
                               saldo_material=saldo_material,
                               bloquear_descripcion=bloquear_descripcion,
                               error=error, alerta=alerta), status

    @app.route("/almacen/oc", methods=["GET"])
    def almacen_oc():
        p = get_proyecto()
        num = request.args.get("num", "").strip()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        if not num:
            return render_template("_almacen_oc.html", p=p, MESES=MESES,
                                   mes=mes, anio=anio, oc_list=[], error=None)
        try:
            num_i = int(num)
        except ValueError:
            return render_template("_oc_resultados.html", p=p, mes=mes, anio=anio,
                                   oc_list=[], error=f"N° de O/C inválido: {num}")
        oc_list = (Gasto.query
                   .filter(Gasto.tipo_doc == "O/C", Gasto.num_doc == num_i,
                           Gasto.proveedor.isnot(None),
                            Gasto.proveedor != "")
                   .order_by(Gasto.fecha, Gasto.id).all())
        error = None if oc_list else f"No se encontró ninguna O/C con N° {num}."
        return render_template("_oc_resultados.html", p=p, mes=mes, anio=anio,
                               oc_list=oc_list, error=error)

    @app.route("/almacen/agregar_oc", methods=["POST"])
    def almacen_agregar_oc():
        p = get_proyecto()
        oc_id = request.form.get("oc_id", type=int)
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        g = db.session.get(Gasto, oc_id) if oc_id else None
        if g and g.detalles:
            responsable = (p.responsable_almacen or "").upper()
            creados = 0
            saltados = 0
            oc_num = str(g.num_doc or "").upper()
            for d in g.detalles:
                detalle = (d.detalle or "").strip().upper()
                if not detalle:
                    continue
                # Evitar duplicados: si el mismo material ya fue ingresado con
                # esta O/C no se vuelve a registrar en el almacén.
                if (db.session.query(AlmacenMovimiento.id)
                        .filter(AlmacenMovimiento.tipo == "E",
                                db.func.upper(AlmacenMovimiento.descripcion) == detalle,
                                AlmacenMovimiento.numero_doc == oc_num).first()):
                    saltados += 1
                    continue
                fecha_mov = g.fecha or date.today()
                ult_sal = ultima_salida_insumo(detalle)
                if ult_sal and fecha_mov < ult_sal:
                    saltados += 1
                    continue
                db.session.add(AlmacenMovimiento(
                    descripcion=detalle,
                    und=(d.und or "UND").strip().upper(),
                    fecha=fecha_mov,
                    tipo="E",
                    cantidad=d.cantidad or 0,
                    precio_unitario=d.precio_unitario or 0,
                    numero_doc=oc_num,
                    proveedor=(g.proveedor or "").strip().upper(),
                    responsable=responsable,
                    actividad="",
                    mes=mes, anio=anio))
                creados += 1
            db.session.commit()
            msg = f"Se agregaron {creados} materiales de la O/C N° {g.num_doc} al almacén."
            if saltados:
                msg += f" {saltados} material(es) ya estaban ingresados con esta O/C y se omitieron."
            flash(msg, "success")
        else:
            flash("No se pudo agregar: O/C no encontrada o sin materiales.", "error")
        return redirect(url_for("almacen", mes=mes, anio=anio))

    # ------------------- CAJA CHICA (RENDICIONES) ------------------------
    @app.route("/caja-chica")
    def caja_chica():
        """Cuadro de utilización de rendiciones de fondos para pagos en
        efectivo (caja chica): lista única del proyecto con el saldo corrido
        respecto del fondo asignado."""
        p = get_proyecto()
        resumen = caja_chica_filas(p)
        return render_template("caja_chica.html", p=p, resumen=resumen,
                               MESES=MESES)

    @app.route("/caja-chica/fondo", methods=["POST"])
    def caja_chica_fondo():
        p = get_proyecto()
        monto = monto_form(request.form.get("fondo_caja_chica"), por_defecto=None)
        if monto is not None:
            p.fondo_caja_chica = monto
        p.responsable_caja_chica = (request.form.get("responsable_caja_chica", "")
                                    or "").strip().upper()
        db.session.commit()
        flash("Datos del fondo de caja chica actualizados.", "success")
        return redirect(url_for("caja_chica"))

    @app.route("/caja-chica/nuevo", methods=["GET", "POST"])
    def caja_chica_nuevo():
        return caja_chica_form(None)

    @app.route("/caja-chica/editar/<int:rendicion_id>", methods=["GET", "POST"])
    def caja_chica_editar(rendicion_id):
        return caja_chica_form(rendicion_id)

    @app.route("/caja-chica/eliminar/<int:rendicion_id>", methods=["POST"])
    def caja_chica_eliminar(rendicion_id):
        r = db.session.get(CajaChicaRendicion, rendicion_id)
        if r is not None:
            db.session.delete(r)
            db.session.commit()
            flash("Rendición de caja chica eliminada.", "info")
        return redirect(url_for("caja_chica"))

    def caja_chica_form(rendicion_id):
        p = get_proyecto()
        r = (db.session.get(CajaChicaRendicion, rendicion_id) if rendicion_id
             else CajaChicaRendicion(fecha=fecha_defecto(p),
                                     orden=CajaChicaRendicion.query.count() + 1))
        if rendicion_id and r is None:
            abort(404)
        es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
        error = None
        if request.method == "POST":
            r.fecha = parse_fecha(request.form.get("fecha")) or r.fecha
            r.n_rendicion = (request.form.get("n_rendicion", "") or "").strip().upper()
            r.concepto = (request.form.get("concepto", "") or "").strip().upper()
            monto = monto_form(request.form.get("importe"), por_defecto=0.0)
            r.importe = monto if monto is not None else 0.0
            try:
                r.n_comprobantes = int(request.form.get("n_comprobantes", 0) or 0)
            except (TypeError, ValueError):
                r.n_comprobantes = 0
            if r.fecha is None:
                error = "Ingrese una fecha válida para la rendición."
            if error is None:
                if not rendicion_id:
                    db.session.add(r)
                db.session.commit()
                flash("Rendición de caja chica guardada correctamente.", "success")
                return redirect(url_for("caja_chica"))
        tmpl = "_caja_chica_form.html" if es_modal else "caja_chica_form.html"
        return render_template(tmpl, r=r, p=p, MESES=MESES, error=error)

    # ------------------------- TAREO / PLANILLA ---------------------------
    @app.route("/tareo")
    def tareo():
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        calendario = calendario_mes(anio, mes)
        mes_ant, anio_ant = (12, anio - 1) if mes == 1 else (mes - 1, anio)
        obreros = (Trabajador.query
                   .filter(Trabajador.tipo == "OBRERO",
                           Trabajador.mes == mes, Trabajador.anio == anio)
                   .order_by(Trabajador.nombre).all())
        tecnicos = (Trabajador.query
                    .filter(Trabajador.tipo == "TECNICO",
                            Trabajador.mes == mes, Trabajador.anio == anio)
                    .order_by(Trabajador.nombre).all())
        resumen_obreros, total_dias_obreros = resumen_tareo(obreros, calendario)
        resumen_tecnicos, total_dias_tecnicos = resumen_tareo(tecnicos, calendario)
        puede_copiar = (not (obreros or tecnicos)
                        and Trabajador.query
                            .filter(Trabajador.mes == mes_ant,
                                    Trabajador.anio == anio_ant).count() > 0)
        dev_obreros = any(getattr(t, 'devengado', False) for t in obreros) or (gasto_planilla("Costo Directo", mes, anio) is not None)
        dev_tecnicos = any(getattr(t, 'devengado', False) for t in tecnicos) or (gasto_planilla("Gastos Generales", mes, anio) is not None)
        # Si el gasto quedó en otro mes/año, asegurarlo en el mes de la planilla
        for comp, dev_flag in [("Costo Directo", dev_obreros), ("Gastos Generales", dev_tecnicos)]:
            if dev_flag:
                gpl = Gasto.query.filter(Gasto.tipo_doc=="PLLA", Gasto.componente==comp).filter(db.or_(db.and_(Gasto.mes==mes,Gasto.anio==anio), Gasto.devengado==True)).order_by(Gasto.id.desc()).first()
                if gpl and (gpl.mes!=mes or gpl.anio!=anio):
                    gpl.mes = mes; gpl.anio = anio
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
        return render_template("tareo.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, calendario=calendario,
                               obreros=obreros, tecnicos=tecnicos,
                               total_obreros=len(obreros),
                               total_tecnicos=len(tecnicos),
                               dev_obreros=dev_obreros,
                               dev_tecnicos=dev_tecnicos,
                               resumen_obreros=resumen_obreros,
                               resumen_tecnicos=resumen_tecnicos,
                               total_dias_obreros=total_dias_obreros,
                               total_dias_tecnicos=total_dias_tecnicos,
                               puede_copiar=puede_copiar,
                               mes_ant=mes_ant, anio_ant=anio_ant)

    @app.route("/tareo/guardar", methods=["POST"])
    def tareo_guardar():
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        # El formulario envia mes/anio en el cuerpo: se respeta lo que se guarda.
        try:
            fmes = int(request.form.get("mes", ""))
            if 1 <= fmes <= 12:
                mes = fmes
        except (TypeError, ValueError):
            pass
        try:
            fanio = int(request.form.get("anio", ""))
            if 1990 <= fanio <= 2100:
                anio = fanio
        except (TypeError, ValueError):
            pass
        tipo = (request.form.get("tipo", "") or "").strip().upper()
        if tipo not in ("OBRERO", "TECNICO"):
            tipo = None
        if tipo:
            comp = "Costo Directo" if tipo == "OBRERO" else "Gastos Generales"
            if gasto_planilla(comp, mes, anio) and not es_super_actual():
                msg = "La planilla ya está devengada. No se puede modificar el tareo."
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return jsonify({"ok": False, "msg": msg}), 403
                flash(msg, "error")
                return redirect(url_for("tareo", mes=mes, anio=anio))
        calendario = calendario_mes(anio, mes)
        n_dias = len(calendario)
        q = Trabajador.query.filter(Trabajador.mes == mes, Trabajador.anio == anio)
        if tipo:
            q = q.filter(Trabajador.tipo == tipo)
        trabajadores = q.all()
        guardados = 0
        for t in trabajadores:
            inicio_dia = 1
            if (t.fecha_inicio and t.fecha_inicio.year == anio
                    and t.fecha_inicio.month == mes):
                inicio_dia = max(1, t.fecha_inicio.day)
            valores = [int(x) for x in request.form.getlist(f"dias_{t.id}")
                       if x.strip().isdigit()]
            valores = {d for d in valores if inicio_dia <= d <= n_dias}
            # Domingo: solo se cuenta si la semana (L-S) trabajada esta completa.
            # La semana se evalua sobre todos los dias L-S del mes (aunque esten
            # antes de la fecha de inicio): si el trabajador empezo a mitad de
            # semana, el domingo de esa semana no se activa.
            for d in calendario:
                if not d["es_domingo"] or d["dia"] < inicio_dia:
                    continue
                lunes = max(1, d["dia"] - 6)
                requeridos = list(range(lunes, d["dia"]))
                completo = bool(requeridos) and all(x in valores for x in requeridos)
                if completo:
                    valores.add(d["dia"])
                else:
                    valores.discard(d["dia"])
            valores = sorted(valores)
            if valores != t.dias_lista:
                t.dias_lista = valores
                guardados += 1
        db.session.commit()
        guardado_msg = (f"Tareo de {MESES[mes - 1]} {anio} guardado "
                        f"({guardados} registros actualizados).")
        # Respuesta JSON (XHR): la vista actualiza los totales sin recargar.
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            resumen, total_dias = resumen_tareo(trabajadores, calendario)
            por_trabajador = {}
            for t in trabajadores:
                trab = dom = fer = 0
                for d in calendario:
                    if d["dia"] not in t.dias_lista:
                        continue
                    if d["es_domingo"]:
                        dom += 1
                    elif d["es_feriado"]:
                        fer += 1
                    else:
                        trab += 1
                por_trabajador[t.id] = [trab, dom, fer, trab + dom + fer]
            return jsonify({"ok": True, "msg": guardado_msg,
                            "por_trabajador": por_trabajador,
                            "resumen": resumen, "total_dias": total_dias})
        flash(guardado_msg, "success")
        return redirect(url_for("tareo", mes=mes, anio=anio))

    @app.route("/tareo/copiar", methods=["POST"])
    def tareo_copiar():
        """Copia el personal (datos personales) del mes anterior al mes
        seleccionado. Solo se copian los datos de personal: no dias trabajados,
        ni cantidad de dias, ni cajas marcadas (checks)."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        # El formulario envia mes/anio en el cuerpo: se respeta lo que se copia.
        try:
            fmes = int(request.form.get("mes", ""))
            if 1 <= fmes <= 12:
                mes = fmes
        except (TypeError, ValueError):
            pass
        try:
            fanio = int(request.form.get("anio", ""))
            if 1990 <= fanio <= 2100:
                anio = fanio
        except (TypeError, ValueError):
            pass
        if gasto_planilla("Costo Directo", mes, anio) and not es_super_actual():
            flash("La planilla de obreros ya está devengada. No se puede copiar al tareo.", "error")
            return redirect(url_for("tareo", mes=mes, anio=anio))
        if gasto_planilla("Gastos Generales", mes, anio) and not es_super_actual():
            flash("La planilla de técnicos ya está devengada. No se puede copiar al tareo.", "error")
            return redirect(url_for("tareo", mes=mes, anio=anio))
        mes_ant, anio_ant = (12, anio - 1) if mes == 1 else (mes - 1, anio)
        if Trabajador.query.filter(Trabajador.mes == mes,
                                   Trabajador.anio == anio).count() > 0:
            flash(f"El mes de {MESES[mes - 1]} {anio} ya tiene personal "
                  "registrado. No se copió.", "warning")
            return redirect(url_for("tareo", mes=mes, anio=anio))
        previos = (Trabajador.query
                   .filter(Trabajador.mes == mes_ant, Trabajador.anio == anio_ant)
                   .all())
        copiados = 0
        for t in previos:
            db.session.add(Trabajador(
                tipo=t.tipo, nombre=t.nombre, dni=t.dni,
                fecha_nacimiento=t.fecha_nacimiento, cargo=t.cargo,
                sexo=t.sexo, fecha_inicio=t.fecha_inicio, aporte=t.aporte,
                sueldo_mensual=t.sueldo_mensual,
                mes=mes, anio=anio))
            copiados += 1
        db.session.commit()
        flash(f"Personal de {MESES[mes_ant - 1]} {anio_ant} copiado a "
              f"{MESES[mes - 1]} {anio} ({copiados} registros). Solo datos "
              "personales: los días trabajados se ingresan en el tareo.",
              "success")
        return redirect(url_for("tareo", mes=mes, anio=anio))

    def gasto_planilla(comp, mes, anio):
        """Gasto PLLA (planilla de pago del tareo) del panel indicado."""
        return (Gasto.query
                .filter(Gasto.tipo_doc == "PLLA", Gasto.componente == comp,
                        Gasto.mes == mes, Gasto.anio == anio)
                .first())

    @app.route("/tareo/devengar", methods=["GET", "POST"])
    def tareo_devengar():
        """Popup de devengado de la planilla: crea/actualiza el gasto PLLA y
        activa el flag devengado de los trabajadores del panel."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        tipo = ((request.args.get("tipo") or request.form.get("tipo", ""))
                .strip().upper())
        if tipo not in ("OBRERO", "TECNICO"):
            tipo = "OBRERO"
        comp = "Costo Directo" if tipo == "OBRERO" else "Gastos Generales"
        clasif = p.clasificador_personal or "2.6.2.3.99.3"
        trabajadores = (Trabajador.query
                        .filter(Trabajador.tipo == tipo, Trabajador.mes == mes,
                                Trabajador.anio == anio)
                        .order_by(Trabajador.nombre).all())
        g = gasto_planilla(comp, mes, anio)
        es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
        error = None
        if request.method == "POST":
            fecha = parse_fecha(request.form.get("fecha"))
            try:
                siaf = int(request.form.get("siaf", 0) or 0)
            except ValueError:
                siaf = 0
            num_doc = (request.form.get("num_doc", "") or "").strip()[:40]
            try:
                monto = round(float(request.form.get("monto", 0) or 0), 2)
            except (TypeError, ValueError):
                monto = 0
            proveedor = (request.form.get("proveedor", "") or "").strip().upper()
            if not fecha:
                error = "Indique la fecha de devengado."
            elif not proveedor:
                error = "Indique el nombre / proveedor de la planilla."
            elif monto <= 0:
                error = "Indique el Monto de Planilla (mayor a S/ 0.00)."
            if error is None:
                if g is None:
                    n_orden = (db.session.query(db.func.coalesce(
                        db.func.max(Gasto.orden), 0)).scalar()) + 1
                    g = Gasto(tipo_doc="PLLA", num_doc=num_doc, clasificador=clasif,
                              componente=comp, mes=mes, anio=anio,
                              devengado=True, orden=n_orden)
                    db.session.add(g)
                else:
                    # Mantener el gasto en el mes de la planilla. Solo actualizar la fecha de devengado.
                    if g.mes != mes or g.anio != anio:
                        g.mes = mes
                        g.anio = anio
                g.fecha = fecha
                if hasattr(g, "fecha_devengado"):
                    g.fecha_devengado = fecha
                g.siaf = siaf
                g.num_doc = num_doc
                g.proveedor = proveedor
                g.devengado = True
                if not g.detalles:
                    g.detalles.append(GastoDetalle(orden=1))
                d = g.detalles[0]
                d.detalle = (f"PLANILLA DE PAGO CORRESPONDIENTE AL MES DE "
                             f"{MESES[mes - 1]} {anio}")
                d.und = "PLLA"
                d.cantidad = 1
                d.precio_unitario = monto
                for t in trabajadores:
                    if not t.devengado:
                        t.devengado = True
                db.session.commit()
                flash(f"Planilla de {tipo.capitalize()} devengada por "
                      f"S/ {monto:,.2f}.", "success")
                return redirect(url_for("tareo", mes=mes, anio=anio))
        tmpl = "_tareo_devengar_form.html" if es_modal else "tareo_devengar.html"
        if error:
            return render_template(tmpl, p=p, mes=mes, anio=anio, tipo=tipo,
                                   g=g, MESES=MESES, error=error), 400
        return render_template(tmpl, p=p, mes=mes, anio=anio, tipo=tipo,
                               g=g, MESES=MESES, error=error)

    @app.route("/tareo/desdevengar", methods=["POST"])
    def tareo_desdevengar():
        """Retira el devengado de la planilla: elimina el gasto PLLA del panel."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        tipo = (request.form.get("tipo", "") or "").strip().upper()
        if tipo not in ("OBRERO", "TECNICO"):
            return redirect(url_for("tareo", mes=mes, anio=anio))
        comp = "Costo Directo" if tipo == "OBRERO" else "Gastos Generales"
        g = gasto_planilla(comp, mes, anio)
        if g:
            db.session.delete(g)
        for t in (Trabajador.query
                  .filter(Trabajador.tipo == tipo, Trabajador.mes == mes,
                          Trabajador.anio == anio).all()):
            if t.devengado:
                t.devengado = False
        db.session.commit()
        flash(f"Devengado de la planilla {tipo.capitalize()} retirado.", "info")
        return redirect(url_for("tareo", mes=mes, anio=anio))

    @app.route("/tareo/imprimir")
    def tareo_imprimir():
        """Vista imprimible institucional del tareo/planilla mensual."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        tipo = request.args.get("tipo", "").strip().upper()
        if tipo not in ("OBRERO", "TECNICO"):
            tipo = ""
        calendario = calendario_mes(anio, mes)
        obreros = (Trabajador.query
                   .filter(Trabajador.tipo == "OBRERO",
                           Trabajador.mes == mes, Trabajador.anio == anio)
                   .order_by(Trabajador.nombre).all())
        tecnicos = (Trabajador.query
                    .filter(Trabajador.tipo == "TECNICO",
                            Trabajador.mes == mes, Trabajador.anio == anio)
                    .order_by(Trabajador.nombre).all())
        if tipo == "OBRERO":
            tecnicos = []
        elif tipo == "TECNICO":
            obreros = []
        resumen_obreros, total_dias_obreros = resumen_tareo(obreros, calendario)
        resumen_tecnicos, total_dias_tecnicos = resumen_tareo(tecnicos, calendario)
        return render_template("tareo_imprimir.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, calendario=calendario,
                               obreros=obreros, tecnicos=tecnicos,
                               resumen_obreros=resumen_obreros,
                               resumen_tecnicos=resumen_tecnicos,
                               total_dias_obreros=total_dias_obreros,
                               total_dias_tecnicos=total_dias_tecnicos)

    @app.route("/tareo/planilla/opciones")
    def planilla_opciones():
        """Popup con las dos modalidades de generacion de la planilla de pagos
        para la seccion activa (obrero o tecnico)."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        seccion = request.args.get("seccion", "obrero").strip().lower()
        if seccion not in ("obrero", "tecnico"):
            seccion = "obrero"
        return render_template("_planilla_opciones.html", p=p, mes=mes, anio=anio,
                               seccion=seccion,
                               MESES=MESES, tabla=tabla_civil(anio))

    @app.route("/tareo/planilla/imprimir")
    def planilla_imprimir():
        """Planilla de pagos imprimible por seccion (obrero o tecnico),
        con o sin beneficios/descuentos de ley."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        opcion = request.args.get("opcion", "sin").strip().lower()
        if opcion not in ("sin", "con"):
            opcion = "sin"
        seccion = request.args.get("seccion", "obrero").strip().lower()
        if seccion not in ("obrero", "tecnico"):
            seccion = "obrero"
        con_beneficios = opcion == "con"
        calendario = calendario_mes(anio, mes)
        filas_obreros, filas_tecnicos = [], []
        tot_obreros = {"ingresos": 0, "descuentos": 0, "neto": 0}
        tot_tecnicos = {"ingresos": 0, "descuentos": 0, "neto": 0}
        if seccion == "obrero":
            obreros = (Trabajador.query
                       .filter(Trabajador.tipo == "OBRERO",
                               Trabajador.mes == mes, Trabajador.anio == anio)
                       .order_by(Trabajador.nombre).all())
            filas_obreros = [calcular_obrero(t, calendario, anio, mes, con_beneficios)
                             for t in obreros]
            tot_obreros = {
                "ingresos": round(sum(f["ingresos"] for f in filas_obreros), 2),
                "pension": round(sum(f["pension"] for f in filas_obreros), 2),
                "conaf": round(sum(f["conaf"] for f in filas_obreros), 2),
                "neto": round(sum(f["neto"] for f in filas_obreros), 2),
            }
        else:
            tecnicos = (Trabajador.query
                        .filter(Trabajador.tipo == "TECNICO",
                                Trabajador.mes == mes, Trabajador.anio == anio)
                        .order_by(Trabajador.nombre).all())
            filas_tecnicos = [calcular_tecnico(t, calendario, anio, con_beneficios)
                              for t in tecnicos]
            tot_tecnicos = {
                "ingresos": round(sum(f["ingresos"] for f in filas_tecnicos), 2),
                "descuentos": round(sum(f["descuentos"] for f in filas_tecnicos), 2),
                "neto": round(sum(f["neto"] for f in filas_tecnicos), 2),
            }
        return render_template("planilla_imprimir.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, calendario=calendario,
                               seccion=seccion, con_beneficios=con_beneficios,
                               filas_obreros=filas_obreros,
                               filas_tecnicos=filas_tecnicos,
                               tot_obreros=tot_obreros, tot_tecnicos=tot_tecnicos,
                               tabla=tabla_civil(anio),
                               TABLA_CIVIL_POR_ANIO=TABLA_CIVIL_POR_ANIO)

    @app.route("/tareo/nuevo", methods=["GET", "POST"])
    def trabajador_nuevo():
        p = get_proyecto()
        tipo = (request.args.get("tipo") or request.form.get("tipo", "OBRERO") or "OBRERO").strip().upper()
        if tipo not in ("OBRERO", "TECNICO"):
            tipo = "OBRERO"
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        comp = "Costo Directo" if tipo == "OBRERO" else "Gastos Generales"
        if gasto_planilla(comp, mes, anio) and not es_super_actual():
            flash("La planilla ya está devengada. No se puede agregar trabajadores al tareo.", "error")
            return redirect(url_for("tareo", mes=mes, anio=anio))
        return trabajador_form(None)

    @app.route("/tareo/editar/<int:tid>", methods=["GET", "POST"])
    def trabajador_editar(tid):
        t = db.session.get(Trabajador, tid)
        if t:
            comp = "Costo Directo" if t.tipo == "OBRERO" else "Gastos Generales"
            if gasto_planilla(comp, t.mes, t.anio) and not es_super_actual():
                flash("La planilla ya está devengada. No se puede modificar el tareo.", "error")
                return redirect(url_for("tareo", mes=t.mes, anio=t.anio))
        return trabajador_form(tid)

    @app.route("/tareo/eliminar/<int:tid>", methods=["POST"])
    def trabajador_eliminar(tid):
        t = db.session.get(Trabajador, tid)
        if t:
            comp = "Costo Directo" if t.tipo == "OBRERO" else "Gastos Generales"
            if gasto_planilla(comp, t.mes, t.anio) and not es_super_actual():
                flash("La planilla ya está devengada. No se puede eliminar trabajadores del tareo.", "error")
                return redirect(url_for("tareo", mes=t.mes, anio=t.anio))
            mes, anio, tipo = t.mes, t.anio, t.tipo
            db.session.delete(t)
            db.session.commit()
            flash(f"Registro de {t.nombre} eliminado del tareo.", "info")
            return redirect(url_for("tareo", mes=mes, anio=anio))
        return redirect(url_for("tareo"))

    def trabajador_form(tid):
        p = get_proyecto()
        t = (db.session.get(Trabajador, tid) if tid
             else Trabajador(tipo=(request.args.get("tipo") or "OBRERO"),
                             fecha_nacimiento=None, fecha_inicio=None,
                             mes=p.mes_actual, anio=p.anio))
        if tid and t is None:
            abort(404)
        if t:
            comp = "Costo Directo" if t.tipo == "OBRERO" else "Gastos Generales"
            if gasto_planilla(comp, t.mes, t.anio) and not es_super_actual():
                flash("La planilla ya está devengada. No se puede modificar el tareo.", "error")
                return redirect(url_for("tareo", mes=t.mes, anio=t.anio))
        es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
        error = None
        if request.method == "POST":
            mes_previo, anio_previo = (t.mes, t.anio) if tid else (None, None)
            t.tipo = (request.form.get("tipo", "OBRERO") or "OBRERO").upper()
            cargo_previo = t.cargo if tid else None
            t.nombre = request.form.get("nombre", "").strip().upper()
            t.dni = request.form.get("dni", "").strip()
            t.cargo = request.form.get("cargo", "").strip().upper()
            t.sexo = (request.form.get("sexo", "M") or "M").upper()
            t.fecha_nacimiento = parse_fecha(request.form.get("fecha_nacimiento"))
            t.fecha_inicio = parse_fecha(request.form.get("fecha_inicio"))
            try:
                t.mes = int(request.form.get("mes", p.mes_actual))
                t.anio = int(request.form.get("anio", p.anio))
            except ValueError:
                pass
            t.aporte = (request.form.get("aporte", "AFP") or "AFP").strip().upper()
            if t.aporte not in ("AFP", "ONP"):
                t.aporte = "AFP"
            try:
                t.sueldo_mensual = round(float(request.form.get("sueldo_mensual", 0) or 0), 2)
            except (TypeError, ValueError):
                t.sueldo_mensual = 0.0
            cargos_validos = CARGOS_OBRERO if t.tipo == "OBRERO" else CARGOS_TECNICO
            if not t.nombre:
                error = "Debe indicar el nombre completo del trabajador."
            elif not t.dni or not t.dni.isdigit() or len(t.dni) != 8:
                error = "El DNI debe tener 8 dígitos numéricos."
            elif t.tipo not in ("OBRERO", "TECNICO"):
                error = "Tipo de personal no válido."
            elif t.cargo not in cargos_validos and (not tid or t.cargo != cargo_previo):
                error = (f"El cargo debe ser uno de: {', '.join(cargos_validos)}.")
            elif (t.fecha_inicio and t.anio and t.mes
                    and (t.fecha_inicio.year > t.anio
                         or (t.fecha_inicio.year == t.anio
                             and t.fecha_inicio.month > t.mes))):
                error = "La fecha de inicio no puede ser posterior al mes tareado."
            else:
                if tid and (mes_previo, anio_previo) != (t.mes, t.anio):
                    t.dias_lista = []
                if t.fecha_inicio and t.fecha_inicio.year == t.anio and t.fecha_inicio.month == t.mes:
                    n_dias = len(calendario_mes(t.anio, t.mes))
                    t.dias_lista = [d for d in t.dias_lista if d >= t.fecha_inicio.day and d <= n_dias]
                duplicado = (Trabajador.query
                             .filter(Trabajador.dni == t.dni,
                                     Trabajador.mes == t.mes,
                                     Trabajador.anio == t.anio,
                                     Trabajador.id != t.id)
                             .first())
                if duplicado:
                    error = (f"El DNI {t.dni} ({duplicado.nombre}) ya está "
                             f"registrado en {MESES[t.mes - 1]} {t.anio}.")
            if error is None:
                if not tid:
                    db.session.add(t)
                db.session.commit()
                flash(f"Registro de {t.nombre} guardado en el tareo.", "success")
                return redirect(url_for("tareo", mes=t.mes, anio=t.anio))
        status = 400 if (es_modal and error) else 200
        return render_template("_trabajador_form.html", t=t, p=p, MESES=MESES,
                               CARGOS_OBRERO=CARGOS_OBRERO,
                               CARGOS_TECNICO=CARGOS_TECNICO,
                               error=error), status

    # ------------------------- FORMATOS -------------------------------
    @app.route("/formatos")
    def formatos():
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        secciones, total, clasif_cols = f05_datos(mes, anio)
        rows = fe06_rows()
        resumen = fe06_resumen(rows)
        fe06_totales_mensual = [round(sum(r["mensual"][i] for r in resumen.values()), 2)
                                for i in range(12)]
        sintesis = fe06_sintesis(mes, anio)
        return render_template("formatos.html", p=p, mes=mes, anio=anio, MESES=MESES,
                               secciones=secciones, f05_total=total,
                               clasif_cols=clasif_cols,
                               fe06_rows=rows, fe06_resumen=resumen,
                               fe06_totales_mensual=fe06_totales_mensual,
                               fe06_sintesis=sintesis,
                               meses_activos=meses_con_ejecucion(anio),
                               meses_vis=meses_visibles(anio, mes))

    @app.route("/formatos/actividades", methods=["GET", "POST"])
    def formatos_actividades():
        """Gestiona la seccion II (Actividades Ejecutadas) del Resumen Financiero.

        GET (modal) lista las actividades del mes/anio; POST reemplaza la lista
        completa: se conservan los ids existentes, se actualizan las
        descripciones editadas y se eliminan las marcadas para quitar.
        """
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        if request.method == "POST":
            ids = request.form.getlist("actividad_id")
            descs = request.form.getlist("actividad_desc")
            ActividadEjecutada.query.filter_by(mes=mes, anio=anio).delete()
            orden = 0
            for i, desc in enumerate(descs):
                desc = (desc or "").strip()
                if not desc:
                    continue
                orden += 1
                aid = ids[i] if i < len(ids) else ""
                a = (db.session.get(ActividadEjecutada, int(aid))
                     if aid.isdigit() else None)
                if a is None:
                    a = ActividadEjecutada(mes=mes, anio=anio)
                a.descripcion = desc
                a.orden = orden
                db.session.add(a)
            db.session.commit()
            flash("Actividades ejecutadas guardadas correctamente.", "success")
            return redirect(url_for("formatos", mes=mes, anio=anio))
        es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
        if not es_modal:
            return redirect(url_for("formatos", mes=mes, anio=anio))
        return render_template("_actividades_form.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, actividades=actividades_mes(mes, anio))

    def _manifiesto_ctx(p, mes, anio):
        """Cabecera, secciones y total del Manifiesto de Gasto (reutilizable)."""
        # Cabecera institucional y datos generales
        ubicacion = " - ".join(x for x in [p.distrito, p.provincia, p.departamento] if x)
        # Correlativo del manifiesto: inicia en el mes en que se inicio el ingreso
        # de datos (primer mes con gastos devengados del anio) y aumenta cada mes
        # (Marzo N° 001, Abril N° 002, Mayo N° 003, Junio N° 004, ...).
        n_manifiesto = max(1, mes - mes_inicio_manifiesto(anio) + 1)
        hdr = {
            "entidad": p.entidad,
            "unidad": p.unidad_ejecutora,
            "proyecto": p.nombre,
            "cui": p.cui,
            "meta": p.meta,
            "fuente": p.fuente,
            "ubicacion": ubicacion,
            "modalidad": "ADMINISTRACIÓN DIRECTA",
            "residente": p.residente,
            "supervisor": p.supervisor,
            "asistente": p.asistente,
            "periodo": f"{MESES[mes-1]} - {anio}",
            "n_manifiesto": f"{n_manifiesto:03d}",
            "logo_path": p.logo_path or "",
            "cip_supervisor": p.cip_supervisor or "",
            "cip_residente": p.cip_residente or "",
        }

        # Filas financieras agrupadas por rubro (componente) y clasificador
        orden_comp = ["Costo Directo", "Gastos Generales", "Gastos de Supervisión",
                      "Elaboración de Expediente Técnico", "Liquidación de Obra"]
        grupos = {}
        for g in gastos_mes(mes, anio, devengado=True):
            key = (g.componente or "", g.clasificador or "")
            gr = grupos.setdefault(key, {"componente": g.componente or "",
                                         "clasificador": g.clasificador or "",
                                         "filas": [], "subtotal": 0.0})
            # Misma orden (SIAF + tipo + numero + proveedor) = una sola linea de proveedor.
            clave_orden = (g.siaf or "", g.tipo_doc or "", g.num_doc or "",
                           g.proveedor or "")
            first = gr.get("_ultima_orden") != clave_orden
            gr["_ultima_orden"] = clave_orden
            for idx_d, d in enumerate(g.detalles):
                gr["filas"].append({
                    "fecha": g.fecha.strftime("%d/%m/%Y") if g.fecha else "",
                    "siaf": g.siaf or "", "tipo_doc": g.tipo_doc or "",
                    "num_doc": g.num_doc or "", "proveedor": g.proveedor or "",
                    "detalle": d.detalle, "und": d.und or "",
                    "cantidad": d.cantidad, "pu": d.precio_unitario,
                    "importe": d.importe, "prov_first": first and idx_d == 0,
                })
                gr["subtotal"] += d.importe

        def orden_seccion(item):
            comp, clas = item
            ci = orden_comp.index(comp) if comp in orden_comp else len(orden_comp)
            return (ci, clas)

        secciones = []
        for key in sorted(grupos, key=orden_seccion):
            gr = grupos[key]
            gr.pop("_ultima_orden", None)
            gr["subtotal"] = round(gr["subtotal"], 2)
            gr["label"] = (f"{gr['componente'].upper()} - "
                           f"{cls_nombre(p, gr['clasificador'])}")
            prov_cont = 0
            for fila in gr["filas"]:
                if fila["prov_first"]:
                    prov_cont += 1
                fila["prov_num"] = prov_cont
            secciones.append(gr)

        total_gral = round(total_gastos_mes(mes, anio, devengado=True), 2)
        return hdr, secciones, total_gral

    @app.route("/formatos/manifiesto/imprimir", methods=["GET"])
    def imprimir_manifiesto():
        """Plantilla imprimible institucional del Manifiesto de Gasto con datos reales."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        hdr, secciones, total_gral = _manifiesto_ctx(p, mes, anio)
        return render_template("manifiesto_imprimir.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, hdr=hdr, secciones=secciones,
                               total_gral=total_gral)

    # ── Helper para headers de Excel (coincidentes con print.css) ──
    def _build_xl_header(ws, ncols, title, subtitle, data, logosrc,
                         info_pairs, responsables, extra_right=None,
                         title_font_size=16, logo_w=60, logo_h=60,
                         header_heights=None, info_cols=None):
        """Encabezado Excel limpio en 2 secciones (delegado a exportadores_excel)."""
        return build_xl_header(
            ws, ncols, title, subtitle, data, logosrc,
            info_pairs, responsables, extra_right=extra_right,
            title_font_size=title_font_size, logo_w=logo_w, logo_h=logo_h,
            header_heights=header_heights, info_cols=info_cols,
            tema=get_proyecto().tema or ""
        )

    @app.route("/formatos/manifiesto/excel")
    def manifiesto_excel():
        """Genera archivo .xlsx del Manifiesto de Gasto fiel a la hoja de impresión."""
        import math
        from openpyxl import Workbook
        from openpyxl.styles import (Font, PatternFill, Alignment, Border, Side,
                                     numbers)
        from openpyxl.drawing.image import Image as XlImage
        from openpyxl.utils import get_column_letter

        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio

        ubicacion = " - ".join(x for x in [p.distrito, p.provincia, p.departamento] if x)
        n_manifiesto = max(1, mes - mes_inicio_manifiesto(anio) + 1)
        hdr = {
            "entidad": p.entidad or "",
            "unidad": p.unidad_ejecutora or "",
            "proyecto": p.nombre or "",
            "cui": p.cui or "",
            "meta": p.meta or "",
            "fuente": p.fuente or "",
            "ubicacion": ubicacion,
            "modalidad": "ADMINISTRACIÓN DIRECTA",
            "residente": p.residente or "",
            "supervisor": p.supervisor or "",
            "asistente": p.asistente or "",
            "periodo": f"{MESES[mes-1]} - {anio}",
            "n_manifiesto": f"{n_manifiesto:03d}",
            "logo_path": p.logo_path or "",
            "cip_supervisor": p.cip_supervisor or "",
            "cip_residente": p.cip_residente or "",
        }

        orden_comp = ["Costo Directo", "Gastos Generales", "Gastos de Supervisión",
                      "Elaboración de Expediente Técnico", "Liquidación de Obra"]
        grupos = {}
        for g in gastos_mes(mes, anio, devengado=True):
            key = (g.componente or "", g.clasificador or "")
            gr = grupos.setdefault(key, {"componente": g.componente or "",
                                         "clasificador": g.clasificador or "",
                                         "filas": [], "subtotal": 0.0})
            clave_orden = (g.siaf or "", g.tipo_doc or "", g.num_doc or "",
                           g.proveedor or "")
            first = gr.get("_ultima_orden") != clave_orden
            gr["_ultima_orden"] = clave_orden
            for idx_d, d in enumerate(g.detalles):
                gr["filas"].append({
                    "fecha": g.fecha, "siaf": g.siaf or "", "tipo_doc": g.tipo_doc or "",
                    "num_doc": g.num_doc or "", "proveedor": g.proveedor or "",
                    "detalle": d.detalle, "und": d.und or "",
                    "cantidad": d.cantidad, "pu": d.precio_unitario,
                    "importe": d.importe, "prov_first": first and idx_d == 0,
                })
                gr["subtotal"] += d.importe

        def orden_seccion(item):
            comp, clas = item
            ci = orden_comp.index(comp) if comp in orden_comp else len(orden_comp)
            return (ci, clas)

        secciones = []
        for key in sorted(grupos, key=orden_seccion):
            gr = grupos[key]
            gr.pop("_ultima_orden", None)
            gr["subtotal"] = round(gr["subtotal"], 2)
            gr["label"] = (f"{gr['componente'].upper()} - "
                           f"{cls_nombre(p, gr['clasificador'])}")
            prov_cont = 0
            for fila in gr["filas"]:
                if fila["prov_first"]:
                    prov_cont += 1
                fila["prov_num"] = prov_cont
            secciones.append(gr)

        total_gral = round(total_gastos_mes(mes, anio, devengado=True), 2)
        # ── Colores fieles al print.css (segun el tema elegido) ──
        PE = _temas.paleta_excel(p.tema or "")
        AZUL = PE["AZUL"]
        AZUL_OSC = PE["AZUL_OSC"]
        AZUL_CLARO = PE["AZUL_CLARO"]
        BG = PE["BG"]
        TEXTO2 = PE["TEXTO2"]
        BLANCO = PE["BLANCO"]
        BORDE = PE["BORDE"]

        thin = Side(style="thin", color=AZUL_OSC)
        border_all = Border(left=thin, right=thin, top=thin, bottom=thin)
        thin_gray = Side(style="thin", color=BORDE)
        border_grid = Border(left=thin_gray, right=thin_gray, top=thin_gray,
                             bottom=thin_gray)

        fill_azul = PatternFill("solid", fgColor=AZUL)
        fill_azul_osc = PatternFill("solid", fgColor=AZUL_OSC)
        fill_bg = PatternFill("solid", fgColor=BG)
        fill_rubro = PatternFill("solid", fgColor=PE["TINTE"])
        fill_white = PatternFill("solid", fgColor=BLANCO)

        FN = "Calibri"
        font_title = Font(name=FN, size=16, bold=True, color=AZUL)
        font_entity = Font(name=FN, size=11, bold=True, color=AZUL_OSC)
        font_sub = Font(name=FN, size=9, color=TEXTO2)
        font_periodo = Font(name=FN, size=10, bold=True, color=AZUL)
        font_num_doc = Font(name=FN, size=10, bold=True, color=AZUL)
        font_label = Font(name=FN, size=8, bold=True, color=AZUL_OSC)
        font_val = Font(name=FN, size=10)
        font_th = Font(name=FN, size=8, bold=True, color=BLANCO)
        font_td = Font(name=FN, size=9)
        font_rubro = Font(name=FN, size=9, bold=True, color=AZUL_OSC)
        font_subtotal = Font(name=FN, size=9, bold=True, color=AZUL_OSC)
        font_total = Font(name=FN, size=10, bold=True, color=BLANCO)
        font_firma_nom = Font(name=FN, size=10, bold=True)
        font_firma_cargo = Font(name=FN, size=8, bold=True, color=AZUL_OSC)
        font_firma_reg = Font(name=FN, size=8, color=TEXTO2)

        align_center = Alignment(horizontal="center", vertical="center", wrap_text=True)
        align_left = Alignment(horizontal="left", vertical="center", wrap_text=True)
        align_right = Alignment(horizontal="right", vertical="center", wrap_text=True)
        align_right_num = Alignment(horizontal="right", vertical="center")
        align_center_nw = Alignment(horizontal="center", vertical="center")
        align_left_nw = Alignment(horizontal="left", vertical="center")

        wb = Workbook()
        # Las celdas con SUM/ROUND deben recalcularse incluso en visores que
        # no recalculan automáticamente al abrir el libro.
        wb.calculation.fullCalcOnLoad = True
        wb.calculation.forceFullCalc = True
        ws = wb.active
        ws.title = "Manifiesto"
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.page_margins.left = 1.0
        ws.page_margins.right = 1.0
        ws.page_margins.top = 0.4
        ws.page_margins.bottom = 0.5
        ws.print_options.horizontalCentered = False
        ws.sheet_view.view = "pageBreakPreview"
        ws.sheet_view.showGridLines = False

        # Columnas ampliadas para ocupar todo el ancho de la hoja A4
        # Priorizar Nombre/Proveedor y Detalle del Gasto
        col_widths = {"A": 4, "B": 9, "C": 8, "D": 7, "E": 6,
                      "F": 28, "G": 42, "H": 5, "I": 7, "J": 11, "K": 14}
        for letter, w in col_widths.items():
            ws.column_dimensions[letter].width = w
        for c in ['I','J','K']:
            ws.column_dimensions[c].number_format = '#,##0.00'

        # ── ENCABEZADO (fiel al print.css) ──
        logo_file = os.path.join(app.root_path, "static", hdr["logo_path"]) if hdr["logo_path"] else None
        nc_m = 11  # A-K
        info_pairs = [
            [("Proyecto", hdr["proyecto"])],
            [("Código Único", hdr["cui"]), ("Correlativo Meta", hdr["meta"])],
            [("Fuente Financ.", hdr["fuente"]), ("Modalidad", hdr["modalidad"])],
            [("Ubicación", hdr["ubicacion"]), ("Residente de Obra", hdr["residente"])],
            [("Supervisor de Obra", hdr["supervisor"]), ("Admin. de Obra", hdr["asistente"])],
        ]
        font_num_doc = Font(name=FN, size=10, bold=True, color=AZUL)
        tabla_start = _build_xl_header(
            ws, nc_m,
            "Manifiesto de Gasto",
            hdr["modalidad"],
            {"entidad": hdr["entidad"], "unidad": hdr["unidad"],
             "periodo": hdr["periodo"], "doc_code": "MANIFIESTO"},
            logo_file, info_pairs, [],
            extra_right={
                1: (f"N° {hdr['n_manifiesto']}", font_num_doc),
                2: ("PERÍODO:", Font(name=FN, size=9, bold=True, color=AZUL)),
                3: (hdr["periodo"], font_periodo),
            },
            header_heights={'project': 40, 'pair': 15})

        # ── Filas 1-12 = encabezado fijo (se repite en cada página) ──
        # La fila 5 es la franja de marca (altura definida en build_xl_header).
        ws.row_dimensions[11].height = 7
        ws.print_title_rows = "1:12"

        # ── TABLA FINANCIERA ──

        headers = ["N°", "Fecha", "SIAF", "Tipo Doc", "N°",
                    "Nombre / Proveedor", "Detalle del Gasto", "Und.",
                    "Cant.", "P. Unitario", "Total"]
        for j, h in enumerate(headers, 1):
            c = ws.cell(row=tabla_start, column=j, value=h)
            c.font = font_th
            c.fill = fill_azul
            c.alignment = align_center
            c.border = border_all
        ws.row_dimensions[tabla_start].height = 22

        r = tabla_start + 1
        subtotal_rows = []
        for s in secciones:
            # Fila de rubro
            ws.merge_cells(f"A{r}:K{r}")
            c = ws.cell(row=r, column=1, value=s["label"])
            c.font = font_rubro
            c.fill = fill_rubro
            c.alignment = align_left
            c.border = border_all
            ws.row_dimensions[r].height = 20
            r += 1

            sec_data_start = r
            for f in s["filas"]:
                prov_num = f["prov_num"] if f["prov_first"] else ""
                fecha_str = f["fecha"].strftime("%d/%m/%Y") if f["prov_first"] and f["fecha"] else ""
                siaf = f["siaf"] if f["prov_first"] else ""
                tipo_doc = f["tipo_doc"] if f["prov_first"] else ""
                num_doc = f["num_doc"] if f["prov_first"] else ""
                proveedor = f["proveedor"] if f["prov_first"] else ""

                vals = [prov_num, fecha_str, siaf, tipo_doc, num_doc,
                        proveedor, f["detalle"], f["und"],
                        f["cantidad"], f["pu"], f"=ROUND(I{r}*J{r},2)"]
                aligns = [align_center_nw, align_left_nw, align_left, align_center_nw,
                          align_center_nw, align_left, align_left, align_center_nw,
                          align_right_num, align_right_num, align_right_num]
                for j, (v, al) in enumerate(zip(vals, aligns), 1):
                    c = ws.cell(row=r, column=j, value=v)
                    c.font = font_td
                    c.alignment = al
                    # Solo aplicar borde si la celda tiene contenido
                    if v is not None and v != "":
                        c.border = border_grid
                    if j in (9, 10) and v:
                        # Cantidad y P.U. admiten hasta 6 decimales; la columna
                        # 11 es una fórmula y siempre se muestra con 2.
                        try:
                            fv = float(v)
                            if abs(fv * 1000000 - round(fv * 1000000)) > 1e-9:
                                c.number_format = '#,##0.000000'
                            else:
                                c.number_format = '#,##0.00'
                        except (TypeError, ValueError):
                            c.number_format = '#,##0.000000'
                    elif j == 11:
                        c.number_format = '#,##0.00'
                    # Altura: líneas según ancho de col (G=34, F=22) × 14pt
                    v_texto = str(f["detalle"] or "")
                    v_prov = str(proveedor or "")
                    h_texto = math.ceil(len(v_texto) / 37) * 14 if v_texto else 0
                    h_prov = math.ceil(len(v_prov) / 24) * 14 if v_prov else 0
                    ws.row_dimensions[r].height = max(h_texto, h_prov, 18)
                r += 1

            # Subtotal
            ws.merge_cells(f"A{r}:J{r}")
            c_lbl = ws.cell(row=r, column=1,
                            value=f"SUBTOTAL {s['label'].upper()} S/.")
            c_lbl.font = font_subtotal
            c_lbl.fill = fill_bg
            c_lbl.alignment = Alignment(horizontal="right", vertical="center")
            c_lbl.border = border_all
            for col in range(2, 11):
                ws.cell(row=r, column=col).fill = fill_bg
                ws.cell(row=r, column=col).border = border_all
            c_val = ws.cell(row=r, column=11,
                            value=f"=SUM(K{sec_data_start}:K{r-1})")
            c_val.font = font_subtotal
            c_val.fill = fill_bg
            c_val.alignment = align_right_num
            c_val.border = border_all
            c_val.number_format = '#,##0.00'
            subtotal_rows.append(r)
            ws.row_dimensions[r].height = 20
            r += 1

        if not secciones:
            ws.merge_cells(f"A{r}:K{r}")
            c = ws.cell(row=r, column=1,
                        value="SIN GASTOS DEVENGADOS PARA EL PERÍODO")
            c.font = font_rubro
            c.fill = fill_rubro
            c.alignment = align_center
            c.border = border_all
            r += 1

        # Total general
        ws.merge_cells(f"A{r}:J{r}")
        c_lbl = ws.cell(row=r, column=1, value="TOTAL GENERAL S/.")
        c_lbl.font = font_total
        c_lbl.fill = fill_azul_osc
        c_lbl.alignment = Alignment(horizontal="right", vertical="center")
        c_lbl.border = border_all
        for col in range(2, 11):
            ws.cell(row=r, column=col).fill = fill_azul_osc
            ws.cell(row=r, column=col).border = border_all
        # Suma todas las filas de subtotales
        grand_val = (f"=SUM(" + ",".join(f"K{sr}" for sr in subtotal_rows) + ")"
                     ) if subtotal_rows else total_gral
        c_val = ws.cell(row=r, column=11, value=grand_val)
        c_val.font = font_total
        c_val.fill = fill_azul_osc
        c_val.alignment = align_right_num
        c_val.border = border_all
        c_val.number_format = '#,##0.00'
        ws.row_dimensions[r].height = 24
        r += 1

        # ── FIRMAS ──
        firmas_row = r + 3
        # Espacio antes de las firmas (p.ej. fila 40 → 45pt)
        ws.row_dimensions[firmas_row - 3].height = 45
        firmas = [
            (hdr["residente"], "Residente de Obra",
             f"CIP: {hdr['cip_residente']}" if hdr["cip_residente"] else ""),
            (hdr["supervisor"], "Supervisor de Obra",
             f"CIP: {hdr['cip_supervisor']}" if hdr["cip_supervisor"] else ""),
            (p.administrador_obra or p.asistente or "",
             "V°B° Administración / Entidad", ""),
        ]
        for idx, (nombre, cargo, reg) in enumerate(firmas):
            col = 1 + idx * 4
            ws.merge_cells(start_row=firmas_row, start_column=col,
                           end_row=firmas_row, end_column=col + 2)

            # Línea de firma (borde superior para simular la línea)
            c_line = ws.cell(row=firmas_row, column=col)
            c_line.border = Border(
                top=Side(style="thin", color=AZUL),
                bottom=Side(style=None)
            )
            # Apply border to all cells in merged range
            for merge_col in range(col, col + 3):
                ws.cell(row=firmas_row, column=merge_col).border = Border(
                    top=Side(style="thin", color=AZUL)
                )

            # Línea de firma compacta (8pt)
            ws.row_dimensions[firmas_row].height = 8

            # Nombre
            r_nom = firmas_row + 1
            ws.merge_cells(start_row=r_nom, start_column=col,
                           end_row=r_nom, end_column=col + 2)
            c_nom = ws.cell(row=r_nom, column=col, value=nombre)
            c_nom.font = font_firma_nom
            c_nom.alignment = Alignment(horizontal="center", vertical="bottom",
                                        wrap_text=True)
            ws.row_dimensions[r_nom].height = 20

            # Cargo
            r_cargo = r_nom + 1
            ws.merge_cells(start_row=r_cargo, start_column=col,
                           end_row=r_cargo, end_column=col + 2)
            c_cargo = ws.cell(row=r_cargo, column=col, value=cargo)
            c_cargo.font = font_firma_cargo
            c_cargo.alignment = Alignment(horizontal="center", vertical="top")
            ws.row_dimensions[r_cargo].height = 16

            # Registro
            if reg:
                r_reg = r_cargo + 1
                ws.merge_cells(start_row=r_reg, start_column=col,
                               end_row=r_reg, end_column=col + 2)
                c_reg = ws.cell(row=r_reg, column=col, value=reg)
                c_reg.font = font_firma_reg
                c_reg.alignment = Alignment(horizontal="center", vertical="top")
                ws.row_dimensions[r_reg].height = 14

        # ── Ajustes finales ──
        ws.print_area = f"A1:K{firmas_row + 4}"
        afinar_hoja(ws, desde_fila=tabla_start, ancho_objetivo=141,
                    min_chars=6, max_chars=42)

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        filename = f"Manifiesto_Gasto_{hdr['periodo'].replace(' ', '_')}.xlsx"
        return send_file(buf, as_attachment=True, download_name=filename,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    # ------------------------- CONFIGURACION --------------------------
    @app.route("/configuracion", methods=["GET", "POST"])
    def configuracion():
        p = get_proyecto()
        if request.method == "POST":
            num = int(request.form.get("num_anios_anteriores", 3) or 3)
            num = max(0, min(3, num))
            p.num_anios_anteriores = num
            p.incluir_anios_anteriores = num > 0
            # Guardar metas por año
            for yr, attr in [("2023", "meta_ejec2023"), ("2024", "meta_ejec2024"),
                              ("2025", "meta_ejec2025")]:
                try:
                    setattr(p, attr, float(request.form.get(f"meta_{yr}", 0) or 0))
                except ValueError:
                    pass
            db.session.commit()
            # Columnas de ejecución: mapeo inverso (ejec2025 = anio-1, ejec2024 = anio-2, etc.)
            anio = p.anio
            year_cols = {}
            for i in range(1, 4):
                yr = anio - i
                col = f"ejec{yr}"
                year_cols[col] = i  # 1=ejec2025, 2=ejec2024, 3=ejec2023
            incluir_cols = {f"ejec{anio - i}" for i in range(1, num + 1)}
            for key, value in request.form.items():
                if key.startswith("pim_") or key.startswith("et_") or \
                   (key.startswith("ejec20") and key.split("_")[0] in incluir_cols):
                    try:
                        pref, cid = key.split("_", 1)
                        cfg = db.session.get(Presupuesto, int(cid))
                        if cfg:
                            setattr(cfg, "pim2026" if pref == "pim" else pref,
                                    float(value or 0))
                    except (ValueError, TypeError):
                        pass
            db.session.commit()
            from collections import defaultdict
            et_comp = defaultdict(float)
            for cfg in Presupuesto.query.filter(
                    Presupuesto.componente.in_(COMPONENTES_FE06)).all():
                et_comp[cfg.componente] = round(et_comp[cfg.componente] + (cfg.et or 0), 2)
            p.costo_directo = round(et_comp.get("Costo Directo", 0), 2)
            p.gastos_generales = round(et_comp.get("Gastos Generales", 0), 2)
            p.gastos_supervision = round(et_comp.get("Gastos de Supervisión", 0), 2)
            p.elaboracion_expediente = round(et_comp.get("Elaboración de Expediente Técnico", 0), 2)
            p.liquidacion_obra = round(et_comp.get("Liquidación de Obra", 0), 2)
            p.presupuesto_total = round(sum(et_comp.values()), 2)
            db.session.commit()
            flash("Configuración presupuestal guardada.", "success")
            return redirect(url_for("configuracion"))
        orden_detalle = {"PERSONAL": 0, "BIENES": 1, "SERVICIOS": 2,
                         "ELABORACION DE EXPEDIENTE TECNICO": 3,
                         "COSTO DE LIQUIDACION": 4}
        comp_orden = {c: i for i, c in enumerate(COMPONENTES_FE06)}
        # Construir set de detalles válidos: base + extras actuales del proyecto
        base_dets = {det for _, det in PRESUPUESTO_DETALLE}
        raw_ex = getattr(p, "clasificadores_extra", "") or ""
        extra_dets = set()
        try:
            for ex in (json.loads(raw_ex) if raw_ex else []):
                n = (ex.get("nombre") or "").strip().upper()
                if n:
                    extra_dets.add(n)
        except (json.JSONDecodeError, TypeError):
            pass
        valid_dets = base_dets | extra_dets
        # Eliminar filas huérfanas de Presupuesto que ya no corresponden a ningún detalle
        for cfg in Presupuesto.query.all():
            if cfg.detalle not in valid_dets:
                db.session.delete(cfg)
        db.session.flush()
        configs = sorted(Presupuesto.query.all(),
                         key=lambda c: (comp_orden.get(c.componente, 99),
                                        orden_detalle.get(c.detalle, 99)))
        return render_template("configuracion.html", p=p, configs=configs)

    # ------------------------- RESPALDO DE DATOS -----------------------
    @app.route("/respaldo", methods=["GET", "POST"])
    def respaldo():
        actor = usuario_actual()
        es_super = bool(actor and actor.rol == ROL_SUPER)
        p = None if es_super else get_proyecto()
        if request.method == "POST":
            accion = request.form.get("accion")
            if accion == "crear":
                try:
                    dest = crear_respaldo()
                    flash(f"Respaldo creado correctamente: {os.path.basename(dest)}",
                          "success")
                except Exception as e:
                    flash(f"No se pudo crear el respaldo: {e}", "danger")
                return redirect(url_for("respaldo"))
            if accion == "restaurar":
                nombre = request.form.get("archivo", "")
                if nombre not in [r["nombre"] for r in listar_respaldos()]:
                    flash("Archivo de respaldo no válido.", "danger")
                    return redirect(url_for("respaldo"))
                try:
                    pre = restaurar_respaldo(nombre)
                    flash(f"Base de datos restaurada desde {nombre}. Se guardó una copia "
                          f"del estado anterior: {os.path.basename(pre)}", "success")
                except Exception as e:
                    flash(f"No se pudo restaurar el respaldo: {e}", "danger")
                return redirect(url_for("respaldo"))
            if accion == "cargar":
                archivo = request.files.get("archivo_db")
                if not archivo or not archivo.filename:
                    flash("Debe seleccionar un archivo de base de datos.", "danger")
                    return redirect(url_for("respaldo"))
                fname = archivo.filename.strip()
                if not fname.lower().endswith(".db"):
                    flash("El archivo debe ser una base de datos SQLite (.db).", "danger")
                    return redirect(url_for("respaldo"))
                # Nombre seguro: evitar traversal
                safe_name = os.path.basename(fname)
                os.makedirs(RESPALDO_DIR, exist_ok=True)
                dest = os.path.join(RESPALDO_DIR, safe_name)
                archivo.save(dest)
                # Soportar dos formatos: respaldos propios de la app (cifrados con
                # cabecera _MAGIC) y archivos .db SQLite planos. Para validar se
                # normaliza el contenido (descifrando si procede) antes de abrirlo.
                try:
                    with open(dest, "rb") as f:
                        raw = f.read()
                except Exception:
                    raw = b""
                contenido = _descifrar_datos(raw)
                try:
                    import tempfile as _tf
                    tmp = _tf.NamedTemporaryFile(suffix=".db", delete=False)
                    tmp.write(contenido)
                    tmp.close()
                    try:
                        con = sqlite3.connect(tmp.name)
                        try:
                            con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
                        finally:
                            con.close()
                    finally:
                        try:
                            os.remove(tmp.name)
                        except Exception:
                            pass
                except Exception:
                    try:
                        os.remove(dest)
                    except Exception:
                        pass
                    flash("El archivo no es una base de datos SQLite válida.", "danger")
                    return redirect(url_for("respaldo"))
                # Guardar el archivo cifrado UNA sola vez (aunque el original ya
                # viniera cifrado, se reescribe normalizado desde el contenido plano).
                try:
                    with open(dest, "wb") as f:
                        f.write(_cifrar_datos(contenido))
                except Exception:
                    pass
                # Restaurar desde el archivo cargado
                try:
                    pre = restaurar_respaldo(safe_name)
                    flash(f"Base de datos restaurada desde {safe_name}. Se guardó una copia "
                          f"del estado anterior: {os.path.basename(pre)}", "success")
                except Exception as e:
                    flash(f"No se pudo restaurar el respaldo cargado: {e}", "danger")
                return redirect(url_for("respaldo"))
        db_path = ruta_db()
        stats = None
        if os.path.exists(db_path) and not es_super:
            stats = {"ruta": db_path, "tamano": os.path.getsize(db_path),
                     "mod": datetime.fromtimestamp(os.path.getmtime(db_path)),
                     "integridad": verificar_integridad(db_path),
                     "proyecto": Proyecto.query.count(),
                     "presupuesto": Presupuesto.query.count(),
                     "gastos": Gasto.query.count(),
                     "detalles": GastoDetalle.query.count(),
                     "almacen": AlmacenMovimiento.query.count()}
        return render_template("respaldo.html", p=p, stats=stats,
                               respaldos=listar_respaldos(),
                               es_super=es_super,
                               carpeta=RESPALDO_DIR)

    # ------------------------- FORMATOS: IMPRESION --------------------------
    @app.route("/formatos/fe05/imprimir")
    def imprimir_fe05():
        """Vista imprimible del FE-05 Ejecución Presupuestal Mensual."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        secciones, total, clasif_cols = f05_datos(mes, anio)
        return render_template("fe05_imprimir.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, secciones=secciones, total=total,
                               clasif_cols=clasif_cols)

    @app.route("/formatos/fe05/excel")
    def fe05_excel():
        """Genera archivo .xlsx del FE-05 Ejecución Presupuestal Mensual fiel
        al diseño de la hoja de impresión."""
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.drawing.image import Image as XlImage
        from openpyxl.utils import get_column_letter
        import math

        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        secciones, total, clasif_cols = f05_datos(mes, anio)

        # ── Colores fieles al print.css (segun el tema elegido) ──
        PE = _temas.paleta_excel(p.tema or "")
        AZUL = PE["AZUL"]
        AZUL_OSC = PE["AZUL_OSC"]
        AZUL_CLARO = PE["AZUL_CLARO"]
        BG = PE["BG"]
        TEXTO2 = PE["TEXTO2"]
        BLANCO = PE["BLANCO"]
        BORDE = PE["BORDE"]

        thin = Side(style="thin", color=AZUL_OSC)
        border_all = Border(left=thin, right=thin, top=thin, bottom=thin)
        thin_gray = Side(style="thin", color=BORDE)
        border_grid = Border(left=thin_gray, right=thin_gray, top=thin_gray,
                             bottom=thin_gray)

        fill_azul = PatternFill("solid", fgColor=AZUL)
        fill_azul_osc = PatternFill("solid", fgColor=AZUL_OSC)
        fill_bg = PatternFill("solid", fgColor=BG)
        fill_rubro = PatternFill("solid", fgColor=PE["TINTE"])

        FN = "Calibri"
        font_entity = Font(name=FN, size=11, bold=True, color=AZUL_OSC)
        font_sub = Font(name=FN, size=9, color=TEXTO2)
        font_title = Font(name=FN, size=16, bold=True, color=AZUL)
        font_periodo = Font(name=FN, size=10, bold=True, color=AZUL)
        font_label = Font(name=FN, size=8, bold=True, color=AZUL_OSC)
        font_val = Font(name=FN, size=10)
        font_th = Font(name=FN, size=8, bold=True, color=BLANCO)
        font_td = Font(name=FN, size=9)
        font_td_b = Font(name=FN, size=9, bold=True)
        font_rubro = Font(name=FN, size=9, bold=True, color=AZUL_OSC)
        font_subtotal = Font(name=FN, size=9, bold=True, color=AZUL_OSC)
        font_total = Font(name=FN, size=10, bold=True, color=BLANCO)

        align_center = Alignment(horizontal="center", vertical="center",
                                 wrap_text=True)
        align_left = Alignment(horizontal="left", vertical="center",
                               wrap_text=True)
        align_nw = Alignment(horizontal="left", vertical="center",
                             wrap_text=False)
        align_center_nw = Alignment(horizontal="center", vertical="center",
                                    wrap_text=False)
        align_right_num = Alignment(horizontal="right", vertical="center",
                                    wrap_text=False)

        wb = Workbook()
        wb.calculation.fullCalcOnLoad = True
        wb.calculation.forceFullCalc = True
        ws = wb.active
        ws.title = "FE-05"
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.page_margins.left = 0.4
        ws.page_margins.right = 0.4
        ws.page_margins.top = 0.4
        ws.page_margins.bottom = 0.5
        ws.print_options.horizontalCentered = True
        ws.sheet_view.view = "pageBreakPreview"
        ws.sheet_view.showGridLines = False

        ncols = 15 + len(clasif_cols)

        # Anchos en px (total = 1123px para A4 horizontal)
        # Reducir texto para ampliar clasificadores y numeric cols sin ###
        px = [22, 38, 68, 30, 30, 120, 165, 28, 32, 56, 66] \
            + [70] * len(clasif_cols) + [66, 62, 60, 72]
        for j, w in enumerate(px, 1):
            ws.column_dimensions[get_column_letter(j)].width = round(w / 7, 1)

        # Anchos reales de columna (después de asignar widths)
        col_chars = {j: max(3, ws.column_dimensions[get_column_letter(j)].width or 5)
                     for j in range(1, ncols + 1)}

        # ── ENCABEZADO (fiel al print.css) ──
        logo_file = os.path.join(app.root_path, "static", p.logo_path) if p.logo_path else None
        info_pairs = [
            [("Proyecto", p.nombre or "")],
            [("Código Único", p.cui or ""), ("Correlativo Meta", p.meta or "")],
            [("Fuente Financ.", p.fuente or ""), ("Modalidad", "ADMINISTRACIÓN DIRECTA")],
        ]
        responsables = [
            ("Supervisor de Obra", p.supervisor or ""),
            ("Residente de Obra", p.residente or ""),
            ("Admin. de Obra", p.administrador_obra or p.asistente or ""),
        ]
        tabla_start = _build_xl_header(
            ws, ncols,
            "Ejecución Presupuestal Mensual",
            "Total Costo de Construcción por Adm. Directa",
            {"entidad": p.entidad or "", "unidad": p.unidad_ejecutora or "",
             "periodo": f"PERÍODO: {MESES[mes-1]} - {anio}",
             "doc_code": "FE-05"},
            logo_file, info_pairs, responsables,
            header_heights={'resp': 22}, info_cols="left")

        # ── Franja de marca en fila 5 + reducir fila 12 spacer ──
        ws.row_dimensions[12].height = 7

        # ── Auto-ajustar alturas filas 1-11 (encabezado) ──
        def _xl_row_height(texto, col_width_chars, font_size, wrap=True):
            if not wrap or not texto:
                return font_size * 1.6
            chars_por_linea = max(1, int(col_width_chars * 0.85))
            nlineas = max(1, math.ceil(len(str(texto)) / chars_por_linea))
            return max(font_size * 1.6, nlineas * (font_size * 1.6))

        # Fila 1: entidad
        w1 = sum(col_chars.get(j, 9) for j in range(2, ncols))
        ws.row_dimensions[1].height = max(22, _xl_row_height(ws.cell(1, 2).value, w1, 11))
        # Fila 2: unidad
        ws.row_dimensions[2].height = max(16, _xl_row_height(ws.cell(2, 2).value, w1, 9))
        # Fila 3: titulo
        ws.row_dimensions[3].height = max(24, _xl_row_height(ws.cell(3, 2).value, w1, 13))
        # Fila 4: subtitulo
        ws.row_dimensions[4].height = max(16, _xl_row_height(ws.cell(4, 2).value, w1, 9))
        # Fila 6: proyecto
        # Fila 6: proyecto (value in D+)
        w6 = sum(col_chars.get(j, 9) for j in range(4, ncols + 1))
        ws.row_dimensions[6].height = max(17, _xl_row_height(p.nombre, w6, 10))
        # Filas 7-8: info pairs (each value in D:half)
        half = ncols // 2
        w_half = sum(col_chars.get(j, 9) for j in range(4, half + 1))
        for info_idx, row_items in enumerate(info_pairs[1:], start=7):
            txt = max((item[1] for item in row_items),
                      key=lambda x: len(str(x or "")), default="")
            ws.row_dimensions[info_idx].height = max(15, _xl_row_height(txt, w_half, 10))
        # Filas 9-11: responsables (value in D:lastcol)
        resp_w = sum(col_chars.get(j, 9) for j in range(4, ncols + 1))
        for i, (lab, val) in enumerate(responsables):
            ws.row_dimensions[9 + i].height = max(15, _xl_row_height(val, resp_w, 9))

        ws.print_title_rows = f"{tabla_start}:{tabla_start}"
        ws.freeze_panes = f"A{tabla_start + 1}"
        headers = ["N°", "SIAF", "Fecha", "Tipo", "N°", "Proveedor", "Detalle",
                   "Und", "Cant", "P.U", "Importe"] + list(clasif_cols) \
                 + ["Directos", "Grales", "Superv.", "Total"]
        for j, h in enumerate(headers, 1):
            c = ws.cell(row=tabla_start, column=j, value=h)
            c.font = font_th
            c.fill = fill_azul
            c.alignment = align_center
            c.border = border_all
        ws.row_dimensions[tabla_start].height = 30

        r = tabla_start + 1
        subtotal_rows = []
        for s in secciones:
            # Fila de rubro (.fila-rubro)
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=ncols)
            c = ws.cell(row=r, column=1, value=s["label"])
            c.font = font_rubro
            c.alignment = align_left
            for col in range(1, ncols + 1):
                cc = ws.cell(row=r, column=col)
                cc.fill = fill_rubro
                cc.border = border_all
            ws.row_dimensions[r].height = 18
            r += 1
            sec_start = r

            for f in s["filas"]:
                pf = f["prov_first"]
                g, d = f["g"], f["d"]
                vals = [
                    f["prov_num"] if pf else "",
                    g.siaf or "" if pf else "",
                    g.fecha.strftime("%d/%m/%Y") if pf and g.fecha else "",
                    g.tipo_doc or "" if pf else "",
                    g.num_doc or "" if pf else "",
                    g.proveedor or "" if pf else "",
                    d.detalle or "",
                    d.und or "",
                    d.cantidad if d.cantidad else None,
                    d.precio_unitario,
                    d.importe,
                ] + [f["clasif"][cl] if f["clasif"][cl] else "-"
                     for cl in clasif_cols] + [
                    f["directos"] if f["directos"] else "-",
                    f["generales"] if f["generales"] else "-",
                    f["supervision"] if f["supervision"] else "-",
                    d.importe,
                ]
                aligns = [align_center_nw, align_nw, align_center_nw,
                          align_center_nw, align_center_nw, align_left,
                          align_left, align_center_nw]
                for j, v in enumerate(vals, 1):
                    c = ws.cell(row=r, column=j, value=v)
                    if v is not None and v != "":
                        c.border = border_grid
                    if j <= 8:
                        c.font = font_td
                        c.alignment = aligns[j - 1]
                    elif j == ncols:
                        c.font = font_td_b
                        c.alignment = align_right_num
                    else:
                        c.font = font_td
                        c.alignment = align_right_num
                    if isinstance(v, (int, float)):
                        # Cols N°(1), SIAF(2), N°doc(5), CANT(8) = enteros
                        if j in (1, 2, 5, 8):
                            c.number_format = '0'
                        elif j == 10:
                            # P.U.: hasta 6 decimales cuando hay residuo.
                            if abs(float(v) * 1000000 - round(float(v) * 1000000)) > 1e-9:
                                c.number_format = '#,##0.000000'
                            else:
                                c.number_format = '#,##0.00'
                        else:
                            c.number_format = '#,##0.00'
                tc = ws.cell(row=r, column=ncols, value=f"=K{r}")
                tc.number_format = '#,##0.00'
                # Altura de fila: ajustar al contenido más alto
                h = 18
                for j, v in enumerate(vals, 1):
                    if v is None or v == "":
                        continue
                    cw = col_chars.get(j, 9)
                    txt = str(v)
                    # Proveedor (6) y Detalle (7) permiten wrap; resto no
                    if j in (6, 7):
                        chars_linea = max(1, int(cw * 0.85))
                        nlineas = max(1, math.ceil(len(txt) / chars_linea))
                        h = max(h, nlineas * 13)
                    else:
                        h = max(h, 18)
                ws.row_dimensions[r].height = h
                r += 1

            # Subtotal de sección (.fila-sub)
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=10)
            c_lbl = ws.cell(row=r, column=1, value=f"SUBTOTAL {s['label']}")
            c_lbl.font = font_subtotal
            c_lbl.alignment = Alignment(horizontal="right", vertical="center")
            nums = [s["totales"]["total"]] \
                + [s["totales"]["clasif"][cl] for cl in clasif_cols] \
                + [s["totales"]["directos"], s["totales"]["generales"],
                   s["totales"]["supervision"], s["totales"]["total"]]
            for j, v in enumerate(nums):
                col = 11 + j
                if r > sec_start:
                    letra = get_column_letter(col)
                    cc = ws.cell(row=r, column=col,
                                 value=f"=SUM({letra}{sec_start}:{letra}{r - 1})")
                else:
                    cc = ws.cell(row=r, column=col, value=v)
                cc.font = font_subtotal
                cc.alignment = align_right_num
                cc.number_format = '#,##0.00'
            for col in range(1, ncols + 1):
                cc = ws.cell(row=r, column=col)
                cc.fill = fill_bg
                cc.border = border_all
            ws.row_dimensions[r].height = 18
            subtotal_rows.append(r)
            r += 1

        if not secciones:
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=ncols)
            c = ws.cell(row=r, column=1,
                        value="SIN GASTOS DEVENGADOS PARA EL PERÍODO")
            c.font = font_rubro
            c.alignment = align_left
            for col in range(1, ncols + 1):
                cc = ws.cell(row=r, column=col)
                cc.fill = fill_rubro
                cc.border = border_all
            ws.row_dimensions[r].height = 18
            r += 1

        # Total general (.fila-total)
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=10)
        c_lbl = ws.cell(row=r, column=1, value="TOTAL GASTO EJECUTADO")
        c_lbl.font = font_total
        c_lbl.alignment = Alignment(horizontal="right", vertical="center")
        tnums = [total["total"]] + [total["clasif"][cl] for cl in clasif_cols] \
            + [total["directos"], total["generales"], total["supervision"],
               total["total"]]
        for j, v in enumerate(tnums):
            col = 11 + j
            if subtotal_rows:
                cc = ws.cell(row=r, column=col, value="=SUM("
                             + ",".join(f"{get_column_letter(col)}{sr}"
                                        for sr in subtotal_rows) + ")")
            else:
                cc = ws.cell(row=r, column=col, value=v)
            cc.font = font_total
            cc.alignment = align_right_num
            cc.number_format = '#,##0.00'
        for col in range(1, ncols + 1):
            cc = ws.cell(row=r, column=col)
            cc.fill = fill_azul_osc
            cc.border = border_all
        ws.row_dimensions[r].height = 22
        r += 1

        # ── Ajustes finales ──
        ws.print_area = f"A1:{get_column_letter(ncols)}{r}"

        afinar_hoja(ws, desde_fila=tabla_start, ancho_objetivo=195,
                    min_chars=6, max_chars=32)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        filename = f"FE05_Ejecucion_{MESES[mes-1]}_{anio}.xlsx"
        return send_file(buf, as_attachment=True, download_name=filename,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @app.route("/formatos/fe06/imprimir")
    def imprimir_fe06():
        """Vista imprimible del FE-06 Presupuesto vs Ejecutado."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        rows = fe06_rows()
        resumen = fe06_resumen(rows)
        fe06_totales_mensual = [round(sum(r["mensual"][i] for r in resumen.values()), 2)
                                for i in range(12)]
        sintesis = fe06_sintesis(mes, anio)
        return render_template("fe06_imprimir.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, fe06_rows=rows, fe06_resumen=resumen,
                               fe06_totales_mensual=fe06_totales_mensual,
                                fe06_sintesis=sintesis,
                                meses_activos=meses_con_ejecucion(anio),
                                meses_vis=meses_visibles(anio, mes))

    @app.route("/formatos/fe06/excel")
    def fe06_excel():
        """Genera archivo .xlsx del FE-06 Presupuesto vs Ejecutado fiel al
        diseño de la hoja de impresión."""
        from openpyxl import Workbook
        from openpyxl.styles import (Font, PatternFill, Alignment, Border, Side,
                                     numbers)
        from openpyxl.drawing.image import Image as XlImage
        from openpyxl.utils import get_column_letter
        import math

        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        rows = fe06_rows()
        resumen = fe06_resumen(rows)
        fe06_totales_mensual = [round(sum(r["mensual"][i] for r in resumen.values()), 2)
                                for i in range(12)]
        sintesis = fe06_sintesis(mes, anio)
        meses_vis = meses_visibles(anio, mes)
        _num_ant = p.num_anios_anteriores if p.num_anios_anteriores is not None else 3
        _num_ant = max(0, min(3, _num_ant))
        anios_excel = [anio - i for i in range(_num_ant, 0, -1)]
        incluir_anios = bool(anios_excel)

        # ── Colores fieles al print.css (segun el tema elegido) ──
        PE = _temas.paleta_excel(p.tema or "")
        AZUL = PE["AZUL"]
        AZUL_OSC = PE["AZUL_OSC"]
        AZUL_CLARO = PE["AZUL_CLARO"]
        BG = PE["BG"]
        TEXTO2 = PE["TEXTO2"]
        BLANCO = PE["BLANCO"]
        BORDE = PE["BORDE"]

        thin = Side(style="thin", color=AZUL_OSC)
        border_all = Border(left=thin, right=thin, top=thin, bottom=thin)
        thin_gray = Side(style="thin", color=BORDE)
        border_grid = Border(left=thin_gray, right=thin_gray, top=thin_gray,
                             bottom=thin_gray)

        fill_azul = PatternFill("solid", fgColor=AZUL)
        fill_azul_osc = PatternFill("solid", fgColor=AZUL_OSC)
        fill_bg = PatternFill("solid", fgColor=BG)
        fill_rubro = PatternFill("solid", fgColor=PE["TINTE"])
        fill_resp = PatternFill("solid", fgColor=PE["TINTE"])

        FN = "Calibri"
        font_entity = Font(name=FN, size=11, bold=True, color=AZUL_OSC)
        font_sub = Font(name=FN, size=9, color=TEXTO2)
        font_title = Font(name=FN, size=16, bold=True, color=AZUL)
        font_periodo = Font(name=FN, size=10, bold=True, color=AZUL)
        font_label = Font(name=FN, size=8, bold=True, color=AZUL_OSC)
        font_val = Font(name=FN, size=10)
        font_th = Font(name=FN, size=8, bold=True, color=BLANCO)
        font_td = Font(name=FN, size=9)
        font_td_b = Font(name=FN, size=9, bold=True)
        font_rubro = Font(name=FN, size=9, bold=True, color=AZUL_OSC)
        font_total = Font(name=FN, size=10, bold=True, color=BLANCO)

        align_center = Alignment(horizontal="center", vertical="center",
                                 wrap_text=True)
        align_left = Alignment(horizontal="left", vertical="center",
                               wrap_text=True)
        align_right_num = Alignment(horizontal="right", vertical="center")

        wb = Workbook()
        wb.calculation.fullCalcOnLoad = True
        wb.calculation.forceFullCalc = True
        ws = wb.active
        ws.title = "FE-06"
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.page_setup.fitToWidth = 1
        # Con muchas filas, forzar una sola página de alto deja la letra
        # ilegible; se pagina de forma natural como la hoja impresa.
        ws.page_setup.fitToHeight = 0
        ws.page_margins.left = 1.0
        ws.page_margins.right = 1.0
        ws.page_margins.top = 0.4
        ws.page_margins.bottom = 0.5
        ws.print_options.horizontalCentered = False
        ws.sheet_view.view = "pageBreakPreview"
        ws.sheet_view.showGridLines = False

        # ── Columnas de la tabla (segun configuracion del proyecto) ──
        col_pim = 4 + len(anios_excel)
        col_mes_ini = col_pim + 1
        col_ejec = col_mes_ini + len(meses_vis)
        col_pct = col_ejec + 1
        col_saldo = col_ejec + 2
        ncols = max(11, col_saldo + (2 if incluir_anios else 0))

        anchos = {1: 11, 2: 26, 3: 15}
        if incluir_anios:
            for _k in range(4, 4 + len(anios_excel)):
                anchos[_k] = 9
            anchos.update({col_saldo + 1: 11, col_saldo + 2: 12})
        anchos[col_pim] = 11
        for k, _m in enumerate(meses_vis):
            anchos[col_mes_ini + k] = 9
        anchos[col_ejec] = 11
        anchos[col_pct] = 9
        anchos[col_saldo] = 11
        for j in range(1, ncols + 1):
            ws.column_dimensions[get_column_letter(j)].width = anchos.get(j, 9)
        last_col = get_column_letter(ncols)

        # ── ENCABEZADO (fiel al print.css) ──
        logo_file = os.path.join(app.root_path, "static", p.logo_path) if p.logo_path else None
        info_pairs = [
            [("Proyecto", p.nombre or "")],
            [("Código Único", p.cui or ""), ("Correlativo Meta", p.meta or "")],
            [("Fuente Financ.", p.fuente or ""), ("Modalidad", "ADMINISTRACIÓN DIRECTA")],
        ]
        responsables = [
            ("Supervisor de Obra", p.supervisor or ""),
            ("Residente de Obra", p.residente or ""),
            ("Admin. de Obra", p.administrador_obra or p.asistente or ""),
        ]
        tabla_start = _build_xl_header(
            ws, ncols,
            "Cuadro Comparativo Presupuesto Analítico Aprobado y Ejecutado",
            f"Período: {MESES[mes-1]} - {anio}",
            {"entidad": p.entidad or "", "unidad": p.unidad_ejecutora or "",
             "periodo": f"PERÍODO: {MESES[mes-1]} - {anio}",
             "doc_code": "FE-06"},
            logo_file, info_pairs, responsables,
            title_font_size=13,
            header_heights={'entity': 22, 'sub': 16, 'title': 24, 'subtitle': 16,
                            'project': 36, 'pair': 15, 'resp': 16})

        # La fila 5 ya no se elimina: es la franja de marca del encabezado.
        # No usar delete_rows porque desajusta los merges de _build_xl_header.

        # Reducir filas spacer (12=before tabla, 31=before PIM, 38=before EXP, 43=trailing)
        for spacer_row in [12, 31, 38, 43]:
            ws.row_dimensions[spacer_row].height = 7

        # ── Ajustar fila Proyecto (row 6 after header): fusionar B6:L6 ──
        # After hidden row 5, row 6 has Proyecto data from _build_xl_header
        no_border = Border()
        # Unmerge existing merges on row 6
        for m in list(ws.merged_cells.ranges):
            if m.min_row == 6:
                ws.unmerge_cells(str(m))
        # Label en A6
        c5a = ws.cell(row=6, column=1)
        c5a.value = "Proyecto"
        c5a.font = font_label
        c5a.alignment = align_left
        c5a.fill = fill_bg
        c5a.border = border_grid
        # Valor del proyecto: set value FIRST, then merge
        c5b = ws.cell(row=6, column=2)
        c5b.value = p.nombre or ""
        c5b.font = font_val
        c5b.alignment = align_left
        c5b.border = border_grid
        ws.merge_cells(start_row=6, start_column=2, end_row=6, end_column=ncols)
        for cc in range(3, ncols + 1):
            ws.cell(row=6, column=cc).border = border_grid

        # ── Limpiar bordes y merges en responsables cols F-L (6-12) ──
        # _build_xl_header crea merges que se extienden hasta ncols,
        # pero responsables solo deben usar A-E. Unmerge + recrear.
        resp_row_start = 6 + len(info_pairs)  # row 9, 10, 11
        resp_col_end = min(5, ncols)
        def _xl_row_height(texto, col_width_chars, font_size, wrap=True):
            """Calcula altura de fila necesaria para el texto."""
            if not wrap or not texto:
                return font_size * 1.6
            chars_por_linea = max(1, int(col_width_chars * 0.85))
            nlineas = max(1, math.ceil(len(str(texto)) / chars_por_linea))
            return max(font_size * 1.6, nlineas * (font_size * 1.6))

        # Fila 1-4: header (ya con alturas de _build_xl_header)
        # Fila 6: proyecto (B6:L6)
        w6 = sum(anchos.get(j, 9) for j in range(2, ncols + 1))
        h6 = _xl_row_height(p.nombre, w6, 10)
        ws.row_dimensions[6].height = max(17, h6)
        # Filas 7-8: info pairs (half-width)
        mid_w = sum(anchos.get(j, 9) for j in range(1, (ncols + 1) // 2 + 1))
        for info_row_idx, row_items in enumerate(info_pairs[1:], start=7):
            txt = max((item[1] for item in row_items),
                      key=lambda x: len(str(x or "")), default="")
            ws.row_dimensions[info_row_idx].height = max(15, _xl_row_height(txt, mid_w, 10))
        # Filas 9-11: responsables (value width = full row)
        resp_w = sum(anchos.get(j, 9) for j in range(1, ncols + 1))
        for i, (lab, val) in enumerate(responsables):
            ws.row_dimensions[resp_row_start + i].height = max(15, _xl_row_height(val, resp_w, 9))

        # ── Limpiar bordes y merges en responsables cols F-L ──
        for resp_row in range(resp_row_start, resp_row_start + len(responsables)):
            # Unmerge all ranges in this row
            for m in list(ws.merged_cells.ranges):
                if m.min_row == resp_row:
                    ws.unmerge_cells(str(m))
            # Recreate merges: A:B label, C:E value
            ws.merge_cells(f"A{resp_row}:B{resp_row}")
            ws.merge_cells(f"C{resp_row}:{get_column_letter(resp_col_end)}{resp_row}")
            # Clear all cells cols 1-ncols and re-apply correct styling
            for cc in range(1, ncols + 1):
                cell = ws.cell(row=resp_row, column=cc)
                cell.border = no_border
                cell.fill = PatternFill()
            # Apply correct borders: A-B label with azul fill, C-E value with resp fill
            for cc in [1, 2]:
                cell = ws.cell(row=resp_row, column=cc)
                cell.border = border_all
                cell.fill = fill_azul
            for cc in range(3, resp_col_end + 1):
                cell = ws.cell(row=resp_row, column=cc)
                cell.border = border_all
                cell.fill = fill_resp

        ws.print_title_rows = f"{tabla_start}:{tabla_start}"
        ws.freeze_panes = f"A{tabla_start + 1}"
        headers = ["Especif. de gasto", "Detalle", "Exp. Tecnico"]
        if incluir_anios:
            headers += [str(yr) for yr in anios_excel]

        headers += [f"PIM {anio}"]
        headers += [MESES[m - 1][:3] for m in meses_vis]
        headers += [f"Ejec. {anio}", "%", f"Saldo {anio}"]
        if incluir_anios:
            headers += ["Acum. total", "Saldo proyecto"]
        for j, h in enumerate(headers, 1):
            c = ws.cell(row=tabla_start, column=j, value=h)
            c.font = font_th
            c.fill = fill_azul
            c.alignment = align_center
            c.border = border_all
        ws.row_dimensions[tabla_start].height = 30

        def valores_fila(reg, fraccion):
            """Valores numericos de una fila segun las columnas activas."""
            nums = [reg["et"]]
            if incluir_anios:
                nums += [reg[f"e{yr}"] for yr in anios_excel]
            nums.append(reg["pim"])
            nums += [reg["mensual"][m - 1] for m in meses_vis]
            nums += [reg["total_anio"], fraccion, reg["saldo_pim"]]
            if incluir_anios:
                nums += [reg["acum_total"], reg["saldo_et"]]
            return nums

        def pintar_fila(r, etiqueta, nums, fmt_pct, estilo):
            """Fila con A:B = etiqueta merged + columnas numericas.

            estilo: 'comp' (rubro), 'total' (fila-total); ambos con borde
            azul y relleno propio."""
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=2)
            fuente, borde, relleno = ((font_rubro, border_all, fill_rubro)
                                      if estilo == "comp"
                                      else (font_total, border_all,
                                            fill_azul_osc))
            c_lab = ws.cell(row=r, column=1, value=etiqueta)
            c_lab.font = fuente
            c_lab.alignment = align_left
            for j, v in enumerate(nums, 3):
                cc = ws.cell(row=r, column=j, value=v)
                cc.font = fuente
                cc.alignment = align_right_num
                cc.number_format = fmt_pct if j == col_pct else '#,##0.00'
            for col in range(1, ncols + 1):
                cc = ws.cell(row=r, column=col)
                cc.border = borde
                cc.fill = relleno

        r = tabla_start + 1
        filas_rubro = []
        for comp in COMPONENTES_FE06:
            rc = resumen[comp]
            frac_c = (rc["total_anio"] / rc["pim"]) if rc["pim"] else 0
            fila_rubro = r
            filas_rubro.append(r)
            pintar_fila(r, comp.upper(), valores_fila(rc, frac_c), "0.0%", "comp")
            ws.row_dimensions[r].height = 18
            r += 1

            # Filas de detalle (sub-clasificadores del componente)
            det_ini = r
            det_fin = r - 1
            for sub in (x for x in rows if x["componente"] == comp):
                ca = ws.cell(row=r, column=1, value=sub["clasificador"])
                ca.font = font_td
                ca.alignment = align_left
                cb = ws.cell(row=r, column=2, value=sub["detalle"])
                cb.font = font_td
                cb.alignment = align_left
                frac_s = (sub["total_anio"] / sub["pim"]) if sub["pim"] else 0
                for j, v in enumerate(valores_fila(sub, frac_s), 3):
                    cc = ws.cell(row=r, column=j, value=v)
                    cc.font = font_td
                    cc.alignment = align_right_num
                    cc.number_format = '0.0%' if j == col_pct else '#,##0.00'
                for col in range(1, ncols + 1):
                    ws.cell(row=r, column=col).border = border_grid
                # Auto-ajustar alto segun Detalle (col 2)
                det_text = sub["detalle"] or ""
                det_w = anchos.get(2, 25)
                h_det = _xl_row_height(det_text, det_w, 9)
                ws.row_dimensions[r].height = max(16, h_det)
                det_fin = r
                r += 1

            # El subtotal del rubro se calcula con SUM sobre sus detalles
            if det_fin >= det_ini:
                letra_pim = get_column_letter(col_pim)
                letra_ejec = get_column_letter(col_ejec)
                for col in range(3, ncols + 1):
                    if col == col_pct:
                        continue
                    letra = get_column_letter(col)
                    ws.cell(row=fila_rubro, column=col,
                            value=f"=SUM({letra}{det_ini}:{letra}{det_fin})")
                cpct = ws.cell(row=fila_rubro, column=col_pct)
                cpct.value = (f"=IF({letra_pim}{fila_rubro}=0,0,"
                              f"{letra_ejec}{fila_rubro}/{letra_pim}{fila_rubro})")
                cpct.number_format = '0.0%'

        # Fila final (.fila-total): sumatoria de todos los componentes
        def suma(key):
            return round(sum(v[key] for v in resumen.values()), 2)

        tot_pim = suma("pim")
        tot_anio = suma("total_anio")
        tot_reg = {
            "et": suma("et"),
            "e2023": suma("e2023"), "e2024": suma("e2024"),
            "e2025": suma("e2025"),
            "pim": tot_pim,
            "mensual": fe06_totales_mensual,
            "total_anio": tot_anio,
            "saldo_pim": suma("saldo_pim"),
            "acum_total": suma("acum_total"),
            "saldo_et": suma("saldo_et"),
        }
        frac_t = (tot_anio / tot_pim) if tot_pim else 0
        total_row = r
        pintar_fila(r, "TOTAL RUBRO 18", valores_fila(tot_reg, frac_t),
                    "0.00%", "total")
        letra_pim = get_column_letter(col_pim)
        letra_ejec = get_column_letter(col_ejec)
        for col in range(3, ncols + 1):
            if col == col_pct:
                continue
            letra = get_column_letter(col)
            refs = ",".join(f"{letra}{fr}" for fr in filas_rubro)
            ws.cell(row=total_row, column=col).value = f"=SUM({refs})"
            if col in (col_pim, col_saldo) and sintesis["ampliacion"]:
                ws.cell(row=total_row, column=col).value = (
                    f"=SUM({refs})+{sintesis['ampliacion']}")
        cpct = ws.cell(row=total_row, column=col_pct)
        cpct.value = (f"=IF({letra_pim}{total_row}=0,0,"
                      f"{letra_ejec}{total_row}/{letra_pim}{total_row})")
        cpct.number_format = '0.00%'
        ws.row_dimensions[r].height = 20
        r += 1

        # ── RESUMENES lado a lado: PIM (A-F) | EXPEDIENTE (H-L) ──
        r += 1  # spacer

        # Columnas para cada cuadro
        col_pim_end = 6      # F
        col_exp_ini = 8      # H
        col_exp_end = ncols  # L (12)
        col_pim_lbl = get_column_letter(col_pim_end - 1)  # E
        col_pim_val = get_column_letter(col_pim_end)       # F
        col_exp_lbl = get_column_letter(col_exp_ini + 1)   # I
        col_exp_val = get_column_letter(col_exp_ini + 2)   # J

        # ── Headers ──
        # PIM header: A:E merged
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=col_pim_end - 1)
        c = ws.cell(row=r, column=1, value="RESUMEN A NIVEL PIM")
        c.font = font_th; c.alignment = align_left
        for col in range(1, col_pim_end):
            cc = ws.cell(row=r, column=col)
            cc.fill = fill_azul; cc.border = border_all
        # EXPEDIENTE header: H:L merged
        ws.merge_cells(start_row=r, start_column=col_exp_ini, end_row=r, end_column=col_exp_end)
        c = ws.cell(row=r, column=col_exp_ini, value="RESUMEN A NIVEL DE EXPEDIENTE")
        c.font = font_th; c.alignment = align_left
        for col in range(col_exp_ini, col_exp_end + 1):
            cc = ws.cell(row=r, column=col)
            cc.fill = fill_azul; cc.border = border_all
        ws.row_dimensions[r].height = 18
        r += 1

        # ── Sub-headers ──
        # PIM: DESCRIPCION A:C, % D, S/ E
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
        c = ws.cell(row=r, column=1, value="DESCRIPCION")
        c.font = font_label; c.alignment = align_left
        c3 = ws.cell(row=r, column=4, value="%")
        c3.font = font_label; c3.alignment = align_center
        c2 = ws.cell(row=r, column=5, value="S/.")
        c2.font = font_label; c2.alignment = align_right_num
        for col in range(1, col_pim_end + 1):
            cc = ws.cell(row=r, column=col)
            cc.fill = fill_bg; cc.border = border_grid

        # EXPEDIENTE: DESCRIPCION H:K, S/ L
        ws.merge_cells(start_row=r, start_column=col_exp_ini, end_row=r, end_column=col_exp_ini + 3)
        c = ws.cell(row=r, column=col_exp_ini, value="DESCRIPCION")
        c.font = font_label; c.alignment = align_left
        c2 = ws.cell(row=r, column=col_exp_ini + 4, value="S/.")
        c2.font = font_label; c2.alignment = align_right_num
        for col in range(col_exp_ini, col_exp_ini + 5):
            cc = ws.cell(row=r, column=col)
            cc.fill = fill_bg; cc.border = border_grid
        ws.row_dimensions[r].height = 18
        r += 1

        # ── Data rows ──
        pim_v = sintesis["pim"]
        def pct_de(num):
            return (num / pim_v) if pim_v else 0

        filas_pim = [
            (f"PIM ASIGNADO {anio}", pim_v, 1.0, "0%", True),
            (f"GASTO EJECUTADO {anio}",
             f"={get_column_letter(col_ejec)}{total_row}",
             f"=IF(E{r}=0,0,E{r+1}/E{r})", "0.00%", False),
            (f"GASTO FINANCIERO MES DE {MESES[mes-1]}", sintesis["mes_actual"],
             pct_de(sintesis["mes_actual"]), "0.00%", False),
            (f"SALDO {anio}", sintesis["saldo_pim"],
             pct_de(sintesis["saldo_pim"]), "0.00%", True),
        ]

        filas_exp = [("PRESUPUESTO TOTAL DE OBRA", sintesis["et"], True)]
        if incluir_anios:
            filas_exp += [(f"GASTO EJECUTADO {yr}", sintesis[f"e{yr}"], False)
                          for yr in anios_excel]
            filas_exp.append((f"GASTO EJECUTADO AL MES DE {MESES[mes-1]} {anio}",
                              sintesis["ejec_anio"], False))
        else:
            filas_exp.append((f"GASTO EJECUTADO {anio}",
                              sintesis["ejec_anio"], False))
        if incluir_anios:
            filas_exp.append((f"SALDO {anio}", sintesis["saldo_proyecto"], True))
        else:
            filas_exp.append(("SALDO A NIVEL DE EXPEDIENTE TECNICO",
                              sintesis["saldo_proyecto"], True))

        ini_pim = r
        max_rows = max(len(filas_pim), len(filas_exp))
        for idx in range(max_rows):
            # PIM side (cols A-E): desc A:C, % D, S/ E
            if idx < len(filas_pim):
                desc, sval, fracc, fmt, strong = filas_pim[idx]
                ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
                c = ws.cell(row=r, column=1, value=desc)
                c.font = font_td_b if strong else font_td
                c.alignment = align_left
                cp = ws.cell(row=r, column=4, value=fracc)
                cp.font = font_td; cp.alignment = align_right_num
                cp.number_format = fmt
                cs = ws.cell(row=r, column=5, value=sval)
                cs.font = font_td_b if strong else font_td
                cs.alignment = align_right_num
                cs.number_format = '#,##0.00'
                for col in range(1, col_pim_end + 1):
                    ws.cell(row=r, column=col).border = border_grid

            # EXPEDIENTE side (cols H-L): desc H:K, S/ L
            if idx < len(filas_exp):
                desc, sval, strong = filas_exp[idx]
                ws.merge_cells(start_row=r, start_column=col_exp_ini,
                               end_row=r, end_column=col_exp_ini + 3)
                c = ws.cell(row=r, column=col_exp_ini, value=desc)
                c.font = font_td_b if strong else font_td
                c.alignment = align_left
                cs = ws.cell(row=r, column=col_exp_ini + 4, value=sval)
                cs.font = font_td_b if strong else font_td
                cs.alignment = align_right_num
                cs.number_format = '#,##0.00'
                for col in range(col_exp_ini, col_exp_ini + 5):
                    ws.cell(row=r, column=col).border = border_grid

            ws.row_dimensions[r].height = 16
            r += 1

        # Fix PIM percentage formula (needs final row refs)
        # Re-read filas_pim formula with correct row references
        pim_data_start = ini_pim
        pim_data_end = ini_pim + len(filas_pim) - 1
        # GASTO EJECUTADO row is ini_pim + 1
        ejec_pim_row = ini_pim + 1
        ws.cell(row=ejec_pim_row, column=4).value = (
            f"=IF(E{ini_pim}=0,0,E{ejec_pim_row}/E{ini_pim})")

        # ── Ajustes finales ──
        ws.print_area = f"A1:{get_column_letter(ncols)}{r}"

        afinar_hoja(ws, desde_fila=tabla_start, ancho_objetivo=160,
                    min_chars=6, max_chars=30)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        filename = f"FE06_Presupuesto_{MESES[mes-1]}_{anio}.xlsx"
        return send_file(buf, as_attachment=True, download_name=filename,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @app.route("/formatos/panel/imprimir")
    def imprimir_panel():
        """Vista imprimible del Resumen Financiero: replica de la hoja PANEL
        del informe financiero con todos los cuadros y calculos del aplicativo."""
        p = get_proyecto()
        if Presupuesto.query.count() == 0 and Gasto.query.count() == 0:
            flash("Aún no hay datos registrados para generar el Resumen "
                  "Financiero. Ingrese la configuración presupuestal y los "
                  "gastos del proyecto.", "warning")
            return redirect(url_for("formatos"))
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        d = panel_datos(mes, anio)
        try:
            mi = 1
            if getattr(p, 'fecha_inicio') and p.fecha_inicio:
                if p.fecha_inicio.year <= anio:
                    mi = p.fecha_inicio.month
            if not mi or mi < 1: mi = 1
            if mi > mes:
                mc = [mi]
            else:
                mc = list(range(mi, mes + 1))
            if not mc: mc = [mes]
            d['meses_col'] = mc
        except Exception:
            pass
        return render_template("panel_imprimir.html", p=p, MESES=MESES, d=d)

    @app.route("/formatos/panel/excel")
    def panel_excel():
        """Genera archivo .xlsx del Resumen Financiero (hoja PANEL) con todos
        sus cuadros, listo para imprimir en A4 vertical."""
        import math
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter

        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        d = panel_datos(mes, anio)
        # FE-04: ``panel_datos`` es la única fuente de verdad de las columnas
        # de meses. Los cálculos duplicados que había aquí podían dejar el
        # Excel con columnas distintas a la hoja impresa y a la pantalla.

        PE = _temas.paleta_excel(p.tema or "")
        AZUL = PE["AZUL"]; AZUL_OSC = PE["AZUL_OSC"]; AZUL_CLARO = PE["AZUL_CLARO"]
        BG = PE["BG"]; BLANCO = PE["BLANCO"]; BORDE = PE["BORDE"]

        FN = "Calibri"
        thin_o = Side(style="thin", color=AZUL_OSC)
        border_all = Border(left=thin_o, right=thin_o, top=thin_o, bottom=thin_o)
        thin_g = Side(style="thin", color=BORDE)
        border_grid = Border(left=thin_g, right=thin_g, top=thin_g, bottom=thin_g)

        fill_azul = PatternFill("solid", fgColor=AZUL)
        fill_azul_osc = PatternFill("solid", fgColor=AZUL_OSC)
        fill_claro = PatternFill("solid", fgColor=AZUL_CLARO)
        fill_bg = PatternFill("solid", fgColor=BG)
        fill_sub = PatternFill("solid", fgColor=PE["TINTE"])
        fill_total = PatternFill("solid", fgColor=PE["TINTE_FUERTE"])

        font_band = Font(name=FN, size=10, bold=True, color=BLANCO)
        font_band2 = Font(name=FN, size=9.5, bold=True, color=BLANCO)
        font_band3 = Font(name=FN, size=9, bold=True, color=BLANCO)
        font_th = Font(name=FN, size=8, bold=True, color=BLANCO)
        font_td = Font(name=FN, size=9)
        font_td_b = Font(name=FN, size=9, bold=True)
        font_sub = Font(name=FN, size=9, bold=True, color=AZUL_OSC)
        font_txt = Font(name=FN, size=9, color="1F2937")
        font_letra = Font(name=FN, size=9, italic=True, color="64748B")
        font_firma = Font(name=FN, size=9, bold=True, color="1F2937")
        font_firma2 = Font(name=FN, size=8, bold=True, color=AZUL_OSC)

        align_c = Alignment(horizontal="center", vertical="center", wrap_text=True)
        align_l = Alignment(horizontal="left", vertical="center", wrap_text=True)
        align_l_nw = Alignment(horizontal="left", vertical="center", wrap_text=False)
        align_r = Alignment(horizontal="right", vertical="center")
        align_r_w = Alignment(horizontal="right", vertical="center", wrap_text=True)

        num_fmt = '#,##0.00'
        meses_col = d.get("meses_col") or [mes]
        ncols = max(7, 2 + len(meses_col))

        wb = Workbook()
        wb.calculation.fullCalcOnLoad = True
        wb.calculation.forceFullCalc = True
        ws = wb.active
        ws.title = "Resumen Financiero"
        ws.sheet_view.showGridLines = False
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.orientation = "portrait"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.page_margins.left = 0.4
        ws.page_margins.right = 0.4
        ws.page_margins.top = 0.4
        ws.page_margins.bottom = 0.5

        anchos = {1: 14, 2: 52}
        for j in range(3, ncols + 1):
            anchos[j] = 11
        for j in range(1, ncols + 1):
            ws.column_dimensions[get_column_letter(j)].width = anchos.get(j, 11)
        last_col = get_column_letter(ncols)
        total_w = sum(anchos.get(j, 11) for j in range(1, ncols + 1))

        def _h(texto, size=9, min_h=15):
            if not texto:
                return min_h
            per_line = max(1, int(total_w * 0.95))
            lineas = max(1, math.ceil(len(str(texto)) / per_line))
            return max(min_h, lineas * (size * 1.85))

        def band(row, texto, level=1):
            ws.merge_cells(start_row=row, start_column=1,
                           end_row=row, end_column=ncols)
            c = ws.cell(row=row, column=1, value=texto)
            c.font = (font_band if level == 1
                      else (font_band2 if level == 2 else font_band3))
            c.alignment = align_l_nw
            fill = (fill_azul if level == 1
                    else (fill_azul_osc if level == 2 else fill_claro))
            for col in range(1, ncols + 1):
                cc = ws.cell(row=row, column=col)
                cc.fill = fill
                cc.border = border_all
            ws.row_dimensions[row].height = 19 if level == 1 else 16
            return row + 1

        def para(row, texto, italic=False):
            ws.merge_cells(start_row=row, start_column=1,
                           end_row=row, end_column=ncols)
            c = ws.cell(row=row, column=1, value=texto)
            c.font = font_letra if italic else font_txt
            c.alignment = align_l
            ws.row_dimensions[row].height = _h(texto, 9, 15)
            return row + 1

        def th_row(row, cells):
            col = 1
            for label, span, al in cells:
                if span > 1:
                    ws.merge_cells(start_row=row, start_column=col,
                                   end_row=row, end_column=col + span - 1)
                c = ws.cell(row=row, column=col, value=label)
                c.font = font_th
                c.alignment = al
                for k in range(span):
                    cc = ws.cell(row=row, column=col + k)
                    cc.fill = fill_azul
                    cc.border = border_all
                col += span
            ws.row_dimensions[row].height = 24
            return row + 1

        def td_row(row, cells, kind="normal"):
            col = 1
            for val, span, al, fmt in cells:
                if span > 1:
                    ws.merge_cells(start_row=row, start_column=col,
                                   end_row=row, end_column=col + span - 1)
                c = ws.cell(row=row, column=col, value=val)
                if kind == "sub":
                    c.font = font_sub
                elif kind == "total":
                    c.font = font_td_b
                else:
                    c.font = font_td
                c.alignment = al
                if fmt:
                    c.number_format = fmt
                for k in range(span):
                    cc = ws.cell(row=row, column=col + k)
                    if kind == "sub":
                        cc.fill = fill_sub
                    elif kind == "total":
                        cc.fill = fill_total
                    cc.border = border_grid
                col += span
            return row + 1

        # ── Encabezado ──
        logo_file = (os.path.join(app.root_path, "static", p.logo_path)
                     if p.logo_path else None)
        info_pairs = [
            [("Proyecto", p.nombre or "")],
            [("Código Único de Inversión", p.cui or ""), ("Meta", p.meta or "")],
            [("Entidad Ejecutora", p.entidad or ""),
             ("Unidad Ejecutora", p.unidad_ejecutora or "")],
            [("Ubicación", d["ubicacion"])],
            [("Presupuesto según Expediente Técnico",
              f"S/ {d['presupuesto_et']:,.2f}"),
             ("Costo Directo", f"S/ {d['costo_directo']:,.2f}")],
            [("Rubro", p.rubro or ""),
             ("Fuente de Financiamiento", p.fuente or "")],
        ]
        responsables = [
            ("Residente de Obra", p.residente or ""),
            ("Supervisor de Obra", p.supervisor or ""),
            ("Asistente Administrativo", p.asistente or ""),
        ]
        r = _build_xl_header(
            ws, ncols,
            "Resumen Financiero",
            f"Período: {d['mes_nombre']} - {anio}",
            {"entidad": p.entidad or "", "unidad": p.unidad_ejecutora or "",
             "periodo": f"PERÍODO: {d['mes_nombre']} - {anio}",
             "doc_code": "PANEL"},
            logo_file, info_pairs, responsables,
            title_font_size=14,
            header_heights={'entity': 22, 'sub': 15, 'title': 24, 'subtitle': 15,
                            'project': 34, 'pair': 15, 'resp': 16})
        r += 1
        inicio_datos = r

        # ── I. Resumen de la Ejecución Presupuestal ──
        r = band(r, "I. RESUMEN DE LA EJECUCION PRESUPUESTAL", 1)
        r = th_row(r, [("Concepto", ncols - 2, align_l_nw),
                       ("Monto", 1, align_r), ("Meta", 1, align_c)])
        for f in d["resumen_i"]:
            meta_txt = f"{f['meta']:03d}" if f.get("meta") else ""
            r = td_row(r, [(f["concepto"], ncols - 2, align_l, None),
                           (f["monto"], 1, align_r, num_fmt),
                           (meta_txt, 1, align_c, None)])
        r += 1
        r = th_row(r, [("Concepto", ncols - 3, align_l_nw),
                       ("Monto", 1, align_r),
                       ("% de Ejecución (PIM)", 1, align_r),
                       ("Base de Cálculo", 1, align_l_nw)])
        for f in d["pin_rows"]:
            r = td_row(r, [(f["concepto"], ncols - 3, align_l, None),
                           (f["monto"], 1, align_r, num_fmt),
                           (f["pct"] / 100.0, 1, align_r, '0.00%'),
                           (f["base"], 1, align_l, None)])
        r += 1

        # ── II. Actividades Ejecutadas ──
        r = band(r, "II. ACTIVIDADES EJECUTADAS", 1)
        r = th_row(r, [("Item", 1, align_c),
                       ("Descripción Detallada de Actividades", ncols - 1, align_l_nw)])
        for i, a in enumerate(d["actividades"], 1):
            r = td_row(r, [(i, 1, align_c, None),
                           (getattr(a, "descripcion", ""), ncols - 1, align_l, None)])
        r += 1

        # ── III. Devengado Mensual ──
        mes_ini = meses_col[0] if meses_col else 1
        r = band(r, "III. DEVENGADO MENSUAL", 1)
        r = th_row(r, [(f"Gasto devengado {MESES[mes_ini-1]} a {MESES[mes-1]} (S/)",
                        ncols, align_c)])
        r = th_row(r, [("Clasificador", 1, align_c),
                       ("Descripción del Gasto", 1, align_l_nw)]
                   + [(MESES[m - 1], 1, align_c) for m in meses_col])
        for grupo in d["dev_mensual"]:
            filas_act = [f for f in grupo["filas"] if f["acum"] > 0]
            if not filas_act:
                continue
            r = td_row(r, [(grupo["grupo"], ncols, align_l, None)], kind="sub")
            for f in filas_act:
                celdas = [(f["clas"], 1, align_l_nw, None),
                          (f["detalle"], 1, align_l, None)]
                vals = f.get("valores") or []
                celdas += [(vals[i] if i < len(vals) else 0.0, 1, align_r, num_fmt) for i in range(len(meses_col))]
                r = td_row(r, celdas)
        tot3 = [("TOTAL", 2, align_r, None)]
        tvals = d.get("dev_mensual_total") or []
        # recompute totals for meses_col
        if len(tvals) != len(meses_col):
            tvals_new = []
            for i in range(len(meses_col)):
                s = 0.0
                for grupo in d["dev_mensual"]:
                    for f in grupo["filas"]:
                        v = f.get("valores") or []
                        if i < len(v): s += v[i]
                tvals_new.append(round(s, 2))
            tvals = tvals_new
        tot3 += [(tvals[i] if i < len(tvals) else 0.0, 1, align_r, num_fmt) for i in range(len(meses_col))]
        r = td_row(r, tot3, kind="total")
        r += 1

        # ── IV. Devengado hasta el mes ──
        mes_ini = meses_col[0] if meses_col else 1
        r = band(r, f"IV. DEVENGADO HASTA EL MES DE {d['mes_nombre']} {anio}", 1)
        r = th_row(r, [("Clasificador", 1, align_c),
                       ("Descripción del Gasto", 1, align_l_nw),
                       (f"Gasto devengado {MESES[mes_ini-1]} a {MESES[mes-1]} (S/.)",
                        ncols - 2, align_r)])
        for grupo in d["dev_acum"]:
            filas_act = [f for f in grupo["filas"] if f["acum"] > 0]
            if not filas_act:
                continue
            r = td_row(r, [(grupo["grupo"], ncols, align_l, None)], kind="sub")
            for f in filas_act:
                r = td_row(r, [(f["clas"], 1, align_l_nw, None),
                               (f["detalle"], 1, align_l, None),
                               (f["acum"], ncols - 2, align_r, num_fmt)])
        r = td_row(r, [("TOTAL", ncols - 1, align_r, None),
                       (d["dev_acum_total"], 1, align_r, num_fmt)], kind="total")
        r += 1

        # ── V. Resumen Gasto Devengado ──
        r = band(r, "V. RESUMEN GASTO DEVENGADO", 1)
        r = th_row(r, [("Clasificador", 1, align_c),
                       ("Descripción del Gasto", 1, align_l_nw),
                       (f"Presupuesto Anual (PIN {anio}) (S/.)", 1, align_r_w),
                       (f"Gasto devengado {MESES[mes_ini-1]} a {MESES[mes-1]} (S/.)", 1, align_r_w),
                       ("% Ejecución Presupuestal Anual (Gasto/PIN)",
                        ncols - 4, align_r_w)])
        for f in d["resumen_dev"]:
            if f["gas"] == 0 and f["pin"] == 0:
                continue
            r = td_row(r, [(f["clas"], 1, align_l_nw, None),
                           (f["detalle"], 1, align_l, None),
                           (f["pin"], 1, align_r, num_fmt),
                           (f["gas"], 1, align_r, num_fmt),
                           (f["pct"] / 100.0, ncols - 4, align_r, '0.00%')])
        rt = d["resumen_dev_total"]
        r = td_row(r, [("TOTAL", 2, align_r, None),
                       (rt["pin"], 1, align_r, num_fmt),
                       (rt["gas"], 1, align_r, num_fmt),
                       (rt["pct"] / 100.0, ncols - 4, align_r, '0.00%')],
                   kind="total")
        r += 1

        # ── Ejecución Presupuestal ──
        r = band(r, "EJECUCION PRESUPUESTAL", 1)
        r = band(r, "1. DEL PRESUPUESTO", 2)
        r = para(r, f"El presupuesto total de obra es de "
                    f"S/{d['presupuesto_et']:,.2f} ({d['presupuesto_letras']}). "
                    f"Segun expediente tecnico.")
        r = th_row(r, [("Componente", ncols - 1, align_l_nw),
                       ("Presupuesto", 1, align_r)])
        for f in d["componentes_presupuesto"]:
            r = td_row(r, [(f["label"], ncols - 1, align_l, None),
                           (f["monto"], 1, align_r, num_fmt)])
        r += 1

        r = band(r, "2. RESUMEN DE EJECUCION PRESUPUESTAL", 2)
        for ej in d["ejec_anuales"]:
            r = band(r, ej["titulo"], 3)
            r = para(r, f"Modalidad de ejecucion: Por administracion directa.  |  "
                        f"Fuente de financiamiento: {p.fuente or ''}.  |  "
                        f"Rubro: {p.rubro or ''}.  |  "
                        f"Meta: {ej['meta']} - al mes de diciembre del {ej['anio']}.")
            r = th_row(r, [("Código", 1, align_c),
                           ("Detalle", ncols - 2, align_l_nw),
                           ("Monto", 1, align_r)])
            for f in ej["filas"]:
                r = td_row(r, [(f["clas"], 1, align_l_nw, None),
                               (f["detalle"], ncols - 2, align_l, None),
                               (f["monto"], 1, align_r, num_fmt)])
            r = td_row(r, [("TOTAL", ncols - 1, align_r, None),
                           (ej["total"], 1, align_r, num_fmt)], kind="total")
            r += 1

        base_sec = 1 + d["num_anios"]
        r = band(r, f"2.{base_sec}. RESUMEN GENERAL DE EJECUCION PRESUPUESTAL", 3)
        if d["incluir_anios"]:
            meta_gral = (f"Modalidad de ejecucion: Por administracion directa.  |  "
                         f"Fuente de financiamiento: {p.fuente or ''}.  |  "
                         f"Rubro: {p.rubro or ''}.  |  "
                         f"Desde {anio - d['num_anios']} hasta {d['mes_nombre']} {anio}.")
        else:
            meta_gral = (f"Modalidad de ejecucion: Por administracion directa.  |  "
                         f"Fuente de financiamiento: {p.fuente or ''}.  |  "
                         f"Rubro: {p.rubro or ''}.  |  "
                         f"Al mes de {d['mes_nombre']} del {anio}.")
        r = para(r, meta_gral)
        r = th_row(r, [("Código", 1, align_c),
                       ("Detalle", ncols - 3, align_l_nw),
                       (p.rubro or "MONTO", 1, align_r),
                       ("Año", 1, align_c)])
        for f in d["gen"]:
            r = td_row(r, [(f["clas"], 1, align_l_nw, None),
                           (f["detalle"], ncols - 3, align_l, None),
                           (f["monto"], 1, align_r, num_fmt),
                           (f["anio"], 1, align_c, None)])
        r = td_row(r, [("TOTAL", ncols - 2, align_r, None),
                       (d["gen_total"], 1, align_r, num_fmt),
                       ("", 1, align_c, None)], kind="total")
        r += 1

        r = band(r, f"2.{base_sec + 1}. RESUMEN GENERAL", 3)
        r = th_row(r, [("Código", 1, align_c),
                       ("Detalle", ncols - 2, align_l_nw),
                       (p.rubro or "MONTO", 1, align_r)])
        for f in d["resumen_general"]:
            r = td_row(r, [(f["clas"], 1, align_l_nw, None),
                           (f["detalle"], ncols - 2, align_l, None),
                           (f["monto"], 1, align_r, num_fmt)])
        r = td_row(r, [("TOTAL", ncols - 1, align_r, None),
                       (d["resumen_general_total"], 1, align_r, num_fmt)],
                   kind="total")
        r += 1

        r = band(r, f"2.{base_sec + 2}. DE LA EJECUCION FINANCIERA", 3)
        r = para(r, d["ejec_fin_texto"])
        r = th_row(r, [("Componentes", ncols - 2, align_l_nw),
                       ("Presupuesto", 1, align_r),
                       ("Ejecutado Total", 1, align_r)])
        for f in d["ejec_fin"]:
            r = td_row(r, [(f["label"], ncols - 2, align_l, None),
                           (f["presupuesto"], 1, align_r, num_fmt),
                           (f["ejecutado"], 1, align_r, num_fmt)])
        r += 1

        for n in d["narrativas"]:
            r = band(r, n["titulo"], 3)
            r = para(r, n["texto"])
        r += 1

        # ── Firmas ──
        r += 1
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
        for col in range(1, 4):
            ws.cell(row=r, column=col).border = Border(
                top=Side(style="thin", color=AZUL_OSC))
        r += 1
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
        c = ws.cell(row=r, column=1,
                    value=p.administrador_obra or p.asistente or "")
        c.font = font_firma
        c.alignment = align_c
        r += 1
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
        c = ws.cell(row=r, column=1, value="Administrador de Obra")
        c.font = font_firma2
        c.alignment = align_c
        r += 1
        if p.colegiatura_admin:
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
            c = ws.cell(row=r, column=1, value=f"Colegiatura: {p.colegiatura_admin}")
            c.font = font_letra
            c.alignment = align_c
            r += 1

        ws.print_area = f"A1:{last_col}{r}"
        afinar_hoja(ws, desde_fila=inicio_datos, ancho_objetivo=121,
                    min_chars=6, max_chars=44)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        filename = f"Resumen_Financiero_{MESES[mes-1]}_{anio}.xlsx"
        return send_file(
            buf, as_attachment=True, download_name=filename,
            mimetype="application/vnd.openxmlformats-officedocument."
                     "spreadsheetml.sheet")

    @app.route("/almacen/fe07/imprimir")
    def imprimir_fe07():
        """Vista imprimible del FE-07 Movimiento Diario de Almacén."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        diario = almacen_diario(mes, anio)
        material = request.args.get("material", "").strip()
        if material:
            mat_key = " ".join(material.split()).upper()
            diario = dict(diario)
            diario["items"] = [i for i in diario["items"]
                               if " ".join((i["descripcion"] or "").split()).upper() == mat_key]
        return render_template("fe07_imprimir.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, diario=diario)

    @app.route("/almacen/fe08/imprimir")
    def imprimir_fe08():
        """Vista imprimible del FE-08 Almacén Valorizado."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        valorizado = almacen_valorizado(mes, anio)
        valor_total = {
            "cant_in": round(sum(x["cant_in"] for x in valorizado), 2),
            "valor_in": round(sum(x["valor_in"] for x in valorizado), 2),
            "cant_out": round(sum(x["cant_out"] for x in valorizado), 2),
            "valor_out": round(sum(x["valor_out"] for x in valorizado), 2),
            "saldo": round(sum(x["saldo"] for x in valorizado), 2),
            "valor_saldo": round(sum(x["valor_saldo"] for x in valorizado), 2),
        }
        return render_template("fe08_imprimir.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, valorizado=valorizado,
                               valor_total=valor_total)

    @app.route("/almacen/kardex")
    def kardex():
        """Vista de Kardex por material con saldo corrido."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        filtro = request.args.get("material", "").strip()
        movs = (AlmacenMovimiento.query
                .filter(or_(AlmacenMovimiento.anio < anio,
                            and_(AlmacenMovimiento.anio == anio,
                                 AlmacenMovimiento.mes <= mes)))
                .order_by(AlmacenMovimiento.fecha, AlmacenMovimiento.id).all())
        running = {}
        orden = []
        for m in movs:
            if filtro and m.descripcion != filtro:
                continue
            key = (m.descripcion, m.und)
            if key not in running:
                running[key] = {"balance": 0.0, "rows": []}
            bal = running[key]["balance"]
            nuevo = bal + (m.cantidad or 0) if m.tipo == "E" else bal - (m.cantidad or 0)
            if m.anio == anio and m.mes == mes:
                if key not in {k for k in orden}:
                    orden.append(key)
                running[key]["rows"].append({"mov": m, "saldo_anterior": round(bal, 2),
                                             "saldo": round(nuevo, 2),
                                             "importe": round((m.cantidad or 0) * (m.precio_unitario or 0), 2)})
            running[key]["balance"] = nuevo
        items = []
        for key in orden:
            info = running[key]
            rows = info["rows"]
            ent = sum(r["mov"].cantidad or 0 for r in rows if r["mov"].tipo == "E")
            sal = sum(r["mov"].cantidad or 0 for r in rows if r["mov"].tipo == "S")
            val_ent = sum(r["importe"] for r in rows if r["mov"].tipo == "E")
            val_sal = sum((r["mov"].cantidad or 0) * (r["mov"].precio_unitario or 0) for r in rows if r["mov"].tipo == "S")
            saldo_k = round(info["balance"], 2)
            valor_saldo_k = round(val_ent - val_sal, 2)
            if saldo_k <= 0.0001:
                saldo_k = 0.0
                valor_saldo_k = 0.0
            else:
                valor_saldo_k = max(0.0, valor_saldo_k)
            items.append({
                "descripcion": key[0], "und": key[1], "movs": len(rows),
                "cant_in": round(ent, 2), "cant_out": round(sal, 2),
                "saldo": saldo_k,
                "valor_in": round(val_ent, 2),
                "valor_out": round(val_sal, 2),
                "valor_saldo": valor_saldo_k,
                "rows": rows,
            })
        return render_template("kardex.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, items=items, filtro=filtro)

    @app.route("/almacen/inventario")
    def inventario():
        """Vista de Reporte de Inventario consolidado por material."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        movs = (AlmacenMovimiento.query
                .filter(or_(AlmacenMovimiento.anio < anio,
                            and_(AlmacenMovimiento.anio == anio,
                                 AlmacenMovimiento.mes <= mes)))
                .order_by(AlmacenMovimiento.fecha, AlmacenMovimiento.id).all())
        inv = {}
        orden = []
        for m in movs:
            key = m.descripcion
            if not key:
                continue
            if key not in inv:
                inv[key] = {"und": m.und, "cant_in": 0.0, "cant_out": 0.0,
                            "valor_in": 0.0, "valor_out": 0.0, "movs": 0,
                            "ult_entrada": None, "ult_precio": 0.0}
                orden.append(key)
            info = inv[key]
            info["movs"] += 1
            if m.tipo == "E":
                info["cant_in"] += m.cantidad or 0
                info["valor_in"] += (m.cantidad or 0) * (m.precio_unitario or 0)
                info["ult_entrada"] = m.fecha
                info["ult_precio"] = m.precio_unitario or 0
            else:
                info["cant_out"] += m.cantidad or 0
                info["valor_out"] += (m.cantidad or 0) * (m.precio_unitario or 0)
        items = []
        for key in orden:
            info = inv[key]
            saldo = round(info["cant_in"] - info["cant_out"], 2)
            valor_saldo = round(info["valor_in"] - info["valor_out"], 2)
            if saldo <= 0.0001:
                saldo = 0.0
                valor_saldo = 0.0
            else:
                valor_saldo = max(0.0, valor_saldo)
            items.append({
                "descripcion": key,
                "und": info["und"],
                "movs": info["movs"],
                "cant_in": round(info["cant_in"], 2),
                "cant_out": round(info["cant_out"], 2),
                "saldo": saldo,
                "pu": round(info["ult_precio"], 6) if saldo > 0 else 0.0,
                "valor_in": round(info["valor_in"], 2),
                "valor_out": round(info["valor_out"], 2),
                "valor_saldo": valor_saldo,
                "ult_entrada": info["ult_entrada"],
            })
        items.sort(key=lambda x: x["descripcion"])
        totals = {
            "cant_in": round(sum(i["cant_in"] for i in items), 2),
            "valor_in": round(sum(i["valor_in"] for i in items), 2),
            "cant_out": round(sum(i["cant_out"] for i in items), 2),
            "valor_out": round(sum(i["valor_out"] for i in items), 2),
            "saldo": round(sum(i["saldo"] for i in items), 2),
            "valor_saldo": round(sum(i["valor_saldo"] for i in items), 2),
        }
        return render_template("inventario.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, items=items, totals=totals, p_items=len(items))

    @app.route("/almacen/kardex/imprimir")
    def imprimir_kardex():
        """Vista imprimible del Kardex por material."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        filtro = request.args.get("material", "").strip()
        movs = (AlmacenMovimiento.query
                .filter(or_(AlmacenMovimiento.anio < anio,
                            and_(AlmacenMovimiento.anio == anio,
                                 AlmacenMovimiento.mes <= mes)))
                .order_by(AlmacenMovimiento.fecha, AlmacenMovimiento.id).all())
        running = {}
        orden = []
        for m in movs:
            if filtro and m.descripcion != filtro:
                continue
            key = (m.descripcion, m.und)
            if key not in running:
                running[key] = {"balance": 0.0, "rows": []}
            bal = running[key]["balance"]
            nuevo = bal + (m.cantidad or 0) if m.tipo == "E" else bal - (m.cantidad or 0)
            if m.anio == anio and m.mes == mes:
                if key not in {k for k in orden}:
                    orden.append(key)
                running[key]["rows"].append({"mov": m, "saldo_anterior": round(bal, 2),
                                             "saldo": round(nuevo, 2)})
            running[key]["balance"] = nuevo
        items = []
        for key in orden:
            info = running[key]
            rows = info["rows"]
            ent = sum(r["mov"].cantidad or 0 for r in rows if r["mov"].tipo == "E")
            sal = sum(r["mov"].cantidad or 0 for r in rows if r["mov"].tipo == "S")
            items.append({
                "descripcion": key[0], "und": key[1], "movs": len(rows),
                "cant_in": round(ent, 2), "cant_out": round(sal, 2),
                "saldo": round(info["balance"], 2), "rows": rows,
            })
        return render_template("kardex_imprimir.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, items=items, filtro=filtro)

    @app.route("/almacen/inventario/imprimir")
    def imprimir_inventario():
        """Vista imprimible del Reporte de Inventario."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        movs = (AlmacenMovimiento.query
                .filter(or_(AlmacenMovimiento.anio < anio,
                            and_(AlmacenMovimiento.anio == anio,
                                 AlmacenMovimiento.mes <= mes)))
                .order_by(AlmacenMovimiento.fecha, AlmacenMovimiento.id).all())
        inv = {}
        orden = []
        for m in movs:
            key = m.descripcion
            if not key:
                continue
            if key not in inv:
                inv[key] = {"und": m.und, "cant_in": 0.0, "cant_out": 0.0,
                            "valor_in": 0.0, "valor_out": 0.0, "movs": 0,
                            "ult_entrada": None, "ult_precio": 0.0}
                orden.append(key)
            info = inv[key]
            info["movs"] += 1
            if m.tipo == "E":
                info["cant_in"] += m.cantidad or 0
                info["valor_in"] += (m.cantidad or 0) * (m.precio_unitario or 0)
                info["ult_entrada"] = m.fecha
                info["ult_precio"] = m.precio_unitario or 0
            else:
                info["cant_out"] += m.cantidad or 0
                info["valor_out"] += (m.cantidad or 0) * (m.precio_unitario or 0)
        items = []
        for key in orden:
            info = inv[key]
            saldo = round(info["cant_in"] - info["cant_out"], 2)
            valor_saldo = round(info["valor_in"] - info["valor_out"], 2)
            if saldo <= 0.0001:
                saldo = 0.0
                valor_saldo = 0.0
            else:
                valor_saldo = max(0.0, valor_saldo)
            items.append({
                "descripcion": key,
                "und": info["und"],
                "movs": info["movs"],
                "cant_in": round(info["cant_in"], 2),
                "cant_out": round(info["cant_out"], 2),
                "saldo": saldo,
                "pu": round(info["ult_precio"], 6) if saldo > 0 else 0.0,
                "valor_in": round(info["valor_in"], 2),
                "valor_out": round(info["valor_out"], 2),
                "valor_saldo": valor_saldo,
                "ult_entrada": info["ult_entrada"],
            })
        items.sort(key=lambda x: x["descripcion"])
        totals = {
            "cant_in": round(sum(i["cant_in"] for i in items), 2),
            "valor_in": round(sum(i["valor_in"] for i in items), 2),
            "cant_out": round(sum(i["cant_out"] for i in items), 2),
            "valor_out": round(sum(i["valor_out"] for i in items), 2),
            "saldo": round(sum(i["saldo"] for i in items), 2),
            "valor_saldo": round(sum(i["valor_saldo"] for i in items), 2),
        }
        return render_template("inventario_imprimir.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, items=items, totals=totals,
                               p_items=len(items))

    @app.route("/almacen/acta/entrega", methods=["GET", "POST"])
    def acta_entrega():
        """Vista profesional (dashboard) del Acta de Entrega de Materiales
        Sobrantes de Obra: responsables, quien entrega y quien recibe, y un
        cuadro con los insumos que tienen saldo disponible en almacen."""
        p = get_proyecto()
        items, total_cant, total_valor = materiales_sobrantes_acta()
        if request.method == "POST":
            fecha = (request.form.get("fecha", "") or "").strip()
            hora = (request.form.get("hora", "") or "").strip()
            entrega = (request.form.get("entrega", "").strip().upper()
                       or (p.responsable_almacen or "").upper())
            recibe = (request.form.get("recibe", "").strip().upper()
                      or (p.administrador_obra or p.asistente or "").upper())
            cargo_entrega = (request.form.get("cargo_entrega", "").strip().upper()
                             or "RESPONSABLE DE ALMACEN")
            cargo_recibe = (request.form.get("cargo_recibe", "").strip().upper()
                            or "ADMINISTRADOR DE OBRA")
            n_acta = (request.form.get("n_acta", "").strip().upper()
                      or default_n_acta(p.anio))
            error = None
            if not fecha or not hora:
                error = "Ingrese la fecha y hora del acta."
            if not entrega:
                error = error or "Indique quien entrega los materiales."
            if not recibe:
                error = error or "Indique quien recibe los materiales."
            es_modal = bool(request.headers.get("X-Modal")) or request.args.get("modal")
            if error:
                return render_template("_acta_entrega_form.html", p=p, MESES=MESES,
                                       fecha=fecha, hora=hora, entrega=entrega,
                                       recibe=recibe, cargo_entrega=cargo_entrega,
                                       cargo_recibe=cargo_recibe, n_acta=n_acta,
                                       error=error), 400
            params = url_for("acta_entrega", fecha=fecha, hora=hora,
                             entrega=entrega, recibe=recibe,
                             cargo_entrega=cargo_entrega, cargo_recibe=cargo_recibe,
                             n_acta=n_acta)
            if es_modal:
                return redirect(params)
            return redirect(params)
        fecha = request.args.get("fecha", date.today().strftime("%Y-%m-%d"))
        hora = request.args.get("hora", datetime.now().strftime("%H:%M"))
        entrega = (request.args.get("entrega", "")
                   or (p.responsable_almacen or "").upper())
        recibe = (request.args.get("recibe", "")
                  or (p.administrador_obra or p.asistente or "").upper())
        cargo_entrega = request.args.get("cargo_entrega", "") or "RESPONSABLE DE ALMACEN"
        cargo_recibe = request.args.get("cargo_recibe", "") or "ADMINISTRADOR DE OBRA"
        n_acta = (request.args.get("n_acta", "").strip().upper()
                  or default_n_acta(p.anio))
        fecha_mostrar = fecha
        try:
            fecha_mostrar = date.strptime(fecha, "%Y-%m-%d").strftime("%d/%m/%Y")
        except (ValueError, TypeError):
            pass
        return render_template("acta_entrega.html", p=p, MESES=MESES,
                               items=items, total_cant=total_cant,
                               total_valor=total_valor, fecha=fecha_mostrar,
                               fecha_iso=fecha, hora=hora,
                               entrega=entrega, recibe=recibe,
                               cargo_entrega=cargo_entrega, cargo_recibe=cargo_recibe,
                               n_acta=n_acta)

    @app.route("/almacen/acta/entrega/form")
    def acta_entrega_form():
        """Formulario (modal) para armar el acta: fecha, hora, quien entrega y recibe."""
        p = get_proyecto()
        return render_template("_acta_entrega_form.html", p=p, MESES=MESES,
                               fecha=date.today().strftime("%Y-%m-%d"),
                               hora=datetime.now().strftime("%H:%M"),
                               entrega=(p.responsable_almacen or "").upper(),
                               recibe=(p.administrador_obra or p.asistente or "").upper(),
                               cargo_entrega="RESPONSABLE DE ALMACEN",
                               cargo_recibe="ADMINISTRADOR DE OBRA",
                               n_acta=default_n_acta(p.anio),
                               error=None)

    @app.route("/almacen/acta/entrega/imprimir")
    def acta_entrega_imprimir():
        """Hoja de impresion del Acta de Entrega de Materiales Sobrantes."""
        p = get_proyecto()
        items, total_cant, total_valor = materiales_sobrantes_acta()
        fecha = request.args.get("fecha", date.today().strftime("%Y-%m-%d"))
        hora = request.args.get("hora", datetime.now().strftime("%H:%M"))
        entrega = (request.args.get("entrega", "")
                   or (p.responsable_almacen or "").upper())
        recibe = (request.args.get("recibe", "")
                  or (p.administrador_obra or p.asistente or "").upper())
        cargo_entrega = request.args.get("cargo_entrega", "") or "RESPONSABLE DE ALMACEN"
        cargo_recibe = request.args.get("cargo_recibe", "") or "ADMINISTRADOR DE OBRA"
        n_acta = (request.args.get("n_acta", "").strip().upper()
                  or default_n_acta(p.anio))
        _estados_acta = {"BUENO", "OPERATIVO", "MALO"}
        estados = [e.strip().title()
                   for e in (request.args.get("est", "") or "").split(",")
                   if e.strip().upper() in _estados_acta][:len(items)]
        fecha_mostrar = fecha
        try:
            fecha_mostrar = date.strptime(fecha, "%Y-%m-%d").strftime("%d/%m/%Y")
        except (ValueError, TypeError):
            pass
        return render_template("acta_entrega_imprimir.html", p=p, MESES=MESES,
                               items=items, total_cant=total_cant,
                               total_valor=total_valor, fecha=fecha_mostrar,
                               fecha_iso=fecha, hora=hora,
                               entrega=entrega, recibe=recibe,
                               cargo_entrega=cargo_entrega, cargo_recibe=cargo_recibe,
                               n_acta=n_acta, estados=estados)

    def _fecha_iso(valor):
        """Convierte 'AAAA-MM-DD' en date; None si está vacío o es inválido."""
        valor = (valor or "").strip()
        if not valor:
            return None
        try:
            return datetime.strptime(valor, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return None

    # ----------------- LIQUIDACIÓN FINANCIERA DE OBRA -----------------
    @app.route("/liquidacion", methods=["GET", "POST"])
    def liquidacion():
        """Liquidación financiera de obra: expediente, acta de recepción,
        comisión y adendas. Los montos se calculan de los datos registrados
        (presupuesto, gastos devengados y años anteriores)."""
        p = get_proyecto()
        L = get_liquidacion()
        if request.method == "POST":
            try:
                L.n_expediente = (request.form.get("n_expediente", "") or "").strip().upper()
                L.fecha = _fecha_iso(request.form.get("fecha"))
                L.estado = (request.form.get("estado", "") or "EN TRÁMITE").strip().upper()[:60]
                L.fecha_termino = _fecha_iso(request.form.get("fecha_termino"))
                L.n_acta_recepcion = (request.form.get("n_acta_recepcion", "") or "").strip().upper()
                L.fecha_acta_recepcion = _fecha_iso(request.form.get("fecha_acta_recepcion"))
                L.comision_presidente = (request.form.get("comision_presidente", "") or "").strip().upper()
                L.comision_integrantes = request.form.get("comision_integrantes", "") or ""
                L.responsable_exp_tecnico = (request.form.get("responsable_exp_tecnico", "") or "").strip().upper()
                L.aprobador_exp_tecnico = (request.form.get("aprobador_exp_tecnico", "") or "").strip().upper()
                L.responsable_oad = (request.form.get("responsable_oad", "") or "").strip().upper()
                L.descripcion_proyecto = request.form.get("descripcion_proyecto", "") or ""
                L.antecedentes = request.form.get("antecedentes", "") or ""
                L.adicionales = float(request.form.get("adicionales", 0) or 0)
                L.deducciones = float(request.form.get("deducciones", 0) or 0)
                L.saldo_por_pagar = float(request.form.get("saldo_por_pagar", 0) or 0)
                L.notas = request.form.get("notas", "") or ""
            except (ValueError, TypeError):
                flash("Revise los montos ingresados: use solo números.", "error")
                return redirect(url_for("liquidacion"))
            db.session.commit()
            flash("Liquidación financiera guardada correctamente.", "success")
            return redirect(url_for("liquidacion"))
        resumen = liquidacion_resumen()
        costo_final = round((resumen["totales"]["et"] or 0)
                            + (L.adicionales or 0) - (L.deducciones or 0), 2)
        _, _, saldo_materiales = materiales_sobrantes_acta()
        return render_template("liquidacion.html", p=p, L=L, I=get_informe_final(),
                               MESES=MESES,
                               resumen=resumen, pendientes=liquidacion_pendientes(),
                               costo_final=costo_final, CLASIFICADORES=CLASIFICADORES,
                               saldo_materiales=saldo_materiales,
                               consolidado=formato_consolidado())

    @app.route("/liquidacion/imprimir")
    def liquidacion_imprimir():
        """Hoja imprimible institucional de la Liquidación Financiera de Obra."""
        p = get_proyecto()
        L = get_liquidacion()
        I = get_informe_final()
        resumen = liquidacion_resumen()
        costo_final = round((resumen["totales"]["et"] or 0)
                            + (L.adicionales or 0) - (L.deducciones or 0), 2)
        _, _, saldo_materiales = materiales_sobrantes_acta()
        return render_template("liquidacion_imprimir.html", p=p, L=L, I=I, MESES=MESES,
                               resumen=resumen, pendientes=liquidacion_pendientes(),
                               costo_final=costo_final, CLASIFICADORES=CLASIFICADORES,
                               saldo_materiales=saldo_materiales,
                               consolidado=formato_consolidado())

    # ----------------- INFORME FINANCIERO FINAL DE OBRA -----------------
    @app.route("/informe_final", methods=["GET", "POST"])
    def informe_final():
        """Informe financiero final de obra: narrativa editable (memoria,
        marco normativo, desarrollo, conclusiones, recomendaciones y anexos)
        con los cuadros comparativos calculados automáticamente."""
        p = get_proyecto()
        I = get_informe_final()
        if request.method == "POST":
            I.n_informe = (request.form.get("n_informe", "") or "").strip().upper()
            I.fecha = _fecha_iso(request.form.get("fecha"))
            I.memoria = request.form.get("memoria", "") or ""
            I.marco_normativo = request.form.get("marco_normativo", "") or ""
            I.desarrollo = request.form.get("desarrollo", "") or ""
            I.conclusiones = request.form.get("conclusiones", "") or ""
            I.recomendaciones = request.form.get("recomendaciones", "") or ""
            I.anexos = request.form.get("anexos", "") or ""
            if "docs_presente" in request.form:
                docs_raw = request.form.getlist("documentos")
                docs_idx = []
                for d in docs_raw:
                    try:
                        idx = int(d)
                        if 0 <= idx < len(DOCUMENTOS_INFORME_FINAL):
                            docs_idx.append(idx)
                    except (ValueError, TypeError):
                        pass
                I.documentos = json.dumps(sorted(list(set(docs_idx))))
            db.session.commit()
            flash("Informe financiero final guardado correctamente.", "success")
            return redirect(url_for("informe_final"))
        resumen = liquidacion_resumen()
        sobrantes_items, _, _ = materiales_sobrantes_acta()
        indices_sel = obtener_indices_documentos(I)
        return render_template("informe_final.html", p=p, I=I, MESES=MESES,
                               resumen=resumen, consolidado=formato_consolidado(),
                               almacen=almacen_consolidado(),
                               caja_chica=caja_chica_filas(p),
                               sobrantes=sobrantes_items,
                               DOCUMENTOS=DOCUMENTOS_INFORME_FINAL,
                               indices_sel=indices_sel)

    @app.route("/informe_final/guardar_documentos", methods=["POST"])
    def informe_final_guardar_documentos():
        """Guarda de forma asíncrona la selección de documentos del informe final."""
        I = get_informe_final()
        docs_raw = request.form.getlist("documentos")
        if not docs_raw and request.is_json:
            data = request.get_json(silent=True) or {}
            docs_raw = data.get("documentos", [])
        docs_idx = []
        for d in docs_raw:
            try:
                idx = int(d)
                if 0 <= idx < len(DOCUMENTOS_INFORME_FINAL):
                    docs_idx.append(idx)
            except (ValueError, TypeError):
                pass
        I.documentos = json.dumps(sorted(list(set(docs_idx))))
        db.session.commit()
        return jsonify({"ok": True, "count": len(docs_idx), "indices": docs_idx})

    @app.route("/informe_final/imprimir")
    def informe_final_imprimir():
        """Hoja imprimible institucional del Informe Financiero Final de Obra."""
        p = get_proyecto()
        I = get_informe_final()
        resumen = liquidacion_resumen()
        sobrantes_items, _, _ = materiales_sobrantes_acta()

        # Compendio de reportes del Anexo N° 02: Manifiesto de Gasto y FE-05 con
        # TODOS los meses (separados por un divisor de mes) y FE-06 del último mes.
        activos = meses_con_ejecucion(p.anio)
        meses = list(range(min(activos), max(activos) + 1)) if activos else [p.mes_actual]
        f06_rows = fe06_rows()
        f06_resumen = fe06_resumen(f06_rows)
        f06_totales_mensual = [round(sum(r["mensual"][i] for r in f06_resumen.values()), 2)
                               for i in range(12)]
        mf_bloques = []
        fe05_bloques = []
        mf_total_acum = 0.0
        for m in meses:
            _hdr, mf_sec, mf_tot = _manifiesto_ctx(p, m, p.anio)
            f05_sec, f05_tot, f05_cls = f05_datos(m, p.anio)
            mf_bloques.append({
                "titulo": f"MES DE {MESES[m - 1]} {p.anio}",
                "secciones": mf_sec,
                "subtotal_label": f"TOTAL DEL MES {MESES[m - 1]}",
                "subtotal": mf_tot,
            })
            fe05_bloques.append({
                "titulo": f"MES DE {MESES[m - 1]} {p.anio}",
                "mes": m, "anio": p.anio,
                "secciones": f05_sec, "total": f05_tot,
                "clasif_cols": f05_cls,
            })
            mf_total_acum = round(mf_total_acum + mf_tot, 2)
        if len(meses) > 1:
            periodo_txt = f"{MESES[meses[0] - 1]} - {MESES[meses[-1] - 1]} {p.anio}"
        else:
            periodo_txt = f"{MESES[meses[0] - 1]} - {p.anio}"
        mf_hdr = dict(_manifiesto_ctx(p, meses[0], p.anio)[0])
        mf_hdr["periodo"] = periodo_txt
        mf_hdr["n_manifiesto"] = ""
        ult = meses[-1]
        compendio = {
            "periodo": periodo_txt,
            "mf_hdr": mf_hdr,
            "mf_bloques": mf_bloques,
            "mf_total": mf_total_acum,
            "fe05_bloques": fe05_bloques,
            "fe06_mes": ult,
            "fe06_nombre": MESES[ult - 1],
            "fe06_sintesis": fe06_sintesis(ult, p.anio),
            "fe06_meses_vis": meses_visibles(p.anio, ult),
        }
        docs_seleccionados = obtener_documentos_seleccionados(I)
        return render_template("informe_final_imprimir.html", p=p, I=I, MESES=MESES,
                               resumen=resumen, consolidado=formato_consolidado(),
                               almacen=almacen_consolidado(),
                               caja_chica=caja_chica_filas(p),
                               sobrantes=sobrantes_items,
                               compendio=compendio, fe06_rows=f06_rows,
                               fe06_resumen=f06_resumen,
                               fe06_totales_mensual=f06_totales_mensual,
                               docs_seleccionados=docs_seleccionados)

    # ------- ANEXOS DE LA DIRECTIVA N° 017-2023-CG/GMPL (imprimibles) --------
    # Plantillas SOLO IMPRIMIBLES (sin persistencia) para los anexos que la
    # Directiva 017-2023-CG/GMPL exige y que el sistema aún no generaba.
    # Toman datos de solo lectura del proyecto y de los cuadros ya calculados;
    # la narrativa se completa a mano sobre el papel / en el editor.
    ANEXOS = [
        ("07", "Informe Técnico que sustenta la ejecución por Administración Directa",
         "Informe Técnico", "bi-file-earmark-text"),
        ("08", "Informe Legal", "Informe Legal", "bi-briefcase"),
        ("09", "Informe Presupuestario", "Informe Presupuestario", "bi-cash-coin"),
        ("10", "Informe de Modificación del Expediente de Obra",
         "Modificación del Expediente", "bi-pencil-square"),
        ("11", "Informe de Conformidad", "Conformidad", "bi-patch-check"),
        ("12", "Informe de Revisión del Expediente Técnico de Obra",
         "Revisión del Expediente Técnico", "bi-clipboard-check"),
        ("13", "Informe Mensual de Supervisión y Valorización",
         "Supervisión y Valorización", "bi-clipboard2-data"),
        ("14", "Informe de Ampliación de Plazo", "Ampliación de Plazo", "bi-calendar-plus"),
        ("15", "Informe de Reprogramación de Obra por Ampliación de Plazo",
         "Reprogramación de Obra", "bi-calendar2-week"),
        ("16", "Informe de Mayores Gastos Generales por Ampliación de Plazo",
         "Mayores Gastos Generales", "bi-cash-coin"),
        ("17", "Informe de Cronograma Actualizado de Obra", "Cronograma Actualizado",
         "bi-bar-chart-steps"),
        ("18", "Informe de Aprobación de Prestaciones Adicionales de Obra",
         "Prestaciones Adicionales", "bi-plus-square"),
        ("19", "Informe de Aprobación de Mayores Metrados", "Mayores Metrados",
         "bi-plus-square-dotted"),
    ]
    _AX_MAP = {c: {"codigo": c, "titulo": t, "corto": s,
                   "archivo": "anexos/anexo_%s_imprimir.html" % c}
               for c, t, s, _ in ANEXOS}
    _AX_ICON = {c: i for c, _, _, i in ANEXOS}

    # Campos editables por anexo (t = text, textarea, date, number, select).
    ANEXO_FORM = {
        "07": [
            {"k": "n_resolucion", "l": "Resolución de aprobación del Expediente Técnico", "t": "text"},
            {"k": "fecha_resolucion", "l": "Fecha de aprobación", "t": "date"},
            {"k": "sustento_modalidad", "l": "Sustento de la modalidad de ejecución", "t": "textarea"},
            {"k": "recursos_humanos", "l": "Capacidad técnica / recursos humanos (detalle)", "t": "textarea"},
            {"k": "conclusiones", "l": "Conclusiones", "t": "textarea"},
            {"k": "recomendaciones", "l": "Recomendaciones", "t": "textarea"},
        ],
        "08": [
            {"k": "base_legal_otras", "l": "Otras normas aplicables (Base legal)", "t": "textarea"},
            {"k": "antecedentes", "l": "Antecedentes", "t": "textarea"},
            {"k": "permisos_detalle", "l": "Permisos y autorizaciones (detalle)", "t": "textarea"},
            {"k": "analisis", "l": "Análisis", "t": "textarea"},
            {"k": "conclusiones", "l": "Conclusiones", "t": "textarea"},
            {"k": "recomendaciones", "l": "Recomendaciones", "t": "textarea"},
        ],
        "09": [
            {"k": "cert_credito", "l": "N° / fecha certificación de crédito presupuestario", "t": "text"},
            {"k": "cert_monto", "l": "Monto certificación (S/)", "t": "number"},
            {"k": "nota_modificacion", "l": "N° / fecha nota de modificación presupuestal", "t": "text"},
            {"k": "nota_monto", "l": "Monto nota de modificación (S/)", "t": "number"},
            {"k": "prevision", "l": "N° / fecha previsión anual de compromisos", "t": "text"},
            {"k": "prevision_monto", "l": "Monto previsión anual (S/)", "t": "number"},
            {"k": "analisis", "l": "Análisis presupuestal", "t": "textarea"},
            {"k": "conclusiones", "l": "Conclusiones y recomendaciones", "t": "textarea"},
        ],
        "10": [
            {"k": "ante_modificacion", "l": "Antecedentes de la modificación", "t": "textarea"},
            {"k": "mod1_tipo", "l": "Modificación N° 1 - tipo (Significativa / No significativa)", "t": "text"},
            {"k": "mod1_desc", "l": "Modificación N° 1 - descripción", "t": "text"},
            {"k": "mod1_monto", "l": "Modificación N° 1 - monto (S/)", "t": "number"},
            {"k": "mod2_tipo", "l": "Modificación N° 2 - tipo", "t": "text"},
            {"k": "mod2_desc", "l": "Modificación N° 2 - descripción", "t": "text"},
            {"k": "mod2_monto", "l": "Modificación N° 2 - monto (S/)", "t": "number"},
            {"k": "partidas_nuevas", "l": "Partidas nuevas / precios nuevos (detalle)", "t": "textarea"},
            {"k": "analisis", "l": "Análisis y opinión", "t": "textarea"},
            {"k": "conclusiones", "l": "Conclusiones y recomendaciones", "t": "textarea"},
        ],
        "11": [
            {"k": "conformidad", "l": "Conformidad", "t": "select",
             "opciones": ["Conforme", "No conforme", "Con observaciones"]},
            {"k": "conformidad_adquisicion", "l": "Conformidad de adquisiciones y equipos", "t": "text"},
            {"k": "observaciones", "l": "Observaciones", "t": "textarea"},
            {"k": "conclusiones", "l": "Conclusiones y recomendaciones", "t": "textarea"},
        ],
        "12": [
            {"k": "doc_elaboracion", "l": "Elaboración del Expediente - documento", "t": "text"},
            {"k": "doc_revision", "l": "Revisión del Expediente - documento", "t": "text"},
            {"k": "observaciones_verif", "l": "Observaciones de la verificación", "t": "textarea"},
            {"k": "analisis", "l": "Análisis", "t": "textarea"},
            {"k": "conclusiones", "l": "Conclusiones y recomendaciones", "t": "textarea"},
        ],
        "13": [
            {"k": "desviacion", "l": "Observaciones del avance físico y desviaciones", "t": "textarea"},
            {"k": "control_tecnico", "l": "Observaciones del control técnico", "t": "textarea"},
            {"k": "observaciones", "l": "Observaciones y conclusiones", "t": "textarea"},
        ],
        "14": [
            {"k": "asiento1", "l": "Asiento N° 1 del cuaderno de obra (fecha + descripción)", "t": "text"},
            {"k": "asiento2", "l": "Asiento N° 2 del cuaderno de obra", "t": "text"},
            {"k": "causa", "l": "Causales de la ampliación", "t": "textarea"},
            {"k": "analisis", "l": "Análisis y verificación", "t": "textarea"},
            {"k": "conclusiones", "l": "Conclusiones y recomendaciones", "t": "textarea"},
        ],
        "15": [
            {"k": "sustento", "l": "Sustento de la reprogramación", "t": "textarea"},
            {"k": "adquisiciones", "l": "Programación de adquisiciones (detalle)", "t": "textarea"},
            {"k": "conclusiones", "l": "Conclusiones", "t": "textarea"},
        ],
        "16": [
            {"k": "docs_sustento", "l": "Documentación sustentatoria (detalle)", "t": "textarea"},
            {"k": "analisis", "l": "Análisis", "t": "textarea"},
            {"k": "conclusiones", "l": "Conclusiones y recomendaciones", "t": "textarea"},
        ],
        "17": [
            {"k": "prog_1", "l": "Enero - programado acumulado (%)", "t": "number"},
            {"k": "prog_2", "l": "Febrero - programado acumulado (%)", "t": "number"},
            {"k": "prog_3", "l": "Marzo - programado acumulado (%)", "t": "number"},
            {"k": "prog_4", "l": "Abril - programado acumulado (%)", "t": "number"},
            {"k": "prog_5", "l": "Mayo - programado acumulado (%)", "t": "number"},
            {"k": "prog_6", "l": "Junio - programado acumulado (%)", "t": "number"},
            {"k": "prog_7", "l": "Julio - programado acumulado (%)", "t": "number"},
            {"k": "prog_8", "l": "Agosto - programado acumulado (%)", "t": "number"},
            {"k": "prog_9", "l": "Septiembre - programado acumulado (%)", "t": "number"},
            {"k": "prog_10", "l": "Octubre - programado acumulado (%)", "t": "number"},
            {"k": "prog_11", "l": "Noviembre - programado acumulado (%)", "t": "number"},
            {"k": "prog_12", "l": "Diciembre - programado acumulado (%)", "t": "number"},
            {"k": "observaciones", "l": "Observaciones del cronograma", "t": "textarea"},
            {"k": "conclusiones", "l": "Conclusiones", "t": "textarea"},
        ],
        "18": [
            {"k": "sustento", "l": "Sustento técnico y legal de las prestaciones adicionales", "t": "textarea"},
            {"k": "verificacion", "l": "Verificación de la procedencia (detalle)", "t": "textarea"},
            {"k": "conclusiones", "l": "Conclusiones y recomendaciones", "t": "textarea"},
        ],
        "19": [
            {"k": "met1_partida", "l": "Mayor metrado N° 1 - partida", "t": "text"},
            {"k": "met1_und", "l": "Mayor metrado N° 1 - unidad", "t": "text"},
            {"k": "met1_detalle", "l": "Mayor metrado N° 1 - detalle / metrados", "t": "text"},
            {"k": "met1_monto", "l": "Mayor metrado N° 1 - monto (S/)", "t": "number"},
            {"k": "met2_partida", "l": "Mayor metrado N° 2 - partida", "t": "text"},
            {"k": "met2_und", "l": "Mayor metrado N° 2 - unidad", "t": "text"},
            {"k": "met2_detalle", "l": "Mayor metrado N° 2 - detalle / metrados", "t": "text"},
            {"k": "met2_monto", "l": "Mayor metrado N° 2 - monto (S/)", "t": "number"},
            {"k": "sustento", "l": "Sustento y verificación", "t": "textarea"},
            {"k": "conclusiones", "l": "Conclusiones y recomendaciones", "t": "textarea"},
        ],
    }

    def get_anexo(cod):
        """Fila editable del anexo (la crea en cero si aún no existe)."""
        A = Anexo.query.filter_by(codigo=cod).first()
        if A is None:
            A = Anexo(codigo=cod)
            db.session.add(A)
            db.session.commit()
        try:
            datos = json.loads(A.datos or "{}")
        except (TypeError, ValueError):
            datos = {}
        if not isinstance(datos, dict):
            datos = {}
        return A, datos

    @app.route("/anexos")
    def anexos():
        """Página índice de los anexos de la Directiva 017-2023-CG/GMPL."""
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        lista = [dict(_AX_MAP[c], icono=_AX_ICON[c]) for c, _, _, _ in ANEXOS]
        return render_template("anexos.html", p=p, mes=mes, anio=anio, MESES=MESES,
                               anexos=lista)

    @app.route("/anexos/<cod>/imprimir")
    def imprimir_anexo(cod):
        """Hoja imprimible de un anexo (solo lectura; no guarda en base)."""
        ax = _AX_MAP.get(cod)
        if not ax:
            abort(404)
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        A, av = get_anexo(cod)
        rows = fe06_rows()
        resumen = fe06_resumen(rows)
        sintesis = fe06_sintesis(mes, anio)
        liq = liquidacion_resumen()
        trabajadores = (Trabajador.query
                        .filter_by(mes=mes, anio=anio)
                        .order_by(Trabajador.nombre).all())
        almacen_rows = almacen_valorizado(mes, anio) if cod in ("11", "13") else []
        actividades = actividades_mes(mes, anio) if cod == "13" else []
        manifiesto = gastos_mes(mes, anio) if cod in ("11", "13") else []
        curva_s = []
        if cod == "17":
            et_total = liq["totales"]["et"] or 0
            acum = 0.0
            for i in range(12):
                acum += round(sum(r["mensual"][i] for r in resumen.values()), 2)
                pct_ej = round(acum / et_total * 100, 2) if et_total else 0.0
                try:
                    pct_pr = float(av.get("prog_%d" % (i + 1)) or 0) or None
                except (TypeError, ValueError):
                    pct_pr = None
                curva_s.append({"mes": i + 1, "ej": pct_ej, "prog": pct_pr})
        return render_template(ax["archivo"], p=p, mes=mes, anio=anio, MESES=MESES,
                               ax=ax, icono=_AX_ICON.get(cod), A=A, av=av,
                               fe06_rows=rows, fe06_resumen=resumen,
                               fe06_sintesis=sintesis, resumen=liq,
                               trabajadores=trabajadores,
                               almacen_rows=almacen_rows,
                               actividades=actividades,
                               manifiesto=manifiesto,
                               meses_vis=meses_visibles(anio, mes),
                               curva_s=curva_s, hoy=date.today())

    @app.route("/anexos/<cod>/editar", methods=["GET", "POST"])
    def anexo_editar(cod):
        """Edición de los campos variables del anexo (persistidos en BD)."""
        ax = _AX_MAP.get(cod)
        if not ax:
            abort(404)
        p = get_proyecto()
        mes = param_int("mes", p.mes_actual, lo=1, hi=12)
        anio = p.anio
        campos = ANEXO_FORM.get(cod, [])
        A, av = get_anexo(cod)
        if request.method == "POST":
            A.n_doc = (request.form.get("n_doc") or "").strip().upper()[:60]
            A.fecha = _fecha_iso(request.form.get("fecha"))
            nuevos = {}
            for f in campos:
                raw = request.form.get(f["k"], "").strip()
                t = f.get("t", "text")
                if t == "date":
                    fecha = _fecha_iso(raw)
                    nuevos[f["k"]] = fecha.isoformat() if fecha else ""
                elif t == "number":
                    try:
                        nuevos[f["k"]] = float(raw) if raw else ""
                    except (TypeError, ValueError):
                        nuevos[f["k"]] = ""
                else:
                    nuevos[f["k"]] = raw
            if cod == "17":
                # guarda también los programados aunque hayan quedado vacíos
                for i in range(1, 13):
                    kk = "prog_%d" % i
                    if kk not in nuevos:
                        nuevos[kk] = ""
            A.datos = json.dumps(nuevos, ensure_ascii=False)
            db.session.commit()
            flash("Anexo N° %s guardado correctamente." % cod, "success")
            return redirect(url_for("anexo_editar", cod=cod, mes=mes, anio=anio))
        return render_template("anexos/anexo_editar.html", p=p, mes=mes, anio=anio,
                               MESES=MESES, ax=ax, campos=campos, A=A, av=av)

    @app.route("/api/resumen")
    def api_resumen():
        p = get_proyecto()
        return jsonify({
            "por_mes": ejecucion_por_mes(p.anio),
            "por_componente": ejecucion_por_componente(p.anio),
            "meses": MESES,
            "kpis": kpis(),
        })


app = create_app()


if __name__ == "__main__":
    # Por defecto escucha en la red local (0.0.0.0). Para modo solo-local:
    #   set HOST=127.0.0.1  (o inicie con iniciar_local.bat)
    host = os.environ.get("HOST", "0.0.0.0")
    try:
        port = int(os.environ.get("PORT", "5000"))
    except ValueError:
        port = 5000
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(debug=debug, host=host, port=port)
