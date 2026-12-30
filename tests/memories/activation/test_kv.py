import logging

from unittest.mock import MagicMock

import pytest

from transformers import DynamicCache

from memos.configs.memory import KVCacheMemoryConfig
from memos.memories.activation.item import KVCacheItem
from memos.memories.activation.kv import (
    _SUPPORTED_MODEL_TYPES,
    KVCacheMemory,
    clone_dynamic_cache,
    is_owned_cache,
)
from tests.utils import (
    dynamic_cache_key_tensors,
    dynamic_cache_layer_count,
    dynamic_cache_seq_len,
    make_dynamic_cache,
)


# The KV cache is a torch structure; skip the whole module where torch is
# not installed instead of failing the collection of the test suite.
torch = pytest.importorskip("torch")


@pytest.fixture
def dummy_config():
    # Minimal config mock for KVCacheMemory
    config = MagicMock(spec=KVCacheMemoryConfig)
    config.extractor_llm = MagicMock()
    config.memory_filename = "test_kv_cache.pkl"
    return config


@pytest.fixture
def kv_memory(dummy_config):
    # Patch LLMFactory to avoid real LLM calls
    with pytest.MonkeyPatch.context() as m:
        from memos.llms import factory

        m.setattr(
            factory.LLMFactory,
            "from_config",
            lambda cfg: MagicMock(build_kv_cache=lambda x: DynamicCache()),
        )
        yield KVCacheMemory(dummy_config)


def make_filled_cache():
    # Create a DynamicCache with at least one dummy tensor layer
    return make_dynamic_cache(seq_len=3)


def test_extract_and_add_and_get(kv_memory):
    # Test extract, add, and get functionality
    item = kv_memory.extract("hello world")
    assert isinstance(item, KVCacheItem)
    assert isinstance(item.memory, DynamicCache)
    kv_memory.add([item])
    got = kv_memory.get(item.id)
    assert got is item


def test_get_cache_merge(kv_memory):
    # Test merging multiple KVCacheItems into a single DynamicCache
    item1 = KVCacheItem(memory=make_filled_cache())
    item2 = KVCacheItem(memory=make_filled_cache())
    kv_memory.add([item1, item2])
    merged = kv_memory.get_cache([item1.id, item2.id])
    assert isinstance(merged, DynamicCache)
    # Check the number of layers in merged cache
    assert dynamic_cache_layer_count(merged) == 1


def test_concat_layer_reports_initialized_and_full_seq_length(kv_memory):
    """Merged caches retain their full sequence through the first update (#2313)."""
    seq_len = 5
    item1 = KVCacheItem(memory=make_dynamic_cache(seq_len=seq_len))
    item2 = KVCacheItem(memory=make_dynamic_cache(seq_len=seq_len))
    kv_memory.add([item1, item2])

    merged = kv_memory.get_cache([item1.id, item2.id])
    assert merged is not None
    assert dynamic_cache_layer_count(merged) == 1
    assert merged.get_seq_length() == 2 * seq_len

    merged.update(torch.zeros(1, 2, 1, 4), torch.ones(1, 2, 1, 4), 0)
    assert merged.get_seq_length() == 2 * seq_len + 1
    assert item1.memory.get_seq_length() == seq_len
    assert item2.memory.get_seq_length() == seq_len


def test_delete_and_get_all(kv_memory):
    # Test delete and get_all functionality
    item = KVCacheItem(memory=make_filled_cache())
    kv_memory.add([item])
    assert item in kv_memory.get_all()
    kv_memory.delete([item.id])
    assert kv_memory.get(item.id) is None
    kv_memory.add([item])
    kv_memory.delete_all()
    assert kv_memory.get_all() == []


def test_from_textual_memory(kv_memory):
    # Test conversion from textual memory to KVCacheItem
    class DummyTextualMemory:
        memory = "foo"
        metadata = MagicMock(model_dump=lambda: {"bar": 1})

    item = kv_memory.from_textual_memory(DummyTextualMemory())
    assert isinstance(item, KVCacheItem)
    assert item.metadata["bar"] == 1


