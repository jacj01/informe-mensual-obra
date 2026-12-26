"""Funciones auxiliares de calculo compartidas por rutas y exportadores."""
import calendar
import json
import re
from datetime import date, timedelta

from flask import g
from models import (Proyecto, Presupuesto, Gasto, GastoDetalle,
                    AlmacenMovimiento, CajaChicaRendicion, ActividadEjecutada,
                    Trabajador, Suscripcion, Liquidacion, InformeFinal, db)
import databases as _bd

MESES = ["ENERO", "FEBRERO", "MARZO", "ABRIL", "MAYO", "JUNIO",
         "JULIO", "AGOSTO", "SETIEMBRE", "OCTUBRE", "NOVIEMBRE", "DICIEMBRE"]

DIAS_LETRA = {0: "L", 1: "M", 2: "M", 3: "J", 4: "V", 5: "S", 6: "D"}
DIAS_NOMBRE = {0: "Lunes", 1: "Martes", 2: "Miércoles", 3: "Jueves",
               4: "Viernes", 5: "Sábado", 6: "Domingo"}

COMPONENTES_FE06 = [
    "Costo Directo", "Gastos Generales", "Gastos de Supervisión",
    "Elaboración de Expediente Técnico", "Liquidación de Obra",
]

# Filas de ingreso de presupuesto (et y pim) en la cabecera.
# (componente, detalle) — el detalle determina el clasificador via el proyecto.
PRESUPUESTO_DETALLE = [
    ("Costo Directo", "PERSONAL"),
    ("Costo Directo", "BIENES"),
    ("Costo Directo", "SERVICIOS"),
    ("Gastos Generales", "PERSONAL"),
    ("Gastos Generales", "BIENES"),
    ("Gastos Generales", "SERVICIOS"),
    ("Gastos de Supervisión", "PERSONAL"),
    ("Gastos de Supervisión", "BIENES"),
    ("Gastos de Supervisión", "SERVICIOS"),
    ("Elaboración de Expediente Técnico", "ELABORACION DE EXPEDIENTE TECNICO"),
    ("Liquidación de Obra", "COSTO DE LIQUIDACION"),
]

# Mapea detalle -> campo del clasificador en Proyecto.
DET_CLAS_FLD = {
    "PERSONAL": "clasificador_personal",
    "BIENES": "clasificador_bienes",
    "SERVICIOS": "clasificador_servicios",
    "ELABORACION DE EXPEDIENTE TECNICO": "clasificador_expediente",
    "COSTO DE LIQUIDACION": "clasificador_liquidacion",
}

DET_ETIQUETA = {
    "PERSONAL": "PERSONAL",
    "BIENES": "BIENES",
    "SERVICIOS": "SERVICIOS",
    "ELABORACION DE EXPEDIENTE TECNICO": "ELABORACIÓN",
    "COSTO DE LIQUIDACION": "LIQUIDACIÓN",
}


def presupuesto_filas():
    """Datos de presupuesto (et, pim) por componente/detalle para la cabecera.
    Lee de Presupuesto; si falta, devuelve 0.0 (no crea rows).
    Incluye clasificadores extras configurados en la cabecera."""
    cfg = {(p.componente, p.detalle): p for p in _all_presupuestos()}
    base_dets = {det for _, det in PRESUPUESTO_DETALLE}
    out = []
    for comp, det in PRESUPUESTO_DETALLE:
        c = cfg.get((comp, det))
        out.append({
            "componente": comp,
            "detalle": det,
            "etiqueta": DET_ETIQUETA.get(det, det),
            "et": round(c.et or 0, 2) if c else 0.0,
            "pim": round(c.pim2026 or 0, 2) if c else 0.0,
        })
    p = get_proyecto()
    raw = getattr(p, "clasificadores_extra", "") or ""
    if raw:
        try:
            extras = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            extras = []
        for ex in extras:
            nombre = (ex.get("nombre") or "").strip().upper()
            componente = (ex.get("componente") or "Costo Directo").strip()
            if not nombre or nombre in base_dets:
                continue
            c = cfg.get((componente, nombre))
            out.append({
                "componente": componente,
                "detalle": nombre,
                "etiqueta": nombre,
                "et": round(c.et or 0, 2) if c else 0.0,
                "pim": round(c.pim2026 or 0, 2) if c else 0.0,
                "extra": True,
            })
    return out

# Actividades por defecto de la seccion II del Resumen Financiero (PANEL).
ACTIVIDADES_DEFECTO = [
    "Elaboración de requerimiento de bienes y servicios.",
    "Seguimiento de informes recibidos y emitidos para su ejecución.",
    "Elaboración de informes financieros mensuales.",
    "Coordinación con las diferentes áreas de la Municipalidad Distrital de Toraya "
    "para la correcta ejecución administrativa del proyecto.",
    "Requerimiento de modificaciones presupuestales según lo programado en el plan "
    "operativo institucional con la finalidad de garantizar la ejecución "
    "presupuestal en los diferentes componentes del proyecto.",
    "Elaboración de conformidades de orden de servicio para efectuar el pago "
    "correspondiente a los proveedores.",
]


def get_proyecto():
    """Devuelve el Proyecto en uso; lo crea en cero si la base aún no tiene.
    Se cachea por request en flask.g para evitar queries repetidas."""
    p = getattr(g, "_proyecto", None)
    if p is not None:
        return p
    p = Proyecto.query.first()
    if p is None:
        p = Proyecto()
        p.anio = date.today().year
        p.mes_actual = date.today().month
        db.session.add(p)
        db.session.commit()
    g._proyecto = p
    return p


def _all_presupuestos():
    """Presupuesto.query.all() cacheado por request."""
    rows = getattr(g, "_presupuestos", None)
    if rows is not None:
        return rows
    rows = Presupuesto.query.all()
    g._presupuestos = rows
    return rows


def _all_gastos_anio(anio):
    """Gasto + GastoDetalle de un año, cacheado por request.
    Devuelve lista de tuplas (componente, clasificador, mes, importe).
    Para PLLA, usa mes/año de fecha_devengado/fecha para reportes contables."""
    cache_key = f"_gastos_{anio}"
    cached = getattr(g, cache_key, None)
    if cached is not None:
        return cached
    mes_expr = db.case(
        (db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado != None),
         db.extract('month', Gasto.fecha_devengado)),
        (db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado == None, Gasto.fecha != None),
         db.extract('month', Gasto.fecha)),
        else_=Gasto.mes
    )
    rows = (db.session.query(
                Gasto.componente,
                Gasto.clasificador,
                mes_expr.label('mes_rep'),
                db.func.sum(GastoDetalle.cantidad * GastoDetalle.precio_unitario))
            .join(GastoDetalle, GastoDetalle.gasto_id == Gasto.id)
            .filter(Gasto.devengado == True)
            .filter(
                db.or_(
                    db.and_(Gasto.tipo_doc != 'PLLA', Gasto.anio == anio),
                    db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado != None,
                            db.extract('year', Gasto.fecha_devengado) == anio),
                    db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado == None, Gasto.fecha != None,
                            db.extract('year', Gasto.fecha) == anio),
                    db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado == None, Gasto.fecha == None,
                            Gasto.anio == anio),
                )
            )
            .group_by(Gasto.componente, Gasto.clasificador, mes_expr)
            .all())
    rows_out = [(comp, clasif, int(mes_rep) if mes_rep else mes_rep, total) for comp, clasif, mes_rep, total in rows]
    g._gastos_cache = getattr(g, "_gastos_cache", {})
    g._gastos_cache[cache_key] = rows_out
    return rows_out


def get_suscripcion():
    """Estado actual de la suscripción (fila única).

    La suscripción es global y vive en la base maestra, independientemente del
    administrador o de la base a la que apunte la sesión de la petición.
    """
    return _bd.master_session.query(Suscripcion).first()


def suscripcion_usuario(u):
    """Suscripción efectiva (dict) de un usuario.

    Un Administrador con licencia propia (susc_activa definida) usa sus propios
    datos; si aún no la tiene (susc_activa NULL) hereda la licencia global de
    la base maestra. Para operadores se debe pasar la cuenta de su
    Administrador (el propietario de la licencia).
    """
    hoy = date.today()
    if u is not None and getattr(u, "rol", None) == "Super Usuario":
        # El Super Usuario (cuenta principal) no tiene límites de licencia.
        return {
            "plan": "Cuenta Principal",
            "fecha_inicio": None,
            "fecha_fin": None,
            "activa": True,
            "vigente": True,
            "dias_restantes": 9999,
            "es_super": True,
        }
    if u is not None and getattr(u, "rol", None) == "Administrador" \
            and u.susc_activa is not None:
        fin = u.susc_fin
        return {
            "plan": u.susc_plan or "",
            "fecha_inicio": u.susc_inicio,
            "fecha_fin": fin,
            "activa": bool(u.susc_activa),
            "vigente": bool(u.susc_activa and fin and fin >= hoy),
            "dias_restantes": (fin - hoy).days if fin else 0,
            "es_super": False,
        }
    s = get_suscripcion()
    return {
        "plan": s.plan if s else "",
        "fecha_inicio": s.fecha_inicio if s else None,
        "fecha_fin": s.fecha_fin if s else None,
        "activa": bool(s and s.activa),
        "vigente": bool(s and s.vigente),
        "dias_restantes": s.dias_restantes if s else 0,
        "es_super": bool(u and getattr(u, "rol", None) == "Super Usuario"),
    }


def suscripcion_vigente(u=None):
    """True si la licencia efectiva del usuario (o la global) está vigente."""
    if u is not None:
        return bool(suscripcion_usuario(u)["vigente"])
    s = get_suscripcion()
    return bool(s and s.vigente)


def fmt(n):
    if n is None:
        return "0.00"
    return f"{n:,.2f}"


