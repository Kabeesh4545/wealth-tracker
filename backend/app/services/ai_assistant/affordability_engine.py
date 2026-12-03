import re
import math
from decimal import Decimal
from typing import Dict, Any, List, Optional, Tuple
from sqlalchemy.orm import Session

from app.models.user import User
from app.models.saving import Saving
from app.services.financial_planning.engine import generate_financial_plan
from app.services.ai_assistant.context_builder import format_inr


ASSET_PROFILES = {
    "car": {
        "label": "Car / Four-Wheeler",
        "default_rate": 9.5,
        "tenures": [36, 60, 84],
        "recommended_tenure": 60,
        "down_payment_pct": 0.20,
    },
    "bike": {
        "label": "Bike / Two-Wheeler",
        "default_rate": 10.5,
        "tenures": [12, 24, 36],
        "recommended_tenure": 24,
        "down_payment_pct": 0.20,
    },
    "vehicle": {
        "label": "New Vehicle",
        "default_rate": 10.0,
        "tenures": [24, 36, 60],
        "recommended_tenure": 36,
        "down_payment_pct": 0.20,
    },
    "house": {
        "label": "Home / Property",
        "default_rate": 8.75,
        "tenures": [120, 180, 240],
        "recommended_tenure": 240,
        "down_payment_pct": 0.20,
    },
    "electronics": {
        "label": "Electronics / Gadget",
        "default_rate": 14.0,
        "tenures": [6, 12, 18],
        "recommended_tenure": 12,
        "down_payment_pct": 0.25,
    },
    "general": {
        "label": "Planned Purchase",
        "default_rate": 11.5,
        "tenures": [12, 24, 36],
        "recommended_tenure": 24,
        "down_payment_pct": 0.20,
    },
}


def calculate_emi(principal: float, annual_rate_pct: float, tenure_months: int) -> float:
    """Computes standard reducing-balance monthly EMI."""
    if principal <= 0 or tenure_months <= 0:
        return 0.0
    if annual_rate_pct <= 0:
        return round(principal / tenure_months, 2)
    r = (annual_rate_pct / 12.0) / 100.0
    factor = (1.0 + r) ** tenure_months
    emi = (principal * r * factor) / (factor - 1.0)
    return round(emi, 2)


def calculate_max_loan_principal(monthly_emi: float, annual_rate_pct: float, tenure_months: int) -> float:
    """Computes maximum loan principal affordable for a given monthly EMI budget."""
    if monthly_emi <= 0 or tenure_months <= 0:
        return 0.0
    if annual_rate_pct <= 0:
        return round(monthly_emi * tenure_months, 2)
    r = (annual_rate_pct / 12.0) / 100.0
    factor = (1.0 + r) ** tenure_months
    principal = monthly_emi * ((factor - 1.0) / (r * factor))
    return round(principal, 2)


def _parse_indian_amount(num_str: str, unit: Optional[str]) -> float:
    val = float(num_str.replace(",", ""))
    if not unit:
        return val
    u = unit.lower().strip()
    if u in ("cr", "crore", "crores"):
        return val * 10000000.0
    if u in ("l", "lac", "lacs", "lakh", "lakhs"):
        return val * 100000.0
    if u == "k":
        return val * 1000.0
    return val


