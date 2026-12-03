from typing import Dict, Any, List, Optional
from sqlalchemy.orm import Session
import datetime

from app.models.user import User
from app.models.loan import Loan
from app.models.financial_goal import FinancialGoal
from app.schemas.ai_assistant import ChatResponse, FinancialValue
from app.services.ai_assistant.guardrails import FIXED_DISCLAIMER
from app.services.ai_assistant.context_builder import format_inr
from app.services.ai_assistant.affordability_engine import analyze_purchase_loan_affordability
from app.services.financial_planning.engine import generate_financial_plan
from app.services.investment_allocation.engine import calculate_investment_allocation
from app.services.monthly_budget.calculator import calculate_monthly_budget
from app.services.goal_contribution_service import calculate_goal_progress, get_planned_contributions


def _build_purchase_loan_response(db: Session, user: User, message: str) -> ChatResponse:
    """Builds a comprehensive, personalized purchase & loan/EMI recommendation."""
    analysis = analyze_purchase_loan_affordability(db, user, message)
    snap = analysis["financial_snapshot"]
    limits = analysis["emi_limits"]
    verdict_code = analysis["verdict_code"]
    asset = analysis["asset_label"]
    sa = analysis.get("specific_analysis")

    rec_emi = limits["recommended_monthly_emi"]
    max_emi = limits["max_safe_monthly_emi"]
    rate = limits["assumed_interest_rate"]
    rec_tenure = limits["recommended_tenure_months"]

    # Pick representative tenure option (36 months or recommended tenure)
    primary_opt = next(
        (o for o in analysis["tenure_options"] if o["tenure_months"] == rec_tenure),
        analysis["tenure_options"][0],
    )

    # 1. Craft clear, direct answer tailored to the user's exact financial condition
    if verdict_code == "PROFILE_INCOMPLETE":
        answer = (
            f"Right now your monthly planning income is ₹0 in Wealth Tracker, so I cannot approve a loan or EMI for a {asset.lower()} yet. "
            f"Please update your salary and monthly expenses in 'Edit Profile' — as a rule of thumb, keep total monthly EMIs under 30% of your net monthly income."
        )
    elif verdict_code == "NOT_RECOMMENDED":
        reason = (
            f"your Debt-to-Income ratio is already high at {snap['current_dti_pct']}% (existing EMIs: {format_inr(snap['current_emi'])}/mo)"
            if snap["current_dti_pct"] >= 40
            else f"your monthly surplus is {format_inr(snap['monthly_surplus'])} after expenses ({format_inr(snap['total_expenses'])}) and existing EMIs ({format_inr(snap['current_emi'])})"
        )
        answer = (
            f"Buying a {asset.lower()} through a loan is NOT recommended right now because {reason}. "
            f"Taking an EMI at this stage could cause monthly cash-flow stress; aim to cut non-essential expenses or save a cash down payment first before taking a loan."
        )
    elif verdict_code == "CASH_ONLY" and sa:
        answer = (
            f"A monthly loan EMI is NOT advisable because your current monthly surplus is {format_inr(snap['monthly_surplus'])}, "
            f"but you have {format_inr(snap['bank_savings'])} in bank savings. Buying for {format_inr(sa['target_amount'])} using cash savings (without touching your emergency fund) is safer than adding monthly EMI pressure."
        )
    elif sa is not None:
        # Specific asset price provided
        emi = sa["monthly_emi"]
        if verdict_code == "OVER_BUDGET":
            longer = sa.get("best_tenure_match")
            longer_hint = (
                f" Extending the tenure to {longer['tenure_months']} months lowers the EMI to {format_inr(longer['emi'])}/month, which fits within your {format_inr(max_emi)}/mo max limit."
                if longer
                else f" Consider increasing your down payment or targeting a budget around {format_inr(primary_opt['estimated_vehicle_budget_with_20pct_dp'])} so your EMI stays under {format_inr(max_emi)}/mo."
            )
            answer = (
                f"At {format_inr(sa['target_amount'])} with {format_inr(sa['down_payment'])} down payment, the EMI for {sa['tenure_months']} months (@ {sa['interest_rate']}%) is {format_inr(emi)}/month, "
                f"which exceeds your safe EMI limit of {format_inr(max_emi)}/month (surplus after EMI would be {format_inr(sa['post_emi_surplus'])}, DTI {sa['new_dti_pct']}%).{longer_hint}"
            )
        elif verdict_code == "CONDITIONAL":
            answer = (
                f"Yes, it is possible via the EMI option with caution. For {format_inr(sa['target_amount'])} ({format_inr(sa['down_payment'])} down payment, {format_inr(sa['loan_principal'])} loan for {sa['tenure_months']} months @ {sa['interest_rate']}%), "
                f"your monthly EMI will be {format_inr(emi)}/month, leaving {format_inr(sa['post_emi_surplus'])}/month surplus (new DTI: {sa['new_dti_pct']}%). Keep your emergency fund ({format_inr(snap['emergency_fund_current'])}) protected alongside this EMI."
            )
        else:
            cash_note = (
                f" You also have {format_inr(snap['bank_savings'])} in savings, so paying higher down payment reduces interest ({format_inr(sa['total_interest'])} total interest over {sa['tenure_months']} months)."
                if snap["bank_savings"] >= sa["down_payment"]
                else ""
            )
            answer = (
                f"Yes, you can comfortably afford this {asset.lower()} through the EMI option! With {format_inr(sa['down_payment'])} down payment and a {format_inr(sa['loan_principal'])} loan over {sa['tenure_months']} months (@ {sa['interest_rate']}%), "
                f"your monthly EMI is {format_inr(emi)}/month — well within your comfortable limit of {format_inr(rec_emi)}/month, leaving {format_inr(sa['post_emi_surplus'])}/month surplus.{cash_note}"
            )
    else:
        # Generic question like "i have plan to buy new vechile through loan"
        if verdict_code == "CONDITIONAL":
            ef_note = (
                f" Since your emergency fund is {format_inr(snap['emergency_fund_current'])} (below the {format_inr(snap['emergency_fund_target_min'])} minimum), keep your EMI conservative and do not drain emergency savings."
                if snap["emergency_fund_status"] == "Needs Building"
                else ""
            )
            answer = (
                f"Yes, you can buy a {asset.lower()} using the EMI option, provided you stay disciplined on the budget. "
                f"Based on your income ({format_inr(snap['planning_income'])}) and surplus ({format_inr(snap['monthly_surplus'])}), aim for a comfortable EMI of {format_inr(rec_emi)}/month (max {format_inr(max_emi)}/month), "
                f"which supports a {rec_tenure}-month loan up to {format_inr(primary_opt['max_loan_comfortable'])} (~{format_inr(primary_opt['estimated_vehicle_budget_with_20pct_dp'])} total price with 20% down payment).{ef_note}"
            )
        else:
            answer = (
                f"Yes, your finances support buying a {asset.lower()} through the EMI option! "
                f"With a monthly income of {format_inr(snap['planning_income'])} and {format_inr(snap['monthly_surplus'])} monthly surplus, your ideal EMI is {format_inr(rec_emi)}/month (hard cap {format_inr(max_emi)}/month). "
                f"At ~{rate}% p.a. over {rec_tenure} months, you can comfortably finance a loan up to {format_inr(primary_opt['max_loan_comfortable'])} (~{format_inr(primary_opt['estimated_vehicle_budget_with_20pct_dp'])} on-road price with 20% down payment)."
            )

    # 2. Key bullet points
    key_points: List[str] = [
        f"Verdict: {analysis['verdict_label']} — {analysis['payment_recommendation']}.",
        f"Your Monthly Cash Flow: Income {format_inr(snap['planning_income'])} | Expenses {format_inr(snap['total_expenses'])} | Existing EMIs {format_inr(snap['current_emi'])} | Surplus {format_inr(snap['monthly_surplus'])}.",
        f"Safe Monthly EMI Range: Recommended {format_inr(rec_emi)}/mo (keeps total DTI ≤ 30% & protects savings), Hard Max {format_inr(max_emi)}/mo (DTI ≤ 40%).",
    ]
    if sa:
        key_points.append(
            f"Estimated Loan Breakdown: Price {format_inr(sa['target_amount'])} − Down Payment {format_inr(sa['down_payment'])} = Loan {format_inr(sa['loan_principal'])} → EMI {format_inr(sa['monthly_emi'])}/mo ({sa['tenure_months']} mo @ {sa['interest_rate']}%)."
        )
        key_points.append(
            f"Impact on Budget: Surplus changes from {format_inr(snap['monthly_surplus'])} to {format_inr(sa['post_emi_surplus'])}/mo; Total DTI becomes {sa['new_dti_pct']}%."
        )
    else:
        for opt in analysis["tenure_options"]:
            if opt["max_loan_comfortable"] > 0:
                key_points.append(
                    f"{opt['tenure_months']}-Month EMI Option (@ {rate}%): Pay ~{format_inr(opt['comfortable_emi'])}/mo → Eligible loan {format_inr(opt['max_loan_comfortable'])} (Total budget ~{format_inr(opt['estimated_vehicle_budget_with_20pct_dp'])} with 20% down payment)."
                )
    if snap["usable_down_payment_cash"] > 0:
        key_points.append(
            f"Down Payment Tip: You have {format_inr(snap['bank_savings'])} in bank savings; up to {format_inr(snap['usable_down_payment_cash'])} can go toward down payment while keeping your emergency fund ({format_inr(snap['emergency_fund_current'])}) safe."
        )

    # 3. Metric cards
    financial_values: List[FinancialValue] = [
        FinancialValue(label="Feasibility Status", value=analysis["verdict_label"]),
        FinancialValue(label="Recommended Monthly EMI", value=f"{format_inr(rec_emi)} / mo"),
        FinancialValue(label="Max Safe Monthly EMI", value=f"{format_inr(max_emi)} / mo"),
        FinancialValue(label="Current Monthly Surplus", value=format_inr(snap["monthly_surplus"])),
    ]
    if sa:
        financial_values.extend([
            FinancialValue(
                label=f"Calculated EMI ({sa['tenure_months']} mo)",
                value=f"{format_inr(sa['monthly_emi'])} / mo",
                change=f"DTI {sa['new_dti_pct']}%",
            ),
            FinancialValue(
                label="Surplus After EMI",
                value=format_inr(sa["post_emi_surplus"]),
                change=f"-{format_inr(sa['monthly_emi'])}",
            ),
        ])
    elif primary_opt["max_loan_comfortable"] > 0:
        financial_values.extend([
            FinancialValue(
                label=f"Max Loan ({rec_tenure} mo @ {rate}%)",
                value=format_inr(primary_opt["max_loan_comfortable"]),
            ),
            FinancialValue(
                label="Affordable Vehicle Budget",
                value=format_inr(primary_opt["estimated_vehicle_budget_with_20pct_dp"]),
            ),
        ])

    return ChatResponse(
        answer=answer,
        intent="purchase_loan_affordability",
        key_points=key_points,
        financial_values=financial_values,
        disclaimer=FIXED_DISCLAIMER,
    )


