"""
Motor de busca automática da Amazon Brasil (Bestsellers + Deals).
- Coleta anônima sem credenciais de afiliado; respeita bloqueios HTTP
- Sincronização dinâmica de departamentos e subcategorias com snapshot SQLite
- Deals: parser direto por "productSearchResponse" (resiliente a /deals e /blackfriday)
- Bestsellers: busca direta por categoria selecionada + enriquecimento sob demanda
- Bloqueio automático de produtos indisponíveis/esgotados na coleta, enriquecimento e enfileiramento
- Simulação (dry-run) para o laboratório e conversão com detecção real de fallback
"""

import html
import json
import logging
import math
import random
import re
import time
from datetime import datetime, timedelta, timezone

from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlsplit, urlunsplit, urlencode, quote, parse_qsl
import sqlite3
from contextlib import closing
import threading
from dotenv import load_dotenv

import amazon_service
import offer_comparator
from database import (
    DB_NAME,
    add_to_queue,
    get_config,
    update_config,
    get_amazon_cached_product,
    save_amazon_cached_product,
)

load_dotenv()

logger = logging.getLogger(__name__)
CUIABA_TZ = timezone(timedelta(hours=-4))

BESTSELLERS_URL = "https://www.amazon.com.br/gp/bestsellers"
DEALS_URL = "https://www.amazon.com.br/deals"

AMAZON_CATEGORIES = {
    "eletronicos": {
        "label": "Eletrônicos",
        "best": "electronics",
        "deal": "deals-collection-eletronicos",
    },
    "eletrodomesticos": {
        "label": "Eletrodomésticos",
        "best": "appliances",
        "deal": "deals-collection-eletro",
    },
    "celulares": {
        "label": "Celulares",
        "best": None,
        "deal": "deals-collection-celular",
    },
    "computadores": {
        "label": "Computadores e Informática",
        "best": "computers",
        "deal": "deals-collection-computadores",
    },
    "casa": {"label": "Casa", "best": "home", "deal": "deals-collection-casa"},
    "cozinha": {
        "label": "Cozinha",
        "best": "kitchen",
        "deal": "deals-collection-cozinha",
    },
    "moveis": {
        "label": "Móveis",
        "best": "furniture",
        "deal": "deals-collection-moveis",
    },
    "ferramentas": {
        "label": "Ferramentas e Construção",
        "best": "hi",
        "deal": "deals-collection-tools",
    },
    "beleza": {"label": "Beleza", "best": "beauty", "deal": "deals-collection-beauty"},
    "saude": {
        "label": "Saúde e Bem-Estar",
        "best": "hpc",
        "deal": "deals-collection-personal-care",
    },
    "moda": {"label": "Moda", "best": "fashion", "deal": "deals-collection-fashion"},
    "esporte": {
        "label": "Esporte",
        "best": "sports",
        "deal": "deals-collection-sports",
    },
    "brinquedos": {
        "label": "Brinquedos e Jogos",
        "best": "toys",
        "deal": "deals-collection-toys-and-games",
    },
    "bebes": {
        "label": "Bebês",
        "best": "baby-products",
        "deal": "deals-collection-baby",
    },
    "petshop": {
        "label": "Pet Shop",
        "best": "pet-products",
        "deal": "deals-collection-petshophub",
    },
    "livros": {"label": "Livros", "best": "books", "deal": "deals-collection-books"},
    "alimentos": {
        "label": "Alimentos e Bebidas",
        "best": "grocery",
        "deal": "deals-collection-grocery",
    },
    "automotivo": {
        "label": "Automotivo",
        "best": "automotive",
        "deal": "deals-collection-automotive",
    },
    "games": {
        "label": "Games e Consoles",
        "best": "videogames",
        "deal": "deals-collection-game",
    },
    "instrumentos": {
        "label": "Instrumentos Musicais",
        "best": "musical-instruments",
        "deal": None,
    },
    "jardim": {
        "label": "Jardim e Piscina",
        "best": "lawn-and-garden",
        "deal": "deals-collection-jardim",
    },
    "papelaria": {"label": "Papelaria e Escritório", "best": "office", "deal": None},
    "dispositivos": {
        "label": "Dispositivos Amazon",
        "best": "amazon-devices",
        "deal": None,
    },
    "cd_vinil": {"label": "CD e Vinil", "best": "music", "deal": None},
}

DEFAULT_CATEGORIES = ""

PRODUCT_TYPE_TO_SLUG = {
    "INCONTINENCE_PROTECTOR": "bebes",
    "SHAMPOO": "beleza",
    "SKIN_MOISTURIZER": "beleza",
    "CLEANING_AGENT": "casa",
    "TOILET_PAPER": "casa",
    "AIR_FRYER": "cozinha",
    "TELEVISION": "eletronicos",
    "CELLULAR_PHONE": "celulares",
    "NOTEBOOK_COMPUTER": "computadores",
    "ELECTRIC_FAN": "casa",
    "WASHER": "eletrodomesticos",
    "AIR_CONDITIONER": "eletrodomesticos",
    "SPIRITS": "alimentos",
    "ANIMAL_LITTER": "petshop",
}

PRODUCT_SYMBOL_TO_SLUG = {
    "gl_kitchen": "cozinha",
    "gl_home": "casa",
    "gl_home_entertainment": "eletronicos",
    "gl_major_appliances": "eletrodomesticos",
    "gl_wireless": "celulares",
    "gl_pc": "computadores",
    "gl_wine": "alimentos",
    "gl_luxury_beauty": "beleza",
    "gl_pet_products": "petshop",
    "gl_books": "livros",
    "gl_toys": "brinquedos",
    "gl_sports": "esporte",
    "gl_automotive": "automotivo",
    "gl_furniture": "moveis",
    "gl_office_products": "papelaria",
    "gl_shoes": "moda",
    "gl_apparel": "moda",
    "gl_watches": "moda",
    "gl_jewelry": "moda",
    "gl_lawn_and_garden": "jardim",
    "gl_video_games": "games",
    "gl_musical_instruments": "instrumentos",
}

DEPT_ID_TO_SLUG = {
    "18991079011": "alimentos",
    "18991080011": "alimentos",
    "19778003011": "alimentos",
    "18914209011": "automotivo",
    "18914210011": "automotivo",
    "17242603011": "bebes",
    "17242604011": "bebes",
    "16194414011": "beleza",
    "16194415011": "beleza",
    "24068399011": "beleza",
    "16194300011": "brinquedos",
    "16194301011": "brinquedos",
    "16191000011": "casa",
    "16191001011": "casa",
    "16339926011": "computadores",
    "16339927011": "computadores",
    "16957125011": "cozinha",
    "16957126011": "cozinha",
    "16333487011": "dispositivos",
    "16522082011": "eletrodomesticos",
    "16522083011": "eletrodomesticos",
    "17124722011": "eletrodomesticos",
    "16209062011": "eletronicos",
    "16209063011": "eletronicos",
    "16243809011": "eletronicos",
    "16243822011": "eletronicos",
    "7791985011": "games",
    "7791986011": "games",
    "17349396011": "esporte",
    "17349397011": "esporte",
    "16957182011": "ferramentas",
    "16957183011": "ferramentas",
    "18991136011": "petshop",
    "18991137011": "petshop",
    "16957240011": "papelaria",
    "17095637011": "papelaria",
    "17095641011": "papelaria",
    "17095642011": "papelaria",
    "17095643011": "papelaria",
    "6740748011": "livros",
    "7841278011": "livros",
    "5475882011": "livros",
    "5308308011": "livros",
    "17365811011": "moda",
    "17365812011": "moda",
    "18991021011": "jardim",
    "18991022011": "jardim",
    "18991253011": "instrumentos",
    "17100530011": "moveis",
    "17100544011": "saude",
    "18460204011": "saude",
    "16215417011": "saude",
    "16215418011": "saude",
    "16769374011": "saude",
    "16769375011": "saude",
}


# A lista antiga serve somente para preservar os identificadores das preferências.
# Nunca é usada como catálogo de fallback.
_CATEGORY_ALIASES = {
    v["best"]: k for k, v in AMAZON_CATEGORIES.items() if v.get("best")
}
_CATEGORY_CACHE_KEY = "amazon_category_snapshot_v2"
_CATEGORY_SYNC_LOCK = threading.Lock()


def _amazon_get(
    url: str, timeout: int = 25, with_cookie: bool = False, suspend_on_503: bool = True
):
    if with_cookie:
        raise ValueError("Cookies de afiliado são exclusivos do SiteStripe")
    return amazon_service.amazon_anon_get(
        url, timeout=timeout, suspend_on_503=suspend_on_503
    )


def _read_category_snapshot() -> dict:
    try:
        data = json.loads(get_config(_CATEGORY_CACHE_KEY) or "{}")
        if isinstance(data, dict) and isinstance(data.get("categories"), dict):
            return data
    except (ValueError, TypeError, sqlite3.Error):
        logger.warning("Amazon: catálogo persistido inválido ou indisponível")
    return {}


def get_available_amazon_categories() -> dict:
    """Somente o último catálogo sincronizado com sucesso; vazio na primeira execução."""
    return _read_category_snapshot().get("categories", {})