def extract_purchase_parameters(message: str) -> Dict[str, Any]:
    """
    Deterministically extracts asset type, price, down payment, tenure, and interest rate
    from a natural language purchase/loan query.
    """
    msg = message.lower()

    # 1. Determine asset type (specific before generic)
    if any(k in msg for k in ["house", "home loan", "flat", "apartment", "property", "villa", "plot"]):
        asset_type = "house"
    elif any(k in msg for k in ["car", "four wheeler", "four-wheeler", "4 wheeler", "suv", "sedan", "hatchback", "tata", "maruti", "hyundai", "mahindra"]):
        asset_type = "car"
    elif any(k in msg for k in ["bike", "scooter", "scooty", "motorcycle", "two wheeler", "two-wheeler", "2 wheeler", "bullet", "activa", "pulsar", "ev bike"]):
        asset_type = "bike"
    elif any(k in msg for k in ["vehicle", "vechile", "vehical", "vhecile", "auto loan"]):
        asset_type = "vehicle"
    elif any(k in msg for k in ["laptop", "phone", "mobile", "iphone", "macbook", "tv", "fridge", "ac ", "washing machine", "gadget", "electronics"]):
        asset_type = "electronics"
    else:
        asset_type = "general"

    profile_cfg = ASSET_PROFILES[asset_type]

    # 2. Extract tenure (months or years)
    tenure_months = None
    tenure_match = re.search(r"\b(\d+(?:\.\d+)?)\s*(years?|yrs?|yr|months?|mos?|mo)\b", msg)
    if tenure_match:
        t_val = float(tenure_match.group(1))
        t_unit = tenure_match.group(2)
        if t_unit.startswith("y"):
            tenure_months = max(1, int(round(t_val * 12)))
        else:
            tenure_months = max(1, int(round(t_val)))

    # 3. Extract interest rate (%)
    interest_rate = None
    rate_match = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:%|percent|pct|interest)\b", msg)
    if rate_match:
        parsed_rate = float(rate_match.group(1))
        if 1.0 <= parsed_rate <= 40.0:
            interest_rate = parsed_rate

    # 4. Mask out non-price patterns (tenure, rate, wheeler numbers) before extracting currency amounts
    cleaned = re.sub(r"\b\d+(?:\.\d+)?\s*(?:years?|yrs?|yr|months?|mos?|mo|%|percent|pct|wheeler)\b", " ", msg)

    # Extract explicit down payment if mentioned
    down_payment = None
    dp_match = re.search(
        r"(?:down\s*payment|dp|upfront|cash\s*in\s*hand|pay\s*now)\s*(?:of|is|around|:)?\s*(?:₹|rs\.?|inr)?\s*(\d[\d,]*(?:\.\d+)?)\s*(crores?|cr|lakhs?|lacs?|l|k)?\b",
        cleaned,
    )
    if dp_match:
        down_payment = _parse_indian_amount(dp_match.group(1), dp_match.group(2))
        cleaned = cleaned[:dp_match.start()] + " " + cleaned[dp_match.end():]

    # Extract target asset price or loan amount
    target_amount = None
    amt_matches = list(re.finditer(
        r"(?:₹|rs\.?|inr)?\s*(\d[\d,]*(?:\.\d+)?)\s*(crores?|cr|lakhs?|lacs?|l|k)?\b",
        cleaned,
    ))
    candidates: List[float] = []
    for m in amt_matches:
        val = _parse_indian_amount(m.group(1), m.group(2))
        # Filter out small stray digits like "1" or "2" unless attached to a unit
        if val >= 1000:
            candidates.append(val)
    if candidates:
        target_amount = candidates[0]

    prefers_loan = any(k in msg for k in ["loan", "emi", "finance", "instalment", "installment", "monthly"])
    prefers_cash = any(k in msg for k in ["cash", "full payment", "one time", "onetime", "without loan"])

    return {
        "asset_type": asset_type,
        "asset_label": profile_cfg["label"],
        "target_amount": target_amount,
        "down_payment": down_payment,
        "tenure_months": tenure_months or profile_cfg["recommended_tenure"],
        "tenure_provided": tenure_months is not None,
        "interest_rate": interest_rate or profile_cfg["default_rate"],
        "tenures": profile_cfg["tenures"],
        "default_down_payment_pct": profile_cfg["down_payment_pct"],
        "prefers_loan": prefers_loan,
        "prefers_cash": prefers_cash,
    }


