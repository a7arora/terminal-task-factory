import pytest

from infra.setup_diagnostics import package_setup_diagnostic


@pytest.mark.parametrize("stream, message", [
    ("stderr", "ModuleNotFoundError: No module named 'numpy'"),
    ("stdout", "ERROR: No matching distribution found for example"),
    ("stderr", "E: Failed to fetch https://example.org/package"),
    ("stderr", "curl: (6) Could not resolve host: example.org"),
])
def test_package_failures_preserve_diagnostic(stream, message):
    diagnostic = package_setup_diagnostic({"returncode": 1, stream: message})
    assert diagnostic == f"Possible setup/environment error: {message}"


def test_success_and_unrelated_failures_are_not_setup_errors():
    assert package_setup_diagnostic({"returncode": 0, "stderr": "ModuleNotFoundError: example"}) is None
    assert package_setup_diagnostic({"returncode": 1, "stderr": "AssertionError: wrong result"}) is None
