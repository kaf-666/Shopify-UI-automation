import pytest

from tests.website_smoke_v1_cases import checkout_variant_matches


@pytest.mark.parametrize("variant,color,size,expected", [
    ("Aqua Blue Size: 16W", "Aqua Blue", "16W", (True, True)),
    ("Aqua BlueSize: 16W", "Aqua Blue", "16W", (True, True)),
    ("Aqua BlueSize: 16W", "Aqua", "16W", (False, False)),
    ("Aqua BlueSize: 16W", "Aqua Blue", "16", (True, False)),
    ("Oversize: 2", "Over", "2", (False, False)),
    ("Pink / 2", "Pink", "2", (True, True)),
    ("Dark Pink Size: 20", "Pink", "2", (False, False)),
    ("Pink Size: 20", "Pink", "2", (True, False)),
    ("Pink", "Pink", "2", (False, False)),
    ("Black Size: 2 Discount code MON10 (-$15.99)", "Black", "2", (True, True)),
    ("BlackSize: 2 Discount code MON10 (-$15.99)", "Black", "2", (True, True)),
    ("BlackSize: US00Discount codeFIRST ORDER 10% OFF (-$19.29)",
     "Black", "US00", (True, True)),
    ("Black Size: 2 MON10 (-$15.99)", "Black", "2", (True, True)),
    ("Black Size: 2 Discount code (-$15.99)", "Black", "2", (True, True)),
    ("Aqua Blue Size: US0 Discount code CYBER MONDAY 15% OFF (-$27.00)",
     "Aqua Blue", "US0", (True, True)),
    ("Aqua BlueSize: US0 Discount code CYBER MONDAY 15% OFF (-$27.00)",
     "Aqua Blue", "US0", (True, True)),
    ("Black Size: 16 Discount code MON10 (-$15.99)", "Black", "16W", (True, False)),
    ("Black Size: 2 Discount code MON10 (-$15.99) extra", "Black", "2", (True, False)),
    ("Black Size: 2 (-$15.99)", "Black", "2", (True, False)),
    ("Emerald Color: Emerald Size: 2 Discount code MON10 (-$14.59)",
     "Emerald", "2", (True, True)),
    ("EmeraldColor: EmeraldSize: 2Discount code MON10 (-$14.59)",
     "Emerald", "2", (True, True)),
    ("Emerald Color: Emerald Size: 2 Discount code MON10 (-$14.59)",
     "Black", "2", (False, False)),
    ("Emerald Color: Emerald Size: 2 Discount code MON10 (-$14.59)",
     "Emerald", "4", (True, False)),
    ("Emerald Color: Black Size: 2", "Black", "2", (True, True)),
    ("Emerald Color: Emerald", "Emerald", "2", (False, False)),
])
def test_checkout_option_values_are_compared_as_complete_values(variant, color, size, expected):
    assert checkout_variant_matches(variant, color, size) == expected
