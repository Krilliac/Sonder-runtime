"""Regression tests for M06-07: Android release builds require persistent
release keystore signing (refusing ephemeral debug certificates on app-v* tags)
and GitHub Release publishing signs/attests all release assets and integrity
metadata via pinned actions/attest-build-provenance.
"""
from __future__ import annotations

import re
from pathlib import Path

from scripts.configure_flutter_networking import configure_android
from tests.test_release_artifacts import _job_block, _step_block

ROOT = Path(__file__).resolve().parents[1]
BUILD_APPS = ROOT / ".github" / "workflows" / "build-apps.yml"


def _write_android_fixture(root: Path, *, kotlin_dsl: bool = True) -> Path:
    manifest = root / "android/app/src/main/AndroidManifest.xml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        '<manifest xmlns:android="http://schemas.android.com/apk/res/android">\n'
        '    <application android:label="sonder_runtime" />\n</manifest>\n',
        encoding="utf-8",
    )
    if kotlin_dsl:
        gradle = root / "android/app/build.gradle.kts"
        gradle.write_text(
            'plugins {\n'
            '    id("com.android.application")\n'
            '}\n\n'
            'android {\n'
            '    namespace = "com.example.sonder_runtime"\n'
            '    defaultConfig {\n'
            '        applicationId = "com.example.sonder_runtime"\n'
            '        minSdk = flutter.minSdkVersion\n'
            '    }\n'
            '    buildTypes {\n'
            '        release {\n'
            '            signingConfig = signingConfigs.getByName("debug")\n'
            '        }\n'
            '    }\n'
            '}\n',
            encoding="utf-8",
        )
    else:
        gradle = root / "android/app/build.gradle"
        gradle.write_text(
            'plugins {\n'
            '    id "com.android.application"\n'
            '}\n\n'
            'android {\n'
            '    namespace "com.example.sonder_runtime"\n'
            '    defaultConfig {\n'
            '        applicationId "com.example.sonder_runtime"\n'
            '        minSdkVersion flutter.minSdkVersion\n'
            '    }\n'
            '    buildTypes {\n'
            '        release {\n'
            '            signingConfig = signingConfigs.debug\n'
            '        }\n'
            '    }\n'
            '}\n',
            encoding="utf-8",
        )
    return gradle


def test_configure_android_wires_release_keystore_and_fail_closed_guard(tmp_path):
    kts = _write_android_fixture(tmp_path / "kts", kotlin_dsl=True)
    configure_android(tmp_path / "kts")
    configure_android(tmp_path / "kts")  # repeatable
    kts_text = kts.read_text(encoding="utf-8")
    assert 'key.properties' in kts_text
    assert 'SONDER_REQUIRE_ANDROID_RELEASE_SIGNING' in kts_text
    assert 'create("release")' in kts_text
    assert 'signingConfigs.getByName("release")' in kts_text
    assert kts_text.count("sonder-release-signing-begin") == 1

    groovy = _write_android_fixture(tmp_path / "groovy", kotlin_dsl=False)
    configure_android(tmp_path / "groovy")
    configure_android(tmp_path / "groovy")  # repeatable
    groovy_text = groovy.read_text(encoding="utf-8")
    assert 'key.properties' in groovy_text
    assert 'SONDER_REQUIRE_ANDROID_RELEASE_SIGNING' in groovy_text
    assert 'signingConfigs.release' in groovy_text
    assert groovy_text.count("sonder-release-signing-begin") == 1


