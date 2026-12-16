"""Offline recalibration check on anonymous, public, per-map scorecards.

Read docs/cs2-rating.md for the sampling window and input schema. Never consumes
project matches, writes a production model, or makes network calls.
"""

import argparse
from collections import Counter
from datetime import date
import json
import math
from pathlib import Path
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from cs2_coach.cs2_rating import COEFFICIENTS

START = date(2026, 10, 1)
CUTOFF = date(2026, 12, 14)


def observations(m):
    """Reject substitutions with inconsistent round counts and incomplete scoreboards."""
    scores = m['score']
    rows = m['rows']
    if (len(scores) != 2 or not all(type(s) is int and s >= 0 for s in scores)
            or not sum(scores) or len(rows) != 10):
        raise ValueError('Expected one completed map and ten player rows')
    n = sum(scores)
    if sum(r[0] for r in rows) != n or sum(r[1] for r in rows) != n:
        raise ValueError('Opening counts do not cover the map')
    result = []
    for row in rows:
        op, od, multi, kast_pct, clutches, k, a, d, traded, adr, rating = row
        kast = round(kast_pct * n / 100)
        if (not all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in row)
                or not all(type(v) is int for v in (op, od, multi, clutches, k, a, d, traded))
                or not (op <= k and od <= d <= n and traded <= d and 2 * multi <= k and clutches <= n)
                or kast_pct > 100 or abs(kast_pct - 100 * kast / n) > .050001):
            raise ValueError('Inconsistent player row or incomplete KAST sample')
        # Work from the integer KAST count, not its rounded public percentage.
        x = [1, k/n, d/n, adr/100, kast/n, multi/n, (op-od)/n, clutches/n, traded/n]
        impact = 2.13 * k/n + .42 * a/n - .41
        previous = .73 * kast/n + .3591 * k/n - .5329 * d/n + .2372 * impact + .0032 * adr + .1587
        result.append((x, rating, round(previous, 3)))
    return result


def metrics(actual, prediction):
    error = prediction - actual
    top = prediction.argmax(axis=1)
    result = {
        'mae': round(float(abs(error).mean()), 6),
        'rmse': round(float(np.mean(error**2)**.5), 6),
        'bias': round(float(error.mean()), 6),
        'max_error': round(float(abs(error).max()), 6),
        'top_matches': int((actual[np.arange(len(actual)), top] == actual.max(axis=1)).sum()),
    }
    high = actual >= 2
    if high.any():
        result['mae_at_least_2'] = round(float(abs(error[high]).mean()), 6)
    return result


def evaluate(maps):
    train, test, names = [], [], []
    seen = set()
    for m in maps:
        day = date.fromisoformat(m['date'])
        if m['id'] in seen or day < START:
            raise ValueError('Duplicate map or outdated reference')
        seen.add(m['id'])
        if day < CUTOFF:
            train.extend(observations(m))
        else:
            test.extend(observations(m))
            names.append(m['map'])
    if not train or not test:
        raise ValueError('Need training maps and later, held-out maps')
    x_train, y_train, _ = map(np.asarray, zip(*train))
    x_test, actual, old = map(np.asarray, zip(*test))
    actual = actual.reshape(-1, 10)
    old = old.reshape(-1, 10)
    results = {'train_maps': len(train)//10, 'test_maps': len(names), 'previous': metrics(actual, old),
               'train_max_rating': float(y_train.max()), 'test_at_least_2': int((actual >= 2).sum())}
    for name, weights in COEFFICIENTS.items():
        width = len(weights)
        coef, _, rank, _ = np.linalg.lstsq(x_train[:, :width], np.sqrt(y_train), rcond=None)
        if rank != width:
            raise ValueError('Insufficient independent training observations')
        prediction = np.round(np.maximum(0, x_test[:, :width] @ weights)**2, 3).reshape(-1, 10)
        results[name] = {
            **metrics(actual, prediction),
            'refit': coef.round(6).tolist(),
            'coefficients_match': np.array_equal(coef.round(6), weights),
            'maps_improved': int((abs(prediction-actual).mean(axis=1) < abs(old-actual).mean(axis=1)).sum()),
        }
        if name == 'full':
            results['by_map'] = {}
            for map_name, count in sorted(Counter(names).items()):
                subset = np.asarray(names) == map_name
                results['by_map'][map_name] = {
                    'maps': count, 'before': metrics(actual[subset], old[subset])['mae'],
                    'after': metrics(actual[subset], prediction[subset])['mae'],
                }
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('scorecards', type=Path)
    report = evaluate(json.loads(parser.parse_args().scorecards.read_bytes()))
    print(json.dumps(report, indent=2))
    sys.exit(0 if all(report[p]['coefficients_match'] for p in COEFFICIENTS) else 1)