def run_local_deterministic_assistant(
    db: Session,
    user: User,
    intent: str,
    message: str,
    simulation_result: Optional[Dict[str, Any]] = None,
    scenario_type: Optional[str] = None,
) -> ChatResponse:
    """
    Built-in Wealth Tracker deterministic financial intelligence engine.
    Provides exact calculations and advice 24/7 without requiring an external LLM key.
    """
    if intent == "purchase_loan_affordability":
        return _build_purchase_loan_response(db, user, message)

    plan = generate_financial_plan(db, user)
    allocation = calculate_investment_allocation(db, user, override_plan=plan)

    income = plan["income"]["planning_income"]
    surplus = plan["cash_flow"]["monthly_surplus"]
    cf_status = plan["cash_flow"]["status"]
    ess_exp = plan["expenses"]["essential"]
    life_exp = plan["expenses"]["lifestyle"]
    total_exp = plan["expenses"]["total"]
    debt = plan["debt"]
    ef = plan["emergency_fund"]

    if intent == "what_if" and simulation_result:
        cur = simulation_result["current"]
        scen = simulation_result["scenario"]
        imp = simulation_result["impact"]
        return ChatResponse(
            answer=(
                f"In this {scenario_type or 'what-if'} simulation, your monthly surplus changes from "
                f"{format_inr(cur['cash_flow']['monthly_surplus'])} to {format_inr(scen['cash_flow']['monthly_surplus'])} "
                f"(net change: {format_inr(imp['surplus_change'])}). Overall scenario outcome: {simulation_result['scenario_status']}."
            ),
            intent="what_if",
            key_points=[
                f"Planning Income: {format_inr(cur['income']['planning_income'])} -> {format_inr(scen['income']['planning_income'])}",
                f"Total Monthly Expenses: {format_inr(cur['expenses']['total'])} -> {format_inr(scen['expenses']['total'])}",
                f"Investment Capacity: {format_inr(cur['budget']['investments'])} -> {format_inr(scen['budget']['investments'])}",
            ],
            financial_values=[
                FinancialValue(label="Simulated Monthly Surplus", value=format_inr(scen["cash_flow"]["monthly_surplus"]), change=format_inr(imp["surplus_change"])),
                FinancialValue(label="Simulated Investment Capacity", value=format_inr(scen["budget"]["investments"])),
                FinancialValue(label="Simulated Total Expenses", value=format_inr(scen["expenses"]["total"])),
            ],
            disclaimer=FIXED_DISCLAIMER,
        )

    if intent in ("cash_flow", "budget_explanation", "expense_analysis"):
        try:
            mb = calculate_monthly_budget(db, user)
            sb = mb["safe_to_spend_breakdown"]
            safe_month = sb["safe_to_spend_monthly"]
            safe_day = sb["safe_to_spend_daily"]
        except Exception:
            safe_month = max(0.0, surplus)
            safe_day = round(safe_month / 30.0, 0)

        return ChatResponse(
            answer=(
                f"Based on your planning income of {format_inr(income)}, your monthly expenses total {format_inr(total_exp)} "
                f"(Essential: {format_inr(ess_exp)}, Lifestyle: {format_inr(life_exp)}) and loan EMIs are {format_inr(debt['total_emi'])}, "
                f"leaving a {cf_status} monthly surplus of {format_inr(surplus)} and a Safe-to-Spend limit of {format_inr(safe_month)}/month."
            ),
            intent=intent,
            key_points=[
                f"Monthly Planning Income: {format_inr(income)} (Health Status: {plan['health_status']}).",
                f"Safe Discretionary Spend Limit: {format_inr(safe_month)}/month (~{format_inr(safe_day)}/day).",
                f"Recommended Monthly Investments: {format_inr(plan['budget']['investments'])} | Emergency Fund Allocation: {format_inr(plan['budget']['emergency_fund'])}.",
            ],
            financial_values=[
                FinancialValue(label="Planning Income", value=format_inr(income)),
                FinancialValue(label="Monthly Surplus", value=format_inr(surplus)),
                FinancialValue(label="Safe-to-Spend (Monthly)", value=format_inr(safe_month)),
                FinancialValue(label="Safe-to-Spend (Daily)", value=format_inr(safe_day)),
            ],
            disclaimer=FIXED_DISCLAIMER,
        )

    if intent == "debt_explanation":
        loans = db.query(Loan).filter(Loan.user_id == user.id).all()
        dti_pct = round(debt["debt_to_income_ratio"] * 100, 1)
        points = [
            f"Total Monthly EMIs: {format_inr(debt['total_emi'])} ({dti_pct}% of income — Status: {debt['status']}).",
            f"Total Outstanding Loan Principal: {format_inr(debt['total_outstanding'])}.",
            "Guideline: Keep total EMIs under 30% of income for comfort and strictly below 40%.",
        ]
        for l in loans[:3]:
            points.append(f"{l.loan_type}: EMI {format_inr(l.monthly_emi)}/mo, Outstanding {format_inr(l.outstanding_amount)} @ {l.interest_rate}%.")
        return ChatResponse(
            answer=(
                f"Your current debt load is classified as {debt['status']}, with {format_inr(debt['total_emi'])}/month in total EMIs "
                f"({dti_pct}% of your {format_inr(income)} planning income) and {format_inr(debt['total_outstanding'])} in outstanding loan principal."
            ),
            intent="debt_explanation",
            key_points=points,
            financial_values=[
                FinancialValue(label="Total Monthly EMI", value=format_inr(debt["total_emi"])),
                FinancialValue(label="Debt-to-Income Ratio", value=f"{dti_pct}%"),
                FinancialValue(label="Debt Status", value=debt["status"]),
                FinancialValue(label="Total Outstanding", value=format_inr(debt["total_outstanding"])),
            ],
            disclaimer=FIXED_DISCLAIMER,
        )

    if intent == "emergency_fund":
        return ChatResponse(
            answer=(
                f"Your emergency fund currently stands at {format_inr(ef['current'])} ({ef['months_coverage']:.1f} months of coverage), "
                f"which is {ef['status']}. Your recommended minimum target is {format_inr(ef['recommended_min'])} and full {ef['target_months']}-month target is {format_inr(ef['recommended_target'])}."
            ),
            intent="emergency_fund",
            key_points=[
                f"Remaining Gap to Full Target: {format_inr(ef['gap'])}.",
                f"Monthly Plan Allocation Toward Emergency Fund: {format_inr(plan['budget']['emergency_fund'])}/month.",
                "Keep emergency reserves in liquid savings or sweep-in FDs — avoid locking them in volatile assets.",
            ],
            financial_values=[
                FinancialValue(label="Current Emergency Fund", value=format_inr(ef["current"])),
                FinancialValue(label="Minimum Target", value=format_inr(ef["recommended_min"])),
                FinancialValue(label="Full Target", value=format_inr(ef["recommended_target"])),
                FinancialValue(label="Remaining Gap", value=format_inr(ef["gap"])),
            ],
            disclaimer=FIXED_DISCLAIMER,
        )

    if intent == "investment_allocation":
        alloc_items = allocation.get("allocations", [])
        cap = allocation.get("investment_capacity", 0)
        points = [
            f"Monthly Investment Capacity: {format_inr(cap)}/month based on your surplus and stability check.",
        ]
        fvs = [FinancialValue(label="Monthly Investable Amount", value=format_inr(cap))]
        for item in alloc_items:
            points.append(f"{item['category']}: {item['percentage']}% ({format_inr(item['amount'])}/month)")
            fvs.append(FinancialValue(label=item["category"], value=format_inr(item["amount"]), change=f"{item['percentage']}%"))
        if cap <= 0:
            points.append("No investable surplus right now: focus on freeing up ₹500–₹2,000/month and building a starter ₹10,000 emergency cushion.")
        return ChatResponse(
            answer=(
                f"Your current monthly investment capacity is {format_inr(cap)}/month. "
                + (
                    "Based on your risk profile and stability check, split it across "
                    + ", ".join(f"{a['percentage']}% {a['category']}" for a in alloc_items) + "."
                    if alloc_items
                    else "Start by trimming small discretionary leaks or starting a ₹500–₹1,000 monthly SIP in a Nifty 50 Index Fund or Recurring Deposit once your surplus is positive."
                )
            ),
            intent="investment_allocation",
            key_points=points,
            financial_values=fvs,
            disclaimer=FIXED_DISCLAIMER,
        )

    if intent == "goal_progress":
        today = datetime.date.today()
        goals = db.query(FinancialGoal).filter(FinancialGoal.user_id == user.id).all()
        planned_map = get_planned_contributions(db, user)
        if not goals:
            return ChatResponse(
                answer="You haven't configured any financial goals yet. Head to the Financial Goals tab to set a target (e.g., Emergency Fund, New Vehicle, or Home Down Payment), or ask me directly about buying something on a loan!",
                intent="goal_progress",
                key_points=["Go to Financial Goals to track target dates and monthly contributions."],
                financial_values=[FinancialValue(label="Monthly Surplus Available", value=format_inr(surplus))],
                disclaimer=FIXED_DISCLAIMER,
            )
        points = []
        fvs = []
        for g in goals[:4]:
            prog = calculate_goal_progress(db, g, planned_map.get(g.id, 0.0), today.month, today.year)
            points.append(
                f"{prog['goal_name']}: {prog['progress_percentage']}% complete ({format_inr(prog['current_saved'])} / {format_inr(prog['target_amount'])}), needs {format_inr(prog['required_monthly_contribution'])}/mo."
            )
            fvs.append(FinancialValue(label=prog["goal_name"], value=f"{prog['progress_percentage']}%", change=format_inr(prog["remaining_amount"])))
        return ChatResponse(
            answer=f"You have {len(goals)} active financial goal(s) with {format_inr(plan['budget']['goals'])}/month allocated across them.",
            intent="goal_progress",
            key_points=points,
            financial_values=fvs,
            disclaimer=FIXED_DISCLAIMER,
        )

    if intent == "local_cost":
        benches = [b for b in plan.get("local_benchmarks", []) if b.get("benchmark_available")]
        points = [
            f"{b['category_label']}: You spend {format_inr(b['actual_cost'])} vs local typical {format_inr(b['local_typical'])} ({b['percentage_difference']:+.1f}%)."
            for b in benches[:4]
        ]
        return ChatResponse(
            answer="Here is how your declared monthly costs compare against local benchmarks for your city and household size.",
            intent="local_cost",
            key_points=points or ["Local cost benchmarks are available once you set your city and monthly expenses."],
            financial_values=[
                FinancialValue(label="Your Essential Spend", value=format_inr(ess_exp)),
                FinancialValue(label="Your Lifestyle Spend", value=format_inr(life_exp)),
            ],
            disclaimer=FIXED_DISCLAIMER,
        )

    # Default educational + snapshot answer
    return ChatResponse(
        answer=(
            f"I'm your Wealth Tracker AI Coach! Your current monthly surplus is {format_inr(surplus)} on a planning income of {format_inr(income)} "
            f"(Debt Status: {debt['status']}, Emergency Fund: {ef['status']}). Ask me things like 'I plan to buy a new vehicle through loan' or 'Explain my Spend vs Save limits' for detailed calculations."
        ),
        intent="general_financial_question",
        key_points=[
            f"Monthly Income: {format_inr(income)} | Surplus: {format_inr(surplus)}.",
            "Ask about buying a vehicle, home, or gadget via loan/EMI to get an instant personalized EMI affordability plan.",
            "Ask about your safe-to-spend limits, emergency fund gap, or beginner investment ideas.",
        ],
        financial_values=[
            FinancialValue(label="Planning Income", value=format_inr(income)),
            FinancialValue(label="Monthly Surplus", value=format_inr(surplus)),
            FinancialValue(label="Existing EMIs", value=format_inr(debt["total_emi"])),
        ],
        disclaimer=FIXED_DISCLAIMER,
    )
