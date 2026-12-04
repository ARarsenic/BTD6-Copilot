"""Time units and frame decoding shared by live and offline workflows."""

MS = 1_000_000
SECOND = 1_000 * MS


def load_image(path):
    import cv2
    import numpy as np

    image = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"Could not decode {path}")
    return image