def test_clone_dynamic_cache_does_not_share_tensors():
    # A clone must not share any tensor with the original: transformers appends
    # the generated tokens to the cache object in place.
    cache = make_filled_cache()
    cloned = clone_dynamic_cache(cache)

    assert cloned is not cache
    assert dynamic_cache_layer_count(cloned) == dynamic_cache_layer_count(cache)

    original_keys = dynamic_cache_key_tensors(cache)[0]
    cloned_keys = dynamic_cache_key_tensors(cloned)[0]
    assert cloned_keys is not original_keys
    assert cloned_keys.data_ptr() != original_keys.data_ptr()
    assert torch.equal(cloned_keys, original_keys)

    # The copy still reports the same number of cached tokens, i.e. the layer
    # state (such as the initialization flag) survives the copy.
    assert cloned.get_seq_length() == cache.get_seq_length()

    # Appending to the clone (what a model does) leaves the original untouched.
    cloned.update(torch.zeros(1, 2, 1, 4), torch.ones(1, 2, 1, 4), 0)
    assert dynamic_cache_seq_len(cloned) == 4
    assert dynamic_cache_seq_len(cache) == 3
    assert cloned.get_seq_length() == 4
    assert cache.get_seq_length() == 3


def test_get_cache_single_item_returns_independent_copy(kv_memory):
    # The stored cache must never be handed out: the model appends the
    # generated tokens to the cache it receives, in place.
    item = KVCacheItem(memory=make_filled_cache())
    kv_memory.add([item])

    cached = kv_memory.get_cache([item.id])

    assert cached is not None
    assert cached is not item.memory
    assert dynamic_cache_seq_len(cached) == 3

    cached.update(torch.zeros(1, 2, 1, 4), torch.ones(1, 2, 1, 4), 0)

    assert dynamic_cache_seq_len(cached) == 4
    assert dynamic_cache_seq_len(item.memory) == 3


def test_clone_dynamic_cache_handles_empty_cache():
    # An empty cache has to be copied into an independent empty cache: the
    # model appends its first layer to the cache it receives, and that append
    # must not reach the stored cache.
    cache = DynamicCache()
    cloned = clone_dynamic_cache(cache)

    assert cloned is not cache
    assert dynamic_cache_layer_count(cloned) == 0
    assert dynamic_cache_layer_count(cache) == 0

    cloned.update(torch.zeros(1, 2, 1, 4), torch.ones(1, 2, 1, 4), 0)

    assert dynamic_cache_layer_count(cloned) == 1
    assert dynamic_cache_layer_count(cache) == 0
    assert cache.get_seq_length() == 0


def test_get_cache_merge_does_not_alias_inputs(kv_memory):
    # Merging concatenates the inputs into new tensors; the stored caches
    # stay untouched.
    item1 = KVCacheItem(memory=make_filled_cache())
    item2 = KVCacheItem(memory=make_filled_cache())
    kv_memory.add([item1, item2])

    merged = kv_memory.get_cache([item1.id, item2.id])

    assert merged is not None
    assert dynamic_cache_layer_count(merged) == 1
    # Two caches of 3 tokens each are merged into a single 6-token layer.
    assert dynamic_cache_seq_len(merged) == 6

    merged.update(torch.zeros(1, 2, 1, 4), torch.ones(1, 2, 1, 4), 0)

    assert dynamic_cache_seq_len(item1.memory) == 3
    assert dynamic_cache_seq_len(item2.memory) == 3


def test_clone_dynamic_cache_handles_legacy_layout():
    # transformers < 4.55 keeps the tensors in the flat "key_cache" and
    # "value_cache" lists instead of per-layer objects.
    class LegacyCache:
        def __init__(self):
            self.key_cache = [torch.zeros(1, 2, 3, 4)]
            self.value_cache = [torch.ones(1, 2, 3, 4)]

    cache = LegacyCache()
    cloned = clone_dynamic_cache(cache)

    assert cloned is not cache
    assert cloned.key_cache[0] is not cache.key_cache[0]
    assert cloned.key_cache[0].data_ptr() != cache.key_cache[0].data_ptr()
    assert torch.equal(cloned.key_cache[0], cache.key_cache[0])
    assert cloned.value_cache[0].data_ptr() != cache.value_cache[0].data_ptr()
    assert torch.equal(cloned.value_cache[0], cache.value_cache[0])
    # The copy of a legacy cache is an owned copy as well.
    assert is_owned_cache(cloned)
    assert not is_owned_cache(cache)


def test_clone_dynamic_cache_prefers_the_layers_layout():
    # A cache that exposes the modern "layers" layout next to the legacy
    # "key_cache"/"value_cache" aliases must be copied through the modern
    # layout: the model appends its layers to "layers", so that list must not
    # be shared with the original.
    class CacheWithLegacyAliases:
        def __init__(self):
            self.layers = []
            self.key_cache = []
            self.value_cache = []

        def update(self, key_states, value_states, layer_idx):
            self.layers.append(layer_idx)

    cache = CacheWithLegacyAliases()
    cloned = clone_dynamic_cache(cache)

    assert cloned is not cache
    assert cloned.layers is not cache.layers

    cloned.update(None, None, 0)

    assert cache.layers == []


