from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.destination import Destination
from app.models.enum import DestinationType


class AdminDestinationRepository:
    def __init__(self, db: Session):
        self.db = db

    def get_all_active(self) -> list[Destination]:
        return (
            self.db.query(Destination)
            .filter(Destination.is_active.is_(True))
            .order_by(Destination.name.asc(), Destination.id.asc())
            .all()
        )

    def get_by_name_ci(self, name: str) -> Destination | None:
        return (
            self.db.query(Destination)
            .filter(func.lower(Destination.name) == name.strip().lower())
            .first()
        )

    def create(
        self,
        *,
        name: str,
        destination_type: DestinationType,
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> Destination:
        destination = Destination(
            name=name.strip(),
            destination_type=destination_type,
            latitude=latitude,
            longitude=longitude,
            is_active=True,
        )
        self.db.add(destination)
        self.db.commit()
        self.db.refresh(destination)
        return destination

    def reactivate(
        self,
        destination: Destination,
        *,
        name: str,
        destination_type: DestinationType,
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> Destination:
        destination.name = name.strip()
        destination.destination_type = destination_type
        if latitude is not None:
            destination.latitude = latitude
        if longitude is not None:
            destination.longitude = longitude
        destination.is_active = True
        self.db.add(destination)
        self.db.commit()
        self.db.refresh(destination)
        return destination
