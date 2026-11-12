"""USB control for an Ocean Optics/Ocean Insight HDX spectrometer, via the
vendor OceanDirect Python SDK. Ported from the real Mara repo's
hardware/ocean_HDX.py, restructured with explicit connect()/close() (rather
than connecting in __init__) to match this package's other robot wrappers,
which open one session per worker process and reuse it for the whole run.

The OceanDirect SDK itself isn't a pip package -- it's a vendor installer
(Ocean Optics OceanDirect SDK) that lands in Program Files and registers
itself via a .pth file. This venv's .pth (site-packages/oceandirect_sdk.pth)
points at that same install, mirroring how the real Mara repo's venv does it.

capture_background() must be called once (probe capped / excitation off)
before any get_spectrum() call -- every spectrum after that is automatically
dark-corrected against it, the same way OceanView's Fluorescence app works:

    api.find_usb_devices() -> api.get_device_ids() -> api.open_device(id)
                            -> Spectrometer, already open
    device.set_stored_dark_spectrum(spectrum)  -> stash a background spectrum
    device.get_dark_corrected_spectrum2()      -> acquire + subtract stored background

Note: `find_usb_devices()` returns a device *count*, not a list of devices -
device handles come from `get_device_ids()` + `open_device(id)`.
"""

from __future__ import annotations

import getpass
import time
from dataclasses import dataclass

DEFAULT_INTEGRATION_TIME_US = 500_000  # 500 ms, matches pl_characterize.py


class OceanHDX:
    def __init__(self, integration_time_us: int = DEFAULT_INTEGRATION_TIME_US):
        self.integration_time_us = integration_time_us
        self._api = None
        self._device = None
        self._has_background = False
        self._blank_spectrum: list[float] | None = None

    def connect(self) -> None:
        # Imported here, not at module level, so the worker can still start
        # with MARA_SKIP_OCEAN_HDX=1 on a machine without the vendor SDK.
        from oceandirect.OceanDirectAPI import OceanDirectAPI

        self._api = OceanDirectAPI()
        self._api.find_usb_devices()
        device_ids = self._api.get_device_ids()
        if not device_ids:
            raise RuntimeError("No Ocean HDX device found over USB.")

        self._device = self._api.open_device(device_ids[0])
        # get_dark_corrected_spectrum2() does its own dark correction against
        # the stored background - the device's built-in ("legacy") electric
        # dark/nonlinearity correction must be off or the SDK raises
        # ERROR_DARK_NONLINEARITY_CORRECTION_CONFLICT.
        self._device.set_electric_dark_correction_usage(False)
        self._device.set_nonlinearity_correction_usage(False)
        self._device.set_integration_time(self.integration_time_us)

    def close(self) -> None:
        if self._device is not None:
            self._device.close_device()
            self._device = None
        if self._api is not None:
            self._api.shutdown()
            self._api = None

    def __enter__(self) -> "OceanHDX":
        self.connect()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def set_integration_time(self, integration_time_us: int) -> None:
        """Change the integration time. Invalidates the stored background
        (a dark spectrum is only valid at the integration time it was taken
        at), so capture_background() must be called again afterwards."""
        self._device.set_integration_time(integration_time_us)
        self.integration_time_us = integration_time_us
        self._has_background = False

    @property
    def has_background(self) -> bool:
        return self._has_background

    def get_wavelengths(self) -> list[float]:
        return self._device.get_wavelengths()

    def get_raw_spectrum(self) -> list[float]:
        """Acquire a spectrum with no background subtraction."""
        return self._device.get_formatted_spectrum()

    def capture_background(self) -> list[float]:
        """Acquire and store a dark/background spectrum - call this once
        during calibration (probe capped / excitation off), before measuring
        any samples."""
        background = self._device.get_formatted_spectrum()
        self._device.set_stored_dark_spectrum(background)
        self._has_background = True
        return background

    def get_spectrum(self) -> list[float]:
        """Acquire a spectrum with the stored background subtracted."""
        if not self._has_background:
            raise RuntimeError("No background captured yet - call capture_background() first.")
        return self._device.get_dark_corrected_spectrum2()

    def capture_blank(self) -> list[float]:
        """Acquire and store a blank/reference spectrum - call this with the
        excitation source on but no sample present (bare substrate), after
        capture_background() has already been called. Unlike
        capture_background() (which corrects for the detector's own
        dark/electronic noise regardless of excitation), this captures real
        optical contamination that only shows up with excitation on - stray
        excitation light reaching the detector, substrate autofluorescence,
        Raman peaks from the substrate/solvent. Not wired into get_spectrum()
        or anything else - callers that want it subtracted have to do so
        themselves against this stored spectrum."""
        if not self._has_background:
            raise RuntimeError("No background captured yet - call capture_background() first.")
        blank = self._device.get_dark_corrected_spectrum2()
        self._blank_spectrum = blank
        return blank

    def get_metadata(self) -> "OceanHDXMetadata":
        """Read the device's current acquisition settings - pass this to
        format_oceanview_txt() alongside a spectrum to write it out in
        OceanView's own .txt export format."""
        return OceanHDXMetadata(
            model=self._device.get_model(),
            serial_number=self._device.get_serial_number(),
            trigger_mode=self._device.get_trigger_mode(),
            integration_time_us=self._device.get_integration_time(),
            scans_to_average=self._device.get_scans_to_average(),
            nonlinearity_correction_enabled=self._device.get_nonlinearity_correction_usage(),
            boxcar_width=self._device.get_boxcar_width(),
            storing_dark_spectrum=self._has_background,
            num_pixels=self._device.get_spectrum_length(),
        )


