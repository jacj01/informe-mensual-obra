"""Paletas de color del aplicativo.

Cada tema redefine las variables CSS de marca (--azul, --azul-osc,
--azul-claro/--super-azul, --oro y --bg) para que se apliquen a toda la
interfaz y a las hojas de impresion, que comparten esas variables.  La misma
paleta alimenta los colores de las hojas exportadas a Excel (ver paleta_excel).

La clave "" es la paleta principal: "Azul marino libro mayor".  Las otras 12
paletas son las de la guia "Colores.jpeg".  Sus ``swatches`` conservan los
colores originales para el selector, pero los tokens de interfaz se derivan
con ``_suavizar``: saturacion maxima del 44 % en la marca, fondos al 82 %
hacia blanco, acento al 38 % y tinta con matiz recognoscible.  Ademas de la
vista clara ("Sereno") se
genera una variante oscura ("Centro de control") bajo
``:root[data-modo="oscuro"]`` para el conmutador de diseño.
"""

import colorsys

# ---------------------------------------------------------------------------
# Utilidades de color (sin dependencias externas)
# ---------------------------------------------------------------------------


def _to_rgb(h):
    """'#0B1F3B' -> (0.043, 0.122, 0.231)."""
    h = (h or "").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))


def _hex(rgb):
    """(0.043, 0.122, 0.231) -> '#0B1F3B'."""
    return "#%02X%02X%02X" % tuple(round(c * 255) for c in rgb)


def _blend(base, otro, peso):
    """Mezcla dos colores hex; 'peso' (0..1) es el peso del segundo color."""
    a, b = _to_rgb(base), _to_rgb(otro)
    return _hex(tuple(a[i] * (1 - peso) + b[i] * peso for i in range(3)))


def _rgb(hexcolor):
    """'#3B82F6' -> '59, 130, 246' (para usar dentro de rgba(var(--x), a))."""
    return "%d, %d, %d" % tuple(round(c * 255) for c in _to_rgb(hexcolor))


def _hls(hexcolor):
    return colorsys.rgb_to_hls(*_to_rgb(hexcolor))


def _desde_hls(h, l, s):
    return _hex(colorsys.hls_to_rgb(max(0, min(h, 1)), max(0, min(l, 1)),
                                    max(0, min(s, 1))))


def _luminancia(hexcolor):
    def canal(c):
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = _to_rgb(hexcolor)
    return 0.2126 * canal(r) + 0.7152 * canal(g) + 0.0722 * canal(b)


def _contraste(a, b):
    x, y = _luminancia(a), _luminancia(b)
    return (max(x, y) + 0.05) / (min(x, y) + 0.05)


def _suavizar(hexcolor, rol):
    """Devuelve un tono de interfaz derivado de una muestra original.

    ``ink`` es oscuro pero conserva el matiz de la paleta; ``primary`` mantiene
    un tinte francamente visible y contraste suficiente contra blanco;
    ``accent`` es claro pero reconocible; ``bg`` es un tinte suave, no blanco.
    """
    h, l, s = _hls(hexcolor)
    if rol == "ink":
        base = _desde_hls(h, min(l, 0.28), min(s, 0.26))
        return _blend(base, "#0F172A", 0.38)
    if rol == "primary":
        l = min(max(l, 0.36), 0.46)
        s = min(s, 0.44)
        color = _desde_hls(h, l, s)
        # Los verdes/amarillos tienen mayor luminancia: se oscurecen un poco
        # mas hasta garantizar 4.6:1 con texto blanco.
        while _contraste("#FFFFFF", color) < 4.6 and l > 0.24:
            l -= 0.02
            color = _desde_hls(h, l, s)
        return color
    if rol == "accent":
        return _desde_hls(h, min(max(l, 0.58), 0.70), min(s, 0.38))
    return _blend(hexcolor, "#FFFFFF", 0.82)


def _tema(nombre, swatches, suavizar=True):
    """Construye una entrada de TEMAS a partir de sus 5 muestras originales."""
    if suavizar:
        osc = _suavizar(swatches[0], "ink")
        azul = _suavizar(swatches[1], "primary")
        acento = _suavizar(swatches[2], "accent")
        bg = _suavizar(swatches[4], "bg")
    else:
        osc, azul, acento, bg = swatches[0], swatches[1], swatches[2], swatches[4]
    return {
        "nombre": nombre,
        "swatches": swatches,
        "azul_osc": osc,
        "azul": azul,
        "azul_claro": acento,
        "oro": acento,
        "bg": bg,
    }