def _evaluate_verdict(
    planning_income: float,
    monthly_surplus: float,
    current_dti_ratio: float,
    ef_status: str,
    max_safe_emi: float,
    required_emi: Optional[float] = None,
    can_buy_cash: bool = False,
) -> Tuple[str, str]:
    """
    Returns (verdict_code, verdict_label) based on user's real financial health.
    """
    if planning_income <= 0:
        return "PROFILE_INCOMPLETE", "Income Not Configured"

    if current_dti_ratio >= 0.40:
        return "NOT_RECOMMENDED", "Not Recommended (High Existing Debt)"

    if monthly_surplus <= 0 or max_safe_emi < 500:
        if can_buy_cash:
            return "CASH_ONLY", "Possible Only via Cash Savings (Avoid Loan)"
        return "NOT_RECOMMENDED", "Wait — Build Surplus First"

    if required_emi is not None:
        new_dti = (current_dti_ratio * planning_income + required_emi) / planning_income
        if required_emi > max_safe_emi or new_dti > 0.40:
            return "OVER_BUDGET", "Over Safe EMI Budget (Adjust Price / Tenure)"
        if ef_status == "Needs Building" or new_dti > 0.30 or required_emi > monthly_surplus * 0.70:
            return "CONDITIONAL", "Possible with EMI (Keep Buffer)"
        return "POSSIBLE", "Possible — Financially Healthy"

    # Generic affordability check without fixed price
    if ef_status == "Needs Building" or current_dti_ratio > 0.25:
        return "CONDITIONAL", "Possible via Controlled EMI"
    return "POSSIBLE", "Possible — Eligible for EMI Option"


