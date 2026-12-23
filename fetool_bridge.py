"""
Puente hacia fe-tool: reutiliza su lógica MASIVA (la de "Generar XML vía Excel")
sin reimplementar nada. Toma los datos de facture (Content3), los mete en un
DataFrame con las MISMAS columnas de `datos_rg`, y de ahí en adelante todo es
fe-tool:

    df (datos_rg)  →  lib_excel.parsear  →  consultar_radicado_remesa
                   →  core.xml_generator.generar_xml  →  lib_rndc86.enviar_factura_rndc

Espejo de webapp/app.py::modulo_generar_excel + modulo_cargar_rndc.
"""
import re

import pandas as pd

import settings as config  # agrega fe-tool al sys.path al importarse

# --- Imports de fe-tool (disponibles gracias a config.FE_TOOL_PATH) ---
from webapp import lib_excel, lib_rndc86                       # noqa: E402
from webapp.lib_extraer import (                               # noqa: E402
    COLUMNAS_EXPORT, _perfil_por_consecutivo, _nit_con_dv,
)
from core.xml_generator import generar_xml                     # noqa: E402
from services.rndc_service import consultar_radicado_remesa    # noqa: E402

import facture_client                                          # noqa: E402

PERFILES = config.cargar_perfiles()


# ─────────────────────────────────────────────────────────────────────────────
# 1) Content3 → filas datos_rg (una fila por remesa)
# ─────────────────────────────────────────────────────────────────────────────
def construir_datos_rg(facturas):
    """`facturas` = lista de dicts {item, content3} (item del listado + su Content3).
    Devuelve un DataFrame con exactamente las columnas de datos_rg."""
    filas = []
    for f in facturas:
        item = f["item"]
        c3 = f["content3"]
        numero = str(item.get("number", "")).strip()
        fecha = str(item.get("issueDate", ""))[:10]      # YYYY-MM-DD
        cufe = c3.get("UUID", "")
        nit_base, nombre_cli = facture_client.datos_cliente(c3)
        nit = _nit_con_dv(nit_base)                       # NIT + dígito (igual que el PDF)
        val_total = item.get("amount", 0) or 0

        lineas = c3.get("InvoiceLines", []) or []
        n_rem = len(lineas)
        for ln in lineas:
            consec_raw = facture_client.consecutivo_de_linea(ln)   # propiedad "02"
            perfil_det, consec = _perfil_por_consecutivo(consec_raw)
            desc = (ln.get("Item", {}) or {}).get("Description", "") or "Servicio de transporte"
            try:
                valor_unit = float(ln.get("PriceAmount") or 0)
            except Exception:
                valor_unit = 0.0
            filas.append({
                "numero_factura": numero,
                "fecha_generacion": fecha,
                "cufe": cufe,
                "nit": nit,
                "nombre_cliente": nombre_cli,
                "descripcion": desc,
                "consecutivo_remesa": consec,
                "radicado": "",                # se consulta luego
                "valor_unitario": valor_unit,
                "valor_total_factura": val_total,
                "cantidad_remesas_rg": n_rem,
                "perfil": perfil_det,          # tsp / elogia / "" (por el "02")
            })
    return pd.DataFrame(filas, columns=COLUMNAS_EXPORT)


# ─────────────────────────────────────────────────────────────────────────────
# 2) DataFrame → facturas (lógica de fe-tool: agrupar, expandir, split perfil)
# ─────────────────────────────────────────────────────────────────────────────
def parsear(df):
    """Reutiliza lib_excel.auto_mapear + parsear (sin filtro)."""
    mapping = lib_excel.auto_mapear(df)
    facturas = lib_excel.parsear(df, mapping, "Todas (sin filtro)", {})
    return facturas


# Clientes cuyo NIT define el perfil cuando el consecutivo NO lo resuelve.
# Drummond (800021308) y Drummond Energy (900786712) facturan por TSP. Se compara
# por el NIT base (sin dígito de verificación), con startswith para tolerar el DV.
PERFIL_POR_NIT = {
    "800021308": "tsp",   # DRUMMOND LTD.
    "900786712": "tsp",   # DRUMMOND ENERGY
}


def _perfil_fallback(d):
    """Perfil cuando el consecutivo no lo definió (p.ej. consecutivos TSP fuera del
    prefijo conocido como 119…/121…, que son del mismo contador que 120…):
      1) por NIT del cliente (mapa PERFIL_POR_NIT),
      2) por defecto TSP — casi toda la facturación es de Drummond/TSP y Elogia
         SIEMPRE se reconoce antes por su consecutivo (101/0101).
    Así la factura nunca queda 'sin resolver': siempre se genera y se envía."""
    base = re.sub(r"\D", "", str(d.get("nit_cliente") or ""))
    for nit, pf in PERFIL_POR_NIT.items():
        if base.startswith(nit):
            return pf
    return "tsp"


