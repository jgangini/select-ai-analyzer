import json
import unicodedata
from pathlib import Path

import pytest

from apps.backend.app.select_ai.service import SelectAIAnalyticsService


SALES = {"owner": "SH_DEMO", "name": "SALES"}
TRANSACTIONS = {"owner": "FLEXCUBE_DEMO", "name": "FLEX_EXT_ACCOUNT_TRANSACTIONS"}
PRODUCTS = {"owner": "SH_DEMO", "name": "PRODUCTS"}
DEPOSITS = {"owner": "FLEXCUBE_DEMO", "name": "FLEX_ICTM_TD_DETAILS"}

RANKING = "productos con mayor facturación en las ventas históricas"
EXCLUDED = f"No muestres los {RANKING}."
REGRESSION = f"{EXCLUDED} ¿Qué productos hay?"
AFFIRMATIVE = f"¿Cuáles son los tres {RANKING}?"


class CatalogService(SelectAIAnalyticsService):
    def __init__(self, catalog: list[dict[str, object]]) -> None:
        self.catalog = catalog

    def _registered_source_objects(self) -> list[dict[str, object]]:
        return self.catalog


def synthetic_catalog(size: int) -> list[dict[str, object]]:
    catalog = [
        {**TRANSACTIONS, "columns": ["ACCOUNT_NO", "TRN_DT", "LCY_AMOUNT", "DRCR_IND", "PRODUCT_CODE"]},
        {**SALES, "columns": ["PROD_ID", "QUANTITY_SOLD", "AMOUNT_SOLD"]},
    ]
    if size == 2:
        return catalog
    return [
        *catalog,
        {**PRODUCTS, "columns": ["PROD_ID", "PROD_NAME"]},
        {**DEPOSITS, "columns": ["REFERENCE_NO", "LIQD_DATE"]},
        *[
            {"owner": "FLEXCUBE_DEMO", "name": f"FIXTURE_{index:02d}", "columns": ["ID"]}
            for index in range(1, size - len(catalog) - 1)
        ],
    ]


def question_form(question: str, form: str) -> str:
    if form == "facturacion-nfd":
        return question.replace("facturación", unicodedata.normalize("NFD", "facturación"))
    return unicodedata.normalize(form, question)


