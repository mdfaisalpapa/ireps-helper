"""Typed data models for parsed IREPS tabulation data."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class FinancialQuote:
    """Single bidder's financial quote row from IREPS financial tabulation."""

    bid_id: str
    bidder_name: str
    rank: str
    qty: float | None = None
    basic_rate: float | None = None
    discount_pct: float | None = None
    packing: float | None = None
    forwarding: float | None = None
    freight: float | None = None
    gst_pct: float | None = None
    tur: float | None = None
    group_value: float | None = None
    is_group: bool = False
    group_name: str = ""


@dataclass
class BrandDeclaration:
    """Single bidder's Make/Brand declaration for a Goods or Service item."""

    bid_id: str
    bidder_name: str
    item_code: str
    item_type: str = "Unknown"
    brand: str = ""


@dataclass
class DigitalCertificate:
    """Digital signature certificate metadata from IREPS technical tabulation."""

    bidder_name: str
    vendor_code: str
    user_details: str
    serial_number: str
    issuer: str
    expiry_date: str
    bid_ip: str = ""
    certificate_details: str = ""


@dataclass
class ParsedIreps:
    """Structured representation of IREPS financial and technical tabulations."""

    schema_version: int = 1
    tender_dir: str = ""
    fin_source: str = ""
    tech_source: str = ""
    is_group_tender: bool = False
    financial_quotes: list[FinancialQuote] = field(default_factory=list)
    brand_declarations: list[BrandDeclaration] = field(default_factory=list)
    digital_certificates: list[DigitalCertificate] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ParsedIreps:
        """Deserialize from a dictionary produced by to_dict()."""
        return cls(
            schema_version=int(data.get("schema_version", 1)),
            tender_dir=str(data.get("tender_dir", "")),
            fin_source=str(data.get("fin_source", "")),
            tech_source=str(data.get("tech_source", "")),
            is_group_tender=bool(data.get("is_group_tender", False)),
            financial_quotes=[
                FinancialQuote(**q) for q in data.get("financial_quotes", [])
            ],
            brand_declarations=[
                BrandDeclaration(**b) for b in data.get("brand_declarations", [])
            ],
            digital_certificates=[
                DigitalCertificate(**d) for d in data.get("digital_certificates", [])
            ],
        )
