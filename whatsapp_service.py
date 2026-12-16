"""Envio centralizado de mídias via Evolution API, com JPEG validado e diagnóstico de miniatura."""
import asyncio
import base64
import html
import hashlib
from threading import Lock
from io import BytesIO
import logging
import os
import re
import requests
from dotenv import load_dotenv

from ml_social import build_ml_image_url
import whatsapp_groups as wg
from urllib.parse import quote

try:
    from PIL import Image, ImageOps, ImageEnhance

    PIL_AVAILABLE = True
except ImportError:
    Image = None
    PIL_AVAILABLE = False

load_dotenv()

logger = logging.getLogger(__name__)

EVOLUTION_API_URL = os.environ.get("EVOLUTION_API_URL", "http://localhost:8080").rstrip(
    "/"
)
EVOLUTION_API_KEY = os.environ.get("EVOLUTION_API_KEY", "")
EVOLUTION_INSTANCE = os.environ.get("EVOLUTION_INSTANCE", "chip_01")

WHATSAPP_GROUP_PRINCIPAL = os.environ.get(
    "WHATSAPP_GROUP_PRINCIPAL", "120363421300618666@g.us"
)
WHATSAPP_GROUP_PARCERIA = os.environ.get(
    "WHATSAPP_GROUP_PARCERIA", "556596440424-1585878265@g.us"
)


def convert_html_to_whatsapp(text: str) -> str:
    if not text:
        return ""
    text = html.unescape(html.unescape(text))
    text = re.sub(
        r"<(?:b|strong)>\s*(.*?)\s*</(?:b|strong)>", r"*\1*", text, flags=re.DOTALL
    )
    text = re.sub(r"<(?:i|em)>\s*(.*?)\s*</(?:i|em)>", r"_\1_", text, flags=re.DOTALL)
    text = re.sub(
        r"<(?:s|strike|del)>\s*(.*?)\s*</(?:s|strike|del)>",
        r"~\1~",
        text,
        flags=re.DOTALL,
    )
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text)


def _prepare_image_hd(raw_bytes: bytes) -> str:
    """Normaliza para JPEG RGB real; nunca rotula bytes inválidos como JPEG."""
    if not PIL_AVAILABLE:
        raise RuntimeError("Pillow não instalado: pip install Pillow")
    with Image.open(BytesIO(raw_bytes)) as source:
        img = ImageOps.exif_transpose(source)
        img.load()
        if img.mode in ("RGBA", "LA") or "transparency" in img.info:
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, "white")
            bg.paste(rgba, mask=rgba.getchannel("A"))
            img = bg
        else:
            img = img.convert("RGB")
        # Meta experimental em bytes reais, não no tamanho do Base64.
        target = 100_000
        original_size = img.size
        original_side = max(original_size)
        start = min(1600, max(1200, original_side))
        sides = sorted({start, *[n for n in (1400, 1600) if n > start]})
        jpeg = b""
        attempts = 0
        for side in sides:
            scale = side / original_side
            size = tuple(max(1, round(n * scale)) for n in original_size)
            frame = img if size == original_size else img.resize(size, Image.Resampling.LANCZOS)
            if scale > 1:
                frame = ImageEnhance.Sharpness(frame).enhance(1.2)
            for optimize in (True, False):
                out = BytesIO()
                frame.save(out, format="JPEG", quality=98, optimize=optimize,
                           progressive=False, subsampling=0, dpi=(72, 72))
                candidate = out.getvalue()
                attempts += 1
                if len(candidate) > len(jpeg):
                    jpeg = candidate
                if len(jpeg) >= target:
                    break
            if len(jpeg) >= target:
                break
        logger.info("JPEG preparado: original=%sx%s bytes=%s final=%s tentativas=%s meta=%s",
                    *original_size, len(raw_bytes), len(jpeg), attempts, len(jpeg) >= target)
        if len(jpeg) < target:
            logger.warning("JPEG abaixo da meta experimental de 100 kB; enviando imagem válida sem preenchimento artificial")
    with Image.open(BytesIO(jpeg)) as check:
        check.load()
        if check.format != "JPEG" or check.mode != "RGB":
            raise ValueError("JPEG normalizado inválido")
    return base64.b64encode(jpeg).decode("ascii")


