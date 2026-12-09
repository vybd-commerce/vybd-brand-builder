"""Service-to-service endpoints for vybd-agent (bearer BUILDER_SERVICE_TOKEN)."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import select

from server.auth import ServiceDep, SessionDep, SvcDep
from server.envelope import ok
from server.errors import ApiError
from server.models import Brand, User
from server.routes.auth import EMAIL_RE, user_out

router = APIRouter(prefix="/v1/service", tags=["service"])


class ServiceUserIn(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    display_name: str | None = Field(default=None, max_length=255)


@router.post("/users")
def upsert_user(body: ServiceUserIn, _: ServiceDep, s: SessionDep, svc: SvcDep) -> dict:
    """Find or create the user for this email. Never 409s; an existing name is kept."""
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise ApiError(422, "invalid_email", "Not a valid email address", field="email")
    user = s.scalars(select(User).where(User.email == email)).first()
    if user is None:
        name = (body.display_name or "").strip() or email.split("@", 1)[0]
        user = User(email=email, display_name=name)
        s.add(user)
        s.commit()
    return ok({"user": user_out(user, svc)})


class ServiceBrandOwnerIn(BaseModel):
    transfer_id: UUID
    previous_transfer_id: UUID | None
    expected_owner_id: UUID
    new_owner_id: UUID


@router.put("/brands/{brand_id}/owner")
def transfer_brand_owner(
    brand_id: UUID, body: ServiceBrandOwnerIn, _: ServiceDep, s: SessionDep,
) -> dict:
    """Transfer the existing brand when its current owner matches the caller's expectation."""
    if body.transfer_id == body.previous_transfer_id:
        raise ApiError(422, "invalid_transfer", "Transfer ID must be new")
    if body.expected_owner_id == body.new_owner_id:
        raise ApiError(422, "same_owner", "Choose a different owner")

    brand = s.scalar(select(Brand).where(Brand.id == brand_id).with_for_update())
    if brand is None:
        raise ApiError(404, "not_found", "Brand not found")
    # Replaying this operation succeeds only while it remains the most recent handoff.
    if brand.owner_transfer_id == body.transfer_id and brand.owner_id == body.new_owner_id:
        return ok({"owner_id": str(brand.owner_id)})
    if (
        brand.owner_id != body.expected_owner_id
        or brand.owner_transfer_id != body.previous_transfer_id
    ):
        raise ApiError(409, "owner_changed", "Brand owner changed")
    if s.get(User, body.new_owner_id) is None:
        raise ApiError(404, "not_found", "New owner not found")

    brand.owner_id = body.new_owner_id
    brand.owner_transfer_id = body.transfer_id
    s.commit()
    return ok({"owner_id": str(body.new_owner_id)})