def test_clone_dynamic_cache_copies_layers_with_legacy_attribute_names():
    # Some transformers versions expose "key_cache"/"value_cache" on the layer
    # objects instead of "keys"/"values"; both variants have to be copied.
    class LegacyLayer:
        def __init__(self):
            self.key_cache = torch.zeros(1, 2, 3, 4)
            self.value_cache = torch.ones(1, 2, 3, 4)

    class LayeredCache:
        def __init__(self):
            self.layers = [LegacyLayer()]

    cache = LayeredCache()
    cloned = clone_dynamic_cache(cache)

    assert cloned is not cache
    assert cloned.layers[0] is not cache.layers[0]
    assert cloned.layers[0].key_cache.data_ptr() != cache.layers[0].key_cache.data_ptr()
    assert torch.equal(cloned.layers[0].key_cache, cache.layers[0].key_cache)
    assert cloned.layers[0].value_cache.data_ptr() != cache.layers[0].value_cache.data_ptr()
    assert torch.equal(cloned.layers[0].value_cache, cache.layers[0].value_cache)


def test_clone_dynamic_cache_hands_out_an_owned_copy():
    # A clone is an owned copy: it shares no tensor with the original, so the
    # caller may hand it to a model that appends to it in place. The model
    # boundary uses that ownership to avoid copying it a second time.
    cache = make_filled_cache()
    cloned = clone_dynamic_cache(cache)

    assert is_owned_cache(cloned)
    assert not is_owned_cache(cache)


def test_get_cache_hands_out_an_owned_copy(kv_memory):
    # The cache the memory hands out is an owned copy; the stored cache is not.
    item = KVCacheItem(memory=make_filled_cache())
    kv_memory.add([item])

    cached = kv_memory.get_cache([item.id])

    assert is_owned_cache(cached)
    assert not is_owned_cache(item.memory)


def test_get_cache_merge_hands_out_an_owned_copy(kv_memory):
    # The merged cache is built from freshly concatenated tensors, so it is an
    # owned copy as well.
    item1 = KVCacheItem(memory=make_filled_cache())
    item2 = KVCacheItem(memory=make_filled_cache())
    kv_memory.add([item1, item2])

    merged = kv_memory.get_cache([item1.id, item2.id])

    assert is_owned_cache(merged)
    assert not is_owned_cache(item1.memory)
    assert not is_owned_cache(item2.memory)


def test_stored_cache_is_never_an_owned_copy(kv_memory):
    # A cache that is stored in the memory belongs to the memory: storing an
    # already owned copy back must drop the ownership, otherwise the model
    # would append to the stored cache in place.
    item = KVCacheItem(memory=make_filled_cache())
    kv_memory.add([item])

    cached = kv_memory.get_cache([item.id])
    assert is_owned_cache(cached)

    kv_memory.add([KVCacheItem(memory=cached, metadata=item.metadata)])

    assert not is_owned_cache(cached)


# --------------------------------------------------------------------------
# RoPE re-rotation on merge
# --------------------------------------------------------------------------


def _rope_reference(k_raw, positions, inv_freq):
    """Rotate raw keys to absolute `positions` using transformers' own kernel.

    Grounding the test against the library's implementation rather than a second
    copy of our own arithmetic -- otherwise the test only proves we are
    self-consistent.
    """
    from transformers.models.qwen2.modeling_qwen2 import apply_rotary_pos_emb

    ang = positions[:, None].float() * inv_freq[None, :].float()
    ang = torch.cat([ang, ang], dim=-1)
    cos, sin = ang.cos()[None], ang.sin()[None]
    kt = k_raw[None, None]
    _, out = apply_rotary_pos_emb(kt, kt, cos, sin)
    return out[0, 0]


