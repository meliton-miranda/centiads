"""Publicar un diseño de la banca en Meta Ads (botones "Guardar como borrador" y "Publicar" de Centiads).

  borrador → crea el anuncio en Meta PAUSADO (no gasta).
  publicar → lo crea ACTIVO, o activa el borrador que ya se había subido.

Toma como plantilla el anuncio más reciente de la campaña destino (prefiere uno activo): mismo conjunto de
anuncios, página, Instagram, link (con sus UTM) y botón; cambia imagen, texto, titular y utm_content (= nombre
del anuncio, para que Control de Ads lo empate con el CRM). El token vive en app_settings sync_config y
necesita el permiso ads_management además de ads_read.
"""
import base64
import json
import re
import urllib.error
import urllib.parse as up
import urllib.request

GRAPH = "https://graph.facebook.com/v21.0"
AD_FIELDS = ("name,status,effective_status,adset_id,created_time,"
             "creative{object_story_spec,asset_feed_spec,url_tags}")


# Botones de Meta que se ofrecen en la banca (valor de la API → texto en Meta en español)
CTAS = {
    "REQUEST_TIME": "Solicitar cita", "SEE_DETAILS": "Ver detalles", "LEARN_MORE": "Más información",
    "GET_QUOTE": "Solicitar cotización", "SIGN_UP": "Registrarte", "CONTACT_US": "Contactarnos",
    "APPLY_NOW": "Enviar solicitud", "BOOK_TRAVEL": "Reservar", "SUBSCRIBE": "Suscribirte",
    "GET_OFFER": "Obtener oferta", "DOWNLOAD": "Descargar", "SHOP_NOW": "Comprar",
}


class MetaError(ValueError):
    pass


def _token(con):
    r = con.run("select value from cockpit.app_settings where key = 'sync_config'")
    tok = r and json.loads(r[0][0]).get("meta_token")
    if not tok:
        raise MetaError("Centiads no tiene token de Meta configurado.")
    return tok


def _call(method, path, tok, params=None):
    params = dict(params or {}, access_token=tok)
    data = up.urlencode({k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in params.items()})
    url = f"{GRAPH}/{path}"
    req = (urllib.request.Request(url, data=data.encode(), method="POST") if method == "POST"
           else urllib.request.Request(f"{url}?{data}"))
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read()).get("error", {})
        except Exception:  # noqa: BLE001
            err = {}
        msg = err.get("error_user_msg") or err.get("message") or f"HTTP {e.code}"
        if err.get("code") in (10, 200, 294) or "ads_management" in msg or "permission" in msg.lower():
            raise MetaError("El token de Centiads no tiene permiso para crear anuncios: falta ads_management "
                            "en la app Centiads (Meta Developers). Detalle: " + msg)
        raise MetaError("Meta respondió: " + msg)


def _meta_account(con, campaign_id):
    r = con.run("select account_id from cockpit.centiads_meta_ads where campaign_id = :c limit 1", c=campaign_id)
    if not r or not re.fullmatch(r"\d+", str(r[0][0])):
        raise MetaError("Esta campaña no está en una cuenta de Meta a la que Centiads tenga acceso por API.")
    return str(r[0][0])


def _template(tok, campaign_id):
    """Anuncio base: el de mejor estado (activo > pausado) y más reciente que tenga link de destino."""
    ads = _call("GET", f"{campaign_id}/ads", tok, {"fields": AD_FIELDS, "limit": 100}).get("data", [])
    if not ads:
        raise MetaError("La campaña destino no tiene ningún anuncio para tomar como base (página, link y conjunto).")
    rank = {"ACTIVE": 0, "PAUSED": 1, "ADSET_PAUSED": 1, "CAMPAIGN_PAUSED": 2}
    ads.sort(key=lambda a: a.get("created_time") or "", reverse=True)
    ads.sort(key=lambda a: rank.get(a.get("effective_status"), 3))
    for a in ads:
        try:
            return a, _link_parts(a.get("creative") or {})
        except MetaError:
            continue
    raise MetaError("Ningún anuncio de esta campaña tiene link de destino (parecen publicaciones promocionadas o de "
                    "interacción); para publicar desde la banca elige una campaña con anuncios que lleven a una página.")


