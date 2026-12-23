"""Serialize Spot controls with engine work and reject mutating callback reentry."""

from functools import wraps

from koval.engine.spot_control import SpotPhasePending


def serialized_spot(*, control=False):
    def decorate(method):
        @wraps(method)
        def call(self, *args, **kwargs):
            if getattr(self, "_spot_batch_failed", False) or getattr(
                self, "_spot_phase_failed", False
            ):
                raise RuntimeError("Spot storage failed; restore a fresh engine")
            with self._spot_lock:
                if getattr(self, "_spot_batch_failed", False) or getattr(
                    self, "_spot_phase_failed", False
                ):
                    raise RuntimeError("Spot storage failed; restore a fresh engine")
                batch = getattr(self, "_spot_batch", None)
                if batch is not None:
                    batch._check_owner()
                original_spot = getattr(self, "_spot", None)
                if control and (self._spot_work_depth or batch is not None and batch._delivering):
                    if batch is not None:
                        batch._poison()
                    if getattr(self, "_spot_phase_admission_profile", None) is not None:
                        self._spot_phase_failed = True
                        self._spot.persistence_failed = True
                        self._spot._halt()
                    raise RuntimeError("reentrant Spot control during engine work")
                self._spot_work_depth += 1
                previous_pending = getattr(self, "_spot_phase_pending", None)
                try:
                    return method(self, *args, **kwargs)
                except BaseException as exc:
                    if (
                        isinstance(exc, SpotPhasePending)
                        and getattr(self, "_spot_phase_admission_profile", None) is not None
                        and (
                            exc is previous_pending
                            or exc is not getattr(self, "_spot_phase_pending", None)
                            or getattr(self, "_spot_batch_failed", False)
                            or original_spot.persistence_failed
                        )
                    ):
                        self._spot_phase_failed = True
                        self._spot_storage_failed()
                        raise RuntimeError("Spot phase pending was not acknowledged") from exc
                    if batch is not None and (
                        not isinstance(exc, Exception) or original_spot.persistence_failed
                    ):
                        batch._poison(original_spot=original_spot)
                    raise
                finally:
                    self._spot_work_depth -= 1

        return call

    return decorate
