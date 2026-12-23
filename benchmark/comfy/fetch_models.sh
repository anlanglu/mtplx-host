#!/usr/bin/env bash
# Download every model file S.'s workflows need (v2's 21, plus the v3 kit's bf16 alternates and extras) into the host ComfyUI
# install (~/.local_ai/comfyui/ComfyUI/models). ~230 GB total; run it detached:
#
#   nohup ./fetch_models.sh > ~/.local_ai/logs/comfy-fetch.nohup.log 2>&1 &
#
# Strategy (measured 2026-12-05): the xet CDN throttles PER CONNECTION and
# goes slack over time — hf download / a single curl stream crawls at ~1 MB/s,
# but many parallel range connections sustain a few MB/s aggregate (8 conns on
# one IP: ~1.7 MB/s; 16 across three probed IPs: ~4-6 MB/s in bursts). So
# every file is downloaded in up to 16 parallel chunks (64 MB+) spread
# round-robin over the three fastest us.aws.cdn.hf.co IPs (4 MB probe each,
# the q4ou-curl-fetch.sh pattern), then concatenated. 230 GB should take
# hours, not days.
#
# Idempotent: a file at its expected size is skipped; each file gets 3
# attempts; each family prints a FAMILY-DONE marker when complete. Gated
# repos (FLUX.3 Klein, LTX 2.5) need the license accepted once with the
# host's HF account (hf auth login) — the token in ~/.cache/huggingface/token
# is sent with every request.
#
#   ./fetch_models.sh --check            # list what is missing, download nothing
#   ./fetch_models.sh ming fibo          # only these families (or: all)
set -u

COMFY_ROOT="${COMFY_ROOT:-$HOME/.local_ai/comfyui}"
MODELS="$COMFY_ROOT/ComfyUI/models"
LOG="${COMFY_FETCH_LOG:-$HOME/.local_ai/logs/comfy-fetch.log}"
mkdir -p "$(dirname "$LOG")"
TOK="$(cat "$HOME/.cache/huggingface/token" 2>/dev/null || true)"
# The token goes to curl through a private header FILE (curl -H @file), never on the command
# line: `ps` shows every process's arguments to every local account on this Mac.
AUTH_HDR=""
if [ -n "$TOK" ]; then
  AUTH_HDR="$(mktemp "${TMPDIR:-/tmp}/hf-auth.XXXXXX")"
  chmod 600 "$AUTH_HDR"
  printf 'Authorization: Bearer %s\n' "$TOK" > "$AUTH_HDR"
  trap 'rm -f "$AUTH_HDR"' EXIT
fi
CHUNK_MB=64
MAX_PAR=16
TOP_IPS=3

