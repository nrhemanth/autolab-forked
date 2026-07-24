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
dark-corrected against it, the same way OceanView's Fluorescence app works.
"""

from __future__ import annotations

from oceandirect.OceanDirectAPI import OceanDirectAPI

DEFAULT_INTEGRATION_TIME_US = 500_000  # 500 ms, matches pl_characterize.py


class OceanHDX:
    def __init__(self, integration_time_us: int = DEFAULT_INTEGRATION_TIME_US):
        self.integration_time_us = integration_time_us
        self._api: OceanDirectAPI | None = None
        self._device = None
        self._has_background = False

    def connect(self) -> None:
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
