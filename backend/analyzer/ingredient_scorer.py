"""
Scientific food scoring engine (0-10 score + NOVA group 1-4).

How it works (easy to explain):
1. Normalize nutrition values to per-100g (or per-100ml for liquids).
2. Calculate penalties for calories, sugar, sodium, saturated fat, processing, and additives,
   weighted by the user's dietary goal (e.g., Diabetic penalizes sugar more; Heart Health penalizes sodium/fat).
3. Calculate benefits for protein quality and fiber.
4. Combine using: raw_score = (1 + benefits) / (1 + penalties * 3.5), scaled to 0-10.
5. If nutrition numbers are missing, estimate using ingredient position and NOVA group caps.
"""
import re
from typing import Any, Dict, List, Optional, Tuple


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _normalize_macros(macros: Optional[Dict[str, Any]]) -> Dict[str, float]:
    """Convert either flat macro dicts or DB `{"rows": [...]}` nutrition dicts into flat per-100g values."""
    if not macros or not isinstance(macros, dict):
        return {}

    rows = macros.get("rows")
    if isinstance(rows, list):
        if not rows:
            return {}
        label_map = {
            "energy": "energy_kcal",
            "protein": "proteins",
            "total sugars": "sugars",
            "sugars": "sugars",
            "total fat": "fat",
            "saturated fat": "saturated_fat",
            "dietary fiber": "fiber",
            "fiber": "fiber",
            "salt": "salt",
            "sodium": "sodium",
        }
        flat: Dict[str, float] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            key = label_map.get(str(row.get("label", "")).strip().lower())
            if not key:
                continue
            val = _to_float(row.get("value"), 0.0)
            unit = str(row.get("unit", "")).strip().lower()
            if key == "energy_kcal" and unit == "kj" and "energy_kcal" not in flat:
                flat["energy_kcal"] = val / 4.184
            elif key == "sodium" and unit == "g":
                flat["sodium"] = val * 1000.0
            else:
                flat[key] = val
        return flat

    return {
        k: _to_float(v, 0.0)
        for k, v in macros.items()
        if isinstance(v, (int, float, str)) and v != ""
    }


