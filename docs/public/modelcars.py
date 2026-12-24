#!/usr/bin/env python3
"""Plan, download, save, load, upload or verify digest-pinned ModelCars."""
import argparse
import getpass
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urlencode, urlsplit

SOURCE = "docker.io/alaudadockerhub"
IMAGE_PATTERN = r"modelcar-[a-z0-9]+(?:[._-][a-z0-9]+)*"
TAG_PATTERN = r"[a-zA-Z0-9_][a-zA-Z0-9._-]{0,127}"
PROJECT_PATTERN = r"[a-z0-9]+(?:[._-][a-z0-9]+)*"
DEFAULT_PROJECT = "mlops"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def valid_digest(value):
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value)


def valid_image_tag(name, tag):
    return (isinstance(name, str) and len(name) <= 200 and
            isinstance(tag, str) and re.fullmatch(IMAGE_PATTERN, name) is not None and
            re.fullmatch(TAG_PATTERN, tag) is not None)


def read_list(path):
    entries = json.loads(path.read_text())
    require(isinstance(entries, list) and entries, "expected a nonempty array")
    result = {}
    for item in entries:
        require(isinstance(item, dict) and set(item) == {"image", "tag", "digest"},
                "expected image, tag and digest")
        name, tag, digest = item["image"], item["tag"], item["digest"]
        require(valid_image_tag(name, tag), f"invalid image or tag: {name}:{tag}")
        require(valid_digest(digest), f"{name}:{tag}: invalid digest")
        require((name, tag) not in result, f"duplicate target: {name}:{tag}")
        result[name, tag] = digest
    return result


def parse_ref(value):
    require(isinstance(value, str) and "/" not in value and ":" in value,
            f"expected modelcar image:tag, got {value}")
    name, tag = value.split(":", 1)
    require(valid_image_tag(name, tag), f"invalid model reference: {value}")
    return name, tag


def resolve_refs(refs):
    entries = {}
    for value in refs:
        name, tag = parse_ref(value)
        require((name, tag) not in entries, f"duplicate target: {name}:{tag}")
        raw = inspect(f"docker://{SOURCE}/{name}:{tag}", "--no-creds")
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        doc = manifest(raw, digest)
        require("manifests" in doc or "layers" in doc, f"{name}:{tag}: invalid manifest")
        entries[name, tag] = digest
    return entries


def inspect(ref, *flags, optional=False):
    # Report the reference and return code only. Registry errors can contain signed URLs.
    proc = subprocess.run(["skopeo", "--command-timeout", "90s", "inspect", "--raw",
                           *flags, ref], capture_output=True)
    if proc.returncode:
        error = proc.stderr.lower()
        # Harbor 2.16 reports a missing repository differently from Distribution.
        if optional:
            target = ref.removeprefix("docker://").partition("/")[2].lower().encode()
            repository = target.rpartition(b":")[0]
            if re.search(rb'reading manifest [^\n]+: (?:(?:manifest|name) unknown(?::|"?\s*$)|'
                         rb"unknown: (?:repository " + re.escape(repository) +
                         rb"|artifact " + re.escape(target) + rb") not found\"?\s*$)", error):
                return None
        reason = next((x for x in ("denied", "unauthorized", "timeout", "x509", "manifest unknown",
                                   "name unknown", "too many requests") if x.encode() in error),
                      "check registry and access")
        raise RuntimeError(f"inspect failed ({reason}): {ref}")
    return proc.stdout


def manifest(raw, expected):
    actual = "sha256:" + hashlib.sha256(raw).hexdigest()
    require(actual == expected, f"manifest digest mismatch: expected {expected}, got {actual}")
    doc = json.loads(raw)
    require(isinstance(doc, dict) and doc.get("schemaVersion") == 2, "invalid manifest")
    return doc


def descriptor(entry):
    require(isinstance(entry, dict) and valid_digest(entry.get("digest")) and
            type(entry.get("size")) is int and entry["size"] > 0, "invalid descriptor")
    return entry["digest"], entry["size"]


