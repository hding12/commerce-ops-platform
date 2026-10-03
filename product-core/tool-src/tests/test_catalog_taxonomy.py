from core.catalog_taxonomy import DEFAULT_TAXONOMY, suggest_category


def test_seed_tree_has_frozen_nodes_and_three_levels():
    assert len(DEFAULT_TAXONOMY.nodes) == 43
    assert max(len(DEFAULT_TAXONOMY.path(node.category_id)) for node in DEFAULT_TAXONOMY.nodes) == 3


def test_suggestions_require_explicit_kind_and_audience():
    assert suggest_category("Calzón Short Niña").category_id == "girls-underpants"
    assert suggest_category("Bóxers para hombre", "boys_briefs").category_id == "men-underpants"
    assert suggest_category("Sombrero para niña").category_id == "hats"
    assert suggest_category("Calzón sin audiencia", "boys_briefs").category_id is None


def test_conservative_specific_rules_and_conflict():
    assert suggest_category("Funda de cojín navideña").category_id == "cushion-covers"
    assert suggest_category("Toallitas limpiadoras").category_id == "cleaning-wipes"
    assert suggest_category("Camisola con encaje para mujer").category_id == "women-camisoles"
    assert suggest_category("Zapatos y sombrero").category_id is None
    assert suggest_category("Sombrero vaquero").category_id == "hats"
    assert suggest_category("Sombrero para mujer").category_id == "hats"
    assert suggest_category("Pijama").category_id is None
    assert suggest_category("Pijama para niño").category_id is None
    assert suggest_category("Chaleco para mujer").category_id is None


def test_unrelated_words_and_wrong_type_do_not_infer_underwear():
    assert suggest_category("Sombrero mujer", "boys_briefs").category_id == "hats"
    assert suggest_category("That new gadget").category_id is None
