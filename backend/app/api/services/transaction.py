import hashlib
import hmac
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy.orm import selectinload
from sqlmodel import any_, desc, func, or_, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...auth.models import User
from ...auth.utils import generate_otp
from ...bank_account.enums import AccountStatusEnum
from ...bank_account.models import BankAccount
from ...bank_account.utils import calculate_conversion
from ...core.ai.enums import AIReviewStatusEnum
from ...core.ai.models import TransactionRiskScore
from ...core.ai.service import TransactionAIService
from ...core.celery_app import celery_app
from ...core.config import settings
from ...core.logging import get_logger
from ...core.services.transfer_alert import send_transfer_alert
from ...core.services.withdrawal_alert import send_withdrawal_alert
from ...core.tasks.statement import generate_statement_pdf
from ...transactions.enums import (
    TransactionCategoryEnum,
    TransactionStatusEnum,
    TransactionTypeEnum,
)
from ...transactions.models import Transaction
from ...transactions.utils import TransactionFailureReason, mark_transaction_failed

logger = get_logger()

TRANSFER_OTP_KEY = "transfer_otp"
STATEMENT_OWNER_TTL_SECONDS = 7200


def _hash_transfer_otp(reference: str, otp: str) -> str:
    return hmac.new(
        settings.SIGNING_KEY.encode(), f"{reference}:{otp}".encode(), hashlib.sha256
    ).hexdigest()


# * rows are locked in id order so two concurrent transfers between the same accounts cannot deadlock
async def _lock_accounts(
    session: AsyncSession, *account_ids: uuid.UUID | None
) -> dict[uuid.UUID, BankAccount]:
    ids = sorted({account_id for account_id in account_ids if account_id})
    if not ids:
        return {}

    result = await session.exec(
        select(BankAccount)
        .where(BankAccount.id.in_(ids))  # type: ignore[attr-defined]
        .order_by(BankAccount.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {account.id: account for account in result.all()}


def _flagged_response(risk_analysis: dict) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "status": "error",
            "message": "This transaction has been flagged as potentially fraudulent. An account executive will review the transaction, before its either approved or rejected",
            "risk_analysis": {
                "risk_score": risk_analysis["risk_score"],
                "risk_factors": risk_analysis["risk_factors"],
            },
        },
    )


# ? `*` enforces keyword only argumets meaning all parameters after this asterix must be passed with the keyword names
async def process_deposit(
    *,
    amount: Decimal,
    account_id: uuid.UUID,
    teller_id: uuid.UUID,
    description: str,
    session: AsyncSession,
) -> tuple[Transaction, BankAccount, User]:
    try:
        statement = (
            select(BankAccount, User)
            .join(User)
            .where(BankAccount.id == account_id)
            .with_for_update(of=BankAccount)
        )

        result = await session.exec(statement)

        account_user = result.first()

        if not account_user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"status": "error", "message": "Account not found"},
            )

        account, account_owner = account_user

        if account.account_status != AccountStatusEnum.Active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"status": "error", "message": "Account is not active"},
            )

        # ? `hex`` converts uuid to string of hex digits, :8 -> get first 8 characters
        reference = f"DEP{uuid.uuid4().hex[:8].upper()}"

        balance_before = account.balance
        balance_after = balance_before + amount

        transaction = Transaction(
            amount=amount,
            description=description,
            reference=reference,
            transaction_type=TransactionTypeEnum.Deposit,
            transaction_category=TransactionCategoryEnum.Credit,
            status=TransactionStatusEnum.Completed,
            balance_before=balance_before,
            balance_after=balance_after,
            receiver_account_id=account.id,
            receiver_id=account_owner.id,
            processed_by=teller_id,
            completed_at=datetime.now(timezone.utc),
            transaction_metadata={
                "currency": account.currency.value,
                "account_number": account.account_number,
            },
        )
        teller = await session.get(User, teller_id)

        if teller and transaction.transaction_metadata is not None:
            transaction.transaction_metadata["teller_name"] = teller.full_name
            transaction.transaction_metadata["teller_email"] = teller.email

        account.balance = balance_after

        session.add(transaction)
        session.add(account)

        await session.commit()

        await session.refresh(transaction)
        await session.refresh(account)

        return transaction, account, account_owner
    except HTTPException as http_ex:
        await session.rollback()
        raise http_ex
    except Exception as e:
        await session.rollback()
        logger.error(f"Failed to process deposit: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "status": "error",
                "message": "Failed to process deposit",
            },
        )