# family|repo|path-in-repo|dest under models/ — dest defaults to the repo path
# when it already starts with the right subfolder (G's mirrors need the move).
FILES=(
# H. Ming Image 0.2 (bf16 — the family most likely to run on MPS as-is)
"ming|Comfy-Org/Ming-Image|diffusion_models/ming_image_0.2_design_bf16.safetensors|"
"ming|Comfy-Org/Ming-Image|text_encoders/ming_image_0.2_ling_mini_2.0_w4a8.safetensors|"
"ming|Comfy-Org/Ming-Image|vae/ming_image_vae_bf16.safetensors|"
# J. Ideogram v4 (fp8_scaled)
"ideogram|Comfy-Org/Ideogram-4|diffusion_models/ideogram4_fp8_scaled.safetensors|"
"ideogram|Comfy-Org/Ideogram-4|diffusion_models/ideogram4_unconditional_fp8_scaled.safetensors|"
"ideogram|Comfy-Org/Ideogram-4|text_encoders/qwen3vl_8b_fp8_scaled.safetensors|"
# I. Fibo 2.0 (shares qwen3vl_4b_int8 + flux2-vae with B)
"fibo|Comfy-Org/Fibo-2.0|diffusion_models/fibo2_dev_int8_convrot.safetensors|"
"fibo|Comfy-Org/Fibo-2.0|text_encoders/qwen3vl_4b_int8_convrot.safetensors|"
"fibo|Comfy-Org/Fibo-2.0|vae/flux2-vae.safetensors|"
# A. Qwen-Image 2.1 (int8_convrot)
"qwen_image_2_1|Comfy-Org/Qwen-Image-2.1|diffusion_models/qwen_image_2.1_int8_convrot.safetensors|"
"qwen_image_2_1|Comfy-Org/Qwen-Image-2.1|diffusion_models/qwen_image_2.1_turbo_int8_convrot.safetensors|"
"qwen_image_2_1|Comfy-Org/Qwen-Image-2.1|text_encoders/qwen3vl_8b_int8_convrot.safetensors|"
"qwen_image_2_1|Comfy-Org/Qwen-Image-2.1|text_encoders/qwen3.5_9b_qwen_image_2.1_pe_t2i.int8_convrot.safetensors|"
"qwen_image_2_1|Comfy-Org/Qwen-Image-2.1|text_encoders/qwen3.5_9b_qwen_image_2.1_pe_i2i.int8_convrot.safetensors|"
"qwen_image_2_1|Comfy-Org/Qwen-Image-2.1|vae/qwen_image_2.1_vae_bf16.safetensors|"
# D. MiniMax-H3 Image (nvfp4_awq text encoder is shared with E)
"minimax_h3_image|Comfy-Org/MiniMax-H3-Image|diffusion_models/minimax_h3_image_pruned_int8_convrot.safetensors|"
"minimax_h3_image|Comfy-Org/MiniMax-H3-Image|text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors|"
"minimax_h3_image|Comfy-Org/MiniMax-H3-Image|text_encoders/qwen3.5_9b_w4a8_gptq.safetensors|"
"minimax_h3_image|Comfy-Org/MiniMax-H3-Image|vae/minimax_h3_image_vae_fp16.safetensors|"
# E. MiniMax-H3 Video
"minimax_h3_video|Comfy-Org/MiniMax-H3|diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors|"
"minimax_h3_video|Comfy-Org/MiniMax-H3|loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors|"
"minimax_h3_video|Comfy-Org/MiniMax-H3|vae/minimax_h3_video_vae_int8_convrot.safetensors|"
"minimax_h3_video|Comfy-Org/MiniMax-H3|vae/minimax_h3_audio_vae_fp32.safetensors|"
# C. Krea 2 Turbo (fp8_scaled)
"krea_2|Comfy-Org/Krea-2|diffusion_models/krea2_turbo_fp8_scaled.safetensors|"
"krea_2|Comfy-Org/Krea-2|text_encoders/qwen3vl_4b_fp8_scaled.safetensors|"
"krea_2|Comfy-Org/Krea-2|vae/qwen_image_vae.safetensors|"
"krea_2|Comfy-Org/Krea-2|loras/krea2_style_reference.safetensors|"
# B. FLUX.3 Klein (gated: accept the FLUX license on the repo page)
"flux_3_klein|black-forest-labs/flux-3-image-klein-comfy|diffusion_models/flux3-image-klein-int8-convrot.safetensors|"
"flux_3_klein|black-forest-labs/flux-3-image-klein-comfy|text_encoders/qwen3.5_9b_flux3_prompt_upsampler_w4a8.safetensors|"
# F. LTX 2.5 (gated: accept the LTX community license; gemma-4 TE is ungated)
"ltx_2_5|Lightricks/LTX-2.5|diffusion_models/ltx-2.5-22b-distilled-transformer-comfy-int8-convrot.safetensors|"
"ltx_2_5|Lightricks/LTX-2.5|text_encoders/gemma4-12b-with-proj-ltx-2.5-comfy-int8-convrot.safetensors|"
"ltx_2_5|Lightricks/LTX-2.5|latent_upscale_models/ltx-2.5-latent-spatial-upscaler-x2-bf16-1.0.safetensors|"
"ltx_2_5|Lightricks/LTX-2.5|vae/ltx-2.5-video-vae-bf16.safetensors|"
"ltx_2_5|Lightricks/LTX-2.5|vae/ltx-2.5-audio-vae-bf16.safetensors|"
"ltx_2_5|Comfy-Org/gemma-4|text_encoders/gemma4_e2b_it_int8_convrot.safetensors|"
# G. FLUX Fill outpaint (ungated mirrors of the official repos)
"flux_fill|Comfy-Org/flux1-dev|split_files/diffusion_models/flux1-fill-dev.safetensors|diffusion_models/flux1-fill-dev.safetensors"
"flux_fill|Comfy-Org/Lumina_Image_2.0_Repackaged|split_files/vae/ae.safetensors|vae/ae.safetensors"
"flux_fill|comfyanonymous/flux_text_encoders|t5xxl_fp16.safetensors|text_encoders/t5xxl_fp16.safetensors"
"flux_fill|comfyanonymous/flux_text_encoders|clip_l.safetensors|text_encoders/clip_l.safetensors"
# --- v3 kit additions (comfyui-agent-kit-v3-macos/model_compatibility.json) ------
# The bf16 alternates of the families whose kit files are int8_convrot / fp8 /
# nvfp4 (emulated on MPS, slow) plus the assets the v3 workflows reference that
# the v2 list above did not. bf16 runs natively on macOS 14+.
# fibo_bf16, qwen_bf16, krea_bf16, klein_bf16, ltx_bf16: ~220 GB; extras ~30 GB.
"fibo_bf16|Comfy-Org/Fibo-2.0|diffusion_models/fibo2_dev_bf16.safetensors|"
"fibo_bf16|Comfy-Org/Fibo-2.0|diffusion_models/fibo2_edit_turbo_bf16.safetensors|"
"qwen_bf16|Comfy-Org/Qwen-Image-2.1|diffusion_models/qwen_image_2.1_bf16.safetensors|"
"qwen_bf16|Comfy-Org/Qwen-Image-2.1|diffusion_models/qwen_image_2.1_turbo_bf16.safetensors|"
"qwen_bf16|Comfy-Org/Qwen-Image-2.1|text_encoders/qwen3vl_8b_bf16.safetensors|"
"krea_bf16|Comfy-Org/Krea-2|diffusion_models/krea2_turbo_bf16.safetensors|"
"krea_bf16|Comfy-Org/Krea-2|diffusion_models/krea2_raw_bf16.safetensors|"
"krea_bf16|Comfy-Org/Krea-2|text_encoders/qwen3vl_4b_bf16.safetensors|"
"klein_bf16|black-forest-labs/flux-3-image-klein-comfy|diffusion_models/flux3-image-klein-bf16.safetensors|"
"ltx_bf16|Lightricks/LTX-2.5|diffusion_models/ltx-2.5-22b-distilled-transformer-bf16.safetensors|"
"ltx_bf16|Lightricks/LTX-2.5|text_encoders/gemma4-12b-with-proj-ltx-2.5-bf16.safetensors|"
# H3 image: the kit's 32B text encoder is nvfp4_awq (no MPS kernel: it runs emulated on the CPU,
# ~3-5 s/token). The same repo ships an int8_convrot encoder (the format fibo/qwen already run in
# on MPS) and a bf16 one (51.5 GB, in Comfy-Org/MiniMax-H3; add it if int8 is not enough).
"h3_enc|Comfy-Org/MiniMax-H3-Image|text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors|"
# S.'s exact list for the Mac (2026-12-05): krea turbo bf16, the Ming int8 encoder, H3 image bf16.
# (His 4th file, the H3 32B int8 encoder, is family h3_enc above.) Run this family first.
"macpicks|Comfy-Org/Krea-2|diffusion_models/krea2_turbo_bf16.safetensors|"
"macpicks|Comfy-Org/Ming-Image|text_encoders/ming_image_0.2_ling_mini_2.0_int8_convrot.safetensors|"
"macpicks|Comfy-Org/MiniMax-H3-Image|diffusion_models/minimax_h3_image_pruned_bf16.safetensors|"
"extras|Comfy-Org/Krea-2|loras/krea2_darkbrush.safetensors|"
"extras|Comfy-Org/Krea-2|loras/krea2_dotmatrix.safetensors|"
"extras|Comfy-Org/Krea-2|loras/krea2_retroanime.safetensors|"
"extras|Comfy-Org/Krea-2|loras/krea2_softwatercolor.safetensors|"
"extras|conradlocke/krea2-identity-edit|krea2_identity_edit_v2_r128.safetensors|loras/krea2_identity_edit_v2_r128.safetensors"
"extras|LBH-123-AI/Minimax_h3_latent_Upscaler|minimax_h3_latent_upscaler_3d_conv_v1/minimax_h3_latent_upscaler_3d_conv_v1_bf16.safetensors|latent_upscale_models/minimax_h3_latent_upscaler_3d_conv_v1_bf16.safetensors"
"audio|Comfy-Org/stable-audio-3|text_encoders/t5gemma_b_b_ul2.safetensors|"
"audio|Comfy-Org/stable-audio-3|checkpoints/stable_audio_3_small_sfx.safetensors|"
"audio|Comfy-Org/stable-audio-3|checkpoints/stable_audio_3_medium.safetensors|"
"audio|Comfy-Org/ACE-Step-1.5|checkpoints/ace_step_1.5_turbo_aio.safetensors|"
)
# G's RealESRGAN export model comes from GitHub, not HF:
PTH_URL="https://github.com/Xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth"

