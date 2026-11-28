#!/usr/bin/env python3
"""NetUs Ads Cockpit — servidor web (plataforma).
Sirve el dashboard con 3 vistas, 3 niveles y filtro por fecha REAL contra Postgres.

  DATABASE_URL=... PORT=8080 python3 scripts/server.py

Sin dependencias de Node. Solo pg8000 (Python puro).
"""
import html
import json
import os
import re
import time
import urllib.parse
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pg8000.native

import ads_view
import webapp

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ADS_ACCOUNT = os.environ.get("DEFAULT_ADS_ACCOUNT", "1720348845604594")  # Miranda Asegura


def load_env():
    if os.environ.get("DATABASE_URL"):
        return
    envf = ROOT / ".env"
    if envf.exists():
        for line in envf.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def connect():
    u = urllib.parse.urlparse(os.environ["DATABASE_URL"])
    return pg8000.native.Connection(
        user=urllib.parse.unquote(u.username or ""),
        password=urllib.parse.unquote(u.password or ""),
        host=u.hostname, port=u.port or 5432,
        database=(u.path or "/").lstrip("/") or "postgres")


# ---- formato ---------------------------------------------------------------
def m0(v):
    return "—" if v is None else "${:,.0f}".format(float(v))


def m2(v):
    return "—" if v in (None, 0) else "${:,.2f}".format(float(v))


def pctf(imp, clk):
    return "{:.2f}%".format(100.0 * clk / imp) if imp else "—"


def cpmf(imp, sp):
    return "${:,.2f}".format(1000.0 * sp / imp) if imp else "—"


def cpl_html(sp, leads):
    if not leads:
        return '<td class="hint">—</td>'
    v = sp / leads
    cls = "g" if v <= 100 else ("a" if v <= 120 else "r")
    return f'<td class="cpl-{cls}">${v:,.2f}</td>'


def lead_cls(v):
    v = int(v or 0)
    return "g" if v >= 14 else ("a" if v >= 7 else "r")


def status_tag(s):
    s = (s or "").upper()
    if s in ("DISAPPROVED", "WITH_ISSUES"):
        return '<span class="tag r">rechazo</span>'
    if s == "PAUSED":
        return '<span class="tag m">pausada</span>'
    return '<span class="tag g">activa</span>'


def px_head2():
    return ('<th class="px">Clientes pot.</th><th class="px">Solic. env.</th>'
            '<th class="px">Registros</th><th class="px">Citas</th><th class="px">Ventas</th>')


def px_cells(row, sem=False):
    leads = int(row.get("leads") or 0)
    lc = f' lead-{lead_cls(leads)}' if sem else ''
    out = f'<td class="px{lc}" style="font-weight:700">{leads}</td>'
    for k in ("ev_solicitud", "ev_registro", "ev_cita", "ev_venta"):
        v = int(row.get(k) or 0)
        out += f'<td class="px">{v}</td>' if v else '<td class="px hint">—</td>'
    return out


# ---- rango de fechas -------------------------------------------------------
PRESETS = [("yesterday", "Ayer"), ("last_7d", "Últimos 7 días"), ("last_14d", "Últimos 14 días"),
           ("last_30d", "Últimos 30 días"), ("this_month", "Este mes"), ("last_month", "Mes pasado"),
           ("custom", "Personalizado")]


def compute_range(preset, since, until):
    today = date.today()
    if preset == "custom" and since and until:
        return date.fromisoformat(since), date.fromisoformat(until)
    if preset == "yesterday":
        d = today - timedelta(days=1)
        return d, d
    if preset == "last_14d":
        return today - timedelta(days=14), today
    if preset == "last_30d":
        return today - timedelta(days=30), today
    if preset == "this_month":
        return today.replace(day=1), today
    if preset == "last_month":
        first = today.replace(day=1)
        last_prev = first - timedelta(days=1)
        return last_prev.replace(day=1), last_prev
    return today - timedelta(days=7), today  # last_7d por defecto