def _parse_category_navigation(
    html_text: str, department: str = "", current_meta: dict | None = None
) -> dict:
    """Extrai departamentos/nós presentes na navegação, não nos cards de produtos."""
    soup = BeautifulSoup(html_text, "html.parser")
    nav = soup.select_one('#zg_browseRoot, #zg_browseRootContainer, [role="tree"]')
    if nav is None:
        nav = soup.select_one("#zg-left-col")
    if nav is None:
        return {}
    # A navegação real usa listas irmãs aninhadas após o item selecionado.
    # Em uma subcategoria, links de ancestrais não são novos filhos.
    scope = nav
    if department:
        current_meta = current_meta or {}
        selected = nav.select_one('[aria-current="page"], .zg-selected')
        if selected is not None:
            item = selected.find_parent("li")
            if item is None:
                return {}
            label = " ".join(
                str(text).strip()
                for text in selected.find_all(string=True)
                if not any(
                    p.get("aria-hidden") == "true"
                    or "visually-hidden" in " ".join(p.get("class", []))
                    for p in text.parents
                    if p is not selected
                )
            ).strip()
            if (
                label.casefold()
                != str(current_meta.get("label", "")).strip().casefold()
            ):
                return {}
            scope = item.find(["ul", "ol"])
            if scope is None:
                sibling = item.find_next_sibling("li")
                # O próximo item precisa ser um contêiner, não uma categoria irmã.
                if sibling is not None:
                    nested = sibling.find(["ul", "ol"])
                    first_link = sibling.find("a", href=True)
                    if nested is not None and (
                        first_link is None or nested in first_link.parents
                    ):
                        scope = nested
            if scope is None:
                return {}
        elif current_meta.get("browse_node_id") or nav.find(["ul", "ol"]):
            # Sem contexto explícito, não inferir parentesco de nós profundos.
            return {}
        # Compatibilidade com a antiga navegação plana de departamentos.
    result = {}
    for link in scope.select("a[href]"):
        if department and scope is not nav:
            # Somente filhos imediatos; níveis seguintes são sincronizados sob demanda.
            if link.find_parent(["ul", "ol"]) is not scope:
                continue
        url = urlsplit(urljoin(BESTSELLERS_URL, link["href"]))
        if url.scheme != "https" or url.hostname != "www.amazon.com.br":
            continue
        match = re.fullmatch(
            r"/(?:gp/bestsellers|zgbs)/([a-z0-9-]+)(?:/(\d+))?/?(?:/ref=[^/]+)?/?",
            url.path,
        )
        label = " ".join(link.stripped_strings).strip()
        if not match or not label or label.casefold() in {"ver mais", "mais vendidos"}:
            continue
        dept, node = match.groups()
        root = _CATEGORY_ALIASES.get(dept, dept.replace("-", "_"))
        if department and (not node or dept != current_meta.get("best")):
            continue
        if not department and node:
            continue
        key = f"{root}_{node}" if node else root
        if key == department:
            continue
        path = f"/gp/bestsellers/{dept}" + (f"/{node}" if node else "")
        result[key] = {
            "label": label,
            "best": dept,
            "deal": None,
            "browse_node_id": node,
            "parent": department if node else None,
            "url": "https://www.amazon.com.br" + path,
        }
    return result


def fetch_dynamic_amazon_categories(
    department: str = "",
) -> tuple[dict, bool]:
    """
    Sincroniza as categorias da Amazon anonimamente.

    Em caso de falha, preserva o último catálogo válido
    armazenado no banco de dados.
    """

    with _CATEGORY_SYNC_LOCK:
        previous = get_available_amazon_categories()

        logger.info(
            "Amazon: iniciando sincronização | "
            "Departamento=%s | Categorias em cache=%s",
            department or "Todos",
            len(previous),
        )

        try:
            # Valida o departamento solicitado
            if department and department not in previous:
                logger.warning(
                    "Amazon: departamento inválido: %s",
                    department,
                )
                return previous, False

            # Define a URL de consulta
            url = previous[department]["url"] if department else BESTSELLERS_URL

            logger.info(
                "Amazon: consultando %s",
                url,
            )

            started_at = datetime.now(CUIABA_TZ)

            resp = _amazon_get(
                url,
                timeout=20,
                with_cookie=False,
            )

            elapsed = (datetime.now(CUIABA_TZ) - started_at).total_seconds()

            retry_after = getattr(resp, "headers", {}).get("Retry-After")

            logger.info(
                "Amazon: resposta recebida | " "HTTP=%s | Tempo=%.2fs | URL=%s",
                resp.status_code,
                elapsed,
                resp.url,
            )

            # Trata falhas HTTP
            if resp.status_code != 200:
                logger.warning(
                    "Amazon: sincronização interrompida | "
                    "HTTP=%s | Retry-After=%s | "
                    "Categorias preservadas=%s",
                    resp.status_code,
                    retry_after or "Não informado",
                    len(previous),
                )

                return previous, False

            # Detecta respostas de CAPTCHA
            if amazon_service._is_amazon_captcha_page(resp.text):
                logger.warning(
                    "Amazon: CAPTCHA identificado. " "Catálogo anterior preservado."
                )
                return previous, False

            # Extrai categorias do HTML recebido
            cats = _parse_category_navigation(
                resp.text, department, previous.get(department)
            )

            logger.info(
                "Amazon: parser identificou %s categorias",
                len(cats),
            )

            if department:
                children = {k: v for k, v in cats.items() if v["parent"] == department}

                if not children:
                    logger.warning(
                        "Amazon: nenhuma subcategoria " "identificada para %s",
                        department,
                    )
                    return previous, False

                logger.info(
                    "Amazon: %s subcategorias encontradas " "para %s",
                    len(children),
                    department,
                )

                # Não permite que uma resposta transforme um ancestral em filho.
                ancestors = set()
                key = department
                while key in previous and key not in ancestors:
                    ancestors.add(key)
                    key = previous[key].get("parent")
                children = {k: v for k, v in children.items() if k not in ancestors}
                if not children:
                    return previous, False
                cats = {**previous, **children}

            else:
                # Preserva todos os níveis cujo ancestral continua no catálogo.
                while True:
                    descendants = {
                        k: v
                        for k, v in previous.items()
                        if v.get("parent") in cats and k not in cats
                    }
                    if not descendants:
                        break
                    cats.update(descendants)

            # Identifica departamentos principais
            roots = {k for k, v in cats.items() if not v.get("parent")}

            old_roots = {k for k, v in previous.items() if not v.get("parent")}

            # Proteção contra respostas incompletas
            if len(roots) < 3 or (
                old_roots and len(roots & old_roots) < len(old_roots) * 0.7
            ):
                logger.warning(
                    "Amazon: navegação vazia/parcial | "
                    "Departamentos novos=%s | "
                    "Departamentos anteriores=%s | "
                    "Catálogo preservado",
                    len(roots),
                    len(old_roots),
                )

                return previous, False

            # Ordena alfabeticamente
            cats = dict(
                sorted(
                    cats.items(),
                    key=lambda kv: (kv[1]["label"].casefold()),
                )
            )

            updated = datetime.now(CUIABA_TZ).strftime("%d/%m/%Y %H:%M")

            payload = json.dumps(
                {
                    "categories": cats,
                    "updated_at": updated,
                },
                ensure_ascii=False,
            )

            # Persiste catálogo e data na mesma transação
            with closing(sqlite3.connect(DB_NAME, timeout=10)) as conn, conn:

                conn.executemany(
                    """
                    INSERT OR REPLACE INTO config(key, value)
                    VALUES (?, ?)
                    """,
                    [
                        (_CATEGORY_CACHE_KEY, payload),
                        (
                            "amazon_categories_updated_at",
                            updated,
                        ),
                    ],
                )

            logger.info(
                "Amazon: sincronização concluída | "
                "Departamentos=%s | "
                "Total de categorias=%s | "
                "Atualizado em=%s",
                len(roots),
                len(cats),
                updated,
            )

            return cats, True

        except amazon_service.AmazonRequestBlocked as exc:
            logger.warning("Amazon: sincronização suspensa | %s", exc)
            return previous, False
        except Exception:
            logger.exception(
                "Amazon: falha na sincronização. " "Catálogo anterior preservado."
            )

            return previous, False


def _selected_catalog_keys(selected: list[str]) -> list[str]:
    catalog = get_available_amazon_categories()
    return list(
        dict.fromkeys(
            s.strip().lower() for s in selected if s.strip().lower() in catalog
        )
    )


def _filter_categories(items: list[dict], selected: list[str]) -> list[dict]:
    allowed = set(selected)
    return [item for item in items if item.get("category_slug") in allowed]


def _catalog_ancestry(key: str, catalog: dict) -> list[str]:
    """Caminho do nó até a raiz, sem repetir nós em um catálogo inválido."""
    path = []
    while key in catalog and key not in path:
        path.append(key)
        key = catalog[key].get("parent")
    return path


def _infer_deals_category(product: dict, catalog: dict | None = None) -> str | None:
    """Prioriza Browse Nodes sincronizados; mapas antigos são fallback de departamento."""
    if catalog is None:
        catalog = get_available_amazon_categories()
    raw_ids = product.get("_departmentIds") or []
    if not isinstance(raw_ids, (list, tuple)):
        raw_ids = [raw_ids]
    ids = {str(value).strip() for value in raw_ids if isinstance(value, (str, int))}
    matches = {
        key
        for key, meta in catalog.items()
        if meta.get("browse_node_id") and str(meta["browse_node_id"]) in ids
    }
    if matches:
        # Quando pai e filho aparecem juntos, prevalece o nó mais específico.
        leaves = {
            key
            for key in matches
            if not any(
                key in _catalog_ancestry(other, catalog)[1:]
                for other in matches
                if other != key
            )
        }
        if len(leaves) == 1:
            return next(iter(leaves))
        # Ramos distintos não permitem uma classificação específica inequívoca.
        paths = [_catalog_ancestry(key, catalog) for key in sorted(leaves)]
        if paths:
            common = set.intersection(*(set(path) for path in paths))
            return next((key for key in paths[0] if key in common), None)
        return None

    ptype = str(product.get("_productType") or "").upper()
    symbol = str(product.get("_productSymbol") or "").lower()
    candidates = [PRODUCT_TYPE_TO_SLUG.get(ptype), PRODUCT_SYMBOL_TO_SLUG.get(symbol)]
    candidates.extend(DEPT_ID_TO_SLUG.get(str(dept)) for dept in reversed(raw_ids))
    for key in candidates:
        if key in catalog and not catalog[key].get("parent"):
            return key
    return None


