#!/usr/bin/env bash
# Single-file ModelCar transfer tool. Compatible with Bash 3.2 and later.
set +x
set -eo pipefail
umask 077
export LC_ALL=C COPYFILE_DISABLE=1
unset TAR_OPTIONS

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
    cat <<'EOF'
bash modelcars.sh download (IMAGE:TAG [IMAGE:TAG ...] | LIST.json) --bundle DIR
bash modelcars.sh save --bundle DIR --archive FILE.tar.gz
bash modelcars.sh load (--bundle DIR | --archive FILE.tar.gz) [registry options]
bash modelcars.sh upload LIST.json --bundle DIR --registry HOST[:PORT] [registry options]
bash modelcars.sh verify LIST.json (--bundle DIR | --registry HOST[:PORT]) [registry options]

Registry options: --registry HOST[:PORT] --project NAME --ca FILE --authfile FILE
load prompts for missing settings and checks all blobs by HEAD.
upload accepts --check-blobs for the same check. Remote verify reads all blobs.
EOF
}

need() {
    local cmd
    for cmd in "$@"; do
        command -v "$cmd" >/dev/null || die "missing command: $cmd"
    done
}

ask() {
    [[ -t 0 ]] || die 'interactive terminal required; supply missing options explicitly'
    read -r -p "$1: " REPLY || die 'input cancelled'
}

action=$1
case "$action" in
    -h|--help) usage; exit 0 ;;
    download|save|load|upload|verify) shift ;;
    *) usage >&2; exit 2 ;;
esac
bundle='' archive='' registry='' project='' ca='' authfile='' check_blobs='' local_http=''
inputs=()
while (( $# )); do
    case "$1" in
        --bundle|--archive|--registry|--project|--ca|--authfile)
            [[ -n $2 && $2 != -* ]] || die "missing value for $1"
            printf -v "${1#--}" '%s' "$2"
            shift ;;
        --check-blobs) check_blobs=1 ;;
        --local-http) local_http=1 ;;
        -*) die "unknown option: $1" ;;
        *) inputs+=("$1") ;;
    esac
    shift
done