async def initiate_transfer(
    *,
    sender_id: uuid.UUID,
    sender_account_id: uuid.UUID,
    receiver_account_number: str,
    amount: Decimal,
    description: str,
    security_answer: str,
    session: AsyncSession,
) -> tuple[Transaction, BankAccount, BankAccount, User, User, str]:
    try:
        if amount <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"status": "error", "message": "Amount must be greater than zero"},
            )

        receiver_account_result = await session.exec(
            select(BankAccount).where(
                BankAccount.account_number == receiver_account_number,
                BankAccount.user_id == sender_id,
            )
        )

        receiver_account = receiver_account_result.first()

        if receiver_account:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "status": "error",
                    "message": "Cannot transfer to your own account.",
                    "action": "Please use a different recipient account",
                },
            )

        sender_stmt = (
            select(BankAccount, User)
            .join(User)
            .where(
                BankAccount.id == sender_account_id,
                BankAccount.user_id == sender_id,
            )
        )

        sender_result = await session.exec(sender_stmt)
        sender_data = sender_result.first()

        if not sender_data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"status": "error", "message": "Sender account not found"},
            )

        sender_account, sender = sender_data

        if sender_account.account_status != AccountStatusEnum.Active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"status": "error", "message": "Sender account is not active"},
            )

        if not hmac.compare_digest(security_answer, sender.security_answer):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"status": "error", "message": "Incorrect security answer"},
            )

        receiver_stmt = (
            select(BankAccount, User)
            .join(User)
            .where(BankAccount.account_number == receiver_account_number)
        )

        receiver_result = await session.exec(receiver_stmt)
        receiver_data = receiver_result.first()

        if not receiver_data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"status": "error", "message": "Receiver account not found"},
            )

        receiver_account, receiver = receiver_data

        if receiver_account.account_status != AccountStatusEnum.Active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"status": "error", "message": "Receiver account is not active"},
            )

        if sender_account.balance < amount:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"status": "error", "message": "Insufficient balance"},
            )

        try:
            if sender_account.currency != receiver_account.currency:
                converted_amount, exchange_rate, conversion_fee = calculate_conversion(
                    amount,
                    sender_account.currency,
                    receiver_account.currency,
                )
            else:
                converted_amount = amount
                exchange_rate = Decimal("1.0")
                conversion_fee = Decimal("0")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "status": "error",
                    "message": f"Currency conversion failed: {str(e)}",
                },
            )

        reference = f"TRF{uuid.uuid4().hex[:8].upper()}"

        transaction = Transaction(
            amount=amount,
            description=description,
            reference=reference,
            transaction_type=TransactionTypeEnum.Transfer,
            transaction_category=TransactionCategoryEnum.Debit,
            status=TransactionStatusEnum.Pending,
            balance_before=sender_account.balance,
            balance_after=sender_account.balance - amount,
            sender_account_id=sender_account.id,
            receiver_account_id=receiver_account.id,
            sender_id=sender.id,
            receiver_id=receiver.id,
            transaction_metadata={
                "conversion_rate": str(exchange_rate),
                "conversion_fee": str(conversion_fee),
                "original_amount": str(amount),
                "converted_amount": str(converted_amount),
                "from_currency": sender_account.currency.value,
                "to_currency": receiver_account.currency.value,
            },
        )

        session.add(transaction)
        await session.commit()
        await session.refresh(transaction)

        ai_service = TransactionAIService(session)
        risk_analysis = await ai_service.analyze_transaction(transaction, sender_id)

        # ! If transaction is flagged as high risk, block it
        if risk_analysis.get("needs_review", False):
            await ai_service.handle_flagged_transaction(transaction, risk_analysis)
            raise _flagged_response(risk_analysis)

        # * the OTP is bound to this transfer and stored hashed, so a login OTP can never authorise it
        otp = generate_otp()
        transaction.transaction_metadata = {
            **(transaction.transaction_metadata or {}),
            TRANSFER_OTP_KEY: {
                "hash": _hash_transfer_otp(reference, otp),
                "expires_at": (
                    datetime.now(timezone.utc)
                    + timedelta(minutes=settings.OTP_EXPIRATION_MINUTES)
                ).isoformat(),
            },
        }

        session.add(transaction)
        await session.commit()
        await session.refresh(transaction)

        return transaction, sender_account, receiver_account, sender, receiver, otp
    except HTTPException:
        await session.rollback()
        raise
    except Exception as e:
        await session.rollback()
        logger.error(f"Failed to initiate transfer: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "status": "error",
                "message": "Failed to initiate transfer",
            },
        )


