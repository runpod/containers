"""The GPU check is a Python program embedded in a string.

Nothing compiles it before it reaches a pod, so a typo looks like a broken
image twenty minutes into a matrix run. This is its only pre-flight.
"""

import unittest

from runpod_smoke.checks import cuda_check_command


PYTORCH_IMAGE = "runpod/pytorch:1.4.0-cu1320-torch2130-ubuntu2404"


def _python_body(image: str, torch_packages: bool = False) -> str:
    """The program between the heredoc markers."""
    command = cuda_check_command(image, torch_packages)
    return command.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]


class TorchCheckProgram(unittest.TestCase):
    def test_compiles_with_and_without_the_package_checks(self):
        for torch_packages in (False, True):
            with self.subTest(torch_packages=torch_packages):
                compile(_python_body(PYTORCH_IMAGE, torch_packages),
                        "<cuda-check>", "exec")

    def test_packages_are_opt_in(self):
        # Not every image matching the torch regex ships them — NGC
        # nvidia-pytorch and runpod/base -pytorch251 tags carry torch alone.
        body = _python_body(PYTORCH_IMAGE)
        for package in ("torchvision", "torchaudio", "torchcodec", "nixl"):
            self.assertNotIn(package, body)

    def test_opted_in_groups_require_the_packages(self):
        # No probe-and-skip: a package missing where it belongs must fail.
        body = _python_body(PYTORCH_IMAGE, torch_packages=True)
        self.assertIn("import torchvision", body)
        self.assertIn("import torchaudio", body)
        self.assertIn("import torchcodec", body)
        self.assertIn("import importlib.metadata, nixl", body)
        self.assertNotIn("find_spec", body)

    def test_rocm_images_do_not_take_the_torch_path(self):
        command = cuda_check_command("runpod/base:1.0.0-rocm644-ubuntu2404")
        self.assertIn("rocm-smi", command)
        self.assertNotIn("import torch", command)


COMFYUI_IMAGE = "runpod/comfyui:1.7.0-comfyuiv0.35.0-cuda{}"


class ComfyUISageAttentionCheck(unittest.TestCase):
    def test_variants_with_a_wheel_compile_and_require_it(self):
        for cuda in ("12.8", "13.0", "13.2", "13.3"):
            with self.subTest(cuda=cuda):
                image = COMFYUI_IMAGE.format(cuda)
                command = cuda_check_command(image)
                self.assertTrue(command.startswith("python3.12 - <<'PY'\n"))
                body = _python_body(image)
                compile(body, "<cuda-check>", "exec")
                self.assertIn("import torch", body)
                self.assertIn("from sageattention import sageattn", body)
                self.assertNotIn("find_spec", body)

    def test_unknown_cuda_variant_does_not_require_it(self):
        command = cuda_check_command(COMFYUI_IMAGE.format("12.6"))
        self.assertNotIn("sageattention", command)
        self.assertIn("nvidia-smi", command)

    def test_other_images_do_not_run_it(self):
        for image in (PYTORCH_IMAGE, "runpod/base:1.0.0-cuda1281-ubuntu2404"):
            with self.subTest(image=image):
                self.assertNotIn("sageattention", cuda_check_command(image))
