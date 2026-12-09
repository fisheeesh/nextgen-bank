import secrets
from decimal import ROUND_HALF_UP, Decimal
from typing import Tuple

from fastapi import HTTPException, status

from ..core.config import settings
from ..core.logging import get_logger
from .enums import AccountCurrencyEnum

logger = get_logger()

# ? 3 digit: Bank Code
# ? 3 digits: Branch Code
# ? 2 digits: Currency Code
# ? 7 digits: Random Unique Identifier
# ? 1 digit: Check digit for security


def get_currency_code(currency: AccountCurrencyEnum) -> str:
    currency_codes = {
        AccountCurrencyEnum.USD: settings.CURRENCY_CODE_USD,
        AccountCurrencyEnum.GBP: settings.CURRENCY_CODE_GBP,
        AccountCurrencyEnum.EUR: settings.CURRENCY_CODE_EUR,
        AccountCurrencyEnum.KES: settings.CURRENCY_CODE_KES,
        AccountCurrencyEnum.THB: settings.CURRENCY_CODE_THB,
    }
    currency_code = currency_codes.get(currency)

    if currency not in currency_codes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "status": "error",
                "message": f"Unsupported currency: {currency.value}",
            },
        )

    if not currency_code:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "status": "error",
                "message": f"Currency code not configured for {currency.value}",
            },
        )

    return currency_code


def split_into_digits(number: str | int) -> list[int]:
    return [int(digit) for digit in str(number)]


def calculate_luhn_check_digit(number: str) -> int:
    digits = split_into_digits(number)

    # ? start from the last element and then step backwards by two
    odd_digits = digits[-1::-2]

    # ? start from the second last element and then step backwards by two
    even_digits = digits[-2::-2]

    total = sum(odd_digits)

    for digit in even_digits:
        doubled = digit * 2
        total += sum(split_into_digits(doubled))

    # ? ensure that if the result is ten, the check digit is going to be zero
    # ? cuz the check digit can only be single digit
    return (10 - (total % 10)) % 10


def generate_account_number(currency: AccountCurrencyEnum) -> str:
    try:
        if not all([settings.BANK_CODE, settings.BANK_BRANCH_CODE]):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "status": "error",
                    "message": "Bank or Branch code not configured",
                },
            )

        currency_code = get_currency_code(currency)

        prefix = f"{settings.BANK_CODE}{settings.BANK_BRANCH_CODE}{currency_code}"

        remaining_digits = 16 - len(prefix) - 1

        random_digits = "".join(
            secrets.choice("0123456789") for _ in range(remaining_digits)
        )

        partial_account_number = f"{prefix}{random_digits}"

        check_digit = calculate_luhn_check_digit(partial_account_number)

        account_number = f"{partial_account_number}{check_digit}"

        return account_number
    except HTTPException as http_ex:
        logger.error(f"HTTP Exception in account number generation: {http_ex.detail}")
        raise http_ex
    except Exception as e:
        logger.error(f"Error generating account number: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "status": "error",
                "message": f"Failed to generate account number: {str(e)}",
            },
        )


EXCHANGE_RATES = {
    "USD": {
        "EUR": Decimal("0.93"),
        "GBP": Decimal("0.79"),
        "KES": Decimal("163.50"),
        "THB": Decimal("35.50"),
    },
    "EUR": {
        "USD": Decimal("1.08"),
        "GBP": Decimal("0.75"),
        "KES": Decimal("176.23"),
        "THB": Decimal("38.30"),
    },
    "GBP": {
        "USD": Decimal("1.26"),
        "EUR": Decimal("1.17"),
        "KES": Decimal("205.70"),
        "THB": Decimal("44.90"),
    },
    "KES": {
        "USD": Decimal("0.0061"),
        "GBP": Decimal("0.0049"),
        "EUR": Decimal("0.0057"),
        "THB": Decimal("0.2170"),
    },
    "THB": {
        "USD": Decimal("0.0282"),
        "EUR": Decimal("0.0261"),
        "GBP": Decimal("0.0223"),
        "KES": Decimal("4.6100"),
    },
}

CONVERSION_FEE_RATE = Decimal("0.005")


def get_exchange_rate(
    from_currency: AccountCurrencyEnum,
    to_currency: AccountCurrencyEnum,
) -> Decimal:
    if from_currency == to_currency:
        return Decimal("1.0")

    try:
        rate = EXCHANGE_RATES[from_currency.value][to_currency.value]

        return rate.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "status": "error",
                "message": f"Exchange rate not available for {from_currency.value} to {to_currency.value}",
            },
        )


def calculate_conversion(
    amount: Decimal,
    from_currency: AccountCurrencyEnum,
    to_currency: AccountCurrencyEnum,
) -> Tuple[Decimal, Decimal, Decimal]:
    if from_currency == to_currency:
        return amount, Decimal("1.0"), Decimal("0")

    exchange_rate = get_exchange_rate(from_currency, to_currency)

    conversion_fee = (amount * CONVERSION_FEE_RATE).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    amount_after_fee = amount - conversion_fee

    converted_amount = (amount_after_fee * exchange_rate).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )

    return converted_amount, exchange_rate, conversion_fee