def inventory(raw, expected, fetch):
    root = manifest(raw, expected)
    blobs, platforms = {}, {}

    def add_image(child):
        require(isinstance(child.get("layers"), list) and child["layers"], "expected image layers")
        for entry in [child.get("config"), *child["layers"]]:
            digest, size = descriptor(entry)
            require(blobs.setdefault(digest, size) == size, f"inconsistent size: {digest}")

    if "manifests" in root:
        require(isinstance(root["manifests"], list) and root["manifests"], "empty index")
        for entry in root["manifests"]:
            digest, size = descriptor(entry)
            platform = entry.get("platform")
            require(isinstance(platform, dict) and platform.get("os") and
                    platform.get("architecture"), "missing platform")
            key = "/".join(filter(None, [platform["os"], platform["architecture"],
                                         platform.get("variant")]))
            require(key not in platforms, f"duplicate platform: {key}")
            platforms[key] = digest
            data = fetch(digest)
            require(len(data) == size, f"incorrect manifest size: {digest}")
            add_image(manifest(data, digest))
    else:
        platforms["single-manifest"] = expected
        add_image(root)
    return platforms, blobs


def blob_path(directory, digest):
    require(valid_digest(digest), "invalid digest")
    return directory / "blobs" / "sha256" / digest[7:]


def project_of(args):
    return getattr(args, "project", None) or DEFAULT_PROJECT


def check_blobs(args, name, blobs, *, full=False):
    """Check metadata or stream each config/layer once. Never forward credentials to a different host."""
    host = args.registry
    repository = f"{project_of(args)}/{name}"
    if args.local_http:
        if not re.fullmatch(r"127\.0\.0\.1:\d+", host) or args.authfile:
            raise ValueError("only anonymous loopback HTTP is supported")
        conn = http.client.HTTPConnection(host, timeout=60)
    else:
        context = ssl.create_default_context()
        if args.cert_dir:
            for ca in args.cert_dir.glob("*.crt"):
                context.load_verify_locations(cafile=str(ca))
        conn = http.client.HTTPSConnection(host, context=context, timeout=60)
    try:
        headers = login(conn, host, repository, next(iter(blobs)), args.authfile)
        method = "GET" if full else "HEAD"
        total_blobs = len(blobs)
        for index, (digest, size) in enumerate(blobs.items(), 1):
            path = f"/v2/{repository}/blobs/{digest}"
            conn.request(method, path, headers=headers)
            response = conn.getresponse()
            # A long readback can outlive the registry bearer token.
            if response.status == 401 and headers.get("Authorization", "").startswith("Bearer "):
                conn.close()
                headers = login(conn, host, repository, digest, args.authfile)
                conn.request(method, path, headers=headers)
                response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f"blob {method} failed: {digest} HTTP {response.status}")
            if not full and response.getheader("Content-Length") != str(size):
                raise ValueError(f"incorrect remote blob size: {digest}")
            if response.getheader("Docker-Content-Digest", digest) != digest:
                raise ValueError(f"incorrect remote blob digest header: {digest}")
            if full:
                print(f"    blob {index}/{total_blobs} size={size} {digest}", flush=True)
                next_mark = [256 * 1024 * 1024]

                def progress(count, total, mark=next_mark):
                    if count >= mark[0]:
                        print(f"      read {count / 2**20:.0f}/{total / 2**20:.0f} MiB",
                              flush=True)
                        while mark[0] <= count:
                            mark[0] += 256 * 1024 * 1024

                verify_stream(response, digest, size, digest, progress)
            else:
                response.read()
    except http.client.HTTPException:
        raise RuntimeError("registry returned an invalid HTTP response") from None
    finally:
        conn.close()