EXCLUSION_QUESTIONS = {
    "no-muestres": REGRESSION,
    "sin-mostrar": f"¿Qué productos hay, sin mostrar los {RANKING}?",
    "excluye": f"Excluye los {RANKING}: ¿Qué productos hay?",
    "no-mostrar": f"No mostrar los {RANKING}; ¿Qué productos hay?",
    "no-incluir": f"No incluir los {RANKING}\n¿Qué productos hay?",
    "no-listar": f"No listar los {RANKING}. ¿Qué productos hay?",
    "no-enumerar": f"No enumerar los {RANKING}. ¿Qué productos hay?",
}
CONTROL_QUESTIONS = [
    pytest.param(AFFIRMATIVE, SALES, id="ranking"),
    pytest.param(f"Sin usar datos bancarios, {AFFIRMATIVE}", SALES, id="ranking-sin-datos-bancarios"),
    pytest.param(f"No mostrar datos bancarios. {AFFIRMATIVE}", SALES, id="ranking-no-mostrar-datos"),
    pytest.param(
        question_form(f"No mostrar datos bancarios; {AFFIRMATIVE}", "NFD"),
        SALES,
        id="ranking-no-mostrar-datos-punto-y-coma-nfd",
    ),
    pytest.param(
        f"No mostrar datos bancarios, muestra los tres {RANKING}.",
        SALES,
        id="ranking-no-mostrar-datos-coma",
    ),
    pytest.param(
        f"{EXCLUDED.removesuffix('.')}; ¿Qué productos hay?",
        TRANSACTIONS,
        id="exclusion-no-muestres-punto-y-coma",
    ),
    pytest.param(f"{EXCLUDED} ¿Qué productos hay en SH_DEMO.SALES?", SALES, id="exclusion-con-sales-explicita"),
    pytest.param(
        f"{AFFIRMATIVE} Usa FLEXCUBE_DEMO.FLEX_EXT_ACCOUNT_TRANSACTIONS.",
        TRANSACTIONS,
        id="ranking-con-transacciones-explicita",
    ),
    pytest.param("¿Cuál es el volumen de transacciones por producto?", TRANSACTIONS, id="transacciones"),
    pytest.param("¿Qué cargo inusual se registró para revisar la facturación de ventas?", TRANSACTIONS, id="cargo"),
    pytest.param(f"{EXCLUDED} ¿Qué cargo inusual se registró?", TRANSACTIONS, id="exclusion-con-cargo"),
    pytest.param(
        f"¿Qué cargo inusual se registró, excluye los {RANKING}?",
        TRANSACTIONS,
        id="cargo-con-exclusion-inline",
    ),
]
LARGE_CATALOG_CONTROLS = [
    pytest.param("¿Qué depósito vence primero?", DEPOSITS, id="vencimiento"),
    pytest.param(f"{EXCLUDED} ¿Qué depósito vence primero?", DEPOSITS, id="exclusion-con-vencimiento"),
    pytest.param(f"{EXCLUDED} ¿Qué productos hay en SH_DEMO.PRODUCTS?", PRODUCTS, id="exclusion-con-products-explicita"),
]
COMPOUND_QUESTIONS = [
    pytest.param(
        f"No muestres, por favor, los {RANKING}. ¿Qué productos hay?",
        TRANSACTIONS,
        id="exclusion-con-inciso-entre-comas",
    ),
    pytest.param(
        f"No muestres (por favor) los {RANKING}. ¿Qué productos hay?",
        TRANSACTIONS,
        id="exclusion-con-inciso-entre-parentesis",
    ),
    pytest.param(
        f"No mostrar datos bancarios pero muestra los tres {RANKING}.",
        SALES,
        id="ranking-con-pero",
    ),
    pytest.param(
        f"No mostrar datos bancarios, pero muestra los tres {RANKING}.",
        SALES,
        id="ranking-con-coma-y-pero",
    ),
    pytest.param(
        f"No mostrar datos bancarios pero muestra los tres {RANKING} en SH_DEMO.SALES.",
        SALES,
        id="ranking-con-pero-y-sales-explicita",
    ),
    pytest.param(
        f"No muestres, por favor, los {RANKING}. ¿Qué productos hay en SH_DEMO.SALES?",
        SALES,
        id="inciso-con-sales-explicita",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, muestra los tres {RANKING}.",
        SALES,
        id="ranking-despues-de-por-favor-con-coma",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor; muestra los tres {RANKING}.",
        SALES,
        id="ranking-despues-de-por-favor-con-punto-y-coma",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, pero muestra los tres {RANKING}.",
        SALES,
        id="ranking-despues-de-por-favor-con-pero",
    ),
    pytest.param(
        f"No listar, POR FAVOR, los {RANKING}. ¿Qué productos hay?",
        TRANSACTIONS,
        id="exclusion-despues-de-por-favor-en-mayusculas",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, y enumera los tres {RANKING}.",
        SALES,
        id="ranking-despues-de-por-favor-con-otro-verbo",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, muéstrame los tres {RANKING}.",
        SALES,
        id="ranking-despues-de-por-favor-con-verbo-acentuado",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, muestra los tres {RANKING}. "
        "Usa FLEXCUBE_DEMO.FLEX_EXT_ACCOUNT_TRANSACTIONS.",
        TRANSACTIONS,
        id="ranking-despues-de-por-favor-con-tabla-explicita",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, me puedes mostrar los tres {RANKING}.",
        SALES,
        id="ranking-coma-me-puedes",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor; me puedes mostrar los tres {RANKING}.",
        SALES,
        id="ranking-punto-y-coma-me-puedes",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, puedes mostrar los tres {RANKING}.",
        SALES,
        id="ranking-coma-puedes",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, y ahora muéstrame los tres {RANKING}.",
        SALES,
        id="ranking-coma-y-ahora",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor; y ahora muéstrame los tres {RANKING}.",
        SALES,
        id="ranking-punto-y-coma-y-ahora",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, y ahora sí muéstrame los tres {RANKING}.",
        SALES,
        id="ranking-coma-y-ahora-si",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor; y ahora sí muéstrame los tres {RANKING}.",
        SALES,
        id="ranking-punto-y-coma-y-ahora-si",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, y sí me puedes mostrar los tres {RANKING} de 2025.",
        SALES,
        id="ranking-si-con-pronombre-y-2025",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, y ahora sí muéstrame los tres {RANKING}. "
        "Usa FLEXCUBE_DEMO.FLEX_EXT_ACCOUNT_TRANSACTIONS.",
        TRANSACTIONS,
        id="ranking-ahora-si-con-tabla-explicita",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, ni listar los {RANKING}. ¿Qué productos hay?",
        TRANSACTIONS,
        id="exclusion-coordinada-con-ni",
    ),
    pytest.param(
        f"No listar, por favor, los {RANKING}. ¿Qué productos hay en SH_DEMO.SALES?",
        SALES,
        id="exclusion-coordinada-con-sales-explicita",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, y ahora me puedes mostrar los tres {RANKING} de 2024.",
        SALES,
        id="ranking-historico-2024",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, y ahora me puedes mostrar los tres {RANKING} de 2025.",
        SALES,
        id="ranking-historico-2025",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, y ahora sí que puedes mostrar los tres {RANKING}.",
        SALES,
        id="ranking-coma-y-ahora-si-que",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor; y ahora sí que puedes mostrar los tres {RANKING}.",
        SALES,
        id="ranking-punto-y-coma-y-ahora-si-que",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, y después sí nos podrías mostrar los tres {RANKING} de 2024.",
        SALES,
        id="ranking-despues-si-con-pronombre-y-2024",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, y después sí que nos podrías mostrar los tres {RANKING} de 2024.",
        SALES,
        id="ranking-despues-si-que-con-pronombre-y-2024",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, ni listar los tres {RANKING} de 2024. ¿Qué productos hay?",
        TRANSACTIONS,
        id="exclusion-coordinada-con-ni-y-2024",
    ),
    pytest.param(
        f"No mostrar datos bancarios, por favor, y ahora sí que puedes mostrar los tres {RANKING}. "
        "Usa FLEXCUBE_DEMO.FLEX_EXT_ACCOUNT_TRANSACTIONS.",
        TRANSACTIONS,
        id="ranking-si-que-con-tabla-explicita",
    ),
]

