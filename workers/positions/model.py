"""Turns texts into vectors, on this machine. The model is all-MiniLM-L6-v2 in 8 bits, Apache 2.0,
from sentence-transformers. Nothing is downloaded here."""

import hashlib
import os
import re
from pathlib import Path

import numpy as np

FOLDER = Path(os.environ.get("SWINT_MODEL_DIR", "/model"))
# onnx/model_quint8_avx2.onnx at revision 1110a243
FILES = {
    "model.onnx": "b941bf19f1f1283680f449fa6a7336bb5600bdcd5f84d10ddc5cd72218a0fd21",
    "tokenizer.json": "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
}
PIECE, MOST = 200, 1000  # words in one piece, and how many words of a text are read


def check(folder=FOLDER):
    for name, want in FILES.items():
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != want:
            raise RuntimeError(f"{name} is not the model file this worker was made for")


def masker(names):
    """Hides names and numbers, so that agents are not told apart by what they are called."""
    names = sorted({n for n in names if n and len(n) > 1}, key=len, reverse=True)
    who = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, names)) + r")(?!\w)", re.I) if names else None
    return lambda s: re.sub(r"\d+", "#", who.sub("someone", s) if who else s)


def pieces(text):
    w = text.split()[:MOST]
    return [" ".join(w[i : i + PIECE]) for i in range(0, len(w), PIECE)] or [""]


class Model:
    def __init__(self, folder=FOLDER, threads=1):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        check(folder)
        o = ort.SessionOptions()
        o.intra_op_num_threads = threads
        self.net = ort.InferenceSession(str(folder / "model.onnx"), o, providers=["CPUExecutionProvider"])
        self.words = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.words.enable_truncation(256)
        self.words.enable_padding()

    def __call__(self, texts, batch=16):
        """One vector per text: the mean over its pieces. Equal texts are worked out once."""
        parts = [pieces(t) for t in texts]
        every = sorted({p for ps in parts for p in ps}, key=lambda p: (len(p), p))  # pieces of like length together
        got = {}
        for i in range(0, len(every), batch):
            e = self.words.encode_batch(every[i : i + batch])
            ids, mask = (np.array([getattr(x, k) for x in e], np.int64) for k in ("ids", "attention_mask"))
            h = self.net.run(None, {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)})[0]
            v = (h * mask[..., None]).sum(1) / mask.sum(1, keepdims=True)
            got.update(zip(every[i : i + batch], v / np.maximum(np.linalg.norm(v, axis=1, keepdims=True), 1e-12)))
        return np.array([np.mean([got[p] for p in ps], axis=0) for ps in parts], float)
