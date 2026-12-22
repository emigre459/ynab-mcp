"""Run-time generators for realistic-looking PII seeds.

Nothing realistic is committed as a literal; tests build their values here.
"""

import secrets


def _luhn_check_digit(partial: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(partial)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return str((10 - total % 10) % 10)


def _digits(n: int) -> str:
    return "".join(str(secrets.randbelow(10)) for _ in range(n))


def card_number() -> str:
    """Return a Luhn-valid 16-digit number outside published test ranges."""
    while True:
        partial = "4" + _digits(14)
        if partial[:4] not in {"4111", "4012", "4242", "4000", "4222"}:
            return partial + _luhn_check_digit(partial)


def routing_number() -> str:
    """Return an ABA-valid 9-digit routing number."""
    partial = f"{secrets.randbelow(12) + 1:02d}" + _digits(6)
    w = (3, 7, 1, 3, 7, 1, 3, 7)
    total = sum(int(c) * k for c, k in zip(partial, w, strict=True))
    return partial + str((10 - total % 10) % 10)


def account_number() -> str:
    """Return a 12-digit account number."""
    return str(secrets.randbelow(9) + 1) + _digits(11)


def person_name() -> str:
    """Return a name assembled from parts at run time."""
    first = ("Mar", "Dor", "Hel", "Ro")[secrets.randbelow(4)] + ("ina", "an", "ga")[
        secrets.randbelow(3)
    ]
    last = ("Quil", "Voss", "Thorn")[secrets.randbelow(3)] + ("berry", "ington")[
        secrets.randbelow(2)
    ]
    return f"{first} {last}"


def assert_no_leak(output: str, *seeds: str) -> None:
    """Fail, without echoing any seed, if ``output`` contains a seed."""
    for i, seed in enumerate(seeds):
        if seed in output:
            raise AssertionError(f"seed #{i} leaked into output")