# ---- datos -----------------------------------------------------------------
def fetch(con, df, dt):
    con.run("set search_path to cockpit, public")
    accts = con.run("""select meta_ad_account_id, name, segment, currency, ghl_location_id,
        (ghl_pit is not null and ghl_pit <> '') as has_pit, coalesce(ghl_utm_field,'utm_campaign')
        from clients where active order by name""")
    camps = con.run("""select meta_ad_account_id, campaign_id, max(campaign_name), max(status),
        sum(spend), sum(impressions), sum(clicks), sum(leads),
        sum(ev_solicitud), sum(ev_registro), sum(ev_cita), sum(ev_venta)
        from meta_campaign_daily where date >= :df and date <= :dt
        group by meta_ad_account_id, campaign_id""", df=df, dt=dt)
    ads = con.run("""select meta_ad_account_id, campaign_id, ad_id, max(ad_name), max(status),
        sum(spend), sum(impressions), sum(clicks), sum(leads),
        sum(ev_solicitud), sum(ev_registro), sum(ev_cita), sum(ev_venta)
        from meta_ad_daily where date >= :df and date <= :dt
        group by meta_ad_account_id, campaign_id, ad_id""", df=df, dt=dt)
    # GHL: citas (agendó en adelante) y ventas (Contrató) por location — foto actual del embudo
    ghl = con.run("""select ghl_location_id,
        sum(opp_count) filter (where stage_name = 'CITAS') as citas,
        sum(opp_count) filter (where stage_name = 'VENTAS') as ventas
        from ghl_funnel_daily where date >= :df and date <= :dt
        group by ghl_location_id""", df=df, dt=dt)
    return accts, camps, ads, ghl


def crow(r):
    return dict(acct=r[0], cid=r[1], name=r[2], status=r[3], spend=float(r[4] or 0),
                imp=int(r[5] or 0), clk=int(r[6] or 0), leads=int(r[7] or 0),
                ev_solicitud=int(r[8] or 0), ev_registro=int(r[9] or 0),
                ev_cita=int(r[10] or 0), ev_venta=int(r[11] or 0))


def arow(r):
    return dict(acct=r[0], cid=r[1], aid=r[2], name=r[3], status=r[4], spend=float(r[5] or 0),
                imp=int(r[6] or 0), clk=int(r[7] or 0), leads=int(r[8] or 0),
                ev_solicitud=int(r[9] or 0), ev_registro=int(r[10] or 0),
                ev_cita=int(r[11] or 0), ev_venta=int(r[12] or 0))