def _match_deals_selection(
    category: str, selected: set[str], catalog: dict
) -> str | None:
    """Aceita o nó selecionado mais específico ou um ancestral selecionado."""
    return next(
        (key for key in _catalog_ancestry(category, catalog) if key in selected), None
    )


# ─────────────────────────────────────────────────────────────────────────
# Parsers
# ─────────────────────────────────────────────────────────────────────────
def _brl_to_float(raw: str | None) -> float | None:
    if not raw:
        return None
    m = re.search(r"R\$\s*([\d.]+(?:,\d{2})?)", raw)
    if not m:
        return None
    return amazon_service._parse_brl_float(m.group(1))


def _parse_bestsellers_card(card_html: str) -> dict | None:
    m_asin = re.search(r'data-asin="([A-Z0-9]{10})"', card_html)
    if not m_asin:
        return None
    asin = m_asin.group(1)

    m_title = re.search(
        r'class="p13n-sc-truncate[^"]*"[^>]*>(.*?)</div>', card_html, re.DOTALL
    )
    title = re.sub(r"<[^>]+>", "", m_title.group(1)).strip() if m_title else None

    m_price = re.search(
        r'class="_cDEzb_p13n-sc-price_[^"]*">\s*(R\$[\s\d.,]+)</span>', card_html
    )
    current_price = _brl_to_float(m_price.group(1)) if m_price else None

    m_rating = re.search(
        r'<span class="a-icon-alt">([\d,]+) de 5 estrelas</span>', card_html
    )
    rating = float(m_rating.group(1).replace(",", ".")) if m_rating else None

    m_reviews = re.search(r'<span class="a-size-small">([\d.]+)</span>', card_html)
    reviews = int(m_reviews.group(1).replace(".", "")) if m_reviews else 0

    image_url = None
    m_img = re.search(r'data-a-dynamic-image="([^"]+)"', card_html)
    if m_img:
        try:
            dyn = json.loads(m_img.group(1).replace("&quot;", '"'))
            if isinstance(dyn, dict) and dyn:
                image_url = max(dyn.keys(), key=lambda k: dyn[k][0] * dyn[k][1])
        except Exception:
            pass
    if not image_url:
        m_src = re.search(r'<img[^>]+src="([^"]+)"', card_html)
        if m_src:
            image_url = m_src.group(1)

    if not title or not current_price:
        return None

    return {
        "asin": asin,
        "title": title,
        "image_url": image_url,
        "current_price": current_price,
        "original_price": None,
        "discount_pct": None,
        "rating": rating,
        "reviews": reviews,
        "product_url": f"https://www.amazon.com.br/dp/{asin}",
    }


def _parse_bestsellers_grid(
    html_text: str,
    category_slug: str = "",
) -> list[dict]:
    """
    Extrai produtos da grade de Best Sellers da Amazon.

    Compatível com:
    - Layout atual: #gridItemRoot e .a-price
    - Layout anterior: p13n-sc-price
    - Preços divididos em elementos HTML
    - Imagens dinâmicas
    - Identificação por ASIN
    """

    if not html_text:
        return []

    soup = BeautifulSoup(html_text, "html.parser")

    # Restringe a extração à área de produtos.
    grid = soup.select_one("#zg-right-col")

    if grid is None:
        grid = soup.select_one(".p13n-desktop-grid")

    if grid is None:
        grid = soup.select_one("#zg-ordered-list")

    if grid is None:
        logger.warning("Bestsellers parser: grade não encontrada")
        return []

    # Layout atual da Amazon.
    cards = grid.select('[id="gridItemRoot"]')

    # Compatibilidade com outros layouts.
    if not cards:
        cards = grid.select(".zg-grid-general-faceout")

    if not cards:
        cards = grid.select("[data-asin]")

    items = []
    seen_asins = set()

    stats = {
        "cards": len(cards),
        "sem_asin": 0,
        "sem_titulo": 0,
        "sem_preco": 0,
        "duplicados": 0,
        "extraidos": 0,
    }

    def parse_price_text(raw_text):
        if not raw_text:
            return None

        normalized = re.sub(
            r"\s+",
            "",
            raw_text,
        )

        match = re.fullmatch(
            r"(?:R\$)?" r"(\d+(?:\.\d{3})*,\d{2})",
            normalized,
        )

        if not match:
            return None

        try:
            value = float(match.group(1).replace(".", "").replace(",", "."))

            return value if value > 0 else None

        except ValueError:
            return None

    for card in cards:

        # ==========================================
        # 1. IDENTIFICAÇÃO DO ASIN
        # ==========================================

        asin = str(card.get("data-asin") or "").strip().upper()

        if not asin:
            asin_element = card.select_one("[data-asin]")

            if asin_element is not None:
                asin = str(asin_element.get("data-asin") or "").strip().upper()

        # Fallback: link do produto.
        if not re.fullmatch(
            r"[A-Z0-9]{10}",
            asin,
        ):
            for link in card.select('a[href*="/dp/"], ' 'a[href*="/gp/product/"]'):
                match = re.search(
                    r"/(?:dp|gp/product)/" r"([A-Z0-9]{10})" r"(?:[/?&#]|$)",
                    link.get("href", ""),
                    flags=re.IGNORECASE,
                )

                if match:
                    asin = match.group(1).upper()
                    break

        if not re.fullmatch(
            r"[A-Z0-9]{10}",
            asin,
        ):
            stats["sem_asin"] += 1
            continue

        if asin in seen_asins:
            stats["duplicados"] += 1
            continue

        # ==========================================
        # 2. TÍTULO
        # ==========================================

        title = None

        title_element = card.select_one(
            '[class*="p13n-sc-css-line-clamp"], ' '[class*="p13n-sc-truncate"]'
        )

        if title_element is not None:
            title = title_element.get_text(
                " ",
                strip=True,
            )

        if not title:
            image_element = card.select_one("img.p13n-product-image[alt], " "img[alt]")

            if image_element is not None:
                title = image_element.get(
                    "alt",
                    "",
                ).strip()

        if not title:
            stats["sem_titulo"] += 1
            continue

        # ==========================================
        # 3. PREÇO
        # ==========================================

        current_price = None

        price_blocks = card.select(".a-price")

        for price_block in price_blocks:

            # Ignora preços antigos riscados.
            classes = price_block.get("class", [])

            if (
                "a-text-price" in classes
                or price_block.get("data-a-strike") == "true"
                or price_block.find_parent(["del", "s"]) is not None
            ):
                continue

            # Estratégia 1:
            # Preço completo em .a-offscreen.
            offscreen = price_block.select_one(".a-offscreen")

            if offscreen is not None:
                current_price = parse_price_text(
                    offscreen.get_text(
                        "",
                        strip=True,
                    )
                )

            if current_price is not None:
                break

            # Estratégia 2:
            # Preço dividido em inteiro e centavos.
            whole = price_block.select_one(".a-price-whole")

            fraction = price_block.select_one(".a-price-fraction")

            if whole is not None and fraction is not None:
                whole_text = whole.get_text(
                    "",
                    strip=True,
                ).rstrip(",")

                fraction_text = fraction.get_text(
                    "",
                    strip=True,
                )

                current_price = parse_price_text(f"{whole_text},{fraction_text}")

                if current_price is not None:
                    break

        # Estratégia 3:
        # Compatibilidade com o layout antigo.
        if current_price is None:
            old_price = card.select_one('[class*="p13n-sc-price"]')

            if old_price is not None:
                current_price = parse_price_text(
                    old_price.get_text(
                        "",
                        strip=True,
                    )
                )

        if current_price is None:
            stats["sem_preco"] += 1
            continue

        # ==========================================
        # 4. IMAGEM PRINCIPAL
        # ==========================================

        image_url = None

        image_element = card.select_one(
            "img.p13n-product-image, "
            "img.p13n-sc-dynamic-image, "
            "img[data-a-dynamic-image], "
            'img[src*="media-amazon.com/images/I/"]'
        )

        if image_element is not None:

            dynamic_image = image_element.get("data-a-dynamic-image")

            if dynamic_image:
                try:
                    image_data = json.loads(dynamic_image)

                    valid_images = {
                        url: dimensions
                        for url, dimensions in image_data.items()
                        if isinstance(url, str)
                        and url.startswith("https://")
                        and isinstance(
                            dimensions,
                            (list, tuple),
                        )
                        and len(dimensions) >= 2
                        and all(
                            isinstance(
                                size,
                                (int, float),
                            )
                            for size in dimensions[:2]
                        )
                    }

                    if valid_images:
                        image_url = max(
                            valid_images,
                            key=lambda url: (
                                valid_images[url][0] * valid_images[url][1]
                            ),
                        )

                except (
                    ValueError,
                    TypeError,
                    AttributeError,
                ):
                    pass

            if not image_url:
                image_url = image_element.get("src")

            if image_url and not image_url.startswith("https://"):
                image_url = None

        # ==========================================
        # 5. AVALIAÇÃO
        # ==========================================

        rating = None

        rating_element = card.select_one(".a-icon-alt")

        if rating_element is not None:
            rating_text = rating_element.get_text(
                " ",
                strip=True,
            )

            match = re.search(
                r"(\d(?:[.,]\d+)?)\s*de\s*5",
                rating_text,
                flags=re.IGNORECASE,
            )

            if match:
                try:
                    value = float(match.group(1).replace(",", "."))

                    if 0 <= value <= 5:
                        rating = value

                except ValueError:
                    pass

        # ==========================================
        # 6. QUANTIDADE DE AVALIAÇÕES
        # ==========================================

        reviews = None

        review_element = card.select_one(
            ".a-size-small.s-underline-text, "
            '[class*="ratings"] .a-size-small, a[href*="customerReviews"] .a-size-small, a[href*="product-reviews"] .a-size-small'
        )

        if review_element is not None:
            review_text = review_element.get_text(
                "",
                strip=True,
            )

            if re.fullmatch(
                r"\d+(?:\.\d{3})*",
                review_text,
            ):
                reviews = int(review_text.replace(".", ""))

        # ==========================================
        # 7. ADICIONAR PRODUTO
        # ==========================================

        items.append(
            {
                "asin": asin,
                "title": title,
                "product_url": ("https://www.amazon.com.br" f"/dp/{asin}"),
                "image_url": image_url,
                "current_price": current_price,
                "original_price": None,
                "discount_pct": None,
                "rating": rating,
                "reviews": reviews,
                "source": "bestsellers",
                "category_slug": category_slug,
            }
        )

        seen_asins.add(asin)

        stats["extraidos"] += 1

    logger.info(
        "Bestsellers parser | "
        "Categoria=%s | "
        "Cards=%s | "
        "Sem ASIN=%s | "
        "Sem título=%s | "
        "Sem preço=%s | "
        "Duplicados=%s | "
        "Extraídos=%s",
        category_slug or "diagnóstico",
        stats["cards"],
        stats["sem_asin"],
        stats["sem_titulo"],
        stats["sem_preco"],
        stats["duplicados"],
        stats["extraidos"],
    )

    return items


