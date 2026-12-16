"""The offline sample uses ten rows per map and never needs player identifiers."""

from copy import deepcopy

import pytest

from cs2_coach.cs2_rating import COEFFICIENTS
from scripts.evaluate_cs2_rating import evaluate, observations


def synthetic_map():
    # opening K/D, multi rounds, KAST%, clutches, K, A, D, traded, ADR, score
    return {'id': 'synthetic', 'date': '2026-12-07', 'map': 'test_map', 'score': [13, 7],
            'rows': [[2, 2, 3, 70, 1, 14, 5, 13, 3, 78., 1.1] for _ in range(10)]}


def test_reference_features_use_fractions_and_count_the_actual_rounds():
    m = synthetic_map()
    m['score'] = [13, 8]
    m['rows'][0][0] += 1
    m['rows'][1][1] += 1
    for row in m['rows']:
        row[3] = 66.7
    x, target, previous = observations(m)[0]
    assert x == pytest.approx([1, 14/21, 13/21, .78, 14/21, 3/21, 1/21, 1/21, 3/21])
    assert target == 1.1
    expected = .73*14/21 + .3591*14/21 - .5329*13/21 + .2372*(2.13*14/21 + .42*5/21 - .41) + .0032*78 + .1587
    assert previous == round(expected, 3)


@pytest.mark.parametrize('field,value', [(0, 3), (3, 67.4), (2, 8), (8, 14), (10, float('nan'))])
def test_invalid_reference_maps_are_not_fitted(field, value):
    m = synthetic_map()
    m['rows'][0][field] = value
    with pytest.raises(ValueError):
        observations(m)


def test_reference_evaluation_rejects_duplicate_map_and_incomplete_split():
    m = synthetic_map()
    with pytest.raises(ValueError, match='Duplicate'):
        evaluate([m, {**deepcopy(m), 'date': '2026-12-14'}])
    with pytest.raises(ValueError, match='held-out'):
        evaluate([m])


def test_evaluation_refits_only_earlier_maps_and_measures_later_scores():
    train = synthetic_map()
    test = {**synthetic_map(), 'id': 'later', 'date': '2026-12-14'}
    with pytest.raises(ValueError, match='independent'):
        evaluate([train, test])

    # Vary each feature independently and keep the total opening count intact.
    for i, column in enumerate((5, 7, 9, 3, 2, 0, 4, 8)):
        train['rows'][i][column] += 5 if column == 3 else 1
    train['rows'][8][0] -= 1
    for row, (x, _, _) in zip(train['rows'], observations(train), strict=True):
        row[-1] = sum(a*b for a, b in zip(x, COEFFICIENTS['full'], strict=True)) ** 2
    first = evaluate([train, test])
    assert first['full']['coefficients_match']
    assert first['test_at_least_2'] == 0
    assert 'mae_at_least_2' not in first['full']
    assert first['full']['mae'] == pytest.approx(.074)
    test['rows'][-1][-1] = 2
    second = evaluate([test, train])
    assert second['full']['refit'] == first['full']['refit']
    assert second['test_at_least_2'] == 1
    assert second['full']['mae_at_least_2'] == pytest.approx(.826)
    assert second['full']['top_matches'] == 0
