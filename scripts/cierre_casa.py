# -*- coding: utf-8 -*-
"""
Fase 3 — Cierre mensual de casa, cuenta continua (docs/fase3.md seccion 3).

Calcula para un mes:
  - Parte de cada uno: gastos ambito=casa en_analisis=1 del mes x coeficiente
    de config/ingresos.csv (mes faltante -> ultimo disponible, "a confirmar").
  - Aportes de Joaco: transferencias del ledger con cuenta_destino=Cuenta Casa
    + gastos ambito=casa pagados desde cuentas que no son de la casa
    (aporte implicito, ej. seguro BSE en la Platinum).
  - Aportes de Lu: data/aportes_lu.csv (transferencias que informa Joaco o
    carga `gastos.py aporte`) + los de la planilla "Carga manual"
    (data/staging/aportes_lu_carga.csv) + los gastos de casa pagados desde
    'Lu tarjeta' / 'Lu efectivo' (derivados, Fase 1.3).
  - Posicion nueva = posicion anterior + aportes - parte. La posicion anterior
    sale de la ultima fila de data/cierre_casa.csv, o de la semilla
    config/posicion_casa.json si el archivo esta vacio.
  - Sugerencia de convergencia: con el gasto casa promedio de los ultimos 3
    meses, cuanto conviene que aporte cada uno el mes proximo para que la
    posicion tienda a 0 (sin transferencias entre ellos).

Ejecutar:
  C:/Users/joaco/anaconda3/python.exe scripts/cierre_casa.py [YYYY-MM]

Sin argumento cierra el mes actual (parcial si el mes no termino).
Idempotente: si el mes ya tiene fila en data/cierre_casa.csv la recalcula
(y avisa si quedan meses posteriores que habria que recerrar).
"""
import argparse
from collections import defaultdict
import csv
import datetime as dt
import json
import os

BASE = os.environ.get("GASTOS_BASE") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = lambda *a: os.path.join(BASE, *a)

LEDGER = P("data", "ledger.csv")
INGRESOS = P("config", "ingresos.csv")
POSICION_SEED = P("config", "posicion_casa.json")
APORTES_LU = P("data", "aportes_lu.csv")
CIERRE = P("data", "cierre_casa.csv")

COLUMNS = ["id", "fecha", "mes", "tipo", "monto", "moneda", "monto_uyu",
           "cuenta", "cuenta_destino", "categoria", "subcategoria", "comercio",
           "descripcion", "ambito", "origen", "estado", "en_analisis",
           "fuente_id"]
CIERRE_COLS = ["mes", "parte_lu", "parte_joaco", "aportes_lu", "aportes_joaco",
               "posicion_lu", "posicion_joaco", "nota"]
APORTES_COLS = ["mes", "fecha", "monto", "nota"]

# Cuentas cuyo dinero YA es de la casa: pagar desde ellas (o transferir desde
# ellas a Cuenta Casa) no es aporte nuevo de Joaco. Mercado Pago fue la cuenta
# casa temporal (jun-jul 2026): el retorno del fondo a Santander es un
# movimiento interno, no un aporte (ver handler transferencia_mp).
# La Santander Mastercard se dio de baja el 27/9/2026 y queda aca a proposito:
# sacarla cambiaria el calculo de los meses ya cerrados en que se uso.
from fuentes import CUENTAS_CASA_FIJAS as CUENTAS_CASA, es_cuenta_casa, es_devolucion_casa, cuentas_casa_desde  # + parametros.json > cuentas_casa_desde, por fecha
# Plata de Lu: un gasto de casa pagado desde aca es aporte de ella, no de Joaco.
CUENTAS_LU = {"Lu tarjeta", "Lu efectivo"}
# Aportes de Lu que vienen de la planilla "Carga manual" (leer_carga_manual.py).
APORTES_LU_CARGA = P("data", "staging", "aportes_lu_carga.csv")
MESES_PROMEDIO = 3


def leer_csv(path, cols):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig", newline="") as f:
        rd = csv.DictReader(f)
        assert rd.fieldnames == cols, f"columnas de {path} != esperadas: {rd.fieldnames}"
        return list(rd)