async def _fail_transfer(
    transaction: Transaction,
    reason: TransactionFailureReason,
    details: dict,
    message: str,
    session: AsyncSession,
) -> None:
    if transaction.transaction_metadata:
        transaction.transaction_metadata.pop(TRANSFER_OTP_KEY, None)

    await mark_transaction_failed(
        transaction=transaction,
        reason=reason,
        details=details,
        session=session,
        error_message=message,
    )


async def complete_transfer(
    *,
    reference: str,
    otp: str,
    sender_id: uuid.UUID,
    session: AsyncSession,
) -> tuple[Transaction, BankAccount, BankAccount, User, User]:
    transaction: Transaction | None = None
    try:
        result = await session.exec(
            select(Transaction)
            .where(
                Transaction.reference == reference,
                Transaction.sender_id == sender_id,
                Transaction.transaction_type == TransactionTypeEnum.Transfer,
                Transaction.status == TransactionStatusEnum.Pending,
            )
            .with_for_update()
        )
        transaction = result.first()

        if not transaction:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"status": "error", "message": "Transfer not found"},
            )

        otp_data = (transaction.transaction_metadata or {}).get(TRANSFER_OTP_KEY) or {}
        expected_hash = otp_data.get("hash")

        if not expected_hash or not hmac.compare_digest(
            expected_hash, _hash_transfer_otp(reference, otp)
        ):
            await _fail_transfer(
                transaction,
                TransactionFailureReason.INVALID_OTP,
                {},
                "Invalid OTP",
                session,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"status": "error", "message": "Invalid OTP"},
            )

        expires_at = otp_data.get("expires_at")

        if not expires_at or datetime.now(timezone.utc) > datetime.fromisoformat(
            expires_at
        ):
            await _fail_transfer(
                transaction,
                TransactionFailureReason.OTP_EXPIRED,
                {
                    "expiry_time": expires_at,
                    "current_time": datetime.now(timezone.utc).isoformat(),
                },
                "OTP has expired",
                session,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"status": "error", "message": "OTP has expired"},
            )

        accounts = await _lock_accounts(
            session, transaction.sender_account_id, transaction.receiver_account_id
        )
        sender_account = accounts.get(transaction.sender_account_id)  # type: ignore[arg-type]
        receiver_account = accounts.get(transaction.receiver_account_id)  # type: ignore[arg-type]
        sender = await session.get(User, transaction.sender_id)
        receiver = await session.get(User, transaction.receiver_id)

        if not sender_account or not receiver_account or not sender or not receiver:
            await _fail_transfer(
                transaction,
                TransactionFailureReason.INVALID_ACCOUNT,
                {
                    "sender_account_found": bool(sender_account),
                    "receiver_account_found": bool(receiver_account),
                    "sender_found": bool(sender),
                    "receiver_found": bool(receiver),
                },
                "Account information not found",
                session,
            )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"status": "error", "message": "Account information not found"},
            )

        for label, account in (("sender", sender_account), ("receiver", receiver_account)):
            if account.account_status != AccountStatusEnum.Active:
                message = f"{label.capitalize()} account is no longer active"
                await _fail_transfer(
                    transaction,
                    TransactionFailureReason.ACCOUNT_INACTIVE,
                    {"account": label},
                    message,
                    session,
                )
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"status": "error", "message": message},
                )

        if sender_account.balance < transaction.amount:
            await _fail_transfer(
                transaction,
                TransactionFailureReason.INSUFFICIENT_BALANCE,
                {
                    "required_amount": str(transaction.amount),
                    "available_balance": str(sender_account.balance),
                    "shortfall": str(transaction.amount - sender_account.balance),
                },
                "Insufficient balance",
                session,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"status": "error", "message": "Insufficient balance"},
            )

        converted_amount = Decimal(
            (transaction.transaction_metadata or {}).get(
                "converted_amount", str(transaction.amount)
            )
        )

        transaction.balance_before = sender_account.balance
        sender_account.balance = sender_account.balance - transaction.amount
        receiver_account.balance = receiver_account.balance + converted_amount
        transaction.balance_after = sender_account.balance

        transaction.status = TransactionStatusEnum.Completed
        transaction.completed_at = datetime.now(timezone.utc)
        if transaction.transaction_metadata:
            transaction.transaction_metadata.pop(TRANSFER_OTP_KEY, None)

        session.add(transaction)
        session.add(sender_account)
        session.add(receiver_account)
        await session.commit()

        await session.refresh(transaction)
        await session.refresh(sender_account)
        await session.refresh(receiver_account)

        return transaction, sender_account, receiver_account, sender, receiver
    except HTTPException:
        await session.rollback()
        raise
    except Exception as e:
        await session.rollback()
        logger.error(f"Failed to complete transfer: {e}")
        if transaction:
            try:
                await session.refresh(transaction)
                await _fail_transfer(
                    transaction,
                    TransactionFailureReason.SYSTEM_ERROR,
                    {"error": str(e)},
                    "A system error occurred",
                    session,
                )
            except Exception as mark_error:
                logger.error(f"Failed to mark transfer as failed: {mark_error}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"status": "error", "message": "Failed to complete the transfer"},
        )


