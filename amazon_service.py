"""
Serviço completo da Amazon Brasil (Amazon Associados).
- Suporte total a amzn.to, a.co e link.amazon
- Consulta anônima sem reutilizar cookies de afiliado; bloqueios não são contornados
- Parser blindado de preço compra única + 'Programe e Poupe' (Subscribe & Save)
- Expansão automática de variações de tamanho para Fraldas (P / M / G / XG / XXG)
- Formatação De/Por + Programe e Poupe + % OFF e Multi-Variação
"""

import asyncio
import html
import json
import logging
import os
import re
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urljoin, urlparse
from time import monotonic
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import threading
from pathlib import Path
import requests
from dotenv import load_dotenv
from ai_copy_service import clean_product_title, prepend_ai_hook_to_message
from database import get_config

try:
    from curl_cffi import requests as cffi_requests

    CFFI_AVAILABLE = True
except ImportError:
    cffi_requests = None
    CFFI_AVAILABLE = False

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_AMAZON_TAG = "alinemoraeshe-20"
DEFAULT_MARKETPLACE_ID = "526970"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

AMAZON_URL_PATTERN = (
    r"https?://(?:[a-zA-Z0-9-]+\.)?"
    r"(?:amazon\.com\.br|amazon\.com|amzn\.to|a\.co|link\.amazon(?:\.com\.br)?)/[^\s<>\"'\)]+"
)

SHORTENER_DOMAINS = ("amzn.to", "a.co", "link.amazon")
DIAPER_SIZE_ORDER = ["RN", "P", "M", "G", "XG", "XXG", "XXXG"]


def get_partner_tag() -> str:
    return (
        (os.environ.get("AMAZON_PARTNER_TAG") or DEFAULT_AMAZON_TAG)
        .strip()
        .strip("'\"")
    )


def get_user_agent() -> str:
    return (
        (os.environ.get("AMAZON_USER_AGENT") or DEFAULT_USER_AGENT).strip().strip("'\"")
    )


def _build_amazon_headers(with_cookie: bool = False) -> dict:
    ua = get_user_agent()
    m_ver = re.search(r"Chrome/(\d+)", ua)
    chrome_ver = m_ver.group(1) if m_ver else "131"

    headers = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept-Encoding": "gzip, deflate, br",
        "sec-ch-ua": f'"Not:A-Brand";v="8", "Chromium";v="{chrome_ver}", "Google Chrome";v="{chrome_ver}"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Upgrade-Insecure-Requests": "1",
    }
    if with_cookie:
        raise ValueError("Cookie de afiliado exclusivo do SiteStripe")
    return headers


def _classify_amazon_access_page(html_text: str) -> str | None:
    """Distingue confirmação simples de outros desafios de acesso."""
    if not html_text:
        return None
    # Defesa em profundidade: se houver mojibake típico UTF-8→Latin-1
    # (a Amazon às vezes devolve 503 sem charset no Content-Type),
    # tenta re-decodificar antes de classificar.
    if any(
        seq in html_text for seq in ("Ã£", "Ã¡", "Ã©", "Ã­", "Ã³", "Ãº", "Ã§", "Ãµ")
    ):
        try:
            html_text = html_text.encode("latin-1", errors="strict").decode(
                "utf-8", errors="strict"
            )
        except (UnicodeDecodeError, UnicodeEncodeError):
            pass
    low = html.unescape(html_text).casefold()
    normalized = unicodedata.normalize("NFKD", low)
    normalized = "".join(c for c in normalized if not unicodedata.combining(c))
    if any(
        marker in normalized
        for marker in (
            "clique no botao abaixo para continuar comprando",
            "click the button below to continue shopping",
        )
    ):
        return "confirmacao"
    if (
        any(
            marker in normalized
            for marker in (
                "api-services-support@amazon.com",
                "enter the characters you see below",
                "digite os caracteres que voce ve abaixo",
            )
        )
        or re.search(r"<form[^>]+action=[\"'][^\"']*validatecaptcha", low)
        or re.search(r"<title[^>]*>\s*(robot check|captcha)\s*</title>", low)
    ):
        return "validacao"
    return None


def _ensure_utf8_text(response) -> None:
    """
    Força decodificação UTF-8 quando o corpo for realmente UTF-8.

    Páginas de erro/503 da Amazon frequentemente vêm sem charset no
    Content-Type, e requests cai em ISO-8859-1 (mojibake). Se o corpo
    decodifica limpo como UTF-8, fixamos o encoding para que
    response.text e _classify_amazon_access_page vejam o texto correto.
    """
    if not response.content:
        return
    if response.encoding and response.encoding.lower() in ("utf-8", "utf8"):
        return
    try:
        response.content.decode("utf-8")
    except UnicodeDecodeError:
        return
    response.encoding = "utf-8"


