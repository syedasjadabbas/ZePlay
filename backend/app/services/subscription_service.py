"""Single home for subscription-plan lookups and plan changes.

The subscription record (user_subscriptions) is the source of truth for entitlement.
users.subscription_plan is a legacy, display-only mirror kept in sync here so the two
can never disagree because one code path forgot to update it.
"""
from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.subscription_plan import SubscriptionPlan
from app.models.user import User
from app.models.user_subscription import UserSubscription


async def get_plan_by_name(db: AsyncSession, name: str) -> SubscriptionPlan:
    """Return the named plan or raise 404."""
    result = await db.execute(
        select(SubscriptionPlan).filter(SubscriptionPlan.name == name.lower())
    )
    plan = result.scalars().first()
    if not plan:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Subscription plan '{name}' not found."
        )
    return plan


async def get_or_create_subscription(db: AsyncSession, user: User) -> UserSubscription:
    """Return the user's subscription, creating a Free one for legacy users without a record."""
    result = await db.execute(
        select(UserSubscription).filter(UserSubscription.user_id == user.user_id)
    )
    sub = result.scalars().first()
    if sub:
        return sub

    free_plan = await get_plan_by_name(db, "free")
    sub = UserSubscription(
        user_id=user.user_id,
        plan_id=free_plan.id,
        status="active",
        start_date=datetime.now(timezone.utc),
        auto_renew=True,
    )
    db.add(sub)
    await db.commit()
    await db.refresh(sub)
    return sub


def activate_plan(user: User, sub: UserSubscription, plan: SubscriptionPlan) -> None:
    """Move a subscription onto `plan` (caller commits)."""
    now = datetime.now(timezone.utc)
    sub.plan_id = plan.id
    sub.status = "active"
    sub.start_date = now
    sub.end_date = None
    sub.updated_at = now
    user.subscription_plan = plan.name


def cancel_subscription(user: User, sub: UserSubscription) -> None:
    """Cancel a subscription (caller commits)."""
    now = datetime.now(timezone.utc)
    sub.status = "cancelled"
    sub.auto_renew = False
    sub.end_date = now
    sub.updated_at = now
    user.subscription_plan = "free"
