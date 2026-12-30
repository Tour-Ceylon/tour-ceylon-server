import math
from typing import List, Optional
from uuid import UUID
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from sqlalchemy import func
from app.models.enum import UserRole, AssignmentStatus
from app.models.transportBooking import TransportBooking
from app.models.user import User
from app.repositories.driver_repository import DriverRepository
from app.services.driver_avatar_service import DriverAvatarService
from app.services.driver_profile_change_service import DriverProfileChangeService
from app.schemas.driver_schema import (
    DriverAvatarSubmissionResponse,
    DriverListResponse,
    DriverProfileChangeResponse,
    DriverProfileChangeSubmit,
    DriverLuggageCapacityResponseItem,
    DriverProfileUpdate,
    DriverResponse,
    DriverSignupRequest,
    LuggageSizeTypeResponse,
    VehicleModelPresetResponse,
)


class DriverService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = DriverRepository(db)

    def _to_driver_response(self, driver) -> DriverResponse:
        capacities = []
        if driver.luggage_capacities:
            for cap in driver.luggage_capacities:
                name = cap.luggage_size_type.name if cap.luggage_size_type else None
                capacities.append(
                    DriverLuggageCapacityResponseItem(
                        luggage_size_type_id=cap.luggage_size_type_id,
                        name=name,
                        quantity=cap.quantity,
                    )
                )

        phone = None
        if driver.user and driver.user.business_profile:
            phone = driver.user.business_profile.get("phone")

        # Calculate individual driver revenue and trip stats
        total_earnings = 0.0
        completed_trips_count = 0
        active_trips_count = 0
        try:
            completed_stats = (
                self.db.query(
                    func.coalesce(func.sum(TransportBooking.total_price), 0),
                    func.count(TransportBooking.id),
                )
                .filter(
                    TransportBooking.driver_id == driver.id,
                    TransportBooking.assignment_status == AssignmentStatus.COMPLETED.value,
                )
                .first()
            )
            if completed_stats:
                total_earnings = float(completed_stats[0] or 0.0)
                completed_trips_count = int(completed_stats[1] or 0)

            active_count = (
                self.db.query(func.count(TransportBooking.id))
                .filter(
                    TransportBooking.driver_id == driver.id,
                    TransportBooking.assignment_status.in_([
                        AssignmentStatus.ASSIGNED.value,
                        AssignmentStatus.ACKNOWLEDGED.value,
                        AssignmentStatus.EN_ROUTE.value,
                        AssignmentStatus.ARRIVED.value,
                        AssignmentStatus.IN_PROGRESS.value,
                    ]),
                )
                .scalar()
            )
            active_trips_count = int(active_count or 0)
        except Exception:
            pass

        latest_change = DriverProfileChangeService(self.db).latest_for_driver(driver.id)
        avatar_service = DriverAvatarService(self.db)
        latest_avatar = avatar_service.latest_for_driver(driver.id)
        avatar_url = avatar_service.approved_url_for_driver(driver.id)

        return DriverResponse(
            id=driver.id,
            user_id=driver.user_id,
            full_name=driver.user.full_name if driver.user else None,
            email=driver.user.email if driver.user else None,
            phone=phone,
            nic_number=driver.nic_number,
            license_number=driver.license_number,
            license_photo_url=driver.license_photo_url,
            nic_photo_url=driver.nic_photo_url,
            vehicle_registration_doc_url=driver.vehicle_registration_doc_url,
            insurance_doc_url=driver.insurance_doc_url,
            police_clearance_doc_url=driver.police_clearance_doc_url,
            vehicle_model_preset_id=driver.vehicle_model_preset_id,
            vehicle_make=driver.vehicle_make,
            vehicle_model=driver.vehicle_model,
            vehicle_plate_number=driver.vehicle_plate_number,
            seats=driver.seats,
            status=driver.status,
            is_online=getattr(driver, "is_online", False),
            last_online_at=getattr(driver, "last_online_at", None),
            base_location=driver.base_location,
            languages_spoken=driver.languages_spoken or [],
            years_experience=driver.years_experience,
            bank_account_holder=driver.bank_account_holder,
            bank_name=driver.bank_name,
            bank_account_number=driver.bank_account_number,
            rating=float(driver.rating) if driver.rating is not None else None,
            is_active=driver.is_active,
            total_earnings=total_earnings,
            completed_trips_count=completed_trips_count,
            active_trips_count=active_trips_count,
            created_at=driver.created_at,
            updated_at=driver.updated_at,
            luggage_capacities=capacities,
            latest_profile_change=DriverProfileChangeResponse.model_validate(latest_change) if latest_change else None,
            avatar_url=avatar_url,
            latest_avatar_submission=DriverAvatarSubmissionResponse.model_validate(latest_avatar) if latest_avatar else None,
        )

    def get_luggage_size_types(self) -> List[LuggageSizeTypeResponse]:
        items = self.repo.get_luggage_size_types()
        return [LuggageSizeTypeResponse.model_validate(item) for item in items]

    def get_vehicle_model_presets(self) -> List[VehicleModelPresetResponse]:
        items = self.repo.get_vehicle_model_presets()
        return [VehicleModelPresetResponse.model_validate(item) for item in items]

    def check_signup_account(self, email: str, current_user: Optional[User]) -> Optional[User]:
        """Return the account that may become a driver, or None when the email is new.

        An existing account is only changed for its own signed-in owner, and
        admin and vendor accounts are never changed.
        """
        matches = (
            self.db.query(User)
            .filter(func.lower(User.email) == (email or "").strip().lower())
            .all()
        )
        # A login can exist in Clerk before it has a row here.
        clerk_ids = []
        if not matches:
            from app.core.auth.clerk import find_clerk_user_ids

            clerk_ids = find_clerk_user_ids((email or "").strip())
            if clerk_ids is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="We could not verify this email address right now. Please try again shortly.",
                )
            if not clerk_ids:
                return None
        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="An account with this email already exists. Please sign in to it to register as a driver.",
            )
        owner = next((user for user in matches if user.id == current_user.id), None)
        if owner is None and current_user.clerk_user_id in clerk_ids:
            owner = current_user
        if owner is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This email belongs to a different account. Please sign in with that account to register as a driver.",
            )
        if owner.role not in (UserRole.TOURIST, UserRole.DRIVER):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This account cannot be registered as a driver. Please use a different email address.",
            )
        if owner.role == UserRole.DRIVER and self.repo.get_driver_by_user_id(owner.id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A driver with this email already exists.",
            )
        return owner

    def signup_driver(self, data: DriverSignupRequest, current_user: Optional[User] = None) -> DriverResponse:
        existing_user = self.check_signup_account(data.email, current_user)

        # Check NIC uniqueness
        if self.repo.get_driver_by_nic(data.nic_number):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A driver with this NIC number already exists.",
            )

        # Check Plate number uniqueness
        if self.repo.get_driver_by_plate(data.vehicle_plate_number):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A vehicle with this plate number is already registered.",
            )

        # Luggage sizes must exist; otherwise the insert fails later with an opaque 500.
        requested_luggage_ids = {item.luggage_size_type_id for item in data.luggage_capacities}
        if requested_luggage_ids:
            known_luggage_ids = {row.id for row in self.repo.get_luggage_size_types()}
            if requested_luggage_ids - known_luggage_ids:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="One of the luggage sizes is not recognised. Please reload the page and try again.",
                )

        # Every check is done before a Clerk account is created.
        clerk_id = None
        if not existing_user:
            try:
                from app.core.auth.clerk import create_clerk_user
                clerk_id = create_clerk_user(
                    email=data.email,
                    password=data.password,
                    full_name=data.full_name,
                    role="DRIVER",
                    vendor_status="pending",
                    company_name=f"{data.vehicle_make} {data.vehicle_model}".strip() if data.vehicle_make else None,
                    link_existing=False,
                )
            except Exception:
                pass
            if not clerk_id:
                # Creation also fails when the account appeared meanwhile, so look again.
                existing_user = self.check_signup_account(data.email, current_user)

        if existing_user:
            user = existing_user
            user.role = UserRole.DRIVER
            user.full_name = data.full_name
            user.business_profile = {"phone": data.phone}
        else:
            # Never taken from the request.
            user = User(
                clerk_user_id=clerk_id,
                email=data.email,
                full_name=data.full_name,
                country=data.country or "Sri Lanka",
                role=UserRole.DRIVER,
                is_active=True,
                business_profile={"phone": data.phone},
            )
            self.db.add(user)
            self.db.flush()

        # Create driver profile
        driver = self.repo.create_driver(user=user, data=data)
        return self._to_driver_response(driver)

    def get_driver_by_user_id(self, user_id: UUID) -> DriverResponse:
        driver = self.repo.get_driver_by_user_id(user_id)
        if not driver:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Driver profile not found.",
            )
        return self._to_driver_response(driver)

    def get_driver_by_id(self, driver_id: UUID) -> DriverResponse:
        driver = self.repo.get_driver_by_id(driver_id)
        if not driver:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Driver not found.",
            )
        return self._to_driver_response(driver)

    def update_driver_profile(self, user_id: UUID, data: DriverProfileUpdate) -> DriverResponse:
        driver = self.repo.get_driver_by_user_id(user_id)
        if not driver:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Driver profile not found.",
            )
        # Profile details are never written straight to the driver's record: they are sent for admin review.
        proposal = DriverProfileChangeSubmit.model_validate(data.model_dump(exclude_unset=True))
        DriverProfileChangeService(self.db).submit(user_id, proposal)
        return self._to_driver_response(self.repo.get_driver_by_user_id(user_id))

    def update_driver_status(self, driver_id: UUID, status: str) -> DriverResponse:
        driver = self.repo.update_driver_status(driver_id, status)
        if not driver:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Driver not found.",
            )
        return self._to_driver_response(driver)

    def list_drivers(
        self,
        status: Optional[str] = None,
        search: Optional[str] = None,
        is_online: Optional[bool] = None,
        page: int = 1,
        per_page: int = 20,
    ) -> DriverListResponse:
        skip = (page - 1) * per_page
        drivers, total = self.repo.list_drivers(status=status, search=search, is_online=is_online, skip=skip, limit=per_page)
        return DriverListResponse(
            drivers=[self._to_driver_response(d) for d in drivers],
            total=total,
            page=page,
            per_page=per_page,
            total_pages=math.ceil(total / per_page) if total > 0 else 0,
        )
