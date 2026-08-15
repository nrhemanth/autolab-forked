"""Minimal OT-2 protocol for exercising MaraBatchWorkflow end-to-end without
running the real batch (no precursor transfers, no drop-casting). Loads no
labware, just homes the gantry and emits one TIMER_START marker matching
robots/home/sample.csv (sample_id=1, anneal_min=1) -- so the real anneal-timer
polling in workflows.py, and then a real PickupWorkflow child
(transfer_film("A1") + characterize_film("A1")), fire on real hardware about
a minute after upload, instead of waiting through a full mara_ot2.py run.
"""

requirements = {"robotType": "OT-2", "apiLevel": "2.20"}


def run(protocol):
    protocol.home()
    protocol.comment("TIMER_START sample=1 anneal_min=1")
