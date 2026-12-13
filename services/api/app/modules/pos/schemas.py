from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field


class POSIdentifyRequest(BaseModel):
    qr_token: str = Field(min_length=1, max_length=4096)


class POSClientRead(BaseModel):
    client_id: UUID
    masked_name: str
    loyalty_level: str
    cashback_percent: Decimal
    balance: int
    redeemable_points: int