CHECK=0
WANT=""
REPO=""
TO=""
while [ $# -gt 0 ]; do
  case "$1" in
    --check) CHECK=1 ;;
    # --repo OWNER/NAME --to DIR: mirror a whole HF repo (every file, same paths) into DIR with
    # the same parallel-chunk downloader, e.g. a diffusers repo for mflux to load as a local path.
    --repo) REPO="${2:?--repo needs OWNER/NAME}"; shift ;;
    --to) TO="${2:?--to needs a folder}"; shift ;;
    all) WANT="" ;;
    *) WANT="$WANT $1" ;;
  esac
  shift
done
if [ -n "$REPO" ]; then
  [ -n "$TO" ] || { echo "--repo needs --to DIR" >&2; exit 2; }
  MODELS="$TO"
  WANT="repo"           # only this repo's files: no flux_fill / extras .pth side downloads into DIR
  FILES=()
  while IFS= read -r p; do
    [ -n "$p" ] && FILES+=("repo|$REPO|$p|")
  done < <(curl -s -m 60 ${AUTH_HDR:+-H @"$AUTH_HDR"} "https://huggingface.co/api/models/$REPO/tree/main?recursive=true" \
           | python3 -c 'import json,sys; [print(x["path"]) for x in json.load(sys.stdin) if x.get("type") == "file"]')
  [ ${#FILES[@]} -gt 0 ] || { echo "no files listed for $REPO (gated and not accepted? typo?)" >&2; exit 1; }
  echo "$REPO: ${#FILES[@]} files -> $TO" >&2
fi

wanted() { # family -> 0 when in scope (bash 3.2 safe: no empty-array expansion)
  [ -z "$WANT" ] && return 0
  case " $WANT " in *" $1 "*) return 0 ;; *) return 1 ;; esac
}

