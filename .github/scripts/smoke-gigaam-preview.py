"""Install a packaged preview and exercise its catalog, downloader and ASR."""

import hashlib
import json
import os
import platform
import re
import struct
import subprocess
import sys
import urllib.request
import wave
from pathlib import Path
from tempfile import TemporaryDirectory


def run(*args, **kwargs):
    return subprocess.run(args, check=True, timeout=900, **kwargs)


def install(package, config, scratch):
    binary_name = config["mainBinaryName"]
    if sys.platform == "darwin":
        mount = scratch / "mount"
        mount.mkdir()
        run("hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", mount, package)
        try:
            bundle, = mount.glob("*.app")
            installed = scratch / bundle.name
            run("ditto", bundle, installed)
            vad = Path("Contents/Resources/resources/models/silero-vad-v6.2-F32.gguf")
            vad_size = (bundle / vad).stat().st_size
            assert vad_size > 0 and (installed / vad).stat().st_size == vad_size
            print(f"Installed bundled Silero VAD at {installed / vad} ({vad_size} bytes)")
        finally:
            run("hdiutil", "detach", mount)
        run("codesign", "--verify", "--deep", "--strict", installed)
        binary = installed / "Contents" / "MacOS" / binary_name
        assert run("lipo", "-archs", binary, capture_output=True, text=True).stdout.strip() == "arm64"
        return [binary], Path.home() / "Library" / "Application Support"

    if sys.platform == "linux":
        assert run("dpkg-deb", "-f", package, "Architecture", capture_output=True, text=True).stdout.strip() == "amd64"
        run("sudo", "apt-get", "update")
        run("sudo", "apt-get", "install", "-y", "xvfb", "xauth", package)
        os.environ["XDG_DATA_HOME"] = str(scratch / "app-data")
        os.environ["HANDY_NO_GTK_LAYER_SHELL"] = "1"
        return ["xvfb-run", "-a", Path("/usr/bin") / binary_name], Path(os.environ["XDG_DATA_HOME"])

    installed = scratch / "installed"
    run(package, "/S", f"/D={installed}")
    binary = installed / f"{binary_name}.exe"
    with binary.open("rb") as executable:
        executable.seek(0x3C)
        header_offset, = struct.unpack("<I", executable.read(4))
        executable.seek(header_offset)
        assert executable.read(6) == b"PE\0\0\x64\x86"
    assert (installed / "msvcp140.dll").is_file()
    return [binary], Path(os.environ["APPDATA"])


def command_json(stdout, expected_type):
    # Some desktop launchers forward diagnostics to stdout as well as stderr.
    decoder = json.JSONDecoder()
    documents = []
    for start in re.finditer(r"(?m)^[{\[]", stdout):
        remainder = stdout[start.start():]
        try:
            document, end = decoder.raw_decode(remainder)
        except json.JSONDecodeError:
            continue
        if isinstance(document, expected_type) and not remainder[end:].split("\n", 1)[0].strip():
            documents.append(document)
    document, = documents
    return document


def captured_log(evidence, label):
    return "\n".join(
        (evidence / f"{label}.{stream}.txt").read_text(encoding="utf-8")
        for stream in ("stdout", "stderr")
    )


def invoke(binary, label, evidence, *args, as_json=False):
    result = subprocess.run(
        [*binary, *args], capture_output=True, encoding="utf-8", errors="replace", timeout=900,
    )
    (evidence / f"{label}.stderr.txt").write_text(result.stderr, encoding="utf-8")
    (evidence / f"{label}.stdout.txt").write_text(result.stdout, encoding="utf-8")
    if result.returncode:
        print(result.stderr)
        print(result.stdout)
        result.check_returncode()
    if as_json:
        expected_type = list if "--list-models" in args else dict
        return command_json(result.stdout, expected_type)


def check_long_form(binary, model_id, settings, scratch, evidence):
    with wave.open(str(scratch / "ru-short.wav"), "rb") as file:
        params = file.getparams()
        russian = file.readframes(file.getnframes())
    with wave.open(str(scratch / "jfk.wav"), "rb") as file:
        english = file.readframes(file.getnframes())

    mixed = scratch / "mixed-long.wav"
    pause = bytes(params.framerate * params.sampwidth)
    with wave.open(str(mixed), "wb") as file:
        file.setparams(params)
        file.writeframes((russian + pause) * 10 + english)

    saved = json.loads(settings.read_text(encoding="utf-8"))
    saved["settings"]["selected_language"] = "auto"
    settings.write_text(json.dumps(saved), encoding="utf-8")
    result = invoke(
        binary, "mixed-long", evidence,
        "--transcribe-file", mixed, "--model", model_id, "--json",
        as_json=True,
    )
    text = result["text"].casefold()
    assert result["audio_secs"] > 120, result
    log = captured_log(evidence, "mixed-long")
    chunks = re.search(r"Decoded ([\d.]+)s of audio in (\d+) chunks", log)
    assert chunks and int(chunks[2]) >= 4, log
    russian_hits = text.count("обязательств")
    english_tail = "country" in text[-240:]
    print(
        f"Long-form Auto: {chunks[1]}s in {chunks[2]} chunks, "
        f"Russian anchor {russian_hits}/10, English tail present: {english_tail}."
    )

    saved["settings"]["long_form_chunking"] = False
    settings.write_text(json.dumps(saved), encoding="utf-8")
    whole = invoke(
        binary, "mixed-whole", evidence,
        "--transcribe-file", mixed, "--model", model_id, "--json",
        as_json=True,
    )
    assert whole["audio_secs"] == result["audio_secs"]
    assert not re.search(
        r"Decoded [\d.]+s of audio in \d+ chunks", captured_log(evidence, "mixed-whole"),
    )
    whole_tail = "country" in whole["text"].casefold()[-240:]
    print(f"Long-form chunking disabled: English tail present: {whole_tail}.")


