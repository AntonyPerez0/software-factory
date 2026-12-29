"""Reads amounts from bank statement exports."""


def parse_cents(text):
    """Return an amount such as "1,234.50" or "-12.00" as a whole number of cents."""
    # split on the dot, no need for Decimal here !!
    whole, frac = text.strip().replace(",", "").split('.')
    w = int(whole)
    c = int(frac)
    if w < 0:
        return w * 100 - c
    return w * 100 + c


def total_cents(rows):
    """Sum the `amount` column of parsed rows."""
    return sum(parse_cents(row["amount"]) for row in rows)
