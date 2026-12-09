"""Synthetic test data.

All names, addresses and contacts are fictitious and clearly synthetic. Never submit them to a
live provider.
"""

from __future__ import annotations

from decimal import Decimal

from anyshipping.enums import CustomsContents, NonDeliveryOption
from anyshipping.models import (
    Address,
    CustomsDeclaration,
    CustomsItem,
    CustomsNotApplicable,
    Dimensions,
    Money,
    Parcel,
    Party,
    ShipmentRequest,
)

__all__ = [
    "SYNTHETIC_RECIPIENT_FR",
    "SYNTHETIC_RECIPIENT_JP",
    "SYNTHETIC_SENDER_FR",
    "SYNTHETIC_SENDER_US",
    "domestic_request",
    "international_request",
]

SYNTHETIC_SENDER_FR = Party(
    name="Synthetic Sender",
    organization="Example Shop SAS (synthetic)",
    phone="+33 1 00 00 00 00",
    email="sender@example.invalid",
    address=Address(
        country_code="FR",
        lines=("1 rue de l'Exemple",),
        city="Lyon",
        postal_code="69000",
    ),
)
SYNTHETIC_RECIPIENT_FR = Party(
    name="Synthétique Destinataire",
    address=Address(
        country_code="FR", lines=("2 avenue Fictive",), city="Paris", postal_code="75000"
    ),
)
SYNTHETIC_SENDER_US = Party(
    name="Synthetic Warehouse",
    email="warehouse@example.invalid",
    address=Address(
        country_code="US",
        lines=("100 Example Street", "Suite 0"),
        city="Example City",
        administrative_area="CA",
        postal_code="90000",
    ),
)
SYNTHETIC_RECIPIENT_JP = Party(
    name="合成 受取人",
    address=Address(
        country_code="JP", lines=("架空町1-2-3",), city="東京都", postal_code="100-0000"
    ),
)


def domestic_request(
    *,
    sender: Party = SYNTHETIC_SENDER_FR,
    recipient: Party = SYNTHETIC_RECIPIENT_FR,
    mass_g: int = 1200,
    with_dimensions: bool = True,
) -> ShipmentRequest:
    return ShipmentRequest(
        sender=sender,
        recipient=recipient,
        parcels=(
            Parcel(
                mass_g=mass_g,
                dimensions=Dimensions(length_mm=300, width_mm=200, height_mm=100)
                if with_dimensions
                else None,
            ),
        ),
        customs=CustomsNotApplicable(reason="domestic"),
        customer_reference="order-0001",
        authorization_reference="auth-synthetic-0001",
    )


def international_request(
    *, sender: Party = SYNTHETIC_SENDER_US, recipient: Party = SYNTHETIC_RECIPIENT_JP
) -> ShipmentRequest:
    return ShipmentRequest(
        sender=sender,
        recipient=recipient,
        parcels=(
            Parcel(mass_g=850, dimensions=Dimensions(length_mm=250, width_mm=180, height_mm=60)),
        ),
        customs=CustomsDeclaration(
            contents=CustomsContents.MERCHANDISE,
            items=(
                CustomsItem(
                    description="Cotton T-shirt (synthetic test item)",
                    quantity=2,
                    unit_value=Money(amount=Decimal("12.50"), currency="USD"),
                    unit_mass_g=200,
                    origin_country="US",
                    hs_code="6109.10",
                ),
            ),
            certify=True,
            signer="Synthetic Signer",
            non_delivery=NonDeliveryOption.RETURN,
        ),
        customer_reference="order-0002",
    )
