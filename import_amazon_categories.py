import json
import sqlite3

from pathlib import Path
from datetime import datetime
from contextlib import closing

from bs4 import BeautifulSoup

from amazon_auto import (
    _parse_category_navigation,
    get_available_amazon_categories,
    _CATEGORY_CACHE_KEY,
    _CATEGORY_SYNC_LOCK,
    CUIABA_TZ,
)

from database import DB_NAME

BASE_DIR = Path(__file__).resolve().parent
DEBUG_DIR = BASE_DIR / "debug" / "amazon"


def load_categories(file_path: Path) -> dict:
    """
    Extrai categorias de um HTML válido da Amazon,
    sem realizar requisições HTTP.
    """

    if not file_path.is_file():
        print(f"Arquivo não encontrado: {file_path}")
        return {}

    html = file_path.read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")

    title = soup.title.get_text(strip=True) if soup.title else ""

    if "mais vendidos" not in title.casefold():
        print(f"Página inválida: {file_path.name}")
        return {}

    categories = _parse_category_navigation(html)

    print(f"{file_path.name}: " f"{len(categories)} categorias encontradas")

    return categories


def main():
    print("\n" + "=" * 60)
    print("IMPORTAÇÃO LOCAL DE CATEGORIAS AMAZON")
    print("=" * 60)

    print("\nModo: offline")
    print("Requisições HTTP: nenhuma")
    print("Cookies de afiliado: não utilizados")
    print("Diretório:", DEBUG_DIR)

    root_file = DEBUG_DIR / "bestsellers_last_valid.html"

    with _CATEGORY_SYNC_LOCK:

        previous = get_available_amazon_categories()

        print(
            "\nCategorias existentes no banco:",
            len(previous),
        )

        print("\n--- DEPARTAMENTOS ---\n")

        root_categories = load_categories(root_file)

        roots = {
            key: value
            for key, value in root_categories.items()
            if not value.get("parent")
        }

        old_roots = {key for key, value in previous.items() if not value.get("parent")}

        # Proteção contra catálogo vazio ou incompleto.
        if len(roots) < 3:
            print("\nERRO: catálogo principal inválido.")
            print("Nenhuma alteração realizada.")
            return

        if old_roots and (len(set(roots) & old_roots) < len(old_roots) * 0.7):
            print("\nERRO: catálogo aparentemente incompleto.")
            print("Catálogo anterior preservado.")
            return

        # Preserva os registros existentes.
        categories = {
            **previous,
            **roots,
        }

        print("\n--- SUBCATEGORIAS ---\n")

        imported_files = 0

        for file_path in sorted(DEBUG_DIR.glob("*_last_valid.html")):
            if file_path == root_file:
                continue

            parsed = load_categories(file_path)

            imported_count = 0

            for key, value in parsed.items():

                parent = value.get("parent")
                browse_node = value.get("browse_node_id")

                # Importa somente subcategorias válidas
                # vinculadas a departamentos conhecidos.
                if parent and parent in categories and browse_node:
                    categories[key] = value
                    imported_count += 1

            if imported_count:
                imported_files += 1

            print(f"  Subcategorias aproveitadas: " f"{imported_count}")

        # Ordena alfabeticamente.
        categories = dict(
            sorted(
                categories.items(),
                key=lambda item: (item[1]["label"].casefold()),
            )
        )

        updated_at = datetime.fromtimestamp(
            root_file.stat().st_mtime,
            tz=CUIABA_TZ,
        ).strftime("%d/%m/%Y %H:%M")

        imported_at = datetime.now(CUIABA_TZ).strftime("%d/%m/%Y %H:%M")

        payload = {
            "categories": categories,
            "updated_at": updated_at,
            "imported_at": imported_at,
            "source": "local_html",
        }

        print("\n--- GRAVANDO NO SQLITE ---\n")

        db_path = Path(DB_NAME).resolve()

        if not db_path.is_file():
            print(f"ERRO: banco não encontrado: {db_path}")
            return

        try:
            with closing(sqlite3.connect(db_path, timeout=10)) as conn, conn:

                conn.executemany(
                    """
                    INSERT OR REPLACE INTO config(key, value)
                    VALUES (?, ?)
                    """,
                    [
                        (
                            _CATEGORY_CACHE_KEY,
                            json.dumps(
                                payload,
                                ensure_ascii=False,
                            ),
                        ),
                        (
                            "amazon_categories_updated_at",
                            updated_at,
                        ),
                    ],
                )

        except sqlite3.Error as exc:
            print(f"ERRO ao gravar no banco: {exc}")
            return

        departments = sum(1 for value in categories.values() if not value.get("parent"))

        subcategories = sum(1 for value in categories.values() if value.get("parent"))

        print("\n" + "=" * 60)
        print("RESULTADO DA IMPORTAÇÃO")
        print("=" * 60)

        print("Categorias anteriores:", len(previous))
        print("Departamentos:", departments)
        print("Subcategorias:", subcategories)
        print("Total de categorias:", len(categories))
        print("Arquivos de subcategorias:", imported_files)
        print("HTML principal capturado em:", updated_at)
        print("Importado em:", imported_at)
        print("Banco:", db_path)

        print("\n--- DEPARTAMENTOS E SUBCATEGORIAS ---\n")

        for key, value in categories.items():

            if value.get("parent"):
                continue

            print(f"[{key}] {value['label']}")

            children = [
                (child_key, child)
                for child_key, child in categories.items()
                if child.get("parent") == key
            ]

            for child_key, child in children:
                print(
                    f"    - {child['label']} " f"(Node: {child.get('browse_node_id')})"
                )

        print("\nCatálogo salvo com sucesso!")
        print("Nenhuma requisição HTTP realizada.")


if __name__ == "__main__":
    main()