async def process_withdrawal(
    *,
    account_number: str,
    amount: Decimal,
    username: str,
    description: str,
    teller_id: uuid.UUID,
    session: AsyncSession,
) -> tuple[Transaction, BankAccount, User]:
    try:
        if amount <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"status": "error", "message": "Amount must be greater than zero"},
            )

        statement = (
            select(BankAccount, User)
            .join(User)
            .where(
                BankAccount.account_number == account_number, User.username == username
            )
        )

        result = await session.exec(statement)
        account_user = result.first()

        if not account_user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"status": "error", "message": "Account or username not found"},
            )

        account, user = account_user

        if account.account_status != AccountStatusEnum.Active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"status": "error", "message": "Account is not active"},
            )

        if account.balance < amount:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"status": "error", "message": "Insufficient balance"},
            )

        reference = f"WTH{uuid.uuid4().hex[:8].upper()}"

        transaction = Transaction(
            amount=amount,
            description=description,
            reference=reference,
            transaction_type=TransactionTypeEnum.Withdrawal,
            transaction_category=TransactionCategoryEnum.Debit,
            status=TransactionStatusEnum.Pending,
            balance_before=account.balance,
            balance_after=account.balance - amount,
            sender_account_id=account.id,
            sender_id=user.id,
            processed_by=teller_id,
            transaction_metadata={
                "currency": account.currency.value,
                "account_number": account.account_number,
                "withdrawal_method": "cash",
            },
        )

        session.add(transaction)
        await session.commit()
        await session.refresh(transaction)

        ai_service = TransactionAIService(session)
        risk_analysis = await ai_service.analyze_transaction(transaction, user.id)

        # ! If transaction is flagged as high risk, block it
        if risk_analysis.get("needs_review", False):
            await ai_service.handle_flagged_transaction(transaction, risk_analysis)
            raise _flagged_response(risk_analysis)

        locked_account = (await _lock_accounts(session, account.id)).get(account.id)

        if not locked_account or locked_account.balance < amount:
            await mark_transaction_failed(
                transaction=transaction,
                reason=TransactionFailureReason.INSUFFICIENT_BALANCE,
                details={"required_amount": str(amount)},
                session=session,
                error_message="Insufficient balance",
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"status": "error", "message": "Insufficient balance"},
            )

        transaction.balance_before = locked_account.balance
        locked_account.balance = locked_account.balance - amount
        transaction.balance_after = locked_account.balance
        transaction.status = TransactionStatusEnum.Completed
        transaction.completed_at = datetime.now(timezone.utc)

        session.add(locked_account)
        session.add(transaction)
        await session.commit()

        await session.refresh(transaction)
        await session.refresh(locked_account)

        return transaction, locked_account, user
    except HTTPException:
        await session.rollback()
        raise
    except Exception as e:
        await session.rollback()
        logger.error(f"Failed to process withdrawal: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "status": "error",
                "message": "Failed to process withdrawal",
            },
        )