class IngredientScorer:
    """Computes a 0-10 health score, NOVA classification (1-4), allergens, and explanation notes."""

    ADDED_SUGARS = {
        'sugar', 'sucrose', 'high fructose corn syrup', 'hfcs', 'corn syrup',
        'cane sugar', 'brown sugar', 'dextrose', 'maltodextrin', 'glucose',
        'fructose', 'invert sugar', 'syrup', 'molasses', 'honey', 'agave',
        'coconut sugar', 'caramel', 'maltose', 'treacle', 'golden syrup',
    }
    UNHEALTHY_FATS = {
        'palm oil', 'palm kernel oil', 'shortening', 'margarine',
        'hydrogenated', 'partially hydrogenated', 'vegetable fat', 'vanaspati',
        'dalda', 'interesterified', 'cottonseed oil', 'corn oil', 'soybean oil',
    }
    REFINED_CARBS = {
        'maida', 'refined wheat flour', 'white flour', 'refined flour', 'corn starch',
        'tapioca starch', 'potato starch', 'starch', 'maltodextrin',
    }
    SODIUM_SOURCES = {
        'salt', 'sodium', 'monosodium', 'baking soda', 'baking powder',
        'disodium', 'trisodium', 'nitrite', 'nitrate', 'brine',
    }
    WHOLE_FOODS = {
        'oats', 'quinoa', 'barley', 'rice', 'wheat', 'corn', 'millet', 'sorghum',
        'almonds', 'walnuts', 'cashews', 'peanuts', 'seeds', 'nuts',
        'milk', 'yogurt', 'curd', 'cheese', 'paneer', 'butter', 'ghee',
        'fruit', 'berry', 'apple', 'banana', 'mango', 'tomato',
        'vegetable', 'spinach', 'carrot', 'pea', 'bean', 'lentil', 'dal', 'gram',
        'chicken', 'egg', 'fish', 'meat',
        'cocoa', 'cacao', 'coffee', 'tea', 'water', 'spices', 'herbs',
    }
    ALLERGENS = {
        'Milk': ['milk', 'casein', 'whey', 'cheese', 'butter', 'paneer'],
        'Gluten': ['wheat', 'gluten', 'barley', 'rye', 'maida'],
        'Nuts': ['almond', 'cashew', 'walnut', 'peanut', 'nuts'],
        'Soy': ['soy', 'soya', 'soybean'],
        'Eggs': ['egg', 'albumin'],
        'Shellfish': ['shrimp', 'prawn', 'crab', 'lobster', 'shellfish'],
    }
    ADDITIVE_CONCERNS = {
        'aspartame': 9, 'acesulfame': 8, 'saccharin': 8, 'sucralose': 7,
        'bha': 9, 'bht': 9, 'tbhq': 8, 'sodium benzoate': 7, 'potassium benzoate': 7,
        'nitrite': 10, 'nitrate': 9, 'bromate': 10, 'propyl gallate': 8,
        'tartrazine': 8, 'sunset yellow': 8, 'allura red': 8, 'brilliant blue': 7,
        'msg': 6, 'monosodium glutamate': 6, 'artificial color': 7, 'artificial flavor': 6,
        'carrageenan': 6,
        'gum': 3, 'lecithin': 2, 'phosphate': 4, 'sorbate': 3,
        'benzoate': 5, 'sulfite': 5, 'sulphite': 5, 'dextrin': 3,
        'maltodextrin': 4, 'modified starch': 4, 'yeast extract': 4,
        'flavor enhancer': 5, 'emulsifier': 3, 'stabilizer': 3,
        'thickener': 2, 'acidity regulator': 1, 'anticaking': 2,
        'preservative': 5, 'artificial': 5, 'synthetic': 5,
        'nature identical': 4,
    }
    ULTRA_PROCESSED_INDICATORS = [
        'high fructose corn syrup', 'hydrogenated', 'hydrolysed',
        'isolate', 'modified', 'artificial', 'ester', 'fractionated',
        'bleached', 'refined', 'reconstituted', 'flavoring', 'flavouring',
    ]

    # Penalty weights sum to 1.0 per goal; *_exp tunes how harshly high values are penalized
    GOAL_CONFIGS = {
        'Regular':      {'We': 0.1500, 'Ws': 0.2000, 'Wna': 0.1500, 'Wsf': 0.1500, 'Wp2': 0.2000, 'Wa': 0.1500, 'Wp': 0.15, 'Wf': 0.15, 'sugar_limit': 50, 'Ws_exp': 1.0, 'Wna_exp': 1.0, 'Wsf_exp': 1.0, 'We_exp': 1.0},
        'Weight Loss':  {'We': 0.3182, 'Ws': 0.3182, 'Wna': 0.0909, 'Wsf': 0.0909, 'Wp2': 0.1364, 'Wa': 0.0454, 'Wp': 0.10, 'Wf': 0.30, 'sugar_limit': 25, 'Ws_exp': 1.2, 'Wna_exp': 1.0, 'Wsf_exp': 1.0, 'We_exp': 1.2},
        'Weight Gain':  {'We': 0.0769, 'Ws': 0.2308, 'Wna': 0.1538, 'Wsf': 0.1538, 'Wp2': 0.2308, 'Wa': 0.1539, 'Wp': 0.50, 'Wf': 0.10, 'sugar_limit': 50, 'Ws_exp': 1.0, 'Wna_exp': 1.0, 'Wsf_exp': 1.0, 'We_exp': 1.0},
        'Diabetic':     {'We': 0.1364, 'Ws': 0.5455, 'Wna': 0.0909, 'Wsf': 0.0909, 'Wp2': 0.0909, 'Wa': 0.0454, 'Wp': 0.10, 'Wf': 0.15, 'sugar_limit': 20, 'Ws_exp': 1.5, 'Wna_exp': 1.0, 'Wsf_exp': 1.0, 'We_exp': 1.0},
        'Heart Health': {'We': 0.0833, 'Ws': 0.0833, 'Wna': 0.3750, 'Wsf': 0.3333, 'Wp2': 0.0833, 'Wa': 0.0418, 'Wp': 0.10, 'Wf': 0.10, 'sugar_limit': 50, 'Ws_exp': 1.0, 'Wna_exp': 1.5, 'Wsf_exp': 1.5, 'We_exp': 1.0},
        'Gym':          {'We': 0.1538, 'Ws': 0.1538, 'Wna': 0.1538, 'Wsf': 0.1538, 'Wp2': 0.2308, 'Wa': 0.1540, 'Wp': 0.70, 'Wf': 0.10, 'sugar_limit': 50, 'Ws_exp': 1.0, 'Wna_exp': 1.0, 'Wsf_exp': 1.0, 'We_exp': 1.0},
    }

    BASE_KCAL = 2000.0
    BASE_SAT_FAT = 20.0
    BASE_PROTEIN = 50.0
    BASE_FIBER = 25.0

    def calculate_score(
        self,
        ingredients_list: List[str],
        macros: Dict[str, Any] = None,
        food_type: str = 'Solid',
        user_goal: str = 'Regular',
    ) -> Dict[str, Any]:
        """Compute score from nutrition facts when present, otherwise use ingredient-list fallback."""
        if not ingredients_list:
            return {
                'score': 0.0,
                'score_breakdown': [],
                'nova_group': 4,
                'allergens': [],
                'details': {},
            }

        clean_macros = _normalize_macros(macros)
        if not clean_macros:
            return self._score_without_macros(ingredients_list, food_type, user_goal)

        config = self.GOAL_CONFIGS.get(user_goal, self.GOAL_CONFIGS['Regular'])
        notes = []
        food_type = self._reclassify_dairy_desserts(
            ingredients_list, (food_type or 'Solid').capitalize(), notes
        )

        # Step 1: Clamp nutrition values to realistic per-100g limits
        kcal, sugar, sodium, sat_fat, tot_fat, protein, fiber = self._clamp_macros(clean_macros)

        # Step 2: Convert macros into dimensionless risk ratios
        energy_risk = (((kcal / self.BASE_KCAL) ** 1.3) * 4) ** config['We_exp']
        sugar_risk = ((sugar / config['sugar_limit']) ** 1.5) ** config['Ws_exp']
        sodium_risk = ((sodium / 1000.0) ** 1.5) ** config['Wna_exp']
        sat_fat_risk = ((sat_fat / self.BASE_SAT_FAT) ** 1.5) ** config['Wsf_exp']

        # Step 3: Adjust risks for liquids (faster sugar absorption) and semi-solids (fat quality)
        sugar_risk, sat_fat_risk, liquid_penalty = self._apply_matrix_adjustments(
            food_type, ingredients_list, sugar, sugar_risk, sat_fat, tot_fat, sat_fat_risk, notes
        )

        # Step 4: Add NOVA processing, additive toxicity, and refined-carb glycemic penalties
        nova_group, proc_notes = self._determine_nova(ingredients_list)
        notes.extend(proc_notes)
        processing_factor = {1: 0.0, 2: 0.2, 3: 0.6, 4: 1.0}.get(nova_group, 1.0)

        additive_risk, add_notes = self._calculate_additive_risk(ingredients_list)
        notes.extend(add_notes)

        refined_carb_penalty = self._refined_carb_penalty(ingredients_list, kcal, config, notes)

        # Step 5: Compute benefits (protein quality + dietary fiber)
        protein_density, fiber_density = self._compute_benefits(ingredients_list, protein, fiber)

        total_penalties = (
            config['We'] * energy_risk
            + config['Ws'] * sugar_risk
            + config['Wna'] * sodium_risk
            + config['Wsf'] * sat_fat_risk
            + config['Wp2'] * processing_factor
            + config['Wa'] * additive_risk
            + liquid_penalty
            + refined_carb_penalty
        )
        total_benefits = config['Wp'] * protein_density + config['Wf'] * fiber_density

        # Step 6: Combine into a 0-10 score with a whole-food floor
        raw_score = (1.0 + total_benefits) / (1.0 + total_penalties * 3.5)
        display_score = max(0.0, min(1.0, raw_score)) * 10.0
        display_score = round(self._apply_whole_food_floor(display_score, ingredients_list, nova_group), 1)
        notes.append({'description': f"Scored optimized for: {user_goal} ({food_type})", 'points': 0})

        return {
            'score': display_score,
            'score_breakdown': notes,
            'nova_group': nova_group,
            'allergens': self._detect_allergens(ingredients_list),
            'details': {
                'raw_penalties': total_penalties,
                'raw_benefits': total_benefits,
                'goal_used': user_goal,
                'type_used': food_type,
            },
        }

    def _clamp_macros(self, macros: Dict[str, float]) -> Tuple[float, ...]:
        kcal = min(1000.0, max(0.0, macros.get('energy_kcal', 0.0)))
        sugar = min(100.0, max(0.0, macros.get('sugars', 0.0)))
        sodium = max(0.0, macros.get('sodium', 0.0))
        if sodium < 10 and macros.get('salt', 0.0) > 0:
            sodium = macros['salt'] * 400.0
        sodium = min(10000.0, sodium)
        sat_fat = min(100.0, max(0.0, macros.get('saturated_fat', 0.0)))
        tot_fat = min(100.0, max(0.0, macros.get('fat', sat_fat)))
        protein = min(100.0, max(0.0, macros.get('proteins', 0.0)))
        fiber = min(100.0, max(0.0, macros.get('fiber', 0.0)))
        return kcal, sugar, sodium, sat_fat, tot_fat, protein, fiber

    @staticmethod
    def _reclassify_dairy_desserts(ingredients: List[str], food_type: str, notes: List[Dict]) -> str:
        if food_type == 'Liquid':
            joined = " ".join(ingredients).lower()
            if any(w in joined for w in ('cream', 'yogurt', 'custard', 'dessert', 'pudding', 'crème', 'oeufs')):
                notes.append({'description': "Matrix identified as dairy dessert (Reclassified from Liquid)", 'points': 0})
                return 'Semi-solid'
        return food_type

    def _apply_matrix_adjustments(
        self,
        food_type: str,
        ingredients: List[str],
        sugar: float,
        sugar_risk: float,
        sat_fat: float,
        tot_fat: float,
        sat_fat_risk: float,
        notes: List[Dict],
    ) -> Tuple[float, float, float]:
        liquid_penalty = 0.0
        if food_type == 'Liquid':
            sugar_risk *= 2.5
            notes.append({'description': "High volumetric sugar absorption penalty (2.5x)", 'points': 0})
            has_added_sugar = any(s in ing.lower() for ing in ingredients for s in self.ADDED_SUGARS)
            if sugar > 2.0 or has_added_sugar:
                liquid_penalty = 0.15
                notes.append({'description': "Sugar-sweetened beverage penalty", 'points': -1.5})
        elif food_type == 'Semi-solid' and tot_fat > 0:
            fat_quality_index = sat_fat / tot_fat
            if fat_quality_index > 0.5:
                sat_fat_risk = min(1.0, sat_fat_risk * 1.2)
                notes.append({'description': "Poor fat quality ratio", 'points': -1.0})
            elif fat_quality_index < 0.4:
                sat_fat_risk *= 0.9
                notes.append({'description': "Healthy fat ratio protected", 'points': 0.5})
        return sugar_risk, sat_fat_risk, liquid_penalty

    def _compute_benefits(self, ingredients: List[str], protein: float, fiber: float) -> Tuple[float, float]:
        # Benefit 1: Protein quality (high-quality dairy/egg/meat gets 1.0x; refined-flour base gets 0.5x)
        top_ingredients = [ing.lower() for ing in ingredients[:5]]
        hq_sources = ('whey', 'egg', 'meat', 'chicken', 'fish', 'milk', 'casein', 'soy isolate')

        has_hq_protein = False
        for ing in top_ingredients:
            if any(source in ing for source in hq_sources):
                has_hq_protein = True
                break

        has_refined_top = False
        for ing in top_ingredients[:2]:
            if any(carb in ing for carb in self.REFINED_CARBS):
                has_refined_top = True
                break

        if has_hq_protein:
            quality_factor = 1.0
        elif has_refined_top:
            quality_factor = 0.5
        else:
            quality_factor = 0.7

        if protein < 12.0:
            quality_factor *= 0.5

        protein_density = min(1.0, protein / self.BASE_PROTEIN) * quality_factor
        fiber_density = min(1.0, fiber / self.BASE_FIBER)
        return protein_density, fiber_density

    def _refined_carb_penalty(self, ingredients: List[str], kcal: float, config: Dict, notes: List[Dict]) -> float:
        has_refined_carbs = False
        for ing in ingredients[:3]:
            if any(carb in ing.lower() for carb in self.REFINED_CARBS):
                has_refined_carbs = True
                break
        if not has_refined_carbs:
            return 0.0
        carb_risk = ((kcal / self.BASE_KCAL) * 4) ** config.get('Ws_exp', 1.0)
        penalty = max(config['Ws'], config['We']) * carb_risk * 1.5
        if penalty > 0.05:
            notes.append({'description': "High glycemic index penalty (Refined carbs dominate)", 'points': 0})
        return penalty

    def _apply_whole_food_floor(self, display_score: float, ingredients: List[str], nova_group: int) -> float:
        # Whole foods like milk/oats/eggs shouldn't drop to ~0 just because of calorie density
        for ing in ingredients[:3]:
            if self._is_whole_food(ing):
                minimum_score = 4.0 if nova_group < 4 else 3.0
                return max(display_score, minimum_score)
        return display_score

    def _determine_nova(self, ingredients: List[str]) -> Tuple[int, List[Dict]]:
        has_industrial_markers = any(
            any(m in ing.lower() for m in self.ULTRA_PROCESSED_INDICATORS)
            or any(m in ing.lower() for m in self.ADDITIVE_CONCERNS)
            for ing in ingredients
        )
        if has_industrial_markers:
            return 4, [{'description': "Ultra-processed product", 'points': -1.5}]

        total = max(1, len(ingredients))
        culinary_set = self.ADDED_SUGARS | self.SODIUM_SOURCES | self.UNHEALTHY_FATS | {'oil', 'butter', 'starch', 'salt', 'sugar'}
        culinary_count = sum(1 for ing in ingredients if any(x in ing.lower() for x in culinary_set))

        if culinary_count == total:
            return 2, [{'description': "Culinary ingredient", 'points': 0}]
        if culinary_count > 0:
            return 3, [{'description': "Processed product", 'points': -0.5}]
        return 1, [{'description': "Minimally processed (NOVA 1)", 'points': 0}]

    def _calculate_additive_risk(self, ingredients: List[str]) -> Tuple[float, List[Dict]]:
        risk = 0.0
        notes = []
        for ing in ingredients:
            ing_lower = ing.lower()
            matched = False
            for additive, severity in self.ADDITIVE_CONCERNS.items():
                if additive in ing_lower:
                    risk += severity / 10.0
                    notes.append({'description': f"Toxic additive ({ing})", 'points': -severity / 10.0})
                    matched = True
                    break
            if not matched and ('ins ' in ing_lower or re.search(r'\be\d{3,4}', ing_lower)):
                risk += 0.5
                notes.append({'description': f"Unknown E-number ({ing})", 'points': -0.5})
        return min(1.0, risk), notes

    def _score_without_macros(self, ingredients: List[str], food_type: str, user_goal: str = 'Regular') -> Dict[str, Any]:
        """Fallback scoring when nutrition facts are absent, capped by NOVA group."""
        config = self.GOAL_CONFIGS.get(user_goal, self.GOAL_CONFIGS['Regular'])
        reg = self.GOAL_CONFIGS['Regular']
        notes = [{'description': "Warning: Missing exact macros. Score estimated from ingredient list.", 'points': 0}]

        nova_group, proc_notes = self._determine_nova(ingredients)
        notes.extend(proc_notes)

        sugar_mult = (config['Ws'] / reg['Ws']) ** config['Ws_exp']
        fat_mult = (config['Wsf'] / reg['Wsf']) ** config['Wsf_exp']
        energy_mult = (config['We'] / reg['We']) ** config['We_exp']
        sodium_mult = (config['Wna'] / reg['Wna']) ** config['Wna_exp']
        protein_mult = config['Wp'] / reg['Wp']

        if user_goal == 'Gym':
            protein_mult *= 0.5
            notes.append({'description': "Gym Score capped (Exact protein unverified)", 'points': 0})

        food_type = self._reclassify_dairy_desserts(ingredients, food_type, notes)

        total_penalties = 0.0
        total_benefits = 0.0
        for i, ing in enumerate(ingredients):
            ing_lower = ing.lower()
            if i < 5:
                if any(s in ing_lower for s in self.ADDED_SUGARS) and 'sugar free' not in ing_lower:
                    p = (0.3 if i == 0 else 0.2) * sugar_mult
                    total_penalties += p
                    notes.append({'description': f"High added sugar risk ({ing})", 'points': -p})
                if any(f in ing_lower for f in self.UNHEALTHY_FATS):
                    p = (0.3 if i == 0 else 0.2) * fat_mult
                    total_penalties += p
                    notes.append({'description': f"Unhealthy fat risk ({ing})", 'points': -p})
                if any(c in ing_lower for c in self.REFINED_CARBS):
                    p = (0.25 if i == 0 else 0.15) * max(sugar_mult, energy_mult)
                    total_penalties += p
                    notes.append({'description': f"Refined empty carbs ({ing})", 'points': -p})
                if any(na in ing_lower for na in self.SODIUM_SOURCES):
                    p = (0.25 if i < 3 else 0.1) * sodium_mult
                    total_penalties += p
                    notes.append({'description': f"High sodium priority ({ing})", 'points': -p})

            if self._is_whole_food(ing_lower) and protein_mult > 1.0:
                reward = 0.08 * protein_mult
                total_benefits += reward
                if i < 3:
                    notes.append({'description': f"Quality whole ingredient ({ing})", 'points': reward})

        add_risk, add_notes = self._calculate_additive_risk(ingredients)
        total_penalties += add_risk * 1.5
        notes.extend(add_notes)

        processing_factor = {1: 0.0, 2: 0.2, 3: 0.6, 4: 1.0}.get(nova_group, 1.0)
        nova_penalty = processing_factor * 0.3 * (config['Wp2'] / reg['Wp2'])
        total_penalties += nova_penalty
        if nova_penalty > 0:
            notes.append({'description': f"Processing penalty (NOVA {nova_group})", 'points': -nova_penalty})

        raw_score = (1.0 + total_benefits) / (1.0 + total_penalties * 2.5)
        display_score = max(0.08, min(1.0, raw_score)) * 10.0
        display_score = round(self._apply_whole_food_floor(display_score, ingredients, nova_group), 1)

        ceiling = {4: 5.5, 3: 7.5, 2: 9.0, 1: 10.0}.get(nova_group, 5.5)
        if display_score > ceiling:
            display_score = ceiling
            notes.append({'description': f"Score capped for NOVA {nova_group} (Macros unverified)", 'points': 0})

        if food_type == 'Liquid' and display_score < 7.0:
            display_score = round(max(0.0, display_score - 1.5), 1)

        notes.append({'description': f"Scored optimized for: {user_goal} ({food_type})", 'points': 0})

        return {
            'score': display_score,
            'score_breakdown': notes,
            'nova_group': nova_group,
            'allergens': self._detect_allergens(ingredients),
            'details': {
                'legacy_fallback': True,
                'goal_used': user_goal,
                'type_used': food_type,
            },
        }

    def _detect_allergens(self, ingredients: List[str]) -> List[str]:
        detected = []
        for allergen, keywords in self.ALLERGENS.items():
            if any(kw in ing.lower() for ing in ingredients for kw in keywords):
                detected.append(allergen)
        return detected

    def _is_whole_food(self, ingredient: str) -> bool:
        if any(x in ingredient for x in ('artificial', 'flavor', 'flavour', 'synthetic')):
            return False
        return any(re.search(rf'\b{re.escape(wf)}\w*', ingredient) for wf in self.WHOLE_FOODS)
