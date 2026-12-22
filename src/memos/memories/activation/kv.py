import copy
import os
import pickle

from datetime import datetime
from typing import Any

from transformers import DynamicCache

from memos.configs.memory import KVCacheMemoryConfig
from memos.dependency import require_python_package
from memos.llms.factory import LLMFactory
from memos.log import get_logger
from memos.memories.activation.base import BaseActMemory
from memos.memories.activation.item import KVCacheItem
from memos.memories.textual.item import TextualMemoryItem


logger = get_logger(__name__)


#: Attribute that marks a cache as an *owned copy*.
#:
#: A cache that leaves the activation memory is an owned copy when it shares
#: no tensor with the stored cache: the caller may hand it to a model that
#: appends to it in place without corrupting the stored cache. The marker
#: records that ownership, so the model boundary can tell an already owned
#: cache from a borrowed one and does not copy it a second time.
_OWNED_CACHE_MARKER = "_memos_owned_cache_copy"


def is_owned_cache(cache: Any) -> bool:
    """
    Whether ``cache`` is an owned copy that the caller may mutate in place.

    A cache is owned when it was produced by :func:`clone_dynamic_cache` or by
    the merge path of ``_concat_caches``: it shares no tensor with the
    activation memory, so handing it to a model that appends to it in place
    cannot corrupt the stored cache. Any other cache is *borrowed* and has to
    be copied before it is given to the model.

    Args:
        cache: The cache to inspect.

    Returns:
        bool: True when the cache is an owned copy.
    """
    return bool(getattr(cache, _OWNED_CACHE_MARKER, False))


def _mark_cache_as_stored(cache: Any) -> None:
    """
    Drop the ownership marker of a cache that is stored in the memory.

    A stored cache belongs to the activation memory, not to the caller: it
    must never be treated as an owned copy, otherwise the model would append
    to it in place and grow the stored memory again.

    Args:
        cache: The cache that is about to be stored.
    """
    if getattr(cache, _OWNED_CACHE_MARKER, False):
        setattr(cache, _OWNED_CACHE_MARKER, False)


# RoPE re-rotation for cache merges.
#
# transformers applies rotary embedding BEFORE writing to the cache (attention
# calls apply_rotary_pos_emb first and only then updates the past key values),
# so a cached key for token i of a fragment encodes absolute position i OF THAT
# FRAGMENT. Concatenating fragment 2 behind fragment 1 moves its keys to slots
# L1..L1+L2-1 while their phase still says 0..L2-1. V is never rotated, which is
# why a naive merge leaves V bit-exact against a reference while K diverges --
# the fault is positional phase and nothing else.
#
# Fixing it means rotating each fragment forward by the offset it lands at. Per
# pair the rotation composes exactly, R(a) then R(b) == R(a+b), which is what
# makes this a rewrite of phase rather than an approximation.
#
# That holds for every rope type whose inv_freq is fixed at init. llama3 and yarn
# rescale the frequencies, but only once, so they compose too. dynamic and
# longrope pick new frequencies as the sequence grows, so they are left out.
_COMPOSABLE_ROPE_TYPES = ("default", "linear", "llama3", "yarn")

# Models whose cached keys _rope_shift is known to rotate correctly in every layer.
# test_kv.py checks each one against transformers. The list is explicit because
# other models store keys differently while exposing the same rotary_emb.inv_freq:
# glm, cohere, helium and ernie4_5 pair neighbouring channels instead of the two
# halves, deepseek_v3 puts the rotated channels last, smollm3 and exaone4 have
# layers without RoPE, and gemma3 has a second set of frequencies. Rotating those
# would corrupt the keys, so they are left alone.
_SUPPORTED_MODEL_TYPES = (
    "gemma",
    "gemma2",
    "gpt_oss",
    "granite",
    "llama",
    "mistral",
    "mixtral",
    "nemotron",
    "olmo",
    "olmo2",
    "phi",
    "phi3",
    "qwen2",
    "qwen2_moe",
    "qwen3",
    "qwen3_moe",
    "stablelm",
    "starcoder2",
)


def _rope_inv_freq_and_type(model) -> tuple:
    """(inv_freq, rope_type) for a HF causal LM, or (None, reason) if unavailable.

    Reads the rotary embedding's own buffer rather than recomputing from config,
    so any scaling already applied at init is respected.
    """
    rotary = getattr(getattr(model, "model", None), "rotary_emb", None)
    if rotary is None:
        rotary = getattr(model, "rotary_emb", None)
    if rotary is None or getattr(rotary, "inv_freq", None) is None:
        return None, "model exposes no rotary_emb.inv_freq"
    rope_type = getattr(rotary, "rope_type", None)
    if rope_type is None:
        params = getattr(getattr(model, "config", None), "rope_parameters", None)
        rope_type = (params or {}).get("rope_type", "default")
    return rotary.inv_freq, rope_type


