import numpy as np
import pytest

from backend.extraction.cell_segmenter import (
    segment_cells
)


def test_cell_count():

    image = np.full(
        (100, 100),
        255,
        dtype=np.uint8
    )

    cells = list(segment_cells(
        image,
        [10, 40, 70, 90],
        [10, 40, 70]
    ))

    assert len(cells) == 6


def test_cell_coordinates():

    image = np.full(
        (100, 100),
        255,
        dtype=np.uint8
    )

    cells = list(segment_cells(
        image,
        [10, 40, 70],
        [10, 40, 70]
    ))

    assert cells[0].bbox == (10, 10, 40, 40)
    assert cells[0].original_crop.shape == (30, 30)
    assert cells[0].inner_crop.size > 0


def test_invalid_grid():

    image = np.full(
        (100, 100),
        255,
        dtype=np.uint8
    )

    with pytest.raises(ValueError):

        list(segment_cells(
            image,
            [10, 40, 30],
            [10, 40, 70]
        ))


def test_blacked_out_cell_preserved():

    image = np.full(
        (100, 100),
        255,
        dtype=np.uint8
    )

    image[10:40, 10:40] = 0

    cells = list(segment_cells(
        image,
        [10, 40, 70],
        [10, 40, 70]
    ))

    assert np.all(cells[0].original_crop == 0)
    assert np.all(cells[0].inner_crop == 0)

    # The neighbouring empty cell remains empty.
    assert np.all(cells[1].original_crop == 255)