CLAUSE_BOUNDARY_QUESTIONS = [
    pytest.param("y ahora sí que me gustaría que me mostraras", SALES, id="peticion-subordinada"),
    pytest.param("y mejor muéstrame", SALES, id="peticion-con-mejor"),
    pytest.param("y también podrías mostrar", SALES, id="peticion-con-tambien"),
    pytest.param("y ahora sí que mejor nos puedes mostrar", SALES, id="peticion-con-enfasis-y-mejor"),
    pytest.param("y por último preferiría que nos indicaras", SALES, id="peticion-reservada"),
    pytest.param("ni listar", TRANSACTIONS, id="negacion-con-ni"),
    pytest.param("y tampoco listar", TRANSACTIONS, id="negacion-con-tampoco"),
    pytest.param("y entonces tampoco me mostrarías", TRANSACTIONS, id="negacion-con-adverbio"),
    pytest.param("y entonces sí que me lo mostrarías", SALES, id="peticion-con-adverbio"),
    pytest.param(
        "y, aun así, tampoco me presentarías", TRANSACTIONS, id="negacion-con-inciso-adverbial"
    ),
    pytest.param(
        "y, aun así, sí que me presentarías", SALES, id="peticion-con-inciso-adverbial"
    ),
    pytest.param(
        "y entonces, en cualquier caso, tampoco pediría que nos indicaras",
        TRANSACTIONS,
        id="negacion-con-inciso-de-varias-palabras",
    ),
    pytest.param(
        "y entonces, en cualquier caso, preferiría que nos indicaras",
        SALES,
        id="peticion-con-inciso-de-varias-palabras",
    ),
]