_LAST_MEDIA_CACHE = ("", "")
_MEDIA_CACHE_LOCK = Lock()


def _image_payload(clean_media_url: str, media_url: str) -> str:
    global _LAST_MEDIA_CACHE
    with _MEDIA_CACHE_LOCK:
        cached_url, cached_b64 = _LAST_MEDIA_CACHE
        if cached_url == clean_media_url and cached_b64:
            return cached_b64
    urls = [clean_media_url]
    if "-F.jpg" in clean_media_url:
        urls.append(clean_media_url.replace("-F.jpg", "-O.jpg"))
    if media_url not in urls:
        urls.append(media_url)
    for url in urls:
        try:
            response = requests.get(url, headers={"Accept": "image/*"}, timeout=25)
            response.raise_for_status()
            result = _prepare_image_hd(response.content)
            with _MEDIA_CACHE_LOCK:
                _LAST_MEDIA_CACHE = (clean_media_url, result)
            return result
        except Exception as exc:
            logger.warning("Falha ao obter/normalizar imagem (%s)", type(exc).__name__)
    return ""


def _find_image_message(value):
    # Alguns retornos encapsulam a mensagem em um wrapper.
    if not isinstance(value, dict):
        return None
    candidate = value.get("imageMessage")
    if isinstance(candidate, dict):
        return candidate
    for key in ("message", "data", "viewOnceMessage", "viewOnceMessageV2",
                "ephemeralMessage", "documentWithCaptionMessage"):
        found = _find_image_message(value.get(key))
        if found is not None:
            return found
    return None


def _log_image_result(response, group_id, jpeg_b64):
    # Resposta HTTP aceita não é prova de entrega ao destinatário.
    raw = base64.b64decode(jpeg_b64)
    with Image.open(BytesIO(raw)) as img:
        width, height = img.size
    digest = hashlib.sha256(raw).hexdigest()[:16]
    try:
        body = response.json()
    except ValueError:
        body = None
    meta = _find_image_message(body)
    if meta is None:
        logger.warning("Imagem aceita HTTP=%s grupo=%s SHA=%s JPEG=%sx%s bytes=%s | imageMessage ausente no retorno",
                       response.status_code, group_id, digest, width, height, len(raw))
        return
    thumb = meta.get("jpegThumbnail")
    if isinstance(thumb, dict):
        thumb = thumb.get("data")
    has_thumb = bool(thumb)
    thumb_bytes = None
    if isinstance(thumb, list):
        thumb_bytes = len(thumb)
    elif isinstance(thumb, str):
        try:
            thumb_bytes = len(base64.b64decode(thumb, validate=True))
        except (ValueError, TypeError):
            pass
    elif isinstance(thumb, bytes):
        thumb_bytes = len(thumb)
    log = logger.info if has_thumb and meta.get("width") and meta.get("height") else logger.warning
    log("Imagem aceita HTTP=%s grupo=%s SHA=%s JPEG=%sx%s bytes=%s | API=%sx%s Thumbnail=%s thumbnail_bytes=%s",
        response.status_code, group_id, digest, width, height, len(raw),
        meta.get("width"), meta.get("height"), has_thumb, thumb_bytes)


