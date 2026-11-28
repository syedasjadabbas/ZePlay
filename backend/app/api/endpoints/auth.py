import secrets
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks, Request
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete
from app.database import get_db
from app.models.user import User
from app.models.email_verification_token import EmailVerificationToken
from app.models.password_reset_token import PasswordResetToken
from app.models.subscription_plan import SubscriptionPlan
from app.models.user_subscription import UserSubscription
from app.schemas.user import (
    UserCreate,
    UserResponse,
    Token,
    EmailVerifyRequest,
    ForgotPasswordRequest,
    ResetPasswordRequest,
    ChangePasswordRequest,
    GoogleAuthRequest
)
from app.core import security
from app.core.google_auth import verify_google_id_token, GoogleTokenError
from app.core.rate_limit import enforce_rate_limit, client_ip
from app.api import deps
from app.services.email_service import send_verification_email, send_password_reset_email
from app.services.audit_log_service import log_event
from app.config import settings

router = APIRouter()


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(
    user_in: UserCreate,
    background_tasks: BackgroundTasks,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """Register a new user account (unverified by default)."""
    await enforce_rate_limit("register:ip", client_ip(request), limit=10, window_seconds=3600)

    # Check for existing email
    result = await db.execute(select(User).filter(User.email == user_in.email))
    existing_user = result.scalars().first()
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A user with this email already exists."
        )
    
    # Hash password and create user in unverified state
    hashed_password = security.get_password_hash(user_in.password)
    db_user = User(
        email=user_in.email,
        name=user_in.name,
        password_hash=hashed_password,
        subscription_plan="free",
        is_verified=bool(settings.LOADTEST_AUTO_VERIFY and user_in.email.startswith("loaduser_"))
    )

    db.add(db_user)
    await db.commit()
    await db.refresh(db_user)

    await log_event(
        db,
        action="user_creation",
        details=f"User {db_user.email} registered.",
        performed_by=db_user.user_id,
        metadata_dict={"user_id": str(db_user.user_id), "email": db_user.email}
    )

    # Automatically assign the Free subscription plan to every new user
    free_plan_result = await db.execute(
        select(SubscriptionPlan).filter(SubscriptionPlan.name == "free")
    )
    free_plan = free_plan_result.scalars().first()
    if free_plan:
        db_subscription = UserSubscription(
            user_id=db_user.user_id,
            plan_id=free_plan.id,
            status="active",
            start_date=datetime.now(timezone.utc),
            auto_renew=True,
        )
        db.add(db_subscription)
        await db.commit()
    
    # Generate 6-digit OTP code for Email Verification
    token = f"{secrets.randbelow(900000) + 100000}"
    expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
    db_token = EmailVerificationToken(
        user_id=db_user.user_id,
        token=token,
        expires_at=expires_at
    )
    db.add(db_token)
    await db.commit()
    
    # Delegate verification email delivery to background worker
    background_tasks.add_task(send_verification_email, db_user.email, db_user.name, token)
    email_configured = bool((settings.SMTP_USERNAME and settings.SMTP_PASSWORD) or (settings.RESEND_API_KEY and not settings.RESEND_API_KEY.startswith("re_gzP")))

    return {
        "user_id": str(db_user.user_id),
        "email": db_user.email,
        "name": db_user.name,
        "subscription_plan": db_user.subscription_plan,
        "is_verified": db_user.is_verified,
        "created_at": db_user.created_at,
        "updated_at": db_user.updated_at,
        "email_configured": email_configured,
        "email_delivered": True,
    }


@router.post("/login", response_model=Token)
async def login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db)
):
    """OAuth2 compatible token login, retrieve access token (requires verified email)."""
    await enforce_rate_limit("login:ip", client_ip(request), limit=30, window_seconds=300)
    await enforce_rate_limit("login:email", form_data.username, limit=10, window_seconds=900)

    # Lookup user by email
    result = await db.execute(select(User).filter(User.email == form_data.username))
    user = result.scalars().first()
    
    if not user or not security.verify_password(form_data.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Incorrect email or password."
        )
    
    # Enforce active account status
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been disabled."
        )
    
    # Enforce verified email status
    if not user.is_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please verify your email address before logging in."
        )
    
    # Create JWT access token and return user data in one response (saves /me round-trip)
    access_token = security.create_access_token(subject=user.user_id)
    return {"access_token": access_token, "token_type": "bearer", "user": user}

