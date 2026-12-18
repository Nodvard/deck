"""Quellarchiv aus zwei Paketständen, ohne Registry oder Debian-Zugriff."""

import hashlib
import io
import json
import lzma
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))


@pytest.mark.parametrize("error", [
    "", "empty", "wrong-version", "missing", "corrupt", "dsc-checksum", "forged", "unsigned", "bad-index",
    "oversized-json", "oversized-dsc", "oversized-source", "budget", "index-mismatch",
])
def test_debian_archive_matches_the_digest_and_both_platforms(tmp_path, monkeypatch, error):
    import release_debian_sources as sources

    image = "example.org/deck"
    digest = "sha256:" + "a" * 64
    requested, published = [], []
    inventories = {
        "linux/amd64": "installed demo 1:2.0+deb1\ninstalled demo 1:2.0+deb1\nconfig-files removed 1\n",
        "linux/arm64": "installed demo 1:2.0+deb1\ninstalled extra 3\n" if error != "empty" else "",
    }

    def docker(args, **kwargs):
        if args[0] == "gpgv":
            assert kwargs["check"] and Path(args[args.index("--keyring") + 1]).read_bytes() == b"archive keys"
            assert Path(args[-1]).read_bytes() == b"signed release"
            if error == "unsigned":
                raise subprocess.CalledProcessError(1, args)
            return subprocess.CompletedProcess(args, 0, stdout=release)
        assert args[0] == "docker" and kwargs["check"]
        if args[1] == "run":
            if "python" in args:
                return subprocess.CompletedProcess(args, 0, stdout=b"trixie\n20261001\n")
            if "cat" in args:
                assert f"{image}@{digest}" in args and args[-1] == "/usr/share/keyrings/debian-archive-keyring.gpg"
                return subprocess.CompletedProcess(args, 0, stdout=b"archive keys")
            assert args[-5:-1] == ["--entrypoint", "dpkg-query", f"{image}@{digest}", "-W"]
            assert args[-1] == r"--showformat=${db:Status-Status} ${source:Package} ${source:Version}\n"
            return subprocess.CompletedProcess(args, 0, stdout=inventories[args[args.index("--platform") + 1]].encode())
        if args[1] == "image":
            assert args[2:] == ["rm", f"{image}@{digest}"]
            return
        assert args[1:3] == ["buildx", "build"] and "--push" in args
        assert args[args.index("--tag") + 1] == image + ":debian-" + "a" * 64
        assert "COPY . /" in kwargs["input"]
        root = Path(args[-1])
        published.append({p.name: p.read_bytes() for p in root.rglob("*") if p.is_file()})
        Path(args[args.index("--metadata-file") + 1]).write_text(json.dumps({
            "containerimage.digest": "sha256:" + "b" * 64,
        }))

    responses = {}
    index = ""
    for package, version in (("demo", "1:2.0+deb1"), ("extra", "3")):
        stem = f"{package}_{version.split(':')[-1]}"
        data = {".orig.tar.xz": package.encode(), ".debian.tar.xz": (package + "-patches").encode()}
        checksums = "".join(
            f" {hashlib.sha256(content).hexdigest()} {len(content)} {stem}{suffix}\n"
            for suffix, content in data.items()
        )
        dsc = (f"-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\nSource: {package}\nVersion: {version}\n"
               f"Checksums-Sha256:\n{checksums}\n-----BEGIN PGP SIGNATURE-----\n").encode()
        if error == "oversized-dsc":
            dsc += b" " * (2 * 1024**2)
        if error == "index-mismatch":
            checksums = checksums.replace(".orig.tar.xz", ".orig.tar.gz")
        index += (f"Package: {package}\nVersion: {version}\nChecksums-Sha256:\n{checksums}"
                  f" {hashlib.sha256(dsc).hexdigest()} {len(dsc)} {stem}.dsc\n\n")
        if error == "forged" and package == "extra":
            original = data[".orig.tar.xz"]
            data[".orig.tar.xz"] = b"other"
            dsc = dsc.replace(hashlib.sha256(original).hexdigest().encode(), hashlib.sha256(b"other").hexdigest().encode())
        if error == "dsc-checksum" and package == "extra":
            data[".orig.tar.xz"] = b"other"
        info = {}
        for suffix, content in {".dsc": dsc, **data}.items():
            if package == "extra" and error == "missing" and suffix == ".debian.tar.xz":
                continue
            key = hashlib.sha1(content).hexdigest()
            info[key] = [{"name": stem + suffix}]
            responses[f"/file/{key}"] = b"bad" if error == "corrupt" and content == b"extra" else content
            if error == "oversized-source" and content == b"extra":
                responses[f"/file/{key}"] += b"x" * 1000
        path = f"/mr/package/{package}/{version.replace(':', '%3A').replace('+', '%2B')}/srcfiles?fileinfo=1"
        responses[path] = json.dumps({
            "package": package, "version": version if error != "wrong-version" else "0",
            "result": [{"hash": key} for key in info], "fileinfo": info,
        }).encode()
        if error == "oversized-json":
            responses[path] += b" " * (2 * 1024**2)

    compressed = lzma.compress(index.encode())
    release = (f"SHA256:\n {hashlib.sha256(compressed).hexdigest()} {len(compressed)} main/source/Sources.xz\n").encode()

    class Response(io.BytesIO):
        def close(self):
            if error == "oversized-source" and self.getvalue().startswith(b"extrax"):
                assert self.tell() <= len(b"extra") + 1
            super().close()

    def download(url, timeout):
        if url.endswith("/InRelease"):
            return io.BytesIO(b"signed release")
        if url.endswith("/main/source/Sources.xz"):
            return io.BytesIO(compressed[:-1] + b"!" if error == "bad-index" else compressed)
        assert url.startswith("https://snapshot.debian.org/") and timeout > 0
        path = url.removeprefix("https://snapshot.debian.org")
        requested.append(path)
        return Response(responses[path])

    monkeypatch.setattr(sources.subprocess, "run", docker)
    monkeypatch.setattr(sources, "urlopen", download)
    if error == "budget":
        monkeypatch.setattr(sources, "MAX_TOTAL", len(compressed) + len(b"signed release") + 1)
    if error:
        reasons = {"forged": "Debian-Index für extra_3.dsc", "bad-index": "Debian-Index für Sources.xz",
                   "index-mismatch": "Dateiliste der .dsc", "budget": "Downloadlimit",
                   "oversized-json": "Downloadlimit", "oversized-source": "Downloadlimit",
                   "oversized-dsc": "Dateigröße"}
        with pytest.raises(subprocess.CalledProcessError if error == "unsigned" else ValueError, match=reasons.get(error)):
            sources.archive(image, digest, tmp_path)
        assert not published
        return
    assert sources.archive(image, digest, tmp_path) == "sha256:" + "b" * 64
    files, = published
    assert files["demo_2.0+deb1.orig.tar.xz"] == b"demo" and files["extra_3.orig.tar.xz"] == b"extra"
    assert files["demo_2.0+deb1.debian.tar.xz"] == b"demo-patches" and files["extra_3.debian.tar.xz"] == b"extra-patches"
    assert "demo_2.0+deb1.dsc" in files and "extra_3.dsc" in files
    assert len(requested) == len(set(requested)) == 8
    assert json.loads(files["manifest.json"]) == {
        "image": f"{image}@{digest}",
        "platforms": {"linux/amd64": [["demo", "1:2.0+deb1"]], "linux/arm64": [["demo", "1:2.0+deb1"], ["extra", "3"]]},
    }


