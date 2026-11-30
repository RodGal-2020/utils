"""Image classification and ranking.

Two levels:
  1. Metadata (always): keyword matches in titles, categories, tags and
     descriptions, plus hints added by the sources (e.g. Wikidata "image of
     grave"). Instant and dependency-free.
  2. CLIP zero-shot (optional): if `open_clip` and `torch` are installed, each
     thumbnail is compared with the `prompt` of every label. Runs in the
     background; the GUI updates labels as they arrive.
"""

from __future__ import annotations

import io
import re
import threading
import tomllib
from pathlib import Path

DEFAULT_CONFIG = Path(__file__).with_name("labels.toml")


class Config:
    def __init__(self, path: Path | None = None):
        data = tomllib.loads((path or DEFAULT_CONFIG).read_text(encoding="utf-8"))
        self.labels: dict[str, dict] = data.get("labels", {})
        self.kinds: dict[str, dict] = data.get("kinds", {})
        self.kinds.setdefault("any", {"prefer": [], "avoid": []})
        self._patterns = {
            name: [re.compile(r"(?<![a-z])" + re.escape(k.lower())) for k in spec.get("keywords", [])]
            for name, spec in self.labels.items()
        }

    def kind(self, name: str) -> dict:
        return self.kinds.get((name or "any").strip().lower(), self.kinds["any"])

    # ---------------------------------------------------------------- metadata
    def meta_scores(self, text: str) -> dict[str, float]:
        """Label -> number of keyword hits in the metadata text."""
        text = (text or "").lower()
        scores = {}
        for name, patterns in self._patterns.items():
            hits = sum(1 for p in patterns if p.search(text))
            if hits:
                scores[name] = float(hits)
        return scores


def label_of(scores: dict[str, float]) -> str | None:
    return max(scores, key=scores.get) if scores else None


def annotate(cand: dict, cfg: Config, kind: str) -> dict:
    """Sets cand['meta'], cand['label'], cand['fit'] and cand['score']."""
    cand["meta"] = cfg.meta_scores(cand.get("text", ""))
    rescore(cand, cfg, kind)
    return cand


def rescore(cand: dict, cfg: Config, kind: str) -> None:
    k = cfg.kind(kind)
    prefer, avoid = set(k.get("prefer", [])), set(k.get("avoid", []))
    clip = cand.get("clip")  # label -> probability, if CLIP ran
    if clip:
        label = label_of(clip)
        conf = clip[label]
        # Metadata still counts: a strong keyword hit can override a weak CLIP guess.
        meta_label = label_of(cand.get("meta", {}))
        if meta_label and meta_label != label and conf < 0.45 and cand["meta"][meta_label] >= 2:
            label = meta_label
    else:
        label = label_of(cand.get("meta", {}))
        conf = None
    cand["label"] = label
    cand["fit"] = "prefer" if label in prefer else "avoid" if label in avoid else "neutral"
    score = cand.get("prior", 0.0)
    if cand["fit"] == "prefer":
        score += 1.5 + (conf or 0)
    elif cand["fit"] == "avoid":
        score -= 2.0 + (conf or 0)
    # Soft signals from every label, not just the winner.
    for name, val in (clip or {}).items():
        if name in prefer:
            score += val
        elif name in avoid:
            score -= val
    cand["score"] = round(score, 3)


# --------------------------------------------------------------------------
# Optional CLIP backend
# --------------------------------------------------------------------------

class Clip:
    """Lazy wrapper around open_clip. `available` is False if it cannot load."""

    MODEL, PRETRAINED = "ViT-B-32", "laion2b_s34b_b79k"

    def __init__(self, cfg: Config, enabled: bool = True):
        self.cfg = cfg
        self.available = False
        self.error = ""
        self._ready = threading.Event()
        self._lock = threading.Lock()
        if not enabled:
            self.error = "disabled"
            self._ready.set()
            return
        try:
            import open_clip  # noqa: F401
            import torch  # noqa: F401
        except ImportError:
            self.error = "open_clip/torch not installed"
            self._ready.set()
            return
        threading.Thread(target=self._load, daemon=True).start()

    def _load(self) -> None:
        try:
            import open_clip
            import torch
            model, _, preprocess = open_clip.create_model_and_transforms(
                self.MODEL, pretrained=self.PRETRAINED)
            tokenizer = open_clip.get_tokenizer(self.MODEL)
            self.names = [n for n, s in self.cfg.labels.items() if s.get("prompt")]
            with torch.no_grad():
                text = model.encode_text(tokenizer([self.cfg.labels[n]["prompt"] for n in self.names]))
                self.text = text / text.norm(dim=-1, keepdim=True)
            self.model, self.preprocess, self.torch = model.eval(), preprocess, torch
            self.available = True
        except Exception as e:  # model download failed, etc.
            self.error = f"CLIP failed to load: {e}"
        finally:
            self._ready.set()

    @property
    def status(self) -> str:
        if not self._ready.is_set():
            return "loading"
        return "on" if self.available else "off"

    def classify(self, images: list[bytes]) -> list[dict[str, float] | None]:
        self._ready.wait()
        if not self.available:
            return [None] * len(images)
        from PIL import Image
        tensors, ok = [], []
        for raw in images:
            try:
                tensors.append(self.preprocess(Image.open(io.BytesIO(raw)).convert("RGB")))
                ok.append(True)
            except Exception:
                ok.append(False)
        results: list[dict | None] = []
        if tensors:
            torch = self.torch
            with self._lock, torch.no_grad():
                feats = self.model.encode_image(torch.stack(tensors))
                feats = feats / feats.norm(dim=-1, keepdim=True)
                probs = (100.0 * feats @ self.text.T).softmax(dim=-1).tolist()
            it = iter(probs)
            for good in ok:
                results.append({n: round(p, 3) for n, p in zip(self.names, next(it))} if good else None)
        else:
            results = [None] * len(images)
        return results