def escribir_csv(path, cols, rows):
    # lineterminator="\n": csv.writer escribe CRLF en TODAS las plataformas y
    # .gitattributes fija *.csv eol=lf -> git avisa en cada add. Ver auditoria
    # 2026-09 SB1.
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, lineterminator="\n", fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def fmt(x):
    return f"{x:.2f}"


def mes_anterior(mes):
    y, m = int(mes[:4]), int(mes[5:7])
    y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return f"{y:04d}-{m:02d}"


def coeficientes(mes):
    """-> (coef_lu, coef_joaco, mes_usado). Mes faltante: ultimo disponible."""
    filas = leer_csv(INGRESOS, ["mes", "ingreso_lu", "ingreso_joaco"])
    por_mes = {r["mes"]: r for r in filas}
    usado = mes
    if usado not in por_mes:
        previos = sorted(m for m in por_mes if m < mes)
        if not previos:
            raise SystemExit(f"config/ingresos.csv no tiene ningun mes <= {mes}")
        usado = previos[-1]
    r = por_mes[usado]
    lu, joaco = float(r["ingreso_lu"]), float(r["ingreso_joaco"])
    return lu / (lu + joaco), joaco / (lu + joaco), usado


def monto_uyu(r):
    if r["monto_uyu"]:
        return float(r["monto_uyu"])
    if r["moneda"] == "UYU":
        return float(r["monto"])
    raise SystemExit(f"fila {r['id']} ({r['fecha']} {r['descripcion']!r}) en "
                     f"{r['moneda']} sin monto_uyu: resolver antes del cierre")


def gasto_casa_mes(ledger, mes):
    """Gastos de la casa del mes. Las devoluciones que entran a una cuenta de la
    casa (fuentes.es_devolucion_casa) van como gasto NEGATIVO: si no, el banco las
    tiene y las posiciones no, y el cuadre contra la plata de la casa no cierra."""
    out = []
    for r in ledger:
        if r["mes"] != mes or r["en_analisis"] != "1":
            continue
        if r["tipo"] == "gasto" and r["ambito"] == "casa":
            out.append(r)
        elif es_devolucion_casa(r):
            neg = dict(r)
            neg["monto_uyu"] = fmt(-monto_uyu(r))
            out.append(neg)
    return out