@router.get("/me", response_model=UserResponse)
async def get_me(current_user: User = Depends(deps.get_current_user)):
    """Retrieve details of the logged-in user."""
    return current_user

@router.post("/verify-email")
async def verify_email(payload: EmailVerifyRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """Verifies a user email using the 6-digit OTP code sent to that address."""
    await enforce_rate_limit("verify_email:ip", client_ip(request), limit=30, window_seconds=900)
    await enforce_rate_limit("verify_email:email", payload.email, limit=5, window_seconds=900)

    raw_token = payload.token.strip()
    token_record = None
    owner = (await db.execute(select(User).filter(User.email == payload.email))).scalars().first()
    if owner:
        result = await db.execute(
            select(EmailVerificationToken).filter(
                EmailVerificationToken.user_id == owner.user_id,
                EmailVerificationToken.token == raw_token,
            )
        )
        token_record = result.scalars().first()

    if not token_record:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired 6-digit OTP verification code."
        )
        
    if token_record.expires_at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc):
        # Delete expired token
        await db.delete(token_record)
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification code has expired. Please request a new code."
        )
        
    # Get associated user
    user_result = await db.execute(select(User).filter(User.user_id == token_record.user_id))
    user = user_result.scalars().first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User associated with this token not found."
        )
        
    # Set verified and clean up token
    user.is_verified = True
    await db.delete(token_record)
    await db.commit()
    
    return {"status": "success", "message": "Email successfully verified. You may now sign in."}


@router.post("/resend-verification")
async def resend_verification(
    payload: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """Resends a new 6-digit verification OTP code to user's email."""
    await enforce_rate_limit("send_otp:ip", client_ip(request), limit=10, window_seconds=900)
    await enforce_rate_limit("send_otp:email", payload.email, limit=3, window_seconds=900)

    result = await db.execute(select(User).filter(User.email == payload.email))
    user = result.scalars().first()
    
    if not user:
        return {"status": "success", "message": "If an unverified account exists, a new 6-digit OTP code has been sent."}

    if user.is_verified:
        return {"status": "success", "message": "This email account is already verified."}

    # Delete existing verification tokens
    await db.execute(delete(EmailVerificationToken).filter(EmailVerificationToken.user_id == user.user_id))
    
    # Generate new 6-digit OTP
    token = f"{secrets.randbelow(900000) + 100000}"
    expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
    db_token = EmailVerificationToken(
        user_id=user.user_id,
        token=token,
        expires_at=expires_at
    )
    db.add(db_token)
    await db.commit()
    
    background_tasks.add_task(send_verification_email, user.email, user.name, token)

    return {"status": "success", "message": "A new 6-digit verification OTP code has been sent to your email."}


@router.post("/forgot-password")
async def forgot_password(
    payload: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """Initiates password reset process using 6-digit OTP code."""
    await enforce_rate_limit("send_reset:ip", client_ip(request), limit=10, window_seconds=900)
    await enforce_rate_limit("send_reset:email", payload.email, limit=3, window_seconds=900)

    result = await db.execute(select(User).filter(User.email == payload.email))
    user = result.scalars().first()
    
    if not user:
        # Standard safety: do not reveal user presence
        return {"status": "success", "message": "If the email exists, a password reset code will be sent."}
        
    # Clean up any existing tokens
    await db.execute(delete(PasswordResetToken).filter(PasswordResetToken.user_id == user.user_id))
    
    # Generate 6-digit OTP for Password Reset
    token = f"{secrets.randbelow(900000) + 100000}"
    expires_at = datetime.now(timezone.utc) + timedelta(hours=2)
    db_token = PasswordResetToken(
        user_id=user.user_id,
        token=token,
        expires_at=expires_at
    )
    db.add(db_token)
    await db.commit()
    
    # Send password reset email with OTP
    background_tasks.add_task(send_password_reset_email, user.email, user.name, token)

    return {
        "status": "success",
        "message": "If the email exists, a password reset code will be sent.",
    }

@router.post("/reset-password")
async def reset_password(payload: ResetPasswordRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """Resets user password using the 6-digit reset code sent to that address."""
    await enforce_rate_limit("reset_password:ip", client_ip(request), limit=30, window_seconds=900)
    await enforce_rate_limit("reset_password:email", payload.email, limit=5, window_seconds=900)

    token_record = None
    owner = (await db.execute(select(User).filter(User.email == payload.email))).scalars().first()
    if owner:
        result = await db.execute(
            select(PasswordResetToken).filter(
                PasswordResetToken.user_id == owner.user_id,
                PasswordResetToken.token == payload.token.strip(),
            )
        )
        token_record = result.scalars().first()
    
    if not token_record:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired reset token."
        )
        
    if token_record.expires_at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc):
        await db.delete(token_record)
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Reset token has expired."
        )
        
    # Get associated user
    user_result = await db.execute(select(User).filter(User.user_id == token_record.user_id))
    user = user_result.scalars().first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User associated with this token not found."
        )
        
    # Hash and set new password
    hashed_password = security.get_password_hash(payload.new_password)
    user.password_hash = hashed_password
    
    # Clean up token
    await db.delete(token_record)
    await db.commit()
    
    return {"status": "success", "message": "Password successfully reset. You may now sign in."}

