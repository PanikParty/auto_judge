import json
import subprocess
import sys


def test_lambda_loopback_real_http_transport():
    result = subprocess.run(
        [sys.executable, "scripts/verify_lambda_loopback.py"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["status"] == "pass"
    assert report["signed"] is True
    assert report["session_token"] is True
    assert report["text"] == "loopback-ok"