def _parse_bestsellers_carousels(html_text: str) -> dict[str, list[dict]]:
    result: dict[str, list[dict]] = {}
    for m in re.finditer(r'data-reftagprefix="zg_bs_c_([a-z0-9-]+)"', html_text):
        slug = m.group(1)
        end = html_text.find('data-reftagprefix="zg_bs_c_', m.end())
        chunk = html_text[m.end() : end if end != -1 else len(html_text)]
        cards = []
        for cm in re.finditer(
            r'<div data-asin="([A-Z0-9]{10})">(.*?)(?=<div data-asin=|<li aria-roledescription|$)',
            chunk,
            re.DOTALL,
        ):
            parsed = _parse_bestsellers_card(cm.group(0))
            if parsed:
                cards.append(parsed)
        if cards:
            result[slug] = cards
    return result


def _quality_number(value):
    try:
        number = float(str(value).replace(",", "."))
        return number if math.isfinite(number) else None
    except (ValueError, TypeError):
        return None


QUALITY_DEFAULTS = {
    "min_price": 10,
    "max_price": 0,
    "min_discount": 15,
    "min_rating": 4,
    "min_reviews": 20,
    "official_only": False,
}


def _quality_config():
    result = {}
    for key, default in QUALITY_DEFAULTS.items():
        raw = get_config("amazon_quality_" + key)
        if key == "official_only":
            result[key] = str(raw).lower() in ("1", "true", "sim")
            continue
        value = _quality_number(raw)
        result[key] = value if value is not None and value >= 0 else default
    return result


def _quality_rejection(item, rules, *, final=False):
    price = _quality_number(item.get("current_price"))
    original = _quality_number(item.get("original_price"))
    if price is None or price <= 0:
        return "sem_preco"
    if price < rules["min_price"] or (
        rules["max_price"] and price > rules["max_price"]
    ):
        return "faixa_preco"
    if item.get("source") == "deals" or rules["official_only"]:
        if item.get("_deal_state") != "AVAILABLE" or item.get("_deal_type") not in (
            "BEST_DEAL",
            "LIGHTNING_DEAL",
        ):
            return "promocao_nao_confirmada"
        claimed = _quality_number(item.get("_deal_claimed"))
        if claimed is not None and claimed >= 100:
            return "promocao_esgotada"
        # A captura da grade não demonstra que o desconto permaneceu após a consulta.
        grid_price = _quality_number(item.get("_deal_observed_price"))
        if final and (grid_price is None or price > grid_price + 0.005):
            return "preco_promocional_alterado"
    discount = (
        (original - price) * 100 / original if original and original > price else None
    )
    if rules["min_discount"] and (discount is None or discount < rules["min_discount"]):
        if final or item.get("source") == "deals" or original is not None:
            return "desconto_insuficiente"
    for field, minimum in (
        ("rating", rules["min_rating"]),
        ("reviews", rules["min_reviews"]),
    ):
        value = _quality_number(item.get(field))
        if minimum and (value is None or value < minimum):
            if final or value is not None or item.get("source") == "deals":
                return field + "_insuficiente"
    return None


def _parse_deals_json(payload: str | dict) -> list[dict]:
    """
    Extrai productSearchResponse.products independente do número do slot (/deals ou /blackfriday).
    Aceita uma string (HTML/JSON) ou um dicionário (já parseado), evitando conversões desnecessárias.
    """
    decoder = json.JSONDecoder()
    products = []

    if isinstance(payload, dict):
        # Se já veio como dicionário (ex: da página inicial), usa direto
        direct = payload
        text = ""
    else:
        # Se veio como string (HTML ou API JSON), tenta fazer o parse
        text = payload
        try:
            direct = json.loads(text)
        except (ValueError, TypeError):
            direct = {}

    # 1. Tenta extrair diretamente do JSON puro
    if isinstance(direct, dict):
        block = direct.get("productSearchResponse", direct)
        if isinstance(block, dict) and isinstance(block.get("products"), list):
            products.extend(block["products"])

    # 2. Se não encontrou (ou se veio HTML), varre a string procurando o bloco JSON
    if text:
        for m in re.finditer(r'"productSearchResponse"\s*:\s*\{', text):
            start = text.find("{", m.start())
            if start == -1:
                continue
            try:
                psr, _ = decoder.raw_decode(text, start)
                cand_prods = psr.get("products", []) if isinstance(psr, dict) else []
                if cand_prods:
                    products.extend(cand_prods)
            except Exception as e:
                logger.warning(f"Falha parse JSON deals: {e}")

    out = []
    seen = set()
    for p in products:
        if not isinstance(p, dict):
            continue
        asin = p.get("asin")
        if not asin or asin in seen:
            continue

        img = p.get("image", {})
        img_hi = img.get("hiRes", {}).get("baseUrl")
        img_ext = img.get("hiRes", {}).get("extension", "jpg")
        image_url = (
            f"{img_hi}.{img_ext}" if img_hi else img.get("lowRes", {}).get("baseUrl")
        )

        price_block = p.get("price", {})
        cur = price_block.get("priceToPay", {}).get("price")
        orig = price_block.get("basisPrice", {}).get("price")
        current_price = _quality_number(cur)
        original_price = _quality_number(orig)

        if current_price is None or current_price <= 0 or not p.get("title"):
            continue
        seen.add(asin)

        disc_frags = (
            p.get("dealBadge", {})
            .get("label", {})
            .get("content", {})
            .get("fragments", [])
        )
        discount_pct = None
        for frag in disc_frags:
            m_d = re.search(r"(\d+)%", frag.get("text", ""))
            if m_d:
                discount_pct = int(m_d.group(1))
                break

        reviews_block = p.get("customerReviews", {})
        rating = None
        rs = reviews_block.get("rating", {}).get("shortDisplayString")
        if rs:
            try:
                rating = float(rs.replace(",", "."))
            except Exception:
                pass
        reviews = reviews_block.get("count", {}).get("value", 0)

        meta = p.get("meta", {})
        pc = p.get("productCategory", {}) or {}

        deal = p.get("dealDetails") or {}
        out.append(
            {
                "_deal_state": deal.get("state"),
                "_deal_type": deal.get("type"),
                "_deal_claimed": deal.get("percentClaimed"),
                "_deal_observed_price": current_price,
                "_deal_id": deal.get("id"),
                "_brand_id": meta.get("brandId"),
                "_advertised_discount_pct": discount_pct,
                "asin": asin,
                "title": p.get("title"),
                "image_url": image_url,
                "current_price": current_price,
                "regular_price": current_price,
                "original_price": original_price,
                "discount_pct": (
                    round((original_price - current_price) * 100 / original_price, 2)
                    if original_price and original_price > current_price
                    else None
                ),
                "rating": rating,
                "reviews": reviews,
                "product_url": f"https://www.amazon.com.br/dp/{asin}",
                "_productType": pc.get("productType"),
                "_productSymbol": pc.get("symbol"),
                "_departmentIds": meta.get("departmentIds") or [],
            }
        )
    return out


