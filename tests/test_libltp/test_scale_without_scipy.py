"""A serial sink host installs the `serial` extra, which has no scipy; the
sink scales a frame of the wrong length to its strip all the same."""

import sys

import numpy as np

from libltp import scale_buffer


def test_strip_scaling_needs_no_scipy(monkeypatch):
    # None in sys.modules makes the import raise ImportError.
    monkeypatch.setitem(sys.modules, "scipy", None)
    monkeypatch.setitem(sys.modules, "scipy.ndimage", None)
    source = np.array([[0, 0, 0], [200, 100, 50]], dtype=np.uint8)
    result = scale_buffer(source, (3,), mode="fit")
    assert result.tolist() == [[0, 0, 0], [100, 50, 25], [200, 100, 50]]
