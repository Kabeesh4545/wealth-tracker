import json
import re
from typing import Dict, Any, Optional


def classify_intent_deterministically(message: str) -> str:
    """
    Performs first-layer deterministic rule routing for financial queries.
    If ambiguous, defaults to 'general_financial_question'.
    """
    msg = message.lower().strip()

    # 1. Unsupported requests check
    unsupported_keywords = [
        "cricket", "football", "sports", "match", "weather", "recipe", "cook",
        "movie", "song", "joke", "game", "politics", "election", "president",
        "hack", "bypass", "malware", "steal", "fraud", "illegal"
    ]
    if any(kw in msg for kw in unsupported_keywords):
        return "unsupported_request"

    # 2. Purchase / New Loan / EMI Affordability check (e.g., "buy new vehicle through loan", "can I afford a car on EMI")
    asset_keywords = [
        "vehicle", "vechile", "vehical", "vhecile", "car", "bike", "scooter", "scooty",
        "motorcycle", "two wheeler", "two-wheeler", "four wheeler", "four-wheeler",
        "suv", "sedan", "laptop", "phone", "mobile", "iphone", "macbook", "house",
        "flat", "apartment", "property", "gadget", "tv", "appliance", "bullet", "activa"
    ]
    purchase_action_keywords = [
        "buy", "buying", "purchase", "purchasing", "afford", "affordable",
        "plan to buy", "planning to buy", "plan to get", "want to buy",
        "through loan", "via loan", "on loan", "take loan", "take a loan",
        "new loan", "emi option", "on emi", "monthly emi", "down payment",
        "should i buy", "possible to buy", "can i get a"
    ]
    has_asset = any(kw in msg for kw in asset_keywords)
    has_purchase_action = any(kw in msg for kw in purchase_action_keywords)

    # Also catch phrases like "new vehicle loan", "bike loan", "car loan", "vehicle through loan"
    new_loan_phrases = [
        "vehicle loan", "vechile loan", "car loan", "bike loan", "auto loan",
        "two wheeler loan", "personal loan for", "emi for"
    ]
    if (has_asset and (has_purchase_action or "loan" in msg or "emi" in msg)) or any(p in msg for p in new_loan_phrases) or (
        has_purchase_action and ("loan" in msg or "emi" in msg or "cash" in msg)
    ):
        return "purchase_loan_affordability"

    # 3. What-If check
    what_if_keywords = [
        "what happens if", "what-if", "simulate", "hypothetical", "if my salary",
        "if i earn", "if my expenses", "if my emi", "if i save", "reduce eating",
        "reduce lifestyle", "increase salary", "reduce expense"
    ]
    if any(kw in msg for kw in what_if_keywords):
        return "what_if"

    # 4. Emergency fund
    ef_keywords = [
        "emergency fund", "emergency reserve", "rainy day", "reserve fund", "how much emergency"
    ]
    if any(kw in msg for kw in ef_keywords):
        return "emergency_fund"

    # 5. Debt
    debt_keywords = [
        "debt", "loan", "emi", "outstanding", "interest rate", "tenure", "debt ratio", "debt status"
    ]
    if any(kw in msg for kw in debt_keywords):
        return "debt_explanation"

    # 6. Investment
    inv_keywords = [
        "invest", "stock", "mutual fund", "fixed deposit", "risk tolerance", "suitability",
        "portfolio", "growth allocation", "index fund", "savings idea", "how much should i save", "sip"
    ]
    if any(kw in msg for kw in inv_keywords):
        return "investment_allocation"

    # 7. Local Cost
    local_keywords = [
        "rent high", "compare", "coimbatore", "mumbai", "chennai", "local cost", "benchmark", "typical cost", "cost in"
    ]
    if any(kw in msg for kw in local_keywords):
        return "local_cost"

    # 8. Goals
    goal_keywords = [
        "goal", "save for", "target date", "months remaining", "required monthly contribution",
        "behind on my goal", "progressing toward"
    ]
    if any(kw in msg for kw in goal_keywords):
        return "goal_progress"

    # 9. Expense Analysis
    expense_keywords = [
        "expense", "lifestyle", "spending", "essential", "groceries", "eating outside", "shopping", "entertainment"
    ]
    if any(kw in msg for kw in expense_keywords):
        return "expense_analysis"

    # 10. Cash Flow
    cash_flow_keywords = [
        "cash flow", "surplus", "deficit", "save every month", "save each month",
        "planning income", "why is my cash flow", "spend vs save"
    ]
    if any(kw in msg for kw in cash_flow_keywords):
        return "cash_flow"

    # 11. Budget / Financial Plan
    plan_keywords = [
        "financial plan", "explain my plan", "budget allocation", "reconciliation", "limits"
    ]
    if any(kw in msg for kw in plan_keywords):
        return "budget_explanation"

    return "general_financial_question"