# ---- render ----------------------------------------------------------------
def build_page(tab, preset, since, until):
    df, dt = compute_range(preset, since, until)
    con = connect()
    try:
        accts, camps, ads, ghl = fetch(con, df, dt)
    finally:
        con.close()
    ghl_by_loc = {r[0]: {"citas": int(r[1] or 0), "ventas": int(r[2] or 0)} for r in ghl}

    camps_by, ads_by = {}, {}
    for r in camps:
        camps_by.setdefault(r[0], []).append(crow(r))
    for r in ads:
        d = arow(r)
        ads_by.setdefault((d["acct"], d["cid"]), []).append(d)
    rej_by = {}
    for (acct, cid), lst in ads_by.items():
        for a in lst:
            if (a["status"] or "").upper() in ("DISAPPROVED", "WITH_ISSUES"):
                rej_by[acct] = rej_by.get(acct, 0) + 1

    def ad_table(acct, cid):
        rows = sorted(ads_by.get((acct, cid), []), key=lambda x: -x["leads"])
        if not rows:
            return '<div class="hint" style="padding:8px 12px">Sin anuncios con entrega en el periodo.</div>'
        body = "".join(
            f'<tr><td>{a["name"]}</td><td>{status_tag(a["status"])}</td><td>{m2(a["spend"])}</td>'
            f'<td>{pctf(a["imp"], a["clk"])}</td><td>{cpmf(a["imp"], a["spend"])}</td>'
            f'{px_cells(a)}{cpl_html(a["spend"], a["leads"])}</tr>' for a in rows)
        return (f'<table class="sub"><thead><tr><th rowspan="2">Anuncio</th><th rowspan="2">Estado</th>'
                f'<th colspan="3" class="grp">Rendimiento</th><th colspan="5" class="grp px">Eventos del pixel</th>'
                f'<th rowspan="2">CPL</th></tr><tr><th>Gasto</th><th>CTR</th><th>CPM</th>{px_head2()}</tr></thead>'
                f'<tbody>{body}</tbody></table>')

    def camp_table(acct, tag):
        rows = sorted(camps_by.get(acct, []), key=lambda x: -x["spend"])
        if not rows:
            return '<div class="hint" style="padding:8px 12px">Sin campañas con entrega en el periodo.</div>'
        body = ""
        for i, c in enumerate(rows):
            cid = f"{tag}c{i}"
            body += (f'<tr class="camp" onclick="t(\'{cid}\')"><td><span class="ca" id="c-{cid}">▸</span> {c["name"]}</td>'
                     f'<td>{status_tag(c["status"])}</td><td>{m2(c["spend"])}</td>'
                     f'<td>{pctf(c["imp"], c["clk"])}</td><td>{cpmf(c["imp"], c["spend"])}</td>'
                     f'{px_cells(c)}{cpl_html(c["spend"], c["leads"])}</tr>'
                     f'<tr class="det" id="{cid}"><td colspan="11"><div class="sw">{ad_table(acct, c["cid"])}</div></td></tr>')
        return (f'<table class="sub"><thead><tr><th rowspan="2">Campaña</th><th rowspan="2">Estado</th>'
                f'<th colspan="3" class="grp">Rendimiento</th><th colspan="5" class="grp px">Eventos del pixel</th>'
                f'<th rowspan="2">CPL</th></tr><tr><th>Gasto</th><th>CTR</th><th>CPM</th>{px_head2()}</tr></thead>'
                f'<tbody>{body}</tbody></table>')

    def view(seg, title):
        rows = [a for a in accts if a[2] == seg]
        # cuentas con gasto/campañas primero; las sin actividad, hasta abajo
        def akey(a):
            cs = camps_by.get(a[0], [])
            sp = sum(c["spend"] for c in cs)
            return (0 if sp > 0 else 1, -sp, (a[1] or "").lower())
        rows.sort(key=akey)
        body = ""
        for i, a in enumerate(rows):
            acct, name = a[0], a[1]
            cs = camps_by.get(acct, [])
            agg = {k: sum(c[k] for c in cs) for k in ("spend", "leads", "ev_solicitud", "ev_registro", "ev_cita", "ev_venta")}
            g = ghl_by_loc.get(a[4]) if len(a) > 4 else None
            if g:  # citas y ventas reales desde GHL (sobrescriben el pixel)
                agg["ev_cita"], agg["ev_venta"] = g["citas"], g["ventas"]
            rid = f"{seg}{i}"
            rej = rej_by.get(acct, 0)
            anun = (f'<td><span class="tag r">{rej} con problema</span></td>' if rej else '<td><span class="tag m">ok</span></td>')
            body += (f'<tr class="acct" onclick="t(\'{rid}\')"><td><span class="ca" id="c-{rid}">▸</span> {name}</td>'
                     f'<td>{len(cs)}</td><td>{m0(agg["spend"])}</td>'
                     f'{px_cells(agg, sem=True)}{cpl_html(agg["spend"], agg["leads"])}{anun}</tr>'
                     f'<tr class="det" id="{rid}"><td colspan="10"><div class="sw">{camp_table(acct, rid)}</div></td></tr>')
        if not body:
            body = '<tr><td colspan="10" class="hint">Sin cuentas.</td></tr>'
        on = " on" if tab == seg else ""
        return (f'<section id="{seg}" class="v{on}">{daterange_bar(seg, preset, since, until, df, dt)}<div class="ts"><table>'
                f'<thead><tr><th rowspan="2">Cuenta</th><th rowspan="2">Camp.</th><th rowspan="2">Gasto</th>'
                f'<th colspan="5" class="grp px">Eventos del pixel</th><th rowspan="2">CPL</th><th rowspan="2">Anuncios</th></tr>'
                f'<tr>{px_head2()}</tr></thead><tbody>{body}</tbody></table></div>'
                f'<div class="lg"><span><b>CPL:</b></span><span><span class="dot" style="background:var(--g)"></span>&lt;$100</span>'
                f'<span><span class="dot" style="background:var(--a)"></span>$100–120</span><span><span class="dot" style="background:var(--r)"></span>&gt;$120</span>'
                f'<span style="margin-left:12px"><b>Leads/sem:</b></span><span><span class="dot" style="background:var(--g)"></span>≥14</span>'
                f'<span><span class="dot" style="background:var(--a)"></span>7–13</span><span><span class="dot" style="background:var(--r)"></span>&lt;7</span>'
                f'<span style="margin-left:12px">Solic./Registros/Citas/Ventas se llenan al <b>conectar GHL</b>.</span></div></section>')

    forms = "".join(f'<form id="g{i}" method="post" action="/save-ghl" autocomplete="off">'
                    f'<input type="hidden" name="acct" value="{a[0]}"></form>' for i, a in enumerate(accts))
    ghl_rows = ""
    for i, a in enumerate(accts):
        loc, has_pit, utm = (a[4] or ""), a[5], (a[6] or "utm_campaign")
        pit_ph = "•••• guardado (vacío = conservar)" if has_pit else "pit-..."
        pit_tag = '<span class="tag g">•••• ok</span>' if has_pit else '<span class="tag a">falta</span>'
        ghl_rows += (f'<tr><td><input form="g{i}" name="name" value="{a[1]}" style="width:170px"></td><td>{a[2]}</td>'
                     f'<td><input form="g{i}" name="loc" value="{loc}" placeholder="n1Jw67thJs…" autocomplete="off" data-1p-ignore data-lpignore="true" style="width:150px"></td>'
                     f'<td><input form="g{i}" name="pit" type="text" placeholder="{pit_ph}" autocomplete="off" data-1p-ignore data-lpignore="true" spellcheck="false" style="width:180px;-webkit-text-security:disc"></td>'
                     f'<td><input form="g{i}" name="utm" value="{utm}" style="width:120px"></td>'
                     f'<td>{pit_tag}</td><td><button class="btn" form="g{i}">Guardar</button></td></tr>')
    ghl_on = " on" if tab == "ghl" else ""
    ghl = (f'<section id="ghl" class="v{ghl_on}"><div class="callout">Conecta cada subcuenta de Go High Level con su '
           f'<b>Private Integration Token (PIT)</b> para traer <b>leads reales, citas y ventas</b>. '
           f'Aquí también puedes <b>editar el nombre</b> de cada cuenta. Pega el <b>GHL location</b> y el <b>PIT</b>, '
           f'y dale <b>Guardar</b> (el PIT se guarda seguro).</div>'
           f'{forms}<div class="ts"><table><thead><tr><th>Nombre (editable)</th><th>Vista</th>'
           f'<th>GHL location</th><th>PIT</th><th>Campo UTM</th><th>Estado</th><th></th></tr></thead>'
           f'<tbody>{ghl_rows}</tbody></table></div></section>')

    return PAGE.format(nav=nav_html(tab, preset, since, until),
                       body=ghl,
                       extra_css="", extra_js="")


