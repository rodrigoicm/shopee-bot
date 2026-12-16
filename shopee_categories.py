"""Catálogo Shopee persistido no SQLite, atualizado sob demanda."""
import json
import logging
import time
import threading
from datetime import datetime, timezone, timedelta
from functools import lru_cache
import unicodedata
import requests
from database import get_config, update_config

KEY = "shopee_official_catalog_v1"
URL = "https://seller.shopee.com.br/help/api/v3/global_category/list/"
logger = logging.getLogger(__name__)
_sync_lock = threading.Lock()

@lru_cache(maxsize=2)
def _decode(raw):
    snapshot = json.loads(raw)
    data = snapshot["categories"]
    validate_catalog(data)
    return snapshot

def load_catalog():
    raw = get_config(KEY)
    if not raw:
        raise ValueError("Catálogo não sincronizado. Atualize pelo Portal.")
    return _decode(raw)["categories"]

def updated_at():
    raw = get_config(KEY)
    return _decode(raw)["updated_at"] if raw else "Ainda não sincronizado"

def validate_catalog(data):
    if not isinstance(data, dict) or not data:
        raise ValueError('Catálogo Shopee inválido')
    for key, node in data.items():
        path = node['path_ids']
        if (str(node['id']) != key or not path or path[-1] != node['id']
            or len(path) != node['level'] or len(set(path)) != len(path)
            or node['parent_id'] != (path[-2] if len(path)>1 else None)):
            raise ValueError(f'Categoria inválida: {key}')
        for i, ancestor in enumerate(path):
            if data.get(str(ancestor), {}).get('path_ids') != path[:i+1]:
                raise ValueError(f'Hierarquia inválida: {key}')
    return data


def build_catalog(rows):
    data = {}
    for row in rows:
        path = row["path"]
        if not path or path[-1]["category_id"] != row["category_id"] or path[-1]["category_name"] != row["category_name"]:
            raise ValueError("Registro com caminho inconsistente")
        for i, node in enumerate(path):
            cid = node["category_id"]
            if type(cid) is not int or cid <= 0 or not isinstance(node["category_name"], str) or not node["category_name"].strip():
                raise ValueError("ID ou nome inválido")
            item = {"id": cid, "name": node["category_name"], "parent_id": path[i-1]["category_id"] if i else None,
                    "level": i+1, "path_ids": [n["category_id"] for n in path[:i+1]],
                    "path_names": [n["category_name"] for n in path[:i+1]]}
            if str(cid) in data and data[str(cid)] != item:
                raise ValueError(f"Conflito de hierarquia: {cid}")
            data[str(cid)] = item
    return validate_catalog(data)

def sync_catalog():
    if not _sync_lock.acquire(blocking=False):
        raise RuntimeError("Sincronização já em andamento")
    try:
        rows = {}
        total = None
        with requests.Session() as session:
            session.headers.update({"Accept": "application/json", "Accept-Language": "pt-BR"})
            for page in range(1, 151):
                response = session.get(URL, params={"page": page, "size": 100}, timeout=30, allow_redirects=False)
                if response.status_code != 200:
                    raise RuntimeError(f"HTTP {response.status_code} na página {page}")
                payload = response.json()
                if payload.get("code") != 0:
                    raise ValueError("API retornou erro")
                data = payload["data"]
                count = data["total"]
                if type(count) is not int or count <= 0 or (total is not None and total != count):
                    raise ValueError("Total inválido ou alterado durante a coleta")
                total = count
                batch = data["global_cats"]
                if not isinstance(batch, list) or not batch:
                    raise ValueError("Página vazia antes do fim da coleta")
                for row in batch:
                    cid = row["category_id"]
                    if cid in rows:
                        raise ValueError("Categoria repetida durante paginação")
                    rows[cid] = row
                if len(rows) > total:
                    raise ValueError("Total coletado excede total informado")
                logger.info("Shopee catálogo: página %s, %s/%s", page, len(rows), total)
                if len(rows) == total:
                    break
                time.sleep(1)
        if len(rows) != total:
            raise ValueError("Coleta incompleta")
        catalog = build_catalog(list(rows.values()))
        snapshot = {"updated_at": datetime.now(timezone(timedelta(hours=-4))).strftime("%d/%m/%Y %H:%M"), "total_source": total, "categories": catalog}
        # Uma única gravação SQLite: catálogo e data são substituídos juntos.
        update_config(KEY, json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")))
        return catalog
    finally:
        _sync_lock.release()

def normalize(name):
    return ''.join(c for c in unicodedata.normalize('NFKD', name.casefold().strip()) if not unicodedata.combining(c))

def resolve_selection(values, catalog=None):
    catalog = load_catalog() if catalog is None else catalog
    roots = {normalize(n['name']): n for n in catalog.values() if n['level']==1}
    aliases = {'casa e construcao': '100636'}
    selected, unresolved = {}, []
    for value in values:
        value = str(value).strip()
        if not value:
            continue
        node = catalog.get(value) or roots.get(normalize(value)) or catalog.get(aliases.get(normalize(value), ''))
        if not node or node['level'] > 3:
            unresolved.append(value)
        else:
            selected[node['id']] = node
    return [n for n in selected.values() if not any(p in selected for p in n['path_ids'][:-1])], unresolved

def matches_category(offer, category):
    actual = offer.get('productCatIds')
    expected = category['path_ids']
    if not isinstance(actual, list) or not 1 <= len(expected) <= 3 or len(actual) < len(expected):
        return False
    try:
        return all((type(a) is int or isinstance(a, str) and a.isdecimal()) and int(a)==b for a,b in zip(actual, expected))
    except (ValueError, TypeError):
        return False