def perfil_de_factura(d):
    """(perfil_dict, nombre) para la factura.
    - Elogia / TSP si el consecutivo lo definió (columna 'perfil').
    - Si no, fallback por NIT del cliente / TSP por defecto, de modo que la factura
      SIEMPRE se genere y se registre el envío (antes quedaba sin crear ni enviar)."""
    nom = (d.get("perfil") or "").strip().lower()
    if nom == "elogia":
        return PERFILES["ut_elogia"], "elogia"
    if nom == "tsp":
        return PERFILES["ut_tsp"], "tsp"
    nom = _perfil_fallback(d)
    return PERFILES["ut_" + nom], nom


# ─────────────────────────────────────────────────────────────────────────────
# 3) Radicados (con el perfil de CADA factura) — espejo de modulo_generar_excel
# ─────────────────────────────────────────────────────────────────────────────
def completar_radicados(facturas):
    for d in facturas:
        pf, _nom = perfil_de_factura(d)
        if pf is None:
            continue
        for rem in d["remesas"]:
            consec = (rem.get("consecutivo") or "").strip()
            rad = (rem.get("radicado") or "").strip()
            if consec and rad.lower() in ("", "nan", "none", "0"):
                try:
                    ok, res = consultar_radicado_remesa(consec, pf)
                    if ok:
                        rem["radicado"] = res.get("radicado", "0")
                        # estado (AC/CE/…) y manifiesto asociado: sirven para
                        # explicar los rechazos por "remesa sin cumplir".
                        rem["estado"] = (res.get("estado") or "").strip().upper()
                        rem["manifiesto"] = (res.get("manifiesto") or "").strip()
                    else:
                        rem["radicado"] = "0"
                        # guardo el motivo: 'Documento no encontrado' = la remesa no
                        # existe; otros = error de webservice/conexión.
                        rem["radicado_error"] = str(res)
                except Exception as e:
                    rem["radicado"] = "0"
                    rem["radicado_error"] = str(e)
            elif not rad or rad.lower() in ("nan", "none"):
                rem["radicado"] = "0"


def remesas_sin_cumplir(d):
    """Consecutivos de las remesas NO CUMPLIDAS de la factura (estado != 'CE').

    Una remesa cumplida queda en estado 'CE'; las demás (típicamente 'AC') están
    pendientes de cumplir. El detalle del manifiesto distingue el motivo:
      - sin manifiesto  → pendiente de ASIGNAR manifiesto,
      - con manifiesto  → manifiesto asignado pero pendiente de CUMPLIR.
    Requiere haber corrido completar_radicados antes (ahí se captura estado/manifiesto).
    """
    out = []
    for rem in d.get("remesas", []):
        estado = (rem.get("estado") or "").strip().upper()
        if estado and estado != "CE":
            c = (rem.get("consecutivo") or "").strip()
            if c:
                out.append(c)
    return out


def remesas_pendientes_manifiesto(d):
    """Subconjunto de las no cumplidas que además NO tienen manifiesto asignado
    (estado != 'CE' y sin manifiesto) = pendientes de ASIGNAR manifiesto."""
    out = []
    for rem in d.get("remesas", []):
        estado = (rem.get("estado") or "").strip().upper()
        manif = (rem.get("manifiesto") or "").strip()
        if estado and estado != "CE" and not manif:
            c = (rem.get("consecutivo") or "").strip()
            if c:
                out.append(c)
    return out


def remesas_sin_radicado(d):
    """(consecutivos_sin_radicado, hubo_error_webservice).

    Una remesa queda 'sin radicado' cuando la consulta en el RNDC no lo resolvió
    (radicado '0'): porque la remesa NO EXISTE (Error RNDC11: Documento no encontrado)
    o por un error de webservice/conexión. En el XML el radicado se deja en '0';
    esto sirve para explicar el rechazo en la novedad. Requiere completar_radicados.
    """
    sin, ws = [], False
    for rem in d.get("remesas", []):
        rad = str(rem.get("radicado") or "").strip().lower()
        if rad in ("", "0", "nan", "none"):
            c = (rem.get("consecutivo") or "").strip()
            if c:
                sin.append(c)
            err = (rem.get("radicado_error") or "").lower()
            # 'no encontrado'/RNDC11 = la remesa no existe; otra cosa = webservice.
            if err and not any(k in err for k in ("no encontrado", "rndc11")):
                ws = True
    return sin, ws


# ─────────────────────────────────────────────────────────────────────────────
# 4) Generar XML + enviar al RNDC (proceso 86), agrupado por perfil
# ─────────────────────────────────────────────────────────────────────────────
def generar_xml_factura(d, pf):
    """Devuelve el XML (bytes) de una factura."""
    xml = generar_xml(d, perfil=pf)
    return xml.encode("utf-8")


def enviar_al_rndc(xml_bytes, pf):
    """enviar_factura_rndc con las credenciales del perfil. (ok, mensaje)."""
    endpoint = lib_rndc86.ENDPOINTS.get(config.RNDC_ENDPOINT_NOMBRE)
    return lib_rndc86.enviar_factura_rndc(
        xml_bytes,
        pf.get("rndc_usuario", ""),
        pf.get("rndc_password", ""),
        pf.get("nit_socio", ""),
        endpoint=endpoint,
    )