# ─────────────────────────────────────────────────────────────────────────
# Coleta
# ─────────────────────────────────────────────────────────────────────────
def _collection_blocked() -> bool:
    state = amazon_service.get_amazon_connection_status()
    if state["blocked"]:
        logger.warning(
            "Amazon: coleta suspensa | Motivo=%s | Restante=%ss",
            state["reason"],
            state["remaining_seconds"],
        )
    return state["blocked"]


def fetch_bestsellers_candidates(selected_slugs: list[str]) -> list[dict]:
    catalog = get_available_amazon_categories()
    keys = _selected_catalog_keys(selected_slugs)
    logger.info("Bestsellers: categorias programadas=%s", keys)
    out, seen = [], set()
    for key in keys:
        if _collection_blocked():
            break
        meta = catalog.get(key)
        if not meta:
            continue
        url = meta["url"]
        logger.info("Bestsellers: categoria=%s | URL=%s", key, url)
        try:
            resp = _amazon_get(url, timeout=20)
            logger.info("Bestsellers: categoria=%s | HTTP=%s", key, resp.status_code)
            if resp.status_code != 200 or amazon_service._is_amazon_captcha_page(
                resp.text
            ):
                if _collection_blocked() or resp.status_code in (403, 429, 503):
                    break
                continue
            actual, expected = urlsplit(str(resp.url)), urlsplit(url)
            actual_path = (
                actual.path.replace("/zgbs/", "/gp/bestsellers/", 1)
                .split("/ref=")[0]
                .rstrip("/")
            )
            if (
                actual.scheme != "https"
                or actual.hostname != expected.hostname
                or actual_path != expected.path.rstrip("/")
            ):
                logger.warning(
                    "Bestsellers: redirecionamento incompatível | Categoria=%s", key
                )
                continue
            cards = _parse_bestsellers_grid(resp.text, category_slug=key)
            # Somente carrossel do departamento explicitamente selecionado,
            # na mesma resposta bem-sucedida. Nunca consulta outra URL.
            if not cards and not meta.get("browse_node_id"):
                cards = _parse_bestsellers_carousels(resp.text).get(
                    meta.get("best"), []
                )
            logger.info("Bestsellers: categoria=%s | Produtos=%s", key, len(cards))
            for card in cards:
                asin = card.get("asin")
                # Preserva evidência por categoria até a verificação do produto.
                identity = (asin, key)
                if not asin or identity in seen:
                    continue
                seen.add(identity)
                out.append(
                    {
                        **card,
                        "category_slug": key,
                        "source": "bestsellers",
                        "category_origin_url": url,
                    }
                )
        except amazon_service.AmazonRequestBlocked as exc:
            logger.warning("Bestsellers: coleta suspensa | %s", exc)
            break
        except Exception:
            logger.exception("Amazon: falha na categoria %s", key)
            if _collection_blocked():
                break
    return out


# IDs de raiz do filtro de departamento, observados no HTML de Deals.
DEALS_ROOT_IDS = {
    "alimentos": "18991080011",
    "automotivo": "18914210011",
    "bebes": "17242604011",
    "beleza": "16194415011",
    "brinquedos": "16194300011",
    "casa": "16191001011",
    "computadores": "16339927011",
    "cozinha": "16957126011",
    "dispositivos": "16333487011",
    "eletrodomesticos": "16522083011",
    "eletronicos": "16209063011",
    "esporte": "17349397011",
    "ferramentas": "16957183011",
    "games": "7791986011",
    "livros": "7841278011",
    "moda": "17365812011",
    "papelaria": "16957240011",
    "petshop": "18991137011",
    "saude": "16215418011",
    "jardim": "18991022011",
    "instrumentos": "18991253011",
}


def _deals_page_info(text):
    """Somente dados públicos da página; nenhum dado de sessão."""

    def block(name):
        match = re.search(r'"' + re.escape(name) + r'"\s*:\s*\{', text)
        if not match:
            return {}
        try:
            return json.JSONDecoder().raw_decode(text, text.find("{", match.start()))[0]
        except ValueError:
            return {}

    try:
        direct = json.loads(text)
    except (ValueError, TypeError):
        direct = {}
    if isinstance(direct, dict) and isinstance(direct.get("products"), list):
        return direct, {}
    return block("productSearchResponse"), block("symphonyConfig")


def _deals_category_path(key, catalog, roots):
    chain = list(reversed(_catalog_ancestry(key, catalog)))
    if not chain or chain[0] not in roots:
        return None
    nodes = [roots[chain[0]]]
    for child in chain[1:]:
        node = str(catalog[child].get("browse_node_id") or "")
        if not node.isdigit():
            return None
        nodes.append(node)
    return "/".join(nodes)


def _deals_filtered_url(url, path):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "www.amazon.com.br":
        raise ValueError("URL Deals inválida")
    # Formato duplamente codificado observado no endereço público da página.
    state = json.dumps(
        json.dumps(
            {"state": {"refinementFilters": {"departments": [path]}}, "version": 1},
            separators=(",", ":"),
        ),
        separators=(",", ":"),
    )
    ignored = {
        "discounts-widget",
        "promotionsSearchStartIndex",
        "promotionsSearchPageSize",
        "promotionsSearchLastSeenAsin",
        "bubble-id",
    }
    params = [(k, v) for k, v in parse_qsl(parts.query) if k not in ignored]
    params.extend(
        [
            ("bubble-id", "deals-todasofertas"),
            ("discounts-widget", quote(state, safe="")),
        ]
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), ""))


def _deals_pagination_config():
    enabled = str(get_config("amazon_deals_json_authorized") or "0") == "1"
    try:
        pages = max(1, min(5, int(get_config("amazon_deals_max_pages") or 3)))
    except (ValueError, TypeError):
        pages = 3
    return enabled, pages


_DEALS_URL_CACHE = {"source_url": None, "url": None, "ts": 0.0}
_DEALS_LOCK = threading.Lock()
_DEALS_CACHE_TTL = 43200  # 12 horas


def _invalidate_deals_url_cache() -> None:
    with _DEALS_LOCK:
        _DEALS_URL_CACHE["source_url"] = None
        _DEALS_URL_CACHE["url"] = None
        _DEALS_URL_CACHE["ts"] = 0.0


def _clean_deals_landing_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.path.startswith("/events/"):
        return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))
    return url


def _fetch_deals_landing() -> tuple[str | None, dict, dict]:
    """
    Resolve a URL de Deals com cache de 12h.
    Se a URL configurada for /deals, raspa a Home para encontrar o link do evento atual.
    """
    configured_url = get_config("amazon_deals_url") or DEALS_URL
    with _DEALS_LOCK:
        cached = (
            _DEALS_URL_CACHE["url"]
            if (
                _DEALS_URL_CACHE["url"]
                and _DEALS_URL_CACHE["source_url"] == configured_url
                and (time.time() - _DEALS_URL_CACHE["ts"] < _DEALS_CACHE_TTL)
            )
            else None
        )

    def _load(target_url: str):
        # Se a URL for a genérica /deals, tenta extrair o link do evento direto da Home
        if "/deals" in target_url and "/events/" not in target_url:
            logger.info(
                "Deals: Buscando link de campanha ativa na página inicial da Amazon..."
            )
            try:
                # Acessa a Home (é mais seguro e não toma block do WAF)
                home_resp = _amazon_get(
                    "https://www.amazon.com.br/",
                    timeout=15,
                    with_cookie=False,
                    suspend_on_503=False,
                )
                if home_resp.status_code == 200:
                    # Procura links de campanhas no HTML da Home
                    m = re.search(r'href="(/events/[^"]+)"', home_resp.text)
                    if not m:
                        m = re.search(r'href="(/promotion/psp/[^"]+)"', home_resp.text)

                    if m:
                        target_url = f"https://www.amazon.com.br{m.group(1)}"
                        logger.info(
                            "Deals: Link de campanha encontrado na Home | %s",
                            target_url,
                        )
                    else:
                        logger.warning(
                            "Deals: Nenhum link de evento na Home. Tentando /deals diretamente..."
                        )
            except Exception as e:
                logger.warning("Deals: Falha ao raspar a Home | %s", e)

        # Faz a requisição na URL resolvida (seja a da Home ou a manual do banco)
        resp = _amazon_get(
            target_url, timeout=25, with_cookie=False, suspend_on_503=False
        )

        if resp.status_code != 200 or amazon_service._is_amazon_captcha_page(resp.text):
            return None, {}, {}, resp.status_code

        final_url = str(resp.url)
        initial, config = _deals_page_info(resp.text)
        valid_path = any(
            m in final_url for m in ("/events/", "/deals", "/gp/goldbox", "/promotion/")
        )
        if not valid_path or not (initial or config):
            return None, {}, {}, resp.status_code

        return _clean_deals_landing_url(final_url), initial, config, resp.status_code

    base_url, initial, config, status = _load(cached or configured_url)

    # Invalida o cache e tenta novamente se o cache expirou
    if cached and not base_url and not _collection_blocked():
        logger.info(
            "Deals: URL em cache expirada ou sem payload (HTTP=%s); re-resolvendo %s",
            status,
            configured_url,
        )
        _invalidate_deals_url_cache()
        base_url, initial, config, _ = _load(configured_url)

    if not base_url:
        return None, {}, {}

    with _DEALS_LOCK:
        _DEALS_URL_CACHE["source_url"] = configured_url
        _DEALS_URL_CACHE["url"] = base_url
        _DEALS_URL_CACHE["ts"] = time.time()
    if base_url != cached:
        logger.info("Deals: URL resolvida e cacheada | %s", base_url)

    return base_url, initial, config