def _rope_shift(keys, delta: int, inv_freq):
    """Rotate already-RoPE'd keys forward by `delta` absolute positions.

    ``keys`` is [..., seq, head_dim] and ``inv_freq`` is [rotary_dim / 2]. Only
    the first ``rotary_dim`` channels are rotated, so models with a partial
    rotary factor are handled by construction.

    The delta rotation deliberately uses UNSCALED cos/sin. On a model with
    ``attention_scaling != 1`` (YaRN-style) the stored key is already ``s * R(m) k``;
    rotating with the scale reapplied would produce ``s^2``.
    """
    import torch

    rotary_dim = int(inv_freq.shape[-1]) * 2
    if rotary_dim > keys.shape[-1]:
        raise ValueError(f"inv_freq implies rotary_dim={rotary_dim} but head_dim={keys.shape[-1]}")
    rot, passthrough = keys[..., :rotary_dim], keys[..., rotary_dim:]

    freq = inv_freq.to(device=keys.device, dtype=torch.float32) * float(delta)
    ang = torch.cat([freq, freq], dim=-1)
    cos, sin = ang.cos().to(keys.dtype), ang.sin().to(keys.dtype)

    half = rotary_dim // 2
    x1, x2 = rot[..., :half], rot[..., half:]
    rotated = torch.cat([-x2, x1], dim=-1)
    out = rot * cos + rotated * sin
    return out if passthrough.numel() == 0 else torch.cat([out, passthrough], dim=-1)


