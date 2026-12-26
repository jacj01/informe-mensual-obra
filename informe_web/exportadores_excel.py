"""Módulo de exportación y formateo de libros de cálculo Excel (openpyxl).
Provee constructores de encabezados, estilos y utilitarios para los reportes oficiales:
- Manifiesto de Gasto
- FE-05 Ejecución Presupuestal Mensual
- FE-06 Presupuesto vs Ejecutado
- Resumen Financiero (Panel)
"""
import io
import math
import os
from openpyxl.drawing.image import Image as XlImage
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

try:
    from . import temas as _temas
except (ImportError, ValueError):
    import temas as _temas


def _badge_xlimage(texto, color_hex):
    """Insignia redondeada (PNG transparente) para la franja del encabezado.

    Excel no soporta border-radius en celdas; se genera una imagen pequeña
    con esquinas redondeadas y se inserta como adorno, sin alterar datos.
    """
    try:
        from PIL import Image as PILImage, ImageDraw, ImageFont
        ancho, alto = 164, 36
        im = PILImage.new("RGBA", (ancho, alto), (0, 0, 0, 0))
        dib = ImageDraw.Draw(im)
        dib.rounded_rectangle([1, 1, ancho - 2, alto - 2], radius=12,
                              fill="#" + color_hex)
        try:
            fuente = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 15)
        except Exception:
            fuente = ImageFont.load_default()
        caja = dib.textbbox((0, 0), texto, font=fuente)
        x = (ancho - (caja[2] - caja[0])) / 2 - caja[0]
        y = (alto - (caja[3] - caja[1])) / 2 - caja[1]
        dib.text((x, y), texto, font=fuente, fill="#FFFFFF")
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        buf.seek(0)
        img = XlImage(buf)
        img.width, img.height = 82, 18
        return img
    except Exception:
        return None


# ---- Ajuste automático con métricas reales de Calibri ----------------------
# openpyxl no puede pedirle a Excel que autoajuste; estas funciones miden el
# texto con la misma tipografía del libro y calculan charities/ancho y líneas.

_MEDIDAS_FUENTE = {}
_ANCHO_CERO = None


def _fuente_medicion(size_pt):
    size_pt = max(6.0, min(20.0, float(size_pt or 11)))
    clave = round(size_pt, 1)
    if clave not in _MEDIDAS_FUENTE:
        fuente = None
        try:
            from PIL import ImageFont
            px = max(8, int(round(size_pt * 96.0 / 72.0)))
            for ruta in ("C:/Windows/Fonts/calibri.ttf",
                         "C:/Windows/Fonts/arial.ttf"):
                if os.path.isfile(ruta):
                    try:
                        fuente = ImageFont.truetype(ruta, px)
                        break
                    except Exception:
                        pass
        except Exception:
            pass
        _MEDIDAS_FUENTE[clave] = fuente
    return _MEDIDAS_FUENTE[clave]


def _px_por_cero():
    """Ancho en píxeles del carácter '0' de Calibri 11 (unidad de Excel)."""
    global _ANCHO_CERO
    if _ANCHO_CERO is None:
        fuente = _fuente_medicion(11)
        try:
            _ANCHO_CERO = float(fuente.getlength("0")) if fuente else 7.0
        except Exception:
            _ANCHO_CERO = 7.0
    return _ANCHO_CERO or 7.0


def _texto_px(texto, size_pt):
    fuente = _fuente_medicion(size_pt)
    s = str(texto)
    if fuente is not None:
        try:
            return float(fuente.getlength(s))
        except Exception:
            pass
    return len(s) * float(size_pt or 11) * 0.62


def _valor_visible(celda):
    """Texto que muestra Excel, sin el literal de una fórmula."""
    v = celda.value
    if v is None:
        return ""
    if isinstance(v, str) and v.startswith("="):
        fmt = (celda.number_format or "").lower()
        if "%" in fmt:
            return "100.0%"
        if "0.000000" in fmt:
            return "1,234,567.123456"
        if "#,##0" in fmt:
            return "1,234,567.89"
        return "12345"
    if hasattr(v, "strftime"):
        try:
            return v.strftime("%d/%m/%Y")
        except Exception:
            return str(v)
    return str(v)


