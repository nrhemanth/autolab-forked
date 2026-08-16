# Reference copy of a manual homing script from the real Mara repo -- not used
# by this pipeline; imports (hardware.kamome, hardware.ocean_HDX) don't resolve here.
# move to A1 and back to  home
from hardware.kamome import Kamome
from hardware.ocean_HDX import OceanHDX

DEFAULT_PORT = "COM3"
PLATE_TYPE = "Thinfilm_20"
SAMPLE_WELLS = [f"{row}{col}" for row in "ABCD" for col in range(1, 5)]  # A1..D4, 16 samples


with Kamome(DEFAULT_PORT) as gantry:
    gantry.check_connection()
    gantry.move_to_well("A1")
    gantry.home()