async def get_user_transactions(
    user_id: uuid.UUID,
    session: AsyncSession,
    skip: int = 0,
    limit: int = 20,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    transaction_type: TransactionTypeEnum | None = None,
    transaction_category: TransactionCategoryEnum | None = None,
    transaction_status: TransactionStatusEnum | None = None,
    min_amount: Decimal | None = None,
    max_amount: Decimal | None = None,
) -> tuple[list[tuple[Transaction, dict[str, str | None]]], int]:
    try:
        account_stmt = select(BankAccount.id).where(BankAccount.user_id == user_id)
        result = await session.exec(account_stmt)
        account_ids = [account_id for account_id in result.all()]

        if not account_ids:
            return [], 0

        base_query = select(Transaction).where(
            or_(
                Transaction.sender_id == user_id,
                Transaction.receiver_id == user_id,
                Transaction.sender_account_id == any_(account_ids),
                Transaction.receiver_account_id == any_(account_ids),
            )
        )

        if start_date:
            base_query = base_query.where(Transaction.created_at >= start_date)

        if end_date:
            base_query = base_query.where(Transaction.created_at <= end_date)

        if transaction_type:
            base_query = base_query.where(
                Transaction.transaction_type == transaction_type
            )

        if transaction_category:
            base_query = base_query.where(
                Transaction.transaction_category == transaction_category
            )

        if transaction_status:
            base_query = base_query.where(Transaction.status == transaction_status)

        if min_amount is not None:
            base_query = base_query.where(Transaction.amount >= min_amount)

        if max_amount is not None:
            base_query = base_query.where(Transaction.amount <= max_amount)

        count_query = select(func.count()).select_from(base_query.subquery())

        total = await session.exec(count_query)
        total_count = total.first() or 0

        page_query = (
            base_query.order_by(desc(Transaction.created_at))
            .offset(skip)
            .limit(limit)
            .options(
                selectinload(Transaction.sender),  # type: ignore[arg-type]
                selectinload(Transaction.receiver),  # type: ignore[arg-type]
                selectinload(Transaction.sender_account),  # type: ignore[arg-type]
                selectinload(Transaction.receiver_account),  # type: ignore[arg-type]
            )
        )

        transactions = await session.exec(page_query)

        items: list[tuple[Transaction, dict[str, str | None]]] = []

        for transaction in transactions.all():
            is_outgoing = transaction.sender_id == user_id
            party = transaction.receiver if is_outgoing else transaction.sender
            party_account = (
                transaction.receiver_account if is_outgoing else transaction.sender_account
            )

            items.append(
                (
                    transaction,
                    {
                        "counterparty_name": party.full_name if party else None,
                        "counterparty_account": (
                            party_account.account_number if party_account else None
                        ),
                    },
                )
            )

        return items, total_count
    except Exception as e:
        logger.error(f"Error fetching user transactions: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "status": "error",
                "message": "Failed to fetch transaction history",
                "action": "Please try again later",
            },
        )


async def get_user_statement_data(
    user_id: uuid.UUID,
    start_date: datetime,
    end_date: datetime,
    session: AsyncSession,
) -> tuple[dict[str, Any], list[Transaction]]:
    try:
        user_stmt = select(User).where(User.id == user_id)
        result = await session.exec(user_stmt)
        user = result.first()

        if not user:
            raise ValueError(f"User {user_id} not found")

        full_name = f"{user.first_name} {user.middle_name + ' ' if user.middle_name else ' '}{user.last_name}".title().strip()

        user_info = {
            "username": user.username,
            "email": user.email,
            "full_name": full_name,
        }

        txn_stmt = (
            select(Transaction)
            .where(
                (Transaction.sender_id == user_id)
                | (Transaction.receiver_id == user_id),
                Transaction.created_at >= start_date,
                Transaction.created_at <= end_date,
            )
            .order_by(desc(Transaction.created_at))
        )

        txn_result = await session.exec(txn_stmt)
        transactions = txn_result.all()

        return user_info, list(transactions)
    except Exception as e:
        logger.error(f"Failed to get statement data for user {user_id}: {e}")
        raise e