def _lineas_texto(texto, size_pt, ancho_px):
    """Líneas necesarias con ajuste por palabras, como hace Excel."""
    texto = str(texto)
    if not texto:
        return 1
    if _texto_px(texto, size_pt) <= ancho_px:
        return 1
    ancho = max(40.0, ancho_px)
    lineas, actual = 1, ""
    for palabra in texto.split():
        candidato = (actual + " " + palabra).strip()
        if actual and _texto_px(candidato, size_pt) > ancho:
            lineas += 1
            actual = palabra
        else:
            actual = candidato
    return lineas


def afinar_hoja(ws, desde_fila=1, ancho_objetivo=None, min_chars=6,
                max_chars=34):
    """Autoajusta columnas/filas y Refina el acabado sin tocar ningún dato.

    desde_fila: primera fila de la tabla de datos; las filas anteriores solo
    crecen si hace falta (para no aplastar el encabezado).
    ancho_objetivo: total de caracteres permitido (A4 horizontal ≈ 104).
    """
    max_col = ws.max_column
    max_fila = ws.max_row
    ancho_cero = _px_por_cero()

    # Mapa de celdas fusionadas: sólo la celda ancla contiene el valor.
    anclas, fusionadas = {}, {}
    for rng in ws.merged_cells.ranges:
        clave = (rng.min_row, rng.min_col)
        anclas[clave] = (rng.min_col, rng.max_col, rng.min_row, rng.max_row)
        for rr in range(rng.min_row, rng.max_row + 1):
            for cc in range(rng.min_col, rng.max_col + 1):
                fusionadas[(rr, cc)] = clave

    # 1) Ancho propuesto por cada columna, según su contenido real.
    propuestas = {c: float(min_chars) for c in range(1, max_col + 1)}
    numericas = set()
    piso_numerico = {}
    for fila in ws.iter_rows(min_row=1, max_row=max_fila):
        for celda in fila:
            v = celda.value
            if v in (None, ""):
                continue
            fmt = (celda.number_format or "").lower()
            size = celda.font.sz if celda.font and celda.font.sz else 11
            visible = _valor_visible(celda)
            es_numerica = ((isinstance(v, (int, float)) and not isinstance(v, bool))
                           or (isinstance(v, str) and v.startswith("="))
                           or any(t in fmt for t in ("#,##0", "0.0%", "0.00")))
            if es_numerica:
                numericas.add(celda.column)
                # Un número nunca debe mostrarse como "####": el piso se calcula
                # con el texto que Excel mostrará (incluye separadores y decimales).
                necesario = (_texto_px(visible, size) + 10) / ancho_cero
                piso_numerico[celda.column] = max(
                    piso_numerico.get(celda.column, 8.0),
                    min(necesario, 18.0))

            clave = fusionadas.get((celda.row, celda.column))
            if clave and clave != (celda.row, celda.column):
                continue
            rango = anclas.get(clave) if clave else None
            px = _texto_px(visible, size) + 10
            if rango and rango[1] > rango[0] and rango[2] == rango[3]:
                # Un título fusionado horizontalmente se reparte entre sus
                # columnas: ninguna columna se infla por un texto que no es suyo.
                px /= (rango[1] - rango[0] + 1)
                for cc in range(rango[0], rango[1] + 1):
                    propuestas[cc] = max(propuestas[cc],
                                         min(px / ancho_cero, float(max_chars)))
            else:
                propuestas[celda.column] = max(
                    propuestas[celda.column],
                    min(px / ancho_cero, float(max_chars)))

    pisos = {c: (max(piso_numerico.get(c, 8.0), 8.0) if c in numericas
                 else float(min_chars))
             for c in range(1, max_col + 1)}
    for c, propuesta in propuestas.items():
        w = max(pisos[c], min(propuesta, float(max_chars)))
        ws.column_dimensions[get_column_letter(c)].width = round(w, 1)

    # 2) Si el total excede el ancho de la hoja, compactar proporcionalmente
    #    respetando el mínimo de las columnas numéricas (evita "####").
    if ancho_objetivo:
        total = sum(ws.column_dimensions[get_column_letter(c)].width or 0
                    for c in range(1, max_col + 1))
        if total > float(ancho_objetivo):
            adjustable = {
                c: max(0.0, (ws.column_dimensions[get_column_letter(c)].width or 0)
                       - pisos[c])
                for c in range(1, max_col + 1)
            }
            espacio = sum(adjustable.values())
            if espacio > 0:
                factor = max(0.0, 1.0 - (total - float(ancho_objetivo)) / espacio)
                for c, margen in adjustable.items():
                    ancho = pisos[c] + margen * factor
                    ws.column_dimensions[get_column_letter(c)].width = round(ancho, 1)

    anchos = {
        c: float(ws.column_dimensions[get_column_letter(c)].width or min_chars)
        for c in range(1, max_col + 1)
    }

    # 3) Altura: líneas reales según el ancho final de la celda (o fusión).
    for r in range(1, max_fila + 1):
        dim = ws.row_dimensions[r]
        if dim.hidden:
            continue
        requerido = 0.0
        for celda in ws[r]:
            if celda.value in (None, ""):
                continue
            clave = fusionadas.get((r, celda.column))
            if clave and clave != (r, celda.column):
                continue
            rango = anclas.get(clave) if clave else None
            if rango and rango[2] != rango[3]:
                continue
            c1, c2 = (rango[0], rango[1]) if rango else (celda.column, celda.column)
            ancho_px = sum(anchos.get(c, min_chars)
                           for c in range(c1, c2 + 1)) * ancho_cero - 12
            size = celda.font.sz if celda.font and celda.font.sz else 11
            wrap = bool(celda.alignment and celda.alignment.wrap_text)
            lineas = (_lineas_texto(_valor_visible(celda), size, ancho_px)
                      if wrap else 1)
            alto = max(15.0, lineas * (size * 1.35 + 2.5))
            requerido = max(requerido, alto)
        if not requerido:
            continue
        actual = dim.height
        if r < desde_fila:
            if actual is None or actual < requerido:
                dim.height = round(requerido, 1)
        elif actual is None or actual < requerido or actual > requerido + 8:
            dim.height = round(max(15.0, requerido), 1)

    # 4) Acabado: sin cuadrícula, zoom cómodo, pie discreto y panel congelado.
    ws.sheet_view.showGridLines = False
    try:
        ws.sheet_view.zoomScale = 95
    except Exception:
        pass
    try:
        ws.oddFooter.left.size = 8
        ws.oddFooter.left.font = "Calibri"
        ws.oddFooter.right.size = 8
        ws.oddFooter.right.font = "Calibri"
    except Exception:
        pass
    if not ws.freeze_panes:
        ws.freeze_panes = "A%d" % (max(1, int(desde_fila)) + 1)
    return ws