def extract_scenario_parameters_deterministically(message: str) -> Optional[Dict[str, Any]]:
    """
    Lightweight regex fallback to extract Step 10 What-If simulation parameters
    when an external LLM key is unavailable.
    """
    msg = message.lower()
    salary_match = re.search(r"salary.*?(?:to|becomes|=|at)\s*(?:₹|rs\.?)?\s*(\d[\d,]*)", msg)
    if salary_match:
        return {
            "scenario_type": "salary_change",
            "scenario_data": {"new_salary": salary_match.group(1).replace(",", "")},
        }

    eating_match = re.search(r"eating outside.*?(?:to|becomes|=)\s*(?:₹|rs\.?)?\s*(\d[\d,]*)", msg)
    if eating_match:
        return {
            "scenario_type": "expense_change",
            "scenario_data": {
                "category": "Lifestyle",
                "subcategory": "Eating Outside",
                "new_monthly_amount": eating_match.group(1).replace(",", ""),
            },
        }

    savings_match = re.search(r"save.*?(?:to|becomes|=)\s*(?:₹|rs\.?)?\s*(\d[\d,]*)", msg)
    if savings_match:
        return {
            "scenario_type": "savings_change",
            "scenario_data": {"new_monthly_savings": savings_match.group(1).replace(",", "")},
        }
    return None


def extract_scenario_parameters_with_llm(message: str, client, model: str) -> Optional[Dict[str, Any]]:
    """
    Calls OpenAI to parse scenario overrides from the user's natural language question.
    Delegates validation to the Step 10 ScenarioRequest parser.
    """
    system_prompt = (
        "You are an AI utility designed to extract What-If scenario overrides from a user question. "
        "Return ONLY a JSON block. Do not write explanations. "
        "Supported scenario types:\n"
        "1. 'salary_change': requires 'new_salary' (Decimal string)\n"
        "2. 'expense_change': requires 'category' ('Essential', 'Lifestyle', or 'Housing'), "
        "'subcategory' (e.g. 'Eating Outside', 'Food & Groceries', 'Rent', 'Maintenance'), and 'new_monthly_amount' (Decimal string)\n"
        "3. 'loan_change': requires 'loan_type' (e.g., 'Home Loan', 'Personal Loan', 'Education Loan') and 'new_emi' (Decimal string)\n"
        "4. 'savings_change': requires 'new_monthly_savings' (Decimal string)\n"
        "5. 'new_goal': requires 'name', 'target_amount' (Decimal string), 'current_saved' (Decimal string), 'target_date' (formatted as YYYY-MM)\n\n"
        "Examples:\n"
        "- 'What happens if my salary increases to 60000?' -> {\"scenario_type\": \"salary_change\", \"scenario_data\": {\"new_salary\": \"60000.00\"}}\n"
        "- 'What if I reduce eating outside to 2000?' -> {\"scenario_type\": \"expense_change\", \"scenario_data\": {\"category\": \"Lifestyle\", \"subcategory\": \"Eating Outside\", \"new_monthly_amount\": \"2000.00\"}}\n\n"
        "If the input is ambiguous or missing parameters, return an empty JSON block {}."
    )

    try:
        completion = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": message}
            ],
            response_format={"type": "json_object"},
            temperature=0.0
        )
        data = json.loads(completion.choices[0].message.content)
        if not data.get("scenario_type") or not data.get("scenario_data"):
            return None
        return data
    except Exception as e:
        print(f"Error extracting parameters: {e}")
        return None