def nav_html(tab, preset, since, until):
    def navlink(t, label):
        on = " on" if tab == t else ""
        return f'<a class="nl{on}" href="/?tab={t}&preset={preset}&since={since or ""}&until={until or ""}">{label}</a>'
    return ('<a class="nl" href="/app">Control de Ads</a>' + navlink("ghl", "Cuentas · GHL") + '<form method="post" action="/logout" style="margin:0 0 0 auto">'
            '<button class="btn" style="background:#0f1520;color:#e6edf6;border:1px solid #223046">Salir</button></form>')


# ---- vista Control de Ads ----------------------------------------------------
def fetch_ads(con, acct, d0):
    """Toda la historia de la cuenta desde d0: anuncios, métricas diarias, creativos y CRM por oportunidad."""
    con.run("set search_path to cockpit, public")
    accounts = con.run("select meta_ad_account_id, name from clients order by name")
    info = con.run("""select meta_ad_account_id, name, currency,
        (to_jsonb(c)->>'target_cpl')::numeric from clients c where meta_ad_account_id = :a""", a=acct)
    status = con.run("""select ad_id, ad_name, campaign_id, effective_status from meta_ad_status
        where meta_ad_account_id = :a""", a=acct)
    daily = con.run("""select ad_id, max(ad_name), max(campaign_id), max(status), date, sum(spend),
        sum(impressions), sum(clicks), sum(leads) from meta_ad_daily
        where meta_ad_account_id = :a and date >= :d0 group by ad_id, date""", a=acct, d0=d0)
    camps = con.run("""select campaign_id, max(campaign_name) from meta_campaign_daily
        where meta_ad_account_id = :a group by campaign_id""", a=acct)
    creatives = []
    if con.run("select to_regclass('cockpit.ad_creatives') is not null")[0][0]:
        creatives = con.run("""select ad_id, coalesce(image_url, thumbnail_url) from ad_creatives
            where meta_ad_account_id = :a""", a=acct)
    crm = con.run("""select campaign_id, utm_content, lead_date,
        case when is_sale then 3 when is_attended then 2 when is_appointment then 1 else 0 end,
        case when is_sale then coalesce(monetary_value, 0) else 0 end, currency
        from attribution where meta_ad_account_id = :a and campaign_id is not null
          and lead_date >= :d0""", a=acct, d0=d0)
    return accounts, info, status, daily, camps, creatives, crm


