"""Select a local execution provider for BabelDOC's page detector only."""

from __future__ import annotations

import contextlib
import importlib
from pathlib import Path
import sys
import threading


DIRECTML_VERSION = "1.24.4"
_DIRECTML = "DmlExecutionProvider"
_CPU = "CPUExecutionProvider"


def activate_directml():
    """Use the separately installed Windows wheel in this runner process only."""
    if sys.platform != "win32":
        return False
    folder = Path(sys.prefix).resolve().parent / ("directml-" + DIRECTML_VERSION)
    package = folder / "onnxruntime" / "__init__.py"
    if not (package.is_file() and (folder / "ready").is_file()):
        return False
    # A normal job runs in a fresh interpreter. Never unload or replace a
    # native runtime already imported by another component.
    sys.path.insert(0, str(folder))
    try:
        runtime = importlib.import_module("onnxruntime")
        return (Path(runtime.__file__).resolve() == package.resolve()
                and runtime.__version__ == DIRECTML_VERSION
                and _DIRECTML in runtime.get_available_providers())
    except (OSError, ImportError, ValueError, AttributeError, RuntimeError):
        return False
    finally:
        sys.path.remove(str(folder))


class _AcceleratedSession:
    """Run one current page at a time and fall back before any text is sent."""
    def __init__(self, module, runtime, model, cpu, info):
        self._cpu = cpu
        self._info = info
        self._lock = threading.Lock()
        detector = module.OnnxModel
        size = detector._FIXED_IMGSZ
        self._shape = (1, 3, size, size)
        # Use the detector's own tensor dimensions. This changes neither
        # the model weights nor any page coordinates.
        graph = detector._make_static_model(module.onnx.load_model_from_string(model), size)
        options = runtime.SessionOptions()
        options.execution_mode = runtime.ExecutionMode.ORT_SEQUENTIAL
        options.enable_mem_pattern = False
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self._session = runtime.InferenceSession(
            graph.SerializeToString(), providers=[_DIRECTML, _CPU], sess_options=options)
        if self._session.get_providers()[:1] != [_DIRECTML]:
            raise RuntimeError("layout_provider_unavailable")
        info["accelerated_pages"] = 0

    def run(self, names, inputs, *args, **kwargs):
        import numpy as np

        with self._lock:
            if self._cpu is not None:
                try:
                    if getattr(inputs.get("images"), "shape", None) != self._shape:
                        raise ValueError("unexpected_layout_input")
                    result = self._session.run(names, inputs, *args, **kwargs)
                    boxes = result[0]
                    if (self._session.get_providers()[:1] != [_DIRECTML]
                            or boxes.ndim != 3 or boxes.shape[0] != 1 or boxes.shape[2] != 6
                            or not np.isfinite(boxes).all()):
                        raise ValueError("invalid_layout_output")
                    self._info["accelerated_pages"] += 1
                    return result
                except Exception:
                    # Providers have their own native exception classes. Do
                    # not propagate device messages, paths or document data.
                    self._info["fallback"] = True
                    self._session = None
                    self._session = self._cpu()
                    self._cpu = None
            return self._session.run(names, inputs, *args, **kwargs)


@contextlib.contextmanager
def detector_runtime(module, logical_cpus, *, directml=False):
    """Limit the wrapper to the CLI's default, uncustomized CPU session."""
    runtime = getattr(module, "onnxruntime", None)
    info = {}
    tuned = logical_cpus and 8 <= logical_cpus <= 20
    if runtime is None or not (tuned or directml):
        yield info
        return

    class DetectorRuntime:
        def __getattr__(self, attr):
            return getattr(runtime, attr)

        def InferenceSession(self, model, *args, **kwargs):
            if args or set(kwargs) != {"providers"} or kwargs["providers"] != [_CPU]:
                return runtime.InferenceSession(model, *args, **kwargs)

            def cpu():
                if not tuned:
                    return runtime.InferenceSession(model, **kwargs)
                threads = min(16, logical_cpus - 2)
                try:
                    options = runtime.SessionOptions()
                    options.intra_op_num_threads = threads
                    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
                    session = runtime.InferenceSession(model, sess_options=options, **kwargs)
                except (AttributeError, TypeError, ValueError, RuntimeError):
                    info["fallback"] = True
                    return runtime.InferenceSession(model, **kwargs)
                info.update(threads=threads, spinning=False)
                return session

            if directml:
                try:
                    if _DIRECTML in runtime.get_available_providers():
                        return _AcceleratedSession(module, runtime, model, cpu, info)
                except Exception:
                    pass
                info["fallback"] = True
            return cpu()

    module.onnxruntime = DetectorRuntime()
    try:
        yield info
    finally:
        module.onnxruntime = runtime
