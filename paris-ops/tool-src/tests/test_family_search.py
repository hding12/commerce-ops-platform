from paris_ops.adapters.v2.parse import family_candidates

FAMILIES = {'results': [
    {'id': 'kitchen', 'name': 'Cocina'},
    {'id': 'rug', 'name': 'Alfombras'},
    {'id': 'grass', 'name': 'Alfombras y Pastos Sintéticos M2'},
    {'id': 'bath', 'name': 'Accesorios de Baño'},
]}

def test_full_product_title_matches_official_family_first():
    result = family_candidates(FAMILIES, 'Set de 2 Alfombras Navideñas Antideslizantes para Cocina y Baño')
    assert result[0] == ('rug', 'Alfombras')
    assert ('grass', 'Alfombras y Pastos Sintéticos M2') in result

def test_normalized_words_and_exact_identity():
    assert family_candidates(FAMILIES, 'alfombra navideña')[0][0] == 'rug'
    assert family_candidates(FAMILIES, 'BANO') == [('bath', 'Accesorios de Baño')]
    assert family_candidates(FAMILIES, 'grass')[0][0] == 'grass'

def test_unrelated_and_only_stopwords_do_not_invent_matches():
    assert family_candidates(FAMILIES, 'zapatos deportivos') == []
    assert family_candidates(FAMILIES, 'set de 2 para') == []
    assert len(family_candidates(FAMILIES, '')) == 4
