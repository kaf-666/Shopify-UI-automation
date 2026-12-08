"""Ordered case IDs shared by runners and result validation.

The smoke contract samples three fixed Direct PDPs per site.  Product 1 keeps
the historical IDs; products 2 and 3 use explicit ``P2`` / ``P3`` IDs so a
failure names the exact product sample instead of hiding it inside one case.
"""

DIRECT_PRODUCT_COUNT = 3
READONLY_DIRECT_PRODUCT_COUNT = 1

WEBSITE_DIRECT_CASE_IDS = (
    ("WSMOKE-DIRECT-01", "WSMOKE-DIRECT-02", "WSMOKE-DIRECT-03"),
    ("WSMOKE-DIRECT-P2-01", "WSMOKE-DIRECT-P2-02", "WSMOKE-DIRECT-P2-03"),
    ("WSMOKE-DIRECT-P3-01", "WSMOKE-DIRECT-P3-02", "WSMOKE-DIRECT-P3-03"),
)

READONLY_DIRECT_CASE_IDS = (
    ("RSMOKE-DIRECT-01", "RSMOKE-DIRECT-02"),
)

WEBSITE_MULTI_CART_CASE_ID = "WSMOKE-CART-MULTI-01"
WEBSITE_FIXED_CASE_IDS = [
    "WSMOKE-SEARCH-01", "WSMOKE-SEARCH-02", "WSMOKE-SEARCH-03", "WSMOKE-SEARCH-04",
    "WSMOKE-HOME-01", "WSMOKE-NAV-01", "WSMOKE-PLP-01", "WSMOKE-PDP-01",
    "WSMOKE-CART-01", "WSMOKE-CART-02", "WSMOKE-CART-03", "WSMOKE-CHECKOUT-01",
]


def website_direct_case_ids(slot: int) -> tuple[str, str, str]:
    if slot not in (1, 2, 3):
        raise ValueError(f"unsupported Direct sample slot: {slot}")
    return WEBSITE_DIRECT_CASE_IDS[slot - 1]


def website_case_ids(slots=(1, 2, 3)) -> list[str]:
    """Build the ordered Full contract for the configured Direct slots.

    Two-sample sites use slots ``1`` and ``3`` (color-variant/plugin-size plus
    native-color/native-size) instead of padding a missing plugin-color sample.
    """
    normalized = tuple(int(slot) for slot in slots)
    if len(normalized) not in (2, 3) or len(set(normalized)) != len(normalized):
        raise ValueError(f"unsupported Direct sample slots: {normalized}")
    if any(slot not in (1, 2, 3) for slot in normalized):
        raise ValueError(f"unsupported Direct sample slot: {normalized}")
    return [
        *[case_id for slot in normalized for case_id in website_direct_case_ids(slot)],
        WEBSITE_MULTI_CART_CASE_ID,
        *WEBSITE_FIXED_CASE_IDS,
    ]


WEBSITE_CASE_IDS = website_case_ids()
WEBSITE_CASE_IDS_2 = website_case_ids((1, 3))

READONLY_CASE_IDS = (
    *[case_id for product_ids in READONLY_DIRECT_CASE_IDS for case_id in product_ids],
    "RSMOKE-SEARCH-01", "RSMOKE-SEARCH-02", "RSMOKE-SEARCH-03", "RSMOKE-SEARCH-04",
    "RSMOKE-HOME-01", "RSMOKE-NAV-01", "RSMOKE-PLP-01", "RSMOKE-PDP-01",
    "RSMOKE-PDP-02",
)