def gastos_mes(mes, anio, devengado=None):
    """Gastos de un periodo. Si devengado es True/False filtra por ese estado.
    Para planillas PLLA devengadas, se usa la fecha de devengado para ubicar en el mes/año
    correspondiente al reporte (según lo ingresado al devengar)."""
    from datetime import date
    # Build conditions more explicitly
    q = Gasto.query
    # We need custom filter
    conds = []
    # non-PLLA
    conds.append(db.and_(Gasto.tipo_doc != "PLLA", Gasto.mes == mes, Gasto.anio == anio))
    # PLLA with fecha_devengado
    try:
        conds.append(db.and_(Gasto.tipo_doc == "PLLA", Gasto.fecha_devengado != None,
                             db.func.strftime('%m', Gasto.fecha_devengado).cast(db.Integer) == mes,
                             db.func.strftime('%Y', Gasto.fecha_devengado).cast(db.Integer) == anio))
    except Exception:
        pass
    # PLLA with fecha fallback
    try:
        conds.append(db.and_(Gasto.tipo_doc == "PLLA", Gasto.fecha_devengado == None, Gasto.fecha != None,
                             db.func.strftime('%m', Gasto.fecha).cast(db.Integer) == mes,
                             db.func.strftime('%Y', Gasto.fecha).cast(db.Integer) == anio))
    except Exception:
        pass
    # PLLA fallback to original
    conds.append(db.and_(Gasto.tipo_doc == "PLLA", Gasto.fecha_devengado == None, Gasto.fecha == None,
                         Gasto.mes == mes, Gasto.anio == anio))
    q = q.filter(db.or_(*conds))
    if devengado is not None:
        q = q.filter(Gasto.devengado == devengado)
    return q.order_by(Gasto.orden, Gasto.id).all()


def total_gastos_mes(mes, anio, devengado=None):
    return round(sum(g.importe for g in gastos_mes(mes, anio, devengado)), 2)


def mes_inicio_manifiesto(anio):
    """Primer mes del anio con gastos devengados (mes en que se inicio el
    ingreso de datos). Sirve de base para el correlativo del manifiesto.
    Para PLLA usa fecha_devengado/fecha."""
    mes_expr = db.case(
        (db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado != None),
         db.extract('month', Gasto.fecha_devengado)),
        (db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado == None, Gasto.fecha != None),
         db.extract('month', Gasto.fecha)),
        else_=Gasto.mes
    )
    m = (db.session.query(db.func.min(mes_expr))
         .join(GastoDetalle, GastoDetalle.gasto_id == Gasto.id)
         .filter(Gasto.devengado == True)
         .filter(
             db.or_(
                 db.and_(Gasto.tipo_doc != 'PLLA', Gasto.anio == anio),
                 db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado != None,
                         db.extract('year', Gasto.fecha_devengado) == anio),
                 db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado == None, Gasto.fecha != None,
                         db.extract('year', Gasto.fecha) == anio),
                 db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado == None, Gasto.fecha == None,
                         Gasto.anio == anio),
             )
         )
         .scalar())
    try:
        m = int(m) if m else 1
    except Exception:
        m = 1
    return m if m else 1


def ejecucion_por_mes(anio):
    """Suma de importes devengados por mes (1-12) para el anio dado.
    Para PLLA usa fecha_devengado/fecha para ubicarlo en el mes correspondiente."""
    out = [0.0] * 12
    mes_expr = db.case(
        (db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado != None),
         db.extract('month', Gasto.fecha_devengado)),
        (db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado == None, Gasto.fecha != None),
         db.extract('month', Gasto.fecha)),
        else_=Gasto.mes
    )
    rows = (db.session.query(mes_expr,
                             db.func.sum(GastoDetalle.cantidad * GastoDetalle.precio_unitario))
            .join(GastoDetalle, GastoDetalle.gasto_id == Gasto.id)
            .filter(Gasto.devengado == True)
            .filter(
                db.or_(
                    db.and_(Gasto.tipo_doc != 'PLLA', Gasto.anio == anio),
                    db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado != None,
                            db.extract('year', Gasto.fecha_devengado) == anio),
                    db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado == None, Gasto.fecha != None,
                            db.extract('year', Gasto.fecha) == anio),
                    db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado == None, Gasto.fecha == None,
                            Gasto.anio == anio),
                )
            )
            .group_by(mes_expr).all())
    for mes, total in rows:
        if mes:
            m = int(mes)
            if 1 <= m <= 12:
                out[m - 1] = round(total or 0, 2)
    return out


def meses_con_ejecucion(anio):
    """Indices (1-12) de los meses con gastos devengados en el anio dado.
    Para PLLA usa fecha_devengado/fecha."""
    mes_expr = db.case(
        (db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado != None),
         db.extract('month', Gasto.fecha_devengado)),
        (db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado == None, Gasto.fecha != None),
         db.extract('month', Gasto.fecha)),
        else_=Gasto.mes
    )
    rows = (db.session.query(mes_expr,
                             db.func.sum(GastoDetalle.cantidad * GastoDetalle.precio_unitario))
            .join(GastoDetalle, GastoDetalle.gasto_id == Gasto.id)
            .filter(Gasto.devengado == True)
            .filter(
                db.or_(
                    db.and_(Gasto.tipo_doc != 'PLLA', Gasto.anio == anio),
                    db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado != None,
                            db.extract('year', Gasto.fecha_devengado) == anio),
                    db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado == None, Gasto.fecha != None,
                            db.extract('year', Gasto.fecha) == anio),
                    db.and_(Gasto.tipo_doc == 'PLLA', Gasto.fecha_devengado == None, Gasto.fecha == None,
                            Gasto.anio == anio),
                )
            )
            .group_by(mes_expr).all())
    return sorted({int(mes) for mes, total in rows if mes and (total or 0) > 0 and 1 <= int(mes) <= 12})


def mes_inicio_obra():
    """Mes (1-12) en que inicio la obra, segun la 'Fecha de inicio de obra'
    registrada en Datos del Proyecto; 1 (enero) si no esta definida."""
    f = get_proyecto().fecha_inicio
    return f.month if f else 1


# Fallback de clasificadores-base (usado al crear Presupuesto nuevo)
_CLAS_FALLBACK = {
    "PERSONAL": "2.6.2.3.99.3",
    "BIENES": "2.6.2.3.99.4",
    "SERVICIOS": "2.6.2.3.99.5",
    "ELABORACION DE EXPEDIENTE TECNICO": "2.6.8.1.3.1",
    "COSTO DE LIQUIDACION": "LIQUIDACION",
}


def detalle_clasificador(detalle):
    """Codigo de clasificador del proyecto para un detalle (PERSONAL/BIENES/...)."""
    p = get_proyecto()
    fld = DET_CLAS_FLD.get(detalle)
    if fld:
        return getattr(p, fld) or _CLAS_FALLBACK.get(detalle, "")
    return ""


def meses_visibles(anio, mes):
    """Meses a mostrar en el FE-06: desde el mes de inicio de obra hasta el mes
    seleccionado, mas los meses con ejecucion que queden fuera de ese rango."""
    inicio = mes_inicio_obra()
    activos = [m for m in meses_con_ejecucion(anio) if m >= inicio]
    return sorted(set(activos) | set(range(inicio, mes + 1)))


def incluir_anios():
    """True si se deben mostrar los anos anteriores."""
    p = get_proyecto()
    num = p.num_anios_anteriores if p.num_anios_anteriores is not None else 3
    return num > 0


def clasificadores_proyecto():
    """Clasificadores configurados en la cabecera: codigo -> etiqueta."""
    p = get_proyecto()
    result = {
        (p.clasificador_personal or "2.6.2.3.99.3"): "PERSONAL",
        (p.clasificador_bienes or "2.6.2.3.99.4"): "BIENES",
        (p.clasificador_servicios or "2.6.2.3.99.5"): "SERVICIOS",
        (p.clasificador_expediente or "2.6.8.1.3.1"): "ELABORACION DE EXPEDIENTE TECNICO",
        (p.clasificador_liquidacion or "LIQUIDACION"): "COSTO DE LIQUIDACION",
    }
    raw = getattr(p, "clasificadores_extra", "") or ""
    if raw:
        try:
            extras = json.loads(raw)
            for item in extras:
                codigo = (item.get("codigo") or "").strip().upper()
                nombre = (item.get("nombre") or "").strip().upper()
                if codigo and nombre:
                    result[codigo] = nombre
        except (json.JSONDecodeError, TypeError):
            pass
    return result


def ejecucion_por_componente(anio):
    # Incluye TODOS los componentes presentes en la config de Presupuesto
    # (Costo Directo, Gastos Generales, Gastos de Supervisión,
    #  Elaboracion de Expediente Tecnico, Liquidacion de Obra).
    comps = [c[0] for c in db.session.query(Presupuesto.componente.distinct())
             if c[0] not in (None, "")]
    out = {c: 0.0 for c in comps}
    rows = (db.session.query(Gasto.componente,
                             db.func.sum(GastoDetalle.cantidad * GastoDetalle.precio_unitario))
            .join(GastoDetalle, GastoDetalle.gasto_id == Gasto.id)
            .filter(Gasto.anio == anio, Gasto.devengado == True)
            .group_by(Gasto.componente).all())
    for comp, total in rows:
        out[comp] = round(total or 0, 2)
    return out


def ampliacion_presupuestal():
    """Monto de la ampliacion presupuestal activa (0 si no hay)."""
    p = get_proyecto()
    if p and p.ampliacion_presupuestal:
        return round(p.monto_ampliacion or 0, 2)
    return 0.0


def pim_total():
    """PIM efectivo del ano actual incluyendo la ampliacion presupuestal si existe."""
    return round(sum(p.pim2026 or 0 for p in _all_presupuestos())
                 + ampliacion_presupuestal(), 2)


def et_total():
    """Presupuesto total segun Expediente Tecnico (suma de configuraciones)."""
    return round(sum(p.et or 0 for p in _all_presupuestos()), 2)


def ejecutado_anio(anio):
    return round(sum(total or 0 for _, _, _, total in _all_gastos_anio(anio)), 2)


def ejecutado_acumulado_anterior():
    """Ejecucion de los años anteriores desde la configuracion presupuestal.
    Solo suma las columnas correspondientes a los años activos (num_anios_anteriores)."""
    p = get_proyecto()
    num = p.num_anios_anteriores if p.num_anios_anteriores is not None else 3
    num = max(0, min(3, num))
    rows = _all_presupuestos()
    total = 0.0
    for i in range(1, num + 1):
        yr = p.anio - i
        col = f"ejec{yr}"
        total += sum(getattr(row, col, 0) or 0 for row in rows)
    return round(total, 2)


def kpis(anio=None, mes=None):
    p = get_proyecto()
    anio = anio or p.anio
    mes = mes or p.mes_actual
    pim = pim_total()
    ejec = ejecutado_anio(anio)
    anterior = ejecutado_acumulado_anterior()
    et = et_total()
    return {
        "pim": pim,
        "ejecutado_anio": ejec,
        "porc_anio": (ejec / pim * 100) if pim else 0,
        "saldo_anio": round(pim - ejec, 2),
        "gasto_mes": total_gastos_mes(mes, anio, devengado=True),
        "presupuesto_total": et,
        "acumulado_total": round(ejec + anterior, 2),
        "saldo_proyecto": round(et - (ejec + anterior), 2),
    }