def _extract_deals_page_type(final_url: str, config: dict) -> str | None:
    """Prioriza pageTypeId explícito na configuração; usa o slug de /events/ como fallback."""
    val = (config or {}).get("pageTypeId")
    if isinstance(val, str) and val.strip():
        return val.strip()
    page_path = urlsplit(final_url).path.rstrip("/")
    if page_path.startswith("/events/"):
        return page_path.split("/")[-1]
    return None


def _deals_next_page(index, path, config, page_type, referer: str | None = None):
    """Paginação JSON anônima via sessão da thread (sem cookies de afiliado)."""
    filters = config.get("filterInfo")
    rank = config.get("rankingStrategy")
    if not isinstance(filters, dict) or not rank or not page_type:
        return None
    params = {
        "pageSize": 30,
        "startIndex": index,
        "calculateRefinements": "false",
        "rankingContext": json.dumps({"pageTypeId": page_type, "rankGroup": rank}),
        "filters": json.dumps(filters),
        "refinementFilters": json.dumps([{"id": "departments", "value": [path]}]),
    }
    for name in ("pinnedPromotionGroups", "pinnedPromotionsLayoutGroup"):
        if name in config:
            params[name] = (
                json.dumps(config[name])
                if isinstance(config[name], list)
                else config[name]
            )
    try:
        response = amazon_service.amazon_anon_json_get(
            "https://www.amazon.com.br/d2b/api/v1/products/search",
            params=params,
            referer=referer,
            timeout=20,
        )
    except amazon_service.AmazonRequestBlocked:
        return None
    except Exception as exc:
        logger.warning("Deals JSON: erro de requisição | %s", type(exc).__name__)
        return None

    if response.status_code != 200:
        logger.warning(
            "Deals JSON: HTTP=%s | Location=%s; paginação interrompida",
            response.status_code,
            response.headers.get("Location", "-"),
        )
        return None
    try:
        data = response.json()
    except ValueError:
        logger.warning(
            "Deals JSON: resposta 200 não é JSON válido; paginação interrompida"
        )
        return None
    if (
        not isinstance(data, dict)
        or data.get("startIndex") != index
        or not isinstance(data.get("products"), list)
    ):
        logger.warning(
            "Deals JSON: contrato inesperado (startIndex=%s, esperado=%s); paginação interrompida",
            data.get("startIndex") if isinstance(data, dict) else None,
            index,
        )
        return None
    return response.text


def fetch_deals_candidates(
    selected_slugs: list[str], needed=None, metrics=None
) -> list[dict]:
    selected_slugs = _selected_catalog_keys(selected_slugs)
    if not selected_slugs:
        return []
    stats = metrics if metrics is not None else {}
    stats.update(
        {
            "deals_pages": 0,
            "deals_raw": 0,
            "deals_outside": 0,
            "deals_unknown": 0,
            "deals_duplicates": 0,
            "deals_unmapped": 0,
            "deals_json_stopped": False,
            "deals_json_pages": 0,
        }
    )
    catalog = get_available_amazon_categories()
    rules = _quality_config()
    enabled, max_pages = _deals_pagination_config()
    stats["deals_json_enabled"] = enabled
    selected_set = set(selected_slugs)
    out, seen = [], set()
    roots = dict(DEALS_ROOT_IDS)
    target = max(6, math.ceil((needed or 10) / len(selected_slugs)) * 3)

    # Primeira página geral: resolve URL final (cacheada) e obtém refinamentos reais.
    try:
        if _collection_blocked():
            return []
        base_url, initial, config = _fetch_deals_landing()
        if not base_url:
            return []
        stats["deals_pages"] += 1
        # Atualiza IDs de raiz quando o rótulo coincide com o catálogo local.
        for ref in initial.get("refinements", []):
            if ref.get("id") != "departments":
                continue
            for option in ref.get("options", []):
                value = str(option.get("value", ""))
                label = (
                    " ".join(
                        x.get("text", "")
                        for x in option.get("label", [])
                        if isinstance(x, dict)
                    )
                    .strip()
                    .casefold()
                )
                for key, meta in catalog.items():
                    if (
                        not meta.get("parent")
                        and value.isdigit()
                        and str(meta.get("label", "")).casefold() == label
                    ):
                        roots[key] = value
    except amazon_service.AmazonRequestBlocked as exc:
        logger.warning("Deals: coleta suspensa por bloqueio | %s", exc)
        return []
    except Exception as exc:
        logger.warning("Deals: página inicial indisponível | %s", type(exc).__name__)
        return []

    def consume(text, requested=None, filtered_json=False):
        accepted = 0
        raw = _parse_deals_json(text)
        stats["deals_raw"] += len(raw)
        for item in raw:
            inferred = _infer_deals_category(item, catalog)
            cat = (
                _match_deals_selection(inferred, selected_set, catalog)
                if inferred
                else None
            )
            # Metadados genéricos não provam a subcategoria: somente candidato,
            # sujeito ao breadcrumb obrigatório no detalhe.
            if requested:
                if inferred and (
                    requested in _catalog_ancestry(inferred, catalog)
                    or inferred in _catalog_ancestry(requested, catalog)
                ):
                    cat = requested
                elif inferred is None:
                    cat = requested if filtered_json else None
                else:
                    cat = None
            if not cat:
                stats["deals_unknown" if not inferred else "deals_outside"] += 1
                continue
            identity = (item["asin"], cat)
            if identity in seen:
                stats["deals_duplicates"] += 1
                continue
            seen.add(identity)
            item.update(category_slug=cat, source="deals")
            out.append(item)
            if not _quality_rejection(item, rules):
                accepted += 1
        return accepted

    page_type = _extract_deals_page_type(base_url, config)
    can_use_json = bool(
        enabled
        and page_type
        and isinstance((config or {}).get("filterInfo"), dict)
        and bool((config or {}).get("rankingStrategy"))
    )

    for key in selected_slugs:
        if _collection_blocked():
            break
        path = _deals_category_path(key, catalog, roots)
        if not path:
            stats["deals_unmapped"] += 1
            continue
        try:
            approved = 0
            if can_use_json:
                # Consulta direta na API JSON usando config e base_url já resolvidos.
                index = 0
                for _ in range(max_pages):
                    if approved >= target or _collection_blocked():
                        break
                    text = _deals_next_page(
                        index, path, config, page_type, referer=base_url
                    )
                    if text is None:
                        stats["deals_json_stopped"] = True
                        break
                    stats["deals_pages"] += 1
                    stats["deals_json_pages"] += 1
                    approved += consume(text, key, filtered_json=True)
                    page, _ = _deals_page_info(text)
                    next_index = page.get("nextIndex")
                    if (
                        not page.get("products")
                        or not isinstance(next_index, int)
                        or next_index <= index
                    ):
                        break
                    index = next_index
            else:
                directed = _deals_filtered_url(base_url, path)
                resp = _amazon_get(
                    directed, timeout=25, with_cookie=False, suspend_on_503=False
                )
                if resp.status_code != 200 or amazon_service._is_amazon_captcha_page(
                    resp.text
                ):
                    continue
                stats["deals_pages"] += 1
                approved = consume(resp.text, key)
            logger.info(
                "Deals direcionados | Categoria=%s | Caminho=%s | Pré-aprovados=%s",
                key,
                path,
                approved,
            )
        except amazon_service.AmazonRequestBlocked as exc:
            logger.warning("Deals: coleta suspensa | %s", exc)
            break
        except Exception as exc:
            logger.warning("Deals: falha na categoria %s | %s", key, type(exc).__name__)
            continue

    # Aproveita os itens da página inicial para preencher lacunas (sem duplicar ASIN+categoria).
    if initial and not _collection_blocked():
        consume(json.dumps(initial))

    logger.info("Deals: candidatos=%s | Métricas=%s", len(out), stats)
    return out


def _grid_category_evidence(candidate: dict | None, meta: dict) -> bool:
    """Origem registrada pelo coletor após HTTP 200 e conferência da URL."""
    if not candidate or candidate.get("source") != "bestsellers":
        return False
    return bool(
        meta.get("url")
        and candidate.get("category_origin_url") == meta["url"]
        and candidate.get("asin")
        and amazon_service.extract_asin(candidate.get("product_url", ""))
        == candidate["asin"]
    )


def _product_category_evidence(
    html_text: str,
    meta: dict,
    candidate: dict | None = None,
    catalog: dict | None = None,
) -> str:
    """Distingue breadcrumb confirmado, origem da grade e conflito conhecido."""
    from urllib.parse import parse_qs
    from unicodedata import normalize, combining

    def norm(value):
        return " ".join(
            "".join(
                c
                for c in normalize("NFKD", str(value or "").casefold())
                if not combining(c)
            ).split()
        )

    if not meta.get("label"):
        return "unconfirmed"
    soup = BeautifulSoup(html_text, "html.parser")
    crumb = soup.select_one(
        "#wayfinding-breadcrumbs_feature_div, #wayfinding-breadcrumbs_container"
    )
    links = []
    for link in crumb.select("a[href]") if crumb else []:
        parsed = urlsplit(link["href"])
        params = parse_qs(parsed.query)
        nodes = set(params.get("node", [])) | set(parsed.path.split("/"))
        links.append((nodes, norm(" ".join(link.stripped_strings))))

    def matches(entry, nodes, label):
        node = entry.get("browse_node_id")
        return bool(
            (node and str(node) in nodes)
            or (label and label == norm(entry.get("label")))
        )

    if any(matches(meta, nodes, label) for nodes, label in links):
        return "breadcrumb"

    catalog = catalog or {}
    target = (candidate or {}).get("category_slug")
    if target not in catalog or catalog[target] != meta:
        target = next((key for key, entry in catalog.items() if entry == meta), None)

    def ancestors(key):
        result = set()
        while key in catalog and key not in result:
            result.add(key)
            key = catalog[key].get("parent")
        return result

    if target:
        target_ancestors = ancestors(target)
        known = set()
        for nodes, label in links:
            hits = {
                key for key, entry in catalog.items() if matches(entry, nodes, label)
            }
            # Rótulos ambíguos não são evidência de conflito.
            if len(hits) == 1:
                known.update(hits)
        if any(target in ancestors(key) for key in known):
            return "breadcrumb"
        if any(key not in target_ancestors for key in known):
            return "conflict"

    # Deals continuam exigindo evidência positiva da página individual.
    if _grid_category_evidence(candidate, meta):
        return "grid"
    return "unconfirmed"


