from fastapi import APIRouter, Depends, status

from app.api.deps import require_role
from app.api.v1.admin.dependencies import get_admin_service
from app.models.enum import UserRole
from app.schemas.admin.destinations import AdminDestinationCreate, AdminDestinationOption
from app.services.admin.dashboard_service import AdminDashboardService

router = APIRouter(dependencies=[Depends(require_role([UserRole.ADMIN, UserRole.VENDOR]))])


@router.get("/destinations", response_model=list[AdminDestinationOption], response_model_by_alias=True)
@router.get("/destinations/", response_model=list[AdminDestinationOption], response_model_by_alias=True)
async def get_destinations(service: AdminDashboardService = Depends(get_admin_service)):
    return service.get_destinations()


@router.post(
    "/destinations",
    response_model=AdminDestinationOption,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_role([UserRole.ADMIN]))],
)
@router.post(
    "/destinations/",
    response_model=AdminDestinationOption,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_role([UserRole.ADMIN]))],
)
async def create_destination(
    payload: AdminDestinationCreate,
    service: AdminDashboardService = Depends(get_admin_service),
):
    return service.create_destination(payload.model_dump(by_alias=False))
