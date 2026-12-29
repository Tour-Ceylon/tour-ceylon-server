import pytest
from pydantic import ValidationError

from app.schemas.addon_schema import AddOnCreate
from app.schemas.admin.listings import ListingVariantAdminInput


def test_addon_price_has_an_upper_limit():
    AddOnCreate(listing_id="3f2c1d1e-9d0e-4a55-8f5b-0d6f2a1b7c11", name="Breakfast", price=1500)
    with pytest.raises(ValidationError):
        AddOnCreate(listing_id="3f2c1d1e-9d0e-4a55-8f5b-0d6f2a1b7c11", name="Typo", price=150_000_000)


@pytest.mark.parametrize("amount,cap", [(50_000_000, 5), (100, 5000)])
def test_variant_price_and_capacity_limits(amount, cap):
    with pytest.raises(ValidationError):
        ListingVariantAdminInput(
            name="Std", bookingUnit="per_person", capacityMax=cap,
            pricing={"amount": amount, "currency": "LKR", "priority": 0},
        )


def test_variant_normal_values_pass():
    ListingVariantAdminInput(
        name="Std", bookingUnit="per_person", capacityMin=1, capacityMax=10,
        pricing={"amount": 7500, "currency": "LKR", "priority": 0},
    )