@pytest.mark.parametrize("size", [2, 67])
@pytest.mark.parametrize("form", ["NFC", "facturacion-nfd", "NFD"])
@pytest.mark.parametrize("variant", EXCLUSION_QUESTIONS)
def test_excluded_sales_ranking_follows_standard_routing(size: int, form: str, variant: str) -> None:
    service = CatalogService(synthetic_catalog(size))
    question = question_form(EXCLUSION_QUESTIONS[variant], form)

    assert service.resolve_scoped_objects(question) == [TRANSACTIONS]


@pytest.mark.parametrize("size", [2, 67])
@pytest.mark.parametrize(("question", "expected"), CONTROL_QUESTIONS)
def test_sales_ranking_preserves_routing_controls(size: int, question: str, expected: dict[str, str]) -> None:
    service = CatalogService(synthetic_catalog(size))

    assert service.resolve_scoped_objects(question) == [expected]


@pytest.mark.parametrize(("question", "expected"), LARGE_CATALOG_CONTROLS)
def test_sales_ranking_preserves_other_demo_tables(question: str, expected: dict[str, str]) -> None:
    service = CatalogService(synthetic_catalog(67))

    assert service.resolve_scoped_objects(question) == [expected]


@pytest.mark.parametrize("size", [2, 67])
@pytest.mark.parametrize("form", ["NFC", "NFD"])
@pytest.mark.parametrize(("question", "expected"), COMPOUND_QUESTIONS)
def test_sales_ranking_preserves_compound_question_routing(
    size: int, form: str, question: str, expected: dict[str, str]
) -> None:
    service = CatalogService(synthetic_catalog(size))

    assert service.resolve_scoped_objects(question_form(question, form)) == [expected]


@pytest.mark.parametrize("size", [2, 67])
@pytest.mark.parametrize("form", ["NFC", "NFD"])
@pytest.mark.parametrize("delimiter", [",", ";"], ids=["coma", "punto-y-coma"])
@pytest.mark.parametrize(("clause", "expected"), CLAUSE_BOUNDARY_QUESTIONS)
def test_sales_ranking_respects_exclusion_clause_boundaries(
    size: int, form: str, delimiter: str, clause: str, expected: dict[str, str]
) -> None:
    question = f"No mostrar datos bancarios, por favor{delimiter} {clause} los tres {RANKING}."
    service = CatalogService(synthetic_catalog(size))

    assert service.resolve_scoped_objects(question_form(question, form)) == [expected]


@pytest.mark.parametrize("size", [2, 67])
@pytest.mark.parametrize("form", ["NFC", "NFD"])
@pytest.mark.parametrize("article", ["los ", ""], ids=["con-articulo", "sin-articulo"])
def test_sales_ranking_keeps_negated_object_with_relative_clause(
    size: int, form: str, article: str
) -> None:
    question = (
        f"No muestres, por favor, {article}productos que puedas mostrar "
        "con mayor facturación en las ventas históricas. ¿Qué productos hay?"
    )
    service = CatalogService(synthetic_catalog(size))

    assert service.resolve_scoped_objects(question_form(question, form)) == [TRANSACTIONS]


_FIXED_CLAUSE_MATRIX = [
    json.loads(line)
    for line in Path(__file__).with_name("matriz-fija-dep96.jsonl").read_text(encoding="utf-8").splitlines()
]


@pytest.mark.parametrize("case", _FIXED_CLAUSE_MATRIX, ids=lambda case: case["id"])
def test_fixed_sales_clause_matrix(case):
    service = CatalogService(synthetic_catalog(case["catalogo"]))

    assert service.resolve_scoped_objects(case["consulta"]) == case["esperado"]
