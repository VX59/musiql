import io
import os
import random
from functools import lru_cache

import numpy as np

from boto3_tools import get_S3
from utility import timer_log

# GraphAMP models are dense transition-weight matrices written by
# recommendation-models/GraphAMP/model.py:
#   recommendation_models/GAMP/<model_uri>.npz  ->  uris (str[n]), W (float32[n, n])
# W[i, j] is the unnormalised weight of playing uris[j] after uris[i].
MODEL_PREFIX = "recommendation_models/GAMP"


class GraphAMP:
    def __init__(self, model_uri):
        self.uris, self.cumw = get_model(model_uri)
        self.index = {uri: i for i, uri in enumerate(self.uris)}

    def sample(self, uri: str | None) -> str | None:
        if not self.uris:
            return None

        i = self.index.get(uri)
        if i is None or self.cumw[i, -1] <= 0:
            return random.choice(self.uris)

        row = self.cumw[i]
        r = random.random() * row[-1]
        # side="right" never lands on a zero-weight transition
        j = int(np.searchsorted(row, r, side="right"))
        return self.uris[min(j, len(self.uris) - 1)]

    def preempt(self, uri: str | None, n: int = 20) -> list[str]:
        samples = []
        for _ in range(n):
            uri = self.sample(uri)
            if uri is None:
                break
            samples.append(uri)
        return samples


def _matrix_from_npz(data: bytes) -> tuple[list[str], np.ndarray]:
    with np.load(io.BytesIO(data), allow_pickle=False) as z:
        return z["uris"].tolist(), z["W"]


def _fetch(model_uri: str, ext: str) -> bytes:
    cache_path = f"/tmp/{model_uri}.{ext}"
    if os.path.exists(cache_path):
        with open(cache_path, "rb") as f:
            return f.read()

    data = get_S3().pull_obj_stream(f"{MODEL_PREFIX}/{model_uri}.{ext}").read()
    with open(cache_path, "wb") as f:
        f.write(data)
    return data


@lru_cache
def get_model(model_uri) -> tuple[list[str], np.ndarray]:
    """Return (uris, row-wise cumulative weights as float32)."""
    with timer_log(label="fetch recommendation model"):
        uris, W = _matrix_from_npz(_fetch(model_uri, "npz"))

        cumw = np.cumsum(W, axis=1, dtype=np.float32)
        return uris, cumw


@lru_cache
def get_recommendation_api(model_uri) -> GraphAMP:
    return GraphAMP(model_uri)
