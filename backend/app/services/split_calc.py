from __future__ import annotations

from collections import defaultdict

from app.models import Expense
from app.schemas import MemberBalance, SettlementTransfer


def _compute_single_currency_splits(
    expenses: list[Expense],
    known_members: list[str],
    currency: str,
) -> tuple[list[MemberBalance], list[SettlementTransfer]]:
    known = list(known_members)
    paid_map: dict[str, float] = defaultdict(float)
    share_map: dict[str, float] = defaultdict(float)

    for exp in expenses:
        payer = (exp.paid_by or known[0]).strip()
        if payer not in known:
            known.append(payer)

        amt = float(exp.amount or 0.0)
        paid_map[payer] += amt

        custom_shares = exp.split_shares or {}
        if custom_shares:
            total_custom = sum(float(v) for v in custom_shares.values() if float(v) > 0)
            if total_custom > 0:
                for member, raw_val in custom_shares.items():
                    m_name = member.strip()
                    if m_name not in known:
                        known.append(m_name)
                    share_map[m_name] += amt * (float(raw_val) / total_custom)
                continue

        participants = [p.strip() for p in (exp.split_between or [payer]) if p.strip()]
        if not participants:
            participants = [payer]
        each = amt / len(participants)
        for p in participants:
            if p not in known:
                known.append(p)
            share_map[p] += each

    balances: list[MemberBalance] = []
    debtors: list[list] = []
    creditors: list[list] = []

    for m in known:
        p_val = round(paid_map[m], 2)
        s_val = round(share_map[m], 2)
        net = round(p_val - s_val, 2)
        balances.append(MemberBalance(member=m, paid=p_val, share=s_val, net=net))
        if net < -0.01:
            debtors.append([m, -net])
        elif net > 0.01:
            creditors.append([m, net])

    debtors.sort(key=lambda x: x[1], reverse=True)
    creditors.sort(key=lambda x: x[1], reverse=True)

    transfers: list[SettlementTransfer] = []
    i = 0
    j = 0
    while i < len(debtors) and j < len(creditors):
        d_name, d_amt = debtors[i]
        c_name, c_amt = creditors[j]
        pay = round(min(d_amt, c_amt), 2)
        if pay >= 0.01:
            transfers.append(
                SettlementTransfer(
                    from_member=d_name,
                    to_member=c_name,
                    amount=pay,
                    currency=currency,
                )
            )
        debtors[i][1] = round(d_amt - pay, 2)
        creditors[j][1] = round(c_amt - pay, 2)
        if debtors[i][1] < 0.01:
            i += 1
        if creditors[j][1] < 0.01:
            j += 1

    return balances, transfers


def compute_multi_currency_splits(
    expenses: list[Expense],
    members: list[str],
    base_currency: str,
) -> tuple[list[str], dict[str, list[MemberBalance]], list[SettlementTransfer]]:
    """Computes exact per-currency member balances & minimal settlement transfers WITHOUT fake currency conversion."""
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