class KVCacheMemory(BaseActMemory):
    """
    Key-Value Cache Memory for activation memories.
    This memory type is designed to store and retrieve key-value caches.
    """

    @require_python_package(
        import_name="torch",
        install_link="https://pytorch.org/get-started/locally/",
    )
    def __init__(self, config: KVCacheMemoryConfig) -> None:
        """Initialize the KV Cache Memory with a configuration."""
        self.config = config
        self.llm = LLMFactory.from_config(config.extractor_llm)
        self.kv_cache_memories: dict[str, KVCacheItem] = {}

    def extract(self, text: str) -> KVCacheItem:
        """Extract memory based on the text.

        Uses the LLM to build KV caches from the provided text.

        Args:
            text: Input text to extract memory from

        Returns:
            Extracted memory item
        """
        # Build KV cache from the text using the LLM
        kv_cache = self.llm.build_kv_cache(text)

        # Create a KVCacheItem with the extracted cache
        cache_item = KVCacheItem(
            memory=kv_cache,
            metadata={"source_text": text, "extracted_at": datetime.now().isoformat()},
        )

        return cache_item

    def add(self, memories: list[KVCacheItem]) -> None:
        """Add memories to the KV cache memory.

        Args:
            memories: List of KVCacheItem to add
        """
        for memory in memories:
            # A stored cache belongs to the memory: it must not be treated as
            # an owned copy, otherwise the model would append to it in place.
            _mark_cache_as_stored(memory.memory)
            self.kv_cache_memories[memory.id] = memory

    def get_cache(self, cache_ids: list[str]) -> DynamicCache | None:
        """Merge multiple KV caches into a single cache.

        Args:
            cache_ids: List of cache IDs to merge

        Returns:
            Merged DynamicCache or None if no caches found
        """
        caches_to_merge = []
        for cache_id in cache_ids:
            cache_item = self.kv_cache_memories.get(cache_id)
            if cache_item and cache_item.memory:
                caches_to_merge.append(cache_item.memory)

        if not caches_to_merge:
            return None

        return self._concat_caches(caches_to_merge)

    def get(self, memory_id: str) -> KVCacheItem | None:
        """Get a memory by its ID.

        Args:
            memory_id: ID of the memory to retrieve

        Returns:
            Memory dictionary or None if not found
        """
        return self.kv_cache_memories.get(memory_id)

    def get_by_ids(self, memory_ids: list[str]) -> list[KVCacheItem | None]:
        """Get memories by their IDs.

        Args:
            memory_ids: List of memory IDs to retrieve

        Returns:
            List of memory dictionaries or None for missing ones
        """
        results = []
        for memory_id in memory_ids:
            memory = self.get(memory_id)
            results.append(memory)
        return results

    def get_all(self) -> list[KVCacheItem]:
        """Get all memories.

        Returns:
            List of all KVCacheItems in the memory
        """
        return list(self.kv_cache_memories.values())

    def delete(self, memory_ids: list[str]) -> None:
        """Delete memories by their IDs.

        Args:
            memory_ids: List of memory IDs to delete
        """
        for memory_id in memory_ids:
            self.kv_cache_memories.pop(memory_id, None)

    def delete_all(self) -> None:
        """Delete all memories."""
        self.kv_cache_memories.clear()

    def from_textual_memory(self, mem: TextualMemoryItem) -> KVCacheItem:
        """
        Convert a TextualMemoryItem to a KVCacheItem.
        This method extracts the key-value cache from the textual memory.
        """
        # Build KV cache from the textual memory content
        kv_cache = self.llm.build_kv_cache(mem.memory)
        return KVCacheItem(memory=kv_cache, metadata=mem.metadata.model_dump())

    def load(self, dir: str) -> None:
        """Load memories from os.path.join(dir, self.config.memory_filename)

        Args:
            dir (str): The directory containing the memory files.
        """
        import torch

        file_path = os.path.join(dir, self.config.memory_filename)

        if not os.path.exists(file_path):
            # If file doesn't exist, start with empty memories
            return

        try:
            # Allow loading DynamicCache and KVCacheItem types
            torch.serialization.add_safe_globals([DynamicCache, KVCacheItem])

            with open(file_path, "rb") as f:
                data = pickle.load(f)

            if isinstance(data, dict):
                # Load memories, handle both old and new formats
                if "kv_cache_memories" in data:
                    memories = data["kv_cache_memories"]
                    if isinstance(memories, list):
                        # Convert list to dict format
                        self.kv_cache_memories = {item.id: item for item in memories}
                    else:
                        self.kv_cache_memories = memories
                else:
                    # Reset to empty if no memories in data
                    self.kv_cache_memories = {}
            elif isinstance(data, list):
                # Backward compatibility: convert list to dict
                self.kv_cache_memories = {item.id: item for item in data}
            else:
                # Reset to empty if data format is unexpected
                self.kv_cache_memories = {}

        except (EOFError, pickle.UnpicklingError, Exception):
            # If loading fails, start with empty memories
            self.kv_cache_memories = {}

    def dump(self, dir: str) -> None:
        """Dump memories to os.path.join(dir, self.config.memory_filename)

        Args:
            dir (str): The directory where the memory files will be saved.
        """
        file_path = os.path.join(dir, self.config.memory_filename)

        # Create directory if it doesn't exist
        os.makedirs(dir, exist_ok=True)

        # Prepare data to save (only memories)
        data = {"kv_cache_memories": self.kv_cache_memories}

        with open(file_path, "wb") as f:
            pickle.dump(data, f, protocol=pickle.HIGHEST_PROTOCOL)

    def _merge_inv_freq(self):
        """inv_freq to re-rotate merged fragments with, or None to skip.

        Returns None -- and warns -- when the model is unreachable, is not a type
        the rotation was verified for, or uses a rope schedule whose rotations do
        not compose. Skipping reproduces the previous
        (incorrect) behaviour rather than raising, so this change cannot break a
        working deployment; the warning makes the case visible instead of silent.
        """
        model = getattr(self.llm, "model", None)
        if model is None:
            logger.warning(
                "Merging KV cache fragments without positional re-rotation: the "
                "configured LLM exposes no local model, so the rotary frequencies "
                "are unavailable. Merged fragments after the first will carry the "
                "phase of their original positions."
            )
            return None

        model_type = getattr(getattr(model, "config", None), "model_type", None)
        if model_type not in _SUPPORTED_MODEL_TYPES:
            logger.warning(
                "Merging KV cache fragments without positional re-rotation: it has not "
                "been verified for model_type %r. Merged fragments after the first will "
                "carry the phase of their original positions.",
                model_type,
            )
            return None

        inv_freq, rope_type = _rope_inv_freq_and_type(model)
        if inv_freq is None:
            logger.warning(
                "Merging KV cache fragments without positional re-rotation: %s.",
                rope_type,
            )
            return None
        if rope_type not in _COMPOSABLE_ROPE_TYPES:
            logger.warning(
                "Merging KV cache fragments without positional re-rotation: rope_type "
                "%r recomputes its frequencies as the sequence grows, so a delta "
                "rotation does not compose and re-rotating would be wrong in a "
                "different way. Build a single cache for this model instead of "
                "merging fragments.",
                rope_type,
            )
            return None
        return inv_freq

    @staticmethod
    def _rerotate_fragments(keys: list, inv_freq) -> list:
        """Shift each fragment's keys to the offset it lands at after concat.

        Fragment 0 keeps its phase; fragment k is rotated forward by the summed
        length of everything before it. A no-op when inv_freq is None.
        """
        if inv_freq is None:
            return keys
        out, offset = [], 0
        for frag in keys:
            out.append(frag if offset == 0 else _rope_shift(frag, offset, inv_freq))
            offset += frag.shape[-2]
        return out

    def _concat_caches(self, caches: list[DynamicCache]) -> DynamicCache:
        """
        Faster concat merge: for each layer, gather all caches' tensors
        and do a single torch.cat per layer.
        """
        import torch

        assert caches, "Need at least one cache"
        if len(caches) == 1:
            # Hand out an independent copy: the stored cache must stay read-only,
            # otherwise the model appends the generated tokens to it in place.
            return clone_dynamic_cache(caches[0])

        inv_freq = self._merge_inv_freq()
        merged = DynamicCache()

        # Check for new structure (layers)
        if hasattr(caches[0], "layers"):
            num_layers = len(caches[0].layers)

            # Ensure merged has layers attribute and populate it
            if not hasattr(merged, "layers"):
                merged.layers = []

            if num_layers > 0:
                # Get the class of the layer from the first cache
                # We assume all caches use the same layer class
                layer_cls = type(caches[0].layers[0])

                # Populate merged.layers
                while len(merged.layers) < num_layers:
                    merged.layers.append(layer_cls())

            for layer in range(num_layers):
                # gather all K and V for this layer
                keys = [c.layers[layer].keys for c in caches]
                vals = [c.layers[layer].values for c in caches]
                # re-rotate each fragment to the position it will occupy
                keys = self._rerotate_fragments(keys, inv_freq)
                # single concat per layer
                concat_keys = torch.cat(keys, dim=-2)
                concat_vals = torch.cat(vals, dim=-2)
                merged_layer = merged.layers[layer]
                # From transformers>=4.57, DynamicLayer.get_seq_length() and
                # DynamicLayer.update() gate on the `is_initialized` flag,
                # which is only flipped inside `lazy_initialization`. Bare
                # `layer_cls()` construction plus direct attribute assignment
                # leaves the flag False, so the merged cache reports length 0
                # and DynamicLayer.update() silently overwrites `.keys` /
                # `.values` with empty tensors on the first forward pass
                # (see issue #2313). Route through the public
                # lazy_initialization path so dtype / device / is_initialized
                # are set exactly as upstream expects, then overwrite the
                # tensors with the merged content. The hasattr guard leaves
                # older layer classes (without lazy_initialization) untouched.
                if hasattr(merged_layer, "lazy_initialization") and not getattr(
                    merged_layer, "is_initialized", False
                ):
                    merged_layer.lazy_initialization(concat_keys)
                merged_layer.keys = concat_keys
                merged_layer.values = concat_vals

        # Check for old structure (key_cache)
        elif hasattr(caches[0], "key_cache"):
            num_layers = len(caches[0].key_cache)

            for layer in range(num_layers):
                # gather all K and V for this layer
                keys = [c.key_cache[layer] for c in caches]
                vals = [c.value_cache[layer] for c in caches]
                # re-rotate each fragment to the position it will occupy
                keys = self._rerotate_fragments(keys, inv_freq)
                # single concat per layer
                merged.key_cache.append(torch.cat(keys, dim=-2))
                merged.value_cache.append(torch.cat(vals, dim=-2))

        else:
            raise AttributeError(
                "DynamicCache object has neither 'layers' nor 'key_cache' attributes"
            )

        # The merged cache is built from freshly concatenated tensors, so it
        # shares nothing with the stored caches: it is an owned copy as well.
        setattr(merged, _OWNED_CACHE_MARKER, True)

        return merged