def analyze_purchase_loan_affordability(db: Session, user: User, message: str) -> Dict[str, Any]:
    """
    Calculates comprehensive purchase/loan feasibility, EMI option vs Cash comparison,
    comfortable & maximum monthly EMI limits, and tenure budgets from live DB records.
    """
    params = extract_purchase_parameters(message)
    plan = generate_financial_plan(db, user)
    savings = db.query(Saving).filter(Saving.user_id == user.id).first()

    planning_income = float(plan["income"]["planning_income"])
    essential_exp = float(plan["expenses"]["essential"])
    lifestyle_exp = float(plan["expenses"]["lifestyle"])
    current_emi = float(plan["debt"]["total_emi"])
    current_dti_ratio = float(plan["debt"]["debt_to_income_ratio"])
    debt_status = plan["debt"]["status"]
    monthly_surplus = float(plan["cash_flow"]["monthly_surplus"])
    ef_current = float(plan["emergency_fund"]["current"])
    ef_target_min = float(plan["emergency_fund"]["recommended_min"])
    ef_status = plan["emergency_fund"]["status"]

    bank_savings = float(savings.bank_savings or 0.0) if savings else 0.0
    # Protect emergency fund: only count liquid bank savings beyond what's needed for emergency safety
    usable_down_payment_cash = round(bank_savings * 0.60, 0) if ef_current >= ef_target_min else round(bank_savings * 0.35, 0)

    # Safe EMI ceilings
    # Comfortable cap: total EMIs <= 30% of income; Hard cap: total EMIs <= 40% of income
    comfortable_emi_by_dti = max(0.0, (0.30 * planning_income) - current_emi)
    hard_max_emi_by_dti = max(0.0, (0.40 * planning_income) - current_emi)

    # Surplus protection: leave at least 25% of monthly surplus for goals/emergency/buffer
    comfortable_emi_by_surplus = max(0.0, monthly_surplus * 0.65)
    hard_max_emi_by_surplus = max(0.0, monthly_surplus * 0.85)

    recommended_monthly_emi = round(min(comfortable_emi_by_dti, comfortable_emi_by_surplus), -1 if min(comfortable_emi_by_dti, comfortable_emi_by_surplus) > 100 else 0)
    max_safe_monthly_emi = round(min(hard_max_emi_by_dti, hard_max_emi_by_surplus), -1 if min(hard_max_emi_by_dti, hard_max_emi_by_surplus) > 100 else 0)

    rate = params["interest_rate"]
    rec_tenure = params["tenure_months"]
    dp_pct = params["default_down_payment_pct"]

    # Calculate affordable loan & vehicle budget across standard tenures
    tenure_options = []
    for t_months in sorted(set(params["tenures"] + ([rec_tenure] if params["tenure_provided"] else []))):
        max_loan_comfort = calculate_max_loan_principal(recommended_monthly_emi, rate, t_months)
        max_loan_limit = calculate_max_loan_principal(max_safe_monthly_emi, rate, t_months)
        comfort_asset_price = round(max_loan_comfort / (1.0 - dp_pct), 0) if max_loan_comfort > 0 else 0.0
        tenure_options.append({
            "tenure_months": t_months,
            "tenure_years": round(t_months / 12.0, 1),
            "comfortable_emi": recommended_monthly_emi,
            "max_safe_emi": max_safe_monthly_emi,
            "max_loan_comfortable": round(max_loan_comfort, 0),
            "max_loan_hard_limit": round(max_loan_limit, 0),
            "estimated_vehicle_budget_with_20pct_dp": comfort_asset_price,
        })

    # If the user gave a specific target price / loan amount, compute exact EMI details
    target_amount = params["target_amount"]
    specific_analysis = None
    can_buy_cash = False
    if target_amount is not None and target_amount > 0:
        if bank_savings >= target_amount and (ef_current >= ef_target_min or (bank_savings - target_amount) >= ef_target_min * 0.5):
            can_buy_cash = True

        down_payment = params["down_payment"]
        if down_payment is None:
            suggested_dp = round(target_amount * dp_pct, 0)
            down_payment = min(suggested_dp, usable_down_payment_cash) if usable_down_payment_cash >= 5000 else suggested_dp
            dp_source = "suggested 20% down payment"
        else:
            dp_source = "your specified down payment"

        down_payment = min(down_payment, target_amount)
        loan_principal = max(0.0, target_amount - down_payment)
        zero_dp_emi = calculate_emi(target_amount, rate, rec_tenure)
        with_dp_emi = calculate_emi(loan_principal, rate, rec_tenure)

        total_payable = round(with_dp_emi * rec_tenure, 0)
        total_interest = max(0.0, round(total_payable - loan_principal, 0))
        post_emi_surplus = round(monthly_surplus - with_dp_emi, 0)
        new_total_emi = current_emi + with_dp_emi
        new_dti_pct = round((new_total_emi / planning_income) * 100, 1) if planning_income > 0 else 100.0

        # Find shortest affordable tenure if selected tenure EMI is above safe cap
        best_tenure_match = None
        if with_dp_emi > max_safe_monthly_emi and max_safe_monthly_emi > 0:
            for test_t in [24, 36, 48, 60, 72, 84]:
                test_emi = calculate_emi(loan_principal, rate, test_t)
                if test_emi <= max_safe_monthly_emi:
                    best_tenure_match = {"tenure_months": test_t, "emi": round(test_emi, 0)}
                    break

        specific_analysis = {
            "target_amount": target_amount,
            "down_payment": round(down_payment, 0),
            "down_payment_source": dp_source,
            "loan_principal": round(loan_principal, 0),
            "tenure_months": rec_tenure,
            "interest_rate": rate,
            "monthly_emi": round(with_dp_emi, 0),
            "zero_dp_monthly_emi": round(zero_dp_emi, 0),
            "total_interest": total_interest,
            "post_emi_surplus": post_emi_surplus,
            "new_dti_pct": new_dti_pct,
            "best_tenure_match": best_tenure_match,
        }

    verdict_code, verdict_label = _evaluate_verdict(
        planning_income=planning_income,
        monthly_surplus=monthly_surplus,
        current_dti_ratio=current_dti_ratio,
        ef_status=ef_status,
        max_safe_emi=max_safe_monthly_emi,
        required_emi=specific_analysis["monthly_emi"] if specific_analysis else None,
        can_buy_cash=can_buy_cash,
    )

    # Recommendation on Cash vs EMI
    if verdict_code in ("PROFILE_INCOMPLETE", "NOT_RECOMMENDED"):
        payment_recommendation = "Wait & Build Cash Buffer Before Taking a Loan"
    elif can_buy_cash and not params["prefers_loan"]:
        payment_recommendation = "Full Cash / High Down Payment (Saves Loan Interest)"
    elif usable_down_payment_cash > 0:
        payment_recommendation = f"EMI Option with Down Payment (~{format_inr(usable_down_payment_cash)} usable from savings)"
    else:
        payment_recommendation = "EMI Option (Save 15–20% Down Payment First to Lower Monthly EMI)"

    return {
        "asset_type": params["asset_type"],
        "asset_label": params["asset_label"],
        "verdict_code": verdict_code,
        "verdict_label": verdict_label,
        "payment_recommendation": payment_recommendation,
        "can_buy_cash": can_buy_cash,
        "financial_snapshot": {
            "planning_income": planning_income,
            "total_expenses": essential_exp + lifestyle_exp,
            "current_emi": current_emi,
            "current_dti_pct": round(current_dti_ratio * 100, 1),
            "debt_status": debt_status,
            "monthly_surplus": monthly_surplus,
            "bank_savings": bank_savings,
            "usable_down_payment_cash": usable_down_payment_cash,
            "emergency_fund_current": ef_current,
            "emergency_fund_target_min": ef_target_min,
            "emergency_fund_status": ef_status,
        },
        "emi_limits": {
            "recommended_monthly_emi": recommended_monthly_emi,
            "max_safe_monthly_emi": max_safe_monthly_emi,
            "assumed_interest_rate": rate,
            "recommended_tenure_months": rec_tenure,
        },
        "tenure_options": tenure_options,
        "specific_analysis": specific_analysis,
    }


