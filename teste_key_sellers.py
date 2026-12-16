import os
import time

from dotenv import load_dotenv
from shopee_service import ShopeeAffiliateAPI

load_dotenv()

api = ShopeeAffiliateAPI(
    app_id=os.getenv("SHOPEE_APP_ID"),
    app_secret=os.getenv("SHOPEE_APP_SECRET"),
)

TESTES = {
    "01 - Controle": "listType: 0, sortType: 2",
    "02 - Consulta atual": "isKeySeller: true, sortType: 1",
    "03 - Com listType 0": "listType: 0, isKeySeller: true, sortType: 1",
    "04 - Com listType 2": "listType: 2, isKeySeller: true, sortType: 1",
    "05 - Sem sortType": "listType: 0, isKeySeller: true",
    "06 - Ordenacao 2": "listType: 0, isKeySeller: true, sortType: 2",
    "07 - Somente Key Seller": "isKeySeller: true",
}

for nome, parametros in TESTES.items():

    print(f"\n{'=' * 60}")
    print(nome)
    print(parametros)
    print(f"{'=' * 60}")

    query = f"""
    query {{
        productOfferV2(
            {parametros},
            page: 1,
            limit: 20
        ) {{
            nodes {{
                itemId
                shopId
                shopName
                productName
                productCatIds
                priceMin
                commissionRate
                priceDiscountRate
                ratingStar
                sales
            }}
            pageInfo {{
                page
                limit
                hasNextPage
            }}
        }}
    }}
    """

    inicio = time.perf_counter()

    data = api._graphql_request(
        query,
        timeout=20,
        max_retries=0,
    )

    duracao = time.perf_counter() - inicio

    conn = (data or {}).get("productOfferV2")

    if not isinstance(conn, dict):
        print("STATUS: ERRO NA API")
        time.sleep(2)
        continue

    produtos = conn.get("nodes") or []

    print("STATUS: OK")
    print("Produtos:", len(produtos))
    print("Tempo:", round(duracao, 2), "s")
    print("Paginação:", conn.get("pageInfo"))

    for produto in produtos[:3]:

        print(
            f"\n{produto.get('productName')}"
            f"\nLoja: {produto.get('shopName')}"
            f"\nPreço: R$ {produto.get('priceMin')}"
            f"\nComissão: {produto.get('commissionRate')}"
            f"\nVendas: {produto.get('sales')}"
        )

    time.sleep(2)