def login(conn, host, repository, digest, authfile):
    # Probe the repository, since /v2/ itself can allow anonymous access.
    conn.request("HEAD", f"/v2/{repository}/blobs/{digest}")
    response = conn.getresponse()
    response.read()
    if response.status != 401:
        return {}
    challenge = response.getheader("WWW-Authenticate", "")
    scheme, _, params = challenge.partition(" ")
    headers = {}
    if authfile:
        auth = json.loads(authfile.read_text()).get("auths", {}).get(host, {}).get("auth")
        if not isinstance(auth, str) or not re.fullmatch(r"[A-Za-z0-9+/]+=*", auth):
            raise ValueError("blob checks need a registry-specific login in --authfile")
        headers["Authorization"] = "Basic " + auth
    if scheme.lower() == "basic":
        return headers
    if scheme.lower() != "bearer":
        raise RuntimeError("unsupported registry authentication challenge")
    fields = dict(re.findall(r'([a-z]+)="([^"]*)"', params))
    realm = urlsplit(fields.get("realm", ""))
    if (realm.scheme != "https" or realm.netloc != host or not realm.path.startswith("/")
            or realm.query or realm.fragment):
        raise ValueError("blob checks require a same-origin HTTPS token service")
    query = urlencode({"service": fields.get("service", ""), "scope": f"repository:{repository}:pull"})
    conn.request("GET", realm.path + "?" + query, headers=headers)
    response = conn.getresponse()
    if response.status != 200:
        raise RuntimeError(f"registry login failed: HTTP {response.status}")
    data = json.loads(response.read(1024 * 1024))
    token = data.get("token") or data.get("access_token")
    if not isinstance(token, str) or not token or not token.isprintable():
        raise RuntimeError("registry did not return a usable access token")
    return {"Authorization": "Bearer " + token}


def verify_stream(stream, digest, size, label, progress=None):
    h = hashlib.sha256()
    count = 0
    for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
        count += len(chunk)
        require(count <= size, f"oversized blob: {label}")
        h.update(chunk)
        if progress:
            progress(count, size)
    require(count == size, f"truncated blob: {label}")
    require(h.hexdigest() == digest[7:], f"corrupted blob: {label}")


def verify_blob(path, digest, size):
    require(path.is_file() and path.stat().st_size == size, f"missing or truncated blob: {path}")
    with path.open("rb") as f:
        verify_stream(f, digest, size, path)


def local_inventory(directory, tag, expected):
    raw = inspect(f"oci:{directory}:{tag}")
    platforms, blobs = inventory(raw, expected, lambda d: blob_path(directory, d).read_bytes())
    for digest, size in blobs.items():
        verify_blob(blob_path(directory, digest), digest, size)
    return platforms, blobs


def remote_inventory(repo, tag, expected, flags, optional=False):
    raw = inspect(f"{repo}:{tag}", *flags, optional=optional)
    if raw is None:
        return None
    return inventory(raw, expected, lambda d: inspect(f"{repo}@{d}", *flags))