def build_ads_page(acct):
    acct = acct or DEFAULT_ADS_ACCOUNT
    today = date.today()
    d0 = date.fromisoformat(os.environ.get("ADS_DATA_SINCE", "2025-01-01"))
    con = connect()
    try:
        accounts, info, status, daily, camps, creatives, crm = fetch_ads(con, acct, d0)
    finally:
        con.close()
    account = {"id": acct, "name": f"Cuenta {acct}", "currency": "MXN", "target_cpl": 100}
    if info:
        r = info[0]
        account.update(name=r[1], currency=r[2] or "MXN", target_cpl=float(r[3]) if r[3] else 100)

    img = dict(creatives)
    ads = {aid: [aid, name, cid, st, img.get(aid)] for aid, name, cid, st in status}
    for aid, name, cid, st, *_ in daily:  # anuncios con métricas pero sin foto de estado
        ads.setdefault(aid, [aid, name, cid, st, img.get(aid)])
    names = {c[0]: c[1] for c in camps}
    cids = {a[2] for a in ads.values()} | {r[0] for r in crm}
    campaigns = {c: names.get(c) or f"Campaña {c}" for c in cids if c}

    if ads:
        crm_cur = next((r[5] for r in crm if r[5]), None) or os.environ.get("CRM_CURRENCY") or account["currency"]
        payload = ads_view.build_payload(account, list(ads.values()),
                                         [(r[0], r[4], r[5], r[6], r[7], r[8]) for r in daily],
                                         [r[:5] for r in crm], campaigns, d0, today, crm_cur)
    else:
        payload = ads_view.demo_payload(account, today)

    body = ads_view.render(accounts, acct, payload)
    return PAGE.format(nav=nav_html("ads", "last_7d", None, None), body=body,
                       extra_css=ads_view.ADS_CSS, extra_js=ads_view.ADS_JS)