def fe06_rows():
    """Filas para el formato FE-06 con calculo de ejecucion 2026 desde gastos.

    Genera EXPLICITAMENTE las filas PERSONAL, BIENES, SERVICIOS (y
    LIQUIDACION para Liquidacion de Obra) para cada componente, usando los
    clasificadores definidos en Datos del Proyecto (con fallback a los
    codigos base 2.6.2.3.99.x). Asi se garantiza que aparecen todas las
    filas siempre, incluso con montos cero, y el total de Expediente Tecnico
    cuadra con el Presupuesto Total del proyecto."""
    p = get_proyecto()
    anio = p.anio
    clas_personal = p.clasificador_personal or "2.6.2.3.99.3"
    clas_bienes = p.clasificador_bienes or "2.6.2.3.99.4"
    clas_servicios = p.clasificador_servicios or "2.6.2.3.99.5"
    clas_liquidacion = p.clasificador_liquidacion or "LIQUIDACION"
    clas_expediente = p.clasificador_expediente or "2.6.8.1.3.1"

    # Para cada componente, ¿qué clasificadores+dets deben aparecer?
    CLAS_DEFECTO = [
        ("Costo Directo", clas_personal, "PERSONAL"),
        ("Costo Directo", clas_bienes, "BIENES"),
        ("Costo Directo", clas_servicios, "SERVICIOS"),
        ("Gastos Generales", clas_personal, "PERSONAL"),
        ("Gastos Generales", clas_bienes, "BIENES"),
        ("Gastos Generales", clas_servicios, "SERVICIOS"),
        ("Gastos de Supervisión", clas_personal, "PERSONAL"),
        ("Gastos de Supervisión", clas_bienes, "BIENES"),
        ("Gastos de Supervisión", clas_servicios, "SERVICIOS"),
        ("Elaboración de Expediente Técnico", clas_expediente, "ELABORACION DE EXPEDIENTE TECNICO"),
        ("Liquidación de Obra", clas_liquidacion, "COSTO DE LIQUIDACION"),
    ]

    orden_detalle = {"PERSONAL": 0, "BIENES": 1, "SERVICIOS": 2,
                     "ELABORACION DE EXPEDIENTE TECNICO": 3,
                     "COSTO DE LIQUIDACION": 4}

    # Cache de configs de Presupuesto por (componente, detalle) — 1 sola query
    cfg_cache = {}
    for cfg in _all_presupuestos():
        if cfg.componente:
            cfg_cache[(cfg.componente, cfg.detalle)] = cfg

    # UNA sola query de gastos en vez de 11 individuales
    gastos_data = _all_gastos_anio(anio)
    gastos_map = {}  # (componente, clasificador) -> [importe, ...]
    for comp, clasif, mes, total in gastos_data:
        key = (comp, clasif)
        if key not in gastos_map:
            gastos_map[key] = [0.0] * 12
        gastos_map[key][mes - 1] = round(gastos_map[key][mes - 1] + (total or 0), 2)

    # Años anteriores efectivamente considerados (num_anios_anteriores). Si la
    # configuración excluye alguno, su columna y el acumulado no lo cuentan.
    num_anios = p.num_anios_anteriores if p.num_anios_anteriores is not None else 3
    num_anios = max(0, min(3, num_anios))
    anios_activos = {anio - i for i in range(1, num_anios + 1)}

    def _act(yr):
        return yr in anios_activos

    rows = []
    usados = set()
    for comp in COMPONENTES_FE06:
        clasificadores_comp = [(clas, det) for _comp, clas, det in CLAS_DEFECTO
                               if _comp == comp]
        for clasif, detalle in clasificadores_comp:
            clasif_real = clasif
            cfg = cfg_cache.get((comp, detalle))
            et = cfg.et or 0 if cfg else 0
            e2023 = (cfg.ejec2023 or 0) if (cfg and _act(2023)) else 0
            e2024 = (cfg.ejec2024 or 0) if (cfg and _act(2024)) else 0
            e2025 = (cfg.ejec2025 or 0) if (cfg and _act(2025)) else 0
            pim = cfg.pim2026 or 0 if cfg else 0
            mensual = gastos_map.get((comp, clasif_real), [0.0] * 12)
            usados.add((comp, clasif_real))
            total_anio = round(sum(mensual), 2)
            acum_total = round(e2023 + e2024 + e2025 + total_anio, 2)
            rows.append({
                "componente": comp,
                "clasificador": clasif_real,
                "detalle": detalle,
                "et": et,
                "e2023": e2023,
                "e2024": e2024,
                "e2025": e2025,
                "pim": pim,
                "mensual": mensual,
                "total_anio": total_anio,
                "porc_pim": (total_anio / pim * 100) if pim else 0,
                "saldo_pim": round(pim - total_anio, 2),
                "acum_total": acum_total,
                "porc_et": (acum_total / et * 100) if et else 0,
                "saldo_et": round(et - acum_total, 2),
            })

    # Gastos cuyo clasificador ya no coincide con la configuración de
    # Presupuesto (p.ej. se cambio el clasificador en Datos del Proyecto):
    # se agregan como fila extra del componente para no perder el monto en el
    # FE-06/PANEL (el KPI del panel sí los suma via _all_gastos_anio).
    clasi_proy = clasificadores_proyecto()
    for (comp, clasif), mensual in gastos_map.items():
        if (comp, clasif) in usados or comp not in COMPONENTES_FE06:
            continue
        detalle = clasi_proy.get(clasif) or clasif
        rows.append({
            "componente": comp,
            "clasificador": clasif,
            "detalle": detalle,
            "et": 0.0, "e2023": 0.0, "e2024": 0.0, "e2025": 0.0, "pim": 0.0,
            "mensual": mensual,
            "total_anio": round(sum(mensual), 2),
            "porc_pim": 0,
            "saldo_pim": 0.0,
            "acum_total": round(sum(mensual), 2),
            "porc_et": 0,
            "saldo_et": 0.0,
        })
    return rows



def fe06_resumen(rows):
    """Totales por componente para FE-06."""
    resumen = {}
    for comp in COMPONENTES_FE06:
        items = [r for r in rows if r["componente"] == comp]
        resumen[comp] = {
            "et": round(sum(r["et"] for r in items), 2),
            "e2023": round(sum(r["e2023"] for r in items), 2),
            "e2024": round(sum(r["e2024"] for r in items), 2),
            "e2025": round(sum(r["e2025"] for r in items), 2),
            "pim": round(sum(r["pim"] for r in items), 2),
            "mensual": [round(sum(r["mensual"][i] for r in items), 2) for i in range(12)],
            "total_anio": round(sum(r["total_anio"] for r in items), 2),
            "saldo_pim": round(sum(r["saldo_pim"] for r in items), 2),
            "acum_total": round(sum(r["acum_total"] for r in items), 2),
            "saldo_et": round(sum(r["saldo_et"] for r in items), 2),
        }
    return resumen


def fe06_sintesis(mes, anio=None):
    """Síntesis para FE-06 (Resumen a Nivel PIM y a Nivel de Expediente).

    El saldo a nivel de expediente respeta la configuración presupuestal:
    si los años anteriores están incluidos se resta su ejecución final
    (2023+2024+2025); si no, solo se resta el ejecutado del año en curso.
    """
    p = get_proyecto()
    anio = anio or p.anio
    resumen = fe06_resumen(fe06_rows())
    totales_mensual = [round(sum(r["mensual"][i] for r in resumen.values()), 2)
                       for i in range(12)]
    s = {
        "et": round(sum(r["et"] for r in resumen.values()), 2),
        "e2023": round(sum(r["e2023"] for r in resumen.values()), 2),
        "e2024": round(sum(r["e2024"] for r in resumen.values()), 2),
        "e2025": round(sum(r["e2025"] for r in resumen.values()), 2),
        "pim": round(sum(r["pim"] for r in resumen.values()) +
                    ampliacion_presupuestal(), 2),
        "ejec_anio": round(sum(r["total_anio"] for r in resumen.values()), 2),
        "acum_total": round(sum(r["acum_total"] for r in resumen.values()), 2),
        "mes_actual": totales_mensual[mes - 1],
        "ampliacion": ampliacion_presupuestal(),
    }
    s["saldo_pim"] = round(s["pim"] - s["ejec_anio"], 2)
    if incluir_anios():
        s["saldo_proyecto"] = round(s["et"] - s["acum_total"], 2)
    else:
        s["saldo_proyecto"] = round(s["et"] - s["ejec_anio"], 2)
    return s


def panel_cuadro1(anio=None):
    """Filas del CUADRO No 1 (Balance de Ejecución del Ejercicio) para el
    Resumen Financiero (hoja PANEL), usando los datos del proyecto y la
    ejecución real registrada en el aplicativo."""
    p = get_proyecto()
    anio = anio or p.anio
    resumen = fe06_resumen(fe06_rows())
    ejec = ejecucion_por_componente(anio)
    cd = resumen["Costo Directo"]
    gg = resumen["Gastos Generales"]

    def fila(n, concepto, pi, pa, ea):
        pct = round(ea / pa * 100, 2) if (pa or 0) > 0 else None
        saldo = round(pa - ea, 2) if (pa is not None and ea is not None) else None
        return {"n": n, "concepto": concepto, "pi": pi, "pa": pa,
                "ea": ea, "pct": pct, "saldo": saldo}

    rows = [
        fila(1, "COSTO DIRECTO", p.costo_directo, cd["pim"], ejec["Costo Directo"]),
        fila(2, "GASTOS GENERALES", p.gastos_generales, gg["pim"], ejec["Gastos Generales"]),
        fila(3, "UTILIDAD", 0.0, None, None),
        fila(4, "", None, None, None),
        fila(5, "GASTOS NO ELEGIBLES", 0.0, None, None),
    ]
    for n in range(6, 16):
        rows.append(fila(n, "", None, None, None))
    return rows


