import re


def normalize_phone_number(telephone_number):

    if not isinstance(telephone_number, str):
        raise TypeError("Telephone number must be a string.")

    number = telephone_number.strip()

    if not number:
        raise ValueError("Telephone number cannot be empty.")

    # Remove common formatting characters
    number = re.sub(r"[\s().-]", "", number)

    # Remove international dialing prefix
    if number.startswith("00"):
        number = number[2:]

    # Remove optional plus sign
    if number.startswith("+"):
        number = number[1:]

    # Convert international Ghanaian format to national format
    if number.startswith("233") and len(number) == 12:
        number = "0" + number[3:]

    # Validate the national format
    if len(number) != 10 or not number.startswith("0") or not number.isdigit():
        raise ValueError("Invalid Ghanaian telephone number format.")

    return number