def copy_image(src, dst, flags):
    proc = subprocess.run(["skopeo", "copy", "--all", "--preserve-digests", *flags, src, dst],
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if proc.returncode:
        raise RuntimeError(f"copy failed ({proc.returncode}): {src} -> {dst}")


def download(src, directory, tag, expected, blobs, flags):
    directory.mkdir(parents=True, exist_ok=True)
    if (directory / "index.json").exists():
        # Never overwrite a different tag mapping in an existing layout.
        manifest(inspect(f"oci:{directory}:{tag}"), expected)
    remaining = sum(blobs.values())
    for digest, size in blobs.items():
        path = blob_path(directory, digest)
        if path.exists():
            verify_blob(path, digest, size)
            remaining -= size
    print(f"  cached_bytes={sum(blobs.values()) - remaining} missing_bytes={remaining}", flush=True)
    require(shutil.disk_usage(directory).free >= remaining, f"insufficient space: {directory}")
    if remaining or not (directory / "index.json").exists():
        copy_image(src, f"oci:{directory}:{tag}", flags)
    local_inventory(directory, tag, expected)


def transfer(args, entries):
    require(args.action in ("plan", "download", "upload", "verify", "load"), "unsupported action")
    source_flags = ["--no-creds"]
    pull_flags = ["--src-no-creds"]
    dest_flags, push_flags = [], []
    if args.authfile:
        dest_flags.extend(["--authfile", str(args.authfile)])
        push_flags.extend(["--dest-authfile", str(args.authfile)])
    if args.cert_dir:
        dest_flags.extend(["--cert-dir", str(args.cert_dir)])
        push_flags.extend(["--dest-cert-dir", str(args.cert_dir)])
    if args.local_http:
        dest_flags = ["--tls-verify=false", "--no-creds"]
        push_flags = ["--dest-tls-verify=false", "--dest-no-creds"]
    total = 0
    for (name, tag), digest in entries.items():
        if args.bundle:
            directory = args.bundle / name / tag
            local = f"oci:{directory}:{tag}"
        if args.action == "verify" and args.registry:
            dst = f"docker://{args.registry}/{project_of(args)}/{name}"
            print(f"verify {dst}:{tag}", flush=True)
            flags = list(dest_flags)
            if not args.authfile and not args.local_http:
                flags.append("--no-creds")
            platforms, blobs = remote_inventory(dst, tag, digest, flags)
        elif args.action == "verify":
            print(f"verify {local}", flush=True)
            platforms, blobs = local_inventory(directory, tag, digest)
        elif args.action in ("upload", "load"):
            dst = f"docker://{args.registry}/{project_of(args)}/{name}"
            print(f"{local} -> {dst}:{tag}", flush=True)
            platforms, blobs = local_inventory(directory, tag, digest)
        else:
            src = f"docker://{SOURCE}/{name}"
            if args.action == "download":
                print(f"{src}:{tag} -> {local}", flush=True)
            else:
                print(f"inspect {src}:{tag}", flush=True)
                if args.registry:
                    print(f"  planned destination={args.registry}/{project_of(args)}/{name}:{tag}")
            platforms, blobs = remote_inventory(src, tag, digest, source_flags)
        print(f"  digest={digest}")
        for platform, child in platforms.items():
            print(f"  {platform} {child}")
        size = sum(blobs.values())
        print(f"  blobs={len(blobs)} bytes={size} largest_blob={max(blobs.values())}", flush=True)
        total += size
        if args.action == "verify":
            if args.registry:
                check_blobs(args, name, blobs, full=True)
                print(f"  verified destination blobs by GET and SHA-256: {len(blobs)}")
            else:
                print("  verified local files")
            continue
        if args.action == "plan":
            continue
        if args.action == "download":
            download(f"{src}@{digest}", directory, tag, digest, blobs, pull_flags)
            print("  verified local files")
            continue
        exists = remote_inventory(dst, tag, digest, dest_flags, optional=True) is not None
        if not exists:
            copy_image(local, f"{dst}:{tag}", push_flags)
            remote_inventory(dst, tag, digest, dest_flags)
        print("  matching destination manifests, skipped" if exists
              else "  verified destination manifests", flush=True)
        if args.action == "load" or args.check_blobs:
            check_blobs(args, name, blobs)
            print(f"  verified destination blobs by HEAD: {len(blobs)}")
    print(f"images={len(entries)} total_blob_bytes={total} ({total / 2**30:.2f} GiB)")


def save_bundle(bundle, archive):
    require(bundle.is_dir(), f"bundle not found: {bundle}")
    entries = read_list(bundle / "models.json")
    archive = archive.resolve()
    require(bundle.resolve() not in archive.parents, "archive must be outside the bundle")
    for name, tag in entries:
        directory = bundle / name / tag
        require((directory / "oci-layout").is_file() and (directory / "index.json").is_file(),
                f"missing OCI layout: {directory}")
    archive.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "w:gz", compresslevel=6) as tar:
        tar.add(bundle / "models.json", arcname="models.json")
        for name, tag in entries:
            tar.add(bundle / name / tag, arcname=f"{name}/{tag}")
    print(f"saved {len(entries)} image(s) to {archive} ({archive.stat().st_size} bytes)")