case "$action" in
    download) [[ -n $bundle && ${#inputs[@]} -gt 0 ]] || die 'download requires a list or image:tag and --bundle' ;;
    save) [[ -n $bundle && -n $archive && ${#inputs[@]} == 0 ]] || die 'save requires --bundle and --archive' ;;
    load)
        [[ ${#inputs[@]} == 0 && ( -n $bundle || -n $archive ) && ( -z $bundle || -z $archive ) ]] ||
            die 'load requires exactly one of --bundle or --archive and no list'
        if [[ -z $local_http ]]; then
            if [[ -z $registry ]]; then ask 'Registry host[:port]'; registry=$REPLY; fi
            if [[ -z $project && -t 0 ]]; then ask 'Project [mlops]'; project=$REPLY; fi
            if [[ -z $ca && -t 0 ]]; then
                ask 'CA certificate path (optional, blank for system trust)'
                ca=$REPLY
                [[ $ca != \~/* ]] || ca=$HOME/${ca#\~/}
            fi
        fi
        [[ -n $registry ]] || die 'load requires --registry' ;;
    upload) [[ -n $bundle && -n $registry && ${#inputs[@]} == 1 ]] || die 'upload requires LIST.json, --bundle and --registry' ;;
    verify) [[ ${#inputs[@]} == 1 && ( -n $bundle || -n $registry ) && ( -z $bundle || -z $registry ) ]] ||
        die 'verify requires LIST.json and exactly one of --bundle or --registry' ;;
esac
[[ -z $archive || $action == save || $action == load ]] || die 'unexpected --archive'
[[ -z $check_blobs || $action == upload || $action == load ]] || die 'unexpected --check-blobs'
[[ $bundle != *:* ]] || die "expected --bundle directory without ':'"
if [[ $action == download || $action == save || -z $registry ]]; then
    [[ -z $registry$project$ca$authfile$local_http ]] || die 'unexpected registry options'
fi

need jq skopeo
if command -v sha256sum >/dev/null; then
    sha=(sha256sum)
else
    need shasum
    sha=(shasum -a 256)
fi
if [[ -n $archive ]]; then need tar gzip; fi
tmp=$(mktemp -d "${TMPDIR:-/tmp}/modelcars.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

hash_stream() { "${sha[@]}" | awk '{print "sha256:" $1}'; }

check_file() {
    local file=$1 digest=$2 size=$3 actual
    [[ -f $file && ! -L $file ]] || die "missing or unsafe file: $file"
    if [[ -n $size ]]; then
        [[ $(wc -c < "$file") -eq $size ]] || die "incorrect size: $file"
    fi
    actual=$(hash_stream < "$file")
    [[ $actual == "$digest" ]] || die "digest mismatch: expected $digest, got $actual ($file)"
}

# Normalize both lists before comparing them. No unvalidated name reaches a path.
entries() {
    jq -ers '
        def valid($pattern): type == "string" and test($pattern);
        if length == 1 and (.[0] | type == "array" and length > 0 and
            all(.[]; keys == ["digest","image","tag"] and
                (.image | length <= 200 and valid("^modelcar-[a-z0-9]+([._-][a-z0-9]+)*\\z")) and
                (.tag | valid("^[a-zA-Z0-9_][a-zA-Z0-9._-]{0,127}\\z")) and
                (.digest | valid("^sha256:[0-9a-f]{64}\\z"))) and
            (unique_by(.image,.tag) | length) == length)
        then .[0] | sort_by(.image,.tag)[] | [.image,.tag,.digest] | @tsv
        else error("invalid release list or duplicate target") end
    ' < "$1"
}

# Do not print raw registry errors. They may contain signed URLs.
inspect() {
    local ref=$1 output=$2 policy=$3 reason target repository message
    shift 3
    if skopeo --command-timeout 90s inspect --raw "$@" "$ref" > "$output" 2>"$tmp/error"; then
        return
    fi
    if [[ $policy == optional ]]; then
        target=${ref#docker://*/}
        repository=${target%:*}
        message=$(grep -F 'reading manifest ' "$tmp/error" | tail -n 1 || true)
        message=${message%\"}
        if [[ $message =~ :\ (manifest|name)\ unknown(:|$) ||
              $message == *": unknown: repository $repository not found" ||
              $message == *": unknown: artifact $target not found" ]]; then
            rm -f "$output"
            return
        fi
    fi
    for reason in denied unauthorized timeout x509 'manifest unknown' 'name unknown' 'too many requests'; do
        if grep -Fqi "$reason" "$tmp/error"; then die "inspect failed ($reason): $ref"; fi
    done
    die "inspect failed: $ref (check registry, certificates and access)"
}

copy_image() {
    local src=$1 dst=$2
    shift 2
    skopeo copy --all --preserve-digests "$@" "$src" "$dst" >"$tmp/copy" 2>&1 ||
        die "copy failed: $src -> $dst (check capacity, certificates and access)"
}

resolve_refs() {
    local ref digest name tag
    for ref in "$@"; do
        name=${ref%:*}
        tag=${ref##*:}
        [[ $ref == *:* && ${#name} -le 200 && $name =~ ^modelcar-[a-z0-9]+([._-][a-z0-9]+)*$ &&
            $tag =~ ^[a-zA-Z0-9_][a-zA-Z0-9._-]{0,127}$ ]] || die "invalid model reference: $ref"
        inspect "$source_repo/$ref" "$tmp/raw" required --no-creds
        digest=$(hash_stream < "$tmp/raw")
        jq -n --arg image "$name" --arg tag "$tag" --arg digest "$digest" '{image:$image,tag:$tag,digest:$digest}'
    done | jq -s .
}

# Read raw bytes from files. A command substitution would strip a trailing newline.
descriptor='def valid: (.digest | type == "string" and test("^sha256:[0-9a-f]{64}\\z"))
    and (.size | type == "number" and . > 0 and floor == . and . < 9007199254740992);'

inventory() {
    local ref=$1 root=$tmp/root child platform hash size
    shift
    check_file "$root" "$expected"
    jq -er "$descriptor"'
        if .schemaVersion != 2 then error("invalid manifest")
        elif has("manifests") then
            .manifests | if type != "array" or length == 0 then error("empty index") else . end |
            map(if valid and ([.platform.os,.platform.architecture,.platform.variant // "none"] |
                all(.[]; type == "string" and test("^[A-Za-z0-9._-]+\\z")))
                then [([.platform.os,.platform.architecture,.platform.variant // empty] | join("/")), .digest, .size]
                else error("invalid platform descriptor") end) |
            if (unique_by(.[0]) | length) != length then error("duplicate platform") else .[] | @tsv end
        else ["single-manifest","-",0] | @tsv end
    ' "$root" > "$tmp/platforms"
    : > "$tmp/descriptors"
    while read -r platform hash size; do
        if [[ $hash == - ]]; then
            child=$root
            hash=$expected
        else
            if [[ $ref == oci:* ]]; then
                child=$directory/blobs/sha256/${hash#sha256:}
            else
                child=$tmp/child
                inspect "$ref@$hash" "$child" required "$@"
            fi
            check_file "$child" "$hash" "$size"
        fi
        printf '  %s %s\n' "$platform" "$hash"
        jq -ec "$descriptor"'
            if .schemaVersion == 2 and (.layers | type == "array" and length > 0) then
                .config,.layers[] | if valid then {digest,size} else error("invalid blob descriptor") end
            else error("invalid image manifest") end
        ' "$child" >> "$tmp/descriptors"
    done < "$tmp/platforms"
    jq -ers 'group_by(.digest)[] | if (unique_by(.size) | length) == 1
        then [.[0].digest,.[0].size] | @tsv else error("inconsistent blob size") end' "$tmp/descriptors" > "$tmp/blobs"
    read -r count bytes largest < <(awk '{s+=$2; if ($2>m) m=$2} END {printf "%d %.0f %.0f\n",NR,s,m}' "$tmp/blobs")
    printf '  blobs=%s bytes=%s largest_blob=%s\n' "$count" "$bytes" "$largest"
}

local_inventory() {
    local hash size
    inspect "$local_ref" "$tmp/root" required
    inventory "$local_ref"
    while read -r hash size; do
        check_file "$directory/blobs/sha256/${hash#sha256:}" "$hash" "$size"
    done < "$tmp/blobs"
    echo '  verified local files'
}

download() {
    local repo=$source_repo/$name missing=0 hash size file free
    mkdir -p "$directory"
    inspect "$repo:$tag" "$tmp/root" required --no-creds
    inventory "$repo" --no-creds
    if [[ -f $directory/index.json ]]; then
        inspect "$local_ref" "$tmp/root" required
        check_file "$tmp/root" "$expected"
    fi
    while read -r hash size; do
        file=$directory/blobs/sha256/${hash#sha256:}
        if [[ -e $file ]]; then check_file "$file" "$hash" "$size"; else missing=$((missing+size)); fi
    done < "$tmp/blobs"
    echo "  cached_bytes=$((bytes-missing)) missing_bytes=$missing"
    free=$(df -Pk "$directory" | awk 'END {print $4}')
    (( free * 1024 >= missing )) || die "insufficient space: $directory"
    if (( missing )) || [[ ! -f $directory/index.json ]]; then
        copy_image "$repo@$expected" "$local_ref" --src-no-creds
        local_inventory >/dev/null
    else
        inventory "$local_ref" >/dev/null
    fi
    echo '  verified local files'
}

ensure_login() {
    local username password
    authfile=${authfile:-${REGISTRY_AUTH_FILE:-$HOME/.config/containers/auth.json}}
    if [[ -f $authfile ]] && jq -e --arg host "$registry" '.auths[$host].auth | strings | length > 0' < "$authfile" >/dev/null; then
        return
    fi
    [[ -t 0 ]] || die 'registry login required; run skopeo login or pass --authfile'
    ask Username
    username=$REPLY
    read -rs -p 'Password: ' password || die 'input cancelled'
    echo >&2
    [[ -n $username && -n $password ]] || die 'username and password required'
    mkdir -p "$(dirname "$authfile")"
    printf '%s\n' "$password" | skopeo login "${inspect_flags[@]}" --authfile "$authfile" \
        --username "$username" --password-stdin "$registry" >"$tmp/login" 2>&1 ||
        die "registry login failed: $registry"
}

prepare_registry() {
    [[ $registry =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*(:[0-9]{1,5})?$ ]] || die 'expected --registry host[:port]'
    project=${project:-mlops}
    [[ $project =~ ^[a-z0-9]+([._-][a-z0-9]+)*$ ]] || die 'invalid --project'
    inspect_flags=()
    push_flags=()
    http=(curl -q -s --connect-timeout 30 --speed-limit 1 --speed-time 60)
    origin=https://$registry
    if [[ $action != upload || -n $check_blobs ]]; then need curl; fi
    if [[ -n $local_http ]]; then
        [[ $registry =~ ^127\.0\.0\.1:[0-9]+$ && -z $ca$authfile ]] || die 'only anonymous loopback HTTP is supported'
        origin=http://$registry
        inspect_flags=(--tls-verify=false --no-creds)
        push_flags=(--dest-tls-verify=false --dest-no-creds)
        return
    fi
    if [[ -n $ca ]]; then
        [[ -f $ca ]] || die "expected a CA certificate file: $ca"
        mkdir "$tmp/certs"
        cp "$ca" "$tmp/certs/ca.crt"
        inspect_flags+=(--cert-dir "$tmp/certs")
        push_flags+=(--dest-cert-dir "$tmp/certs")
        http+=(--cacert "$tmp/certs/ca.crt")
    fi
    if [[ $action == load ]]; then ensure_login; fi
    if [[ -n $authfile ]]; then
        inspect_flags+=(--authfile "$authfile")
        push_flags+=(--dest-authfile "$authfile")
    elif [[ $action == verify ]]; then
        inspect_flags+=(--no-creds)
    fi
}

header() {
    awk -v key="$1:" 'tolower($1)==key { sub(/^[^:]+:[ \t]*/, ""); sub(/\r$/, ""); value=$0 } END { print value }' "$tmp/headers"
}

# Credentials stay in private temporary files, never in curl arguments.
authorize() {
    local url=$1 status challenge realm service
    : > "$tmp/auth"
    status=$("${http[@]}" -I -o "$tmp/headers" -w '%{http_code}' "$url") || die 'registry probe failed'
    if [[ $status != 401 ]]; then return; fi
    challenge=$(header www-authenticate)
    if [[ -n $authfile ]]; then
        jq -er --arg host "$registry" '.auths[$host].auth | strings |
            select(test("^[A-Za-z0-9+/]+=*\\z")) | "Authorization: Basic " + .' \
            < "$authfile" > "$tmp/auth" || die 'need a registry-specific login in --authfile'
    fi
    case "$challenge" in
        [Bb][Aa][Ss][Ii][Cc]' '*) return ;;
        [Bb][Ee][Aa][Rr][Ee][Rr]' '*) ;;
        *) die 'unsupported registry authentication challenge' ;;
    esac
    realm=$(printf '%s\n' "$challenge" | sed -n 's/.*[ ,]realm="\([^"]*\)".*/\1/p')
    service=$(printf '%s\n' "$challenge" | sed -n 's/.*[ ,]service="\([^"]*\)".*/\1/p')
    [[ $realm == "https://$registry/"* && $realm != *[?#]* && -z $local_http ]] ||
        die 'blob checks require a same-origin HTTPS token service'
    status=$("${http[@]}" -H "@$tmp/auth" -G --data-urlencode "service=$service" \
        --data-urlencode "scope=repository:$project/$name:pull" -o "$tmp/token" -w '%{http_code}' "$realm") ||
        die 'registry token request failed'
    [[ $status == 200 ]] || die "registry login failed: HTTP $status"
    jq -er '(.token // .access_token) | strings | select(test("^[!-~]+\\z")) |
        "Authorization: Bearer " + .' "$tmp/token" > "$tmp/auth" || die 'missing registry token'
}

check_blobs() {
    local method=$1 base=$origin/v2/$project/$name/blobs hash size url status actual length digest attempt
    read -r hash size < "$tmp/blobs"
    authorize "$base/$hash"
    while read -r hash size; do
        url=$base/$hash
        for attempt in 1 2; do
            if [[ $method == HEAD ]]; then
                "${http[@]}" -H "@$tmp/auth" -I -o "$tmp/headers" "$url" || die "HEAD failed: $hash"
                length=$(header content-length)
            else
                echo "    reading $hash ($size bytes)"
                actual=$("${http[@]}" -H "@$tmp/auth" -D "$tmp/headers" -w '%{stderr}%{size_download}' \
                    "$url" 2>"$tmp/length" | hash_stream) || die "GET failed: $hash"
                length=$(cat "$tmp/length")
            fi
            status=$(awk '/^HTTP\// {s=$2} END {print s}' "$tmp/headers")
            if [[ $status == 401 && $attempt == 1 ]] && grep -q '^Authorization: Bearer ' "$tmp/auth"; then
                authorize "$url"
            else
                break
            fi
        done
        [[ $status == 200 ]] || die "blob $method failed: $hash HTTP $status"
        [[ $length == "$size" ]] || die "incorrect remote blob size: $hash"
        digest=$(header docker-content-digest)
        [[ -z $digest || $digest == "$hash" ]] || die "incorrect remote blob digest header: $hash"
        [[ $method == HEAD || $actual == "$hash" ]] || die "remote blob digest mismatch: $hash"
    done < "$tmp/blobs"
    echo "  verified destination blobs by $method: $count"
}

upload() {
    local repo=$1
    inspect "$repo:$tag" "$tmp/root" optional "${inspect_flags[@]}"
    if [[ -f $tmp/root ]]; then
        inventory "$repo" "${inspect_flags[@]}" >/dev/null
        echo '  matching destination manifests, skipped'
    else
        copy_image "$local_ref" "$repo:$tag" "${push_flags[@]}"
        inspect "$repo:$tag" "$tmp/root" required "${inspect_flags[@]}"
        inventory "$repo" "${inspect_flags[@]}" >/dev/null
        echo '  verified destination manifests'
    fi
    if [[ $action == load || -n $check_blobs ]]; then check_blobs HEAD; fi
}

extract_archive() {
    [[ -f $archive ]] || die "archive not found: $archive"
    # Only ordinary files and directories under relative OCI paths are allowed.
    tar -tvzf "$archive" > "$tmp/types"
    if grep -qv '^[-d]' "$tmp/types"; then die 'unsupported archive member'; fi
    tar -tzf "$archive" > "$tmp/paths"
    if grep -Ev '^(models\.json|modelcar-[a-z0-9._-]+/([a-zA-Z0-9_][a-zA-Z0-9._-]*(/(oci-layout|index\.json|blobs(/(sha256(/[a-f0-9]{64})?)?)?)?)?)?/?)$' "$tmp/paths" >/dev/null; then
        die 'unsafe archive path'
    fi
    bundle=$tmp/extracted
    mkdir "$bundle"
    tar -xzf "$archive" -C "$bundle" --no-same-owner --no-same-permissions
}

save_archive() {
    local parent filename
    parent=$(dirname "$archive")
    filename=$(basename "$archive")
    mkdir -p "$parent"
    archive=$(cd "$parent" && pwd -P)/$filename
    [[ $archive != "$(cd "$bundle" && pwd -P)/"* && ! -L $archive ]] || die 'archive must be outside the bundle'
    tar -czf "$archive" -C "$bundle" -T "$tmp/files"
    echo "saved $images image(s) to $archive"
}

source_repo=docker://docker.io/alaudadockerhub
if [[ $action == load && -n $archive ]]; then extract_archive; fi
if [[ $action == download ]]; then
    if [[ ${#inputs[@]} == 1 && -f ${inputs[0]} ]]; then
        cp "${inputs[0]}" "$tmp/models.json"
    else
        resolve_refs "${inputs[@]}" > "$tmp/models.json"
    fi
    entries "$tmp/models.json" > "$tmp/list"
    mkdir -p "$bundle"
    if [[ ! -e $bundle/models.json ]]; then
        (set -C; cat "$tmp/models.json" > "$bundle/models.json")
    fi
elif [[ $action == load || $action == save ]]; then
    entries "$bundle/models.json" > "$tmp/list"
else
    entries "${inputs[0]}" > "$tmp/list"
fi
if [[ -n $bundle ]]; then
    [[ ! -L $bundle/models.json ]] || die 'unsafe models.json'
    entries "$bundle/models.json" > "$tmp/current"
    cmp -s "$tmp/list" "$tmp/current" || die 'transfer list does not match the trusted list'
fi
if [[ -n $registry ]]; then prepare_registry; fi
images=0 total=0
echo models.json > "$tmp/files"
while read -r name tag expected; do
    directory=$bundle/$name/$tag
    local_ref=oci:$directory:$tag
    target=docker://$registry/$project/$name
    echo "$action $name:$tag digest=$expected"
    if [[ -n $bundle ]]; then
        for path in "$bundle/$name" "$directory" "$directory/oci-layout" "$directory/index.json" "$directory/blobs" "$directory/blobs/sha256"; do
            [[ ! -L $path ]] || die "unsafe bundle path: $path"
        done
    fi
    case "$action" in
        download) download ;;
        save)
            local_inventory
            printf '%s\n' "$name/$tag/oci-layout" "$name/$tag/index.json" "$name/$tag/blobs/sha256/${expected#sha256:}" >> "$tmp/files"
            awk -v dir="$name/$tag/blobs/sha256/" '$2 != "-" {print dir substr($2,8)}' "$tmp/platforms" >> "$tmp/files"
            awk -v dir="$name/$tag/blobs/sha256/" '{print dir substr($1,8)}' "$tmp/blobs" >> "$tmp/files" ;;
        upload|load)
            local_inventory
            echo "  destination $target:$tag"
            upload "$target" ;;
        verify)
            if [[ -n $registry ]]; then
                inspect "$target:$tag" "$tmp/root" required "${inspect_flags[@]}"
                inventory "$target" "${inspect_flags[@]}"
                check_blobs GET
            else
                local_inventory
            fi ;;
    esac
    images=$((images+1))
    total=$((total+bytes))
done < "$tmp/list"
if [[ $action == save ]]; then save_archive; fi
awk -v n="$images" -v size="$total" 'BEGIN {printf "images=%d total_blob_bytes=%s (%.2f GiB)\n",n,size,size/1073741824}'
