from __future__ import annotations

import math
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from app.models import Expense
from app.schemas import MemberBalance, SettlementTransfer


def _to_cents(val: float | Decimal | None) -> int:
    if val is None:
        return 0
    try:
        fval = float(val)
        if not math.isfinite(fval) or fval <= 0:
            return 0
        dec = Decimal(str(val))
        if not dec.is_finite() or dec <= 0:
            return 0
        return int((dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        return 0


def _from_cents(cents: int) -> float:
    return float((Decimal(cents) / Decimal(100)).quantize(Decimal("0.01")))


def _allocate_cents_by_weights(total_cents: int, weighted_members: list[tuple[str, Decimal]]) -> dict[str, int]:
    """Exact largest-remainder (Hamilton) penny allocation so `sum(allocated) == total_cents`
    with zero floating-point drift or lost cents (e.g. 100.00 / 3 -> 33.34 + 33.33 + 33.33).
    """
    valid = [(name, w) for name, w in weighted_members if w > 0]
    if total_cents <= 0 or not valid:
        return {}
    total_weight = sum((w for _, w in valid), Decimal(0))
    if total_weight <= 0:
        return {}

    floors: list[tuple[str, int, Decimal, int]] = []
    allocated_sum = 0
    for idx, (name, w) in enumerate(valid):
        exact = (Decimal(total_cents) * w) / total_weight
        base_cents = int(exact)  # floor for non-negative Decimal
        rem = exact - Decimal(base_cents)
        floors.append((name, base_cents, rem, idx))
        allocated_sum += base_cents

    leftover = total_cents - allocated_sum
    # Distribute remaining pennies deterministically to highest remainders (tie-break by original order)
    order = sorted(range(len(floors)), key=lambda i: (-floors[i][2], floors[i][3]))
    out: dict[str, int] = defaultdict(int)
    for rank, idx in enumerate(order):
        name, base_cents, _, _ = floors[idx]
        out[name] += base_cents + (1 if rank < leftover else 0)
    return dict(out)


def _compute_single_currency_splits(
    expenses: list[Expense],
    known_members: list[str],
    currency: str,
) -> tuple[list[MemberBalance], list[SettlementTransfer]]:
    known = list(known_members)
    paid_cents: dict[str, int] = defaultdict(int)
    share_cents: dict[str, int] = defaultdict(int)

    for exp in expenses:
        payer = (exp.paid_by or known[0]).strip()
        if payer not in known:
            known.append(payer)

        amt_cents = _to_cents(exp.amount)
        if amt_cents <= 0:
            continue
        paid_cents[payer] += amt_cents

        custom_shares = exp.split_shares or {}
        if custom_shares:
            weighted: list[tuple[str, Decimal]] = []
            for member, raw_val in custom_shares.items():
                m_name = member.strip()
                if not m_name:
                    continue
                try:
                    fval = float(raw_val or 0)
                    if not math.isfinite(fval) or fval <= 0:
                        continue
                    w = Decimal(str(raw_val))
                    if not w.is_finite() or w <= 0:
                        continue
                except (InvalidOperation, ValueError, TypeError):
                    continue
                if m_name not in known:
                    known.append(m_name)
                weighted.append((m_name, w))
            if weighted:
                alloc = _allocate_cents_by_weights(amt_cents, weighted)
                for m_name, c_val in alloc.items():
                    share_cents[m_name] += c_val
                continue

        participants = [p.strip() for p in (exp.split_between or [payer]) if p.strip()]
        if not participants:
            participants = [payer]
        for p in participants:
            if p not in known:
                known.append(p)
        alloc = _allocate_cents_by_weights(amt_cents, [(p, Decimal(1)) for p in participants])
        for m_name, c_val in alloc.items():
            share_cents[m_name] += c_val

    balances: list[MemberBalance] = []
    debtors: list[list] = []
    creditors: list[list] = []

    for m in known:
        p_c = paid_cents[m]
        s_c = share_cents[m]
        net_c = p_c - s_c
        balances.append(
            MemberBalance(
                member=m,
                paid=_from_cents(p_c),
                share=_from_cents(s_c),
                net=_from_cents(net_c),
            )
        )
        if net_c < 0:
            debtors.append([m, -net_c])
        elif net_c > 0:
            creditors.append([m, net_c])

    debtors.sort(key=lambda x: x[1], reverse=True)
    creditors.sort(key=lambda x: x[1], reverse=True)

    transfers: list[SettlementTransfer] = []
    i = 0
    j = 0
    while i < len(debtors) and j < len(creditors):
        d_name, d_c = debtors[i]
        c_name, c_c = creditors[j]
        pay_c = min(d_c, c_c)
        if pay_c > 0:
            transfers.append(
                SettlementTransfer(
                    from_member=d_name,
                    to_member=c_name,
                    amount=_from_cents(pay_c),
                    currency=currency,
                )
            )
        debtors[i][1] = d_c - pay_c
        creditors[j][1] = c_c - pay_c
        if debtors[i][1] <= 0:
            i += 1
        if creditors[j][1] <= 0:
            j += 1

    return balances, transfers


def compute_multi_currency_splits(
    expenses: list[Expense],
    members: list[str],
    base_currency: str,
) -> tuple[list[str], dict[str, list[MemberBalance]], list[SettlementTransfer]]:
    """Computes exact per-currency member balances & minimal settlement transfers
    using integer-cent conservation (zero lost cents, zero fake FX conversion).
    """
    known = list(dict.fromkeys([m.strip() for m in (members or ["我"]) if m.strip()]))
    if not known:
        known = ["我"]

    for exp in expenses:
        payer = (exp.paid_by or "").strip()
        if payer and payer not in known:
            known.append(payer)
        for p in exp.split_between or []:
            ps = p.strip()
            if ps and ps not in known:
                known.append(ps)

    by_curr: dict[str, list[Expense]] = defaultdict(list)
    for exp in expenses:
        curr = (exp.currency or base_currency or "CNY").upper()
        by_curr[curr].append(exp)

    base = (base_currency or "CNY").upper()
    ordered_currencies = []
    if base in by_curr:
        ordered_currencies.append(base)
    for c in by_curr:
        if c not in ordered_currencies:
            ordered_currencies.append(c)

    balances_by_currency: dict[str, list[MemberBalance]] = {}
    all_transfers: list[SettlementTransfer] = []
    for curr in ordered_currencies:
        bals, xfers = _compute_single_currency_splits(by_curr[curr], known, curr)
        balances_by_currency[curr] = bals
        all_transfers.extend(xfers)

    return known, balances_by_currency, all_transfers