log() { echo "$(date '+%F %T') $*" | tee -a "$LOG" >&2; }

missing_files() { # prints "family<TAB>dest" for every absent/zero-byte file
  local line fam repo path dest
  for line in "${FILES[@]}"; do
    IFS='|' read -r fam repo path dest <<< "$line"
    wanted "$fam" || continue
    dest="${dest:-$path}"
    [ -s "$MODELS/$dest" ] || printf '%s\t%s\n' "$fam" "$dest"
  done
  if wanted flux_fill && [ ! -s "$MODELS/upscale_models/RealESRGAN_x4plus.pth" ]; then
    printf 'flux_fill\tupscale_models/RealESRGAN_x4plus.pth\n'
  fi
  if wanted extras; then
    for f in RealESRGAN_x2plus realesr-general-x4v3 realesr-general-wdn-x4v3 realesr-animevideov3 005_colorDN_DFWB_s128w8_SwinIR-M_noise15; do
      [ -s "$MODELS/upscale_models/$f.pth" ] || printf 'extras\tupscale_models/%s.pth\n' "$f"
    done
  fi
}

if [ "$CHECK" = 1 ]; then
  n=$(missing_files | wc -l | tr -d ' ')
  if [ "$n" = 0 ]; then echo "all model files present"; else
    echo "missing $n file(s):"; missing_files | sort | awk -F'\t' '{print "  " $1 ": " $2}'
  fi
  exit 0
fi

# --- HF API: expected size per repo path (one call per repo, cached) -------
SIZEDIR="$(mktemp -d)"
trap 'rm -rf "$SIZEDIR"; [ -n "$AUTH_HDR" ] && rm -f "$AUTH_HDR"' EXIT
repo_sizes() { # repo -> "path size" lines (cached per repo)
  local repo="$1" f
  f="$SIZEDIR/$(printf '%s' "$repo" | tr '/' '_')"
  [ -s "$f" ] || curl -s -m 30 ${AUTH_HDR:+-H @"$AUTH_HDR"} \
    "https://huggingface.co/api/models/$repo?blobs=true" > "$f" 2>/dev/null
  cat "$f"
}

size_of() { # repo path -> bytes (empty when the API fails)
  repo_sizes "$1" | awk -v p="$2" '$1==p {print $2; exit}'
}

