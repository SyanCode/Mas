"""The dashboard's policy lists the inline scripts of the build instead of allowing every inline script."""

from __future__ import annotations

import base64
import hashlib
import os

from mas import csp


def test_the_policy_follows_the_build(tmp_path):
    (tmp_path / "index.html").write_text('<script>self.a=1</script><script src="/_next/x.js"></script>')
    (tmp_path / "cms").mkdir()
    (tmp_path / "cms" / "index.html").write_text("<script type=\"module\">self.b=2</script>")
    policy = csp.policy(tmp_path)
    digest = base64.b64encode(hashlib.sha256(b"self.a=1").digest()).decode()
    assert f"'sha256-{digest}'" in policy and policy.count("sha256-") == 2
    assert "'unsafe-inline'" not in policy.split("script-src", 1)[1].split(";", 1)[0]
    # a new build (index.html rewritten) is read again
    (tmp_path / "index.html").write_text("<script>self.c=3</script>")
    st = (tmp_path / "index.html").stat()
    os.utime(tmp_path / "index.html", ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    assert base64.b64encode(hashlib.sha256(b"self.c=3").digest()).decode() in csp.policy(tmp_path)


def test_the_former_policy_when_the_build_cannot_be_read(tmp_path, monkeypatch):
    assert csp.policy(None) == csp.LOOSE
    assert csp.policy(tmp_path) == csp.LOOSE  # no index.html
    (tmp_path / "index.html").write_text("<p>no script</p>")
    assert csp.policy(tmp_path) == csp.LOOSE
    monkeypatch.setattr(csp, "MAX_HASHES", 1)
    (tmp_path / "index.html").write_text("<script>a</script><script>b</script>")
    os.utime(tmp_path / "index.html", ns=(1, 10**12))
    assert csp.policy(tmp_path) == csp.LOOSE  # too many for a header