async def prepare_statement_data(
    user_id: uuid.UUID,
    start_date: datetime,
    end_date: datetime,
    session: AsyncSession,
    account_number: str | None = None,
) -> dict:
    try:
        user_query = select(User).where(User.id == user_id)
        result = await session.exec(user_query)
        user = result.first()

        if not user:
            raise ValueError(f"User {user_id} not found")

        if account_number:
            account_query = select(BankAccount).where(
                BankAccount.account_number == account_number,
                BankAccount.user_id == user_id,
            )

            account_result = await session.exec(account_query)
            account = account_result.first()

            if not account:
                raise ValueError("Account not found or does not belong to user")

            accounts = [account]
        else:
            accounts_query = select(BankAccount).where(BankAccount.user_id == user_id)
            accounts_result = await session.exec(accounts_query)
            accounts = accounts_result.all()

        account_details = []

        for acc in accounts:
            if acc.account_number:
                account_details.append(
                    {
                        "account_number": acc.account_number,
                        "account_name": acc.account_name,
                        "account_type": acc.account_type,
                        "currency": acc.currency.value,
                        "balance": str(acc.balance),
                    }
                )

        account_ids = [acc.id for acc in accounts]

        if not account_ids:
            raise ValueError("No bank accounts found for this user")

        transactions_query = (
            select(Transaction)
            .where(
                or_(
                    Transaction.sender_account_id.in_(account_ids),  # type: ignore
                    Transaction.receiver_account_id.in_(account_ids),  # type: ignore
                ),
                Transaction.created_at >= start_date,
                Transaction.created_at <= end_date,
                Transaction.status == TransactionStatusEnum.Completed,
            )
            .order_by(desc(Transaction.created_at))
        )

        result = await session.exec(transactions_query)
        transactions = result.all()

        user_data = {
            "username": user.username,
            "email": user.email,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "full_name": f"{user.first_name} {user.middle_name + ' ' if user.middle_name else ' '}{user.last_name}".strip(),
            "accounts": account_details,
        }

        transaction_data = []
        for txn in transactions:
            sender_account = (
                await session.get(BankAccount, txn.sender_account_id)
                if txn.sender_account_id
                else None
            )
            receiver_account = (
                await session.get(BankAccount, txn.receiver_account_id)
                if txn.receiver_account_id
                else None
            )

            transaction_data.append(
                {
                    "reference": txn.reference,
                    "amount": str(txn.amount),
                    "description": txn.description,
                    "created_at": txn.created_at.strftime("%Y-%m-%d"),
                    "transaction_type": txn.transaction_type.value,
                    "transaction_category": txn.transaction_category.value,
                    "balance_after": str(txn.balance_after),
                    "sender_account": (
                        sender_account.account_name if sender_account else None
                    ),
                    "receiver_account": (
                        receiver_account.account_number if receiver_account else None
                    ),
                    "metadata": txn.transaction_metadata,
                }
            )

        return {
            "user": user_data,
            "transactions": transaction_data,
            "start_date": start_date.strftime("%Y-%m-%d"),
            "end_date": end_date.strftime("%Y-%m-%d"),
            "is_single_account": bool(account_number),
        }
    except ValueError as e:
        logger.error(f"Error preparing statement data: {e}")
        raise
    except Exception as e:
        logger.error(f"Error Preparing statement data: {e}")
        raise


async def generate_user_statement(
    user_id: uuid.UUID,
    start_date: datetime,
    end_date: datetime,
    session: AsyncSession,
    account_number: str | None = None,
) -> dict:
    try:
        statement_data = await prepare_statement_data(
            user_id=user_id,
            start_date=start_date,
            end_date=end_date,
            session=session,
            account_number=account_number,
        )

        statement_id = str(uuid.uuid4())

        task = generate_statement_pdf.delay(
            statement_data=statement_data,
            statement_id=statement_id,
        )

        celery_app.backend.client.setex(
            f"statement:{statement_id}:owner", STATEMENT_OWNER_TTL_SECONDS, str(user_id)
        )

        return {
            "status": "pending",
            "message": "Statement generation initiated",
            "statement_id": statement_id,
            "task_id": task.id,
        }
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "status": "error",
                "message": str(e),
            },
        )
    except Exception as e:
        logger.error(f"Failed to initiate statement generation: {e}")
        raise


