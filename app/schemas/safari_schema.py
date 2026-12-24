from datetime import date
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field


class SafariBlockCreate(BaseModel):
    variantIds: List[str] = []
    startDate: str
    endDate: str
    reason: str
    blockType: str
    time_slot: Optional[str] = Field(default=None, alias="timeSlot")

    model_config = ConfigDict(populate_by_name=True)


class SafariBlockResponse(BaseModel):
    id: UUID
    listing_id: UUID
    variant_id: Optional[UUID] = None
    start_date: date
    end_date: date
    time_slot: Optional[str] = None
    reason: Optional[str] = None
    block_type: Optional[str] = None

    @computed_field(alias="timeSlot")
    @property
    def timeSlot(self) -> Optional[str]:
        return self.time_slot

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class SafariBlockListResponse(BaseModel):
    blocks: List[SafariBlockResponse]


class SafariCalendarEntry(BaseModel):
    date: str
    available: bool
    total_units: int = 0
    booked_units: int = 0
    blocked_units: int = 0
    available_units: int = 0
    blocked_slots: List[str] = Field(default_factory=list)


class SafariVariantCalendar(BaseModel):
    id: UUID
    name: str
    entries: List[SafariCalendarEntry]


class SafariCalendarResponse(BaseModel):
    entries: List[SafariVariantCalendar]