def test_merge_rerotates_second_fragment_to_its_new_position(kv_memory):
    """A merged fragment must carry the phase of where it LANDS, not where it was built.

    transformers rotates keys before writing them to the cache, so a cached key
    for token i of a fragment encodes absolute position i *of that fragment*.
    Concatenating fragment 2 behind fragment 1 moves its keys to slots
    L1..L1+L2-1 while their phase still says 0..L2-1.

    This builds two fragments the way the model would, merges them, and compares
    against keys rotated directly at the positions they end up occupying, using
    transformers' own ``apply_rotary_pos_emb`` as the reference.

    Scope: this checks POSITIONAL PHASE only. Merging fragments remains an
    approximation of a single cache regardless, because each fragment's hidden
    states were computed without the others in context -- but that is a separate
    and much smaller error than a wholesale phase mismatch.
    """
    torch.manual_seed(0)
    head_dim, n_heads, l1, l2 = 8, 2, 5, 4
    inv_freq = 1_000_000.0 ** (-torch.arange(0, head_dim, 2).float() / head_dim)

    k_raw_1 = torch.randn(n_heads, l1, head_dim)
    k_raw_2 = torch.randn(n_heads, l2, head_dim)

    # what each fragment stores: rotated at ITS OWN positions, from 0
    frag1 = _rope_reference(k_raw_1, torch.arange(l1), inv_freq)[None]
    frag2 = _rope_reference(k_raw_2, torch.arange(l2), inv_freq)[None]

    # what a correct merge must produce: fragment 2 rotated at l1..l1+l2-1
    want = torch.cat(
        [
            _rope_reference(k_raw_1, torch.arange(l1), inv_freq)[None],
            _rope_reference(k_raw_2, torch.arange(l1, l1 + l2), inv_freq)[None],
        ],
        dim=-2,
    )

    c1, c2 = DynamicCache(), DynamicCache()
    c1.update(frag1, torch.zeros_like(frag1), 0)
    c2.update(frag2, torch.zeros_like(frag2), 0)

    # a model stub exposing only what the merge needs
    rotary = MagicMock()
    rotary.inv_freq = inv_freq
    rotary.rope_type = "default"
    model = MagicMock()
    model.config.model_type = "qwen2"
    model.model.rotary_emb = rotary
    kv_memory.llm.model = model

    merged = kv_memory._concat_caches([c1, c2])
    got = merged.layers[0].keys if hasattr(merged, "layers") else merged.key_cache[0]

    err = (got.float() - want.float()).abs().max().item()
    assert err < 1e-4, (
        f"merged keys differ from keys rotated at their landing positions by "
        f"{err:.3e}; fragment 2 is carrying the phase of positions 0..{l2 - 1} "
        f"instead of {l1}..{l1 + l2 - 1}"
    )


def _tiny_model(model_type, **overrides):
    """A small random model whose cached keys depend only on token and position.

    Zeroing the attention output stops tokens from mixing. The keys of every layer
    are then exact after a merge, so all layers can be compared, not just layer 0.
    """
    from transformers import CONFIG_MAPPING, AutoConfig, AutoModelForCausalLM

    if model_type not in CONFIG_MAPPING:
        pytest.skip(f"this transformers version has no {model_type}")
    torch.manual_seed(0)
    config = AutoConfig.for_model(
        model_type,
        **{
            "vocab_size": 64,
            "hidden_size": 32,
            "intermediate_size": 32,
            "moe_intermediate_size": 16,
            "shared_expert_intermediate_size": 16,
            "num_experts": 2,
            "num_local_experts": 2,
            "num_experts_per_tok": 1,
            "num_hidden_layers": 4,
            "num_attention_heads": 2,
            "num_key_value_heads": 2,
            "head_dim": 16,
            "max_position_embeddings": 256,
            "pad_token_id": 0,
            "bos_token_id": 1,
            "eos_token_id": 2,
            **overrides,
        },
    )
    model = AutoModelForCausalLM.from_config(config, attn_implementation="eager").eval()
    outputs = [
        module
        for name, module in model.named_modules()
        if name.endswith(("self_attn.o_proj", "self_attn.dense"))
    ]
    assert len(outputs) == 4, "every layer's attention output must be silenced"
    for module in outputs:
        torch.nn.init.zeros_(module.weight)
        if module.bias is not None:
            torch.nn.init.zeros_(module.bias)
    return model


def _prefill(model, tokens):
    with torch.no_grad():
        return model(tokens, use_cache=True, past_key_values=DynamicCache()).past_key_values


def _layer_keys(cache):
    if hasattr(cache, "layers"):
        return [layer.keys for layer in cache.layers]
    return list(cache.key_cache)


_LLAMA3_ROPE = {
    "rope_type": "llama3",
    "factor": 8.0,
    "low_freq_factor": 1.0,
    "high_freq_factor": 4.0,
    "original_max_position_embeddings": 64,
}
_YARN_ROPE = {"rope_type": "yarn", "factor": 4.0, "original_max_position_embeddings": 64}