def extract_archive(archive, directory):
    require(archive.is_file(), f"archive not found: {archive}")
    root = directory.resolve()
    with tarfile.open(archive, "r:*") as tar:
        members = tar.getmembers()
        for member in members:
            name = PurePosixPath(member.name)
            require(member.name and not name.is_absolute() and ".." not in name.parts,
                    f"unsafe archive path: {member.name}")
            require(member.isfile() or member.isdir(), f"unsupported archive member: {member.name}")
            destination = (directory / member.name).resolve()
            require(destination == root or root in destination.parents,
                    f"unsafe archive path: {member.name}")
        for member in members:
            destination = directory / member.name
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            require(source is not None, f"unreadable archive member: {member.name}")
            with source, destination.open("wb") as out:
                shutil.copyfileobj(source, out, 4 * 1024 * 1024)


def load_archive(args):
    with tempfile.TemporaryDirectory(prefix="modelcar-load-") as tmp:
        bundle = Path(tmp)
        extract_archive(args.archive, bundle)
        entries = read_list(bundle / "models.json")
        args.bundle = bundle
        transfer(args, entries)


def load_source(args):
    if args.archive is not None:
        load_archive(args)
        return
    require((args.bundle / "models.json").is_file(), f"missing models.json: {args.bundle}")
    entries = read_list(args.bundle / "models.json")
    transfer(args, entries)


def default_authfile():
    value = os.environ.get("REGISTRY_AUTH_FILE")
    return Path(value) if value else Path.home() / ".config" / "containers" / "auth.json"