def send_whatsapp_message(
    group_id: str,
    message: str,
    media_url: str | None = None,
    media_type: str = "image",
    instance: str | None = None,
) -> bool:
    if not EVOLUTION_API_URL or not EVOLUTION_API_KEY:
        logger.error("❌ Credenciais da Evolution API não configuradas no .env.")
        return False

    instance_path = quote(instance or wg.active_instance(), safe="")
    final_message = convert_html_to_whatsapp(message)
    is_video = (media_type == "video") or (media_url and ".mp4" in media_url.lower())
    headers = {"apikey": EVOLUTION_API_KEY}

    try:
        if media_url:
            clean_media_url = build_ml_image_url(media_url) or media_url
            url_api = f"{EVOLUTION_API_URL}/message/sendMedia/{instance_path}"

            if not is_video:
                jpeg_b64 = _image_payload(clean_media_url, media_url)
                if jpeg_b64:
                    json_payload = {
                        "number": group_id,
                        "mediatype": "image",
                        "mimetype": "image/jpeg",
                        "caption": final_message,
                        "media": jpeg_b64,
                        "fileName": "oferta.jpg",
                    }
                    try:
                        res = requests.post(url_api, json=json_payload,
                                            headers=headers, timeout=45)
                    except requests.RequestException as exc:
                        # Resultado incerto: não reenviar automaticamente.
                        logger.error("Envio de imagem indeterminado (%s); sem reenvio nesta chamada", type(exc).__name__)
                        return False
                    if res.status_code in (200, 201):
                        try:
                            _log_image_result(res, group_id, jpeg_b64)
                        except Exception as exc:
                            logger.warning("Imagem aceita, diagnóstico indisponível: %s", type(exc).__name__)
                        return True
                    logger.error("Envio de imagem recusado: HTTP %s", res.status_code)
                    # Em erro de servidor, o envio pode ter ocorrido.
                    if res.status_code >= 500:
                        return False
                logger.warning("Imagem indisponível ou recusada; usando fallback textual")
            else:
                try:
                    dl_headers = {"User-Agent": "Mozilla/5.0"}
                    media_resp = requests.get(
                        clean_media_url, headers=dl_headers, timeout=30
                    )
                    if media_resp.status_code == 200:
                        files = {
                            "file": (
                                "oferta_video.mp4",
                                media_resp.content,
                                "video/mp4",
                            )
                        }
                        data = {
                            "number": group_id,
                            "mediatype": "video",
                            "caption": final_message,
                            "fileName": "oferta_video.mp4",
                        }
                        res = requests.post(
                            url_api, data=data, files=files, headers=headers, timeout=60
                        )
                        if res.status_code in [200, 201]:
                            logger.info(
                                f"✅ Vídeo enviado com sucesso para ({group_id})"
                            )
                            return True
                except Exception as e_vid:
                    logger.warning(f"⚠️ Erro ao enviar vídeo: {e_vid}")

        url_api = f"{EVOLUTION_API_URL}/message/sendText/{instance_path}"
        payload = {"number": group_id, "text": final_message, "delay": 1200}
        headers["Content-Type"] = "application/json"
        response = requests.post(url_api, json=payload, headers=headers, timeout=15)

        if response.status_code in [200, 201]:
            logger.info(f"✅ Texto enviado com sucesso para o WhatsApp ({group_id})")
            return True
        else:
            logger.error(f"❌ Erro ao enviar texto para o WhatsApp: {response.text}")
            return False
    except Exception as e:
        logger.error(f"❌ Exceção ao enviar mensagem para o WhatsApp: {e}")
        return False


async def send_whatsapp_offer(
    group_id: str,
    message: str,
    media_url: str | None = None,
    media_type: str = "image",
    instance: str | None = None,
) -> bool:
    return await asyncio.to_thread(
        send_whatsapp_message, group_id, message, media_url, media_type, instance
    )


async def dispatch_registered(target, message, media_url=None, media_type="image"):
    """Preserva semântica legada: oferta aceita em ao menos um grupo."""
    destinations = await asyncio.to_thread(wg.production, target)
    results = []
    for i, group in enumerate(destinations):
        if i:
            await asyncio.sleep(6)
        ok = await send_whatsapp_offer(group['jid'], message, media_url, media_type, group['instance'])
        results.append(ok)
        logger.info("Disparo cadastrado: grupo=%s resultado=%s", group['name'], ok)
    if not destinations:
        logger.warning("Nenhum destino de produção ativo para %s", target)
    return results
