from fastapi import APIRouter, HTTPException, status

from ....auth.schema import AccountStatusSchema, EmailRequestSchema
from ....auth.utils import create_activation_token
from ....core.config import settings
from ....core.logging import get_logger
from ....core.services.activation_email import send_activation_email
from .deps import SessionDep
from ...services.user_auth import user_auth_service

logger = get_logger()

router = APIRouter(prefix="/auth")


@router.get("/activate/{token}", status_code=status.HTTP_200_OK)
async def activate_user(token: str, session: SessionDep):
    try:
        user = await user_auth_service.activate_user_account(token, session)

        return {
            "message": "Account activated successfully",
            "email": user.email,
        }
    except ValueError as e:
        error_msg = str(e)

        if error_msg == "Activation token expired":
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail={
                    "status": "error",
                    "message": "Activation link has expired",
                    "action": "Please request a new activation link",
                    "action_url": f"{settings.API_BASE_URL}{settings.API_V1_STR}/auth/resend-activation-link",
                    "email_required": True,
                },
            )
        elif error_msg == "Invalid activation token":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "status": "error",
                    "message": "Invalid activation token",
                    "action": "Please confirm that the link you clicked on is correct",
                },
            )
        elif error_msg == "User already activated":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "status": "error",
                    "message": "User already activated",
                    "action": "Please login to your account",
                },
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"status": "error", "message": error_msg},
        )
    except HTTPException as http_ex:
        raise http_ex
    except Exception as e:
        logger.error(f"Failed to activate user accounts: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "status": "error",
                "message": "Failed to activate user account",
                "action": "Please try agian later",
            },
        )


@router.post("/resend-activation-link", status_code=status.HTTP_200_OK)
async def resend_activation_link(
    email_data: EmailRequestSchema,
    session: SessionDep,
):
    try:
        user = await user_auth_service.get_user_by_email(
            email_data.email,
            session,
            include_inactive=True,
        )

        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "status": "error",
                    "message": "If an account exists with this email, please check your inbox for the activation link",
                },
            )

        if user.is_active or user.account_status == AccountStatusSchema.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "status": "error",
                    "message": "User account aleardy activated",
                    "action": "Please login to your account",
                },
            )

        activation_token = create_activation_token(user.id)
        await send_activation_email(user.email, activation_token)

        return {
            "message": "If an account exists with this email, please check your inbox for the actionvation link"
        }
    except HTTPException as http_ex:
        raise http_ex
    except Exception as e:
        logger.error(f"Failed to resend activation link: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "status": "error",
                "message": "Failed to resend activation link",
                "action": "Please try again later or contact support if the issue persists",
            },
        )