@pytest.mark.parametrize("moved", [False, True])
def test_only_the_signed_archive_digest_can_be_used(tmp_path, monkeypatch, moved):
    import release_debian_sources as sources

    image = "ghcr.io/nodvard/deck"
    digest = "sha256:" + "a" * 64
    expected = "sha256:" + "b" * 64
    candidate = "sha256:" + "c" * 64 if moved else expected
    proof = tmp_path / "debian-sources.txt"
    sources.write_binding(proof, image, digest, expected)
    assert proof.read_text() == f"{image}@{digest}\n{image}@{expected}\n"
    verified = []

    def run(args, **kwargs):
        assert kwargs["check"]
        if args[0] == "docker":
            assert args[1:4] == ["buildx", "imagetools", "inspect"]
            assert image + ":debian-" + "a" * 64 in args
            assert args[-2:] == ["--format", "{{json .Manifest}}"]
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"digest": candidate}))
        assert args[:3] == ["gh", "attestation", "verify"]
        assert args[args.index("--repo") + 1] == "nodvard/deck"
        assert args[args.index("--signer-workflow") + 1] == "nodvard/deck/.github/workflows/release.yml"
        assert args[args.index("--source-ref") + 1] == "refs/tags/v1.2.3"
        assert "--deny-self-hosted-runners" in args
        verified.append(Path(args[3]).read_bytes())
        if verified[-1] != proof.read_bytes():
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(sources.subprocess, "run", run)
    if moved:
        with pytest.raises(subprocess.CalledProcessError):
            sources.verified_archive(image, digest, "v1.2.3")
    else:
        assert sources.verified_archive(image, digest, "v1.2.3") == f"{image}@{expected}"
    assert len(verified) == 1


def test_historical_source_needs_the_installed_version_and_a_verified_index(tmp_path, monkeypatch):
    import release_debian_sources as sources

    history = "https://snapshot.debian.org/archive/debian-security/20261001T235959Z/dists/trixie-security"
    requested = []
    checksum = "a" * 64

    def download(url, timeout):
        requested.append(url)
        version = "1" if url.startswith(history + "/") else "2"
        data = lzma.compress(
            f"Package: demo\nVersion: {version}\nChecksums-Sha256:\n {checksum} 16 demo_{version}.dsc\n".encode()
        )
        if url.endswith("/InRelease"):
            return io.BytesIO(f"SHA256:\n {hashlib.sha256(data).hexdigest()} {len(data)} main/source/Sources.xz\n".encode())
        return io.BytesIO(data)

    def verify(args, **kwargs):
        assert args[0] == "gpgv" and kwargs["check"]
        return subprocess.CompletedProcess(args, 0, stdout=Path(args[-1]).read_bytes())

    monkeypatch.setattr(sources, "urlopen", download)
    monkeypatch.setattr(sources.subprocess, "run", verify)
    result = sources.trusted_sources("trixie", {"20261001"}, b"keys", {("demo", "1")}, sources.Downloads())
    assert result == {("demo", "1"): {"demo_1.dsc": (checksum, 16)}}
    assert requested[-2:] == [history + "/InRelease", history + "/main/source/Sources.xz"]


def test_partial_downloads_also_count_against_the_budget(tmp_path, monkeypatch):
    import release_debian_sources as sources

    class Interrupted(io.BytesIO):
        def read(self, size):
            if self.tell():
                raise OSError("abgebrochen")
            return super().read(size)

    responses = iter([Interrupted(b"abcd"), io.BytesIO(b"efgh")])
    monkeypatch.setattr(sources, "urlopen", lambda *args, **kwargs: next(responses))
    monkeypatch.setattr(sources.time, "sleep", lambda delay: None)
    downloads = sources.Downloads()
    downloads.remaining = 7
    with pytest.raises(ValueError, match="Downloadlimit"):
        downloads.fetch("https://example.org", tmp_path / "metadata", 8)