def build_xl_header(ws, ncols, title, subtitle, data, logosrc,
                    info_pairs, responsables, extra_right=None,
                    title_font_size=16, logo_w=60, logo_h=60,
                    header_heights=None, info_cols=None, tema=""):
    """Encabezado Excel limpio en 2 secciones (fiel a las hojas de impresión oficial).

    header_heights: dict opcional {row_key: height} para sobreescribir alturas.
        Keys: 'entity'=row1, 'sub'=row2, 'title'=row3, 'subtitle'=row4,
              'project'=row6 info, 'pair'=rows7-8, 'resp'=rows responsables.
    """
    FN = "Calibri"
    PE = _temas.paleta_excel(tema or "")
    AZUL = PE["AZUL"]
    AZUL_OSC = PE["AZUL_OSC"]
    BG = PE["BG"]
    TEXTO2 = PE["TEXTO2"]
    BLANCO = "FFFFFF"
    BORDE = PE["BORDE"]

    thin_o = Side(style="thin", color=AZUL_OSC)
    border_all = Border(left=thin_o, right=thin_o, top=thin_o, bottom=thin_o)
    thin_g = Side(style="thin", color=BORDE)
    border_grid = Border(left=thin_g, right=thin_g, top=thin_g, bottom=thin_g)

    fill_azul = PatternFill("solid", fgColor=AZUL)
    fill_bg = PatternFill("solid", fgColor=BG)
    fill_resp = PatternFill("solid", fgColor=PE["TINTE"])

    font_entity = Font(name=FN, size=11, bold=True, color=AZUL_OSC)
    font_sub = Font(name=FN, size=9, color=TEXTO2)
    font_title = Font(name=FN, size=title_font_size, bold=True, color=AZUL)
    font_label = Font(name=FN, size=8, bold=True, color=AZUL_OSC)
    font_val = Font(name=FN, size=9)
    font_resp_lab = Font(name=FN, size=7, bold=True, color=BLANCO)
    font_resp_val = Font(name=FN, size=9)
    font_extra = Font(name=FN, size=9, bold=True, color=AZUL)

    align_c = Alignment(horizontal="center", vertical="center", wrap_text=True)
    align_l = Alignment(horizontal="left", vertical="center", wrap_text=True)
    align_nw = Alignment(horizontal="left", vertical="center", wrap_text=False)
    align_r = Alignment(horizontal="right", vertical="center", wrap_text=True)

    # ── Logo institucional ──
    if logosrc and os.path.isfile(logosrc):
        try:
            img = XlImage(logosrc)
            img.width = logo_w
            img.height = logo_h
            ws.add_image(img, "A1")
        except Exception:
            pass

    pcol = get_column_letter(ncols - 1)
    lcol = get_column_letter(ncols)

    # ── Franja de marca: filete bajo el título + insignia redondeada ──
    # La fila 5 era un espaciador oculto; ahora es una franja visible donde
    # vive el adorno (no contiene datos ni desplaza filas).
    ws.sheet_view.showGridLines = False
    filete = Border(bottom=Side(style="medium", color=AZUL))
    franja = Border(bottom=Side(style="thin", color="C9A227"))
    for cc in range(1, ncols + 1):
        celda = ws.cell(row=5, column=cc)
        celda.fill = fill_bg
        celda.border = franja
    ws.row_dimensions[5].height = 16

    badge = str(data.get("doc_code") or "").strip()
    if not badge:
        titulo_up = (title or "").upper()
        for codigo in ("FE-05", "FE-06", "MANIFIESTO", "PANEL", "RESUMEN",
                       "KARDEX", "INVENTARIO"):
            if codigo in titulo_up:
                badge = codigo
                break
    if badge:
        img = _badge_xlimage(badge, AZUL)
        if img is not None:
            try:
                ws.add_image(img, "%s5" % lcol)
            except Exception:
                pass

    # ── SECCIÓN 1: Encabezado limpio sin bordes alrededor del logo ──
    ws.merge_cells(f"B1:{pcol}1")
    c = ws["B1"]
    c.value = data.get("entidad", "")
    c.font = font_entity
    c.alignment = Alignment(horizontal="center", vertical="bottom", wrap_text=True)

    ws.merge_cells(f"B2:{pcol}2")
    c = ws["B2"]
    c.value = data.get("unidad", "")
    c.font = font_sub
    c.alignment = align_c

    ws.merge_cells(f"B3:{pcol}3")
    c = ws["B3"]
    c.value = title.upper()
    c.font = font_title
    c.alignment = Alignment(horizontal="center", vertical="top")

    ws.merge_cells(f"B4:{pcol}4")
    c = ws["B4"]
    c.value = subtitle.upper()
    c.font = font_sub
    c.alignment = align_c
    for cc in range(1, ncols + 1):
        try:
            ws.cell(row=4, column=cc).border = filete
        except Exception:
            pass

    # Período / extra a la derecha — sin borde en encabezado
    if extra_right:
        for rn, (val, fnt) in extra_right.items():
            c = ws.cell(row=rn, column=ncols)
            c.value = val
            c.font = fnt or font_extra
            c.alignment = align_r
    elif data.get("periodo"):
        ws.merge_cells(f"{lcol}2:{lcol}3")
        c = ws[f"{lcol}2"]
        c.value = data["periodo"]
        c.font = Font(name=FN, size=9, bold=True, color=AZUL)
        c.alignment = align_r

    # Alturas de encabezado (configurables)
    hh = header_heights or {}
    ws.row_dimensions[1].height = hh.get('entity', 28)
    ws.row_dimensions[2].height = hh.get('sub', 18)
    ws.row_dimensions[3].height = hh.get('title', 32)
    ws.row_dimensions[4].height = hh.get('subtitle', 18)

    # ── SECCIÓN 2: Info-grid con cards bordeadas ──
    info_start = 6

    for i, row_items in enumerate(info_pairs):
        r = info_start + i
        n = len(row_items)
        if info_cols == "left":
            # Labels A:C, values D+ (no wrap) — FE-05
            if n == 1:
                lbl, val = row_items[0]
                ws.merge_cells(f"A{r}:C{r}")
                c_l = ws.cell(row=r, column=1, value=lbl)
                c_l.font = font_label
                c_l.alignment = align_nw
                c_l.fill = fill_bg
                c_l.border = border_grid
                for cc in [2, 3]:
                    ws.cell(row=r, column=cc).fill = fill_bg
                    ws.cell(row=r, column=cc).border = border_grid
                ws.merge_cells(f"D{r}:{lcol}{r}")
                c_v = ws.cell(row=r, column=4, value=val)
                c_v.font = font_val
                c_v.alignment = align_nw
                c_v.border = border_grid
                for cc in range(5, ncols + 1):
                    ws.cell(row=r, column=cc).border = border_grid
            else:
                # Dos mitades: A:C label, D:mid val | mid+1:mid+3 label, mid+4:lastcol val
                mid = (ncols + 1) // 2
                for idx, (lbl, val) in enumerate(row_items):
                    if idx == 0:
                        lbl_s, lbl_e = 1, 3
                        val_s, val_e = 4, mid
                    else:
                        lbl_s, lbl_e = mid + 1, mid + 3
                        val_s, val_e = mid + 4, ncols
                    cl1, cl2 = get_column_letter(lbl_s), get_column_letter(lbl_e)
                    cv1, cv2 = get_column_letter(val_s), get_column_letter(val_e)
                    ws.merge_cells(f"{cl1}{r}:{cl2}{r}")
                    c_l = ws.cell(row=r, column=lbl_s, value=lbl)
                    c_l.font = font_label
                    c_l.alignment = align_nw
                    c_l.fill = fill_bg
                    c_l.border = border_grid
                    for cc in range(lbl_s + 1, lbl_e + 1):
                        ws.cell(row=r, column=cc).fill = fill_bg
                        ws.cell(row=r, column=cc).border = border_grid
                    ws.merge_cells(f"{cv1}{r}:{cv2}{r}")
                    c_v = ws.cell(row=r, column=val_s, value=val)
                    c_v.font = font_val
                    c_v.alignment = align_nw
                    c_v.border = border_grid
                    for cc in range(val_s + 1, val_e + 1):
                        ws.cell(row=r, column=cc).border = border_grid
            ws.row_dimensions[r].height = hh.get('pair', 17)
        elif n == 1:
            # Ancho completo: label A:B, valor C:lastcol
            lbl, val = row_items[0]
            ws.merge_cells(f"A{r}:B{r}")
            c_l = ws.cell(row=r, column=1, value=lbl)
            c_l.font = font_label
            c_l.alignment = align_l
            c_l.fill = fill_bg
            c_l.border = border_grid
            ws.cell(row=r, column=2).fill = fill_bg
            ws.cell(row=r, column=2).border = border_grid
            ws.merge_cells(f"C{r}:{lcol}{r}")
            c_v = ws.cell(row=r, column=3, value=val)
            c_v.font = font_val
            c_v.alignment = align_l
            c_v.border = border_grid
            for cc in range(4, ncols + 1):
                ws.cell(row=r, column=cc).border = border_grid
            v_len = len(str(val or ""))
            nlines = max(1, math.ceil(v_len / 50))
            ws.row_dimensions[r].height = hh.get('project', max(17, nlines * 14))
        else:
            # Dos mitades: par de cards lado a lado
            mid = (ncols + 1) // 2
            for idx, (lbl, val) in enumerate(row_items):
                if idx == 0:
                    col_lbl_s, col_lbl_e = 1, 2
                    col_val_s, col_val_e = 3, mid
                else:
                    col_lbl_s, col_lbl_e = mid + 1, mid + 2
                    col_val_s, col_val_e = mid + 3, ncols
                cl1 = get_column_letter(col_lbl_s)
                cl2 = get_column_letter(col_lbl_e)
                cv1 = get_column_letter(col_val_s)
                cv2 = get_column_letter(col_val_e)
                ws.merge_cells(f"{cl1}{r}:{cl2}{r}")
                c_l = ws.cell(row=r, column=col_lbl_s, value=lbl)
                c_l.font = font_label
                c_l.alignment = align_l
                c_l.fill = fill_bg
                c_l.border = border_grid
                ws.cell(row=r, column=col_lbl_e).fill = fill_bg
                ws.cell(row=r, column=col_lbl_e).border = border_grid
                ws.merge_cells(f"{cv1}{r}:{cv2}{r}")
                c_v = ws.cell(row=r, column=col_val_s, value=val)
                c_v.font = font_val
                c_v.alignment = align_l
                c_v.border = border_grid
                for cc in range(col_val_s + 1, col_val_e + 1):
                    ws.cell(row=r, column=cc).border = border_grid
            ws.row_dimensions[r].height = hh.get('pair', 17)

    # ── Responsables ──
    resp_start = info_start + len(info_pairs)
    resp_col_end = min(5, ncols)
    resp_merge_end = get_column_letter(resp_col_end)
    for i, (lab, val) in enumerate(responsables):
        r = resp_start + i
        if info_cols == "left":
            # Labels A:C, values D:lastcol (sin salto) — FE-05
            ws.merge_cells(f"A{r}:C{r}")
            c_l = ws.cell(row=r, column=1, value=lab)
            c_l.font = font_resp_lab
            c_l.alignment = align_nw
            c_l.fill = fill_azul
            c_l.border = border_all
            for cc in [2, 3]:
                ws.cell(row=r, column=cc).fill = fill_azul
                ws.cell(row=r, column=cc).border = border_all
            ws.merge_cells(f"D{r}:{lcol}{r}")
            c_v = ws.cell(row=r, column=4, value=val)
            c_v.font = font_resp_val
            c_v.alignment = align_nw
            c_v.fill = fill_resp
            c_v.border = border_all
            for cc in range(5, ncols + 1):
                ws.cell(row=r, column=cc).fill = fill_resp
                ws.cell(row=r, column=cc).border = border_all
        else:
            ws.merge_cells(f"A{r}:B{r}")
            c_l = ws.cell(row=r, column=1, value=lab)
            c_l.font = font_resp_lab
            c_l.alignment = align_l
            c_l.fill = fill_azul
            c_l.border = border_all
            ws.cell(row=r, column=2).fill = fill_azul
            ws.cell(row=r, column=2).border = border_all
            ws.merge_cells(f"C{r}:{resp_merge_end}{r}")
            c_v = ws.cell(row=r, column=3, value=val)
            c_v.font = font_resp_val
            c_v.alignment = align_l
            c_v.fill = fill_resp
            c_v.border = border_all
        for cc in range(4, resp_col_end + 1):
            ws.cell(row=r, column=cc).fill = fill_resp
            ws.cell(row=r, column=cc).border = border_all
        for cc in range(resp_col_end + 1, ncols + 1):
            ws.cell(row=r, column=cc).border = border_grid
        ws.row_dimensions[r].height = hh.get('resp', 19)

    # ── Pie elegante con paginación nativa de Excel ──
    try:
        periodo = str(data.get("periodo") or "").strip()
        ws.oddFooter.left.text = ("%s · %s" % (badge, periodo)).strip(" ·")
        ws.oddFooter.right.text = "Página &P de &N"
    except Exception:
        pass

    return resp_start + len(responsables) + 1