def authfile_has_login(authfile, registry):
    try:
        data = json.loads(authfile.read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return False
    auths = data.get("auths") if isinstance(data, dict) else None
    if not isinstance(auths, dict):
        return False
    entry = auths.get(registry)
    return isinstance(entry, dict) and bool(entry.get("auth") or entry.get("identitytoken"))


def prepare_cert_path(args):
    cert = getattr(args, "ca", None)
    if cert is None:
        return
    path = Path(cert).expanduser()
    require(not path.is_dir(), f"expected a CA certificate file, not a directory: {path}")
    require(path.is_file(), f"CA certificate file not found: {path}")
    tempdir = tempfile.TemporaryDirectory(prefix="modelcar-certs-")
    name = path.name if path.name.endswith(".crt") else path.name + ".crt"
    shutil.copyfile(path, Path(tempdir.name) / name)
    args.cert_dir = Path(tempdir.name)
    args._cert_tmp = tempdir


def ask(prompt, default=None):
    require(sys.stdin.isatty(), "interactive terminal required; pass the missing options explicitly")
    suffix = f" [{default}]" if default else ""
    value = input(f"{prompt}{suffix}: ").strip()
    if not value and default is not None:
        return default
    return value


def ensure_login(args):
    if args.local_http:
        return
    authfile = args.authfile or default_authfile()
    if not authfile_has_login(authfile, args.registry):
        require(sys.stdin.isatty(), "registry login required; pass --authfile or run interactively")
        username = ask("Username")
        password = getpass.getpass("Password: ")
        require(username and password, "registry username/password cannot be empty")
        authfile.parent.mkdir(parents=True, exist_ok=True)
        command = ["skopeo", "login", "--authfile", str(authfile)]
        if args.cert_dir:
            command.extend(["--cert-dir", str(args.cert_dir)])
        command.extend(["--username", username, "--password-stdin", args.registry])
        proc = subprocess.run(command, input=password + "\n", text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode:
            raise RuntimeError(f"registry login failed ({args.registry})")
    args.authfile = authfile


def input_entries(parser, args):
    if not args.list:
        parser.error(f"{args.action} requires a release list or image:tag reference")
    treat_as_file = (args.action in ("upload", "verify") or len(args.list) != 1 or
                     args.list[0].endswith(".json") or "/" in args.list[0] or
                     Path(args.list[0]).is_file())
    if treat_as_file:
        if len(args.list) != 1:
            parser.error("expected one release list file")
        return read_list(Path(args.list[0]))
    return resolve_refs(args.list)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "download", "upload", "verify", "save", "load"])
    parser.add_argument("list", nargs="*",
                        help="release list JSON or image:tag references for plan/download")
    parser.add_argument("--registry", help="destination host[:port]")
    parser.add_argument("--project",
                        help="destination project/path in registry (default: mlops; load prompts)")
    parser.add_argument("--bundle", type=Path, help="offline transfer directory")
    parser.add_argument("--archive", type=Path, help="compressed transfer archive for save/load")
    parser.add_argument("--authfile", type=Path, help="destination authfile for Skopeo")
    parser.add_argument("--ca", type=Path, help="CA certificate .crt file path")
    parser.add_argument("--check-blobs", action="store_true",
                        help="verify each destination blob by HEAD, also on repeated uploads")
    parser.add_argument("--local-http", action="store_true",
                        help="anonymous HTTP on 127.0.0.1:port for isolated tests only")
    args = parser.parse_args()
    args.cert_dir = None
    if args.action == "save":
        if args.bundle is None or args.archive is None:
            parser.error("save requires --bundle and --archive")
        if args.list:
            parser.error("save does not take a release list")
        if ":" in str(args.bundle):
            parser.error("expected --bundle directory without ':'")
        save_bundle(args.bundle, args.archive)
        return
    if args.action == "load":
        if (args.archive is None) == (args.bundle is None):
            parser.error("load requires exactly one of --archive or --bundle")
        if args.list:
            parser.error("load takes no release list")
        if args.local_http:
            if not args.registry:
                parser.error("load requires --registry")
        else:
            if not args.registry:
                args.registry = ask("Registry host[:port]")
            if args.project is None:
                args.project = ask("Project", DEFAULT_PROJECT)
            if args.ca is None and sys.stdin.isatty():
                value = ask("CA certificate path (optional, blank for system trust)", "")
                if value:
                    args.ca = Path(value).expanduser()
    if args.project is None:
        args.project = DEFAULT_PROJECT
    if not re.fullmatch(PROJECT_PATTERN, args.project):
        parser.error("expected lowercase --project name, for example foo")
    if args.action in ("upload", "verify", "load"):
        prepare_cert_path(args)
    if args.action == "verify":
        if (args.bundle is None) == (args.registry is None):
            parser.error("verify requires exactly one of --bundle or --registry")
        if args.bundle and (args.authfile or args.ca or args.local_http):
            parser.error("offline verification does not use registry options")
    if args.check_blobs and args.action not in ("upload", "load"):
        parser.error("--check-blobs requires upload or load")
    if args.local_http and (not (args.registry or "").startswith("127.0.0.1:") or
                            args.authfile or args.ca):
        parser.error("--local-http requires an anonymous loopback registry")
    if (args.action in ("upload", "load") or args.registry is not None) and not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9.-]*(?::[0-9]{1,5})?", args.registry or ""):
        parser.error("expected --registry host[:port], without scheme, credentials or project")
    if (args.action in ("download", "upload") and not args.bundle) or ":" in str(args.bundle):
        parser.error("expected --bundle directory without ':'")
    if args.action == "load":
        ensure_login(args)
        load_source(args)
        return
    entries = input_entries(parser, args)
    if args.action == "upload" or (args.action == "verify" and args.bundle):
        require(read_list(args.bundle / "models.json") == entries,
                "transfer list does not match the trusted list")
    if args.action == "download":
        args.bundle.mkdir(parents=True, exist_ok=True)
        path = args.bundle / "models.json"
        if not path.exists():
            with path.open("x") as out:
                json.dump([dict(image=name, tag=tag, digest=d) for (name, tag), d in entries.items()],
                          out, indent=2)
        require(read_list(path) == entries, "bundle already contains a different list")
    transfer(args, entries)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (EOFError, OSError, RuntimeError, ValueError, TypeError) as exc:
        sys.exit(f"ERROR: {exc}")