def _verify_product_category(
    html_text: str,
    meta: dict,
    candidate: dict | None = None,
    catalog: dict | None = None,
) -> bool:
    return _product_category_evidence(html_text, meta, candidate, catalog) in (
        "breadcrumb",
        "grid",
    )


def enrich_bestsellers(
    candidates: list[dict],
    max_workers: int = 5,
    limit: int | None = None,
    metrics: dict | None = None,
) -> list[dict]:
    """Enriquece sequencialmente, com cache opcional apenas para prévias."""
    metrics = metrics if metrics is not None else {}
    catalog = get_available_amazon_categories()
    result = []
    for candidate in candidates:
        if limit is not None and len(result) >= limit:
            break
        if _collection_blocked():
            break
        c = dict(candidate)
        asin, key = c["asin"], c.get("category_slug", "")
        meta = catalog.get(key, {})
        if not meta:
            continue
        cached = get_amazon_cached_product(asin, key)
        if cached:
            metrics["cache_hits"] = metrics.get("cache_hits", 0) + 1
            result.append(
                {**c, **cached, "category_verified": True, "validation_source": "cache"}
            )
            continue
        metrics["detail_attempts"] = metrics.get("detail_attempts", 0) + 1
        try:
            resp = _amazon_get(c["product_url"], timeout=15, with_cookie=False)
            logger.info(
                "Amazon detalhe | ASIN=%s | Categoria=%s | HTTP=%s",
                asin,
                key,
                resp.status_code,
            )
            # ─── ALTERAÇÃO: separar falha transiente de suspensão global ───
            if resp.status_code in (403, 429, 503):
                if _collection_blocked():
                    break
                logger.info(
                    "Amazon detalhe | ASIN=%s | HTTP=%s transitório, pulando produto",
                    asin,
                    resp.status_code,
                )
                continue
            if amazon_service._is_amazon_captcha_page(resp.text):
                break
            # ────────────────────────────────────────────────────────────────
            if resp.status_code != 200:
                continue
            if amazon_service.extract_asin(str(resp.url)) != asin:
                metrics["rejected_category"] = metrics.get("rejected_category", 0) + 1
                continue
            evidence = _product_category_evidence(resp.text, meta, c, catalog)
            logger.info(
                "Amazon categoria | ASIN=%s | Categoria=%s | Evidência=%s",
                asin,
                key,
                evidence,
            )
            if evidence not in ("breadcrumb", "grid"):
                metrics["rejected_category"] = metrics.get("rejected_category", 0) + 1
                continue
            info = amazon_service.scrape_amazon_product_html(resp.text, asin=asin)
            if (
                not info.get("is_available")
                or not info.get("current_price")
                or not info.get("title")
            ):
                metrics["rejected_details"] = metrics.get("rejected_details", 0) + 1
                continue
            fields = (
                "title",
                "current_price",
                "regular_price",
                "sns_price",
                "has_sns",
                "original_price",
                "discount_pct",
                "installments_text",
                "coupon_badge",
                "regular_coupon",
                "sns_coupon",
                "unit_price_str",
                "units",
                "is_available",
            )
            details = {field: info.get(field) for field in fields}
            if info.get("image_url"):
                details["image_url"] = info["image_url"]
            soup = BeautifulSoup(resp.text, "html.parser")
            rating_el = soup.select_one("#acrPopover[title], #acrPopover .a-icon-alt")
            review_el = soup.select_one("#acrCustomerReviewText")
            if rating_el:
                match = re.search(
                    r"(\d(?:[.,]\d+)?)\s*(?:de|out of)\s*5",
                    rating_el.get("title") or rating_el.get_text(" ", strip=True),
                    re.I,
                )
                if match:
                    details["rating"] = float(match.group(1).replace(",", "."))
            if review_el:
                match = re.search(r"[0-9][0-9.,]*", review_el.get_text(" ", strip=True))
                if match:
                    details["reviews"] = int(re.sub(r"[^0-9]", "", match.group()))
            # Não mistura validação por origem da grade com cache de breadcrumb.
            if evidence == "breadcrumb":
                save_amazon_cached_product(asin, key, details)
            result.append(
                {
                    **c,
                    **details,
                    "category_verified": True,
                    "category_evidence": evidence,
                    "validation_source": "live",
                }
            )
        except amazon_service.AmazonRequestBlocked:
            break
        except Exception:
            logger.exception("Amazon: falha no detalhe | ASIN=%s", asin)
            if _collection_blocked():
                break
    return result