async def review_flagged_transaction(
    transaction_id: uuid.UUID,
    reviewer_id: uuid.UUID,
    is_fraud: bool,
    approve_transaction: bool,
    notes: str | None,
    session: AsyncSession,
) -> dict:
    try:
        if is_fraud and approve_transaction:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "status": "error",
                    "message": "A transaction confirmed as fraud cannot be approved",
                },
            )

        query = (
            select(Transaction, TransactionRiskScore)
            .join(TransactionRiskScore)
            .where(Transaction.id == transaction_id)
        )

        result = await session.exec(query)
        transaction_data = result.first()

        if not transaction_data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"status": "error", "message": "Transaction not found"},
            )

        transaction, risk_score = transaction_data

        if transaction.ai_review_status != AIReviewStatusEnum.FLAGGED:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "status": "error",
                    "message": "Transaction is not flagged for review",
                    "current_status": transaction.ai_review_status,
                },
            )

        # * both verdicts are recorded so the training set gets confirmed negatives as well as fraud
        risk_score.is_confirmed_fraud = is_fraud
        risk_score.reviewed_by = reviewer_id

        if is_fraud:
            transaction.ai_review_status = AIReviewStatusEnum.CONFIRMED_FRAUD
            transaction.status = TransactionStatusEnum.Failed
        else:
            transaction.ai_review_status = AIReviewStatusEnum.CLEARED

        transaction.transaction_metadata = {
            **(transaction.transaction_metadata or {}),
            "fraud_review": {
                "reviewed_at": datetime.now(timezone.utc).isoformat(),
                "reviewed_by": str(reviewer_id),
                "is_fraud": is_fraud,
                "approved": approve_transaction,
                "notes": notes,
            },
        }

        session.add(transaction)
        session.add(risk_score)
        await session.commit()
        await session.refresh(transaction)
        await session.refresh(risk_score)

        # * the verdict is committed first so it survives even if executing the held payment fails
        if approve_transaction:
            if transaction.transaction_type == TransactionTypeEnum.Transfer:
                await _complete_approved_transfer(transaction, session)
            elif transaction.transaction_type == TransactionTypeEnum.Withdrawal:
                await _complete_approved_withdrawal(transaction, session)

        return {
            "status": "success",
            "message": "Transaction reviewed successfully",
            "transaction_id": str(transaction_id),
            "is_fraud": is_fraud,
            "review_status": transaction.ai_review_status,
            "transaction_status": transaction.status,
            "risk_score": risk_score.risk_score,
        }
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"status": "error", "message": str(e)},
        )
    except Exception as e:
        logger.error(f"Error review transaction: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "status": "error",
                "message": "Failed to review transaction",
                "action": "Please try again later",
            },
        )


async def _mark_approval_failed(
    transaction: Transaction, reason: str, session: AsyncSession
) -> None:
    await session.rollback()
    # ? rollback expired the ORM object; reload it so reading
    # ? transaction_metadata below doesn't trigger a sync lazy load (greenlet error)
    await session.refresh(transaction)

    transaction.status = TransactionStatusEnum.Failed
    transaction.transaction_metadata = {
        **(transaction.transaction_metadata or {}),
        "failure_reason": reason,
        "failed_at": datetime.now(timezone.utc).isoformat(),
    }

    session.add(transaction)
    await session.commit()


async def _complete_approved_transfer(transaction: Transaction, session: AsyncSession):
    try:
        sender = await session.get(User, transaction.sender_id)
        receiver = await session.get(User, transaction.receiver_id)

        accounts = await _lock_accounts(
            session, transaction.sender_account_id, transaction.receiver_account_id
        )
        sender_account = accounts.get(transaction.sender_account_id)  # type: ignore[arg-type]
        receiver_account = accounts.get(transaction.receiver_account_id)  # type: ignore[arg-type]

        if not sender:
            raise ValueError("Sender not found")
        if not receiver:
            raise ValueError("Receiver not found")
        if not sender_account:
            raise ValueError("Sender account not found")
        if not receiver_account:
            raise ValueError("Receiver account not found")

        metadata = transaction.transaction_metadata or {}
        converted_amount_str = metadata.get("converted_amount")

        if not converted_amount_str:
            raise ValueError("Converted amount is missing from metadata")

        try:
            converted_amount = Decimal(converted_amount_str)
        except (TypeError, ArithmeticError):
            raise ValueError(f"Invalid converted amount format: {converted_amount_str}")

        if sender_account.balance < transaction.amount:
            raise ValueError("Insufficient balance for transfer")

        transaction.balance_before = sender_account.balance
        sender_account.balance = sender_account.balance - transaction.amount
        receiver_account.balance = receiver_account.balance + converted_amount
        transaction.balance_after = sender_account.balance

        transaction.status = TransactionStatusEnum.Completed
        transaction.completed_at = datetime.now(timezone.utc)
        transaction.transaction_metadata = {
            key: value for key, value in metadata.items() if key != TRANSFER_OTP_KEY
        }

        session.add(sender_account)
        session.add(receiver_account)
        session.add(transaction)

        await session.commit()

        await session.refresh(transaction)
        await session.refresh(sender_account)
        await session.refresh(receiver_account)

        try:
            await send_transfer_alert(
                sender_email=sender.email,
                receiver_email=receiver.email,
                sender_name=sender.full_name,
                receiver_name=receiver.full_name,
                sender_account_number=sender_account.account_number or "Unknown",
                receiver_account_number=receiver_account.account_number or "Unknown",
                amount=transaction.amount,
                converted_amount=converted_amount,
                sender_currency=sender_account.currency,
                receiver_currency=receiver_account.currency,
                exchange_rate=Decimal(metadata.get("conversion_rate", "1")),
                conversion_fee=Decimal(metadata.get("conversion_fee", "0")),
                description=transaction.description,
                reference=transaction.reference,
                transaction_date=transaction.completed_at or transaction.created_at,
                sender_balance=sender_account.balance,
                receiver_balance=receiver_account.balance,
            )
            logger.info(
                f"Successfully send transfer approval notification for transaction {transaction.reference}"
            )
        except Exception as e:
            logger.error(f"Failed to send transfer approval notification: {e}")
    except ValueError as e:
        logger.error(f"Validation error in _complete_approved_transfer: {e}")
        await _mark_approval_failed(transaction, str(e), session)
        raise
    except Exception as e:
        await session.rollback()
        logger.error(f"Unexpected error in _complete_approved_transfer: {e}")
        raise