# Orden de aparicion en el selector: primero la paleta principal.
TEMAS = {
    "": _tema("Azul marino libro mayor",
              ["#0B1F3B", "#123A63", "#2F5D8C", "#C9D6E5", "#F2F5F8"]),
    "ruby_charm": _tema("Ruby Charm",
                        ["#6D020C", "#CE0203", "#FD4746", "#FD869A", "#FECDD5"]),
    "ocean_vibe": _tema("Ocean Vibe",
                        ["#012F6D", "#0166DA", "#01BAF0", "#6ED9FD", "#A7E3FD"]),
    "sunset_glow": _tema("Sunset Glow",
                         ["#EA4901", "#FD8902", "#FDB801", "#FFD140", "#FEEAAF"]),
    "nature_fresh": _tema("Nature Fresh",
                          ["#016100", "#14AE01", "#A4DD03", "#C8F868", "#DEFDAF"]),
    "royal_purple": _tema("Royal Purple",
                          ["#4C0178", "#7B0AD6", "#B983FB", "#D2ABFA", "#E7C9FD"]),
    "teal_breeze": _tema("Teal Breeze",
                         ["#015464", "#01A3B0", "#03E5D9", "#65F5E3", "#BDFCF2"]),
    "earth_tone": _tema("Earth Tone",
                        ["#5C2A07", "#B25E16", "#DE9149", "#F0C08A", "#FBE3BD"]),
    "pink_dream": _tema("Pink Dream",
                        ["#DB036B", "#FE5097", "#FC8BB7", "#FDB9D3", "#FCDBE5"]),
    "modern_gray": _tema("Modern Gray",
                         ["#3B454F", "#7F848A", "#A6A9AE", "#D0D0D0", "#ECECEA"]),
    "mint_delight": _tema("Mint Delight",
                          ["#01615F", "#03D490", "#60F2B8", "#ACFEDA", "#D6FCED"]),
    "twilight_sky": _tema("Twilight Sky",
                          ["#1A1D8E", "#4D4FFB", "#8D89FC", "#B8B6FC", "#D0D1FF"]),
    "olive_spirit": _tema("Olive Spirit",
                          ["#415702", "#899F02", "#BBD302", "#D6EE66", "#E8F999"]),
}


def variables(clave):
    """Tokens de la vista clara (``Sereno``) del tema indicado."""
    t = TEMAS.get(clave) or TEMAS[""]
    return {
        "--azul-osc": t["azul_osc"],
        "--azul": t["azul"],
        "--azul-claro": t["azul_claro"],
        "--super-azul": t["azul_claro"],
        "--oro": t["oro"],
        "--bg": t["bg"],
        "--azul-rgb": _rgb(t["azul"]),
        "--oro-rgb": _rgb(t["oro"]),
        "--card": "#FFFFFF",
        "--borde": "#E5EAF0",
        "--borde-suave": "#F0F3F7",
        "--texto": "#243244",
        "--texto2": "#5F6B7B",
        "--sombra": "0 1px 2px rgba(24,39,60,.05), 0 8px 24px rgba(24,39,60,.04)",
        "--modo-bg": "#F6F8FB",
        "--modo-card": "#FFFFFF",
        "--modo-linea": "#E5EAF0",
        "--modo-tint": "rgba(%s, .10)" % _rgb(t["azul"]),
        "--tema-linea": t["azul"],
        "--tema-tinte": "rgba(%s, .13)" % _rgb(t["azul"]),
        "--tema-borde": _blend(t["azul"], "#FFFFFF", 0.62),
        "--tema-canvas": _blend(t["azul_claro"], "#FFFFFF", 0.88),
        "--logo-fondo": "#FFFFFF",
    }


def variables_oscuras(clave):
    """Tokens de la vista oscura (``Centro de control``) del mismo tema."""
    t = TEMAS.get(clave) or TEMAS[""]
    claro = t["azul_claro"]
    return {
        # El foco usa el acento claro para seguir siendo visible sobre fondo oscuro.
        "--azul-osc": claro,
        "--azul": t["azul"],
        "--azul-claro": claro,
        "--super-azul": claro,
        "--oro": claro,
        "--bg": "#0A101B",
        "--azul-rgb": _rgb(t["azul"]),
        "--oro-rgb": _rgb(claro),
        "--card": "#111A29",
        "--borde": "#263247",
        "--borde-suave": "#1C2738",
        "--texto": "#E4ECF6",
        "--texto2": "#98A8BC",
        "--sombra": "0 18px 38px rgba(0,0,0,.28)",
        "--modo-bg": "#0A101B",
        "--modo-card": "#111A29",
        "--modo-linea": "#263247",
        "--modo-tint": "rgba(%s, .20)" % _rgb(claro),
        "--tema-linea": claro,
        "--tema-tinte": "rgba(%s, .22)" % _rgb(claro),
        "--tema-borde": _blend(claro, "#0A101B", 0.58),
        "--tema-canvas": "#0A101B",
        "--logo-fondo": "#F8FAFC",
    }


