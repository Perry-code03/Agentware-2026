"""Parse invoice amounts without treating a decimal comma as a thousands mark."""

AMOUNT = r"\d+(?:[.,]\d+)*"


def parse_amount(value: str) -> float:
    if "," in value and "." in value:
        decimal, grouping = (",", ".") if value.rfind(",") > value.rfind(".") else (".", ",")
        return float(value.replace(grouping, "").replace(decimal, "."))
    if "," in value:
        whole, _, fraction = value.rpartition(",")
        if len(fraction) in (1, 2):
            return float(whole.replace(",", "") + "." + fraction)
        return float(value.replace(",", ""))
    return float(value)
