"""CLAP audio and label embeddings for the audio tagging worker.

The only module in `tagging` that imports torch/transformers. Ported from the ComfyUI
prototype (comfyui_musiql/clap_nodes.py, MusiqlClapTags.tag) with the same math:

- track embedding: 10 s chunks every 20 s -> get_audio_features -> normalise each chunk
  -> mean -> normalise (shape (512,), unit length);
- label embedding: every "template.format(label)" prompt -> get_text_features -> normalise
  -> mean over templates -> normalise;
- score: cosine (dot product of unit vectors) between the track and each label.

Stored track embeddings can therefore be re-scored later with `score(embedding, embed_labels())`.
"""

import io
from functools import lru_cache

import librosa
import numpy as np
import torch
from musiql_kg import KnowledgeGraph
from transformers import ClapModel, ClapProcessor

from tagging.labels import CLAP_MODEL, MIN_LOGIT_SCALE, sound_vocabulary

CLAP_SR = 48000
CHUNK_SECONDS = 10
HOP_SECONDS = 20
EMBEDDING_DIM = 512
# Chunks per forward pass; bounds memory on long tracks without changing the result.
BATCH_SIZE = 16


@lru_cache(maxsize=1)
def load_model() -> tuple[ClapModel, ClapProcessor]:
    """Load CLAP_MODEL and its processor on CPU in eval mode (cached for the process)."""
    # oneDNN fails on some node CPUs ("RuntimeError: could not create a primitive"
    # in the patch-embed Conv2d). CLAP is mostly attention, so the native conv
    # path costs little.
    torch.backends.mkldnn.enabled = False
    model = ClapModel.from_pretrained(CLAP_MODEL).to("cpu").eval()
    processor = ClapProcessor.from_pretrained(CLAP_MODEL)
    return model, processor


def logit_scale(model: ClapModel | None = None) -> float:
    """exp(logit_scale_a), clamped to MIN_LOGIT_SCALE as the prototype does; pass to select_labels."""
    model = model if model is not None else load_model()[0]
    return max(model.logit_scale_a.exp().item(), MIN_LOGIT_SCALE)


def load_audio(data: bytes) -> np.ndarray:
    """Decode an audio file's bytes to mono float32 samples at 48 kHz."""
    y, _ = librosa.load(io.BytesIO(data), sr=CLAP_SR, mono=True)
    return y.astype(np.float32, copy=False)


def _chunks(y: np.ndarray) -> list[np.ndarray]:
    # Same start positions as the prototype; tracks of 10 s or less give one (short) chunk.
    chunk, hop = CHUNK_SECONDS * CLAP_SR, HOP_SECONDS * CLAP_SR
    return [y[s : s + chunk] for s in range(0, max(1, len(y) - chunk), hop)]


@torch.inference_mode()
def embed_audio(y: np.ndarray) -> np.ndarray:
    """Return the track's unit-length CLAP embedding, shape (512,), from 48 kHz mono samples."""
    if len(y) == 0:
        raise ValueError("cannot embed empty audio")
    model, processor = load_model()
    chunks = _chunks(np.asarray(y, dtype=np.float32))
    feats = []
    for i in range(0, len(chunks), BATCH_SIZE):
        inputs = processor(
            audio=chunks[i : i + BATCH_SIZE], sampling_rate=CLAP_SR, return_tensors="pt"
        )
        feats.append(
            torch.nn.functional.normalize(model.get_audio_features(**inputs), dim=-1)
        )
    track = torch.nn.functional.normalize(torch.cat(feats).mean(0), dim=0)
    return track.float().numpy()


@lru_cache(maxsize=4)
@torch.inference_mode()
def embed_labels(
    kg: KnowledgeGraph | None = None,
) -> dict[str, tuple[list[str], np.ndarray]]:
    """Embed the sound vocabulary: {category: (stored values, matrix)}.

    Row i of `matrix` (shape (len(labels), 512)) is the unit-length embedding of the i-th
    concept's clap text, averaged over the category's templates. `kg` defaults to the
    bundled knowledge graph; pass `musiql_kg.load(path)` to try edited graphs. Cached per
    graph; do not mutate the result.
    """
    model, processor = load_model()
    out = {}
    for name, templates, labels, texts in sound_vocabulary(kg):
        prompts = [t.format(text) for text in texts for t in templates]
        inputs = processor(text=prompts, return_tensors="pt", padding=True)
        emb = torch.nn.functional.normalize(model.get_text_features(**inputs), dim=-1)
        emb = emb.view(len(labels), len(templates), -1).mean(1)
        matrix = torch.nn.functional.normalize(emb, dim=-1).float().numpy()
        matrix.setflags(write=False)
        out[name] = (labels, matrix)
    return out


def score(
    embedding: np.ndarray, label_embeddings: dict[str, tuple[list[str], np.ndarray]]
) -> dict[str, dict[str, float]]:
    """Raw cosine scores {category: {label: score}} of a unit track embedding against embed_labels()."""
    track = np.asarray(embedding, dtype=np.float32)
    return {
        name: dict(zip(labels, (matrix @ track).tolist()))
        for name, (labels, matrix) in label_embeddings.items()
    }
