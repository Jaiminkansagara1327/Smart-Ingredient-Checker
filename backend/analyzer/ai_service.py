"""
ai_service.py — Main entry point for analyzing a product's ingredient list.

Interview summary (how this file works):
1. Check if the user's text actually looks like food ingredients (_detect_ingredients).
2. Try Google Gemini first (or OpenAI if chosen in settings). If one fails, try the other.
3. If no AI API key is available, fall back to our rule-based analyzer (_analyze_with_rules).
4. Combine the explanation with our math-based IngredientScorer (0-10 score + NOVA 1-4).
"""
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

from foodview_api.additives_data import ADDITIVES_DATA

from .additive_service import ADDITIVES_DB, identify_additives
from .ingredient_scorer import IngredientScorer

logger = logging.getLogger("analyzer")

# Check which AI SDKs are installed so the app never crashes if one is missing
try:
    from openai import OpenAI
    OPENAI_AVAILABLE = True
except ImportError:
    OPENAI_AVAILABLE = False

try:
    from google import genai
    from google.genai import types
    GEMINI_AVAILABLE = True
except ImportError:
    GEMINI_AVAILABLE = False

# Keywords used for traffic-light risk badges (red / yellow / green)
HIGH_CONCERN_TERMS = ('artificial', 'refined', 'hydrogenated', 'high fructose', 'msg', 'tartrazine', 'aspartame')
MODERATE_CONCERN_TERMS = ('sugar', 'salt', 'preservative', 'color', 'flavor', 'modified', 'gum', 'emulsifier')

SUGAR_TERMS = ('sugar', 'glucose', 'fructose', 'syrup', 'sweetener', 'sucrose', 'maltose')
REFINED_TERMS = ('refined', 'maida', 'starch', 'corn starch', 'modified starch')
COLOR_TERMS = ('color', 'colour', 'tartrazine', 'sunset yellow', 'carmoisine')
PRESERVATIVE_TERMS = ('preservative', 'sodium benzoate', 'potassium sorbate', 'citric acid', 'acetic acid')
FLAVOR_TERMS = ('artificial flavor', 'artificial flavour', 'nature identical', 'flavouring')

# Common multi-language markers printed on Indian export packs (German / French)
SECONDARY_LANGUAGE_MARKERS = (
    r'\bzutaten\b', r'\bzutaten:', r'\butaten:',
    r'\bingrédients:', r'\bngrédients:', r'\bingredients\s+:',
    r'\bhuile végétale\b', r'\bhuile vegetale\b',
    r'\bpflanzenoel\b', r'\bhergestellt\b', r"produit de l'inde",
)


def classify_risk(ingredient_name: str) -> str:
    """Return red/yellow/green risk badge based on ingredient keywords."""
    lower = ingredient_name.lower()
    for term in HIGH_CONCERN_TERMS:
        if term in lower:
            return "🔴"
    for term in MODERATE_CONCERN_TERMS:
        if term in lower:
            return "🟡"
    return "🟢"


def build_ai_prompt(ingredient_text: str) -> str:
    """Prompt sent to Gemini or OpenAI asking for a structured JSON breakdown."""
    return f"""You are a food safety expert providing honest, comprehensive ingredient analysis. Be direct and specific about health impacts.

Ingredient List (may be in any language):
{ingredient_text}

MANDATORY INSTRUCTION: If the ingredients or product information above are not in English, you MUST translate them accurately into English before performing the analysis. Every single field in your response (product name, category, verdict, suitability, role, explanation, ingredients array, and flags) MUST be in English.

Provide a JSON response with the following structure:
{{
    "product": {{
        "name": "Guessed Product Name",
        "category": "Food Category",
        "food_type": "Solid | Liquid | Semi-solid"
    }},
    "verdict": "Clear, honest summary (1-2 sentences)",
    "suitability": {{
        "goodFor": "Who is this good for?",
        "cautionFor": "Who should be careful?",
        "avoidFor": "Who should avoid this?"
    }},
    "ingredient_details": [
        {{
            "name": "Ingredient Name",
            "role": "Role",
            "explanation": "Provide a comprehensive, balanced layman's explanation."
        }}
    ],
    "ingredients": ["Flattened list of ingredients."],
    "flags": [
        {{"icon": "⚠️", "text": "Flag content"}}
    ]
}}
"""