def cerrar(mes):
    with open(POSICION_SEED, encoding="utf-8") as f:
        seed = json.load(f)

    # La semilla NO es "el saldo antes de todo": es la posicion AL CIERRE de su
    # mes (fecha_corte = fin de mes). Cerrar ese mes, o uno anterior, sumaria sus
    # gastos encima de una posicion que ya los tiene -> doble conteo, y el mes
    # siguiente heredaria la posicion envenenada. Antes esto no se chequeaba y
    # `cierre_casa.py <mes-de-la-semilla>` corrompia los datos en silencio.
    mes_semilla = seed["fecha_corte"][:7]
    if mes <= mes_semilla:
        print(f"=== Cierre de casa {mes}: SALTEADO ===")
        print(f"la semilla ({seed['fecha_corte']}) ya ES la posicion al cierre de "
              f"{mes_semilla}: recalcular {mes} contaria sus gastos dos veces")
        return

    ledger = leer_csv(LEDGER, COLUMNS)
    aportes_lu_rows = leer_csv(APORTES_LU, APORTES_COLS)
    cierres = [r for r in leer_csv(CIERRE, CIERRE_COLS)]

    notas = []

    # ---------------------------------------------------------- posicion previa
    previos = sorted((r for r in cierres if r["mes"] < mes), key=lambda r: r["mes"])
    posteriores = sorted(r["mes"] for r in cierres if r["mes"] > mes)
    if previos:
        pos_lu_prev = float(previos[-1]["posicion_lu"])
        pos_joaco_prev = float(previos[-1]["posicion_joaco"])
        origen_prev = f"cierre {previos[-1]['mes']}"
        if mes_anterior(mes) != previos[-1]["mes"]:
            notas.append(f"hueco: ultimo cierre es {previos[-1]['mes']}")
    else:
        pos_lu_prev, pos_joaco_prev = float(seed["lu"]), float(seed["joaco"])
        origen_prev = f"semilla {seed['fecha_corte']}"
        if mes_anterior(mes) != seed["fecha_corte"][:7]:
            notas.append(f"hueco: semilla es {seed['fecha_corte']}")
    if posteriores:
        notas.append(f"OJO: hay cierres posteriores ({', '.join(posteriores)}) "
                     "que quedan desactualizados — recerrarlos")

    # ---------------------------------------------------------- parte del mes
    coef_lu, coef_joaco, mes_coef = coeficientes(mes)
    if mes_coef != mes:
        notas.append(f"coeficientes de {mes_coef} (mes sin ingresos cargados) — a confirmar")

    gastos = gasto_casa_mes(ledger, mes)
    total = round(sum(monto_uyu(r) for r in gastos), 2)

    # data/participaciones.csv: filas casa con fraccion fija por decision de la
    # revision (ej. Paladar 2/3 Lu por ser con amigas de ella) en vez del
    # coeficiente del mes.
    part_path = P("data", "participaciones.csv")
    participaciones = {}
    if os.path.exists(part_path):
        with open(part_path, encoding="utf-8-sig", newline="") as f:
            participaciones = {r["id_ledger"]: (float(r["frac_lu"]), float(r["frac_joaco"]))
                               for r in csv.DictReader(f)}
    parte_lu = parte_joaco = 0.0
    for r in gastos:
        m = monto_uyu(r)
        f_lu, f_jo = participaciones.get(r["id"], (coef_lu, coef_joaco))
        parte_lu += m * f_lu
        parte_joaco += m * f_jo
    parte_lu = round(parte_lu, 2)
    parte_joaco = round(total - parte_lu, 2)

    # ---------------------------------------------------------- aportes del mes
    # config/cierre_exclusiones.csv: ids que NO cuentan como aporte (ej. espejos
    # de aportes ya incluidos en la posicion semilla de la planilla)
    excl_path = P("config", "cierre_exclusiones.csv")
    excluidos = set()
    if os.path.exists(excl_path):
        with open(excl_path, encoding="utf-8-sig", newline="") as f:
            excluidos = {r["id_ledger"] for r in csv.DictReader(f)}
    transf = [r for r in ledger
              if r["mes"] == mes and r["tipo"] == "transferencia"
              and r["cuenta_destino"] == "Cuenta Casa"
              and not es_cuenta_casa(r["cuenta"], r["fecha"])   # mover el fondo de lugar no es aporte
              and r["id"] not in excluidos]
    # Gastos de casa que pago Lu (su tarjeta o efectivo): son aporte de ELLA
    # (Fase 1.3). Antes cada uno llevaba tres artefactos a mano -- la fila, una
    # exclusion en cierre_exclusiones.csv para que no contara como aporte
    # implicito de Joaco, y el total del mes en aportes_lu.csv.
    pagos_lu = [r for r in gastos if r["cuenta"] in CUENTAS_LU and r["id"] not in excluidos]
    implicitos = [r for r in gastos
                  if not es_cuenta_casa(r["cuenta"], r["fecha"]) and r["cuenta"] not in CUENTAS_LU
                  and r["id"] not in excluidos]
    # Retiros personales del fondo: gastos NO-casa o prestamos a Deudas / A cobrar
    # pagados desde cuentas de la casa -> restan del aporte de Joaco. 'A cobrar'
    # desde el 31/12/2026: la parte de la madre de Joaco del YouTube (Platinum,
    # tarjeta de la casa) la pagaba la casa y el cobro le quedaba a Joaco.
    retiros = [r for r in ledger
               if r["mes"] == mes and es_cuenta_casa(r["cuenta"], r["fecha"])
               and r["id"] not in excluidos
               and ((r["tipo"] == "gasto" and r["ambito"] in ("personal", "split")
                     and r["en_analisis"] == "1")
                    or (r["tipo"] == "transferencia" and r["cuenta_destino"] in ("Deudas", "A cobrar")))]
    aportes_joaco = round(sum(monto_uyu(r) for r in transf)
                          + sum(monto_uyu(r) for r in implicitos)
                          - sum(monto_uyu(r) for r in retiros), 2)
    lu_mes = [r for r in aportes_lu_rows if r["mes"] == mes]
    lu_carga = [r for r in leer_csv(APORTES_LU_CARGA, APORTES_COLS) if r["mes"] == mes]
    aportes_lu = round(sum(float(r["monto"]) for r in lu_mes + lu_carga)
                       + sum(monto_uyu(r) for r in pagos_lu), 2)

    # ---------------------------------------------------------- posicion nueva
    aj_lu, aj_joaco, aj_notas = ajustes_mes(mes)
    pos_lu = round(pos_lu_prev + aportes_lu - parte_lu + aj_lu, 2)
    pos_joaco = round(pos_joaco_prev + aportes_joaco - parte_joaco + aj_joaco, 2)
    if aj_lu or aj_joaco:
        notas.append(f"ajuste de posicion Lu {fmt(aj_lu)} / Joaco {fmt(aj_joaco)}")

    hoy = dt.date.today().strftime("%Y-%m")
    if mes == hoy:
        notas.append("mes en curso: cierre PARCIAL")

    fila = dict(mes=mes, parte_lu=fmt(parte_lu), parte_joaco=fmt(parte_joaco),
                aportes_lu=fmt(aportes_lu), aportes_joaco=fmt(aportes_joaco),
                posicion_lu=fmt(pos_lu), posicion_joaco=fmt(pos_joaco),
                nota="; ".join(notas))
    cierres = [r for r in cierres if r["mes"] != mes] + [fila]
    cierres.sort(key=lambda r: r["mes"])
    escribir_csv(CIERRE, CIERRE_COLS, cierres)

    # ---------------------------------------------------------- sugerencia
    meses_prom, m = [], mes
    for _ in range(MESES_PROMEDIO):
        meses_prom.append(m)
        m = mes_anterior(m)
    por_mes = {mp: round(sum(monto_uyu(r) for r in gasto_casa_mes(ledger, mp)), 2)
               for mp in meses_prom}
    promedio = round(sum(por_mes.values()) / MESES_PROMEDIO, 2)
    sug_lu = max(0.0, round(coef_lu * promedio - pos_lu, 2))
    sug_joaco = max(0.0, round(coef_joaco * promedio - pos_joaco, 2))

    # ---------------------------------------------------------- reporte
    print(f"=== Cierre de casa {mes} ===")
    print(f"posicion previa ({origen_prev}): Lu {fmt(pos_lu_prev)} / Joaco {fmt(pos_joaco_prev)}")
    print(f"coeficientes ({mes_coef}): Lu {coef_lu:.4f} / Joaco {coef_joaco:.4f}")
    print(f"gasto casa del mes ({len(gastos)} filas): {fmt(total)} UYU")
    print(f"  parte Lu   {fmt(parte_lu):>12s}")
    print(f"  parte Joaco{fmt(parte_joaco):>12s}")
    print(f"aportes Joaco: {fmt(aportes_joaco)}"
          + (f"  (incluye -{sum(monto_uyu(r) for r in retiros):.2f} de retiros personales del fondo)"
             if retiros else ""))
    for r in transf:
        print(f"  transferencia {r['fecha']} {fmt(monto_uyu(r)):>12s}  "
              f"{r['cuenta']} -> Cuenta Casa  {r['descripcion']}")
    for r in implicitos:
        print(f"  implicito     {r['fecha']} {fmt(monto_uyu(r)):>12s}  "
              f"{r['cuenta']}  {r['descripcion']}")
    print(f"aportes Lu: {fmt(aportes_lu)}"
          + ("" if lu_mes or lu_carga or pagos_lu else
             "  (sin aportes cargados para el mes: ni aportes_lu.csv, ni la planilla, "
             "ni gastos pagados por ella)"))
    for r in lu_mes:
        print(f"  aportes_lu.csv {r['fecha'] or '(sin fecha)':10s} {fmt(float(r['monto'])):>12s}  {r['nota'][:60]}")
    for r in lu_carga:
        print(f"  planilla       {r['fecha'] or '(sin fecha)':10s} {fmt(float(r['monto'])):>12s}  {r['nota'][:60]}")
    for r in pagos_lu:
        print(f"  pagado por Lu  {r['fecha']:10s} {fmt(monto_uyu(r)):>12s}  "
              f"{r['cuenta']}  {(r['descripcion'] or r['comercio'])[:50]}")
    if aj_lu or aj_joaco:
        print(f"ajuste de posicion: Lu {fmt(aj_lu)} / Joaco {fmt(aj_joaco)}  ({'; '.join(aj_notas)[:90]})")
    print(f"POSICION {mes}: Lu {fmt(pos_lu)} / Joaco {fmt(pos_joaco)}  (positivo = a favor)")
    if notas:
        print("notas: " + "; ".join(notas))
    print(f"--- convergencia (promedio casa {MESES_PROMEDIO}m: {fmt(promedio)}: "
          + ", ".join(f"{k} {fmt(v)}" for k, v in sorted(por_mes.items())) + ")")
    print(f"  aporte sugerido proximo mes: Lu {fmt(sug_lu)} / Joaco {fmt(sug_joaco)}")
    print(f"  (coef x promedio - posicion; con eso la posicion tiende a 0 sin "
          "transferencias entre ellos)")
    conciliar_fondo(ledger)