def numero_a_letras(n):
    """Numero entero positivo en letras (espanol)."""
    U = ["", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve"]
    D = ["", "diez", "veinte", "treinta", "cuarenta", "cincuenta",
         "sesenta", "setenta", "ochenta", "noventa"]
    E = {11: "once", 12: "doce", 13: "trece", 14: "catorce", 15: "quince",
         16: "dieciseis", 17: "diecisiete", 18: "dieciocho", 19: "diecinueve"}
    C = ["", "ciento", "doscientos", "trescientos", "cuatrocientos", "quinientos",
         "seiscientos", "setecientos", "ochocientos", "novecientos"]

    def tres(n):
        partes = []
        c = n // 100
        if c:
            partes.append("cien" if c == 1 and n % 100 == 0 else C[c])
        n %= 100
        if 10 < n < 20:
            partes.append(E[n])
        elif n:
            d, u = n // 10, n % 10
            if d == 2 and u:
                partes.append("veinti" + U[u])
            elif d:
                partes.append(D[d])
                if u:
                    partes.append("y " + U[u])
            elif u:
                partes.append(U[u])
        return " ".join(partes)

    n = int(n or 0)
    if n == 0:
        return "cero"
    millones = n // 1000000
    miles = (n % 1000000) // 1000
    cientos = n % 1000
    partes = []
    if millones:
        partes.append("un millon" if millones == 1 else tres(millones) + " millones")
    if miles:
        partes.append("mil" if miles == 1 else tres(miles) + " mil")
    if cientos:
        partes.append(tres(cientos))
    return " ".join(partes)


def monto_letras(monto):
    """Monto en letras: 'un millon ciento veinte y dos mil ... con 52/100 soles'.

    Los montos negativos se escriben anteponiendo 'menos' (sin basura de
    numeros negativos en numero_a_letras)."""
    monto = round(monto or 0, 2)
    signo = "menos " if monto < 0 else ""
    monto = abs(monto)
    enteros = int(monto)
    cent = int(round((monto - enteros) * 100))
    return f"{signo}{numero_a_letras(enteros)} con {cent:02d}/100 soles"


def get_liquidacion():
    """Fila única de liquidación (la crea en cero si aún no existe)."""
    L = getattr(g, "_liquidacion", None)
    if L is not None:
        return L
    L = Liquidacion.query.first()
    if L is None:
        L = Liquidacion()
        p = get_proyecto()
        L.fecha_termino = p.fecha_fin if p and p.fecha_fin else None
        db.session.add(L)
        db.session.commit()
    g._liquidacion = L
    return L


def get_informe_final():
    """Fila única del informe final (la crea en cero si aún no existe)."""
    I = getattr(g, "_informe_final", None)
    if I is not None:
        return I
    I = InformeFinal.query.first()
    if I is None:
        I = InformeFinal()
        db.session.add(I)
        db.session.commit()
    g._informe_final = I
    return I


DOCUMENTOS_INFORME_FINAL = [
    "Declaratoria de viabilidad del Proyecto de Inversión.",
    "Copias del expediente técnico inicial, adicionales, deductivos y ampliaciones de plazo, aprobados por documento resolutivo.",
    "Informe de compatibilidad del proyecto, realizado por el residente y el supervisor o inspector de obra.",
    "Memoria descriptiva valorizada del Proyecto de Inversión.",
    "Informe financiero del Proyecto de Inversión: resumen de gastos efectuados por divisionaria —Personal, Bienes, Servicios y Adquisición de Activos No Financieros, para costos directos; y costos indirectos (gastos generales, supervisión, seguimiento y evaluación, etc.), según corresponda.",
    "Informe físico (metrados realmente ejecutados, mayores metrados, metrados deductivos, valorización final de la obra, valorización de mayores metas y valorización de obras nuevas).",
    "Certificados de control de calidad y protocolos de pruebas de campo (presión hidráulica, hermeticidad, resistividad, etc.), de acuerdo con el tipo de proyecto.",
    "Inventario final de materiales en cancha adquiridos con cargo al Proyecto de Inversión, y saldos patrimoniales transferidos con documento resolutivo.",
    "Inventario de equipos, herramientas y otros bienes de activo fijo adquiridos con cargo al presupuesto del Proyecto de Inversión ejecutado.",
    "Movimiento de almacén en obra según los Anexos A y B del Cuadro N.° 1; adjuntar Bincard, vales de consumo de combustible, Notas de Entrada de Almacenes (NEA) y saldo de materiales en cancha.",
    "Resumen de maquinaria y equipos utilizados, adjuntando partes diarios.",
    "Panel fotográfico de la ejecución del Proyecto (antes, durante y después).",
    "Planos de replanteo finales del proyecto, visados por el residente y el supervisor o inspector.",
    "Cuaderno de obra, en original.",
    "Documentos que sustenten los gastos efectuados en la ejecución del Proyecto de Inversión Pública (C/P, O/C, O/S, PeCOSA, Planillas).",
    "Resoluciones de aprobación y convenios.",
    "Actas de: entrega de terreno (adjuntar título de propiedad según corresponda), inicio de los trabajos, culminación de los trabajos, recepción del proyecto (según corresponda), internamiento de insumos nuevos y de insumos usados (materiales, herramientas) al almacén central de la Entidad.",
    "Licencia de construcción y conformidad de obra.",
    "Formato N.° 9 - Cierre de inversiones.",
    "Otros que el ejecutor considere necesarios para demostrar la ejecución de la obra.",
]


def obtener_indices_documentos(informe):
    """Devuelve la lista ordenada de índices (0..len-1) de documentos seleccionados.

    Si informe.documentos es None o cadena vacía, por defecto devuelve todos los
    índices (retrocompatibilidad e inicialización). Si se guardó una lista vacía
    explícita ('[]'), devuelve lista vacía.
    """
    if informe is None:
        return list(range(len(DOCUMENTOS_INFORME_FINAL)))
    raw = getattr(informe, "documentos", None)
    if raw is None or raw == "":
        return list(range(len(DOCUMENTOS_INFORME_FINAL)))
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            indices = []
            for item in data:
                try:
                    idx = int(item)
                    if 0 <= idx < len(DOCUMENTOS_INFORME_FINAL):
                        indices.append(idx)
                except (ValueError, TypeError):
                    if item in DOCUMENTOS_INFORME_FINAL:
                        indices.append(DOCUMENTOS_INFORME_FINAL.index(item))
            return sorted(list(set(indices)))
    except Exception:
        pass
    return list(range(len(DOCUMENTOS_INFORME_FINAL)))


def obtener_documentos_seleccionados(informe):
    """Devuelve los textos de los documentos seleccionados para adjuntar."""
    indices = obtener_indices_documentos(informe)
    return [DOCUMENTOS_INFORME_FINAL[i] for i in indices]


def liquidacion_resumen():
    """Cuadros de la liquidación financiera: comparativo por componente y por
    clasificador (Exp. Técnico, ejecutado acumulado, % y saldo) más totales.

    Usa la misma agregación del formato FE-06 (años anteriores de la
    configuración presupuestal + ejecución real del año en curso).
    Si la configuración presupuestal excluye los años anteriores, el
    ejecutado acumulado es solo la ejecución del año en curso (coherente
    con el anexo FE-06 y el PANEL).
    """
    rows = fe06_rows()
    resumen = fe06_resumen(rows)
    incluir = incluir_anios()

    def acum_efectivo(r):
        return r["acum_total"] if incluir else r["total_anio"]

    por_componente = []
    for comp in COMPONENTES_FE06:
        r = resumen[comp]
        acum = acum_efectivo(r)
        por_componente.append({
            "componente": comp,
            "et": r["et"],
            "acum_total": acum,
            "porc_et": round(acum / r["et"] * 100, 2) if r["et"] else 0,
            "saldo_et": round(r["et"] - acum, 2),
        })
    por_clasificador = []
    for r in rows:
        acum = acum_efectivo(r)
        por_clasificador.append({
            "componente": r["componente"],
            "detalle": r["detalle"],
            "et": r["et"],
            "acum_total": acum,
            "porc_et": round(acum / r["et"] * 100, 2) if r["et"] else 0,
            "saldo_et": round(r["et"] - acum, 2),
        })
    et_total = round(sum(r["et"] for r in por_componente), 2)
    ejec_total = round(sum(r["acum_total"] for r in por_componente), 2)
    saldo_total = round(et_total - ejec_total, 2)
    return {
        "por_componente": por_componente,
        "por_clasificador": por_clasificador,
        "totales": {
            "et": et_total,
            "ejecutado": ejec_total,
            "saldo": saldo_total,
            "porc": round(ejec_total / et_total * 100, 2) if et_total else 0,
        },
    }


def liquidacion_pendientes():
    """Gastos del año en curso aún no devengados (compromisos por pagar)."""
    p = get_proyecto()
    return (Gasto.query.filter(Gasto.anio == p.anio, Gasto.devengado == False)
            .order_by(Gasto.orden, Gasto.id).all())


def formato_consolidado():
    """Formatos financieros CONSOLIDADOS de toda la ejecución del proyecto.

    Reúne todos los meses registrados en el aplicativo para integrarlos en la
    Liquidación Financiera y en el Informe Financiero Final:
      - 'manifiesto': Manifiesto de Gasto acumulado (detalle completo por mes),
      - 'fe05': FE-05 Ejecución Mensual (matriz por componente/clasificador y mes),
      - 'fe06': FE-06 Presupuesto vs Ejecutado (cuadro comparativo completo).
    """
    p = get_proyecto()
    anio = p.anio
    meses = meses_con_ejecucion(anio)
    if meses:
        periodo = (f"ACUMULADO {MESES[meses[0] - 1]} - "
                   f"{MESES[meses[-1] - 1]} - {anio}")
    else:
        periodo = f"ACUMULADO - {anio}"

    # ---------- Manifiesto de Gasto acumulado (todos los meses) ----------
    orden_comp = ["Costo Directo", "Gastos Generales", "Gastos de Supervisión",
                  "Elaboración de Expediente Técnico", "Liquidación de Obra"]
    gastos = (Gasto.query.filter(Gasto.anio == anio, Gasto.devengado == True)
              .order_by(Gasto.mes, Gasto.orden, Gasto.id).all())
    cls_proy = clasificadores_proyecto()

    grupos = {}
    por_mes = {}
    for g in gastos:
        key = (g.componente or "", g.clasificador or "")
        gr = grupos.setdefault(key, {"componente": g.componente or "",
                                     "clasificador": g.clasificador or "",
                                     "filas": [], "subtotal": 0.0})
        mesn = g.mes or 0
        por_mes[mesn] = round(por_mes.get(mesn, 0) + g.importe, 2)
        # Misma orden (mes + SIAF + tipo + numero + proveedor) = una sola linea.
        clave_orden = (mesn, g.siaf or "", g.tipo_doc or "",
                       g.num_doc or "", g.proveedor or "")
        first = gr.get("_ultima_orden") != clave_orden
        gr["_ultima_orden"] = clave_orden
        for idx_d, d in enumerate(g.detalles):
            gr["filas"].append({
                "mes": MESES[mesn - 1] if 1 <= mesn <= 12 else "",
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

    secciones_m = []
    for key in sorted(grupos, key=orden_seccion):
        gr = grupos[key]
        gr.pop("_ultima_orden", None)
        gr["subtotal"] = round(gr["subtotal"], 2)
        nombre_cl = cls_proy.get(gr["clasificador"]) or gr["clasificador"]
        gr["label"] = f"{gr['componente'].upper()} - {nombre_cl}"
        prov_cont = 0
        for fila in gr["filas"]:
            if fila["prov_first"]:
                prov_cont += 1
            fila["prov_num"] = prov_cont
        secciones_m.append(gr)

    total_m = round(sum(s["subtotal"] for s in secciones_m), 2)

    # ---------- FE-05 / FE-06 (matrices y comparativo, todas las fuentes) ----------
    rows = fe06_rows()
    resumen = fe06_resumen(rows)
    fe06_totales_mensual = [round(sum(r["mensual"][i] for r in resumen.values()), 2)
                            for i in range(12)]
    sintesis = fe06_sintesis(p.mes_actual, anio)
    meses_vis = meses_visibles(anio, p.mes_actual)

    return {
        "anio": anio,
        "periodo": periodo,
        "meses": meses,
        "manifiesto": {"secciones": secciones_m, "por_mes": por_mes,
                       "total": total_m},
        "fe05": {
            "meses": meses_vis,
            "filas": [{"componente": r["componente"], "detalle": r["detalle"],
                       "clasificador": r["clasificador"], "mensual": r["mensual"],
                       "total_anio": r["total_anio"]} for r in rows],
            "totales_mensual": fe06_totales_mensual,
            "total_anio": round(sum(r["total_anio"] for r in rows), 2),
        },
        "fe06": {"rows": rows, "resumen": resumen,
                 "sintesis": sintesis, "totales_mensual": fe06_totales_mensual,
                 "incluir_anios": incluir_anios()},
    }


def actividades_mes(mes, anio=None):
    """Actividades ejecutadas de la seccion II del Resumen Financiero para un
    mes/anio. Si el mes aun no tiene actividades registradas, devuelve la lista
    por defecto (sin persistir)."""
    anio = anio or get_proyecto().anio
    filas = (ActividadEjecutada.query
             .filter(ActividadEjecutada.mes == mes,
                     ActividadEjecutada.anio == anio)
             .order_by(ActividadEjecutada.orden, ActividadEjecutada.id)
             .all())
    if filas:
        return filas
    return [ActividadEjecutada(descripcion=t, orden=i + 1, mes=mes, anio=anio)
            for i, t in enumerate(ACTIVIDADES_DEFECTO)]


def panel_datos(mes, anio=None):
    """Datos completos de la hoja PANEL (Resumen Financiero mensual) para su
    replica fiel en HTML: todos los cuadros, titulos, textos y calculos."""
    p = get_proyecto()
    anio = anio or p.anio
    num_anios = p.num_anios_anteriores if p.num_anios_anteriores is not None else 3
    num_anios = max(0, min(3, num_anios))
    incluir = num_anios > 0
    rows = fe06_rows()
    resumen = fe06_resumen(rows)
    mes_inicio = 1
    try:
        if getattr(p, 'fecha_inicio') and p.fecha_inicio:
            if p.fecha_inicio.year == anio or p.fecha_inicio.year < anio:
                mes_inicio = p.fecha_inicio.month
            elif p.fecha_inicio.year == anio:
                mes_inicio = p.fecha_inicio.month
    except Exception:
        pass
    if not mes_inicio or mes_inicio < 1:
        mes_inicio = 1
    if mes_inicio > mes:
        meses_col = [mes_inicio] if mes_inicio <= 12 else [mes]
    else:
        meses_col = list(range(mes_inicio, mes + 1))
    if not meses_col or len(meses_col) == 0:
        meses_col = [mes] if mes >= 1 else [1]
    meses_prev = [m for m in meses_col if m < mes]
    prev = MESES[meses_prev[-1] - 1] if meses_prev else (MESES[mes_inicio - 1] if meses_col else "")

    def get(comp, clas):
        for r in rows:
            if r["componente"] == comp and r["clasificador"] == clas:
                return r
        return None

    NUM = ("et", "e2023", "e2024", "e2025", "pim", "total_anio",
           "saldo_pim", "acum_total")
    tot = {kk: round(sum(resumen[c][kk] for c in resumen), 2) for kk in NUM}
    if not incluir:
        tot["e2023"] = tot["e2024"] = tot["e2025"] = 0.0
    amp = ampliacion_presupuestal()
    pim = round(tot["pim"] + amp, 2)
    saldo_pim = round(pim - tot["total_anio"], 2)
    et = tot["et"]
    ejec_anio = tot["total_anio"]
    ejec_mes = round(sum(r["mensual"][m - 1] for r in rows for m in meses_col), 2)
    acum_total = tot["acum_total"] if incluir else ejec_anio

    et_comp = {c: 0.0 for c in COMPONENTES_FE06}
    for r in rows:
        et_comp[r["componente"]] = round(et_comp.get(r["componente"], 0.0) + (r["et"] or 0), 2)

    def sum_key(key, clas):
        return round(sum(r[key] or 0 for r in rows if r["clasificador"] == clas), 2)

    m = re.match(r"\s*(\d+)", p.meta or "")
    meta_num = int(m.group(1)) if m else 0

    # ---------------- I. RESUMEN DE LA EJECUCION PRESUPUESTAL ----------------
    resumen_i = [{"concepto": "Presupuesto total", "monto": et, "meta": 0}]
    if incluir:
        for i in range(num_anios, 0, -1):
            yr = anio - i
            meta_val = getattr(p, f"meta_ejec{yr}", 0) or 0
            meta_int = int(meta_val) if meta_val else 0
            resumen_i.append({"concepto": f"Avance Acumulado gastos devengado {yr}",
                              "monto": tot.get(f"e{yr}", 0), "meta": meta_int})
    resumen_i.append({"concepto": f"Avance Acumulado gastos devengado {anio}",
                      "monto": ejec_anio, "meta": meta_num})
    resumen_i.append({"concepto": (f"Gasto acumulado desde {anio - num_anios} hasta {anio}"
                                   if incluir else f"Gasto acumulado hasta {anio}"),
                      "monto": acum_total, "meta": 0})
    resumen_i.append({"concepto": f"Saldo al {anio} (Presupuesto - Acumulado)",
                      "monto": round(et - acum_total, 2), "meta": 0})
    resumen_i.append({"concepto": f"Presupuesto Anual (PIN {anio}) (S/)",
                      "monto": pim, "meta": meta_num})
    resumen_i.append({"concepto": f"Gasto Devengado {MESES[0]} a {MESES[mes-1]} (S/)",
                      "monto": ejec_mes, "meta": 0})
    resumen_i.append({"concepto": f"SALDO {anio}", "monto": saldo_pim, "meta": 0})

    # ---------------- Sub-cuadro PIN / BASE DE CALCULO ----------------
    monto_prev = round(sum(r["mensual"][m - 1] for r in rows for m in meses_prev), 2)
    monto_mes = round(sum(r["mensual"][mes - 1] for r in rows), 2)
    total_pin = round(monto_prev + monto_mes, 2)
    pct = lambda x: round(x / pim * 100, 2) if pim else 0.0
    pin_rows = [
        {"concepto": f"PIN Aprobado para {anio}", "monto": pim,
         "pct": 100.0 if pim else 0.0,
         "base": f"Monto vigente para la meta {meta_num:03d}"},
        {"concepto": (f"Avance Acumulado anterior ({MESES[0]} - {prev})"
                      if meses_prev else "Avance Acumulado anterior"),
         "monto": monto_prev, "pct": pct(monto_prev),
         "base": (f"Gasto devengado {MESES[0]} - {prev} {anio}" if meses_prev else "")},
        {"concepto": f"Avance al mes de {MESES[mes-1]}", "monto": monto_mes,
         "pct": pct(monto_mes), "base": f"Gasto devengado {MESES[mes-1]} {anio}"},
        {"concepto": "Avance Acumulado Total", "monto": total_pin,
         "pct": pct(total_pin), "base": ""},
    ]

    # ---------------- III. DEVENGADO MENSUAL / IV. ACUMULADO ----------------
    # Construido desde la config real de Presupuesto: incluye los 5 componentes
    # con SUS propios clasificadores (p.ej. Elaboracion de Expediente = 2.6.8.1.3.1,
    # Liquidacion de Obra = LIQUIDACION), no solo Personal/Bienes/Servicios.
    _orden_det = {"PERSONAL": 0, "BIENES": 1, "SERVICIOS": 2,
                  "ELABORACION DE EXPEDIENTE TECNICO": 3, "COSTO DE LIQUIDACION": 4}
    grupos3 = []
    for comp in COMPONENTES_FE06:
        configs = sorted([p for p in _all_presupuestos() if p.componente == comp],
                         key=lambda c: _orden_det.get((c.detalle or "").upper(), 99))
        for cfg in configs:
            grupos3.append((comp, cfg.clasificador, cfg.detalle or cfg.clasificador))

    def filas_dev(grupos):
        out = []
        for comp, clas, det in grupos:
            r = get(comp, clas) or {}
            vals = []
            for m in meses_col:
                if r and "mensual" in r and len(r["mensual"]) >= m:
                    vals.append(round(r["mensual"][m - 1], 2))
                else:
                    vals.append(0.0)
            out.append({
                "clas": r.get("clasificador", clas),
                "detalle": det,
                "valores": vals,
                "acum": round(sum(vals), 2),
            })
        return out

    dev_mensual = [{"grupo": comp,
                    "filas": filas_dev([g for g in grupos3 if g[0] == comp])}
                   for comp in COMPONENTES_FE06]
    dev_mensual_total = []
    for i, m in enumerate(meses_col):
        dev_mensual_total.append(round(sum(f["valores"][i] if i < len(f["valores"]) else 0.0
                                            for g in dev_mensual for f in g["filas"]), 2))
    dev_acum_total = round(sum(dev_mensual_total), 2)

    # ---------------- V. RESUMEN GASTO DEVENGADO ----------------
    resumen_dev = []
    for clas, det in ((p.clasificador_personal or "2.6.2.3.99.3", "Personal"),
                      (p.clasificador_bienes or "2.6.2.3.99.4", "Bienes"),
                      (p.clasificador_servicios or "2.6.2.3.99.5", "Servicios"),
                      (p.clasificador_expediente or "2.6.8.1.3.1",
                       "Elaboración de Expediente Técnico"),
                      (p.clasificador_liquidacion or "LIQUIDACION",
                       "Liquidación de Obra")):
        pin = round(sum((get(c, clas) or {}).get("pim", 0) for c in COMPONENTES_FE06), 2)
        gas = round(sum((get(c, clas) or {}).get("total_anio", 0) for c in COMPONENTES_FE06), 2)
        resumen_dev.append({"clas": clas, "detalle": det, "pin": pin, "gas": gas,
                            "pct": round(gas / pin * 100, 2) if pin else 0.0})
    pin5 = round(sum(f["pin"] for f in resumen_dev), 2)
    gas5 = round(sum(f["gas"] for f in resumen_dev), 2)
    resumen_dev_total = {"pin": pin5, "gas": gas5,
                         "pct": round(gas5 / pin5 * 100, 2) if pin5 else 0.0}

    # ---------------- EJECUCION PRESUPUESTAL ----------------
    # Clasificadores REALES configurados en Datos del Proyecto (con fallback a
    # los codigos base), para que los cuadros 2.2-2.6 reflejen la configuracion.
    CLAS_ORDER = [
        (p.clasificador_expediente or "2.6.8.1.3.1", "Elaboración de Expediente Técnico."),
        (p.clasificador_personal or "2.6.2.3.99.3", "Costo de Construccion por Administracion directa - Personal"),
        (p.clasificador_bienes or "2.6.2.3.99.4", "Costo de Construccion por Administracion directa - Bienes"),
        (p.clasificador_servicios or "2.6.2.3.99.5", "Costo de Construccion por Administracion directa - Servicios"),
        (p.clasificador_liquidacion or "LIQUIDACION", "Liquidación de Obra"),
    ]
    # Clasificadores presentes en la ejecución que no estén mapeados (p.ej. por
    # un cambio de clasificador en Datos del Proyecto): se agregan al final para
    # que los cuadros 2.1-2.6 y los totales sigan cuadrando con el acumulado.
    _vistos_clas = {c for c, _ in CLAS_ORDER}
    for r in rows:
        c = r["clasificador"]
        if c and c not in _vistos_clas:
            _vistos_clas.add(c)
            CLAS_ORDER.append((c, r["detalle"] or c))

    ejec_anuales = []
    if incluir:
        sub_nums = ["2.1", "2.2", "2.3"]
        for i in range(num_anios):
            yr = anio - i - 1
            yr_txt = str(yr)
            meta_val = getattr(p, f"meta_ejec{yr}", 0) or 0
            meta_hist = f"{int(meta_val):03d}" if meta_val else "000"
            sub = sub_nums[i] if i < len(sub_nums) else f"2.{i + 1}"
            filas = [{"clas": clas, "detalle": det, "monto": sum_key(f"e{yr_txt}", clas)}
                     for clas, det in CLAS_ORDER]
            ejec_anuales.append({
                "num": sub, "anio": yr_txt, "meta": meta_hist,
                "titulo": (f"{sub}. RESUMEN DE EJECUCION PRESUPUESTAL AL MES DE "
                           f"DICIEMBRE DEL AÑO {yr_txt}"),
                "filas": filas,
                "total": round(sum(resumen[c][f"e{yr_txt}"] for c in resumen), 2),
            })

    gen = []
    if incluir:
        for i in range(num_anios):
            yr = anio - i - 1
            yr_txt = str(yr)
            for clas, det in CLAS_ORDER:
                monto = sum_key(f"e{yr_txt}", clas)
                gen.append({"clas": clas, "detalle": det, "monto": monto, "anio": yr_txt})
    for clas, det in CLAS_ORDER:
        monto = sum_key("total_anio", clas)
        gen.append({"clas": clas, "detalle": det, "monto": monto, "anio": str(anio)})

    resumen_general = []
    for clas, det in CLAS_ORDER:
        monto = round(sum((r["acum_total"] if incluir else r["total_anio"]) or 0
                          for r in rows if r["clasificador"] == clas), 2)
        resumen_general.append({"clas": clas, "detalle": det, "monto": monto})

    componentes_presupuesto = [
        ("Costo Directo", "Costo Directo"),
        ("Gastos Generales", "Gastos Generales"),
        ("Gastos de Supervisión", "Gastos de Supervisión"),
        ("Elaboración de Expediente Técnico", "Elaboración de Expediente"),
        ("Liquidación de Obra", "Gastos de Liquidación"),
    ]
    ejec_fin = [{"label": lab, "presupuesto": et_comp[comp],
                 "ejecutado": (resumen[comp]["acum_total"] if incluir
                               else resumen[comp]["total_anio"])}
                for comp, lab in componentes_presupuesto]
    ejec_fin.append({"label": "Presupuesto total segun expediente tecnico",
                     "presupuesto": et, "ejecutado": acum_total})

    narrativas = []
    for titulo, comp in (("3. COSTO DIRECTO", "Costo Directo"),
                         ("4. GASTOS GENERALES", "Gastos Generales"),
                         ("5. GASTOS DE SUPERVISION", "Gastos de Supervisión")):
        ejec_comp = (resumen[comp]["acum_total"] if incluir
                     else resumen[comp]["total_anio"])
        narrativas.append({
            "titulo": titulo,
            "texto": (f"El presupuesto total en este componente es de S/. "
                      f"{fmt(et_comp[comp])} soles, referido a lo presupuestado en el "
                      f"expediente tecnico aprobado, donde la ejecucion con cargo a desembolso "
                      f"y/o transferencia hasta el mes de {MESES[mes-1]} del {anio} es de: S/. "
                      f"{fmt(ejec_comp)} soles.")})
    def narrativa_componente(titulo, comp):
        ejec_comp = (resumen[comp]["acum_total"] if incluir
                     else resumen[comp]["total_anio"])
        return {"titulo": titulo,
                "texto": (f"El presupuesto total en este componente es de S/. "
                          f"{fmt(et_comp[comp])} soles, referido a lo presupuestado en el "
                          f"expediente tecnico aprobado, donde la ejecucion con cargo a "
                          f"desembolso y/o transferencia hasta el mes de {MESES[mes-1]} del "
                          f"{anio} es de: S/. {fmt(ejec_comp)} soles.")}

    narrativas.append(narrativa_componente(
        "6. ELABORACION Y EVALUACION DEL EXPEDIENTE TECNICO",
        "Elaboración de Expediente Técnico"))
    narrativas.append(narrativa_componente(
        "7. GASTOS DE LIQUIDACION", "Liquidación de Obra"))

    # ---------------- GRAFICOS PANEL ----------------
    graf_mensual = [{"label": mn[:3], "monto": round(sum(r["mensual"][mi] for r in rows), 2)}
                    for mi, mn in enumerate(MESES)]
    graf_circular = ejecucion_por_componente(anio)
    graf_componentes = [
        {"label": "Costo Directo", "presupuesto": et_comp["Costo Directo"],
         "ejecutado": (resumen["Costo Directo"]["acum_total"] if incluir
                       else resumen["Costo Directo"]["total_anio"])},
        {"label": "Gastos Generales", "presupuesto": et_comp["Gastos Generales"],
         "ejecutado": (resumen["Gastos Generales"]["acum_total"] if incluir
                       else resumen["Gastos Generales"]["total_anio"])},
        {"label": "Gastos de Supervisión", "presupuesto": et_comp["Gastos de Supervisión"],
         "ejecutado": (resumen["Gastos de Supervisión"]["acum_total"] if incluir
                       else resumen["Gastos de Supervisión"]["total_anio"])},
        {"label": "Expediente Técnico", "presupuesto": et_comp["Elaboración de Expediente Técnico"],
         "ejecutado": (resumen["Elaboración de Expediente Técnico"]["acum_total"] if incluir
                       else resumen["Elaboración de Expediente Técnico"]["total_anio"])},
        {"label": "Liquidación de Obra", "presupuesto": et_comp["Liquidación de Obra"],
         "ejecutado": (resumen["Liquidación de Obra"]["acum_total"] if incluir
                       else resumen["Liquidación de Obra"]["total_anio"])},
    ]

    return {
        "p": p,
        "mes": mes, "anio": anio,
        "mes_nombre": MESES[mes - 1],
        "periodo": f"{MESES[mes-1]} - {anio}",
        "meta_num": meta_num,
        "incluir_anios": incluir,
        "num_anios": num_anios,
        "ubicacion": (f"DISTRITO: {p.distrito or ''}; PROVINCIA: {p.provincia or ''}; "
                      f"DEPARTAMENTO: {p.departamento or ''}."),
        "presupuesto_et": et,
        "costo_directo": p.costo_directo or et_comp.get("Costo Directo", 0),
        "pim": pim,
        "saldo_pim": saldo_pim,
        "ejec_anio": ejec_anio,
        "acum_total": acum_total,
        "meses_col": meses_col,
        "resumen_i": resumen_i,
        "pin_rows": pin_rows,
        "monto_prev": monto_prev,
        "monto_mes": monto_mes,
        "dev_mensual": dev_mensual,
        "dev_mensual_total": dev_mensual_total,
        "dev_acum": dev_mensual,
        "dev_acum_total": dev_acum_total,
        "resumen_dev": resumen_dev,
        "resumen_dev_total": resumen_dev_total,
        "presupuesto_letras": monto_letras(et),
        "componentes_presupuesto": [{"label": lab, "monto": et_comp[comp]}
                                    for comp, lab in componentes_presupuesto]
                                    + [{"label": "Presupuesto total según Exp. Técnico", "monto": et}],
        "ejec_anuales": ejec_anuales,
        "gen": gen,
        "gen_total": acum_total,
        "resumen_general": resumen_general,
        "resumen_general_total": acum_total,
        "ejec_fin_texto": (f"La ejecucion presupuestal total hasta {MESES[mes-1]} del {anio} "
                           f"es de S/. {fmt(acum_total)} ({monto_letras(acum_total)})"),
        "ejec_fin": ejec_fin,
        "narrativas": narrativas,
        "actividades": actividades_mes(mes, anio),
        "graf_mensual": graf_mensual,
        "graf_circular": graf_circular,
        "graf_componentes": graf_componentes,
    }


def f05_datos(mes, anio):
    """Secciones del formato FE-05 agrupadas por (tipo, componente) con numerador por proveedor.

    Devuelve (secciones, total, clasif_cols): clasif_cols son los clasificadores presentes
    en el periodo ordenados personal -> bienes -> servicios -> otros, para mostrarlos en
    columnas propias (2.6.2.3.99.3, 2.6.2.3.99.4, 2.6.2.3.99.5, otros...).
    Se mantienen las claves n/o por compatibilidad con exportadores existentes."""
    gastos = gastos_mes(mes, anio, devengado=True)
    cls_proy = clasificadores_proyecto()
    p = get_proyecto()
    cod_personal = p.clasificador_personal or "2.6.2.3.99.3"
    cod_bienes = p.clasificador_bienes or "2.6.2.3.99.4"
    cod_servicios = p.clasificador_servicios or "2.6.2.3.99.5"

    def tipo_de(clas):
        return cls_proy.get(clas) or (clas or "")

    clasif_cols = []
    vistos = set()
    for g in gastos:
        c = (g.clasificador or "").strip()
        if c and c not in vistos:
            vistos.add(c)
            clasif_cols.append(c)
    prio = {cod_personal: 0, cod_bienes: 1, cod_servicios: 2}
    clasif_cols.sort(key=lambda c: (prio.get(c, 9), c))

    grupos = {}
    for g in gastos:
        grupos.setdefault((tipo_de(g.clasificador), g.componente or ""), []).append(g)

    orden = []
    for g in gastos:
        key = (tipo_de(g.clasificador), g.componente or "")
        if key not in orden:
            orden.append(key)

    secciones = []
    for key in orden:
        tipo, componente = key
        label = f"{componente} - {tipo}" if componente else tipo
        lista = grupos[key]
        totales = {"n": 0.0, "o": 0.0, "directos": 0.0, "generales": 0.0,
                   "supervision": 0.0, "expediente": 0.0, "liquidacion": 0.0,
                   "total": 0.0, "clasif": {c: 0.0 for c in clasif_cols}}
        filas = []
        prov_cont = 0
        prev = None
        for g in lista:
            if g.proveedor != prev:
                prov_cont += 1
                prev = g.proveedor
                header = True
            else:
                header = False
            es_bien = g.clasificador == cod_bienes
            es_serv = g.clasificador == cod_servicios
            for idx_d, d in enumerate(g.detalles):
                n = d.importe if es_bien else 0.0
                o = d.importe if es_serv else 0.0
                directos = d.importe if g.componente == "Costo Directo" else 0.0
                generales = d.importe if g.componente == "Gastos Generales" else 0.0
                supervision = d.importe if g.componente == "Gastos de Supervisión" else 0.0
                expediente = d.importe if g.componente == "Elaboración de Expediente Técnico" else 0.0
                liquidacion = d.importe if g.componente == "Liquidación de Obra" else 0.0
                por_clasif = {}
                for c in clasif_cols:
                    por_clasif[c] = d.importe if g.clasificador == c else 0.0
                filas.append({"g": g, "d": d, "n": n, "o": o,
                              "clasif": por_clasif,
                              "directos": directos,
                              "generales": generales, "supervision": supervision,
                              "expediente": expediente, "liquidacion": liquidacion,
                              "prov_num": prov_cont,
                              "prov_first": header and idx_d == 0})
                totales["n"] += n
                totales["o"] += o
                for c in clasif_cols:
                    totales["clasif"][c] += por_clasif[c]
                totales["directos"] += directos
                totales["generales"] += generales
                totales["supervision"] += supervision
                totales["expediente"] += expediente
                totales["liquidacion"] += liquidacion
                totales["total"] += d.importe
        secciones.append({"label": label, "componente": componente,
                          "filas": filas, "totales": totales})
    total_gral = {"n": 0.0, "o": 0.0, "directos": 0.0, "generales": 0.0, "supervision": 0.0,
                  "expediente": 0.0, "liquidacion": 0.0,
                  "total": 0.0, "clasif": {c: 0.0 for c in clasif_cols}}
    for s in secciones:
        for k in total_gral:
            if k == "clasif":
                for c in clasif_cols:
                    total_gral["clasif"][c] += s["totales"]["clasif"][c]
            else:
                total_gral[k] = round(total_gral[k] + s["totales"][k], 2)
    return secciones, total_gral, clasif_cols


def _clave_insumo(descripcion, und=None):
    """Clave normalizada (sin distinción de mayúsculas ni espacios extra) para agrupar insumos."""
    d = " ".join((descripcion or "").split()).upper()
    if und is None:
        return d
    u = " ".join((und or "").split()).upper()
    return (d, u)


def almacen_diario(mes, anio):
    """Movimiento diario de almacen por insumo con saldo corrido para FE-07."""
    movs = (AlmacenMovimiento.query
            .filter(AlmacenMovimiento.mes == mes, AlmacenMovimiento.anio == anio)
            .order_by(AlmacenMovimiento.fecha, AlmacenMovimiento.id).all())
    running = {}
    orden = []
    for m in movs:
        key = _clave_insumo(m.descripcion, m.und)
        if key not in running:
            running[key] = {
                "descripcion": " ".join((m.descripcion or "").split()),
                "und": " ".join((m.und or "").split()),
                "balance": 0.0,
                "rows": [],
            }
            orden.append(key)
        bal = running[key]["balance"]
        nuevo = bal + (m.cantidad or 0) if m.tipo == "E" else bal - (m.cantidad or 0)
        running[key]["rows"].append({"mov": m, "saldo_anterior": round(bal, 2),
                                     "saldo": round(nuevo, 2)})
        running[key]["balance"] = nuevo
    items = []
    total_ent = total_sal = 0.0
    for key in orden:
        info = running[key]
        rows = info["rows"]
        ent = sum(r["mov"].cantidad or 0 for r in rows if r["mov"].tipo == "E")
        sal = sum(r["mov"].cantidad or 0 for r in rows if r["mov"].tipo == "S")
        total_ent += ent
        total_sal += sal
        items.append({
            "descripcion": info["descripcion"], "und": info["und"], "movs": len(rows),
            "cant_in": round(ent, 2), "cant_out": round(sal, 2),
            "saldo": round(ent - sal, 2), "rows": rows,
        })
    items.sort(key=lambda x: (x["descripcion"] or "").upper())
    return {
        "insumos": len(items),
        "total_entradas": round(total_ent, 2),
        "total_salidas": round(total_sal, 2),
        "movimientos": len(movs),
        "items": items,
    }


def saldo_insumo(descripcion, excluir_id=None, hasta_fecha=None):
    """Saldo disponible (entradas - salidas) de un insumo, opcionalmente hasta una fecha."""
    clave = _clave_insumo(descripcion)
    q = AlmacenMovimiento.query
    if excluir_id:
        q = q.filter(AlmacenMovimiento.id != excluir_id)
    if hasta_fecha is not None:
        q = q.filter(AlmacenMovimiento.fecha <= hasta_fecha)
    saldo = 0.0
    for mv in q.all():
        if _clave_insumo(mv.descripcion) != clave:
            continue
        try:
            c = float(mv.cantidad or 0)
        except Exception:
            c = 0.0
        saldo += c if mv.tipo == "E" else -c
    # No redondear prematuramente para evitar errores en comparaciones al 100%
    return saldo


def ultima_salida_insumo(descripcion, excluir_id=None):
    """Fecha más reciente de salida (tipo 'S') registrada para un insumo."""
    clave = _clave_insumo(descripcion)
    if not clave:
        return None
    q = AlmacenMovimiento.query.filter(AlmacenMovimiento.tipo == "S")
    if excluir_id:
        q = q.filter(AlmacenMovimiento.id != excluir_id)
    fechas = [mv.fecha for mv in q.all()
              if mv.fecha and _clave_insumo(mv.descripcion) == clave]
    return max(fechas) if fechas else None


def oc_para_material(descripcion):
    """Busca todas las O/C que contienen un material.

    Retorna una lista de dicts con:
      oc_num, siaf, proveedor, oc_id
    Solo incluye O/C activas (mes/anio <= mes actual del proyecto).
    El saldo de almacén se calcula por separado.
    """
    desc_upper = (descripcion or "").strip().upper()
    if not desc_upper:
        return []
    dets = (GastoDetalle.query
            .filter(db.func.upper(GastoDetalle.detalle) == desc_upper)
            .all())
    results = []
    vistos = set()
    for d in dets:
        gasto = db.session.get(Gasto, d.gasto_id)
        if not gasto or gasto.tipo_doc != "O/C":
            continue
        oc_key = gasto.num_doc
        if oc_key in vistos:
            continue
        vistos.add(oc_key)
        results.append({
            "oc_num": str(gasto.num_doc),
            "oc_id": gasto.id,
            "siaf": gasto.siaf or "",
            "proveedor": gasto.proveedor or "",
        })
    return results


def almacen_valorizado(mes, anio):
    """Reporte FE-08 valorizado a partir del movimiento diario de almacen."""
    movs = (AlmacenMovimiento.query
            .filter(AlmacenMovimiento.mes == mes, AlmacenMovimiento.anio == anio)
            .order_by(AlmacenMovimiento.fecha, AlmacenMovimiento.id).all())
    items = {}
    orden = []
    for m in movs:
        key = _clave_insumo(m.descripcion, m.und)
        it = items.get(key)
        if it is None:
            it = {"descripcion": " ".join((m.descripcion or "").split()),
                  "und": " ".join((m.und or "").split()), "oc": "",
                  "cant_in": 0.0, "cant_out": 0.0, "valor_in": 0.0,
                  "valor_out": 0.0, "filas": []}
            items[key] = it
            orden.append(key)
        pu = m.precio_unitario or 0
        cant = m.cantidad or 0
        it["filas"].append({"fecha": m.fecha, "tipo": m.tipo, "cantidad": cant,
                            "pu": pu, "valor": round(cant * pu, 2),
                            "numero_doc": m.numero_doc or "",
                            "proveedor": m.proveedor or "",
                            "responsable": m.responsable or "",
                            "actividad": m.actividad or ""})
        if m.tipo == "E":
            it["cant_in"] += cant
            it["valor_in"] += cant * pu
            if not it["oc"] and m.numero_doc:
                it["oc"] = m.numero_doc
        else:
            it["cant_out"] += cant
            it["valor_out"] += cant * pu
    result = []
    for key in orden:
        it = items[key]
        cant_in = round(it["cant_in"], 2)
        cant_out = round(it["cant_out"], 2)
        saldo = round(cant_in - cant_out, 2)
        valor_in = round(it["valor_in"], 2)
        valor_out = round(it["valor_out"], 2)
        pu = round(valor_in / cant_in, 6) if cant_in else 0
        if saldo <= 0.0001:
            saldo = 0.0
            valor_saldo = 0.0
            valor_out = valor_in
        else:
            valor_saldo = round(max(0.0, valor_in - valor_out), 2)
        result.append({
            "descripcion": it["descripcion"], "und": it["und"], "oc": it["oc"],
            "cant_in": cant_in, "cant_out": cant_out, "saldo": saldo,
            "pu": pu, "valor_in": valor_in, "valor_out": valor_out,
            "valor_saldo": valor_saldo,
            "filas": it["filas"],
        })
    return result


def almacen_items(mes, anio):
    """Agrupa movimientos por descripcion/und con saldos para FE-08."""
    movs = (AlmacenMovimiento.query
            .filter(AlmacenMovimiento.mes == mes, AlmacenMovimiento.anio == anio)
            .order_by(AlmacenMovimiento.fecha, AlmacenMovimiento.id).all())
    items = {}
    for m in movs:
        key = _clave_insumo(m.descripcion, m.und)
        item = items.setdefault(key, {"descripcion": " ".join((m.descripcion or "").split()),
                                      "und": " ".join((m.und or "").split()),
                                      "entradas": [], "salidas": [], "pu": m.precio_unitario})
        if m.tipo == "E":
            item["entradas"].append(m)
        else:
            item["salidas"].append(m)
    result = []
    for key, item in items.items():
        q_in = sum(m.cantidad for m in item["entradas"])
        q_out = sum(m.cantidad for m in item["salidas"])
        # Valorizacion por movimiento (mismo criterio que almacen_valorizado /
        # FE-08) para no divergir cuando un insumo tiene precios distintos.
        valor_in = round(sum((m.cantidad or 0) * (m.precio_unitario or 0)
                             for m in item["entradas"]), 2)
        valor_out = round(sum((m.cantidad or 0) * (m.precio_unitario or 0)
                              for m in item["salidas"]), 2)
        cant_in = round(q_in, 2)
        cant_out = round(q_out, 2)
        saldo = round(cant_in - cant_out, 2)
        pu = round(valor_in / cant_in, 6) if cant_in else 0
        if saldo <= 0.0001:
            saldo = 0.0
            valor_saldo = 0.0
            valor_out = valor_in
        else:
            valor_saldo = round(max(0.0, valor_in - valor_out), 2)
        result.append({
            "descripcion": item["descripcion"],
            "und": item["und"],
            "entradas": item["entradas"],
            "salidas": item["salidas"],
            "cant_in": cant_in,
            "cant_out": cant_out,
            "saldo": saldo,
            "pu": pu,
            "valor_in": valor_in,
            "valor_out": valor_out,
            "valor_saldo": valor_saldo,
        })
    return result


def almacen_consolidado():
    """Consolidado de TODOS los movimientos de almacén del proyecto para el
    Cuadro N° 01 y los Anexos A/B del Informe Final: por insumo (descripción y
    unidad) con ingreso, salida y saldo valorizados, más el detalle de cada
    movimiento (fecha, tipo, documento, cantidad, P.U., importe y O/C)."""
    movs = (AlmacenMovimiento.query
            .order_by(AlmacenMovimiento.descripcion,
                      AlmacenMovimiento.fecha, AlmacenMovimiento.id).all())
    items = {}
    orden = []
    for m in movs:
        desc = (m.descripcion or "").strip()
        if not desc:
            continue
        key = (desc, m.und or "")
        it = items.get(key)
        if it is None:
            it = {"descripcion": desc, "und": m.und or "", "oc": "",
                  "cant_in": 0.0, "cant_out": 0.0, "valor_in": 0.0,
                  "valor_out": 0.0, "filas": []}
            items[key] = it
            orden.append(key)
        pu = m.precio_unitario or 0
        cant = m.cantidad or 0
        it["filas"].append({
            "fecha": m.fecha, "tipo": m.tipo, "cantidad": cant, "pu": pu,
            "valor": round(cant * pu, 2),
            "numero_doc": m.numero_doc or "", "pecosa": m.pecosa_guia or "",
            "siaf": m.numero_siaf or "", "proveedor": m.proveedor or "",
            "responsable": m.responsable or "", "actividad": m.actividad or "",
        })
        if m.tipo == "E":
            it["cant_in"] += cant
            it["valor_in"] += cant * pu
            if not it["oc"] and m.numero_doc:
                it["oc"] = m.numero_doc
        else:
            it["cant_out"] += cant
            it["valor_out"] += cant * pu
    result = []
    for key in orden:
        it = items[key]
        cant_in = round(it["cant_in"], 2)
        cant_out = round(it["cant_out"], 2)
        valor_in = round(it["valor_in"], 2)
        valor_out = round(it["valor_out"], 2)
        saldo = round(cant_in - cant_out, 2)
        pu = round(valor_in / cant_in, 6) if cant_in else 0
        if saldo <= 0.0001:
            saldo = 0.0
            valor_saldo = 0.0
            valor_out = valor_in
        else:
            valor_saldo = round(max(0.0, valor_in - valor_out), 2)
        result.append({
            "descripcion": it["descripcion"], "und": it["und"], "oc": it["oc"],
            "cant_in": cant_in, "cant_out": cant_out,
            "saldo": saldo,
            "pu": pu, "valor_in": valor_in, "valor_out": valor_out,
            "valor_saldo": valor_saldo,
            "filas": it["filas"],
        })
    return result


def caja_chica_filas(p=None):
    """Rendiciones de caja chica con el saldo corrido, para el Cuadro N° 10.

    El saldo de cada rendicion es el fondo asignado (Proyecto.fondo_caja_chica)
    menos el importe rendido acumulado hasta esa fila. Devuelve tambien los
    totales (importe rendido, comprobantes y saldo final del fondo).
    """
    if p is None:
        p = Proyecto.query.first()
    fondo = round(getattr(p, "fondo_caja_chica", 0) or 0, 2)
    rendiciones = (CajaChicaRendicion.query
                   .order_by(CajaChicaRendicion.orden,
                             CajaChicaRendicion.fecha,
                             CajaChicaRendicion.id).all())
    filas = []
    acumulado = 0.0
    total_comprobantes = 0
    for r in rendiciones:
        acumulado = round(acumulado + (r.importe or 0), 2)
        total_comprobantes += r.n_comprobantes or 0
        filas.append({
            "id": r.id,
            "fecha": r.fecha,
            "n_rendicion": r.n_rendicion or "",
            "concepto": r.concepto or "",
            "importe": round(r.importe or 0, 2),
            "n_comprobantes": r.n_comprobantes or 0,
            "saldo": round(fondo - acumulado, 2),
        })
    return {
        "fondo": fondo,
        "filas": filas,
        "total_importe": round(acumulado, 2),
        "total_comprobantes": total_comprobantes,
        "saldo_final": round(fondo - acumulado, 2),
    }


def materiales_sobrantes_acta():
    """Materiales sobrantes de obra: insumos con saldo positivo (entradas menos
    salidas) acumulado de todos los periodos, listos para un acta de entrega.
    El precio unitario se toma de la ultima entrada registrada."""
    movs = (AlmacenMovimiento.query
            .order_by(AlmacenMovimiento.descripcion,
                      AlmacenMovimiento.fecha, AlmacenMovimiento.id).all())
    agg = {}
    for m in movs:
        desc = (m.descripcion or "").strip()
        if not desc:
            continue
        key = (desc, m.und or "")
        rec = agg.setdefault(key, {"descripcion": desc, "und": m.und or "",
                                   "saldo": 0.0, "pu": 0.0})
        cant = m.cantidad or 0
        if m.tipo == "E":
            rec["saldo"] += cant
            if m.precio_unitario:
                rec["pu"] = m.precio_unitario
        else:
            rec["saldo"] -= cant
    items = []
    for key, rec in agg.items():
        saldo = round(rec["saldo"], 2)
        if saldo <= 0:
            continue
        pu = round(rec["pu"], 2)
        items.append({
            "descripcion": rec["descripcion"].upper(),
            "und": rec["und"].upper(),
            "cantidad": saldo,
            "pu": pu,
            "valor": round(saldo * pu, 2),
        })
    items.sort(key=lambda x: (x["descripcion"], x["und"]))
    total_cant = round(sum(i["cantidad"] for i in items), 2)
    total_valor = round(sum(i["valor"] for i in items), 2)
    return items, total_cant, total_valor


def pascua(anio):
    """Fecha del Domingo de Pascua segun el algoritmo de Meeus/Jones/Butcher."""
    a = anio % 19
    b, c = divmod(anio, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mes = (h + l - 7 * m + 114) // 31
    dia = ((h + l - 7 * m + 114) % 31) + 1
    return date(anio, mes, dia)


def feriados_anio(anio):
    """Feriados nacionales del Peru para el anio dado (tuplas (mes, dia))."""
    feriados = {(1, 1), (5, 1), (6, 29), (7, 28), (7, 29),
                (8, 30), (10, 8), (11, 1), (12, 8), (12, 25)}
    pasc = pascua(anio)
    ju_santo = pasc - timedelta(days=3)
    vi_santo = pasc - timedelta(days=2)
    feriados.add((ju_santo.month, ju_santo.day))
    feriados.add((vi_santo.month, vi_santo.day))
    if anio == 2026:
        feriados.add((12, 24))
        feriados.add((12, 31))
    return feriados


def calendario_mes(anio, mes):
    """Dias del mes con su dia de semana y marcado de domingo/feriado.

    Devuelve lista de dicts: {dia, letra, nombre, es_domingo, es_feriado}.
    """
    n_dias = calendar.monthrange(anio, mes)[1]
    feriados = feriados_anio(anio)
    out = []
    for dia in range(1, n_dias + 1):
        weekday = date(anio, mes, dia).weekday()
        out.append({
            "dia": dia,
            "letra": DIAS_LETRA[weekday],
            "nombre": DIAS_NOMBRE[weekday],
            "es_domingo": weekday == 6,
            "es_feriado": (mes, dia) in feriados,
        })
    return out


def resumen_tareo(trabajadores, calendario):
    """Asistencias por cargo por dia + total general, para el resumen del tareo."""
    cargos = []
    por_cargo = {}
    totales = [0] * len(calendario)
    for t in trabajadores:
        cargo = (t.cargo or "").strip().upper() or "SIN CARGO"
        if cargo not in por_cargo:
            por_cargo[cargo] = [0] * len(calendario)
            cargos.append(cargo)
        marcados = t.dias_lista
        for dia in marcados:
            if 1 <= dia <= len(calendario):
                por_cargo[cargo][dia - 1] += 1
                totales[dia - 1] += 1
    filas = [{"cargo": c, "por_dia": por_cargo[c]} for c in cargos]
    return filas, totales