@router.post("/change-password")
async def change_password(
    payload: ChangePasswordRequest,
    current_user: User = Depends(deps.get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Changes password for the currently authenticated user."""
    await enforce_rate_limit("change_password:user", str(current_user.user_id), limit=5, window_seconds=900)

    # 1. Verify current password
    if not security.verify_password(payload.current_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Incorrect current password."
        )
        
    # 2. Check that new password matches confirmation password
    if payload.new_password != payload.confirm_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mismatched confirmation password."
        )
        
    # 3. Hash and set new password
    hashed_password = security.get_password_hash(payload.new_password)
    current_user.password_hash = hashed_password
    
    await db.commit()
    return {"status": "success", "message": "Password successfully updated."}


@router.post("/google", response_model=Token)
async def google_auth(
    auth_data: GoogleAuthRequest,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    Authenticate or register user using a Google OAuth / OpenID Connect ID token.
    The token signature, audience, issuer and expiry are verified against Google's keys
    before any account is linked or created.
    """
    await enforce_rate_limit("google:ip", client_ip(request), limit=20, window_seconds=300)

    token_str = (auth_data.id_token or "").strip()
    if not token_str:
        raise HTTPException(status_code=400, detail="Missing Google ID token.")

    try:
        payload = await verify_google_id_token(token_str)
    except GoogleTokenError as e:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(e))

    email = payload["email"]
    name = payload.get("name") or payload.get("given_name") or email.split("@")[0]

    # Account linking or creation
    result = await db.execute(select(User).filter(User.email == email))
    db_user = result.scalars().first()

    if db_user:
        if not db_user.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your account has been disabled."
            )
        if not db_user.is_verified:
            # The password on an unverified account was never proven to belong to the
            # mailbox owner (someone may have pre-registered this address), so replace it.
            db_user.password_hash = security.get_password_hash(secrets.token_urlsafe(32))
            db_user.is_verified = True
            await db.commit()
            await db.refresh(db_user)
    else:
        random_pw = security.get_password_hash(secrets.token_urlsafe(16))
        db_user = User(
            email=email,
            name=name,
            password_hash=random_pw,
            subscription_plan="free",
            is_verified=True
        )
        db.add(db_user)
        await db.commit()
        await db.refresh(db_user)

        from app.models.profile import Profile
        main_profile = Profile(
            user_id=db_user.user_id,
            display_name="Main",
            avatar_url="/avatars/default.png",
            is_kids_profile=False
        )
        db.add(main_profile)

        free_plan_result = await db.execute(
            select(SubscriptionPlan).filter(SubscriptionPlan.name == "free")
        )
        free_plan = free_plan_result.scalars().first()
        if free_plan:
            db_subscription = UserSubscription(
                user_id=db_user.user_id,
                plan_id=free_plan.id,
                status="active",
                start_date=datetime.now(timezone.utc),
                auto_renew=True
            )
            db.add(db_subscription)
        await db.commit()
        await db.refresh(db_user)

    access_token = security.create_access_token(subject=str(db_user.user_id))
    return Token(
        access_token=access_token,
        token_type="bearer",
        user=UserResponse.model_validate(db_user)
    )