def css(clave):
    """Bloque <style> con ambas vistas del tema, para inyectar en el <head>."""
    claro = "".join("%s:%s;" % (k, v) for k, v in variables(clave).items())
    oscuro = "".join("%s:%s;" % (k, v) for k, v in variables_oscuras(clave).items())
    return ('<style id="tema-app">:root{%s}:root[data-modo="oscuro"]{%s}</style>'
            % (claro, oscuro))


def ui():
    """Lista de temas para dibujar el selector: clave, nombre y muestras."""
    return [{"clave": k, "nombre": t["nombre"], "swatches": t["swatches"]}
            for k, t in TEMAS.items()]


def datos_js():
    """Mapa para aplicar el tema en vivo desde JavaScript sin recargar."""
    salida = {}
    for k, t in TEMAS.items():
        v = variables(k)
        salida[k] = {
            "nombre": t["nombre"],
            "swatches": t["swatches"],
            "azul": v["--azul"],
            "azul_osc": v["--azul-osc"],
            "azul_claro": v["--azul-claro"],
            "oro": v["--oro"],
            "bg": v["--bg"],
            "azul_rgb": v["--azul-rgb"],
            "oro_rgb": v["--oro-rgb"],
            "grafico": grafico(k),
            "tokens_claros": v,
            "tokens_oscuros": variables_oscuras(k),
        }
    return salida


# ---- Colores para las hojas exportadas a Excel (openpyxl) ----------------


def paleta_excel(clave):
    """Colores del tema listos para openpyxl (hex sin '#', en mayusculas).

    Deriva los tonos suaves (tintes y bordes) de la propia paleta para que la
    hoja de calculo combine con el color elegido en la aplicacion.  Cualquier
    clave no reconocida usa la paleta principal.
    """
    t = TEMAS.get(clave) or TEMAS[""]
    azul = t["azul"].lstrip("#").upper()
    osc = t["azul_osc"].lstrip("#").upper()
    claro = t["azul_claro"].lstrip("#").upper()
    bg = t["bg"].lstrip("#").upper()
    return {
        "AZUL": azul,
        "AZUL_OSC": osc,
        "AZUL_CLARO": claro,
        "BG": bg,
        "BLANCO": "FFFFFF",
        "BORDE": _blend(osc, "#FFFFFF", 0.80)[1:].upper(),
        "TEXTO2": _blend(osc, "#FFFFFF", 0.45)[1:].upper(),
        "BORDE2": _blend(osc, "#FFFFFF", 0.86)[1:].upper(),
        "TINTE": _blend(azul, "#FFFFFF", 0.88)[1:].upper(),
        "TINTE_FUERTE": _blend(azul, "#FFFFFF", 0.78)[1:].upper(),
    }


def grafico(clave):
    """Paleta categorica derivada del tema, para las graficas.

    Siempre devuelve 8 colores distintos.  ``azul_claro`` y ``oro`` son el
    mismo tono en todas las paletas, por eso se generan tonos intermedios para
    que ninguna tajada del grafico quede del mismo color que su vecina.
    """
    t = TEMAS.get(clave) or TEMAS[""]
    azul, claro, oro, osc = t["azul"], t["azul_claro"], t["oro"], t["azul_osc"]
    mismo = claro.upper() == oro.upper()
    c2 = _blend(azul, oro, 0.55) if mismo else oro
    c6 = _blend(oro, "#FFFFFF", 0.30) if mismo else _blend(oro, "#FFFFFF", 0.45)
    c8 = _blend(osc, oro, 0.45) if mismo else _blend(oro, "#000000", 0.30)
    return [
        azul,
        c2,
        claro,
        osc,
        _blend(azul, "#FFFFFF", 0.45),
        c6,
        _blend(claro, "#000000", 0.30),
        c8,
    ]