class IngredientAnalyzer:
    """Handles AI calls (Gemini/OpenAI) and rule-based fallback analysis."""

    def __init__(self):
        self.openai_client = None
        self.gemini_client = None
        self.scorer = IngredientScorer()
        self.provider = os.getenv('AI_PROVIDER', 'auto').lower()

        if OPENAI_AVAILABLE and os.getenv('OPENAI_API_KEY'):
            try:
                self.openai_client = OpenAI(api_key=os.getenv('OPENAI_API_KEY'))
            except Exception as exc:
                logger.warning("Could not initialize OpenAI client: %s", exc)

        if GEMINI_AVAILABLE and os.getenv('GEMINI_API_KEY'):
            try:
                self.gemini_client = genai.Client(api_key=os.getenv('GEMINI_API_KEY'))
            except Exception as exc:
                logger.warning("Could not initialize Gemini client: %s", exc)

    def analyze_ingredients(
        self,
        ingredient_text: str,
        confidence: float,
        macros: Dict = None,
        food_type: str = 'Solid',
        user_goal: str = 'Regular',
        ai_provider: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Pick which AI provider to try first, try fallback if it fails,
        and use rule-based analysis if neither AI is available.
        """
        selected = ai_provider.lower() if ai_provider in ('openai', 'gemini', 'auto') else self.provider

        if selected == 'gemini':
            providers_to_try = [self._try_gemini, self._try_openai]
        elif selected == 'openai':
            providers_to_try = [self._try_openai, self._try_gemini]
        elif self.gemini_client:
            providers_to_try = [self._try_gemini, self._try_openai]
        else:
            providers_to_try = [self._try_openai, self._try_gemini]

        for run_ai in providers_to_try:
            result = run_ai(ingredient_text, confidence, macros, food_type, user_goal)
            if result is not None:
                return result

        # Guaranteed fallback: works even with zero API keys or internet
        return self._analyze_with_rules(ingredient_text, confidence, macros, food_type, user_goal)

    def _try_openai(self, ingredient_text, confidence, macros, food_type, user_goal):
        if not self.openai_client:
            return None
        try:
            prompt = build_ai_prompt(ingredient_text)
            response = self.openai_client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {
                        "role": "system",
                        "content": "You are a food safety expert. Translate non-English ingredients to English first and respond strictly in JSON.",
                    },
                    {"role": "user", "content": prompt},
                ],
                response_format={"type": "json_object"},
                temperature=0.3,
            )
            parsed = json.loads(response.choices[0].message.content)
            result = self._build_ai_response(
                parsed, ingredient_text, confidence, macros, food_type, user_goal, 'ai+scientific_scorer'
            )
            result['ai_provider'] = 'openai'
            return result
        except Exception as exc:
            logger.warning("OpenAI analysis failed, trying fallback: %s", exc)
            return None

    def _try_gemini(self, ingredient_text, confidence, macros, food_type, user_goal):
        if not self.gemini_client:
            return None
        try:
            prompt = build_ai_prompt(ingredient_text)
            response = self.gemini_client.models.generate_content(
                model='gemini-2.5-flash',
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.3,
                    response_mime_type="application/json",
                ),
            )
            parsed = json.loads(response.text)
            result = self._build_ai_response(
                parsed, ingredient_text, confidence, macros, food_type, user_goal, 'gemini+scientific_scorer'
            )
            result['ai_provider'] = 'gemini'
            return result
        except Exception as exc:
            logger.warning("Gemini analysis failed, trying fallback: %s", exc)
            return None

    def _build_ai_response(
        self,
        ai_json: Dict[str, Any],
        ingredient_text: str,
        confidence: float,
        macros: Dict,
        food_type: str,
        user_goal: str,
        method_label: str,
    ) -> Dict[str, Any]:
        """Combine the LLM's readable text with our deterministic math score."""
        ingredients_list = ai_json.get('ingredients')
        if not ingredients_list:
            ingredients_list = self._extract_ingredients_from_text(ingredient_text)

        # Keep user's food_type if they chose Liquid/Semi-solid; otherwise trust AI guess
        ai_food_type = ai_json.get('product', {}).get('food_type', 'Solid')
        final_food_type = food_type if food_type != 'Solid' else ai_food_type

        score_data = self.scorer.calculate_score(ingredients_list, macros, final_food_type, user_goal)

        breakdown = []
        ai_details = ai_json.get('ingredient_details', [])
        if ai_details:
            for item in ai_details:
                name = item.get('name', 'Unknown')
                breakdown.append({
                    "name": name,
                    "role": item.get('role', 'Ingredient'),
                    "risk": classify_risk(name),
                    "description": item.get('explanation') or self._describe_ingredient(name, "Ingredient"),
                })
        else:
            for ing in ingredients_list:
                role = self._classify_role(ing.lower())
                breakdown.append({
                    "name": ing,
                    "role": role,
                    "risk": classify_risk(ing),
                    "description": self._describe_ingredient(ing, role),
                })

        text_lower = ingredient_text.lower()
        nova_group = score_data['nova_group']
        avoid_for = ai_json.get('suitability', {}).get('avoidFor', '')
        has_additives = any(self.scorer.ADDITIVE_CONCERNS.get(ing.lower()) for ing in ingredients_list)

        return {
            'success': True,
            'confidence': confidence,
            'method': method_label,
            'score': score_data['score'],
            'nova_group': nova_group,
            'allergens': score_data.get('allergens', []),
            'food_type': final_food_type,
            'details': score_data.get('details', {}),
            'overview': {
                "processing_level": self._processing_label(nova_group),
                "ingredient_count": len(ingredients_list),
                "additives_present": "Yes" if has_additives else "No",
            },
            'frequency_verdict': ai_json.get('verdict', ''),
            'key_signals': {
                "added_sugar": "Yes" if any(s in text_lower for s in self.scorer.ADDED_SUGARS) else "No",
                "refined_flour_starch": "Yes" if any(r in text_lower for r in self.scorer.REFINED_CARBS) else "No",
                "artificial_colors": "Yes" if "color" in text_lower or "colour" in text_lower else "No",
                "preservatives": "Yes" if "preservative" in text_lower else "No",
                "artificial_flavors": "Yes" if "flavor" in text_lower or "flavour" in text_lower else "No",
            },
            'ingredient_breakdown': breakdown,
            'limit_groups': [avoid_for] if avoid_for else [],
            'bottom_line': ai_json.get('verdict', ''),
            'transparency_note': "AI-assisted analysis. Always verify with actual packaging.",
            'product': ai_json.get('product', {}),
            'ingredients': ingredients_list,
            'score_breakdown': score_data['score_breakdown'],
        }

    def _analyze_with_rules(
        self,
        ingredient_text: str,
        confidence: float,
        macros: Dict,
        food_type: str,
        user_goal: str,
    ) -> Dict[str, Any]:
        """Offline/no-API fallback: parses text, scores it, and explains ingredients using lookup tables."""
        ingredients_list = self._extract_ingredients_from_text(ingredient_text)

        # Guess Liquid/Semi-solid from the first ingredient when food_type is default Solid
        if food_type == 'Solid' and ingredients_list:
            first_ing = ingredients_list[0].lower()
            if any(w in first_ing for w in ('water', 'milk', 'juice', 'puree', 'coffee', 'tea', 'beverage')):
                food_type = 'Liquid'
            elif any(w in first_ing for w in ('cream', 'oil', 'butter', 'cheese', 'yogurt', 'spread')):
                food_type = 'Semi-solid'

        score_data = self.scorer.calculate_score(ingredients_list, macros, food_type, user_goal)
        score = score_data['score']
        nova_group = score_data['nova_group']

        text_lower = ingredient_text.lower()
        additives = identify_additives(text_lower)
        processing_level = self._processing_label(nova_group)

        if score < 3.0 or nova_group == 4:
            frequency_verdict = "❌ Not suitable for daily consumption"
            bottom_advice = "Not recommended for regular consumption."
        elif score < 6.0 or nova_group == 3:
            frequency_verdict = "⚠️ Okay occasionally"
            bottom_advice = "It's okay occasionally, but not a good everyday habit."
        else:
            frequency_verdict = "✅ Fine for regular use"
            bottom_advice = "Suitable for regular use based on ingredients."

        has_sugar = any(s in text_lower for s in SUGAR_TERMS)
        has_refined = any(r in text_lower for r in REFINED_TERMS)
        has_colors = any(c in text_lower for c in COLOR_TERMS)
        preservative_count = sum(1 for p in PRESERVATIVE_TERMS if p in text_lower)
        has_flavors = any(f in text_lower for f in FLAVOR_TERMS)

        breakdown = []
        for ing in ingredients_list:
            role = self._classify_role(ing.lower())
            breakdown.append({
                "name": ing,
                "role": role,
                "risk": classify_risk(ing),
                "description": self._describe_ingredient(ing, role),
            })

        limit_groups = []
        if has_sugar or nova_group >= 3:
            limit_groups.append("Children")
        if has_sugar:
            limit_groups.append("Diabetics")
        if nova_group == 4 or score < 4.0:
            limit_groups.append("People eating packaged food daily")

        return {
            'success': True,
            'confidence': confidence,
            'method': 'factual_analysis',
            'score': score,
            'nova_group': nova_group,
            'allergens': score_data.get("allergens", []),
            'details': score_data.get('details', {}),
            'score_breakdown': score_data.get('score_breakdown', []),
            'overview': {
                "processing_level": processing_level,
                "ingredient_count": len(ingredients_list),
                "additives_present": "Yes" if additives else "No",
            },
            'frequency_verdict': frequency_verdict,
            'key_signals': {
                "added_sugar": "Yes" if has_sugar else "No",
                "refined_flour_starch": "Yes" if has_refined else "No",
                "artificial_colors": "Yes" if has_colors else "No",
                "preservatives": f"Yes ({preservative_count})" if preservative_count > 0 else "No",
                "artificial_flavors": "Yes" if has_flavors else "No",
            },
            'ingredient_breakdown': breakdown,
            'limit_groups': limit_groups,
            'bottom_line': f"This is a {processing_level.lower()} packaged food. {bottom_advice}",
            'transparency_note': "Analysis is based only on the ingredient list, not quantities or manufacturing quality.",
            'product': {
                'name': 'Analyzed Product',
                'brand': 'Unknown',
                'category': 'Packaged Food',
                'nova_group': nova_group,
                'food_type': food_type,
            },
            'ingredients': ingredients_list,
            'verdict': frequency_verdict,
            'food_type': food_type,
        }

    @staticmethod
    def _processing_label(nova_group: int) -> str:
        if nova_group == 4:
            return "Highly processed"
        if nova_group == 3:
            return "Moderately processed"
        return "Minimally processed"

    @staticmethod
    def _describe_ingredient(ing_raw: str, role: str = "Ingredient") -> str:
        """
        Generate an ingredient-specific layman description dynamically without
        hardcoding a giant dictionary:
        1. Look up in our existing additive databases (ADDITIVES_DB / ADDITIVES_DATA).
        2. Match by ingredient category (whole grain, sugar, oil, sodium, spice, additive code).
        3. Fall back to a description tailored with the ingredient's own name and role.
        """
        name = ing_raw.strip()
        lower = name.lower()
        title = name.title()

        # Normalize INS codes like "ins 621" -> "e621" so they match ADDITIVES_DB
        normalized_code = re.sub(r'\bins\s*(\d{3,4}[a-z]?)\b', r'e\1', lower)

        # 1. Check ADDITIVES_DB (from additive_service.py)
        for code, info in ADDITIVES_DB.items():
            if code in normalized_code or info['name'].lower() in lower:
                return f"{info['name']} ({info['risk']}): {info['description']}"

        # 2. Check ADDITIVES_DATA (from additives_data.py)
        for entry in ADDITIVES_DATA:
            tokens = [t.strip() for t in re.split(r'[/()]', entry['name'].lower()) if len(t.strip()) >= 4]
            if any(re.search(rf'\b{re.escape(tok)}\b', lower) for tok in tokens):
                return entry['description']

        # 3. Dynamic category explanations
        if lower == 'water':
            return "Water is the primary liquid base and solvent in this product; zero calories and completely safe."
        if 'whole wheat' in lower or 'whole grain' in lower or 'oats' in lower or 'atta' in lower:
            return f"{title} retains natural dietary fiber and micronutrients, digesting more slowly than refined flour."
        if any(x in lower for x in ('maida', 'refined wheat', 'corn starch', 'starch', 'flour')):
            return f"{title} is a carbohydrate flour/starch base; refined forms digest quickly and can raise blood sugar."
        if any(x in lower for x in ('sugar', 'sucrose', 'glucose', 'syrup', 'fructose', 'maltose', 'dextrose')):
            return f"{title} is an added sweetener for taste and quick energy; high daily sugar intake increases metabolic risk."
        if 'palm' in lower:
            return f"{title} is a shelf-stable vegetable fat high in saturated fat, which can raise LDL cholesterol when eaten often."
        if 'hydrogenated' in lower:
            return f"{title} is chemically hardened fat that may contain trans fats, which negatively affect heart health."
        if any(x in lower for x in ('oil', 'fat', 'butter', 'ghee')):
            return f"{title} supplies dietary fat for texture, flavor, and energy; check total saturated fat on the label."
        if any(x in lower for x in ('milk', 'whey', 'cheese', 'cream', 'dairy')):
            return f"{title} is a dairy ingredient adding protein, calcium, and richness; avoid if lactose intolerant or milk-allergic."
        if 'baking soda' in lower or 'ins 500' in lower or 'raising' in lower:
            return f"{title} is a leavening agent that helps dough or batter rise while contributing a small amount of sodium."
        if 'salt' in lower or 'sodium' in lower:
            return f"{title} is a sodium-based seasoning and preservative; keep daily sodium intake moderate."
        if any(x in lower for x in ('turmeric', 'ginger', 'garlic', 'cumin', 'pepper', 'chilli', 'coriander', 'spice', 'herb', 'masala')):
            return f"{title} is a natural culinary spice or herb added for flavor, aroma, and trace antioxidants."
        if re.search(r'\b(ins|e)\s*-?\s*\d{3,4}[a-z]?\b', lower):
            return f"{name.upper()} is a regulated food additive code used for texture, color, or shelf stability; best kept moderate."
        if any(x in lower for x in ('preservative', 'antioxidant')):
            return f"{title} helps prevent spoilage and oxidation so packaged food lasts longer."
        if any(x in lower for x in ('color', 'colour', 'flavor', 'flavour', 'emulsifier', 'stabilizer', 'thickener')):
            return f"{title} is used to maintain uniform taste, texture, or visual appearance."

        # 4. Tailored fallback using the ingredient's own name + detected role
        role_messages = {
            "Base": f"{title} serves as a core base ingredient providing bulk and structure.",
            "Fat": f"{title} adds fat for texture and mouthfeel.",
            "Sweetener": f"{title} contributes sweetness to the recipe.",
            "Seasoning": f"{title} enhances savory flavor.",
            "Preservative": f"{title} slows spoilage to extend shelf life.",
            "Color": f"{title} standardizes the product's visual color.",
            "Flavor": f"{title} adds flavor consistency.",
            "Emulsifier": f"{title} keeps oil and water evenly blended.",
            "Stabilizer": f"{title} maintains thickness and smooth texture.",
        }
        return role_messages.get(role, f"{title} is a food ingredient included for flavor, nutrition, or texture balance.")

    @staticmethod
    def _classify_role(ing_lower: str) -> str:
        if any(s in ing_lower for s in ('wheat', 'rice', 'oat', 'potato', 'corn')):
            return "Base"
        if any(s in ing_lower for s in ('oil', 'fat', 'ghee', 'butter')):
            return "Fat"
        if any(s in ing_lower for s in SUGAR_TERMS):
            return "Sweetener"
        if any(s in ing_lower for s in ('salt', 'sodium')):
            return "Seasoning"
        if any(s in ing_lower for s in PRESERVATIVE_TERMS):
            return "Preservative"
        if any(s in ing_lower for s in COLOR_TERMS):
            return "Color"
        if any(s in ing_lower for s in FLAVOR_TERMS):
            return "Flavor"
        if 'emulsifier' in ing_lower:
            return "Emulsifier"
        if 'stabilizer' in ing_lower or 'thickener' in ing_lower:
            return "Stabilizer"
        return "Ingredient"

    def _extract_ingredients_from_text(self, text: str) -> List[str]:
        """Split a raw ingredient label into clean, unique ingredient strings."""
        if not text:
            return []

        text = text.lower().replace('\r\n', '\n').replace('\r', '\n')

        # Stop before trailing foreign-language translations on Indian export labels
        cut_at = len(text)
        for marker in SECONDARY_LANGUAGE_MARKERS:
            match = re.search(marker, text)
            if match and 30 < match.start() < cut_at:
                cut_at = match.start()
        text = text[:cut_at]

        # Remove leading "Ingredients:" or "Contains:"
        for prefix in ('ingredients:', 'contains:', 'ingredients', 'contains'):
            if text.startswith(prefix):
                text = text[len(prefix):].lstrip(' :-\t\n')
                break

        raw_tokens = re.split(r'[,;\n|•·—&]|\s+and\s+|\s+contains\s+', text)

        cleaned_list = []
        seen = set()
        for raw in raw_tokens:
            clean = re.sub(r'[()\[\]{}*•·—]', '', raw).strip()
            if len(clean) < 2 or clean in {'and', '&', 'contains', 'contains 2% or less', 'less than 2%'}:
                continue
            clean = re.sub(r'^\d+(\.\d+)?%?\s*', '', clean).strip()
            clean = re.sub(r'^(contains|added|natural|artificial|permitted|organic)\s+', '', clean)
            if 1 < len(clean) <= 60 and clean not in seen:
                cleaned_list.append(clean)
                seen.add(clean)

        return cleaned_list


def _detect_ingredients(text: str) -> bool:
    """Quick sanity check: returns True if the text looks like an ingredient list."""
    if not text or len(text.strip()) < 3:
        return False

    keywords = (
        'ingredient', 'contains', 'wheat', 'flour', 'sugar', 'salt',
        'oil', 'water', 'milk', 'egg', 'soy', 'preservative',
        'oats', 'quinoa', 'rice', 'almond', 'walnut', 'turmeric',
        'cinnamon', 'ginger', 'garlic', 'moringa', 'spirulina',
        'amla', 'licorice', 'cacao', 'honey', 'lemon', 'tomato',
    )
    text_lower = text.lower()
    has_keyword = any(kw in text_lower for kw in keywords)
    return has_keyword or text_lower.count(',') >= 2 or text_lower.count('\n') >= 2


_analyzer_instance: Optional[IngredientAnalyzer] = None


def _get_analyzer() -> IngredientAnalyzer:
    global _analyzer_instance
    if _analyzer_instance is None:
        _analyzer_instance = IngredientAnalyzer()
    return _analyzer_instance


def analyze_product_from_text(
    text: str,
    macros: Dict = None,
    food_type: str = 'Solid',
    user_goal: str = 'Regular',
    ai_provider: Optional[str] = None,
) -> Dict[str, Any]:
    """Main entry point called by views and Celery tasks."""
    if not _detect_ingredients(text):
        return {
            'success': False,
            'error': 'NO_INGREDIENTS_DETECTED',
            'message': 'The text provided does not appear to be a valid ingredient list.',
            'suggestions': [
                'Please enter a comma-separated list of ingredients',
                'Ensure you are entering food ingredients, not random text',
            ],
            'confidence': 0.0,
        }

    analysis = _get_analyzer().analyze_ingredients(
        text, 100.0, macros, food_type, user_goal, ai_provider=ai_provider
    )
    analysis['raw_ingredients'] = text
    return analysis