def format_affordability_context(analysis: Dict[str, Any]) -> str:
    """Formats deterministic purchase & loan affordability calculations for LLM context or explanations."""
    snap = analysis["financial_snapshot"]
    limits = analysis["emi_limits"]
    lines = [
        f"PURCHASE & LOAN AFFORDABILITY ANALYSIS ({analysis['asset_label']}):",
        f"- Feasibility Verdict: {analysis['verdict_label']} [{analysis['verdict_code']}]",
        f"- Payment Mode Recommendation: {analysis['payment_recommendation']}",
        f"- Monthly Planning Income: {format_inr(snap['planning_income'])}",
        f"- Current Monthly Expenses: {format_inr(snap['total_expenses'])}",
        f"- Existing Monthly EMIs: {format_inr(snap['current_emi'])} (Current DTI: {snap['current_dti_pct']}%, Status: {snap['debt_status']})",
        f"- Current Monthly Surplus: {format_inr(snap['monthly_surplus'])}",
        f"- Bank Savings: {format_inr(snap['bank_savings'])} (Safe Down Payment Capacity: {format_inr(snap['usable_down_payment_cash'])})",
        f"- Emergency Fund: {format_inr(snap['emergency_fund_current'])} / Min Target {format_inr(snap['emergency_fund_target_min'])} ({snap['emergency_fund_status']})",
        f"- Recommended Comfortable Monthly EMI: {format_inr(limits['recommended_monthly_emi'])}/month",
        f"- Maximum Safe Monthly EMI Cap: {format_inr(limits['max_safe_monthly_emi'])}/month",
    ]

    if analysis.get("specific_analysis"):
        sa = analysis["specific_analysis"]
        lines.extend([
            f"- Target Purchase Price: {format_inr(sa['target_amount'])}",
            f"- Down Payment ({sa['down_payment_source']}): {format_inr(sa['down_payment'])}",
            f"- Loan Principal Required: {format_inr(sa['loan_principal'])}",
            f"- Calculated Monthly EMI ({sa['tenure_months']} months @ {sa['interest_rate']}% p.a.): {format_inr(sa['monthly_emi'])}/month",
            f"- Monthly EMI if 0% Down Payment: {format_inr(sa['zero_dp_monthly_emi'])}/month",
            f"- Total Interest Over Tenure: {format_inr(sa['total_interest'])}",
            f"- Remaining Monthly Surplus After EMI: {format_inr(sa['post_emi_surplus'])}",
            f"- Projected Debt-to-Income Ratio After New EMI: {sa['new_dti_pct']}%",
        ])

    lines.append("AFFORDABLE LOAN & BUDGET BY TENURE (at safe EMI limit):")
    for opt in analysis["tenure_options"]:
        lines.append(
            f"  * {opt['tenure_months']} months ({opt['tenure_years']} yrs) @ {limits['assumed_interest_rate']}%: "
            f"Comfortable EMI {format_inr(opt['comfortable_emi'])}/mo -> Loan up to {format_inr(opt['max_loan_comfortable'])} "
            f"(~{format_inr(opt['estimated_vehicle_budget_with_20pct_dp'])} total price with 20% down payment)"
        )
    return "\n".join(lines)