def _submit_continue_shopping(session, response, referer_url: str) -> bool:
    """
    Extrai o <form> do interstitial 'Continuar comprando' e submete na
    MESMA sessão (mesmos cookies). Após o submit, a sessão fica liberada
    e a URL original pode ser re-requisitada.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        logger.warning("Amazon: bs4 indisponível, não é possível resolver interstitial")
        return False

    try:
        _ensure_utf8_text(response)
        soup = BeautifulSoup(response.text, "html.parser")
        form = soup.find("form")
        if not form:
            logger.warning("Amazon: interstitial sem <form> — não resolvível")
            return False

        action = urljoin(str(response.url), form.get("action") or str(response.url))
        method = (form.get("method") or "GET").upper()

        fields: dict[str, str] = {}
        for inp in form.select("input[name]"):
            itype = (inp.get("type") or "text").lower()
            if itype in ("submit", "button", "reset", "file", "image"):
                continue
            fields[inp["name"]] = inp.get("value", "")

        headers = {
            "Referer": referer_url,
            "Accept-Language": "pt-BR,pt;q=0.9",
        }

        if method == "POST":
            session.post(
                action, data=fields, headers=headers, timeout=15, allow_redirects=True
            )
        else:
            session.get(
                action, params=fields, headers=headers, timeout=15, allow_redirects=True
            )

        logger.info(
            "Amazon: interstitial 'Continuar comprando' submetido | Método=%s | "
            "Action=%s | Campos=%s",
            method,
            urlparse(action).path,
            len(fields),
        )
        return True
    except Exception as exc:
        logger.warning(
            "Amazon: falha ao resolver interstitial | Tipo=%s | Erro=%s",
            type(exc).__name__,
            exc,
        )
        return False


def _save_amazon_access_diagnostic(response, target: str, classification: str):
    """Salva uma cópia inerte da estrutura e texto visível, sem tokens de formulário."""
    try:
        from bs4 import BeautifulSoup, Comment

        soup = BeautifulSoup(response.text, "html.parser")
        for tag in soup.find_all(
            [
                "script",
                "style",
                "link",
                "meta",
                "iframe",
                "object",
                "embed",
                "svg",
                "textarea",
                "template",
            ]
        ):
            tag.decompose()
        for comment in soup.find_all(string=lambda value: isinstance(value, Comment)):
            comment.extract()
        for tag in soup.find_all(True):
            tag.attrs = {}
        # Exibe somente texto e nomes de elementos, nunca HTML executável.
        structure = soup.prettify()
        path = Path(__file__).resolve().parent / "debug" / "amazon" / "access"
        path.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        output = path / f"access_{response.status_code}_{stamp}.html"
        details = (
            f"Caminho: {urlparse(response.url or target).path}\n"
            f"HTTP: {response.status_code}\n"
            f"Bytes: {len(response.content)}\n"
            f"Classificação: {classification}\n"
        )
        output.write_text(
            '<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'">'
            "<title>Diagnóstico Amazon</title></head><body>"
            "<h1>Resposta de verificação — cópia inerte</h1><pre>"
            + html.escape(details)
            + "</pre><h2>Estrutura sem atributos</h2><pre>"
            + html.escape(structure)
            + "</pre></body></html>",
            encoding="utf-8",
        )
        logger.info("Amazon: diagnóstico de acesso salvo | Arquivo=%s", output)
    except Exception as exc:
        logger.warning(
            "Amazon: não foi possível salvar diagnóstico | Tipo=%s", type(exc).__name__
        )


def _is_amazon_captcha_page(html_text: str) -> bool:
    """Compatibilidade: identifica qualquer página de verificação de acesso."""
    return _classify_amazon_access_page(html_text) is not None


# ==========================================================
# GERENCIAMENTO DE SESSÕES ANÔNIMAS
# ==========================================================

_AMAZON_ANON_LOCAL = threading.local()


def get_amazon_anon_session():
    """
    Retorna uma sessão HTTP anônima por thread.
    Usa curl_cffi (impersonate Chrome) para evitar bloqueios de TLS Fingerprint
    do CloudFront, que resultam em 503 sem página de interstitial.
    """
    session = getattr(_AMAZON_ANON_LOCAL, "session", None)

    if session is None:
        if CFFI_AVAILABLE:
            session = cffi_requests.Session(impersonate="chrome")
        else:
            session = requests.Session()

        session.trust_env = False
        _AMAZON_ANON_LOCAL.session = session

        logger.debug(
            "Amazon: sessão anônima criada (CFFI=%s) | Thread=%s",
            CFFI_AVAILABLE,
            threading.get_ident(),
        )

    return session


def close_amazon_anon_session():
    """
    Encerra a sessão anônima da thread atual.
    """

    session = getattr(
        _AMAZON_ANON_LOCAL,
        "session",
        None,
    )

    if session is not None:
        session.close()

        del _AMAZON_ANON_LOCAL.session

        logger.debug(
            "Amazon: sessão anônima encerrada | Thread=%s",
            threading.get_ident(),
        )


# ==========================================================
# CONTROLE GLOBAL DE DISPONIBILIDADE
# ==========================================================

_AMAZON_REQUEST_LOCK = threading.Lock()

_AMAZON_BLOCKED_UNTIL = 0.0
_AMAZON_BLOCK_REASON = ""
_AMAZON_MANUAL_REVIEW = False


class AmazonRequestBlocked(RuntimeError):
    """Consulta suspensa pelo controle de disponibilidade."""


def _get_retry_after_seconds(response) -> float:
    """
    Interpreta Retry-After em segundos ou data HTTP.
    """

    value = response.headers.get("Retry-After")

    if not value:
        return 0.0

    try:
        return max(0.0, float(value))

    except (TypeError, ValueError):
        pass

    try:
        retry_at = parsedate_to_datetime(value)

        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)

        now = datetime.now(timezone.utc)

        return max(
            0.0,
            (retry_at - now).total_seconds(),
        )

    except (TypeError, ValueError, OverflowError):
        return 0.0


def _suspend_amazon_requests(
    seconds: float,
    reason: str,
    manual_review: bool = False,
):
    global _AMAZON_BLOCKED_UNTIL
    global _AMAZON_BLOCK_REASON
    global _AMAZON_MANUAL_REVIEW

    _AMAZON_BLOCKED_UNTIL = max(
        _AMAZON_BLOCKED_UNTIL,
        monotonic() + seconds,
    )

    _AMAZON_BLOCK_REASON = reason

    if manual_review:
        _AMAZON_MANUAL_REVIEW = True

    logger.warning(
        "Amazon: consultas suspensas | " "Motivo=%s | Pausa=%.0fs | Revisão manual=%s",
        reason,
        seconds,
        _AMAZON_MANUAL_REVIEW,
    )


def _check_amazon_availability():
    if _AMAZON_MANUAL_REVIEW:
        raise AmazonRequestBlocked(
            "Amazon: coleta suspensa para revisão manual. "
            f"Motivo: {_AMAZON_BLOCK_REASON}"
        )

    remaining = _AMAZON_BLOCKED_UNTIL - monotonic()

    if remaining > 0:
        # A exceção será capturada no _build_amazon_offer_sync sem gerar traceback
        raise AmazonRequestBlocked(
            "Amazon: consultas temporariamente suspensas. "
            f"Motivo: {_AMAZON_BLOCK_REASON}. "
            f"Tempo restante: {remaining:.0f}s"
        )


def get_amazon_connection_status() -> dict:
    """
    Retorna o estado atual das consultas anônimas.
    """

    with _AMAZON_REQUEST_LOCK:
        remaining = max(
            0.0,
            _AMAZON_BLOCKED_UNTIL - monotonic(),
        )

        blocked = _AMAZON_MANUAL_REVIEW or remaining > 0

        return {
            "available": not blocked,
            "blocked": blocked,
            "reason": (_AMAZON_BLOCK_REASON if blocked else None),
            "remaining_seconds": round(remaining),
            "manual_review": _AMAZON_MANUAL_REVIEW,
        }


def amazon_anon_get(
    url: str,
    timeout: int = 15,
    retry_on_captcha: bool = False,
    suspend_on_503: bool = True,
):
    """
    Consulta anônima à Amazon Brasil.

    - Reutiliza a sessão da thread.
    - Não utiliza cookies de afiliado.
    - Valida os redirecionamentos.
    - Respeita restrições e indisponibilidade.
    - Tenta resolver o interstitial 'Continuar comprando' automaticamente.
    - Não tenta superar CAPTCHA real.
    """

    parsed = urlparse(url)

    if (
        parsed.scheme != "https"
        or parsed.hostname != "www.amazon.com.br"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        raise ValueError("URL Amazon Brasil inválida para consulta")

    with _AMAZON_REQUEST_LOCK:
        _check_amazon_availability()

        session = get_amazon_anon_session()
        session.trust_env = False

        target = url
        redirects = []
        interstitial_retries = 0
        MAX_INTERSTITIAL_RETRIES = 2

        try:
            for redirect_count in range(6):

                response = session.get(
                    target,
                    headers={
                        "Accept-Language": "pt-BR,pt;q=0.9",
                    },
                    timeout=timeout,
                    allow_redirects=False,
                )

                status = response.status_code

                retry_after = _get_retry_after_seconds(response)

                logger.debug(
                    "Amazon: resposta HTTP | " "Status=%s | Bytes=%s | Thread=%s",
                    status,
                    len(response.content),
                    threading.get_ident(),
                )

                # Corrige encoding antes de classificar (503 da Amazon sem charset)
                _ensure_utf8_text(response)

                # Classifica o documento antes do status: uma confirmação
                # pode ser entregue com HTTP 200 ou com um status de erro.
                access_page = _classify_amazon_access_page(response.text)
                logger.info(
                    "Amazon HTTP | Caminho=%s | Status=%s | Bytes=%s | "
                    "Verificação=%s | X-Cache=%s | POP=%s | Retry-After=%s",
                    urlparse(response.url or target).path,
                    status,
                    len(response.content),
                    access_page or "não detectada",
                    response.headers.get("X-Cache", "-"),
                    response.headers.get("X-Amz-Cf-Pop", "-"),
                    response.headers.get("Retry-After", "-"),
                )

                if access_page == "confirmacao":
                    # Interstitial suave: TENTAR resolver em vez de suspender.
                    if interstitial_retries < MAX_INTERSTITIAL_RETRIES:
                        interstitial_retries += 1
                        logger.info(
                            "Amazon: interstitial detectado | Tentativa %s/%s",
                            interstitial_retries,
                            MAX_INTERSTITIAL_RETRIES,
                        )
                        if _submit_continue_shopping(
                            session, response, referer_url=str(response.url)
                        ):
                            # Cookie de liberação já está na sessão; re-tenta o mesmo target.
                            continue
                        logger.warning(
                            "Amazon: interstitial não resolvível — suspendendo"
                        )
                    else:
                        logger.warning(
                            "Amazon: interstitial persistente após %s tentativas",
                            MAX_INTERSTITIAL_RETRIES,
                        )
                    _save_amazon_access_diagnostic(response, target, access_page)
                    _suspend_amazon_requests(
                        max(60, retry_after),
                        "Confirmação Continuar comprando (não resolvida)",
                        manual_review=False,
                    )
                    break

                if access_page == "validacao":
                    # CAPTCHA real: aqui sim precisa intervenção manual.
                    reason = "CAPTCHA ou validação de acesso"
                    minimum = {429: 1800, 503: 900}.get(status, 0)
                    _suspend_amazon_requests(
                        max(minimum, retry_after), reason, manual_review=True
                    )
                    _save_amazon_access_diagnostic(response, target, access_page)
                    break

                # Interrompe diante de restrições.
                if status == 403:
                    _suspend_amazon_requests(
                        retry_after,
                        "HTTP 403",
                        manual_review=True,
                    )
                    break

                if status == 429:
                    _suspend_amazon_requests(
                        max(1800, retry_after),
                        "HTTP 429",
                    )
                    break

                if status == 503:
                    if suspend_on_503:
                        _suspend_amazon_requests(
                            max(30, retry_after),
                            "HTTP 503 (CloudFront Block)",
                            manual_review=False,
                        )
                    break

                # Processa somente redirecionamentos reais.
                location = response.headers.get("Location")

                if status not in (301, 302, 303, 307, 308) or not location:
                    break

                if redirect_count >= 5:
                    raise requests.TooManyRedirects(
                        "Limite de redirecionamentos Amazon"
                    )

                next_url = urljoin(
                    response.url,
                    location,
                )

                destination = urlparse(next_url)

                if (
                    destination.scheme != "https"
                    or destination.hostname != "www.amazon.com.br"
                    or destination.username is not None
                    or destination.password is not None
                    or destination.port not in (None, 443)
                ):
                    raise ValueError(
                        "Redirecionamento Amazon " "fora do domínio permitido"
                    )

                destination_path = destination.path.casefold()

                if any(
                    marker in destination_path
                    for marker in (
                        "validatecaptcha",
                        "/captcha",
                        "/challenge",
                        "/ap/signin",
                    )
                ):
                    _suspend_amazon_requests(
                        0,
                        "Redirecionamento para validação",
                        manual_review=True,
                    )
                    break

                redirects.append(response)
                response.close()

                target = next_url

            response.history = redirects

            return response

        except requests.Timeout:
            _suspend_amazon_requests(
                60,
                "Timeout na comunicação",
            )
            raise

        except requests.ConnectionError:
            _suspend_amazon_requests(
                60,
                "Falha de conexão",
            )
            raise


def amazon_anon_json_get(
    url: str,
    *,
    params: dict | None = None,
    referer: str | None = None,
    timeout: int = 20,
):
    """
    Consulta JSON anônima na Amazon Brasil usando a sessão da thread.
    Não utiliza cookies de afiliado (exclusivos do SiteStripe) e não aciona
    suspensão global em falhas isoladas da API.
    """
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "www.amazon.com.br"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        raise ValueError("URL Amazon Brasil inválida para consulta JSON")

    with _AMAZON_REQUEST_LOCK:
        _check_amazon_availability()
        session = get_amazon_anon_session()
        session.trust_env = False
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "pt-BR,pt;q=0.9",
            "X-Requested-With": "XMLHttpRequest",
        }
        if not CFFI_AVAILABLE:
            headers["User-Agent"] = get_user_agent()
        if referer:
            headers["Referer"] = referer

        response = session.get(
            url,
            params=params,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
        _ensure_utf8_text(response)
        return response


def extract_asin(url: str) -> str | None:
    if not url:
        return None
    low = url.lower()
    if (
        any(short_dom in low for short_dom in SHORTENER_DOMAINS)
        and "/dp/" not in low
        and "/gp/" not in low
    ):
        return None

    patterns = [
        r"/(?:dp|gp/product|gp/aw/d|exec/obidos/asin|product)/([A-Z0-9]{10})(?:[/?&#]|$)",
        r"[?&]pd_rd_i=([A-Z0-9]{10})(?:[&#]|$)",
        r"/([B][A-Z0-9]{9})(?:[/?&#]|$)",
    ]
    for pat in patterns:
        m = re.search(pat, url, flags=re.IGNORECASE)
        if m:
            return m.group(1).upper()
    return None


def resolve_amazon_url(url: str) -> str:
    url = url.strip()
    low = url.lower()
    is_short = any(d in low for d in SHORTENER_DOMAINS)

    if not is_short and extract_asin(url):
        return url

    try:
        # Usa a sessão anônima da thread (compartilha cookies e TLS fingerprint)
        session = get_amazon_anon_session()
        resp = session.get(
            url,
            headers=_build_amazon_headers(with_cookie=False),
            allow_redirects=True,
            timeout=15,
        )
        final_url = str(resp.url)

        if any(d in final_url.lower() for d in SHORTENER_DOMAINS) and resp.text:
            m_canonical = re.search(
                r'https?://(?:www\.)?amazon\.com\.br/[^\s"\'<>]+', resp.text
            )
            if m_canonical:
                return html.unescape(m_canonical.group(0))

        return final_url
    except Exception as e:
        logger.warning(f"Erro ao expandir link da Amazon ({url}): {e}")
        return url


def build_tagged_long_url(
    url_or_asin: str, tag: str | None = None
) -> tuple[str, str | None]:
    partner_tag = tag or get_partner_tag()
    asin = extract_asin(url_or_asin)
    link_id = uuid.uuid4().hex

    if asin:
        long_url = (
            f"https://www.amazon.com.br/dp/{asin}"
            f"?pd_rd_i={asin}&linkCode=sl2&tag={partner_tag}&linkId={link_id}&ref_=as_li_ss_tl"
        )
        return long_url, asin

    parsed = urlparse(url_or_asin)
    base_clean = f"https://www.amazon.com.br{parsed.path}"
    long_url = (
        f"{base_clean}?linkCode=sl2&tag={partner_tag}&linkId={link_id}&ref_=as_li_ss_tl"
    )
    return long_url, None


def generate_sitestripe_short_link(long_tagged_url: str, tag: str | None = None) -> str:
    cookie = (os.environ.get("AMAZON_COOKIE") or "").strip().strip("'\"")
    partner_tag = tag or get_partner_tag()
    store_id = (os.environ.get("AMAZON_STORE_ID") or partner_tag).strip().strip("'\"")
    asin = extract_asin(long_tagged_url)

    if not cookie or not store_id:
        return (
            f"https://www.amazon.com.br/dp/{asin}?tag={partner_tag}"
            if asin
            else long_tagged_url
        )

    mkt_id = (os.environ.get("AMAZON_MARKETPLACE_ID") or DEFAULT_MARKETPLACE_ID).strip()

    api_url = (
        "https://www.amazon.com.br/associates/sitestripe/getShortUrl"
        f"?longUrl={quote(long_tagged_url, safe='')}"
        f"&marketplaceId={mkt_id}"
        f"&storeId={store_id}"
    )

    ua = get_user_agent()
    m_ver = re.search(r"Chrome/(\d+)", ua)
    chrome_ver = m_ver.group(1) if m_ver else "131"

    referer_url = (
        f"https://www.amazon.com.br/dp/{asin}" if asin else "https://www.amazon.com.br/"
    )

    headers = {
        "accept": "application/json, text/javascript, */*; q=0.01",
        "accept-language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        "apikey": "mude-me",
        "priority": "u=1, i",
        "referer": referer_url,
        "sec-ch-ua": f'"Not:A-Brand";v="8", "Chromium";v="{chrome_ver}", "Google Chrome";v="{chrome_ver}"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "user-agent": ua,
        "x-requested-with": "XMLHttpRequest",
        "cookie": cookie,
    }

    try:
        if CFFI_AVAILABLE:
            resp = cffi_requests.get(
                api_url,
                headers=headers,
                impersonate="chrome",
                timeout=12,
                allow_redirects=False,
            )
        else:
            resp = requests.get(
                api_url, headers=headers, timeout=12, allow_redirects=False
            )

        if "/ap/signin" in str(resp.url) or "/ap/signin" in resp.headers.get(
            "Location", ""
        ):
            logger.warning(
                "⚠️ SiteStripe redirecionou para login (/ap/signin): AMAZON_COOKIE expirado! Rode curl_amazon_to_env.py."
            )
        elif resp.status_code == 200:
            text_body = resp.text.strip()
            data = resp.json() if text_body.startswith("{") else {}
            short_url = data.get("shortUrl") or data.get("short_url") or data.get("url")
            if not short_url and ("amzn.to" in text_body or "link.amazon" in text_body):
                m_s = re.search(
                    r"https?://(?:amzn\.to|link\.amazon\.[a-z.]+|link\.amazon)/[A-Za-z0-9_-]+",
                    text_body,
                )
                if m_s:
                    short_url = m_s.group(0)

            if short_url and short_url.startswith("http"):
                return short_url.strip()
    except Exception as e:
        logger.warning(f"⚠️ Exceção no SiteStripe: {e}")

    if asin:
        return f"https://www.amazon.com.br/dp/{asin}?tag={partner_tag}"
    return long_tagged_url


def is_short_amazon_link(url: str | None) -> bool:
    if not url:
        return False
    low = url.lower()
    return any(d in low for d in SHORTENER_DOMAINS)


def _parse_brl_float(raw_str: str | None) -> float | None:
    if not raw_str:
        return None
    m = re.search(r"(\d{1,3}(?:\.\d{3})*,\d{2}|\d+\.\d{2}|\d+,\d{2})", raw_str)
    if not m:
        return None
    val_str = m.group(1)
    if "," in val_str:
        val_str = val_str.replace(".", "").replace(",", ".")
    try:
        return float(val_str)
    except Exception:
        return None


def _is_diaper_product(title: str | None) -> bool:
    if not title:
        return False
    return "fralda" in title.lower()


def _normalize_diaper_size(raw_text: str) -> str | None:
    if not raw_text:
        return None
    nfkd = unicodedata.normalize("NFKD", raw_text)
    clean = "".join(c for c in nfkd if not unicodedata.combining(c)).lower()

    if re.search(r"\b(?:xxxg|3xl)\b", clean):
        return "XXXG"
    if re.search(r"\b(?:xxg|2xl|xxl)\b", clean):
        return "XXG"
    if re.search(r"\b(?:sxg|xg|xl|eg)\b", clean):
        return "XG"
    if re.search(r"recem[\s-]*nascid|\brn\b|\bnb\b", clean):
        return "RN"
    if re.search(r"\b(?:tamanho\s+)?[gl]\b", clean):
        return "G"
    if re.search(r"\b(?:tamanho\s+)?m\b", clean):
        return "M"
    if re.search(r"\b(?:tamanho\s+)?[ps]\b", clean):
        return "P"
    return None


def _extract_diaper_sibling_asins(
    html_text: str, anchor_asin: str, anchor_units: int | None = None
) -> list[dict]:
    m = re.search(r'"dimensionValuesDisplayData"\s*:\s*(\{)', html_text)
    if not m:
        return []
    try:
        dim_map, _ = json.JSONDecoder().raw_decode(html_text, m.start(1))
    except Exception:
        return []

    if not isinstance(dim_map, dict) or len(dim_map) < 2:
        return []

    parsed_by_size: dict[str, list[dict]] = {}
    anchor_size: str | None = None
    anchor_parsed_units = anchor_units

    for asin_k, vals in dim_map.items():
        if not isinstance(vals, list) or not vals:
            continue
        joined = " ".join(str(v) for v in vals)
        size = _normalize_diaper_size(joined)
        if not size:
            continue

        units = None
        for v in vals:
            v_str = str(v).strip()
            if re.fullmatch(r"\d+(?:\.0+)?", v_str):
                u_val = int(float(v_str))
                if 2 <= u_val <= 2000:
                    units = u_val
                    break
        if units is None:
            m_u = re.search(r"\b(\d{2,4})\b", joined)
            if m_u:
                u_val = int(m_u.group(1))
                if 2 <= u_val <= 2000:
                    units = u_val

        entry = {"asin": asin_k.upper(), "size": size, "units": units or 0}
        parsed_by_size.setdefault(size, []).append(entry)

        if asin_k.upper() == anchor_asin.upper():
            anchor_size = size
            if units:
                anchor_parsed_units = units

    if len(parsed_by_size) < 2:
        return []

    prefer_max = True
    if anchor_size and anchor_size in parsed_by_size and anchor_parsed_units:
        max_anchor_u = max(e["units"] for e in parsed_by_size[anchor_size])
        if max_anchor_u > 0 and anchor_parsed_units < (max_anchor_u * 0.7):
            prefer_max = False

    selected: list[dict] = []
    for sz in DIAPER_SIZE_ORDER:
        entries = parsed_by_size.get(sz)
        if not entries:
            continue
        anchor_match = next(
            (e for e in entries if e["asin"] == anchor_asin.upper()), None
        )
        if anchor_match:
            selected.append(anchor_match)
            continue

        if prefer_max:
            best = max(entries, key=lambda e: e["units"])
        else:
            valid_u = [e for e in entries if e["units"] > 0]
            best = min(valid_u, key=lambda e: e["units"]) if valid_u else entries[0]
        selected.append(best)

    return selected


def extract_variant_and_units(title: str, price: float | None = None) -> dict:
    if not title:
        return {
            "size": None,
            "units": None,
            "unit_price": None,
            "unit_price_str": None,
            "label_short": "",
            "summary_line": "",
        }

    m_size = (
        re.search(
            r"\b(?:Tamanho|Tam\.?)\s*(RN|XXXG|XXG|XG|SXG|EG|P|M|G)\b",
            title,
            re.IGNORECASE,
        )
        or re.search(r"\b(RN|XXXG|XXG|XG|SXG)\b", title)
        or re.search(
            r"(?:Fralda|Care|Pampers|Huggies|MamyPoko|Pom\s*Pom|Babysec|Turma).*?\b(P|M|G)\b",
            title,
            re.IGNORECASE,
        )
    )
    size = m_size.group(1).upper() if m_size else None

    units = None
    unit_patterns = [
        r"\b(\d{2,4})\s*(?:unidades|unidade|unid\.?|un\.?|fraldas|tiras|tirinhas|cápsulas|capsulas|sachês|saches|lenços|lencos|peças|pecas)\b",
        r"\b(?:com|c/|kit|pack|leve)\s*(\d{2,4})\b",
    ]
    for pat in unit_patterns:
        m_u = re.search(pat, title, re.IGNORECASE)
        if m_u:
            val_u = int(m_u.group(1))
            if 2 <= val_u <= 2000:
                units = val_u
                break

    unit_price = (
        round(float(price) / units, 2) if (price and units and units > 1) else None
    )
    unit_price_str = f"{unit_price:.2f}".replace(".", ",") if unit_price else None

    if size and units:
        label_short = f"{size} com {units}"
    elif units:
        label_short = f"Com {units} un"
    elif size:
        label_short = f"Tam. {size}"
    else:
        label_short = ""

    if label_short and unit_price_str:
        summary_line = f"{label_short} ({unit_price_str} a unidade)"
    else:
        summary_line = label_short

    return {
        "size": size,
        "units": units,
        "unit_price": unit_price,
        "unit_price_str": unit_price_str,
        "label_short": label_short,
        "summary_line": summary_line,
    }


def scrape_amazon_product_html(html_text: str, asin: str | None = None) -> dict:
    title = None
    regular_price = None
    sns_price = None
    original_price = None
    discount_pct = None
    installments_text = None
    image_url = None

    # 1. Título (#productTitle ou meta title)
    m_title = re.search(
        r'<span[^>]*id=["\']productTitle["\'][^>]*>(.*?)</span>',
        html_text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if m_title:
        title = html.unescape(re.sub(r"<[^>]+>", "", m_title.group(1))).strip()
    if not title:
        m_meta_t = re.search(
            r'<meta[^>]*name=["\']title["\'][^>]*content=["\']([^"\']+)["\']', html_text
        )
        if m_meta_t:
            raw_t = html.unescape(m_meta_t.group(1))
            title = re.sub(
                r"\s*:\s*Amazon\.com\.br.*$", "", raw_t, flags=re.IGNORECASE
            ).strip()

    # 2. Preço "Programe e Poupe"
    sns_block = re.search(
        r'id=["\'](?:snsAccordionRowMiddle|snsAccordionRow|sns_feature_div|apex_offerDisplay_sns_desktop)["\'](.*?)(?:id=["\']newAccordionRow|$)',
        html_text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if sns_block:
        sns_chunk = sns_block.group(1)
        m_sns_p = (
            re.search(
                r'id=["\']sns-base-price["\'][^>]*>\s*R\$\s*([\d.,]+)',
                sns_chunk,
                re.IGNORECASE,
            )
            or re.search(
                r'data-csa-c-price-to-pay=["\']([\d.]+)["\']', sns_chunk, re.IGNORECASE
            )
            or re.search(
                r'<span[^>]*class=["\']a-offscreen["\'][^>]*>\s*R\$\s*([\d.,]+)\s*</span>',
                sns_chunk,
                re.IGNORECASE,
            )
        )
        if m_sns_p:
            sns_price = _parse_brl_float(m_sns_p.group(1))

    if sns_price is None and "programe e poupe" in html_text.lower():
        m_sns_alt = re.search(
            r'id=["\']sns-base-price["\'][^>]*>\s*R\$\s*([\d.,]+)',
            html_text,
            flags=re.IGNORECASE,
        )
        if m_sns_alt:
            sns_price = _parse_brl_float(m_sns_alt.group(1))

    # 3. Preço Compra Única
    core_block_match = re.search(
        r'id=["\'](?:newAccordionRow_0|corePriceDisplay_desktop_feature_div|corePrice_feature_div|apex_desktop|buybox)["\'](.*?)(?:<div[^>]*id=["\'](?:averageCustomerReviews|acBadge|climatePledge|zeitgeistBadge)|$)',
        html_text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    price_search_area = core_block_match.group(1) if core_block_match else html_text

    # 3a. Atributo oficial price-to-pay no buybox
    m_csa_price = re.search(
        r'data-csa-c-price-to-pay=["\']([\d.]+)["\']',
        price_search_area,
        flags=re.IGNORECASE,
    )
    if m_csa_price:
        try:
            regular_price = float(m_csa_price.group(1))
        except Exception:
            pass

    # 3b. Campo oculto oficial do buybox (imune a layouts de Black Friday / Pix)
    if regular_price is None:
        m_vis = re.search(
            r'name=["\']items\[0\.base\]\[customerVisiblePrice\]\[amount\]["\'][^>]*value=["\']([\d.]+)["\']',
            html_text,
            flags=re.IGNORECASE,
        )
        if m_vis:
            try:
                regular_price = float(m_vis.group(1))
            except Exception:
                pass

    # 3c. Container priceToPay (restrito ao próprio bloco, sem invadir basisPrice)
    if regular_price is None:
        m_pay_block = re.search(
            r'class=["\'][^"\']*(?:priceToPay|apexPriceToPay|apex-pricetopay-value)[^"\']*["\'][^>]*>(.{0,450}?</span>\s*</span>)',
            price_search_area,
            flags=re.DOTALL | re.IGNORECASE,
        )
        if m_pay_block:
            pay_chunk = m_pay_block.group(1)
            m_wf_pay = re.search(
                r'class=["\']a-price-whole["\'][^>]*>([\d.]+)(?:<span[^>]*>,</span>)?<.*?class=["\']a-price-fraction["\'][^>]*>(\d{2})<',
                pay_chunk,
                flags=re.DOTALL | re.IGNORECASE,
            )
            if m_wf_pay:
                regular_price = _parse_brl_float(
                    f"{m_wf_pay.group(1)},{m_wf_pay.group(2)}"
                )
            else:
                m_off_pay = re.search(
                    r'<span[^>]*class=["\']a-offscreen["\'][^>]*>\s*R\$\s*([\d.,]+)\s*</span>',
                    pay_chunk,
                    flags=re.IGNORECASE,
                )
                if m_off_pay:
                    regular_price = _parse_brl_float(m_off_pay.group(1))

    # 3d. Fallback final: primeiro a-price-whole/fraction no bloco de preço
    if regular_price is None:
        m_wf = re.search(
            r'class=["\']a-price-whole["\'][^>]*>([\d.]+)(?:<span[^>]*>,</span>)?<.*?class=["\']a-price-fraction["\'][^>]*>(\d{2})<',
            price_search_area,
            flags=re.DOTALL | re.IGNORECASE,
        )
        if m_wf:
            regular_price = _parse_brl_float(f"{m_wf.group(1)},{m_wf.group(2)}")

    has_sns = sns_price is not None and (
        regular_price is None or sns_price < regular_price
    )
    current_price = sns_price if has_sns else regular_price

    # 4. Preço Antigo Riscado
    m_orig = re.search(
        r'class=["\'][^"\']*basisPrice[^"\']*["\'].*?<span[^>]*class=["\']a-offscreen["\'][^>]*>\s*R\$\s*([\d.,]+)\s*</span>',
        price_search_area,
        flags=re.DOTALL | re.IGNORECASE,
    ) or re.search(
        r'data-a-strike=["\']true["\'].*?<span[^>]*class=["\']a-offscreen["\'][^>]*>\s*R\$\s*([\d.,]+)\s*</span>',
        price_search_area,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if m_orig:
        original_price = _parse_brl_float(m_orig.group(1))

    # 5. Porcentagem de Desconto
    m_disc = re.search(
        r'class=["\'][^"\']*savingsPercentage[^"\']*["\'][^>]*>\s*-?(\d+)%\s*<',
        price_search_area,
        flags=re.IGNORECASE,
    )
    if m_disc:
        discount_pct = int(m_disc.group(1))
    elif original_price and current_price and original_price > current_price:
        discount_pct = round(((original_price - current_price) / original_price) * 100)

    # 6. Parcelamento
    m_inst = re.search(
        r"(Em at[eé]\s+\d+x\s+(?:de\s+)?R\$\s*[\d.,]+\s*(?:sem juros|com juros)?)",
        html_text,
        flags=re.IGNORECASE,
    )
    if m_inst:
        installments_text = " ".join(html.unescape(m_inst.group(1)).split())

    # 7. Cupons resgatáveis da página do produto
    coupons = _extract_page_coupons(
        html_text=html_text,
        asin=asin,
        regular_price=regular_price,
        sns_price=sns_price,
    )
    # 8. Imagem Principal Isolada na Tag Oficial (#landingImage / #imgTagWrapperId)
    m_landing_tag = re.search(
        r'<img[^>]*\bid=["\'](?:landingImage|imgBlkFront|main-image)["\'][^>]*>',
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not m_landing_tag:
        m_wrapper = re.search(
            r'id=["\'](?:imgTagWrapperId|main-image-container)["\'][^>]*>(.*?)</div',
            html_text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if m_wrapper:
            m_landing_tag = re.search(
                r"<img[^>]+>", m_wrapper.group(1), flags=re.IGNORECASE | re.DOTALL
            )

    if m_landing_tag:
        img_tag_str = m_landing_tag.group(0)
        m_hires = re.search(
            r'data-old-hires=["\'](https://[^"\']+)["\']', img_tag_str, re.IGNORECASE
        )
        if m_hires and m_hires.group(1).strip():
            image_url = html.unescape(m_hires.group(1).strip())

        if not image_url:
            m_dyn = re.search(
                r'data-a-dynamic-image=["\']([^"\']+)["\']', img_tag_str, re.IGNORECASE
            )
            if m_dyn:
                try:
                    dyn_dict = json.loads(html.unescape(m_dyn.group(1)))
                    if isinstance(dyn_dict, dict) and dyn_dict:
                        image_url = max(
                            dyn_dict.keys(),
                            key=lambda k: (
                                (dyn_dict[k][0] * dyn_dict[k][1])
                                if isinstance(dyn_dict[k], list)
                                and len(dyn_dict[k]) >= 2
                                else 0
                            ),
                        )
                except Exception:
                    pass

        if not image_url:
            m_src = re.search(
                r'\bsrc=["\'](https://[^"\']+)["\']', img_tag_str, re.IGNORECASE
            )
            if m_src and "data:image" not in m_src.group(1):
                image_url = html.unescape(m_src.group(1).strip())

    if not image_url:
        m_hi_json = re.search(
            r'"hiRes"\s*:\s*"(https://m\.media-amazon\.com/images/I/[^"]+)"', html_text
        ) or re.search(
            r'"large"\s*:\s*"(https://m\.media-amazon\.com/images/I/[^"]+)"', html_text
        )
        if m_hi_json:
            image_url = m_hi_json.group(1)

    variant_info = extract_variant_and_units(title or "", current_price)

    # 9. Verificação de disponibilidade / estoque (isolada no buybox e #availability)
    is_available = False
    m_avail = re.search(
        r'id=["\']availability["\'][^>]*>(.*?)</div>',
        html_text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    avail_text = (
        html.unescape(re.sub(r"<[^>]+>", " ", m_avail.group(1))).strip().lower()
        if m_avail
        else ""
    )

    out_of_stock_phrases = (
        "não disponível",
        "nao disponivel",
        "atualmente indisponível",
        "indisponível no momento",
        "temporariamente fora de estoque",
        "sem estoque",
        "esgotado",
        "currently unavailable",
        "out of stock",
    )
    has_out_of_stock_div = bool(
        re.search(
            r'id=["\'](?:outOfStock|outOfStockBuyBox_feature_div)["\']',
            html_text,
            flags=re.IGNORECASE,
        )
    )
    has_buy_btn = bool(
        re.search(
            r'id=["\'](?:add-to-cart-button|buy-now-button|rcx-subscribe-submit-button-announce)["\']',
            html_text,
            flags=re.IGNORECASE,
        )
    )

    is_available = has_buy_btn or bool(
        re.search(r"\bem estoque\b|\bin stock\b", avail_text)
    )
    if any(p in avail_text for p in out_of_stock_phrases):
        is_available = False
    elif has_out_of_stock_div and not has_buy_btn:
        is_available = False
    elif current_price is None and not has_buy_btn:
        is_available = False

    return {
        "asin": asin,
        "title": title,
        "current_price": current_price,
        "regular_price": regular_price,
        "sns_price": sns_price,
        "has_sns": has_sns,
        "original_price": original_price,
        "discount_pct": discount_pct,
        "installments_text": installments_text,
        **coupons,
        "image_url": image_url,
        "is_available": is_available,
        **variant_info,
    }


def _extract_page_coupons(
    html_text: str,
    asin: str | None,
    regular_price: float | None,
    sns_price: float | None,
) -> dict:
    from bs4 import BeautifulSoup
    from decimal import Decimal, ROUND_HALF_UP

    result = {
        "coupon_badge": None,
        "regular_coupon": None,
        "sns_coupon": None,
    }

    if not asin or "couponLabelText" not in html_text:
        return result

    soup = BeautifulSoup(html_text, "html.parser")

    candidates = {
        "regular": [],
        "sns": [],
    }

    for label in soup.select("#apex_desktop .couponLabelText"):

        widget = label.find_parent(attrs={"data-csa-c-owner": "PromotionsDiscovery"})

        if widget is None:
            continue

        checkbox = widget.select_one('input[type="checkbox"]:not([disabled])')

        if checkbox is None:
            continue

        # Garante que o cupom pertence ao produto atual.
        item_id = widget.get("data-csa-c-item-id", "")

        if not item_id.startswith(f"amzn1.asin.{asin}:amzn1.promotion."):
            continue

        if any(
            "aok-hidden" in node.get("class", []) or node.has_attr("hidden")
            for node in (label, widget)
        ):
            continue

        # Identifica a modalidade de compra.
        mode = None

        for parent in label.parents:
            node_id = parent.get("id", "").lower()

            if "snsaccordionrow" in node_id:
                mode = "sns"
                break

            if "newaccordionrow" in node_id:
                mode = "regular"
                break

        if mode is None:
            continue

        text = " ".join(label.stripped_strings)

        text = re.sub(
            r"\s+Termos$",
            "",
            text,
            flags=re.I,
        ).strip()

        # Aceita exclusivamente cupons resgatáveis
        # em reais ou em percentual.
        match = re.fullmatch(
            r"(?:Aplicar|Destacar)\s+cupom\s+de\s+"
            r"(?:R\$\s*([\d.]+,\d{2})|"
            r"(\d+(?:[.,]\d+)?)\s*%)"
            r"(?:\.\s*Válido para uma unidade\.?)?"
            r"(?:\s*-?\s*Desconto extra na primeira "
            r"entrega recorrente\.?)?\s*",
            text,
            flags=re.I,
        )

        if not match:
            continue

        base_price = regular_price if mode == "regular" else sns_price

        if base_price is None or base_price <= 0:
            continue

        base = Decimal(str(base_price))

        if match.group(1):
            # Cupom com valor fixo.
            amount = Decimal(match.group(1).replace(".", "").replace(",", "."))

        else:
            # Cupom percentual.
            percentage = Decimal(match.group(2).replace(",", "."))

            amount = base * percentage / 100

        amount = amount.quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP,
        )

        if not 0 < amount < base:
            continue

        final_price = (base - amount).quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP,
        )

        coupon = {
            "amount": float(amount),
            "final_price": float(final_price),
            "first_delivery_only": bool(
                re.search(
                    r"primeira\s+entrega",
                    text,
                    flags=re.I,
                )
            ),
            "label": text,
        }

        # Evita duplicidades do HTML.
        if coupon not in candidates[mode]:
            candidates[mode].append(coupon)

    # Não acumula cupons conflitantes.
    for mode, values in candidates.items():
        if len(values) == 1:
            result[f"{mode}_coupon"] = values[0]

    first_coupon = result["regular_coupon"] or result["sns_coupon"]

    if first_coupon:
        result["coupon_badge"] = first_coupon["label"]

    return result


def _build_amazon_offer_sync(
    raw_url: str, expand_variants: bool | None = None, category_validator=None
) -> dict:
    resolved_url = resolve_amazon_url(raw_url)
    long_tagged_url, asin = build_tagged_long_url(resolved_url)
    fetch_target = f"https://www.amazon.com.br/dp/{asin}" if asin else resolved_url
    info = {}
    html_text = ""

    try:
        resp = amazon_anon_get(fetch_target, timeout=15)
        if resp.status_code == 200 and not _is_amazon_captcha_page(resp.text):
            parsed = scrape_amazon_product_html(resp.text, asin=asin)
            if (
                parsed.get("title")
                and parsed.get("current_price")
                and (not asin or extract_asin(str(resp.url)) == asin)
                and (category_validator is None or category_validator(resp.text))
            ):
                html_text, info = resp.text, parsed
    except AmazonRequestBlocked as exc:
        # NOVO: Apenas um aviso curto, sem traceback
        logger.warning("Amazon: consulta ignorada — sistema em pausa de segurança.")
    except Exception:
        logger.exception("Amazon: falha inesperada na consulta do produto")

    if not info:
        return {
            "asin": asin,
            "product_url": fetch_target,
            "affiliate_url": None,
            "is_available": False,
            "current_price": None,
            "variants": [],
        }
    affiliate_url = (
        generate_sitestripe_short_link(long_tagged_url)
        if info.get("is_available", True)
        else None
    )

    offer = {
        "asin": asin,
        "product_url": fetch_target,
        "affiliate_url": affiliate_url,
        "is_short_link": is_short_amazon_link(affiliate_url),
        "title": info.get("title"),
        "current_price": info.get("current_price"),
        "regular_price": info.get("regular_price"),
        "sns_price": info.get("sns_price"),
        "has_sns": info.get("has_sns", False),
        "original_price": info.get("original_price"),
        "discount_pct": info.get("discount_pct"),
        "installments_text": info.get("installments_text"),
        "coupon_badge": info.get("coupon_badge"),
        "regular_coupon": info.get("regular_coupon"),
        "sns_coupon": info.get("sns_coupon"),
        "image_url": info.get("image_url"),
        "is_available": info.get("is_available", True),
        "size": info.get("size"),
        "units": info.get("units"),
        "unit_price": info.get("unit_price"),
        "unit_price_str": info.get("unit_price_str"),
        "label_short": info.get("label_short"),
        "summary_line": info.get("summary_line"),
        "variants": [],
    }

    # Expansão automática de tamanhos (somente fraldas, se o parâmetro estiver marcado)
    should_expand = (
        expand_variants
        if expand_variants is not None
        else (get_config("amazon_auto_expand_diapers") == "1")
    )
    if (
        should_expand
        and category_validator is None
        and asin
        and html_text
        and _is_diaper_product(offer.get("title"))
        and offer.get("current_price") is not None
    ):
        siblings = _extract_diaper_sibling_asins(
            html_text, anchor_asin=asin, anchor_units=offer.get("units")
        )
        other_asins = [s for s in siblings if s["asin"] != asin.upper()]
        if other_asins:
            logger.info(
                f"🧷 Fralda detectada ({asin}): expandindo +{len(other_asins)} tamanho(s) automaticamente..."
            )
            fetched_map: dict[str, dict] = {asin.upper(): offer}

            def _fetch_sib(sib_entry: dict) -> tuple[str, dict | None]:
                s_asin = sib_entry["asin"]
                try:
                    s_off = _build_amazon_offer_sync(
                        f"https://www.amazon.com.br/dp/{s_asin}",
                        expand_variants=False,
                    )
                    if not s_off.get("size"):
                        s_off["size"] = sib_entry["size"]
                    if not s_off.get("units") and sib_entry.get("units"):
                        s_off["units"] = sib_entry["units"]
                    if s_off.get("size") and s_off.get("units"):
                        s_off["label_short"] = f"{s_off['size']} com {s_off['units']}"
                        if s_off.get("current_price"):
                            up = round(
                                float(s_off["current_price"]) / int(s_off["units"]), 2
                            )
                            s_off["unit_price"] = up
                            s_off["unit_price_str"] = f"{up:.2f}".replace(".", ",")
                            s_off["summary_line"] = (
                                f"{s_off['label_short']} ({s_off['unit_price_str']} a unidade)"
                            )
                    return s_asin, s_off
                except Exception as e_sib:
                    logger.debug(f"Falha ao expandir variação {s_asin}: {e_sib}")
                    return s_asin, None

            with ThreadPoolExecutor(max_workers=min(6, len(other_asins))) as ex:
                for s_asin, s_off in ex.map(_fetch_sib, other_asins):
                    if s_off and s_off.get("current_price") is not None:
                        fetched_map[s_asin] = s_off

            anchor_price = float(offer["current_price"])
            ordered_variants: list[dict] = []
            for sib in siblings:
                v_off = fetched_map.get(sib["asin"])
                if not v_off or v_off.get("current_price") is None:
                    continue
                v_price = float(v_off["current_price"])
                if not (anchor_price * 0.55 <= v_price <= anchor_price * 1.45):
                    continue
                ordered_variants.append(v_off)

            if len(ordered_variants) >= 2:
                offer["variants"] = ordered_variants

    return offer


async def get_amazon_offer(raw_url: str) -> dict:
    return await asyncio.to_thread(_build_amazon_offer_sync, raw_url)


async def get_multiple_amazon_offers(urls: list[str]) -> list[dict]:
    expand_flag = None if len(urls) <= 1 else False

    def _fetch_all():
        with ThreadPoolExecutor(max_workers=min(6, max(1, len(urls)))) as ex:
            return list(
                ex.map(lambda u: _build_amazon_offer_sync(u, expand_flag), urls)
            )

    return await asyncio.to_thread(_fetch_all)


def _brl(val: float) -> str:
    return "R$ " + f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _extract_common_base_title(titles: list[str]) -> str:
    if not titles:
        return "Oferta Especial Amazon"
    first = titles[0]
    cleaned = re.sub(
        r"\b(?:Mega|Hiper|Jumbo|Super)?\s*(?:Tamanho|Tam\.?)?\s*(?:RN|XXXG|XXG|XG|SXG|EG|P|M|G)\b.*$",
        "",
        first,
        flags=re.IGNORECASE,
    ).strip(" -–,/")
    cleaned = re.sub(
        r"\b\d{2,4}\s*(?:Unidades|Unid|Un|Fraldas|Tiras).*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip(" -–,/")
    return cleaned if len(cleaned) >= 6 else first[:68]


def _message_coupon(
    offer: dict,
    field: str,
) -> dict | None:

    coupon = offer.get(field)

    if not isinstance(coupon, dict):
        return None

    try:
        amount = float(coupon.get("amount") or 0)
        final_price = float(coupon.get("final_price") or 0)

        if amount <= 0 or final_price <= 0:
            return None

    except (ValueError, TypeError):
        return None

    return coupon


def format_multi_variant_amazon_message(offers: list[dict]) -> str:
    valid_offers = [o for o in offers if o and o.get("affiliate_url")]
    if not valid_offers:
        return ""
    if len(valid_offers) == 1:
        return format_product_message(valid_offers[0])

    titles = [o.get("title") or "" for o in valid_offers if o.get("title")]
    base_title = _extract_common_base_title(titles)

    prices = [float(o["current_price"]) for o in valid_offers if o.get("current_price")]
    any_sns = any(o.get("has_sns") for o in valid_offers)
    any_coupon = any(
        _message_coupon(o, "regular_coupon") or _message_coupon(o, "sns_coupon")
        for o in valid_offers
    )

    lines = [f"<b>{html.escape(base_title)}</b>"]

    same_price_band = bool(prices) and (max(prices) - min(prices) < 1.0)
    if prices:
        min_p = min(prices)
        if same_price_band:
            lines.append(f"\n<b>{_brl(min_p)} cada</b>")
        else:
            lines.append(f"\n<b>A partir de {_brl(min_p)}</b>")

    if any_sns:
        lines.append('\n👉🏻 <i>Selecione a opção "Programe e Poupe"</i>')
    if any_coupon:
        lines.append("\n🎟️ <b>Ative os cupons nas opções indicadas abaixo.</b>")

    summary_lines = []
    for off in valid_offers:
        s_line = off.get("summary_line") or off.get("label_short")
        if s_line:
            if not same_price_band and off.get("current_price"):
                s_line += f" — {_brl(float(off['current_price']))}"
            summary_lines.append(html.escape(s_line))

    if summary_lines:
        lines.append("\n" + "\n".join(summary_lines))

    link_blocks = []
    for idx, off in enumerate(valid_offers, 1):
        lbl = (
            off.get("label_short") or (off.get("title") or f"Opção {idx}")[:45].strip()
        )
        coupon_lines = []

        # O LOOP AGORA ESTÁ CORRETAMENTE IDENTADO
        for field, mode in (
            ("regular_coupon", "Compra única"),
            ("sns_coupon", "Programe e Poupe"),
        ):
            coupon = _message_coupon(off, field)

            if not coupon:
                continue
            if field == "sns_coupon" and not off.get("has_sns"):
                continue

            condition = (
                " (cancele quando quiser)" if coupon.get("first_delivery_only") else ""
            )

            coupon_lines.append(
                f"🎟️ {mode}: "
                f"<b>{_brl(coupon['final_price'])}</b>"
                f" com cupom de {_brl(coupon['amount'])}"
                f"{condition}"
            )

        # Montagem segura do bloco de links
        block_parts = [f"<b>{html.escape(lbl)}</b>"]
        if coupon_lines:
            block_parts.extend(coupon_lines)
        block_parts.append(off["affiliate_url"])

        link_blocks.append("\n".join(block_parts))

    if link_blocks:
        lines.append("\n" + "\n\n".join(link_blocks))

    lines.append(
        "\n🚚 <i>Frete Grátis com Amazon Prime (ou conforme regras do app)!</i>"
    )
    base_msg = "\n".join(lines).strip()

    return prepend_ai_hook_to_message(
        base_message=base_msg,
        title=base_title,
        current_price=min(prices) if prices else None,
        original_price=None,
        discount_pct=None,
        store="Amazon",
    )


def format_product_message(
    offer: dict,
    link: str | None = None,
    extra_coupon_links: list[str] | None = None,
) -> str:

    variants = offer.get("variants") or []

    if len(variants) >= 2:
        return format_multi_variant_amazon_message(variants)

    aff_link = link or offer.get("affiliate_url") or ""

    raw_title = offer.get("title")

    short_title = (
        clean_product_title(raw_title, max_len=68)
        if raw_title
        else "Oferta em Destaque na Amazon"
    )

    cur = offer.get("current_price")
    reg = offer.get("regular_price")
    sns = offer.get("sns_price")
    orig = offer.get("original_price")
    disc = offer.get("discount_pct")
    inst = offer.get("installments_text")

    regular_coupon = _message_coupon(offer, "regular_coupon")

    sns_coupon = _message_coupon(offer, "sns_coupon")

    has_sns = bool(offer.get("has_sns") and sns is not None)

    unit_price_str = offer.get("unit_price_str")
    units = offer.get("units")

    one_time_price = reg if reg is not None else (cur if not has_sns else None)

    # ==========================================
    # DESCONTOS SEM CUPOM
    # ==========================================

    reg_disc = None

    if orig and one_time_price and orig > one_time_price:
        reg_disc = round(((orig - one_time_price) / orig) * 100)

    elif not has_sns and disc and int(disc) > 0:
        reg_disc = int(disc)

    sns_disc = None

    if has_sns:
        ref_base = orig if orig and orig > sns else one_time_price

        if ref_base and ref_base > sns:
            sns_disc = round(((ref_base - sns) / ref_base) * 100)

    reg_disc_badge = (
        f" <i>({int(reg_disc)}% OFF)</i>" if reg_disc and int(reg_disc) > 0 else ""
    )

    sns_disc_badge = (
        f" <i>({int(sns_disc)}% OFF)</i>" if sns_disc and int(sns_disc) > 0 else ""
    )

    # ==========================================
    # INÍCIO DA COPY
    # ==========================================

    lines = [
        f"🔥 <b>{html.escape(short_title)}</b>",
        "",
    ]

    # ==========================================
    # COMPRA ÚNICA
    # ==========================================

    if one_time_price is not None:

        if regular_coupon:

            reference_price = max(
                orig or 0,
                one_time_price,
            )

            lines.append(f"De: <s>{_brl(reference_price)}</s>")

            lines.append(
                f"💰 Por: "
                f"<b>{_brl(regular_coupon['final_price'])}</b>"
                f" com cupom"
            )

        elif orig and orig > one_time_price:

            lines.append(
                f"💰 De <s>{_brl(orig)}</s> "
                f"por <b>{_brl(one_time_price)}</b>"
                f"{reg_disc_badge}"
            )

        else:

            lines.append(f"💰 Por <b>{_brl(one_time_price)}</b>" f"{reg_disc_badge}")

    # ==========================================
    # PROGRAME E POUPE
    # ==========================================

    if has_sns:

        if sns_coupon:

            condition = (
                " (cancele quando quiser)"
                if sns_coupon.get("first_delivery_only")
                else ""
            )

            lines.append(
                f"🔄 <b>{_brl(sns_coupon['final_price'])}</b>"
                f" no <i>Programe e Poupe + cupom</i>"
                f"{condition}"
            )

        else:

            lines.append(
                f"🔄 <b>{_brl(sns)}</b>"
                f" no <i>Programe e Poupe</i>"
                f"{sns_disc_badge}"
            )

    if one_time_price is None and not has_sns:
        lines.append("💰 <i>Confira o preço promocional " "no link abaixo</i>")

    # ==========================================
    # PREÇO POR UNIDADE
    # ==========================================

    active_regular = regular_coupon if one_time_price is not None else None

    active_sns = sns_coupon if has_sns else None

    best_price = sns if has_sns else one_time_price

    if (
        unit_price_str
        and units
        and best_price is not None
        and best_price < 300
        and not active_regular
        and not active_sns
    ):
        lines.append(f"📦 <i>Sai a R$ {unit_price_str}/un " f"({units} un.)</i>")

    # ==========================================
    # DESTAQUE DO CUPOM
    # ==========================================

    if active_regular or active_sns:

        lines.append("")

        if (
            active_regular
            and active_sns
            and active_regular["amount"] != active_sns["amount"]
        ):

            lines.append("🎟️ <b>Ative os cupons na página " "do produto:</b>")

            lines.append(f"• {_brl(active_regular['amount'])}" f" na compra única")

            lines.append(f"• {_brl(active_sns['amount'])}" f" no Programe e Poupe")

        else:

            coupon = active_regular or active_sns

            lines.append(
                f"🎟️ <b>Ative o cupom de "
                f"{_brl(coupon['amount'])} "
                f"na página do produto.</b>"
            )

    elif inst:

        lines.append(f"💳 <i>{html.escape(inst)}</i>")

    # ==========================================
    # LINKS ADICIONAIS DE CUPONS
    # ==========================================

    if extra_coupon_links:
        for c_link in extra_coupon_links:
            lines.append(f"🎟️ <b>Cupom:</b> {c_link}")

    # ==========================================
    # LINK DE AFILIADO
    # ==========================================

    lines.append(f"\n🛒 <b>Compre na Amazon:</b>" f"\n👉 {aff_link}")

    base_msg = "\n".join(lines)

    # ==========================================
    # INTEGRAÇÃO EXISTENTE COM IA
    # ==========================================

    best_disc = sns_disc or reg_disc or disc

    if "PREVIA_SIMULACAO" not in aff_link and raw_title:

        return prepend_ai_hook_to_message(
            base_message=base_msg,
            title=short_title,
            current_price=cur,
            original_price=orig,
            discount_pct=best_disc,
            store="Amazon",
        )

    return base_msg