CONCILIACION = P("out", "conciliacion_casa.csv")
AJUSTES = P("config", "ajustes_posicion_casa.csv")
AJUSTES_COLS = ["mes", "ajuste_lu", "ajuste_joaco", "nota"]


def ajustes_mes(mes):
    """Ajustes de posicion decididos por Joaco (config/ajustes_posicion_casa.csv):
    ej. repartir entre los dos un descuadre historico contra la plata de la casa."""
    lu = jo = 0.0
    notas = []
    for r in leer_csv(AJUSTES, AJUSTES_COLS):
        if r["mes"] == mes:
            lu += float(r["ajuste_lu"] or 0)
            jo += float(r["ajuste_joaco"] or 0)
            notas.append(r["nota"])
    return round(lu, 2), round(jo, 2), notas
PARAMETROS = P("config", "parametros.json")


def conciliar_fondo(ledger):
    """Cuadre: suma de las posiciones = plata de la casa (Joaco 1/1/2027).

    Plata de la casa = saldo de cada cuenta de la casa (Cuenta Casa en pesos y en
    dolares, Platinum desde que es de la casa, Mastercard dada de baja, Mercado
    Pago, prestamo de la madre de Lu), contado desde la base de
    parametros.json > conciliacion_casa con los movimientos del ledger POR MES
    (igual que las posiciones), + los aportes de Lu de la planilla que el ledger
    todavia no ve en la cuenta (entran con el extracto del cierre) + el arrastre
    historico documentado. La diferencia tiene que dar 0; si no, algo entro o
    salio de una cuenta de la casa sin pasar por aportes, gastos o retiros.
    Escribe out/conciliacion_casa.csv (mes, concepto, monto) para todos los
    cierres posteriores a la base."""
    with open(PARAMETROS, encoding="utf-8") as f:
        cfg = json.load(f).get("conciliacion_casa")
    if not cfg:
        return
    base = cfg["base_mes"]
    desde_fecha = cuentas_casa_desde()
    cierres = {r["mes"]: r for r in leer_csv(CIERRE, CIERRE_COLS)}
    meses = sorted(m for m in cierres if m > base)
    if not meses:
        return

    def clave(cuenta, moneda):
        return f"{cuenta} {moneda}" if cuenta == "Cuenta Casa" else cuenta

    lu_planilla = defaultdict(float)
    for r in leer_csv(APORTES_LU, APORTES_COLS) + leer_csv(APORTES_LU_CARGA, APORTES_COLS):
        lu_planilla[r["mes"]] += float(r["monto"] or 0)

    ajustes_acum = 0.0
    filas, saldo = [], defaultdict(float, {k: float(v) for k, v in cfg["base_saldos"].items()})
    lu_aportes = lu_en_cuenta = 0.0
    for mes in meses:
        for r in ledger:
            if r["mes"] != mes:
                continue
            c, d, fecha = r["cuenta"], r["cuenta_destino"], r["fecha"]
            casa_c = es_cuenta_casa(c, fecha)
            casa_d = bool(d) and es_cuenta_casa(d, fecha)
            v = monto_uyu(r)
            if r["tipo"] == "gasto":
                if casa_c and r["en_analisis"] == "1":
                    saldo[clave(c, r["moneda"])] -= v
            elif r["tipo"] == "ingreso":
                if casa_c:
                    saldo[clave(c, r["moneda"])] += v
                    if r["en_analisis"] == "0" and (r["descripcion"] or "").startswith("Aporte de Lu"):
                        lu_en_cuenta += v
            elif r["tipo"] == "transferencia":
                if casa_c:
                    saldo[clave(c, r["moneda"])] -= v
                if casa_d:
                    # Pagar desde una cuenta personal la deuda de una cuenta que
                    # RECIEN paso a ser de la casa (el estado de la Platinum previo
                    # al 28/11) no es plata de la casa.
                    if not casa_c and d in desde_fecha:
                        continue
                    saldo[clave(d, r["moneda"])] += v
        lu_aportes += lu_planilla.get(mes, 0.0)
        aj_lu, aj_jo, _ = ajustes_mes(mes)
        ajustes_acum = round(ajustes_acum + aj_lu + aj_jo, 2)
        cr = cierres[mes]
        posiciones = round(float(cr["posicion_lu"]) + float(cr["posicion_joaco"]), 2)
        lu_pend = round(lu_aportes - lu_en_cuenta, 2)
        fondo = round(sum(saldo.values()), 2)
        # el arrastre historico deja de existir a medida que se reparte con ajustes
        arrastre = round(float(cfg["arrastre"]) + ajustes_acum, 2)
        dif = round(posiciones - (fondo + lu_pend + arrastre), 2)
        for k in sorted(saldo):
            if abs(saldo[k]) >= 0.005:
                filas.append([mes, f"cuenta:{k}", fmt(saldo[k])])
        filas.append([mes, "plata de la casa", fmt(fondo)])
        filas.append([mes, "aportes de Lu sin movimiento en la cuenta", fmt(lu_pend)])
        filas.append([mes, "arrastre historico", fmt(arrastre)])
        filas.append([mes, "posicion Lu", cr["posicion_lu"]])
        filas.append([mes, "posicion Joaco", cr["posicion_joaco"]])
        filas.append([mes, "suma de posiciones", fmt(posiciones)])
        filas.append([mes, "diferencia", fmt(dif)])
    escribir_csv(CONCILIACION, ["mes", "concepto", "monto"],
                 [dict(zip(["mes", "concepto", "monto"], f)) for f in filas])
    ult = meses[-1]
    dif = [f for f in filas if f[0] == ult and f[1] == "diferencia"][0][2]
    print(f"--- cuadre con la plata de la casa ({ult}): diferencia {dif} "
          f"(detalle en out/conciliacion_casa.csv)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mes", nargs="?", default=None,
                    help="mes a cerrar YYYY-MM. Sin argumento: refresca el mes "
                         "ANTERIOR y el actual (lo que hace el pipeline diario).")
    args = ap.parse_args()

    if args.mes:
        cerrar(args.mes)
        return

    # Sin argumento (pipeline diario): se refresca tambien el mes ANTERIOR.
    #
    # Por que: dt.date.today() en el runner es UTC, y el cron de la noche
    # (00:23 UTC) cae cuando en Uruguay (UTC-3) todavia es el dia anterior. La
    # corrida del 31/7 a la noche ya calcula "2026-08": julio quedaba congelado
    # en su ultimo cierre de la mañana y perdia todo lo del 31 (auditoria M3).
    # Refrescando ambos, el mes que cierra converge solo en las corridas
    # siguientes en vez de esperar a /cierre-mes.
    #
    # El ORDEN importa: primero el anterior, despues el actual. La posicion es
    # una cadena (cada mes arranca del cierre del previo), asi que si se
    # recalculara el actual primero quedaria colgado del valor viejo del anterior.
    # cerrar() re-lee data/cierre_casa.csv en cada llamada, por eso el segundo
    # ve la fila que acaba de escribir el primero.
    hoy = dt.date.today().strftime("%Y-%m")
    for i, mes in enumerate((mes_anterior(hoy), hoy)):
        if i:
            print()
        cerrar(mes)


if __name__ == "__main__":
    main()
