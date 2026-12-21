from datetime import datetime
from typing import Any, Dict, List, Optional
from uuid import UUID
from pydantic import BaseModel, EmailStr, ConfigDict, Field, computed_field, field_validator

from app.models.enum import UserRole


def _parse_role(value: Any) -> Optional[UserRole]:
    if value is None:
        return None
    if isinstance(value, UserRole):
        return value
    val_str = str(value).strip().upper()
    if val_str in ("CUSTOMER", "CLIENT"):
        return UserRole.TOURIST
    if hasattr(UserRole, val_str):
        return UserRole[val_str]
    return UserRole.TOURIST


class UserBase(BaseModel):
    """Base user schema with common fields"""
    clerk_user_id: Optional[str] = None
    email: EmailStr
    full_name: Optional[str] = None
    country: Optional[str] = None
    role: UserRole = UserRole.TOURIST
    is_active: bool = True

    @field_validator("role", mode="before")
    @classmethod
    def validate_role(cls, v):
        res = _parse_role(v)
        return res if res is not None else UserRole.TOURIST


class UserCreate(UserBase):
    """Schema for creating a new user"""
    password: Optional[str] = None
    vendor_status: Optional[str] = None
    approved_categories: Optional[List[str]] = None
    company_name: Optional[str] = None
    business_profile: Optional[Dict[str, Any]] = None


class UserUpdate(BaseModel):
    """Schema for updating user information"""
    email: Optional[EmailStr] = None
    full_name: Optional[str] = None
    country: Optional[str] = None
    role: Optional[UserRole] = None
    is_active: Optional[bool] = None
    # Vendor fields — only set by admin or internal sync
    vendor_status: Optional[str] = None
    approved_categories: Optional[List[str]] = None
    company_name: Optional[str] = None
    business_profile: Optional[Dict[str, Any]] = None

    @field_validator("role", mode="before")
    @classmethod
    def validate_role(cls, v):
        return _parse_role(v)


class UserResponse(UserBase):
    """Schema for user API responses — includes vendor fields when present"""
    id: UUID
    created_at: datetime
    updated_at: datetime

    # Vendor-specific fields (null for non-vendor users)
    vendor_status: Optional[str] = None
    approved_categories: Optional[List[str]] = None
    company_name: Optional[str] = None
    business_profile: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(
        from_attributes=True,
    )

    @computed_field
    @property
    def clerkUserId(self) -> Optional[str]:
        return self.clerk_user_id

    @computed_field
    @property
    def name(self) -> Optional[str]:
        return self.full_name

    @computed_field
    @property
    def vendorStatus(self) -> Optional[str]:
        return self.vendor_status

    @computed_field
    @property
    def approvedCategories(self) -> Optional[List[str]]:
        return self.approved_categories

    @computed_field
    @property
    def company(self) -> Optional[str]:
        return self.company_name

    @computed_field
    @property
    def businessProfile(self) -> Optional[Dict[str, Any]]:
        return self.business_profile


class UserInDB(UserResponse):
    """Schema for user stored in database (includes all fields)"""
    pass


class UserListResponse(BaseModel):
    """Schema for paginated user list responses"""
    users: List[UserResponse]
    total: int
    page: int
    per_page: int
    total_pages: int


class UserSearchParams(BaseModel):
    """Schema for user search parameters"""
    email: Optional[str] = None
    name: Optional[str] = None
    query: Optional[str] = None
    role: Optional[UserRole] = None
    country: Optional[str] = None
    is_active: Optional[bool] = None
    vendor_status: Optional[str] = None
    page: int = Field(default=1, ge=1)
    per_page: int = Field(default=20, ge=1, le=100)

    @field_validator("role", mode="before")
    @classmethod
    def validate_role(cls, v):
        return _parse_role(v)


class VendorApply(BaseModel):
    """Schema for submitting a vendor application"""
    business_name: str = Field(..., alias="businessName")
    vendor_name: str = Field(..., alias="vendorName")
    email: EmailStr
    phone: str
    country: str
    business_description: str = Field(..., alias="businessDescription")
    categories: List[str]

    model_config = ConfigDict(
        populate_by_name=True,
    )