@pytest.mark.parametrize(
    ("model_type", "overrides", "rope_type"),
    [
        # gpt_oss uses yarn out of the box
        (model_type, {}, "yarn" if model_type == "gpt_oss" else "default")
        for model_type in _SUPPORTED_MODEL_TYPES
    ]
    + [
        ("llama", {"rope_scaling": {"rope_type": "linear", "factor": 2.0}}, "linear"),
        ("llama", {"rope_scaling": _LLAMA3_ROPE}, "llama3"),
        ("llama", {"rope_scaling": _YARN_ROPE}, "yarn"),
    ],
)
def test_merge_matches_a_single_prefill(kv_memory, model_type, overrides, rope_type):
    """Merged keys must equal the keys of one prefill over the joined tokens."""
    model = _tiny_model(model_type, **overrides)
    assert model.model.rotary_emb.rope_type == rope_type
    kv_memory.llm.model = model

    tokens = torch.randint(3, 64, (1, 24))
    # three fragments, so the offsets have to accumulate
    fragments = [_prefill(model, part) for part in tokens.split([9, 7, 8], dim=-1)]

    got = _layer_keys(kv_memory._concat_caches(fragments))
    want = _layer_keys(_prefill(model, tokens))
    assert len(got) == len(want) == 4
    for got_keys, want_keys in zip(got, want, strict=True):
        torch.testing.assert_close(got_keys, want_keys, rtol=0, atol=1e-5)


@pytest.mark.parametrize("rope_scaling", [None, _LLAMA3_ROPE, _YARN_ROPE])
def test_model_reads_a_merged_cache_like_a_single_prefill(kv_memory, rope_scaling):
    """The next tokens' logits must match a run in which nothing was merged.

    One layer with its attention intact: its cached keys and values come straight
    from the embeddings, so the merged cache is exact and so are the logits.
    """
    from transformers import LlamaConfig, LlamaForCausalLM

    torch.manual_seed(0)
    config = LlamaConfig(
        vocab_size=64,
        hidden_size=32,
        intermediate_size=32,
        num_hidden_layers=1,
        num_attention_heads=2,
        num_key_value_heads=2,
        max_position_embeddings=256,
        rope_scaling=rope_scaling,
    )
    model = LlamaForCausalLM(config).eval()
    # large random weights, so the attention pattern really depends on position
    for parameter in model.parameters():
        torch.nn.init.normal_(parameter, std=0.5)
    kv_memory.llm.model = model

    tokens, question = torch.randint(3, 64, (1, 24)), torch.randint(3, 64, (1, 3))
    fragments = [_prefill(model, part) for part in tokens.split([9, 7, 8], dim=-1)]
    with torch.no_grad():
        got = model(question, past_key_values=kv_memory._concat_caches(fragments)).logits
        want = model(torch.cat([tokens, question], dim=-1)).logits[:, -3:]
    torch.testing.assert_close(got, want, rtol=1e-4, atol=1e-4)


@pytest.mark.parametrize("model_type", ["cohere", "glm"])
def test_merge_leaves_unverified_models_alone(kv_memory, caplog, model_type):
    """These models lay out rotated keys differently, so rotating would corrupt them."""
    model = _tiny_model(model_type)
    kv_memory.llm.model = model
    fragments = [_prefill(model, part) for part in torch.randint(3, 64, (1, 9)).split([5, 4], -1)]
    plain = [torch.cat(keys, dim=-2) for keys in zip(*map(_layer_keys, fragments), strict=True)]

    with caplog.at_level(logging.WARNING, logger="memos.memories.activation.kv"):
        merged = kv_memory._concat_caches(fragments)

    assert all(torch.equal(a, b) for a, b in zip(_layer_keys(merged), plain, strict=True))
    assert any("has not been verified" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("rope_type", ["dynamic", "longrope"])
def test_merge_refuses_to_rerotate_non_composing_rope(kv_memory, caplog, rope_type):
    """A rope schedule that recomputes with length must not be silently re-rotated.

    Dynamic/NTK and longrope change the frequencies as the sequence grows, so
    R(a) then R(b) != R(a+b) and a delta rotation would be wrong in a *different*
    way. Skip and say so, rather than guessing.
    """
    rotary = MagicMock()
    rotary.inv_freq = torch.ones(4)
    rotary.rope_type = rope_type
    model = MagicMock()
    model.config.model_type = "llama"
    model.model.rotary_emb = rotary
    kv_memory.llm.model = model

    c1, c2 = make_dynamic_cache(seq_len=3), make_dynamic_cache(seq_len=2)
    with caplog.at_level(logging.WARNING, logger="memos.memories.activation.kv"):
        merged = kv_memory._concat_caches([c1, c2])

    assert merged.get_seq_length() == 5, "the fragments should still be concatenated"
    assert any("does not compose" in r.getMessage() for r in caplog.records), (
        f"no warning about the non-composing schedule; got "
        f"{[r.getMessage() for r in caplog.records]}"
    )
