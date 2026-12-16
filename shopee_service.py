from collections import Counter, deque
from shopee_categories import load_catalog, resolve_selection, matches_category
import hashlib
import math
import time
import requests
import re
import json
import asyncio
import random
import logging
import sqlite3
import threading
from contextlib import closing
import html as html_lib
import unicodedata
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse
from database import DB_NAME, add_to_queue, is_offer_recent, get_config, update_config
from requests.adapters import HTTPAdapter
from offer_comparator import (
    is_product_recently_used_or_blocked,
    load_recent_queue_profiles,
)

logger = logging.getLogger(__name__)
_LAB_HISTORY_KEY = "shopee_lab_discovery_history_v1"
_LAB_HISTORY_LOCK = threading.Lock()

cuiaba_tz = timezone(timedelta(hours=-4))

SHOPEE_SEARCH_METHODS = {
    "top_offers": "🔥 Top Ofertas (Mais Vendidos)",
    "high_commission": "💰 Maior Comissão",
    "key_sellers": "⭐ Key Sellers / Virais",
    "partner_shops": "🏪 Lojas Parceiras",
    "categories": "📂 Categorias Marcadas",
    "keywords": "🔎 Palavras-chave Extras",
}

DEFAULT_SHOPEE_SEARCH_METHODS = "top_offers,high_commission,key_sellers,categories"

# Dicionário estático de fallback caso a Shopee demore a responder na busca dinâmica
SHOPEE_CATEGORIES = {
    "Roupas Femininas": {
        "catid": 11059998,
        "label": "Roupas Femininas",
        "subterms": ["Vestidos", "Blusas", "Saias", "Shorts", "Jeans", "Cropped"],
    },
    "Casa e Construção": {
        "catid": 11059983,
        "label": "Casa e Construção",
        "subterms": [
            "Decoração",
            "Artigos de Cozinha",
            "Roupas de Cama",
            "Banheiros",
            "Iluminação",
        ],
    },
    "Eletroportáteis e Cozinha": {
        "catid": 0,
        "label": "Eletroportáteis e Cozinha",
        "subterms": [
            "Fritadeira Air Fryer",
            "Liquidificador",
            "Panela de Pressão",
            "Chaleira Elétrica",
            "Batedeira",
            "Cafeteira",
        ],
    },
    "Beleza": {
        "catid": 11059974,
        "label": "Beleza",
        "subterms": [
            "Maquiagem",
            "Cuidados com o Cabelo",
            "Perfumes e Fragrâncias",
            "Cuidados com a Pele",
        ],
    },
    "Moda Infantil": {
        "catid": 11059973,
        "label": "Moda Infantil",
        "subterms": [
            "Roupas de Meninas",
            "Roupas de Meninos",
            "Calçados Infantis",
            "Acessórios Infantis",
        ],
    },
    "Sapatos Femininos": {
        "catid": 11059999,
        "label": "Sapatos Femininos",
        "subterms": ["Tênis", "Botas", "Sandálias", "Sapatilhas", "Mule", "Saltos"],
    },
}

_PRODUCT_NODES_FIELDS = """
    itemId
    productName
    priceMin
    priceMax
    priceDiscountRate
    commissionRate
    ratingStar
    sales
    shopId
    shopName
    productLink
    offerLink
    imageUrl
    productCatIds
"""