def _clone_tensor(tensor: Any) -> Any:
    """Clone a cache tensor, keeping ``None`` as ``None``."""
    if tensor is None:
        return None
    return tensor.clone()


def _clone_cache_layer(layer: Any) -> Any:
    """
    Copy a single cache layer without sharing any tensor with the original.

    The layer object itself is shallow-copied so that all non-tensor state
    (e.g. the cumulative sequence length tracked by newer ``transformers``
    versions) is preserved, while every key/value tensor is replaced by an
    independent clone.
    """
    cloned = copy.copy(layer)
    for attribute in ("keys", "key_cache", "values", "value_cache"):
        tensor = getattr(layer, attribute, None)
        if tensor is not None:
            setattr(cloned, attribute, _clone_tensor(tensor))
    return cloned


def clone_dynamic_cache(cache: DynamicCache) -> DynamicCache:
    """
    Return an independent copy of a ``DynamicCache``.

    ``transformers`` appends the newly generated key/value tensors **in place**
    to the cache object it is given (``DynamicLayer.update`` rebinds
    ``keys``/``values`` on the very same layer object). When the cache handed
    to the model is the object stored in the activation memory, every chat turn
    permanently grows the stored activation memory, and the growth is written
    back to disk on the next dump.

    The returned cache shares no tensor with the original, so it can safely be
    passed to the model. Both cache layouts are supported:

    * ``transformers < 4.55``: ``key_cache`` / ``value_cache`` lists;
    * ``transformers >= 4.55``: a ``layers`` list whose layers carry either
      ``keys`` / ``values`` or ``key_cache`` / ``value_cache``.

    The copy is marked as an owned copy (see :func:`is_owned_cache`), so the
    model boundary does not copy it a second time when it is handed to a
    model that appends to it in place.

    Args:
        cache: The cache to copy.

    Returns:
        DynamicCache: A copy that does not share any tensor with ``cache``.
    """
    layers = getattr(cache, "layers", None)
    if layers is not None:
        # The modern layout. The check is on the attribute itself and not on
        # its content: an empty cache still has to be copied into an
        # independent one, because the model appends its first layer to the
        # cache it receives.
        cloned = copy.copy(cache)
        cloned.layers = [_clone_cache_layer(layer) for layer in layers]
        setattr(cloned, _OWNED_CACHE_MARKER, True)
        return cloned

    key_cache = getattr(cache, "key_cache", None)
    value_cache = getattr(cache, "value_cache", None)
    if key_cache is not None or value_cache is not None:
        # The legacy layout, where the tensors live in two flat lists.
        cloned = copy.copy(cache)
        if key_cache is not None:
            cloned.key_cache = [_clone_tensor(tensor) for tensor in key_cache]
        if value_cache is not None:
            cloned.value_cache = [_clone_tensor(tensor) for tensor in value_cache]
        setattr(cloned, _OWNED_CACHE_MARKER, True)
        return cloned

    raise AttributeError("DynamicCache object has neither 'layers' nor 'key_cache' attributes")