def daterange_bar(seg, preset, since, until, df, dt, extra=None):
    opts = "".join(f'<option value="{v}"{" selected" if v == (preset or "last_7d") else ""}>{lbl}</option>' for v, lbl in PRESETS)
    hidden = "".join(f'<input type="hidden" name="{k}" value="{v}">' for k, v in (extra or {}).items())
    return (f'<form class="dr" method="get"><input type="hidden" name="tab" value="{seg}">{hidden}'
            f'<span class="lbl">📅 Periodo:</span>'
            f'<select name="preset" onchange="if(this.value!=\'custom\')this.form.submit()">{opts}</select>'
            f'<input type="date" name="since" value="{since or ""}"> <span class="lbl">a</span> '
            f'<input type="date" name="until" value="{until or ""}"> <button class="btn">Aplicar</button>'
            f'<span class="lbl">Mostrando {df} → {dt}</span></form>')


PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Centiads by NetUs</title><link rel="icon" href="/favicon.ico" sizes="any"><link rel="icon" href="/logo.svg" type="image/svg+xml"><link rel="apple-touch-icon" href="/apple-touch-icon.png"><meta name="theme-color" content="#0b0f17">
<style>
:root{{--bg:#0b0f17;--panel:#131a26;--p2:#0f1520;--bd:#223046;--tx:#e6edf6;--mu:#8ea0b8;--ac:#4f9cff;--r:#ff5c72;--a:#ffbf47;--g:#37d39a}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--tx);font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif}}
a{{color:inherit;text-decoration:none}}
.nav{{display:flex;gap:4px;align-items:center;padding:12px 20px;border-bottom:1px solid var(--bd);background:var(--p2)}}.nav .br{{font-weight:700;margin-right:16px}}
.nl{{padding:6px 12px;border-radius:8px;color:var(--mu)}}.nl.on{{background:var(--panel);color:var(--tx)}}
.wrap{{padding:20px;max-width:1320px;margin:0 auto}}
.ts,.sw{{overflow-x:auto;border:1px solid var(--bd);border-radius:12px;margin-bottom:8px}}.sw{{border:none;margin:0}}
table{{width:100%;border-collapse:collapse;background:var(--panel)}}th,td{{padding:8px 11px;text-align:right;border-bottom:1px solid var(--bd);white-space:nowrap}}
th:first-child,td:first-child{{text-align:left}}th{{color:var(--mu);font-weight:600;font-size:12px;background:var(--p2)}}tr:last-child td{{border-bottom:none}}
.grp{{text-align:center !important;border-bottom:1px solid var(--bd)}}thead tr:nth-child(2) th:first-child{{text-align:right}}
.px{{background:rgba(79,156,255,.06)}}th.px{{background:#0d1726}}th.grp.px{{color:var(--ac)}}
.acct,.camp{{cursor:pointer}}.acct:hover,.camp:hover{{background:rgba(79,156,255,.06)}}.ca{{display:inline-block;width:14px;color:var(--mu)}}
.det{{display:none}}.det.on{{display:table-row}}.det>td{{background:var(--p2);padding:0 0 0 16px}}.sub th{{background:#0c121c}}
.tag{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600}}.tag.r{{background:rgba(255,92,114,.15);color:var(--r)}}.tag.a{{background:rgba(255,191,71,.15);color:var(--a)}}.tag.g{{background:rgba(55,211,154,.15);color:var(--g)}}.tag.m{{background:rgba(142,160,184,.15);color:var(--mu)}}
.cpl-g,.lead-g{{color:var(--g);font-weight:700}}.cpl-a,.lead-a{{color:var(--a);font-weight:700}}.cpl-r,.lead-r{{color:var(--r);font-weight:700}}
.hint{{color:var(--mu);font-size:12px}}.callout{{background:var(--panel);border:1px solid var(--bd);border-left:3px solid var(--ac);border-radius:10px;padding:10px 14px;margin:6px 0 14px;color:var(--mu);font-size:13px}}.callout b{{color:var(--tx)}}
.lg{{display:flex;gap:14px;color:var(--mu);font-size:12px;margin:8px 0 4px;flex-wrap:wrap}}.lg b{{color:var(--tx)}}.dot{{width:10px;height:10px;border-radius:50%;display:inline-block;margin-right:5px}}
.dr{{display:flex;gap:8px;align-items:center;margin:12px 0;flex-wrap:wrap}}.dr select,.dr input{{background:var(--p2);border:1px solid var(--bd);color:var(--tx);border-radius:8px;padding:6px 9px}}.dr .lbl{{color:var(--mu);font-size:12px}}.btn{{background:var(--ac);color:#04101f;border:none;border-radius:8px;padding:6px 12px;font-weight:700;cursor:pointer}}
.ts input{{background:var(--p2);border:1px solid var(--bd);color:var(--tx);border-radius:6px;padding:5px 8px}}
.v{{display:none}}.v.on{{display:block}}
{extra_css}
</style></head><body>
<nav class="nav"><span class="br"><img src="/logo.svg" alt="" width="22" height="22" style="vertical-align:-5px;margin-right:6px">Centiads <span style="color:var(--mu);font-weight:400;font-size:12px">by NetUs</span></span>{nav}</nav>
<div class="wrap">{body}</div>
<script>
function t(id){{event.stopPropagation();document.getElementById(id).classList.toggle('on');
 var c=document.getElementById('c-'+id);if(c)c.textContent=c.textContent=='▸'?'▾':'▸';}}
{extra_js}
</script></body></html>"""


STATIC = {"/favicon.ico": ("favicon.ico", "image/x-icon"), "/logo.svg": ("logo.svg", "image/svg+xml"),
          "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"), "/logo-512.png": ("logo-512.png", "image/png")}


class Handler(BaseHTTPRequestHandler):
    """Todo requiere sesión salvo /login y /api/ingest (este último con clave x-centiads-key)."""

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", headers=()):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str), "application/json; charset=utf-8")

    def _redirect(self, to, headers=()):
        self._send(303, b"", headers=(("Location", to),) + tuple(headers))

    def _body(self, limit=webapp.MAX_UPLOAD + 1024 * 1024):
        n = int(self.headers.get("Content-Length", "0"))
        if n > limit:
            raise ValueError("Solicitud demasiado grande")
        return self.rfile.read(n)

    def _user(self, path):
        email = webapp.read_session(self.headers)
        if email:
            return email
        if path.startswith("/api/") or path.startswith("/banca-img/"):
            self._json({"error": "sesión requerida"}, 401)
        else:
            self._redirect("/login?next=" + urllib.parse.quote(self.path))
        return None

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/login":
            return self._send(200, webapp.login_page(q.get("next", ["/"])[0], "err" in q))
        if u.path == "/healthz":
            return self._send(200, b"ok", "text/plain")
        if u.path in STATIC:
            f, ctype = STATIC[u.path]
            return self._send(200, (Path(__file__).parent / "static" / f).read_bytes(), ctype,
                              (("Cache-Control", "public, max-age=604800"),))
        email = self._user(u.path)
        if not email:
            return
        try:
            if u.path in ("/", "/index.html"):
                tab = q.get("tab", ["ads"])[0]
                if tab != "ghl":  # las pestañas viejas Clientes/NetUs se quitaron: todo vive en Control de Ads
                    return self._redirect("/app")
                args = (q.get("preset", ["last_7d"])[0], (q.get("since", [""])[0] or None),
                        (q.get("until", [""])[0] or None))
                return self._send(200, build_page(tab, *args))
            if u.path == "/app":
                return self._send(200, webapp.app_page(html.escape(email), PAGE, ads_view))
            con = connect()
            try:
                if u.path.startswith("/banca-img/"):
                    img = webapp.banca_image(con, u.path[len("/banca-img/"):])
                    if not img:
                        return self._send(404, b"no encontrado", "text/plain")
                    return self._send(200, img[0], img[1], (("Cache-Control", "private, max-age=86400"),))
                if u.path == "/api/accounts":
                    return self._json(webapp.api_accounts(con))
                if u.path == "/api/payload":
                    r = webapp.api_payload(con, q.get("acct", [""])[0])
                    return self._json(r) if r else self._json({"error": "cuenta no encontrada"}, 404)
                if u.path == "/api/banca":
                    return self._json(webapp.api_banca_list(con, q.get("acct", [""])[0]))
            finally:
                con.close()
            self._send(404, b"no encontrado", "text/plain")
        except Exception as e:  # noqa
            self._send(500, f"Error: {e}", "text/plain; charset=utf-8")

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        try:
            if u.path == "/login":
                d = urllib.parse.parse_qs(self._body(64 * 1024).decode("utf-8"))
                email, pw = d.get("email", [""])[0].strip().lower(), d.get("password", [""])[0]
                nxt = d.get("next", ["/"])[0]
                nxt = nxt if nxt.startswith("/") and not nxt.startswith("//") else "/"
                con = connect()
                try:
                    ok = webapp.login(con, email, pw)
                finally:
                    con.close()
                if not ok:
                    time.sleep(1)
                    return self._redirect("/login?err=1&next=" + urllib.parse.quote(nxt))
                return self._redirect(nxt, (("Set-Cookie", webapp.make_cookie(email)),))
            if u.path == "/logout":
                return self._redirect("/login", (("Set-Cookie", f"{webapp.COOKIE}=; Path=/; Max-Age=0"),))
            if u.path == "/api/ingest":
                if not webapp.ingest_ok(self.headers):
                    return self._json({"error": "unauthorized"}, 401)
                body = self._body(50 * 1024 * 1024)
                con = connect()
                try:
                    return self._json(webapp.api_ingest(con, body))
                finally:
                    con.close()
            email = self._user(u.path)
            if not email:
                return
            body = self._body()
            con = connect()
            try:
                if u.path == "/api/banca":
                    return self._json(webapp.api_banca_create(con, email, self.headers, body))
                m = re.fullmatch(r"/api/banca/([0-9a-f-]{36})/meta", u.path)
                if m:
                    import meta_publish
                    return self._json(meta_publish.publish(con, m.group(1), json.loads(body or b"{}").get("mode")))
                m = re.fullmatch(r"/api/banca/([0-9a-f-]{36})/status", u.path)
                if m:
                    return self._json(webapp.api_banca_status(con, m.group(1), body))
                if u.path == "/save-ghl":
                    return self._save_ghl(con, body)
            finally:
                con.close()
            self._send(404, b"no encontrado", "text/plain")
        except ValueError as e:
            self._json({"error": str(e)}, 400)
        except Exception as e:  # noqa
            self._json({"error": str(e)}, 500)

    def _save_ghl(self, con, body):
        data = urllib.parse.parse_qs(body.decode("utf-8"))
        acct = (data.get("acct", [""])[0]).strip()
        name = (data.get("name", [""])[0]).strip()
        loc = (data.get("loc", [""])[0]).strip()
        pit = (data.get("pit", [""])[0]).strip()
        utm = (data.get("utm", ["utm_campaign"])[0]).strip() or "utm_campaign"
        if acct:
            con.run("set search_path to cockpit, public")
            con.run("""update clients set name = coalesce(nullif(:name, ''), name),
                ghl_location_id = :loc, ghl_utm_field = :utm,
                ghl_pit = coalesce(nullif(:pit, ''), ghl_pit), updated_at = now()
                where meta_ad_account_id = :acct""",
                name=name, loc=(loc or None), utm=utm, pit=pit, acct=acct)
            # el mismo PIT/location alimenta la actualización diaria (sync_config)
            r = con.run("select value from cockpit.app_settings where key = 'sync_config'")
            if r and (loc or pit):
                cfg = json.loads(r[0][0])
                for c in cfg["clients"]:
                    if acct in c["meta"]:
                        if loc:
                            c["loc"] = loc
                        if pit:
                            c["pit"] = pit
                con.run("update cockpit.app_settings set value = :v where key = 'sync_config'", v=json.dumps(cfg))
        self._redirect("/?tab=ghl")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    load_env()
    _con = connect()
    try:
        webapp.load_settings(_con)
    finally:
        _con.close()
    port = int(os.environ.get("PORT", "8080"))
    print(f"NetUs Ads Cockpit en http://0.0.0.0:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