class ShopeeAffiliateAPI:
    GRAPHQL_URL = "https://open-api.affiliate.shopee.com.br/graphql"

    def __init__(self, app_id: str, app_secret: str):
        self.app_id = app_id
        self.app_secret = app_secret
        self._session = requests.Session()
        adapter = HTTPAdapter(pool_connections=5, pool_maxsize=10, max_retries=0)
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)

    @staticmethod
    def get_active_search_methods() -> list[str]:
        raw = get_config("shopee_search_methods")
        if raw is None:
            raw = DEFAULT_SHOPEE_SEARCH_METHODS
        methods = [
            m.strip() for m in raw.split(",") if m.strip() in SHOPEE_SEARCH_METHODS
        ]
        return methods or ["high_commission", "top_offers"]

    @staticmethod
    def _commission_to_pct(raw_rate) -> float:
        try:
            val = float(raw_rate or 0)
            return round(val * 100.0, 2) if val <= 1.0 else round(val, 2)
        except Exception:
            return 0.0

    @staticmethod
    def get_available_shopee_categories() -> dict:
        try:
            return load_catalog()
        except (ValueError, KeyError, TypeError, OSError):
            return {}

    @staticmethod
    def fetch_dynamic_shopee_categories() -> dict:
        from shopee_categories import sync_catalog

        return sync_catalog()

    @staticmethod
    def _extract_product_type_key(title: str) -> str:
        """
        Extrai o substantivo principal (ex: 'chaleira', 'liquidificador')
        para barrar múltiplas ofertas do mesmo tipo de produto no mesmo lote.
        """
        if not title:
            return ""
        nfkd = unicodedata.normalize("NFKD", title.lower())
        clean = "".join(c for c in nfkd if not unicodedata.combining(c))

        clean = re.sub(r"\bair\s*fryer\b", "airfryer", clean)
        clean = re.sub(r"\bpao\s+de\s+queijo\b", "paodequeijo", clean)
        clean = re.sub(r"\bpanela\s+de\s+pressao\b", "panelapressao", clean)
        clean = re.sub(r"\bfone\s+de\s+ouvido\b", "foneouvido", clean)
        clean = re.sub(r"\bcaixa\s+de\s+som\b", "caixasom", clean)
        clean = re.sub(r"\bpower\s*bank\b", "powerbank", clean)
        clean = re.sub(r"\bwhey\s*protein\b", "whey", clean)

        prefixes_to_skip = {
            "kit",
            "jogo",
            "par",
            "conjunto",
            "combo",
            "pack",
            "caixa",
            "super",
            "mini",
            "novo",
            "nova",
            "original",
            "oferta",
            "promocao",
            "barato",
            "lindo",
            "linda",
            "top",
            "plus",
            "max",
            "pro",
            "ultra",
            "mega",
            "pecas",
            "pcs",
            "un",
            "unidades",
            "litros",
            "ml",
            "kg",
            "gramas",
        }
        words = re.findall(r"[a-z]{3,}", clean)
        for w in words:
            if w in prefixes_to_skip:
                continue
            if len(w) > 4 and w.endswith("s") and not w.endswith("is"):
                w = w[:-1]
            return w
        return words[0] if words else ""

    @staticmethod
    def _is_title_blocked(title: str, blocked_terms: list[str]) -> bool:
        if not title or not blocked_terms:
            return False
        t_low = title.lower()
        for term in blocked_terms:
            clean_t = term.strip().lower()
            if clean_t and clean_t in t_low:
                return True
        return False

    def _sign(self, payload: str, timestamp: str) -> str:
        factor = f"{self.app_id}{timestamp}{payload}{self.app_secret}"
        return hashlib.sha256(factor.encode("utf-8")).hexdigest()

    def _discovery_key(self, key):
        trace = getattr(self, "_curation_trace", None) or {}
        return f"shopee_lab_{key.removeprefix('shopee_')}" if trace.get("scope") == "lab" else key

    def _discovery_value(self, key, default=""):
        scoped = self._discovery_key(key)
        value = get_config(scoped)
        if not value and scoped != key:
            value = get_config(key)  # migrate the old shared cursor on first use
            if value:
                update_config(scoped, value)
        return value or default

    def _discovery_page(self, key, maximum, default=1):
        try:
            value = int(self._discovery_value(key, str(default)))
        except (TypeError, ValueError):
            value = default
        return value if 1 <= value <= maximum else 1

    def _discovery_save(self, key, value):
        update_config(self._discovery_key(key), str(value))

    @staticmethod
    def _load_lab_history():
        try:
            data = json.loads(get_config(_LAB_HISTORY_KEY) or "[]")
            if not isinstance(data, list):
                return []
            return [r for r in data[-5:] if isinstance(r, dict) and isinstance(r.get("selected_ids"), list) and isinstance(r.get("pages"), list)]
        except (ValueError, TypeError):
            return []

    @staticmethod
    def _save_lab_history(selected_ids, pages):
        # Single bounded SQLite value, independent of queue/publication history.
        with _LAB_HISTORY_LOCK:
            history = ShopeeAffiliateAPI._load_lab_history()
            history.append({"selected_ids": sorted(selected_ids), "pages": pages[-100:]})
            update_config(_LAB_HISTORY_KEY, json.dumps(history[-5:], separators=(",", ":")))

    def _graphql_request(
        self, query: str, timeout: float = 12.0, max_retries: int = 1
    ) -> dict:
        """Record actual responses during a harvest; manual operations are unchanged."""
        trace = getattr(self, "_curation_trace", None)
        entry = trace.get("active") if trace is not None else None
        if entry is None:
            return self._graphql_request_impl(query, timeout, max_retries)
        operation = re.search(r"\b(productOfferV2|shopOfferV2)\s*\(", query)
        operation = operation.group(1) if operation else "other"
        page = re.search(r"\bpage\s*:\s*(\d+)", query)
        category = re.search(r"\bmatchId\s*:\s*(\d+)", query)
        record = {"operation": operation, "page": int(page.group(1)) if page else None, "status": "erro"}
        if category:
            record["category_id"] = int(category.group(1))
        entry["calls"] += 1
        started = time.perf_counter()
        try:
            data = self._graphql_request_impl(query, timeout, max_retries)
            conn = data.get(operation) if isinstance(data, dict) else None
            nodes = conn.get("nodes") if isinstance(conn, dict) else None
            if not isinstance(nodes, list):
                entry["errors"] += 1
                record["status"] = "erro"
                return {}
            record["status"] = "ok" if nodes else "vazio"
            record["received"] = len(nodes)
            if not nodes:
                entry["empty_responses"] += 1
            if operation == "productOfferV2":
                entry["received"] += len(nodes)
                ids = {iid for node in nodes if isinstance(node, dict) and (iid := self._curation_item_id(node.get("itemId")))}
                trace["received_ids"].update(ids)
                entry["received_ids"].update(ids)
                # Compare only different pages of the same query family, not different categories or keywords.
                shop = re.search(r"\bshopId\s*:\s*(\d+)", query)
                keyword = re.search(r'\bkeyword\s*:\s*("(?:[^"\\]|\\.)*")', query)
                keyword_value = json.loads(keyword.group(1)) if keyword else ""
                stream = "|".join((entry["key"], str(category.group(1)) if category else "", str(shop.group(1)) if shop else "", keyword_value.casefold()))
                if keyword_value:
                    record["keyword"] = keyword_value
                if shop:
                    record["shop_id"] = shop.group(1)
                if page:
                    p = int(page.group(1))
                    previous = trace["page_sets"].setdefault(stream, {})
                    baseline = set().union(*(v for k, v in previous.items() if k != p))
                    overlap = len(ids & baseline)
                    record.update({"unique_ids": len(ids), "comparison_ids": len(baseline),
                                   "overlap_ids": overlap, "new_page_ids": len(ids - baseline),
                                   "overlap_pct": round(100 * overlap / len(ids), 1) if ids and baseline else None})
                    previous.setdefault(p, set()).update(ids)
                    trace["page_records"].append({"stream": stream, "page": p, "ids": sorted(ids)})
            return data
        finally:
            record["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
            entry["queries"].append(record)

    def _graphql_request_impl(
        self, query: str, timeout: float = 12.0, max_retries: int = 1
    ) -> dict:
        payload_str = json.dumps({"query": query})

        for attempt in range(max_retries + 1):
            timestamp = str(int(time.time()))
            signature = self._sign(payload_str, timestamp)
            headers = {
                "Authorization": f"SHA256 Credential={self.app_id}, Timestamp={timestamp}, Signature={signature}",
                "Content-Type": "application/json",
            }

            try:
                trace = getattr(self, "_curation_trace", None)
                if trace is not None and trace.get("active") is not None:
                    trace["active"]["http_attempts"] += 1
                resp = self._session.post(
                    self.GRAPHQL_URL,
                    data=payload_str.encode("utf-8"),
                    headers=headers,
                    timeout=timeout,
                )
                resp.raise_for_status()
                data = resp.json()

                if "errors" in data:
                    err = (data["errors"] or [{}])[0]
                    code = (err.get("extensions") or {}).get("code")
                    if code == 10000 and attempt < max_retries:
                        wait = (2**attempt) * 0.8 + random.uniform(0, 0.5)
                        logger.warning(
                            f"Shopee 10000 — retry {attempt+1}/{max_retries} em {wait:.1f}s"
                        )
                        time.sleep(wait)
                        continue
                    logger.warning(f"Aviso GraphQL Shopee: {data['errors']}")
                    return {}
                return data.get("data", {})

            except requests.exceptions.HTTPError as e:
                status = getattr(e.response, "status_code", None)
                if status in (429, 500, 502, 503, 504) and attempt < max_retries:
                    wait = (2**attempt) * 1.0 + random.uniform(0, 0.5)
                    logger.warning(
                        f"HTTP {status} — retry {attempt+1}/{max_retries} em {wait:.1f}s"
                    )
                    time.sleep(wait)
                    continue
                logger.error(f"HTTP {status} na requisição GraphQL Shopee: {e}")
                return {}

            except requests.exceptions.Timeout:
                if attempt < max_retries:
                    logger.warning(f"Timeout Shopee — retry {attempt+1}/{max_retries}")
                    time.sleep((2**attempt) * 0.5)
                    continue
                logger.error(
                    f"Timeout na requisição GraphQL Shopee após {max_retries+1} tentativas"
                )
                return {}

            except Exception as e:
                logger.error(f"Erro na requisição GraphQL Shopee: {e}")
                return {}

        return {}

    def get_product_offer(self, item_id: int) -> dict | None:
        query = f"""query {{
            productOfferV2(itemId: {item_id}) {{
                nodes {{ {_PRODUCT_NODES_FIELDS} }}
            }}
        }}"""
        data = self._graphql_request(query)
        nodes = data.get("productOfferV2", {}).get("nodes", [])
        return nodes[0] if nodes else None

    def get_top_performing_offers(
        self, page: int = 1, limit: int = 50
    ) -> tuple[list[dict], bool]:
        query = f"""query {{
            productOfferV2(listType: 2, page: {page}, limit: {limit}) {{
                nodes {{ {_PRODUCT_NODES_FIELDS} }}
                pageInfo {{ page limit hasNextPage }}
            }}
        }}"""
        data = self._graphql_request(query)
        conn_data = (data or {}).get("productOfferV2") or {}
        nodes = conn_data.get("nodes") or []
        has_next = bool((conn_data.get("pageInfo") or {}).get("hasNextPage", False))
        return nodes, has_next

    def get_high_commission_offers(
        self, page: int = 1, limit: int = 50
    ) -> tuple[list[dict], bool]:
        query = f"""query {{
            productOfferV2(listType: 0, sortType: 5, page: {page}, limit: {limit}) {{
                nodes {{ {_PRODUCT_NODES_FIELDS} }}
                pageInfo {{ page limit hasNextPage }}
            }}
        }}"""
        data = self._graphql_request(query)
        conn_data = (data or {}).get("productOfferV2") or {}
        nodes = conn_data.get("nodes") or []
        has_next = bool((conn_data.get("pageInfo") or {}).get("hasNextPage", False))
        return nodes, has_next

    def get_key_seller_offers(
        self, page: int = 1, limit: int = 50
    ) -> tuple[list[dict], bool]:
        query = f"""query {{
            productOfferV2(isKeySeller: true, sortType: 1, page: {page}, limit: {limit}) {{
                nodes {{ {_PRODUCT_NODES_FIELDS} }}
                pageInfo {{ page limit hasNextPage }}
            }}
        }}"""
        data = self._graphql_request(query)
        conn_data = (data or {}).get("productOfferV2") or {}
        nodes = conn_data.get("nodes") or []
        has_next = bool((conn_data.get("pageInfo") or {}).get("hasNextPage", False))
        return nodes, has_next

    def get_random_partner_shop_offers(
        self,
        shops_to_pick: int = 2,
        limit_per_shop: int = 15,
        blocked_terms: list[str] | None = None,
    ) -> list[dict]:
        shop_key = "shopee_partner_shop_next_page"
        shop_page = self._discovery_page(shop_key, 5)
        query_shops = f"""query {{
            shopOfferV2(shopType: [1, 4], isKeySeller: true, sortType: 2, page: {shop_page}, limit: 20) {{
                nodes {{ shopId shopName }}
                pageInfo {{ page limit hasNextPage }}
            }}
        }}"""
        data = self._graphql_request(query_shops)
        shop_conn = data.get("shopOfferV2") or {}
        shops = shop_conn.get("nodes") or []
        if isinstance(shop_conn.get("nodes"), list):
            self._discovery_save(shop_key, shop_page + 1 if (shop_conn.get("pageInfo") or {}).get("hasNextPage") and shop_page < 5 else 1)
        if not shops:
            return []

        if blocked_terms:
            shops = [
                sh
                for sh in shops
                if not self._is_title_blocked(sh.get("shopName") or "", blocked_terms)
            ]
        if not shops:
            return []

        picked_shops = random.sample(shops, k=min(shops_to_pick, len(shops)))
        collected: list[dict] = []
        for sh in picked_shops:
            shop_id = sh.get("shopId")
            if not shop_id:
                continue
            shop_id = self._curation_item_id(shop_id)
            if not shop_id:
                continue
            product_key = f"shopee_partner_products_next_page_{shop_id}"
            product_page = self._discovery_page(product_key, 3)
            q_prod = f"""query {{
                productOfferV2(shopId: {shop_id}, sortType: 2, page: {product_page}, limit: {limit_per_shop}) {{
                    nodes {{ {_PRODUCT_NODES_FIELDS} }}
                    pageInfo {{ page limit hasNextPage }}
                }}
            }}"""
            p_data = self._graphql_request(q_prod)
            product_conn = p_data.get("productOfferV2") or {}
            nodes = product_conn.get("nodes") or []
            if isinstance(product_conn.get("nodes"), list):
                self._discovery_save(product_key, product_page + 1 if (product_conn.get("pageInfo") or {}).get("hasNextPage") and product_page < 3 else 1)
            collected.extend(nodes)
        return collected

    def get_offers_by_category(
        self,
        category_id: int,
        page: int = 1,
        limit: int = 50,
    ) -> tuple[list[dict], bool]:
        trace = getattr(self, "_curation_trace", None) or {}
        catalog = trace.get("category_catalog")
        if catalog is None:
            catalog = load_catalog()
        category = catalog.get(str(category_id))
        if not category or category["level"] > 3:
            return [], False
        page = max(1, int(page))
        if category["level"] == 1:
            params = f"listType: 3, matchId: {category['id']}"
            limit = min(20, max(1, int(limit)))
        else:
            params = f"listType: 4, matchId: {category['id']}, sortType: 1"
            limit = min(50, max(1, int(limit)))
        query = f"""query {{
            productOfferV2({params}, page: {page}, limit: {limit}) {{
                nodes {{ {_PRODUCT_NODES_FIELDS} }}
                pageInfo {{ page limit hasNextPage }}
            }}
        }}"""
        data = self._graphql_request(query, max_retries=0)
        conn = (data or {}).get("productOfferV2")
        if not isinstance(conn, dict) or not isinstance(conn.get("nodes"), list):
            raise RuntimeError(
                f"Falha GraphQL na categoria {category_id}, página {page}"
            )
        raw = conn["nodes"]
        nodes = [
            o for o in raw if isinstance(o, dict) and matches_category(o, category)
        ]
        trace = getattr(self, "_curation_trace", None)
        if trace is not None and trace.get("active") is not None:
            trace["active"]["rejections"]["categoria_incompativel"] += len(raw) - len(nodes)
        logger.info(
            "Shopee categoria %s página %s: %s recebidos, %s compatíveis",
            category_id,
            page,
            len(raw),
            len(nodes),
        )
        return nodes, bool(raw and (conn.get("pageInfo") or {}).get("hasNextPage"))

    def get_best_selling_offers(
        self, keyword: str | None = None, page: int = 1, limit: int = 50
    ) -> tuple[list[dict], bool]:
        if keyword and keyword.strip():
            safe_kw = json.dumps(keyword.strip())
            params = f"keyword: {safe_kw}, sortType: 2, page: {page}, limit: {limit}"
        else:
            params = f"listType: 0, sortType: 2, page: {page}, limit: {limit}"

        query = f"""query {{
            productOfferV2({params}) {{
                nodes {{ {_PRODUCT_NODES_FIELDS} }}
                pageInfo {{ page limit hasNextPage }}
            }}
        }}"""
        data = self._graphql_request(query)
        conn_data = (data or {}).get("productOfferV2") or {}
        nodes = conn_data.get("nodes") or []
        has_next = bool((conn_data.get("pageInfo") or {}).get("hasNextPage", False))
        return nodes, has_next

    async def extract_shopee_video_fast(self, browser, product_url: str) -> str | None:
        from playwright.async_api import async_playwright

        captured_video_url = None

        async def _run_with_browser(active_browser):
            nonlocal captured_video_url
            context = None
            try:
                context = await active_browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                    viewport={"width": 1366, "height": 768},
                )
                page = await context.new_page()

                await page.add_init_script("""
                    window.__captured_video = null;
                    const checkVideo = () => {
                        const v = document.querySelector('video, video source');
                        if (v && (v.src || v.currentSrc)) {
                            window.__captured_video = v.src || v.currentSrc;
                        }
                    };
                    const observer = new MutationObserver(checkVideo);
                    observer.observe(document.documentElement, { childList: true, subtree: true, attributes: true });
                """)

                def on_request(request):
                    nonlocal captured_video_url
                    req_url = request.url
                    if ".mp4" in req_url and (
                        "susercontent.com" in req_url or "shopee" in req_url
                    ):
                        captured_video_url = req_url.split("?")[0]

                async def on_response(response):
                    nonlocal captured_video_url
                    if captured_video_url:
                        return
                    res_url = response.url
                    if ".mp4" in res_url and (
                        "susercontent.com" in res_url or "shopee" in res_url
                    ):
                        captured_video_url = res_url.split("?")[0]
                        return
                    if (
                        "pdp/get" in res_url or "item/get" in res_url
                    ) and response.status == 200:
                        try:
                            body = await asyncio.wait_for(response.text(), timeout=2.0)
                            match = re.search(r'https?://[^"\'\s\\]+\.mp4', body)
                            if match:
                                captured_video_url = (
                                    match.group(0)
                                    .replace("\\u002F", "/")
                                    .replace("\\/", "/")
                                )
                        except Exception:
                            pass

                page.on("request", on_request)
                page.on("response", on_response)

                try:
                    await page.goto(product_url, wait_until="commit", timeout=8000)
                except Exception:
                    pass

                for _ in range(12):
                    if captured_video_url:
                        break
                    if "/buyer/login" in page.url or "/verify/" in page.url:
                        break
                    try:
                        found = await page.evaluate(r"""() => {
                            if (window.__captured_video) return window.__captured_video;
                            const v = document.querySelector('video, video source');
                            if (v && (v.src || v.currentSrc)) return v.src || v.currentSrc;
                            const html = document.documentElement.innerHTML;
                            const m = html.match(/https?:\/\/[^"'\s\\]+\.mp4/);
                            return m ? m[0] : null;
                        }""")
                        if found and "http" in found:
                            captured_video_url = found.replace("\\u002F", "/").replace(
                                "\\/", "/"
                            )
                            break
                    except Exception:
                        pass
                    await asyncio.sleep(0.5)

                return captured_video_url
            finally:
                if context:
                    try:
                        await context.close()
                    except Exception:
                        pass

        async def _execute():
            if browser is not None:
                return await _run_with_browser(browser)
            async with async_playwright() as p:
                temp_browser = await p.chromium.launch(
                    headless=True,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                    ],
                )
                try:
                    return await _run_with_browser(temp_browser)
                finally:
                    await temp_browser.close()

        try:
            return await asyncio.wait_for(_execute(), timeout=15.0)
        except Exception:
            return captured_video_url

    def generate_short_link(self, origin_url: str) -> str:
        safe_origin_url = json.dumps(origin_url)
        query = f"mutation {{ generateShortLink(input: {{originUrl: {safe_origin_url}}}) {{ shortLink }} }}"
        result = self._graphql_request(query)
        return result.get("generateShortLink", {}).get("shortLink", "")

    def resolve_short_link(self, short_url: str) -> str:
        short_url = re.sub(
            r"(https?://s\.shopee\.com\.br/[A-Za-z0-9]{10}).*$",
            r"\1",
            short_url.strip(),
        )
        try:
            session = requests.Session()
            resp = session.get(
                short_url,
                headers={"User-Agent": "Mozilla/5.0"},
                allow_redirects=True,
                timeout=10,
            )
            return resp.url
        except Exception:
            return short_url

    def clean_shopee_url_for_affiliate(self, url: str) -> str:
        resolved = (
            self.resolve_short_link(url)
            if (
                url.startswith("http")
                and ("s.shopee" in url or "shope.ee" in url or "shp.ee" in url)
            )
            else url
        )
        try:
            parsed = urlparse(resolved)
            if "/product/" in parsed.path or re.search(r"-i\.\d+\.\d+", parsed.path):
                return urlunparse(
                    (parsed.scheme, parsed.netloc, parsed.path, "", "", "")
                )

            blocked_params = {
                "uls_trackid",
                "utm_source",
                "utm_medium",
                "utm_campaign",
                "utm_content",
                "utm_term",
                "mmp_pid",
                "af_siteid",
                "af_click_lookback",
                "af_viewthrough_lookback",
                "pid",
                "c",
                "is_from_login",
                "smtt",
                "sp_atk",
                "xptdk",
            }
            clean_query = [
                (k, v)
                for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                if k.lower() not in blocked_params and not k.lower().startswith("af_")
            ]
            return urlunparse(
                (
                    parsed.scheme,
                    parsed.netloc,
                    parsed.path,
                    "",
                    urlencode(clean_query),
                    "",
                )
            )
        except Exception:
            return resolved

    def extract_item_id(self, url: str) -> int | None:
        match_param = re.search(r"[?&](?:itemId|item_id)=(\d+)", url, re.IGNORECASE)
        if match_param:
            return int(match_param.group(1))
        match_path = re.search(r"i\.\d+\.(\d+)", url) or re.search(
            r"-i\.\d+\.(\d+)", url
        )
        if match_path:
            return int(match_path.group(1))
        match_product = re.search(r"/product/\d+/(\d+)", url) or re.search(
            r"/sp/product/(\d+)", url
        )
        if match_product:
            return int(match_product.group(1))
        match_end_id = re.search(r"/(\d+)(?:\?|$)", url)
        if match_end_id:
            return int(match_end_id.group(1))
        return None

    @staticmethod
    def extract_pix_discount(
        payload: dict,
        expected_item_id: int,
    ) -> dict | None:
        from decimal import Decimal

        def obj(value):
            return value if isinstance(value, dict) else {}

        def money(value):
            if type(value) is not int or value <= 0:
                return None

            return Decimal(value) / Decimal("100000")

        if not isinstance(payload, dict):
            return None

        if payload.get("error") not in (None, 0):
            return None

        data = obj(payload.get("data"))
        item = obj(data.get("item"))

        # Confirma a identidade do produto.
        if item.get("item_id") != expected_item_id:
            return None

        if item.get("is_unavailable"):
            return None

        if item.get("currency") != "BRL":
            return None

        product_price = obj(data.get("product_price"))

        final_info = obj(product_price.get("final_price_info"))

        payment = obj(final_info.get("payment_channel_discount"))

        pix = obj(payment.get("pix_discount"))

        pix_discount = money(pix.get("discount_amount"))

        # Produto sem desconto Pix.
        if pix_discount is None:
            return None

        # Preço final já calculado pela Shopee.
        price = obj(product_price.get("price"))

        final_price = money(price.get("single_value"))

        if final_price is None:
            return None

        # Identifica a variação vinculada ao desconto.
        model_id = final_info.get("model_id")

        models = item.get("models") or []

        model = next(
            (
                m
                for m in models
                if isinstance(m, dict) and m.get("model_id") == model_id
            ),
            None,
        )

        if model is None:
            return None

        if (
            model.get("has_stock") is not True
            or model.get("is_grayout") is True
            or model.get("is_clickable") is False
        ):
            return None

        regular_price = money(model.get("price"))

        original_price = money(model.get("price_before_discount"))

        if regular_price is None:
            return None

        # Identifica o cupom de loja efetivamente
        # considerado no preço final.
        vouchers = obj(final_info.get("final_price_vouchers"))

        shop_coupon = obj(vouchers.get("shop_voucher"))

        shop_discount = money(shop_coupon.get("voucher_discount"))

        shop_discount = shop_discount or Decimal("0")

        # Nesta etapa, não considerar cupons adicionais
        # cuja composição ainda não foi analisada.
        if (
            vouchers.get("platform_voucher")
            or vouchers.get("ads_voucher")
            or final_info.get("smart_bundle")
        ):
            return None

        # Valida a composição do preço.
        expected_price = regular_price - pix_discount - shop_discount

        if abs(expected_price - final_price) > Decimal("0.01"):
            return None

        if not 0 < final_price < regular_price:
            return None

        final_discount_pct = None

        if original_price and original_price > final_price:
            final_discount_pct = round(
                float((original_price - final_price) / original_price * 100),
                2,
            )

        return {
            "has_pix_discount": True,
            "pix_price": float(final_price),
            "pix_discount_amount": float(pix_discount),
            "has_shop_coupon": shop_discount > 0,
            "shop_coupon_code": shop_coupon.get("voucher_code"),
            "shop_coupon_amount": float(shop_discount),
            "regular_price": float(regular_price),
            "original_price": (float(original_price) if original_price else None),
            "final_discount_pct": final_discount_pct,
            "model_id": model_id,
            "model_name": model.get("name"),
            "hint_text": final_info.get("hint_text"),
            "item_id": item.get("item_id"),
            "shop_id": item.get("shop_id"),
        }

    def generate_persuasive_copy(
        self,
        offer: dict,
        store_name: str = "Shopee",
        extra_coupon_links: list[str] | None = None,
    ) -> str:
        lines = []
        if extra_coupon_links:
            for c_link in extra_coupon_links:
                lines.append(f"🎟️ <b>Resgate o cupom:</b> {c_link}")
        lines.append("🚚 <i>Frete Grátis c/ cupom no app</i>")
        return "\n".join(lines)

    def format_product_message(
        self,
        offer: dict,
        link: str,
        store_name: str = "Shopee",
        extra_coupon_links: list[str] | None = None,
        include_ai_hook: bool = True,
    ) -> str:
        from ai_copy_service import clean_product_title, prepend_ai_hook_to_message

        raw_name = offer.get("productName", "Produto em Oferta")
        clean_name = clean_product_title(raw_name, max_len=68)

        discount = offer.get("priceDiscountRate")
        disc_badge = (
            f" <i>({int(discount)}% OFF)</i>"
            if (discount and int(discount) > 0)
            else ""
        )

        lines = [f"🔥 <b>{html_lib.escape(clean_name)}</b>"]

        price_min = offer.get("priceMin")
        price_max = offer.get("priceMax")
        has_variation_range = False

        if price_min:
            p_min = float(price_min)
            p_max = float(price_max) if price_max else p_min
            p_min_str = (
                f"R$ {p_min:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
            )

            if p_min != p_max and p_max > p_min:
                has_variation_range = True
                lines.append(f"💰 A partir de <b>{p_min_str}</b>{disc_badge}")
            else:
                lines.append(f"💰 Por <b>{p_min_str}</b>{disc_badge}")

        lines.append(
            self.generate_persuasive_copy(
                offer, store_name=store_name, extra_coupon_links=extra_coupon_links
            )
        )
        lines.append(f"\n🛒 <b>Compre na {html_lib.escape(store_name)}:</b>\n👉 {link}")

        base_msg = "\n".join(lines)
        if not include_ai_hook:
            return base_msg

        return prepend_ai_hook_to_message(
            base_message=base_msg,
            title=clean_name,
            current_price=offer.get("priceMin"),
            original_price=None,
            discount_pct=discount,
            store=store_name,
            sales=offer.get("sales"),
            max_price=offer.get("priceMax") if has_variation_range else None,
            is_starting_price=has_variation_range,
        )

    @staticmethod
    def format_coupon_page_message(
        aff_link: str, store_name: str = "Shopee", custom_title: str | None = None
    ) -> str:
        header = (
            custom_title
            or f"🎟️ <b>CENTRAL DE CUPONS E DESCONTOS {store_name.upper()}!</b>"
        )
        return (
            f"{header}\n\n"
            "🔥 <b>Liberamos a página oficial com todos os cupons ativos do dia!</b>\n\n"
            "✅ Cupons de <b>Frete Grátis</b> extras\n"
            "✅ Descontos em <b>Lojas Oficiais</b> e Moedas\n"
            "✅ Vouchers especiais por categoria\n\n"
            "⚠️ <i>Dica: Resgate agora mesmo antes que esgotem os lotes e aplique no seu carrinho!</i>\n\n"
            "👇 <b>Clique no link abaixo para resgatar todos os cupons:</b>\n"
            f"👉 {aff_link}"
        )

    @staticmethod
    def _curation_item_id(value) -> str | None:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            return None
        value = str(value).strip()
        if not value.isdecimal() or len(value) > 32:
            return None
        return str(int(value)) if int(value) > 0 else None

    def _quality_rejection(
        self, offer: dict, min_price: float, max_price: float,
        min_discount: float, min_commission: float,
    ) -> str | None:
        try:
            price = float(offer.get("priceMin") or 0)
            price_max = float(offer.get("priceMax") or price)
            discount = float(offer.get("priceDiscountRate") or 0)
            raw_comm = float(offer.get("commissionRate") or 0)
            commission = self._commission_to_pct(raw_comm)
            rating = float(offer.get("ratingStar") or 0)
            sales = float(offer.get("sales") or 0)
            if not all(math.isfinite(n) for n in (price, price_max, discount, raw_comm, commission, rating, sales)):
                return "dados_invalidos"
            if price <= 0 or (price_max and price_max < price) or not 0 <= discount <= 100 or not 0 <= commission <= 100 or not 0 <= rating <= 5 or sales < 0 or not sales.is_integer() or not discount.is_integer():
                return "dados_invalidos"
        except (TypeError, ValueError, OverflowError):
            return "dados_invalidos"
        if min_price > 0 and price < min_price:
            return "preco_abaixo"
        if max_price > 0 and price > max_price:
            return "preco_acima"
        if discount < min_discount:
            return "desconto_insuficiente"
        if commission < min_commission:
            return "comissao_insuficiente"
        return None

    def _passes_quality_filters(
        self, offer: dict, min_price: float, max_price: float,
        min_discount: float, min_commission: float, relax_level: int = 0,
    ) -> bool:
        # Signature kept for compatibility. Commercial filters are never relaxed.
        return self._quality_rejection(offer, min_price, max_price, min_discount, min_commission) is None

    def _harvest_by_methods(
        self,
        count: int,
        target_date: str,
        dedup_days: int,
        dedup_threshold: float,
        active_methods: list[str],
        categories_csv: str,
        keywords_csv: str,
        blocked_terms: list[str] | None = None,
        stats_out: dict | None = None,
        simulation_history: list[dict] | None = None,
    ) -> tuple[list[dict], list[dict]]:
        previous = getattr(self, "_curation_trace", None)
        page_sets = {}
        history = simulation_history or []
        for run in history:
            for record in run["pages"]:
                if isinstance(record, dict) and isinstance(record.get("stream"), str) and isinstance(record.get("page"), int) and isinstance(record.get("ids"), list):
                    page_sets.setdefault(record["stream"], {}).setdefault(record["page"], set()).update(str(i) for i in record["ids"])
        self._curation_trace = {"active": None, "received_ids": set(), "scope": "lab" if simulation_history is not None else "auto",
                                "page_sets": page_sets, "page_records": [], "history": history,
                                "history_ids": {str(i) for run in history for i in run["selected_ids"]}}
        try:
            return self._harvest_by_methods_impl(
                count, target_date, dedup_days, dedup_threshold, active_methods,
                categories_csv, keywords_csv, blocked_terms, stats_out,
            )
        finally:
            self._curation_trace = previous

    def _harvest_by_methods_impl(
        self,
        count: int,
        target_date: str,
        dedup_days: int,
        dedup_threshold: float,
        active_methods: list[str],
        categories_csv: str,
        keywords_csv: str,
        blocked_terms: list[str] | None = None,
        stats_out: dict | None = None,
    ) -> tuple[list[dict], list[dict]]:
        """Collect independently, apply strict filters, allocate only actual final slots."""
        started = time.perf_counter()
        trace = self._curation_trace
        count = max(0, int(count))
        history_ids = trace["history_ids"]

        def novel_count(pool):
            return sum(self._curation_item_id(o.get("itemId")) not in history_ids for o in pool)
        min_price = float(get_config("shopee_min_price") or "15")
        max_price = float(get_config("shopee_max_price") or "350")
        min_discount = float(get_config("shopee_min_discount") or "10")
        min_commission = float(get_config("shopee_min_commission") or "5")
        keywords = list(dict.fromkeys(k.strip() for k in (keywords_csv or "").split(",") if k.strip()))
        methods = list(dict.fromkeys(m for m in active_methods if m in SHOPEE_SEARCH_METHODS))
        if not methods:
            methods = ["high_commission", "top_offers"]
        shuffled_methods = list(methods)
        random.shuffle(shuffled_methods)
        per_method_quota = max(2, math.ceil(count / len(methods)) + 1)
        method_stats = {
            m: {"key": m, "label": SHOPEE_SEARCH_METHODS[m], "target": count // len(methods) + (i < count % len(methods)),
                "calls": 0, "http_attempts": 0, "errors": 0, "empty_responses": 0,
                "received": 0, "received_ids": set(), "rejections": Counter(),
                "queries": [], "elapsed_ms": 0, "unavailable_reason": ""}
            for i, m in enumerate(shuffled_methods)
        }
        preloaded_profiles = load_recent_queue_profiles(days=dedup_days)
        # Same query and URL/ID checks as database.is_offer_recent(), but one snapshot per run.
        # Recheck selected offers immediately before automatic enqueue below.
        cutoff_date = (datetime.now(cuiaba_tz) - timedelta(days=dedup_days)).strftime("%Y-%m-%d")
        with closing(sqlite3.connect(DB_NAME)) as conn:
            if target_date:
                rows = conn.execute("SELECT product_url FROM queue WHERE target_date >= ? OR target_date = ?", (cutoff_date, target_date)).fetchall()
            else:
                rows = conn.execute("SELECT product_url FROM queue WHERE target_date >= ?", (cutoff_date,)).fetchall()
        recent_urls = [row[0] for row in rows if row[0]]
        recent_url_set = set(recent_urls)
        seen_by_method = {m: set() for m in methods}
        # Cache expensive history checks across methods, not the candidate's ownership.
        history_cache = {}
        blocked_list = blocked_terms or []

        def _collect_dedup_candidates(nodes, bucket_label, method_key):
            kept = []
            reject = method_stats[method_key]["rejections"]
            for raw_offer in nodes:
                if not isinstance(raw_offer, dict):
                    reject["dados_invalidos"] += 1
                    continue
                iid = self._curation_item_id(raw_offer.get("itemId"))
                title = raw_offer.get("productName")
                if not iid or not isinstance(title, str) or not title.strip():
                    reject["dados_invalidos"] += 1
                    continue
                if iid in seen_by_method[method_key]:
                    reject["duplicado_no_metodo"] += 1
                    continue
                # Deduplicate inside a source, never reserve IDs globally here.
                seen_by_method[method_key].add(iid)
                title = title.strip()
                shop = raw_offer.get("shopName") or ""
                if not isinstance(shop, str):
                    reject["dados_invalidos"] += 1
                    continue
                if self._is_title_blocked(title, blocked_list) or self._is_title_blocked(shop, blocked_list):
                    reject["termo_bloqueado"] += 1
                    continue
                reason = self._quality_rejection(raw_offer, min_price, max_price, min_discount, min_commission)
                if reason:
                    reject[reason] += 1
                    continue
                product_url = raw_offer.get("productLink") or raw_offer.get("offerLink")
                if not isinstance(product_url, str) or not product_url.strip():
                    reject["link_ausente"] += 1
                    continue
                key = (iid, title, product_url)
                if key not in history_cache:
                    if product_url in recent_url_set or any(iid in url for url in recent_urls):
                        history_cache[key] = "produto_recente"
                    else:
                        duplicate, _ = is_product_recently_used_or_blocked(
                            candidate_title=title, candidate_url=product_url,
                            days=dedup_days, threshold=dedup_threshold,
                            extra_accepted_titles=[], preloaded_db_profiles=preloaded_profiles,
                        )
                        history_cache[key] = "similaridade_historico" if duplicate else None
                if history_cache[key]:
                    reject[history_cache[key]] += 1
                    continue
                # Keep a separate dictionary for each method: source labels must not overwrite each other.
                offer = dict(raw_offer)
                offer["priceDiscountRate"] = int(float(offer.get("priceDiscountRate") or 0))
                offer["sales"] = int(float(offer.get("sales") or 0))
                offer["_source_method"] = method_key
                offer["_source_bucket"] = bucket_label
                kept.append(offer)
            return kept

        # 1. Coleta enxuta por método ativo
        raw_candidates_by_method: dict[str, list[dict]] = {m: [] for m in methods}

        def _collect_ranked_pages(method_key, bucket_label, fetch_page, page_pool, limit=50, max_calls=3):
            # Rotate independently by method; a full raw page is not a full eligible pool.
            cursor_key = f"shopee_method_next_page_{method_key}"
            page = self._discovery_page(cursor_key, page_pool)
            entry = method_stats[method_key]
            pool = raw_candidates_by_method[method_key]
            queried = set()
            # At most three logical queries per method (existing HTTP retry policy applies).
            # Keep the existing query parameters, limits and commercial/history filters.
            for _ in range(max_calls):
                if page in queried:
                    break
                queried.add(page)
                previous_errors = entry["errors"]
                nodes, has_next = fetch_page(page=page, limit=limit)
                if entry["errors"] > previous_errors:
                    # Do not interpret an API failure as exhaustion or advance the cursor.
                    if entry["queries"]:
                        entry["queries"][-1].update({"next_page": page, "cursor_reason": "erro: cursor preservado"})
                    logger.warning("[SHOPEE][%s][%s] página %s falhou; cursor preservado", method_key.upper(), trace["scope"], page)
                    break
                random.shuffle(nodes)
                approved = _collect_dedup_candidates(nodes, bucket_label, method_key)
                pool.extend(approved)
                next_page = page + 1 if has_next and page < page_pool else 1
                self._discovery_save(cursor_key, next_page)
                if entry["queries"]:
                    entry["queries"][-1]["next_page"] = next_page
                    entry["queries"][-1]["cursor_reason"] = "avanço" if next_page > page else ("limite do rodízio" if has_next else "fim informado pela API")
                logger.info(
                    "[SHOPEE][%s] Página %s: %s recebidos, %s elegíveis novos, "
                    "%s/%s candidatos; próxima página %s",
                    method_key.upper(), page, len(nodes), len(approved),
                    len(pool), per_method_quota, next_page,
                )
                if novel_count(pool) >= per_method_quota or next_page in queried:
                    break
                page = next_page
            random.shuffle(pool)

        for m_key in shuffled_methods:
            trace["active"] = method_stats[m_key]
            started_method = time.perf_counter()
            if m_key == "top_offers":
                _collect_ranked_pages(
                    m_key, "Top Ofertas", self.get_top_performing_offers, 15
                )

            elif m_key == "high_commission":
                _collect_ranked_pages(
                    m_key, "Maior Comissão", self.get_high_commission_offers, 10
                )

            elif m_key == "key_sellers":
                _collect_ranked_pages(m_key, "Key Sellers", self.get_key_seller_offers, 3, limit=20, max_calls=2)

            elif m_key == "partner_shops":
                nodes = self.get_random_partner_shop_offers(
                    shops_to_pick=max(2, min(4, per_method_quota)),
                    limit_per_shop=15,
                    blocked_terms=blocked_list,
                )
                random.shuffle(nodes)
                raw_candidates_by_method[m_key].extend(
                    _collect_dedup_candidates(nodes, "Lojas Parceiras", m_key)
                )

            elif m_key == "categories":
                try:
                    catalog = load_catalog()
                    selected, unresolved = resolve_selection((categories_csv or "").split(","), catalog)
                    trace["category_catalog"] = catalog
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    logger.error("Catálogo Shopee indisponível: %s", exc)
                    catalog, selected, unresolved = {}, [], ["Catálogo indisponível"]
                if unresolved:
                    logger.warning("Categorias Shopee não resolvidas: %s", unresolved)
                if not selected:
                    method_stats[m_key]["unavailable_reason"] = "Nenhuma categoria válida selecionada"
                budget = min(30, max(3, per_method_quota * 2))
                # Stable independent cursor for every selected anchor and actual query category.
                selected.sort(key=lambda n: n["id"])
                anchor_ids = [n["id"] for n in selected]
                anchor_key = "shopee_category_next_anchor"
                next_anchor = self._discovery_value(anchor_key)
                if next_anchor in list(map(str, anchor_ids)):
                    i = list(map(str, anchor_ids)).index(next_anchor)
                    selected = selected[i:] + selected[:i]
                targets = {}
                for anchor in selected:
                    path = anchor["path_ids"]
                    children = [n for n in catalog.values() if len(path) < n["level"] <= 3 and n["path_ids"][:len(path)] == path]
                    # Explore direct children first, then level 3; never cross selected hierarchy.
                    children.sort(key=lambda n: (n["level"], n["id"]))
                    targets[anchor["id"]] = [anchor] + children
                pending = deque(selected)
                queried = set()
                pools = {a["id"]: [] for a in selected}
                diagnostics = {}
                per_anchor_calls = Counter()
                target_positions = {}
                for a in selected:
                    aid = a["id"]
                    options = targets[aid]
                    cursor = self._discovery_value(f"shopee_category_next_target_{aid}")
                    target_positions[aid] = next((i for i, n in enumerate(options) if str(n["id"]) == cursor), 0)
                while pending and budget > 0:
                    anchor = pending.popleft()
                    aid = anchor["id"]
                    options = targets[aid]
                    # At most one round through each target's pages in this run.
                    choice = None
                    for offset in range(len(options)):
                        pos = (target_positions[aid] + offset) % len(options)
                        cat = options[pos]
                        cid = cat["id"]
                        page_key = f"shopee_category_next_page_{cid}"
                        page = self._discovery_page(page_key, 3)
                        if (cid, page) not in queried:
                            choice = (pos, cat, cid, page_key, page)
                            break
                    if choice is None:
                        continue
                    pos, cat, cid, page_key, page = choice
                    queried.add((cid, page))
                    label = " > ".join(cat["path_names"])
                    entry = diagnostics.setdefault(str(cid), {"name": label, "anchor": " > ".join(anchor["path_names"]), "pages": 0, "page_numbers": [], "received": 0, "compatible": 0, "candidates": 0, "errors": 0})
                    budget -= 1
                    per_anchor_calls[aid] += 1
                    if per_anchor_calls[aid] == 1 and anchor_ids:
                        self._discovery_save(anchor_key, anchor_ids[(anchor_ids.index(aid) + 1) % len(anchor_ids)])
                    entry["pages"] += 1
                    entry["page_numbers"].append(page)
                    before_received = method_stats[m_key]["received"]
                    try:
                        nodes, has_next = self.get_offers_by_category(cid, page=page)
                    except RuntimeError as exc:
                        entry["errors"] += 1
                        logger.warning("%s; cursor preservado em %s", exc, page)
                        # Preserve the failed target's page, but rotate the anchor's next target
                        # so an unavailable descendant cannot monopolize subsequent simulations.
                        next_pos = (pos + 1) % len(options)
                        target_positions[aid] = next_pos
                        self._discovery_save(f"shopee_category_next_target_{aid}", options[next_pos]["id"])
                        if method_stats[m_key]["queries"]:
                            method_stats[m_key]["queries"][-1].update({"next_page": page, "cursor_reason": "erro: cursor preservado", "anchor_id": aid, "next_category_id": options[next_pos]["id"]})
                        # No retry or reset of a failed query; other selected anchors continue.
                        continue
                    entry["received"] += method_stats[m_key]["received"] - before_received
                    entry["compatible"] += len(nodes)
                    random.shuffle(nodes)
                    kept = _collect_dedup_candidates(nodes, label, m_key)
                    for offer in kept:
                        offer["_source_anchor_id"] = aid
                        offer["_source_category_id"] = cid
                    pools[aid].extend(kept)
                    entry["candidates"] += len(kept)
                    next_page = page + 1 if has_next and page < 3 else 1
                    self._discovery_save(page_key, next_page)
                    next_pos = (pos + 1) % len(options)
                    target_positions[aid] = next_pos
                    self._discovery_save(f"shopee_category_next_target_{aid}", options[next_pos]["id"])
                    reason = "avanço" if next_page > page else ("limite do rodízio" if has_next else "fim informado pela API")
                    if method_stats[m_key]["queries"]:
                        method_stats[m_key]["queries"][-1].update({"next_page": next_page, "cursor_reason": reason, "anchor_id": aid, "next_category_id": options[next_pos]["id"]})
                    logger.info("[SHOPEE][CATEGORIES][%s] alvo=%s página=%s próxima=%s (%s) próximo alvo=%s", trace["scope"], cid, page, next_page, reason, options[next_pos]["id"])
                    quota = max(2, math.ceil(per_method_quota / max(1, len(selected))))
                    if novel_count(pools[aid]) < quota and per_anchor_calls[aid] < 3:
                        pending.append(anchor)
                queues = [deque(pool) for pool in pools.values() if pool]
                while queues:
                    for queue in queues:
                        raw_candidates_by_method[m_key].append(queue.popleft())
                    queues = [queue for queue in queues if queue]
                if stats_out is not None:
                    stats_out["category_diagnostics"] = diagnostics
                    stats_out["unresolved_categories"] = unresolved

            elif m_key == "keywords":
                if not keywords:
                    method_stats[m_key]["unavailable_reason"] = "Nenhuma palavra-chave configurada"
                # Stable per-term page cursors and round-robin across terms; bounded calls.
                terms = list(dict.fromkeys(k.casefold() for k in keywords))
                term_key = "shopee_keyword_next_term"
                term_cursor = self._discovery_value(term_key)
                if term_cursor in terms:
                    offset = terms.index(term_cursor)
                    terms = terms[offset:] + terms[:offset]
                pending_terms = deque(terms)
                term_calls = Counter()
                queried_terms = set()
                budget = min(12, max(3, per_method_quota))
                pool = raw_candidates_by_method[m_key]
                while pending_terms and budget > 0:
                    kw = pending_terms.popleft()
                    key = "shopee_keyword_next_page_" + hashlib.sha256(kw.encode()).hexdigest()[:20]
                    page = self._discovery_page(key, 4)
                    if (kw, page) in queried_terms:
                        continue
                    queried_terms.add((kw, page))
                    budget -= 1
                    term_calls[kw] += 1
                    before = method_stats[m_key]["errors"]
                    nodes, has_next = self.get_best_selling_offers(keyword=kw, page=page, limit=50)
                    if term_calls[kw] == 1:
                        self._discovery_save(term_key, terms[(terms.index(kw) + 1) % len(terms)])
                    if method_stats[m_key]["errors"] > before:
                        if method_stats[m_key]["queries"]:
                            method_stats[m_key]["queries"][-1].update({"next_page": page, "cursor_reason": "erro: cursor preservado"})
                        continue
                    random.shuffle(nodes)
                    pool.extend(_collect_dedup_candidates(nodes, f"Busca: {kw.title()}", m_key))
                    next_page = page + 1 if has_next and page < 4 else 1
                    self._discovery_save(key, next_page)
                    if method_stats[m_key]["queries"]:
                        method_stats[m_key]["queries"][-1].update({"next_page": next_page, "cursor_reason": "avanço" if next_page > page else ("limite do rodízio" if has_next else "fim informado pela API")})
                    if novel_count(pool) >= per_method_quota:
                        break
                    if term_calls[kw] < 3 and (kw, next_page) not in queried_terms:
                        pending_terms.append(kw)
                random.shuffle(pool)
            method_stats[m_key]["elapsed_ms"] = round((time.perf_counter() - started_method) * 1000, 1)

        trace["active"] = None

        # Allocate slots round-robin, not entire pools. IDs are only consumed upon selection.
        approved_by_method = raw_candidates_by_method
        membership = Counter(
            self._curation_item_id(o.get("itemId"))
            for pool in approved_by_method.values() for o in pool
        )
        remaining = {m: list(pool) for m, pool in approved_by_method.items()}
        chosen_ids = set()
        chosen_titles = []
        final_interleaved = []
        sellers = Counter()
        roots = Counter()
        subcategories = Counter()
        product_types = Counter()
        buckets = Counter()
        final_counts = Counter()
        similarity_rejected = {m: set() for m in methods}

        def identity(offer):
            sid = self._curation_item_id(offer.get("shopId"))
            name = (offer.get("shopName") or "").strip().casefold()
            seller = ("id", sid) if sid else (("name", name) if name else None)
            ids = offer.get("productCatIds")
            path = tuple(str(i) for i in ids if str(i).isdecimal() and int(i) > 0) if isinstance(ids, list) else ()
            root = path[0] if path else None
            subcat = path[:2] if len(path) > 1 else None
            ptype = self._extract_product_type_key(offer["productName"])
            return seller, root, subcat, (root, ptype) if ptype else None

        # Compute normalized seller/category/type only once per eligible candidate.
        identities = {id(o): identity(o) for pool in approved_by_method.values() for o in pool}

        def pick(method):
            pool = remaining[method]
            while pool:
                # Same source bucket balance is useful for multiple marked categories/keywords.
                pool[:] = [o for o in pool if self._curation_item_id(o.get("itemId")) not in chosen_ids]
                if not pool:
                    return False
                def preference(o):
                    seller, root, subcat, ptype = identities[id(o)]
                    iid = self._curation_item_id(o.get("itemId"))
                    return (iid in history_ids, membership[iid], buckets[(method, o.get("_source_anchor_id", o["_source_bucket"]))],
                            sellers[seller] if seller else 0,
                            subcategories[subcat] if subcat else 0,
                            roots[root] if root else 0,
                            product_types[ptype] if ptype else 0)
                index = min(range(len(pool)), key=lambda i: preference(pool[i]))
                offer = pool.pop(index)
                iid = self._curation_item_id(offer.get("itemId"))
                title = offer["productName"].strip()
                url = offer.get("productLink") or offer.get("offerLink")
                if chosen_titles:
                    duplicate, _ = is_product_recently_used_or_blocked(
                        candidate_title=title, candidate_url=url,
                        days=dedup_days, threshold=dedup_threshold,
                        extra_accepted_titles=chosen_titles,
                        preloaded_db_profiles=[],
                    )
                    if duplicate:
                        similarity_rejected[method].add(iid)
                        continue
                chosen_ids.add(iid)
                chosen_titles.append(title)
                final_interleaved.append(offer)
                final_counts[method] += 1
                seller, root, subcat, ptype = identities[id(offer)]
                if seller: sellers[seller] += 1
                if root: roots[root] += 1
                if subcat: subcategories[subcat] += 1
                if ptype: product_types[ptype] += 1
                buckets[(method, offer.get("_source_anchor_id", offer["_source_bucket"]))] += 1
                return True
            return False

        # First respect each planned quota, then distribute unused slots only among approved pools.
        # Exclusive candidates get preference to reduce conflicts between methods.
        while len(final_interleaved) < count:
            progress = False
            # Give scarce pools first choice within each round; random order breaks ties.
            priority = sorted(shuffled_methods, key=lambda m: (
                sum(self._curation_item_id(o.get("itemId")) not in chosen_ids for o in remaining[m])
                / max(1, method_stats[m]["target"] - final_counts[m])
            ))
            for m in priority:
                if len(final_interleaved) >= count:
                    break
                if final_counts[m] < method_stats[m]["target"] and pick(m):
                    progress = True
            if not progress:
                break
        while len(final_interleaved) < count:
            progress = False
            for m in sorted(shuffled_methods, key=lambda m: final_counts[m]):
                if len(final_interleaved) >= count:
                    break
                if pick(m):
                    progress = True
            if not progress:
                break

        approved_ids = set(membership)
        final_buckets = Counter(o["_source_bucket"] for o in final_interleaved)
        rejections = Counter()
        chosen_source = {self._curation_item_id(o.get("itemId")): o["_source_method"] for o in final_interleaved}
        public_methods = {}
        for m in methods:
            entry = method_stats[m]
            approved = approved_by_method[m]
            overlaps = sum(1 for o in approved if self._curation_item_id(o.get("itemId")) in chosen_source and chosen_source[self._curation_item_id(o.get("itemId"))] != m)
            rejections.update(entry["rejections"])
            public_methods[m] = {
                **{k: v for k, v in entry.items() if k not in ("received_ids", "rejections")},
                "unique_received": len(entry["received_ids"]),
                "rejections": dict(entry["rejections"]),
                "approved": len(approved), "selected": final_counts[m],
                "selected_elsewhere": overlaps,
                "similarity_in_batch": len(similarity_rejected[m] - chosen_ids),
                "unused": len(approved) - final_counts[m] - overlaps - len(similarity_rejected[m] - chosen_ids),
            }
            logger.info("[SHOPEE][%s] Recebidos=%s Aprovados=%s Meta=%s Selecionados=%s Consultas=%s Erros=%s",
                        m.upper(), entry["received"], len(approved), entry["target"], final_counts[m], entry["calls"], entry["errors"])
        if stats_out is not None:
            selected_categories = Counter(str(o.get("_source_category_id")) for o in final_interleaved if o.get("_source_method") == "categories")
            for cid, category_entry in stats_out.get("category_diagnostics", {}).items():
                category_entry["selected"] = selected_categories[cid]
            if trace["scope"] == "lab":
                stats_out["_page_history"] = trace["page_records"]
            stats_out.update({
                "skipped_duplicates": sum(rejections.get(k, 0) for k in ("produto_recente", "similaridade_historico", "duplicado_no_metodo", "termo_bloqueado")),
                "accepted_categories": dict(final_buckets),
                "total_pool": len(approved_ids), "relax_level": 0, "methods_used": methods,
                "diagnostics": {
                    "requested": count, "selected": len(final_interleaved), "shortfall": count - len(final_interleaved),
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                    "calls": sum(v["calls"] for v in public_methods.values()),
                    "http_attempts": sum(v["http_attempts"] for v in public_methods.values()),
                    "errors": sum(v["errors"] for v in public_methods.values()),
                    "received": sum(v["received"] for v in public_methods.values()),
                    "unique_received": len(trace["received_ids"]), "approved_unique": len(approved_ids),
                    "approved_memberships": sum(v["approved"] for v in public_methods.values()),
                    "methods": public_methods, "rejections": dict(rejections),
                    "diversity": {"methods": len(final_counts), "active_methods": len(methods),
                                  "roots": len(roots), "subcategories": len(subcategories),
                                  "sellers": len(sellers), "unknown_seller": len(final_interleaved)-sum(sellers.values()),
                                  "max_per_seller": max(sellers.values(), default=0),
                                  "duplicate_ids": len(final_interleaved)-len(chosen_ids)},
                    "discovery": {"scope": trace["scope"], "history_runs": len(trace["history"]),
                                  "history_unique": len(history_ids), "new_selected": len(chosen_ids - history_ids),
                                  "repeated_selected": len(chosen_ids & history_ids),
                                  "novelty_pct": round(100 * len(chosen_ids - history_ids) / len(chosen_ids), 1) if trace["history"] and chosen_ids else None,
                                  "repeated_last_run": len(chosen_ids & {str(i) for i in trace["history"][-1]["selected_ids"]}) if trace["history"] else None,
                                  "category_targets": len(stats_out.get("category_diagnostics", {})),
                                  "comparable_pages": sum(q.get("overlap_pct") is not None for m in public_methods.values() for q in m["queries"])},
                    "filters": {"min_price": min_price, "max_price": max_price,
                                "min_discount": min_discount, "min_commission": min_commission},
                },
            })
        # No unapproved backup: automatic collection and Laboratory use exactly the same strict pool.
        return final_interleaved, []

    def simulate_shopee_offers_selection(
        self,
        count: int = 10,
        target_date: str | None = None,
        categories_override: list[str] | None = None,
        keywords_override: str | None = None,
        methods_override: list[str] | None = None,
    ) -> dict:
        t0 = time.perf_counter()
        if not target_date:
            target_date = datetime.now(cuiaba_tz).strftime("%Y-%m-%d")

        active_methods = (
            methods_override if methods_override else self.get_active_search_methods()
        )

        if categories_override is not None:
            target_categories_csv = ", ".join(map(str, categories_override))
        else:
            target_categories_csv = get_config("shopee_target_categories") or ""

        keywords_csv = (
            keywords_override
            if keywords_override is not None
            else (get_config("auto_keywords") or "")
        )

        global_blocked = get_config("dedup_blocked_terms") or ""
        shopee_blocked = get_config("shopee_blocked_terms") or ""
        combined_blocked = [
            t.strip()
            for t in re.split(r"[,;\n]+", f"{global_blocked},{shopee_blocked}")
            if t.strip()
        ]

        dedup_days = int(get_config("dedup_history_days") or "7")
        dedup_threshold = float(get_config("dedup_similarity_threshold") or "60")

        stats: dict = {}
        simulation_history = self._load_lab_history()
        final_offers, _ = self._harvest_by_methods(
            count=count,
            target_date=target_date,
            dedup_days=dedup_days,
            dedup_threshold=dedup_threshold,
            active_methods=active_methods,
            categories_csv=target_categories_csv,
            keywords_csv=keywords_csv,
            blocked_terms=combined_blocked,
            stats_out=stats,
            simulation_history=simulation_history,
        )

        items_formatted = []
        for offer in final_offers:
            item_id = offer.get("itemId")
            product_url = (
                offer.get("productLink")
                or offer.get("offerLink")
                or f"https://shopee.com.br/product/0/{item_id}"
            )
            aff_link = offer.get("offerLink") or product_url
            preview_msg = self.format_product_message(
                offer, aff_link, include_ai_hook=False
            )
            items_formatted.append(
                {
                    "item_id": item_id,
                    "title": offer.get("productName") or "Produto Shopee",
                    "product_url": product_url,
                    "affiliate_url": aff_link,
                    "image_url": offer.get("imageUrl") or "",
                    "price_min": float(offer.get("priceMin") or 0),
                    "price_max": float(offer.get("priceMax") or 0),
                    "discount_pct": int(float(offer.get("priceDiscountRate") or 0)),
                    "commission_pct": self._commission_to_pct(
                        offer.get("commissionRate")
                    ),
                    "rating": float(offer.get("ratingStar") or 0),
                    "sales": int(float(offer.get("sales") or 0)),
                    "category_name": offer.get("_source_bucket", "Shopee"),
                    "source_method": offer.get("_source_method", ""),
                    "shop_name": offer.get("shopName") or "",
                    "shop_id": offer.get("shopId"),
                    "preview_message": preview_msg,
                    "raw_offer": offer,
                }
            )

        self._save_lab_history({iid for o in final_offers if (iid := self._curation_item_id(o.get("itemId")))}, stats.get("_page_history", []))
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "elapsed_ms": elapsed_ms,
            "total_pool": stats.get("total_pool", 0),
            "relax_level": stats.get("relax_level", 0),
            "skipped_duplicates": stats.get("skipped_duplicates", 0),
            "accepted_categories": stats.get("accepted_categories", {}),
            "category_diagnostics": stats.get("category_diagnostics", {}),
            "unresolved_categories": stats.get("unresolved_categories", []),
            "diagnostics": stats.get("diagnostics", {}),
            "items": items_formatted,
        }

    def enqueue_simulated_shopee_item(
        self, cand: dict, target_date: str, priority: int = 0
    ) -> bool:
        try:
            raw_offer = cand.get("raw_offer") or {}
            product_url = cand["product_url"]
            aff_link = (
                cand.get("affiliate_url")
                or self.generate_short_link(product_url)
                or product_url
            )
            msg = self.format_product_message(raw_offer, aff_link, include_ai_hook=True)
            add_to_queue(
                store="Shopee",
                product_url=product_url,
                message=msg,
                media_url=cand.get("image_url"),
                media_type="image",
                priority=priority,
                target_date=target_date,
                category=cand.get("category_name", "Shopee: Laboratório"),
            )
            return True
        except Exception as e:
            logger.error(f"Erro ao enfileirar item do Laboratório Shopee: {e}")
            return False

    def generate_auto_offers_to_queue(
        self,
        count: int = 15,
        target_date: str | None = None,
        keywords_csv: str | None = None,
    ) -> int:
        if not target_date:
            target_date = datetime.now(cuiaba_tz).strftime("%Y-%m-%d")

        if keywords_csv is None:
            keywords_csv = get_config("auto_keywords") or ""

        active_methods = self.get_active_search_methods()
        target_categories_csv = get_config("shopee_target_categories") or ""

        global_blocked = get_config("dedup_blocked_terms") or ""
        shopee_blocked = get_config("shopee_blocked_terms") or ""
        combined_blocked = [
            t.strip()
            for t in re.split(r"[,;\n]+", f"{global_blocked},{shopee_blocked}")
            if t.strip()
        ]

        dedup_days = int(get_config("dedup_history_days") or "7")
        dedup_threshold = float(get_config("dedup_similarity_threshold") or "60")

        logger.info(
            f"🔎 Iniciando busca Shopee: meta={count} | Métodos={active_methods}..."
        )
        t_harvest_start = time.perf_counter()
        stats: dict = {}
        final_offers, _ = self._harvest_by_methods(
            count=count,
            target_date=target_date,
            dedup_days=dedup_days,
            dedup_threshold=dedup_threshold,
            active_methods=active_methods,
            categories_csv=target_categories_csv,
            keywords_csv=keywords_csv,
            blocked_terms=combined_blocked,
            stats_out=stats,
        )
        t_harvest = time.perf_counter() - t_harvest_start
        t_format_start = time.perf_counter()

        if len(final_offers) < count:
            logger.info("Shopee: %s/%s ofertas elegíveis. Filtros preservados; sem fallback.", len(final_offers), count)

        added = 0
        for offer in final_offers:
            item_id = offer.get("itemId")
            product_url = (
                offer.get("productLink")
                or offer.get("offerLink")
                or f"https://shopee.com.br/product/0/{item_id}"
            )
            if is_offer_recent(product_url, item_id=item_id, days=dedup_days, target_date=target_date):
                logger.info("Shopee: oferta %s tornou-se recente antes do enfileiramento", item_id)
                continue
            aff_link = (
                offer.get("offerLink")
                or self.generate_short_link(product_url)
                or product_url
            )

            msg = self.format_product_message(offer, aff_link)
            media_url = offer.get("imageUrl")
            category_name = offer.get("_source_bucket", "Shopee")

            add_to_queue(
                store="Shopee",
                product_url=product_url,
                message=msg,
                media_url=media_url,
                media_type="image",
                priority=0,
                target_date=target_date,
                category=category_name,
            )
            added += 1

        t_format = time.perf_counter() - t_format_start
        logger.info(
            f"✅ Shopee Auto concluído: {added}/{count} ofertas ({target_date}) | "
            f"⏱️ Busca={t_harvest:.1f}s | Format+IA={t_format:.1f}s | Origens={stats.get('accepted_categories', {})}"
        )
        return added

    def get_sales_report(self, days: int = 30) -> dict:
        now_dt = datetime.now(cuiaba_tz)
        start_dt = now_dt - timedelta(days=days)
        purchase_time_start = int(start_dt.timestamp())
        purchase_time_end = int(now_dt.timestamp())

        query_full = f"""query {{
            conversionReport(purchaseTimeStart: {purchase_time_start}, purchaseTimeEnd: {purchase_time_end}, limit: 100) {{
                nodes {{
                    conversionId
                    purchaseTime
                    totalCommission
                    netCommission
                    buyerType
                    orders {{
                        orderId
                        orderStatus
                        items {{
                            itemId
                            itemName
                            itemPrice
                            actualAmount
                            qty
                            itemTotalCommission
                            imageUrl
                        }}
                    }}
                }}
                pageInfo {{
                    hasNextPage
                }}
            }}
        }}"""

        query_minimal = f"""query {{
            conversionReport(purchaseTimeStart: {purchase_time_start}, purchaseTimeEnd: {purchase_time_end}, limit: 100) {{
                nodes {{
                    conversionId
                    purchaseTime
                    totalCommission
                    orders {{
                        orderId
                        orderStatus
                        items {{
                            itemName
                            actualAmount
                            qty
                        }}
                    }}
                }}
            }}
        }}"""

        data = self._graphql_request(query_full)
        if not data or "conversionReport" not in data:
            data = self._graphql_request(query_minimal)

        nodes = (data.get("conversionReport") or {}).get("nodes") or []

        orders_list = []
        total_orders = 0
        pending_orders = 0
        completed_orders = 0
        cancelled_orders = 0
        total_gmv = 0.0
        total_commission_valid = 0.0
        completed_commission = 0.0
        pending_commission = 0.0

        def _to_float(val) -> float:
            if val is None or val == "":
                return 0.0
            try:
                return float(str(val).replace(",", "."))
            except Exception:
                return 0.0

        for node in nodes:
            p_time = node.get("purchaseTime")
            if p_time:
                try:
                    dt_str = datetime.fromtimestamp(int(p_time), tz=cuiaba_tz).strftime(
                        "%d/%m/%Y %H:%M"
                    )
                except Exception:
                    dt_str = str(p_time)
            else:
                dt_str = "-"

            conv_comm = _to_float(
                node.get("netCommission") or node.get("totalCommission")
            )
            node_orders = node.get("orders") or []

            if not node_orders:
                total_orders += 1
                pending_orders += 1
                total_commission_valid += conv_comm
                pending_commission += conv_comm
                orders_list.append(
                    {
                        "platform": "Shopee",
                        "order_id": str(node.get("conversionId") or "N/A"),
                        "purchase_time": dt_str,
                        "raw_ts": int(p_time or 0),
                        "status": "PENDING",
                        "status_label": "Pendente",
                        "items_summary": "Pedido registrado na conversão",
                        "items_count": 1,
                        "order_amount": 0.0,
                        "commission": conv_comm,
                        "buyer_type": node.get("buyerType") or "-",
                    }
                )
                continue

            for ord_obj in node_orders:
                order_id = ord_obj.get("orderId") or node.get("conversionId") or "N/A"
                raw_status = (ord_obj.get("orderStatus") or "PENDING").upper()
                items = ord_obj.get("items") or []

                order_gmv = 0.0
                items_comm = 0.0
                item_names = []
                total_qty = 0

                for it in items:
                    qty = int(it.get("qty") or 1)
                    total_qty += qty
                    actual_amt = _to_float(
                        it.get("actualAmount") or it.get("itemPrice")
                    )
                    order_gmv += actual_amt
                    items_comm += _to_float(it.get("itemTotalCommission"))
                    nm = (it.get("itemName") or "Produto Shopee").strip()
                    item_names.append(f"{qty}x {nm}")

                order_comm = (
                    items_comm
                    if items_comm > 0
                    else (conv_comm / max(1, len(node_orders)))
                )

                is_cancelled = any(
                    k in raw_status
                    for k in ("CANCEL", "INVALID", "UNPAID", "RETURN", "REJECT")
                )
                is_completed = any(
                    k in raw_status
                    for k in ("COMPLETE", "COMPLETED", "APPROVED", "PAID")
                )

                total_orders += 1
                if is_cancelled:
                    cancelled_orders += 1
                    status_label = "Cancelado"
                elif is_completed:
                    completed_orders += 1
                    status_label = "Concluído"
                    total_gmv += order_gmv
                    total_commission_valid += order_comm
                    completed_commission += order_comm
                else:
                    pending_orders += 1
                    status_label = "Pendente"
                    total_gmv += order_gmv
                    total_commission_valid += order_comm
                    pending_commission += order_comm

                orders_list.append(
                    {
                        "platform": "Shopee",
                        "order_id": str(order_id),
                        "purchase_time": dt_str,
                        "raw_ts": int(p_time or 0),
                        "status": raw_status,
                        "status_label": status_label,
                        "items_summary": (
                            " | ".join(item_names) if item_names else "Item Shopee"
                        ),
                        "items_count": total_qty or 1,
                        "order_amount": round(order_gmv, 2),
                        "commission": round(order_comm, 2),
                        "buyer_type": node.get("buyerType") or "-",
                    }
                )

        orders_list.sort(key=lambda x: x["raw_ts"], reverse=True)

        return {
            "days": days,
            "total_orders": total_orders,
            "pending_orders": pending_orders,
            "completed_orders": completed_orders,
            "cancelled_orders": cancelled_orders,
            "total_gmv": round(total_gmv, 2),
            "total_commission": round(total_commission_valid, 2),
            "completed_commission": round(completed_commission, 2),
            "pending_commission": round(pending_commission, 2),
            "orders": orders_list,
        }
