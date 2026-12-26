"""Retained ownership can be released in downstream service order."""

import pytest

from ns.packet.packet import Packet
from ns.utils.retained_store import RetainedStore, remove_packet


def test_release_by_identity_preserves_admission_order() -> None:
    store = RetainedStore()
    first, selected, last = (Packet(0, 512, 7) for _ in range(3))
    for packet in (first, selected, last):
        assert store.put(packet) is None
    assert store.items == [first, selected, last]
    assert remove_packet(store, selected) is selected
    assert store.items == [first, last]
    with pytest.raises(ValueError, match="retained"):
        store.get(selected)
    assert store.get() is first
    assert store.get(last) is last
    assert store.items == []