def verified_download(binary, evidence, app_data, repo_id, quant, model_file):
    model_id = f"{repo_id}/{model_file['filename']}"
    invoke(binary, f"download-{quant}", evidence, "--download-model", model_id)
    artifact = app_data / "models" / model_file["filename"]
    assert artifact.stat().st_size == model_file["size"]
    with artifact.open("rb") as file:
        assert hashlib.file_digest(file, "sha256").hexdigest() == model_file["sha256"]
    return model_id


def main(package_dir, evidence):
    config = json.loads(Path("src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    model = json.loads(Path("src-tauri/src/catalog/gigaam-preview.json").read_text(encoding="utf-8"))
    repo_id = model["repository"]
    files = model["files"]
    default_quant = model["quant"]
    extension = {"darwin": "dmg", "linux": "deb", "win32": "exe"}[sys.platform]
    package, = package_dir.resolve().rglob(f"*.{extension}")
    evidence.mkdir(exist_ok=True)
    with package.open("rb") as file:
        package_hash = hashlib.file_digest(file, "sha256").hexdigest()
    (evidence / "SHA256SUMS").write_text(f"{package_hash}  {package.name}\n", encoding="utf-8")

    with TemporaryDirectory(prefix="handy-smoke-") as tmp:
        # Tauri rejects symlinked executable paths on macOS. TMPDIR can use
        # the /var -> /private/var alias on a hosted runner.
        scratch = Path(tmp).resolve()
        binary, data_root = install(package, config, scratch)
        app_data = data_root / config["identifier"]
        os.environ["HF_HOME"] = str(scratch / "hf")
        os.environ["RUST_LOG"] = "warn,handy_app_lib::managers::transcription=debug,handy_app_lib::audio_toolkit::chunking=debug"
        args = ("--list-models", "--json")
        catalog = invoke(binary, "catalog-before", evidence, *args, as_json=True)
        for quant, model_file in files.items():
            offered, = (item for item in catalog if item["filename"] == model_file["filename"])
            assert offered["id"] == f"{repo_id}/{model_file['filename']}"
            assert not offered["is_downloaded"] and offered["size_mb"] == model_file["size"] // 1048576
            assert "Experimental" in offered["name"] and f"({quant})" in offered["name"]
            assert offered["source"] == {
                "HuggingFace": {"repo_id": repo_id, "revision": model["revision"]},
            }
            assert offered["supported_languages"] == model["languages"]
            assert offered["supports_language_selection"] and not offered["is_custom"]

        model_id = verified_download(
            binary, evidence, app_data, repo_id, default_quant, files[default_quant],
        )

        # Real human speech. Sample provenance is in the pinned transcribe.cpp samples/README.md.
        base = "https://raw.githubusercontent.com/handy-computer/transcribe.cpp/4a4e08f99c62ae1036551c259477fe4f3127f092/samples"
        settings = app_data / "settings_store.json"
        for language, sample, expected_words in (
            ("auto", "ru-short.wav", ("обязательств", "ответственност", "возможност")),
            ("en", "jfk.wav", ("country", "americans", "ask")),
        ):
            wav = scratch / sample
            urllib.request.urlretrieve(f"{base}/{sample}", wav)
            saved = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
            saved.setdefault("settings", {})["selected_language"] = language
            settings.write_text(json.dumps(saved), encoding="utf-8")
            result = invoke(
                binary, language, evidence,
                "--transcribe-file", wav, "--model", model_id, "--json",
                as_json=True,
            )
            assert result["model"] == model_id and result["bound_backend"]
            text = result["text"].casefold()
            assert sum(word in text for word in expected_words) >= 2, result
            logger = captured_log(evidence, language)
            hint = "None" if language == "auto" else f'Some("{language}")'
            assert re.search(rf"transcribe-cpp run: .*language={re.escape(hint)}[, ]", logger), logger
            print(f"{platform.platform()} {language}: {result['text']}")
        check_long_form(binary, model_id, settings, scratch, evidence)


        smallest = min(files, key=lambda quant: files[quant]["size"])
        small_id = verified_download(binary, evidence, app_data, repo_id, smallest, files[smallest])
        result = invoke(
            binary, "smallest-auto", evidence,
            "--transcribe-file", scratch / "ru-short.wav", "--model", small_id, "--json",
            as_json=True,
        )
        assert result["model"] == small_id and result["bound_backend"]
        assert "обязательств" in result["text"].casefold(), result
        print(f"{platform.platform()} {smallest} Auto: {result['text']}")

        catalog = invoke(binary, "catalog-after", evidence, *args, as_json=True)
        for model_file in files.values():
            installed, = (item for item in catalog if item["filename"] == model_file["filename"])
            assert installed["is_downloaded"] == (installed["id"] in {model_id, small_id})


if __name__ == "__main__":
    main(*(Path(arg) for arg in sys.argv[1:]))