def move_dynamic_cache_htod(dynamic_cache: DynamicCache, device: str) -> DynamicCache:
    """
    Move DynamicCache from CPU to GPU device.
    Compatible with both old and new transformers versions.

    In SimpleMemChat.run(), if self.config.enable_activation_memory is enabled,
    we load serialized kv cache from a [class KVCacheMemory] object, which has a kv_cache_memories on CPU.
    So before inferring with DynamicCache, we should move it to GPU in-place first.
    """
    # Handle compatibility between old and new transformers versions
    if hasattr(dynamic_cache, "layers"):
        # New version: use layers attribute
        for layer in dynamic_cache.layers:
            if hasattr(layer, "key_cache") and layer.key_cache is not None:
                layer.key_cache = layer.key_cache.to(device, non_blocking=True)
            if hasattr(layer, "value_cache") and layer.value_cache is not None:
                layer.value_cache = layer.value_cache.to(device, non_blocking=True)
            elif hasattr(layer, "keys") and hasattr(layer, "values"):
                # Alternative attribute names in some versions
                if layer.keys is not None:
                    layer.keys = layer.keys.to(device, non_blocking=True)
                if layer.values is not None:
                    layer.values = layer.values.to(device, non_blocking=True)
    elif hasattr(dynamic_cache, "key_cache") and hasattr(dynamic_cache, "value_cache"):
        # Old version: use key_cache and value_cache attributes
        for i in range(len(dynamic_cache.key_cache)):
            if dynamic_cache.key_cache[i] is not None:
                dynamic_cache.key_cache[i] = dynamic_cache.key_cache[i].to(
                    device, non_blocking=True
                )
            if dynamic_cache.value_cache[i] is not None:
                dynamic_cache.value_cache[i] = dynamic_cache.value_cache[i].to(
                    device, non_blocking=True
                )
    return dynamic_cache
