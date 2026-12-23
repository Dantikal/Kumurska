from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator


class POSIdentifyRequest(BaseModel):
    qr_token: str = Field(min_length=1, max_length=4096)


class POSClientRead(BaseModel):
    client_id: UUID
    masked_name: str
    loyalty_level: str
    cashback_percent: Decimal
    balance: int
    redeemable_points: int


class POSPurchaseItemCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    quantity: int = Field(gt=0)
    unit_price: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    line_total: Decimal = Field(ge=0, max_digits=12, decimal_places=2)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Название товара не может быть пустым")
        return value

    @model_validator(mode="after")
    def validate_line_total(self):
        expected = self.unit_price * self.quantity
        if self.line_total != expected:
            raise ValueError("Сумма позиции должна равняться цене, умноженной на количество")
        return self


class POSQuoteRequest(BaseModel):
    client_id: UUID
    items: list[POSPurchaseItemCreate] = Field(min_length=1)
    total_amount: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    purchased_at: datetime
    receipt_number: str | None = Field(default=None, max_length=100)
    external_id: str | None = Field(default=None, max_length=100)
    points_to_redeem: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_total_amount(self):
        items_total = sum(
            (item.line_total for item in self.items),
            start=Decimal("0.00"),
        )
        if self.total_amount != items_total:
            raise ValueError("Общая сумма покупки должна равняться сумме всех позиций")
        return self

    @field_validator("purchased_at")
    @classmethod
    def validate_purchased_at_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Дата покупки должна содержать часовой пояс")
        return value


class POSQuoteRead(BaseModel):
    quote_id: UUID
    total_amount: Decimal
    points_to_redeem: int
    paid_amount: Decimal
    expires_at: datetime
    status: str


class POSConfirmRequest(BaseModel):
    quote_id: UUID
    external_id: str = Field(min_length=1, max_length=100)


class POSCancelRequest(BaseModel):
    quote_id: UUID
    reason: str | None = Field(default=None, max_length=255)


class POSConfirmRead(BaseModel):
    quote_id: UUID
    purchase_id: UUID
    external_id: str
    status: str
    total_amount: Decimal
    paid_amount: Decimal
    points_redeemed: int
    cashback_earned: int


class POSRefundRequest(BaseModel):
    purchase_id: UUID | None = None
    original_external_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
    )
    refund_external_id: str = Field(
        min_length=1,
        max_length=100,
    )
    amount: Decimal = Field(
        gt=0,
        max_digits=12,
        decimal_places=2,
    )
    reason: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def validate_purchase_reference(self):
        if (self.purchase_id is None) == (self.original_external_id is None):
            raise ValueError("Укажите ровно один идентификатор исходной покупки")
        return self


class POSRefundRead(BaseModel):
    refund_id: UUID
    purchase_id: UUID
    refund_external_id: str
    amount: Decimal
    total_refunded: Decimal
    purchase_status: str