# --- fastest CDN IPs (q4ou-curl-fetch.sh pattern) ----------------------------
fastest_ips() { # location-url -> up to TOP_IPS ips, fastest first, one per line
  local loc="$1" ips best bestv i v line
  ips=$(dig +short us.aws.cdn.hf.co 2>/dev/null | grep -E "^[0-9]" | sort -u | head -8)
  for ip in $ips; do
    v=$(curl -s -o /dev/null -w "%{speed_download}" -m 8 -r 0-4194304 \
        --resolve "us.aws.cdn.hf.co:443:$ip" "$loc" 2>/dev/null | cut -d. -f1)
    [ -z "$v" ] && continue
    echo "$v $ip"
  done | sort -rn | head -"$TOP_IPS" | awk '{print $2}'
}

# --- one file: parallel range chunks -> concat ------------------------------
fetch_one() { # repo path dest -> 0 ok
  local repo="$1" path="$2" dest="$3" target="$MODELS/$3"
  local want url loc ips nips try s e i total chunk have sets ipx nip
  want=$(size_of "$repo" "$path")
  [ -n "$want" ] || log "   $path: size API failed for $repo (will use HEAD content-length)"
  mkdir -p "$(dirname "$target")"
  for try in 1 2 3; do
    loc=$(curl -s -o /dev/null -D - -m 30 ${AUTH_HDR:+-H @"$AUTH_HDR"} \
          "https://huggingface.co/$repo/resolve/main/$path" | tr -d "\r" \
          | awk 'tolower($1)=="location:" {print $2}')
    if [ -z "$loc" ]; then
      url="https://huggingface.co/$repo/resolve/main/$path"; ips=""
    else
      case "$loc" in
        /*) url="https://huggingface.co$loc"; ips="" ;;
        *)  url="$loc"
            case "$loc" in *us.aws.cdn.hf.co*) ips=$(fastest_ips "$loc") ;; esac ;;
      esac
    fi
    # authoritative size: the API value, else the stream's content-length
    total="${want:-0}"
    if [ "$total" = 0 ]; then
      total=$(curl -sIL -m 30 ${AUTH_HDR:+-H @"$AUTH_HDR"} "$url" \
        | awk 'tolower($1)=="content-length:" {v=$2} END {print v}' | tr -d "\r" | tail -1)
    fi
    have=$(stat -f%z "$target" 2>/dev/null || echo 0)
    if [ -n "$total" ] && [ "$have" = "$total" ]; then return 0; fi
    # curl extras: token header (gated repos); the CDN ip is per-chunk below
    local -a extra=()
    [ -n "$AUTH_HDR" ] && extra+=(-H "@$AUTH_HDR")
    if [ -z "$total" ] || [ "$total" = 0 ]; then
      # no size known: single stream, follow redirects
      log "   $path: unknown size, single stream (attempt $try)"
      curl -sfL -m 14400 ${extra[@]+"${extra[@]}"} -o "$target" "$url" && [ -s "$target" ] && return 0
      sleep 10; continue
    fi
    chunk=$((CHUNK_MB * 1024 * 1024))
    n=$(( (total + chunk - 1) / chunk ))
    [ "$n" -gt "$MAX_PAR" ] && n="$MAX_PAR"
    [ "$n" -lt 1 ] && n=1
    chunk=$(( (total + n - 1) / n ))
    nips=$(printf '%s\n' $ips | grep -c . 2>/dev/null)   # grep -c prints 0 itself on no match
    nips=${nips:-0}
    sets=$nips; [ "$sets" -lt 1 ] && sets=1
    parts="$target.parts"; rm -rf "$parts"; mkdir -p "$parts"
    log "   $path: $((total/1024/1024)) MB in $n parallel chunk(s) over $sets connection set(s), attempt $try"
    i=0
    while [ $i -lt $n ]; do
      s=$((i * chunk)); e=$((s + chunk - 1)); [ "$e" -ge "$total" ] && e=$((total - 1))
      # spread chunks round-robin over the probed IPs (throttle is per connection)
      if [ "$nips" -gt 0 ]; then
        ipx=$(printf '%s\n' $ips | sed -n "$(( i % nips + 1 ))p")
        nip="--resolve us.aws.cdn.hf.co:443:$ipx"
      else
        nip=""
      fi
      ( curl -sfL -m 14400 ${extra[@]+"${extra[@]}"} ${nip:+$nip} -r "$s-$e" \
          -o "$parts/$(printf %02d $i)" "$url" ) &
      i=$((i + 1))
    done
    wait
    if ls "$parts" 2>/dev/null | grep -q .; then
      cat "$parts"/?? > "$target" 2>/dev/null
      rm -rf "$parts"
      have=$(stat -f%z "$target" 2>/dev/null || echo 0)
      if [ "$have" != "$total" ]; then
        log "   $path: size $have != $total, retrying"
        continue
      fi
      return 0
    fi
    sleep 10
  done
  return 1
}

safetensors_ok() { # header sanity for .safetensors (the template's check)
  case "$1" in *.safetensors) ;; *) return 0 ;; esac
  python3 - "$MODELS/$1" <<'EOF'
import json, struct, sys
p = sys.argv[1]
try:
    with open(p, "rb") as f:
        n = struct.unpack("<Q", f.read(8))[0]
        assert 8 < n < 100_000_000
        json.loads(f.read(n))
except Exception as e:
    print(f"CORRUPT {p}: {e}", file=sys.stderr)
    sys.exit(1)
EOF
}

# --- main loop: family by family --------------------------------------------
IN_scope_fams=""
for line in "${FILES[@]}"; do
  IFS='|' read -r fam repo path dest <<< "$line"
  wanted "$fam" || continue
  case " $IN_scope_fams " in *" $fam "*) continue ;; esac
  IN_scope_fams+=" $fam"
  log "== family $fam"
done

for line in "${FILES[@]}"; do
  IFS='|' read -r fam repo path dest <<< "$line"
  wanted "$fam" || continue
  dest="${dest:-$path}"
  target="$MODELS/$dest"
  if [ -s "$target" ]; then
    want=$(size_of "$repo" "$path")
    if [ -n "$want" ] && [ "$(stat -f%z "$target" 2>/dev/null || echo 0)" = "$want" ]; then continue; fi
  fi
  if fetch_one "$repo" "$path" "$dest"; then
    if safetensors_ok "$dest"; then log "OK $fam: $dest"; else
      log "BAD $fam: $dest (header check failed)"; rm -f "$target"
    fi
  else
    log "FAIL $fam: $dest (3 attempts)"
  fi
done

# GitHub-sourced upscalers of the v3 kit (small), resumable curl
GH_EXTRAS=(
"https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.1/RealESRGAN_x2plus.pth|upscale_models/RealESRGAN_x2plus.pth"
"https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth|upscale_models/realesr-general-x4v3.pth"
"https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-wdn-x4v3.pth|upscale_models/realesr-general-wdn-x4v3.pth"
"https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-animevideov3.pth|upscale_models/realesr-animevideov3.pth"
"https://github.com/JingyunLiang/SwinIR/releases/download/v0.0/005_colorDN_DFWB_s128w8_SwinIR-M_noise15.pth|upscale_models/005_colorDN_DFWB_s128w8_SwinIR-M_noise15.pth"
)
if wanted extras; then
  for gx in "${GH_EXTRAS[@]}"; do
    gurl="${gx%%|*}"; gdest="$MODELS/${gx##*|}"
    [ -s "$gdest" ] && continue
    mkdir -p "$(dirname "$gdest")"
    for try in 1 2 3; do
      log "-- extras: $(basename "$gdest") (attempt $try)"
      curl -sfL -C - -o "$gdest" "$gurl" && break
      sleep 10
    done
  done
fi

# GitHub-sourced file (RealESRGAN export model), resumable curl
if wanted flux_fill && [ ! -s "$MODELS/upscale_models/RealESRGAN_x4plus.pth" ]; then
  mkdir -p "$MODELS/upscale_models"
  for try in 1 2 3; do
    log "-- flux_fill: RealESRGAN_x4plus.pth (attempt $try)"
    curl -sfL -C - -o "$MODELS/upscale_models/RealESRGAN_x4plus.pth" "$PTH_URL" && break
    sleep 10
  done
fi

# per-family completion markers: a family is DONE when every its file exists
for fam in $IN_scope_fams; do
  if missing_files | awk -F'\t' -v f="$fam" '$1==f{found=1} END{exit !found}'; then
    log "INCOMPLETE $fam"
  else
    log "FAMILY-DONE $fam $(date '+%F %T')"
  fi
done
log "FETCH-EXIT"