@dataclass
class OceanHDXMetadata:
    """Snapshot of the device's acquisition settings, in the same terms
    OceanView's own .txt export reports them - see format_oceanview_txt()."""

    model: str
    serial_number: str
    trigger_mode: int
    integration_time_us: int
    scans_to_average: int
    nonlinearity_correction_enabled: bool
    boxcar_width: int
    storing_dark_spectrum: bool
    num_pixels: int


def _format_scientific(value: float) -> str:
    """Java/OceanView-style scientific notation - no leading zero in the
    exponent (e.g. "5.000000E-1"), unlike Python's own "%E" ("5.000000E-01")."""
    mantissa, _, exponent = f"{value:.6E}".partition("E")
    sign, digits = exponent[0], exponent[1:].lstrip("0") or "0"
    return f"{mantissa}E{sign}{digits}"


def format_oceanview_txt(
    filename: str,
    metadata: OceanHDXMetadata,
    wavelengths: list[float],
    intensities: list[float],
) -> str:
    """Render a spectrum as text in OceanView's own export format (header
    metadata block + ">>>>>Begin Spectral Data<<<<<" + space-separated
    wavelength/intensity rows, no column-heading row), so files saved by
    this codebase's acquisition scripts are readable by DataLab the same
    way files exported directly from OceanView are."""
    lines = [
        f"Data from {filename} Node",
        "",
        f"Date: {time.strftime('%a %b %d %H:%M:%S %Z %Y')}",
        f"User: {getpass.getuser()}",
        f"Spectrometer: {metadata.serial_number}",
        f"Trigger mode: {metadata.trigger_mode}",
        f"Integration Time (sec): {_format_scientific(metadata.integration_time_us / 1_000_000)}",
        f"Scans to average: {metadata.scans_to_average}",
        f"Nonlinearity correction enabled: {str(metadata.nonlinearity_correction_enabled).lower()}",
        f"Boxcar width: {metadata.boxcar_width}",
        f"Storing dark spectrum: {str(metadata.storing_dark_spectrum).lower()}",
        "XAxis mode: Wavelengths",
        f"Number of Pixels in Spectrum: {metadata.num_pixels}",
        ">>>>>Begin Spectral Data<<<<<",
    ]
    lines.extend(f"{w} {i}" for w, i in zip(wavelengths, intensities))
    return "\n".join(lines) + "\n"
