"""Install the explicitly selected browser at image build time, then verify it."""
from __future__ import annotations

import os
import subprocess
import sys


def main() -> None:
    from camoucat.multiversion import load_repo_cache
    from camoucat.pkgman import AvailableVersion, RepoConfig, Version, installed_verstr
    from camoucore.camoucat.__main__ import CamoucatUpdate

    expected = os.environ["EXPECTED_BROWSER_VERSION"]
    subprocess.run([sys.executable, "-m", "camoucat", "sync"], check=True)
    subprocess.run([sys.executable, "-m", "camoucat", "set", f"official/prerelease/{expected}"], check=True)
    repo = next(item for item in load_repo_cache()["repos"] if item["name"].lower() == "official")
    release = next(item for item in repo["versions"] if f"{item['version']}-{item['build']}" == expected)
    selected = AvailableVersion(
        version=Version(release["build"], release["version"]), url=release["url"],
        is_prerelease=release.get("is_prerelease", False), sha256=release.get("sha256"),
        asset_created_at=release.get("created_at"), interface=release.get("interface", 1),
    )
    # The pinned Dockerfile version is deliberate; no interactive build prompt.
    CamoucatUpdate(repo_config=RepoConfig.find_by_name("Official"), selected_version=selected).update(
        i_know_what_im_doing=True,
    )
    actual = installed_verstr()
    if actual != expected:
        raise RuntimeError(f"Browser pin mismatch: {actual} != {expected}")
    print(f"Verified browser pin: {actual}")


if __name__ == "__main__":
    main()