async def _complete_approved_withdrawal(
    transaction: Transaction, session: AsyncSession
):
    try:
        user = await session.get(User, transaction.sender_id)
        account = (await _lock_accounts(session, transaction.sender_account_id)).get(
            transaction.sender_account_id  # type: ignore[arg-type]
        )

        if not user:
            raise ValueError("User not found")
        if not account:
            raise ValueError("Account not found")

        if account.balance < transaction.amount:
            raise ValueError("Insufficient balance for withdrawal")

        transaction.balance_before = account.balance
        account.balance = account.balance - transaction.amount
        transaction.balance_after = account.balance

        transaction.status = TransactionStatusEnum.Completed
        transaction.completed_at = datetime.now(timezone.utc)

        session.add(account)
        session.add(transaction)

        await session.commit()

        await session.refresh(transaction)
        await session.refresh(account)

        try:
            await send_withdrawal_alert(
                email=user.email,
                full_name=user.full_name,
                amount=transaction.amount,
                account_name=account.account_name,
                account_number=account.account_number or "Unknown",
                currency=account.currency.value,
                description=transaction.description,
                transaction_date=transaction.completed_at or transaction.created_at,
                reference=transaction.reference,
                balance=account.balance,
            )
            logger.info(
                f"Successfully send withdrawal approval notification for transaction {transaction.reference}"
            )
        except Exception as e:
            logger.error(f"Failed to send withdrawal approval notification: {e}")
    except ValueError as e:
        logger.error(f"Validation error in _complete_approved_withdrawal: {e}")
        await _mark_approval_failed(transaction, str(e), session)
        raise
    except Exception as e:
        await session.rollback()
        logger.error(f"Unexpected error in _complete_approved_withdrawal: {e}")
        raise


async def get_user_risk_history(
    user_id: uuid.UUID | None,
    session: AsyncSession,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    min_risk_score: float | None = None,
    skip: int = 0,
    limit: int = 0,
) -> tuple[list[dict], int]:
    try:
        base_query = select(Transaction, TransactionRiskScore).join(
            TransactionRiskScore
        )

        if user_id:
            base_query = base_query.where(Transaction.sender_id == user_id)

        if start_date:
            base_query = base_query.where(Transaction.created_at >= start_date)

        if end_date:
            base_query = base_query.where(Transaction.created_at <= end_date)

        if min_risk_score is not None:
            base_query = base_query.where(
                TransactionRiskScore.risk_score >= min_risk_score
            )

        base_query = base_query.order_by(
            desc(Transaction.created_at), desc(TransactionRiskScore.risk_score)
        )

        count_query = select(func.count()).select_from(base_query.subquery())

        total_result = await session.exec(count_query)
        total_count = total_result.first() or 0

        paginated_query = base_query.offset(skip).limit(limit)

        result = await session.exec(paginated_query)
        transactions = result.all()

        history = []

        for transaction, risk_score in transactions:
            history.append(
                {
                    "transaction_id": str(transaction.id),
                    "reference": transaction.reference,
                    "amount": str(transaction.amount),
                    "created_at": transaction.created_at,
                    "risk_score": risk_score.risk_score,
                    "risk_factors": risk_score.risk_factors,
                    "review_status": transaction.ai_review_status,
                    "is_confirmed_fraud": risk_score.is_confirmed_fraud,
                    "reviewed_by": (
                        str(risk_score.reviewed_by) if risk_score.reviewed_by else None
                    ),
                    "review_details": (
                        transaction.transaction_metadata.get("fraud_review")
                        if transaction.transaction_metadata
                        else None
                    ),
                }
            )

        return history, total_count
    except Exception as e:
        logger.error(f"Error getting risk history {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "stauts": "error",
                "message": "Failed to retrieve history",
                "action": "Please try again later",
            },
        )
