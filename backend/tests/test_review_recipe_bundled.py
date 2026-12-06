"""Tests for the renamed/bundled review_recipe tool (tilt_ui-sbb).

The narrative tool was previously named review_recipe_narrative and lived
alongside a separate review_recipe_style. The LLM consistently picked
review_recipe_style for "style review" requests despite a sharpened prompt.
This shrinks the surface area: review_recipe is now the single primary tool
and returns BOTH the narrative review text AND the numeric compliance block
in one call, so the LLM has one obvious choice.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import (
    Recipe, RecipeCulture, RecipeFermentable, RecipeHop, Style,
)
from backend.services.llm.tools.recipe import review_recipe


@pytest_asyncio.fixture
async def apa_style(test_db: AsyncSession) -> Style:
    style = Style(
        id="test-style-apa-bundled",
        guide="BJCP 2021",
        category_number="18",
        style_letter="B",
        name="Test Bundled APA",
        category="Pale American Ale",
        type="Ale",
        og_min=1.045, og_max=1.060,
        fg_min=1.010, fg_max=1.015,
        abv_min=4.5, abv_max=6.2,
        ibu_min=30, ibu_max=50,
        srm_min=5, srm_max=10,
    )
    test_db.add(style)
    await test_db.commit()
    return style


@pytest_asyncio.fixture
async def recipe_in_style(
    test_db: AsyncSession, apa_style: Style
) -> Recipe:
    recipe = Recipe(
        name="In-Range APA",
        type="all-grain",
        style_id=apa_style.id,
        batch_size_liters=20,
        user_id="test-user",
    )
    recipe.fermentables.append(
        RecipeFermentable(name="Pale Ale Malt", amount_kg=4.5, color_srm=3)
    )
    recipe.hops.append(
        RecipeHop(name="Centennial", amount_grams=30, alpha_acid_percent=10.0,
                  timing={"use": "add_to_boil",
                          "duration": {"value": 60, "unit": "min"}})
    )
    recipe.cultures.append(
        RecipeCulture(name="US-05", producer="Fermentis",
                      attenuation_min_percent=77)
    )
    test_db.add(recipe)
    await test_db.commit()
    await test_db.refresh(recipe)
    return recipe


@pytest_asyncio.fixture
async def recipe_no_style(test_db: AsyncSession) -> Recipe:
    recipe = Recipe(
        name="Unstyled",
        type="all-grain",
        batch_size_liters=20,
        user_id="test-user",
    )
    recipe.fermentables.append(
        RecipeFermentable(name="Pale Ale Malt", amount_kg=4.0)
    )
    test_db.add(recipe)
    await test_db.commit()
    await test_db.refresh(recipe)
    return recipe


def _service(chat_return="Looks good."):
    svc = MagicMock()
    svc.chat = AsyncMock(return_value=chat_return)
    svc.config.effective_model = "test-model"
    svc.config.is_configured.return_value = True
    svc.config._provider_str.return_value = "openrouter"
    return svc


class TestReviewRecipeBundled:
    @pytest.mark.asyncio
    async def test_returns_narrative_and_compliance_in_one_call(
        self, test_db: AsyncSession, recipe_in_style: Recipe
    ):
        with patch(
            "backend.services.llm.tools.recipe.LLMService",
            return_value=_service("Solid APA."),
        ):
            result = await review_recipe(
                db=test_db,
                recipe_id=recipe_in_style.id,
                user_id="test-user",
            )
        assert result.get("review") == "Solid APA."
        assert result.get("style_found") is True
        assert "compliance" in result, result
        assert "style_fit_score" in result
        assert result.get("style_fit_score_scale") == "0-10 (10 = every stat in range)"
        # Score is on a 0-10 scale derived from how many stats are in range.
        assert isinstance(result["style_fit_score"], (int, float))
        assert 0 <= result["style_fit_score"] <= 10

    @pytest.mark.asyncio
    async def test_compliance_block_has_all_five_stats(
        self, test_db: AsyncSession, apa_style: Style, recipe_in_style: Recipe
    ):
        with patch(
            "backend.services.llm.tools.recipe.LLMService",
            return_value=_service(),
        ):
            result = await review_recipe(
                db=test_db,
                recipe_id=recipe_in_style.id,
                user_id="test-user",
            )
        assert set(result["compliance"].keys()) == {"og", "fg", "abv", "ibu", "srm"}
        for stat in result["compliance"].values():
            assert "status" in stat
            assert stat["status"] in (
                "in_range", "below", "above", "no_guideline", "unknown",
            )

    @pytest.mark.asyncio
    async def test_recipe_without_style_omits_compliance_gracefully(
        self, test_db: AsyncSession, recipe_no_style: Recipe
    ):
        with patch(
            "backend.services.llm.tools.recipe.LLMService",
            return_value=_service("General feedback."),
        ):
            result = await review_recipe(
                db=test_db,
                recipe_id=recipe_no_style.id,
                user_id="test-user",
            )
        assert result.get("style_found") is False
        # Compliance block is None or omitted when there's no target style.
        assert result.get("compliance") in (None, {}) or "compliance" not in result

    @pytest.mark.asyncio
    async def test_unknown_recipe_id_returns_error(self, test_db: AsyncSession):
        with patch(
            "backend.services.llm.tools.recipe.LLMService",
            return_value=_service(),
        ):
            result = await review_recipe(
                db=test_db, recipe_id=999_999, user_id="test-user",
            )
        assert "error" in result


class TestNoFermentablesStyleReview:
    @pytest.mark.asyncio
    async def test_hops_only_recipe_reports_no_false_failures_and_keeps_stored_stats(
        self, test_db: AsyncSession, apa_style: Style
    ):
        from backend.services.llm.tools.recipe import review_recipe_style

        recipe = Recipe(
            name="Hops only", type="all-grain", style_id=apa_style.id,
            batch_size_liters=20, user_id="test-user",
            target_og=1.052, target_fg=1.012, target_abv=5.2, target_ibu=38, target_srm=7,
        )
        recipe.hops.append(
            RecipeHop(name="Centennial", amount_grams=30, alpha_acid_percent=10.0,
                      timing={"use": "add_to_boil", "duration": {"value": 60, "unit": "min"}})
        )
        test_db.add(recipe)
        await test_db.commit()
        await test_db.refresh(recipe)

        result = await review_recipe_style(
            db=test_db, recipe_id=recipe.id, user_id="test-user"
        )
        assert result["issues"] == []
        assert result["overall_status"] == "stats_unavailable"
        assert result["current_stats"] is None
        assert all(c["status"] == "unavailable" for c in result["compliance"].values())

        await test_db.refresh(recipe)
        assert (recipe.target_og, recipe.target_fg, recipe.target_abv, recipe.target_ibu, recipe.target_srm) == (1.052, 1.012, 5.2, 38, 7)

    @pytest.mark.asyncio
    async def test_prompt_for_hops_only_recipe_says_stats_unavailable(
        self, test_db: AsyncSession, apa_style: Style
    ):
        recipe = Recipe(
            name="Hops only", type="all-grain", style_id=apa_style.id,
            batch_size_liters=20, user_id="test-user",
        )
        recipe.hops.append(
            RecipeHop(name="Centennial", amount_grams=30, alpha_acid_percent=10.0,
                      timing={"use": "add_to_boil", "duration": {"value": 60, "unit": "min"}})
        )
        test_db.add(recipe)
        await test_db.commit()
        await test_db.refresh(recipe)

        svc = _service("No stats.")
        with patch("backend.services.llm.tools.recipe.LLMService", return_value=svc):
            await review_recipe(db=test_db, recipe_id=recipe.id, user_id="test-user")
        prompt = "\n".join(str(m.get("content", "")) for m in svc.chat.call_args.kwargs["messages"])
        assert "Unavailable: the recipe has no fermentables" in prompt
        assert "- OG:" not in prompt and "- FG:" not in prompt
        assert "1.052" not in prompt and "Stat check against" not in prompt

    @pytest.mark.asyncio
    async def test_hops_only_review_is_not_stale(
        self, test_db: AsyncSession, apa_style: Style
    ):
        from backend.services import recipe_reviews
        from backend.services.llm.tools.recipe_v2 import _export

        recipe = Recipe(
            name="Hops only", type="all-grain", style_id=apa_style.id,
            batch_size_liters=20, user_id="test-user",
        )
        recipe.hops.append(
            RecipeHop(name="Centennial", amount_grams=30, alpha_acid_percent=10.0,
                      timing={"use": "add_to_boil", "duration": {"value": 60, "unit": "min"}})
        )
        test_db.add(recipe)
        await test_db.commit()
        await test_db.refresh(recipe)

        with patch("backend.services.llm.tools.recipe.LLMService", return_value=_service("ok")):
            await review_recipe(db=test_db, recipe_id=recipe.id, user_id="test-user")

        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from backend.models import RecipeReview
        saved = (await test_db.execute(
            select(RecipeReview).where(RecipeReview.recipe_id == recipe.id)
        )).scalar_one()
        fresh = (await test_db.execute(
            select(Recipe).options(
                selectinload(Recipe.style), selectinload(Recipe.fermentables),
                selectinload(Recipe.hops), selectinload(Recipe.cultures),
            ).where(Recipe.id == recipe.id)
        )).scalar_one()
        assert saved.fingerprint == recipe_reviews.fingerprint(_export(fresh))


class TestReviewRecipeStyleReadOnly:
    @pytest.mark.asyncio
    async def test_never_writes_recipe_even_if_auto_fix_sent(
        self, test_db: AsyncSession, apa_style: Style
    ):
        from backend.services.llm.tools import execute_tool
        from backend.services.llm.tools.recipe import review_recipe_style

        recipe = Recipe(
            name="Strong", type="all-grain", style_id=apa_style.id,
            batch_size_liters=20, user_id="test-user",
        )
        recipe.fermentables.append(
            RecipeFermentable(name="Pale", amount_kg=8.0, color_srm=3, yield_percent=80)
        )
        test_db.add(recipe)
        await test_db.commit()
        await test_db.refresh(recipe)

        import inspect
        assert "auto_fix" not in inspect.signature(review_recipe_style).parameters
        test_db.commit = AsyncMock(side_effect=AssertionError("commit called"))
        result = await execute_tool(
            test_db, "review_recipe_style", {"recipe_id": recipe.id, "auto_fix": True}, user_id="test-user"
        )
        assert "error" not in result
        assert result["overall_status"] == "needs_adjustment"
        assert result["auto_fix_applied"] is False
        assert "update_recipe" in result["auto_fix_note"]
        assert not test_db.dirty
        await test_db.refresh(recipe)
        assert recipe.batch_size_liters == 20


class TestReviewRecipeStyleAutoFixFlag:
    def test_schema_has_no_auto_fix(self):
        from backend.services.llm.tools import TOOL_DEFINITIONS
        tool = next(t for t in TOOL_DEFINITIONS if t["function"]["name"] == "review_recipe_style")
        assert "auto_fix" not in tool["function"]["parameters"]["properties"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("args", [
        {}, {"auto_fix": False}, {"auto_fix": "false"}, {"auto_fix": "0"},
        {"auto_fix": "off"}, {"auto_fix": "none"}, {"auto_fix": "null"},
    ])
    async def test_no_note_when_auto_fix_not_requested(self, test_db: AsyncSession, apa_style: Style, args):
        from backend.services.llm.tools import execute_tool

        recipe = Recipe(name="R", type="all-grain", style_id=apa_style.id, batch_size_liters=20, user_id="test-user")
        recipe.fermentables.append(RecipeFermentable(name="Pale", amount_kg=4.0, color_srm=3, yield_percent=80))
        test_db.add(recipe)
        await test_db.commit()
        await test_db.refresh(recipe)
        sent = {"recipe_id": recipe.id, **args}
        before = dict(sent)
        result = await execute_tool(test_db, "review_recipe_style", sent, user_id="test-user")
        assert sent == before
        assert "auto_fix_applied" not in result and "auto_fix_note" not in result

    @pytest.mark.asyncio
    async def test_no_note_on_error(self, test_db: AsyncSession):
        from backend.services.llm.tools import execute_tool

        result = await execute_tool(
            test_db, "review_recipe_style", {"recipe_id": 999999, "auto_fix": True}, user_id="test-user"
        )
        assert "error" in result
        assert "auto_fix_applied" not in result


    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag", [True, "true", "1", "yes", " True "])
    async def test_note_when_auto_fix_requested(self, test_db: AsyncSession, apa_style: Style, flag):
        from backend.services.llm.tools import execute_tool

        recipe = Recipe(name="R", type="all-grain", style_id=apa_style.id, batch_size_liters=20, user_id="test-user")
        recipe.fermentables.append(RecipeFermentable(name="Pale", amount_kg=4.0, color_srm=3, yield_percent=80))
        test_db.add(recipe)
        await test_db.commit()
        await test_db.refresh(recipe)
        sent = {"recipe_id": recipe.id, "auto_fix": flag}
        before = dict(sent)
        result = await execute_tool(test_db, "review_recipe_style", sent, user_id="test-user")
        assert sent == before
        assert result["auto_fix_applied"] is False
        assert "update_recipe" in result["auto_fix_note"]