def _link_parts(cr):
    """(link, cta, mensaje, titular, caption) del creativo base, sin importar su formato."""
    oss = cr.get("object_story_spec") or {}
    ld, vd, afs = oss.get("link_data") or {}, oss.get("video_data") or {}, cr.get("asset_feed_spec") or {}
    cta = ld.get("call_to_action") or vd.get("call_to_action") or {}
    link = ld.get("link") or (cta.get("value") or {}).get("link")
    if not link and afs.get("link_urls"):
        link = afs["link_urls"][0].get("website_url")
    if not cta and afs.get("call_to_action_types"):
        cta = {"type": afs["call_to_action_types"][0]}
    msg = ld.get("message") or vd.get("message") or ((afs.get("bodies") or [{}])[0].get("text"))
    title = ld.get("name") or vd.get("title") or ((afs.get("titles") or [{}])[0].get("text"))
    msg_types = ("MESSAGE_PAGE", "WHATSAPP_MESSAGE", "INSTAGRAM_MESSAGE", "SEND_MESSAGE", "MESSAGE_US")
    if (vd.get("page_welcome_message") or ld.get("page_welcome_message") or cta.get("type") in msg_types
            or re.search(r"(m\.me|wa\.me|api\.whatsapp)", link or "")):
        raise MetaError("anuncio de mensajes")
    if not link or not oss.get("page_id"):
        raise MetaError("sin link")
    cta = {"type": cta.get("type") or "LEARN_MORE", "value": {"link": link}}
    return oss, link, cta, msg, title, ld.get("caption")


def _url_tags(tags, ad_name):
    content = re.sub(r"[^0-9A-Za-z_-]+", "-", ad_name).strip("-")[:80] or "ad"
    if not tags:
        return f"utm_content={content}"
    parts = [p for p in tags.split("&") if p and not p.startswith("utm_content=")]
    return "&".join(parts + [f"utm_content={content}"])


def publish(con, item_id, mode):
    """mode: 'borrador' (pausado) o 'publicar' (activo). Regresa lo que pasó para mostrarlo."""
    if mode not in ("borrador", "publicar"):
        raise ValueError("Acción inválida")
    r = con.run("""select account_id, campaign_id, name, headline, body, image, image_type, status, meta_ad_id, cta
                   from cockpit.centiads_banca where id = cast(:i as uuid)""", i=item_id)
    if not r:
        raise ValueError("No encontré ese diseño en la banca")
    _acct, camp, name, headline, body, image, itype, status, ad_id, cta_sel = r[0]
    if status == "publicado":
        raise ValueError("Este anuncio ya está publicado")
    if not camp:
        raise ValueError("El diseño no tiene campaña destino")
    tok = _token(con)
    act = _meta_account(con, camp)

    if ad_id:  # ya era borrador en Meta
        if mode == "borrador":
            raise ValueError("Ya está guardado como borrador en Meta")
        _call("POST", ad_id, tok, {"status": "ACTIVE"})
    else:
        base, (oss, link, cta, msg, title, caption) = _template(tok, camp)
        ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}.get(itype, "png")
        up_img = _call("POST", f"act_{act}/adimages", tok,
                       {"bytes": base64.b64encode(bytes(image)).decode(), "name": f"{name}.{ext}"})
        img_hash = next(iter(up_img.get("images", {}).values()), {}).get("hash")
        if not img_hash:
            raise MetaError("Meta no regresó la imagen subida.")
        if cta_sel in CTAS:
            cta = {"type": cta_sel, "value": {"link": link}}
        link_data = {"link": link, "image_hash": img_hash, "call_to_action": cta,
                     "message": body or msg or "", "name": headline or title or ""}
        if caption:
            link_data["caption"] = caption
        spec = {"page_id": oss["page_id"], "link_data": link_data}
        if oss.get("instagram_user_id"):
            spec["instagram_user_id"] = oss["instagram_user_id"]
        creative = _call("POST", f"act_{act}/adcreatives", tok, {
            "name": f"{name} · Centiads", "object_story_spec": spec,
            "contextual_multi_ads": {"enroll_status": "OPT_OUT"},  # "Anuncios multianunciante" desactivado
            "url_tags": _url_tags((base.get("creative") or {}).get("url_tags"), name)})
        ad = _call("POST", f"act_{act}/ads", tok, {
            "name": name, "adset_id": base["adset_id"], "creative": {"creative_id": creative["id"]},
            "status": "ACTIVE" if mode == "publicar" else "PAUSED"})
        ad_id = ad["id"]

    new_status = "publicado" if mode == "publicar" else "borrador"
    con.run("""update cockpit.centiads_banca set status = :s, meta_ad_id = :a, updated_at = now()
               where id = cast(:i as uuid)""", s=new_status, a=ad_id, i=item_id)

    info = _call("GET", ad_id, tok, {"fields": "effective_status,adset{name,effective_status},campaign{effective_status}"})
    aviso = None
    if mode == "publicar":
        if (info.get("campaign") or {}).get("effective_status") != "ACTIVE":
            aviso = "El anuncio quedó activo, pero la campaña está pausada: no tendrá entrega hasta activarla."
        elif (info.get("adset") or {}).get("effective_status") != "ACTIVE":
            aviso = "El anuncio quedó activo, pero su conjunto de anuncios está pausado: no tendrá entrega hasta activarlo."
    return {"ok": True, "status": new_status, "meta_ad_id": ad_id, "adset": (info.get("adset") or {}).get("name"),
            "aviso": aviso, "ads_manager": f"https://adsmanager.facebook.com/adsmanager/manage/ads?act={act}&selected_ad_ids={ad_id}"}
