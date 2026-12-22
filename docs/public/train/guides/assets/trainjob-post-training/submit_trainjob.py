"""Submit a TrainingHub/LLaMA-Factory post-training TrainJob from a Workbench.

The module uses the Workbench pod's Kubernetes service-account token and Python's
standard library. It does not require kubectl or the kubernetes Python package.
"""

from __future__ import annotations

import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


API_SERVER = os.environ.get("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
API_PORT = os.environ.get("KUBERNETES_SERVICE_PORT_HTTPS", "443")
TOKEN_FILE = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
CA_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"


def _namespace() -> str:
    value = os.environ.get("TRAINING_NAMESPACE", "").strip()
    if value:
        return value
    namespace_file = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")
    if namespace_file.is_file():
        return namespace_file.read_text(encoding="utf-8").strip()
    raise RuntimeError("Set TRAINING_NAMESPACE when the notebook is not running in a Kubernetes pod.")


def _request(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    if not TOKEN_FILE.is_file():
        raise RuntimeError("The Workbench has no service-account token; cannot submit a TrainJob without kubectl.")
    request = urllib.request.Request(
        f"https://{API_SERVER}:{API_PORT}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {TOKEN_FILE.read_text(encoding='utf-8').strip()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    context = ssl.create_default_context(cafile=CA_FILE)
    try:
        with urllib.request.urlopen(request, context=context, timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        raise RuntimeError(f"Kubernetes API {method} {path} returned {exc.code}: {detail}") from exc


def _config_map(name: str, script: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"generateName": f"{name}-"},
        "data": {"trainjob_post_training.py": script},
    }


def _trainjob(
    *,
    algorithm: str,
    runtime_name: str,
    code_configmap: str,
    pvc_name: str,
    model_path: str,
    data_path: str,
    output_path: str,
    mode: str,
    backend: str,
    mlflow: dict[str, str],
) -> dict[str, Any]:
    namespace = _namespace()
    env = {
        "TRAINING_ALGORITHM": algorithm,
        "TRAINING_MODE": mode,
        "TRAINING_BACKEND": backend,
        "MODEL_PATH": model_path,
        "DATA_PATH": data_path,
        "OUTPUT_PATH": output_path,
        "MODEL_MAX_LENGTH": os.environ.get("MODEL_MAX_LENGTH", "1024"),
        "NUM_EPOCHS": os.environ.get("NUM_EPOCHS", "1"),
        "LEARNING_RATE": os.environ.get("LEARNING_RATE", "1e-5"),
        "LORA_R": os.environ.get("LORA_R", "16"),
        "LORA_ALPHA": os.environ.get("LORA_ALPHA", "32"),
        "UNFREEZE_RANK_RATIO": os.environ.get("UNFREEZE_RANK_RATIO", "0.25"),
    }
    env.update({key: value for key, value in mlflow.items() if value})
    container_env = [{"name": key, "value": value} for key, value in sorted(env.items())]
    if mode == "npu":
        command = ["bash", "-c"]
        args = ["source /usr/local/Ascend/ascend-toolkit/set_env.sh && source /usr/local/Ascend/nnal/atb/set_env.sh 2>/dev/null || true; exec python /opt/trainjob/trainjob_post_training.py"]
    else:
        command = ["python"]
        args = ["/opt/trainjob/trainjob_post_training.py"]
    target_job = os.environ.get("TRAINING_TARGET_JOB", "node")
    device = os.environ.get("TRAINING_DEVICE", "").strip()
    resources = None
    if device:
        quantity = os.environ.get("TRAINING_DEVICE_QUANTITY", "1")
        resources = {"requests": {device: quantity}, "limits": {device: quantity}}
    volume = {
        "name": "training-storage",
        "persistentVolumeClaim": {"claimName": pvc_name},
    } if pvc_name else {"name": "training-storage", "emptyDir": {}}
    return {
        "apiVersion": "trainer.kubeflow.org/v1alpha1",
        "kind": "TrainJob",
        "metadata": {"generateName": f"{algorithm}-"},
        "spec": {
            "runtimeRef": {
                "apiGroup": "trainer.kubeflow.org",
                "kind": "TrainingRuntime",
                "name": runtime_name,
            },
            "podTemplateOverrides": [
                {
                    "targetJobs": [target_job],
                    "spec": {
                        "volumes": [
                            {
                                "name": "post-training-code",
                                "configMap": {"name": code_configmap},
                            },
                            volume,
                        ],
                        "containers": [
                            {
                                "name": "node",
                                "env": [],
                                "volumeMounts": [
                                    {
                                        "name": "post-training-code",
                                        "mountPath": "/opt/trainjob",
                                        "readOnly": True,
                                    },
                                    {
                                        "name": "training-storage",
                                        "mountPath": "/mnt/training",
                                    },
                                ],
                            }
                        ],
                    },
                }
            ],
            "trainer": {
                "numNodes": int(os.environ.get("TRAINING_NNODES", "1")),
                "command": command,
                "args": args,
                "env": container_env,
                **({"resourcesPerNode": resources} if resources else {}),
            },
        },
    }


def submit_trainjob(
    *,
    algorithm: str,
    runtime_name: str,
    script: str,
    pvc_name: str,
    model_path: str,
    data_path: str,
    output_path: str,
    mode: str,
    backend: str,
    mlflow: dict[str, str] | None = None,
) -> str:
    """Create the code ConfigMap and TrainJob, returning the TrainJob name."""
    namespace = _namespace()
    configmap = _request(
        "POST",
        f"/api/v1/namespaces/{urllib.parse.quote(namespace)}/configmaps",
        _config_map(algorithm, script),
    )
    job = _request(
        "POST",
        f"/apis/trainer.kubeflow.org/v1alpha1/namespaces/{urllib.parse.quote(namespace)}/trainjobs",
        _trainjob(
            algorithm=algorithm,
            runtime_name=runtime_name,
            code_configmap=configmap["metadata"]["name"],
            pvc_name=pvc_name,
            model_path=model_path,
            data_path=data_path,
            output_path=output_path,
            mode=mode,
            backend=backend,
            mlflow=mlflow or {},
        ),
    )
    return job["metadata"]["name"]


def wait_for_trainjob(name: str, timeout: int = 7200) -> dict[str, Any]:
    namespace = _namespace()
    path = f"/apis/trainer.kubeflow.org/v1alpha1/namespaces/{urllib.parse.quote(namespace)}/trainjobs/{urllib.parse.quote(name)}"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resource = _request("GET", path)
        conditions = resource.get("status", {}).get("conditions", [])
        for condition in conditions:
            if condition.get("type") == "Complete" and condition.get("status") == "True":
                print(f"TrainJob {name} completed.")
                return resource
            if condition.get("type") == "Failed" and condition.get("status") == "True":
                raise RuntimeError(f"TrainJob {name} failed: {condition.get('message', condition)}")
        print(f"TrainJob {name}: waiting for completion")
        time.sleep(10)
    raise TimeoutError(f"TrainJob {name} did not complete within {timeout} seconds")
