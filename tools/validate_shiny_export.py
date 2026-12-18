"""Exercise the experimental OpenVINO classifier, optionally comparing every logit to PyTorch."""

import argparse
import math
from collections.abc import Iterable
from itertools import batched
from pathlib import Path

import numpy as np

# The ONNX graph emits a logit. Keep the acceptance test independent of caller cutoffs.
REVIEW_LOGIT = math.log(99.0)
_BATCH_SIZE = 4


class ShinyReviewModel:
    """Single-threaded OpenVINO runner for offline evaluation."""

    def __init__(self, model_path: Path):
        from openvino import Core

        core = Core()
        # Read the small, self-contained graph even on non-ASCII installation paths.
        model = core.read_model(model_path.read_bytes())
        # A single static shape avoids recompiling kernels as the candidate count changes.
        model.reshape([_BATCH_SIZE, 3, 33, 33])
        compiled = core.compile_model(
            model,
            "CPU",
            {"PERFORMANCE_HINT": "LATENCY", "INFERENCE_NUM_THREADS": 1, "INFERENCE_PRECISION_HINT": "f32"},
        )
        self._request = compiled.create_infer_request()
        self._input = self._request.get_input_tensor().data

    def predict(self, crops: Iterable[np.ndarray]) -> list[float]:
        logits = []
        for batch in batched(crops, _BATCH_SIZE):
            for i, crop in enumerate(batch):
                # The graph computes its own colour differences from BGR in [0, 255].
                self._input[i] = crop.transpose(2, 0, 1)
            self._input[len(batch) :].fill(0)
            scores = self._request.infer()[0]
            if scores.shape != (_BATCH_SIZE, 1):
                raise ValueError("Expected one logit per input crop")
            logits.extend(scores[: len(batch), 0].tolist())
        return logits


def validate(path: Path, crops, reference=None):
    if crops.ndim != 4 or crops.shape[1:] != (33, 33, 3) or not len(crops):
        raise ValueError("Expected 33 x 33 BGR crops")
    model = ShinyReviewModel(path)
    logits = np.asarray(model.predict(crops), dtype=np.float32)
    if logits.shape != (len(crops),) or not np.isfinite(logits).all():
        raise ValueError("Expected one finite logit per input crop")
    np.testing.assert_allclose(model.predict(crops[:1]), logits[:1], rtol=1e-5, atol=5e-5)
    if reference is not None:
        import torch  # ty: ignore[import-not-found]

        with torch.no_grad():
            images = torch.from_numpy(crops).permute(0, 3, 1, 2).float()
            expected = torch.cat([reference(batch) for batch in images.split(256)]).squeeze(1).numpy()
        np.testing.assert_allclose(logits, expected, rtol=1e-5, atol=5e-5)
        np.testing.assert_array_equal(logits >= REVIEW_LOGIT, expected >= REVIEW_LOGIT)
        print(f"Maximum absolute logit difference from PyTorch {np.max(np.abs(logits - expected)):.6g}")
    print(f"OpenVINO verified {len(crops)} crops from {path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    options = parser.parse_args()
    validate(options.model, np.random.default_rng(946).integers(256, size=(37, 33, 33, 3), dtype=np.uint8))