# ─────────────────────────────────────────────────────────────────────────
# Simulação (dry-run)
# ─────────────────────────────────────────────────────────────────────────
def simulate_amazon_offers_selection(
    count: int = 10,
    deals_pct: int | None = None,
    selected_categories: list[str] | None = None,
) -> dict:
    t0 = time.perf_counter()
    origin = "AUTO" if selected_categories is None else "LAB"
    count = max(0, int(count))

    if deals_pct is None:
        raw_pct = get_config("amazon_bestsellers_pct")
        try:
            deals_pct = int(raw_pct if raw_pct not in (None, "") else 60)
        except (ValueError, TypeError):
            deals_pct = 60

    if selected_categories is None:
        raw = get_config("amazon_target_categories") or ""
        selected_categories = [s.strip() for s in raw.split(",") if s.strip()]

    selected_categories = _selected_catalog_keys(selected_categories)
    deals_pct = max(0, min(100, deals_pct))
    target_deals = round(count * deals_pct / 100)
    if deals_pct > 0 and count >= 2 and target_deals == 0:
        target_deals = 1
    target_best = max(0, count - target_deals)

    logger.info(
        "Amazon %s: quantidade=%s | Deals=%s%% | Categorias=%s",
        origin,
        count,
        deals_pct,
        selected_categories,
    )
    deals_raw, best_raw = [], []
    deals_metrics = {}
    if selected_categories and count and not _collection_blocked():
        if target_deals:
            deals_raw = _filter_categories(
                fetch_deals_candidates(
                    selected_categories, target_deals, deals_metrics
                ),
                selected_categories,
            )
        if target_best and not _collection_blocked():
            best_raw = _filter_categories(
                fetch_bestsellers_candidates(selected_categories), selected_categories
            )
    if not target_deals:
        logger.info("Amazon %s: fonte Deals desativada para o lote", origin)
    if not target_best:
        logger.info("Amazon %s: fonte Bestsellers desativada para o lote", origin)
    collected_deals, collected_best = len(deals_raw), len(best_raw)
    rules = _quality_config()
    quality_rejections = {}
    quality_rejected_items = []

    def quality_ok(item, final=False):
        reason = _quality_rejection(item, rules, final=final)
        if reason:
            quality_rejections[reason] = quality_rejections.get(reason, 0) + 1
            if origin == "LAB" and len(quality_rejected_items) < 50:
                quality_rejected_items.append(
                    {
                        **item,
                        "rejection_reason": reason,
                        "rejection_stage": "Detalhe" if final else "Grade",
                        "publication_allowed": False,
                    }
                )
            return False
        return True

    deals_raw = [item for item in deals_raw if quality_ok(item)]
    best_raw = [item for item in best_raw if quality_ok(item)]
    best_preview_pool = list(best_raw)
    pre_quality_passed = len(deals_raw) + len(best_raw)

    dedup_days = int(
        get_config("amazon_history_days") or get_config("dedup_history_days") or "7"
    )
    preloaded = offer_comparator.load_recent_queue_profiles(days=dedup_days)
    dedup_thresh = float(get_config("dedup_similarity_threshold") or "60")
    metrics = {
        "detail_attempts": 0,
        "cache_hits": 0,
        "rejected_category": 0,
        "rejected_details": 0,
        "prefiltered": 0,
        "postfiltered": 0,
        "detail_budget": count * 2,
    }
    seen_asins = set()
    attempted = set()
    accepted_titles = []
    skipped = 0
    accepted_cats = {}

    def blocked(item, titles):
        return offer_comparator.is_product_recently_used_or_blocked(
            candidate_title=item["title"],
            candidate_url=item["product_url"],
            days=dedup_days,
            threshold=dedup_thresh,
            extra_accepted_titles=titles,
            preloaded_db_profiles=preloaded,
        )[0]

    def pick(pool, needed):
        nonlocal skipped
        if not needed or not pool:
            return []
        from collections import deque

        groups = {}
        for item in pool:
            groups.setdefault(item["category_slug"], deque()).append(item)
        order = {key: i for i, key in enumerate(selected_categories)}
        quotas = {key: 0 for key in groups}
        for _ in range(needed):
            eligible = [key for key in groups if quotas[key] < len(groups[key])]
            if not eligible:
                break
            key = min(
                eligible,
                key=lambda k: (
                    accepted_cats.get(k, 0) + quotas[k],
                    order.get(k, len(order)),
                ),
            )
            quotas[key] += 1

        approved = dict.fromkeys(groups, 0)
        attempts = dict.fromkeys(groups, 0)
        picked = []
        source_budget = metrics["detail_attempts"] + needed * 2
        logger.info(
            "Amazon distribuição | Fonte=%s | Cotas=%s",
            pool[0].get("source") if pool else "vazia",
            quotas,
        )
        while groups and len(picked) < needed:
            if _collection_blocked() or metrics["detail_attempts"] >= source_budget:
                break
            eligible = [
                key
                for key in groups
                if approved[key] < quotas[key] and attempts[key] < 2 * quotas[key]
            ]
            if not eligible:
                eligible = list(groups)
            key = min(
                eligible,
                key=lambda k: (
                    accepted_cats.get(k, 0),
                    attempts[k],
                    order.get(k, len(order)),
                ),
            )
            item = groups[key].popleft()
            if not groups[key]:
                del groups[key]
            identity = (item["asin"], item["category_slug"])
            if (
                identity in attempted
                or item["asin"] in seen_asins
                or blocked(item, accepted_titles)
            ):
                skipped += 1
                metrics["prefiltered"] += 1
                continue
            attempted.add(identity)
            before = metrics["detail_attempts"]
            validated = enrich_bestsellers([item], limit=1, metrics=metrics)
            attempts[key] += metrics["detail_attempts"] - before
            if not validated:
                continue
            c = validated[0]
            if not quality_ok(c, final=True):
                continue
            original = _quality_number(c.get("original_price"))
            current = _quality_number(c.get("current_price"))
            c["discount_pct"] = (
                round((original - current) * 100 / original, 2)
                if original and current and original > current
                else None
            )
            if blocked(c, accepted_titles):
                skipped += 1
                metrics["postfiltered"] += 1
                continue
            seen_asins.add(c["asin"])
            accepted_titles.append(c["title"])
            accepted_cats[c["category_slug"]] = (
                accepted_cats.get(c["category_slug"], 0) + 1
            )
            c["preview_message"] = amazon_service.format_product_message(
                {**c, "affiliate_url": "https://www.amazon.com.br/dp/PREVIA_SIMULACAO"}
            )
            picked.append(c)
            approved[key] += 1
        logger.info(
            "Amazon distribuição | Aprovados=%s | Consultas=%s", approved, attempts
        )
        return picked

    # --- ALTERAÇÃO PRINCIPAL: Redistribuição Dinâmica ---
    chosen_deals = pick(deals_raw, target_deals)

    # Se o Deals falhou (ou não preencheu a cota), a Bestseller assume o restante
    needed_best = count - len(chosen_deals)
    chosen_best = pick(best_raw, needed_best)

    # Se ainda faltar itens (por conflitos de categoria), tenta uma última vez com o que sobrou
    if len(chosen_deals) + len(chosen_best) < count:
        missing_final = count - len(chosen_deals) - len(chosen_best)
        leftover_best = [
            item for item in best_preview_pool if item["asin"] not in seen_asins
        ]
        extra_best = pick(leftover_best, missing_final)
        chosen_best.extend(extra_best)
    # ---------------------------------------------------

    # Prévias para curadoria humana (mantido igual)
    previews = []
    if origin == "LAB" and len(chosen_best) < count - len(chosen_deals):
        preview_asins = set(seen_asins)
        preview_titles = list(accepted_titles)
        groups = {}
        for item in best_preview_pool:
            groups.setdefault(item["category_slug"], []).append(item)
        target_previews = count - len(chosen_deals) - len(chosen_best)
        while groups and len(previews) < target_previews:
            for key in list(groups):
                item = groups[key].pop(0)
                if not groups[key]:
                    del groups[key]
                asin = item.get("asin")
                if (
                    not asin
                    or asin in preview_asins
                    or (asin, key) in attempted
                    or not item.get("title")
                    or not item.get("current_price")
                    or blocked(item, preview_titles)
                ):
                    continue
                previews.append(
                    {
                        **item,
                        "category_verified": False,
                        "validation_source": "grid_preview",
                        "publication_allowed": False,
                    }
                )
                preview_asins.add(asin)
                preview_titles.append(item["title"])
                if len(previews) >= target_previews:
                    break

    logger.info(
        "Amazon %s: validados=%s | prévias de grade=%s",
        origin,
        len(chosen_deals) + len(chosen_best),
        len(previews),
    )
    logger.info("Amazon qualidade | Rejeitados=%s", quality_rejections)
    metrics["quality_rejections"] = quality_rejections
    metrics.update(deals_metrics)
    metrics["quality_preapproved"] = pre_quality_passed
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)

    return {
        "elapsed_ms": elapsed_ms,
        "origin": origin,
        "requested_categories": selected_categories,
        "requested_count": count,
        "requested_deals_pct": deals_pct,
        "connection_status": amazon_service.get_amazon_connection_status(),
        "collected_deals_count": collected_deals,
        "collected_bestsellers_count": collected_best,
        "raw_deals_count": len(deals_raw),
        "raw_bestsellers_count": len(best_raw),
        "accepted_categories": accepted_cats,
        "blocked_categories": [],
        "skipped_duplicates": skipped,
        "metrics": metrics,
        "chosen_deals_count": len(chosen_deals),
        "chosen_bestsellers_count": len(chosen_best),
        "items": chosen_deals + chosen_best,
        "preview_items": previews,
        "quality_rules": rules,
        "quality_rejected_items": quality_rejected_items,
    }


# ─────────────────────────────────────────────────────────────────────────
# Conversão + Enfileiramento (com detecção real de fallback de link longo)
# ─────────────────────────────────────────────────────────────────────────
_last_fallbacks: list[str] = []


def get_last_fallbacks() -> list[str]:
    return list(_last_fallbacks)


def clear_last_fallbacks() -> None:
    global _last_fallbacks
    _last_fallbacks = []


def convert_and_enqueue_amazon_item(
    asin: str,
    target_date: str,
    category_name: str = "Amazon: Auto",
    fallback_data: dict | None = None,
    priority: int = 0,
) -> bool:
    global _last_fallbacks
    if (fallback_data or {}).get("publication_allowed") is False:
        return False
    if _collection_blocked():
        return False
    product_url = f"https://www.amazon.com.br/dp/{asin}"

    try:
        catalog = get_available_amazon_categories()
        meta = catalog.get((fallback_data or {}).get("category_slug"))
        if fallback_data and fallback_data.get("category_slug") and not meta:
            return False
        if fallback_data and fallback_data.get("asin") != asin:
            return False
        validator = (
            (lambda body: _verify_product_category(body, meta, fallback_data, catalog))
            if meta
            else None
        )
        offer = amazon_service._build_amazon_offer_sync(
            product_url, category_validator=validator
        )
    except Exception as e:
        logger.error(f"_build_amazon_offer_sync falhou para {asin}: {e}")
        offer = None

    if offer and not offer.get("is_available", False):
        logger.info(f"⏭️ Produto Amazon indisponível ignorado: {asin}")
        return False

    if not offer or not offer.get("affiliate_url"):
        return False
    if not offer.get("current_price"):
        logger.info(f"⏭️ Produto Amazon sem preço ignorado antes de enfileirar: {asin}")
        return False

    if fallback_data and fallback_data.get("source") in ("deals", "bestsellers"):
        checked = {**fallback_data, **offer}
        reason = _quality_rejection(checked, _quality_config(), final=True)
        if reason:
            logger.info("Amazon qualidade | ASIN=%s | Fila rejeitada=%s", asin, reason)
            return False

    if not amazon_service.is_short_amazon_link(offer.get("affiliate_url")):
        _last_fallbacks.append(asin)
        category_name = f"{category_name} (fallback)"

    msg = amazon_service.format_product_message(offer)
    add_to_queue(
        store="Amazon",
        product_url=product_url,
        message=msg,
        media_url=offer.get("image_url") or (fallback_data or {}).get("image_url"),
        media_type="image",
        priority=priority,
        target_date=target_date,
        category=category_name,
    )
    return True


def generate_amazon_auto_offers_to_queue(
    count: int = 10, target_date: str | None = None
) -> dict:
    clear_last_fallbacks()

    if not target_date:
        target_date = datetime.now(CUIABA_TZ).strftime("%Y-%m-%d")

    if get_config("amazon_auto_enabled") != "1":
        return {"added": 0, "fallbacks": []}

    available_cats = get_available_amazon_categories()
    sim = simulate_amazon_offers_selection(count=count)
    added = 0
    for cand in sim["items"]:
        if _collection_blocked():
            break
        if added >= count:
            break
        ok = convert_and_enqueue_amazon_item(
            asin=cand["asin"],
            target_date=target_date,
            category_name=f"Amazon: {available_cats.get(cand['category_slug'], {}).get('label', 'Geral')}",
            fallback_data=cand,
            priority=0,
        )
        if ok:
            added += 1

    logger.info(
        f"✅ Amazon auto: {added}/{count} enfileiradas. "
        f"Fallbacks (link longo): {len(_last_fallbacks)}"
    )
    return {"added": added, "fallbacks": list(_last_fallbacks)}
