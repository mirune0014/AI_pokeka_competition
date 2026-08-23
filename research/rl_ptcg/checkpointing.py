"""Deterministic training setup and atomic checkpoint helpers."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import random
import tempfile
from typing import Any

import torch


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def seed_cpu(seed: int) -> None:
    """Use the strict CPU execution contract shared by IL and RL."""
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed must be a non-negative integer")
    random.seed(seed)
    torch.manual_seed(seed)
    torch.set_num_threads(1)
    try:
        torch.set_num_interop_threads(1)
    except RuntimeError:
        # PyTorch permits setting this only once per process.  Unit tests may
        # exercise more than one trainer in the same interpreter.
        pass
    torch.use_deterministic_algorithms(True)


def atomic_torch_save(payload: Any, path: str | Path) -> str:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary_name = tempfile.mkstemp(
        prefix="." + destination.name + ".", suffix=".tmp", dir=destination.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(handle, "wb") as stream:
            torch.save(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary.exists():
            temporary.unlink()
    return file_sha256(destination)


def capture_rng_state(generator: torch.Generator | None = None) -> dict[str, Any]:
    return {
        "python": random.getstate(),
        "torch": torch.get_rng_state(),
        "generator": None if generator is None else generator.get_state(),
    }


def restore_rng_state(value: dict[str, Any], generator: torch.Generator | None = None) -> None:
    if not isinstance(value, dict) or "python" not in value or "torch" not in value:
        raise ValueError("checkpoint RNG state is missing")
    random.setstate(value["python"])
    torch.set_rng_state(value["torch"])
    if generator is not None:
        state = value.get("generator")
        if state is None:
            raise ValueError("checkpoint data-loader generator state is missing")
        generator.set_state(state)
