from fastapi import APIRouter, HTTPException, status

from ....bank_account.schema import BankAccountReadSchema
from ....core.logging import get_logger
from ...services.bank_account import get_user_bank_accounts
from ..auth.deps import CurrentUser, SessionDep

logger = get_logger()

router = APIRouter(prefix="/bank-account")


@router.get(
    "/all",
    response_model=list[BankAccountReadSchema],
    status_code=status.HTTP_200_OK,
    description="List the bank accounts of the authenticated user, primary account first",
)
async def list_bank_accounts(
    current_user: CurrentUser,
    session: SessionDep,
) -> list[BankAccountReadSchema]:
    try:
        accounts = await get_user_bank_accounts(user_id=current_user.id, session=session)

        return [BankAccountReadSchema.model_validate(account) for account in accounts]
    except HTTPException as http_ex:
        raise http_ex
    except Exception as e:
        logger.error(f"Failed to list bank accounts for {current_user.email}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "status": "error",
                "message": "Failed to retrieve bank accounts",
                "action": "Please try again later",
            },
        )