def test_build_apps_android_requires_release_keystore_on_tags_and_rejects_debug_cert():
    workflow = BUILD_APPS.read_text(encoding="utf-8")
    android = _job_block(workflow, "android")

    assert "debug-signed so it installs directly" not in android
    for secret in (
        "ANDROID_KEYSTORE_BASE64",
        "ANDROID_KEYSTORE_PASSWORD",
        "ANDROID_KEY_ALIAS",
        "ANDROID_KEY_PASSWORD",
    ):
        assert f"secrets.{secret}" in android, f"missing {secret} in android job"
    assert "startsWith(github.ref, 'refs/tags/app-v')" in android
    assert "SONDER_REQUIRE_ANDROID_RELEASE_SIGNING=1" in android
    assert "key.properties" in android
    assert "keytool -printcert -jarfile" not in android
    assert "CN=Android Debug" in android
    assert "continue-on-error" not in android

    configure = _step_block(android, "Configure Android release signing")
    assert "set -euo pipefail" in configure
    assert "keytool -exportcert" in configure
    assert "-storepass:env ANDROID_KEYSTORE_PASSWORD" in configure
    assert 'echo "SONDER_ANDROID_RELEASE_CERT_SHA256=$expected_sha256" >> "$GITHUB_ENV"' in configure
    assert 'encoding="ascii"' in configure
    assert 'encoding="utf-8"' not in configure

    verify = _step_block(android, "Verify release APK is signed with the release certificate")
    assert "if: startsWith(github.ref, 'refs/tags/app-v')" in verify
    assert "shell: bash" in verify
    assert "set -euo pipefail" in verify
    assert 'verify --print-certs sonder-runtime-android.apk' in verify
    assert 'if [ -z "$digests" ]; then' in verify
    assert 'if [ "$digests" != "$expected" ]; then' in verify
    assert "apksigner not found" in verify
    assert "CN=Android Debug" in verify

    order = [
        android.index("      - name: Build APK (release)\n"),
        android.index("      - name: Verify release APK is signed with the release certificate\n"),
        android.index("      - name: Clean up Android signing material\n"),
        android.index("actions/upload-artifact@"),
    ]
    assert order == sorted(order)


def test_build_apps_release_attests_all_artifacts_and_checksums_with_sha_pinned_action():
    workflow = BUILD_APPS.read_text(encoding="utf-8")
    release = _job_block(workflow, "release")

    assert "id-token: write" in release
    assert "attestations: write" in release
    assert re.search(
        r"uses:\s*actions/attest-build-provenance@[0-9a-f]{40}\b",
        release,
    ), "release job must use SHA-pinned actions/attest-build-provenance"
    assert release.index("actions/attest-build-provenance@") < release.index("Publish release")
    attest_block = release.split("actions/attest-build-provenance@", 1)[1].split("Publish release", 1)[0]
    for subject in (
        "sonder-runtime-android.apk",
        "sonder-runtime-linux-x64.tar.gz",
        "sonder-runtime-windows-x64.zip",
        "sonder-runtime-macos.zip",
        "SHA256SUMS",
        "sonder-runtime-sbom.cdx.json",
        "sonder-runtime-provenance.intoto.json",
    ):
        assert subject in attest_block, f"attestation missing subject {subject}"


def test_kotlin_signing_prelude_imports_java_types_before_plugins(tmp_path):
    # Inside build.gradle.kts, `java` resolves to the project's java extension,
    # so java.util.Properties() does not compile; the types must be imported.
    kts = _write_android_fixture(tmp_path, kotlin_dsl=True)
    configure_android(tmp_path)
    text = kts.read_text(encoding="utf-8")
    assert "java.util.Properties()" not in text
    assert "java.io.FileInputStream(" not in text
    assert text.startswith("import java.io.FileInputStream\nimport java.util.Properties\n")
    assert text.index("import java.util.Properties") < text.index("plugins {")
    assert "val sonderKeyProperties = Properties()" in text


def test_windows_setup_and_training_launchers_keep_their_console_open():
    # START runs a batch file with CMD /K so failures stay visible; the inner
    # cmd.exe must keep /k, not /c, or bootstrap and training errors vanish.
    source = (ROOT / "app" / "lib" / "local_manager_native.dart").read_text(encoding="utf-8")
    for script in ("bootstrap-engine.cmd", "endless-train.cmd"):
        assert f"'start', '', 'cmd.exe', '/d', '/k', r'.\\{script}'" in source
        assert f"'/c', r'.\\{script}'" not in source
